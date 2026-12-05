package com.pocket.agent.runtime

import android.content.Context
import org.json.JSONArray
import org.json.JSONObject

/**
 * 原生工作区 REST 路由：只做 HTTP 形状转换，能力全部复用 [NativeWorkspace]。
 *
 * 这些能力在 1.9 合并时已经实现并有单测，但一直没有接进 [ApiRouter]，导致
 * 网页端 `/api/workspace/info` 404、工作区页签被前端主动隐藏。这里补的是
 * **装配层**，不新增业务逻辑，避免再维护一套文件/Git 实现。
 *
 * 终端（PTY/WebSocket）不在此处：NativeEngine 目前没有 HTTP Upgrade，
 * `NativeWorkspace.info().features.pty` 会如实为 false，前端自动退回命令台。
 */
class NativeWorkspaceApi(private val context: Context) {

    private val ws = NativeWorkspace(context)

    fun handle(ex: Exchange, path: String) {
        try {
            route(ex, path.removePrefix("/api/workspace"))
        } catch (e: NativeWorkspace.WorkspaceException) {
            ex.respond(e.status, JSON, JSONObject().put("detail", e.message ?: "工作区操作失败").toString())
        } catch (e: Exception) {
            ex.respond(500, JSON, JSONObject().put("detail", "工作区内部错误：${e.message}").toString())
        }
    }

    private fun route(ex: Exchange, p: String) {
        when {
            p == "/info" && ex.method == "GET" -> ok(ex, ws.info())
            p == "/proot" && ex.method == "GET" -> ok(ex, ProotEnvironment.status(context))
            p == "/proot/bootstrap" && ex.method == "POST" -> {
                val profile = body(ex).optString("profile", "minimal")
                    .let { if (it == "full") "full" else "minimal" }
                ok(ex, ProotEnvironment.startBootstrap(context, profile))
            }
            p == "/proot/selftest" && ex.method == "GET" -> ok(ex, ProotEnvironment.selfTest(context))

            p == "/tree" && ex.method == "GET" -> ok(ex, ws.tree(ex.query["path"] ?: "."))
            p == "/file" && ex.method == "GET" -> ok(ex, ws.read(ex.query["path"]))
            p == "/file" && ex.method == "PUT" -> {
                val b = body(ex)
                val mtime = if (b.has("expected_mtime") && !b.isNull("expected_mtime")) {
                    b.optDouble("expected_mtime").toLong()
                } else null
                ok(ex, ws.write(b.optString("path"), b.optString("content"), mtime))
            }
            p == "/file" && ex.method == "DELETE" -> ok(ex, ws.delete(ex.query["path"]))
            p == "/preview" && ex.method == "POST" -> {
                val b = body(ex); ok(ex, ws.preview(b.optString("path"), b.optString("content")))
            }
            p == "/search" && ex.method == "GET" -> ok(
                ex, ws.search(
                    ex.query["q"], ex.query["path"] ?: ".",
                    ex.query["case_sensitive"].equals("true", ignoreCase = true)
                )
            )
            p == "/exec" && ex.method == "POST" -> {
                val b = body(ex)
                ok(ex, ws.exec(b.optString("command"), b.optString("cwd", "."), b.optInt("timeout", 60)))
            }
            p == "/mkdir" && ex.method == "POST" -> ok(ex, ws.mkdir(body(ex).optString("path")))
            p == "/rename" && ex.method == "POST" -> {
                val b = body(ex); ok(ex, ws.rename(b.optString("from_path"), b.optString("to_path")))
            }

            p == "/changes" && ex.method == "GET" -> ok(
                ex, ws.listChanges(intQ(ex, "limit", 50, 1, 200), ex.query["include_undone"] == "true")
            )
            p == "/changes/undo-all" && ex.method == "POST" -> ok(ex, ws.undoAllChanges())
            p.startsWith("/changes/") && p.endsWith("/undo") && ex.method == "POST" ->
                ok(ex, ws.undoChange(p.removePrefix("/changes/").removeSuffix("/undo")))

            p == "/tasks" && ex.method == "POST" -> {
                val b = body(ex)
                ok(ex, ws.startTask(b.optString("command"), b.optString("cwd", "."), b.optInt("timeout", 300)))
            }
            p == "/tasks" && ex.method == "GET" -> ok(ex, ws.listTasks(intQ(ex, "limit", 20, 1, 100)))
            p.startsWith("/tasks/") && p.endsWith("/cancel") && ex.method == "POST" ->
                ok(ex, ws.cancelTask(p.removePrefix("/tasks/").removeSuffix("/cancel")))
            p.startsWith("/tasks/") && ex.method == "GET" ->
                ok(ex, ws.getTask(p.removePrefix("/tasks/")))

            p == "/git/status" && ex.method == "GET" -> ok(ex, ws.gitStatus(ex.query["cwd"]))
            p == "/git/clone" && ex.method == "POST" -> {
                val b = body(ex)
                ok(ex, ws.gitClone(b.optString("url"), b.optString("target"), b.optString("branch").ifEmpty { null }))
            }
            p == "/git/pull" && ex.method == "POST" -> ok(ex, ws.gitPull(body(ex).optString("cwd", ".")))
            p == "/git/init" && ex.method == "POST" -> ok(ex, ws.gitInit(body(ex).optString("cwd", ".")))
            p == "/git/checkout" && ex.method == "POST" -> {
                val b = body(ex)
                ok(ex, ws.gitCheckout(b.optString("cwd", "."), b.optString("branch"), b.optBoolean("create")))
            }
            p == "/git/commit" && ex.method == "POST" -> {
                val b = body(ex); ok(ex, ws.gitCommit(b.optString("cwd", "."), b.optString("message")))
            }
            p == "/git/merge/preview" && ex.method == "POST" -> {
                val b = body(ex); ok(ex, ws.gitMergePreview(b.optString("cwd", "."), b.optString("branch")))
            }
            p == "/git/merge/abort" && ex.method == "POST" -> ok(ex, ws.gitMergeAbort(body(ex).optString("cwd", ".")))
            p == "/git/merge/commit" && ex.method == "POST" -> {
                val b = body(ex); ok(ex, ws.gitMergeCommit(b.optString("cwd", "."), b.optString("message")))
            }
            p == "/git/merge/checkpoint" && ex.method == "GET" -> ok(ex, ws.gitMergeCheckpoint(ex.query["cwd"]))
            p == "/git/merge/undo" && ex.method == "POST" -> ok(ex, ws.gitMergeUndo(body(ex).optString("cwd", ".")))
            p == "/git/conflicts" && ex.method == "GET" -> ok(ex, ws.gitConflicts(ex.query["cwd"]))
            p == "/git/conflicts/blocks" && ex.method == "GET" ->
                ok(ex, ws.gitConflictBlocks(ex.query["cwd"], ex.query["path"] ?: ""))
            p == "/git/conflicts/blocks/resolve" && ex.method == "POST" -> {
                val b = body(ex)
                ok(ex, ws.gitResolveConflictBlocks(b.optString("cwd", "."), b.optString("path"),
                    b.optJSONArray("choices") ?: JSONArray()))
            }
            p == "/git/conflicts/resolve" && ex.method == "POST" -> {
                val b = body(ex)
                ok(ex, ws.gitResolveConflict(b.optString("cwd", "."), b.optString("path"),
                    b.optString("strategy", "ours"), if (b.has("content") && !b.isNull("content")) b.optString("content") else null))
            }
            p == "/patch" && ex.method == "POST" -> ex.respond(
                501, JSON,
                JSONObject().put("detail", "原生工作区暂不支持 apply_patch；请用 Git 冲突面板或 run_shell").toString()
            )

            else -> ex.respond(404, JSON, "{\"error\":\"not_found\"}")
        }
    }

    private fun ok(ex: Exchange, value: JSONObject) {
        value.remove("_ckpt") // AgentLoop 的撤销凭证，不暴露给网页
        ex.respond(200, JSON, value.toString())
    }

    private fun body(ex: Exchange): JSONObject =
        if (ex.body.isEmpty()) JSONObject()
        else runCatching { JSONObject(ex.bodyText()) }.getOrDefault(JSONObject())

    private fun intQ(ex: Exchange, key: String, default: Int, min: Int, max: Int): Int =
        (ex.query[key]?.toIntOrNull() ?: default).coerceIn(min, max)

    companion object {
        private const val JSON = "application/json"
    }
}
