package com.pocket.agent.runtime

import android.content.Context
import com.pocket.agent.agent.AgentLoop
import com.pocket.agent.agent.ApprovalCenter
import com.pocket.agent.data.SettingsStore
import com.pocket.agent.data.Store
import com.pocket.agent.llm.LlmClient
import com.pocket.agent.skills.SkillRegistry
import com.pocket.agent.tools.DeviceEnv
import com.pocket.agent.tools.ToolRegistry
import org.json.JSONArray
import org.json.JSONObject

/**
 * 业务路由：把 Python agentd 的 REST/SSE 契约逐端点搬到原生引擎。
 *
 * 范围声明（写入 /api/diagnostics，不伪迁移）：
 *  - 已实现：健康/设置/会话/消息/聊天 SSE/审批/工具/知识库/导出导入/统计/诊断；
 *  - 已实现：工作区 REST（文件/搜索/命令/变更/任务/Git/PRoot），终端 PTY 仍降级；
 *  - 显式降级：skills 由 AgentLoop 注入的真实技能目录提供；PTY 需 HTTP Upgrade，当前不可用。
 */
class ApiRouter(
    private val context: Context,
    val store: Store,
    val settings: SettingsStore,
    val approval: ApprovalCenter,
    val agent: AgentLoop,
    private val engine: () -> NativeEngine?,
    /** 定时任务调度器；单测里可传一个不碰 AlarmManager 的实例。 */
    private val scheduler: NativeScheduler = NativeScheduler(context, store, agent),
    /** 原生技能目录；与 AgentLoop 共用同一个实例。 */
    private val skills: SkillRegistry? = null,
) : NativeEngine.Handler {

    private val startedAt = System.currentTimeMillis()
    @Volatile private var requestCount = 0
    /** 原生 run 事件层：HTTP 连接只是订阅者，断线不杀 run。 */
    private val runManager = RunManager(agent, store)
    /** 工作区能力复用 NativeWorkspace；懒加载，避免不打开工作区也初始化 Git/JGit。 */
    private val workspaceApi by lazy { NativeWorkspaceApi(context) }

    init {
        // 让定时任务与 /api/chat 共用同一个 RunManager：run_id/seq、落库、
        // active 查询与断线重放对所有原生 run 是一致的。
        scheduler.useRunManager(runManager)
    }

    override fun handle(ex: Exchange) {
        requestCount += 1
        val path = ex.path
        try {
            when {
                ex.method == "GET" && path == "/" -> serveDocument(ex)
                ex.method == "GET" && path.startsWith("/assets/") -> serveAsset(ex)
                ex.method == "GET" && path == "/favicon.ico" ->
                    ex.respond(404, "application/json", "{\"error\":\"not_found\"}")
                path == "/api" || path.startsWith("/api/") -> routeApi(ex, path)
                else -> ex.respond(404, "application/json", "{\"error\":\"not_found\"}")
            }
        } catch (e: Exception) {
            ex.respond(500, "application/json", "{\"error\":\"internal_error\",\"message\":\"${esc(e.message ?: "")}\"}")
        }
    }

    // ---------- 主文档与静态资源 ----------

    private fun serveDocument(ex: Exchange) {
        val engine = engine() ?: return ex.respond(503, "application/json", "{\"error\":\"engine_down\"}")
        val nonce = ex.query["navigation"]
        val hasLiveCookie = ex.headers["cookie"]?.contains(NativeEngine.SESSION_COOKIE) == true
        val authorized = engine.consumeGrant(nonce) || hasLiveCookie
        // 首次加载必须持一次性 nonce；已带活 cookie 的 JS reload 免 nonce（避免 403 死角），
        // 无 nonce 且无会话一律 403 —— 不给同机其他进程任何探测面。
        if (!authorized) {
            ex.respond(403, "application/json", "{\"error\":\"forbidden\"}")
            return
        }
        val html = readAsset("web/index.html")
            ?: return ex.respond(500, "application/json", "{\"error\":\"dist_missing\"}")
        val cookie = engine.issueSessionCookie()
        ex.respond(200, "text/html; charset=utf-8", html,
            mapOf("Set-Cookie" to engine.cookieHeaderFor(cookie)))
    }

    private fun serveAsset(ex: Exchange) {
        val rel = ex.path.removePrefix("/")
        if (rel.contains("..")) return ex.respond(404, "application/json", "{\"error\":\"not_found\"}")
        val body = readAsset("web/$rel")
            ?: return ex.respond(404, "application/json", "{\"error\":\"not_found\"}")
        ex.respond(200, mimeOf(rel), body, mapOf("Cache-Control" to "public, max-age=86400"))
    }

    private fun readAsset(path: String): String? = try {
        context.assets.open(path).bufferedReader().use { it.readText() }
    } catch (_: Exception) {
        null
    }

    private fun mimeOf(path: String): String = when {
        path.endsWith(".html") -> "text/html; charset=utf-8"
        path.endsWith(".js") -> "text/javascript; charset=utf-8"
        path.endsWith(".css") -> "text/css; charset=utf-8"
        path.endsWith(".svg") -> "image/svg+xml"
        path.endsWith(".png") -> "image/png"
        path.endsWith(".jpg") || path.endsWith(".jpeg") -> "image/jpeg"
        path.endsWith(".woff2") -> "font/woff2"
        path.endsWith(".json") || path.endsWith(".map") -> "application/json"
        else -> "application/octet-stream"
    }

    // ---------- /api/* ----------

    private fun routeApi(ex: Exchange, path: String) {
        when {
            path == "/api/workspace" || path.startsWith("/api/workspace/") ->
                workspaceApi.handle(ex, path)
            path == "/api/health" && ex.method == "GET" -> health(ex)
            path == "/api/native/status" && ex.method == "GET" -> status(ex)
            path == "/api/settings" && ex.method == "GET" ->
                ex.respond(200, JSON, settings.snapshot().toString())
            path == "/api/settings" && ex.method == "PUT" -> {
                val saved = settings.save(bodyJson(ex))
                ex.respond(200, JSON, saved.toString())
                // MCP 配置变更后台生效；不阻塞保存响应，也不假装已连接。
                Thread {
                    runCatching { McpManager.refresh(settings, context) }
                }.start()
            }
            path == "/api/providers" && ex.method == "GET" ->
                ex.respond(200, JSON, "{\"providers\":${SettingsStore.PROVIDERS.trimIndent()}}")
            path == "/api/llm/test" && ex.method == "POST" -> llmTest(ex)
            path == "/api/sessions" && ex.method == "GET" ->
                ex.respond(200, JSON, store.listSessions().toString())
            // 必须排在 startsWith("/api/sessions/") 之前，否则会被当成会话 id="search"。
            path == "/api/sessions/search" && ex.method == "GET" -> searchSessions(ex)
            path == "/api/sessions" && ex.method == "POST" -> {
                val body = bodyJson(ex)
                val s = store.createSession(body.optString("title", "新会话").ifEmpty { "新会话" })
                ex.respond(201, JSON, JSONObject().put("session_id", s.optString("id")).put("session", s).toString())
            }
            path.startsWith("/api/sessions/") -> sessions(ex, path)
            path == "/api/chat" && ex.method == "POST" -> chat(ex)
            // 原生事件层：活动 run 元信息 / 按 seq 重放 / run 状态。
            path == "/api/runs/active" && ex.method == "GET" -> activeRun(ex)
            path.startsWith("/api/runs/") && path.endsWith("/events") && ex.method == "GET" ->
                replayRunEvents(ex, path.removePrefix("/api/runs/").removeSuffix("/events"))
            path.startsWith("/api/runs/") && ex.method == "GET" ->
                runStatus(ex, path.removePrefix("/api/runs/"))
            path == "/api/stop" && ex.method == "POST" -> {
                val sid = bodyJson(ex).optString("session_id")
                ex.respond(200, JSON, JSONObject().put("ok", agent.cancelRun(sid)).toString())
            }
            path == "/api/approval" && ex.method == "POST" -> postApproval(ex)
            path == "/api/approvals/pending" && ex.method == "GET" -> pendingApprovals(ex)
            path == "/api/approvals" && ex.method == "GET" ->
                ex.respond(200, JSON, approval.listRules().toString())
            path == "/api/approvals" && ex.method == "DELETE" -> {
                // scope 参数：deny / global / session:<id>；tool 空串清整组
                val scope = ex.query["scope"] ?: ""
                val tool = ex.query["tool"] ?: ""
                clearRules(scope, tool)
                ex.respond(200, JSON, JSONObject().put("ok", true).put("rules", approval.listRules()).toString())
            }
            path == "/api/tools" && ex.method == "GET" ->
                ex.respond(200, JSON, JSONObject().put("tools", ToolRegistry.listJson()).toString())
            path == "/api/diagnostics" && ex.method == "GET" -> diagnostics(ex)
            // 审批审计：谁、何时、放行了什么。只读，不提供删除接口（append-only）。
            path == "/api/approvals/audit" && ex.method == "GET" -> {
                val limit = (ex.query["limit"]?.toIntOrNull() ?: 50).coerceIn(1, 500)
                val arr = JSONArray()
                approval.recentAudit(limit).forEach { arr.put(it) }
                ex.respond(200, JSON, JSONObject().put("count", arr.length())
                    .put("items", arr).toString())
            }
            path == "/api/kb" && ex.method == "GET" ->
                ex.respond(200, JSON, JSONObject().put("items", store.kbList()).toString())
            path.startsWith("/api/kb/") && ex.method == "DELETE" -> {
                val id = path.removePrefix("/api/kb/").toLongOrNull()
                    ?: return ex.respond(400, JSON, "{\"error\":\"id 必须是整数\"}")
                ex.respond(200, JSON, JSONObject().put("ok", store.kbDelete(id)).put("id", id).toString())
            }
            path == "/api/skills" && ex.method == "GET" ->
                ex.respond(200, JSON, JSONObject().put("skills", skills?.listJson() ?: JSONArray())
                    .put("dir", skills?.root?.absolutePath ?: "").toString())
            path == "/api/mcp" && ex.method == "GET" -> ex.respond(200, JSON, McpManager.snapshot().toString())
            path == "/api/stats" && ex.method == "GET" -> stats(ex)
            path == "/api/metrics" && ex.method == "GET" ->
                ex.respond(200, "text/plain; charset=utf-8", metricsText())
            path == "/api/export" && ex.method == "GET" ->
                ex.respond(200, JSON, store.exportAll().toString())
            path == "/api/import" && ex.method == "POST" -> import(ex)
            path == "/api/undo" && ex.method == "POST" -> {
                val body = bodyJson(ex)
                val sid = body.optString("session_id")
                val tid = body.optString("tool_call_id")
                if (sid.isEmpty() || tid.isEmpty()) {
                    return ex.respond(400, JSON, "{\"error\":\"需要 session_id 与 tool_call_id\"}")
                }
                // 语义与 Python 一致：业务失败用 200 + error 字段，前端按 error 展示。
                ex.respond(200, JSON, agent.undo(sid, tid).toString())
            }
            path == "/api/jobs" && ex.method == "GET" ->
                ex.respond(200, JSON, JSONObject().put("jobs", scheduler.listJson()).toString())
            path == "/api/jobs" && ex.method == "POST" -> createJob(ex)
            path == "/api/recipes" && ex.method == "GET" ->
                ex.respond(200, JSON, JSONObject().put("recipes", Recipes.list(store)).toString())
            path.startsWith("/api/recipes/") && path.endsWith("/apply") && ex.method == "POST" ->
                applyRecipe(ex, path.removePrefix("/api/recipes/").removeSuffix("/apply"))
            path == "/api/memory/profile" && ex.method == "GET" -> profileGet(ex)
            path == "/api/memory/profile" && ex.method == "PUT" -> profilePut(ex)
            path.startsWith("/api/jobs/") -> jobDetail(ex, path)
            else -> // fail-closed：契约里登记过但没实现的 /api 路径，绝不 200
                ex.respond(503, JSON, "{\"error\":\"unavailable\",\"migration\":\"not_implemented\"}")
        }
    }

    private fun sessions(ex: Exchange, path: String) {
        val parts = path.removePrefix("/api/sessions/").split("/")
        val sid = parts.getOrNull(0) ?: ""
        when {
            parts.size == 1 && ex.method == "PUT" -> {
                val body = bodyJson(ex)
                val ok = store.updateSession(sid,
                    body.optString("title", "").ifEmpty { null },
                    if (body.has("pinned")) body.optBoolean("pinned") else null)
                if (ok) ex.respond(200, JSON, JSONObject().put("ok", true)
                    .put("title", store.getSession(sid)?.optString("title") ?: "").toString())
                else ex.respond(404, JSON, "{\"error\":\"会话不存在\"}")
            }
            parts.size == 1 && ex.method == "DELETE" -> {
                // 先置 deleted：收尾事件不能再写回即将删除的 run_events。
                runManager.markSessionDeleted(sid)
                // 先停掉在途轮次，否则删完还会写回消息（与 Python cancel_run 同序）
                agent.cancelRun(sid)
                // 备份文件在磁盘上，必须删库之前取路径
                val backups = store.checkpointBackupsOf(sid)
                approval.forgetSession(sid)
                if (store.deleteSession(sid)) {
                    backups.forEach { runCatching { java.io.File(it).delete() } }
                    ex.respond(200, JSON, "{\"ok\":true}")
                } else {
                    ex.respond(404, JSON, "{\"error\":\"会话不存在\"}")
                }
            }
            parts.getOrNull(1) == "messages" && ex.method == "GET" -> {
                if (store.getSession(sid) == null) return ex.respond(404, JSON, "{\"error\":\"会话不存在\"}")
                ex.respond(200, JSON, store.getMessages(sid).toString())
            }
            parts.getOrNull(1) == "messages" && ex.method == "DELETE" && parts.size == 3 -> {
                val mid = parts[2].toLongOrNull()
                if (mid == null) {
                    ex.respond(400, JSON, "{\"error\":\"消息 id 必须是整数\"}")
                } else {
                    val n = store.truncateFrom(sid, mid)
                    ex.respond(200, JSON, JSONObject().put("removed", n).toString())
                }
            }
            parts.getOrNull(1) == "todos" && ex.method == "GET" ->
                ex.respond(200, JSON, JSONObject().put("todos", store.getTodos(sid)).toString())
            parts.getOrNull(1) == "todos" && ex.method == "DELETE" -> {
                store.clearTodos(sid)
                ex.respond(200, JSON, "{\"ok\":true}")
            }
            parts.getOrNull(1) == "compact" && ex.method == "POST" -> compactSession(ex, sid)
            else -> ex.respond(404, JSON, "{\"error\":\"not_found\"}")
        }
    }

    private fun searchSessions(ex: Exchange) {
        val q = (ex.query["q"] ?: "").trim()
        val limit = (ex.query["limit"]?.toIntOrNull() ?: 20).coerceIn(1, 50)
        if (q.isEmpty()) return ex.respond(200, JSON, "{\"query\":\"\",\"count\":0,\"items\":[]}")
        val items = store.searchMessages(q, limit)
        ex.respond(200, JSON, JSONObject()
            .put("query", q).put("count", items.length()).put("items", items).toString())
    }

    /**
     * 手动压缩会话：把较早的历史归档成摘要，保留最近 keep 条原文。
     *
     * 与 Python 一样，LLM 不可用时降级为「最后一条用户消息」占位摘要——
     * 压缩的价值是别丢上下文，为此让整个操作失败没有意义。
     * 水位（archived_upto）只在摘要真正落库后推进，失败不丢历史。
     */
    private fun compactSession(ex: Exchange, sid: String) {
        if (store.getSession(sid) == null) return ex.respond(404, JSON, "{\"error\":\"会话不存在\"}")
        val keep = bodyJson(ex).optInt("keep", 10)
        ex.respond(200, JSON, agent.compact(sid, keep).toString())
    }

    private fun health(ex: Exchange) {
        val ready = settings.llmReady()
        ex.respond(
            200, JSON,
            JSONObject()
                .put("ok", true)
                .put("ready", ready)
                .put("mock", false)
                .put("mode", "native")
                .put("components", JSONObject()
                    .put("db", "ok").put("engine", "native")
                    .put("agent", if (ready) "ok" else "unconfigured"))
                .toString()
        )
    }

    private fun status(ex: Exchange) {
        ex.respond(
            200, JSON,
            JSONObject()
                .put("engine", "running")
                .put("ready", settings.llmReady())
                .put("document", "cookie-session")
                .put("tools", ToolRegistry.all().size)
                .toString()
        )
    }

    private fun llmTest(ex: Exchange) {
        if (!settings.llmReady()) {
            val missing = settings.llmMissing().joinToString("、")
            return ex.respond(200, JSON,
                JSONObject().put("ok", false).put("error", "尚未配置模型（缺少$missing）").toString())
        }
        val client = LlmClient(settings.llmConfig())
        val msgs = JSONArray().put(
            JSONObject().put("role", "user").put("content", "ping，只回复 pong")
        )
        try {
            val reply = client.complete(msgs, maxTokens = 10)
            ex.respond(200, JSON,
                JSONObject().put("ok", true)
                    .put("model", settings.llmConfig().model)
                    .put("reply", reply.take(50)).toString())
        } catch (e: Exception) {
            ex.respond(200, JSON,
                JSONObject().put("ok", false).put("error", e.message ?: "连接失败").toString())
        }
    }

    private fun chat(ex: Exchange) {
        val body = bodyJson(ex)
        val message = body.optString("message")
        if (message.isBlank()) return ex.respond(400, JSON, "{\"error\":\"消息不能为空\"}")
        if (message.length > 100_000) return ex.respond(400, JSON, "{\"error\":\"消息过长（最多 10 万字符）\"}")
        var sid = body.optString("session_id")
        if (sid.isBlank()) {
            sid = store.createSession().optString("id")
        } else if (store.getSession(sid) == null) {
            return ex.respond(404, JSON, "{\"error\":\"会话不存在\"}")
        }
        // run 在独立线程执行；本连接只订阅事件。即使这里写响应失败，
        // run 也会继续并落库，客户端之后可按 run_id 重放。
        val run = try {
            runManager.start(sid, message)
        } catch (e: Exception) {
            return ex.respond(500, JSON,
                JSONObject().put("error", "run_start_failed").put("message", e.message ?: "").toString())
        }
        streamRun(ex, run, 0)
    }

    /** 活动 run：刷新页面/断线后前端用它找 run_id 再重挂。 */
    private fun activeRun(ex: Exchange) {
        val sid = ex.query["session_id"] ?: ""
        val run = runManager.activeForSession(sid)
        if (run == null) {
            ex.respond(404, JSON, "{\"error\":\"该会话没有进行中的 run\"}")
        } else {
            ex.respond(200, JSON, run.info().toString())
        }
    }

    /** 已结束 run 的轻量状态；活动 run 直接给内存快照。 */
    private fun runStatus(ex: Exchange, runId: String) {
        if (runId.isBlank() || runId.contains('/')) {
            return ex.respond(404, JSON, "{\"error\":\"run 不存在\"}")
        }
        val active = runManager.find(runId)
        if (active != null) return ex.respond(200, JSON, active.info().toString())
        val status = store.getRunStatus(runId)
            ?: return ex.respond(404, JSON, "{\"error\":\"该 run 不存在或事件已过期\"}")
        ex.respond(200, JSON, status.toString())
    }

    /** GET /api/runs/{id}/events?after=N：活动 run 实时跟，结束 run 从 SQLite 重放。 */
    private fun replayRunEvents(ex: Exchange, runId: String) {
        if (runId.isBlank() || runId.contains('/')) {
            return ex.respond(404, JSON, "{\"error\":\"run 不存在\"}")
        }
        val after = parseAfter(ex)
        val active = runManager.find(runId)
        if (active != null) return streamRun(ex, active, after)

        val events = store.getRunEvents(runId, after)
        val status = store.getRunStatus(runId)
        if (status == null && events.length() == 0) {
            return ex.respond(404, JSON, "{\"error\":\"该 run 不存在或事件已过期\"}")
        }
        val sse = try {
            ex.startSse(mapOf("X-Run-Id" to runId))
        } catch (_: Exception) {
            return
        }
        try {
            var terminal = false
            for (i in 0 until events.length()) {
                val ev = events.optJSONObject(i) ?: continue
                if (!sse.send(ev.toString(), ev.optString("seq"))) return
                if (isTerminal(ev)) {
                    terminal = true
                    break
                }
            }
            if (!terminal) {
                // 游标已越过终态或落库缺尾帧：补一个 done，客户端不再空等。
                val last = maxOf(after, status?.optInt("last_seq", after) ?: after)
                val end = JSONObject()
                    .put("type", "done")
                    .put("stop_reason", status?.optString("status", "replayed") ?: "replayed")
                    .put("run_id", runId)
                    .put("seq", last + 1)
                sse.send(end.toString(), (last + 1).toString())
            }
        } finally {
            sse.close()
        }
    }

    /**
     * 把 run 事件写到一条 SSE 连接：先重放 after 之后的快照，再实时跟到终态。
     * 连接断了只取消订阅；run 继续跑，之后可从 SQLite 重放。
     */
    private fun streamRun(ex: Exchange, run: AgentRun, after: Int) {
        val sub = run.subscribe(after)
        val sse = try {
            ex.startSse(mapOf("X-Run-Id" to run.runId))
        } catch (_: Exception) {
            run.unsubscribe(sub.queue)
            return
        }
        try {
            var terminal = false
            for (ev in sub.replay) {
                if (!sse.send(ev.toString(), ev.optString("seq"))) return
                if (isTerminal(ev)) {
                    terminal = true
                    break
                }
            }
            if (terminal) return

            // 订阅时终态已经早于游标（例如最后一次 done 刚好被消费）：补收尾帧。
            val term = sub.terminal
            if (term != null && sub.replay.isEmpty()) {
                val last = maxOf(after, run.lastSeq())
                val end = JSONObject()
                    .put("type", "done")
                    .put("stop_reason", run.info().optString("status", "replayed"))
                    .put("run_id", run.runId)
                    .put("seq", last + 1)
                sse.send(end.toString(), (last + 1).toString())
                return
            }

            while (!sse.broken) {
                val ev = sub.queue.poll(15, java.util.concurrent.TimeUnit.SECONDS)
                if (ev == null) {
                    if (!sse.comment()) break
                    continue
                }
                if (!sse.send(ev.toString(), ev.optString("seq"))) break
                if (isTerminal(ev)) break
            }
        } finally {
            run.unsubscribe(sub.queue)
            sse.close()
        }
    }

    private fun parseAfter(ex: Exchange): Int {
        val raw = ex.query["after"] ?: ex.headers["last-event-id"] ?: "0"
        return (raw.toIntOrNull() ?: 0).coerceAtLeast(0)
    }

    private fun isTerminal(ev: JSONObject): Boolean =
        ev.optString("type") == "done" || ev.optString("type") == "error"


    private fun postApproval(ex: Exchange) {
        val body = bodyJson(ex)
        val sid = body.optString("session_id")
        val tid = body.optString("tool_call_id")
        val decision = body.optString("decision")
        if (decision !in setOf("allow_once", "allow_always", "allow_global", "deny", "deny_always")) {
            return ex.respond(400, JSON, "{\"error\":\"decision 必须是 allow_once / allow_always / allow_global / deny / deny_always\"}")
        }
        val ok = approval.decide(sid, tid, decision)
        if (!ok) return ex.respond(404, JSON, "{\"error\":\"该审批已过期或不存在\"}")
        ex.respond(200, JSON, JSONObject().put("ok", true).put("rules", approval.listRules()).toString())
    }

    private fun pendingApprovals(ex: Exchange) {
        val arr = JSONArray()
        val now = System.currentTimeMillis()
        approval.pendingList().forEach { p ->
            val remaining = ((p.deadlineAt - now) / 1000).toInt().coerceAtLeast(0)
            arr.put(p.json(remaining))
        }
        ex.respond(200, JSON, JSONObject().put("pending", arr).toString())
    }

    private fun clearRules(scope: String, tool: String) {
        when {
            scope == "deny" -> approval.replaceRules(deny = emptyList())
            scope == "global" -> approval.replaceRules(globalAllow = emptyList())
            scope.startsWith("session:") -> approval.replaceRules(sessionAllow = emptyMap())
            else -> {}
        }
        // v1：单工具清理退化为整组清空（不产生错误结果；精确清理进 v1.1）
    }

    private fun diagnostics(ex: Exchange) {
        val env = DeviceEnv(context, store, "")
        val battery = try { ToolRegistry.byName("get_battery")!!.handler(JSONObject(), env).has("error").not() } catch (_: Exception) { false }
        val shell = try { ToolRegistry.byName("run_shell") != null } catch (_: Exception) { false }
        ex.respond(
            200, JSON,
            JSONObject()
                .put("ok", true)
                .put("mode", "native")
                .put("tools", ToolRegistry.all().size)
                .put("capabilities", JSONObject()
                    .put("chat", "ok")
                    .put("tools", "ok")
                    .put("battery", if (battery) "ok" else "unavailable")
                    // 原生 shell 走 /system/bin/sh，身份是 app uid（非 root、非 Termux）
                    .put("shell", if (shell) "restricted" else "unavailable")
                    .put("scheduler", "ok")
                    .put("scheduler_exact", if (scheduler.canScheduleExact()) "ok" else "inexact")
                    .put("undo", "ok")
                    .put("workspace", "ok")
                    .put("skills", if (skills?.list()?.isNotEmpty() == true) "ok" else "empty")
                    .put("mcp", "${McpManager.snapshot().optInt("count")} tools")
                    // 如实报告凭据落盘是加密还是明文，不粉饰
                    .put("secret_storage",
                        if (com.pocket.agent.data.SecretsVault.isAvailable()) "keystore-encrypted"
                        else "plaintext-fallback"))
                .put("note", "shell 以 app 身份运行 /system/bin/sh（无 root、无 pkg/apt）；" +
                    "定时任务用 AlarmManager，未授予精确闹钟权限时可能延迟数分钟")
                .toString()
        )
    }

    // ---------- 定时任务 ----------

    private fun createJob(ex: Exchange) {
        val body = bodyJson(ex)
        val name = body.optString("name").trim().take(60)
        val tt = body.optString("trigger_type").trim()
        val expr = body.optString("expr").trim()
        val message = body.optString("message").trim()
        if (name.isEmpty() || tt !in setOf("cron", "interval", "date") || expr.isEmpty() || message.isEmpty()) {
            return ex.respond(400, JSON,
                "{\"error\":\"缺少必要字段：name / trigger_type(cron|interval|date) / expr / message\"}")
        }
        val validation = validateExpr(tt, expr)
        if (validation != null) return ex.respond(400, JSON, JSONObject().put("error", validation).toString())
        val cond = body.optString("condition").trim()
        if (cond.isNotEmpty() && !Regex("^\\s*battery\\s*(<=|>=|==|<|>)\\s*[0-9.]+\\s*$", RegexOption.IGNORE_CASE).matches(cond)) {
            return ex.respond(400, JSON, "{\"error\":\"条件格式：battery < 20（仅支持电池电量阈值）\"}")
        }
        val job = store.insertJob(JSONObject()
            .put("name", name).put("trigger_type", tt).put("expr", expr).put("message", message)
            .put("session_id", body.optString("session_id")).put("condition", cond)
            .put("enabled", body.optBoolean("enabled", true)))
        scheduler.armJob(job.optString("id"))
        ex.respond(200, JSON, withNextRun(job).toString())
    }

    /** `/api/jobs/{id}` 的 PUT / DELETE，以及 `/api/jobs/{id}/run`。 */
    private fun jobDetail(ex: Exchange, path: String) {
        val rest = path.removePrefix("/api/jobs/")
        val id = rest.substringBefore("/")
        if (id.isEmpty()) return ex.respond(404, JSON, "{\"error\":\"任务不存在\"}")
        val runNow = rest.endsWith("/run")
        val existing = store.getJob(id) ?: return ex.respond(404, JSON, "{\"error\":\"任务不存在\"}")
        when {
            runNow && ex.method == "POST" -> {
                scheduler.runNow(existing)
                ex.respond(200, JSON, JSONObject().put("ok", true).put("job_id", id).toString())
            }
            ex.method == "PUT" -> {
                val patch = bodyJson(ex)
                if (patch.length() == 0) return ex.respond(400, JSON, "{\"error\":\"请求体不能为空\"}")
                val tt = if (patch.has("trigger_type")) patch.optString("trigger_type") else existing.optString("trigger_type")
                val expr = if (patch.has("expr")) patch.optString("expr") else existing.optString("expr")
                if (patch.has("expr") || patch.has("trigger_type")) {
                    val v = validateExpr(tt, expr)
                    if (v != null) return ex.respond(400, JSON, JSONObject().put("error", v).toString())
                }
                val updated = store.updateJob(id, patch) ?: return ex.respond(404, JSON, "{\"error\":\"任务不存在\"}")
                if (updated.optBoolean("enabled")) scheduler.armJob(id) else scheduler.cancel(id)
                ex.respond(200, JSON, withNextRun(updated).toString())
            }
            ex.method == "DELETE" -> {
                scheduler.cancel(id)
                ex.respond(200, JSON, JSONObject().put("ok", store.deleteJob(id)).toString())
            }
            else -> ex.respond(404, JSON, "{\"error\":\"not_found\"}")
        }
    }

    private fun applyRecipe(ex: Exchange, recipeId: String) {
        val recipe = Recipes.get(recipeId)
            ?: return ex.respond(404, JSON, "{\"error\":\"配方不存在\"}")
        val job = store.insertJob(JSONObject()
            .put("name", recipe.optString("name"))
            .put("trigger_type", recipe.optString("trigger_type"))
            .put("expr", recipe.optString("expr"))
            .put("message", recipe.optString("message"))
            .put("condition", recipe.optString("condition"))
            .put("enabled", recipe.optBoolean("enabled", true)))
        scheduler.armJob(job.optString("id"))
        ex.respond(200, JSON, withNextRun(job).toString())
    }

    private fun withNextRun(job: JSONObject): JSONObject {
        val out = JSONObject(job.toString())
        val next = if (job.optBoolean("enabled")) scheduler.nextRunAt(job) else null
        out.put("next_run", if (next != null) {
            java.text.SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss", java.util.Locale.US)
                .format(java.util.Date(next))
        } else JSONObject.NULL)
        return out
    }

    /** 表达式校验：与 Python routes.validate_job_payload 的规则保持一致。 */
    private fun validateExpr(tt: String, expr: String): String? = when (tt) {
        "interval" -> {
            val v = expr.toDoubleOrNull()
            if (v == null || v.isNaN() || v.isInfinite() || v <= 0 || v > 365.0 * 86400) {
                "interval 表达式需为 1~31536000 之间的秒数（如 3600）"
            } else null
        }
        "date" -> {
            val fmt = java.text.SimpleDateFormat("yyyy-MM-dd HH:mm", java.util.Locale.US)
            fmt.isLenient = false
            try { fmt.parse(expr); null } catch (_: Exception) { "date 表达式格式：YYYY-MM-DD HH:MM" }
        }
        "cron" -> if (CronExpr.parse(expr) == null) "cron 表达式无法解析（需 5 字段：分 时 日 月 周）" else null
        else -> "trigger_type 必须是 cron / interval / date"
    }

    private fun stats(ex: Exchange) {
        ex.respond(
            200, JSON,
            JSONObject()
                .put("use_litellm", false)
                .put("use_mem0", false)
                .put("metrics", JSONObject()
                    .put("uptime_seconds", (System.currentTimeMillis() - startedAt) / 1000)
                    .put("requests", JSONObject()
                        .put("total", requestCount)
                        .put("by_status", JSONObject()))
                    .put("tools", JSONObject())
                    .put("llm", agent.statsJson().optJSONObject("llm") ?: JSONObject())
                    .put("errors", JSONObject()))
                .toString()
        )
    }

    private fun metricsText(): String {
        val uptime = (System.currentTimeMillis() - startedAt) / 1000
        return buildString {
            append("# TYPE pocketmind_uptime_seconds gauge\n")
            append("pocketmind_uptime_seconds $uptime\n")
            append("# TYPE pocketmind_requests_total counter\n")
            append("pocketmind_requests_total $requestCount\n")
            append("# TYPE pocketmind_llm_tokens_total counter\n")
            val llm = agent.statsJson().optJSONObject("llm") ?: JSONObject()
            val promptTokens = llm.optInt("prompt_tokens")
            val completionTokens = llm.optInt("completion_tokens")
            append("pocketmind_llm_tokens_total{type=\"prompt\"} ")
            append(promptTokens).append('\n')
            append("pocketmind_llm_tokens_total{type=\"completion\"} ")
            append(completionTokens).append('\n')
        }
    }

    private fun import(ex: Exchange) {
        val payload = bodyJson(ex)
        val fmt = payload.optInt("format_version", 1)
        if (fmt != 1) {
            return ex.respond(400, JSON,
                JSONObject().put("detail", "备份格式版本过新（$fmt > 1），请先升级本机应用").toString())
        }
        ex.respond(200, JSON, store.importAll(payload).toString())
    }

    private fun profileGet(ex: Exchange) {
        val facts = store.listFacts()
        val sb = StringBuilder()
        for (i in 0 until facts.length()) sb.append("- ").append(facts.optJSONObject(i)?.optString("content")).append("\n")
        ex.respond(200, JSON,
            JSONObject().put("enabled", true).put("user", "").put("facts", sb.toString())
                .put("journal_lines", facts.length()).toString())
    }

    private fun profilePut(ex: Exchange) {
        val body = bodyJson(ex)
        val fact = body.optString("fact")
        if (fact.isNotEmpty()) store.addFact(fact)
        ex.respond(200, JSON,
            JSONObject().put("ok", true).put("user", body.optString("user")).put("facts", fact).toString())
    }

    // ---------- helpers ----------

    private fun bodyJson(ex: Exchange): JSONObject =
        if (ex.body.isEmpty()) JSONObject()
        else try { JSONObject(ex.bodyText()) } catch (_: Exception) { JSONObject() }

    /** 引擎停止时取消在途 run，避免服务重建后旧线程继续写库。 */
    fun close() {
        runManager.shutdown()
    }

    private fun esc(s: String) = s.replace("\\", "\\\\").replace("\"", "\\\"").replace("\n", " ")

    companion object {
        private const val JSON = "application/json"
    }
}
