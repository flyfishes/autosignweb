"""公网中转站核心：人工验证协同（纯内存状态，不使用数据库）。

流程：
  1) 登录程序 create_task() 注册任务说明，得到任务 id 与公网链接
  2) 固定中转页 /relay/<token>；人工每次访问/刷新页面 ->
     后端为当前最新的中转任务生成新的唯一 seed（旧 seed 立即失效）
  3) 登录程序 wait_for_answer(task_id) 阻塞等待答案事件
  4) 页面提交「seed + 结果」-> 后端校验当前任务当前 seed，成功后写入答案、
     唤醒等待方；同一页面不刷新再次提交会被判为重复提交，刷新页面后拿到新 seed 才可再次提交

注意：任务、seed 与答案事件都只保存在 Web 服务进程内存中，
登录任务执行与 Web 路由必须运行在同一进程；服务重启后中转任务全部丢失。
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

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
    seed: str = ""
    submitted_seed: str = ""
    answer: str = ""
    event: threading.Event = field(default_factory=threading.Event)


class RelayHub:
    """中转中心（单例，纯内存）：任务说明、当前 seed 与答案事件。

    不使用数据库；登录执行与 Web 路由必须在同一进程内共享本单例。
    """

    def __init__(self) -> None:
        self._items: dict[str, RelayItem] = {}
        self._order: list[str] = []
        self._seed_index: dict[str, str] = {}
        self._lock = threading.Lock()

    # ---------- 内存任务 ----------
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
            self._order.append(item.id)
        log.info("创建中转任务 %s：%s", item.id, title)
        return item

    async def create_task_async(
        self, title: str, instruction: str, image_url: str = "", page_url: str = ""
    ) -> RelayItem:
        return self.create_task(title, instruction, image_url, page_url)

    def get(self, task_id: str) -> RelayItem | None:
        with self._lock:
            return self._items.get(task_id)

    def new_seed(self, task_id: str) -> str | None:
        """页面每次访问时生成新 seed，旧 seed 立即失效。"""
        with self._lock:
            item = self._items.get(task_id)
            if item is None:
                return None
            if item.seed:
                self._seed_index.pop(item.seed, None)
            seed = uuid.uuid4().hex
            while seed in self._seed_index:
                seed = uuid.uuid4().hex
            item.seed = seed
            self._seed_index[seed] = task_id
            return seed

    def current_task(self) -> RelayItem | None:
        """固定中转页当前展示的任务：最近创建的中转任务。"""
        with self._lock:
            if not self._order:
                return None
            return self._items.get(self._order[-1])

    # ---------- 供登录程序调用 ----------
    def wait_for_answer(self, task_id: str, timeout: float) -> str:
        item = self.get(task_id)
        if item is None:
            return ""
        if item.event.is_set():
            return item.answer
        if item.event.wait(timeout=max(0.0, float(timeout))):
            return item.answer
        log.warning("中转任务 %s 等待超时（%ss）", task_id, int(timeout))
        return ""

    async def wait_for_answer_async(self, task_id: str, timeout: float) -> str:
        import asyncio

        item = self.get(task_id)
        if item is None:
            return ""
        if item.event.is_set():
            return item.answer
        deadline = time.time() + max(0.0, float(timeout))
        while not item.event.is_set():
            remaining = deadline - time.time()
            if remaining <= 0:
                log.warning("中转任务 %s 等待超时（%ss）", task_id, int(timeout))
                return ""
            await asyncio.sleep(min(0.2, remaining))
        return item.answer

    # ---------- 供 Web 路由调用 ----------
    def submit_answer(self, seed: str, answer: str) -> str:
        """校验固定页当前任务的 seed 并提交结果；返回 ok / duplicate / expired。

        seed 只在页面 GET/刷新时更新。同一页面不刷新再次提交返回 duplicate；
        页面刷新后 seed 变化，可以再次提交。
        """
        with self._lock:
            task_id = self._seed_index.get(seed)
            item = self._items.get(task_id) if task_id else None
            if item is None or item.seed != seed:
                return "expired"
            # 固定页只服务当前最新任务，旧任务页面提交视为过期
            if not self._order or self._order[-1] != task_id:
                return "expired"
            if item.submitted_seed == seed:
                return "duplicate"
            item.answer = answer
            item.submitted_seed = seed
            item.event.set()
        log.info("中转任务 %s 收到人工反馈", item.id)
        return "ok"


class RemoteRelayHub:
    """独立进程（如 tools/ 脚本）使用的中转客户端。

    任务、seed、答案事件由主 Web 服务进程内存维护；本客户端通过 HTTP 在主服务中
    创建任务，并轮询答案接口。这样脚本进程与 Web 服务进程无需数据库即可协作。
    """

    def __init__(self) -> None:
        self._token = env("RELAY_TOKEN", "")

    def _params(self) -> dict[str, str]:
        return {"token": self._token} if self._token else {}

    def _api_base(self) -> str:
        """子进程/独立进程访问主服务 API 的基地址；默认走公网基地址。"""
        internal = env("RELAY_INTERNAL_BASE_URL", "").strip()
        return internal.rstrip("/") if internal else public_base_url()

    def create_task(
        self, title: str, instruction: str, image_url: str = "", page_url: str = ""
    ) -> RelayItem:
        import httpx

        base = self._api_base()
        payload = {
            "title": title,
            "instruction": instruction,
            "image_url": image_url,
            "page_url": page_url,
            # 调用方会自己发送通知，避免 /api/create 重复通知
            "notify": False,
        }
        try:
            resp = httpx.post(
                f"{base}/relay/api/create",
                params=self._params(),
                json=payload,
                timeout=15,
            )
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"无法连接中转服务 {base}：{exc}") from exc
        if resp.status_code != 200 or not data.get("ok") or not data.get("task_id"):
            raise RuntimeError(f"创建中转任务失败（HTTP {resp.status_code}）：{data}")
        return RelayItem(
            id=str(data["task_id"]),
            title=title,
            instruction=instruction,
            image_url=image_url,
            page_url=page_url,
        )

    async def create_task_async(
        self, title: str, instruction: str, image_url: str = "", page_url: str = ""
    ) -> RelayItem:
        import httpx

        base = self._api_base()
        payload = {
            "title": title,
            "instruction": instruction,
            "image_url": image_url,
            "page_url": page_url,
            "notify": False,
        }
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.post(
                    f"{base}/relay/api/create",
                    params=self._params(),
                    json=payload,
                )
                data = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"无法连接中转服务 {base}：{exc}") from exc
        if resp.status_code != 200 or not data.get("ok") or not data.get("task_id"):
            raise RuntimeError(f"创建中转任务失败（HTTP {resp.status_code}）：{data}")
        return RelayItem(
            id=str(data["task_id"]),
            title=title,
            instruction=instruction,
            image_url=image_url,
            page_url=page_url,
        )

    def wait_for_answer(self, task_id: str, timeout: float) -> str:
        import httpx

        base = self._api_base()
        url = f"{base}/relay/api/answer/{task_id}"
        deadline = time.time() + max(0.0, float(timeout))
        while True:
            try:
                resp = httpx.get(url, params=self._params(), timeout=5)
                if resp.status_code == 404:
                    log.warning("中转任务 %s 不存在（主服务可能已重启）", task_id)
                    return ""
                if resp.status_code == 200:
                    data = resp.json()
                    if data.get("answered"):
                        return str(data.get("answer") or "")
            except Exception as exc:  # noqa: BLE001
                log.debug("查询中转答案失败：%s", exc)
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            time.sleep(min(0.5, remaining))
        log.warning("中转任务 %s 等待超时（%ss）", task_id, int(timeout))
        return ""

    async def wait_for_answer_async(self, task_id: str, timeout: float) -> str:
        import asyncio

        import httpx

        base = self._api_base()
        url = f"{base}/relay/api/answer/{task_id}"
        deadline = time.time() + max(0.0, float(timeout))
        async with httpx.AsyncClient(timeout=5) as client:
            while True:
                try:
                    resp = await client.get(url, params=self._params())
                    if resp.status_code == 404:
                        log.warning("中转任务 %s 不存在（主服务可能已重启）", task_id)
                        return ""
                    if resp.status_code == 200:
                        data = resp.json()
                        if data.get("answered"):
                            return str(data.get("answer") or "")
                except Exception as exc:  # noqa: BLE001
                    log.debug("查询中转答案失败：%s", exc)
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(0.5, remaining))
        log.warning("中转任务 %s 等待超时（%ss）", task_id, int(timeout))
        return ""


_HUB: RelayHub | RemoteRelayHub | None = None
_SERVICE_PROCESS = False


def mark_service_process() -> None:
    """由主 Web 服务入口调用：标记当前进程使用本地内存 RelayHub。

    任务超时子进程（AUTOSIGN_TASK_CHILD=1）不标记为本地服务进程，
    以便通过主服务 HTTP 接口共享中转任务。
    """
    global _SERVICE_PROCESS
    if os.getenv("AUTOSIGN_TASK_CHILD") == "1":
        return
    _SERVICE_PROCESS = True


def is_service_process() -> bool:
    """当前进程是否为主 Web 服务进程。"""
    return _SERVICE_PROCESS


def get_hub() -> RelayHub | RemoteRelayHub:
    global _HUB
    if _HUB is None:
        _HUB = RelayHub() if _SERVICE_PROCESS else RemoteRelayHub()
    return _HUB


_BASE_TTL_SECONDS = 300.0
_BASE_CACHE: dict[str, Any] = {"ts": 0.0, "base": "", "results": [], "candidates": []}


def relay_base_candidates() -> list[str]:
    """公网候选基地址：固定公网 + 临时公网配置。"""
    raw = " ".join(
        [
            env("RELAY_FIXED_PUBLIC_URLS", ""),
            env("RELAY_TEMP_PUBLIC_URLS", ""),
        ]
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
        "Accept": "application/json",
        # Pinggy 免费隧道当前通过 X-Pinggy-No-Screen 跳过警示页
        "X-Pinggy-No-Screen": "1",
        # 兼容旧版 Pinggy 的警示页跳过头
        "X-Pinggy-No-Screen-Cookie": "true",
        # 常见临时隧道警示页跳过头（ngrok / Serveo）
        "ngrok-skip-browser-warning": "true",
        "serveo-skip-browser-warning": "true",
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
    # 本机地址绕开代理环境变量，避免 Windows 系统代理把 127.0.0.1 探测转发失败
    local_host = (urlsplit(base).hostname or "").lower()
    probe_kwargs: dict[str, Any] = {}
    if local_host in {"127.0.0.1", "localhost", "::1", "0.0.0.0"} or local_host.startswith("127."):
        probe_kwargs["trust_env"] = False
    try:
        # 预热：建立 DNS/TLS 连接，剔除冷启动抖动，结果不计入耗时
        try:
            httpx.get(url, timeout=timeout, follow_redirects=False, headers=headers, **probe_kwargs)
        except Exception:  # noqa: BLE001  预热失败直接判不可达
            return {
                "base": base,
                "ok": False,
                "ms": (time.perf_counter() - t_start) * 1000,
                "error": "ConnectError",
            }

        t0 = time.perf_counter()
        resp = httpx.get(url, timeout=timeout, follow_redirects=False, headers=headers, **probe_kwargs)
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
    current_candidates = relay_base_candidates()
    cached = (
        not force
        and results is None
        and bool(_BASE_CACHE["base"])
        and (now - float(_BASE_CACHE["ts"]) < _BASE_TTL_SECONDS)
        and current_candidates == _BASE_CACHE.get("candidates", [])
    )
    if cached:
        return str(_BASE_CACHE["base"])

    if results is None:
        candidates = current_candidates
        if not candidates:
            base = _local_base_url()
            _BASE_CACHE.update(
                {"ts": now, "base": base, "results": [], "candidates": candidates}
            )
            return base
        results = speed_test_bases(candidates)

    ok_results = [r for r in results if r["ok"]]
    if ok_results:
        base = ok_results[0]["base"]
    elif results:
        base = results[0]["base"]
        log.warning("公网中转地址均不可达，仍使用候选地址 %s（请检查 Web 服务与隧道进程）", base)
    else:
        base = _local_base_url()
    _BASE_CACHE.update(
        {"ts": now, "base": base, "results": results, "candidates": current_candidates}
    )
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


def set_public_base_cache(base: str, ok: bool = True) -> None:
    """由隧道管理器写入当前生效基地址与其健康状态，供提醒/兼容逻辑复用。"""
    base = (base or "").rstrip("/")
    if not base:
        return
    _BASE_CACHE.update(
        {
            "ts": time.time(),
            "base": base,
            "results": [{"base": base, "ok": bool(ok), "ms": 0.0}],
            "candidates": relay_base_candidates(),
        }
    )


def public_base_url() -> str:
    """选择人工验证中转站基地址：按 fixed -> temp -> local 优先级自动检查/启动并降级。"""
    try:
        from .relay_tunnel import ensure_relay_base

        return ensure_relay_base()
    except Exception as exc:  # noqa: BLE001
        log.error("自动选择人工验证中转站地址失败，回退旧测速逻辑：%s", exc)
        return select_public_base_url()


_TEMP_TUNNEL_SUFFIXES = (
    "lhr.life",
    "serveousercontent.com",
    "trycloudflare.com",
    "pinggy.net",
    "pinggy-free.link",
    "ngrok-free.app",
    "ngrok.app",
    "ngrok.io",
    "ngrok-free.dev",
    "localtunnel.me",
    "tunnelmole.net",
    "serveo.net",
)


def _url_base(url: str) -> str:
    parts = urlsplit(url or "")
    if not parts.scheme or not parts.netloc:
        return (url or "").rstrip("/")
    return f"{parts.scheme}://{parts.netloc}"


def _is_local_base(base: str) -> bool:
    host = (urlsplit(base or "").hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1", "0.0.0.0"} or host.startswith("127.")


def is_temp_tunnel_base(base: str) -> bool:
    host = (urlsplit(base or "").hostname or "").lower()
    return any(host == suffix or host.endswith("." + suffix) for suffix in _TEMP_TUNNEL_SUFFIXES)


def relay_tunnel_warning(relay_url: str = "") -> str:
    """公网临时隧道/中转地址不可达时返回提醒文案；本地地址或探测正常时返回空串。"""
    base = _url_base(relay_url) if relay_url else public_base_url()
    if _is_local_base(base):
        return ""
    if not relay_base_candidates() and not is_temp_tunnel_base(base):
        return ""

    results = _BASE_CACHE.get("results") or []
    ok: bool | None = None
    cached_base = _url_base(str(_BASE_CACHE.get("base") or ""))
    if cached_base == base and results:
        ok = any(
            _url_base(str(item.get("base") or "")) == base and item.get("ok")
            for item in results
        )
    if ok is None:
        ok = bool(probe_relay_base(base, timeout=2.0).get("ok"))
    if ok:
        return ""
    kind = "临时隧道" if is_temp_tunnel_base(base) else "公网中转地址"
    return (
        f"⚠️ 公网{kind}未准备好：{base} 当前不可达。"
        "请检查/重启隧道进程，并确认本地 Web 服务正常"
        "（http://127.0.0.1:8000/api/health），否则外部人员无法打开人工验证链接。"
    )


def build_relay_link(seed: str | None = None) -> str:
    """构造固定人工验证中转页地址（不再包含 task_id/seed；seed 每次打开页面获取）。"""
    token = env("RELAY_TOKEN", "")
    base = public_base_url()
    if token:
        link = f"{base}/relay/{token}"
    else:
        link = f"{base}/relay"
    warning = relay_tunnel_warning(link)
    if warning:
        log.warning("人工验证链接提醒：%s", warning)
    return link


def notify_webhook(text: str) -> None:
    """[兼容旧接口] 以人工验证事件发送纯文本通知；新代码请用 services.notify。"""
    try:
        from .notify import EVENT_MANUAL_VERIFICATION, notify

        notify(EVENT_MANUAL_VERIFICATION, title="需要人工验证", content=text, message=text)
    except Exception as exc:  # noqa: BLE001
        log.error("通知发送失败：%s", exc)
