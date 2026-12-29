"""短信验证码登录：手机号 + 短信验证码（验证码经公网中转站人工回填）。

流程：
  1) 勾选协议等前置动作，填手机号
  2) 点击"获取验证码"；若弹人机验证（极验点选/滑块），走验证码编排器自动处理
  3) 创建中转任务并输出公网链接；人工在手机查看短信验证码后，通过中转站提交
  4) 等待人工回填 -> 填入验证码 -> 提交登录 -> 处理可能的二次验证 -> 判定登录态
"""
from __future__ import annotations

import re

from ..core.config import env, get_settings
from ..core.logger import get_logger
from ..core.models import SmsConfig
from ..services.notify import notify_manual_verification
from ..services.relay import build_relay_link, get_hub
from ..services.verification import detect_challenge, solve_challenges
from ..services.verification.rate_limit import backoff_seconds
from .base import BaseLogin, resolve_field_value

log = get_logger()


class SmsCodeLogin(BaseLogin):
    # 短信发送接口返回的限流/间隔受限提示关键词
    SEND_LIMIT_KEYWORDS = (
        "间隔时间太短", "间隔太短", "太短", "操作频繁", "频繁",
        "上限", "限流", "次日", "明天", "次数", "稍后",
    )

    def _has_challenge(self) -> bool:
        return detect_challenge(
            self.page, self.config.captcha, frame_selector=self.config.frame_selector
        ) is not None

    def _solve_challenge(self, initial_wait_ms: int = 2000) -> bool:
        """按 captcha.strategy（ai/manual/auto）处理人机验证。"""
        return solve_challenges(
            self.page,
            self.config.captcha,
            frame_selector=self.config.frame_selector,
            is_logged_in=self.is_logged_in,
            initial_wait_ms=initial_wait_ms,
        )

    def _phone(self, cfg: SmsConfig) -> str:
        phone = (env(cfg.phone_env, "") if cfg.phone_env else "") or cfg.phone_value
        if not phone and self.config.fields:
            # auto 模式下账号即手机号（fields[0]），未单独配置 sms 手机号时复用
            phone = resolve_field_value(self.config.fields[0])
        return (phone or "").strip()

    # ---------- 主流程 ----------
    def do_login(self) -> bool:
        cfg = self.config.sms
        log.info("执行短信验证码登录（验证码经中转站人工回填）")

        # 1) 前置动作：短信专用（切验证码登录 tab）→ 公共（勾选协议等）
        self._run_method_pre_actions(cfg.pre_actions)

        phone = self._phone(cfg)
        if not phone:
            log.error("短信登录缺少手机号（sms.phone_env=%s）", cfg.phone_env)
            return False
        if not (cfg.phone_selector and cfg.code_selector and cfg.send_code_selector):
            log.error("短信登录配置不完整：需要 phone_selector / send_code_selector / code_selector")
            return False

        try:
            self._locator(cfg.phone_selector).first.fill(phone, timeout=8000)
            log.info("已填写手机号（尾号 %s）", phone[-4:])
        except Exception as exc:  # noqa: BLE001
            log.error("填写手机号失败：%s", exc)
            return False

        # 2) 点击获取验证码（含人机验证处理）
        if not self._request_sms_code(cfg):
            return False

        # 3) 创建中转任务，把公网链接交给人工
        hub = get_hub()
        item = hub.create_task(
            title=cfg.title,
            instruction=cfg.instruction,
            page_url=self.page.url,
        )
        link = build_relay_link(item.id)
        log.info("中转任务 %s 已创建 | 公网中转链接：%s", item.id, link)
        notify_manual_verification(
            title=cfg.title,
            instruction=cfg.instruction,
            relay_url=link,
            task_id=item.id,
            content="请打开中转站回填短信验证码",
        )

        # 4) 等待人工回填验证码
        wait_sec = cfg.relay_timeout or get_settings().timeouts.get("manual_relay", 300)
        log.info("等待人工回填短信验证码（最多 %ss）…", wait_sec)
        answer = (hub.wait_for_answer(item.id, wait_sec) or "").strip()
        if not answer:
            log.warning("等待人工回填短信验证码超时（%ss）", wait_sec)
            return False
        if cfg.code_pattern and not re.fullmatch(cfg.code_pattern, answer):
            log.warning("人工回填内容不符合验证码格式（%s）：%r", cfg.code_pattern, answer)
            return False
        log.info("收到人工回填的短信验证码（长度 %d）", len(answer))

        # 5) 填入验证码并提交
        try:
            self._locator(cfg.code_selector).first.fill(answer, timeout=8000)
            log.info("已填入短信验证码")
        except Exception as exc:  # noqa: BLE001
            log.error("填写短信验证码失败：%s", exc)
            return False

        self._submit()
        self._wait_after()

        # 6) 提交后若弹出人机验证（极验/滑块），按验证方式自动处理
        if self._has_challenge():
            log.info("提交后检测到人机验证，按验证方式=%s 处理", self.config.captcha.strategy)
            self._solve_challenge(initial_wait_ms=1200)

        # 7) 判定登录态（等待跳转/渲染）
        for _ in range(12):
            if self.is_logged_in():
                log.info("短信验证码登录成功")
                return True
            self.page.wait_for_timeout(500)

        ok = self.is_logged_in()
        log.info("验证码登录结果：%s", "成功" if ok else "未确认")
        return ok

    # ---------- 获取验证码 ----------
    def _sms_sent(self, cfg: SmsConfig) -> bool:
        """通过按钮状态判断短信是否已下发（禁用/倒计时/重新获取）。"""
        try:
            btn = self._locator(cfg.send_code_selector).first
            text = (btn.inner_text(timeout=1500) or "").strip()
            if any(k in text for k in ("重新获取", "秒", "已发送", "发送中")):
                log.info("发送按钮状态：%r", text)
                return True
            if btn.is_disabled():
                # 按钮禁用也可能是手机号为空/格式不合法导致；只有文案已不是
                # 默认“获取验证码”类按钮时才视为已发送/倒计时中。
                default_texts = ("获取验证码", "发送验证码", "获取短信验证码", "获取语音验证码")
                if not any(k in text for k in default_texts):
                    log.info("发送按钮状态：%r（已禁用=已发送/倒计时）", text)
                    return True
                log.debug("发送按钮处于禁用状态但文案仍为默认值 %r，按未发送处理", text)
        except Exception as exc:  # noqa: BLE001
            log.debug("读取发送按钮状态失败：%s", exc)
        return False

    def _collect_page_tips(self) -> str:
        """收集页面（含 iframe）中可见的短提示文本，用于诊断发送失败/频繁等。"""
        js = """
        () => {
          const kw = ['频繁', '上限', '稍后', '失败', '限流', '次日', '明天', '次数', '间隔', '太短'];
          const out = [];
          for (const el of document.querySelectorAll('body *')) {
            if (el.children.length) continue;
            const t = (el.innerText || '').trim();
            if (t && t.length <= 40 && kw.some(k => t.includes(k))) out.push(t);
          }
          return [...new Set(out)].join(' | ');
        }
        """
        tips: list[str] = []
        for frame in self.page.frames:
            try:
                text = (frame.evaluate(js) or "").strip()
                if text and text not in tips:
                    tips.append(text)
            except Exception:  # noqa: BLE001  跨域/已销毁 frame
                continue
        return " | ".join(tips)

    def _request_sms_code(self, cfg: SmsConfig) -> bool:
        """点击"获取验证码"；若触发人机验证则自动处理，并确认短信确实已下发。

        当站点返回“短信获取间隔时间太短/操作频繁”等限流提示时，按退避策略等待后重试，
        避免在 10 秒级别内反复点击加重限流；连续出现相同提示时等待时间递增，
        达到 max_send_attempts 后停止点击，继续等待人工回填。
        """
        attempts = max(1, int(cfg.max_send_attempts or 3))
        limit_streak = 0
        for attempt in range(1, attempts + 1):
            # 点击前先确认按钮是否已处于倒计时/已发送状态，避免重复点击触发限流
            if self._sms_sent(cfg):
                log.info("短信验证码已处于发送/倒计时状态，无需重复点击")
                return True
            try:
                self._locator(cfg.send_code_selector).first.click(timeout=8000)
                log.info("已点击获取验证码（第 %d 次），等待短信下发", attempt)
            except Exception as exc:  # noqa: BLE001
                log.error("点击获取验证码失败：%s", exc)
                return False

            self.page.wait_for_timeout(cfg.resend_wait_ms)

            if self._has_challenge():
                log.info("获取验证码触发人机验证，按验证方式=%s 自动处理", self.config.captcha.strategy)
                if not self._solve_challenge(initial_wait_ms=2000):
                    log.warning("获取验证码时人机验证未通过（第 %d 次），重试", attempt)
                    continue

            # 极验通过后发送请求可能滞后，轮询最多 10 秒确认按钮进入倒计时
            if self._wait_sms_sent(cfg, timeout_ms=10000):
                log.info("短信验证码已下发")
                return True

            tips = self._collect_page_tips()
            log.warning(
                "未检测到短信已下发状态（第 %d 次）%s",
                attempt,
                f"，页面提示：{tips}" if tips else "",
            )
            if tips and any(k in tips for k in self.SEND_LIMIT_KEYWORDS):
                if attempt >= attempts:
                    log.warning(
                        "站点提示发送受限/间隔过短（%s），已重试 %d 次，停止重复点击；"
                        "继续等待人工回填（若手机未收到短信将超时）",
                        tips, attempts,
                    )
                    return True
                wait_s = backoff_seconds(
                    getattr(cfg, "rate_limit_wait_seconds", 60),
                    getattr(cfg, "rate_limit_wait_multiplier", 2.0),
                    limit_streak,
                    default_wait=60.0,
                )
                limit_streak += 1
                log.warning(
                    "站点提示发送受限/间隔过短，等待 %d 秒（%.1f 分钟）后重试"
                    "（下次 %d/%d）：%s",
                    int(wait_s), wait_s / 60, attempt + 1, attempts, tips,
                )
                self.page.wait_for_timeout(int(wait_s * 1000))
                continue

            limit_streak = 0

        log.warning("多次尝试后仍未确认短信下发状态，继续等待人工回填（若未收到短信将超时）")
        return True

    def _wait_sms_sent(self, cfg: SmsConfig, timeout_ms: int = 10000) -> bool:
        """轮询等待“短信已下发”的按钮状态，超时返回 False。"""
        deadline = timeout_ms
        while deadline > 0:
            if self._sms_sent(cfg):
                return True
            self.page.wait_for_timeout(500)
            deadline -= 500
        return False
