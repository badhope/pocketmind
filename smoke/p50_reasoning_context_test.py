#!/usr/bin/env python3
"""P50 思考上下文：捕获、落库、历史恢复、按厂商协议回传。

重点不是“能显示 thinking”，而是四个边界：
1. 流式 reasoning 要合并成完整文本，thinking_blocks 要保留 signature；
2. 落库 meta 后刷新仍能看到（前端 restore 另有单测）；
3. DeepSeek V4 + tools 的历史必须带 reasoning_content，否则会 400；
4. 旧 R1 / 无 tools / OpenAI 默认不回传，避免反向 400。
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentd.model_catalog import ModelProfile, resolve_model_profile  # noqa: E402
from agentd.reasoning import (  # noqa: E402
    BLOCKS,
    CONTENT,
    NONE,
    attach,
    merge_blocks,
    protocol_for,
)

checks = 0
failed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global checks, failed
    checks += 1
    if cond:
        print(f"  ✅ {name}")
    else:
        failed += 1
        print(f"  ❌ {name}" + (f" — {detail}" if detail else ""))


def profile(provider: str, model: str) -> ModelProfile:
    p = resolve_model_profile({"llm": {"provider": provider, "model": model}})
    return p


class FakeLLM:
    """每轮一组 (content, reasoning, tool_calls, reasoning_details)。"""

    def __init__(self, rounds):
        self.rounds = rounds
        self.i = 0
        self.seen: list[list[dict]] = []

    async def chat(self, messages, tools):
        self.seen.append([dict(m) for m in messages])
        batch = self.rounds[self.i] if self.i < len(self.rounds) else [("（结束）", None, None, None)]
        self.i += 1
        for content, reasoning, tcs, details in batch:
            delta = SimpleNamespace(
                content=content, reasoning_content=reasoning,
                tool_calls=tcs, reasoning_details=details,
            )
            yield SimpleNamespace(choices=[SimpleNamespace(delta=delta)])


def tc(index: int, cid: str, name: str, args: str):
    return SimpleNamespace(index=index, id=cid,
                           function=SimpleNamespace(name=name, arguments=args))


async def main() -> int:
    print("== P50 思考上下文 ==")

    # ---------- 协议选择 ----------
    ds4 = profile("deepseek", "deepseek-v4-pro")
    check("DeepSeek V4 + tools → reasoning_content",
          protocol_for(ds4, True) == CONTENT, protocol_for(ds4, True))
    check("DeepSeek V4 无 tools → 不回传", protocol_for(ds4, False) == NONE)
    check("旧 DeepSeek R1 → 不回传（避免 400）",
          protocol_for(profile("deepseek", "deepseek-r1"), True) == NONE)
    check("旧 reasoner → 不回传",
          protocol_for(profile("deepseek", "deepseek-reasoner"), True) == NONE)
    anth = profile("anthropic", "claude-sonnet-4-5")
    check("Anthropic 默认直连不塞 thinking_blocks",
          protocol_for(anth, True) == NONE)
    check("Anthropic + LiteLLM → thinking_blocks",
          protocol_for(anth, True, litellm=True) == BLOCKS)
    check("自定义中转上的 deepseek-v4 也自动回传",
          protocol_for(profile("custom", "deepseek-v4-pro"), True) == CONTENT)
    check("显式 on 强制 reasoning_content",
          protocol_for(profile("custom", "my-relay"), True, "on") == CONTENT)
    check("显式 off 全部关闭",
          protocol_for(ds4, True, "off") == NONE and protocol_for(anth, True, "off", litellm=True) == NONE)
    check("坏配置回落 auto", protocol_for(ds4, True, "yes") == CONTENT)

    # ---------- 流式合并 ----------
    blocks = merge_blocks(None, [
        {"type": "thinking", "thinking": "先看", "index": 0},
        {"type": "thinking", "thinking": "文件", "index": 0},
    ])
    check("同 index 文本拼接", blocks[0]["thinking"] == "先看文件", str(blocks))
    blocks = merge_blocks(blocks, [{"type": "thinking", "thinking": "", "signature": "sig-1", "index": 0}])
    check("signature 保留", blocks[0].get("signature") == "sig-1", str(blocks))
    blocks = merge_blocks(blocks, [{"type": "thinking", "thinking": "", "signature": "sig-1", "index": 0}])
    check("同 signature 不重复追加", len(blocks) == 1 and blocks[0]["thinking"] == "先看文件", str(blocks))
    blocks2 = merge_blocks(None, [
        {"type": "thinking", "thinking": "a"},
        {"type": "thinking", "thinking": "b"},
        {"type": "thinking", "thinking": "", "signature": "sig-2"},
    ])
    check("无 index 按类型续写而非碎片化",
          len(blocks2) == 1 and blocks2[0]["thinking"] == "ab"
          and blocks2[0]["signature"] == "sig-2", str(blocks2))

    msg = attach({"role": "assistant", "content": "x"}, "思考", blocks, BLOCKS)
    check("thinking_blocks 带 signature", msg["thinking_blocks"][0]["signature"] == "sig-1")
    check("回传时剔除 index 内部字段", "index" not in msg["thinking_blocks"][0], str(msg))
    msg2 = attach({"role": "assistant", "content": "x"}, "思考", None, NONE)
    check("none 协议不塞字段", "reasoning_content" not in msg2 and "thinking_blocks" not in msg2)

    # ---------- Agent 捕获 + 落库 + 回传 ----------
    from agentd.agent import Agent
    from agentd.config import Settings
    from agentd.memory import Store

    td = Path(tempfile.mkdtemp(prefix="p50-"))
    store = Store(td / "agent.db")
    await store.start()
    s = Settings(td / "config.json")
    s.save({"llm": {"provider": "deepseek", "model": "deepseek-v4-pro"},
            "permission_mode": "auto"})
    a = Agent(store, s, mock=True)
    fake = FakeLLM([
        [(None, "先读一下", [tc(0, "c1", "read_file", '{"path":"missing.txt"}')], None)],
        [("结论", "收尾思考", None, None)],
    ])
    a._llm = lambda: fake
    sid = await store.create_session()
    events: list[dict] = []

    async def emit(ev):
        events.append(ev)

    await a._loop(sid, [{"role": "user", "content": "读文件"}],
                  [{"type": "function", "function": {"name": "read_file", "parameters": {}}}],
                  emit, None, "auto", 4, 0, {})
    stored = await store.get_messages(sid)
    asst = [m for m in stored if m["role"] == "assistant"]
    check("配置默认 auto", s.llm().get("reasoning_context") == "auto", str(s.llm()))
    s.save({"llm": {"reasoning_context": "on"}})
    check("配置接受 on", s.llm().get("reasoning_context") == "on")
    s.save({"llm": {"reasoning_context": "bogus"}})
    check("非法值回落 auto（保存不 422）", s.llm().get("reasoning_context") == "auto")
    check("捕获完整 reasoning（含工具轮）", a._last_reasoning == "收尾思考", a._last_reasoning)
    check("工具轮 assistant 落库 reasoning", asst[0]["meta"].get("reasoning") == "先读一下", str(asst[0]))
    check("最终 assistant 落库 reasoning", asst[-1]["meta"].get("reasoning") == "收尾思考", str(asst[-1]))
    check("thinking SSE 仍照常转发",
          any(e["type"] == "thinking" and "先读" in e.get("text", "") for e in events))

    # 第二次请求（工具轮）必须带 reasoning_content
    msgs2 = fake.seen[1]
    sent_asst = [m for m in msgs2 if m["role"] == "assistant" and m.get("tool_calls")]
    check("DeepSeek V4 第二次请求回传 reasoning_content",
          bool(sent_asst) and sent_asst[0].get("reasoning_content") == "先读一下", str(sent_asst)[:200])

    # 历史重建：同一协议
    hist = await a._load_history(
        session_id=sid, mem_cfg={}, budget_tokens=0, auto_compress=False,
        compress_threshold=0, reasoning_protocol=CONTENT)
    hist_asst = [m for m in hist if m["role"] == "assistant"]
    check("历史重建带回 reasoning_content",
          hist_asst and hist_asst[0].get("reasoning_content") == "先读一下", str(hist_asst)[:200])
    hist_none = await a._load_history(
        session_id=sid, mem_cfg={}, budget_tokens=0, auto_compress=False,
        compress_threshold=0, reasoning_protocol=NONE)
    check("非 DeepSeek 协议历史不带 reasoning 字段",
          all("reasoning_content" not in m for m in hist_none))

    # ---------- 旧 R1 必须丢弃 ----------
    s2 = Settings(td / "config2.json")
    s2.save({"llm": {"provider": "deepseek", "model": "deepseek-r1"}, "permission_mode": "auto"})
    a2 = Agent(store, s2, mock=True)
    hist_r1 = await a2._load_history(
        session_id=sid, mem_cfg={}, budget_tokens=0, auto_compress=False,
        compress_threshold=0,
        reasoning_protocol=protocol_for(resolve_model_profile(s2.get()), True))
    check("旧 R1 历史不回传 reasoning_content",
          all("reasoning_content" not in m for m in hist_r1))

    # ---------- 子代理 ----------
    from agentd.subagent import run_subagent
    s3 = Settings(td / "config3.json")
    s3.save({"llm": {"provider": "deepseek", "model": "deepseek-v4-pro"}, "permission_mode": "auto"})
    a3 = Agent(store, s3, mock=True)
    fake3 = FakeLLM([
        [(None, "子代理思考", [tc(0, "s1", "todo_read", "{}")], None)],
        [("完成", None, None, None)],
    ])
    a3._llm = lambda: fake3
    res = await run_subagent(a3, "读一下 todo", max_iters=3)
    check("子代理能跑完", res.get("ok") is True, str(res)[:200])
    sub_asst = [m for m in fake3.seen[1] if m["role"] == "assistant" and m.get("tool_calls")]
    check("子代理工具轮回传 reasoning_content",
          sub_asst and sub_asst[0].get("reasoning_content") == "子代理思考", str(sub_asst)[:200])

    await store.close()
    print(f"\n{checks - failed}/{checks} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
