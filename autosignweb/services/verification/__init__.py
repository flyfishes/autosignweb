"""可扩展多类型验证码处理框架。

- base.BaseChallengeHandler      处理器抽象基类（detect/solve）
- cloudflare_click.CloudflareClickHandler Cloudflare Turnstile 点击验证（成功图标/token 判定，可衔接其它验证）
- geetest_click.GeetestClickHandler   极验点选（AI 视觉坐标 + 顺序拟人点击 + 换图重识别）
- tc_slider.TcSliderPuzzleHandler     腾讯 TCaptcha 滑块拼图（AI 找缺口 + 拟人拖拽）
- manual_grid_relay.ManualGridHandler 人工坐标图片验证（棋盘格栅线截图 → 人工回填坐标 → 程序点击/拖动，3 次重试/15 分钟超时）
- registry.HANDLERS / build_handlers  注册表与按配置实例化（按 category=ai/manual 筛选）
- orchestrator.ChallengeOrchestrator  多验证串联编排（自动检测 → 依次处理 → 复检）
- strategy.detect_challenge / solve_challenges  按 captcha.strategy（ai/manual/auto）调度：
  auto=有 AI_API_KEY 先 AI（最多 ai_max_attempts 次），无 key 或 AI 3 次失败自动转人工

新增验证类型：实现 BaseChallengeHandler 子类 → 在 registry.HANDLERS 注册 →
配置 captcha.challenge_types 可指定启用顺序（strategy: auto / ai_click 启用编排）。
"""
from __future__ import annotations

from .base import BaseChallengeHandler
from .cloudflare_click import CloudflareClickHandler
from .em_slider import EMSliderHandler
from .geetest_click import GeetestClickHandler
from .hcaptcha import HCaptchaHandler, HCaptchaManualHandler
from .manual_grid_relay import ManualGridHandler
from .orchestrator import ChallengeOrchestrator
from .registry import HANDLERS, available_kinds, build_handlers
from .strategy import detect_challenge, is_challenge_strategy, solve_challenges
from .tc_slider import TcSliderPuzzleHandler
from .text_captcha import (
    find_text_captcha,
    solve_text_captcha,
    solve_text_captcha_if_present,
)
from .waf_text import is_waf_text_page, solve_waf_text

__all__ = [
    "BaseChallengeHandler",
    "CloudflareClickHandler",
    "EMSliderHandler",
    "HCaptchaHandler",
    "HCaptchaManualHandler",
    "GeetestClickHandler",
    "TcSliderPuzzleHandler",
    "ManualGridHandler",
    "ChallengeOrchestrator",
    "HANDLERS",
    "available_kinds",
    "build_handlers",
    "detect_challenge",
    "is_challenge_strategy",
    "solve_challenges",
    "is_waf_text_page",
    "solve_waf_text",
    "find_text_captcha",
    "solve_text_captcha",
    "solve_text_captcha_if_present",
]
