# 八层 Agent Harness 审计（1.9.17）

> 1.9.18 已补齐本报告保留的事件层边界（持久化 / seq 重放 / 断连不取消 /
> 刷新重挂），见 [AUDIT-1.9.18.md](AUDIT-1.9.18.md)。本报告保留 1.9.17 的
> 历史结论，便于对照。

审计对象是 PocketMind 的八层运行骨架，而不是功能列表。判断标准不是「有没有这段代码」，
而是**边界是否贯穿**：预算是否在所有请求路径生效、截止时间是否传到工具和子代理、
持久化的历史是否仍能被下一次请求合法消费、资源是否在异常路径回收。

## 结论

八层现在都能正常使用；按「单机、手机本地运行」的产品边界，七层可称为完整，
事件层是唯一「有条件完整」的层，它内部的两处边界是**有意识保留的取舍**，不是遗漏：

| 层 | 状态 | 说明 |
|---|---|---|
| 1. 基础治理（版本单源 / 仓库身份 / 死工具） | 完整 | 版本门禁、工具注册和仓库清理均已回归 |
| 2. 接入安全（Bearer / 同源 / WebSocket） | 完整 | 统一鉴权；局域网强制 token；WebSocket token 走 query 是浏览器限制下的取舍 |
| 3. 生命周期（启动 / 关闭 / MCP） | 完整 | `AsyncExitStack` 保证中途失败也反向回收；MCP 工具会反注册 |
| 4. 模型预算（窗口 / 输入 / 输出） | 完整 | 输入 75% + 输出 25% = 窗口；显式预算也不能越界 |
| 5. 运行时护栏（Token / 墙钟 / 审批 / 重试） | 完整 | 绝对 deadline 已贯通模型、串行工具、并发池、重试和子代理 |
| 6. Run / 事件层 | **有条件完整** | 有 run_id / seq / 前端去重 / 排队 envelope；没有断线重放，SSE 断开仍取消 run |
| 7. 工具层（schema / 并发 / 参数 / 结果预算） | 完整 | 参数完整落库、结果累计预算、只读并发、strict schema 均有回归 |
| 8. 思考上下文（捕获 / 回放 / 子代理） | 完整 | DeepSeek V4 / Anthropic 协议分流，历史恢复和预算计数都覆盖 |

### 哪些不是「设计错误」，而是产品取舍

1. **SSE 断开即取消 run**：大厂常见语义是 run 独立于连接、可查询/可重放；但这是
   手机本地单进程应用，断开后继续跑会持续耗电/耗流量。保留取消是合理默认，未来
   要做「后台继续跑」必须同时引入事件持久化、重连游标和运行所有权，不能只改一行。
2. **没有事件重放**：`RunContext.seq` 目前只保证「同一次连接内顺序可判定」。
   跨连接恢复需要把事件写入 run 日志并保留一段时间，属于下一阶段，不应塞进本轮
   最小修复。
3. **未知模型默认支持 tools**：模型目录没有能力探测端点；未知模型按 `True` 处理
   是兼容性优先。真正接不支持 function calling 的模型时，应在目录里显式声明。
4. **单进程队列无上限**：本地单用户场景事件消费速度远高于产生速度；引入上限会
   带来「丢终止事件」的新问题，暂不处理。

## 本轮修复的硬缺陷

### 1. 输入预算没有按模型窗口收敛

`effective_context_budget` 过去对显式正数只做 200K 上限。32K 模型配 200K 预算时，
请求必然 400。现在显式值也被收敛到 `模型窗口 × 75%`；自动预算不变。

### 2. 输出 `max_tokens` 可以撑爆窗口

输入预算 75% 留出的 25% 是输出空间。`effective_output_tokens` 把用户配置收敛到
`窗口 × 25%`，并保留 64K 硬顶；直连和 LiteLLM 两条路径共用同一个值。

### 3. 单轮墙钟没有贯通工具执行

过去只在每轮模型调用前检查 `guard.timed_out()`，工具自身仍有 120s × 重试。
现在 `TurnGuard.deadline()` 作为绝对 monotonic 截止时刻传给 `call_tool`：
串行工具、只读并发池、重试和子代理都按「本轮还剩多少秒」执行，而不是各自重新
获得完整的 120s。

### 4. 重复 `tool_call.id`

同一轮出现重复 id 会让 tool 响应无法配对，也会让审批门
`(session_id, tool_call_id)` 互相覆盖。现在在落库和执行前统一做唯一化；
主循环和子代理共用 `unique_tool_ids`。

### 5. 工具参数落库截断

旧实现把 `meta.tool_calls[].args` 截到 500 字符；刷新后 `_load_history` 直接用这段
截断文本重建 `tool_calls.arguments`，长参数（如 `write_file` 正文）会变成非法 JSON。
现在 `args` 存全文、`args_preview` 存 500 字给 UI；旧会话仍回退读 `args`。

### 6. 归档窗口切散工具块

`history[:-keep]` 可能把 `tool` 响应留在新窗口开头，或把 assistant 的 tool_calls
留在旧窗口结尾。现在按「assistant(tool_calls) + 所有 tool 响应」整块切分；
分页边界若以孤立 `tool` 开头则丢弃，不发送非法上下文。

### 7. 生命周期启动失败泄漏

`build_lifespan` 在 `yield` 前的启动段异常时，不会进入 `yield` 后的关闭段。
现在改为 `AsyncExitStack`：先登记回收再启动，启动中途失败也按逆序执行
store / checkpoint / scheduler / workspace / MCP / Telegram 的清理；MCP 工具
同时从注册表移除。

### 8. 错误只推 SSE、不落库，且未统一脱敏

异常路径现在用同一个 `_safe_error_message` 处理 SSE、通知和持久化内容；失败原因
写入 assistant 消息，刷新后仍能看到「本轮执行失败」。`stream_options` 降级也收紧
到只对 400/422 参数错误重试，不在鉴权/限流/网络错误上重复请求。

### 9. 排队 SSE 绕过 RunContext

排队响应以前直接 `yield` 原始事件，没有 `run_id/seq`。现在排队分支也创建独立
`RunContext`；SSE 帧在有 `seq` 时同时写 `id:`。前端按 `run_id + seq` 丢弃重复事件。

### 10. 子代理不计父级预算

子代理现在继承父级 deadline，模型 usage 计入父级 `_turn_usage` 和 `TurnGuard`；
重复的 `tools_used` 字典键也被移除。

## 验证

- 后端门禁：67 / 67，行覆盖 44.6%。
- `p51_harness_hardening_test.py`：17 checks。
- `p44_model_catalog_test.py`：21 checks。
- `p24_run_agent_test.py`：19 checks。
- 前端：86 Vitest cases，typecheck + build 通过。
- `p50_reasoning_context_test.py`：30 checks。

## 后续（不在 1.9.17）

如果要把第 6 层做到真正的「大厂级可恢复 run」，下一阶段应单独设计：

1. `RunStore`：事件按 `run_id` 追加落盘，带 TTL 和最大条数；
2. `GET /api/runs/{run_id}/events?after=seq` 或等价的重连游标；
3. 前端 `fetchEventSource` 的 `Last-Event-ID` 重连；
4. 明确 run 所有权：客户端断开后是否继续执行，以及如何停止。

这四项会改变运行语义和数据库结构，不能和本轮的最小修复混在一起。
