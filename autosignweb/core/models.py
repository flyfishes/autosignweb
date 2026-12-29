"""全局数据模型：配置、任务、执行结果。"""
from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


class LoginType(str, Enum):
    NONE = "none"
    SIMPLE = "simple"
    CAPTCHA = "captcha"
    MANUAL = "manual"
    SMS = "sms"          # 短信验证码登录：验证码经公网中转站人工回填
    COOKIE = "cookie"    # 仅使用已保存 cookie 登录（失效即失败）
    PASSWORD = "password"  # 账号 + 密码登录（可结合 captcha 配置处理验证码）
    AUTO = "auto"        # 自动依次判断：cookie → 账号密码 → 手机号短信；都不符合直接报错


class LocatorStrategy(str, Enum):
    SELECTOR = "selector"
    AI = "ai"


class SelectorType(str, Enum):
    CSS = "css"
    XPATH = "xpath"
    TEXT = "text"
    ROLE = "role"


class RunStatus(str, Enum):
    SUCCESS = "success"
    ALREADY_SIGNED = "already_signed"
    FAILED = "failed"
    SKIPPED = "skipped"


# ---------- 登录 ----------
class LoginField(BaseModel):
    selector: str
    value: str = ""
    value_env: str = ""          # 从环境变量读取变量名，优先级高于 value


class LoginSubmit(BaseModel):
    selector: str
    action: Literal["click", "press_enter"] = "click"


class LoginAction(BaseModel):
    """登录前置动作：填账密前执行，如切换登录 tab、勾选协议。"""

    selector: str
    action: Literal["click", "check"] = "click"  # check=确保复选框被勾选
    optional: bool = False                       # 失败是否可忽略


class CloudflareClickConfig(BaseModel):
    """Cloudflare Turnstile 点击验证（通用组件 + 吾爱破解定制组件）。

    默认按通用 Turnstile 处理：检测 `.cf-turnstile` / challenges.cloudflare.com iframe
    或整页挑战，点击 iframe 内 checkbox；未配置站点成功标志时以隐藏 token 写入或
    挑战组件消失作为通过条件。
    吾爱破解等定制组件需在任务配置中显式指定 `.recaptcha-container` / `button.gkdbtn`
    以及 `check_right.gif` 成功标志（见 config/tasks/52pojie.yaml）。
    """

    # 组件容器（检测用；默认匹配通用 Turnstile 与 52pojie 定制容器）
    container_selector: str = (
        '.recaptcha-container, .cf-turnstile, #cf-turnstile, '
        'iframe[src*="challenges.cloudflare.com"]'
    )
    # 首次点击的按钮（定制站点用，如 52pojie 的 .gkdbtn）；空=直接点 Turnstile 复选框
    click_selector: str = ""
    # 站点专属成功标志；空=以 token 或挑战消失判定通过
    success_selector: str = ""
    max_attempts: int = 3          # 点击重试次数
    timeout: int = 20              # 每次点击后等待成功的秒数


class HCaptchaConfig(BaseModel):
    """hCaptcha 验证（52pojie 登录页动态验证组件之一）。

    实测 2026-12-20：站点按后端返回在 reCAPTCHA / hCaptcha / Turnstile 间轮换；
    本环境 Turnstile 报 600010 后 error-callback 上报，后端改发 hCaptcha：
      .h-captcha → iframe hcaptcha.html#frame=checkbox（I am human）→ 点击 #checkbox
      → iframe hcaptcha.html#frame=challenge（如 Click the FOUR matching shapes / Drag the letter…）
      → 通过后写入 textarea[name^=h-captcha-response] → 站点校验后显示 check_right.gif
    """

    container_selector: str = ".recaptcha-container"
    checkbox_selector: str = "#checkbox"
    max_attempts: int = 2          # 整个 hCaptcha 流程重试次数
    timeout: int = 20              # 进入挑战/等待通过的秒数
    title: str = "hCaptcha 人机验证（人工坐标）"
    instruction: str = ""          # 人工坐标说明；空=按题目自动生成


class GridRelayConfig(BaseModel):
    """人工坐标图片验证码中转：截图叠加棋盘格栅线 → 人工读坐标 → 程序点击/拖动。

    坐标体系：以验证码截图区域左上角为原点 (0,0)，单位=页面 CSS 像素，
    与鼠标坐标 1:1（栅格间距 grid_step 像素 = 页面同样像素数）。
    """

    action: Literal["click", "drag"] = "click"   # click=按坐标点选（可多目标）；drag=从起点拖到终点
    image_selector: str = ""       # 人工网格专用截图元素；空=复用 captcha.image_selector
    grid_step: int = 50            # 棋盘格/栅线间距（px，与页面坐标 1:1）
    major_every: int = 5           # 每 N 格画加粗主栅线并标注坐标刻度
    max_attempts: int = 3          # 人工验证最多尝试次数（超时/坐标错误都算一次），超过判定任务失败
    timeout: int = 900             # 每次等待人工回填坐标的超时（秒），默认 15 分钟
    title: str = "图片验证码（人工坐标）"
    instruction: str = ""          # 中转页说明文字；空=按 action 自动生成
    click_confirm_selector: str = ""  # 点选后需点击的确认按钮（可选）
    refresh_selector: str = ""     # 未通过/超时后换一张按钮（可选；页面自动换图可不填）
    success_selector: str = ""     # 通过后可见的标志元素；空=以验证码元素消失/登录态判定


class CaptchaConfig(BaseModel):
    """动态验证码 / 人机验证处理。

    strategy（验证方式，yaml 配置项）：
      - ai       仅 AI 识别：截图 → AI 识别坐标/字符 → 拟人点击/填入（需 AI_API_KEY）
      - manual   仅人工中转：截图叠加棋盘格 → 人工回填坐标 → 程序点击/拖动
      - auto     自动：检测 AI_API_KEY，有则先走 AI（最多 ai_max_attempts 次）；
                 无 AI_API_KEY 或 AI 连续失败耗尽 → 自动转人工（manual）
    兼容旧值：
      - ai_click 旧版点选验证码 AI 流程（失败按 ai_click_fallback 兜底）
      - manual_grid 旧版人工坐标验证（等价 manual）
      - relay / wait 旧版文本验证码策略（转人工 / 固定等待）
    """

    enabled: bool = False          # 显式启用验证码处理（type=password/auto 时生效）
    strategy: Literal[
        "ai", "manual", "auto", "manual_grid", "ai_click", "relay", "wait"
    ] = "relay"
    ai_max_attempts: int = 3       # ai/auto 模式：AI 验证最大尝试次数（auto 失败耗尽后自动转人工）
    # 提交登录表单前先处理验证码（如 52pojie 的 Cloudflare 点击验证在登录页上）；
    # 默认 False=验证码在提交后才弹出（如 smzdm 极验点选）
    before_submit: bool = False
    # ---------- 多类型验证（strategy=ai/manual/auto/ai_click 时启用）----------
    # 启用的验证处理器名称（按顺序探测）；空=对应模式下全部处理器
    # 已注册：cloudflare_click(CF点击) / geetest_click(极验点选) / tc_slider(滑块) / manual_grid(人工坐标)
    challenge_types: list[str] = Field(default_factory=list)
    challenge_max_steps: int = 5     # 单次流程最多串联处理的验证个数（极验→滑块→…）
    slider_prompt: str = ""          # 滑块拼图"缺口"识别提示词（空=内置默认）
    # 滑块验证返回“操作频繁”类限流提示时：等待后再重试，连续出现则递增等待
    slider_rate_limit_wait_seconds: int = 180       # 首次等待 3 分钟
    slider_rate_limit_wait_multiplier: float = 2.0  # 再次提示相同结果时的等待倍率
    image_selector: str = ""      # 验证码图片元素
    input_selector: str = ""      # 验证码输入框（文本验证码用）
    submit_selector: str = ""     # 提交按钮
    prompt: str = "请识别图片中的验证码，只输出验证码文本"  # AI 提示词（文本验证码用）
    refresh_selector: str = ""    # 换一张按钮
    wait_seconds: int = 0         # strategy=wait 时固定等待秒数

    # ---------- ai_click 点选验证码专用 ----------
    click_prompt: str = "请依次点击图中符合描述的目标，返回每个目标的坐标"  # 点选任务提示词
    click_count: int = 0          # 需要点击的目标数量；0=由 AI 自行判断
    click_confirm_selector: str = ""  # 点选完成后的确认按钮（如极验"确认"）
    ai_click_max_retries: int = 2     # 识别失败/点击后未通过的重试次数
    ai_click_fallback: Literal["relay", "none"] = "relay"  # 重试耗尽后的兜底：转人工 / 不处理
    click_humanize: bool = True       # 是否启用拟人鼠标轨迹

    # ---------- 人工坐标图片验证（strategy=manual / auto 兜底）----------
    grid: GridRelayConfig = Field(default_factory=GridRelayConfig)
    # ---------- Cloudflare Turnstile 点击验证 ----------
    cloudflare: CloudflareClickConfig = Field(default_factory=CloudflareClickConfig)
    # ---------- hCaptcha 验证（复选框 + 点击/拖动挑战） ----------
    hcaptcha: HCaptchaConfig = Field(default_factory=HCaptchaConfig)


class ManualConfig(BaseModel):
    """人工中转：把验证页截图推送到中转站，等待人工回传结果。"""

    title: str = "需要人工登录验证"
    instruction: str = "请在页面中完成验证，并将结果提交到中转站"
    full_page: bool = True
    result_type: Literal["text", "cookie", "confirm"] = "text"
    input_selector: str = ""      # result_type=text 时，回传文本填入该输入框
    submit_selector: str = ""     # 填入后点击该按钮


class SmsConfig(BaseModel):
    """短信验证码登录：填手机号 → 点获取验证码 → 验证码经公网中转站人工回填 → 填码提交。"""

    title: str = "短信验证码登录"
    instruction: str = "请查看手机收到的短信验证码，填入下方并提交"
    # 短信登录专用前置动作（在公共 pre_actions 之前执行，如切换到"验证码登录"tab）
    pre_actions: list[LoginAction] = Field(default_factory=list)
    phone_selector: str = ""          # 手机号输入框
    phone_env: str = ""               # 手机号环境变量名（优先）
    phone_value: str = ""             # 或直接写手机号
    send_code_selector: str = ""      # "获取验证码"按钮
    code_selector: str = ""           # 短信验证码输入框
    resend_wait_ms: int = 2500        # 点击获取验证码后的等待(ms)
    relay_timeout: int = 300          # 等待人工回填验证码超时(秒)
    code_pattern: str = ""            # 可选：回填内容校验正则，如 "^\\d{4,8}$"
    max_send_attempts: int = 3        # 获取验证码最多点击/重试次数
    # 站点返回“短信获取间隔时间太短/操作频繁”等限流提示时：等待后再试，连续出现则递增
    rate_limit_wait_seconds: int = 60          # 首次等待 60 秒
    rate_limit_wait_multiplier: float = 2.0    # 再次出现相同结果时的等待倍率


class AutoLoginConfig(BaseModel):
    """auto 登录判定：从 login.fields 读取账号/密码，按规则选择登录方式。"""

    account_field: int = 0   # 账号所在 fields 索引
    password_field: int = 1  # 密码所在 fields 索引
    phone_pattern: str = r"^1[3-9]\d{9}$"  # 手机号判定正则（空密码时用于走短信登录）


class LoginConfig(BaseModel):
    type: LoginType = LoginType.NONE
    # 未登录时跳转的登录页地址（cookie/none 不使用；空=留在任务 url）
    url: str = ""
    # 登录表单所在 iframe；空=主 frame。多层用 ">>" 分隔，如 "iframe#outer >> iframe#inner"
    frame_selector: str = ""
    check_in_frame: bool = False      # 登录判定是否也在 frame 内（默认主 frame）
    check_selector: str = ""          # 元素存在即视为已登录
    check_url_contains: str = ""
    check_text_contains: str = ""
    fields: list[LoginField] = Field(default_factory=list)
    pre_actions: list[LoginAction] = Field(default_factory=list)  # 公共前置动作（所有登录方式）
    # 账号密码登录专用前置动作（在公共 pre_actions 之前执行，如切换到"密码登录"tab）
    password_pre_actions: list[LoginAction] = Field(default_factory=list)
    submit: LoginSubmit | None = None
    wait_after_ms: int = 1500
    captcha: CaptchaConfig = Field(default_factory=CaptchaConfig)
    manual: ManualConfig = Field(default_factory=ManualConfig)
    sms: SmsConfig = Field(default_factory=SmsConfig)
    auto: AutoLoginConfig = Field(default_factory=AutoLoginConfig)


# ---------- 签到 ----------
class LocatorConfig(BaseModel):
    strategy: LocatorStrategy = LocatorStrategy.SELECTOR
    type: SelectorType = SelectorType.CSS
    value: str = ""
    index: int = 0                # 多元素时取第几个
    ai_prompt: str = ""           # strategy=ai 时描述目标元素


class SuccessCriteria(BaseModel):
    """成功/已签到判定：任一配置命中即成立，全部为空则视为点击成功。"""

    selector: str = ""
    text_contains: str = ""
    url_contains: str = ""
    state: Literal["visible", "attached", "hidden", "detached"] = ""


class CheckinConfig(BaseModel):
    locator: LocatorConfig
    action: Literal["click", "fill", "hover"] = "click"
    fill_value: str = ""
    success: SuccessCriteria = Field(default_factory=SuccessCriteria)
    already_signed: SuccessCriteria = Field(default_factory=SuccessCriteria)
    # 签到动作触发的人机验证（如点"签到领奖"后弹极验点选）；空=复用 login.captcha
    captcha: CaptchaConfig | None = None


# ---------- 任务 ----------
class ScheduleConfig(BaseModel):
    enabled: bool = False
    cron: str = "0 8 * * *"       # 分 时 日 月 周


class TaskConfig(BaseModel):
    name: str
    enabled: bool = True
    url: str
    cookie_file: str = ""
    # 浏览器运行参数（不填则沿用全局 settings / API 参数）
    # 部分站点（如 PTHOME）必须用系统 Chrome + 有头模式才能过 Cloudflare 挑战
    browser_channel: str = ""             # 如 chrome / msedge
    browser_headless: bool | None = None  # 显式指定时优先于 API 参数与 settings
    login: LoginConfig = Field(default_factory=LoginConfig)
    checkin: CheckinConfig
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)


# ---------- 执行结果 ----------
class TaskResult(BaseModel):
    task_name: str
    status: RunStatus
    message: str = ""
    steps: list[str] = Field(default_factory=list)
    screenshot: str = ""
    started_at: str = ""
    finished_at: str = ""
    duration_ms: int = 0


# ---------- AI ----------
class AILocatorResult(BaseModel):
    found: bool = False
    selector: str = ""
    selector_type: SelectorType = SelectorType.CSS
    x: int = -1
    y: int = -1
    reason: str = ""


class AICaptchaResult(BaseModel):
    text: str = ""
    click_x: int = -1
    click_y: int = -1
    # 点选验证码：多个目标，坐标为图片内归一化 0-1000
    clicks: list[dict] = Field(default_factory=list)  # [{"x": 0-1000, "y": 0-1000, "label": "..."}]
    reason: str = ""


# ---------- 中转站 ----------
class RelayTaskStatus(str, Enum):
    PENDING = "pending"
    ANSWERED = "answered"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class RelayTask(BaseModel):
    id: str
    title: str
    instruction: str
    image_url: str = ""
    page_url: str = ""
    status: RelayTaskStatus = RelayTaskStatus.PENDING
    answer: str = ""
    created_at: float = 0
    answered_at: float = 0
