"""健康检查、模型提供商、诊断、指标与运行统计路由。"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException
from sqlalchemy import text

from ..config import PRESETS
from ..model_catalog import effective_context_budget, resolve_model_profile
from .deps import ApiDeps


def build_public_router(deps: ApiDeps) -> APIRouter:
    public_router = APIRouter()

    @public_router.get("/health")
    async def health():
        """Deep health：探活 DB 连通性 + LLM 配置 + Mem0 状态。

        - severity:"ok": 全部可用
        - severity:"degraded": DB 可读但 Mem0 未启用/LLM 未配置（仍可聊天降级）
        - severity:"error": DB 不可读或组件异常
        """
        health_info: dict = {
            "ok": True, "app": deps.app_name, "version": deps.version,
            "mock": deps.mock, "active_runs": len(deps.runs), "components": {},
        }
        # 1. DB 探活
        try:
            if deps.store is not None:
                async with deps.store.engine.connect() as conn:
                    await conn.execute(text("SELECT 1"))  # deep health: 实际 DB 连通性
                health_info["components"]["db"] = "ok"
            else:
                health_info["components"]["db"] = "not_initialized"
        except Exception as e:  # noqa: BLE001
            health_info["components"]["db"] = f"error: {type(e).__name__}"
            health_info["ok"] = False

        # 2. LLM 连接性（仅检查配置有效性，不实际调 LLM）
        llm_ready = bool(deps.mock or deps.settings.llm_ready())
        missing = [] if llm_ready else deps.settings.llm_missing()
        health_info["components"]["llm"] = (
            "ready" if llm_ready else f"not_configured: 缺少{'、'.join(missing)}"
        )
        # 顶层 ready：前端据此决定是否展示「已就绪」与示例任务。
        # 此前 health 不返回该字段，前端读到 undefined 便永远显示「未配置」——
        # 即使模型已配好、可以正常对话（顶栏状态灯与空态文案都被它带偏）。
        health_info["ready"] = llm_ready
        if not llm_ready:
            health_info["llm_missing"] = missing

        # 3. Mem0 状态
        if deps.mem0 is not None:
            ms = deps.mem0.status()
            health_info["components"]["mem0"] = "ok" if ms.get("initialized") else f"degraded: {ms.get('error', 'not_initialized')}"
        else:
            health_info["components"]["mem0"] = "disabled"

        # 4. Scheduler（探活 via main.py 保存的服务实例）
        try:
            health_info["components"]["scheduler"] = "ok" if deps.scheduler is not None else "not_initialized"
        except Exception:  # noqa: BLE001
            health_info["components"]["scheduler"] = "not_initialized"

        return health_info

    return public_router


def build_router(deps: ApiDeps) -> APIRouter:
    router = APIRouter()

    @router.get("/providers")
    async def providers():
        # 给静态预设补上模型能力：前端可以据此显示「这个模型大约能吃多少上下文」，
        # 也让 budget=0 的「自动」有真实依据，而不是靠猜。
        catalog = []
        for p in PRESETS:
            profile = resolve_model_profile(
                {"llm": {"provider": p["id"], "model": p["model"], "base_url": p["base_url"]}}
            )
            catalog.append(
                {
                    **p,
                    "context_window": profile.context_window,
                    "context_budget": effective_context_budget(0, profile),
                }
            )
        # 如果开了 LiteLLM：动态补充「liteLLM 统一网关」选项
        if deps.settings.use_litellm():
            current = resolve_model_profile(deps.settings.get())
            return {
                "providers": catalog,
                "litellm": {
                    "enabled": True,
                    "primary_model": deps.settings.litellm_cfg().get("model", ""),
                    "note": "已启用 LiteLLM 统一网关，可在设置中配置任意模型（provider/model 格式）",
                    "context_window": current.context_window,
                    "context_budget": effective_context_budget(0, current),
                },
            }
        return {"providers": catalog}

    @router.post("/llm/test")
    async def llm_test():
        """测试 LLM 连接：用当前配置发一个最小请求，返回 ok 或错误信息（用于设置面板「测试连接」）。"""
        llm = deps.settings.llm()
        if deps.mock:
            return {"ok": True, "mode": "mock", "model": llm.get("model", "")}
        if not (llm.get("api_key") and llm.get("model") and llm.get("base_url")):
            raise HTTPException(400, "请先填写 Base URL、模型名与 API Key")
        client = None
        try:
            from openai import AsyncOpenAI

            client = AsyncOpenAI(
                api_key=llm.get("api_key") or "empty",
                base_url=llm.get("base_url") or None,
                timeout=15,
                max_retries=1,
            )
            resp = await client.chat.completions.create(
                model=llm.get("model") or "unknown",
                messages=[{"role": "user", "content": "ping"}],
                max_tokens=1,
            )
            return {"ok": True, "model": llm.get("model"), "reply": (resp.choices[0].message.content or "")[:50]}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
        finally:
            if client is not None:
                try:
                    await client.close()
                except Exception:
                    pass

    @router.get("/diagnostics")
    async def diagnostics_endpoint():
        """环境自检：Python / 数据目录 / 磁盘 / 端口 / 外网 / termux-api / 模型 / 可选依赖。

        只读探测 + 可执行建议，不自动修改任何东西——自愈动作（删文件、改权限、装包）
        必须由用户确认，静默改动比报错更危险。
        """
        from ..diagnostics import run_diagnostics

        # 探测里有同步 socket / subprocess（DNS、端口、getprop），直接 await 会把
        # 整个事件循环卡住：本机实测 0.58s，网络更差时更久，期间所有 SSE 与
        # 其它请求都被堵住。丢线程池执行，保持"只读探测不阻塞服务"的承诺。
        return await asyncio.to_thread(
            run_diagnostics,
            deps.settings,
            deps.mock,
            deps.settings.get().get("server", {}).get("host", "127.0.0.1"),
            int(deps.settings.get().get("server", {}).get("port", 8787) or 8787),
            deps.settings.path.parent,
        )

    @router.get("/metrics")
    async def metrics_endpoint():
        """Prometheus 文本格式指标。供 scrape，也方便 curl 直接看。

        为什么需要 token：指标里含端点路径与工具名，虽然不是用户数据，
        但暴露了内部能力面（装了哪些工具、哪些在失败），不该对未授权者开放。
        """
        from fastapi.responses import PlainTextResponse

        from .. import metrics as _m

        return PlainTextResponse(_m.render_prometheus(), media_type="text/plain; version=0.0.4")

    @router.get("/stats")
    async def stats():
        """运行统计：请求 / 工具 / LLM 调用的真实计数器 + 可选能力状态。

        此前这里只回显配置项（use_litellm / mem0_status），
        `metrics.snapshot()` 写好了却没有任何调用方——「运行统计」等于空壳。
        现在把快照直接并入响应；前端设置面板的「运行统计」分组据此展示
        请求量、工具失败率、LLM 调用次数与真实 token 消耗。
        """
        from .. import metrics as _m

        profile = resolve_model_profile(deps.settings.get())
        raw_budget = deps.settings.context_cfg().get("budget_tokens", 0)
        return {
            "use_litellm": deps.settings.use_litellm(),
            "model_profile": profile.to_dict(),
            "context_budget_tokens": effective_context_budget(raw_budget, profile),
            "litellm_cfg": {
                k: v for k, v in deps.settings.litellm_cfg().items()
                if k != "api_key"
            },
            "use_mem0": deps.settings.use_mem0(),
            "mem0_status": deps.mem0.status() if deps.mem0 is not None else None,
            "metrics": _m.snapshot(),
        }

    # ---------- Mem0 记忆管理 ----------
    return router
