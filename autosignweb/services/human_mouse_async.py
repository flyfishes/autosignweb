"""异步版拟人鼠标操作：贝塞尔曲线轨迹 + 抖动，使用 async playwright 和 asyncio.sleep。"""
from __future__ import annotations

import asyncio
import math
import random

from playwright.async_api import Page


def _bezier(p0: tuple[float, float], p1: tuple[float, float],
            p2: tuple[float, float], p3: tuple[float, float], t: float) -> tuple[float, float]:
    mt = 1 - t
    x = mt**3 * p0[0] + 3 * mt**2 * t * p1[0] + 3 * mt * t**2 * p2[0] + t**3 * p3[0]
    y = mt**3 * p0[1] + 3 * mt**2 * t * p1[1] + 3 * mt * t**2 * p2[1] + t**3 * p3[1]
    return x, y


async def human_move(page: Page, x: float, y: float, *, steps: int = 0, jitter: float = 2.0) -> None:
    """沿贝塞尔曲线从当前位置平滑移动到 (x, y)。"""
    start = getattr(page, "_last_mouse_pos", (x + random.uniform(-300, 300), y + random.uniform(-200, 200)))
    sx, sy = float(start[0]), float(start[1])
    dist = math.hypot(x - sx, y - sy)
    if steps <= 0:
        steps = max(12, min(60, int(dist / 12)))

    dx, dy = x - sx, y - sy
    nx, ny = (-dy, dx)
    norm = math.hypot(nx, ny) or 1.0
    nx, ny = nx / norm, ny / norm
    arc = min(80, dist * 0.18) * random.choice([-1, 1])
    c1 = (sx + dx * 0.3 + nx * arc, sy + dy * 0.3 + ny * arc)
    c2 = (sx + dx * 0.7 + nx * arc * 0.5, sy + dy * 0.7 + ny * arc * 0.5)

    for i in range(1, steps + 1):
        t = i / steps
        eased = t * t * (3 - 2 * t)
        px, py = _bezier((sx, sy), c1, c2, (x, y), eased)
        if i == steps:
            px += random.gauss(0, jitter)
            py += random.gauss(0, jitter)
        await page.mouse.move(px, py)
        await asyncio.sleep(random.uniform(0.008, 0.022))
    page._last_mouse_pos = (x, y)  # type: ignore[attr-defined]


async def human_click(page: Page, x: float, y: float, *, pause_after: float = 0.15,
                      humanize: bool = True) -> None:
    if humanize:
        await human_move(page, x, y)
        await asyncio.sleep(random.uniform(0.08, 0.25))
        cx = x + random.gauss(0, 1.5)
        cy = y + random.gauss(0, 1.5)
    else:
        cx, cy = x, y
        await page.mouse.move(cx, cy)
    await page.mouse.down()
    await asyncio.sleep(random.uniform(0.04, 0.1))
    await page.mouse.up()
    await asyncio.sleep(pause_after)


async def human_drag(page: Page, start_x: float, start_y: float, dx: float, *,
                     humanize: bool = True, hold_ms: int = 0) -> None:
    if not humanize:
        await page.mouse.move(start_x, start_y)
        await page.mouse.down()
        await page.mouse.move(start_x + dx, start_y, steps=6)
        await page.mouse.up()
        return

    await human_move(page, start_x, start_y, steps=25, jitter=1.5)
    await page.mouse.down()
    await asyncio.sleep(random.uniform(0.06, 0.14))

    dist = float(dx)
    if dist <= 0:
        await page.mouse.up()
        await asyncio.sleep(0.2)
        return

    steps = max(20, min(90, int(dist / 4)))
    overshoot = min(random.uniform(2.0, 6.0), dist * 0.08)
    target = dist + overshoot if random.random() < 0.6 else dist

    sx, sy = float(start_x), float(start_y)
    for i in range(1, steps + 1):
        t = i / steps
        eased = t * t * (3 - 2 * t)
        px = sx + target * eased + random.gauss(0, 0.35)
        py = sy + random.gauss(0, 1.2) * (0.3 + 0.7 * math.sin(t * math.pi))
        await page.mouse.move(px, py)
        await asyncio.sleep(random.uniform(0.010, 0.024))

    if target != dist:
        back_steps = max(3, min(9, int(abs(target - dist) / 1.2)))
        for i in range(1, back_steps + 1):
            px = sx + target + (dist - target) * (i / back_steps) + random.gauss(0, 0.3)
            py = sy + random.gauss(0, 0.5)
            await page.mouse.move(px, py)
            await asyncio.sleep(random.uniform(0.012, 0.03))

    await asyncio.sleep(random.uniform(0.06, 0.18))
    if hold_ms:
        await asyncio.sleep(hold_ms / 1000.0)
    await page.mouse.up()
    await asyncio.sleep(random.uniform(0.25, 0.45))


async def human_drag_to(page: Page, start_x: float, start_y: float,
                        end_x: float, end_y: float, *, humanize: bool = True) -> None:
    if not humanize:
        await page.mouse.move(start_x, start_y)
        await page.mouse.down()
        await page.mouse.move(end_x, end_y, steps=10)
        await page.mouse.up()
        return

    await human_move(page, start_x, start_y, steps=22, jitter=1.2)
    await page.mouse.down()
    await asyncio.sleep(random.uniform(0.08, 0.16))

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
        await page.mouse.move(px, py)
        await asyncio.sleep(random.uniform(0.008, 0.02))

    await asyncio.sleep(random.uniform(0.12, 0.28))
    await page.mouse.up()
    page._last_mouse_pos = (end_x, end_y)  # type: ignore[attr-defined]
    await asyncio.sleep(random.uniform(0.25, 0.45))
