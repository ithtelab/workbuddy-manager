"""模型中心里的「生图台 / 生视频台」通道：管理员登录态直连上游的媒体端点，
外加一个可选的**提示词优化**步骤。

为什么单独开一条通道、而不是让页面直接打 `/v1/images/*`：
对外那条路要求 `Bearer wbk_...`，而这两个台的使用者正是「还没建密钥、想先试一下」
的管理员（与聊天测试台同一个理由）。这里用管理端登录态鉴权、服务端注入上游 api_key
转发，因此**不经过**密钥 / IP / 配额校验 —— 它只用于调试，不是对外入口。

两条必须守住的边界：
  · 媒体调用会**真实消耗积分**（一张图 0.27~5.71，一段 4 秒视频 57~103），所以
    全部端点都要 `require_admin`，并且和聊天测试台一样记账（`key_id = NULL`，日志页
    显示成「—」，可与某个密钥的调用区分）。
  · 视频是异步的：提交先落一条 pending 记录，查询 / 下载首次看到终态时才补 usage；
    结算走 `db.settle_studio_video_log` 的原子更新，重复轮询不会重复记账。

提示词优化是**可选**的一步：它用聊天模型把用户的原始描述改写成更出片的提示词，
改写结果回填到输入框，用户可以再手改，最后才拿去生成。优化本身也是一次真实调用，
同样记账。
"""
from __future__ import annotations

import json
import logging
import re
import time
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field, ValidationError

from .. import config, db, security, upstreamsvc
from ..iputil import client_ip
from ..services import upstreamtimeout
from . import gateway, media

logger = logging.getLogger('workbuddy.studio')
router = APIRouter(prefix='/api/studio', tags=['studio'])

# 优化指令按生成种类分开：出图与出片要补的细节不是一回事（一个补构图光线，
# 一个补镜头运动与节奏）。两条都要求「只输出改写后的提示词」，否则模型会寒暄两句
# 再给正文，那两句会被原样塞进生成请求里。
_OPTIMIZE_SYSTEM = {
    'image': (
        '你是一名提示词工程师。用户会给你一段用于「文生图」的原始描述，'
        '请你把它改写成更具体、更容易出好图的提示词。\n'
        '要求：\n'
        '1. 只输出改写后的提示词本身，不要解释、不要寒暄、不要加标题/序号/引号。\n'
        '2. 保留用户的原意与语言（中文就写中文），只补充画面主体、动作、构图、'
        '光线、色调、材质、镜头等可执行的细节。\n'
        '3. 不要添加与原意冲突的内容；不确定的不要编造具体人名、品牌或画面文字。\n'
        '4. 长度控制在 400 字以内。'
    ),
    'video': (
        '你是一名提示词工程师。用户会给你一段用于「视频生成」的原始描述，'
        '请你把它改写成更具体、更容易出好片的提示词。\n'
        '要求：\n'
        '1. 只输出改写后的提示词本身，不要解释、不要寒暄、不要加标题/序号/引号。\n'
        '2. 保留用户的原意与语言（中文就写中文），只补充主体、动作、景别、'
        '镜头运动、节奏与光线色调等可执行的细节。\n'
        '3. 不要添加与原意冲突的内容；不确定的不要编造具体人名、品牌或画面文字。\n'
        '4. 长度控制在 400 字以内。'
    ),
}

# 模型回执里常见的包裹物：代码块围栏、「提示词：」这类前缀、首尾引号。
_FENCE_RE = re.compile(r'^```[a-zA-Z]*\s*|\s*```$')
_LABEL_RE = re.compile(r'^\s*(?:优化后的?提示词|改写后的?提示词|提示词|prompt)\s*[:：]\s*', re.I)


class OptimizeIn(BaseModel):
    """提示词优化的请求体。"""
    prompt: str = Field(min_length=1, max_length=4000)
    kind: str = Field(default='image', max_length=16)
    model: str = Field(min_length=1, max_length=128)
    realm: str = Field(default='cn', max_length=16)


def _qualified_model(model: str, realm: str) -> str:
    """给模型名加版本前缀，让上游显式选域。

    上游请求侧语法是 `[realm:]model`（小写），前缀不传上游 body。已经有前缀的
    （用户手输）不重复添加；国内版不加前缀以兼容裸名默认行为。与聊天测试台同一份
    语义 —— 两处各写一遍必然漂移，而漂移的表现是「切到国际版却调用了国内模型」。
    """
    m = (model or '').strip()
    if m.lower().startswith(('cn:', 'global:')):
        return m
    if realm == 'global':
        return f'global:{m}'
    return m


def _clean_optimized(text: str) -> str:
    """剥掉模型回执里的包裹物，只留提示词正文。"""
    out = (text or '').strip()
    out = _FENCE_RE.sub('', out).strip()
    out = _LABEL_RE.sub('', out).strip()
    # 成对引号逐层剥：模型很爱把整段提示词包进「」或 “” 里再给出来。
    for left, right in (('「', '」'), ('“', '”'), ('"', '"'), ("'", "'"), ('《', '》')):
        if len(out) >= 2 and out[0] == left and out[-1] == right:
            out = out[1:-1].strip()
    return out


def _upstream() -> dict:
    """测试台固定走默认上游 —— 与聊天测试台一致。"""
    return upstreamsvc.default_upstream()


def _message_text(payload: object) -> str:
    """从 chat/completions 回执里取正文（兼容字符串与分段数组两种 content）。"""
    if not isinstance(payload, dict):
        return ''
    choices = payload.get('choices')
    if not isinstance(choices, list) or not choices:
        return ''
    first = choices[0] if isinstance(choices[0], dict) else {}
    message = first.get('message') if isinstance(first.get('message'), dict) else {}
    content = message.get('content')
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get('text'), str):
                parts.append(part['text'])
        return ''.join(parts)
    return ''


@router.post('/optimize-prompt')
async def optimize_prompt(request: Request,
                          user: dict = Depends(security.require_session_admin)) -> dict:
    """用聊天模型把原始描述改写成更出片的提示词。

    一次真实的 chat 调用（非流式），同样记账；返回的 `prompt` 由界面回填到输入框，
    用户可以再手改 —— 优化只是省事的一步，不接管最终送出去的内容。
    """
    security.require_cookie_write(request)
    security.require_json_content_type(request)
    raw, err = await media._read_body(request, media.VIDEO_TASK_MAX_BODY_BYTES,
                                      'WB_GATEWAY_VIDEO_TASK_MAX_BODY_BYTES')
    if err:
        return err
    assert raw is not None
    parsed, err = media._json_object(raw)
    if err:
        return err
    try:
        body = OptimizeIn.model_validate(parsed)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors(include_url=False)) from exc
    kind = 'video' if str(body.kind).strip().lower() == 'video' else 'image'
    realm = 'global' if str(body.realm).strip().lower() == 'global' else 'cn'
    model_sent = _qualified_model(body.model, realm)
    payload = {
        'model': model_sent,
        'stream': False,
        'messages': [
            {'role': 'system', 'content': _OPTIMIZE_SYSTEM[kind]},
            {'role': 'user', 'content': body.prompt.strip()},
        ],
    }
    upstream = _upstream()
    url = f'{upstream["base_url"]}/v1/chat/completions'
    headers = gateway._upstream_headers(upstream)
    ip = client_ip(request)
    ua = request.headers.get('user-agent')
    started = time.time()
    try:
        async with config.http_client(upstreamtimeout.read_timeout_seconds(), connect=5) as client:
            async with client.stream('POST', url, json=payload, headers=headers) as resp:
                parsed, response_raw = await media._read_response_payload(
                    resp, media.VIDEO_TASK_RESPONSE_MAX_BYTES)
    except Exception as exc:  # noqa: BLE001
        gateway._record(None, ip, model_sent, '', 502, 0, 0,
                        int((time.time() - started) * 1000), ua, str(exc), False)
        raise HTTPException(status_code=502, detail=f'上游不可用：{exc}') from exc

    latency = int((time.time() - started) * 1000)
    usage = parsed.get('usage') if isinstance(parsed, dict) and isinstance(parsed.get('usage'), dict) else {}
    error = None
    if resp.status_code >= 400:
        error = media._error_text(parsed, response_raw)
    gateway._record(None, ip, model_sent, '', resp.status_code,
                    int(usage.get('prompt_tokens') or 0),
                    int(usage.get('completion_tokens') or 0),
                    latency, ua, error, False, usage=usage)
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code,
                                    detail=error or f'上游返回 {resp.status_code}')
    if parsed is None:
        raise HTTPException(status_code=502, detail='上游提示词响应不是合法 JSON')
    optimized = _clean_optimized(_message_text(parsed))
    return {
        'prompt': optimized,
        'model': model_sent,
        'kind': kind,
        'credit': gateway._usage_credit(usage),
        'usage': usage,
    }


async def _studio_image(request: Request, edit: bool) -> Response:
    """生图 / 图生图：整体读入 JSON 后转发给上游对应端点。

    图生图走 JSON（`image` 传 data URL），不走 multipart —— 台里上传的参考图已经
    在浏览器里转成 data URL，转 multipart 只会多一层 boundary 处理与两条不同的
    上限口径。
    """
    security.require_cookie_write(request)
    security.require_json_content_type(request)
    slot_err = media._acquire_media_slot(None)
    if slot_err:
        return slot_err
    try:
        return await _studio_image_authorized(request, edit)
    finally:
        media._media_slots.release(None)


async def _studio_image_authorized(request: Request, edit: bool) -> Response:
    raw, err = await media._read_body(request, media.IMAGE_MAX_BODY_MB * 1024 * 1024,
                                      'WB_GATEWAY_IMAGE_MAX_BODY_MB')
    if err:
        return err
    assert raw is not None
    body, err = media._json_object(raw)
    if err:
        return err
    assert body is not None
    requested_model = str(body.get('model') or '').strip()
    realm = 'global' if str(body.get('realm') or '').strip().lower() == 'global' else 'cn'
    if requested_model:
        body['model'] = _qualified_model(requested_model, realm)
    body.pop('realm', None)

    upstream = _upstream()
    path = '/v1/images/edits' if edit else '/v1/images/generations'
    url = f'{upstream["base_url"]}{path}'
    headers = gateway._upstream_headers(upstream)
    ip = client_ip(request)
    ua = request.headers.get('user-agent')
    started = time.time()
    try:
        async with config.http_client(upstreamtimeout.read_timeout_seconds(), connect=5) as client:
            async with client.stream('POST', url, json=body, headers=headers) as resp:
                payload, response_raw = await media._read_response_payload(
                    resp, media.IMAGE_RESPONSE_MAX_BYTES)
        latency = int((time.time() - started) * 1000)
        usage, pt, ct, _credit = media._media_usage(
            payload.get('usage') if isinstance(payload, dict) else None)
        error = None if resp.status_code < 400 else media._error_text(payload, response_raw)
        gateway._record(None, ip, requested_model, '', resp.status_code, pt, ct, latency, ua,
                        error, False, usage=usage, account=gateway._response_account(resp),
                        protocol='image', count_usage=resp.status_code < 400)
        if resp.status_code >= 400:
            return media._error_response(resp, payload, response_raw)
        if payload is None:
            return gateway._oai_error('上游图片响应不是合法 JSON', 502, 'api_error', 'invalid_image_response')
        return media._json_passthrough(resp, payload)
    except media._UpstreamPayloadTooLarge as exc:
        return gateway._oai_error(str(exc), 502, 'api_error', 'upstream_response_too_large')
    except Exception as exc:  # noqa: BLE001
        gateway._record(None, ip, requested_model, '', 502, 0, 0,
                        int((time.time() - started) * 1000), ua, str(exc), False,
                        account_expected=gateway._account_expected_after_error(exc),
                        protocol='image')
        return gateway._oai_error(f'上游不可用: {exc}' + gateway._upstream_hint(upstream),
                                  502, 'api_error', 'upstream_unavailable')


def _observe_studio_video(*, ip: str, ua: str | None, payload: object, status: int,
                          latency: int, fallback_id: str = '', fallback_model: str = '',
                          account: str | None = None) -> None:
    """把查询回执落到测试台那条视频逻辑记录上；终态时原子结算。"""
    task_id, task_status, usage, model, error = media._task_info(payload, fallback_id)
    if not task_id:
        return
    model = model or fallback_model
    if media._completed(task_status) or media._failed(task_status):
        _, pt, ct, credit = media._media_usage(usage)
        try:
            db.settle_studio_video_log(
                ts=int(time.time()), key_id=None, ip=db._clean(ip, 64),
                model=db._clean(model, 128), mapped_model='', task_id=task_id,
                task_status=task_status, status=status, latency_ms=latency,
                ua=db._clean(ua, 512), error=db._clean(error, 500) if error else None,
                prompt_tokens=pt, completion_tokens=ct, credit=credit,
                account=db._clean(account, 64) if account else None,
                account_expected=1 if model else 0,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning('结算测试台视频任务失败（不影响响应）: %s', exc)
    elif task_status:
        try:
            db.update_studio_video_status(task_id, task_status)
        except Exception as exc:  # noqa: BLE001
            logger.warning('更新测试台视频任务状态失败（不影响响应）: %s', exc)


def _note_studio_video_error(task_id: str, status: int, latency: int,
                             ip: str, ua: str | None, error: str | None) -> None:
    try:
        if status == 404:
            db.settle_studio_video_log(
                ts=int(time.time()), key_id=None, ip=db._clean(ip, 64),
                model='', mapped_model='', task_id=task_id,
                task_status='failed', status=404, latency_ms=latency,
                ua=db._clean(ua, 512), error=db._clean(error, 500) if error else None,
                prompt_tokens=0, completion_tokens=0, credit=None,
                account=None, account_expected=0)
            return
        if db.update_studio_video_status(task_id, 'query_error', error=error):
            return
        gateway._record(None, ip, '', '', status, 0, 0, latency, ua, error, False,
                        protocol='video', task_id=task_id, task_status='query_error',
                        settled=False, account_expected=False)
    except Exception as exc:  # noqa: BLE001
        logger.warning('记录测试台视频错误失败（不影响响应）: %s', exc)


@router.post('/videos')
async def studio_video_submit(request: Request,
                              user: dict = Depends(security.require_session_admin)) -> Response:
    """提交视频任务。`wait` 默认 false：立刻拿 task_id，由界面轮询进度。"""
    security.require_cookie_write(request)
    security.require_json_content_type(request)
    slot_err = media._acquire_media_slot(None)
    if slot_err:
        return slot_err
    try:
        return await _studio_video_submit_authorized(request)
    finally:
        media._media_slots.release(None)


async def _studio_video_submit_authorized(request: Request) -> Response:
    raw, err = await media._read_body(request, media.VIDEO_MAX_BODY_MB * 1024 * 1024,
                                      'WB_GATEWAY_VIDEO_MAX_BODY_MB')
    if err:
        return err
    assert raw is not None
    body, err = media._json_object(raw)
    if err:
        return err
    assert body is not None
    requested_model = str(body.get('model') or '').strip()
    realm = 'global' if str(body.get('realm') or '').strip().lower() == 'global' else 'cn'
    if requested_model:
        body['model'] = _qualified_model(requested_model, realm)
    body.pop('realm', None)

    upstream = _upstream()
    url = f'{upstream["base_url"]}/v1/videos/generations'
    headers = gateway._upstream_headers(upstream)
    ip = client_ip(request)
    ua = request.headers.get('user-agent')
    started = time.time()
    try:
        async with config.http_client(media._video_read_timeout(body), connect=5) as client:
            async with client.stream('POST', url, json=body, headers=headers) as resp:
                payload, response_raw = await media._read_response_payload(
                    resp, media.VIDEO_TASK_RESPONSE_MAX_BYTES)
        latency = int((time.time() - started) * 1000)
        task_id, task_status, _usage, _model, task_error = media._task_info(payload)
        if not task_status:
            task_status = 'queued' if task_id else ''
        error = None if resp.status_code < 400 else media._error_text(payload, response_raw)
        gateway._record(None, ip, requested_model, '', resp.status_code, 0, 0, latency, ua,
                        error or task_error, False, account=gateway._response_account(resp),
                        protocol='video', task_id=task_id or None,
                        task_status=task_status or None, settled=not bool(task_id))
        if task_id and (media._completed(task_status) or media._failed(task_status)):
            _observe_studio_video(ip=ip, ua=ua, payload=payload, status=resp.status_code,
                                  latency=latency, fallback_id=task_id,
                                  fallback_model=requested_model,
                                  account=gateway._response_account(resp))
        if resp.status_code >= 400:
            return media._error_response(resp, payload, response_raw)
        if payload is None:
            return gateway._oai_error('上游视频回执不是合法 JSON', 502, 'api_error', 'invalid_task_response')
        return media._json_passthrough(resp, payload)
    except media._UpstreamPayloadTooLarge as exc:
        return gateway._oai_error(str(exc), 502, 'api_error', 'upstream_response_too_large')
    except Exception as exc:  # noqa: BLE001
        gateway._record(None, ip, requested_model, '', 502, 0, 0,
                        int((time.time() - started) * 1000), ua, str(exc), False,
                        account_expected=gateway._account_expected_after_error(exc),
                        protocol='video')
        return gateway._oai_error(f'上游不可用: {exc}' + gateway._upstream_hint(upstream),
                                  502, 'api_error', 'upstream_unavailable')


@router.get('/videos/{task_id}')
async def studio_video_task(task_id: str, request: Request,
                           user: dict = Depends(security.require_admin)) -> Response:
    """查询任务进度；首次看到终态时补 usage 并结算。"""
    task_id, err = media._safe_task_id(task_id)
    if err:
        return err
    assert task_id is not None
    upstream = _upstream()
    url = f'{upstream["base_url"]}/v1/videos/{quote(task_id, safe="")}'
    headers = gateway._upstream_headers(upstream)
    ip = client_ip(request)
    ua = request.headers.get('user-agent')
    slot_err = media._acquire_media_slot(None)
    if slot_err:
        return slot_err
    started = time.time()
    try:
        async with config.http_client(upstreamtimeout.read_timeout_seconds(), connect=5) as client:
            async with client.stream('GET', url, headers=headers) as resp:
                payload, response_raw = await media._read_response_payload(
                    resp, media.VIDEO_TASK_RESPONSE_MAX_BYTES)
        latency = int((time.time() - started) * 1000)
        if resp.status_code < 400:
            if payload is None:
                return gateway._oai_error('上游任务响应不是合法 JSON', 502, 'api_error', 'invalid_task_response')
            _observe_studio_video(ip=ip, ua=ua, payload=payload,
                                  status=resp.status_code, latency=latency,
                                  fallback_id=task_id,
                                  account=gateway._response_account(resp))
            return media._json_passthrough(resp, payload)
        _note_studio_video_error(task_id, resp.status_code, latency, ip, ua,
                                 media._error_text(payload, response_raw))
        return media._error_response(resp, payload, response_raw)
    except media._UpstreamPayloadTooLarge as exc:
        return gateway._oai_error(str(exc), 502, 'api_error', 'upstream_response_too_large')
    except Exception as exc:  # noqa: BLE001
        _note_studio_video_error(task_id, 502, int((time.time() - started) * 1000),
                                 ip, ua, str(exc))
        return gateway._oai_error(f'上游不可用: {exc}' + gateway._upstream_hint(upstream),
                                  502, 'api_error', 'upstream_unavailable')
    finally:
        media._media_slots.release(None)


@router.get('/videos/{task_id}/content')
async def studio_video_content(task_id: str, request: Request,
                               user: dict = Depends(security.require_admin)) -> Response:
    """把视频成品字节流式转给浏览器（兼容保留；生视频台已不再使用）。

    生视频台现在用任务回执里的签名直链播放与下载：浏览器直连成品所在的存储，
    成品的字节不经过面板转发（面板的出口流量要花钱，一个视频每次播放都要过一遍
    面板并不划算）。这个路由留给确实需要经过面板的场景；直链约 12 小时过期。
    """
    task_id, err = media._safe_task_id(task_id)
    if err:
        return err
    assert task_id is not None
    upstream = _upstream()
    url = f'{upstream["base_url"]}/v1/videos/{quote(task_id, safe="")}/content'
    headers = gateway._upstream_headers(upstream)
    headers['Accept-Encoding'] = 'identity'
    ip = client_ip(request)
    ua = request.headers.get('user-agent')
    slot_err = media._acquire_media_slot(None)
    if slot_err:
        return slot_err
    started = time.time()
    client = config.http_client(upstreamtimeout.read_timeout_seconds(), connect=5)
    resp = None
    try:
        settled_before = db.studio_video_log_settled(task_id)
        if not settled_before:
            # 与公共 content 路由一致：先查任务拿 completed/failed 与 usage，
            # 查询失败不阻断内容转发，成功下载仍可自愈补记 completed。
            await media._query_video_task(client, upstream, None, ip, ua, task_id, studio=True)
            settled_before = db.studio_video_log_settled(task_id)
        req = client.build_request('GET', url, headers=headers)
        resp = await client.send(req, stream=True)
    except Exception as exc:  # noqa: BLE001
        media._media_slots.release(None)
        await client.aclose()
        return gateway._oai_error(f'上游不可用: {exc}' + gateway._upstream_hint(upstream),
                                  502, 'api_error', 'upstream_unavailable')

    status_code = int(resp.status_code)
    try:
        declared = int(resp.headers.get('content-length') or 0)
    except (TypeError, ValueError):
        declared = 0
    if status_code >= 400:
        try:
            payload, response_raw = await media._read_response_payload(
                resp, media.VIDEO_TASK_RESPONSE_MAX_BYTES)
            _note_studio_video_error(task_id, status_code,
                                     int((time.time() - started) * 1000), ip, ua,
                                     media._error_text(payload, response_raw))
            response = media._error_response(resp, payload, response_raw)
        except media._UpstreamPayloadTooLarge:
            response = gateway._oai_error('上游视频错误响应过大', 502, 'api_error', 'upstream_response_too_large')
        finally:
            await resp.aclose()
            await client.aclose()
            media._media_slots.release(None)
        return response
    if declared > 0 and media.VIDEO_CONTENT_MAX_BYTES and declared > media.VIDEO_CONTENT_MAX_BYTES:
        await resp.aclose()
        await client.aclose()
        media._media_slots.release(None)
        return gateway._oai_error(
            f'视频成品超过 {media.VIDEO_CONTENT_MAX_BYTES // 1024 // 1024} MB 转发上限',
            502, 'api_error', 'video_too_large',
        )
    response_headers = media._video_content_headers(resp, task_id, declared)
    if response_headers is None:
        await resp.aclose()
        await client.aclose()
        media._media_slots.release(None)
        return gateway._oai_error('上游视频内容类型不受支持', 502, 'api_error', 'invalid_video_content')

    error_text: str | None = None

    async def generator():
        nonlocal error_text
        streamed = 0
        too_large = False
        clean_complete = False
        try:
            async for chunk in resp.aiter_bytes():
                if await request.is_disconnected():
                    error_text = 'client disconnected'
                    break
                if media.VIDEO_CONTENT_MAX_BYTES:
                    streamed += len(chunk)
                    if streamed > media.VIDEO_CONTENT_MAX_BYTES:
                        too_large = True
                        error_text = (
                            f'视频成品实际字节超过 '
                            f'{media.VIDEO_CONTENT_MAX_BYTES // 1024 // 1024} MB 转发上限'
                        )
                        _note_studio_video_error(task_id, 502,
                                                 int((time.time() - started) * 1000),
                                                 ip, ua, error_text)
                        raise media._VideoContentTooLarge(error_text)
                if status_code >= 400 and error_text is None:
                    error_text = chunk.decode('utf-8', errors='replace')[:500]
                yield chunk
            clean_complete = not too_large and error_text is None
        finally:
            await resp.aclose()
            await client.aclose()
            media._media_slots.release(None)
            if status_code == 200 and clean_complete and not settled_before:
                # 内容口只回字节、不回 usage；能取到字节至少说明任务已完成。
                try:
                    db.settle_studio_video_log(
                        ts=int(time.time()), key_id=None, ip=db._clean(ip, 64),
                        model='', mapped_model='', task_id=task_id,
                        task_status='completed', status=200,
                        latency_ms=int((time.time() - started) * 1000),
                        ua=db._clean(ua, 512), error=None,
                        prompt_tokens=0, completion_tokens=0, credit=None,
                        account=None, account_expected=0,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning('结算测试台视频下载失败（不影响响应）: %s', exc)

    return StreamingResponse(generator(), status_code=status_code, headers=response_headers)


@router.post('/images')
async def studio_images(request: Request,
                        user: dict = Depends(security.require_session_admin)) -> Response:
    return await _studio_image(request, edit=False)


@router.post('/images/edits')
async def studio_image_edits(request: Request,
                             user: dict = Depends(security.require_session_admin)) -> Response:
    return await _studio_image(request, edit=True)
