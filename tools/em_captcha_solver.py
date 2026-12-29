# -*- coding: utf-8 -*-
"""东财滑块验证码完整校验（自动优先，失败转人工）。

使用方式：
    from tools.em_captcha_solver import CaptchaSolver

    ok = CaptchaSolver.solve_captcha_fully_automated(context=context, url=url)

流程：
  1. 若传入有效 Playwright BrowserContext，则使用其第一个已打开的 page；
     否则新启动浏览器进程并新建 page；
  2. 打开 url（默认 https://data.eastmoney.com/bkzj/BK0474.html）；
  3. 先自动校验 EMSliderHandler.solve(max_rounds=3)，成功直接返回 True；
  4. 自动失败后转人工验证 EMSliderHandler.solve_manual(timeout=900)，
     返回其结果。

直接运行：
    python tools/em_captcha_solver.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from playwright.sync_api import BrowserContext, Page, sync_playwright  # noqa: E402

from autosignweb.core.logger import get_logger  # noqa: E402
from autosignweb.core.models import CaptchaConfig  # noqa: E402
from autosignweb.services.verification.em_slider import EMSliderHandler  # noqa: E402

log = get_logger()

DEFAULT_URL = "https://data.eastmoney.com/bkzj/BK0474.html"
DEFAULT_AUTO_RETRIES = 3
DEFAULT_MANUAL_TIMEOUT = 900  # 秒


class CaptchaSolver:
    """东方财富滑块验证码处理器封装：自动校验（3 次）→ 人工验证（900 秒）。"""

    DEFAULT_URL = DEFAULT_URL
    DEFAULT_AUTO_RETRIES = DEFAULT_AUTO_RETRIES
    DEFAULT_MANUAL_TIMEOUT = DEFAULT_MANUAL_TIMEOUT

    @staticmethod
    def _page_from_context(context) -> Page | None:
        """从有效 context 取第一个已打开的 page；无效/无可用 page 返回 None。"""
        if context is None:
            return None
        try:
            pages = list(context.pages)
        except Exception as exc:  # noqa: BLE001
            log.warning("传入的 context 无效：%s", exc)
            return None
        for page in pages:
            try:
                if not page.is_closed():
                    return page
            except Exception:  # noqa: BLE001
                continue
        try:
            # context 有效但没有已打开页面时，直接在该 context 新开一页
            return context.new_page()
        except Exception as exc:  # noqa: BLE001
            log.warning("context 无法新建页面：%s", exc)
            return None

    @staticmethod
    def _launch_browser() -> tuple[Page, dict]:
        """启动独立浏览器进程并返回 (page, 资源句柄)。"""
        pw = sync_playwright().start()
        browser = None
        try:
            launch_args = {"headless": False, "args": ["--disable-gpu", "--start-maximized"]}
            try:
                browser = pw.chromium.launch(channel="chrome", **launch_args)
            except Exception as exc:  # noqa: BLE001
                log.warning("系统 Chrome 启动失败，回退内置 Chromium：%s", exc)
                browser = pw.chromium.launch(**launch_args)
            ctx = browser.new_context(
                ignore_https_errors=True,
                viewport={"width": 1280, "height": 720},
                device_scale_factor=1,
            )
            page = ctx.new_page()
            return page, {"pw": pw, "browser": browser, "context": ctx}
        except Exception:
            if browser is not None:
                try:
                    browser.close()
                except Exception:  # noqa: BLE001
                    pass
            try:
                pw.stop()
            except Exception:  # noqa: BLE001
                pass
            raise

    @staticmethod
    def _close_resources(handles: dict | None) -> None:
        if not handles:
            return
        try:
            handles.get("browser").close()
        except Exception:  # noqa: BLE001
            pass
        try:
            handles.get("pw").stop()
        except Exception:  # noqa: BLE001
            pass

    @classmethod
    def solve_captcha_fully_automated(
        cls,
        context: BrowserContext | None = None,
        url: str | None = None,
        *,
        auto_retries: int = DEFAULT_AUTO_RETRIES,
        manual_timeout: int = DEFAULT_MANUAL_TIMEOUT,
    ) -> bool:
        """东财滑块验证码完整校验：自动校验（默认 3 次）失败后转人工验证（默认超时 900 秒）。

        返回 True 表示验证通过（或页面无需验证），False 表示自动+人工均未通过/超时。
        传入的 context/page 不会在函数结束时被关闭；函数自行启动的浏览器会关闭。
        """
        target_url = (url or "").strip() or cls.DEFAULT_URL
        try:
            retries = max(1, int(auto_retries))
        except (TypeError, ValueError):
            retries = cls.DEFAULT_AUTO_RETRIES
        try:
            timeout = max(1, int(manual_timeout))
        except (TypeError, ValueError):
            timeout = cls.DEFAULT_MANUAL_TIMEOUT

        handles: dict | None = None
        page = cls._page_from_context(context)
        if page is None:
            try:
                page, handles = cls._launch_browser()
            except Exception as exc:  # noqa: BLE001
                log.error("启动浏览器失败：%s", exc)
                return False

        try:
            log.info("打开页面：%s", target_url)
            page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(5000)  # 等待滑块验证码/页面脚本渲染

            handler = EMSliderHandler(page, CaptchaConfig())

            # 1) 自动校验：默认重试 3 次（max_rounds 精确控制轮数）
            auto_ok = False
            try:
                log.info("开始自动校验（最多 %d 次）", retries)
                auto_ok = bool(handler.solve(max_rounds=retries))
            except Exception as exc:  # noqa: BLE001
                log.exception("自动校验异常：%s", exc)
            if auto_ok:
                log.info("自动校验成功")
                return True

            # 2) 自动失败 → 人工验证（默认超时 900 秒）
            log.warning("自动校验失败，转人工验证（超时 %ss）", timeout)
            try:
                manual_ok = bool(handler.solve_manual(timeout=timeout, max_attempts=1))
            except Exception as exc:  # noqa: BLE001
                log.exception("人工验证异常：%s", exc)
                return False
            log.info("人工验证结果：%s", "成功" if manual_ok else "失败/超时")
            return manual_ok
        except Exception as exc:  # noqa: BLE001
            log.exception("访问或校验页面失败：%s", exc)
            return False
        finally:
            cls._close_resources(handles)


def solve_captcha_fully_automated(
    context: BrowserContext | None = None,
    url: str | None = None,
    *,
    auto_retries: int = DEFAULT_AUTO_RETRIES,
    manual_timeout: int = DEFAULT_MANUAL_TIMEOUT,
) -> bool:
    """兼容旧调用方式：等价于 CaptchaSolver.solve_captcha_fully_automated(...)。"""
    return CaptchaSolver.solve_captcha_fully_automated(
        context=context,
        url=url,
        auto_retries=auto_retries,
        manual_timeout=manual_timeout,
    )


if __name__ == "__main__":
    ok = CaptchaSolver.solve_captcha_fully_automated()
    print(f"[RESULT] CaptchaSolver.solve_captcha_fully_automated() = {ok}", flush=True)
    raise SystemExit(0 if ok else 1)
