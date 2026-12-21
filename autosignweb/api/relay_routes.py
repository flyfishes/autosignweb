"""中转站 HTTP 路由：人工查看验证截图、提交结果。带 token 鉴权。"""
from __future__ import annotations

import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from ..core.config import PROJECT_ROOT, env
from ..services.relay import get_hub

router = APIRouter(prefix="/relay", tags=["relay"])

STATIC_DIR = PROJECT_ROOT / "autosignweb" / "static"
templates = Jinja2Templates(directory=str(STATIC_DIR))
DATA_DIR = PROJECT_ROOT / "data"


def _check_token(token: str) -> None:
    expected = env("RELAY_TOKEN", "")
    if expected and token != expected:
        raise HTTPException(status_code=403, detail="token 无效")


def _render_task_page(request: Request, task_id: str, token: str):
    _check_token(token)
    item = get_hub().get(task_id)
    if not item:
        raise HTTPException(status_code=404, detail="任务不存在")
    context = {"request": request, "task": item, "token": token}
    try:
        # 新版 Starlette: TemplateResponse(request, name, context)
        resp = templates.TemplateResponse(request, "relay.html", context)
    except TypeError:
        # 旧版 Starlette: TemplateResponse(name, context)
        resp = templates.TemplateResponse("relay.html", context)
    # 禁止浏览器缓存中转页：新一轮验证复用同一 URL，刷新时必须拿到最新图与状态
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    return resp


@router.get("/task/{task_id}", response_class=HTMLResponse)
def relay_task_page(request: Request, task_id: str, token: str = Query(default="")):
    return _render_task_page(request, task_id, token)


@router.get("/r/{task_id}/{token}", response_class=HTMLResponse)
def relay_short_page(request: Request, task_id: str, token: str):
    """短链接：token 放在路径里，避免查询串被聊天工具/复制截断导致 403。"""
    return _render_task_page(request, task_id, token)


@router.get("/image/{name}")
def relay_image(name: str, token: str = Query(default="")):
    _check_token(token)
    # 仅允许 data 目录下文件，防目录穿越
    safe = Path(name).name
    path = DATA_DIR / safe
    if not path.exists():
        raise HTTPException(status_code=404, detail="图片不存在")
    return FileResponse(path, headers={"Cache-Control": "no-store, no-cache, must-revalidate"})


@router.get("/api/pending")
def api_pending(token: str = Query(default="")):
    _check_token(token)
    return {"items": get_hub().list_pending()}


@router.get("/api/latest")
def api_latest(
    token: str = Query(default=""),
    exclude: str = Query(default=""),
    since: float = Query(default=0.0),
):
    """返回更新的、仍在等待且图片文件存在的有效中转任务。

    - `exclude`：排除当前页面自己的任务；
    - `since`：只返回创建时间晚于该时间戳的任务（旧页面只往前跳，绝不回跳）；
    - 超过 15 分钟的旧任务不引导（等待流程早已结束，避免跳到僵尸任务）。
    """
    _check_token(token)
    now = time.time()
    for it in get_hub().list_pending():  # 已按 created_at 倒序
        if it["id"] == exclude:
            continue
        created = float(it.get("created_at") or 0)
        if since > 0 and created <= since:
            continue
        if now - created > 900:
            continue
        name = Path(it["image_url"].split("?")[0]).name if it.get("image_url") else ""
        if name and (DATA_DIR / name).exists():
            return JSONResponse(
                {
                    "id": it["id"],
                    "title": it["title"],
                    "image_url": it["image_url"],
                    "created_at": created,
                },
                headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
            )
    return JSONResponse({"id": ""}, headers={"Cache-Control": "no-store, no-cache, must-revalidate"})


@router.post("/api/submit")
async def api_submit(request: Request, token: str = Query(default="")):
    _check_token(token)
    body = await request.json()
    task_id = body.get("task_id", "")
    answer = body.get("answer", "")
    hub = get_hub()
    item = hub.get(task_id)
    if not item:
        raise HTTPException(status_code=404, detail="任务不存在")
    if item.answered_at:
        raise HTTPException(
            status_code=409,
            detail="该验证链接已失效或已提交过，请使用最新一轮的验证链接",
        )
    ok = hub.submit_answer(task_id, str(answer))
    if not ok:
        raise HTTPException(
            status_code=409,
            detail="该验证链接已失效或已提交过，请使用最新一轮的验证链接",
        )
    return {"ok": True, "task_id": task_id}


@router.post("/api/create")
async def api_create(request: Request, token: str = Query(default="")):
    """创建中转任务（供任务程序或外部集成调用），返回任务ID与公网访问路径。"""
    _check_token(token)
    body = await request.json()
    item = get_hub().create_task(
        title=body.get("title", "人工验证"),
        instruction=body.get("instruction", "请完成验证并提交结果"),
        image_url=body.get("image_url", ""),
        page_url=body.get("page_url", ""),
    )
    # 触发人工验证通知（消息体包含中转站链接）
    try:
        from ..services.notify import notify_manual_verification
        from ..services.relay import build_relay_link

        notify_manual_verification(
            title=item.title,
            instruction=item.instruction,
            relay_url=build_relay_link(item.id),
            task_id=item.id,
        )
    except Exception:  # noqa: BLE001
        pass
    return {
        "ok": True,
        "task_id": item.id,
        "page_path": f"/relay/task/{item.id}?token={token}",
    }


@router.get("/api/task/{task_id}")
def api_task(task_id: str, token: str = Query(default="")):
    _check_token(token)
    item = get_hub().get(task_id)
    if not item:
        raise HTTPException(status_code=404, detail="任务不存在")
    answered = bool(item.answered_at)
    return JSONResponse(
        {
            "id": item.id,
            "title": item.title,
            "instruction": item.instruction,
            "image_url": item.image_url,
            "answered": answered,
            "answer": item.answer if answered else "",
            "created_at": item.created_at,
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )
