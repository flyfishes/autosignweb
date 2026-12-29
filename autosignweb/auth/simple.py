"""简单登录：填写账号/密码并提交。"""
from __future__ import annotations

from playwright.sync_api import Page

from ..core.logger import get_logger
from ..core.models import LoginConfig
from .base import BaseLogin

log = get_logger()


class SimpleLogin(BaseLogin):
    def __init__(self, page: Page, config: LoginConfig, cookie_file: str = "",
                 method_actions: list | None = None) -> None:
        super().__init__(page, config, cookie_file)
        self._method_actions = list(method_actions or [])

    def do_login(self) -> bool:
        log.info("执行简单账密登录")
        self._run_method_pre_actions(self._method_actions)
        self._fill_fields()
        self._submit()
        self._wait_after()
        ok = self.is_logged_in()
        log.info("简单登录结果：%s", "成功" if ok else "未确认")
        return ok
