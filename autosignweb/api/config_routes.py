"""Web 配置管理 API：全局 settings.yaml 与 config/tasks 下的任务/站点配置。"""
from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from apscheduler.triggers.cron import CronTrigger
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ValidationError

from ..core.config import (
    PROJECT_ROOT,
    Settings,
    get_settings,
    reload_config,
    resolve_path,
)
from ..core.models import TaskConfig
from ..services.cookie_store import (
    CookieInputError,
    inspect_cookie_state,
    parse_cookie_input,
)
from ..services.scheduler import refresh_scheduler

router = APIRouter(prefix="/api/config", tags=["config"])


class ContentPayload(BaseModel):
    content: str


class SchedulePayload(BaseModel):
    enabled: bool = False
    cron: str = "0 8 * * *"


class CookiePayload(BaseModel):
    input: str = ""
    content: str = ""
    cookie: str = ""
    site_url: str = ""


def _settings_path() -> Path:
    return PROJECT_ROOT / "config" / "settings.yaml"


def _tasks_dir() -> Path:
    return resolve_path(get_settings().paths.get("tasks_dir", "config/tasks"))


def _task_files() -> list[Path]:
    tasks_dir = _tasks_dir()
    if not tasks_dir.exists():
        return []
    return sorted(tasks_dir.glob("*.yaml")) + sorted(tasks_dir.glob("*.yml"))


def _task_path(filename: str) -> Path:
    name = (filename or "").strip()
    if (
        not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or name != Path(name).name
    ):
        raise HTTPException(status_code=400, detail="文件名非法")
    if Path(name).suffix.lower() not in {".yaml", ".yml"}:
        raise HTTPException(status_code=400, detail="任务配置文件名必须以 .yaml 或 .yml 结尾")
    root = _tasks_dir().resolve()
    path = (root / name).resolve()
    if path.parent != root:
        raise HTTPException(status_code=400, detail="文件路径非法")
    return path


def _cookies_dir() -> Path:
    return resolve_path(get_settings().paths.get("cookies_dir", "cookies"))


def _cookie_path(filename: str) -> Path:
    name = (filename or "").strip()
    if (
        not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or name != Path(name).name
    ):
        raise HTTPException(status_code=400, detail="Cookie 文件名非法")
    if Path(name).suffix.lower() != ".json":
        raise HTTPException(status_code=400, detail="Cookie 文件名必须以 .json 结尾")
    root = _cookies_dir().resolve()
    path = (root / name).resolve()
    if path.parent != root:
        raise HTTPException(status_code=400, detail="Cookie 文件路径非法")
    return path


def _task_cookie_entries() -> dict[str, dict[str, Any]]:
    """聚合任务配置中引用的 cookie_file，保持任务文件顺序。"""
    entries: dict[str, dict[str, Any]] = {}
    for path in _task_files():
        data = _raw_task_data(_read_text(path))
        filename = str(data.get("cookie_file") or "").strip()
        if not filename:
            continue
        entry = entries.setdefault(
            filename,
            {
                "filename": filename,
                "task_names": [],
                "task_urls": [],
                "site_url": "",
            },
        )
        name = str(data.get("name") or path.stem)
        if name not in entry["task_names"]:
            entry["task_names"].append(name)
        url = str(data.get("url") or "").strip()
        if url:
            if url not in entry["task_urls"]:
                entry["task_urls"].append(url)
            if not entry["site_url"]:
                entry["site_url"] = url
    return entries


def _cookie_site_url(entry: dict[str, Any], cookies: list[dict[str, Any]], fallback: str = "") -> str:
    if entry.get("site_url"):
        return str(entry["site_url"])
    if fallback:
        return fallback
    for cookie in cookies:
        domain = str(cookie.get("domain") or "").strip().lstrip(".")
        if domain:
            return f"https://{domain}/"
    return ""


def _cookie_item(entry: dict[str, Any], path: Path) -> dict[str, Any]:
    exists = path.is_file()
    cookies: list[dict[str, Any]] = []
    origins: list[Any] = []
    error = ""
    updated_at = ""
    if exists:
        try:
            cookies, origins, error = inspect_cookie_state(_read_text(path))
            updated_at = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        except Exception as exc:  # noqa: BLE001
            error = str(exc)
    return {
        "filename": path.name,
        "exists": exists,
        "valid": bool(exists and not error),
        "error": error,
        "cookie_count": len(cookies),
        "cookies": cookies,
        "origins": origins,
        "task_names": list(entry.get("task_names") or []),
        "task_urls": list(entry.get("task_urls") or []),
        "site_url": _cookie_site_url(entry, cookies),
        "updated_at": updated_at,
    }


def _format_error(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        parts = []
        for err in exc.errors()[:10]:
            loc = ".".join(str(x) for x in err.get("loc", ()))
            msg = err.get("msg", "校验失败")
            parts.append(f"{loc}: {msg}" if loc else msg)
        return "; ".join(parts)
    return str(exc)


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if content and not content.endswith("\n"):
        content += "\n"
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _parse_task_text(content: str) -> TaskConfig:
    data = yaml.safe_load(content) or {}
    if not isinstance(data, dict):
        raise ValueError("任务配置 YAML 顶层必须是映射（key: value）")
    return TaskConfig.model_validate(data)


def _raw_task_data(content: str) -> dict[str, Any]:
    try:
        data = yaml.safe_load(content) or {}
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _task_item(path: Path, content: str | None = None) -> dict[str, Any]:
    raw = _read_text(path) if content is None else content
    data = _raw_task_data(raw)
    valid = False
    error = ""
    task: TaskConfig | None = None
    try:
        task = _parse_task_text(raw)
        valid = True
    except Exception as exc:  # noqa: BLE001
        error = _format_error(exc)

    login = data.get("login") if isinstance(data.get("login"), dict) else {}
    schedule = data.get("schedule") if isinstance(data.get("schedule"), dict) else {}
    return {
        "filename": path.name,
        "name": task.name if task else str(data.get("name") or path.stem),
        "enabled": bool(task.enabled if task else data.get("enabled", True)),
        "url": task.url if task else str(data.get("url") or ""),
        "login_type": task.login.type.value if task else str(login.get("type") or ""),
        "schedule_enabled": bool(task.schedule.enabled if task else schedule.get("enabled", False)),
        "cron": task.schedule.cron if task else str(schedule.get("cron") or ""),
        "task_timeout": task.task_timeout if task else data.get("task_timeout"),
        "valid": valid,
        "error": error,
    }


def _render_schedule_update(content: str, enabled: bool, cron: str) -> str:
    """替换顶层 schedule 块，保留文件其它注释与内容。"""
    lines = content.splitlines()
    block = [
        "schedule:",
        f"  enabled: {'true' if enabled else 'false'}",
        f"  cron: {json.dumps(cron, ensure_ascii=False)}",
    ]
    start = next(
        (i for i, line in enumerate(lines) if re.match(r"^schedule\s*:", line)),
        None,
    )
    if start is None:
        text = content.rstrip("\n")
        if text:
            text += "\n\n"
        return text + "\n".join(block) + "\n"

    end = len(lines)
    for j in range(start + 1, len(lines)):
        line = lines[j]
        if line and not line[0].isspace() and not line.lstrip().startswith("#"):
            end = j
            break
    # 保留 schedule 与下一个顶层配置之间的空行
    while end > start + 1 and lines[end - 1].strip() == "":
        end -= 1
    new_lines = lines[:start] + block + lines[end:]
    text = "\n".join(new_lines)
    if content.endswith("\n"):
        text += "\n"
    return text


@router.get("/settings")
def get_config_settings():
    path = _settings_path()
    return {
        "ok": True,
        "path": "config/settings.yaml",
        "content": _read_text(path),
    }


@router.put("/settings")
def update_config_settings(payload: ContentPayload):
    content = payload.content or ""
    try:
        data = yaml.safe_load(content) or {}
        if not isinstance(data, dict):
            raise ValueError("settings.yaml 顶层必须是映射（key: value）")
        Settings.model_validate(data)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"settings.yaml 校验失败：{_format_error(exc)}")

    _write_atomic(_settings_path(), content)
    reload_config()
    refresh_scheduler()
    return {"ok": True}


@router.get("/cookies")
def list_config_cookies():
    entries = _task_cookie_entries()
    order = list(entries.keys())
    seen = set(order)
    cookies_dir = _cookies_dir()
    if cookies_dir.exists():
        for path in sorted(cookies_dir.glob("*.json")):
            if path.name in seen:
                continue
            entries[path.name] = {
                "filename": path.name,
                "task_names": [],
                "task_urls": [],
                "site_url": "",
            }
            order.append(path.name)
            seen.add(path.name)

    items: list[dict[str, Any]] = []
    for filename in order:
        entry = entries[filename]
        try:
            path = _cookie_path(filename)
        except HTTPException as exc:
            items.append(
                {
                    "filename": filename,
                    "exists": False,
                    "valid": False,
                    "error": str(exc.detail),
                    "cookie_count": 0,
                    "cookies": [],
                    "origins": [],
                    "task_names": list(entry.get("task_names") or []),
                    "task_urls": list(entry.get("task_urls") or []),
                    "site_url": str(entry.get("site_url") or ""),
                    "updated_at": "",
                }
            )
            continue
        items.append(_cookie_item(entry, path))
    return {"ok": True, "cookies_dir": str(cookies_dir), "cookies": items}


@router.get("/cookies/{filename}")
def get_config_cookie(filename: str):
    path = _cookie_path(filename)
    if not path.exists():
        raise HTTPException(status_code=404, detail="Cookie 文件不存在")
    entry = _task_cookie_entries().get(
        path.name,
        {"filename": path.name, "task_names": [], "task_urls": [], "site_url": ""},
    )
    item = _cookie_item(entry, path)
    item.update({"ok": True, "path": str(path), "content": _read_text(path)})
    return item


@router.put("/cookies/{filename}")
def save_config_cookie(filename: str, payload: CookiePayload):
    path = _cookie_path(filename)
    raw_input = (
        (payload.input or "").strip()
        or (payload.content or "").strip()
        or (payload.cookie or "").strip()
    )
    if not raw_input:
        raise HTTPException(status_code=400, detail="Cookie 输入不能为空")

    entry = _task_cookie_entries().get(
        path.name,
        {"filename": path.name, "task_names": [], "task_urls": [], "site_url": ""},
    )
    fallback_url = (payload.site_url or "").strip() or str(entry.get("site_url") or "")
    existing_origins: list[Any] = []
    if path.exists():
        try:
            existing_cookies, existing_origins, _ = inspect_cookie_state(_read_text(path))
        except Exception:  # noqa: BLE001
            existing_cookies = []
        if not fallback_url:
            fallback_url = _cookie_site_url({}, existing_cookies)

    try:
        state = parse_cookie_input(raw_input, site_url=fallback_url)
    except CookieInputError as exc:
        raise HTTPException(status_code=400, detail=f"Cookie 解析失败：{exc}") from exc

    storage_state = {
        "cookies": state["cookies"],
        "origins": state["origins"] or existing_origins,
    }
    content = json.dumps(storage_state, ensure_ascii=False, indent=2)
    _write_atomic(path, content)
    item = _cookie_item(entry, path)
    item.update({"ok": True, "path": str(path), "content": content})
    return item


@router.get("/tasks")
def list_config_tasks():
    items = [_task_item(path) for path in _task_files()]
    return {"ok": True, "tasks_dir": str(_tasks_dir()), "tasks": items}


@router.get("/tasks/{filename}")
def get_config_task(filename: str):
    path = _task_path(filename)
    if not path.exists():
        raise HTTPException(status_code=404, detail="任务配置文件不存在")
    content = _read_text(path)
    return {
        "ok": True,
        "filename": path.name,
        "content": content,
        "task": _task_item(path, content),
    }


@router.put("/tasks/{filename}")
def save_config_task(filename: str, payload: ContentPayload):
    path = _task_path(filename)
    content = payload.content or ""
    try:
        task = _parse_task_text(content)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"任务配置校验失败：{_format_error(exc)}")

    # 任务名必须唯一，否则 get_task(name) 会取到错误文件
    for other in _task_files():
        if other.resolve() == path.resolve():
            continue
        try:
            other_task = _parse_task_text(_read_text(other))
        except Exception:  # noqa: BLE001
            continue
        if other_task.name == task.name:
            raise HTTPException(
                status_code=400,
                detail=f"任务名 {task.name} 已被 {other.name} 使用，请修改 name",
            )

    _write_atomic(path, content)
    reload_config()
    refresh_scheduler()
    return {"ok": True, "filename": path.name, "task": _task_item(path)}


@router.delete("/tasks/{filename}")
def delete_config_task(filename: str):
    path = _task_path(filename)
    if not path.exists():
        raise HTTPException(status_code=404, detail="任务配置文件不存在")
    path.unlink()
    reload_config()
    refresh_scheduler()
    return {"ok": True}


@router.put("/tasks/{filename}/schedule")
def update_config_task_schedule(filename: str, payload: SchedulePayload):
    path = _task_path(filename)
    if not path.exists():
        raise HTTPException(status_code=404, detail="任务配置文件不存在")
    cron = (payload.cron or "").strip()
    try:
        if len(cron.split()) != 5:
            raise ValueError("cron 需要 5 段格式：分 时 日 月 周")
        CronTrigger.from_crontab(cron)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"定时表达式无效：{_format_error(exc)}")

    content = _read_text(path)
    new_content = _render_schedule_update(content, payload.enabled, cron)
    try:
        _parse_task_text(new_content)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"保存后任务配置校验失败：{_format_error(exc)}")

    _write_atomic(path, new_content)
    reload_config()
    refresh_scheduler()
    return {
        "ok": True,
        "filename": path.name,
        "schedule_enabled": payload.enabled,
        "cron": cron,
    }
