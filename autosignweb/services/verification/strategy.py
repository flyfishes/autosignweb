"""验证码验证方式调度：ai / manual / auto（兼容旧策略）。

strategy 取值：
  - ai      AI 验证：需配置 AI_API_KEY；最多尝试 ai_max_attempts 次（默认 3），失败返回 False。
            未配置 AI_API_KEY 时仍会执行不依赖 AI 的基础点击类处理器（如 Cloudflare Turnstile）
  - manual  仅人工验证：棋盘格截图 → 人工回填坐标 → 程序点击/拖动（manual_grid）
  - auto    自动：检测 AI_API_KEY
              有 key  → 先走 AI（最多 ai_max_attempts 次，默认 3）
              无 key  → 直接转人工
              AI 连续 3 次失败 → 自动转人工
  兼容旧值：ai_click（旧点选 AI 流程）、manual_grid（等价 manual）、relay/wait（文本验证码，不在此处理）
"""
from __future__ import annotations

from typing import Callable

from playwright.sync_api import Page

from ...core.logger import get_logger
from ...core.models import CaptchaConfig
from ..ai_client import ai_available
from .base import BaseChallengeHandler
from .orchestrator import ChallengeOrchestrator
from .registry import HANDLERS, build_handlers

log = get_logger()

BASIC_CATEGORY = "basic"       # 不依赖 AI 的基础点击验证（Cloudflare Turnstile）
# AI 阶段：AI 处理器 + 基础点击验证；人工阶段：人工坐标处理器 + 基础点击验证
# （Turnstile 必须在人工坐标兜底前先处理，否则 AI 不可用时 CF 挑战无人认领）
AI_CATEGORY = {"ai", BASIC_CATEGORY}
MANUAL_CATEGORY = {"manual", BASIC_CATEGORY}


def is_challenge_strategy(strategy: str, config: CaptchaConfig | None = None) -> bool:
    """该 strategy 是否走多类型人机验证（ChallengeOrchestrator）流程。"""
    strategy = (strategy or "").strip()
    if strategy in ("manual", "auto", "manual_grid", "ai_click"):
        return True
    if strategy == "ai":
        # 旧版文本验证码：strategy=ai + input_selector + 无挑战类型 → CaptchaLogin 文本识别流程
        if config is not None and config.input_selector and not config.challenge_types:
            return False
        return True
    return False


def _ai_kinds(config: CaptchaConfig) -> list[str] | None:
    """AI 阶段可用的处理器 kind 列表；None 表示使用全部 AI 类处理器。"""
    configured = [k for k in (config.challenge_types or []) if k]
    if not configured:
        return None
    ai_kinds = {h.kind for h in HANDLERS if getattr(h, "category", "ai") in AI_CATEGORY}
    selected = [k for k in configured if k in ai_kinds]
    if not selected:
        log.warning(
            "challenge_types=%s 中没有 AI 类处理器，AI 阶段将使用全部 AI 处理器：%s",
            configured, sorted(ai_kinds),
        )
        return None
    return selected


def _basic_kinds(config: CaptchaConfig) -> list[str]:
    """未配置 AI key 时仍可执行的基础点击类处理器（如 Cloudflare Turnstile）。"""
    available = [h.kind for h in HANDLERS if getattr(h, "category", "ai") == BASIC_CATEGORY]
    kinds = _ai_kinds(config)
    if kinds is None:
        return available
    return [k for k in kinds if k in available]


def detect_challenge(
    page: Page,
    config: CaptchaConfig,
    frame_selector: str = "",
) -> BaseChallengeHandler | None:
    """按 strategy 范围检测当前页面是否有验证码可见；返回首个命中的 handler。"""
    strategy = (config.strategy or "").strip()
    if not is_challenge_strategy(strategy, config):
        return None

    categories: set[str] | None
    kinds: list[str] | None = None
    if strategy == "ai":
        categories, kinds = AI_CATEGORY, _ai_kinds(config)
    elif strategy in ("manual", "manual_grid"):
        categories = MANUAL_CATEGORY
    elif strategy == "auto":
        categories = AI_CATEGORY | MANUAL_CATEGORY
    else:  # ai_click 旧流程：按 challenge_types 过滤（空=全部）
        categories = None

    handlers = build_handlers(page, config, frame_selector, None, categories=categories, kinds=kinds)
    for h in handlers:
        try:
            if h.detect():
                return h
        except Exception as exc:  # noqa: BLE001
            log.debug("检测验证类型 %s 异常：%s", h.kind, exc)
    return None


def _run_ai_phase(
    page: Page,
    config: CaptchaConfig,
    frame_selector: str,
    is_logged_in: Callable[[], bool] | None,
    initial_wait_ms: int,
) -> bool:
    """AI 阶段：最多 ai_max_attempts 次；全部失败返回 False。"""
    attempts = max(1, int(config.ai_max_attempts or 3))
    kinds = _ai_kinds(config)
    if not ai_available():
        # 没有 AI key 时仍应执行不依赖 AI 的基础点击验证（Cloudflare Turnstile 等），
        # 不能把整个 AI 阶段直接跳过，否则 CF 挑战永远无人处理。
        basic = _basic_kinds(config)
        if not basic:
            log.warning("AI 验证不可用：未配置 AI_API_KEY，且没有基础点击类验证处理器")
            return False
        log.info("未配置 AI_API_KEY：仅执行基础点击验证（%s）", basic)
        orch = ChallengeOrchestrator(
            page, config, frame_selector, is_logged_in,
            categories={BASIC_CATEGORY}, kinds=basic,
        )
        if not orch.handlers:
            return False
        ok = orch.run(
            initial_wait_ms=initial_wait_ms,
            max_steps=config.challenge_max_steps or 5,
        )
        if ok:
            log.info("基础点击验证通过")
        return ok
    for attempt in range(1, attempts + 1):
        orch = ChallengeOrchestrator(
            page, config, frame_selector, is_logged_in,
            categories=AI_CATEGORY, kinds=kinds,
        )
        if not orch.handlers:
            log.warning("没有可用的 AI 验证处理器（challenge_types=%s）", config.challenge_types)
            return False
        log.info("AI 验证第 %d/%d 次", attempt, attempts)
        ok = orch.run(
            initial_wait_ms=initial_wait_ms if attempt == 1 else 1500,
            max_steps=config.challenge_max_steps or 5,
        )
        if ok:
            log.info("AI 验证通过（第 %d/%d 次）", attempt, attempts)
            return True
        log.warning("AI 验证第 %d/%d 次未通过", attempt, attempts)
    return False


def _run_manual_phase(
    page: Page,
    config: CaptchaConfig,
    frame_selector: str,
    is_logged_in: Callable[[], bool] | None,
    initial_wait_ms: int,
) -> bool:
    """人工阶段：使用人工类处理器（人工坐标中转；基础点击类如 Turnstile 优先处理）。"""
    orch = ChallengeOrchestrator(
        page, config, frame_selector, is_logged_in,
        categories=MANUAL_CATEGORY,
    )
    if not orch.handlers:
        log.error("未找到人工验证处理器：请在 verification/registry.py 注册 category='manual' 的处理器")
        return False
    return orch.run(
        initial_wait_ms=initial_wait_ms,
        max_steps=config.challenge_max_steps or 5,
    )


def solve_challenges(
    page: Page,
    config: CaptchaConfig,
    frame_selector: str = "",
    is_logged_in: Callable[[], bool] | None = None,
    *,
    initial_wait_ms: int = 8000,
    only_if_detected: bool = False,
) -> bool:
    """按 captcha.strategy 处理当前验证码；返回 True=通过/无需处理，False=失败。

    only_if_detected=True：先快速检测当前是否有可见验证码，没有直接返回 True（不等待）。
    """
    strategy = (config.strategy or "").strip()
    if not is_challenge_strategy(strategy, config):
        return True

    if only_if_detected and detect_challenge(page, config, frame_selector) is None:
        log.debug("未检测到验证码，跳过处理（strategy=%s）", strategy)
        return True
    wait_ms = 1500 if only_if_detected else initial_wait_ms

    if strategy == "ai":
        log.info("验证方式=ai：仅 AI 识别（最多 %d 次）", max(1, int(config.ai_max_attempts or 3)))
        return _run_ai_phase(page, config, frame_selector, is_logged_in, wait_ms)

    if strategy == "manual":
        log.info("验证方式=manual：仅人工坐标中转")
        return _run_manual_phase(page, config, frame_selector, is_logged_in, wait_ms)

    if strategy == "manual_grid":
        log.info("验证方式=manual_grid（旧值）：人工坐标中转")
        return _run_manual_phase(page, config, frame_selector, is_logged_in, wait_ms)

    if strategy == "auto":
        attempts = max(1, int(config.ai_max_attempts or 3))
        if ai_available():
            log.info("验证方式=auto：检测到 AI_API_KEY，先走 AI（最多 %d 次，失败自动转人工）", attempts)
            if _run_ai_phase(page, config, frame_selector, is_logged_in, wait_ms):
                return True
            log.warning("验证方式=auto：AI 验证 %d 次均失败，自动转人工验证", attempts)
        else:
            log.info("验证方式=auto：未检测到 AI_API_KEY，直接转人工验证")
        return _run_manual_phase(page, config, frame_selector, is_logged_in, wait_ms)

    # 兼容旧 ai_click：按 challenge_types 编排（失败兜底由旧调用方处理）
    orch = ChallengeOrchestrator(page, config, frame_selector, is_logged_in)
    return orch.run(
        initial_wait_ms=wait_ms,
        max_steps=config.challenge_max_steps or 5,
    )
