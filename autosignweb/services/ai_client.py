"""OpenAI 兼容 API 客户端：文本/视觉识别，用于 AI 元素定位与验证码识别。

通过环境变量配置，兼容 OpenAI / DeepSeek / 通义 / Ollama 等：
  AI_API_KEY, AI_BASE_URL, AI_MODEL
"""
from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from typing import Any

import httpx

from ..core.config import env
from ..core.logger import get_logger

log = get_logger()


def ai_available() -> bool:
    """是否已配置可用的 AI_API_KEY（用于 strategy=auto 判断是否先走 AI）。"""
    key = (env("AI_API_KEY", "") or "").strip()
    return bool(key) and not key.startswith("sk-xxx")


_SYSTEM_PROMPT = (
    "You are a precise web automation assistant. "
    "Always respond with valid JSON only, no markdown fences, no extra text."
)


def _extract_json(text: str) -> dict[str, Any]:
    """从模型输出中稳健提取 JSON（容忍 ```json 包裹、坐标键名缺失等畸形）。"""
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            candidate = m.group(0)
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                # 视觉模型偶发把 "y": 678 写成 678（键名缺失），修复后重试
                fixed = re.sub(
                    r'("x"\s*:\s*-?\d+)\s*,\s*(-?\d+)\s*,',
                    r'\1, "y": \2,',
                    candidate,
                )
                try:
                    return json.loads(fixed)
                except json.JSONDecodeError:
                    pass
    # 兜底：从任意文本里正则挖出 {x,y} 坐标对，组装成 clicks
    clicks = []
    for m in re.finditer(r'\{\s*"x"\s*:\s*(-?\d+)[^}]*?"y"\s*:\s*(-?\d+)', text):
        clicks.append({"x": int(m.group(1)), "y": int(m.group(2)), "label": ""})
    if not clicks:
        for m in re.finditer(r'"x"\s*:\s*(-?\d+)\s*,\s*(-?\d+)', text):
            clicks.append({"x": int(m.group(1)), "y": int(m.group(2)), "label": ""})
    if clicks:
        return {"found": True, "clicks": clicks}
    return {}


class AIClient:
    def __init__(self) -> None:
        self.api_key = env("AI_API_KEY", "")
        self.base_url = env("AI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        self.model = env("AI_MODEL", "gpt-4o-mini")
        self.timeout = 120.0

    def _available(self) -> bool:
        if not self.api_key or self.api_key.startswith("sk-xxx"):
            log.warning("AI_API_KEY 未配置，AI 功能不可用")
            return False
        return True

    def _post(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        if not self._available():
            return {}
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": 0,
            # 推理模型（如 qwen4 系列）会先消耗 reasoning_tokens，给足输出预算避免 content 被截断为空
            "max_tokens": 2048,
        }
        try:
            resp = httpx.post(url, headers=headers, json=payload, timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()
            msg = data["choices"][0]["message"]
            content = msg.get("content") or ""
            if not content:
                # 兼容推理模型：content 为空时回退取 reasoning_content
                content = msg.get("reasoning_content") or ""
                if content:
                    log.warning("AI content 为空，回退使用 reasoning_content（可能被 max_tokens 截断）")
            if not content:
                log.warning("AI 返回空内容，usage=%s", data.get("usage"))
                return {}
            return _extract_json(content)
        except Exception as exc:  # noqa: BLE001
            log.error("AI 请求失败：%s", exc)
            return {}

    @staticmethod
    def _image_data_url(image: str | Path) -> str:
        data = Path(image).read_bytes()
        b64 = base64.b64encode(data).decode("ascii")
        return f"data:image/png;base64,{b64}"

    def locate_element(self, screenshot: str | Path, elements: list[dict], prompt: str) -> dict[str, Any]:
        """给定截图与可交互元素清单，让 AI 选出目标元素的 ai_id。

        elements: [{"ai_id": 0, "tag": "button", "text": "每日签到", "rect": {...}}, ...]
        返回: {"found": bool, "ai_id": int, "reason": str}
        """
        elements_json = json.dumps(elements, ensure_ascii=False)
        user_content = [
            {"type": "text", "text": (
                f"任务：{prompt}\n\n"
                "下面是页面截图，以及页面上所有可交互元素的清单（JSON）。"
                "请选择最符合任务描述的元素，返回其 ai_id。\n"
                "只输出 JSON：{\"found\": true/false, \"ai_id\": 数字, \"reason\": \"简短理由\"}\n\n"
                f"元素清单：{elements_json}"
            )},
            {"type": "image_url", "image_url": {"url": self._image_data_url(screenshot)}},
        ]
        result = self._post([
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ])
        log.info("AI 元素定位结果：%s", result)
        return result

    def recognize_captcha(self, image: str | Path, prompt: str) -> str:
        """识别验证码图片，返回文本。"""
        user_content = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": self._image_data_url(image)}},
        ]
        result = self._post([
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ])
        text = str(result.get("text") or result.get("captcha") or result.get("answer") or "").strip()
        log.info("AI 验证码识别结果：%s", text)
        return text

    def recognize_click_targets(
        self,
        image: str | Path,
        prompt: str,
        expect_count: int = 0,
    ) -> list[dict[str, Any]]:
        """识别点选验证码中目标图标的坐标（供拟人点击使用）。

        坐标采用图片内归一化 0-1000 整数，避免图片缩放/不同 DPI 导致的偏差。
        返回：[{"x": 0-1000, "y": 0-1000, "label": "..."}, ...]
        识别失败或无目标时返回空列表，由调用方决定重试/转人工。
        """
        count_hint = f"图中共有 {expect_count} 个目标，请全部找出。" if expect_count > 0 else "目标数量由你根据描述判断。"
        instruction = (
            f"{prompt}\n\n"
            f"{count_hint}\n"
            "请仔细观察图片，找出所有符合描述的目标图标中心点。\n"
            "坐标使用图片宽高的千分比：左上角为 (0,0)，右下角为 (1000,1000)，取整数。\n"
            "严格只输出 JSON：{\"found\": true/false, \"clicks\": [{\"x\": 整数, \"y\": 整数, \"label\": \"目标名称\"}], \"reason\": \"简短说明\"}\n"
            "若一个目标都找不到，返回 {\"found\": false, \"clicks\": [], \"reason\": \"原因\"}。"
        )
        user_content = [
            {"type": "text", "text": instruction},
            {"type": "image_url", "image_url": {"url": self._image_data_url(image)}},
        ]
        result = self._post([
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ])
        return self._parse_clicks(result, expect_count)

    @staticmethod
    def _parse_clicks(result: dict[str, Any], expect_count: int = 0) -> list[dict[str, Any]]:
        """解析并校验模型返回的坐标，过滤非法值。"""
        raw = result.get("clicks") or []
        clicks: list[dict[str, Any]] = []
        for c in raw:
            if not isinstance(c, dict):
                continue
            try:
                x = int(round(float(c.get("x", -1))))
                y = int(round(float(c.get("y", -1))))
            except (TypeError, ValueError):
                continue
            if 0 <= x <= 1000 and 0 <= y <= 1000:
                clicks.append({"x": x, "y": y, "label": str(c.get("label", ""))})
        # 去近似重复点（避免模型重复输出同一目标）
        deduped: list[dict[str, Any]] = []
        for c in clicks:
            if any(abs(c["x"] - d["x"]) < 30 and abs(c["y"] - d["y"]) < 30 for d in deduped):
                continue
            deduped.append(c)
        if expect_count > 0 and len(deduped) > expect_count:
            deduped = deduped[:expect_count]
        log.info("AI 点选坐标识别结果：%s", deduped)
        return deduped
