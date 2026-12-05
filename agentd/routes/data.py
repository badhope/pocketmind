"""整库导出 / 导入路由。"""
from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException

from . import validate_job_payload
from .deps import ApiDeps


def build_router(deps: ApiDeps) -> APIRouter:
    router = APIRouter()

    @router.get("/export")
    async def export_all():
        """导出全部数据（会话 + 消息 + 摘要归档 + 档案记忆 + 任务清单 + 知识库 + 定时任务）。

        承诺是「本机数据的完整备份」，因此本机数据必须齐全，否则换机/重装后无声丢失：
        结构化档案 USER/FACT、每会话任务清单、知识库条目，以及**摘要/归档记忆
        （memory 表）与定时任务** —— 后两者此前完全没导出，
        用户重装后会发现定时提醒全没了、长期记忆只剩最近一条，而导出文件看着「完整」。
        """
        import datetime

        prof = deps.profile.load() if deps.profile is not None else {}
        out: dict = {
            "app": "口袋智灵",
            "version": deps.version,
            # 备份格式版本：导入端据此判断「这份备份我认识吗」。
            # 缺失 = 历史备份，按 1 处理；大于当前值 = 新版本备份，导入端必须拒绝。
            "format_version": deps.export_format_version,
            "exported_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "settings": {
                "permission_mode": deps.settings.get().get("permission_mode", "approve"),
                "llm": {
                    k: v for k, v in deps.settings.get().get("llm", {}).items() if k != "api_key"
                },
                "user_prefs": deps.settings.get().get("user_prefs", ""),
            },
            # 结构化长期记忆原文（USER.md / FACT.md；不含 JOURNAL 事件日志）
            "memory_profile": {"user": prof.get("user") or "", "facts": prof.get("facts") or ""},
            "knowledge": [],
            "sessions": [],
            # 定时任务（会话级 + 全局）：重装后要能照原样恢复
            "jobs": [],
        }
        if deps.store is not None:
            out["knowledge"] = [
                {"id": k["id"], "title": k["title"], "content": k["content"],
                 "created_at": k["created_at"]}
                for k in await deps.store.kb_list()
            ]
            # 批量取回并**翻页取尽**：原来是「每个会话查 5 次」（500 会话 = 2500 次
            # 往返），后来改成 5 条聚合查询但仍然只取一页 —— 第 501 个会话静默丢失。
            # 现在 max_sessions 是总量上限、page_size 控制每批 SQL 的绑定参数个数：
            # Termux 自带 SQLite 的变量上限可能是 999，500 个会话拼进 IN 子句
            # 会直接报 "too many SQL variables"（这也是分页而非一次全量的硬理由）。
            bundle = await deps.store.export_bundle(
                max_sessions=500, max_messages=1000, page_size=100
            )
            out["exported_session_count"] = len(bundle["sessions"])
            out["export_truncated"] = len(bundle["sessions"]) >= 500
            for s in bundle["sessions"]:
                payload_s = bundle["by_session"].get(s["id"], {})
                msgs = [
                    {"role": m["role"], "content": m["content"], "meta": m.get("meta")}
                    for m in payload_s.get("messages", [])
                ]
                out["sessions"].append(
                    {
                        "id": s["id"],
                        "title": s["title"],
                        "created_at": s.get("created_at"),
                        "pinned": s.get("pinned", 0),
                        "message_count": len(msgs),
                        "todos": payload_s.get("todos", []),
                        "messages": msgs,
                        "summary": payload_s.get("summary"),
                        "archives": payload_s.get("archives", []),
                        "archived_upto": s.get("archived_upto", 0),
                    }
                )
            try:
                out["jobs"] = deps.scheduler.list()
            # aqg: top-level boundary —— 定时任务读不到不影响其余数据导出
            except Exception as e:  # noqa: BLE001
                logging.getLogger(__name__).warning("导出定时任务失败: %s", e)
        return out

    @router.post("/import")
    async def import_all(payload: dict):
        """从 /api/export 的备份文件恢复数据（换机 / 重装 / 误删）。

        语义是**合并**：同 id 会话跳过、知识库按内容去重，绝不覆盖本机现有数据。
        导入前先校验形状：一个随便的 JSON 打进来不能把库写坏；校验失败 400，
        并且什么都不写（不是「导入一半」）。
        """
        st = deps.need_store()
        if not isinstance(payload, dict):
            raise HTTPException(400, "备份文件必须是 JSON 对象")
        # 格式版本校验：在读任何数据之前先确认「这份备份我认识」。
        # 缺失视为 1（历史备份没有 format_version 字段）；
        # 未来版本（format_version > 当前）的备份可能带本版不理解的结构，
        # 猜着导入会写坏数据，必须明确拒绝并指路升级。
        fmt = payload.get("format_version", 1)
        if isinstance(fmt, bool) or not isinstance(fmt, int) or fmt < 1:
            raise HTTPException(400, f"format_version 必须是正整数，实际是 {fmt!r}")
        if fmt > deps.export_format_version:
            raise HTTPException(
                400,
                f"备份格式版本过新（{fmt} > 当前支持 {deps.export_format_version}）："
                "请先把本机 PocketMind 升级到与备份同版本再导入",
            )
        sessions = payload.get("sessions")
        if not isinstance(sessions, list):
            raise HTTPException(400, "备份文件缺少 sessions 数组（不是 PocketMind 的导出文件？）")
        if len(sessions) > 500:
            raise HTTPException(400, "单次最多导入 500 个会话，请拆分备份文件")
        try:
            stats = await st.import_bundle(payload)
        except Exception as e:  # noqa: BLE001 —— 解析/写入失败统一 400，不把半截状态留给用户
            raise HTTPException(400, f"导入失败：{type(e).__name__}: {e}") from None

        # 档案记忆（USER.md / FACT.md）：备份里的内容按行合并到本机，不覆盖已有画像
        prof = payload.get("memory_profile")
        if isinstance(prof, dict) and deps.profile is not None:
            try:
                user_md = str(prof.get("user") or "").strip()
                if user_md:
                    existing = deps.profile.load().get("user") or ""
                    # 用户画像用覆盖写：备份里的画像更完整（同一个人换机恢复），
                    # 但本机已有内容且不同则保留本机——避免导入旧备份冲掉新写的画像
                    if not existing.strip():
                        deps.profile.update_user(user_md)
                for line in str(prof.get("facts") or "").splitlines():
                    fact = line.strip().lstrip("-").strip()
                    if fact:
                        deps.profile.append_fact(fact)
            except Exception as e:  # noqa: BLE001 —— 档案合并失败不影响会话导入结果
                logging.getLogger(__name__).warning("导入档案记忆失败: %s", e)

        # 定时任务：备份里带 jobs 时按原样重建（已存在同名任务则跳过）
        jobs = payload.get("jobs")
        restored_jobs = 0
        if isinstance(jobs, list):
            existing_names = {j.get("name") for j in deps.scheduler.list()}
            for j in jobs:
                if not isinstance(j, dict) or j.get("name") in existing_names:
                    continue
                try:
                    norm = validate_job_payload({
                        "name": j.get("name", ""),
                        "trigger_type": j.get("trigger_type", "interval"),
                        "expr": str(j.get("expr", "")),
                        "message": j.get("message", ""),
                        "condition": j.get("condition") or "",
                        "enabled": False,  # 导入的任务默认停用：避免恢复瞬间把历史任务全部触发
                    })
                    deps.scheduler.create(norm)
                    restored_jobs += 1
                except Exception as e:  # noqa: BLE001 —— 单条任务坏了不阻断其余数据恢复
                    logging.getLogger(__name__).warning("导入定时任务失败 [%s]: %s", j.get("name"), e)
        stats["jobs"] = restored_jobs
        return {"ok": True, "imported": stats}

    return router
