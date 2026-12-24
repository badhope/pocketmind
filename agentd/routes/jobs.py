"""定时任务与预设配方路由。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from . import validate_job_payload
from .deps import ApiDeps


def build_router(deps: ApiDeps) -> APIRouter:
    router = APIRouter()

    @router.get("/jobs")
    async def jobs_list():
        return {"jobs": deps.scheduler.list()}

    @router.post("/jobs")
    async def jobs_create(payload: dict):
        norm = validate_job_payload(payload)
        try:
            job = deps.scheduler.create(norm)
        except ValueError as e:
            # cron 表达式非法 / date 字符串无法解析等：构造 trigger 时抛 ValueError，
            # 统一转成 400 而非 500（健壮性边界：非法输入不应让服务崩）
            raise HTTPException(400, f"表达式无法解析：{e}") from None
        return job

    @router.put("/jobs/{jid}")
    async def jobs_update(jid: str, payload: dict):
        """更新定时任务。

        支持 ``enabled`` 切换 + 调度参数热更新（expr / trigger_type / message / condition），
        服务内部通过 APScheduler.reschedule_job 热替换，无需删了重建。
        校验复用 _validate_job_payload，确保格式合法再写入。
        """
        if not payload:
            raise HTTPException(400, "请求体不能为空")
        # 构建 patch：只取 scheduler.update 认的字段
        patch = {}
        for k in ("enabled", "expr", "trigger_type", "message", "condition"):
            if k in payload:
                patch[k] = payload[k]
        # 如果有调度参数变更，复用统一校验（trigger_type + expr 格式）
        if "expr" in patch or "trigger_type" in patch:
                        validate_job_payload({
                "name": "reschedule",
                "trigger_type": patch.get("trigger_type", "interval"),
                "expr": str(patch.get("expr", "")),
                "message": str(patch.get("message", "")),
                "condition": patch.get("condition") or "",
                "enabled": True,
            })
        job = deps.scheduler.update(jid, patch)
        if job is None:
            raise HTTPException(404, "任务不存在")
        return job

    @router.delete("/jobs/{jid}")
    async def jobs_delete(jid: str):
        return {"ok": deps.scheduler.delete(jid)}

    @router.post("/jobs/{jid}/run")
    async def jobs_run_now(jid: str):
        """立即执行一次（调试定时/条件任务时不必等到下一个触发点）。

        放在独立端点而不是复用 PUT：PUT 的语义是「改配置」，
        把「现在跑一次」混进去会让幂等语义失真（每次重试都多跑一轮）。
        """
        if deps.scheduler.get(jid) is None:
            raise HTTPException(404, "任务不存在")
        if not deps.scheduler.run_now(jid):
            raise HTTPException(409, "任务无法立即执行（调度器未就绪）")
        return {"ok": True, "job_id": jid}

    # ---------- Recipe：预设配方一键实例化为定时任务 ----------
    def _recipe_matched_job(rec_message: str) -> dict | None:
        """按配方 message 精确匹配已创建的 job（单层 recipe→job，不做多级依赖）。"""
        for j in deps.scheduler.list():
            if j.get("message") == rec_message:
                return j
        return None

    @router.get("/recipes")
    async def recipes_list():
        out = []
        for r in deps.recipes:
            matched = _recipe_matched_job(r.get("message", ""))
            out.append(
                {**r, "applied": matched is not None, "job_id": matched["id"] if matched else None}
            )
        return {"recipes": out}

    @router.post("/recipes/{recipe_id}/apply")
    async def recipes_apply(recipe_id: str):
        rec = next((r for r in deps.recipes if r.get("id") == recipe_id), None)
        if rec is None:
            raise HTTPException(404, "配方不存在")
        # 幂等：同一配方已实例化过则直接返回已有 job
        matched = _recipe_matched_job(rec.get("message", ""))
        if matched is not None:
            return matched
        # 配方与手工建任务走同一份校验：此前这里绕过校验，坏 expr/trigger_type 会在
        # scheduler 内部抛 ValueError → 500（配方来自 config/recipes.json，属于可编辑数据）
        #
        # enabled 必须透传：此前未传，scheduler.create 默认 pause（next_run_time=None），
        # 导致 config/recipes.json 里 enabled=true 的配方被创建后实际是停用状态。
        from . import validate_job_payload as _vjp
        norm = _vjp(
            {
                "name": str(rec.get("name", recipe_id)),
                "trigger_type": rec.get("trigger_type", "interval"),
                "expr": str(rec.get("expr", "")),
                "message": str(rec.get("message", "")),
                "condition": rec.get("condition") or "",
                "enabled": bool(rec.get("enabled", True)),
            }
        )
        try:
            job = deps.scheduler.create(norm)
        except ValueError as e:
            raise HTTPException(400, f"配方表达式无法解析：{e}") from None
        if job is None:
            raise HTTPException(500, "配方实例化失败")
        return job

    return router
