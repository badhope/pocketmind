# 原生 Run 事件层（1.9.20）

## 背景

1.9.18 把「事件层」补在 Python `agentd`：SQLite `run_events`、`X-Run-Id`、
按 seq 重放、活动 run、断线不取消 run。但 APK 默认跑 Kotlin 原生引擎，
不启动 Python；原生侧仍是「一次连接内 SSE」，断线/刷新后无法按 run_id
续传。1.9.20 的目标是把同一套契约完整落到 Kotlin，不再依赖 Python 兜底。

## 实现

| 组件 | 变化 |
|---|---|
| `AgentRun.kt` | 新增：`run_id`/`seq` 装饰、内存事件日志、订阅队列、终态、异步批量落库；订阅与快照在同一把锁内完成，不漏帧 |
| `AgentRun.kt` 内的 `RunManager` | 新增：每条用户消息一个 run，Agent 循环在独立线程执行；HTTP 只是订阅者，SSE 断开只移除订阅；`/api/stop` 或删会话才取消 |
| `AgentLoop.kt` | `chat()` 的事件出口从 `SseWriter` 改为 `EventSink`；`Run` 带稳定 `runId`；不再把 HTTP 连接当作执行生命周期 |
| `Store.kt` | 升到 v4：新增 `run_events` 表与三个索引；批量写入幂等；按 seq 读取；末事件状态；7 天清理；删会话级联删除 |
| `ApiRouter.kt` | `POST /api/chat` 增加 `X-Run-Id`；新增 `GET /api/runs/active`、`GET /api/runs/{id}`、`GET /api/runs/{id}/events?after=N`；SSE 心跳与合成终态 |
| `NativeEngine.kt` | `startSse(extraHeaders)`、`SseWriter` 支持 `id:` 与注释帧；新增 `EventSink` 接口 |
| `NativeScheduler.kt` / `JobAlarmReceiver.kt` | 定时任务也走 `RunManager`，headless run 同样落事件并可重放 |
| `NativeEngineService.kt` | 服务销毁时关闭 `RunManager`，取消在途 run |

## 对外契约

- `POST /api/chat`：响应头 `X-Run-Id`；SSE 每帧带 `run_id`、从 1 开始的 `seq`。
- `GET /api/runs/active?session_id=`：活动 run 返回 `run_id/session_id/last_seq/status/terminal`，没有则 404。
- `GET /api/runs/{id}`：活动 run 读内存，已结束读 SQLite；不存在或过期 404。
- `GET /api/runs/{id}/events?after=N`：活动 run 先重放再实时跟；已结束从 SQLite 重放；游标越过终态时补一个 `done`，不会空挂。
- `Last-Event-ID` 作为 `after` 的兼容读取；查询参数优先。

## 断线与删除语义

- SSE 连接断开：`streamRun` 的 `finally` 只 `unsubscribe`；`AgentRun` 继续执行，终态同步 flush 后再从 `RunManager` 移除。
- 显式停止：`POST /api/stop` 置 `Run.cancelled`，Agent 循环发 `done(stop_reason=cancelled)`。
- 删除会话：先 `markSessionDeleted`，再取消 run，再删库；`Store.deleteSession` 级联删除 `run_events`，迟到的收尾事件不会再写回已删会话。
- 事件保留 7 天；清理在 `RunManager` 初始化时执行一次，失败不阻塞聊天。

## 验证

- `EngineContractTest` 新增 4 个用例：
  - `run 事件带 run_id 与单调 seq 并可从 SQLite 重放`
  - `SSE 断开不取消 run 且之后可按 run_id 重放`
  - `活动 run 端点返回当前 run 并在结束后转为 404`
  - `删除会话会级联删除 run 事件`
- `StoreMigrationTest` 增加 v1→v4 的 `run_events` 读写断言。
- Android debug/release 各 `120 tests / 1 skip / 0 failures`；后端 `68/68`；前端 `16 files / 88 tests`；`npx tsc -b` 与生产构建通过。
- `scripts/build-apk.sh` 已产出 debug APK；release `assembleRelease` 在离线环境跳过 lintVital（lint-gradle 依赖无法解析）后构建成功。

## 边界

- 原生事件库是 APK 私有 `filesDir/pocketmind.db`，与 Termux 的 Python `agentd` 数据库不互通；两套 run 事件不跨运行时迁移。
- 原生工具执行仍是串行；只读并发池仍只在 Python。
- 原生只处理 OpenAI 兼容 `reasoning_content`；Anthropic `thinking_blocks` 仍由 Python + LiteLLM 路径处理。
- 当前环境无 adb/真机，`docs/DEVICE-TEST.md` 的锁屏/断网真机步骤未执行；JVM/Robolectric 覆盖了 HTTP/SSE/数据库链路。
