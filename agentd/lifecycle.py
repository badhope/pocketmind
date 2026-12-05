"""可注入的应用生命周期。

`create_app()` 只负责构造 store / scheduler / settings 并组装路由；启动与关闭
顺序（存储 → 档案/Skills/Mem0 → Checkpoint → 调度 → MCP → Telegram，反向关闭）
集中在这里。所有会变化的对象通过 getter 读取，测试或未来多实例场景可以注入
自己的依赖，而不必复刻一段 lifespan 闭包。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from .approval import ApprovalCenter
from .config import Settings
from .mcp import mcp_tool_risk
from .memory import Store
from .profile_memory import ProfileMemory
from .skills import SkillRegistry
from .tools import Tool, register, unregister

logger = logging.getLogger(__name__)
RECIPES: list[dict] = []


async def _quiet_await(fn, *args) -> None:
    """关闭阶段吞掉单个资源错误，避免一个 close 失败阻断其余回收。"""
    try:
        await fn(*args)
    except Exception as e:  # noqa: BLE001
        logger.warning("生命周期关闭步骤 %s 失败: %s", getattr(fn, "__name__", fn), e)


def _quiet_call(fn, *args) -> None:
    try:
        fn(*args)
    except Exception as e:  # noqa: BLE001
        logger.warning("生命周期关闭步骤 %s 失败: %s", getattr(fn, "__name__", fn), e)


async def _shutdown_workspace_tasks() -> None:
    from .workspace_tasks import get_manager

    await get_manager().shutdown()


async def _shutdown_workspace_terms() -> None:
    from .workspace_terms import get_hub

    await get_hub().shutdown()


async def _shutdown_mcp_client() -> None:
    from .mcp_client import shutdown_mcp_client

    await shutdown_mcp_client()


def load_recipes() -> None:
    """从仓库根 config/recipes.json 读入预设配方；缺失/损坏时置空列表。"""
    global RECIPES
    path = Path(__file__).resolve().parent.parent / "config" / "recipes.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        RECIPES = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
    except Exception:  # noqa: BLE001 —— 配方缺失不阻塞服务
        RECIPES = []


@dataclass(slots=True)
class LifecycleDeps:
    settings: Settings
    approval: ApprovalCenter
    get_store: Callable[[], Store]
    scheduler: Any
    is_mock: Callable[[], bool]
    get_tg_token: Callable[[], str]
    get_tg_chat_id: Callable[[], str]
    set_profile: Callable[[ProfileMemory | None], None]
    set_skills: Callable[[SkillRegistry | None], None]
    set_mem0: Callable[[Any], None]
    set_tg_gateway: Callable[[Any], None]
    set_mcp_hub: Callable[[Any], None]


def build_lifespan(deps: LifecycleDeps):
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """启动顺序：存储 → 档案/Skills/Mem0 → Checkpoint → 调度 → MCP → Telegram。"""
        store = deps.get_store()
        settings = deps.settings
        scheduler = deps.scheduler
        mock = deps.is_mock()
        async with AsyncExitStack() as stack:
            # 先登记回收再启动：start() 中途失败也会走 close，不泄漏句柄。
            stack.push_async_callback(_quiet_await, store.close)
            await store.start()
            try:
                mem_cfg = settings.memory_cfg()
                store.fts_page_size = int(mem_cfg.get("fts_page_size", 50) or 50)
                await store.cleanup_expired(int(mem_cfg.get("retention_days", 0) or 0))
            except Exception:  # noqa: BLE001 —— 清理失败不影响启动
                pass

            profile = ProfileMemory(settings.path.parent / "memory")
            deps.set_profile(profile)
            try:
                profile.register_tools()  # remember_fact（risk=write，经审批）
            except Exception as e:  # noqa: BLE001
                logging.getLogger(__name__).warning("remember_fact 工具注册失败（%s）", e)

            skills = SkillRegistry(settings.path.parent / "skills")
            deps.set_skills(skills)
            try:
                skills.register_tool()  # read_skill
            except Exception as e:  # noqa: BLE001
                logging.getLogger(__name__).warning("read_skill 工具注册失败（%s）", e)

            mem0 = None
            try:
                from .mem0_memory import create_mem0

                mem0 = create_mem0(settings, settings.path.parent / "mem0")
                if mem0 is not None and mem0.enabled():
                    print(f"[agentd] Mem0 本地记忆已启用（embed={mem0._embedding_model}）")
                else:
                    mem0 = None
                    print(
                        "[agentd] Mem0 未启用（pip install mem0ai chromadb fastembed；"
                        "或在 settings.mem0.enabled=true）"
                    )
            except Exception as e:  # noqa: BLE001 —— 不影响主服务
                mem0 = None
                print(f"[agentd] Mem0 初始化失败（不影响主服务）: {e}")
            deps.set_mem0(mem0)

            from .checkpoints import CheckpointStore, set_shared

            cs = CheckpointStore(settings.path.parent / "checkpoints.db")
            stack.push_async_callback(_quiet_await, cs.close)
            stack.callback(_quiet_call, set_shared, None)
            await cs.start()
            set_shared(cs)
            load_recipes()
            scheduler.start()
            stack.callback(_quiet_call, scheduler.shutdown)
            # 这些是懒加载的全局管理器；关闭时取当前实例，避免启动失败时无对象可关。
            stack.push_async_callback(_quiet_await, _shutdown_workspace_tasks)
            stack.push_async_callback(_quiet_await, _shutdown_workspace_terms)
            stack.push_async_callback(_quiet_await, _shutdown_mcp_client)

            try:
                from .mcp_client import init_mcp_client

                mcp_names: list[str] = []
                legacy: list[dict] = []
                if not mock:
                    for cfg in settings.get().get("server", {}).get("mcp", []) or []:
                        if isinstance(cfg, dict) and cfg.get("command"):
                            legacy.append({**cfg, "name": str(cfg.get("name") or "mcp")})
                hub = init_mcp_client(settings.mcp_client_cfg(), legacy)
                if hub is not None:
                    deps.set_mcp_hub(hub)
                    connected = await hub.connect_all()
                    logging.getLogger(__name__).info(
                        "MCP 客户端已连接 %d/%d 个外部服务", connected, hub.server_count
                    )
                    for tool in await hub.collect_tools():
                        tname = str(tool.get("name", ""))
                        if "." not in tname:
                            continue
                        server = str(tool.get("server") or tname.split(".", 1)[0])
                        tool_real = tname.split(".", 1)[1]
                        full = f"mcp__{server}__{tool_real}"

                        async def _mcp_client_handler(
                            server=server, tool_real=tool_real, hub=hub, **kwargs
                        ):
                            return await hub.call(f"{server}.{tool_real}", kwargs)

                        register(
                            Tool(
                                name=full,
                                description=f"[MCP:{server}] {(tool.get('description') or tool_real)[:160]}",
                                parameters=tool.get("input_schema")
                                or {"type": "object", "properties": {}},
                                risk=mcp_tool_risk(tool.get("annotations")),
                                handler=_mcp_client_handler,
                                summary=f"MCP {server} · {tool_real}",
                                timeout=60,
                                group="mcp",
                            )
                        )
                        if full not in mcp_names:
                            mcp_names.append(full)
                            stack.callback(_quiet_call, unregister, full)
            except Exception as exc:  # noqa: BLE001
                logging.getLogger(__name__).warning("MCP 客户端初始化失败（%s）", exc)

            tg_gateway = None
            try:
                from .telegram_gateway import TelegramGateway, should_start

                srv = settings.get().get("server", {})
                token = deps.get_tg_token() or str(srv.get("tg_token", ""))
                chat_id = deps.get_tg_chat_id() or str(srv.get("tg_chat_id", ""))
                if should_start(token, chat_id):
                    tg_gateway = TelegramGateway(
                        token=token,
                        chat_id=chat_id,
                        store=store,
                        settings=settings,
                        approval=deps.approval,
                        mock=mock,
                    )
                    deps.set_tg_gateway(tg_gateway)
                    stack.push_async_callback(_quiet_await, tg_gateway.stop)
                    await tg_gateway.start()
                    print(f"[agentd] Telegram gateway 已启动（chat_id={chat_id}）")
                else:
                    print("[agentd] 未配置 Telegram token/chat_id，跳过 Telegram gateway")
            except ImportError:
                print(
                    "[agentd] 未安装 python-telegram-bot，跳过 Telegram gateway"
                    "（pip install python-telegram-bot）"
                )
            except Exception as e:  # noqa: BLE001
                print(f"[agentd] Telegram gateway 启动失败（不影响主服务）: {e}")

            yield

    return lifespan
