# 使用指南

> 首次使用依次完成账号纳管、密钥分发和下游接入。拿到密钥后，也可自行[查询额度](#3-密钥自查用量)。

### 1. 纳管账号

登录面板后进入「账号」页，选好分组和版本，点 **添加账号**，用微信或 QQ 扫码授权。等弹窗提示保存成功，再回到账号列表核对。签到只在账号和活动状态允许时执行。

已有账号请从该行点「重登」，沿用原账号的版本和绑定线路。如果弹窗显示「重新查询」，可查询原二维码的授权结果。如果已授权但没有保存成功，请先处理目录权限或等正在进行的写入结束，再在原弹窗点「重试保存」。重试只保存凭证，不会再次提交签到。授权结果只在当前面板进程中短暂保留，过期后需重新扫码。

#### 排查账号失效或频繁重登

先确认哪个登录出了问题。面板会话失效时，重新登录面板即可。若模型调用或积分查询返回 401，先在「账号」页选对分组，检查对应账号的状态、有效期与最近一次操作结果。

| 看到的现象 | 建议操作 |
| --- | --- |
| 面板显示「暂时无法确认登录状态」 | 检查面板和反向代理是否能正常返回登录状态，恢复后在原页点「重试」。这里不会修改托管账号，已有会话通过校验后可继续使用。 |
| 账号文件有重复字段或凭证相互冲突 | 备份原文件，核对账号、版本及企业归属。不要拼接两次登录的凭证。无法确定时请重新扫码，避免把包含令牌的文件发到公开问题区。 |
| 令牌已过期，或有效期显示「未知」 | 核对宿主机时间和时区。未知表示缺少可信的到期时间。可对该账号点一次「刷新 Token」，再查看有效期。 |
| 偶发 401、403，或返回网关登录页 | 单次响应不足以判定凭证失效。检查代理、登录网关和上游连接，按提示等待。 |
| 提示「需重登」或 `session_dead` | 尚有刷新凭证时可尝试一次「刷新 Token」。若续期明确返回 `12153`、`invalid_grant`、授权已撤销，或缺少刷新凭证，请为原账号重新扫码。 |
| 刷新返回 429 | 查看「设置 → 上游」的「账号保护预警」，等暂停期结束或按提示复核。 |
| 返回渠道校验失败、内容拒绝或防火墙拦截 | 保留错误码和时间，检查客户端与服务端要求。配套网关会停止本次转发，不会改写请求或切换账号重发。 |
| 503、超时或刷新回执不完整 | 先核对分组、版本和请求日志中的错误原因。若有 `Retry-After`，等指定时间过去再试。不要连续点刷新。 |
| 提示凭证已轮换但写入失败 | 先检查账号目录挂载、可用空间和写权限，再重登。旧刷新凭证可能已失效，避免用旧备份覆盖现有文件。 |
| 续期成功但未确认重载 | 新凭证已保存在本地，请检查对应上游是否正常运行、是否挂载了该分组的账号目录，以及是否已加载新凭证。 |
| 上游明确提示账号异常、已被限制使用 | 通过官方渠道反馈或申诉。重新扫码无法解除上游限制。仅凭 `11140` 这个数字无法判定封禁。 |

若多个账号反复失效，先在「任务记录」筛选「令牌保活」，再对照「请求日志」中相同时段的错误码和账号归属。管理员看到账号回填提示时，可根据日志来源、连续失败次数和上次成功时间，核实日志权限、模型名称和两端时钟。检查后点「重新检查」。缺少账号记录时，无法仅凭时间推断请求归属。

面板和配套网关更新后，使用同一账号目录、同一文件名且文件系统支持进程间锁时，会协调续期并共用临时等待记录。请勿在运行中删除目录下的 `.wb-refresh-*.lock` 和 `.wb-refresh-*.wait`。不同目录里的凭证副本、独立脚本和其他客户端没有这项协调保障。若仍反复失效，请核对是否有其他程序同时更新同一账号。服务端也可能在有效期结束前撤销授权。

向维护者反馈时可提供面板与上游版本、带时区的时间、匿名账号代号、操作类型和错误码。请勿公开账号文件、完整 UID、令牌、Cookie、登录二维码或原始请求头。

在「设置 → 上游」展开「账号保护预警」，可查看当前版本各分组的预警，收起后停止刷新。勾选「查看已确认的历史预警」可回看已确认的记录。管理员点击「确认当前预警」只会标记已读。若账号需要人工复核，请先核对分组、账号、时间和发生的错误，确认可以恢复后在对应记录上点击「已复核，解除保护暂停」。手动停用、系统禁用和其他冷却仍生效。

需要在账号掉线时收到提醒，可在「设置 → 页面监控」配置[企业微信重登提醒](watchdog.md#企业微信重登提醒)。默认关闭。

#### 优先使用临期积分

在「设置 → 上游配置 → 并发与熔断」打开「临期积分优先」，保存后重启配套网关。默认组用「快过期积分窗口」指定范围，缺省为 168 小时，留空或填 0 可关闭窗口。共用网关地址但有独立账号目录的分组，请在分组编辑窗口另行设置。独立部署的网关需要分别更新配置。

- 只影响尚未绑定账号的新会话。健康状态、模型可用性、额度保留、并发限制和单账号接单优先。已有会话不会因另一笔积分即将到期而切换账号。
- 默认组使用网关最近 5 分钟取得的余额明细。共用地址的独立分组使用本组最近 60 秒的明细，窗口为 7 天。没有可信明细时沿用原调度。打开开关不会发起额外登录或查账。
- 分配时按东八区自然日比较最早的到期日，再优先选当天可用金额较大的账号。显示倒计时仍以每一笔的实际截止时间为准。金额和最终扣费请以官方账单为准。

#### 复制国内版邀请链接

在 WorkBuddy 客户端登录对应账号，打开头像菜单中的「去邀约」并复制专属链接。回到面板，管理员可在「账号」页点击该行的链条图标「邀请链接」，粘贴后点「保存」。以后从同一处即可复制、更换或清除链接。

面板只识别 `https://www.codebuddy.cn/fission/?inviteCode=…` 格式，无法从导入的账号文件生成邀请码或核实链接归属。保存前请核对账号。记录按面板路径、管理员和账号区分，仅保留在当前浏览器，不上传、不随备份迁移。使用共享设备时请在退出前清除记录。

### 2. 分发密钥

进入「密钥」页点 **新建密钥**，按需设置：

- **限定版本** —— 国内版密钥只能调国内版模型，国际版密钥只能调 `global:` 开头的
  国际版模型，跨版本调用会被拒绝（`/v1/models` 也只返回对应版本的模型）。
  默认跟随当前所在版本；选「不限制」则两版都能调
- **绑定上游** —— 在「设置 → 上游」里配了多个上游之后，这里可以选一个：这把密钥的
  请求只走那个上游的账号池（不选 = 默认上游，即 `WB2API_BASE` 那一套）。
  把密钥分给不同的人 / 业务时，用它做账号池隔离
- **有效期** —— 留空或 0 表示永不过期
- **最大 IP 数** —— 限制同一密钥可使用的来源 IP 数量
- **IP 白名单** —— 更严格，仅允许指定 IP / CIDR 调用
- **模型白名单** —— 在所选版本之内再限制到具体模型
- **Token 配额** —— Token 用尽后自动拒绝（按 prompt + completion 累计）
- **积分配额** —— 按**真实扣费**累计的额度，用尽后同样拒绝（429）。

  为什么除了 Token 还要有积分：**同样 1M Token，便宜模型与贵模型的扣费能差
  几十倍**，拿 Token 数当预算估不出实际花了多少。数据来自上游每次响应末帧
  `usage.credit`（真实扣费，不是估算），与「用量统计」页看到的是同一份。

  两个额度**各自独立**，任一超限即拒绝，都留 0 = 不限。上游没返回该字段的调用
  **不计入**（而不是按 0 记）：那代表「不知道扣了多少」，按 0 记等于把它当免费，
  数字会假装准确。代价是老版本上游（2026-09-13 之前）下这个额度**不会增长**，
  界面上用量一直是 0 —— 那种情况下请用 Token 配额。

新建成功后密钥默认隐藏，可以直接复制。之后管理员可在密钥列表点「查看密钥」，每次查看都会留下审计记录。

#### 导出客户端配置

在新建密钥成功弹窗的「导出为客户端配置」中选择 OpenCode 或 Claude Code。如果密钥未限定版本，再选国内版或国际版。点击「生成 JSON」后，可复制或下载配置。

- OpenCode 使用 `opencode.json`，Claude Code 使用 `settings.json`。保留已有设置，仅合并需要的字段。面板不会替这两个客户端写文件或启动程序。
- 配置受密钥的分组、版本和模型白名单限制。无法生成时，先检查密钥是否有效，以及对应版本是否有可用聊天模型。
- 配置包含完整密钥。请勿提交到仓库、贴进工单或在截图里展示。若选择 cc-switch 或 ZCode 的本机导入，请先核对导入方式和是否需要重启客户端。

### 3. 密钥自查用量

下游拿到密钥后可以**自己查还剩多少**，不用登录面板：

```bash
curl https://wb.example.com/v1/usage -H "Authorization: Bearer wbk_xxxxxxxx"
```

返回这把密钥的已用 / 上限 / 剩余（Token 与积分各一组，上限为 `null` 表示不限额）、
有效期与是否已过期、绑定的模型范围。它读的是**面板已经记下的数字**，查询本身
不会向腾讯发起任何请求、也不算一次调用 —— 所以额度用尽、已过期或被停用时
**照样能查**，正好用来确认「调不动」是哪种原因。适合写进自己的监控脚本。

客户端余额面板可查询 `/v1/credits` 或 `/api/usage/token/`。设置了额度时显示密钥自身的剩余量。
不限额时只统计密钥绑定的分组，未绑定则统计默认分组。限定版本的密钥只能查对应版本，
其余密钥可用 `?scope=cn`、`?scope=global` 或 `?scope=merged` 选择统计范围。
上游离线时只采用能在该分组、该版本核实的本地积分快照。若分组已停用或找不到对应账号目录，
`pool_available` 为 `false`，此时客户端显示的 0 表示暂时无法确认余额。

### 4. 下游接入

完全兼容 OpenAI 协议，Base URL 指向本服务的 `/v1`：

```bash
curl https://wb.example.com/v1/chat/completions \
  -H "Authorization: Bearer wbk_xxxxxxxx" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "glm-5.2",
    "messages": [{"role": "user", "content": "你好"}],
    "stream": true
  }'
```

Python 示例：

```python
from openai import OpenAI

client = OpenAI(
    base_url="https://wb.example.com/v1",
    api_key="wbk_xxxxxxxx",
)

resp = client.chat.completions.create(
    model="glm-5.2",
    messages=[{"role": "user", "content": "你好"}],
    stream=True,
)
for chunk in resp:
    print(chunk.choices[0].delta.content or "", end="")
```

> 流式请求会自动注入 `stream_options.include_usage=true`，以便精确统计 Token 消耗。

<details>
<summary><b>OpenAI Responses API（Codex / DeepSeek Harness 等）</b></summary>

本服务同时提供 Responses 协议（`/v1/responses`，SDK 的 `baseURL` 不含 `/v1`
时也支持 `/responses`）。请求体用 `input` 而非 `messages`，`instructions` 承载
system 文本：

```python
from openai import OpenAI

client = OpenAI(base_url="https://wb.example.com/v1", api_key="wbk_xxxxxxxx")

resp = client.responses.create(
    model="glm-5.2",
    instructions="你是一个简洁的助手",
    input="你好",
    stream=True,
)
for event in resp:
    if event.type == "response.output_text.delta":
        print(event.delta, end="")
```

工具调用同样支持：客户端发扁平形状的 `tools`（`{type:"function", name, parameters}`），
返回的是 `function_call` 输出项与 `response.function_call_arguments.delta` 事件。

> 只发 `openai-responses` 协议的客户端（如 DeepSeek Harness 的自定义提供方）
> 把「API 协议」选成 `openai-responses` 即可；它谈的协议与
> `openai-completions` 不是同一个，需要单独建一个提供方。

</details>

<details>
<summary><b>Anthropic Messages API（Claude Code / Cursor / Cline 等）</b></summary>

只认 Anthropic 协议的客户端可直接把 Base URL 指向本服务——`ANTHROPIC_BASE_URL`
配到根路径即可（协议层面 `/v1/messages` 与官方一致）：

```bash
export ANTHROPIC_BASE_URL=https://wb.example.com
export ANTHROPIC_AUTH_TOKEN=wbk_xxxxxxxx   # 也接受 x-api-key 头
export ANTHROPIC_MODEL=glm-5.2
```

模型名与 OpenAI 侧**同一套**（含 `global:` 前缀的版本规则与密钥版本隔离），
`/v1/messages/count_tokens` 亦可用。

> **Claude Code 提示「context assumed to be 200k tokens」（#484）**
>
> Claude Code 只认自己内置的模型名清单。给它一个清单之外的名字（`glm-5.2`、
> `cn:deepseek-v4.1-flash` 这类上游名），它会提示
> `Model "…" isn't recognized · context assumed to be 200k tokens · update Claude Code`，
> 并**按 200k 规划上下文**。这不是上游或网关把窗口砍到了 200k，而是客户端不敢往里
> 塞更多 —— 是客户端行为，网关无法改写。（`/v1/models` 里确实带 `context_length`，
> 取自上游模型目录，但那是 OpenAI 协议，走 `/v1/messages` 的 Claude Code 不读它。）
>
> 绕过办法：在「设置 → 模型映射」里**反向**加一条，让下游看到的是 Claude 认识的
> 名字，网关再换成真实模型：
>
> ```
> claude-sonnet-4-5-20250929  →  glm-5.2
> ```
>
> 然后把 Claude Code 的模型设成 `claude-sonnet-4-5-20250929`。这样客户端按内置清单里
> 该模型的窗口来规划，网关按映射表把请求换成 `glm-5.2` 发给账号池；请求日志的
> 「映射后模型」记的仍是真实模型，排查不受影响。
>
> 若映射后仍提示 200k，说明这个名字不在你装的 Claude Code 那版清单里 —— 换一个更
> 通用的名字（例如 `claude-sonnet-4-5`）或升级 Claude Code。

</details>

<details>
<summary><b>生图 / 改图 / 视频生成</b></summary>

先确认所选上游支持图片和视频生成。使用随包网关时，面板和网关都要更新。仅升级面板时，旧网关可能返回 404。以下模型名仅作示例，请替换为账号可用的模型。

媒体模型在 `/v1/models` 里单独带 `image_generation` / `video_generation` 标记，不要把它们当聊天模型调用。
模型中心 `/models` 也会显示「生图 / 视频」类型徽章、数量统计和类型筛选；聊天测试台只列出聊天模型。生图 / 视频模型取自腾讯配置目录的全量清单（与官方客户端同源；它们不出现在客户端的对话菜单里），生视频台默认选中官方的默认视频模型。腾讯没有下发某一类媒体模型时，才会用官方客户端随包 `product.json` 里的内置模型补上这一类，并在来源标注中注明；内置条目只解决“目录里看不到”，能否真正调用仍取决于账号权限和上游返回。

点徽章或二级导航进入 **生图台** `/image-studio` 与 **生视频台** `/video-studio`：选模型、写提示词，可选打开「提示词优化」（用任一聊天模型把描述改写得更出片，结果回填输入框可再手改），然后生成图片，或提交视频任务并自动轮询进度、完成后在线播放或下载。生图台不带参考图时列的是文生图模型，带上参考图后自动换成图生图模型（与官方客户端按目录标签分别选模型一致）。生视频台的输入图（首帧、尾帧、参考图）每一边需在 256 到 5760 像素之间，过小或过大的图会在上传时等比缩放并提示。两者都真实消耗积分，仅管理员可用。预览、播放与下载都由浏览器直连成品所在的存储，成品的字节不经过面板转发（面板只负责提交任务和查询进度）。

**离开页面再回来**。同一标签页内通过面板导航切页，正在生成的图片、已提交的视频和本次消耗的积分会保留。切换国内版和国际版后，返回原版本即可继续查看。视频取得任务号后，重新打开页面会继续查进度。直接刷新、关闭标签页或退出登录会结束当前内存会话，请等生成完成再刷新。

**取回视频链接**。任务完成后如果还没有可用的成品链接，页面会自动查询一次。仍未拿到时，稍后点击「重新获取链接」。这只会查询原任务，不会重新提交生成请求。超过保留期限的任务无法再取回。

**本机记录与下载**。有直链的图片和视频任务记录保存在当前浏览器，按面板路径、管理员和版本分开。直链约 12 小时后失效，请及时下载。内联图片和浏览器不允许存储时的结果只在当前标签页内保留。升级前的记录没有标明所属管理员，仍留在浏览器原位置，面板不会自动展示给当前用户。共用设备时请使用独立的浏览器用户配置，退出面板不会删除本机历史。

面板通过反向代理访问时，这两个台的写请求会校验来源：反代若改写了 `Host`，以浏览器的同源声明为准。使用不发送该声明的旧浏览器时，请让反代透传 `Host` 与 `X-Forwarded-Proto`，或把面板的公网来源填进 `WB_CORS_ORIGINS`，否则会提示「请求 Origin 与面板来源不一致」。

```bash
# 文生图
curl https://wb.example.com/v1/images/generations \
  -H "Authorization: Bearer wbk_xxxxxxxx" \
  -H "Content-Type: application/json" \
  -d '{"model":"cn:hunyuan-image-alpha","prompt":"一只猫"}'

# 图生图（JSON）
curl https://wb.example.com/v1/images/edits \
  -H "Authorization: Bearer wbk_xxxxxxxx" \
  -H "Content-Type: application/json" \
  -d '{"model":"cn:hunyuan-image-alpha-edit","prompt":"改成蓝色","image":["https://example.com/a.png"]}'

# 提交视频任务；wait=false 先拿 task_id
curl https://wb.example.com/v1/videos \
  -H "Authorization: Bearer wbk_xxxxxxxx" \
  -H "Content-Type: application/json" \
  -d '{"model":"cn:minimax-video-h3","prompt":"一只猫在草地上奔跑","seconds":4,"wait":false}'

# 查询 / 下载
curl https://wb.example.com/v1/videos/TASK_ID \
  -H "Authorization: Bearer wbk_xxxxxxxx"
curl -L https://wb.example.com/v1/videos/TASK_ID/content \
  -H "Authorization: Bearer wbk_xxxxxxxx" -o out.mp4
```

生成会消耗积分，实际用量取决于模型和参数，以回执中的 `usage.credit` 为准。视频任务与提交它的 API Key 绑定；清空请求日志后，旧任务会返回 `404 task_not_found`。

</details>

<details>
<summary><b>长会话的图片上下文预算</b></summary>

默认关闭。需要时，在运行管理端的 Python 环境安装 `python -m pip install --upgrade "Pillow>=13.0.0"` 并重启管理端。然后在「设置 → 系统更新 → 图片上下文预算」选择「自动」或「始终应用」并保存。

这个设置作用于所有密钥。启用后部分较早的截图会有损压缩，历史中从新到旧第 41 张起可能被文字占位。文字内容和远程图片链接保持不变。完整规则见[图片上下文预算](image-budget.md)。

</details>

<details>
<summary><b>可用模型</b></summary>

以「设置 → 可用模型」实时拉取结果为准，常见如下（上下文均为 131072）：

`glm-5.2` · `glm-5.1` · `glm-5v-turbo` · `kimi-k2.7` · `minimax-m3` · `hy3` · `hy3-preview`

</details>

---
