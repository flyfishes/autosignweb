"""吾爱破解 WAF 图文验证码（waf_text_verify.html）处理。

访问高频接口（如打卡签到）时，站点可能跳转到 `/waf_text_verify.html`：
  页面有 `input[name="captcha"]` 与验证码图片 `/waf_text_captcha`，
  表单 GET 提交 `/waf_text_verify.html?captcha=XXXX`，通过后跳回原地址。

处理方式：下载验证码原图 → AI 视觉识别文字 → 填写提交 → 校验是否离开 WAF 页。
"""
from __future__ import annotations

import re
import uuid

from playwright.sync_api import Page

from ...core.config import PROJECT_ROOT
from ...core.logger import get_logger
from ..ai_client import AIClient, ai_available

log = get_logger()

_WAF_PROMPT = (
    "请识别这张验证码图片中的字符（通常为 4 位字母或数字，忽略干扰线和噪点）。"
    '严格只输出 JSON：{"text": "识别结果"}'
)


def is_waf_text_page(page: Page) -> bool:
    """当前页面是否为 WAF 图文验证页。"""
    try:
        if "waf_text_verify" in (page.url or ""):
            return True
        if page.locator('input[name="captcha"]').count() > 0 and page.locator("#Image1").count() > 0:
            return True
    except Exception:  # noqa: BLE001
        return False
    return False


def _clean_text(text: str) -> str:
    text = (text or "").strip().strip("\"'`")
    text = re.sub(r"\s+", "", text)
    # 只保留字母数字（站点验证码为字母数字混合）
    text = re.sub(r"[^0-9A-Za-z]", "", text)
    return text[:8]


def solve_waf_text(page: Page, *, max_attempts: int = 3) -> bool:
    """如当前在 WAF 图文验证页则尝试 AI 识别并提交；返回是否已通过（或无需处理）。"""
    if not is_waf_text_page(page):
        return True
    if not ai_available():
        log.warning("WAF 图文验证需要 AI 视觉识别，但 AI_API_KEY 未配置")
        return False

    ai = AIClient()
    for attempt in range(1, max_attempts + 1):
        if not is_waf_text_page(page):
            return True
        try:
            page.wait_for_timeout(800)
            img_loc = page.locator("#Image1").first
            src = img_loc.get_attribute("src") or "/waf_text_captcha"
            if src.startswith("/"):
                from urllib.parse import urljoin

                src = urljoin(page.url, src)
            resp = page.context.request.get(src)
            if not resp.ok:
                log.warning("WAF 验证码图片获取失败：HTTP %s（第 %d/%d 次）", resp.status, attempt, max_attempts)
                page.wait_for_timeout(1200)
                continue
            img_path = PROJECT_ROOT / "data" / f"_waf_captcha_{uuid.uuid4().hex[:8]}.jpg"
            img_path.parent.mkdir(parents=True, exist_ok=True)
            img_path.write_bytes(resp.body())
            try:
                raw = ai.recognize_captcha(img_path, _WAF_PROMPT)
            finally:
                try:
                    img_path.unlink(missing_ok=True)
                except Exception:  # noqa: BLE001
                    pass
            text = _clean_text(raw)
            log.info("WAF 图文验证第 %d/%d 次：AI 识别=%r", attempt, max_attempts, text)
            if not text:
                log.warning("WAF 图文验证码识别为空，重试")
                page.wait_for_timeout(1200)
                continue
            page.fill('input[name="captcha"]', text)
            try:
                with page.expect_navigation(timeout=15000):
                    page.click('input[type="submit"], button[type="submit"]')
            except Exception:  # noqa: BLE001
                # 可能异步/无整页导航，继续等待后检查
                pass
            page.wait_for_timeout(1800)
            if not is_waf_text_page(page):
                log.info("WAF 图文验证通过（AI 识别=%s）", text)
                return True
            log.warning("WAF 图文验证第 %d/%d 次未通过，重试", attempt, max_attempts)
        except Exception as exc:  # noqa: BLE001
            log.warning("WAF 图文验证第 %d/%d 次异常：%s", attempt, max_attempts, exc)
            page.wait_for_timeout(1200)
    log.error("WAF 图文验证累计 %d 次均未通过", max_attempts)
    return False
