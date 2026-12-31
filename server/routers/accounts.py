"""账号管理：列表、扫码添加、签到、测试、刷新、删除、重启上游。"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import io
import json
import logging
import re
import time
import zipfile
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import count
from math import ceil
from pathlib import Path

from fastapi import APIRouter, Body, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse

from .. import config, db, security, upstreamsvc
from ..iputil import client_ip
from ..logsafe import redact_log_text
from ..services import (
    accountcache, accountorder, accountrisk, checkinstatus, creditqueue, credits as creditsvc, dailyplan, desktopswitch,
    globalinit, grouppool, modelcatalog, modelpromotions, officialusage, proxyroutes, reload, renew, speedhealth, tasklog, taskrun, tencent, wb2api,
)
from ..services.creditreserve import (
    CreditReserveConflict, load_account_json, validate_account_keys, validate_credit_reserve,
)
from ..services.filelock import RefreshLockBusy, upstream_config_lock
from ..services.realm import realm_of, resolve_realm, routable_realm, stored_realm, supports_compensation
from ..services import poolbalance, spendguard, taskpacing

logger = logging.getLogger('workbuddy.accounts')

router = APIRouter(prefix='/api', tags=['accounts'])

_ACCOUNT_UPLOAD_MAX_BYTES = 2 * 1024 * 1024

# 一次导出多少个账号算「批量」。达到这个数量就额外打一条 warning：
# 事故里攻击者正是分多次导出全部 8 个账号，单条审计不够醒目。
_BULK_EXPORT_ALERT = 5


def _export_account_name(path: Path) -> str:
    """Return a JSON filename that can be uploaded again."""
    return path.name[:-len('.disabled')] if path.name.endswith('.disabled') else path.name


class _InvalidUploadProxy(ValueError):
    pass


def _uploaded_account(raw: object, filename: str) -> dict:
    """Normalize supported exported account JSON into ``write_auth_file`` input."""
    if not isinstance(raw, dict):
        raise ValueError('账号条目必须是对象')
    validate_account_keys(raw)
    realm = stored_realm(raw)

    if any(key in raw and not isinstance(raw[key], dict) for key in ('auth', 'account')):
        raise ValueError('账号身份和凭证必须为对象')
    account = raw.get('account', raw)
    auth = raw.get('auth', raw)
    sources = [raw] + [raw[key] for key in ('account', 'auth') if key in raw]

    def value(*keys: str) -> object:
        for source in (auth, account, raw):
            for key in keys:
                if source.get(key) not in (None, ''):
                    return source[key]
        return ''

    def field_text(*keys: str, numeric: bool = False) -> str:
        normalized = set()
        for source in sources:
            for key in keys:
                item = source.get(key)
                if item in (None, ''):
                    continue
                if numeric and type(item) is int:
                    item = str(item)
                if not isinstance(item, str):
                    raise ValueError('账号字段类型异常')
                normalized.add(item)
        if len(normalized) > 1:
            raise ValueError('账号字段存在冲突')
        return normalized.pop() if normalized else ''

    uid = field_text('uid', 'user_id', numeric=True).strip()
    access_token = field_text('accessToken', 'access_token')
    refresh_token = field_text('refreshToken', 'refresh_token')
    if not uid:
        raise ValueError('缺少 uid')
    if not tencent._valid_refresh_token(access_token) or (
            refresh_token and not tencent._valid_refresh_token(refresh_token)):
        raise ValueError('凭证格式异常')

    def timestamp(*keys: str, duration: bool = False) -> int:
        values = set()
        for source in sources:
            for key in keys:
                item = source.get(key)
                if item in (None, ''):
                    continue
                if isinstance(item, str) and item.isascii() and item.isdecimal() and len(item) <= 19:
                    item = int(item)
                if type(item) is not int or item < 0 or (duration and item > 10 * 365 * 86400):
                    raise ValueError('无效的账号时间字段')
                normalized = item if duration else wb2api.account_expiry(item)
                if item and not normalized:
                    raise ValueError('账号时间超出范围')
                values.add(normalized)
        if len(values) > 1:
            raise ValueError('账号时间不一致')
        return values.pop() if values else 0

    now = int(time.time())
    issued = timestamp('refresh_succeeded_at', 'refreshSucceededAt')
    if issued > now:
        raise ValueError('登录时间晚于当前时间')
    expires_at = timestamp('expiresAt', 'expires_at')
    seconds = timestamp('expiresIn', 'expires_in', duration=True)
    if seconds:
        relative = (issued or now) + seconds
        if expires_at and issued and abs(expires_at - relative) > 30:
            raise ValueError('有效期不一致')
        expires_at = min(expires_at, relative) if expires_at else relative

    result = {
        'uid': uid,
        'access_token': access_token,
        'refresh_token': refresh_token,
        'refresh_succeeded_at': issued,
        'expires_at': expires_at,
        'domain': field_text('domain'),
        'realm': realm,
        'enterprise_id': field_text('enterpriseId', 'enterprise_id', numeric=True),
        'nickname': str(value('nickname', 'name') or ''),
        'device_token': field_text('device_token'),
        'proxy': field_text('proxy'),
        '_filename': filename,
    }
    # 账号级「不参与定时任务」（issue #437）：导出包里有这个键才透传；缺省
    # **不写**，由 write_auth_file 沿用旧文件的值（覆盖导入不该静默清掉它）。
    if 'skip_tasks' in raw:
        result['skip_tasks'] = raw.get('skip_tasks') is True
    if 'priority' in raw:
        result['priority'] = wb2api._validate_priority(raw['priority'])
    if isinstance(raw.get('weight'), (int, float)) and not isinstance(raw.get('weight'), bool):
        result['weight'] = raw.get('weight')
    if 'credit_reserve' in raw:
        result['credit_reserve'] = validate_credit_reserve(raw['credit_reserve'])
    return result


def _uploaded_entries(raw: object) -> list[object]:
    """Expand common single-account and multi-account export shapes."""
    if isinstance(raw, dict) and isinstance(raw.get('accounts'), list):
        entries = raw['accounts']
    elif isinstance(raw, list):
        entries = raw
    else:
        entries = [raw]
    if not entries:
        raise ValueError('JSON 中没有账号条目')
    return entries


@router.get('/accounts/export')
def export_accounts(
    request: Request,
    upstream_id: int | None = Query(None),
    user: dict = Depends(security.require_session_admin),
) -> StreamingResponse:
    """Export one JSON file per account from the selected group."""
    group = _group(upstream_id)
    auth_dir = _require_dir(group)
    base = auth_dir.resolve()
    files = sorted(auth_dir.glob('workbuddy*.json'))
    files += sorted(auth_dir.glob('workbuddy*.json.disabled'))

    payload = io.BytesIO()
    written = 0
    seen: set[str] = set()
    with zipfile.ZipFile(payload, mode='w', compression=zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            try:
                if not path.is_file() or path.resolve().parent != base:
                    continue
                raw = path.read_bytes()
                json.loads(raw.decode('utf-8'))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                logger.warning('跳过无法导出的账号文件 file=%s', path.name)
                continue
            out_name = _export_account_name(path)
            if out_name in seen:
                # `.json` 与 `.json.disabled` 同时存在（手工拷贝或异常状态）时，
                # 两者会折成同一个导出名（`.disabled` 被剥掉才能重新导入）——
                # zip 里出现**重复条目**，解压方行为依工具而异（Python 打包时
                # 自己都会告警）。保留先扫到的 enabled 那一份（上游实际加载的
                # 就是它），后续同名跳过。
                logger.warning('同名账号文件重复，跳过 file=%s', path.name)
                continue
            seen.add(out_name)
            archive.writestr(out_name, raw)
            written += 1

    payload.seek(0)
    ip = client_ip(request)
    security.audit(user, 'accounts.export', group['name'],
                   f'导出 {written} 个账号文件（含凭据）；来源 {ip}', ip=ip)
    if written >= _BULK_EXPORT_ALERT:
        # 只写 journal，不改返回体：导出本身是合法功能，告警属于旁路。
        logger.warning('批量导出账号凭据 user=%s count=%d ip=%s upstream=%s',
                       (user or {}).get('username', ''), written, ip, group['name'])
    return StreamingResponse(
        payload,
        media_type='application/zip',
        headers={
            'Content-Disposition': 'attachment; filename="accounts.zip"',
            # 包里是账号凭据：明确不许任何中间层或浏览器缓存它（审计留痕是另一半）。
            'Cache-Control': 'no-store, no-cache, must-revalidate, private',
            'Pragma': 'no-cache',
        },
    )


@router.post('/accounts/upload')
async def upload_accounts(
    request: Request,
    files: list[UploadFile] = File(...),
    upstream_id: int | None = Query(None),
    overwrite: bool = Query(False),
    user: dict = Depends(security.require_session_admin),
) -> dict:
    """Import one or more account JSON files, preserving the existing account flow."""
    group = _group(upstream_id)
    auth_dir = _require_dir(group)
    uploaded: list[dict] = []
    added: list[dict] = []
    overwritten: list[dict] = []
    rejected: list[dict] = []
    failed: list[dict] = []

    for upload in files:
        name = upload.filename or '未命名文件'
        # 名字不是 .json 的，**在进 try 之前**直接给出可操作的原因。
        #
        # 以前这条检查抛的 ValueError 会落进下面 `except ValueError` 的兜底分支，
        # 被统一换成「文件内容无效」——用户传 PDF / CSV / 或**直接传导出得到的
        # ZIP 包**，看到那句话完全不知道下一步干什么（现场：连传两个非 JSON
        # 文件都被这句打回；导出侧文案还写着「可直接用于另一台面板导入」，进一步
        # 坐实了「ZIP 可以直接传」的误判）。这里把「支持什么、ZIP 该怎么办」一次说清。
        if not name.lower().endswith('.json'):
            failed.append({
                'file': name,
                'message': '只支持 .json 文件：请上传面板导出的账号 JSON（ZIP 导出包请先解压）',
            })
            continue
        try:
            content = await upload.read(_ACCOUNT_UPLOAD_MAX_BYTES + 1)
            if len(content) > _ACCOUNT_UPLOAD_MAX_BYTES:
                raise ValueError('文件不能超过 2 MB')
            raw = load_account_json(content.decode('utf-8-sig'), upload=True)
            for entry in _uploaded_entries(raw):
                try:
                    account = _uploaded_account(entry, name)
                    if account['proxy']:
                        try:
                            config.account_proxy({'proxy': account['proxy']})
                        except ValueError as exc:
                            raise _InvalidUploadProxy(str(exc)) from exc
                    filename, existed = tencent.write_auth_file(
                        account, auth_dir, allow_overwrite=overwrite,
                        imported_device_token=account['device_token'])
                    renew.note_saved_expiry(account)
                    creditsvc.credentials_changed(account['uid'], auth_dir)
                    # 账号元数据已随凭据在同一把锁内一次写完，不再用旧快照二次覆盖。
                    saved = wb2api._read_account_json(auth_dir / filename)
                    if not existed:
                        db.record_account_added(account['uid'], auth_dir)
                    # 国际版账号导入后自动完成地区注册激活 + 领取 trial（非阻断：失败不回滚导入）。
                    init_summary: dict | None = None
                    if config.GLOBAL_AUTO_INIT and realm_of(saved.get('auth') or {}) == 'global':
                        try:
                            init_auth = globalinit.auth_dict_from_raw(
                                saved, auth_dir, is_default_group=bool(group.get('is_default')))
                            init_auth['_credit_file'] = filename
                            init_summary = await globalinit.init_stored_account(init_auth, account['uid'])
                        except Exception as exc:  # noqa: BLE001
                            logger.warning('导入国际版账号自动初始化异常（%s）', type(exc).__name__)
                            init_summary = {
                                'ok': False,
                                'registered': False,
                                'trial_claimed': False,
                                'region': '',
                                'region_source': '',
                                'activated': False,
                                'message': '自动初始化失败',
                            }
                    reload.request_reload_or_restart(account['uid'], upstream=_reload_target(group))
                    item: dict = {'file': filename, 'uid': account['uid'], 'updated': existed}
                    if init_summary is not None:
                        item['init'] = init_summary
                    uploaded.append(item)
                    (overwritten if existed else added).append(item)
                except tencent.AccountExistsError as exc:
                    rejected.append({'file': name, 'uid': exc.uid, 'message': '账号已存在，未覆盖'})
                except tencent.AuthFileChangedError:
                    rejected.append({'file': name, 'message': '账号身份不一致或存在较新的登录，未覆盖'})
                except RefreshLockBusy:
                    rejected.append({'file': name, 'message': '账号正在更新，请稍后重试导入'})
                except _InvalidUploadProxy:
                    logger.info('导入账号线路校验失败')
                    rejected.append({'file': name, 'message': '账号线路无效'})
                except ValueError:
                    logger.info('导入账号条目校验失败')
                    rejected.append({'file': name, 'message': '账号条目无效'})
                except Exception as exc:
                    logger.warning('账号条目导入失败（%s）', type(exc).__name__)
                    failed.append({'file': name, 'message': '账号导入失败'})
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            logger.info('账号文件格式校验失败（%s）', type(exc).__name__)
            failed.append({'file': name, 'message': '文件格式无效'})
        except ValueError as exc:
            if str(exc) == '文件不能超过 2 MB':
                failed.append({'file': name, 'message': '文件不能超过 2 MB'})
            else:
                logger.info('账号文件校验失败')
                failed.append({'file': name, 'message': '文件内容无效'})
        except Exception as exc:
            logger.warning('账号文件导入失败（%s）', type(exc).__name__)
            failed.append({'file': name, 'message': '文件导入失败'})

    if uploaded or rejected:
        ip = client_ip(request)
        security.audit(user, 'accounts.import', group['name'],
                       f'新增 {len(added)} / 覆盖 {len(overwritten)} / '
                       f'拒绝 {len(rejected)} / 失败 {len(failed)}；来源 {ip}', ip=ip)
    if uploaded:
        # 导入会新增 / 改写账号文件：目录 mtime 虽已变，仍显式失效（同秒内多次
        # 导入时目录 mtime 可能不变，见 accountcache 的说明）。
        _invalidate_account_cache(group)
    return {
        'ok': not failed and not rejected,
        'uploaded': uploaded,
        'added': added,
        'overwritten': overwritten,
        'rejected': rejected,
        'failed': failed,
    }

# ── 服务端侧的授权轮询（用户反馈：被遮挡窗口的定时器节流）──────────────
#
# 前端每 2 秒轮询一次「授权好了没」，而浏览器对**被遮挡**（不是「不可见」）的窗口
# 会节流定时器：实测降成约 1 分钟一次，而 `document.hidden` 仍是 false、
# visibilitychange 也不触发——代码里那个兜底因此完全失效。
#
# 所以把「问腾讯」这件事搬到服务端（后台任务每 2 秒一次），前端只来读结果：
# 检测节奏与页面是否被遮挡无关，顺带避免多个窗口重复问腾讯。
_LOGIN_POLL_SECONDS = 2.0
_LOGIN_POLL_MAX = 300.0          # 后台最多盯 5 分钟，之后前台仍可按 state 有效期补查
_LOGIN_RESULT_TTL = 900.0        # 终态结果留 15 分钟，够前端被节流后回来取
_login_polls: dict[str, dict] = {}       # state → 响应（终态含成功结果）
_login_tasks: dict[str, asyncio.Task] = {}
_login_regions: dict[str, str] = {}      # 国际版地区可能晚于 auth/start 到达
# `_login_ready`：授权已经拿到、但**落盘失败**时把那份结果记下来（issue #146）。
# 为什么要记：落盘失败后前端会继续轮询同一个 state 重试落盘，而腾讯那边这次授权
# 可能已经不再报 ready —— 于是前端只拿到「等待中」，永远等下去（用户看到的就是
# 一直 waiting，日志里却在刷 200 OK）。记下结果后，重试完全走本端：重新落盘，
# 成功了就完成，失败则把「去修目录权限」那条可执行提示原样报给前端。
_login_ready: dict[str, tuple[dict, str, str, float]] = {}
# `_login_targets`：这张码是**针对某个已有账号**发的（「重登队列」里点重登）。
#
# 为什么要在服务端记（而不是让前端每次轮询都带上 uid）：后台轮询
# （`_poll_login_background`）与前端轮询走的是同一个 `auth_poll`，两条路都必须
# 遵守同一条约束，否则约束只是「界面上看起来有」。记在 state 上，所有入口
# 自动一致。
#
# 它解决两件在队列里反复出现的事：
#   1. **版本必须跟随账号**。扫码端点由 realm 决定，而 realm 以前只取自界面上
#      那个全局「国内版 / 国际版」开关 —— 在国际版账号上点重登、而界面停在
#      国内版时，拿到的是国内版的码，写回去的 `auth.realm` 也被改写成 cn，
#      于是这个国际版账号拿着一张国内版令牌去请求，聊天立刻 401、账号被系统
#      禁用，再也不会离开重登队列。目标账号已知，版本就不该再问界面。
#   2. **扫到的必须是它**。没有这层校验时，扫了另一个微信号等于「又添加了一个
#      账号」：目标账号的旧凭证原封不动，队列里那一行自然纹丝不动。用户看到的是
#      「重登成功了但队列里还在」。
_login_targets: dict[str, str] = {}      # state → 目标 uid


_login_attempts = count(1)


@dataclass
class _LoginBinding:
    # 管理员、管理令牌 ID（令牌名不唯一）、分组和实际目录全部在发码时确定。
    owner: tuple[str, int | None]
    group_id: int
    directory: Path
    realm: str
    created: float = field(default_factory=time.time)
    pending: asyncio.Task[dict] | None = None
    wait_until: float = 0
    timer: asyncio.TimerHandle | None = None
    uid: str = ''
    # 标签页恢复轮询时仍是原来的发码顺序，不能变成一次较新的授权。
    attempt: int = field(default_factory=lambda: next(_login_attempts), init=False)
    target_file: str = ''
    target_revision: str = ''
    target_enterprise: str = ''
    skip_tasks: bool = False
    proxy_name: str = ''
    route_version: bytes = field(default=b'', repr=False)


_login_owner: dict[str, _LoginBinding] = {}


async def _login_user(request: Request, user: dict = Depends(security.require_admin)) -> dict:
    return {**user, '_token_id': getattr(request.state, 'token_id', None)}


def _owner_key(user: dict) -> tuple[str, int | None]:
    return str(user['username']), user.get('_token_id')


def _login_directory(group: dict) -> Path:
    try:
        return _require_dir(group).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail='无法确认登录分组的账号目录') from exc


def _login_binding(user: dict, group: dict, realm: str) -> _LoginBinding:
    return _LoginBinding(_owner_key(user), group['id'] or 0, _login_directory(group), realm)


def _login_route(target: dict) -> dict:
    return {key: target.get(key, '') for key in ('uid', 'nickname', 'proxy', 'proxy_session')}


def _route_version(route: dict) -> bytes:
    # 线路可能保持同名而更换地址。只在本次授权内比较，避免缓存代理密码。
    if not route.get('proxy'):
        return b''
    address = config.account_proxy(route)
    return hashlib.sha256(str(address or '').encode()).digest()


def _login_group(state: str, binding: _LoginBinding, *, check_target: bool = False) -> dict:
    # 等待授权、签到或重试期间，分组可能已被删除、改目录，目标账号也可能已迁走。
    if _login_owner.get(state) is not binding or _login_expiry(state, binding) <= time.time():
        raise HTTPException(status_code=409, detail='本次授权已失效，请重新扫码')
    group = _group(binding.group_id)
    if _login_directory(group) != binding.directory:
        _forget_login(state)
        raise HTTPException(status_code=409, detail='分组的账号目录已变更，请重新扫码')
    group['auth_dir'] = str(binding.directory)
    if check_target and (uid := _login_targets.get(state)):
        try:
            target = _relogin_target(uid, group)
        except HTTPException:
            _forget_login(state)
            raise
        changed = (not target or target['realm'] != binding.realm or target.get('realm_unavailable')
                   or (binding.target_file and (
                       target['file'] != binding.target_file
                       or target['revision'] != binding.target_revision
                       or target['enterprise_id'] != binding.target_enterprise)))
        if not changed and binding.route_version:
            try:
                changed = _route_version(_login_route(target)) != binding.route_version
            except ValueError:
                changed = True
        if changed:
            _forget_login(state)
            raise HTTPException(status_code=409, detail='重登账号或绑定线路已变更，请刷新账号列表后重试')
    elif check_target and binding.route_version:
        try:
            valid = _route_version({'proxy': binding.proxy_name}) == binding.route_version
        except ValueError:
            valid = False
        if not valid:
            _forget_login(state)
            raise HTTPException(status_code=409, detail='授权期间线路已变更，请重新扫码')
    return group


def _relogin_target(uid: str, group: dict) -> dict | None:
    """按 uid 定位要重登的那个账号（含文件、昵称、版本）。

    返回 None = 这个分组里没有这个账号（调用方据此拒绝发码：给一个不存在的账号
    发码，用户扫完才发现写不进去，是最糟的顺序）。

    为什么连 `.json.disabled` 也认：面板「临时停用」只是改名，账号仍是同一个。
    这时重登**可以**刷新凭证（`write_auth_file` 会就地写那份改名后的文件），
    但它不会替用户把「停用」解除 —— 那要看 `panel_disabled` 这位，界面上说清楚。
    """
    uid = str(uid or '').strip()
    if not uid:
        return None
    base = _require_dir(group)
    found = None
    for path in (sorted(base.glob('workbuddy*.json'))
                 + sorted(base.glob('workbuddy*.json.disabled'))):
        try:
            revision = wb2api.account_revision(path)
            raw = wb2api._read_account_json(path)
        except Exception:  # noqa: BLE001 —— 坏文件不参与匹配
            continue
        acct = raw.get('account', raw) or {}
        if not isinstance(acct, dict) or str(acct.get('uid') or '') != uid:
            continue
        if found or not revision or revision != wb2api.account_revision(path):
            raise HTTPException(status_code=409, detail='同一账号存在冲突或正在更新，请核对账号目录后重试')
        found = {
            'uid': uid,
            'file': path.name,
            'revision': revision,
            'enterprise_id': str(acct.get('enterpriseId') or acct.get('enterprise_id') or raw.get('enterprise_id') or ''),
            'proxy': str(raw.get('proxy') or '').strip(),
            'proxy_session': str(raw.get('proxy_session') or ''),
            'nickname': str(acct.get('nickname') or ''),
            # 重登会写回账号版本。临时关闭国际版转发不能把已存国际版改成国内版。
            'realm': stored_realm(raw),
            **({'realm_unavailable': True} if routable_realm(raw) is None else {}),
            'panel_disabled': path.name.endswith('.disabled'),
            'skip_tasks': raw.get('skip_tasks') is True,
        }
    return found


def _cancel_other_login_polls(state: str, current: _LoginBinding) -> None:
    """同一用户又发了一张新码：把旧码的后台轮询收掉。

    不发新码就换码的路径只有一条 —— 用户在弹窗里改地区（前端会重新申请）。
    不收的话，每改一次地区就多一个轮询在替一张废码问腾讯，5 分钟内都在跑，
    而「避免重复调用腾讯」正是把轮询搬到服务端的理由之一。
    同一用户的多扇窗口同理：只保留最新的那张码有后台轮询；旧的窗口靠自己的
    前端轮询照常能拿到结果（那条路径一直可用，只是不享受后台加速）。
    """
    for st, task in list(_login_tasks.items()):
        binding = _login_owner.get(st)
        if (st == state or not binding or binding.attempt >= current.attempt or binding.owner != current.owner
                or binding.group_id != current.group_id):
            continue
        if task is None or task.done():
            # 已跑完的别动：它的终态结果前端可能还没来取（结果留 TTL 那么久）
            continue
        task.cancel()
        _login_tasks.pop(st, None)
        # 旧窗口仍能前台补查。身份、地区和目标必须保留到对应授权失效。
        logger.info('同一用户重新发码，已停止旧码的后台轮询')


def _forget_login(state: str) -> None:
    tencent.drop_state(state)
    binding = _login_owner.pop(state, None)
    if binding and binding.timer:
        binding.timer.cancel()
    _login_polls.pop(state, None)
    _login_tasks.pop(state, None)
    _login_regions.pop(state, None)
    _login_targets.pop(state, None)
    _login_ready.pop(state, None)
    _provisioned_states.pop(state, None)


def _discard_older_logins(state: str) -> None:
    # 新登录写入成功后，使同一目录、同一 UID 较早的签到中请求和待重试备忘失效。
    # 其他账号和其他目录仍可在自己的窗口完成登录。
    current = _login_owner.get(state)
    if not current or not current.uid:
        return
    for other, prior in list(_login_owner.items()):
        if (prior.directory == current.directory and prior.uid == current.uid
                and prior.attempt < current.attempt and other not in _login_polls):
            _forget_login(other)


def _login_expiry(state: str, binding: _LoginBinding) -> float:
    if cached := _login_polls.get(state):
        return float(cached.get('_at') or 0) + _LOGIN_RESULT_TTL
    expires = binding.created + tencent.STATE_TTL
    if ready := _login_ready.get(state):
        return min(expires, ready[3] + _LOGIN_RESULT_TTL, ready[0].get('expires_at') or expires)
    return expires


def _schedule_login_expiry(state: str, binding: _LoginBinding) -> None:
    # 即使用户关掉页面、不再发码，未能落盘的凭证也必须定时释放。
    if _login_owner.get(state) is not binding:
        return
    if binding.timer:
        binding.timer.cancel()
    delay = _login_expiry(state, binding) - time.time()
    if delay > 0:
        binding.timer = asyncio.get_running_loop().call_later(
            delay, _schedule_login_expiry, state, binding)
    else:
        _forget_login(state)


def _prune_login_polls() -> None:
    # 清掉过期结果（state 是短命的，但别让它无限增长）
    now = time.time()
    for state, binding in list(_login_owner.items()):
        if _login_expiry(state, binding) <= now:
            _forget_login(state)


def _today_start() -> int:
    """本地时区「今天 0 点」的 epoch 秒 —— 签到状态按**自然日**判定。

    两件事都要求自然日口径：

      · 腾讯侧签到就是按自然日算的（重复签到时它回 10001「今日已签到」）；
      · 界面要回答的是「今天签没签」，不是「最近 24 小时签没签」。

    为什么用本地时间而不是 UTC：容器 TZ=Asia/Shanghai（见 docker-compose.yml），
    这里若按 UTC 取当天 0 点，中国时间每天 08:00 之前会被算成「昨天」——
    表现为早上刚签完，界面又说没签。
    """
    now = datetime.datetime.now()
    return int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def _checkin_scope(group: dict, realm: str) -> str:
    """同名账号只认本分组、本目录、本版本的成功记录，日志不存令牌或目录原文。"""
    if not group.get('auth_dir') or realm not in ('cn', 'global'):
        return ''
    identity = [group.get('id') or 0, accountrisk.scope_of(group['auth_dir']), realm]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=True).encode()).hexdigest()


def _checkin_done(group: dict, accounts: list[dict]) -> dict[tuple[str, str], int]:
    """合并本地记录和本组网关确认的签到。汇总、积分变动和 uid 前缀都不能证明已签。"""
    since = _today_start()
    done = {
        (realm, uid): ts
        for realm in {stored_realm(a) for a in accounts}
        for uid, ts in db.checkin_done_since(since, scope=_checkin_scope(group, realm)).items()
    }
    now = int(time.time())
    for account in accounts:
        ts = account.get('checkin_at')
        uid = str(account.get('uid') or '')
        # 企业回执只能展示在当前匹配的那一行。批量签到中 (realm, uid) 专指个人账号。
        if type(ts) is int and since <= ts <= now and uid and not account.get('enterprise_id'):
            key = (stored_realm(account), uid)
            done[key] = max(done.get(key, 0), ts)
    return done


def _group(upstream_id: int | None) -> dict:
    """解析这次操作作用于哪个**分组**：None / 0 = 默认分组，否则查上游记录。

    账号相关接口有十几个，每一个都要回答同一个问题——「这次操作读哪个目录、
    问哪个上游实例」。集中在一处：默认分组的定义、未知分组的报错、空目录的
    判定只有一份；多分组特性最容易错的地方就是某条路径忘了带分组、静默落到
    默认分组上（那会让「B 组的账号」显示成 A 组的，判断全错）。
    """
    if not isinstance(upstream_id, int) or upstream_id == 0:
        # 非 int 一律当「默认分组」：直呼路由函数（测试 / 内部复用）时拿到的是
        # FastAPI 的 Query 默认哨兵而不是 None——放过它就会误报「分组不存在」。
        return upstreamsvc.default_upstream()
    row = upstreamsvc.get_upstream(upstream_id)
    if row is None:
        raise HTTPException(status_code=404, detail='分组不存在（可能已被删除）')
    return row


def _group_dir(group: dict) -> Path | None:
    """分组的本地账号目录；未配置时返回 None（该分组只做密钥转发）。"""
    raw = str(group.get('auth_dir') or '').strip()
    return Path(raw) if raw else None


def _account_cache_key(read: accountcache.Read, base_dir: Path | None) -> tuple:
    """账号列表缓存的键：分组、网关、鉴权范围、目录和目录 mtime（issue #444、#623）。

    mtime 放进键里是为了让「增删账号 / 改名禁用」这类文件动作自动换键，
    不必依赖每条写路径都记得失效缓存——漏一条也只是多一次扫描，不会返回旧列表。
    目录不存在（分组未配置账号目录）时用 0，缓存键仍按分组隔离。
    """
    stamp = 0
    if base_dir is not None:
        try:
            stamp = base_dir.stat().st_mtime_ns
        except OSError:
            stamp = 0
    # 午夜即使还在短缓存内，也不能复用昨日的签到状态。
    return (*read.source, stamp, _today_start())


def _invalidate_account_cache(group: dict) -> None:
    """本分组的账号列表缓存作废（写操作收尾统一走这里）。"""
    accountcache.invalidate(group.get('id'))


async def _read_pool_status(group: dict, *, read: accountcache.Read | None = None) -> dict:
    """同一轮的列表和账号状态读取同一份网关响应。重试不沿用失败或残缺的快照。"""
    return await (read or accountcache.Read(group, upstreamsvc.forward_api_key(group))).live_status()


def _pool_signature(status: dict) -> tuple | None:
    """只比较可能改变身份、可用性和余额的字段。顺序、在途计数和倒计时不影响命中。"""
    rows = status.get('accounts')
    if status.get('connected') is not True or not isinstance(rows, list) or status.get('status_error'):
        return None
    members = {}
    for item in rows:
        if not isinstance(item, dict) or not item.get('uid'):
            return None
        identity = str(item['uid']), str(item.get('realm') or '')
        if identity in members:
            return None
        risk = item.get('refresh_risk') or {}
        if not isinstance(risk, dict):
            return None
        # 6004 仅暂停特定模型。保留绝对截止和真实重置时间，忽略网关每秒更新的倒计时。
        limits = item.get('rate_limited_models')
        model_limits = frozenset(
            (m['model'], str(m.get('reason') or ''), str(m.get('until') or ''), str(m.get('reset_at') or ''))
            for m in limits if isinstance(m, dict) and isinstance(m.get('model'), str)
        ) if isinstance(limits, list) and limits else None
        errors, successes = item.get('err_total'), item.get('success_count')
        never_succeeded = (type(errors) in (int, float) and errors > 0
                           and (type(successes) not in (int, float) or successes == 0))
        members[identity] = (
            item.get('enterprise_id'), item._source if isinstance(item, wb2api.LocalPoolAccount) else None,
            item.get('refresh_succeeded_at'), item.get('realm_unavailable'), item.get('credits'),
            item.get('checkin_at'), item.get('checkin_scope'),
            item.get('credit_reserve'), item.get('disabled'), item.get('disabled_reason'),
            item.get('manual_disabled'), item.get('manual_reason'), item.get('cooling'),
            item.get('cool_reason', item.get('reason')), risk.get('paused'), risk.get('needs_review'),
            risk.get('until'), model_limits, never_succeeded,
        )
    return members, status.get('inactive_auth'), status.get('ambiguous_uids')


async def _observe_pool(group: dict, read: accountcache.Read, key: tuple, local: bool) -> tuple[dict, tuple | None]:
    status = grouppool.group_pool_status(group) if local else await _read_pool_status(group, read=read)
    signature = _pool_signature(status)
    if not read.accept(key, signature):
        # 读取期间账号已被修改，或者更新的请求已完成。旧余额与认证结果均不能交给前端。
        return {'connected': False, 'status_error': 'unavailable'}, None
    return status, signature


def _current_pool_status(local: list[dict], status: dict) -> bool:
    # 已通过 _pool_signature 确认名单完整。只要该身份已有明确匹配，旁边的旧副本就不影响缓存。
    refreshed: dict[tuple[str, str], set[int]] = {}
    for a in local:
        if not a.get('disabled_by_panel') and a.get('refresh_succeeded_at') is not None:
            refreshed.setdefault((a['uid'], a.get('realm') or 'cn'), set()).add(a['refresh_succeeded_at'])
    for item in status['accounts']:
        if 'refresh_succeeded_at' not in item:
            continue
        uid, version = str(item['uid']), item.get('realm') or ''
        realms = (version,) if version else ('cn', 'global')
        for realm in realms:
            stamps = refreshed.get((uid, realm))
            if stamps and item['refresh_succeeded_at'] not in stamps:
                return False
    return True


def _require_dir(group: dict) -> Path:
    """要求该分组可管理账号：没有本地账号目录就明确拒绝。

    为什么必须拒绝而不是落到默认目录：那会把 B 组的账号加到 A 组去（或相反），
    而两种结果在界面上都「看起来成功了」——隔离失效且无人察觉。宁可报错。
    """
    d = _group_dir(group)
    if d is None:
        raise HTTPException(
            status_code=409,
            detail=(f"分组「{group['name']}」没有配置本地账号目录，无法在面板里管理"
                    "它的账号；请到「设置 → 上游」为它填写账号目录（与那套上游实例"
                    "的 auths 目录一致）"),
        )
    return d


def _reload_target(group: dict) -> dict | None:
    """转给 reload 模块的分组参数：默认分组传 None（既有行为逐字不变）。

    默认上游的启停走 WB2API_MODE / 启停脚本那套（native 部署依赖它），
    只有非默认分组才按「容器名」重启。
    """
    return None if group.get('is_default') else group


@router.get('/desktop-status')
def account_desktop_status(user: dict = Depends(security.require_session_admin)) -> dict:
    """桌面端登录态状态：是否挂载、是否可写、当前登录 uid、是否可切回。

    未配置时不读取桌面会话。启用后用临时文件检查目录权限，不改登录态。
    """
    return {'ok': True, **desktopswitch.desktop_status()}


@contextmanager
def _account_file_operation():
    """只翻译文件操作的异常。锁由同步服务函数持有，遇到续期冲突立即返回。"""
    try:
        yield
    except RefreshLockBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc) or '该账号正在续期，请稍后重试') from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail='账号文件不存在') from exc
    except FileExistsError as exc:
        detail = '目标分组目录或账号文件冲突' if exc.filename else str(exc)
        raise HTTPException(status_code=409, detail=detail) from exc
    except CreditReserveConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except tencent.AuthFileChangedError as exc:
        raise HTTPException(status_code=409, detail='账号文件正在变更，请刷新列表后重试') from exc
    except OSError as exc:
        raise HTTPException(status_code=409, detail='无法修改账号文件，请检查目录权限和文件状态') from exc


@router.get('/proxies')
def available_proxies(request: Request, regions: bool = False,
                      user: dict = Depends(security.current_user)) -> dict:
    routes = config.proxy_routes()
    result = {'routes': sorted(routes), 'default': config.DEFAULT_ACCOUNT_PROXY}
    # 选线路只需要地区。旧客户端、只读用户和 API Token 仍只拿到线路名。
    if (regions and user.get('role') == 'admin'
            and getattr(request.state, 'token_id', None) is None):
        result['regions'] = {
            name: probe['country'] for name, probe in proxyroutes.health(routes).items()
            if name in routes and probe.get('ok') and probe.get('country')
        }
    return result


@router.put('/accounts/{filename}/proxy')
async def account_set_proxy(
    filename: str, body: dict = Body(...),
    upstream_id: int | None = Query(None),
    user: dict = Depends(security.require_admin),
) -> dict:
    name = body.get('proxy')
    if not isinstance(name, str):
        raise HTTPException(status_code=400, detail='proxy 必须是线路名或空字符串')
    name = name.strip()
    group = _group(upstream_id)
    base_dir = _require_dir(group)
    # 与批量分配、线路改名/删除保持同一顺序：先锁线路表，再锁账号文件。
    with _account_file_operation(), upstream_config_lock():
        config.account_proxy({'proxy': name})
        result = wb2api.set_account_proxy(filename, name, base_dir)
    creditsvc.invalidate(auth_dir=base_dir)
    _invalidate_account_cache(group)
    scheduled = reload.request_restart(_reload_target(group))
    return {'ok': True, **result, 'reload_triggered': scheduled}


@router.put('/accounts/{filename}/weight')
async def account_set_weight(
    filename: str, body: dict = Body(...),
    upstream_id: int | None = Query(None),
    user: dict = Depends(security.require_admin),
) -> dict:
    """设置 / 清除账号手写权重（issue #187）。

    权重是**乘数**不是优先级：上游本来就按「余额 + 快过期占比 + 闲置时长」加权
    随机选号（见 pool.weightOf），这里把结果再乘该值 —— 2 表示同等条件下被抽中的
    机会约为默认的两倍。它不改变可用性（冷却 / 禁用 / 在途占满照旧拦截），也不会
    让低权重的号彻底饿死（固定优先会让闲置号的积分白过期，这正是 #187 另一半
    诉求要避免的）。

    `weight` 传 0 = 恢复默认（等价 1.0，并从文件里删掉该键）。

    为什么改完要重载上游：权重在上游是**加载时**解析进内存的（auth.Parse），
    磁盘改完不重载不生效 —— 与「出口线路」同一套机制。
    """
    group = _group(upstream_id)
    with _account_file_operation():
        result = wb2api.set_account_weight(filename, body.get('weight', 0),
                                           _require_dir(group))
    security.audit(user, 'update_account_weight', filename, f"weight={result['weight']}")
    _invalidate_account_cache(group)
    scheduled = reload.request_restart(_reload_target(group))
    return {'ok': True, **result, 'reload_triggered': scheduled}


@router.put('/accounts/{filename}/priority')
async def account_set_priority(
    filename: str, body: dict = Body(...),
    upstream_id: int | None = Query(None),
    user: dict = Depends(security.require_admin),
) -> dict:
    """设置 / 清除账号路由优先级（默认 0，范围 -1000..1000；0 = 清除）。

    上游选号先只在最高可用 priority 层内进行；需要新 Go 补丁 0121 才生效。
    """
    group = _group(upstream_id)
    base_dir = _require_dir(group)
    with _account_file_operation():
        result = wb2api.set_account_priority(filename, body.get('priority', 0), base_dir)
    security.audit(user, 'update_account_priority', filename,
                   f"priority={result['priority']}")
    _invalidate_account_cache(group)
    scheduled = reload.request_restart(_reload_target(group)) if result.get('changed', True) else False
    return {'ok': True, **result, 'reload_triggered': scheduled}


@router.put('/accounts/priorities')
async def accounts_save_priorities(
    body: dict = Body(...),
    user: dict = Depends(security.require_admin),
) -> dict:
    """批量保存账号路由编排结果（priority 列表；单条失败逐条回报，不中断）。"""
    items = (body or {}).get('items')
    if not isinstance(items, list) or not items:
        raise HTTPException(status_code=400, detail='items 必须是非空数组')
    raw_upstream = (body or {}).get('upstream_id')
    upstream_id: int | None = None
    if raw_upstream not in (None, '', 0, '0'):
        try:
            upstream_id = int(raw_upstream)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail='upstream_id 不合法') from None
    group = _group(upstream_id)
    auth_dir = _require_dir(group)
    try:
        results = await asyncio.to_thread(wb2api.save_account_priorities, items, auth_dir)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    changed = [r for r in results if r.get('ok')]
    if changed:
        _invalidate_account_cache(group)
        security.audit(user, 'save_account_priorities', '',
                       f"{len(changed)}/{len(results)} 个账号")
        scheduled = reload.request_restart(_reload_target(group))
    else:
        scheduled = False
    return {'ok': all(r.get('ok') for r in results), 'results': results,
            'saved': len(changed), 'reload_triggered': scheduled}


@router.get('/accounts/routing')
def get_account_routing(user: dict = Depends(security.current_user)) -> dict:
    """读取账号路由编排网关策略（只读对所有登录用户开放）。"""
    return config.account_routing_config()


@router.put('/accounts/routing')
async def save_account_routing(body: dict = Body(...),
                               user: dict = Depends(security.require_session_admin)) -> dict:
    """保存账号路由编排网关策略（仅管理员）。"""
    try:
        saved = await asyncio.to_thread(config.save_account_routing_config, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    security.audit(user, 'update_account_routing', '', json.dumps(saved, ensure_ascii=False))
    # config.json 为单文件挂载时原子替换后容器内看不到新文件，沿用线路表同款重载探测。
    await reload.proxy_routes_changed()
    return saved


@router.put('/accounts/{filename}/credit-reserve')
async def account_credit_reserve(
    filename: str,
    request: Request,
    body: dict = Body(...),
    upstream_id: int | None = Query(None),
    user: dict = Depends(security.require_admin),
) -> dict:
    """设置单账号的余额保留值（#599），仅显式整数 0 清除。"""
    if 'upstream_id' in body:
        raise HTTPException(status_code=400, detail='请通过查询参数指定 upstream_id')
    if 'expected_uid' in body and body['expected_uid'] is None:
        raise HTTPException(status_code=400, detail='expected_uid 必须是非空字符串')
    group = _group(upstream_id)
    auth_dir = _require_dir(group)
    with _account_file_operation():
        # FastAPI 的 dict 此时已丢失重复键，需要从缓存的原始请求体复核。
        load_account_json(await request.body())
        result = await asyncio.to_thread(
            wb2api.set_account_credit_reserve, filename, body.get('credit_reserve'), auth_dir,
            expected_uid=body.get('expected_uid'))
    if result['changed']:
        _invalidate_account_cache(group)
        security.audit(user, 'update_account_credit_reserve', filename,
                       f"upstream_id={group['id'] or 0} credit_reserve={result['credit_reserve']}")
    # 配套上游监视账号文件并自动重载，本地分组在下一次请求读取，无需中断服务。
    return {'ok': True, **result, 'reload_triggered': False}


def _require_desktop_switch() -> None:
    # 未启用时连账号池里的登录凭据也不读取。
    try:
        desktopswitch.require_configured()
    except desktopswitch.DesktopSwitchError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post('/accounts/{filename}/switch-desktop')
async def account_switch_desktop(
    filename: str,
    request: Request,
    body: dict = Body(default={}),
    upstream_id: int | None = Query(None),
    user: dict = Depends(security.require_session_admin),
) -> dict:
    """把该账号切换到 WorkBuddy 桌面端登录态（顶掉桌面端当前登录的账号）。

    与账号池无关：改的是桌面端 ~/.workbuddy 的登录会话文件，让桌面 App 通过
    fs.watch 自动重载到这个账号。账号文件一个字节都不改，所以不动本端缓存、
    也不重载上游容器；桌面端的刷新走 CDP（端口 WB_DESKTOP_CDP_PORT，默认 9351）。

    这是高危操作（会覆盖真人正在用的桌面登录态），因此要求会话管理员、
    禁止 API Token 调用（安全理由同导出 / 导入）。
    """
    _require_desktop_switch()
    group = _group(upstream_id)
    auth_dir = _require_dir(group)
    try:
        raw = wb2api.read_account_file_any(filename, auth_dir)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail='账号文件不存在') from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    product = str(body.get('product') or '').strip().lower() or None
    if product not in (None, 'cn', 'global'):
        raise HTTPException(status_code=400, detail='product 只能是 cn / global')
    try:
        result = desktopswitch.switch_account(
            raw, product=product, do_reload=body.get('reload', True) is not False,
            source_path=auth_dir / filename,
        )
    except desktopswitch.DesktopSwitchError as exc:
        # 桌面端目录不存在 / 不可写（Docker、沙箱、非 macOS）都在这里给出明确提示。
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    ip = client_ip(request)
    security.audit(user, 'switch_desktop_account', filename,
                   f"product={result['product']} uid={result['uid']} 来源 {ip}", ip=ip)
    return {'ok': True, **result}


@router.post('/accounts/{filename}/switch-desktop/restore')
async def account_switch_desktop_restore(
    filename: str,
    request: Request,
    body: dict = Body(default={}),
    upstream_id: int | None = Query(None),
    user: dict = Depends(security.require_session_admin),
) -> dict:
    """把 WorkBuddy 桌面端切回切换前的原账号（恢复整份备份 .info）。"""
    _require_desktop_switch()
    group = _group(upstream_id)
    auth_dir = _require_dir(group)
    try:
        raw = wb2api.read_account_file_any(filename, auth_dir)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail='账号文件不存在') from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    product = str(body.get('product') or '').strip().lower() or None
    if product not in ('cn', 'global'):
        raise HTTPException(status_code=400, detail='product 只能是 cn / global')
    # 旧版客户端只传文件名和产品。即使没有页面快照，也要按账号文件复核桌面当前 UID。
    expected_uid = desktopswitch.account_uid(raw)
    current_uid = body.get('current_uid')
    if not expected_uid or (current_uid is not None and str(current_uid) != expected_uid):
        raise HTTPException(status_code=409, detail='账号文件已变化，未执行切回。请刷新账号页后重试。')
    try:
        if desktopswitch.choose_product(raw) != product:
            raise desktopswitch.DesktopSwitchError('账号和桌面端版本不一致，未执行切回。')
        result = desktopswitch.restore_account(
            product, expected_uid=expected_uid, do_reload=body.get('reload', True) is not False,
        )
    except desktopswitch.DesktopSwitchError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    ip = client_ip(request)
    security.audit(user, 'restore_desktop_account', filename,
                   f"product={product} uid={result['uid']} 来源 {ip}", ip=ip)
    return {'ok': True, **result}


@router.post('/accounts/skip-tasks')
async def account_set_skip_tasks(
    body: dict = Body(...),
    user: dict = Depends(security.require_admin),
) -> dict:
    """设置 / 清除账号级「不参与定时任务」开关（issue #437）。

    开启后，自动签到、旅行、活跃、开学季和夜猫子等成长活动会跳过该账号。
    此设置不改变转发和令牌续期策略。

    body: `{file?, uid?, enabled: bool, upstream_id?, reload?}` —— `file` 与 `uid`
    二选一，都传时以 `file` 为准；`enabled` 必须是布尔值（不接受 "true"/1 这类
    弱类型，避免把非 JSON bool 写进上游文件——上游 auth.Parse 对 bool 字段是
    严格解析的）。分组也走 body（本端点的写参数一律 JSON body，见
    test_request_binding 的 query 审计）。
    写的是 auth 文件顶层 `skip_tasks`，读—改—原子写，**其余字段与未知键原样保留**。

    与「临时停用」的区别：停用（改名 / manual_disabled）会改变转发行为；本开关
    **不影响转发**，只影响任务。
    """
    if not isinstance(body.get('enabled'), bool):
        raise HTTPException(status_code=400, detail='enabled 必须是布尔值')
    filename = str(body.get('file') or '').strip()
    uid = str(body.get('uid') or '').strip()
    if not filename and not uid:
        raise HTTPException(status_code=400, detail='必须提供 file 或 uid')
    raw_upstream = body.get('upstream_id')
    upstream_id: int | None = None
    if raw_upstream not in (None, '', 0, '0'):
        try:
            upstream_id = int(raw_upstream)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail='upstream_id 不合法') from None
    group = _group(upstream_id)
    auth_dir = _require_dir(group)
    with _account_file_operation():
        # 读整份 JSON + fsync + 原子替换：放到线程里，别在事件循环上做磁盘 I/O。
        result = await asyncio.to_thread(
            wb2api.set_account_skip_tasks,
            filename, bool(body['enabled']), auth_dir, uid=uid)
    if result['changed']:
        # 与其他写路径一致显式失效：网络/共享文件系统上目录 mtime 可能不够细。
        _invalidate_account_cache(group)
    security.audit(user, 'update_account_skip_tasks',
                   result['file'], f"skip_tasks={result['skip_tasks']}")
    scheduled = False
    if result['changed'] and body.get('reload', True) is not False:
        scheduled = reload.request_restart(_reload_target(group))
    return {'ok': True, **result, 'reload_triggered': scheduled}


@router.get('/accounts/speed-health')
async def account_speed_health(
    window: int = Query(900, ge=60, le=86400),
    upstream_id: int | None = Query(None),
    user: dict = Depends(security.require_admin),
) -> dict:
    """按实测吞吐给出「谁在慢档」和建议权重（**只读**，不动账号文件）。

    口径（与统计页 issue #214 一致）：
      · 生成耗时 = latency_ms - COALESCE(first_token_ms, 0)；
      · rate = completion_tokens / (生成耗时 / 1000)；
      · 只统计流式 + 200 + completion_tokens>=300 + 生成耗时为正的样本；
      · 基准取同池中位数（相对值），上游整体变慢时 score 仍接近 1。

    realm 隔离：cn / global 各算一份基准；同一 realm 被多个分组共用时
    `request_logs` 没有 upstream_id 可区分归属，返回 409 而不是给污染结论。
    """
    group = _group(upstream_id)
    auth_dir = _require_dir(group)
    data = await asyncio.to_thread(speedhealth.evaluate_group, auth_dir, window)
    if data.get('conflicts'):
        raise HTTPException(
            status_code=409,
            detail=('以下分组与当前分组共用同一版本（realm）：'
                    f'{"、".join(data["conflicts"])}。request_logs 没有 upstream_id 列，'
                    '无法区分请求属于哪个分组，因此不做池内比较。请先按 realm 拆开分组。'),
        )
    scheduler = await asyncio.to_thread(speedhealth.state)
    return {'window_seconds': window, 'scheduler': scheduler, **data}


@router.get('/accounts/speed-health/settings')
async def account_speed_health_settings(
    user: dict = Depends(security.require_admin),
) -> dict:
    """读自动降权的开关（默认关）与上次运行结果。"""
    return await asyncio.to_thread(speedhealth.state)


@router.put('/accounts/speed-health/settings')
async def account_speed_health_settings_put(
    body: dict = Body(...),
    user: dict = Depends(security.require_admin),
) -> dict:
    """改开关 / 间隔 / 窗口 / 是否预演。改完立即生效（调度器每轮重读设置）。"""
    try:
        saved = await asyncio.to_thread(speedhealth.save_settings, body)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    security.audit(user, 'update_speed_health', '', json.dumps(saved, ensure_ascii=False))
    return {'ok': True, **saved}


@router.post('/accounts/speed-health/run')
async def account_speed_health_run(
    user: dict = Depends(security.require_admin),
) -> dict:
    """立刻跑一轮（受 enabled 开关约束，不会绕过它；与调度器互斥）。"""
    result = await speedhealth.run_once()
    if result.get('skipped') == 'busy':
        raise HTTPException(status_code=409, detail='另一轮吞吐评估正在运行，请稍后重试')
    return result


def _speed_dry_run(body: dict) -> bool:
    """body.dry_run 默认 true；字符串/数字也按布尔语义收（不把 'false' 当真）。"""
    raw = body.get('dry_run', True) if isinstance(body, dict) else True
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() not in ('0', 'false', 'off', 'no')


@router.post('/accounts/speed-health/apply')
async def account_speed_health_apply(
    body: dict = Body(...),
    upstream_id: int | None = Query(None),
    user: dict = Depends(security.require_admin),
) -> dict:
    """把建议权重写进账号文件。`dry_run` 默认 true，只回显不落盘。

    降权同时记下原始权重与恢复时间（6 小时到期 / score 回到 HIGH_SCORE 提前
    恢复），见 services/speedhealth.py 的「恢复路径」。

    为什么**不**触发上游重启：权重写在账号文件里，上游每 5 秒轮询 auths 目录
    热加载（internal/pool/watch.go，upsertLocked 整体替换 *auth.Auth），
    5 秒内自然生效。重启会打断在途请求、清空上游内存状态，代价远大于收益——
    这一点与手动改权重那条路由不同，那里为了「立刻生效」才去重载。
    """
    dry = _speed_dry_run(body)
    try:
        window = int((body or {}).get('window', 900) or 900)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail='window 必须是整数秒') from exc
    window = max(60, min(86400, window))
    auth_dir = _require_dir(_group(upstream_id))
    out = await speedhealth.apply_for_group(auth_dir, window, dry_run=dry)
    if out.get('skipped') == 'busy':
        raise HTTPException(status_code=409, detail='另一轮吞吐评估正在运行，请稍后重试')
    if out.get('skipped') == 'group-conflict':
        raise HTTPException(
            status_code=409,
            detail=('以下分组与当前分组共用同一版本（realm）：'
                    f'{"、".join(out.get("conflict_groups") or [])}。'
                    'request_logs 没有 upstream_id 列，无法区分请求归属，已拒绝评估。'),
        )
    if not dry:
        for realm in out.get('realms') or []:
            for item in realm.get('applied') or []:
                if item.get('ok'):
                    security.audit(user, 'auto_account_weight',
                                   str(item.get('file') or ''),
                                   f"{item.get('from')}->{item.get('to')}")
            for item in realm.get('restored') or []:
                if item.get('ok'):
                    security.audit(user, 'restore_account_weight',
                                   str(item.get('file') or ''),
                                   f"{item.get('demoted_to')}->{item.get('original_weight')}")
        # 权重写进了账号文件（列表里带 weight 字段），作废本组缓存。
        _invalidate_account_cache(_group(upstream_id))
    return out


def _with_credit_metadata(payload: dict, directory: Path | None) -> dict:
    # 列表缓存不能给积分续期。仅在本次响应中补充同源分类，不修改缓存中的网关快照。
    if not directory:
        return payload
    rows = []
    for account in payload['accounts']:
        meta = {}
        if not _skip_auto_credits(account) and not _credit_risk_pause(account):
            meta = creditsvc.cached_display(account, directory)
        rows.append({**account, **meta} if meta else account)
    return {**payload, 'accounts': rows}


@router.get('/accounts')
async def list_accounts(upstream_id: int | None = Query(None),
                        user: dict = Depends(security.current_user)) -> dict:
    """账号列表：本地授权信息 + 上游运行时状态（含积分余额）。

    积分（credits）优先使用上游 /status 的值：它是上游调度时写入的快照，
    与账号可用性判定一致，开销也小。前端可用「刷新积分」触发实时查询。

    upstream_id 指定**分组**（缺省 = 默认分组）：账号文件读该分组的目录，
    积分与运行状态问该分组的上游实例。两者必须一致——读 A 组的文件、问 B 组
    的状态，界面会把「别的组的账号」标成在线/离线，判断全错。
    """
    group = _group(upstream_id)
    base_dir = _group_dir(group)
    # 短 TTL 缓存（issue #444）：196 个账号时一次完整扫描 + 上游 /status 往返
    # 要几百毫秒到数秒；仪表板首屏与页面切换会重复触发同一份。4 秒内命中直接
    # 返回上一次的响应，数字口径完全一致（见 services/accountcache 的说明）。
    read = accountcache.Read(group, upstreamsvc.forward_api_key(group))
    cache_key = _account_cache_key(read, base_dir)
    cached = accountcache.get(cache_key)
    observed = None
    if cached is not None and read.pending():
        # 心跳已开始时，先复用同一份网关读取。内容不变仍可省掉整组文件扫描。
        observed = await _observe_pool(group, read, cache_key, False)
        cached = accountcache.get(cache_key) if observed[1] is not None else None
    # 原地覆盖授权文件不会改变目录时间。命中时复核文件元数据，只有补充积分分类时
    # 才复核匹配的会话。这里不查询余额。
    if cached is not None:
        items = cached.get('accounts', [])
        dead = creditsvc.session_dead_uids(base_dir) if any(a.get('needs_relogin') for a in items) else set()
        if all((not a.get('needs_relogin') or a['uid'] in dead)
               and (a.get('auth_status') != 'account_restricted' or wb2api.is_account_banned(a)
                    or creditsvc.billing_restricted(a, base_dir))
               and (not base_dir or not a.get('account_revision')
                    or wb2api.account_revision(base_dir / a['file']) == a['account_revision'])
               for a in items) and accountcache.get(cache_key) is cached:
            return _with_credit_metadata(cached, base_dir)
    local_group_pool = upstreamsvc.uses_local_group_pool(group)
    status, signature = observed or await _observe_pool(group, read, cache_key, local_group_pool)
    # 等待网关期间有可能完成新登录。在网络请求之后读取文件，避免把旧余额合到旧文件上返回。
    # 没有本地目录的分组**不能**去读默认目录：那会把默认池的账号显示成这个
    # 分组的账号——与「移动时落错目录」是同一类串组错误。列表给空，由
    # manageable 标记让界面说明「该分组未配置本地账号目录」。
    accounts = wb2api.list_auth_accounts(base_dir) if base_dir else []
    wb2api.merge_pool_status(accounts, status, base_dir)
    # 备注随列表一次带回（issue #67）：按 uid 取，没有备注的账号给空串而不是缺字段
    # —— 前端两处视图（手机卡片 / 桌面表格）都直接读它，缺字段会多一处判空。
    notes = db.account_notes()
    added_times = db.account_added_times(base_dir) if base_dir else {}
    # 今日签到状态随列表一次带回（和备注同一个理由：两处视图都直接读它）。
    # 合并明确归属的本端与网关回执，不主动发签到或查余额请求。
    done_today = _checkin_done(group, accounts)
    for a in accounts:
        uid = str(a.get('uid') or '')
        a['note'] = notes.get(uid, '')
        a['added_at'] = added_times.get(uid)
        stamp = a.pop('checkin_at', None)
        if a.get('enterprise_id'):
            a['checkin_today'] = stamp if type(stamp) is int and _today_start() <= stamp <= time.time() else None
        else:
            a['checkin_today'] = done_today.get((stored_realm(a), uid))
    synced = sum(1 for a in accounts if a.get('in_pool') is True)
    payload = {
        'total': len(accounts),
        'accounts': accounts,
        'pool_synced': synced,
        'pool_available': (status.get('connected') is True and isinstance(status.get('accounts'), list)
                           and not status.get('status_error')),
        'local_group_pool': local_group_pool,
        # 分组上下文：前端据此标注「本列表来自哪个分组」，并决定能否在这里
        # 管理账号（没有本地目录的分组只能看，不能加 / 移 / 删）。
        'upstream': {
            'id': group['id'],
            'name': group['name'],
            'is_default': bool(group['is_default']),
        },
        'auth_dir': str(base_dir or ''),
        'manageable': base_dir is not None,
    }
    if signature is not None and _current_pool_status(accounts, status):
        accountcache.put(cache_key, payload, read=read, signature=signature)
    return _with_credit_metadata(payload, base_dir)


@router.get('/accounts/order')
def get_account_order(upstream_id: int | None = Query(None),
                      user: dict = Depends(security.current_user)) -> dict:
    """本分组的自定义顺序（uid 数组）。

    只读不设管理员门槛：顺序是**共享视图**，只读用户看到的必须与改它的人一致，
    否则同一份数据在两块屏幕上顺序不同、却说不出谁对。
    """
    group = _group(upstream_id)
    return {'order': accountorder.load(group['id'])}


@router.put('/accounts/order')
def save_account_order(body: dict,
                       upstream_id: int | None = Query(None),
                       user: dict = Depends(security.require_admin)) -> dict:
    """保存自定义顺序。限管理员：它改变的是**所有人**看到的列表顺序。

    `order` 里没提到的账号不会被删/改，只是排到末尾（见 accountorder.apply）——
    所以前端可以只提交当前可见的那几条，不必把整池 uid 都带上。
    """
    group = _group(upstream_id)
    try:
        order = accountorder.save(group['id'], (body or {}).get('order'))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    security.audit(user, 'save_account_order', '', f'{len(order)} 个账号')
    return {'order': order}


@router.get('/upstream/status')
async def upstream_status(upstream_id: int | None = Query(None),
                          user: dict = Depends(security.current_user)) -> dict:
    """上游运行状态。

    路径从 `/api/status` 迁到这里：那个地址要让给客户端余额协议的公开元数据
    端点（见 routers/balance），而它必须无鉴权可达。本接口要登录，改用与
    `/upstream/logs` 同族的命名。
    """
    group = _group(upstream_id)
    read = accountcache.Read(group, upstreamsvc.forward_api_key(group))
    cache_key = _account_cache_key(read, _group_dir(group))
    status, _ = await _observe_pool(group, read, cache_key, upstreamsvc.uses_local_group_pool(group))
    return status


def _strip_cn_prefix(m: dict) -> dict:
    """去掉模型 id 的 `cn:` 前缀，**保留 `global:`**（见调用处注释）。"""
    mid = str(m.get('id') or '')
    if mid.lower().startswith('cn:'):
        return {**m, 'id': mid[3:]}
    return m


@router.get('/models')
async def models(
    realm: str | None = None,
    user: dict = Depends(security.current_user),
) -> dict:
    """上游可用模型列表。

    返回结构化对象而非裸数组，是为了带上 source：上游在动态拉取失败时会
    回退到**内置静态表**（老版本写死的，数量少得多），两者外观一样。前端
    据此如实标注来源，避免让人误以为是自己账号/配置有问题。

    realm 非空时只返回该版本的条目：上游清单里带 `cn:` / `global:` 前缀，
    不过滤会把两个版本的模型混在一起显示。
    """
    ok, data = await wb2api.get_models()
    if not ok:
        raise HTTPException(status_code=502, detail=str(data))
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict) and isinstance(data.get('data'), list):
        items = data['data']
    else:
        items = []
    source_items = items = [m for m in items if isinstance(m, dict) and modelcatalog.catalog_key(m.get('id'))]
    r = ''
    if realm:
        r = 'global' if str(realm).strip().lower() == 'global' else 'cn'
        items = [m for m in items if modelcatalog._belongs(m, r)]
    # 去掉 `cn:` 前缀：那是**上游的路由约定**，不是模型本身的名字。
    # 界面要显示的是「腾讯自带的模型名」（glm-5.2 / deepseek-v4.1-flash），
    # 前面挂个 cn: 既难看又让人以为得照着写。
    #
    # ⚠️ 只去 `cn:`，**绝不能动 `global:`**：上游 resolveModel 只认 `[realm:]model`
    # 协议——取第一个 `:` 前段恰为 cn/global 才剥离，**其余一律当裸名（= 国内版）**。
    # 所以裸名走国内版本来就成立（存量客户端一直如此），但**国际版一旦失去
    # `global:` 前缀就会被路由到国内账号池**（模型名对不上，必然报错）。
    # 曾用过 modelcatalog._strip_realm_prefix()，它把两种前缀都去掉了——那会让
    # 界面上的国际版模型名变成「不可用」，实测发现后改为只去 cn:。
    items = [_strip_cn_prefix(modelpromotions.clean_listing(m)) for m in items]
    # 按模型中心目录裁掉已下架模型（issue #407）：上游 /v1/models 的静态表里
    # 还留着 lkeap / v3-0324 这类早就不能用的名字，界面和客户端都会当成可选。
    # 两个版本都取到腾讯直连目录时才裁；任一版本取不到就原样返回，不清空列表。
    known = await modelcatalog.authoritative_models(r) if items else None
    if known:
        items = [{**m, **modelpromotions.public_fields(known[mid])} for m in items
                 if (mid := modelcatalog.catalog_key(m.get('id'))) in known]
    return {
        'models': items,
        'source': wb2api.models_source(source_items),
        'count': len(items),
    }


@router.post('/auth/start')
async def auth_start(
    realm: str | None = Query(
        None,
        description='国内版 cn / 国际版 global；也可用 JSON body 传 {"realm": "..."}',
    ),
    region: str | None = Query(
        None,
        description='国际版地区代码（如 HK）；也可用 JSON body 传 {"region": "..."}',
    ),
    upstream_id: int | None = Query(None),
    uid: str | None = Query(
        None,
        description='要**重登**的账号 uid；也可用 JSON body 传 {"uid": "..."}。'
                    '给了它就进入「针对该账号的重登」语义（见下）',
    ),
    body: dict | None = Body(None),
    user: dict = Depends(_login_user),
) -> dict:
    """发起扫码登录。realm 决定国内版 / 国际版端点（缺省国内版）。

    ## 传了 `uid` 就是「重登这个账号」，与「添加账号」有三处硬性区别

    「重登队列」里点重登、与账号页点「添加账户」，前端进的是同一个扫码弹窗；
    但两者**不是同一件事**，差别必须在服务端落定（前端保证不了，后台轮询那条
    路径也绕不过去）：

      1. **版本跟随账号**，不跟随界面上的全局切换。国际版账号在界面停在国内版
         时点重登，此前拿到的是国内版二维码，落盘时 `auth.realm` 还被改写成 cn
         —— 这个账号随后拿一张国内版令牌去请求，聊天 401、被上游系统禁用，
         重登一百次也不会离开队列（每次都在重复同一个错误）。目标账号已知，
         版本就该由它决定，`realm` 参数在这种情况下被忽略。
      2. **扫到的必须是它**（见 `auth_poll` 的 `account_mismatch`）。
      3. 落盘**就地写该账号已有的那份文件**（见 `tencent.find_auth_file_for_uid`），
         不给同一个 uid 造第二份文件。

    **参数来源要同时接受 body 与 query**：前端 post() 把参数放在 JSON body 里，
    而早先这里声明的是普通标量参数 —— FastAPI 对标量默认按 **query** 解析，
    body 里的 realm 被静默忽略、恒回落到默认值 'cn'。后果是：切到「国际版」
    点添加账号，拿到的仍是国内版二维码（`copilot.tencent.com`），且**不报错**。
    现同时接受两处，body 优先（与前端一致），query 保留兼容旧调用方。

    region 也在这里收：后台轮询（见 `_poll_login_background`）要用它做地区注册，
    而它**不能只靠前端轮询带上来** —— 窗口被遮挡时前端可能一次都不补，那条
    路径正是这个后台轮询存在的原因。用户在弹窗里改地区会重新发码，所以这里
    拿到的就是当前那张码对应的地区。
    """
    if isinstance(body, dict) and body.get('upstream_id') is not None:
        raise HTTPException(status_code=400, detail='请通过查询参数指定 upstream_id')
    group = _group(upstream_id)
    raw = realm
    if isinstance(body, dict) and body.get('realm') is not None:
        raw = str(body.get('realm'))
    r = 'global' if str(raw or '').strip().lower() == 'global' else 'cn'

    # 目标账号（重登）：版本以**账号**为准，界面传上来的 realm 不再参与决策。
    # 直呼路由函数（测试 / 内部复用）时拿到的是 FastAPI 的 Query 哨兵对象，
    # 不是 str —— 照 `_group` 对 upstream_id 的处理，非字符串一律当「没传」，
    # 否则会把哨兵当成一个 uid 去查账号，报出莫名其妙的 404。
    raw_uid = uid if isinstance(uid, str) else ''
    if isinstance(body, dict) and body.get('uid') is not None:
        raw_uid = str(body.get('uid'))
    target: dict | None = None
    target_uid = str(raw_uid or '').strip()
    if target_uid:
        target = _relogin_target(target_uid, group)
        if target is None:
            raise HTTPException(
                status_code=404,
                detail=(f'分组「{group["name"]}」的账号目录里找不到 uid={target_uid[:16]}… '
                        '的账号文件，无法重登。它可能已被删除或移到了别的分组；'
                        '请刷新账号列表后重试'),
            )
        r = target['realm']
    if routable_realm({'realm': r}) is None or (target and target.get('realm_unavailable')):
        raise HTTPException(status_code=409, detail='该账号版本不可用，请检查上游版本设置')
    binding = _login_binding(user, group, r)
    raw_region = region if isinstance(region, str) else None
    if isinstance(body, dict) and body.get('region') is not None:
        raw_region = str(body.get('region'))
    reg = str(raw_region or '').strip() or None
    try:
        proxy_name = config.DEFAULT_ACCOUNT_PROXY
        if isinstance(body, dict) and 'proxy' in body:
            if not isinstance(body['proxy'], str):
                raise HTTPException(status_code=400, detail='proxy 必须是线路名或空字符串')
            proxy_name = body['proxy'].strip()
        route = None
        if target is not None:
            # 重登不能受添加账号时的默认值或旧页面传入的线路覆盖。
            proxy_name = target['proxy']
            route = _login_route(target)
            binding.target_file = target['file']
            binding.target_revision = target['revision']
            binding.target_enterprise = target['enterprise_id']
            binding.skip_tasks = target['skip_tasks'] or target['panel_disabled']
        binding.proxy_name = proxy_name
        try:
            binding.route_version = _route_version(route or {'proxy': proxy_name})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _prune_login_polls()
        if route and (proxy_name or config.proxy_pool_config().get('enabled')):
            out = await tencent.start_login(r, proxy_name, route=route)
        else:
            out = await tencent.start_login(r, proxy_name) if proxy_name else await tencent.start_login(r)
        # 起后台轮询：前端是否被节流都不影响检测节奏（见文件上方说明）
        st = str(out.get('state') or '')
        if st:
            previous = _login_owner.get(st)
            if previous is not None:
                # 只允许同一张仍在轮询的码幂等返回，不得把旧授权绑定到别的用户或账号。
                if (previous.owner != binding.owner or previous.group_id != binding.group_id
                        or previous.directory != binding.directory
                        or previous.realm != r or _login_targets.get(st, '') != target_uid
                        or st in _login_ready or st in _login_polls):
                    _forget_login(st)
                    raise HTTPException(status_code=409, detail='授权码重复，请重新获取')
            else:
                binding.created = time.time()
                _login_owner[st] = binding
                _schedule_login_expiry(st, binding)
            if target is not None:
                # 与 state 绑定：前台轮询、后台轮询（同一个 auth_poll）都据此校验
                _login_targets[st] = target['uid']
            if reg:
                _login_regions[st] = reg
            if not _login_tasks.get(st) or _login_tasks[st].done():
                _cancel_other_login_polls(st, binding)
                _login_tasks[st] = asyncio.create_task(
                    _poll_login_background(st, r, reg, group['id'], user))
        if target is not None:
            # 前端据此显示「正在重登：谁 / 哪个版本」，并在扫错号时给出可执行的提示
            out['target'] = {k: v for k, v in target.items()
                             if k not in ('proxy_session', 'enterprise_id', 'revision', 'skip_tasks')}
        return out
    except tencent.LoginWait as exc:
        raise _login_wait(exc.seconds) from exc
    except tencent.LoginRejected as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


def _login_wait(seconds: int) -> HTTPException:
    return HTTPException(status_code=429, detail=tencent.LoginWait.message,
                         headers={'Retry-After': str(seconds)})


@router.get('/auth/poll')
async def auth_poll(
    state: str,
    realm: str | None = None,
    region: str | None = None,
    upstream_id: int | None = Query(None),
    user: dict = Depends(_login_user),
) -> dict:
    """轮询扫码结果；成功则落盘并触发上游重载。

    region：国际版账号的地区代码（如 HK）。国际版新号必须先完成地区注册，
    否则聊天会报 14017；地区由用户在弹窗里选，这里只负责提交，不替他决定。
    """
    binding = _login_owner.get(state)
    if not binding or binding.owner != _owner_key(user):
        return {'status': 'invalid'}
    if binding.group_id != (upstream_id if isinstance(upstream_id, int) else 0):
        raise HTTPException(status_code=409, detail='请切回发码时的分组，或在当前分组重新扫码')
    if _login_expiry(state, binding) <= time.time():
        _forget_login(state)
        return {'status': 'expired'}
    _login_group(state, binding)
    if realm is not None:
        requested = 'global' if str(realm).strip().lower() == 'global' else 'cn'
        if requested != binding.realm:
            return {'status': 'realm_mismatch', 'expected': binding.realm, 'got': requested}

    # 仅发码人可以补充地区、等待同一个请求或读终态。前台中断也不能取消后台的落盘。
    cached = _login_polls.get(state)
    if cached and cached.get('status') == 'rejected':
        raise HTTPException(status_code=409, detail=cached['_detail'])
    if binding.wait_until:
        remaining = ceil(binding.wait_until - time.monotonic())
        if remaining > 0:
            raise _login_wait(remaining)
        binding.wait_until = 0
    if region and not cached:
        _login_regions[state] = region
    if binding.pending is not None and not binding.pending.done():
        return await asyncio.shield(binding.pending)
    if cached and cached.get('status') not in (None, 'waiting'):
        return {k: v for k, v in cached.items() if not k.startswith('_')}

    def release(task: asyncio.Task) -> None:
        if binding.pending is task:
            binding.pending = None
        # 浏览器断开后可能已无人等待，取走异常，避免事件循环输出授权请求的堆栈。
        if not task.cancelled():
            task.exception()

    task = asyncio.create_task(_poll_login_once(state, binding))
    binding.pending = task
    task.add_done_callback(release)
    return await asyncio.shield(task)


def _login_note(value: object, state: str, result: dict) -> str:
    # 即便上游异常把凭证以无字段名的形式拼到提示中，也不进入终态缓存或签到记录。
    text = str(value or '')
    for secret in (state, result.get('access_token'), result.get('refresh_token')):
        if secret and secret in text:
            return '[redacted]'
    return redact_log_text(text)


async def _poll_login_once(state: str, binding: _LoginBinding) -> dict:
    if _login_owner.get(state) is not binding:
        return {'status': 'invalid'}
    # 落盘成功后 state 会在下面被丢弃，但如果**落盘失败**（issue #26），
    # 前端会继续轮询同一个 state 让用户重试 —— 那条路径不能把签到、领 trial
    # 这些**有副作用**的动作重跑一遍（会重复写签到记录、重复调腾讯接口）。
    # 所以记一笔「这个 state 已经做过供给」，重试时直接跳到落盘。
    provisioned = _provisioned_states.get(state)

    ready = _login_ready.get(state)
    if ready is not None:
        # 上次已经拿到授权、只是没落盘：直接重试落盘（不再问腾讯——那边可能已经
        # 不再报 ready，继续问只会让用户一直「等待中」）。
        memo_result, memo_realm, memo_msg = ready[0], ready[1], ready[2]
        return await _finish_and_revive(memo_result, memo_realm, memo_msg, state,
                                        _login_group(state, binding, check_target=True))

    if routable_realm({'realm': binding.realm}) is None:
        return {'status': 'invalid', 'message': '该账号版本不可用，请检查上游版本设置'}
    _login_group(state, binding, check_target=True)
    try:
        result = await tencent.poll_login(state, binding.realm)
    except tencent.LoginWait as exc:
        binding.wait_until = time.monotonic() + exc.seconds
        raise _login_wait(exc.seconds) from exc
    except tencent.LoginRejected as exc:
        if _login_owner.get(state) is binding:
            # 后台先收到拒绝时，前台仍能读取原因，不能再次访问授权接口。
            tencent.drop_state(state)
            _login_polls[state] = {'status': 'rejected', '_detail': str(exc), '_at': time.time()}
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RuntimeError as exc:
        # 线路/网络层失败：转 502 + 中文原因（与 /auth/start 同一口径）。
        # 不转的话界面上只有一句英文 500，用户看不出「是线路的问题、该换线路」。
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if result.get('status') != 'ready':
        if result.get('status') in ('expired', 'invalid') and _login_owner.get(state) is binding:
            _forget_login(state)
        return {k: result[k] for k in ('status', 'expected', 'got') if k in result}

    group = _login_group(state, binding, check_target=True)
    realm_of_result = result.get('realm') or binding.realm
    if realm_of_result != binding.realm:
        return {'status': 'realm_mismatch', 'expected': binding.realm, 'got': realm_of_result}

    # 目标账号校验（重登）：扫到的账号必须就是队列里那一行。
    #
    # 放在**供给之前**是有意的：签到、领 trial、地区注册都带副作用，落在错误的
    # 账号上等于替别人做了一堆动作，而目标账号半点没被修好。宁可什么都不做。
    mismatch = _reject_wrong_account(state, result, group)
    if mismatch is not None:
        _login_regions.pop(state, None)
        _login_polls[state] = {**mismatch, '_at': time.time()}
        return mismatch

    if binding.target_file:
        if str(result.get('enterprise_id') or '') != binding.target_enterprise:
            _forget_login(state)
            raise HTTPException(status_code=409, detail='扫码返回的企业身份与原账号不一致，已放弃覆盖')
        result['_login_target'] = (binding.target_file, binding.target_revision)
    else:
        # 「添加账号」也可能扫到已存在的账号。只允许保存本次读到的那一代文件。
        current = _relogin_target(result['uid'], group)
        if current and (current['realm'] != realm_of_result or current.get('realm_unavailable')
                        or current['enterprise_id'] != str(result.get('enterprise_id') or '')):
            _forget_login(state)
            raise HTTPException(status_code=409, detail='已有同名账号的版本或企业身份不符，未覆盖原凭证')
        result['_login_target'] = ((current['file'], current['revision']) if current
                                   else (f"workbuddy-{result['uid']}.json", ''))
        if current:
            binding.skip_tasks = current['skip_tasks'] or current['panel_disabled']

    binding.uid = str(result['uid'])
    # 另一窗口可能在本次取令牌尚未返回、还不知道实际 UID 时就已经完成登录。
    if any(other.directory == binding.directory and other.uid == binding.uid
           and other.attempt > binding.attempt and _login_polls.get(st, {}).get('status') == 'success'
           for st, other in _login_owner.items()):
        _forget_login(state)
        raise HTTPException(status_code=409, detail='另一个窗口已完成较新的登录，本次结果未写入')

    if provisioned:
        # 已经供给过：只补落盘（上次就是败在这一步），其余一律不重做
        return await _finish_and_revive(result, realm_of_result, '', state, group)

    # 探测 dict：billing 域身份头（X-User-Id / X-Domain 等）需要这些字段，
    # 与 _auth_dict 同构；device_token 此刻还没有（落盘时由外部写入）
    auth_probe = {
        'access_token': result['access_token'],
        'uid': result['uid'],
        'enterprise_id': result.get('enterprise_id', ''),
        'realm': realm_of_result,
        'domain': result.get('domain', ''),
        'proxy': result.get('proxy', ''),
        'proxy_session': result.get('proxy_session', ''),
    }

    # 国际版：地区检测/提交 → overseas/user/register 激活 → 领取一次性 trial。
    # 此前提交地区后漏掉了二次 overseas/user/register 激活，且未选地区时不尝试自动检测，
    # 导致新号仍报 14017；这里统一走 init_global_account，失败不阻断落盘。
    region_msg = ''
    run_tasks = group.get('enabled', True) and not binding.skip_tasks
    # 已有账号无需随每次重登重复注册。只有明确选择地区时才补办国际版注册。
    if run_tasks and realm_of_result == 'global' and (not binding.target_file or _login_regions.get(state)):
        try:
            init_res = await tencent.init_global_account(
                auth_probe,
                region=_login_regions.get(state),
                auto_detect=config.GLOBAL_AUTO_INIT,
            )
            region_msg = _login_note(init_res.get('message'), state, result)
            run_tasks = init_res.get('ok', True) is True
        except Exception as exc:
            logger.warning('已取得登录凭证，国际版初始化未完成（%s）', type(exc).__name__)
            region_msg = '国际版初始化未完成，请稍后在账号页检查'
            run_tasks = False
        _login_group(state, binding, check_target=True)

    # 状态查询期间可能撤销登录或更改分组；仅在原绑定仍有效时继续。
    def login_current() -> bool:
        current = _login_group(state, binding, check_target=True)
        return bool(current.get('enabled', True) and current.get('base_url') == group.get('base_url'))

    if run_tasks and not str(auth_probe['enterprise_id'] or '').strip():
        try:
            code, message = await tencent.checkin({
                **auth_probe, '_risk_auth_dir': str(binding.directory), '_checkin_group': group.get('id'),
                '_checkin_current': login_current, '_risk_cached': upstreamsvc.uses_local_group_pool(group),
            }, realm_of_result)
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning('已取得登录凭证，登录后签到未完成（%s）', type(exc).__name__)
            code, message = -1, '签到暂时不可用，已保留本次授权'
    else:
        code, message = -2, '本次登录未运行签到任务'
    group = _login_group(state, binding, check_target=True)
    try:
        db.add_checkin_log(
            str(result.get('uid', '')), str(result.get('nickname', '')),
            'add', code in (0, 10001), code, _login_note(message, state, result),
            scope=_checkin_scope(group, realm_of_result), realm=realm_of_result,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning('登录后签到日志写入失败（%s），继续保存凭证', type(exc).__name__)

    # 同一 state 只由这一次任务完成供给，在尝试落盘前记录结果。
    _mark_provisioned(state)
    # 落盘前记下这份结果：万一落盘失败，重试要能只重做落盘（见 _login_ready 注释）
    _login_ready[state] = (result, realm_of_result, region_msg, time.time())
    try:
        return await _finish_and_revive(result, realm_of_result, region_msg, state, group)
    except HTTPException:
        _schedule_login_expiry(state, binding)
        raise


def _mark_provisioned(state: str) -> None:
    """记下「这个 state 已完成签到/trial 等有副作用的供给」。

    只在内存里、且随 state 一起被 TTL 回收：它只需覆盖「落盘失败 → 用户重试」
    这个短窗口；服务重启后 state 本身也失效，标记没有意义。
    """
    _provisioned_states[state] = time.time()
    # 顺手清掉过期的，避免长期运行后无限增长（与 state 同一有效期）
    cutoff = time.time() - tencent.STATE_TTL
    for k in [k for k, at in _provisioned_states.items() if at < cutoff]:
        _provisioned_states.pop(k, None)


async def _poll_login_background(state: str, realm: str, region: str | None,
                                  upstream_id: int | None,
                                  user: dict) -> None:
    """替前端把授权轮询跑完，直到出现终态（见文件上方说明）。

    复用 `auth_poll` 本身：那条路径已经处理了地区注册 / trial / 签到 / 落盘与
    各种错误分支，重写一份必然漂移。跑出终态就存住，前端来读即可。
    """
    deadline = time.time() + _LOGIN_POLL_MAX
    while time.time() < deadline:
        # 地区每轮取一次最新的：auth_start 时可能还没有（用户要先看到二维码
        # 才会去选地区），而地区登记必须在**落盘前**完成，否则国际版新号
        # 聊天报 14017。
        region = _login_regions.get(state) or region
        try:
            resp = await auth_poll(state=state, realm=realm, region=region,
                                   upstream_id=upstream_id, user=user)
        except HTTPException as exc:
            # 落盘失败这类：不存终态，让前端走原路径（那里有「重试即重新落盘」的
            # 语义，且要保留 state 不丢）。
            logger.warning('后台轮询未完成（HTTP %s），等待前端重试', exc.status_code)
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning('后台轮询失败（%s），等待前端重试', type(exc).__name__)
            return
        if resp.get('status') != 'waiting':
            return
        await asyncio.sleep(_LOGIN_POLL_SECONDS)
    logger.info('后台轮询已停止（%ss），有效期内仍可在前台查询', int(_LOGIN_POLL_MAX))


# ── 系统自动禁用（disabled）的解除 ────────────────────────────────
#
# 上游把「账号不可用」拆成**两位独立的开关**：
#
#   · `manual_disabled` —— 运维主动摘的（面板的「临时停用」）；
#   · `disabled`        —— 系统自动禁的（12153 连败 3 次、或 11140 被封）。
#
# 两者由不同的端点解除：`enable` 只清前者，`revive` 只清后者（上游 admin.go
# 原话：「若账号仍被系统自动禁用，它不会因此回到选号池——那需要 revive」）。
#
# 面板此前**只调 disable/enable、从不调 revive**，于是被自动禁用的账号在面板里
# 没有任何操作能救回来 —— 重新登录只换凭证（上游 upsert 保留 disabled）、签到被
# `!e.disabled` 挡掉、一次成功又要求先被选中（自锁）、时间也不会让它过期。
# 用户报的「国际版重新登录后连通性测试通过、账号池就是调不动」就是这条。


async def _revive_if_disabled(uid: str, *, base_url: str | None = None,
                              api_key: str | None = None,
                              after_login: bool = False) -> tuple[bool, str, bool | None]:
    """账号若被上游**系统自动禁用**，解除它。

    返回 `(是否真的解除了, 说明文案, 之后是否仍被禁用)` —— 第三位是**三态**：
    `True` 仍禁用 / `False` 确认已回到池子 / `None` 读不到状态（不知道）。
    为什么不是 bool：把「读不到」当 `False` 会让调用方**无条件报成功**
    （「已启用」），而那时我们其实什么都没确认 —— 正是这个功能要消灭的误导。
    调用方必须显式处理 `None`。

    为什么抽成一个函数：有三处要用同一套判断 —— 面板的「启用」按钮、重新登录后的
    自动恢复、以及将来可能的批量修复。写三遍必然漂移。

    为什么拿 `/status` 而不是 admin 端点的回显做判据：回显里的 `disabled` 字段是
    较新版本才有的，而 `/status` 一直带着它，且它正是**界面显示的那一份数据** ——
    用同一个来源判断，才不会出现「接口说好了、界面还红着」。
    """
    still = await wb2api.account_disabled(
        uid, base_url=base_url, api_key=api_key, check_login=after_login)
    if still is None:
        return False, '读不到该账号在上游的状态（上游不可达，或它还没进入账号池）', None
    if not still:
        return False, '', False
    ok, msg, code = await wb2api.revive_account(uid, base_url=base_url, api_key=api_key)
    if not ok:
        if code == 'no_route':
            return False, ('上游未启用管理接口，无法解除系统禁用 —— 请到'
                           '「设置 → 账号管理接口」开启后重试'), True
        return False, f'解除系统禁用失败：{msg}', True
    # 再确认一次：接口回 200 ≠ 真的回到池子（见 revive_account 的说明）。
    # 这次读不到就如实返回 None（不知道），不要 `bool(None)` 谎报「已清干净」。
    after = await wb2api.account_disabled(uid, base_url=base_url, api_key=api_key)
    return True, msg, after


# 重新登录后的自动恢复。等待上限比热加载窗口（约 5 秒）宽一档：账号文件刚落盘时
# 上游可能还没扫到，这时 `/status` 里读不到它（返回 None），要再等一轮。
_REVIVE_WAIT_SECONDS = 20.0
_REVIVE_POLL_SECONDS = 2.0

# 在跑的自动恢复任务。**必须持有强引用**：asyncio 只保留对任务的弱引用，
# `create_task()` 的结果没人接住时，任务可能在执行途中被 GC 掉 —— 症状是
# 「这次修复有时不生效」，且完全不报错。与上面的 `_login_tasks` 同一套路。
_revive_tasks: set[asyncio.Task] = set()


async def _revive_after_login(uid: str, group: dict) -> None:
    """登录成功后的后台收尾：等账号入池，若仍被系统禁用就自动解除。

    新凭证可修复会话失效，但不能解除腾讯侧账号封禁。统一交给 revive_account
    再次核对当前状态：拒绝封禁账号，只恢复仍可通过登录修复的系统禁用。
    """
    if upstreamsvc.uses_local_group_pool(group):
        return
    base_url = group.get('base_url')
    api_key = upstreamsvc.forward_api_key(group)
    deadline = time.monotonic() + _REVIVE_WAIT_SECONDS
    while time.monotonic() < deadline:
        still = await wb2api.account_disabled(
            uid, base_url=base_url, api_key=api_key, check_login=True)
        if still is None:
            await asyncio.sleep(_REVIVE_POLL_SECONDS)   # 还没被上游收录，再等等
            continue
        if not still:
            return                                      # 没被禁用，无需处理
        ok, msg, _ = await wb2api.revive_account(uid, base_url=base_url, api_key=api_key)
        logger.info('重新登录后自动解除系统禁用 uid=%s：%s%s',
                    uid[:8], '成功' if ok else '失败', f'（{redact_log_text(msg)}）' if msg else '')
        return
    logger.info('重新登录后等待账号入池超时，跳过自动解除禁用 uid=%s', uid[:8])


def _schedule_revive_after_login(uid: str, group: dict) -> None:
    """调度上面那个后台任务。

    登录**已经成功**（账号文件确实落盘了），所以这里任何失败都不该反过来影响
    登录结果 —— 拿不到事件循环、排不上任务都静默跳过（测试直呼路由函数、
    或在没有循环的线程里调用，都是常见情形）。

    整段都包在 try 里，不只包 `get_running_loop`：排任务那一步抛出来同样会
    顺着 `_save_and_finish` 冒到 `auth_poll`，把一次**已经成功**的登录变成 500。
    """
    uid = str(uid or '').strip()
    if not uid:
        return
    try:
        loop = asyncio.get_running_loop()
        task = loop.create_task(_revive_after_login(uid, group))
        # 持有强引用：asyncio 只保留弱引用，没人接住的任务可能在执行途中被 GC 掉，
        # 症状是「有时不生效」且不报错（与 _login_tasks 同一套路）。
        if task is not None:
            _revive_tasks.add(task)
            task.add_done_callback(_revive_tasks.discard)
    except Exception:  # noqa: BLE001 —— 排不上就算了，登录本身已经成功
        logger.debug('调度「登录后自动解除系统禁用」失败（不影响登录结果）',
                     exc_info=True)


def _reject_wrong_account(state: str, result: dict, group: dict) -> dict | None:
    """重登时扫到了**别的**账号：拒绝落盘，并把两边都说清楚。

    没有这道闸时，用户在重登弹窗里扫了另一个微信号，得到的是「再添加一个账号」：
    目标账号的旧凭证一个字节没变，所以它在重登队列里的那一行纹丝不动 ——
    用户看到的现象正是「重登成功了，可它还在队列里」。

    返回 None = 校验通过（或本来就不是重登）。
    """
    target_uid = _login_targets.get(state)
    if not target_uid:
        return None
    scanned = str(result.get('uid') or '')
    if scanned == target_uid:
        return None

    try:
        target = _relogin_target(target_uid, group) or {}
    except HTTPException:
        target = {}
    logger.info('重登扫到了别的账号：期望 uid=%s，实际 uid=%s（未落盘）',
                target_uid[:8], scanned[:8] or '-')

    # 这张码已经用过（腾讯侧授权已完成），留着只会让用户在同一张码上继续轮询；
    # 丢掉它，界面重新发一张、重新扫。
    tencent.drop_state(state)
    _login_targets.pop(state, None)
    _provisioned_states.pop(state, None)
    _login_ready.pop(state, None)
    _login_polls.pop(state, None)
    return {
        'status': 'account_mismatch',
        'expected_uid': target_uid,
        'expected_name': str(target.get('nickname') or ''),
        'uid': scanned,
        'nickname': str(result.get('nickname') or ''),
    }


async def _finish_and_revive(result: dict, realm_of_result: str, region_msg: str,
                             state: str, group: dict) -> dict:
    """落盘 + （重登时）当场解除系统禁用，两条收尾路径共用。

    为什么抽出来：落盘有**三条**进入路径（首次供给、已经供给过的重试、落盘失败的
    重试）。只给其中一条接上 revive，另外两条就会出现「凭证写进去了、账号还停在
    禁用状态」—— 而它们恰恰是用户点「重试」时走的那两条，最容易撞上。
    """
    binding = _login_owner.get(state)
    if binding and ((result.get('expires_at') and time.time() >= result['expires_at'])
                    or _login_expiry(state, binding) <= time.time()):
        _forget_login(state)
        return {'status': 'expired'}
    target_uid = _login_targets.get(state) or ''
    out = _save_and_finish(result, realm_of_result, region_msg, state, group=group)
    # 凭证已经消费。只保留允许前端查看的响应，先记终态再等待解除禁用。
    if binding is not None:
        _login_polls[state] = {**out, '_at': time.time()}
    if target_uid:
        # 重登是**用户正盯着这个弹窗**的一次修复：解除系统禁用的结果必须当场
        # 回给他，而不是只写一行日志（那条路此前让「凭证已更新、账号却仍显示
        # 已停用」变成一个没有解释的死结 —— 队列里的那一行永远清不掉）。
        try:
            revive = await _revive_inline(target_uid, group)
            if 'message' in revive:
                revive['message'] = _login_note(revive['message'], state, result)
            out['revive'] = revive
        except Exception as exc:  # noqa: BLE001
            logger.warning('已保存登录凭证，恢复状态检查失败（%s）', type(exc).__name__)
            out['revive'] = {'attempted': True, 'ok': False, 'still_disabled': None,
                             'message': '登录凭证已保存，请刷新账号列表确认恢复状态'}
        if binding is not None and _login_owner.get(state) is binding:
            _login_polls[state] = {**out, '_at': time.time()}
    return out


# 重登（针对某个账号）时**当场**尝试解除系统禁用的窗口。
#
# 取 6s：账号文件刚落盘时上游热加载约 5 秒，等一轮就够；而用户此刻正盯着弹窗，
# 超过几秒的等待比「先说成功、队列里却还挂着」更难接受。等不到就交回后台那套
# 更长窗口的任务，并在响应里如实写「还在处理」。
_REVIVE_INLINE_WAIT_SECONDS = 6.0
_REVIVE_INLINE_POLL_SECONDS = 1.0


async def _revive_inline(uid: str, group: dict) -> dict:
    """重登成功后的**当场**解除禁用，返回给界面看的结构化结果。

    为什么不能只靠后台的 `_revive_after_login`：它是 fire-and-forget，失败只写
    一行日志。而重登是用户为解决「这个号已停用」按的按钮 —— 结果必须回到他眼前，
    否则「凭证已更新、徽章还红着、队列里还排着」就是死结：用户没有任何线索知道
    是上游管理接口没开、还是 api_key 不对、还是账号被封禁了。

    返回字段：
      · `ok`            真的解除了（或本来就没被禁用）；
      · `still_disabled` 三态：True 仍禁用 / False 确认已在池里 / None 读不到；
      · `pending`       还没等到账号入池，已转后台继续；
      · `message`       给用户的一句话（成功时为空）。
    """
    if upstreamsvc.uses_local_group_pool(group):
        # 登录只更新本地凭证。保留本组的手动停用和系统禁用，不能恢复共享上游的同名账号。
        if grouppool.local_account_disabled(group, uid):
            return {'attempted': False, 'ok': False, 'still_disabled': True,
                    'message': '该账号仍被系统禁用，重新登录无法解除'}
        path = tencent.find_auth_file_for_uid(uid, _require_dir(group))
        if path is None or path.is_symlink():
            return {'attempted': False, 'ok': False, 'still_disabled': None,
                    'message': '无法确认本地分组的账号文件，请检查账号目录'}
        if path.name.endswith(wb2api.DISABLED_SUFFIX):
            return {'attempted': False, 'ok': False, 'still_disabled': True,
                    'message': '该账号已手动停用，需在本地分组单独启用'}
        return {'attempted': False, 'ok': True, 'still_disabled': False, 'message': ''}

    base_url = group.get('base_url')
    api_key = upstreamsvc.forward_api_key(group)
    deadline = time.monotonic() + _REVIVE_INLINE_WAIT_SECONDS
    while True:
        still = await wb2api.account_disabled(
            uid, base_url=base_url, api_key=api_key, check_login=True)
        if still is False:
            return {'attempted': True, 'ok': True, 'still_disabled': False, 'message': ''}
        if still is True:
            ok, msg, after = await _revive_if_disabled(
                uid, base_url=base_url, api_key=api_key, after_login=True)
            logger.info('重登后解除系统禁用 uid=%s：%s%s', uid[:8],
                        '成功' if ok else '失败', f'（{redact_log_text(msg)}）' if msg else '')
            if ok and after is False:
                return {'attempted': True, 'ok': True, 'still_disabled': False,
                        'message': msg}
            return {'attempted': True, 'ok': False, 'still_disabled': after,
                    'message': msg or '解除系统禁用失败'}
        # None = 上游读不到它（还没收录 / 上游不可达），等下一轮
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(_REVIVE_INLINE_POLL_SECONDS)

    # 窗口内没等到：交回后台那套（它有 20 秒窗口，且失败会写日志），
    # 同时如实告诉界面「还在处理」——不能报成功，也不能报失败。
    _schedule_revive_after_login(uid, group)
    return {
        'attempted': True, 'ok': False, 'pending': True, 'still_disabled': None,
        'message': '上游还没收录这个账号（或暂时读不到状态），已在后台继续尝试解除停用',
    }


def _save_and_finish(result: dict, realm_of_result: str, region_msg: str,
                     state: str, group: dict | None = None) -> dict:
    """落盘 + 收尾（重载上游、丢弃 state）。落盘失败时抛出**可执行**的提示。

    单独抽出来是因为它有两条进入路径：首次供给后、以及「上次就是败在落盘」
    的重试。两条路径都必须给出同样的引导，且都**不丢 state**（issue #26）。
    """
    # 落盘是这一步里**唯一真正关键**的动作：成功才算账号加进来了。
    # 把它包起来是为了给出可执行的提示 —— 失败的一个常见成因是 auths 目录
    # 权限不对（宝塔/1Panel 用 root 装、却以别的 uid 跑），而那个错误的原文
    # 只有一行 PermissionError，用户看不出「该 chown 哪个目录」。
    group = group or upstreamsvc.default_upstream()
    auth_dir = _require_dir(group)
    try:
        filename, existed = tencent.write_auth_file(result, auth_dir)
    except tencent.AuthFileChangedError as exc:
        _forget_login(state)
        raise HTTPException(status_code=409, detail='账号已变更，未覆盖原凭证，请重新核对账号') from exc
    except RefreshLockBusy as exc:
        raise HTTPException(status_code=503, headers={'X-WorkBuddy-Login': 'save-pending'},
                            detail='账号正在更新，已保留扫码结果，请稍后重试保存') from exc
    except ValueError as exc:
        # uid 形态异常（`write_auth_file` 会校验后才拼文件名）。这不是权限问题，
        # 给「去 chown」的提示会把用户引到错方向 —— 如实说明是上游返回的数据异常。
        raise HTTPException(
            status_code=500,
            detail=(
                f'账号已授权成功，但返回的账号标识形态异常，已拒绝写入：{exc}。'
                f'这通常是上游接口返回了非预期的数据；请重试一次，'
                f'若持续出现请把本条信息反馈给我们。'
            ),
        ) from exc
    except OSError as exc:
        # 不 drop state：用户此刻重试（或前端再轮询一次）应当能成功，
        # 而不是拿到「二维码已失效」被引导去重新扫码（issue #26 的现象）。
        raise HTTPException(
            status_code=500,
            detail=(
                f'账号已授权成功，但写入账号文件失败（{type(exc).__name__}）。'
                f'请检查 {auth_dir or config.AUTH_DIR} 的目录权限（容器部署见 compose 里 '
                f'chown 10001:10001 的说明），修好后**直接重试本弹窗**即可，'
                f'不需要重新扫码。'
            ),
            headers={'X-WorkBuddy-Login': 'save-pending'},
        ) from exc

    # 原子写成功就是消费授权的时刻。先移除含令牌的备忘，收尾失败也不能重写一遍。
    targeted = bool(_login_targets.pop(state, None))
    tencent.drop_state(state)
    _login_regions.pop(state, None)
    _login_ready.pop(state, None)
    _provisioned_states.pop(state, None)
    _discard_older_logins(state)
    renew.note_saved_expiry(result)
    if not existed:
        try:
            db.record_account_added(str(result['uid']), auth_dir)
        except Exception as exc:  # noqa: BLE001
            logger.warning('登录后记录添加时间失败（%s）', type(exc).__name__)
    # 新账号已落盘 / 旧账号凭证已换：账号列表缓存必须立刻作废（issue #444）。
    _invalidate_account_cache(group)

    # 重登成功：清掉「登录态失效」标记（issue #490）。否则这个账号会一直带着
    # 「需重登」徽章，直到下一次积分查询成功才消失 —— 用户刚登完就看到旧告警。
    try:
        creditsvc.credentials_changed(str(result.get('uid') or ''), auth_dir)
    except Exception:  # noqa: BLE001
        pass

    # 让上游加载新账号：**先等它的 auths 热加载，超时才重启**（后台执行，
    # 不阻塞本次响应）。此前无脑重启，而重启期间上游 /status 不可用 —— 前端
    # 收到成功立刻刷新账号列表，那一刷会一直挂到容器起来，用户看到的是
    # 「登录成功却要等 20-30 秒」。详见 reload.request_reload_or_restart。
    if upstreamsvc.uses_local_group_pool(group):
        grouppool.clear_local_relogin(group, str(result.get('uid') or ''))
    else:
        try:
            reload.request_reload_or_restart(str(result.get('uid') or ''),
                                             upstream=_reload_target(group))
        except Exception as exc:  # noqa: BLE001
            logger.warning('登录后安排上游重载失败（%s）', type(exc).__name__)
        # 重登由 _revive_inline 当场反馈，避免同时在后台重复恢复。
        if not targeted:
            _schedule_revive_after_login(str(result.get('uid') or ''), group)

    return {
        'status': 'success',
        'uid': result['uid'],
        'nickname': result['nickname'],
        'realm': realm_of_result,
        'updated': existed,
        'file': filename,
        'region_note': region_msg,
    }


def _auth_dict(raw: dict, directory: Path | None = None) -> dict:
    """把授权文件内容整理成探测 / 查询积分所需的字段（含版本，供端点分派）。

    device_token 是**每号**的设备风控 token（auth 文件顶层 device_token 键，
    与 workbuddy2api 的解析位置一致）；缺省留空，由 realm.device_token_for
    回退到上游 config 的全局值或文件。

    `nickname` / `proxy_session` 只为**旧版线路地址里的 `{account}` 会话模板**带上
    （`config.route_session_name` 要拿它算会话名）：会话名决定住宅代理的出口 IP，
    不带就等于每次按 uid 现算，界面显示的会话名与真实出口对不上。
    """
    acct = raw.get('account', raw) or {}
    auth = raw.get('auth', raw) or {}
    expires_at = wb2api.account_expiry(auth.get('expiresAt') or raw.get('expiresAt') or raw.get('expires_at'))
    return {
        '_risk_auth_dir': str(directory or config.AUTH_DIR),
        **({'_stored_realm': None} if routable_realm(raw) is None else {}),
        'access_token': auth.get('accessToken') or raw.get('accessToken') or raw.get('access_token') or '',
        'uid': acct.get('uid') or raw.get('uid') or '',
        'nickname': str(acct.get('nickname') or ''),
        'enterprise_id': acct.get('enterpriseId') or raw.get('enterpriseId') or raw.get('enterprise_id') or '',
        'domain': str(auth.get('domain') or raw.get('domain') or ''),
        'realm': str(raw.get('realm') or auth.get('realm') or ''),
        'device_token': str(raw.get('device_token') or ''),
        'proxy': str(raw.get('proxy') or ''),
        'proxy_session': str(raw.get('proxy_session') or ''),
        'credit_reserve': raw.get('credit_reserve', 0),
        # 本地过期时刻：积分查询据此区分「令牌过期后的预期 401」与「被上游作废」
        # （issue #546）。与列表的 is_expired 同口径。
        'expires_at': expires_at,
    }


def _load(filename: str, auth_dir: Path | None = None) -> dict:
    try:
        return wb2api.read_account_file_any(filename, auth_dir)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail='账号文件不存在') from exc


def _checkin_group_current(group: dict, upstream_id: int | None, directory: Path) -> bool:
    """等待状态查询或签到期间分组可能已删除、改绑，不能沿用旧目录或上游。"""
    try:
        current = _group(upstream_id)
        return (current.get('enabled', True) and _require_dir(current) == directory and current.get('id') == group.get('id')
                and current.get('base_url') == group.get('base_url'))
    except HTTPException:
        return False


def _checkin_inactive(message: str) -> dict:
    return {'ok': False, 'code': -2, 'message': message, 'skipped': True, 'inactive': True}


def _checkin_panel_disabled(filename: str, directory: Path) -> bool:
    """与 read_account_file_any 一致，优先匹配请求文件，再考虑改名前后的别名。"""
    path = wb2api._safe_file(filename, directory)
    if filename.endswith(wb2api.DISABLED_SUFFIX):
        return path.is_file()
    return not path.is_file() and path.with_name(filename + wb2api.DISABLED_SUFFIX).is_file()


async def _prepare_checkin(group: dict, upstream_id: int | None, directory: Path, account: dict,
                           *, single: bool = False) -> tuple[dict, dict | None]:
    """在实际发出前复核状态，再按原目录、文件和身份读最新凭证。第二项非空时跳过。"""
    uid = str(account.get('uid') or '')
    if not group.get('enabled', True):
        return {}, _checkin_inactive('分组已停用，已跳过签到')
    if not uid.strip():
        return {}, _checkin_inactive('账号凭证不完整，请重新登录后再签到')
    if not single and not _checkin_group_current(group, upstream_id, directory):
        return {}, _checkin_inactive('分组配置已变更，请刷新列表后再签到')
    meta: dict = {'uid': uid, 'file': account['file'], 'realm': account.get('realm')}
    if single:
        # 手停账号不在本地池的 accounts 中。保留此位才能读到它的 inactive_auth。
        meta['disabled_by_panel'] = _checkin_panel_disabled(account['file'], directory)
    await _merge_checkin_status(group, [meta])
    if not _checkin_group_current(group, upstream_id, directory):
        return {}, _checkin_inactive('分组配置已变更，请刷新列表后再签到')
    if single and meta['disabled_by_panel'] != _checkin_panel_disabled(account['file'], directory):
        return {}, _checkin_inactive('账号停用状态已变更，请刷新列表后再签到')
    blocked = _checkin_block_reason(meta, single=single)
    if blocked:
        return {}, _checkin_inactive(blocked)
    # #581 单次允许在临时停用后点选原文件；批量不能回退到 .disabled。
    read = wb2api.read_account_file_any if single else wb2api.read_account_file
    try:
        raw = read(account['file'], directory)
        native = stored_realm(raw)
    except (OSError, ValueError, TypeError, AttributeError):
        return {}, _checkin_inactive('账号文件已变更或无法读取，请刷新列表后再签到')
    payload = _auth_dict(raw, directory)
    if (str(payload['uid'] or '') != uid or routable_realm(payload) != native
            or (account.get('realm') and native != account['realm'])):
        return {}, _checkin_inactive('账号或版本已变更，请刷新列表后再签到')
    if not single and raw.get('skip_tasks') is True:
        return {}, {'ok': False, 'skipped': True, 'skip_tasks': True,
                    'message': '已设置不参与定时任务，已跳过'}
    if str(payload['enterprise_id'] or '').strip():
        return {}, {'ok': False, 'code': -2, 'message': '该账号不支持签到，已跳过', 'skipped': True}
    if not isinstance(payload['access_token'], str) or not payload['access_token'].strip():
        return {}, _checkin_inactive('账号凭证不完整，请重新登录后再签到')
    if 0 < payload['expires_at'] <= time.time():
        return {}, _checkin_inactive('账号登录令牌已过期，已跳过签到')
    payload['uid'] = uid
    if ('checkin_at' in meta and meta.get('realm') == native
            and meta.get('refresh_succeeded_at') == wb2api.account_expiry(raw.get('refresh_succeeded_at'))):
        payload['checkin_at'] = meta['checkin_at']
    payload['_checkin_group'] = group.get('id')
    payload['_risk_cached'] = upstreamsvc.uses_local_group_pool(group)
    expected = dict(payload)
    session = creditsvc.session_fingerprint(account['file'], renew._account_payload(raw, directory))

    def still_current() -> bool:
        if not _checkin_group_current(group, upstream_id, directory):
            return False
        try:
            if single and meta['disabled_by_panel'] != _checkin_panel_disabled(account['file'], directory):
                return False
            latest = read(account['file'], directory)
            if stored_realm(latest) != native or (not single and latest.get('skip_tasks') is True):
                return False
            if creditsvc.session_fingerprint(account['file'], renew._account_payload(latest, directory)) != session:
                return False
            now = _auth_dict(latest, directory)
        except (OSError, ValueError, TypeError, AttributeError):
            return False
        keys = ('uid', 'access_token', 'realm', 'domain', 'enterprise_id', 'proxy', 'proxy_session', 'device_token')
        return (routable_realm(now) == native and not 0 < now['expires_at'] <= time.time()
                and all(str(now[k] or '') == str(expected[k] or '') for k in keys))

    payload['_checkin_current'] = still_current
    return payload, None


def _checkin_balance_auth(filename: str, directory: Path, sent: dict) -> dict | None:
    """签到回执可能晚于重新登录或令牌过期，此时不再补查旧会话的余额。"""
    if (check := sent.get('_checkin_current')) and not check():
        return None
    try:
        revision = wb2api.account_revision(directory / filename)
        current = _auth_dict(wb2api.read_account_file_any(filename, directory), directory)
    except (OSError, ValueError):
        return None
    if 0 < current['expires_at'] <= time.time():
        return None
    identity = ('uid', 'access_token', 'enterprise_id', 'realm', 'domain')
    if any(str(current[k] or '') != str(sent[k] or '') for k in identity):
        return None
    current['_credit_file'] = filename
    current['_credit_revision'] = revision
    return current


@router.get('/accounts/{filename}/official-usage')
async def account_official_usage(filename: str, upstream_id: int | None = Query(None),
                                 user: dict = Depends(security.require_admin),
                                 period: officialusage.Period = 'today',
                                 account_revision: str | None = None) -> dict:
    """管理员点按后只查询该账号所选周期的官方用量，不重登、不翻页、不写明细。"""
    try:
        group = _group(upstream_id)
        if not group.get('enabled', True) or filename.endswith(wb2api.DISABLED_SUFFIX):
            return officialusage.unavailable(period)
        directory = _require_dir(group)
        owner = directory.resolve()
        path = wb2api._safe_file(filename, directory)
        revision = wb2api.account_revision(path)
        if not revision or (account_revision is not None and account_revision != revision):
            return officialusage.unavailable(period)
        raw = wb2api.read_account_file(filename, directory)
        selected = _auth_dict(raw, directory)
        if wb2api.account_revision(path) != revision or not officialusage.eligible(raw, selected):
            return officialusage.unavailable(period)
        uid = str(selected['uid'])
        selected['uid'] = uid
        # 只接受明确在池且可用的账号。签到允许手动触发的停用账号在此不例外。
        meta = {'uid': uid, 'file': filename, 'realm': stored_realm(selected), 'account_revision': revision}
        await _merge_checkin_status(group, [meta])
        if (meta.get('in_pool') is not True or meta.get('healthy') is False or meta.get('cooling')
                or meta.get('invalid_reason_code') == 'ambiguous_identity'
                or (meta.get('refresh_risk') or {}).get('paused') or _checkin_block_reason(meta)):
            return officialusage.unavailable(period)
        selected['_risk_cached'] = True  # 上面刚合并本组状态，不重复拉取或跨组查询。

        def current() -> bool:
            try:
                return (_checkin_group_current(group, upstream_id, directory)
                        and directory.resolve() == owner
                        and not (directory / (filename + wb2api.DISABLED_SUFFIX)).exists()
                        and wb2api.read_account_file(filename, directory) == raw
                        and wb2api.account_revision(path) == revision
                        and officialusage.eligible(raw, selected)
                        and not accountrisk.paused_cached(uid, directory))
            except (OSError, ValueError, TypeError, RuntimeError):
                return False

        return await officialusage.summary(selected, group, filename, current, raw, period=period, revision=revision)
    except (HTTPException, ValueError, OSError, TypeError, AttributeError, RuntimeError):
        return officialusage.unavailable(period)


@router.get('/accounts/{filename}/checkin-status')
async def account_checkin_status(filename: str, upstream_id: int | None = Query(None),
                                 user: dict = Depends(security.require_admin)) -> dict:
    """只查询当前账号签到活动，不签到、不写签到日志、不查询余额。"""
    group = _group(upstream_id)
    if not group.get('enabled', True):
        return checkinstatus.Status(-2, '分组已停用，未查询签到状态').public()
    directory = _require_dir(group)
    selected = _auth_dict(_load(filename, directory), directory)
    if str(selected['enterprise_id'] or '').strip():
        return checkinstatus.UNAVAILABLE.public()
    payload, skipped = await _prepare_checkin(
        group, upstream_id, directory,
        {'file': filename, 'uid': selected['uid'], 'realm': stored_realm(selected)}, single=True)
    if skipped:
        return checkinstatus.Status(-2, skipped['message']).public()
    return await tencent.checkin_status(payload, stored_realm(payload))


@router.post('/accounts/{filename}/checkin')
async def account_checkin(filename: str, upstream_id: int | None = Query(None),
                          user: dict = Depends(security.require_admin)) -> dict:
    group = _group(upstream_id)
    base_dir = _require_dir(group)
    selected = _auth_dict(_load(filename, base_dir), base_dir)
    uid = str(selected['uid'] or '')
    if str(selected['enterprise_id'] or '').strip():
        return {'ok': False, 'code': -2, 'message': '该账号不支持签到，已跳过', 'skipped': True}
    if not isinstance(selected['access_token'], str) or not selected['access_token'].strip():
        return _checkin_inactive('账号凭证不完整，请重新登录后再签到')
    payload, skipped = await _prepare_checkin(
        group, upstream_id, base_dir, {'file': filename, 'uid': uid, 'realm': stored_realm(selected)},
        single=True)
    if skipped:
        return skipped
    nickname = payload['nickname']

    # 今天已经签过就不再打上游：腾讯对重复签到回 10001（幂等成功，不是错误），
    # 但每点一次都是一次真实 RPC，而且会在签到记录里堆出一串「今日已签到」，
    # 把真正的失败记录挤出视线（线上实测：同一个账号一天被记了 11 条）。
    # 这里就地返回、不写日志，让「签到记录」保持「每次实际动作一条」。
    scope = _checkin_scope(group, stored_realm(payload))
    done_at = _checkin_done(group, [payload]).get((stored_realm(payload), uid))
    if done_at is not None:
        return {
            'ok': True,
            'code': 10001,
            'already': True,
            'message': '今日已签到，无需重复',
            'checkin_today': done_at,
            'credits': None,
            'expiries': [],
        }

    # 与后续积分查询共用账号线路、设备及保护暂停检查。
    code, message = await tencent.checkin(payload, stored_realm(payload))
    if code == -2:
        return _checkin_inactive(message)
    # 0 = 签到成功；10001 = 今日已签到，同样视为成功；
    # -2 = 该版本不支持签到（保留给未来未知 realm），不是失败
    ok = code in (0, 10001)
    db.add_checkin_log(uid, nickname, 'manual', ok, code, message, scope=scope, realm=stored_realm(payload))
    if code == checkinstatus.UNCONFIRMED.code:
        return {'ok': False, 'code': code, 'message': message, 'skipped': True, 'unconfirmed': True}

    # 签到成功后查一次实时积分，既供页面展示，也供配套网关校验后更新调度余额。
    credits: int | float | None = None
    expiries: list[dict] = []
    credit_meta: dict = {}
    if ok:
        # 签到会改变余额，先失效缓存再查实时值
        creditsvc.invalidate(uid, auth_dir=base_dir)
        # 列表里的「今日已签到」随之变化（issue #444 的缓存要立刻作废）。
        _invalidate_account_cache(group)
        if code == 0 and _checkin_group_current(group, upstream_id, base_dir):
            current = _checkin_balance_auth(filename, base_dir, payload)
            if current is not None:
                current['_credit_meta'] = credit_meta
                _, credits, _, _, _, expiries = await creditsvc.get_credits(
                    current, nickname=nickname, force=True,
                )

    return {
        'ok': ok,
        'code': code,
        'message': message,
        # 10001 = 腾讯说「今天已签过」：这也是成功，但和「本次刚签上」在提示语上
        # 要分开说 —— 否则用户会以为自己的点击真的又签了一次。
        'already': code == 10001,
        'credits': credits,
        'expiries': expiries,
        **credit_meta,
    }


def _credit_tag_window(directory: Path, uid: str, local: list[dict], end: int) -> tuple[int, int]:
    """已删除的同前缀账号可能留下过请求。仅有明确冲突证据时限制短 UID 的可归属区间。"""
    added = db.account_added_times(directory)
    present = {item['uid'] for item in local}
    selected_at = added.get(uid, 0)
    since, until = 0, end
    for previous, timestamp in added.items():
        if previous in present or previous[:8].lower() != uid[:8].lower():
            continue
        if timestamp < selected_at:
            # 请求只记到秒，加入当秒无法辨别先后。
            since = int(selected_at) + 1
        else:
            # 别的账号后来加入，且没有其移除时间，无法可靠归属此后的旧请求。
            until = min(until, int(timestamp))
    return since, until


@router.get('/accounts/{filename}/credit-flow')
def account_credit_flow(filename: str, upstream_id: int | None = None,
                        account_revision: str | None = None, day: str | None = None,
                        page: int = 1, page_size: int = 30,
                        user: dict = Depends(security.current_user)) -> dict:
    """按服务器本地日读取留存的单号积分流水。只看本地文件和数据库，不拉余额或状态。"""
    today = db.day_of()
    day = today if day is None else day
    try:
        date = datetime.date.fromisoformat(day)
        if date.isoformat() != day or day > today:
            raise ValueError
        # 夏令时切换日可能少于或多于 24 小时。
        start = db.day_start_ts(day)
        end = db.day_start_ts((date + datetime.timedelta(days=1)).isoformat())
    except (ValueError, OSError, OverflowError) as exc:
        raise HTTPException(400, '日期应为 YYYY-MM-DD，且不能晚于今天') from exc
    if upstream_id is not None and not 0 <= upstream_id <= 2**63 - 1:
        raise HTTPException(400, '分组编号超出范围')
    if not 1 <= page <= 1_000_000 or not 1 <= page_size <= 100:
        raise HTTPException(400, '页码或每页条数超出范围')
    group = _group(upstream_id)
    directory = _require_dir(group)
    try:
        path = wb2api._safe_file(filename, directory)
    except ValueError as exc:
        raise HTTPException(400, '非法的账号文件名') from exc
    changed = HTTPException(409, '账号或分组已变化，请刷新账号列表后重试')
    revision = wb2api.account_revision(path)
    if account_revision is not None and account_revision != revision:
        raise changed
    if not revision:
        raise HTTPException(404, '账号文件不存在')
    owner = directory.resolve()
    local = wb2api.list_auth_accounts(directory)
    account = next((a for a in local if a.get('file') == filename), None)
    if not account or account.get('account_revision') != revision:
        raise changed
    uid = account['uid']
    if not re.fullmatch(r'[A-Za-z0-9._-]{1,8}', uid[:8]) or uid != uid.strip():
        raise HTTPException(409, '账号缺少可识别的 UID')
    version = account['realm']
    # 旧收入只有完整 UID，旧请求只有版本和短 UID。禁用的账号也可能产生过流水，
    # 同名不能辅助消歧。新收入使用账单来源，新请求只在请求时的分组内核对。
    unique_uid = unique_tag = unique_group_tag = True
    tag = uid[:8].lower()
    for source in upstreamsvc.list_upstreams():
        other_dir = _group_dir(source)
        if other_dir is None:
            continue
        same_group = source['id'] == group['id']
        candidates = local if same_group else wb2api.list_auth_accounts(other_dir)
        for other in candidates:
            if same_group and other['file'] == filename:
                continue
            other_uid = other['uid']
            if other_uid == uid:
                unique_uid = False
                if same_group and other['realm'] == version:
                    raise HTTPException(409, '同组存在重复账号，无法单独归属积分流水')
            if other['realm'] == version and other_uid.strip()[:8].lower() == tag:
                unique_tag = False
                if same_group:
                    unique_group_tag = False
    result = db.account_credit_flow(
        uid=uid, realm=version, upstream_id=group['id'] or 0,
        scope=creditsvc.ledger_scope(account, directory), unique_uid=unique_uid,
        unique_tag=unique_tag, unique_group_tag=unique_group_tag,
        tag_window=_credit_tag_window(directory, uid, local, end),
        start=start, end=end, page=page, page_size=page_size,
    )
    current = _group(upstream_id)
    if (_group_dir(current) != directory or directory.resolve() != owner
            or current.get('base_url') != group.get('base_url')
            or wb2api.account_revision(path) != revision):
        raise changed
    return {'day': day, 'today': today, **result}


@router.get('/accounts/{filename}/credits')
async def account_credits(
    filename: str,
    force: bool = False,
    upstream_id: int | None = Query(None),
    user: dict = Depends(security.require_admin),
) -> dict:
    """查询单个账号的实时积分余额与套餐到期时间（直接向腾讯查询，带 60s 缓存）。

    force=true 可绕过缓存强制查询。
    expiries: [{'at': epoch 秒, 'amount': 额度}]，按到期时间升序，只含仍有余额的套餐。
    """
    base_dir = _require_dir(_group(upstream_id))
    raw = _load(filename, base_dir)
    acct = raw.get('account', raw) or {}
    auth = _auth_dict(raw, base_dir)
    auth['_credit_file'] = filename
    auth['_credit_revision'] = wb2api.account_revision(base_dir / filename)
    auth['_credit_meta'] = {}
    ok, value, message, cached, age, expiries = await creditsvc.get_credits(
        auth, force=force, nickname=str(acct.get('nickname') or ''),
    )
    return {
        'ok': ok,
        **({'auth_status': 'account_restricted'} if not ok and creditsvc.restricted_message(message) else {}),
        'credits': value,
        'message': message,
        'cached': cached,
        'cache_age': age,
        'expiries': expiries,
        **auth['_credit_meta'],
    }


def _local_accounts() -> dict[str, dict]:
    """本机**所有分组**当前存在的账号 uid 及其调度状态（不查上游）。

    快照按 uid 登记、不分分组，所以判断「这个 uid 还在不在」也要跨分组找。
    `active` 只依赖本地就能判的信号：账号文件存在、没有 `.disabled` 后缀、
    令牌没有过期。上游的 `disabled`/`manual_disabled` 要问 /status，这个只读
    接口刻意不发请求；跨分组同名 uid 只要有一组可用就算可用。
    """
    found: dict[str, dict] = {}
    for group in upstreamsvc.list_upstreams():
        directory = _group_dir(group)
        if directory is None:
            continue
        for account in wb2api.list_auth_accounts(directory):
            uid = str(account.get('uid') or '').strip()
            if not uid:
                continue
            active = (not str(account.get('file') or '').endswith('.disabled')
                      and not account.get('is_expired'))
            prev = found.get(uid)
            found[uid] = {'active': active or bool(prev and prev['active'])}
    return found


@router.get('/accounts/admin-api-status')
def account_admin_api_status(upstream_id: int | None = Query(None),
                             user: dict = Depends(security.require_admin)) -> dict:
    """上游「账号管理接口」（admin.enabled）开关状态，供解禁队列提示用。

    revive / enable / disable 这组解封操作都依赖上游这组接口：开关没开时，
    重新登录只换令牌、清不掉「禁用」位。前端据此把「可通过解禁队列重新登录
    解封」换成「需先在设置开启管理接口」，避免误导用户白重登。

    这里只读**本地配置文件**、不做运行时探测：运行时是否生效由「保存设置自动
    重启」保证；若要更精确（配置已开但运行中的上游没加载到它），应参照
    `_disable_hint` 的运行时诊断逻辑，本接口刻意保持轻量。

    非默认分组通常跑在另一套容器/主机上，面板读不到它的 config.json——
    这时返回 `enabled=None`（未知），前端就不会拿默认分组的开关状态去误导它。
    """
    group = _group(upstream_id)
    if not group.get('is_default'):
        return {'enabled': None}
    enabled, _ = wb2api.admin_enabled_in_config()
    # 只回开关状态，不回配置路径（`where`）——那是部署信息，前端也用不到，
    # 最小化接口暴露面。
    return {'enabled': enabled}


@router.get('/accounts/credits-snapshot')
def credits_snapshot(include_inactive: bool = Query(False),
                     user: dict = Depends(security.current_user)) -> dict:
    """已登记的积分快照（只读，**不触发任何上游查询**）。

    给外部工具/对账用：默认只返回**当前还在、且还能被调度**的账号的登记值，
    这样按 uid / 按域汇总出来的余额就是实际可花的量（issue #404）。已删除账号
    的登记在删号时清掉，读取时也不会再返回；停用（`.disabled`）、令牌过期的
    账号默认排除，传 `include_inactive=true` 可以连它们一起看，每行带
    `active=false`。

    `known` 仍保留：返回的每一行都是 known=true（历史记录/已删号不再下发）。
    数字是「已登记」而非实时余额，请配合 `registered_at` 展示。
    """
    payload = creditsvc.snapshot_entries()
    local = _local_accounts()
    rows: list[dict] = []
    for row in payload['accounts']:
        info = local.get(row['uid'])
        if info is None:
            # 已删账号：登记值不该再参与汇总（删号路径已清理，这里兜住升级前的残留）。
            continue
        row['known'] = True
        row['active'] = bool(info['active'])
        if row['active'] or include_inactive:
            rows.append(row)
    rows.sort(key=lambda r: r['uid'])
    return {
        'snapshot_at': max((r['registered_at'] or 0 for r in rows), default=0),
        'count': len(rows),
        'known_count': len(rows),
        'active_count': sum(1 for r in rows if r['active']),
        'total_registered': len(payload['accounts']),
        'accounts': rows,
    }


def _credit_risk_pause(account: dict) -> bool:
    """上游风险状态损坏时不展示已缓存的明细，也不主动探测该账号。"""
    risk = account.get('refresh_risk')
    if risk is None:
        return False
    if not isinstance(risk, dict) or risk.get('paused'):
        return True
    try:
        return accountrisk.is_risk_pause(account)
    except (TypeError, ValueError, OverflowError):
        return True


def _skip_auto_credits(account: dict) -> bool:
    """只读余额允许有效的临时手动冷却。一般停用、额度排队和认证风险仍须跳过。"""
    return bool(
        account.get('disabled_by_panel') or account.get('disabled')
        or (account.get('manual_disabled') and not wb2api.manual_cooling_active(account))
        or account.get('is_expired') or account.get('needs_relogin') or account.get('invalid_reason')
        or account.get('auth_status') in ('token_expired', 'token_revoked', 'session_dead',
                                          'auth_rejected', 'account_restricted')
    )


def _credit_sources(accounts: list[dict]) -> list[dict]:
    """批量余额按 UID 返回。多个文件共用 UID 时，只接受唯一活动文件或唯一确认入池的文件。"""
    by_uid: dict[str, list[dict]] = {}
    for account in accounts:
        by_uid.setdefault(account['uid'], []).append(account)
    selected = []
    for copies in by_uid.values():
        if len(copies) > 1:
            copies = [a for a in copies if not a.get('disabled_by_panel')]
        if len(copies) > 1:
            copies = [a for a in copies if a.get('in_pool') is True]
        if len(copies) == 1:
            selected.append(copies[0])
    return selected


@router.post('/accounts/refresh-credits')
async def refresh_all_credits(
    force: bool = True,
    upstream_id: int | None = Query(None),
    file: str | None = Query(None, description='只刷新这一个账号文件（issue #432）'),
    user: dict = Depends(security.current_user),
) -> dict:
    """并发查询所有账号的积分，返回 {uid: credits} 与每条是否来自缓存。

    上游 /status 的 credits 只在它定时任务时更新，可能滞后数小时；
    本接口直接向腾讯查询。force=true（默认）用于「刷新积分」按钮，
    强制绕过 60 秒缓存；force=false 用于页面加载，命中缓存时不重复请求腾讯。
    无论哪种，都回传 cached / cache_age，前端据此标注「实时 / 缓存」。

    ## 权限（issue #56）

    `force=false`（页面加载那条路）**任何已登录用户都能调**：它读取的是
    账号余额，属于只读信息，只读账号同样应当看到**同一份**数字。
    此前整个接口都是 admin-only，于是只读账号的页面加载静默 403，界面
    回退到上游 `/status` 的快照值——那是「上游上次调度这个账号时记下的」，
    可能滞后数小时、也可能还是 0，用户看到的就是「积分不对 / 有两个显示 0」。

    `force=true`（显式点「刷新积分」）仍然只有管理员能调：它会**强制**绕过
    缓存、对所有账号发起一次真实查询，属于「主动触发外部调用」的动作，
    不该由只读账号驱动。
    """
    if force and str(user.get('role') or '') != 'admin':
        raise HTTPException(status_code=403, detail='刷新积分需要管理员权限')

    group = _group(upstream_id)
    base_dir = _require_dir(group)
    accounts = wb2api.list_auth_accounts(base_dir)
    # 直呼路由函数（测试 / 内部复用）时拿到的是 FastAPI 的 Query 哨兵，不是 str；
    # 非字符串一律当「没传」，否则会把哨兵当成文件名去匹配（必然 404）。
    if isinstance(file, str) and file.strip():
        # 单账号刷新（issue #432）：账号多时只想更新某一个号的积分，
        # 不必为它把整池都打一遍上游。文件名不在本组时按 404 处理，
        # 不静默退化成「刷了全部」——那会让用户以为只刷新了一个。
        wanted = str(file).strip()
        picked = [a for a in accounts if a.get('file') == wanted]
        if not picked:
            picked = [a for a in accounts if a.get('file') == wanted + wb2api.DISABLED_SUFFIX]
        if not picked:
            raise HTTPException(status_code=404, detail='账号不存在（可能已被删除或不在该分组）')
        accounts = picked
    # 扇出上限（issue #161）：本接口对**全部账号**并发，而它们共用同一个 httpx
    # 连接池（借用语义见 config.http_client）。不设上限时账号一多就把池占满，
    # 排队超过 pool 超时（WB_TENCENT_TIMEOUT）即抛 PoolTimeout —— 报告人看到的
    # 「单号测活报 请求异常: PoolTimeout」正是被这一批批量请求挤出来的：测活借的
    # 是同一个池，它排在队尾。限流后批量任务最多占 CREDITS_CONCURRENCY 个连接，
    # 而交互操作（测活/单号刷新）另走独立车道，谁也不会把谁饿死。
    # 只读账号也会定时走这里。一批只取一次状态，避免为每个账号重复拉全池；
    # 同址分组只使用自己目录的状态，不能把默认组同名账号的暂停带进来。
    count = len(accounts)
    if group and not force and not group.get('enabled', True):
        accounts = []
    accounts = [a for a in accounts if not a.get('realm_unavailable') and routable_realm(a) is not None]
    if accounts and group:
        status = (grouppool.group_pool_status(group) if upstreamsvc.uses_local_group_pool(group)
                  else await accountrisk.batch_status(group))
        wb2api.merge_pool_status(accounts, status, base_dir, session_dead=creditsvc.session_dead_uids(base_dir))
    accounts = _credit_sources([a for a in accounts if not a.get('realm_unavailable')])
    skipped = count - len(accounts)
    sem = asyncio.Semaphore(config.CREDITS_CONCURRENCY)
    credit_meta: dict[str, dict] = {}

    async def one(
        acc: dict,
    ) -> tuple[str, bool, int | float | None, str, bool, int | None, list[dict], str]:
        # 信号量包住**整次取数**而不是只包网络那一段：缓存命中时它几乎瞬时，
        # 等到有空位才读凭证，避免排队期间账号已经重登或续期。
        async with sem:
            try:
                revision = wb2api.account_revision(base_dir / acc['file'])
                raw = wb2api.read_account_file(acc['file'], base_dir)
            except Exception:  # 一个文件损坏不应打断整批，也不回传宿主机目录
                return acc['uid'], False, None, '读取账号文件失败，请检查文件或刷新列表', False, None, [], ''
            auth = _auth_dict(raw, base_dir)
            auth['_credit_file'] = acc['file']
            auth['_risk_cached'] = True
            if not force:
                auth['_auto_credits'] = True
                auth['_skip_credits'] = _skip_auto_credits(acc)
            if _credit_risk_pause(acc):
                return acc['uid'], False, None, '账号已保护性暂停，请检查账号预警', False, None, [], revision
            if not force and (acc.get('disabled_by_panel') or acc.get('auth_status')):
                # 启停只改文件后缀，同一凭证的计费缓存可能仍在。不可将它作为本轮新余额返回。
                return acc['uid'], False, None, '账号当前不可用，已跳过自动积分查询', False, None, [], revision
            if routable_realm(auth) is None or (acc.get('realm') and stored_realm(auth) != acc['realm']):
                return acc['uid'], False, None, '账号版本不可用或已变更，已跳过', False, None, [], ''
            if not auth['uid'] or str(auth['uid']) != acc['uid']:
                # 排队期间文件可能已替换，不能把新账号的余额返回给旧的列表项。
                return acc['uid'], False, None, '账号信息缺失或已变更，请刷新列表', False, None, [], ''
            auth['_credit_revision'] = revision
            auth['_credit_meta'] = credit_meta[acc['uid']] = {}
            ok, value, message, cached, age, expiries = await creditsvc.get_credits(
                auth, force=force, nickname=str(acc.get('nickname') or ''),
            )
        return acc['uid'], ok, value if ok else None, message, cached, age, expiries, revision

    results = await asyncio.gather(*(one(a) for a in accounts)) if accounts else []

    credits_map: dict[str, int | float | None] = {}
    meta: dict[str, dict] = {}
    failed: list[str] = []
    for acc, result in zip(accounts, results):
        uid, ok, credits, message, cached, age, expiries, revision = result
        # 先完成的查询还要等整批结束。期间重登或换证后，旧余额及旧受限提示都不能复用。
        if revision and wb2api.account_revision(base_dir / acc['file']) != revision:
            ok, credits, message = False, None, '账号信息已变更，请刷新列表'
            cached, age, expiries, revision = False, None, [], ''
        credits_map[uid] = credits
        meta[uid] = {
            'account_revision': revision,
            'cached': cached,
            'cache_age': age,
            'message': message,
            'expiries': expiries,
            **(credit_meta.get(uid, {}) if ok and revision else {}),
        }
        # 企业额度不限量时，查询成功但没有可相加的数值。
        if not ok:
            meta[uid]['credit_query_failed'] = True
            if creditsvc.restricted_message(message) or (
                    not force and revision and revision == acc.get('account_revision')
                    and acc.get('auth_status') == 'account_restricted'):
                meta[uid]['auth_status'] = 'account_restricted'
            if not force and (_skip_auto_credits(acc) or _credit_risk_pause(acc)):
                skipped += 1
                continue
            failed.append(f'{uid[:12]}: {message}')

    total = count - skipped
    return {
        'total': total,
        'skipped': skipped,
        'succeeded': total - len(failed),
        'credits': credits_map,
        'meta': meta,
        'failed': failed,
    }


def _checkin_semaphore() -> asyncio.Semaphore:
    """保留并发硬上限（默认 1）；真正的错峰由 taskpacing 的最小间隔保证。"""
    return asyncio.Semaphore(config.CHECKIN_CONCURRENCY)


# 软拒绝不再自动重试：code -3 来自「10001 签到失败，请稍后重试」，也可能是
# 风控软拒绝，无法仅凭业务码区分。自动 5s/15s 连打会把一次可疑请求放大成三次；
# 改为如实报失败，由用户稍后手动重试（或等下一轮定时任务）。
_CHECKIN_RETRY_DELAYS: tuple[float, ...] = ()


async def _checkin_with_retry(payload: dict, realm) -> tuple[int, str]:
    """执行一次签到；保留函数名给现有调用/tests，遇到软拒绝不自动追打。"""
    code, message = await tencent.checkin(payload, realm)
    for delay in _CHECKIN_RETRY_DELAYS:
        if code != -3:
            break
        await asyncio.sleep(delay)
        code, message = await tencent.checkin(payload, realm)
    return code, message


def _checkin_block_reason(acc: dict, *, single: bool = False) -> str:
    """账号当前不可签到的本地原因；空串表示可以请求。

    这些状态来自账号池/上游状态，不是本次签到产生的失败，因此批量里按
    skipped 处理、不写入签到失败日志，更不能再拿失效 Token 去打上游。
    #581 单号手动签到不改变转发和调度状态。批量与定时签到仍跳过停用账号。
    处于 cooling 但登录态仍有效的账号不拦截：签到本身可能帮助积分恢复。
    """
    if acc.get('realm_unavailable') or acc.get('invalid_reason_code') == 'realm_unavailable':
        return '账号版本不可用，请检查上游版本设置'
    if not single and acc.get('disabled_by_panel'):
        return '账号已在本面板临时禁用，已跳过签到'
    if not single and acc.get('manual_disabled'):
        return '账号已被手动停用，已跳过签到'
    if acc.get('disabled') or acc.get('auth_status') == 'account_restricted':
        return '账号已被系统禁用或上游限制，已跳过签到'
    if accountrisk.is_risk_pause(acc):
        return '账号已保护性暂停，请先检查账号预警'
    paused_only = acc.get('disabled_by_panel') and acc.get('invalid_reason_code') == 'panel_disabled'
    if acc.get('auth_status') == 'token_expired':
        return '账号登录令牌已过期，已跳过签到'
    if (acc.get('needs_relogin') or acc.get('auth_status') in ('token_revoked', 'session_dead', 'auth_rejected')
            or (acc.get('invalid_reason') and not paused_only)):
        return '账号登录态已失效，请重新登录后再签到'
    if acc.get('is_expired'):
        return '账号登录令牌已过期，已跳过签到'
    return ''


async def _merge_checkin_status(group: dict, accounts: list[dict]) -> None:
    """就地合并单号或整组账号的运行时状态（disabled/manual_disabled/needs_relogin）。

    list_auth_accounts 只读文件，不含 /status 的运行时字段；不合并的话
    _checkin_block_reason 在生产里看不到上游禁用/手动停用状态，会拿作废
    Token 继续打签到接口。状态查询失败不影响本地字段判断。
    """
    try:
        if upstreamsvc.uses_local_group_pool(group):
            status = grouppool.group_pool_status(group)
        else:
            status = await wb2api.get_status(
                base_url=group['base_url'],
                api_key=upstreamsvc.forward_api_key(group),
            )
    except Exception:  # noqa: BLE001
        status = {}
    # 无法查询上游时也要合并本地「需重登」标记。
    wb2api.merge_pool_status(accounts, status, _group_dir(group))


async def _routable_batch(group: dict, accounts: list[dict]) -> tuple[list[dict], int]:
    """面板和上游可能在不同时间读到开关，混合组只处理双方都已启用的版本。"""
    ready = [a for a in accounts if not a.get('realm_unavailable') and routable_realm(a) is not None]
    international = [a for a in ready if stored_realm(a) == 'global']
    if international:
        await _merge_checkin_status(group, international)
    available = [a for a in ready if not a.get('realm_unavailable')]
    return available, len(accounts) - len(available)


def _checkin_needs_request(group: dict, account: dict, done_today: dict) -> bool:
    """已签但缺少本次登录的余额时，补查也要纳入账号间隔。"""
    if account.get('skip_tasks') or account.get('checkin_supported') is False or _checkin_block_reason(account):
        return False
    done = done_today.get((stored_realm(account), account.get('uid')))
    if done is None:
        return True
    return (_checkin_sync_enabled(group)
            and not creditsvc.recent_for_checkin(account, _require_dir(group), done))


def _checkin_sync_enabled(group: dict) -> bool:
    if group.get('is_default'):
        return poolbalance.needed(wb2api.load_upstream_config().get('pool', {}))
    return bool(group.get('local_expiring_first') and not group.get('local_single_account')
                and upstreamsvc.uses_local_group_pool(group))


async def _batch_balance(group: dict, directory: Path, account: dict, sent: dict,
                         current: Callable[[], bool] | None, done: int = 0) -> None:
    """查账失败不能改变已经确认的签到结果，也不能触发重新签到。"""
    try:
        if not _checkin_sync_enabled(group) or (current is not None and not current()):
            return
        auth = _checkin_balance_auth(account['file'], directory, sent)
        if auth is None:
            return
        # 包括“今日已签”在内的后台补查遵守自动查询退避和服务端等待。
        auth.update(_auto_credits=True, _credit_after=done, _risk_cached=sent.get('_risk_cached', False))
        await creditsvc.get_credits(auth, nickname=account.get('nickname', ''))
    except Exception as exc:  # 不把响应、账号名或凭证写入日志
        logger.warning('签到后未能核对积分（%s）', type(exc).__name__)


@router.post('/accounts/checkin-all')
async def checkin_all(upstream_id: int | None = Query(None),
                      user: dict = Depends(security.require_admin)) -> dict:
    """对所有账号执行一次签到，并逐条记录结果。

    上游的自动签到只在失败时打日志、成功静默，且没有可触发的 HTTP 接口；
    这里用管理端自己的签到实现补齐「可手动触发 + 可追溯」。

    安全节奏优先：真实请求串行，相邻账号之间随机等待
    WB_CHECKIN_DELAY_MIN_SECONDS..WB_CHECKIN_DELAY_MAX_SECONDS（默认 5..15 秒）。
    官方桌面端是一台设备一个账号、由用户逐次触发；旧版一次扇出 5 个并发、
    多号在 1~2 秒内集中签到，是显著的多账号行为聚类。前端批量请求已同步延长
    超时，不再用「并发换 60 秒内返回」。
    """
    return await _checkin_batch(upstream_id)


async def _checkin_batch(upstream_id: int | None, *, scheduled: dict | None = None,
                         current: Callable[[], bool] | None = None) -> dict:
    """已由每日计划错峰的单个账号复用批量校验，不能再拉取整组或等待第二遍。"""
    group = _group(upstream_id)
    base_dir = _require_dir(group)
    if not group.get('enabled', True):
        raise HTTPException(status_code=409, detail='分组已停用，已跳过签到')
    accounts = [scheduled] if scheduled is not None else wb2api.list_auth_accounts(base_dir)
    await _merge_checkin_status(group, accounts)
    if current is not None and not current():
        return _checkin_inactive('计划或账号已变更，已跳过签到')
    done_today = _checkin_done(group, accounts)
    sem = _checkin_semaphore()

    async def one(acc: dict) -> dict:
        uid = acc.get('uid', '')
        nickname = acc.get('nickname', '')
        # 账号级「不参与定时任务」（issue #437）：批量签到也跳过它（上游调度已
        # 跳过；面板这条批量路径若不跳过，企业账号仍会在这里白打 400/10001）。
        # 这是用户显式设置，不是失败：以 skipped 回执，不计入 total 分母。
        if acc.get('skip_tasks'):
            return {'nickname': nickname, 'ok': False, 'skipped': True,
                    'skip_tasks': True, 'message': '已设置不参与定时任务，已跳过'}
        # 禁用/失效账号不发请求：拿已作废 Token 打签到只会多出 401 与风控噪音。
        # 这类账号与「不支持签到」一样是跳过，不计入 total、不写签到失败日志。
        blocked = _checkin_block_reason(acc)
        if blocked:
            return {'nickname': nickname, 'ok': False, 'skipped': True,
                    'inactive': True, 'code': -2, 'message': blocked}
        # 不支持签到的账号（如企业账号）直接跳过：不记失败，也不打上游请求。
        # CN 与 global 的个人账号现在都支持签到（见 realm.supports_checkin）。
        if acc.get('checkin_supported') is False:
            msg = '该账号不支持签到，已跳过'
            db.add_checkin_log(uid, nickname, 'manual-batch', False, -2, msg,
                               scope=_checkin_scope(group, stored_realm(acc)), realm=stored_realm(acc))
            return {'nickname': nickname, 'ok': False, 'skipped': True,
                    'code': -2, 'message': msg}

        # 已签账号不再提交签到或记录成功。缺少调度所需的账单时仍按节奏补查余额。
        done = done_today.get((stored_realm(acc), uid))
        if done is not None and not _checkin_needs_request(group, acc, done_today):
            return {'nickname': nickname, 'ok': True, 'already': True,
                    'code': 10001, 'message': '今日已签到，已跳过'}

        async with sem:
            # 错峰和并发排队都可能跨越数分钟。获准执行后才复核状态、凭证与今日回执。
            payload, skipped = await _prepare_checkin(group, upstream_id, base_dir, acc)
            if skipped:
                return {'nickname': nickname, **skipped}
            if current is not None and not current():
                return _checkin_inactive('计划或账号已变更，已跳过签到')
            scope = _checkin_scope(group, stored_realm(payload))
            if done is not None and done < _today_start():
                done = None
            done = _checkin_done(group, [payload]).get((stored_realm(payload), uid), done)
            if done is not None:
                await _batch_balance(group, base_dir, acc, payload, current, done)
                return {'nickname': nickname, 'ok': True, 'already': True,
                        'code': 10001, 'message': '今日已签到，已跳过'}
            code, message = await _checkin_with_retry(payload, stored_realm(payload))
            if code == -2:
                return {'nickname': nickname, **_checkin_inactive(message)}
            ok = code in (0, 10001)
            db.add_checkin_log(uid, nickname, 'manual-batch', ok, code, message,
                               scope=scope, realm=stored_realm(payload))
            if code == checkinstatus.UNCONFIRMED.code:
                return {'nickname': nickname, 'ok': False, 'code': code, 'message': message,
                        'skipped': True, 'unconfirmed': True}
            if ok:
                creditsvc.invalidate(uid, auth_dir=base_dir)
                _invalidate_account_cache(group)
                await _batch_balance(group, base_dir, acc, payload, current)
            return {'nickname': nickname, 'ok': ok, 'code': code, 'message': message,
                    'already': code == 10001}

    if scheduled is not None:
        return await one(scheduled)
    results = await taskpacing.run_accounts(
        'checkin', accounts, one,
        needs_request=lambda a: _checkin_needs_request(group, a, done_today),
        min_bounds=config.checkin_delay_bounds(),
    )
    # 两类账号都不进 `total` 分母，各自单独报数：
    #   · skipped：账号不支持签到（如企业账号），或当前已禁用/失效。既不会成功
    #     也不是本次失败；算进 total 会显示成「5/6 成功」，诱导用户反复去点。
    #   · already：今日已签到，不重复提交签到。算进 total 会把「无需重复」说成
    #     「刚签成功」，用户会以为这次点击真的又签了一次。
    # 于是 total 的含义收敛成「本次真正发起并需要结果的账号数」，
    # succeeded 自然就是「这次真签上了几个」。
    applicable = [r for r in results if not r.get('skipped')]
    already = [r for r in applicable if r.get('already')]
    attempted = [r for r in applicable if not r.get('already')]
    succeeded = sum(1 for r in attempted if r['ok'])
    if already:
        _invalidate_account_cache(group)
    # 「不参与定时任务」是用户显式设置，不是「账号不支持签到」：单列一项，
    # 否则界面那句「另有 N 个账号不支持签到」会把它们算进去。
    skip_tasks_n = sum(1 for r in results if r.get('skip_tasks'))
    inactive_n = sum(1 for r in results if r.get('inactive'))
    unconfirmed_n = sum(1 for r in results if r.get('unconfirmed'))
    return {
        'total': len(attempted),
        'succeeded': succeeded,
        'already': len(already),
        'skipped': len(results) - len(applicable) - skip_tasks_n - inactive_n - unconfirmed_n,
        'unconfirmed': unconfirmed_n,
        'inactive': inactive_n,
        'skip_tasks': skip_tasks_n,
        'results': list(results),
    }


@router.get('/checkin-logs')
def checkin_logs(
    limit: int = 200,
    uid: str | None = None,
    offset: int = 0,
    days: int | None = None,
    realm: str | None = None,
    user: dict = Depends(security.current_user),
) -> dict:
    """签到记录（分页）：**本端触发的 + 上游自动签到的**统一视图。

    为什么要合并：签到记录原先只写本端触发的（手动 / 批量 / 添加账号），而上游
    定时签到的结果由日志采集器写进 task_logs。于是「自动签到」在签到记录里
    永远看不到——用户反馈的「自动签到不显示」就是这个。

    新网关按版本输出汇总和异常明细。旧网关没有版本标记的整池汇总仍保留，
    两者都不能替代网关 /status 中逐账号的签到回执。

    两张表各自条数都不大，按 ts 归并后在 Python 侧分页，避免为跨表分页写
    UNION + 双重 LIMIT 的复杂 SQL。

    候选量必须覆盖到「当前页的末尾」，不能固定取前 N 条：合并是按时间排序的，
    若只取各表最近的 500 条，落在 500 名之后的记录会永远翻不到，而 total 又是
    真实全量——界面会显示「共 810 条」却翻不出后面 300 条。因此按 offset+limit
    取候选（各表都取这么多，够覆盖最坏情况：全部记录都来自同一张表）。
    """
    start = max(0, int(offset))
    size = min(500, max(1, int(limit)))
    # 各表都取到 start+size，保证合并后第 start..start+size 条一定在候选里
    want = start + size

    realm_map = _realm_uid_filter(realm)
    # 两个版本共用日志库，先过滤再合并分页。2000 是单次读库上限，不是可见范围。
    def candidates(read, count, **kwargs):
        rows, matched = [], 0
        for row in _visible_log_rows(read, realm_map, realm, end=want, uid=uid, days=days, **kwargs):
            matched += 1
            if matched <= want:
                rows.append(row)
        return rows, matched if realm_map is not None else count

    local_total = db.count_checkin_logs(uid=uid, days=days)
    local, local_count = candidates(db.list_checkin_logs, local_total)
    local_items = [{**r, 'auto': False} for r in local]
    for item in local_items:
        if (item.get('kind') == 'checkin' and item.get('code') == checkinstatus.UNCONFIRMED.code
                and item.get('message') == checkinstatus.UNCONFIRMED.message):
            item['level'] = 'info'
            item['unconfirmed'] = True

    # 上游自动签到（采集器落库的 kind='checkin'）
    auto_total = db.count_task_logs(uid=uid, kind='checkin', days=days)
    auto_rows, auto_count = candidates(db.list_task_logs, auto_total, kind='checkin')
    auto_items = []
    for r in auto_rows:
        message = r.get('message_cn') or r.get('message') or ''
        level = tasklog.checkin_level(message, r.get('level', 'error'))
        auto_items.append({
            # 与 checkin_logs 的 id 空间不同，加偏移前缀避免前端 key 冲突
            'id': 10**9 + int(r['id']),
            'ts': r['ts'],
            'uid': r['uid'],
            'nickname': r.get('nickname') or '',
            'source': 'auto',
            'kind': 'checkin',
            'realm': r.get('realm') or '',
            'level': level,
            # 汇总行不代表单个账号成功，success 仅用于界面着色，不参与判定
            'success': level in ('ok', 'credit'),
            'code': None,
            'message': message,
            'auto': True,
        })

    merged = sorted(local_items + auto_items, key=lambda x: x['ts'], reverse=True)

    total = local_count + auto_count
    unfiltered_total = local_total + auto_total

    # 自动侧的行也要解析昵称（上游只带 uid 前 8 位）；本端的已有昵称
    resolve_nick = _nickname_resolver()
    items = merged[start:start + size]
    for it in items:
        if not it.get('nickname'):
            it['nickname'] = resolve_nick(str(it.get('uid') or ''))

    return {
        'items': items,
        'total': total,
        # 分别给出，便于界面说明「本端 N 条 / 自动 M 条」。
        #
        # **这两个数故意不按版本过滤**（与上面的 `total` 不同）：界面用它说明
        # 「清空会删掉多少条」，而清空是整表操作、不分版本——按版本过滤会让提示
        # 少说数量。两个口径各有用途，别把它们「统一」掉。
        'local_total': local_total,
        'auto_total': auto_total,
        # 两个版本合计的条数（版本筛选生效时，`total` 只数当前版本）
        'unfiltered_total': unfiltered_total,
    }


@router.post('/checkin-logs/clear')
def clear_checkin_logs(user: dict = Depends(security.require_session_admin)) -> dict:
    db.clear_checkin_logs()
    return {'ok': True}


def _log_aliases(field: str) -> dict[str, str]:
    """旧日志可能只写了 uid 前 8 位或文件名（#477）。跨分组有歧义时保留原标识。"""
    out: dict[str, str] = {}
    try:
        dirs: list[Path | None] = [None]
        for group in upstreamsvc.list_upstreams(include_default=False):
            directory = _group_dir(group)
            if directory:
                dirs.append(directory)
        for directory in dirs:
            for account in wb2api.list_auth_accounts(directory):
                uid = str(account.get('uid') or '')
                if not uid:
                    continue
                value = str(account.get(field) or ('cn' if field == 'realm' else ''))
                fname = str(account.get('file') or '')
                for alias in (uid, uid[:8], fname, fname.removesuffix('.json')):
                    if alias and out.setdefault(alias, value) != value:
                        out[alias] = ''
    except Exception:  # 账号目录不可读时仍可显示带版本标记的新日志。
        return {}
    return out


def _nickname_resolver() -> Callable[[str], str]:
    """完整 uid 只精确匹配，不能因前 8 位一样就显示另一账号的昵称。"""
    names = _log_aliases('nickname')
    return lambda uid: names.get(uid, '')


def _realm_uid_filter(realm: str | None) -> dict[str, str] | None:
    """无版本标记的旧日志按仍可确定归属的账号过滤，删号及跨版本歧义不推断。"""
    return _log_aliases('realm') if realm else None


def _uid_matches_realm(uid: str, realm_map: dict[str, str] | None, realm: str) -> bool:
    """该日志行的 uid 是否属于指定版本（realm_map 为 None 时恒 True）。

    **未标版本且 uid 为空的通用行属于所有版本**（issue #51）：旧轮次汇总行
    （`checkin done: total=.. ok=..`）不属于任何账号，是「这一轮跑没跑」的唯一凭据。
    按「空 uid 不属于任何版本」处理会让它们在**每个**版本视图下都被筛掉——
    用户看到的现象是「自动签到没跑」，而实际是记录被藏了。

    与下面那段「删号的历史日志宁可不显示」不冲突：那种行的 uid **非空**
    （属于某个真实账号，只是账号已不在表里），仍按前缀匹配的老规矩处理。
    """
    if realm_map is None:
        return True
    u = str(uid or '')
    if not u:
        return True
    want = 'global' if str(realm).strip().lower() == 'global' else 'cn'
    full = realm_map.get(u)
    if full is not None:
        return full == want
    # 上游只给前 8 位：前缀唯一命中才算，命中多个视为不确定、不展示
    if len(u) != 8:
        return False
    hits = {v for k, v in realm_map.items() if k[:8] == u}
    return len(hits) == 1 and hits.pop() == want


def _log_matches_realm(row: dict, realm_map: dict[str, str], realm: str) -> bool:
    """已知归属优先。旧脚本日志没有 uid，开学季与夜猫只运行国内版。"""
    version = 'cn' if row.get('kind') in tasklog.SCRIPT_KIND_LABELS else row.get('realm')
    if version:
        return version == ('global' if str(realm).strip().lower() == 'global' else 'cn')
    return _uid_matches_realm(str(row.get('uid') or ''), realm_map, realm)


def _visible_log_rows(read: Callable, realm_map: dict[str, str] | None, realm: str | None,
                      *, end: int = 0, **filters):
    """按页遍历，带版本筛选时同时用于计算总数，未筛选时只读合并所需的部分。"""
    offset = 0
    while realm_map is not None or offset < end:
        size = 2000 if realm_map is not None else min(end - offset, 2000)
        rows = read(limit=size, offset=offset, **filters)
        for row in rows:
            if realm_map is None or _log_matches_realm(row, realm_map, realm):
                yield row
        if len(rows) < size:
            break
        offset += size


@router.get('/task-logs')
def task_logs(
    limit: int = 200,
    offset: int = 0,
    uid: str | None = None,
    kind: str | None = None,
    days: int | None = None,
    realm: str | None = None,
    user: dict = Depends(security.current_user),
) -> dict:
    """上游自动任务留痕（猫猫旅行 / 活跃上报 / 自动签到 / 保活）。

    上游把这些结果打在容器日志里，容器重建即丢失；本接口读取的是
    后台采集器解析后落库的记录，因此能长期保留并统计积分收益。

    分页返回：列表只取当前页，`total` 为**当前筛选下**的总数，
    概览 `stats` 也按同一时间范围统计，保证数字与列表一致。
    """
    limit = max(1, min(int(limit), 500))
    offset = max(0, min(int(offset), 10_000_000))
    realm_map = _realm_uid_filter(realm)

    # `total` 是**当前筛选下**的条数（列表分页要用），而 `stats` 是**各类型**的
    # 汇总（筛选栏要用它显示每个类型的条数与总条数）。
    #
    # 两者口径必须分开，不能一起按 kind 过滤 —— 这里踩过坑（issue #35）：
    # 原先 realm 分支用 `list_task_logs(kind=kind, ...)` 重算 stats，于是
    # `stats.total` 变成了「当前筛选下」的条数。界面用 `stats.total > 0` 决定
    # 筛选栏是否渲染，点进一个没有记录的类型时它就变成 0 → **整条筛选栏消失**，
    # 用户再也切不回「全部」，只能刷新页面。
    # 也就是说：筛选栏的可见性绝不能依赖筛选结果本身。
    if realm_map is None:
        logs = db.list_task_logs(limit=limit, uid=uid, kind=kind, offset=offset, days=days)
        stats = db.task_log_stats(days=days)
        total = db.count_task_logs(uid=uid, kind=kind, days=days)
    else:
        # 先按版本过滤再分页，避免另一版本的汇总占掉本版的整页位置。
        logs, total = [], 0
        by_kind: dict[str, dict] = {}
        for r in _visible_log_rows(db.list_task_logs, realm_map, realm, uid=uid, days=days):
            k = str(r.get('kind') or '')
            slot = by_kind.setdefault(k, {'count': 0, 'credits': 0})
            slot['count'] += 1
            slot['credits'] += int(r.get('credits') or 0)
            if not kind or kind == k:
                if offset <= total < offset + limit:
                    logs.append(r)
                total += 1
        stats = {
            'by_kind': by_kind,
            'total': sum(v['count'] for v in by_kind.values()),
            'total_credits': sum(v['credits'] for v in by_kind.values()),
        }

    resolve_nick = _nickname_resolver()
    for row in logs:
        if row.get('kind') == 'checkin':
            row['level'] = tasklog.checkin_level(row.get('message') or '', row.get('level', 'error'))
        if row.get('kind') in tasklog.SCRIPT_KIND_LABELS:
            row['realm'] = 'cn'
        row['message_cn'] = tasklog.translate_message(row.get('message', ''))
        row['nickname'] = resolve_nick(str(row.get('uid') or ''))

    return {
        'logs': logs,
        'total': total,
        'stats': stats,
        'kinds': tasklog.KIND_LABELS,
        'collector': tasklog.state(),
    }


@router.post('/task-logs/collect')
async def collect_task_logs(user: dict = Depends(security.require_admin)) -> dict:
    """立即采集一次（不等后台轮询），便于刚跑完任务就看结果。"""
    parsed, added = await tasklog._collect_once()
    return {'ok': True, 'parsed': parsed, 'added': added}


@router.post('/task-logs/clear')
def clear_task_logs(user: dict = Depends(security.require_session_admin)) -> dict:
    db.clear_task_logs()
    return {'ok': True}


# 已完成「有副作用的供给」（签到 / 国际版 trial）的扫码 state。
#
# 为什么需要（issue #26 的连带问题）：落盘失败时我们**故意不丢 state**，好让
# 用户重试不用重新扫码；但前端是每 2 秒轮询同一个 state，而 poll_login 每次都
# 会返回 ready —— 不记一笔的话，每次轮询都会重跑签到与领 trial：重复写签到
# 记录、重复调腾讯接口。仅供「落盘失败 → 重试」这个短窗口使用，随 state 的
# 5 分钟 TTL 一起过期（服务重启后 state 本身也失效，标记无意义）。
_provisioned_states: dict[str, float] = {}


# ── 成长任务一键执行（issue #19）─────────────────────────────
# 调用上游自带的 scripts/task_runner.py。三种模式按风险分级，见 taskrun 模块注释：
# preview 只读 / claim 幂等领奖 / full 点亮+领奖（会伪造上报）。
# 全部仅管理员可用 —— 这些操作会对账号发起真实写请求。


@router.get('/task-run')
def task_run_status(user: dict = Depends(security.require_admin)) -> dict:
    """当前/上次执行状态与输出尾部（界面轮询）。"""
    return taskrun.status()


@router.post('/task-run')
async def task_run_start(
    body: dict = Body(...),
    user: dict = Depends(security.require_admin),
) -> dict:
    """启动一次执行。body: {mode, target, confirm, upstream_id}。

    `full`（点亮 + 领奖）会伪造活跃上报，因此要求显式传 `confirm: true` ——
    与「领奖」区分开，避免手滑点到风险最高的那个。

    `upstream_id` 选分组（issue #274）：不传 = 默认分组；其他分组要求配置了
    本地账号目录（`_require_dir`），脚本通过 `WB2A_AUTHS` 读那一组账号。
    """
    mode = str(body.get('mode') or '').strip()
    target = str(body.get('target') or 'ALL').strip() or 'ALL'
    if mode not in ('preview', 'claim', 'full'):
        raise HTTPException(status_code=400, detail='模式只能是 preview / claim / full')
    if mode == 'full' and body.get('confirm') is not True:
        raise HTTPException(
            status_code=400,
            detail='「点亮任务」会向腾讯发送活跃上报（造画布、连发对话等），'
                   '请先确认：该操作有风控风险，建议先用「预览」看清将要做的事。',
        )
    # 分组参数严格解析：字符串 "3" 静默落到默认分组会让用户在 B 组点任务、
    # 实际跑了 A 组的账号（且界面显示成功）——宁可报 400。
    raw_uid = body.get('upstream_id')
    upstream_id: int | None = None
    if raw_uid not in (None, '', 0, '0'):
        try:
            upstream_id = int(raw_uid)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail='upstream_id 不合法') from None
    group = _group(upstream_id)
    auth_dir = _require_dir(group) if not group.get('is_default') else _group_dir(group)
    # 走线程池版本：start() 内部会解析脚本路径（脚本缺失时还要 fork docker
    # 提取，最长 60 秒），本接口是 async，同步跑它会冻住整个事件循环——
    # 连带把对外网关一起卡住。
    ok, msg = await taskrun.start_async(
        mode, target, auth_dir=auth_dir,
        group_name='' if group.get('is_default') else str(group.get('name') or ''),
    )
    if not ok:
        # 前置拒绝（脚本缺失/已有任务在跑/参数不合法）用 409 表达「状态冲突」，
        # 与「请求本身有错」（400）区分开。
        raise HTTPException(status_code=409, detail=msg)
    # 任务会改写账号的积分 / 冷却 / 签到状态：列表缓存作废（issue #444）。
    _invalidate_account_cache(group)
    return {'ok': True, 'message': msg}


@router.post('/task-run/stop')
async def task_run_stop(user: dict = Depends(security.require_admin)) -> dict:
    stopped = await taskrun.stop()
    return {'ok': stopped, 'message': '已停止' if stopped else '当前没有正在执行的任务'}


@router.get('/task-claim-schedule')
def task_claim_schedule_get(user: dict = Depends(security.require_admin)) -> dict:
    """定时领奖配置（仅幂等领奖，不含点亮）。"""
    return taskrun.get_schedule()


@router.put('/task-claim-schedule')
def task_claim_schedule_put(
    body: dict = Body(...),
    user: dict = Depends(security.require_admin),
) -> dict:
    """保存定时领奖配置。"""
    try:
        return taskrun.set_schedule(body.get('enabled'), body.get('hours'))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get('/upstream/logs')
def upstream_logs(limit: int = 200, user: dict = Depends(security.current_user)) -> dict:
    """上游容器日志中与自动任务相关的行。读取历史输出时也要隐藏凭证。

    上游只在失败时打日志、成功大多静默（旅行与活跃上报除外，它们会记录
    积分与服务端判据）。结构化、可长期保留的记录见 /api/task-logs。
    """
    limit = max(1, min(int(limit), 2000))
    lines = wb2api.read_container_logs(limit=limit)
    keywords = ('checkin', 'keepalive', 'user-resource', 'travel', 'activity')
    interesting = [
        # 去掉 docker --timestamps 前缀（上游自己已带秒级时间，重复显示反而难读）
        redact_log_text(tasklog.strip_docker_ts(ln), 4096)
        for ln in lines
        if any(k in ln.lower() for k in keywords)
    ]
    return {'available': lines != [], 'lines': interesting, 'total': len(lines)}


def _probe_auth(filename: str, directory: Path) -> dict:
    auth = _auth_dict(_load(filename, directory), directory)
    # _load 也支持停用前后的备用文件名。给消费准入传实际路径，余额查询期间
    # 设置变化时可在发起对话前重新核对；该内部字段不会出现在接口响应中。
    path = directory / filename
    if not path.is_file():
        alternate = (filename.removesuffix('.disabled') if filename.endswith('.disabled')
                     else filename + '.disabled')
        path = directory / alternate
    if path.is_file():
        auth['_spend_path'] = path
    return auth


async def _probe_group_model(group: dict, auth: dict, model: str) -> dict:
    """同址组手动探测和网关共享等待。读到已有等待时不重复计时。"""
    if not auth.get('access_token') or not upstreamsvc.uses_local_group_pool(group):
        return await tencent.probe_model(auth, model)
    realm = routable_realm(auth)
    if realm and (wait := grouppool.local_model_busy_wait(group, realm, model)):
        return {'status': 'rate', 'code': '14003', 'reason': 'model_busy', 'retry_after': wait,
                'latency_ms': 0, 'message': f'模型繁忙，已跳过探测，请 {wait} 秒后再试。'}
    detail = await tencent.probe_model(auth, model)
    if realm and detail.get('reason') == 'model_busy' and (wait := detail.get('retry_after')):
        grouppool.note_local_model_busy(group, realm, model, wait)
    return detail


@router.post('/accounts/{filename}/test')
async def account_test(filename: str, upstream_id: int | None = Query(None),
                       user: dict = Depends(security.require_admin)) -> dict:
    group = _group(upstream_id)
    base_dir = _require_dir(group)
    # 单号与批量探测共用同一份认证解析，保留值、线路和所属版本必须与余额核验一致。
    auth = _probe_auth(filename, base_dir)
    if upstreamsvc.uses_local_group_pool(group):
        detail = await _probe_group_model(group, auth, tencent.DEFAULT_PROBE_MODEL)
        if detail.get('reason') == 'model_busy':
            return {'ok': False, **detail}
        ok, message = detail['status'] == 'ok', detail['message']
    else:
        ok, message = await tencent.probe_account(auth)
    if not ok and tencent.classify_probe_result(ok, message)[0] == spendguard.CODE:
        return {'ok': False, 'message': message, 'status': spendguard.CODE}
    if ok:
        # 测活成功 = 这个令牌能正常打到上游，「登录态被作废」不成立：清掉
        # 需重登标记，重登队列里点「ping 测试」后账号能立即离开队列（#546）。
        try:
            current = _auth_dict(_load(filename, base_dir), base_dir)
        except (HTTPException, OSError):
            return {'ok': False, 'message': '无法确认测活时的账号凭证，请刷新列表后重试'}
        if any(current[k] != auth[k] for k in ('uid', 'access_token')):
            return {'ok': False, 'message': '测活期间账号凭证已变更，请刷新列表后重试'}
        creditsvc.clear_session_dead(str(auth.get('uid') or ''), base_dir)
        _invalidate_account_cache(group)
    return {'ok': ok, 'message': message}


# 主动探测一次最多的账号 × 模型组合数与规模上限（issue #270）。
# 每条组合都是一次真实对话请求（max_tokens=1），上限既保护上游配额，也保证
# 这个同步接口能在浏览器超时前跑完（每账号内串行 + 600ms 间隔）。
_PROBE_COMBOS_MAX = 60
_PROBE_ACCOUNTS_MAX = 20
_PROBE_MODELS_MAX = 10
_PROBE_ACCOUNT_GAP_SECONDS = 0.6
_PROBE_CONCURRENCY = 4
_PROBE_REQUEST_TIMEOUT = 30
_MODEL_PROBE_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}


def _probe_model_name(raw: object) -> str:
    """规范化模型名：去掉 `cn:` / `global:` 前缀（issue #270 的合并展示）。"""
    name = str(raw or '').strip()
    for prefix in ('cn:', 'global:'):
        if name.lower().startswith(prefix):
            name = name[len(prefix):].strip()
            break
    return name


@router.post('/accounts/probe-models')
async def probe_models(body: dict = Body(...),
                       upstream_id: int | None = Query(None),
                       user: dict = Depends(security.require_admin)) -> dict:
    """账号 × 模型主动探测：一次性回答「这个号能不能用这个模型」（issue #270）。

    结果分类与上游错误口径一致：ok / rate（6004 模型限流）/ credit（402 或
    积分文案）/ credit_reserve（保留保护跳过）/ auth（401 / 12153）/
    no_model（11102，**不算错误**）/ error。

    限流保护：同一账号内串行、每条之间 600ms；不同账号最多 4 路并发；
    一次最多 60 条组合。看到 6004 也**不重试**（探测不能变成新的限流来源）。
    """
    group = _group(upstream_id)
    base_dir = _require_dir(group)
    raw_accounts = body.get('accounts')
    raw_models = body.get('models')
    if not isinstance(raw_accounts, list) or not isinstance(raw_models, list):
        raise HTTPException(status_code=400, detail='accounts / models 必须是数组')
    if not raw_accounts or not raw_models:
        raise HTTPException(status_code=400, detail='请至少选择一个账号与一个模型')
    if len(raw_accounts) > _PROBE_ACCOUNTS_MAX:
        raise HTTPException(status_code=400,
                            detail=f'一次最多探测 {_PROBE_ACCOUNTS_MAX} 个账号')
    models: list[str] = []
    for item in raw_models:
        name = _probe_model_name(item)
        if not name:
            continue
        if len(name) > 120:
            raise HTTPException(status_code=400, detail='模型名过长')
        if name not in models:
            models.append(name)
    if not models:
        raise HTTPException(status_code=400, detail='请至少选择一个模型')
    if len(models) > _PROBE_MODELS_MAX:
        raise HTTPException(status_code=400,
                            detail=f'一次最多探测 {_PROBE_MODELS_MAX} 个模型')
    if len(raw_accounts) * len(models) > _PROBE_COMBOS_MAX:
        raise HTTPException(
            status_code=400,
            detail=(f'一次最多 {_PROBE_COMBOS_MAX} 条组合'
                    f'（当前 {len(raw_accounts)} 个账号 × {len(models)} 个模型）；'
                    '请分批探测'),
        )

    # 批次可排队数分钟。先固定用户选中的分组和账号身份，后续每一条请求都
    # 重新读取保留值、线路和令牌，不能让旧快照在启用保护后继续消费。
    group_identity = (group.get('id'), group['base_url'], base_dir.resolve())

    def snapshot(filename: str, directory: Path) -> tuple[dict, dict]:
        auth = _probe_auth(filename, directory)
        return auth, {
            'uid': str(auth['uid'] or ''),
            'enterprise_id': str(auth['enterprise_id'] or ''),
            'realm': routable_realm(auth),
            'stored_realm': resolve_realm(auth['realm'], auth['domain']),
            # _load 允许在 .json 与 .json.disabled 之间回退。批次中途改名停用的
            # 账号要停止探测，即使回退后还能读出相同的 UID。
            'direct_file': auth.get('_spend_path') == directory / filename,
        }

    def current_auth(target: dict) -> dict | None:
        try:
            current = _group(upstream_id)
            directory = _require_dir(current)
            if (current.get('id'), current['base_url'], directory.resolve()) != group_identity:
                return None
            auth, identity = snapshot(target['file'], directory)
        except (HTTPException, OSError, ValueError):
            return None
        if not identity['uid'] or any(target[k] != v for k, v in identity.items()):
            return None
        return auth

    targets: list[dict] = []
    seen_files: set[str] = set()
    for item in raw_accounts:
        filename = str(item)
        if filename in seen_files:
            continue
        seen_files.add(filename)
        auth, identity = snapshot(filename, base_dir)
        targets.append({'file': filename, 'nickname': auth['nickname'], **identity})

    sem = asyncio.Semaphore(min(_PROBE_CONCURRENCY, len(targets)))
    results: list[dict] = []

    async def one(target: dict) -> None:
        lock = _MODEL_PROBE_LOCKS.setdefault((group['base_url'], target['uid']), asyncio.Lock())
        async with sem, lock:
            stopped = False
            for idx, model in enumerate(models):
                if idx and not stopped:
                    await asyncio.sleep(_PROBE_ACCOUNT_GAP_SECONDS)
                auth = None if stopped else await asyncio.to_thread(current_auth, target)
                if auth is None:
                    stopped = True
                    detail = {'status': 'error', 'code': 'account_changed', 'latency_ms': 0,
                              'message': '账号或分组已变更或不可读，已跳过探测，请刷新列表后重试'}
                else:
                    try:
                        detail = await asyncio.wait_for(
                            _probe_group_model(group, auth, model),
                            timeout=_PROBE_REQUEST_TIMEOUT,
                        )
                    except asyncio.TimeoutError:
                        detail = {'status': 'error', 'code': None,
                                  'message': f'探测超时（>{_PROBE_REQUEST_TIMEOUT}s）',
                                  'latency_ms': _PROBE_REQUEST_TIMEOUT * 1000}
                if detail.get('status') == 'ok':
                    if upstreamsvc.uses_local_group_pool(group):
                        recovered = grouppool.clear_local_missing_model(group, target['uid'], model)
                        recovery_code = 'ok' if recovered else 'rate'
                        recovery_message = '' if recovered else '已保留分组内的模型限流状态'
                    else:
                        recovered, recovery_message, recovery_code = await wb2api.clear_model_block(
                            target['uid'], model, base_url=group['base_url'],
                            api_key=group['api_key'])
                    if recovery_code == 'no_route':
                        # admin.enabled 默认 false：没有这条同步通道≠同步失败。
                        detail['gateway_sync_skipped'] = True
                    else:
                        detail['gateway_synced'] = recovered
                    if recovery_message:
                        detail['gateway_sync_message'] = recovery_message
                results.append({
                    'file': target['file'],
                    'uid': target['uid'],
                    'nickname': target['nickname'],
                    'realm': target['realm'],
                    'model': model,
                    **detail,
                })

    await asyncio.gather(*(one(t) for t in targets))

    order = {t['file']: i for i, t in enumerate(targets)}
    model_order = {m: i for i, m in enumerate(models)}
    results.sort(key=lambda r: (order.get(r['file'], 0), model_order.get(r['model'], 0)))
    summary = {k: 0 for k in ('ok', 'rate', 'credit', spendguard.CODE, 'auth', 'no_model', 'error')}
    for r in results:
        summary[r['status']] = summary.get(r['status'], 0) + 1
    return {'results': results, 'summary': summary, 'requests': len(results)}


async def _refresh_one_token(filename: str, base_dir: Path) -> dict:
    """刷新单个账号的 accessToken 并原子写回（**不含上游重载**）。

    单账号端点与「一键刷新令牌」批量端点共用这一份实现——协议本身、错误文案、
    原子写回的口径只有一处，两个入口对同一个失败不会给出不同说法。

    返回 `{'ok', 'message', 'nickname', 'uid', 'expires_at'}`；**不抛异常**：
    批量刷新时一个账号失败不该中断整批。
    """
    try:
        raw = _load(filename, base_dir)
    except (HTTPException, OSError) as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else '账号文件读取失败'
        return {'ok': False, 'message': str(detail), 'nickname': '',
                'uid': '', 'expires_at': None}
    payload = renew._account_payload(raw, base_dir)
    nickname = payload['nickname']
    uid = str(payload['uid'] or '')
    if routable_realm(raw) is None:
        return {'ok': False, 'message': '账号版本不可用，请检查上游版本设置', 'nickname': nickname,
                'uid': uid, 'expires_at': None}
    if not payload['access_token']:
        return {'ok': False, 'message': '该账号无有效 accessToken', 'nickname': nickname,
                'uid': uid, 'expires_at': None}
    if not str(payload['refresh_token'] or '').strip():
        return {'ok': False, 'message': '该账号没有 refreshToken —— 只能重新扫码或登录',
                'nickname': nickname, 'uid': uid, 'expires_at': None}

    # _load 允许沿用停用/启用前的文件名，写回也必须落到实际读到的文件。
    if not (base_dir / filename).exists():
        alternate = (filename.removesuffix('.disabled') if filename.endswith('.disabled')
                     else filename + '.disabled')
        if (base_dir / alternate).exists():
            filename = alternate
    ok, message, fields = await renew.refresh_and_save(filename, base_dir, payload)
    if not ok:
        return {'ok': False, 'message': message, 'nickname': nickname,
                'uid': uid, 'expires_at': None}

    return {'ok': True, 'message': message, 'nickname': nickname,
            'uid': uid, 'expires_at': fields.get('expires_at')}


def _refresh_reload_tail(group: dict, reloaded: bool, reload_error: str) -> str:
    """重载结果 → 追在成功文案后面的那句话（单账号 / 批量共用）。"""
    if upstreamsvc.uses_local_group_pool(group):
        return '，本地分组将在下次请求时读取新凭证'
    if reloaded:
        return '，上游已重载生效'
    if group['is_default'] or str(group.get('container') or '').strip():
        return f'；上游重载失败：{reload_error}，请在宿主机重启上游容器'
    # 分组没登记容器名：不猜也不冒报错——上游的 auths 热加载会自己收录
    return f'；{reload_error}；新凭证将由该分组的上游热加载（约 5 秒）自动收录'


@router.post('/accounts/{filename}/refresh')
async def account_refresh(filename: str, upstream_id: int | None = Query(None),
                          user: dict = Depends(security.require_admin)) -> dict:
    """刷新该账号的 accessToken（issue #40）。

    **这里真的去续期了**。此前这个端点只是 `reload.restart_now()`——触发一次
    上游容器重载，而重载既不会刷新 token、也不会改变任何凭证。用户以为按钮会
    续期、实际什么也没发生（issue #40 报的正是这个），属于**承诺与行为不符**。

    上游没有对外暴露刷新接口（其路由表见 `tencent.refresh_token` 的说明），
    刷新只发生在它自己的保活排程与选号路径里。所以这里直接实现协议本身。

    流程：读账号 → 调腾讯刷新接口 → **原子写回**新 token（保留 device_token
    等未知字段）→ 触发一次上游重载让新凭证立刻生效（不重载的话上游要等
    auths 热加载轮询，旧上游甚至要等重启）。批量版见 `refresh_all_tokens`。
    """
    group = _group(upstream_id)
    base_dir = _require_dir(group)
    result = await _refresh_one_token(filename, base_dir)
    if not result['ok']:
        return {'ok': False, 'message': result['message']}

    # restart_now() 返回 (ok, message) 二元组，必须解包：直接当布尔用会因为
    # 非空元组恒为真，从而在重载失败时仍报「已重载生效」（且 reload_triggered
    # 会变成数组、与前端声明的 boolean 不符）。
    reloaded, reload_error = False, ''
    if not upstreamsvc.uses_local_group_pool(group):
        reloaded, reload_error = await reload.restart_now(upstream=_reload_target(group))
    # 令牌已换发：列表里的有效期 / 签发时间都变了，缓存立刻作废。
    _invalidate_account_cache(group)
    return {
        'ok': True,
        'message': result['message'] + _refresh_reload_tail(group, reloaded, reload_error),
        'reload_triggered': reloaded,
        'expires_at': result.get('expires_at'),
    }


def _refresh_semaphore() -> asyncio.Semaphore:
    """限制刷新并发数：太高容易触发腾讯风控，太低又会拖到前端超时。"""
    return asyncio.Semaphore(config.REFRESH_CONCURRENCY)


@router.post('/accounts/refresh-tokens')
async def refresh_all_tokens(upstream_id: int | None = Query(None),
                             user: dict = Depends(security.require_admin)) -> dict:
    """一键刷新**所有**账号的 accessToken（issue #40 的批量版）。

    单个账号的「刷新 Token」已经在真续期（见 `account_refresh`），但账号一多就得
    逐个点。这里用同一份实现并发跑一遍，最后**只重载一次上游**——若照着单账号
    端点每个号各重载一次，14 个号会把上游重启 14 遍，既慢又会打断在途请求。

    并发上限见 `WB_REFRESH_CONCURRENCY`（默认 3，与签到同口径）：刷新要过腾讯的
    风控接口，并发太高可能被当成异常来源。返回逐条结果，好让界面说清是「全部
    续期成功」还是「哪几个 refreshToken 已失效、需要重新扫码」。
    """
    group = _group(upstream_id)
    base_dir = _require_dir(group)
    accounts, skipped = await _routable_batch(group, wb2api.list_auth_accounts(base_dir))
    sem = _refresh_semaphore()

    async def one(acc: dict) -> dict:
        filename = acc['file']
        async with sem:
            r = await _refresh_one_token(filename, base_dir)
        return {
            'file': filename,
            'nickname': r['nickname'] or str(acc.get('nickname') or ''),
            'uid': r['uid'] or str(acc.get('uid') or ''),
            'ok': r['ok'],
            'message': r['message'],
        }

    results = await asyncio.gather(*(one(a) for a in accounts)) if accounts else []
    succeeded = sum(1 for r in results if r['ok'])
    failed = [f"{r['nickname'] or r['uid'][:12]}: {r['message']}"
              for r in results if not r['ok']]

    # 一个都没成功就不重载：重载既不续期，也治不了 refreshToken 失效。
    reloaded, reload_error = False, ''
    reload_required = not upstreamsvc.uses_local_group_pool(group)
    if succeeded > 0:
        if reload_required:
            reloaded, reload_error = await reload.restart_now(upstream=_reload_target(group))
        # 有账号换发了令牌：列表缓存作废（issue #444）。
        _invalidate_account_cache(group)

    return {
        'total': len(results),
        'skipped': skipped,
        'succeeded': succeeded,
        'failed': failed,
        'results': results,
        'reload_required': reload_required,
        'reload_triggered': reloaded,
        'reload_error': '' if (not succeeded or reloaded) else reload_error,
    }


# ── 令牌刷新计划（计划任务：每 N 天全量刷一次）────────────────────
#
# 与上面「一键刷新」的区别：那个是**手动**点一次；这三个是把它做成**定时**任务。
# 调度实现与配置存在 services/renew.py（进程内巡检，与自动续期同一套刷新逻辑），
# 这里只做读写配置与「立即执行一次」。


@router.get('/accounts/refresh-plan')
def get_refresh_plan(user: dict = Depends(security.current_user)) -> dict:
    """令牌刷新计划：开关 + 间隔天数 + 执行整点 + 上次/下次执行时刻。

    只读，任何已登录用户可看（只读账号也能知道计划开着没）——改计划要管理员。
    """
    plan = renew.get_plan()
    return {**plan, 'next_run': renew.plan_next_run(plan)}


@router.put('/accounts/refresh-plan')
def save_refresh_plan(body: dict,
                      user: dict = Depends(security.require_admin)) -> dict:
    """保存计划（校验失败 400）。改的是调度意图，限管理员。"""
    try:
        plan = renew.set_plan(body.get('enabled'), body.get('interval_days'),
                              body.get('hour'))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    security.audit(user, 'update_refresh_plan', '',
                   f"enabled={plan['enabled']} interval={plan['interval_days']}d "
                   f"hour={plan['hour']}")
    return {**plan, 'next_run': renew.plan_next_run(plan)}


@router.post('/accounts/refresh-plan/run')
async def run_refresh_plan_now(user: dict = Depends(security.require_admin)) -> dict:
    """立即执行一次全量刷新（不等下一个整点），并把它算作本轮。

    与上面「一键刷新令牌」的共同点：都真续期。区别：那个并发、末尾重载一次上游；
    这里串行（与后台巡检同一套，防腾讯风控），**不重载上游**——写回的凭证由上游
    的 auths 热加载自行收录。执行后重置计划计时，避免刚手动跑完到点又跑一次。
    """
    stats = await renew.refresh_all(force=True)
    renew.mark_plan_ran()
    # 全量刷新会遍历**所有分组**的账号，缓存整表清空（issue #444）。
    accountcache.clear()
    plan = renew.get_plan()
    return {**stats, 'last_run': plan['last_run'],
            'next_run': renew.plan_next_run(plan)}


# ── 每日任务计划（签到 / 领取补偿 / 领奖 / 做任务）──────────────
# 与上面「令牌刷新计划」并列的第二类计划任务：到点自动跑管理端的几个「一键」
# 动作。安全等级不同（full 会伪造活跃上报），所以有写风险的那个默认关闭、由用户
# 显式开；领取补偿是幂等的「有则领」（见该任务的说明），默认开启。


@router.post('/accounts/claim-compensation')
async def claim_compensation_all(upstream_id: int | None = Query(None),
                                 user: dict = Depends(security.require_admin)) -> dict:
    """对所有账号领一次「活动补偿」（有则领，没有就跳过）。

    **为什么管理端要自己再做一遍**：上游调度器的活跃上报里本来就会调同一个接口
    （`ClaimCompensation`），但它挂在「活跃上报」这个开关下 —— 关掉活跃上报、或
    上游版本较旧，就领不到了。而这类补偿是**有时限**的（公告写着截止日期），
    漏了就真的没了，所以管理端自己也要有一条不依赖上游开关的路。

    每号先查一次状态。确认已领取直接跳过，状态异常或查询被拒绝时停止，避免重复写入。
    """
    return await _compensation_batch(upstream_id)


async def _compensation_batch(upstream_id: int | None, *, scheduled: dict | None = None,
                              current: Callable[[], bool] | None = None) -> dict:
    base_dir = _require_dir(_group(upstream_id))
    accounts = [scheduled] if scheduled is not None else wb2api.list_auth_accounts(base_dir)
    sem = _checkin_semaphore()

    async def one(acc: dict) -> dict:
        filename = acc['file']
        uid = acc.get('uid', '')
        nickname = acc.get('nickname', '')
        # 账号级「不参与定时任务」（issue #437）：批量领取补偿同样跳过。
        if acc.get('skip_tasks'):
            return {'nickname': nickname, 'status': 'skipped', 'credit': 0,
                    'message': '已设置不参与定时任务，已跳过'}
        if acc.get('disabled_by_panel') or acc.get('realm_unavailable') or acc.get('invalid_reason'):
            return {'nickname': nickname, 'status': 'skipped', 'credit': 0, 'message': '账号不可用，已跳过'}
        try:
            raw = wb2api.read_account_file(filename, base_dir)
            self_auth = _auth_dict(raw, base_dir)
        except (OSError, ValueError, TypeError):
            return {'nickname': nickname, 'status': 'failed', 'credit': 0,
                    'message': '读取账号文件失败，请检查文件或刷新列表'}
        if not self_auth['access_token']:
            return {'nickname': nickname, 'status': 'failed', 'credit': 0,
                    'message': '无有效 accessToken'}
        if (raw.get('skip_tasks') is True or (uid and str(self_auth['uid']) != str(uid))
                or (acc.get('realm') and acc['realm'] != stored_realm(raw))):
            return {'nickname': nickname, 'status': 'skipped', 'credit': 0, 'message': '账号状态已变更，已跳过'}
        realm = routable_realm(raw)
        if not realm or not supports_compensation(realm):
            return {'nickname': nickname, 'status': 'skipped', 'credit': 0,
                    'message': '国际版无此活动，已跳过'}
        async with sem:
            if current is not None and not current():
                return {'nickname': nickname, 'status': 'skipped', 'credit': 0, 'message': '计划或账号已变更，已跳过'}
            ok, data, _msg = await tencent.compensation_status(self_auth, realm)
            if not ok:
                return {'nickname': nickname, 'status': 'failed', 'credit': 0,
                        'message': '补偿状态查询失败，已停止领取'}
            if tencent.compensation_already_claimed(data):
                return {'nickname': nickname, 'status': 'already', 'credit': 0,
                        'message': '这个补偿已经领过了'}
            if data.get('claimed') is not False:
                return {'nickname': nickname, 'status': 'skipped', 'credit': 0,
                        'message': '无法确认补偿状态，已跳过'}
            try:
                latest = wb2api.read_account_file(filename, base_dir)
            except (OSError, ValueError):
                latest = None
            if latest != raw or routable_realm(raw) != realm or (current is not None and not current()):
                return {'nickname': nickname, 'status': 'skipped', 'credit': 0, 'message': '账号状态已变更，已跳过'}
            status, credit, message = await tencent.claim_compensation(self_auth, realm)
        return {'nickname': nickname, 'status': status, 'credit': credit, 'message': message}

    if scheduled is not None:
        return await one(scheduled)
    results = await taskpacing.run_accounts(
        'compensation', accounts, one,
        needs_request=lambda a: (supports_compensation(stored_realm(a))
                                 and not a.get('skip_tasks')
                                 and not a.get('invalid_reason')),
    )
    # 分母只算**真的发了请求**的账号：already / skipped 既不是成功也不是失败，
    # 算进 total 会让界面显示成「5/6 成功」，用户以为有个号没领到（与签到同口径）。
    tried = [r for r in results if r['status'] in ('claimed', 'nothing', 'failed')]
    claimed = [r for r in results if r['status'] == 'claimed']
    failed = [r for r in results if r['status'] == 'failed']
    return {
        'ok': not failed,
        'total': len(tried),
        'claimed': len(claimed),
        'credit': sum(r.get('credit') or 0 for r in claimed),
        'already': len([r for r in results if r['status'] == 'already']),
        'skipped': len([r for r in results if r['status'] == 'skipped']),
        'nothing': len([r for r in results if r['status'] == 'nothing']),
        'failed': len(failed),
        'results': results,
    }


@router.get('/accounts/credit-queue')
def credit_queue_status(user: dict = Depends(security.current_user)) -> dict:
    return creditqueue.status()


@router.put('/accounts/credit-queue')
async def save_credit_queue(body: dict, user: dict = Depends(security.require_admin)) -> dict:
    try:
        creditqueue.set_plan(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except creditqueue.QueueConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    security.audit(user, 'update_credit_queue', '',
                   f"enabled={body['enabled']} slots={body['slots']} threshold={body['threshold']} "
                   f"interval_minutes={body['interval_minutes']}")
    return creditqueue.status()


def _start_credit_queue(user: dict, restore: bool) -> dict:
    try:
        creditqueue.start_round(restore=restore)
    except creditqueue.QueueConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    security.audit(user, 'restore_credit_queue' if restore else 'run_credit_queue', '')
    return creditqueue.status()


@router.post('/accounts/credit-queue/run', status_code=202)
async def run_credit_queue(user: dict = Depends(security.require_admin)) -> dict:
    return _start_credit_queue(user, False)


@router.post('/accounts/credit-queue/restore', status_code=202)
async def restore_credit_queue(user: dict = Depends(security.require_admin)) -> dict:
    return _start_credit_queue(user, True)


@router.get('/accounts/daily-plan')
def get_daily_plan(user: dict = Depends(security.current_user)) -> dict:
    """每日任务计划：每个任务的开关 + 执行整点 + 本小时是否已跑。

    只读，任何已登录用户可看；改计划要管理员。
    """
    return dailyplan.get_plan()


@router.put('/accounts/daily-plan')
def save_daily_plan(body: dict,
                    user: dict = Depends(security.require_admin)) -> dict:
    """保存每日任务计划（校验失败 400）。跑的是**无人值守的写操作**，限管理员。"""
    try:
        plan = dailyplan.set_plan(body)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    security.audit(user, 'update_daily_plan', '',
                   '; '.join(f"{t}={plan[t]['enabled']}@{plan[t]['hour']}h"
                             for t in ('checkin', 'compensation', 'claim', 'full')))
    return plan


def _task_scheduler_status() -> dict:
    """上游调度器与面板每日计划的重叠状态（issue #375）。"""
    plan = dailyplan.get_plan()
    try:
        cfg = wb2api.load_upstream_config()
        available = cfg.get('available') is not False
        sched = cfg.get('schedule') if isinstance(cfg.get('schedule'), dict) else {}
    except Exception:  # noqa: BLE001 —— 配置读不到就按「不可用」展示，不阻断面板
        available, sched = False, {}
    upstream = {
        'available': bool(available),
        'checkin': bool(sched.get('checkin_enabled', True)),
        'activity': bool(sched.get('activity_enabled', True)),
    }
    panel = {t: bool(plan[t]['enabled']) for t in dailyplan.TASKS}
    conflicts: list[str] = []
    if panel['checkin'] and upstream['checkin']:
        conflicts.append('checkin')
    # 「领取补偿」不再算冲突：上游 activity 内部会领补偿，但面板 compensation
    # 是幂等兜底；为了消掉这点重复去关 activity 会连带停掉国际版每日 30 积分
    # 与国内版成长奖励（issue #513）。冲突只保留真正重复的签到。
    return {'upstream': upstream, 'panel': panel, 'conflicts': conflicts}


def _set_upstream_overlap(enabled: bool) -> bool:
    """只切换上游的 `checkin_enabled`；返回是否真的改了配置。

    **绝不能一起关 `activity_enabled`**（issue #513）：面板的 compensation 只领
    活动补偿，不包含活跃上报（`/v2/report`）与成长奖励（连登兑换 / 抽奖 / 礼包）。
    国际版同样支持签到与活跃上报，两者都会带来每日积分；关掉活跃上报会损失
    这部分积分与成长奖励，是净损失。

    只在状态不一致时写文件 + 触发重载：点「只保留上游」时上游通常本来就开着，
    没必要为一次无变化的保存重启容器（会打断正在跑的请求）。
    """
    cfg = wb2api.load_upstream_config()
    if cfg.get('available') is False:
        raise HTTPException(status_code=409, detail=str(cfg.get('error') or '上游配置不可用'))
    sched = cfg.get('schedule') if isinstance(cfg.get('schedule'), dict) else {}
    key = 'checkin_enabled'
    if bool(sched.get(key, True)) == enabled:
        return False
    wb2api.save_upstream_config({'schedule': {key: enabled}})
    return True


@router.get('/accounts/task-scheduler')
def get_task_scheduler(user: dict = Depends(security.current_user)) -> dict:
    """两套调度的重叠状态；账号页据此提示「谁在跑」（issue #375）。"""
    return _task_scheduler_status()


@router.put('/accounts/task-scheduler')
async def keep_task_scheduler(body: dict, user: dict = Depends(security.require_admin)) -> dict:
    """只保留一套调度（issue #375）。

    - `upstream`：关闭面板的签到 / 领取补偿；领奖与做任务仍留在面板（上游没有）。
    - `panel`：开启面板的签到 / 领取补偿，并关闭上游的**签到**；活跃上报不在此列
      （面板没有等价任务，关掉会损失国际版每日积分与国内版成长奖励，issue #513）。
      会写上游 config 并触发热重载；改完需等容器重启生效。
    """
    keep = str((body or {}).get('keep') or '').strip()
    if keep not in ('upstream', 'panel'):
        raise HTTPException(status_code=400, detail="keep 只能是 upstream 或 panel")
    if keep == 'upstream':
        # 若之前选过「只保留面板」，上游的签到被关掉了；切回上游要重新打开。
        # 活跃上报不由这里管理，保持用户在上游设置里的选择。
        try:
            changed = _set_upstream_overlap(True)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        plan = dailyplan.set_overlap_enabled(False)
        reloaded = reload.request_restart() if changed else None
        security.audit(user, 'keep_task_scheduler', 'upstream',
                       '关闭面板签到/领取补偿，恢复上游 checkin')
        result = {'plan': plan, 'scheduler': _task_scheduler_status(),
                  'reload_scheduled': None if not changed else bool(reloaded)}
        if changed and not reloaded:
            result['reload_hint'] = ('配置已写入，但当前环境无法自动重启上游容器；'
                                     '请手动重启后生效')
        return result

    # panel：先确认上游配置可写，避免「面板开了、上游没关」的半套状态。
    try:
        changed = _set_upstream_overlap(False)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    plan = dailyplan.set_overlap_enabled(True)
    reloaded = reload.request_restart() if changed else None
    security.audit(user, 'keep_task_scheduler', 'panel',
                   '关闭上游 checkin，改由面板签到/领取补偿；活跃上报保持不变')
    result = {'plan': plan, 'scheduler': _task_scheduler_status(),
              'reload_scheduled': None if not changed else bool(reloaded)}
    if changed and not reloaded:
        result['reload_hint'] = ('配置已写入，但当前环境无法自动重启上游容器；'
                                 '请手动重启后生效')
    return result


@router.post('/accounts/daily-plan/run')
async def run_daily_task_now(body: dict = Body(...),
                             user: dict = Depends(security.require_admin)) -> dict:
    """立即执行一次某个每日任务（不等定时）。

    body 形如 `{"task": "checkin" | "compensation" | "claim" | "full"}`。用 **body 而不是 query**
    传参：写端点的 query 参数要登记进 `test_request_binding.ALLOWED_QUERY_POSTS`，
    body 不需要。

    执行后把这个任务标记为「本小时已跑」——与「令牌刷新计划」的「立即执行」同一
    口径，避免刚手动跑完到点又跑一次。
    """
    task = str((body or {}).get('task') or '').strip()
    if task not in dailyplan.TASKS:
        # 允许清单只此一份（dailyplan.TASKS）：这里再抄一遍就会在加任务时漏掉，
        # 而漏掉的症状是「计划里能开、手动执行按钮报 400」。
        raise HTTPException(status_code=400,
                            detail='task 只能是 ' + ' / '.join(dailyplan.TASKS))
    # 与 /task-run 相同。保存过计划也不能代替本次手动执行的确认。
    if task == 'full' and body.get('confirm') is not True:
        raise HTTPException(status_code=400, detail='请先确认执行完整任务，这可能影响账号状态')
    with dailyplan.manual_slot(task) as reserved:
        if not reserved:
            raise HTTPException(status_code=409, detail='该任务已在排队或执行中，请等待本轮完成')
        ok, message = await dailyplan.run_task(task)
        plan = dailyplan.mark_ran(task)
    # 任务可能覆盖多个分组（签到 / 领取 / 点亮），整体清缓存最稳（issue #444）。
    accountcache.clear()
    return {'ok': ok, 'message': message, 'task': task, 'plan': plan}


def _parse_bool_opt(body: dict | None, key: str, default: bool) -> bool:
    if not isinstance(body, dict) or key not in body or body[key] is None:
        return default
    raw = body[key]
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in ('1', 'true', 'yes', 'on')


def _validate_optional_region(body: dict | None) -> str | None:
    if not isinstance(body, dict):
        return None
    raw = str(body.get('region') or '').strip().upper()
    if not raw:
        return None
    valid = {c for c, _ in tencent.INTERNATIONAL_REGIONS}
    if raw not in valid:
        raise HTTPException(
            status_code=400,
            detail=f'不支持的地区代码 {raw!r}（可选：{"、".join(sorted(valid))}）',
        )
    return raw


@router.post('/accounts/auto-init')
async def accounts_auto_init(
    upstream_id: int | None = Query(None),
    body: dict | None = Body(None),
    user: dict = Depends(security.require_admin),
) -> dict:
    """批量初始化国际版账号（地区检测/提交 → 注册激活 → 领取 trial → 合并清 14017 冷却）。

    可选 body：`{"region": "SG", "only_14017": false, "auto_detect": true, "clear_cooling": true}`。
    不传 `region` 且 `auto_detect=true` 时按每个账号实测归属地区自动初始化（仅放行白名单）。
    """
    group = _group(upstream_id)
    base_dir = _require_dir(group)
    region = _validate_optional_region(body)
    only_14017 = _parse_bool_opt(body, 'only_14017', False)
    if only_14017 and not group.get('is_default'):
        raise HTTPException(
            status_code=409,
            detail='该分组暂不支持按 14017 冷却筛选（缺少该实例的 state.json 路径）',
        )
    auto_detect = _parse_bool_opt(body, 'auto_detect', True)
    clear_cooling = _parse_bool_opt(body, 'clear_cooling', True)
    result = await globalinit.init_accounts(
        base_dir,
        region=region,
        auto_detect=auto_detect,
        only_14017=only_14017,
        is_default_group=bool(group.get('is_default')),
        clear_14017_cooling=clear_cooling,
    )
    security.audit(
        user, 'accounts.auto_init', group['name'],
        f"total={result['total']} ok={result['succeeded']} "
        f"activated={result['activated']} cooling_cleared={result['cooling_cleared']}",
    )
    if result['succeeded'] > 0 or result['cooling_cleared'] > 0:
        _invalidate_account_cache(group)
    return result


@router.post('/accounts/{filename}/init')
async def account_init(
    filename: str,
    upstream_id: int | None = Query(None),
    body: dict | None = Body(None),
    user: dict = Depends(security.require_admin),
) -> dict:
    """初始化单个国际版账号（地区检测/提交 → 注册激活 → 领取 trial → 清理 14017 冷却）。

    可选 body：`{"region": "SG", "auto_detect": true, "clear_cooling": true}`。
    """
    group = _group(upstream_id)
    base_dir = _require_dir(group)
    raw = _load(filename, base_dir)
    region = _validate_optional_region(body)
    auto_detect = _parse_bool_opt(body, 'auto_detect', True)
    clear_cooling = _parse_bool_opt(body, 'clear_cooling', True)
    auth = globalinit.auth_dict_from_raw(
        raw, base_dir, is_default_group=bool(group.get('is_default')))
    auth['_credit_file'] = filename
    result = await globalinit.init_account(
        auth,
        region=region,
        auto_detect=auto_detect,
        clear_14017_cooling=clear_cooling,
        is_default_group=bool(group.get('is_default')),
    )
    security.audit(
        user, 'accounts.init', filename,
        f"ok={result['ok']} region={result.get('region') or '-'} "
        f"activated={result.get('activated')} cooling_cleared={result.get('cooling_cleared')}",
    )
    if result.get('ok') and (result.get('activated') or result.get('cooling_cleared')):
        _invalidate_account_cache(group)
    return {'file': filename, **result}


@router.post('/accounts/{filename}/clear-cooling')
async def account_clear_cooling(
    filename: str,
    upstream_id: int | None = Query(None),
    user: dict = Depends(security.require_admin),
) -> dict:
    """强制退出账号级冷却、熔断/降权和模型级限流状态。

    上游没有提供清除运行态冷却的管理接口，而 state.json 每 5 秒会被内存
    Flush 覆盖。因此这个动作必须：停上游 → 原子修改目标账号 → 启上游 →
    验证实时状态。只改目标 uid，不碰凭证、积分、禁用位或其它账号。
    """
    group = _group(upstream_id)
    if not group['is_default']:
        # 清冷却要「停上游 → 改 state.json → 启上游」。分组的登记信息里没有
        # state.json 的路径（只有地址 / 密钥 / 账号目录），去改默认实例的
        # state.json 是**改错对象**——那种「成功」比失败更危险。明确拒绝。
        raise HTTPException(
            status_code=409,
            detail=('该分组暂不支持从面板清除冷却（需要该实例的 state.json 路径）；'
                    '可等它自然冷却，或在宿主机上重启该分组的上游实例'),
        )
    try:
        raw = wb2api.read_account_file_any(filename)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail='账号文件不存在') from exc
    uid = str((raw.get('account') or {}).get('uid') or '').strip()
    if not uid:
        raise HTTPException(status_code=400, detail='该账号文件缺少 uid，无法定位上游状态')

    async with creditqueue.manual_change(group):
        ok, message, detail = await wb2api.force_clear_account_cooling(uid)
    if ok:
        # 冷却 / 限流状态变了：列表缓存作废，否则界面还显示「冷却中」（issue #444）。
        _invalidate_account_cache(group)
    return {'ok': ok, 'message': message, **(detail or {})}


@router.post('/accounts/{filename}/force-cooling')
async def account_force_cooling(
    filename: str,
    body: dict = Body(...),
    upstream_id: int | None = Query(None),
    user: dict = Depends(security.require_admin),
) -> dict:
    """强制设定账号级冷却时间（保留排程任务执行）。

    参数：
      duration_seconds: int，正整数，冷却时长（秒）
      until: str 可选，ISO 8601 / RFC 3339 字符串（若提供则优先于 duration_seconds）
      reason: str 可选，冷却原因（缺省为「手动设置冷却」）
    """
    group = _group(upstream_id)
    if not group['is_default']:
        raise HTTPException(
            status_code=409,
            detail=('该分组暂不支持从面板设置冷却（需要该实例的 state.json 路径）；'
                    '可等它自然冷却，或在宿主机上维护该分组的实例'),
        )
    try:
        raw = wb2api.read_account_file_any(filename)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail='账号文件不存在') from exc
    uid = str((raw.get('account') or {}).get('uid') or '').strip()
    if not uid:
        raise HTTPException(status_code=400, detail='该账号文件缺少 uid，无法定位上游状态')

    duration_seconds = body.get('duration_seconds') if isinstance(body, dict) else None
    until_str = str(body.get('until') or '').strip() if isinstance(body, dict) else ''
    is_permanent = bool(body.get('permanent')) or until_str.lower() in ('permanent', 'forever')
    reason = (str(body.get('reason') or '').strip() if isinstance(body, dict) else '')

    target_dt: datetime.datetime | None = None
    if is_permanent:
        target_dt = datetime.datetime(2099, 12, 31, 23, 59, 59, tzinfo=datetime.timezone.utc)
        reason = reason or '手动永久冷却'
    elif until_str:
        try:
            parsed = datetime.datetime.fromisoformat(until_str.replace('Z', '+00:00'))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=datetime.timezone.utc)
            target_dt = parsed
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f'无效的截止时间格式（需要 ISO 8601 / RFC 3339）：{exc}') from exc
        reason = reason or '手动设置冷却'
    elif duration_seconds is not None:
        try:
            sec = int(duration_seconds)
            if sec <= 0:
                raise ValueError()
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail='冷却时长必须为正整数（秒）') from exc
        target_dt = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=sec)
        reason = reason or '手动设置冷却'
    else:
        raise HTTPException(status_code=400, detail='请提供 duration_seconds、until 或 permanent 参数')

    now = datetime.datetime.now(datetime.timezone.utc)
    if target_dt <= now:
        raise HTTPException(status_code=400, detail='冷却截止时间必须在未来')

    # 回写与回显统一按 **UTC** 格式化（`astimezone()` 跟随面板所在时区）：
    # 「永久」用的 2099-12-31T23:59:59Z 在东八区会被写成 2100-01-01T07:59:59+08:00 ——
    # 同一瞬间，但年份跳到 2100 会让人以为"永久"被算错了，接口返回值也随部署时区变。
    # （贡献者的环境是 UTC，所以在 +08 才暴露；那条断言 '2099' 也只在 UTC 下绿。）
    until_formatted = target_dt.astimezone(datetime.timezone.utc).isoformat()
    async with creditqueue.manual_change(group):
        ok, message, detail = await wb2api.force_set_account_cooling(uid, until_formatted, reason)
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    creditqueue.note_manual_change(group, uid, True)
    # 冷却状态变了：列表缓存作废（issue #444）。
    _invalidate_account_cache(group)
    return {'ok': ok, 'message': message, 'until': until_formatted, **(detail or {})}


@router.put('/accounts/{filename}/note')
async def account_set_note(
    filename: str,
    body: dict = Body(...),
    upstream_id: int | None = Query(None),
    user: dict = Depends(security.require_admin),
) -> dict:
    """给账号写一句备注（issue #67）——比如「张叔叔」「备用号」「给小李用的」。

    为什么需要：用手机号邀请注册的账号，昵称往往认不出是谁，删号时不知道该删哪个。

    存法见 `db.account_notes` 的注释：**按 uid** 存在本端库里（不写进上游的账号
    文件——那是上游按自己 schema 读写的文件，塞自定义字段会被它覆盖或超出 schema）。
    uid 是账号的稳定标识，所以临时停用（改文件名）不会让备注丢。

    空串 = 删除备注（不留空行）。
    """
    group = _group(upstream_id)
    try:
        raw = wb2api.read_account_file_any(filename, _require_dir(group))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail='账号文件不存在') from exc
    uid = str((raw.get('account') or {}).get('uid') or '').strip()
    if not uid:
        raise HTTPException(status_code=400, detail='该账号文件缺少 uid，无法保存备注')

    # 先把**所有空白收起成单个空格**（审查补）：备注在列表里是单行展示 + 悬停看
    # 全文，粘进来的多行文本（或中间一串空格）会让它看起来像坏数据；顺带把
    # 「只有换行/空格」的输入归成空串 = 清除。
    #
    # 截断而不是拒绝：备注是给人看的短文本，粘多了不该报错丢掉整句。
    # 上限取 100 字符（界面上也是这个 maxLength），够写清是谁/做什么用。
    note = ' '.join(str(body.get('note') or '').split())[:100]
    if note:
        db.set_account_note(uid, note)
    else:
        db.delete_account_note(uid)
    # 备注随列表一起下发，改了就要让缓存作废（issue #444）。
    _invalidate_account_cache(group)
    return {'ok': True, 'uid': uid, 'note': note}


def _delete_account_file(filename: str, base_dir: Path) -> str:
    with _account_file_operation():
        uid = wb2api.delete_auth_account_uid(filename, base_dir)
    if uid is None:
        raise HTTPException(status_code=404, detail='账号文件不存在')
    if uid:
        creditsvc.forget(uid, base_dir)
    return uid


@router.delete('/accounts/{filename}')
async def account_delete(filename: str, upstream_id: int | None = Query(None),
                         user: dict = Depends(security.require_session_admin)) -> dict:
    group = _group(upstream_id)
    base_dir = _require_dir(group)
    _delete_account_file(filename, base_dir)
    _invalidate_account_cache(group)
    reload.request_restart(upstream=_reload_target(group))
    return {'success': True}


@router.post('/accounts/{filename}/move')
async def account_move(
    filename: str,
    body: dict = Body(...),
    upstream_id: int | None = Query(None),
    user: dict = Depends(security.require_session_admin),
) -> dict:
    """把一个账号**转移**到另一个分组（「默认分组的账号移进各组」的核心动作）。

    语义与边界：
      · 源分组 = upstream_id（缺省默认分组）；目标 = body['to_upstream_id']；
      · 移动的是**账号文件本身**（含 `.json.disabled` 形态），凭证一个字节不改；
      · 目标已有同名文件时拒绝（409）——覆盖等于丢掉目标那份凭据；
      · 两侧都必须是登记过本地账号目录的分组（否则明确 409，绝不猜路径）。
    生效方式：文件落到目标目录后，目标上游的 auths 热加载（约 5 秒）会收录
    它；这里走 request_reload_or_restart——新上游不必等，旧版本回退重启。
    """
    src = _group(upstream_id)
    to_raw = body.get('to_upstream_id')
    if 'to_upstream_id' not in body or to_raw is None:
        raise HTTPException(
            status_code=400,
            detail='to_upstream_id 必填（要移动到哪个分组；0 = 默认分组）',
        )
    try:
        # 0 是**显式**的「默认分组」写法；「没填」（None / 键缺失）必须报错 ——
        # 两者语义不同，把「没填」当默认池会把账号悄悄移错组。
        to_id = None if to_raw in (0, '0') else int(to_raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail='to_upstream_id 必须是分组 id') from None
    dst = _group(to_id)
    same = (src.get('id') is None and dst.get('id') is None) or (
        src.get('id') is not None and src.get('id') == dst.get('id'))
    if same:
        raise HTTPException(status_code=400, detail='源分组与目标分组相同，无需移动')
    src_dir = _require_dir(src)
    dst_dir = _require_dir(dst)

    with _account_file_operation():
        moved_name, moved = wb2api.move_auth_account(filename, src_dir, dst_dir)
    uid = str((moved.get('account') or {}).get('uid') or moved.get('uid') or '')
    if uid:
        creditsvc.move_session(uid, src_dir, dst_dir, _auth_dict(moved, dst_dir))
    db.move_account_added(uid, src_dir, dst_dir)
    # 源分组少一个、目标分组多一个：两份列表缓存都要作废（issue #444）。
    _invalidate_account_cache(src)
    _invalidate_account_cache(dst)
    reload.request_reload_or_restart(uid, upstream=_reload_target(dst))
    return {
        'ok': True,
        'file': moved_name,
        'uid': uid,
        'from': {'id': src['id'], 'name': src['name']},
        'to': {'id': dst['id'], 'name': dst['name']},
    }


@router.post('/restart')
async def restart(upstream_id: int | None = Query(None),
                  user: dict = Depends(security.require_session_admin)) -> dict:
    group = _group(upstream_id)
    ok, message = await reload.restart_now(upstream=_reload_target(group))
    if ok:
        # 重启后池状态会重建（加载失败的账号、冷却、在途等全是新的）。
        _invalidate_account_cache(group)
    return {'ok': ok, 'message': message}


def _fallback_why(bit_code: str, disabled: bool, group: dict | None = None) -> str:
    """回退到改名方式时，把「为什么没走状态位」说到可操作（issue #45 追问）。

    `no_route` 有两种成因，界面上必须分得开：

      · 配置里**没开** → 给出开关位置；
      · 配置里**已开** → 说明运行中的上游没加载到它：上游只在启动时读这个开关，
        改完必须**重启容器**；若已重启仍如此，就是镜像太旧（早于 2026-09-19）。
        这条文案里带上**面板实际读的配置路径**——用户手改的常常是另一个文件
        （实测反馈：「明明上游已经打开了 admin.enabled 还是不行」）。

    `disabled` 决定文案的落点：**停用**要说清代价并给出「重新停用」的下一步；
    **启用**时账号已经恢复，再说「再重新停用」是说不通的（用户点的是启用），
    只提示「以后想让它保留签到与保活，去哪儿开开关」。
    """
    if bit_code != 'no_route':
        return ''
    if disabled:
        tail = '已改用改名方式：账号将完全退出账号池，签到与保活也会一并停止。'
        next_step = ('若要保留签到与保活，请到「设置 → 账号管理接口」开启后'
                     '重启上游容器，再重新停用')
    else:
        tail = '已改用改名方式启用（该方式下账号退出账号池，任务也不执行）。'
        next_step = ('若希望以后停用时保留签到与保活，请到「设置 → 账号管理接口」'
                     '开启后重启上游容器')
    if group is not None and not group.get('is_default'):
        # 分组的上游配置文件路径不在登记信息里：这里**不能**引用默认实例的
        # 配置路径（用户照着改的是另一个文件，改完仍无效）。
        return (f'（该分组「{group["name"]}」的上游未提供管理接口：' + tail
                + '；如需「只摘流量、任务照常」的语义，请在这个分组自己的上游'
                '实例里开启 admin 后重启它）')
    enabled, where = wb2api.admin_enabled_in_config()
    if enabled:
        return (f'（上游配置里已开启管理接口（{where}），但运行中的上游没有提供它：'
                '上游只在启动时读这个开关，改完配置需要重启上游容器才生效；'
                '若已重启仍如此，说明上游镜像早于 2026-09-19。' + tail + '）')
    if enabled is None:
        return f'（{where}。' + tail + next_step + '）'
    return '（该上游未启用管理接口，' + tail + next_step + '）'


async def _apply_account_disabled(
    filename: str,
    body: dict,
    group: dict,
    base_dir: Path,
    request_reload: Callable[[], bool],
) -> dict:
    async with creditqueue.manual_change(group):
        return await _apply_account_disabled_locked(filename, body, group, base_dir, request_reload)


async def _apply_account_disabled_locked(
    filename: str,
    body: dict,
    group: dict,
    base_dir: Path,
    request_reload: Callable[[], bool],
) -> dict:
    """单账号「临时停用 / 启用」的核心逻辑（单账号路由与批量路由共用，issue #553）。"""
    if not isinstance(body.get('disabled'), bool):
        raise HTTPException(status_code=400, detail='disabled 必须是布尔值')
    disabled = bool(body['disabled'])
    reason = str(body.get('reason') or '').strip() or '面板手动停用'
    reload_allowed = body.get('reload', True) is not False

    if upstreamsvc.uses_local_group_pool(group):
        # 同址独立目录只由本地账号池读取。共享上游的状态位属于默认组，
        # 即使 uid 相同也不能向它发 disable / enable / revive 或请求重载。
        with _account_file_operation():
            if not disabled:
                raw = wb2api.read_account_file_any(filename, base_dir)
                uid = str((raw.get('account') or {}).get('uid') or raw.get('uid') or '').strip()
                if not uid:
                    raise ValueError('账号文件缺少 uid，无法确认启用状态')
                if grouppool.local_account_disabled(group, uid):
                    raise HTTPException(status_code=409, detail='该账号仍被系统禁用，无法启用')
            result = wb2api.set_account_disabled(filename, disabled, base_dir)
        _invalidate_account_cache(group)
        return {
            **result, 'ok': True, 'via': 'rename', 'bit_code': 'skipped', 'reload_triggered': False,
            'message': ('已在本地分组停用该账号，自动任务也会暂停' if disabled
                        else '已在本地分组启用该账号'),
        }

    # uid 用于调上游的状态位接口。用 any 版本读：用户手里的文件名可能与磁盘
    # 形态不一致（刚停用/刚启用时界面仍持旧名），只按一个名字读会解析不出 uid，
    # 于是状态位那条路被静默跳过——「点了启用但没恢复」正是这么来的。
    uid = ''
    try:
        uid = str((wb2api.read_account_file_any(filename, base_dir).get('account') or {}).get('uid') or '')
    except Exception:  # noqa: BLE001
        uid = ''

    reloaded = False
    bit_msg = ''
    bit_code = 'skipped'

    if disabled:
        # 停用：先试状态位（语义更精确，且不影响任务）；不行再改名。
        if uid:
            ok, bit_msg, bit_code = await wb2api.set_manual_disabled(
                uid, True, reason, base_url=group['base_url'],
                api_key=upstreamsvc.forward_api_key(group))
            if ok:
                creditqueue.note_manual_change(group, uid, True)
                _invalidate_account_cache(group)
                return {
                    'ok': True,
                    'file': filename,
                    'disabled': True,
                    'changed': True,
                    'via': 'manual_disabled',
                    'reload_triggered': False,  # 状态位由上游自己管，无需重载
                    'message': f'已停用该账号（{bit_msg}）',
                }
        with _account_file_operation():
            result = wb2api.set_account_disabled(filename, True, base_dir)
        # 改名属文件动作（`disabled_by_panel` 会出现在列表里），直接失效缓存。
        _invalidate_account_cache(group)
        if result['changed'] and reload_allowed:
            reloaded = request_reload()
    else:
        # 启用：两条路都要清。先解掉改名标记（本地、幂等），再清状态位——
        # 两种机制理论上不会同时命中同一个账号，但手工改过文件、或跨版本
        # 升级后就可能出现叠加态，一起清掉才能保证「点了启用就真的启用」。
        with _account_file_operation():
            result = wb2api.set_account_disabled(filename, False, base_dir)
        renamed_back = bool(result['changed'])
        # 改名回退路径改了 `disabled_by_panel`；状态位路径改了 `manual_disabled`。
        # 两条都让列表缓存作废，后面所有返回分支共用这一处（issue #444）。
        _invalidate_account_cache(group)
        if renamed_back and reload_allowed:
            reloaded = request_reload()
        if uid:
            base_url = group['base_url']
            api_key = upstreamsvc.forward_api_key(group)
            ok, bit_msg, bit_code = await wb2api.set_manual_disabled(
                uid, False, base_url=base_url, api_key=api_key)
            if ok:
                creditqueue.note_manual_change(group, uid, False)
                # 「启用」要清的是**两位**，上面那步只清了 manual_disabled。
                # 上游的 enable **不管系统自动禁用**（其 admin.go 原话：「若账号仍被
                # 系统自动禁用（disabled），它不会因此回到选号池——那需要 revive」）。
                # 面板此前从不调 revive，于是被自动禁用的账号（12153 连败 3 次、
                # 或 11140 被封）点「启用」看着成功、实际还在池外 —— 这正是用户报的
                # 「重新登录后连通性测试通过、账号池就是调不动」。
                revived, revive_msg, still_disabled = await _revive_if_disabled(
                    uid, base_url=base_url, api_key=api_key)
                if still_disabled:
                    # 两位都清了才算真的启用。清不掉就**如实说**，不再像以前那样
                    # 无条件回一句「已启用」——那正是用户被误导的来源。
                    return {
                        'ok': False,
                        'file': result['file'],
                        'disabled': True,
                        'changed': True,
                        'via': 'manual_disabled',
                        'reload_triggered': reloaded,
                        'bit_code': bit_code,
                        # 文案走 toast（纯文本），别用 markdown 记号
                        'message': (f'已解除面板停用，但该账号仍被上游系统禁用，'
                                    f'现在仍不会被调用。{revive_msg}'),
                    }
                return {
                    'ok': True,
                    'file': result['file'],
                    'disabled': False,
                    'changed': True,
                    'via': 'manual_disabled',
                    'reload_triggered': reloaded,
                    'revived': revived,
                    # 两位都清了才算真的回到池子：`still_disabled is None` 表示这一趟
                    # **没读到**上游状态，那就别把话说满（上面 True 的分支已如实报失败）。
                    'message': (f'已启用该账号（{bit_msg}'
                                + ('；并已解除系统禁用' if revived else '')
                                + ('；但读不到上游状态，未能确认它是否仍被系统禁用'
                                   if still_disabled is None else '')
                                + '）')
                               + ('，正在重载上游使其生效' if reloaded else ''),
                }
            # 状态位没走通（多半是上游没开管理接口）。这时**必须先看一眼**它是不是
            # 被系统禁用了：若是，下面的改名回退救不了它 —— 改名只管「文件在不在
            # 池里」，管不了上游的 disabled 位；而 revive 与 enable 同属那组没注册
            # 的接口，所以此刻确实无解。如实说清，别跟着兜底文案一起报「已启用」。
            still = await wb2api.account_disabled(uid, base_url=base_url, api_key=api_key)
            if still:
                return {
                    'ok': False,
                    'file': result['file'],
                    'disabled': True,
                    'changed': renamed_back,
                    'via': 'rename',
                    'reload_triggered': reloaded,
                    'bit_code': bit_code,
                    'message': ('该账号被上游系统禁用，而解除它需要上游的「账号管理接口」；'
                                '当前上游没有提供这组接口，面板无法把它放回账号池。'
                                + _fallback_why(bit_code, False, group)),
                }

    return {
        'ok': True,
        **result,
        # 生效方式：manual_disabled = 上游状态位（任务照常）；rename = 改名（回退）
        'via': 'rename',
        # 状态位没走通的原因码（no_route / not_found / error / skipped），
        # 前端据此区分「上游没开管理接口」（给开启提示）与真失败。
        'bit_code': bit_code,
        'bit_message': bit_msg,
        # 是否已触发上游重载。未触发时调用方要自己重启，否则改名不生效。
        'reload_triggered': reloaded,
        'message': (
            f"已{'停用' if disabled else '启用'}该账号"
            # 回退路径要如实说清代价：这条路会让账号退出账号池，任务也停。
            # 回退路径要如实说清代价，并给出**可操作的下一步**：「该上游未启用管理
            # 接口」只说了现状，用户不知道去哪儿开（实测反馈正是这个——看到提示后
            # 只能来问）。所以带上开关位置与生效条件。
            + _fallback_why(bit_code, disabled, group)
            + ('，正在重载上游使其生效' if reloaded
               else ('；请手动重启上游以生效' if result.get('changed') else ''))
        ),
    }


@router.post('/accounts/{filename}/disabled')
async def account_set_disabled(
    filename: str,
    body: dict = Body(...),
    upstream_id: int | None = Query(None),
    user: dict = Depends(security.require_admin),
) -> dict:
    """临时停用 / 启用一个账号（issue #21、#45）。

    两种机制，**优先用上游状态位**：

      · `manual_disabled`（上游 2026-09-19 起的新接口）——语义是「对话流量摘除」
        而非「账号冻结」：不被选中转发，但**签到 / token 保活 / 猫猫旅行照常执行**，
        凭证与积分都是活的。这才是「先停一会儿」想要的语义。
      · **改文件名**（加 `.disabled` 后缀，本面板旧实现）——账号完全退出账号池，
        连排程任务都不再跑。副作用过大：积分不再增长、token 不再续期，回来时
        可能已经过期。仅作为回退。

    为什么必须保留回退：上游那组接口**默认不注册**（`admin.enabled` 默认 false，
    关闭时一律 404——其注释写明是「不向外暴露管理面」的有意设计），旧版本更是
    根本没有。没有回退的话，这些部署上「停用」按钮会直接失效。

    body: {disabled: bool, reload: bool, reason: str}。
    `reload` 默认 true，**只对回退的改名路径有意义**（旧上游不监听文件变化，
    不重载就不生效；新上游有 5 秒热加载，重载只是为了不等那 5 秒）。
    状态位路径不需要重载——它走的是上游自己的接口。要批量操作时可先传 false。
    """
    if not isinstance(body.get('disabled'), bool):
        raise HTTPException(status_code=400, detail='disabled 必须是布尔值')
    group = _group(upstream_id)
    base_dir = _require_dir(group)
    return await _apply_account_disabled(
        filename, body, group, base_dir,
        lambda: reload.request_restart(upstream=_reload_target(group)))


def _batch_account_files(body: dict) -> list[str]:
    """批量端点的文件清单校验：非空字符串数组，去重保留原顺序。"""
    raw = body.get('files')
    if not isinstance(raw, list) or not raw:
        raise HTTPException(status_code=400, detail='files 必须是非空的账号文件名列表')
    files: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise HTTPException(status_code=400, detail='files 中每一项都必须是账号文件名')
        name = item.strip()
        if name not in seen:
            seen.add(name)
            files.append(name)
    return files


def _batch_upstream_id(body: dict) -> int | None:
    """批量端点的 upstream_id：与 skip-tasks 一致走 JSON body，缺省/0 = 默认分组。"""
    raw = body.get('upstream_id')
    if isinstance(raw, bool):
        raise HTTPException(status_code=400, detail='upstream_id 不合法')
    if raw in (None, '', 0, '0'):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail='upstream_id 不合法') from None


@router.post('/accounts/batch-disabled')
async def accounts_batch_set_disabled(
    body: dict = Body(...),
    user: dict = Depends(security.require_admin),
) -> dict:
    """批量临时停用 / 启用账号（issue #553）。

    对选中的每个账号逐个复用单账号路径（优先上游 `manual_disabled` 状态位，
    不可用时回退改名）。单条失败不中断整批，结果里逐条给出成功/失败与原因。

    与单账号端点最关键的区别：改名回退所需的内部重载在**整批结束后只触发一次**
    （与一键刷新令牌同一约定）——逐条重载会把上游重启 N 遍，既慢又打断在途请求。

    body: `{files: string[], disabled: bool, upstream_id?: int, reason?: str, reload?: bool}`。
    权限与单账号「停用 / 启用」一致：管理员（`require_admin`）。
    """
    if not isinstance(body.get('disabled'), bool):
        raise HTTPException(status_code=400, detail='disabled 必须是布尔值')
    files = _batch_account_files(body)
    group = _group(_batch_upstream_id(body))
    base_dir = _require_dir(group)
    reload_allowed = body.get('reload', True) is not False
    reload_needed = False

    def request_reload() -> bool:
        nonlocal reload_needed
        reload_needed = True
        # 先按「会重载」回话（逐条文案用），真正的重载在整批结束后统一触发一次。
        return True

    results: list[dict] = []
    for filename in files:
        try:
            res = await _apply_account_disabled(filename, body, group, base_dir, request_reload)
        except HTTPException as exc:
            results.append({'ok': False, 'file': filename, 'changed': False,
                            'message': str(exc.detail)})
        except Exception as exc:  # noqa: BLE001 —— 单个账号的意外错误不拖垮整批
            logger.exception('批量停用/启用账号失败: %s', filename)
            results.append({'ok': False, 'file': filename, 'changed': False,
                            'message': f'操作失败：{exc}'})
        else:
            results.append(res)

    reload_triggered = False
    if reload_needed and reload_allowed:
        reload_triggered = reload.request_restart(upstream=_reload_target(group))
    if reload_needed and not reload_triggered:
        # 重载没能调度（例如分组未登记容器名、或上游会热加载）：逐条回执别再说
        # 「正在重载」，以免界面显示与实际不符。
        for res in results:
            if res.get('reload_triggered'):
                res['reload_triggered'] = False
                res['message'] = (str(res.get('message') or '')
                                  .replace('，正在重载上游使其生效', '')
                                  + '；未能自动重载上游，请手动重启上游以生效')
    succeeded = sum(1 for r in results if r.get('ok') is not False)
    return {
        'ok': succeeded == len(results),
        'total': len(results),
        'succeeded': succeeded,
        'failed': len(results) - succeeded,
        'disabled': bool(body['disabled']),
        'results': results,
        'reload_triggered': reload_triggered,
    }


@router.post('/accounts/batch-delete')
async def accounts_batch_delete(
    body: dict = Body(...),
    user: dict = Depends(security.require_session_admin),
) -> dict:
    """批量删除账号（issue #553）。

    删除的是账号文件本身（凭证），不可逆——与单账号删除走同一套清理：
    忘掉该 uid 的积分缓存、作废账号列表缓存，整批结束后只触发一次上游重载。

    单个文件不存在 / 非法 / 删除失败只记为该条失败，不中断其余账号。
    权限与单账号删除一致：**会话管理员**（`require_session_admin`，拒绝 API Token）。

    body: `{files: string[], upstream_id?: int}`（upstream_id 走 body，缺省 = 默认分组）。
    """
    files = _batch_account_files(body)
    group = _group(_batch_upstream_id(body))
    base_dir = _require_dir(group)
    results: list[dict] = []
    removed_any = False
    for filename in files:
        try:
            uid = _delete_account_file(filename, base_dir)
        except HTTPException as exc:
            results.append({'file': filename, 'uid': '', 'ok': False, 'message': str(exc.detail)})
            continue
        removed_any = True
        results.append({'file': filename, 'uid': uid, 'ok': True, 'message': '已删除'})
    reload_triggered = False
    if removed_any:
        _invalidate_account_cache(group)
        reload_triggered = reload.request_restart(upstream=_reload_target(group))
    succeeded = sum(1 for r in results if r.get('ok') is True)
    return {
        'ok': succeeded == len(results),
        'total': len(results),
        'succeeded': succeeded,
        'failed': len(results) - succeeded,
        'results': results,
        'reload_triggered': reload_triggered,
    }
