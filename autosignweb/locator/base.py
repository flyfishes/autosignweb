"""元素定位器抽象基类。"""
from __future__ import annotations

from abc import ABC, abstractmethod

from playwright.sync_api import Page


class BaseLocator(ABC):
    """统一返回 Playwright Locator；由调用方决定是否 click。"""

    def __init__(self, page: Page) -> None:
        self.page = page

    @abstractmethod
    def locate(self, **kwargs):
        """返回 playwright.sync_api.Locator 或 None。"""
        raise NotImplementedError
