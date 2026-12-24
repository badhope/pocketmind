"""会话 / 消息 / 任务清单路由。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from ..agent import Agent
from .deps import ApiDeps


def build_router(deps: ApiDeps) -> APIRouter:
    router = APIRouter()

    @router.put("/sessions/{sid}")
    async def rename_session(sid: str, payload: dict):
        """重命名 / 置顶：两个字段都可单独提交（前端各用一个按钮，不必互相覆盖）。"""
        has_title = "title" in payload
        has_pinned = "pinned" in payload
        if not has_title and not has_pinned:
            raise HTTPException(400, "需要 title 或 pinned 字段")
        if deps.store is None or await deps.store.get_session(sid) is None:
            raise HTTPException(404, "会话不存在")
        title = None
        if has_title:
            title = str(payload.get("title", "")).strip()[:60]
            if not title:
                raise HTTPException(400, "标题不能为空")
            await deps.store.touch_session(sid, title)
        if has_pinned:
            await deps.store.set_pinned(sid, bool(payload.get("pinned")))
        return {"ok": True, "title": title, "pinned": bool(payload.get("pinned", False))}

    @router.get("/sessions/search")
    async def search_messages(q: str = "", limit: int = 20):
        """跨会话搜索消息正文（会话抽屉搜索框升级：标题 + 正文都能搜）。"""
        st = deps.need_store()
        query = (q or "").strip()
        if not query:
            return {"query": "", "items": []}
        items = await st.search_messages(query, limit=limit)
        return {"query": query, "count": len(items), "items": items}

    @router.get("/sessions")
    async def list_sessions():
        if deps.store is None:
            return []
        return await deps.store.list_sessions()

    @router.post("/sessions")
    async def create_session():
        st = deps.need_store()
        sid = await st.create_session()
        return {"session_id": sid, "title": "新会话"}

    @router.delete("/sessions/{sid}")
    async def delete_session(sid: str):
        st = deps.need_store()
        # 先置删除标志再取消：取消会让 run 在收尾时补一条 error 事件，
        # 如果落库协程晚一步启动，会把已删会话的正文重新写回 run_events。
        run = deps.runs.get(sid)
        if run is not None:
            run["deleted"] = True
        deps.cancel_run(sid)
        ok = await st.delete_session(sid)
        if ok:
            deps.approval.forget(sid)  # 清理该会话的"始终允许"记忆与未决审批
            async with deps.checkpoint() as cs:
                await cs.delete_session(sid)
            # 级联清理该会话下的定时任务（内存调度 + 持久化库）
            deps.scheduler.delete_by_session(sid)
        return {"ok": ok}

    @router.get("/sessions/{sid}/messages")
    async def session_messages(sid: str):
        st = await deps.session_store(sid)
        return await st.get_messages(sid)

    @router.delete("/sessions/{sid}/messages/{mid}")
    async def truncate_messages(sid: str, mid: int):
        """从 mid 起截断该会话历史（编辑重发 / 重新生成共用）。

        语义上等价于「把对话回退到这条消息之前」：该条及其后续全部删除，
        保证 user/assistant/tool 配对完整（删单条会留下孤立 tool 响应）。
        """
        st = await deps.session_store(sid)
        # 正在跑的时候截断会把在途轮次写回已删区间，先停掉
        deps.cancel_run(sid)
        removed = await st.delete_messages_from(sid, mid)
        return {"ok": True, "removed": removed}

    @router.get("/sessions/{sid}/todos")
    async def session_todos(sid: str):
        """当前会话的任务清单（todo_write 维护；刷新页面后前端据此恢复面板）。"""
        st = await deps.session_store(sid)
        return {"todos": await st.get_todos(sid)}

    @router.delete("/sessions/{sid}/todos")
    async def session_todos_clear(sid: str):
        """清空当前会话的任务清单（前端"清空"按钮；与 todo_clear 工具同一后端方法）。

        为什么必须有这个端点：前端清掉面板后刷新页面会重新拉一次清单，
        没有服务端同步，已清空的清单会"复活"。
        """
        st = await deps.session_store(sid)
        await st.clear_todos(sid)
        return {"ok": True}

    @router.post("/sessions/{sid}/compact")
    async def session_compact(sid: str, payload: dict | None = None):
        """手动压缩：把较早的历史归档成摘要，保留最近若干条原文。

        与自动分页同一套机制（archive_messages → memory(kind=archive)），
        区别只是由用户显式触发；LLM 不可用时退化为占位摘要（不报错）。
        """
        st = await deps.session_store(sid)
        keep = 10
        if isinstance(payload, dict):
            try:
                keep = max(2, min(200, int(payload.get("keep", 10))))
            except (TypeError, ValueError):
                keep = 10
        history = await st.get_messages(sid, limit=1000)
        if len(history) <= keep:
            return {"ok": False, "reason": f"消息只有 {len(history)} 条，无需压缩"}
        old_msgs, kept = history[:-keep], history[-keep:]
        # 摘要器：mock 下为 None（降级为占位摘要），真实模式走直连端点
        helper = Agent(st, deps.settings, mock=deps.mock, mem0=None)
        try:
            summary = await st.archive_messages(
                sid, old_msgs, deps.settings.memory_cfg(), llm_client=helper._summarizer()
            )
        finally:
            await helper.aclose()
        return {"ok": True, "archived_messages": len(old_msgs), "kept": len(kept),
                "summary": summary}

    return router
