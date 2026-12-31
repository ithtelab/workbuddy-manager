"""腾讯 CodeBuddy 登录 / 签到协议客户端（对齐 workbuddy2api cmd/login）。

国内版与国际版共用**同一套路径**，只是 base 与 Origin/Referer/UA 随版本变；
少数接口的候选路径顺序两边相反（见 realm.billing_paths 的注释）。
本模块内所有请求都经 realm 层取端点，不再直接引用写死的域名。
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
import errno
import json
import math
import os
import re
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

from .. import config
from ..logsafe import redact_log_text
from . import checkinstatus, resourcesummary, spendbalance, spendguard, streamdecode, upstreamerrors
from .realm import (
    CN,
    GLOBAL,
    Realm,
    attribution_headers,
    billing_base,
    billing_headers,
    billing_paths,
    chat_base,
    chat_paths,
    checkin_headers,
    cli_ua,
    device_token_for,
    headers as realm_headers,
    resolve_realm,
    routable_realm,
    stored_realm,
    supports_compensation,
    supports_checkin,
)

from .creditreserve import load_account_json, sync_credential_aliases, validate_credit_reserve
from .errtext import err_text
from .filelock import account_mutation_lock, file_lock

# 出口路由（流量分类）：True = 所有账号类流量经 services.egress 选路。保留开关图便于
# 紧急回退或只测旧调用形状（见 _account_http_client）。
_EGRESS_ACCOUNT_CLIENT = True


class AccountExistsError(ValueError):
    """Raised when an import attempts to replace an existing account without consent."""

    def __init__(self, uid: str) -> None:
        self.uid = uid
        super().__init__('账号已存在')

# 扫码 state 缓存：state -> (登记时间, 发起时的版本)。
# 记 realm 是为了在回调时校验一致——若用户先开国内版的码、又切到国际版再轮询，
# 不校验就会把国际版的 token 写进国内版的会话流程（上游 validateRealmMatch 同此意图）。
_state_cache: dict[str, tuple[float, Realm] | tuple[float, Realm, str] | tuple[float, Realm, str, str]
                   | tuple[float, Realm, str, str, dict]] = {}

# state 的有效期（秒）。
#
# **给得宽松是刻意的**（社区反馈：手机号登录时「返回登录」出问题）：
# 腾讯那个授权页除了扫码，还支持**手机号 + 短信验证码**登录，而短信有运营商延迟、
# 用户也可能中途去翻手机 —— 全程超过 5 分钟很常见。此前这里写 300 秒，超时后前端
# 报「二维码已失效」，而用户觉得自己刚授权成功，完全对不上。
#
# 上游 workbuddy2api 对此**没有任何超时**（它的 login.sh 是手动按 y 才 poll）。
# 我们保留 TTL 只是为了不给内存留垃圾——每个条目只有几十字节，且是**人工**低频操作，
# 放宽到 15 分钟的开销可以忽略，换来的是不必让用户赶时间。
STATE_TTL = 900

# 模型目录的 v3 端点（国内版与国际版同路径，按账号切 base）。
# 它是官方客户端模型目录的第二级取数：企业端点拿不到的那几个模型只在
# /v3/config 下发——实测国际版独有的 deepseek-v4.1-flash / gpt-6-astra /
# hy4-preview-f / kimi-k2.8-preview 都从这里来（见 fetch_models 的说明）。
# 该端点有 UA 门禁：只有三段式 CLI UA（我们 _ua 的形态）能过，web UA 被 400 拒。
V3_CONFIG_PATH = '/v3/config'

# 「活动补偿」两个端点（2026-10-16 的 DeepSeek 故障补偿公告，网页入口
# https://www.workbuddy.cn/profile/plans-usage 的「领取」按钮）。
#
# 补偿路径不带 /v2。2026-10-16 实测
#
#     POST https://www.codebuddy.cn/billing/meter/compensation-status      → 401（存在，待鉴权）
#     POST https://www.codebuddy.cn/v2/billing/meter/compensation-status   → 404
#     POST https://www.codebuddy.cn/billing/meter/claim-compensation       → 401
#     POST https://www.codebuddy.cn/v2/billing/meter/claim-compensation    → 404
#
# 补偿端点单独声明，避免套用签到路径前缀导致 404，
# 而 404 的表现是「无可领补偿」，看起来跟「今天没得领」一模一样 —— 静默失效。
# 端点名与网页 bundle（assets.workbuddy.cn/web/usercenter）里的调用逐字一致。
#
# **基址用 codebuddy.cn（= desktop 客户端的 billing 基址），不是公告链接里的
# workbuddy.cn**：两条都实测存在（都是 401），但我们的账号是客户端账号，出生入死的
# 是客户端那套 Origin/UA/身份头；而该域上的领取历史有效（升级日志里出现过
# 「compensation ok (+100 credit)」）。公告页与客户端应是同一后端的不同品牌前端。
# 将来若要改基址，先确认身份头（Origin/Referer）一起改 —— 不匹配的 Origin 正是
# 风控最容易挑出来的形态。
COMPENSATION_STATUS_PATH = '/billing/meter/compensation-status'
COMPENSATION_CLAIM_PATH = '/billing/meter/claim-compensation'


def _envelope(resp: httpx.Response) -> tuple[int, Any]:
    """腾讯接口统一信封 {code, msg, data}；HTTP 4xx 也可能是业务信封。"""
    try:
        env = resp.json()
    except Exception:
        return resp.status_code, None
    if isinstance(env, dict) and 'code' in env:
        # 只接收完整数字，避免 int(False) 或 int(0.5) 把无效回执当成功。
        # 非数字业务码可能包含内部信息，也不能借转换异常回显给界面。
        raw = str(env['code']).strip()
        if not re.fullmatch(r'-?[0-9]{1,10}', raw):
            return (resp.status_code if resp.status_code >= 400 else -1), None
        code = int(raw)
        if code == 0 and not 200 <= resp.status_code < 300:
            return resp.status_code, None
        return code, env.get('data')
    return resp.status_code, env


def _response_auth_signal(resp: httpx.Response) -> str:
    """认证错误只保留确定的类型，原始认证头和响应正文不进入用户消息。"""
    if resp.status_code not in (200, 400, 401, 403):
        return ''
    text = getattr(resp, 'text', None)
    if not isinstance(text, str):
        try:
            text = json.dumps(resp.json(), ensure_ascii=False)
        except (ValueError, TypeError, RecursionError):
            text = ''
    headers = getattr(resp, 'headers', None)
    return upstreamerrors.auth_signal(resp.status_code, text, headers if isinstance(headers, Mapping) else None)


def _hdr(realm: Realm, token: str | None = None,
         uid: str | None = None) -> dict:
    """该版本的通用请求头（Origin/Referer/UA 随版本变）。

    uid 非空时附账号级设备指纹头（X-Machine-ID / X-Session-ID）。
    能拿到账号 uid 的调用点都应传——那是官方客户端「每账号一台固定虚拟设备」
    的形态，缺失会被按设备指纹异常关联风控。
    """
    return realm_headers(realm, token, uid)


def _billing_hdr(realm: Realm, auth: dict | str | None = None) -> dict:
    """billing 域请求头（带身份头，对齐上游 BillingHeaders）。

    billing 域（签到 / 积分 / trial / 注册）在上游一直携带 X-User-Id 等身份头，
    我们此前只发通用头——Go 侧测试明确断言 trial 必须带 X-User-Id，签到与查
    积分同理。这里统一走 realm.billing_headers。

    auth 允许传 token 字符串（兼容既有调用），此时只有 Authorization 与
    通用头，**身份头与设备指纹头都缺失**——新调用点应尽量传完整 dict。
    """
    if isinstance(auth, str):
        return realm_headers(realm, auth)
    return billing_headers(realm, auth)


def _refresh_retry_after(resp: httpx.Response) -> int:
    headers = getattr(resp, 'headers', None)
    text = getattr(resp, 'text', '')
    wait = upstreamerrors.retry_seconds(headers, text if isinstance(text, str) and len(text) <= 1 << 20 else '')
    if not wait and isinstance(headers, Mapping):
        raw = headers.get('retry-after', '')
        if isinstance(raw, str) and raw.isascii() and raw.isdecimal():
            wait = min(int(raw[:10]), 21600)
    return max(300, wait or 0)


def _refresh_source_problem(auth: dict) -> str:
    if '_refresh_file' not in auth:
        return ''
    from . import wb2api
    try:
        current = wb2api.read_account_file(*auth['_refresh_file'])
    except (ValueError, OSError):
        return '无法确认当前账号凭证'
    return '' if same_refresh_snapshot(current, auth) else '账号凭证已变更'


async def _refresh_throttled(auth: dict, resp: httpx.Response) -> tuple[bool, str, dict]:
    wait = _refresh_retry_after(resp)
    fields = {'refresh_throttled': True, 'retry_after': wait}
    # 外部客户端也可能在请求期间换发凭证。等待仍归原会话，不能给新登录追加整号暂停。
    if problem := _refresh_source_problem(auth):
        return False, f'{problem}，原凭证的限流未计入当前账号', fields
    paused = False
    if '_risk_auth_dir' in auth:
        from . import accountrisk
        try:
            paused = await accountrisk.pause_refresh(
                str(auth.get('uid') or ''), auth['_risk_auth_dir'], retry_after=wait,
                detail=f'token refresh throttled (http {resp.status_code}, retry_after={wait}s)',
            )
        except Exception:
            # 预警写入失败也必须把等待传回调用方。
            paused = False
    return False, (f'令牌刷新接口限流（HTTP {resp.status_code}），'
                   + ('已保护性暂停该账号，请查看账号预警' if paused else '请稍后再试')), fields


@asynccontextmanager
async def _risk_checked_client(client, auth: dict):
    from . import accountrisk
    uid = str(auth.get('uid') or '')
    directory = auth['_risk_auth_dir']
    # 分组账号池的账号不在上游实例里，查 /status 会把默认池数据带进来；
    # 这类调用方标记 _risk_cached，只读本端风险表。
    try:
        paused = (accountrisk.paused_cached(uid, directory)
                  if auth.get('_risk_cached') else await accountrisk.paused(uid, directory))
    except BaseException:
        close = getattr(client, 'aclose', None)
        if callable(close):
            await close()
        raise
    if paused:
        # 尚未进入 `async with client`：主动关闭已借用的客户端，归还连接池
        # 活跃计数与限流名额（长期暂停号反复探测不应让客户端池永远无法淘汰）。
        close = getattr(client, 'aclose', None)
        if callable(close):
            await close()
        raise RuntimeError('账号已保护性暂停，未向腾讯发送请求；请先检查账号预警')
    if routable_realm(auth) is None:
        close = getattr(client, 'aclose', None)
        if callable(close):
            await close()
        raise RuntimeError(upstreamerrors.AUTH_MESSAGES['auth_realm_unavailable'])
    async with client as active:
        yield active


def _account_http_client(auth: dict, *, lane: str = ''):
    """账号出站客户端（登录 / 刷新令牌 / 签到 / 积分 / 任务等账号类流量）。

    `lane` 透传给 `config.http_client`，把客户端**按用途分池**（issue #161）：
    批量任务（刷积分/签到/刷新令牌）与交互操作（单号测活）各有各的连接预算，
    否则批量把池占满时，用户手点的那次测活会一直排队到 PoolTimeout。

    账号类流量的出口由 `services.egress` 决定：默认（inherit）与历史完全一致
    （绑定线路→代理池→全局→直连）；`WB_ROUTING_ACCOUNT_MODE=direct` 可让账号
    流量独立直连，`=proxy` 则强制走代理。代理失败时默认 fail-closed，不静默
    直连泄漏真实出口；显式配置 `account_failover=pool|direct` 才自动切换。
    """
    if routable_realm(auth) is None:
        raise RuntimeError(upstreamerrors.AUTH_MESSAGES['auth_realm_unavailable'])
    from . import egress
    # 兼容既有测试：直接用 `account_proxy` 的桩（部分测试只 patch 这一个函数）。
    use_egress = _EGRESS_ACCOUNT_CLIENT is True
    if not use_egress:
        proxy = config.account_proxy(auth)
        extra = {'lane': lane} if lane else {}
        if proxy is None:
            client = config.http_client(config.TENCENT_TIMEOUT, connect=5, **extra)
        else:
            client = config.http_client(config.TENCENT_TIMEOUT, connect=5, proxy=proxy, **extra)
    else:
        client = egress.open_client(
            auth if isinstance(auth, dict) else {}, 'account',
            timeout=config.TENCENT_TIMEOUT, connect=5, lane=lane)
    return _risk_checked_client(client, auth) if '_risk_auth_dir' in auth else client


def _login_net_hint(proxy_name: str, exc: Exception) -> str:
    """把「扫码登录」出站的网络错误翻成可执行的中文提示（issue #194）。

    为什么这条要专门翻译：登录是唯一「用户正站在弹窗前、失败就卡死」的出站调用。
    此前 httpx 的异常直接抛到路由层，没被 `except RuntimeError` 接住 → FastAPI 兜成
    500 + 英文 `Internal Server Error`，界面上就是一句看不懂的英文，用户既不知道是
    线路问题也不知道该改哪里。报告人正是这么被卡住的：换了一条解析不了 .cn 的国家
    线路，二维码一直出不来，关掉代理才好 —— 修复前他从错误里看不出这层关系。
    """
    # HTTP 客户端的原始异常可能包含 Bearer 头或带 state 的 URL。
    detail = type(exc).__name__
    if proxy_name:
        return (
            f'线路「{proxy_name}」连不上腾讯登录接口：{detail}。'
            '常见原因：这条线路访问不了国内域名、需要额外认证、或已经失效 —— '
            '换一条线路，或先在弹窗里关掉它再试'
        )
    return f'连不上腾讯登录接口：{detail}。请检查这台机器的网络出口（DNS 与外网连通性）'


class _LoginReplyError(RuntimeError):
    """登录回执异常。只用固定说明，避免把凭证或响应原文转发给管理端。"""


class LoginRejected(_LoginReplyError):
    """授权已被明确拒绝，不能把同一二维码当作仍在等待。"""


class LoginWait(_LoginReplyError):
    message = '扫码请求受限，请等待指定时间后重试'

    def __init__(self, seconds: int):
        self.seconds = seconds
        super().__init__(self.message)


def _check_login_refusal(resp: httpx.Response) -> None:
    # 不将错误正文或未经验证的 HTTP 头传给面板。代理网关出错仍按临时错误处理。
    rejection = _dispatch_rejection(resp)
    if not rejection:
        return
    status, business, signal, wait = rejection
    if status == 429:
        raise LoginWait(wait or 60)
    if signal and signal != 'auth_gateway_unavailable':
        raise LoginRejected(upstreamerrors.AUTH_MESSAGES[signal])
    if (business in upstreamerrors.REQUEST_MESSAGES or (status in (401, 402, 403) and not signal)
            or _retry_disabled(resp.text)):
        raise LoginRejected('服务端拒绝本次扫码授权，请检查账号状态')
    if wait:
        raise LoginWait(wait)
    if signal:
        raise _LoginReplyError(upstreamerrors.AUTH_MESSAGES[signal])


def _login_object(pairs: list[tuple[str, Any]]) -> dict:
    # 登录时不能允许后一个 code、uid 等字段覆盖前一个，大小写别名也算重复。
    out = {key.lower(): value for key, value in pairs}
    if len(out) != len(pairs):
        raise ValueError
    return out


def _login_data(resp: httpx.Response, *, state: str = '', polling: bool = False) -> dict:
    ok = 200 <= resp.status_code < 300
    code = None
    body = {}
    if len(resp.content) > 1 << 20 or resp.headers.get('Age') not in (None, '0'):
        if resp.status_code == 429:
            raise LoginWait(upstreamerrors.retry_seconds(resp.headers) or 60)
        raise _LoginReplyError('登录回执过大或已被缓存，未保存凭证')
    _check_login_refusal(resp)
    if ok:
        try:
            body = resp.json(object_pairs_hook=_login_object)
            raw = str(body.get('code')).strip() if isinstance(body, dict) else ''
            if not re.fullmatch(r'-?[0-9]{1,10}', raw):
                raise ValueError
            code = int(raw)
        except (ValueError, TypeError, RecursionError):
            raise _LoginReplyError('登录回执格式异常，未保存凭证') from None
    if code != 0:
        if polling and ok:
            # 扫码尚未完成时，取 token 接口用非零业务码表示等待。
            return {}
        raise _LoginReplyError(f'登录接口未确认授权（HTTP {resp.status_code}），未保存凭证')
    data = body.get('data')
    if not isinstance(data, dict) or str(data.get('code', 0)) != '0':
        raise _LoginReplyError('登录回执格式异常，未保存凭证')
    for node in (body, data):
        error = node.get('error')
        if ((error is not None and error is not False and error != '')
                or node.get('success', True) is not True):
            raise _LoginReplyError('登录回执包含错误，未保存凭证')
    if state and data.get('state') not in (None, state):
        raise _LoginReplyError('登录回执与本次授权不匹配，未保存凭证')
    if polling and 'accesstoken' not in data and 'access_token' not in data:
        # code=0 但还没签发令牌时，等待指示也适用。成功签发则保留凭证。
        if _retry_disabled(resp.text):
            raise LoginRejected('服务端已停止本次扫码授权，请检查账号状态')
        if wait := upstreamerrors.retry_seconds(resp.headers, resp.text):
            raise LoginWait(wait)
    return data


def _login_text(data: dict, key: str, alias: str = '') -> str:
    canonical = key.lower()
    if alias and alias in data and canonical in data and data[alias] != data[canonical]:
        raise _LoginReplyError('登录回执字段不一致，未保存凭证')
    value = data.get(canonical, data.get(alias) if alias else None)
    if value is None:
        return ''
    # 昵称允许中文、表情和空格。凭证与身份头只允许可见 ASCII，拒绝换行、字典等。
    invalid = (r'[\x00-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069\ud800-\udfff]'
               if key == 'nickname' else r'[^!-~]')
    if not isinstance(value, str) or re.search(invalid, value):
        raise _LoginReplyError('登录回执包含无效字段，未保存凭证')
    return value


def _trusted_login_url(url: str, base: str, state: str) -> bool:
    """授权链接会直接显示为二维码和可点击链接，只允许可信的 HTTPS 站点。"""
    try:
        parsed, configured = urlsplit(url), urlsplit(base)
        host = parsed.hostname or ''
        if (parsed.scheme != 'https' or not host or parsed.username is not None
                or '\\' in url or parsed.netloc.endswith(':') or parsed.port == 0):
            return False
        query = parse_qs(parsed.query, keep_blank_values=True, errors='strict')
        if ('state' in query and query['state'] != [state]) or re.search(r'%(?![0-9a-fA-F]{2})', url):
            return False
        # 自定义服务仅信任本次发码所用的确切主机与端口，不扩大到同域其他服务。
        if (configured.scheme == 'https' and configured.hostname == host
                and (configured.port or 443) == (parsed.port or 443)):
            return True
        if parsed.port not in (None, 443) or len(host) > 253:
            return False
        if any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
               for label in host.split('.')):
            return False
        return host == 'copilot.tencent.com' or any(
            host == domain or host.endswith('.' + domain)
            for domain in ('workbuddy.cn', 'workbuddy.ai', 'codebuddy.cn', 'codebuddy.ai'))
    except ValueError:
        return False


async def start_login(realm: Realm = CN, proxy_name: str = '', *, route: dict | None = None) -> dict:
    """发起扫码登录。realm 决定用哪套端点与 Origin（默认国内版）。

    网络层失败统一转成 `RuntimeError`（带可执行的中文原因，见 `_login_net_hint`）：
    路由层把它转 502，界面就能显示「哪条线路连不上、该怎么办」，而不是英文 500。
    """
    if routable_realm({'realm': realm}) != realm:
        raise RuntimeError(upstreamerrors.AUTH_MESSAGES['auth_realm_unavailable'])
    base = chat_base(realm)
    # 重登只沿用原账号已有的线路参数，不能把其他账号或凭证带进发码状态。
    route = {k: str((route or {}).get(k) or '') for k in ('uid', 'nickname', 'proxy_session') if (route or {}).get(k)}
    route['proxy'] = proxy_name
    try:
        async with _account_http_client(route) as client:
            resp = await client.post(
                f'{base}/v2/plugin/auth/state',
                params={'platform': 'CLI'},
                json={},
                headers={**_hdr(realm), 'Cache-Control': 'no-store, no-cache'},
                follow_redirects=False,
            )
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(_login_net_hint(proxy_name, exc)) from None
    data = _login_data(resp)
    state = _login_text(data, 'state')
    url = _login_text(data, 'authUrl', 'auth_url')
    if not state or not _trusted_login_url(url, base, state):
        raise _LoginReplyError('登录接口未返回可信的授权链接，请重新获取')
    if state in _state_cache:
        raise _LoginReplyError('授权码重复，请重新获取')
    _state_cache[state] = (time.time(), realm, proxy_name, base, route)
    return {'state': state, 'authUrl': url, 'realm': realm, 'proxy': proxy_name}


def is_pending(state: str) -> bool:
    return state in _state_cache


def state_realm(state: str) -> Realm | None:
    """该 state 登记时用的版本；未知返回 None。"""
    entry = _state_cache.get(state)
    return entry[1] if entry else None


def drop_state(state: str) -> None:
    _state_cache.pop(state, None)


async def poll_login(state: str, realm: Realm | None = None) -> dict:
    """轮询扫码结果。waiting / expired / ready(含 token 与账号信息)。

    realm 用于校验一致性：轮询方声明的版本必须与发起时一致，
    否则返回 realm_mismatch 而不是把另一个版本的凭证混进来。
    不传 realm 时沿用登记时的版本（兼容既有调用）。
    """
    entry = _state_cache.get(state)
    if entry is None:
        return {'status': 'invalid'}
    created, reg_realm = entry[:2]
    proxy_name = entry[2] if len(entry) > 2 else ''

    def invalidated() -> dict | None:
        # 网络请求在途时 state 可能已过期，或已被取消并重新签发。
        if _state_cache.get(state) is not entry or routable_realm({'realm': reg_realm}) != reg_realm:
            return {'status': 'invalid'}
        if time.time() - created >= STATE_TTL:
            drop_state(state)
            return {'status': 'expired'}
        return None

    if stopped := invalidated():
        return stopped
    if realm is not None and realm != reg_realm:
        # 不 drop：用户可能切错了版本，切回去还能继续用这张码
        return {'status': 'realm_mismatch', 'expected': reg_realm, 'got': realm}
    realm = reg_realm
    # 两次查询必须与发码使用同一服务，配置热更新不能把令牌送到另一个端点。
    base = entry[3] if len(entry) > 3 else chat_base(realm)
    route = entry[4] if len(entry) > 4 else {'proxy': proxy_name}

    # 出站失败同样翻成可执行的中文（与 start_login 同一口径）：中途线路挂掉时，
    # 前端轮询此前会拿到英文 500，用户看不出是线路的问题。
    try:
        async with _account_http_client(route) as client:
            resp = await client.get(
                f'{base}/v2/plugin/auth/token',
                params={'state': state},
                headers={**_hdr(realm), 'Cache-Control': 'no-store, no-cache'},
                follow_redirects=False,
            )
            if stopped := invalidated():
                return stopped
            data = _login_data(resp, state=state, polling=True)
            access_token = _login_text(data, 'accessToken', 'access_token')
            if not access_token:
                if any(key in data for key in ('accesstoken', 'access_token', 'refreshtoken', 'refresh_token')):
                    raise _LoginReplyError('登录回执未提供有效凭证，未保存凭证')
                return {'status': 'waiting'}
            expected_uid = data.get('uid')
            if expected_uid is not None and not re.fullmatch(r'[0-9A-Za-z_-]{1,80}', _login_text(data, 'uid')):
                raise _LoginReplyError('登录回执的账号标识异常，未保存凭证')
            refresh_token = _login_text(data, 'refreshToken', 'refresh_token')
            if not _valid_refresh_token(access_token) or (refresh_token and not _valid_refresh_token(refresh_token)):
                raise _LoginReplyError('登录凭证格式异常，未保存凭证')
            domain = _login_text(data, 'domain')
            issued = int(time.time())
            try:
                expires_at = _refresh_expiry(data, issued, strict=True) or 0
            except ValueError:
                raise _LoginReplyError('登录凭证的有效期异常，未保存凭证') from None

            acct_resp = await client.get(
                f'{base}/v2/plugin/login/account',
                params={'state': state},
                headers={**_hdr(realm, access_token), 'Cache-Control': 'no-store, no-cache'},
                follow_redirects=False,
            )
    except _LoginReplyError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(_login_net_hint(proxy_name, exc)) from None
    if stopped := invalidated():
        return stopped
    if expires_at and time.time() >= expires_at:
        raise _LoginReplyError('登录凭证已过期，请重新扫码')
    acct = _login_data(acct_resp, state=state)
    uid = _login_text(acct, 'uid')
    # 与 write_auth_file 使用相同 UID 规则，在任何签到、地区注册之前校验。
    if not re.fullmatch(r'[0-9A-Za-z_-]{1,80}', uid) or expected_uid not in (None, uid):
        raise _LoginReplyError('登录接口返回的账号标识异常或不一致，未保存凭证')

    # 这里**不** drop_state —— 刻意留给调用方在账号真正落盘之后再丢。
    #
    # 早先是先丢再返回，看起来更整洁，实际制造了一个很难查的故障（issue #26）：
    # 轮询拿到 ready 后，路由还要落盘（写 auths/）并记签到日志；若其中任何一步抛错
    # （宝塔/1Panel 部署下 auths 目录属主不对 → PermissionError 很常见），
    # 前端那次请求拿到 500、它的 catch 静默吞掉，下一轮再轮询时 state 已不在缓存里
    # → 返回 invalid → 界面显示「二维码已失效」。而**腾讯侧其实已经授权成功**，
    # 用户被引导去重新扫码，重扫还是一样 —— 因为真正的毛病是目录权限，
    # 报错信息却指向二维码。
    #
    # state 的有效期由 STATE_TTL 限制，落盘失败时仍可在有效期内重试。
    # 留给路由 drop，超时兜底仍由上面的 TTL 分支负责（那才是它该管的范围）。
    return {
        'status': 'ready',
        'uid': uid,
        'nickname': _login_text(acct, 'nickname'),
        'enterprise_id': _login_text(acct, 'enterpriseId', 'enterprise_id'),
        'access_token': access_token,
        'refresh_token': refresh_token,
        'expires_at': expires_at,
        'refresh_succeeded_at': issued,
        'domain': domain,
        'realm': realm,
        'proxy': proxy_name,
        'proxy_session': route.get('proxy_session', ''),
    }


class AuthFileChangedError(OSError):
    """另一个进程刚更新了账号文件，需要重新读取再尝试。"""


def _check_auth_snapshot(target: Path, before: os.stat_result) -> None:
    try:
        after = target.lstat()
    except FileNotFoundError as exc:
        raise AuthFileChangedError('账号文件已被移除') from exc
    if (not os.path.samestat(before, after) or before.st_mtime_ns != after.st_mtime_ns
            or before.st_size != after.st_size):
        raise AuthFileChangedError('账号文件正在被其他进程更新')


def _atomic_write_json(target: Path, payload: dict, *, expected: os.stat_result | None = None,
                       creating: bool = False) -> None:
    """把 payload 以**原子替换**方式写到 target（临时文件 + os.replace）。

    为什么必须原子（不能直接 write_text）：上游 2026-09-18 起新增了 auths 目录
    热加载——每 5 秒轮询目录指纹（文件名 + mtime + 大小），一有变化就重新全量
    加载。而 `write_text` 是「先截断再写」，中间存在**长度为 0 的窗口**；轮询若
    正好落在那里，读到空文件 → `Parse` 失败 → 该账号被判定为「已删除」而从池里
    剔除，随后才被写回。表现是账号偶发地短时间掉线，且日志里看不出原因（大概率
    碰不上，但轮询是永久的，迟早会碰上）。

    上游自己也依赖这个前提：其 watch.go 注释写明「半写入的临时文件
    （login.sh 用 tempfile + os.replace 原子替换）不会造成误判」—— 我们的写入
    路径必须符合同一个约定。

    临时文件名以 `.` 开头且不以 `.json` 结尾：既不会被上游的 `workbuddy*.json`
    glob 收到，也不会被它的目录指纹计入（指纹只统计 `.json`）。

    **名字必须唯一**（mkstemp 的随机后缀），不能用固定的 `.workbuddy-x.json.tmp`：
    同一账号被并发写入时（批量扫码、或用户连点重试），两次写会共用同一个临时
    文件——先完成者 `os.replace` 成功后该临时文件已不存在，后完成者的 replace
    失败并触发清理，把对方刚写好的内容一并删掉。实测 4 个并发线程全部报错、
    且原账号文件消失。唯一名让每次写各自独立。

    新文件只允许属主写、属主与同组用户读。宿主面板使用 root 时，账号目录的
    属主通常是配套上游服务用户。更新已有文件保留原属主和模式。
    """
    original = None if creating else expected if expected is not None else (
        target.lstat() if target.exists() else None)
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{target.name}.', suffix='.tmp',
                                    dir=str(target.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, indent=1))
            fh.flush()
            os.fsync(fh.fileno())
            # 在共享卷上按已打开的文件描述符改权限，避免对被替换后的路径操作。
            if hasattr(os, 'chown'):
                owner = original
                if owner is None and os.geteuid() == 0:
                    owner = target.parent.stat()
                if owner is not None:
                    os.chown(fd, owner.st_uid, -1)
                    try:
                        os.chown(fd, -1, owner.st_gid)
                    except PermissionError:
                        # 非 root 可能无法加入容器内的同名组。同属主仍可访问。
                        pass
            os.chmod(fd if os.name == 'posix' else tmp_name,
                     (original.st_mode & 0o777) if original is not None else 0o640)
            written = os.fstat(fd)
        for attempt in range(2):
            if not os.path.samestat(written, os.lstat(tmp_name)):
                raise AuthFileChangedError('账号临时文件已被替换')
            if original is not None:
                _check_auth_snapshot(target, original)
            elif os.path.lexists(target):
                raise AuthFileChangedError('账号文件已由其他进程创建')
            try:
                os.replace(tmp_name, target)
                break
            except OSError as exc:
                # 短暂占用只重试本地改名，绝不重发可能已经轮换的刷新凭据。
                if attempt or (getattr(exc, 'winerror', None) not in (32, 33) and
                               exc.errno not in (errno.EAGAIN, errno.EBUSY, errno.EINTR,
                                                 getattr(errno, 'ETXTBSY', -1))):
                    raise
                time.sleep(0.02)
    except Exception:
        # 失败时清掉临时文件，避免在 auths 目录里留垃圾（它不会被加载，但会让人困惑）
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def same_refresh_owner(current: dict, expected: dict) -> bool:
    """只允许同一版本、同一企业下的原账号复用续期结果。"""
    def identity(item: dict) -> tuple[str, str, str]:
        return (str(item.get('uid') or '').strip(),
                str(item.get('enterprise_id') or '').strip(),
                item.get('_stored_realm') or resolve_realm(str(item.get('realm') or ''),
                                                           str(item.get('domain') or '')))

    return identity(current) == identity(expected)


def same_credentials(raw: dict, expected: dict) -> bool:
    """核对发起刷新时的账号和凭证。分组可读取扁平或嵌套账号文件。"""
    if not isinstance(raw, dict) or any(
        raw.get(k) is not None and not isinstance(raw[k], dict) for k in ('account', 'auth')
    ):
        return False
    account = raw.get('account') if isinstance(raw.get('account'), dict) else {}
    auth = raw.get('auth') if isinstance(raw.get('auth'), dict) else {}
    try:
        native = stored_realm(raw)
    except ValueError:
        return False
    if not same_refresh_owner({
        'uid': account.get('uid') or raw.get('uid'),
        'enterprise_id': (account.get('enterpriseId') or raw.get('enterpriseId')
                          or raw.get('enterprise_id')),
        'realm': native,
        'domain': auth.get('domain') or raw.get('domain'),
    }, expected):
        return False
    access = auth.get('accessToken') or raw.get('accessToken') or raw.get('access_token')
    refresh = auth.get('refreshToken') or raw.get('refreshToken') or raw.get('refresh_token')
    return all(str(value or '').strip() == str(expected.get(key) or '').strip() for key, value in (
        ('access_token', access), ('refresh_token', refresh),
    ))


class RefreshSnapshotChanged(ValueError):
    """文件已有别的有效版本，不能把旧请求的结果写回。"""


def same_refresh_snapshot(raw: dict, expected: dict) -> bool:
    """核对完整的续期版本，另一进程也可能只更新了有效期。"""
    from .wb2api import account_expiry
    if not same_credentials(raw, expected):
        return False
    for key in ('proxy', 'proxy_session', 'device_token', 'domain'):
        value = raw.get(key)
        if key == 'domain':
            value = (raw.get('auth') or {}).get('domain') or value
        if key in expected and str(value or '').strip() != str(expected.get(key) or '').strip():
            return False
    expiry = (raw.get('auth') or {}).get('expiresAt') or raw.get('expiresAt') or raw.get('expires_at')
    return all(k not in expected or account_expiry(expected[k]) == account_expiry(value)
               for k, value in (('expires_at', expiry), ('refresh_succeeded_at', raw.get('refresh_succeeded_at'))))


def update_auth_tokens(filename: str, fields: dict,
                       auth_dir: Path | None = None, *, expected: dict | None = None) -> None:
    """就地更新账号文件里的 token 字段，**其余原样保留**（issue #40）。

    与 `write_auth_file` 的分工：那个是「新建/重登」，按登录响应重建整份文件；
    这个是「续期」，只动凭证字段和已有的兼容别名。**必须保留未知键**——账号文件里还有
    `device_token` 等上游写入的字段，重建式写入会把它们冲掉（device_token 是
    设备风控凭据，丢了会静默降级风控形态）。

    只接受 `auth.*` 与顶层 `device_token` 之外的键由调用方负责，这里只做：
      · 合并 `fields` 里的 accessToken / refreshToken / expiresAt / domain 到 auth；
      · 原子替换写回。

    文件不存在时抛 FileNotFoundError；解析失败时抛 ValueError（宁可不写，
    也不要把一份坏内容覆盖到用户仅存的凭证上）。
    """
    target = _safe_auth_path(filename, auth_dir)
    # 读—改—写必须串行（见 filelock.py）：否则续期与其它写者会互相覆盖。
    with file_lock(target):
        if target.is_symlink():
            raise ValueError('账号文件不能是符号链接')
        try:
            snapshot = target.lstat()
            raw = load_account_json(target.read_text(encoding='utf-8'))
        except FileNotFoundError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f'账号文件无法解析，已放弃写入：{err_text(exc)}') from exc
        if not isinstance(raw, dict):
            raise ValueError('账号文件格式异常，已放弃写入')
        if expected is not None and not same_refresh_snapshot(raw, expected):
            raise RefreshSnapshotChanged('刷新期间账号凭证已变更，已保留新凭证')

        auth = raw.get('auth')
        if 'auth' not in raw and 'uid' in raw and any(
            k in raw for k in ('accessToken', 'refreshToken', 'access_token', 'refresh_token')
        ):
            # 上游支持的旧版扁平文件就地续期，避免同时留下两份不同的 token。
            auth = raw
        elif not isinstance(auth, dict):
            auth = {}
            raw['auth'] = auth
        for key, name in (('access_token', 'accessToken'), ('refresh_token', 'refreshToken'),
                          ('expires_at', 'expiresAt')):
            if key in fields:
                auth[name] = fields[key]
        if 'domain' in fields:
            auth['domain'] = fields['domain']
        if 'refresh_succeeded_at' in fields:
            raw['refresh_succeeded_at'] = fields['refresh_succeeded_at']
        sync_credential_aliases(raw, auth, fields)
        # realm 若缺失则补上（与 write_auth_file 同口径，用 resolve_realm 不含逃生门）
        if not auth.get('realm'):
            auth['realm'] = resolve_realm(raw.get('realm'),
                                          str(auth.get('domain') or ''))

        _atomic_write_json(target, raw, expected=snapshot)


def _safe_auth_path(filename: str, auth_dir: Path | None = None) -> Path:
    """把文件名解析为 auths 目录下的真实路径（与 wb2api._safe_file 同口径）。

    auth_dir 非空时按该**分组**的账号目录解析（多分组 / 账号池）；缺省仍读
    config.AUTH_DIR。
    """
    if ('/' in filename or '\\' in filename or '..' in filename
            or '\x00' in filename):
        raise ValueError('非法的文件名')
    base = filename[:-len('.disabled')] if filename.endswith('.disabled') else filename
    if not re.fullmatch(r'workbuddy[A-Za-z0-9_.-]*\.json', base):
        raise ValueError('非法的文件名')
    return (auth_dir or config.AUTH_DIR) / filename


def find_auth_file_for_uid(uid: str, auth_dir: Path | None = None) -> Path | None:
    """按 **uid** 找出该账号已经存在的凭证文件（任意合规文件名），找不到返回 None。

    为什么不能只认「`workbuddy-<uid>.json` 这一个名字」：上游是按 **uid** 建池的
    （`SyncToDir` 里 `seen[a.UID]`，同 uid 后读到的覆盖先读到的），而面板是按
    **文件**列的。两者只有在「一个 uid 恰好一个文件」时才等价。

    当目录里已经有该 uid 的另一份文件（旧版本命名、手工放进来的
    `workbuddy_new.json` 之类），`write_auth_file` 若仍按规范名新建一份，就会
    出现**同 uid 两份文件**：

      · 面板多出一行幽灵账号（其中一行带着旧凭证，永远显示旧的失败状态）；
      · 上游按文件名排序后只认其中一份 —— 新写的那份若排在前面，就会被后面的
        旧文件覆盖，于是「重登成功了，凭证却还是旧的」，账号继续 401、继续被
        系统禁用，**在重登队列里怎么都清不掉**。

    这正是「同一账号在『添加账户』与『重登』两条路上表现不一致」的来源：结果
    取决于目录里那份文件叫什么名字。写入前先按 uid 找文件，把两条路收敛成一条。

    `.json.disabled`（面板的「临时停用」标记）也参与匹配，但**排在后面**：
    在线文件优先；只有在没有在线文件时才认改名后的那份 —— 否则「重登一个被面板
    停用的账号」会在旁边新建一份在线副本，等于绕过用户自己的停用意图。
    """
    uid = str(uid or '').strip()
    if not uid:
        return None
    base = auth_dir or config.AUTH_DIR
    if not base.is_dir():
        return None
    candidates = (sorted(base.glob('workbuddy*.json'))
                  + sorted(base.glob('workbuddy*.json.disabled')))
    for path in candidates:
        try:
            if path.is_symlink() or not path.is_file():
                continue
            raw = json.loads(path.read_text(encoding='utf-8'))
        except Exception:  # noqa: BLE001 —— 坏文件不参与匹配，交给上层按规范名写
            continue
        # 上游也读取扁平账号，重登时同样必须匹配，不能另建一份没有保留值的副本。
        acct = raw.get('account', raw) if isinstance(raw, dict) else None
        if isinstance(acct, dict) and str(acct.get('uid') or '') == uid:
            return path
    return None


def write_auth_file(account: dict, auth_dir: Path | None = None,
                    *, allow_overwrite: bool = True,
                    imported_device_token: str = '') -> tuple[str, bool]:
    """严格按 workbuddy2api 的嵌套结构落盘，返回 (文件名, 是否覆盖)。

    realm 写在 `auth` 对象内（与 domain 同级）——上游就是从这里读的。
    落盘用的是 resolve_realm（**不含逃生门**）：否则一旦 global.enabled=false，
    新登的国际版账号会被永久写成 cn（上游 BackfillRealm 注释专门警告过这点）。

    device_token 是顶层键（与上游 auth 解析位置一致）。**重新登录不能把它冲掉**：
    它是设备风控凭据，用户手动写入后若因换 token 重登而丢失，会静默降级风控
    形态——所以这里读旧文件保留，而不是当作字段缺失。
    """
    uid = str(account['uid'])
    # uid 会被拼进文件名，写入 auths 目录，所以必须先校验字符集。
    #
    # 它来自腾讯 `/v2/plugin/login/account` 的响应（`acct.get('uid')`），
    # 是**外部输入**：真实 uid 是 uuid（`9b212d8c-f5f7-...`），但没有校验时
    # `../x` 这类值会让路径拐出 auths 目录（`workbuddy-` 前缀只挡住了大部分形态，
    # 分隔符仍能生效）。同目录下 `wb2api._safe_file` 早已对**读**路径做了同样的
    # 白名单，这里把**写**路径补齐，两边口径一致。
    if not re.fullmatch(r'[0-9A-Za-z_-]{1,80}', uid):
        raise ValueError(f'账号 uid 形态异常，已拒绝写入（{uid[:40]!r}）')
    base = auth_dir or config.AUTH_DIR
    base.mkdir(parents=True, exist_ok=True)
    # 先找「这个 uid 已经有的那份文件」：重登/重新导入要**就地改写**，不能在旁边
    # 再建一份规范名的新文件（同 uid 两份文件会让上游读哪份变成文件名排序的
    # 运气问题，见 find_auth_file_for_uid 的说明）。
    target = find_auth_file_for_uid(uid, base) or (base / f'workbuddy-{uid}.json')
    enabled_target = base / target.name.removesuffix('.disabled')
    disabled_target = base / f'{enabled_target.name}.disabled'
    domain = account.get('domain', '')
    resolved = resolve_realm(account.get('realm'), domain)

    # 读旧值 → 合并 → 原子写，整体串行：重登/导入不能把别人刚写的字段盖掉。
    with account_mutation_lock(enabled_target, disabled_target):
        from . import wb2api
        if enabled_target.is_symlink() or disabled_target.is_symlink():
            raise ValueError('账号文件不能是符号链接')
        if enabled_target.exists() and disabled_target.exists():
            raise AuthFileChangedError('启用和停用的账号文件发生冲突')
        target = disabled_target if disabled_target.exists() else enabled_target
        existed = target.exists()
        snapshot = target.lstat() if existed else None
        if (bound := account.get('_login_target')) is not None and (
                target.name, wb2api.account_revision(target)) != bound:
            raise AuthFileChangedError('登录期间账号已变更')
        if existed and not target.is_file():
            raise ValueError('账号必须是普通文件')
        if existed and not allow_overwrite:
            raise AccountExistsError(uid)
        # 读不到旧文件就无法确认保留值，不能按 0 重建并静默关闭消费保护。
        old = {}
        if existed:
            try:
                old = load_account_json(target.read_text(encoding='utf-8'))
            except (OSError, ValueError, RecursionError) as exc:
                raise ValueError('原账号文件无法读取，已放弃覆盖') from exc
            if not isinstance(old, dict):
                raise ValueError('原账号文件格式异常，已放弃覆盖')
            owner = old.get('account', old)
            if (not isinstance(owner, dict) or str(owner.get('uid') or '') != uid
                    or stored_realm(old) != resolved
                    or str(owner.get('enterpriseId') or owner.get('enterprise_id') or
                           old.get('enterprise_id') or '') != str(account.get('enterprise_id') or '')):
                raise AuthFileChangedError('原账号身份与新凭证不一致')
            previous = wb2api.account_expiry(old.get('refresh_succeeded_at'))
            incoming = wb2api.account_expiry(account.get('refresh_succeeded_at'))
            if previous and incoming and incoming < previous <= time.time():
                raise AuthFileChangedError('原账号已有较新凭证')

        payload = {
            'account': {
                'uid': uid,
                'enterpriseId': account.get('enterprise_id', ''),
                'nickname': account.get('nickname', ''),
            },
            'auth': {
                'accessToken': account['access_token'],
                'refreshToken': account.get('refresh_token', ''),
                'expiresAt': account['expires_at'],
                'domain': domain,
                'realm': resolved,
            },
        }
        # 仅上传路径可显式提供 device_token。与保留值一起落盘，避免在锁外
        # 再写一遍旧快照，把并发更新的余额设置或令牌盖回去。
        device_token = imported_device_token or str(old.get('device_token') or '')
        if device_token:
            payload['device_token'] = device_token
        if issued := wb2api.account_expiry(account.get('refresh_succeeded_at')):
            payload['refresh_succeeded_at'] = issued

        # 空串同样回退到旧值（`or old_proxy`，而不是只对「键缺失」生效的默认值）：
        # 登录流（account 里通常没有这个键）与**导入流**（`_uploaded_account` 恒带上
        # `'proxy': ''`）两条路都要「文件没提就不动」。否则覆盖导入一份没写 proxy 的
        # 文件会把已绑定的线路**静默清掉**——出口无声改变正是这个功能最忌讳的事
        # （与上面 device_token「读旧文件保留」的语义对齐）。
        proxy_name = str(account.get('proxy') or old.get('proxy') or '').strip()
        if proxy_name:
            payload['proxy'] = proxy_name
        if proxy_name == str(old.get('proxy') or '').strip() and old.get('proxy_session'):
            payload['proxy_session'] = old['proxy_session']

        # 手写权重同 device_token / proxy：文件没提就沿用旧值。
        # 重新登录/覆盖导入是「按响应重建整份文件」，不读旧值就会把
        # 用户设的权重静默清零（#187 的同一条坑）。
        weight = account.get('weight', old.get('weight'))
        if (isinstance(weight, (int, float)) and not isinstance(weight, bool)
                and weight > 0):
            payload['weight'] = weight

        # 账号级「不参与定时任务」（issue #437）：与 weight 同一套「文件没提就沿用
        # 旧值」的语义。重登 / 覆盖导入是按响应重建整份文件，不保留它就会把用户
        # 的「只转发、不跑任务」静默清掉，企业账号随即又开始白打 400/10001。
        skip_tasks = account.get('skip_tasks', old.get('skip_tasks'))
        if skip_tasks is True:
            payload['skip_tasks'] = True

        # 重登或覆盖导入省略该键时沿用旧值。仅显式整数 0 可以清除。
        reserve = validate_credit_reserve(account.get('credit_reserve', old.get('credit_reserve', 0)))
        if reserve:
            payload['credit_reserve'] = reserve

        # 原子替换的完整理由见 `_atomic_write_json`（热加载读到空文件会误判账号被删）
        _atomic_write_json(target, payload, expected=snapshot, creating=not existed)
    return target.name, existed


def _valid_refresh_token(token: object) -> bool:
    return (isinstance(token, str) and 0 < len(token) <= 16 * 1024
            and bool(re.fullmatch(r'[!-~]+', token)))


def _refresh_expiry(body: dict, now: int, *, strict: bool = False) -> int | None:
    """只采纳本次响应中可信的到期时间。绝对时间已经过期时不能再用相对时长覆盖。"""
    expiry = duration = None
    maximum = 10 * 365 * 86400
    for key in ('expiresat', 'expires_at', 'expiresin', 'expires_in'):
        if key not in body:
            continue
        raw = body[key]
        if type(raw) is int:
            value = raw
        elif isinstance(raw, str) and re.fullmatch(r'-?[0-9]{1,19}', raw):
            value = int(raw)
        else:
            raise ValueError
        if not -(1 << 63) <= value < (1 << 63):
            raise ValueError
        if key in ('expiresat', 'expires_at'):
            if value >= 10**12:
                value //= 1000
            if not now < value < now + maximum or expiry not in (None, value):
                raise ValueError
            expiry = value
        elif duration not in (None, value):
            raise ValueError
        else:
            duration = value
    # 兼容旧接口无效的相对时长。不能据此丢失合法轮换，也不能延长旧值。
    if strict and duration is not None and not 0 < duration < maximum:
        raise ValueError
    if duration is not None and 0 < duration < maximum:
        end = now + duration
        if expiry is not None and abs(end - expiry) > 30:
            raise ValueError
        expiry = min(end, expiry) if expiry is not None else end
    return expiry


def _refresh_fields(envelope: dict, now: int) -> dict:
    body = envelope.get('data', envelope)
    if not isinstance(body, dict):
        raise ValueError
    for node in (envelope, body):
        if (node.get('success', True) is not True or node.get('error') not in (None, False, '')
                or any(str(node.get(key, 0)).casefold() not in ('0', '200', 'ok', 'success')
                       for key in ('code', 'errcode', 'error_code'))):
            raise ValueError
    if body is not envelope and any(key in envelope for key in (
            'accesstoken', 'access_token', 'refreshtoken', 'refresh_token',
            'expiresin', 'expires_in', 'expiresat', 'expires_at')):
        raise ValueError
    fields = {}
    for name in ('access_token', 'refresh_token'):
        for key in (name, name.replace('_', '')):
            if key not in body:
                continue
            value = body[key]
            if not _valid_refresh_token(value) or (name in fields and fields[name] != value):
                raise ValueError
            fields[name] = value
    if 'access_token' not in fields:
        raise ValueError
    expiry = _refresh_expiry(body, now)
    if expiry is not None:
        fields['expires_at'] = expiry
    domain = body.get('domain')
    if domain not in (None, ''):
        # 续期响应不能通过域名字段改写后续请求地址。
        if not _valid_refresh_token(domain) or len(domain) > 253 or re.search(r'[:/@\\?#]', domain):
            raise ValueError
        fields['domain'] = domain
    return fields


async def refresh_token(auth: dict) -> tuple[bool, str, dict]:
    """用 refreshToken 换新的 accessToken（issue #40）。

    返回 `(是否成功, 说明, 新字段)`；成功时 `新字段` 含
    `access_token` / `refresh_token` / `expires_at`（后两者可能缺省 = 上游没返回、
    由保存端处理）。仅明确的会话拒绝带 `session_rejected=True`，由调用方核对
    账号文件未被替换后再计数。临时网络错误只给出退避建议，不累计登录失败。

    ## 为什么管理端要自己实现这一步

    上游 workbuddy2api **有**刷新能力（`internal/upstream/client.go` 的
    `RefreshToken`），但它**没有任何对外接口**——其路由表里只有
    `/v1/chat/completions`、`/v1/models`、`/status`、`/v1/stats` 与三个
    `/admin/accounts/...`（后者还默认关闭）。刷新只发生在三个**内部**时机：

      · 保活排程（`schedule.keepalive_hours`，默认每天 22 点一次）；
      · 每次 chat 选号后、token 距到期不足 `RefreshSkew`（默认 10 分钟）时；
      · 签到前 token 临近过期时。

    所以「点了刷新按钮却没续期」不是偶然而是**必然**：面板此前那个按钮只是
    触发一次上游重载（`reload.restart_now()`），而重载既不续期、也不改变任何
    token。用户报的 issue #40 正是这个——他期待「刷新」能做它字面承诺的事。

    ## 协议

    `POST {chat_base}/v2/plugin/auth/token/refresh`，refreshToken 走
    **`X-Refresh-Token` 头**（不是 body），响应 `{accessToken, refreshToken,
    expiresIn, domain}`。与上游 `RefreshHeaders` 对齐：
    `X-Auth-Refresh-Source: plugin` 是官方客户端的刷新渠道标识，缺了可能被风控
    当异常来源（上游 D3 实测）。
    """
    refresh = auth.get('refresh_token')
    if '_risk_auth_dir' in auth:
        from . import accountrisk
        uid = str(auth.get('uid') or '')
        directory = auth['_risk_auth_dir']
        paused = (accountrisk.paused_cached(uid, directory)
                  if auth.get('_risk_cached') else await accountrisk.paused(uid, directory))
        if paused:
            return False, '账号已保护性暂停，未发送刷新请求；请先检查账号预警；限时暂停到期自动允许重试，需人工复核时使用预警中的解除暂停', {}
    if not refresh:
        return False, '该账号没有 refreshToken（只能重新扫码或登录）', {}
    access = auth.get('access_token')
    if not _valid_refresh_token(refresh) or (access not in (None, '') and not _valid_refresh_token(access)):
        return False, '刷新凭证格式异常，请检查账号文件', {}

    realm = routable_realm(auth)
    if realm is None:
        return False, upstreamerrors.AUTH_MESSAGES['auth_realm_unavailable'], {}
    uid = str(auth.get('uid') or '')
    enterprise_id = str(auth.get('enterprise_id') or '')
    # 刷新带的是旧 accessToken（上游同样用刷新前的值构造头）
    headers = _hdr(realm, str(auth.get('access_token') or ''), uid)
    headers['X-Refresh-Token'] = refresh
    headers['X-Auth-Refresh-Source'] = 'plugin'
    headers['Cache-Control'] = 'no-store, no-cache'
    if enterprise_id:
        headers['X-Enterprise-Id'] = enterprise_id
    if uid:
        headers['X-User-Id'] = uid
    _dt = device_token_for(auth)
    if _dt:
        headers['X-Device-Token'] = _dt

    url = f'{chat_base(realm)}/v2/plugin/auth/token/refresh'
    try:
        async with _account_http_client(auth) as client:
            # 保护性暂停检查也可能等待网络。等待期间若已换号、重登或续期，
            # 不再把旧凭证发出去。响应回来后写入时还要在文件锁内复核一次。
            if problem := _refresh_source_problem(auth):
                return False, f'{problem}，未发送刷新请求', {}
            resp = await client.post(url, headers=headers, follow_redirects=False)
    except (httpx.LocalProtocolError, UnicodeEncodeError):
        # httpx 的请求头编码错误可能带完整的 header value。
        return False, '刷新请求头格式异常，请检查账号文件', {}
    except (httpx.TimeoutException, TimeoutError):
        return False, '刷新异常，连接超时，请稍后再试', {'refresh_transient': True}
    except httpx.TransportError:
        return False, '刷新异常，连接暂时不可用，请稍后再试', {'refresh_transient': True}
    except Exception as exc:  # noqa: BLE001
        return False, f'刷新异常（{type(exc).__name__}），请稍后再试', {'refresh_transient': True}

    if resp.status_code == 429:
        return await _refresh_throttled(auth, resp)

    headers = getattr(resp, 'headers', None)
    transient = {'refresh_transient': True, 'retry_after': upstreamerrors.retry_seconds(headers) or 0}
    raw = getattr(resp, 'content', None)
    if ((isinstance(raw, bytes) and len(raw) > 1 << 20)
            or (isinstance(headers, Mapping) and headers.get('Age') not in (None, '0'))):
        return False, '刷新回执过大或已被缓存，未更改本地凭证', transient
    if resp.status_code in (407, 408) or 500 <= resp.status_code <= 599:
        text = getattr(resp, 'text', '')
        if isinstance(text, str) and text.lstrip().startswith('{'):
            transient['retry_after'] = upstreamerrors.retry_seconds(headers, text) or 0
        return False, f'刷新失败（HTTP {resp.status_code}），请稍后再试', transient
    try:
        if not isinstance(raw, bytes):
            raw = json.dumps(resp.json())
        data = json.loads(raw, object_pairs_hook=_login_object)
    except Exception:  # noqa: BLE001
        if 200 <= resp.status_code < 300 or (isinstance(raw, bytes) and raw.lstrip().startswith(b'{')):
            return False, '刷新响应不是有效的 JSON 或包含重复字段，已暂停重试', transient
        data = {}

    envelope = data if isinstance(data, dict) else {}
    code = str(envelope.get('code', '')).strip()
    if envelope and not transient['retry_after']:
        # 认证网关也会把等待时间只放在 JSON 内，普通 401 不能忽略它。
        transient['retry_after'] = upstreamerrors.retry_seconds(headers, json.dumps(envelope)) or 0
    signal = _response_auth_signal(resp)
    if signal == 'auth_gateway_unavailable':
        return False, upstreamerrors.AUTH_MESSAGES[signal], {**transient, 'auth_signal': signal}
    if signal in ('account_restricted', 'token_revoked', 'token_expired'):
        fields = {'auth_signal': signal}
        if signal != 'account_restricted':
            fields['session_rejected'] = True
        return False, f'{upstreamerrors.AUTH_MESSAGES[signal]}（HTTP {resp.status_code}，{signal}）', fields
    if signal == 'session_dead' or (resp.status_code in (200, 400, 401)
                                    and envelope.get('error') == 'invalid_grant'):
        reason = ('12153' if code == '12153' else
                  'invalid_grant' if envelope.get('error') == 'invalid_grant' else 'session_dead')
        return False, (f'{upstreamerrors.AUTH_MESSAGES["session_dead"]}（HTTP {resp.status_code}，'
                       f'{reason}），请重新扫码或登录'), {'session_rejected': True, 'auth_signal': 'session_dead'}

    if resp.status_code in (200, 400, 401, 403):
        codes = {str(obj.get(k, '')).strip() for obj in (envelope, envelope.get('error'), envelope.get('data'))
                 if isinstance(obj, dict) for k in ('code', 'errcode', 'error_code')}
        if codes & {'429', '6020'}:
            return await _refresh_throttled(auth, resp)
    if signal == 'auth_rejected':
        return False, f'刷新请求被拒绝（HTTP {resp.status_code}），请检查账号状态和上游服务', {
            **transient, 'auth_signal': signal,
        }
    if not 200 <= resp.status_code < 300:
        return False, f'刷新失败（HTTP {resp.status_code}），请检查上游服务和网络后再试', transient
    try:
        out = _refresh_fields(envelope, int(time.time()))
        if out.get('domain') and ((realm == CN and resolve_realm(None, out['domain']) == GLOBAL)
                                  or resolve_realm(auth.get('realm'), out['domain']) != realm):
            raise ValueError
    except ValueError:
        return False, '刷新响应中的凭证或有效期异常，未更改本地凭证，已暂停重试', transient

    when = out.get('expires_at')
    if when:
        left = max(0, when - int(time.time()))
        return True, f'刷新成功，新令牌有效期 {left // 86400} 天', out
    return True, '刷新成功（上游未提供有效期）', out


# 10001 的两层语义（issue #256）：上游既用它表示「今天已签到」（幂等成功），
# 也用它表示「签到失败，请稍后重试」（瞬时限流）。只按业务码判断会把失败记成成功，
# 所以这里再看 msg 文案区分。英文文案来自上游 i18n 版本。
_ALREADY_CHECKIN_MARKERS = ('已签到', '已经签到', 'already checked in',
                            'already signed in', 'already checkin')


def is_already_checkin_message(code: int, message: str = '') -> bool:
    """报告 (code, message) 是否表示「今天已签到」。

    空消息保持旧行为（按已签到处理）：上游省略 msg 时不能把幂等成功误记成失败。
    """
    if code != 10001:
        return False
    msg = (message or '').strip().lower()
    if not msg:
        return True
    return any(m in msg for m in _ALREADY_CHECKIN_MARKERS)


def _checkin_throttle(resp: httpx.Response) -> checkinstatus.Status:
    wait = upstreamerrors.retry_seconds(getattr(resp, 'headers', None), getattr(resp, 'text', ''))
    return checkinstatus.Status(429, '签到请求过于频繁，请稍后再试', ttl=max(wait or 0, 300))


async def _query_checkin_status(account: str | dict, realm: Realm, base: str) -> checkinstatus.Status:
    """只请求当前版本的活动状态。路径不支持、认证失败或回执不明时均不探测旧路径。"""
    auth = account if isinstance(account, dict) else {}
    path = billing_paths(realm, 'checkin-activity-status')[0]
    try:
        async with _account_http_client(auth) as client:
            headers = checkin_headers(realm, account)
            headers['Cache-Control'] = 'no-cache, no-store'
            resp = await client.post(base + path, json={}, headers=headers, follow_redirects=False)
        signal = _response_auth_signal(resp)
        if signal:
            return checkinstatus.Status(_account_error_code(signal, resp.status_code),
                                        upstreamerrors.AUTH_MESSAGES[signal])
        if resp.status_code == 429:
            return _checkin_throttle(resp)
        if resp.status_code in (404, 405):
            return checkinstatus.Status(resp.status_code, '当前版本暂不支持查询签到活动，已跳过签到')
        if resp.status_code >= 400:
            return checkinstatus.Status(resp.status_code, checkinstatus.REJECTED.message)
        if resp.status_code != 200:
            return checkinstatus.UNKNOWN
        status = checkinstatus.parse(_checkin_body(resp), international=realm == GLOBAL)
        return _checkin_throttle(resp) if status.code == 429 else status
    except Exception:  # 不向用户回显代理、认证头、上游正文或网络异常内容。
        return checkinstatus.UNKNOWN


def _checkin_body(resp: httpx.Response) -> dict:
    """只接受无重复字段、非缓存的签到回执。业务码和状态必须来自同一份回执。"""
    raw = getattr(resp, 'content', None)
    headers = getattr(resp, 'headers', None)
    if isinstance(headers, Mapping) and headers.get('Age') not in (None, '0'):
        raise ValueError
    if not isinstance(raw, bytes):
        raw = json.dumps(resp.json()).encode()
    if len(raw) > 1 << 20:
        raise ValueError
    data = json.loads(raw, object_pairs_hook=_login_object)
    if not isinstance(data, dict):
        raise ValueError
    return data


async def _checkin_gate(
    account: str | dict, realm: Realm, *, submit: bool,
) -> checkinstatus.Status | tuple[int, str]:
    auth = account if isinstance(account, dict) else {}
    token = auth.get('access_token') if isinstance(account, dict) else account
    # 兼容仅带令牌的内部调用。存在身份信息时绝不能用调用方传入的版本覆盖它。
    identity = auth if auth.get('realm') or auth.get('domain') or '_stored_realm' in auth else {**auth, 'realm': realm}
    if (not supports_checkin(realm) or not isinstance(token, str) or not token.strip()
            or routable_realm(identity) != realm):
        return checkinstatus.UNAVAILABLE
    base = billing_base(realm)
    key = checkinstatus.scope(account, realm, base)
    # 只有带分组上下文的凭证可在调用间复用，不让散落的临时令牌共享状态。
    managed = '_risk_auth_dir' in auth or '_checkin_group' in auth
    current = auth.get('_checkin_current')
    async with checkinstatus.lock(key):
        if routable_realm(identity) != realm or (current and not current()):
            return checkinstatus.UNAVAILABLE
        status = checkinstatus.cached(key) if managed else None
        if status is None:
            day = datetime.now().date()
            status = await _query_checkin_status(account, realm, base)
            if day != datetime.now().date() or (current and not current()):
                return checkinstatus.UNAVAILABLE
            if managed:
                checkinstatus.remember(key, status)
        if submit and status is checkinstatus.UNKNOWN:
            return checkinstatus.UNCONFIRMED
        if not submit or status.code:
            return status
        if status.today_checked_in is True:
            return 10001, '今日已签到，无需重复'
        if status.active is not True or status.today_checked_in is not False:
            return -2, status.message
        # 查询期间可能重新登录、换组、换域或撤回任务权限。只向刚确认的同一账号提交。
        if (billing_base(realm) != base or checkinstatus.scope(account, realm, base) != key):
            return checkinstatus.UNAVAILABLE
        if managed:
            # 即使此请求在等待上游时被取消，也不能再次消费旧的「未签到」回执。
            checkinstatus.remember(key, checkinstatus.SUBMITTED_UNKNOWN)
        reply = await _submit_checkin(account, realm, base)
        if isinstance(reply, checkinstatus.Status):
            if managed:
                checkinstatus.remember(key, reply)
            return reply
        code, message = reply
        if managed:
            # 不复用「尚未签到」回执重放一次结果不明的写操作。
            result = checkinstatus.ALREADY if code in (0, 10001) else checkinstatus.SUBMITTED_UNKNOWN
            if code in (401, 403, 12153):
                result = checkinstatus.Status(code, '签到请求受限，请稍后检查账号状态')
            checkinstatus.remember(key, result)
        return code, message


async def checkin_status(account: dict, realm: Realm = CN) -> dict:
    """管理员单账号查询，不触发签到或余额查询。"""
    status = await _checkin_gate(account, realm, submit=False)
    assert isinstance(status, checkinstatus.Status)
    return status.public()


async def checkin(access_token: str | dict, realm: Realm = CN) -> tuple[int, str]:
    """先查活动状态。只有明确开放且今日未签到时才发送一次签到请求。"""
    result = await _checkin_gate(access_token, realm, submit=True)
    if isinstance(result, checkinstatus.Status):
        return result.code, result.message
    return result


async def _submit_checkin(
    access_token: str | dict, realm: Realm, base: str,
) -> tuple[int, str] | checkinstatus.Status:
    """每日签到。10001 = 今日已签到，属正常幂等。

    CN 与 global 都支持（2026-12-16 国际版官方桌面端抓包确认）：
    `POST https://www.workbuddy.ai/v2/billing/meter/daily-checkin`，请求体 `{}`，
    成功返回 HTTP 200 + `code=0`。国际版请求头走 `checkin_headers` 的桌面端形态；
    国内版保持原 billing 头与 `/v2` 路径不变。

    access_token 可传字符串（只有 Authorization）或完整 auth dict
    （额外带上 X-User-Id 等身份头——上游 billing 域一直这么做，见 BillingHeaders）。

    返回码：0 成功 / 10001 今日已签到 / -2 该版本不支持 / -3 上游瞬时拒绝
    （10001「签到失败，请稍后重试」，可退避重试）/ -1 网络或解析异常。
    """
    if not supports_checkin(realm) or routable_realm({'realm': realm}) != realm:
        return -2, '该账号不支持签到，已跳过'
    try:
        async with _account_http_client(access_token if isinstance(access_token, dict) else {}) as client:
            current = access_token.get('_checkin_current') if isinstance(access_token, dict) else None
            if billing_base(realm) != base or (current and not current()):
                return -2, '账号状态已变更，已跳过签到'
            resp = await client.post(
                f'{base}{billing_paths(realm, "daily-checkin")[0]}',
                json={},
                headers=checkin_headers(realm, access_token),
                follow_redirects=False,
            )
        signal = _response_auth_signal(resp)
        if signal:
            return _account_error_code(signal, resp.status_code), upstreamerrors.AUTH_MESSAGES[signal]
        if resp.status_code == 429:
            return _checkin_throttle(resp)
        if resp.status_code in (401, 403, 407) or resp.status_code >= 500:
            return resp.status_code, f'签到返回 HTTP {resp.status_code}'
        env = _checkin_body(resp)
        raw_code = str(env.get('code', '')).strip()
        if not re.fullmatch(r'-?[0-9]{1,10}', raw_code):
            return -1, '签到异常，未收到有效的业务回执'
        code = int(raw_code)
        if code in (429, 6020, 14018):
            return _checkin_throttle(resp)
        if code in (0, 200, 10001) and (
                env.get('error') or env.get('success', True) is not True or env.get('ok', True) is not True
                or any(str(env[k]) not in ('0', '200') for k in ('errcode', 'error_code') if k in env)):
            return -1, checkinstatus.SUBMITTED_UNKNOWN.message
        if raw_code in ('0', '200') and resp.status_code == 200:
            return 0, '签到成功'
        if code in (0, 200) or resp.status_code not in (200, 400):
            return -1, '签到异常，未收到有效的业务回执'
        if code == 10001:
            msg = str(env.get('msg') or env.get('message') or '')
            if is_already_checkin_message(code, msg):
                return 10001, '今日已签到'
            # 同一个 10001 的瞬时拒绝语义（issue #256 实测批量签到偶发）：
            # 用 -3 与「已签到」区分，调用方才不会把失败记成成功。
            return -3, '签到失败，请稍后重试'
        # 负数保留给面板的本地判定。服务端返回 -2 / -4 时仍是一次已提交的失败。
        return (code if code > 0 else -1), f'签到返回 code={code}'
    except Exception:  # noqa: BLE001
        return -1, '签到异常，未收到有效的业务回执'


async def compensation_status(access_token: str | dict,
                              realm: Realm = CN) -> tuple[bool, dict, str]:
    """查询「活动补偿」当前状态（有没有得领、领过没）。

    页面口径（`/profile/plans-usage` 的「领取」模块，2026-10 补偿公告）读的字段：
    `claimed` / `claimed_at` / `claimed_text` / `button_text` / `credit_num` / `title`。
    返回 `(ok, data, message)`；`ok=False` 时 message 是原因（网络/业务错误）。

    **只在官方网页上才有的可领状态**：这个端点比「直接领」多一次请求，但它能回答
    「有得领吗」，而领取接口在没得领时只回业务错误——用户看到「无可领」无法区分
    「已经领过了」和「活动还没给我」。
    """
    if not supports_compensation(realm) or (
            isinstance(access_token, dict) and routable_realm(access_token) != realm):
        return False, {}, upstreamerrors.AUTH_MESSAGES['auth_realm_unavailable']
    try:
        async with _account_http_client(access_token if isinstance(access_token, dict) else {}) as client:
            resp = await client.post(
                f'{billing_base(realm)}{COMPENSATION_STATUS_PATH}',
                json={},
                headers=_billing_hdr(realm, access_token),
            )
        code, data = _envelope(resp)
        if code != 0:
            return False, {}, f'查询返回 code={code}'
        if not isinstance(data, dict):
            return False, {}, '查询返回结构无法识别'
        return True, data, '已查询'
    except Exception as exc:  # noqa: BLE001
        return False, {}, f'查询异常: {err_text(exc)}'


async def claim_compensation(access_token: str | dict,
                             realm: Realm = CN) -> tuple[str, int, str]:
    """领取「活动补偿」（有则领，领过/没有则跳过）。

    返回 `(status, credit, message)`，status 只有四种取值 —— **分开「无可领」与
    「失败」是刻意的**：上游对「没有可领的补偿」和「已经领过了」都回业务错误，
    而这两种都不是故障。混成一个 ok=False，界面会把「今天本来就没得领」报成
    「N 个账号失败」，用户于是反复重试一个永远不会成功的动作。

      · `claimed` —— 本次到账（credit 是积分，回执缺字段记 0）
      · `nothing` —— 业务错误：没有可领的补偿 / 已经领过
      · `failed`  —— 网络或协议层失败（可重试）
      · `skipped` —— 国际版没有这个活动，未发请求
    """
    if not supports_compensation(realm):
        # 公告只面向国内版（原话「面向 WorkBuddy 国内版全量用户」）；国际版连这个
        # 模块都没有，打过去只会白吃一次 4xx。注意不能再用 supports_checkin：
        # 国际版签到已放开，补偿仍然只属于国内版。
        return 'skipped', 0, '国际版无此活动，已跳过'
    if isinstance(access_token, dict) and routable_realm(access_token) != realm:
        return 'skipped', 0, upstreamerrors.AUTH_MESSAGES['auth_realm_unavailable']
    try:
        async with _account_http_client(access_token if isinstance(access_token, dict) else {}) as client:
            resp = await client.post(
                f'{billing_base(realm)}{COMPENSATION_CLAIM_PATH}',
                json={},
                headers=_billing_hdr(realm, access_token),
            )
        code, data = _envelope(resp)
        if code == 0:
            credit = 0
            if isinstance(data, dict):
                raw = data.get('credit')
                if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                    credit = int(raw)
            return 'claimed', credit, ('已领取 +%d 积分' % credit) if credit else '已领取（回执未给积分数）'
        # 业务错误：**不是**故障（HTTP 多半还是 200，只是信封里的 code != 0）
        return 'nothing', 0, f'无可领补偿（code={code}）'
    except Exception as exc:  # noqa: BLE001
        return 'failed', 0, f'领取异常: {err_text(exc)}'


def compensation_already_claimed(data: object) -> bool:
    """补偿状态回执是否表示「已经领过」。

    字段按网页 bundle 的口径解析，且**宽容**：三个字段任一能证明领过就算领过
    （`claimed` 布尔 / `claimed_at` 时间 / `claimed_text` 文案）。字段全缺时返回
    False，此时还需另行确认 claimed 明确为 false 才能提交领取。
    """
    if not isinstance(data, dict):
        return False
    if data.get('claimed') is True:
        return True
    for key in ('claimed_at', 'claimed_text'):
        value = data.get(key)
        if value not in (None, '', 0):
            return True
    return False


def _account_error_code(signal: str, status: int) -> int:
    if signal == 'auth_gateway_unavailable':
        return 503
    if signal == 'session_dead':
        return 12153
    if signal == 'account_restricted':
        return 403
    return status if status in (400, 401, 403) else 401


def credit_verification(auth: dict, reason: str = '') -> None:
    """只给本轮严格核验的调用者返回分类，不修改凭证或把诊断写进积分缓存。"""
    state = auth.get('_credit_verification')
    if (auth.get('_strict_credits') or auth.get('_spend_check')) and isinstance(state, dict) and state is not auth:
        state.pop('valid_until', None)
        if reason:
            state['reason'] = reason
        else:
            state.pop('reason', None)


def _credit_unverified(auth: dict, response: httpx.Response | None = None, exc: Exception | None = None) -> None:
    if not (auth.get('_strict_credits') or auth.get('_spend_check')):
        return
    status = getattr(response, 'status_code', None)
    headers = getattr(response, 'headers', None)
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)) or status in (408, 504):
        reason = 'timeout'
    elif isinstance(exc, (httpx.RequestError, OSError)) or status not in (None, 200):
        reason = 'unavailable'
    elif isinstance(headers, Mapping) and headers.get('Age') not in (None, '0'):
        reason = 'stale'
    elif exc is not None:
        reason = spendbalance.failure_reason(exc)
    else:
        reason = 'unavailable'
    credit_verification(auth, reason)


def _credit_failure(resp: httpx.Response, code: int | None, auth: dict, *, enterprise: bool = False) -> str:
    _credit_unverified(auth, resp)
    # 只把服务端的等待秒数交回本次查询，不保留原始头、错误正文或凭据。
    timing = auth.get('_credit_timing')
    if isinstance(timing, dict):
        text = getattr(resp, 'text', '') if code is not None else ''
        wait = upstreamerrors.retry_seconds(getattr(resp, 'headers', None),
                                            text if isinstance(text, str) and len(text) <= 1 << 20 else '')
        if wait or resp.status_code == 429 or code in (429, 6020):
            timing['retry_after'] = wait or 60
    prefix = '企业额度查询失败' if enterprise else '查询失败'
    if code is None:
        return f'{prefix}，账单回执无效或已被缓存'
    signal = _response_auth_signal(resp)
    # _credit_envelope 已排除带认证挑战和明确拒绝的 401，具体的撤销、失效或受限仍优先。
    if not signal or (resp.status_code == 401 and signal == 'auth_rejected' and code in (429, 6020)):
        return f'{prefix} code={code}'
    # 访问令牌过期时仍可正常续期。政策限制与过期都不应计入连续 401。
    if signal in ('account_restricted', 'token_expired', 'auth_gateway_unavailable'):
        return f'{prefix} {signal}（HTTP {resp.status_code}）{upstreamerrors.AUTH_MESSAGES[signal]}'
    failure = _account_error_code(signal, resp.status_code)
    return f'{prefix} code={failure}（{signal}）{upstreamerrors.AUTH_MESSAGES[signal]}'


def _credit_exception(exc: Exception) -> str:
    # 连接错误的原文可能包含代理地址、请求头或凭据，不能给用户或日志。
    if isinstance(exc, httpx.PoolTimeout):
        return err_text(exc)
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return '请求超时，请稍后重试'
    if isinstance(exc, httpx.RequestError):
        return '无法连接账单服务，请检查网络和账号线路'
    return '未能确认账单数据'


def _credit_401_code(body: dict, headers) -> int:
    """仅无认证挑战和业务拒绝的外层 401 可按明确的账单限流处理。"""
    if isinstance(headers, Mapping) and any(
            k.lower() == 'www-authenticate' and str(v).strip() for k, v in headers.items()):
        return 401
    error = body.get('error')
    if isinstance(error, str) and error.strip().casefold() in ('401', 'invalid_token', 'auth_rejected', 'unauthorized'):
        return 401
    # 与 auth_signal 核对相同的业务层，不读取回显或元数据。只有最外层 code
    # 可以重复 HTTP 状态，内部的 401 属于明确的认证拒绝。
    rates = set()
    for node in (body, error, body.get('data'), body.get('exterror'),
                 error.get('data') if isinstance(error, dict) else None):
        if not isinstance(node, dict):
            continue
        for key in ('code', 'errcode', 'error_code'):
            value = str(node.get(key, '')).strip()
            if value in ('429', '6020'):
                rates.add(int(value))
            elif value not in ('', '0', '200', '400') and not (node is body and key == 'code' and value == '401'):
                return 401
    return min(rates, default=401)


def _credit_envelope(resp: httpx.Response) -> tuple[int | None, Any]:
    # 与 _response_auth_signal 接受的状态保持一致，跳转、路由错误和请求超时
    # 的正文即使带着旧 401 或 12153，也不能累计登录失败。
    if resp.status_code not in (200, 400, 401, 403):
        return resp.status_code, None
    # 旧账单既不能触发重登，也不能清除已确认的告警。仍保留服务端等待头。
    raw = getattr(resp, 'content', None)
    headers = getattr(resp, 'headers', None)
    if ((isinstance(raw, bytes) and len(raw) > 1 << 20)
            or (isinstance(headers, Mapping) and headers.get('Age') not in (None, '0'))):
        return None, None
    code, data = _envelope(resp)
    if ((resp.status_code != 200 or code not in (0, 200))
            and isinstance(raw, bytes) and raw.removeprefix(b'\xef\xbb\xbf').lstrip().startswith(b'{')):
        try:
            body = json.loads(raw, object_pairs_hook=_login_object)
        except (ValueError, RecursionError):
            return None, None
        if resp.status_code == 401:
            return _credit_401_code(body, headers), None
    return (401, None) if resp.status_code == 401 else (code, data)


def _strict_personal_result(resp: httpx.Response, auth: dict) -> tuple[bool, float, str, list[dict]]:
    value = spendbalance.read_balance(resp, uid=auth.get('uid'), verification=auth.get('_credit_verification'))
    return True, value, '查询成功', []


async def fetch_credits(auth: dict) -> tuple[bool, int | float | None, str, list[dict]]:
    """查询账号**实时**积分余额与各套餐到期时间。

    网关的调度余额可能来自上次查账或本地扣减，无法代替本轮账单。
    普通查询同时提供已核实的分桶给配套网关，消费准入始终独立实时核验。

    个人余额直接查资源汇总，按需补查到期批次。企业账号仍走专用接口。
    返回 (ok, credits, message, expiries)。

    expiries 是 [{'at': epoch 秒, 'amount': 额度}]，按到期时间升序，**只含仍有
    余额的套餐**（余额为 0 的套餐到期与否不影响任何决策）。
    """
    credit_verification(auth)
    access_token = str(auth.get('access_token') or '')
    if not access_token:
        credit_verification(auth, 'identity')
        return False, None, '该账号无有效 accessToken', []
    realm = routable_realm(auth)
    if realm is None:
        credit_verification(auth, 'unavailable')
        return False, None, upstreamerrors.AUTH_MESSAGES['auth_realm_unavailable'], []
    enterprise_id = str(auth.get('enterprise_id') or '')
    if enterprise_id != enterprise_id.strip():
        credit_verification(auth, 'identity')
        return False, None, '无法确认企业身份', []
    resp = None
    try:
        # 头走 billing 域（带 X-User-Id / X-Enterprise-Id / X-Tenant-Id 身份头，
        # 对齐上游 BillingHeaders）。企业与个人两条路共用同一份头。
        hdr = _billing_hdr(realm, auth)
        if auth.get('_spend_check'):
            hdr['Cache-Control'] = 'no-cache, no-store'

        # ── 企业账号：额度不在个人「资源包」体系内 ──────────────
        # 企业额度必须走专用端点 get-enterprise-user-usage。
        #
        # 口径差异（与个人接口**相反**，极易搞错）：
        #   个人：CapacityRemain 就是「剩余」
        #   企业：credit 是**本周期已用**，limitNum 是**分配给该账号的额度**
        #        → remain = limitNum - credit
        #   limitNum == -1 表示不限量
        if enterprise_id:
            return await _fetch_enterprise_credits(realm, auth, hdr)

        base = billing_base(realm)
        options = spendbalance.billing_options(auth, realm, base)
        options['follow_redirects'] = False
        uid = str(auth.get('uid') or '')
        async with _account_http_client(auth) as client:
            resp = await client.post(base + resourcesummary.SUMMARY_PATH, json={}, headers=hdr, **options)
            if auth.get('_spend_check'):
                if isinstance(guard := auth['_spend_check'], spendguard.SpendGuard):
                    guard.observe(resp)
                return _strict_personal_result(resp, auth)
            code, data = _credit_envelope(resp)
            if resp.status_code != 200 or code not in (0, 200):
                return False, None, _credit_failure(resp, code, auth), []
            # 让严格校验器先核对新版清单。否则展示解析会先抛出通用异常，丢失身份、分页等分类。
            if (auth.get('_strict_credits') and isinstance(data, dict)
                    and any(k.lower() == 'packages' for k in data)):
                return _strict_personal_result(resp, auth)
            kind, items = resourcesummary.rows(resp, uid)
            if kind == 'packages':
                if auth.get('_strict_credits'):
                    return _strict_personal_result(resp, auth)
                summary = resourcesummary.packages(items)
                details = []
                for path, body in resourcesummary.detail_requests(summary):
                    detail = await client.post(base + path, json=body, headers=hdr, **options)
                    code, _ = _credit_envelope(detail)
                    if detail.status_code != 200 or code not in (0, 200):
                        return False, None, _credit_failure(detail, code, auth), []
                    kind, items = resourcesummary.rows(detail, uid, detail=True)
                    if kind != 'accounts':
                        return False, None, '套餐明细无法识别', []
                    details.extend(p for p in resourcesummary.packages(items, detail=True)
                                   if p.code in body['PackageCodes'])

                batches = resourcesummary.expiring(summary, details)

                def dated(rows: list[resourcesummary.Package]) -> list[dict]:
                    return [{'at': p.expiry, 'amount': float(p.remain), 'created': p.created}
                            for p in rows]

                projection = auth.get('_credit_projection')
                # 复用本次汇总。新字段、分组对不上等只意味着无法提供分类，
                # 不影响展示原来已核对的个人总额和到期批次。
                breakdown = auth.get('_credit_breakdown')
                if isinstance(breakdown, dict):
                    try:
                        breakdown.update(spendbalance.summary_breakdown(resp, uid=uid))
                    except (ValueError, TypeError, AttributeError, ArithmeticError, RecursionError):
                        pass
                if observation := auth.get('_pool_balance'):
                    try:
                        observation.personal(resp, uid, summary, batches, breakdown)
                    except (ValueError, TypeError, AttributeError, ArithmeticError, RecursionError):
                        pass
                previous = (dated(resourcesummary.expiring(summary, details, previous=True))
                            if isinstance(projection, dict) else None)
                return _personal_credit_result(float(sum(p.remain for p in summary)), dated(batches),
                                               projection, previous)

        # 部分上游仍在新版 URL 直接返回 Accounts。严格核验须在展示解析丢弃分组、
        # 冻结和原始精度之前完成，不能拿钳位或反推的余额去启停账号。
        if auth.get('_strict_credits'):
            return _verified_legacy_accounts(resp, items, auth)
        accounts = resourcesummary.legacy_accounts(items)
        if not _has_legacy_balances(accounts):
            credit_verification(auth, 'amount')
            return False, None, '无法确认积分包余额', []
        if observation := auth.get('_pool_balance'):
            # 旧版展示允许对负数钳位，调度只接受核实过的原始金额。到期日仍与账号页一致。
            precise = []
            try:
                verified, *_ = _verified_legacy_accounts(resp, items, auth, precise=precise)
                if verified:
                    observation.amounts(sum(precise), (
                        (row['_resolved_expiry'], amount) for row, amount in zip(accounts, precise, strict=True)
                        if amount and row['_resolved_expiry']))
            except (ValueError, TypeError, AttributeError, ArithmeticError, RecursionError):
                pass
        total = 0.0
        expiries: list[dict] = []
        previous_expiries: list[dict] = []
        for item in accounts:
            # 逐个套餐钳负值**再**累加，与上游同序（其 `if r < 0 { r = 0 }` 在
            # `remain += r` 之前）。顺序不能换：先求和再钳的话，一个 -100 的坏
            # 套餐会从合计里扣掉 100，而上游只把它当 0 —— 同一个账号我们显示的
            # 余额会比上游少，用户对不上账。
            remain = max(0.0, _package_remain(item))
            total += remain
            if not remain:
                continue
            created = _package_created(item)
            if (at := item['_resolved_expiry']) is not None:
                expiries.append({'at': at, 'amount': remain, 'created': created})
            if (at := _package_expiry(item)) is not None:
                previous_expiries.append({'at': at, 'amount': remain, 'created': created})
        return _personal_credit_result(total, expiries, auth.get('_credit_projection'), previous_expiries)
    except Exception as exc:  # noqa: BLE001
        _credit_unverified(auth, resp, exc)
        return False, None, f'查询异常: {_credit_exception(exc)}', []



async def _fetch_enterprise_credits(
    realm: Realm, auth: dict, hdr: dict
) -> tuple[bool, int | float | None, str, list[dict]]:
    """企业账号额度查询（get-enterprise-user-usage）。

    返回与 fetch_credits 同结构：(ok, credits, message, expiries)。
    口径：上游 credit 是**已用**、limitNum 是**配额**，
    故 remain = limitNum - credit（与个人接口语义相反）。
    """
    path = '/v2/billing/meter/get-enterprise-user-usage'
    resp = None
    try:
        base = billing_base(realm)
        options = spendbalance.billing_options(auth, realm, base)
        options['follow_redirects'] = False
        async with _account_http_client(auth) as client:
            resp = await client.post(
                f'{base}{path}', json={}, headers=hdr, **options
            )
        if auth.get('_spend_check'):
            if isinstance(guard := auth['_spend_check'], spendguard.SpendGuard):
                guard.observe(resp)
        else:
            code, data = _credit_envelope(resp)
            if resp.status_code != 200 or code not in (0, 200) or not isinstance(data, dict):
                return False, None, _credit_failure(resp, code, auth, enterprise=True), []
        if auth.get('_spend_check') or auth.get('_strict_credits'):
            # 额度排队也必须核实组织、账号和周期，不能使用过期的企业额度。
            value = spendbalance.read_balance(resp, enterprise=True, uid=auth.get('uid'),
                                              enterprise_id=auth.get('enterprise_id'),
                                              verification=auth.get('_credit_verification'))
            return True, value, '查询成功（企业额度）', []
        remain, at = resourcesummary.enterprise_usage(
            resp, str(auth.get('uid') or ''), str(auth.get('enterprise_id') or ''))
        if remain is None:
            return True, None, '企业额度不限量', []

        if observation := auth.get('_pool_balance'):
            try:
                spendbalance.read_balance(resp, enterprise=True, uid=str(auth.get('uid') or ''),
                                          enterprise_id=str(auth.get('enterprise_id') or ''))
                observation.amounts(remain, [(at, remain)] if at and remain else [])
            except (ValueError, TypeError, AttributeError, ArithmeticError, RecursionError):
                pass
        credits = _credit_amount(float(remain))

        expiries: list[dict] = []
        if at is not None and remain > 0:
            expiries.append({'at': at, 'amount': credits})
        return True, credits, '查询成功（企业额度）', expiries
    except Exception as exc:  # noqa: BLE001
        _credit_unverified(auth, resp, exc)
        return False, None, f'企业额度查询异常: {_credit_exception(exc)}', []


async def fetch_models(
    auth: dict, *, include_generation: bool = False, notes: list[str] | None = None,
    on_failure: Callable[[int, str, int | None], None] | None = None,
    promotion_rules: dict | None = None,
    current: Callable[[], bool] | None = None,
) -> tuple[bool, list | str]:
    """拉取该账号可用的 CLI 模型（含显示名、上下文、最大输出、推理档位）。

    `include_generation=True` 时保留可识别的生图 / 视频生成模型，并带上
    `generation_kind`。默认仍只返回聊天模型，避免聊天模型选择器列出无法按
    chat 协议调用的条目；模型中心需要完整目录，因此会显式开启。

    `notes` 传了列表时，往里追加「没让整次取数失败、但结果不完整」的说明
    （目前只有一种：`/v3/config` 那一路没取到）。
    `on_failure` 供独立账号池立即记录任一路的拒绝或等待，即使另一路仍能返回模型。
    仅传归一化状态、拒绝原因枚举和校验后的秒数，绝不传原始响应。

    为什么要管理端自己拉、而不是用上游的 /v1/models：上游把腾讯返回的
    `name`（显示名）和 `reasoning.supportedEfforts`（推理档位）**丢掉了**，
    只暴露 id / context_length / max_output_tokens。要做「模型中心」这类
    带显示名与能力的展示，只能照上游约定直连腾讯接口（同一路径、同一信封）。

    **模型目录是两级取数**（照官方客户端，上游 2026-09-15 commit 0adc345 修的同
    一件事）：企业端点（国内 `/console/...`、国际 `/v2/...` → `/console/...`）**加上**
    `/v3/config`。只探测企业端点会丢掉 `/v3/config` 独有的模型——实测国际版少了
    `deepseek-v4.1-flash`、`gpt-6-astra`、`hy4-preview-f`、`kimi-k2.8-preview`
    四个（用户报的「国际版没有 DeepSeek」即此）。两路**并发**，任一路失败降级用
    另一路（都失败才算失败）。

    两域口径各自保留（上游两域各走各的解析）：
      - 国内版（上游 FetchModels）：企业端点按 agents 的 `cli` 列表过滤；
      - 国际版（上游 parseGlobalModelNames）：企业端点取 `data.models` **全量**，
        不看 agents——国际版模型目录不由国内版的 `cli` 白名单定义；
      - `/v3/config` 的对话可见口径与国内版企业端点相同（它**同样带 agents**，
        此前说它没有、按全量解析是错的）；但它的 `data.models` 是平台全量目录，
        生图 / 视频模型只在这里、且从不在 cli 菜单里，所以在菜单过滤**之前**单独
        留存（见 `_keep_generation_models`）。
      - `disabled` 的条目不收录，跳过无 id 的条目。

    合并口径与上游一致：`/v3/config` 条目为主（同 id 时字段以它为准），企业端点
    只补它没有的模型；输出顺序稳定（v3 在前、企业端点补充项在后）。

    官方默认视频模型取自同一份 `/v3/config` 的 `defaultVideoModel`，在对应条目上
    标 `is_default_video`（官方只在它确实是带完整能力的视频模型时才采用）。

    返回 (ok, models 或错误信息)。不含任何凭据。
    """
    access_token = str(auth.get('access_token') or '')
    if not access_token:
        return False, '该账号无有效 accessToken'
    realm = routable_realm(auth)
    if realm is None:
        return False, upstreamerrors.AUTH_MESSAGES['auth_realm_unavailable']
    uid = str(auth.get('uid') or '')
    enterprise_paths = (
        ['/v2/enterprises/personal/models', '/console/enterprises/personal/models']
        if realm == GLOBAL
        else ['/console/enterprises/personal/models']
    )

    denied = False

    async def _probe(paths: list[str], *,
                     force_cli_ua: bool = False) -> tuple[object | None, str]:
        """按候选路径顺序取第一个成功响应，返回 (data, 错误说明)。"""
        nonlocal denied
        last_code = -1
        headers = _hdr(realm, access_token, uid)
        if force_cli_ua:
            # /v3/config 的 UA 门禁只放行三段式 CLI UA；默认桌面单段会被 400。
            headers['User-Agent'] = cli_ua(realm)
        try:
            async with _account_http_client(auth) as client:
                for index, path in enumerate(paths):
                    if index and denied:
                        break
                    # 两路并发和备用路径之间，账号可能已被停用、重登或改绑线路。
                    if routable_realm(auth) != realm or (current and not current()):
                        denied = True
                        return None, '账号或线路已变更'
                    resp = await client.get(
                        f'{chat_base(realm)}{path}',
                        headers=headers, follow_redirects=False,
                    )
                    code, body = _envelope(resp)
                    last_code = code
                    if code == 0 and isinstance(body, (dict, list)):
                        return body, ''
                    if refusal := _dispatch_rejection(resp):
                        # 两个主接口并发，保留另一路已取得的目录；拒绝后不再尝试备用路径。
                        denied = True
                        status, business, signal, wait = refusal
                        if business in upstreamerrors.REQUEST_MESSAGES:
                            if on_failure:
                                on_failure(status, business, None)
                            return None, upstreamerrors.REQUEST_MESSAGES[business]
                        if not signal and business in ('11128', '11-128', '11158'):
                            signal = 'request_rejected'
                        if not signal and business == '6020':
                            signal = 'upstream_queue'
                        if on_failure:
                            on_failure(status, signal, wait)
                        return None, upstreamerrors.AUTH_MESSAGES.get(signal, f'code={business}')
            return None, f'code={last_code}'
        except (httpx.ReadError, httpx.RemoteProtocolError):
            # 读到一半的响应无法判定账号状态，不能自动换号重发。
            denied = True
            if on_failure:
                on_failure(502, 'auth_gateway_unavailable', None)
            return None, upstreamerrors.AUTH_MESSAGES['auth_gateway_unavailable']
        except Exception as exc:  # noqa: BLE001
            return None, f'异常: {err_text(exc)}'

    # 两路并发：串行会把模型中心的等待时间翻倍，而两路互不依赖。
    ent_res, v3_res = await asyncio.gather(
        _probe(enterprise_paths),
        _probe([V3_CONFIG_PATH], force_cli_ua=True),
    )
    ent_data, ent_err = ent_res
    v3_data, v3_err = v3_res
    if ent_data is None and v3_data is None:
        return False, f'模型接口返回 {ent_err}（/v3/config 亦失败：{v3_err}）'
    if ent_data is None and notes is not None:
        notes.append('企业模型目录未取到，本次仅显示 /v3/config 的模型')
    if v3_data is None and ent_data is not None and notes is not None:
        # 两路只要有一路成功就算成功，但这种「成功」是残缺的：生图 / 视频模型只在
        # /v3/config 的全量目录里。不说一声，界面上的表现就是「没有生图 / 视频模型」，
        # 看不出其实是这一路没取到。
        notes.append(f'/v3/config 未取到（{v3_err}），本次只有企业端点的对话菜单，'
                     '生图 / 视频模型可能缺失')

    # 各自解析成「id → 条目」再合并。解析函数与 order 分离，是为了让合并
    # 能按「主路原序在前、补缺项在后」输出，而不是依赖字典的插入序。
    ent_items, ent_order = _parse_model_payload(
        ent_data, realm, include_generation=include_generation)
    v3_items, v3_order = _parse_model_payload(
        v3_data, realm, include_generation=include_generation)
    if not ent_items and not v3_items:
        return False, '模型接口未返回任何可用模型'

    merged: dict[str, dict] = {}
    order: list[str] = []
    for items, ids in ((v3_items, v3_order), (ent_items, ent_order)):
        for mid in ids:
            if mid in merged:
                continue
            merged[mid] = items[mid]
            order.append(mid)
    for mid, item in merged.items():
        item.update(_image_capability(ent_items.get(mid), v3_items.get(mid)))
    # 只读已有配置，不从活动声明创建模型，也不改变原始积分价格。
    from . import modelpromotions
    rules = modelpromotions.for_catalog(v3_data, merged)
    if promotion_rules is not None:
        # 缓存使用者按展示时间判断区间，避免五分钟 TTL 跨过活动起止。
        promotion_rules.update(rules)
    else:
        now = time.time()
        for mid, offers in rules.items():
            merged[mid].update(modelpromotions.active(offers, now))
    default_video = (str(v3_data.get('defaultVideoModel') or '').strip()
                     if isinstance(v3_data, dict) else '')
    official_default = merged.get(default_video)
    if (default_video and include_generation
            and official_default is not None
            and official_default.get('generation_kind') == 'video'
            and official_default.get('video_capability')):
        official_default['is_default_video'] = True
    out = [merged[i] for i in order]
    if not out:
        return False, '模型接口未返回任何可用模型'
    return True, out


def _image_capability(enterprise: dict | None, config_v3: dict | None) -> dict:
    """Platform image-input declarations, not native model multimodality.

    Contradictory official declarations are unknown, never silently overridden.
    Missing/malformed values remain unknown rather than becoming False or True.
    """
    sources = {}
    for label, item in (('enterprise_models', enterprise), ('v3_config', config_v3)):
        if item is not None:
            value = item.get('supports_images')
            sources[label] = value if type(value) is bool else None
    known = {v for v in sources.values() if type(v) is bool}
    conflict = len(known) > 1
    return {
        'supports_images': next(iter(known)) if len(known) == 1 else None,
        'image_input_conflict': conflict,
        'image_input_sources': sources,
    }


def _parse_model_payload(
    data: object, realm: Realm, *, include_generation: bool = False,
) -> tuple[dict[str, dict], list[str]]:
    """把一路响应解析成「id → 条目」与输出顺序。

    容忍两种形态：对象列表（常规）与字符串数组（窄表，只有模型名）。
    国内版的企业端点按 agents 的 `cli` 列表过滤；国际版与 /v3 全量。
    """
    # 窄表形态：data 直接是模型名字符串数组（上游 parseGlobalModelNames 兼容）。
    if isinstance(data, list):
        items: dict[str, dict] = {}
        order: list[str] = []
        for raw in data:
            mid = str(raw).strip()
            if mid and mid not in items:
                items[mid] = {'id': mid}
                order.append(mid)
        return items, order

    if not isinstance(data, dict):
        return {}, []

    raw_models = data.get('models') if isinstance(data.get('models'), list) else []
    agents = data.get('agents') if isinstance(data.get('agents'), list) else []

    # 国内版才用 agents 的 `cli` 白名单；国际版取全量。窄表的 v3 响应没有 agents，
    # 自然走全量。
    cli_ids: list[str] = []
    if realm != GLOBAL:
        for ag in agents:
            if isinstance(ag, dict) and ag.get('name') == 'cli':
                ids = ag.get('models')
                if isinstance(ids, list):
                    cli_ids = [str(x) for x in ids if x]
                break

    info: dict[str, dict] = {}
    for m in raw_models:
        entry = _model_entry(m, realm)
        if entry is not None:
            info[entry['id']] = entry

    # 国内版：cli 列表为空时退回全部未禁用模型（上游此时直接报错，但管理端只是
    # 展示，给个可用列表比整页空白更有用，来源会在 UI 上如实标注）。
    # 国际版与 /v3：未取 cli_ids（空）→ 天然走全量。
    ids = cli_ids or list(info.keys())
    items = {}
    order = []
    for i in ids:
        item = info.get(i)
        if not item or item['disabled']:
            continue
        # 内部标记一律去掉（无论是否命中过滤）——否则它会随 API 响应漏到前端。
        # 模型中心需要完整目录：命中非聊天规则、但能确认是生图 / 视频生成时保留；
        # 嵌入、补全、代码专用等真正不能按本网关媒体端点调用的条目仍然剔除。
        if item.pop('_non_chat', False):
            if not (include_generation and item.get('generation_kind')):
                continue
        items[i] = item
        order.append(i)
    if include_generation:
        _keep_generation_models(info, items, order, data, realm)
    return items, order


def _model_entry(m: dict, realm: Realm) -> dict | None:
    """把腾讯模型对象解析成管理端统一的条目；没有 id 时返回 None。"""
    if not isinstance(m, dict) or not isinstance(m.get('id'), str) or not m['id'].strip():
        return None

    def text_field(value: object) -> str:
        # 目录里的对象和列表不可直接字符串化后交给 API 调用方。
        return str(value).strip() if type(value) in (str, int, float) else ''

    def token_limit(value: object) -> int:
        if type(value) in (int, str) or isinstance(value, float) and value.is_integer():
            n = _as_int(value)
            if 0 < n < 2**53:
                return n
        return 0

    reasoning = m.get('reasoning') if isinstance(m.get('reasoning'), dict) else {}
    efforts = reasoning.get('supportedEfforts')
    mid = m['id'].strip()
    output_tokens = token_limit(m.get('maxOutputTokens'))
    tags = [t for t in m['tags'] if isinstance(t, str) and t] if isinstance(m.get('tags'), list) else []
    return {
        'id': mid,
        'name': text_field(m.get('name')),
        'context_length': token_limit(m.get('maxInputTokens')),
        'max_output_tokens': output_tokens,
        'disabled': bool(m.get('disabled')),
        'efforts': ([x.strip() for x in efforts if isinstance(x, str) and x.strip()]
                    if isinstance(efforts, list) else []),
        # 推理默认档位（上游 2026-09-14 起解析并用于 thinking 决策）。
        # 空 = 上游未声明，此时上游会回退到自己的硬编码默认。
        'default_effort': text_field(reasoning.get('defaultEffort')),
        # 官方平台图片输入声明；不代表模型原生多模态能力。
        'supports_images': m.get('supportsImages') if type(m.get('supportsImages')) is bool else None,
        # ── 以下为上游 2026-09-15 补齐的模型目录字段（我们直连腾讯，本就能取到）──
        # 说明：字段名照上游 dynModelEntry 的 JSON 标签（descriptionZh / credits /
        # tags / vendor …），那是它从同一接口解析出来的实测结果，不是猜的。
        'description': text_field(m.get('descriptionZh')),
        # 积分倍率原文（如 "x0.05"）：同一个 prompt 在不同模型上的扣费倍率，
        # 用户据此挑更省的模型。仅展示，不参与选号（与上游口径一致）。
        'credits': text_field(m.get('credits')),
        'vendor': text_field(m.get('vendor')),
        'tags': tags,
        'is_default': m.get('isDefault') is True,
        # 目录没有声明时保留未知。显式 false 才能否决历史推理档位的能力推断。
        'supports_reasoning': m.get('supportsReasoning') if type(m.get('supportsReasoning')) is bool else None,
        'supports_tool_call': m.get('supportsToolCall') if type(m.get('supportsToolCall')) is bool else None,
        'only_reasoning': m.get('onlyReasoning') is True,
        # 推理摘要模式（如 "auto"）；与 supportedEfforts 不同源
        'reasoning_summary': text_field(reasoning.get('summary')),
        'generation_kind': generation_kind_of(mid, tags),
        # 视频模型能力（官方 videoGeneration）：分辨率 / 秒数 / 宽高比 / 音频模式等。
        'video_capability': video_capability_of(m),
        # 非对话过滤（nes- / 输出≤256 / text-to-image）：**国内版全域**适用
        # （上游在 CN 的 console 与 v3 两路都做）。国际版不做——那套规则源自
        # 国内版 harness，套到国际版会重犯「用国内版口径裁剪国际版」的错误。
        '_non_chat': realm != GLOBAL and _non_chat_model(mid, output_tokens, tags),
    }


def _keep_generation_models(info: dict[str, dict], items: dict[str, dict],
                            order: list[str], data: object, realm: Realm) -> None:
    """把被「可见性」挡在清单外的生图 / 视频模型补回目录。

    对话清单的可见性与媒体模型是两回事：`/v3/config` 的 `data.models` 是平台
    **全量**目录，客户端菜单（`agents[cli].models`）只是其中一个子集，而生图 /
    视频模型从不出现在对话菜单里。按菜单过滤之后再去找它们，必然一条不剩——
    2026-11-28 的官方客户端抓包即此：58 个模型里有 4 个媒体模型，cli 菜单 17 个
    全是聊天模型。上游网关也是在过滤**之前**把这批模型另外留存的。

    另有一处容易漏：优惠数组 `modelPromotions` 里会内嵌只有 id/name/tags 的
    模型定义，上游把部分出图模型只放在那里（上游实测国际版 `hy-image-3.5`），
    `data.models` 里没有。只补媒体生成类，其它形态没有实测样本，不猜。
    """
    for mid, item in info.items():
        if mid in items or item['disabled']:
            continue
        item.pop('_non_chat', None)
        if item.get('generation_kind'):
            items[mid] = item
            order.append(mid)
    promotions = data.get('modelPromotions') if isinstance(data, dict) else None
    for promo in promotions if isinstance(promotions, list) else []:
        # 有目标模型列表的是活动本身，活动名和标签不能作为新的媒体模型。
        if isinstance(promo, dict) and 'modelIds' in promo:
            continue
        entry = _model_entry(promo, realm)
        if entry is None or entry['id'] in items or entry['disabled']:
            continue
        entry.pop('_non_chat', None)
        if not entry['generation_kind']:
            continue
        items[entry['id']] = entry
        order.append(entry['id'])


# 非对话模型的 tag 白名单（剔除）。除上游已有的 `text-to-image`，这里补上
# **视频 / 音频**这类「产出不是文本」的模型（issue #461）。
#
# 为什么必须剔：模型中心是给人**挑模型**的地方，而本网关只转发 chat 协议。
# 列出 `kling-video-v3` 这种视频模型，用户选它 → 调用必然失败，且失败信息
# 讲的是「模型不支持」，用户很难判断是网关的问题还是模型本身不能这么用。
# 这与 `text-to-image` 是同一类问题，只是当初只想到图片。
_NON_CHAT_TAGS = frozenset({
    'text-to-image',
    'text-to-video',
    'image-to-video',
    'image-to-image',
    'text-to-speech',
    'text-to-audio',
    'video-generation',
    'audio-generation',
    # 保留字，防上游将来用更宽的名字
    'video',
    'audio',
})

# id 里出现这些**完整片段**即视为非对话模型。
#
# 刻意收得紧一点：只要裸的 `video` 会把「视频理解」这类**多模态对话**模型也剔掉
# （它们能读视频、但产出仍是文本，是能用的）。所以只认「生成类」的组合形态。
_NON_CHAT_ID_MARKERS = (
    '-video-',          # kling-video-v3 / minimax-video-h3 这类
    'video-gen',
    '-tts', 'tts-',
    'text-to-image', 'image-to-video', 'image-to-image',
    '-audio-gen', 'audio-gen-',
)
# 以这些**结尾**的也剔：`hunyuan-video` 这种没有后缀版本号，上面那组片段匹配不到。
# 单独一组而不是塞进上面，是因为「结尾」比「片段」更强——`xxx-video` 一定是视频
# 模型，而 `video-xxx` 可能是视频理解。
_NON_CHAT_ID_SUFFIXES = ('-video', '-tts', '-audio')


# 明确是**多模态对话**的 id 片段：能读图/视频/音频，但产出仍是文本，是可用的。
# 先于 `_NON_CHAT_ID_MARKERS` 判定 —— 否则 `xxx-video-understanding` 这种会被
# 视频规则误伤。宁可漏剔一个，也别剔掉用户能用的模型。
_CHAT_MULTIMODAL_MARKERS = ('understanding', '-vl', 'vl-', 'vision', 'multimodal', 'omni')

_GENERATION_TAG_KINDS = {
    'text-to-image': 'image',
    'image-to-image': 'image',
    'image-generation': 'image',
    'text-to-video': 'video',
    'image-to-video': 'video',
    'video-generation': 'video',
}


def generation_kind_of(mid: str, tags: list | tuple) -> str:
    """识别生图 / 视频生成模型，返回 ``image`` / ``video`` / 空串。

    优先使用上游目录标签；标签缺失时只认明确的生成类命名，避免把
    ``qwen-image-understanding`` 这类能读图但输出文字的聊天模型误归类。
    """
    for raw in tags or ():
        kind = _GENERATION_TAG_KINDS.get(str(raw).strip().lower())
        if kind:
            return kind
    low = (mid or '').strip().lower()
    if (any(marker in low for marker in (
            'text-to-video', 'image-to-video', 'video-generation', 'video-gen', '-video-'))
            or low.endswith('-video')):
        return 'video'
    if any(marker in low for marker in (
            'text-to-image', 'image-to-image', 'image-generation', 'image-gen',
            'hunyuan-image', 'hy-image')):
        return 'image'
    return ''


# ── 视频模型能力（官方客户端的 models[].videoGeneration）──────────────────────
#
# 官方客户端的生视频参数**不是硬编码**：它读模型元数据里的 `videoGeneration`
# 对象（来自 GET /v3/config），能力齐全就严格校验（不在可选值里直接报错），
# 不齐全才降级到硬编码兜底（720P/1080P、16:9/9:16/1:1、5 秒）。
#
# 我们直连腾讯接口时拿到的模型对象里本来就有这个字段，此前没解析 —— 所以生视频台
# 的分辨率/时长/宽高比只能靠猜。这里按官方字段名原样解析下来，`complete` 复刻官方
# 的 `hasCompleteVideoGeneration`：它决定前端走「严格按模型」还是「兜底」。

_VIDEO_CAP_LIST_STR = ('resolutions', 'aspectRatios')
_VIDEO_CAP_LIST_INT = ('supportedSeconds',)
_VIDEO_CAP_STR = ('defaultResolution', 'defaultAspectRatio', 'audioMode')
_VIDEO_CAP_INT = ('minSeconds', 'maxSeconds', 'defaultSeconds', 'maxPromptLength',
                  'maxReferenceVideos', 'maxReferenceImages', 'maxReferenceAudios',
                  'maxReferenceMaterials')
_VIDEO_CAP_BOOL = ('allowMixedReferenceMaterials', 'defaultEnableAudio', 'supportsFirstFrame',
                   'supportsFirstLastFrame', 'lastFrameRequiresFirstFrame',
                   'framesExclusiveWithReferenceMaterials', 'referenceAudioRequiresVisualMaterial')
_VIDEO_CAP_REQUIRED = ('maxReferenceVideos', 'maxReferenceImages', 'maxReferenceAudios',
                       'maxReferenceMaterials', 'allowMixedReferenceMaterials',
                       'defaultEnableAudio', 'supportsFirstFrame', 'supportsFirstLastFrame',
                       'lastFrameRequiresFirstFrame', 'framesExclusiveWithReferenceMaterials',
                       'referenceAudioRequiresVisualMaterial')


def _video_capability_complete(cap: dict) -> bool:
    """能力是否齐全（复刻官方 hasCompleteVideoGeneration）。"""
    resolutions = cap.get('resolutions') or []
    default_resolution = cap.get('defaultResolution')
    if not resolutions or not default_resolution or default_resolution not in resolutions:
        return False
    supported = cap.get('supportedSeconds') or []
    has_range = 'minSeconds' in cap and 'maxSeconds' in cap
    if not supported and not has_range:
        return False
    default_seconds = cap.get('defaultSeconds')
    if default_seconds is None:
        return False
    if supported:
        if default_seconds not in supported:
            return False
    elif not (cap['minSeconds'] <= default_seconds <= cap['maxSeconds']):
        return False
    ratios = cap.get('aspectRatios') or []
    default_ratio = cap.get('defaultAspectRatio')
    if not ratios or not default_ratio or default_ratio not in ratios:
        return False
    if not cap.get('maxPromptLength'):
        return False
    if not cap.get('audioMode'):
        return False
    return all(key in cap for key in _VIDEO_CAP_REQUIRED)


def video_capability_of(model: object) -> dict | None:
    """解析模型对象里的 `videoGeneration`；没有或不是对象时返回 None。

    字段名与官方保持一致（前端按同一套名字用），`complete` 是我们额外算的
    「能力是否齐全」标记。未声明的字段一律不补 —— 缺失与 false 必须分开，
    否则前端会把「上游没说」当成「不支持」。
    """
    if not isinstance(model, dict):
        return None
    raw = model.get('videoGeneration')
    if not isinstance(raw, dict) or not raw:
        return None
    cap: dict = {}
    for key in _VIDEO_CAP_LIST_STR:
        value = raw.get(key)
        if isinstance(value, list):
            items = [str(x).strip() for x in value if str(x).strip()]
            if items:
                cap[key] = items
    for key in _VIDEO_CAP_LIST_INT:
        value = raw.get(key)
        if isinstance(value, list):
            items = [_as_int(x) for x in value if isinstance(x, (int, float)) and not isinstance(x, bool)]
            items = [x for x in items if x > 0]
            if items:
                cap[key] = items
    for key in _VIDEO_CAP_STR:
        value = str(raw.get(key) or '').strip()
        if value:
            cap[key] = value
    for key in _VIDEO_CAP_INT:
        value = raw.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            cap[key] = int(value)
    for key in _VIDEO_CAP_BOOL:
        if type(raw.get(key)) is bool:
            cap[key] = raw[key]
    if not cap:
        return None
    cap['complete'] = _video_capability_complete(cap)
    return cap


def _non_chat_model(mid: str, max_output_tokens: int, tags: list) -> bool:
    """是否非对话模型（应从可选列表里剔除）。

    镜像上游 nonChatModel（2026-09-14 新增，来源 harness buddy.ts:547-555），
    并在其上补了视频/音频（issue #461）：
      * id 前缀 `nes-` / `completion-` / `codewise-`：嵌入 / 补全 / 代码专用，
        选了会报 `code=11102`；
      * `maxOutputTokens <= 256`：输出上限过小，属 tiny 非对话模型；
      * tags 命中 `_NON_CHAT_TAGS`（图片 / 视频 / 音频生成）；
      * id 里带生成类片段（视频模型的命名没有统一前缀，见上）。

    为什么要跟：模型中心是给用户**挑模型**的地方，列出选不了的东西
    等于制造一次必然失败的尝试。

    ⚠️ 只在国内版生效（调用方按 `realm != GLOBAL` 判定）：那套规则源自国内版
    harness，套到国际版会重犯「用国内版口径裁剪国际版」的错误。
    """
    low = (mid or '').strip().lower()
    if low.startswith(('nes-', 'completion-', 'codewise-')):
        return True
    if 0 < max_output_tokens <= 256:
        return True
    if any(str(t).strip().lower() in _NON_CHAT_TAGS for t in tags):
        return True
    # 多模态**对话**优先放行：它们读视频/图片但产出文本，剔掉就是误伤
    if any(marker in low for marker in _CHAT_MULTIMODAL_MARKERS):
        return False
    if any(low.endswith(suffix) for suffix in _NON_CHAT_ID_SUFFIXES):
        return True
    return any(marker in low for marker in _NON_CHAT_ID_MARKERS)


def _as_int(v: object) -> int:
    try:
        return int(v)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _num(item: dict, key: str) -> float:
    """取数值字段，非数值（含 null / 布尔 / 字符串）一律按 0。"""
    v = item.get(key)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return 0.0
    return float(v)


def _credit_amount(value: float) -> int | float:
    """账号之间也会合计。传递账单精度，避免单笔 0.006 在汇总前变成 0.01。"""
    return int(value) if float(value).is_integer() else value


def _personal_credit_result(total: float, expiries: list[dict], projection: dict | None = None,
                            previous: list[dict] | None = None) -> tuple[bool, int | float, str, list[dict]]:
    expiries.sort(key=lambda e: e['at'])
    for entry in expiries:
        entry['amount'] = _credit_amount(entry['amount'])
    if isinstance(projection, dict) and previous is not None:
        previous.sort(key=lambda e: e['at'])
        # 用 v2.19.0 单批金额的舍入规则与升级前的流水基线比较。
        if len(previous) == 1:
            amount = previous[0]['amount']
            previous[0]['amount'] = round(amount, 2) or amount
        if previous != expiries:
            projection['previous'] = previous
    return True, _credit_amount(total), '查询成功', expiries


def _has_legacy_balances(accounts: list) -> bool:
    for item in accounts:
        value = item.get('CycleCapacityRemain' if _num(item, 'CycleCapacitySize') > 0 else 'CapacityRemain')
        if type(value) not in (int, float) or not math.isfinite(value):
            return False
    return True


def _verified_legacy_accounts(
    response: httpx.Response, items: list, auth: dict, *, precise: list | None = None,
) -> tuple[bool, int | float | None, str, list[dict]]:
    """旧 Accounts 没有新版套餐与来源的对应关系，只接受能独立核实的通用余额。"""
    from decimal import Decimal

    def failed(reason: str):
        credit_verification(auth, reason)
        return False, None, '无法确认积分包余额', []

    def amount(row: dict, key: str, aliases: tuple[str, ...] = ()) -> Decimal | None:
        # 旧协议只接受 JSON 数值。沿用账单金额上下限及小数精度，核对前不转浮点。
        if isinstance(row.get(key), str):
            raise ValueError('旧账单金额类型异常')
        value = resourcesummary._amount(row, key)
        # 精确字段可以是十进制文本。它与普通金额、同一周期的别名必须一致。
        for name in aliases or (key + 'precise',):
            if name in row and resourcesummary._amount(row, name) != value:
                raise ValueError('旧账单余额与精确金额不一致')
        return value

    def frozen(source: dict) -> bool:
        # 旧字段没有约定冻结额是否已扣除，不能照搬新版 Packages 的推算规则。
        return any(type(value) not in (int, Decimal) or value != 0
                   for key, value in source.items() if 'frozen' in key)

    # rows 已校验过各层归属和分页。还要检查同一响应各层的分组及总额，
    # 避免带专属额度的清单被降级成普通 Accounts 使用。
    envelope = response.json(parse_float=Decimal)
    totals = []
    while isinstance(envelope, dict):
        page = {key.lower(): value for key, value in envelope.items()}
        if page.get('creditgroups', []) != [] or 'kind' in page:
            return failed('group_mismatch')
        if frozen(page):
            return failed('amount')
        if 'totalcredits' in page:
            totals.append(page)
        envelope = page.get('data', page.get('response'))

    total = Decimal(0)
    seen = set()
    deadlines, expiries = [], []
    found = False
    try:
        for item in items:
            row, period, units = resourcesummary._package_fields(item)
            if units and units <= {'point', 'points'}:
                continue
            if units - {'', 'credit', 'credits'}:
                return failed('schema')
            if 'packagecode' in row:
                code = row['packagecode']
                if not isinstance(code, str) or not code.strip() or code.strip().casefold() in seen:
                    return failed('schema')
                seen.add(code.strip().casefold())
            periods = row.get('sliceperiodusagedetails', [])
            if not isinstance(periods, list) or len(periods) > 1:
                return failed('incomplete')
            ends = []
            for source in (row, period):
                if 'kind' in source or source.get('creditgroups', []) != []:
                    return failed('group_mismatch')
                if frozen(source):
                    return failed('amount')
                for key in ('cycleendtime', 'deductionendtime', 'expiredtime'):
                    if key not in source:
                        continue
                    raw = source[key]
                    if type(raw) not in (str, int):
                        return failed('incomplete')
                    if raw in ('', '0', 0):
                        continue
                    at = resourcesummary._timestamp(raw, strict=True)
                    if not at or at <= time.time():
                        return failed('incomplete')
                    ends.append(at)

            size = amount(row, 'cyclecapacitysize', resourcesummary._CYCLE_SIZE)
            cycle_remain = amount(row, 'cyclecapacityremain', resourcesummary._CYCLE_REMAIN)
            cycle_used = amount(row, 'cyclecapacityused', resourcesummary._CYCLE_USED)
            for names, expected in ((resourcesummary._CYCLE_SIZE, size),
                                    (resourcesummary._CYCLE_REMAIN, cycle_remain),
                                    (resourcesummary._CYCLE_USED, cycle_used)):
                if any(k in period and resourcesummary._amount(period, k) != expected for k in names):
                    return failed('amount')
            if size:
                remain, used = cycle_remain, cycle_used
            else:
                if cycle_remain or cycle_used:
                    return failed('amount')
                size = amount(row, 'capacitysize')
                remain = amount(row, 'capacityremain')
                used = amount(row, 'capacityused')
            # 兼容仅给 CapacityRemain 或省略 Used 的旧清单；回显时必须守恒。
            if remain is None or (size is not None and (
                    remain > size or (used is not None and used + remain != size))):
                return failed('amount')
            found = True
            total += remain
            if precise is not None:
                precise.append(remain)
            if ends:
                end = min(ends)
                deadlines.append(end)
                if remain:
                    created = _package_created({'CreateTime': row.get('createtime')})
                    expiries.append({'at': end, 'amount': float(remain), 'created': created})
        if not found or total > resourcesummary._LIMIT or any(
                resourcesummary._amount(page, 'totalcredits') != total for page in totals):
            return failed('amount')
    except (ValueError, ArithmeticError):
        return failed('amount')
    state = auth.get('_credit_verification')
    if deadlines and isinstance(state, dict) and state is not auth:
        state['valid_until'] = min(deadlines)
    return _personal_credit_result(float(total), expiries)


def _package_remain(item: dict) -> float:
    """单个套餐的剩余额度，口径与上游 packageRemainUsed 逐条对齐。

    两段：有周期额度（CycleCapacitySize>0）时只看 Cycle 三字段，且把 remain 钳进
    [0, size]、再用 used 反修正一次；没有周期额度时回退 Capacity 三字段。

    钳位不是洁癖：腾讯偶发 `CycleCapacityRemain > CycleCapacitySize` 的脏数据，
    只钳负值会**高估**余额（上游为此把双份逻辑合并到了这一个函数）。
    """
    size = _num(item, 'CycleCapacitySize')
    if size > 0:
        remain = min(max(_num(item, 'CycleCapacityRemain'), 0.0), size)
        used = size - remain
        cycle_used = _num(item, 'CycleCapacityUsed')
        if cycle_used > used:
            used = cycle_used
            if size >= used:
                remain = size - used
        return remain
    return _num(item, 'CapacityRemain')


# 套餐到期时刻：布局与时区都取上游同款（packageEndLayout / softRateResetLoc）。
# 腾讯给的是 **UTC+8 墙钟**，与容器时区无关——必须显式带 +08:00 解析；若按本机
# 时区解析（mktime / fromtimestamp），西半球或 UTC 容器上算出的到期时刻会整体
# 偏移数小时，倒计时跟着错。上游用 time.ParseInLocation(layout, s, UTC+8)，
# 这里等价。
_PACKAGE_END_LAYOUT = '%Y-%m-%d %H:%M:%S'
_PACKAGE_END_TZ = timezone(timedelta(hours=8))


def _package_created(item: dict) -> int:
    """套餐到账时刻（epoch 秒）。上游 CreateTime 是毫秒时间戳。

    缺失/非法/非正数返回 0，调用方据此回退「采集时刻」——不能拿 0 当 1970 年。
    """
    raw = item.get('CreateTime')
    if raw is None:
        return 0
    try:
        ms = int(raw)
    except (TypeError, ValueError):
        return 0
    return ms // 1000 if ms > 0 else 0


def _package_expiry(item: dict) -> int | None:
    """仅按 v2.19.0 的 Accounts 解析规则重建流水基线，展示日期由 resourcesummary 解析。"""
    raw = item.get('CycleEndTime')
    if isinstance(raw, str) and raw.strip():
        try:
            naive = datetime.strptime(raw.strip(), _PACKAGE_END_LAYOUT)
            stamp = int(naive.replace(tzinfo=_PACKAGE_END_TZ).timestamp())
            if 0 < stamp < 253402214400:
                return stamp
        except (ValueError, OverflowError, OSError):
            pass
    return item.get('_expiry_fallback')


DEFAULT_PROBE_MODEL = 'glm-5.2'
_PROBE_MAX_BYTES = 1 << 20
_PROBE_TAIL_SECONDS = 0.25


async def _probe_payloads(chunks):
    """探测只请求一个 token。读取有界的完整 JSON 或 SSE 事件，忽略注释和其它字段。"""
    buffer = bytearray()
    events = streamdecode.SSEEvents(_PROBE_MAX_BYTES)
    offset = 0
    first = True
    document = False
    async for chunk in chunks:
        if len(buffer) + len(chunk) > _PROBE_MAX_BYTES:
            raise OverflowError('探测响应格式异常')
        scan = len(buffer)
        buffer.extend(chunk)
        if document:
            continue
        while (end := buffer.find(b'\n', scan)) >= 0:
            line = buffer[offset:end].strip()
            offset = scan = end + 1
            if first and line:
                first = False
                if line.startswith(b'{'):
                    # 不能把缩进 JSON 中某一行或 data 字段的内容当成独立的错误。
                    document = True
                    break
            if parsed := events.line(line.decode('utf-8', errors='replace')):
                yield parsed
            if events.done:
                yield None, '[DONE]'
                return
    tail = buffer[offset:].strip()
    if document or (first and tail.startswith(b'{')):
        try:
            event = json.loads(buffer)
        except (ValueError, RecursionError):
            return
        if isinstance(event, dict):
            yield event, buffer.decode('utf-8', errors='replace')
    elif parsed := events.line(tail.decode('utf-8', errors='replace')):
        yield parsed


async def _probe_stream(resp, model: str, started: float, wait_info: dict | None) -> tuple[bool, str]:
    """首个正文之后短暂读取终态，防止紧随其后的拒绝被首字覆盖。"""
    result = None
    deadline = asyncio.timeout(30)
    try:
        async with deadline:
            async for event, payload in _probe_payloads(resp.aiter_bytes()):
                if event is None:
                    return result or (False, '上游流已结束，但未返回有效模型输出')
                choices = event.get('choices')
                if upstreamerrors.chat_failure(event):
                    return False, _probe_failure(200, payload, getattr(resp, 'headers', None), wait_info=wait_info)
                if result or not isinstance(choices, list):
                    continue
                for choice in choices:
                    if not isinstance(choice, dict):
                        continue
                    delta = choice.get('delta') or choice.get('message') or {}
                    content = isinstance(delta, dict) and any(
                        delta.get(k) for k in ('content', 'reasoning_content', 'tool_calls'))
                    if content or choice.get('finish_reason') in ('stop', 'length', 'tool_calls'):
                        elapsed = int((time.time() - started) * 1000)
                        result = True, f'连通正常（{model}，{elapsed}ms）'
                        deadline.reschedule(asyncio.get_running_loop().time() + _PROBE_TAIL_SECONDS)
                        break
    except TimeoutError:
        if not deadline.expired():
            raise
        if not result:
            return False, '探测超时，未返回有效模型输出'
    except OverflowError:
        return False, '探测响应格式异常'
    return result or (False, '上游未返回有效模型输出')




async def probe_account(auth: dict, model: str = DEFAULT_PROBE_MODEL, *,
                        wait_info: dict | None = None) -> tuple[bool, str]:
    """以最小**流式**对话请求探测账号可用性。

    必须用流式：上游强制要求 stream=true，非流式会返回
    code=11101「Non-stream chat request is currently not supported」
    （见 workbuddy2api payload.go 中强制 obj["stream"]=true 的处理）。
    探测只请求一个 token，读到有效输出后短暂检查有无紧随的错误帧。

    请求头复刻上游 ChatHeaders：缺失字段用 X-No-* 约定。
    国内版带 X-Enterprise-Id / X-Domain（有值则带、否则 X-No-*）；
    国际版按上游 injectGlobalChatHeaders 固定 `X-No-Enterprise-Id: 1` +
    `X-Domain: www.workbuddy.ai`，且 chat 路径以 /console 优先、404 回落 /v2。
    """
    import time as _time

    access_token = str(auth.get('access_token') or '')
    if not access_token:
        return False, '该账号无有效 accessToken'

    realm = routable_realm(auth)
    if realm is None:
        return False, upstreamerrors.AUTH_MESSAGES['auth_realm_unavailable']
    uid = str(auth.get('uid') or '')
    enterprise_id = str(auth.get('enterprise_id') or '')
    domain = str(auth.get('domain') or '')
    base = chat_base(realm)

    headers = _hdr(realm, access_token, uid)
    # chat 是流式路径：Accept 覆盖为流式形态（对齐上游 D6 —— 非流式默认收紧为
    # application/json，只有 chat 才声明 text/event-stream）
    headers['Accept'] = 'application/json, text/event-stream'
    headers['X-User-Id' if uid else 'X-No-User-Id'] = uid or '1'
    if realm == GLOBAL:
        # 镜像上游：国际版声明「个人账号无企业 ID」并断言国际域
        headers['X-No-Enterprise-Id'] = '1'
        headers['X-Domain'] = 'www.workbuddy.ai'
    else:
        headers['X-Enterprise-Id' if enterprise_id else 'X-No-Enterprise-Id'] = enterprise_id or '1'
        headers['X-Domain' if domain else 'X-No-Department-Info'] = domain or '1'
    headers['X-Product'] = 'SaaS'
    # 用量归属头：默认伪造官方桌面端指纹（X-Agent-Purpose + X-IDE-* 四头），
    # 与上游 2026-09-14 起的 injectAttribution 默认值一致——此前只有
    # X-Product=SaaS，在官网用量归因里是显眼的「网关特征」。
    headers.update(attribution_headers())
    # 设备风控头：上游 chat 域同样注入（ChatHeaders → injectDeviceToken）。
    # 三级回退 auth 每号 > config 全局 > 文件；取不到就不发（与上游一致）。
    _dt = device_token_for(auth)
    if _dt:
        headers['X-Device-Token'] = _dt
    # 会话头族（issue #193）：上游 2026-10-16 起对**部分账号**灰度启用渠道校验，
    # 缺 X-Conversation-ID 即判 11-128「conversation id missing」—— 被灰度到的账号在
    # 探测里必红（真实对话走网关，同一族头由上游补）。这里补齐官方客户端那几支；
    # 四个 ID 各有语义（会话 / 轮 / 消息 / 根），不要图省事复用成同一个值。
    headers.update({
        'X-Conversation-ID': uuid.uuid4().hex,
        'X-Conversation-Request-ID': uuid.uuid4().hex,
        'X-Conversation-Message-ID': uuid.uuid4().hex,
        'X-Root-Request-ID': uuid.uuid4().hex,
        'X-Trace-ID': uuid.uuid4().hex,
    })

    payload = {
        'model': model,
        # **首条必须是 system**：上游要求 messages[0].role == 'system'，否则返回
        # 11-128「first message is not system prompt」。
        #
        # 为什么以前不报错：过去 prompt.mode 缺省是 custom，上游会用自有提示词
        # 在头部插一条 system；改用缺省 passthrough（2026-09-14 起）后不再插入，
        # 客户端原样透传 —— 我们这条只带 user 的探测就被拒了。
        # 探测请求是我们自己造的（不是真实客户端），所以这里显式补上。
        'messages': [
            {'role': 'system', 'content': 'You are a helpful assistant.'},
            {'role': 'user', 'content': 'ping'},
        ],
        'max_tokens': 1,
        'stream': True,
    }

    started = _time.time()
    guard = spendguard.SpendGuard()
    # 仅端点确实不存在时使用兼容路径，已收到的拒绝或等待指令必须直接返回。
    try:
        paths = chat_paths(realm)
        # lane='probe'：测活是**用户正在等**的那一次请求，给它独立连接池，
        # 不被并发的批量任务（刷积分/签到）挤到 pool 超时（issue #161）。
        for idx, path in enumerate(paths):
            if not await guard.allows(auth, chat_model=model, chat_base=base):
                if guard.refusal:
                    status, code, signal, wait = guard.refusal
                    if signal:
                        return False, _probe_auth_message(signal)
                    return False, _probe_failure(status, json.dumps({'code': code}),
                                                 {'retry-after': str(wait)} if wait else None)
                return False, spendguard.PROBE_MESSAGE
            async with _account_http_client(auth, lane='probe') as client:
                async with client.stream(
                    'POST', f'{base}{path}', json=payload, headers=headers,
                    **guard.request_options,
                ) as resp:
                    response_headers = getattr(resp, 'headers', None)
                    if resp.status_code >= 300:
                        try:
                            raw = (await resp.aread()).decode('utf-8', errors='replace')
                        except httpx.HTTPError:
                            # 收到的状态仍有效，但残缺正文不能证明凭证失效或端点不存在。
                            if resp.status_code == 401:
                                return False, _probe_auth_message('auth_gateway_unavailable')
                            return False, _probe_failure(resp.status_code, '', response_headers)
                        if idx + 1 < len(paths) and _missing_chat_path(resp.status_code, raw, response_headers):
                            continue
                        return False, _probe_failure(resp.status_code, raw, response_headers, wait_info=wait_info)
                    return await _probe_stream(resp, model, started, wait_info)
        return False, '所有候选路径均不可用'
    except Exception as exc:  # noqa: BLE001
        return False, f'请求异常: {err_text(exc)}'
    finally:
        guard.release()



def _retry_disabled(raw: str) -> bool:
    """只信任错误信封中的布尔值，忽略响应正文、元数据和字符串形式的同名字段。"""
    try:
        body = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return False
    policy = body.get('retry_policy') if isinstance(body, dict) else None
    return isinstance(policy, dict) and policy.get('retry') is False


def _dispatch_auth_signal(status: int, raw: str, headers, code: object) -> str:
    """网关状态与错误信封不一致时停止请求，不据此作废凭据。"""
    signal = upstreamerrors.auth_signal(status, raw, headers, access_only=True)
    if not signal and status not in (401, 402, 403, 429, 503) and str(code).strip() in (
            '401', '12153', 'invalid_grant', 'token_revoked', 'token_expired',
            'session_dead', 'auth_rejected', 'account_restricted'):
        return 'auth_gateway_unavailable'
    return signal


def _provider_rate_limit(code: str, message: str) -> bool:
    """11140 同时用于访问拒绝与限流，必须检查实际错误文案。"""
    return code == '11140' and any(marker in message.casefold() for marker in (
        'rate limit', 'rate-limiting', 'rate-limited', 'too many requests', '请求过于频繁', '限流'))


def _dispatch_rejection(response) -> tuple[int, str, str, int | None] | None:
    """目录和余额预检共用。只向调用者传递固定业务码、认证原因及等待时长。"""
    status = response.status_code
    headers = getattr(response, 'headers', None)
    raw = getattr(response, 'text', None)
    if not isinstance(raw, str):
        try:
            raw = json.dumps(response.json(), ensure_ascii=False)
        except (TypeError, ValueError, RecursionError):
            raw = ''
    if 300 <= status < 400:
        return status, str(status), 'auth_gateway_unavailable', upstreamerrors.retry_seconds(headers)
    code, message = _parse_error_body(raw, status)
    signal = _dispatch_auth_signal(status, raw, headers, code)
    key = str(code).strip()
    if status == 200 and key == '0' and not signal:
        return None
    if not signal and (reason := _request_reason(key, raw, status)):
        return 400, reason, '', None
    wait = upstreamerrors.retry_seconds(headers, '' if signal == 'auth_gateway_unavailable' else raw)
    # 503 和 429 等真实网关错误不能被正文里的认证码改判为登录失效。
    if status in (401, 402, 429, 503):
        if status != 429 or key not in ('6004', '6020', '14017', '14018'):
            key = str(status)
    elif _provider_rate_limit(key, message) or (
            not signal and (200 <= status < 300 or status == 400) and upstreamerrors.provider_rate(raw)):
        status, key = 429, '429'
    elif key in ('401', '402', '403', '429', '503'):
        status = int(key)
    elif key in ('6004', '6020', 'rate_limit_exceeded'):
        status = 429
    elif key == '14018':
        status = 402
    elif key in ('11-128', '11128', '11140', '11158', '14017'):
        status = 403
    elif not signal and status != 403 and not wait and not _retry_disabled(raw):
        return None
    else:
        key = str(status)
    if not signal and status not in (401, 402, 403, 429, 503):
        status = 503
    return status, key, signal, wait


def _missing_chat_path(status: int, raw: str, headers) -> bool:
    """只在纯 404/405 且上游没有明确拒绝或要求等待时切换兼容路径。"""
    if status not in (404, 405) or _retry_disabled(raw) or upstreamerrors.retry_seconds(headers, raw):
        return False
    code, message = _parse_error_body(raw, status)
    if str(code).strip() != str(status) or upstreamerrors.auth_signal(400, raw, headers):
        return False
    message = message.strip().casefold()
    return not message or message in ('not found', 'method not allowed', '404 page not found',
                                      '404 not found', '405 method not allowed', 'missing path')


def _probe_failure(status: int, raw: str, headers, *, wait_info: dict | None = None) -> str:
    if 300 <= status < 400:
        return _probe_auth_message('auth_gateway_unavailable')
    code, message = _parse_error_body(raw, status)
    if status == 503 or (status == 200 and 'no_healthy_account' in raw):
        try:
            pool = upstreamerrors.pool_error(503, json.loads(raw))
        except (ValueError, RecursionError):
            pool = None
        if pool:
            # 池层拒绝不代表本次探测的凭证已失效，保留明确的上游原因。
            wait = None
            if upstreamerrors.pool_wait_allowed(pool):
                wait = upstreamerrors.retry_seconds(headers, raw)
            return '上游返回 code=503，' + pool['message'] + (f'等待 {wait} 秒。' if wait else '')
    signal = _dispatch_auth_signal(status, raw, headers, code)
    if signal:
        return _probe_auth_message(signal)
    if (200 <= status < 300 or status in (400, 429)) and (rate := upstreamerrors.provider_rate(raw)):
        wait = upstreamerrors.retry_seconds(headers, raw)
        if rate == 'model_busy' and wait and wait_info is not None:
            # 只有真实模型探测的结构化回执可建立等待，余额预检和提示文案都不参与。
            wait_info.update(reason=rate, retry_after=wait)
        return '上游返回 code=' + upstreamerrors.provider_rate_error(rate, wait)['message']
    key = str(code).strip()
    if status == 503:
        key = '503'
    elif status == 402:
        key = '402'
    elif (key == 'rate_limit_exceeded' or _provider_rate_limit(key, message)
          or (status == 429 and key not in ('6004', '6020', '14017', '14018'))):
        key = '429'
    if reason := _request_reason(key, raw, status):
        return f'上游返回 code={key}，{upstreamerrors.REQUEST_MESSAGES[reason]}未重试。'
    if key in ('11-128', '11128'):
        return f'上游返回 code={key}，上游拒绝了请求内容或格式，未重试。'
    if key in ('429', '6004', '6020'):
        reason = '上游正在排队' if key == '6020' else '上游限制请求频率'
        wait = upstreamerrors.retry_seconds(headers, raw)
        return f'上游返回 code={key}，{reason}，请' + (f'{wait} 秒后再试。' if wait else '稍后再试。')
    if status == 403 or key in ('403', '11158', '11140', '14017'):
        safe_code = key if key in ('11158', '11140', '14017') else '403'
        return f'上游返回 code={safe_code}，请求被拒绝，请检查访问权限。'
    if key in ('402', '14018'):
        return f'上游返回 code={key}，当前可用额度不足。'
    if status >= 500 or key == '503':
        wait = upstreamerrors.retry_seconds(headers, raw)
        return f'上游返回 code={status if status >= 500 else 503}，服务暂不可用，请' + (
            f'{wait} 秒后再试。' if wait else '稍后再试。')
    if status == 200 and key == '200' and not message:
        return '上游未返回有效模型输出'
    return _explain_code(code, message)


def _probe_auth_message(signal: str) -> str:
    if signal in ('account_restricted', 'auth_gateway_unavailable'):
        return upstreamerrors.AUTH_MESSAGES[signal]
    code = 12153 if signal == 'session_dead' else 401
    return f'上游返回 code={code}（{signal}）{upstreamerrors.AUTH_MESSAGES[signal]}'


_PROBE_CODE_RE = re.compile(r'code=([0-9][0-9-]*)')
# 额度不足文案（与上游 ErrHardCredit 的关键词同口径，大小写不敏感）
_PROBE_CREDIT_HINTS = ('积分不足', '额度不足', '余额不足', '积分耗尽', '积分用完',
                       'insufficient credit', 'no credit', 'quota exceeded')


def classify_probe_result(ok: bool, message: str) -> tuple[str, str | None]:
    """把 `probe_account` 的 (ok, message) 映射成结构化状态（issue #270）。

    状态：ok / rate / credit / credit_reserve / auth / no_model / error。

    为什么从 message 里回读业务码而不是另起一套请求实现：`probe_account`
    已经是**唯一**的探测请求构造点（渠道校验、路径回落、请求头都在那里），
    再复制一份必然漂移。`_explain_code` 的输出格式固定含 `code=X`，回读稳。
    """
    if ok:
        return 'ok', None
    if message == spendguard.PROBE_MESSAGE:
        return spendguard.CODE, spendguard.CODE
    m = _PROBE_CODE_RE.search(message or '')
    code = m.group(1) if m else None
    text = (message or '').lower()
    if code == '11102':
        return 'no_model', code
    if code in ('12153', '401'):
        return 'auth', code
    if code in ('6004', '6020', '14003', '429'):
        return 'rate', code
    if code in ('402', '14018'):
        return 'credit', code
    if any(h in message for h in _PROBE_CREDIT_HINTS) or 'credit' in text:
        return 'credit', code
    return 'error', code


async def probe_model(auth: dict, model: str) -> dict:
    """账号 × 模型探测（issue #270）：在 `probe_account` 之上补结构化分类。

    返回 `{status, code, message, latency_ms}`。`status='no_model'` 表示
    「该账号没有这个模型」——账号本身没问题，不计入错误。
    """
    started = time.time()
    wait_info: dict = {}
    ok, message = await probe_account(auth, model, wait_info=wait_info)
    status, code = ('rate', '14003') if wait_info else classify_probe_result(ok, message)
    return {
        'status': status,
        'code': code,
        'message': message,
        'latency_ms': int((time.time() - started) * 1000),
        **wait_info,
    }


def _request_reason(code: object, raw: str, status: int) -> str:
    """目录、预检和探测都只读同一错误节点。内容审核与渠道校验共用 11128。"""
    key = str(code or '').strip()
    if key not in ('11-128', '11128') and key not in upstreamerrors.REQUEST_MESSAGES:
        return ''
    if not (200 <= status < 300 or status in (400, 403)):
        return ''
    try:
        result = upstreamerrors.request_error(status, json.loads(raw))
    except (ValueError, RecursionError):
        return ''
    return result['code'] if result else ''


def _is_channel_check(code: object, raw: str) -> bool:
    """兼容单独传入已提取的业务码和错误文案，也支持原始 JSON 回执。"""
    if raw.lstrip().startswith(('{', '[')):
        return _request_reason(code, raw, 400) == upstreamerrors.CHANNEL_CODE
    return str(code or '').strip() in ('11-128', '11128') and upstreamerrors.channel_message(raw)


def _error_fields(error: dict, fallback: object = None) -> tuple[object, str]:
    """读取实际业务码。OpenAI 错误的 message 还可能嵌着一层 {code,msg}。"""
    code = upstreamerrors.chat_code(error, fallback)
    message = str(error.get('msg') or error.get('message') or '')
    if message.lstrip().startswith('{'):
        try:
            nested = json.loads(message)
        except (ValueError, RecursionError):
            nested = None
        if isinstance(nested, dict):
            code = upstreamerrors.chat_code(nested, code)
            message = str(nested.get('msg') or nested.get('message') or message)
    return code, message


def _parse_error_body(raw: str, status: int) -> tuple[int | str, str]:
    """错误响应可能是 {code,msg}、OpenAI 错误信封或纯文本。"""
    try:
        env = json.loads(raw)
        if isinstance(env, dict):
            err = env.get('error')
            code, message = _error_fields(err if isinstance(err, dict) else env,
                                          upstreamerrors.chat_code(env, status))
            return code if isinstance(code, (int, str)) else status, message
    except Exception:  # noqa: BLE001
        pass
    return status, raw.strip()[:200]


# 已知业务码 -> 可读说明（来源：workbuddy2api 源码与实测）
#
# 注意键**必须带引号**：`11-128` 不加引号会被 Python 当成算术表达式
# （11 - 128 = -117），于是这个提示永远匹配不上，而且真正收到 "11-128" 时
# int() 还会抛异常被静默吞掉。上游这个错误码是不带引号的形态，必须按字符串存。
_CODE_HINTS: dict[int | str, str] = {
    0: '成功',
    10001: '今日已签到',
    11101: '上游不接受非流式请求（协议问题，非账号问题）',
    # 14018：上游 2026-09-20 起把它明确归为「积分耗尽」（只认这个结构化业务码，
    # 不靠文案猜——429 上「额度不足」的措辞跨计费与限流两界）。本端跟着翻译：
    # 连通性测试打到欠费号时，用户要知道是没积分了，而不是「账号坏了」。
    14018: '账号积分耗尽（等签到恢复或换账号）',
    '11-128': '首条消息必须是 system（网关提示词未注入时客户端需自带）',
    12153: '会话已失效，需重新登录',
}


def _explain_code(code: int | str, msg: str = '') -> str:
    """把上游错误码翻译成人能看懂的一句话。

    码可能是数字（int/json number）也可能是带横线的字符串（"11-128"），
    所以查找要**先按原值、再按 int**，并对 int() 失败做好兜底。
    """
    if not isinstance(code, (int, str)) or not re.fullmatch(r'[a-zA-Z0-9_.-]{1,48}', str(code)):
        code = 'unknown'
    key: int | str = code
    if key not in _CODE_HINTS:
        try:
            key = int(code)
        except (TypeError, ValueError):
            key = code  # 保持原样（如 "11-128"），按字符串查
    hint = _CODE_HINTS.get(key)
    parts = [f'上游返回 code={code}']
    if msg:
        parts.append(msg)
    if hint:
        parts.append(f'（{hint}）')
    return redact_log_text(' '.join(parts))


# ── 国际版：地区注册激活与 trial ────────────────────────────
# 国际版新号必须先完成「提交地区 → overseas/user/register 激活 → 领取 trial」，
# 否则聊天会报 429 code=14017（The trial version is not yet activated），
# 查积分会报 409 code=19025（cloud account business limit）。
# 端口与流程对齐上游 scripts/global_region.py（从其反编译结果整理）：
#   GET  /auth/realms/copilot/overseas/user/register?userId=<uid>  查状态 / 触发激活
#   POST /billing/area/get-user-area-info                          自动检测地区
#   POST /console/login/account                                    提交地区
#   POST /billing/ide/trial                                        领一次性 trial
# 注意：自动检测只放行 INTERNATIONAL_REGIONS 白名单内的地区码，绝不伪造国家。
INTERNATIONAL_REGIONS: tuple[tuple[str, str], ...] = (
    # (IOS2 代码, 地区中文名) —— 国际版官网给出的可选短名单
    ('HK', '中国香港'),
    ('MO', '中国澳门'),
    ('SG', '新加坡'),
    ('TH', '泰国'),
    ('PH', '菲律宾'),
    ('MY', '马来西亚'),
    ('ID', '印度尼西亚'),
)

_NEEDS_REGION_MSG = '尚未完成地区注册'


async def registration_status(auth: dict) -> tuple[bool, str]:
    """查该国际版账号是否已完成地区注册（同时也是提交地区后的激活端点）。

    返回 (ok, 说明)。ok=True 表示**已完成**（无需再注册）。
    国内版无此步骤，直接返回已完成。
    """
    realm = routable_realm(auth)
    if realm is None:
        return False, upstreamerrors.AUTH_MESSAGES['auth_realm_unavailable']
    if realm != GLOBAL:
        return True, '国内版无需地区注册'
    uid = str(auth.get('uid') or '')
    token = str(auth.get('access_token') or '')
    if not uid or not token:
        return False, '缺少 uid 或 accessToken，无法查询注册状态'
    url = f'{billing_base(realm)}/auth/realms/copilot/overseas/user/register'
    try:
        # 上游参照实现（scripts/global_region.py activate_region）明确带 X-User-Id，
        # 这里走 billing 域头（含身份头），保持一致
        async with _account_http_client(auth) as client:
            resp = await client.get(url, params={'userId': uid}, headers=_billing_hdr(realm, auth))
        code, data = _envelope(resp)
        if code == 200 or code == 0:
            return True, '地区注册已完成'
        raw_msg = ''
        try:
            env = resp.json()
            if isinstance(env, dict):
                raw_msg = str(env.get('msg') or env.get('message') or '')
        except Exception:  # noqa: BLE001
            raw_msg = ''
        # code=500 或 msg/data 含 "region required" 均表示尚未完成地区注册
        if code == 500 or 'region required' in f'{raw_msg} {data or ""}'.lower():
            return False, _NEEDS_REGION_MSG
        return False, f'注册状态未知 code={code}'
    except Exception as exc:  # noqa: BLE001
        return False, f'查询注册状态异常: {err_text(exc)}'


async def detect_region(auth: dict) -> tuple[bool, str, str]:
    """自动检测国际版账号当前归属地区（对齐上游 scripts/global_region.py）。

    返回 `(ok, ios2, 说明)`。只放行 `INTERNATIONAL_REGIONS` 白名单内的地区码：
    上游返回名单外国家或空值时返回 `ok=False`，不替用户伪造地区。
    """
    realm = routable_realm(auth)
    if realm is None:
        return False, '', upstreamerrors.AUTH_MESSAGES['auth_realm_unavailable']
    if realm != GLOBAL:
        return False, '', '国内版无需检测地区'
    token = str(auth.get('access_token') or '')
    if not token:
        return False, '', '缺少 accessToken'
    try:
        async with _account_http_client(auth) as client:
            resp = await client.post(
                f'{billing_base(realm)}/billing/area/get-user-area-info',
                json={'action': 'getUserAreaInfo'},
                headers=_billing_hdr(realm, auth),
            )
        code, data = _envelope(resp)
        if code != 0 or data is None:
            return False, '', f'检测地区失败 code={code}'
        inner = json.loads(data) if isinstance(data, str) else data
        if not isinstance(inner, dict):
            return False, '', '检测地区响应格式异常'
        inner_code = inner.get('code')
        if inner_code not in (None, 0):
            return False, '', f'检测地区失败 code={inner_code}'
        area = inner.get('data') if isinstance(inner.get('data'), dict) else inner
        ios2 = str((area or {}).get('IOS2') or '').strip().upper()
        if not ios2:
            return False, '', '未检测到账号所属地区'
        valid = {c for c, _ in INTERNATIONAL_REGIONS}
        if ios2 not in valid:
            return False, ios2, (
                f'检测到的地区 {ios2!r} 不在国际版支持名单内'
                f'（可选：{"、".join(sorted(valid))}）'
            )
        return True, ios2, f'检测到地区 {ios2}'
    except Exception as exc:  # noqa: BLE001
        return False, '', f'检测地区异常: {err_text(exc)}'


async def submit_region(auth: dict, region_code: str) -> tuple[bool, str]:
    """提交国际版账号的地区。

    region_code 取 INTERNATIONAL_REGIONS 里的代码（如 'HK'）。
    提交成功后**必须**再调 registration_status 触发海外注册激活（见 init_global_account）。

    请求体形状**照上游参照实现 scripts/global_region.py**（其注释标注「实测」）：

        {"attributes": {"countryCode": [Code],        ← 数字地区码（如 810000）
                        "countryFullName": [EnName],  ← 英文全名（如 China Hong Kong）
                        "countryName": [IOS2]}}       ← 短码（如 HK）

    三个字段**取值各不相同**，此前我们错把三者都填成 IOS2，且少了 attributes
    外层——上游是按这三个字段落库的，填错会把地区归属写歪。
    这里按 IOS2 先查回真实条目，取不到就退回只用 IOS2（不至于提交非法值）。
    """
    realm = routable_realm(auth)
    if realm is None:
        return False, upstreamerrors.AUTH_MESSAGES['auth_realm_unavailable']
    if realm != GLOBAL:
        return False, '国内版无需地区注册'
    code_upper = (region_code or '').strip().upper()
    valid = {c for c, _ in INTERNATIONAL_REGIONS}
    if code_upper not in valid:
        return False, f'不支持的地区代码 {region_code!r}（可选：{"、".join(sorted(valid))}）'
    token = str(auth.get('access_token') or '')
    if not token:
        return False, '缺少 accessToken'

    ios2, en_name, numeric = await _region_fields(code_upper, auth)

    attrs = {
        'countryCode': [numeric],
        'countryFullName': [en_name],
        'countryName': [ios2],
    }
    body = {'attributes': attrs}
    try:
        async with _account_http_client(auth) as client:
            resp = await client.post(
                f'{billing_base(realm)}/console/login/account',
                json=body,
                headers=_billing_hdr(realm, auth),
            )
        code, data = _envelope(resp)
        if code == 0 or code == 200:
            return True, f'地区已提交（{code_upper}）'
        return False, f'提交地区失败 code={code}'
    except Exception as exc:  # noqa: BLE001
        return False, f'提交地区异常: {err_text(exc)}'


async def _region_fields(ios2: str, auth: dict | None = None) -> tuple[str, str, str]:
    """按 IOS2 短码查该地区的 (IOS2, EnName, Code)。

    地区列表来自上游接口 `/billing/area/get-country-code`（响应 data 是内嵌
    JSON 字符串）。查不到时退回 (IOS2, IOS2, IOS2)——提交非法值会被上游拒绝，
    好过替用户瞎猜一个。
    """
    fallback = (ios2, ios2, ios2)
    try:
        async with _account_http_client(auth or {}) as client:
            resp = await client.post(
                f'{billing_base(GLOBAL)}/billing/area/get-country-code',
                json={'filterForbidden': 1},
                headers=_hdr(GLOBAL),
            )
        code, data = _envelope(resp)
        if code != 0 or data is None:
            return fallback
        # 响应 data 可能是内嵌 JSON 字符串（上游脚本明确处理了这一层）
        inner = json.loads(data) if isinstance(data, str) else data
        if not isinstance(inner, dict):
            return fallback
        lst = ((inner.get('data') or {}).get('list')
               if isinstance(inner.get('data'), dict) else None) or []
        for item in lst:
            if isinstance(item, dict) and str(item.get('IOS2') or '').upper() == ios2:
                return (
                    str(item.get('IOS2') or ios2),
                    str(item.get('EnName') or ios2),
                    str(item.get('Code') or ios2),
                )
    except Exception:  # noqa: BLE001
        pass
    return fallback


async def claim_trial(auth: dict) -> tuple[bool, str]:
    """领取国际版的一次性 trial 加油包。

    14051 = 已领过，按幂等处理（算成功）。
    """
    realm = routable_realm(auth)
    if realm is None:
        return False, upstreamerrors.AUTH_MESSAGES['auth_realm_unavailable']
    if realm != GLOBAL:
        return False, '国内版无 trial 加油包'
    token = str(auth.get('access_token') or '')
    if not token:
        return False, '缺少 accessToken'
    try:
        async with _account_http_client(auth) as client:
            resp = await client.post(
                f'{billing_base(realm)}/billing/ide/trial',
                json={},
                headers=_billing_hdr(realm, auth),
            )
        code, data = _envelope(resp)
        if code == 0:
            return True, 'trial 已领取'
        raw_msg = ''
        try:
            env = resp.json()
            if isinstance(env, dict):
                raw_msg = str(env.get('msg') or env.get('message') or '')
        except Exception:  # noqa: BLE001
            raw_msg = ''
        if code == 14051 or '14051' in f'{raw_msg} {data or ""}':
            return True, 'trial 此前已领取（幂等）'
        return False, f'领取 trial 失败 code={code}'
    except Exception as exc:  # noqa: BLE001
        return False, f'领取 trial 异常: {err_text(exc)}'


async def init_global_account(
    auth: dict,
    region: str | None = None,
    *,
    auto_detect: bool = True,
) -> dict:
    """国际版账号一站式初始化：地区提交 → overseas/user/register 激活 → 领取 trial。

    为什么必须把三步串成一个原子流程：
      1. `submit_region` 只写用户属性，`GET /overseas/user/register` 才会真正激活
         海外账号并开通计费主体；此前登录流在提交地区后直接调 `claim_trial`，漏掉了
         二次 `registration_status`，导致新号仍报 14017 / 19025。
      2. 用户未手动选地区时，若 `registration_status` 返回未注册且 `auto_detect=True`，
         先调 `detect_region` 取回账号所属地区（仅放行白名单），再完成提交、激活与 trial；
         检测失败或地区不在白名单时安全中止，不伪造国家。
      3. 国内版直接无操作返回，不发任何出站请求。
    """
    edition = routable_realm(auth)
    if edition != GLOBAL:
        return {
            'ok': edition == CN,
            'registered': edition == CN,
            'trial_claimed': False,
            'region': '',
            'region_source': '',
            'activated': False,
            'message': ('国内版无需国际版初始化' if edition == CN else
                        upstreamerrors.AUTH_MESSAGES['auth_realm_unavailable']),
        }

    reg = str(region or '').strip().upper()
    if reg:
        ok_sub, sub_msg = await submit_region(auth, reg)
        if not ok_sub:
            return {
                'ok': False,
                'registered': False,
                'trial_claimed': False,
                'region': reg,
                'region_source': 'explicit',
                'activated': False,
                'message': sub_msg,
            }
        # 提交地区后必须再调 overseas/user/register 才真正完成激活
        ok_reg, reg_msg = await registration_status(auth)
        if not ok_reg:
            return {
                'ok': False,
                'registered': False,
                'trial_claimed': False,
                'region': reg,
                'region_source': 'explicit',
                'activated': False,
                'message': f'{sub_msg}，但注册激活未完成：{reg_msg}',
            }
        ok_trial, trial_msg = await claim_trial(auth)
        return {
            'ok': ok_trial,
            'registered': True,
            'trial_claimed': ok_trial,
            'region': reg,
            'region_source': 'explicit',
            'activated': True,
            'message': f'{sub_msg}；{trial_msg}',
        }

    done, status_msg = await registration_status(auth)
    if done:
        ok_trial, trial_msg = await claim_trial(auth)
        return {
            'ok': ok_trial,
            'registered': True,
            'trial_claimed': ok_trial,
            'region': '',
            'region_source': 'existing',
            'activated': False,
            'message': trial_msg if ok_trial else f'地区注册已完成；{trial_msg}',
        }

    # 非「未注册」错误（如网络异常、401、未知状态码）：不盲目提交地区
    if status_msg != _NEEDS_REGION_MSG:
        return {
            'ok': False,
            'registered': False,
            'trial_claimed': False,
            'region': '',
            'region_source': '',
            'activated': False,
            'message': status_msg,
        }

    if not auto_detect:
        return {
            'ok': False,
            'registered': False,
            'trial_claimed': False,
            'region': '',
            'region_source': '',
            'activated': False,
            'message': '尚未完成地区注册，请在弹窗中选择地区后重试（否则聊天会报 14017）',
        }

    ok_det, detected, det_msg = await detect_region(auth)
    if not ok_det:
        return {
            'ok': False,
            'registered': False,
            'trial_claimed': False,
            'region': detected,
            'region_source': '',
            'activated': False,
            'message': f'尚未完成地区注册，自动检测地区失败：{det_msg}；请手动选择地区后重试（否则聊天会报 14017）',
        }

    ok_sub, sub_msg = await submit_region(auth, detected)
    if not ok_sub:
        return {
            'ok': False,
            'registered': False,
            'trial_claimed': False,
            'region': detected,
            'region_source': 'detected',
            'activated': False,
            'message': sub_msg,
        }

    ok_reg, reg_msg = await registration_status(auth)
    if not ok_reg:
        return {
            'ok': False,
            'registered': False,
            'trial_claimed': False,
            'region': detected,
            'region_source': 'detected',
            'activated': False,
            'message': f'{sub_msg}，但注册激活未完成：{reg_msg}',
        }

    ok_trial, trial_msg = await claim_trial(auth)
    return {
        'ok': ok_trial,
        'registered': True,
        'trial_claimed': ok_trial,
        'region': detected,
        'region_source': 'detected',
        'activated': True,
        'message': f'已自动检测地区（{detected}）并完成激活；{trial_msg}',
    }


def build_chat_headers_for_account(
    auth: dict,
    *,
    conversation_id: str = '',
    request_id: str = '',
    trace_id: str | None = None,
) -> tuple[Realm, str, dict]:
    """构造单账号直连腾讯对话接口的完整请求头，返回 `(realm, base_url, headers)`。

    与 `probe_account` 共用同一套官方客户端指纹与身份头规范（Origin / Referer / UA /
    X-User-Id / 企业与域头 / 用量归因头 / X-Device-Token / 会话头族），确保分组账号池
    出站流量与上游网关保持完全一致的协议形态。
    """
    realm = routable_realm(auth)
    if realm is None:
        raise ValueError(upstreamerrors.AUTH_MESSAGES['auth_realm_unavailable'])
    access_token = str(auth.get('access_token') or '')
    uid = str(auth.get('uid') or '')
    enterprise_id = str(auth.get('enterprise_id') or '')
    domain = str(auth.get('domain') or '')
    base = chat_base(realm)

    headers = _hdr(realm, access_token, uid)
    headers['Accept'] = 'application/json, text/event-stream'
    headers['X-User-Id' if uid else 'X-No-User-Id'] = uid or '1'
    if realm == GLOBAL:
        headers['X-No-Enterprise-Id'] = '1'
        headers['X-Domain'] = 'www.workbuddy.ai'
    else:
        headers['X-Enterprise-Id' if enterprise_id else 'X-No-Enterprise-Id'] = enterprise_id or '1'
        headers['X-Domain' if domain else 'X-No-Department-Info'] = domain or '1'
    headers['X-Product'] = 'SaaS'
    headers.update(attribution_headers())
    dt = device_token_for(auth)
    if dt:
        headers['X-Device-Token'] = dt
    headers.update({
        'X-Conversation-ID': conversation_id or uuid.uuid4().hex,
        'X-Conversation-Request-ID': request_id or uuid.uuid4().hex,
        'X-Conversation-Message-ID': uuid.uuid4().hex,
        'X-Root-Request-ID': uuid.uuid4().hex,
        'X-Trace-ID': trace_id or uuid.uuid4().hex,
    })
    return realm, base, headers


def aggregate_chat_sse(
    raw_sse: bytes,
    fallback_model: str = '',
) -> tuple[dict | None, dict | None]:
    """将腾讯对话接口返回的 SSE 字节流聚合为标准 OpenAI 非流式 `chat.completion` 对象。

    返回 `(completion_dict, error_dict)`：
      · 正常收尾：`(completion_dict, None)`；
      · 流内返回业务错误或空流：`(None, {'code': ..., 'message': ...})`。
    """
    text = raw_sse.decode('utf-8', errors='replace')
    resp_id = ''
    created = int(time.time())
    model = fallback_model
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_by_idx: dict[int, dict] = {}
    tool_id_slot: dict[str, int] = {}
    finish_reason: str | None = None
    usage: dict = {}
    valid_frames = 0

    events = streamdecode.SSEEvents()
    for raw_line in text.split('\n'):
        parsed = events.line(raw_line)
        if events.overflow:
            return None, {'code': 'upstream_stream_error', 'message': '上游数据流事件超限', 'partial': True}
        if events.done:
            break
        if not parsed:
            continue
        event, payload = parsed
        if upstreamerrors.chat_failure(event):
            err = event.get('error')
            code = upstreamerrors.chat_code(event)
            if isinstance(err, dict):
                code, msg = _error_fields(err, code)
                msg = msg or str(err)
            else:
                msg = str(err or event.get('msg') or event.get('message') or payload)
            return None, {
                'code': code,
                'message': msg,
                'raw': payload,
                # 已经产出过内容/工具调用的流再报错：不能换号重试，否则同一请求
                # 会在两个账号上各生成一次，客户端只收到后者（双计费）。
                'partial': bool(content_parts or reasoning_parts or tool_by_idx),
            }

        valid_frames += 1
        if isinstance(event.get('id'), str) and event['id']:
            resp_id = event['id']
        if isinstance(event.get('created'), int) and event['created'] > 0:
            created = event['created']
        if isinstance(event.get('model'), str) and event['model']:
            model = event['model']
        if isinstance(event.get('usage'), dict):
            usage.update(event['usage'])

        choices = event.get('choices')
        if not isinstance(choices, list) or not choices:
            continue
        choice = choices[0] if isinstance(choices[0], dict) else {}
        if choice.get('finish_reason'):
            finish_reason = str(choice['finish_reason'])
        delta = choice.get('delta') or choice.get('message') or {}
        if not isinstance(delta, dict):
            continue
        c_piece = delta.get('content')
        if isinstance(c_piece, str) and c_piece:
            content_parts.append(c_piece)
        r_piece = delta.get('reasoning_content')
        if isinstance(r_piece, str) and r_piece:
            reasoning_parts.append(r_piece)

        for tc in delta.get('tool_calls') or []:
            if not isinstance(tc, dict):
                continue
            # 腾讯偶尔省略 index。此时按 id 归槽；同一调用的后续参数帧通常
            # 只带 index、不带 id，所以已有 id 映射优先。都没有时沿用最后
            # 一个槽位（参数续传），避免把多个调用错误合并/拆开。
            raw_idx = tc.get('index')
            if isinstance(raw_idx, int) and not isinstance(raw_idx, bool):
                idx = raw_idx
            elif isinstance(raw_idx, str) and raw_idx.strip().isdigit():
                idx = int(raw_idx.strip())
            else:
                tc_id = str(tc.get('id') or '').strip()
                if tc_id and tc_id in tool_id_slot:
                    idx = tool_id_slot[tc_id]
                elif tc_id:
                    idx = len(tool_by_idx)
                    tool_id_slot[tc_id] = idx
                elif tool_by_idx:
                    idx = max(tool_by_idx)
                else:
                    idx = 0
            slot = tool_by_idx.setdefault(idx, {
                'id': '',
                'type': 'function',
                'function': {'name': '', 'arguments': ''},
            })
            if isinstance(tc.get('id'), str) and tc['id']:
                slot['id'] = tc['id']
            if isinstance(tc.get('type'), str) and tc['type']:
                slot['type'] = tc['type']
            fn = tc.get('function')
            if isinstance(fn, dict):
                if isinstance(fn.get('name'), str) and fn['name']:
                    if not slot['function']['name']:
                        slot['function']['name'] = fn['name']
                    elif fn['name'] != slot['function']['name']:
                        slot['function']['name'] += fn['name']
                if isinstance(fn.get('arguments'), str) and fn['arguments']:
                    slot['function']['arguments'] += fn['arguments']

    if valid_frames == 0:
        return None, {'code': 'empty_stream', 'message': '上游流为空（未收到有效数据帧）', 'raw': text[:500]}

    message: dict = {
        'role': 'assistant',
        'content': ''.join(content_parts) if content_parts or not tool_by_idx else None,
    }
    if reasoning_parts:
        message['reasoning_content'] = ''.join(reasoning_parts)
    if tool_by_idx:
        ordered = []
        for idx in sorted(tool_by_idx):
            item = tool_by_idx[idx]
            if not item['id']:
                item['id'] = f'call_{uuid.uuid4().hex[:12]}'
            ordered.append(item)
        message['tool_calls'] = ordered
        if not finish_reason:
            finish_reason = 'tool_calls'

    return {
        'id': resp_id or f'chatcmpl-{uuid.uuid4().hex[:16]}',
        'object': 'chat.completion',
        'created': created,
        'model': model or fallback_model,
        'choices': [{
            'index': 0,
            'message': message,
            'finish_reason': finish_reason or 'stop',
        }],
        'usage': usage,
    }, None
