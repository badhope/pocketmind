"""p43 生命周期模块：注入 fake store/scheduler，验证启动/关闭顺序与状态回写。"""

import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentd.config import Settings
from agentd.lifecycle import LifecycleDeps, build_lifespan

checks = 0
failed = 0


def check(name: str, cond: bool) -> None:
    global checks, failed
    checks += 1
    if cond:
        print(f"  ✅ {name}")
    else:
        failed += 1
        print(f"  ❌ {name}")


class FakeStore:
    fts_page_size = 50

    def __init__(self):
        self.events = []
        self.closed = False

    async def start(self):
        self.events.append("start")

    async def cleanup_expired(self, days):
        self.events.append(f"cleanup:{days}")

    async def close(self):
        self.closed = True
        self.events.append("close")


class FakeScheduler:
    def __init__(self):
        self.events = []

    def start(self):
        self.events.append("start")

    def shutdown(self):
        self.events.append("shutdown")


async def run_case():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        settings = Settings(root / "config.json")
        store = FakeStore()
        scheduler = FakeScheduler()
        states = []

        def mark(name):
            def setter(value):
                states.append((name, value))

            return setter

        deps = LifecycleDeps(
            settings=settings,
            approval=None,
            get_store=lambda: store,
            scheduler=scheduler,
            is_mock=lambda: True,
            get_tg_token=lambda: "",
            get_tg_chat_id=lambda: "",
            set_profile=mark("profile"),
            set_skills=mark("skills"),
            set_mem0=mark("mem0"),
            set_tg_gateway=mark("tg"),
            set_mcp_hub=mark("mcp"),
        )
        async with build_lifespan(deps)(None):
            check("store.start 先于其他启动", store.events[0] == "start")
            check("profile 已回写", any(n == "profile" for n, _ in states))
            check("skills 已回写", any(n == "skills" for n, _ in states))
            check("mem0 已回写（未启用时 None）", any(n == "mem0" and v is None for n, v in states))
            check("scheduler 已启动", scheduler.events == ["start"])
        check("关闭时 scheduler.shutdown", scheduler.events[-1] == "shutdown")
        check("关闭时 store.close", store.closed and store.events[-1] == "close")


def main() -> int:
    asyncio.run(run_case())
    print(f"结果: {checks - failed} 通过 / {failed} 失败")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
