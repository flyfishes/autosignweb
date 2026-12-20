"""人工坐标图片验证码处理器（manual_grid）。

流程（每次尝试）：
  1. 截取验证码元素（image_selector, 支持 iframe）→ 原始截图
  2. 叠加固定间距棋盘格栅线（grid_step，与页面 CSS 像素 1:1）→ data/grid_*.png
  3. 创建中转任务，把标注图 + 坐标填写说明推给人工（公网链接/Webhook）
  4. 等待人工回填坐标（默认 900s = 15 分钟）
  5. 解析坐标（click: x,y[;x,y…]；drag: 起点x,起点y -> 终点x,终点y）
     → 换算到页面坐标 → 拟人点击 / 拟人拖拽 → 点确认（可选）
  6. 判定通过（success_selector 可见 / 验证码元素消失 / 已登录）
     未通过或超时 → 重新截图并发送新的中转任务，最多 max_attempts 次（默认 3）
  7. 全部尝试失败 → 返回 False（上层判定任务失败）
"""
from __future__ import annotations

import uuid
from pathlib import Path

from ...core.config import PROJECT_ROOT
from ...core.logger import get_logger
from ..human_mouse import human_click, human_drag
from ..manual_grid import default_instruction, draw_chess_grid, parse_grid_answer
from ..notify import notify_manual_verification
from ..relay import build_relay_link, get_hub
from .base import BaseChallengeHandler

log = get_logger()


class ManualGridHandler(BaseChallengeHandler):
    kind = "manual_grid"
    label = "人工坐标图片验证码"
    category = "manual"             # 人工中转类处理器（strategy=manual/auto 兜底使用）

    def _panel_selector(self) -> str:
        # grid.image_selector 优先（可与 AI 处理器使用不同的截图元素）
        return (self.config.grid.image_selector or self.config.image_selector or "").strip()

    # ---------- 检测 ----------
    def detect(self) -> bool:
        sel = self._panel_selector()
        if not sel:
            return False
        try:
            # 若已出现"验证通过"标志，说明本类验证已解决，不再重复推给人工
            if self.config.grid.success_selector and self.visible(
                self._locator(self.config.grid.success_selector), timeout_ms=300
            ):
                return False
            return self.visible(self._locator(sel), timeout_ms=400)
        except Exception:  # noqa: BLE001
            return False

    # ---------- 求解 ----------
    def solve(self) -> bool:
        cfg = self.config
        g = cfg.grid
        if not self._panel_selector():
            log.error("人工坐标验证缺少 image_selector，无法截图")
            return False

        max_attempts = max(1, int(g.max_attempts or 3))
        timeout = max(1, int(g.timeout or 900))
        data_dir = PROJECT_ROOT / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        hub = get_hub()

        for attempt in range(1, max_attempts + 1):
            # 1) 截图 + 元素位置
            try:
                img = self._locator(self._panel_selector()).first
                img.wait_for(state="visible", timeout=8000)
                box = img.bounding_box()
                if not box:
                    raise RuntimeError("验证码元素不可见或无边界框")
                raw_path = data_dir / f"grid_raw_{uuid.uuid4().hex[:8]}.png"
                img.screenshot(path=str(raw_path))
            except Exception as exc:  # noqa: BLE001
                log.error("人工坐标验证第 %d/%d 次截图失败：%s", attempt, max_attempts, exc)
                return False

            # 2) 棋盘格栅线标注
            grid_name = f"grid_{uuid.uuid4().hex[:10]}.png"
            grid_path = data_dir / grid_name
            try:
                info = draw_chess_grid(
                    raw_path, grid_path, step=g.grid_step, major_every=g.major_every
                )
            except Exception as exc:  # noqa: BLE001
                log.error("生成棋盘格标注图失败：%s", exc)
                return False
            finally:
                try:
                    raw_path.unlink(missing_ok=True)
                except Exception:  # noqa: BLE001
                    pass

            width, height = info["width"], info["height"]

            # 3) 中转任务（image_url 带占位查询串，兼容模板直接拼 &token=）
            instruction = g.instruction.strip() or default_instruction(g.action, width, height, info["step"])
            item = hub.create_task(
                title=f"{g.title}（第 {attempt}/{max_attempts} 次）",
                instruction=instruction,
                image_url=f"/relay/image/{grid_name}?v={attempt}",
                page_url=self.page.url,
            )
            link = build_relay_link(item.id)
            log.info(
                "人工坐标验证第 %d/%d 次：任务 %s | 截图 %d×%d 栅距 %dpx（1:1 页面像素）| 链接：%s",
                attempt, max_attempts, item.id, width, height, info["step"], link,
            )
            notify_manual_verification(
                title=f"{g.title}（第 {attempt}/{max_attempts} 次）",
                instruction=instruction,
                relay_url=link,
                task_id=item.id,
            )

            # 4) 等待人工回填坐标
            log.info("等待人工回填坐标（最多 %ss）…", timeout)
            answer = (hub.wait_for_answer(item.id, timeout) or "").strip()
            if not answer:
                log.warning("人工坐标验证第 %d/%d 次等待超时（%ss）", attempt, max_attempts, timeout)
                self._prepare_retry(g)
                continue

            # 5) 解析 + 范围校验
            try:
                points = parse_grid_answer(answer, g.action)
            except ValueError as exc:
                log.warning("人工坐标解析失败（第 %d/%d 次）：%s | 原始输入=%r", attempt, max_attempts, exc, answer)
                self._prepare_retry(g)
                continue

            out_of_range = [
                (x, y) for x, y in points if not (-0.02 * width <= x <= 1.02 * width and -0.02 * height <= y <= 1.02 * height)
            ]
            if out_of_range:
                log.warning(
                    "人工坐标超出图片范围（%d×%d）：%s（第 %d/%d 次）",
                    width, height, out_of_range, attempt, max_attempts,
                )
                self._prepare_retry(g)
                continue

            # 图片坐标 → 页面坐标（按元素实际宽高比例换算，兼容缩放）
            ratio_x = float(box["width"]) / float(width)
            ratio_y = float(box["height"]) / float(height)
            mapped = [(box["x"] + x * ratio_x, box["y"] + y * ratio_y) for x, y in points]

            # 6) 执行点击 / 拖动
            try:
                if g.action == "drag":
                    (sx, sy), (ex, ey) = mapped
                    human_drag(self.page, sx, sy, ex - sx, humanize=cfg.click_humanize)
                    log.info(
                        "已按人工坐标拖动：起点 (%.1f, %.1f) → 终点 (%.1f, %.1f)（图片坐标 %s → %s）",
                        sx, sy, ex, ey, points[0], points[1],
                    )
                else:
                    for idx, (qx, qy) in enumerate(mapped, 1):
                        human_click(self.page, qx, qy, humanize=cfg.click_humanize)
                        log.info(
                            "已按人工坐标点击 %d/%d @ (%.1f, %.1f)（图片坐标 %s）",
                            idx, len(mapped), qx, qy, points[idx - 1],
                        )
                        self.page.wait_for_timeout(350)
                    if g.click_confirm_selector:
                        self._click_confirm(g.click_confirm_selector, cfg.click_humanize)
            except Exception as exc:  # noqa: BLE001
                log.error("按人工坐标执行操作失败：%s", exc)
                self._prepare_retry(g)
                continue

            # 7) 判定是否通过
            self.page.wait_for_timeout(1500)
            if self._solved():
                log.info("人工坐标验证通过（第 %d/%d 次）", attempt, max_attempts)
                return True

            log.warning("第 %d/%d 次人工坐标未通过，重新截图并发送", attempt, max_attempts)
            self._prepare_retry(g)

        log.warning("人工坐标验证累计 %d 次均未通过，判定任务失败", max_attempts)
        return False

    # ---------- 辅助 ----------
    def _solved(self) -> bool:
        """通过判定：已登录 / success_selector 可见 / 验证码元素消失。"""
        g = self.config.grid
        if self._logged_in():
            return True
        if g.success_selector:
            try:
                if self.visible(self._locator(g.success_selector), timeout_ms=600):
                    return True
            except Exception:  # noqa: BLE001
                pass
        try:
            loc = self._locator(self._panel_selector())
            if loc.count() == 0 or not loc.first.is_visible(timeout=600):
                return True
        except Exception:  # noqa: BLE001
            return True
        return False

    def _prepare_retry(self, g) -> None:
        """重试前：点击换图按钮（若配置），并稍等新图/页面状态刷新。"""
        if g.refresh_selector:
            try:
                loc = self._locator(g.refresh_selector).first
                if loc.count() > 0 and loc.is_visible():
                    loc.click(timeout=2500)
                    log.info("已点击刷新验证码（%s）", g.refresh_selector[:40])
            except Exception as exc:  # noqa: BLE001
                log.debug("刷新验证码失败：%s", exc)
        self.page.wait_for_timeout(900)

    def _click_confirm(self, selector: str, humanize: bool) -> None:
        """点击确认按钮，兼容 CSS 与 text= 文案定位。"""
        candidates: list[tuple[str, str]] = []
        for part in selector.split(","):
            part = part.strip()
            if not part:
                continue
            if part.startswith("text="):
                candidates.append(("text", part[5:].strip()))
            else:
                candidates.append(("css", part))
        for kind, value in candidates:
            try:
                sel = f"text={value}" if kind == "text" else value
                loc = self._locator(sel).first
                loc.wait_for(state="visible", timeout=3000)
                cbox = loc.bounding_box()
                if cbox:
                    human_click(
                        self.page,
                        cbox["x"] + cbox["width"] / 2,
                        cbox["y"] + cbox["height"] / 2,
                        humanize=humanize,
                    )
                else:
                    loc.click()
                log.info("已点击确认按钮（%s=%s）", kind, value)
                return
            except Exception as exc:  # noqa: BLE001
                log.debug("确认按钮候选 %s=%s 失败：%s", kind, value, exc)
        log.warning("确认按钮候选均未命中：%s", selector)
