"""拟人鼠标操作：用贝塞尔曲线轨迹 + 抖动替代机械点击。

极验等行为检测会分析鼠标移动轨迹是否"像人"：
  - 真人移动是平滑曲线，有加速度、有轻微抖动、不会瞬间跳点
  - 机械 click(x,y) 是瞬间定位，容易被判为自动化

本模块提供：
  - human_move(page, x, y)：沿贝塞尔曲线分步移动，带抖动
  - human_click(page, x, y)：拟人移动后点击，点击点做亚像素散布
"""
from __future__ import annotations

import math
import random
import time

from playwright.sync_api import Page


def _bezier(p0: tuple[float, float], p1: tuple[float, float],
            p2: tuple[float, float], p3: tuple[float, float], t: float) -> tuple[float, float]:
    """三次贝塞尔曲线取点。"""
    mt = 1 - t
    x = mt**3 * p0[0] + 3 * mt**2 * t * p1[0] + 3 * mt * t**2 * p2[0] + t**3 * p3[0]
    y = mt**3 * p0[1] + 3 * mt**2 * t * p1[1] + 3 * mt * t**2 * p2[1] + t**3 * p3[1]
    return x, y


def human_move(page: Page, x: float, y: float, *, steps: int = 0, jitter: float = 2.0) -> None:
    """沿贝塞尔曲线从当前位置平滑移动到 (x, y)。

    steps: 移动步数，0=按距离自适应（距离越远步数越多）
    jitter: 终点附近的高斯抖动像素，模拟人手细微晃动
    """
    # 读取当前鼠标位置（Playwright 无直接 API，用初始点近似；连续点击时用上次终点）
    start = getattr(page, "_last_mouse_pos", (x + random.uniform(-300, 300), y + random.uniform(-200, 200)))
    sx, sy = float(start[0]), float(start[1])
    dist = math.hypot(x - sx, y - sy)
    if steps <= 0:
        steps = max(12, min(60, int(dist / 12)))

    # 两个控制点在起终点之间偏移，形成自然弧线
    dx, dy = x - sx, y - sy
    nx, ny = (-dy, dx)  # 垂直方向
    norm = math.hypot(nx, ny) or 1.0
    nx, ny = nx / norm, ny / norm
    arc = min(80, dist * 0.18) * random.choice([-1, 1])
    c1 = (sx + dx * 0.3 + nx * arc, sy + dy * 0.3 + ny * arc)
    c2 = (sx + dx * 0.7 + nx * arc * 0.5, sy + dy * 0.7 + ny * arc * 0.5)

    for i in range(1, steps + 1):
        t = i / steps
        # ease-in-out：起步慢、中间快、临近目标减速
        eased = t * t * (3 - 2 * t)
        px, py = _bezier((sx, sy), c1, c2, (x, y), eased)
        if i == steps:
            px += random.gauss(0, jitter)
            py += random.gauss(0, jitter)
        page.mouse.move(px, py)
        time.sleep(random.uniform(0.008, 0.022))
    page._last_mouse_pos = (x, y)  # type: ignore[attr-defined]


def human_click(page: Page, x: float, y: float, *, pause_after: float = 0.15,
                humanize: bool = True) -> None:
    """拟人点击目标坐标。

    humanize=False 时退化为直接 move+click（用于测试或追求速度）。
    """
    if humanize:
        human_move(page, x, y)
        # 点击前短暂停顿，模拟"看清目标再点"
        time.sleep(random.uniform(0.08, 0.25))
        # 点击点做亚像素散布，避免每次精确命中同一像素
        cx = x + random.gauss(0, 1.5)
        cy = y + random.gauss(0, 1.5)
    else:
        cx, cy = x, y
        page.mouse.move(cx, cy)
    page.mouse.down()
    time.sleep(random.uniform(0.04, 0.1))  # 按下到松开的时长
    page.mouse.up()
    time.sleep(pause_after)


def human_drag(page: Page, start_x: float, start_y: float, dx: float, *,
               humanize: bool = True, hold_ms: int = 0) -> None:
    """拟人拖动：按住 (start_x, start_y) 向右拖动 dx 像素（用于滑块拼图验证码）。

    轨迹特征：先慢后快再慢（ease-in-out）、上下轻微抖动、接近终点时小幅过冲再回正、
    松开前短暂停顿 —— 滑块验证(腾讯/极验等)会分析拖拽轨迹与速度，机械瞬移易判失败。
    """
    if not humanize:
        page.mouse.move(start_x, start_y)
        page.mouse.down()
        page.mouse.move(start_x + dx, start_y, steps=6)
        page.mouse.up()
        return

    human_move(page, start_x, start_y, steps=25, jitter=1.5)
    page.mouse.down()
    time.sleep(random.uniform(0.06, 0.14))

    dist = float(dx)
    if dist <= 0:
        page.mouse.up()
        time.sleep(0.2)
        return

    steps = max(20, min(90, int(dist / 4)))
    overshoot = min(random.uniform(2.0, 6.0), dist * 0.08)
    target = dist + overshoot if random.random() < 0.6 else dist

    sx, sy = float(start_x), float(start_y)
    # 主拖动阶段：ease-in-out 曲线（t^2(3-2t)），叠加纵向轻微抖动
    for i in range(1, steps + 1):
        t = i / steps
        eased = t * t * (3 - 2 * t)
        px = sx + target * eased + random.gauss(0, 0.35)
        py = sy + random.gauss(0, 1.2) * (0.3 + 0.7 * math.sin(t * math.pi))
        page.mouse.move(px, py)
        time.sleep(random.uniform(0.010, 0.024))

    # 过冲回正
    if target != dist:
        back_steps = max(3, min(9, int(abs(target - dist) / 1.2)))
        for i in range(1, back_steps + 1):
            px = sx + target + (dist - target) * (i / back_steps) + random.gauss(0, 0.3)
            py = sy + random.gauss(0, 0.5)
            page.mouse.move(px, py)
            time.sleep(random.uniform(0.012, 0.03))

    # 松手前微停顿
    time.sleep(random.uniform(0.06, 0.18))
    if hold_ms:
        time.sleep(hold_ms / 1000.0)
    page.mouse.up()
    time.sleep(random.uniform(0.25, 0.45))


def human_drag_to(page: Page, start_x: float, start_y: float,
                  end_x: float, end_y: float, *, humanize: bool = True) -> None:
    """拟人拖动到任意终点 (end_x, end_y)：用于 hCaptcha「Drag the letter…」类拖拽题。

    与 human_drag 不同，支持任意方向（不只是水平滑块）：按住起点 → 沿贝塞尔曲线
    带抖动移动到终点 → 松手。
    """
    if not humanize:
        page.mouse.move(start_x, start_y)
        page.mouse.down()
        page.mouse.move(end_x, end_y, steps=10)
        page.mouse.up()
        return

    human_move(page, start_x, start_y, steps=22, jitter=1.2)
    page.mouse.down()
    time.sleep(random.uniform(0.08, 0.16))

    dx, dy = end_x - start_x, end_y - start_y
    dist = math.hypot(dx, dy)
    steps = max(18, min(70, int(dist / 5)))
    nx, ny = -dy, dx
    norm = math.hypot(nx, ny) or 1.0
    nx, ny = nx / norm, ny / norm
    arc = min(30, dist * 0.12) * random.choice([-1, 1])
    c1 = (start_x + dx * 0.3 + nx * arc, start_y + dy * 0.3 + ny * arc)
    c2 = (start_x + dx * 0.7 + nx * arc * 0.5, start_y + dy * 0.7 + ny * arc * 0.5)

    for i in range(1, steps + 1):
        t = i / steps
        eased = t * t * (3 - 2 * t)
        px, py = _bezier((start_x, start_y), c1, c2, (end_x, end_y), eased)
        px += random.gauss(0, 0.4)
        py += random.gauss(0, 0.4)
        page.mouse.move(px, py)
        time.sleep(random.uniform(0.008, 0.02))

    # 到达后小幅停顿再松手
    time.sleep(random.uniform(0.12, 0.28))
    page.mouse.up()
    page._last_mouse_pos = (end_x, end_y)  # type: ignore[attr-defined]
    time.sleep(random.uniform(0.25, 0.45))
