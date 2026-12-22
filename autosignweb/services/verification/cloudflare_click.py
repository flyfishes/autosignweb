"""Cloudflare Turnstile 点击验证处理器（cloudflare_click）。

适用：两类 Cloudflare Turnstile 挑战——
  1) 通用 Turnstile 组件 / 整页 Managed Challenge（hdarea、pthome 等站点）；
  2) 吾爱破解登录页的「点击验证 → Verify you are human」定制组件（下方 DOM 说明）。

DOM（实测 2026-12-20）：
    .recaptcha-container                    300x60 组件容器
      .grbg > span「点击验证」              站点自定义遮罩/提示
      .grct > button.gkdbtn                 首次点击的按钮（点击后 display:none）
        .cf-turnstile > div > div          Turnstile 渲染容器（shadow DOM / OOPIF）
        input[name=cf-turnstile-response]  验证通过后的 token
    span[id^=checkseccodeverify] > img[src*=check_right.gif]   成功图标（初始 display:none）

流程：拟人点击 button.gkdbtn（或 widget 内坐标）→ 轮询成功图标 / token ；
      若出现其它类型验证（编排器 detect_other）→ 交由编排器继续处理；
      超时重试，耗尽返回 False（auto 策略据此转人工坐标中转）。

通用站点未配置 click_selector / success_selector 时：
  - 检测 `iframe[src*=challenges.cloudflare.com]` / `.cf-turnstile` / 整页挑战标题；
  - 点击 iframe 内 checkbox（或左侧「Verify you are human」区域）；
  - 通过条件为隐藏 token 写入或 Turnstile 组件/挑战页消失。
"""
from __future__ import annotations

from ...core.logger import get_logger
from ..cloudflare_turnstile import (
    click_turnstile,
    interstitial_title,
    managed_challenge_present,
    turnstile_token_present,
    turnstile_visible,
)
from ..human_mouse import human_click
from .base import BaseChallengeHandler

log = get_logger()

DEFAULT_CONTAINER_SELECTOR = (
    '.recaptcha-container, .cf-turnstile, #cf-turnstile, '
    'iframe[src*="challenges.cloudflare.com"]'
)


class CloudflareClickHandler(BaseChallengeHandler):
    kind = "cloudflare_click"
    label = "Cloudflare 点击验证（Turnstile）"
    category = "basic"             # 不依赖 AI 的基础点击验证：AI 阶段与人工阶段都参与

    def _container_selector(self) -> str:
        return (
            (self.config.cloudflare.container_selector or "").strip()
            or DEFAULT_CONTAINER_SELECTOR
        )

    def _click_selector(self) -> str:
        return (self.config.cloudflare.click_selector or "").strip()

    def _success_selector(self) -> str:
        return (self.config.cloudflare.success_selector or "").strip()

    # ---------- 通用 Turnstile 状态 ----------
    def _turnstile_present(self) -> bool:
        return turnstile_visible(self.page, self._container_selector())

    def _interstitial(self) -> bool:
        return bool(interstitial_title(self.page)) or managed_challenge_present(self.page)

    def _token_present(self) -> bool:
        return turnstile_token_present(self.page)

    def _challenge_present(self) -> bool:
        if self._interstitial():
            return True
        if self._turnstile_present():
            return True
        try:
            return self.visible(self._locator(self._container_selector()), timeout_ms=400)
        except Exception:  # noqa: BLE001
            return False

    # ---------- 成功判定 ----------
    def _passed(self) -> bool:
        sel = self._success_selector()
        if sel:
            # 站点成功标志（check_right.gif）最可靠；Turnstile 的隐藏 token 会在验证中
            # 短暂出现又被清空，不能单独作为通过依据，否则会反复误判已通过。
            return self.visible(self._locator(sel))
        # 通用站点（未配置站点专属成功标志）：token 已写入或挑战组件/整页已消失
        if self._token_present():
            return True
        return not self._challenge_present()

    # ---------- 检测 ----------
    def _hcaptcha_present(self) -> bool:
        """站点动态切换：Turnstile 报错(600010) 后 error-callback 会让后端改发 hCaptcha。

        出现 hCaptcha 组件/iframe 时本处理器让位（detect=False），由编排器交给 HCaptchaHandler。
        """
        for f in self.page.frames:
            if "hcaptcha.com" in (f.url or ""):
                return True
        try:
            if self.visible(self._locator(".h-captcha"), timeout_ms=200):
                return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def detect(self) -> bool:
        if self._hcaptcha_present():
            return False
        if not self._challenge_present():
            return False
        if self._passed():
            return False
        return True

    # ---------- 求解 ----------
    def solve(self) -> bool:
        cfg = self.config.cloudflare
        attempts = max(1, int(cfg.max_attempts or 3))
        timeout = max(1, int(cfg.timeout or 20))

        for attempt in range(1, attempts + 1):
            if self._passed():
                return True
            if self._hcaptcha_present():
                log.info("检测到 hCaptcha（Turnstile 降级），交由编排器继续处理")
                return True
            log.info("Cloudflare 点击验证第 %d/%d 次", attempt, attempts)
            if not self._click_widget():
                log.warning("未找到可点击的 Cloudflare 验证按钮（%s）", self._click_selector())

            if self._wait_passed(timeout):
                if self._passed():
                    log.info("Cloudflare 点击验证通过（成功图标/token 已出现）")
                elif self._hcaptcha_present():
                    log.info("Cloudflare 已降级为 hCaptcha，交由编排器继续处理")
                else:
                    log.info("Cloudflare 点击后已转其它验证处理（编排器继续）")
                return True

            # 点击后可能触发其它类型验证码（hCaptcha / 极验点选 / 滑块 / 图片挑战）
            if self.other_handler_detected():
                log.info("Cloudflare 点击后出现其它类型验证，交由编排器继续处理")
                return True
            log.warning("Cloudflare 点击验证第 %d/%d 次未通过", attempt, attempts)

        return self._passed() or self._hcaptcha_present() or self.other_handler_detected()

    def _click_widget(self) -> bool:
        """拟人点击验证按钮；按钮隐藏后改为点组件左侧 checkbox 区域。"""
        click_sel = self._click_selector()
        if click_sel:
            try:
                btn = self._locator(click_sel).first
                box = btn.bounding_box() if btn.count() else None
                if box and box["width"] > 0 and box["height"] > 0:
                    human_click(
                        self.page,
                        box["x"] + box["width"] / 2,
                        box["y"] + box["height"] / 2,
                        humanize=self.config.click_humanize,
                    )
                    return True
            except Exception as exc:  # noqa: BLE001
                log.debug("点击按钮失败：%s", exc)

        # 通用 Turnstile：直接点 iframe 内 checkbox / 左侧「Verify you are human」区域
        if self._click_turnstile_checkbox():
            return True

        # 按钮隐藏（已展开 Turnstile 组件）→ 点容器左侧复选框中心
        try:
            cont = self._locator(self._container_selector()).first
            if cont.count() == 0:
                return False
            box = cont.bounding_box(timeout=1500)
            if box and box["width"] > 0 and box["height"] > 0:
                human_click(
                    self.page,
                    box["x"] + min(27, max(12, box["width"] * 0.15)),
                    box["y"] + box["height"] / 2,
                    humanize=self.config.click_humanize,
                )
                log.info("已点击 Turnstile 组件左侧复选框区域")
                return True
        except Exception as exc:  # noqa: BLE001
            log.debug("点击组件复选框失败：%s", exc)
        return False

    def _click_turnstile_checkbox(self) -> bool:
        """点击 Turnstile iframe 内 checkbox / 左侧「Verify you are human」复选框区域。"""
        return click_turnstile(
            self.page,
            self._container_selector(),
            humanize=self.config.click_humanize,
        )

    def _wait_passed(self, seconds: int) -> bool:
        """轮询等待：成功图标/token、hCaptcha 降级出现、或串联的其它验证。

        Turnstile 渲染复选框时（非交互模式）先等约 4 秒看站点是否因 600010 自动降级 hCaptcha；
        若仍停留在 Turnstile，再点击复选框尝试放行。
        """
        loops = max(1, seconds * 2)
        turnstile_clicked = False
        for i in range(loops):
            if self._passed():
                return True
            if self._hcaptcha_present():
                return True   # 降级为 hCaptcha → 交给编排器
            if self.other_handler_detected():
                return True   # 让编排器接着处理串联弹出的验证
            if not turnstile_clicked and i >= 8:
                if self._click_turnstile_checkbox():
                    turnstile_clicked = True
                    log.info("已点击 Turnstile 复选框（Verify you are human）")
            self.page.wait_for_timeout(500)
        return self._passed() or self._hcaptcha_present()
