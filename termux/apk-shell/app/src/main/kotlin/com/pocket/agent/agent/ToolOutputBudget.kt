package com.pocket.agent.agent

/**
 * 一轮对话里所有工具结果的累计字符预算。
 *
 * 与 Python `agentd/tools/runtime.py::ToolOutputBudget` 对齐：单条仍受
 * `limitToolResult()` 的 15% 上限约束，这里再挡一层“多次工具调用累计挤爆
 * 上下文”。预算耗尽后仍给每次 400 字符的最小窗口——完全不给结果会让模型
 * 看不到错误，反而更容易重复调用。
 */
class ToolOutputBudget(val totalChars: Int) {
    var usedChars: Int = 0
        private set

    val remaining: Int get() = maxOf(0, totalChars - usedChars)

    data class Clip(val text: String, val truncated: Boolean, val originalChars: Int)

    fun clip(text: String, perCallLimit: Int): Clip {
        val original = text.length
        val per = maxOf(1, perCallLimit)
        val allowed = maxOf(MIN_CALL_CHARS, minOf(per, remaining))
        if (original <= allowed) {
            usedChars += original
            return Clip(text, false, original)
        }
        val clipped = clipText(text, allowed)
        usedChars += clipped.length
        return Clip(clipped, true, original)
    }

    private fun clipText(text: String, limit: Int): String {
        if (text.length <= limit) return text
        if (limit <= TRUNC_MARK.length + 120) return text.take(maxOf(0, limit))
        val half = maxOf(100, (limit - TRUNC_MARK.length) / 2)
        return text.take(half) + TRUNC_MARK + text.takeLast(half)
    }

    companion object {
        const val TOOL_OUTPUT_BUDGET_RATIO = 0.45
        const val MAX_TOTAL_TOOL_CHARS = 240_000
        const val MIN_TOTAL_TOOL_CHARS = 8_000
        const val MIN_CALL_CHARS = 400
        const val TRUNC_MARK = "\n…（工具输出已截断，仅保留首尾）…\n"

        fun fromBudgetTokens(budgetTokens: Int): ToolOutputBudget {
            val b = maxOf(0, budgetTokens)
            val total = (b * 4 * TOOL_OUTPUT_BUDGET_RATIO).toInt()
            return ToolOutputBudget(maxOf(MIN_TOTAL_TOOL_CHARS, minOf(total, MAX_TOTAL_TOOL_CHARS)))
        }
    }
}
