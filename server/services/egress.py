"""流量分类出口路由、代理池健康与限流（纯标准库，可独立单测）。

本模块把「API 推理」与「账号类请求（登录 / 刷新令牌 / 签到 / 积分 / 任务）」
的路由拆成两条可独立配置的策略，同时补齐代理池的粘性、失败冷却与显式故障
切换。所有默认值都保持既有行为（`inherit` + 原优先级），老部署升级后不会
突然换出口。

设计约束：
  · 不把代理地址/密码写进日志或返回值；对外只出现**线路名**或固定标签
    （`direct` / `global` / `internal`）；
  · 账号类流量代理失败时默认 fail-closed，绝不静默直连泄漏真实出口；
  · 纯逻辑模块，不导入 httpx/fastapi（缺依赖时仍可直接跑单测）。
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import logging
import math
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass

from .. import config

logger = logging.getLogger('workbuddy.egress')

TRAFFIC_CLASSES = ('inference', 'account')
MODES = ('inherit', 'direct', 'proxy')
FAILOVER_MODES = ('fail_closed', 'pool', 'direct')
STICKY_MODES = ('window', 'hash', 'off')
DIRECT_LABEL = 'direct'
GLOBAL_LABEL = 'global'

def _route_label(route: str) -> str:
    """把线路表里的原始名字转成对外/内部标签。

    旧部署可能已有名为 `direct` / `global` 的代理线路（新保留名之前合法）；
    它们仍是真实代理线路，标签加前缀避免与内部哨兵混淆（健康/限流/日志）。
    """
    r = str(route or '')
    if r == config.DIRECT_ROUTE:
        return DIRECT_LABEL
    if r in (DIRECT_LABEL, GLOBAL_LABEL) and r in config.proxy_routes():
        return f'route:{r}'
    return r


def _decision_label(route: str, source: str) -> str:
    """按路由来源生成标签：只有真实线路名才做旧名加前缀，哨兵来源保持不变。"""
    if source in ('global',):
        return GLOBAL_LABEL
    if source in ('direct', 'bound-direct'):
        return DIRECT_LABEL
    if source in ('pool', 'bound', 'failover-pool'):
        return _route_label(route)
    return _route_label(route)


_CURRENT_CLASS = contextvars.ContextVar('wb_traffic_class', default='account')


def set_traffic_class(klass: str) -> None:
    _CURRENT_CLASS.set('inference' if klass == 'inference' else 'account')


def classify_current() -> str:
    return 'inference' if _CURRENT_CLASS.get() == 'inference' else 'account'


class EgressError(RuntimeError):
    """出口策略相关的用户可见错误（不包含代理凭据）。"""


@dataclass(frozen=True)
class RouteDecision:
    """一次出站的路由决定。

    proxy：真正传给 httpx 的值；``''`` 表示强制直连，``None`` 表示沿用
    ``config.http_client`` 的默认（全局代理/直连）语义。
    route：日志/指标用的稳定标签（线路名、``direct``、``global``）。
    source：决定来源，便于排障（bound / pool / global / fallback / failover）。
    """
    proxy: str | None
    route: str
    source: str
    klass: str = ''
    failover: str = 'fail_closed'
    # 解析时是否已知是显式代理（True 时 http_client 应显式传 proxy）；未配置
    # 全局代理的 inherit 路径为 False，调用形态与历史逐字一致。
    explicit: bool = False


def _routing_cfg() -> dict:
    getter = getattr(config, 'proxy_routing_config', None)
    if callable(getter):
        try:
            cfg = getter()
            if isinstance(cfg, dict):
                return cfg
        except Exception:  # noqa: BLE001 —— 读配置失败不得打断出站
            pass
    return {
        'inference_mode': 'inherit',
        'account_mode': 'inherit',
        'sticky_mode': 'window',
        'inference_failover': 'fail_closed',
        'account_failover': 'fail_closed',
        'exit_concurrency': 0,
        'exit_rate_per_min': 0,
        'account_concurrency': 0,
        'max_accounts_per_exit': 3,
        'failure_threshold': 3,
        'failure_cooldown_seconds': 60,
    }


def configured_traffic_mode(klass: str) -> str:
    """只读取显式流量分类配置（settings/env），不叠加「聊天走 SOCKS5」开关。

    用于管理端→上游这一跳的日志标签与 hop_decision：该跳目标通常是内网/本机
    地址，本来就不受出口代理影响；即使上游是公网地址，upstream.inference_direct
    也只约束上游发往腾讯的生成流量，不能把管理端到自己上游的连接强行改直连
    （否则会绕过用户配置的全局出口代理或在公网场景下泄漏出口）。
    """
    cfg = _routing_cfg()
    key = 'inference_mode' if klass == 'inference' else 'account_mode'
    mode = str(cfg.get(key) or 'inherit').lower()
    return mode if mode in MODES else 'inherit'


def traffic_mode(klass: str) -> str:
    mode = configured_traffic_mode(klass)
    # 全局「聊天请求也走 SOCKS5」开关（upstream.inference_direct=true 表示聊天直连）
    # 同时作用于管理端本地分组池发出的生成请求：未显式配置 direct/proxy 时跟随。
    # 只用于本地推理出口（select_route/open_client），不得作用于管理端→上游的 hop。
    if mode == 'inherit' and klass == 'inference':
        reader = getattr(config, 'upstream_inference_direct', None)
        if callable(reader):
            try:
                if reader() is True:
                    return 'direct'
            except Exception:  # noqa: BLE001 —— 读取失败保持 inherit 旧行为
                pass
    return mode


def failover_mode(klass: str) -> str:
    cfg = _routing_cfg()
    key = 'inference_failover' if klass == 'inference' else 'account_failover'
    mode = str(cfg.get(key) or 'fail_closed').lower()
    return mode if mode in FAILOVER_MODES else 'fail_closed'


def sticky_mode() -> str:
    mode = str(_routing_cfg().get('sticky_mode') or 'window').lower()
    return mode if mode in STICKY_MODES else 'window'


def _failover_label(klass: str) -> str:
    return failover_mode(klass)


def _is_direct_route(route: str) -> bool:
    # route:direct / route:global 是「用户真的建了同名代理线路」的加前缀标签，
    # 它们是代理而不是内部哨兵，不能按直连处理。
    return route in (DIRECT_LABEL, config.DIRECT_ROUTE)


def _is_health_tracked(route: str) -> bool:
    """线路健康冷却只跟踪具名代理线路；直连与全局兜底代理不参与冷却。"""
    return bool(route) and not _is_direct_route(route) and route != GLOBAL_LABEL


def _raw_route_name(route: str) -> str:
    """对外标签 → 线路表里的原始名字（用于健康/冷却/排除集合匹配）。"""
    label = str(route or '')
    if label in ('route:direct', 'route:global'):
        return label.split(':', 1)[1]
    return label


def _health_key(route: str) -> str:
    """健康/冷却表键：使用标签（真实线路的 direct/global 旧名已加 route: 前缀）。"""
    return str(route or '')


# ── 线路健康 / 失败冷却 ────────────────────────────────────────────────
_HEALTH_LOCK = threading.Lock()
_HEALTH: dict[str, dict] = {}


def _health_cfg() -> tuple[int, int]:
    cfg = _routing_cfg()
    try:
        threshold = max(1, int(cfg.get('failure_threshold') or 1))
    except (TypeError, ValueError):
        threshold = 1
    try:
        cooldown = max(0, int(cfg.get('failure_cooldown_seconds') or 0))
    except (TypeError, ValueError):
        cooldown = 0
    return threshold, cooldown


def is_cooling(route: str, now: float | None = None) -> bool:
    if not _is_health_tracked(route):
        return False
    key = _health_key(route)
    ts = time.time() if now is None else now
    with _HEALTH_LOCK:
        rec = _HEALTH.get(key)
        return bool(rec and float(rec.get('until') or 0) > ts)


def cooling_routes(now: float | None = None) -> set[str]:
    ts = time.time() if now is None else now
    with _HEALTH_LOCK:
        return {name for name, rec in _HEALTH.items()
                if float(rec.get('until') or 0) > ts}


def _safe_error(error: object) -> str:
    """运行时健康记录只保留错误类型/短码，剥离可能的 URL 凭据。"""
    text = str(error or '')
    if not text:
        return ''
    # 任何形如 scheme://user:pass@host 的片段都替换成 scheme://***@host
    import re as _re
    text = _re.sub(r'(?i)([a-z][a-z0-9+.-]*://)[^/@\s]+@', r'\1***@', text)
    return text[:120]


def note_failure(route: str, error: str = '') -> bool:
    """记一次传输层失败；返回是否由此进入冷却（用于精确日志）。"""
    if not _is_health_tracked(route):
        return False
    route = _health_key(route)
    threshold, cooldown = _health_cfg()
    ts = time.time()
    newly = False
    with _HEALTH_LOCK:
        if route not in _HEALTH and len(_HEALTH) >= 2000:
            # 上限：线路表增删时不让健康表无限增长；淘汰最久未活动的条目。
            oldest = min(_HEALTH, key=lambda k: float(_HEALTH[k].get('last_failure_at') or 0))
            _HEALTH.pop(oldest, None)
        rec = _HEALTH.setdefault(route, {
            'fails': 0, 'until': 0.0, 'last_error': '',
            'last_failure_at': 0.0, 'last_success_at': 0.0,
            'successes': 0, 'latency_ms': None,
        })
        # 上一轮冷却已结束：从 1 重新计数，避免冷却刚解除就立刻再次熔断。
        if float(rec.get('until') or 0) and float(rec['until']) <= ts:
            rec['fails'] = 0
            rec['until'] = 0.0
        rec['fails'] = int(rec.get('fails') or 0) + 1
        rec['last_failure_at'] = ts
        rec['last_error'] = _safe_error(error)
        if cooldown > 0 and rec['fails'] >= threshold:
            rec['until'] = ts + cooldown
            newly = True
    if newly:
        logger.warning('出口线路 %s 连续失败 %d 次，进入冷却 %ds（failover=%s）',
                       route, threshold, cooldown, failover_mode('account'))
    return newly


def note_success(route: str, latency_ms: int | None = None) -> None:
    if not _is_health_tracked(route):
        return
    route = _health_key(route)
    ts = time.time()
    with _HEALTH_LOCK:
        rec = _HEALTH.setdefault(route, {
            'fails': 0, 'until': 0.0, 'last_error': '',
            'last_failure_at': 0.0, 'last_success_at': 0.0,
            'successes': 0, 'latency_ms': None,
        })
        rec['fails'] = 0
        rec['until'] = 0.0
        rec['successes'] = int(rec.get('successes') or 0) + 1
        rec['last_success_at'] = ts
        if latency_ms is not None and latency_ms >= 0:
            try:
                rec['latency_ms'] = int(latency_ms)
            except (TypeError, ValueError):
                pass


def health_snapshot() -> dict[str, dict]:
    ts = time.time()
    with _HEALTH_LOCK:
        return {
            name: {**rec, 'cooling': float(rec.get('until') or 0) > ts}
            for name, rec in _HEALTH.items()
        }


def reset_health() -> None:
    with _HEALTH_LOCK:
        _HEALTH.clear()


# ── 路由决定 ───────────────────────────────────────────────────────────
def _pool_pick(auth: dict, exclude: frozenset[str] | set[str] = frozenset()
               ) -> tuple[str | None, str]:
    """从启用中的代理池挑一条（健康过滤 + 粘性），失败返回 (None, '')。"""
    available = config.pool_routes()
    excluded = {_raw_route_name(name) for name in exclude}
    candidates = [name for name in available if name not in excluded]
    if not candidates:
        return None, ''
    # 走 config 的公开访问器/既有选择器，保持策略与测试打桩口径一致。
    picker = getattr(config, '_sticky_pick', None)
    if callable(picker):
        chosen = picker(auth, candidates)
    else:
        chosen = config.choose_pool_route(candidates)
    if not chosen or chosen not in available:
        return None, ''
    config._validate_route(chosen, available[chosen])
    config.note_route_use(chosen)
    return config._render_for(auth, available[chosen]), chosen


def _failover_decision(auth: dict, klass: str, failed_route: str) -> RouteDecision | None:
    mode = failover_mode(klass)
    if mode == 'direct':
        return RouteDecision('', DIRECT_LABEL, 'failover-direct', klass, mode, explicit=True)
    if mode == 'pool':
        if not config.proxy_pool_config().get('enabled'):
            return None
        exclude = {_raw_route_name(x) for x in cooling_routes()} | {_raw_route_name(failed_route)}
        try:
            proxy, route = _pool_pick(auth, exclude)
        except Exception:  # noqa: BLE001 —— 切换失败时保持 fail-closed
            proxy, route = None, ''
        if route:
            return RouteDecision(proxy, _route_label(route), 'failover-pool', klass, mode,
                                 explicit=True)
    return None


def _apply_health(auth: dict, klass: str, proxy: str | None, route: str,
                  source: str, *, explicit: bool = False) -> RouteDecision:
    mode = failover_mode(klass)
    if route and is_cooling(route):
        alt = _failover_decision(auth, klass, route)
        if alt is not None:
            logger.warning('出口线路 %s 冷却中，按 failover=%s 切换到 %s',
                           route, mode, alt.route)
            return alt
        raise EgressError(
            f'出口线路 {route} 连续失败后处于冷却期（failover={mode}，不自动直连泄漏出口）；'
            f'请等待冷却结束、检查线路，或显式设置 failover=pool/direct')
    return RouteDecision(proxy, route, source, klass, mode, explicit=explicit)


_TRANSPORT_ERROR_NAMES = frozenset({
    'ConnectError', 'ConnectTimeout', 'ReadTimeout', 'WriteTimeout', 'PoolTimeout',
    'ReadError', 'WriteError', 'RemoteProtocolError', 'LocalProtocolError',
    'ProxyError', 'NetworkError', 'TimeoutError', 'ConnectionError', 'Timeout',
    'OSError', 'TransportError',
})


def _is_transport_error(exc: BaseException) -> bool:
    """是否属于链路/代理层失败（只有这类失败才计入线路健康与触发切换）。

    代理错配、DNS、连接拒绝、超时与协议握手失败都在此类；请求体校验等应用
    异常不应把健康线路打进冷却。
    """
    for cls in type(exc).__mro__:
        if cls.__name__ in _TRANSPORT_ERROR_NAMES:
            return True
        mod = str(getattr(cls, '__module__', ''))
        if mod.startswith(('httpx', 'httpcore', 'socksio', 'anyio')):
            return True
    return False


def select_route(auth: dict, klass: str = 'account') -> RouteDecision:
    """按流量类别解析本次出站路线（含健康冷却与显式故障切换）。"""
    kind = 'inference' if klass == 'inference' else 'account'
    mode = traffic_mode(kind)
    if mode == 'direct':
        return RouteDecision('', DIRECT_LABEL, 'class-direct', kind, failover_mode(kind),
                             explicit=True)
    if mode == 'proxy':
        cooling = {_raw_route_name(x) for x in cooling_routes()}
        try:
            proxy, route, source = config.resolve_account_proxy_route(
                auth, require_proxy=True,
                exclude=frozenset(cooling) if cooling else None)
        except ValueError as exc:
            if '冷却' in str(exc):
                alt = _failover_decision(auth, kind, '')
                if alt is not None:
                    return alt
                raise EgressError(
                    f'代理池所有线路均处于冷却期（failover={failover_mode(kind)}），'
                    f'已拒绝发出请求') from exc
            raise
        route = _decision_label(route, source)
        return _apply_health(auth, kind, proxy, route, source or 'proxy', explicit=True)

    # inherit：沿用既有优先级（绑定线路 → 代理池 → 全局 → 直连），只加健康过滤。
    cooling = {_raw_route_name(x) for x in cooling_routes()}
    try:
        proxy, route, source = config.resolve_account_proxy_route(
            auth, exclude=frozenset(cooling) if cooling else None)
    except ValueError as exc:
        # 代理池里所有线路都在冷却：交给故障切换策略决定，不要静默走全局/直连。
        if '冷却' in str(exc):
            alt = _failover_decision(auth, kind, '')
            if alt is not None:
                return alt
            raise EgressError(
                f'代理池所有线路均处于冷却期（failover={failover_mode(kind)}），'
                f'已拒绝发出请求') from exc
        raise
    route = _decision_label(route, source)
    explicit = bool(route and route not in (DIRECT_LABEL,)) or (source in ('global', 'bound-direct'))
    return _apply_health(auth, kind, proxy, route, source or 'inherit', explicit=explicit)


# ── 请求级路由上下文与客户端包装 ─────────────────────────────────────
import contextvars as _contextvars

_REQUEST_ROUTE: _contextvars.ContextVar[str] = _contextvars.ContextVar(
    'wb_egress_route', default='')


def set_current_route(route: str) -> None:
    """为当前请求任务记录出口标签（_record / 日志在无显式参数时读取）。"""
    _REQUEST_ROUTE.set(str(route or ''))


def current_request_route() -> str:
    return _REQUEST_ROUTE.get() or ''


def route_of(client: object) -> str:
    """取客户端包装上的出口标签；没有则返回空串。"""
    return str(getattr(client, 'egress_route', '') or '')


def hop_route_label(upstream: dict | None) -> str:
    """管理端 → 上游这一跳的兜底出口标签（日志用；不包含代理地址）。

    能拿到实际客户端时优先用 ``route_of(client)``（代理池线路名）；这里只
    在尚未构造客户端（错误路径）或 inherit 未改变调用形状时使用。proxy 模式
    配了代理池时返回 ``pool``，避免误记成 direct。
    """
    from urllib.parse import urlsplit
    base = str((upstream or {}).get('base_url') or '').strip()
    host = ''
    try:
        host = urlsplit(base).hostname or ''
    except ValueError:
        host = ''
    if host and config._is_internal_host(host):       # noqa: SLF001 —— 同一份内网判断
        return 'internal'
    mode = configured_traffic_mode('inference')
    if mode == 'direct':
        return DIRECT_LABEL
    if config.global_http_proxy():
        return GLOBAL_LABEL
    if mode == 'proxy' and config.proxy_pool_config().get('enabled'):
        return 'pool'
    return DIRECT_LABEL


class BoundClient:
    """按流量类别绑定出口的客户端包装。

    · 每类流量（inference/account）的出口由 `select_route` 决定后绑定到这里；
    · 并发/速率限制在真正发请求前排队；
    · 传输异常交给 `handle_transport_failure`：按 failover 策略返回替换客户端
      （pool=池内换线 / direct=显式允许直连 / fail_closed=抛出明确错误）；
    · 收到任何 HTTP 响应（含 4xx/5xx）视为线路可达，记录延迟样本；
    · 其余属性透传给底层 httpx 客户端。
    """

    def __init__(self, client, decision: RouteDecision, *, auth: dict | None = None,
                 uid: str = '', klass: str = 'account', factory=None,
                 timeout=None, connect=None, lane: str = '') -> None:
        self._client = client
        self.decision = decision
        self.egress_route = decision.route
        self.egress_uid = str(uid or '')
        # 流量类别以调用方显式 klass 为准；未传入时回退 decision.klass，避免
        # hop 客户端默认成 account 导致 failover 策略/限流按另一类别执行。
        self.egress_kind = klass if klass else (decision.klass or 'account')
        self.egress_failover = decision.failover
        self._auth = dict(auth or {})
        self._factory = factory
        self._timeout = timeout
        self._connect = connect
        self._lane = lane
        self._release_cb = None
        self._held_cm = None
        self._ctx_owner = None
        self._entered_client = None
        self._failover_client = None

    def __getattr__(self, name: str):
        target = getattr(self, '_entered_client', None) or self._client
        return getattr(target, name)

    async def __aenter__(self):
        # 兼容 `async with bound as client: await client.post(...)`：进入上下
        # 文时获取并发/速率名额并保持到退出；attempt_request 识别已持有名额，
        # 不再重复获取（否则 account_concurrency=1 会自锁）。
        self._held_cm = await limiter.acquire(
            route=self.decision.route, account_id=self.egress_uid, klass=self.egress_kind)
        ctx = self._client
        enter = getattr(ctx, '__aenter__', None)
        if callable(enter):
            try:
                entered = await enter()
            except BaseException:
                self._release_held()
                raise
            # 借用包装/测试替身的 __aenter__ 可能返回另一个真正的 client 对象。
            # 不能把 self._client 直接换成它：对 _BorrowedClient 来说，退出时必须
            # 走外层上下文的 __aexit__（aclose 语义是归还而非真关），而请求方法
            # 可以绑定到进入后的对象。两者分开记录。
            self._ctx_owner = ctx
            if entered is not None and entered is not ctx:
                self._entered_client = entered
        return self

    @property
    def _request_client(self):
        return getattr(self, '_entered_client', None) or self._client

    def _release_held(self) -> None:
        held = getattr(self, '_held_cm', None)
        if held is not None:
            self._held_cm = None
            limiter.release(held)

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        try:
            owner = getattr(self, '_ctx_owner', None) or self._client
            exit_ = getattr(owner, '__aexit__', None)
            if callable(exit_):
                try:
                    return bool(await exit_(exc_type, exc, tb))
                except Exception:  # noqa: BLE001
                    return False
            return False
        finally:
            self._release_held()
            if getattr(self, '_failover_client', None) is not None:
                try:
                    close = getattr(self._failover_client, 'aclose', None)
                    if callable(close):
                        await close()
                except Exception:  # noqa: BLE001
                    pass
                self._failover_client = None
            self._entered_client = None

    async def aclose(self) -> None:
        try:
            close = getattr(self._client, 'aclose', None)
            if callable(close):
                await close()
        finally:
            self._release_held()
            cb = self._release_cb
            self._release_cb = None
            if cb is not None:
                try:
                    result = cb()
                    if asyncio.iscoroutine(result):
                        await result
                except Exception:  # noqa: BLE001
                    pass

    async def _release_cm(self) -> None:
        cb = self._release_cb
        self._release_cb = None
        if cb is not None:
            result = cb()
            if asyncio.iscoroutine(result):
                await result

    async def _send(self, method: str, *args, stream: bool = False, **kwargs):
        return await attempt_request(self, method, *args, stream=stream, **kwargs)

    async def post(self, *args, **kwargs):
        return await self._send('post', *args, **kwargs)

    async def get(self, *args, **kwargs):
        return await self._send('get', *args, **kwargs)

    async def put(self, *args, **kwargs):
        return await self._send('put', *args, **kwargs)

    async def delete(self, *args, **kwargs):
        return await self._send('delete', *args, **kwargs)

    async def request(self, method: str, *args, **kwargs):
        return await self._send('request', method, *args, **kwargs)

    async def send(self, req, *, stream: bool = False, **kwargs):
        return await self._send('send', req, stream=stream, **kwargs)

    def stream(self, method: str, url: str, **kwargs):
        """`async with client.stream(method, url, ...) as resp:` 兼容封装。

        httpx 的 `stream()` 是上下文管理器；这里转成基于 attempt_request 的
        异步上下文，使媒体/测活等调用同样享受健康记录、限流与 failover，
        避免 `__getattr__` 直接透传底层 httpx 而绕过这些逻辑。
        """
        bound = self

        class _StreamCtx:
            def __init__(self):
                self._resp = None

            async def __aenter__(self):
                self._resp = await attempt_request(bound, 'stream', method, url,
                                                   stream=True, **kwargs)
                return self._resp

            async def __aexit__(self, exc_type, exc, tb):
                if self._resp is not None:
                    try:
                        await self._resp.aclose()
                    finally:
                        self._resp = None
                return False

        return _StreamCtx()



def wrap_client(client, decision: RouteDecision, *, auth: dict | None = None,
                uid: str = '', klass: str = 'account',
                timeout=None, connect=None, lane: str = '') -> BoundClient:
    if isinstance(client, BoundClient):
        return client
    return BoundClient(client, decision, auth=auth, uid=uid, klass=klass,
                       timeout=timeout, connect=connect, lane=lane)


def _base_http_client(decision: RouteDecision, *, timeout, connect, lane: str = ''):
    """按历史调用形状创建底层 httpx 客户端（不增加多余关键字）。

    · 决策为「沿用默认」（proxy=None 且 source=direct/inherit 未显式绑定时）只传
      ``(timeout, connect, lane?)``，与历史调用一字不差；
    · 决策为显式直连（proxy=''）时传 ``proxy=''``，强制绕过全局代理；
    · 决策为某条代理时传 ``proxy=<地址>``。
    """
    kwargs: dict = {'connect': connect}
    if lane:
        kwargs['lane'] = lane
    if decision.proxy is None and not decision.explicit:
        return config.http_client(timeout, **kwargs)
    return config.http_client(timeout, proxy=decision.proxy or '', **kwargs)


def open_client(auth: dict, klass: str, *, timeout, connect, lane: str = '') -> 'BoundClient':
    """解析路线并返回绑定该路线的客户端（同步：与 config.http_client 一致）。"""
    kind = 'inference' if klass == 'inference' else 'account'
    decision = select_route(auth, kind)
    client = _base_http_client(decision, timeout=timeout, connect=connect, lane=lane)
    uid = str(auth.get('uid') or '') if isinstance(auth, dict) else ''
    return BoundClient(client, decision, auth=auth if isinstance(auth, dict) else {},
                       uid=uid, klass=kind, timeout=timeout, connect=connect, lane=lane)


class ProxiedResponse:
    """包装流式响应：关闭/读完后归还其绑定的（可能已故障切换的）客户端。"""

    def __init__(self, resp, bound: 'BoundClient', release=None) -> None:
        self._resp = resp
        self._bound = bound
        self._release = release
        self._closed = False
        self._failed = False

    def __getattr__(self, name: str):
        return getattr(self._resp, name)

    def _mark_failure(self, exc: BaseException) -> None:
        self._failed = True
        if _is_transport_error(exc):
            note_failure(self._bound.egress_route, type(exc).__name__)

    async def _finish(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            ctx = getattr(self._resp, '_wb_stream_ctx', None)
            if ctx is not None:
                await ctx.__aexit__(None, None, None)
            else:
                await self._resp.aclose()
        finally:
            if not self._failed:
                info = getattr(self._bound, '_stream_success', None)
                if info is not None:
                    note_success(info[0], info[1])
            self._bound._stream_success = None
            try:
                if self._release is not None:
                    result = self._release()
                    if asyncio.iscoroutine(result):
                        await result
                else:
                    await self._bound._release_cm()  # noqa: SLF001 —— 同模块内部
            except Exception:  # noqa: BLE001
                pass

    async def aiter_bytes(self):
        try:
            async for chunk in self._resp.aiter_bytes():
                yield chunk
        except BaseException as exc:  # noqa: BLE001
            self._mark_failure(exc)
            raise
        finally:
            await self._finish()

    async def aread(self) -> bytes:
        try:
            return await self._resp.aread()
        except BaseException as exc:  # noqa: BLE001
            self._mark_failure(exc)
            raise
        finally:
            await self._finish()

    async def aclose(self) -> None:
        await self._finish()


async def attempt_request(bound: 'BoundClient', method: str, *args,
                          stream: bool = False, **kwargs):
    """发一次请求；传输失败时按 failover 策略切换出口重试一次。

    资源语义：
      · 在 `async with bound` 内调用时，名额由上下文统一持有/释放（此处不重复获取）；
      · 脱离上下文直接调用（`client = await _open_account_client(...); client.post(...)`）
        时，本函数自行获取名额：非流式在响应返回后释放；流式在响应读完/关闭时释放；
      · 任务被取消（CancelledError 等 BaseException）也先释放再抛出，避免名额泄漏；
      · 故障切换前先释放旧出口名额，获得替代出口后重新获取替代出口名额。
    """
    route = bound.decision.route
    started = time.monotonic()
    ctx_held = getattr(bound, '_held_cm', None)
    owns_cm = ctx_held is None
    held_cm = ctx_held

    async def _acquire(for_route: str) -> dict:
        return await limiter.acquire(
            route=for_route, account_id=bound.egress_uid, klass=bound.egress_kind)

    if owns_cm:
        held_cm = await _acquire(route)
    released = {'done': False}

    def _release() -> None:
        if not released['done']:
            released['done'] = True
            if held_cm is not None:
                limiter.release(held_cm)

    async def _invoke(client):
        kw = dict(kwargs)
        if method == 'send':
            kw['stream'] = stream
        if method == 'stream':
            # `stream()` 在 httpx 是同步返回的异步上下文管理器；测试替身有时
            # 写成 async def（返回协程），两种都要兼容。
            ctx = client.stream(*args, **kw)
            if hasattr(ctx, '__await__'):
                ctx = await ctx
            resp = await ctx.__aenter__()
            try:
                resp._wb_stream_ctx = ctx  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                pass
            return resp
        return await getattr(client, method)(*args, **kw)

    def _prepare(_resp):
        if stream:
            if owns_cm:
                bound._release_cb = _release
            return ProxiedResponse(_resp, bound, release=_release if owns_cm else None)
        if owns_cm:
            _release()
        return _resp

    try:
        resp = await _invoke(bound._request_client)
    except BaseException as exc:  # noqa: BLE001
        # 上下文（async with bound）持有的名额由其 __aexit__ 统一释放；只有
        # 本函数自己获取的名额才在异常路径立刻归还，避免提前释放后上下文内
        # 仍有并发请求在跑。
        if owns_cm:
            _release()
        if isinstance(exc, asyncio.CancelledError):
            raise
        transport = _is_transport_error(exc)
        if transport:
            note_failure(route, type(exc).__name__)
        if transport and bound.egress_failover != 'fail_closed' and bound.decision.route:
            alt = alternate_route(bound._auth, bound.egress_kind, bound.decision.route)
            if alt is not None and alt.route != bound.decision.route:
                logger.warning('出口 %s 传输失败（%s），按 failover=%s 切换到 %s',
                               bound.decision.route, type(exc).__name__,
                               bound.egress_failover, alt.route)
                # 只关闭/归还本包装拥有的上下文对象；对 _BorrowedClient 来说
                # aclose 是「归还借用」，绝不能对 _entered_client 调 aclose，
                # 那是连接池共享的 httpx.AsyncClient，关掉会打断所有并发请求。
                # 若当前处于 async with bound（_ctx_owner 非空），旧 owner 的退出
                # 由 __aexit__ 统一负责；这里不能先 aclose 再让 __aexit__ 二次归还
                # （借用引用计数会被多减一次）。无上下文时才在此归还旧 owner。
                old_owner = bound._client
                new_client = _base_http_client(alt, timeout=bound._timeout,
                                                  connect=bound._connect,
                                                  lane=bound._lane)
                bound._client = new_client
                bound._entered_client = None
                bound._failover_client = new_client
                bound.decision = alt
                bound.egress_route = alt.route
                bound.egress_failover = alt.failover
                if getattr(bound, '_ctx_owner', None) is None:
                    try:
                        close = getattr(old_owner, 'aclose', None)
                        if callable(close):
                            await close()
                    except Exception:  # noqa: BLE001
                        pass
                if ctx_held is None:
                    held_cm = await _acquire(alt.route)
                    released['done'] = False
                else:
                    # 上下文持有的是原路由名额；切换路由后释放旧名额并按新路由获取。
                    # 先清空 bound._held_cm 再等待：等待若被取消，__aexit__ 不会重复释放。
                    limiter.release(held_cm)
                    bound._held_cm = None
                    held_cm = await _acquire(alt.route)
                    bound._held_cm = held_cm
                    released['done'] = True
                try:
                    resp = await _invoke(bound._request_client)
                except BaseException as exc2:  # noqa: BLE001
                    if owns_cm:
                        _release()
                    if isinstance(exc2, asyncio.CancelledError):
                        raise
                    if _is_transport_error(exc2):
                        note_failure(alt.route, type(exc2).__name__)
                    raise EgressError(
                        f'出口 {alt.route} 故障切换后仍失败（{type(exc2).__name__}），'
                        f'未回退直连；请检查代理或配置 failover') from exc2
                if stream:
                    bound._stream_success = (alt.route,
                                             int((time.monotonic() - started) * 1000))
                else:
                    note_success(alt.route, int((time.monotonic() - started) * 1000))
                return _prepare(resp)
        # 只有该线路确实因失败次数进入冷却时，fail_closed 才用明确错误拦截；
        # 单次瞬时抖动保留原始传输异常类型（gateway 的 account_expected、
        # 登录错误提示等都按 httpx 异常类型判定）。
        if transport and _is_health_tracked(route) \
                and bound.egress_failover == 'fail_closed' and is_cooling(route):
            raise EgressError(
                f'出口 {route} 连续失败已进入冷却（{type(exc).__name__}），账号类流量默认 '
                f'fail-closed，不静默直连泄漏出口；请检查代理或显式配置 failover=pool/direct') from exc
        raise
    if stream:
        # 流式请求：等响应真正读完/关闭后再记成功（中途中继断开由 ProxiedResponse
        # 记失败）；收到响应头仅说明线路可达。
        success_ms = int((time.monotonic() - started) * 1000)
        bound._stream_success = (route, success_ms)
    else:
        note_success(route, int((time.monotonic() - started) * 1000))
    return _prepare(resp)

def upstream_hop_client(upstream: dict | None, *, timeout, connect, klass: str = 'inference'):
    """管理端 → 上游转发用的客户端：按流量类别决定是否强制直连/走全局代理。

    ``None``（inherit）时不改变既有调用形状；返回值总是带 ``egress_route`` 标签的
    包装（仅用于日志，不改变底层池复用键）。
    """
    decision = hop_decision(klass, upstream=upstream)
    if decision is None:
        return config.http_client(timeout, connect=connect)
    client = config.http_client(timeout, connect=connect, proxy=decision.proxy or '')
    kind = 'inference' if klass == 'inference' else 'account'
    return wrap_client(client, decision, klass=kind, timeout=timeout, connect=connect)


def alternate_route(auth: dict, klass: str, failed_route: str) -> RouteDecision | None:
    """一次传输失败后可重试的候选路线（由 failover 策略显式决定）。"""
    if not failed_route or failed_route == DIRECT_LABEL:
        return None
    alt = _failover_decision(auth, 'inference' if klass == 'inference' else 'account',
                             failed_route)
    if alt is not None:
        return alt
    # 同一类别里其它池线路若不在冷却，也可能作为 pool 故障切换的候选。
    return None


def hop_decision(klass: str = 'inference', *, upstream: dict | None = None
                 ) -> RouteDecision | None:
    """管理端 → 上游这一跳的模式；``None`` 表示沿用既有默认（不改调用形状）。

    目标为内网/本机地址时，`_proxy_transport` 本来就强制直连（代理绕不回内网），
    这里直接返回显式直连，不因全局代理/代理池配置而报错；公网目标才按类别选
    全局代理或代理池线路，均无可用出口时明确报错（proxy 模式不静默直连）。
    """
    kind = 'inference' if klass == 'inference' else 'account'
    # 该跳只按显式分类配置走 direct/proxy；不跟随 upstream.inference_direct
    # （后者只影响上游向腾讯发起的生成请求，以及本地分组池推理）。
    mode = configured_traffic_mode(kind)
    base = str((upstream or {}).get('base_url') or '').strip()
    host = ''
    try:
        from urllib.parse import urlsplit
        host = urlsplit(base).hostname or ''
    except ValueError:
        host = ''
    internal = bool(host and config._is_internal_host(host))
    if mode == 'direct':
        return RouteDecision('', DIRECT_LABEL, 'class-direct', kind, failover_mode(kind),
                             explicit=True)
    if mode == 'proxy':
        if internal:
            return RouteDecision('', DIRECT_LABEL, 'internal-direct', kind,
                                 failover_mode(kind), explicit=True)
        global_proxy = config.global_http_proxy()
        if global_proxy:
            config._validate_route('全局上游代理', global_proxy)
            return RouteDecision(global_proxy, GLOBAL_LABEL, 'global', kind,
                                 failover_mode(kind), explicit=True)
        if config.proxy_pool_config().get('enabled'):
            try:
                proxy, route = _pool_pick({}, {_raw_route_name(x) for x in cooling_routes()})
            except Exception:  # noqa: BLE001
                proxy, route = None, ''
            if route:
                return RouteDecision(proxy, _route_label(route), 'pool', kind,
                                     failover_mode(kind), explicit=True)
        raise EgressError('当前流量类别要求走代理，但管理端到上游这一跳没有可用的出口代理'
                          '（全局出口代理为空，代理池关闭或无可用线路）；请配置全局出口代理/'
                          '代理池，或把该类别的模式改为 inherit/direct')
    return None


# ── 每账号 / 每出口并发与速率限制 ───────────────────────────────────────
class ExitLimiter:
    """进程内限流器：每账号并发、每出口并发与每出口每分钟速率。

    所有上限为 0 时快速放行（保持既有行为）。信号量按事件循环隔离，跨循环
    不会复用绑定旧循环的对象。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sems: dict[tuple[int, str, str], tuple[asyncio.Semaphore, int]] = {}
        self._times: dict[str, deque[float]] = {}

    def reset(self) -> None:
        with self._lock:
            self._sems.clear()
            self._times.clear()

    def _sem(self, kind: str, key: str, limit: int) -> asyncio.Semaphore:
        loop_id = id(asyncio.get_running_loop())
        cache_key = (loop_id, kind, key)
        with self._lock:
            entry = self._sems.get(cache_key)
            if entry is not None and entry[1] == limit:
                return entry[0]
            sem = asyncio.Semaphore(limit)
            self._sems[cache_key] = (sem, limit)
            return sem

    async def _rate_wait(self, route: str, rate: int) -> None:
        if rate <= 0 or not route:
            return
        while True:
            now = time.monotonic()
            with self._lock:
                dq = self._times.setdefault(route, deque())
                while dq and now - dq[0] >= 60.0:
                    dq.popleft()
                if len(dq) < rate:
                    dq.append(now)
                    return
                wait = max(0.01, 60.0 - (now - dq[0]))
            await asyncio.sleep(min(wait, 5.0))

    def release(self, state: dict) -> None:
        """释放 `acquire()` 占用的名额（幂等；可在同步代码里调用）。"""
        acquired = state.get('acquired') or []
        state['acquired'] = []
        for sem in reversed(acquired):
            sem.release()

    async def acquire(self, *, route: str = '', account_id: str = '', klass: str = '') -> dict:
        """获取并发/速率名额并返回释放标记（配合 `release` 使用）。

        不用 async contextmanager：流式响应需要在另一个任务/协程里释放，
        异步生成器的 `__aexit__` 不能在同步 `aclose()` 路径里安全驱动。
        """
        cfg = _routing_cfg()
        try:
            exit_limit = max(0, int(cfg.get('exit_concurrency') or 0))
            rate = max(0, int(cfg.get('exit_rate_per_min') or 0))
            account_limit = max(0, int(cfg.get('account_concurrency') or 0))
        except (TypeError, ValueError):
            exit_limit = rate = account_limit = 0
        state = {'acquired': []}
        if exit_limit <= 0 and rate <= 0 and (account_limit <= 0 or not account_id):
            return state
        try:
            if account_limit > 0 and account_id:
                sem = self._sem('account', account_id, account_limit)
                await sem.acquire()
                state['acquired'].append(sem)
            if exit_limit > 0 and route and not _is_direct_route(route):
                sem = self._sem('exit', route, exit_limit)
                await sem.acquire()
                state['acquired'].append(sem)
            await self._rate_wait(route, rate)
            return state
        except BaseException:
            self.release(state)
            raise

    @asynccontextmanager
    async def guard(self, *, route: str = '', account_id: str = '', klass: str = ''):
        state = await self.acquire(route=route, account_id=account_id, klass=klass)
        try:
            yield state
        finally:
            self.release(state)


limiter = ExitLimiter()


# ── 容量评估与警告 ─────────────────────────────────────────────────────
_LAST_WARN: str = ''
_WARN_LOCK = threading.Lock()


def capacity_report(account_count: int, enabled_routes: int,
                    bound_counts: dict[str, int] | None = None,
                    inference_mode: str | None = None,
                    account_mode: str | None = None) -> dict:
    """估算出口是否够用并给出可执行警告（不改变路由行为）。"""
    cfg = _routing_cfg()
    try:
        per_exit = max(1, int(cfg.get('max_accounts_per_exit') or 1))
    except (TypeError, ValueError):
        per_exit = 1
    count = max(0, int(account_count or 0))
    exits = max(0, int(enabled_routes or 0))
    recommended = (count + per_exit - 1) // per_exit if count else 0
    warnings: list[str] = []
    inf_mode = inference_mode or traffic_mode('inference')
    acc_mode = account_mode or traffic_mode('account')
    if count and inf_mode == 'direct' and count > per_exit:
        warnings.append(
            f'API 推理当前为 direct（直连）：{count} 个账号共用本机出口 IP，'
            f'软件无法凭空增加 IP；若担心上游按 IP 聚类，请为推理配置代理池'
            f'（至少 {recommended} 个出口，每出口建议 ≤{per_exit} 个账号）')
    if count and exits == 0 and (count > per_exit or inf_mode != 'direct' or acc_mode != 'direct'):
        warnings.append(
            f'当前没有已启用的代理出口，{count} 个账号将全部共用一个出口 IP（单 IP 风险）')
    elif count and exits and count > exits * per_exit:
        warnings.append(
            f'{count} 个账号只有 {exits} 个代理出口（每出口建议 ≤{per_exit} 个），'
            f'单出口多账号仍是单 IP 风险；建议至少扩容到 {recommended} 个出口')
    bound = bound_counts or {}
    for route, n in sorted(bound.items()):
        if n > per_exit:
            warnings.append(
                f'线路 {route} 绑定了 {n} 个账号（阈值 {per_exit}）：同一出口 IP 上的'
                f'账号会被上游按 IP 聚类，建议拆分到更多出口')
    return {
        'accounts': count,
        'enabled_routes': exits,
        'max_accounts_per_exit': per_exit,
        'recommended_exits': recommended,
        'inference_mode': inf_mode,
        'account_mode': acc_mode,
        'warnings': warnings,
        'ok': not warnings,
    }


def warn_capacity(report: dict) -> bool:
    """把容量警告写进日志（同一组内容只打一次，避免读接口刷屏）。"""
    global _LAST_WARN
    warnings = list(report.get('warnings') or [])
    if not warnings:
        return False
    signature = '|'.join(sorted(warnings))
    with _WARN_LOCK:
        if signature == _LAST_WARN:
            return False
        _LAST_WARN = signature
    for line in warnings:
        logger.warning('出口容量警告：%s', line)
    return True


def is_egress_error(exc: BaseException | None) -> bool:
    """异常链里是否包含出口策略错误（登录/网关判定本地拒绝、未到上游用）。"""
    cause = exc
    seen = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, EgressError):
            return True
        cause = cause.__cause__
    return False


def reset_runtime_state() -> None:
    """测试隔离：清空健康表、限流器与警告去重状态。"""
    global _LAST_WARN
    reset_health()
    limiter.reset()
    with _WARN_LOCK:
        _LAST_WARN = ''
    setter = getattr(config, 'set_runtime_inference_direct', None)
    if callable(setter):
        setter(None)


def weighted_hash_pick(uid: str, names: list[str], weights: dict[str, int]) -> str:
    """按 uid 稳定映射到某条线路（加权 rendezvous 哈希）。

    每个账号对每条线路独立算一个伪随机分数，取分数最高者；同一 uid + 同一
    线路集合结果稳定。增删一条线路时，只有原本归到该线路（或新线路抢到）的
    账号会移动，其余账号保持原出口，避免「加一条线就整池换 IP」。
    """
    if not names:
        return ''
    best_name = ''
    best_score = -1
    for name in sorted(names):
        weight = max(1, int(weights.get(name, 100)))
        digest = hashlib.sha256(f'{uid}\x00{name}'.encode('utf-8')).digest()
        # 权重越大分数区间越大：把 64bit 随机值缩放后再按权重取对数加权。
        unit = max(1e-12, (int.from_bytes(digest[:8], 'big') + 1) / float(1 << 64))
        score = weight / -math.log(unit)
        if score > best_score:
            best_score = score
            best_name = name
    return best_name
