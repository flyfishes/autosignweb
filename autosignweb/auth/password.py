"""账号密码登录：账号/密码取自 login.fields；配置了验证码处理则走验证码流程。"""
from __future__ import annotations

from ..core.logger import get_logger
from ..core.models import CaptchaConfig
from .base import BaseLogin, LoginConfigError, mask_value
from .captcha import CaptchaLogin
from .simple import SimpleLogin

log = get_logger()


def captcha_configured(cfg: CaptchaConfig) -> bool:
    """判断账号密码登录是否需要启用验证码处理（默认配置视为未启用）。"""
    return bool(
        cfg.enabled
        or cfg.challenge_types
        or cfg.image_selector
        or cfg.input_selector
        or cfg.strategy in ("ai", "ai_click", "auto", "manual", "manual_grid")
    )


class PasswordLogin(BaseLogin):
    def do_login(self) -> bool:
        auto_cfg = self.config.auto
        account = self._field_value(auto_cfg.account_field)
        password = self._field_value(auto_cfg.password_field)
        if not account or not password:
            missing = []
            if not account:
                missing.append(f"账号为空（fields[{auto_cfg.account_field}]）")
            if not password:
                missing.append(f"密码为空（fields[{auto_cfg.password_field}]）")
            raise LoginConfigError("账号密码登录无法执行：" + "，".join(missing) + "，请检查环境变量配置")

        if captcha_configured(self.config.captcha):
            log.info("执行账号密码登录（账号：%s，验证码策略=%s）", mask_value(account), self.config.captcha.strategy)
            return CaptchaLogin(self.page, self.config, self.cookie_file).do_login()

        log.info("执行账号密码登录（账号：%s，未启用验证码处理）", mask_value(account))
        # 未启用验证码时也要执行 password_pre_actions（如切换到"密码登录"tab），
        # 之后再由 SimpleLogin 执行公共 pre_actions。
        return SimpleLogin(
            self.page,
            self.config,
            self.cookie_file,
            method_actions=self.config.password_pre_actions,
        ).do_login()
