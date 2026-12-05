"""p47 工具运行时：调用解析、累计预算、并发能力、严格 schema。

工具层不是“注册表里有多少个名字”，而是四条边界：
1. 模型给的 tool_call 怎么变成可执行参数（坏 JSON 必须拒绝，不能回退空参）；
2. 多轮工具结果怎么累计占用上下文（单条上限挡不住 20 条大输出）；
3. 哪些工具能并发（只读、本地、无副作用）；
4. schema 声明的 strict 与运行时校验是否一致（嵌套对象/枚举）。
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentd.harness import estimate_tools  # noqa: E402
from agentd.tools import coerce_args, get_tool, schema_stats, schemas  # noqa: E402
from agentd.tools.runtime import ToolOutputBudget, parse_tool_call  # noqa: E402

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


async def main() -> int:
    print("== P47 工具运行时 ==")

    # ---------- 调用解析 ----------
    p = parse_tool_call({"id": "c1", "function": {"name": "read_file", "arguments": '{"path":"a.txt"}'}})
    check("标准 JSON 参数解析", p.ok and p.args == {"path": "a.txt"})

    p = parse_tool_call({"function": {"name": "read_file", "arguments": '```json\n{"path":"b"}\n```'}}, 2)
    check("去 ```json 围栏", p.ok and p.args == {"path": "b"})
    check("缺 id 时补稳定 id", p.id == "call_2")

    p = parse_tool_call({"id": "c2", "function": {"name": "x", "arguments": {"a": 1}}})
    check("兼容对象形态 arguments", p.ok and p.args == {"a": 1})

    p = parse_tool_call({"id": "c3", "function": {"name": "x", "arguments": "{bad"}})
    check("坏 JSON 返回 error", not p.ok and "不是合法 JSON" in p.error)
    check("坏 JSON 不产出空参数", p.args == {})

    p = parse_tool_call({"id": "c4", "function": {"name": "x", "arguments": '["a"]'}})
    check("非对象参数被拒绝", not p.ok and "JSON 对象" in p.error)

    # ---------- 累计结果预算 ----------
    b = ToolOutputBudget.from_budget_tokens(0)
    check("预算下限 8000 字符", b.total_chars == 8000)
    b2 = ToolOutputBudget.from_budget_tokens(100_000)
    check("按预算换算累计上限", b2.total_chars == 180_000)

    b = ToolOutputBudget.from_budget_tokens(0)
    out, trunc, raw = b.clip("x" * 1000, 1000)
    check("未超限不截断", not trunc and len(out) == 1000 and raw == 1000)
    check("未超限计入已用", b.used_chars == 1000)

    b = ToolOutputBudget.from_budget_tokens(0)
    out, trunc, raw = b.clip("x" * 20_000, 6_000)
    check("单条超限截断", trunc and raw == 20_000 and len(out) <= 6_000)
    check("截断保留首尾", out.startswith("x") and out.endswith("x") and "中间省略" in out)
    check("截断后已用一致", b.used_chars == len(out))

    b = ToolOutputBudget.from_budget_tokens(0)
    b.clip("a" * 6_000, 6_000)
    out2, trunc2, _ = b.clip("b" * 6_000, 6_000)
    check("累计预算挤压后续单条", trunc2 and len(out2) <= 2_000)
    check("剩余预算归零", b.remaining == 0)
    out3, trunc3, _ = b.clip("c" * 10, 6_000)
    check("耗尽后仍保留最小可见窗口", not trunc3 and out3 == "c" * 10)
    check("snapshot 字段完整", set(b.snapshot()) == {"total_chars", "used_chars", "remaining_chars"})

    # ---------- 并发能力 ----------
    check("read_file 可并发", get_tool("read_file").parallel_safe)
    check("run_shell 不可并发", not get_tool("run_shell").parallel_safe)
    check("subagent 不进入只读池", not get_tool("subagent").parallel_safe)
    check("todo_write 虽 safe 但不可并发", not get_tool("todo_write").parallel_safe)

    # ---------- schema 与运行时一致性 ----------
    stats = schema_stats()
    check("工具清单统计有分组", "files" in stats["groups"] and stats["count"] >= 45)
    check("schema 体积可量化", stats["schema_chars"] > 10_000 and stats["approx_schema_tokens"] > 2_000)
    check("可并发工具数量可量化", stats["parallel_safe"] >= 10)
    check("estimate_tools 与统计同量级", abs(estimate_tools(schemas()) - stats["approx_schema_tokens"]) < 100)

    cleaned, err = coerce_args(get_tool("read_file"), {"path": "a", "extra": 1})
    check("顶层多余参数被拒绝", bool(err) and "extra" in err)

    cleaned, err = coerce_args(get_tool("todo_read"), {"x": 1})
    check("无参数工具拒绝多余参数", bool(err) and "不接受参数" in err)

    cleaned, err = coerce_args(get_tool("todo_write"), {
        "todos": [{"content": "a", "status": "pending", "x": 1}]
    })
    check("嵌套对象多余字段被拒绝", bool(err) and "Extra inputs" in err)

    cleaned, err = coerce_args(get_tool("todo_write"), {
        "todos": [{"content": "a", "status": "bad"}]
    })
    check("嵌套 enum 被拒绝", bool(err) and "literal_error" in err)

    cleaned, err = coerce_args(get_tool("todo_write"), {
        "todos": [{"content": "a", "status": "pending"}]
    })
    check("合法嵌套参数通过", not err and cleaned["todos"][0]["status"] == "pending")

    todo_schema = next(s for s in schemas() if s["function"]["name"] == "todo_write")
    item = todo_schema["function"]["parameters"]["properties"]["todos"]["items"]
    check("嵌套 object 带 strict 标记", item.get("additionalProperties") is False)
    check("schemas 不改动注册表原定义",
          "additionalProperties" not in get_tool("todo_write").parameters["properties"]["todos"]["items"])

    print(f"\n结果: {checks - failed} 通过 / {failed} 失败")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
