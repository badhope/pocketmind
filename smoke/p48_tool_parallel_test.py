"""p48 工具并发：只读批次并发、顺序回填、写操作仍串行。

并发是工具层的能力，但不能改变语义：任何 write/danger/未知工具混入，
整批退回串行；并发结果仍按模型给出的 tool_call 顺序落库，否则下一次
请求的 assistant(tool_calls) 与 tool 响应会错位。
"""

import asyncio
import sys
import tempfile
import time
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


class FakeLLM:
    def __init__(self, rounds):
        self.rounds = rounds
        self.i = 0

    async def chat(self, messages, tools):
        batch = self.rounds[self.i] if self.i < len(self.rounds) else [("（剧本结束）", None, None)]
        self.i += 1
        for content, reasoning, tcs in batch:
            yield SimpleNamespace(choices=[SimpleNamespace(
                delta=SimpleNamespace(content=content, reasoning_content=reasoning, tool_calls=tcs)
            )])


def tc_delta(index: int, call_id: str, name: str, args: str):
    return SimpleNamespace(index=index, id=call_id,
                           function=SimpleNamespace(name=name, arguments=args))


async def build_agent(rounds):
    from agentd.agent import Agent
    from agentd.config import Settings
    from agentd.memory import Store

    td = Path(tempfile.mkdtemp(prefix="p48-"))
    store = Store(td / "agent.db")
    await store.start()
    s = Settings(td / "config.json")
    s.save({"agent_mode": "act", "permission_mode": "auto"})
    a = Agent(store, s, mock=True)
    fake = FakeLLM(rounds)
    a._llm = lambda: fake
    return a, store, td


async def main() -> int:
    print("== P48 工具并发 ==")
    import agentd.agent as A
    from agentd.tools import get_tool, schemas

    # 用测试替身替换真实工具执行：只验证调度/顺序/事件，不碰文件系统。
    async def fake_call(name: str, args: dict, retries: int = 0, deadline=None):
        await asyncio.sleep(0.2)
        if name == "read_file":
            return {"path": args.get("path"), "content": "ok"}
        if name == "write_file":
            return {"path": args.get("path"), "written": True}
        return {"error": f"unexpected {name}"}

    original = A.call_tool
    A.call_tool = fake_call
    try:
        calls = [
            tc_delta(0, "c0", "read_file", '{"path":"a"}'),
            tc_delta(1, "c1", "read_file", '{"path":"b"}'),
            tc_delta(2, "c2", "read_file", '{"path":"c"}'),
        ]
        a, store, _ = await build_agent([
            [(None, None, calls)],
            [("收尾", None, None)],
        ])
        sid = await store.create_session()
        events: list[dict] = []

        async def emit(ev):
            events.append(ev)

        t0 = time.perf_counter()
        await a._loop(sid, [{"role": "user", "content": "读三个文件"}], schemas(),
                      emit, None, "auto", 5, 0, {})
        elapsed = time.perf_counter() - t0

        starts = [e for e in events if e.get("type") == "tool_start"]
        updates = [e for e in events if e.get("type") == "tool_update"]
        check("三个只读调用都开始", len(starts) == 3 and all(e.get("parallel") for e in starts))
        check("三个都完成且带并发标记",
              len(updates) == 3 and all(e.get("status") == "completed" and e.get("parallel") for e in updates))
        check("并发耗时明显小于串行", elapsed < 0.45, f"{elapsed:.3f}s")
        check("每次执行都有 duration", all(e.get("duration_ms", 0) > 100 for e in updates))

        msgs = await store.get_messages(sid)
        tool_msgs = [m for m in msgs if m["role"] == "tool"]
        check("三条 tool 响应落库", len(tool_msgs) == 3, str(len(tool_msgs)))
        check("tool 响应顺序按 tool_call 顺序",
              [m["meta"].get("tool_call_id") for m in tool_msgs] == ["c0", "c1", "c2"],
              str([m["meta"].get("tool_call_id") for m in tool_msgs]))
        check("工具结果落库为 JSON", all('"content": "ok"' in m["content"] for m in tool_msgs))

        # 混合写操作：整批退回串行，事件不带 parallel。
        mixed_calls = [
            tc_delta(0, "m0", "read_file", '{"path":"a"}'),
            tc_delta(1, "m1", "write_file", '{"path":"b","content":"x"}'),
        ]
        a2, store2, _ = await build_agent([
            [(None, None, mixed_calls)],
            [("收尾", None, None)],
        ])
        sid2 = await store2.create_session()
        ev2: list[dict] = []

        async def emit2(ev):
            ev2.append(ev)

        t0 = time.perf_counter()
        await a2._loop(sid2, [{"role": "user", "content": "先读后写"}], schemas(),
                       emit2, None, "auto", 5, 0, {})
        elapsed2 = time.perf_counter() - t0
        starts2 = [e for e in ev2 if e.get("type") == "tool_start"]
        updates2 = [e for e in ev2 if e.get("type") == "tool_update"]
        check("混合批次不走并发", not any(e.get("parallel") for e in starts2 + updates2))
        check("混合批次串行耗时更长", elapsed2 >= 0.38, f"{elapsed2:.3f}s")
        check("write 工具不标记 parallel", not get_tool("write_file").parallel_safe)
    finally:
        A.call_tool = original

    await store.close()
    await store2.close()

    print(f"\n结果: {checks - failed} 通过 / {failed} 失败")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
