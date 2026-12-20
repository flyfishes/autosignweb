"""hCaptcha 验证处理器（hcaptcha / hcaptcha_manual）。

52pojie 登录页动态人机验证链（实测 2026-12-20）：
  .recaptcha-container
    button.gkdbtn（「点击验证」）→ 站点按后端返回渲染 reCAPTCHA / hCaptcha / Turnstile 之一：
      .cf-turnstile  Turnstile：本环境常报 600010（challenge-platform /pat 401），
                     error-callback 上报后后端改发 hCaptcha（用户看到的“触发2次验证”）
      .h-captcha     hCaptcha：iframe#frame=checkbox（I am human）→ 点 #checkbox
                     → iframe#frame=challenge（题目如「Click the FOUR matching shapes」
                       「Drag the letter to the place where it fits」）
                     → 通过后写 textarea[name^=h-captcha-response]
                     → 站点调 plugin.php?id=cdc_recaptcha:api 校验 → 显示 check_right.gif

HCaptchaHandler（AI 阶段）：驱动到挑战 → 截挑战区域 → AI 识别坐标（点击/拖动）
  → 执行 → 点 Verify → 等 token / check_right.gif。
HCaptchaManualHandler（人工阶段）：同上驱动，挑战区域截图叠加棋盘格 → 中转站推给人工
  → 按回填坐标点击/拖动 → 点 Verify → 等通过；未通过自动重截重发（最多 grid.max_attempts 次）。
"""
from __future__ import annotations

import re
import time
import uuid
from pathlib import Path

from ...core.config import PROJECT_ROOT
from ...core.logger import get_logger
from ..ai_client import AIClient
from ..human_mouse import human_click, human_drag_to
from ..manual_grid import (
    default_instruction,
    draw_chess_grid,
    parse_drag_pairs,
    parse_grid_answer,
)
from ..notify import notify_manual_verification
from ..relay import build_relay_link, get_hub
from .base import BaseChallengeHandler

log = get_logger()

_INSTR_HINTS = ("click ", "select ", "drag ", "choose ", "find ")


def _has_instruction(text: str) -> bool:
    low = f" {(text or '').lower()} "
    return any(h in low for h in _INSTR_HINTS)


class _HCaptchaFlow(BaseChallengeHandler):
    """52pojie 动态验证链公共流程（Turnstile 降级 → hCaptcha 复选框 → 挑战）。"""

    # ---------- 状态判定 ----------
    def _cfg(self):
        return self.config.hcaptcha

    def _passed(self) -> bool:
        """是否已通过：站点成功图标可见 / 已登录 / h-captcha-response 已写入。"""
        sel = (
            self._cfg().success_selector
            if hasattr(self._cfg(), "success_selector")
            else ""
        ) or (self.config.cloudflare.success_selector or "").strip()
        if sel:
            try:
                if self.visible(self._locator(sel), timeout_ms=300):
                    return True
            except Exception:  # noqa: BLE001
                pass
        if self._logged_in():
            return True
        try:
            tok = self._locator('textarea[name^="h-captcha-response"]').first.input_value(timeout=350)
            if (tok or "").strip():
                return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def _challenge_frame(self):
        for f in self.page.frames:
            if "hcaptcha.com" in (f.url or "") and "frame=challenge" in f.url:
                return f
        return None

    def _checkbox_frame(self):
        for f in self.page.frames:
            if "hcaptcha.com" in (f.url or "") and "frame=checkbox" in f.url:
                return f
        return None

    def _hcaptcha_present(self) -> bool:
        if self._challenge_frame() is not None or self._checkbox_frame() is not None:
            return True
        for sel in (".h-captcha", 'iframe[src*="hcaptcha.com"]'):
            try:
                if self.visible(self._locator(sel), timeout_ms=250):
                    return True
            except Exception:  # noqa: BLE001
                pass
        return False

    def _widget_present(self) -> bool:
        for sel in (".h-captcha", ".cf-turnstile", ".g-recaptcha"):
            try:
                if self.visible(self._locator(sel), timeout_ms=150):
                    return True
            except Exception:  # noqa: BLE001
                pass
        return self._hcaptcha_present()

    def _container_visible(self) -> bool:
        sel = (
            self._cfg().container_selector
            or self.config.cloudflare.container_selector
            or ".recaptcha-container"
        ).strip()
        try:
            return bool(sel) and self.visible(self._locator(sel), timeout_ms=250)
        except Exception:  # noqa: BLE001
            return False

    # ---------- 挑战信息 ----------
    def _challenge_text(self) -> str:
        """返回可见 challenge 的题目文本；无题目（仅错误/加载态）返回空串。"""
        fr = self._challenge_frame()
        if fr is None or self._frame_box(fr) is None:
            return ""
        try:
            text = " ".join((fr.locator("body").inner_text(timeout=600) or "").split())
        except Exception:  # noqa: BLE001
            return ""
        return text if _has_instruction(text) else ""

    @staticmethod
    def _instruction(text: str) -> str:
        """从 challenge 文本中取题目行（如 Click the FOUR matching shapes）。"""
        parts = [p.strip() for p in re.split(r"[|\n]", text or "") if p.strip()]
        for p in parts:
            if _has_instruction(p):
                return p
        return parts[0] if parts else ""

    @staticmethod
    def _frame_box(frame) -> dict | None:
        try:
            box = frame.frame_element().bounding_box()
        except Exception:  # noqa: BLE001
            return None
        if not box or box["width"] <= 0 or box["height"] <= 0:
            return None
        if box["y"] < -1000 or box["x"] < -1000:
            return None
        return box

    def _capture_challenge(self, name: str) -> tuple[Path, dict] | None:
        fr = self._challenge_frame()
        box = self._frame_box(fr) if fr is not None else None
        if fr is None or box is None:
            return None
        clip = {
            "x": max(0.0, box["x"]),
            "y": max(0.0, box["y"]),
            "width": max(1.0, box["width"]),
            "height": max(1.0, box["height"]),
        }
        path = PROJECT_ROOT / "data" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        self.page.screenshot(path=str(path), clip=clip)
        return path, box

    # ---------- 驱动流程 ----------
    def _click_entry(self) -> bool:
        sel = (self.config.cloudflare.click_selector or "button.gkdbtn").strip()
        try:
            loc = self._locator(sel).first
            if loc.count() and loc.is_visible(timeout=400):
                loc.click(timeout=3000)
                return True
        except Exception as exc:  # noqa: BLE001
            log.debug("点击入口按钮 %s 失败：%s", sel, exc)
        return False

    def _click_hcaptcha_checkbox(self) -> bool:
        fr = self._checkbox_frame()
        if fr is None:
            return False
        try:
            cb = fr.locator(self._cfg().checkbox_selector or "#checkbox")
            if cb.count() and cb.first.is_visible(timeout=600):
                cb.first.click(timeout=3000)
                return True
        except Exception as exc:  # noqa: BLE001
            log.debug("点击 hCaptcha 复选框失败：%s", exc)
        return False

    def _click_turnstile_checkbox(self) -> bool:
        for f in self.page.frames:
            if "challenges.cloudflare.com" not in (f.url or ""):
                continue
            box = self._frame_box(f)
            if box:
                human_click(
                    self.page,
                    box["x"] + 45,
                    box["y"] + box["height"] / 2,
                    humanize=self.config.click_humanize,
                )
                return True
        return False

    def _drive_to_challenge(self, timeout: float) -> tuple[bool, str]:
        """从「点击验证」一路驱动到 hCaptcha 挑战出现。

        返回 (entered, text)：entered=True 表示出现可见挑战或已通过（用 _passed 区分）。
        Turnstile 报错时站点会自动降级 hCaptcha：先等几秒，仍未降级再尝试点 Turnstile 复选框。
        """
        deadline = time.time() + max(2.0, float(timeout))
        clicked_entry = False
        clicked_cb = False
        clicked_turnstile = False
        start = time.time()
        while time.time() < deadline:
            if self._passed():
                return True, ""
            text = self._challenge_text()
            if text:
                return True, text
            # 1) 入口按钮可见（尚未点击）→ 点「点击验证」
            if not clicked_entry:
                if self._click_entry():
                    clicked_entry = True
                    log.info("已点击「点击验证」按钮（%s）", self.config.cloudflare.click_selector)
                    self.page.wait_for_timeout(500)
                    continue
            # 2) hCaptcha 复选框出现 → 勾选
            if self._checkbox_frame() is not None and not clicked_cb:
                if self._click_hcaptcha_checkbox():
                    clicked_cb = True
                    log.info("已点击 hCaptcha 复选框")
                continue
            # 3) Turnstile 兜底：等待几秒仍无 hCaptcha 降级，再点其复选框
            if (
                not self._hcaptcha_present()
                and not clicked_turnstile
                and (time.time() - start) > 4.0
            ):
                if self._click_turnstile_checkbox():
                    clicked_turnstile = True
                    log.info("已点击 Turnstile 复选框（等待放行或降级 hCaptcha）")
            self.page.wait_for_timeout(400)
        return False, ""

    def _submit_challenge(self, frame) -> bool:
        try:
            sub = frame.locator(".button-submit")
            if sub.count() and sub.first.is_visible(timeout=400):
                sub.first.click(timeout=2000)
                log.info("已点击 hCaptcha Verify 提交")
                return True
        except Exception as exc:  # noqa: BLE001
            log.debug("点击 hCaptcha Verify 失败：%s", exc)
        return False

    def _wait_passed(self, timeout: float) -> bool:
        deadline = time.time() + max(1.0, float(timeout))
        while time.time() < deadline:
            if self._passed():
                return True
            self.page.wait_for_timeout(400)
        return self._passed()


class HCaptchaHandler(_HCaptchaFlow):
    """hCaptcha AI 验证（AI 阶段）：AI 识别挑战坐标并点击/拖动。"""

    kind = "hcaptcha"
    label = "hCaptcha 验证（AI）"
    category = "ai"

    def detect(self) -> bool:
        if self._passed():
            return False
        # 仅在实际出现 hCaptcha 组件/iframe 时接管：入口态与 Turnstile 滞留态由
        # CloudflareClickHandler 驱动并移交，避免两者互相交接形成空转循环。
        return self._hcaptcha_present()

    def solve(self) -> bool:
        cfg = self.config
        hc = cfg.hcaptcha
        attempts = max(1, int(hc.max_attempts or 2))
        timeout = max(8, int(hc.timeout or 20))
        for attempt in range(1, attempts + 1):
            if self._passed():
                log.info("hCaptcha 验证已通过")
                return True
            log.info("hCaptcha AI 验证第 %d/%d 次", attempt, attempts)
            entered, text = self._drive_to_challenge(timeout)
            if self._passed():
                log.info("hCaptcha 期间验证已通过（Turnstile 放行或无需挑战）")
                return True
            if not entered:
                log.warning("hCaptcha AI 第 %d/%d 次未进入挑战（超时）", attempt, attempts)
                continue
            fr = self._challenge_frame()
            captured = self._capture_challenge("hcaptcha_challenge.png")
            if fr is None or captured is None:
                log.warning("hCaptcha AI 第 %d/%d 次挑战截图失败", attempt, attempts)
                continue
            shot, box = captured
            instr = self._instruction(text)
            pts = self._ai_points(shot, instr)
            if not pts:
                log.warning("hCaptcha AI 未识别出坐标（题目：%s）", instr[:60] or "未知")
                continue
            self._apply_points(pts, box, instr)
            self._submit_challenge(fr)
            if self._wait_passed(timeout):
                log.info("hCaptcha AI 验证通过（第 %d/%d 次）", attempt, attempts)
                return True
            log.warning("hCaptcha AI 第 %d/%d 次未通过", attempt, attempts)
        return self._passed()

    # ---------- AI 识别与执行 ----------
    def _ai_points(self, shot: Path, instr: str) -> list[dict]:
        ai = AIClient()
        low = instr.lower()
        if "drag" in low:
            prompt = (
                f"这是 hCaptcha 拖动验证码，页面指令：{instr}。"
                "图中有一个待拖动的字母（或可拖动手柄）和一个它应放入的缺口。"
                "请严格返回 2 个坐标：先返回待拖动字母/手柄的中心，再返回目标缺口中心。"
            )
            return ai.recognize_click_targets(shot, prompt, expect_count=2)
        count = 0
        for word, num in (("four", 4), ("three", 3), ("five", 5), ("two", 2), ("one", 1)):
            if word in low:
                count = num
                break
        prompt = (
            f"这是 hCaptcha 图片点选验证码，页面指令：{instr}。"
            "请按指令找出所有需要点击的目标，返回每个目标的中心点坐标。"
        )
        return ai.recognize_click_targets(shot, prompt, expect_count=count)

    def _apply_points(self, pts: list[dict], box: dict, instr: str) -> None:
        humanize = self.config.click_humanize
        if "drag" in instr.lower() and len(pts) >= 2:
            sx = box["x"] + pts[0]["x"] / 1000.0 * box["width"]
            sy = box["y"] + pts[0]["y"] / 1000.0 * box["height"]
            ex = box["x"] + pts[1]["x"] / 1000.0 * box["width"]
            ey = box["y"] + pts[1]["y"] / 1000.0 * box["height"]
            human_drag_to(self.page, sx, sy, ex, ey, humanize=humanize)
            log.info("hCaptcha 已拖动 (%.1f, %.1f) → (%.1f, %.1f)", sx, sy, ex, ey)
            return
        for idx, pt in enumerate(pts, 1):
            cx = box["x"] + pt["x"] / 1000.0 * box["width"]
            cy = box["y"] + pt["y"] / 1000.0 * box["height"]
            human_click(self.page, cx, cy, humanize=humanize)
            log.info("hCaptcha 已点击 %d/%d @ (%.1f, %.1f)", idx, len(pts), cx, cy)
            self.page.wait_for_timeout(450)


class HCaptchaManualHandler(_HCaptchaFlow):
    """hCaptcha 人工坐标中转（人工阶段兜底）：挑战截图 + 棋盘格 → 人工回填坐标。"""

    kind = "hcaptcha_manual"
    label = "hCaptcha 验证（人工坐标）"
    category = "manual"

    def detect(self) -> bool:
        if self._passed():
            return False
        return self._hcaptcha_present() or self._container_visible()

    def solve(self) -> bool:
        cfg = self.config
        g = cfg.grid
        hc = cfg.hcaptcha
        entered, text = self._drive_to_challenge(max(8, int(hc.timeout or 20)))
        if self._passed():
            log.info("hCaptcha 验证已通过（无需人工）")
            return True
        if not entered:
            log.warning("hCaptcha 人工模式未进入挑战（超时）")
            return False

        max_attempts = max(1, int(g.max_attempts or 3))
        timeout = max(30, int(g.timeout or 900))
        data_dir = PROJECT_ROOT / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        hub = get_hub()

        for attempt in range(1, max_attempts + 1):
            if self._passed():
                return True
            fr = self._challenge_frame()
            instr = self._instruction(text)
            action = "drag" if "drag" in instr.lower() else "click"
            captured = self._capture_challenge(f"hcaptcha_raw_{uuid.uuid4().hex[:8]}.png")
            if fr is None or captured is None:
                log.warning("hCaptcha 人工第 %d/%d 次挑战截图失败", attempt, max_attempts)
                self.page.wait_for_timeout(1200)
                text = self._challenge_text()
                continue
            raw_path, box = captured

            grid_path = data_dir / f"hcaptcha_grid_{uuid.uuid4().hex[:10]}.png"
            try:
                info = draw_chess_grid(
                    raw_path, grid_path, step=g.grid_step, major_every=g.major_every
                )
            except Exception as exc:  # noqa: BLE001
                log.error("生成 hCaptcha 棋盘格标注图失败：%s", exc)
                return False
            finally:
                try:
                    raw_path.unlink(missing_ok=True)
                except Exception:  # noqa: BLE001
                    pass

            width, height = info["width"], info["height"]
            instruction = (hc.instruction or g.instruction).strip() or default_instruction(
                action, width, height, info["step"]
            )
            if instr:
                instruction = f"题目：{instr}。\n{instruction}"
            title = f"{hc.title or g.title}（第 {attempt}/{max_attempts} 次）"
            item = hub.create_task(
                title=title,
                instruction=instruction,
                image_url=f"/relay/image/{grid_path.name}?v={attempt}",
                page_url=self.page.url,
            )
            link = build_relay_link(item.id)
            log.info(
                "hCaptcha 人工坐标第 %d/%d 次：任务 %s | 截图 %d×%d 栅距 %dpx | 链接：%s",
                attempt, max_attempts, item.id, width, height, info["step"], link,
            )
            notify_manual_verification(
                title=title, instruction=instruction, relay_url=link, task_id=item.id
            )

            log.info("等待人工回填坐标（最多 %ss）…", timeout)
            answer = (hub.wait_for_answer(item.id, timeout) or "").strip()
            if not answer:
                log.warning("hCaptcha 人工第 %d/%d 次等待超时（%ss）", attempt, max_attempts, timeout)
                text = self._challenge_text()
                continue
            try:
                if action == "drag":
                    drag_pairs = parse_drag_pairs(answer)
                    points = [pt for pair in drag_pairs for pt in pair]
                else:
                    points = parse_grid_answer(answer, action)
            except ValueError as exc:
                log.warning("hCaptcha 人工坐标解析失败（第 %d/%d 次）：%s | 输入=%r",
                            attempt, max_attempts, exc, answer)
                text = self._challenge_text()
                continue
            out_of_range = [
                (x, y) for x, y in points
                if not (-0.02 * width <= x <= 1.02 * width and -0.02 * height <= y <= 1.02 * height)
            ]
            if out_of_range:
                log.warning("hCaptcha 人工坐标超出范围（%d×%d）：%s", width, height, out_of_range)
                text = self._challenge_text()
                continue
            mapped = [(box["x"] + x, box["y"] + y) for x, y in points]
            try:
                if action == "drag":
                    total = len(mapped) // 2
                    for idx in range(total):
                        (sx, sy), (ex, ey) = mapped[idx * 2], mapped[idx * 2 + 1]
                        human_drag_to(self.page, sx, sy, ex, ey, humanize=cfg.click_humanize)
                        log.info(
                            "hCaptcha 已按人工坐标拖动 %d/%d (%.1f, %.1f) → (%.1f, %.1f)",
                            idx + 1, total, sx, sy, ex, ey,
                        )
                        self.page.wait_for_timeout(700)
                else:
                    for idx, (cx, cy) in enumerate(mapped, 1):
                        human_click(self.page, cx, cy, humanize=cfg.click_humanize)
                        log.info("hCaptcha 已按人工坐标点击 %d/%d @ (%.1f, %.1f)",
                                 idx, len(mapped), cx, cy)
                        self.page.wait_for_timeout(400)
            except Exception as exc:  # noqa: BLE001
                log.error("hCaptcha 按人工坐标操作失败：%s", exc)
                text = self._challenge_text()
                continue

            self._submit_challenge(fr)
            if self._wait_passed(max(6, int(hc.timeout or 20))):
                log.info("hCaptcha 人工坐标验证通过（第 %d/%d 次）", attempt, max_attempts)
                return True
            log.warning("hCaptcha 人工第 %d/%d 次未通过，重新截图", attempt, max_attempts)
            self.page.wait_for_timeout(1200)
            text = self._challenge_text()
            if not text and not self._passed():
                # 挑战已消失但未通过 → 尝试重新驱动（重新点复选框/换题）
                entered, text = self._drive_to_challenge(8)
                if not entered:
                    break

        log.warning("hCaptcha 人工坐标验证累计 %d 次均未通过", max_attempts)
        return False
