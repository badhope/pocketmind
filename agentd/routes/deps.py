"""路由层共享的依赖容器。

`create_app()` 只负责构造一次 ApiDeps；各领域 router 通过闭包拿它，
不直接 import main，也不依赖 FastAPI 的全局单例。store / scheduler / MCP
等会随 lifespan 变化的对象一律用 getter，保证测试里替换 main.store 后路由
仍看到最新实例。
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException

from ..approval import ApprovalCenter
from ..config import Settings
from ..memory import Store


@dataclass(slots=True)
class ApiDeps:
    settings: Settings
    approval: ApprovalCenter
    runs: dict[str, dict]
    get_store: Callable[[], Store | None]
    get_scheduler: Callable[[], Any]
    get_mcp_hub: Callable[[], Any]
    get_profile: Callable[[], Any]
    get_skills: Callable[[], Any]
    get_mem0: Callable[[], Any]
    is_mock: Callable[[], bool]
    cancel_run: Callable[[str], bool]
    run_agent: Callable[[str, str], Coroutine[Any, Any, None]]
    new_run: Callable[..., dict]
    push_event: Callable[[dict | None, dict], None]
    checkpoint: Callable[[], AbstractAsyncContextManager[Any]]
    get_recipes: Callable[[], list[dict]]
    version: str
    app_name: str
    export_format_version: int

    @property
    def store(self) -> Store | None:
        return self.get_store()

    @property
    def scheduler(self) -> Any:
        return self.get_scheduler()

    @property
    def mcp_hub(self) -> Any:
        return self.get_mcp_hub()

    @property
    def profile(self) -> Any:
        return self.get_profile()

    @property
    def skills(self) -> Any:
        return self.get_skills()

    @property
    def mem0(self) -> Any:
        return self.get_mem0()

    @property
    def mock(self) -> bool:
        return self.is_mock()

    @property
    def recipes(self) -> list[dict]:
        return self.get_recipes()

    def need_store(self) -> Store:
        if self.store is None:
            raise HTTPException(503, "服务未就绪")
        return self.store

    async def session_store(self, sid: str) -> Store:
        st = self.need_store()
        if await st.get_session(sid) is None:
            raise HTTPException(404, "会话不存在")
        return st
