"""公网中转站核心：人工验证协同（支持跨进程共享状态）。

流程：
  1) 登录程序 create_task() 提交验证页/说明 -> 得到 task_id 与公网链接
  2) 登录程序 wait_for_answer() 阻塞等待人工反馈
  3) 人工访问中转站页面，查看说明并提交结果 -> Web 路由调用 submit_answer()
  4) 等待被唤醒，登录程序拿到答案继续

状态持久化在 SQLite（data/relay.db）：
  - 登录程序与 Web 服务通常是两个进程（脚本独立运行 + uvicorn 服务），
    内存态无法互通，因此统一落库，等待方同时监听内存事件与 DB 轮询。
"""
from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.config import PROJECT_ROOT, env, get_settings
from ..core.logger import get_logger
from ..core.models import RelayTaskStatus

log = get_logger()


@dataclass
class RelayItem:
    id: str
    title: str
    instruction: str
    image_url: str = ""
    page_url: str = ""
    created_at: float = field(default_factory=time.time)
    answered_at: float = 0
    answer: str = ""
    event: threading.Event = field(default_factory=threading.Event)

    @property
    def status(self) -> RelayTaskStatus:
        return RelayTaskStatus.ANSWERED if self.event.is_set() else RelayTaskStatus.PENDING


class RelayHub:
    """中转中心（单例）：内存事件 + SQLite 持久化，支持多进程协作。"""

    def __init__(self) -> None:
        self._items: dict[str, RelayItem] = {}
        self._lock = threading.Lock()
        data_dir = PROJECT_ROOT / get_settings().paths.get("data_dir", "data")
        data_dir.mkdir(parents=True, exist_ok=True)
        self._db_path = data_dir / "relay.db"
        self._init_db()

    # ---------- 存储 ----------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS relay_tasks (
                    id TEXT PRIMARY KEY,
                    title TEXT,
                    instruction TEXT,
                    image_url TEXT,
                    page_url TEXT,
                    created_at REAL,
                    answered_at REAL DEFAULT 0,
                    answer TEXT DEFAULT ''
                )
                """
            )

    def _fetch_row(self, task_id: str) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM relay_tasks WHERE id = ?", (task_id,)
            ).fetchone()

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> RelayItem:
        item = RelayItem(
            id=row["id"],
            title=row["title"] or "",
            instruction=row["instruction"] or "",
            image_url=row["image_url"] or "",
            page_url=row["page_url"] or "",
            created_at=row["created_at"] or 0,
            answered_at=row["answered_at"] or 0,
            answer=row["answer"] or "",
        )
        if item.answered_at:
            item.event.set()
        return item

    # ---------- 供登录程序调用 ----------
    def create_task(
        self, title: str, instruction: str, image_url: str = "", page_url: str = ""
    ) -> RelayItem:
        item = RelayItem(
            id=uuid.uuid4().hex[:12],
            title=title,
            instruction=instruction,
            image_url=image_url,
            page_url=page_url,
        )
        with self._lock:
            self._items[item.id] = item
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO relay_tasks (id, title, instruction, image_url, page_url, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (item.id, item.title, item.instruction, item.image_url, item.page_url, item.created_at),
                )
        except Exception as exc:  # noqa: BLE001
            log.error("中转任务 %s 写入数据库失败：%s", item.id, exc)
        log.info("创建中转任务 %s：%s", item.id, title)
        return item

    def close_task(self, task_id: str, note: str = "验证已结束") -> bool:
        """关闭未答复的中转任务（标记过期，不再出现在 pending 列表）。

        已答复（已有人工结果）的任务保持不变；用于新一轮重推时把上一轮旧任务置为过期，
        旧页面轮询发现后会自动跳转到最新一轮任务。
        """
        row = self._fetch_row(task_id)
        if row is None:
            return False
        if row["answered_at"]:
            return False
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                "UPDATE relay_tasks SET answer = ?, answered_at = ? WHERE id = ?"
                " AND (answered_at IS NULL OR answered_at = 0)",
                (note, now, task_id),
            )
        with self._lock:
            item = self._items.get(task_id)
            if item is not None:
                item.answer = note
                item.answered_at = now
                item.event.set()
        log.info("中转任务 %s 已关闭：%s", task_id, note)
        return True

    def wait_for_answer(self, task_id: str, timeout: float) -> str:
        item = self._items.get(task_id)
        if item is None:
            row = self._fetch_row(task_id)
            if row is None:
                return ""
            item = self._row_to_item(row)
            self._items[task_id] = item
        elif item.event.is_set():
            return item.answer

        deadline = time.time() + max(0.0, float(timeout))
        while True:
            if item.event.is_set():
                return item.answer
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            # 同进程：事件即时唤醒；跨进程：轮询 DB 拿 Web 服务写入的反馈
            if item.event.wait(timeout=min(0.5, remaining)):
                return item.answer
            row = self._fetch_row(task_id)
            if row is not None and row["answered_at"]:
                item.answer = row["answer"] or ""
                item.answered_at = row["answered_at"]
                item.event.set()
                return item.answer
        log.warning("中转任务 %s 等待超时（%ss）", task_id, int(timeout))
        return ""

    # ---------- 供 Web 路由调用 ----------
    def submit_answer(self, task_id: str, answer: str) -> bool:
        """提交人工结果；任务不存在、已答复或已过期关闭时返回 False，不覆盖已有结果。"""
        row = self._fetch_row(task_id)
        if row is None:
            return False
        if row["answered_at"]:
            return False
        now = time.time()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE relay_tasks SET answer = ?, answered_at = ? WHERE id = ?"
                " AND (answered_at IS NULL OR answered_at = 0)",
                (answer, now, task_id),
            )
            if cur.rowcount == 0:
                return False
        with self._lock:
            item = self._items.get(task_id)
            if item is None:
                item = self._row_to_item(row)
                self._items[task_id] = item
            item.answer = answer
            item.answered_at = now
            item.event.set()
        log.info("中转任务 %s 收到人工反馈", task_id)
        return True

    def get(self, task_id: str) -> RelayItem | None:
        row = self._fetch_row(task_id)
        with self._lock:
            item = self._items.get(task_id)
            if row is None:
                return item
            if item is None:
                item = self._row_to_item(row)
                self._items[task_id] = item
                return item
            # 始终以 DB 为准同步可变字段与答复状态，避免跨进程缓存陈旧：
            # 其它进程可能刚提交了答复，或刚创建/关闭了任务
            item.title = row["title"] or ""
            item.instruction = row["instruction"] or ""
            item.image_url = row["image_url"] or ""
            item.page_url = row["page_url"] or ""
            item.answer = row["answer"] or ""
            item.answered_at = row["answered_at"] or 0
            if item.answered_at:
                item.event.set()
            elif item.event.is_set():
                item.event.clear()
            return item

    def list_pending(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM relay_tasks WHERE answered_at IS NULL OR answered_at = 0"
                " ORDER BY created_at DESC"
            ).fetchall()
        return [
            {
                "id": r["id"],
                "title": r["title"],
                "instruction": r["instruction"],
                "image_url": r["image_url"],
                "page_url": r["page_url"],
                "created_at": r["created_at"],
                "answered": False,
            }
            for r in rows
        ]


_HUB: RelayHub | None = None


def get_hub() -> RelayHub:
    global _HUB
    if _HUB is None:
        _HUB = RelayHub()
    return _HUB


_BASE_TTL_SECONDS = 300.0
_BASE_CACHE: dict[str, Any] = {"ts": 0.0, "base": "", "results": []}


def relay_base_candidates() -> list[str]:
    """公网候选基地址：RELAY_PUBLIC_BASE_URLS（逗号/空白分隔）+ 兼容旧单值 RELAY_PUBLIC_BASE_URL。"""
    raw = " ".join(
        [env("RELAY_PUBLIC_BASE_URLS", ""), env("RELAY_PUBLIC_BASE_URL", "")]
    )
    bases: list[str] = []
    for part in raw.replace(",", " ").split():
        base = part.strip().rstrip("/")
        if base and base not in bases:
            bases.append(base)
    return bases


def _probe_headers() -> dict[str, str]:
    return {
        "User-Agent": "autosignweb-relay-probe/1.0",
        # pinggy 免费隧道对非浏览器请求会先返回警示页，带此头可直接拿到真实响应
        "X-Pinggy-No-Screen-Cookie": "true",
    }


def probe_relay_base(base: str, timeout: float = 3.0) -> dict[str, Any]:
    """探测单个公网基地址：先预热握手再计时 GET /api/health，返回 {base, ok, ms, error}。

    默认尊重系统代理环境变量（HTTP(S)_PROXY / NO_PROXY）：本机访问公网隧道常需代理，
    而 localhost/127.0.0.1 已在 NO_PROXY 中不受影响；若强制 trust_env=False 会把可用隧道误判不可达。
    """
    import httpx

    url = f"{base}/api/health"
    headers = _probe_headers()
    t_start = time.perf_counter()
    try:
        # 预热：建立 DNS/TLS 连接，剔除冷启动抖动，结果不计入耗时
        try:
            httpx.get(url, timeout=timeout, follow_redirects=False, headers=headers)
        except Exception:  # noqa: BLE001  预热失败直接判不可达
            return {
                "base": base,
                "ok": False,
                "ms": (time.perf_counter() - t_start) * 1000,
                "error": "ConnectError",
            }

        t0 = time.perf_counter()
        resp = httpx.get(url, timeout=timeout, follow_redirects=False, headers=headers)
        ms = (time.perf_counter() - t0) * 1000
        ok = False
        if resp.status_code == 200:
            try:
                data = resp.json()
                ok = isinstance(data, dict) and bool(data.get("ok"))
            except Exception:  # noqa: BLE001  警示页/HTML
                ok = False
        err = "" if ok else f"HTTP {resp.status_code}"
        return {"base": base, "ok": ok, "ms": ms, "error": err}
    except Exception as exc:  # noqa: BLE001
        ms = (time.perf_counter() - t_start) * 1000
        return {"base": base, "ok": False, "ms": ms, "error": type(exc).__name__}


def speed_test_bases(candidates: list[str] | None = None, timeout: float = 3.0) -> list[dict[str, Any]]:
    """并发测速所有候选基地址，按「可达优先 + 延迟升序」排序。"""
    bases = relay_base_candidates() if candidates is None else list(candidates)
    if not bases:
        return []
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=min(8, len(bases))) as pool:
        results = list(pool.map(lambda b: probe_relay_base(b, timeout=timeout), bases))
    results.sort(key=lambda r: (0 if r["ok"] else 1, r["ms"]))
    return results


def _local_base_url() -> str:
    settings = get_settings()
    host = str(settings.server.get("host", "127.0.0.1"))
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    port = settings.server.get("port", 8000)
    return f"http://{host}:{port}"


def select_public_base_url(
    force: bool = False,
    results: list[dict[str, Any]] | None = None,
) -> str:
    """选最快可达的公网基地址作为默认；全部不可达时回退到首个候选，未配置则用本机地址。"""
    now = time.time()
    cached = bool(_BASE_CACHE["base"]) and (now - float(_BASE_CACHE["ts"]) < _BASE_TTL_SECONDS)
    if not force and results is None and cached:
        return str(_BASE_CACHE["base"])

    if results is None:
        candidates = relay_base_candidates()
        if not candidates:
            base = _local_base_url()
            _BASE_CACHE.update({"ts": now, "base": base, "results": []})
            return base
        results = speed_test_bases(candidates)

    ok_results = [r for r in results if r["ok"]]
    if ok_results:
        base = ok_results[0]["base"]
    elif results:
        base = results[0]["base"]
    else:
        base = _local_base_url()
    _BASE_CACHE.update({"ts": now, "base": base, "results": results})
    return base


def format_speed_report(results: list[dict[str, Any]], chosen: str) -> list[str]:
    """把测速结果格式化为多行文本（供日志/验证脚本打印）。"""
    lines = []
    for r in results:
        state = "OK" if r["ok"] else f"FAIL({r.get('error') or 'unreachable'})"
        lines.append(f"  - {r['base']}  {state}  {r['ms']:.0f} ms")
    if lines:
        lines.append(f"  => 默认选中：{chosen}")
    return lines


def public_base_url() -> str:
    """中转站对外可访问的基地址：多候选自动测速选最快可达者；未配置则本机地址。"""
    return select_public_base_url()


def build_relay_link(task_id: str) -> str:
    """构造人工访问的中转站短链接（token 放路径里，避免查询串被截断导致 403）。"""
    token = env("RELAY_TOKEN", "")
    if token:
        return f"{public_base_url()}/relay/r/{task_id}/{token}"
    return f"{public_base_url()}/relay/task/{task_id}"


def notify_webhook(text: str) -> None:
    """[兼容旧接口] 以人工验证事件发送纯文本通知；新代码请用 services.notify。"""
    try:
        from .notify import EVENT_MANUAL_VERIFICATION, notify

        notify(EVENT_MANUAL_VERIFICATION, title="需要人工验证", content=text, message=text)
    except Exception as exc:  # noqa: BLE001
        log.error("通知发送失败：%s", exc)
