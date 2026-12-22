"""通用 Cloudflare Turnstile 辅助：检测与点击（不绑定具体站点）。

适用于两类场景：
  1) 整页 Managed Challenge（标题 "Just a moment..."，内含 challenges.cloudflare.com iframe）；
  2) 登录表单内嵌的 Turnstile 组件（.cf-turnstile / iframe[src*=challenges.cloudflare.com]）。

点击优先用 iframe 内 checkbox 的 bounding box 定位；拿不到时退回 iframe 左侧
「Verify you are human」区域坐标点击。所有坐标均相对主页面视口。
"""
from __future__ import annotations

from playwright.sync_api import Frame, Page

from ..core.logger import get_logger
from .human_mouse import human_click

log = get_logger()

TURNSTILE_FRAME_HOST = "challenges.cloudflare.com"

# 常见 Turnstile 组件容器（主页面 DOM）
TURNSTILE_SELECTORS = (
    'iframe[src*="challenges.cloudflare.com"]',
    ".cf-turnstile",
    "#cf-turnstile",
)

INTERSTITIAL_TITLES = (
    "Just a moment",
    "Attention Required",
    "Checking if the site connection is secure",
    "Verifying you are human",
)


def _box_ok(box: dict | None) -> bool:
    return bool(
        box
        and box.get("width", 0) > 0
        and box.get("height", 0) > 0
        and box.get("y", 0) > -1000
    )


def interstitial_title(page: Page) -> str:
    """当前页面是否处于 Cloudflare 整页挑战标题；返回命中的标题（非挑战返回空串）。"""
    try:
        title = page.title() or ""
    except Exception:  # noqa: BLE001
        return ""
    if title.startswith("Loading "):
        return title
    for key in INTERSTITIAL_TITLES:
        if key in title:
            return title
    return ""


def turnstile_frames(page: Page) -> list[Frame]:
    """页面中所有 challenges.cloudflare.com 的 frame（跨域 OOPIF 同样可见）。"""
    return [
        f for f in page.frames
        if TURNSTILE_FRAME_HOST in (f.url or "")
    ]


def turnstile_visible(page: Page, container_selector: str = "") -> bool:
    """页面是否存在可见的 Turnstile 组件 / 挑战 iframe。"""
    for f in turnstile_frames(page):
        try:
            if _box_ok(f.frame_element().bounding_box()):
                return True
        except Exception:  # noqa: BLE001
            continue
    selectors: list[str] = []
    if container_selector:
        selectors.extend(s.strip() for s in container_selector.split(",") if s.strip())
    selectors.extend(TURNSTILE_SELECTORS)
    for sel in selectors:
        try:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible(timeout=300):
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def turnstile_token_present(page: Page) -> bool:
    """隐藏 input[name=cf-turnstile-response] 是否已写入非空 token。"""
    try:
        loc = page.locator('input[name="cf-turnstile-response"]')
        if loc.count() == 0:
            return False
        token = loc.first.input_value(timeout=500)
        return bool((token or "").strip())
    except Exception:  # noqa: BLE001
        return False


_JS_MANAGED_PRESENT = """() => {
  if (document.querySelector('.main-content div:has(input[id^="cf-chl-widget-"])')) return true;
  if (document.querySelector('input[id^="cf-chl-widget-"]')) return true;
  if (document.querySelector('#challenge-stage')) return true;
  return false;
}"""

_JS_WIDGET_RECT = """() => {
  const selectors = [
    '.main-content div:has(input[id^="cf-chl-widget-"])',
    'input[id^="cf-chl-widget-"]',
    '#challenge-stage',
    '#turnstile-wrapper',
    '.main-content div'
  ];
  for (const sel of selectors) {
    let el = null;
    try { el = document.querySelector(sel); } catch (e) { continue; }
    if (!el) continue;
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.height > 0 && r.bottom > 0 && r.top < window.innerHeight) {
      return {x: r.x, y: r.y, width: r.width, height: r.height};
    }
  }
  return null;
}"""


def managed_challenge_present(page: Page) -> bool:
    """整页 Managed Challenge 是否已渲染出主 DOM 内的挑战控件。

    Cloudflare 的挑战 iframe 常位于 closed shadow root 中，Playwright 的
    page.frames / locator 无法穿透；但挑战控件容器（含 cf-chl-widget-* 输入）
    仍可在主文档 DOM 中查询到，用于检测与按坐标点击。
    """
    try:
        return bool(page.evaluate(_JS_MANAGED_PRESENT))
    except Exception:  # noqa: BLE001
        return False


def _click_managed_challenge_box(page: Page, *, humanize: bool) -> bool:
    """在整页 Managed Challenge 页面上按坐标点击「Verify you are human」复选框。"""
    try:
        rect = page.evaluate(_JS_WIDGET_RECT)
    except Exception:  # noqa: BLE001
        rect = None
    if not rect or not rect.get("width") or not rect.get("height"):
        return False
    width = float(rect["width"])
    height = float(rect["height"])
    # 标准挑战控件约 300x65：复选框位于左侧约 30px、垂直中心上方约 25px。
    # 容器过大时（整页包装层）改用居中的标准控件位置估算。
    if width > 700 or height > 400:
        x = float(rect["x"]) + width / 2 - 120
        y = float(rect["y"]) + height / 2 - 10
    else:
        x = float(rect["x"]) + min(30.0, max(10.0, width * 0.15))
        y = float(rect["y"]) + min(25.0, max(10.0, height * 0.4))
    human_click(page, x, y, humanize=humanize)
    # 有时 logo/字体加载导致复选框下移，补充点击下方约 35px 位置
    human_click(page, x, y + 35, humanize=humanize)
    log.info("已按坐标点击 Cloudflare 整页挑战控件（%sx%s @ %.0f,%.0f）", int(width), int(height), x, y)
    return True


def _click_frame_checkbox(page: Page, frame: Frame, *, humanize: bool) -> bool:
    """点击 iframe 内可定位的 checkbox；失败返回 False 由坐标兜底。"""
    for sel in ('input[type="checkbox"]', "#checkbox", '[role="checkbox"]'):
        try:
            loc = frame.locator(sel)
            if loc.count() == 0:
                continue
            box = loc.first.bounding_box()
            if _box_ok(box):
                human_click(
                    page,
                    box["x"] + box["width"] / 2,
                    box["y"] + box["height"] / 2,
                    humanize=humanize,
                )
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def click_turnstile(page: Page, container_selector: str = "", *, humanize: bool = True) -> bool:
    """尝试点击 Cloudflare Turnstile 的「Verify you are human」复选框。"""
    # 0) 整页 Managed Challenge：优先用主文档 DOM 控件坐标点击。
    #    该场景下挑战 iframe 常位于 closed shadow root（page.frames/locator 不可见），
    #    或 iframe 布局与内嵌组件不同，坐标点击最可靠。
    if interstitial_title(page) or managed_challenge_present(page):
        if _click_managed_challenge_box(page, humanize=humanize):
            return True

    # 1) iframe 内 checkbox 精确定位
    for f in turnstile_frames(page):
        if _click_frame_checkbox(page, f, humanize=humanize):
            return True

    # 2) iframe 左侧复选框区域（标准 widget 约 300x65）
    for f in turnstile_frames(page):
        try:
            box = f.frame_element().bounding_box()
        except Exception:  # noqa: BLE001
            continue
        if not _box_ok(box):
            continue
        if box["width"] > 600 or box["height"] > 300:
            # 非常大的 iframe（整页挑战容器）优先尝试中心区域
            x = box["x"] + box["width"] / 2
            y = box["y"] + box["height"] / 2
        else:
            x = box["x"] + min(45.0, max(12.0, box["width"] * 0.15))
            y = box["y"] + box["height"] / 2
        human_click(page, x, y, humanize=humanize)
        return True

    # 3) 主页面容器（组件未走 iframe 或 iframe 已脱离 page.frames 列表）
    selectors = [s.strip() for s in container_selector.split(",") if s.strip()] if container_selector else []
    selectors.extend(TURNSTILE_SELECTORS)
    for sel in selectors:
        try:
            loc = page.locator(sel)
            if loc.count() == 0 or not loc.first.is_visible(timeout=300):
                continue
            box = loc.first.bounding_box()
            if not _box_ok(box):
                continue
            x = box["x"] + min(45.0, max(12.0, box["width"] * 0.15))
            y = box["y"] + box["height"] / 2
            human_click(page, x, y, humanize=humanize)
            return True
        except Exception:  # noqa: BLE001
            continue

    # 4) 整页 Managed Challenge：挑战 iframe 位于 closed shadow root，locator/frames
    #    均不可见，退回到主文档 DOM 中的挑战控件坐标点击。
    if _click_managed_challenge_box(page, humanize=humanize):
        return True

    log.warning(
        "未找到可点击的 Cloudflare Turnstile 目标（frames=%s）",
        [f.url for f in turnstile_frames(page)][:3],
    )
    return False
