"""余额查询端点：让客户端面板按统一单位显示密钥剩余额度。

两个端点分工固定 —— `/api/usage/token/` 要密钥鉴权、负责算数值；`/api/status`
是公开元数据、只声明单位。因为后者拿不到密钥，单位无法随密钥变化，所以恒为
`UNIT`：三档口径算出的量纲不同（百分比折算后的积分 / 剩余积分 / 百万 token），
没有任何真实货币或量词能同时表达它们。
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import db, keysvc, upstreamsvc
from ..services import balance_realm, credits, grouppool, wb2api

router = APIRouter(tags=['balance'])

UNIT = 'UNIT'

# token 额度按百万折算：token 数以百万计，与几十量级的积分额度差三个数量级，
# 不折算的话同一个位置上的数字会忽长忽短。
TOKEN_SCALE = 1_000_000

# 账号池总积分的缓存时长。客户端会周期性轮询余额，每轮都穿透到上游没有必要；
# 60 秒也远小于上游自己的积分刷新周期，不会让数字显得比实际更新。
POOL_TTL_SECONDS = 60

# (分组、口径) → (采样时间、绑定目标、余额)。同一 id 改绑地址或目录后立即失效。
_pool_cache: dict[tuple[int | None, str], tuple[float, tuple, float]] = {}


def _number(value: object) -> float:
    """转成非负浮点。脏值（None / 字符串 / NaN / 负数）一律当 0。"""
    try:
        result = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if result != result or result in (float('inf'), float('-inf')):
        return 0.0
    return max(0.0, result)


def _amounts(key: dict, pool_credits: float) -> tuple[float, float, float]:
    """算出 (可用, 已用, 总量)，三个数同量纲。

    · 两份额度都设了上限 —— 取更紧的那份额度的剩余比例，再折算回积分额度。
      只报一个数字时，这是唯一能同时反映两条限制的写法：谁先见底就跟着谁走。
    · 只有一份设了上限 —— 直接报它的剩余量。
    · 都不设上限 —— 报账号池的剩余积分总额，这才是用户实际能花掉的东西。
    """
    limit_credit = _number(key.get('quota_credit'))
    used_credit = _number(key.get('used_credit'))
    limit_token = _number(key.get('quota'))
    used_token = _number(key.get('used_tokens'))
    remain_credit = max(0.0, limit_credit - used_credit)
    remain_token = max(0.0, limit_token - used_token)

    if limit_credit and limit_token:
        ratio = min(remain_credit / limit_credit, remain_token / limit_token)
        available = round(ratio * limit_credit, 2)
        return available, round(limit_credit - available, 2), round(limit_credit, 2)
    if limit_credit:
        return round(remain_credit, 2), round(used_credit, 2), round(limit_credit, 2)
    if limit_token:
        return (round(remain_token / TOKEN_SCALE, 2),
                round(used_token / TOKEN_SCALE, 2),
                round(limit_token / TOKEN_SCALE, 2))
    total = round(pool_credits, 2)
    return total, 0.0, total


def _snapshot_total(members: dict[str, dict], auth_dir: str) -> float:
    """快照表跨分组、跨版本，且包含已删除账号，必须先限定本次有权查看的 uid。"""
    if not members:
        return 0.0
    try:
        rows = credits.snapshot_entries(accounts=members.values(), auth_dir=auth_dir).get('accounts') or []
    except Exception:  # noqa: BLE001
        return 0.0
    return sum(_number(row.get('credits')) for row in rows
               if isinstance(row, dict) and str(row.get('uid')) in members)


def _in_scope(row: dict, scope: str) -> bool:
    return scope == 'merged' or balance_realm.normalize_realm(row.get('realm') or 'cn') == scope


def _local_members(auth_dir: str, scope: str) -> dict[str, dict]:
    """只看配置的分组目录；未配置时不能借用默认目录。"""
    if not auth_dir:
        return {}
    try:
        rows = wb2api.list_auth_accounts(Path(auth_dir))
    except (OSError, ValueError, TypeError, AttributeError):
        return {}
    return {str(row['uid']): row for row in rows if row.get('uid') and _in_scope(row, scope)
            and not row.get('disabled_by_panel') and not row.get('invalid_reason')}


async def _pool_credits(key: dict, scope: str) -> float | None:
    """只为已解析的目标分组、版本取一次状态。未知余额和已知空池分别返回 None、0。"""
    try:
        upstream = upstreamsvc.resolve_for_key(key)
    except upstreamsvc.UpstreamUnavailable:
        return None

    auth_dir = str(upstream.get('auth_dir') or '').strip()
    marker = (upstream.get('id'), scope)
    target = (upstream.get('base_url'), auth_dir, upstream.get('updated_at'))
    hit = _pool_cache.get(marker)
    now = time.monotonic()
    if hit and hit[1] == target and now - hit[0] <= POOL_TTL_SECONDS:
        return hit[2]

    local_group = upstreamsvc.uses_local_group_pool(upstream)
    if local_group:
        status = grouppool.group_pool_status(upstream)
    else:
        status = await wb2api.get_status(base_url=upstream.get('base_url'),
                                         api_key=upstreamsvc.forward_api_key(upstream))
    # 残缺名单中单个账号的余额仍可展示，但不能用部分和代表整池。
    incomplete = status.get('status_error') == 'incomplete'
    accounts = status.get('accounts') if status.get('connected') and not incomplete else None
    if not isinstance(accounts, list):
        # 上游离线时只能对本地目录里能确认归属的账号求和。没有目录的远端
        # 分组或已删除的绑定无法确定范围，不能沿用全局余额。
        members = await asyncio.to_thread(_local_members, auth_dir, scope)
        if not members:
            return None
        total = _snapshot_total(members, auth_dir)
    else:
        rows = [r for r in accounts if isinstance(r, dict) and _in_scope(r, scope)]
        total = sum(_number(row.get('credits')) for row in rows)
        if not total and rows and not local_group:
            # 上游重启后可能暂时整池报 0。默认实例用其池内 uid，独立远端还需
            # 核对本地分组目录。同址分组的 status 本身已经读取过本地快照。
            local = await asyncio.to_thread(_local_members, auth_dir, scope)
            members = {}
            for row in rows:
                uid = str(row.get('uid') or '')
                if uid and (upstream.get('is_default') or uid in local):
                    # /status 不一定有账单域及企业标识，优先用本地文件核对。
                    members[uid] = local.get(uid, row)
            total = _snapshot_total(members, auth_dir)
    # 残缺时快照只兜底本次查询，名单恢复后应能立即读到完整余额。
    if not incomplete:
        _pool_cache[marker] = (now, target, total)
    return total


def _last_call_realm(key: dict) -> str:
    """这把密钥最近一次**真实**调用的版本。

    必须过滤 `model=''`：查余额自身也会写一条 0 token 的请求日志，
    不过滤的话每查一次余额就把自己污染成「国内」。
    """
    try:
        row = db.query_one(
            "select realm from request_logs"
            " where key_id=? and model!='' order by id desc limit 1",
            (key.get('id'),))
    except Exception:  # noqa: BLE001
        return ''
    return str((row['realm'] if row else '') or '')


@router.get('/api/usage/token/')
async def token_usage(request: Request):
    """按密钥返回剩余额度。停用 / 过期 / 用尽都照常给数，不拦。

    这里回答的是「我还剩多少」——恰恰在调不动的时候最需要，所以不套用调用侧
    的额度与状态校验，只认密钥本身（与 `/v1/usage` 同口径）。IP 白名单同理
    不套：请求方是客户端面板，不是最终用户的来源 IP。
    """
    token = request.headers.get('authorization') or ''
    token = token[7:].strip() if token[:7].lower() == 'bearer ' else ''
    key = keysvc.resolve(token) if token else None
    if not key:
        return JSONResponse(
            {'error': {'message': 'API Key 无效或缺失',
                       'type': 'authentication_error', 'code': 'invalid_api_key'}},
            status_code=401,
        )

    has_limit = _number(key.get('quota_credit')) or _number(key.get('quota'))
    scope = balance_realm.resolve_scope(
        key_realm=key.get('realm') or '',
        has_limit=bool(has_limit),
        last_realm=_last_call_realm(key),
        requested=request.query_params.get('scope') or '',
    )
    pool = 0.0 if has_limit else await _pool_credits(key, scope)
    # 保留余额插件所需的数值字段。无法确定池范围时另报不可用，避免泄漏其它池的余额。
    available, used, total = _amounts(key, pool or 0.0)
    return {
        'code': True,
        'data': {
            'object': 'token_usage',
            # 恒为 false：即便两份额度都不设上限，也要把池里的剩余积分显示出来；
            # 标成 true 会让面板只画「无限」而丢掉这个数字。
            'unlimited_quota': False,
            'total_granted': total,
            'total_used': used,
            'total_available': available,
            # 口径：cn / global / merged。客户端不必理解，供面板与排障
            'scope': scope,
            **({} if has_limit else {'pool_available': pool is not None}),
        },
    }


@router.get('/api/status')
def status() -> dict:
    """公开元数据：只声明数值单位，不含任何额度，因此无鉴权也不泄露信息。"""
    return {
        'success': True,
        'data': {
            'quota_per_unit': 1,
            'quota_display_type': 'CUSTOM',
            'custom_currency_symbol': UNIT,
            'custom_currency_exchange_rate': 1,
        },
    }

@router.get('/v1/credits')
async def client_credits(request: Request):
    """客户端默认余额路径。

    RikkaHub 的 OpenAI 兼容服务商默认配置是 `{{baseUrl}}/credits`（即这里），
    并把 `data.total_usage` 当作「余额」显示；new-api 的写法是
    `data.total_available`。同一份数值给两个键，客户端不必改配置。
    """
    result = await token_usage(request)
    if isinstance(result, JSONResponse):
        return result
    data = result.get('data') or {}
    return {
        'code': True,
        'data': {
            'object': 'credits',
            'total_credits': data.get('total_granted'),
            'total_used': data.get('total_used'),
            'total_available': data.get('total_available'),
            # RikkaHub 读这个当余额；与 total_available 同值
            'total_usage': data.get('total_available'),
            'scope': data.get('scope'),
            **({'pool_available': data['pool_available']} if 'pool_available' in data else {}),
        },
    }
