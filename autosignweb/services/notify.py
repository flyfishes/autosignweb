"""消息通知模块：任务完成 / 失败 / 触发人工验证的事件推送。

设计目标：
  - 统一事件模型（event + 上下文字段），业务代码只调用高层函数，不关心通道细节
  - 默认内置「自定义 Webhook」通道（HTTP + 可配置 Bearer 鉴权 + 自定义消息体模板）
  - Provider 注册表可扩展：未来接入企业微信/钉钉/飞书/邮件/Server酱等，只需新增
    BaseNotifier 子类并 register_notifier("type", Cls)，配置里指定 type 即可

配置位置：config/settings.yaml -> notifications（详见该文件注释）
环境变量兜底：未配置 notifications 时读取 NOTIFY_WEBHOOK_URL / NOTIFY_WEBHOOK_TOKEN

事件：
  - task.success                  任务完成（含 already_signed）
  - task.failed                   任务失败
  - manual_verification.required  触发人工验证（消息体包含中转站地址 relay_url）

合并策略：
  - 同一批（并发或间隔小于 merge_window_seconds 的连续）执行的成功任务，结果先进入缓冲区，
    待本批全部任务结束后合并为一条 task.success 通知，只推送一次 Webhook
  - 失败任务不参与合并，逐条立即推送 task.failed
"""
from __future__ import annotations

import json
import re
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from ..core.config import env, get_settings
from ..core.logger import get_logger

log = get_logger()

# ---------- 事件常量 ----------
EVENT_TASK_SUCCESS = "task.success"
EVENT_TASK_FAILED = "task.failed"
EVENT_MANUAL_VERIFICATION = "manual_verification.required"
EVENT_RELAY_READY = "relay.ready"

EVENT_LABELS = {
    EVENT_TASK_SUCCESS: "任务完成",
    EVENT_TASK_FAILED: "任务失败",
    EVENT_MANUAL_VERIFICATION: "触发人工验证",
    EVENT_RELAY_READY: "人工验证中转站就绪",
}
DEFAULT_EVENTS = [
    EVENT_TASK_SUCCESS,
    EVENT_TASK_FAILED,
    EVENT_MANUAL_VERIFICATION,
    EVENT_RELAY_READY,
]

# 默认消息体（字典结构，值里的 {{字段}} 为占位符，发送时递归替换后 JSON 序列化）
DEFAULT_BODY_TEMPLATE: dict[str, Any] = {
    "event": "{{event}}",
    "event_label": "{{event_label}}",
    "title": "{{title}}",
    "task_name": "{{task_name}}",
    "status": "{{status}}",
    "message": "{{message}}",
    "content": "{{content}}",
    "relay_url": "{{relay_url}}",
    "relay_type": "{{relay_type}}",
    "task_id": "{{task_id}}",
    "tunnel_warning": "{{tunnel_warning}}",
    "timestamp": "{{timestamp}}",
}

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.\-]+)\s*\}\}")
# JSON 字符串模板中"裸写"的占位符（引号外，如 "n": {{duration_ms}}）先包成带标记的字符串，
# 解析后再还原为原生类型（数字/布尔/数组/对象），避免手工拼 JSON 的转义与类型问题
_TYPED_MARK_PREFIX = "__AS_PH__"
_TYPED_MARK_SUFFIX = "__"
_TYPED_MARK_RE = re.compile(r"^__AS_PH__([A-Za-z0-9_.\-]+)__$")


def _looks_like_json(text: str) -> bool:
    s = text.strip()
    return (s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]"))


def _quote_unquoted_placeholders(template: str) -> str:
    """把 JSON 字符串模板中引号外的 {{key}} 变成带标记的 JSON 字符串，使其可被 json.loads 解析。"""
    out: list[str] = []
    i = 0
    n = len(template)
    in_str = False
    while i < n:
        ch = template[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                out.append(template[i : i + 2])
                i += 2
                continue
            if ch == '"':
                in_str = False
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if template.startswith("{{", i):
            m = _PLACEHOLDER_RE.match(template, i)
            if m:
                out.append(f'"{_TYPED_MARK_PREFIX}{m.group(1)}{_TYPED_MARK_SUFFIX}"')
                i = m.end()
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _render_json_node(node: Any, context: dict[str, Any]) -> Any:
    """递归替换已解析的 JSON 模板：标记串还原原生类型，引号内占位符按字符串插值。"""
    if isinstance(node, str):
        m = _TYPED_MARK_RE.match(node)
        if m:
            # 保留 int/float/bool/list/dict 等原生类型；None 输出 JSON null
            return context.get(m.group(1), "")
        return _substitute(node, context)
    if isinstance(node, dict):
        return {
            _substitute(str(k), context): _render_json_node(v, context)
            for k, v in node.items()
        }
    if isinstance(node, list):
        return [_render_json_node(v, context) for v in node]
    return node


# ---------- 配置模型 ----------
class WebhookAuthConfig(BaseModel):
    """Webhook 鉴权配置：默认 Bearer Token。"""

    type: str = "bearer"                 # bearer / none
    token: str = ""                      # 直接写 token（不推荐入库）
    token_env: str = "NOTIFY_WEBHOOK_TOKEN"  # 或从环境变量读取（优先于空 token）
    header_name: str = "Authorization"   # 鉴权请求头名
    prefix: str = "Bearer"               # 值 = "Bearer <token>"；留空则只发 token


class WebhookProviderConfig(BaseModel):
    """自定义 Webhook 通道配置。"""

    type: str = "webhook"
    name: str = "webhook"
    enabled: bool = True
    url: str = ""                        # 直接写 URL
    url_env: str = "NOTIFY_WEBHOOK_URL"  # URL 为空时从该环境变量读取
    method: str = "POST"                 # POST / PUT / PATCH
    headers: dict[str, str] = Field(default_factory=dict)
    auth: WebhookAuthConfig = Field(default_factory=WebhookAuthConfig)
    timeout: float = 10.0
    # 自定义消息体：dict/list（推荐，递归替换占位符后 JSON 发送）或字符串模板
    # 字符串模板若替换后是合法 JSON 会按 JSON 发送，否则按文本发送
    body_template: Any = None
    events: list[str] = Field(default_factory=list)  # 该通道订阅的事件；空=订阅全局事件


class NotificationsConfig(BaseModel):
    enabled: bool = True
    events: list[str] = Field(default_factory=lambda: list(DEFAULT_EVENTS))
    providers: list[dict[str, Any]] = Field(default_factory=list)
    # 成功任务合并推送：同一批执行的成功结果合并为一条通知；失败任务逐条立即推送
    merge_success: bool = True
    merge_window_seconds: float = 5.0


# ---------- 结果对象 ----------
@dataclass
class NotifyResult:
    provider: str
    type: str
    ok: bool
    status_code: int = 0
    error: str = ""
    skipped: bool = False


# ---------- 模板渲染 ----------
def _to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _substitute(template: str, context: dict[str, Any], *, json_escape: bool = False) -> str:
    def repl(match: re.Match[str]) -> str:
        value = context.get(match.group(1), "")
        text = _to_text(value)
        if json_escape:
            # JSON 字符串值内部转义（不含首尾引号）
            return json.dumps(text, ensure_ascii=False)[1:-1]
        return text

    return _PLACEHOLDER_RE.sub(repl, template)


def render_template(template: Any, context: dict[str, Any]) -> Any:
    """递归替换 dict/list/str 中的 {{key}} 占位符（保留非字符串类型）。"""
    if isinstance(template, str):
        return _substitute(template, context)
    if isinstance(template, dict):
        return {k: render_template(v, context) for k, v in template.items()}
    if isinstance(template, list):
        return [render_template(v, context) for v in template]
    return template


def render_webhook_body(template: Any, context: dict[str, Any]) -> tuple[str, bool]:
    """渲染消息体，返回 (body_text, is_json)。

    支持的模板形态：
      1) dict / list（YAML 结构）：递归替换 {{字段}} 后 JSON 序列化发送
      2) JSON 字符串（单行或 YAML `|` 多行块）：先按 JSON 解析再替换
         - 引号内 "{{字段}}"：按字符串插值（引号/换行自动转义）
         - 引号外裸 {{字段}}：保留原生类型（数字 / 布尔 / 数组 / 对象）
      3) 其他字符串：纯文本模板替换；替换结果恰为合法 JSON 时按 JSON 发送
    """
    if template is None or template == "" or template == {}:
        template = DEFAULT_BODY_TEMPLATE

    if isinstance(template, str):
        stripped = template.strip()
        if not stripped:
            template = DEFAULT_BODY_TEMPLATE
        else:
            if _looks_like_json(stripped):
                try:
                    parsed = json.loads(_quote_unquoted_placeholders(template))
                except Exception as exc:  # noqa: BLE001
                    log.warning(
                        "消息体 JSON 模板解析失败（%s），将按原始文本处理：%s", exc, stripped[:80]
                    )
                else:
                    return json.dumps(_render_json_node(parsed, context), ensure_ascii=False), True
            raw = _substitute(template, context, json_escape=False)
            try:
                return json.dumps(json.loads(raw), ensure_ascii=False), True
            except Exception:  # noqa: BLE001
                pass
            # 文本内含引号/换行时，尝试按 JSON 转义后再解析（适用于 JSON 字符串模板）
            escaped = _substitute(template, context, json_escape=True)
            try:
                return json.dumps(json.loads(escaped), ensure_ascii=False), True
            except Exception:  # noqa: BLE001
                return raw, False

    rendered = render_template(template, context)
    return json.dumps(rendered, ensure_ascii=False), True


# ---------- Provider 抽象与注册表 ----------
class BaseNotifier(ABC):
    """通知通道基类；新增推送方式继承本类并注册到 NOTIFIERS。"""

    type: ClassVar[str] = ""

    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = dict(spec)
        self.name = str(self.spec.get("name") or self.spec.get("type") or self.type or "notifier")
        self.enabled = bool(self.spec.get("enabled", True))
        raw_events = self.spec.get("events") or []
        self.events = [str(e) for e in raw_events] if isinstance(raw_events, (list, tuple)) else []

    def accepts(self, event: str) -> bool:
        return self.enabled and (not self.events or event in self.events)

    @abstractmethod
    def send(self, context: dict[str, Any]) -> NotifyResult:
        """发送通知；实现方应自行捕获异常并返回 NotifyResult。"""


NOTIFIERS: dict[str, type[BaseNotifier]] = {}


def register_notifier(type_name: str, cls: type[BaseNotifier]) -> None:
    """注册通知通道类型（供扩展，如 register_notifier('wecom', WeComNotifier)）。"""
    NOTIFIERS[type_name] = cls
    if not getattr(cls, "type", ""):
        cls.type = type_name  # type: ignore[attr-defined]


def unregister_notifier(type_name: str) -> None:
    NOTIFIERS.pop(type_name, None)


class WebhookNotifier(BaseNotifier):
    """自定义 Webhook 通道：默认 Bearer 鉴权 + 可自定义消息体模板。"""

    type = "webhook"

    def __init__(self, spec: dict[str, Any]) -> None:
        super().__init__(spec)
        self.cfg = WebhookProviderConfig.model_validate(spec)
        self._check_body_template()

    def _check_body_template(self) -> None:
        """配置加载时校验 JSON 字符串模板，格式错误尽早告警。"""
        tpl = self.cfg.body_template
        if isinstance(tpl, str) and _looks_like_json(tpl):
            try:
                json.loads(_quote_unquoted_placeholders(tpl))
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    "通知通道 %s 的 body_template 不是合法 JSON（%s），发送时会退回文本处理",
                    self.name, exc,
                )

    def _resolve_url(self) -> str:
        url = (self.cfg.url or "").strip()
        if not url and self.cfg.url_env:
            url = env(self.cfg.url_env, "").strip()
        return url

    def _build_headers(self) -> dict[str, str]:
        headers = {str(k): str(v) for k, v in (self.cfg.headers or {}).items()}
        auth = self.cfg.auth
        if auth.type.lower() == "bearer":
            token = (auth.token or "").strip()
            if not token and auth.token_env:
                token = env(auth.token_env, "").strip()
            if token:
                value = f"{auth.prefix} {token}".strip() if auth.prefix else token
                headers[auth.header_name] = value
        return headers

    def send(self, context: dict[str, Any]) -> NotifyResult:
        url = self._resolve_url()
        if not url:
            log.debug("通知通道 %s 未配置 URL（url/url_env=%s），跳过", self.name, self.cfg.url_env)
            return NotifyResult(provider=self.name, type=self.type, ok=False, skipped=True)

        headers = self._build_headers()
        body_text, is_json = render_webhook_body(self.cfg.body_template, context)
        if not any(k.lower() == "content-type" for k in headers):
            headers["Content-Type"] = (
                "application/json; charset=utf-8" if is_json else "text/plain; charset=utf-8"
            )

        try:
            import httpx

            resp = httpx.request(
                self.cfg.method.upper(),
                url,
                headers=headers,
                content=body_text.encode("utf-8"),
                timeout=self.cfg.timeout,
                follow_redirects=False,
            )
            ok = 200 <= resp.status_code < 300
            if ok:
                log.info("通知已发送[%s] event=%s HTTP %s", self.name, context.get("event", ""), resp.status_code)
            else:
                snippet = (resp.text or "")[:200].replace("\n", " ")
                log.error(
                    "通知发送失败[%s] event=%s HTTP %s：%s",
                    self.name, context.get("event", ""), resp.status_code, snippet,
                )
            return NotifyResult(
                provider=self.name, type=self.type, ok=ok, status_code=resp.status_code,
                error="" if ok else f"HTTP {resp.status_code}",
            )
        except Exception as exc:  # noqa: BLE001
            safe_host = ""
            try:
                safe_host = urlparse(url).hostname or ""
            except Exception:  # noqa: BLE001
                pass
            log.error(
                "通知发送异常[%s] event=%s host=%s：%s: %s",
                self.name, context.get("event", ""), safe_host, type(exc).__name__, str(exc)[:200],
            )
            return NotifyResult(
                provider=self.name, type=self.type, ok=False,
                error=f"{type(exc).__name__}: {str(exc)[:200]}",
            )


register_notifier("webhook", WebhookNotifier)


# ---------- 通知管理器 ----------
class NotificationManager:
    """根据配置构建通道并分发事件。"""

    def __init__(self, config: NotificationsConfig) -> None:
        self.config = config
        self.notifiers: list[BaseNotifier] = []
        for raw in config.providers or []:
            if not isinstance(raw, dict):
                log.warning("忽略无效通知通道配置（非字典）：%r", raw)
                continue
            typ = str(raw.get("type") or "webhook")
            cls = NOTIFIERS.get(typ)
            if cls is None:
                log.warning(
                    "未知通知通道类型 %s（provider=%s），已跳过；可用类型：%s",
                    typ, raw.get("name"), list(NOTIFIERS.keys()),
                )
                continue
            try:
                self.notifiers.append(cls(raw))
            except Exception as exc:  # noqa: BLE001
                log.error("初始化通知通道失败（type=%s provider=%s）：%s", typ, raw.get("name"), exc)

    @classmethod
    def from_settings(cls) -> "NotificationManager":
        raw = getattr(get_settings(), "notifications", None) or {}
        if raw:
            try:
                cfg = NotificationsConfig.model_validate(raw)
            except Exception as exc:  # noqa: BLE001
                log.error("notifications 配置无效，使用环境变量兜底：%s", exc)
                cfg = cls._env_fallback_config()
        else:
            cfg = cls._env_fallback_config()
        # relay.ready 用于推送人工验证中转地址，即使用户沿用旧 events 配置也自动补上
        if cfg.events and EVENT_RELAY_READY not in cfg.events:
            cfg.events.append(EVENT_RELAY_READY)
        return cls(cfg)

    @staticmethod
    def _env_fallback_config() -> NotificationsConfig:
        """未配置 notifications 时的默认通道：NOTIFY_WEBHOOK_URL + Bearer NOTIFY_WEBHOOK_TOKEN。"""
        return NotificationsConfig(
            enabled=True,
            events=list(DEFAULT_EVENTS),
            providers=[
                {
                    "type": "webhook",
                    "name": "env_webhook",
                    "url_env": "NOTIFY_WEBHOOK_URL",
                    "auth": {"type": "bearer", "token_env": "NOTIFY_WEBHOOK_TOKEN"},
                }
            ],
        )

    def notify(self, event: str, **fields: Any) -> list[NotifyResult]:
        """分发事件；返回各通道发送结果。任何异常都不会抛给业务调用方。"""
        try:
            if not self.config.enabled:
                log.debug("通知模块已关闭，跳过事件 %s", event)
                return []
            if self.config.events and event not in self.config.events:
                log.debug("事件 %s 未订阅（events=%s），跳过", event, self.config.events)
                return []

            context: dict[str, Any] = {
                "event": event,
                "event_label": EVENT_LABELS.get(event, event),
                "title": "",
                "content": "",
                "message": "",
                "task_name": "",
                "status": "",
                "relay_url": "",
                "relay_type": "",
                "task_id": "",
                "instruction": "",
                "tunnel_warning": "",
                "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
            for k, v in fields.items():
                context[k] = "" if v is None else v
            if not context.get("message"):
                context["message"] = context.get("content", "")
            if not context.get("content"):
                context["content"] = context.get("message", "")

            results: list[NotifyResult] = []
            for notifier in self.notifiers:
                if not notifier.accepts(event):
                    continue
                try:
                    res = notifier.send(context)
                except Exception as exc:  # noqa: BLE001
                    log.error("通知通道 %s 发送异常：%s", notifier.name, exc)
                    res = NotifyResult(
                        provider=notifier.name, type=notifier.type, ok=False,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                results.append(res)
            if not results:
                log.debug("事件 %s 没有可用的通知通道（或均未订阅/未配置 URL）", event)
            return results
        except Exception as exc:  # noqa: BLE001
            log.error("通知分发异常（event=%s）：%s", event, exc)
            return []


# ---------- 模块级 API ----------
def notify(event: str, **fields: Any) -> list[NotifyResult]:
    """按 settings 的分发配置发送事件。"""
    try:
        return NotificationManager.from_settings().notify(event, **fields)
    except Exception as exc:  # noqa: BLE001
        log.error("通知发送失败（event=%s）：%s", event, exc)
        return []


def _notify_settings() -> dict[str, Any]:
    try:
        raw = getattr(get_settings(), "notifications", None) or {}
        return raw if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _merge_success_enabled() -> bool:
    return bool(_notify_settings().get("merge_success", True))


def _merge_window_seconds() -> float:
    raw = _notify_settings().get("merge_window_seconds", 5)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        val = 5.0
    return max(0.1, val)


# ---------- 成功任务合并缓冲区 ----------
class _SuccessAggregator:
    """收集成功任务的上下文，在一批任务全部结束后合并为一条通知。

    判定「同一批」：
      - 任务执行期间（active > 0）不推送；
      - 最后一个任务结束后等待 merge_window_seconds 宽限期，期间若有新任务启动则取消本次推送，
        等新任务结束后重新计时；
      - 宽限期到且无任务执行，把缓冲区里的全部成功结果合并成一条 task.success；
      - 失败任务不进入缓冲区，由调用方立即单独推送。
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pending: list[dict[str, Any]] = []
        self._active = 0
        self._timer: threading.Timer | None = None

    def task_started(self) -> None:
        with self._lock:
            self._active += 1
            self._cancel_timer_locked()

    def task_finished(self) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)
            if self._active == 0 and self._pending:
                self._schedule_locked()

    def add_success(self, fields: dict[str, Any]) -> None:
        with self._lock:
            self._pending.append(fields)
            if self._active == 0:
                self._schedule_locked()

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def flush(self) -> None:
        """忽略宽限期立即推送缓冲区中的成功结果（用于服务关闭等场景）。"""
        items = self._take_all()
        if items:
            _send_merged_success(items)

    def _take_all(self) -> list[dict[str, Any]]:
        with self._lock:
            self._cancel_timer_locked()
            items, self._pending = self._pending, []
            return items

    def _cancel_timer_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _schedule_locked(self) -> None:
        self._cancel_timer_locked()
        timer = threading.Timer(_merge_window_seconds(), self._on_window_elapsed)
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _on_window_elapsed(self) -> None:
        with self._lock:
            self._timer = None
            if self._active > 0 or not self._pending:
                return
            items, self._pending = self._pending, []
        _send_merged_success(items)


_aggregator = _SuccessAggregator()


def task_started() -> None:
    """任务开始执行时调用：暂停成功合并推送并等待本批全部结束。"""
    _aggregator.task_started()


def task_finished() -> None:
    """任务执行结束时调用（无论成功失败）：最后一批结束时触发合并推送。"""
    _aggregator.task_finished()


def flush_pending_notifications() -> None:
    """立即推送仍在缓冲区中的成功任务通知（服务关闭时调用）。"""
    try:
        _aggregator.flush()
    except Exception as exc:  # noqa: BLE001
        log.error("刷新待发送通知异常：%s", exc)


def _send_merged_success(items: list[dict[str, Any]]) -> list[NotifyResult]:
    """把一批成功任务的上下文合并为一条 task.success 通知送出。"""
    try:
        fields = _merged_success_fields(items)
        return notify(EVENT_TASK_SUCCESS, **fields)
    except Exception as exc:  # noqa: BLE001
        log.error("合并成功通知发送失败：%s", exc)
        return []


def _merged_success_fields(items: list[dict[str, Any]]) -> dict[str, Any]:
    if len(items) == 1:
        return dict(items[0])
    names = [str(it.get("task_name", "")) for it in items]
    statuses = [str(it.get("status", "")) for it in items]
    lines: list[str] = []
    tasks: list[dict[str, Any]] = []
    total_ms = 0
    for it in items:
        name = str(it.get("task_name", ""))
        status = str(it.get("status", ""))
        message = str(it.get("message", "") or "无说明")
        duration_ms = int(it.get("duration_ms", 0) or 0)
        total_ms += duration_ms
        lines.append(f"- 任务「{name}」状态={status}：{message}（耗时 {duration_ms}ms）")
        tasks.append(
            {
                "task_name": name,
                "status": status,
                "message": str(it.get("message", "")),
                "duration_ms": duration_ms,
                "screenshot": str(it.get("screenshot", "")),
                "steps": it.get("steps", []),
            }
        )
    status = statuses[0] if len(set(statuses)) == 1 else "success"
    content = f"以下 {len(items)} 个任务执行完成：\n" + "\n".join(lines)
    return {
        "title": f"任务完成（{len(items)} 个任务）",
        "task_name": ",".join(names),
        "status": status,
        "message": content,
        "content": content,
        "duration_ms": total_ms,
        "screenshot": "",
        "steps": [],
        "task_count": len(items),
        "tasks": tasks,
    }


def notify_task_result(
    task_name: str,
    status: Any,
    message: str = "",
    *,
    duration_ms: int = 0,
    screenshot: str = "",
    steps: list[str] | None = None,
) -> list[NotifyResult]:
    """任务完成/失败通知。status 可为 RunStatus 或字符串（success/already_signed/failed/skipped）。

    - failed：立即单独推送 task.failed
    - success / already_signed：进入合并缓冲区，同一批任务结束后合并推送一次 task.success
      （merge_success=false 时退化为逐条立即推送）
    """
    status_value = getattr(status, "value", None) or str(status)
    if status_value == "skipped":
        return []
    if status_value == "failed":
        title = f"任务失败：{task_name}"
        content = f"任务「{task_name}」状态={status_value}：{message or '无说明'}"
        return notify(
            EVENT_TASK_FAILED,
            title=title,
            task_name=task_name,
            status=status_value,
            message=message or "",
            content=content,
            duration_ms=duration_ms,
            screenshot=screenshot or "",
            steps=steps or [],
        )

    title = (
        f"任务完成：{task_name}"
        if status_value == "success"
        else f"任务完成（{status_value}）：{task_name}"
    )
    content = f"任务「{task_name}」状态={status_value}：{message or '无说明'}"
    fields = {
        "title": title,
        "task_name": task_name,
        "status": status_value,
        "message": message or "",
        "content": content,
        "duration_ms": duration_ms,
        "screenshot": screenshot or "",
        "steps": steps or [],
    }
    if not _merge_success_enabled():
        return notify(EVENT_TASK_SUCCESS, **fields)
    _aggregator.add_success(fields)
    return []


def notify_manual_verification(
    *,
    title: str = "人工验证",
    relay_url: str = "",
    instruction: str = "",
    task_id: str = "",
    content: str = "",
    **extra: Any,
) -> list[NotifyResult]:
    """触发人工验证通知：消息体固定包含中转站地址字段 relay_url。"""
    display_title = f"需要人工验证：{title}" if title else "需要人工验证"
    body = content or instruction or "请打开中转站完成验证并提交结果"
    tunnel_warning = ""
    if relay_url:
        try:
            from .relay import relay_tunnel_warning as _relay_tunnel_warning

            tunnel_warning = _relay_tunnel_warning(relay_url)
        except Exception as exc:  # noqa: BLE001
            log.debug("检测中转隧道状态失败：%s", exc)
    if tunnel_warning:
        body = f"{tunnel_warning}\n\n{body}"
        log.debug("人工验证通知附加隧道提醒：%s", tunnel_warning)
    fields: dict[str, Any] = {
        "title": display_title,
        "relay_url": relay_url or "",
        "instruction": instruction or "",
        "task_id": task_id or "",
        "content": body,
        "message": body,
        "tunnel_warning": tunnel_warning,
    }
    fields.update(extra)
    return notify(EVENT_MANUAL_VERIFICATION, **fields)


def notify_relay_ready(*, base_url: str, relay_type: str = "", message: str = "") -> list[NotifyResult]:
    """人工验证中转站准备完成时推送地址（固定公网/临时公网/本机自带）。"""
    labels = {"fixed": "固定公网", "temp": "临时公网", "local": "本机自带"}
    type_label = labels.get(relay_type, relay_type or "")
    body = f"人工验证中转站已就绪\n地址：{base_url}"
    if type_label:
        body += f"\n类型：{type_label}"
    if message:
        body += f"\n{message}"
    return notify(
        EVENT_RELAY_READY,
        title="人工验证中转站已就绪",
        relay_url=base_url,
        relay_type=type_label,
        content=body,
        message=body,
    )
