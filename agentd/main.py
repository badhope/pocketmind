"""口袋智灵 · agentd —— 手机上的本地智能体服务（单进程）。

启动：
  python -m agentd.main                     # 本机访问，端口 8787
  python -m agentd.main --lan               # 局域网访问（会要求设置访问令牌）
  python -m agentd.main --mock              # 离线 mock 模式（不调用 LLM，用于自测）

安全要点（对比旧实现的修复）：
  - 默认只绑 127.0.0.1；--lan 时强制要求 Bearer token；
  - 工具审批由服务端强制，approve 模式下写/危险操作必须用户确认；
  - GET /api/settings 只返回打码后的 API Key。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from .agent import Agent
from .approval import ApprovalCenter
from .config import Settings
from .mcp import mcp_tool_risk
from .memory import Store
from .notify import notify
from .profile_memory import ProfileMemory
from .skills import SkillRegistry
from .tools import Tool, register

VERSION = "1.9.8"
APP_NAME = "口袋智灵"

# 导出格式版本（/api/export 的 format_version 字段）。
# 只在「读取语义发生变化、旧版导入器会误解数据」时递增；纯增量字段（新增顶层键）
# 不需要递增 —— 导入端对未知键一律忽略，旧备份也能导入新版本。
# 导入规则：缺失视为 1（历史备份没有这个字段）；大于当前值 → 400，
# 提示先升级本机，绝不把更高版本的备份「猜」着导进去。
EXPORT_FORMAT_VERSION = 1

DIST = Path(__file__).parent / "web" / "dist"


# ---------- 应用全局状态 ----------
# 这些是模块级单例：run_agent / run_agent_for_job 必须是模块级函数（scheduler 触发时
# 经延迟导入调用），因此它们依赖的 store / runs / approval 也必须是模块级全局。
settings_mgr = Settings()
store: Store | None = None
mem0: Any = None  # Mem0Memory 实例（Optional，不启用时为 None）
profile: ProfileMemory | None = None  # 结构化长期记忆（USER/FACT 文件层）
skills: SkillRegistry | None = None   # SKILL.md 技能注册表
_scheduler: Any = None  # SchedulerService 实例


def _approval_timeout() -> int:
    """从 settings_mgr 读取审批超时（秒）。"""
    try:
        return int(settings_mgr.get().get("server", {}).get("approval_timeout", 120))
    except (TypeError, ValueError):
        return 120


def _approval_always_path() -> Path | None:
    """返回审批白名单持久化路径（agent 数据目录下）。"""
    try:
        return settings_mgr.path.parent / "approval_always.json"
    except Exception:
        return None


@asynccontextmanager
async def _checkpoint_session():
    """优先复用进程内 checkpoint 连接；未注入时退回一次性连接并保证关闭。"""
    from .checkpoints import CheckpointStore, get_shared

    cs = get_shared()
    if cs is not None:
        yield cs
        return
    cs = CheckpointStore(settings_mgr.path.parent / "checkpoints.db")
    await cs.start()
    try:
        yield cs
    finally:
        await cs.close()


approval = ApprovalCenter(timeout_cb=_approval_timeout, persist_path=_approval_always_path())
runs: dict[str, dict] = {}  # session_id -> {task, queue, pending}
MOCK = False
# Telegram 远程控制：CLI 覆盖值（为空则回落到 settings.server.tg_*）
TG_TOKEN: str = ""
TG_CHAT_ID: str = ""
tg_gateway = None  # TelegramGateway 实例（未启用时为 None）


def _new_run(queue: asyncio.Queue, pending: list[str] | None = None) -> dict:
    """统一的 run 记录结构。

    所有字段一次给全：此前两处字面量一个有 cancelled 一个没有，
    读的地方靠 .get("cancelled") 默认值兜着——能跑，但"取消语义"依赖默认值
    是很容易被后来者改错的写法（新增入口漏字段 → 取消失效）。
    """
    return {"task": None, "queue": queue, "pending": pending or [], "cancelled": False}


def emit_now(session_id: str):
    """取该会话的 SSE 事件队列，返回一个异步 emit 回调；无进行中任务时返回 None。"""
    q = runs.get(session_id, {}).get("queue")
    if q is None:
        return None

    async def _emit(ev: dict):
        q.put_nowait(ev)

    return _emit


def _notify_bg(title: str, content: str, persistent: bool = False) -> None:
    """后台发通知：notify() 内部是阻塞的 subprocess.run，绝不能在事件循环里直接调。

    丢线程池跑 + fire-and-forget，调用方不 await——这样在 CancelledError / 异常收尾
    路径里也不会因为再 await 而被二次取消打断。
    """
    try:
        asyncio.get_running_loop().create_task(
            asyncio.to_thread(notify, title, content, persistent)
        )
    except RuntimeError:
        notify(title, content, persistent)


async def run_agent(session_id: str, message: str) -> None:
    """处理一条用户消息：新会话自动命名 → Agent 循环 → 结束后续跑排队消息。"""
    _notify_bg("口袋智灵", f"正在处理：{message[:40]}", persistent=True)
    agent = None
    try:
        # store 在 lifespan 启动时创建，本函数只会于服务就绪后被调用；
        # assert 仅做 None 收窄（mypy），运行时恒为真
        assert store is not None
        # 未配置模型时快速失败并给出明确指引：否则 AsyncOpenAI 会拿默认 base_url
        # 打 api.openai.com 并重试，用户要对着「正在思考…」干等十几分钟才看到报错。
        # 注意必须放在 try 内：提前 return 也要走 finally（runs.pop + 续跑排队消息），
        # 否则该会话会一直留在 runs 里，后续每条消息都被判成「排队」而永不执行。
        if not MOCK and not settings_mgr.llm_ready():
            missing = "、".join(settings_mgr.llm_missing()) or "模型配置"
            note = f"（未能执行：尚未配置模型，缺少{missing}。请打开「设置 → 模型」填写后重试。）"
            # 用户消息先落库（正常路径由 Agent.chat 落库，这里提前返回，得自己记），
            # 再补一条说明；否则重开会话只剩「未能执行」而看不到用户说了什么。
            await store.add_message(session_id, "user", message)
            await store.add_message(session_id, "assistant", note)
            emit = emit_now(session_id)
            if emit:
                await emit(
                    {"type": "error", "message": f"尚未配置模型（缺少{missing}）：请打开「设置 → 模型」填写后重试。"}
                )
                await emit({"type": "done", "stop_reason": "unconfigured"})
            _notify_bg("口袋智灵 · 未配置模型", f"缺少{missing}", persistent=False)
            return
        # 新会话（尚无 user 消息）自动命名
        if await store.first_user_message(session_id) is None:
            try:
                title_agent = Agent(store, settings_mgr, mock=MOCK, mem0=mem0, profile=profile, skills=skills)
                try:
                    title = await title_agent.title_for(message)
                finally:
                    await title_agent.aclose()
                await store.touch_session(session_id, title or "新会话")
            except Exception:  # noqa: BLE001 —— 命名失败不阻塞
                pass
        agent = Agent(
            store, settings_mgr, mock=MOCK, mem0=mem0, profile=profile,
            skills=skills, deny_check=approval.is_auto_denied,
        )

        async def ask(tid: str, name: str, summary: str, risk: str) -> str:
            # 「始终拒绝」（全局黑名单）优先于一切：直接拒绝，不推审批卡、不注册 gate。
            # 与「始终允许」同理——否则用户会收到一张自己早已拒绝过的幽灵审批卡。
            if approval.is_auto_denied(name):
                return "deny"
            # 已「始终允许」的工具：不再弹审批卡、不注册 gate，直接放行。
            # 必须在 emit 之前判断——否则前端会收到一张早已自动批准的幽灵审批卡，
            # 用户点同意时 gate 已不存在（404），体验上是「卡了一下又消失」。
            if approval.is_auto_allowed(session_id, name) and risk != "danger":
                return "allow"
            emit = emit_now(session_id)
            if emit:
                await emit(
                    {"type": "approval", "id": tid, "name": name, "summary": summary, "risk": risk}
                )
                _notify_bg(
                    "口袋智灵 · 需要确认",
                    f"{summary}（{'危险' if risk == 'danger' else '需要' if risk == 'write' else '只读'}操作），去应用里处理",
                    persistent=True,
                )
            return await approval.ask(session_id, tid, name, summary=summary, risk=risk)

        await agent.chat(session_id, message, emit=emit_now(session_id), ask_approval=ask)
        _notify_bg("口袋智灵 · 完成", f"已处理：{message[:30]}", persistent=False)
    except asyncio.CancelledError:
        # 必须显式标记「本轮被取消」并 re-raise：
        # 旧实现吞掉 CancelledError 后任务正常结束，于是 finally 里
        # `run["task"].cancelled()` 恒为 False → pending 队列被当成「正常结束」继续续跑，
        # 用户的「停止」和「删除会话」都拦不住后续消息（删除后还会往已删会话里写数据）。
        run = runs.get(session_id)
        if run:
            run["cancelled"] = True
        q = runs.get(session_id, {}).get("queue")
        if q:
            q.put_nowait({"type": "error", "message": "已停止"})
        _notify_bg("口袋智灵", "已停止")
        raise
    except Exception as e:  # noqa: BLE001 —— 服务端兜底，不能静默
        q = runs.get(session_id, {}).get("queue")
        if q:
            q.put_nowait({"type": "error", "message": str(e)})
        # 异常信息可能含 API Key/内部路径，须脱敏后再通知
        err_raw = str(e)[:120]
        err_safe = re.sub(r'(api_key|token|secret|password)=[^\s&]+', r'\1=***', err_raw, flags=re.IGNORECASE)
        err_safe = re.sub(r'/data/[^\s]+', '/data/***', err_safe)
        err_safe = err_safe[:80]
        _notify_bg("口袋智灵 · 出错", err_safe)
    finally:
        # 关闭本 chat 的 LLM 连接池（AsyncOpenAI 内部 httpx client，防 FD 泄漏）
        if agent is not None:
            try:
                await agent.aclose()
            except Exception:  # noqa: BLE001
                pass
        run = runs.get(session_id)
        pending = (run or {}).get("pending", [])
        cancelled = bool(run and run.get("cancelled"))
        runs.pop(session_id, None)
        # 排队续跑：同一会话期间发来的消息在此自动执行。
        # 但若本轮是被外部取消（用户停止 / SSE 断开 / 删会话），则丢弃 pending，
        # 避免会话已删/已停还在后台偷偷续跑。
        # 还有一个更窄的窗口：本次 run 刚 pop、续跑尚未重建时 DELETE /sessions 到达，
        # cancel_run 拿不到旧 run 也就没置 cancelled —— 此时必须复查会话还在，
        # 否则续跑任务会往已删会话写消息。
        if pending and not cancelled:
            # finally 块不继承 try 内 assert 的收窄（异常可能在 assert 前抛出），需独立收窄
            assert store is not None
            still_exists = await store.get_session(session_id) is not None
        else:
            still_exists = False
        if pending and still_exists:
            nxt = pending.pop(0)
            queue2: asyncio.Queue = asyncio.Queue()
            runs[session_id] = _new_run(queue2, pending)
            task2 = asyncio.create_task(run_agent(session_id, nxt))
            runs[session_id]["task"] = task2


def cancel_run(session_id: str) -> bool:
    run = runs.get(session_id)
    if run:
        # 无论任务是否已在收尾，都要置位：决定「排队消息是否续跑」的是这个标志，
        # 不是 task 状态。删会话路径（main.py 的 DELETE /api/sessions）也依赖它。
        run["cancelled"] = True
        if run.get("task") and not run["task"].done():
            run["task"].cancel()
            return True
    return False


async def run_agent_for_job(session_id: str, message: str) -> None:
    """定时任务触发入口（scheduler._fire_job 经延迟导入调用本模块级函数）。

    会话不存在时自动新建；执行结果写入该会话，可在前端回看。之所以做成模块级顶层
    函数而非闭包，是因为它会被 APScheduler 的可 pickle 回调链路触达。
    """
    # store 在 lifespan 启动时创建；assert 仅做 None 收窄（mypy），运行时恒为真
    assert store is not None
    if not session_id or await store.get_session(session_id) is None:
        session_id = await store.create_session()
    # 必须用 _new_run()：这里此前是手写字面量且少了 "cancelled" 字段，靠
    # run_agent 里的 .get("cancelled") 默认值兜着——一旦默认值改掉，定时任务
    # 的「停止」就会失效（任务还在跑、取消标志读不到）。
    runs.setdefault(session_id, _new_run(asyncio.Queue()))
    await run_agent(session_id, message)


# ---------- Recipe 预设配方（config/recipes.json） ----------
# 在 lifespan 启动时一次性读入内存，避免在 async 路由里做阻塞的文件读取。
RECIPES: list[dict] = []


def _load_recipes() -> None:
    """从仓库根 config/recipes.json 读入预设配方；缺失/损坏时置空列表。"""
    global RECIPES
    p = Path(__file__).resolve().parent.parent / "config" / "recipes.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        RECIPES = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
    except Exception:  # noqa: BLE001 —— 配方缺失不阻塞服务
        RECIPES = []


# 从 settings 导入的 validate_job_payload / masked_settings 不再在本文件定义，
# 而是退居 routes 子包（可被独立单测直接 import）。
def create_app() -> FastAPI:
    global store
    store = Store(settings_mgr.path.parent / "agent.db")

    # ---------- 定时/条件触发（SQLAlchemyJobStore 持久化） ----------
    from .scheduler import SchedulerService

    scheduler_svc = SchedulerService(settings_mgr.path.parent / "jobs.db")
    # 同时注册到模块全局（供 /api/health 探活）
    global _scheduler
    _scheduler = scheduler_svc
    mcp_hub = None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """FastAPI 生命周期：替代已弃用的 @app.on_event。

        启动顺序：异步存储建连 → 恢复定时任务调度 → 接入 MCP 服务器；
        关闭顺序：停调度 → 断 MCP → 关异步存储。
        """
        nonlocal mcp_hub
        await store.start()  # P1-5：异步引擎建连 + WAL + 建表/回填
        # 按 memory.retention_days 清理过期记忆/消息（0 = 永久保留）
        try:
            mem_cfg = settings_mgr.memory_cfg()
            # FTS 回填批量跟随配置（小屏/慢存储可调小，减少启动卡顿）
            store.fts_page_size = int(mem_cfg.get("fts_page_size", 50) or 50)
            await store.cleanup_expired(int(mem_cfg.get("retention_days", 0) or 0))
        except Exception:  # noqa: BLE001 —— 清理失败不影响启动
            pass
        # ---- 结构化长期记忆（USER.md / FACT.md / JOURNAL.jsonl）----
        global profile, skills
        profile = ProfileMemory(settings_mgr.path.parent / "memory")
        try:
            profile.register_tools()  # remember_fact（risk=write，经审批）
        # aqg: top-level boundary —— 失败仅降级本能力
        except Exception as e:  # noqa: BLE001
            logging.getLogger(__name__).warning("remember_fact 工具注册失败（%s）", e)
        # ---- Skills：SKILL.md 渐进披露（目录不存在 = 空注册表，不报错）----
        skills = SkillRegistry(settings_mgr.path.parent / "skills")
        try:
            skills.register_tool()  # read_skill 工具（skill 数为 0 时也注册，便于用户放目录后立即生效）
        # aqg: top-level boundary —— 失败仅降级本能力
        except Exception as e:  # noqa: BLE001
            logging.getLogger(__name__).warning("read_skill 工具注册失败（%s）", e)
        # ---- Mem0 本地记忆（可选：未配置/依赖缺失时静默跳过）----
        global mem0
        try:
            from .mem0_memory import create_mem0
            mem0 = create_mem0(settings_mgr, settings_mgr.path.parent / "mem0")
            if mem0 is not None and mem0.enabled():
                print(f"[agentd] Mem0 本地记忆已启用（embed={mem0._embedding_model}）")
            else:
                mem0 = None
                print("[agentd] Mem0 未启用（pip install mem0ai chromadb fastembed；或在 settings.mem0.enabled=true）")
        except Exception as e:  # noqa: BLE001 —— 不影响主服务
            mem0 = None
            print(f"[agentd] Mem0 初始化失败（不影响主服务）: {e}")
        # 共享 CheckpointStore：整个进程复用一条连接，避免每次文件工具/undo/删会话
        # 都新建 aiosqlite 连接（CREATE TABLE + commit + dispose 的开销）
        from .checkpoints import CheckpointStore, set_shared

        cs = CheckpointStore(settings_mgr.path.parent / "checkpoints.db")
        await cs.start()
        set_shared(cs)
        _load_recipes()  # 读入预设配方（内存缓存，避免路由内阻塞读文件）
        scheduler_svc.start()
        # ---- MCP Client Hub：旧 server.mcp 与 mcp_client.servers 共用一条生命周期 ----
        try:
            from .mcp_client import init_mcp_client  # noqa: E402 — 失败时不阻塞启动
            legacy: list[dict] = []
            if not MOCK:
                for cfg in settings_mgr.get().get("server", {}).get("mcp", []) or []:
                    if isinstance(cfg, dict) and cfg.get("command"):
                        legacy.append({**cfg, "name": str(cfg.get("name") or "mcp")})
            hub = init_mcp_client(settings_mgr.mcp_client_cfg(), legacy)
            if hub is not None:
                mcp_hub = hub
                connected = await hub.connect_all()
                logging.getLogger(__name__).info("MCP 客户端已连接 %d/%d 个外部服务", connected, hub.server_count)
                # 把外部 MCP Server 的工具注册进工具注册表（统一纳入审批）
                for tool in await hub.collect_tools():
                    tname = str(tool.get("name", ""))
                    if "." not in tname:
                        continue
                    server = str(tool.get("server") or tname.split(".", 1)[0])
                    tool_real = tname.split(".", 1)[1]
                    full = f"mcp__{server}__{tool_real}"

                    async def _mcp_client_handler(server=server, tool_real=tool_real, hub=hub, **kwargs):
                        return await hub.call(f"{server}.{tool_real}", kwargs)

                    register(Tool(
                        name=full,
                        description=f"[MCP:{server}] {(tool.get('description') or tool_real)[:160]}",
                        parameters=tool.get("input_schema") or {"type": "object", "properties": {}},
                        # 风险按 MCP 注解分级（详见 mcp_tool_risk）：
                        # destructiveHint→danger；readOnlyHint 不降级，外部工具最低 write
                        risk=mcp_tool_risk(tool.get("annotations")),
                        handler=_mcp_client_handler,
                        summary=f"MCP {server} · {tool_real}",
                        timeout=60,
                        group="mcp",
                    ))
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).warning("MCP 客户端初始化失败（%s）", exc)

        # ---- Telegraph ----
        global tg_gateway
        try:
            from .telegram_gateway import TelegramGateway, should_start

            srv = settings_mgr.get().get("server", {})
            token = TG_TOKEN or str(srv.get("tg_token", ""))
            chat_id = TG_CHAT_ID or str(srv.get("tg_chat_id", ""))
            if should_start(token, chat_id):
                tg_gateway = TelegramGateway(
                    token=token,
                    chat_id=chat_id,
                    store=store,
                    settings=settings_mgr,
                    approval=approval,
                    mock=MOCK,
                )
                await tg_gateway.start()
                print(f"[agentd] Telegram gateway 已启动（chat_id={chat_id}）")
            else:
                print("[agentd] 未配置 Telegram token/chat_id，跳过 Telegram gateway")
        except ImportError:
            print(
                "[agentd] 未安装 python-telegram-bot，跳过 Telegram gateway（pip install python-telegram-bot）"
            )
        except Exception as e:  # noqa: BLE001 —— gateway 起不来绝不拖垮主服务
            print(f"[agentd] Telegram gateway 启动失败（不影响主服务）: {e}")
        yield
        # ---- 关闭 ----
        if tg_gateway is not None:
            try:
                await tg_gateway.stop()
            except Exception:  # noqa: BLE001
                pass
        scheduler_svc.shutdown()
        try:
            from .workspace_tasks import get_manager
            await get_manager().shutdown()
        except Exception:  # noqa: BLE001 —— 清理后台任务失败不阻塞关闭
            pass
        try:
            from .workspace_terms import get_hub
            await get_hub().shutdown()
        except Exception:  # noqa: BLE001 —— 清理 PTY 失败不阻塞关闭
            pass
        # MCP Client 关闭
        try:
            from .mcp_client import shutdown_mcp_client
            await shutdown_mcp_client()
        except Exception:  # noqa: BLE001
            pass
        try:
            set_shared(None)
            await cs.close()
        except Exception:  # noqa: BLE001
            pass
        if store is not None:
            await store.close()  # P1-5：关闭异步引擎连接

    app = FastAPI(title=APP_NAME, version=VERSION, lifespan=lifespan)

    # ---------- 请求体大小上限 ----------
    # /api/import 会接收整份备份 JSON，/api/chat 会接收最长 100KB 的消息。
    # 没有上限时，一个畸形请求（或恶意页面发起的同源请求）可以把内存打满。
    # 20MB 足够容纳导出全部会话的备份，同时给内存一个明确边界。
    MAX_BODY_BYTES = 20 * 1024 * 1024

    @app.middleware("http")
    async def _body_limit_mw(request, call_next):
        cl = request.headers.get("content-length")
        if cl is not None:
            try:
                if int(cl) > MAX_BODY_BYTES:
                    from fastapi.responses import JSONResponse

                    return JSONResponse({"detail": "请求体过大（上限 20MB）"}, status_code=413)
            except ValueError:
                pass
        return await call_next(request)

    # ---------- 运行指标（请求耗时/状态码/工具失败率） ----------
    # 用中间件而非每个端点装饰器：端点有 43 个，逐个加会漏；
    # 且中间件能统计到 404/500 这类"没有走到端点"的响应。
    @app.middleware("http")
    async def _metrics_mw(request, call_next):
        import time as _time

        from . import metrics as _m

        t0 = _time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            _m.record_request(request.method, request.url.path, 500, _time.perf_counter() - t0)
            _m.record_error("unhandled")
            raise
        _m.record_request(
            request.method, request.url.path, response.status_code, _time.perf_counter() - t0
        )
        return response

    # ---------- 速率限制（保护高频写端点） ----------
    from .rate_limit import mount_rate_limit
    mount_rate_limit(app)  # default 30 次/分钟，超 429

    # ---------- OpenTelemetry 可观测性（插桩 + tracer） ----------
    from .telemetry import setup_telemetry
    setup_telemetry(app, service_name=APP_NAME, version=VERSION)

    # ---------- CSRF / 跨站防护 ----------
    def check_same_origin(request: Request) -> None:
        """拦掉浏览器发起的跨站请求（**对所有方法**生效，不只是写方法）。

        为什么需要：本机模式下（无令牌）没有任何鉴权，而一部分写端点没有请求体 ——
        无 body 的 POST 属于 CORS simple request，**不触发预检**，
        于是手机浏览器打开任意恶意网页就能静默 POST /api/memory/reset
        （清空全部记忆）或 /api/recipes/<id>/apply（创建并启用定时任务）。
        非浏览器客户端（curl / 安卓 App / 测试脚本）不带 Origin，照常放行。

        为什么 GET 也校验：当前 GET 端点都是只读，跨站 GET 读不到响应内容
        （无 CORS 头）暂无实害；但同源判定对所有方法统一，未来新增带副作用的
        GET 端点时防线不会漏边。GET 只读端点被误拒的概率极低（同源的 GET
        浏览器会带 Origin，主机匹配即放行）。
        """
        origin = request.headers.get("origin")
        if not origin:
            return  # 非浏览器来源（curl / 安卓 App / 测试脚本都不带 Origin）
        # 有 Origin = 浏览器发起：只接受「同主机」的来源。
        # 判定只比主机名，不比端口：本机可能通过 127.0.0.1 / localhost 的
        # 任意端口（如旧版文档页）访问，这些都是同一台设备，安全上等价。
        # Host 头解析用中括号切分而非 split(":")：IPv6 写作 [::1]:port，
        # split 会把 [::1] 错切成 "["（::1 启动时合法浏览器请求被误拒）
        host = request.headers.get("host", "").lower()
        if host.startswith("["):
            host = host[1 : host.find("]")] if "]" in host else ""
        else:
            host = host.split(":")[0]
        if not host:
            raise HTTPException(status_code=403, detail="跨站请求被拒绝")
        try:
            from urllib.parse import urlparse

            origin_host = (urlparse(origin).hostname or "").lower()
        except ValueError:
            origin_host = ""
        # localhost / 127.0.0.1 / ::1 视为同一台设备
        # 注意：urlparse("http://[::1]").hostname 返回的是裸 "::1"（不带中括号），
        # 所以集合里放 "::1" 而不是 "[::1]"（带括号的写法永远匹配不上）
        loopback = {"localhost", "127.0.0.1", "::1"}
        same = origin_host == host or (origin_host in loopback and host in loopback)
        if not same:
            raise HTTPException(status_code=403, detail="跨站请求被拒绝")

    # ---------- 鉴权（局域网开启后强制） ----------
    def check_token(request: Request) -> None:
        check_same_origin(request)
        import hmac

        s = settings_mgr.get()
        token = str(s.get("server", {}).get("token", ""))
        if not token:
            return
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="需要访问令牌")
        given = auth[len("Bearer ") :].strip()
        # 必须先编码成 bytes 再比较：hmac.compare_digest 对含非 ASCII 的 str 会抛
        # TypeError（"comparing strings with non-ASCII characters is not supported"），
        # 那会让每个带 Authorization 的请求变成 500 —— 用户填过中文令牌后连设置页都打不开，
        # 且无法自行改回。字节比较对任意 UTF-8 输入都安全，且保持常量时间语义。
        try:
            same = hmac.compare_digest(given.encode("utf-8"), token.encode("utf-8"))
        except (UnicodeError, TypeError):
            same = False
        if not same:
            raise HTTPException(status_code=401, detail="需要访问令牌")

    # ---------- 路由分组 ----------
    from .routes import chat, data, jobs, memory, sessions, settings, system, tools
    from .routes.deps import ApiDeps

    deps = ApiDeps(
        settings=settings_mgr,
        approval=approval,
        runs=runs,
        get_store=lambda: store,
        get_scheduler=lambda: _scheduler,
        get_mcp_hub=lambda: mcp_hub,
        get_profile=lambda: profile,
        get_skills=lambda: skills,
        get_mem0=lambda: mem0,
        is_mock=lambda: MOCK,
        cancel_run=cancel_run,
        run_agent=run_agent,
        new_run=_new_run,
        checkpoint=_checkpoint_session,
        get_recipes=lambda: RECIPES,
        version=VERSION,
        app_name=APP_NAME,
        export_format_version=EXPORT_FORMAT_VERSION,
    )

    public_api = APIRouter(prefix="/api")
    protected_api = APIRouter(prefix="/api", dependencies=[Depends(check_token)])
    public_api.include_router(system.build_public_router(deps))
    protected_api.include_router(chat.build_router(deps))
    protected_api.include_router(sessions.build_router(deps))
    protected_api.include_router(jobs.build_router(deps))
    protected_api.include_router(system.build_router(deps))
    protected_api.include_router(memory.build_router(deps))
    protected_api.include_router(tools.build_router(deps))
    protected_api.include_router(data.build_router(deps))
    protected_api.include_router(settings.build_router(deps))

    # ---------- 开发工作区 ----------
    # 工作区接口只给已登录用户使用；路径 jail 与写权限在 routes/workspace.py 内。
    from .routes.workspace import router as workspace_router
    from .routes.workspace import serve_terminal

    protected_api.include_router(workspace_router, prefix="/workspace")
    app.include_router(public_api)
    app.include_router(protected_api)

    @app.websocket("/api/workspace/term")
    async def workspace_term(websocket: WebSocket):
        """PTY 终端：WebSocket 鉴权 + 同源校验，然后交给 workspace.serve_terminal。"""
        try:
            check_same_origin(websocket)  # type: ignore[arg-type]  # WebSocket 也有 headers
        except HTTPException:
            await websocket.close(code=1008, reason="跨站请求被拒绝")
            return
        import hmac

        token = str(settings_mgr.get().get("server", {}).get("token", ""))
        if token:
            given = str(websocket.query_params.get("token", ""))
            try:
                same = hmac.compare_digest(given.encode("utf-8"), token.encode("utf-8"))
            except (UnicodeError, TypeError):
                same = False
            if not same:
                await websocket.close(code=1008, reason="需要访问令牌")
                return
        await serve_terminal(websocket, str(websocket.query_params.get("cwd", ".")))

    # ---------- 静态前端 ----------
    if DIST.exists():
        app.mount("/", StaticFiles(directory=str(DIST), html=True), name="static")
    else:

        @app.get("/", include_in_schema=False)
        async def root_placeholder():
            return HTMLResponse(
                "<html><body style='font-family:sans-serif;background:#0f1115;color:#e4e4e7;padding:40px'>"
                "<h2>口袋智灵 服务已启动</h2>"
                "<p>前端尚未构建。在仓库根目录执行：</p>"
                "<pre>cd agentd/web && npm install && npm run build</pre>"
                "</body></html>"
            )

    return app


def _is_android_runtime() -> bool:
    """是否运行在 Android（Termux 或 APK 内嵌）上。

    判定依据：
      - 环境变量 PREFIX/HOME 指向 com.termux（Termux 标准形态）
      - 或 sys.platform == "android"（Chaquopy 等内嵌 Python 的形态）
      - 或 /system/build.prop 存在且含 ro.build.version.sdk（Android 内核）

    用途：决定是否强制回环鉴权。Android 的 127.0.0.1 是全机共享命名空间，
    与桌面「回环只有本用户可连」的安全假设完全不同，不能沿用同一默认值。
    """
    import sys as _sys

    prefix = os.environ.get("PREFIX", "") + os.environ.get("HOME", "")
    if "com.termux" in prefix:
        return True
    if _sys.platform == "android":
        return True
    try:
        with open("/system/build.prop", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if line.startswith("ro.build.version.sdk="):
                    return True
    except OSError:
        pass
    return False


def _rebuild_app_for_home() -> None:
    """--home 重定位：重建 approval 与 app，使 store/scheduler/checkpoints 跟随新数据目录。"""
    global approval, app, _scheduler
    if store is not None:
        try:
            asyncio.run(store.close())
        except Exception:
            pass
    if _scheduler is not None:
        try:
            _scheduler.shutdown()
        except Exception:
            pass
    approval = ApprovalCenter(timeout_cb=_approval_timeout, persist_path=_approval_always_path())
    app = create_app()
    import sys
    # 把重建后的 app 暴露为模块属性（供 uvicorn 动态引用）；ModuleType 未声明
    # 该属性，cast 为 Any 仅做类型收窄，运行时 cast 是恒等调用、零行为变更
    cast(Any, sys.modules[__name__]).app = app


def main():
    global MOCK, TG_TOKEN, TG_CHAT_ID
    parser = argparse.ArgumentParser(description="口袋智灵 agentd")
    parser.add_argument("--host", default=None, help="监听地址（默认 127.0.0.1，--lan 时 0.0.0.0）")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--lan", action="store_true", help="允许局域网访问（会校验访问令牌）")
    parser.add_argument("--mock", action="store_true", help="离线 mock 模式")
    parser.add_argument("--home", default=None, help="数据目录（默认 ~/.agent/termux-agent）")
    # Telegram 远程控制（可选）：命令行覆盖 settings 里的 server.tg_token / tg_chat_id
    parser.add_argument(
        "--tg-token", default=None, help="Telegram bot token（不填则读 settings.server.tg_token）"
    )
    parser.add_argument("--tg-chat-id", default=None, help="允许访问的 Telegram chat_id 白名单")
    parser.add_argument(
        "--mcp-server",
        action="store_true",
        help="以 stdio MCP server 模式启动（不启动 FastAPI，供 Claude Desktop/Cline 连接）",
    )
    parser.add_argument(
        "--clear-token",
        action="store_true",
        help="清除 config.json 里的访问令牌后退出（忘记令牌导致本机被锁死时的恢复入口）",
    )
    args = parser.parse_args()

    MOCK = args.mock
    if args.home:
        os.environ["AGENT_HOME"] = args.home
        # settings_mgr 是模块级单例，self.path 在 import 时就按当时的 AGENT_HOME 解析完了；
        # 只改环境变量不重定位，--home 会静默失效（配置与 *.db 仍写到默认目录）。
        settings_mgr.path = Path(args.home).expanduser() / "config.json"
    settings_mgr.load()
    # --home 重定位：模块底部 app = create_app() 已在 import 时用默认目录创建，
    # 这里重建 approval 与 app，使 store / scheduler / checkpoints 全部跟随新数据目录。
    if args.home:
        _rebuild_app_for_home()

    # 忘记令牌的恢复入口：本机直接 `python -m agentd.main --clear-token` 清掉后重启，
    # 不必手工编辑 config.json（此前唯一的出路是手改文件，普通手机用户做不到）。
    if args.clear_token:
        settings_mgr.save({"server": {"token": ""}})
        # 写哨兵文件：start.sh 看到它就不再注入 $DATA_DIR/token 的旧令牌。
        # 没有这一步，清除会被 token 文件"复活"——env_token 分支把旧令牌
        # 写回 config.json，用户以为清掉了，实际还在（第四轮 D4）。
        try:
            (settings_mgr.path.parent / ".token-cleared").write_text(
                "cleared", encoding="utf-8"
            )
        except OSError:
            pass
        print("[agentd] 已清除访问令牌（server.token）。重新启动即可无令牌访问；")
        print("[agentd] 若要对局域网暴露，请重新在「设置」里配置令牌，或用 AGENT_TOKEN 环境变量注入。")
        return

    # 部署引导：AGENT_TOKEN 仅用于「首次」写入访问令牌（docker/systemd 一键部署场景），
    # 已有令牌时以 config.json 为准，不覆盖用户改过的值。没有这一步，--lan 会在下面
    # 的安全校验里直接 SystemExit(1)，容器就会无限重启（DEPLOY.md 承诺的路径走不通）。
    env_token = os.environ.get("AGENT_TOKEN", "").strip()
    if env_token and not str(settings_mgr.get().get("server", {}).get("token", "")).strip():
        settings_mgr.save({"server": {"token": env_token}})
        print("[agentd] 已从环境变量 AGENT_TOKEN 初始化访问令牌（后续以 config.json 为准）")

    # Android/Termux：127.0.0.1 是**全机共享**的，不是"只有本进程能连"。
    # 若不带令牌启动，同机任意 App（含恶意应用）都能读写会话、调用 shell 工具。
    # 因此在这个平台上即使只监听回环也强制鉴权：
    #   - 已有令牌：照常
    #   - 没有令牌：自动生成一个随机令牌并落盘（600），用户无需输入；
    #     壳从同一个文件读取并注入 WebView。
    # 桌面/容器保持原行为（回环无需令牌），避免破坏本机开发与测试流程。
    if _is_android_runtime() and not str(settings_mgr.get().get("server", {}).get("token", "")).strip():
        import secrets as _secrets

        _tok = _secrets.token_hex(32)
        settings_mgr.save({"server": {"token": _tok}})
        try:
            _tf = settings_mgr.path.parent / "token"
            _tf.write_text(_tok, encoding="utf-8")
            os.chmod(_tf, 0o600)
        except OSError:
            pass
        print("[agentd] 已在 Android 上自动生成访问令牌（127.0.0.1 全机共享，必须鉴权）")

    # MCP server 独立模式：直接走 stdio，不启动 FastAPI
    if args.mcp_server:
        from .mcp_server import main as mcp_main

        mcp_main()
        return

    # 把 CLI 传入的 TG 配置存到模块全局，lifespan 启动时读取
    if args.tg_token:
        TG_TOKEN = args.tg_token
    if args.tg_chat_id:
        TG_CHAT_ID = args.tg_chat_id

    host = args.host or ("0.0.0.0" if args.lan else "127.0.0.1")
    # 判定依据是「最终是否对非本机地址开放」，而不是用户是否敲了 --lan：
    # 旧写法下 `--host 0.0.0.0` 能完全跳过下面的令牌强校验，而 check_token 在
    # token 为空时直接放行 —— 等于把整个 API（含 chat/export/settings）暴露给局域网。
    _local_only = host in ("127.0.0.1", "localhost", "::1")
    if not _local_only:
        s = settings_mgr.get()
        token = str(s.get("server", {}).get("token", "")).strip()
        if not token:
            print(
                f"✗ 安全策略：监听 {host}（非本机）必须配置访问令牌才能启动，"
                "否则局域网内任何设备都能调用本服务（含读取文件与执行命令）。"
            )
            print(
                "  请先设置 server.token（启动本机模式后，在页面「设置 → 局域网访问令牌」填入），"
            )
            print("  或为容器/服务注入环境变量 AGENT_TOKEN=<令牌>（首次启动会自动写入 config.json），再重试。")
            raise SystemExit(1)

    import uvicorn

    print(f"[agentd] 口袋智灵 v{VERSION} | mock={MOCK} | 监听 {host}:{args.port}")
    if MOCK:
        print(
            "[agentd] mock 模式：消息含 电池/短信/定位/剪贴板/传感器/通知/工具 等词会走工具链路，便于自测"
        )
    # 复用模块级 app（已由 uvicorn 导入时创建）；避免在 main() 里再次 create_app()
    # 导致 store / runs 等全局状态重复初始化（Python 会把 agentd.main 当新模块再跑一遍）。
    import __main__
    if hasattr(__main__, "app"):
        runner_app = __main__.app
    else:
        runner_app = create_app()
    uvicorn.run(runner_app, host=host, port=args.port, log_level="warning")


if __name__ == "__main__":
    # `python -m agentd.main` 时本模块以 __main__ 运行，全局 store/runs 都挂在它上面；
    # 而 scheduler._fire_job 触发时会 `from .main import run_agent_for_job`，若不做这步别名，
    # Python 会把 agentd.main 当一个全新模块再执行一遍，那个副本里 store=None，定时任务
    # 一触发就 AttributeError。这里强制让具名模块指向 __main__，两份代码共享同一份全局状态。
    import sys

    sys.modules["agentd.main"] = sys.modules[__name__]
    main()


# uvicorn agentd.main:app 入口（生产/开发服务器）
app = create_app()
