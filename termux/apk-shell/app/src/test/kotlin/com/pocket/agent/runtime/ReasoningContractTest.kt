package com.pocket.agent.runtime

import android.content.Context
import androidx.test.core.app.ApplicationProvider
import com.pocket.agent.agent.AgentLoop
import com.pocket.agent.agent.ApprovalCenter
import com.pocket.agent.data.SettingsStore
import com.pocket.agent.data.Store
import com.pocket.agent.llm.LlmClient
import org.json.JSONArray
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import java.io.ByteArrayOutputStream

/** 原生第 8 层：thinking 捕获、落库、历史恢复与工具轮即时回传。 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34])
class ReasoningContractTest {
    private lateinit var context: Context
    private lateinit var store: Store
    private lateinit var settings: SettingsStore
    private lateinit var approval: ApprovalCenter

    class FakeTurn(
        val text: String? = null,
        val reasoning: String? = null,
        val calls: List<Triple<String, String, String>> = emptyList(),
    )

    class FakeLlm(cfg: SettingsStore.LlmConfig) : LlmClient(cfg) {
        val turns = ArrayDeque<FakeTurn>()
        var lastMessages: List<JSONObject> = emptyList()

        override fun streamChat(
            messages: JSONArray,
            tools: JSONArray?,
            maxDepthTokens: Int,
            callbacks: StreamCallbacks,
            abortSignal: () -> Boolean,
        ): List<Triple<String, String, String>> {
            lastMessages = (0 until messages.length()).mapNotNull { messages.optJSONObject(it) }
            val turn = turns.removeFirstOrNull() ?: FakeTurn("(脚本耗尽)")
            turn.reasoning?.let { callbacks.onReasoning(it) }
            turn.text?.let { callbacks.onText(it) }
            callbacks.onDone(LlmClient.Usage(10, 5, false), turn.calls)
            return turn.calls
        }

        override fun complete(messages: JSONArray, maxTokens: Int, temperature: Double): String = "测试会话"
    }

    @Before
    fun setUp() {
        context = ApplicationProvider.getApplicationContext()
        context.filesDir.listFiles()?.forEach { it.deleteRecursively() }
        store = Store(context)
        settings = SettingsStore(context)
        settings.save(
            JSONObject()
                .put("permission_mode", "auto")
                .put("llm", JSONObject()
                    .put("base_url", "http://fake.local")
                    .put("api_key", "sk-test")
                    .put("model", "deepseek-v4-flash"))
                .put("agent", JSONObject().put("max_tool_chain_depth", 4))
        )
        approval = ApprovalCenter(context)
        AgentLoop.appContext = { context }
    }

    @After
    fun tearDown() {
        context.filesDir.listFiles()?.forEach { it.deleteRecursively() }
    }

    private fun chat(message: String, fake: FakeLlm): String {
        val loop = AgentLoop(store, settings, approval) { fake }
        val out = ByteArrayOutputStream()
        val sse = SseWriter(out)
        loop.chat(store.createSession().getString("id"), message, sse)
        sse.close()
        return out.toString(Charsets.UTF_8.name())
    }

    @Test
    fun `thinking 落库并在工具续轮即时回传`() {
        val fake = FakeLlm(SettingsStore.LlmConfig("http://fake.local", "sk-test", "deepseek-v4-flash", 0.7, 2048))
        fake.turns.add(FakeTurn(
            text = "先查任务",
            reasoning = "先看任务清单",
            calls = listOf(Triple("t1", "todo_read", "{}")),
        ))
        fake.turns.add(FakeTurn(text = "完成", reasoning = "任务为空，直接回答"))
        val sse = chat("测试", fake)

        assertTrue("应推 thinking 事件", sse.contains("\"type\":\"thinking\""))
        assertTrue("下一轮请求应带同轮 reasoning_content",
            fake.lastMessages.any {
                it.optString("role") == "assistant" &&
                    it.optString("reasoning_content") == "先看任务清单"
            })
    }

    @Test
    fun `刷新后可从历史恢复 thinking 并再次回传`() {
        val fake = FakeLlm(SettingsStore.LlmConfig("http://fake.local", "sk-test", "deepseek-v4-flash", 0.7, 2048))
        fake.turns.add(FakeTurn(text = "第一轮", reasoning = "第一轮思考"))
        val sid = store.createSession().getString("id")
        val out = ByteArrayOutputStream()
        AgentLoop(store, settings, approval) { fake }.chat(sid, "开始", SseWriter(out))
        val assistant = store.getMessages(sid, 10).let { arr ->
            (0 until arr.length()).map { arr.getJSONObject(it) }
                .first { it.optString("role") == "assistant" }
        }
        assertEquals("第一轮思考", assistant.optJSONObject("meta")?.optString("reasoning"))

        val fake2 = FakeLlm(SettingsStore.LlmConfig("http://fake.local", "sk-test", "deepseek-v4-flash", 0.7, 2048))
        fake2.turns.add(FakeTurn(text = "第二轮"))
        val out2 = ByteArrayOutputStream()
        AgentLoop(store, settings, approval) { fake2 }.chat(sid, "继续", SseWriter(out2))
        assertTrue("历史 thinking 应回传到新请求",
            fake2.lastMessages.any {
                it.optString("role") == "assistant" &&
                    it.optString("reasoning_content") == "第一轮思考"
            })
    }
}
