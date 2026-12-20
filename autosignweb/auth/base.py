"""登录策略抽象基类 + 登录状态判定 + iframe locator 解析层。"""
from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path

from playwright.sync_api import FrameLocator, Locator, Page

from ..core.config import env, get_settings, resolve_path
from ..core.logger import get_logger
from ..core.models import LoginAction, LoginConfig, LoginField

log = get_logger()


class LoginConfigError(ValueError):
    """登录配置不满足所选登录方式（如 auto 无可用方式、缺少账号/密码）。"""


def resolve_field_value(field: LoginField) -> str:
    """按 value_env 优先、value 兜底解析登录字段值（不打印明文）。"""
    if field.value_env:
        value = env(field.value_env, "")
        if value:
            return value
    return field.value or ""


def mask_value(value: str) -> str:
    """日志脱敏：邮箱/手机号/账号只保留可辨识片段。"""
    value = (value or "").strip()
    if not value:
        return "(空)"
    if "@" in value:
        name, _, domain = value.partition("@")
        prefix = name[:2] if len(name) > 2 else ""
        return f"{prefix}***@{domain}"
    if len(value) <= 4:
        return "***"
    if value.isdigit():
        return f"{value[:3]}****{value[-2:]}"
    return f"{value[:2]}***{value[-2:]}"


class BaseLogin(ABC):
    def __init__(self, page: Page, config: LoginConfig, cookie_file: str = "") -> None:
        self.page = page
        self.config = config
        self.cookie_file = cookie_file
        self._frame_cache: FrameLocator | None = None

    def cookie_file_path(self) -> Path | None:
        """任务 cookie 文件路径（未配置返回 None）。"""
        if not self.cookie_file:
            return None
        base = resolve_path(get_settings().paths.get("cookies_dir", "cookies"))
        path = Path(self.cookie_file)
        return path if path.is_absolute() else base / path

    def _field_value(self, index: int) -> str:
        """读取 login.fields 指定索引的实际值（已解析 value_env）。"""
        if 0 <= index < len(self.config.fields):
            return resolve_field_value(self.config.fields[index]).strip()
        return ""

    # ---------- iframe locator 解析 ----------
    def _frame(self) -> FrameLocator | None:
        """按 frame_selector 返回 FrameLocator；未配置返回 None（主 frame）。

        支持多层嵌套："iframe#a >> iframe#b"。
        """
        selector = (self.config.frame_selector or "").strip()
        if not selector:
            return None
        if self._frame_cache is not None:
            return self._frame_cache
        fl: FrameLocator | None = None
        for part in selector.split(">>"):
            part = part.strip()
            if not part:
                continue
            fl = self.page.frame_locator(part) if fl is None else fl.frame_locator(part)
        self._frame_cache = fl
        return fl

    def _locator(self, selector: str, *, in_frame: bool | None = None) -> Locator:
        """统一 locator 解析。

        in_frame=None → 若配置了 frame_selector 则在 frame 内，否则主 frame
        in_frame=True  → 强制 frame 内
        in_frame=False → 强制主 frame
        """
        if in_frame is None:
            in_frame = bool(self.config.frame_selector)
        if in_frame:
            fl = self._frame()
            if fl is not None:
                return fl.locator(selector)
        return self.page.locator(selector)

    def is_logged_in(self) -> bool:
        """命中任一条件即认为已登录。判定默认在主 frame。"""
        c = self.config
        timeout = 3000
        # 登录判定默认在主 frame（登录后 iframe 通常销毁、跳回主站）
        in_frame = bool(c.check_in_frame)

        if c.check_url_contains and c.check_url_contains in self.page.url:
            return True
        if c.check_selector:
            try:
                if self._locator(c.check_selector, in_frame=in_frame).first.is_visible(timeout=timeout):
                    return True
            except Exception:  # noqa: BLE001
                pass
        if c.check_text_contains:
            try:
                if in_frame:
                    # frame 内用 get_by_text 的等价：locator text=
                    loc = self._locator(f"text={c.check_text_contains}", in_frame=True)
                else:
                    loc = self.page.get_by_text(c.check_text_contains)
                # 必须命中"可见"的文本才算登录；DOM 里隐藏的文案（如未登录时
                # 预置的下拉"退出登录"）不能作为登录态依据，否则会误判。
                for i in range(min(loc.count(), 5)):
                    try:
                        if loc.nth(i).is_visible(timeout=500):
                            return True
                    except Exception:  # noqa: BLE001
                        continue
            except Exception:  # noqa: BLE001
                pass
        return False

    @abstractmethod
    def do_login(self) -> bool:
        """执行登录，返回是否成功。"""
        raise NotImplementedError

    def _run_pre_actions(self, actions: list[LoginAction] | None = None) -> None:
        """执行前置动作（切 tab、勾协议等），可传入动作列表或默认使用 pre_actions。"""
        for act in (self.config.pre_actions if actions is None else actions):
            try:
                loc = self._locator(act.selector).first
                if act.action == "check":
                    # 复选框/标签：未选中时才点击，避免误取消
                    checked = False
                    tag = loc.evaluate("e => e.tagName")
                    if tag == "INPUT":
                        checked = loc.is_checked()
                    else:
                        cls = loc.get_attribute("class") or ""
                        checked = "checked" in cls or "is-checked" in cls or "active" in cls
                    if not checked:
                        loc.click(timeout=5000)
                        log.info("已勾选：%s", act.selector)
                else:
                    loc.click(timeout=5000)
                    log.info("已执行前置点击：%s", act.selector)
            except Exception as exc:  # noqa: BLE001
                if act.optional:
                    log.warning("可选前置动作失败 %s：%s", act.selector, exc)
                else:
                    log.error("前置动作失败 %s：%s", act.selector, exc)

    def _run_method_pre_actions(self, method_actions: list[LoginAction] | None = None) -> None:
        """按登录方式执行前置动作：方式专用动作先执行，再执行公共 pre_actions。"""
        acts = list(method_actions or []) + list(self.config.pre_actions)
        self._run_pre_actions(acts)

    def _fill_fields(self) -> None:
        for field in self.config.fields:
            value = resolve_field_value(field)
            if not value:
                log.warning(
                    "字段 %s 的值为空（env=%s）", field.selector, field.value_env or "未配置"
                )
                continue
            try:
                self._locator(field.selector).first.fill(value, timeout=5000)
            except Exception as exc:  # noqa: BLE001
                log.error("填写字段失败 %s：%s", field.selector, exc)

    def _submit(self) -> None:
        if not self.config.submit:
            return
        try:
            loc = self._locator(self.config.submit.selector).first
            if self.config.submit.action == "press_enter":
                loc.press("Enter", timeout=5000)
            else:
                loc.click(timeout=5000)
        except Exception as exc:  # noqa: BLE001
            log.error("提交登录失败：%s", exc)

    def _wait_after(self) -> None:
        self.page.wait_for_timeout(self.config.wait_after_ms)
