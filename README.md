# 自动签到系统（autosignweb）

基于 **Playwright + FastAPI** 的通用网页自动签到系统。任务通过 YAML 配置驱动，支持三种登录处理方式与两种元素定位方式，并提供公网中转站处理人工验证码。

## 功能特性

| 能力 | 说明 |
|------|------|
| Cookie 复用 | 首次登录后保存 `storage_state`，后续自动加载，免重复登录 |
| 登录状态判定 | 元素存在 / URL 包含 / 文本包含，命中任一即视为已登录 |
| 三级登录策略 | `simple` 账密直登 · `captcha` 动态验证码(文本AI/点选AI/中转/等待) · `manual` 人工中转 |
| AI 点选验证码 | `strategy: ai_click` — 视觉模型识别目标坐标 + 拟人贝塞尔轨迹点击，失败自动转人工兜底 |
| 东方财富滑块 | `em_slider` 处理器：渲染图差分 + 同高度过滤定位缺口，拟人拖动；支持人工中转标注图与失败重推 |
| 多验证码编排 | 自动检测页面当前验证类型并串联处理（如极验点选通过后接着弹滑块） |
| 两种元素定位 | `selector` CSS/XPath/文本/角色 · `ai` 大模型语义判断目标元素 |
| 公网中转站 | 验证页截图推送到公网页面，人工答题后回传，驱动登录继续 |
| 结果反馈 | 执行日志落 SQLite + 文件，Web 界面查看 |
| 消息通知 | 任务完成/失败/人工验证事件推送；内置自定义 Webhook（Bearer 鉴权 + 自定义消息体），Provider 可扩展 |
| 多任务 | `config/tasks/` 下多个 YAML 独立配置、独立执行 |
| 定时调度 | `schedule.enabled=true` 的任务按 cron 自动执行（Asia/Shanghai） |

## 目录结构

```
autosignweb/
├── config/
│   ├── settings.yaml          # 全局配置（浏览器、路径、超时、端口、通知）
│   └── tasks/*.yaml           # 任务配置
├── autosignweb/
│   ├── core/                  # 配置/模型/日志/存储
│   ├── browser/manager.py     # 浏览器与 cookie 管理
│   ├── auth/                  # 三级登录策略
│   ├── locator/               # CSS/XPath + AI 定位
│   ├── services/
│   │   ├── verification/      # 验证码处理器（em_slider / tc_slider / geetest_click / hcaptcha / ...）
│   │   ├── manual_grid.py     # 坐标网格标注图绘制
│   │   ├── relay.py           # 中转任务核心（纯内存任务/seed + 多候选测速）
│   │   └── notify.py          # 消息通知
│   ├── api/                   # 主 API + 中转站路由
│   └── static/                # 管理页 + 中转页
├── tools/                     # 调试/验证脚本（东方财富滑块）
├── data/                      # 运行时：results.db / 截图 / 中转标注图
├── cookies/                   # cookie 存储
├── logs/                      # 执行日志
└── output/                    # 生成的文档（构建中间产物 + docx）
```

## 快速开始

### 1. 安装依赖

```bash
set PYTHONUTF8=1
pip install -r requirements.txt
python -m playwright install chromium
or
set PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright
playwright install chromium
```

### 2. 配置环境变量

```bash
cp .env.example .env
# 编辑 .env：填写 AI_API_KEY / AI_BASE_URL / AI_MODEL、RELAY_TOKEN、账号密码等
```

### 3. 编写任务配置

复制 `config/tasks/01_simple.yaml` 并修改 `url`、登录字段选择器、签到按钮选择器与成功判定条件。三种模板见 `config/tasks/`。

### 4. 启动服务

```bash
python -m autosignweb.main
```

访问 `http://127.0.0.1:8000` 打开管理界面，点击「立即执行」。

管理界面顶部提供「配置管理」：
- **全局设置**：在线编辑 `config/settings.yaml`，保存时校验 YAML 并热加载；
- **自动计划任务**：修改任务的计划启用状态与 cron（5 段：分 时 日 月 周），保存后立即重建定时调度；
- **任务 / 站点配置**：新建、编辑、删除 `config/tasks/*.yaml`，保存时用 `TaskConfig` 校验并检查任务名唯一。
- **Cookie 管理**：查看各站点当前 Cookie（按任务 `cookie_file` 关联），或粘贴 JSON / curl 命令设置 Cookie；
  Cookie 文件不存在时会自动创建，支持 Playwright `storage_state` JSON、Cookie 数组 JSON、curl `-H 'Cookie: ...'` / `-b` 格式。

### 单个任务总执行时间限制

- 全局配置 `config/settings.yaml` 的 `timeouts.task_timeout`（秒，默认 `0` 不限制）；
- 单个任务可在任务 YAML 中写 `task_timeout` 覆盖全局值（`0` 仍表示该任务不限制，`null`/省略沿用全局）；
- 设置大于 0 后，任务在独立子进程中执行；超过该秒数父进程会强制终止子进程及其浏览器/驱动进程，
  任务结果标记为失败并记录「任务超时：超过 N 秒，已中止」；
- 子进程通过本机主服务 HTTP 共享内存中转任务，人工验证仍可正常工作；
- 启用超时限制时不再执行 `debug_close_browser` 的调试等待。

API：
- `GET /api/tasks` 任务列表
- `POST /api/tasks/{name}/run` 执行任务
- `GET /api/logs` 执行日志
- `POST /api/tasks/reload` 热重载配置
- `GET/PUT /api/config/settings` 读取/保存全局设置
- `GET /api/config/tasks` 任务配置文件列表
- `GET/PUT/DELETE /api/config/tasks/{filename}` 读取/保存/删除任务 YAML
- `PUT /api/config/tasks/{filename}/schedule` 更新任务计划启用状态与 cron
- `GET /api/config/cookies` Cookie 文件列表及状态
- `GET /api/config/cookies/{filename}` 查看指定 Cookie 文件内容
- `PUT /api/config/cookies/{filename}` 设置 Cookie（`input` 支持 JSON 或 curl 命令，`site_url` 用于推断缺失域名；文件不存在时自动创建）

## 公网中转站（人工验证码）

需要公网可达才能让人在外部访问验证页面。提供三种隧道方案：

### 自动选择与降级（fixed → temp → local）

`.env` 中可配置中转地址优先级（从高到低）：

```bash
RELAY_TUNNEL_PRIORITY=fixed,temp,local
RELAY_FIXED_PUBLIC_URLS=https://relay.example.com
RELAY_TEMP_PUBLIC_URLS=
RELAY_TEMP_TUNNEL_PROVIDERS=localhost.run,pinggy
RELAY_TEMP_TUNNEL_COMMAND=
RELAY_TEMP_AUTOSTART=true
RELAY_TUNNEL_START_TIMEOUT=30
RELAY_LOCAL_BASE_URL=http://127.0.0.1:8000
RELAY_LOCAL_AUTOSTART=true
RELAY_LOCAL_START_COMMAND=
```

程序启动及生成人工验证链接前会按 `RELAY_TUNNEL_PRIORITY` 逐级检查 `/api/health`：

- **fixed（固定公网）**：检查 `RELAY_FIXED_PUBLIC_URLS`（以及旧配置中非临时域名的候选地址），不可达则降级；
- **temp（临时公网）**：先检查 `RELAY_TEMP_PUBLIC_URLS`；全部不可达时按 `RELAY_TEMP_TUNNEL_PROVIDERS`
  （默认 `localhost.run,pinggy`）依次自动启动临时隧道，前一个提供方失败/超时则清理并尝试下一个；
  也可在列表中配置 `custom` 或只设 `RELAY_TEMP_TUNNEL_COMMAND` 使用自定义命令（如 `bash start_tunnel_lhr.sh`），
  启动后自动解析公网地址并探测 `/api/health`；
- **local（本机自带）**：检查 `RELAY_LOCAL_BASE_URL`；若主服务未启动，独立进程会自动执行
  `RELAY_LOCAL_START_COMMAND`（默认使用当前 Python 执行 `python -m autosignweb.main`）并等待健康检查；
- 成功选定后通过通知模块推送 `relay.ready` 事件（**webhook 地址推送**），同一地址每次进程只推送一次；
- 主服务退出或独立进程退出时自动清理由其启动的临时隧道/本机主服务子进程（外部手工启动的隧道不会被误杀）。


### 方案 A：cloudflared（首选，但数据中心 IP 可能被 429 限流）

```bash
tools\cloudflared.exe tunnel --no-autoupdate --url http://127.0.0.1:8000
```
得到 `https://xxx.trycloudflare.com`。若报 `provisioning failed with status 429`，说明当前出口 IP
被 Cloudflare 限流（数据中心 IP 常见），改用方案 B / C。

### 方案 B：localhost.run 自动重连隧道（无需账号/密钥）

```bash
bash start_tunnel_lhr.sh
```
脚本会自动重连，公网地址写入 `logs/localhost_run_full.log`（用 `grep https:// ... | tail -1` 查看），
并自动把新地址写入 `.env` 的 `RELAY_TEMP_PUBLIC_URLS`；主服务会动态读取最新 `.env`，候选地址变化时自动重新测速。
免费层有带宽限速，频繁访问会临时断连，脚本会自动恢复。**适合低频人工验证场景**。

`start_tunnel_lhr.sh`、`start_tunnel_auto.sh`、`start_tunnel.bat` 都会自动探测 Python 环境，
优先级为：项目 `.venv` → `uv run python`（检测到 `uv` 命令时）→ `python`/`python3`。

> 公网链接返回 **502** 通常不是中转接口错误，而是 localhost.run 隧道未连上本地 `127.0.0.1:8000`：
> 1) 确认主服务已启动且 `http://127.0.0.1:8000/api/health` 返回 200；
> 2) 确认隧道脚本仍在运行、隧道地址与 `.env` 中的 `RELAY_TEMP_PUBLIC_URLS` 一致；
> 3) localhost.run 重连后会更换公网域名，旧链接会失效，应使用最新通知中的链接。
>
> 如检测到临时隧道/公网中转地址不可达，生成人工验证链接时会在日志中给出警告，
> 人工验证通知的 `content` / `message` 顶部也会附带「⚠️ 公网临时隧道未准备好」提醒，
> 并额外提供 `tunnel_warning` 字段，便于外部人员或推送通道识别。

### 方案 C：pinggy 自动重连 + 自动同步 .env（解决免费隧道 60 分钟过期）

```bash
bash start_tunnel_auto.sh
```
脚本保持常驻：pinggy 免费隧道每 60 分钟断开时自动重连，解析新地址并写回 `.env` 的
`RELAY_TEMP_PUBLIC_URLS`（逗号分隔的候选列表）。中转管理器会按优先级检查
`GET /api/health`（探测请求带 `X-Pinggy-No-Screen: 1` 及 ngrok/Serveo 警示页跳过头），
并自动识别新地址、降级或启动隧道。

### 稳定方案（生产推荐）

- Cloudflare **named tunnel**（需 Cloudflare 账号，免费，域名固定）
- **ngrok**（需 authtoken，付费更稳定）
- 自有公网服务器 + frp / Nginx 反代

### 使用方式

把固定公网或已知临时隧道地址填入 `.env` 的 `RELAY_FIXED_PUBLIC_URLS` / `RELAY_TEMP_PUBLIC_URLS`
（支持逗号/空格分隔多个候选），或让程序按优先级自动启动临时隧道。任务需要人工验证时，系统会通过 webhook 推送固定中转地址
`https://<公网地址>/relay/<token>`（URL 中不再包含 task_id/seed），
人工打开链接、查看截图、提交结果即可；失败重试时无需更换 URL，刷新页面即可获取最新任务和新 seed。

> 安全提示：务必把 `RELAY_TOKEN` 改为随机串；中转页面与接口均校验该 token。
> 若人工就在本机，直接用 `http://127.0.0.1:8000/relay/<token>` 最稳定，无需公网隧道。

### 中转页行为

- 页面只展示本次验证的说明、截图和输入框，不轮询状态、不自动跳转
- 固定地址 `/relay/<token>` 始终展示**最近创建的任务**；失败重试新建任务后无需更换 URL，刷新页面即可
- **每次打开/刷新中转页**时后端为当前任务生成一个新的唯一 `seed` 并渲染进页面，旧 seed 立即失效
- 输入结果并提交时携带 `seed + answer`；后端校验 seed 是否为当前任务当前 seed
- 提交成功后写入答案并唤醒等待方，**seed 不会因提交自动变化**；同一页面不刷新再次提交会返回重复提交错误
- 刷新页面会生成新 seed，此时可再次提交；页面不限制输入，输入框和按钮始终可用
- 中转页与图片响应带 `Cache-Control: no-store`，避免浏览器缓存旧内容

### 中转站接口（均需 `token` 鉴权）

| 接口 | 说明 |
| --- | --- |
| `GET /relay/{token}` | 固定人工验证中转页（通知里推送的地址），每次访问生成当前任务的新 seed |
| `GET /relay?token=` | `RELAY_TOKEN` 为空时使用的固定中转页 |
| `GET /relay/image/{name}?token=` | 验证截图 / 标注图（仅 `data/` 下文件） |
| `POST /relay/api/submit?token=` | 提交 `{seed, answer}`；校验当前任务当前 seed；同页重复提交或旧 seed 返回 409 |
| `GET /relay/r/{task_id}/{token}` | 兼容旧短链接（新通知不再使用） |
| `GET /relay/task/{task_id}?token=` | 兼容旧长链接（新通知不再使用） |
| `POST /relay/api/create?token=` | 创建中转任务（`notify=false` 可关闭自动通知），返回 `task_id` 与页面路径 |
| `GET /relay/api/answer/{task_id}?token=` | 供独立进程脚本轮询人工提交的答案 |

### 运维注意

- **中转状态只在内存中**：任务、seed、答案与等待事件都保存在 Web 服务进程内，不写数据库
- **独立进程自动走 HTTP**：主服务内的任务（API/定时）直接使用本地内存任务；`tools/` 等独立 Python 进程会自动通过主服务的 `/relay/api/create` + `/relay/api/answer/{task_id}` 协作，因此主服务需保持运行，且脚本与主服务需使用同一 `.env`（相同 `RELAY_TOKEN`/中转地址）
- **等待人工回填期间不要重启服务**：重启会丢失全部内存中转任务与 seed，等待流程也会中断
- **不要删除仍有待处理任务的标注图**：清理 `data/em_manual_grid_*.png` 前确认对应人工验证流程已结束
- 失败重推时每一轮都会新建任务；通知中的固定 URL 不变，人工刷新页面后会展示最新任务并获取新 seed

## 消息通知（任务完成 / 失败 / 触发人工验证）

实现位于 `autosignweb/services/notify.py`，配置在 `config/settings.yaml` 的 `notifications` 节点。

- **事件类型**：`task.success`（任务完成，含 `already_signed`）、`task.failed`（任务失败）、`manual_verification.required`（触发人工验证）、`relay.ready`（人工验证中转站就绪，推送中转地址）
- **合并推送**：同一批（并发或连续）执行的成功任务，会在最后一个任务结束后等待 `merge_window_seconds`（默认 5 秒，期间有新任务启动则继续等待）合并成一条 `task.success` 通知，只推送一次 Webhook；失败任务不参与合并，逐条立即推送 `task.failed`。合并消息的 `title` 为 `任务完成（N 个任务）`，`content` 按行列出每个任务的名称、状态、说明与耗时，另提供 `task_count`、`tasks` 字段（各任务明细）。`merge_success: false` 可关闭合并、恢复逐条推送；服务关闭时会把缓冲区中的成功通知立即推送。
- **人工验证通知**：消息体中固定包含 `relay_url` 字段（中转站短链接），同时带 `task_id`、`title`、`instruction` 等；失败重推时每轮推送新的任务链接，各轮互不影响
- **默认通道**：自定义 Webhook，`POST` JSON，默认 `Authorization: Bearer <NOTIFY_WEBHOOK_TOKEN>` 鉴权
- **消息体自定义**：`body_template` 支持三种写法（自动识别）：① YAML 字典/列表（转 JSON 发送）；② JSON 字符串（单行或 `|` 多行块）；③ 纯文本模板。占位符统一为 `{{字段}}`
- **环境变量兜底**：未配置 `notifications` 时自动读取 `NOTIFY_WEBHOOK_URL` 与 `NOTIFY_WEBHOOK_TOKEN`
- **可扩展**：新增通道只需继承 `BaseNotifier` 并 `register_notifier("type", Cls)`，配置里写 `type` 即可（便于后续接企业微信/钉钉/飞书/邮件等）

```yaml
# config/settings.yaml
notifications:
  enabled: true
  events: ["task.success", "task.failed", "manual_verification.required", "relay.ready"]
  merge_success: true            # 成功任务合并推送（失败任务逐条立即推送）
  merge_window_seconds: 5        # 最后任务结束后等待无新任务的宽限期（秒）
  providers:
    - type: "webhook"
      name: "custom_webhook"
      enabled: true
      url: ""                       # 或直接填 URL；留空读取 url_env
      url_env: "NOTIFY_WEBHOOK_URL"
      method: "POST"
      auth:
        type: "bearer"              # bearer / none
        token: ""                   # 建议用 token_env 从 .env 读取
        token_env: "NOTIFY_WEBHOOK_TOKEN"
        header_name: "Authorization"
        prefix: "Bearer"
      timeout: 10
      # 可用字段：event event_label title content message task_name status
      #          relay_url task_id instruction timestamp duration_ms screenshot steps
      body_template:
        event: "{{event}}"
        title: "{{title}}"
        content: "{{content}}"
        relay_url: "{{relay_url}}"
        timestamp: "{{timestamp}}"
```

- 不同通道可用 `events: [...]` 单独订阅事件；`enabled: false` 可关闭单个通道或整个模块
- 发送失败只记录日志（含 HTTP 状态/异常），不会影响登录、签到与任务结果
- **JSON 消息体模板**：`body_template` 也可以直接写一段 JSON 字符串（最常见于对接已有 Webhook 接口）。引号内的 `"{{字段}}"` 按字符串插入并自动转义引号/换行；引号外的裸 `{{字段}}` 保留原生类型（数字、布尔、数组、对象），适合 `duration_ms`、`steps` 这类字段：

```yaml
# config/settings.yaml -> notifications.providers[0]
body_template: |
  {
    "msgtype": "markdown",
    "markdown": {
      "content": "**{{title}}**\n{{content}}\n[打开中转页]({{relay_url}})"
    },
    "meta": {
      "event": "{{event}}",
      "task_id": "{{task_id}}",
      "duration_ms": {{duration_ms}},
      "steps": {{steps}},
      "timestamp": "{{timestamp}}"
    }
  }
```

- 模板写成合法 JSON（`{...}` 或 `[...]`）时按 `Content-Type: application/json` 发送；模板不是 JSON 则按纯文本 `text/plain` 发送；JSON 字符串模板格式有误时启动/发送日志会有 WARNING 提示并降级为纯文本处理
- 扩展示例（未来兼容其他推送方式）：

```python
from autosignweb.services.notify import BaseNotifier, NotifyResult, register_notifier

class WeComNotifier(BaseNotifier):
    type = "wecom"
    def send(self, context):
        # 自行读取 self.spec 配置并推送 context；成功返回 NotifyResult(..., ok=True)
        ...

register_notifier("wecom", WeComNotifier)
```

## AI 元素定位 / 验证码识别

兼容任意 OpenAI 兼容接口，在 `.env` 配置：

```bash
AI_BASE_URL=https://api.openai.com/v1   # 或 DeepSeek/通义/Ollama 的兼容地址
AI_API_KEY=sk-xxx
AI_MODEL=gpt-4o-mini                     # 需支持视觉输入的模型
```

AI 定位原理：给页面可交互元素注入 `data-ai-id` 标记并截图，把元素清单 + 截图交给模型，选出目标元素。

### AI 点选验证码（点哪几个图标）

适合极验这类"请在下图依次点击"的点选验证码，配置 `strategy: ai_click`：

```yaml
login:
  type: "captcha"
  captcha:
    strategy: "ai_click"
    image_selector: "[class*=geetest] canvas"   # 验证码图片元素
    click_prompt: "点击图中所有的飞机图标"
    click_count: 2                  # 0=由 AI 自行判断数量
    click_confirm_selector: ""      # 点选完成后的确认按钮（如有）
    ai_click_max_retries: 2         # 失败重试次数
    ai_click_fallback: "relay"      # 重试耗尽 → 转人工中转（none=不兜底）
    click_humanize: true            # 拟人贝塞尔鼠标轨迹（对抗行为检测）
```

**工作原理**：截图验证码 → 视觉模型输出目标图标的归一化坐标（0-1000）→ 换算到屏幕坐标 → 拟人鼠标沿贝塞尔曲线点击（带抖动/速度变化）→ 判定是否通过。未通过则自动重试，重试耗尽后按 `ai_click_fallback` 转人工。

**关于通过率**：AI 识别图标坐标没问题，但极验等行为检测还会分析鼠标轨迹、点击时序、浏览器指纹，即使坐标点对也可能被拒。所以设计了**失败自动转人工兜底**——AI 能过就全自动，过不了就平滑交给人工，不会卡死。示例见 `config/tasks/smzdm_ai_click.yaml`。

> **iframe 支持**：登录表单在 iframe 内时（如 smzdm），配置 `login.frame_selector`（多层用 `>>` 分隔）。账密、提交、验证码截图/点击均在 frame 内操作；登录判定默认在主 frame（frame 销毁后跳回主站），如需在 frame 内判定设 `check_in_frame: true`。拟人点击对 iframe 内元素同样有效（`bounding_box()` 返回主页面绝对坐标）。smzdm 最稳妥的方案仍是 cookie 复用（`smzdm.yaml`）。

### 多类型验证码（极验点选 + 滑块拼图 + 人工坐标 + 可扩展框架）

验证码验证方式由 `captcha.strategy` 决定（`autosignweb/services/verification/strategy.py`）：

| strategy | 说明 |
| --- | --- |
| `ai` | **仅 AI 识别**：需配置 `AI_API_KEY`；最多尝试 `ai_max_attempts` 次（默认 3），失败即返回失败 |
| `manual` | **仅人工**：截图叠加棋盘格 → 人工回填坐标 → 程序点击/拖动（`manual_grid`），默认最多 3 次、每次 15 分钟 |
| `auto` | **自动**：检测 `AI_API_KEY`；有 key 先 AI（最多 `ai_max_attempts` 次，默认 3）；**无 key 或 AI 连续 3 次失败 → 自动转人工** |
| `ai_click` / `manual_grid` | 兼容旧配置（旧 AI 点选流程 / 等价 manual） |

- 自动检测当前页面出现的验证类型并依次处理；**支持验证串联**（如极验点选通过后又弹腾讯滑块拼图，同一次登录里自动接着处理）
- 内置处理器：
  - `cloudflare_click` Cloudflare 点击验证（`basic`，AI/人工阶段都参与，无 `AI_API_KEY` 也会执行）：
    - 通用 Turnstile（hdarea / pthome 等）：检测 `.cf-turnstile` / `challenges.cloudflare.com` iframe / 整页挑战标题，点击 iframe 内 checkbox 或「Verify you are human」区域；未配置站点专属成功标志时以隐藏 `cf-turnstile-response` token 或挑战组件消失判定通过
    - 52pojie 定制组件：配置 `click_selector: button.gkdbtn` + `success_selector`；若站点因 Turnstile 600010 自动降级为 hCaptcha → 让位移交
    - 打开页面时 `BrowserManager` 也会主动点击 Turnstile；整页挑战超时仍未通过会直接报错（不再继续执行导致 locator 超时）
    - 配置 `captcha.strategy: ai` 且同时有字符串验证码（`input_selector`）时，可加 `challenge_types: ["cloudflare_click"]` + `before_submit: true` 并用 `cloudflare.success_selector: ""`；字符串验证码仍会被识别填写
  - `hcaptcha` hCaptcha 验证（`ai`）：复选框 → 挑战截图（如「Click the FOUR matching shapes」「Drag the letter…」）→ AI 识别坐标 → 点击/拖动 → Verify → 等 token/成功图标
  - `hcaptcha_manual` hCaptcha 人工坐标（`manual`，排在 manual_grid 之前）：同样驱动整条链，挑战区域截图 + 棋盘格 → 中转页人工回填坐标（点击题 `x,y;…`，拖动题 `x1,y1 -> x2,y2`）→ 程序点击/拖动 → 未通过自动重截重发
  - `geetest_click` 极验点选：AI 读顶部提示图标顺序 → 拟人顺序点击；点错触发滑图会自动换图重识别
  - `tc_slider` 腾讯防水墙 TCaptcha 滑块拼图：AI 找“缺口” + DOM 拼图块坐标交叉校验 → 拟人拖拽 → 读 `#tcOperation` 状态（成功/失败/限流）
  - `em_slider` 东方财富滑块：自动模式走渲染图差分定位缺口 + 同高度过滤 + 拟人拖动（失败刷新，低置信度 AI 辅助兜底）；人工中转模式见下节
  - `manual_grid` 人工坐标验证：棋盘格标注图 → 中转页人工回填 → 拟人点击/拖动（category=manual）
- 配置示例：

```yaml
captcha:
  strategy: "auto"              # ai | manual | auto
  ai_max_attempts: 3            # ai/auto：AI 最多尝试次数；auto 失败耗尽自动转人工
  challenge_types: ["geetest_click", "tc_slider"]  # AI 阶段启用顺序；留空=全部 AI 处理器
  challenge_max_steps: 5        # 单次流程最多串联处理几个验证
  slider_prompt: ""             # 滑块缺口识别提示词，留空用内置默认
  slider_rate_limit_wait_seconds: 180     # 滑块返回“当前操作频繁”时首次等待秒数（默认 3 分钟）
  slider_rate_limit_wait_multiplier: 2.0  # 连续出现相同限流提示时等待时间倍率（3→6→12 分钟…）
```

- 滑块验证（`tc_slider` / `em_slider`）返回文本包含“当前操作频繁 / 操作过于频繁”等限流提示时，不会立即失败，而是等待 `slider_rate_limit_wait_seconds` 秒后重试；连续再次提示相同结果时等待时间按 `slider_rate_limit_wait_multiplier` 递增，直到该滑块处理器自身的重试次数用完。

- **扩展新验证方式**：在 `autosignweb/services/verification/` 新建处理器（继承 `BaseChallengeHandler`，实现 `detect()` / `solve()`），到 `registry.py` 的 `HANDLERS` 注册，再把 `kind` 加进 `challenge_types` 即可，全流程自动生效。

## 东方财富滑块（em_slider）

实现位于 `autosignweb/services/verification/em_slider.py`，已在 `registry.py` 注册为 `kind="em_slider"`
（默认 AI 类处理器）。测试页：`https://i.eastmoney.com/websitecaptcha/slidervalid`，真实站点通常在
`div.popwscps_d iframe` 内，处理器会自动探测 iframe / 主页面。

> 配置：任务 YAML 中 `captcha.strategy` 设为 `ai` 或 `auto` 即可启用自动模式；若填写了
> `challenge_types`，需要包含 `"em_slider"`（留空表示启用全部 AI 处理器）。
> 人工中转 `solve_manual()` 目前在 `tools/manual_verify_em_slider.py` 中调用，尚未注册为
> `category="manual"` 处理器，`strategy: manual` 不会自动命中它。

### 自动模式 `solve()`

1. 点击手柄激活验证码，注入清洗 CSS（**不能**去掉 `transform`，东财靠 `translateX` 移动拼图块）
2. 对**浏览器渲染后**的 `.em_cut_fullbg` / `.em_cut_bg` 元素截图（源图是乱序竖条拼接，不能直接下载原图）
3. 差分 + 阈值 + 连通域找缺口候选，再按拼图块所在高度水平带过滤（同高度 IoU + 中心距重排），剔除伪装缺口
4. 拟人拖动：`dx = (box.x + gap_x) - slice_left - DRAG_OFFSET(5)`（5px 为实测标定偏移）
5. 成功判定用页面提示与风控接口；失败点刷新换图重试；命中"错误次数过多"等拦截文案先恢复再继续；
   低置信度时用 AI 辅助识别缺口 x 兜底

### 人工中转模式 `solve_manual(timeout=300, max_attempts=3, grid_step=20)`

1. 激活后切换到「缺口图 `.em_cut_bg` + 拼图块 `.em_slice`」可见再截图（默认 `.em_cut_fullbg` 盖在最上层，
   直接截看不到缺口）；截完恢复图层
2. 生成带坐标网格的标注图（`manual_grid.draw_chess_grid`，1px 淡黄线 + 淡棋盘底纹 + 小号刻度），
   同时在有头页面叠加坐标网格（`pointer-events:none`，不影响拖动）
3. 每一轮**新建独立中转任务**：新 task_id、新标注图，通过 webhook 推送固定中转地址；
   固定 URL 不变；每次打开/刷新页面会切换到最新任务并生成新 seed
4. 等待人工回填（`hub.wait_for_answer`）→ 解析 → 拟人拖动 → 成功判定；失败则刷新换图进入下一轮；

人工回填格式：

| 输入 | 含义 |
| --- | --- |
| `152` / `x=152` / `152,90` | 缺口左边缘 x 坐标（取第一个数） |
| `dx:140` | 直接指定拖动距离（像素） |

拖动距离同样按 `dx = (box.x + gap_x) - slice_left - 5` 换算（`dx:` 形式直接使用给定值）。

### 调试 / 验证脚本

| 命令 | 说明 |
| --- | --- |
| `python tools/verify_em_slider.py` | 直接调用 `solve()`，走完整自动流程（默认有头，`--headless` / `--rounds` / `--shots off`） |
| `python tools/manual_verify_em_slider.py` | 调用 `solve_manual()`，生成标注图并推送人工验证（`--timeout` / `--attempts` / `--step` / `--local`） |

脚本均从项目根目录执行，前置条件：已安装 `opencv-python-headless`、`numpy` 与 Playwright Chromium；
人工模式还需本机服务已启动（`python -m autosignweb.main`）或配置可用的公网隧道。

## 执行流程

```
加载配置 → 打开浏览器(context含cookie) → 打开目标页
   → 判定登录? 否→(simple/captcha/manual)登录 → 保存cookie
   → 定位签到元素(selector/ai) → 点击 → 判定结果
   → 记录日志(SQLite+文件) → 返回结果
```
