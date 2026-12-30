"""自动签到 Web 服务入口。"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .api.config_routes import router as config_router
from .api.relay_routes import router as relay_router
from .api.routes import router as task_router
from .core.config import PROJECT_ROOT
from .core.logger import get_logger
from .services.notify import flush_pending_notifications
from .services.relay import mark_service_process
from .services.relay_tunnel import cleanup_relay_tunnels, start_relay_tunnel_background
from .services.scheduler import shutdown_scheduler, start_scheduler

# 主服务进程使用本地内存中转中心；独立脚本进程会自动走 HTTP 客户端
mark_service_process()

log = get_logger()

app = FastAPI(title="自动签到系统", version="1.0.0")

app.include_router(task_router)
app.include_router(relay_router)
app.include_router(config_router)

STATIC_DIR = PROJECT_ROOT / "autosignweb" / "static"


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.on_event("startup")
def on_startup():
    log.info("自动签到服务已启动")
    start_scheduler()
    start_relay_tunnel_background()


@app.on_event("shutdown")
def on_shutdown():
    # 关闭前把仍在合并缓冲区里的成功任务通知推送出去，避免丢失
    flush_pending_notifications()
    shutdown_scheduler()
    cleanup_relay_tunnels()
    log.info("自动签到服务已停止")


if __name__ == "__main__":
    import uvicorn

    from .core.config import get_settings

    s = get_settings().server
    uvicorn.run("autosignweb.main:app", host=s.get("host", "0.0.0.0"), port=s.get("port", 8000))
