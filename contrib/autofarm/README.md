# WorkBuddy 自动养号（wb_autofarm）

挂在 WorkBuddymanager（WBM）上的一个自定义扩展：按「账号 → 人设」每天在活跃时段
随机开若干聊天窗口，模拟真实用户和 AI 聊天（定向发给某个 WorkBuddy 账号）。

部署形态（建议独立实例，不动生产实例）：

| 项 | 值 |
|---|---|
| 容器 | `workbuddy-manager-farm`（镜像 `ghcr.io/ithtelab/workbuddy-manager:latest`） |
| 端口 | 宿主机 `7865` → 容器内 `7864`（`/autofarm` 是养号页） |
| 数据 | 宿主机数据目录（见 `docker-compose.example.yml`）→ 容器 `/opt/workbuddy-farm` |
| 账号目录 | 与 `workbuddy2api` 共用的 auths 目录（需可写）→ `/opt/workbuddy-farm/shared-auths` |
| 上游 | `WB2API_BASE=http://workbuddy2api:7863`（与 workbuddy2api 同一 Docker 网络） |
| 启动器 | `custom/run_manager.py`：注册 `wb_autofarm` 路由 + 在 lifespan 里起调度协程 |

## 工作原理

1. **账号人设**（手动配置，页面里选）：`elderly` 老人 / `middle` 中年人 / `youth` 青年 /
   `teen` 少年 / `custom` 自定义。每类内置 **24 条具体情景**（如老人：「体检报告有个指标偏高，拿着单子犯嘀咕」
   「孙辈放假来住，琢磨做点啥好吃的」……，不再是「养生保健」这种一个词的类目），也可勾选部分情景或加自定义情景。
   - **职业**（`occupation`，每账号可选，内置 **52 种职业**，见 `OCCUPATIONS`）：
     - 第一批 26 种：会计/财务、教师、医生、护士、程序员、机械/电气工程师、土木/建筑工程师、主播/带货主播、快递员/外卖骑手、厨师、司机、销售、公务员、律师、银行职员、设计师、房产中介、客服、工厂技工、建筑工人/装修师傅、农民、个体户/小店主、家政/月嫂、美容美发师、电商运营、全职宝妈/宝爸。
     - 第二批 26 种：平面/广告设计师、UI/UX 设计师、游戏美术/游戏设计、视频剪辑师、3D 建模/动画师、室内/家装设计师、服装设计师；
       前端开发、Java 后端、Python 开发、C/C++ 开发、Go 开发、移动端开发（安卓/iOS）、测试工程师、运维/DevOps、网络工程师、信息安全工程师、软件架构师；
       通信工程师、硬件/电子工程师、化工工程师、自动化工程师；金融/证券分析师、保险经纪人、数据分析师、食品研发工程师。
     同一职业按人设阶段换算身份并各有 2 条专属情景（如会计：老人「退休前是会计」→「退休了还保留记账的习惯…」；
     青年「刚学会计或刚入行」→「学会计以后到底有没有发展，要不要考证」；少年「对会计专业感兴趣」→「高考报志愿想报会计，听说不好就业」）。
     52 种 × 4 阶段 × 2 条 = 416 条职业情景。情景池 = 人设 24 条 + 职业当前阶段 2 条（不勾选时自动全用；勾选则只用勾选的）。
   - **生活背景**（`background`，每账号可选）：自由文本（年龄/住哪/家庭成员/身体小毛病/爱好），
     会带进“模拟用户”的提示词，让两个同人设账号聊出完全不同的具体生活。
   - **开场方式**（`OPEN_STYLES`，6 种，每次随机挑一种写进提示词）：直接问具体的事 / 发小牢骚 /
     分享刚碰上的小事 / 拿不定主意求分析 / 转述听来的说法求证 / 回忆对比；
     提示词同时明确要求开场落到“具体的小事或细节”，禁用“医生说我…”“最近总是…”这类万能套话。
   - **时间情境**（`_time_hint`）：按窗口计划时间给提示词带一句「12月20日（周日）晚上 20点」，
     让开场自然贴合当下时段（周末/深夜/清早…）。
   - **多分组账号**：账号列表会遍历 WBM 的「所有上游分组」（默认分组 + `/api/upstreams` 里的其它分组），
     每个账号卡片/号池表带分组徽章；`send_account_chat` / 试跑 / 自动窗口都按账号所属分组的 `auth_dir`
     读取授权文件并发送（不再固定读默认分组目录）。同一 uid 出现在多个分组时只保留先出现的一份。
     非默认分组若配置了独立 `auth_dir`，部署养号实例时要确保该目录在容器内可读（需要令牌刷新写回则读写挂载）。
2. **每日计划**：总开关打开后，`ensure_day_plan(now, accounts=…)` 给每个「已启用」的账号每天生成一次
   当日窗口（写进 `autofarm_windows`，status=planned，每个窗口 = 一个独立 `conversation_id`）：
   - **按人设的活跃时段**（`PERSONA_BANDS`）：老人 6–21 点（宽松）；中年人**工作日**早/中/晚三段
     （7–8:30、12–13:30、19–22:30，要上班），**周末** 8–22:30 白天；青年 10–24 点（可熬夜）；
     少年工作日 17–24 点、周末 9–24 点。自定义人设用档案 `active_start–active_end`；
     内置人设下若档案时段改过（≠默认 8–23）则与之一并取交集收窄。
   - **摊到全天 + 错峰**：窗口数 = `randint(1, windows_per_day × weight)`（weight 默认 1，1–5）；
     多段人设每段优先排一个；同段内先切小段再随机；同一账号两窗 ≥40 分钟；
     跨账号错开：`ensure_day_plan` 把当天已有窗口时刻当 `occupied`，每个新窗口从候选里选“离已有窗口最远”的
     （实测 5 个账号 9:00 开总开关排出的第一窗从 9 点多分散到 20 点多，最小间隔 ~1 小时）；
   - **青年子阶段**（`stage`，可选，不新增顶层人设）：`high_school` 高中生（工作日 17–24 / 周末 9–24）、
     `college` 大学生（10–24）、`graduate` 刚毕业/职场新人（工作日早 7:30–8:30 / 午 12–13:30 / 晚 19–24；周末 9–24）。
     子阶段会替换提示词里的身份描述（`persona_def_for`）并多出 2 条专属情景；不选 = 原青年默认。
     账号处理顺序随机、每天重新随机（不会固定同一时刻；前一天用过的时间不影响第二天）。
   - **没选人设的启用账号**：自动从「当前没人用的人设」里随机分配一个（不含 custom，4 个用完后从头轮），
     写回档案 `persona` 并标 `persona_auto=True`（页面「人设（自动分配·每月同层轮换）」），同时随机配一套
     同层场景（`occupation` 职业；青年再加 `stage` 子阶段）并记 `rotation_month`；用户手动保存档案即清除该标记。
   - **月度同层轮换**（`rotate_profile_month`）：`persona_auto=True` 的账号到了新月份（`rotation_month != YYYY-MM`）时，
     **只在同一个人设内**换场景：青年换一个不同的子阶段 + 所有内置人设换一个不同的职业（`_pick_auto_scene`），
     绝不跨年龄段改 `persona`，也不覆盖用户手填的 `background`；手动选人设的档案（`persona_auto=False`）不动。
     同一个月内只轮换一次（`ensure_day_plan` 里触发，幂等）；页面刷新时若检测到轮换月份变化会同步下拉与提示。
   - **受限/风控加权**（`account_risk_flags`；**限流不算**）：账号为 刷新风控 / 需重登 / 上游禁用 / 不在账号池，
     或档案里勾了「标记风控/受限」→ 在它允许的时段内**多排 1~2 个窗口**（`risk=True` → n += randint(1,2)）；
     这类账号执行时不再因 block 被提前跳过，能发就发（`send_account_chat` 的令牌/保护性暂停检查照旧）。
     冷却/限流（cooling、rate_limited_models、manual_disabled 等）不算风控加权。
     WBM 账号页设置的**手动冷却**（`manual_disabled` 且 `manual_reason` 以「手动冷却（到期 …）：」开头）
     只摘除转发流量；是否在冷却期间继续养号由全局开关 `farm_manual_cooling` 控制（默认 `True`，页面「手动冷却保护期间仍养号」）：
     开启时自动排程照常排、试跑照常跑，页面标识「手动冷却保护中 · 仍照常养号」；关闭后手动冷却账号显示不可用
     （自动排程跳过、试跑拒绝，且不被风控标记绕过）。普通手动停用、自动冷却（cooling）始终按不可用处理。

2b. **随机生成账号人设（先预览、确认后生效）**
    - 账号卡片上有「随机生成人设」按钮：先从预置人设库随机抽一套方向（人设 + 青年子阶段 + 职业，尽量避开该账号当前组合），
      再把方向交给外部大模型（`ext_*` 配置）编一段 100~260 字的生活背景；
    - 弹窗/卡片内先展示草稿（预置人设、子阶段、职业/身份、生活背景、随机话题方向），**不会直接改档案**；
    - 点「确认应用」才把草稿写入该账号档案并立即保存（情景清空为新人设/职业的全部预置情景，`persona_auto` 变为 False 停止月度轮换）；
      也可「重新随机」（会避开上一份草稿的人设/职业/子阶段）或「取消」。接口：`POST /api/autofarm/personas/generate`（body `{"uid": ...}`，重新随机时另带 `avoid_persona`/`avoid_stage`/`avoid_occupation`）。

2d. **账号卡片可折叠**
    - `/autofarm` 的账号卡片默认折叠，只显示账号名和运行状态；点击卡片标题行或左侧箭头展开/收起；
      展开后才显示人设/话题/模型/时段/保存/试跑/随机生成人设等全部配置；
    - 「账号人设」标题旁提供「全部展开」「全部折叠」按钮，方便逐个账号排查。

2c. **运行日志（默认保留最近 7 天）**
    - `/autofarm` 页面新增「运行日志」卡片：可按时间范围（今天 / 近 3 天 / 近 7 天）、账号、状态筛选最近窗口，
      汇总完成/失败/跳过/积分等统计，点击任意一行查看完整对话（模型、tokens、积分、耗时、错误）；
    - 接口：`GET /api/autofarm/logs?days=7&uid=&status=&limit=200`（`days` 最大 7）；
    - 保留策略：窗口/消息/排程标记默认保留 7 个自然日（`LOG_RETENTION_DAYS = 7`），启动时及每日巡检自动清理
      `day < 今天-6天` 的已结束窗口与消息（`status='running'` 的窗口不清理）。

   - 情景当天不重复、优先避开该账号近 14 天用过的（都轮过一遍才回到全量）；轮数 `turns_min..turns_max` 随机。
3. **到点执行**（调度器每 15 秒巡检，全局串行一次一个窗口）：
   - **用户模拟器（引擎由 `sim_provider` 决定）**：
     - `external`（默认）：**外部 OpenAI 兼容 API**——`ext_api_base`（形如
       `https://api.deepseek.com/v1`）+ `ext_model` + `ext_api_key`（可空，本地模型不用）
       + `ext_timeout` / `ext_proxy` / `ext_temperature`。
       `ext_mode=script`（默认）= 窗口开始时一次生成整窗的“用户台词” JSON 数组，逐轮喂；
       `ext_mode=turn` = 每轮带上下文调一次。**未配置外部 API 时自动回落 WorkBuddy 账号引擎；
       已配置但调用失败时用模板句兜底（不碰其它 WorkBuddy 账号）。**
     - `workbuddy`：按人设 + 话题 + 已聊内容，调用「另一账号」的模型生成下一句
       “用户发言”（`sim_model=glm-5.3-flash`；`sim_account_uid` 留空 = 自动挑一个
       同版本、可用、积分最多的其他账号；找不到就本号）。（旧方案，保留可选）
     - `run-now` 的 `user_lines: ["...", "..."]` 可让外部系统直接给“用户台词”脚本（最高优先级）。
   - **目标账号回复**：`send_account_chat` 用该账号的授权文件按官方客户端指纹
     直连腾讯对话接口（与「测试台」同一条出站协议；`grouppool` 的直连代码复用）。
     上下文就是这一窗的 `[user, assistant, ...]`。
   - 轮间 `turn_pause_min..turn_pause_max` 秒随机停顿。
   - 每轮 user/assistant 消息、模型、tokens、积分、延迟都写 `autofarm_messages`；
     窗口汇总写 `autofarm_windows`。目标账号的调用会记进 WBM 请求日志（key=None，同测试台）；
     外部模型调用不进 WBM 请求日志（不是 WorkBuddy 用量），只体现在消息行的 `model=ext:<模型>` 与 0 积分。
4. **安全策略**：手动停用/自动冷却/需重登/不在池/风控保护的账号自动跳过（`skipped`）；手动冷却保护中的账号照常养号；
   每日积分上限（`daily_credit_cap`，0=不限）到额后跳过；可随时暂停总开关。
5. **指定模型**：每个账号一个「对话模型」下拉（cn/global 两版模型列表来自
   `/api/autofarm/models`，留空跟随全局默认）；全局限定“默认对话模型”与外部/模拟发言模型；
   `run-now` 还能临时覆盖。模型与账号版本不匹配会被拒绝（不会打错池子）。
6. **号池状态**（页面顶部「号池状态」卡片，**SSE 实时推送、不轮询**：`/api/autofarm/events` 在窗口开始/每条消息/结束/保存配置/档案/排程变化时推 `change`，页面收到后拉一次 `overview`）：`overview.pool` 汇总 + 每个账号 `run_state`。
   - 账号状态：`running` 运行中（窗口 #id · 已跑轮/总轮）、`waiting` 待运行（下一个计划时刻）、
     `done` 今日已完成、`partial`/`failed` 最近窗口部分完成/失败（带错误摘要）、
     `paused` 需暂停（冷却含剩余分钟/停用/需重登/风控/今日积分到上限）、`unconfigured` 未配置（没选人设或未启用）、
     `idle` 待机（已启用但今日暂无窗口）。账号带 `risk_flags` 时 `detail` 会追加「风控/受限加权（+1~2 窗）」。
   - 号池汇总：账号总数/可用、各状态账号数、`risk_weighted` 风控加权账号数、总开关、今日窗口（完成/运行/待执行/失败）、
     轮数/积分/上限、当前引擎与外部 API 是否已配置、调度器心跳 `last_tick_at`。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/autofarm` | 养号管理页（cookie 会话） |
| GET | `/api/autofarm/overview` | 配置 + 人设（含 `stages` 青年子阶段）+ 职业库(`occupations`) + 账号状态（含 `run_state`）+ 今日窗口/统计 + 号池汇总 `pool`（`ext_api_key` 只回打码） |
| GET | `/api/autofarm/events` | SSE 状态推送（EventSource；`event: change`，20s `: ping` 心跳；需登录） |
| PUT | `/api/autofarm/config` | 保存全局配置（管理员；`ext_api_key_clear:true` 清除已存 key） |
| PUT | `/api/autofarm/profiles/{uid}` | 保存某账号的人设/子阶段/职业/生活背景/情景/模型/权重/风控标记/窗口/时段（管理员） |
| POST | `/api/autofarm/ext-test` | 用已保存的外部 API 配置发一条最小请求验证连通性 |
| POST | `/api/autofarm/personas/generate` | 按预置人设选项随机 + 外部大模型编账号人设草稿（body `{"uid": ...}`；不落库，等用户确认后由 `PUT /profiles/{uid}` 生效） |
| GET | `/api/autofarm/logs` | 运行日志总览（最近 1~7 天，可按 `uid`/`status` 筛选；`limit` 1~500） |
| POST | `/api/autofarm/run-now` | 立即手动跑一个窗口（`?wait=1` 同步等完；body 可带 `user_lines` 外部台词脚本、`background` 临时背景、`occupation` 临时职业） |
| GET | `/api/autofarm/windows[/{id}]` | 窗口列表 / 详情（含消息） |
| POST | `/api/autofarm/windows/{id}/cancel` | 取消一个待执行窗口 |
| POST | `/api/autofarm/replan` | 清掉今日待执行的自动窗口并按当前配置重排 |
| GET | `/api/autofarm/models` | 两个版本的模型清单（给下拉用） |
| POST | `/api/playground/chat` | **测试台扩展**：带 `account_uid` 时按指定账号直连（仅 `stream=false`）；不带则原样走原版测试台 |

## 代码文件

- `wb_autofarm.py` —— 模块本体（人设/情景库/职业库/开场方式/时间情境、计划、执行、直连对话、外部 API 引擎、路由）
- `autofarm_ui.py` —— 管理页（单文件内联 HTML/CSS/JS）
- `run_manager.py` —— 独立实例启动器
- `docker-compose.example.yml` —— 独立实例编排示例
- `test_wb_autofarm.py` —— 单测（62 条：纯函数 + 临时 SQLite + 本地 mock 外部 API）

## 部署（示例）

1. 按 `docker-compose.example.yml` 顶部注释准备目录：
   - `data/custom/` 放 `wb_autofarm.py`、`autofarm_ui.py`、`run_manager.py`；
   - `data/manager/` 存独立数据库/用户/初始密码；
   - `shared-auths/` 指向 workbuddy2api 的 `auths` 目录（需读写，令牌刷新会写回）；
   - `upstream-config.json` 指向 workbuddy2api 的 `config.json`（只读）。
2. 按实际环境修改 `docker-compose.example.yml` 的卷路径/网络名后：`docker compose -f docker-compose.example.yml up -d`。
3. 打开 `http://<host>:7865/autofarm`（管理员账号与 WBM 相同；首次启动生成的初始管理员密码见 `data/manager/initial-admin-password.txt`）。

> 该扩展通过自定义启动器挂载，不修改上游镜像文件；新路由插在 FastAPI 路由表最前，不覆盖 stock 路由。

## 测试

```bash
python3 -m venv /tmp/wbmvenv && /tmp/wbmvenv/bin/pip install -r server/requirements.txt
WBM_SRC=$PWD /tmp/wbmvenv/bin/python -m unittest contrib.autofarm.test_wb_autofarm -v
```
