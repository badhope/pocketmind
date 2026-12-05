"""档案记忆 / 知识库 / Skills / Mem0 记忆路由。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from .deps import ApiDeps


def build_router(deps: ApiDeps) -> APIRouter:
    router = APIRouter()

    @router.get("/memory/profile")
    async def profile_get():
        """读取结构化长期记忆（USER.md / FACT.md），并可查看最近日志行数。"""
        if deps.profile is None:
            return {"enabled": False, "user": "", "facts": "", "journal_lines": 0}
        data = deps.profile.load()
        try:
            journal_lines = len(deps.profile.journal.read_text(encoding="utf-8").splitlines())
        except OSError:
            journal_lines = 0
        return {"enabled": True, "user": data["user"], "facts": data["facts"],
                "journal_lines": journal_lines}

    @router.put("/memory/profile")
    async def profile_put(payload: dict):
        """编辑结构化长期记忆。user=覆盖画像；facts=整体替换事实清单；fact=追加一条事实。"""
        if deps.profile is None:
            raise HTTPException(503, "档案记忆未启用")
        if not isinstance(payload, dict):
            raise HTTPException(400, "请求体必须是 JSON 对象")
        if "user" in payload:
            deps.profile.update_user(str(payload.get("user") or ""))
        if "facts" in payload:
            # 整体替换：先清空再写入（按行拆分，逐条 append 以沿用去重与上限逻辑）
            try:
                deps.profile.fact_md.write_text("", encoding="utf-8")
            except OSError as e:
                raise HTTPException(500, f"写入失败：{e}") from None
            for line in str(payload.get("facts") or "").splitlines():
                line = line.strip().lstrip("-").strip()
                if line:
                    deps.profile.append_fact(line)
        elif payload.get("fact"):
            deps.profile.append_fact(str(payload["fact"]))
        data = deps.profile.load()
        return {"ok": True, "user": data["user"], "facts": data["facts"]}

    @router.get("/kb")
    async def kb_list_endpoint():
        """知识库条目列表（标题与长度；正文用 kb_search 工具检索）。"""
        st = deps.need_store()
        items = await st.kb_list()
        return {"items": [{"id": i["id"], "title": i["title"], "chars": len(i["content"]),
                           "created_at": i["created_at"]} for i in items]}

    @router.delete("/kb/{kid}")
    async def kb_delete_endpoint(kid: int):
        st = deps.need_store()
        ok = await st.kb_delete(int(kid))
        if not ok:
            raise HTTPException(404, "条目不存在")
        return {"ok": True, "id": kid}

    @router.get("/skills")
    async def skills_list():
        """已安装的技能（$AGENT_HOME/skills/<name>/SKILL.md）。"""
        if deps.skills is None:
            return {"skills": []}
        return {"skills": deps.skills.list_skills(), "dir": str(deps.skills.dir)}

    @router.get("/memory")
    async def memory_list():
        """列出全部长期记忆（管理页面用）。"""
        if deps.mem0 is None or not deps.mem0.enabled():
            return {"enabled": False, "memories": []}
        items = await deps.mem0.aget_all()
        return {"enabled": True, "memories": items, "status": deps.mem0.status()}

    @router.get("/memory/search")
    async def memory_search(q: str = "", limit: int = 10):
        """语义搜索记忆（前端调试用）。"""
        if deps.mem0 is None or not deps.mem0.enabled():
            return {"enabled": False, "results": []}
        items = await deps.mem0.asearch(q, limit=limit)
        return {"enabled": True, "results": items}

    @router.delete("/memory/{memory_id}")
    async def memory_delete(memory_id: str):
        """删除指定记忆。"""
        if deps.mem0 is None or not deps.mem0.enabled():
            raise HTTPException(503, "Mem0 未启用")
        ok = await deps.mem0.adelete(memory_id)
        return {"ok": ok, "id": memory_id}

    @router.post("/memory/reset")
    async def memory_reset():
        """清除所有记忆（危险操作）。"""
        if deps.mem0 is None or not deps.mem0.enabled():
            raise HTTPException(503, "Mem0 未启用")
        ok = await deps.mem0.areset()
        return {"ok": ok}

    return router
