"""选择器定位器：CSS / XPath / 文本 / 角色。"""
from __future__ import annotations

from playwright.sync_api import Locator, Page

from ..core.logger import get_logger
from .base import BaseLocator

log = get_logger()


class SelectorLocator(BaseLocator):
    def __init__(self, page: Page, selector_type: str, value: str, index: int = 0) -> None:
        super().__init__(page)
        self.selector_type = selector_type
        self.value = value
        self.index = index

    def locate(self, **kwargs) -> Locator | None:
        if not self.value:
            log.warning("定位器 value 为空")
            return None
        try:
            locator = self._build()
            if locator is None or locator.count() == 0:
                log.warning("未找到元素：%s=%s", self.selector_type, self.value)
                return None
            return locator.nth(self.index)
        except Exception as exc:  # noqa: BLE001
            log.error("选择器定位失败：%s", exc)
            return None

    def _build(self) -> Locator | None:
        t = self.selector_type.lower()
        if t == "css":
            return self.page.locator(self.value)
        if t == "xpath":
            v = self.value if self.value.startswith(("//", "..")) else "//" + self.value
            return self.page.locator(f"xpath={v}")
        if t == "text":
            return self.page.get_by_text(self.value)
        if t == "role":
            # 支持 "button:签到" 形式，冒号前为 role，后为 name
            if ":" in self.value:
                role, name = self.value.split(":", 1)
                return self.page.get_by_role(role.strip(), name=name.strip())
            return self.page.get_by_role(self.value)
        log.warning("未知选择器类型：%s", self.selector_type)
        return None
