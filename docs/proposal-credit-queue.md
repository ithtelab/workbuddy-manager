# 提案：账号池「按额度排队」调度（issue #532）

日期：2026-12-22。状态：**设计稿，未实现**。

维护者在 issue #532 的结论：需求成立，但属于新的自动调度能力，不适合塞进当轮修复；
需要先定义「实时积分查询失败时不误停号、与手动停用/启用的优先级、并发任务互斥、
『全部见底』后的恢复条件」这套状态机，贸然实现容易把正常账号批量停用。本文只把
这些边界写下来，供后续实现照做，**不含代码改动**。

## 1. 需求回顾

多账号池现在的选号是上游 workbuddy2api 的加权随机 + 会话粘性，流量会摊到所有
启用的号上；用户实测认为多号同时高频使用更容易触发风控，希望改成「排队」：

- 任何时刻只有 N 个号在用（默认 2）；
- 在用号积分低于阈值（默认 100）时自动停用并启用下一个；
- 后台默认每 5 分钟一轮（可配）；
- 全部见底时不再启用新号，保留现有账号继续用；
- 停用走现有的「临时停用」状态位，签到与保活照常。

## 2. 为什么落在面板侧

上游选号是加权随机，没有「只开 N 个号」的概念；实时积分查询（直连腾讯）和停用
状态位接口都在面板。面板已有的积木可以直接复用：

| 需要的能力 | 已有实现 |
|---|---|
| 实时积分 | `server/services/credits.py::get_credits(force=True)` —— 60s TTL 缓存可绕过，**失败不写缓存**，返回 `(ok, credits, message, cached, age, expiries)` |
| 摘流量不停任务 | `wb2api.set_manual_disabled(uid, True, reason, base_url=…, api_key=…)` → 上游 `POST /admin/accounts/{uid}/disable`（`manual_disabled` 状态位；签到 / token 保活 / 旅行照常） |
| 账号池运行态 | `wb2api.get_status()` + `wb2api.merge_pool_status()`：每个号带 `manual_disabled` / `manual_reason` / `disabled` / `credits`（上游快照） |
| 面板自己写的状态位怎么认出来 | 先例：强制冷却在 `manual_reason` 里写固定前缀 `手动冷却（到期 …）`（`wb2api._MANUAL_COOLING_PREFIX`），前端账号页也按前缀判断 |
| 周期巡检 | `dailyplan` / `cooling` 的 `start_scheduler()` 模式，挂 `server/main.py` 的 lifespan |
| 设置存储 | `db.get_setting` / `db.set_setting`（`settings` 表，JSON） |
| 管理接口开关状态 | `GET /api/accounts/admin-api-status`、`wb2api.admin_enabled_in_config()` |

不选「上游网关侧」：网关读的是自己签到时的积分快照（滞后可达数小时），也没有
「停用若干号」的运维意图；`pool.credit_floor` 只能不用低分号、不会补号。

## 3. 谁算「在用」、谁算「候补」

**在用（活跃）**：本地未改名停用（没有 `.disabled` 后缀）、未过期 / 不需要重登、
在上游池里（`in_pool`）、`disabled != true`、`manual_disabled != true`。

**队列候补**：只认**队列自己停用**的号 —— `manual_disabled == true` 且
`manual_reason` 带队列前缀（见 §5.3）。以下账号队列**永不自动启用**、也不计入候补：

- 用户手动停用的（`manual_reason` 不带队列前缀，例如「面板手动停用」）；
- 强制冷却写的（`手动冷却（到期 …）`）；
- 上游系统禁用 `disabled == true`（要 `revive` 才回池，不属于队列权限）；
- 改名停用 `.disabled`（账号完全退出池，签到也停了，与队列「任务照常」的前提相反）；
- 过期、需重登（`needs_relogin`）、不在池里（`in_pool == false`）的号。

## 4. 配置与本地状态

全局设置，存 `settings` 表键 `credit_queue`，**默认关闭**：

| 字段 | 默认 | 范围 | 说明 |
|---|---|---|---|
| `enabled` | `false` | bool | 总开关 |
| `slots` | `2` | 1–50 | 每组同时在用上限 N |
| `threshold` | `100` | 0–1e6 整数 | 积分阈值：`积分 < threshold` 才算低分（等于不算） |
| `interval_minutes` | `5` | 1–1440 | 巡检间隔 |

- 校验口径同 `dailyplan.set_plan`：类型不对或越界直接 400；读库时逐项回退默认值，
  手工改坏不会把整个调度带崩。
- 队列运行态按分组存 `credit_queue_state:<group_id>`（默认分组 id 为 0）：
  - `managed`：队列停用的 uid → `{credits_at_disable, disabled_at}`；
  - `exempt`：人工豁免的 uid（§5.4）；
  - `last_round`：最近一轮的时间、在用数、查询失败数、停用/启用清单、跳过或暂停原因；
  - `paused_reason`：如 `no_route`（上游未开启管理接口）。
- 每个「配置了本地账号目录」的分组独立跑（与 `dailyplan._task_groups()` 同一过滤），
  N 是**每组**的在用上限；写请求用 `upstreamsvc.forward_api_key(group)` 与该分组的
  `base_url`。

## 5. 每轮状态机

先决条件不满足时**整轮跳过，不做任何写操作**，只在 `last_round` 里记跳过原因：

1. 开关关闭；
2. 上一轮还没跑完（`threading.Lock` 非阻塞获取，同 `dbmaintenance._run_guard`，不排队）；
3. `taskrun.status()['running']` 为真（签到 / 领奖 / 做任务的脚本正在动账号目录）；
4. `updater.is_running()` 为真（更新中不碰上游，同 `cooling._loop`）；
5. `get_status()` 不 `connected`（不知道池里状态就不动手）。

### 5.1 取状态与查分

- 先 `/status` 拿每个号的 `manual_disabled` / `manual_reason` / `disabled`，算出活跃集合
  与候补集合。
- 对**活跃号**逐个 `credits.get_credits(auth, force=True)` 查实时积分（失败不缓存，
  下一轮自然重试）；查到的同时照常记积分流水（`record` 保持默认 True）。
- **候补号不预先全查**：按本地上次快照积分从高到低排队，用到哪个查哪个（启用前
  必须再 `force=True` 查一次），避免每轮把所有号都打一遍腾讯。

### 5.2 本轮规则（按顺序执行，直到没有状态变化）

所有排序都只对「本轮查分成功」的号生效；**查分失败的号不参与排序、不停不启**。
积分相同的平手按账号列表顺序（稳定、可复现，不用随机）。

1. **收拢（在用 > N）**：按积分从低到高停用多余的活跃号（带队列前缀、记入 `managed`），
   直到剩 N 个。这是首次开启开关、或用户手动启用了队列停用号之后把池子拉回 N 的路径；
   `exempt` 豁免号和查分失败的号不选，因此可能暂时多于 N 个 —— 宁可多，不可错停。
2. **补足（在用 < N）**：从候补里按快照积分从高到低逐个实时查分，**`ok` 且
   `credits >= threshold`** 才启用（`set_manual_disabled(uid, False)`），直到 N 个
   或候补耗尽 / 全部查分失败 / 全部低于阈值。低于阈值的候补只跳过，不启用。
3. **轮换（低分活跃号）**：对低分活跃号按积分升序处理：
   - 在用数 > 1 → 停用该号（写队列前缀、记入 `managed`），随后回到规则 2 补足；
   - 在用数 == 1 → **保留**（这就是「全部见底时保留现有账号继续用」，见 §5.5）。
4. 规则 2、3 可交替触发（停一个 → 补一个），一轮内收敛；每停一个都必须立刻能回到
   规则 2。**活跃数永不清零**是硬约束。

### 5.3 识别「自己停的号」：`manual_reason` 固定前缀

上游把 disable 的 `reason` 原样回显在 `/status` 的 `manual_reason`，`enable` 会清掉它。
沿用强制冷却的手法，队列写的前缀固定为：

```text
额度排队：积分 42 < 阈值 100
```

- 只有 `manual_disabled == true` 且 `manual_reason` 以 `额度排队` 开头的号，才被认定为
  「队列候补」，才允许被队列自动启用；
- 前缀是常量（如 `_CREDIT_QUEUE_PREFIX = '额度排队'`），reason 写短句（上游字段长度
  上限未确认，别塞长文案）；
- 前端账号页可据此给一个状态说明（参考现有 `manual_reason.startsWith('手动冷却')`），
  但操作按钮照常可用 —— 用户看得到、管得着。

### 5.4 与手动停用 / 启用的优先级

**用户的手动操作永远优先，队列只收拾自己留下的状态位：**

- **手动停用 > 队列**：用户停用了活跃号 → 下一轮它直接不算在用；它的 `manual_reason`
  不带队列前缀，队列不会自动把它启用回来。队列只按 §5.2 从 `managed` 候补里补足。
- **手动启用 > 队列**：用户把某个队列停用的号点了「启用」→ 下一轮发现它在用、
  但不在「队列刚停用」的形态（`manual_disabled == false`）→ 从 `managed` 移除并写入
  `exempt`（人工豁免）。豁免号计入在用数（占 N 的名额），但**不再被队列自动停用**。
  豁免的清除时机：① 用户再次手动停用该号；② 用户保存「按额度排队」设置（重新接管）；
  ③ 队列开关关闭再打开（清空全部状态重来）。
- 用户停用队列候补（把 `manual_reason` 改写成别的）→ 它离开候补，队列不碰。
- 队列只写/清 `manual_disabled` 这一位，**从不调 `revive`**，也不碰改名停用。

### 5.5 查分失败：绝不误停、绝不误启

- `get_credits` 返回 `ok=False`、`credits is None` 或抛异常 → 该号本轮是「未知」：
  - 活跃未知号：**不停用**（哪怕上次快照很低）；
  - 候补未知号：**不启用**，跳过，下一轮重试；
  - 不改 `managed` / `exempt`。
- `/status` 不通、uid 不在池里、`in_pool == false` → 跳过该号，不碰。
- 阈值只拿 `ok == True` 的数值判；`credits == threshold` 不算低分。
- 单个号写失败（`error` / `not_found`）只记 `last_round`，继续下一个；出现
  `no_route`（上游未开 `admin.enabled`）→ **整轮中止**并记 `paused_reason='no_route'`。
- **绝不回退改名**：「临时停用」路由在 `no_route` 时会回退成加 `.disabled` 后缀，
  队列调度**不能**这么做 —— 改名会让账号退出账号池、签到与保活一起停掉，正好毁掉
  队列的前提。改为在界面上提示去「设置 → 账号管理接口」开启 `admin.enabled` 并重启
  上游；开关打开后的下一轮自动恢复（重新探测不再 `no_route` 即清 `paused_reason`）。

### 5.6 「全部见底」与恢复条件

全部账号（活跃 + 候补）都低于阈值时：停号到只剩 **1 个**在用为止，此后不再停、
也不再启用低分候补；保留的这个号继续服务直到积分真的耗尽（上游自己会冷却 / 取号）。
恢复是自动的，不需要人工清状态：

| 触发 | 下一轮的结果 |
|---|---|
| 候补号签到（上游 9/21 点）、活跃上报、猫猫旅行或充值让积分回到 ≥ 阈值 | 规则 2 补足，直到 N |
| 被保留的最后 1 个低分号回到 ≥ 阈值 | 不再算低分，保留原样 |
| 用户手动启用某个队列停用的号 | 人工豁免（§5.4），计入在用 |
| 队列因 `no_route` 暂停后，用户开启上游管理接口并重启 | 探测到可写，清 `paused_reason` 恢复 |
| 用户保存设置 / 重新打开开关 | 清空 `exempt`，重新收拢 |

### 5.7 并发互斥与写入顺序

- 面板是单进程单事件循环（见 `docs/development.md`），调度器是一个 asyncio task，
  轮次间用非阻塞锁防重入；拿不到锁直接跳过本轮，不堆积。
- 与 `taskrun`（脚本任务）、`updater`（更新）互斥见 §5 先决条件；与用户在界面上的
  停用/启用操作不做全局锁，改为**写前复核**：每次 disable / enable 之前，用刚拿到的
  `/status` 复核该号仍是预期形态（`manual_disabled` / `manual_reason` 没变），变了就
  放弃该号、下一轮再说。竞态窗口很小，且下一轮会把状态收敛回来。
- 多分组：各组独立状态、各自串行；一个组出错不影响其它组。
- 未来若支持多 worker 部署，`threading.Lock` 不够，需要在 `settings` 表加租约
  （owner + 过期时间）；当前单进程不需要。

### 5.8 观测与接口

- 每轮结果写 `last_round` 并 `logger.info`；不打 toast。
- 路由（权限与 `daily-plan` 对齐：读 `current_user`，写 `require_admin`）：
  - `GET  /api/accounts/credit-queue` —— 配置 + 各分组 `last_round`；
  - `PUT  /api/accounts/credit-queue` —— 保存并校验（写审计日志）；
  - `POST /api/accounts/credit-queue/run` —— 立即跑一轮（手动验证用）；
  - `POST /api/accounts/credit-queue/restore` —— 一次性启用所有队列停用号并清状态
    （**显式动作**，不是关开关的副作用）。
- 界面：放「任务」页（`web/app/(main)/tasks/page.tsx`，每日任务 / 令牌刷新计划等「到点
  自动跑的东西」都在这里）新增一张卡片，或设置页同一组字段；说明文案写清：依赖上游
  账号管理接口、查分失败不会停号、全部见底至少保留 1 个、关闭开关不会自动恢复已停用
  的号。

## 6. 实现时要钉住的测试

用 mock 的 `wb2api.get_status` / `credits.get_credits` / `wb2api.set_manual_disabled`
覆盖：

1. 查分失败（`ok=False` / `credits=None` / 抛异常）的活跃号**不被停用**；
2. 查分失败的候补号**不被启用**；
3. 全部低于阈值：只停到剩 1 个，之后不再停、不启用低分候补；
4. 手动停用的号（非队列 reason）永不被自动启用；
5. 用户手动启用队列停用号 → 进 `exempt`，不再被停用；
6. 保存设置后 `exempt` 清空、重新收拢；
7. `no_route` → 整轮中止、不回退改名、不写 `managed`；
8. `taskrun` 在跑 / `updater` 在跑 / 上游未连接 → 整轮跳过；
9. 首次开启收拢：6 个在用、N=2 → 保留积分最高的 2 个，其余 4 个带前缀停用；
10. 轮换：在用 2 个中 1 个跌破阈值、候补有 ≥ 阈值的号 → 停 1 补 1，总数不变；
11. `credits == threshold` 不算低分；
12. 候补按快照积分从高到低查，低分候补被跳过且不启用；
13. 系统禁用号 / 改名停用号 / 过期号既不计入在用也不进候补；
14. 多分组各自独立计 N。

## 7. 非目标

- 不改上游选号算法：池内仍是加权随机 + 粘性，只是池子被缩到 N 个；
- 不自动 `revive` 系统禁用号、不碰改名停用号；
- 不改签到 / 保活 / 冷却 / 强制冷却；
- 不改账号拖拽顺序 `accountorder`（那是展示顺序，不参与选号）。

## 8. 待维护者拍板的点

1. 关掉开关时是否自动恢复队列停用的号？（本文默认：**不自动**，只提供显式「恢复」按钮，
   避免关个开关把一堆低分号瞬间放回池里）
2. 「低分号还有别的活跃号作伴、但没有健康候补」时是否立刻停用？（本文默认：**停用**，
   至少保留 1 个；另一种口味是「补得上才停」）
3. 阈值只看总积分，还是要参考「快过期积分」？国内版 / 国际版是否各自一个阈值？
4. 设置是全局一套，还是按分组各一套？
5. 打开开关时是否要求上游已启用账号管理接口（提前拦）？还是运行时遇 `no_route`
   再暂停并提示？

## 9. 实现前的可用绕法（不变）

现在的「面板临时停用 + 外部脚本每 5 分钟查分调接口」仍然可用，队列落地前不需要动它：
`GET /api/accounts/{filename}/credits?force=true`（实时积分）、
`POST /api/accounts/{filename}/disabled`（`{disabled: true|false}` 走状态位）、
`GET /api/accounts`（列表含 `manual_disabled` / `manual_reason` / `credits`）。
