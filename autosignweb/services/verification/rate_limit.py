"""验证码/短信限流提示（“操作频繁”“间隔时间太短”）统一检测与退避等待。"""
from __future__ import annotations

from typing import Any

# 常见限流提示文案：兼容“当前操作频繁 / 操作过于频繁 / 请求过于频繁”等
RATE_LIMIT_KEYWORDS = (
    "当前操作频繁",
    "操作频繁",
    "操作过于频繁",
    "请求过于频繁",
    "频繁操作",
)

DEFAULT_WAIT_SECONDS = 180          # 首次等待 3 分钟
DEFAULT_WAIT_MULTIPLIER = 2.0       # 再次出现相同提示时等待时间倍率：3min → 6min → 12min ...


def is_rate_limit_message(text: str) -> bool:
    """返回结果/提示文本是否包含“操作频繁”类限流文案。"""
    if not text:
        return False
    return any(word in text for word in RATE_LIMIT_KEYWORDS)


def rate_limit_wait_seconds(config: Any, streak: int) -> float:
    """按连续限流次数计算等待秒数。

    streak=0 → slider_rate_limit_wait_seconds（默认 180 秒）
    streak=1 → base * multiplier（默认 360 秒）
    streak=2 → base * multiplier^2（默认 720 秒）
    """
    base = getattr(config, "slider_rate_limit_wait_seconds", DEFAULT_WAIT_SECONDS)
    multiplier = getattr(config, "slider_rate_limit_wait_multiplier", DEFAULT_WAIT_MULTIPLIER)
    return backoff_seconds(base, multiplier, streak)


def backoff_seconds(base: Any, multiplier: Any, streak: int, *,
                    default_wait: float = DEFAULT_WAIT_SECONDS,
                    default_multiplier: float = DEFAULT_WAIT_MULTIPLIER) -> float:
    """通用退避等待计算：base * multiplier^streak（连续限流次数从 0 开始）。"""
    try:
        base = float(base)
    except (TypeError, ValueError):
        base = float(default_wait)
    try:
        multiplier = float(multiplier)
    except (TypeError, ValueError):
        multiplier = float(default_multiplier)
    if base <= 0:
        base = float(default_wait)
    if multiplier < 1:
        multiplier = 1.0
    return base * (multiplier ** max(0, int(streak)))
