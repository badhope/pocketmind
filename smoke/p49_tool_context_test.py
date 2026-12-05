"""p49 工具层 × 上下文层：schema 先占预算，结果按累计预算裁剪。

工具定义不是免费的：49 个工具的 schema 约 3.6K tokens，属于每次请求的
固定输入。只裁 messages 不扣 schema，会让 32K 窗口模型悄悄超限；
反过来，单条工具结果的上限也挡不住一轮多次大输出，必须有累计预算。
"""

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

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


class CountingLLM:
    def __init__(self):
        self.calls = 0

    async def chat(self, messages, tools):
        self.calls += 1
        yield SimpleNamespace(choices=[SimpleNamespace(
            delta=SimpleNamespace(content="不应该被调用", reasoning_content=None, tool_calls=None)
        )])


async def build_agent(budget_tokens: int, llm):
    from agentd.agent import Agent
    from agentd.config import Settings
    from agentd.memory import Store

    td = Path(tempfile.mkdtemp(prefix="p49-"))
    store = Store(td / "agent.db")
    await store.start()
    s = Settings(td / "config.json")
    s.save({"agent_mode": "act", "permission_mode": "auto",
            "context": {"budget_tokens": budget_tokens}})
    a = Agent(store, s, mock=True)
    a._llm = lambda: llm
    return a, store, td


async def main() -> int:
    print("== P49 工具与上下文预算 ==")
    import agentd.agent as A
    from agentd.harness import estimate_tools
    from agentd.tools import schemas
    from agentd.tools.runtime import ToolOutputBudget

    check("无工具时 schema 预算为 0", estimate_tools([]) == 0)
    schema_tokens = estimate_tools(schemas())
    check("完整工具 schema 有可测量成本", schema_tokens > 3_000, str(schema_tokens))

    llm = CountingLLM()
    a, store, _ = await build_agent(2_048, llm)
    sid = await store.create_session()
    events: list[dict] = []

    async def emit(ev):
        events.append(ev)

    await a._loop(sid, [{"role": "user", "content": "hi"}], schemas(),
                  emit, None, "auto", 3, 0, {})
    check("schema 超总预算时提前报错",
          any(e.get("type") == "error" and "工具定义" in e.get("message", "") for e in events),
          str(events[-2:]))
    check("预算不足时不调用模型", llm.calls == 0, str(llm.calls))

    # 正常预算下，单条大结果被累计预算截断，且事件/落库口径一致。
    async def huge_call(name: str, args: dict, retries: int = 0, deadline=None):
        return {"path": args.get("path"), "content": "x" * 20_000}

    original = A.call_tool
    A.call_tool = huge_call
    try:
        llm2 = CountingLLM()
        a2, store2, _ = await build_agent(8_192, llm2)
        sid2 = await store2.create_session()
        messages: list[dict] = []
        ev2: list[dict] = []

        async def emit2(ev):
            ev2.append(ev)

        budget = ToolOutputBudget.from_budget_tokens(8_192)
        await a2._run_one_tool(
            session_id=sid2,
            call={"id": "big1", "function": {"name": "read_file", "arguments": '{"path":"big"}'}},
            messages=messages, emit=emit2, ask_approval=None, mode="auto",
            retries=0, tool_budget=budget,
        )
        update = next(e for e in ev2 if e.get("type") == "tool_update")
        check("大结果标记 truncated", update.get("truncated") is True)
        check("事件保留原始字符数", update.get("output_chars") == len(json.dumps({"path": "big", "content": "x" * 20_000}, ensure_ascii=False)))
        check("回填消息被累计预算限制", len(messages[0]["content"]) <= budget.total_chars)
        check("工具结果落库同步裁剪", len((await store2.get_messages(sid2))[-1]["content"]) <= budget.total_chars)
    finally:
        A.call_tool = original

    await store.close()
    await store2.close()

    print(f"\n结果: {checks - failed} 通过 / {failed} 失败")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
