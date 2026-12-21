"""字符串图片验证码：自动检测 → AI 识别 → 人工中转兜底。

与点选/滑块等人机验证不同，这类验证码是「看图片输入字符」：
登录页或签到页上通常是一对 <img> 验证码图片 + <input> 文本输入框。
本模块不依赖站点特定选择器：优先使用 captcha.image_selector / input_selector，
未配置时按常见写法自动探测；没有验证码时直接返回通过，不阻塞流程。
"""
from __future__ import annotations

from playwright.sync_api import Locator, Page

from ...core.config import PROJECT_ROOT, get_settings
from ...core.logger import get_logger
from ..ai_client import AIClient, ai_available
from ..notify import notify_manual_verification
from ..relay import build_relay_link, get_hub

log = get_logger()

# 常见验证码图片 / 输入框写法（按优先级）
IMAGE_SELECTORS = [
    'img[src*="captcha" i]',
    'img[src*="verify" i]',
    'img[src*="vcode" i]',
    'img[src*="code" i]',
    'img[alt*="验证码" i]',
    'img[alt*="captcha" i]',
    '#captcha_img',
    '#captcha-image',
    '.captcha img',
]
INPUT_SELECTORS = [
    'input[name*="captcha" i]',
    'input[name*="verify" i]',
    'input[name*="vcode" i]',
    'input[name*="code" i]',
    'input[placeholder*="验证码" i]',
    'input[placeholder*="captcha" i]',
    '#captcha',
    '#captcha_input',
    '.captcha input',
]

SHOT_NAME = "captcha_relay.png"


def _make_locator(page: Page, selector: str, frame_selector: str = "") -> Locator:
    """支持多层 iframe（用 '>>' 分隔）；无 iframe 时直接在主 frame。"""
    if not frame_selector:
        return page.locator(selector)
    fl = None
    for part in frame_selector.split(">>"):
        part = part.strip()
        if not part:
            continue
        fl = page.frame_locator(part) if fl is None else fl.frame_locator(part)
    return fl.locator(selector) if fl is not None else page.locator(selector)


def _visible(loc: Locator) -> bool:
    try:
        return loc.first.is_visible(timeout=400)
    except Exception:  # noqa: BLE001
        return False


def find_text_captcha(
    page: Page,
    config,
    frame_selector: str = "",
) -> tuple[Locator, Locator] | None:
    """返回 (图片 locator, 输入框 locator)；页面没有字符串验证码时返回 None。"""
    configured_img = (getattr(config, "image_selector", "") or "").strip()
    configured_input = (getattr(config, "input_selector", "") or "").strip()

    image_selectors = ([configured_img] if configured_img else []) + IMAGE_SELECTORS
    input_selectors = ([configured_input] if configured_input else []) + INPUT_SELECTORS

    for img_sel in image_selectors:
        img_loc = _make_locator(page, img_sel, frame_selector)
        if not _visible(img_loc):
            continue
        for inp_sel in input_selectors:
            inp_loc = _make_locator(page, inp_sel, frame_selector)
            if _visible(inp_loc):
                log.info("检测到字符串验证码：图片=%s 输入框=%s", img_sel, inp_sel)
                return img_loc, inp_loc
    return None


def _solve_by_relay(
    page: Page,
    img_loc: Locator,
    inp_loc: Locator,
    instruction: str,
) -> bool:
    """截图推送到人工中转，等待人工回填文本验证码。"""
    shot = PROJECT_ROOT / "data" / SHOT_NAME
    shot.parent.mkdir(parents=True, exist_ok=True)
    try:
        img_loc.first.screenshot(path=str(shot))
    except Exception as exc:  # noqa: BLE001
        log.error("字符串验证码截图失败：%s", exc)
        return False

    settings = get_settings()
    page_url = (
        f"http://{settings.server.get('host', '127.0.0.1')}:"
        f"{settings.server.get('port', 8000)}/relay"
    )
    hub = get_hub()
    item = hub.create_task(
        title="字符串验证码识别",
        instruction=instruction or "请识别图片中的验证码文本并提交",
        image_url=f"/relay/image/{SHOT_NAME}",
        page_url=page_url,
    )
    link = build_relay_link(item.id)
    notify_manual_verification(
        title="字符串验证码识别",
        instruction=instruction,
        relay_url=link,
        task_id=item.id,
        content="请打开中转站识别图片中的验证码文本并提交",
    )
    timeout = settings.timeouts.get("manual_relay", 300)
    answer = hub.wait_for_answer(item.id, timeout)
    if not answer:
        log.warning("人工中转未收到字符串验证码答案")
        return False
    try:
        inp_loc.first.fill(answer.strip())
        log.info("已填入人工反馈的字符串验证码")
        return True
    except Exception as exc:  # noqa: BLE001
        log.error("填入人工验证码失败：%s", exc)
        return False


def solve_text_captcha(
    page: Page,
    config,
    img_loc: Locator,
    inp_loc: Locator,
    *,
    force_manual: bool = False,
) -> bool:
    """识别并填入字符串验证码；force_manual=True 时跳过 AI 直接转人工。"""
    instruction = (getattr(config, "prompt", "") or "请识别图片中的验证码文本").strip()

    if not force_manual and ai_available():
        shot = PROJECT_ROOT / "data" / SHOT_NAME
        shot.parent.mkdir(parents=True, exist_ok=True)
        ai = AIClient()
        attempts = max(1, int(getattr(config, "ai_max_attempts", 3) or 3))
        for attempt in range(1, attempts + 1):
            try:
                img_loc.first.screenshot(path=str(shot))
                code = ai.recognize_captcha(shot, instruction)
            except Exception as exc:  # noqa: BLE001
                log.warning("AI 字符串验证码识别异常：%s", exc)
                code = ""
            if code:
                try:
                    inp_loc.first.fill(code.strip())
                    log.info("已填入 AI 识别的字符串验证码（第 %d 次）", attempt)
                    return True
                except Exception as exc:  # noqa: BLE001
                    log.error("填入 AI 验证码失败：%s", exc)
            refresh = (getattr(config, "refresh_selector", "") or "").strip()
            if refresh and attempt < attempts:
                try:
                    _make_locator(page, refresh).first.click(timeout=3000)
                    page.wait_for_timeout(1000)
                except Exception as exc:  # noqa: BLE001
                    log.debug("点击换图失败：%s", exc)
        log.warning("AI 字符串验证码 %d 次均未识别出有效结果，转人工中转", attempts)

    return _solve_by_relay(page, img_loc, inp_loc, instruction)


def solve_text_captcha_if_present(
    page: Page,
    config,
    frame_selector: str = "",
    *,
    force_manual: bool = False,
) -> bool:
    """页面上没有字符串验证码时直接返回 True；有则识别并填入。"""
    pair = find_text_captcha(page, config, frame_selector)
    if pair is None:
        return True
    return solve_text_captcha(page, config, pair[0], pair[1], force_manual=force_manual)
