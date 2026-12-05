"""聊天 / SSE / 审批 / 撤销路由。"""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, HTTPException, Request
from sse_starlette.sse import EventSourceResponse, ServerSentEvent

from ..run_context import RunContext
from .deps import ApiDeps

RUN_ID_HEADER = "X-Run-Id"


def sse_event(ev: dict) -> ServerSentEvent:
    """把事件 dict 编码成 SSE 帧；有 seq 时同步写 id:，便于按 Last-Event-ID 排查。"""
    sid = str(ev["seq"]) if isinstance(ev.get("seq"), int) else None
    return ServerSentEvent(
        data=json.dumps(ev, ensure_ascii=False), id=sid, sep="\n"
    )


def _is_terminal(ev: dict | None) -> bool:
    if ev is None:
        return False
    return ev.get("type") in ("done", "error")


def _active_run(deps: ApiDeps, run_id: str) -> dict | None:
    for run in deps.runs.values():
        if str(run.get("run_id") or "") == run_id:
            return run
    return None


def _active_info(run: dict) -> dict:
    ctx = run.get("context")
    return {
        "run_id": str(run.get("run_id") or ""),
        "session_id": str(run.get("session_id") or (ctx.session_id if ctx else "")),
        "last_seq": int(ctx.seq if ctx else 0),
        "status": str(run.get("status") or "running"),
        "terminal": bool(run.get("terminal")),
    }


def _parse_after(request: Request, after: int | None) -> int:
    """查询参数优先；兼容标准 SSE 的 Last-Event-ID 头。"""
    if after is None:
        raw = request.headers.get("last-event-id", "0")
        try:
            after = int(raw)
        except (TypeError, ValueError):
            after = 0
    return max(0, int(after))


def _synthetic_end(run_id: str, after: int, status: dict | None) -> dict:
    """重放游标已经越过终态时，补一个收尾帧，避免客户端挂起。"""
    last = int((status or {}).get("last_seq", after))
    return {
        "type": "done",
        "stop_reason": str((status or {}).get("status") or "replayed"),
        "run_id": run_id,
        "seq": max(after, last) + 1,
    }


def build_router(deps: ApiDeps) -> APIRouter:
    router = APIRouter()

    @router.post("/chat")
    async def chat(payload: dict, request: Request):
        st = deps.need_store()
        message = payload.get("message")
        if not isinstance(message, str) or not message.strip():
            raise HTTPException(400, "消息不能为空")
        if len(message) > 100000:
            raise HTTPException(400, "消息过长（最多 10 万字符）")

        session_id = payload.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            session_id = await st.create_session()
        elif await st.get_session(session_id) is None:
            raise HTTPException(404, "会话不存在")

        # 同一会话进行中：消息入队，当前轮结束后由 run_agent → agent.chat 统一落库执行
        # （不在此重复 add_message，否则 agent.chat:166 会再写一次导致重复）
        if session_id in deps.runs:
            deps.runs[session_id].setdefault("pending", []).append(message)
            sid = session_id

            # 排队响应同样是一次独立 run：必须带 run_id/seq，否则前端
            # 事件折叠与日志无法与主 run 使用同一契约。
            qctx = RunContext(session_id=sid)

            async def queued_sse():
                yield sse_event(qctx.decorate({"type": "session", "session_id": sid}))
                yield sse_event(qctx.decorate(
                    {
                        "type": "queued",
                        "message": "上一轮回复还在进行中，这条已排队，完成后自动执行",
                    }
                ))
                yield sse_event(qctx.decorate({"type": "done", "stop_reason": "queued"}))

            return EventSourceResponse(
                queued_sse(),
                sep="\n",
                headers={"Cache-Control": "no-cache", RUN_ID_HEADER: qctx.run_id},
            )

        queue: asyncio.Queue = asyncio.Queue()
        # 先注册再启动任务，避免 run_agent 首帧 emit 时 runs 尚未就绪的竞态。
        # 首帧 session 也走统一出口：它需要落库，刷新/断线重连后才知道 run 身份。
        run = deps.new_run(queue, session_id=session_id)
        deps.runs[session_id] = run
        deps.push_event(run, {"type": "session", "session_id": session_id})
        task = asyncio.create_task(deps.run_agent(session_id, message))
        run["task"] = task

        async def sse():
            try:
                while True:
                    ev = await queue.get()
                    # 心跳保活改由 EventSourceResponse(ping=15) 内置发送注释帧，
                    # 这里只转发业务事件；审批等待长达 120s 也不会断连。
                    yield sse_event(ev)
                    if ev.get("type") in ("done", "error"):
                        break
            except asyncio.CancelledError:
                # 客户端断开 SSE 不再取消 run：事件已落内存/库，用户可换连接用
                # GET /api/runs/{run_id}/events?after=N 续传；只有显式 /api/stop
                # 或删会话才取消。取消订阅本身在 finally 里完成。
                raise
            finally:
                subs = run.get("subscribers")
                if subs is not None:
                    try:
                        subs.remove(queue)
                    except ValueError:
                        pass

        return EventSourceResponse(
            sse(),
            sep="\n",
            ping=15,  # 每 15s 自动发注释帧保活（替代原手写 _heartbeat）
            headers={
                "Cache-Control": "no-cache",
                RUN_ID_HEADER: str(run["run_id"]),
            },
        )

    @router.get("/runs/active")
    async def active_run(session_id: str = ""):
        """当前会话进行中的 run 元信息；刷新页面后前端据此重挂事件流。"""
        run = deps.runs.get(session_id)
        if not run:
            raise HTTPException(404, "该会话没有进行中的 run")
        return _active_info(run)

    @router.get("/runs/{run_id}/events")
    async def run_events(run_id: str, request: Request, after: int | None = None):
        """按 seq 重放 run 事件；活动 run 重放完继续实时订阅，直到终态。

        这是断线续传的唯一数据源。订阅与快照在同一段同步代码里完成，中间没有
        await，因此不会漏掉“刚订阅但还没开始读”的时间窗口。
        """
        n = _parse_after(request, after)
        run = _active_run(deps, run_id)
        if run is not None:
            q: asyncio.Queue = asyncio.Queue()
            subs = run.setdefault("subscribers", [])
            subs.append(q)
            events = [
                e for e in run.get("events", [])
                if isinstance(e.get("seq"), int) and e["seq"] > n
            ]
            last = max(
                (int(e["seq"]) for e in events if isinstance(e.get("seq"), int)),
                default=n,
            )
            terminal = run.get("terminal")

            async def live():
                try:
                    for ev in events:
                        yield sse_event(ev)
                        if _is_terminal(ev):
                            return
                    # 游标已越过终态（例如重连时最后一次刚好是 done）：补收尾帧。
                    if terminal and int(terminal.get("seq", 0)) <= n:
                        yield sse_event(_synthetic_end(run_id, n, _active_info(run)))
                        return
                    while True:
                        ev = await q.get()
                        if isinstance(ev.get("seq"), int) and ev["seq"] <= last:
                            continue
                        yield sse_event(ev)
                        if _is_terminal(ev):
                            break
                finally:
                    try:
                        subs.remove(q)
                    except ValueError:
                        pass

            return EventSourceResponse(
                live(),
                sep="\n",
                ping=15,
                headers={"Cache-Control": "no-cache", RUN_ID_HEADER: run_id},
            )

        st = deps.need_store()
        events = await st.get_run_events(run_id, n)
        status = await st.get_run_status(run_id)
        if status is None and not events:
            raise HTTPException(404, "该 run 不存在或事件已过期")

        async def replay():
            for ev in events:
                yield sse_event(ev)
                if _is_terminal(ev):
                    return
            # 进程重启/终态帧早于游标时，补一个 done，客户端无需再猜。
            yield sse_event(_synthetic_end(run_id, n, status))

        return EventSourceResponse(
            replay(),
            sep="\n",
            ping=15,
            headers={"Cache-Control": "no-cache", RUN_ID_HEADER: run_id},
        )

    @router.get("/runs/{run_id}")
    async def run_status(run_id: str):
        """活动 run 或已结束 run 的轻量状态（不返回正文）。"""
        run = _active_run(deps, run_id)
        if run is not None:
            return _active_info(run)
        st = deps.need_store()
        status = await st.get_run_status(run_id)
        if status is None:
            raise HTTPException(404, "该 run 不存在或事件已过期")
        return status

    @router.post("/stop")
    async def stop(payload: dict):
        session_id = payload.get("session_id", "")
        return {"ok": deps.cancel_run(session_id)}

    @router.post("/approval")
    async def approval_endpoint(payload: dict):
        session_id = payload.get("session_id", "")
        tool_call_id = payload.get("tool_call_id", "")
        decision = payload.get("decision", "")
        # 决策白名单：一次放行 / 本会话始终允许 / 全局始终允许 / 一次拒绝 / 全局始终拒绝
        if decision not in ("allow_once", "allow_always", "allow_global", "deny", "deny_always"):
            raise HTTPException(
                400, "decision 必须是 allow_once / allow_always / allow_global / deny / deny_always"
            )
        ok = deps.approval.decide(session_id, tool_call_id, decision)
        if not ok:
            raise HTTPException(404, "该审批已过期或不存在")
        return {"ok": True, "rules": deps.approval.list_rules()}

    @router.get("/approvals/pending")
    async def approvals_pending():
        """当前未决审批（含定时任务/后台触发的）。

        为什么需要：后台任务没有 SSE 消费者，它的审批卡 emit 进的是无人读取的队列，
        用户在界面里看不到 → 任务必然等超时被拒（或已授权时静默执行），
        整个过程对用户不可见。前端轮询本端点把卡片补显示出来。
        """
        return {"pending": deps.approval.pending()}

    @router.get("/approvals/audit")
    async def approvals_audit(limit: int = 50):
        """最近审批结论（旧→新）。与原生 runtime 的 /api/approvals/audit 同形。"""
        return {"audit": deps.approval.audit(max(1, min(limit, 200)))}

    @router.get("/approvals")
    async def approvals_list():
        """当前审批权限名单（全局白名单 / 全局黑名单 / 会话白名单）。

        黑名单是全局的：一次误点「始终拒绝」会让工具永久不可用，用户需要一个
        可见、可撤销的入口，否则只能手动去删 approval_always.json。
        """
        return deps.approval.list_rules()

    @router.delete("/approvals")
    async def approvals_clear(scope: str = "deny", tool: str = ""):
        """清除名单：scope=deny（黑名单）/ global（全局白名单）/ session:<sid>。"""
        if scope == "deny":
            deps.approval.clear_never(tool or None)
        elif scope == "global":
            deps.approval.clear_global(tool or None)
        elif scope.startswith("session:"):
            deps.approval.forget(scope.split(":", 1)[1])
        else:
            raise HTTPException(400, "scope 必须是 deny / global / session:<sid>")
        return {"ok": True, "rules": deps.approval.list_rules()}

    @router.post("/undo")
    async def undo_endpoint(payload: dict):
        """撤销一次已完成的文件类操作（写文件/删文件前已自动备份）。"""
        session_id = payload.get("session_id", "")
        tool_call_id = payload.get("tool_call_id", "")
        if not (session_id and tool_call_id):
            raise HTTPException(400, "需要 session_id 与 tool_call_id")
        from ..checkpoints import undo

        async with deps.checkpoint() as cs:
            return await undo(cs, session_id, tool_call_id)

    return router
