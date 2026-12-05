"""聊天 / SSE / 审批 / 撤销路由。"""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, HTTPException, Request
from sse_starlette.sse import EventSourceResponse, ServerSentEvent

from ..run_context import RunContext
from .deps import ApiDeps


def sse_event(ev: dict) -> ServerSentEvent:
    """把事件 dict 编码成 SSE 帧；有 seq 时同步写 id:，便于按 Last-Event-ID 排查。"""
    sid = str(ev["seq"]) if isinstance(ev.get("seq"), int) else None
    return ServerSentEvent(
        data=json.dumps(ev, ensure_ascii=False), id=sid, sep="\n"
    )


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

            async def queued_sse():
                # 排队响应同样是一次独立 run：必须带 run_id/seq，否则前端
                # 事件折叠与日志无法与主 run 使用同一契约。
                qctx = RunContext(session_id=sid)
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
                headers={"Cache-Control": "no-cache"},
            )

        queue: asyncio.Queue = asyncio.Queue()
        # 先注册再启动任务，避免 run_agent 首帧 emit 时 runs 尚未就绪的竞态
        deps.runs[session_id] = deps.new_run(queue)
        task = asyncio.create_task(deps.run_agent(session_id, message))
        deps.runs[session_id]["task"] = task

        async def sse():
            # 首帧告知会话 ID（新建会话时前端需要）
            yield sse_event({"type": "session", "session_id": session_id})
            try:
                while True:
                    ev = await queue.get()
                    # 心跳保活改由 EventSourceResponse(ping=15) 内置发送注释帧，
                    # 这里只转发业务事件；审批等待长达 120s 也不会断连。
                    yield sse_event(ev)
                    if ev.get("type") in ("done", "error"):
                        break
            except asyncio.CancelledError:
                # 客户端断开（SSE 连接关闭）→ 取消正在跑的 agent 任务
                deps.cancel_run(session_id)
                raise

        return EventSourceResponse(
            sse(),
            sep="\n",
            ping=15,  # 每 15s 自动发注释帧保活（替代原手写 _heartbeat）
            headers={
                "Cache-Control": "no-cache",
            },
        )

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
