"""p46 RunContext：run_id、事件 seq、队列出口统一装饰。"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentd import main as M  # noqa: E402
from agentd.run_context import RunContext  # noqa: E402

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


async def main() -> int:
    c1 = RunContext(session_id="s1")
    c2 = RunContext(session_id="s1")
    check("每个 run 有独立 run_id", c1.run_id != c2.run_id and len(c1.run_id) == 12)
    e1 = c1.decorate({"type": "text", "text": "a"})
    e2 = c1.decorate({"type": "done"})
    check("事件自动补 run_id", e1["run_id"] == c1.run_id)
    check("事件 seq 单调递增", (e1["seq"], e2["seq"]) == (1, 2), f"{e1['seq']} {e2['seq']}")
    e3 = c1.decorate({"type": "error", "run_id": "given", "seq": 99})
    check("调用方显式 run_id/seq 不被覆盖", e3["run_id"] == "given" and e3["seq"] == 99)
    check("snapshot 不含正文", set(c1.snapshot()) == {"run_id", "session_id", "seq", "elapsed_ms"})

    q = asyncio.Queue()
    run = M._new_run(q, session_id="s")
    check("snapshot 绑定会话", run["context"].snapshot()["session_id"] == "s")
    M.runs["s"] = run
    emit = M.emit_now("s")
    check("emit_now 返回回调", emit is not None)
    await emit({"type": "text", "text": "hi"})
    ev = q.get_nowait()
    check("队列事件带 run_id", ev.get("run_id") == run["run_id"], str(ev))
    check("队列事件 seq=1", ev.get("seq") == 1, str(ev))
    await emit({"type": "done"})
    check("同一 run 后续事件 seq=2", q.get_nowait().get("seq") == 2)
    M.runs.pop("s", None)
    check("无进行中 run 时 emit_now=None", M.emit_now("missing") is None)

    print(f"\n结果: {checks - failed} 通过 / {failed} 失败")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
