"""验证码处理器抽象基类：可扩展的多类型人机验证框架。

扩展方式：
  1. 继承 BaseChallengeHandler，实现 detect()（当前页面是否有本类验证）与
     solve()（尝试通过，返回 True 表示已解决/验证已消失）
  2. 在 verification/registry.py 的 HANDLERS 中注册
  3. 配置 `captcha.challenge_types` 可指定启用顺序，`strategy: auto` 启用多类型编排
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Callable, ClassVar

from playwright.sync_api import FrameLocator, Locator, Page

from ...core.logger import get_logger
from ...core.models import CaptchaConfig

log = get_logger()


class BaseChallengeHandler(ABC):
    """单个验证码类型处理器。"""

    kind: ClassVar[str] = ""        # 唯一标识（配置 challenge_types 用）
    label: ClassVar[str] = ""       # 中文名（日志展示）
    category: ClassVar[str] = "ai"  # 验证类别：ai=AI 识别处理器；manual=人工中转处理器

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
        self.orchestrator = None   # 由 ChallengeOrchestrator 绑定；用于探测串联出现的其它验证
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
        """统一 locator 解析。

        in_frame=None → 配置了 frame_selector 则在登录 iframe 内，否则主 frame
        in_frame=True / False → 强制指定
        """
        if in_frame is None:
            in_frame = bool(self.frame_selector)
        if in_frame:
            fl = self._frame()
            if fl is not None:
                return fl.locator(selector)
        return self.page.locator(selector)

    @staticmethod
    def visible(loc: Locator, timeout_ms: int = 500) -> bool:
        try:
            return loc.count() > 0 and loc.first.is_visible(timeout=timeout_ms)
        except Exception:  # noqa: BLE001
            return False

    def bind_orchestrator(self, orchestrator) -> None:
        """由编排器注入，便于处理器判断页面上是否又出现了其它类型验证。"""
        self.orchestrator = orchestrator

    def other_handler_detected(self) -> bool:
        """编排器中是否有除自己之外的处理器检测到当前验证。"""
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
    def detect(self) -> bool:
        """当前页面上是否出现本类验证（只看可见元素，不抛异常）。"""

    @abstractmethod
    def solve(self) -> bool:
        """尝试通过本类验证。True=验证已通过/已验证消失；False=本轮失败。"""
