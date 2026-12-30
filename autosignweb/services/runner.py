"""任务编排器：串联 cookie加载 -> 登录判定 -> 签到 -> 结果判定 -> 日志存储/通知。

设置单任务总执行时间上限时，任务实际执行会放到独立子进程中进行，
父进程等待超时后强制终止子进程及其浏览器子进程，确保任务不会超时继续运行。
"""
from __future__ import annotations

import multiprocessing
import os
import subprocess
import threading
import time
from datetime import datetime

from ..auth import build_login
from ..auth.base import BaseLogin, LoginConfigError
from ..browser.manager import BrowserManager
from ..core.config import PROJECT_ROOT, get_settings
from ..core.logger import get_logger
from ..core.models import LoginType, RunStatus, TaskConfig, TaskResult
from ..core.storage import get_store
from .checkin import CheckinExecutor
from .notify import notify_task_result, task_finished, task_started
from .verification import solve_waf_text

log = get_logger()

_STATUS_MAP = {
    "success": RunStatus.SUCCESS,
    "already_signed": RunStatus.ALREADY_SIGNED,
    "failed": RunStatus.FAILED,
}

_SPAWN_ENV_LOCK = threading.Lock()


def _wait_logged_in(login: BaseLogin, timeout_ms: int | None = None) -> bool:
    """轮询等待登录态渲染完成（SPA/异步跳转），避免页面刚打开时过早判为未登录。"""
    if timeout_ms is None:
        timeout_ms = int(get_settings().timeouts.get("login_check", 6) * 1000)
    if login.is_logged_in():
        return True
    deadline = time.time() + timeout_ms / 1000.0
    while time.time() < deadline:
        login.page.wait_for_timeout(300)
        if login.is_logged_in():
            return True
    return False


def _effective_task_timeout(task: TaskConfig) -> int:
    """任务总执行时间上限（秒）；0=不限制。任务级 task_timeout 优先于全局配置。"""
    raw = getattr(task, "task_timeout", None)
    if raw is None:
        raw = get_settings().timeouts.get("task_timeout", 0)
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


def _internal_api_base() -> str:
    """返回当前主服务的本机 API 基地址，供任务子进程与 Web 进程共享中转任务。"""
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


def _execute_task(
    task: TaskConfig,
    headless: bool | None = None,
    *,
    enable_debug_close: bool = True,
) -> TaskResult:
    """执行任务浏览器流程并返回结果；不做落库、通知与任务计数。"""
    started = datetime.now()
    t0 = time.time()
    steps: list[str] = []
    screenshot = ""

    result = TaskResult(
        task_name=task.name,
        status=RunStatus.FAILED,
        started_at=started.strftime("%Y-%m-%d %H:%M:%S"),
    )

    def record(msg: str) -> None:
        steps.append(msg)
        log.info("[%s] %s", task.name, msg)

    try:
        try:
            effective_headless = (
                task.browser_headless if task.browser_headless is not None else headless
            )
            with BrowserManager(
                task.cookie_file,
                headless=effective_headless,
                channel=task.browser_channel,
            ) as bm:
                bm.open(task.url)
                record("已打开目标页面")
                if solve_waf_text(bm.page):
                    pass
                else:
                    record("站点 WAF 图文验证未通过，继续后续流程")

                # 登录判定与处理
                login = build_login(bm.page, task.login, cookie_file=task.cookie_file)
                login_failed = False

                if _wait_logged_in(login):
                    record("检测到已登录（cookie 有效），跳过登录流程")
                elif task.login.type == LoginType.NONE:
                    record("未配置登录流程")
                else:
                    record("未检测到有效登录态，执行登录流程")
                    use_login_page = bool(task.login.url) and task.login.type != LoginType.COOKIE
                    ok = False
                    error = ""
                    try:
                        if use_login_page:
                            bm.open(task.login.url)
                            record(f"已打开登录页：{task.login.url}")
                            if not solve_waf_text(bm.page):
                                record("登录页 WAF 图文验证未通过，继续登录流程")
                        ok = login.do_login()
                    except LoginConfigError as exc:
                        error = str(exc)
                        record(f"登录配置错误：{error}")

                    if ok and use_login_page:
                        # 登录成功后回到任务目标页执行签到
                        bm.open(task.url)
                        try:
                            solve_waf_text(bm.page)
                        except Exception:  # noqa: BLE001
                            pass
                        _wait_logged_in(login, timeout_ms=5000)

                    record(f"登录流程完成：{'成功' if ok else '未确认'}")
                    if not ok:
                        login_failed = True
                        screenshot = bm.screenshot(
                            PROJECT_ROOT / "data" / "screenshots" / task.name / "login_failed.png"
                        )
                        result.status = RunStatus.FAILED
                        result.message = f"登录失败：{error}" if error else "登录失败：未完成登录流程"
                        record(result.message)

                if not login_failed:
                    # 保存会话 cookie
                    bm.save_cookies()
                    record("已保存会话 cookie")

                    # 签到（人机验证配置：签到专用 captcha 优先，否则复用 login.captcha）
                    executor = CheckinExecutor(
                        bm.page,
                        task.checkin,
                        task.name,
                        captcha=task.checkin.captcha or task.login.captcha,
                    )
                    status, message = executor.perform()
                    record(message)
                    result.status = _STATUS_MAP.get(status, RunStatus.FAILED)
                    result.message = message

                    # 结果截图
                    screenshot = bm.screenshot(
                        PROJECT_ROOT / "data" / "screenshots" / task.name / "result.png"
                    )

                    if enable_debug_close:
                        timeout_close = int(get_settings().timeouts.get("debug_close_browser", 0) * 1000)
                        if timeout_close > 0:
                            bm.wait_for_close(timeout_close)

        except Exception as exc:  # noqa: BLE001
            log.exception("[%s] 任务执行异常", task.name)
            result.status = RunStatus.FAILED
            result.message = f"执行异常：{exc}"
            steps.append(f"执行异常：{exc}")

        result.steps = steps
        result.screenshot = screenshot
        result.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        result.duration_ms = int((time.time() - t0) * 1000)
        return result
    except BaseException:
        # 超时子进程被强制终止 / 其它中断时仍确保浏览器上下文退出
        raise


def _task_child_entry(
    task_data: dict,
    headless: bool | None,
    internal_base: str,
    send_conn,
) -> None:
    """子进程入口：执行任务并把结果通过 Pipe 发回父进程。"""
    os.environ["AUTOSIGN_TASK_CHILD"] = "1"
    if internal_base:
        # 子进程通过主服务 HTTP 共享内存中转任务，避免在子进程里另建一套内存任务
        os.environ["RELAY_INTERNAL_BASE_URL"] = internal_base
    try:
        task = TaskConfig.model_validate(task_data)
        result = _execute_task(task, headless, enable_debug_close=False)
        send_conn.send(("ok", result.model_dump(mode="json")))
    except BaseException as exc:  # noqa: BLE001
        try:
            send_conn.send(("error", f"{type(exc).__name__}: {exc}"))
        except Exception:  # noqa: BLE001
            pass
    finally:
        try:
            send_conn.close()
        except Exception:  # noqa: BLE001
            pass


def _terminate_process_tree(proc: multiprocessing.Process) -> None:
    """强制终止子进程及其浏览器/驱动子进程。"""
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
                        # comm 字段可能包含空格，从最后一个 ')' 之后解析 state/ppid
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
            # 先杀浏览器/驱动后代，再杀任务子进程，避免孤儿浏览器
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
        proc.join(timeout=3)
    except Exception:  # noqa: BLE001
        pass


def _run_task_with_timeout(task: TaskConfig, headless: bool | None, timeout: int) -> TaskResult:
    """在独立子进程中执行任务，超过 timeout 秒强制终止。"""
    ctx = multiprocessing.get_context("spawn")
    deadline = time.time() + timeout
    recv_conn, send_conn = ctx.Pipe(duplex=False)
    proc = ctx.Process(
        target=_task_child_entry,
        # exclude_defaults：避免把 SuccessCriteria.state 的默认空串重新校验成非法 Literal
        args=(
            task.model_dump(mode="json", exclude_defaults=True),
            headless,
            _internal_api_base(),
            send_conn,
        ),
        name=f"task-{task.name}"[:60],
    )
    try:
        with _SPAWN_ENV_LOCK:
            old_child = os.environ.get("AUTOSIGN_TASK_CHILD")
            os.environ["AUTOSIGN_TASK_CHILD"] = "1"
            try:
                proc.start()
            finally:
                if old_child is None:
                    os.environ.pop("AUTOSIGN_TASK_CHILD", None)
                else:
                    os.environ["AUTOSIGN_TASK_CHILD"] = old_child
        try:
            send_conn.close()
        except Exception:  # noqa: BLE001
            pass

        remaining = max(0.0, deadline - time.time())
        if remaining > 0 and recv_conn.poll(remaining):
            try:
                kind, payload = recv_conn.recv()
            except EOFError:
                kind, payload = "error", "任务子进程未返回结果"
            if kind == "ok":
                result = TaskResult.model_validate(payload)
            else:
                message = f"执行异常：{payload}"
                result = TaskResult(
                    task_name=task.name,
                    status=RunStatus.FAILED,
                    message=message,
                    steps=[message],
                )
        else:
            _terminate_process_tree(proc)
            message = f"任务超时：超过 {timeout} 秒，已中止"
            log.warning("[%s] %s", task.name, message)
            result = TaskResult(
                task_name=task.name,
                status=RunStatus.FAILED,
                message=message,
                steps=[message],
            )

        if proc.is_alive():
            proc.join(timeout=max(0.0, min(5.0, deadline - time.time())))
        if proc.is_alive():
            _terminate_process_tree(proc)
        return result
    finally:
        for conn in (recv_conn, send_conn):
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def run_task(task: TaskConfig, headless: bool | None = None) -> TaskResult:
    """同步执行单个任务；供线程池/定时调度调用。"""
    started = datetime.now()
    t0 = time.time()
    task_started()
    try:
        timeout = _effective_task_timeout(task)
        if timeout > 0:
            try:
                result = _run_task_with_timeout(task, headless, timeout)
            except Exception as exc:  # noqa: BLE001
                log.exception("[%s] 任务子进程启动/执行异常", task.name)
                message = f"执行异常：{exc}"
                result = TaskResult(
                    task_name=task.name,
                    status=RunStatus.FAILED,
                    message=message,
                    steps=[message],
                )
        else:
            result = _execute_task(task, headless, enable_debug_close=True)

        # 以父进程计时为准，包含子进程启动/清理与总等待时间
        result.task_name = task.name
        result.started_at = started.strftime("%Y-%m-%d %H:%M:%S")
        result.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        result.duration_ms = int((time.time() - t0) * 1000)

        get_store().save(result)
        log.info("[%s] 任务结束，状态=%s，耗时=%dms", task.name, result.status.value, result.duration_ms)
        # 任务完成/失败消息通知（通知模块内部兜底异常，不影响任务结果）：
        # 成功任务进入合并缓冲区，失败任务立即单独推送
        try:
            notify_task_result(
                task.name,
                result.status,
                result.message,
                duration_ms=result.duration_ms,
                screenshot=result.screenshot,
                steps=result.steps,
            )
        except Exception as exc:  # noqa: BLE001
            log.error("[%s] 任务结果通知异常：%s", task.name, exc)
        return result
    finally:
        # 必须保证计数递减，否则合并缓冲区永远不会触发推送
        task_finished()
