"""SQLite 存储层：密钥、日志、用量、IP 规则与全局设置。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

from . import config
from .logsafe import has_credentials, redact_log_error, redact_log_text

logger = logging.getLogger('workbuddy.db')

_lock = threading.RLock()
_usage_lock = threading.RLock()
_conn: sqlite3.Connection | None = None


def day_of(ts: int | float | None = None) -> str:
    """把时间戳换算成「哪一天」，全库统一用本地时区。

    必须统一口径：写入用量（bump_usage）与回填用量（backfill_usage_from_logs）
    过去一个用本地日期、一个用 UTC 日期，在 UTC+8 机器上凌晨 00:00-08:00 的调用
    会被算进两个不同的 day，导致回填把同一次调用重复计数。
    展示层（stats.py 的 today/_since）也用本地日期，故此处一律取本地。
    """
    t = time.time() if ts is None else float(ts)
    return time.strftime('%Y-%m-%d', time.localtime(t))


def day_sql(column: str = 'ts') -> str:
    """在 SQL 里按本地时区取日期的表达式（与 day_of 口径一致）。

    注意 SQLite 的 date(ts,'unixepoch') 是 UTC，不能直接用它——那正是
    之前造成口径不一致的原因。这里用 'unixepoch','localtime' 两个修饰符。

    **当心索引失效**：这个表达式把 `ts` 包在函数里，SQLite 无法再走 `ts` 上的
    索引（查询计划会退化成 SCAN，即全表扫描）。实测 5 万行时一次过滤要 13.8ms，
    而改成范围条件只要 6.0ms，且数据越多差距越大。

    所以：**只按天过滤**（`day >= X` / `day = X`）的场景请改用
    `day_start_ts()` 把它换算成时间戳范围（见那里的说明）；只有确实要**按天
    分组聚合**（GROUP BY 日期）时才用它——那种场景没法避免表达式。
    """
    return f"strftime('%Y-%m-%d', {column}, 'unixepoch', 'localtime')"


def hour_of(ts: float | None = None) -> int:
    """本地小时（0-23）。与 day_of 同一口径：**本地时区**，不是 UTC。"""
    t = time.time() if ts is None else float(ts)
    return int(time.strftime('%H', time.localtime(t)))


def hour_sql(column: str = 'ts') -> str:
    """在 SQL 里按本地小时分桶（'2026-09-29 09'）——「今日」按小时聚合用。

    与 day_sql 同样的注意事项：表达式包住列就没法走索引，所以过滤条件仍应写成
    `ts >= ?`（用 day_start_ts / hour_start_ts 换算），只有 GROUP BY 才用它。
    """
    return f"strftime('%Y-%m-%d %H', {column}, 'unixepoch', 'localtime')"


def hour_start_ts(day: str | None = None, hour: int = 0) -> int:
    """某天某小时（本地时区）的**起点时间戳**。day 为 None 时取今天。"""
    d = day or day_of()
    y, m, dd = (int(x) for x in d.split('-'))
    return int(time.mktime((y, m, dd, max(0, min(23, int(hour))), 0, 0, 0, 0, -1)))


def day_start_ts(day: str | None = None) -> int:
    """某一天（本地时区）的**零点时间戳**；day 为 None 时取今天。

    为什么需要它：`day_sql(ts) >= '2026-09-15'` 这种写法会把 `ts` 包在函数里，
    导致 `ts` 上的索引失效、退化成全表扫描。而「本地日期 >= X」与
    「ts >= X 当地零点」在语义上**完全等价**（两者都是「本地日期不早于 X」），
    换成后者就能走索引。

    ## 等价性的边界（已逐行验证，不要凭直觉改）

    两种写法都只有**下界**、没有上界 —— 也就是说未来的时间戳两边都算进来。
    `day_sql` 的写法看起来像「日期字符串比较」，但因为它同样没有上界，所以
    「本地日期 == 明天」的行在两种口径下都被包含。这一点用边界样本
    （当天零点前后一秒、次日零点）逐行比对过，结果完全一致。

    ## 时区

    用 `time.mktime(time.strptime(...))` 按**本地时区**解释 —— 与 `day_sql` 的
    `'localtime'` 修饰符同口径。两者都跟随本机时区，所以部署到不同时区的机器上
    仍然一致（这也是当初统一到本地时区的原因，见 `day_of` 的说明）。
    """
    if day is None:
        day = day_of()
    return int(time.mktime(time.strptime(day, '%Y-%m-%d')))


SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  name          TEXT    NOT NULL,
  key_hash      TEXT    NOT NULL,
  prefix        TEXT    NOT NULL,
  enabled       INTEGER NOT NULL DEFAULT 1,
  expires_at    INTEGER,
  max_ips       INTEGER NOT NULL DEFAULT 0,
  ip_allowlist  TEXT    NOT NULL DEFAULT '[]',
  models        TEXT    NOT NULL DEFAULT '[]',
  -- 版本归属（cn / global / 空 = 不限制）：这把密钥只能调用该版本的模型。
  -- 空值是**历史密钥**的存量形态（本列引入前创建的），保持其原有行为不变，
  -- 界面上单独标注以便管理员补填。新建密钥一律要选一个版本。
  realm         TEXT    NOT NULL DEFAULT '',
  quota         INTEGER NOT NULL DEFAULT 0,
  used_tokens   INTEGER NOT NULL DEFAULT 0,
  -- 积分额度与已用量（issue #27）：与 token 限额**各自独立**，0 = 不限。
  -- 两者可以同时设，任一超限即拒绝；用 REAL 是因为上游 credit 是小数
  -- （如 0.05 表示一次调用的倍率扣费）。
  quota_credit  REAL    NOT NULL DEFAULT 0,
  used_credit   REAL    NOT NULL DEFAULT 0,
  -- 未结算视频任务占用的 token 预留下限（每槽 1 token）。只参与 validate，
  -- 不计入 used_tokens；任务终态时释放，避免重置用量后出现负数。
  reserved_video_tokens INTEGER NOT NULL DEFAULT 0,
  -- 每分钟请求数上限。0 沿用部署的 WB_GATEWAY_RATE_PER_MIN。
  rpm_limit         INTEGER NOT NULL DEFAULT 0,
  -- 每日 token 限额：0 = 不限。与总额度 quota 各自独立，任一超限即拒绝。
  -- daily_used_tokens 只记 daily_used_day 那一天（本地日期，与 usage_daily 同口径）；
  -- 日期一变即视为 0，不需要定时任务去清零。
  daily_quota       INTEGER NOT NULL DEFAULT 0,
  daily_used_tokens INTEGER NOT NULL DEFAULT 0,
  daily_used_day    TEXT    NOT NULL DEFAULT '',
  created_at    INTEGER NOT NULL,
  last_used_at  INTEGER,
  -- 密钥明文（供管理员在密钥页再次查看 / 复制）。
  --
  -- 为什么密钥也存一份明文
  -- ----------------------
  -- 网关校验走的是 `key_hash`（明文永不参与比对），这一列**只为「再看一眼」**：
  -- 用户把密钥发给同事后自己手上没有，只能删掉重建 —— 而重建会让所有客户端
  -- 配置同时失效。这与 `red_packet_shares.token` 是同一个取舍（那里是因为
  -- 领取者抽奖时才需要明文），理由一致：面板刻意保持窄依赖，不自己写加密
  -- （自造的加密比明文更危险 —— 会让人以为它是安全的）。
  --
  -- 代价必须说清：**能读到这份库文件 = 能拿到全部密钥**（原先只有哈希）。
  -- 缓解：这一列只经 `POST /api/keys/{id}/reveal` 输出，那条接口要求会话管理员、
  -- 每次都写审计日志；列表接口（只读账号也能调）永远不带它。
  -- 存量密钥这一列为空（本列引入前建的），界面上会明确说明「无法取回」。
  key_plain     TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_keys_prefix ON api_keys(prefix);
-- 注意：`key_hash` 的**唯一索引不在这里建**，而在 `_migrate()` 里（先清存量重复
-- 再建）。写进 SCHEMA 会让「升级前就有重复 hash 的库」在建索引这一步抛错、
-- 进而起不来 —— 而那种重复恰恰是最需要启动起来处理的情形。

CREATE TABLE IF NOT EXISTS api_key_ips (
  key_id     INTEGER NOT NULL,
  ip         TEXT    NOT NULL,
  first_seen INTEGER NOT NULL,
  PRIMARY KEY (key_id, ip)
);

CREATE TABLE IF NOT EXISTS request_logs (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  ts                INTEGER NOT NULL,
  key_id            INTEGER,
  ip                TEXT,
  model             TEXT,
  mapped_model      TEXT,
  status            INTEGER DEFAULT 0,
  prompt_tokens     INTEGER DEFAULT 0,
  completion_tokens INTEGER DEFAULT 0,
  latency_ms        INTEGER DEFAULT 0,
  -- 首字延迟（time-to-first-token，毫秒）：仅流式请求有意义。
  -- 与 latency_ms 不同——后者含模型生成全部内容的耗时，回答越长越大，
  -- 无法反映上游响应速度；首字延迟才是「上游多久开始回话」。
  -- NULL = 未采集到（非流式请求，或该版本之前的历史记录）。
  first_token_ms    INTEGER,
  -- 首帧延迟（毫秒）：上游第一个**带负载的 `data:` 帧**到达时刻，不区分
  -- role/推理/正文。保活注释帧（`: keepalive`）与 `data: [DONE]` 都不算 ——
  -- 把保活算进来会让这个数字退化成建连延迟（见 gateway._has_data_frame）。
  -- 与 first_token_ms 的区别：后者要等到首个含正文或推理的 delta，max 档下
  -- 推理阶段很长时两者能差上百秒。对齐上游 TTFB、判断「排队/建连」快慢要看
  -- 这一列。NULL = 未采集（非流式、只有保活与 [DONE] 的空流，或本列上线前的
  -- 历史记录）。
  first_frame_ms    INTEGER,
  ua                TEXT,
  error             TEXT,
  stream            INTEGER DEFAULT 0,
  -- 本次调用的真实扣费（来自上游 usage.credit）；NULL = 上游未返回，不等于 0
  credit            REAL,
  -- 按模型价目估算的费用（元，issue #380）。NULL = 模型未收录价目，
  -- 或该行写入时价目表里还没有这个模型 —— 界面显示「—」，不显示 0。
  cost              REAL,
  -- 版本（cn / global）：由请求的模型名前缀判定（上游的路由协议）。
  -- 为什么必须存：界面按版本切换时，日志与统计要跟着切；不存就无法回溯过滤。
  -- NULL = 该字段上线前的历史记录（或模型名无前缀）——按 cn 归类，见 realm_of_model。
  realm             TEXT,
  -- 请求时密钥所绑定的分组。0 表示默认组，NULL 表示旧记录没有快照。
  account_upstream_id INTEGER,
  -- 客户端渠道（issue #233）：由 User-Agent 归类（codex / vscode / cli / web …）。
  -- 用来回答「哪类客户端在把账号打进 429」，网关行为本身不因它改变。
  channel           TEXT,
  -- 数据面协议：chat / responses / anthropic / image / video。
  -- 老记录为 NULL，读取时按 chat 兼容；媒体端点不能混进对话统计里。
  protocol          TEXT NOT NULL DEFAULT 'chat',
  -- 异步视频任务号：同把密钥下唯一，用于把提交、轮询与下载合成一条逻辑记录。
  task_id           TEXT,
  -- 视频任务最近状态（queued / in_progress / completed / failed）。
  task_status       TEXT,
  -- 视频任务是否已终态处理：0=已提交但未出片，1=已补记/终态。
  -- 非视频记录恒为 1；用量回填只统计已结算视频，避免轮询把请求数反复放大。
  settled           INTEGER NOT NULL DEFAULT 1,
  -- 提交时原子创建的占槽凭据，以及当时绑定的上游快照。后台对账必须回到
  -- 原上游，不能因为管理员后来改绑密钥而查询另一个账号池。
  reservation_id    TEXT,
  video_upstream_id INTEGER,
  -- 后台对账轮转标记：每次被取走查询后写入当前时间，按最久未对账优先，
  -- 避免最早的一批 pending 任务长期占住每轮配额，饿死后面已完成的任务。
  video_checked_at  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_logs_ts ON request_logs(ts);

-- 视频提交占槽：task_id 要等上游回执才知道，因此先在事务里占一个槽。
-- 未结算请求日志与未结算占槽一起计数，BEGIN IMMEDIATE 防并发绕过。
CREATE TABLE IF NOT EXISTS video_task_reservations (
  id            TEXT PRIMARY KEY,
  key_id        INTEGER NOT NULL,
  ts            INTEGER NOT NULL,
  ip            TEXT,
  model         TEXT,
  mapped_model  TEXT,
  ua            TEXT,
  upstream_id   INTEGER,
  task_id       TEXT,
  task_status   TEXT,
  error         TEXT,
  settled       INTEGER NOT NULL DEFAULT 0,
  submit_deadline INTEGER,
  token_released INTEGER NOT NULL DEFAULT 0,
  checked_at    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_video_reservations_pending
ON video_task_reservations(key_id, settled, ts);

-- 一条上游日志只能回填一个请求；消费记录独立于日志行保留，手动清空请求日志
-- 或重启采集器后也不能把同一事件重新分配给邻近请求。
CREATE TABLE IF NOT EXISTS request_account_matches (
  event_id       TEXT PRIMARY KEY,
  request_log_id INTEGER NOT NULL UNIQUE,
  ts             INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_account_matches_ts ON request_account_matches(ts);

CREATE TABLE IF NOT EXISTS usage_daily (
  day               TEXT    NOT NULL,
  key_id            INTEGER NOT NULL,
  model             TEXT    NOT NULL,
  requests          INTEGER NOT NULL DEFAULT 0,
  prompt_tokens     INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  -- 当日实际扣费合计（来自上游 usage.credit；上游未返回时不计入）
  credit            REAL    NOT NULL DEFAULT 0,
  -- 输入侧缓存命中 / 未命中的 token 合计（issue #380）。
  -- 为什么统计表也要存：费用 = 命中×命中价 + 未命中×未命中价 + 输出×输出价，
  -- 而命中价与未命中价差约 50 倍，只有 prompt_tokens 一个数算不出费用。
  -- 上游没给这两个字段时保持 0（「未采集」），与「命中 0」在费用上同价，
  -- 差异由请求日志那三列如实保留。
  cache_hit_tokens  INTEGER NOT NULL DEFAULT 0,
  cache_miss_tokens INTEGER NOT NULL DEFAULT 0,
  -- 按模型价目估算的费用（元，issue #380）。
  -- **可空**：NULL = 该行没有可用的价目（模型未收录 / 本列上线前的历史行），
  -- 界面显示「—」而不是 0 —— 与 credit 那条「NULL 不等于 0」同一个道理。
  -- 值在写入时算好（当时的价目、当时的峰谷），所以事后调价不会改动历史账。
  cost              REAL,
  -- 版本（cn / global）；NULL 归 cn。主键含它，使两个版本的同名模型分开累计。
  realm             TEXT    NOT NULL DEFAULT 'cn',
  PRIMARY KEY (day, key_id, model, realm)
);

-- 按小时的用量累计：给「今日」趋势图用（粒度随范围走，见 stats 页）。
-- 为什么不直接查下面那张业务无关的请求日志：日志会被保留期裁剪、也能被用户
-- 手动清空（「日志」页有清除入口），而页头卡片来自 usage_daily —— 两处一旦
-- 不同源，清完日志就会出现「卡片 338、图上一片空」的自相矛盾。
-- 所以小时维度**与 usage_daily 同一写入路径、同一口径**，只是多一个 hour 列。
CREATE TABLE IF NOT EXISTS usage_hourly (
  day               TEXT    NOT NULL,
  hour              INTEGER NOT NULL,
  key_id            INTEGER NOT NULL,
  model             TEXT    NOT NULL,
  requests          INTEGER NOT NULL DEFAULT 0,
  prompt_tokens     INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  credit            REAL    NOT NULL DEFAULT 0,
  -- 与 usage_daily 同名的三列（issue #380）。小时维度也必须存费用：
  -- 峰谷价按时段分档，只有按小时的行才能算准，按天聚合后再算会把午休与
  -- 夜间的空闲价摊成高峰价。
  cache_hit_tokens  INTEGER NOT NULL DEFAULT 0,
  cache_miss_tokens INTEGER NOT NULL DEFAULT 0,
  cost              REAL,
  realm             TEXT    NOT NULL DEFAULT 'cn',
  PRIMARY KEY (day, hour, key_id, model, realm)
);
CREATE INDEX IF NOT EXISTS idx_usage_hourly_day ON usage_hourly(day);

-- 管理端审计日志：登录、改密码、增删用户、改安全配置等敏感操作留痕。
-- 为什么单独一张表：这些操作不产生请求日志（那是网关的），出了事无从追溯。
CREATE TABLE IF NOT EXISTS audit_logs (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  ts       INTEGER NOT NULL,
  actor    TEXT NOT NULL DEFAULT '',   -- 操作者用户名（anonymous = 未认证）
  action   TEXT NOT NULL DEFAULT '',   -- login / update_user / delete_user ...
  target   TEXT NOT NULL DEFAULT '',   -- 被操作对象（如被改的用户名）
  detail   TEXT NOT NULL DEFAULT '',
  ip       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_logs(ts);

CREATE TABLE IF NOT EXISTS ip_rules (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  kind       TEXT    NOT NULL,
  cidr       TEXT    NOT NULL,
  note       TEXT    NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS ip_access_logs (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  ts      INTEGER NOT NULL,
  ip      TEXT,
  path    TEXT,
  blocked INTEGER NOT NULL DEFAULT 0,
  ua      TEXT
);
CREATE INDEX IF NOT EXISTS idx_ip_logs_ts ON ip_access_logs(ts);

CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value TEXT
);

-- 账号备注（issue #67）：给账号起个「人记得住」的名字。
--
-- 为什么本端存而不是写进账号文件：账号文件是**上游的**文件（它按自己 schema 读写，
-- 也会原子回写），往里塞自定义字段既可能被上游覆盖，也超出它的 schema。备注是
-- 「我们这边怎么看这些号」，按 uid 关联即可——uid 是账号的稳定标识，改文件名
-- （临时停用）或重新启用都不变，所以备注不会因为用户点了停用就丢。
CREATE TABLE IF NOT EXISTS account_notes (
  uid        TEXT PRIMARY KEY,
  note       TEXT NOT NULL,
  updated_at INTEGER NOT NULL
);

-- 本面板实际记录的添加时间；旧账号没有可靠历史时间，不用令牌文件 mtime 冒充。
CREATE TABLE IF NOT EXISTS account_additions (
  scope TEXT NOT NULL,
  uid TEXT NOT NULL,
  added_at REAL NOT NULL,
  PRIMARY KEY (scope, uid)
);

-- 签到 / 保活结果记录。上游只在失败时打日志、成功静默，
-- 因此本表用于留下我们自己触发的签到结果，便于事后追溯。
CREATE TABLE IF NOT EXISTS checkin_logs (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  ts       INTEGER NOT NULL,
  uid      TEXT,
  nickname TEXT,
  source   TEXT NOT NULL DEFAULT 'manual',
  kind     TEXT NOT NULL DEFAULT 'checkin',
  success  INTEGER NOT NULL DEFAULT 0,
  code     INTEGER,
  message  TEXT,
  scope    TEXT NOT NULL DEFAULT '',
  realm    TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_checkin_ts ON checkin_logs(ts);

-- 上游自动任务日志（旅行 / 活跃上报 / 签到 / 保活）的结构化留痕。
-- 上游把这些结果打在容器日志里，容器重建（更新上游）后日志就没了，
-- 所以采集器解析后落到本表长期保留。dedup_key 由「容器日志时间戳 + 行内容」
-- 生成，重复采集同一条日志时用 INSERT OR IGNORE 天然去重。
CREATE TABLE IF NOT EXISTS task_logs (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  ts        INTEGER NOT NULL,
  uid       TEXT,
  kind      TEXT NOT NULL,
  level     TEXT NOT NULL DEFAULT 'ok',
  credits   INTEGER NOT NULL DEFAULT 0,
  message   TEXT,
  dedup_key TEXT NOT NULL UNIQUE,
  scope     TEXT NOT NULL DEFAULT '',
  realm     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_task_logs_ts ON task_logs(ts);

-- 管理面**作用域化 API Token**（见 docs/api-tokens.md）。
--
-- 与 api_keys（数据面网关密钥）是**两套东西**：api_keys 只授权模型调用，
-- 与后台权限无关；本表授权的是管理面 /api/*，所以要求更严：
--   · 明文形如 wbt_<base64url>，**库中只存 SHA-256 哈希**，明文仅在创建时返回一次；
--   · prefix 用于定位（先按前缀取候选行，再常量时间比哈希），避免全表扫描；
--   · scope 决定角色（readonly → viewer，admin → admin）；
--   · 可吊销（enabled）与可过期（expires_at），鉴权时逐次校验、即时生效。
--
-- 历史教训：2026-09-14 的事故源于 users.json 里一个直接授予 admin 的
-- X-API-Key 数组。本表的形态与它**刻意不同**：在数据库而非配置文件、
-- 只存哈希、有 scope、可吊销、全程审计。
CREATE TABLE IF NOT EXISTS api_tokens (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  name         TEXT    NOT NULL,
  token_hash   TEXT    NOT NULL,
  prefix       TEXT    NOT NULL,
  scope        TEXT    NOT NULL,
  enabled      INTEGER NOT NULL DEFAULT 1,
  expires_at   INTEGER,
  created_at   INTEGER NOT NULL,
  created_by   TEXT    NOT NULL DEFAULT '',
  last_used_at INTEGER,
  last_used_ip TEXT
);
CREATE INDEX IF NOT EXISTS idx_tokens_prefix ON api_tokens(prefix);

-- 红包：一次创建 N 个密钥，额度按拼手气或均分分配（见 server/redpacket.py）。
--
-- 为什么只记「这批是怎么来的」，不重复存密钥信息：密钥本体（配额、用量、
-- 启停、过期）都在 api_keys 里，这里只用 key_id 指向它。同一件事存两份，
-- 迟早会出现「红包说额度 100、密钥实际是 80」的不一致。
CREATE TABLE IF NOT EXISTS red_packets (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  title         TEXT    NOT NULL DEFAULT '',
  -- 额度类别：credit（限制真实扣费）/ token（限制 token 数）。两者口径不同，
  -- 见 redpacket.py 模块头。
  quota_kind    TEXT    NOT NULL,
  total_amount  REAL    NOT NULL,
  shares        INTEGER NOT NULL,
  -- 分配方式：lucky（拼手气）/ even（均分）
  mode          TEXT    NOT NULL,
  -- 抽奖码（分享链接用）。高熵随机串，**没有它就拿不到红包里的密钥**，
  -- 所以它本身就是凭据 —— 界面上只展示给管理员，不写进日志。
  code          TEXT,
  -- 这批密钥限定的模型（JSON 数组）。
  --
  -- **token 红包必须非空，积分红包必须为空**（见 redpacket.validate）：
  -- 积分是「钱」（按真实扣费算，任何模型都能用），token 是「量」（与模型强
  -- 相关——同一段上下文在不同模型下的 token 数、输出长度、上下文窗口都不同，
  -- 不限定的话「10 万 token」这个说法就是浮动的）。记下来是为了在详情页
  -- 能回答「这个红包当初限的是哪几个模型」——密钥本身也有这份白名单，
  -- 但红包视角下看更直接。
  models        TEXT    NOT NULL DEFAULT '[]',
  created_by    TEXT    NOT NULL DEFAULT '',
  created_at    INTEGER NOT NULL,
  -- 这批密钥的失效时刻。默认 7 天（发出去的东西收不回，给个期限让它们自动清理）。
  expires_at    INTEGER NOT NULL
);

-- 每一份红包 = 一个密钥。amount 是这一份分到的额度，各份之和
-- **精确等于** red_packets.total_amount（浮点余数由 split_amount 兜底到最后一份）。
--
-- 为什么存明文 token（而 api_keys 里只存哈希）
-- -------------------------------------------
-- 密钥通常在创建时返回一次明文、之后只留哈希——但红包要**过一段时间**才由
-- 领取者抽走，抽的那一刻必须把明文给他。两个选择：
--   a) 抽奖时现场生成密钥（那就不能同时支持「管理员直接把 key 发出去」）；
--   b) 创建时把明文存下来，抽奖时取出来。
-- 这里选了 b，因为一个红包要能**同时**支持两种分发（管理员自己发 / 分享链接）。
--
-- 代价说清楚：库被读走 = 这批红包的密钥泄露。缓解措施是它们的**寿命短**
-- （默认 7 天）且**额度有限**（红包的本质就是小额分发）；而库里本来就有
-- 同等敏感的东西。真要更严，得引入加密依赖——但项目刻意保持窄依赖
-- （只有 fastapi/uvicorn/httpx/pydantic），自己写加密比明文更危险
-- （会让人以为它是安全的）。
CREATE TABLE IF NOT EXISTS red_packet_shares (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  packet_id INTEGER NOT NULL,
  key_id    INTEGER NOT NULL,
  amount    REAL    NOT NULL,
  -- 密钥明文。抽奖时原样返回给领取者；管理员自己发时也不用再查别处。
  token     TEXT    NOT NULL DEFAULT '',
  -- 领取者 IP 与时刻。NULL = 还没人抽到这一份。
  -- **每 IP 对同一个红包只能抽一次**，由 redpacket.draw 在事务里保证
  -- （不去建 UNIQUE 约束：SQLite 加约束要重建表，而这里靠事务已足够）。
  claimed_by_ip TEXT,
  claimed_at    INTEGER
);
CREATE INDEX IF NOT EXISTS idx_packet_shares ON red_packet_shares(packet_id);

-- 多上游接入点（账号池分组）。
--
-- 为什么需要：本服务是**转发型**反代 —— 账号由上游挑，本端只做鉴权 / 限流 /
-- 记日志。要让「不同下游密钥走不同账号池」，本端唯一能落地的形态就是配置多个
-- 上**游接入点**，再让密钥绑定其中之一；每个接入点天然就是一个账号池分组。
--
-- 默认上游（环境变量 / 上游 config.json 那套）**不在这里** —— 它不是一行数据，
-- 而是 config.WB2API_BASE + config.upstream_api_key() 的运行时结果。这样存量
-- 部署升级后一行都不用改：密钥的 upstream_id 为空 = 走默认上游，行为与从前一致。
--
-- api_key 明文存储：与上游 config.json 里的 api_key 同等敏感，而本库权限已收到
-- 仅属主可读写（见 _restrict_db_permissions）。不引加密依赖的理由同 red_packet_shares
-- 的注释：自己写加密比明文更危险（会让人以为它是安全的）。
CREATE TABLE IF NOT EXISTS upstreams (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  name       TEXT    NOT NULL,
  base_url   TEXT    NOT NULL,
  api_key    TEXT    NOT NULL DEFAULT '',
  note       TEXT    NOT NULL DEFAULT '',
  enabled    INTEGER NOT NULL DEFAULT 1,
  -- 该分组的**本地账号目录**：面板按它列账号 / 添号 / 移动账号（见迁移注释）。
  auth_dir   TEXT    NOT NULL DEFAULT '',
  -- 该分组上游实例的容器名（可选）：面板「重启该分组」按它 docker restart。
  container  TEXT    NOT NULL DEFAULT '',
  -- 仅同址独立目录分组使用。运行状态只由调度器维护，不随分组配置对外返回。
  local_single_account INTEGER NOT NULL DEFAULT 0,
  local_pin_state TEXT NOT NULL DEFAULT '{}',
  local_expiring_first INTEGER NOT NULL DEFAULT 0,
  -- 最近一次实际更换实例或账号目录的时刻。变更前的短 UID 不足以标识当前池内的账号。
  account_rebound_at INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);

-- ── 调用抓包（Trace Tap，见 services/tap.py）──────────────────────────────
--
-- 为什么单独两张表、而不是给 request_logs 加列：两者的取舍正好相反。
-- request_logs 是**计量**数据（谁、何时、多少 token），字段少、行数多、长期聚合；
-- 抓包是**排障证据**（这一轮到底发了什么），单行可到几百 KB，只能按保留期滚动删。
-- 混在一张表里的后果是双向的：抓包开关会拖慢每一次日志查询，清日志也会把证据
-- 一起清掉 —— 而「清完日志还想看当时发了什么」正是排障里最常见的一步。
CREATE TABLE IF NOT EXISTS tap_sessions (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  -- 会话指纹：system + 首条 user 消息 + 协议 的哈希（见 tap._fingerprint）。
  -- 同一轮 agent 任务的每次请求都带着同样的 system 与同一条开头的 user 消息，
  -- 因此能把「一次任务」里的多轮请求归成一组，不需要客户端配合上报 run id。
  fingerprint       TEXT    NOT NULL,
  key_id            INTEGER,
  -- 客户端家族（claude / codex / dsh / cursor / cli / <UA 的 product token>）：
  -- 由 UA 归类；认不出来时直接用 UA 首个 token，而不是一律 `other`。
  client            TEXT,
  -- 原始 UA。版本号从这里取（同一客户端不同版本行为会变），也用于把旧记录
  -- 重新归类（`client` 是**派生**值，UA 才是事实）。
  client_ua         TEXT,
  -- 首条 user 消息（截断）。存下来是为了把**辅助调用**挂回它所属的主会话：
  -- 标题生成这类请求会把人类消息原文塞在自己的 user 内容里，用它做包含匹配
  -- 就能精确对上，不必猜时间窗。
  first_user        TEXT,
  -- 会话类型：main（一轮对话）/ title（会话标题生成）等辅助调用。
  -- 辅助调用有自己的 system prompt，指纹必然与主会话不同 —— 不标记的话，
  -- 一次对话会在列表里显示成两条，看起来像"重复记录"（实测反馈）。
  kind              TEXT    NOT NULL DEFAULT 'main',
  -- 辅助调用所属的主会话 id（对不上时为 NULL）。
  parent_id         INTEGER,
  -- 客户端说的协议（chat / anthropic / responses）。上游一律是 OpenAI 形态，
  -- 这个字段记的是**进来时**的协议 —— 它决定请求体怎么解读。
  protocol          TEXT    NOT NULL DEFAULT 'chat',
  model             TEXT,
  started_at        INTEGER NOT NULL,
  updated_at        INTEGER NOT NULL,
  turns             INTEGER NOT NULL DEFAULT 0,
  prompt_tokens     INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_tap_sessions_updated ON tap_sessions(updated_at);
CREATE INDEX IF NOT EXISTS idx_tap_sessions_fp ON tap_sessions(fingerprint, key_id, protocol);

CREATE TABLE IF NOT EXISTS tap_turns (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id        INTEGER NOT NULL,
  -- 会话内序号，从 1 开始。用序号而不是时间戳：并发的两轮请求秒级时间戳会
  -- 并列，而界面的「和上一轮比」依赖一个确定的先后。
  seq               INTEGER NOT NULL,
  ts                INTEGER NOT NULL,
  path              TEXT,
  protocol          TEXT,
  model             TEXT,
  mapped_model      TEXT,
  status            INTEGER,
  stream            INTEGER NOT NULL DEFAULT 0,
  latency_ms        INTEGER,
  first_token_ms    INTEGER,
  prompt_tokens     INTEGER,
  completion_tokens INTEGER,
  cache_hit_tokens  INTEGER,
  cache_miss_tokens INTEGER,
  cost              REAL,
  -- 请求体（已脱敏、已按 max_body 截断）的 JSON 文本。truncated=1 时界面按
  -- 原文展示，而不是假装还能解析成结构。
  request_json      TEXT,
  -- 请求体的**摘要**（在截断**之前**算好）：消息逐条的 role + 内容哈希、工具
  -- 名列表、顶层参数。
  --
  -- 为什么必须有：请求体常有两三 MB，而单条上限默认 512 KB —— 截断会把两轮都
  -- 切在**同一个字节位置**，抢救出的前缀逐字相同，于是「与上一轮对比」会说
  -- 「完全一致」，那是**假信息**（实测：325 条消息的会话，真实差异全在末尾）。
  -- 摘要在截断前算，体积只有几 KB，与截断无关，永远可比。
  request_digest    TEXT,
  -- 上游原始响应：流式是 SSE 原文，非流式是 JSON 文本，同样脱敏并截断。
  response_text     TEXT,
  -- **回给客户端的**响应。chat 是透传（与 response_text 相同），Anthropic /
  -- Responses 两条协议是**翻译后**的形态 —— 同一个请求，「上游说了什么」与
  -- 「客户端收到了什么」是两份不同的报文，排查协议转换只能两边对着看。
  client_response_text TEXT,
  -- 关联键：manager 发往上游时带的 X-Trace-ID，用来把「上游出站转储」里的
  -- 请求 / 响应两行精确对回这一轮（腾讯视角）。NULL = 该记录写于本功能之前，
  -- 或上游没开转储。
  trace_id          TEXT,
  -- 从上面那段响应里重建出的「模型到底说了什么」：正文、思考、工具调用。
  -- 流式响应没法直接读；不重建，用户在界面上只能看到一堆 `data:` 行。
  recon_json        TEXT,
  usage_json        TEXT,
  error             TEXT,
  truncated         INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_tap_turns_session ON tap_turns(session_id, seq);
CREATE INDEX IF NOT EXISTS idx_tap_turns_ts ON tap_turns(ts);
"""


def _restrict_db_permissions() -> None:
    """把数据库文件（含 WAL/SHM 伴生文件）收紧到仅属主可读写。

    为什么：库里存着 **API 密钥的哈希与前缀、全部请求日志（含来源 IP 与 UA）、
    审计日志**。默认创建的 SQLite 文件是 0644——同主机的其他用户，或任何能读到
    该目录的进程，都能直接读走：密钥前缀可用于针对性爆破，日志则暴露调用方与
    内部拓扑。

    WAL 模式下还有 `-wal` / `-shm` 两个伴生文件，同样含尚未落盘的数据，
    必须一并收紧（只 chmod 主库文件是不够的）。

    Windows 上 chmod 语义有限，失败静默忽略——不影响功能。
    """
    import os
    import stat as _stat
    for suffix in ('', '-wal', '-shm'):
        p = Path(str(config.DB_PATH) + suffix)
        try:
            if p.exists():
                os.chmod(p, _stat.S_IRUSR | _stat.S_IWUSR)
        except OSError:
            pass


def _explain_db_open_failure(exc: Exception) -> str:
    """把 `unable to open database file` 翻译成「该怎么做」。

    这个报错的原始信息**完全无法定位**（issue #30）：它既不说哪个路径，
    也不说为什么。实测最常见的原因是**目录/文件的属主不对** ——
    容器以 uid 10001 运行，而 bind mount（`./data:/app/data`）的属主由宿主机
    决定：docker 首次自动创建 `./data` 时归 root，容器内的 10001 就写不进去。

    上游自己的 compose 对 `./data` 写了 chown 提示，我们的漏了 —— 于是同样的坑
    在管理端这边表现为一条 sqlite 报错，用户完全猜不到是权限。

    光给 chown 还不够：NAS / 群晖这类环境的目录属主根本改不了（或没开 SSH），
    所以说明里同时给出「切到命名卷」这条不需要动宿主权限的路（见 compose 的
    `WB_DATA_VOLUME` 开关）。
    """
    import os as _os

    path = config.DB_PATH
    parent = path.parent
    lines = [f'无法打开数据库文件：{path}']
    reasons: list[str] = []

    try:
        if not parent.exists():
            reasons.append(f'目录不存在：{parent}')
        elif not _os.access(str(parent), _os.W_OK):
            reasons.append(f'目录不可写：{parent}')
        elif path.exists() and not _os.access(str(path), _os.W_OK):
            reasons.append(f'数据库文件不可写：{path}')
    except OSError:
        pass

    if reasons:
        lines.append('  原因：' + '；'.join(reasons))
    lines.append(f'  原始错误：{exc}')
    # full 版把同一个宿主目录及其子目录分别交给两个容器，不能套用单容器的命名卷。
    if path.is_relative_to(Path('/opt/workbuddy/manager')):
        lines.append(
            '  使用 docker-compose.full.yml 时，两个容器共享宿主机数据目录（默认 ./data）。\n'
            '  请检查挂载是否只读、磁盘空间是否足够，以及 UID/GID 10001:10001 是否能读写\n'
            '  其中的 manager 目录和数据库文件。不要靠开放所有权限解决磁盘错误。\n'
            '  若仍报 disk I/O error，文件系统可能不支持 SQLite 所需的锁或日志。请先停止\n'
            '  两个容器，完整备份数据目录（含 manager 和 workbuddy2api），再迁移到支持\n'
            '  文件锁的本地盘。WB_DATA_VOLUME 应填写该宿主机目录的绝对路径，不能使用命名卷。'
        )
        return '\n'.join(lines)
    lines.append(
        '  最常见的成因是**目录属主不对**：容器以 uid 10001 运行，而 bind mount\n'
        '  （compose 里的 `./data:/app/data`）属主由宿主机决定 —— docker 首次自动\n'
        '  创建该目录时归 root，容器内的 10001 写不进去。两种修法任选其一：\n'
        '  ① 能改属主：在 docker-compose.yml 所在目录执行\n'
        '       sudo chown -R 10001:10001 ./data\n'
        '       docker restart workbuddy-manager\n'
        '     （10001 是镜像内 app 用户的 uid；只重启、别重建，\n'
        '       否则面板更新过的代码会退回镜像里的版本）\n'
        '  ② 改不了属主（NAS 的 SMB/NFS、群晖 Container Manager、没开 SSH）：\n'
        '     在 compose 同目录的 .env 里加一行\n'
        '       WB_DATA_VOLUME=wb-manager-data\n'
        '     再执行 docker compose up -d —— 命名卷首次创建会继承镜像内目录的\n'
        '     属主，不需要 chown。旧版 compose 没有这个变量时，把挂载整行改成\n'
        '     `- wb-manager-data:/app/data`，并在文件末尾加顶层 `volumes:` 声明。\n'
        '  ③ 权限已确认（目录 777 / 属主 10001）但仍报 `disk I/O error`：\n'
        '     文件系统可能不支持 SQLite 的锁/WAL（SMB/NFS/部分虚拟化盘、老内核\n'
        '     bind mount）。新版会自动尝试降级 DELETE 模式；仍失败请把数据目录\n'
        '     换到本地盘或命名卷（见上一条 WB_DATA_VOLUME）。'
    )
    return '\n'.join(lines)


def _recover_interrupted_swap() -> None:
    """启动时恢复「替换数据库」中断留下的现场。

    `replace_database()` 是两次 rename：`target → .swap-old`、`staging → target`。
    进程在两步之间被 kill / OOM / 断电时，`target` 不存在而 `.swap-old` 是最后
    一份完整数据。以前只有再次调用 `replace_database()` 才会走恢复分支；正常
    启动的 `connect()` 会直接建一个空库，用户看到「数据全没了」。

    这里在打开连接前把 `.swap-old` 放回正式位置。若两者都在，说明第二次
    rename 已完成，旧文件只是没来得及删，留给 connect() 成功后再清理。
    """
    target = Path(config.DB_PATH)
    old = Path(str(target) + '.swap-old')
    try:
        if not target.exists() and old.exists():
            os.replace(old, target)
    except OSError:
        # 恢复失败时不要阻断启动：下面 sqlite3.connect 会给出更具体的错误。
        pass


def _set_journal_mode(conn: sqlite3.Connection) -> str:
    """优先 WAL；文件系统不支持 WAL 时降级 DELETE（issue #538）。

    某些文件系统（SMB/NFS、部分虚拟化/网络盘、老内核上的 bind mount）无法创建
    SQLite 的 WAL 共享内存文件，`PRAGMA journal_mode=WAL` 会报 `disk I/O error`，
    即使目录权限已经是 777。WAL 只是并发性能优化；降级 DELETE 后单进程面板仍可
    正常读写，不让整个服务因为文件系统能力起不来。若 DELETE 也失败，抛出原始
    WAL 错误（交给 connect 的统一说明）。
    """
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        return 'wal'
    except sqlite3.OperationalError as wal_exc:
        try:
            conn.execute('PRAGMA journal_mode=DELETE')
        except sqlite3.OperationalError:
            raise wal_exc from None
        logger.warning('WAL 不可用（%s），已降级为 DELETE journal 模式', wal_exc)
        return 'delete'


def connect() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        config.ensure_dirs()
        # 上次替换在「旧库改名 → 新库就位」之间崩溃时，正式库文件不存在，
        # 最后一份完整数据在 .swap-old。这里必须先恢复，否则 sqlite3.connect
        # 会新建一个空库，原数据静默留在残骸里（安全审查 2026-11-28）。
        _recover_interrupted_swap()
        try:
            _conn = sqlite3.connect(str(config.DB_PATH), check_same_thread=False)
            _conn.row_factory = sqlite3.Row
            _set_journal_mode(_conn)
            _conn.execute('PRAGMA synchronous=NORMAL')
            # WAL 单文件上限（issue #492）：大 DELETE 后不会自动缩文件，但 checkpoint
            # 时超过这个上限的 `-wal` 会被截断，避免长期运行后伴生文件无限增长。
            # 用拼接而不是参数绑定：SQLite 的 PRAGMA 不接受占位符；此处值来自
            # config 的整数解析，不可能是外部字符串。
            _conn.execute(f'PRAGMA journal_size_limit={int(config.JOURNAL_SIZE_LIMIT)}')
            _conn.executescript(SCHEMA)
            _migrate(_conn)
        except sqlite3.OperationalError as exc:
            # 失败时不要留下半开的连接：否则后续调用会拿到一个不能用的 _conn，
            # 报出更莫名的错误（例如「attempt to write a readonly database」）
            if _conn is not None:
                try:
                    _conn.close()
                except Exception:  # noqa: BLE001
                    pass
                _conn = None
            raise RuntimeError(_explain_db_open_failure(exc)) from exc
        _conn.commit()
        # 建表之后再收紧权限：库文件此刻才确定存在，WAL 伴生文件也在初始化后出现
        _restrict_db_permissions()
        # 升级兜底：usage_hourly 是后加的表，存量库升级后它是空的 —— 用户点开
        # 「今日」趋势图会是一片空白，而卡片数字明明有值。用请求日志补一次今天
        # （幂等、只补今天、失败不影响启动）。
        ensure_hourly_today()
        # 启动时也清一次侧表：低流量部署可能很久攒不够触发周期清理的写入量。
        _prune_side_tables()
        # 新库已确认可打开：上一次替换留下的 .swap-old 只是没删掉的旧副本。
        # 放在所有初始化成功之后才删——中途失败时它还是唯一的回滚副本。
        try:
            Path(str(config.DB_PATH) + '.swap-old').unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass
    return _conn


def _close_connection_locked() -> None:
    """关掉共享连接。调用方必须持有 `_lock`。

    先做一次 TRUNCATE checkpoint：WAL 模式下未合并的页还在 `-wal` 里，只 close
    不 checkpoint 的话，随后删除伴生文件会连带丢掉最后那批已提交的数据。
    """
    global _conn
    conn, _conn = _conn, None
    if conn is None:
        return
    try:
        conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    except sqlite3.Error:
        pass
    try:
        conn.close()
    except sqlite3.Error:
        pass


def replace_database(staging: Path) -> None:
    """用 *staging* 替换当前数据库，并重新打开共享连接。

    **调用方不得持有 `_lock`**：这里是「先关闭、再改名、再重开」的窗口，
    只在替换的瞬间持锁（毫秒级）；耗时的那部分（把镜像写进临时库）由调用方
    在锁外完成 —— 这正是恢复不再阻塞网关的原因。

    staging 必须是本进程独占的完整 SQLite 库（调用方负责关闭它的连接）。
    """
    staging = Path(staging)
    if not staging.is_file():
        raise FileNotFoundError(f'待替换的数据库不存在：{staging}')

    target = Path(config.DB_PATH)
    old = Path(str(target) + '.swap-old')
    wal = Path(str(target) + '-wal')
    shm = Path(str(target) + '-shm')

    with _lock:
        # 上一次替换在第 1、2 步之间崩溃时，正式库不在、.swap-old 才是最后
        # 一份成功数据。先把它放回去再继续，绝不能当成残骸删掉。
        if not target.exists() and old.exists():
            os.replace(old, target)
        # 清掉上一次异常中断留下的残骸（正常路径下不存在）。
        try:
            old.unlink()
        except FileNotFoundError:
            pass

        _close_connection_locked()
        # 关闭连接时 SQLite 会做最后一次 checkpoint 并删除 WAL。若还剩非空
        # WAL，说明还有未合并的已提交数据（异常关闭/别的连接占着），此时
        # 删掉它就等于丢数据 —— 重开连接、放弃换库，让旧库连同 WAL 原样保留。
        if wal.exists() and wal.stat().st_size > 0:
            connect()
            raise RuntimeError('数据库 WAL 未能合并，已放弃替换以免丢数据')
        # WAL/SHM 必须在连接关闭之后删：Windows 上打开着的句柄不能删，
        # 硬删会抛 WinError 32；POSIX 上虽然能删，但旧 WAL 留在原地更危险。
        for path in (wal, shm):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        moved = False
        try:
            if target.exists():
                os.replace(target, old)
                moved = True
            os.replace(staging, target)
            # 旧库的 WAL/SHM **绝不能**留给新库：文件名相同，SQLite 会把它们
            # 当成新库自己的日志重放，轻则数据对不上，重则直接损坏。
            for path in (wal, shm):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
            connect()
            if moved:
                try:
                    old.unlink()
                except OSError:
                    pass
        except Exception:
            # 回滚：关掉可能已经打开的新库，把旧文件放回去再重开。
            # 这一步失败意味着磁盘/权限出了大问题，只能留日志让人工处理。
            _close_connection_locked()
            try:
                if moved:
                    if target.exists():
                        target.unlink()
                    if old.exists():
                        os.replace(old, target)
                connect()
            except Exception:
                logger.exception('数据库替换回滚失败，需要人工检查：%s', target)
            raise


# 增量迁移：SQLite 的 CREATE TABLE IF NOT EXISTS 不会给已存在的表补列，
# 因此新增字段必须显式 ALTER。每条用 PRAGMA 检测后再加，可重复执行。
_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    # (表名, 列名, 列定义)
    # 抓包要能对着看「上游说的」与「客户端收到的」：存量库缺这一列时，
    # 界面按「未采集」处理，而不是把上游原文冒充成客户端视角。
    ('tap_turns', 'client_response_text', 'TEXT'),
    # 腾讯视角的关联键（见 tap_turns.trace_id 的说明）
    ('tap_turns', 'trace_id', 'TEXT'),
    # 抓包会话的原始 UA（版本号从这里取；旧记录按它重新归类）
    ('tap_sessions', 'client_ua', 'TEXT'),
    ('tap_turns', 'request_digest', 'TEXT'),
    ('tap_sessions', 'first_user', 'TEXT'),
    ('tap_sessions', 'kind', "TEXT NOT NULL DEFAULT 'main'"),
    ('tap_sessions', 'parent_id', 'INTEGER'),
    ('request_logs', 'credit', 'REAL'),
    ('usage_daily', 'credit', 'REAL NOT NULL DEFAULT 0'),
    # 首字延迟：可空（历史记录与非流式请求为 NULL）
    ('request_logs', 'first_token_ms', 'INTEGER'),
    # 首帧延迟：可空（同上）。与 first_token_ms 分开存，见建表注释。
    ('request_logs', 'first_frame_ms', 'INTEGER'),
    # 版本（cn / global）：界面按版本切换时日志与统计要跟着切。
    # 历史记录为 NULL —— 读的时候按 cn 归类（见 realm_of_model 的注释）。
    ('request_logs', 'realm', 'TEXT'),
    # usage_daily 的 realm 列。注意：**光加列不够**——写入侧用的是四列 UPSERT，
    # 而旧库主键仍是三列，会直接抛 ON CONFLICT 不匹配（issue #9：统计静默停摆）。
    # 主键的迁移由 _rebuild_usage_daily_pk 重建表完成（SQLite 不能 ALTER 主键）。
    ('usage_daily', 'realm', "TEXT NOT NULL DEFAULT 'cn'"),
    # API 密钥的版本归属（cn / global / 空 = 不限制）。
    # 存量密钥一律为空——即保持它们原本「两版都能调」的行为，不因为升级就把
    # 人家正在用的密钥悄悄限死（那会让线上调用突然 403）。管理员在界面上
    # 看到「未限定」标记后可按需补填。
    ('api_keys', 'realm', "TEXT NOT NULL DEFAULT ''"),
    # 密钥绑定的上游接入点（多上游 / 分组隔离）。可空 = **默认上游** ——
    # 存量密钥一律为空，行为与升级前完全一致（走 WB2API_BASE 那一套）。
    # 不设外键约束：SQLite 的外键要开 PRAGMA 且删除上游时语义是「级联删密钥」还是
    # 「拒绝删」都不合适 —— 本项目在应用层做「被引用就拒绝删」（见 upstreamsvc）。
    ('api_keys', 'upstream_id', 'INTEGER'),
    # 分组（账号池）的**本地账号目录**：面板据此列账号 / 添号 / 移动账号。
    # 空 = 不做账号管理（该分组只用于密钥转发）。默认分组的目录来自 WB_AUTH_DIR，
    # 是运行时结果、不落库——与「默认上游不是数据库里的一行」同一个道理。
    ('upstreams', 'auth_dir', "TEXT NOT NULL DEFAULT ''"),
    # 分组上游实例的容器名（可选）：面板的「重启」用 `docker restart <name>`。
    # 空 = 从面板重启该分组时明确报错；绝不猜一个名字去重启别的服务。
    ('upstreams', 'container', "TEXT NOT NULL DEFAULT ''"),
    ('upstreams', 'local_single_account', 'INTEGER NOT NULL DEFAULT 0'),
    ('upstreams', 'local_pin_state', "TEXT NOT NULL DEFAULT '{}'"),
    ('upstreams', 'local_expiring_first', 'INTEGER NOT NULL DEFAULT 0'),
    ('upstreams', 'account_rebound_at', 'INTEGER NOT NULL DEFAULT 0'),
    # 积分额度与已用量（issue #27）。存量密钥为 0/0 = **不限积分**，行为不变。
    #
    # 为什么要在 token 之外单独记一笔：两者**不成比例** —— 同样 1M token，
    # 便宜模型与贵模型的实际扣费能差几十倍，按 token 限额估不出花了多少积分
    # （提需求的人遇到的正是这个问题）。上游从 2026-09-13 起在末帧 usage 里
    # 带回真实 credit，我们已按请求存进 request_logs.credit，所以这里算得准。
    # 提示词缓存的三段 token（issue #69）：腾讯在流式末帧 usage 里给
    # prompt_cache_hit_tokens / prompt_cache_miss_tokens / prompt_cache_write_tokens。
    # **可空**：老上游不给这三个字段时是 NULL（「没数据」），与「给了但是 0」不是
    # 一回事——后者代表这次请求真的没命中缓存，而前者代表我们不知道。
    ('request_logs', 'cache_hit_tokens', 'INTEGER'),
    ('request_logs', 'cache_miss_tokens', 'INTEGER'),
    ('request_logs', 'cache_write_tokens', 'INTEGER'),
    ('api_keys', 'quota_credit', 'REAL NOT NULL DEFAULT 0'),
    ('api_keys', 'used_credit', 'REAL NOT NULL DEFAULT 0'),
    ('api_keys', 'reserved_video_tokens', 'INTEGER NOT NULL DEFAULT 0'),
    ('api_keys', 'rpm_limit', 'INTEGER NOT NULL DEFAULT 0'),
    # 每日 token 限额。存量密钥为 0 = **不限**，行为不变。
    # 已用量按本地日期记在 daily_used_day 名下，跨天自动归零（读时判断，写时重置）。
    ('api_keys', 'daily_quota', 'INTEGER NOT NULL DEFAULT 0'),
    ('api_keys', 'daily_used_tokens', 'INTEGER NOT NULL DEFAULT 0'),
    ('api_keys', 'daily_used_day', "TEXT NOT NULL DEFAULT ''"),
    # 密钥明文（供「密钥页再次查看 / 复制」，见 SCHEMA 里这一列的说明）。
    # 存量密钥为空串 = 取不回明文：那一版只存哈希，界面上要说清「去重建一把」，
    # 而不是显示一个空密钥让人以为复制坏了。
    ('api_keys', 'key_plain', "TEXT NOT NULL DEFAULT ''"),
    # 入站请求被拦的**原因**（issue #33）。
    #
    # 此前这张表只有一个 blocked 布尔：界面显示「已拦截」，但看不出是「没带
    # 密钥」「密钥不认识」还是「IP 规则拦的」。三者的处置方式完全不同（改客户端
    # 配置 / 重新发密钥 / 改 IP 规则），只报「已拦截」等于把排查成本全推给用户
    # ——实测有用户发了 issue 也说不清是哪一种。
    # 存量记录为 NULL（那时没记原因），界面按「未记录」展示。
    ('ip_access_logs', 'reason', 'TEXT'),
    # 本次请求**实际用了哪个上游账号**（issue #69）。
    #
    # 为什么需要单独记：账号是**上游**选的，本端转发时并不知道。此前日志里
    # 只有「请求了什么」，没有「谁答的」，于是两件事都无法回答：
    #   · 同一把密钥的连续请求是否被分散到了不同账号（上游的轮换是否在工作）；
    #   · 某个账号是不是在拖后腿（错误率/延迟异常）。
    # 客户端的 system prompt 命中缓存时，同一账号才会命中同一份前缀缓存——
    # 所以这一列也是判断「为什么这次没走缓存」的线索。
    #
    # 值形如 `昵称(uid8)`，与上游日志里的写法一致；脱敏与截断在写入侧做。
    # NULL = 未关联上（采集不可用、或该条在上游日志里已滚掉），界面显示「—」。
    ('request_logs', 'account', 'TEXT'),
    ('request_logs', 'account_upstream_id', 'INTEGER'),
    # 0 = 本地拒绝，根本没有上游对话日志；NULL = 旧记录，保持兼容。
    # 不能按 HTTP 状态排除：上游 400/429/503 同样可能已选账号。
    ('request_logs', 'account_expected', 'INTEGER'),
    # 输入侧命中缓存的 token 数（上游 usage.prompt_cache_hit_tokens）。
    #
    # 为什么值得单独记：prompt_tokens 是**含**缓存的，光看它看不出这次省了
    # 多少——同一段 8k 前缀，命中与不命中的扣费能差约 17 倍（上游实测）。
    # 缓存是否生效与「账号是否稳定」强相关，和上面那列一起看才有意义。
    # NULL = 上游未返回该字段（旧版上游/非对话类请求），与「命中 0」是两回事。
    ('request_logs', 'cache_hit_tokens', 'INTEGER'),
    # 红包的抽奖支持：抽奖码 + 明文密钥 + 领取记录。
    #
    # 必须走迁移而不只是改建表语句：`CREATE TABLE IF NOT EXISTS` 对**已存在**
    # 的表什么都不做（红包那两张表在本功能的前半部分就建好了），不补列的话
    # 升级上来的部署一抽奖就报「no such column」。新装不受影响，两条路径
    # 都要能走通，所以建表语句与迁移两处都得有。
    ('red_packets', 'code', 'TEXT'),
    ('red_packet_shares', 'token', "TEXT NOT NULL DEFAULT ''"),
    ('red_packet_shares', 'claimed_by_ip', 'TEXT'),
    ('red_packet_shares', 'claimed_at', 'INTEGER'),
    # 思考强度（reasoning_effort）：客户端显式传的档位（low / medium / high / max…）。
    # NULL = 客户端没传（走模型默认档）或该字段上线前的历史记录——两者界面都显示
    # 「—」，不做推断，避免把「默认」写成某个具体档位误导排查。
    ('request_logs', 'effort', 'TEXT'),
    # 客户端渠道（issue #233）：UA 归类结果，用于排查「哪类客户端在打冷账号」。
    # 旧记录为 NULL（界面显示「—」），不推断。
    ('request_logs', 'channel', 'TEXT'),
    # 媒体端点协议与异步视频任务台账。老记录默认 chat / 已结算，行为不变。
    ('request_logs', 'protocol', "TEXT NOT NULL DEFAULT 'chat'"),
    ('request_logs', 'task_id', 'TEXT'),
    ('request_logs', 'task_status', 'TEXT'),
    ('request_logs', 'settled', 'INTEGER NOT NULL DEFAULT 1'),
    ('request_logs', 'reservation_id', 'TEXT'),
    ('request_logs', 'video_upstream_id', 'INTEGER'),
    ('video_task_reservations', 'submit_deadline', 'INTEGER'),
    ('request_logs', 'video_checked_at', 'INTEGER NOT NULL DEFAULT 0'),
    ('video_task_reservations', 'checked_at', 'INTEGER NOT NULL DEFAULT 0'),
    # 按模型价目估算的费用（issue #380）。三张表都要加：
    #   · request_logs —— 日志页逐条显示；
    #   · usage_daily / usage_hourly —— 统计页按模型 / 按密钥 / 趋势图求和。
    # 三处都**可空**：存量行没有费用（那时还没这功能），NULL 表示「算不出」，
    # 与「确实是 0 元」不同。历史行要补，点统计页的「重建用量」从请求日志重算。
    ('request_logs', 'cost', 'REAL'),
    ('usage_daily', 'cache_hit_tokens', 'INTEGER NOT NULL DEFAULT 0'),
    ('usage_daily', 'cache_miss_tokens', 'INTEGER NOT NULL DEFAULT 0'),
    ('usage_daily', 'cost', 'REAL'),
    ('usage_hourly', 'cache_hit_tokens', 'INTEGER NOT NULL DEFAULT 0'),
    ('usage_hourly', 'cache_miss_tokens', 'INTEGER NOT NULL DEFAULT 0'),
    ('usage_hourly', 'cost', 'REAL'),
    # 旧日志没有可核验的账号目录，不根据 uid 猜测其来源。
    ('task_logs', 'scope', "TEXT NOT NULL DEFAULT ''"),
    # 新版网关按版本输出签到汇总。旧版整池汇总不能推断成任一版本。
    ('task_logs', 'realm', "TEXT NOT NULL DEFAULT ''"),
    ('checkin_logs', 'scope', "TEXT NOT NULL DEFAULT ''"),
    ('checkin_logs', 'realm', "TEXT NOT NULL DEFAULT ''"),
)


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, decl in _MIGRATIONS:
        try:
            cols = {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}
        except sqlite3.Error:
            continue
        if not cols or column in cols:
            continue
        try:
            conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {decl}')
        except sqlite3.Error:
            # 并发启动时可能已被另一进程加过，忽略即可
            pass
    _rebuild_usage_daily_pk(conn)
    _ensure_keys_hash_unique(conn)
    _ensure_video_task_log_unique(conn)


def _ensure_video_task_log_unique(conn: sqlite3.Connection) -> None:
    """同一把密钥的同一视频任务只保留一条逻辑请求记录。

    提交先写 pending，轮询/下载到 completed 时原地补记用量；唯一索引让并发
    查询与多进程部署也不能各写一条。历史库新增列后没有重复任务号，因此这里
    不需要清数据；万一手工库已有重复，保留最早一条并由 settle 逻辑补记。
    """
    try:
        conn.execute(
            'CREATE UNIQUE INDEX IF NOT EXISTS idx_logs_video_task '
            "ON request_logs(key_id, task_id) "
            "WHERE COALESCE(protocol, 'chat') = 'video' "
            "AND task_id IS NOT NULL AND task_id <> ''"
        )
        # 清空/保留期裁剪日志时也必须释放占槽，否则管理员清一次日志就会
        # 永久泄漏 reserved_video_tokens。先按 token_released=0 判断再扣减，
        # 与正常结算路径共用同一幂等标记。
        conn.execute('''
            CREATE TRIGGER IF NOT EXISTS trg_video_log_delete_release
            AFTER DELETE ON request_logs
            WHEN OLD.reservation_id IS NOT NULL AND OLD.reservation_id <> ''
            BEGIN
              UPDATE api_keys SET reserved_video_tokens =
                MAX(0, COALESCE(reserved_video_tokens, 0) - 1)
                WHERE id = OLD.key_id AND EXISTS (
                  SELECT 1 FROM video_task_reservations
                  WHERE id = OLD.reservation_id AND token_released = 0);
              UPDATE video_task_reservations SET token_released = 1
                WHERE id = OLD.reservation_id AND token_released = 0;
            END
        ''')
        conn.commit()
    except sqlite3.Error as exc:
        logger.warning('未能建立视频任务日志唯一索引（%s）；重复查询可能产生重复记录', exc)


def _ensure_keys_hash_unique(conn: sqlite3.Connection) -> None:
    """给 `api_keys.key_hash` 建唯一索引（issue #447）。

    为什么需要：放开自定义密钥形态后，"检查是否已存在"（路由层）与 "INSERT"
    之间有竞态窗口。实测 8 个线程并发用同一个 token 创建，会落下 **8 行同 hash**
    的密钥 —— 之后鉴权随机命中任意一行，额度与日志归属全部错乱。应用层的 409
    只负责友好提示，真正防重的必须是数据库约束。

    为什么放在迁移里而不是 SCHEMA：默认的 `wbk_` 随机串撞车可忽略，但**手工
    改过库**或旧版本遗留的数据可能有重复。若把唯一索引写进 SCHEMA，
    `executescript` 会在启动时直接抛错、服务起不来 —— 而那种库恰恰最需要能
    启动起来处理。

    处理策略：先删重复**只保留 id 最小的一行**（最早创建的那把），再建索引。
    删掉的重复行在功能上本来就等价于「同一个 token 的多份副本」，保留最早一份
    不会让任何调用方失效。
    """
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_keys_hash'"
        ).fetchone()
        if exists:
            return
        dup = conn.execute(
            'SELECT key_hash FROM api_keys GROUP BY key_hash HAVING COUNT(*) > 1 LIMIT 1'
        ).fetchone()
        if dup:
            conn.execute(
                'DELETE FROM api_keys WHERE key_hash = ? AND id NOT IN '
                '(SELECT MIN(id) FROM api_keys WHERE key_hash = ?)',
                (dup[0], dup[0]))
            conn.commit()
            logger.warning('清理了重复的密钥哈希（保留最早一行）：%s…', str(dup[0])[:12])
        conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_keys_hash ON api_keys(key_hash)')
        conn.commit()
    except sqlite3.Error as exc:
        # 建不上也不该让服务起不来：应用层的检查仍然在，只是没有数据库兜底。
        logger.warning('未能建立 api_keys.key_hash 唯一索引（%s）；并发创建同名密钥'
                       '可能产生重复，请检查表中是否有重复 key_hash', exc)


def _rebuild_usage_daily_pk(conn: sqlite3.Connection) -> bool:
    """把存量库的 usage_daily 主键从三列迁到四列（含 realm）。返回是否迁移了。

    为什么必须重建表：SQLite 不能改主键，`ALTER TABLE` 只加得上列。而写入侧
    用的是四列 UPSERT（`ON CONFLICT(day, key_id, model, realm)`），在旧库上会
    直接抛 `OperationalError: ON CONFLICT clause does not match any PRIMARY KEY
    or UNIQUE constraint`。**这个异常在网关里被兜住只记 warning**（旁路统计
    不该影响转发），于是表现为彻底静默：统计数字冻结在升级前、每笔请求刷一条
    日志，而页面看不出任何异常（issue #9 的现象）。

    上一版这里只做了 ADD COLUMN，注释里写「接受旧库在这一维度上的精度损失」
    —— 判断错了：精度损失指的是「两个版本的同名模型合并累计」，而实际后果是
    **一行都写不进去**，比精度损失严重得多。

    迁移要点：
      * 用 `INSERT OR REPLACE` 而非普通 INSERT：旧库合并累计的行在四列主键下
        不会冲突，但万一有重复（(day,key_id,model) 不同而 realm 相同的脏数据），
        替换比让整个迁移失败好——迁移失败会让服务起不来。
      * 先建新表、数据搬运、再 DROP 旧表、最后改名：**旧表在新表数据就位之前
        一直存在**，所以任何一步失败都不会丢数据。
      * 开头先 `DROP TABLE IF EXISTS usage_daily_new`：SQLite **不回滚 DDL**，
        迁移失败一次就会把那张半成品表留下，导致下次启动因重名再失败——形成
        永远修不好的死循环（实测确认，见 test_usage_daily_migration）。
      * realm 不需要 COALESCE 兜底：旧库该列是迁移时 `ADD COLUMN ... NOT NULL
        DEFAULT 'cn'` 建的，NULL 不存在于该列（实测写不进去）。
    """
    try:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='usage_daily'"
        ).fetchone()
    except sqlite3.Error:
        return False
    if not row or not row[0]:
        return False  # 表不存在（全新库由 SCHEMA 建好，就是四列主键）
    ddl = row[0]
    # 已经是四列主键（新库）→ 无需处理。判据取 "realm" 是否出现在主键括号里，
    # 而不是简单看 DDL 里有没有 realm 字样——旧库也有 realm 列（ALTER 加的）。
    pk_part = ddl[ddl.upper().find('PRIMARY KEY'):] if 'PRIMARY KEY' in ddl.upper() else ''
    if 'realm' in pk_part.lower():
        return False

    try:
        # 先清掉可能残留的临时表。**这一步是必须的**（实测确认）：SQLite 的
        # 事务**不回滚 DDL** —— 在事务里 CREATE TABLE 之后即使抛异常回滚，
        # 那张表依然留在库里。于是只要迁移失败过一次，下次的 CREATE TABLE
        # 就会因重名失败，形成「每次启动都失败、统计永远修不好」的死循环。
        # 幂等的前提是能重来，所以先把上次的残骸清掉。
        conn.execute('DROP TABLE IF EXISTS usage_daily_new')
    except sqlite3.Error:
        pass

    try:
        with conn:  # 事务：任一步失败自动回滚
            conn.execute('''
                CREATE TABLE usage_daily_new (
                  day               TEXT    NOT NULL,
                  key_id            INTEGER NOT NULL,
                  model             TEXT    NOT NULL,
                  requests          INTEGER NOT NULL DEFAULT 0,
                  prompt_tokens     INTEGER NOT NULL DEFAULT 0,
                  completion_tokens INTEGER NOT NULL DEFAULT 0,
                  credit            REAL    NOT NULL DEFAULT 0,
                  -- 缓存两列与费用（issue #380）必须一起建：这张新表**替换**旧表，
                  -- 漏掉哪一列，迁移完成后那一列就彻底没了（后续写入直接报
                  -- 「no such column」，而统计是旁路，只会静默失败）。
                  cache_hit_tokens  INTEGER NOT NULL DEFAULT 0,
                  cache_miss_tokens INTEGER NOT NULL DEFAULT 0,
                  cost              REAL,
                  realm             TEXT    NOT NULL DEFAULT 'cn',
                  PRIMARY KEY (day, key_id, model, realm)
                )
            ''')
            conn.execute('''
                INSERT OR REPLACE INTO usage_daily_new
                  (day, key_id, model, requests, prompt_tokens, completion_tokens, credit,
                   cache_hit_tokens, cache_miss_tokens, cost, realm)
                SELECT day, key_id, model, requests, prompt_tokens, completion_tokens,
                       credit,
                       -- 旧库没有这两列：给 0（「未采集」），费用保持 NULL（算不出），
                       -- 而不是 0 元。补历史请用统计页的「重建用量」。
                       COALESCE(cache_hit_tokens, 0), COALESCE(cache_miss_tokens, 0), cost,
                       realm
                FROM usage_daily
            ''')
            conn.execute('DROP TABLE usage_daily')
            conn.execute('ALTER TABLE usage_daily_new RENAME TO usage_daily')
        logger.info('usage_daily 主键已迁移为四列（含 realm），历史数据已保留')
        return True
    except sqlite3.Error as exc:
        # 迁移失败不阻断启动（服务照常跑，统计在下次启动重试）——起不来比统计
        # 不准严重得多。但**必须留下 error 级日志**：这个缺陷当初之所以拖了
        # 好几个版本才被发现，正是因为它的表现是静默的（统计冻结、页面看不出
        # 异常）。迁移再失败一次不能还是没人知道。
        logger.error(
            'usage_daily 主键迁移失败，用量统计将无法累计（历史数据未受影响，'
            '重启会重试）：%s', exc,
        )
        try:
            conn.execute('DROP TABLE IF EXISTS usage_daily_new')
        except sqlite3.Error:
            pass
        return False


def query(sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
    with _lock:
        return list(connect().execute(sql, tuple(args)).fetchall())


def query_one(sql: str, args: Iterable[Any] = ()) -> sqlite3.Row | None:
    with _lock:
        return connect().execute(sql, tuple(args)).fetchone()


def execute(sql: str, args: Iterable[Any] = ()) -> int:
    with _lock:
        conn = connect()
        try:
            cur = conn.execute(sql, tuple(args))
        except Exception:
            # 失败必须回滚：sqlite3 在 execute 抛错时**不会**自动结束隐式事务，
            # 连接上会留着写锁 —— 之后所有写操作都变成 "database is locked"
            # （实测：一个 UNIQUE 冲突就能让整个进程的后续写入卡死）。
            # 这条是既有缺陷，唯一索引只是让它变得容易复现。
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise
        conn.commit()
        return int(cur.lastrowid or 0)


def executemany(sql: str, seq: Iterable[Iterable[Any]]) -> None:
    with _lock:
        conn = connect()
        try:
            conn.executemany(sql, [tuple(x) for x in seq])
        except Exception:
            # 同 execute：失败不回滚会让写锁挂在连接上
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise
        conn.commit()


# ── settings ─────────────────────────────────────────────
def get_setting(key: str, default: Any = None) -> Any:
    row = query_one('SELECT value FROM settings WHERE key = ?', (key,))
    if not row:
        return default
    try:
        return json.loads(row['value'])
    except Exception:
        return default


# ── 账号备注（issue #67）────────────────────────────────
#
# 备注按 **uid** 关联，不按文件名：临时停用会把文件改成 `.disabled`，按文件名存
# 会让备注在停用/启用之间丢掉。调用方负责先解析出 uid（见 accounts 路由）。
def set_account_note(uid: str, note: str) -> None:
    execute(
        'INSERT INTO account_notes(uid, note, updated_at) VALUES(?, ?, ?) '
        'ON CONFLICT(uid) DO UPDATE SET note = excluded.note, updated_at = excluded.updated_at',
        (str(uid), str(note), int(time.time())),
    )


def delete_account_note(uid: str) -> None:
    execute('DELETE FROM account_notes WHERE uid = ?', (str(uid),))


def account_notes() -> dict[str, str]:
    """全部备注 {uid: note}。账号列表一次取回，避免按账号逐条查。"""
    return {str(r['uid']): str(r['note']) for r in query('SELECT uid, note FROM account_notes')}


def account_added_times(directory: Path | str) -> dict[str, float]:
    return {r['uid']: r['added_at'] for r in query(
        'SELECT uid, added_at FROM account_additions WHERE scope=?',
        (str(Path(directory).resolve()),))}


def record_account_added(uid: str, directory: Path | str | None) -> None:
    execute('''INSERT INTO account_additions(scope,uid,added_at) VALUES(?,?,?)
        ON CONFLICT(scope,uid) DO UPDATE SET added_at=excluded.added_at''',
        (str(Path(directory or config.AUTH_DIR).resolve()), str(uid), time.time()))


def move_account_added(uid: str, source: Path, target: Path) -> None:
    with _lock:
        execute('''INSERT OR IGNORE INTO account_additions(scope,uid,added_at)
            SELECT ?,uid,added_at FROM account_additions WHERE scope=? AND uid=?''',
            (str(target.resolve()), str(source.resolve()), uid))
        execute('DELETE FROM account_additions WHERE scope=? AND uid=?', (str(source.resolve()), uid))


def set_setting(key: str, value: Any) -> None:
    execute(
        'INSERT INTO settings(key, value) VALUES(?, ?) '
        'ON CONFLICT(key) DO UPDATE SET value = excluded.value',
        (key, json.dumps(value, ensure_ascii=False)),
    )


def delete_setting(key: str) -> None:
    """Delete one JSON setting under the database lock."""
    execute('DELETE FROM settings WHERE key = ?', (key,))


def update_setting(key: str, updater: Any, default: Any = None) -> Any:
    """Atomic read-modify-write of a JSON setting (BEGIN IMMEDIATE).

    Used by cross-process merge-safe persistence: multiple managers/workers may
    update the same key concurrently without losing each other's entries.
    """
    with _lock:
        conn = connect()
        try:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT value FROM settings WHERE key = ?', (key,)).fetchone()
            current = default
            if row is not None:
                try:
                    current = json.loads(row['value'])
                except Exception:
                    current = default
            updated = updater(current)
            conn.execute(
                'INSERT INTO settings(key, value) VALUES(?, ?) '
                'ON CONFLICT(key) DO UPDATE SET value = excluded.value',
                (key, json.dumps(updated, ensure_ascii=False)),
            )
            conn.commit()
            return updated
        except Exception:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise


# ── 用量累计 ─────────────────────────────────────────────
@contextmanager
def recording_usage():
    """让一笔请求的日志写入和用量累计处于同一记账范围，避免在两者之间重建。

    仅供同步记账使用。先取记账锁，再由各条 SQL 短暂获取数据库锁。
    """
    with _usage_lock:
        yield


def bump_usage(
    key_id: int,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    credit: float | None = None,
    realm: str | None = None,
    cache_hit: int | None = None,
    cache_miss: int | None = None,
    ts: float | None = None,
    count_request: bool = True,
    mapped_model: str | None = None,
) -> None:
    """累计当日用量。credit 为本次真实扣费，缺省不计入（不按 0 记）。

    count_request=False 用于异步视频的“迟到用量补记”：请求数已在任务完成时
    记过，后续查询才带回 usage 时只补 token/credit，不再把请求数加一次。

    mapped_model 仅用于按实际调用的模型计价，统计仍按请求的 model 分组。
    realm（cn / global）由调用方按模型名前缀判定后传入；缺省归 cn
    （与 realm_of_model 的口径一致：无前缀即国内版）。

    cache_hit / cache_miss / ts（issue #380）：费用要按「命中价 / 未命中价」
    与「高峰 / 空闲」两个维度分别计价，所以这三样必须一起进来。**费用在这里
    算一次、按当时的价目与当时的时段落库**——事后调价不改历史账；同理，
    按天与按小时两张表拿的是同一个值，不会出现两处对不上。
    """
    day = day_of(ts)
    r = realm if realm in ('cn', 'global') else realm_of_model(model)
    cost = _estimate_cost(mapped_model or model, prompt_tokens, completion_tokens,
                          cache_hit, cache_miss, ts)
    hit = int(cache_hit or 0)
    miss = int(cache_miss or 0)
    request_delta = 1 if count_request else 0
    execute(
        'INSERT INTO usage_daily(day, key_id, model, requests, prompt_tokens, completion_tokens, '
        'credit, cache_hit_tokens, cache_miss_tokens, cost, realm) '
        'VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
        'ON CONFLICT(day, key_id, model, realm) DO UPDATE SET '
        '  requests = requests + excluded.requests, '
        '  prompt_tokens = prompt_tokens + excluded.prompt_tokens, '
        '  completion_tokens = completion_tokens + excluded.completion_tokens, '
        '  credit = credit + excluded.credit, '
        '  cache_hit_tokens = cache_hit_tokens + excluded.cache_hit_tokens, '
        '  cache_miss_tokens = cache_miss_tokens + excluded.cache_miss_tokens, '
        # cost 为 NULL 表示算不出（模型没收录价目）：累加时把 NULL 当 0，
        # 但**只有当整行都没价时才保持 NULL** —— 用 COALESCE 两边兜住，
        # 否则一条没价的行会把当天合计变成 NULL（显示「—」而不是已算出的金额）。
        # 两边都没价时保持 NULL（「算不出」），不能变成 0（「免费」）
        '  cost = CASE WHEN cost IS NULL AND excluded.cost IS NULL THEN NULL '
        'ELSE COALESCE(cost, 0) + COALESCE(excluded.cost, 0) END',
        (day, key_id, model, request_delta, prompt_tokens, completion_tokens, float(credit or 0),
         hit, miss, cost, r),
    )
    # 同一份数据的**小时**维度，给「今日」趋势图用。两处必须一起写：只写一处
    # 就会出现「卡片有数、小时图没有」或反过来的分歧（口径一致性见建表注释）。
    execute(
        'INSERT INTO usage_hourly(day, hour, key_id, model, requests, prompt_tokens, '
        'completion_tokens, credit, cache_hit_tokens, cache_miss_tokens, cost, realm) '
        'VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
        'ON CONFLICT(day, hour, key_id, model, realm) DO UPDATE SET '
        '  requests = requests + excluded.requests, '
        '  prompt_tokens = prompt_tokens + excluded.prompt_tokens, '
        '  completion_tokens = completion_tokens + excluded.completion_tokens, '
        '  credit = credit + excluded.credit, '
        '  cache_hit_tokens = cache_hit_tokens + excluded.cache_hit_tokens, '
        '  cache_miss_tokens = cache_miss_tokens + excluded.cache_miss_tokens, '
        # 两边都没价时保持 NULL（「算不出」），不能变成 0（「免费」）
        '  cost = CASE WHEN cost IS NULL AND excluded.cost IS NULL THEN NULL '
        'ELSE COALESCE(cost, 0) + COALESCE(excluded.cost, 0) END',
        (day, hour_of(ts), key_id, model, request_delta, prompt_tokens, completion_tokens,
         float(credit or 0), hit, miss, cost, r),
    )


def _estimate_cost(model: str | None,
                   prompt_tokens: int | None,
                   completion_tokens: int | None,
                   cache_hit: int | None,
                   cache_miss: int | None,
                   ts: float | None) -> float | None:
    """按模型价目估算一次调用（元）。模型没收录价目时返回 None。

    延迟导入：pricing 反过来要 import db 读覆盖价目，顶层互相导入会成环。
    旁路计算，任何异常都不能影响请求本身——失败就返回 None（界面显示「—」）。
    """
    try:
        from .services import pricing
        return pricing.cost_of(model, prompt_tokens, completion_tokens,
                               cache_hit=cache_hit, cache_miss=cache_miss, ts=ts)
    except Exception:  # noqa: BLE001
        return None


def realm_of_model(model: str | None) -> str:
    """从模型名判定版本：上游的路由协议是 `cn:` / `global:` 前缀。

    为什么以模型名为准：网关把模型名原样转发给上游，由上游按前缀选择账号池
    ——所以「这次调用走的是哪个版本」完全由前缀决定，与调用方用哪个密钥无关。

    无前缀 → cn：存量客户端与历史数据都是这个形态（升级前只有一个版本），
    归到 cn 才能让它们落在原来的那一侧，不凭空改变历史归属。
    """
    m = str(model or '').strip().lower()
    if m.startswith('global:'):
        return 'global'
    return 'cn'


# ── 签到 / 保活记录 ──────────────────────────────────────
def add_checkin_log(
    uid: str,
    nickname: str,
    source: str,
    success: bool,
    code: int | None = None,
    message: str = '',
    kind: str = 'checkin',
    *,
    scope: str = '',
    realm: str = '',
) -> None:
    fields = (int(time.time()), uid or '', nickname or '', source, kind, int(bool(success)), code, message)
    try:
        execute(
            'INSERT INTO checkin_logs(ts, uid, nickname, source, kind, success, code, message, scope, realm) '
            'VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', (*fields, scope, realm if realm in ('cn', 'global') else ''),
        )
    except sqlite3.OperationalError as exc:
        # 升级尚未完成时仍保留审计记录，归属未知的记录不用于阻止签到。
        if 'checkin_logs has no column named realm' in str(exc):
            execute(
                'INSERT INTO checkin_logs(ts, uid, nickname, source, kind, success, code, message, scope) '
                'VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)', (*fields, scope),
            )
            return
        if 'checkin_logs has no column named scope' not in str(exc):
            raise
        execute(
            'INSERT INTO checkin_logs(ts, uid, nickname, source, kind, success, code, message) '
            'VALUES(?, ?, ?, ?, ?, ?, ?, ?)', fields,
        )


def checkin_done_since(ts_from: int, *, scope: str | None = None) -> dict[str, int]:
    """每个账号在 `ts_from` 之后**最近一次成功**签到的时刻（uid → ts）。

    没有记录的账号不出现在结果里，调用方用 `.get(uid)` 判空即可。

    为什么成功判定直接用 `success = 1` 而不看 code：签到侧把两种都记成成功——
    `0`（本次签到成功）与 `10001`（今天已签过）——而这两者对「今天签没签」是
    同一个答案。`-2`（账号不支持签到，如企业账号）与各种失败都是 `success = 0`，不会污染。
    换句话说：这里问的是「今天签到这件事有没有办成过」，不是「是谁办的」。

    仅取时间不取 code / source：界面要的是「签没签、什么时候签的」，多取列反而
    得为「同一 ts 多条」写去重。
    """
    if scope == '':
        return {}
    sql = ("SELECT uid, MAX(ts) AS ts FROM checkin_logs WHERE kind = 'checkin' "
           "AND success = 1 AND ts >= ? AND uid != '' ")
    args: tuple = (int(ts_from),)
    if scope is not None:
        sql += 'AND scope = ? '
        args += (scope,)
    try:
        rows = query(sql + 'GROUP BY uid', args)
    except sqlite3.OperationalError as exc:
        if scope is None or 'no such column: scope' not in str(exc):
            raise
        return {}
    return {str(r['uid']): int(r['ts']) for r in rows if r['ts'] is not None}


# days 参数的统一上限。**必须有上限**：超大整数在 SQLite 绑定时会溢出抛错
# （实测 /api/logs?days=999999999999999 返回 500）。db 层是唯一的收敛点，
# 在这里钳一次就覆盖了所有调用方（logs/stats/accounts 各处）。
_DAYS_MAX = 3650


def clamp_days(days: int | None) -> int | None:
    """把 days 钳到 [1, _DAYS_MAX]；None/非法值返回 None（= 不按时间过滤）。"""
    if days is None:
        return None
    try:
        d = int(days)
    except (TypeError, ValueError):
        return None
    return min(_DAYS_MAX, max(1, d))


def _checkin_where(uid: str | None = None, days: int | None = None) -> tuple[str, list[Any]]:
    where: list[str] = []
    args: list[Any] = []
    if uid:
        where.append('uid = ?')
        args.append(uid)
    d = clamp_days(days)
    if d:
        where.append('ts >= ?')
        args.append(int(time.time()) - d * 86400)
    return ((' WHERE ' + ' AND '.join(where)) if where else '', args)


def list_checkin_logs(
    limit: int = 200,
    uid: str | None = None,
    *,
    offset: int = 0,
    days: int | None = None,
) -> list[dict]:
    clause, args = _checkin_where(uid, days)
    rows = query(
        f'SELECT * FROM checkin_logs{clause} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?',
        (*args, min(2000, max(1, limit)), max(0, int(offset))),
    )
    return [
        {
            'id': r['id'],
            'ts': r['ts'],
            'uid': r['uid'],
            'nickname': r['nickname'],
            'source': r['source'],
            'kind': r['kind'],
            'realm': r['realm'] if 'realm' in r.keys() else '',
            'success': bool(r['success']),
            'code': r['code'],
            'message': r['message'],
        }
        for r in rows
    ]


def count_checkin_logs(uid: str | None = None, days: int | None = None) -> int:
    """当前筛选下的总条数（分页用；不传筛选即全量）。"""
    clause, args = _checkin_where(uid, days)
    row = query_one(f'SELECT COUNT(*) AS n FROM checkin_logs{clause}', args)
    return int(row['n']) if row else 0


def clear_checkin_logs() -> None:
    execute('DELETE FROM checkin_logs')


# ── 上游自动任务日志 ─────────────────────────────────────
def add_task_logs(entries: list[dict]) -> int:
    """批量写入自动任务日志，返回**实际新增**条数（重复的按 dedup_key 忽略）。

    用 `INSERT OR IGNORE` + `total_changes` 差值统计，避免反复采集同一批
    日志时把「已存在」也算成新增。
    """
    if not entries:
        return 0
    rows = [
        (
            int(e.get('ts') or 0),
            str(e.get('uid') or ''),
            str(e.get('kind') or ''),
            str(e.get('level') or 'ok'),
            int(e.get('credits') or 0),
            redact_log_text(e.get('message')),
            str(e.get('dedup_key') or ''),
            str(e.get('scope') or ''),
            e.get('realm') if e.get('realm') in ('cn', 'global') else '',
        )
        for e in entries
    ]
    with _lock:
        conn = connect()
        before = conn.total_changes
        conn.executemany(
            'INSERT OR IGNORE INTO task_logs(ts, uid, kind, level, credits, message, dedup_key, scope, realm) '
            'VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)',
            rows,
        )
        conn.commit()
        return conn.total_changes - before


def existing_task_log_keys(keys: list[str]) -> set[str]:
    """返回 `keys` 中**已经存在**于 task_logs 的 dedup_key 集合。

    采集器需要区分「这一批里哪些是新增行」：只有新增行才该交给预警分类器
    （issue #405 —— 容器日志尾部 3000 行里的历史失败行如果每 30 秒重放一次，
    用户确认/删除后预警都会「复活」）。dedup_key 是 UNIQUE，按批 IN 查询很轻。
    """
    wanted = [str(k) for k in keys if str(k or '')]
    if not wanted:
        return set()
    out: set[str] = set()
    with _lock:
        conn = connect()
        for i in range(0, len(wanted), 500):
            chunk = wanted[i:i + 500]
            placeholders = ','.join('?' * len(chunk))
            rows = conn.execute(
                f'SELECT dedup_key FROM task_logs WHERE dedup_key IN ({placeholders})',
                chunk,
            ).fetchall()
            out.update(str(r[0]) for r in rows)
    return out


def _clean(text: object, limit: int = 500) -> str:
    """把外部文本清成单行：去控制字符并截断。

    为什么必须做：登录取的用户名、网关记的 UA/路径都来自外部输入，若含换行
    就能在日志/审计里**伪造出额外的行**，污染排查与事后追溯。日志是给人看的，
    单行是硬要求。
    """
    t = str(text if text is not None else '')
    # 先按字符过滤控制字符（含 \r \n），再兜底替换残留的转义序列
    t = ''.join(ch for ch in t if ch >= ' ')
    t = t.replace(chr(13), ' ').replace(chr(10), ' ')
    return t[:limit]


def add_audit_log(actor: str, action: str, target: str = '',
                  detail: str = '', ip: str = '') -> None:
    """写一条管理端审计日志。由 security.audit 调用（那里已兜底异常）。"""
    execute(
        'INSERT INTO audit_logs(ts, actor, action, target, detail, ip) VALUES(?, ?, ?, ?, ?, ?)',
        (int(time.time()), _clean(actor, 64), _clean(action, 32),
         _clean(target, 128), _clean(detail, 500), _clean(ip, 64)),
    )


def list_audit_logs(limit: int = 200, offset: int = 0) -> list[dict]:
    rows = query(
        'SELECT * FROM audit_logs ORDER BY id DESC LIMIT ? OFFSET ?',
        (min(1000, max(1, limit)), max(0, int(offset))),
    )
    return [dict(r) for r in rows]


# 入站访问日志（ip_access_logs）保留的最大行数。
#
# 为什么必须有上限：这张表的写入点在网关鉴权**之前**（缺 token / token 无效
# 都会记一行），也就是**未鉴权可达**。此前它既无清洗也无上限、更没有清理机制，
# 于是任何匿名者都能用「无效 key + 超长 UA」反复写库把磁盘灌满，进而拖垮
# 管理端与上游（实测：2KB UA 每条约 1.3KB，百万请求约 2GB）。
#
# 取 2 万行：按每次拒绝一行估算足够回溯近期攻击，占用约几 MB；超出后按最旧丢弃
# （滚动窗口），写入成本是常数级的。
_IP_ACCESS_LOG_MAX = 20000

# 清理的触发间隔：不必每次写入都查一次 COUNT（那是一趟全表扫描）。
# 每 500 次写入检查一次，超限时一次删到上限以下，均摊成本可忽略。
_IP_ACCESS_LOG_CHECK_EVERY = 500
_ip_log_writes = 0


# 请求日志（request_logs）的保留期（天）。
#
# 为什么需要：这张表**每笔请求都写一行**（无条件，区别于用量汇总），线上实测
# 每天 1400+ 行。此前没有任何清理机制——`ip_access_logs` 有行数上限，它没有。
# 按当前速率一年约 50 万行、上百 MB，`/api/logs` 的查询与页面都会越来越慢。
#
# 取 90 天（部署层可用 WB_REQUEST_LOG_RETENTION_DAYS 覆盖，0 = 永久保留）：
# 统计页最长的展示窗口是 30 天（`_DAYS_MAX` 之外的实际用法），
# 「修复统计 / 重建统计」也只需覆盖到用量表还有意义的时段；再久的明细对用户
# 没有用途，而按月归档属于另一件事（真要长期留存应导出，不是留在大表里）。
#
# 注意与 `rebuild_usage_from_logs` 的关系：重建以 request_logs 为唯一依据，
# 删掉 90 天前的日志后，那段时期的用量统计**不能再重建**（现有数据不受影响，
# 只是无法重算）。这是刻意的：90 天前的用量早已定稿，不值得为它永久保留明细。
_REQUEST_LOG_RETAIN_DAYS = 90
# 实际取值以 config 为准（issue #492）：环境变量可在部署层覆盖，0 = 永久保留。
# 保留上面的常量作为兼容/测试默认值，不在 import 时把环境值冻结进 db 模块。
def _request_log_retention_days() -> int:
    days = getattr(config, 'REQUEST_LOG_RETENTION_DAYS', _REQUEST_LOG_RETAIN_DAYS)
    try:
        return max(0, int(days))
    except (TypeError, ValueError):
        return _REQUEST_LOG_RETAIN_DAYS


# 允许维护任务按 ts 清理的表。表名无法用占位符绑定，所以必须白名单；
# 新增一张表的保留策略时，这里也要显式加一行。
_PRUNE_TARGETS = frozenset({'request_logs', 'checkin_logs', 'account_risk_events'})


def prune_older_than(table: str, cutoff: int) -> int:
    """删除 ``table`` 中 ``ts < cutoff`` 的行，返回删除条数（issue #492）。

    与 `execute()` 不同，它返回 rowcount：维护任务需要把「清了多少」写进日志，
    而 `execute()` 返回的是 lastrowid（DELETE 恒为 0）。
    """
    if table not in _PRUNE_TARGETS:
        raise ValueError(f'不允许清理的表：{table}')
    with _lock:
        conn = connect()
        try:
            if table == 'account_risk_events':
                # 本地分组没有独立网关可重新同步。活动保护的最后一次事件同时是
                # 暂停状态，清理历史不能代替管理员解除复核。旧轮次仍按期清理。
                cur = conn.execute('''DELETE FROM account_risk_events WHERE ts < ? AND NOT (
                    operation='token_refresh' AND http_status=429 AND ts=last_failure_at
                    AND (needs_review=1 OR pause_until>?))''', (int(cutoff), int(time.time())))
            else:
                cur = conn.execute(f'DELETE FROM {table} WHERE ts < ?', (int(cutoff),))
        except Exception:
            # 同 execute()：失败必须回滚，否则写锁会一直挂在共享连接上。
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise
        conn.commit()
        return int(cur.rowcount)


# 清理间隔：按行数触发（每 2000 次写入检查一次），与 ip 日志同款思路——
# 不必每次写入都查一次。检查本身用索引列 ts，成本可忽略。
_REQUEST_LOG_CHECK_EVERY = 2000
_request_log_writes = 0


# 侧表保留策略（审计 2026-10-18）：这几张表以前只增不减。
#   · usage_hourly：每天 × 每密钥 × 每模型 × 24 行，长期跑会拖慢查询与备份；
#   · task_logs：采集器持续写入；
#   · audit_logs：**未认证路径也能写**（失败令牌会留痕），没有上限等于给了一个
#     填磁盘的入口（请求日志有 90 天保留，审计反而没有）。
_HOURLY_RETAIN_DAYS = 90
_TASK_LOG_RETAIN_DAYS = 90
_VIDEO_RESERVATION_RETAIN_DAYS = 90
_AUDIT_LOG_MAX_ROWS = 20000


def _prune_side_tables() -> None:
    """给只增不减的侧表加保留期 / 条数上限。旁路操作，失败绝不影响主流程。"""
    now = int(time.time())
    # 时钟早于保留期（测试桩把 time.time 打到 0、或系统钟异常）时没有可清理的旧
    # 数据；而 Windows 的 localtime 不接受负时间戳（OSError: Invalid argument）。
    if now <= _HOURLY_RETAIN_DAYS * 86400:
        return
    hourly_cutoff = time.strftime('%Y-%m-%d',
                                  time.localtime(now - _HOURLY_RETAIN_DAYS * 86400))
    task_cutoff = now - _TASK_LOG_RETAIN_DAYS * 86400
    video_cutoff = now - _VIDEO_RESERVATION_RETAIN_DAYS * 86400
    targets = [
        ('DELETE FROM usage_hourly WHERE day < ?', (hourly_cutoff,)),
        ('DELETE FROM task_logs WHERE ts < ?', (task_cutoff,)),
        # 占槽表只清理已终态且 token 已释放的旧记录；pending / TTL 内记录
        # 仍承担配额与对账职责，绝不能按时间一刀切删掉。
        ('DELETE FROM video_task_reservations WHERE ts < ? AND settled = 1 '
         'AND token_released = 1', (video_cutoff,)),
        # 保留最新 N 行：删除 id <= 第 N+1 新那行的 id；不足 N 行时子查询为 NULL，
        # `id <= NULL` 不成立，什么都不会删。
        ('DELETE FROM audit_logs WHERE id <= (SELECT id FROM audit_logs '
         'ORDER BY id DESC LIMIT 1 OFFSET ?)', (_AUDIT_LOG_MAX_ROWS,)),
    ]
    # request_account_matches 跟随请求日志的保留期；请求日志设为「永久」时
    # 匹配消费记录也不能先被清掉（否则同一上游事件可能被重新分配）。
    req_days = _request_log_retention_days()
    if req_days > 0:
        targets.insert(2, ('DELETE FROM request_account_matches WHERE ts < ?',
                           (now - req_days * 86400,)))
    for sql, args in targets:
        try:
            execute(sql, args)
        except Exception:  # noqa: BLE001
            pass


def _prune_request_logs(retention_days: int | None = None) -> int:
    """按保留期清理请求日志（滚动删除最旧的），顺手清理侧表。

    旁路操作：任何失败都不能影响写入本身（更不能影响转发）。
    返回真正删除的行数；``0 = 永久保留`` 时跳过时间清理，但侧表上限照常执行。
    """
    days = (_request_log_retention_days() if retention_days is None
            else max(0, int(retention_days)))
    removed = 0
    if days > 0:
        try:
            removed = prune_older_than(
                'request_logs', int(time.time()) - days * 86400)
        except Exception:  # noqa: BLE001
            pass
    _prune_side_tables()
    return removed


def _request_log_cost(fields: dict) -> float | None:
    """请求日志费用统一在这里补算，普通写入与视频结算共用同一口径。"""
    if 'cost' in fields:
        return fields.get('cost')
    return _estimate_cost(fields.get('mapped_model') or fields.get('model'),
                          fields.get('prompt_tokens'), fields.get('completion_tokens'),
                          fields.get('cache_hit_tokens'), fields.get('cache_miss_tokens'),
                          fields.get('ts'))


def _insert_request_log(conn: sqlite3.Connection, fields: dict) -> None:
    """在给定连接上插入一条请求日志；调用方负责事务与提交。"""
    protocol = str(fields.get('protocol') or 'chat')
    account = fields.get('account')
    settled = fields.get('settled')
    if settled is None:
        settled = 0 if protocol == 'video' and fields.get('task_id') else 1
    conn.execute(
        'INSERT INTO request_logs(ts, key_id, ip, model, mapped_model, status, '
        'prompt_tokens, completion_tokens, latency_ms, first_token_ms, first_frame_ms, ua, error, '
        'stream, credit, realm, account, cache_hit_tokens, cache_miss_tokens, '
        'cache_write_tokens, effort, channel, cost, account_expected, protocol, task_id, '
        'task_status, settled, reservation_id, video_upstream_id, account_upstream_id) '
        'VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (fields.get('ts'), fields.get('key_id'), fields.get('ip'),
         fields.get('model'), fields.get('mapped_model'), fields.get('status'),
         fields.get('prompt_tokens'), fields.get('completion_tokens'),
         fields.get('latency_ms'), fields.get('first_token_ms'),
         fields.get('first_frame_ms'), fields.get('ua'),
         redact_log_error(fields.get('error')), fields.get('stream'), fields.get('credit'),
         fields.get('realm'), clean_account_label(account) if account is not None else None,
         fields.get('cache_hit_tokens'),
         fields.get('cache_miss_tokens'), fields.get('cache_write_tokens'),
         fields.get('effort'), fields.get('channel'), _request_log_cost(fields),
         fields.get('account_expected'), protocol, _clean(fields.get('task_id'), 256),
         _clean(fields.get('task_status'), 32), int(bool(settled)),
         _clean(fields.get('reservation_id'), 64) or None,
         fields.get('video_upstream_id'), fields.get('account_upstream_id')),
    )


def add_request_log(**fields: object) -> None:
    """写一条请求日志，并按保留期做滚动清理。

    参数用 kwargs（调用方能按名字传，列多时不易错位），但**传给 SQLite 时必须
    展开成位置元组**：直接塞 dict 会把它当成单个参数，于是键名被当值写进库。
    """
    global _request_log_writes
    with _lock:
        conn = connect()
        try:
            _insert_request_log(conn, fields)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    _request_log_writes += 1
    if _request_log_writes >= _REQUEST_LOG_CHECK_EVERY:
        _request_log_writes = 0
        _prune_request_logs()


def _release_video_token_locked(conn: sqlite3.Connection, key_id: int,
                                reservation_id: str | None) -> None:
    """释放占槽的 1 token；同一个 reservation 只允许释放一次。"""
    rid = _clean(reservation_id, 64)
    if not rid:
        return
    cur = conn.execute(
        'UPDATE video_task_reservations SET token_released = 1 '
        'WHERE id = ? AND key_id = ? AND token_released = 0', (rid, key_id))
    if cur.rowcount:
        conn.execute(
            'UPDATE api_keys SET reserved_video_tokens = '
            'MAX(0, COALESCE(reserved_video_tokens, 0) - 1) WHERE id = ?', (key_id,))


def reserve_video_task(*, reservation_id: str, key_id: int, max_pending: int,
                       ts: int, ip: str = '', model: str = '', mapped_model: str = '',
                       ua: str | None = None, upstream_id: int | None = None,
                       submit_deadline: int | None = None) -> str:
    """原子占一个视频槽并预留 1 token；返回 ok / task_limit / 拒绝码。

    上限同时统计「已拿到 task_id 的 pending 日志」与「还在等上游回执的占槽」，
    因此并发提交、丢回执和重启都不会绕过每 Key 上限。token 配额也在同一
    事务里复查，避免多个请求在 validate 后同时穿过最后一个余额槽位。
    """
    rid = _clean(reservation_id, 64)
    try:
        kid = int(key_id)
    except (TypeError, ValueError):
        return False
    if not rid or kid <= 0:
        return 'task_limit'
    with _lock:
        conn = connect()
        try:
            conn.execute('BEGIN IMMEDIATE')
            key_row = conn.execute(
                'SELECT quota, used_tokens, daily_quota, daily_used_tokens, '
                'daily_used_day, reserved_video_tokens FROM api_keys WHERE id = ?',
                (kid,),
            ).fetchone()
            if key_row is None:
                conn.commit()
                return 'task_limit'
            reserved_now = int(key_row['reserved_video_tokens'] or 0)
            if key_row['quota'] and int(key_row['used_tokens'] or 0) + reserved_now >= int(key_row['quota']):
                conn.commit()
                return 'quota_exhausted'
            daily_used = (int(key_row['daily_used_tokens'] or 0)
                          if key_row['daily_used_day'] == day_of(ts) else 0)
            if key_row['daily_quota'] and daily_used + reserved_now >= int(key_row['daily_quota']):
                conn.commit()
                return 'daily_quota_exhausted'
            if max_pending > 0:
                pending = conn.execute(
                    "SELECT COUNT(*) FROM request_logs WHERE key_id = ? "
                    "AND COALESCE(protocol, 'chat') = 'video' AND COALESCE(settled, 0) = 0",
                    (kid,),
                ).fetchone()[0]
                reserved = conn.execute(
                    'SELECT COUNT(*) FROM video_task_reservations '
                    'WHERE key_id = ? AND settled = 0', (kid,),
                ).fetchone()[0]
                if int(pending) + int(reserved) >= max_pending:
                    conn.commit()
                    return 'task_limit'
            conn.execute(
                'INSERT INTO video_task_reservations '
                '(id, key_id, ts, ip, model, mapped_model, ua, upstream_id, submit_deadline, task_status) '
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 'submitting')",
                (rid, kid, int(ts), _clean(ip, 64), _clean(model, 128),
                 _clean(mapped_model, 128), _clean(ua, 512), upstream_id, submit_deadline),
            )
            conn.execute(
                'UPDATE api_keys SET reserved_video_tokens = '
                'COALESCE(reserved_video_tokens, 0) + 1 WHERE id = ?', (kid,))
            conn.commit()
            return 'ok'
        except Exception:
            conn.rollback()
            raise


def attach_video_task(*, reservation_id: str, key_id: int, task_id: str,
                      task_status: str, ts: int, status: int, latency: int,
                      error: str | None = None, account: str | None = None,
                      account_expected: bool = True) -> str:
    """把占槽绑定到上游 task_id，返回 attached / duplicate / expired。

    这里只创建 pending 逻辑记录；终态与用量仍由 settle_video_request_log 唯一
    记账，避免提交回执同时到达时出现两条 usage。
    """
    rid = _clean(reservation_id, 64)
    tid = _clean(task_id, 256)
    if not rid or not tid:
        return 'expired'
    with _lock:
        conn = connect()
        try:
            conn.execute('BEGIN IMMEDIATE')
            slot = conn.execute(
                'SELECT * FROM video_task_reservations WHERE id = ? AND key_id = ? '
                'AND settled = 0', (rid, int(key_id)),
            ).fetchone()
            if slot is None:
                conn.commit()
                return 'expired'
            exists = conn.execute(
                "SELECT id, settled FROM request_logs WHERE key_id = ? AND task_id = ? "
                "AND COALESCE(protocol, 'chat') = 'video' LIMIT 1",
                (int(key_id), tid),
            ).fetchone()
            conn.execute(
                'UPDATE video_task_reservations SET task_id = ?, task_status = ?, '
                'settled = 1, error = ? WHERE id = ?',
                (tid, _clean(task_status, 32), redact_log_error(error or None), rid))
            if exists is not None:
                # 上游极端情况下重复返回同一 task_id：保留旧账，不重开 pending。
                _release_video_token_locked(conn, int(key_id), rid)
                conn.commit()
                return 'duplicate'
            _insert_request_log(conn, {
                'ts': int(ts), 'key_id': int(key_id), 'ip': slot['ip'],
                'model': slot['model'], 'mapped_model': slot['mapped_model'],
                'realm': realm_of_model(slot['mapped_model'] or slot['model']),
                'status': int(status), 'latency_ms': int(latency),
                'ua': slot['ua'], 'error': error, 'account': account,
                'account_expected': int(account_expected), 'protocol': 'video', 'task_id': tid,
                'task_status': task_status, 'settled': 0,
                'reservation_id': rid, 'video_upstream_id': slot['upstream_id'],
                'account_upstream_id': slot['upstream_id'] or 0,
            })
            conn.commit()
            return 'attached'
        except Exception:
            conn.rollback()
            raise


def release_video_reservation(reservation_id: str, key_id: int,
                              *, error: str, ts: int | None = None) -> bool:
    """提交失败 / 超时时终态化占槽并释放 token，可重复调用。"""
    rid = _clean(reservation_id, 64)
    if not rid:
        return False
    with _lock:
        conn = connect()
        try:
            conn.execute('BEGIN IMMEDIATE')
            cur = conn.execute(
                'UPDATE video_task_reservations SET settled = 1, error = ?, '
                "task_status = 'submission_failed' WHERE id = ? AND key_id = ? AND settled = 0",
                (redact_log_text(error), rid, int(key_id)))
            changed = bool(cur.rowcount)
            if changed:  # 对账读取后可能已收到回执，此时预留由任务结算释放。
                _release_video_token_locked(conn, int(key_id), rid)
            conn.commit()
            return changed
        except Exception:
            conn.rollback()
            raise


def due_video_tasks(*, now: int, ttl: int, limit: int = 25) -> list[dict]:
    """取最久未被对账的未结算任务与占槽；后台每批有界，避免拖住事件循环。

    只按 ts 取最老的一批会让长期 pending 的任务占住每轮名额，后面已完成的任务
    永远轮不到（每轮都是同一批前 25 条）。这里按上次对账时间轮转：每批取出后
    立即更新 checked_at，下一轮先轮到没查过/更久没查过的任务；返回行数仍受
    limit 限制，查询与标记在同一事务里完成。
    """
    lim = max(1, int(limit))
    stamp = int(now)
    with _lock:
        conn = connect()
        try:
            conn.execute('BEGIN IMMEDIATE')
            logs = conn.execute(
                "SELECT id, key_id, task_id, ts, model, mapped_model, ip, ua, "
                'reservation_id, video_upstream_id FROM request_logs '
                "WHERE COALESCE(protocol, 'chat') = 'video' AND COALESCE(settled, 0) = 0 "
                "AND task_id IS NOT NULL AND task_id <> '' "
                'ORDER BY COALESCE(video_checked_at, 0) ASC, ts ASC, id ASC LIMIT ?',
                (lim,),
            ).fetchall()
            slots = conn.execute(
                'SELECT id, key_id, ts, ip, model, mapped_model, ua, upstream_id '
                'FROM video_task_reservations WHERE settled = 0 '
                'AND (submit_deadline IS NULL OR submit_deadline <= ?) '
                'ORDER BY COALESCE(checked_at, 0) ASC, ts ASC, id ASC LIMIT ?',
                (stamp, lim),
            ).fetchall()
            if logs:
                ids = [int(r['id']) for r in logs]
                marks = ','.join('?' * len(ids))
                conn.execute(
                    f'UPDATE request_logs SET video_checked_at = ? WHERE id IN ({marks})',
                    (stamp, *ids),
                )
            if slots:
                ids = [str(r['id']) for r in slots]
                marks = ','.join('?' * len(ids))
                conn.execute(
                    f'UPDATE video_task_reservations SET checked_at = ? WHERE id IN ({marks})',
                    (stamp, *ids),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return ([dict(r) for r in logs]
            + [dict(r, task_id='', video_upstream_id=r['upstream_id']) for r in slots])


def settle_video_request_log(**fields: object) -> bool:
    """原子地把视频任务从 pending 补记为终态，返回是否首次赢得结算权。

    同把密钥的同一 task_id 只有一条逻辑记录（见唯一索引）。并发轮询/下载时，
    `BEGIN IMMEDIATE` 让只有一个进程能把 settled 从 0 改成 1；后续调用直接
    返回 False，调用方据此避免重复累计密钥额度与 usage_daily。
    """
    key_id = fields.get('key_id')
    task_id = _clean(fields.get('task_id'), 256)
    try:
        key_id = int(key_id)
    except (TypeError, ValueError):
        return False
    if key_id <= 0 or not task_id:
        return False
    with _lock:
        conn = connect()
        try:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute(
                "SELECT * FROM request_logs WHERE key_id = ? AND task_id = ? "
                "AND COALESCE(protocol, 'chat') = 'video' LIMIT 1",
                (key_id, task_id),
            ).fetchone()
            if row is not None and int(row['settled'] or 0):
                conn.commit()
                return False
            if row is None:
                payload = dict(fields)
                payload.update(key_id=key_id, task_id=task_id, protocol='video', settled=1,
                               realm=realm_of_model(fields.get('mapped_model') or fields.get('model')))
                _insert_request_log(conn, payload)
            else:
                # 查询回执可能没有 model；空值不覆盖提交时已记录的名字。
                updates = {
                    'ts': fields.get('ts') or int(time.time()),
                    'realm': row['realm'] or realm_of_model(row['mapped_model'] or fields.get('mapped_model')
                                                            or row['model'] or fields.get('model')),
                    'status': fields.get('status') if fields.get('status') is not None else row['status'],
                    'latency_ms': fields.get('latency_ms') if fields.get('latency_ms') is not None else row['latency_ms'],
                    'error': redact_log_error(fields.get('error')),
                    'prompt_tokens': fields.get('prompt_tokens') or 0,
                    'completion_tokens': fields.get('completion_tokens') or 0,
                    'credit': fields.get('credit'),
                    'account': clean_account_label(fields.get('account') or row['account']) or None,
                    'task_status': _clean(fields.get('task_status'), 32) or row['task_status'],
                    'settled': 1,
                }
                if fields.get('model'):
                    updates['model'] = _clean(fields.get('model'), 128)
                if fields.get('mapped_model'):
                    updates['mapped_model'] = _clean(fields.get('mapped_model'), 128)
                assignments = ', '.join(f'{name} = ?' for name in updates)
                conn.execute(f'UPDATE request_logs SET {assignments} WHERE id = ?',
                             (*updates.values(), row['id']))
                _release_video_token_locked(conn, key_id, row['reservation_id'])
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise


def enrich_video_request_log_usage(
    key_id: int, task_id: str, prompt_tokens: int, completion_tokens: int, credit: float | None,
) -> tuple[int, int, int, float | None] | None:
    """返回原结算时间、此次实际补记的输入、输出与积分。无新增则返回 None。

    多次轮询可能逐步补齐 usage。必须在同一事务里确定增量，否则调用方
    根据最新回执全量累计时，会把之前结算过的字段再计一次。
    """
    with _lock:
        conn = connect()
        try:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute(
                "SELECT * FROM request_logs WHERE key_id = ? AND task_id = ? "
                "AND COALESCE(protocol, 'chat') = 'video' AND settled = 1 "
                "AND task_status = 'completed' LIMIT 1",
                (key_id, _clean(task_id, 256)),
            ).fetchone()
            if row is None:
                conn.commit()
                return None
            updates: dict[str, object] = {}
            if prompt_tokens and int(row['prompt_tokens'] or 0) == 0:
                updates['prompt_tokens'] = int(prompt_tokens)
            if completion_tokens and int(row['completion_tokens'] or 0) == 0:
                updates['completion_tokens'] = int(completion_tokens)
            if credit and float(row['credit'] or 0) == 0:
                updates['credit'] = float(credit)
            if not updates:
                conn.commit()
                return None
            assignments = ', '.join(f'{name} = ?' for name in updates)
            conn.execute(f'UPDATE request_logs SET {assignments} WHERE id = ?',
                         (*updates.values(), row['id']))
            conn.commit()
            return (row['ts'], prompt_tokens if 'prompt_tokens' in updates else 0,
                    completion_tokens if 'completion_tokens' in updates else 0,
                    credit if 'credit' in updates else None)
        except Exception:
            conn.rollback()
            raise


def update_video_task_status(key_id: int, task_id: str, task_status: str,
                             *, error: str | None = None) -> int:
    """更新未结算视频任务的状态快照；不产生第二条请求日志。"""
    with _lock:
        conn = connect()
        try:
            cur = conn.execute(
                "UPDATE request_logs SET task_status = ?, error = ? "
                "WHERE key_id = ? AND task_id = ? AND COALESCE(protocol, 'chat') = 'video' "
                "AND COALESCE(settled, 0) = 0",
                (_clean(task_status, 32), redact_log_error(error or None), key_id,
                 _clean(task_id, 256)),
            )
            conn.commit()
            return int(cur.rowcount)
        except Exception:
            conn.rollback()
            raise


def record_video_task_error(key_id: int, task_id: str, error: str | None) -> int:
    """只更新视频逻辑记录的 error 字段，不改变任务状态与结算标记。

    用于内容流已开始后才发生的下载错误（例如实际字节超限）：任务可能早已
    completed，但仍需在请求日志里留下这次转发失败的事实。
    """
    with _lock:
        conn = connect()
        try:
            cur = conn.execute(
                "UPDATE request_logs SET error = ? WHERE key_id = ? AND task_id = ? "
                "AND COALESCE(protocol, 'chat') = 'video'",
                (redact_log_error(error or None), key_id, _clean(task_id, 256)),
            )
            conn.commit()
            return int(cur.rowcount)
        except Exception:
            conn.rollback()
            raise


def video_task_settled(key_id: int, task_id: str) -> bool:
    """视频任务是否已结算；查不到记录时按未结算处理，让下载口可自愈补记。"""
    row = query_one(
        "SELECT settled FROM request_logs WHERE key_id = ? AND task_id = ? "
        "AND COALESCE(protocol, 'chat') = 'video' LIMIT 1",
        (key_id, _clean(task_id, 256)),
    )
    return bool(row and int(row['settled'] or 0))


# ── 测试台（无 API Key）的视频记录 ──────────────────────────────────────────
#
# 测试台用管理员登录态直连上游，没有 `key_id`。而 `idx_logs_video_task` 这个唯一
# 索引按 `(key_id, task_id)` 去重，SQLite 把 NULL 视为互不相等 —— 也就是说**无密钥
# 的视频记录不受那条索引约束**，同 task_id 可以有多条。所以下面这组函数不靠索引，
# 一律用「取最新一条同 task_id 的无密钥记录」定位，结算仍然走 `BEGIN IMMEDIATE`
# 保证并发轮询/下载只有一个进程赢得结算权（与带密钥那条路径同一套语义）。


def _studio_video_row(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM request_logs WHERE key_id IS NULL AND task_id = ? "
        "AND COALESCE(protocol, 'chat') = 'video' ORDER BY id DESC LIMIT 1",
        (_clean(task_id, 256),),
    ).fetchone()


def studio_video_log_settled(task_id: str) -> bool:
    """测试台视频任务是否已结算；查不到记录按未结算处理，让下载口可自愈补记。"""
    row = query_one(
        "SELECT settled FROM request_logs WHERE key_id IS NULL AND task_id = ? "
        "AND COALESCE(protocol, 'chat') = 'video' ORDER BY id DESC LIMIT 1",
        (_clean(task_id, 256),),
    )
    return bool(row and int(row['settled'] or 0))


def settle_studio_video_log(**fields: object) -> bool:
    """原子地把测试台视频任务补记为终态，返回是否**首次**赢得结算权。

    与 `settle_video_request_log` 的差别只有归属（`key_id` 恒为 NULL）与定位方式，
    语义一致：重复轮询 / 下载不会重复记账。测试台没有密钥额度与 `usage_daily` 可累计，
    所以这里只维护 `request_logs` 这一条逻辑记录。
    """
    task_id = _clean(fields.get('task_id'), 256)
    if not task_id:
        return False
    with _lock:
        conn = connect()
        try:
            conn.execute('BEGIN IMMEDIATE')
            row = _studio_video_row(conn, task_id)
            if row is not None and int(row['settled'] or 0):
                conn.commit()
                return False
            if row is None:
                payload = dict(fields)
                payload.update(key_id=None, task_id=task_id, protocol='video', settled=1,
                               realm=realm_of_model(fields.get('mapped_model') or fields.get('model')))
                _insert_request_log(conn, payload)
            else:
                updates = {
                    'ts': fields.get('ts') or int(time.time()),
                    'status': fields.get('status') if fields.get('status') is not None else row['status'],
                    'latency_ms': fields.get('latency_ms') if fields.get('latency_ms') is not None else row['latency_ms'],
                    'error': redact_log_error(fields.get('error')),
                    'prompt_tokens': fields.get('prompt_tokens') or 0,
                    'completion_tokens': fields.get('completion_tokens') or 0,
                    'credit': fields.get('credit'),
                    'account': clean_account_label(fields.get('account') or row['account']) or None,
                    'task_status': _clean(fields.get('task_status'), 32) or row['task_status'],
                    'settled': 1,
                }
                # 复查回执可能只带裸名，不能覆盖提交时指定的域。没有本地提交
                # 记录、先遇到查询失败时，才根据终态回执补回模型和版本。
                if not row['model'] and fields.get('model'):
                    updates['model'] = _clean(fields.get('model'), 128)
                    updates['realm'] = realm_of_model(row['mapped_model'] or updates['model'])
                    updates['account_expected'] = fields.get('account_expected', 1)
                assignments = ', '.join(f'{name} = ?' for name in updates)
                conn.execute(f'UPDATE request_logs SET {assignments} WHERE id = ?',
                             (*updates.values(), row['id']))
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise


def update_studio_video_status(task_id: str, task_status: str,
                               *, error: str | None = None) -> int:
    """更新测试台视频任务的状态快照；不产生第二条请求日志。"""
    with _lock:
        conn = connect()
        try:
            cur = conn.execute(
                "UPDATE request_logs SET task_status = ?, error = ? "
                "WHERE key_id IS NULL AND task_id = ? AND COALESCE(protocol, 'chat') = 'video' "
                "AND COALESCE(settled, 0) = 0",
                (_clean(task_status, 32), redact_log_error(error or None),
                 _clean(task_id, 256)),
            )
            conn.commit()
            return int(cur.rowcount)
        except Exception:
            conn.rollback()
            raise


# 账号回填的匹配窗口（秒）。
#
# 上游日志的时间戳是「请求结束」时刻，与本端 `request_logs.ts` 同义（也在
# 请求结束时取的 `int(time.time())`），所以能直接比。实测两者相差 < 1 秒
# （RTT + 双方时钟），窗口给 3 秒覆盖慢链路与时钟漂移。
# 它只管「窗口里挑哪条」；窗口够不着的情形见 _ACCOUNT_LAG_WINDOW。
_ACCOUNT_MATCH_WINDOW = 3

# 面板这边流收尾晚于上游时（客户端迟迟不读完流），请求行落在 ±3 秒窗口之外，
# 最多往后找这么多秒。实测 4276 对真实配对里 96% 相差不到 1 秒，约 0.4% 超过
# 3 秒，最远的 46 秒。这个窗口只决定往后找多久，真正认请求的是 token 数与开始时刻。
_ACCOUNT_LAG_WINDOW = 120

# 开始时刻的容差（秒）：两边的秒级时间戳各自截断了不到 1 秒。
_START_SLACK = 2.5


def _pick_account_row(rows, total_ms, tok: int | None = None):
    """从候选行里挑出唯一最可能的一条；不确定就返回 None。

    原先的规则是「时间距离最近者，等距就放弃」。放弃本身是对的（v2.11.10 修
    「相邻请求显示别人的账号」时定的安全边界），但判据只有「模型 + 秒级时间
    戳」，而秒级时间戳在**同秒并发**时必然等距 —— 同一秒到达两条同模型请求，
    两边距离都是 0，于是这批记录永久留在 account IS NULL，界面一直提示
    「存在超过 60 秒仍未回填账号的近期请求」。

    这里给等距分支补一个确定性判据：上游日志行的 `total=20.1s` 与本端
    `request_logs.latency_ms` 是**同一请求的同一个量**（总耗时），精度远高于
    秒级时间戳。于是：

      · 时间距离不等距 → 仍取最近者（原语义，完全不变）；
      · 等距且带耗时  → 取 |total_ms - latency_ms| 最小者，唯一胜出才填；
      · 连耗时都分不开 → 返回 None，继续保持不猜。

    `rows` 已按 (distance, id) 排序。并列的候选可能多于两条，因此要把整个
    并列集合纳入比较，而不是只看前两条。

    `tok` 是上游行里的 completion tokens（有则传），比耗时更硬：两条并发请求各自
    的耗时也可以相等，token 数却几乎不会。所以先只在 token 数相等的行里挑；没有
    相等的时只剩「用量未知」（0/NULL）的行可以照旧猜——token 数不同且非零的行
    一定是别的请求，不能碰。
    """
    if not rows:
        return None
    if tok:
        same = [r for r in rows if r['completion_tokens'] == tok]
        rows = same or [r for r in rows if not r['completion_tokens']]
        if not rows:
            return None
    best = rows[0]
    if len(rows) == 1:
        return best
    tied = [r for r in rows if r['distance'] == best['distance']]
    if len(tied) == 1:
        return best
    if total_ms is None:
        return None
    scored = []
    for r in tied:
        lat = r['latency_ms']
        if lat is None:
            continue
        scored.append((abs(int(lat) - int(total_ms)), r))
    if not scored:
        return None
    scored.sort(key=lambda item: (item[0], item[1]['id']))
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        return None
    return scored[0][1]


def _account_model_queries(model: str, *, media: bool = False) -> Iterable[tuple[str, tuple[str, ...]]]:
    """按优先级生成固定 SQL 条件和绑定值，普通、延迟和无账号事件共用。

    v2.12.7 的限定国内版密钥会把裸名补成 cn:x 后转发，日志仍记 x。
    带域事件只比对实际转发的名字：别名 x 可能指向 global:x，不能让 cn:x
    通过原始请求名命中它。历史行没有映射名时才取原名。
    """
    if media and ':' not in model:
        # 上游媒体流水记的是去掉域前缀的模型名。按实际转发名比对，不能让已被
        # 映射去其他模型的别名参与匹配。多个域的候选仍需按时间和耗时消歧。
        yield "COALESCE(NULLIF(r.mapped_model, ''), r.model) IN (?, ?, ?)", (
            model, f'cn:{model}', f'global:{model}')
        return
    if not model.startswith(('cn:', 'global:')):
        # 无前缀聊天事件沿用原来的别名兼容规则。
        yield '(r.mapped_model = ? OR r.model = ?)', (model, model)
        return
    effective = "COALESCE(NULLIF(r.mapped_model, ''), r.model) = ?"
    yield effective, (model,)
    bare = model.partition(':')[2]
    # 与网关补前缀的条件一致；空后缀和嵌套前缀不能触发回退。
    if bare and bare == bare.strip() and ':' not in bare:
        yield effective, (bare,)


def _account_candidates(conn: sqlite3.Connection, ts: int, model: str, entry: dict, *,
                        no_account: bool = False) -> list[sqlite3.Row]:
    """某个上游事件的候选请求行：±3 秒、同模型、本该有账号、还没被事件占用。

    按 (距离, id) 排序。回填（`attach_request_accounts`）与无账号标记
    （`mark_no_account_requests`）共用这一条候选规则，两种事件看到的「这是谁的
    请求」因此是同一批行；差别只在 `no_account` 多收紧的两条，见那边的说明。

    模型名先按原始名字（含 `cn:` / `global:` 前缀）精确查；只有精确候选为 0 时
    才去掉前缀按裸名回退。不能把两种名字放进同一次 OR 查询：同一秒里若同时有
    `global:x` 和裸名 `x` 行，裸名行也会进入候选，`_pick_account_row()` 按耗时
    消歧时可能把账号填到裸名行上（跨 realm 误配）。
    """
    protocol = entry.get('protocol')
    media = protocol in ('image', 'video')
    if media:
        scope, params = 'r.protocol = ?', (protocol,)
        if protocol == 'image' and entry.get('status'):
            # 同一秒的生图成功、失败可能耗时相同。视频结算会改变状态码，靠任务号认。
            scope += ' AND r.status = ?'
            params += (entry['status'],)
        if protocol == 'video' and 'task_id' in entry:
            # 视频提交、轮询、下载都会写流水，但同一视频只记一条请求。
            # 没有同任务候选时也不能把多出来的流水分给旁边的视频。
            scope += " AND COALESCE(r.task_id, '') = ?"
            params += (entry['task_id'],)
    else:
        scope, params = "COALESCE(r.protocol, 'chat') NOT IN ('image', 'video')", ()
        if no_account and entry.get('status'):
            # 503 未选号不能抢走同秒 401 失败行的账号。旧采集事件没有状态，
            # 仍按原先的时间和模型匹配。
            scope += ' AND r.status = ?'
            params += (entry['status'],)
    for condition, args in _account_model_queries(model, media=media):
        rows = conn.execute(
            'SELECT r.id, r.account, r.latency_ms, r.completion_tokens, ABS(r.ts - ?) AS distance '
            'FROM request_logs r '
            'WHERE COALESCE(r.account_expected, 1) = 1 '
            f'  AND r.ts BETWEEN ? AND ? AND {condition} AND {scope} '
            + ('  AND r.account IS NULL AND COALESCE(r.status, 0) NOT BETWEEN 200 AND 299 '
               if no_account else '')
            # 已由事件明确关联的行不再占新事件的候选；消费检查仍阻止重放。
            # 未建立关联的历史已填行保留，保护升级首次采集不串填。
            + '  AND NOT EXISTS (SELECT 1 FROM request_account_matches a '
              '                  WHERE a.request_log_id = r.id) '
            # 并列候选可能超过 2 条（同一秒 3 条并发），取够再消歧。
            'ORDER BY distance, r.id LIMIT 8',
            (ts, ts - _ACCOUNT_MATCH_WINDOW, ts + _ACCOUNT_MATCH_WINDOW, *args, *params),
        ).fetchall()
        if rows:
            return rows
    return []


def _lagging_row(conn: sqlite3.Connection, ts: int, model: str, tok: int,
                 total_ms: object) -> sqlite3.Row | None:
    """窗口之外、token 数相等的唯一一条请求行；找不到或有歧义返回 None。

    面板 `request_logs.ts` 记的是面板这边流结束的时刻，客户端读得慢时会比上游
    日志的结束时刻晚几秒，±3 秒窗口够不着。token 数相等已经是很强的证据，再加
    开始时刻（上游 = 结束 − total，本端 = ts − latency）作旁证，排除 token 数撞巧
    的别的请求。只认还没回填、也没被事件占用的行。

    模型名同样 exact-first：先按原始名字（含前缀）找，精确候选为 0 时才用裸名
    回退，避免裸名行与精确带前缀行在同一窗口里竞争。
    """
    if not isinstance(total_ms, int) or isinstance(total_ms, bool) or total_ms <= 0:
        return None
    start = ts - total_ms / 1000

    for condition, args in _account_model_queries(model):
        rows = conn.execute(
            'SELECT r.id, r.account, r.latency_ms, r.ts, r.completion_tokens '
            'FROM request_logs r '
            'WHERE COALESCE(r.account_expected, 1) = 1 AND r.account IS NULL '
            '  AND r.completion_tokens = ? '
            "  AND COALESCE(r.protocol, 'chat') NOT IN ('image', 'video') "
            f'  AND r.ts BETWEEN ? AND ? AND {condition} '
            # 开始时刻（本端 = ts − latency）与上游对得上：token 数撞巧的别的请求过不了这一条
            '  AND r.ts - COALESCE(r.latency_ms, 0) / 1000.0 BETWEEN ? AND ? '
            '  AND NOT EXISTS (SELECT 1 FROM request_account_matches a '
            '                  WHERE a.request_log_id = r.id) '
            'ORDER BY ABS(r.ts - ?), r.id LIMIT 2',
            (tok, ts - _ACCOUNT_MATCH_WINDOW, ts + _ACCOUNT_LAG_WINDOW, *args,
             start - _START_SLACK, start + _START_SLACK, ts),
        ).fetchall()
        if rows:
            return rows[0] if len(rows) == 1 else None
    return None


def clean_account_label(value: object) -> str:
    """回填和直接写入共用。长昵称仅截昵称，保留筛选、聚合所需的 (uid8)。"""
    label = str(value or '')
    if len(label) > 64:
        tail = re.search(r'\([A-Za-z0-9_-]{4,16}\)\Z', label[-18:])
        if tail:
            # 先检查完整值，以免截断后把凭据片段误认成 UID。
            if has_credentials(label):
                return '[redacted]'
            suffix = tail.group(0)
            label = label[:64 - len(suffix)] + suffix
    return redact_log_text(label, 64)


def _account_event_id(entry: dict, ts: int, model: str, account: str) -> str:
    """同一来源的同一条日志只能消费一次；兼容旧调用方的三字段条目。"""
    event = entry.get('event_id') or json.dumps([ts, model, account], ensure_ascii=False)
    return hashlib.sha256(
        json.dumps([entry.get('source', ''), event], ensure_ascii=False).encode('utf-8'),
    ).hexdigest()


def attach_request_accounts(entries: Iterable[dict]) -> int:
    """把从上游日志采集到的账号回填到对应的请求日志行（issue #69）。返回回填条数。

    entries 形如 `[{'ts': 结束时刻(epoch 秒), 'model': 上游侧模型名,
    'account': '昵称(uid8)'}]`，另可带 `'total_ms'`（总耗时）与 `'tok'`
    （completion tokens）。媒体事件另带 protocol 和 status，视频带 task_id。

    匹配规则：**同模型 + 时间最接近 + 尚未回填 + 事件尚未消费**；上游行带
    token 数时先只在 completion_tokens 相等的行里挑（`_pick_account_row`），
    窗口里没有相等的再往后找收尾晚了几秒的那一行（`_lagging_row`）。

    两端时刻只有秒级精度，就近匹配仍是启发式。最近候选等距时留空，不能猜。
    事件消费与回填在同一事务里提交：重复 tail、重启和并发采集都不能把一条日志
    填给第二个请求。未匹配的事件不消费，下一轮仍可匹配稍晚写入的本地记录。

    带域事件按映射后的名字精确匹配，无候选时再试裸名；无前缀聊天事件兼看原请求名。
    生图与视频互不混用，也不与聊天混用；视频事件有任务号列时必须与任务号一致。
    """
    filled = 0
    for e in entries:
        ts = e.get('ts')
        acct = clean_account_label(e.get('account'))
        # bool 是 int 的子类：`ts=True` 会当成「1970-01-01 00:00:01」，虽然只会
        # 匹配到空窗（几乎没有这种行），但没有时间戳就不该参与匹配。
        if not isinstance(ts, int) or isinstance(ts, bool) or not acct:
            continue
        model = _clean(e.get('model'), 128)
        # 模型名为空时**不能**匹配：`model = ''` 会命中「模型列也是空」的那些行
        # （历史记录里存在），等于把账号填到一条毫不相干的日志上。宁可漏填。
        if not model:
            continue
        try:
            event_id = _account_event_id(e, ts, model, acct)
            with _lock:
                conn = connect()
                try:
                    conn.execute('BEGIN IMMEDIATE')
                    if conn.execute('SELECT 1 FROM request_account_matches WHERE event_id = ?',
                                    (event_id,)).fetchone():
                        conn.rollback()
                        continue
                    tok = e.get('tok')
                    tok = tok if isinstance(tok, int) and not isinstance(tok, bool) and tok > 0 else None
                    row = _pick_account_row(_account_candidates(conn, ts, model, e),
                                            e.get('total_ms'), tok)
                    # 窗口里没有 token 数相等的行：面板这边收尾晚了几秒的话，真正的
                    # 行在窗口之外。
                    if tok and (row is None or row['completion_tokens'] != tok):
                        lagging = _lagging_row(conn, ts, model, tok, e.get('total_ms'))
                        if lagging is not None:
                            row = lagging
                    if row is None:
                        conn.rollback()
                        continue
                    # 升级前已填的最近行也要占住事件，不能因它不再为 NULL 就跳到邻行。
                    # 未建立事件关联的历史账号不一致时不猜；保留原值。
                    if row['account'] is not None and row['account'] != acct:
                        conn.rollback()
                        continue
                    if row['account'] is None:
                        conn.execute('UPDATE request_logs SET account = ? WHERE id = ? AND account IS NULL',
                                     (acct, row['id']))
                    conn.execute('INSERT INTO request_account_matches(event_id, request_log_id, ts) '
                                 'VALUES(?, ?, ?)', (event_id, row['id'], ts))
                    conn.commit()
                    filled += int(row['account'] is None)
                except Exception:
                    conn.rollback()
                    raise
        except Exception:  # noqa: BLE001
            # 回填是旁路：任何异常都不能影响采集循环的其余部分
            continue
    return filled


def mark_no_account_requests(entries: Iterable[dict]) -> int:
    """把上游记为「没选出账号」的请求行标成不需要回填。返回标记条数。

    entries 形如 `[{'ts': 结束时刻, 'model': 上游侧模型名, 'total_ms': 可选}]`，
    来自账号列为 `-` 的上游请求行（`accountlog.parse_no_account_lines`）：池里没有
    可用账号，请求没发出去就被拒了。这类行永远等不到账号，不处理有两个后果：

      · 顶部提示一直亮着「存在超过 60 秒仍未回填账号的近期请求」；
      · 它以「未回填」的身份参与就近匹配，把邻行真正的账号抢过来。

    匹配规则与回填完全一致（同模型、±3 秒、最近者、并列按耗时消歧），只多两条
    收紧，方向都是「宁可漏标，不可标错」：只认还没回填的行；不认 2xx 行——成功的
    请求一定经过了账号，上游不会把它记成 `-`，2xx 行却还没回填只说明它的事件
    还没处理到。

    标记与事件消费同一事务提交。否则重复采集时精确行已退出候选，原来的事件
    会继续标记相邻的裸名行，让它永远无法回填真实账号。
    """
    marked = 0
    for e in entries:
        ts = e.get('ts')
        # 与 attach_request_accounts 同样的防御：bool 是 int 的子类。
        if not isinstance(ts, int) or isinstance(ts, bool):
            continue
        model = _clean(e.get('model'), 128)
        # 模型名为空时不能匹配，理由同回填：会命中模型列也为空的无关行。
        if not model:
            continue
        try:
            event_id = _account_event_id(e, ts, model, '-')
            with _lock:
                conn = connect()
                try:
                    conn.execute('BEGIN IMMEDIATE')
                    if conn.execute('SELECT 1 FROM request_account_matches WHERE event_id = ?',
                                    (event_id,)).fetchone():
                        conn.rollback()
                        continue
                    rows = _account_candidates(conn, ts, model, e, no_account=True)
                    row = _pick_account_row(rows, e.get('total_ms'))
                    if row is None:
                        conn.rollback()
                        continue
                    conn.execute('UPDATE request_logs SET account_expected = 0 WHERE id = ?',
                                 (row['id'],))
                    conn.execute('INSERT INTO request_account_matches(event_id, request_log_id, ts) '
                                 'VALUES(?, ?, ?)', (event_id, row['id'], ts))
                    conn.commit()
                    marked += 1
                except Exception:
                    # 同 execute()：抛错时 sqlite3 不会自动结束隐式事务，连接上
                    # 会留着写锁，之后所有写操作都变成 "database is locked"。
                    conn.rollback()
                    raise
        except Exception:  # noqa: BLE001
            # 与回填同口径：旁路，任何异常都不能影响采集循环的其余部分
            continue
    return marked


def add_ip_access_log(ip: object, path: object, blocked: bool, ua: object,
                      reason: object = None) -> None:
    """写入一条入站访问日志：清洗 + 截断 + 行数上限。

    清洗与截断是**硬要求**（不只是节省空间）：`ua` / `path` / `reason` 来自
    外部输入，含换行就能在日志界面上伪造出额外行，污染事后排查。审计表一直
    这么做（见 `add_audit_log`），但网关这张表此前漏了 —— 文档里「日志写入前
    统一 `_clean()`」的说法与实际不符，这里补齐。

    reason 是**被拦的原因**（issue #33）：只有 blocked 布尔时，界面上的
    「已拦截」无法区分「没带密钥」「密钥不认识」「IP 规则拦的」——三者的处置
    方式完全不同，用户只能靠猜或来提 issue。
    """
    global _ip_log_writes
    # 空原因存 NULL 而不是空串：读的那一侧要区分「没记原因」（升级前的历史
    # 记录 / 放行）与「记了一个空字符串」，两者在库里的语义不同。
    cleaned_reason = _clean(reason, 200) or None
    execute(
        'INSERT INTO ip_access_logs(ts, ip, path, blocked, ua, reason) '
        'VALUES(?, ?, ?, ?, ?, ?)',
        (int(time.time()), _clean(ip, 64), _clean(path, 256),
         1 if blocked else 0, _clean(ua, 512), cleaned_reason),
    )
    _ip_log_writes += 1
    if _ip_log_writes < _IP_ACCESS_LOG_CHECK_EVERY:
        return
    _ip_log_writes = 0
    try:
        row = query_one('SELECT COUNT(*) AS n FROM ip_access_logs')
        n = int(row['n']) if row else 0
        if n > _IP_ACCESS_LOG_MAX:
            # 删掉最旧的一批，留出余量（避免下一次写入又立刻触发清理）
            execute(
                'DELETE FROM ip_access_logs WHERE id IN ('
                '  SELECT id FROM ip_access_logs ORDER BY id LIMIT ?'
                ')',
                (n - _IP_ACCESS_LOG_MAX + _IP_ACCESS_LOG_MAX // 10,),
            )
    except Exception:  # noqa: BLE001
        # 清理是旁路，失败不能影响写入本身（更不能影响转发）
        pass


def count_audit_logs() -> int:
    row = query_one('SELECT COUNT(*) AS n FROM audit_logs')
    return int(row['n']) if row else 0


def clear_audit_logs() -> None:
    execute('DELETE FROM audit_logs')


def _task_log_where(
    uid: str | None = None,
    kind: str | None = None,
    days: int | None = None,
) -> tuple[str, list[Any]]:
    where: list[str] = []
    args: list[Any] = []
    if uid:
        where.append('uid = ?')
        args.append(uid)
    if kind:
        where.append('kind = ?')
        args.append(kind)
    d = clamp_days(days)
    if d:
        where.append('ts >= ?')
        args.append(int(time.time()) - d * 86400)
    return ((' WHERE ' + ' AND '.join(where)) if where else '', args)


def list_task_logs(
    limit: int = 200,
    uid: str | None = None,
    kind: str | None = None,
    *,
    offset: int = 0,
    days: int | None = None,
) -> list[dict]:
    clause, args = _task_log_where(uid, kind, days)
    rows = query(
        f'SELECT * FROM task_logs{clause} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?',
        (*args, min(2000, max(1, limit)), max(0, int(offset))),
    )
    return [
        {
            'id': r['id'],
            'ts': r['ts'],
            'uid': r['uid'],
            'kind': r['kind'],
            'level': r['level'],
            'realm': r['realm'],
            'credits': r['credits'],
            'message': redact_log_text(r['message']),
        }
        for r in rows
    ]


def count_task_logs(
    uid: str | None = None,
    kind: str | None = None,
    days: int | None = None,
) -> int:
    """当前筛选下的总条数（分页用）。

    分页必须用筛选后的总数：此前界面徽章取的是全局统计，而列表只取前 500 条，
    会出现「徽章说 2200 条、实际只能看到 500 条」且更早记录翻不到的情况。
    """
    clause, args = _task_log_where(uid, kind, days)
    row = query_one(f'SELECT COUNT(*) AS n FROM task_logs{clause}', args)
    return int(row['n']) if row else 0


def task_log_stats(days: int | None = None) -> dict:
    """按类型汇总条数与累计积分，用于页面上方的概览。

    days 让概览与列表的时间范围保持一致，否则筛选后数字会对不上。
    """
    clause, args = _task_log_where(days=days)
    rows = query(
        'SELECT kind, COUNT(*) AS n, COALESCE(SUM(credits), 0) AS credits '
        f'FROM task_logs{clause} GROUP BY kind',
        args,
    )
    by_kind = {r['kind']: {'count': int(r['n']), 'credits': int(r['credits'])} for r in rows}
    total = query_one(
        f'SELECT COUNT(*) AS n, COALESCE(SUM(credits),0) AS credits FROM task_logs{clause}',
        args,
    )
    return {
        'by_kind': by_kind,
        'total': int(total['n']) if total else 0,
        'total_credits': int(total['credits']) if total else 0,
    }


def clear_task_logs() -> None:
    execute('DELETE FROM task_logs')


# ── 用量回填 ─────────────────────────────────────────────
# 回填和重建共用归一化规则。已有数据里的 NULL、空串在 Python 端统一折成
# model=''、realm='cn'。SQL 聚合时 SELECT 与 GROUP BY 必须用相同的表达式：
# SQLite 的 GROUP BY realm 会绑定到源列，而非 SELECT 中同名的别名，
# 把 NULL、空串和 'cn' 分成多组，写回 usage_daily 时就会撞主键。
_USAGE_MODEL_EXPR = "COALESCE(NULLIF(model,''),'')"
_USAGE_REALM_EXPR = "COALESCE(NULLIF(realm,''),'cn')"
# pending 视频只有任务号、还没有真实用量：提交时先不计数，completed/failed
# 结算后再进入统计。否则轮询会把请求数反复放大，完成时再记一次又会双算。
_USAGE_SETTLED_FILTER = (
    "AND (COALESCE(protocol, 'chat') <> 'video' OR COALESCE(settled, 1) = 1)"
)


def account_credit_flow(*, uid: str, realm: str, upstream_id: int, scope: str,
                        unique_uid: bool, unique_tag: bool, unique_group_tag: bool,
                        tag_window: tuple[int, int], start: int, end: int, page: int, page_size: int) -> dict:
    """单号单日流水。收入沿用总览的 credit 日志，支出从尚未按密钥汇总的请求取。

    没有来源快照的旧收入需全局唯一的完整 UID，旧请求需同版本跨组唯一的短 UID。
    新请求只在原组内匹配；不按密钥现在的绑定、昵称或模糊前缀猜测历史归属。
    用同一条查询取整日汇总与当前页，保证回填、清理或翻到空页时数字仍自洽。
    """
    tag = uid[:8]
    sql = f"""
        WITH binding AS (
            SELECT COALESCE((SELECT account_rebound_at FROM upstreams WHERE id = :upstream_id), 0) AS changed
        ), flow AS (
            SELECT id, ts, 'income' AS kind, credits, NULL AS model,
                   (scope = :scope OR (:unique_uid AND ts > (SELECT changed FROM binding))) AS attributed
              FROM task_logs
             WHERE ts >= :start AND ts < :end AND kind = 'credit' AND uid = :uid
               AND (scope = :scope OR scope = '')
            UNION ALL
            SELECT id, ts, 'expense',
                   CASE WHEN credit BETWEEN 0 AND 1.7976931348623157e308 THEN credit END,
                   COALESCE(NULLIF(model, ''), mapped_model),
                   CASE WHEN origin IS NULL THEN :unique_tag ELSE :unique_group_tag END
                   AND ts < :tag_until AND ts - MAX(COALESCE(latency_ms, 0), 0) / 1000.0
                       >= MAX(:tag_since, (SELECT changed + 1 FROM binding))
              FROM (
                  SELECT *, COALESCE(account_upstream_id, video_upstream_id,
                        CASE WHEN protocol = 'video' AND reservation_id IS NOT NULL THEN 0 END) AS origin
                    FROM request_logs
                   WHERE ts >= :start AND ts < :end AND key_id IS NOT NULL
                     AND {_USAGE_REALM_EXPR} = :realm {_USAGE_SETTLED_FILTER}
                     AND (account = :tag COLLATE NOCASE
                          OR substr(account, -length(:suffix)) = :suffix COLLATE NOCASE)
              )
             WHERE origin IS NULL OR origin = :upstream_id
        ), summary AS (
            SELECT COUNT(CASE WHEN attributed THEN 1 END) AS total,
                   TOTAL(CASE WHEN attributed AND kind = 'income' THEN credits END) AS income,
                   TOTAL(CASE WHEN attributed AND kind = 'expense' THEN credits END) AS expense,
                   COUNT(CASE WHEN attributed AND credits IS NULL THEN 1 END) AS missing_credit,
                   MAX(NOT attributed) AS ambiguous
              FROM flow
        ), items AS (
            SELECT * FROM flow WHERE attributed
             ORDER BY ts DESC, kind, id DESC LIMIT :limit OFFSET :offset
        )
        SELECT summary.*, ts, kind, credits, model FROM summary LEFT JOIN items ON 1
         ORDER BY ts DESC, kind, id DESC
    """
    with _lock:
        rows = connect().execute(sql, {
            'start': start, 'end': end, 'uid': uid, 'scope': scope, 'realm': realm,
            'tag': tag, 'suffix': f'({tag})', 'upstream_id': upstream_id,
            'tag_since': tag_window[0], 'tag_until': tag_window[1],
            'unique_uid': unique_uid, 'unique_tag': unique_tag,
            'unique_group_tag': unique_group_tag, 'limit': page_size, 'offset': (page - 1) * page_size,
        }).fetchall()
    totals = rows[0]
    return {
        'income': totals['income'], 'expense': totals['expense'],
        'net': totals['income'] - totals['expense'],
        'missing_credit': totals['missing_credit'], 'ambiguous': bool(totals['ambiguous']),
        'total': totals['total'], 'page': page, 'page_size': page_size,
        'items': [
            {'ts': row['ts'], 'time': time.strftime('%H:%M:%S', time.localtime(row['ts'])),
             'kind': row['kind'], 'credits': row['credits'],
             'model': redact_log_text(row['model'], 128) if row['model'] else None}
            for row in rows if row['kind'] is not None
        ],
    }


def _usage_expected_rows(bucket_expr: str) -> list[sqlite3.Row]:
    """按 `bucket_expr`（`day_sql('ts')` 或 `hour_sql('ts')`）聚合请求日志。

    每行是这个时间段、密钥、模型、版本的应有用量，供增量回填使用。
    """
    return query(
        f"SELECT {bucket_expr} AS bucket, key_id, "
        f"{_USAGE_MODEL_EXPR} AS model, {_USAGE_REALM_EXPR} AS realm, "
        "COUNT(*) AS requests, COALESCE(SUM(prompt_tokens),0) AS pt, "
        "COALESCE(SUM(completion_tokens),0) AS ct, COALESCE(SUM(credit),0) AS cr, "
        # 仅汇总上游实际给出的缓存字段，不能从汇总值反推逐笔费用。
        "COALESCE(SUM(cache_hit_tokens),0) AS ch, "
        "COALESCE(SUM(cache_miss_tokens),0) AS cm, SUM(cost) AS cost "
        "FROM request_logs WHERE key_id IS NOT NULL "
        f"{_USAGE_SETTLED_FILTER} "
        f"GROUP BY {bucket_expr}, key_id, {_USAGE_MODEL_EXPR}, {_USAGE_REALM_EXPR}"
    )


def _backfill_usage_buckets(*, hourly: bool) -> tuple[int, int, int]:
    """按已有日志补缺口。只带回日志里实际记录的费用，保留管理员重估过的值。"""
    table = 'usage_hourly' if hourly else 'usage_daily'
    columns = ('day', 'hour', 'key_id', 'model', 'realm') if hourly else ('day', 'key_id', 'model', 'realm')
    expected = _usage_expected_rows(hour_sql('ts') if hourly else day_sql('ts'))
    current = {
        tuple(r[k] for k in columns): r
        for r in query(f'SELECT * FROM {table}')
    }
    added_requests = added_tokens = 0
    changes = []
    for row in expected:
        bucket = str(row['bucket'] or '')
        if len(bucket) < (13 if hourly else 10):
            continue
        when = (bucket[:10], int(bucket[11:13])) if hourly else (bucket,)
        key = (*when, row['key_id'], row['model'], row['realm'])
        cur = current.get(key)
        requests, pt, ct = int(row['requests']), int(row['pt']), int(row['ct'])
        credit, hit, miss = float(row['cr']), int(row['ch']), int(row['cm'])
        d_req = requests - (int(cur['requests']) if cur else 0)
        d_pt = pt - (int(cur['prompt_tokens']) if cur else 0)
        d_ct = ct - (int(cur['completion_tokens']) if cur else 0)
        if (cur and d_req <= 0 and d_pt <= 0 and d_ct <= 0
                and credit <= cur['credit'] and hit <= cur['cache_hit_tokens']
                and miss <= cur['cache_miss_tokens']
                and (cur['cost'] is not None or row['cost'] is None)):
            continue
        changes.append((*key, requests, pt, ct, credit, hit, miss, row['cost']))
        added_requests += max(0, d_req)
        added_tokens += max(0, d_pt) + max(0, d_ct)

    if changes:
        keys = ', '.join(columns)
        placeholders = ', '.join('?' for _ in changes[0])
        executemany(
            f'INSERT INTO {table}({keys}, requests, prompt_tokens, completion_tokens, '
            'credit, cache_hit_tokens, cache_miss_tokens, cost) '
            f'VALUES({placeholders}) ON CONFLICT({keys}) DO UPDATE SET '
            'requests = MAX(requests, excluded.requests), '
            'prompt_tokens = MAX(prompt_tokens, excluded.prompt_tokens), '
            'completion_tokens = MAX(completion_tokens, excluded.completion_tokens), '
            'credit = MAX(credit, excluded.credit), '
            'cache_hit_tokens = MAX(cache_hit_tokens, excluded.cache_hit_tokens), '
            'cache_miss_tokens = MAX(cache_miss_tokens, excluded.cache_miss_tokens), '
            'cost = COALESCE(cost, excluded.cost)',
            changes,
        )
    return len(changes), added_requests, added_tokens


@recording_usage()
def backfill_usage_from_logs() -> dict:
    """按请求日志回填日、小时统计，重复执行不重复计数，也不按新价重算。"""
    fixed, requests, tokens = _backfill_usage_buckets(hourly=False)
    return {
        'repaired': fixed,
        'repaired_hourly': _backfill_hourly_from_logs(),
        'requests': requests,
        'tokens': tokens,
    }


def _backfill_hourly_from_logs() -> int:
    """升级兜底与手动修复沿用同一套小时回填规则。"""
    return _backfill_usage_buckets(hourly=True)[0]


def ensure_hourly_today() -> bool:
    """升级兜底：今天的小时表若还是空的，就用请求日志补一次（幂等）。

    为什么需要它：这张表是后加的，存量库升级后它一行都没有 —— 用户点开「今日」
    趋势图会看到一片空白，而卡片数字明明有值（那正是最不想看到的观感）。
    只补**今天**：它只被「今日」用到，补历史没有意义；代价是一次聚合查询。
    返回是否真的补了。
    """
    try:
        today = day_of()
        if query_one('SELECT 1 FROM usage_hourly WHERE day = ? LIMIT 1', (today,)):
            return False
        if not query_one('SELECT 1 FROM request_logs WHERE ts >= ? LIMIT 1',
                         (day_start_ts(today),)):
            return False                # 今天还没有任何请求（或日志被清过）：无从补起
        _backfill_hourly_from_logs()
        return True
    except Exception:                   # noqa: BLE001
        return False                    # 旁路操作：失败不影响启动


def hourly_rows(day: str, realm: str | None = None) -> list[dict]:
    """某天**按小时**的用量（`/api/stats/hourly` 用）。realm 为空不过滤。"""
    rf = ' AND realm = ?' if realm in ('cn', 'global') else ''
    args: tuple = (day,) + ((realm,) if rf else ())
    return query(
        'SELECT hour, SUM(requests) AS requests, '
        'SUM(prompt_tokens) AS prompt_tokens, '
        'SUM(completion_tokens) AS completion_tokens, '
        'COALESCE(SUM(credit),0) AS credit '
        f'FROM usage_hourly WHERE day = ?{rf} GROUP BY hour ORDER BY hour ASC',
        args,
    )


@dataclass
class _HourUsage:
    requests: int = 0
    prompt: int = 0
    completion: int = 0
    credit: float = 0.0
    hits: int = 0
    misses: int = 0
    cost: float | None = None


class UsageRebuildBusy(RuntimeError):
    """重建期间原始数据有变，不能用过时的扫描结果替换线上统计。"""


def _rebuilt_hours(conn: sqlite3.Connection) -> dict[tuple, _HourUsage]:
    """仅手动重建时，在同一次扫描中汇总用量并按调用时间重新估价。"""
    from .services import pricing

    # 价目按北京时间整点切换。用 UTC 整点复用相同的单价，不能用服务器的
    # 本地小时起点：在 UTC+05:30 等时区里，一个统计桶可能跨越两个价档。
    @lru_cache(maxsize=4096)
    def rates(model: str, hour: int) -> dict | None:
        return pricing.unit_prices(model, hour * 3600)

    # 同一请求名可能映射到不同的实际模型。逐笔计算也保留 NULL 和 0 的
    # 区别，先 SUM 再按合计计价会漏掉缺少缓存字段的输入、改变逐笔舍入。
    sql = (
        f"SELECT {hour_sql('ts')}, key_id, {_USAGE_MODEL_EXPR}, {_USAGE_REALM_EXPR}, "
        "mapped_model, ts, prompt_tokens, completion_tokens, cache_hit_tokens, cache_miss_tokens, credit "
        "FROM request_logs WHERE key_id IS NOT NULL "
        f"{_USAGE_SETTLED_FILTER}"
    )
    hours: dict[tuple, _HourUsage] = {}
    # 避免一次性把每条日志都读入内存；查价可能读取设置，在数据库锁外处理。
    with _lock:
        if conn is not _conn:
            raise UsageRebuildBusy
        cur = conn.execute(sql)
    try:
        while True:
            with _lock:
                if conn is not _conn:
                    raise UsageRebuildBusy
                batch = cur.fetchmany(1024)
            if not batch:
                break
            for bucket, kid, model, realm, mapped, ts, pt, ct, hit, miss, credit in batch:
                if not bucket:
                    raise ValueError('请求日志时间戳无效，已中止重建')
                key = (bucket, kid, model, realm)
                row = hours.get(key)
                if row is None:
                    row = hours[key] = _HourUsage()
                row.requests += 1
                row.prompt += int(pt or 0)
                row.completion += int(ct or 0)
                row.credit += float(credit or 0)
                row.hits += int(hit or 0)
                row.misses += int(miss or 0)
                prices = rates(mapped or model, int(ts) // 3600)
                if prices:
                    cost = pricing.cost_with_prices(prices, pt, ct, hit, miss)
                    row.cost = (row.cost or 0.0) + cost
    finally:
        with _lock:
            if conn is _conn:
                cur.close()
    return hours


def _db_revision(conn: sqlite3.Connection) -> tuple[int, int]:
    # total_changes 仅看本连接，data_version 仅看其他连接的提交，二者需配合。
    return conn.total_changes, conn.execute('PRAGMA data_version').fetchone()[0]


def rebuild_usage_from_logs() -> dict:
    """以请求日志为准**重建**用量统计（会替换 usage_daily 的内容）。

    用途：修复历史时区口径不一致造成的污染——凌晨的调用曾被同时算进
    本地日与 UTC 日两行，导致总量偏高。回填（MAX 语义）只能补缺口、
    无法删除多出来的行，因此需要一次重建。

    注意：本操作以 request_logs 为唯一依据。若请求日志曾被清空，
    那部分历史汇总会随之丢失（接口上已明确标注）。
    """
    # 记账锁让两次取样都不落在「已写日志、尚未累计」之间。全量扫描期间
    # 不占用记账锁。发生并发写入就重试一次，持续繁忙时保留原表并提示稍后重试。
    for _ in range(2):
        with _usage_lock, _lock:
            conn = connect()
            revision = _db_revision(conn)
        hours = _rebuilt_hours(conn)
        with _usage_lock, _lock:
            if conn is not _conn:
                raise UsageRebuildBusy
            # 先锁定其他写连接，检查版本与替换表之间不能再插入新记录。
            conn.execute('BEGIN IMMEDIATE')
            try:
                if _db_revision(conn) != revision:
                    conn.rollback()
                    continue
                result = _replace_usage(conn, hours)
                conn.commit()
                return result
            except Exception:
                conn.rollback()
                raise
    raise UsageRebuildBusy


def _replace_usage(conn: sqlite3.Connection, hours: dict[tuple, _HourUsage]) -> dict:
    """同一事务内替换两张表，并从同一快照计算前后差值。"""
    totals = ('SELECT COUNT(*) AS c, COALESCE(SUM(requests),0) AS r, '
              'COALESCE(SUM(prompt_tokens+completion_tokens),0) AS t FROM usage_daily')
    before = conn.execute(totals).fetchone()
    conn.execute('DELETE FROM usage_hourly')
    conn.executemany(
        'INSERT INTO usage_hourly(day, hour, key_id, model, requests, prompt_tokens, '
        'completion_tokens, credit, cache_hit_tokens, cache_miss_tokens, cost, realm) '
        'VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        ((bucket[:10], int(bucket[11:13]), kid, model, row.requests, row.prompt,
          row.completion, row.credit, row.hits, row.misses, row.cost, realm)
         for (bucket, kid, model, realm), row in hours.items()),
    )
    # 小时表已按本地时区和归一化后的模型、版本分桶。SUM(cost) 在
    # 整天都未计价时返回 NULL，与实时累计一致，不能兜底为零。
    conn.execute('DELETE FROM usage_daily')
    conn.execute(
        'INSERT INTO usage_daily(day, key_id, model, requests, prompt_tokens, '
        'completion_tokens, credit, cache_hit_tokens, cache_miss_tokens, cost, realm) '
        'SELECT day, key_id, model, SUM(requests), SUM(prompt_tokens), '
        'SUM(completion_tokens), SUM(credit), SUM(cache_hit_tokens), '
        'SUM(cache_miss_tokens), SUM(cost), realm FROM usage_hourly '
        'GROUP BY day, key_id, model, realm'
    )
    after = conn.execute(totals).fetchone()
    return {
        'rows_before': int(before['c']) if before else 0,
        'rows_after': int(after['c']) if after else 0,
        # 差值可正可负：负数说明此前确实被重复计数了
        'requests_delta': int(after['r'] or 0) - int(before['r'] or 0),
        'tokens_delta': int(after['t'] or 0) - int(before['t'] or 0),
    }
