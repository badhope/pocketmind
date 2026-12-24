package com.pocket.agent.agent

import org.json.JSONObject

/**
 * 一次用户请求内的运行时护栏，语义对齐 Python `agentd/harness.py` 的 TurnGuard。
 *
 * 为什么不能只靠“最大轮数”：模型可以每轮换一个工具继续绕，或在同一个调用上
 * 反复重试；手机端必须有墙钟上限，否则一次对话能在后台跑一小时。
 */
class TurnGuard(maxTurnSeconds: Int, private val repeatToolLimit: Int) {

    private val startedAt = System.nanoTime()
    private val maxNanos = maxTurnSeconds.toLong() * 1_000_000_000L
    private var lastFingerprint = ""
    private var repeatCount = 0
    var toolCalls = 0
        private set

    fun timedOut(): Boolean =
        maxNanos > 0 && System.nanoTime() - startedAt >= maxNanos

    /**
     * 登记一次工具调用；返回非空字符串表示阻止执行。
     * 允许最多 limit 次连续相同调用（含第一次），第 limit+1 次才拦。
     */
    fun noteTool(name: String, args: JSONObject): String? {
        toolCalls += 1
        val fingerprint = name + "\u0000" + canonical(args)
        if (fingerprint == lastFingerprint) {
            repeatCount += 1
        } else {
            lastFingerprint = fingerprint
            repeatCount = 1
        }
        if (repeatToolLimit > 0 && repeatCount > repeatToolLimit) {
            return "检测到连续 $repeatCount 次完全相同的工具调用（$name），已阻止本次执行。" +
                "请改变参数/工具，或直接给出结论。"
        }
        return null
    }

    /** 稳定 JSON：键排序，避免键顺序不同被误判成“不同调用”。 */
    private fun canonical(obj: JSONObject): String =
        obj.keys().asSequence().sorted().joinToString("|") { k -> "$k=${obj.opt(k)}" }

    companion object {
        const val ERROR_CODE = "repeat_tool_call"
    }
}
