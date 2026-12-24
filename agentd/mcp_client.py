"""MCP Client：让 PocketMind 作为 MCP Client 接入外部 MCP Server。

1.9.3 起不再维护手写 `MCPClientWrapper`：`agentd.mcp.MCPClient`（官方 SDK
`ClientSession` 的薄封装）已经负责 stdio 子进程、协议协商、超时和关闭。
这里只保留两件事：

- 多 Server 路由（`<server>.<tool>` → 对应连接）；
- 把 SDK 的 `mcp_result` 归一化成内建工具常见的 `{ok, content}` 形状。

这样少约 100 行重复生命周期代码，也不会再出现“Wrapper 已 deprecated 却还在
自己 `__aenter__/__aexit__`”的错位。
"""
from __future__ import annotations

import logging

from .mcp import MCPClient

logger = logging.getLogger(__name__)


class MCPClientHub:
    """管理多个 stdio MCP Server；连接、工具发现、调用路由。"""

    def __init__(self, servers_cfg: list[dict], timeout: int = 15):
        self._clients: dict[str, MCPClient] = {}
        self._tool_cache: dict[str, list[dict]] = {}
        for s in servers_cfg:
            if not isinstance(s, dict) or not s.get("command"):
                continue
            name = str(s.get("name") or s["command"])
            self._clients[name] = MCPClient(
                name=name,
                command=str(s["command"]),
                args=list(s.get("args") or []),
                env=s.get("env") or None,
                timeout=timeout,
            )

    @property
    def server_count(self) -> int:
        return len(self._clients)

    async def connect_all(self) -> int:
        """连接所有 Server；单个失败只记日志，不阻塞其它 Server。"""
        ok = 0
        for name, client in self._clients.items():
            try:
                self._tool_cache[name] = await client.connect()
                ok += 1
                logger.info("MCP 客户端已连接：%s", name)
            except Exception as exc:  # noqa: BLE001 —— 连接失败不阻塞启动
                logger.warning("MCP 客户端连接失败 [%s]（%s）", name, exc)
        return ok

    async def collect_tools(self) -> list[dict]:
        """把缓存工具加上 `<server>.` 前缀，供 main.py 注册为 `mcp__server__tool`。"""
        out: list[dict] = []
        for server, tools in self._tool_cache.items():
            for t in tools:
                if not isinstance(t, dict) or not t.get("name"):
                    continue
                item = dict(t)
                item["name"] = f"{server}.{t['name']}"
                item["server"] = server
                out.append(item)
        return out

    async def call(self, tool_name: str, arguments: dict) -> dict:
        """按 `<server>.<tool>` 路由；结果保留旧 `{ok, content}` 形状。"""
        server, sep, real = tool_name.partition(".")
        if not sep or not server or not real:
            return {"error": f"非法 MCP 工具名：{tool_name}"}
        client = self._clients.get(server)
        if client is None:
            return {"error": f"未找到 MCP Server {server}"}
        result = await client.call_tool(real, arguments or {})
        if "mcp_result" in result:
            return {"ok": True, "content": [result["mcp_result"]]}
        return result

    async def close_all(self) -> None:
        for client in self._clients.values():
            await client.close()

    def status(self) -> dict:
        return {
            name: "connected" if c.connected else "disconnected"
            for name, c in self._clients.items()
        }

    def tool_names(self, server: str) -> list[str]:
        return [str(t.get("name", "")) for t in self._tool_cache.get(server, []) if t.get("name")]


# ---------- 进程级单例 ----------

_hub: MCPClientHub | None = None


def init_mcp_client(cfg: dict, extra_servers: list[dict] | None = None) -> MCPClientHub | None:
    """按 settings.mcp_client 初始化；额外兼容旧 server.mcp 配置。

    旧配置的 server.mcp 仍然受原开关（非 MOCK）控制，由调用方过滤后传入；
    两者走同一个 Hub，避免第二条 MCP 生命周期与重复注册代码。
    """
    global _hub
    servers = list(cfg.get("servers") or []) + list(extra_servers or [])
    if not cfg.get("enabled", False) and not extra_servers:
        return None
    if not servers:
        return None
    _hub = MCPClientHub(servers, timeout=cfg.get("timeout", 15))
    return _hub


async def shutdown_mcp_client() -> None:
    global _hub
    if _hub is not None:
        await _hub.close_all()
        _hub = None
