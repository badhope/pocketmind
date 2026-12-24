"""工具注册表。

每个工具 = 名称 + 描述 + JSON Schema 参数 + 危险度 + 异步执行函数。
LLM 通过 OpenAI 兼容的 function calling 拿到结构化定义，
不再像旧实现那样"靠猜 shell 命令 + 自己解析 JSON"。
"""
from __future__ import annotations

import asyncio
import copy
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

Handler = Callable[..., Awaitable[dict]]


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    risk: str
    handler: Handler
    summary: str = ""          # 审批卡片上展示的一句话说明
    timeout: int = 120         # 单次执行超时（秒）
    group: str = "other"       # 工具分组：phone/files/system/voice/mcp

    @property
    def parallel_safe(self) -> bool:
        """能否与其他只读工具并发执行。

        只认「本地内建 + safe + 非 agent 组」：agent 组包含 subagent/todo_write，
        前者会再开 LLM 调用，后者虽然 risk=safe 但会改任务状态；MCP 工具最低
        risk=write，永远不会进入并发池。
        """
        return self.risk == "safe" and self.group not in ("agent", "voice")


_REGISTRY: dict[str, Tool] = {}


def register(tool: Tool) -> None:
    _REGISTRY[tool.name] = tool


def unregister(name: str) -> None:
    """移除一个工具（生命周期关闭 MCP 时使用，避免热重载留下旧 handler）。"""
    _REGISTRY.pop(name, None)


def get_tool(name: str) -> Tool | None:
    return _REGISTRY.get(name)


def all_tools() -> list[Tool]:
    return list(_REGISTRY.values())


def schema_stats() -> dict:
    """工具清单的容量快照：分组、schema 体积、可并发数量。

    给 /api/tools 和上下文预算共用。schema 是每次请求都要发给模型的固定成本，
    以前只能靠肉眼感觉「工具很多」，这里给出可比较的数字。
    """
    tools = all_tools()
    schema_json = json.dumps(schemas(), ensure_ascii=False, separators=(",", ":"))
    groups: dict[str, int] = {}
    for t in tools:
        groups[t.group] = groups.get(t.group, 0) + 1
    return {
        "count": len(tools),
        "schema_chars": len(schema_json),
        "approx_schema_tokens": len(schema_json) // 4,
        "parallel_safe": sum(1 for t in tools if t.parallel_safe),
        "groups": groups,
    }


def _strict_schema(node: Any) -> None:
    """递归给 object/array item 补 additionalProperties:false。

    旧实现只处理 properties 第一层的 object，todo_write.todos[].status 这类
    嵌套结构在 schema 里没有 strict 标记；模型多塞字段时 pydantic 也只是
    忽略，schema 与实际校验不一致。
    """
    if isinstance(node, list):
        for item in node:
            _strict_schema(item)
        return
    if not isinstance(node, dict):
        return
    if node.get("type") == "object":
        # 运行时 pydantic 对嵌套对象也是 extra=forbid；schema 必须一致，
        # 不能保留 MCP 对端声明的 additionalProperties:true 造成“声明宽松、
        # 实际拒绝”的错位。
        node["additionalProperties"] = False
    props = node.get("properties")
    if isinstance(props, dict):
        for sub in props.values():
            _strict_schema(sub)
    for key in ("items", "anyOf", "oneOf", "allOf"):
        if key in node:
            _strict_schema(node[key])


def schemas(only: set[str] | None = None, exclude: set[str] | None = None) -> list[dict]:
    """转成 OpenAI function calling 需要的 tools 参数。

    parameters 强制加 additionalProperties:false（strict mode），
    让 LLM 幻觉出的多余参数在 API 层报错而非静默忽略，
    OpenAI/DeepSeek/Kimi 均支持此属性。

    only / exclude：按工具名筛选。子代理必须用它做**权限收窄**——把完整的
    工具集交给子代理等于绕过了主代理的审批语义，是提权漏洞，不是便利。
    """
    out: list[dict] = []
    for t in all_tools():
        if only is not None and t.name not in only:
            continue
        if exclude and t.name in exclude:
            continue
        # deepcopy：schema 会在下面补齐 strict 标记；如果只做浅拷贝，嵌套对象
        # 会直接改到注册表里的原始 parameters，第二次调用得到的是被污染的定义。
        params = copy.deepcopy(t.parameters or {})
        _strict_schema(params)
        out.append({
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description,
                "parameters": params,
            },
        })
    return out


async def call_tool(
    name: str, args: dict, retries: int = 0, deadline: float | None = None
) -> dict:
    """执行工具，统一捕获异常与超时，永远返回结构化结果。

    retries：瞬时失败（超时 / 处理器抛异常）时的最大重试次数，由 settings.agent
    .max_tool_retries 提供。**只对 risk="safe" 的只读工具生效**——write/danger
    可能非幂等（发短信、写文件、跑 shell），重试等于重复副作用。处理器主动 return
    的 {"error": ...}（如「不是文件」「termux-api 未安装」）属业务结果，不重试。

    deadline：本轮 agent 的绝对截止时刻（time.monotonic() 口径）。工具超时不能
    只看自己的 120 秒——整轮 900 秒 + 连续工具调用同样必须被截断。
    """
    tool = get_tool(name)
    if tool is None:
        return {"error": f"未知工具：{name}"}
    if not isinstance(args, dict):
        args = {}
    # P1：pydantic 参数校验（类型强制 + 必填检查），模型幻觉参数直接拦下，不执行。
    # 必须使用强转后的 args（见 coerce_args 注释），否则 "false"/"500" 这类字符串
    # 会带着错误的真值语义进入 handler。
    args, err = coerce_args(tool, args)
    if err:
        return {"error": f"参数不合法：{err}"}
    try:
        extra = max(0, int(retries))
    except (TypeError, ValueError):
        extra = 0
    attempts = 1 + (extra if tool.risk == "safe" else 0)
    last: dict | None = None
    # 每个工具调用一个 OTEL span（未配置 exporter 时近乎零开销；见 agentd/telemetry.py）。
    # 此前 telemetry 里定义了 agent/scheduler/tool span 却从未接线，等于可观测性只有 HTTP 层。
    from ..telemetry import get_tracer

    with get_tracer().start_as_current_span(f"tool.{name}") as span:
        span.set_attribute("tool.name", name)
        span.set_attribute("tool.risk", tool.risk)
        span.set_attribute("tool.attempts", attempts)
        for _ in range(attempts):
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                last = {"error": f"工具 {name} 执行超时（本轮总时限已到）"}
                break
            timeout = float(tool.timeout) if remaining is None else max(0.01, min(float(tool.timeout), remaining))
            deadline_bounded = remaining is not None and timeout < float(tool.timeout)
            try:
                result = await asyncio.wait_for(tool.handler(**args), timeout=timeout)
                if isinstance(result, dict) and result.get("error"):
                    span.set_attribute("tool.error", str(result["error"])[:200])
                return result
            except TimeoutError:
                if deadline_bounded:
                    last = {
                        "error": (
                            f"工具 {name} 执行超时（本轮剩余 {max(0.0, remaining or 0):.1f}s，"
                            f"已到本轮总时限）"
                        )
                    }
                else:
                    last = {"error": f"工具 {name} 执行超时（>{timeout:.0f}s）"}
            # aqg: top-level boundary —— 失败仅降级本能力
            except Exception as e:  # noqa: BLE001 —— 工具失败必须回传给模型
                last = {"error": f"{type(e).__name__}: {e}"}
        if last:
            span.set_attribute("tool.error", str(last.get("error", ""))[:200])
        return last or {"error": f"工具 {name} 执行失败"}


# ---------- P1：参数校验（pydantic，fastapi 已带，零新增依赖） ----------
_TYPE_MAP = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
}

_model_cache: dict[str, Any] = {}


def _schema_type(spec: dict, name: str, depth: int = 0) -> Any:
    """把 JSON Schema 片段转成 pydantic 可用的类型（含嵌套 object/array/enum）。"""
    if not isinstance(spec, dict) or depth > 3:
        return Any
    enum = spec.get("enum")
    if isinstance(enum, list) and enum:
        return Literal[tuple(enum)]
    typ = str(spec.get("type", "string"))
    if typ == "object":
        return _nested_model(spec, name, depth + 1)
    if typ == "array":
        item = _schema_type(spec.get("items") or {"type": "string"}, name + "Item", depth + 1)
        return list[item]  # type: ignore[valid-type]  # 运行时动态类型
    return _TYPE_MAP.get(typ, str)


def _nested_model(spec: dict, name: str, depth: int) -> Any:
    """构造嵌套 object 的 pydantic 模型（extra=forbid，必填字段按 schema）。"""
    from pydantic import ConfigDict, Field, create_model

    props = spec.get("properties") or {}
    required = set(spec.get("required") or [])
    fields: dict[str, Any] = {}
    for key, sub in props.items():
        t = _schema_type(sub if isinstance(sub, dict) else {}, f"{name}_{key}", depth)
        desc = str((sub or {}).get("description", "")) if isinstance(sub, dict) else ""
        if key in required:
            fields[key] = (t, Field(..., description=desc))
        else:
            fields[key] = (t | None, Field(default=None, description=desc))
    return create_model(
        f"{name}Model",
        __config__=ConfigDict(extra="forbid"),
        **fields,
    )


def _build_model(tool: Tool):
    """由 JSON Schema 构造 pydantic 模型：类型强制、必填校验、未知字段拒绝。"""
    if tool.name in _model_cache:
        return _model_cache[tool.name]
    from pydantic import ConfigDict, Field, create_model

    params = tool.parameters or {}
    props = params.get("properties", {}) or {}
    required = set(params.get("required", []) or [])
    fields: dict[str, Any] = {}
    for key, spec in props.items():
        spec = spec if isinstance(spec, dict) else {}
        t = _schema_type(spec, f"{tool.name}_{key}")
        desc = str(spec.get("description", ""))
        if key in required:
            fields[key] = (t, Field(..., description=desc))
        else:
            fields[key] = (t | None, Field(default=None, description=desc))
    model = create_model(
        f"{tool.name}Args",
        __config__=ConfigDict(extra="forbid"),
        **fields,
    )
    _model_cache[tool.name] = model
    return model


def validate_args(tool: Tool, args: dict) -> str:
    """返回错误描述字符串；空字符串 = 通过（保留旧签名，兼容既有调用方）。"""
    return coerce_args(tool, args)[1]


def coerce_args(tool: Tool, args: dict) -> tuple[dict, str]:
    """校验并**返回强转后的参数**：(args, 错误描述)。

    为什么必须回传强转结果：pydantic 会把 "false" 转成 False、"500" 转成 500，
    但旧实现只取错误字符串，真正传给 handler 的仍是模型给的原始值 ——
    于是 set_wifi(enabled="false") 里字符串非空 → 真值 → **反而把 WiFi 打开**；
    vibrate("500") 则直接 TypeError。校验和强转结果必须一起用。
    """
    props = (tool.parameters or {}).get("properties") or {}
    if not props:
        # schema 声明 additionalProperties:false，无参数工具却收到字段时也要拒绝，
        # 否则模型幻觉参数会被静默丢弃，执行结果与模型自述不一致。
        if args:
            return args, f"该工具不接受参数：{', '.join(sorted(str(k) for k in args))}"[:200]
        return args, ""
    try:
        cleaned = _build_model(tool).model_validate(args)
        values = cleaned.model_dump(exclude_none=True)
        for key, value in values.items():
            enum = (props.get(key) or {}).get("enum")
            if enum and value not in enum:
                return args, f"{key} 必须是 {enum} 之一，收到 {value!r}"[:200]
        # exclude_none：模型用 null 表示"用默认值"，透传 None 会覆盖 handler 默认参数
        # （如 list_dir(path=None) → Path(None) 抛 TypeError）
        return values, ""
    except Exception as e:  # noqa: BLE001
        return args, " ".join(str(e).split())[:200]


# 导入子模块完成注册（必须在 _REGISTRY 定义之后）
# agent 自有能力（knowledge/todo）依赖 tools.ctx 提供的会话上下文
from . import code, files, knowledge, net, shell, subagent_tool, todo  # noqa: E402,F401
from . import (  # noqa: E402,F401  # phone 是子包，统一注册 system/comm/sensors/network/media
    phone as _phone_pkg,
)

# 可选能力：离线语音（sherpa-onnx 未安装时注册仍成功，调用时返回安装指引）
from . import voice as _voice  # noqa: E402

_voice.register_voice_tool()
