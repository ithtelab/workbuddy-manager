"""对外媒体代理：图片生成/编辑与异步视频任务。

本模块只负责媒体 HTTP 合同与流式转发；鉴权、API Key 校验、每密钥限流、模型
allowlist、分组 Key 路由、上游选择、错误封装与请求日志全部复用 gateway 既有
实现，不另起一套安全或计量管线。

两条容易踩坑的边界：
  · 图片/视频提交先做廉价 Bearer 鉴权与限流，再读 body；模型校验在解析后做，
    且不会第二次计限流。
  · 视频提交在事务里占槽并预留 1 token，回执到达后绑定 task_id。后台对账与
    TTL 保证 abandoned task 最终终态，不能永久占着配额。
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from email import policy
from email.parser import BytesParser
import json
import logging
import threading
import time
from urllib.parse import quote
import uuid

import anyio
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .. import config, db, keysvc, logsafe, upstreamsvc
from ..config import _env_int
from ..services import grouppool, upstreamerrors, upstreamtimeout
from . import gateway

logger = logging.getLogger('workbuddy.media')
router = APIRouter(tags=['media'])

# 媒体请求体与聊天的上限分开配置：图片 base64 / multipart 很容易超过旧部署
# `server.max_body_mb` 或聊天环境变量设的小值，不能继承那条链路的上限。
IMAGE_MAX_BODY_MB = max(1, _env_int('WB_GATEWAY_IMAGE_MAX_BODY_MB', 64))
VIDEO_MAX_BODY_MB = max(1, _env_int('WB_GATEWAY_VIDEO_MAX_BODY_MB', 16))
VIDEO_TASK_MAX_BODY_BYTES = max(1024, _env_int('WB_GATEWAY_VIDEO_TASK_MAX_BODY_BYTES', 64 * 1024))
# 响应也按实际字节设限：base64 图片会放大，不能只限制请求体。
IMAGE_RESPONSE_MAX_BYTES = max(0, _env_int('WB_GATEWAY_IMAGE_RESPONSE_MAX_MB', 48)) * 1024 * 1024
VIDEO_TASK_RESPONSE_MAX_BYTES = max(
    1024, _env_int('WB_GATEWAY_VIDEO_TASK_RESPONSE_MAX_BYTES', 1024 * 1024))
# 只限制视频成品转发字节数，不把视频读进内存；0 表示不限制。
VIDEO_CONTENT_MAX_BYTES = max(0, _env_int('WB_GATEWAY_VIDEO_CONTENT_MAX_MB', 256)) * 1024 * 1024

# 网络断开后关闭连接也可能卡住；限制每次屏蔽取消的清理时间。
_VIDEO_CLOSE_TIMEOUT_SECONDS = 5

# 每 Key 未结算视频槽位与进程内媒体并发。0 = 对应限制关闭。
VIDEO_TASK_MAX_PENDING = max(0, _env_int('WB_GATEWAY_VIDEO_MAX_PENDING', 3))
VIDEO_TASK_TTL_SECONDS = max(60, _env_int('WB_GATEWAY_VIDEO_TASK_TTL_SECONDS', 86400))
VIDEO_SUBMIT_TTL_SECONDS = max(30, _env_int('WB_GATEWAY_VIDEO_SUBMIT_TTL_SECONDS', 300))
VIDEO_RECONCILE_SECONDS = max(5, _env_int('WB_GATEWAY_VIDEO_RECONCILE_SECONDS', 60))
MEDIA_GLOBAL_CONCURRENCY = max(0, _env_int('WB_GATEWAY_MEDIA_CONCURRENCY', 16))
MEDIA_KEY_CONCURRENCY = max(0, _env_int('WB_GATEWAY_MEDIA_CONCURRENCY_PER_KEY', 4))

_HOP_BY_HOP = frozenset({
    'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
    'te', 'trailer', 'transfer-encoding', 'upgrade',
})
_PASSTHROUGH_HEADERS = frozenset({
    'content-type', 'content-length', 'content-disposition', 'accept-ranges',
    'content-range', 'etag', 'last-modified', 'cache-control', 'expires',
    'x-request-id', 'x-trace-id',
})
_VIDEO_MIME_TYPES = frozenset({
    'video/mp4', 'video/webm', 'video/quicktime', 'video/x-m4v',
})
_IMAGE_MIME_TYPES = frozenset({
    'image/png', 'image/jpeg', 'image/webp', 'image/gif', 'image/avif',
})
_SANDBOX_CSP = "default-src 'none'; sandbox"


class _UpstreamPayloadTooLarge(RuntimeError):
    """上游 JSON / 图片响应实际字节超过上限。"""


class _VideoContentTooLarge(RuntimeError):
    """响应头已发出后用于中止无界视频流的内部信号。"""


class _VideoTaskMismatch(ValueError):
    """查询回执无法归到原任务，不能透出其他任务的信息或代它结算。"""

    def __init__(self) -> None:
        super().__init__('上游视频回执与查询的任务号不一致，请稍后重试')

    def response(self) -> Response:
        return gateway._oai_error(str(self), 502, 'api_error', 'video_task_mismatch')


class _MediaSlots:
    """进程内原子在途计数；不绑定事件循环，流式响应结束后才释放。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.total = 0
        self.by_key: dict[int, int] = {}

    def acquire(self, key_id: int | None) -> bool:
        kid = int(key_id or 0)
        with self.lock:
            if MEDIA_GLOBAL_CONCURRENCY and self.total >= MEDIA_GLOBAL_CONCURRENCY:
                return False
            if kid and MEDIA_KEY_CONCURRENCY and self.by_key.get(kid, 0) >= MEDIA_KEY_CONCURRENCY:
                return False
            self.total += 1
            if kid:
                self.by_key[kid] = self.by_key.get(kid, 0) + 1
            return True

    def release(self, key_id: int | None) -> None:
        kid = int(key_id or 0)
        with self.lock:
            self.total = max(0, self.total - 1)
            if kid:
                left = self.by_key.get(kid, 0) - 1
                if left > 0:
                    self.by_key[kid] = left
                else:
                    self.by_key.pop(kid, None)


_media_slots = _MediaSlots()
_reconcile_running = False
_reconciler_task: asyncio.Task | None = None


def _acquire_media_slot(key_id: int | None) -> Response | None:
    if _media_slots.acquire(key_id):
        return None
    return gateway._oai_error(
        '媒体请求并发已满，请稍后重试', 429, 'rate_limit_error', 'media_concurrency_limited',
        retry_after=1)


def _too_large(limit: int, env_name: str) -> Response:
    if limit >= 1024 * 1024:
        size = f'{limit // 1024 // 1024} MB'
    else:
        size = f'{limit // 1024} KB'
    return gateway._oai_error(
        f'请求体超过 {size} 上限：请压缩内容，或提高环境变量 {env_name}（改完需重启面板）',
        413, 'invalid_request_error', 'payload_too_large',
    )


async def _read_body(request: Request, limit: int, env_name: str) -> tuple[bytes | None, Response | None]:
    """按媒体端点自己的上限读取原始字节，Content-Length 与分块读取都校验。"""
    try:
        declared = int(request.headers.get('content-length') or 0)
    except ValueError:
        declared = 0
    if declared > limit:
        return None, _too_large(limit, env_name)
    chunks: list[bytes] = []
    size = 0
    try:
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                return None, _too_large(limit, env_name)
            chunks.append(chunk)
    except Exception:  # noqa: BLE001
        return None, gateway._oai_error('读取请求体失败', 400)
    return b''.join(chunks), None


def _json_object(raw: bytes) -> tuple[dict | None, Response | None]:
    try:
        body = json.loads(raw)
    except Exception:  # noqa: BLE001
        return None, gateway._oai_error('请求体不是合法 JSON', 400)
    if not isinstance(body, dict):
        return None, gateway._oai_error('请求体必须是 JSON 对象', 400)
    return body, None


def _multipart_model(raw: bytes, content_type: str) -> str | None:
    """只解析 multipart 的 model 字段用于鉴权；不改写、不重组表单。"""
    try:
        head = f'Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n'.encode('latin-1')
        message = BytesParser(policy=policy.default).parsebytes(head + raw)
        if not message.is_multipart():
            return None
        for part in message.iter_parts():
            if part.get_param('name', header='content-disposition') != 'model':
                continue
            value = part.get_payload(decode=True)
            if value is None:
                continue
            return value.decode(part.get_content_charset() or 'utf-8', errors='replace').strip()
    except Exception:  # noqa: BLE001
        return None
    return None


def _requested_model(body: dict | None) -> tuple[str | None, Response | None]:
    if not body:
        return None, None
    model = body.get('model')
    if model is not None and not isinstance(model, str):
        return None, gateway._oai_error('model 必须是字符串', 400, 'invalid_request_error', 'invalid_model')
    return model, None


def _authorize_before_body(request: Request, protocol: str):
    """只做廉价凭据 / IP / 密钥状态 / 限流检查，模型相关校验留到 body 解析后。"""
    return gateway._authorize(request, None, is_model_list=True, protocol=protocol)


def _validate_model_after_body(request: Request, key: dict, ip: str, model: str | None,
                               mapped: str | None, protocol: str) -> Response | None:
    """复用 keysvc.validate 的模型/版本判据，但不再次调用限流器。"""
    reason = keysvc.validate(key, ip, model, mapped_model=mapped)
    if not reason:
        return None
    gateway._record(key, ip, model or '', mapped or '', getattr(reason, 'status', 403),
                    0, 0, 0, request.headers.get('user-agent'), reason, False,
                    account_expected=False, protocol=protocol)
    gateway._log_ip(ip, request.url.path, True, request.headers.get('user-agent'),
                    gateway._key_reject_code(reason, False))
    status = getattr(reason, 'status', 403)
    return gateway._oai_error(reason, status, getattr(reason, 'err_type', 'permission_error'),
                              getattr(reason, 'code', 'forbidden'),
                              retry_after=60 if status == 429 else None)


def _first_int(usage: dict, names: tuple[str, ...]) -> int:
    for name in names:
        value = usage.get(name)
        if value is None or isinstance(value, bool):
            continue
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number >= 0:
            return number
    return 0


def _optional_int(usage: dict, names: tuple[str, ...]) -> int | None:
    for name in names:
        if name not in usage:
            continue
        value = usage.get(name)
        if value is None or isinstance(value, bool):
            continue
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number >= 0:
            return number
    return None


def _media_usage(usage: object) -> tuple[dict, int, int, float | None]:
    data = usage if isinstance(usage, dict) else {}
    pt = _first_int(data, ('prompt_tokens', 'input_tokens', 'input_image_tokens'))
    ct = _optional_int(data, ('completion_tokens', 'output_tokens', 'output_image_tokens',
                              'output_video_tokens', 'image_tokens'))
    # 只有 total_tokens、没有 output 字段时，输出 token 应为 total - input；
    # 直接拿 total 当 completion 会把输入算两遍（例如 input=10, total=30 → 40）。
    if ct is None:
        total = _optional_int(data, ('total_tokens',))
        ct = max(0, total - pt) if total is not None else 0
    return data, pt, ct, gateway._usage_credit(data)


def _receipt_task_id(payload: object, expected: str = '') -> str:
    """显式 task_id 优先。包装层的 id、request_id 和成品 id 不一定是任务号。"""
    data = payload if isinstance(payload, dict) else {}
    nested = data.get('data') if isinstance(data.get('data'), dict) else {}
    records = (data, nested)
    ids = [value for item in records if (value := str(item.get('task_id') or '').strip())]
    if not ids:
        # OpenAI 视频对象的 id 标识任务，不把其他类型对象（例如成品文件）的 id 当任务号。
        ids = [value for item in records
               if item.get('object') == 'video' and (value := str(item.get('id') or '').strip())]
    if not ids:
        # 简写回执只含 id 和状态。优先取 data 里的任务，忽略外层请求跟踪号。
        for record in (nested, data):
            value = str(record.get('id') or '').strip()
            if not value or record.get('object'):
                continue
            if value in (record.get('request_id'), record.get('trace_id')):
                continue
            status = str(record.get('status') or '').strip().lower()
            if (_completed(status) or _failed(status)
                    or status in ('queued', 'pending', 'created', 'in_progress', 'running', 'processing')):
                ids.append(value)
                break
    if expected:
        if any(value != expected for value in ids):
            raise _VideoTaskMismatch()
        # 允许上游不回显任务号。查询与结算的对象始终是原来经过归属校验的任务。
        return expected
    # 提交回执有时只有 id，没有状态。
    return db._clean(ids[0] if ids else data.get('id') or nested.get('id'), 256).strip()


async def _read_video_receipt(resp: object, task_id: str) -> tuple[object | None, bytes]:
    """在透传或记账前核对任务号。失败回执也可能含有其他任务的数据。"""
    return await _read_response_payload(resp, VIDEO_TASK_RESPONSE_MAX_BYTES, expected_task_id=task_id)


def _task_info(payload: object, fallback_id: str = '') -> tuple[str, str, dict, str, str | None]:
    """从上游 OpenAI 形状回执里取 task_id/status/usage/model/error。"""
    data = payload if isinstance(payload, dict) else {}
    nested = data.get('data') if isinstance(data.get('data'), dict) else {}
    # 查询回执已在 _read_video_receipt 检查。归属与结算沿用查询的任务号。
    task_id = fallback_id or _receipt_task_id(payload)
    status = db._clean(data.get('status') or nested.get('status') or '', 32).strip().lower()
    usage = data.get('usage') if isinstance(data.get('usage'), dict) else nested.get('usage')
    model = db._clean(data.get('model') or nested.get('model') or '', 128).strip()
    error_obj = data.get('error') if isinstance(data.get('error'), dict) else nested.get('error')
    error = db._clean(error_obj.get('message'), 500) if isinstance(error_obj, dict) else None
    return task_id, status, usage if isinstance(usage, dict) else {}, model, error or None


def _completed(status: str) -> bool:
    return status in ('completed', 'succeeded', 'success')


def _failed(status: str) -> bool:
    return status in (
        'failed', 'error', 'cancelled', 'canceled',
        'expired', 'timeout', 'timed_out', 'not_found', 'gone',
    )


def _safe_task_id(task_id: str) -> tuple[str | None, Response | None]:
    value = str(task_id or '').strip()
    if not value:
        return None, gateway._oai_error('task_id is required', 400, 'invalid_request_error', 'invalid_task_id')
    if len(value) > 256 or '/' in value or '\\' in value or any(ord(ch) < 32 for ch in value):
        return None, gateway._oai_error('task_id 格式不合法', 400, 'invalid_request_error', 'invalid_task_id')
    return value, None


_LOCAL_MEDIA_MESSAGE = '同址独立账号分组暂不支持图片和视频，请联系管理员为该分组配置独立上游。'


def _local_media_error() -> Response:
    return gateway._oai_error(_LOCAL_MEDIA_MESSAGE, 503, 'api_error', 'local_media_unavailable')


def _generation_upstream(request: Request, key: dict, ip: str, model: str | None,
                         mapped: str | None, protocol: str) -> tuple[dict | None, Response | None]:
    """本地独立账号池只实现聊天、目录和搜索，不能借默认池的账号生成媒体。"""
    ua = request.headers.get('user-agent')
    upstream, err = gateway._upstream_for(
        key, ip=ip, model=model or '', mapped=mapped or '', ua=ua, protocol=protocol)
    if err is not None or not upstreamsvc.uses_local_group_pool(upstream):
        return upstream, err
    gateway._record(key, ip, model or '', mapped or '', 503, 0, 0, 0, ua, _LOCAL_MEDIA_MESSAGE,
                    False, protocol=protocol, account_expected=False)
    return None, _local_media_error()


def _video_task_upstream(key_id: int, task_id: str) -> tuple[dict | None, Response | None]:
    """只按提交记录选路；密钥改绑后也不能向其他上游发送任务号。"""
    row = db.query_one(
        "SELECT video_upstream_id FROM request_logs WHERE key_id = ? AND task_id = ? "
        "AND COALESCE(protocol, 'chat') = 'video' LIMIT 1",
        (key_id, _clean_task_id(task_id)),
    )
    if row is None:
        return None, _video_task_not_found()
    upstream = _upstream_from_snapshot(row['video_upstream_id'])
    if upstream is None:
        return None, gateway._oai_error('该任务的原上游不可用', 503, 'api_error', 'upstream_unavailable')
    if upstreamsvc.uses_local_group_pool(upstream):
        return None, _local_media_error()
    return upstream, None


def _authorize_video_read(request: Request):
    return gateway._authorize(request, None, is_model_list=True, video_task_read=True, protocol='video')


def _clean_task_id(task_id: str) -> str:
    return db._clean(task_id, 256)


def _video_task_not_found() -> Response:
    return gateway._oai_error(
        '查不到该视频任务', 404, 'invalid_request_error', 'task_not_found',
    )


def _response_bytes(resp: object) -> bytes:
    content = getattr(resp, 'content', None)
    if isinstance(content, bytes):
        return content
    return str(getattr(resp, 'text', '') or '').encode('utf-8', errors='replace')


def _response_json(resp: object) -> object:
    """兼容非流式调用方；媒体转发本身使用 _read_response_payload 只解析一次。"""
    try:
        return resp.json()
    except Exception:  # noqa: BLE001
        return None


async def _read_response_payload(resp: object, limit: int, *,
                                 expected_task_id: str = '') -> tuple[object | None, bytes]:
    """流式读入且有实际字节上限；JSON 只解析一次，返回原始字节供非 JSON 回退。"""
    buf = bytearray()
    async for chunk in resp.aiter_bytes():
        buf.extend(chunk)
        if limit and len(buf) > limit:
            raise _UpstreamPayloadTooLarge(
                f'上游响应超过 {limit // 1024 // 1024} MB 转发上限')
    raw = bytes(buf)
    if not raw:
        return None, raw
    try:
        payload = json.loads(raw)
    except Exception:  # noqa: BLE001
        payload = None
    # 准入被拒时没有真实任务和消费。记账、绑定任务和读取诊断之前丢弃额外字段。
    if gateway._is_credit_reserve(resp.status_code, payload):
        return gateway._reserve_log_body(payload), b''
    if expected_task_id:
        _receipt_task_id(payload, expected_task_id)
    if resp.status_code >= 400:
        payload = _public_error(resp.status_code, payload, raw)
    return payload, raw


def _public_error(status: int, payload: object, raw: bytes) -> object:
    """媒体任务原有 404/405 和扩展字段保持不变。安全信封不能附带任务号或计费。"""
    if error := upstreamerrors.pool_error(status, payload):
        return {'error': error}
    text = raw.decode('utf-8', errors='replace')
    if logsafe.has_credentials(text):
        return gateway._redacted_failure(text)
    return payload


def _media_account_fields(resp: object, payload: object, *, backfill: bool = True) -> dict:
    if gateway._is_credit_reserve(resp.status_code, payload):
        return {'account': None, 'account_expected': False}
    return gateway._account_fields(resp, backfill=backfill)


def _passthrough_headers(resp: object) -> dict[str, str]:
    headers = getattr(resp, 'headers', None) or {}
    out: dict[str, str] = {}
    encoding = str(headers.get('content-encoding') or headers.get('Content-Encoding') or '').strip().lower()
    for name, value in headers.items():
        lowered = str(name).lower()
        if lowered in _HOP_BY_HOP or lowered not in _PASSTHROUGH_HEADERS:
            continue
        # httpx 默认已解压实体；此时上游的压缩 Content-Length 不再对应转发字节。
        if lowered == 'content-length' and encoding and encoding != 'identity':
            continue
        # 组内账号标签只用于服务端记账，不能泄露给客户端。
        if lowered == grouppool.GROUP_ACCOUNT_HEADER:
            continue
        out[lowered] = str(value)
    if seconds := upstreamerrors.retry_seconds(headers):
        out['retry-after'] = str(seconds)
    return out


def _json_headers(resp: object) -> dict[str, str]:
    headers = _passthrough_headers(resp)
    for name in ('content-type', 'content-length', 'content-disposition', 'content-encoding'):
        headers.pop(name, None)
    return headers


def _json_passthrough(resp: object, payload: object) -> Response:
    return JSONResponse(payload, status_code=int(resp.status_code), headers=_json_headers(resp))


def _error_response(resp: object, payload: object, raw: bytes) -> Response:
    """错误响应强制 JSON，绝不能让上游 text/html 原样下发。"""
    status = int(resp.status_code)
    if gateway._is_credit_reserve(status, payload):
        return JSONResponse(gateway._reserve_error_body(), status_code=status)
    headers = _json_headers(resp)
    seconds = None
    if status in (429, 503):
        seconds = upstreamerrors.retry_seconds(getattr(resp, 'headers', None), raw.decode('utf-8', errors='replace'))
    if error := upstreamerrors.pool_error(status, payload):
        payload = {'error': error}
        headers = {}
    if seconds:
        headers['retry-after'] = str(seconds)
    if payload is not None:
        try:
            return JSONResponse(payload, status_code=status, headers=headers)
        except (TypeError, ValueError):
            pass
    message = _error_text(payload, raw) or f'上游返回 {status}'
    return gateway._oai_error(message, status, 'api_error', 'upstream_error', retry_after=seconds)


def _raw_response(resp: object) -> Response:
    """非流式兼容入口；任务/错误响应强制 JSON。"""
    payload = _response_json(resp)
    raw = _response_bytes(resp)
    if int(resp.status_code) >= 400 and not gateway._is_credit_reserve(resp.status_code, payload):
        payload = _public_error(resp.status_code, payload, raw)
    return _error_response(resp, payload, raw)


def _error_text(payload: object, raw: bytes) -> str | None:
    if isinstance(payload, dict):
        err = payload.get('error')
        if isinstance(err, dict):
            # 有诊断的准入拒绝在 _read_response_payload 中已清空原始报文。
            if not raw and 'reserve_source' in err and 'reserve_reason' in err:
                return gateway._reserve_log_text(payload)
            return logsafe.redact_log_text(err.get('message') or payload)
        if err:
            return logsafe.redact_log_text(err)
    text = raw.decode('utf-8', errors='replace').strip()
    return logsafe.redact_log_text(text) if text else None


def _video_read_timeout(body: dict) -> float:
    """wait=true 时让本端等待上限覆盖客户端 timeout_seconds，并留 30 秒余量。"""
    timeout = float(upstreamtimeout.read_timeout_seconds())
    if body.get('wait') is not True:
        return timeout
    # 与随包网关 videoWait 一致，默认 15 分钟，最多 30 分钟。
    raw = body.get('timeout_seconds')
    try:
        seconds = 0 if isinstance(raw, bool) else int(raw)
    except (TypeError, ValueError, OverflowError):
        seconds = 0
    wait = min(seconds, 1800) if seconds > 0 else 900
    return max(timeout, wait + 30.0)


@db.recording_usage()
def _settle_video(*, key: dict, ip: str, model: str, mapped: str, task_id: str,
                  task_status: str, status: int, latency: int, ua: str | None,
                  usage: dict, error: str | None = None, account: str | None = None) -> None:
    """首次完成/失败时原子补记；只有赢得结算权的一方才累计用量。"""
    if not task_id:
        return
    _, pt, ct, credit = _media_usage(usage)
    ts = int(time.time())
    try:
        # 查询可能省略模型或只返回裸名，不能覆盖提交时的别名及跨区映射。
        row = db.query_one(
            'SELECT model, mapped_model FROM request_logs WHERE key_id = ? AND task_id = ? '
            "AND protocol = 'video' LIMIT 1", (key['id'], task_id),
        )
        if row:
            model = row['model'] or model
            mapped = row['mapped_model'] or mapped
        model, mapped = db._clean(model, 128), db._clean(mapped, 128)
        claimed = db.settle_video_request_log(
            key_id=key['id'], ip=ip, model=model, mapped_model=mapped, task_id=task_id,
            task_status=task_status, status=status, latency_ms=latency, ua=ua,
            error=error, prompt_tokens=pt, completion_tokens=ct, credit=credit,
            account=account, ts=ts,
        )
        if not _completed(task_status):
            return
        count_request = bool(claimed)
        if not claimed:
            # 下载可能先到 completed、稍后查询才带回 usage：只补缺失的
            # token/credit，请求数不重复加。
            if not (pt or ct or credit):
                return
            delta = db.enrich_video_request_log_usage(key['id'], task_id, pt, ct, credit)
            if delta is None:
                return
            ts, pt, ct, credit = delta
        total = pt + ct
        keysvc.touch(key, ip, total, credit)
        db.bump_usage(key['id'], model, pt, ct, credit, mapped_model=mapped,
                      realm=db.realm_of_model(mapped or model), ts=ts, count_request=count_request)
    except Exception as exc:  # noqa: BLE001
        logger.warning('补记视频任务用量失败（不影响请求）: %s', exc)


def _observe_video_payload(*, key: dict, ip: str, ua: str | None, payload: object,
                           status: int, latency: int, fallback_id: str = '',
                           fallback_model: str = '', mapped: str = '',
                           account: str | None = None) -> None:
    task_id, task_status, usage, model, error = _task_info(payload, fallback_id)
    if not task_id:
        return
    model = model or fallback_model
    if _completed(task_status) or _failed(task_status):
        _settle_video(key=key, ip=ip, model=model, mapped=mapped or model,
                      task_id=task_id, task_status=task_status, status=status,
                      latency=latency, ua=ua, usage=usage, error=error, account=account)
    elif task_status:
        try:
            db.update_video_task_status(key['id'], task_id, task_status)
        except Exception as exc:  # noqa: BLE001
            logger.warning('更新视频任务状态失败（不影响请求）: %s', exc)


def _note_video_error(*, key: dict, ip: str, ua: str | None, task_id: str,
                      status: int, latency: int, error: str | None) -> None:
    """把查询/下载错误写回同一条视频逻辑记录，不新开一条用量账。"""
    error = db._clean(error, 500) if error else None
    try:
        exists = db.query_one(
            "SELECT 1 FROM request_logs WHERE key_id = ? AND task_id = ? "
            "AND COALESCE(protocol, 'chat') = 'video' LIMIT 1",
            (key['id'], task_id),
        )
        if exists:
            # 网关重启后的分批探测也会返回 404。只有明确终态或 TTL 到期才能结算。
            db.update_video_task_status(key['id'], task_id, 'query_error', error=error)
        else:
            gateway._record(
                key, ip, '', '', status, 0, 0, latency, ua, error, False,
                protocol='video', task_id=task_id, task_status='query_error',
                settled=False, account_expected=False,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning('记录视频任务错误失败（不响响应）: %s', exc)


async def _proxy_image(request: Request, path: str) -> Response:
    # 先鉴权，再占槽，最后才读 body。槽位覆盖 body 缓冲、解析与整个上游在途期；
    # 外层 finally 保证非法 JSON、模型拒绝、上游异常等所有出口都释放。
    key, ip, err = _authorize_before_body(request, 'image')
    if err:
        return err
    assert key is not None
    slot_err = _acquire_media_slot(key['id'])
    if slot_err:
        return slot_err
    try:
        return await _proxy_image_authorized(request, path, key, ip)
    finally:
        _media_slots.release(key['id'])


async def _proxy_image_authorized(request: Request, path: str, key: dict, ip: str) -> Response:
    raw, err = await _read_body(request, IMAGE_MAX_BODY_MB * 1024 * 1024,
                                'WB_GATEWAY_IMAGE_MAX_BODY_MB')
    if err:
        return err
    assert raw is not None
    content_type = request.headers.get('content-type') or ''
    multipart = content_type.lower().startswith('multipart/form-data')
    if multipart:
        if path != '/v1/images/edits':
            return gateway._oai_error('文生图请用 application/json（multipart 只用于图生图）',
                                      400, 'invalid_request_error', 'invalid_content_type')
        requested_model = _multipart_model(raw, content_type)
        if not requested_model:
            return gateway._oai_error('multipart 必须提供非空 model 字段', 400,
                                      'invalid_request_error', 'invalid_model')
        body = None
    else:
        body, err = _json_object(raw)
        if err:
            return err
        requested_model, err = _requested_model(body)
        if err:
            return err

    mapped = gateway._map_model(requested_model)
    err = _validate_model_after_body(request, key, ip, requested_model, mapped, 'image')
    if err:
        return err
    if multipart and mapped != requested_model:
        # 最小可靠方案：不重建 multipart，避免鉴权别名与实际转发模型不一致。
        return gateway._oai_error(
            '该模型配置了映射，multipart 图生图无法安全改写；请使用未映射模型或 JSON data URL',
            400, 'invalid_request_error', 'model_mapping_requires_json')
    if body is not None and mapped:
        body['model'] = mapped

    upstream, upstream_err = _generation_upstream(request, key, ip, requested_model, mapped, 'image')
    if upstream_err:
        return upstream_err
    backfill = gateway._uses_default_account_log(upstream)
    url = f'{upstream["base_url"]}{path}'
    headers = gateway._upstream_headers(upstream)
    if multipart:
        # 保留客户端原始 Content-Type（含 boundary）与文件字节，不能 JSON 解析。
        headers['Content-Type'] = content_type
    started = time.time()
    try:
        async with grouppool.upstream_client(
                upstream, upstreamtimeout.read_timeout_seconds(), connect=5) as client:
            async with client.stream('POST', url, content=raw if multipart else None,
                                     json=None if multipart else body, headers=headers) as resp:
                payload, response_raw = await _read_response_payload(resp, IMAGE_RESPONSE_MAX_BYTES)
        latency = int((time.time() - started) * 1000)
        usage, pt, ct, _credit = _media_usage(payload.get('usage') if isinstance(payload, dict) else None)
        error = None if int(resp.status_code) < 400 else _error_text(payload, response_raw)
        gateway._record(
            key, ip, requested_model or '', mapped or '', int(resp.status_code), pt, ct,
            latency, request.headers.get('user-agent'), error, False, usage=usage,
            protocol='image', count_usage=int(resp.status_code) < 400,
            **_media_account_fields(resp, payload, backfill=backfill),
        )
        if int(resp.status_code) >= 400:
            return _error_response(resp, payload, response_raw)
        if payload is not None:
            response_raw = b''  # 序列化 JSON 前释放完整原文，避免 base64 双份常驻
            return _json_passthrough(resp, payload)
        mime = str(resp.headers.get('content-type') or '').split(';', 1)[0].strip().lower()
        if mime in _IMAGE_MIME_TYPES:
            return Response(response_raw, status_code=int(resp.status_code), media_type=mime,
                            headers={**_json_headers(resp), 'Content-Security-Policy': _SANDBOX_CSP})
        return gateway._oai_error('上游图片响应不是合法 JSON 或受支持的图片格式', 502,
                                  'api_error', 'invalid_image_response')
    except _UpstreamPayloadTooLarge as exc:
        latency = int((time.time() - started) * 1000)
        gateway._record(key, ip, requested_model or '', mapped or '', 502, 0, 0,
                        latency, request.headers.get('user-agent'), str(exc), False,
                        account_expected=backfill and gateway._account_expected_after_error(exc), protocol='image')
        return gateway._oai_error(str(exc), 502, 'api_error', 'upstream_response_too_large')
    except Exception as exc:  # noqa: BLE001
        diagnostic = gateway._upstream_diagnostic(exc, upstream)
        latency = int((time.time() - started) * 1000)
        gateway._record(key, ip, requested_model or '', mapped or '', 502, 0, 0,
                        latency, request.headers.get('user-agent'), diagnostic, False,
                        account_expected=backfill and gateway._account_expected_after_error(exc), protocol='image')
        return gateway._unavailable_response()


def _release_submission(reservation_id: str, key_id: int, error: str) -> None:
    try:
        db.release_video_reservation(reservation_id, key_id, error=error)
    except Exception as exc:  # noqa: BLE001
        # 占槽自身有 TTL，后台最终会释放；这里不能把原始上游错误覆盖掉。
        logger.warning('释放视频提交占槽失败（将由 TTL 兜底）: %s', exc)


async def _proxy_video_submit(request: Request, path: str) -> Response:
    key, ip, err = _authorize_before_body(request, 'video')
    if err:
        return err
    assert key is not None
    slot_err = _acquire_media_slot(key['id'])
    if slot_err:
        return slot_err
    try:
        return await _proxy_video_submit_authorized(request, path, key, ip)
    finally:
        _media_slots.release(key['id'])


async def _proxy_video_submit_authorized(request: Request, path: str, key: dict, ip: str) -> Response:
    raw, err = await _read_body(request, VIDEO_MAX_BODY_MB * 1024 * 1024,
                                'WB_GATEWAY_VIDEO_MAX_BODY_MB')
    if err:
        return err
    assert raw is not None
    body, err = _json_object(raw)
    if err:
        return err
    requested_model, err = _requested_model(body)
    if err:
        return err
    mapped = gateway._map_model(requested_model)
    err = _validate_model_after_body(request, key, ip, requested_model, mapped, 'video')
    if err:
        return err
    if mapped:
        body['model'] = mapped

    upstream, upstream_err = _generation_upstream(request, key, ip, requested_model, mapped, 'video')
    if upstream_err:
        return upstream_err
    backfill = gateway._uses_default_account_log(upstream)
    reservation_id = uuid.uuid4().hex
    read_timeout = _video_read_timeout(body)
    submitted_at = int(time.time())
    # 同步生成额外覆盖连接及回执落库时间，异步丢回执仍按普通 TTL 回收。
    deadline = submitted_at + int(read_timeout) + 30 if body.get('wait') is True else None
    try:
        reserved = db.reserve_video_task(
            reservation_id=reservation_id, key_id=key['id'], max_pending=VIDEO_TASK_MAX_PENDING,
            ts=submitted_at, submit_deadline=deadline, ip=ip,
            model=requested_model or '', mapped_model=mapped or '',
            ua=request.headers.get('user-agent'), upstream_id=upstream.get('id'))
        if reserved != 'ok':
            if reserved == 'task_limit':
                msg = f'每 Key 最多 {VIDEO_TASK_MAX_PENDING} 个未结算视频任务，请等待已有任务完成'
                code = 'video_task_limit_exceeded'
            else:
                msg = '密钥 token 额度不足以预留新的视频任务，请等待已有任务结算'
                code = reserved
            gateway._record(key, ip, requested_model or '', mapped or '', 429, 0, 0, 0,
                            request.headers.get('user-agent'), msg, False,
                            account_expected=False, protocol='video')
            return gateway._oai_error(msg, 429, 'insufficient_quota', code, retry_after=5)
    except Exception as exc:  # noqa: BLE001
        return gateway._oai_error(f'视频任务占槽失败: {exc}', 503, 'api_error', 'video_reservation_failed')

    url = f'{upstream["base_url"]}{path}'
    headers = gateway._upstream_headers(upstream)
    started = time.time()
    try:
        async with grouppool.upstream_client(
                upstream, read_timeout, connect=5) as client:
            async with client.stream('POST', url, json=body, headers=headers) as resp:
                payload, response_raw = await _read_response_payload(resp, VIDEO_TASK_RESPONSE_MAX_BYTES)
        latency = int((time.time() - started) * 1000)
        task_id, task_status, usage, model, task_error = _task_info(payload)
        if not task_status:
            task_status = 'queued' if task_id else ''
        error = None if int(resp.status_code) < 400 else _error_text(payload, response_raw)
        if task_id and (_safe_task_id(task_id)[1] is not None):
            _release_submission(reservation_id, key['id'], '上游 task_id 格式不合法')
            return gateway._oai_error('上游 task_id 格式不合法', 502, 'api_error', 'invalid_upstream_task')
        if not task_id:
            _release_submission(reservation_id, key['id'], error or '上游未返回 task_id')
            gateway._record(
                key, ip, requested_model or '', mapped or '', int(resp.status_code), 0, 0,
                latency, request.headers.get('user-agent'), error or task_error, False,
                protocol='video', settled=True, **_media_account_fields(resp, payload, backfill=backfill),
            )
        else:
            attached = db.attach_video_task(
                reservation_id=reservation_id, key_id=key['id'], task_id=task_id,
                task_status=task_status, ts=int(time.time()), status=int(resp.status_code),
                latency=latency, error=error or task_error,
                **_media_account_fields(resp, payload, backfill=backfill))
            if attached == 'attached':
                if int(resp.status_code) >= 400:
                    task_status = 'failed'
                if _completed(task_status) or _failed(task_status):
                    _settle_video(
                        key=key, ip=ip, model=model or requested_model or '', mapped=mapped or '',
                        task_id=task_id, task_status=task_status, status=int(resp.status_code),
                        latency=latency, ua=request.headers.get('user-agent'), usage=usage,
                        error=task_error or error, account=gateway._response_account(resp))
            elif attached == 'expired':
                return gateway._oai_error('视频提交结果未知：占槽已超时，请稍后查询任务', 502,
                                          'api_error', 'video_submission_untracked')
        if int(resp.status_code) >= 400:
            return _error_response(resp, payload, response_raw)
        return _json_passthrough(resp, payload)
    except _UpstreamPayloadTooLarge as exc:
        _release_submission(reservation_id, key['id'], str(exc))
        latency = int((time.time() - started) * 1000)
        gateway._record(key, ip, requested_model or '', mapped or '', 502, 0, 0,
                        latency, request.headers.get('user-agent'), str(exc), False,
                        account_expected=backfill and gateway._account_expected_after_error(exc), protocol='video')
        return gateway._oai_error(str(exc), 502, 'api_error', 'upstream_response_too_large')
    except Exception as exc:  # noqa: BLE001
        diagnostic = gateway._upstream_diagnostic(exc, upstream)
        _release_submission(reservation_id, key['id'], diagnostic)
        latency = int((time.time() - started) * 1000)
        gateway._record(key, ip, requested_model or '', mapped or '', 502, 0, 0,
                        latency, request.headers.get('user-agent'), diagnostic, False,
                        account_expected=backfill and gateway._account_expected_after_error(exc), protocol='video')
        return gateway._unavailable_response()


async def _close_video_source(source: object) -> None:
    # ASGI 断开时每次 await 都可能再次被取消。普通关闭错误不覆盖原来的回执或异常。
    with anyio.move_on_after(_VIDEO_CLOSE_TIMEOUT_SECONDS, shield=True) as cleanup:
        try:
            await source.aclose()
        except Exception as exc:  # noqa: BLE001
            logger.warning('关闭视频下载连接失败（%s）', type(exc).__name__)
    if cleanup.cancel_called:
        logger.warning('关闭视频下载连接超时')


async def _open_video_source(client: object, url: str, headers: dict, resources: AsyncExitStack):
    req = client.build_request('GET', url, headers=headers)
    resp = await client.send(req, stream=True)
    resources.push_async_callback(_close_video_source, resp)
    return resp


async def _query_video_task(client: object, upstream: dict, key: dict | None, ip: str,
                            ua: str | None, task_id: str, *, studio: bool = False) -> None:
    url = f'{upstream["base_url"]}/v1/videos/{quote(task_id, safe="")}'
    started = time.time()
    latency = int((time.time() - started) * 1000)
    try:
        async with AsyncExitStack() as resources:
            resp = await _open_video_source(client, url, gateway._upstream_headers(upstream), resources)
            payload, raw = await _read_video_receipt(resp, task_id)
            latency = int((time.time() - started) * 1000)
            if int(resp.status_code) >= 400:
                error = _error_text(payload, raw)
                if studio:
                    from . import studio
                    studio._note_studio_video_error(task_id, int(resp.status_code), latency, ip, ua, error)
                else:
                    assert key is not None
                    _note_video_error(key=key, ip=ip, ua=ua, task_id=task_id,
                                      status=int(resp.status_code), latency=latency, error=error)
                return
            if payload is None:
                raise ValueError('任务查询响应不是合法 JSON')
            if studio:
                from . import studio
                studio._observe_studio_video(ip=ip, ua=ua, payload=payload,
                                             status=int(resp.status_code), latency=latency,
                                             fallback_id=task_id,
                                             account=gateway._response_account(resp))
            else:
                assert key is not None
                _observe_video_payload(key=key, ip=ip, ua=ua, payload=payload,
                                       status=int(resp.status_code), latency=latency,
                                       fallback_id=task_id, account=gateway._response_account(resp))
    except _VideoTaskMismatch:
        # 对账留到下轮重试。下载前若明确拿到了其他任务的回执，也不能继续取成品。
        raise
    except _UpstreamPayloadTooLarge as exc:
        logger.warning('视频任务 %s 查询响应超限：%s', task_id, exc)
    except Exception as exc:  # noqa: BLE001
        logger.debug('视频任务 %s 对账查询失败：%s', task_id, gateway._upstream_diagnostic(exc, upstream))


async def _proxy_video_task(request: Request, task_id: str) -> Response:
    task_id, err = _safe_task_id(task_id)
    if err:
        return err
    assert task_id is not None
    key, ip, err = _authorize_video_read(request)
    if err:
        return err
    assert key is not None
    upstream, upstream_err = _video_task_upstream(key['id'], task_id)
    if upstream_err:
        return upstream_err
    slot_err = _acquire_media_slot(key['id'])
    if slot_err:
        return slot_err
    try:
        async with grouppool.upstream_client(
                upstream, upstreamtimeout.read_timeout_seconds(), connect=5) as client:
            async with client.stream('GET', f'{upstream["base_url"]}/v1/videos/{quote(task_id, safe="")}',
                                     headers=gateway._upstream_headers(upstream)) as resp:
                payload, raw = await _read_video_receipt(resp, task_id)
        if int(resp.status_code) >= 400:
            _note_video_error(key=key, ip=ip, ua=request.headers.get('user-agent'), task_id=task_id,
                              status=int(resp.status_code), latency=0, error=_error_text(payload, raw))
            return _error_response(resp, payload, raw)
        if payload is None:
            return gateway._oai_error('上游任务响应不是合法 JSON', 502, 'api_error', 'invalid_task_response')
        _observe_video_payload(key=key, ip=ip, ua=request.headers.get('user-agent'), payload=payload,
                               status=int(resp.status_code), latency=0, fallback_id=task_id,
                               account=gateway._response_account(resp))
        return _json_passthrough(resp, payload)
    except _VideoTaskMismatch as exc:
        return exc.response()
    except _UpstreamPayloadTooLarge as exc:
        return gateway._oai_error(str(exc), 502, 'api_error', 'upstream_response_too_large')
    except Exception as exc:  # noqa: BLE001
        diagnostic = gateway._upstream_diagnostic(exc, upstream)
        _note_video_error(key=key, ip=ip, ua=request.headers.get('user-agent'), task_id=task_id,
                          status=502, latency=0, error=diagnostic)
        return gateway._unavailable_response()
    finally:
        _media_slots.release(key['id'])


async def _preflight_video_task(client: object, upstream: dict, key: dict, ip: str,
                               ua: str | None, task_id: str) -> None:
    """下载前补查用量。明确的任务号冲突会中止下载，普通查询失败仍可取成品。"""
    await _query_video_task(client, upstream, key, ip, ua, task_id)


def _video_content_headers(resp: object, task_id: str, declared: int) -> dict[str, str] | None:
    mime = str(resp.headers.get('content-type') or '').split(';', 1)[0].strip().lower()
    if mime not in _VIDEO_MIME_TYPES:
        return None
    headers = _passthrough_headers(resp)
    for name in ('content-type', 'content-length', 'content-disposition', 'content-encoding'):
        headers.pop(name, None)
    headers['Content-Type'] = mime
    if declared > 0:
        headers['Content-Length'] = str(declared)
    # 上游文件名/URL 不可信；固定附件名并加 sandbox，杜绝同名 HTML 被执行。
    headers['Content-Disposition'] = 'attachment; filename="video.mp4"'
    headers['Content-Security-Policy'] = _SANDBOX_CSP
    return headers


class _VideoStreamingResponse(StreamingResponse):
    """从预检接手上游响应、客户端和并发槽。退出栈中的每个回调只执行一次。"""

    def __init__(self, content, *, resources: AsyncExitStack, **kwargs):
        super().__init__(self._stream(content), **kwargs)
        self._resources = resources.pop_all()

    async def _stream(self, content):
        async with self._resources:
            async for chunk in content:
                yield chunk

    async def __call__(self, scope, receive, send):
        # 发送响应头失败时生成器还没开始，发送正文失败时也可能停在 yield。
        async with self._resources:
            try:
                await super().__call__(scope, receive, send)
            finally:
                await self.body_iterator.aclose()


async def _watch_video_disconnect(request: Request, scope: anyio.CancelScope) -> None:
    # GET 下载没有待解析的请求体。返回 StreamingResponse 后由框架接管断开监听。
    while True:
        message = await request.receive()
        if message['type'] == 'http.disconnect':
            scope.cancel()
            return


async def _download_video_content(request: Request, task_id: str, upstream: dict, *,
                                  key_id: int | None,
                                  preflight: Callable[[object], Awaitable[bool]],
                                  note_error: Callable[[int, int, str | None], None],
                                  settle: Callable[[int], None]) -> Response:
    """公共接口和测试台共用下载生命周期，各自保留任务归属校验与结算。"""
    async with AsyncExitStack() as resources:
        slot_err = _acquire_media_slot(key_id)
        if slot_err:
            return slot_err
        resources.callback(_media_slots.release, key_id)
        started = time.time()
        # 预检和等待成品响应头时 Starlette 尚未开始监听断开，不能占着槽位等上游超时。
        async with anyio.create_task_group() as watcher:
            watcher.start_soon(_watch_video_disconnect, request, watcher.cancel_scope)
            try:
                headers = gateway._upstream_headers(upstream)
                headers['Accept-Encoding'] = 'identity'
                url = f'{upstream["base_url"]}/v1/videos/{quote(task_id, safe="")}/content'
                timeout = upstreamtimeout.read_timeout_seconds()
                client = (config.http_client(timeout, connect=5) if key_id is None
                          else grouppool.upstream_client(upstream, timeout, connect=5))
                resources.push_async_callback(_close_video_source, client)
                settled_before = await preflight(client)
                resp = await _open_video_source(client, url, headers, resources)
                status_code = int(resp.status_code)
                if status_code >= 400:
                    payload, raw = await _read_video_receipt(resp, task_id)
                    note_error(status_code, int((time.time() - started) * 1000), _error_text(payload, raw))
                    return _error_response(resp, payload, raw)
            except _VideoTaskMismatch as exc:
                return exc.response()
            except _UpstreamPayloadTooLarge:
                return gateway._oai_error('上游视频错误响应过大', 502, 'api_error', 'upstream_response_too_large')
            except Exception:  # noqa: BLE001
                return gateway._unavailable_response()
            finally:
                disconnected = watcher.cancel_scope.cancel_called
                watcher.cancel_scope.cancel()
        if disconnected:
            return Response(status_code=499)

        try:
            declared = int(resp.headers.get('content-length') or 0)
        except (TypeError, ValueError):
            declared = 0
        if VIDEO_CONTENT_MAX_BYTES and declared > VIDEO_CONTENT_MAX_BYTES:
            return gateway._oai_error(
                f'视频成品超过 {VIDEO_CONTENT_MAX_BYTES // 1024 // 1024} MB 转发上限',
                502, 'api_error', 'video_too_large',
            )
        response_headers = _video_content_headers(resp, task_id, declared)
        if response_headers is None:
            return gateway._oai_error('上游视频内容类型不受支持', 502, 'api_error', 'invalid_video_content')

        async def generator():
            streamed = 0
            async for chunk in resp.aiter_bytes():
                if await request.is_disconnected():
                    return
                # Content-Length 可能缺失或被伪报，真正的上限必须按实际转发字节计。
                streamed += len(chunk)
                if VIDEO_CONTENT_MAX_BYTES and streamed > VIDEO_CONTENT_MAX_BYTES:
                    error = f'视频成品实际字节超过 {VIDEO_CONTENT_MAX_BYTES // 1024 // 1024} MB 转发上限'
                    note_error(502, int((time.time() - started) * 1000), error)
                    if key_id is not None:
                        logger.warning('视频任务 %s 转发超限，已停止：%s', task_id, error)
                        db.record_video_task_error(key_id, task_id, error)
                    raise _VideoContentTooLarge(error)
                yield chunk
            # 只有完整转发完毕才能用成品下载补结算。断开、取消和中途异常均不会执行到这里。
            if status_code == 200 and not settled_before:
                settle(int((time.time() - started) * 1000))

        return _VideoStreamingResponse(generator(), resources=resources, status_code=status_code,
                                       headers=response_headers)


async def _proxy_video_content(request: Request, task_id: str) -> Response:
    task_id, err = _safe_task_id(task_id)
    if err:
        return err
    assert task_id is not None
    key, ip, err = _authorize_video_read(request)
    if err:
        return err
    assert key is not None
    upstream, upstream_err = _video_task_upstream(key['id'], task_id)
    if upstream_err:
        return upstream_err
    ua = request.headers.get('user-agent')

    async def preflight(client: object) -> bool:
        if not db.video_task_settled(key['id'], task_id):
            await _preflight_video_task(client, upstream, key, ip, ua, task_id)
            return db.video_task_settled(key['id'], task_id)
        return True

    def note_error(status: int, latency: int, error: str | None) -> None:
        _note_video_error(key=key, ip=ip, ua=ua, task_id=task_id,
                          status=status, latency=latency, error=error)

    def settle(latency: int) -> None:
        _settle_video(key=key, ip=ip, model='', mapped='', task_id=task_id,
                      task_status='completed', status=200, latency=latency, ua=ua, usage={})

    return await _download_video_content(request, task_id, upstream, key_id=key['id'],
                                         preflight=preflight, note_error=note_error, settle=settle)


@router.post('/v1/images/generations')
async def images_generations(request: Request) -> Response:
    return await _proxy_image(request, '/v1/images/generations')


@router.post('/v1/images/edits')
async def images_edits(request: Request) -> Response:
    return await _proxy_image(request, '/v1/images/edits')


@router.post('/v1/videos')
async def videos_create(request: Request) -> Response:
    return await _proxy_video_submit(request, '/v1/videos')


@router.post('/v1/videos/generations')
async def videos_generations(request: Request) -> Response:
    return await _proxy_video_submit(request, '/v1/videos/generations')


@router.post('/v1/videos/tasks')
async def videos_tasks(request: Request) -> Response:
    key, ip, err = _authorize_video_read(request)
    if err:
        return err
    assert key is not None
    slot_err = _acquire_media_slot(key['id'])
    if slot_err:
        return slot_err
    try:
        return await _videos_tasks_authorized(request, key, ip)
    finally:
        _media_slots.release(key['id'])


async def _videos_tasks_authorized(request: Request, key: dict, ip: str) -> Response:
    raw, err = await _read_body(request, VIDEO_TASK_MAX_BODY_BYTES,
                                'WB_GATEWAY_VIDEO_TASK_MAX_BODY_BYTES')
    if err:
        return err
    assert raw is not None
    body, err = _json_object(raw)
    if err:
        return err
    task_id = str(body.get('task_id') or body.get('id') or '').strip()
    task_id, err = _safe_task_id(task_id)
    if err:
        return err
    assert task_id is not None
    upstream, upstream_err = _video_task_upstream(key['id'], task_id)
    if upstream_err:
        return upstream_err
    # 统一兼容客户端传入的 id 别名，只把已核对归属的任务号交给上游。
    body.pop('id', None)
    body['task_id'] = task_id
    started = time.time()
    try:
        async with grouppool.upstream_client(
                upstream, upstreamtimeout.read_timeout_seconds(), connect=5) as client:
            async with client.stream('POST', f'{upstream["base_url"]}/v1/videos/tasks',
                                     json=body, headers=gateway._upstream_headers(upstream)) as resp:
                payload, raw = await _read_video_receipt(resp, task_id)
        latency = int((time.time() - started) * 1000)
        if int(resp.status_code) < 400:
            if payload is None:
                return gateway._oai_error('上游任务响应不是合法 JSON', 502, 'api_error', 'invalid_task_response')
            _observe_video_payload(key=key, ip=ip, ua=request.headers.get('user-agent'),
                                   payload=payload, status=int(resp.status_code), latency=latency,
                                   fallback_id=task_id, account=gateway._response_account(resp))
            return _json_passthrough(resp, payload)
        _note_video_error(key=key, ip=ip, ua=request.headers.get('user-agent'), task_id=task_id,
                          status=int(resp.status_code), latency=latency, error=_error_text(payload, raw))
        return _error_response(resp, payload, raw)
    except _VideoTaskMismatch as exc:
        return exc.response()
    except _UpstreamPayloadTooLarge as exc:
        return gateway._oai_error(str(exc), 502, 'api_error', 'upstream_response_too_large')
    except Exception as exc:  # noqa: BLE001
        diagnostic = gateway._upstream_diagnostic(exc, upstream)
        _note_video_error(key=key, ip=ip, ua=request.headers.get('user-agent'), task_id=task_id,
                          status=502, latency=int((time.time() - started) * 1000), error=diagnostic)
        return gateway._unavailable_response()


@router.get('/v1/videos/{task_id}/content')
async def videos_content(request: Request, task_id: str) -> Response:
    return await _proxy_video_content(request, task_id)


@router.get('/v1/videos/{task_id}')
async def videos_task(request: Request, task_id: str) -> Response:
    return await _proxy_video_task(request, task_id)


def _upstream_from_snapshot(upstream_id: object) -> dict | None:
    if upstream_id in (None, '', 0, '0'):
        return upstreamsvc.default_upstream()
    upstream = upstreamsvc.get_upstream(upstream_id)
    return upstream if upstream and upstream.get('enabled') else None


async def reconcile_video_tasks_once(*, now: int | None = None, limit: int = 25) -> int:
    """后台对账未结算任务；过期的占槽/任务直接终态，释放每 Key 配额。"""
    global _reconcile_running
    if _reconcile_running:
        return 0
    _reconcile_running = True
    handled = 0
    ts = int(time.time() if now is None else now)
    try:
        for row in db.due_video_tasks(now=ts, ttl=VIDEO_TASK_TTL_SECONDS, limit=limit):
            task_id = str(row.get('task_id') or '')
            key_id = row.get('key_id')
            if not task_id:
                if ts - int(row['ts']) >= VIDEO_SUBMIT_TTL_SECONDS:
                    db.release_video_reservation(str(row['id']), int(key_id),
                                                 error='视频提交回执超时，已释放占槽')
                    handled += 1
                continue
            age = ts - int(row['ts'])
            if age >= VIDEO_TASK_TTL_SECONDS:
                error = f'视频任务超过 {VIDEO_TASK_TTL_SECONDS}s 未结算，已按超时终态'
                if key_id is None:
                    db.settle_studio_video_log(
                        ts=ts, key_id=None, ip=row.get('ip') or '', model='', mapped_model='',
                        task_id=task_id, task_status='expired', status=504, latency_ms=0,
                        ua=row.get('ua'), error=error, prompt_tokens=0, completion_tokens=0,
                        credit=None, account=None, account_expected=0)
                else:
                    key_row = db.query_one('SELECT * FROM api_keys WHERE id = ?', (int(key_id),))
                    if key_row is not None:
                        _settle_video(key=keysvc._parse(key_row), ip=str(row.get('ip') or ''),
                                      model='', mapped='', task_id=task_id, task_status='expired',
                                      status=504, latency=0, ua=row.get('ua'), usage={}, error=error)
                    else:
                        db.settle_video_request_log(
                            key_id=int(key_id), ip=str(row.get('ip') or ''), model='', mapped_model='',
                            task_id=task_id, task_status='expired', status=504, latency_ms=0,
                            ua=row.get('ua'), error=error, prompt_tokens=0, completion_tokens=0,
                            credit=None, ts=ts)
                handled += 1
                continue
            if key_id is not None and not row.get('reservation_id'):
                # 升级前的 pending 日志没有上游快照，无法区分默认上游与旧版
                # 分组密钥；宁可等 TTL，也不能向错误账号池发查询。
                continue
            upstream = _upstream_from_snapshot(row.get('video_upstream_id'))
            if upstreamsvc.uses_local_group_pool(upstream):
                # 提交后分组配置变了。等管理员恢复原上游，原有 TTL 仍会释放占槽。
                continue
            if upstream is None:
                error = '视频任务绑定的上游已删除或停用，已终态释放占槽'
                if key_id is None:
                    db.settle_studio_video_log(
                        ts=ts, key_id=None, ip='', model='', mapped_model='', task_id=task_id,
                        task_status='failed', status=503, latency_ms=0, error=error,
                        prompt_tokens=0, completion_tokens=0, credit=None, account_expected=0)
                else:
                    key_row = db.query_one('SELECT * FROM api_keys WHERE id = ?', (int(key_id),))
                    if key_row is not None:
                        _settle_video(key=keysvc._parse(key_row), ip=str(row.get('ip') or ''),
                                      model='', mapped='', task_id=task_id, task_status='failed',
                                      status=503, latency=0, ua=row.get('ua'), usage={}, error=error)
                handled += 1
                continue
            key = None
            if key_id is not None:
                key_row = db.query_one('SELECT * FROM api_keys WHERE id = ?', (int(key_id),))
                if key_row is None:
                    continue  # 密钥已删除：不访问上游，等待 TTL 清理逻辑记录。
                key = keysvc._parse(key_row)
            try:
                async with grouppool.upstream_client(
                        upstream, upstreamtimeout.read_timeout_seconds(), connect=5) as client:
                    await _query_video_task(client, upstream, key, str(row.get('ip') or ''),
                                            row.get('ua'), task_id, studio=key_id is None)
                handled += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning('后台对账视频任务 %s 失败（下轮重试）: %s', task_id, exc)
        return handled
    finally:
        _reconcile_running = False


async def _reconcile_loop() -> None:
    while True:
        try:
            await reconcile_video_tasks_once()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 周期任务不能因单次异常退出
            logger.exception('视频任务后台对账异常')
        await asyncio.sleep(VIDEO_RECONCILE_SECONDS)


def start_scheduler() -> bool:
    global _reconciler_task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    if _reconciler_task is None or _reconciler_task.done():
        _reconciler_task = loop.create_task(_reconcile_loop())
    return True


def stop_scheduler() -> None:
    global _reconciler_task
    if _reconciler_task and not _reconciler_task.done():
        _reconciler_task.cancel()
    _reconciler_task = None
