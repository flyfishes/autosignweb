"""东方财富（eastmoney）滑块验证码异步处理器（em_slider_async）。

由 em_slider.py 异步移植，仅用于 CaptchaSolver 的 async 版本，不参与同步统一 solve 体系。

测试页：https://i.eastmoney.com/websitecaptcha/slidervalid
真实站点通常在弹窗 iframe：div.popwscps_d iframe（本处理器自动探测 iframe / 主页面）。

DOM 结构（t=渲染后）：
    .em_holder / .em_widget / .em_box            验证容器
    a.em_bg / div.em_cut_bg                       带缺口的背景（由 26x2 个 10x80 的
                                                  .em_cut_bg_slice 用 background-position
                                                  从"乱序拼接"的源图取片段后渲染而成）
    a.em_fullbg / div.em_cut_fullbg               完整背景（同样乱序切片渲染）
    div.em_slice                                  可拖动的拼图块（滑块图）
    div.em_slider_knob                            滑块手柄
    a.em_refresh_button                           换一张
    .em_init_guide_tip                            提示文案（"验证成功"/"验证失败"）

关键（易错点）：
    ★ 源图是"多条竖条切割后乱序拼接"的，直接下载原始 URL 做差分/模板匹配必然失败。
    ★ 正确做法：对【浏览器渲染后】的 .em_cut_fullbg / .em_cut_bg 元素截图，再差分定位缺口。
      （乱序切片经 background-position 还原后，渲染图就是正确顺序的图。）

求解流程：
    1) 点击手柄"激活"验证码（部分场景首次需按住再松开触发渲染），注入清洗 CSS 去掉
       transform/伪元素，保证截图与元素坐标一致。
    2) 渲染图差分：.em_cut_fullbg 与 .em_cut_bg 分别截图 → absdiff → 连通域 → 缺口候选 x。
    3) 滑块图边缘匹配：用 .em_slice 截图对 .em_cut_bg 做 Canny+matchTemplate 补充候选。
    4) 每个候选按置信度排序，拟人拖动（human_drag），三重判定成功。
    5) 连续失败/低置信度 → 点刷新换图；反复失败 → AI 辅助识别（合成图找缺口 x）。
"""
from __future__ import annotations

import asyncio
import random

from playwright.async_api import Page

from ...core.config import PROJECT_ROOT
from ...core.logger import get_logger
from ..ai_client_async import AIClientAsync
from ..human_mouse_async import human_drag
from .base_async import BaseChallengeHandlerAsync
from .rate_limit import (
    RATE_LIMIT_KEYWORDS,
    is_rate_limit_message,
    rate_limit_wait_seconds,
)

log = get_logger()

# 成功/失败判定 URL（东财风控接口：返回 {"block":true} 表示仍被拦截）
CHECKUSER_URL = "https://i.eastmoney.com/websitecaptcha/api/checkuser?callback=wsc_checkuser"

# 截图清洗：只清理过渡 / 伪元素 / 边框阴影。
# ★ 不能去掉 transform：东财正是用 transform:translateX 移动拼图块与手柄，
#   强制 transform:none 会导致拖动后拼图块位移恒为 0（验证必然失败）。
CLEAN_CSS = """
.em_holder *::before, .em_holder *::after { display: none !important; content: none !important; }
.em_holder .em_widget, .em_holder .em_widget .em_box, .em_holder .em_init {
    border: none !important; box-shadow: none !important; outline: none !important; }
.em_holder .em_widget .em_box {
    background-color: transparent !important; background-image: none !important;
    border: none !important; box-sizing: border-box !important; }
.em_holder * { transition: none !important; -webkit-font-smoothing: none !important; }
.em_cut_fullbg_slice, .em_cut_bg_slice {
    box-sizing: border-box !important; border: none !important;
    image-rendering: -webkit-optimize-contrast; image-rendering: pixelated; }
"""

AI_GAP_PROMPT = (
    "这是一张水平滑块拼图验证码。第一行是完整背景，第二行是同一张背景但被挖掉一块（缺口/暗色拼图洞），"
    "第三行小图是被挖掉的拼图块。红色数字是 x 像素刻度。\n"
    "请找出第二行【缺口洞】的左边缘 x 坐标（拼图块应放置到的位置），注意不要把左侧拼图块的初始位置当成缺口。\n"
    "严格输出 JSON：{\"gap_x\": 整数, \"confidence\": 0-1, \"reason\": \"简短说明\"}。"
)


class EMSliderHandlerAsync(BaseChallengeHandlerAsync):
    kind = "em_slider"
    label = "东方财富滑块验证码"

    HOLDER_SEL = ".em_holder"
    BOX_SEL = ".em_box"
    FULLBG_SEL = ".em_cut_fullbg"
    GAPBG_SEL = ".em_cut_bg"
    SLICE_SEL = ".em_slice"
    KNOB_SEL = ".em_slider_knob"
    REFRESH_SEL = ".em_refresh_button"
    TIP_SEL = ".em_init_guide_tip"

    # 实测标定：直接按坐标差拖动会系统性多移约 5px
    DRAG_OFFSET = 5
    # 错误次数过多时页面进入拦截态，需点击提示/刷新才能继续
    BLOCK_WORDS = ("次数过多", "尝试过多", "点击重试", "刷新重试", "操作过于频繁",
                   "请点击", "请刷新", "错误次数", "稍后再试", "重新验证")

    # ---------- 场景定位（主页面 or iframe）----------
    async def _scene(self):
        """返回能定位 em_holder 的容器（Page 或 FrameLocator）；找不到返回 None。"""
        try:
            if (await self.page.locator(self.HOLDER_SEL).count()) > 0:
                return self.page
        except Exception:  # noqa: BLE001
            pass
        # 优先业务常见 iframe，再兜底遍历所有 iframe
        selectors = [
            "div.popwscps_d iframe",
            'iframe[src*="websitecaptcha"]',
            'iframe[src*="eastmoney"]',
            "iframe",
        ]
        for sel in selectors:
            try:
                fl = self.page.frame_locator(sel)
                if (await fl.locator(self.HOLDER_SEL).count()) > 0:
                    return fl
            except Exception:  # noqa: BLE001
                continue
        return None

    # ---------- 检测 ----------
    async def detect(self) -> bool:
        scene = await self._scene()
        if scene is None:
            return False
        try:
            for sel in (self.BOX_SEL, self.KNOB_SEL, self.GAPBG_SEL):
                loc = scene.locator(sel)
                if (await loc.count()) > 0 and await loc.first.is_visible(timeout=400):
                    return True
        except Exception:  # noqa: BLE001
            pass
        return False

    # ---------- 求解 ----------
    async def solve(self, *, max_rounds: int | None = None) -> bool:
        cv2, np = self._cv()
        if cv2 is None:
            log.error("东方财富滑块需要 opencv-python / numpy，请先安装：pip install opencv-python-headless numpy")
            return False

        cfg = self.config
        if max_rounds is None:
            max_retries = max(1, min(8, getattr(cfg, "ai_click_max_retries", 2) + 4))
        else:
            max_retries = max(1, min(20, int(max_rounds)))
        shot_dir = PROJECT_ROOT / "data"
        shot_dir.mkdir(parents=True, exist_ok=True)

        # 关闭可能遮挡验证码的登录/广告弹窗（如独立测试页的全屏遮罩 + loginframe）。
        # 真实 iframe 场景中通常无此弹窗，调用会静默跳过。
        await self._close_overlay()
        rate_limit_streak = 0

        for round_no in range(1, max_retries + 1):
            log.info("东方财富滑块 第 %d/%d 轮", round_no, max_retries)
            scene = await self._scene()
            if scene is None:
                if not await self.detect():
                    return True  # 验证已消失
                log.warning("未找到验证码容器，等待重试")
                await self.page.wait_for_timeout(1200)
                continue

            # 限流提示（“当前操作频繁”）：等待 3 分钟起、连续出现则递增等待后再试
            rate_msg = await self._rate_limit_message(scene)
            if rate_msg:
                abort, rate_limit_streak = await self._wait_rate_limit(
                    scene, rate_msg, round_no, max_retries, rate_limit_streak
                )
                if abort:
                    return False
                continue

            # 错误次数过多会进入拦截态（提示"请点击/刷新重试"），必须先恢复才能继续
            await self._recover_if_blocked(scene)

            knob = scene.locator(self.KNOB_SEL).first
            try:
                await knob.wait_for(state="visible", timeout=6000)
            except Exception:  # noqa: BLE001
                if not await self.detect():
                    return True
                await self._refresh(scene)
                continue

            # 1) 等待目标图块渲染 + 清洗样式
            await self._activate(knob)
            await self._inject_clean_css(scene)

            box = scene.locator(self.BOX_SEL).first
            slice_el = scene.locator(self.SLICE_SEL).first
            try:
                box_box = await box.bounding_box()
                slice_box = await slice_el.bounding_box()
                knob_box = await knob.bounding_box()
                if not box_box or not slice_box or not knob_box:
                    raise RuntimeError("元素坐标不可见")
            except Exception as exc:  # noqa: BLE001
                log.warning("获取滑块坐标失败：%s", exc)
                await self._refresh(scene)
                continue

            # 2) 渲染后截图（关键：不做原始乱序图解析）
            full_bytes, gap_bytes = await self._rendered_shots(scene, box)
            if not full_bytes or not gap_bytes:
                log.warning("渲染图截图失败，刷新重试")
                await self._refresh(scene)
                continue

            full_img = self._b2cv(full_bytes, cv2, np)
            gap_img = self._b2cv(gap_bytes, cv2, np)
            if full_img is None or gap_img is None:
                await self._refresh(scene)
                continue

            # 3) 缺口候选：只在目标图块(slice)所在的高度水平条带内做差分。
            #    —— 拼图块只会在其自身的 y 高度水平滑动，缺口必在同一水平带，
            #       限定条带可排除其它高度干扰、减少误匹配。
            slice_y = slice_box["y"] - box_box["y"]
            cand = self._diff_candidates(full_img, gap_img, cv2, np, slice_y=slice_y)
            # 同高度筛选：真缺口必与拼图块 slice 处于同一水平高度。
            # 用候选 y 区间与 slice y 区间的 IoU + 中心距离重排，排除同条带但不同高度的干扰洞。
            # 伪装缺口剔除后通常只剩 1 个真缺口，最多留 2 个候选，避免同图反复试错
            cand = self._pick_same_height(cand, slice_y, slice_box["height"], top_n=2)
            low_conf = not cand
            if low_conf:
                cand = [{"x": 80, "w": 45, "conf": 0.0, "src": "fallback"}]

            # 4) 逐个候选拖动
            start_x = knob_box["x"] + knob_box["width"] / 2
            start_y = knob_box["y"] + knob_box["height"] / 2
            slice_left = slice_box["x"]
            max_dx = max(1.0, box_box["width"] - slice_box["width"])
            rate_limit_msg = ""

            for c in cand:
                # 拖动距离 = 目标缺口X − 拼图块初始x − DRAG_OFFSET。
                # gap_x 是缺口相对图片框的左边缘；slice_left 是拼图块绝对 x（通常≈10~20）。
                # DRAG_OFFSET=5 为实测标定：直接相减会系统性多移约 5px（拼图块内描边/对齐基线）。
                gap_x = float(c["x"])
                dx = (box_box["x"] + gap_x) - slice_left - self.DRAG_OFFSET
                if dx <= 2 or dx > max_dx + 20:
                    log.debug("跳过异常候选 dx=%.1f", dx)
                    continue
                log.info("拖动缺口 x≈%.0f，dx=%.1f，置信度 %.2f（%s）",
                         gap_x, dx, c["conf"], c.get("src", "diff"))
                await human_drag(
                    self.page, start_x, start_y, dx,
                    humanize=getattr(cfg, "click_humanize", True),
                )
                if await self._is_success(scene):
                    log.info("东方财富滑块验证通过（第 %d 轮）", round_no)
                    return True
                # 返回“操作频繁”限流提示：结束本轮候选，等待后重试
                rate_msg = await self._rate_limit_message(scene)
                if rate_msg:
                    rate_limit_msg = rate_msg
                    break
                # 失败后若已进入"错误次数过多"拦截态，停止本图继续试错，立即恢复换图
                if await self._recover_if_blocked(scene):
                    break
                # 失败的候选之间稍等，让页面恢复可拖状态
                await self.page.wait_for_timeout(600)

            if rate_limit_msg:
                abort, rate_limit_streak = await self._wait_rate_limit(
                    scene, rate_limit_msg, round_no, max_retries, rate_limit_streak
                )
                if abort:
                    return False
                continue

            # 5) 本轮全部失败：低置信度或多轮累积 → 先 AI 辅助一次，再刷新
            if low_conf and round_no <= 2:
                ai_x = await self._ai_locate_gap(full_bytes, gap_bytes, slice_el, shot_dir)
                if ai_x is not None:
                    dx = (box_box["x"] + float(ai_x)) - slice_left - self.DRAG_OFFSET
                    if 2 < dx <= max_dx + 20:
                        await human_drag(
                            self.page, start_x, start_y, dx,
                            humanize=getattr(cfg, "click_humanize", True),
                        )
                        if await self._is_success(scene):
                            log.info("AI 辅助定位缺口后验证通过（第 %d 轮）", round_no)
                            return True
                        rate_msg = await self._rate_limit_message(scene)
                        if rate_msg:
                            abort, rate_limit_streak = await self._wait_rate_limit(
                                scene, rate_msg, round_no, max_retries, rate_limit_streak
                            )
                            if abort:
                                return False
                            continue

            rate_limit_streak = 0
            log.warning("第 %d 轮验证失败，刷新换图", round_no)
            await self._refresh(scene)

        log.warning("东方财富滑块多次尝试仍未通过")
        return False

    @staticmethod
    async def _eval_scene(scene, script: str, arg=None):
        """在验证码所在文档执行 JS（主页面 Page 或 iframe FrameLocator 均适用）。"""
        wrapped = f"(el, arg) => ({script})(arg)"
        return await scene.locator("html").evaluate(wrapped, arg)

    async def _inject_clean_css(self, scene) -> None:
        """向验证码所在文档注入清洗样式（主页面或 iframe 内均生效）。"""
        try:
            await self._eval_scene(scene, """(css) => {
                let s = document.getElementById('__em_clean_css');
                if (!s) { s = document.createElement('style'); s.id = '__em_clean_css'; document.head.appendChild(s); }
                s.textContent = css;
            }""", CLEAN_CSS)
        except Exception:  # noqa: BLE001
            pass

    # ---------- 遮挡弹窗 / 激活 / 刷新 ----------
    async def _scan_tip_hits(self, scene, words) -> list[dict]:
        try:
            hits = await self._eval_scene(scene, 
                """(words)=>{
                    const out=[];
                    document.querySelectorAll('[class*=em_]').forEach(e=>{
                        const t=(e.innerText||'').trim();
                        if(t && t.length<40 && words.some(w=>t.indexOf(w)>=0)) out.push({cls:e.className,txt:t});
                    });
                    return out.slice(0,4);
                }""", list(words))
            return hits or []
        except Exception:  # noqa: BLE001
            return []

    async def _rate_limit_message(self, scene) -> str:
        """返回页面上的“操作频繁”类限流提示文本；没有返回空串。"""
        for hit in await self._scan_tip_hits(scene, RATE_LIMIT_KEYWORDS):
            txt = (hit.get("txt") or "").strip()
            if is_rate_limit_message(txt):
                return txt
        return ""

    async def _wait_rate_limit(self, scene, msg: str, round_no: int, max_retries: int,
                         streak: int) -> tuple[bool, int]:
        """检测到限流提示时按退避策略等待并刷新；返回 (是否终止, 新连续次数)。"""
        if round_no >= max_retries:
            log.warning("东方财富滑块提示操作频繁（%s），已达最大重试次数 %d，停止",
                        msg, max_retries)
            return True, streak
        wait_s = rate_limit_wait_seconds(self.config, streak)
        log.warning(
            "东方财富滑块提示操作频繁（%s），等待 %d 秒（%.1f 分钟）后重试（下次 %d/%d）",
            msg, int(wait_s), wait_s / 60, round_no + 1, max_retries,
        )
        await self.page.wait_for_timeout(int(wait_s * 1000))
        await self._refresh(scene)
        return False, streak + 1

    async def _close_overlay(self) -> None:
        """关闭可能遮挡验证码的登录/广告弹窗（如独立测试页的全屏遮罩 + loginframe）。

        真实 iframe 场景中通常无此弹窗，各步静默跳过。
        """
        for sel in ('img[src*="ic_close.png"]', '.em_close', 'img[src*="close"]'):
            try:
                loc = self.page.locator(sel).first
                if (await loc.count()) > 0 and await loc.is_visible(timeout=400):
                    await loc.click(timeout=2000)
                    await self.page.wait_for_timeout(600)
                    log.info("已关闭遮挡验证码的弹窗（%s）", sel)
                    return
            except Exception:  # noqa: BLE001
                continue

    async def _recover_if_blocked(self, scene) -> bool:
        """错误次数过多时页面会进入拦截态，必须点击提示或刷新才能继续验证。

        返回 True 表示检测到拦截并已执行恢复（调用方应换图重试）。
        """
        hits = await self._scan_tip_hits(scene, self.BLOCK_WORDS)
        if not hits:
            return False

        log.info("检测到错误次数过多拦截提示，执行点击/刷新恢复：%s", hits)
        # 1) 点击提示区域 / 确定按钮（提示通常自身可点击以重置）
        for sel in (".em_info", ".em_valid_btn", ".em_error_tip", self.TIP_SEL, ".em_top_tip"):
            try:
                loc = scene.locator(sel).first
                if (await loc.count()) > 0 and await loc.is_visible(timeout=300):
                    await loc.click(timeout=1200, force=True)
                    await self.page.wait_for_timeout(400)
                    break
            except Exception:  # noqa: BLE001
                continue
        # 2) 刷新换图，彻底脱离拦截态
        await self._refresh(scene)
        await self.page.wait_for_timeout(800)
        return True

    async def _activate(self, knob) -> None:
        """等待并触发目标图块渲染：手柄上 hover 后等待图片稳定。

        不使用 down/up：部分站点长按手柄会进入拖拽态，反而污染后续正式拖动。
        """
        try:
            b = await knob.bounding_box()
            if not b:
                return
            await self.page.mouse.move(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
            await self.page.wait_for_timeout(1200)  # 等乱序切片渲染成正确图
        except Exception as exc:  # noqa: BLE001
            log.debug("激活验证码失败：%s", exc)

    async def _refresh(self, scene) -> None:
        try:
            loc = scene.locator(self.REFRESH_SEL).first
            if (await loc.count()) > 0 and await loc.is_visible(timeout=600):
                await loc.click(timeout=2000)
                await self.page.wait_for_timeout(1500)
                return
        except Exception:  # noqa: BLE001
            pass
        await self.page.wait_for_timeout(2200)  # 失败后通常自动换图

    # ---------- 渲染图截图 ----------
    async def _rendered_shots(self, scene, box):
        """对渲染后的完整图/缺口图分别截图：通过 visibility 切换避免重叠遮挡。

        截图期间临时隐藏 .em_slice（拼图块是叠加层，会污染 full/gap 差分），
        结束后恢复拼图块可见，保证后续拖动与页面判定正常。
        """
        try:
            await self._eval_scene(scene, 
                """(sels) => {
                    document.querySelectorAll(sels.slice).forEach(e=>e.style.visibility='hidden');
                    document.querySelectorAll(sels.gap).forEach(e=>e.style.visibility='hidden');
                    document.querySelectorAll(sels.full).forEach(e=>e.style.visibility='visible');
                }""",
                {"full": self.FULLBG_SEL, "gap": self.GAPBG_SEL, "slice": self.SLICE_SEL},
            )
            await self.page.wait_for_timeout(200)
            full = await box.screenshot(scale="css")

            await self._eval_scene(scene, 
                """(sels) => {
                    document.querySelectorAll(sels.full).forEach(e=>e.style.visibility='hidden');
                    document.querySelectorAll(sels.gap).forEach(e=>e.style.visibility='visible');
                }""",
                {"full": self.FULLBG_SEL, "gap": self.GAPBG_SEL},
            )
            await self.page.wait_for_timeout(200)
            gap = await box.screenshot(scale="css")

            await self._eval_scene(scene, 
                """(s) => document.querySelectorAll(s).forEach(e=>e.style.visibility='visible')""",
                self.SLICE_SEL,
            )
            return full, gap
        except Exception as exc:  # noqa: BLE001
            log.debug("渲染图截图异常：%s", exc)
            return None, None

    async def _show_gap_with_slice(self, scene) -> None:
        """强制显示「缺口图 + 拼图块」用于人工标注截图。

        默认 em_cut_fullbg（完整图）盖在最上层，直接截图只有背景，既看不到
        缺口（em_cut_bg）也看不到拼图块（em_slice，被完整图遮挡）。
        """
        try:
            await self._eval_scene(scene, 
                """(sels) => {
                    document.querySelectorAll(sels.full).forEach(e => e.style.visibility = 'hidden');
                    document.querySelectorAll(sels.gap).forEach(e => e.style.visibility = 'visible');
                    document.querySelectorAll(sels.slice).forEach(e => e.style.visibility = 'visible');
                }""",
                {"full": self.FULLBG_SEL, "gap": self.GAPBG_SEL, "slice": self.SLICE_SEL},
            )
            await self.page.wait_for_timeout(200)
        except Exception as exc:  # noqa: BLE001
            log.debug("切换缺口图/拼图块图层失败：%s", exc)

    async def _restore_layers(self, scene) -> None:
        """恢复验证码图层初始可见性（完整图盖回上层），避免影响后续拖动判定。"""
        try:
            await self._eval_scene(scene, 
                """(sels) => {
                    document.querySelectorAll(sels.full).forEach(e => e.style.visibility = 'visible');
                    document.querySelectorAll(sels.gap).forEach(e => e.style.visibility = 'visible');
                    document.querySelectorAll(sels.slice).forEach(e => e.style.visibility = 'visible');
                }""",
                {"full": self.FULLBG_SEL, "gap": self.GAPBG_SEL, "slice": self.SLICE_SEL},
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("恢复验证码图层失败：%s", exc)

    # ---------- 缺口候选 ----------
    @staticmethod
    def _b2cv(data: bytes, cv2, np):
        try:
            return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _diff_candidates(full, gap, cv2, np, slice_y: int = 0, top_n: int = 8) -> list[dict]:
        """只在目标图块(slice)所在的高度水平条带内差分，返回全部缺口候选。

        拼图块只能在其 y 高度水平滑动，真缺口必在同一水平带；限定条带可排除
        其它高度的干扰并减少误匹配。这里【不能】按亮度置信度提前截断到 top2：
        树丛阴影的亮度得分往往高于真缺口，会把真缺口挤掉，必须由后续
        _pick_same_height 用"同高度"硬过滤后再排序。
        slice_y: 拼图块相对图片框的 y 偏移（像素）。
        """
        if full.shape != gap.shape:
            gap = cv2.resize(gap, (full.shape[1], full.shape[0]))
        h, w = gap.shape[:2]
        # 水平条带：以 slice 的高度为中心，上下各留余量（便于识别并剔除伪装缺口）
        band_h = 60
        y0 = max(0, int(slice_y) - 12)
        y1 = min(h, y0 + band_h + 24)
        band_full = full[y0:y1]
        band_gap = gap[y0:y1]
        diff = cv2.cvtColor(cv2.absdiff(band_full, band_gap), cv2.COLOR_BGR2GRAY)
        mask = cv2.threshold(diff, 15, 255, cv2.THRESH_BINARY)[1]
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        regs = []
        for c in contours:
            x, y, bw, bh = cv2.boundingRect(c)
            if bw * bh < 120 or bw < 15 or bh < 15:
                continue
            if bw > w * 0.6:  # 整行级差异视为无效
                continue
            area_score = min(1.0, (bw * bh) / (45 * 38))
            conf = area_score
            # 深色阴影洞更可能是真缺口（弱权重，避免树丛阴影压过真缺口）
            mean_bright = float(band_gap[y:y+bh, x:x+bw].mean())
            conf *= (0.75 + 0.25 * max(0.3, 1.0 - mean_bright / 255.0))
            # 描边特征：真缺口边缘带洋红/紫/白色高饱和描边，作为辅助加分
            roi = band_gap[y:y+bh, x:x+bw]
            bch, gch, rch = [ch.astype(int) for ch in cv2.split(roi)]
            edge_color = ((bch > gch + 18) & (rch > gch + 8) & (bch > 60)) | (
                (rch > 190) & (gch > 190) & (bch > 190))
            edge_ratio = float(edge_color.mean())
            conf *= (1.0 + min(0.35, edge_ratio * 3))
            # 排除拼图块初始位（最左侧约一块宽的区域）——真缺口通常在右侧
            if x <= 12:
                conf *= 0.35
            regs.append({"x": x, "y": y0 + y, "w": bw, "h": bh,
                         "conf": round(float(conf), 3), "src": "diff"})
        # 只按 x 排，绝不按 conf 截断：同高度硬过滤交给 _pick_same_height
        regs.sort(key=lambda r: r["x"])
        return regs[:top_n]

    @staticmethod
    def _pick_same_height(cand: list[dict], slice_y: float, slice_h: float,
                          top_n: int = 3) -> list[dict]:
        """硬过滤"与拼图块同高度"，再按贴合度与置信度综合排序。

        东财验证码会同时画出多个缺口：只有一个与拼图块处于同一水平高度，
        其余是不同高度的伪装缺口。拼图块只能水平滑动，故真缺口必与它同高。
        判据：候选 y 区间与 slice y 区间的重叠 ≥ slice 高度的 55%，
        且两者中心 y 偏差 ≤ slice 高度的 35%。
        """
        sy0, sy1 = slice_y, slice_y + slice_h
        sc = (sy0 + sy1) / 2
        kept = []
        for c in cand:
            cy0, cy1 = c["y"], c["y"] + c["h"]
            inter = max(0.0, min(cy1, sy1) - max(cy0, sy0))
            union = max(cy1, sy1) - min(cy0, sy0)
            iou = inter / union if union else 0.0
            overlap = inter / max(1.0, slice_h)
            cdist = abs((cy0 + cy1) / 2 - sc)
            if overlap < 0.55 or cdist > slice_h * 0.35:
                continue  # 伪装缺口：与拼图块不在一条高度
            c["height_score"] = round(iou * 2 - cdist / max(1.0, slice_h), 3)
            c["score"] = round(c["height_score"] + c["conf"] * 0.5, 3)
            kept.append(c)
        kept.sort(key=lambda c: c["score"], reverse=True)
        return kept[:top_n]

    # ---------- AI 辅助 ----------
    async def _ai_locate_gap(self, full_bytes, gap_bytes, slice_el, shot_dir) -> int | None:
        """低置信度时构造合成图（完整图+缺口图+滑块+刻度）让 AI 找缺口 x。"""
        try:
            from PIL import Image, ImageDraw
            from io import BytesIO

            full = Image.open(BytesIO(full_bytes)).convert("RGB")
            gap = Image.open(BytesIO(gap_bytes)).convert("RGB")
            if full.size != gap.size:
                gap = gap.resize(full.size)
            W, H = full.size
            try:
                sl_img = Image.open(BytesIO(await slice_el.screenshot(scale="css"))).convert("RGBA")
            except Exception:  # noqa: BLE001
                sl_img = None

            canvas_h = H * 2 + 70 + (sl_img.height if sl_img else 0)
            canvas = Image.new("RGB", (W, canvas_h), "white")
            d = ImageDraw.Draw(canvas)
            canvas.paste(full, (0, 25))
            d.text((2, 5), "FULL", fill="black")
            canvas.paste(gap, (0, H + 55))
            d.text((2, H + 37), "GAP (find hole left-x)", fill="black")
            for x in range(0, W, 20):
                d.line((x, 18, x, 25), fill="red")
                d.text((x, 25), str(x), fill="red")
                d.line((x, H + 48, x, H + 55), fill="red")
                d.text((x, H + 55), str(x), fill="red")
            y0 = H * 2 + 70
            if sl_img:
                canvas.paste(sl_img, (0, y0), sl_img)
            out = shot_dir / "em_slider_ai.png"
            canvas.save(out)

            ai = AIClientAsync()
            result = await ai._post([
                {"role": "system", "content": "你是精确的视觉助手，只输出 JSON。"},
                {"role": "user", "content": [
                    {"type": "text", "text": AI_GAP_PROMPT + f" x 范围 0-{W}。"},
                    {"type": "image_url", "image_url": {"url": ai._image_data_url(out)}},
                ]},
            ])
            import json
            text = str(result.get("text") or "")
            m = None
            import re
            mm = re.search(r"\{[^{}]*\}", text)
            if mm:
                data = json.loads(mm.group(0))
                m = data.get("gap_x")
            if m is None:
                return None
            conf = 0.0
            if mm:
                try:
                    conf = float(json.loads(mm.group(0)).get("confidence", 0))
                except Exception:  # noqa: BLE001
                    pass
            if conf and conf < 0.3:
                log.warning("AI 缺口识别置信度偏低 %.2f", conf)
            log.info("AI 辅助定位缺口 x=%s conf=%.2f", m, conf)
            return int(m)
        except Exception as exc:  # noqa: BLE001
            log.warning("AI 辅助识别缺口失败：%s", exc)
            return None

    # ---------- 成功判定 ----------
    async def _is_success(self, scene) -> bool:
        """成功判定：页面出现"验证成功/验证通过"提示即为通过。

        说明：验证码实际 iframe 嵌套在东财站点内，独立测试页没有真实登录会话，
        checkuser 接口恒返回 block:true，不可作为判定依据。这里只认页面上的正向
        文本提示（em_init_guide_tip / em_top_tip / 成功 class）。
        """
        SUCCESS_WORDS = ("验证成功", "验证通过", "验证成功！", "校验成功", "滑动成功")
        # 1) 可见提示元素的文本
        for sel in (self.TIP_SEL, ".em_top_tip", ".em_init_guide_tip"):
            try:
                loc = scene.locator(sel)
                if (await loc.count()) == 0:
                    continue
                for i in range(min((await loc.count()), 3)):
                    if not await loc.nth(i).is_visible(timeout=200):
                        continue
                    txt = (await loc.nth(i).inner_text(timeout=300) or "").strip()
                    if any(w in txt for w in SUCCESS_WORDS):
                        return True
            except Exception:  # noqa: BLE001
                continue
        # 2) 成功 class（如 em_holder 出现 show-success / success 状态）
        try:
            for sel in (self.HOLDER_SEL, ".em_widget", ".em_init"):
                loc = scene.locator(sel).first
                if (await loc.count()) == 0:
                    continue
                cls = (await loc.get_attribute("class") or "").lower()
                if "success" in cls:
                    return True
        except Exception:  # noqa: BLE001
            pass
        return False

    # ---------- 人工中转模式 ----------
    MANUAL_INSTRUCTION = (
        "东方财富滑块人工验证：图片已标注坐标网格，顶部/左侧红色数字是像素刻度。\n"
        "请找出与【左侧白色边框拼图块】处在同一水平高度的深色缺口洞，"
        "填写它左边缘的 x 坐标（整数，例如 152）。\n"
        "注意：左侧 x≈10 的白框是拼图块本身；其它高度的方块是伪装缺口，都不要填。\n"
        "也可直接填 dx:140 指定拖动距离（像素）。只提交一个数字即可。"
    )

    async def solve_manual(self, timeout: int = 300, max_attempts: int = 3,
                     grid_step: int = 20) -> bool:
        """人工中转验证：页面叠加坐标网格 → 标注图推中转/发通知 → 等回填 → 拟人拖动。

        每次尝试都新建独立中转任务（新图 + 固定中转地址，页面刷新后展示最新任务并获取新 seed），
        同一页面不刷新时同一 seed 仅接受一次提交；刷新页面获取新 seed 后可再次提交。
        """
        import uuid

        from ..manual_grid import draw_chess_grid
        from ..notify import notify_manual_verification
        from ..relay import build_relay_link, get_hub

        hub = get_hub()
        data_dir = PROJECT_ROOT / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        await self._close_overlay()
        attempts = max(1, int(max_attempts))
        for attempt in range(1, attempts + 1):
            scene = await self._scene()
            if scene is None:
                log.warning("人工验证：未找到验证码容器")
                return False
            knob = scene.locator(self.KNOB_SEL).first
            await self._activate(knob)
            box = scene.locator(self.BOX_SEL).first
            try:
                box_box = await box.bounding_box()
                slice_box = await scene.locator(self.SLICE_SEL).first.bounding_box()
                knob_box = await knob.bounding_box()
                if not (box_box and slice_box and knob_box):
                    raise RuntimeError("元素不可见或无边界框")
            except Exception as exc:  # noqa: BLE001
                log.warning("人工验证：获取坐标失败 %s", exc)
                await self._refresh(scene)
                continue

            # 1) 干净截图（不能带页面网格覆盖层，否则与标注图叠加）
            # 默认完整图(fullbg)盖在最上层，直接截图看不到缺口和拼图块；
            # 必须先切换为「缺口图(cut_bg) + 拼图块(slice)」再截。
            await self._clear_page_grid()
            raw = data_dir / f"em_manual_raw_{uuid.uuid4().hex[:8]}.png"
            grid_name = f"em_manual_grid_{uuid.uuid4().hex[:10]}.png"
            grid_path = data_dir / grid_name
            try:
                await self._show_gap_with_slice(scene)
                await box.screenshot(path=str(raw))
                # 网格调淡调细：1px 半透明线 + 更淡的棋盘格底纹，避免盖住拼图块和缺口
                info = await asyncio.to_thread(
                    draw_chess_grid,
                    raw, grid_path, step=grid_step, major_every=1,
                    major_rgba=(255, 220, 0, 115),
                    light_tile_rgba=(255, 255, 255, 12),
                    dark_tile_rgba=(0, 0, 0, 10),
                    label_bg_rgba=(0, 0, 0, 145),
                    major_width=1,
                    label_font_size=9,
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("人工验证：截图/标注失败 %s", exc)
                await self._restore_layers(scene)
                await self._refresh(scene)
                continue
            finally:
                raw.unlink(missing_ok=True)
            await self._restore_layers(scene)
            width = info["width"]

            # 2) 页面上直接叠加坐标网格线（有头窗口里肉眼可读 x）
            # 保持「缺口图 + 拼图块」可见，人工在窗口里看到的就是标注图同款画面
            await self._show_gap_with_slice(scene)
            await self._draw_page_grid(box_box, step=grid_step)

            # 3) 新建本轮独立中转任务 + 发通知（新链接、新图、全新待提交状态）
            instruction = self.MANUAL_INSTRUCTION + f"（图片 {info['width']}×{info['height']}，x 范围 0-{width}）"
            item = await hub.create_task_async(
                title=f"东方财富滑块人工验证（第 {attempt}/{attempts} 次）",
                instruction=instruction,
                image_url=f"/relay/image/{grid_name}?v={attempt}",
                page_url=self.page.url,
            )
            link = build_relay_link(item.id)
            log.info("人工验证第 %d/%d 次 | 标注图 %s | 链接：%s",
                     attempt, attempts, grid_path, link)
            print(f"[MANUAL] 人工验证链接：{link}", flush=True)
            await asyncio.to_thread(
                notify_manual_verification,
                title=f"东方财富滑块（第 {attempt}/{attempts} 次）",
                instruction=instruction,
                relay_url=link,
                task_id=item.id,
            )

            # 4) 等待人工回填结果
            log.info("等待人工回填缺口 x 坐标（最多 %ss）…", timeout)
            answer = (await hub.wait_for_answer_async(item.id, timeout) or "").strip()
            await self._clear_page_grid()
            await self._restore_layers(scene)
            if not answer:
                log.warning("人工验证第 %d 次等待超时", attempt)
                await self._refresh(scene)
                continue

            kind, value = self._parse_manual_answer(answer, width)
            if value is None:
                log.warning("人工输入无法解析或超出范围：%r", answer)
                await self._refresh(scene)
                continue

            dx = value if kind == "dx" else (box_box["x"] + value) - slice_box["x"] - self.DRAG_OFFSET
            log.info("人工回填 %r → %s=%s，拟人拖动 dx=%.1f", answer, kind, value, dx)
            await human_drag(
                self.page,
                knob_box["x"] + knob_box["width"] / 2,
                knob_box["y"] + knob_box["height"] / 2,
                dx,
                humanize=getattr(self.config, "click_humanize", True),
            )
            await self.page.wait_for_timeout(1500)
            if await self._is_success(scene):
                log.info("人工验证通过（第 %d 次）", attempt)
                return True

            log.warning("人工验证第 %d 次未通过，刷新换图重发", attempt)
            await self._refresh(scene)

        log.warning("人工验证累计 %d 次均未通过", attempts)
        return False

    @staticmethod
    def _parse_manual_answer(answer: str, width: int) -> tuple[str, float | None]:
        """解析人工回填：'152' / 'x=152' / '152,90' → gap_x；'dx:140' → 直接拖动距离。"""
        import re
        s = (answer or "").strip()
        m = re.search(r"(?:dx|drag|距离)\s*[:=]?\s*(-?\d+(?:\.\d+)?)", s, re.I)
        if m:
            v = float(m.group(1))
            return "dx", v if 0 < v < width else None
        m = re.search(r"(-?\d+(?:\.\d+)?)", s)
        if m:
            v = float(m.group(1))
            return "gap_x", v if 0 <= v <= width else None
        return "", None

    async def _draw_page_grid(self, box_box: dict, step: int = 20) -> None:
        """在浏览器页面上直接叠加坐标网格线与 x 刻度（pointer-events:none，不影响拖动）。"""
        try:
            await self.page.evaluate(
                """(a)=>{
                    if(window.__emGrid){window.__emGrid.forEach(d=>d.remove());}
                    window.__emGrid=[];
                    const x0=a.x,y0=a.y,w=a.width,h=a.height,s=a.step;
                    for(let x=0;x<=w;x+=s){
                        const l=document.createElement('div');
                        l.style.cssText='position:fixed;left:'+(x0+x)+'px;top:'+y0+'px;'
                            +'width:1px;height:'+h+'px;background:rgba(255,0,90,.28);'
                            +'pointer-events:none;z-index:2147483000;';
                        document.body.appendChild(l); window.__emGrid.push(l);
                        const t=document.createElement('div'); t.textContent=String(x);
                        t.style.cssText='position:fixed;left:'+(x0+x+1)+'px;top:'+y0+'px;'
                            +'color:#d1004a;background:rgba(255,255,255,.7);font:9px/10px monospace;'
                            +'pointer-events:none;z-index:2147483001;padding:0 1px;';
                        document.body.appendChild(t); window.__emGrid.push(t);
                    }
                    for(let y=0;y<=h;y+=s){
                        const l=document.createElement('div');
                        l.style.cssText='position:fixed;left:'+x0+'px;top:'+(y0+y)+'px;'
                            +'width:'+w+'px;height:1px;background:rgba(255,0,90,.18);'
                            +'pointer-events:none;z-index:2147483000;';
                        document.body.appendChild(l); window.__emGrid.push(l);
                    }
                }""",
                {"x": box_box["x"], "y": box_box["y"], "width": box_box["width"],
                 "height": box_box["height"], "step": step},
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("叠加坐标网格失败：%s", exc)

    async def _clear_page_grid(self) -> None:
        try:
            await self.page.evaluate(
                "()=>{if(window.__emGrid){window.__emGrid.forEach(d=>d.remove());window.__emGrid=[];}}"
            )
        except Exception:  # noqa: BLE001
            pass

    # ---------- 可选依赖 ----------
    @staticmethod
    def _cv():
        try:
            import cv2
            import numpy as np
            return cv2, np
        except Exception:  # noqa: BLE001
            return None, None
