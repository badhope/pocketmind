# Agent Harness 基线

> 这份文档回答一个问题：PocketMind 的 Agent 除了「会聊天、会调工具」之外，
> 运行时该有的基础件是否齐全。对应代码在 `agentd/agent.py`、`agentd/harness.py`
> 与 `agentd/tools/`（工具运行时见 `docs/TOOL-LAYER.md`），回归套件是 `smoke/p40_harness_test.py`、`smoke/p45_harness_budget_test.py`、`smoke/p46_run_context_test.py`、`smoke/p47_tool_runtime_test.py`、`smoke/p48_tool_parallel_test.py` 与 `smoke/p49_tool_context_test.py`。

## 1. 基线矩阵（26 项）

| 能力 | 状态 | 位置 | 说明 |
|---|---|---|---|
| 模型接入 / 流式 / usage | 已有 | `agent.py:_stream`、`litellm_client.py` | OpenAI 兼容直连、LiteLLM、mock 三条路；reasoning 与 usage 单独透出 |
| 模型超时 / 重试 / 故障转移 | 已有 | `agent.py:_llm`、`litellm_client.py:chat` | 直连 SDK `timeout=180`、`max_retries=2`；LiteLLM 按 fallback 列表换模型 |
| System 组装 / 偏好 / 档案 / 技能 | 已有 | `agent.py:_build_system_prefix` | 固定前缀利于提示缓存；记忆/技能失败只降级单项 |
| 工具注册 / JSON Schema / 参数强转 | 已有 | `tools/__init__.py` | pydantic 强转，递归 `additionalProperties:false`，未知工具不静默执行 |
| 工具超时 / 只读重试 / 结构化结果 | 已有 | `tools/__init__.py:call_tool` | 只有 `safe` 工具重试；写/危险操作绝不重试 |
| 工具结果硬顶 | 已有 + **1.9.15 扩展** | `agent.py:_finish_tool`、`tools/runtime.py` | 单条 15%、硬顶 60000 字符；一轮累计 45%（8K–240K），保留首尾 |
| **工具运行时协议** | **1.9.15 新增** | `tools/runtime.py`、`agent.py:_run_tool_batch` | 围栏/对象参数解析；只读整批并发（≤4）；结果按调用顺序回填；schema 先占上下文预算 |
| **思考上下文** | **1.9.16 新增** | `reasoning.py`、`agent.py`、`subagent.py` | 捕获 reasoning / thinking_blocks → 落 assistant meta → 历史恢复；按厂商协议只对 DeepSeek V4 工具轮 / Anthropic+LiteLLM 回传 |
| 审批边界 | 已有 | `approval.py`、`agent.py:_decide_tool` | risk×mode、全局黑名单、fail-closed、危险工具「始终允许」降级 |
| 审批等待超时 | 已有 | `approval.py`、`main.py:_approval_timeout` | 默认 120 秒无响应自动拒绝，宁可不做也不静默放行 |
| ReAct / Plan / 最大链长 | 已有 | `agent.py:_loop` | Plan 不执行工具；链长可配 |
| **单轮墙钟** | **M1.3 新增** | `harness.py:TurnGuard` | 默认 900 秒；防止后台一轮跑一小时 |
| **单次模型响应墙钟** | **1.9.13 新增** | `agent.py:_loop` | 默认 180 秒；半开连接不再拖到整轮上限 |
| **单轮 Token 上限** | **1.9.13 新增** | `harness.py:TurnGuard` | 默认 0（不限）；跨多轮 tool loop 累计，达到即停止后续工具 |
| **RunContext / 事件契约** | **1.9.14 新增 + 1.9.20 原生补齐** | `run_context.py`、`main.py:_push_event`、`AgentRun.kt`（含 `RunManager`） | 每个 run 独立 run_id；队列出口统一补 seq；原生 APK 同样有 X-Run-Id、SQLite 事件日志与断线重放 |
| **连续重复调用保护** | **M1.3 新增** | `harness.py:TurnGuard` | 同工具同参数超过阈值即拦截，给模型可恢复错误 |
| **非法工具参数** | **M1.3 新增** | `agent.py:_run_one_tool` | JSON 坏了直接 failed，绝不用 `{}` 执行写/危险工具 |
| 上下文预算 / 摘要 / 裁剪 | 已有 + **硬闸** | `_load_history`、`_trim`、`harness.fit_context` | 先归档再裁剪；发送前按预算做最后硬裁剪，保持 tool 对 |
| 会话持久化 / 中断恢复 / 取消 / 排队 | 已有 | `main.py:run_agent`、`memory.py` | 同会话进行中消息入队；SSE 断开/停止取消任务；重启时孤立 tool_calls 补占位 |
| SSE 心跳 / 长审批不断连 | 已有 | `main.py:sse` | EventSourceResponse `ping=15`，审批等待 120 秒也不会被中间层掐断 |
| 长期记忆 / 检索 | 已有 | `profile_memory.py`、`mem0_memory.py`、`memory.py` | USER/FACT/JOURNAL + FTS5 + 可选 Mem0；RRF 融合 |
| 规划 / todo | 已有 + **读取** | `tools/todo.py` | `todo_write` / `todo_read` / `todo_clear` 按会话落库 |
| 技能目录 / 渐进披露 | 已有 + **原生补齐** | `skills.py`、`SkillRegistry.kt` | `SKILL.md` 只把 name+description 注入 system，正文由 `read_skill` 按需读取；两运行时同契约 |
| 子代理 | 已有 + **原生补齐（只读）** | `subagent.py`、`SubAgentRunner.kt` | 独立上下文、工具收窄、禁止嵌套、审批不豁免；原生版只暴露 `list_dir`/`read_file`，headless 拒绝写/执行，子会话用完即删 |
| 编码工具 | 已有 + **补齐** | `tools/code.py` | 读/写/改/删、grep、glob、git diff/status/log/commit、apply_patch、run_tests |
| 原子写 / 并发写保护 | **M1.3 新增** | `tools/files.py` | 同目录临时文件 + `fsync` + `os.replace`；`expected_mtime` 拒绝旧内容覆盖 |
| 可观测性 | 已有 | `metrics.py`、`telemetry.py` | Prometheus 计数、OTEL span、`/api/stats` |
| 回归门禁 | 已有 + **p40 / HarnessTest / SkillRegistryTest** | `smoke/p40_harness_test.py`、`HarnessTest.kt`、`SkillRegistryTest.kt` | Python 26 项 + Kotlin 8 项覆盖本页新增项与原生技能目录 |

## 2. 新增的运行护栏

### 单轮墙钟

`TurnGuard(max_seconds=...)` 在每一轮 LLM 调用前检查。超过上限时发出
`error` 事件并结束本轮；已经落库的 assistant / tool 消息保留，刷新页面仍能看到
停在哪一步。配置项是 `agent.max_turn_seconds`，默认 900 秒，0 表示不限制。

### 连续重复调用

同一工具、同一组参数（键排序后哈希）连续超过 `agent.repeat_tool_limit`
（默认 3）次，执行前就被拦截，返回：

```json
{"error": "检测到连续 4 次完全相同的工具调用（read_file）...", "error_code": "repeat_tool_call"}
```

这是可恢复错误：模型看到后可以换参数、换工具或直接收尾。它不替代
`max_tool_chain_depth`，而是补上「同一轮里反复撞同一堵墙」的缺口。

### 非法参数

模型偶尔会把 tool arguments 输出成半截 JSON。旧实现解析失败后退回 `{}`，
继续调用工具——对 `write_file` 等于把文件覆盖成空内容。现在解析失败直接：

- `status=failed`
- `error_code=invalid_arguments`
- 不进入审批、不执行 handler
- 错误作为 tool 消息回填，模型下一轮可以修正

### 单次模型响应墙钟

`agent.max_llm_seconds`（默认 180，0 = 关闭）包住单次 `_stream_round`。
整轮墙钟解决的是「一轮跑太久」，这个闸解决的是「一次流式请求卡在半开连接」：
没有它，模型端不结束、也不报错时，用户只能等到 900 秒整轮上限。超时后发
`error` 事件并停止本轮，不自动重试（避免重复计费）。

### 单轮 Token 上限

`agent.max_turn_tokens`（默认 0 = 不限）累计本轮所有 LLM 调用的 usage；
达到上限时停止后续工具调用并发出 `error`。它和 `context.budget_tokens`
不同：后者限制「发给模型的上下文」，前者限制「这一轮实际花掉多少 token」。

### RunContext 与事件契约

每次用户消息对应一个 `RunContext`，生成 12 位 `run_id`。所有从 `emit_now`
队列出去的 SSE 事件在唯一出口 `_push_event` 补 `run_id` 和单调递增的 `seq`；
调用方已经显式给出的字段不覆盖。取消/异常事件也走同一出口，不再有绕过队列
直接 `put_nowait` 的分支。

### Run 事件：从「连接内有序」到「跨连接可恢复」

`_push_event` 除了补 `run_id/seq`，还把事件追加到 run 的内存日志并异步批量
写入 `run_events`。SSE 断开只移除订阅者，不再取消 run；客户端用
`GET /api/runs/{run_id}/events?after=N`（或 `Last-Event-ID`）从最后消费的
seq 继续。`POST /api/chat` 响应头带 `X-Run-Id`，首帧丢失也能续传。

活动 run 的订阅者、快照和事件追加都在同一事件循环的同步段完成：先注册
队列，再拍快照，中间没有 `await`，因此不会漏掉切换窗口。run 收尾前会 flush
事件；正常、异常、取消三个出口都有终态，重放客户端不会无限等待。

事件只保留 7 天，删会话会级联删事件；删除前会给活动 run 置 `deleted`，取消
收尾补的 error 事件只留在内存，不会再写回已删会话。显式 `/api/stop` 仍是唯一
主动取消入口。
排队 envelope 仍是短连接摘要，不属于可重放 run。

### 原生 Kotlin 的同一事件层（1.9.20）

APK 不启动 Python，因此上节能力必须在 Kotlin 侧再实现一遍，否则「装 APK」与
「跑 agentd」会出现两套行为。1.9.20 的实现对应：

- `AgentRun`：`run_id + seq` 装饰、内存事件日志、订阅队列、终态、异步批量
  落库；`emit` 先追加再投递，订阅与快照在同一把锁内完成。
- `RunManager`：每条用户消息一个 run，Agent 循环在独立线程执行，HTTP 只是
  订阅者；SSE 断开只 `unsubscribe`，`/api/stop` 或删会话才 cancel。
- `Store` v4：`run_events(id, run_id, session_id, seq, event, created_at)`
  与 `UNIQUE(run_id, seq)`；默认保留 7 天，`deleteSession` 级联删除。
- 路由：`POST /api/chat` 带 `X-Run-Id`；`GET /api/runs/active?session_id=`、
  `GET /api/runs/{id}`、`GET /api/runs/{id}/events?after=N` 与
  `Last-Event-ID` 全部在原生引擎可用。
- `NativeScheduler` / `JobAlarmReceiver` 也走 `RunManager`，定时任务的
  headless run 同样有可重放的终态。

边界：原生事件层与 Python 使用同一 HTTP/SSE 契约，但数据库是 APK 私有
`filesDir` 下的 `pocketmind.db`，不与 Termux 的 agentd 共用；两套 run 事件
不跨运行时迁移。原生工具仍串行，没有 Python 的只读并发池。

### 上下文硬闸

`fit_context(messages, budget_tokens)` 在每次发给模型前运行：

1. 保留第一条 system；
2. 保留最后一条 user；
3. 从旧到新按「assistant(tool_calls) + 所有 tool 响应」整块丢弃；
4. 仍然超预算时，依次丢弃可选 system 记忆块；
5. 连固定 system + 当前问题都放不下则返回 `None`，直接报错停止，绝不把超预算请求发出去。

预算为 0 时不裁剪，保持旧行为。

### 写文件原子性

`write_file` 现在：

- 覆盖前备份，保留 `_ckpt` 撤销凭证；
- 在目标同目录生成临时文件，`fsync` 后 `os.replace`；
- 保留原文件权限位；
- 支持 `expected_mtime`，旧内容不覆盖新改动。

## 3. 编码 Agent 的 Git 工具

M1.2 的 Git 面板是给人用的；这一层补的是**模型自己能用**的 Git 工具：

- `git_status`（safe）：分支、提交、ahead/behind、脏文件、冲突；
- `git_log`（safe）：最近提交，可按路径过滤；
- `git_commit`（danger）：只提交已暂存内容，或显式指定一个 `path`；**不执行 `git add -A`**；
- `apply_patch`（write）：先 `git apply --check`，默认 dry-run，确认后才应用。

`git_commit` 故意做成 danger：提交会改历史，必须让用户看见提交说明和路径。
`apply_patch` 默认 dry-run：模型先预检，再显式 `dry_run=false` 才落盘。

## 4. 已知边界

- 当前已有**整轮墙钟 + 单次模型流式墙钟 + 工具绝对 deadline**；`Tool.timeout` 是单次上限，实际超时取「单次上限」与「本轮剩余时间」的较小值。
- 重复调用保护按「连续」判定，模型隔一次再重复不会被拦；这是为了避免误伤
  正常的轮询式读取。
- 冲突解决仍是整文件级，三栏逐块合并未做。
- 原生 Kotlin 引擎已同步补齐：配置化链长/重试、单轮墙钟、重复调用拦截、
  非法参数拒绝、预算硬闸、auto_compress；`HarnessTest.kt` 覆盖前四项。
  1.9.19 又补了 `ToolOutputBudget`（本轮累计 45%）、`meta.reasoning` 落库与
  `ReasoningContext` 回传（auto 只认 DeepSeek V4/V3.2）。1.9.20 补了原生
  `AgentRun/RunManager` 事件层（run_id/seq、SQLite 重放、断线不取消）。
  原生逐块冲突 UI 已在 M1.14 补齐；工具执行仍是串行，Python 的只读并发池
  没有下放到手机端。
- 这些是能力边界，不是回归；新增项均由 p40 与后端门禁锁定。
