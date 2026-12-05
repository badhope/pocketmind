# 第 7 / 8 层原生收口（1.9.19）

## 结论

1.9.15 / 1.9.16 已经把 Python 侧的工具运行时和 thinking 上下文补齐，但 Android
原生引擎当时只做到「单条工具结果截断」和「把 thinking 推给前端」：工具结果没有
本轮累计预算，thinking 不落库、刷新后丢失，工具续轮也不会回传。原生和 Python
因此仍是两套行为。

1.9.19 把这两层在原生侧收口：

| 层 | Python（1.9.15/16） | 原生（1.9.19） |
|---|---|---|
| 工具结果预算 | 单条 15% + 本轮累计 45% | 新增 `ToolOutputBudget`，同口径 |
| 工具结果事件 | `truncated/output_chars` | `tool_update` 同步补这两个字段 |
| thinking 捕获 | `reasoning_content` / blocks | 捕获 `reasoning_content`，流式照旧推 `thinking` |
| thinking 落库 | `meta.reasoning` / blocks | `meta.reasoning`（前端历史恢复直接复用） |
| thinking 回传 | 按厂商协议 | `ReasoningContext` + `llm.reasoning_context` |
| 预算估算 | reasoning 计入 token | `trimToBudget` 把 reasoning_content 计入 |

## 第 7 层：工具输出预算

`ToolOutputBudget` 与 Python `agentd/tools/runtime.py::ToolOutputBudget` 对齐：

- 本轮总预算 = `context.budget_tokens × 4 × 45%`；
- 收敛到 `8,000–240,000` 字符，预算为 0 或很小也至少保留 8,000；
- 单条仍受 `context.budget_tokens × 15%`（400–60,000）约束；
- 预算耗尽后每次仍给 400 字符最小窗口，避免模型完全看不到错误而反复调用；
- 截断保留首尾，`tool_update` 带 `truncated` 与 `output_chars`，落库仍是全文。

原生仍是串行执行，没有引入 Python 的只读并发池；这是本轮明确不碰的行为边界。

## 第 8 层：thinking 持久化与回传

- `onReasoning` 增量除了推给前端，还累加到 `reasoningBuf`；
- 每轮 assistant 消息（含 tool_calls 的中间轮）把全文写入 `meta.reasoning`；
- 工具续轮把**同轮** `reasoning_content` 立刻附加到上一条 assistant wire 消息，
  不再等刷新后才回传；
- 历史重建读取 `meta.reasoning`，仅在策略允许时附加 `reasoning_content`；
- `trimToBudget` 把 `reasoning_content` 字符计入预算，避免“回传思考”悄悄挤爆窗口。

策略与 Python 的 `llm.reasoning_context` 同名：

- `auto`：仅模型名命中 DeepSeek V4 / V3.2 时回传；
- `on`：用户显式强制（自建中转/兼容端点）；
- `off`：只保存给历史 UI，不回传。

原生只有 OpenAI 兼容的 `reasoning_content`，没有 Anthropic `thinking_blocks`；
后者仍由 Python + LiteLLM 路径处理。

## 验证

- Android：`ToolOutputBudgetTest` 4、`ReasoningContractTest` 2、`ReasoningContextTest` 2；
  另加一个 AgentLoop 累计预算集成用例；debug 116 tests / 1 skip，release 同样。
- 前端 `partReducer` 已经读取 `meta.reasoning`，本轮不需要改前端。
- 后端 68 / 68，前端 88 tests。
