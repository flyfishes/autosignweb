"""自动登录：依次尝试 cookie → 账号密码 → 手机号短信验证码。

auto 不再只按配置二选一：某个可用方式执行失败（返回 False / 抛出异常 / 配置错误）
会记录原因并继续尝试后续方式，直到某一种成功或全部重试完毕才返回失败。
"""
from __future__ import annotations

import re

from ..core.logger import get_logger
from .base import BaseLogin, LoginConfigError, mask_value
from .password import PasswordLogin
from .sms import SmsCodeLogin

log = get_logger()


class AutoLogin(BaseLogin):
    DEFAULT_PHONE_PATTERN = r"^1[3-9]\d{9}$"

    def _normalize_phone(self, account: str) -> str:
        digits = re.sub(r"[\s\-]", "", account or "")
        if digits.startswith("+86"):
            digits = digits[3:]
        elif digits.startswith("86") and len(digits) == 13:
            digits = digits[2:]
        return digits

    def is_phone(self, account: str) -> bool:
        pattern = self.config.auto.phone_pattern or self.DEFAULT_PHONE_PATTERN
        try:
            return re.fullmatch(pattern, self._normalize_phone(account)) is not None
        except re.error:
            log.warning("auto.phone_pattern 不是合法正则：%s", pattern)
            return False

    def do_login(self) -> bool:
        auto_cfg = self.config.auto
        account = self._field_value(auto_cfg.account_field)
        password = self._field_value(auto_cfg.password_field)

        # 1) cookie：cookie 文件存在且会话登录态有效 → 直接用 cookie
        cookie_path = self.cookie_file_path()
        has_cookie = bool(
            cookie_path and cookie_path.exists() and cookie_path.stat().st_size > 0
        )
        if self.is_logged_in():
            log.info("auto 登录：cookie 有效（%s），直接使用 cookie 登录", cookie_path.name if cookie_path else "已有会话")
            return True
        if has_cookie:
            log.info("auto 登录：cookie 文件 %s 存在但已失效，继续按顺序判断", cookie_path.name)
        else:
            log.info(
                "auto 登录：未找到可用 cookie（%s），继续按顺序判断",
                cookie_path.name if cookie_path else "未配置 cookie_file",
            )

        attempted: list[str] = []
        config_errors: list[str] = []

        # 2) 账号密码：账号+密码齐全时尝试；失败后继续后续登录方式
        if password and not account:
            msg = f"账号密码登录配置不完整：账号为空（fields[{auto_cfg.account_field}]）"
            config_errors.append(msg)
            log.warning("auto 登录：%s，跳过账号密码登录", msg)
        elif password:
            attempted.append("账号密码登录")
            log.info("auto 登录：检测到密码配置 → 尝试账号密码登录（账号：%s）", mask_value(account))
            ok = False
            try:
                ok = PasswordLogin(self.page, self.config, self.cookie_file).do_login()
            except LoginConfigError as exc:
                msg = f"账号密码登录配置错误：{exc}"
                config_errors.append(msg)
                log.warning("auto 登录：%s，继续尝试其他登录方式", msg)
            except Exception as exc:  # noqa: BLE001
                log.exception("auto 登录：账号密码登录异常，继续尝试其他登录方式：%s", exc)
            if ok or self.is_logged_in():
                log.info("auto 登录：账号密码登录成功")
                return True
            log.warning("auto 登录：账号密码登录未成功，继续尝试其他登录方式")
        else:
            log.info("auto 登录：未配置密码，跳过账号密码登录")

        # 3) 手机号短信验证码：账号为手机号且已配置短信选择器时尝试；
        #    密码配置存在但登录失败时也会走到这里（真正的“自动尝试其他方式”）。
        sms_cfg = self.config.sms
        sms_configured = bool(
            sms_cfg.phone_selector and sms_cfg.send_code_selector and sms_cfg.code_selector
        )
        account_is_phone = bool(account and self.is_phone(account))
        if account_is_phone and sms_configured:
            attempted.append("短信验证码登录")
            log.info("auto 登录：尝试手机号短信验证码登录（尾号 %s）", account[-4:])
            ok = False
            try:
                ok = SmsCodeLogin(self.page, self.config, self.cookie_file).do_login()
            except LoginConfigError as exc:
                msg = f"短信验证码登录配置错误：{exc}"
                config_errors.append(msg)
                log.warning("auto 登录：%s", msg)
            except Exception as exc:  # noqa: BLE001
                log.exception("auto 登录：短信验证码登录异常：%s", exc)
            if ok or self.is_logged_in():
                log.info("auto 登录：短信验证码登录成功")
                return True
            log.warning("auto 登录：短信验证码登录未成功")
        elif account_is_phone:
            msg = (
                "短信验证码登录配置不完整：需要 sms.phone_selector / "
                "sms.send_code_selector / sms.code_selector"
            )
            config_errors.append(msg)
            log.warning("auto 登录：%s", msg)
        elif account:
            log.info("auto 登录：账号 %s 不是手机号，跳过短信验证码登录", mask_value(account))

        # 4) 至少尝试过一种方式但全部失败 → 返回失败（由 runner 记录并通知）
        if attempted:
            log.warning("auto 登录：已尝试的登录方式均未成功：%s", " → ".join(attempted))
            return False

        # 5) 没有任何可用方式 → 抛配置错误，便于任务结果/日志定位
        if config_errors:
            reason = "；".join(config_errors)
        elif not account:
            reason = "cookie 不存在或已失效，且账号未配置"
        else:
            reason = (
                f"cookie 不存在或已失效，账号 {mask_value(account)} 不是手机号且密码为空"
            )
        raise LoginConfigError(f"自动登录无法匹配任何登录方式：{reason}")
