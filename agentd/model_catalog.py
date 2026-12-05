"""模型能力目录。

模型层不只负责「把请求发出去」，还要知道当前模型能吃多少上下文、是不是
思考模型。没有这层信息时，`context.budget_tokens=0`（设置面板写的「自动」）
实际等于「不限制」，长会话只能靠 80 条消息的粗裁剪兜底。

这里刻意不引入 tiktoken 或厂商 SDK：Termux 上多一个原生依赖就多一类安装失败。
目录只提供保守的上下文窗口估算，未知模型回退到 32K；精确计费/分词仍由端点
返回的 usage 为准。
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any, cast

# 显式预算上限与设置面板/配置校验保持一致（config.py 的 200_000）。
MAX_CONTEXT_BUDGET = 200_000
# 自动预算只使用窗口的 3/4：给系统提示、工具 schema 和输出留余量。
AUTO_BUDGET_RATIO = 0.75
# 输出预留 1/4：输入预算(75%) + 输出(25%) = 100% 窗口。端点仍有自己的
# 采样上限；这里只防止用户把 max_tokens 设得比窗口还大，发出必 400 的请求。
OUTPUT_BUDGET_RATIO = 0.25
MAX_OUTPUT_TOKENS = 65_536
# 未知模型/自定义端点的保守窗口。32K 对手机端足够，也不会把 128K 模型
# 误当成无限窗口而发出超限请求。
GENERIC_CONTEXT_WINDOW = 32_768

# 厂商默认窗口（按 provider id / base_url 识别）。数值是保守估算，
# 具体型号可能更大；模型名命中下面的规则时优先用规则值。
PROVIDER_WINDOWS = {
    "openai": 128_000,
    "anthropic": 200_000,
    "google": 1_000_000,
    "doubao": 128_000,
    "deepseek": 128_000,
    "qwen": 131_072,
    "kimi": 131_072,
    "glm": 131_072,
    "siliconflow": 32_768,
    "ollama": 32_768,
}

# base_url 子串 → provider。用于用户只填了自定义地址、没选 provider 的情况。
BASE_URL_HINTS = {
    "api.openai.com": "openai",
    "anthropic.com": "anthropic",
    "generativelanguage.googleapis.com": "google",
    "ark.cn-beijing.volces.com": "doubao",
    "api.deepseek.com": "deepseek",
    "dashscope.aliyuncs.com": "qwen",
    "api.moonshot.cn": "kimi",
    "open.bigmodel.cn": "glm",
    "siliconflow.cn": "siliconflow",
}

# 模型名规则：先匹配更具体的型号，再回退 provider 默认值。
_MODEL_RULES: list[tuple[re.Pattern[str], str, int]] = [
    (re.compile(r"gemini", re.I), "google", 1_000_000),
    (re.compile(r"claude", re.I), "anthropic", 200_000),
    (re.compile(r"gpt[-_](4o|4\.1|5)|gpt[-_]4", re.I), "openai", 128_000),
    (re.compile(r"o[134][-_]|o[134]$", re.I), "openai", 200_000),
    (re.compile(r"deepseek", re.I), "deepseek", 128_000),
    (re.compile(r"doubao|seed", re.I), "doubao", 128_000),
    (re.compile(r"qwen", re.I), "qwen", 131_072),
    (re.compile(r"kimi|moonshot", re.I), "kimi", 131_072),
    (re.compile(r"glm", re.I), "glm", 131_072),
    (re.compile(r"llama", re.I), "ollama", 32_768),
]

_REASONING_WORDS = {"reasoner", "thinking", "reasoning", "think"}


@dataclass(frozen=True, slots=True)
class ModelProfile:
    provider: str
    model: str
    context_window: int
    supports_tools: bool
    reasoning: bool
    source: str  # model / provider / generic

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _normalized_model(model: str) -> str:
    return str(model or "").strip().lower().replace("-", "_").replace(".", "_")


def is_reasoning_model(model: str) -> bool:
    """思考模型启发式识别（与 Agent 原实现逐字一致，移到模型层统一维护）。

    旧实现用 substring "r1"/"o1"/"o3" 会误报 claritan_r1_7b 这类普通模型；
    这里只做 token 交集与后缀/前缀精确匹配。
    """
    m = _normalized_model(model)
    if set(m.split("_")) & _REASONING_WORDS:
        return True
    if m.endswith(("_r1", "_thinking", "_reasoner")):
        return True
    return m.startswith(("deepseek_r1", "deepseek_think"))


def _provider_from_base_url(base_url: str) -> str | None:
    low = str(base_url or "").lower()
    for hint, provider in BASE_URL_HINTS.items():
        if hint in low:
            return provider
    return None


def _model_match(model: str) -> tuple[str, int] | None:
    for pattern, provider, window in _MODEL_RULES:
        if pattern.search(model):
            return provider, window
    return None


def resolve_model_profile(cfg: dict[str, Any] | None) -> ModelProfile:
    """从完整 settings 字典解析当前模型能力。

    `cfg` 传 `settings.get()` 的结果（含 llm / litellm / server）。
    LiteLLM 的 `provider/model` 前缀优先于 llm.provider，因为它才是实际路由。
    """
    cfg = cfg or {}
    raw_llm = cfg.get("llm")
    raw_litellm = cfg.get("litellm")
    llm = cast(dict[str, Any], raw_llm if isinstance(raw_llm, dict) else {})
    litellm = cast(dict[str, Any], raw_litellm if isinstance(raw_litellm, dict) else {})
    model = str(litellm.get("model") or llm.get("model") or "").strip()
    provider = str(llm.get("provider") or "").strip().lower()
    base_url = str(litellm.get("api_base") or llm.get("base_url") or "")

    # LiteLLM 的 model 常写成 provider/model；前缀就是真实 provider。
    prefix = model.split("/", 1)[0].lower() if "/" in model else ""
    if prefix in PROVIDER_WINDOWS:
        provider = prefix

    match = _model_match(model)
    if match:
        matched_provider, window = match
        # 模型名比用户选的 provider 更可信（同一 provider 下窗口也可能不同）。
        return ModelProfile(
            provider=matched_provider,
            model=model,
            context_window=window,
            supports_tools=True,
            reasoning=is_reasoning_model(model),
            source="model",
        )

    # custom 不是真实厂商：优先从 base_url 推断，推断不出才回退 generic。
    if provider in ("", "custom"):
        provider = _provider_from_base_url(base_url) or "custom"
    elif provider not in PROVIDER_WINDOWS:
        provider = _provider_from_base_url(base_url) or provider or "custom"
    window = PROVIDER_WINDOWS.get(provider, GENERIC_CONTEXT_WINDOW)
    return ModelProfile(
        provider=provider,
        model=model,
        context_window=window,
        supports_tools=True,
        reasoning=is_reasoning_model(model),
        source="provider" if provider in PROVIDER_WINDOWS else "generic",
    )


def effective_context_budget(requested: int | None, profile: ModelProfile) -> int:
    """把 `context.budget_tokens` 换算成真正使用的预算。

    显式正数也不能超过模型窗口的 75%：给输出留出 25%，否则 32K 模型
    配 200K 预算会把请求直接顶成 400。0/None = 自动，按窗口 75% 计算。
    """
    try:
        req = int(requested or 0)
    except (TypeError, ValueError):
        req = 0
    auto = int(profile.context_window * AUTO_BUDGET_RATIO)
    auto = max(4096, min(auto, MAX_CONTEXT_BUDGET))
    if req > 0:
        return min(req, auto)
    return auto


def effective_output_tokens(requested: int | None, profile: ModelProfile) -> int:
    """输出上限：用户配置 × 窗口 25% × 全局 64K 硬顶。

    只限制「一次响应最多生成多少」，不改变输入预算。请求体本身仍由
    ``fit_context`` 按输入预算裁剪，两者合计不会超过模型窗口。
    """
    try:
        req = int(requested or 0)
    except (TypeError, ValueError):
        req = 4096
    if req <= 0:
        req = 4096
    reserve = int(profile.context_window * OUTPUT_BUDGET_RATIO)
    return max(256, min(req, max(256, reserve), MAX_OUTPUT_TOKENS))
