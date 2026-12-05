"""工具清单与 MCP 状态路由。"""
from __future__ import annotations

from fastapi import APIRouter

from .deps import ApiDeps


def build_router(deps: ApiDeps) -> APIRouter:
    router = APIRouter()

    @router.get("/tools")
    async def tools():
        from ..tools import all_tools, schema_stats
        stats = schema_stats()

        return {
            "tools": [
                {
                    "name": t.name,
                    "description": t.description,
                    "risk": t.risk,
                    "summary": t.summary,
                    "timeout": t.timeout,
                    "group": t.group,
                    "parallel_safe": t.parallel_safe,
                }
                for t in all_tools()
            ],
            "count": len(all_tools()),
            "schema_chars": stats["schema_chars"],
            "approx_schema_tokens": stats["approx_schema_tokens"],
            "parallel_safe": stats["parallel_safe"],
            "groups": stats["groups"],
        }

    @router.get("/mcp")
    async def mcp_status():
        cfg = deps.settings.get().get("server", {}).get("mcp", []) or []
        client_cfg = deps.settings.mcp_client_cfg().get("servers", []) or []
        connected = []
        if deps.mcp_hub is not None:
            for name in deps.mcp_hub.status():
                connected.append({
                    "name": name,
                    "tools": deps.mcp_hub.tool_names(name),
                })
        return {"configured": cfg, "mcp_client": client_cfg, "connected": connected}

    return router
