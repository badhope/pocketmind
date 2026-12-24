# 思考上下文（Reasoning Context）

从 1.9.16 起，模型的思考内容不再只是前端实时显示的一段临时文本，而是走完整链路：

```
流式 delta.reasoning_content / thinking_blocks
  → Agent._last_reasoning / _last_reasoning_details（本轮 side-channel）
  → assistant 消息 meta.reasoning / meta.reasoning_blocks（SQLite 落库）
  → 刷新后前端 restore() 还原为折叠的 ThinkingBlock
  → 下一次请求按厂商协议决定是否回传
```

## 回传协议

| 模型 / 请求 | auto 行为 | 原因 |
| --- | --- | --- |
| DeepSeek V4 + `tools` | 回传 `reasoning_content` | 历史思考缺一不可，漏了会 400 |
| DeepSeek V4 无 `tools` | 不回传 | 端点会忽略，省上下文 |
| 旧 `deepseek-r1` / `deepseek-reasoner` | 不回传 | messages 里带 reasoning 会 400 |
| Anthropic + LiteLLM | 回传 `thinking_blocks`（含 signature） | 工具续轮要求原始签名块 |
| Anthropic 直连 | 不回传 | OpenAI 兼容代理不一定认该字段 |
| OpenAI / 其他兼容端点 | 不回传 | Chat Completions 无 reasoning 字段 |

用户可在设置面板“思考内容回传”里覆盖：

- `auto`：上表策略（默认）
- `on`：强制按 `reasoning_content` 回传（自建中转/未识别厂商）
- `off`：只保存并在历史里展示，从不回传

配置键为 `llm.reasoning_context`，非法值自动回落 `auto`，不会让设置保存 422。

## 代码边界

- `agentd/reasoning.py`：纯函数，协议选择、流式块合并、meta 字段、assistant 消息附加。
- `agentd/agent.py`：`_stream` 累积 side-channel；`_loop` 在工具轮/最终回复/Plan 落 meta；`_load_history` 按当前协议恢复字段；`_estimate_tokens` 计入 reasoning。
- `agentd/subagent.py`：子代理自己的工具循环同样回传，避免 DeepSeek V4 子任务 400。
- `agentd/harness.py`：`estimate_tokens` 计入 reasoning，预算不低估。
- `agentd/web/src/store/partReducer.ts`：刷新后把 `meta.reasoning` 放回 thinking part，默认折叠。

## 为什么不存进正文

正文是用户可见答案，思考是模型内部过程。混进 content 会污染复制/导出、破坏提示缓存，
也无法按厂商协议选择性回传。meta 是自由 JSON，已有表结构无需迁移，旧会话自然兼容。

## 测试

`smoke/p50_reasoning_context_test.py` 覆盖协议矩阵、流式合并、落库、历史重建、旧 R1
丢弃、子代理回传；前端 `partReducer.test.ts` 覆盖刷新后的顺序与空 reasoning 抑制。
