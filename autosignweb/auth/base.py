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
                    checked = self._is_checked(loc)
                    if not checked:
                        if not self._click_check_and_verify(loc, act.selector):
                            if act.optional:
                                log.warning("可选勾选动作未生效：%s", act.selector)
                            else:
                                log.error("勾选动作未生效：%s", act.selector)
                    else:
                        log.info("已处于勾选状态，跳过：%s", act.selector)
                else:
                    loc.click(timeout=5000)
                    log.info("已执行前置点击：%s", act.selector)
            except Exception as exc:  # noqa: BLE001
                if act.optional:
                    log.warning("可选前置动作失败 %s：%s", act.selector, exc)
                else:
                    log.error("前置动作失败 %s：%s", act.selector, exc)

    def _click_check_and_verify(self, loc, selector: str, retries: int = 2) -> bool:
        """点击勾选控件并在点击后复查状态，避免“日志显示成功但实际未勾选”。"""
        for attempt in range(1, max(1, retries) + 1):
            try:
                loc.click(timeout=5000)
            except Exception as exc:  # noqa: BLE001
                log.warning("勾选点击失败（第 %d/%d 次）%s：%s", attempt, retries, selector, exc)
                return False
            # 部分站点为异步渲染/校验，短轮询确认状态真正变为已勾选
            for _ in range(4):
                try:
                    self.page.wait_for_timeout(300)
                    if self._is_checked(loc):
                        log.info("已勾选并确认：%s", selector)
                        return True
                except Exception:  # noqa: BLE001
                    pass
            log.warning("点击后仍未检测到勾选状态（第 %d/%d 次）：%s",
                        attempt, retries, selector)
        return False

    def _is_checked(self, loc) -> bool:
        """判断复选框/自定义勾选控件是否已选中。

        兼容：原生 input、aria-checked / data-state、label/span 上的 checked 类，
        以及用子元素 SVG 图标表示勾选状态的自定义控件（如 smzdm 的用户协议）。
        自定义 SVG 通过图标填充/描边颜色判断：灰色描边或白色填充视为未勾选，
        彩色/深色填充或描边视为已勾选，避免切换登录模式后重复点击把勾选取消。
        """
        try:
            tag = loc.evaluate("e => e.tagName")
        except Exception:  # noqa: BLE001
            return False
        if tag == "INPUT":
            try:
                return bool(loc.is_checked())
            except Exception:  # noqa: BLE001
                return False
        try:
            state = loc.evaluate(
                """(e) => {
                    const aria = (e.getAttribute('aria-checked') || '').toLowerCase();
                    if (aria === 'true') return true;
                    if (aria === 'false') return false;
                    const dataState = (
                        e.getAttribute('data-state') || e.getAttribute('data-checked') || ''
                    ).toLowerCase();
                    if (['checked', 'true', 'on'].includes(dataState)) return true;
                    if (['unchecked', 'false', 'off'].includes(dataState)) return false;
                    const inp = e.querySelector('input[type="checkbox"], input[type="radio"]');
                    if (inp) return !!inp.checked;
                    const childMark = e.querySelector(
                        '.checked, .is-checked, .active, .selected, ' +
                        '.ant-checkbox-checked, .el-checkbox.is-checked'
                    );
                    if (childMark) return true;
                    const rawCls = e.className && e.className.baseVal !== undefined
                        ? e.className.baseVal : (e.className || '');
                    const cls = String(rawCls || '') + ' ' + (e.getAttribute('class') || '');
                    if (/(^|[\\s_-])(checked|is-checked|active|selected)([\\s_-]|$)/i.test(cls)) {
                        return true;
                    }
                    // 自定义 SVG 勾选图标：默认未选中图标通常是白底/灰描边；
                    // 选中后为彩色/深色填充或描边。
                    const graphics = e.querySelectorAll(
                        'svg path, svg circle, svg rect, svg polyline, svg polygon, svg line'
                    );
                    for (const g of graphics) {
                        const fillAttr = String(g.getAttribute('fill') || '').toLowerCase();
                        const strokeAttr = String(g.getAttribute('stroke') || '').toLowerCase();
                        if (fillAttr.includes('url(') || strokeAttr.includes('url(')) {
                            return true;
                        }
                        const cs = getComputedStyle(g);
                        const fill = String(cs.fill || '').toLowerCase();
                        const stroke = String(cs.stroke || '').toLowerCase();
                        const filled = fill && fill !== 'none' && fill !== 'transparent' &&
                            fill !== 'white' && fill !== 'rgb(255, 255, 255)' &&
                            fill !== 'rgba(0, 0, 0, 0)';
                        const stroked = stroke && stroke !== 'none' && stroke !== 'transparent' &&
                            stroke !== 'rgb(255, 255, 255)' &&
                            stroke !== 'rgba(0, 0, 0, 0)' &&
                            stroke !== 'rgb(204, 204, 204)' &&
                            stroke !== 'rgb(221, 221, 221)';
                        if (filled || stroked) return true;
                    }
                    return false;
                }"""
            )
            return bool(state)
        except Exception as exc:  # noqa: BLE001
            log.debug("判断勾选状态失败：%s", exc)
            return False

    def _run_method_pre_actions(self, method_actions: list[LoginAction] | None = None) -> None:
        """按登录方式执行前置动作：方式专用动作先执行（可能切换登录模式），
        等待页面重渲染后重新判断/执行一遍公共 pre_actions，确保切换后的状态正确。
        """
        acts = list(method_actions or [])
        if acts:
            # 方式专用动作通常用于切换登录模式/tab，可能触发登录表单异步重渲染
            self._run_pre_actions(acts)
            try:
                self.page.wait_for_timeout(400)
            except Exception:  # noqa: BLE001
                pass
        # 每次切换登录模式后都重新判断勾选/按钮状态并执行公共前置动作
        self._run_pre_actions(self.config.pre_actions)
        # 切换模式后部分站点会更晚才重置勾选/协议状态；对公共 check 动作再复查一遍
        check_actions = [a for a in self.config.pre_actions if a.action == "check"]
        if acts and check_actions:
            try:
                self.page.wait_for_timeout(350)
            except Exception:  # noqa: BLE001
                pass
            self._run_pre_actions(check_actions)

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
