"""p45 Harness 底层预算：单轮 token、单次模型响应墙钟。"""

import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentd.agent import Agent  # noqa: E402
from agentd.config import AgentSettings, Settings  # noqa: E402
from agentd.harness import TurnGuard  # noqa: E402
from agentd.memory import Store  # noqa: E402

checks = 0
failed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global checks, failed
    checks += 1
    if cond:
        print(f"  ✅ {name}")
    else:
        failed += 1
        print(f"  ❌ {name}" + (f" — {detail}" if detail else ""))


class SlowLLM:
    async def chat(self, messages, tools=None):
        await asyncio.sleep(1.2)
        yield None


async def main() -> int:
    g = TurnGuard(max_tokens=100)
    g.add_usage({"total_tokens": 40})
    check("token 累计", g.tokens_used == 40, str(g.tokens_used))
    check("未达上限不拦截", g.token_exceeded() is False)
    g.add_usage({"prompt_tokens": 30, "completion_tokens": 30})
    check("无 total 时用 prompt+completion", g.tokens_used == 100, str(g.tokens_used))
    check("达到上限拦截", g.token_exceeded() is True)
    check("max_tokens=0 关闭", TurnGuard(max_tokens=0).token_exceeded() is False)
    check("snapshot 不含正文", set(g.snapshot()) == {"tool_calls", "tokens_used", "max_tokens", "max_seconds"})

    check("max_llm_seconds 上限收敛到 600", AgentSettings(max_llm_seconds=999).max_llm_seconds == 600)
    check("max_llm_seconds 负数收敛到 0", AgentSettings(max_llm_seconds=-3).max_llm_seconds == 0)
    check(
        "max_turn_tokens 上限收敛到 1M",
        AgentSettings(max_turn_tokens=9_999_999).max_turn_tokens == 1_000_000,
    )

    with tempfile.TemporaryDirectory() as td:
        store = Store(Path(td) / "agent.db")
        await store.start()
        s = Settings(Path(td) / "config.json")
        s.save(
            {
                "agent": {"max_llm_seconds": 1, "max_turn_tokens": 5000},
                "permission_mode": "auto",
            }
        )
        a = Agent(store, s, mock=True)
        limits = a._runtime_limits()
        check("运行时读取 max_llm_seconds", limits["max_llm_seconds"] == 1, str(limits))
        check("运行时读取 max_turn_tokens", limits["max_turn_tokens"] == 5000, str(limits))

        a._llm = lambda: SlowLLM()
        sid = await store.create_session()
        events: list[dict] = []

        async def emit(ev):
            events.append(ev)

        await a.chat(sid, "你好", emit)
        check(
            "单次模型超时发出 error",
            any(e.get("type") == "error" and "单次模型响应" in e.get("message", "") for e in events),
            str(events[-1:]),
        )
        await store.close()

    print(f"\n结果: {checks - failed} 通过 / {failed} 失败")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
