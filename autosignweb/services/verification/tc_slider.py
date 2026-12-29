"""腾讯防水墙 TCaptcha 滑块拼图处理器（tc_slider）。

来源：2026-12-20 实测 www.smzdm.com 风控弹窗（极验之后可能追加的第二种验证）。

DOM 结构（主页面 → iframe 内）：
  主页面:
    #tcaptcha_wrapper_transform_dy              弹窗外层容器（fixed 定位）
    iframe#tcaptcha_iframe_dy                   src=captcha.gtimg.com/static/template/drag_ele.*.html
    #t_mask                                      全屏灰色遮罩
  iframe 内:
    #tcOperation.tc-opera                        状态类：show-success / show-fail / show-error
    #tcImgArea                                   图区 340x243（截图给 AI）
    #slideBg                                     背景图（带缺口）
    .tc-fg-item                                  拼图块（约 61x61，方形）等
    .tc-slider-normal                            滑块手柄（约 66x35）
    .refreshButton / #RefreshButton              刷新按钮

解题流程：AI 视觉找"缺口"中心 → dx = 缺口中心x - 拼图块中心x
          → human_drag 拟人拖拽手柄 → 读 #tcOperation 状态类判定
"""
from __future__ import annotations

from pathlib import Path

from ...core.config import PROJECT_ROOT
from ...core.logger import get_logger
from ..ai_client import AIClient
from ..human_mouse import human_drag
from .base import BaseChallengeHandler
from .rate_limit import is_rate_limit_message, rate_limit_wait_seconds

log = get_logger()

DEFAULT_SLIDER_PROMPT = (
    "这是一张滑块拼图验证码截图（背景图 + 可拖动的拼图块）。\n"
    "图中通常有两个相似的形状：\n"
    "  A) 当前可拖动的拼图块：通常位于左侧，纹理与背景较接近、边缘有亮暗描边的多边形；\n"
    "  B) 目标缺口：背景上的暗色阴影凹陷多边形，拼图块要拖到这里才能通过。\n"
    "请返回 2 个坐标，顺序必须是：[A 拼图块中心, B 缺口中心]。\n"
    "如果只能分辨出 1 个，就只返回缺口中心。\n"
    "坐标使用整张截图的千分比：左上角 (0,0)，右下角 (1000,1000)，取整数。"
)


class TcSliderPuzzleHandler(BaseChallengeHandler):
    kind = "tc_slider"
    label = "腾讯滑块拼图验证码"

    IFRAME_SEL = "#tcaptcha_iframe_dy"
    IMG_AREA_SEL = "#tcImgArea"
    OPERATION_SEL = "#tcOperation"
    PIECE_SEL = ".tc-fg-item"
    HANDLE_SEL = ".tc-slider-normal"
    REFRESH_SELS = (".refreshButton", "#RefreshButton button", "#RefreshButton", ".tc-refresh-icon")

    # ---------- iframe 获取 ----------
    def _iframe_locator(self):
        return self.page.locator(self.IFRAME_SEL)

    def _slider_frame(self):
        """返回 TCaptcha 验证 iframe 的 Frame 对象；找不到返回 None。"""
        try:
            loc = self._iframe_locator()
            if loc.count() > 0:
                handle = loc.first.element_handle(timeout=1000)
                if handle is not None:
                    fr = handle.content_frame()
                    if fr is not None:
                        return fr
        except Exception:  # noqa: BLE001
            pass
        for fr in self.page.frames:
            if "captcha.gtimg.com" in fr.url and "drag_ele" in fr.url:
                return fr
        return None

    # ---------- 检测 ----------
    def detect(self) -> bool:
        try:
            loc = self._iframe_locator()
            if loc.count() > 0 and loc.first.is_visible(timeout=400):
                return True
        except Exception:  # noqa: BLE001
            pass
        return False

    # ---------- 求解 ----------
    def solve(self) -> bool:
        cfg = self.config
        attempts = max(1, min(6, cfg.ai_click_max_retries + 2))
        shot = PROJECT_ROOT / "data" / "tc_slider.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        ai = AIClient()
        prompt = (cfg.slider_prompt or "").strip() or DEFAULT_SLIDER_PROMPT
        rate_limit_streak = 0

        for attempt in range(1, attempts + 1):
            log.info("滑块拼图尝试 %d/%d", attempt, attempts)

            fr = self._slider_frame()
            if fr is None:
                log.warning("未找到 TCaptcha 验证 iframe")
                return self.detect() is False  # 已消失视为通过

            try:
                area = fr.locator(self.IMG_AREA_SEL).first
                area.wait_for(state="visible", timeout=5000)
                self.page.wait_for_timeout(1200)  # 等背景图/拼图块加载稳定
                area_box = area.bounding_box()
                if not area_box:
                    raise RuntimeError("图区不可见")
                area.screenshot(path=str(shot))
            except Exception as exc:  # noqa: BLE001
                log.error("滑块截图失败：%s", exc)
                self._refresh(fr)
                continue

            # 1) 拼图块 / 滑块手柄位置（DOM 实测）
            piece_box = self._piece_box(fr)
            handle_box = self._first_box(fr, self.HANDLE_SEL)
            if not piece_box or not handle_box:
                log.warning("未找到拼图块(%s)或滑块手柄(%s)", bool(piece_box), bool(handle_box))
                self._refresh(fr)
                continue
            piece_center_x = piece_box["x"] + piece_box["width"] / 2

            # 2) AI 定位：返回 [拼图块, 缺口] 两个坐标，用 DOM 拼图块位置交叉校验哪个是缺口
            clicks = ai.recognize_click_targets(shot, prompt, 2)
            if not clicks:
                log.warning("AI 未识别出滑块缺口，刷新重试")
                self._refresh(fr)
                continue

            def _to_page_x(c: dict) -> float:
                return area_box["x"] + (c["x"] / 1000.0) * area_box["width"]

            gap = None
            if len(clicks) >= 2:
                d0 = abs(_to_page_x(clicks[0]) - piece_center_x)
                d1 = abs(_to_page_x(clicks[1]) - piece_center_x)
                # 离 DOM 拼图块更近的那个是"拼图块" → 另一个才是缺口
                gap = clicks[1] if d0 < d1 else clicks[0]
            else:
                only = clicks[0]
                if abs(_to_page_x(only) - piece_center_x) < max(18.0, piece_box["width"] * 0.5):
                    log.warning("AI 返回的目标与拼图块位置重合（疑似把拼图块当缺口），刷新重试")
                    self._refresh(fr)
                    continue
                gap = only

            gap_page_x = _to_page_x(gap)
            dx = gap_page_x - piece_center_x
            max_dx = handle_box["width"] and (area_box["width"] * 0.92)
            log.info(
                "缺口x=%.1f 拼图块中心x=%.1f → 需拖动 dx=%.1f (label=%s)",
                gap_page_x, piece_center_x, dx, gap.get("label", ""),
            )
            if dx <= 2 or (max_dx and dx > max_dx + 40):
                log.warning("拖动距离异常（dx=%.1f），刷新重试", dx)
                self._refresh(fr)
                continue

            # 3) 拟人拖动滑块手柄
            hx = handle_box["x"] + handle_box["width"] / 2
            hy = handle_box["y"] + handle_box["height"] / 2
            human_drag(self.page, hx, hy, dx, humanize=cfg.click_humanize)

            # 4) 判定（轮询状态类）
            state = self._wait_state(fr, timeout_ms=4000)
            log.info("滑块验证后状态：%s", state)
            if state == "success" or not self.detect():
                log.info("滑块拼图验证通过")
                return True
            # 先检查返回文本中的限流提示（当前操作频繁），无论状态类是什么都优先处理
            rate_msg = self._rate_limit_message(fr)
            if rate_msg:
                if attempt >= attempts:
                    log.warning("TCaptcha 提示操作频繁（%s），已达最大重试次数 %d，停止",
                                rate_msg, attempts)
                    return False
                wait_s = rate_limit_wait_seconds(cfg, rate_limit_streak)
                rate_limit_streak += 1
                log.warning(
                    "TCaptcha 提示操作频繁（%s），等待 %d 秒（%.1f 分钟）后重试（下次 %d/%d）",
                    rate_msg, int(wait_s), wait_s / 60, attempt + 1, attempts,
                )
                self.page.wait_for_timeout(int(wait_s * 1000))
                self._refresh(fr)
                continue
            if state in ("fail", "error"):
                msg = self._state_message(fr)
                log.warning("滑块验证失败（%s：%s）", state, msg.replace("\n", " "))
                rate_limit_streak = 0
                self._refresh(fr)
                continue
            # 状态不明：验证可能未触发拖动，刷新重试
            log.warning("滑块验证状态未确认（%s），刷新重试", state or "none")
            self._refresh(fr)

        return False

    # ---------- 状态 / 刷新 ----------
    def _rate_limit_message(self, fr) -> str:
        """读取验证码 iframe/状态文本中的“当前操作频繁”类提示。"""
        msg = self._state_message(fr)
        if is_rate_limit_message(msg):
            return msg.replace("\n", " ")
        try:
            body = (fr.locator("body").inner_text(timeout=500) or "").strip()
        except Exception:  # noqa: BLE001
            return ""
        return " ".join(body.split())[:160] if is_rate_limit_message(body) else ""

    def _state_message(self, fr) -> str:
        try:
            return (fr.locator("#statusError").first.inner_text(timeout=500) or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def _state(self, fr) -> str:
        """读取 #tcOperation 状态类：success / fail / error / ''（进行中或未开始）。"""
        try:
            cls = fr.locator(self.OPERATION_SEL).first.evaluate("e => e.className || ''") or ""
            if "show-success" in cls:
                return "success"
            if "show-fail" in cls:
                return "fail"
            if "show-error" in cls or "show-http-error" in cls:
                return "error"
            return ""
        except Exception:  # noqa: BLE001
            return ""

    def _wait_state(self, fr, timeout_ms: int = 4000) -> str:
        loops = max(1, timeout_ms // 250)
        for _ in range(loops):
            self.page.wait_for_timeout(250)
            st = self._state(fr)
            if st in ("success", "fail", "error"):
                return st
            if not self.detect():
                return "success"
        return self._state(fr)

    def _refresh(self, fr) -> None:
        for sel in self.REFRESH_SELS:
            try:
                loc = fr.locator(sel).first
                if loc.count() == 0 or not loc.is_visible(timeout=500):
                    continue
                loc.click(timeout=2000)
                self.page.wait_for_timeout(1500)
                log.info("已刷新滑块验证码（%s）", sel)
                return
            except Exception as exc:  # noqa: BLE001
                log.debug("刷新滑块尝试失败 %s：%s", sel, exc)
        log.info("未找到滑块刷新按钮，等待自动重画")
        self.page.wait_for_timeout(2200)  # TCaptcha 失败后通常会自动换图

    # ---------- 元素 box ----------
    def _first_box(self, fr, selector: str):
        try:
            loc = fr.locator(selector).first
            if loc.count() == 0:
                return None
            b = loc.bounding_box()
            if b and b["width"] > 0 and b["height"] > 0:
                return b
        except Exception:  # noqa: BLE001
            pass
        return None

    def _piece_box(self, fr):
        """拼图块：.tc-fg-item 里取 30~120px 的方形块（排除整行遮罩条）。"""
        try:
            loc = fr.locator(self.PIECE_SEL)
            n = loc.count()
        except Exception:  # noqa: BLE001
            return None
        fallback = None
        for i in range(min(n, 8)):
            try:
                b = loc.nth(i).bounding_box()
            except Exception:  # noqa: BLE001
                continue
            if not b:
                continue
            w, h = b["width"], b["height"]
            if 30 <= w <= 120 and 30 <= h <= 120 and abs(w - h) <= 24:
                return b
            if fallback is None and 0 < w < 200 and 0 < h < 200:
                fallback = b
        return fallback
