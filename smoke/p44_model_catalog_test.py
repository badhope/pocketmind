"""p44 模型能力目录：窗口估算、自动上下文预算、思考模型识别。"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentd.agent import Agent, _tool_result_limited  # noqa: E402
from agentd.config import Settings  # noqa: E402
from agentd.model_catalog import (  # noqa: E402
    effective_context_budget,
    effective_output_tokens,
    is_reasoning_model,
    resolve_model_profile,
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


def profile(provider: str, model: str, base_url: str = ""):
    return resolve_model_profile(
        {"llm": {"provider": provider, "model": model, "base_url": base_url}}
    )


def main() -> int:
    p = profile("openai", "gpt-4o")
    check("gpt-4o 识别为 128K 窗口", p.context_window == 128_000, str(p))
    check("模型规则优先于 provider", p.source == "model")
    check("思考模型标记为 False", p.reasoning is False)

    p2 = profile("custom", "deepseek-v4-pro")
    check("deepseek 识别为 128K", p2.context_window == 128_000 and p2.provider == "deepseek")

    p3 = profile("custom", "unknown-model", "https://api.moonshot.cn/v1")
    check("custom 端点按 base_url 推断 provider", p3.provider == "kimi", str(p3))
    check("推断出的 provider 使用其窗口", p3.context_window == 131_072)

    p4 = profile("custom", "unknown-model")
    check("完全未知时回退 32K", p4.context_window == 32_768 and p4.source == "generic")
    p5 = profile("", "totally-unknown-model")
    check("空 provider 且未知时标记 generic", p5.source == "generic")

    check("自动预算 = 128K × 75%", effective_context_budget(0, p) == 96_000)
    check("显式小预算原样生效", effective_context_budget(10_000, p) == 10_000)
    check("自动预算硬顶 200K", effective_context_budget(0, profile("google", "gemini-2.5-pro")) == 200_000)
    check("显式预算超过 32K 窗口时收敛到 75%",
          effective_context_budget(200_000, p4) == 24_576,
          str(effective_context_budget(200_000, p4)))
    check("输出默认 4096 不放大", effective_output_tokens(4_096, p) == 4_096)
    check("输出按 128K 窗口 25% 收敛上限", effective_output_tokens(65_536, p) == 32_000)
    check("32K 模型输出不超过 8K", effective_output_tokens(65_536, p4) == 8_192)

    check("deepseek-r1 识别为思考模型", is_reasoning_model("deepseek-r1") is True)
    check("claritan-r1-7b 不误报", is_reasoning_model("claritan-r1-7b") is False)

    with tempfile.TemporaryDirectory() as td:
        s = Settings(Path(td) / "config.json")
        s.save(
            {
                "llm": {
                    "provider": "openai",
                    "model": "gpt-4o",
                    "base_url": "https://api.openai.com/v1",
                    "api_key": "x",
                },
                "context": {"budget_tokens": 0},
            }
        )
        a = Agent(None, s, mock=True)  # type: ignore[arg-type]
        limits = a._runtime_limits()
        check("Agent 的 budget=0 走自动预算", limits["budget_tokens"] == 96_000, str(limits))
        check("Agent 暴露模型能力", limits["model_profile"].context_window == 128_000)
        # 自动预算必须同样作用于单条工具结果；否则大窗口模型仍被 6000 字硬截断。
        out = _tool_result_limited("x" * 100_000, s)
        check("工具结果按自动预算放大（>6000 字符）", len(out) > 6_000, str(len(out)))
        check("工具结果仍受 60K 硬顶", len(out) <= 60_000, str(len(out)))

    print(f"\n结果: {checks - failed} 通过 / {failed} 失败")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
