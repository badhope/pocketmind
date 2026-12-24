"""HTTP/WebSocket 共用的同源与令牌校验。

抽成独立模块的原因：HTTP 路由只需在 protected router 上挂一次依赖，但 PTY
WebSocket 在握手阶段也必须做同一套判断；两边各写一份 hmac 逻辑迟早会漂移。
这里不引入第三方鉴权库，保持本机/局域网单令牌语义不变。
"""

from __future__ import annotations

import hmac
from collections.abc import Callable
from typing import Annotated
from urllib.parse import urlparse

from fastapi import Depends, HTTPException, Request, WebSocket
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import Settings

_LOOPBACK = {"localhost", "127.0.0.1", "::1"}
# 只用于 OpenAPI 生成安全方案；auto_error=False 让本机无令牌模式继续可用。
_BEARER = HTTPBearer(auto_error=False, description="Bearer 访问令牌")


def check_same_origin(request: Request | WebSocket) -> None:
    """拦掉浏览器发起的跨站请求；非浏览器客户端（无 Origin）照常放行。

    只比主机名、不比端口：本机可能通过 127.0.0.1 / localhost 的任意端口访问。
    Host 用中括号切分而不是 split(":")，否则 IPv6 的 [::1]:port 会被错切。
    """
    origin = request.headers.get("origin")
    if not origin:
        return
    host = request.headers.get("host", "").lower()
    if host.startswith("["):
        host = host[1 : host.find("]")] if "]" in host else ""
    else:
        host = host.split(":")[0]
    if not host:
        raise HTTPException(status_code=403, detail="跨站请求被拒绝")
    try:
        origin_host = (urlparse(origin).hostname or "").lower()
    except ValueError:
        origin_host = ""
    if not (origin_host == host or (origin_host in _LOOPBACK and host in _LOOPBACK)):
        raise HTTPException(status_code=403, detail="跨站请求被拒绝")


def token_matches(given: str, expected: str) -> bool:
    """常量时间比较；先编码 bytes，保证中文令牌不会触发 compare_digest 的 TypeError。"""
    try:
        return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))
    except (UnicodeError, TypeError):
        return False


def _settings_token(settings: Settings) -> str:
    return str(settings.get().get("server", {}).get("token", ""))


def make_check_token(settings: Settings) -> Callable[..., None]:
    """构造 FastAPI 依赖；函数名保持 check_token，便于既有测试与排障识别。"""

    def check_token(
        request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_BEARER)],
    ) -> None:
        check_same_origin(request)
        token = _settings_token(settings)
        if not token:
            return
        if credentials is None or not token_matches(credentials.credentials.strip(), token):
            raise HTTPException(status_code=401, detail="需要访问令牌")

    return check_token


async def require_websocket(websocket: WebSocket, settings: Settings) -> bool:
    """WebSocket 握手鉴权；失败时按 1008 关闭并返回 False。"""
    try:
        check_same_origin(websocket)
    except HTTPException:
        await websocket.close(code=1008, reason="跨站请求被拒绝")
        return False
    token = _settings_token(settings)
    if token and not token_matches(str(websocket.query_params.get("token", "")), token):
        await websocket.close(code=1008, reason="需要访问令牌")
        return False
    return True
