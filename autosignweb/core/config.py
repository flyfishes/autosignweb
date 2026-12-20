"""配置加载：全局 settings.yaml + 任务配置目录 + .env 环境变量。"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field

from .models import TaskConfig

# 项目根目录：autosignweb/core/config.py -> 上三级
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
load_dotenv(PROJECT_ROOT / ".env")


class BrowserSettings(BaseModel):
    headless: bool = True
    slow_mo: int = 0
    viewport: dict[str, int] = Field(default_factory=lambda: {"width": 1366, "height": 768})
    ignore_https_errors: bool = True
    user_agent: str = ""


class Settings(BaseModel):
    browser: BrowserSettings = Field(default_factory=BrowserSettings)
    paths: dict[str, str] = Field(
        default_factory=lambda: {
            "cookies_dir": "cookies",
            "tasks_dir": "config/tasks",
            "logs_dir": "logs",
            "data_dir": "data",
        }
    )
    timeouts: dict[str, int] = Field(
        default_factory=lambda: {
            "page_load": 30,
            "element": 10,
            "login_wait": 15,
            "login_check": 6,
            "manual_relay": 300,
        }
    )
    server: dict[str, Any] = Field(
        default_factory=lambda: {"host": "0.0.0.0", "port": 8000}
    )
    # 消息通知配置（任务完成/失败/人工验证）；结构见 services/notify.py
    notifications: dict[str, Any] = Field(default_factory=dict)


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    data = _read_yaml(PROJECT_ROOT / "config" / "settings.yaml")
    return Settings.model_validate(data)


def resolve_path(p: str) -> Path:
    path = Path(p)
    return path if path.is_absolute() else PROJECT_ROOT / path


def env(name: str, default: str = "") -> str:
    return os.getenv(name, default)


@lru_cache(maxsize=1)
def load_tasks() -> list[TaskConfig]:
    """加载 tasks_dir 下所有 .yaml/.yml 任务配置；坏文件跳过不中断。"""
    tasks_dir = resolve_path(get_settings().paths.get("tasks_dir", "config/tasks"))
    tasks: list[TaskConfig] = []
    files = sorted(tasks_dir.glob("*.yaml")) + sorted(tasks_dir.glob("*.yml"))
    for f in files:
        try:
            data = _read_yaml(f)
            if not data:
                continue
            tasks.append(TaskConfig.model_validate(data))
        except Exception as exc:  # noqa: BLE001 - 配置错误不应阻断其它任务
            import logging

            logging.getLogger("autosign").warning("跳过无效任务配置 %s: %s", f.name, exc)
    return tasks


def get_task(name: str) -> TaskConfig | None:
    for task in load_tasks():
        if task.name == name:
            return task
    return None


def reload_config() -> None:
    """配置热重载：清除缓存。"""
    get_settings.cache_clear()
    load_tasks.cache_clear()
