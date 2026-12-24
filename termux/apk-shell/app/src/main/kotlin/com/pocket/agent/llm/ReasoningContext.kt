package com.pocket.agent.llm

/**
 * 原生引擎的 thinking 回传策略。
 *
 * 原生只走 OpenAI 兼容协议，没有 Anthropic thinking_blocks；这里只决定
 * `reasoning_content` 是否重新放进请求：
 *  - `off`：只保存给历史 UI 看，不回传；
 *  - `on`：用户明确要求（自建中转/兼容端点）；
 *  - `auto`：仅 DeepSeek V4 / V3.2 工具轮需要回传，其余端点不碰该字段。
 */
object ReasoningContext {
    fun shouldReplay(mode: String, model: String): Boolean {
        return when (mode.trim().lowercase()) {
            "off" -> false
            "on" -> true
            else -> {
                val m = model.lowercase().replace(".", "_")
                "deepseek" in m && Regex("v4|v3_2").containsMatchIn(m)
            }
        }
    }
}
