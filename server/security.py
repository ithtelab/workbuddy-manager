"""管理端鉴权：PBKDF2 密码、HMAC 签名 Cookie 会话、登录防爆破。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import math
import os
import secrets
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from fastapi import Depends, HTTPException, Request

from . import config, tokensvc
from .iputil import client_ip
from .iputil import _is_trusted_proxy  # noqa: SLF001 —— 与 client_ip 同一份可信代理判据

_fail: dict[str, list] = {}
MAX_FAILS = 5
LOCK_SECONDS = 600


# ── 密码哈希 ─────────────────────────────────────────────
def make_hash(pwd: str, iterations: int = 260000) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac('sha256', pwd.encode(), bytes.fromhex(salt), iterations)
    return f'pbkdf2_sha256${iterations}${salt}${digest.hex()}'


def verify_pwd(pwd: str, stored: str) -> bool:
    try:
        algo, iters, salt, expect = stored.split('$')
        if algo != 'pbkdf2_sha256':
            return False
        digest = hashlib.pbkdf2_hmac('sha256', pwd.encode(), bytes.fromhex(salt), int(iters))
        return hmac.compare_digest(digest.hex(), expect)
    except Exception:
        return False


# ── 管理端密码策略 ─────────────────────────────────────
#
# 生产事故复盘：公网面板的 admin 密码被设成了 `admin123`，攻击者直接登录，
# 导出了全部账号凭据。登录失败锁定拦不住「已知弱口令」——必须在设置密码时
# 就拒绝，而不是等到被撞开以后。这里只做最小、确定的规则：
#   · 至少 12 位；
#   · 常见弱口令（含 admin/password/123456 等变体）直接拒绝；
#   · 不允许「用户名 + 纯数字」；
#   · 不允许纯数字或单一重复字符。
# 不做复杂度打分/字典工程：规则越复杂越容易误伤，真正兜底的是长度与黑名单。
MIN_PASSWORD_LENGTH = 12

_WEAK_PASSWORDS = frozenset({
    'admin', 'admin123', 'admin1234', 'admin12345', 'admin123456',
    'admin1234567', 'admin12345678', 'admin123456789',
    'password', 'password123', 'password1234', 'password12345',
    '123456789012', '1234567890123', '12345678901234',
    'qwertyuiop', 'qwerty123456', 'qwertyuiop123',
    'workbuddy', 'workbuddy123', 'workbuddy1234', 'workbuddy2024',
    'letmein12345', 'iloveyou1234', '111111111111', '000000000000',
})


def password_problem(pwd: str, username: str = '') -> str | None:
    """返回密码不合规的原因；合规返回 None。

    给 bootstrap（WB_ADMIN_PASSWORD）、新建用户、重置密码共用同一套判据，
    避免「启动时能设弱口令、界面改密码时却被拦」这种不一致。
    """
    value = str(pwd or '')
    if len(value) < MIN_PASSWORD_LENGTH:
        return f'密码至少 {MIN_PASSWORD_LENGTH} 位'
    low = value.lower()
    if low in _WEAK_PASSWORDS:
        return '密码过于常见，请换一个'
    if username:
        user = str(username).strip().lower()
        if user and low.startswith(user) and low[len(user):].isdigit():
            return '密码不能是用户名加数字'
    if value.isdigit():
        return '密码不能全是数字'
    if len(set(value)) == 1:
        return '密码不能是重复字符'
    return None


def weak_admin_passwords() -> list[str]:
    """启动时检测**存量**管理员是否仍在用已知弱口令。

    新密码在设置入口就被拦了，但升级上来的 users.json 里可能已经有
    `admin123` 这类值（本次生产事故就是如此）。这里只拿小的静态黑名单去比对
    哈希，命中就返回用户名，让启动日志能明确点出来；不直接拒绝启动——
    否则用户会被锁在面板外，连改密码的入口都没有。
    """
    try:
        cfg = load_users()
    except Exception:  # noqa: BLE001
        return []
    found: list[str] = []
    for item in cfg.get('users', []):
        if item.get('role') != 'admin':
            continue
        stored = str(item.get('pwd_hash') or '')
        for candidate in _WEAK_PASSWORDS:
            if verify_pwd(candidate, stored):
                found.append(str(item.get('username') or ''))
                break
    return found

_DUMMY_HASH: str | None = None


def dummy_verify(pwd: str) -> None:
    """对一份固定的哑哈希完整跑一遍 PBKDF2，丢弃结果。

    登录时用户不存在会短路跳过 PBKDF2（260000 轮，毫秒级时间差），响应快慢
    因此暴露"用户名是否存在"——管理端默认必有 admin，价值有限，但公网服务
    不该留这个侧信道。用户不存在的分支先跑一次本函数，把耗时对齐。
    """
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = make_hash(secrets.token_urlsafe(24))
    verify_pwd(pwd, _DUMMY_HASH)


# ── 用户存储 ─────────────────────────────────────────────
_users_lock = threading.RLock()


@contextmanager
def edit_users() -> Iterator[dict]:
    """把同一面板进程的读、改、原子替换串起来，避免并发写丢掉会话吊销或角色变更。"""
    with _users_lock:
        cfg = load_users()
        yield cfg
        save_users(cfg)


def load_users() -> dict:
    """读取 users.json。

    **绝不因解析失败而自动重建**：原实现在文件损坏（半写、磁盘满、进程被杀、
    手工改坏）时直接 `bootstrap_users()`，那会**生成新 secret + 新随机密码的
    admin 并原地覆盖写回**——结果是全部账号（含其他管理员）被静默清空、
    所有人的会话失效，而新密码只打印在 stderr 里。一次瞬时故障就足以让
    管理面「重启」，且现场被覆盖、无法复盘。实测复现过。

    现在：文件不存在 → 首次启动，正常 bootstrap；
          文件存在但读不了/解析不了 → 抛错，让请求失败并保留现场。
    """
    config.ensure_dirs()
    if not config.USERS_FILE.exists():
        with _users_lock:
            if not config.USERS_FILE.exists():
                return bootstrap_users()
    try:
        data = json.loads(config.USERS_FILE.read_text(encoding='utf-8'))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            f'用户文件损坏，拒绝自动重建以保护现场：{config.USERS_FILE}（{exc}）。'
            '请先备份该文件，再用备份恢复；若确需重置，手动删除该文件后重启。'
        ) from exc
    if not isinstance(data, dict) or not isinstance(data.get('users'), list):
        raise RuntimeError(f'用户文件结构异常：{config.USERS_FILE}')
    if not data.get('secret'):
        raise RuntimeError(f'用户文件缺少 secret：{config.USERS_FILE}')
    return data


def _restrict_permissions(path) -> None:
    """把敏感文件权限收紧到仅属主可读写（0600）。

    users.json 里存着**签发会话 Cookie 的 secret**——拿到它就能伪造任意角色
    （含 admin）的登录态。因此它属于最高敏感级，不应让同主机的其他用户读到。
    Windows 上 os.chmod 只影响只读位，无实际意义，故静默忽略失败。
    """
    import os
    import stat
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass


def save_users(data: dict) -> None:
    """原子写入 users.json。

    为什么必须原子：原实现直接 `O_TRUNC` 覆盖，**写窗口内被杀进程/断电/磁盘满
    就会留下半截文件**，进而触发（修复前的）自动重建 → 全部账号被清空。
    现在改为「写临时文件 → fsync → os.replace」：替换是原子的，读者要么看到
    旧内容、要么看到新内容，永远不会看到半截。

    临时文件同样以 0600 创建，避免"先写后改权限"之间出现可被他人读取的窗口。

    **失败时绝不退化成非原子直写**：那样等于把刚堵上的损坏路径又打开一次。
    替换失败就报错，让调用方看到（旧文件此时仍完好，可安全重试）。
    """
    config.ensure_dirs()
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    target = config.USERS_FILE
    tmp = target.with_name(f'.{target.name}.tmp')

    # 支持不支持 O_CREAT 指定 mode 的平台：退化为默认权限创建后再 chmod
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    except OSError:
        fd = None

    try:
        if fd is not None:
            with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())  # 落盘后再替换，避免断电留下空/半截文件
        else:
            # 先写临时文件（非目标文件），仍然保证目标只在原子替换时改变
            tmp.write_text(payload, encoding='utf-8')
        _restrict_permissions(tmp)
        os.replace(tmp, target)  # 原子替换：要么旧、要么新，不会半截
        _restrict_permissions(target)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        # 旧文件未被触碰，保持完好；把失败暴露出去让上层处理
        raise


def bootstrap_users() -> dict:
    """首次启动：创建 admin 用户，密码取 WB_ADMIN_PASSWORD 或随机生成。"""
    import os
    import sys

    env_pwd = os.environ.get('WB_ADMIN_PASSWORD', '').strip()
    if env_pwd:
        problem = password_problem(env_pwd, 'admin')
        if problem:
            raise RuntimeError(
                f'WB_ADMIN_PASSWORD 不符合管理端密码策略：{problem}。'
                f'请使用至少 {MIN_PASSWORD_LENGTH} 位、非常见弱口令的密码。'
            )
    # 随机密码也留足长度；token_urlsafe(12) 约 16 字符。
    pwd = env_pwd or secrets.token_urlsafe(12)
    data = {
        'secret': config.new_secret(),
        'users': [{'username': 'admin', 'role': 'admin', 'pwd_hash': make_hash(pwd)}],
        'api_keys': [],
    }
    save_users(data)
    if not env_pwd:
        _write_initial_password_file(pwd)
        print('=' * 60, file=sys.stderr)
        print('[WorkBuddy Manager] 已生成初始管理员账号', file=sys.stderr)
        print(f'  用户名: admin', file=sys.stderr)
        print(f'  密码  : {pwd}', file=sys.stderr)
        print('  请登录后立即在「设置 → 管理用户」中修改密码。', file=sys.stderr)
        print('=' * 60, file=sys.stderr)
    return data


def initial_password_path() -> Path:
    """初始密码落盘文件的位置（与 users.json 同级）。"""
    return config.USERS_FILE.with_name('initial-admin-password.txt')


def _write_initial_password_file(pwd: str) -> None:
    """把随机生成的初始密码落盘，0600。

    为什么必须留一份：随机密码**只在 stderr 打一次**（issue #179）。journal 会被
    轮转、安装脚本可能因为竞态没抓到、用户在几屏日志里也可能翻过去 —— 一旦错过，
    库里只有 pbkdf2 哈希，`users.json` 里也读不出明文，于是**没有任何办法登录**。
    落一份明文 + 登录页指路，是唯一能把这个死结解开的办法。

    权限与 users.json 同级（仅属主可读写）：那已经是能伪造任意管理员会话的
    secret 所在，再多一个同样只属主可读的明文密码不改变暴露面。

    改过密码后由 clear_initial_password_file() 抹掉。
    """
    target = initial_password_path()
    try:
        # 与 save_users 同样的降级写法：不支持 O_CREAT mode 的平台上退化为
        # 写完再 chmod，并继续收紧权限。
        try:
            fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        except OSError:
            fd = None
        if fd is not None:
            with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                fh.write(f'{pwd}\n')
        else:
            target.write_text(f'{pwd}\n', encoding='utf-8')
        _restrict_permissions(target)
    except OSError:
        # 写不进去也不能影响启动：日志里那条记录仍然是唯一副本。
        pass


def clear_initial_password_file() -> None:
    """密码被改掉（或显式重置）后，抹掉明文副本。

    留着旧密码文件等于给了一份永远有效的凭据 —— 那正是 issue #179 想要的
    「找回来」能力用过期的方式继续生效，安全上不能接受。
    """
    try:
        initial_password_path().unlink(missing_ok=True)
    except OSError:
        pass


# ── 会话签名 ─────────────────────────────────────────────
def _sign(payload: str, secret: str) -> str:
    sig = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f'{payload}|{sig}'.encode()).decode()


def _unsign(token: str, secret: str) -> dict | None:
    try:
        raw = base64.urlsafe_b64decode(token.encode()).decode()
        payload, sig = raw.rsplit('|', 1)
        expect = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expect, sig):
            return None
        obj = json.loads(payload)
        if obj.get('exp', 0) <= time.time():
            return None
        return obj
    except Exception:
        return None


def issue_token(username: str, role: str, *, orig: int | None = None,
                users: dict | None = None) -> str:
    """签发会话 cookie。滑动续期由 renew_session 保留旧版本号和截止时间。

    载荷里带 `sv`（session version）：该用户当前的会话版本号。改密码 / 改角色 /
    「吊销会话」都会递增它，于是**已签发的 cookie 立即失效**——否则被盗会话
    即使改了密码也还能继续用。role 仍写进载荷仅作展示参考，
    鉴权一律以用户表为准（见 current_user）。

    两个时间基准，别混：
      · `iat`  本次签发/续期时刻 —— **滑动的基准**（多久没活动就失效）；
      · `orig` 首次登录时刻 —— **绝对上限的基准**，续期**不延长**它。
    分开的理由：只有 `iat` 的话，被盗会话只要定期发一个请求就能无限续命；
    只有 `orig` 的话，天天用的人也要按点重登（惩罚常用者、放过闲置者，正好反了）。
    两者叠加才是「常用不打扰、闲置会过期、且总寿命有硬上限」。
    """
    now = int(time.time())
    started = int(orig or now)
    # 登录使用核验密码时的同一份用户快照。核验期间如已改密或吊销，
    # 旧密码对应的会话不能获得新版本号。
    cfg = users if users is not None else load_users()
    sv = session_version(cfg, username)
    payload = json.dumps(
        {'username': username, 'role': role, 'sv': sv, 'sid': secrets.token_urlsafe(18),
         'iat': now, 'orig': started,
         'exp': started + config.SESSION_DAYS * 86400}
    )
    return _sign(payload, cfg['secret'])


def renew_session(token: str) -> str | None:
    """仅更新活动时间，保留签发时的身份、会话版本与绝对截止时间。"""
    cfg = load_users()
    obj = _unsign(token, cfg['secret'])
    if not obj or idle_expired(obj) or not needs_renewal(obj):
        return None
    username = obj.get('username')
    row = next((u for u in cfg['users'] if u.get('username') == username), None)
    if not username or not row or _session_revoked(row, obj):
        return None
    now = int(time.time())
    started = obj.get('orig')
    if not isinstance(started, int) or not 0 < started <= now:
        return None
    # 管理员缩短会话期限时取较早的时间，调长时也不能替旧会话延寿。
    expires = min(obj['exp'], started + config.SESSION_DAYS * 86400)
    if expires <= now:
        return None
    if expires < obj['exp']:
        # 同一登录早先签发的副本可能仍有更长的有效期。退出时必须覆盖它们。
        obj.setdefault('original_exp', obj['exp'])
    return _sign(json.dumps({**obj, 'iat': now, 'exp': expires}), cfg['secret'])


def idle_expired(obj: dict) -> bool:
    """会话是否因**闲置**超时而失效。

    关闭空闲判定时（`SESSION_IDLE_HOURS` = 0）**不看 `iat`**：此时会话寿命完全
    由载荷里的 `exp`（总时长）决定，缺 `iat` 不构成风险，再拒绝一次就是白踢用户
    ——而且升级前签发的旧 cookie 本来就都没有 `iat`，那种部署一升级会被立刻
    全部登出，与「我特意关掉了空闲判定」的意图相反。

    开启时空缺 `iat` 一律判失效：那时确实无法判断它「多久没活动」，不能假设刚活动过
    （fail-open）。代价是一次性重新登录，已在 CHANGELOG 说明。
    """
    if config.SESSION_IDLE_HOURS <= 0:
        return False
    iat = obj.get('iat')
    if not isinstance(iat, int) or iat <= 0:
        return True
    return (time.time() - iat) > config.SESSION_IDLE_HOURS * 3600


def needs_renewal(obj: dict) -> bool:
    """是否该给这个会话**续期**（滑动窗口）。

    只在走过 1/3 空闲窗口时才续：每次请求都重签会让 cookie 频繁变化，
    也没有额外收益（真正的约束是「多久没活动」，不是「签了几次」）。
    空闲判定关闭时（0）自然也不续期。
    """
    iat = obj.get('iat')
    if not isinstance(iat, int) or iat <= 0:
        return False
    hours = config.SESSION_IDLE_HOURS
    if hours <= 0:
        return False
    return (time.time() - iat) > (hours * 3600) / 3


def cookie_secure(request: Request) -> bool:
    """会话 cookie 是否带 `Secure` 标志。`WB_SECURE_COOKIE` = auto | true | false。

    `auto` 的判据是 `X-Forwarded-Proto`（反代终止 TLS 时由它告知原始协议）。
    该头与 X-Real-IP 一样是普通请求头，只在 **TCP 对端是可信代理**时才采信
    （与 `iputil.client_ip` 同一份判据）：直连的攻击者发
    `X-Forwarded-Proto: http` 不能让 HTTPS 部署漏发 `Secure`。

    **这里有个隐蔽的失效形态**：反代没传该头时（1Panel / nginx 默认配置就未必传），
    后端只看到明文 HTTP，于是 `auto` 静默地不加 `Secure` —— 而用户访问的确实是
    HTTPS，他以为自己受保护。这类「以为安全其实没有」比明确的报错更危险，
    所以下面加了 `insecure_cookie_warning()`，在日志里明确点出来。
    """
    setting = config.SECURE_COOKIE.lower()
    if setting in ('true', '1'):
        return True
    if setting in ('false', '0'):
        return False
    proto = request.scope.get('scheme') or request.url.scheme
    peer = request.client.host if request.client else ''
    if config.TRUST_PROXY and _is_trusted_proxy(peer):
        proto = request.headers.get('x-forwarded-proto', proto)
    return proto == 'https'


def insecure_cookie_warning(request: Request) -> str:
    """返回「cookie 没带 Secure 但很可能该带」的告警文案；否则空串。

    判定用的信号都是**反代存在**的旁证，任一成立就提示：
      · `X-Forwarded-For` / `X-Real-IP` 存在 —— 请求经过了反代；
      · `X-Forwarded-Proto` 缺失或非 https —— 正是「少了这一句」的场景。
    两个都没有（直连本机 HTTP）时不提示：那是本地调试的正常形态。
    """
    if cookie_secure(request):
        return ''
    setting = config.SECURE_COOKIE.lower()
    if setting in ('false', '0'):
        return ''          # 用户显式关掉了，尊重其选择，不再唠叨
    behind_proxy = bool(request.headers.get('x-forwarded-for')
                        or request.headers.get('x-real-ip')
                        or request.headers.get('x-forwarded-host'))
    if not behind_proxy:
        return ''
    return (
        '会话 Cookie 未带 Secure 标志，但请求经过了反向代理。'
        '若外部访问是 HTTPS，说明反代没有透传 X-Forwarded-Proto —— '
        '请在反代配置里加 `proxy_set_header X-Forwarded-Proto $scheme;`，'
        '或直接设 WB_SECURE_COOKIE=true 固定开启。'
        '（未带 Secure 时，浏览器可能在明文 HTTP 下也发送该 Cookie。）'
    )


# ── 登录防爆破 ───────────────────────────────────────────
# 按 IP 与按用户名双维度计数：
#   - 按 IP：防单机爆破（配合修正后的真实 IP 解析才有效）
#   - 按用户名：防「换 IP 打同一账号」的分布式爆破
# 注意：两个字典都设有容量上限，避免被大量不同 IP/用户名撑爆内存。
_fail: dict[str, list] = {}
_user_fail: dict[str, list] = {}
MAX_FAILS = 5
LOCK_SECONDS = 600
MAX_TRACKED = 5000


def _rate_env_int(name: str, default: int, *, minimum: int) -> int:
    """读正整数环境变量；留空/非法/过小都回落到默认值。"""
    raw = str(os.environ.get(name, '')).strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


# 全局登录失败限速（issue #508）。
#
# 按 IP / 按用户名的锁定挡不住「每个 IP 只试一次」的分布式爆破：每个新 IP
# 都能进到 PBKDF2 校验（260000 轮），大量并发会把面板 CPU 打满，即使密码
# 没被猜中，管理面也已经不可用。
#
# 这里统计**所有来源的失败次数**（不是成功次数，也不是普通请求）：
#   · 达到上限后，后续登录请求在密码校验之前直接 429，CPU 不再被继续消耗；
#   · 窗口结束后自动恢复，不写库、不依赖重启；
#   · 成功登录不占用预算，也不会重置攻击者的预算（否则攻击者猜中一次
#     就能把计数清零，虽然那时已经晚了）。
#
# 默认 60 次/分钟：正常管理端远达不到；分布式爆破即使持续打，每分钟最多
# 只买得到 60 次猜测（12 位以上随机密码在可行时间内猜不中），而面板的
# 其它接口与已登录会话不受影响。
LOGIN_RATE_MAX = _rate_env_int('WB_LOGIN_RATE_MAX', 60, minimum=5)
LOGIN_RATE_WINDOW = _rate_env_int('WB_LOGIN_RATE_WINDOW', 60, minimum=10)

_login_rate_count = 0
_login_rate_start = 0.0


def reset_login_rate() -> None:
    """清空全局失败窗口（测试用；进程重启也会自然清空）。"""
    global _login_rate_count, _login_rate_start
    _login_rate_count = 0
    _login_rate_start = 0.0


def login_rate_limited() -> tuple[bool, int]:
    """当前是否应拒绝登录尝试；第二个返回值是建议的 Retry-After 秒数。

    只读判断，不增加计数——计数发生在密码校验失败之后（record_login_failure）。
    这样正确密码不会被「别人的失败」提前消耗预算，攻击者也无法靠成功登录清零。
    """
    now = time.time()
    if not _login_rate_start:
        return False, 0
    elapsed = now - _login_rate_start
    if elapsed >= LOGIN_RATE_WINDOW:
        return False, 0
    if _login_rate_count < LOGIN_RATE_MAX:
        return False, 0
    return True, max(1, int(LOGIN_RATE_WINDOW - elapsed))


def record_login_failure() -> None:
    """记一次全局登录失败；窗口过期后从当前失败重新开始计数。"""
    global _login_rate_count, _login_rate_start
    now = time.time()
    if not _login_rate_start or now - _login_rate_start >= LOGIN_RATE_WINDOW:
        _login_rate_start = now
        _login_rate_count = 1
        return
    _login_rate_count += 1


def _prune(store: dict[str, list]) -> None:
    """超限时淘汰**已经过了锁定窗口**的条目，绝不整体清空。

    为什么不能清空：这些字典承载登录失败计数。原实现超限即 `store.clear()`，
    于是攻击者只要用大量不存在的用户名（或伪造来源 IP）把字典灌满，就能
    **顺手把 admin 的锁定计数一起抹掉**，之后可以无限猜密码。
    「宁可放宽也不被撑爆」这个取舍对内存成立，但对**安全计数器**不成立。

    淘汰规则按安全性排序：
      1. 只淘汰 `first` 已超过 LOCK_SECONDS 的条目（它们本来就不再锁定谁）
      2. 仍在锁定窗口内的条目**一条都不动**——哪怕因此略微超出上限
    这样上限不再是硬保证，但超出的部分有界（窗口内最多被灌这么多条），
    而「锁定不可被抹掉」这个安全属性是硬的。上限的意义是防内存爆炸，
    LOCK_SECONDS 只有 10 分钟，窗口内的条目数受请求速率与时间共同约束。
    """
    if len(store) <= MAX_TRACKED:
        return
    now = time.time()
    expired = [k for k, v in store.items() if (now - v[1]) >= LOCK_SECONDS]
    if not expired:
        # 全都在锁定窗口内：不清空、不淘汰。宁可暂时超出上限，也不能放宽锁定。
        return
    # 优先淘汰最旧的过期条目，留一点余量避免每次请求都触发
    for k in sorted(expired, key=lambda k: store[k][1])[: len(expired)]:
        store.pop(k, None)


def login_blocked(ip: str, username: str | None = None) -> bool:
    now = time.time()
    cnt, first = _fail.get(ip, [0, 0.0])
    if cnt >= MAX_FAILS and (now - first) < LOCK_SECONDS:
        return True
    if username:
        key = username.lower()
        ucnt, ufirst = _user_fail.get(key, [0, 0.0])
        if ucnt >= MAX_FAILS and (now - ufirst) < LOCK_SECONDS:
            # 按用户名的锁定是为了防「换 IP 爆破同一账号」，但它同时给了匿名者
            # 一件武器：对 admin 提交 5 次错误密码就能把**从未输错**的管理员
            # 也锁在门外（远程锁定 DoS）。所以这里只拦**自己也失败过**的来源
            # IP：爆破者每个 IP 都有失败记录，照样被拦；干净的管理员 IP 不受
            # 牵连（它自己的输错次数仍由上面的按 IP 计数管着）。
            icnt, ifirst = _fail.get(ip, [0, 0.0])
            if icnt > 0 and (now - ifirst) < LOCK_SECONDS:
                return True
    return False


def record_fail(ip: str, username: str | None = None) -> None:
    now = time.time()
    cnt, first = _fail.get(ip, [0, now])
    if (now - first) >= LOCK_SECONDS:
        cnt, first = 0, now
    _fail[ip] = [cnt + 1, first]

    if username:
        key = username.lower()
        ucnt, ufirst = _user_fail.get(key, [0, now])
        if (now - ufirst) >= LOCK_SECONDS:
            ucnt, ufirst = 0, now
        _user_fail[key] = [ucnt + 1, ufirst]

    _prune(_fail)
    _prune(_user_fail)


def clear_fail(ip: str, username: str | None = None) -> None:
    _fail.pop(ip, None)
    if username:
        _user_fail.pop(username.lower(), None)


# ── 会话吊销 ─────────────────────────────────────────────
# 每个用户带一个会话版本号 sv（存在 users.json 的该用户条目上，缺省 0）。
# 递增它 = 立即让该用户已签发的所有 cookie 失效。用于：
#   - 改密码后（被盗会话不能继续用）
#   - 改角色后（旧权限快照作废）
#   - 管理员手动「吊销会话」
# 为什么不用全局 epoch：那会连带把其他用户的登录踢掉，属于过度杀伤。
def session_version(cfg: dict, username: str) -> int:
    for u in cfg.get('users', []):
        if u.get('username') == username:
            try:
                return int(u.get('sv') or 0)
            except (TypeError, ValueError):
                return 0
    return 0


def _session_id(obj: dict) -> str:
    # 旧 cookie 没有独立标识。沿用首次签发时间，使同一会话续期前后的标识一致。
    return obj.get('sid') or f"legacy:{obj.get('orig') or obj.get('exp')}"


def _session_revoked(row: dict, obj: dict) -> bool:
    # 损坏的吊销记录不能当作「从未退出」，也不能让 /me 或 /logout 抛 500。
    version = row.get('sv', 0)
    if type(version) is not int and not (isinstance(version, str) and version.isdecimal()):
        return True
    try:
        if obj.get('sv', 0) != int(version) or int(version) < 0:
            return True
    except (ValueError, OverflowError):
        return True
    entries = row.get('logged_out', {})
    if not isinstance(entries, dict):
        return True
    if any(type(end) is not int and not (type(end) is float and math.isfinite(end))
           for end in entries.values()):
        return True
    return _session_id(obj) in entries


def logout_session(token: str) -> None:
    """让本次登录签发的所有续期副本一起失效，不影响其他设备。"""
    if not token:
        return
    with _users_lock:
        cfg = load_users()
        obj = _unsign(token, cfg['secret'])
        if not obj:
            return
        row = next((u for u in cfg['users'] if u.get('username') == obj.get('username')), None)
        if not row or _session_revoked(row, obj):
            return
        # 仅保存随机会话标识和截止时间。超过绝对期限后旧 cookie 已无法使用。
        now = time.time()
        entries = {sid: end for sid, end in row.get('logged_out', {}).items() if end > now}
        entries[_session_id(obj)] = max(obj['exp'], obj.get('original_exp', obj['exp']))
        row['logged_out'] = entries
        save_users(cfg)


def revoke_sessions(username: str) -> int:
    """递增该用户的会话版本，返回新值。其全部既有 cookie 立即失效。"""
    with edit_users() as cfg:
        for u in cfg.get('users', []):
            if u.get('username') == username:
                new_sv = session_version(cfg, username) + 1
                u['sv'] = new_sv
                u.pop('logged_out', None)
                return new_sv
    return 0


def audit(actor: dict | None, action: str, target: str = '', detail: str = '',
          ip: str = '') -> None:
    """记录一条管理端审计日志。

    为什么必须做：本次事故中，攻击者改掉管理员密码、建了自己的账号，而**服务端
    没有留下任何痕迹**——只能靠反代 access log 去猜。管理端是公网入口，
    敏感操作（登录、改密码、增删用户、改安全配置）必须可追溯。

    `ip` 是可选的结构化来源地址。历史调用把来源写进 detail（`来源 x.x.x.x`），
    这里保留兼容；新调用应同时传 `ip`，方便按列筛选/告警，不必再解析文本。
    审计属于旁路，任何异常都不能影响请求本身（与请求日志同样的处理原则）。
    """
    try:
        from . import db
        db.add_audit_log(
            (actor or {}).get('username') or 'anonymous',
            str(action),
            str(target or ''),
            str(detail or '')[:500],
            str(ip or '')[:64],
        )
    except Exception:  # noqa: BLE001
        pass


# ── FastAPI 依赖 ─────────────────────────────────────────
def _cookie_identity(request: Request, cfg: dict) -> dict:
    """会话 Cookie 的身份解析（**既有逻辑，逐字保留**）。

      - role 以表里的为准，不用 cookie 里的快照（否则降权后旧 cookie 仍是管理员）
      - 用户已被删除 → 拒绝（否则删号后其 cookie 在有效期内仍然通行）
      - 会话版本不匹配 → 拒绝（改密码 / 吊销后旧 cookie 立即失效）
    """
    token = request.cookies.get(config.COOKIE_NAME)
    if not token:
        raise HTTPException(status_code=401, detail='未登录')
    obj = _unsign(token, cfg['secret'])
    if not obj:
        raise HTTPException(status_code=401, detail='未登录')

    username = str(obj.get('username') or '')
    if not username:
        raise HTTPException(status_code=401, detail='未登录')
    row = next((u for u in cfg.get('users', []) if u.get('username') == username), None)
    if not row:
        # 用户已被删除：其 token 不应继续有效
        raise HTTPException(status_code=401, detail='未登录')
    if _session_revoked(row, obj):
        # 改密码 / 改角色 / 手动吊销之后，旧 token 作废
        raise HTTPException(status_code=401, detail='登录状态已失效，请重新登录')
    # 缩短部署的总期限后，未走到续期的旧 Cookie 也应按当前期限过期。
    started = obj.get('orig')
    if isinstance(started, int) and started + config.SESSION_DAYS * 86400 <= time.time():
        raise HTTPException(status_code=401, detail='登录状态已失效，请重新登录')
    if idle_expired(obj):
        # 闲置超时（滑动窗口）：常用的人会不断续期，放着不用的到点失效。
        # 与上面那条分开报，是为了让用户知道「不是我密码/权限变了，是太久没用」。
        raise HTTPException(status_code=401, detail='登录已超时（长时间未操作），请重新登录')
    user = {'username': username, 'role': row.get('role', 'viewer')}
    # 续期请求交给中间件写 cookie（这里**不产生副作用**：current_user 只解析身份，
    # 被 FastAPI 依赖注入在任意接口上调用，若在这里写响应会耦合不必要的层）。
    # 记录在 request.state 上，由 main.py 的中间件统一处理。
    if needs_renewal(obj):
        request.state.session_renew = True
    return user


def _bearer_token(request: Request) -> str:
    """取管理面 API Token（`Authorization: Bearer wbt_...`，也接受 `X-API-Key`）。

    只认 `wbt_` 前缀的形态，其余一律当「没有」——避免把网关密钥（`wbk_`）或
    别的东西误当管理凭据。
    """
    auth = request.headers.get('authorization', '') or ''
    tok = auth[7:].strip() if auth.lower().startswith('bearer ') else ''
    if not tok:
        tok = (request.headers.get('x-api-key') or '').strip()
    return tok if tok.startswith(tokensvc.TOKEN_PREFIX) else ''


def _token_identity(request: Request, token: str) -> dict:
    """作用域化 API Token 的身份解析（见 docs/api-tokens.md）。

    角色由 token 的 **scope** 决定（不查用户表，避免与用户表产生暧昧耦合）；
    失败时**不区分**「不存在 / 已停用 / 已过期」，只回一个笼统的 401，不给探测者
    信号。失败同样计入既有的按 IP 失败计数（与登录共用），成功则清除。
    """
    ip = client_ip(request)
    row = tokensvc.resolve(token)
    if not row or not tokensvc.usable(row):
        record_fail(ip)
        audit(None, 'token_rejected', '', f'来源 {ip}')
        raise HTTPException(status_code=401, detail='未登录')
    clear_fail(ip)
    tokensvc.touch(int(row['id']), ip)
    # 标记来源，供 require_session_admin 识别并拒绝高危接口。
    request.state.token_id = int(row['id'])
    return {
        'username': f"token:{row['name']}",
        'role': tokensvc.scope_to_role(row['scope']),
    }


def current_user(request: Request) -> dict:
    """解析请求身份。**这是管理端唯一的身份入口**。

    两条凭据路径，**会话优先**：

      1. **签名 Cookie**（浏览器）——既有行为逐字保留，含改密码 / 吊销 / 闲置
         超时的专门提示；role 以用户表为准，用户被删或会话版本不匹配即拒绝。
      2. **`Authorization: Bearer wbt_...`**（作用域化 API Token，见
         docs/api-tokens.md）——角色由 token 的 scope 决定，并在 `request.state`
         上标记来源，供 `require_session_admin` 拒绝高危接口。

    安全事件记录（2026-09-14）：这里**曾经**接受 `users.json` 里 `api_keys`
    数组中的 `X-API-Key`，只要命中就直接授予 admin。那是一条提权后门，已彻底
    移除。现在的 token 走 SQLite `api_tokens` 表：**只存哈希**、有 scope、
    可吊销、有审计——与那次事故的形态刻意不同（见设计文档的「必须避免重蹈的
    覆辙」一节）。下游调用请用网关的 `/v1/*`（那套密钥走 `api_keys` 表、
    只授权模型调用，与后台权限无关）。
    """
    cfg = load_users()
    session_err: HTTPException | None = None
    if request.cookies.get(config.COOKIE_NAME):
        try:
            identity = _cookie_identity(request, cfg)
        except HTTPException as exc:
            session_err = exc
        else:
            check_browser_write(request)
            return identity
    token = _bearer_token(request)
    if token:
        return _token_identity(request, token)
    # 浏览器只能因面板身份失效退回登录页。测试台等接口也会返回上游的 401。
    raise HTTPException(status_code=401, detail=session_err.detail if session_err else '未登录',
                        headers={'X-WorkBuddy-Session': 'invalid'})


def _origin(value: str) -> tuple[str, str, int] | None:
    """把 Origin 归一化成 (scheme, host, port)；拒绝路径、userinfo 与非法端口。"""
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(str(value or '').strip())
        if parts.scheme not in ('http', 'https') or not parts.hostname:
            return None
        if parts.username is not None or parts.password is not None:
            return None
        if parts.path not in ('', '/') or parts.query or parts.fragment:
            return None
        port = parts.port or (443 if parts.scheme == 'https' else 80)
        return parts.scheme.lower(), parts.hostname.lower(), port
    except ValueError:
        return None


def _first_header(request: Request, name: str) -> str:
    """多级反代会往同一个头里追加；最左边是第一层代理写入的原始值。"""
    return (request.headers.get(name) or '').split(',', 1)[0].strip()


def _split_host(value: str) -> tuple[str, int | None] | None:
    """把 `host[:port]` 拆成 (主机名, 端口)。带路径 / 凭据 / 非法端口的形态返回 None。"""
    from urllib.parse import urlsplit
    try:
        parts = urlsplit('//' + (value or '').strip())
        if (not parts.hostname or parts.username is not None or parts.password is not None
                or parts.path or parts.query or parts.fragment):
            return None
        return parts.hostname.lower(), parts.port
    except ValueError:
        return None


def _is_private_host(hostname: str) -> bool:
    """回环 / 私网地址 / 单段内网名。

    这类 Host 不可能是用户在公网地址栏里填的面板地址，只会出现在「本机直连」或
    「反代把 Host 改写成上游地址」两种情况 —— 后者恰恰是还原不出公网来源的场景。
    """
    if hostname == 'localhost' or ('.' not in hostname and ':' not in hostname):
        return True
    try:
        addr = ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return (addr.is_loopback or addr.is_private or addr.is_link_local
            or addr.is_reserved or addr.is_unspecified)


def panel_origin_candidates(request: Request) -> set[tuple[str, str, int]]:
    """浏览器访问面板时**可能**使用的来源集合 `(scheme, host, port)`。

    默认按后端看到的协议与 Host 推算。请求来自可信反代时，用 X-Forwarded-Proto /
    X-Forwarded-Host / X-Forwarded-Port 还原成用户地址栏里的那个来源 —— 反代经常
    改写 Host（nginx 默认 `$proxy_host`）或去掉端口（`$host`），直接拿它比对会把
    同源请求误判成跨站。
    """
    peer = request.client.host if request.client else ''
    trusted = bool(config.TRUST_PROXY and _is_trusted_proxy(peer))
    schemes = {request.scope.get('scheme') or request.url.scheme or 'http'}
    host_header = (request.headers.get('host') or request.url.netloc or '').strip()
    port: int | None = None
    if trusted:
        proto = _first_header(request, 'x-forwarded-proto').lower()
        if proto in ('http', 'https'):
            schemes = {proto}
        else:
            schemes = {'http', 'https'}   # 反代没透传协议：两种都算，主机与端口仍须精确匹配
        forwarded_port = _first_header(request, 'x-forwarded-port')
        if forwarded_port.isdigit() and 1 <= int(forwarded_port) <= 65535:
            port = int(forwarded_port)
        forwarded_host = _first_header(request, 'x-forwarded-host')
        parsed = _split_host(forwarded_host) if forwarded_host else None
        if parsed:
            host_header = forwarded_host
    parts = _split_host(host_header)
    if parts is None:
        return set()
    hostname, explicit = parts
    # Host / X-Forwarded-Host 自带的端口最准；没有时才用 X-Forwarded-Port 补。
    port = explicit if explicit is not None else port
    return {(scheme, hostname, port or (443 if scheme == 'https' else 80))
            for scheme in schemes}


def check_browser_write(request: Request) -> None:
    """登录、退出和 Cookie 写操作校验浏览器来源，兼容无浏览器头的已有脚本。

    管理员明确允许的跨域前端按精确 Origin 放行。生图等敏感操作在路由里
    仍会额外执行 require_cookie_write，不因这里的兼容处理放宽原有限制。
    """
    if getattr(request, 'method', 'GET') in ('GET', 'HEAD', 'OPTIONS'):
        return
    if 'origin' not in request.headers and 'sec-fetch-site' not in request.headers:
        return
    if 'origin' in request.headers:
        origin = _origin(request.headers['origin'])
        if origin is None:
            raise HTTPException(status_code=403, detail='请求 Origin 无效')
        if any(_origin(item) == origin for item in config.CORS_ORIGINS):
            return
    require_cookie_write(request)


def require_cookie_write(request: Request) -> None:
    """Cookie 写请求的 CSRF 防线：拒绝跨站与同站子域，只认同源 Origin。

    `application/json` 会触发预检，但 text/plain 是简单请求；这里同时检查
    Sec-Fetch-Site，避免同站子域借助 FormData/text/plain 携带管理员 Cookie。
    无 Origin 的旧客户端只有在明确 `Sec-Fetch-Site: same-origin/none` 时才放行。

    Origin 的比对分三层，缺一层就会在反向代理后面误伤正常用户：

      1. 与按反代头还原出的面板来源、或 `WB_CORS_ORIGINS` 里登记的来源**精确一致**；
      2. 浏览器已声明 `Sec-Fetch-Site: same-origin`，且 Origin 的主机名对得上 ——
         只放宽端口与协议，因为反代用 `$host` 时端口本来就被抹掉了；
      3. 浏览器已声明同源，而本地只看得到回环 / 私网 / 容器名这类 Host（说明反代把
         Host 改写成了上游地址，公网来源在服务端无从得知）。

    第 2、3 层依赖的是浏览器的同源声明：该头由浏览器写入、页面脚本改不了，且
    会话 Cookie 只会发给设置它的那个主机名，所以「同源 + 带着管理员 Cookie」
    已经说明发起页就是面板自己。不发该头的旧浏览器仍走第 1 层的严格比对。
    """
    site = (request.headers.get('sec-fetch-site') or '').strip().lower()
    if site and site not in ('same-origin', 'none'):
        raise HTTPException(status_code=403, detail='禁止跨站或同站子域的 Cookie 写请求')
    origin = _origin(request.headers.get('origin') or '')
    if origin is None:
        if site in ('same-origin', 'none'):
            return
        raise HTTPException(status_code=403, detail='Cookie 写请求必须携带同源 Origin')
    allowed = panel_origin_candidates(request)
    for item in config.CORS_ORIGINS:
        parsed = _origin(item)
        if parsed:
            allowed.add(parsed)
    if origin in allowed:
        return
    if site == 'same-origin':
        hostnames = {candidate[1] for candidate in allowed}
        if origin[1] in hostnames or (hostnames and all(_is_private_host(h) for h in hostnames)):
            return
    raise HTTPException(
        status_code=403,
        detail='请求 Origin 与面板来源不一致'
               '（反向代理请透传 Host 与 X-Forwarded-Proto，'
               '或把面板的公网来源填进 WB_CORS_ORIGINS）',
    )


def require_json_content_type(request: Request) -> None:
    """Studio 的 Cookie 写端点只接受 JSON，杜绝 text/plain 简单请求。"""
    content_type = (request.headers.get('content-type') or '').split(';', 1)[0].strip().lower()
    if content_type != 'application/json':
        raise HTTPException(status_code=415, detail='该接口只接受 application/json')


def require_admin(user: dict = Depends(current_user)) -> dict:
    if user.get('role') != 'admin':
        raise HTTPException(status_code=403, detail='需要管理员权限')
    return user


def require_session_admin(request: Request,
                          user: dict = Depends(require_admin)) -> dict:
    """要求**会话**管理员：拒绝用 API Token 调用。

    用于高危 / 不可逆接口（一键更新、删账号、清日志、改安全策略，以及管理
    token 自身的接口）。原则是「能改代码、能扩大权限、或能抹掉痕迹的入口只对
    真人开放」——这样即便 token 泄露，攻击面也不包含这些。（见 docs/api-tokens.md）
    """
    if getattr(request.state, 'token_id', None) is not None:
        raise HTTPException(status_code=403,
                            detail='该接口不接受 API Token，请用会话登录后操作')
    return user
