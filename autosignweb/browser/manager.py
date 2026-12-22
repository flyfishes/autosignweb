"""浏览器上下文管理：Playwright 启动、storage_state(cookie) 持久化、目标页打开。

采用 Playwright 同步 API，由 TaskRunner 在线程池中调用，
避免阻塞 FastAPI 的事件循环。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Optional

from playwright.sync_api import Browser, BrowserContext, Page, Playwright, sync_playwright

from ..core.config import PROJECT_ROOT, get_settings
from ..core.logger import get_logger

log = get_logger()


class BrowserManager:
    def __init__(
        self,
        cookie_file: str = "",
        headless: Optional[bool] = None,
        channel: str = "",
    ) -> None:
        settings = get_settings()
        self.cookie_path = (
            PROJECT_ROOT / settings.paths.get("cookies_dir", "cookies") / cookie_file
            if cookie_file
            else None
        )
        self.headless = settings.browser.headless if headless is None else headless
        # 部分站点（如 PTHOME）的 Cloudflare 挑战在 Playwright 内置 chromium 下会循环 401，
        # 需要用系统 Chrome/Edge（channel=chrome/msedge）且有头模式才能通过。
        self.channel = (channel or "").strip()
        self.slow_mo = settings.browser.slow_mo
        self.viewport = settings.browser.viewport
        self.ignore_https_errors = settings.browser.ignore_https_errors
        self.user_agent = settings.browser.user_agent

        self._pw: Optional[Playwright] = None
        self.browser: Optional[Browser] = None
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None

    # ---------- 生命周期 ----------
    def start(self) -> "BrowserManager":
        self._pw = sync_playwright().start()
        launch_kwargs: dict = {
            "headless": self.headless,
            "slow_mo": self.slow_mo,
        }
        if self.channel:
            launch_kwargs["channel"] = self.channel
            launch_kwargs["args"] = ["--disable-blink-features=AutomationControlled"]
        self.browser = self._pw.chromium.launch(**launch_kwargs)
        context_opts = {
            "viewport": self.viewport,
            "ignore_https_errors": self.ignore_https_errors,
        }
        # 使用系统 Chrome/Edge 时不要覆盖 UA：自定义 UA 与实际浏览器版本不一致会触发
        # Cloudflare Turnstile 循环验证（PTHOME 实测卡在 401）。
        if self.user_agent and not self.channel:
            context_opts["user_agent"] = self.user_agent

        # 存在 cookie 则加载到上下文
        has_cookie = bool(self.cookie_path and self.cookie_path.exists())
        if has_cookie:
            context_opts["storage_state"] = str(self.cookie_path)
            log.info("加载已保存的 cookie：%s", self.cookie_path.name)
        else:
            log.info("未找到 cookie 文件，使用全新上下文")

        self.context = self.browser.new_context(**context_opts)
        self.page = self.context.new_page()
        return self

    def open(self, url: str, wait_until: str = "domcontentloaded") -> None:
        assert self.page is not None, "请先调用 start()"
        timeout = get_settings().timeouts.get("page_load", 30) * 1000
        log.info("打开页面：%s", url)
        self.page.goto(url, wait_until=wait_until, timeout=timeout)
        if not self._wait_cloudflare():
            try:
                title = self.page.title()
                current_url = self.page.url
            except Exception:  # noqa: BLE001
                title, current_url = "", url
            # 挑战未通过时快速失败，避免后续登录/签到 locator 在挑战页上逐个超时
            raise RuntimeError(
                f"Cloudflare 挑战未通过：页面仍被拦截（title={title!r}, url={current_url}）"
            )

    def _wait_cloudflare(self, timeout: int = 60) -> bool:
        """等待/主动处理 Cloudflare Turnstile 挑战，避免后续操作落在挑战页上。

        - 整页挑战（标题 Just a moment... 或 challenges.cloudflare.com iframe）：
          周期性点击 Turnstile 复选框，最长等待 timeout 秒，仍是挑战页则返回 False；
        - 登录页内嵌 Turnstile：最多尝试约 10 秒点击，随后交给登录验证码编排器，
          页面主体可用时提前返回 True（不长时间阻塞）。
        """
        from ..services.cloudflare_turnstile import (
            click_turnstile,
            interstitial_title,
            managed_challenge_present,
            turnstile_token_present,
            turnstile_visible,
        )

        deadline = time.time() + timeout
        inline_deadline: float | None = None
        last_click = 0.0
        while time.time() < deadline:
            interstitial = bool(interstitial_title(self.page)) or managed_challenge_present(self.page)
            try:
                widget = turnstile_visible(self.page)
                token = turnstile_token_present(self.page) if widget else False
            except Exception:  # noqa: BLE001
                widget, token = False, False

            # 页面正常（无整页挑战、无可见 Turnstile）或内嵌组件已验证通过
            if not interstitial and (not widget or token):
                self.page.wait_for_timeout(500)
                return True

            # 需要交互：周期性点击 Turnstile 复选框（整页挑战或内嵌组件）
            if not token and time.time() - last_click >= 2.5:
                click_turnstile(self.page, humanize=True)
                last_click = time.time()

            if not interstitial:
                # 内嵌组件不阻塞页面：做短暂尝试后交给登录流程的验证码编排处理
                if inline_deadline is None:
                    inline_deadline = time.time() + min(10, timeout)
                if time.time() >= inline_deadline:
                    log.info("内嵌 Cloudflare Turnstile 暂未完成，交由登录验证码流程处理")
                    return True
                self.page.wait_for_timeout(800)
                continue

            # Cloudflare 中间页标题会先变成 "Loading https://..."，此时 DOM 尚未就绪，
            # 必须继续等待，否则验证码/登录表单还没渲染就开始填表。
            self.page.wait_for_timeout(1000)
        log.warning("Cloudflare 挑战等待 %ds 后仍未完成", timeout)
        return False

    def save_cookies(self) -> Optional[str]:
        """保存当前会话状态（含 cookies + localStorage）到文件。"""
        if not self.cookie_path or not self.context:
            return None
        self.cookie_path.parent.mkdir(parents=True, exist_ok=True)
        self.context.storage_state(path=str(self.cookie_path))
        log.info("已保存 cookie：%s", self.cookie_path.name)
        return str(self.cookie_path)

    def close(self) -> None:
        if self.context:
            try:
                self.context.close()
            except Exception:  # noqa: BLE001
                pass
        if self.browser:
            try:
                self.browser.close()
            except Exception:  # noqa: BLE001
                pass
        if self._pw:
            try:
                self._pw.stop()
            except Exception:  # noqa: BLE001
                pass

    # ---------- 便捷方法 ----------
    def screenshot(self, path: str | Path, full_page: bool = False) -> str:
        assert self.page is not None, "请先调用 start()"
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        self.page.screenshot(path=str(p), full_page=full_page)
        return str(p)

    def get_cookies_dict(self) -> list[dict]:
        if not self.context:
            return []
        return self.context.cookies()

    def inject_cookies(self, cookies: list[dict]) -> None:
        """用于人工中转：人工提供 cookie 后注入会话。"""
        if not self.context:
            return
        self.context.add_cookies(cookies)
        log.info("已注入 %d 条人工提供的 cookie", len(cookies))
	
    def wait_for_close(self,sleep_time_ms:int) -> None:
        """页面空等待，用于调试"""
        assert self.page is not None, "请先调用 start()"
        self.page.wait_for_timeout(sleep_time_ms)

    def __enter__(self) -> "BrowserManager":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
