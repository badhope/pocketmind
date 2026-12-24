# 事件层补齐（1.9.18）

本层解决的是一件事：**一次 run 的生命周期不再绑死在一条 SSE 连接上**。

## 结论

1.9.17 的事件层只有 `run_id / seq` 和前端去重，连接一断，后端会取消 run，事件也
无法跨连接恢复。1.9.18 补上了持久化、重放、订阅者解耦和刷新重挂，事件层从
「有条件完整」变为完整。

| 能力 | 实现 |
|---|---|
| run 身份 | `RunContext` 生成 12 位 `run_id`；首帧 `session` 事件也落库 |
| 事件顺序 | 所有事件经 `_push_event` 统一补单调 `seq` |
| 事件持久化 | SQLite `run_events(run_id, session_id, seq, event, created_at)`，批量写入 |
| 跨连接重放 | `GET /api/runs/{run_id}/events?after=N` 或 `Last-Event-ID` |
| 活动 run 查询 | `GET /api/runs/active?session_id=...` |
| 终态查询 | `GET /api/runs/{run_id}` 返回 `running/done/error/interrupted` |
| 断连语义 | SSE 断开只移除订阅者；run 继续执行，直到显式 `/api/stop` 或删会话 |
| 前端续传 | POST 流断后按 `run_id + last_seq` GET，不重发用户消息、不重复折叠旧帧 |
| 刷新重挂 | `loadSession` 发现 active run 后重放 0..N 并跟到终态 |
| 清理 | 启动时删除 7 天前事件；删会话级联删除该会话事件 |
| 删除竞态 | 删会话先置 run.deleted，取消后的收尾事件不再落库 |

## 请求头与游标

- `POST /api/chat` 的 SSE 响应头带 `X-Run-Id`。即使第一帧之前断线，前端也有
  run_id 可以重放。
- 每个 SSE 帧有 `id: <seq>`；客户端可把最后消费的 seq 作为 `after` 查询参数，
  也可发标准 `Last-Event-ID` 头。
- 重放游标越过终态时，服务端补一个 `done` 收尾帧，客户端不会因为等待下一帧
  而挂起。

## 为什么不是只改一行

只删除 `cancel_run` 会得到「连接断了但事件没人接收、也没法恢复」的半成品。
本层必须同时具备：

1. 事件先写内存再投递，终态不会因订阅者慢而丢；
2. 事件按批写入 SQLite，流式 token 不会每块 fsync；
3. 订阅和快照在同一段无 `await` 的同步代码里完成，避免漏事件窗口；
4. 显式 stop 仍是唯一主动取消入口，断连不等于用户停止。

## 刻意保留的边界

- **排队 envelope 仍是短连接摘要**：同一会话已有 run 时，第二条消息返回
  `queued` 后由当前 run 的 `pending` 接续；它不是独立可重放的 run。单客户端
  （前端已有本地串行队列）不会走这条路径，多客户端同时发消息仍属于下一阶段。
- **事件日志按时间清理，不按单 run 大小封顶**：手机本地单用户场景 7 天足够；
  加硬上限会带来「重放到一半丢终态」的新问题。
- **单进程内存无跨进程恢复**：进程被杀后，未 flush 的内存事件无法重放；已
  flush 的事件可从库读回。要做到进程级恢复，需要独立 worker/任务所有权。

## 回归

- `smoke/p52_run_events_test.py`：24 checks
  - 事件按 seq 读回、after 游标、done/interrupted 状态、prune、删会话级联；
  - 活动 run 投递 + 落库、断连后继续、终态可重放；
  - 已删除会话的 run 不再落库（取消收尾不能把正文写回）；
  - TestClient：status、events、X-Run-Id、active、404。
- 前端 `runReconnect.test.ts`：POST 断线后从 last_seq 续传、刷新发现 active run。
- 全量后端门禁 68/68，前端 88 tests。
