# -*- coding: utf-8 -*-
"""东方财富滑块验证码 —— 人工/在线验证脚本（异步版）。

直接调用正式处理器 EMSliderHandlerAsync.solve()，走线上完整逻辑（渲染图差分定位缺口
→ 同高度剔除伪装缺口 → 拟人慢速拖动 → 失败刷新 / AI 辅助兜底 → 成功文本判定）。

用法（项目根目录执行）：
    python tools/verify_em_slider.py                  # 默认有头，窗口保持 30 秒
    python tools/verify_em_slider.py --headless       # 无头
    python tools/verify_em_slider.py --rounds 4 --hold 60
    python tools/verify_em_slider.py --url https://i.eastmoney.com/websitecaptcha/slidervalid

参数：
    --url      验证码页面地址（默认东财独立测试页；真实站点通常是 iframe 嵌套页）
    --headless 无头模式（默认有头，便于人工观察拖动过程）
    --rounds   最大尝试轮数（默认 6，范围 1-8）
    --hold     结束后保持浏览器打开的秒数（默认 30，0 表示立即关闭）
    --shots    截图保存目录（默认 data/em_verify；设为 off 可不保存）
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

# 允许从 tools/ 直接运行而无需手工设置 PYTHONPATH
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from playwright.async_api import async_playwright  # noqa: E402

from autosignweb.core.models import CaptchaConfig  # noqa: E402
from autosignweb.services.verification.em_slider_async import EMSliderHandlerAsync  # noqa: E402

DEFAULT_URL = "https://i.eastmoney.com/websitecaptcha/slidervalid"


async def main() -> int:
    ap = argparse.ArgumentParser(description="东方财富滑块验证码人工验证（异步）")
    ap.add_argument("--url", default=DEFAULT_URL, help="验证码页面地址")
    ap.add_argument("--headless", action="store_true", help="无头模式（默认有头）")
    ap.add_argument("--rounds", type=int, default=6, help="最大尝试轮数 1-8（默认 6）")
    ap.add_argument("--hold", type=int, default=30, help="结束后保持浏览器秒数（默认 30）")
    ap.add_argument("--shots", default="data/em_verify", help="截图目录，off 关闭")
    args = ap.parse_args()

    rounds = max(1, min(8, args.rounds))
    cfg = CaptchaConfig()
    # solve() 内部 max_retries = clamp(ai_click_max_retries + 4, 1, 8)
    cfg.ai_click_max_retries = max(0, rounds - 4)

    shot_dir = None
    if args.shots.lower() != "off":
        shot_dir = ROOT / args.shots
        shot_dir.mkdir(parents=True, exist_ok=True)

    print(f"[INFO] URL={args.url}", flush=True)
    print(f"[INFO] headless={args.headless} rounds={rounds} hold={args.hold}s", flush=True)

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            channel="",
            headless=args.headless,
            args=["--disable-gpu", "--start-maximized"],
        )
        page = await browser.new_page(
            ignore_https_errors=True,
            viewport={"width": 1280, "height": 720},
            device_scale_factor=1,
        )
        await page.goto(args.url, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(5000)
        print("[INFO] 页面已打开，开始调用 solve()（观察浏览器窗口）", flush=True)

        handler = EMSliderHandlerAsync(page, cfg)
        result = await handler.solve()
        print(f"[RESULT] solve() = {result}", flush=True)

        # 打印页面上所有提示文案，便于人工确认
        try:
            texts = await page.evaluate(
                """()=>{const o=[];document.querySelectorAll('[class*=em_]').forEach(e=>{
                    const t=(e.innerText||'').trim(); if(t&&t.length<30)o.push(e.className+' :: '+t);
                });return [...new Set(o)];}"""
            )
            print("[TIPS 最终状态]", flush=True)
            for t in texts[:20]:
                print("   ", t, flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] 读取提示失败：{exc}", flush=True)

        if shot_dir:
            out = shot_dir / "final.png"
            await page.screenshot(path=str(out))
            print(f"[SHOT] {out}", flush=True)

        if args.hold > 0:
            print(f"[INFO] 浏览器保持打开 {args.hold} 秒供人工观察……", flush=True)
            await page.wait_for_timeout(args.hold * 1000)
        await browser.close()

    print("[DONE]", flush=True)
    return 0 if result else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))