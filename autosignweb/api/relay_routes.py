"""中转站 HTTP 路由：人工查看验证截图、提交结果。带 token 鉴权。"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse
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


def _render_task_page(request: Request, seed: str, token: str):
    _check_token(token)
    item = get_hub().get(seed)
    if not item:
        raise HTTPException(status_code=404, detail="任务不存在")
    context = {"request": request, "task": item, "token": token}
    try:
        # 新版 Starlette: TemplateResponse(request, name, context)
        resp = templates.TemplateResponse(request, "relay.html", context)
    except TypeError:
        # 旧版 Starlette: TemplateResponse(name, context)
        resp = templates.TemplateResponse("relay.html", context)
    # 禁止浏览器缓存中转页/图片，刷新时拿到最新内容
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


@router.post("/api/submit")
async def api_submit(request: Request, token: str = Query(default="")):
    _check_token(token)
    body = await request.json()
    seed = str(body.get("seed", "")).strip()
    answer = body.get("answer", "")
    if not seed:
        raise HTTPException(status_code=400, detail="缺少 seed")
    if not str(answer).strip():
        raise HTTPException(status_code=400, detail="请输入验证结果")
    hub = get_hub()
    item = hub.get(seed)
    if not item:
        raise HTTPException(status_code=404, detail="任务不存在")
    # 同一 seed 只接受第一次提交；重复提交返回 duplicate=true 且不覆盖原答案
    accepted = hub.submit_answer(seed, str(answer))
    return {"ok": True, "seed": seed, "duplicate": not accepted}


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
        "seed": item.seed,
        "page_path": f"/relay/task/{item.id}?token={token}",
    }
