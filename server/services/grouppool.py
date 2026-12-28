"""同址账号分组的本端选号与直连转发引擎（issue #510）。

背景
----
账号页「+ 添加分组」的默认形态与默认分组共用同一套上游地址（`base_url` 相同），
但拥有独立的本地账号目录（`auth_dir = auths-<分组名>`）。默认上游进程只加载
`config.AUTH_DIR`，对分组目录一无所知；此前网关把绑定了该分组的密钥直接转发给
默认上游，导致请求 100% 路由到了分组外的默认池账号。

本模块为 `upstreamsvc.uses_local_group_pool(upstream) == True` 的分组提供严格隔离的
本端分组账号池（`GroupPoolClient`）：
  · **零越界**：只从该分组自身的 `auth_dir` 加载账号；组内空号、全停用、版本不匹配
    或全部冷却/故障时直接返回明确错误，绝不回退默认上游或其它分组；
  · **均衡与粘性**：显式携带会话 ID 时保持组内会话粘性，常规请求采用平滑加权轮询
    （Smooth Weighted Round-Robin，尊重账号手写 `weight` 乘数）；
  · **容错自愈**：组内单请求自动换号重试、6004 模型级冷却隔离、11102 单号缺模型换号、
    11-128 渠道校验 `/v2` → `/console` 路径回落、401 令牌过期自动 `refresh_token` 续期；
  · **协议透明**：对外暴露与 `httpx.AsyncClient` 一致的接口，使 `/v1/chat/completions`、
    `/v2/chat/completions`、`/v1/messages`、`/v1/responses`、`/v1/models`、
    `/v1/tools/search` 共用网关既有记账、抓包与流式透传管线。
"""
from __future__ import annotations

import copy
import datetime as _dt
import json
import logging
import math
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator

import anyio
import httpx

from .. import config, upstreamsvc
from . import credits as creditsvc, realm as realmsvc, renew, spendguard, tencent, wb2api
from .creditreserve import conflicted_uids, load_account_json, validate_credit_reserve

logger = logging.getLogger('workbuddy.grouppool')

# 响应头内部传递键：告知网关层本次请求实际命中的组内账号标签 `昵称(uid8)`，
# 供 `request_logs.account` 直接落库，无需依赖默认上游容器日志回填。
GROUP_ACCOUNT_HEADER = 'x-wb-group-account'

_VALID_AUTH_FILE_RE = re.compile(r'^workbuddy[0-9A-Za-z_-]{0,80}\.json$')
_RESET_AT_RE = re.compile(
    r'将在\s*(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})'
    r'(?:\s*UTC\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?)?'
)
_STICKY_TTL_SECONDS = 1800
# 每个分组最多保留多少个会话粘性键：客户端可用一把组密钥持续发送唯一
# conversation_id，不设上限会把内存与每次请求的清理扫描拖垮。
_MAX_STICKY_PER_GROUP = 4096
# 单账号同时在途的组内请求上限；上游默认 max_in_flight=2，这里取同一保守值。
_MAX_IN_FLIGHT_PER_ACCOUNT = 2
# 一次请求最多换几个组内账号 / 最长总耗时（秒）。上游 MaxRotate=3~6；
# 组内账号多时不能无限轮换，否则一个坏账池会把请求挂到超时。
_MAX_RETRY_ATTEMPTS = 6
_MAX_REQUEST_SECONDS = 300.0
_DEFAULT_SOFT_COOLDOWN = 60.0
_DEFAULT_CREDIT_COOLDOWN = 300.0
_DEFAULT_SERVER_COOLDOWN = 15.0
_MODEL_MISSING_TTL = 600.0
_MODEL_MISSING_REASON = '11102 model not available'
_MODEL_RATE_REASON = '6004 model rate limit'
# 消息解析、参数校验和工具历史错配均由请求体决定。即使出现在 200 SSE 的
# 第一个错误事件中，也不能把合成的 502 当成账号故障去冷却整组（#440）。
_CHAT_BAD_REQUEST_CODES = frozenset({'11101', '11133', '11148'})

AGENTTOOL_BASE_CN = 'https://www.workbuddy.cn'
AGENTTOOL_BASE_GLOBAL = 'https://www.workbuddy.ai'
AGENTTOOL_SEARCH_PATH = '/agenttool/v1/search'


@dataclass
class _AccountRuntime:
    """单个分组内单个账号的进程内运行时状态。"""
    disabled: bool = False
    disabled_reason: str = ''
    manual_disabled: bool = False
    manual_reason: str = ''
    cool_until: float = 0.0
    cool_reason: str = ''
    # bare_model -> (until_ts, reason)
    model_blocks: dict[str, tuple[float, str]] = field(default_factory=dict)
    swrr_current: float = 0.0
    in_flight: int = 0
    success_count: int = 0
    err_total: int = 0
    consecutive_fails: int = 0
    last_success: str | None = None
    last_err: str | None = None

    def healthy_for_model(self, now: float, bare_model: str) -> bool:
        if self.disabled or self.manual_disabled:
            return False
        if self.cool_until > now:
            return False
        if bare_model:
            block = self.model_blocks.get(bare_model)
            if block and block[0] > now:
                return False
        return True


_lock = threading.RLock()
# group_key -> {uid: _AccountRuntime}
_runtime_by_group: dict[str, dict[str, _AccountRuntime]] = {}
# group_key -> {sticky_key: (uid, last_active_ts)}
_sticky_by_group: dict[str, dict[str, tuple[str, float]]] = {}


def reset_state() -> None:
    """清空所有分组运行时状态（供测试隔离使用）。"""
    with _lock:
        _runtime_by_group.clear()
        _sticky_by_group.clear()


def _group_key(upstream: dict) -> str:
    gid = upstream.get('id')
    auth_dir = str(upstream.get('auth_dir') or '').strip()
    return f'{gid}:{auth_dir}'


def _runtime_for(gkey: str, uid: str) -> _AccountRuntime:
    bucket = _runtime_by_group.setdefault(gkey, {})
    rt = bucket.get(uid)
    if rt is None:
        rt = _AccountRuntime()
        bucket[uid] = rt
    return rt


def _begin_attempt(gkey: str, uid: str) -> bool:
    """选号后可能已等待续期或风险检查，发请求前原子核对并占用并发名额。"""
    with _lock:
        rt = _runtime_for(gkey, uid)
        if rt.in_flight >= _MAX_IN_FLIGHT_PER_ACCOUNT:
            return False
        rt.in_flight += 1
        return True


def _finish_attempt(gkey: str, uid: str, guard: spendguard.SpendGuard) -> None:
    with _lock:
        rt = _runtime_for(gkey, uid)
        rt.in_flight = max(0, rt.in_flight - 1)
    guard.release()


def local_account_disabled(upstream: dict, uid: str) -> bool:
    """检查本地分组的系统禁用位。共享上游里的同名账号与此分组无关。"""
    with _lock:
        rt = _runtime_by_group.get(_group_key(upstream), {}).get(uid)
        return bool(rt and rt.disabled)


def clear_local_missing_model(upstream: dict, uid: str, model: str) -> bool:
    """成功探测仅撤销本组、本账号、本模型的 11102，保留真实 6004 限流。"""
    with _lock:
        rt = _runtime_by_group.get(_group_key(upstream), {}).get(uid)
        if rt is None:
            return True
        block = rt.model_blocks.get(model)
        if block is None:
            return True
        if block[1] != _MODEL_MISSING_REASON:
            return block[0] <= time.time()
        del rt.model_blocks[model]
        return True


def format_account_label(nickname: str, uid: str) -> str:
    """构造与上游日志回填及日志筛选器完全同构的 `昵称(uid8)` 标签。"""
    uid_clean = str(uid or '').strip()
    uid8 = uid_clean[:8]
    nick = str(nickname or '').strip()
    if not uid8:
        return nick or '-'
    if not nick:
        return uid8
    # 截断过长昵称，确保末尾 `(uid8)` 不被 `db._clean(..., 64)` 切掉
    return f'{nick[:52]}({uid8})'


def split_model_realm(model: object) -> tuple[realmsvc.Realm, str]:
    """拆分请求模型名的版本前缀与裸模型名（无前缀默认 `cn`）。"""
    raw = str(model or '').strip()
    low = raw.lower()
    if low.startswith('global:'):
        return 'global', raw[7:].strip()
    if low.startswith('cn:'):
        return 'cn', raw[3:].strip()
    return 'cn', raw


def _pick_weight(raw_weight: object) -> float:
    """与上游 `Auth.PickWeight` 同口径：未设置/非法给 1.0，其余钳制在 [0.1, 100.0]。"""
    try:
        w = float(raw_weight or 0.0)
    except (TypeError, ValueError):
        return 1.0
    if math.isnan(w) or math.isinf(w) or w <= 0:
        return 1.0
    return max(wb2api.WEIGHT_MIN, min(wb2api.WEIGHT_MAX, w))


def _load_group_accounts(auth_dir: Path) -> list[dict]:
    """只从指定分组目录加载可用账号文件（严格排除 `.disabled` 与外部目录）。"""
    if not auth_dir.is_dir():
        return []
    stamp = auth_dir.stat().st_mtime_ns
    out: list[dict] = []
    for path in sorted(auth_dir.iterdir()):
        if not path.is_file() or path.is_symlink():
            continue
        if not _VALID_AUTH_FILE_RE.match(path.name):
            continue
        try:
            raw = load_account_json(path.read_text(encoding='utf-8'))
        except Exception:  # noqa: BLE001
            continue
        acct = _parse_group_account(path, raw)
        if acct:
            acct['_spend_dir_stamp'] = stamp
            out.append(acct)
    conflicts = conflicted_uids(out)
    for acct in out:
        if acct['uid'] in conflicts:
            acct['credit_reserve_conflict'] = True
    return out


def _parse_group_account(path: Path, raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    nested_acct = raw.get('account') if isinstance(raw.get('account'), dict) else {}
    nested_auth = raw.get('auth') if isinstance(raw.get('auth'), dict) else {}

    uid = str(nested_acct.get('uid') or raw.get('uid') or '').strip()
    access_token = str(nested_auth.get('accessToken') or raw.get('accessToken')
                       or raw.get('access_token') or '').strip()
    refresh_token = str(nested_auth.get('refreshToken') or raw.get('refreshToken')
                        or raw.get('refresh_token') or '').strip()
    if not uid or (not access_token and not refresh_token):
        return None
    expires_at = wb2api.account_expiry(nested_auth.get('expiresAt') or raw.get('expiresAt')
                                      or raw.get('expires_at'))
    domain = str(nested_auth.get('domain') or raw.get('domain') or '').strip()
    explicit_realm = str(raw.get('realm') or nested_auth.get('realm') or '').strip()
    acct_realm = realmsvc.realm_of({'realm': explicit_realm, 'domain': domain})
    nickname = str(nested_acct.get('nickname') or raw.get('nickname') or '').strip()
    enterprise_id = str(nested_acct.get('enterpriseId') or raw.get('enterpriseId')
                        or raw.get('enterprise_id') or '').strip()
    return {
        'file': path.name,
        'path': path,
        'uid': uid,
        'nickname': nickname,
        'enterprise_id': enterprise_id,
        'access_token': access_token,
        'refresh_token': refresh_token,
        'expires_at': expires_at,
        'domain': domain,
        'realm': acct_realm,
        '_stored_realm': realmsvc.resolve_realm(explicit_realm, domain),
        'credit_reserve': raw.get('credit_reserve', 0),
        'proxy': str(raw.get('proxy') or '').strip(),
        'proxy_session': str(raw.get('proxy_session') or '').strip(),
        'device_token': str(raw.get('device_token') or '').strip(),
        # 与其它直连腾讯的路径同口径：带目录后，refresh_token 与出站客户端
        # 都能检查「保护性暂停」，不会绕过账号预警继续发请求。
        # 分组账号不在上游实例里，风险状态只能读本端表（不发 /status 探测）。
        '_risk_auth_dir': str(path.parent),
        '_risk_cached': True,
        'pick_weight': _pick_weight(raw.get('weight')),
    }


def _extract_sticky_key(body: dict) -> str:
    """提取显式会话粘性键；未显式提供时返回空串（常规请求走平滑加权轮询）。"""
    if not isinstance(body, dict):
        return ''
    meta = body.get('metadata') if isinstance(body.get('metadata'), dict) else {}
    for src in (meta, body):
        for k in ('conversation_id', 'conversationId'):
            val = src.get(k)
            if isinstance(val, str) and val.strip():
                return f'conv:{val.strip()[:128]}'
    pck = body.get('prompt_cache_key')
    if isinstance(pck, str) and pck.strip():
        return f'pck:{pck.strip()[:128]}'
    return ''


def _select_next_account(
    gkey: str,
    accounts: list[dict],
    *,
    target_realm: str,
    bare_model: str,
    tried: set[str],
    sticky_key: str = '',
) -> dict | None:
    """在分组账号集合内选出下一个候选账号（版本过滤 → 健康检查 → 粘性 / 平滑加权轮询）。"""
    now = time.time()
    by_uid: dict[str, dict] = {}
    live: list[dict] = []

    with _lock:
        for acct in accounts:
            uid = acct['uid']
            if uid in tried:
                continue
            if acct['realm'] != target_realm:
                continue
            # 已过期且无 refresh_token 的账号无法续期，直接排除
            if acct['expires_at'] > 0 and now >= acct['expires_at'] and not acct['refresh_token']:
                continue
            rt = _runtime_for(gkey, uid)
            if not rt.healthy_for_model(now, bare_model):
                continue
            if rt.in_flight >= _MAX_IN_FLIGHT_PER_ACCOUNT:
                continue
            by_uid[uid] = acct
            live.append(acct)

        if not live:
            return None

        if sticky_key:
            sticky_map = _sticky_by_group.setdefault(gkey, {})
            hit = sticky_map.get(sticky_key)
            if hit is not None:
                bound_uid, last_ts = hit
                if now - last_ts <= _STICKY_TTL_SECONDS and bound_uid in by_uid:
                    sticky_map[sticky_key] = (bound_uid, now)
                    return by_uid[bound_uid]

        # 标准平滑加权轮询（Smooth Weighted Round-Robin）
        total_weight = sum(float(c['pick_weight']) for c in live)
        best_acct = live[0]
        best_score = -float('inf')
        for acct in live:
            rt = _runtime_for(gkey, acct['uid'])
            rt.swrr_current += float(acct['pick_weight'])
            if rt.swrr_current > best_score:
                best_score = rt.swrr_current
                best_acct = acct
        _runtime_for(gkey, best_acct['uid']).swrr_current -= total_weight

        if sticky_key:
            sticky_map = _sticky_by_group.setdefault(gkey, {})
            sticky_map[sticky_key] = (best_acct['uid'], now)
            if len(sticky_map) > _MAX_STICKY_PER_GROUP:
                expired_keys = [k for k, (_, ts) in sticky_map.items() if now - ts > _STICKY_TTL_SECONDS]
                for k in expired_keys:
                    sticky_map.pop(k, None)
                if len(sticky_map) > _MAX_STICKY_PER_GROUP:
                    # 仍在窗口内的也按最旧淘汰，保证硬上限。
                    overflow = len(sticky_map) - _MAX_STICKY_PER_GROUP
                    for k, _ in sorted(sticky_map.items(), key=lambda kv: kv[1][1])[:overflow]:
                        sticky_map.pop(k, None)

        return best_acct


def _parse_reset_until(text: str, now: float) -> float:
    """解析上游 6004 文案中的重置时刻；无法解析时默认冷却 60 秒。"""
    m = _RESET_AT_RE.search(text or '')
    if not m:
        return now + _DEFAULT_SOFT_COOLDOWN
    try:
        y, mo, d, h, mi, sec = (int(g) for g in m.groups()[:6])
        sign, hours, minutes = m.group(7), m.group(8), m.group(9)
        tz = None
        if sign:
            offset = _dt.timedelta(hours=int(hours), minutes=int(minutes or 0))
            tz = _dt.timezone(-offset if sign == '-' else offset)
        when = _dt.datetime(y, mo, d, h, mi, sec, tzinfo=tz)
        cur = _dt.datetime.now(tz) if tz is not None else _dt.datetime.now()
        delta = (when - cur).total_seconds()
        if delta > 1:
            return now + min(delta, 86400.0)
    except (TypeError, ValueError):
        pass
    return now + _DEFAULT_SOFT_COOLDOWN


def _infer_enum_types(node: object) -> None:
    """为工具参数中仅有 `enum` 而无 `type` 的节点补齐标量类型（对齐上游 0025 补丁）。"""
    if isinstance(node, dict):
        enum_vals = node.get('enum')
        if isinstance(enum_vals, list) and enum_vals and 'type' not in node:
            inferred = _enum_scalar_type(enum_vals)
            if inferred:
                node['type'] = inferred
        for k, v in node.items():
            if k in ('properties', 'patternProperties', 'definitions', '$defs') and isinstance(v, dict):
                for sub in v.values():
                    _infer_enum_types(sub)
            elif k in ('items', 'additionalProperties', 'not', 'contains'):
                _infer_enum_types(v)
            elif k in ('anyOf', 'oneOf', 'allOf', 'prefixItems') and isinstance(v, list):
                for sub in v:
                    _infer_enum_types(sub)
    elif isinstance(node, list):
        for item in node:
            _infer_enum_types(item)


def _enum_scalar_type(vals: list) -> str:
    typ = ''
    for v in vals:
        if isinstance(v, bool):
            cur = 'boolean'
        elif isinstance(v, int):
            cur = 'integer'
        elif isinstance(v, float):
            cur = 'integer' if v.is_integer() else 'number'
        elif isinstance(v, str):
            cur = 'string'
        else:
            return ''
        if not typ:
            typ = cur
        elif typ == cur:
            continue
        elif {typ, cur} == {'integer', 'number'}:
            typ = 'number'
        else:
            return ''
    return typ


def _prepare_outbound_body(body: dict, bare_model: str) -> dict:
    """归一化发往腾讯对话接口的请求体：裸模型名、强制流式、工具枚举补全。

    与上游 `PrepareBody` 保持关键口径一致：强制 stream（腾讯拒绝非流式）、
    未显式带 `stream_options` 时补 `include_usage`（否则流式 usage/credit 会丢）、
    `max_completion_tokens` 翻译成腾讯认识的 `max_tokens`。
    """
    payload = copy.deepcopy(body)
    payload['model'] = bare_model
    payload['stream'] = True
    # 上游 D7：官方 CLI 流式必发 include_usage；未带则补，显式带则不覆盖。
    if 'stream_options' not in payload:
        payload['stream_options'] = {'include_usage': True}
    # 上游只认 max_tokens；OpenAI 新客户端只发 max_completion_tokens。
    if 'max_tokens' not in payload and 'max_completion_tokens' in payload:
        alias = payload.pop('max_completion_tokens')
        if isinstance(alias, int) and not isinstance(alias, bool) and alias > 0:
            payload['max_tokens'] = alias

    msgs = payload.get('messages')
    if isinstance(msgs, list):
        normalized: list[dict] = []
        for m in msgs:
            if not isinstance(m, dict):
                continue
            item = dict(m)
            if item.get('role') == 'developer':
                item['role'] = 'system'
            normalized.append(item)
        # 不在这里凭空插入 system：上游 passthrough 模式原样转发客户端消息，
        # 没有 system 也是合法请求；强塞一句通用提示词会改变模型行为并制造
        # 与上游不一致的出站指纹。
        payload['messages'] = normalized

    for key in ('tools', 'functions'):
        items = payload.get(key)
        if not isinstance(items, list):
            continue
        for entry in items:
            if not isinstance(entry, dict):
                continue
            fn = entry.get('function')
            if isinstance(fn, dict) and 'parameters' in fn:
                _infer_enum_types(fn['parameters'])
            if 'parameters' in entry:
                _infer_enum_types(entry['parameters'])
    return payload


def _classify_failure(
    gkey: str,
    uid: str,
    bare_model: str,
    status_code: int,
    code: object,
    raw_text: str,
    *,
    path: str = '',
) -> str:
    """根据上游失败响应更新组内账号状态，返回处置类别：
    `'model_missing'` | `'rate_limit'` | `'rotate'` | `'client_error'`。
    """
    now = time.time()
    code_str = str(code or '').strip()
    low = (raw_text or '').lower()

    # 渠道校验（11-128 / 11128）是**请求级**拒绝，不是账号被封。它的封套可能
    # 带历史遗留的 `msg: request illegal`；必须先于「账号封禁」判断，且不改
    # 任何账号状态（上游补丁 0006/0039 的事故就是把它当封禁，整池被杀）。
    if tencent._is_channel_check(code_str, raw_text) or code_str in ('11-128', '11128'):
        return 'rotate'

    # 该账号无此模型（11102）：仅屏蔽该模型，账号对其它模型仍健康。
    # `/console` 兜底路径的 11102 只说明这条路径没有该模型，不代表账号缺模型；
    # 不写模型负缓存、不喂连败，直接换下一个账号/路径（上游 0018/0031）。
    if code_str == '11102' or 'service info not found' in low:
        if bare_model and '/console' not in path:
            with _lock:
                _runtime_for(gkey, uid).model_blocks[bare_model] = (
                    now + _MODEL_MISSING_TTL, _MODEL_MISSING_REASON)
        return 'model_missing'

    if status_code == 400 and code_str in _CHAT_BAD_REQUEST_CODES:
        return 'client_error'

    with _lock:
        rt = _runtime_for(gkey, uid)
        rt.err_total += 1
        rt.consecutive_fails += 1
        rt.last_err = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now))

        # 1) 模型级 / 账号级限流（6004 / 429）
        if (status_code == 429 and code_str != '14018') or code_str == '6004':
            until = _parse_reset_until(raw_text, now)
            if bare_model and code_str == '6004':
                rt.model_blocks[bare_model] = (until, _MODEL_RATE_REASON)
            else:
                rt.cool_until = max(rt.cool_until, until)
                rt.cool_reason = '429 rate limit'
            return 'rate_limit'

        # 2) 账号封禁（渠道校验已在前面排除）
        if 'request illegal' in low or 'account banned' in low:
            rt.disabled = True
            rt.disabled_reason = f'account banned ({code_str or status_code}, request illegal)'
            return 'rotate'

        # 3) 积分耗尽（402 / 14018）
        if (status_code == 402 or code_str == '14018'
                or any(h in raw_text for h in tencent._PROBE_CREDIT_HINTS)
                or 'insufficient credit' in low):
            rt.cool_until = max(rt.cool_until, now + _DEFAULT_CREDIT_COOLDOWN)
            rt.cool_reason = '14018 credit exhausted'
            return 'rotate'

        # 4) 鉴权拒绝 / 会话失效 / 403 WAF / 5xx 服务端异常 → 软冷却并换号
        if (status_code in (401, 403, 404) or status_code >= 500
                or code_str in ('12153', '14017', 'refresh_failed')):
            cooldown = _DEFAULT_SERVER_COOLDOWN if status_code >= 500 else _DEFAULT_SOFT_COOLDOWN
            rt.cool_until = max(rt.cool_until, now + cooldown)
            rt.cool_reason = f'upstream {code_str or status_code}'
            return 'rotate'

        # 5) 明确的客户端请求体格式错误（如 11133 参数 schema 错 / 11148 历史不匹配）：不轮转
        rt.consecutive_fails = max(0, rt.consecutive_fails - 1)
        return 'client_error'


def _note_success(gkey: str, uid: str) -> None:
    now = time.time()
    with _lock:
        rt = _runtime_for(gkey, uid)
        rt.success_count += 1
        rt.consecutive_fails = 0
        rt.last_success = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now))


async def _account_paused(acct: dict) -> bool:
    """该账号是否处于保护性暂停；读不到风险状态时按暂停处理（fail closed）。

    与 `tencent._risk_checked_client` 同一语义：被预警暂停的账号不向腾讯发请求。
    这里在直连前显式检查，避免绕开 `_account_http_client` 的暂停闸门。
    """
    directory = str(acct.get('_risk_auth_dir') or '').strip()
    if not directory:
        return False
    try:
        from . import accountrisk
        return accountrisk.paused_cached(str(acct.get('uid') or ''), directory)
    except Exception as exc:  # noqa: BLE001
        logger.warning('分组账号风险状态读取失败 uid=%s: %s',
                       str(acct.get('uid') or '')[:8], exc)
        return True


async def _try_refresh_account_token(acct: dict) -> bool:
    """用账号自带的 refreshToken 续期并原子写回本分组目录。"""
    path = acct.get('path')
    if not isinstance(path, Path) or path.is_symlink() or not acct.get('refresh_token'):
        return False
    try:
        # 对话返回 401 时，另一请求可能已完成轮换并退出了在途表。
        # 只接受同一账号、同一版本且尚未过期的新凭证，不能重发手上的旧令牌。
        raw = wb2api.read_account_file(path.name, path.parent)
        current = _parse_group_account(path, raw)
        if not current or current['uid'] != acct['uid'] or current['realm'] != acct['realm']:
            return False
        if not tencent.same_credentials(raw, acct):
            if not current['access_token'] or current['access_token'] == acct['access_token']:
                return False
            if 0 < current['expires_at'] <= time.time() or await _account_paused(current):
                return False
            acct.update(current)
            return True

        ok, _msg, fields = await renew.refresh_and_save(path.name, path.parent, current)
        if ok:
            acct.update(fields)
        return ok
    except (ValueError, OSError) as exc:
        logger.warning('分组账号令牌自动续期失败 uid=%s: %s', acct.get('uid', '')[:8], type(exc).__name__)
        return False


class _GroupResponse:
    """与 `httpx.Response` 读写接口完全兼容的响应包装对象。"""

    def __init__(
        self,
        status_code: int,
        *,
        json_data: object = None,
        raw_bytes: bytes | None = None,
        headers: dict[str, str] | None = None,
        byte_stream: AsyncIterator[bytes] | None = None,
        closer=None,
        account_label: str = '',
    ) -> None:
        self.status_code = status_code
        self.wb_group_account = str(account_label or '').strip()
        self._json_data = json_data
        if raw_bytes is not None:
            self._raw = raw_bytes
        elif json_data is not None:
            self._raw = json.dumps(json_data, ensure_ascii=False).encode('utf-8')
        else:
            self._raw = b''
        base_headers = {'content-type': 'application/json'}
        if headers:
            for k, v in headers.items():
                if k.lower() == GROUP_ACCOUNT_HEADER:
                    if not self.wb_group_account and v:
                        self.wb_group_account = str(v).strip()
                    continue
                base_headers[k.lower()] = v
        self.headers = httpx.Headers(base_headers)
        self._stream = byte_stream
        self._closer = closer
        self._closed = False

    @property
    def text(self) -> str:
        return self._raw.decode('utf-8', errors='replace')

    def json(self) -> object:
        if self._json_data is not None:
            return self._json_data
        return json.loads(self.text)

    async def aread(self) -> bytes:
        if self._stream is not None:
            chunks: list[bytes] = []
            async for chunk in self._stream:
                chunks.append(chunk)
            self._stream = None
            self._raw = b''.join(chunks)
        return self._raw

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        if self._stream is not None:
            stream, self._stream = self._stream, None
            async for chunk in stream:
                yield chunk
        elif self._raw:
            yield self._raw

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._closer is not None:
            await self._closer()


def _oai_err_response(
    message: str,
    status_code: int,
    *,
    err_type: str = 'api_error',
    code: str | None = None,
    account_label: str = '',
    retry_at: float | None = None,
) -> _GroupResponse:
    headers = {GROUP_ACCOUNT_HEADER: account_label} if account_label else {}
    if retry_at is not None and math.isfinite(retry_at):
        headers['retry-after'] = str(max(1, math.ceil(retry_at - time.time())))
    return _GroupResponse(
        status_code,
        json_data={'error': {'message': message, 'type': err_type, 'code': code}},
        headers=headers,
    )


def _cached_model_error(
    gkey: str, accounts: list[dict], target_realm: str, bare_model: str,
) -> _GroupResponse | None:
    """同版本全组仅因同一模型限制被跳过时，保持第一次的 404/429。

    在任务占满、停用、整号冷却、版本不匹配或多种原因混杂时保留通用 503。
    不向客户端返回账号标识、分组名或数量。
    """
    now = time.time()
    reasons: set[str] = set()
    first_reset = float('inf')
    with _lock:
        for acct in accounts:
            if acct['realm'] != target_realm:
                continue
            rt = _runtime_for(gkey, acct['uid'])
            block = rt.model_blocks.get(bare_model)
            if (not block or block[0] <= now or not rt.healthy_for_model(now, '')
                    or rt.in_flight >= _MAX_IN_FLIGHT_PER_ACCOUNT
                    or (0 < acct['expires_at'] <= now and not acct['refresh_token'])):
                return None
            reasons.add(block[1])
            first_reset = min(first_reset, block[0])
    if reasons == {_MODEL_MISSING_REASON}:
        return _oai_err_response('11102: service info not found', 404,
                                 err_type='invalid_request_error', code='model_not_found')
    if reasons == {_MODEL_RATE_REASON}:
        return _oai_err_response('6004: model rate limit', 429,
                                 err_type='rate_limit_error', code='rate_limit_exceeded',
                                 retry_at=first_reset)
    return None


def _first_event_failure(
    gkey: str, uid: str, bare_model: str, code: object, message: str,
    raw: str, path: str, label: str,
) -> dict:
    """仅在上游尚未输出内容时调用。分流确定的请求错误，其余沿用原有策略。"""
    if str(code) in _CHAT_BAD_REQUEST_CODES:
        return {
            'kind': 'client_error',
            'response': _oai_err_response(
                (message or 'Invalid request')[:500], 400, err_type='invalid_request_error',
                code=str(code), account_label=label,
            ),
        }
    verdict = _classify_failure(gkey, uid, bare_model, 502, code, raw, path=path)
    return {
        'kind': verdict,
        'message': (f'{code}: {message}' if code else message or raw)[:500],
        'until': _parse_reset_until(raw, time.time()) if verdict == 'rate_limit' else None,
    }


class GroupPoolClient:
    """面向单个同址账号分组的异步上游客户端（替代直连默认上游的 `httpx.AsyncClient`）。"""

    def __init__(self, upstream: dict, timeout: float = 120, *, connect: float = 5) -> None:
        self.upstream = upstream
        self.timeout = timeout
        self.connect = connect

    async def __aenter__(self) -> 'GroupPoolClient':
        return self

    async def __aexit__(self, *args: object) -> bool:
        await self.aclose()
        return False

    async def aclose(self) -> None:
        return None

    def build_request(self, method: str, url: str, *, json: object = None,
                      headers: dict | None = None, **kwargs: object) -> dict:
        return {
            'method': method.upper(),
            'url': url,
            'json': json,
            'headers': dict(headers or {}),
        }

    async def get(self, url: str, *, headers: dict | None = None, **kwargs: object) -> _GroupResponse:
        if url.rstrip('/').endswith('/v1/models'):
            return await self._handle_models()
        return _oai_err_response(f'不支持的分组端点：{url}', 404, code='not_found')

    async def post(self, url: str, *, json: object = None,
                   headers: dict | None = None, **kwargs: object) -> _GroupResponse:
        return await self.send(self.build_request('POST', url, json=json, headers=headers))

    async def send(self, req: dict, *, stream: bool = False) -> _GroupResponse:
        method = str(req.get('method') or 'POST').upper()
        url = str(req.get('url') or '')
        if method == 'GET':
            return await self.get(url, headers=req.get('headers'))
        body = req.get('json') if isinstance(req.get('json'), dict) else {}
        hdrs = dict(req.get('headers') or {})
        url = url.rstrip('/')
        if url.endswith('/v1/tools/search'):
            return await self._handle_tool_search(body)
        if '/v1/tools/search/' in url:
            return await self._handle_tool_search(body, path_realm=url.rsplit('/v1/tools/search/', 1)[1])
        return await self._handle_chat(body, hdrs, want_stream=stream)

    def _auth_dir(self) -> Path:
        return Path(str(self.upstream.get('auth_dir') or '').strip())

    async def _open_account_client(self, acct: dict):
        proxy = config.account_proxy(acct)
        if proxy is None:
            return config.http_client(self.timeout, connect=self.connect)
        return config.http_client(self.timeout, connect=self.connect, proxy=proxy)

    async def _handle_chat(
        self,
        body: dict,
        inbound_headers: dict,
        *,
        want_stream: bool,
    ) -> _GroupResponse:
        group_dir = self._auth_dir()
        gkey = _group_key(self.upstream)
        accounts = _load_group_accounts(group_dir)
        requested_model = str(body.get('model') or '').strip()
        target_realm, bare_model = split_model_realm(requested_model)
        if not bare_model:
            return _oai_err_response('model 不能为空', 400, err_type='invalid_request_error', code='invalid_model')

        if not accounts:
            return _oai_err_response(
                '绑定分组内没有可用账号（未回退至分组外账号池）',
                503,
                code='no_healthy_account',
            )

        sticky_key = _extract_sticky_key(body)
        outbound_body = _prepare_outbound_body(body, bare_model)
        trace_id = inbound_headers.get('X-Trace-ID') or inbound_headers.get('x-trace-id')
        conv_id = ''
        if sticky_key.startswith('conv:'):
            conv_id = sticky_key[5:]
        if not conv_id:
            conv_id = uuid.uuid4().hex
        turn_req_id = uuid.uuid4().hex

        tried: set[str] = set()
        saw_any_attempt = False
        reserve_skipped = False
        all_model_missing = True
        best_rate_limit_msg: str | None = None
        best_rate_limit_until: float = float('inf')
        last_error_msg = ''
        last_account_label = ''

        deadline = time.monotonic() + min(max(float(self.timeout), 30.0),
                                          _MAX_REQUEST_SECONDS)
        max_attempts = min(max(3, len(accounts)), _MAX_RETRY_ATTEMPTS)
        for _ in range(max_attempts):
            if time.monotonic() >= deadline:
                last_error_msg = '组内重试超出总时长预算'
                break
            acct = _select_next_account(
                gkey,
                accounts,
                target_realm=target_realm,
                bare_model=bare_model,
                tried=tried,
                sticky_key=sticky_key,
            )
            if acct is None:
                break

            uid = acct['uid']
            tried.add(uid)
            if acct.get('credit_reserve_conflict'):
                reserve_skipped = True
                continue
            label = format_account_label(acct.get('nickname', ''), uid)

            # 已过期但持有 refresh_token 时先自动续期
            now = time.time()
            refreshed_once = False
            if (acct['expires_at'] > 0 and now >= acct['expires_at']) or not acct['access_token']:
                refreshed_once = True
                if not await _try_refresh_account_token(acct):
                    saw_any_attempt = True
                    last_account_label = label
                    _classify_failure(gkey, uid, bare_model, 0, 'refresh_failed', 'token expired and refresh failed')
                    all_model_missing = False
                    last_error_msg = '分组账号令牌已过期且自动续期失败'
                    continue

            if not _begin_attempt(gkey, uid):
                continue
            guard = spendguard.SpendGuard()
            outcome = None
            try:
                outcome = await self._attempt_single_account_chat(
                    guard=guard,
                    gkey=gkey,
                    acct=acct,
                    label=label,
                    bare_model=bare_model,
                    requested_model=requested_model,
                    outbound_body=outbound_body,
                    conv_id=conv_id,
                    turn_req_id=turn_req_id,
                    trace_id=trace_id,
                    want_stream=want_stream,
                    refreshed_once=refreshed_once,
                )
            finally:
                # 流式成功接管时 in_flight 在流关闭时扣减；非流式或失败在此处立即释放
                if not getattr(outcome, '_holds_inflight', False):
                    _finish_attempt(gkey, uid, guard)

            kind = outcome['kind']
            if kind == spendguard.CODE:
                reserve_skipped = True
                continue
            saw_any_attempt = True
            last_account_label = label
            if kind == 'ok':
                return outcome['response']
            if kind in ('client_error', 'no_retry'):
                return outcome['response']
            if kind == 'model_missing':
                last_error_msg = outcome['message']
                continue

            all_model_missing = False
            last_error_msg = outcome['message']
            if kind == 'rate_limit':
                until = float(outcome.get('until') or float('inf'))
                if until <= best_rate_limit_until or best_rate_limit_msg is None:
                    best_rate_limit_until = until
                    best_rate_limit_msg = outcome['message']

        if not saw_any_attempt:
            if reserve_skipped:
                return _oai_err_response(spendguard.MESSAGE, 503, code=spendguard.CODE)
            cached = _cached_model_error(gkey, accounts, target_realm, bare_model)
            if cached is not None:
                return cached
        if saw_any_attempt and all_model_missing:
            return _oai_err_response(
                last_error_msg or '11102: service info not found',
                404,
                err_type='invalid_request_error',
                code='model_not_found',
                account_label=last_account_label,
            )
        if best_rate_limit_msg is not None:
            return _oai_err_response(
                best_rate_limit_msg,
                429,
                err_type='rate_limit_error',
                code='rate_limit_exceeded',
                account_label=last_account_label,
                retry_at=best_rate_limit_until,
            )
        detail = f'（最后原因：{last_error_msg}）' if last_error_msg else ''
        return _oai_err_response(
            f'绑定分组内当前没有可用的{("国际版" if target_realm == "global" else "国内版")}账号'
            f'{detail}；已严格阻断向分组外账号池回退',
            503,
            code='no_healthy_account',
            account_label=last_account_label,
        )

    async def _attempt_single_account_chat(
        self,
        *,
        guard: spendguard.SpendGuard,
        gkey: str,
        acct: dict,
        label: str,
        bare_model: str,
        requested_model: str,
        outbound_body: dict,
        conv_id: str,
        turn_req_id: str,
        trace_id: str | None,
        want_stream: bool,
        refreshed_once: bool,
    ) -> dict:
        uid = acct['uid']
        if await _account_paused(acct):
            return {'kind': 'rotate',
                    'message': '分组账号已保护性暂停，未向腾讯发送请求'}
        acct_realm, base, headers = tencent.build_chat_headers_for_account(
            acct,
            conversation_id=conv_id,
            request_id=turn_req_id,
            trace_id=trace_id,
        )
        paths = realmsvc.chat_paths(acct_realm)
        did_refresh = refreshed_once

        idx = 0
        while idx < len(paths):
            # 续期和切换路径后必须按实际发送的模型、凭据重新核验。
            if not await guard.allows(acct, chat_model=bare_model, chat_base=base):
                return {'kind': spendguard.CODE}
            path = paths[idx]
            url = f'{base}{path}'

            # 异常文本可能含代理凭据、内部域名。只向调用方返回通用原因；
            # 账号归属通过 wb_group_account 写管理端日志，绝不拼进消息。
            if not want_stream:
                try:
                    async with (await self._open_account_client(acct)) as client:
                        resp = await client.post(url, json=outbound_body, headers=headers,
                                                 **guard.request_options)
                        raw = await resp.aread()
                        status_code = resp.status_code
                except Exception:  # noqa: BLE001
                    _classify_failure(gkey, uid, bare_model, 502, 'transport_error', '')
                    return {'kind': 'rotate', 'message': '上游连接失败'}

                if status_code >= 400:
                    text = raw.decode('utf-8', errors='replace')
                    code, msg = tencent._parse_error_body(text, status_code)
                    if tencent._is_channel_check(code, text) and idx < len(paths) - 1:
                        idx += 1
                        continue
                    if (status_code in (404, 405) and str(code) != '11102'
                            and 'service info not found' not in text.lower() and idx < len(paths) - 1):
                        idx += 1
                        continue
                    if (status_code == 401 or str(code) == '12153') and not did_refresh and acct.get('refresh_token'):
                        did_refresh = True
                        if await _try_refresh_account_token(acct):
                            _, base, headers = tencent.build_chat_headers_for_account(
                                acct, conversation_id=conv_id, request_id=turn_req_id, trace_id=trace_id,
                            )
                            continue
                    verdict = _classify_failure(gkey, uid, bare_model, status_code, code, text, path=path)
                    err_msg = f'{code}: {msg}' if code and msg else (msg or text[:300])
                    if verdict == 'client_error':
                        return {
                            'kind': 'client_error',
                            'response': _oai_err_response(
                                err_msg, status_code, err_type='invalid_request_error',
                                code=str(code or 'invalid_request'), account_label=label,
                            ),
                        }
                    return {
                        'kind': verdict,
                        'message': text[:500] if status_code == 429 or str(code) == '6004' else err_msg,
                        'until': _parse_reset_until(text, time.time()) if verdict == 'rate_limit' else None,
                    }

                completion, stream_err = tencent.aggregate_chat_sse(raw, fallback_model=requested_model)
                if stream_err is not None:
                    s_code = stream_err.get('code')
                    s_raw = str(stream_err.get('raw') or stream_err.get('message') or '')
                    if tencent._is_channel_check(s_code, s_raw) and idx < len(paths) - 1:
                        idx += 1
                        continue
                    if stream_err.get('partial'):
                        # 已经产生内容后再换号会重复生成、重复计费；把这次失败
                        # 如实返回，不再重试。
                        return {
                            'kind': 'no_retry',
                            'response': _oai_err_response(
                                str(stream_err.get('message') or s_raw)[:500],
                                502, err_type='upstream_error',
                                code='upstream_stream_error', account_label=label,
                            ),
                        }
                    return _first_event_failure(
                        gkey, uid, bare_model, s_code, str(stream_err.get('message') or ''),
                        s_raw, path, label)

                _note_success(gkey, uid)
                return {
                    'kind': 'ok',
                    'response': _GroupResponse(
                        200,
                        json_data=completion,
                        headers={
                            'content-type': 'application/json',
                            GROUP_ACCOUNT_HEADER: label,
                        },
                    ),
                }

            # 流式路径：先建连并预读首块，以拦截 HTTP >= 400、空流或首帧渠道校验失败
            client = None
            try:
                client = await self._open_account_client(acct)
                req = client.build_request('POST', url, json=outbound_body, headers=headers)
                resp = await client.send(req, stream=True, **guard.request_options)
            except anyio.get_cancelled_exc_class():
                if client is not None:
                    await _close_group_stream(None, client)
                raise
            except Exception:  # noqa: BLE001
                if client is not None:
                    await _close_group_stream(None, client)
                _classify_failure(gkey, uid, bare_model, 502, 'transport_error', '')
                return {'kind': 'rotate', 'message': '上游连接失败'}

            if resp.status_code >= 400:
                status_code = resp.status_code
                try:
                    raw = await resp.aread()
                except Exception:  # noqa: BLE001 - 保留已收到的状态码，避免输出传输异常
                    raw = f'HTTP {status_code}'.encode()
                finally:
                    await _close_group_stream(resp, client)
                text = raw.decode('utf-8', errors='replace')
                code, msg = tencent._parse_error_body(text, status_code)
                if tencent._is_channel_check(code, text) and idx < len(paths) - 1:
                    idx += 1
                    continue
                if (status_code in (404, 405) and str(code) != '11102'
                        and 'service info not found' not in text.lower() and idx < len(paths) - 1):
                    idx += 1
                    continue
                if (status_code == 401 or str(code) == '12153') and not did_refresh and acct.get('refresh_token'):
                    did_refresh = True
                    if await _try_refresh_account_token(acct):
                        _, base, headers = tencent.build_chat_headers_for_account(
                            acct, conversation_id=conv_id, request_id=turn_req_id, trace_id=trace_id,
                        )
                        continue
                verdict = _classify_failure(gkey, uid, bare_model, status_code, code, text, path=path)
                err_msg = f'{code}: {msg}' if code and msg else (msg or text[:300])
                if verdict == 'client_error':
                    return {
                        'kind': 'client_error',
                        'response': _oai_err_response(
                            err_msg, status_code, err_type='invalid_request_error',
                            code=str(code or 'invalid_request'), account_label=label,
                        ),
                    }
                return {
                    'kind': verdict,
                    'message': text[:500] if status_code == 429 or str(code) == '6004' else err_msg,
                    'until': _parse_reset_until(text, time.time()) if verdict == 'rate_limit' else None,
                }

            byte_iter = resp.aiter_bytes()
            try:
                first_chunk = await _read_initial_data(byte_iter)
            except anyio.get_cancelled_exc_class():
                await _close_group_stream(resp, client)
                raise
            except StopAsyncIteration:
                await _close_group_stream(resp, client)
                _classify_failure(gkey, uid, bare_model, 502, 'empty_stream', 'empty stream')
                return {'kind': 'rotate', 'message': '上游返回空流'}
            except Exception:  # noqa: BLE001
                await _close_group_stream(resp, client)
                _classify_failure(gkey, uid, bare_model, 502, 'stream_error', '')
                return {'kind': 'rotate', 'message': '上游响应读取失败'}

            # 检查首块是否已经是无 choices 的立即业务错误帧（如 6004 / 11102 / 11-128）
            first_text = first_chunk.decode('utf-8', errors='replace')
            early_err = _detect_first_chunk_error(first_text)
            if early_err is not None:
                await _close_group_stream(resp, client)
                e_code, e_msg = early_err
                if tencent._is_channel_check(e_code, first_text) and idx < len(paths) - 1:
                    idx += 1
                    continue
                return _first_event_failure(
                    gkey, uid, bare_model, e_code, e_msg, first_text, path, label)

            closed = False

            async def _close_resources() -> None:
                nonlocal closed
                if closed:
                    return
                closed = True
                # 这里先于网关的 finally 运行。客户端断开后，已取消的作用域会
                # 在每个 await 处再次取消。必须在本层保护关闭操作，并且无论哪一步
                # 失败都要归还名额，否则同一账号断开两次后就会永久命中并发上限。
                try:
                    await _close_group_stream(resp, client)
                finally:
                    _finish_attempt(gkey, uid, guard)

            async def _stream_bytes() -> AsyncIterator[bytes]:
                # 只透传上游 chunk：网关的 SSE 不变量禁止自造 `[DONE]` 帧
                # （自造帧会引入重编码/兼容风险，客户端应按 EOF 收尾）。
                try:
                    yield first_chunk
                    async for chunk in byte_iter:
                        yield chunk
                    _note_success(gkey, uid)
                finally:
                    await _close_resources()

            out_resp = _GroupResponse(
                200,
                headers={
                    'content-type': resp.headers.get('content-type', 'text/event-stream'),
                    GROUP_ACCOUNT_HEADER: label,
                },
                byte_stream=_stream_bytes(),
                closer=_close_resources,
            )
            res_dict = {'kind': 'ok', 'response': out_resp}
            # 标记该返回由流生成器自行释放 in_flight
            return _InFlightHandOff(res_dict)

        return {'kind': 'rotate', 'message': '所有候选对话路径均不可用'}

    async def _handle_models(self) -> _GroupResponse:
        """仅使用本分组目录内的可用账号拉取模型清单（绝不穿透到默认上游池）。"""
        group_dir = self._auth_dir()
        accounts = _load_group_accounts(group_dir)
        if not accounts:
            return _oai_err_response(
                '绑定分组内没有可用账号（未回退至分组外账号池）',
                503, code='no_healthy_account')
        now = int(time.time())
        entries: list[dict] = []
        seen: set[str] = set()

        for target_realm in ('cn', 'global'):
            realm_accts = [
                a for a in accounts
                if a['realm'] == target_realm
                and not a.get('credit_reserve_conflict')
                and a['access_token']
                and not (a['expires_at'] > 0 and now >= a['expires_at'])
            ]
            for acct in realm_accts[:3]:
                if await _account_paused(acct):
                    continue
                try:
                    ok, models = await tencent.fetch_models(acct)
                except Exception:  # noqa: BLE001
                    continue
                if not ok or not isinstance(models, list) or not models:
                    continue
                for m in models:
                    if not isinstance(m, dict) or not m.get('id'):
                        continue
                    raw_id = str(m['id']).strip()
                    mid = (f'global:{raw_id}' if target_realm == 'global'
                           and not raw_id.lower().startswith('global:') else raw_id)
                    if mid in seen:
                        continue
                    seen.add(mid)
                    item: dict = {
                        'id': mid,
                        'object': 'model',
                        'created': now,
                        'owned_by': 'workbuddy',
                    }
                    if m.get('name'):
                        item['name'] = m['name']
                    ctx_len = m.get('context_length') or m.get('max_input_tokens')
                    if ctx_len:
                        item['context_length'] = ctx_len
                    if m.get('max_output_tokens'):
                        item['max_output_tokens'] = m['max_output_tokens']
                    if m.get('supports_images') is not None:
                        item['supports_images'] = bool(m['supports_images'])
                    if m.get('efforts'):
                        item['reasoning_supported_efforts'] = list(m['efforts'])
                    entries.append(item)
                break

        if not entries:
            return _oai_err_response(
                '绑定分组暂时取不到模型清单（组内账号均不可用）',
                503, code='model_catalog_unavailable')
        return _GroupResponse(200, json_data={'object': 'list', 'data': entries})

    async def _handle_tool_search(self, body: dict, *, path_realm: str = '') -> _GroupResponse:
        """组内执行一次搜索。准入前可跳过不可用账号，发出后不换账号重放。"""
        realm = body.get('realm', '')
        if realm not in ('', 'cn', 'global') or (path_realm and path_realm != realm):
            return _oai_err_response('搜索版本与路径不一致', 400,
                                     err_type='invalid_request_error', code='invalid_realm')
        realms = (realm,) if realm else ('cn', 'global')
        group_dir = self._auth_dir()
        gkey = _group_key(self.upstream)
        accounts = _load_group_accounts(group_dir)
        if not accounts:
            return _oai_err_response(
                '绑定分组内没有可用账号执行搜索',
                503,
                code='no_healthy_account',
            )

        q = str(body.get('query') or '').strip()
        for dom in body.get('blocked_domains') or []:
            d = str(dom or '').strip()
            if d:
                q += f' -site:{d}'
        max_results = int(body.get('max_results') or 5)
        max_results = max(1, min(20, max_results))
        up_payload: dict = {
            'query': q,
            'type': 'text2text',
            'max_results': max_results,
        }
        if body.get('allowed_domains'):
            up_payload['allowed_domains'] = body['allowed_domains']
        if body.get('freshness'):
            up_payload['freshness'] = body['freshness']

        tried: set[str] = set()
        reserve_skipped = 0
        last_err = ''
        last_label = ''

        for _ in range(min(max(3, len(accounts)), _MAX_RETRY_ATTEMPTS)):
            # 限定版本没有可用账号时直接失败，不能换到另一版本。
            acct = None
            for r_candidate in realms:
                acct = _select_next_account(
                    gkey, accounts, target_realm=r_candidate, bare_model='', tried=tried,
                )
                if acct is not None:
                    break
            if acct is None:
                break

            uid = acct['uid']
            tried.add(uid)
            if acct.get('credit_reserve_conflict'):
                reserve_skipped += 1
                continue
            if await _account_paused(acct):
                last_err = '分组账号已保护性暂停'
                continue

            if not _begin_attempt(gkey, uid):
                continue
            guard = spendguard.SpendGuard()
            try:
                # 搜索自身可能扣费，不能借用关联聊天模型的免费倍率。
                if not await guard.allows(acct):
                    reserve_skipped += 1
                    continue
                label = format_account_label(acct.get('nickname', ''), uid)
                last_label = label
                acct_realm, _, headers = tencent.build_chat_headers_for_account(acct)
                headers['Accept'] = 'application/json'
                search_base = AGENTTOOL_BASE_GLOBAL if acct_realm == 'global' else AGENTTOOL_BASE_CN
                async with (await self._open_account_client(acct)) as client:
                    resp = await client.post(
                        f'{search_base}{AGENTTOOL_SEARCH_PATH}',
                        json=up_payload,
                        headers=headers,
                        **guard.request_options,
                    )
                    raw = await resp.aread()
                    status_code = resp.status_code
            except Exception:  # noqa: BLE001
                _classify_failure(gkey, uid, '', 502, 'transport_error', '')
                return _oai_err_response('上游搜索连接失败', 502, code='upstream_unavailable',
                                         account_label=last_label)
            finally:
                _finish_attempt(gkey, uid, guard)

            text = raw.decode('utf-8', errors='replace')
            if not 200 <= status_code < 300:
                code, _ = tencent._parse_error_body(text, status_code)
                verdict = _classify_failure(gkey, uid, '', status_code, code, text)
                if status_code == 429 or verdict == 'rate_limit':
                    return _oai_err_response('上游网页搜索请求过于频繁', 429,
                                             err_type='rate_limit_error', code='rate_limit',
                                             retry_at=_parse_reset_until(text, time.time()), account_label=label)
                if verdict == 'client_error':
                    return _oai_err_response('上游拒绝搜索参数', 400, err_type='invalid_request_error',
                                             code='invalid_search_request', account_label=label)
                return _oai_err_response('上游拒绝搜索请求', 502, code='upstream_error', account_label=label)

            try:
                data = json.loads(text)
            except ValueError:
                return _oai_err_response('上游搜索响应无效', 502, code='invalid_response', account_label=label)

            if isinstance(data, dict) and data.get('code') == 15001:
                with _lock:
                    rt = _runtime_for(gkey, uid)
                    rt.cool_until = max(rt.cool_until, time.time() + 600.0)
                    rt.cool_reason = '15001 web search quota'
                return _oai_err_response('搜索配额已耗尽', 429, err_type='rate_limit_error',
                                         code='quota_web_search', account_label=label, retry_at=rt.cool_until)

            if isinstance(data, dict) and data.get('code') == 0:
                _note_success(gkey, uid)
            return _GroupResponse(
                200,
                json_data=data,
                headers={'content-type': 'application/json', GROUP_ACCOUNT_HEADER: label},
            )

        if reserve_skipped and reserve_skipped == len(tried):
            return _oai_err_response(spendguard.MESSAGE, 503, code=spendguard.CODE)
        return _oai_err_response(
            '绑定分组内没有可用账号完成搜索' + (f'：{last_err}' if last_err else ''),
            503,
            code='no_healthy_account',
            account_label=last_label,
        )


class _InFlightHandOff(dict):
    """带 `_holds_inflight=True` 标记的返回字典，表明流式生成器负责最终释放 in_flight。"""
    _holds_inflight = True


async def _close_group_stream(resp: httpx.Response | None, client: httpx.AsyncClient) -> None:
    """预读、请求中断、正常结束均须释放上游连接，清理故障不能覆盖原始请求结果。"""
    try:
        with anyio.CancelScope(shield=True):
            try:
                if resp is not None:
                    await resp.aclose()
            finally:
                await client.aclose()
    except Exception as exc:  # noqa: BLE001 - 只记异常类型，避免输出代理凭据
        logger.warning('分组流式连接关闭失败（%s）', type(exc).__name__)


async def _read_initial_data(chunks: AsyncIterator[bytes]) -> bytes:
    """只在首行 data: 被传输层拆开时补读，不能把半个 JSON 当作成功开流。

    完整行和保活帧立即转交网关。最多预读到首行结束或 64 KiB，已读字节完整
    保留，即使最后一块还包含下一个事件也绝不截断。
    """
    first = await anext(chunks)
    limit = 64 * 1024
    if b'\n' in first or b'\r' in first or len(first) >= limit:
        return first
    prefix = first.lstrip()
    if not prefix or not (prefix.startswith(b'data:') or b'data:'.startswith(prefix)):
        return first
    buf = bytearray(first)
    # 零星发送的残缺首行会不断重置 HTTP 的 read timeout，仍需总时长上限。
    with anyio.fail_after(_MAX_REQUEST_SECONDS):
        async for chunk in chunks:
            buf.extend(chunk)
            if b'\n' in chunk or b'\r' in chunk or len(buf) >= limit:
                break
    return bytes(buf)


def _detect_first_chunk_error(text: str) -> tuple[object, str] | None:
    """检查流式首块是否只包含立即返回的错误帧（尚无正常 choices 输出）。"""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith('data:'):
            continue
        payload = line[5:].strip()
        if not payload or payload == '[DONE]':
            continue
        try:
            obj = json.loads(payload)
        except ValueError:
            return None
        if not isinstance(obj, dict):
            return None
        if obj.get('choices'):
            return None
        if obj.get('error'):
            err = obj['error']
            if isinstance(err, dict):
                return tencent._error_fields(err)
            return None, str(err)
        if obj.get('code') not in (None, 0, 200):
            return obj.get('code'), str(obj.get('msg') or obj.get('message') or '')
    return None


def upstream_client(upstream: dict | None, timeout: float, *, connect: float = 5):
    """按分组路由形态返回对应的异步客户端：
    · 同址独立账号目录分组 → `GroupPoolClient`（严格组内选号直连）；
    · 默认分组或异址独立上游实例 → `config.http_client`（既有远端转发路径，零改动）。
    """
    if upstreamsvc.uses_local_group_pool(upstream):
        assert upstream is not None
        return GroupPoolClient(upstream, timeout=timeout, connect=connect)
    return config.http_client(timeout, connect=connect)


def group_pool_status(upstream: dict) -> dict:
    """汇总同址分组的本端账号池运行时状态（与上游 `/status` 结构完全对齐）。

    用于余额接口（`routers/balance.py`）统计该分组自身的可用积分，避免把默认池的
    组外账号积分误算进分组密钥的余额里。
    """
    auth_dir_raw = str(upstream.get('auth_dir') or '').strip()
    if not auth_dir_raw:
        zero = {'total': 0, 'healthy': 0, 'cooling': 0, 'disabled': 0}
        return {'connected': False, 'accounts': [], 'total': 0, 'healthy': 0,
                'cooling': 0, 'disabled': 0,
                'realm_totals': {'cn': dict(zero), 'global': dict(zero)}}
    from . import accountrisk

    accounts = _load_group_accounts(Path(auth_dir_raw))
    pauses = accountrisk.local_pauses(auth_dir_raw)
    gkey = _group_key(upstream)
    now = time.time()

    snap_by_uid: dict[str, float] = {}
    try:
        snapshot = creditsvc.snapshot_entries(accounts=accounts, auth_dir=auth_dir_raw)
        for row in snapshot.get('accounts') or []:
            if isinstance(row, dict) and row.get('uid') and isinstance(row.get('credits'), (int, float)):
                snap_by_uid[str(row['uid'])] = float(row['credits'])
    except Exception:  # noqa: BLE001
        pass

    pool_accounts: list[dict] = []
    healthy = 0
    cooling = 0
    disabled = 0
    # 与上游 `/status` 的 realm_totals 同形：仪表盘按当前版本取数，缺了它
    # 会把两个版本合计当成单版本显示。
    realm_totals = {
        'cn': {'total': 0, 'healthy': 0, 'cooling': 0, 'disabled': 0},
        'global': {'total': 0, 'healthy': 0, 'cooling': 0, 'disabled': 0},
    }

    with _lock:
        for acct in accounts:
            if acct.get('credit_reserve_conflict'):
                continue
            try:
                reserve = validate_credit_reserve(acct.get('credit_reserve', 0))
            except ValueError:
                continue
            uid = acct['uid']
            rt = _runtime_for(gkey, uid)
            risk = pauses.get(uid)
            cool_until = max(rt.cool_until, risk['until'] if risk else 0)
            is_cooling = cool_until > now or risk is not None
            cool_rem = max(0, int(cool_until - now))
            rate_models = [
                {'model': m, 'reason': reason, 'remaining_sec': max(0, int(until - now)),
                 'until': _dt.datetime.fromtimestamp(until, _dt.timezone.utc).isoformat()}
                for m, (until, reason) in rt.model_blocks.items()
                if until > now
            ]
            # 模型台账独立于整号冷却，前端按 until 判定；其它模型仍可被选中。
            is_dis = rt.disabled
            bucket = realm_totals.get(acct['realm']) or realm_totals['cn']
            bucket['total'] += 1
            if is_dis:
                disabled += 1
                bucket['disabled'] += 1
            elif is_cooling or rt.manual_disabled:
                cooling += 1
                bucket['cooling'] += 1
            else:
                healthy += 1
                bucket['healthy'] += 1
            pool_accounts.append({
                'uid': uid,
                'nickname': acct['nickname'],
                'realm': acct['realm'],
                'credits': snap_by_uid.get(uid),
                'credit_reserve': reserve,
                'refresh_risk': risk,
                'cooling': is_cooling,
                'cool_remaining_sec': cool_rem or None,
                'rate_limited_models': rate_models,
                'disabled': is_dis,
                'disabled_reason': rt.disabled_reason,
                'manual_disabled': rt.manual_disabled,
                'manual_reason': rt.manual_reason,
                'in_flight': rt.in_flight,
                'success_count': rt.success_count,
                'err_total': rt.err_total,
                'consecutive_fails': rt.consecutive_fails,
                'last_success': rt.last_success,
                'last_err': rt.last_err,
            })

    return {
        'connected': True,
        'accounts': pool_accounts,
        'total': len(pool_accounts),
        'healthy': healthy,
        'cooling': cooling,
        'disabled': disabled,
        'realm_totals': realm_totals,
    }
