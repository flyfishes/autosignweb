"""验证码登录：多类型自动识别 / AI 文本验证码 / 转人工中转 / 固定等待。

多类型验证（极验点选、腾讯滑块拼图…）由 services.verification 框架处理：
  - 每个验证类型是一个 ChallengeHandler（detect + solve），注册在 registry.HANDLERS
  - ChallengeOrchestrator 自动检测当前页面的验证类型并依次处理（支持串联）
  - 新增验证方式只需新增 handler 并注册，无需改本文件
"""
from __future__ import annotations

import time

from playwright.sync_api import Page

from ..core.config import PROJECT_ROOT, get_settings
from ..core.logger import get_logger
from ..core.models import LoginConfig
from ..services.ai_client import AIClient
from ..services.notify import notify_manual_verification
from ..services.relay import get_hub
from ..services.verification import (
    ChallengeOrchestrator,
    detect_challenge,
    is_challenge_strategy,
    solve_challenges,
    solve_text_captcha_if_present,
)
from .base import BaseLogin

log = get_logger()


class CaptchaLogin(BaseLogin):
    def do_login(self) -> bool:
        cfg = self.config.captcha
        strategy = cfg.strategy
        log.info("执行验证码登录，策略=%s", strategy)

        # 仅当通过 login.type=password/auto 进入时才会执行 password_pre_actions（旧 captcha 配置为空）
        self._run_method_pre_actions(self.config.password_pre_actions)

        challenge_strategy = is_challenge_strategy(strategy, cfg)
        # before_submit=True 的挑战（如登录页 CF Turnstile）应先过验证再填表：
        # 整页挑战页上表单尚不存在，提前填表只会触发 locator 超时；验证通过后由
        # _run_strategy_flow 统一重新填表。
        defer_fill = challenge_strategy and cfg.before_submit and strategy != "ai_click"
        if not defer_fill:
            # 先填账号密码
            self._fill_fields()

        if strategy == "ai_click":
            # 旧版 ai_click 流程（失败按 ai_click_fallback 兜底 relay）
            return self._run_ai_click_flow()
        if challenge_strategy:
            # ai（挑战识别）/ manual（人工坐标）/ auto（有 key 先 AI，无 key 或 3 次失败转人工）/ manual_grid
            return self._run_strategy_flow()

        if strategy == "ai":
            self._solve_text_captcha()
        elif strategy == "relay":
            self._solve_text_captcha(force_manual=True)
        elif strategy == "wait":
            self.page.wait_for_timeout(cfg.wait_seconds * 1000)
        else:
            log.warning("未知验证码策略：%s", strategy)

        self._submit()
        self._wait_after()

        # 若登录后仍可能需要二次验证，循环处理一次
        if not self.is_logged_in():
            log.info("首次提交后未登录，尝试处理二次验证码")
            if strategy == "ai":
                self._solve_text_captcha()
            elif strategy == "relay":
                self._solve_text_captcha(force_manual=True)
            self._submit()
            self._wait_after()

        ok = self.is_logged_in()
        log.info("验证码登录结果：%s", "成功" if ok else "未确认")
        return ok

    def _run_ai_click_flow(self) -> bool:
        """多验证码流程：提交触发验证 → 自动识别处理（极验点选→滑块→…）→ 判定登录 → 兜底。"""
        # 先提交账密，触发验证码弹出
        self._submit()
        self.page.wait_for_timeout(2500)

        if self.is_logged_in():
            return True

        # 自动处理当前出现的验证（编排器会串联处理多种：极验点选通过后再弹滑块也会继续）
        challenge_ok = self._solve_by_ai_click()

        # 等待验证通过后的跳转/登录完成；期间若又弹出新的验证继续处理
        for i in range(16):
            if self.is_logged_in():
                log.info("验证码通过后已登录")
                return True
            if challenge_ok and i and i % 4 == 0:
                orch = self._build_orchestrator()
                if orch.detect_any() is not None:
                    log.info("检测到新的验证码，继续处理")
                    orch.run(initial_wait_ms=1500)
            self.page.wait_for_timeout(500)

        # 验证通过但未自动登录时，再提交一次
        self._submit()
        self._wait_after()
        if self.is_logged_in():
            return True

        log.warning("AI 验证码未登录成功，转兜底")
        self._fallback_after_ai_click()
        ok = self.is_logged_in()
        log.info("验证码登录结果：%s", "成功" if ok else "未确认")
        return ok

    def _run_strategy_flow(self) -> bool:
        """按 captcha.strategy（ai / manual / auto）处理人机验证并完成登录。

        - before_submit=True：验证码在登录表单上（如 52pojie 的 Cloudflare 点击验证），
          先按策略处理验证（含 AI 失败转人工），再提交账密；
        - before_submit=False：验证码在提交后才弹出（如 smzdm 极验点选），保持原有顺序。
        """
        cfg = self.config.captcha
        fs = self.config.frame_selector
        log.info(
            "登录人机验证方式=%s（ai_max_attempts=%d，提交前验证=%s）",
            cfg.strategy, cfg.ai_max_attempts, cfg.before_submit,
        )

        def _solve(*, initial_wait_ms: int = 6000, only_if_detected: bool = False) -> bool:
            return solve_challenges(
                self.page, cfg,
                frame_selector=fs,
                is_logged_in=self.is_logged_in,
                initial_wait_ms=initial_wait_ms,
                only_if_detected=only_if_detected,
            )

        # 1) 提交前验证（登录页上就有验证码的站点）
        # 验证码组件常由 JS 异步渲染：给编排器一个初始检测窗口，避免"还没出现就提交"
        if cfg.before_submit:
            if not _solve(initial_wait_ms=6000):
                log.warning("提交前人机验证未通过（验证方式=%s），终止登录", cfg.strategy)
                return False
            # 挑战通过后页面可能刚渲染出登录表单（或已刷新），重新填写账号密码
            self._fill_fields()

        # 字符串验证码与挑战可同时存在（如 pthome：Turnstile + imagestring）：
        # challenge 流程不会走 do_login 的文本验证码分支，这里补上识别填写。
        if self._text_captcha_applicable():
            if not self._solve_text_captcha():
                log.warning("字符串验证码未通过，继续尝试提交登录")

        # 2) 提交账密
        self._submit()
        self.page.wait_for_timeout(2500)
        if self.is_logged_in():
            log.info("提交后已登录，无需处理提交后验证")
            return True

        # 3) 提交后弹出的人机验证（支持串联多种）
        if cfg.before_submit:
            # 提交前已验证过：短窗口轮询是否又弹出新验证，避免每次白等 6 秒
            ok = True
            deadline = time.time() + 4.0
            while time.time() < deadline:
                if detect_challenge(self.page, cfg, fs) is not None:
                    ok = _solve(initial_wait_ms=1200, only_if_detected=True)
                    break
                self.page.wait_for_timeout(400)
        else:
            ok = _solve(initial_wait_ms=6000)
        if not ok:
            log.warning("提交后人机验证未通过（验证方式=%s）", cfg.strategy)

        # 4) 等待登录跳转；若又串联弹出新的验证则继续按策略处理
        loops = 16 if ok else 4
        for i in range(loops):
            if self.is_logged_in():
                log.info("验证码通过后已登录")
                return True
            if ok and i and i % 5 == 0:
                if detect_challenge(self.page, cfg, fs) is not None:
                    log.info("检测到新的验证码，继续按验证方式=%s 处理", cfg.strategy)
                    if not _solve(initial_wait_ms=1200, only_if_detected=True):
                        break
            self.page.wait_for_timeout(500)

        if ok:
            # 挑战通过后若页面已刷新（如整页 CF 挑战放行回登录页），表单可能为空，
            # 重新填表并处理字符串验证码后再提交一次。
            self._fill_fields()
            if self._text_captcha_applicable():
                self._solve_text_captcha()
            self._submit()
            self._wait_after()
            if self.is_logged_in():
                return True

        ok = self.is_logged_in()
        log.info("验证码登录结果：%s", "成功" if ok else "未确认")
        return ok

    # ---------- 多类型验证框架接入 ----------
    def _build_orchestrator(self) -> ChallengeOrchestrator:
        return ChallengeOrchestrator(
            self.page,
            self.config.captcha,
            frame_selector=self.config.frame_selector,
            is_logged_in=self.is_logged_in,
        )

    def _solve_by_ai_click(self) -> bool:
        """兼容旧接口：委托编排器自动识别并处理页面上的验证（极验点选 / 滑块拼图 / …）。"""
        return self._build_orchestrator().run()

    # ---------- 文本验证码（字符串图片） ----------
    def _text_captcha_applicable(self) -> bool:
        """challenge 流程中是否还需要处理字符串验证码（如 pthome 的 imagestring）。"""
        cfg = self.config.captcha
        return bool(cfg.input_selector) or cfg.strategy == "ai"

    def _solve_text_captcha(self, *, force_manual: bool = False) -> bool:
        """登录页/提交后出现的字符串验证码：没有则直接通过，有则 AI 识别+人工兜底。"""
        return solve_text_captcha_if_present(
            self.page,
            self.config.captcha,
            self.config.frame_selector,
            force_manual=force_manual,
        )

    # ---------- AI 文本验证码（旧接口，保留兼容） ----------
    def _solve_by_ai(self) -> None:
        cfg = self.config.captcha
        if not cfg.image_selector or not cfg.input_selector:
            log.warning("AI 验证码缺少 image_selector / input_selector")
            return
        try:
            img = self._locator(cfg.image_selector).first
            shot = PROJECT_ROOT / "data" / "captcha.png"
            shot.parent.mkdir(parents=True, exist_ok=True)
            img.screenshot(path=str(shot))
            code = AIClient().recognize_captcha(shot, cfg.prompt)
            if not code:
                # 识别失败则刷新验证码重试一次
                if cfg.refresh_selector:
                    self._locator(cfg.refresh_selector).first.click()
                    self.page.wait_for_timeout(1000)
                    img.screenshot(path=str(shot))
                    code = AIClient().recognize_captcha(shot, cfg.prompt)
            if code:
                self._locator(cfg.input_selector).first.fill(code)
                log.info("已填入 AI 识别的验证码")
        except Exception as exc:  # noqa: BLE001
            log.error("AI 验证码处理失败：%s", exc)

    def _fallback_after_ai_click(self) -> None:
        """AI 验证失败后的兜底：按配置转人工或跳过。"""
        cfg = self.config.captcha
        if cfg.ai_click_fallback == "relay":
            log.info("AI 验证失败，转人工中转")
            self._solve_by_relay()
        else:
            log.warning("AI 验证失败，且未配置人工兜底，跳过验证码处理")

    # ---------- 转人工中转 ----------
    def _solve_by_relay(self) -> None:
        cfg = self.config.captcha
        shot = PROJECT_ROOT / "data" / "captcha_relay.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        try:
            if cfg.image_selector:
                self._locator(cfg.image_selector).first.screenshot(path=str(shot))
            else:
                self.page.screenshot(path=str(shot))
        except Exception as exc:  # noqa: BLE001
            log.error("验证码截图失败：%s", exc)
            return

        public_base = get_settings().server.get("host", "127.0.0.1")
        page_url = f"http://{public_base}:{get_settings().server.get('port', 8000)}/relay"
        hub = get_hub()
        item = hub.create_task(
            title="验证码识别",
            instruction=cfg.prompt,
            image_url="/relay/image/captcha_relay.png",
            page_url=page_url,
        )
        from ..services.relay import build_relay_link

        link = build_relay_link(item.id)
        notify_manual_verification(
            title="验证码识别",
            instruction=cfg.prompt,
            relay_url=link,
            task_id=item.id,
            content="请打开中转站识别验证码并提交结果",
        )
        timeout = get_settings().timeouts.get("manual_relay", 300)
        answer = hub.wait_for_answer(item.id, timeout)
        if answer and cfg.input_selector:
            self._locator(cfg.input_selector).first.fill(answer)
            log.info("已填入人工反馈的验证码")
        else:
            log.warning("未收到人工验证码反馈")
