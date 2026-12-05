"""一次 Agent run 的上下文与事件契约。

Harness 的护栏负责「能不能继续」，这里负责「这次运行是谁、事件属于谁」。
每个 run 有独立 ``run_id``；所有从队列出去的 SSE 事件统一补 ``run_id`` 和
单调递增的 ``seq``，前端/日志/后续断线重连可以按同一契约定位一次运行。

刻意不把整个 run 状态塞进这个对象：取消、排队、task 生命周期仍由 main.py
的 runs 字典持有；这里只做轻量的运行标识与事件装饰，避免和调度状态耦合。
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field


@dataclass(slots=True)
class RunContext:
    session_id: str = ""
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    started_at: float = field(default_factory=time.monotonic)
    seq: int = 0

    def decorate(self, event: dict) -> dict:
        """给事件补 run_id/seq；调用方已显式提供时不覆盖。"""
        self.seq += 1
        out = dict(event)
        out.setdefault("run_id", self.run_id)
        out.setdefault("seq", self.seq)
        return out

    def snapshot(self) -> dict:
        """无正文的运行摘要，供日志/调试端点使用。"""
        return {
            "run_id": self.run_id,
            "session_id": self.session_id,
            "seq": self.seq,
            "elapsed_ms": int((time.monotonic() - self.started_at) * 1000),
        }
