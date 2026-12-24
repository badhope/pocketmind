# 工具层协议

工具层不是“注册表里有多少个名字”，而是模型的一次 `tool_call` 从进入到
回填上下文的完整链路。这里记录 1.9.15 起的硬边界，改代码前先看这张表。

## 1. 注册与暴露

- `Tool` 字段：`name / description / parameters / risk / handler / summary /
  timeout / group`；`parallel_safe` 由 `risk == "safe"` 且 `group` 不属于 `agent/voice`
  推导，不单独配置，避免注册时漏标。
- `schemas()` 输出 OpenAI function calling 形态；`parameters` 做 `deepcopy`
  后递归补 `additionalProperties: false`，不会污染注册表里的原始定义。
- `schema_stats()` 提供 `count / schema_chars / approx_schema_tokens /
  parallel_safe / groups`，`GET /api/tools` 暴露这些数字；工具变多时先看
  成本，而不是凭感觉。
- 模型层 `ModelProfile.supports_tools` 为 false 或权限模式为 `chat` 时，
  `Agent.chat()` 不发送任何工具 schema。

## 2. 调用入口

`parse_tool_call()` 统一解析：

- 标准 JSON 字符串；
- 允许整段 ```json 围栏（本地/思考模型常见）；
- 允许对象形态 `arguments`（部分兼容端点）；
- 空字符串视为 `{}`；
- 坏 JSON、非对象参数直接返回 `error`，执行层标记 `failed`，**绝不回退成空参数**
  （旧实现回退 `{}` 对 `write_file` 等于清空文件）。

参数校验由 JSON Schema 递归构造 pydantic 模型：类型强转、必填、嵌套对象
`extra=forbid`、枚举 `Literal` 全部在模型层对齐；校验失败返回可读错误，不执行
handler。

## 3. 执行与并发

- 未知工具：按当前审批模式处理；`approve` 下未知工具也要求确认。
- 风险策略：`safe` 永不确认，`write/danger` 在 `approve` 下必须确认；
  无审批通道时写/危险操作 fail-closed。
- 超时：每个工具 `Tool.timeout`，默认 120 秒；`asyncio.wait_for` 包裹。
- 重试：只对 `risk == "safe"` 的只读工具重试，避免重复副作用。
- 并发：一次 assistant 消息里**全部**是已知、只读、本地、无黑名单工具时，
  整批并发（上限 4，`MAX_PARALLEL_TOOLS`）；混入任一 `write/danger/未知`
  工具就整批退回原串行路径。并发结果仍按模型给出的 `tool_call` 顺序回填
  `messages` 与落库，避免下一次请求的 `assistant(tool_calls)` 和 `tool`
  响应错位。

## 4. 结果与上下文预算

- 单条上限：上下文预算的 15%，硬顶 60,000 字符（原有行为）。
- 累计上限：一轮对话所有工具结果最多占消息预算的 45%，最少 8,000、最多
  240,000 字符；超出保留首尾、中间省略。
- `tool_update` 事件新增 `truncated / output_chars / duration_ms / parallel`；
  落库 meta 同步 `truncated`，刷新页面后仍能判断结果是否被裁剪。
- 工具 schema 是独立于 `messages` 的固定输入：`Agent.chat()` 与 `_loop()`
  都先从 `context.budget_tokens` 扣掉 `estimate_tools(tools)`，再裁历史/消息；
  schema 本身超过总预算时直接报错，不把必然 400 的请求发给端点。

## 5. 回归

| 套件 | 覆盖 |
| --- | --- |
| `smoke/p47_tool_runtime_test.py` | 参数解析、围栏、坏 JSON、累计预算、并发判定、strict schema |
| `smoke/p48_tool_parallel_test.py` | 只读批次并发、顺序回填、写操作串行、事件 `parallel` |
| `smoke/p49_tool_context_test.py` | schema 先占预算、超预算提前报错、大结果累计裁剪 |

后端门禁从 62 增至 65（1.9.15）。
