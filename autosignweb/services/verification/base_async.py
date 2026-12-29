"""异步版验证码处理器抽象基类（仅用于 async 版本，不影响同步统一 solve 体系）。"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Callable, ClassVar

from playwright.async_api import FrameLocator, Locator, Page

from ...core.logger import get_logger
from ...core.models import CaptchaConfig

log = get_logger()


class BaseChallengeHandlerAsync(ABC):
    """单个异步验证码处理器。"""

    kind: ClassVar[str] = ""
    label: ClassVar[str] = ""
    category: ClassVar[str] = "ai"

    def __init__(
        self,
        page: Page,
        config: CaptchaConfig,
        frame_selector: str = "",
        is_logged_in: Callable[[], bool] | None = None,
    ) -> None:
        self.page = page
        self.config = config
        self.frame_selector = (frame_selector or "").strip()
        self.is_logged_in = is_logged_in
        self.orchestrator = None
        self._frame_cache: FrameLocator | None = None

    # ---------- iframe / locator 公共助手 ----------
    def _frame(self) -> FrameLocator | None:
        """按 frame_selector 返回 FrameLocator（支持多层 ">>" 嵌套）；未配置返回 None。"""
        if not self.frame_selector:
            return None
        if self._frame_cache is not None:
            return self._frame_cache
        fl: FrameLocator | None = None
        for part in self.frame_selector.split(">>"):
            part = part.strip()
            if not part:
                continue
            fl = self.page.frame_locator(part) if fl is None else fl.frame_locator(part)
        self._frame_cache = fl
        return fl

    def _locator(self, selector: str, *, in_frame: bool | None = None) -> Locator:
        """统一 locator 解析（返回异步 Locator；实际动作需要 await）。"""
        if in_frame is None:
            in_frame = bool(self.frame_selector)
        if in_frame:
            fl = self._frame()
            if fl is not None:
                return fl.locator(selector)
        return self.page.locator(selector)

    @staticmethod
    async def visible(loc: Locator, timeout_ms: int = 500) -> bool:
        try:
            return (await loc.count()) > 0 and await loc.first.is_visible(timeout=timeout_ms)
        except Exception:  # noqa: BLE001
            return False

    def bind_orchestrator(self, orchestrator) -> None:
        self.orchestrator = orchestrator

    def other_handler_detected(self) -> bool:
        orch = self.orchestrator
        if orch is None or not hasattr(orch, "detect_other"):
            return False
        try:
            return orch.detect_other(self) is not None
        except Exception as exc:  # noqa: BLE001
            log.debug("探测其它验证类型异常：%s", exc)
            return False

    def _logged_in(self) -> bool:
        if self.is_logged_in is None:
            return False
        try:
            return bool(self.is_logged_in())
        except Exception:  # noqa: BLE001
            return False

    # ---------- 子类必须实现 ----------
    @abstractmethod
    async def detect(self) -> bool:
        """当前页面上是否出现本类验证。"""

    @abstractmethod
    async def solve(self, *args, **kwargs) -> bool:
        """尝试通过本类验证（异步）。"""
