"""工具运行时协议：调用解析、结果预算、并发判定。

注册表（``agentd/tools/__init__.py``）回答「有哪些工具、参数长什么样」；
这里回答「一次调用怎么进来、结果怎么出去、什么时候可以并发」。

为什么独立成模块：主循环此前把 JSON 解析、截断、并发判断都写在
``_run_one_tool`` 里，模型层（tool_calls 分片）和上下文层（结果预算）
的边界混在一起，任何一个改动都要靠整轮对话回归。这里只做纯函数/小对象，
可以单独测，也可以被 subagent、MCP、未来的执行器复用。
"""
from __future__ import annotations

import json
from dataclasses import dataclass

# 单轮工具结果累计预算：占上下文预算的 45%，并有硬顶。为什么不是按单条：
# 20 次工具调用每次 60K 字符，累计可以超过 100 万字符，单条上限完全挡不住
# 「反复 cat 大文件」把上下文挤爆；累计预算才是真正跟上下文层对齐的闸门。
TOOL_OUTPUT_BUDGET_RATIO = 0.45
MAX_TOTAL_TOOL_CHARS = 240_000
MIN_TOTAL_TOOL_CHARS = 8_000
MIN_CALL_CHARS = 400

_TRUNC_MARK = "\n…（中间省略，如需完整结果可用 shell/文件工具查看）…\n"


@dataclass
class ToolCall:
    """模型一条 tool_call 的规范化结果。

    ``arguments_raw`` 保留原样用于日志/元数据；``args`` 是解析后的对象。
    解析失败时 ``error`` 非空，执行层必须拒绝执行，不能回退成空参数
    （旧实现曾把 ``JSONDecodeError`` 回退成 ``{}``，对 write_file 就是清空文件）。
    """

    id: str
    name: str
    args: dict
    arguments_raw: str = ""
    error: str = ""
    index: int = 0

    @property
    def ok(self) -> bool:
        return not self.error


def _strip_fence(text: str) -> str:
    """去掉模型常见的 ```json 围栏；只处理整段包裹，不做危险的“修复”。"""
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip()


def parse_tool_call(call: dict, index: int = 0) -> ToolCall:
    """把 OpenAI 形态的 tool_call 解析成 ToolCall。

    - arguments 允许字符串（标准）或对象（部分兼容端点会直接给对象）；
    - 字符串允许被 ```json 围栏包裹（本地/思考模型常见）；
    - 空字符串视为 {}（无参数工具）；
    - 其余一律返回 error，由执行层回填成 failed，不执行。
    """
    fn = (call or {}).get("function") or {}
    name = str(fn.get("name") or (call or {}).get("name") or "")
    tid = str((call or {}).get("id") or f"call_{index}")
    raw = fn.get("arguments")
    if isinstance(raw, dict):
        return ToolCall(id=tid, name=name, args=dict(raw), arguments_raw=json.dumps(raw, ensure_ascii=False), index=index)
    if raw is None:
        return ToolCall(id=tid, name=name, args={}, arguments_raw="", index=index)
    if not isinstance(raw, str):
        return ToolCall(id=tid, name=name, args={}, arguments_raw=str(raw),
                        error="工具参数必须是 JSON 字符串或对象", index=index)
    text = _strip_fence(raw)
    if not text:
        return ToolCall(id=tid, name=name, args={}, arguments_raw=raw, index=index)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        return ToolCall(id=tid, name=name, args={}, arguments_raw=raw,
                        error=f"工具参数不是合法 JSON：{exc.msg}（位置 {exc.pos}）", index=index)
    if not isinstance(parsed, dict):
        return ToolCall(id=tid, name=name, args={}, arguments_raw=raw,
                        error="工具参数必须是 JSON 对象", index=index)
    return ToolCall(id=tid, name=name, args=parsed, arguments_raw=raw, index=index)


def _clip_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= len(_TRUNC_MARK) + 120:
        return text[:max(0, limit)]
    half = max(100, (limit - len(_TRUNC_MARK)) // 2)
    return text[:half] + _TRUNC_MARK + text[-half:]


@dataclass
class ToolOutputBudget:
    """一轮对话里所有工具结果的累计字符预算。

    ``clip`` 同时受单条上限和剩余总量约束；返回 ``(文本, 是否截断, 原始字符数)``。
    截断保留首尾，避免丢掉命令输出的头部上下文和尾部错误信息。
    """

    total_chars: int
    used_chars: int = 0

    @classmethod
    def from_budget_tokens(cls, budget_tokens: int) -> ToolOutputBudget:
        try:
            b = int(budget_tokens or 0)
        except (TypeError, ValueError):
            b = 0
        total = int(b * 4 * TOOL_OUTPUT_BUDGET_RATIO)
        total = max(MIN_TOTAL_TOOL_CHARS, min(total, MAX_TOTAL_TOOL_CHARS))
        return cls(total_chars=total)

    @property
    def remaining(self) -> int:
        return max(0, self.total_chars - self.used_chars)

    def clip(self, text: str, per_call_limit: int) -> tuple[str, bool, int]:
        raw_len = len(text)
        try:
            per = max(1, int(per_call_limit))
        except (TypeError, ValueError):
            per = MIN_CALL_CHARS
        # 预算耗尽后仍给最小窗口：空字符串会让模型完全看不到错误，
        # 反而更容易陷入重复调用；400 字符的超出量相对于上下文可忽略。
        allowed = max(MIN_CALL_CHARS, min(per, self.remaining))
        if raw_len <= allowed:
            self.used_chars += raw_len
            return text, False, raw_len
        clipped = _clip_text(text, allowed)
        self.used_chars += len(clipped)
        return clipped, True, raw_len

    def snapshot(self) -> dict:
        return {
            "total_chars": self.total_chars,
            "used_chars": self.used_chars,
            "remaining_chars": self.remaining,
        }
