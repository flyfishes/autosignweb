"""登录策略包 + 工厂。

type 可选：
  none / simple / captcha / manual / sms（既有策略）
  cookie   仅 cookie 登录
  password 账号密码登录（配置 captcha 时自动处理验证码）
  auto     依次判断 cookie → 账号密码 → 手机号短信，均不符合则报错
"""
from __future__ import annotations

from playwright.sync_api import Page

from ..core.models import LoginConfig, LoginType
from .auto import AutoLogin
from .base import BaseLogin
from .captcha import CaptchaLogin
from .cookie import CookieLogin
from .manual import ManualLogin
from .password import PasswordLogin
from .simple import SimpleLogin
from .sms import SmsCodeLogin


def build_login(page: Page, config: LoginConfig, cookie_file: str = "") -> BaseLogin:
    mapping = {
        LoginType.SIMPLE: SimpleLogin,
        LoginType.CAPTCHA: CaptchaLogin,
        LoginType.MANUAL: ManualLogin,
        LoginType.SMS: SmsCodeLogin,
        LoginType.COOKIE: CookieLogin,
        LoginType.PASSWORD: PasswordLogin,
        LoginType.AUTO: AutoLogin,
    }
    cls = mapping.get(config.type)
    if cls is None:
        # none 类型也走简单登录封装，但 do_login 不会被调用
        cls = SimpleLogin
    return cls(page, config, cookie_file=cookie_file)
