"""多验证码编排器：自动检测页面当前出现的验证类型并依次处理（支持串联）。

典型场景（smzdm 2026-12 实测）：
    提交账密 → 极验点选 → 通过 → 又弹腾讯滑块拼图（概率） → 通过 → 登录成功

编排逻辑：
    循环 {
      按注册顺序检测当前有没有可见的验证（极验点选/滑块拼图/…）
        没有 → 若一次都还没处理过则等待初始窗口（异步弹出）；否则短暂等待后收尾
        有   → 调对应 handler.solve()；失败 → 返回 False；成功 → 继续检测下一个
    }
"""
from __future__ import annotations

import time
from typing import Callable

from playwright.sync_api import Page

from ...core.logger import get_logger
from ...core.models import CaptchaConfig
from .base import BaseChallengeHandler
from .registry import build_handlers

log = get_logger()


class ChallengeOrchestrator:
    def __init__(
        self,
        page: Page,
        config: CaptchaConfig,
        frame_selector: str = "",
        is_logged_in: Callable[[], bool] | None = None,
        *,
        categories: set[str] | None = None,
        kinds: list[str] | None = None,
    ) -> None:
        self.page = page
        self.config = config
        self.is_logged_in = is_logged_in
        self.categories = categories
        self.kinds = kinds
        self.handlers: list[BaseChallengeHandler] = build_handlers(
            page, config, frame_selector, is_logged_in,
            categories=categories, kinds=kinds,
        )
        for h in self.handlers:
            h.bind_orchestrator(self)

    def _logged_in(self) -> bool:
        if self.is_logged_in is None:
            return False
        try:
            return bool(self.is_logged_in())
        except Exception:  # noqa: BLE001
            return False

    def detect_other(self, exclude: BaseChallengeHandler) -> BaseChallengeHandler | None:
        """检测除 exclude 之外的其它验证（用于点击类验证触发二次验证时衔接）。"""
        for h in self.handlers:
            if h is exclude:
                continue
            try:
                if h.detect():
                    return h
            except Exception as exc:  # noqa: BLE001
                log.debug("检测验证类型 %s 异常：%s", h.kind, exc)
        return None

    def detect_any(self) -> BaseChallengeHandler | None:
        for h in self.handlers:
            try:
                if h.detect():
                    return h
            except Exception as exc:  # noqa: BLE001
                log.debug("检测验证类型 %s 异常：%s", h.kind, exc)
        return None

    def run(self, *, initial_wait_ms: int = 8000, max_steps: int | None = None,
            settle_ms: int = 800) -> bool:
        """返回 True：所有检测到的验证都已处理完（或无验证）；False：某个验证处理失败。"""
        max_steps = int(max_steps or self.config.challenge_max_steps or 5)
        deadline = time.time() + initial_wait_ms / 1000.0
        solved = 0

        while True:
            handler = self.detect_any()
            if handler is None:
                if self._logged_in():
                    return True
                if solved == 0 and time.time() < deadline:
                    # 验证可能还在异步加载：在初始等待窗口内轮询
                    self.page.wait_for_timeout(400)
                    continue
                if solved > 0:
                    # 处理完一个后稍等，看是否串联弹出下一个验证（极验→滑块）
                    self.page.wait_for_timeout(settle_ms)
                    handler = self.detect_any()
                    if handler is None:
                        return True
                else:
                    return True  # 初始窗口内没有任何验证

            solved += 1
            if solved > max_steps:
                log.warning("验证处理步骤超过上限 %d，终止", max_steps)
                return False

            log.info("检测到%s（%s），开始处理", handler.label or handler.kind, handler.kind)
            ok = False
            try:
                ok = handler.solve()
            except Exception as exc:  # noqa: BLE001
                log.error("验证码处理异常（%s）：%s", handler.kind, exc)
            if not ok:
                log.warning("验证码处理失败：%s", handler.kind)
                return False
            log.info("验证码已处理：%s", handler.kind)
