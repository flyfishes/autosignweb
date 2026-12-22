"""签到执行器 + 结果判定。"""
from __future__ import annotations

import time

from playwright.sync_api import Page

from ..core.config import PROJECT_ROOT, get_settings
from ..core.logger import get_logger
from ..core.models import (
    CaptchaConfig,
    CheckinConfig,
    LocatorConfig,
    LocatorStrategy,
    SuccessCriteria,
)
from ..locator.ai_locator import AILocator
from ..locator.selector import SelectorLocator
from .verification import (
    detect_challenge,
    is_challenge_strategy,
    is_waf_text_page,
    solve_challenges,
    solve_text_captcha_if_present,
    solve_waf_text,
)

log = get_logger()


class CheckinExecutor:
    def __init__(
        self,
        page: Page,
        config: CheckinConfig,
        task_name: str,
        captcha: CaptchaConfig | None = None,
    ) -> None:
        self.page = page
        self.config = config
        self.task_name = task_name
        # 签到触发的人机验证配置（未显式配置时由调用方传入 login.captcha 复用）
        self.captcha = captcha if captcha is not None else config.captcha

    def _build_locator(self, lc: LocatorConfig):
        if lc.strategy == LocatorStrategy.AI:
            return AILocator(
                self.page,
                lc.ai_prompt,
                PROJECT_ROOT / "data" / "screenshots" / self.task_name,
            )
        return SelectorLocator(self.page, lc.type.value, lc.value, lc.index)

    def perform(self) -> tuple[str, str]:
        """返回 (状态, 说明)：success / already_signed / failed。"""
        # 若被站点 WAF 图文验证拦截，先自动过验证再判定
        if is_waf_text_page(self.page):
            if not solve_waf_text(self.page):
                return "failed", "签到页被站点 WAF 图文验证拦截且自动识别未通过"
        # 先判断是否已签到
        if self._match(self.config.already_signed):
            log.info("[%s] 今日已签到", self.task_name)
            return "already_signed", "今日已签到，无需重复操作"

        # 签到页若出现字符串验证码（如 HDArea 签到验证码），先识别填入
        if not self._solve_text_if_needed():
            return "failed", "签到页字符串验证码未通过"

        locator = self._build_locator(self.config.locator)
        if not locator:
            return "failed", "无法构建定位器"

        el = locator.locate()
        if not el:
            return "failed", "未找到签到元素"

        try:
            action = self.config.action
            if action == "click":
                el.click(timeout=5000)
            elif action == "fill":
                el.fill(self.config.fill_value, timeout=5000)
            elif action == "hover":
                el.hover(timeout=5000)
            log.info("[%s] 已执行签到动作：%s", self.task_name, action)
        except Exception as exc:  # noqa: BLE001
            log.error("[%s] 签到动作失败：%s", self.task_name, exc)
            return "failed", f"签到动作失败：{exc}"

        self.page.wait_for_timeout(1200)

        # 点击签到后可能被站点 WAF 图文验证拦截（如 52pojie 高频访问）
        if is_waf_text_page(self.page):
            log.info("[%s] 签到动作后出现 WAF 图文验证，尝试自动识别", self.task_name)
            if not solve_waf_text(self.page):
                return "failed", "签到触发站点 WAF 图文验证且自动识别未通过"
            self.page.wait_for_timeout(1200)

        # 签到动作可能触发人机验证（如 smzdm 点"签到领奖"后弹极验点选）：
        # 复用验证码编排框架自动识别处理（manual_grid=棋盘格截图中转人工坐标）
        if not self._handle_challenge():
            return "failed", "签到人机验证未通过"

        # 判定结果（轮询，等待页面渲染/接口返回）
        status, message = self._wait_result()
        if status:
            return status, message

        # 无明确成功条件时，只要点击未抛异常即视为成功
        s = self.config.success
        if not s.selector and not s.text_contains and not s.url_contains and not s.state:
            return "success", "签到动作已执行（未配置成功判定条件）"

        return "failed", "未能确认签到结果"

    def _solve_text_if_needed(self) -> bool:
        """字符串验证码（非点选/滑块类）在签到前后各处理一次；没有验证码时直接通过。"""
        cfg = self.captcha
        if cfg is None:
            return True
        # 原逻辑：挑战策略一律跳过字符串验证码；但 hdarea/pthome 这类站点
        # 在登录配置里同时启用了 challenge_types（CF）与字符串验证码（ai 策略），
        # 签到页复用 login.captcha 时仍应识别字符串验证码。
        if is_challenge_strategy(cfg.strategy, cfg) and not (
            cfg.input_selector or cfg.strategy == "ai"
        ):
            return True
        return solve_text_captcha_if_present(
            self.page, cfg, force_manual=(cfg.strategy == "relay")
        )

    def _handle_challenge(self) -> bool:
        """如果签到动作触发了人机验证，按验证码配置（ai/manual/auto）处理；返回 False 表示验证未通过。"""
        cfg = self.captcha
        if cfg is None:
            return True
        if not is_challenge_strategy(cfg.strategy, cfg):
            return self._solve_text_if_needed()
        # 挑战策略但额外配置了字符串验证码（如 hdarea/pthome 的 ai 文本验证码）：
        # 签到动作后若出现字符串验证码，先识别填写，再继续检测人机挑战。
        if cfg.input_selector or cfg.strategy == "ai":
            self._solve_text_if_needed()
        # 验证码可能异步弹出：在初始窗口内轮询检测
        deadline = time.time() + 4.0
        handler = detect_challenge(self.page, cfg)
        while handler is None and time.time() < deadline:
            self.page.wait_for_timeout(400)
            handler = detect_challenge(self.page, cfg)
        if handler is None:
            return True
        log.info(
            "[%s] 签到触发人机验证（%s），按验证方式=%s 处理",
            self.task_name, handler.label or handler.kind, cfg.strategy,
        )
        if not solve_challenges(
            self.page, cfg, frame_selector="", is_logged_in=None,
            initial_wait_ms=1500, only_if_detected=True,
        ):
            log.error(
                "[%s] 签到人机验证未通过（验证方式=%s，AI 最多 %d 次）",
                self.task_name, cfg.strategy, cfg.ai_max_attempts,
            )
            return False
        self.page.wait_for_timeout(1500)
        return True

    def _wait_result(self, timeout_ms: int = 8000) -> tuple[str | None, str]:
        """轮询成功/已签到判定，最多等待 timeout_ms。"""
        deadline = time.time() + timeout_ms / 1000.0
        while True:
            if is_waf_text_page(self.page):
                solve_waf_text(self.page)
                self.page.wait_for_timeout(1200)
            if self._match(self.config.success):
                return "success", "签到成功"
            if self._match(self.config.already_signed):
                return "already_signed", "签到后检测到已签到"
            if time.time() >= deadline:
                break
            self.page.wait_for_timeout(400)
        return None, ""

    def _match(self, c: SuccessCriteria) -> bool:
        try:
            # WAF 图文验证页不参与业务结果判定，避免误判为已签到
            if is_waf_text_page(self.page):
                return False
            if c.url_contains and c.url_contains in self.page.url:
                return True
            if c.selector:
                loc = self.page.locator(c.selector)
                if c.state:
                    if c.state in ("visible", "attached") and loc.count() > 0:
                        if c.state == "visible":
                            return loc.first.is_visible()
                        return True
                    if c.state in ("hidden", "detached") and loc.count() == 0:
                        return True
                elif loc.count() > 0:
                    return True
            if c.text_contains:
                loc = self.page.get_by_text(c.text_contains)
                for i in range(min(loc.count(), 8)):
                    try:
                        if loc.nth(i).is_visible(timeout=300):
                            return True
                    except Exception:  # noqa: BLE001
                        continue
        except Exception as exc:  # noqa: BLE001
            log.debug("结果判定异常：%s", exc)
        return False
