"""AI 定位器：注入可交互元素标记 -> 截图 -> AI 判断 -> 返回对应元素。"""
from __future__ import annotations

from pathlib import Path

from playwright.sync_api import Locator, Page

from ..core.logger import get_logger
from ..services.ai_client import AIClient
from .base import BaseLocator

log = get_logger()

# 注入脚本：给可交互元素打上 data-ai-id 标记，并收集元信息
_MARK_SCRIPT = """
() => {
  const els = Array.from(document.querySelectorAll(
    'button, a, input[type=button], input[type=submit], [role=button], [onclick], .btn, [class*=btn]'
  )).filter(e => {
    const r = e.getBoundingClientRect();
    const s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  });
  const list = [];
  els.forEach((e, i) => {
    e.setAttribute('data-ai-id', String(i));
    const r = e.getBoundingClientRect();
    list.push({
      ai_id: i,
      tag: e.tagName.toLowerCase(),
      text: (e.innerText || e.value || e.getAttribute('aria-label') || '').trim().slice(0, 60),
      rect: {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)}
    });
  });
  return list;
}
"""


class AILocator(BaseLocator):
    def __init__(self, page: Page, ai_prompt: str, screenshot_dir: str | Path) -> None:
        super().__init__(page)
        self.ai_prompt = ai_prompt or "找到用于签到的按钮"
        self.screenshot_dir = Path(screenshot_dir)
        self.ai = AIClient()

    def locate(self, **kwargs) -> Locator | None:
        try:
            elements = self.page.evaluate(_MARK_SCRIPT)
            if not elements:
                log.warning("页面上没有可交互元素")
                return None

            self.screenshot_dir.mkdir(parents=True, exist_ok=True)
            shot = self.screenshot_dir / "ai_locate.png"
            self.page.screenshot(path=str(shot), full_page=False)

            result = self.ai.locate_element(shot, elements, self.ai_prompt)
            if not result.get("found"):
                log.warning("AI 未找到目标元素：%s", result.get("reason", ""))
                return None

            ai_id = int(result.get("ai_id", -1))
            if ai_id < 0 or ai_id >= len(elements):
                log.warning("AI 返回的 ai_id 越界：%s", ai_id)
                return None

            locate = self.page.locator(f'[data-ai-id="{ai_id}"]')
            log.info("AI 定位到元素 ai_id=%s：%s", ai_id, elements[ai_id].get("text"))
            return locate
        except Exception as exc:  # noqa: BLE001
            log.error("AI 定位失败：%s", exc)
            return None
