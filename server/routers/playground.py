"""内置聊天测试台：用登录会话直接试调上游，无需先发一把 API 密钥。

为什么单独做一条通道、而不是让页面直接打 `/v1/chat/completions`：
网关那条路要求 `Bearer wbk_...`，而测试台的使用者还没建密钥（正是想先试一下）。
这里用管理端登录态鉴权，服务端注入上游 api_key 转发，因此**不经过**密钥/IP/配额
校验——它只用于调试，不是对外入口。

消耗的积分会随响应一起返回（上游末帧 `usage.credit`），界面在右下角实时显示。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from .. import config, security, upstreamsvc
from ..services import streamdecode, upstreamtimeout
from ..iputil import client_ip
from . import gateway

router = APIRouter(prefix='/api/playground', tags=['playground'])
logger = logging.getLogger(__name__)
_SSE_LINE_LIMIT = 8 * 1024 * 1024


class ChatIn(BaseModel):
    """测试台请求。messages 直接透传给上游，不做内容校验。"""
    model: str = Field(min_length=1, max_length=128)
    messages: list[dict] = Field(min_length=1, max_length=200)
    # 推理档位：off/minimal/low/medium/high/xhigh/max；空串表示不指定
    reasoning_effort: str = Field(default='', max_length=16)
    stream: bool = True
    temperature: float | None = None
    max_tokens: int | None = None
    # 版本：cn / global。**必须显式指定**——上游的裸模型名默认走国内版，
    # 测试台若只在界面上切了版本、请求却发裸名，会选到国内版账号池，
    # 出现「切到国际版却调用国内模型」的错配。这里据此给模型名加前缀。
    realm: str = Field(default='cn', max_length=16)


def _qualified_model(model: str, realm: str) -> str:
    """给模型名加版本前缀，让上游显式选域。

    上游请求侧语法是 `[realm:]model`（小写），前缀不传上游 body。
    已经有前缀的（用户手输）不重复添加；国内版不加前缀以兼容裸名默认行为。
    """
    m = (model or '').strip()
    if m.lower().startswith(('cn:', 'global:')):
        return m
    if realm == 'global':
        return f'global:{m}'
    return m


async def _close_upstream(client, resp=None) -> None:
    """断线也要归还连接。单个资源的清理异常不能中断另一项清理和记账。"""
    with gateway._shielded_cleanup():
        for resource in (resp, client):
            if resource is None or getattr(resource, 'is_closed', False) is True:
                continue
            try:
                await resource.aclose()
            except Exception as exc:  # noqa: BLE001
                logger.warning('测试台关闭上游连接失败（%s）', type(exc).__name__)


def _tokens(value: object) -> int:
    """上游异常用量字段不应让清理或日志写入失败。"""
    if isinstance(value, str) and len(value) <= 18 and value.isascii() and value.isdecimal():
        value = int(value)
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else 0


@router.post('/chat')
async def chat(body: ChatIn, request: Request, user: dict = Depends(security.require_admin)):
    """转发一次对话到上游。

    管理员限定：测试台会**真实消耗积分**，而默认部署里存在一个弱口令的 guest
    账号，放开给所有登录用户等于把额度暴露出去。
    """
    # 测试台没有下游密钥（管理员会话直连），固定走默认上游 —— 与从前一致。
    # 走 upstreamsvc 而不是直接读 config：默认上游的取值只有一处事实来源。
    upstream = upstreamsvc.default_upstream()
    ip = client_ip(request)
    started = time.time()
    realm = 'global' if str(body.realm).strip().lower() == 'global' else 'cn'
    model_sent = _qualified_model(body.model, realm)
    payload: dict = {
        'model': model_sent,
        'messages': body.messages,
        'stream': body.stream,
    }
    if body.reasoning_effort:
        payload['reasoning_effort'] = body.reasoning_effort
    if body.temperature is not None:
        payload['temperature'] = body.temperature
    if body.max_tokens is not None:
        payload['max_tokens'] = body.max_tokens
    if body.stream:
        # 让上游在末帧返回 usage（含 credit），界面据此显示本次消耗
        payload['stream_options'] = {'include_usage': True}

    def record(status: int, error: str | None, usage: dict | None = None,
               first_token: int | None = None, **account_fields) -> None:
        # 测试台无对外密钥，记录实际用量与上游终态。
        usage = usage or {}
        gateway._record(
            None, ip, model_sent, '', status,
            _tokens(usage.get('prompt_tokens')), _tokens(usage.get('completion_tokens')),
            int((time.time() - started) * 1000), request.headers.get('user-agent'),
            error, body.stream, usage=usage, first_token=first_token, **account_fields,
        )

    client = None
    try:
        headers = gateway._upstream_headers(upstream)
        url = f'{upstream["base_url"]}/v1/chat/completions'
        client = config.http_client(upstreamtimeout.read_timeout_seconds(), connect=5)
        req = client.build_request('POST', url, json=payload, headers=headers)
        resp = await client.send(req, stream=True)
    except asyncio.CancelledError:
        await _close_upstream(client)
        record(499, gateway.CLIENT_DISCONNECTED, account_expected=False)
        raise
    except Exception as exc:  # noqa: BLE001
        await _close_upstream(client)
        record(502, gateway._upstream_diagnostic(exc, upstream),
               account_expected=gateway._account_expected_after_error(exc))
        raise HTTPException(status_code=502, detail='上游不可用，请检查上游连接') from None

    if resp.status_code >= 400:
        # 共用网关的限量读取、脱敏和错误映射。该函数已负责关闭响应和客户端。
        try:
            failure = await gateway._read_http_failure(resp, client)
        except asyncio.CancelledError:
            record(resp.status_code, gateway.CLIENT_DISCONNECTED)
            raise
        except Exception:  # noqa: BLE001 - 读取或关闭异常不能泄露响应内容
            record(resp.status_code, '上游错误响应读取失败')
            raise HTTPException(status_code=resp.status_code, detail='上游错误响应读取失败') from None
        record(failure.status, failure.text, **gateway._account_fields(resp, failure))
        return failure.openai_response()

    content_type = resp.headers.get('content-type', 'text/event-stream')
    mime = content_type.partition(';')[0].strip().lower()
    if not body.stream or mime == 'application/json' or mime.endswith('+json'):
        # 即使请求流式，某些上游也会返回 HTTP 200 的 JSON 业务错误。
        try:
            raw = await resp.aread()
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError('invalid response')
            event = gateway._stream_event_error(parsed, resp.headers)
            if not event and (not isinstance(parsed.get('choices'), list) or parsed.get('error')):
                # 未知的错误封套可能包含请求头或调试字段，不能作为成功对话透传。
                raise ValueError('invalid chat completion')
        except asyncio.CancelledError:
            record(resp.status_code, gateway.CLIENT_DISCONNECTED)
            raise
        except Exception:  # noqa: BLE001
            record(502, '上游未返回有效的对话响应')
            raise HTTPException(status_code=502, detail='上游未返回有效的对话响应') from None
        finally:
            await _close_upstream(client, resp)
        if event:
            status, detail = gateway._stream_log_result(resp.status_code, None, event)
            record(status, detail)
            if event.get('type') in ('rate_limit_error', 'invalid_request_error'):
                return JSONResponse({'error': event}, status_code=status,
                                    headers=gateway._retry_after_header(event.get('retry_after')))
            return gateway._oai_error(event['message'][:320], status, 'api_error', event['code'])
        usage = parsed.get('usage') if isinstance(parsed.get('usage'), dict) else {}
        record(resp.status_code, None, usage=usage, **gateway._account_fields(resp))
        return Response(raw, media_type='application/json', status_code=resp.status_code)

    async def gen():
        """转发 SSE，并在收尾时记录日志与用量。

        测试台会**真实消耗积分**，若不记账，用户在「请求日志」与「用量」里
        查不到这部分开销，账目就对不上。这里复用网关的 `_record`：
        key_id 传 None（测试台没有对外密钥），日志页会显示成「—」，
        因此仍可区分「测试台调用」与「某个密钥的调用」。
        """
        usage: dict = {}
        pending = bytearray()
        decoder = streamdecode.decoder()
        events = streamdecode.SSEEvents(_SSE_LINE_LIMIT)
        forward = gateway._SSEForward()
        errors: list[dict] = []
        error_text: str | None = None
        first_token_ms: int | None = None
        disconnected = getattr(request, 'is_disconnected', None)

        def scan(chunk: bytes) -> None:
            """按字节限制未结束的单行，按完整行识别错误和用量。"""
            nonlocal first_token_ms, error_text
            offset = 0
            while offset < len(chunk):
                end = chunk.find(b'\n', offset)
                stop = len(chunk) if end < 0 else end
                if len(pending) + stop - offset > _SSE_LINE_LIMIT:
                    error_text = '上游响应异常：数据流单行超限'
                    pending.clear()
                    return
                pending.extend(chunk[offset:stop])
                if end < 0:
                    return
                pending.extend(b'\n')
                _, saw_content = gateway._scan_sse(decoder.decode(pending), usage, errors, resp.headers, events,
                                                   forward)
                if forward.rejection:
                    return
                pending.clear()
                if saw_content and first_token_ms is None:
                    first_token_ms = int((time.time() - started) * 1000)
                offset = end + 1

        try:
            async for chunk in resp.aiter_bytes():
                if disconnected and await disconnected():
                    error_text = gateway.CLIENT_DISCONNECTED
                    break
                if not error_text:
                    scan(chunk)
                if events.overflow:
                    error_text = '上游响应异常：数据流事件超限'
                    break
                for part in forward.release(chunk, final=bool(error_text)):
                    yield part
                if forward.rejection:
                    break
                if forward.size > _SSE_LINE_LIMIT:
                    error_text = '上游响应异常：数据流事件超限'
                    break
            else:
                if pending:
                    scan(b'\n')
                if not events.overflow:
                    for part in forward.release(final=True):
                        yield part
        except (asyncio.CancelledError, GeneratorExit):
            error_text = error_text or gateway.CLIENT_DISCONNECTED
            raise
        except Exception:  # noqa: BLE001 - 已开流，不把上游异常正文拼进流或日志
            error_text = '上游响应读取失败'
            raise RuntimeError(error_text) from None
        finally:
            await _close_upstream(client, resp)
            status, detail = gateway._stream_log_result(
                resp.status_code, error_text, errors[0] if errors else None,
                getattr(resp, 'wb_stream_error', ''))
            record(status, detail, usage=usage, first_token=first_token_ms, **gateway._account_fields(resp))

    return StreamingResponse(gen(), status_code=resp.status_code, media_type=content_type)


@router.get('/models')
async def playground_models(
    realm: str = 'cn',
    user: dict = Depends(security.current_user),
) -> dict:
    """测试台的模型下拉：复用模型目录，只保留聊天模型并带上推理档位。

    与「模型中心」同源，因此界面上的档位与实际模型能力一致，不会出现
    「选了一个该模型不支持的档位、被上游静默降级」的困惑。生图 / 视频模型
    使用独立媒体接口，不能放进聊天下拉。按版本取：国际版与国内版几乎不重叠。
    """
    from ..services import modelcatalog

    r = 'global' if str(realm).strip().lower() == 'global' else 'cn'
    data = await modelcatalog.catalog(r)
    return {
        'models': [
            {'id': m['id'], 'name': m.get('name') or m['id'],
             'efforts': m.get('efforts') or [], 'series': m.get('series') or ''}
            for m in (data.get('models') or [])
            if not m.get('generation_kind')
        ],
        'source': data.get('source'),
        'source_label': data.get('source_label'),
        'realm': r,
    }
