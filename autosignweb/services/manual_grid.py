"""人工坐标图片验证码辅助：给验证码截图叠加棋盘格栅线 + 解析人工输入的坐标。

坐标约定：
  - 原点 = 截图区域左上角 (0, 0)，x 向右、y 向下
  - 单位 = 截图对应页面区域的 CSS 像素（1:1，与鼠标点击/拖动坐标一致）
  - 栅格间距 grid_step 像素 = 页面同样像素数，人工直接按刻度读数即可

人工输入格式（宽松解析）：
  - 点选：`x,y`；多个目标用 `;` 或换行分隔，如 `120,80; 260,150`
  - 拖动：`起点x,起点y -> 终点x,终点y`（也接受 `;` / 空格分隔两组坐标）
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Literal

from PIL import Image, ImageDraw, ImageFont

# 一对坐标：兼容半角/全角逗号、空格分隔
_PAIR_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*[,，;；\s]\s*(-?\d+(?:\.\d+)?)")

# 棋盘格半透明叠色（不遮住验证码细节，同时让网格区域可区分）
_LIGHT_TILE = (255, 255, 255, 34)
_DARK_TILE = (0, 0, 0, 28)
_MINOR_LINE = (255, 255, 255, 120)
_MAJOR_LINE = (255, 214, 0, 235)
_LABEL_BG = (0, 0, 0, 165)
_LABEL_FG = (255, 255, 255, 255)


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for name in ("arial.ttf", "DejaVuSans.ttf", "segoeui.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:  # noqa: BLE001
            continue
    try:
        return ImageFont.load_default(size=size)
    except Exception:  # noqa: BLE001
        return ImageFont.load_default()


def draw_chess_grid(
    src: str | Path,
    dst: str | Path,
    *,
    step: int = 50,
    major_every: int = 5,
    minor_rgba: tuple[int, int, int, int] = _MINOR_LINE,
    major_rgba: tuple[int, int, int, int] = _MAJOR_LINE,
    light_tile_rgba: tuple[int, int, int, int] = _LIGHT_TILE,
    dark_tile_rgba: tuple[int, int, int, int] = _DARK_TILE,
    label_bg_rgba: tuple[int, int, int, int] = _LABEL_BG,
    minor_width: int = 1,
    major_width: int = 2,
    label_font_size: int | None = None,
) -> dict:
    """把截图画成带棋盘格栅线的标注图，返回 {width, height, step, major_step}。

    - 棋盘格：相邻格子交替浅色/暗色半透明，便于人工分辨格子
    - 栅线：每 step 像素一条细线；每 major_every 格一条加粗主栅线并标注坐标刻度
    - 刻度：顶部标 x 坐标、左侧标 y 坐标（单位 px，与页面坐标 1:1）
    - 颜色/线宽/字号可通过参数覆盖（默认保持原有风格，调用方可按需调淡）
    """
    step = max(8, int(step))
    major_every = max(1, int(major_every))
    major_step = step * major_every

    im = Image.open(src).convert("RGBA")
    w, h = im.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay, "RGBA")

    # 1) 棋盘格底纹
    cols = math.ceil(w / step)
    rows = math.ceil(h / step)
    for gy in range(rows):
        for gx in range(cols):
            x0, y0 = gx * step, gy * step
            x1, y1 = min(w, x0 + step), min(h, y0 + step)
            draw.rectangle([x0, y0, x1, y1],
                           fill=light_tile_rgba if (gx + gy) % 2 == 0 else dark_tile_rgba)

    # 2) 栅线：先画全部细栅线，再画加粗主栅线（保证主线交叉处不被细线覆盖）
    for gx in range(cols + 1):
        if gx % major_every == 0:
            continue
        x = min(w - 1, gx * step)
        draw.line([(x, 0), (x, h)], fill=minor_rgba, width=minor_width)
    for gy in range(rows + 1):
        if gy % major_every == 0:
            continue
        y = min(h - 1, gy * step)
        draw.line([(0, y), (w, y)], fill=minor_rgba, width=minor_width)
    for gx in range(0, cols + 1, major_every):
        x = min(w - 1, gx * step)
        draw.line([(x, 0), (x, h)], fill=major_rgba, width=major_width)
    for gy in range(0, rows + 1, major_every):
        y = min(h - 1, gy * step)
        draw.line([(0, y), (w, y)], fill=major_rgba, width=major_width)

    # 3) 主栅线坐标刻度：顶部 x、左侧 y
    font_size = label_font_size or max(11, min(16, int(step * 0.42)))
    font = _load_font(font_size)

    def _label(x: int, y: int, text: str) -> None:
        bbox = draw.textbbox((0, 0), text, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        lx = min(max(x, 0), max(0, w - tw - 4))
        ly = min(max(y, 0), max(0, h - th - 4))
        draw.rectangle([lx, ly, lx + tw + 4, ly + th + 4], fill=label_bg_rgba)
        draw.text((lx + 2 - bbox[0], ly + 2 - bbox[1]), text, font=font, fill=_LABEL_FG)

    for gx in range(0, cols + 1, major_every):
        x = min(w - 1, gx * step)
        _label(x + 2, 2, str(x))
    for gy in range(0, rows + 1, major_every):
        y = min(h - 1, gy * step)
        _label(2, y + 2, str(y))

    out = Image.alpha_composite(im, overlay).convert("RGB")
    dst_path = Path(dst)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    out.save(dst_path)
    return {"width": w, "height": h, "step": step, "major_step": major_step}


def parse_grid_answer(
    text: str,
    action: Literal["click", "drag"] = "click",
) -> list[tuple[float, float]]:
    """解析人工输入的坐标文本。

    click: 至少 1 组 (x, y)；drag: 必须 2 组（起点、终点）。
    解析失败抛 ValueError（调用方决定重发/计次）。
    """
    raw = (text or "").strip()
    if not raw:
        raise ValueError("坐标内容为空")
    normalized = (
        raw.replace("，", ",")
        .replace("；", ";")
        .replace("－", "-")
        .replace("—", "-")
        .replace("->", ";")
        .replace("=>", ";")
        .replace("→", ";")
    )
    pairs = _PAIR_RE.findall(normalized)
    points = [(float(x), float(y)) for x, y in pairs]
    if action == "drag":
        if len(points) != 2:
            raise ValueError(
                f"拖动需要恰好两组坐标（起点x,起点y -> 终点x,终点y），实际解析到 {len(points)} 组"
            )
    else:
        if not points:
            raise ValueError("未解析到坐标，格式应为 x,y（多目标用 ; 分隔）")
        if len(points) > 10:
            raise ValueError(f"坐标数量过多（{len(points)}），最多支持 10 个")
    return points


def parse_drag_pairs(
    text: str,
) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """解析拖动坐标，支持多组拖动。

    推荐格式（每组拖动用箭头连接起点/终点，多组用分号或换行分隔）：
        `40,170 -> 250,60; 80,300 -> 300,120`
    兼容无箭头的偶数个坐标顺序配对：`40,170 250,60 80,300 300,120`。
    解析失败抛 ValueError。
    """
    raw = (text or "").strip()
    if not raw:
        raise ValueError("坐标内容为空")
    norm = (
        raw.replace("，", ",")
        .replace("；", ";")
        .replace("－", "-")
        .replace("—", "-")
        .replace("→", "->")
        .replace("=>", "->")
    )
    result: list[tuple[tuple[float, float], tuple[float, float]]] = []

    def _one_pair(seg: str) -> tuple[float, float]:
        found = _PAIR_RE.findall(seg)
        if len(found) != 1:
            raise ValueError(f"每组拖动需要恰好一组坐标，实际解析到 {len(found)} 组：{seg!r}")
        return float(found[0][0]), float(found[0][1])

    if "->" in norm:
        for seg in re.split(r"[\n;]+", norm):
            seg = seg.strip()
            if not seg:
                continue
            parts = seg.split("->")
            if len(parts) != 2:
                raise ValueError(
                    f"每组拖动只能包含一个箭头（起点 -> 终点），实际 {len(parts) - 1} 个：{seg!r}"
                )
            result.append((_one_pair(parts[0]), _one_pair(parts[1])))
    else:
        found = _PAIR_RE.findall(norm)
        if len(found) < 2 or len(found) % 2 != 0:
            raise ValueError(
                f"拖动需要成对的起点/终点坐标，实际解析到 {len(found)} 组"
            )
        for i in range(0, len(found), 2):
            result.append(
                (
                    (float(found[i][0]), float(found[i][1])),
                    (float(found[i + 1][0]), float(found[i + 1][1])),
                )
            )

    if not result:
        raise ValueError("未解析到拖动坐标")
    if len(result) > 5:
        raise ValueError(f"拖动组数过多（{len(result)}），最多支持 5 组")
    return result


def default_instruction(action: Literal["click", "drag"], width: int, height: int, step: int) -> str:
    """按动作类型生成中转页说明文字。"""
    grid_info = f"图中叠加了 {step}px 间距的棋盘格栅线（黄色主线标有坐标刻度），坐标单位为像素，左上角为 (0,0)。"
    if action == "drag":
        return (
            f"{grid_info} 请找出需要拖动的起点（如角色/滑块/拼图块中心）和拖动终点（如对应位置/缺口中心），"
            "每组拖动按「起点x,起点y -> 终点x,终点y」格式填写；多组拖动用分号或换行分隔，"
            "例如：40,170 -> 250,60; 80,300 -> 300,120。程序会按顺序拖动后提交；"
            "若验证未通过会自动重新截图并发送新链接。"
        )
    return (
        f"{grid_info} 请按说明确定需要点击的目标中心坐标，"
        "按「x,y」格式填入下方输入框并提交；多个目标用分号分隔，如：120,80; 260,150。"
        "程序会按坐标依次点击；若验证未通过会自动重新截图并发送新链接。"
    )
