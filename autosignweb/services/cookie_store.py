"""Cookie 配置文件解析：支持 JSON（storage_state / Cookie 数组）与 curl 命令。"""
from __future__ import annotations

import json
import re
import shlex
from typing import Any
from urllib.parse import urlparse


class CookieInputError(ValueError):
    """Cookie 输入无法解析或缺少必要字段。"""


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "1", "yes", "y", "on"}:
            return True
        if low in {"false", "0", "no", "n", "off", ""}:
            return False
    return default


def _as_expires(value: Any) -> int | float:
    if value is None or value == "":
        return -1
    try:
        num = float(value)
        if num < 0:
            return -1
        return int(num) if num.is_integer() else num
    except (TypeError, ValueError):
        return -1


def _normalize_same_site(value: Any) -> str:
    mapping = {
        "strict": "Strict",
        "lax": "Lax",
        "none": "None",
        "no_restriction": "None",
        "unspecified": "Lax",
        "": "Lax",
    }
    return mapping.get(str(value or "").strip().lower(), "Lax")


def _normalize_url(url: str) -> str:
    raw = (url or "").strip()
    if raw and "://" not in raw:
        raw = f"https://{raw}"
    return raw


def _host_from_url(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _normalize_cookie(cookie: Any, index: int, fallback_url: str) -> dict[str, Any]:
    if not isinstance(cookie, dict):
        raise CookieInputError(f"第 {index + 1} 条 Cookie 必须是对象")
    name = cookie.get("name")
    if name is None or not str(name).strip():
        raise CookieInputError(f"第 {index + 1} 条 Cookie 缺少 name")

    value = cookie.get("value", "")
    if value is None:
        value = ""
    if not isinstance(value, str):
        value = str(value)

    cookie_url = _normalize_url(str(cookie.get("url") or ""))
    domain = str(cookie.get("domain") or "").strip()
    if not domain:
        domain = _host_from_url(cookie_url) or _host_from_url(fallback_url)
        if not domain:
            raise CookieInputError(
                f"第 {index + 1} 条 Cookie（{name}）缺少 domain，且无法从站点 URL 推断"
            )

    path = str(cookie.get("path") or "/").strip() or "/"
    scheme_url = cookie_url or _normalize_url(fallback_url)
    expires = _as_expires(
        cookie.get("expires", cookie.get("expirationDate", cookie.get("expiration_date")))
    )
    http_only = _as_bool(cookie.get("httpOnly", cookie.get("http_only", False)), False)
    secure = _as_bool(cookie.get("secure"), urlparse(scheme_url).scheme == "https")
    same_site = _normalize_same_site(cookie.get("sameSite", cookie.get("same_site")))

    return {
        "name": str(name).strip(),
        "value": value,
        "domain": domain,
        "path": path,
        "expires": expires,
        "httpOnly": http_only,
        "secure": secure,
        "sameSite": same_site,
    }


def _parse_cookie_pairs(text: str) -> list[dict[str, Any]]:
    pairs: dict[str, str] = {}
    for part in (text or "").split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        if name:
            pairs[name] = value.strip()
    return [{"name": name, "value": value} for name, value in pairs.items()]


def _looks_like_curl(text: str) -> bool:
    return re.match(r"^\s*curl(?:\.exe)?\b", text or "", re.I) is not None


def _cookie_header_value(header: str) -> str:
    if ":" not in (header or ""):
        return ""
    name, value = header.split(":", 1)
    if name.strip().lower() != "cookie":
        return ""
    return value.strip()


def _parse_curl_command(text: str) -> tuple[list[dict[str, Any]], str]:
    cleaned = re.sub(r"\\\r?\n", " ", text)
    cleaned = re.sub(r"\^\r?\n", " ", cleaned)
    try:
        tokens = shlex.split(cleaned, posix=True)
    except ValueError as exc:
        raise CookieInputError(f"curl 命令解析失败：{exc}") from exc
    if not tokens:
        raise CookieInputError("curl 命令为空")

    cookie_parts: list[str] = []
    url = ""
    i = 1
    while i < len(tokens):
        token = tokens[i]
        low = token.lower()
        if token in {"-H", "--header"} and i + 1 < len(tokens):
            value = _cookie_header_value(tokens[i + 1])
            if value:
                cookie_parts.append(value)
            i += 2
            continue
        if low.startswith("--header="):
            value = _cookie_header_value(token.split("=", 1)[1])
            if value:
                cookie_parts.append(value)
            i += 1
            continue
        if token.startswith("-H") and len(token) > 2:
            value = _cookie_header_value(token[2:])
            if value:
                cookie_parts.append(value)
            i += 1
            continue
        if token in {"-b", "--cookie"} and i + 1 < len(tokens):
            value = tokens[i + 1].strip()
            if "=" in value:
                cookie_parts.append(value)
            i += 2
            continue
        if low.startswith("--cookie="):
            value = token.split("=", 1)[1].strip()
            if "=" in value:
                cookie_parts.append(value)
            i += 1
            continue
        if token.startswith("-b") and len(token) > 2:
            value = token[2:].strip()
            if "=" in value:
                cookie_parts.append(value)
            i += 1
            continue
        if token == "--url" and i + 1 < len(tokens):
            if not url:
                url = tokens[i + 1]
            i += 2
            continue
        if low.startswith("--url="):
            if not url:
                url = token.split("=", 1)[1]
            i += 1
            continue
        if not url and (low.startswith("http://") or low.startswith("https://")):
            url = token
        i += 1

    if not cookie_parts:
        raise CookieInputError(
            "curl 命令中未找到 Cookie，请使用 -H 'Cookie: name=value' 或 -b 'name=value'"
        )
    cookies = _parse_cookie_pairs("; ".join(cookie_parts))
    if not cookies:
        raise CookieInputError("Cookie 字符串中没有有效的 name=value")
    return cookies, _normalize_url(url)


def _parse_json_input(text: str) -> tuple[list[Any], list[Any]]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CookieInputError(f"Cookie JSON 解析失败：{exc}") from exc

    origins: list[Any] = []
    if isinstance(data, list):
        return data, origins
    if isinstance(data, dict):
        if isinstance(data.get("cookies"), list):
            raw_origins = data.get("origins")
            if isinstance(raw_origins, list):
                origins = raw_origins
            return data["cookies"], origins
        if "name" in data and "value" in data:
            return [data], origins
        cookies: list[dict[str, Any]] = []
        for key, value in data.items():
            if isinstance(value, (dict, list)):
                raise CookieInputError("无法识别的 Cookie JSON 结构")
            cookies.append({"name": key, "value": value})
        if cookies:
            return cookies, origins
    raise CookieInputError("无法识别的 Cookie JSON 结构（需要 cookies 数组或 Cookie 数组）")


def parse_cookie_input(text: str, site_url: str = "") -> dict[str, list[Any]]:
    """解析 JSON / curl 输入并转换为 Playwright storage_state 结构。

    Returns:
        {"cookies": [...], "origins": [...]}
    """
    raw = (text or "").strip()
    if not raw:
        raise CookieInputError("Cookie 输入不能为空")
    fallback_url = _normalize_url(site_url)
    origins: list[Any] = []

    if _looks_like_curl(raw):
        cookie_list, curl_url = _parse_curl_command(raw)
        default_url = curl_url or fallback_url
    elif raw.startswith(("[", "{")):
        cookie_list, origins = _parse_json_input(raw)
        default_url = fallback_url
    else:
        cookie_list = _parse_cookie_pairs(raw)
        if not cookie_list:
            raise CookieInputError("无法识别 Cookie 输入，请提供 JSON 或 curl 命令")
        default_url = fallback_url

    if not isinstance(cookie_list, list) or not cookie_list:
        raise CookieInputError("未找到可用的 Cookie")
    normalized = [
        _normalize_cookie(cookie, i, default_url) for i, cookie in enumerate(cookie_list)
    ]
    return {"cookies": normalized, "origins": origins}


def inspect_cookie_state(raw: str) -> tuple[list[dict[str, Any]], list[Any], str]:
    """读取已有 Cookie 文件内容；返回 (cookies, origins, error)。"""
    if not (raw or "").strip():
        return [], [], "Cookie 文件为空"
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return [], [], f"Cookie JSON 解析失败：{exc}"
    if isinstance(data, list):
        cookies, origins = data, []
    elif isinstance(data, dict) and isinstance(data.get("cookies"), list):
        cookies = data["cookies"]
        raw_origins = data.get("origins")
        origins = raw_origins if isinstance(raw_origins, list) else []
    else:
        return [], [], "无法识别的 Cookie 文件结构"
    if not all(isinstance(c, dict) for c in cookies):
        return [], origins, "Cookie 数组包含非对象元素"
    return cookies, origins, ""
