"""把「这次调用实际用了哪个上游账号」回填进请求日志（issue #69）。

为什么要靠日志、而不是直接问上游
--------------------------------
账号是**上游**在它内部选出来的，本端转发时并不知道用了哪个号；上游也不在
响应头里回传（只有 `X-Service`），`/v1/stats` 也只按模型聚合、没有账号维度。
唯一的信息源是它的**运行日志**：

    | #971 | 14:58:13 | deepseek-v4.1-flash | stream | 200 | 6509授(3a3a19b1) | TTFB=1083ms | ...
    | #972 | 14:58:14 | hunyuan-image-alpha | image | 200 | 猫猫(aaaabbbb) | credit=7.26 | task=- | ...

Docker 模式下 `docker logs --timestamps` 会给每行加**纳秒级**的 RFC3339 前缀；
原生模式写文件时没有这层前缀，而**行内只有 `HH:MM:SS`**（上游 `logging.go` 用的
就是 `time.Now().Format("15:04:05")`，不带日期）——所以原生模式要靠日志文件的
mtime 作日期锚点、再按行内时钟还原秒数，见 `_native_timestamps`。两种情况都要能
还原出「请求结束」时刻：本端 `request_logs.ts` 记的也是该时刻（`_record` 在流
收尾时取 `int(time.time())`），所以两边可以直接对齐——实测同一批请求误差 < 1 秒。

为什么值得记（issue 里提的两件事）
----------------------------------
  · **是否在跳账号**：同一把密钥的连续请求若被分散到不同账号，说明上游的轮换
    在工作；若一直落在同一个号上，可能就是「为什么这个号先耗尽」的答案。
  · **缓存为什么没命中**：前缀缓存是**按账号**存的，换了号就必然 miss。
    把账号与 `cache_hit_tokens` 放在一起看才能解释这件事。

失败时的行为
------------
填不上就留空（界面显示「—」）。回填是**旁路**：docker 不可用、日志已滚掉、
模型对不上，都只是少几行数据，绝不能影响转发——与 tasklog / 用量统计同口径。

没选出账号的请求
----------------
池里没有可用账号时，上游没把请求发出去就回了 503，日志行的账号列是 `-`。
这种行永远等不到账号：采集器把对应的请求行标成「本来就没有账号」
（`account_expected = 0`），它不再算未回填，也不再参与匹配（`parse_no_account_lines`）。
"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import logging
import re
import time
from time import monotonic

from .. import config, db
from . import updater, wb2api

logger = logging.getLogger('workbuddy.accountlog')

# 轮询周期（秒）。上游日志是请求**结束时**才写出的，所以略微滞后即可；
# 间隔取长一些：回填晚几秒对「看谁在跳账号」没有影响，而读一次 docker
# logs 有进程开销，没必要太频繁。
_POLL_SECONDS = 15

# 每次采集读多少行。上游一行一个请求，500 行足以覆盖 15 秒内的活动
# （实测高峰期也就每 15 秒几十条）；读太多只是白白解析。
_TAIL = 500

# 上游 internal/server/logging.go 的两种请求行共用前六列。第七列分别为
# TTFB=（聊天）和 credit=（生图、编辑图片、视频），媒体行还带 task=（#583）。
# 不能只认 credit=：签到等业务日志也会写积分，但不应参与请求账号匹配。
_REQUEST_LINE = re.compile(
    r'\|\s*#\d+\s*\|'
    r'\s*[\d:]+\s*\|'
    r'(?P<model>[^|]+)\|'
    r'\s*(?P<mode>[^\s|]+)\s*\|'
    r'\s*(?P<status>\d{1,3})\s*\|'
    r'(?P<acct>[^|]+)\|'
    r'\s*(?:TTFB=|credit=[^|]+\|\s*task=(?P<task>[^|]+)\|)',
)

# docker --timestamps 的前缀：2026-09-23T06:58:13.123895379Z
_TS_PREFIX = re.compile(r'^(?P<stamp>\d{4}-\d{2}-\d{2}T[\d:.]+Z)\s+')

# 上游请求行尾部的 `total=20.1s`：该请求的**总耗时**（秒，可带小数）。
#
# 它与面板 request_logs.latency_ms 是同一个量（同一请求的总耗时），精度远高于
# 日志行只能给出的秒级时间戳。用途见 db._pick_account_row：同秒并发时用它做
# 平局消歧。
#
# 为什么不复用 tok=：`tok=` 在「200 但流被中断」「4xx/5xx」这些行里会是 `tok=-`
# （实测 225 条 chat 行中有 3 条如此），而 `total=` 每条都有。拿不到 token 数的
# 行在并发场景下就永远填不上，所以选覆盖面更全的耗时。
TOTAL_FIELD = re.compile(r'total=(?P<sec>\d+(?:\.\d+)?)s')


def _total_ms(line: str) -> int | None:
    """从上游请求行里取出总耗时（毫秒）。取不到返回 None。"""
    m = TOTAL_FIELD.search(line)
    if not m:
        return None
    try:
        return int(round(float(m.group('sec')) * 1000))
    except (TypeError, ValueError, OverflowError):
        return None


# 上游请求行里的 `tok=144`：该请求的 completion tokens（usage 缺失时是 `tok=-`）。
#
# 它与本端 `request_logs.completion_tokens` 是同一个数——两边都取自上游 usage 的
# completion_tokens，chat / Responses / Anthropic 三种协议都一样——所以是**认请求
# 最硬的依据**。结束秒只是近似：并发请求前后脚结束时，就近匹配会把一条的账号填给
# 另一条，被挤掉的那条永远留空（实测 10 分钟 179 条里 22 条配错）。回填时先按它
# 对号，见 db._pick_account_row。
TOK_FIELD = re.compile(r'\btok=(?P<n>\d{1,18})\b')


def _tok(line: str) -> int | None:
    """从上游请求行里取出 completion tokens；usage 缺失（`tok=-`）返回 None。"""
    m = TOK_FIELD.search(line)
    return (int(m.group('n')) or None) if m else None


# 原生写日志时上游只有时钟，没有日期：| #971 | 14:58:13 | ...
_NATIVE_CLOCK = re.compile(r'\|\s*#\d+\s*\|\s*(?P<h>[01]\d|2[0-3]):(?P<m>[0-5]\d):(?P<s>[0-5]\d)\s*\|')

def _parse_docker_ts(raw: str) -> int | None:
    """解析 docker --timestamps 的 RFC3339 UTC 前缀。"""
    try:
        text = raw.strip()
        if not text.endswith('Z'):
            return None
        text = text[:-1]
        head, _, frac = text.replace(' ', 'T').partition('.')
        stamp = datetime.datetime.strptime(head, '%Y-%m-%dT%H:%M:%S')
        if frac:
            stamp = stamp.replace(microsecond=int(frac[:6].ljust(6, '0')))
        stamp = stamp.replace(tzinfo=datetime.timezone.utc)
        return int(stamp.timestamp())
    except (ValueError, TypeError, OverflowError):
        return None


def _normalize_account(raw: str) -> str:
    """把账号标签归一成「可以直接拿去比对」的字符串。

    我们手上的上游源码用的是 `logfmt.Label`，聊天行里输出的是 **`昵称(uid8)`**
    （见 `internal/server/logging.go`）——这种保留原文，界面正要靠它显示昵称。
    `uid=<uid8>` 这种形态**不是**当前上游聊天行的写法（`uid=` 只出现在它的错误串
    里），但实测有构建/日志路径会这么打，所以顺手容错：见到前缀就剥掉。
    两者最后都交给数据库按 64 字符清洗。
    """
    value = raw.strip()
    if value.lower().startswith('uid='):
        value = value[4:].strip()
    return value


def _native_clock_seconds(line: str) -> int | None:
    """原生日志行内的 HH:MM:SS 转成当天秒数；没有时钟返回 None。"""
    m = _NATIVE_CLOCK.match(line)
    if not m:
        return None
    try:
        return int(m.group('h')) * 3600 + int(m.group('m')) * 60 + int(m.group('s'))
    except (TypeError, ValueError):
        return None


def _native_timestamps(lines: list[str], mtime: float | None) -> list[int | None]:
    """给原生日志行恢复 epoch 秒。

    原生行只有 `HH:MM:SS`，没有日期。我们把**最后一行**锚在日志文件 mtime 上，
    再按行序和时钟回推：只在同一个自然日/跨午夜且时钟单调时接受。日志轮转、
    时钟回拨或长于一天的旧行都返回 None，宁可漏填，不可填到别人的记录上。
    """
    if not lines or mtime is None:
        return [None] * len(lines)
    clocks = [_native_clock_seconds(ln) for ln in lines]
    # 最后一行可能不是请求行（pool/watch 等）；向前找最近一个有时钟的行。
    # 这不代表它在 mtime 那一秒：mtime 是文件最后一次写入时间，通常就是这一行
    # 附近；我们只用它作日期的锚点，行内时钟负责具体秒数。
    anchor_idx = next((i for i in range(len(lines) - 1, -1, -1) if clocks[i] is not None), None)
    if anchor_idx is None:
        return [None] * len(lines)
    anchor_clock = clocks[anchor_idx]
    assert anchor_clock is not None
    anchor_day = datetime.datetime.fromtimestamp(mtime).date()
    out: list[int | None] = [None] * len(lines)
    prev_clock: int | None = anchor_clock
    day = anchor_day
    for i in range(anchor_idx, -1, -1):
        clock = clocks[i]
        if clock is None:
            continue
        # 从锚点向左回推；遇到时钟回升说明跨了午夜，日期减一天。
        if clock > prev_clock:
            day -= datetime.timedelta(days=1)
        stamp = datetime.datetime.combine(day, datetime.time(clock // 3600,
                                                             (clock % 3600) // 60,
                                                             clock % 60))
        ts = int(stamp.timestamp())
        out[i] = ts
        prev_clock = clock
    return out


# 上游没选出账号时，账号列写的是 `-`（也可能被归一成空串）。
_NO_ACCOUNT = ('', '-')


def _has_account(entry: dict) -> bool:
    """上游这一行有没有选出账号。没选出时账号列是 `-`，见 `parse_no_account_lines`。"""
    return entry['account'] not in _NO_ACCOUNT


def _request_entry(line: str, ts: int) -> dict | None:
    """一行上游对话日志 → 采集条目；不是对话行或没有模型名返回 None。

    账号列**原样保留**（没选出账号时是 `-`）：是当作账号事件还是「无账号」事件，
    由调用方按 `_has_account` 分流，两种事件用的是同一条日志行、同一个时刻。
    """
    m = _REQUEST_LINE.search(line)
    if not m:
        return None
    mode, task = m.group('mode', 'task')
    media = mode in ('image', 'edit', 'video')
    if task is not None and not media:
        return None
    model = m.group('model').strip()
    # 模型名为空时**不能**参与匹配：`model = ''` 会命中「模型列也是空」的那些行
    # （历史记录里存在），等于把账号填到一条毫不相干的日志上。宁可漏填。
    if not model:
        return None
    entry = {'ts': ts, 'model': model, 'account': _normalize_account(m.group('acct')),
             'event_id': _event_id(line, ts)}
    # 只从指标列取数，昵称、模型名中的 tok= / total= 不能影响匹配。
    metrics = line[m.end():]
    if media or not _has_account(entry):
        # 无账号的 503 不能误标邻近的 401 等已选号失败。正常聊天的流式状态
        # 可能被网关重写，仍由用量和耗时定位，不对它加状态约束。
        entry['status'] = int(m.group('status'))
    if media:
        entry['protocol'] = 'video' if mode == 'video' else 'image'
        if mode == 'video' and task is not None:
            # task=- 是没有拿到任务号的提交失败；旧式 TTFB 行没有这一列。
            task = task.strip()
            entry['task_id'] = '' if task == '-' else task
    total_ms = _total_ms(metrics)
    if total_ms is not None:
        entry['total_ms'] = total_ms
    tok = None if media else _tok(metrics)
    if tok:
        entry['tok'] = tok
    return entry


def _docker_entries(lines: list[str]) -> list[dict]:
    """行首带 docker 时间戳前缀的对话行：结束时刻取自前缀。"""
    out: list[dict] = []
    for line in lines:
        t = _TS_PREFIX.match(line)
        ts = _parse_docker_ts(t.group('stamp')) if t else None
        entry = _request_entry(line, ts) if ts is not None else None
        if entry:
            out.append(entry)
    return out


def _native_entries(lines: list[str], mtime: float) -> list[dict]:
    """原生写文件的对话行：行内只有 `HH:MM:SS`，日期靠文件 mtime 还原。"""
    out: list[dict] = []
    for line, ts in zip(lines, _native_timestamps(lines, mtime)):
        entry = _request_entry(line, ts) if ts is not None else None
        if entry:
            out.append(entry)
    return out


def _entries(lines: list[str], mtime: float | None) -> list[dict]:
    """解析出**全部**对话行，含没选出账号的。`mtime` 为 None 时只认 docker 前缀。"""
    docker = _docker_entries(lines)
    # 只有未选出账号的行也有精确日期，不能用文件修改时间覆盖。
    if docker or mtime is None:
        return docker
    return _native_entries(lines, mtime)


def parse_request_lines(lines: list[str]) -> list[dict]:
    """从上游日志里解析出对话请求记录。

    返回 `[{'ts': 结束时刻(epoch 秒), 'model': 模型名, 'account': '昵称(uid8)'}]`。

    时间来源分两层：
      · Docker 日志行：用行首的 RFC3339 UTC 时间戳；
      · 原生日志行：只有 `HH:MM:SS`，由调用方结合日志文件 mtime 恢复（见
        `parse_request_lines_with_mtime`）；直接调用本函数时仍跳过，避免猜日期。

    没选出账号的行（账号列是 `-`）不在这里返回，见 `parse_no_account_lines`。
    """
    return [e for e in _docker_entries(lines) if _has_account(e)]


def _event_id(line: str, ts: int) -> str:
    """保留 docker 纳秒前缀 / 请求序号；原生加恢复的日期，防止每日序号碰撞。"""
    return hashlib.sha256(f'{ts}:{line.strip()}'.encode('utf-8')).hexdigest()


def parse_request_lines_with_mtime(lines: list[str], mtime: float | None) -> list[dict]:
    """解析日志行；原生无日期行用 mtime 恢复时间，Docker 行照旧解析。"""
    return [e for e in _entries(lines, mtime) if _has_account(e)]


def parse_no_account_lines(lines: list[str], mtime: float | None = None) -> list[dict]:
    """上游记为「没选出账号」的请求行：账号列是 `-`。

    返回 `[{'ts': 结束时刻, 'model': 模型名, 'account': '-', 'total_ms': 可选}]`，
    时刻与模型名的取法同 `parse_request_lines`。

    池里没有可用账号时，上游没把请求发出去就回了 503，照样落一行表格日志，只是
    账号列是 `-`（`acct==nil` 属它的本地调度类错误）。这类行永远等不到账号：采集器
    拿它把对应的本端请求行标成「本来就没有账号」（`db.mark_no_account_requests`），
    否则那一行会一直挂着「未回填」。别的失败（4xx/5xx 但选过号）账号列照常有值，
    走正常的回填。
    """
    return [e for e in _entries(lines, mtime) if not _has_account(e)]


# 最近一次采集的事实快照，供「为什么账号列一直是空的」自诊断用。
# 采集循环每轮覆盖，读侧拿到的是一份一致的小字典。
_EMPTY: dict = {
    'checked_at': 0, 'lines': 0, 'parsed': 0, 'no_account': 0, 'filled': 0, 'error': '',
    'consecutive_failures': 0, 'last_filled_at': 0,
}
_last = dict(_EMPTY)

# 只诊断近期、且超过正常采集等待时间的记录。300 秒是回看范围，不是超时。
_PENDING_WINDOW = 300
_PENDING_GRACE = 60


def _source_key() -> tuple[str, str, str, str]:
    """区分日志配置和数据库，避免切换实例或文件后继续显示旧来源的结果。"""
    mode = config.WB2API_MODE
    chat_file = str(config.WB2API_CHAT_LOG_FILE)
    source = (chat_file if mode == 'native' else config.WB2API_SERVICE if mode == 'systemd'
              else config.WB2API_CONTAINER)
    return mode, source, chat_file if mode == 'systemd' else '', str(config.DB_PATH)


def _has_pending_accounts(since: int, until: int | None = None) -> bool:
    """库里是否还有「在这个时刻之后、仍未回填」的请求记录。

    `_last['filled']` 只是**本轮新填**的条数：`attach_request_accounts` 只匹配
    `account IS NULL` 的行，已经填对的不再重复填，所以采集正常运行时它同样经常
    是 0。只看 filled 会把「没有需要填的」误判成「填不上」——稳态下提示常驻，
    真正的问题反而被盖住。

    查库失败按「没有积压」处理：宁可少报一条提示，也不要因为一次查询异常就报
    一个查不出原因的故障。
    """
    try:
        row = db.query_one(
            'SELECT 1 FROM request_logs WHERE account IS NULL '
            'AND COALESCE(account_expected, 1) = 1 AND ts BETWEEN ? AND ? '
            "AND (COALESCE(TRIM(mapped_model), '') <> '' OR COALESCE(TRIM(model), '') <> '') "
            'LIMIT 1',
            (since, until if until is not None else int(time.time()) - _PENDING_GRACE),
        )
        return row is not None
    except Exception:  # noqa: BLE001
        return False


def _record_poll(scope: tuple[str, str, str, str], *, lines: int = 0, parsed: int = 0,
                 no_account: int = 0, filled: int = 0, error: str = '',
                 redirected: bool | None = None, readable: bool = False, request_like: bool = False) -> None:
    """只统计实际轮次。重复读到已消费的尾日志、没有应回填的请求，都不叫失败。"""
    global _last
    if _source_key() != scope:
        return
    previous = _last
    if previous.get('_scope') != scope:
        previous = {}
    if redirected is None:
        redirected = previous.get('redirected', False)
    elif previous.get('redirected') != redirected:
        previous = {}
    now = int(time.time())
    failed = error or (not filled and _has_pending_accounts(now - _PENDING_WINDOW, now - _PENDING_GRACE))
    _last = {
        '_scope': scope, '_heartbeat': monotonic(), '_readable': readable,
        '_request_like': request_like, 'redirected': redirected,
        'checked_at': now, 'lines': lines, 'parsed': parsed, 'no_account': no_account,
        'filled': filled, 'error': error,
        'consecutive_failures': previous.get('consecutive_failures', 0) + 1 if failed else 0,
        'last_filled_at': now if filled else previous.get('last_filled_at', 0),
    }


def _collect_once() -> int:
    """读一次上游日志并回填账号。返回回填条数（同步，供 to_thread 调用）。"""
    # 必须读**对话日志**那个文件：上游把每请求一行（含账号）写到 stdout，
    # 签到/活跃/旅行等业务编排走 Go log → stderr，原生模式下是两个文件
    # （见 config 的 WB2API_CHAT_LOG_FILE）。读错文件时一条 chat 行都解析不到，
    # 账号列恒为空。Docker 模式这个参数被忽略，`docker logs` 本来就合并两路。
    scope = _source_key()
    lines, mtime = wb2api.read_container_logs(
        _TAIL, timestamps=True, with_mtime=True, path=config.WB2API_CHAT_LOG_FILE,
    )
    # 同一批日志行分成两种事件：没选出账号的（账号列 `-`）与其余带账号的。
    parsed = _entries(lines, mtime) if lines else []
    no_account = [e for e in parsed if not _has_account(e)]
    entries = [e for e in parsed if _has_account(e)]
    # 读取容器日志可能需要数秒，切换来源后不能把刚读到的旧事件归入新实例。
    if _source_key() != scope:
        return 0
    mode, source = scope[:2]
    for entry in parsed:
        entry['source'] = f'{mode}:{source}'
    # 无账号事件必须排在账号事件前面。池子拒绝的请求（503、耗时零点几秒）常与
    # 成功请求在同一秒结束；它若还挂着「未回填」，就近匹配会因为它早一秒而把邻行
    # 真正的账号填给它，真正用了账号的那一行反而留空（2026-12-05 实测三例）。
    # 先把它标成「本来就没有账号」，它就退出了候选。
    if no_account:
        db.mark_no_account_requests(no_account)
    filled = db.attach_request_accounts(entries) if entries else 0
    # Docker 的 stderr 可能只有命令本身的报错，没有任何带时间戳的应用日志。
    # 不向状态接口传递这些外部文本。systemd 重定向只区分诊断，保持事件键不变。
    readable = bool(lines) and (mode != 'docker' or any(_TS_PREFIX.match(line) for line in lines))
    _record_poll(scope, lines=len(lines), parsed=len(entries), no_account=len(no_account),
                 filled=filled, redirected=mode == 'systemd' and mtime is not None,
                 readable=readable, request_like=any(re.search(r'\|\s*#\d+\s*\|', line) for line in lines))
    return filled


def status() -> dict:
    """账号回填的自诊断：日志从哪读、读到几行、解析出几条、为什么可能一直是空的。

    为什么需要它（issue #232）：这一列空的时候，用户只看到「未采集（稍后自动
    回填）」，而真实原因可能是「Windows 装成了 docker 模式」「日志路径写错」
    「上游换了行格式」「时钟不同步」——处理方式完全不同，却都得靠维护者反复
    索要现场信息。把事实直接摆出来，用户自己就能判断。
    """
    scope = _source_key()
    mode, source = scope[:2]
    snap = _last
    if snap.get('_scope', scope) != scope:
        snap = _EMPTY
    redirected = snap.get('redirected', False) and mode == 'systemd'
    info: dict = {
        'mode': mode,
        'source': str(config.WB2API_CHAT_LOG_FILE) if redirected else source,
        'reason': '',
        **{key: snap.get(key, default) for key, default in _EMPTY.items()},
    }
    if mode == 'native' or redirected:
        info['exists'] = config.WB2API_CHAT_LOG_FILE.is_file()
    else:
        info['exists'] = mode == 'systemd' or updater.can_control_docker()
    if info['error']:
        # 首轮就失败时也要展示原因，不能被“尚未开始”和日志源提示盖住。
        info['reason'] = 'collector_error'
        info['hint'] = f"账号采集失败：{snap['error']}。请重新检查日志读取与数据库状态。"
        return info
    # 采集正常时给最新一轮留出等待时间。工作线程停滞时不能仍把查询上限卡在
    # 旧快照之前，否则几分钟后所有积压都不可见。用单调时钟避免调时误报。
    now = int(time.time())
    heartbeat = snap.get('_heartbeat')
    stalled = heartbeat is not None and monotonic() - heartbeat > _PENDING_GRACE
    until = now if stalled else min(now, info['checked_at'])
    pending = until and _has_pending_accounts(now - _PENDING_WINDOW, until - _PENDING_GRACE)
    if not pending:
        info['consecutive_failures'] = 0
    elif stalled:
        info['reason'] = 'collector_stalled'
        info['hint'] = '账号采集已超过 60 秒未完成，仍有请求等待回填。请检查上游日志读取和数据库状态。'
        return info
    if mode == 'native' or redirected:
        path = config.WB2API_CHAT_LOG_FILE
        if not info['exists']:
            info['reason'] = 'native_missing'
            info['hint'] = (f'对话日志文件不存在：{path}。确认上游以原生模式运行，'
                            '并把它的 stdout 重定向到这个文件（.env 的 WB2API_CHAT_LOG_FILE）。')
            return info
        try:
            info['size'] = path.stat().st_size
        except OSError as exc:
            info['reason'] = 'native_unreadable'
            info['hint'] = f'读不到日志文件：{type(exc).__name__}'
            return info
        if pending and not info['lines']:
            info['reason'] = 'native_empty'
            info['hint'] = '有请求超过 60 秒仍未回填账号，但没有读到对话日志。请检查日志路径、读取权限和上游标准输出。'
            return info
        if not info['size']:
            info['reason'] = 'native_unwritten'
            info['hint'] = '日志文件是空的：上游还没写过任何请求，或输出没被重定向到这里。'
            return info
    elif mode == 'systemd':
        # journalctl 读不到时也返回空列表，和「docker 不可用」一样是静默的；
        # 这里至少把 unit 名与需要做的事说清楚（journal 权限 / unit 名写错）。
        if not info['checked_at']:
            info['reason'] = 'starting'
            info['hint'] = '采集还没跑过第一轮（启动后最多 15 秒）。稍等再看。'
        elif not info['lines']:
            info['reason'] = 'journal_empty'
            info['hint'] = (f'journalctl 读不到 {config.WB2API_SERVICE} 的日志：确认 unit 名正确，'
                            '且面板进程能读 journal（加入 systemd-journal 组，或改用 '
                            'WB2API_MODE=native + WB2API_CHAT_LOG_FILE）。如果 unit 的 drop-in '
                            '配置了 LogNamespace=，面板会按 `systemctl show -p LogNamespace` '
                            '自动加上 --namespace；systemctl 不可用时请手动确认这个值。')
        if info.get('hint'):
            return info
    else:
        if not info['exists']:
            info['reason'] = 'docker_unavailable'
            if updater.in_container():
                info['hint'] = (
                    '当前是 docker 模式但面板容器连不上 docker（未挂载 '
                    '/var/run/docker.sock，或 socket 权限不足）。账号回填依赖 '
                    '`docker logs`：在 compose 文件里取消 docker.sock 挂载那一行的'
                    '注释（docker-compose.yml 与 docker-compose.full.yml 都有模板），'
                    '再执行 `docker compose up -d workbuddy-manager` 重建容器；'
                    '默认启动方式下入口脚本会自动把 socket 的属组授予业务进程。'
                    '不挂 socket 时账号列会保持空白，其余功能不受影响。'
                )
            else:
                info['hint'] = (
                    '当前是 docker 模式但读不到 docker（本机 docker 不可用，或当前'
                    '用户无权访问 /var/run/docker.sock）。账号回填依赖 `docker logs`：'
                    '确认已安装 docker 且面板进程用户能访问 docker（加入 docker 组），'
                    '或改用 WB2API_MODE=native / systemd。'
                )
            return info
        if pending and not snap.get('_readable', info['lines']):
            info['reason'] = 'docker_empty'
            info['hint'] = '有请求超过 60 秒仍未回填账号，但没有读到容器日志。请检查上游容器名、日志驱动和读取权限。'
            return info
    # 只有未选出账号的流水也说明格式正确，不能误报成日志排版变化。
    recognized = info['parsed'] or info['no_account']
    if not info['checked_at']:
        info['reason'] = 'starting'
        info['hint'] = '采集还没跑过第一轮（启动后最多 15 秒）。稍等再看。'
    elif info['lines'] and not recognized and (pending or snap.get('_request_like', True)):
        info['reason'] = 'format_missing'
        info['hint'] = ('读到了日志，但没有一行符合上游的请求格式。请检查日志来源和上游版本。'
                        '如需反馈，请先遮盖账号、任务号等敏感信息。')
    elif recognized and pending:
        info['reason'] = 'unmatched'
        info['hint'] = ('存在超过 60 秒仍未回填账号的近期请求'
                        '（匹配时间窗口 ±3 秒、模型名需一致）。请检查日志来源、模型名与'
                        '请求结束时间；可能是日志缺失、收尾延迟或时钟偏差。')
    else:
        info['hint'] = ''
    return info


async def _loop() -> None:
    global _last
    while True:
        scope = _source_key()
        # 首轮如果就阻塞，仍然要有可用于判断停滞的起点，不能伪造已完成的采集时间。
        if _last.get('_scope') != scope:
            _last = {**_EMPTY, '_scope': scope, '_heartbeat': monotonic()}
        try:
            # 读 docker logs 是阻塞调用（subprocess），放线程池里跑——
            # 直接 await 会把事件循环卡住（网关的转发也在同一个循环上）。
            filled = await asyncio.to_thread(_collect_once)
            if filled:
                logger.debug('回填账号 %d 条', filled)
        except Exception as exc:  # noqa: BLE001
            # 采集失败只是这一轮没有数据，下一轮继续；不影响任何请求
            # 异常原文可能带凭据或日志内容。失败快照也必须完整，避免混入上一轮数据。
            error = type(exc).__name__
            _record_poll(scope, error=error)
            logger.warning('账号回填失败（不影响请求）: %s', error)
        await asyncio.sleep(_POLL_SECONDS)


def start_collector() -> bool:
    """启动后台回填任务（幂等）。需要运行中的事件循环。"""
    global _collector
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    if _collector is None or _collector.done():
        _collector = loop.create_task(_loop())
    return True


def stop_collector() -> None:
    global _collector
    if _collector and not _collector.done():
        _collector.cancel()
    _collector = None


_collector: asyncio.Task | None = None
