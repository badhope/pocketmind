"""思考内容（reasoning）的存储与回传协议。

为什么不能“所有模型都把 reasoning 塞回 messages”：
- DeepSeek V4 在**带 tools**的多轮请求里要求完整回传历史 `reasoning_content`，
  漏了会直接 400；不带 tools 时又会忽略该字段。
- Anthropic 扩展思考要求回传带 signature 的 `thinking_blocks`，且需要签名。
- OpenAI Chat Completions 没有 reasoning 消息字段，乱塞会被端点拒绝。

所以这里按 ModelProfile 做协议选择，只产生三种结果：
`none` / `reasoning_content` / `thinking_blocks`。默认 auto 只为已知要求的
组合启用；用户可在 `llm.reasoning_context` 强制 on/off。
"""

from __future__ import annotations

import re
from typing import Any

from .model_catalog import ModelProfile

NONE = "none"
CONTENT = "reasoning_content"
BLOCKS = "thinking_blocks"

_TEXT_KEYS = ("thinking", "text", "content", "reasoning")


def normalize_mode(value: Any) -> str:
    v = str(value or "auto").strip().lower()
    return v if v in ("auto", "on", "off") else "auto"


def protocol_for(
    profile: ModelProfile,
    has_tools: bool,
    requested: str = "auto",
    *,
    litellm: bool = False,
) -> str:
    """返回当前模型/请求应该使用的 reasoning 回传协议。"""
    mode = normalize_mode(requested)
    # 没有 tools 时，DeepSeek 明确忽略 reasoning；Anthropic 也不需要跨轮
    # thinking blocks（它们只约束工具续轮），省掉可以少占上下文。
    if not has_tools or mode == "off":
        return NONE
    provider = str(profile.provider or "").lower()
    model = str(profile.model or "").lower().replace(".", "_")
    if mode == "on":
        return BLOCKS if provider == "anthropic" else CONTENT
    if provider == "anthropic":
        # thinking_blocks 是 LiteLLM/Anthropic Messages 的客户端协议；直连
        # OpenAI 兼容代理未必接受，auto 只在使用 LiteLLM 时启用。
        return BLOCKS if litellm else NONE
    # 自建中转常常把 provider 选成 custom，但模型名仍是 deepseek-v4-*；
    # 按模型名兜底识别，避免中转场景漏回传导致 400。
    if "deepseek" in model and re.search(r"v4|v3_2", model):
        return CONTENT
    return NONE


def _block_key(item: dict) -> tuple[str, str]:
    """流式块的合并键：优先 index，其次 type（无 index 的块按类型续写）。"""
    idx = item.get("index")
    if idx is not None:
        return ("index", str(idx))
    return ("type", str(item.get("type") or "thinking"))


def merge_blocks(current: list[dict] | None, incoming: Any) -> list[dict]:
    """合并流式 reasoning_details/thinking_blocks。

    流式响应会把一个 thinking 块拆成多片：`thinking` 文本逐片到，`signature`
    只在末尾出现。按 index 合并字段；没有 index 时按 type 连续拼接，避免生成
    几十个碎片块让 Anthropic 400。
    """
    out = [dict(x) for x in (current or []) if isinstance(x, dict)]
    if not isinstance(incoming, list):
        return out
    for raw in incoming:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        sig = item.get("signature")
        if sig and any(x.get("signature") == sig for x in out):
            continue
        key = _block_key(item)
        target = None
        if key[0] == "index":
            target = next((x for x in out if _block_key(x) == key), None)
        else:
            # 无 index：最后一组同类型块如果已经有 signature，说明是完整块，
            # 后面的同类型内容应新开一块；否则继续拼接。
            same = [x for x in out if _block_key(x) == key]
            if same and not same[-1].get("signature"):
                target = same[-1]
        if target is None:
            target = {}
            target.update({k: v for k, v in item.items() if k not in _TEXT_KEYS})
            for k in _TEXT_KEYS:
                if isinstance(item.get(k), str):
                    target[k] = item[k]
            out.append(target)
            continue
        for k in _TEXT_KEYS:
            if isinstance(item.get(k), str):
                target[k] = str(target.get(k) or "") + item[k]
        for k, v in item.items():
            if k not in _TEXT_KEYS:
                # index 只用于合并，不写回协议块
                if k != "index":
                    target[k] = v
    return out


def reasoning_meta(reasoning: str, blocks: list[dict] | None) -> dict:
    """落库到 assistant message 的 meta 字段（完整，不截断）。"""
    meta: dict = {}
    if reasoning:
        meta["reasoning"] = reasoning
    if blocks:
        meta["reasoning_blocks"] = blocks
    return meta


def attach(
    message: dict,
    reasoning: str | None,
    blocks: list[dict] | None,
    protocol: str,
) -> dict:
    """把 reasoning 字段附加到一条 assistant 消息（原地返回，便于链式调用）。"""
    if protocol == CONTENT and reasoning:
        message["reasoning_content"] = reasoning
    elif protocol == BLOCKS and blocks:
        message["thinking_blocks"] = [
            {k: v for k, v in b.items() if k != "index"} for b in blocks
        ]
    return message


def from_meta(meta: dict | None, protocol: str) -> dict:
    """从历史 meta 还原需要回传的 reasoning 字段。"""
    meta = meta or {}
    reasoning = meta.get("reasoning") if isinstance(meta.get("reasoning"), str) else ""
    blocks = meta.get("reasoning_blocks") if isinstance(meta.get("reasoning_blocks"), list) else None
    fields: dict = {}
    if protocol == CONTENT and reasoning:
        fields["reasoning_content"] = reasoning
    elif protocol == BLOCKS and blocks:
        fields["thinking_blocks"] = [
            {k: v for k, v in b.items() if k != "index"} for b in blocks
        ]
    return fields


def delta_details(delta: Any) -> list[dict]:
    """从 SDK delta 读取 reasoning_details / thinking_blocks（含 model_extra）。"""
    for attr in ("reasoning_details", "thinking_blocks"):
        value = getattr(delta, attr, None)
        if isinstance(value, list):
            return value
    for attr in ("model_extra", "provider_specific_fields"):
        extra = getattr(delta, attr, None)
        if isinstance(extra, dict):
            for key in ("reasoning_details", "thinking_blocks"):
                value = extra.get(key)
                if isinstance(value, list):
                    return value
    return []
