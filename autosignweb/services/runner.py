"""任务编排器：串联 cookie加载 -> 登录判定 -> 签到 -> 结果判定 -> 日志存储。"""
from __future__ import annotations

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


def run_task(task: TaskConfig, headless: bool | None = None) -> TaskResult:
    """同步执行单个任务；供线程池调用。"""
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

    task_started()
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

                    timeout_close = int(get_settings().timeouts.get("debug_close_browser", 0) * 1000)
                    if timeout_close>0: bm.wait_for_close(timeout_close)

        except Exception as exc:  # noqa: BLE001
            log.exception("[%s] 任务执行异常", task.name)
            result.status = RunStatus.FAILED
            result.message = f"执行异常：{exc}"
            steps.append(f"执行异常：{exc}")

        result.steps = steps
        result.screenshot = screenshot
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
