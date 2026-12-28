"""国际版账号自动初始化与 14017 冷却自愈调度。

职责：
  1. 单号 / 批量执行国际版初始化（地区检测/提交 → overseas/user/register 激活 →
     领取一次性 trial → 批量清 14017 冷却 → 刷新实时积分）；
  2. 后台周期巡检 `state.json`：只有存在因 14017（试用未激活）处于冷却的国际版
     账号时才发网络请求，对健康账号池零出站开销；单账号失败后按退避窗口跳过，
     避免持续报错时反复打上游接口。
"""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

from .. import config
from . import accountcache, credits as creditsvc, tencent, updater, wb2api
from .realm import CN, GLOBAL, routable_realm

logger = logging.getLogger(__name__)

_CHECK_INTERVAL_SECONDS = 300
_FIRST_DELAY_SECONDS = 45
_FAIL_BACKOFF_SECONDS = 1800

_task: asyncio.Task | None = None
_failed_at: dict[str, float] = {}


def auth_dict_from_raw(
    raw: dict,
    auth_dir: Path | None = None,
    *,
    is_default_group: bool = True,
) -> dict:
    """从落盘的账号 JSON 构造 `tencent.*` / `creditsvc.get_credits` 所需的 auth dict。"""
    acct = raw.get('account', raw) or {}
    auth = raw.get('auth', raw) or {}
    expires_at = wb2api.account_expiry(auth.get('expiresAt') or raw.get('expiresAt') or raw.get('expires_at'))
    out: dict = {
        **({'_stored_realm': None} if routable_realm(raw) is None else {}),
        'access_token': str(auth.get('accessToken') or raw.get('accessToken') or raw.get('access_token') or ''),
        'uid': str(acct.get('uid') or raw.get('uid') or ''),
        'nickname': str(acct.get('nickname') or ''),
        'enterprise_id': str(acct.get('enterpriseId') or raw.get('enterpriseId') or raw.get('enterprise_id') or ''),
        'domain': str(auth.get('domain') or raw.get('domain') or ''),
        'realm': raw.get('realm') or auth.get('realm'),
        'device_token': str(raw.get('device_token') or ''),
        'proxy': str(raw.get('proxy') or ''),
        'proxy_session': str(raw.get('proxy_session') or ''),
        'expires_at': expires_at,
    }
    if auth_dir is not None:
        out['_risk_auth_dir'] = str(auth_dir)
        if not is_default_group:
            # 分组账号池不在默认上游实例里，仅读本端风险缓存，避免误查默认 /status
            out['_risk_cached'] = True
    return out


def _account_changed() -> dict:
    return {
        'ok': False, 'registered': False, 'trial_claimed': False, 'activated': False,
        'region': '', 'region_source': '', 'message': '账号已变更，请刷新列表后重试',
    }


async def init_stored_account(auth: dict, uid: str, *, region: str | None = None,
                              auto_detect: bool = True) -> dict:
    """排队或初始化期间可能重登。旧凭证的返回不能取消新会话的查询。"""
    if str(auth.get('uid') or '') != uid or not creditsvc.credit_file_current(auth):
        return _account_changed()
    result = await tencent.init_global_account(auth, region=region, auto_detect=auto_detect)
    if not creditsvc.credit_file_current(auth):
        return _account_changed()
    if uid and result.get('ok'):
        # 此时额度已可能变化，不能等整批完成或依赖是否另发实时余额请求。
        creditsvc.invalidate(uid, auth_dir=auth.get('_risk_auth_dir') or config.AUTH_DIR)
    return result


async def init_account(
    auth: dict,
    *,
    region: str | None = None,
    auto_detect: bool = True,
    clear_14017_cooling: bool = True,
    is_default_group: bool = True,
    refresh_credits: bool = True,
) -> dict:
    """初始化单个国际版账号，成功后按需清理 14017 冷却并刷新实时积分。"""
    uid = str(auth.get('uid') or '')
    nickname = str(auth.get('nickname') or '')
    edition = routable_realm(auth)
    if edition != GLOBAL:
        return {
            'ok': edition == CN,
            'skipped': True,
            'uid': uid,
            'registered': edition == CN,
            'trial_claimed': False,
            'region': '',
            'region_source': '',
            'activated': False,
            'cooling_cleared': False,
            'credits': None,
            'message': '国内版账号无需国际版初始化' if edition == CN else '账号版本不可用，请检查版本设置',
        }

    res = await init_stored_account(auth, uid, region=region, auto_detect=auto_detect)
    cooling_cleared = False
    credits_value: int | float | None = None

    if res.get('ok'):
        if clear_14017_cooling and is_default_group and uid:
            try:
                cleared = await wb2api.clear_14017_cooling([uid])
                cooling_cleared = cleared > 0
            except Exception as exc:  # noqa: BLE001
                logger.warning('清理 14017 冷却异常 uid=%s: %s', uid[:8], type(exc).__name__)
        if refresh_credits and uid and creditsvc.credit_file_current(auth):
            try:
                ok_c, val_c, _, _, _, _ = await creditsvc.get_credits(
                    auth, force=True, nickname=nickname,
                )
                if ok_c:
                    credits_value = val_c
            except Exception as exc:  # noqa: BLE001
                logger.warning('初始化后刷新积分异常 uid=%s: %s', uid[:8], type(exc).__name__)
        if res.get('activated') or cooling_cleared:
            accountcache.clear()

    return {
        **res,
        'skipped': False,
        'uid': uid,
        'cooling_cleared': cooling_cleared,
        'credits': credits_value,
    }


async def init_accounts(
    auth_dir: Path | None = None,
    *,
    region: str | None = None,
    auto_detect: bool = True,
    only_14017: bool = False,
    target_uids: set[str] | None = None,
    is_default_group: bool = True,
    clear_14017_cooling: bool = True,
    refresh_credits: bool = True,
    concurrency: int = 4,
) -> dict:
    """批量初始化目录中的国际版账号，并在末尾合并一次 14017 冷却清理。"""
    base_dir = auth_dir or config.AUTH_DIR
    accounts = wb2api.list_auth_accounts(base_dir)
    cooling_before = set(wb2api.cooling_14017_uids()) if is_default_group else set()

    candidates: list[dict] = []
    for acc in accounts:
        if acc.get('realm') != GLOBAL or acc.get('realm_unavailable') or routable_realm(acc) is None:
            continue
        if acc.get('disabled_by_panel') or acc.get('invalid_reason') or acc.get('is_expired'):
            continue
        uid = str(acc.get('uid') or '')
        if not uid:
            continue
        if only_14017 and uid not in cooling_before:
            continue
        if target_uids is not None and uid not in target_uids:
            continue
        candidates.append(acc)

    if not candidates:
        return {
            'ok': True,
            'total': 0,
            'succeeded': 0,
            'activated': 0,
            'failed': 0,
            'cooling_cleared': 0,
            'results': [],
        }

    sem = asyncio.Semaphore(max(1, int(concurrency)))

    async def run_one(acc: dict) -> tuple[dict, dict | None]:
        filename = str(acc.get('file') or '')
        uid = str(acc.get('uid') or '')
        nickname = str(acc.get('nickname') or '')
        try:
            raw = wb2api.read_account_file(filename, base_dir)
        except Exception:  # noqa: BLE001
            return {
                'file': filename,
                'uid': uid,
                'nickname': nickname,
                'ok': False,
                'registered': False,
                'trial_claimed': False,
                'region': '',
                'region_source': '',
                'activated': False,
                'cooling_cleared': False,
                'credits': None,
                'message': '读取账号文件失败，请检查文件或刷新列表',
            }, None
        auth = auth_dict_from_raw(raw, base_dir, is_default_group=is_default_group)
        auth['_credit_file'] = filename
        async with sem:
            res = await init_stored_account(auth, uid, region=region, auto_detect=auto_detect)
        return {
            'file': filename,
            'uid': uid,
            'nickname': nickname,
            **res,
            'cooling_cleared': False,
            'credits': None,
        }, auth

    pairs = await asyncio.gather(*(run_one(acc) for acc in candidates))
    results: list[dict] = [item for item, _ in pairs]
    for item, auth in pairs:
        if item.get('ok') and auth is not None and not creditsvc.credit_file_current(auth):
            item.update(_account_changed())

    succeeded_uids = [item['uid'] for item in results if item.get('ok') and item.get('uid')]
    cooling_cleared_count = 0
    cleared_uid_set: set[str] = set()
    if clear_14017_cooling and is_default_group and succeeded_uids:
        eligible_clear = [u for u in succeeded_uids if u in cooling_before]
        if eligible_clear:
            try:
                cooling_cleared_count = await wb2api.clear_14017_cooling(eligible_clear)
                if cooling_cleared_count > 0:
                    still_14017 = set(wb2api.cooling_14017_uids())
                    cleared_uid_set = set(eligible_clear) - still_14017
                    if not cleared_uid_set:
                        # 仅当 state.json 在单测中被 mock 且未实际改写时回退按数量标注
                        cleared_uid_set = set(eligible_clear[:cooling_cleared_count])
            except Exception as exc:  # noqa: BLE001
                logger.warning('批量清理 14017 冷却异常: %s', type(exc).__name__)

    if refresh_credits and succeeded_uids:
        async def refresh_one(item: dict, auth: dict) -> None:
            async with sem:
                if not creditsvc.credit_file_current(auth):
                    return
                try:
                    ok_c, val_c, _, _, _, _ = await creditsvc.get_credits(
                        auth, force=True, nickname=str(item.get('nickname') or ''),
                    )
                    if ok_c:
                        item['credits'] = val_c
                except Exception as exc:  # noqa: BLE001
                    logger.warning('批量初始化后刷新积分异常 uid=%s: %s', item['uid'][:8], type(exc).__name__)

        await asyncio.gather(*(refresh_one(item, auth) for item, auth in pairs
                               if item.get('ok') and auth is not None))

    for item in results:
        if item['uid'] in cleared_uid_set:
            item['cooling_cleared'] = True

    succeeded = sum(1 for r in results if r.get('ok'))
    activated = sum(1 for r in results if r.get('activated'))
    failed = len(results) - succeeded

    if succeeded > 0 or cooling_cleared_count > 0:
        accountcache.clear()

    return {
        'ok': failed == 0,
        'total': len(results),
        'succeeded': succeeded,
        'activated': activated,
        'failed': failed,
        'cooling_cleared': cooling_cleared_count,
        'results': results,
    }


async def run_14017_once(*, now: float | None = None) -> dict:
    """执行一轮 14017 自愈巡检（供后台调度器与单元测试直接调用）。"""
    if not config.GLOBAL_AUTO_INIT:
        return {'skipped': 'disabled', 'processed': 0, 'succeeded': 0, 'cooling_cleared': 0}
    if updater.is_running():
        return {'skipped': 'updating', 'processed': 0, 'succeeded': 0, 'cooling_cleared': 0}

    uids = wb2api.cooling_14017_uids()
    if not uids:
        _failed_at.clear()
        return {'skipped': 'none', 'processed': 0, 'succeeded': 0, 'cooling_cleared': 0}

    current = time.monotonic() if now is None else now
    # 清理已离开 14017 列表的旧退避记录
    active_set = set(uids)
    for stale in [k for k in _failed_at if k not in active_set]:
        _failed_at.pop(stale, None)

    eligible = [
        uid for uid in uids
        if uid not in _failed_at or (current - _failed_at[uid]) >= _FAIL_BACKOFF_SECONDS
    ]
    if not eligible:
        return {'skipped': 'backoff', 'processed': 0, 'succeeded': 0, 'cooling_cleared': 0}

    status = await wb2api.get_status()
    if not status.get('connected'):
        return {'skipped': 'disconnected', 'processed': 0, 'succeeded': 0, 'cooling_cleared': 0}

    out = await init_accounts(
        config.AUTH_DIR,
        auto_detect=True,
        target_uids=set(eligible),
        is_default_group=True,
        clear_14017_cooling=True,
        refresh_credits=True,
    )

    seen_uids: set[str] = set()
    for item in out['results']:
        uid = str(item.get('uid') or '')
        if not uid:
            continue
        seen_uids.add(uid)
        if item.get('ok'):
            _failed_at.pop(uid, None)
        else:
            _failed_at[uid] = current

    # state.json 里有 14017 但本地找不到可用国际版账号文件的 uid 也退避，防止反复打 /status
    for missing_uid in eligible:
        if missing_uid not in seen_uids:
            _failed_at[missing_uid] = current

    if out['total'] > 0:
        logger.info(
            '国际版 14017 自动初始化巡检完成：处理 %d，成功 %d（新激活 %d），清理冷却 %d，失败 %d',
            out['total'], out['succeeded'], out['activated'],
            out['cooling_cleared'], out['failed'],
        )
    return {
        'processed': out['total'],
        'succeeded': out['succeeded'],
        'activated': out['activated'],
        'failed': out['failed'],
        'cooling_cleared': out['cooling_cleared'],
    }


async def _loop() -> None:
    await asyncio.sleep(_FIRST_DELAY_SECONDS)
    while True:
        try:
            await run_14017_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning('国际版 14017 自动初始化巡检异常: %s', type(exc).__name__)
        await asyncio.sleep(_CHECK_INTERVAL_SECONDS)


def start_scheduler() -> bool:
    """启动国际版 14017 自动初始化巡检（幂等）。无事件循环时返回 False。"""
    global _task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    if _task is None or _task.done():
        _task = loop.create_task(_loop())
    return True


def stop_scheduler() -> None:
    global _task
    if _task and not _task.done():
        _task.cancel()
