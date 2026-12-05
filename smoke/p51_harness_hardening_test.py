"""p51 八层审计修复：预算收敛、截止时间、tool id、参数落库、生命周期回收。"""

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import agentd.main as M  # noqa: E402
from agentd.agent import Agent, _split_for_archive  # noqa: E402
from agentd.config import Settings  # noqa: E402
from agentd.harness import TurnGuard, unique_tool_ids  # noqa: E402
from agentd.lifecycle import LifecycleDeps, build_lifespan  # noqa: E402
from agentd.memory import Store  # noqa: E402
from agentd.model_catalog import (  # noqa: E402
    effective_context_budget,
    effective_output_tokens,
    resolve_model_profile,
)
from agentd.tools import Tool, call_tool, register, unregister  # noqa: E402

checks = 0
failed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global checks, failed
    checks += 1
    print(("  ✅ " if cond else "  ❌ ") + name + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        failed += 1


async def test_deadline_and_tool() -> None:
    g = TurnGuard(max_seconds=10)
    check("TurnGuard 有绝对截止时刻", g.deadline() is not None)
    check("TurnGuard 剩余时间在 0..10s", 0 < (g.remaining_seconds() or 0) <= 10)
    check("TurnGuard 不限时返回 None", TurnGuard(max_seconds=0).remaining_seconds() is None)

    async def sleeper():
        await asyncio.sleep(1.0)
        return {"ok": True}

    register(Tool(
        name="__p51_sleep", description="", parameters={"type": "object", "properties": {}},
        risk="safe", handler=sleeper, summary="", timeout=5,
    ))
    try:
        t0 = time.monotonic()
        res = await call_tool("__p51_sleep", {}, deadline=t0 + 0.2)
        elapsed = time.monotonic() - t0
        check("工具按本轮 deadline 截断", "已到本轮总时限" in str(res.get("error", "")), str(res))
        check("截断发生在工具自身 5s 超时之前", elapsed < 1.0, f"{elapsed:.2f}s")
    finally:
        unregister("__p51_sleep")

    dup = unique_tool_ids([
        {"id": "x", "type": "function", "function": {"name": "a", "arguments": "{}"}},
        {"id": "x", "type": "function", "function": {"name": "b", "arguments": "{}"}},
        {"id": "x_1", "type": "function", "function": {"name": "c", "arguments": "{}"}},
    ])
    check("重复 tool id 全部改唯一", [c["id"] for c in dup] == ["x", "x_1", "x_1_1"], str([c["id"] for c in dup]))


async def test_history_and_budget() -> None:
    hist = [
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "", "meta": {"tool_calls": [{"id": "c1"}]}},
        {"role": "tool", "content": "r1", "meta": {"tool_call_id": "c1"}},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2", "meta": {}},
    ]
    old, new = _split_for_archive(hist, 3)
    check("归档切点不把 tool 放在新窗口开头", new[0]["role"] == "assistant", str([m["role"] for m in new]))
    check("归档切点保留 assistant+tool 块", new[1]["role"] == "tool" and len(new) == 4, str(len(new)))
    check("归档旧窗口不丢消息", len(old) == 1 and old[0]["role"] == "user")

    with tempfile.TemporaryDirectory() as td:
        settings = Settings(Path(td) / "config.json")
        store = Store(Path(td) / "agent.db")
        await store.start()
        try:
            sid = await store.create_session()
            long_args = json.dumps({"content": "x" * 900}, ensure_ascii=False)
            await store.add_message(sid, "assistant", "", {
                "tool_calls": [{"id": "c1", "name": "write_file", "args": long_args,
                                "args_preview": long_args[:500]}],
                "reasoning": "r",
            })
            await store.add_message(sid, "tool", json.dumps({"ok": True}), {
                "tool_call_id": "c1", "status": "completed",
            })
            a = Agent(store, settings, mock=True)
            loaded = await a._load_history(
                session_id=sid, mem_cfg={}, budget_tokens=100_000,
                auto_compress=False, compress_threshold=0.8,
            )
            check("历史重建使用完整 args", loaded[0]["tool_calls"][0]["function"]["arguments"] == long_args)
            check("完整 args 仍是合法 JSON", json.loads(loaded[0]["tool_calls"][0]["function"]["arguments"])["content"] == "x" * 900)
            await a.aclose()
        finally:
            await store.close()

    p32 = resolve_model_profile({"llm": {"provider": "custom", "model": "unknown"}})
    check("32K 模型显式 200K 预算被收敛", effective_context_budget(200_000, p32) == 24_576)
    check("32K 模型输出硬顶 8K", effective_output_tokens(65_536, p32) == 8_192)


def test_error_redaction() -> None:
    text = M._safe_error_message(
        "api_key=sk-abcdefghijklmnop token=abc password=pw /data/private/x.log Bearer abc.def",
        240,
    )
    check("错误脱敏 api_key/token/password", "sk-abcdefghijklmnop" not in text and "token=abc" not in text)
    check("错误脱敏内部数据路径", "/data/private" not in text and "/data/***" in text)
    check("错误脱敏 Bearer", "Bearer abc.def" not in text and "Bearer ***" in text)


async def test_lifecycle_start_failure() -> None:
    class BadStore:
        fts_page_size = 50
        def __init__(self):
            self.closed = False
        async def start(self):
            raise RuntimeError("store boom")
        async def close(self):
            self.closed = True

    class FakeScheduler:
        def start(self):
            raise AssertionError("不应启动 scheduler")
        def shutdown(self):
            pass

    with tempfile.TemporaryDirectory() as td:
        settings = Settings(Path(td) / "config.json")
        bad = BadStore()
        deps = LifecycleDeps(
            settings=settings, approval=None, get_store=lambda: bad,
            scheduler=FakeScheduler(), is_mock=lambda: True,
            get_tg_token=lambda: "", get_tg_chat_id=lambda: "",
            set_profile=lambda v: None, set_skills=lambda v: None,
            set_mem0=lambda v: None, set_tg_gateway=lambda v: None,
            set_mcp_hub=lambda v: None,
        )
        try:
            async with build_lifespan(deps)(None):
                pass
        except RuntimeError:
            pass
        check("启动失败时 store 仍被 close", bad.closed)


async def main() -> int:
    print("== P51 Harness 八层审计修复 ==")
    await test_deadline_and_tool()
    await test_history_and_budget()
    test_error_redaction()
    await test_lifecycle_start_failure()
    print(f"\n结果: {checks - failed} 通过 / {failed} 失败")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
