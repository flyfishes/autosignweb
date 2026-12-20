"""人工中转登录：把验证页推送到公网中转站，人工完成后回传结果/会话。"""
from __future__ import annotations

import json

from playwright.sync_api import Page

from ..core.config import PROJECT_ROOT, get_settings
from ..core.logger import get_logger
from ..core.models import LoginConfig
from ..services.notify import notify_manual_verification
from ..services.relay import get_hub
from .base import BaseLogin

log = get_logger()


class ManualLogin(BaseLogin):
    def do_login(self) -> bool:
        cfg = self.config.manual
        log.info("执行人工中转登录：%s", cfg.title)

        # 先填账号密码并提交，进入验证环节
        self._fill_fields()
        self._submit()
        self._wait_after()

        # 截图验证页
        shot_name = "manual_login.png"
        shot = PROJECT_ROOT / "data" / shot_name
        shot.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.page.screenshot(path=str(shot), full_page=cfg.full_page)
        except Exception as exc:  # noqa: BLE001
            log.error("人工验证页截图失败：%s", exc)

        from ..services.relay import build_relay_link

        hub = get_hub()
        item = hub.create_task(
            title=cfg.title,
            instruction=cfg.instruction,
            image_url=f"/relay/image/{shot_name}",
            page_url=self.page.url,
        )
        link = build_relay_link(item.id)
        log.info("人工中转任务 %s 已创建 | 公网链接：%s", item.id, link)
        notify_manual_verification(
            title=cfg.title,
            instruction=cfg.instruction,
            relay_url=link,
            task_id=item.id,
        )

        timeout = get_settings().timeouts.get("manual_relay", 300)
        answer = hub.wait_for_answer(item.id, timeout)
        if not answer:
            log.warning("人工中转等待超时或未收到反馈")
            return self.is_logged_in()

        self._apply_answer(answer, cfg.result_type, cfg.input_selector, cfg.submit_selector)
        self._wait_after()
        ok = self.is_logged_in()
        log.info("人工中转登录结果：%s", "成功" if ok else "未确认")
        return ok

    def _apply_answer(self, answer: str, result_type: str, input_selector: str, submit_selector: str) -> None:
        if result_type == "text":
            if input_selector:
                try:
                    self._locator(input_selector).first.fill(answer)
                except Exception as exc:  # noqa: BLE001
                    log.error("填入人工结果失败：%s", exc)
            if submit_selector:
                try:
                    self._locator(submit_selector).first.click()
                except Exception as exc:  # noqa: BLE001
                    log.error("提交人工结果失败：%s", exc)
        elif result_type == "cookie":
            self._inject_cookies(answer)
        elif result_type == "confirm":
            log.info("人工确认已完成验证，继续后续流程")

    def _inject_cookies(self, answer: str) -> None:
        """兼容三种人工 cookie 输入：document.cookie 字符串 / storage_state JSON / cookie 数组 JSON。"""
        from urllib.parse import urlparse

        domain = urlparse(self.page.url).hostname or "www.smzdm.com"
        cookies: list[dict] = []
        answer = answer.strip()

        # 情况1：document.cookie 字符串（key=value; key2=value2）
        if not answer.startswith(("[", "{")):
            for pair in answer.split(";"):
                pair = pair.strip()
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    cookies.append(
                        {"name": k.strip(), "value": v.strip(), "domain": domain, "path": "/"}
                    )
            log.info("按 document.cookie 字符串解析出 %d 条 cookie", len(cookies))
        else:
            # 情况2/3：JSON
            try:
                data = json.loads(answer)
                if isinstance(data, dict) and "cookies" in data:
                    cookies = data["cookies"]  # storage_state 格式
                elif isinstance(data, list):
                    cookies = data
                else:
                    log.warning("无法识别的 cookie JSON 结构")
            except json.JSONDecodeError as exc:
                log.error("cookie JSON 解析失败：%s", exc)
                return

        if not cookies:
            log.warning("没有可注入的 cookie")
            return

        # 补全 domain/path，避免人工提供的 cookie 缺字段导致注入失败
        normalized = []
        for c in cookies:
            item = dict(c)
            if not item.get("domain"):
                item["domain"] = domain
            if not item.get("path"):
                item["path"] = "/"
            normalized.append(item)

        try:
            self.page.context.add_cookies(normalized)
            self.page.reload(wait_until="domcontentloaded", timeout=30000)
            self.page.wait_for_timeout(1500)
            log.info("已注入 %d 条人工 cookie 并刷新页面", len(normalized))
        except Exception as exc:  # noqa: BLE001
            log.error("注入人工 cookie 失败：%s", exc)
