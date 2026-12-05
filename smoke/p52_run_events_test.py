"""p52 Run 事件层：持久化、seq 重放、状态、清理与订阅 API。"""

import asyncio
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from agentd import main as M  # noqa: E402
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


async def _event_store_checks() -> None:
    home = tempfile.mkdtemp(prefix="p52-events-")
    os.environ["AGENT_HOME"] = home
    st = Store(Path(home) / "agent.db")
    await st.start()
    sid = await st.create_session()
    rid = "run-events-1"
    await st.add_run_events(rid, sid, [
        {"type": "session", "session_id": sid, "run_id": rid, "seq": 1},
        {"type": "text", "text": "hello", "run_id": rid, "seq": 2},
        {"type": "done", "stop_reason": "end_turn", "run_id": rid, "seq": 3},
    ])
    evs = await st.get_run_events(rid, 0)
    check("事件按 seq 顺序读回", [e["seq"] for e in evs] == [1, 2, 3], str(evs))
    check("按游标重放只返回 after 之后", (await st.get_run_events(rid, 2))[0]["seq"] == 3)
    status = await st.get_run_status(rid)
    check("状态识别 done + terminal", bool(status) and status["status"] == "done" and status["terminal"], str(status))

    await st.add_run_events("run-interrupted", sid, [
        {"type": "text", "text": "half", "run_id": "run-interrupted", "seq": 1},
    ])
    check("无终态事件识别为 interrupted",
          (await st.get_run_status("run-interrupted"))["status"] == "interrupted")

    # 旧事件（相对当前时间）应被 prune 清掉。
    old = 10.0
    await st.add_run_events("run-old", sid, [
        {"type": "done", "stop_reason": "end", "run_id": "run-old", "seq": 1},
    ], created_at=old)
    removed = await st.prune_run_events(retention_seconds=60)
    check("prune 删除过期事件", removed >= 1 and await st.get_run_events("run-old") == [], str(removed))

    # 删除会话必须同时删除事件，否则重放会泄漏已删正文。
    await st.add_run_events("run-delete", sid, [
        {"type": "text", "text": "private", "run_id": "run-delete", "seq": 1},
    ])
    await st.delete_session(sid)
    check("删除会话级联删除事件", await st.get_run_events("run-delete") == [])

    await st.add_run_events("run-bad-json", sid, [
        {"type": "text", "text": "will corrupt", "run_id": "run-bad-json", "seq": 1},
    ])
    # 直接写坏 event 文本，模拟旧库/磁盘损坏；读取应跳过而不是 500。
    assert st._conn is not None
    await st._conn.execute(
        M_text("UPDATE run_events SET event='{bad' WHERE run_id=:r"),
        {"r": "run-bad-json"},
    )
    await st._conn.commit()
    evs = await st.get_run_events("run-bad-json")
    check("坏 JSON 事件跳过不阻断重放", evs == [], str(evs))

    await st.close()


def M_text(sql: str):
    from sqlalchemy import text

    return text(sql)


async def _run_and_replay_checks() -> None:
    home = tempfile.mkdtemp(prefix="p52-run-")
    os.environ["AGENT_HOME"] = home
    st = Store(Path(home) / "agent.db")
    await st.start()
    M.store = st
    M.runs.clear()

    q = asyncio.Queue()
    run = M._new_run(q, session_id="s")
    M.runs["s"] = run
    M._push_event(run, {"type": "text", "text": "stream"})
    ev = q.get_nowait()
    check("活动 run 同时投递订阅者", ev["seq"] == 1 and ev["run_id"] == run["run_id"], str(ev))
    M._push_event(run, {"type": "done", "stop_reason": "end_turn"})
    await M._flush_run_events(run)
    evs = await st.get_run_events(run["run_id"], 1)
    check("活动 run 事件落库", [e["type"] for e in evs] == ["done"], str(evs))
    check("活动 run 可被 run_id 找回", M._find_run(run["run_id"]) is run)
    info = M._run_info(run)
    check("run info 带终态", info["terminal"] and info["last_seq"] == 2, str(info))

    # 断开订阅者（模拟 SSE 连接关闭）后，run 仍应继续收事件。
    run2 = M._new_run(None, session_id="s2")
    M.runs["s2"] = run2
    M._push_event(run2, {"type": "text", "text": "before-disconnect"})
    run2["subscribers"].clear()
    M._push_event(run2, {"type": "done", "stop_reason": "after-disconnect"})
    check("无订阅者时事件仍写入内存", len(run2["events"]) == 2, str(run2["events"]))
    await M._flush_run_events(run2)
    evs = await st.get_run_events(run2["run_id"], 1)
    check("断连后事件仍可重放", [e["type"] for e in evs] == ["done"], str(evs))

    # 删除会话后，即使 run 收尾时又补了 error/done，也不能再落库。
    run_del = M._new_run(None, session_id="deleted")
    run_del["deleted"] = True
    M._push_event(run_del, {"type": "text", "text": "must-not-persist"})
    M._push_event(run_del, {"type": "done", "stop_reason": "stopped"})
    await M._flush_run_events(run_del)
    check("已删除会话的 run 不再落库", await st.get_run_events(run_del["run_id"]) == [])

    # 模拟 SSE 连接断开：订阅者移出后 run 仍继续到终态并落库。
    class FakeAgent:
        def __init__(self, *a, **k):
            pass

        async def title_for(self, message):
            return "p52"

        async def chat(self, sid, message, emit=None, ask_approval=None):
            if emit:
                await emit({"type": "text", "text": "still-running"})
            await asyncio.sleep(0.15)
            # 真实 Agent 在终态前把完整回复写入 messages；这里模拟这一步。
            await st.add_message(sid, "assistant", "still-running")
            if emit:
                await emit({"type": "done", "stop_reason": "end_turn"})

        async def aclose(self):
            pass

    old_agent, old_mock = M.Agent, M.MOCK
    M.Agent = FakeAgent
    M.MOCK = True
    try:
        sid2 = await st.create_session()
        q2 = asyncio.Queue()
        run3 = M._new_run(q2, session_id=sid2)
        M.runs[sid2] = run3
        task = asyncio.create_task(M.run_agent(sid2, "disconnect-test"))
        ev = await asyncio.wait_for(q2.get(), timeout=5)
        check("断连前收到首个流事件", ev.get("type") == "text", str(ev))
        run3["subscribers"].clear()  # 相当于 EventSourceResponse 的 finally 移除订阅者
        await asyncio.wait_for(task, timeout=5)
        check("订阅者断开后 run 仍完成", sid2 not in M.runs)
        msgs = await st.get_messages(sid2)
        check("断连后 assistant 仍落库", any(m["role"] == "assistant" and m["content"] for m in msgs),
              str([m["role"] for m in msgs]))
        evs = await st.get_run_events(run3["run_id"])
        check("断连后终态仍可重放", any(e["type"] == "done" for e in evs), str(evs)[:100])
    finally:
        M.Agent, M.MOCK = old_agent, old_mock

    await st.close()
    M.runs.clear()


def _api_checks() -> None:
    """用 TestClient 验证状态/重放接口，不依赖真实模型。"""
    M.settings_mgr.path = Path(tempfile.mkdtemp(prefix="p52-api-")) / "config.json"
    app = M.create_app()
    with TestClient(app) as c:
        assert M.store is not None
        rid = "run-api-1"
        c.portal.call(M.store.add_run_events, rid, "api-session", [
            {"type": "session", "session_id": "api-session", "run_id": rid, "seq": 1},
            {"type": "text", "text": "replay", "run_id": rid, "seq": 2},
            {"type": "done", "stop_reason": "end_turn", "run_id": rid, "seq": 3},
        ])
        r = c.get(f"/api/runs/{rid}")
        check("GET run 状态 200/terminal", r.status_code == 200 and r.json().get("terminal") is True,
              f"{r.status_code} {r.text[:80]}")
        r = c.get(f"/api/runs/{rid}/events", params={"after": 1})
        body = r.text
        check("GET 重放返回 after 之后的事件", r.status_code == 200 and '"seq": 2' in body and '"seq": 3' in body,
              f"{r.status_code} {body[:100]}")
        check("重放响应头带 X-Run-Id", r.headers.get("x-run-id") == rid, str(dict(r.headers)))

        # 活动 run：注入内存事件，状态接口应返回 running/seq，而不是查库 404。
        run = M._new_run(None, session_id="api-active")
        run["events"].append(run["context"].decorate({"type": "text", "text": "live"}))
        M.runs["api-active"] = run
        r = c.get("/api/runs/active", params={"session_id": "api-active"})
        check("GET active 返回 run_id/last_seq",
              r.status_code == 200 and r.json().get("run_id") == run["run_id"] and r.json().get("last_seq") == 1,
              f"{r.status_code} {r.text[:100]}")
        done = run["context"].decorate({"type": "done", "stop_reason": "end_turn"})
        run["events"].append(done)
        run["terminal"] = done
        r = c.get(f"/api/runs/{run['run_id']}/events", params={"after": 0})
        check("活动 run 也能直接重放快照",
              r.status_code == 200 and '"text": "live"' in r.text and '"type": "done"' in r.text,
              f"{r.status_code} {r.text[:100]}")
        M.runs.pop("api-active", None)

        r = c.get("/api/runs/no-such-run")
        check("不存在的 run 状态 404", r.status_code == 404, str(r.status_code))


async def main() -> int:
    await _event_store_checks()
    await _run_and_replay_checks()
    _api_checks()
    print(f"\n结果: {checks - failed} 通过 / {failed} 失败")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
