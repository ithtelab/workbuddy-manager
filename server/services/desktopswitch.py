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

路径可用环境变量覆盖（便于宿主部署 / 非常规安装位置）：
  WB_DESKTOP_AUTH_DIR     桌面登录态目录，显式指定则完全覆盖平台探测
  WB_DESKTOP_CONFIG_DIR   产品配置目录的根，默认 ~（其下 .workbuddy / .workbuddy-ai）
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
import datetime as dt
import json
import logging
import os
import platform
import re
import shutil
import socket
import struct
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

from .. import config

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
    mac = HOME / 'Library/Application Support/CodeBuddyExtension'
    win = HOME / 'AppData/Local/CodeBuddyExtension'
    lin = HOME / '.local/share/CodeBuddyExtension'
    if system == 'Windows':
        ordered = [win, mac, lin]
    elif system == 'Darwin':
        ordered = [mac, win, lin]
    else:
        ordered = [lin, mac, win]
    # Windows 上也认 APPDATA/LOCALAPPDATA 环境变量（用户目录被重定向时）。
    for env_name in ('LOCALAPPDATA', 'APPDATA'):
        raw = os.environ.get(env_name, '').strip()
        if raw:
            ordered.append(Path(raw).expanduser() / 'CodeBuddyExtension')
    seen: set[str] = set()
    return [p for p in ordered if not (str(p) in seen or seen.add(str(p)))]


def _default_auth_dir() -> Path:
    """探测登录态目录：优先返回真实存在的候选，否则返回当前平台的标准路径。"""
    # 容器场景：宿主 auth 目录被挂进容器时，挂载点本身就是 auth 目录，
    # 优先用它（内容就是 ~/.../Data/Public/auth 的文件）。
    container_mount = Path(os.environ.get('WB_DESKTOP_MOUNT_DIR', '')
                           or str(DEFAULT_CONTAINER_AUTH_DIR))
    if container_mount.is_dir() and any(container_mount.glob('workbuddy-desktop*.info')):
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


class DesktopSwitchError(RuntimeError):
    """切换失败，message 可直接展示给用户。"""


def auth_dir() -> Path:
    raw = os.environ.get('WB_DESKTOP_AUTH_DIR', '').strip()
    return Path(raw).expanduser() if raw else _default_auth_dir()


def config_dir(product: str) -> Path:
    raw = os.environ.get('WB_DESKTOP_CONFIG_DIR', '').strip()
    base = Path(raw).expanduser() if raw else HOME
    return base / ('.workbuddy' if product == 'cn' else '.workbuddy-ai')


def auth_paths(product: str) -> list[Path]:
    """某产品所有需要写入的 .info 路径。

    WorkBuddy 5.13.1+ 把登录态从 CodeBuddyExtension/Data/Public/auth 迁移到了
    产品配置目录下的 auth/（~/.workbuddy/auth、~/.workbuddy-ai/auth），并留下
    `.migrated` 标记；旧版本仍读老路径。两个都写，兼容所有版本。

    顺序：新路径优先（当前生效），老路径随后（兼容 5.9–5.13.0）。
    """
    auth_id = PRODUCTS[product]['auth_id']
    out: list[Path] = []
    # 新路径（5.13.1+）：配置目录/auth/<auth-id>.info
    new = config_dir(product) / 'auth' / (auth_id + '.info')
    out.append(new)
    # 老路径（<=5.13.0）：容器挂载点或 CodeBuddyExtension/Data/Public/auth
    old = auth_dir() / (auth_id + '.info')
    if old != new and old not in out:
        out.append(old)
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
    """按 realm / domain 推断 CN 版还是国际版。"""
    auth = account.get('auth') or {}
    realm = str(auth.get('realm') or '').lower()
    domain = str(auth.get('domain') or '').lower()
    if realm in ('global', 'overseas', 'ai') or 'workbuddy.ai' in domain or 'codebuddy.ai' in domain:
        return 'global'
    return 'cn'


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

    src_a = raw.get('account') if isinstance(raw.get('account'), dict) else {}
    src_auth = raw.get('auth') if isinstance(raw.get('auth'), dict) else {}
    a = {
        'uid': pick(src_a, 'uid', 'user_id', 'userId'),
        'nickname': pick(src_a, 'nickname', 'nick_name', 'nickName') or '',
        'enterpriseId': pick(src_a, 'enterpriseId', 'enterprise_id') or '',
    }
    auth = {
        'accessToken': pick(src_auth, 'accessToken', 'access_token'),
        'refreshToken': pick(src_auth, 'refreshToken', 'refresh_token'),
        'expiresAt': pick(src_auth, 'expiresAt', 'expires_at'),
        'domain': pick(src_auth, 'domain') or 'www.codebuddy.cn',
        'realm': pick(src_auth, 'realm') or 'cn',
    }
    if not a['uid'] or not auth['accessToken'] or not auth['refreshToken']:
        raise DesktopSwitchError('账号文件缺少 uid / accessToken / refreshToken')
    return {'account': a, 'auth': auth}


def build_session(account: dict, prev: dict | None = None) -> dict:
    """账号文件 -> 官方桌面端 .info 会话。"""
    src_a, src_auth = account['account'], account['auth']
    now_ms = int(time.time() * 1000)
    now_s = now_ms // 1000
    exp_s = int(src_auth.get('expiresAt') or _jwt_exp(src_auth['accessToken']) or (now_s + 2592000))
    refresh_exp_s = _jwt_exp(src_auth['refreshToken']) or (exp_s + 2591999)
    auth = {
        'accessToken': src_auth['accessToken'],
        'refreshToken': src_auth['refreshToken'],
        'tokenType': 'Bearer',
        'scope': 'openid profile offline_access',
        'domain': src_auth.get('domain') or 'www.codebuddy.cn',
        'lastRefreshTime': now_ms,
        'expiresAt': exp_s * 1000,                 # 秒 -> 毫秒，关键
        'refreshExpiresAt': refresh_exp_s * 1000,
        'expiresIn': max(0, exp_s - now_s),
        'refreshExpiresIn': max(0, refresh_exp_s - now_s),
    }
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


def _remove_logout_marker(auth_path: Path) -> None:
    marker = Path(str(auth_path) + '.logged-out')
    if marker.exists():
        try:
            marker.unlink()
        except OSError:
            pass


def _update_snapshot(product: str, session: dict) -> None:
    """首屏骨架缓存：不更新会导致下次冷启动先显示旧账号昵称。"""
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
        'nickname': acct['nickname'],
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


def check_writable() -> tuple[bool, str]:
    """检查桌面登录态目录是否可写（供前端"诊断权限"用）。

    检查所有产品（cn/global）的新旧路径，任一存在且可写即可。
    返回 (可写, 详情)。沙箱 / Docker 里通常不可写，给出清晰原因。
    """
    dirs: list[Path] = []
    for product in PRODUCTS:
        for p in auth_paths(product):
            if p.parent.is_dir() and p.parent not in dirs:
                dirs.append(p.parent)
    if not dirs:
        return False, ('桌面登录态目录不存在（本机未安装 WorkBuddy 桌面端？'
                       '或容器未挂载宿主 auth 目录？）')
    first_err = ''
    for d in dirs:
        probe = d / '.wb-manager-write-test'
        try:
            probe.write_text('')
            probe.unlink()
            return True, f'可写：{d}'
        except Exception as e:
            first_err = first_err or f'{d}（{type(e).__name__}: {e}）'
    return False, f'目录不可写：{first_err}'


def _session_identity(path: Path) -> dict:
    """读 .info 的当前登录身份（uid / nickname），失败返回空。"""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        acct = data.get('account') or {}
        return {'uid': acct.get('uid') or '', 'nickname': _plain_nick(acct.get('nickname'))}
    except Exception:
        return {}


def _plain_nick(nick: Any) -> str:
    """WorkBuddy .info 里 nickname 可能是加密信封；只回传纯文本昵称。"""
    if not isinstance(nick, str) or not nick.strip() or nick.lstrip().startswith('{'):
        return ''
    return nick


def _restore_path(auth_path: Path) -> Path:
    return Path(str(auth_path) + _RESTORE_SUFFIX)


def desktop_status() -> dict:
    """桌面登录态状态：供前端判断是否可切换 / 是否需要引导挂载 / 是否可切回。

    返回：
      mounted: 是否探测到真实桌面 auth 目录（容器未挂载时为 False）
      writable: 目录是否可写（只有可写才允许切换）
      auth_dir: 当前使用的路径
      hint: 未就绪时的引导文案
      products: cn/global 各自的当前 uid、是否可切回、备份里的原账号信息
    """
    d = auth_dir()
    # 5.13.1+ 新路径 ~/.workbuddy/auth 也要算"已挂载/存在"
    dirs = [p.parent for product in PRODUCTS for p in auth_paths(product) if p.parent.is_dir()]
    mounted = bool(dirs)
    writable = False
    hint = ''
    if not mounted:
        hint = ('未检测到 WorkBuddy 桌面端登录态目录。若 manager 运行在容器中，'
                '请把宿主 auth 目录挂载到 /host-workbuddy-auth '
                '（见 docker-compose.yml 的 WB_DESKTOP_AUTH_HOST），然后重建容器。')
    else:
        writable, detail = check_writable()
        if not writable:
            hint = detail

    products: dict[str, dict] = {}
    for key, meta in PRODUCTS.items():
        # 从新路径优先读当前登录身份，读不到再退回老路径
        current: dict = {}
        auth_path = auth_paths(key)[0]
        for p in auth_paths(key):
            ident = _session_identity(p)
            if ident.get('uid'):
                current = ident
                auth_path = p
                break
        rp = _restore_path(auth_path)
        backup: dict = {}
        # 备份可能写在任意一条路径旁（取决于切换时哪条存在），把所有路径的备份都找一遍；
        # 只查 auth_path 那条会漏 —— 典型：global 备份在老路径、uid 从新路径读到。
        rp = next((_restore_path(p) for p in auth_paths(key)
                   if _restore_path(p).is_file()), rp)
        if rp.is_file():
            try:
                b = json.loads(rp.read_text(encoding='utf-8'))
                backup = {'uid': b.get('uid') or '', 'nickname': _plain_nick(b.get('nickname'))}
            except Exception:
                backup = {}
        products[key] = {
            'current_uid': current.get('uid', ''),
            'current_nickname': current.get('nickname', ''),
            'can_restore': bool(backup.get('uid')),
            'restore_uid': backup.get('uid', ''),
            'restore_nickname': backup.get('nickname', ''),
        }
    return {
        'mounted': mounted,
        'writable': writable,
        'auth_dir': str(d),
        'hint': hint,
        'products': products,
    }


def switch_account(raw_account: dict, *, product: str | None = None,
                   do_reload: bool = True) -> dict:
    """把账号切到 WorkBuddy 桌面端。

    raw_account: 账号池里的账号文件（dict，来自 json.loads）。
    product: cn / global / None（None 时按账号推断）。
    返回 {'uid','product','auth_file','reload_triggered','message'}。
    """
    account = _normalize_account(raw_account)
    chosen = product or choose_product(account)
    if chosen not in PRODUCTS:
        raise DesktopSwitchError(f'不支持的产品：{chosen}')

    paths = auth_paths(chosen)
    writable_paths = [p for p in paths if p.parent.is_dir()]
    if not writable_paths:
        raise DesktopSwitchError(
            f'桌面登录态目录不存在：{[str(p.parent) for p in paths]}。'
            '切换功能需要在装有 WorkBuddy 桌面端的宿主机上运行；'
            'Docker 部署请设置 WB_DESKTOP_AUTH_DIR 指向宿主机的 auth 目录。')
    # 只有至少一个目标目录可写才允许切换
    writable, detail = check_writable()
    if not writable:
        raise DesktopSwitchError(f'桌面登录态不可写，禁止切换：{detail}')

    # 优先从新路径读旧会话（5.13.1+ 生效），读不到再退回老路径；
    # 备份 / 继承字段都基于这个"真实生效"的会话。
    auth_path = writable_paths[0]
    for p in writable_paths:
        if p.is_file():
            auth_path = p
            break

    uid = account['account']['uid']
    prev: dict | None = None
    if auth_path.exists():
        try:
            prev = json.loads(auth_path.read_text(encoding='utf-8'))
        except Exception:
            prev = None
    # 切换前整份备份当前 .info（含原账号 token）：切回时必须连同凭据一起恢复。
    # 关键：备份只在"还没有备份"时写一次 —— 连续切换多个账号时不能覆盖，
    # 否则备份变成"上一个账号"，点切回就回不到最初的那个账号了。
    # 备份在 restore_account 成功后才删除，届时会重新建立新的"最初账号"备份。
    restore_paths = [_restore_path(p) for p in paths]
    has_backup = any(rp.is_file() for rp in restore_paths)
    if not has_backup and prev is not None:
        try:
            # 写到当前生效 .info 旁边的备份（auth_path 一定存在且可写）
            _atomic_write(_restore_path(auth_path), {
                'session': prev,
                'uid': (prev.get('account') or {}).get('uid') or '',
                'nickname': (prev.get('account') or {}).get('nickname') or '',
                'saved_at': int(time.time()),
            })
        except Exception:
            pass  # 备份失败不阻断切换
    session = build_session(account, prev)

    # 双写：新路径（当前生效）+ 老路径（兼容旧版）。哪个目录存在写哪个，
    # 目录不存在就跳过（容器里可能只挂了其中一个）。
    written: list[str] = []
    errors: list[str] = []
    for p in writable_paths:
        try:
            _remove_logout_marker(p)
            _atomic_write(p, session)
            written.append(str(p))
        except Exception as e:
            errors.append(f'{p}: {e}')
    if not written:
        raise DesktopSwitchError(f'写入桌面登录态失败：{"; ".join(errors)}')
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


def restore_account(product: str, *, do_reload: bool = True) -> dict:
    """从备份切回切换前的原账号。备份不存在 / 不可写时拒绝。"""
    if product not in PRODUCTS:
        raise DesktopSwitchError(f'不支持的产品：{product}')
    paths = auth_paths(product)
    # 备份写在哪个路径就从哪个路径读（切换时对每个可写路径都做了备份）
    rp = next((_restore_path(p) for p in paths if _restore_path(p).is_file()), None)
    if rp is None:
        raise DesktopSwitchError('没有可切回的备份（本次会话之前未做过切换）')
    writable, detail = check_writable()
    if not writable:
        raise DesktopSwitchError(f'桌面登录态不可写，禁止切回：{detail}')
    try:
        backup = json.loads(rp.read_text(encoding='utf-8'))
    except Exception as e:
        raise DesktopSwitchError(f'备份文件损坏：{e}') from e
    prev_uid = str(backup.get('uid') or '')
    session = backup.get('session')
    if not prev_uid or not isinstance(session, dict):
        raise DesktopSwitchError('备份缺少会话或 uid，无法切回')
    # 直接恢复整份原始 .info（含原账号 token）——uid 与凭据必须来自同一账号。
    # 双写所有存在的路径，并清除所有备份。
    written = 0
    for p in paths:
        if not p.parent.is_dir():
            continue
        try:
            _remove_logout_marker(p)
            _atomic_write(p, session)
            written += 1
        except Exception:
            pass
    if not written:
        raise DesktopSwitchError('切回失败：所有目标路径都不可写')
    try:
        _update_snapshot(product, session)
    except Exception:
        pass
    for p in paths:
        try:
            _restore_path(p).unlink()
        except Exception:
            pass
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
