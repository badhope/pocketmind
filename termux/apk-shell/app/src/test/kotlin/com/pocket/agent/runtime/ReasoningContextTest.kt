package com.pocket.agent.runtime

import com.pocket.agent.llm.ReasoningContext
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** 回传策略：auto 只认 DeepSeek V4/V3.2；on/off 是用户显式覆盖。 */
class ReasoningContextTest {
    @Test
    fun `auto 只对 DeepSeek V4 与 V3_2 生效`() {
        assertTrue(ReasoningContext.shouldReplay("auto", "deepseek-v4-flash"))
        assertTrue(ReasoningContext.shouldReplay("auto", "deepseek-v3.2"))
        assertFalse(ReasoningContext.shouldReplay("auto", "deepseek-chat"))
        assertFalse(ReasoningContext.shouldReplay("auto", "doubao-seed-1-6"))
    }

    @Test
    fun `用户强制开关优先于模型识别`() {
        assertTrue(ReasoningContext.shouldReplay("on", "custom-model"))
        assertFalse(ReasoningContext.shouldReplay("off", "deepseek-v4-flash"))
        assertTrue(ReasoningContext.shouldReplay("bogus", "deepseek-v4"))
    }
}
