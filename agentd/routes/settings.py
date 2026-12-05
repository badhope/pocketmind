"""设置读写路由（含敏感字段打码）。"""
from __future__ import annotations

import os

from fastapi import APIRouter

from ..config import mask_key
from .deps import ApiDeps


def _drop_masked(target: dict, key: str, real: object) -> None:
    """GET 返回的是打码占位；前端原样回传时剔除，避免覆盖真实密钥。"""
    value = target.get(key)
    if isinstance(value, str) and (not value.strip() or value == mask_key(str(real or ""))):
        target.pop(key, None)


def build_router(deps: ApiDeps) -> APIRouter:
    router = APIRouter()

    @router.get("/settings")
    async def get_settings():
        # api_key / server.token / tg_token 统一打码（见 _masked_settings）
        from . import masked_settings
        return masked_settings(deps.settings.get())

    @router.put("/settings")
    async def put_settings(payload: dict):
        llm = payload.get("llm")
        if isinstance(llm, dict):
            _drop_masked(llm, "api_key", deps.settings.llm().get("api_key", ""))
        server = payload.get("server")
        if isinstance(server, dict):
            if isinstance(server.get("mcp"), list):
                # 只保留带 command 的条目；结构校验交给 pydantic。
                server["mcp"] = [
                    {"name": c.get("name", "mcp"), "command": c["command"], "args": c.get("args", [])}
                    for c in server["mcp"]
                    if isinstance(c, dict) and str(c.get("command", "")).strip()
                ]
            _drop_masked(server, "tg_token", deps.settings.get().get("server", {}).get("tg_token", ""))
            _drop_masked(server, "token", deps.settings.get().get("server", {}).get("token", ""))
        # permission_mode / agent_mode 非法值不写入（pydantic Literal 也会拒绝，这里显式兜底）
        if payload.get("permission_mode") is not None and payload["permission_mode"] not in ("auto", "approve", "chat"):
            payload.pop("permission_mode", None)
        if payload.get("agent_mode") is not None and payload["agent_mode"] not in ("plan", "act"):
            payload.pop("agent_mode", None)
        # 类型强制 / 范围收敛（temperature、max_tokens、approval_timeout、字符串截断等）
        # 全部由 pydantic 模型在 Settings.save() 内完成，不再手写 if/else clamp。
        deps.settings.save(payload)
        # 令牌状态机同步：
        #   - 保存了新令牌 → 清除 --clear-token 哨兵、同步 token 文件
        #     （start.sh / APK 壳都从文件读取，不同步会让壳拿到旧令牌 401）
        #   - 令牌为空（面板清空）→ 写哨兵，防止 start.sh 复活旧令牌
        try:
            new_token = str(deps.settings.get().get("server", {}).get("token", "")).strip()
            tf = deps.settings.path.parent / "token"
            sentinel = deps.settings.path.parent / ".token-cleared"
            if new_token:
                if sentinel.exists():
                    sentinel.unlink()
                if tf.read_text(encoding="utf-8").strip() != new_token:
                    tf.write_text(new_token, encoding="utf-8")
                    os.chmod(tf, 0o600)
            else:
                sentinel.write_text("cleared", encoding="utf-8")
        except OSError:
            pass
        # 与 GET 同一份打码逻辑：保存响应不得回传明文 server.token / tg_token
        from . import masked_settings
        return {"ok": True, "settings": masked_settings(deps.settings.get())}
    return router
