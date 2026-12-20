"""执行日志：按天切分文件 + 控制台输出。"""
from __future__ import annotations

import logging
from pathlib import Path

from .config import PROJECT_ROOT, get_settings

_LOGGER: logging.Logger | None = None


def get_logger() -> logging.Logger:
    global _LOGGER
    if _LOGGER is not None:
        return _LOGGER

    logger = logging.getLogger("autosign")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console = logging.StreamHandler()
    console.setFormatter(fmt)
    logger.addHandler(console)

    log_dir = resolve_log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    from logging.handlers import TimedRotatingFileHandler

    file_handler = TimedRotatingFileHandler(
        log_dir / "autosign.log", when="midnight", backupCount=30, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)

    _LOGGER = logger
    return logger


def resolve_log_dir() -> Path:
    return PROJECT_ROOT / get_settings().paths.get("logs_dir", "logs")
