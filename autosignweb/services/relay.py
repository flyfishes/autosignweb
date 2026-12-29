"""公网中转站核心：人工验证协同（支持跨进程共享状态）。

简化流程：
  1) 登录程序 create_task() 提交验证页/说明 -> 得到唯一 seed 与公网链接
  2) 登录程序 wait_for_answer(seed) 阻塞等待人工反馈
  3) 人工访问中转站页面，查看说明并提交「seed + 结果」
  4) Web 路由按 seed 原子写入答案；同一 seed 重复提交会被忽略，不覆盖首次结果

状态持久化在 SQLite（data/relay.db）：登录程序与 Web 服务可能是不同进程，
因此答案统一落库，等待方同时监听内存事件与 DB 轮询。seed 只用于关联
「任务说明」与「唯一一次提交的答案」（relay_answers 表主键），不依赖任务状态字段，
旧版本残留的 answered_at 不会影响新任务提交。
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
    def seed(self) -> str:
        """本次人工验证的唯一 seed（与任务 id 一致）。"""
        return self.id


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
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS relay_answers (
                    seed TEXT PRIMARY KEY,
                    answer TEXT NOT NULL DEFAULT '',
                    submitted_at REAL NOT NULL
                )
                """
            )

    def _fetch_row(self, task_id: str) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM relay_tasks WHERE id = ?", (task_id,)
            ).fetchone()

    def _fetch_answer_row(self, seed: str) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM relay_answers WHERE seed = ?", (seed,)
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
        )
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

    def wait_for_answer(self, seed: str, timeout: float) -> str:
        item = self.get(seed)
        if item is None:
            return ""
        if item.event.is_set():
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
            ans = self._fetch_answer_row(seed)
            if ans is not None:
                item.answer = ans["answer"] or ""
                item.answered_at = ans["submitted_at"] or 0
                item.event.set()
                return item.answer
        log.warning("中转任务 %s 等待超时（%ss）", seed, int(timeout))
        return ""

    # ---------- 供 Web 路由调用 ----------
    def submit_answer(self, seed: str, answer: str) -> bool:
        """按 seed 提交人工结果：relay_answers 主键保证同一 seed 只接受第一次提交。"""
        task_row = self._fetch_row(seed)
        if task_row is None:
            return False
        now = time.time()
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO relay_answers (seed, answer, submitted_at) VALUES (?, ?, ?)",
                    (seed, answer, now),
                )
        except sqlite3.IntegrityError:
            return False  # 该 seed 已提交过
        except Exception as exc:  # noqa: BLE001
            log.error("中转任务 %s 写入答案失败：%s", seed, exc)
            return False
        with self._lock:
            item = self._items.get(seed)
            if item is None:
                item = self._row_to_item(task_row)
                self._items[seed] = item
            item.answer = answer
            item.answered_at = now
            item.event.set()
        log.info("中转任务 %s 收到人工反馈", seed)
        return True

    def get(self, seed: str) -> RelayItem | None:
        row = self._fetch_row(seed)
        ans = self._fetch_answer_row(seed)
        with self._lock:
            item = self._items.get(seed)
            if row is None:
                return item
            if item is None:
                item = self._row_to_item(row)
                self._items[seed] = item
            else:
                # 以 DB 为准同步任务说明
                item.title = row["title"] or ""
                item.instruction = row["instruction"] or ""
                item.image_url = row["image_url"] or ""
                item.page_url = row["page_url"] or ""
            if ans is not None:
                item.answer = ans["answer"] or ""
                item.answered_at = ans["submitted_at"] or 0
                item.event.set()
            return item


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


def build_relay_link(seed: str) -> str:
    """构造人工访问的中转站短链接（seed；token 放路径里，避免查询串被截断导致 403）。"""
    token = env("RELAY_TOKEN", "")
    if token:
        return f"{public_base_url()}/relay/r/{seed}/{token}"
    return f"{public_base_url()}/relay/task/{seed}"


def notify_webhook(text: str) -> None:
    """[兼容旧接口] 以人工验证事件发送纯文本通知；新代码请用 services.notify。"""
    try:
        from .notify import EVENT_MANUAL_VERIFICATION, notify

        notify(EVENT_MANUAL_VERIFICATION, title="需要人工验证", content=text, message=text)
    except Exception as exc:  # noqa: BLE001
        log.error("通知发送失败：%s", exc)
