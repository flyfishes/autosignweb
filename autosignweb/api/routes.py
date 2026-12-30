"""主 API：任务列表、触发执行、日志查询、配置管理、结果反馈。"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query

from ..core.config import get_task, load_tasks, reload_config
from ..core.logger import get_logger
from ..core.models import TaskConfig
from ..core.storage import get_store
from ..services.runner import run_task
from ..services.scheduler import refresh_scheduler

log = get_logger()
router = APIRouter(tags=["tasks"])

_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="sign")


def _task_brief(t: TaskConfig) -> dict:
    return {
        "name": t.name,
        "enabled": t.enabled,
        "url": t.url,
        "login_type": t.login.type.value,
        "locator_strategy": t.checkin.locator.strategy.value,
        "cron": t.schedule.cron if t.schedule.enabled else "",
    }


@router.get("/api/tasks")
def list_tasks():
    return {"tasks": [_task_brief(t) for t in load_tasks()]}


@router.post("/api/tasks/reload")
def reload_tasks():
    reload_config()
    refresh_scheduler()
    return {"ok": True, "tasks": [_task_brief(t) for t in load_tasks()]}


@router.post("/api/tasks/{name}/run")
async def run(
    name: str,
    background_tasks: BackgroundTasks,
    headless: bool | None = Query(default=None),
):
    task = get_task(name)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    # 未显式传 headless 时跟随 settings.yaml 的 browser.headless；定时任务仍固定无头
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(_executor, run_task, task, headless)
    return {"ok": True, "result": result.model_dump(mode="json")}


@router.get("/api/logs")
def list_logs(task_name: str | None = None, limit: int = 50):
    return {"logs": get_store().list(task_name, limit)}


@router.delete("/api/logs")
def clear_logs():
    get_store().clear()
    return {"ok": True}


@router.get("/api/health")
def health():
    return {"ok": True, "status": "running"}
