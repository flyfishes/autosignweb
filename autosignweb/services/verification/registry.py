"""验证码处理器注册表：新增验证类型在此登记即可被自动检测/编排。"""
from __future__ import annotations

from typing import Callable

from playwright.sync_api import Page

from ...core.models import CaptchaConfig
from .base import BaseChallengeHandler
from .cloudflare_click import CloudflareClickHandler
from .em_slider import EMSliderHandler
from .geetest_click import GeetestClickHandler
from .hcaptcha import HCaptchaHandler, HCaptchaManualHandler
from .manual_grid_relay import ManualGridHandler
from .tc_slider import TcSliderPuzzleHandler

# 注册表（列表顺序 = 默认检测顺序）
HANDLERS: list[type[BaseChallengeHandler]] = [
    CloudflareClickHandler,   # 52pojie 登录页入口（Turnstile 点击 / 降级转交）
    HCaptchaHandler,          # 52pojie 动态验证组件 hCaptcha（AI 识别挑战）
    HCaptchaManualHandler,    # 52pojie 动态验证组件 hCaptcha（人工坐标中转，先于通用 manual_grid）
    GeetestClickHandler,
    TcSliderPuzzleHandler,
    EMSliderHandler,          # 东方财富滑块（渲染图差分定位缺口 + 拟人拖动 + AI 兜底）
    ManualGridHandler,
]


def available_kinds() -> list[str]:
    return [h.kind for h in HANDLERS]


def build_handlers(
    page: Page,
    config: CaptchaConfig,
    frame_selector: str = "",
    is_logged_in: Callable[[], bool] | None = None,
    *,
    categories: set[str] | None = None,
    kinds: list[str] | None = None,
) -> list[BaseChallengeHandler]:
    """按配置/类别实例化处理器。

    - 未指定 categories：沿用旧逻辑，按 config.challenge_types 顺序过滤（空=全部）。
    - 指定 categories（如 {"ai"} / {"manual"}）：只保留该类别处理器；
      此时 kinds 若给定则进一步按 kind 过滤（None=该类别全部），不再读取 challenge_types。
    """
    from ...core.logger import get_logger

    log = get_logger()
    classes = list(HANDLERS)
    if categories is not None:
        classes = [h for h in classes if getattr(h, "category", "ai") in categories]
        enabled = [k for k in (kinds or []) if k]
    else:
        enabled = [k for k in (config.challenge_types or []) if k]

    if enabled:
        all_kinds = {h.kind for h in HANDLERS}
        unknown = [n for n in enabled if n not in all_kinds]
        if unknown:
            log.warning("未知的验证类型（已忽略）：%s；可用：%s", unknown, available_kinds())
        wanted = set(enabled)
        classes = [h for h in classes if h.kind in wanted]
        order = {name: i for i, name in enumerate(enabled)}
        classes.sort(key=lambda h: order.get(h.kind, 999))
    return [cls(page, config, frame_selector, is_logged_in) for cls in classes]
