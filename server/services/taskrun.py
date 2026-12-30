"""成长任务一键执行（调用上游自带的 `task_runner.py`）。

为什么要做这个
--------------
上游 `workbuddy2api` 自带 `scripts/task_runner.py`，能覆盖约 20 种成长中心任务
（模板 / 专家 / 技能 / 自动化 / Buddy / 画布 / 各类对话…），但：

  · 它被上游定性为**辅助工具**（README「辅助工具」一节），不是定时任务；
  · 上游调度器只自动跑其中 **6 类**（签到 / 活跃地图 / 猫猫旅行 / 保活 /
    开学季 / 夜猫），成长中心那批**没有任何自动入口**；
  · 本面板此前是纯只读的（只采集展示日志），点不了任何任务。

于是这些任务只能上服务器手敲命令，这就是 issue #19 的诉求。

本模块只负责**调用上游那个脚本**，不自己实现上报协议 —— 脚本是「与官方客户端
逐字对齐」的那份参照实现，自己重写一份必然漂移。

三种模式（按风险分级，不允许任意参数）
------------------------------------
  · `preview` —— dry-run，**只读**：只查询并展示「哪些能点亮、哪些能领」，
    不发任何写请求（脚本默认就是 dry-run，此处不传 `--yes`）。
  · `claim`   —— `--yes --only-claim`：**只把已完成任务的奖励领回来**，
    是幂等的（已领过服务端返回业务错误，视为正常）。不伪造任何行为。
  · `full`    —— `--yes`：点亮 + 领奖。**会伪造活跃上报**（造画布、连发对话、
    批量使用专家等），这是风控最容易识别的模式，上游自己都标注「写操作慎用，
    请确认决策后再跑」。因此**只允许手动触发，且必须显式确认**，不参与定时。

定时只跑 `claim`：它是幂等的领奖，不产生任何伪造行为，风险最低。

安全约束
--------
  · 一次只跑一个（`_lock`）：并发跑等于把同一账号的写请求叠在一起，
    既放大风控信号，也让输出交错难读。
  · 模式走**白名单**，账号标识做字符校验后作为独立 argv 传入（不拼 shell），
    因此不存在命令注入面。
  · 执行前先确认上游目录与脚本存在，**前置拒绝并给出替代做法**，
    而不是跑到一半才失败。
  · 账号目录通过 `WB2A_AUTHS` 显式传给脚本，保证它读的就是本面板管的那批
    auth 文件（脚本自身的回落顺序与本面板的 AUTH_DIR 可能不一致）。
"""
from __future__ import annotations

import ast
import asyncio
import functools
import logging
import re
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

from .. import config, db
from . import taskpacing
from .errtext import err_text
from .task_summary import summarize as summarize_tasks


logger = logging.getLogger('workbuddy.taskrun')

# 运行模式白名单（见模块注释的风险分级）。值 = 传给脚本的参数。
_MODE_ARGS: dict[str, list[str]] = {
    'preview': [],                       # 默认 dry-run，只读
    'claim': ['--yes', '--only-claim'],  # 幂等领奖
    'full': ['--yes'],                   # 点亮 + 领奖（会伪造上报）
}

# 单次运行的**空闲**上限（秒）：多久没有新输出就判定卡死并终止。
#
# 为什么按「空闲」而不是「总时长」：脚本的耗时**随账号数线性增长**——它每做一个
# 写动作至少间隔 1s（脚本自身约束），全量任务一轮约 40 个动作，于是
#   6 个账号 ≈ 4 分钟、54 个账号 ≈ 36 分钟（还只是下限）。
# 用固定总时长（初版写的是 30 分钟）会把「大池子的正常全量」**中途杀掉**，
# 比不设还糟：账号做了一半、状态半途而废，用户还得重跑。
# 改按空闲判定：只要脚本还在产出（每个动作都会打一行），就说明它活着；
# 真正卡死时它会静默，这时才终止。取值要明显大于「单步最长耗时」——
# 单个动作含网络往返与 1s 间隔，实测远低于 2 分钟，取 5 分钟留足余量。
IDLE_TIMEOUT_SECONDS = 300

# 兜底总上限（秒）：防止「每 4 分钟吐一行」的诡异形态无限跑下去。
# 30 个账号以内都够用；更大的池子建议分批跑（界面按账号逐个触发）。
MAX_TOTAL_SECONDS = 4 * 3600

# 输出缓冲上限：脚本会为每个动作打一行，全量批量可能几千行。只保留尾部，
# 避免长时间运行把内存吃满（界面也只需要看最近的）。
_MAX_LOG_LINES = 400

# 账号标识：uid 前缀（16 进制）或字面量 ALL。做白名单式字符校验，
# 因为它会作为独立 argv 传进子进程。
_ACCOUNT_RE = re.compile(r'[0-9a-zA-Z_][0-9a-zA-Z_-]{0,63}')
# 账号文件名（workbuddy*.json）：上游脚本的 load_auth 接受这个形态，用于
# 「ALL 但需要剔除 skip_tasks 账号」时把过滤后的名单显式传进去（issue #437）。
# 只放行字母/数字/下划线/点/连字符，不含路径分隔符。
_AUTH_FILE_RE = re.compile(r'^workbuddy[A-Za-z0-9_.-]*\.json$')

_state: dict = {
    'running': False,
    'mode': '',
    'target': '',
    'group': '',
    'auth_dir': '',
    'started_at': 0,
    'finished_at': 0,
    'exit_code': None,
    'timed_out': False,
    'error': '',
    'lines': [],
}
_task: asyncio.Task[tuple[bool, str]] | None = None


def _host_script() -> Path | None:
    """宿主机挂载目录里的脚本（`<上游目录>/scripts/task_runner.py`），没有则 None。

    这条路径适用于**源码部署 / 完整挂载**的形态：上游目录是宿主机上的 git 仓库，
    scripts/ 就在那里。
    """
    from . import updater  # 复用既有的上游目录推断，避免两处口径不一
    p = updater._upstream_dir() / 'scripts' / 'task_runner.py'
    return p if p.is_file() else None


# 镜像内置的上游脚本（构建期从上游镜像取，见 Dockerfile 顶部第 1 条取舍）。
#
# 为什么需要第三条来源：宿主机目录要求先备一份上游源码，`docker cp` 要求挂
# docker.sock（= 交出宿主 root）。对 NAS / 图形化部署的用户两条都不是「拉个
# 镜像就能用」，而成长任务又恰恰只缺这一个文件。
_BUNDLED_SCRIPT_DIR = Path('/app/upstream/scripts')
_TASK_SCRIPTS = ('task_runner.py', 'task_common.py', 'school_open_day_2026.py')
_UPGRADE_REQUIRED = '成长任务脚本缺失或版本不兼容，请同步更新面板与 workbuddy2api 后再试'
_extract_lock = threading.Lock()


def _bundled_script() -> Path | None:
    """容器或原生安装随包提供的脚本，不依赖用户指定的上游目录。"""
    p = config.ROOT / 'upstream' / 'scripts' / 'task_runner.py'
    if not p.is_file() and _BUNDLED_SCRIPT_DIR.is_absolute():
        p = _BUNDLED_SCRIPT_DIR / 'task_runner.py'
    return p if p.is_file() else None


@functools.lru_cache(maxsize=6)
def _has_activity_api(source: bytes) -> bool:
    # 任务页会轮询可用性。按实际源码缓存解析结果，内容更新后立即失效。
    module = ast.parse(source.decode('utf-8-sig'))
    versions = [node.value for node in module.body if isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == 'WB_ACTIVITY_API'
                        for t in node.targets)]
    return (len(versions) == 1 and isinstance(versions[0], ast.Constant)
            and type(versions[0].value) is int and versions[0].value == 2)


def _compatible(script: Path | None) -> bool:
    """三件套必须都实现新活动保护。只检查版本声明，不导入或执行待选脚本。"""
    if script is None or script.name != _TASK_SCRIPTS[0]:
        return False
    try:
        for name in _TASK_SCRIPTS:
            path = script.with_name(name)
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 2 << 20:
                return False
            if not _has_activity_api(path.read_bytes()):
                return False
    except (OSError, ValueError, SyntaxError, RecursionError):
        return False
    return True


def _extract_dir() -> Path:
    """从上游容器镜像提取出的脚本的存放目录。"""
    return config.DATA_DIR / 'upstream-scripts'


# 提取失败的冷却时间（秒）。
#
# 为什么需要：界面的「一键执行」面板闲着时每 15 秒轮询一次 `status()`，而
# `status()` 会调 `available()` → `_script_path()` → 可能触发提取。脚本缺失时
# （例如用户没挂 docker.sock）不设冷却就会每 15 秒 fork 一次 `docker cp` 并失败，
# 日志被刷满、CPU 白耗，而用户看到的东西没有任何变化。
# 取 60 秒：既不让人等太久，也不会把面板开着就变成后台进程生成器。
_EXTRACT_COOLDOWN_SECONDS = 60
_last_extract_failure: dict = {'at': 0.0, 'reason': ''}

# 镜像 ID 的缓存（见 `_upstream_image_id`）。为什么必须有：`available()` 每次都会
# 走到镜像指纹比较，而它是被**界面每 15 秒轮询**的路径；不缓存就等于每 15 秒
# fork 一次 `docker inspect`。
#
# TTL 取 5 秒：远小于轮询间隔（不会变成轮询放大器），又远大于一次检查的耗时，
# 于是「上游刚更新完」最多 5 秒后就被发现，用户感知不到延迟。
_IMAGE_ID_TTL_SECONDS = 5
_image_id_cache: dict = {'at': 0.0, 'id': ''}


def _cache_is_fresh(*, refresh: bool = False) -> bool:
    """提取出来的脚本是否还对应**当前**上游容器镜像。

    用镜像 ID 作指纹：上游更新（`docker compose up -d --build` 重建镜像）后 ID
    会变，我们就重新提取。这也顺带保证了版本一致 —— 脚本与容器里的上游二进制
    始终来自同一份代码，不会出现「脚本比上游新/旧」的漂移。
    """
    stamp = _extract_dir() / '.image-id'
    try:
        if stamp.parent.is_symlink() or stamp.is_symlink() or not stamp.is_file():
            return False
        recorded = stamp.read_text(encoding='utf-8').strip()
        return bool(recorded) and recorded == _upstream_image_id(refresh=refresh)
    except (OSError, ValueError):
        return False


def _upstream_image_id(*, refresh: bool = False) -> str:
    """上游容器的镜像 ID；取不到返回空串（视为「无法比较」，走重取）。

    这是**阻塞**调用（`docker inspect`，最多 15 秒），且被 `available()` 间接
    调用 —— 而 `available()` 的调用方里有事件循环内的路径（定时领奖循环、
    启动任务的 async 接口）。因此：

      * 结果带 5 秒缓存：`available()` 每次都会走到这里（路径解析 → 缓存新鲜度
        判断），不缓存就变成「每个请求 fork 一次 docker inspect」；
      * 事件循环里的调用方请用 `available_async()`，它会把这个函数丢进线程池，
        否则一次 docker 卡顿就会冻住整个服务（含对外网关）。
    """
    import subprocess

    now = time.time()
    cached_at, cached_id = _image_id_cache['at'], _image_id_cache['id']
    if not refresh and 0 <= now - cached_at < _IMAGE_ID_TTL_SECONDS:
        return cached_id

    value = ''
    try:
        proc = subprocess.run(
            ['docker', 'inspect', '--format', '{{.Image}}', config.WB2API_CONTAINER],
            capture_output=True, text=True, timeout=15,
        )
        value = (proc.stdout or '').strip() if proc.returncode == 0 else ''
    except Exception:  # noqa: BLE001
        value = ''
    _image_id_cache.update({'at': now, 'id': value})
    return value


def extract_scripts(rep: logging.Logger | None = None) -> tuple[bool, str]:
    """把上游容器里的 `scripts/` 提取到本地，供本面板调用。

    为什么要提取而不是 `docker exec` 每次跑：
      · 脚本会 glob `auths/` 并读写文件、还会访问网络；在容器里跑要处理它的
        工作目录、uid、以及把 auths 暴露进去 —— 每个环节都是新的失败面；
      · 提取一次后就是普通文件，与宿主机部署完全同一条执行路径，调试、日志、
        超时控制都复用同一套；
      · 用**镜像 ID** 作指纹，上游更新后自动重取，不存在版本漂移。

    提取的是**整组**脚本而不是单个 task_runner.py：它 `import task_common` 与
    `school_open_day_2026`（后者又 import task_common），少一个就会在运行时
    ImportError。拷贝用 `docker cp <容器>:<目录>/.` 保留整组。

    失败后 60 秒内不再重试（见 `_EXTRACT_COOLDOWN_SECONDS`）：调用方是轮询路径，
    没冷却会变成每 15 秒 fork 一次必然失败的 docker。
    """
    with _extract_lock:
        return _extract_scripts_locked(rep)


def _extract_scripts_locked(rep: logging.Logger | None) -> tuple[bool, str]:
    import subprocess

    now = time.time()
    if now - _last_extract_failure['at'] < _EXTRACT_COOLDOWN_SECONDS:
        return False, _last_extract_failure['reason']

    container = config.WB2API_CONTAINER
    dest = _extract_dir()
    extracted = dest / 'task_runner.py'
    if _compatible(extracted) and _cache_is_fresh(refresh=True):
        return True, str(extracted)

    def _fail(reason: str) -> tuple[bool, str]:
        _last_extract_failure.update({'at': time.time(), 'reason': reason})
        return False, reason

    try:
        image = _upstream_image_id(refresh=True)
        if not image:
            return _fail('无法确认上游镜像版本，未使用本地脚本缓存')
        if dest.is_symlink():
            return _fail('任务脚本缓存目录不能是符号链接')
        dest.mkdir(parents=True, exist_ok=True)
        # 每次都提取到空目录，避免缺少某个依赖时误用上一版残留的同名文件。
        with tempfile.TemporaryDirectory(dir=dest.parent) as folder:
            incoming = Path(folder)
            proc = subprocess.run(
                ['docker', 'cp', f'{container}:/app/scripts/.', str(incoming)],
                capture_output=True, text=True, timeout=60,
            )
            if proc.returncode != 0:
                return _fail('从上游容器提取脚本失败，未使用旧缓存')
            if not _compatible(incoming / 'task_runner.py'):
                return _fail(_UPGRADE_REQUIRED)
            if image != _upstream_image_id(refresh=True):
                return _fail('提取期间上游镜像已变更，未使用该批脚本')
            # 只安装校验过的文件。提交最后一步才写指纹，中断时不得命中旧缓存。
            stamp = dest / '.image-id'
            stamp.unlink(missing_ok=True)
            for name in _TASK_SCRIPTS:
                (incoming / name).replace(dest / name)
            stamp.write_text(image, encoding='utf-8')
    except FileNotFoundError:
        return _fail('未找到 docker 命令，无法从上游容器提取脚本')
    except Exception as exc:  # noqa: BLE001
        return _fail(f'从上游容器提取脚本失败：{err_text(exc)}')

    _last_extract_failure.update({'at': 0.0, 'reason': ''})
    if rep:
        rep.info('已从上游容器提取任务脚本到 %s', dest)
    return True, str(dest / 'task_runner.py')


def _script_path() -> Path | None:
    """定位 task_runner.py：宿主目录 → 镜像内置 → 容器提取。

    三条来源按「对用户的要求从少到多」排序：
      · 源码 / 完整挂载（`WB_UPSTREAM_DIR` 是宿主机上的仓库）→ 直接用挂载目录，
        这是最省事的，也不需要 docker；
      · **镜像内置**（新版管理端镜像的 `/app/upstream/scripts`）→ 拉镜像即自带，
        同样不需要 docker，不需要宿主机有源码。这一条是为「只拉镜像、不做任何
        宿主准备」的部署准备的（NAS / 群晖 / 图形化界面用户）；
      · **官方镜像部署**（issue #29）→ 脚本被 COPY 进上游镜像的 `/app/scripts/`，
        宿主机那个目录里**根本没有 scripts/**（你只挂了 config.json 与 auths），
        所以回落去容器里提取 —— 这需要 docker.sock。

    注意不要为了「让第一条路径有东西」而让用户手动拷贝脚本：那样每次上游更新
    都要重来一次，迟早版本对不上（issue 里正是这么抱怨的）。
    """
    host = _host_script()
    if _compatible(host):
        return host
    bundled = _bundled_script()
    if _compatible(bundled):
        return bundled
    if config.WB2API_MODE != 'docker':
        return None
    extracted = _extract_dir() / 'task_runner.py'
    if _compatible(extracted) and _cache_is_fresh():
        return extracted
    ok, _ = extract_scripts()
    return extracted if ok else None


def _python() -> str:
    """解释器：脚本依赖第三方库为零（纯标准库），用当前解释器最稳。"""
    import sys
    return sys.executable or 'python3'


def _auth_dir(value: Path | str | None) -> Path:
    """这次执行读哪个账号目录（issue #274：多分组）。

    不传 = 默认分组（`config.AUTH_DIR`），与引入多分组前逐字一致；
    其他分组由路由解析后传进来。
    """
    return Path(value) if value else config.AUTH_DIR


def available(auth_dir: Path | str | None = None) -> tuple[bool, str]:
    """能否执行（上游目录与脚本是否到位）。返回 (可用, 说明)。

    单独抽出来是为了让接口能在**动手前**就拒绝，并把原因说清楚 ——
    用户看到「跑不了」时最想知道的是「为什么、我该怎么办」。

    **这是阻塞调用**（可能 fork `docker inspect` / `docker cp`）。在事件循环里
    调用请改用 `available_async()`，否则一次 docker 卡顿会冻住整个服务。
    """
    script = _script_path()
    if script is None or not script.is_file():
        return False, (
            f'{_UPGRADE_REQUIRED}。'
            '该功能调用的是上游 workbuddy2api 自带的 scripts/task_runner.py。\n'
            '请先确认上游目录（WB_UPSTREAM_DIR）里的配套脚本已更新，'
            '也可到「设置 → 系统更新」同步随包分发的上游源码。\n'
            '新版镜像和原生安装包均提供脚本副本。'
            '只有 Docker 部署需要从容器提取时才需访问 docker.sock，'
            '此时请确认容器名与 WB2API_CONTAINER 一致。'
        )
    auths = _auth_dir(auth_dir)
    if not auths.is_dir():
        return False, (
            f'账号目录不存在（{auths}），无法确定对哪些账号执行。'
            '请检查该分组的账号目录配置（或默认分组的 WB_AUTH_DIR）。'
        )
    return True, ''


async def available_async(auth_dir: Path | str | None = None) -> tuple[bool, str]:
    """`available()` 的**线程池**版本，供事件循环内的调用方使用。

    为什么需要：`available()` 可能 fork `docker inspect`（≤15s）与 `docker cp`
    （≤60s）。在事件循环里直接调它，一次 docker 卡顿就会冻住**整个服务** ——
    包括对外的 `/v1/*` 网关（那才是用户真正在用的东西）。而它有两个调用方
    正好在事件循环里：定时领奖循环、启动任务的 async 接口。

    与 `tasklog` 读容器日志同一个做法（那里也是 `asyncio.to_thread`）。
    """
    return await asyncio.to_thread(available, auth_dir)


def is_running() -> bool:
    """仅查看子任务运行状态，不触发 status() 的容器探测与脚本提取。"""
    return bool(_state['running'])


def status() -> dict:
    """当前/上次运行状态（供界面轮询）。

    同步版本：路由层是 `def`（FastAPI 会丢进线程池），所以这里阻塞是安全的。
    事件循环里请用 `status_async()`。
    """
    snap = dict(_state)
    snap['lines'] = list(_state['lines'])
    # 按任务聚合（issue #189）：原始行照旧给全，额外给一份「任务 → 状态」的摘要，
    # 界面默认展示它（用户看不出 `Sequential_Tasks_2: query 1/1 -> 可点亮…` 的
    # 要点），原文仍在「原文」页签里可查。
    snap['tasks'] = summarize_tasks(snap['lines'])
    # 可用性按**这次/上次运行的账号目录**判断（多分组，issue #274）：
    # 非默认分组的目录不存在时，不能因为默认分组可用就显示「可执行」。
    snap['available'], snap['unavailable_reason'] = available(snap.get('auth_dir') or None)
    snap['schedule'] = get_schedule()
    return snap


def build_command(mode: str, target: str,
                  accounts: list[str] | None = None) -> list[str]:
    """构造 argv（不经过 shell，因此不做任何转义）。

    `accounts` 非空时用它作为脚本的账号列表（替代单个 `target`）：上游
    `task_runner.py` 的 `accounts` 是 `nargs="+"`，可以一次收多个 uid 前缀或
    文件名。全量排除 skip_tasks 和每日计划精确派发一个文件时都会走这里。
    """
    if mode not in _MODE_ARGS:
        raise ValueError(f'不支持的模式：{mode}')
    if accounts is not None:
        if not accounts:
            raise ValueError('没有可执行的账号')
        for account in accounts:
            if not (_ACCOUNT_RE.fullmatch(account or '')
                    or _AUTH_FILE_RE.fullmatch(account or '')):
                raise ValueError(f'账号标识不合法：{account!r}')
        targets = list(accounts)
    else:
        if not _ACCOUNT_RE.fullmatch(target or ''):
            raise ValueError('账号标识不合法（只允许 uid 前缀或 ALL）')
        targets = ['ALL' if target.upper() == 'ALL' else target]
    # `-u` 必须加：非交互（管道）时 Python 的 stdout 是**块缓冲**，攒满 8KB 才刷。
    # 脚本每行约 80 字节，于是一次全量要跑满约 100 行才会吐出第一批输出——
    # 用户看到的就是「点了做任务，卡半天没有任何输出，然后突然冒出一大段」
    # （线上实测）。加 -u 后每行实时可见，面板才真的能当进度看。
    script = _script_path()
    if script is None:
        raise ValueError(_UPGRADE_REQUIRED)
    pace = mode in ('claim', 'full') and not _AUTH_FILE_RE.fullmatch(target)
    return [_python(), '-u', str(script), *targets, *_MODE_ARGS[mode],
            *(taskpacing.script_args() if pace else [])]


def _prepare(mode: str, target: str, auth_dir: Path | str | None = None,
             group_name: str = '',
             exclude_skip_tasks: bool = True) -> tuple[bool, object]:
    """启动前的**阻塞**准备：校验可用性 + 构造 argv。

    返回 (ok, payload)：ok 为 False 时 payload 是给用户的原因说明，否则是
    执行参数 dict（argv / auth_dir / group）。

    单独拆出来是这次修 bug 的关键（issue #31）：启动这件事有两半，性质完全不同——
      · **这一半是阻塞的**：`available()` 可能 fork `docker inspect` / `docker cp`
        （最长 60 秒），`build_command()` 要解析脚本路径（可能触发同一件事）；
      · 另一半**必须在事件循环线程里做**：`loop.create_task()` 调度后台任务。

    早先把两半写在同一个 `start()` 里，再让 `start_async()` 把整个函数丢进线程池
    → 线程池的工作线程没有运行中的事件循环，`get_running_loop()` 必然抛
    RuntimeError，于是「一键执行」100% 报「当前环境没有事件循环，无法后台执行」。
    """
    ok, why = available(auth_dir)
    if not ok:
        return False, why
    if _state['running']:
        if taskpacing.is_scheduled() and _AUTH_FILE_RE.fullmatch(target):
            raise TaskBusy
        return False, f'已有任务正在执行（{_state["mode"]} / {_state["target"]}），请等它结束'
    accounts: list[str] | None = None
    if taskpacing.is_scheduled() and _AUTH_FILE_RE.fullmatch(target):
        # 错峰计划已把一个具体文件排到本次。不能传 uid 前缀或 ALL，
        # 否则同名前缀和排期后新加入的账号也可能被脚本选中。
        accounts = [target]
    elif target.upper() == 'ALL' and exclude_skip_tasks:
        # 账号级「不参与定时任务」（issue #437）：上游脚本只会按名单逐个加载，
        # 明确传入已过滤的文件名，脚本在请求前也会重读账号设置。
        #
        # 只有目录里确实有账号时才替换 ALL：空目录（测试/镜像未配账号）保持
        # 原来的行为，交给脚本自己报「无可用账号」，不改变既有错误路径。
        from . import wb2api  # noqa: PLC0415 —— 避免顶层循环依赖
        base = Path(auth_dir) if auth_dir else config.AUTH_DIR
        rows = wb2api.list_auth_accounts(base)
        if rows:
            accounts = wb2api.task_account_files(base)
            if not accounts:
                return False, '所有账号都设置了不参与定时任务（或已被停用），没有可执行的账号'
    try:
        argv = build_command(mode, target, accounts=accounts)
    except ValueError as exc:
        return False, str(exc)
    return True, {
        'argv': argv,
        'auth_dir': str(_auth_dir(auth_dir)),
        'group': group_name or '',
    }


def _launch(payload: dict, mode: str, target: str, loop) -> tuple[bool, str]:
    """登记状态并调度后台任务。**必须在事件循环线程里调用**（要 create_task）。

    「检查是否在跑 + 置 running」必须是**原子**的：`_prepare` 在线程池里做的
    那次检查只是快速失败提示，两次检查之间隔着一次 `await`，并发点击完全可能
    都通过。本函数在事件循环里执行且中间没有 await，检查与置位不会交错，
    于是这里才是真正的闸门（审计 2026-10-18：以前这里不检查，能起两个脚本，
    对同一批账号叠写请求 —— 风控敏感）。
    """
    global _task
    if _state['running'] or (_task is not None and not _task.done()):
        return False, (f'已有任务正在执行（{_state["mode"]} / {_state["target"]}），'
                       f'请等它结束')
    group = str(payload.get('group') or '')
    _state.update({
        'running': True, 'mode': mode, 'target': target,
        'group': group, 'auth_dir': str(payload.get('auth_dir') or ''),
        'started_at': int(time.time()), 'finished_at': 0,
        'exit_code': None, 'timed_out': False, 'error': '', 'lines': [],
    })
    _task = loop.create_task(_run(
        list(payload['argv']), mode, target,
        str(payload.get('auth_dir') or ''), group, current=payload.get('current'),
        realm=payload.get('realm', ''),
    ))
    where = f'{group} / ' if group else ''
    return True, f'已开始执行（{where}{mode}）'


async def _target_paused(auth_dir: Path | str | None, target: str) -> bool:
    from . import accountrisk, wb2api
    paused = await accountrisk.paused_targets(auth_dir)
    if not paused:
        return False
    # 脚本将 all 的大小写变体都当成全量，Windows 文件前缀也不区分大小写。
    prefix = target.casefold()
    if prefix == 'all' or any(uid.casefold().startswith(prefix) for uid in paused):
        return True
    # 导入的文件名不一定与真实 uid 相同，脚本按文件名前缀加载。
    rows = await asyncio.to_thread(wb2api.list_auth_accounts, _auth_dir(auth_dir))
    return any(row.get('uid') in paused and
               str(row.get('file') or '').casefold().startswith('workbuddy-' + prefix)
               for row in rows)


async def start_async(mode: str, target: str = 'ALL',
                      auth_dir: Path | str | None = None,
                      group_name: str = '',
                      exclude_skip_tasks: bool = True, *,
                      current: Callable[[], bool] | None = None,
                      scheduled_account: dict | None = None) -> tuple[bool, str]:
    """启动一次执行（**不阻塞事件循环**的版本）。

    定时领奖循环与启动任务的 async 接口都走这里：把阻塞的准备丢进线程池，
    再回到事件循环线程里调度任务。两半的运行位置不能混（见 `_prepare`）。

    `auth_dir` / `group_name` 用于多分组（issue #274）：不传 = 默认分组。
    """
    selector = target
    if scheduled_account is not None:
        # 子进程只收确切文件名；暂停保护、运行状态和历史仍按账号 uid 归属。
        selector = str(scheduled_account.get('file') or '')
        target = str(scheduled_account.get('uid') or '')
        if (not taskpacing.is_scheduled() or current is None or not target
                or not _AUTH_FILE_RE.fullmatch(selector)):
            return False, '排期账号已变更，未执行任务'
    if await _target_paused(auth_dir, target):
        return False, '账号存在保护性暂停；请改选正常账号单独执行，或检查预警后手动恢复'
    ok, payload = await asyncio.to_thread(_prepare, mode, selector, auth_dir, group_name,
                                          exclude_skip_tasks)
    if not ok:
        return False, payload  # type: ignore[return-value]
    if current is not None:
        if not current():
            return False, '计划或分组已变更，未执行任务'
        assert isinstance(payload, dict)
        payload['current'] = current
        if scheduled_account is not None:
            payload['realm'] = scheduled_account.get('realm')
    result = _launch(payload, mode, target, asyncio.get_running_loop())  # type: ignore[arg-type]
    if scheduled_account is not None and not result[0]:
        # _launch 的唯一拒绝原因是准备期间有另一脚本抢先启动。
        raise TaskBusy
    return result


def start(mode: str, target: str = 'ALL',
          auth_dir: Path | str | None = None,
          group_name: str = '',
          exclude_skip_tasks: bool = True) -> tuple[bool, str]:
    """启动一次执行（同步版）。返回 (是否已启动, 说明)。

    要求**当前线程有运行中的事件循环**（要 create_task），且会阻塞它 ——
    所以事件循环里的调用方请用 `start_async()`。保留同步版是为了命令行/测试
    这类「本来就在 loop 线程里、且不在意短暂阻塞」的场景。
    """
    ok, payload = _prepare(mode, target, auth_dir, group_name, exclude_skip_tasks)
    if not ok:
        return False, payload  # type: ignore[return-value]
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False, '当前环境没有事件循环，无法后台执行'
    return _launch(payload, mode, target, loop)  # type: ignore[arg-type]


class _LaunchBlocked(ValueError):
    """只携带可直接展示的、固定的任务拦截原因。"""


def _launch_settings() -> tuple[Path, bool]:
    """排队期间可能同步了上游或更换镜像，启动前重新核实。"""
    script = _script_path()
    if script is None:
        raise _LaunchBlocked(_UPGRADE_REQUIRED)
    if script == _extract_dir() / 'task_runner.py' and not _cache_is_fresh(refresh=True):
        raise _LaunchBlocked('上游镜像已变更或无法确认，未运行已提取的任务脚本')
    try:
        proxy_required = bool(config.global_http_proxy() or
                              (config.proxy_pool_config()['enabled'] and config.pool_routes()))
    except Exception:
        proxy_required = True
    return script.absolute(), proxy_required


def _script_env(auth_dir: str) -> dict:
    env = dict(os_environ())
    # 显式指定账号目录：脚本自身的回落顺序（WB2A_AUTHS > 仓库内 auths/ >
    # /root/...）不一定指向本面板管的那批文件，传错会「跑了个寂寞」还看不出来。
    # 多分组时这里是该分组的目录（issue #274），不是默认分组。
    # 切换脚本来源会改变子进程的 cwd，分组相对路径必须先在面板侧固定。
    env['WB2A_AUTHS'] = str(Path(auth_dir or config.AUTH_DIR).absolute())
    env['WB2A_PROXY_CONFIG'] = str(config.UPSTREAM_CONFIG.absolute())
    # 与 argv 里的 `-u` 双保险：两者都是「不缓冲」的表达，任一被忽略时另一个兜住
    # （脚本将来若自己拉起子进程，环境变量也能继承下去）。
    env['PYTHONUNBUFFERED'] = '1'
    # 子进程的**标准输出编码**必须钉成 UTF-8（issue #147）：Windows 中文区域下
    # Python 默认按 ANSI 代码页（cp936）编码 stdout，而任务脚本会把账号昵称打进
    # 输出——昵称里只要有 emoji（如 🏅），那次 print 就抛 UnicodeEncodeError，
    # 整个任务一个账号都没跑就退出。我们读回来时按 UTF-8 解码（见下方 pump），
    # 两端本来就该是同一个编码。PYTHONUTF8=1 同时把默认编码也切到 UTF-8，
    # PYTHONIOENCODING 作为双保险（即使环境里已被设置了别的值也覆盖掉）。
    env['PYTHONUTF8'] = '1'
    env['PYTHONIOENCODING'] = 'utf-8:replace'
    return env


async def _run(argv: list[str], mode: str, target: str,
               auth_dir: str = '', group: str = '', *,
               current: Callable[[], bool] | None = None, realm: str = '') -> tuple[bool, str]:
    """跑子进程并把输出累积到状态里（尾部保留）。"""
    proc = None
    try:
        env = _script_env(auth_dir)
        # A configured account gap can exceed the usual five-minute idle timeout.
        idle_timeout = IDLE_TIMEOUT_SECONDS
        if taskpacing.is_scheduled():
            idle_timeout = max(idle_timeout, taskpacing.delay_bounds()[1] + 30)
        # 镜像检查可能阻塞。只使用最后一次核验通过的解释器入口和工作目录，
        # 避免重新定位后仍然执行准备阶段 argv 中过期的脚本。
        script, required = await asyncio.to_thread(_launch_settings)
        env['WB_ACTIVITY_PROXY_REQUIRED'] = '1' if required else '0'
        # 缓存目录可能留有旧依赖的字节码，读取本次校验的源码且不写新缓存。
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        env['PYTHONPYCACHEPREFIX'] = str(script.parent / f'.task-cache-{time.monotonic_ns()}')
        if await _target_paused(auth_dir, target):
            raise _LaunchBlocked('账号存在保护性暂停，未执行活动脚本')
        if current is not None and not current():
            raise _LaunchBlocked('计划或分组已变更，未执行任务')
        proc = await asyncio.create_subprocess_exec(
            _python(), '-u', str(script), *argv[3:], cwd=str(script.parent.parent), env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            stdin=asyncio.subprocess.DEVNULL,
        )
        # 空闲超时与总时长分别判断，避免持续有进展的任务被当成卡死。
        last_seen = time.monotonic()

        async def pump_and_wait() -> int:
            nonlocal last_seen
            while True:
                try:
                    raw = await asyncio.wait_for(proc.stdout.readline(), timeout=5)
                except asyncio.TimeoutError:
                    idle = time.monotonic() - last_seen
                    if idle > idle_timeout:
                        raise _Stalled(idle)
                    continue
                if not raw:
                    return await proc.wait()
                line = raw.decode('utf-8', errors='replace').rstrip('\r\n')
                if line:
                    _append(line)
                    last_seen = time.monotonic()

        try:
            # 连续输出和提前关闭 stdout 的脚本也受总时长上限约束。
            code = await asyncio.wait_for(pump_and_wait(), timeout=MAX_TOTAL_SECONDS)
        except (_Stalled, asyncio.TimeoutError) as exc:
            _state['timed_out'] = True
            if isinstance(exc, asyncio.TimeoutError):
                _append(f'!! 运行超过 {MAX_TOTAL_SECONDS // 3600} 小时上限，已终止')
            else:
                _append(f'!! 已 {int(exc.args[0])}s 无输出，判定卡死并终止')
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            code = await asyncio.wait_for(proc.wait(), timeout=5)
        _state['exit_code'] = code
    except asyncio.CancelledError:
        _state['error'] = '任务已停止'
        raise
    except _LaunchBlocked as exc:
        _state.update(exit_code=1, error=str(exc))
    except FileNotFoundError:
        _state['error'] = '无法启动脚本，请检查解释器和脚本路径'
        logger.warning('任务脚本启动失败，文件不存在')
    except Exception as exc:  # noqa: BLE001
        _state['error'] = '任务执行异常'
        logger.warning('任务执行异常（%s）', type(exc).__name__)
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except OSError as exc:
                logger.warning('终止任务脚本失败（%s）', type(exc).__name__)
        _state['finished_at'] = int(time.time())
        # 在下一组重置共享状态之前，先记录本组历史并返回本次任务自己的结果。
        _record_history(mode, target, group, realm)
        _state['running'] = False
    return _execution_result()


def _execution_result() -> tuple[bool, str]:
    """只允许明确的成功退出。失败时不向每日计划回显脚本输出或异常原文。"""
    if _state['timed_out']:
        return False, '执行超时'
    if _state['error']:
        return False, _state['error']
    code = _state['exit_code']
    if type(code) is not int:
        return False, '未能确认任务结果'
    return (True, '已完成') if code == 0 else (False, f'执行失败，退出码 {code}')


class TaskBusy(Exception):
    """另一个脚本正在运行，排期账号还没有启动。"""


class TaskStopped(Exception):
    """管理员停止正在执行的任务时，后续分组也不应启动。"""


async def wait_result() -> tuple[bool, str]:
    """只等待刚启动的这次执行。下一组启动后也不会把它的结果算给上一组。"""
    task = _task
    if task is None or task.get_loop() is not asyncio.get_running_loop():
        return False, '未能确认任务结果'
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        waiter = asyncio.current_task()
        if waiter is not None and waiter.cancelling():
            raise
        raise TaskStopped from None


class _Stalled(Exception):
    """内部信号：判定子进程卡死（空闲超阈值 / 超过兜底总上限）。"""


def _append(line: str) -> None:
    lines = _state['lines']
    lines.append(line[:400])
    if len(lines) > _MAX_LOG_LINES:
        # 丢最旧的，保留尾部（界面只展示最近的）
        del lines[:len(lines) - _MAX_LOG_LINES]


def _record_history(mode: str, target: str, group: str = '', realm: str = '') -> None:
    """把这次执行的结果写进「任务记录」，让它在历史里能查到。

    只在**真正可能产生写入**的模式下记录（claim / full），且只记一行结果 ——
    逐行上报日志交给采集器读容器日志，这里记的是「面板发起的这次操作」。
    """
    if mode not in ('claim', 'full'):
        return
    ok, result = _execution_result()
    summary = _summarize() if ok else result
    label = {'claim': '一键领奖', 'full': '一键做任务'}[mode]
    level = 'ok' if ok else 'fail'
    scope = f'{group}·{target}' if group else target
    try:
        db.add_task_logs([{
            'ts': _state['finished_at'] or int(time.time()),
            'uid': '' if target.upper() == 'ALL' else target,
            'realm': realm,
            'kind': 'taskrun',
            'level': level,
            'credits': 0,
            'message': f'{label}（{scope}）{summary}',
            # dedup_key 必须唯一：同一次执行只记一条，用结束时间戳 + 分组即可
            'dedup_key': f'taskrun:{group}:{mode}:{target}:{_state["finished_at"]}',
        }])
    except Exception as exc:  # noqa: BLE001
        logger.warning('写入任务执行记录失败（不影响执行）: %s', exc)


def _summarize() -> str:
    """从脚本输出里挑出**结果汇总**行。

    注意别抓错行：脚本开头会打一行 `mode=DRY-RUN accounts=[...]`，那只是**运行
    参数**（不是结果）；真正的结果在结尾的 `task_runner done: accounts=1 ok=3 …`。
    早先按 `mode=` 匹配，抓到的是参数行 —— 记录进历史的「结果」就变成了
    「mode=DRY-RUN …」，等于没记结果（实测发现）。
    """
    for line in reversed(_state['lines']):
        if 'done:' in line or 'task_runner done' in line:
            return line[:200]
    # 没有结果行（例如启动就失败）：用错误/退出码兜底
    if _state['error']:
        return f'失败：{_state["error"][:140]}'
    if _state['timed_out']:
        return '超时终止'
    code = _state['exit_code']
    return '完成' if code == 0 else f'退出码 {code}'


def os_environ() -> dict:
    """单独抽成函数便于测试替换（测试里不需要真实环境变量）。"""
    import os
    return dict(os.environ)


async def stop() -> bool:
    """终止正在跑的进程（界面上的「停止」）。

    取消失竟要等 `_run` 的 finally 跑完（它会 kill 子进程、写运行历史）：
    以前只 cancel 不 await，紧接着再点「开始」可能在新旧两个任务之间看到
    `running=False` 的瞬间，从而起出第二个子进程。
    """
    task = _task
    if not _state['running'] or task is None or task.done():
        return False
    _append('!! 已手动停止')
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:  # noqa: BLE001
        # 子进程失败已经在 _run 里记进状态；这里只等它收尾。
        pass
    # _run 的 finally 已把 running 置回 False；任务若在启动前就被取消，兜一次底。
    if _task is task:
        _state['running'] = False
        _state['finished_at'] = int(time.time())
    return True


async def wait_idle(poll_seconds: float = 1.0,
                    timeout_seconds: float | None = None) -> bool:
    """等待脚本空闲。需要确认任务成败的调用方应使用 wait_result。

    脚本一次只允许跑一个账号目录，所以定时计划必须「启动 → 等结束 → 下一组」。
    返回 True = 已空闲；False = 超时仍没结束（调用方如实记为失败）。
    默认不设超时：`_run` 自己有空闲/总时长上限，会在那里终止。
    """
    started = time.time()
    while _state['running']:
        if timeout_seconds is not None and time.time() - started > timeout_seconds:
            return False
        await asyncio.sleep(poll_seconds)
    return True


# ── 定时领奖（仅 claim 模式）────────────────────────────────
# 只定时跑**幂等领奖**：它不伪造任何行为，只是把账号已完成任务的奖励领回来。
# 「点亮」（full 模式）会产生伪造活跃上报，明确排除在定时之外。

_CLAIM_TICK_SECONDS = 60
_last_claim_day: str = ''
_claim_task: asyncio.Task | None = None


def get_schedule() -> dict:
    """定时领奖的配置（enabled + 整点数组）。

    ⚠️ **这套配置有意不做前端入口**，别把它当「漏接线的功能」补上：

      · 它跑的是**无人值守**的写操作。虽然只做幂等认领（不伪造行为），但用户
        设完就忘了，上游限流 / 账号失效时没有任何人在场看到。
      · 设置页的「定时任务」区块走的是**上游 config.json**（`SCHEDULE_FIELDS`），
        与本模块（管理端自己的调度器）是**两套独立机制**。现在界面只暴露前者，
        用户不会困惑；补了入口就会出现两个都叫「定时」的东西。

    也就是说，缺的不是实现，是「两套机制合并还是分层」这个前置决策。
    路由与封装都在（`/api/task-claim-schedule`、`web/lib/api.ts`），
    决策之后接线即可。详见 UI-UX-ROADMAP 的 P1-8 / P1-9。
    """
    raw = db.get_setting('task_claim_schedule')
    if not isinstance(raw, dict):
        raw = {}
    hours = raw.get('hours')
    if (not isinstance(hours, list) or not hours
            or any(type(h) is not int or not 0 <= h <= 23 for h in hours)):
        return {'enabled': False, 'hours': [10]}
    return {'enabled': raw.get('enabled') is True, 'hours': sorted(set(hours))}


def set_schedule(enabled: bool, hours: list[int]) -> dict:
    """保存定时领奖配置（时间点做合法性校验）。"""
    if not isinstance(enabled, bool):
        raise ValueError('enabled 必须是布尔值')
    if not isinstance(hours, list) or not hours:
        raise ValueError('hours 必须是非空数组')
    clean: list[int] = []
    for h in hours:
        if isinstance(h, bool) or not isinstance(h, int) or not 0 <= h <= 23:
            raise ValueError('hours 必须是 0-23 的整点')
        if h not in clean:
            clean.append(h)
    cfg = {'enabled': enabled, 'hours': sorted(clean)}
    db.set_setting('task_claim_schedule', cfg)
    return cfg


async def _claim_loop() -> None:
    """到点跑一次 claim（每天每个整点最多一次）。"""
    global _last_claim_day
    while True:
        try:
            cfg = get_schedule()
            if cfg['enabled']:
                now = time.localtime()
                # 本地时区与用户一致（面板按用户所在时区显示时间）
                if now.tm_hour in cfg['hours'] and now.tm_min < 2:
                    stamp = f'{now.tm_year}-{now.tm_mon}-{now.tm_mday}-{now.tm_hour}'
                    if stamp != _last_claim_day:
                        _last_claim_day = stamp
                        if not _state['running']:
                            logger.info('定时领奖触发（%s 点档）', now.tm_hour)
                            # 必须 await 线程池版本：start() 里的 available()
                            # 可能 fork docker（脚本缺失时），在事件循环里同步跑
                            # 会冻住整个服务连同对外网关。
                            with taskpacing.scheduled_execution():
                                await start_async('claim', 'ALL',
                                                  current=lambda saved=cfg: get_schedule() == saved)
        except Exception as exc:  # noqa: BLE001
            logger.warning('定时领奖检查失败: %s', exc)
        await asyncio.sleep(_CLAIM_TICK_SECONDS)


def start_scheduler() -> bool:
    """启动定时领奖检查（幂等）。"""
    global _claim_task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    if _claim_task is None or _claim_task.done():
        _claim_task = loop.create_task(_claim_loop())
    return True


def stop_scheduler() -> None:
    global _claim_task
    if _claim_task and not _claim_task.done():
        _claim_task.cancel()
