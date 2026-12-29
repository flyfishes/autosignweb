# -*- coding: utf-8 -*-
"""东财滑块验证码完整校验（异步版）：自动优先，失败转人工。

使用方式：
    from tools.em_captcha_solver_async import AsyncCaptchaSolver

    ok = await AsyncCaptchaSolver.solve_captcha_fully_automated(
        context=async_context,
        url=url,
    )

流程与同步版一致：
  1. 有效 async BrowserContext 取第一个已打开的 page；无效则用 async_playwright
     新启动浏览器进程并新建 page；
  2. 打开 url（默认 https://data.eastmoney.com/bkzj/BK0474.html）；
  3. 自动校验默认 3 次，成功返回 True；
  4. 自动失败后转人工验证（默认超时 900 秒），返回其结果。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from playwright.async_api import BrowserContext, Page, async_playwright  # noqa: E402

from autosignweb.core.logger import get_logger  # noqa: E402
from autosignweb.core.models import CaptchaConfig  # noqa: E402
from autosignweb.services.verification.em_slider_async import EMSliderHandlerAsync  # noqa: E402

log = get_logger()

DEFAULT_URL = "https://data.eastmoney.com/bkzj/BK0474.html"
DEFAULT_AUTO_RETRIES = 3
DEFAULT_MANUAL_TIMEOUT = 900  # 秒


class AsyncCaptchaSolver:
    """东方财富滑块验证码异步处理器封装：自动校验（3 次）→ 人工验证（900 秒）。"""

    DEFAULT_URL = DEFAULT_URL
    DEFAULT_AUTO_RETRIES = DEFAULT_AUTO_RETRIES
    DEFAULT_MANUAL_TIMEOUT = DEFAULT_MANUAL_TIMEOUT

    @staticmethod
    async def _page_from_context(context) -> Page | None:
        """从有效 async context 取第一个已打开的 page；无效/无可用 page 返回 None。"""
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
            return await context.new_page()
        except Exception as exc:  # noqa: BLE001
            log.warning("context 无法新建页面：%s", exc)
            return None

    @staticmethod
    async def _launch_browser() -> tuple[Page, dict]:
        """启动独立浏览器进程并返回 (page, 资源句柄)。"""
        pw = await async_playwright().start()
        browser = None
        try:
            launch_args = {"headless": False, "args": ["--disable-gpu", "--start-maximized"]}
            try:
                browser = await pw.chromium.launch(channel="chrome", **launch_args)
            except Exception as exc:  # noqa: BLE001
                log.warning("系统 Chrome 启动失败，回退内置 Chromium：%s", exc)
                browser = await pw.chromium.launch(**launch_args)
            ctx = await browser.new_context(
                ignore_https_errors=True,
                viewport={"width": 1280, "height": 720},
                device_scale_factor=1,
            )
            page = await ctx.new_page()
            return page, {"pw": pw, "browser": browser, "context": ctx}
        except Exception:
            if browser is not None:
                try:
                    await browser.close()
                except Exception:  # noqa: BLE001
                    pass
            try:
                await pw.stop()
            except Exception:  # noqa: BLE001
                pass
            raise

    @staticmethod
    async def _close_resources(handles: dict | None) -> None:
        if not handles:
            return
        try:
            await handles.get("browser").close()
        except Exception:  # noqa: BLE001
            pass
        try:
            await handles.get("pw").stop()
        except Exception:  # noqa: BLE001
            pass

    @classmethod
    async def solve_captcha_fully_automated(
        cls,
        context: BrowserContext | None = None,
        url: str | None = None,
        *,
        auto_retries: int = DEFAULT_AUTO_RETRIES,
        manual_timeout: int = DEFAULT_MANUAL_TIMEOUT,
    ) -> bool:
        """异步版东财滑块完整校验：自动 3 次失败后转人工（默认超时 900 秒）。"""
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
        page = await cls._page_from_context(context)
        if page is None:
            try:
                page, handles = await cls._launch_browser()
            except Exception as exc:  # noqa: BLE001
                log.error("启动浏览器失败：%s", exc)
                return False

        try:
            log.info("打开页面：%s", target_url)
            await page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(5000)  # 等待滑块验证码/页面脚本渲染

            handler = EMSliderHandlerAsync(page, CaptchaConfig())

            # 1) 自动校验：默认重试 3 次
            auto_ok = False
            try:
                log.info("开始异步自动校验（最多 %d 次）", retries)
                auto_ok = bool(await handler.solve(max_rounds=retries))
            except Exception as exc:  # noqa: BLE001
                log.exception("异步自动校验异常：%s", exc)
            if auto_ok:
                log.info("异步自动校验成功")
                return True

            # 2) 自动失败 → 人工验证（默认超时 900 秒）
            log.warning("异步自动校验失败，转人工验证（超时 %ss）", timeout)
            try:
                manual_ok = bool(await handler.solve_manual(timeout=timeout, max_attempts=1))
            except Exception as exc:  # noqa: BLE001
                log.exception("异步人工验证异常：%s", exc)
                return False
            log.info("异步人工验证结果：%s", "成功" if manual_ok else "失败/超时")
            return manual_ok
        except Exception as exc:  # noqa: BLE001
            log.exception("访问或校验页面失败：%s", exc)
            return False
        finally:
            await cls._close_resources(handles)


async def solve_captcha_fully_automated(
    context: BrowserContext | None = None,
    url: str | None = None,
    *,
    auto_retries: int = DEFAULT_AUTO_RETRIES,
    manual_timeout: int = DEFAULT_MANUAL_TIMEOUT,
) -> bool:
    """兼容函数式异步调用：等价于 AsyncCaptchaSolver.solve_captcha_fully_automated(...)。"""
    return await AsyncCaptchaSolver.solve_captcha_fully_automated(
        context=context,
        url=url,
        auto_retries=auto_retries,
        manual_timeout=manual_timeout,
    )


# 便于与同步模块同名导入
CaptchaSolverAsync = AsyncCaptchaSolver


if __name__ == "__main__":
    import asyncio

    ok = asyncio.run(AsyncCaptchaSolver.solve_captcha_fully_automated())
    print(f"[RESULT] AsyncCaptchaSolver.solve_captcha_fully_automated() = {ok}", flush=True)
    raise SystemExit(0 if ok else 1)
