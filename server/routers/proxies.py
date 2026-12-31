"""「设置 → 代理」的接口：命名线路表 + 全局出口代理。

两处配置分属不同的存放位置，接口把它们收在同一个页面下：

  · **代理池（线路表）** → 上游 `config.json` 的 `proxies` 段：每条线路有
    地址 / 权重 / 启用开关。面板自己直连腾讯的请求（登录 / 签到 / 积分 / 模型）
    按「账号绑定 → 池策略 → 全局兜底」的顺序取用；读侧每次现读文件，改完立即生效。
    聊天与上游后台任务由上游进程发出，取决于上游是否支持 `proxies` + 账号 `proxy`
    字段（见 docs/account-proxy-routes.md）。
  · **池配置**（开关 / 策略 / 间隔）与**全局出口代理 / 更新代理** → 面板设置
    （SQLite），后者覆盖同名环境变量。

凭据只进不出：写接口收完整地址，读接口一律回脱敏串（`***`），审计日志也只记脱敏串。
"""
from __future__ import annotations

import asyncio
import os
from collections.abc import Callable

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request

from .. import config, db, security
from ..iputil import client_ip
from ..services import chatproxy, proxyroutes as routesvc
from ..services import proxyrefresh, reload
from . import accounts as accounts_router

router = APIRouter(prefix='/api', tags=['proxies'])


def _auth_dir(upstream_id: int | None):
    """当前分组的账号目录（绑定计数与改名/删除时的重绑都要按分组来）。

    没有关联目录时拒绝请求。服务层读接口用 None 表示全部分组，不能把它当空目录。
    """
    group = accounts_router._group(upstream_id)          # noqa: SLF001 —— 同仓库内复用
    directory = accounts_router._require_dir(group)      # noqa: SLF001
    if not group.get('is_default') and not directory.is_dir():
        raise HTTPException(status_code=409, detail='该分组的账号目录不可用，请检查挂载')
    return directory


def _wrap(exc: routesvc.RouteError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


def _masked(value: str) -> str:
    return routesvc.mask_url(value) if value else ''


async def _write_route(action: Callable[..., dict], *args, **kwargs) -> dict:
    """文件读写在线程中执行，重载调度必须在请求的事件循环内执行（#419、#594）。"""
    try:
        result = await asyncio.to_thread(action, *args, **kwargs)
    except routesvc.RouteError as exc:
        raise _wrap(exc) from exc
    if result.pop('changed', True):
        result.update(await reload.proxy_routes_changed())
    else:
        result['reload_scheduled'] = False
    return result


async def _chat_proxy_reload() -> dict:
    """与 _write_route 一致：重载调度在请求事件循环内执行（#419、#594）。"""
    return await reload.proxy_routes_changed()


@router.get('/proxy-routes')
def list_proxy_routes(upstream_id: int | None = Query(None),
                      user: dict = Depends(security.require_session_admin)) -> dict:
    """线路列表（凭据已脱敏）+ 每条线路的绑定账号数。

    仅会话管理员可读：地址虽然脱了敏，**用户名本身**往往是住宅代理的账号标识
    （例如 `api07…_c_CN_city_Shanghai_s_…`），只读令牌 / 只读账号不该看到它。
    账号页通过 `/api/proxies` 读取名字，会话管理员也可以请求出口地区。
    """
    auth_dir = _auth_dir(upstream_id)
    routes = routesvc.list_routes(auth_dir)
    for item in routes:
        # 一条线路上挂太多账号是风控特征（同一个出口 IP 上的号会被上游按 IP 聚类），
        # 界面据此给出提示，阈值 3。
        item['shared_warning'] = item['bound'] >= 3
    return {
        'routes': routes,
        'default': config.DEFAULT_ACCOUNT_PROXY,
        'schemes': list(routesvc.SCHEMES),
        'bound_total': sum(item['bound'] for item in routes),
        'pool': routesvc.pool_settings(),
        'probe_daily': proxyrefresh.get_enabled(),
    }


@router.post('/proxy-routes')
async def create_proxy_route(request: Request, body: dict = Body(...),
                             user: dict = Depends(security.require_session_admin)) -> dict:
    item = await _write_route(routesvc.upsert, body.get('name'), body.get('url'),
                              weight=body.get('weight'), enabled=body.get('enabled'),
                              allow_overwrite=False)
    await asyncio.to_thread(security.audit, user, 'create_proxy_route', item['name'],
                            f'地址 {item["masked"]}；来源 {client_ip(request)}')
    return item


@router.put('/proxy-routes/{name}')
async def update_proxy_route(name: str, request: Request, body: dict = Body(...),
                             upstream_id: int | None = Query(None),
                             user: dict = Depends(security.require_session_admin)) -> dict:
    """改地址，或改名（改名会把绑定它的账号一起改过去）。"""
    new_name = str(body.get('new_name') or '').strip()
    if new_name and new_name != name:
        auth_dir = await asyncio.to_thread(_auth_dir, upstream_id)
        item = await _write_route(routesvc.rename, name, new_name, auth_dir=auth_dir)
        counts = await asyncio.to_thread(routesvc.bound_counts, auth_dir)
        item['bound'] = counts.get(item['name'], 0)
        await asyncio.to_thread(security.audit, user, 'rename_proxy_route',
                                f'{name} → {item["name"]}',
                                f'同步 {item["bound_updated"]} 台账号的绑定，失败 {item["bound_failed"]} 台；'
                                f'来源 {client_ip(request)}')
        return item
    item = await _write_route(routesvc.upsert, name, body.get('url'), weight=body.get('weight'),
                              enabled=body.get('enabled'))
    await asyncio.to_thread(security.audit, user, 'update_proxy_route', item['name'],
                            f'地址 {item["masked"]}；来源 {client_ip(request)}')
    return item


@router.delete('/proxy-routes/{name}')
async def delete_proxy_route(name: str, request: Request, force: bool = Query(False),
                             upstream_id: int | None = Query(None),
                             user: dict = Depends(security.require_session_admin)) -> dict:
    """删除线路。仍被账号绑着时要带 force（界面会先把账号数摆出来让人确认）。"""
    auth_dir = await asyncio.to_thread(_auth_dir, upstream_id)
    result = await _write_route(routesvc.delete, name, auth_dir=auth_dir, clear_bindings=force)
    await asyncio.to_thread(security.audit, user, 'delete_proxy_route', name,
                            f'清掉 {result["bound_cleared"]} 台账号的绑定，失败 {result["bound_failed"]} 台；'
                            f'来源 {client_ip(request)}')
    return result


@router.post('/proxy-routes/import')
async def import_proxy_routes(request: Request, body: dict = Body(...),
                              user: dict = Depends(security.require_session_admin)) -> dict:
    """批量导入，每行可写完整代理地址或「名字=地址」。重复裸地址跳过，逐行报错。"""
    text = str(body.get('text') or '')
    if not text.strip():
        raise HTTPException(status_code=400, detail='没有可导入的内容')
    result = await _write_route(routesvc.import_routes, text)
    await asyncio.to_thread(security.audit, user, 'import_proxy_routes', '',
                            f'导入 {result["imported"]} 条，跳过重复 {result.get("skipped", 0)} 条；'
                            f'问题 {len(result["problems"])} 条；'
                            f'来源 {client_ip(request)}')
    return result


@router.post('/proxy-routes/probe')
async def probe_proxy_route(body: dict = Body(...),
                            user: dict = Depends(security.require_session_admin)) -> dict:
    """管理员发起检测。只回传本次出口、耗时和脱敏的错误分类。"""
    try:
        return await routesvc.probe_route(str(body.get('name') or ''))
    except routesvc.RouteError as exc:
        raise _wrap(exc) from exc


@router.get('/proxy-routes/bindings')
def list_bindings(upstream_id: int | None = Query(None),
                  user: dict = Depends(security.require_session_admin)) -> dict:
    """绑定管理：全部账号 + 各自绑定的线路（空 = 跟随池策略）。

    与参考项目的 `get_all_account_bindings` 同一个用途：一个弹窗里把「谁走哪条」
    看全，逐行改。每行保存走既有的 `PUT /api/accounts/{file}/proxy`。
    """
    auth_dir = _auth_dir(upstream_id)
    rows = routesvc.account_rows(auth_dir)
    return {
        'accounts': [{key: row[key] for key in ('file', 'uid', 'nickname', 'proxy')} for row in rows],
        'routes': sorted(routesvc.routes()),
        'pool': routesvc.pool_settings(),
    }


@router.post('/proxy-routes/{name}/accounts')
def bind_route_accounts(name: str, request: Request, body: dict = Body(...),
                        upstream_id: int | None = Query(None),
                        user: dict = Depends(security.require_session_admin)) -> dict:
    """批量绑定 / 解绑：`{"files": [...], "bound": true|false}`。"""
    files = body.get('files')
    if (not isinstance(files, list) or not files
            or not all(isinstance(f, str) and f for f in files)):
        raise HTTPException(status_code=400, detail='没有选择账号')
    bound = body.get('bound', True)
    try:
        result = routesvc.set_binding(name, files, auth_dir=_auth_dir(upstream_id), bound=bound)
    except routesvc.RouteError as exc:
        raise _wrap(exc) from exc
    security.audit(user, 'bind_proxy_route' if bound else 'unbind_proxy_route', name,
                   f'{"绑定" if bound else "解绑"} {result["updated"]} 台；'
                   f'来源 {client_ip(request)}')
    return result


@router.post('/proxy-routes/{name}/auto-assign')
def auto_assign_route_accounts(name: str, request: Request, body: dict = Body(...),
                               upstream_id: int | None = Query(None),
                               user: dict = Depends(security.require_session_admin)) -> dict:
    """自动分配 N 台账号到这条线路（挑人规则见服务层 docstring）。

    和「绑定抽屉手动勾选」是同一件事的两条路：批量场景（导入了 5 条住宅代理、手上
    100 个号）手动勾太慢，这里按数量一次分完；挑完仍可在抽屉里增删。
    """
    count = body.get('count')
    if isinstance(count, str) and count.strip().isdecimal():
        try:
            count = int(count)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail='数量必须是正整数') from exc
    try:
        result = routesvc.auto_assign(name, count, auth_dir=_auth_dir(upstream_id),
                                      include_bound=body.get('include_bound', False))
    except routesvc.RouteError as exc:
        raise _wrap(exc) from exc
    security.audit(user, 'auto_assign_proxy_route', name,
                   f'自动分配 {result["updated"]}/{result["requested"]} 台；'
                   f'来源 {client_ip(request)}')
    return result


@router.put('/settings/proxy-probe')
def save_proxy_probe(request: Request, body: dict = Body(...),
                     user: dict = Depends(security.require_session_admin)) -> dict:
    """只在会话管理员明确选择后定期检测出口，不调整线路或账号绑定。"""
    if type(body.get('enabled')) is not bool:
        raise HTTPException(status_code=400, detail='每日检测开关必须为布尔值')
    enabled = proxyrefresh.set_enabled(body['enabled'])
    security.audit(user, 'update_proxy_probe', '',
                   f'enabled={enabled} 来源 {client_ip(request)}')
    return {'enabled': enabled}


@router.put('/settings/proxy-pool')
def save_proxy_pool(request: Request, body: dict = Body(...),
                    user: dict = Depends(security.require_session_admin)) -> dict:
    """保存池配置：开关 / 策略 / 间隔（间隔 = 多久重新挑一条出口）。"""
    try:
        result = routesvc.save_pool_settings(body)
    except routesvc.RouteError as exc:
        raise _wrap(exc) from exc
    security.audit(user, 'update_proxy_pool', '',
                   f'enabled={result["enabled"]}；策略={result["strategy"]}；'
                   f'间隔={result["interval_seconds"]}s；来源 {client_ip(request)}')
    return result


# ── 全局出口代理 ─────────────────────────────────────────────
# 存面板设置（key: http_proxy / update_proxy），空串 = 清除（回落到环境变量）。
@router.get('/settings/chat-proxy')
async def get_chat_proxy(user: dict = Depends(security.require_session_admin)) -> dict:
    """聊天（生成）请求是否走账号绑定 SOCKS5：优先读上游运行期实际值。"""
    return await chatproxy.read_effective_state()


@router.put('/settings/chat-proxy')
async def save_chat_proxy(request: Request, body: dict = Body(...),
                          user: dict = Depends(security.require_session_admin)) -> dict:
    """保存聊天生成开关：写 upstream.inference_direct，并按挂载方式热重载/重启。

    body: {chat_uses_socks: bool}。开启 = 聊天走账号绑定 SOCKS5（inference_direct=false），
    关闭 = 聊天直连（inference_direct=true）。账号任务不受影响，始终走绑定 SOCKS5。
    """
    try:
        state = await asyncio.to_thread(chatproxy.save_state, body.get('chat_uses_socks'))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OSError as exc:
        path = config.UPSTREAM_CONFIG
        raise HTTPException(
            status_code=409,
            detail=(f'上游配置文件写不进去：{path}（{exc}）。请确认面板进程对该文件所在目录'
                    '有写权限（容器部署注意不要以 :ro 挂载）。')) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    security.audit(user, 'update_chat_proxy', '',
                   f"chat_uses_socks={state.get('chat_uses_socks')}；"
                   f"inference_direct={state.get('inference_direct')}；来源 {client_ip(request)}")
    result = await _chat_proxy_reload()
    # 上游热重载前（单文件挂载/等待 5s/环境变量覆盖）运行期实际值可能与刚写入的
    # config 不同；返回运行期生效状态与 config 值，避免前端把“写入成功”误报成
    # “已生效”。
    effective = await chatproxy.effective_state_after_save(state)
    chatproxy.note_saved_state(effective)
    # Include the newly opened grace window in the PUT response as well as
    # subsequent GETs. Without this, a probe failure reports config state with
    # no pending flag and the UI stops polling before the reload can converge.
    effective = chatproxy._apply_pending(effective)
    return {**effective, **result}


@router.get('/settings/proxy')
def get_proxy_settings(user: dict = Depends(security.require_session_admin)) -> dict:
    """当前出口代理配置（脱敏）+ 生效来源。"""
    stored_http = config.stored_http_proxy()
    stored_update = str(db.get_setting('update_proxy', '') or '')
    enabled = db.get_setting('global_proxy_enabled', True) is not False
    effective = config.effective_http_proxy()
    source = ('off' if not enabled else
              'panel' if stored_http else 'env' if config.HTTP_PROXY else 'none')
    return {
        'global_proxy_enabled': bool(enabled),
        'http_proxy': _masked(stored_http),
        'update_proxy': _masked(stored_update),
        'http_configured': bool(stored_http),
        'update_configured': bool(stored_update),
        'env_http_proxy': _masked(config.HTTP_PROXY),
        'env_update_proxy': _masked(str(os.environ.get('WB_UPDATE_PROXY') or '')),
        'effective': _masked(effective),
        'source': source,
        'probe_url': routesvc.display_probe_url(),
    }


@router.put('/settings/proxy')
def save_proxy_settings(request: Request, body: dict = Body(...),
                        user: dict = Depends(security.require_session_admin)) -> dict:
    """保存出口代理 / 更新代理。

    提交的地址里密码若是 `***`（界面回显的就是它）则沿用已存的密码；
    传空串表示清除（回落到环境变量）。
    """
    changed: list[str] = []
    if 'global_proxy_enabled' in body:
        db.set_setting('global_proxy_enabled', bool(body.get('global_proxy_enabled')))
        changed.append(f"global_proxy_enabled={bool(body.get('global_proxy_enabled'))}")
    for field, key in (('http_proxy', 'http_proxy'), ('update_proxy', 'update_proxy')):
        if field not in body:
            continue
        raw = str(body.get(field) or '').strip()
        if not raw:
            db.set_setting(key, '')
            changed.append(f'{field}=清除')
            continue
        stored = str(db.get_setting(key, '') or '')
        if routesvc.MASK in raw:
            if not stored:
                # 没存过密码时 `***` 无从还原：明确拒绝，而不是存进一个假地址
                raise HTTPException(status_code=400,
                                    detail=f'{field} 里还有 ***，请粘贴完整地址')
            raw = routesvc.keep_secret(raw, stored)
        try:
            value = routesvc.normalize_url(raw)
        except routesvc.RouteError as exc:
            raise HTTPException(status_code=400, detail=f'{field} 无效：{exc}') from exc
        db.set_setting(key, value)
        changed.append(f'{field}={_masked(value)}')
    if changed:
        security.audit(user, 'update_proxy_settings', '',
                       f'{"；".join(changed)}；来源 {client_ip(request)}')
    return get_proxy_settings(user)


@router.post('/settings/proxy/probe')
async def probe_global_proxy(user: dict = Depends(security.require_session_admin)) -> dict:
    """测当前生效的出口代理（没配就直接说清，而不是去连一个空地址）。"""
    effective = config.effective_http_proxy()
    if not effective:
        return {'ok': False, 'error': '当前没有配置出口代理（面板直连）', 'ms': 0}
    return await routesvc.probe_url(effective)
