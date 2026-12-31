"""代理线路表（代理池）：读写上游 `config.json` 里的 `proxies` 段。

方案参照 Antigravity-Manager 的代理池：**池 + 权重 + 启用开关 + 账号单绑定 + 全局兜底**
（其 `ProxyPoolSettings` / `ProxyBindingManager`）。要点：

  · 线路表 = 池：每条有 `url` / `weight` / `enabled`；
  · **每个账号最多绑一条**线路，不绑 = 跟随池策略（见 `config.resolve_account_proxy`）；
  · 「几个号共用一条出口」= 把它们绑到同一条线路；「各自一个 IP」= 各自绑不同线路
    （页面上的「自动分配 N 台」可以批量铺）；
  · 池开关 / 策略 / 间隔存在面板设置里（`config.proxy_pool_config`）。

三条必须守住的性质：

1. **只动 `proxies` 段**：上游 config.json 里还有 api_key、schedule、prompt 等，
   写线路时一个键都不能碰。
2. **凭据不出网**：地址通常带用户名密码，列表一律回脱敏串（`***`）；编辑时若提交的
   仍是脱敏串，就沿用原来那份密码 —— 为了改个域名不必重新输密码。
3. **删除 / 改名要管绑定**：绑着它的账号在它消失后会直接失败（按设计不静默换出口），
   所以这两条路径要把绑定一并处理，并回报影响了几台账号。
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import re
import sqlite3
import time
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from urllib.parse import quote, unquote, unquote_plus, urlsplit, urlunsplit

from .. import config
from . import wb2api
from .filelock import RefreshLockBusy, account_mutation_lock, refresh_lock, upstream_config_lock
from .tencent import _atomic_write_json

# 线路名会出现在账号文件与界面上：限字母、数字与 . _ -（1~32 位）。
NAME_RE = re.compile(r'^[A-Za-z0-9._-]{1,32}$')

SCHEMES = ('http', 'https', 'socks5', 'socks5h')
MASK = '***'
# 批量导入的上限，避免误贴大文件塞满线路表。
MAX_IMPORT = 200


class RouteError(ValueError):
    """线路表相关的**用户可见**错误（路由层翻成对应状态码）。"""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _config_path() -> Path:
    return config.UPSTREAM_CONFIG


def _load() -> dict:
    path = _config_path()
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError as exc:
        raise RouteError(
            f'未找到上游配置文件 {path}。多分组部署请确认该分组的配置文件已配置，'
            f'容器部署请确认它已挂载。', 409) from exc
    except (OSError, ValueError) as exc:
        raise RouteError(f'上游配置文件无法读取：{exc}') from exc
    if not isinstance(raw, dict):
        raise RouteError('上游配置文件格式异常（顶层不是对象）')
    if raw.get('proxies') is not None and not isinstance(raw['proxies'], dict):
        raise RouteError('现有 proxies 不是线路表，请先备份并检查上游配置', 409)
    return raw


def _save(cfg: dict) -> None:
    if not cfg.get('proxies'):
        cfg.pop('proxies', None)      # 空表就把键删掉，保持文件干净（读侧两种都认）
    path = _config_path()
    try:
        _atomic_write_json(path, cfg)
    except OSError as exc:
        # 写不进去**必须**翻译成用户能处理的话（issue #341 的现场：界面上只弹
        # 一句英文 Internal Server Error，而真实原因是面板进程对该文件没有写
        # 权限 —— 只读挂载、root 属主、或 SELinux 标签）。读得到、写不了是最
        # 迷惑的一种：页面能把线路全列出来，一保存就 500。
        raise RouteError(
            f'上游配置文件写不进去：{path}（{exc}）。'
            '请确认面板进程对该文件所在目录有写权限（容器部署注意不要以 :ro 挂载），'
            '宿主机部署可执行 chown 让面板用户可写。', 409) from exc
    except ValueError as exc:
        raise RouteError(f'上游配置文件写入失败：{exc}', 409) from exc
    _prune_health(cfg.get('proxies', {}))


def routes() -> dict[str, str]:
    """线路名 → 原始地址（**含凭据**，只供服务端使用）。"""
    return config.proxy_routes()


def validate_name(name: object, *, existing: bool = False) -> str:
    value = str(name or '').strip()
    if not NAME_RE.match(value):
        raise RouteError('线路名只能是字母、数字与 . _ -（1~32 位）')
    # 直连和跟随代理池是账号选项，不能与真实线路同名。旧配置仍允许删除或改名。
    if not existing and value in config.RESERVED_PROXY_ROUTES:
        raise RouteError('该名称由系统保留，请换一个线路名')
    return value


def normalize_url(url: object) -> str:
    """校验并规范化代理地址（只校验形状，不探测可达性）。"""
    value = str(url or '').strip()
    if not value:
        raise RouteError('代理地址不能为空')
    if any(c in value for c in '\r\n\t'):
        raise RouteError('代理地址不能包含换行或制表符')
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as exc:
        raise RouteError('代理地址格式不对') from exc
    if parts.scheme not in SCHEMES:
        raise RouteError('代理地址要以 http:// https:// socks5:// 或 socks5h:// 开头')
    if not parts.hostname:
        raise RouteError('代理地址缺少主机名')
    # 保存后可能立即重启上游。两端解析器对空格和错误转义的容忍程度不同，
    # 在落盘前拒绝 Go 无法解析的主机名，提示中不回显包含密码的原始地址。
    if (any(c.isspace() or ord(c) < 32 or c in '<>"{}|\\^`' for c in parts.hostname)
            or '%' in parts.hostname and not re.fullmatch(r'[^%:]*:[^%]+%25[\w.-]+', parts.hostname)):
        raise RouteError('代理主机名含空格、无效字符或错误的转义')
    if not port:
        raise RouteError('代理地址缺少端口')
    # 校验要求端口，保存后也要能从脱敏串再次提交（包括 HTTP 80 和 HTTPS 443）。
    host = _host(parts.hostname)
    netloc = f'{_quote_userinfo(parts)}@{host}' if parts.username is not None else host
    netloc = f'{netloc}:{port}'
    return urlunsplit((parts.scheme, netloc, '', '', ''))


def _host(host: str) -> str:
    """urlsplit.hostname 不含 IPv6 两侧的方括号，重组 URL 时需要补回。"""
    return f'[{host}]' if ':' in host else host


def _restore_placeholder(text: str) -> str:
    """把被百分号编码的 `{account}` 还原成字面量（旧版会话模板的占位符）。

    用户名与地址都要经过 `quote`，而占位符一旦变成 `%7Baccount%7D` 就再也渲染不
    出来了（`config.render_route_url` 只认字面量）。列表展示同理：界面该显示用户
    当初写的那串，而不是转义后的样子。
    """
    return text.replace(quote(config.SESSION_PLACEHOLDER, safe=''), config.SESSION_PLACEHOLDER)


def _quote_userinfo(parts) -> str:  # noqa: ANN001 —— urlsplit 结果
    """用户名 / 密码按 URL 规则转义：不转义的话特殊字符会让拼回去的地址变样。"""
    user = _restore_placeholder(quote(unquote(parts.username or ''), safe=''))
    if not parts.password:
        return user
    return f'{user}:{quote(unquote(parts.password), safe="")}'


def mask_url(url: str) -> str:
    """脱敏：保留协议、用户名、主机与端口，密码换成 `***`。"""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return MASK
    if not parts.password:
        return url
    user = _restore_placeholder(quote(unquote(parts.username or ''), safe=''))
    netloc = f'{user}:{MASK}@{_host(parts.hostname or "")}'
    if port:
        netloc = f'{netloc}:{port}'
    return urlunsplit((parts.scheme, netloc, '', '', ''))


def _is_local(host: str) -> bool:
    """内网 / 本机地址（界面上标一下：当出口通常只在特殊部署里有意义）。"""
    if not host:
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return host == 'localhost' or host.endswith(('.local', '.internal', '.lan'))
    return bool(addr.is_private or addr.is_loopback or addr.is_link_local)


def describe(name: str, url: str, *, weight: int = 100, enabled: bool = True, priority: int = 0) -> dict:
    """给界面用的一条线路（凭据已脱敏）。

    `enabled` 是池里的开关：停用的线路不会被**自动挑选**（池策略跳过它），但被账号
    显式绑定时仍按「绑定优先」报错 —— 让用户知道这条线暂停了，而不是悄悄换出口。
    """
    try:
        parts = urlsplit(url)
        scheme, host, port = parts.scheme, parts.hostname or '', parts.port
        has_auth = bool(parts.password)
    except ValueError:
        scheme, host, port, has_auth = '', '', None, False
    return {
        'name': name,
        'scheme': scheme,
        'host': host,
        'port': port,
        'has_auth': has_auth,
        'masked': mask_url(url),
        'weight': int(weight),
        'priority': int(priority),
        'enabled': bool(enabled),
        'local': _is_local(host),
    }


def keep_secret(url: str, stored: str) -> str:
    """把 `***` 占位换回已知的那份密码（改地址不必重输密码）。

    只有密码字段明确保留 `***` 才复用原密码。完整粘贴无认证地址或清空密码时，
    不得把旧凭据带给新地址。仅修改权重、开关而未提交地址时由 upsert 保留原值。
    """
    try:
        incoming = urlsplit(url)
    except ValueError:
        return url
    if incoming.password != MASK:
        return url
    if not stored:
        # 没存过：`***` 无从还原，直接当作没有密码。
        return url.replace(f':{MASK}@', '@')
    try:
        known = urlsplit(stored)
    except ValueError:
        return url
    if not known.password:
        return url.replace(f':{MASK}@', '@')
    user = quote(unquote(incoming.username or known.username or ''), safe='')
    secret = quote(unquote(known.password), safe='')
    host = _host(incoming.hostname or known.hostname or '')
    try:
        port = incoming.port or known.port
    except ValueError:
        return url  # 交由 normalize_url 统一给出格式错误
    netloc = f'{user}:{secret}@{host}' + (f':{port}' if port else '')
    return urlunsplit((incoming.scheme or known.scheme, netloc, '', '', ''))


def list_routes(auth_dir: Path | None = None) -> list[dict]:
    """池里的线路列表（脱敏、按名字排序）：带权重、启用开关与绑定概览。"""
    weights = config.proxy_route_weights()
    priorities = config.proxy_route_priorities()
    enabled = config.proxy_route_enabled()
    accounts = account_rows(auth_dir)
    out: list[dict] = []
    current = routes()
    healthy = health(current)
    for name, url in sorted(current.items()):
        bound = [a for a in accounts if a['proxy'] == name and name != config.DIRECT_ROUTE]
        item = describe(name, url, weight=weights.get(name, 100),
                        enabled=enabled.get(name, True), priority=priorities.get(name, 0))
        item['probe'] = healthy.get(name)
        item['bound'] = len(bound)
        item['bound_names'] = [a['nickname'] or a['uid'] for a in bound[:3]]
        out.append(item)
    return out


def _stored_url(entry: object) -> str:
    url = entry.get('url') if isinstance(entry, dict) else entry
    return url if isinstance(url, str) and url.strip() else ''


def _route_url(raw_url: str, stored: str) -> str:
    # 兼容曾自动移除默认端口的旧配置。提交原脱敏串不应更改地址。
    if stored and raw_url == mask_url(stored):
        return stored
    if MASK in raw_url and not stored:
        raise RouteError('地址里还有 ***，请粘贴完整地址')
    # 在解析占位密码前检查，避免把未编码分隔符前的用户名和数字当成主机和端口。
    authority = raw_url.strip().partition('://')[2]
    if re.search(r'[/?#]', authority.removesuffix('/')):
        raise RouteError('地址不能带路径或参数，用户名和密码中的特殊字符需要 URL 编码')
    return normalize_url(keep_secret(raw_url, stored))


def _update_entry(table: dict, name: str, url: str, *,
                  weight: object = None, enabled: object = None,
                  priority: object = None) -> dict:
    """仅修改内存里的表。相同内容不替换文件，批量导入也只落盘一次。"""
    current = table.get(name)
    fields = current if isinstance(current, dict) else {}
    clean_weight = _validate_weight(fields.get('weight') if weight in (None, '') else weight)
    stored_priority = fields.get('priority', 0)
    if priority in (None, ''):
        try:
            clean_priority = _validate_priority(stored_priority)
        except RouteError:
            # Keep CRUD usable with a hand-edited legacy entry. The config
            # reader already treats malformed priorities as the default tier.
            clean_priority = 0
    else:
        clean_priority = _validate_priority(priority)
    if enabled in (None, ''):
        clean_enabled = fields.get('enabled', True) is not False
    elif isinstance(enabled, bool):
        clean_enabled = enabled
    else:
        raise RouteError('启用状态必须是 true 或 false')
    changed = (url != _stored_url(current)
               or clean_weight != fields.get('weight', 100)
               or clean_priority != fields.get('priority', 0)
               or clean_enabled is not fields.get('enabled', True))
    if changed:
        if clean_weight == 100 and clean_priority == 0 and clean_enabled and not isinstance(current, dict):
            table[name] = url
        else:
            entry = {**fields, 'url': url, 'weight': clean_weight,
                     'priority': clean_priority, 'enabled': clean_enabled}
            if clean_priority == 0:
                entry.pop('priority', None)
            table[name] = entry
    return {**describe(name, url, weight=clean_weight, enabled=clean_enabled,
                       priority=clean_priority), 'changed': changed}


@upstream_config_lock()
def upsert(name: object, url: object, *, weight: object = None,
           enabled: object = None, priority: object = None,
           allow_overwrite: bool = True) -> dict:
    clean_name = validate_name(name)
    cfg = _load()
    table = cfg.get('proxies') if isinstance(cfg.get('proxies'), dict) else {}
    if clean_name in table and not allow_overwrite:
        raise RouteError(f'线路 {clean_name!r} 已存在', 409)
    stored = _stored_url(table.get(clean_name))
    # 只改权重或启用状态时沿用原地址，即使该地址没有密码。
    clean_url = stored if url is None and stored else _route_url(str(url or ''), stored)
    item = _update_entry(table, clean_name, clean_url, weight=weight,
                         enabled=enabled, priority=priority)
    if item['changed']:
        cfg['proxies'] = table
        _save(cfg)
    return item


def _validate_priority(priority: object) -> int:
    if priority in (None, ''):
        return 0
    if isinstance(priority, bool) or isinstance(priority, float):
        raise RouteError('优先级必须是 -1000~1000 的整数')
    if isinstance(priority, str):
        text = priority.strip()
        if not re.fullmatch(r'[+-]?\d+', text):
            raise RouteError('优先级必须是 -1000~1000 的整数')
        priority = int(text)
    elif not isinstance(priority, int):
        raise RouteError('优先级必须是 -1000~1000 的整数')
    if not -1000 <= priority <= 1000:
        raise RouteError('优先级必须在 -1000 到 1000 之间')
    return priority


def _validate_weight(weight: object) -> int:
    if weight in (None, ''):
        return 100
    if (isinstance(weight, bool) or (isinstance(weight, float) and not weight.is_integer())
            or (isinstance(weight, str) and not weight.strip().isdecimal())):
        raise RouteError('权重必须是 1~1000 的整数')
    try:
        value = int(weight)
    except (TypeError, ValueError, OverflowError) as exc:
        raise RouteError('权重必须是 1~1000 的整数') from exc
    if not 1 <= value <= 1000:
        raise RouteError('权重必须在 1~1000 之间（越大越常被选中）')
    return value


def _affected_accounts(name: str, auth_dir: Path | None) -> list[dict]:
    """线路表全局共享，删除或改名只能处理本次选中目录内的绑定。"""
    if name == config.DIRECT_ROUTE:
        return []
    if name == config.DEFAULT_ACCOUNT_PROXY:
        raise RouteError('这条线路是新账号的默认出口，请先调整 WB_DEFAULT_ACCOUNT_PROXY', 409)
    selected = (auth_dir or config.AUTH_DIR).resolve()
    for directory in _auth_dirs(None):
        if directory.resolve() != selected and bindings(name, directory):
            raise RouteError('其他分组仍有账号绑定这条线路，请先在对应分组解除绑定再操作', 409)
    return bindings(name, selected)


def _binding_path(row: dict) -> Path:
    return wb2api._safe_file(row['file'], Path(row['dir']))


def _read_binding(row: dict) -> dict:
    """加锁后核对选中时的身份与绑定。与 list_auth_accounts 一样兼容旧版顶层 uid。"""
    raw = wb2api.read_account_file(row['file'], Path(row['dir']))
    uid = str((raw.get('account') or {}).get('uid') or raw.get('uid') or '')
    if uid != row['uid'] or str(raw.get('proxy') or '') != row['proxy']:
        raise RouteError('账号或绑定已变更，请刷新后重试', 409)
    return raw


def _save_with_bindings(cfg: dict, accounts: list[dict], new_name: str) -> int:
    """先取得全部绑定账号的续期锁再保存线路，直到最后一笔绑定写回才释放。"""
    try:
        with account_mutation_lock(*(_binding_path(row) for row in accounts)):
            for row in accounts:
                _read_binding(row)
            _save(cfg)
            # 保存后仍可能发生磁盘错误。沿用原接口报告失败数，避免误报全部成功。
            failed = 0
            for row in accounts:
                try:
                    _write_binding(row, new_name, locked=True)
                except (OSError, ValueError):
                    failed += 1
            return failed
    except RouteError:
        raise
    except RefreshLockBusy as exc:
        raise RouteError('绑定账号正在续期或修改，请稍后重试', 409) from exc
    except (OSError, ValueError) as exc:
        raise RouteError('无法锁定或核对绑定账号，请刷新后重试', 409) from exc


def delete(name: object, *, auth_dir: Path | None = None,
           clear_bindings: bool = False) -> dict:
    """删除线路。仍被账号绑着时必须显式 `clear_bindings`（路由层用 force）。

    不默认清绑定的理由：绑定被悄悄清掉 = 那些账号的出口**换了**（改成跟随池策略），
    而出口换了在风控眼里是特征变化 —— 这种事要让用户点过一次确认。
    """
    clean_name = validate_name(name, existing=True)
    with upstream_config_lock():
        bound = _affected_accounts(clean_name, auth_dir)
        if bound and not clear_bindings:
            names = '、'.join(a['nickname'] or a['uid'] for a in bound[:3])
            more = f' 等 {len(bound)} 台' if len(bound) > 3 else ''
            raise RouteError(f'仍有账号绑着这条线路（{names}{more}）——'
                             f'确认删除会让它们改为跟随池策略', 409)
        cfg = _load()
        table = cfg.get('proxies') if isinstance(cfg.get('proxies'), dict) else {}
        if clean_name not in table:
            raise RouteError(f'线路 {clean_name!r} 不存在', 404)
        del table[clean_name]
        cfg['proxies'] = table
        failed = _save_with_bindings(cfg, bound, '')
    return {'name': clean_name, 'bound_cleared': len(bound) - failed, 'bound_failed': failed}


def rename(old: object, new: object, *, auth_dir: Path | None = None) -> dict:
    """改名：绑着它的账号一并改到新名字上（不改的话那些账号会直接失败）。"""
    clean_old = validate_name(old, existing=True)
    clean_new = validate_name(new)
    if clean_old == clean_new:
        return {'name': clean_new, 'old_name': clean_old, 'bound_updated': 0,
                'bound_failed': 0, 'changed': False}
    with upstream_config_lock():
        bound = _affected_accounts(clean_old, auth_dir)
        cfg = _load()
        table = cfg.get('proxies') if isinstance(cfg.get('proxies'), dict) else {}
        if clean_old not in table:
            raise RouteError(f'线路 {clean_old!r} 不存在', 404)
        if clean_new in table:
            raise RouteError(f'线路 {clean_new!r} 已存在', 409)
        current = table.pop(clean_old)
        fields = current if isinstance(current, dict) else {}
        url = _stored_url(current)
        if not url:
            raise RouteError('原线路地址为空，请先修正地址', 409)
        priority = fields.get('priority', 0)
        if isinstance(priority, bool) or not isinstance(priority, int):
            priority = 0
        item = describe(clean_new, url,
                        weight=_validate_weight(fields.get('weight')),
                        enabled=fields.get('enabled', True),
                        priority=_validate_priority(priority))
        table[clean_new] = current
        cfg['proxies'] = table
        failed = _save_with_bindings(cfg, bound, clean_new)
    return {**item, 'old_name': clean_old, 'bound_updated': len(bound) - failed,
            'bound_failed': failed}


def _write_binding(row: dict, name: str, *, locked: bool = False) -> None:
    """把账号的绑定写回账号文件（空串 = 解除绑定，跟随池策略）。

    顺带清掉上一版留下的 `proxy_pool`（那版按「多绑」设计，字段留着会让人以为
    还有效）；`proxy_session` **保留**：旧版 `{account}` 模板地址还靠它认会话名，
    清掉就等于给那个账号换一个出口 IP。
    """
    path = _binding_path(row)
    # 改名、删除已一次取得全部锁，跨进程续期锁不可重入。
    with nullcontext() if locked else account_mutation_lock(path):
        before = path.lstat()
        raw = _read_binding(row)
        if name:
            raw['proxy'] = name
        else:
            raw.pop('proxy', None)
        raw.pop('proxy_pool', None)
        _atomic_write_json(path, raw, expected=before)


def _binding_route(name: object, *, bound: bool) -> str:
    clean_name = validate_name(name)
    enabled = config.proxy_route_enabled()
    if clean_name not in enabled:
        raise RouteError(f'线路 {clean_name!r} 不存在', 404)
    if bound and not enabled[clean_name]:
        raise RouteError('这条线路已停用，请先启用后再分配账号', 409)
    return clean_name


def _bind_rows(name: str, rows: list[dict], *, bound: bool = True) -> dict:
    """保留选中账号的目录、文件名和身份快照，不按文件名重新匹配其他目录。"""
    changed = 0
    skipped: list[str] = []
    for row in rows:
        if bound and row['proxy'] == name:
            continue
        if not bound and row['proxy'] != name:
            continue
        try:
            _write_binding(row, name if bound else '')
            changed += 1
        except RefreshLockBusy:
            skipped.append(f'{row["nickname"] or row["uid"]}：正在续期或修改，请稍后重试')
        except (OSError, ValueError):
            skipped.append(f'{row["nickname"] or row["uid"]}：账号已变更或写入失败，请刷新后核对')
    return {'updated': changed, 'skipped': skipped, 'name': name, 'bound': bound}


@upstream_config_lock()
def set_binding(name: object, files: list[str], *, auth_dir: Path | None = None,
                bound: bool = True) -> dict:
    """把一批账号绑定到这条线路（`bound=False` 则解除，改为跟随池策略）。

    每个账号最多一条：绑定就是覆盖它原来的那条（界面上「默认（跟随策略）」即解除）。
    """
    if not isinstance(bound, bool):
        raise RouteError('bound 必须是 true 或 false')
    clean_name = _binding_route(name, bound=bound)
    wanted = set(files)
    rows = [row for row in account_rows(auth_dir or config.AUTH_DIR) if row['file'] in wanted]
    return _bind_rows(clean_name, rows, bound=bound)


@upstream_config_lock()
def auto_assign(name: object, count: int, *, auth_dir: Path | None = None,
                include_bound: bool = False) -> dict:
    """把 N 台账号自动绑到这条线路（挑人规则写死在这里，别让它漂移）。

    默认只选未绑定、未手动停用的账号，数量不足也不改动其他账号的出口。
    仅显式 include_bound=true 时才允许按昵称、uid 顺序补入其他线路的账号。
    已经绑着这条线路的账号不算候选（count 是「再绑几台」）。
    """
    if not isinstance(include_bound, bool):
        raise RouteError('include_bound 必须是 true 或 false')
    if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
        raise RouteError('要分配的数量必须是正整数')
    if count > 1000:
        raise RouteError('一次最多分配 1000 台（再多请分批，避免误操作）')

    clean_name = _binding_route(name, bound=True)
    directory = auth_dir or config.AUTH_DIR
    rows = [row for row in account_rows(directory)
            if not row['file'].endswith('.disabled') and row['proxy'] != clean_name
            and (include_bound or not row['proxy'])]
    rows.sort(key=lambda row: (0 if not row['proxy'] else 1,
                               row['nickname'] or row['uid'], row['uid']))
    result = _bind_rows(clean_name, rows[:count])
    remaining = sum(1 for row in account_rows(directory)
                    if not row['proxy'] and not row['file'].endswith('.disabled'))
    return {**result, 'requested': count, 'candidates': len(rows),
            'unbound_left': remaining}


def _auth_dirs(auth_dir: Path | None) -> list[Path]:
    """要扫的账号目录：指定分组就只扫它，否则扫**全部分组**。

    为什么默认跨分组：线路表是全局的（读的是同一份 config.json 的 `proxies`），
    而绑定关系散在各组的 auths 目录下 —— 只看默认分组会漏掉别的组里绑着它的账号。
    """
    if auth_dir is not None:
        return [auth_dir]
    from .. import upstreamsvc

    dirs: list[Path] = []
    for group in upstreamsvc.list_upstreams():
        raw = str(group.get('auth_dir') or '').strip()
        if raw:
            dirs.append(Path(raw))
    return dirs


def _accounts(auth_dir: Path | None) -> list[tuple[Path, dict]]:
    """(所在目录, 账号) 列表 —— 重绑时要写回**它自己那份目录**。"""
    out: list[tuple[Path, dict]] = []
    for directory in _auth_dirs(auth_dir):
        try:
            accounts = wb2api.list_auth_accounts(directory)
        except OSError:
            continue
        out.extend((directory, account) for account in accounts)
    return out


def account_rows(auth_dir: Path | None = None) -> list[dict]:
    """全部账号 + 各自绑定的线路（空 = 跟随池策略）。"""
    rows: list[dict] = []
    for directory, account in _accounts(auth_dir):
        rows.append({
            'file': account['file'],
            'uid': account.get('uid') or '',
            'nickname': account.get('nickname') or '',
            'proxy': str(account.get('proxy') or ''),
            'dir': str(directory),
        })
    return rows


def bindings(name: str, auth_dir: Path | None = None) -> list[dict]:
    """哪些账号绑在这条线路上。"""
    if name == config.DIRECT_ROUTE:
        return []  # 清理旧的同名配置时不能误改明确指定直连的账号。
    return [row for row in account_rows(auth_dir) if row['proxy'] == name]


def bound_counts(auth_dir: Path | None = None) -> dict[str, int]:
    """线路名 → 绑定账号数（列表页一次算完，避免每行查一次目录）。"""
    out: dict[str, int] = {}
    for row in account_rows(auth_dir):
        if row['proxy'] and row['proxy'] != config.DIRECT_ROUTE:
            out[row['proxy']] = out.get(row['proxy'], 0) + 1
    return out


def _parse_import(text: str, entries: dict) -> tuple[dict[str, dict], list[str], int]:
    """先处理具名更新，再给剩余地址分配空位，避免后面的显式名字被占用。"""
    ok: dict[str, dict] = {}
    problems: list[str] = []
    unnamed: list[str] = []
    taken = set(entries)
    for lineno, raw_line in enumerate(str(text or '').lstrip('\ufeff').splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith('#'):
            continue
        try:
            # 协议中的冒号、认证信息中的等号都不是线路名分隔符。
            if re.match(r'^[a-zA-Z][a-zA-Z0-9+.-]*://', line):
                unnamed.append(_route_url(line, ''))
                continue
            match = re.match(r'^([^=\s:]+)(?:\s*[:=]\s*|\s+)(.*)$', line)
            if not match:
                raise RouteError('请填写完整代理地址或 名字=地址')
            name = validate_name(match.group(1))
            taken.add(name)
            url = _route_url(match.group(2).strip(), _stored_url(entries.get(name)))
            ok[name] = {'url': url}
        except RouteError as exc:
            problems.append(f'第 {lineno} 行：{exc}')

    if not ok and not unnamed and not problems:
        problems.append('没有可导入的内容')
    if not unnamed:
        return ok, problems, 0

    # 以这次保存后的完整地址去重。同一主机端口可能有多组凭据，不能看脱敏串。
    seen = {entry['url'] for entry in ok.values()}
    for name, entry in entries.items():
        if name not in ok:
            try:
                seen.add(normalize_url(_stored_url(entry)))
            except RouteError:
                continue  # 旧配置可能无法再次导入，仍为它保留原名
    pending = [url for url in dict.fromkeys(unnamed) if url not in seen]
    if pending:
        # 不能让已丢失线路的账号意外改走一条新导入的线路。
        taken.update(bound_counts())
        taken.add(config.DEFAULT_ACCOUNT_PROXY)
        index = 0
        for url in pending:
            while True:
                index += 1
                name = f'proxy-{index:03d}'
                if name not in taken:
                    break
            ok[name] = {'url': url}
    return ok, problems, len(unnamed) - len(pending)


def parse_import(text: str) -> tuple[dict[str, dict], list[str]]:
    """逐行解析完整地址或具名地址，保留原有的预览返回格式。"""
    table, problems, _ = _parse_import(text, routes())
    return table, problems


@upstream_config_lock()
def import_routes(text: str) -> dict:
    # 同一配置上的两个进程都可能挑中 proxy-001。复用按文件名生成的跨进程锁，
    # 锁住完整的读取、命名与保存，不能锁会被原子替换的配置文件本身。
    with ExitStack() as locks:
        try:
            locks.enter_context(refresh_lock(_config_path()))
        except RefreshLockBusy as exc:
            raise RouteError('另一个进程正在导入线路，请稍后重试', 409) from exc
        except (OSError, ValueError) as exc:
            raise RouteError('无法锁定线路表，请检查上游配置目录和写入权限', 409) from exc
        return _import_locked(text)


def _import_locked(text: str) -> dict:
    cfg = _load()
    entries = cfg.get('proxies') if isinstance(cfg.get('proxies'), dict) else {}
    table, problems, skipped = _parse_import(text, entries)
    if len(table) > MAX_IMPORT:
        raise RouteError(f'一次最多导入 {MAX_IMPORT} 条（这次有 {len(table)} 条），请分批')
    changed = False
    for name, entry in table.items():
        if _update_entry(entries, name, entry['url'])['changed']:
            changed = True
    if changed:
        cfg['proxies'] = entries
        _save(cfg)
    return {'imported': len(table), 'skipped': skipped, 'problems': problems, 'changed': changed}


def pool_settings() -> dict:
    """池配置 + 一览（界面用）：开关 / 策略 / 间隔 / 启用中的线路数。"""
    pool = config.proxy_pool_config()
    enabled_routes = [name for name, on in config.proxy_route_enabled().items() if on]
    routing = config.proxy_routing_config()
    from . import egress
    # 容量评估必须便宜（列表接口每次都会调用）：只读账号目录，避免再全量扫盘。
    try:
        rows = account_rows()
    except OSError:
        rows = []
    accounts = len(rows)
    bound_counts: dict[str, int] = {}
    for row in rows:
        name = str(row.get('proxy') or '').strip()
        if name and name != config.DIRECT_ROUTE:
            bound_counts[name] = bound_counts.get(name, 0) + 1
    capacity = egress.capacity_report(
        accounts,
        len(enabled_routes),
        bound_counts,
        inference_mode=routing.get('inference_mode'),
        account_mode=routing.get('account_mode'),
    )
    egress.warn_capacity(capacity)
    return {**pool, 'strategies': list(config.STRATEGIES),
            'routes_total': len(config.proxy_routes()),
            'routes_enabled': len(enabled_routes),
            'routing': routing, 'capacity': capacity,
            'health': egress.health_snapshot()}


def save_pool_settings(body: dict) -> dict:
    """保存池配置（开关 / 策略 / 间隔）与流量分类路由配置。

    池配置保持原字段；流量路由（inference_mode/account_mode/...）可选，
    单独存 `proxy_routing` 设置，缺省沿用原值/默认。未知模式直接拒绝。
    """
    from .. import db

    current = config.proxy_pool_config()
    strategy = str(body.get('strategy', current['strategy']) or current['strategy'])
    if strategy not in config.STRATEGIES:
        raise RouteError('未知的池策略')
    try:
        interval = int(body.get('interval_seconds', current['interval_seconds']))
    except (TypeError, ValueError, OverflowError) as exc:
        raise RouteError('间隔必须是整数秒') from exc
    if interval < 0 or interval > 86400:
        raise RouteError('间隔要在 0~86400 秒之间（0 = 每次重新挑）')
    routing_keys = ('inference_mode', 'account_mode', 'sticky_mode',
                    'inference_failover', 'account_failover', 'exit_concurrency',
                    'exit_rate_per_min', 'account_concurrency',
                    'max_accounts_per_exit', 'failure_threshold',
                    'failure_cooldown_seconds')
    routing_update = None
    if any(key in body for key in routing_keys):
        # 只把本次显式提交的键写进 DB（保留未提交项继续跟随 env/默认值）。
        # 校验基于「当前生效值 + 本次提交」计算，但不把 env/默认值快照落库。
        stored_routing = db.get_setting('proxy_routing', {}) or {}
        if not isinstance(stored_routing, dict):
            stored_routing = {}
        explicit = {key: body[key] for key in routing_keys
                    if key in body and body[key] not in (None, '')}
        for key, allowed in (('inference_mode', config.ROUTING_MODES),
                             ('account_mode', config.ROUTING_MODES),
                             ('sticky_mode', config.ROUTING_STICKY),
                             ('inference_failover', config.ROUTING_FAILOVER),
                             ('account_failover', config.ROUTING_FAILOVER)):
            if key in explicit:
                value = str(explicit[key]).lower()
                if value not in allowed:
                    raise RouteError(f'{key} 必须是 {" / ".join(allowed)}')
                explicit[key] = value
        for key, low, high in (('exit_concurrency', 0, 10_000),
                               ('exit_rate_per_min', 0, 1_000_000),
                               ('account_concurrency', 0, 1_000),
                               ('max_accounts_per_exit', 1, 1_000),
                               ('failure_threshold', 1, 100),
                               ('failure_cooldown_seconds', 0, 86_400)):
            if key in explicit:
                if isinstance(explicit[key], bool):
                    raise RouteError(f'{key} 必须是整数')
                try:
                    value = int(explicit[key])
                except (TypeError, ValueError, OverflowError) as exc:
                    raise RouteError(f'{key} 必须是整数') from exc
                if not low <= value <= high:
                    raise RouteError(f'{key} 要在 {low}~{high} 之间')
                explicit[key] = value
        routing_update = {**stored_routing, **explicit}
    # 校验全部通过后才落库：非法 routing 不应让 proxy_pool 已被改掉。
    db.set_setting('proxy_pool', {'enabled': bool(body.get('enabled', current['enabled'])),
                                  'strategy': strategy,
                                  'interval_seconds': interval})
    if routing_update is not None:
        db.set_setting('proxy_routing', routing_update)
    return pool_settings()


def _probe_source(name: str, url: str) -> str:
    """同名线路改了地址、凭据或检测目标后不可沿用原出口。摘要仅保存在本机。"""
    identity = (str(_config_path().absolute()), name, url, config.PROXY_PROBE_URL)
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


@contextmanager
def _edit_health():
    """多进程可能同时检测不同线路。事务仅做短暂读改写，不跨网络请求。"""
    from .. import db
    try:
        with db._lock, db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            old = db.get_setting('proxy_health', {})
            table = dict(old) if isinstance(old, dict) else {}
            yield table
            if table != old:
                # 保留最近操作的 500 条，同秒完成时也能保留最新一条。
                db.set_setting('proxy_health', dict(list(table.items())[-500:]))
    except (OSError, sqlite3.Error) as exc:
        raise RouteError('无法保存检测记录，请检查面板数据库后重试', 503) from exc


def _prune_health(entries: dict) -> None:
    """成功写入配置后清掉已移除或换址的历史，包括尚未完成的检测。"""
    try:
        with _edit_health() as table:
            for name, row in list(table.items()):
                url = _stored_url(entries.get(name))
                if not url or not isinstance(row, dict) or row.get('_source') != _probe_source(name, url):
                    del table[name]
    except RouteError:
        # 主配置已落盘，不能误报保存失败。读取时仍会逐条核对来源。
        logging.getLogger(__name__).warning('无法清理旧的代理检测记录')


@upstream_config_lock()
def _begin_probe(name: str, background: bool) -> tuple[str, str]:
    url = routes().get(name)
    if not url:
        raise RouteError(f'线路 {name!r} 不存在', 404)
    source = _probe_source(name, url)
    ticket = uuid.uuid4().hex
    with _edit_health() as table:
        row = table.pop(name, None)
        if not isinstance(row, dict) or row.get('_source') != source:
            row = {'_source': source}
        now = int(time.time())
        if background:
            from . import proxyrefresh
            # 定时检查与手动操作可能在不同进程。持锁复核，手动结果和在途检测优先。
            started, last = row.get('_started'), row.get('at')
            if (not proxyrefresh.get_enabled() or not config.proxy_route_enabled().get(name)
                    or (type(started) is int and 0 <= now - started < 60)
                    or (type(last) is int and 0 <= now - last < 86400)):
                raise RouteError('线路已停用、正在检测或近期已检测', 409)
        table[name] = {**row, '_pending': ticket, '_started': now}
    return url, ticket


@upstream_config_lock()
def record_probe(name: str, result: dict, *, ticket: str | None = None,
                 background: bool = False) -> dict:
    """同一线路以最后发起的检测为准。删除重建、换址或较晚返回的旧请求均不可写回。"""
    url = routes().get(name)
    source = _probe_source(name, url) if url else ''
    with _edit_health() as table:
        row = table.pop(name, None)
        stale = (not isinstance(row, dict) or row.get('_pending') != ticket
                 or row.get('_source') != source)
        if (not url or (ticket is not None and stale)
                or (background and not config.proxy_route_enabled().get(name))):
            raise RouteError('线路或检测结果已更新，请刷新列表', 409)
        probe = _probe_result(result, url)
        table[name] = {**probe, '_source': source}
    if probe.get('ok'):
        # 成功的探测可作为线路恢复信号；失败不计入业务流量冷却（探测目标
        # ipinfo 可能被代理规则拦截，不能因此把可用线路打进冷却）。
        from . import egress
        egress.note_success(egress._route_label(name), probe.get('ms'))  # noqa: SLF001
    return probe


def health(current: dict[str, str] | None = None) -> dict[str, dict]:
    """只展示与当前配置匹配的检测结果。旧记录无法确认来源，重新检测后恢复。"""
    from .. import db
    try:
        table = db.get_setting('proxy_health', {})
    except (OSError, sqlite3.Error):
        return {}
    if not isinstance(table, dict):
        return {}
    out = {}
    for name, url in (routes() if current is None else current).items():
        row = table.get(name)
        if (isinstance(row, dict) and row.get('_source') == _probe_source(name, url)
                and type(row.get('ok')) is bool and type(row.get('at')) is int):
            out[name] = _probe_result(row, url, at=row['at'])
    return out


def _probe_target(target: str) -> tuple[str, list[str]]:
    """供管理员查看目标地址。认证信息、查询串和片段不回显，也不得经地区字段反射。"""
    from ..logsafe import has_credentials

    parts = urlsplit(target)
    if (parts.scheme not in ('http', 'https') or not parts.hostname or not target.isprintable()
            or any(c in parts.hostname for c in ('%', '\\', ' '))):
        raise ValueError('检测目标无效')
    host = _host(parts.hostname)
    if parts.port is not None:
        host += f':{parts.port}'
    private = [unquote(x) for x in (parts.username, parts.password) if x]
    for field in (parts.query, parts.fragment):
        for item in re.split(r'[&;]', field):
            value = item.partition('=')[2] if '=' in item else item
            if value:
                private.extend((unquote(value), unquote_plus(value)))
    path = parts.path
    decoded = unquote(path)
    if (not decoded.isprintable() or has_credentials(decoded)
            or re.search(r'[@=?#;\\]|(?:^|/)(?:token|api[_-]?key|key|auth|secret)/|[\w.-]{24,}',
                         decoded, re.IGNORECASE)):
        private.extend(x for x in re.split(r'[/=?#;&]', decoded) if x)
        path = ''
    return urlunsplit((parts.scheme, host, path, '', '')), private


def display_probe_url() -> str:
    try:
        return _probe_target(config.PROXY_PROBE_URL)[0]
    except ValueError:
        return ''


def _probe_result(result: dict, proxy: str, *, at: int | None = None,
                  target: str | None = None) -> dict:
    """只保存出口字段和已分类错误。检测目标返回的任意 JSON 和代理异常都不可信。"""
    from ..logsafe import has_credentials

    try:
        parts = urlsplit(proxy)
        _, secrets = _probe_target(target or config.PROXY_PROBE_URL)
    except ValueError:
        return {'ok': False, 'ms': 0, 'at': int(time.time()) if at is None else at,
                'error': '代理或检测目标地址格式不对'}
    secrets.extend(unquote(x) for x in (parts.username, parts.password) if x)

    def clean(value: object, limit: int = 120) -> str:
        if not isinstance(value, str) or len(value) > limit or has_credentials(value):
            return ''
        text = value.strip()
        if not text.isprintable() or '@' in text or '<' in text or '>' in text:
            return ''
        decoded = unquote(text)
        if any(s == decoded or (len(s) >= 3 and s in decoded) for s in secrets):
            return ''
        return text

    ms = result.get('ms')
    probe = {'ok': result.get('ok') is True, 'ms': max(0, ms) if type(ms) is int else 0,
             'at': int(time.time()) if at is None else at}
    if not probe['ok']:
        probe['error'] = clean(result.get('error'), 200) or '检测失败'
        hint = clean(result.get('hint'), 320)
        if hint:
            probe['hint'] = hint
        return probe
    ip = clean(result.get('exit_ip'), 45)
    try:
        probe['exit_ip'] = str(ipaddress.ip_address(ip)) if '%' not in ip else ''
    except ValueError:
        probe['exit_ip'] = ''
    # 自建检查服务可只返回地区。若明确给出了不合法的 IP，不能据此展示归属。
    valid = bool(probe['exit_ip']) or result.get('exit_ip') in (None, '')
    for key in ('country', 'city', 'org'):
        probe[key] = clean(result.get(key)) if valid else ''
    probe['exit_info'] = ' · '.join(probe[key] for key in ('country', 'city', 'org') if probe[key])
    return probe


def _proxy_error_hint(exc: Exception) -> str:
    """把常见代理错误翻译成可行动的提示（issue #379）。

    用户看到的原始错误是 `ProxyError: ... Malformed reply` / `SSL:
    WRONG_VERSION_NUMBER`，很难从中判断「是协议填错、端口填错，还是代理拒绝」。
    使用原始错误归类，界面和数据库只保留错误类型和固定提示。
    """
    text = f'{type(exc).__name__}: {exc}'
    low = text.lower()
    if 'malformed reply' in low:
        return ('代理协议不匹配：地址可能不是 SOCKS5，或端口不是代理端口。确认服务商给的是 '
                'http:// 还是 socks5://；若已用 curl 确认协议正确，可能是测试目标被代理规则'
                '拦截——面板测试访问 ipinfo.io，可把 WB_PROXY_PROBE_URL 改成服务商允许的地址再测')
    if 'wrong_version_number' in low or ('ssl' in low and 'wrong version' in low):
        return ('TLS 握手失败：多半是协议/端口填错（HTTP 代理却填了 https://，或把网页端口'
                '当代理端口）。若只有 socks5h:// 报这个、socks5:// 正常，说明代理的远端 DNS '
                '有问题，改用 socks5://')
    if 'connection not allowed by ruleset' in low:
        return '代理服务器拒绝了这个目标：检查代理的白名单/规则、账号密码，或该代理是否允许访问外网'
    if '407' in low or 'proxy authentication' in low or 'authentication required' in low:
        return '代理认证失败：检查地址里的用户名和密码（特殊字符需要 URL 编码）'
    if 'connection refused' in low:
        return '代理端口拒绝连接：确认地址、端口和代理进程是否在运行'
    if 'timeout' in low or 'timed out' in low:
        return '连接代理超时：检查网络可达性与代理地址'
    if 'name or service not known' in low or 'no such host' in low:
        return '代理域名解析失败：检查地址拼写与 DNS'
    return ''


async def probe_url(proxy: str, *, timeout: float = 8.0,
                    check_url: str | None = None) -> dict:
    """只访问配置的检测目标。代理异常可能包含明文密码，只返回类型和固定提示。"""
    import httpx

    target = check_url or config.PROXY_PROBE_URL
    started = time.monotonic()
    try:
        # 总时限覆盖慢速分块响应，避免后台任务因单条线路被长期阻塞。
        async with asyncio.timeout(timeout), httpx.AsyncClient(
                proxy=proxy, timeout=timeout, trust_env=False) as client:
            async with client.stream('GET', target) as resp:
                if resp.status_code != 200:
                    return {'ok': False, 'ms': int((time.monotonic() - started) * 1000),
                            'error': f'出口返回 HTTP {resp.status_code}'}
                body = bytearray()
                async for chunk in resp.aiter_bytes():
                    if len(body) + len(chunk) > 65536:
                        return {'ok': False, 'ms': int((time.monotonic() - started) * 1000),
                                'error': '检测响应过大'}
                    body.extend(chunk)
        ms = int((time.monotonic() - started) * 1000)
        content_type = resp.headers.get('content-type', '').lower()
        is_json = 'json' in content_type
        if is_json:
            data = json.loads(body)
            if not isinstance(data, dict):
                return {'ok': False, 'ms': ms, 'error': '检测接口未返回有效对象'}
            if data.get('success') is False or data.get('error') or data.get('status') in ('fail', 'error'):
                return {'ok': False, 'ms': ms, 'error': '检测接口返回失败'}
        else:
            if 'html' in content_type or body.lstrip().startswith(b'<'):
                return {'ok': False, 'ms': ms, 'error': '检测接口返回了网页，无法确认出口'}
            data = {'ip': body.decode('ascii', errors='replace')}
        probe = _probe_result({
            'ok': True, 'ms': ms, 'exit_ip': data.get('ip') or data.get('query'),
            'country': data.get('country') or data.get('countryCode'),
            'city': data.get('city'), 'org': data.get('org'),
        }, proxy, target=target)
        # 默认服务必须提供有效 IP。自建服务可以只测连通性或只返回地区，
        # 但显式提供的 IP 不合法时不能把错误结果存成一次成功检测。
        if not probe.get('exit_ip') and (
                urlsplit(target).hostname == 'ipinfo.io'
                or (is_json and ('ip' in data or 'query' in data))):
            return {'ok': False, 'ms': ms, 'error': '检测接口没有返回有效的出口 IP'}
        return probe
    except Exception as exc:
        from . import egress
        detail = egress._safe_error(f'{type(exc).__name__}: {exc}')  # noqa: SLF001
        result = {'ok': False, 'ms': int((time.monotonic() - started) * 1000),
                  'error': detail}
        hint = _proxy_error_hint(exc)
        if hint:
            result['hint'] = hint
        return result


async def probe_route(name: str, *, timeout: float = 8.0, background: bool = False,
                      check_url: str | None = None) -> dict:
    """按线路名检测并保存，读写配置和数据库时不阻塞事件循环。"""
    name = validate_name(name)
    url, ticket = await asyncio.to_thread(_begin_probe, name, background)
    if config.SESSION_PLACEHOLDER in url:
        # 旧版模板只能检测示例会话，实际账号的出口可能不同。
        url = config.render_route_url(url, 'wb-probe')
    result = await probe_url(url, timeout=timeout, check_url=check_url)
    return await asyncio.to_thread(record_probe, name, result, ticket=ticket, background=background)
