"""人工验证中转站自动选择：固定公网 -> 临时公网 -> 本机自带。

配置（.env）：
  RELAY_TUNNEL_PRIORITY=fixed,temp,local     # 从高到低的优先级
  RELAY_FIXED_PUBLIC_URLS=                   # 固定公网基地址（逗号/空格分隔）
  RELAY_TEMP_PUBLIC_URLS=                    # 临时公网已知地址（逗号/空格分隔）
  RELAY_TEMP_TUNNEL_COMMAND=                 # 临时隧道启动命令（留空=内置 localhost.run SSH）
  RELAY_TEMP_AUTOSTART=true
  RELAY_TUNNEL_START_TIMEOUT=30
  RELAY_LOCAL_BASE_URL=                      # 留空默认 http://127.0.0.1:<server.port>
  RELAY_LOCAL_AUTOSTART=true
  RELAY_LOCAL_START_COMMAND=                 # 留空使用当前 Python -m autosignweb.main

行为：
  1) 逐级检查地址 /api/health；固定/临时公网地址不可达则降级；
  2) 临时公网没有有效地址时自动启动隧道（内置 localhost.run SSH 或自定义命令）；
  3) 本机公网未运行时可自动启动主服务；
  4) 选定地址后通过 webhook 推送 relay.ready 事件（同一地址每次进程仅推送一次）；
  5) 进程退出时清理本模块启动的临时隧道和本机服务子进程。
"""
from __future__ import annotations

import atexit
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from urllib.parse import urlsplit

from ..core.config import PROJECT_ROOT, env, get_settings
from ..core.logger import get_logger
from . import relay as relay_mod

log = get_logger()

_LOCK = threading.RLock()
_CACHE_TTL = 15.0
_SELECTED_BASE = ""
_SELECTED_KIND = ""
_SELECTED_TS = 0.0
_LAST_NOTIFIED_BASE = ""
_TEMP_PROC: subprocess.Popen | None = None
_TEMP_OUTPUT: deque[str] = deque(maxlen=120)
_LOCAL_PROC: subprocess.Popen | None = None

TYPE_LABELS = {"fixed": "固定公网", "temp": "临时公网", "local": "本机自带"}

_ORDER_ALIASES = {
    "fixed": "fixed",
    "public_fixed": "fixed",
    "public-fixed": "fixed",
    "固定公网": "fixed",
    "固定": "fixed",
    "temp": "temp",
    "temporary": "temp",
    "public_temp": "temp",
    "public-temp": "temp",
    "临时公网": "temp",
    "临时": "temp",
    "local": "local",
    "local_builtin": "local",
    "local-builtin": "local",
    "本机": "local",
    "本机自带": "local",
}


def _env_bool(name: str, default: bool = True) -> bool:
    raw = env(name, "").strip().lower()
    if not raw:
        return default
    return raw not in {"0", "false", "no", "off", "disabled"}


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(float(env(name, str(default)))))
    except (TypeError, ValueError):
        return default


def _split_urls(value: str) -> list[str]:
    out: list[str] = []
    for part in (value or "").replace(",", " ").replace("，", " ").split():
        base = part.strip().strip('"').strip("'").rstrip("/")
        if base and base not in out:
            out.append(base)
    return out


def _env_urls(name: str) -> list[str]:
    return _split_urls(env(name, ""))


def _is_local_url(url: str) -> bool:
    host = (urlsplit(url or "").hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1", "0.0.0.0"} or host.startswith("127.")


def _default_local_base() -> str:
    try:
        settings = get_settings()
        host = str(settings.server.get("host", "127.0.0.1"))
        port = settings.server.get("port", 8000)
        if host in ("0.0.0.0", "::", ""):
            host = "127.0.0.1"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{port}"
    except Exception:  # noqa: BLE001
        return "http://127.0.0.1:8000"


def _collect_urls() -> tuple[list[str], list[str], list[str]]:
    fixed: list[str] = []
    temp: list[str] = []
    local: list[str] = []

    def add(target: list[str], url: str) -> None:
        base = (url or "").strip().rstrip("/")
        if base and base not in target:
            target.append(base)

    for url in _env_urls("RELAY_FIXED_PUBLIC_URLS"):
        add(fixed, url)
    for url in _env_urls("RELAY_TEMP_PUBLIC_URLS"):
        add(temp, url)
    for url in _env_urls("RELAY_LOCAL_BASE_URL"):
        add(local, url)
    if not local:
        add(local, _default_local_base())
    return fixed, temp, local


def _priority_order() -> list[str]:
    raw = env("RELAY_TUNNEL_PRIORITY", "fixed,temp,local")
    order: list[str] = []
    for token in re.split(r"[,，\s]+", raw or ""):
        key = _ORDER_ALIASES.get(token.strip().lower())
        if key and key not in order:
            order.append(key)
    return order or ["fixed", "temp", "local"]


def _probe(base: str, timeout: float = 3.0) -> dict:
    try:
        return relay_mod.probe_relay_base(base, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return {"base": base, "ok": False, "ms": 0.0, "error": type(exc).__name__}


def _try_urls(urls: list[str], timeout: float = 3.0, *, label: str = "中转") -> str:
    for url in urls:
        result = _probe(url, timeout=timeout)
        if result.get("ok"):
            log.info("%s地址有效：%s", label, url)
            return url
        log.warning(
            "%s地址不可用：%s（%s）",
            label,
            url,
            result.get("error") or "unreachable",
        )
    return ""


def _remember(base: str, kind: str) -> str:
    global _SELECTED_BASE, _SELECTED_KIND, _SELECTED_TS, _LAST_NOTIFIED_BASE
    _SELECTED_BASE = base
    _SELECTED_KIND = kind
    _SELECTED_TS = time.time()
    try:
        relay_mod.set_public_base_cache(base, True)
    except Exception:  # noqa: BLE001
        pass
    if base != _LAST_NOTIFIED_BASE:
        _LAST_NOTIFIED_BASE = base
        try:
            from .notify import notify_relay_ready

            results = notify_relay_ready(base_url=base, relay_type=kind)
            if not results:
                log.warning("人工验证中转站地址未推送：通知未配置/未启用或没有可用通道")
            else:
                for result in results:
                    if result.ok:
                        log.info("人工验证中转站地址已推送（%s）", result.provider)
                    else:
                        log.warning(
                            "人工验证中转站地址推送失败（%s）：%s",
                            result.provider,
                            result.error or "unknown",
                        )
        except Exception as exc:  # noqa: BLE001
            log.warning("推送中转站地址失败：%s", exc)
    log.info("人工验证中转站已就绪：%s（%s）", base, TYPE_LABELS.get(kind, kind))
    return base


def _clear_selected() -> None:
    global _SELECTED_BASE, _SELECTED_KIND, _SELECTED_TS
    _SELECTED_BASE = ""
    _SELECTED_KIND = ""
    _SELECTED_TS = 0.0


def _selected_cached(now: float) -> bool:
    if not _SELECTED_BASE:
        return False
    if _SELECTED_KIND == "temp" and _TEMP_PROC is not None and _TEMP_PROC.poll() is not None:
        return False
    return (now - _SELECTED_TS) < _CACHE_TTL


def _selected_health_ok() -> bool:
    if not _SELECTED_BASE:
        return False
    if _SELECTED_KIND == "temp" and _TEMP_PROC is not None and _TEMP_PROC.poll() is not None:
        return False
    if _SELECTED_KIND == "local" and relay_mod.is_service_process():
        return True
    return bool(_probe(_SELECTED_BASE, timeout=3.0).get("ok"))


def _wait_local_health(local_urls: list[str], timeout: float) -> None:
    if not local_urls:
        return
    deadline = time.time() + max(0.0, timeout)
    while True:
        if any(_probe(url, timeout=1.5).get("ok") for url in local_urls):
            return
        if time.time() >= deadline:
            return
        time.sleep(0.4)


def _read_stream(proc: subprocess.Popen, buf: deque[str]) -> None:
    try:
        stream = proc.stdout
        if stream is None:
            return
        for line in iter(stream.readline, ""):
            if line:
                buf.append(line.rstrip("\n"))
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:  # noqa: BLE001
            pass


def _tail_output(buf: deque[str], n: int = 6) -> str:
    return " | ".join(list(buf)[-n:])


def _terminate_process(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    pid = proc.pid
    if pid is None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=5,
            )
        else:
            import signal

            descendants: list[int] = []
            if os.path.isdir("/proc"):
                children: dict[int, list[int]] = {}
                for entry in os.listdir("/proc"):
                    if not entry.isdigit():
                        continue
                    try:
                        with open(f"/proc/{entry}/stat", "r", encoding="utf-8") as f:
                            data = f.read()
                        rest = data[data.rfind(")") + 2:].split()
                        ppid = int(rest[1])
                        children.setdefault(ppid, []).append(int(entry))
                    except Exception:  # noqa: BLE001
                        continue
                stack = [pid]
                while stack:
                    current = stack.pop()
                    for child_pid in children.get(current, []):
                        descendants.append(child_pid)
                        stack.append(child_pid)
            for child_pid in reversed(descendants):
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except Exception:  # noqa: BLE001
                    pass
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception:  # noqa: BLE001
                proc.kill()
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.wait(timeout=3)
    except Exception:  # noqa: BLE001
        pass


def _stop_temp_process() -> None:
    global _TEMP_PROC
    proc = _TEMP_PROC
    _TEMP_PROC = None
    if proc is not None:
        _terminate_process(proc)


def _stop_local_process() -> None:
    global _LOCAL_PROC
    proc = _LOCAL_PROC
    _LOCAL_PROC = None
    if proc is not None:
        _terminate_process(proc)


_URL_RE = re.compile(r"https?://[^\s\"'<>]+")


def _extract_urls(text: str) -> list[str]:
    out: list[str] = []
    for raw in _URL_RE.findall(text or ""):
        url = raw.rstrip(").,;]}")
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if not host or host in {"localhost", "127.0.0.1", "::1", "0.0.0.0"}:
            continue
        if host == "localhost.run" and (parts.path or "").startswith("/docs"):
            continue
        if url not in out:
            out.append(url)
    return out


def _persist_temp_url(url: str) -> None:
    try:
        path = PROJECT_ROOT / ".env"
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        line = f"RELAY_TEMP_PUBLIC_URLS={url}"
        if re.search(r"^RELAY_TEMP_PUBLIC_URLS=.*$", text, re.M):
            text = re.sub(
                r"^RELAY_TEMP_PUBLIC_URLS=.*$",
                lambda _m: line,
                text,
                flags=re.M,
            )
        else:
            text = text.rstrip()
            if text:
                text += "\n"
            text += line + "\n"
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except Exception as exc:  # noqa: BLE001
        log.debug("写入临时中转地址到 .env 失败：%s", exc)


def _local_forward_target(local_urls: list[str]) -> str:
    for url in local_urls:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if not host:
            continue
        if host in {"localhost", "0.0.0.0", "::", "::1"}:
            host = "127.0.0.1"
        port = parts.port or (443 if parts.scheme == "https" else 80)
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"{host}:{port}"
    return "127.0.0.1:8000"


def _temp_provider_order() -> list[str]:
    """临时公网隧道提供方优先级；RELAY_TEMP_TUNNEL_PROVIDERS 逗号分隔。"""
    aliases = {
        "localhost.run": "localhost.run",
        "localhostrun": "localhost.run",
        "lhr": "localhost.run",
        "pinggy": "pinggy",
        "pinggy.io": "pinggy",
        "free.pinggy.io": "pinggy",
        "a.pinggy.io": "pinggy",
        "custom": "custom",
        "command": "custom",
    }
    raw = env("RELAY_TEMP_TUNNEL_PROVIDERS", "").strip()
    if raw:
        order: list[str] = []
        for token in re.split(r"[,，\s]+", raw):
            key = aliases.get(token.strip().lower())
            if key and key not in order:
                order.append(key)
        if order:
            return order
    if env("RELAY_TEMP_TUNNEL_COMMAND", "").strip():
        return ["custom"]
    return ["localhost.run", "pinggy"]


def _build_temp_tunnel_command(provider: str, local_urls: list[str]) -> tuple[bool, object] | None:
    """返回 (是否 shell 命令, 命令/参数列表)；配置不可用时返回 None。"""
    if provider == "custom":
        command = env("RELAY_TEMP_TUNNEL_COMMAND", "").strip()
        if not command:
            log.warning("临时公网提供方 custom 未配置 RELAY_TEMP_TUNNEL_COMMAND")
            return None
        log.info("启动临时公网隧道（custom）：%s", command)
        return True, command

    ssh = shutil.which("ssh")
    if not ssh:
        log.warning("未找到 ssh，无法启动临时公网提供方 %s", provider)
        return None
    target = _local_forward_target(local_urls)
    base_ssh = [
        ssh,
        # 后台隧道强制非交互模式：避免从终端启动时分配伪终端进入全屏交互界面
        "-T",
        "-o", "StrictHostKeyChecking=no",
        "-o", f"UserKnownHostsFile={os.devnull}",
        "-o", "ConnectTimeout=10",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        "-o", "ExitOnForwardFailure=yes",
    ]
    if provider == "localhost.run":
        args = base_ssh + [
            "-o", "BatchMode=yes",
            "-o", "PreferredAuthentications=none",
            "-R", f"80:{target}",
            "nokey@localhost.run",
        ]
        log.info("启动临时公网隧道（localhost.run）：%s", " ".join(args))
        return False, args
    if provider == "pinggy":
        args = base_ssh + [
            # Pinggy 免费隧道可能需要直接回车作为空密码，由 SSH_ASKPASS 自动提供空密码
            "-o", "PubkeyAuthentication=no",
            "-o", "NumberOfPasswordPrompts=1",
            "-p", "443",
            "-R", f"0:{target}",
            "free.pinggy.io",
        ]
        log.info("启动临时公网隧道（pinggy）：%s", " ".join(args))
        return False, args
    log.warning("未知的临时公网提供方：%s", provider)
    return None


def _pinggy_env() -> dict[str, str]:
    """为 Pinggy 的“空密码回车”提示提供自动应答（POSIX/Windows 均生成辅助脚本）。"""
    env_vars = os.environ.copy()
    logs_dir = PROJECT_ROOT / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        helper = logs_dir / "relay_ssh_askpass.bat"
        if not helper.exists():
            helper.write_text("@echo off\r\necho.\r\n", encoding="ascii")
    else:
        helper = logs_dir / "relay_ssh_askpass.sh"
        if not helper.exists() or not os.access(helper, os.X_OK):
            helper.write_text("#!/bin/sh\nprintf '\\n'\n", encoding="utf-8")
            try:
                os.chmod(helper, 0o700)
            except Exception:  # noqa: BLE001
                pass
    env_vars["SSH_ASKPASS"] = str(helper)
    env_vars["SSH_ASKPASS_REQUIRE"] = "force"
    if not env_vars.get("DISPLAY"):
        env_vars["DISPLAY"] = ":0"
    return env_vars


def _start_temp_tunnel_provider(provider: str, local_urls: list[str]) -> str:
    global _TEMP_PROC, _TEMP_OUTPUT
    _stop_temp_process()
    spec = _build_temp_tunnel_command(provider, local_urls)
    if spec is None:
        return ""
    use_shell, command_or_args = spec
    try:
        popen_kwargs = {
            "cwd": str(PROJECT_ROOT),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        if provider == "pinggy":
            popen_kwargs["env"] = _pinggy_env()
        if use_shell:
            proc = subprocess.Popen(
                str(command_or_args),
                shell=True,
                **popen_kwargs,
            )
        else:
            proc = subprocess.Popen(
                list(command_or_args),  # type: ignore[arg-type]
                **popen_kwargs,
            )
    except Exception as exc:  # noqa: BLE001
        log.error("启动临时公网隧道失败（%s）：%s", provider, exc)
        return ""

    _TEMP_PROC = proc
    _TEMP_OUTPUT = deque(maxlen=120)
    threading.Thread(
        target=_read_stream,
        args=(proc, _TEMP_OUTPUT),
        daemon=True,
        name="relay-temp-tunnel",
    ).start()

    timeout = _env_int("RELAY_TUNNEL_START_TIMEOUT", 30)
    deadline = time.time() + timeout
    candidates: list[str] = []
    last_probe: dict[str, float] = {}
    before_env = env("RELAY_TEMP_PUBLIC_URLS", "")
    success = False
    try:
        while time.time() < deadline:
            if proc.poll() is not None:
                log.warning(
                    "临时公网隧道进程已退出（code=%s），输出：%s",
                    proc.returncode,
                    _tail_output(_TEMP_OUTPUT),
                )
                return ""
            for url in _extract_urls("\n".join(list(_TEMP_OUTPUT))):
                if url not in candidates:
                    candidates.append(url)
            current_env = env("RELAY_TEMP_PUBLIC_URLS", "")
            if current_env != before_env:
                for url in _split_urls(current_env):
                    if url not in candidates:
                        candidates.append(url)
                before_env = current_env
            for url in candidates:
                if _is_local_url(url):
                    continue
                now = time.time()
                if now - last_probe.get(url, 0.0) < 2.0:
                    continue
                last_probe[url] = now
                if _probe(url, timeout=2.0).get("ok"):
                    _persist_temp_url(url)
                    log.info("临时公网隧道已就绪：%s", url)
                    success = True
                    return url
            time.sleep(0.5)
        log.warning(
            "临时公网隧道启动超时（%ss），输出：%s",
            timeout,
            _tail_output(_TEMP_OUTPUT),
        )
        return ""
    finally:
        if not success:
            _stop_temp_process()


def _start_temp_tunnel(local_urls: list[str]) -> str:
    providers = _temp_provider_order()
    for provider in providers:
        log.info("尝试临时公网隧道提供方：%s", provider)
        base = _start_temp_tunnel_provider(provider, local_urls)
        if base:
            return base
        log.warning("临时公网隧道提供方 %s 启动失败/超时", provider)
    return ""


def _start_local_service(local_urls: list[str]) -> str:
    global _LOCAL_PROC
    if _LOCAL_PROC is not None and _LOCAL_PROC.poll() is not None:
        _LOCAL_PROC = None
    proc = _LOCAL_PROC
    log_path = PROJECT_ROOT / "logs" / "relay_local_server.log"
    if proc is None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        command = env("RELAY_LOCAL_START_COMMAND", "").strip()
        try:
            log_fh = open(log_path, "ab")
        except Exception:  # noqa: BLE001
            log_fh = None
        try:
            if command:
                log.info("启动本机中转主服务（自定义命令）：%s", command)
                proc = subprocess.Popen(
                    command,
                    shell=True,
                    cwd=str(PROJECT_ROOT),
                    stdout=log_fh or subprocess.DEVNULL,
                    stderr=subprocess.STDOUT,
                )
            else:
                cmd = [sys.executable or "python", "-m", "autosignweb.main"]
                log.info("启动本机中转主服务：%s", " ".join(cmd))
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(PROJECT_ROOT),
                    stdout=log_fh or subprocess.DEVNULL,
                    stderr=subprocess.STDOUT,
                )
        except Exception as exc:  # noqa: BLE001
            log.error("启动本机中转主服务失败：%s", exc)
            return ""
        finally:
            if log_fh is not None:
                log_fh.close()
        _LOCAL_PROC = proc

    timeout = _env_int("RELAY_TUNNEL_START_TIMEOUT", 30)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            log.warning(
                "本机中转主服务进程已退出（code=%s），查看日志：%s",
                proc.returncode,
                log_path,
            )
            if proc is _LOCAL_PROC:
                _LOCAL_PROC = None
            return ""
        for url in local_urls:
            if _probe(url, timeout=1.5).get("ok"):
                log.info("本机中转主服务已就绪：%s", url)
                return url
        time.sleep(0.5)
    log.warning("本机中转主服务启动超时（%ss），查看日志：%s", timeout, log_path)
    _stop_local_process()
    return ""


def ensure_relay_base(force: bool = False) -> str:
    """按优先级检查并准备可用中转地址，必要时自动启动临时隧道/本机服务。"""
    with _LOCK:
        now = time.time()
        if not force and _selected_cached(now):
            return _SELECTED_BASE
        if not force and _SELECTED_BASE:
            if _selected_health_ok():
                _SELECTED_TS = time.time()
                try:
                    relay_mod.set_public_base_cache(_SELECTED_BASE, True)
                except Exception:  # noqa: BLE001
                    pass
                return _SELECTED_BASE
            log.warning("已选中转地址不可用，重新选择：%s", _SELECTED_BASE)
            _clear_selected()

        fixed, temp, local = _collect_urls()
        order = _priority_order()
        if force or not _SELECTED_BASE:
            log.info(
                "人工验证中转优先级=%s | 固定公网=%s | 临时公网=%s | 本机=%s",
                order,
                fixed or "[]",
                temp or "[]",
                local or "[]",
            )

        # 主服务启动早期：固定/临时公网健康检查实际会打到本机服务，先等本地监听就绪
        if relay_mod.is_service_process() and any(k in ("fixed", "temp") for k in order):
            _wait_local_health(local, timeout=min(10, _env_int("RELAY_TUNNEL_START_TIMEOUT", 30)))

        for kind in order:
            if kind == "fixed":
                base = _try_urls(fixed, timeout=3.0, label="固定公网")
                if base:
                    return _remember(base, "fixed")
                log.info("固定公网中转不可用，尝试降级")
            elif kind == "temp":
                base = _try_urls(temp, timeout=3.0, label="临时公网")
                if base:
                    return _remember(base, "temp")
                if _env_bool("RELAY_TEMP_AUTOSTART", True):
                    if temp:
                        log.warning("临时公网已配置地址全部不可用，准备自动启动新隧道")
                    else:
                        log.info("未配置临时公网地址，准备自动启动新隧道")
                    base = _start_temp_tunnel(local)
                    if base:
                        return _remember(base, "temp")
                log.warning("临时公网中转不可用，尝试降级")
            elif kind == "local":
                base = _try_urls(local, timeout=2.0, label="本机中转")
                if base:
                    return _remember(base, "local")
                if relay_mod.is_service_process():
                    if local:
                        return _remember(local[0], "local")
                    continue
                if _env_bool("RELAY_LOCAL_AUTOSTART", True):
                    base = _start_local_service(local)
                    if base:
                        # 主服务启动后其自身会按优先级准备隧道；稍等并从高优先级复查一次
                        if any(k in order for k in ("fixed", "temp")):
                            deadline = time.time() + min(10, _env_int("RELAY_TUNNEL_START_TIMEOUT", 30))
                            while time.time() < deadline:
                                fixed2, temp2, _ = _collect_urls()
                                for k, urls in (("fixed", fixed2), ("temp", temp2)):
                                    if k not in order:
                                        continue
                                    found = _try_urls(
                                        urls,
                                        timeout=1.5,
                                        label=("固定公网" if k == "fixed" else "临时公网"),
                                    )
                                    if found:
                                        return _remember(found, k)
                                time.sleep(1.0)
                        return _remember(base, "local")
                log.error("本机自带中转不可用")
        raise RuntimeError("人工验证中转站所有优先级均不可用")


def _startup_worker() -> None:
    time.sleep(1.0)
    try:
        log.info("检查人工验证中转站隧道/服务...")
        base = ensure_relay_base(force=True)
        log.info("人工验证中转站地址：%s", base)
    except Exception as exc:  # noqa: BLE001
        log.error("人工验证中转站自动准备失败：%s", exc)


def start_relay_tunnel_background() -> None:
    """主服务启动时后台检查/启动中转隧道；不阻塞 FastAPI 启动。"""
    threading.Thread(
        target=_startup_worker,
        name="relay-tunnel-init",
        daemon=True,
    ).start()


def cleanup_relay_tunnels() -> None:
    """清理本模块自动启动的临时隧道与本机服务进程（幂等）。"""
    with _LOCK:
        _stop_temp_process()
        _stop_local_process()
        _clear_selected()


atexit.register(cleanup_relay_tunnels)
