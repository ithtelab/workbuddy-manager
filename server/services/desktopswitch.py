"""切换 WorkBuddy 桌面端登录账号。

把账号池里的一个账号文件（workbuddy-*.json）转成官方桌面端的登录会话，
写入各平台的 CodeBuddyExtension 登录态目录（见下方 auth_dir），桌面端通过
fs.watch 感知到文件被替换后会自动重载会话 —— 无需退出 App。

原始逻辑来自 workbuddy-switch 工具（基于 WorkBuddy 5.9.3 app.asar 逆向），
这里按本项目的 service 风格自包含实现，不依赖外部脚本路径。

登录态目录（WorkBuddy app.asar 的 resolveExtensionDataBasePath，权威）：
  macOS   ~/Library/Application Support/CodeBuddyExtension/Data/Public/auth
  Windows ~/AppData/Local/CodeBuddyExtension/Data/Public/auth
  Linux   ~/.local/share/CodeBuddyExtension/Data/Public/auth
配置目录（.workbuddy / .workbuddy-ai）三平台一致，都在 ~ 下。

默认关闭。原生部署须显式配置路径，容器也可直接挂载对应的登录态目录。
只改 CDP 端口不代表同意访问桌面登录态。
  WB_DESKTOP_AUTH_DIR     桌面登录态目录，显式指定则完全覆盖平台探测
  WB_DESKTOP_CONFIG_DIR   桌面用户主目录（其下 .workbuddy / .workbuddy-ai）
  WB_DESKTOP_CDP_PORT     桌面端 CDP 端口，默认 9351

Docker 部署：容器里的 ~ 是 Linux 路径，看不到宿主的桌面登录态。解法是把宿主
的 auth 目录挂进容器（见 compose 的 WB_DESKTOP_AUTH_HOST 挂载），
service 会优先探测容器内挂载点 /host-workbuddy-auth（可用环境变量改）。

CN 版与国际版：
  cn      auth-id=workbuddy-desktop     配置目录 ~/.workbuddy
  global  auth-id=workbuddy-desktop-ai  配置目录 ~/.workbuddy-ai
"""
from __future__ import annotations

import base64
import json
import logging
import os
import platform
import re
import shutil
import socket
import stat
import struct
import tempfile
import threading
import time
import urllib.request
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .. import config
from . import wb2api
from .filelock import RefreshLockBusy, account_mutation_lock
from .realm import stored_realm

logger = logging.getLogger('workbuddy.desktopswitch')

HOME = Path.home()
DEFAULT_CDP_PORT = 9351
# 容器内挂载点的默认位置：compose 把宿主桌面 auth 目录挂到这里。
DEFAULT_CONTAINER_AUTH_DIR = Path('/host-workbuddy-auth')


def _extension_base_candidates() -> list[Path]:
    """CodeBuddyExtension 数据根目录的候选路径，按当前平台优先排序。

    来自 WorkBuddy 源码 resolveExtensionDataBasePath（app.asar）：
      darwin -> ~/Library/Application Support/CodeBuddyExtension
      win32  -> ~/AppData/Local/CodeBuddyExtension
      linux  -> ~/.local/share/CodeBuddyExtension
    同时把其它平台路径作为后备：源码在清理逻辑里也同时列出三条，说明升级 /
    迁移时可能残留，探测到哪个真正存在就用哪个。
    """
    system = platform.system()
    # 服务用户与桌面用户可能不同。明确指定了配置根时，旧版登录态也只在该用户下探测。
    home = config_dir('cn').parent
    mac = home / 'Library/Application Support/CodeBuddyExtension'
    win = home / 'AppData/Local/CodeBuddyExtension'
    lin = home / '.local/share/CodeBuddyExtension'
    if system == 'Windows':
        ordered = [win, mac, lin]
    elif system == 'Darwin':
        ordered = [mac, win, lin]
    else:
        ordered = [lin, mac, win]
    # Windows 上也认 APPDATA/LOCALAPPDATA 环境变量（用户目录被重定向时）。
    for env_name in ('LOCALAPPDATA', 'APPDATA'):
        raw = os.environ.get(env_name, '').strip()
        if raw and home == HOME:
            ordered.append(Path(raw).expanduser() / 'CodeBuddyExtension')
    seen: set[str] = set()
    return [p for p in ordered if not (str(p) in seen or seen.add(str(p)))]


def _default_auth_dir() -> Path:
    """探测登录态目录：优先返回真实存在的候选，否则返回当前平台的标准路径。"""
    # 容器场景：宿主 auth 目录被挂进容器时，挂载点本身就是 auth 目录，
    # 优先用它（内容就是 ~/.../Data/Public/auth 的文件）。
    configured_mount = os.environ.get('WB_DESKTOP_MOUNT_DIR', '').strip()
    if configured_mount:
        return Path(configured_mount).expanduser()
    container_mount = DEFAULT_CONTAINER_AUTH_DIR
    if container_mount.is_dir() and _deployment() == 'docker':
        return container_mount
    candidates = [base / 'Data/Public/auth' for base in _extension_base_candidates()]
    for d in candidates:
        if d.is_dir():
            return d
    return candidates[0]

PRODUCTS = {
    'cn': {'auth_id': 'workbuddy-desktop', 'config': HOME / '.workbuddy'},
    'global': {'auth_id': 'workbuddy-desktop-ai', 'config': HOME / '.workbuddy-ai'},
}

# 桌面 .info 里的敏感字段：继承旧 account 时要剔除，避免把旧号的信息带过去。
SENSITIVE = {
    'accessToken', 'refreshToken', 'nickname', 'phoneNumber', 'departmentFullName',
}

# 切回备份：切换前把当前 .info 存成固定名备份，只保留一份（切换前的原账号）。
_RESTORE_SUFFIX = '.wbmgr-restore.json'
_SESSION_LOCK = threading.Lock()


class DesktopSwitchError(RuntimeError):
    """切换失败，message 可直接展示给用户。"""


def _deployment() -> str:
    # WB2API_MODE 描述的是上游，不能拿来判断管理端如何部署。
    from .updater import in_container
    if in_container():
        return 'docker'
    return 'windows' if platform.system() == 'Windows' else 'native'


def _configured(deployment: str) -> bool:
    """只有明确配置过路径或实际挂载才算启用。普通桌面安装本身不算授权。"""
    paths = ('WB_DESKTOP_AUTH_DIR', 'WB_DESKTOP_CONFIG_DIR', 'WB_DESKTOP_MOUNT_DIR')
    if deployment == 'docker':
        paths += ('WB_DESKTOP_AUTH_HOST', 'WB_DESKTOP_NEW_AUTH_HOST',
                  'WB_DESKTOP_NEW_AUTH_GLOBAL_HOST')
    if any(os.environ.get(k, '').strip() not in ('', '/dev/null') for k in paths):
        return True
    # Compose 只在宿主机解析 *_HOST，容器里只能看到挂载点。
    # 默认用 /dev/null 占位，不能用 exists() 把它当已启用。
    if deployment == 'docker':
        for directory in (DEFAULT_CONTAINER_AUTH_DIR, *(config_dir(p) / 'auth' for p in PRODUCTS)):
            try:
                if directory.is_dir():
                    return True
            except OSError:
                continue
    return False


def _setup_hint(deployment: str) -> str:
    if deployment == 'docker':
        return ('请在宿主机核对 Compose 的桌面端 auth 目录挂载，'
                '确认管理端容器可以读写该目录，然后重建管理端容器。')
    if deployment == 'windows':
        return ('请检查 .env 里的 WB_DESKTOP_CONFIG_DIR 或 WB_DESKTOP_AUTH_DIR 和目录读写权限。'
                '关闭时移除相应设置。更改后请重启管理端。')
    return ('请在桌面端所在的主机运行 bash deploy/enable-desktop-switch.sh，'
            '并检查管理端服务的目录读写权限。关闭时加 --disable。更改后请重启管理端。')


def require_configured() -> None:
    deployment = _deployment()
    if not _configured(deployment):
        raise DesktopSwitchError('桌面端切换未启用。' + _setup_hint(deployment))


def auth_dir() -> Path:
    raw = os.environ.get('WB_DESKTOP_AUTH_DIR', '').strip()
    return Path(raw).expanduser() if raw else _default_auth_dir()


def _explicit_dirs() -> tuple[Path | None, Path | None]:
    """返回显式选择的旧版 auth 目录和桌面用户主目录。绝不猜测成管理端服务用户。"""
    def setting(key: str) -> Path | None:
        raw = os.environ.get(key, '').strip()
        return Path(raw).expanduser() if raw and raw != '/dev/null' else None

    legacy = setting('WB_DESKTOP_AUTH_DIR') or setting('WB_DESKTOP_MOUNT_DIR')
    profile = setting('WB_DESKTOP_CONFIG_DIR')
    # 旧版启用脚本把 .workbuddy/auth 写到了 AUTH_DIR。两版桌面端各自的
    # auth 目录不能当作共享旧路径，更不能把国际版登录态写进国内版目录。
    if (legacy and legacy.name == 'auth'
            and legacy.parent.name in ('.workbuddy', '.workbuddy-ai')):
        profile = profile or legacy.parent.parent
        legacy = None
    return legacy, profile


def config_dir(product: str) -> Path:
    _, profile = _explicit_dirs()
    return (profile or HOME) / ('.workbuddy' if product == 'cn' else '.workbuddy-ai')


def auth_paths(product: str) -> list[Path]:
    """某产品所有需要写入的 .info 路径。

    WorkBuddy 5.13.1+ 把登录态从 CodeBuddyExtension/Data/Public/auth 迁移到了
    产品配置目录下的 auth/（~/.workbuddy/auth、~/.workbuddy-ai/auth），并留下
    `.migrated` 标记；旧版本仍读老路径。两个都写，兼容所有版本。

    顺序：新路径优先（当前生效），老路径随后（兼容 5.9–5.13.0）。
    """
    filename = PRODUCTS[product]['auth_id'] + '.info'
    legacy, profile = _explicit_dirs()
    # Compose 只有容器内挂载点，旧版目录即使为空也能接收首次切换。
    # 原生部署只访问选定的路径。仅配置旧路径时不会附带当前服务账号的 HOME。
    if not legacy and not profile and _deployment() == 'docker':
        legacy, profile = DEFAULT_CONTAINER_AUTH_DIR, HOME
    out: list[Path] = []
    if profile:
        out.append(config_dir(product) / 'auth' / filename)
    if legacy and (legacy / filename) not in out:
        out.append(legacy / filename)
    return out


def cdp_port() -> int:
    try:
        return int(os.environ.get('WB_DESKTOP_CDP_PORT', '') or DEFAULT_CDP_PORT)
    except ValueError:
        return DEFAULT_CDP_PORT


def _jwt_exp(token: Any) -> int | None:
    try:
        part = str(token).split('.')[1]
        part += '=' * ((4 - len(part) % 4) % 4)
        payload = json.loads(base64.urlsafe_b64decode(part))
        exp = payload.get('exp')
        return int(exp) if exp else None
    except Exception:
        return None


def choose_product(account: dict) -> str:
    """桌面端与账号文件使用同一版本，手动指定产品也不能改变凭证归属。"""
    try:
        product = stored_realm(account)
    except ValueError as exc:
        raise DesktopSwitchError('账号版本信息不一致，未切换桌面端。') from exc
    auth = account.get('auth') or {}
    declared = str(account.get('realm') or auth.get('realm') or '').strip()
    versions = {product} if declared else set()
    for source in (account, auth):
        domain = source.get('domain')
        if domain in ('', None):
            continue
        if (not isinstance(domain, str) or len(domain) > 253
                or not re.fullmatch(r'[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*', domain)):
            raise DesktopSwitchError('账号域名格式错误，未切换桌面端。')
        host = '.' + domain.lower()
        if host.endswith(('.workbuddy.ai', '.codebuddy.ai')):
            versions.add('global')
        elif host.endswith(('.codebuddy.cn', '.workbuddy.cn', '.copilot.tencent.com')):
            versions.add('cn')
    if len(versions) > 1:
        raise DesktopSwitchError('账号域名与版本不一致，未切换桌面端。')
    # 兼容旧桌面端无 realm 的 codebuddy.ai 记录。
    return next(iter(versions), product)


def account_uid(raw: dict) -> str:
    """账号池兼容旧版扁平格式和当前嵌套格式，切回时不要求凭据仍有效。"""
    account = raw.get('account', raw) or {}
    return str(account.get('uid') or account.get('user_id') or account.get('userId') or '').strip()


def _normalize_account(raw: dict) -> dict:
    """把账号池文件归一成 build_session 期望的 camelCase 结构。

    项目账号文件顶层是 camelCase（account.enterpriseId / auth.accessToken），
    但上传进来的账号可能是 snake_case（enterprise_id / access_token），
    这里统一兼容两种，避免生成的会话里 token 为空。
    """
    def pick(src: dict, *names: str) -> Any:
        for n in names:
            if src.get(n) not in (None, ''):
                return src.get(n)
        return None

    src_a = raw.get('account', raw) or {}
    src_auth = raw.get('auth', raw) or {}
    product = choose_product(raw)
    a = {
        'uid': account_uid(raw),
        'nickname': pick(src_a, 'nickname', 'nick_name', 'nickName') or '',
        'enterpriseId': pick(src_a, 'enterpriseId', 'enterprise_id') or '',
    }
    auth = {
        'accessToken': pick(src_auth, 'accessToken', 'access_token'),
        'refreshToken': pick(src_auth, 'refreshToken', 'refresh_token'),
        'expiresAt': pick(src_auth, 'expiresAt', 'expires_at'),
        'refreshExpiresAt': pick(src_auth, 'refreshExpiresAt', 'refresh_expires_at'),
        'lastRefreshTime': (pick(raw, 'refresh_succeeded_at')
                            or pick(src_auth, 'lastRefreshTime', 'refreshedAt')
                            or pick(raw, 'lastRefreshTime', 'refreshedAt')),
        'domain': (pick(src_auth, 'domain') or pick(raw, 'domain')
                   or ('www.workbuddy.ai' if product == 'global' else 'www.codebuddy.cn')),
        'realm': product,
    }
    if not a['uid'] or any(not isinstance(auth[k], str) or not auth[k].strip()
                           for k in ('accessToken', 'refreshToken')):
        raise DesktopSwitchError('账号文件缺少 uid / accessToken / refreshToken')
    return {'account': a, 'auth': auth}


def _timestamp_ms(value: object) -> int:
    """接受 Unix 秒或毫秒，有毫秒精度的记录不截断，零表示时间未知。"""
    if value in (None, ''):
        return 0
    if type(value) is int:
        stamp = value
    elif isinstance(value, str) and re.fullmatch(r'[0-9]{1,15}', value):
        stamp = int(value)
    else:
        raise DesktopSwitchError('账号文件的时间格式错误。')
    if stamp < 10**12:
        stamp *= 1000
    if not 0 <= stamp <= 253402300799999:
        raise DesktopSwitchError('账号文件的时间超出有效范围。')
    return stamp


def build_session(account: dict, prev: dict | None = None) -> dict:
    """账号文件 -> 官方桌面端 .info 会话。"""
    src_a, src_auth = account['account'], account['auth']
    now_ms = int(time.time() * 1000)
    auth = {
        'accessToken': src_auth['accessToken'],
        'refreshToken': src_auth['refreshToken'],
        'tokenType': 'Bearer',
        'scope': 'openid profile offline_access',
        'domain': src_auth.get('domain') or 'www.codebuddy.cn',
    }
    # 切换没有向服务端换发凭证。两种令牌的到期时间各自独立，未知时不补造时长。
    for token, absolute, relative in (('accessToken', 'expiresAt', 'expiresIn'),
                                      ('refreshToken', 'refreshExpiresAt', 'refreshExpiresIn')):
        expiry = _timestamp_ms(src_auth.get(absolute)) or _timestamp_ms(_jwt_exp(src_auth[token]))
        if expiry:
            auth[absolute] = expiry
            auth[relative] = max(0, (expiry - now_ms) // 1000)
    refreshed = _timestamp_ms(account.get('refresh_succeeded_at') or src_auth.get('lastRefreshTime'))
    if 0 < refreshed <= now_ms and ('expiresAt' not in auth or refreshed < auth['expiresAt']):
        auth['lastRefreshTime'] = refreshed
    base_acct: dict = {}
    if (prev and isinstance(prev.get('account'), dict)
            and prev['account'].get('uid') == src_a['uid']):
        base_acct = {
            k: v for k, v in prev['account'].items()
            if k not in SENSITIVE and k not in ('uid', 'lastLogin', 'type')
        }
    acct = {
        **base_acct,
        'uid': src_a['uid'],
        'nickname': src_a.get('nickname') or '',
        'enterpriseId': src_a.get('enterpriseId') or '',
        'type': 'personal',
        'lastLogin': True,
        'isCreator': False,
        'isAdmin': False,
        'pluginEnabled': True,
        'deployStatus': {'statusCode': 0, 'statusMsg': '', 'detailMsg': ''},
        'accountType': '',
        'sso': {'domain': '', 'domainModifiedTimes': 0},
        'idp': '',
        'areaInfoComplete': True,
        'oneidAccountId': '',
        'isCurrentOneIdEnterprise': False,
        'isCurrentOneIdPersonal': False,
        'isFirstLogin': False,
        'logOutEnable': False,
        'uniqueUserId': f"personal_{src_a['uid']}",
    }
    return {'auth': auth, 'account': acct, 'accounts': [acct], 'allAccounts': [acct]}


def _atomic_write(path: Path, obj: dict) -> None:
    """原子替换写 JSON；保留原文件权限/属主，触发桌面端 fs.watch。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(obj, ensure_ascii=False, indent=2) + '\n'
    original = path.stat() if path.exists() else None
    mode = (original.st_mode & 0o777) if original else 0o600
    fd, tmp = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp, mode)
        except OSError:
            # Windows 上 chmod 仅支持只读位，某些文件系统/权限组合会拒绝；
            # 权限不是切换的必要条件，失败不影响会话写入。
            pass
        if original is not None and hasattr(os, 'chown'):
            try:
                os.chown(tmp, original.st_uid, original.st_gid)
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _remove_logout_marker(marker: Path) -> tuple[bytes, int] | None:
    """记录小型退出标记，后续路径清理失败时可原样恢复。"""
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('invalid logout marker')
    with marker.open('rb') as stream:
        content = stream.read(65537)
    if len(content) > 65536:
        raise ValueError('oversized logout marker')
    marker.unlink()
    return content, info.st_mode & 0o777


def _update_snapshot(product: str, session: dict) -> None:
    """首屏骨架缓存：不更新会导致下次冷启动先显示旧账号昵称。"""
    _, profile = _explicit_dirs()
    if not profile:
        return
    p = config_dir(product) / 'storage/skeleton/account-snapshot.json'
    old: dict = {}
    if p.exists():
        try:
            old = json.loads(p.read_text(encoding='utf-8')).get('primary', {}) or {}
        except Exception:
            old = {}
    acct = session['account']
    primary = {
        'version': 1,
        'uid': acct['uid'],
        'nickname': acct.get('nickname') or '',
        'type': acct.get('type', 'personal'),
        'editionType': old.get('editionType', 'free'),
        'isPro': old.get('isPro', False),
        'isAdmin': old.get('isAdmin', False),
        'oneidAccountId': old.get('oneidAccountId', ''),
        'enableArdotDesign': old.get('enableArdotDesign', True),
        'showDefaultPermission': old.get('showDefaultPermission', True),
        'savedAt': int(time.time() * 1000),
    }
    _atomic_write(p, {'primary': primary})


def _cdp_targets(port: int) -> list[dict]:
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/json/list', timeout=2) as r:
            return json.loads(r.read().decode('utf-8'))
    except Exception:
        return []


def _cdp_reload(port: int) -> bool:
    """通过原生 WebSocket 发 Page.reload（无第三方依赖）。"""
    targets = [t for t in _cdp_targets(port)
               if t.get('type') == 'page' and t.get('webSocketDebuggerUrl')]
    ok = False
    for t in targets:
        url = t['webSocketDebuggerUrl']
        m = re.match(r'^ws://([^:/]+):(\d+)(/.*)$', url)
        if not m:
            continue
        host, p, path = m.group(1), int(m.group(2)), m.group(3)
        try:
            s = socket.create_connection((host, p), timeout=2)
            key = base64.b64encode(os.urandom(16)).decode()
            req = (f'GET {path} HTTP/1.1\r\nHost: {host}:{p}\r\nUpgrade: websocket\r\n'
                   f'Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n'
                   f'Sec-WebSocket-Version: 13\r\n\r\n')
            s.sendall(req.encode())
            if b'101' not in s.recv(4096).split(b'\r\n', 1)[0]:
                s.close()
                continue
            payload = json.dumps({'id': 1, 'method': 'Page.reload',
                                  'params': {'ignoreCache': True}}).encode()
            mask = os.urandom(4)
            n = len(payload)
            hdr = bytearray([0x81])
            if n < 126:
                hdr.append(0x80 | n)
            elif n < 65536:
                hdr.append(0x80 | 126)
                hdr += struct.pack('>H', n)
            else:
                hdr.append(0x80 | 127)
                hdr += struct.pack('>Q', n)
            hdr += mask
            s.sendall(bytes(hdr) + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))
            try:
                s.recv(4096)
            except OSError:
                pass
            s.close()
            ok = True
        except Exception:
            continue
    return ok


def _mounted_paths(product: str) -> list[Path]:
    try:
        return [p for p in auth_paths(product) if p.parent.is_dir()]
    except (OSError, RuntimeError, ValueError) as exc:
        raise DesktopSwitchError('无法访问桌面端登录态目录。' + _setup_hint(_deployment())) from exc


def check_writable(paths: list[Path] | None = None,
                   probes: dict[Path, bool] | None = None) -> tuple[bool, str]:
    """同一产品的所有已挂载路径都必须可写。不同产品共享的旧目录只探测一次。"""
    if paths is None:
        if not _configured(_deployment()):
            return False, '桌面端切换未启用。'
        probes = {}
        for product in PRODUCTS:
            ready, _ = check_writable(_mounted_paths(product), probes)
            if ready:
                return True, ''
        return False, '没有可写的桌面登录态目录。'
    if not paths:
        return False, '桌面登录态目录不存在。'
    if probes is None:
        probes = {}
    for path in paths:
        directory = path.parent
        if directory not in probes:
            try:
                # 不覆盖同名用户文件，也避免并发查询互相删除探针。
                with tempfile.NamedTemporaryFile(dir=directory, prefix='.wb-manager-write-test-'):
                    pass
                probes[directory] = True
            except OSError:
                probes[directory] = False
        if not probes[directory]:
            return False, '桌面端登录态目录不可写。'
    return True, ''


def _session_identity(session: dict) -> dict:
    account = session.get('account') or {}
    return {'uid': str(account.get('uid') or ''), 'nickname': _plain_nick(account.get('nickname'))}


def _plain_nick(nick: Any) -> str:
    """WorkBuddy .info 里 nickname 可能是加密信封；只回传纯文本昵称。"""
    if not isinstance(nick, str) or not nick.strip() or nick.lstrip().startswith('{'):
        return ''
    return nick


def _restore_path(auth_path: Path) -> Path:
    return Path(str(auth_path) + _RESTORE_SUFFIX)


def _read_session(path: Path, *, backup: bool = False) -> dict | None:
    """不存在表示首次登录。读取失败或无效的原会话绝不能视为空白而被覆盖。"""
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError('not a regular file')
        data = json.loads(path.read_text(encoding='utf-8'))
        session = data.get('session') if backup else data
        uid = session.get('account', {}).get('uid')
        if not uid or (backup and str(data.get('uid')) != str(uid)):
            raise ValueError('uid')
        return data
    except FileNotFoundError:
        return None
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        raise DesktopSwitchError('桌面端登录态或备份无法读取，请检查文件后重试。') from exc


def _read_files(paths: list[Path]) -> tuple[dict[Path, dict], dict[Path, dict]]:
    current: dict[Path, dict] = {}
    backups: dict[Path, dict] = {}
    for path in paths:
        session = _read_session(path)
        if session is not None:
            current[path] = session
        backup = _read_session(_restore_path(path), backup=True)
        if backup is not None:
            backups[path] = backup
    # 清理失败、挂载丢失时，不能把一组备份中残余的一份当成旧版单份备份来回填所有路径。
    if any('batch' in b for b in backups.values()):
        first = next(iter(backups.values()))
        if any(not b.get('batch') or b['batch'] != first.get('batch')
               or b.get('originals') != len(backups) for b in backups.values()):
            raise DesktopSwitchError('桌面端备份不完整，请检查挂载或清理残留备份后重试。')
    return current, backups


def desktop_status() -> dict:
    """桌面登录态状态：供前端判断是否可切换 / 是否需要引导挂载 / 是否可切回。

    返回：
      configured: 是否明确启用，未启用时不读登录态或测试写入
      deployment: 管理端部署方式，供前端区分引导
      mounted: 是否探测到真实桌面 auth 目录（容器未挂载时为 False）
      writable: 目录是否可写（只有可写才允许切换）
      auth_dir: 当前使用的路径
      hint: 未就绪时的引导文案
      products: cn/global 各自的当前 uid、是否可切回、备份里的原账号信息
    """
    deployment = _deployment()
    configured = _configured(deployment)
    products: dict[str, dict] = {}
    dirs: list[Path] = []
    probes: dict[Path, bool] = {}
    for key in PRODUCTS:
        current: dict = {}
        backup: dict = {}
        paths: list[Path] = []
        writable = invalid = False
        if configured:
            try:
                paths = _mounted_paths(key)
                if paths:
                    dirs.extend(p.parent for p in paths)
                    writable, _ = check_writable(paths, probes)
                    sessions, backups = _read_files(paths)
                    if sessions:
                        current = _session_identity(next(iter(sessions.values())))
                    # 旧路径可能有备份，但当前登录身份已经迁到新路径。
                    if backups and current and all(
                            str(s['account']['uid']) == str(current['uid']) for s in sessions.values()):
                        backup = next(iter(backups.values()))
            except DesktopSwitchError:
                invalid = bool(paths)
                writable = False
        products[key] = {
            'mounted': bool(paths), 'writable': writable, 'invalid': invalid,
            'current_uid': current.get('uid', ''),
            'current_nickname': current.get('nickname', ''),
            'can_restore': bool(backup) and writable,
            'restore_uid': str(backup.get('uid') or ''),
            'restore_nickname': _plain_nick(backup.get('nickname')),
        }
    # 旧前端仍读顶层状态。新前端仅展示该账号所属产品实际可用的操作。
    writable = any(p['writable'] for p in products.values())
    hint = ''
    if configured and not writable:
        if any(p['invalid'] for p in products.values()):
            hint = '桌面端登录态或备份无法读取，请检查文件后重试。'
        else:
            hint = ('桌面端登录态目录不可写。' if dirs else '未检测到桌面端登录态目录。')
            hint += _setup_hint(deployment)
    return {
        'configured': configured, 'deployment': deployment,
        'mounted': bool(dirs), 'writable': writable,
        'auth_dir': str(dirs[0]) if dirs else '',
        'hint': hint, 'products': products,
    }


def _action_paths(product: str) -> list[Path]:
    paths = _mounted_paths(product)
    writable, reason = check_writable(paths)
    if not writable:
        raise DesktopSwitchError(reason + _setup_hint(_deployment()))
    return paths


def _save_originals(current: dict[Path, dict]) -> None:
    """多路径可能已有不同的会话，每个原件都成功备份后才允许写入。"""
    saved: list[Path] = []
    batch = uuid.uuid4().hex
    try:
        for path, session in current.items():
            backup = _restore_path(path)
            _atomic_write(backup, {
                'session': session, **_session_identity(session), 'saved_at': int(time.time()),
                'batch': batch, 'originals': len(current),
            })
            saved.append(backup)
    except (OSError, ValueError, TypeError) as exc:
        for backup in saved:
            try:
                backup.unlink(missing_ok=True)
            except OSError:
                pass
        raise DesktopSwitchError('无法备份桌面端原登录态，已取消切换。') from exc


def _write_sessions(targets: dict[Path, dict], current: dict[Path, dict]) -> None:
    """新旧路径全部成功才算完成。部分失败时回滚已写路径，保留原备份供重试。"""
    written: list[Path] = []
    removed: dict[Path, tuple[bytes, int]] = {}
    try:
        for path, session in targets.items():
            _atomic_write(path, session)
            written.append(path)
        for path in written:
            marker = Path(str(path) + '.logged-out')
            original = _remove_logout_marker(marker)
            if original is not None:
                removed[marker] = original
    except (OSError, ValueError, TypeError) as exc:
        rollback_failed = False
        for marker, (content, mode) in removed.items():
            try:
                # 不覆盖桌面端在本次操作期间新建的标记。
                fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(content)
            except OSError:
                rollback_failed = True
        for path in reversed(written):
            try:
                if path in current:
                    _atomic_write(path, current[path])
                else:
                    path.unlink(missing_ok=True)
            except (OSError, ValueError, TypeError):
                rollback_failed = True
        message = ('桌面端登录态写入失败，部分路径无法回滚，请检查文件和备份。' if rollback_failed
                   else '桌面端登录态写入失败，未完成操作，请检查目录权限后重试。')
        raise DesktopSwitchError(message) from exc


@contextmanager
def _stable_source(path: Path | None, expected: dict) -> Iterator[None]:
    """只在已配置的账号目录内核对来源，避免写入续期前读到的旧会话。"""
    if path is None:
        yield
        return
    try:
        active, disabled = wb2api._account_paths(path.name, path.parent)
        if not (wb2api._account_exists(active) or wb2api._account_exists(disabled)):
            raise DesktopSwitchError('账号文件已变化，请刷新账号页后重试。')
        with account_mutation_lock(active, disabled):
            if wb2api._account_exists(active) and wb2api._account_exists(disabled):
                raise DesktopSwitchError('同一账号同时存在启用和停用文件，未切换桌面端。')
            if wb2api.read_account_file_any(path.name, path.parent) != expected:
                raise DesktopSwitchError('账号凭证已变化，请刷新账号页后重试。')
            yield
    except RefreshLockBusy as exc:
        raise DesktopSwitchError('该账号正在续期或更新，请稍后再切换桌面端。') from exc
    except (OSError, ValueError) as exc:
        raise DesktopSwitchError('无法核对账号文件，请检查账号目录后重试。') from exc


def switch_account(raw_account: dict, *, product: str | None = None,
                   do_reload: bool = True, source_path: Path | None = None) -> dict:
    """把账号切到 WorkBuddy 桌面端。

    raw_account: 账号池里的账号文件（dict，来自 json.loads）。
    product: cn / global / None（None 时按账号推断）。
    返回 {'uid','product','auth_file','reload_triggered','message'}。
    """
    require_configured()
    account = _normalize_account(raw_account)
    chosen = account['auth']['realm']
    if product is not None and product != chosen:
        raise DesktopSwitchError('账号和桌面端版本不一致，未执行切换。')

    with _SESSION_LOCK, _stable_source(source_path, raw_account):
        paths = _action_paths(chosen)
        current, backups = _read_files(paths)
        uid = account['account']['uid']
        session = build_session(account, next(iter(current.values()), None))
        # 连续切换只备份第一次的会话，直至完整切回后才重新建立备份。
        if not backups and current:
            _save_originals(current)
        _write_sessions({p: session for p in paths}, current)
        written = [str(p) for p in paths]
        try:
            _update_snapshot(chosen, session)
        except Exception:
            pass

    reloaded = _cdp_reload(cdp_port()) if do_reload else False
    name = account['account'].get('nickname') or uid
    # WorkBuddy 5.13+ 已迁移到 ~/.workbuddy/auth，但它对外部文件变更的 fs.watch
    # 在容器挂载卷上常常不触发，且默认没有开 CDP 端口。写文件是可靠的，但若没有
    # CDP reload 成功，必须明确告诉用户重启桌面端才会真正切换 —— 不能让界面显示
    # 「已切换」而用户桌面上还是旧账号（那是此前验收里最困惑的一点）。
    suffix = '，桌面端已自动重载' if reloaded else '，请重启 WorkBuddy 桌面端后生效'
    return {
        'uid': uid,
        'product': chosen,
        'auth_file': written[0],
        'auth_files': written,
        'reload_triggered': reloaded,
        'message': f'已切换到 {name}（{chosen}）{suffix}',
        'need_restart': not reloaded,
    }


def restore_account(product: str, *, do_reload: bool = True,
                    expected_uid: str | None = None) -> dict:
    """从备份切回切换前的原账号。备份不存在 / 不可写时拒绝。"""
    require_configured()
    if product not in PRODUCTS:
        raise DesktopSwitchError(f'不支持的产品：{product}')
    with _SESSION_LOCK:
        paths = _action_paths(product)
        current, backups = _read_files(paths)
        if expected_uid is not None and (not current or any(
                str(s['account']['uid']) != expected_uid for s in current.values())):
            raise DesktopSwitchError('桌面端当前账号已变化，未执行切回。请刷新账号页后重试。')
        if not backups:
            raise DesktopSwitchError('没有可切回的备份（本次会话之前未做过切换）')
        # 旧版只备份一次。兼容备份在旧路径、当前会话在新路径的迁移场景。
        backup = next(iter(backups.values()))
        prev_uid = str(backup['uid'])
        targets = {p: backups.get(p, backup)['session'] for p in paths}
        _write_sessions(targets, current)
        try:
            _update_snapshot(product, targets[paths[0]])
        except Exception:
            pass
        try:
            for path in backups:
                _restore_path(path).unlink(missing_ok=True)
        except OSError as exc:
            raise DesktopSwitchError('已恢复登录态，但无法清除备份。请检查目录权限后再切换。') from exc
    reloaded = _cdp_reload(cdp_port()) if do_reload else False
    # nickname 可能是 WorkBuddy 的加密信封（{$wbEncrypted:1,...}），直接显示会很难看；
    # 只显示纯文本昵称，加密时用 uid 兜底。
    nick = backup.get('nickname') or ''
    if not isinstance(nick, str) or nick.startswith('{') or not nick.strip():
        nick = prev_uid
    return {
        'uid': prev_uid,
        'product': product,
        'reload_triggered': reloaded,
        'message': f'已切回 {nick}' + ('，桌面端已自动重载' if reloaded else '，请重启 WorkBuddy 桌面端后生效'),
        'need_restart': not reloaded,
    }
