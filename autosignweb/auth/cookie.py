"""Cookie 登录：仅使用已保存 cookie（cookie_file 由 BrowserManager 加载），失效直接失败。"""
from __future__ import annotations

from ..core.logger import get_logger
from .base import BaseLogin

log = get_logger()


class CookieLogin(BaseLogin):
    def do_login(self) -> bool:
        if self.is_logged_in():
            path = self.cookie_file_path()
            log.info("cookie 登录成功（cookie=%s）", path.name if path else "会话已加载")
            return True

        path = self.cookie_file_path()
        if path is None:
            log.error("cookie 登录失败：未配置 cookie_file")
        elif not path.exists() or path.stat().st_size == 0:
            log.error("cookie 登录失败：未找到 cookie 文件 %s", path)
        else:
            log.error("cookie 登录失败：%s 已过期或无效（未检测到登录态）", path.name)
        return False
