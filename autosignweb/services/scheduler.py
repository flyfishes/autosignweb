"""后台定时调度：把 schedule.enabled 的任务按 cron 注册执行。"""
from __future__ import annotations

from apscheduler.schedulers.background import BackgroundScheduler

from ..core.config import load_tasks
from ..core.logger import get_logger
from ..core.models import TaskConfig
from .runner import run_task

log = get_logger()

_scheduler: BackgroundScheduler | None = None


def _cron_fields(expr: str) -> dict:
    """标准 5 段 cron：分 时 日 月 周。"""
    parts = expr.split()
    if len(parts) != 5:
        return {}
    keys = ["minute", "hour", "day", "month", "day_of_week"]
    return dict(zip(keys, parts))


def _job(task: TaskConfig) -> None:
    log.info("定时任务触发：%s", task.name)
    run_task(task, headless=True)


def start_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        return
    _scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
    count = 0
    for task in load_tasks():
        if not task.schedule.enabled:
            continue
        fields = _cron_fields(task.schedule.cron)
        if not fields:
            log.warning("任务 %s 的 cron 表达式无效：%s", task.name, task.schedule.cron)
            continue
        _scheduler.add_job(_job, "cron", args=[task], id=task.name, replace_existing=True, **fields)
        count += 1
        log.info("已注册定时任务：%s (%s)", task.name, task.schedule.cron)
    if count:
        _scheduler.start()
        log.info("定时调度器已启动，共 %d 个任务", count)


def shutdown_scheduler() -> None:
    global _scheduler
    if _scheduler is None:
        return
    try:
        # 没有定时任务时调度器未 start，直接 shutdown 会抛 SchedulerNotRunningError
        if getattr(_scheduler, "running", False):
            _scheduler.shutdown(wait=False)
    except Exception as exc:  # noqa: BLE001 - 关停流程不应中断服务退出
        log.debug("关闭定时调度器异常（忽略）：%s", exc)
    finally:
        _scheduler = None


def refresh_scheduler() -> None:
    """重新读取任务配置并重建定时任务（配置管理保存后调用）。"""
    shutdown_scheduler()
    start_scheduler()
