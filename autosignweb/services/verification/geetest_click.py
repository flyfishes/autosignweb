"""极验点选验证码处理器（geetest_click）。

从 auth/captcha.py 迁移而来，规则保持与真实验证一致：
  1. 顺序：极验要求"依次点击"，AI 返回的 clicks 顺序 = 顶部提示图标从左到右顺序
  2. 换图：点错会整图刷新（旧坐标作废），每点一个后与基准图对比，换图→重新识别
  3. 判定：验证码弹窗消失或已登录 → 视为通过；否则刷新重试
"""
from __future__ import annotations

import shutil
from pathlib import Path

from ...core.config import PROJECT_ROOT
from ...core.logger import get_logger
from ..ai_client import AIClient
from ..human_mouse import human_click
from .base import BaseChallengeHandler

log = get_logger()


def images_different(p1: Path, p2: Path, threshold: float = 0.06) -> bool:
    """判断两张验证码图是否发生了明显变化（整图刷新）。

    64x64 灰度缩放后比较像素差异，threshold=0.06 表示约 6% 以上显著变化即判定换图，
    可忽略极验点击后画上的小标记（局部微小变化）。
    """
    try:
        from PIL import Image, ImageChops

        a = Image.open(p1).convert("L").resize((64, 64))
        b = Image.open(p2).convert("L").resize((64, 64))
        diff = ImageChops.difference(a, b)
        hist = diff.histogram()
        changed = sum(hist[40:])  # 灰度差 > 40 的像素数
        ratio = changed / (64 * 64)
        log.debug("验证码图差异比例=%.3f (阈值%.3f)", ratio, threshold)
        return ratio > threshold
    except Exception as exc:  # noqa: BLE001
        log.warning("图片差异比对失败：%s", exc)
        return False


class GeetestClickHandler(BaseChallengeHandler):
    kind = "geetest_click"
    label = "极验点选验证码"

    def _panel_selector(self) -> str:
        return (self.config.image_selector or "").strip() or "[class*=geetest_panel_box]"

    # ---------- 检测 ----------
    def detect(self) -> bool:
        try:
            return self.visible(self._locator(self._panel_selector()), timeout_ms=400)
        except Exception:  # noqa: BLE001
            return False

    # ---------- 求解 ----------
    def solve(self) -> bool:
        cfg = self.config
        if not cfg.image_selector:
            log.warning("AI 点选缺少 image_selector，无法截图")
            return False

        shot = PROJECT_ROOT / "data" / "captcha_click.png"
        prev_shot = PROJECT_ROOT / "data" / "captcha_click_prev.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        ai = AIClient()

        # 内层换图重识别次数（点错换图不消耗外层轮次）
        max_recognize = max(3, cfg.ai_click_max_retries * 3)

        for recognize_no in range(1, max_recognize + 1):
            log.info("AI 点选识别 %d/%d", recognize_no, max_recognize)

            # 1) 取当前图 + bounding box
            try:
                img = self._locator(self._panel_selector()).first
                try:
                    img.wait_for(state="visible", timeout=8000)
                except Exception:  # noqa: BLE001
                    pass
                box = img.bounding_box()
                if not box:
                    raise RuntimeError("验证码图片元素不可见/无边界框")
                img.screenshot(path=str(shot))
            except Exception as exc:  # noqa: BLE001
                log.error("点选验证码截图失败：%s", exc)
                return False

            # 2) AI 识别目标坐标：先单独读顶部提示图标，再按提示顺序在主图定位
            grid_shot, header_shot, min_y = self._prepare_click_images(shot)
            clicks = ai.recognize_click_sequence(
                grid_shot,
                header_shot,
                cfg.click_prompt,
                cfg.click_count,
                min_y=min_y,
            )
            if not clicks:
                log.warning("AI 未识别出与顶部提示一致的点选序列，刷新换一张")
                self._refresh_captcha()
                continue

            # 本轮基准图 = 识别时的图
            shutil.copyfile(shot, prev_shot)

            # 3) 按顺序逐个点击，每点一个后检测是否换图
            refreshed = False
            for c in clicks:
                px = box["x"] + (c["x"] / 1000.0) * box["width"]
                py = box["y"] + (c["y"] / 1000.0) * box["height"]
                human_click(self.page, px, py, humanize=cfg.click_humanize)
                log.info("已点击目标 %s @ (%.1f, %.1f)", c.get("label", ""), px, py)

                self.page.wait_for_timeout(600)

                # 已登录则无需再管验证码
                if self._logged_in():
                    return True

                # 重新截图与基准图对比：整图刷新 → 旧坐标作废，重新识别
                try:
                    img.screenshot(path=str(shot), timeout=3000)
                except Exception:  # noqa: BLE001
                    break
                if images_different(prev_shot, shot):
                    log.warning("检测到验证码已刷新（点错触发），旧坐标作废，重新识别")
                    refreshed = True
                    break
                shutil.copyfile(shot, prev_shot)

            if refreshed:
                self.page.wait_for_timeout(1000)  # 等新图加载稳定
                continue

            # 4) 所有目标点完且图稳定 → 点确认
            if cfg.click_confirm_selector:
                self._click_confirm()
            self.page.wait_for_timeout(1500)

            # 5) 判定
            if self._captcha_passed():
                log.info("AI 点选验证通过")
                return True

            log.warning("本轮点选后验证未通过，重新识别")
            self._refresh_captcha()

        return False

    # ---------- 辅助 ----------
    @staticmethod
    def _prepare_click_images(shot: Path) -> tuple[Path, Path, int]:
        """生成 AI 双图输入：顶部提示区放大图 + 带浅色网格的整图。

        返回 (整图路径, 提示区路径, 提示区下边界的千分比 y)；网格仅用于视觉定位，
        不覆盖原截图，原图仍用于换图差异对比。
        """
        from PIL import Image, ImageDraw

        with Image.open(shot) as src:
            im = src.convert("RGB")
        w, h = im.size
        header_h = min(60, max(28, int(h * 0.13)))
        header = shot.with_name("captcha_click_header.png")
        im.crop((0, 0, w, header_h)).resize((w * 3, header_h * 3)).save(header)

        grid = shot.with_name("captcha_click_grid.png")
        # 半透明网格只覆盖主图区，避免遮挡顶部提示图标和主图细节
        layer = Image.new("RGBA", im.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        for i in range(1, 10):
            x = round(w * i / 10)
            y = round(h * i / 10)
            draw.line([(x, header_h), (x, h)], fill=(255, 255, 255, 48), width=1)
            if y >= header_h:
                draw.line([(0, y), (w, y)], fill=(255, 255, 255, 48), width=1)
        Image.alpha_composite(im.convert("RGBA"), layer).convert("RGB").save(grid)
        return grid, header, int(header_h / h * 1000) + 15

    def _refresh_captcha(self) -> None:
        """刷新极验验证码；兼容限流后的"请点击此处重试"按钮，短超时不阻塞。"""
        cfg = self.config
        for sel in (cfg.refresh_selector, "text=请点击此处重试"):
            if not sel:
                continue
            try:
                loc = self._locator(sel).first
                if loc.count() == 0 or not loc.is_visible():
                    continue
                loc.click(timeout=2000)
                self.page.wait_for_timeout(1200)
                log.info("已刷新验证码（%s）", sel[:30])
                return
            except Exception as exc:  # noqa: BLE001
                log.warning("刷新验证码尝试失败（%s）：%s", sel[:30], exc)
        log.info("未找到可点击的刷新按钮，等待后继续")

    def _click_confirm(self) -> None:
        """点击点选验证码确认按钮，兼容 CSS 与 text= 文案定位。"""
        cfg = self.config
        candidates: list[tuple[str, str]] = []
        for part in (cfg.click_confirm_selector or "").split(","):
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
                        humanize=cfg.click_humanize,
                    )
                else:
                    loc.click()
                log.info("已点击确认按钮（%s=%s）", kind, value)
                return
            except Exception as exc:  # noqa: BLE001
                log.debug("确认按钮候选 %s=%s 失败：%s", kind, value, exc)
        log.warning("所有确认按钮候选均未命中：%s", cfg.click_confirm_selector)

    def _captcha_passed(self) -> bool:
        """判定点选验证码是否已通过：已登录 或 验证码弹窗消失/不可见。"""
        if self._logged_in():
            return True
        try:
            img = self._locator(self._panel_selector()).first
            if img.count() == 0 or not img.is_visible(timeout=1000):
                return True
        except Exception:  # noqa: BLE001
            return True
        return False
