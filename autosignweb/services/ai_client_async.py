"""异步版 OpenAI 兼容 API 客户端（供异步版东财滑块处理器使用）。"""
from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import httpx

from ..core.config import env
from ..core.logger import get_logger
from .ai_client import _extract_json

log = get_logger()


class AIClientAsync:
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

    async def _post(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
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
            "max_tokens": 2048,
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(url, headers=headers, json=payload)
                resp.raise_for_status()
                data = resp.json()
            msg = data["choices"][0]["message"]
            content = msg.get("content") or ""
            if not content:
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
