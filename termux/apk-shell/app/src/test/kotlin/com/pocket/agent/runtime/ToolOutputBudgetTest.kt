package com.pocket.agent.runtime

import com.pocket.agent.agent.ToolOutputBudget
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** 与 Python `ToolOutputBudget` 对齐：单条上限 + 本轮累计上限 + 耗尽后的最小窗口。 */
class ToolOutputBudgetTest {
    @Test
    fun `总预算按上下文比例计算并收敛到硬顶`() {
        assertEquals(8_000, ToolOutputBudget.fromBudgetTokens(0).totalChars)
        assertEquals(8_000, ToolOutputBudget.fromBudgetTokens(1_000).totalChars)
        assertEquals(240_000, ToolOutputBudget.fromBudgetTokens(200_000).totalChars)
    }

    @Test
    fun `单条超过上限时保留首尾并记录原始长度`() {
        val budget = ToolOutputBudget.fromBudgetTokens(0)
        val text = "头" + "x".repeat(10_000) + "尾"
        val clip = budget.clip(text, 500)
        assertTrue(clip.truncated)
        assertEquals(text.length, clip.originalChars)
        assertTrue(clip.text.startsWith("头"))
        assertTrue(clip.text.endsWith("尾"))
        assertTrue(clip.text.length <= 500)
        assertEquals(clip.text.length, budget.usedChars)
    }

    @Test
    fun `累计耗尽后仍给每次最小窗口`() {
        val budget = ToolOutputBudget(4_000)
        budget.clip("a".repeat(3_600), 6_000)
        assertEquals(400, budget.remaining)
        val clip = budget.clip("b".repeat(5_000), 6_000)
        assertTrue(clip.truncated)
        assertTrue("截断后应接近最小窗口（实际 ${clip.text.length}）", clip.text.length in 390..400)
        assertTrue("累计用量不能超过总预算（实际 ${budget.usedChars}）", budget.usedChars <= 4_000)
    }

    @Test
    fun `未超限不截断`() {
        val budget = ToolOutputBudget(8_000)
        val clip = budget.clip("small", 6_000)
        assertFalse(clip.truncated)
        assertEquals("small", clip.text)
    }
}
