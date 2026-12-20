"""自动登录：依次按 cookie → 账号密码 → 手机号验证码 判断；都不符合直接报错。"""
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

        # 2) 账号密码：密码已配置 → 账号+密码登录
        if password:
            log.info("auto 登录：检测到密码配置 → 账号密码登录（账号：%s）", mask_value(account))
            return PasswordLogin(self.page, self.config, self.cookie_file).do_login()

        # 3) 手机号验证码：账号为手机号且密码为空 → 短信验证码登录
        if account and self.is_phone(account):
            log.info("auto 登录：账号为手机号且密码为空 → 短信验证码登录")
            return SmsCodeLogin(self.page, self.config, self.cookie_file).do_login()

        # 4) 都不符合 → 直接报错
        if not account:
            reason = "cookie 不存在或已失效，且账号未配置"
        else:
            reason = f"cookie 不存在或已失效，账号 {mask_value(account)} 不是手机号且密码为空"
        raise LoginConfigError(f"自动登录无法匹配任何登录方式：{reason}")
