package com.pocket.agent.runtime

import com.pocket.agent.agent.AgentLoop
import com.pocket.agent.data.Store
import org.json.JSONObject
import java.util.concurrent.BlockingQueue
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CountDownLatch
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.ThreadFactory
import java.util.concurrent.TimeUnit

/**
 * 一次原生 Agent run 的事件总线。
 *
 * 与 Python `RunContext + _push_event` 对齐：
 *  - 所有事件统一补 run_id / 单调 seq；
 *  - 先追加内存日志，再投递给当前订阅者；
 *  - done / error 是终态，写到 SQLite 后可作为断线重放的终点；
 *  - 订阅者断开只移除自己，不取消 run —— run 继续跑完并落库。
 */
class AgentRun(
    val runId: String,
    val sessionId: String,
    private val store: Store,
    private val persistence: ExecutorService,
) {
    class Subscription internal constructor(
        val queue: BlockingQueue<JSONObject>,
        val replay: List<JSONObject>,
        val terminal: JSONObject?,
        val closed: Boolean,
    )

    private val lock = Any()
    private val writeLock = Any()
    private val events = ArrayList<JSONObject>()
    private val subscribers = LinkedHashSet<BlockingQueue<JSONObject>>()
    private var seq = 0
    private var terminal: JSONObject? = null
    private var persisted = 0
    private var flushQueued = false
    private var finished = false
    private val finishedLatch = CountDownLatch(1)

    /** 删除会话前置位：收尾事件不能再写回已删会话。 */
    @Volatile var deleted = false

    /** 追加一条原始事件；返回已装饰 run_id/seq 的副本。 */
    fun emit(raw: JSONObject): JSONObject {
        val ev = JSONObject(raw.toString())
        val becameTerminal: Boolean
        synchronized(lock) {
            seq += 1
            ev.put("run_id", runId)
            ev.put("seq", seq)
            events.add(ev)
            val type = ev.optString("type")
            becameTerminal = type == "done" || type == "error"
            if (becameTerminal) terminal = ev
            val it = subscribers.iterator()
            while (it.hasNext()) {
                if (!it.next().offer(ev)) it.remove()
            }
        }
        if (becameTerminal) flush() else scheduleFlush()
        return ev
    }

    /** 取游标 after 之后的事件快照并订阅后续事件；两步在同一把锁内完成，不漏帧。 */
    fun subscribe(after: Int): Subscription {
        val q = LinkedBlockingQueue<JSONObject>()
        synchronized(lock) {
            val replay = events.filter { it.optInt("seq", 0) > after }
            subscribers.add(q)
            return Subscription(q, replay, terminal, finished)
        }
    }

    fun unsubscribe(q: BlockingQueue<JSONObject>) {
        synchronized(lock) { subscribers.remove(q) }
    }

    fun info(): JSONObject {
        val (lastSeq, term) = synchronized(lock) { seq to terminal }
        val status = when (term?.optString("type")) {
            "done" -> "done"
            "error" -> "error"
            else -> "running"
        }
        return JSONObject()
            .put("run_id", runId)
            .put("session_id", sessionId)
            .put("last_seq", lastSeq)
            .put("status", status)
            .put("terminal", term != null)
    }

    fun lastSeq(): Int = synchronized(lock) { seq }

    fun terminalEvent(): JSONObject? = synchronized(lock) { terminal }

    /**
     * 收尾：保证一定有终态；把未落库事件刷入 SQLite。
     * 调用方是 run 工作线程，不是 HTTP 连接线程。
     */
    fun finish() {
        val needTerminal = synchronized(lock) { terminal == null && !finished }
        if (needTerminal) {
            emit(JSONObject().put("type", "done").put("stop_reason", "closed"))
        }
        flush()
        synchronized(lock) { finished = true }
        finishedLatch.countDown()
    }

    /** 调度器/子代理等无 UI 调用方可等 run 真正收尾，保持原有阻塞语义。 */
    fun awaitFinish(timeoutMillis: Long = 120_000): Boolean =
        finishedLatch.await(timeoutMillis, TimeUnit.MILLISECONDS)

    fun markDeleted() {
        deleted = true
        synchronized(lock) { persisted = events.size }
    }

    private fun scheduleFlush() {
        synchronized(lock) {
            if (flushQueued || deleted) return
            flushQueued = true
        }
        try {
            persistence.execute {
                try {
                    flush()
                } finally {
                    val reschedule = synchronized(lock) {
                        flushQueued = false
                        !deleted && persisted < events.size
                    }
                    if (reschedule) scheduleFlush()
                }
            }
        } catch (_: Exception) {
            // 服务销毁/执行器已关闭：内存日志仍可服务当前订阅者。
            synchronized(lock) { flushQueued = false }
        }
    }

    /** 批量落库；失败保留内存日志（当前进程仍可重放），但不阻塞 run。 */
    private fun flush() {
        synchronized(writeLock) {
            val batch: List<JSONObject>
            val target: Int
            synchronized(lock) {
                if (deleted || persisted >= events.size) return
                val start = persisted
                target = events.size
                batch = events.subList(start, target).map { JSONObject(it.toString()) }
            }
            if (batch.isEmpty()) return
            try {
                store.addRunEvents(runId, sessionId, batch)
            } catch (_: Exception) {
                // 事件日志是重放加速层：写失败不能让聊天主链路崩掉。
            }
            synchronized(lock) { persisted = maxOf(persisted, target) }
        }
    }
}

/** Agent 循环 → run 事件总线：与 HTTP 连接彻底解耦。 */
class RunEventSink(private val run: AgentRun) : EventSink {
    override fun send(payload: String): Boolean = try {
        run.emit(JSONObject(payload))
        true
    } catch (_: Exception) {
        false
    }
}

/**
 * 原生 run 生命周期管理器：每个用户消息一个 run，后台线程执行 AgentLoop，
 * HTTP 只是订阅者。SSE 断开不会取消 run；只有 /api/stop 或删会话才取消。
 */
class RunManager(
    private val agent: AgentLoop,
    private val store: Store,
) {
    private val runs = ConcurrentHashMap<String, AgentRun>()
    private val executor: ExecutorService = Executors.newCachedThreadPool(ThreadFactory { r ->
        Thread(r, "native-run").apply { isDaemon = true }
    })

    init {
        // 启动时清一次超期事件；失败不影响服务可用。
        runCatching { store.pruneRunEvents() }
    }

    fun start(
        sessionId: String,
        message: String,
        headless: Boolean = false,
        allowedTools: Set<String>? = null,
    ): AgentRun {
        val run = AgentRun(Store.newId(), sessionId, store, executor)
        runs[run.runId] = run
        executor.execute {
            try {
                agent.chat(
                    sessionId, message, RunEventSink(run),
                    headless = headless,
                    allowedTools = allowedTools,
                    runId = run.runId,
                )
            } catch (e: Throwable) {
                run.emit(JSONObject().put("type", "error")
                    .put("message", "内部错误：${e.message ?: e.javaClass.simpleName}"))
                run.emit(JSONObject().put("type", "done").put("stop_reason", "error"))
            } finally {
                run.finish()
                runs.remove(run.runId, run)
            }
        }
        return run
    }

    fun find(runId: String): AgentRun? = runs[runId]

    /** 当前会话真正在执行的 run；排队中的副本 run 不算 active。 */
    fun activeForSession(sessionId: String): AgentRun? =
        agent.activeRun(sessionId)?.runId?.let { runs[it] }

    fun markSessionDeleted(sessionId: String) {
        // 不只标记“真正执行中的 run”：排队副本也可能在删库后写收尾事件。
        runs.values.forEach { if (it.sessionId == sessionId) it.markDeleted() }
    }

    fun shutdown() {
        agent.cancelAll()
        executor.shutdownNow()
        executor.awaitTermination(2, TimeUnit.SECONDS)
    }
}
