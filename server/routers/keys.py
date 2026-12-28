"""API 密钥管理接口。"""
from __future__ import annotations

import ipaddress
import time
from urllib.parse import unquote

from anyio import from_thread
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .. import config, db, keysvc, security, upstreamsvc
from ..iputil import client_ip
from ..services import keyexport, keyimport, modelcatalog, modelmap, tencent
from ..services.realm import global_enabled

router = APIRouter(prefix='/api/keys', tags=['keys'])

# 校验失败时给用户的说明。放在写入**之前**拦，而不是存下去再说 ——
# 存坏数据的后果是「该密钥永久不可用」：`ip_matches` 对非法 CIDR 一律返回
# False（fail-closed，方向是对的），于是白名单里只要有一个写错的 CIDR，
# 这把密钥对**所有**来源 IP 都拒绝，而报错只说「不在白名单内」，
# 用户完全看不出是自己把 CIDR 写错了。宁可在这里拒掉并说清怎么写。
_CIDR_HINT = ('IP 白名单里有无法识别的条目：{bad}。\n'
              '  请写成单个 IP（1.2.3.4）或 CIDR（10.0.0.0/8）的形态。\n'
              '  留着它会让这把密钥**拒绝所有来源**（因为匹配不上任何 IP）。')


def _check_ip_allowlist(items: list[str] | None) -> None:
    """逐项校验 IP 白名单，非法即 400（附上该怎么写）。"""
    for raw in items or []:
        s = str(raw).strip()
        if not s:
            continue      # 空项由 keysvc 过滤掉，不算错
        try:
            ipaddress.ip_network(s, strict=False)
        except ValueError:
            raise HTTPException(status_code=400,
                                detail=_CIDR_HINT.format(bad=s)) from None


def _check_upstream(upstream_id: object) -> None:
    """校验密钥要绑定的上游存在（未绑定 / 默认上游 = None 或 0，直接放行）。

    为什么在这里拦而不是等转发时：绑一个不存在的 id，症状是**每一条请求都 503**
    （见 upstreamsvc.resolve_for_key 的「不静默回落」），而管理员在界面上看到的是
    「密钥建好了」。建的时候就报 400，比事后对着 503 排查便宜得多。

    默认上游（id=None）不是数据库里的一行，所以显式放过——它是合法取值。
    """
    if upstream_id in (None, '', 0, '0'):
        return
    if upstreamsvc.get_upstream(upstream_id) is None:
        raise HTTPException(status_code=400,
                            detail=f'选定的上游不存在（id={upstream_id}），它可能已被删除')


def _check_name(name: str | None) -> None:
    """名称不能只有空白。

    否则列表里会出现一行「没有名字」的密钥，管理员认不出它是干什么的、
    也不知道是自己误操作建的（实测可以建出一把 name='   ' 的密钥）。
    """
    if name is not None and not str(name).strip():
        raise HTTPException(status_code=400, detail='密钥名称不能只有空格')


def _check_custom_token_allowed(token: str) -> None:
    """自定义密钥形态的入口闸门（issue #447）。

    两道关：
      1. **部署级开关** `WB_KEY_CUSTOM_ENABLED`（默认关闭）。默认部署只有 `wbk_`
         随机串 —— 这是既有安全预期，自定义形态是显式选择加入的能力。
      2. **唯一性**：撞了已有密钥直接 409。按哈希判（明文不参与比对）。

    形态本身（长度 / 字符集 / 弱口令）的校验在 `keysvc._norm_custom_token`，
    那里同时被 `create_key` 直接调用 —— 即使绕过本路由，也跳不过校验。
    """
    if not config.KEY_CUSTOM_ENABLED:
        raise HTTPException(
            status_code=403,
            detail='自定义密钥形态未启用：请设置环境变量 WB_KEY_CUSTOM_ENABLED=1 后重启',
        )
    try:
        normalized = keysvc._norm_custom_token(token)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if keysvc.token_exists(normalized):
        raise HTTPException(status_code=409, detail='这个密钥已被占用，请换一个')


class KeyIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    # 绑定的上游（多上游 / 分组隔离）：null / 0 / 省略 = 默认上游。
    # 类型是 int 而不是 str：界面上是下拉选 id，存成整数才能在外键式查询里用。
    upstream_id: int | None = None
    expires_at: int | None = None
    max_ips: int = 0
    ip_allowlist: list[str] = Field(default_factory=list)
    models: list[str] = Field(default_factory=list)
    quota: int = 0
    # 积分额度（issue #27）：0 = 不限。与 token 额度各自独立，任一超限即拒绝。
    # 用 float：上游 credit 是小数（如 0.05 表示按倍率扣费）。
    quota_credit: float = 0
    # 每日 token 限额：0 = 不限。与总额度 quota 各自独立，按本地日期每天 0 点恢复。
    daily_quota: int = Field(default=0, ge=0)
    # 0 沿用部署默认值；正数覆盖默认值，仍受网关总上限约束。
    rpm_limit: int = Field(default=0, ge=0, le=config.MAX_RPM, strict=True)
    # 版本归属：'' = 不限制（存量密钥的形态）。非 cn/global 的值由
    # keysvc._norm_realm 归一化成 ''——不报错，免得旧前端（不带该字段）被拒。
    realm: str = Field(default='', max_length=16)
    # 自定义密钥形态（issue #447）：填了就原样使用（仍过归一化 + 弱密钥拦截），
    # 不填 = 默认 `wbk_` + 随机串。需要一个部署级开关才生效（见 WB_KEY_CUSTOM_ENABLED）。
    custom_token: str | None = None


class KeyPatch(BaseModel):
    name: str | None = None
    # 显式传 null 是**允许**的：把密钥改回默认上游（与 realm 同口径）。
    upstream_id: int | None = None
    enabled: bool | None = None
    expires_at: int | None = None
    max_ips: int | None = None
    ip_allowlist: list[str] | None = None
    models: list[str] | None = None
    quota: int | None = None
    quota_credit: float | None = None
    daily_quota: int | None = Field(default=None, ge=0)
    rpm_limit: int = Field(default=0, ge=0, le=config.MAX_RPM, strict=True)
    realm: str | None = None


class WhitelistCheckIn(BaseModel):
    models: list[str] = Field(default_factory=list)
    realm: str = Field(default='', max_length=16)


@router.post('/check-models')
def check_models(body: WhitelistCheckIn,
                 user: dict = Depends(security.current_user)) -> dict:
    """检查模型白名单里哪些名字**匹配不到已知模型**（issue #46 的可选做法 2）。

    为什么要有个接口而不是前端自己比对：判据必须与调用侧**同一份**
    （`keysvc._bare_model` 的去 `cn:` 前缀、保留 `global:` 口径）。前端再实现
    一遍就是第二份事实来源，迟早漂移——而"两处口径不一致"正是 issue #46 的成因。

    **拿不到清单时不猜**（两种粒度）：

      · 两份清单都拿不到 → `checked: false`，前端如实显示「暂时无法校验」；
      · 只有一份拿得到 → **只判那一版的条目**，另一版的条目原样放过。因为两个版本
        的清单是分开取的，拿国内版清单去判 `global:xxx` 必然判成"找不到"——那是
        假警报，用户会去改一个本来正确的名字（比不提示更糟）。

    校验刻意**只读缓存、不发网络**：它挂在输入框失焦上，不该让一次上游慢响应把
    交互拖住；而且校验失败是可接受的（下次再看），打上游失败反而更糟。
    """
    names = [str(x).strip() for x in body.models if str(x).strip()]
    if not names:
        return {'checked': True, 'unknown': []}

    # 两个版本的清单**分别取、分别判**（见 docstring 里的假警报说明）
    known_by_realm: dict[str, set[str] | None] = {
        r: modelcatalog.cached_ids(r) for r in ('cn', 'global')
    }
    if all(v is None for v in known_by_realm.values()):
        return {'checked': False, 'unknown': [],
                'reason': '暂时读不到模型清单（去「模型」页刷新一次再回来）'}

    # 只认真实别名：兜底那条（`*`）不是模型名，不该被当成"用户写的白名单项是对的"。
    aliases = modelmap.aliases(db.get_setting('model_map', {}) or {})
    unknown = keysvc.unknown_whitelist_entries(names, known_by_realm, aliases)
    return {'checked': True, 'unknown': unknown}


@router.get('')
def list_keys(user: dict = Depends(security.current_user)) -> list[dict]:
    return keysvc.list_keys()


@router.post('')
def create_key(body: KeyIn, request: Request,
               user: dict = Depends(security.require_admin)) -> dict:
    _check_name(body.name)
    _check_ip_allowlist(body.ip_allowlist)
    _check_upstream(body.upstream_id)
    if body.custom_token:
        _check_custom_token_allowed(body.custom_token)
    try:
        created = keysvc.create_key(
            name=body.name,
            expires_at=body.expires_at,
            max_ips=body.max_ips,
            ip_allowlist=body.ip_allowlist,
            models=body.models,
            quota=body.quota,
            realm=body.realm,
            quota_credit=body.quota_credit,
            daily_quota=body.daily_quota,
            rpm_limit=body.rpm_limit,
            upstream_id=body.upstream_id,
            custom_token=body.custom_token,
        )
    except keysvc.TokenConflict as exc:
        # 唯一索引兜底命中（并发创建同一 token）：与预检查同样是 409
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        # 形态/弱口令问题（含绕过路由直接调用 keysvc 的内部路径）
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # 密钥是拿额度用的凭证，发放必须留痕（含来源 IP）
    upstream_name = '默认上游'
    if created.get('upstream_id'):
        row = upstreamsvc.get_upstream(created['upstream_id'])
        upstream_name = row['name'] if row else f"#{created['upstream_id']}（已删除）"
    ip = client_ip(request)
    security.audit(user, 'create_key', str(created.get('name') or ''),
                   f"id={created.get('id')}；上游={upstream_name}；RPM={body.rpm_limit}；来源 {ip}", ip=ip)
    return created


@router.patch('/{key_id}')
def update_key(key_id: int, body: KeyPatch, request: Request,
               user: dict = Depends(security.require_admin)) -> dict:
    # 只校验本次真的提交了的字段（PATCH 是部分更新，`exclude_unset` 语义）
    patch = body.model_dump(exclude_unset=True)
    if 'name' in patch:
        _check_name(patch['name'])
    if 'ip_allowlist' in patch:
        _check_ip_allowlist(patch['ip_allowlist'])
    if 'upstream_id' in patch:
        _check_upstream(patch['upstream_id'])
    updated = keysvc.update_key(key_id, patch)
    if not updated:
        raise HTTPException(status_code=404, detail='密钥不存在')
    if 'rpm_limit' in patch:
        ip = client_ip(request)
        security.audit(user, 'update_key_rpm', str(key_id), f'RPM={body.rpm_limit}；来源 {ip}', ip=ip)
    return updated


@router.get('/{key_id}/usage')
def key_usage(key_id: int, user: dict = Depends(security.current_user)) -> dict:
    """单把密钥的额度与已用明细（issue #531）。

    之前要判断「一个用户还剩多少」只能拉 `/api/keys` 全量列表再筛选；
    这里按 id 直接返回同一把 key 的公开字段，并附上 remaining_* 便于消费。
    不含明文 token（明文仍只走创建响应与 reveal）。
    """
    key = keysvc.get_key(key_id)
    if not key:
        raise HTTPException(status_code=404, detail='密钥不存在')
    quota_credit = float(key.get('quota_credit') or 0)
    used_credit = float(key.get('used_credit') or 0)
    quota = int(key.get('quota') or 0)
    used_tokens = int(key.get('used_tokens') or 0)
    daily_quota = int(key.get('daily_quota') or 0)
    daily_used = int(key.get('daily_used_tokens') or 0)
    out = dict(key)
    out.update({
        'remaining_credit': (round(max(0.0, quota_credit - used_credit), 2)
                             if quota_credit > 0 else None),
        'remaining_tokens': (max(0, quota - used_tokens) if quota > 0 else None),
        'daily_remaining_tokens': (max(0, daily_quota - daily_used)
                                   if daily_quota > 0 else None),
    })
    return out


@router.post('/{key_id}/reset-usage')
def reset_usage(key_id: int, user: dict = Depends(security.require_admin)) -> dict:
    # 不存在的 id 应报 404，而不是静默成功：否则前端会提示「已重置」，
    # 而实际什么都没发生（密钥可能已被别人删掉，页面上却看着还在）。
    if not keysvc.reset_usage(key_id):
        raise HTTPException(status_code=404, detail='密钥不存在')
    return {'ok': True}


@router.post('/{key_id}/reveal')
def reveal_key(key_id: int, request: Request,
               user: dict = Depends(security.require_admin)) -> dict:
    """取回一把已创建密钥的明文（「再复制一次」）。

    为什么要单独一条接口、而不是把它加进列表：列表**只读账号（viewer）也能调**，
    而明文是能用完额度的凭证 —— 直接下发等于把只读账号升格成「能看到所有密钥」。
    这里要求会话管理员，且每次都留审计：谁在什么时候看过哪把钥匙，事后查得到。

    `require_admin`（会话管理员）而不是 `require_session_admin`：与「建 / 改 / 删
    密钥」同一档权限，读明文不该比改密钥更宽松。

    取不回明文时回 409 并**说清怎么办**：盲区是「本列引入前建的存量密钥」，
    它们那时只存了哈希。这里不能回空串让界面复制出一个空文本。
    """
    found = keysvc.reveal_key(key_id)
    if found is None:
        raise HTTPException(status_code=404, detail='密钥不存在')
    if not found['key']:
        raise HTTPException(
            status_code=409,
            detail=('这把密钥创建于「面板保存明文」之前的版本，库中只有它的哈希，'
                    '无法再取回完整密钥。需要继续使用的话，请新建一把并替换掉'
                    '（旧密钥会继续有效，确认客户端都换完后再停用它）。'),
        )
    # 审计只记**哪一把**（id / 名称 / 前缀），绝不记明文本身。
    security.audit(user, 'reveal_key', f'{key_id} {found["name"]}'.strip(),
                   f'前缀={found["prefix"]}；来源 {client_ip(request)}')
    return found


@router.delete('/{key_id}')
def delete_key(key_id: int, request: Request,
               user: dict = Depends(security.require_admin)) -> dict:
    if not keysvc.delete_key(key_id):
        raise HTTPException(status_code=404, detail='密钥不存在')
    security.audit(user, 'delete_key', str(key_id), f'来源 {client_ip(request)}')
    return {'ok': True}


class ExportIn(BaseModel):
    """客户端主动提交密钥原文。可选版本只能收窄密钥权限。"""
    client: str = Field(max_length=16)
    token: str = Field(min_length=1)
    realm: str = Field(default='', max_length=16)
    # cc-switch 还要指定应用；ZCode 忽略该字段
    app: str = Field(default='', max_length=16)
    # 面板对外地址（可选）。留空则按本次请求推导。
    base_url: str = Field(default='', max_length=256)
    provider_name: str = Field(default='', max_length=64)
    # 模型清单（可选）。留空则按密钥白名单 / 目录缓存 / 实时拉取推导，见 _export_models
    models: list[str] = Field(default_factory=list)
    default_model: str = Field(default='', max_length=128)


def _derive_base_url(request: Request, override: str) -> str:
    """面板对外地址：优先显式传入，否则按请求推导。

    推导用 `request.base_url`（Starlette 会看 X-Forwarded-* 头），
    子路径部署时再补上 `config.BASE_PATH`——否则生成的 baseUrl 会缺前缀，
    客户端调用全部 404。
    """
    from .. import config as _config
    if override.strip():
        return override.strip().rstrip('/')
    base = str(request.base_url).rstrip('/')
    if _config.BASE_PATH and not base.endswith(_config.BASE_PATH):
        base += _config.BASE_PATH
    return base


def _empty_models_detail(realm: str, result: dict | None) -> str:
    """模型清单为空时给**可照做**的说明（区分两种成因，见 `_export_models`）。

    为什么要分开：用户要做的事完全不同——「没有账号」得先去「账号」页加账号
    （该版本下一个模型都调不了，光填白名单绕不过去），「拉取失败」则只需稍后
    重试或手填白名单。合成一句「模型清单为空」，用户只能靠猜，且容易误以为是
    密钥出了问题（实测就有人因此把密钥删掉重建，白折腾一遍）。
    """
    label = '国际版' if realm == 'global' else '国内版'
    errors = [str(e) for e in ((result or {}).get('errors') or [])]
    if any('没有可用的' in e for e in errors):
        return (f'面板当前没有可用的{label}账号，无法得知该版本有哪些模型。'
                f'请先到「账号」页添加一个{label}账号，'
                f'或在这把密钥里填写模型白名单后重试。')
    return (f'暂时取不到{label}模型清单（已尝试实时拉取）。'
            f'请稍后重试，或在这把密钥里填写模型白名单。')


async def _bound_chat_models(group: dict, realm: str) -> list[str]:
    """只向这把密钥绑定的组查询一次。远端只接收其自己的服务密钥。"""
    from ..services import grouppool
    from .gateway import _upstream_headers

    local = upstreamsvc.uses_local_group_pool(group)
    options = {'realm': realm} if local else {'follow_redirects': False}
    headers = {} if local else _upstream_headers(group)
    async with grouppool.upstream_client(group, 30, connect=3) as client:
        response = await client.get(f'{group["base_url"]}/v1/models', headers=headers, **options)
    if response.status_code != 200:
        return []
    payload = response.json()
    if (not isinstance(payload, dict) or payload.get('error') or payload.get('success') is False
            or payload.get('code') not in (None, 0, '0', 200, '200')
            or not isinstance(payload.get('data'), list)):
        return []
    return [item['id'] for item in payload['data']
            if isinstance(item, dict) and not item.get('disabled')
            and isinstance(item.get('id'), str) and item['id'].strip()
            and modelcatalog._belongs(item, realm) and not modelcatalog._generation_kind(item)]


def _export_models(body: ExportIn, realm: str, key: dict) -> list[str]:
    """显式模型与密钥白名单无需访问目录。仅缺省时按密钥分组读取模型。"""
    group = None
    if key.get('upstream_id'):
        try:
            group = upstreamsvc.resolve_for_key(key)
        except upstreamsvc.UpstreamUnavailable as exc:
            raise HTTPException(status_code=409, detail=exc.public_message) from None

    # 国际版开关只控制本机账号。独立远端的启停由它自己的网关决定。
    if (realm == 'global' and not global_enabled()
            and (not group or upstreamsvc._same_base(group['base_url'], config.WB2API_BASE))):
        raise HTTPException(status_code=409, detail='国际版已停用，请先检查上游版本设置')
    requested = body.models or key.get('models') or []
    if requested:
        return list(requested)
    if body.default_model.strip():
        return [body.default_model]

    if group:
        try:
            # 同步路由运行在 AnyIO 工作线程里。回到主循环，复用本地组的并发保护。
            models = from_thread.run(_bound_chat_models, group, realm)
        except Exception:
            # 代理和上游错误可能包含凭据，不返回原文。
            models = []
        if models:
            return models
        raise HTTPException(status_code=409, detail='取不到绑定分组的聊天模型，请检查分组或填写密钥模型白名单')

    cached = modelcatalog.cached_ids(realm, chat_only=True)
    result = None
    if cached is None:
        result = modelcatalog.fetch_ids_blocking(realm)
        cached = modelcatalog.cached_ids(realm, chat_only=True)
    if cached:
        return sorted(cached)
    if (result or {}).get('models'):
        raise HTTPException(status_code=409, detail='当前版本没有可用的聊天模型')
    raise HTTPException(status_code=409, detail=_empty_models_detail(realm, result))


def _scoped_models(body: ExportIn, key: dict, realm: str, aliases: set[str],
                   mapping: dict, *, scoped: bool) -> list[str]:
    """白名单按客户端请求名判，版本与模型类型按实际路由目标判，和网关一致。"""
    picked: dict[str, str] = {}
    # 手填白名单没有目录标签。还需排除已知的短名视频模型（如 kling-v3-t2v）。
    media_ids = {m['id'] for m in modelcatalog.builtin_media_models(realm)}
    for raw in _export_models(body, realm, key):
        name = raw.strip() if isinstance(raw, str) else ''
        if not name or not name.isprintable() or keysvc._strip_realm_prefix(name) == '*':
            continue
        wire = keyexport.gateway_model_id(name, realm, aliases=aliases)
        if not keysvc.model_allowed(key, wire):
            if body.models:
                raise HTTPException(status_code=400, detail='所选模型不在密钥白名单内')
            continue
        target = modelmap.target_for(mapping, wire)
        actual = db.realm_of_model(target)
        if scoped and actual != realm:
            continue
        if (tencent.generation_kind_of(target, [])
                or (actual == realm and keysvc._strip_realm_prefix(target) in media_ids)):
            continue
        picked.setdefault(wire, name)

    if not picked:
        raise HTTPException(status_code=409, detail='密钥在所选版本没有可用的聊天模型，请检查白名单和模型映射')
    if body.default_model.strip():
        chosen = keyexport.gateway_model_id(body.default_model, realm, aliases=aliases)
        if chosen not in picked:
            raise HTTPException(status_code=400, detail='默认模型必须来自当前允许的聊天模型')
        return [picked.pop(chosen), *picked.values()]
    return list(picked.values())


def _normalise_client(raw: str, *, local: bool = False) -> str:
    client = str(raw or '').strip().lower()
    supported = keyimport.CLIENTS if local else keyexport.CLIENTS
    if client not in supported:
        raise HTTPException(status_code=400,
                            detail=f'client 必须是 {supported} 之一')
    return client


def _normalise_app(client: str, raw: str) -> str:
    """cc-switch 必须指明写到哪个应用；ZCode 只有一个身份，忽略该字段。"""
    if client != 'ccswitch':
        return ''
    app = str(raw or '').strip().lower()
    if app not in keyexport.CCSWITCH_APPS:
        raise HTTPException(
            status_code=400,
            detail=f'cc-switch 必须指定 app（{keyexport.CCSWITCH_APPS}）')
    return app


def _config_context(body: ExportIn, request: Request) -> dict:
    """导出与导入共用的参数解析：版本、面板地址、供应商名、模型清单。

    两条路共用同一份，是为了让「导出的能用、导入的不能用」这种漂移没有机会
    出现——客户端配置的字段口径（尤其 base url 带不带 `/v1`，见 keyexport
    的模块说明）在复制粘贴中最容易走样，只留一份就不存在走样。
    """
    resolved = keysvc.resolve(body.token)
    native = body.client.strip().lower() in keyexport.NATIVE_FILES
    # 原有 cc-switch/ZCode 支持管理员手工转换外部令牌。新目标只导出可用的面板密钥。
    if native and (not resolved or not resolved.get('id')):
        raise HTTPException(status_code=403, detail='找不到可导出的面板密钥')
    key = resolved or {}
    if not key.get('enabled', True) or (key.get('expires_at') and key['expires_at'] <= time.time()):
        raise HTTPException(status_code=403, detail='密钥已停用或过期，无法导出配置')
    bound = keysvc._norm_realm(key.get('realm'))
    selected = body.realm.strip().lower()
    if selected and selected not in keyexport.REALM_PREFIX:
        raise HTTPException(status_code=400, detail='请选择国内版或国际版')
    if bound and selected and bound != selected:
        raise HTTPException(status_code=400, detail='所选版本与密钥限定的版本不一致')
    realm = selected or bound or 'cn'
    mapping = modelmap.load(db.get_setting('model_map', {}))
    aliases = set(mapping) - {modelmap.FALLBACK_KEY}
    try:
        base_url = keyexport.gateway_base_url(_derive_base_url(request, body.base_url))
        name = body.provider_name.strip() or f"WorkBuddy {key.get('name') or 'key'}"
        if not name.isprintable() or body.token in unquote(base_url):
            raise ValueError('供应商名称或面板地址无效')
        models = _scoped_models(body, key, realm, aliases, mapping, scoped=bool(native or selected or bound))
        if native and any(body.token in value for value in (name, *models)):
            raise ValueError('供应商或模型名称中不能包含密钥')
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {
        'resolved': resolved, 'realm': realm, 'base_url': base_url, 'name': name,
        'models': models, 'aliases': aliases, 'prefix': str(key.get('prefix') or 'manual'),
    }


def _client_settings(*, client: str, app: str, token: str, ctx: dict,
                     provider_id: str) -> dict:
    """本机导入与只读导出共用同一份版本、模型与别名选择。"""
    if client == 'opencode':
        return keyexport.to_opencode(
            token=token, base_url=ctx['base_url'], name=ctx['name'], provider_id=provider_id,
            models=ctx['models'], realm=ctx['realm'], aliases=ctx['aliases'])
    if client == 'claude-code':
        return keyexport.to_claude_code(token=token, base_url=ctx['base_url'], model=_main_model(ctx))
    if client == 'ccswitch':
        return keyexport.to_ccswitch(
            token=token, base_url=ctx['base_url'], app=app, name=ctx['name'],
            models=ctx['models'], realm=ctx['realm'], aliases=ctx['aliases'])
    if client != 'zcode':
        raise ValueError('不支持的客户端')
    return keyexport.to_zcode(
        token=token, base_url=ctx['base_url'], name=ctx['name'],
        # 用密钥前缀做 providerId：同一把密钥重复导入时能对上同一个供应商
        # （upsert 而非追加），前缀本身就是公开信息。
        provider_id=provider_id, models=ctx['models'], realm=ctx['realm'],
        aliases=ctx['aliases'])


@router.post('/export')
def export_key(body: ExportIn, request: Request,
               user: dict = Depends(security.require_admin)) -> dict:
    """导出客户端 JSON 片段。只接受调用方提交的密钥，不读取或写入客户端文件。"""
    client = _normalise_client(body.client)
    app = _normalise_app(client, body.app)
    ctx = _config_context(body, request)
    provider_id = f"workbuddy-{ctx['prefix']}"
    if client == 'opencode':
        # 不把密钥放入主模型标识。不同密钥与版本的配置可独立合并。
        provider_id = f"workbuddy-{ctx['realm']}-{ctx['resolved']['id']}"

    try:
        settings = _client_settings(client=client, app=app, token=body.token,
                                    ctx=ctx, provider_id=provider_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    if client in keyexport.NATIVE_FILES:
        payload = {'settings_config': settings, 'filename': keyexport.NATIVE_FILES[client]}
    elif client == 'ccswitch':
        payload = {'app_type': app, 'settings_config': settings}
    else:
        payload = {'provider': settings}

    # 导出会把明文密钥交给客户端，属敏感操作：留痕（不记密钥本身）
    audit_id = str(ctx['resolved']['id']) if client in keyexport.NATIVE_FILES else ctx['prefix']
    security.audit(user, 'export_key', audit_id,
                   f'client={client}；模型 {len(ctx["models"]) or 1} 个；'
                   f'来源 {client_ip(request)}')
    return {'client': client, 'base_url': ctx['base_url'], 'realm': ctx['realm'],
            'models': ctx['models'], 'name': ctx['name'], **payload}


class ImportIn(ExportIn):
    """本机导入：参数与导出完全一致，只多三个开关。

    `set_current`  —— 是否把导入的供应商设为当前；
    `mode`         —— auto（能走客户端官方深链就走）/ deeplink / direct；
    `close_running`—— 直写时，客户端正在运行就替用户关掉、写完再拉起来。
    """

    set_current: bool = False
    mode: str = 'auto'
    close_running: bool = False


IMPORT_MODES = ('auto', 'deeplink', 'direct')

# 拒绝写入的原因码 → HTTP 状态。`not_installed` 是 404（本机没有这个东西），
# 其余是 409（当前状态不允许，改完状态可以重试）——状态码本身就该能表达
# 「这个错误重试有没有意义」。
_REFUSAL_STATUS = {'not_installed': 404, 'client_running': 409,
                   'cannot_detect': 409, 'bad_format': 409,
                   'cannot_stop': 409, 'deeplink_unavailable': 409,
                   'cannot_open': 409}


def _is_loopback(request: Request) -> bool:
    try:
        return ipaddress.ip_address(client_ip(request)).is_loopback
    except ValueError:
        return False


def _require_local_caller(request: Request) -> None:
    """本机导入的两道前置门：开关已开 + 调用方来自本机。"""
    if not config.LOCAL_IMPORT_ENABLED:
        raise HTTPException(
            status_code=403,
            detail='本机导入未启用。它会把密钥直接写进本机的 cc-switch / ZCode '
                   '配置，故默认关闭：请在面板的 .env 里设 WB_LOCAL_IMPORT=1 '
                   '后重启面板。')
    if not _is_loopback(request):
        raise HTTPException(
            status_code=403,
            detail='本机导入只允许从面板所在的机器访问（请用 '
                   'http://127.0.0.1:<面板端口> 打开面板）。远程部署请改用'
                   '「导出配置」手动导入——在服务器上写 cc-switch / ZCode 的'
                   '配置不会影响你本机的客户端。')


@router.get('/import-local/status')
def import_local_status(request: Request,
                        user: dict = Depends(security.require_admin)) -> dict:
    """本机导入的可用状态（**只读**，供界面提前提示，免得点完才知道不行）。

    开关关着时也返回 200（`enabled: false`）而不是 403：界面要能据此**隐藏**
    这一块，报错会让用户以为是故障。
    """
    if not config.LOCAL_IMPORT_ENABLED:
        return {'enabled': False, 'local_caller': _is_loopback(request),
                'clients': []}
    local = _is_loopback(request)
    return {
        'enabled': True,
        'local_caller': local,
        # 远程访问时不去探测服务器上的客户端：那与用户本机无关，
        # 报出来只会让人误以为"已安装、可以导入"。
        'clients': keyimport.status_all() if local else [],
    }


@router.get('/import-local/detect')
def import_local_detect(request: Request, client: str = 'ccswitch',
                        deep: bool = True,
                        user: dict = Depends(security.require_admin)) -> dict:
    """自动检测客户端装在哪（面板的「自动检测」按钮调它）。

    为什么需要它：客户端装在哪台机器上完全看用户——绿色版可能解压在
    `E:\\cc swich\\`（目录名还拼错了），安装版在 `%LOCALAPPDATA%\\Programs\\…`。
    写死任何一个都会在别人机器上失效。检测顺序是"可信度从高到低"：环境变量覆盖
    → 正在跑的进程 → 注册表里的协议处理器（`ccswitch://` 指向谁）→ 上次的结果
    → 常见安装位 →（`deep=true` 时）受限扫描。命中就缓存到面板数据目录。

    只读文件系统与注册表，不写用户的任何配置——写盘只发生在 `/import-local`。
    """
    _require_local_caller(request)
    return keyimport.detect(_normalise_client(client, local=True), deep=bool(deep))


@router.post('/import-local')
def import_local(body: ImportIn, request: Request,
                 user: dict = Depends(security.require_admin)) -> dict:
    """把刚创建的密钥**写进本机**的 cc-switch / ZCode 配置（提案 §9.3）。

    与 `/export` 共用 `_client_settings`，两条路产出的配置完全一致。

    **两条导入路径**（见 keyimport 模块开头）：

      · `deeplink`（首选）：把配置拼成 cc-switch 官方的 `ccswitch://v1/import`
        链接交给操作系统。客户端自己校验、入库、弹确认框——我们既不用关它，
        也不用赌它的表结构（`endpointAutoSelect` 之类语义未公开的开关就绕开了）。
      · `direct`（回退）：直接改它的配置/数据库。写入那一刻客户端必须是退出的，
        所以会在 `client_closed` 里把"关掉—写完—拉起来"这一串做掉。

    `mode='auto'`（默认）时能走深链就走深链。

    **刻意不回显密钥**：明文只在「创建密钥」那一次响应里出现，这一条能少一个
    泄露面就少一个（深链走的是同一条原则——链接只在内存里拼，不进响应体）。

    **重复导入是 upsert**：provider id 由密钥前缀推导（见 keyimport），
    同一把密钥反复导入只更新那一项，不会在客户端里堆出一串同名供应商。
    """
    _require_local_caller(request)
    mode = str(body.mode or 'auto').strip().lower()
    if mode not in IMPORT_MODES:
        raise HTTPException(status_code=400,
                            detail=f'mode 必须是 {IMPORT_MODES} 之一，收到 {mode!r}')
    client = _normalise_client(body.client, local=True)
    app = _normalise_app(client, body.app)
    ctx = _config_context(body, request)
    provider_id = (f"workbuddy-{ctx['prefix']}" if client == 'zcode'
                   else keyimport.ccswitch_provider_id(ctx['prefix'], app))

    try:
        settings = _client_settings(client=client, app=app, token=body.token,
                                    ctx=ctx, provider_id=provider_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    # 端点行的 URL 与 settings_config 的 base url 保持同一族
    # （claude 根地址、codex 带 /v1）：实测 cc-switch 现有 provider
    # 就是「端点 = base url 去尾斜杠」，两处不一致会被当成配错了。
    endpoint_url = (keyexport.anthropic_base_url(ctx['base_url'])
                    if app == 'claude' else ctx['base_url'])

    use_deeplink = (client == 'ccswitch' and mode in ('auto', 'deeplink')
                    and keyimport.deeplink_supported('ccswitch'))
    if mode == 'deeplink' and not use_deeplink:
        raise HTTPException(
            status_code=409,
            detail='这台机器用不了客户端官方的深链导入（只支持 cc-switch，'
                   '且它得注册过 ccswitch:// 协议）。请改用「导出配置」手动导入，'
                   '或把导入方式切回「自动」。')

    lifecycle = None
    try:
        if use_deeplink:
            result = keyimport.import_ccswitch_deeplink(
                app=app, name=ctx['name'], settings_config=settings,
                token=body.token, base_url=endpoint_url,
                model=_main_model(ctx), set_current=body.set_current)
        else:
            # 直写：写盘那一刻客户端必须是退出的，否则它随后的保存会整份覆盖。
            with keyimport.client_closed(client,
                                         close_running=body.close_running) as lc:
                if client == 'ccswitch':
                    result = keyimport.import_ccswitch(
                        settings_config=settings, app=app, name=ctx['name'],
                        provider_id=provider_id, endpoint_url=endpoint_url,
                        set_current=body.set_current)
                else:
                    result = keyimport.import_zcode(
                        fragment=settings, set_current=body.set_current)
            lifecycle = lc.as_dict()
    except keyimport.ImportRefused as exc:
        raise HTTPException(status_code=_REFUSAL_STATUS.get(exc.reason, 409),
                            detail=exc.message) from None

    method = 'deeplink' if use_deeplink else 'direct'
    # 写用户本机的凭据文件（或把凭据交给客户端）与导出同级敏感：审计里同样不记密钥。
    security.audit(user, 'import_key_local', ctx['prefix'],
                   f'client={client}{"/" + app if app else ""}；{method}；'
                   f'{result.get("action")}；模型 {len(ctx["models"]) or 1} 个；'
                   f'来源 {client_ip(request)}')
    out = {'client': client, 'app': app, 'realm': ctx['realm'],
           'base_url': ctx['base_url'], 'model_count': len(ctx['models']) or 1,
           'method': method, 'lifecycle': lifecycle}
    out.update(result)
    return out


def _main_model(ctx: dict) -> str:
    """这次配置实际用的主模型（走深链时要把它塞进 URL，口径必须和配置里一致）。"""
    try:
        return keyexport.first_model(ctx['models'], ctx['realm'], aliases=ctx['aliases'])
    except ValueError:
        return ''
