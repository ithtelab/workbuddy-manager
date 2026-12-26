"""对归一后的 Chat 消息应用可选图片预算。默认关闭，详见 docs/image-budget.md。"""
from __future__ import annotations

import asyncio
import base64
import io
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import cache
from typing import NamedTuple

from .. import db

logger = logging.getLogger('workbuddy.image_budget')
SETTING_KEY = 'image_budget'
_MIB = 1024 * 1024
AUTO_COUNT = 20
AUTO_TOTAL = 8 * _MIB
AUTO_SINGLE = 2 * _MIB
KEEP_CURRENT = 20
KEEP_HISTORY = 10
MAX_HISTORY = 40

# 无论管理员如何调整网关入站限制，都不允许图片解码的开销随之无限增长。
_MAX_IMAGES = 512
_MAX_TOTAL = 64 * _MIB
_MAX_SINGLE = 8 * _MIB
_MAX_SIDE = 8192
_MAX_PIXELS = 8 * _MIB
_MIN_COMPRESS = 48 * 1024
_TIMEOUT = 2.0
_HEADER = re.compile(r'data:image/(png|jpe?g);base64,', re.ASCII | re.IGNORECASE)
_SLOT = threading.BoundedSemaphore(1)
_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix='image-budget')


def mode() -> str:
    """只认本版保存的确切格式，旧库、空值和脏配置都不改写请求。"""
    value = db.get_setting(SETTING_KEY)
    if (isinstance(value, dict) and value.keys() == {'mode'}
            and value['mode'] in ('auto', 'on')):
        return value['mode']
    return 'off'


@cache
def _pillow():
    """仅在管理端查状态或压缩线程中加载。不要用旧版解码外部图片。"""
    try:
        from PIL import Image, features
        # 仅接受完整正式版本和正式版后续修订，拒绝预发布、开发版及无法核实的版本。
        release = re.fullmatch(r'([1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)'
                               r'(?:\.post(?:0|[1-9][0-9]*))?', Image.__version__)
        if (release and tuple(map(int, release.groups())) >= (13, 0, 0)
                and features.check_codec('jpg') and features.check_codec('zlib')):
            return Image
    except Exception:
        pass  # 可选依赖或其二进制组件缺失
    return None


def settings() -> dict:
    return {
        'mode': mode(), 'available': _pillow() is not None,
        'trigger_count': AUTO_COUNT, 'trigger_total_bytes': AUTO_TOTAL,
        'trigger_single_bytes': AUTO_SINGLE, 'keep_current': KEEP_CURRENT,
        'keep_history': KEEP_HISTORY, 'max_history': MAX_HISTORY,
    }


class _Image(NamedTuple):
    url: str
    size: int  # 仅 Base64 数据，不含前缀
    format: str


class _Ref(NamedTuple):
    content: list
    index: int
    image: _Image


def _scan(messages: list) -> tuple[list[_Ref], int]:
    """只看明确的图片块。分界放在最后一次助手回复之后的新用户消息前。

    工具输出里的图会被协议转换器提升为紧跟工具组的 user 消息。助手 → 工具 →
    user 仍属于同一轮，不能把此前的本轮图片当成可省略的历史。
    """
    refs: list[_Ref] = []
    history = 0
    after_reply = False
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get('role')
        if role == 'assistant':
            after_reply = True
        if role not in ('user', 'tool'):
            continue
        if role == 'user' and after_reply:
            history = len(refs)
        after_reply = False
        content = msg.get('content')
        if not isinstance(content, list):
            continue
        for index, part in enumerate(content):
            if not isinstance(part, dict) or part.get('type') not in ('input_image', 'image_url'):
                continue
            url = part.get('image_url')
            if part.get('detail') == 'original':
                continue
            if isinstance(url, dict):
                if url.get('detail') == 'original':
                    continue
                url = url.get('url')
            match = _HEADER.match(url) if isinstance(url, str) else None
            if not match or len(url) == match.end():
                continue
            if len(refs) >= _MAX_IMAGES:
                raise OverflowError
            fmt = 'PNG' if match[1].lower() == 'png' else 'JPEG'
            refs.append(_Ref(content, index, _Image(url, len(url) - match.end(), fmt)))
    return refs, history


def _eligible(images: tuple[_Image, ...], history: int, policy: str) -> list[tuple[int, _Image, bool]]:
    """返回 (位置, 不可变的图片数据, 是否省略)。"""
    if (policy == 'off' or (policy == 'auto' and len(images) <= AUTO_COUNT
                            and sum(image.size for image in images) <= AUTO_TOTAL
                            and all(image.size <= AUTO_SINGLE for image in images))):
        return []
    jobs = []
    for i, image in enumerate(images):
        keep = history - i <= KEEP_HISTORY if i < history else len(images) - i <= KEEP_CURRENT
        if keep or image.size > _MAX_SINGLE:
            continue
        omit = history - i > MAX_HISTORY
        if omit or image.size * 3 // 4 >= _MIN_COMPRESS:
            jobs.append((i, image, omit))
    return jobs


def _simple_png(raw: bytes) -> bool:
    # Pillow 在 open 时就会解析元数据。压缩文本、色彩配置、动画等无法受像素
    # 上限约束，带这些块的文件保留原图。只检查块边界，实际解码仍交给 Pillow。
    pos = 8
    for _ in range(1024):
        if pos + 12 > len(raw):
            return False
        chunk = raw[pos + 4:pos + 8]
        if chunk in (b'zTXt', b'iTXt', b'iCCP', b'eXIf', b'acTL'):
            return False
        if chunk == b'IEND':
            return True
        pos += 12 + int.from_bytes(raw[pos:pos + 4], 'big')
    return False


def _convert(pillow, image: _Image, omit: bool) -> str | None:
    """保持像素尺寸，压缩无收益则保留原图。None 只表示已验证的历史占位。"""
    # 仅对受支持的解码器做直接像素转换，不接受任意格式或 ImageMath 表达式。
    if image.format not in ('PNG', 'JPEG'):
        return image.url
    raw = base64.b64decode(image.url[-image.size:], validate=True)
    if not omit and len(raw) < _MIN_COMPRESS:
        return image.url
    if image.format == 'PNG' and not _simple_png(raw):
        return image.url
    # 限制解码器，防止 data URI 的 MIME 与实际内容不符时启用其他格式插件。
    with pillow.open(io.BytesIO(raw), formats=(image.format,)) as src:
        if (src.format != image.format or max(src.size) > _MAX_SIDE
                or src.width * src.height > _MAX_PIXELS or getattr(src, 'is_animated', False)
                or src.mode not in ('L', 'RGB', 'RGBA') or 'transparency' in src.info
                or src.info.get('exif') or src.info.get('icc_profile')):
            return image.url
        src.load()
        if src.mode == 'RGBA' and src.getextrema()[3] != (255, 255):
            return image.url
        if omit:
            return None
        output = io.BytesIO()
        if src.mode == 'RGBA':
            with src.convert('RGB') as rgb:
                rgb.save(output, format='JPEG', quality=85, comment=b'')
        else:
            src.save(output, format='JPEG', quality=85, comment=b'')
    if output.tell() >= len(raw):
        return image.url
    url = 'data:image/jpeg;base64,' + base64.b64encode(output.getbuffer()).decode('ascii')
    return url if len(url) < len(image.url) else image.url


@cache
def _warn_unavailable() -> None:
    logger.warning('image_budget skipped=pillow_unavailable (requires Pillow>=13 with JPEG and PNG)')


def _check_active(deadline: float, stopped: threading.Event) -> None:
    if stopped.is_set() or time.monotonic() >= deadline:
        raise TimeoutError


def _process(jobs: list[tuple[int, _Image, bool]], deadline: float,
             stopped: threading.Event) -> tuple[dict[int, str | None], int] | None:
    _check_active(deadline, stopped)
    pillow = _pillow()
    if pillow is None:
        _warn_unavailable()
        return None
    changes = {}
    failed = 0
    for index, image, omit in jobs:
        _check_active(deadline, stopped)
        try:
            url = _convert(pillow, image, omit)
        except (ValueError, OSError, pillow.DecompressionBombError):
            # 单张坏图原样交给上游。不把异常原文（可能含输入片段）写入日志。
            failed += 1
            continue
        if url != image.url:
            changes[index] = url
    return changes, failed


class _Result(NamedTuple):
    policy: str
    changes: dict[int, str | None]
    failed: int
    status: str


def _worker(images: tuple[_Image, ...], history: int, deadline: float,
            stopped: threading.Event) -> _Result | None:
    # 读配置也可能等待 SQLite 锁。与解码共用同一个独占线程和截止时间。
    _check_active(deadline, stopped)
    policy = mode()
    _check_active(deadline, stopped)
    if policy == 'off':
        return None
    jobs = _eligible(images, history, policy)
    if not jobs:
        return _Result(policy, {}, 0, 'no_candidates')
    result = _process(jobs, deadline, stopped)
    if result is None:
        return _Result(policy, {}, 0, 'pillow_unavailable')
    return _Result(policy, *result, 'done')


async def _run(images: tuple[_Image, ...], history: int, deadline: float) -> _Result | None:
    # ThreadPoolExecutor 自带无界队列。忙时直接旁路，避免积压多份大请求。
    if not _SLOT.acquire(blocking=False):
        raise BlockingIOError
    try:
        stopped = threading.Event()
        future = _POOL.submit(_worker, images, history, deadline, stopped)
    except BaseException:
        _SLOT.release()
        raise
    # wait_for 超时或请求被取消都不能中断已经运行的数据库读取或解码。等线程真正
    # 完成才放行下一份请求，不能在这个协程的 finally 里提前释放名额。
    future.add_done_callback(lambda _: _SLOT.release())
    try:
        return await asyncio.wait_for(asyncio.wrap_future(future), timeout=deadline - time.monotonic())
    finally:
        # 事件循环的定时器可能略早于单调时钟的截止点触发。超时或取消时显式
        # 通知后台线程，防止它在数据库解锁或当前图片完成后继续解码。
        stopped.set()


def _apply(refs: list[_Ref], changes: dict[int, str | None]) -> None:
    replacements = []
    for i, url in changes.items():
        content, index, _ = refs[i]
        if url is None:
            replacement = {'type': 'text', 'text': '[历史截图已省略]'}
        else:
            part = content[index]
            source = part['image_url']
            image = {**source, 'url': url} if isinstance(source, dict) else url
            replacement = {**part, 'image_url': image}
        replacements.append((content, index, replacement))
    for content, index, replacement in replacements:
        content[index] = replacement


async def apply(payload: dict) -> None:
    """三条协议在鉴权、转换和选定上游之后调用，同一份结果用于流式与非流式。"""
    started = time.monotonic()
    messages = payload.get('messages')
    if not isinstance(messages, list):
        return
    try:
        refs, history = _scan(messages)
        if not refs:
            return  # 无图时不读库、不导入 Pillow、不调度线程
        # 工作线程只持有不可变的图片及位置，超时后也不会触碰请求体。
        images = tuple(ref.image for ref in refs)
        total = sum(image.size for image in images)
        if total > _MAX_TOTAL:
            raise OverflowError
        deadline = started + _TIMEOUT
        result = await _run(images, history, deadline)
        # 最后一张图片可能在截止后才完成，不能依赖事件循环先执行超时回调。
        if time.monotonic() >= deadline:
            raise TimeoutError
        if result is None:
            return
        policy, changes, failed, status = result
        if changes:
            _apply(refs, changes)
    except OverflowError:
        logger.info('image_budget skipped=size_limit')
        return
    except BlockingIOError:
        logger.info('image_budget skipped=busy wait_ms=0')
        return
    except TimeoutError:
        logger.warning('image_budget skipped=timeout')
        return
    except Exception:
        logger.warning('image_budget skipped=internal_error')
        return

    omitted = sum(url is None for url in changes.values())
    log = logger.warning if failed else logger.info
    log('image_budget mode=%s images=%d current=%d history=%d base64_bytes=%d '
        'compressed=%d kept=%d omitted=%d failed=%d status=%s elapsed_ms=%d wait_ms=0',
        policy, len(refs), len(refs) - history, history, total,
        len(changes) - omitted, len(refs) - len(changes), omitted, failed,
        status, (time.monotonic() - started) * 1000)
