# -*- coding: utf-8 -*-
"""东方财富滑块验证码 —— 人工中转验证测试。

流程：打开验证码页面 → 页面上直接叠加坐标网格线（肉眼可读 x）→ 生成带 x 刻度的
标注图 → 创建中转任务并发送 Webhook 通知（含 relay_url）→ 等待人工在中转页回填
缺口 x 坐标（或 dx:距离）→ 拟人慢速拖动 → 判定"验证成功"。

用法（项目根目录执行）：
    python tools/manual_verify_em_slider.py
    python tools/manual_verify_em_slider.py --timeout 600 --attempts 2
    python tools/manual_verify_em_slider.py --headless --hold 0

人工回填格式：
    152          缺口左边缘 x 坐标（脚本自动换算拖动距离）
    x=152        同上
    152,90       取第一个数作为 x
    dx:140       直接指定拖动距离（像素）

前置条件：中转站 Web 服务需可访问（本机 127.0.0.1:8000 或 .env 中配置的公网隧道）。
未启动时请另开终端执行：python -m autosignweb.main
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from playwright.sync_api import sync_playwright  # noqa: E402

from autosignweb.core.models import CaptchaConfig  # noqa: E402
from autosignweb.services.relay import probe_relay_base, public_base_url  # noqa: E402
from autosignweb.services.verification.em_slider import EMSliderHandler  # noqa: E402

DEFAULT_URL = "https://i.eastmoney.com/websitecaptcha/slidervalid"


def main() -> int:
    ap = argparse.ArgumentParser(description="东方财富滑块人工中转验证测试")
    ap.add_argument("--url", default=DEFAULT_URL, help="验证码页面地址")
    ap.add_argument("--headless", action="store_true", help="无头模式（默认有头）")
    ap.add_argument("--timeout", type=int, default=300, help="等待人工回填秒数（默认 300）")
    ap.add_argument("--attempts", type=int, default=3, help="最多重发次数（默认 3）")
    ap.add_argument("--step", type=int, default=20, help="坐标网格间距 px（默认 20）")
    ap.add_argument("--hold", type=int, default=30, help="结束后保持窗口秒数（默认 30）")
    ap.add_argument("--local", action="store_true",
                    help="强制使用本机中转地址 http://127.0.0.1:8000（隧道过期时用）")
    ap.add_argument("--base", default="",
                    help="强制指定固定中转站基地址，覆盖 .env 的 RELAY_* 中转配置")
    args = ap.parse_args()

    # 覆盖中转配置（config.env 会优先读取运行期 os.environ 覆盖值）
    if args.local:
        os.environ["RELAY_TUNNEL_PRIORITY"] = "local"
        os.environ["RELAY_LOCAL_BASE_URL"] = "http://127.0.0.1:8000"
    elif args.base.strip():
        os.environ["RELAY_TUNNEL_PRIORITY"] = "fixed"
        os.environ["RELAY_FIXED_PUBLIC_URLS"] = args.base.strip().rstrip("/")

    base = public_base_url()
    probe = probe_relay_base(base, timeout=3)
    print(f"[INFO] 中转站基地址：{base}  ({'OK' if probe['ok'] else '不可达 ' + str(probe.get('error'))})",
          flush=True)
    if not probe["ok"]:
        print("[WARN] 中转页当前不可访问，请先启动服务：python -m autosignweb.main", flush=True)
        if not args.local:
            print("[WARN] 公网场景请确认隧道有效并更新 .env 的 RELAY_TEMP_PUBLIC_URLS；"
                  "本机测试可加 --local", flush=True)
    print(f"[INFO] URL={args.url} headless={args.headless} timeout={args.timeout}s "
          f"attempts={args.attempts} step={args.step}px", flush=True)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            channel="chrome",
            headless=args.headless,
            args=["--disable-gpu", "--start-maximized"],
        )
        page = browser.new_page(
            ignore_https_errors=True,
            viewport={"width": 1280, "height": 720},
            device_scale_factor=1,
        )
        page.goto(args.url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(5000)
        print("[INFO] 页面已打开，即将标注坐标网格并发送人工验证链接", flush=True)

        handler = EMSliderHandler(page, CaptchaConfig())
        result = handler.solve_manual(
            timeout=args.timeout,
            max_attempts=args.attempts,
            grid_step=args.step,
        )
        print(f"[RESULT] solve_manual() = {result}", flush=True)

        try:
            texts = page.evaluate(
                """()=>{const o=[];document.querySelectorAll('[class*=em_]').forEach(e=>{
                    const t=(e.innerText||'').trim(); if(t&&t.length<30)o.push(e.className+' :: '+t);
                });return [...new Set(o)];}"""
            )
            print("[TIPS 最终状态]", flush=True)
            for t in texts[:20]:
                print("   ", t, flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] 读取提示失败：{exc}", flush=True)

        out = ROOT / "data" / "em_manual_final.png"
        out.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(out))
        print(f"[SHOT] {out}", flush=True)

        if args.hold > 0:
            print(f"[INFO] 浏览器保持打开 {args.hold} 秒供人工观察……", flush=True)
            page.wait_for_timeout(args.hold * 1000)
        browser.close()

    print("[DONE]", flush=True)
    return 0 if result else 1


if __name__ == "__main__":
    raise SystemExit(main())
