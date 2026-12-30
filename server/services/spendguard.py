"""同址分组和面板探测共用的单次消费准入（#599）。"""
from __future__ import annotations

import math
import re
import threading
from pathlib import Path

import anyio
import httpx

from . import realm, spendbalance
from .creditreserve import validate_credit_reserve


CODE = 'credit_reserve'
MESSAGE = '积分保留保护已拦截新请求，请检查可用余额或稍后重试'
PROBE_MESSAGE = '积分保留保护已跳过本次探测（credit_reserve）'
_VERIFICATION_REASONS = frozenset({
    'schema', 'group_mismatch', 'identity', 'incomplete', 'amount',
    'unverified', 'timeout', 'unavailable', 'stale',
})
RESERVE_REASONS = _VERIFICATION_REASONS | {'insufficient', 'busy'}
_CHECK_TIMEOUT = 5.0
_CHAT = {'cn': 'https://copilot.tencent.com', 'global': 'https://www.workbuddy.ai'}
_ZERO = re.compile(r'x0(?:\.0+)?')

# 不能让两次请求依据同一份尚未扣费的余额并发放行。锁只保护名额表，
# 网络请求和流式输出期间只占用该账号的名额，不阻塞其他账号。
_lock = threading.Lock()
_active: dict[tuple[str, str], int] = {}


def _current_source(auth: dict) -> bool:
    """只复核本次消费选中的原始文件，不能用已改名、换绑或旧保留值的快照。"""
    from . import grouppool, wb2api

    if auth.get('credit_reserve_conflict'):
        return False
    path = auth.get('_spend_path') or auth.get('path')
    if path is None:
        return True
    if not isinstance(path, Path):
        return False
    raw = wb2api.read_account_file(path.name, path.parent)
    current = grouppool._parse_group_account(path, raw)
    if current is None or validate_credit_reserve(current['credit_reserve']) != auth.get('credit_reserve', 0):
        return False
    if current['realm'] != realm.realm_of(auth):
        return False
    for field in ('uid', 'access_token', 'enterprise_id', 'domain', 'proxy', 'proxy_session', 'device_token'):
        if current[field] != str(auth.get(field) or '').strip():
            return False
    # 同址分组选号时已检查活动文件冲突。目录发生变化或来自面板单号探测时，
    # 再检查是否出现同 UID 的另一份活动文件，避免用未设置阈值的副本消费。
    if path.parent.stat().st_mtime_ns != auth.get('_spend_dir_stamp'):
        for active in grouppool._load_group_accounts(path.parent):
            if active['uid'] != current['uid']:
                continue
            if active.get('credit_reserve_conflict'):
                return False
            # 手动探测允许指定已停用文件，但不能借此绕过同一活动账号的保护。
            if path.name.endswith('.disabled') and validate_credit_reserve(active['credit_reserve']):
                return False
    return True


class SpendGuard:
    """一次消费持有一个对象。重试路径需重新核验，流式请求在连接关闭时释放。"""

    def __init__(self) -> None:
        self._key: tuple[str, str] | None = None
        self._protected = False
        self.reserve_reason = 'unverified'
        # 预检中的远端拒绝与本地余额不足分开处理，不保存上游原文和身份头。
        self.refusal: tuple[int, str, str, int | None] | None = None

    def observe(self, response) -> None:
        from . import tencent

        self.refusal = tencent._dispatch_rejection(response)

    def _deny(self, reason: str) -> bool:
        self.reserve_reason = reason
        return False

    def _acquire(self, key: tuple[str, str], *, protected: bool) -> bool:
        # 未开启时并行度保持不变，但记住尚未结束的请求。管理员在流输出中
        # 开启保护后，新的消费必须等旧请求结束，才能用新余额进行判断。
        with _lock:
            if self._key is not None:
                return self._key == key and self._protected == protected
            if protected and key in _active:
                return False
            _active[key] = _active.get(key, 0) + 1
            self._key = key
            self._protected = protected
            return True

    def release(self) -> None:
        with _lock:
            if self._key is not None:
                _active[self._key] -= 1
                if not _active[self._key]:
                    del _active[self._key]
                self._key = None

    @property
    def request_options(self) -> dict:
        return {'follow_redirects': False}

    async def allows(self, auth: dict, *, chat_model: str = '', chat_base: str = '') -> bool:
        from . import tencent

        self.reserve_reason = 'unverified'
        try:
            reserve = validate_credit_reserve(auth.get('credit_reserve', 0))
            uid = str(auth.get('uid') or '').strip()
            version = realm.realm_of(auth)
            if reserve == 0:
                if not _current_source(auth):
                    return self._deny('stale')
                if uid and not self._acquire((version, uid), protected=False):
                    return self._deny('busy')
                return True
            token = auth.get('access_token')
            if not uid or not isinstance(token, str) or not token.strip():
                return self._deny('identity')
            stored = auth.get('_stored_realm') or realm.resolve_realm(auth.get('realm'), auth.get('domain'))
            if version != stored or realm.chat_base(version).rstrip('/') != _CHAT[version]:
                return self._deny('identity')
            if chat_base and chat_base.rstrip('/') != _CHAT[version]:
                return self._deny('identity')
            domain = str(auth.get('domain') or '')
            if '://' in domain and domain.rstrip('/') != _CHAT[version]:
                return self._deny('identity')
            enterprise = auth.get('enterprise_id') or ''
            if enterprise != enterprise.strip() or (version == 'global' and enterprise):
                return self._deny('identity')
            if not _current_source(auth):
                return self._deny('stale')
            if not self._acquire((version, uid), protected=True):
                return self._deny('busy')

            # 只查本次实际使用的凭据和线路，不读面板余额缓存、历史用量或公共模型表。
            snapshot = dict(auth)
            verification: dict = {}
            with anyio.fail_after(_CHECK_TIMEOUT):
                ok, balance, _, _ = await tencent.fetch_credits({
                    **snapshot, '_strict_credits': True, '_spend_check': self,
                    '_credit_verification': verification,
                })
                if self.refusal or not ok:
                    # 严格查询失败只能说明无法核实。余额不足仅由本次已核实的值判断。
                    reason = verification.get('reason')
                    if isinstance(reason, str) and reason in _VERIFICATION_REASONS:
                        return self._deny(reason)
                    return False
                if type(balance) not in (int, float) or not math.isfinite(balance) or balance < 0:
                    return self._deny('amount')
                allowed = balance > reserve or (
                    isinstance(chat_model, str) and bool(chat_model) and chat_model.strip() == chat_model
                    and await _confirmed_free(snapshot, version, chat_model, self)
                )
                if self.refusal:
                    return self._deny('unavailable')
                if snapshot != auth or realm.realm_of(auth) != version or not _current_source(auth):
                    return self._deny('stale')
                if not allowed:
                    return self._deny('insufficient')
                return True
        except (TimeoutError, httpx.TimeoutException):
            return self._deny('timeout')
        except httpx.RequestError:
            return self._deny('unavailable')
        except Exception:  # noqa: BLE001 - 查询失败或配置异常都不能放行，也不向外泄露凭据
            return False


async def _confirmed_free(auth: dict, version: realm.Realm, model: str, guard: SpendGuard) -> bool:
    """只认本账号当前版本 /v3/config 中唯一、可用且明确零倍率的对话模型。"""
    from . import tencent

    base = realm.chat_base(version).rstrip('/')
    if base != _CHAT[version]:
        return False
    headers = tencent._hdr(version, auth['access_token'], auth['uid'])
    headers['User-Agent'] = realm.cli_ua(version)
    headers['Cache-Control'] = 'no-cache, no-store'
    if auth.get('enterprise_id'):
        headers['X-Enterprise-Id'] = headers['X-Tenant-Id'] = auth['enterprise_id']
    async with tencent._account_http_client(auth) as client:
        response = await client.get(f'{base}{tencent.V3_CONFIG_PATH}', headers=headers,
                                    follow_redirects=False)
    guard.observe(response)
    if guard.refusal:
        return False
    data = spendbalance.verified_data(response)
    if not isinstance(data.get('models'), list):
        return False
    matches = [m for m in data['models'] if isinstance(m, dict) and m.get('id') == model]
    if len(matches) != 1:
        return False
    entry = matches[0]
    credits = entry.get('credits')
    if (entry.get('disabled', False) is not False or not isinstance(credits, str)
            or not _ZERO.fullmatch(credits)):
        return False
    tags = entry.get('tags', [])
    max_tokens = entry.get('maxoutputtokens', 0)
    return (isinstance(tags, list) and all(isinstance(tag, str) for tag in tags)
            and type(max_tokens) is int and max_tokens >= 0
            and not tencent.generation_kind_of(model, tags)
            and not tencent._non_chat_model(model, max_tokens, tags))
