"""OpenAI Responses API 兼容层（`/v1/responses`）。

为什么需要
----------
上游只有 OpenAI **Chat Completions** 接口。一批客户端（Codex、DeepSeek
Harness 的 `openai-responses` 协议、部分 OpenAI 官方 SDK 用法）只发
**Responses** 协议——请求体是 `input` 而不是 `messages`、`instructions` 是顶层
字段、工具是扁平形状；响应体是 `output` 数组、流式是一串
`response.output_text.delta` 事件。两者不是"参数改名"级别的差别，所以只能在
本层做双向翻译。

本模块只做**协议翻译**，其余（密钥鉴权、版本隔离、IP 管控、配额、限流、
日志与用量记账）**一律复用 gateway 既有实现**——多一个协议不该走一套新逻辑。
响应体里的模型名回填**用户请求的名字**（不是映射后的上游名），否则客户端会
认为「我请求的模型被换掉了」。

关于流式事件的形状
------------------
事件名与字段**不是猜的**，是对着客户端的解析实现逐条对齐的
（`@earendil-works/pi-ai` 的 `api/openai-responses*.js`，DeepSeek Harness 走它）。
其中两条硬性要求：

  · 流**必须以 `response.completed` 之类的事件收尾**——该实现若没见到终止事件
    会直接抛 `stream ended before a terminal response event`，客户端看到的是
    「失败」而不是「空回答」；所以收尾事件不能省。
  · 文本增量与 `output_item.added` 的 `output_index` **必须一致**——解析器按
    `output_index` 建立并检索"槽位"，对不上时增量被**静默丢弃**（表现为
    「有回复但内容为空」，比报错更难查）。

上游报错时**不**中途插入 SSE 错误帧，而是直接回非流式错误体（见 `_failed`）：
状态码得以保留，客户端按正常 HTTP 错误处理——这与本网关
「错误状态码要能穿过客户端折叠层」的修正是同一件事（issue #18）。
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
import logging
import time
import uuid

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .. import config, keysvc, upstreamsvc
from ..services import grouppool, imagebudget, streamdecode, tap as tap_svc, upstreamerrors, upstreamtimeout
from . import gateway

logger = logging.getLogger('workbuddy.responses')

router = APIRouter(tags=['responses'])

# 单个请求最多翻译多少个 output item（文本/推理/工具各算一个）。设上限是因为
# 事件里的 index 由我们分配、与上游数组同长；上游给的畸形数据不该让我们无限
# 追加对象（正常一次回答只有几个 item）。
MAX_OUTPUT_ITEMS = 256


class ToolSearchArgumentsError(ValueError):
    """A client tool search must contain complete JSON object arguments."""


class CustomToolArgumentsError(ValueError):
    """Custom/freeform tool output cannot be executed through a function wrapper."""


class _InvalidOutput(ValueError):
    """上游以成功状态返回了不可用的 Chat 消息。只保留固定摘要。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class _InvalidToolChoice(ValueError):
    """A tool restriction could not be preserved on the Chat request."""


def _tool_inner(tool: dict) -> dict:
    inner = tool.get('function') if isinstance(tool.get('function'), dict) else tool
    return inner if isinstance(inner, dict) else {}


def _tool_name(tool: dict) -> str:
    name = _tool_inner(tool).get('name')
    return name if isinstance(name, str) else ''


def _sanitize_tool_name(name: str) -> str:
    cleaned = re.sub(r'[^A-Za-z0-9_-]+', '_', name).strip('_')
    return (cleaned[:64] or 'tool')


class _ToolBridge:
    """展开 namespace 子工具供 Chat 使用，并在回程还原 Responses 元数据。"""

    def __init__(self, tools: object, inputs: object = None):
        self.chat_tools: list[dict] = []
        self.custom_names: set[str] = set()
        self._forward: dict[str, str] = {}
        self._reverse: dict[str, tuple[str, str, str | None]] = {}
        self._taken: set[str] = set()
        self.search_names: set[str] = set()
        self.search_name = ''
        self._seen: set[tuple[str, ...]] = set()
        history = inputs if isinstance(inputs, list) else []
        declarations = [t for t in tools if isinstance(t, dict)
                        and t.get('type') == 'tool_search'] if isinstance(tools, list) else []
        if any(t.get('execution', 'server') != 'client' for t in declarations):
            raise ToolSearchArgumentsError('This gateway supports client-executed tool search only.')
        search_history = [i for i in history if isinstance(i, dict)
                          and i.get('type') in ('tool_search_call', 'tool_search_output')]
        if any(i.get('execution', 'client') != 'client' for i in search_history):
            raise ToolSearchArgumentsError('Hosted tool search history is not supported.')
        history_search = bool(search_history)
        self.discovery = bool(declarations or history_search)
        if isinstance(tools, list):
            self._walk(tools, ())
        for item in history:
            if isinstance(item, dict) and item.get('type') in ('tool_search_output', 'additional_tools'):
                loaded = item.get('tools')
                if isinstance(loaded, list):
                    self._walk(loaded, (), loaded=True)
        if self.discovery:
            self.search_name = self._unique('tool_search', 'codex_tool_search')
            self.search_names.add(self.search_name)
            spec = declarations[0] if declarations else {}
            self.chat_tools.append({'type': 'function', 'function': {
                'name': self.search_name,
                'description': spec.get('description') or 'Search for additional tools to load for the next model call. The client executes this search.',
                'parameters': spec.get('parameters') or {'type': 'object', 'properties': {
                    'query': {'type': 'string'}, 'limit': {'type': 'number'}}, 'required': ['query']},
            }})

    def _unique(self, preferred: str, fallback: str) -> str:
        base = _sanitize_tool_name(preferred) if preferred else _sanitize_tool_name(fallback)
        name, n = base, 2
        while name in self._taken:
            suffix = '_' + str(n)
            name = (base[:64 - len(suffix)] + suffix) if len(base) + len(suffix) > 64 else base + suffix
            n += 1
        self._taken.add(name)
        return name

    def _walk(self, tools: list, path: tuple[str, ...], *, loaded: bool = False) -> None:
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            kind = tool.get('type')
            if kind == 'tool_search':
                continue
            if self.discovery and tool.get('defer_loading') and not loaded:
                continue
            name = _tool_name(tool)
            if kind == 'namespace':
                children = tool.get('tools')
                if isinstance(children, list) and name:
                    self._walk(children, path + (name,), loaded=loaded)
                continue
            if not name:
                continue
            identity = path + (name,)
            if identity in self._seen:
                continue
            self._seen.add(identity)
            preferred = name if name not in self._taken else '__'.join(path + (name,))
            chat_name = self._unique(preferred, '__'.join(path + (name,)))
            self._forward.setdefault(name, chat_name)
            self._forward[chat_name] = chat_name
            if path:
                self._forward['.'.join(path + (name,))] = chat_name
                self._forward['__'.join(path + (name,))] = chat_name
            restored_kind = 'custom' if kind == 'custom' else 'function'
            namespace = '.'.join(path) if path else None
            self._reverse[chat_name] = (name, restored_kind, namespace)
            spec = {
                'type': 'function',
                'function': {
                    'name': chat_name,
                    'description': str(_tool_inner(tool).get('description') or ''),
                    'parameters': _tool_inner(tool).get('parameters')
                    or {'type': 'object', 'properties': {}},
                },
            }
            # Responses / Chat 的 function tool 都支持 strict；上游是否强制执行
            # 取决于它自己的实现，但网关不该把这个请求字段静默丢掉。
            strict = _tool_inner(tool).get('strict')
            if isinstance(strict, bool):
                spec['function']['strict'] = strict
            if restored_kind == 'custom':
                self.custom_names.add(chat_name)
                spec['function']['description'] += (
                    '\nPass the complete raw text for this custom tool in the input string. '
                    'Do not encode it as function arguments inside that string. '
                    'Any custom grammar is not enforced by this Chat Completions bridge.'
                )
                spec['function']['parameters'] = {
                    'type': 'object',
                    'properties': {
                        'input': {
                            'type': 'string',
                            'description': 'Complete raw custom tool input.',
                        },
                    },
                    'required': ['input'],
                    'additionalProperties': False,
                }
                fmt = tool.get('format')
                if (
                    isinstance(fmt, dict)
                    and fmt.get('type') == 'grammar'
                    and isinstance(fmt.get('definition'), str)
                ):
                    spec['function']['description'] += (
                        '\nRequested grammar (guidance only):\n' + fmt['definition']
                    )
            self.chat_tools.append(spec)

    def outbound_name(self, name: object, namespace: object = None) -> str:
        value = name if isinstance(name, str) else ''
        if isinstance(namespace, str) and namespace:
            qualified = f'{namespace}.{value}'
            if qualified in self._forward:
                return self._forward[qualified]
        return self._forward.get(value, value)

    def restore(self, name: object) -> tuple[str, str, str | None]:
        value = name if isinstance(name, str) else ''
        return self._reverse.get(
            value,
            (value, 'custom' if value in self.custom_names else 'function', None),
        )

    def authorize_search(self, choice: object) -> None:
        allowed = choice not in ('none',)
        if isinstance(choice, dict):
            allowed = choice.get('type') == 'tool_search' or (
                choice.get('type') == 'allowed_tools' and any(
                    isinstance(t, dict) and t.get('type') == 'tool_search'
                    for t in choice.get('tools', [])
                )
            )
        self.search_names = {self.search_name} if allowed and self.search_name else set()


def _custom_tool_names(body: dict) -> set[str]:
    return _ToolBridge(body.get('tools')).custom_names


def _parse_arguments(raw: str):
    """所有工具统一拒绝重复键与非 JSON 数值，避免客户端执行歧义参数。"""
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate key')
            result[key] = value
        return result

    def reject_constant(value):
        raise ValueError('invalid JSON constant')

    return json.loads(raw, object_pairs_hook=unique_object, parse_constant=reject_constant)


def _custom_input(raw: object) -> str:
    """严格解析自定义工具的临时 Chat 包装，禁止把异常包装当成普通函数执行。"""
    try:
        value = _parse_arguments(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError, RecursionError):
        raise CustomToolArgumentsError(
            'Custom tool arguments must be a JSON object containing only string input.') from None
    if not isinstance(value, dict) or set(value) != {'input'} or not isinstance(value['input'], str):
        raise CustomToolArgumentsError(
            'Custom tool arguments must be a JSON object containing only string input.')
    return value['input']


def _as_int(value: object) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _event(name: str, payload: dict) -> bytes:
    """Responses 的 SSE 帧：`event:` 行 + 单行 data + 空行结尾。

    与 Chat Completions 的裸 `data:` 不同，这里**必须**带 `event:` 行——解析器
    按 `event:` 分派；只给 data 会让它拿不到类型而直接跳过。
    """
    return f'event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n'.encode()


def _failed(message: str, status: int, err_type: str = 'api_error',
            code: str | None = None, hint: str | None = None) -> JSONResponse:
    """错误回非流式 JSON（带状态码），而不是 SSE 错误帧。

    流一旦以 200 开始，状态码就固定了——错误只能裹在事件里，客户端会把它当作
    「流正常结束」。所以错误一律在**开流之前**用真实状态码回掉。

    `hint` 透传上游的 `error.gateway_hint`（并列的可执行建议；为空时不写字段）。
    """
    return gateway._oai_error(message, status, err_type, code, hint)


def _http_error_response(failure: gateway._UpstreamFailure) -> JSONResponse:
    """开流前收到 HTTP 错误，保留模型缺失语义、上游建议和重试时间。"""
    if failure.missing_model or failure.structured_error:
        return failure.openai_response()
    response = _failed(_upstream_error_text(failure.body, fallback=failure.text[:500]),
                       failure.status, hint=gateway._error_hint(failure.body))
    response.headers.update(failure.headers)
    return response


def _upstream_error_text(data: object, resp: object = None,
                         *, fallback: str = '') -> str:
    """从上游错误体里取出人可读的原因（拿不到就退回原文/默认文案）。

    顺序是「越具体越优先」：OpenAI 形状的 error.message → 顶层 message →
    整段 JSON 摘要 → 未解析的响应原文 → 兜底文案。
    """
    if isinstance(data, dict) and data:
        err = data.get('error')
        if isinstance(err, dict):
            msg = err.get('message')
            if isinstance(msg, str) and msg.strip():
                return msg
        elif isinstance(err, str) and err.strip():
            return err
        msg = data.get('message')
        if isinstance(msg, str) and msg.strip():
            return msg
        return str(data)[:300]
    if isinstance(fallback, str) and fallback.strip():
        return fallback
    text = getattr(resp, 'text', '') if resp is not None else ''
    if isinstance(text, str) and text.strip():
        return text[:300]
    return '上游返回错误'


# ── 请求：Responses → Chat Completions ───────────────────────

def _text_of_parts(content: object) -> tuple[str, list[dict]]:
    """拆出 input 里的文本与图片，返回 (文本, OpenAI 内容块列表)。

    两种内容的走向不同：文本可以压平成字符串（上游对字符串最宽容），但只要
    出现图片就必须保留块数组结构，否则图片会丢。
    """
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        return '', []
    texts: list[str] = []
    blocks: list[dict] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        kind = str(part.get('type') or '')
        if kind in ('input_text', 'output_text', 'text', 'summary_text'):
            text = part.get('text')
            if isinstance(text, str) and text:
                texts.append(text)
                blocks.append({'type': 'text', 'text': text})
        elif kind == 'encrypted_content':
            text = part.get('encrypted_content')
            if isinstance(text, str) and text:
                if text.startswith('gAAAAA'):
                    # 本层无法解密 Fernet 风格载荷；不把密文放进提示词或日志。
                    logger.warning(
                        '忽略无法解密的 encrypted_content 输入块'
                    )
                    continue
                # 部分客户端把明文任务放进这个字段，按普通文本保留，不能静默丢弃。
                texts.append(text)
                blocks.append({'type': 'text', 'text': text})
        elif kind in ('input_image', 'image_url'):
            image = gateway._image_part_to_openai(part)
            if image is not None:
                blocks.append(image)
    return '\n'.join(texts), blocks


# ── 推理内容的「凭据」编码 ────────────────────────────────
#
# 为什么要它：DeepSeek 在思考模式下要求客户端把上一轮的推理内容原样带回
# （不带就报 11155 `reasoning_content_missing`）。两套协议里，客户端回传的推理
# 块按规范应当带凭据：
#
#   · Responses：`store:false` 时带 `encrypted_content` 的 reasoning 项
#     （OpenAI 官方用它做无状态加密推理）；
#   · Anthropic：带 `signature` 的 `thinking` 块。
#
# 没有凭据时**不同客户端行为不同**（这点被 issue #37 的抓包纠正过，别想当然）：
# 实测 Codex 在 `encrypted_content` 为 null 时**并不会丢弃**整项，它靠 `summary`
# 里的明文照样把推理带了回来。所以凭据不是「唯一的回传载体」，而是「规范要求的
# 载体」——给上它更稳（客户端换版本、或多轮里 summary 被截断时仍能还原完整原文）。
#
# 这段历史值得记住：v1.0.51 只修了输入侧，v1.0.53 补了凭据，两次都以为修好了
# 却不生效——因为断言写的都是我们自己输出的东西。教训是**断言要盯着需要的行为**，
# 而不是自己的输出形状。
#
# 面板不需要真加密：这两个字段在协议里的语义就是「客户端原样搬来搬去的不透明
# 串」，我们做**可逆编码**即可（base64 包装明文）。用可逆而不是真加密还有个
# 好处：客户端把它们回传回来时，我们能直接还原出推理原文去满足腾讯的校验。
_CRED_PREFIX = 'wbm1:'


def _encode_credential(text: str) -> str:
    """把推理原文编码成可回传的凭据串。"""
    return _CRED_PREFIX + base64.urlsafe_b64encode(text.encode('utf-8')).decode('ascii')


def _decode_credential(raw: object) -> str | None:
    """解回推理原文；不是本面板编出来的（前缀不符 / 解码失败）返回 None。

    不能对任意串盲解：客户端可能回传**真·OpenAI** 的加密串（我们从没生成过），
    那种解不开也不该报错，交给调用方回落其它来源。
    """
    if not isinstance(raw, str) or not raw.startswith(_CRED_PREFIX):
        return None
    try:
        return base64.urlsafe_b64decode(raw[len(_CRED_PREFIX):].encode('ascii')).decode('utf-8')
    except Exception:  # noqa: BLE001
        return None


def attach_reasoning(msg: dict, text: str) -> None:
    """把推理文本挂到 assistant 消息上，**两个字段名都写**（`reasoning` + `reasoning_content`）。

    来历（社区报告，issue #37）：报告称腾讯**请求侧**校验读的是 `reasoning`
    而不是 `reasoning_content`，并给出 8 组对照实验——同一份出站 body 原样
    503（`11155`），仅补 `reasoning` 就 200。

    **我自己没能复现那份矩阵**（2026-09-18，真实账号直连腾讯、7 种构造全部
    200，含报告里说必然 503 的基线；带 tools、带 thinking=enabled+high、
    带会话连续性头、9 消息 3 assistant 回合的形态都试过）。所以「腾讯校验
    `reasoning`」这一点**尚无本仓的实测支持**，保留两个字段是**对冲**而非确证：

      · 多写一个上游不认的字段无害（未知字段被忽略）——代价为零；
      · 万一报告描述的形态在别的模型/部署上成立，我们已经被覆盖。

    已知为真、可依赖的两点（读上游源码得到，与本仓实验一致）：
      · `reasoning_content` 确实是**响应侧**的字段名（腾讯 SSE 回放推理用它）；
      · 上游的兜底 `backfillReasoningContent` **读 `reasoning`** 并把它复制到
        `reasoning_content`，且见到 `reasoning_content` 已存在就跳过。

    最后一点值得留意：正因为上游见到 `reasoning_content` 就跳过，**我们挂了
    这个字段反而会让上游那道兜底不生效**。这也是「两个都写」更稳的另一个理由
    ——万一字段名真有讲究，我们不依赖上游兜底也能过。

    ## 空文本要补一个空格（不是挂空串）

    校验是 `len(reasoning) > 0` 且**不做 trim**：空白串过闸、空串不过。
    所以没有真实推理文本时补一个空格 `" "`，而不是空串或干脆不挂。

    这条判据来自上游（2026-09-19 commit 5657229，采纳社区 issue #37 的判定表
    并复验）：它对每条 assistant 都保证 `reasoning` 非空，无内容时同样补空格，
    理由是「该字段是透传校验位、不是内容消费位」，且官方客户端有同类占位先例
    （Moonshot 的 `"-"`）。官方的理由是它是**校验位**而非内容位，所以占位不会
    污染模型上下文。

    **注意区分两种「空」**：
      · 客户端**回了真实推理**（哪怕只有几个字节）→ 用原文，别动；
      · 客户端回的推理项里确实取不到任何内容 → 补空格占位。
    第二种是畸形输入（正常客户端不会把空的 reasoning item 发回来），
    补占位是为了不让整轮请求因为这个字段被拒。
    """
    # 空 → 单个空格：上游校验 len>0 且不 trim，空串过不了、空白串能过。
    value = text if text else ' '
    msg['reasoning'] = value
    msg['reasoning_content'] = value


def _reasoning_text(item: dict) -> str:
    """从 reasoning item 里取出推理文本，用于回填 assistant 消息的推理字段。

    来源按可靠性排序：
      · `encrypted_content` —— 我们发出去、客户端原样带回的凭据，**优先**用它：
        它是唯一能还原出**完整**推理原文的载体（`summary` 可能被客户端截断）；
      · `summary` —— Responses 规范形态，`[{type:'summary_text', text:…}]`；
      · `content` —— 部分客户端把正文放这里，同样是 parts 数组；
      · `reasoning_content` / `reasoning` —— 已经是扁平字符串的形态。

    取不到文本时返回空串（而不是 None）：调用方据此仍会挂上字段（见
    `attach_reasoning` 对空串的说明），返回 None 会让调用方跳过回填。
    """
    decoded = _decode_credential(item.get('encrypted_content'))
    if decoded:
        return decoded
    for key in ('summary', 'content'):
        text, _ = _text_of_parts(item.get(key))
        if text:
            return text
    for key in ('reasoning_content', 'reasoning'):
        raw = item.get(key)
        if isinstance(raw, str) and raw:
            return raw
    return ''


def _convert_tools(tools: object, bridge: _ToolBridge | None = None) -> list[dict] | None:
    """Responses 的扁平工具定义 → Chat Completions 的嵌套形状。"""
    mapped = (bridge or _ToolBridge(tools)).chat_tools
    return mapped or None


def _convert_tool_choice(choice: object, bridge: _ToolBridge | None = None) -> object:
    if choice is None:
        return None
    if isinstance(choice, str) and choice.strip():
        return choice.strip()
    if not isinstance(choice, dict):
        raise _InvalidToolChoice('无效的 tool_choice')
    kind = choice.get('type')
    if kind in ('auto', 'none', 'required', 'any'):
        return 'required' if kind == 'any' else kind
    if kind == 'tool_search' and bridge and bridge.search_name:
        return {'type': 'function', 'function': {'name': bridge.search_name}}
    if kind not in ('function', 'custom', 'tool', None):
        raise _InvalidToolChoice('不支持的 tool_choice 类型')
    name = choice.get('name')
    for key in ('function', 'custom'):
        if key in choice:
            spec = choice[key]
            inner = spec.get('name') if isinstance(spec, dict) else None
            if not inner or (name is not None and name != inner):
                raise _InvalidToolChoice('tool_choice 工具名称冲突或缺失')
            name = inner
    if not isinstance(name, str) or not name.strip():
        raise _InvalidToolChoice('tool_choice 缺少有效的工具名称')
    namespace = choice.get('namespace')
    mapped = bridge.outbound_name(name, namespace) if bridge else name
    if namespace not in (None, '') and (not isinstance(namespace, str)
                                       or not bridge or bridge.restore(mapped)[2] != namespace):
        # 历史消息可回退到同名工具，但显式指定目录时不能选到其他命名空间。
        raise _InvalidToolChoice('tool_choice 指定的命名空间与工具不匹配')
    if mapped.strip().lower() in ('auto', 'none', 'required'):
        raise _InvalidToolChoice('tool_choice 工具名称与选择模式冲突')
    return {'type': 'function', 'function': {'name': mapped}}


def _response_tool_options(body: dict, bridge: _ToolBridge) -> tuple[list[dict] | None, object]:
    choice = body.get('tool_choice')
    tools = _convert_tools(body.get('tools'), bridge)
    if isinstance(choice, dict) and type(choice.get('disable_parallel_tool_use', False)) is not bool:
        raise _InvalidToolChoice('disable_parallel_tool_use 必须是布尔值')
    if not isinstance(choice, dict) or choice.get('type') != 'allowed_tools':
        converted = _convert_tool_choice(choice, bridge)
        bridge.authorize_search(choice if isinstance(converted, dict) else converted)
        return tools, converted
    if 'allowed_tools' in choice and ('mode' in choice or 'tools' in choice):
        raise _InvalidToolChoice('allowed_tools 请只提供一套限制')
    spec = choice.get('allowed_tools', choice)
    if not isinstance(spec, dict):
        raise _InvalidToolChoice('allowed_tools 必须是对象')
    mode = spec.get('mode', 'auto')
    if mode == 'none':
        bridge.authorize_search('none')
        return None, 'none'
    if mode not in ('auto', 'required'):
        raise _InvalidToolChoice('无效的 allowed_tools.mode')
    items = spec.get('tools')
    if not isinstance(items, list) or not items:
        raise _InvalidToolChoice('allowed_tools 必须列出本次可用的工具')
    allowed = set()
    for item in items:
        converted = _convert_tool_choice(item, bridge)
        if not isinstance(converted, dict):
            raise _InvalidToolChoice('allowed_tools 需要具体的工具名称')
        allowed.add(converted['function']['name'])
    tools = [t for t in tools or [] if t['function']['name'] in allowed]
    if len(tools) != len(allowed):
        raise _InvalidToolChoice('allowed_tools 引用了未声明的工具')
    bridge.authorize_search({'type': 'allowed_tools', 'tools': items})
    return tools, mode


def _structured_output_instruction(body: dict) -> str:
    """把 Responses 的 `text.format` 转成模型可执行的 JSON 约束。

    上游 Chat Completions 不消费 Responses 的 `text` 对象；只在网关侧丢掉它，
    模型就会按自然语言回答（Codex guardian 的 JSON 校验因此恒失败，issue #258）。
    这里把 json_schema / json_object 写成一条 system 指令，至少让模型知道必须返回
    合法 JSON。`text.format.type == "text"`（默认）不产生任何改写。
    """
    text = body.get('text')
    if not isinstance(text, dict):
        return ''
    fmt = text.get('format')
    if not isinstance(fmt, dict):
        return ''
    kind = str(fmt.get('type') or '').strip().lower()
    if kind == 'json_object':
        return ('You must respond with a single valid JSON object. '
                'Do not wrap it in markdown fences or add any text outside the JSON object.')
    if kind != 'json_schema':
        return ''
    schema = fmt.get('schema')
    if schema is None:
        return ''
    try:
        schema_text = json.dumps(schema, ensure_ascii=False, separators=(',', ':'))
    except (TypeError, ValueError):
        return ''
    name = str(fmt.get('name') or '').strip()
    label = f' named {name!r}' if name else ''
    return (f'You must respond with a single valid JSON object{label} that conforms '
            f'exactly to this JSON Schema:\n{schema_text}\n'
            'Do not wrap it in markdown fences or add any text outside the JSON object.')


def _inject_structured_output(messages: list[dict], body: dict) -> None:
    """把 JSON 约束接到第一条 system/developer 消息上；没有就新建一条。"""
    instruction = _structured_output_instruction(body)
    if not instruction:
        return
    if (messages and messages[0].get('role') in ('system', 'developer')
            and isinstance(messages[0].get('content'), str)):
        messages[0]['content'] = messages[0]['content'].rstrip() + '\n\n' + instruction
    else:
        messages.insert(0, {'role': 'system', 'content': instruction})


def to_chat_request(body: dict, custom_tool_names: set[str] | None = None,
                    bridge: _ToolBridge | None = None) -> dict:
    """Responses 请求体 → Chat Completions 请求体。"""
    bridge = bridge or _ToolBridge(body.get('tools'), body.get('input'))
    tools, choice = _response_tool_options(body, bridge)
    custom_tool_names = custom_tool_names if custom_tool_names is not None else bridge.custom_names
    # `stream` 必须**转告上游**：上游靠这个字段决定是回 SSE 还是回一次性 JSON。
    # 漏掉它会得到一个"看起来很成功"的结果——网关按流式解析，上游却回了 JSON，
    # 于是一个 data 帧都解析不出来，客户端只收到 response.created + completed 的
    # 空回答（不报错、不重试）。本项含在 E2E 里专门守着。
    out: dict = {'model': body.get('model'), 'stream': bool(body.get('stream'))}

    messages: list[dict] = []

    # instructions 是 Responses 里承载 system 的字段（不在 input 里）
    instructions = body.get('instructions')
    if isinstance(instructions, str) and instructions.strip():
        messages.append({'role': 'system', 'content': instructions})
    elif isinstance(instructions, list):
        text, _ = _text_of_parts(instructions)
        if text:
            messages.append({'role': 'system', 'content': text})

    raw_input = body.get('input')
    if isinstance(raw_input, str):
        if raw_input.strip():
            messages.append({'role': 'user', 'content': raw_input})
    elif isinstance(raw_input, list):
        # 连续的 function_call 要合并进**同一条** assistant 消息：OpenAI 要求
        # 一次 assistant 回合里的多个工具调用同属一条消息，拆成多条会让上游
        # 在「上一个工具结果还没回」的校验上直接 400。
        pending_calls: list[dict] = []
        # 当前一组连续工具结果里提升出来的图片，攒到组结束再合并成一条 user
        # 消息（见 flush_tool_group）：多条 tool 结果之间插 user 消息会
        # 破坏上游的成组配对校验（400 / 11148）；组内夹带的 system/developer
        # 通知同理，也要延后到整组 tool 结果之后。
        pending_tool_images: list[dict] = []
        # 组内夹带的 system/developer 通知（例如客户端插入的
        # `<image_resize_notice>`）：同样必须等本组 tool 结果全部排完再落。
        # 否则它会插在两条 tool 结果之间，上游照样报 11148
        # （线上实证：tool → user(图) → system(通知) → tool → user 全被拒）。
        pending_tool_notices: list[dict] = []
        # 是否处于「已发 assistant.tool_calls、tool 结果还没排完」的窗口。
        tool_group_open = False
        # 待挂到下一条 assistant 消息上的推理文本（见下面 `kind == 'reasoning'`）。
        # 用 None 表示「没见到 reasoning item」，空串表示「见到了但没文本」——
        # 两者必须区分：上游的触发条件是**字段存在**，空串一样能触发它的回填。
        #
        # **累积**而不是覆盖：客户端可能把一段推理拆成多个 reasoning item 下发，
        # 只留最后一个会把前文丢掉（自审发现的边界）。
        pending_reasoning: str | None = None

        # 已发出、尚未被结果消费的 tool_call id。
        # 客户端可能只下发 function_call_output 而没有对应的 function_call
        # （Codex 的 agent 创建会话就是这种形状），原样写成 role=tool 会让
        # 上游以 11148 tool_call_mismatch 拒绝整段历史。
        open_call_ids: list[str] = []

        def take_reasoning() -> str | None:
            """取走累积的推理文本并把状态清空。"""
            nonlocal pending_reasoning
            if pending_reasoning is None:
                return None
            value, pending_reasoning = pending_reasoning, None
            return value

        def flush_calls() -> None:
            nonlocal tool_group_open
            if pending_calls:
                # Responses represents one assistant turn as separate reasoning,
                # message and call items. Chat must preserve that single turn:
                # splitting its text and calls creates a synthetic assistant
                # message and leaves the real reasoning off the tool-call turn.
                reuse_previous = bool(
                    messages
                    and messages[-1].get('role') == 'assistant'
                    and not messages[-1].get('tool_calls')
                )
                if reuse_previous:
                    msg = messages[-1]
                    msg['tool_calls'] = list(pending_calls)
                else:
                    msg = {
                        'role': 'assistant',
                        'content': None,
                        'tool_calls': list(pending_calls),
                    }
                # 工具调用回合也可能带推理（模型先思考再调工具），一并保留，
                # 否则这类多轮同样会因缺痕迹被腾讯拒。
                pending = take_reasoning()
                if pending is not None:
                    existing = msg.get('reasoning') or msg.get('reasoning_content')
                    if isinstance(existing, str) and existing.strip():
                        if not pending.strip():
                            pending = existing
                        elif existing != pending:
                            pending = existing + '\n' + pending
                    attach_reasoning(msg, pending)
                if not reuse_previous:
                    messages.append(msg)
                tool_group_open = True
                open_call_ids.extend(
                    str(call.get('id') or '') for call in pending_calls if call.get('id')
                )
                pending_calls.clear()

        def flush_tool_group() -> None:
            """一组工具结果收尾：图片合并成一条 user，夹带通知排在其后。

            为什么不是每个 tool 后面紧跟自己的图片：上游对历史做
            「assistant.tool_calls 后必须**成组连续**跟着 tool 结果」的配对
            校验。user 消息插在两条 tool 结果中间（tool→user→tool→user）
            会直接 400 `11148 tool calls and tool results do not match`，
            该会话从此不可继续（线上实际失败：同一轮两个工具结果各带一
            张图，客户端重试同一段历史仍全部被拒）。所以等整组 tool 结果
            都排完后，才补这一条携带本组全部图片的 user 消息。

            组内夹带的 system/developer 通知同理：它们（如客户端插入的
            `<image_resize_notice>`）可能落在两条 tool 结果之间，直接透传
            会把 tool 结果再次隔断，所以一并延后、排在图片之后
            （通知原文说的是「preceding tool output」，放图片后语义仍对）。
            """
            nonlocal pending_tool_images, pending_tool_notices, tool_group_open
            if pending_tool_images:
                messages.extend(_images_as_user_messages(pending_tool_images))
                pending_tool_images = []
            if pending_tool_notices:
                messages.extend(pending_tool_notices)
                pending_tool_notices = []
            tool_group_open = False

        for item in raw_input:
            if not isinstance(item, dict):
                continue
            kind = str(item.get('type') or '')
            if kind == 'additional_tools':
                continue
            if kind == 'tool_search_call':
                item = {**item, 'type': 'function_call', 'name': bridge.search_name,
                        'arguments': _normalize_tool_arguments(item.get('arguments'))}
                kind = 'function_call'
            elif kind == 'tool_search_output':
                item = {**item, 'type': 'function_call_output',
                        'output': json.dumps({'tools': _loaded_tool_overview(item.get('tools', [])),
                                              'status': item.get('status', 'completed')}, ensure_ascii=False)}
                kind = 'function_call_output'
            if kind in ('function_call', 'custom_tool_call'):
                # 防御性收尾：工具结果后若直接跟新调用（非正常历史），先把
                # 本组图片落成 user，保持「tool 组 → user 图片」先于新的
                # assistant（与旧行为一致）。
                flush_tool_group()
                if kind == 'custom_tool_call' and not isinstance(item.get('input'), str):
                    raise CustomToolArgumentsError(
                        'Custom tool history input must be a string.')
                name = bridge.outbound_name(item.get('name'), item.get('namespace'))
                raw_arguments = (
                    json.dumps({'input': item.get('input')}, ensure_ascii=False)
                    if kind == 'custom_tool_call'
                    else item.get('arguments')
                )
                pending_calls.append({
                    'id': str(item.get('call_id') or item.get('id') or ''),
                    'type': 'function',
                    'function': {
                        'name': name,
                        # Responses 的 arguments 已经是字符串；对象则序列化
                        'arguments': raw_arguments
                        if isinstance(raw_arguments, str)
                        else json.dumps(raw_arguments or {}, ensure_ascii=False),
                    },
                })
                continue

            defer_notice = (
                # 「调用已排队但 assistant 还没落」或「assistant 落了、结果还没排完」
                # 都算在工具窗口内：通知落进来都会隔断 tool 结果配对。
                (tool_group_open or bool(pending_calls))
                and kind not in ('function_call_output', 'custom_tool_call_output')
                and kind != 'reasoning'
                and str(item.get('role') or '') in ('developer', 'system')
            )
            if kind not in ('function_call_output', 'custom_tool_call_output') \
                    and kind != 'reasoning' and not defer_notice:
                # 一组连续工具结果到此结束：先把本组图片按原顺序补成一条
                # user，再让 flush_calls 落 assistant 消息。
                # reasoning 不落消息、不打断分组（它与 tool 结果同批出现时
                # 也不该把 user 插进 tool 之间）。
                # 组内夹带的 system/developer 通知（defer_notice）同样不打断
                # 分组：延后到本组 tool 结果排完再落，见 flush_tool_group。
                flush_tool_group()

            flush_calls()

            if kind in ('function_call_output', 'custom_tool_call_output'):
                # 与 Anthropic 层同一个坑（那个 PR #25 报了）：tool 消息的 content
                # 在 OpenAI 协议里只能是字符串，**放不下结构化图片**。
                # 只取文字会让工具输出的图片**静默丢失**（模型看不到图）；
                # 而把整段内容 repr 成字符串更糟 —— 图片 base64 会被当文本分词，
                # 一张几 MB 的图就能算出上百万 token，直接撑爆上下文。
                # 所以：文字留在 tool 消息里；图片提取出来先攒着，等这一组
                # tool 结果全部排完后，统一合并进一条 user 消息（见
                # flush_tool_group；顺序即语义，图片属于这批工具调用）。
                output = item.get('output')
                out_text, out_images = _split_tool_output(output)
                raw_call_id = str(item.get('call_id') or '')
                if raw_call_id:
                    # 保持既有契约：带 call_id 的结果一律按 tool 消息处理
                    if raw_call_id in open_call_ids:
                        open_call_ids.remove(raw_call_id)
                    messages.append({
                        'role': 'tool',
                        'tool_call_id': raw_call_id,
                        'content': out_text,
                    })
                elif open_call_ids:
                    # 客户端未下发 call_id：若恰好有未消费调用，按声明顺序配对
                    matched_id = open_call_ids.pop(0)
                    messages.append({
                        'role': 'tool',
                        'tool_call_id': matched_id,
                        'content': out_text,
                    })
                else:
                    # 无 call_id 且没有未消费调用 = 孤儿工具结果。
                    # Codex 的 agent 创建会话就是这种形状：只有
                    # function_call_output，没有对应的 function_call。
                    # 直接写 role=tool 会被上游以 11148 tool_call_mismatch
                    # 拒绝整段历史，这里降级为 user 消息以保留内容
                    # （委派任务就在 output 里）。
                    tool_name = str(item.get('name') or 'tool')
                    messages.append({
                        'role': 'user',
                        'content': f'[tool output: {tool_name}]\n{out_text}',
                    })
                # 图片**不立即落**：插在两条 tool 结果之间会破坏上游的
                # 成组配对校验（11148），等组结束由 flush_tool_group 补。
                pending_tool_images.extend(out_images)
                continue
            if kind == 'reasoning':
                # reasoning item **不能丢**：它是 DeepSeek 多轮对话的一致性凭据。
                #
                # 背景（社区反馈的 11155 死循环）：腾讯要求「上一轮的推理内容必须在
                # 后续请求里回传」，缺了就是 400 `11155 reasoning_content_missing`
                # → 该账号被记为失败 → 连续失败触发降级冷却 → 池里没有可用账号 →
                # 客户端反复重试，最终变成与模型无关的 503 死循环。
                #
                # 所以这里把 reasoning item 的文本挂到 assistant 消息上，
                # **两个字段名都写**（`reasoning` + `reasoning_content`）——
                # 原因见 `attach_reasoning`：请求侧校验读的是 `reasoning`，
                # 只写 `reasoning_content` 等于没写（issue #37 的 8 组对照实验）。
                #
                # 为什么不是原样透传整个 item：`{type:'reasoning', summary:[…]}` 是
                # OpenAI 专有形状，Chat Completions 不认；只有扁平的字符串是
                # 两侧都认的形态。
                #
                # 挂载规则（**宽容**，不假设顺序）：累积起来，落到**下一条**
                # assistant 消息上；连续多段则**拼接**。
                #
                # 早先的写法是「只认紧随其后的 assistant，否则丢弃」，依据是「顺序上
                # reasoning 总在它对应的回复之前」。这个假设没有任何东西保证，而且
                # 一旦不成立，后果是这个文件专门在修的 11155 —— 客户端明明带回了
                # 凭据，我们却把内容丢在半路。宁可挂到一条不相关的 assistant 上
                # （腾讯只要求「assistant 消息上有这个字段」，多余内容无害），
                # 也不要丢掉。
                text = _reasoning_text(item)
                if text:
                    pending_reasoning = (
                        text if pending_reasoning is None else pending_reasoning + text
                    )
                elif pending_reasoning is None:
                    # 客户端发了 reasoning 项、但里面**没有可用文本**（空 summary /
                    # 空 content / 只有空的 encrypted_content）——畸形输入，
                    # 正常客户端不会这么发。
                    #
                    # 记一个**空串占位**：`attach_reasoning` 见到空值会补一个空格
                    # 交出去（上游校验 len>0 且不 trim，空格过闸、空串不过）。
                    # 这里用空串而不是直接补空格，是为了让「有 item 但无内容」与
                    # 「有内容」在语义上仍可区分 —— 同时下面的 WARN 能把这种
                    # 畸形输入暴露出来（此前完全静默，真遇到 11155 时无从排查）。
                    pending_reasoning = ''
                    logger.warning(
                        '客户端发来的 reasoning 项无可提取文本（type=%s keys=%s）——'
                        '将按上游口径补占位，若上游报 11155 请把此日志一并提供',
                        item.get('type'), sorted(item.keys()),
                    )
                continue

            # message（或没写 type 的 {role, content} —— 宽容处理）
            role = str(item.get('role') or 'user')
            if role == 'developer':
                role = 'system'
            text, blocks = _text_of_parts(item.get('content'))
            if blocks and any(b.get('type') == 'image_url' for b in blocks):
                msg: dict | None = {'role': role, 'content': blocks}
            elif text:
                msg = {'role': role, 'content': text}
            else:
                msg = None
            if msg is not None:
                if defer_notice:
                    # 这条通知落在 tool 结果之间：延后到整组排完（排在图片后），
                    # 否则会把 tool 结果隔断触发上游 11148。
                    pending_tool_notices.append(msg)
                    continue
                # 只在 assistant 消息上挂推理 —— 腾讯的校验针对 assistant 回合。
                # 客户端把 reasoning 放在别处（少见）时不硬塞，免得造出上游不认的组合。
                #
                # 不是 assistant 时**保留**待挂状态，留给后面那条 assistant：
                # 中间隔着 user 的异常顺序（客户端消息穿插）也要能送到，
                # 丢掉就又是一次 11155。
                if role == 'assistant':
                    pending = take_reasoning()
                    if pending is not None:
                        attach_reasoning(msg, pending)
                messages.append(msg)
        # 历史以工具结果收尾时，本组图片还没补 user 消息。
        flush_calls()
        # 先落未收尾的 assistant（含 tool_calls），再补图片与延后的通知，
        # 保证「assistant → tool 组 → user 图片 → 通知」的顺序。
        flush_tool_group()

        # 收尾：推理项排在**最后一条 assistant 之后**时，循环里没有「下一条
        # assistant」可以挂，它仍是待挂状态。回填到已发出的最后一条 assistant 上
        # ——它本来就是这一轮的推理（顺序异常不影响归属）。
        # 这也是自审发现的边界：原实现直接丢弃，客户端带回了凭据却仍触发 11155。
        if pending_reasoning is not None:
            for prev in reversed(messages):
                if prev.get('role') == 'assistant':
                    attach_reasoning(prev, take_reasoning())
                    break

    _inject_structured_output(messages, body)
    out['messages'] = messages

    if body.get('max_output_tokens') is not None:
        out['max_tokens'] = body['max_output_tokens']
    for key in ('temperature', 'top_p'):
        if body.get(key) is not None:
            out[key] = body[key]

    if tools:
        out['tools'] = tools
    if choice is not None:
        out['tool_choice'] = choice

    # `parallel_tool_calls` 在 Responses 与 Chat Completions 里是**同名同语义**的
    # 顶层字段，但两者缺省不同：Responses 缺省 true，而上游 Chat 侧把「没写」
    # 当成自己的默认。所以只在客户端**显式给了布尔值**时才转告上游——缺省不写，
    # 与 `anthropic.py` 里 `disable_parallel_tool_use` 的映射同口径（只有明确
    # false 才改行为）。
    #
    # 漏了这一段的表现：客户端传 `parallel_tool_calls: false`（Claude Code、
    # Codex 这类客户端在单工具回合里会传）时上游照样并发出多个工具调用，
    # 客户端按「只该有一个」解析，多出来的那个会被丢掉或直接报参数错。
    if isinstance(body.get('parallel_tool_calls'), bool):
        out['parallel_tool_calls'] = body['parallel_tool_calls']
    raw_choice = body.get('tool_choice')
    if isinstance(raw_choice, dict) and raw_choice.get('disable_parallel_tool_use') is True:
        out['parallel_tool_calls'] = False

    reasoning = body.get('reasoning')
    if isinstance(reasoning, dict) and isinstance(reasoning.get('effort'), str):
        out['reasoning_effort'] = reasoning['effort']

    # `prompt_cache_key` 要**透传**（上游 2026-09-18 起明确支持并依赖它）：
    # 上游 `cache_key.go` 实测同一段 8k token 前缀，不带该键时
    # `prompt_cache_hit_tokens=0`、扣费≈0.34，带键时命中 7808、扣费≈0.02
    # ——**费用差约 17 倍**。其 `InjectPromptCacheKey` 的优先级 1 就是
    # 「客户端已带则原值保留」，并有测试钉住。
    if isinstance(body.get('prompt_cache_key'), str) and body['prompt_cache_key']:
        out['prompt_cache_key'] = body['prompt_cache_key']

    # 只透传**上游认识**的字段。`store` / `include` 这些 OpenAI 专有、上游不消费；
    # `reasoning` 也不整个透传——上游不认识这个对象，它的档位已按上面转成
    # `reasoning_effort`。
    # （`stream` 不在其列——它必须转告上游，见函数开头。）
    return out


def _tool_output_text(output: object) -> str:
    """function_call_output 的 output 可以是字符串，也可以是内容块数组。"""
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        text, _ = _text_of_parts(output)
        return text
    if output is None:
        return ''
    return str(output)


def _split_tool_output(output: object) -> tuple[str, list[dict]]:
    """拆出工具输出的 (文字, 图片块)。

    与 Anthropic 层同口径（见 `to_chat_request` 里 tool_result 那段）：
    tool 消息的 content 只能是字符串，图片要提升为后续 user 消息的图像块，
    否则就会「静默丢图」（只取文字）或「撑爆上下文」（repr 整段含 base64）。
    """
    if isinstance(output, list):
        text, blocks = _text_of_parts(output)
        images = [b for b in blocks if b.get('type') == 'image_url']
        if not text and images:
            text = '[图片]'   # 上游要求 tool content 非空
        return text, images
    return _tool_output_text(output), []


def _images_as_user_messages(images: list[dict]) -> list[dict]:
    """把提升出来的图片（一组）合并成一条 user 消息（content 块数组）。

    调用点只有 `to_chat_request` 里的 `flush_tool_group`：必须等**整组**
    tool 结果都排完再补这条消息，而不是紧跟每个 tool —— 见该函数注释
    （上游成组配对校验，tool→user→tool 会 400 / 11148）。
    """
    if not images:
        return []
    return [{'role': 'user', 'content': images}]


# ── 响应：Chat Completions → Responses ───────────────────────

def _usage_object(usage: dict) -> dict:
    """usage 字段按 Responses 口径映射。

    `input_tokens` 在 OpenAI 语义里**已包含**命中缓存的 token，缓存数单独放在
    `input_tokens_details.cached_tokens`——客户端会把它从 input 里减掉再显示，
    所以不能在这里先减。
    """
    prompt = _as_int(usage.get('prompt_tokens'))
    completion = _as_int(usage.get('completion_tokens'))
    details = usage.get('prompt_tokens_details')
    cached = _as_int(details.get('cached_tokens')) if isinstance(details, dict) else 0
    out_details = usage.get('completion_tokens_details')
    reasoning = _as_int(out_details.get('reasoning_tokens')) if isinstance(out_details, dict) else 0
    return {
        'input_tokens': prompt,
        'input_tokens_details': {'cached_tokens': cached},
        'output_tokens': completion,
        'output_tokens_details': {'reasoning_tokens': reasoning},
        'total_tokens': prompt + completion,
    }


_RESPONSE_ECHO_FIELDS = (
    'instructions', 'max_output_tokens', 'temperature', 'top_p',
    'tools', 'tool_choice', 'metadata', 'user', 'reasoning', 'text',
)


def _response_echo(request: dict | None) -> dict:
    """把客户端请求里官方 Response 物件会回显的字段带回响应。

    只回显**我们真的收到并理解**的字段；`store` / `previous_response_id`
    这类本层没有状态语义的字段不在此列，避免让客户端误以为可以凭 ID 接续。
    """
    if not isinstance(request, dict):
        return {}
    return {key: request[key] for key in _RESPONSE_ECHO_FIELDS if key in request}


def _message_phase(finish: str | None, has_tools: bool) -> str:
    # Chat has no native assistant phase. Tool preambles belong to the working
    # timeline; only a complete, tool-free answer closes the assistant turn.
    return 'final_answer' if finish == 'stop' and not has_tools else 'commentary'


def _message_item(text: str, item_id: str, phase: str = 'final_answer') -> dict:
    return {
        'type': 'message',
        'id': item_id,
        'status': 'completed',
        'role': 'assistant',
        'phase': phase,
        'content': [{'type': 'output_text', 'text': text, 'annotations': []}],
    }


def _function_call_item(
    call_id: str,
    item_id: str,
    name: str,
    arguments: str,
    namespace: str | None = None,
) -> dict:
    item = {
        'type': 'function_call',
        'id': item_id,
        'call_id': call_id,
        'name': name,
        'arguments': arguments,
        'status': 'completed',
    }
    if namespace:
        item['namespace'] = namespace
    return item


def _custom_call_item(call_id: str, item_id: str, name: str, raw_input: str) -> dict:
    return {
        'type': 'custom_tool_call',
        'id': item_id,
        'call_id': call_id,
        'name': name,
        'input': raw_input,
    }


def _reasoning_item(text: str, item_id: str) -> dict:
    """推理输出项：`summary` 给人看，`encrypted_content` 供客户端回传。

    两个字段都要有，少任何一个都会出问题（见 `_encode_credential` 的说明）：
      · 只有 `summary` → 客户端在 `store:false` 下没有可回传的凭据，丢掉整项；
      · 只有 `encrypted_content` → 界面上看不到思考过程。
    """
    return {
        'type': 'reasoning',
        'id': item_id,
        'summary': [{'type': 'summary_text', 'text': text}],
        'encrypted_content': _encode_credential(text),
    }


def _normalize_tool_arguments(raw: object) -> str:
    """工具参数统一成字符串（Responses 里就是字符串）。

    非法 JSON **原样保留**：这是上游给的内容，改成 `{}` 会让客户端以为
    「模型决定不传参」，反而把问题藏起来。
    """
    if isinstance(raw, str):
        return raw
    if raw is None:
        return '{}'
    return json.dumps(raw, ensure_ascii=False)


MAX_SEARCH_ARGUMENT_BYTES = 64 * 1024


def _loaded_tool_overview(tools: object, namespace: str = '') -> list[dict]:
    """Schemas are in the active catalog; history only needs loaded identities."""
    out = []
    for tool in tools if isinstance(tools, list) else []:
        if not isinstance(tool, dict):
            continue
        if tool.get('type') == 'namespace':
            name = str(tool.get('name') or '')
            qualified = '.'.join(part for part in (namespace, name) if part)
            out.extend(_loaded_tool_overview(tool.get('tools'), qualified))
        elif name := _tool_name(tool):
            out.append({'name': name, **({'namespace': namespace} if namespace else {})})
    return out


def _search_arguments(raw: object) -> dict:
    if isinstance(raw, str):
        if len(raw.encode()) > MAX_SEARCH_ARGUMENT_BYTES:
            raise ToolSearchArgumentsError('Tool search arguments exceed the supported limit.')
        try:
            raw = _parse_arguments(raw)
        except (ValueError, TypeError, RecursionError) as exc:
            raise ToolSearchArgumentsError('Tool search arguments are not complete JSON.') from exc
    # Client search defines its own argument schema (e.g. query or goal).
    # Validate the transport shape without inventing required schema fields.
    if not isinstance(raw, dict):
        raise ToolSearchArgumentsError('Tool search arguments must be a JSON object.')
    return raw


def _search_call_item(call_id: str, item_id: str, arguments: object) -> dict:
    return {'type': 'tool_search_call', 'id': 'tsc_' + item_id.removeprefix('fc_'),
            'call_id': call_id, 'execution': 'client', 'status': 'completed',
            'arguments': _search_arguments(arguments)}


def _check_turn(finish: str | None, has_text: bool, calls: list[tuple],
                custom_names: set[str], bridge: _ToolBridge) -> None:
    """非流式消息与拼装完的流式消息共用终态检查。"""
    if finish in ('length', 'content_filter'):
        return  # 保持 incomplete，不执行工具。
    if finish == 'refusal':
        raise _InvalidOutput('upstream_refusal', '上游明确拒绝生成回复。')
    if finish not in (None, 'stop', 'tool_calls'):
        raise _InvalidOutput('upstream_truncated', '上游响应在完成前中断。')
    if not calls and (not has_text or finish == 'tool_calls'):
        raise _InvalidOutput('upstream_empty', '上游未返回可用的正文或工具调用。')
    if len(calls) > MAX_OUTPUT_ITEMS:
        raise _InvalidOutput('invalid_tool_arguments', '上游工具调用数量超限。')
    for name, args in calls:
        if isinstance(name, str) and name.strip():
            if name in custom_names or name in bridge.search_names:
                continue  # 由各自更严格的解析器进行校验和分类。
            try:
                parsed = _parse_arguments(args) if isinstance(args, str) else args
                if isinstance(parsed, dict):
                    continue
            except (ValueError, RecursionError):
                pass
        raise _InvalidOutput('invalid_tool_arguments', '上游工具名称或参数不完整。')


def to_responses_object(
    data: dict,
    model: str,
    resp_id: str,
    custom_tool_names: set[str] | None = None,
    bridge: _ToolBridge | None = None,
    parallel_tool_calls: bool | None = None,
    request: dict | None = None,
) -> dict:
    """Chat Completions 非流式响应 → Responses 响应体。"""
    custom_tool_names = custom_tool_names or set()
    bridge = bridge or _ToolBridge([])
    choices = data.get('choices')
    choice = choices[0] if isinstance(choices, list) and choices else {}
    if not isinstance(choice, dict) or not isinstance(choice.get('message', {}), dict):
        raise _InvalidOutput('upstream_invalid_body', '上游返回了无法解析的响应。')
    message = choice.get('message', {})
    finish = str(choice.get('finish_reason') or 'stop')
    if message.get('refusal') and finish != 'content_filter':
        finish = 'refusal'

    output: list[dict] = []
    # 推理项放在最前（与流式的顺序一致：思考在正文之前）。它**必须带上凭据**
    # `encrypted_content`，否则客户端在 `store:false` 下会把它整个丢掉，
    # 下一轮请求就不带推理痕迹 → DeepSeek 报 11155（issue #36）。
    reasoning = message.get('reasoning_content')
    if isinstance(reasoning, str) and reasoning:
        output.append(_reasoning_item(reasoning, 'rs_' + uuid.uuid4().hex[:20]))
    calls = message.get('tool_calls')
    if calls is None:
        calls = []
    if not isinstance(calls, list) or not all(
            isinstance(call, dict) and isinstance(call.get('function'), dict) for call in calls):
        raise _InvalidOutput('invalid_tool_arguments', '上游工具调用格式不完整。')
    text = message.get('content')
    _check_turn(finish, isinstance(text, str) and bool(text.strip()),
                [(c['function'].get('name'), c['function'].get('arguments')) for c in calls],
                custom_tool_names, bridge)
    if isinstance(text, str) and text:
        output.append(_message_item(text, 'msg_' + uuid.uuid4().hex[:20],
                                    _message_phase(finish, bool(calls))))
    custom_calls = [
        call for call in calls
        if isinstance(call.get('function'), dict)
        and call['function'].get('name') in custom_tool_names
    ]
    if custom_calls and finish not in ('stop', 'tool_calls', 'length'):
        raise CustomToolArgumentsError(
            'Custom tool response ended without a complete tool turn.')
    # Truncated arguments must never be exposed as executable output.
    search_calls = [c for c in calls if isinstance(c.get('function'), dict) and c['function'].get('name') in bridge.search_names]
    if search_calls and finish not in ('stop', 'tool_calls', 'length'):
        raise ToolSearchArgumentsError('Tool search response ended without a complete tool turn.')
    for call in search_calls:
        if finish != 'length':
            _search_arguments(call['function'].get('arguments'))
    suppress_tools = finish in ('length', 'content_filter')
    for call in custom_calls:
        _custom_input((call.get('function') or {}).get('arguments'))
    for call in ([] if suppress_tools else calls):
        if not isinstance(call, dict):
            continue
        fn = call.get('function') or {}
        raw_name = str(fn.get('name') or '')
        if raw_name in bridge.search_names:
            output.append(_search_call_item(str(call.get('id') or f'call_{uuid.uuid4().hex[:12]}'),
                                            'fc_' + uuid.uuid4().hex[:20], fn.get('arguments')))
            continue
        name, restored_kind, namespace = bridge.restore(raw_name)
        is_custom = restored_kind == 'custom' or raw_name in custom_tool_names
        output.append(_custom_call_item(
            str(call.get('id') or f'call_{uuid.uuid4().hex[:12]}'),
            'ctc_' + uuid.uuid4().hex[:20],
            name,
            _custom_input(fn.get('arguments')),
        ) if is_custom else _function_call_item(
            str(call.get('id') or f'call_{uuid.uuid4().hex[:12]}'),
            'fc_' + uuid.uuid4().hex[:20],
            name,
            _normalize_tool_arguments(fn.get('arguments')),
            namespace,
        ))
    if finish == 'length':
        status, incomplete = 'incomplete', {'reason': 'max_output_tokens'}
    elif finish == 'content_filter':
        # OpenAI Responses 把安全拦截表达成 incomplete/content_filter，
        # 不能当成正常 completed —— 否则客户端会把空回答当成成功。
        status, incomplete = 'incomplete', {'reason': 'content_filter'}
    else:
        status, incomplete = 'completed', None
    result = {
        'id': resp_id,
        'object': 'response',
        'created_at': int(time.time()),
        'status': status,
        'model': model,
        'output': output,
        'output_text': text if isinstance(text, str) else '',
        # 回显客户端给的值；未给时保持历史默认（true），与 OpenAI 的缺省一致。
        'parallel_tool_calls': (parallel_tool_calls
                                if isinstance(parallel_tool_calls, bool) else True),
        'error': None,
        'incomplete_details': incomplete,
        'usage': _usage_object(data.get('usage') or {}),
    }
    result.update(_response_echo(request))
    return result


# ── 流式：Chat Completions SSE → Responses 事件流 ──────────────

class _StreamTranslator:
    """把无结构的 Chat Completions delta 重建成 Responses 的有结构事件流。

    需要状态机的原因：Responses 的流是**有边界**的——每个输出项要先
    `output_item.added`、增量若干次、再 `output_item.done`，且带递增的
    `output_index`；而上游只给一串无结构的 delta，边界只能由我们在内容类型
    切换或流结束时自己推断（这点与 Anthropic 翻译层同理）。

    推理内容（`reasoning_content`）单独成一个 reasoning 输出项：它与正文是
    两个 item，混在一起会让客户端的思考区与正文区错位。
    """

    def __init__(
        self,
        model: str,
        resp_id: str,
        custom_tool_names: set[str] | None = None,
        bridge: _ToolBridge | None = None,
        defer_finish: bool = False,
        request: dict | None = None,
    ) -> None:
        self.model = model
        self.resp_id = resp_id
        self.created_at = int(time.time())
        self.request = request or {}
        self.started = False
        self.finished = False
        self.next_index = 0
        self.items: list[dict] = []
        self.item_indices: dict[str, int] = {}

        self.reason_index: int | None = None
        self.reason_id = ''
        self.reason_buf = ''

        self.text_index: int | None = None
        self.text_id = ''
        self.text_buf = ''

        # 上游工具序号 → 输出项（上游可能并发给多个工具，各自编号）
        self.tools: dict[int, dict] = {}
        self.tool_order: list[int] = []
        self.invalid_tool = False

        self.saw_content = False
        self.saw_reasoning = False
        self.finish_reason: str | None = None
        self.defer_finish = defer_finish
        self.pending_finish: str | None = None
        self.usage: dict = {}
        self.custom_tool_names = custom_tool_names or set()
        self.bridge = bridge or _ToolBridge([])
        self.failed = False
        self.failure: dict | None = None
        # HTTP 流还可能在最后一帧前被截断。普通函数和自定义工具一样，
        # 要等收到完整的一轮，才能把这一批调用交给客户端。
        self.buffer_tool_events = bool(defer_finish or self.custom_tool_names or self.bridge.search_names)
        self.tool_error: ToolSearchArgumentsError | None = None

    # ── 事件构造 ──
    def _record_item(self, index: int, item: dict) -> None:
        self.item_indices[item['id']] = index
        self.items.append(item)
        # Buffered tool calls may complete after later text. The terminal
        # output array must preserve their original output_index order.
        self.items.sort(key=lambda value: self.item_indices[value['id']])

    def _created(self) -> list[bytes]:
        self.started = True
        response = {
            'id': self.resp_id,
            'object': 'response',
            'created_at': self.created_at,
            'status': 'in_progress',
            'model': self.model,
            'output': [],
        }
        response.update(_response_echo(self.request))
        # 官方流在 created 之后会再发一条 in_progress，部分 SDK 会等它；
        # 补上不改变任何内容语义，只是让事件序列更接近官方。
        return [
            _event('response.created', {
                'type': 'response.created',
                'response': response,
            }),
            _event('response.in_progress', {
                'type': 'response.in_progress',
                'response': response,
            }),
        ]

    def _open_reason(self) -> list[bytes]:
        self.reason_buf = ''
        self.reason_index = self.next_index
        self.next_index += 1
        self.reason_id = 'rs_' + uuid.uuid4().hex[:20]
        return [_event('response.output_item.added', {
            'type': 'response.output_item.added',
            'output_index': self.reason_index,
            'item': {
                'type': 'reasoning',
                'id': self.reason_id,
                'summary': [],
            },
        })]

    def _close_reason(self) -> list[bytes]:
        if self.reason_index is None:
            return []
        index, self.reason_index = self.reason_index, None
        # 收尾时的 item 与 `output_item.added` 的那个**不是同一个形状**：
        # 凭据 `encrypted_content` 只能在这里补上——它要等推理全文到齐才能算出。
        # 客户端在 `output_item.done` 上取这个字段（issue #36：此前从没发过，
        # 于是客户端拿不到凭据，下一轮不带推理痕迹，上游报 11155）。
        item = _reasoning_item(self.reason_buf, self.reason_id)
        self._record_item(index, item)
        return [_event('response.output_item.done', {
            'type': 'response.output_item.done',
            'output_index': index,
            'item': item,
        })]

    def _open_text(self) -> list[bytes]:
        self.text_buf = ''
        self.text_index = self.next_index
        self.next_index += 1
        self.text_id = 'msg_' + uuid.uuid4().hex[:20]
        index = self.text_index
        return [
            _event('response.output_item.added', {
                'type': 'response.output_item.added',
                'output_index': index,
                'item': {
                    'type': 'message',
                    'id': self.text_id,
                    'status': 'in_progress',
                    'role': 'assistant',
                    # Chat deltas don't say whether text is a tool preamble or
                    # a final answer. Leave the optional phase absent until the
                    # item closes; guessing commentary hides final text (#571).
                    'content': [],
                },
            }),
            _event('response.content_part.added', {
                'type': 'response.content_part.added',
                'output_index': index,
                'content_index': 0,
                'item_id': self.text_id,
                'part': {'type': 'output_text', 'text': '', 'annotations': []},
            }),
        ]

    def _close_text(self, phase: str = 'commentary') -> list[bytes]:
        if self.text_index is None:
            return []
        index, self.text_index = self.text_index, None
        part = {'type': 'output_text', 'text': self.text_buf, 'annotations': []}
        item = _message_item(self.text_buf, self.text_id, phase)
        self._record_item(index, item)
        return [
            _event('response.output_text.done', {
                'type': 'response.output_text.done',
                'output_index': index,
                'content_index': 0,
                'item_id': self.text_id,
                'text': self.text_buf,
            }),
            _event('response.content_part.done', {
                'type': 'response.content_part.done',
                'output_index': index,
                'content_index': 0,
                'item_id': self.text_id,
                'part': part,
            }),
            _event('response.output_item.done', {
                'type': 'response.output_item.done',
                'output_index': index,
                'item': item,
            }),
        ]

    def _open_tool(self, seq: int, call_id: str, name: str) -> list[bytes]:
        index = self.next_index
        state = {
            'index': index,
            'id': 'fc_' + uuid.uuid4().hex[:20],
            'call_id': call_id,
            'name': name,
            'args': '',
        }
        self.tools[seq] = state
        self.tool_order.append(seq)
        # A custom tool's name may arrive in several upstream fragments.
        # Buffer tool events until the final name/arguments can be validated.
        if self.buffer_tool_events:
            return []
        self.next_index += 1
        return [_event('response.output_item.added', {
            'type': 'response.output_item.added',
            'output_index': index,
            'item': {
                'type': 'function_call',
                'id': state['id'],
                'call_id': call_id,
                'name': name,
                # 必须给空串（不能省略）：客户端据此决定是否开始累积参数
                'arguments': '',
                'status': 'in_progress',
            },
        })]

    def _after_tool(self, state: dict) -> list[bytes]:
        """按原顺序交付工具之后的消息。未交付的工具不占 output_index。"""
        out: list[bytes] = []
        for reasoning, text in state.pop('following', []):
            out += self._content_events(reasoning, text)
        out += self._close_text()
        out += self._close_reason()
        return out

    def _close_tools(self) -> list[bytes]:
        out: list[bytes] = []
        custom_inputs = {
            seq: _custom_input(state['args'])
            for seq, state in self.tools.items()
            if state['name'] in self.custom_tool_names
        }
        # Validate the complete buffered batch before exposing any executable
        # call. A bad search must not leave an earlier tool partially emitted.
        for state in self.tools.values():
            if state['name'] in self.bridge.search_names:
                _search_arguments(state['args'])
        for seq in self.tool_order:
            state = self.tools.get(seq)
            if not state or state.get('closed'):
                continue
            state['closed'] = True
            if self.buffer_tool_events:
                state['index'] = self.next_index
                self.next_index += 1
            # 「是不是 custom」与「取哪份入参」必须用**同一个判据**：若判据说
            # custom、而 `custom_inputs` 里没有这一项，下面取值就会 KeyError 并把
            # 整条流打断。`custom_inputs` 的键恰好就是 custom 的判据
            # （名字在 custom_names 里的 seq），所以两处都用它。
            restored_name, _kind, namespace = self.bridge.restore(state['name'])
            if state['name'] in self.bridge.search_names:
                item = _search_call_item(state['call_id'], state['id'], state['args'])
                self._record_item(state['index'], item)
                out.extend([
                    _event('response.output_item.added', {'type': 'response.output_item.added',
                        'output_index': state['index'], 'item': {**item, 'arguments': {}, 'status': 'in_progress'}}),
                    _event('response.output_item.done', {'type': 'response.output_item.done',
                        'output_index': state['index'], 'item': item}),
                ])
                out += self._after_tool(state)
                continue
            custom = seq in custom_inputs
            value = custom_inputs[seq] if custom else state['args']
            field = 'input' if custom else 'arguments'
            family = 'custom_tool_call_input' if custom else 'function_call_arguments'
            if custom:
                item = _custom_call_item(
                    state['call_id'], state['id'], restored_name, value)
            else:
                item = _function_call_item(
                    state['call_id'], state['id'], restored_name, value, namespace)
            self._record_item(state['index'], item)
            if self.buffer_tool_events:
                out.append(_event('response.output_item.added', {
                    'type': 'response.output_item.added',
                    'output_index': state['index'],
                    'item': {**item, field: '', 'status': 'in_progress'},
                }))
                out.append(_event(f'response.{family}.delta', {
                    'type': f'response.{family}.delta',
                    'output_index': state['index'],
                    'item_id': state['id'],
                    'delta': value,
                }))
            out += [
                _event(f'response.{family}.done', {
                    'type': f'response.{family}.done',
                    'output_index': state['index'],
                    'item_id': state['id'],
                    field: value,
                }),
                _event('response.output_item.done', {
                    'type': 'response.output_item.done',
                    'output_index': state['index'],
                    'item': item,
                }),
            ]
            if self.buffer_tool_events:
                out += self._after_tool(state)
        return out

    def _content_events(self, reasoning: object, text: object) -> list[bytes]:
        out: list[bytes] = []
        if isinstance(reasoning, str) and reasoning:
            if self.reason_index is None:
                out += self._close_text()
                out += self._open_reason()
            self.reason_buf += reasoning
            out.append(_event('response.reasoning_summary_text.delta', {
                'type': 'response.reasoning_summary_text.delta',
                'output_index': self.reason_index,
                # summary_index 是规范里的必填字段（summary 为数组，这里恒为第 0 段）。
                # 缺了它，ai-sdk 的 zod 校验匹配不上任何具名分支，整帧落进
                # unknown_chunk 兜底并被静默丢弃 —— 客户端只看到空的思考块（issue #348）。
                'summary_index': 0,
                'item_id': self.reason_id,
                'delta': reasoning,
            }))

        if isinstance(text, str) and text:
            if self.reason_index is not None:
                out += self._close_reason()
            if self.text_index is None:
                out += self._open_text()
            self.text_buf += text
            out.append(_event('response.output_text.delta', {
                'type': 'response.output_text.delta',
                'output_index': self.text_index,
                'content_index': 0,
                'item_id': self.text_id,
                'delta': text,
            }))
        return out

    # ── 主循环 ──
    def feed(self, obj: dict) -> list[bytes]:
        """喂一个上游 SSE 的 data 对象，返回要下发的事件。"""
        out: list[bytes] = []
        # 收尾后不再吐事件：上游若在 finish_reason 之后继续发内容帧（它自己有
        # bug，或被打穿），客户端会收到终止事件之后的事件，协议被污染。
        if self.finished:
            return out
        if not self.started:
            out += self._created()

        usage = obj.get('usage')
        if isinstance(usage, dict):
            self.usage.update(usage)
        choices = obj.get('choices')
        if not isinstance(choices, list) or not choices:
            return out
        choice = choices[0] if isinstance(choices[0], dict) else {}
        delta = choice.get('delta') if isinstance(choice.get('delta'), dict) else {}
        # 有些兼容上游在增量后再发送整个 message。按字段补齐缺失的
        # 内容，避免重放正文或调用，同时保留只在最终快照中的工具。
        snapshot = choice.get('message') if isinstance(choice.get('message'), dict) else {}
        finish = choice.get('finish_reason')
        if delta.get('refusal') or snapshot.get('refusal'):
            if finish != 'content_filter':
                finish = 'refusal'
            delta = snapshot = {}
        if self.pending_finish is not None:
            # 只接受尾部用量和更严格的终态，后续正常结束帧不得抹去失败。
            if finish and finish not in ('stop', 'tool_calls') and self.pending_finish in (
                    'stop', 'tool_calls', 'length'):
                self.pending_finish = str(finish)
            return out
        reasoning = delta.get('reasoning_content')
        if not reasoning and not self.saw_reasoning:
            reasoning = snapshot.get('reasoning_content')
        text = delta.get('content')
        if not self.saw_content and (not isinstance(text, str) or not text.strip()):
            text = snapshot.get('content') or text
        reasoning = reasoning if isinstance(reasoning, str) else ''
        text = text if isinstance(text, str) else ''
        self.saw_content = self.saw_content or bool(text.strip())
        self.saw_reasoning = self.saw_reasoning or bool(reasoning)
        if self.buffer_tool_events and self.tools:
            if reasoning or text:
                self.tools[self.tool_order[-1]].setdefault('following', []).append((reasoning, text))
        else:
            out += self._content_events(reasoning, text)

        calls = delta.get('tool_calls')
        if not self.tools and (calls is None or calls == []):
            calls = snapshot.get('tool_calls')
        if calls is None:
            calls = []
        if not isinstance(calls, list):
            self.invalid_tool = True
            calls = []
        for pos, call in enumerate(calls):
            if not isinstance(call, dict) or not isinstance(call.get('function', {}), dict):
                self.invalid_tool = True
                continue
            # 完整 Chat message 的 tool_calls 通常没有分片用的 index。
            seq = call.get('index', pos)
            if type(seq) is not int or seq < 0:
                self.invalid_tool = True
                continue
            fn = call.get('function') or {}
            name = fn.get('name')
            if (name is not None and not isinstance(name, str)
                    or fn.get('arguments') is not None and not isinstance(fn['arguments'], str)):
                self.invalid_tool = True
                continue
            if seq not in self.tools:
                if len(self.tools) >= MAX_OUTPUT_ITEMS:
                    self.invalid_tool = True
                    break
                if self.text_index is not None:
                    out += self._close_text()
                if self.reason_index is not None:
                    out += self._close_reason()
                raw_id = call.get('id')
                cid = raw_id.strip() if isinstance(raw_id, str) else ''
                if not cid:
                    cid = f'call_{uuid.uuid4().hex[:12]}'
                out += self._open_tool(seq, cid, str(name or ''))
            state = self.tools[seq]
            if self.buffer_tool_events:
                # The first fragment is already stored by _open_tool. Later
                # fragments may continue a split name; repeated full names
                # are ignored so they do not become "BashBash".
                # call_id 只在首片固定：后续分片常带空 id（issue #547），
                # 覆盖会把已发出的有效 call_id 抹成空串，严格的客户端会中断。
                if state.get('seen_fragment'):
                    if isinstance(name, str) and name != state['name']:
                        state['name'] += name
                state['seen_fragment'] = True
            # 分片参数原样透传，拼接交给客户端
            args = fn.get('arguments')
            if isinstance(args, str) and args:
                if not self.tool_error:
                    state['args'] += args
                if self.bridge.search_names and len(state['args'].encode()) > MAX_SSE_BUFFER:
                    self.tool_error = ToolSearchArgumentsError('Buffered tool arguments exceed the supported limit.')
                    state['args'] = ''
                if not self.buffer_tool_events:
                    out.append(_event('response.function_call_arguments.delta', {
                        'type': 'response.function_call_arguments.delta',
                        'output_index': state['index'],
                        'item_id': state['id'],
                        'delta': args,
                    }))

        if finish:
            if self.defer_finish:
                self.pending_finish = str(finish)
            else:
                out += self.finish(str(finish))
        return out

    def stream_error(self, *, done: bool, read_failed: bool) -> dict | None:
        """只在上游字节流结束后检查。工具参数恰好拼完不代表整轮回复已经结束。"""
        finish = self.pending_finish
        if read_failed or (not done and not finish):
            return _truncated_error()
        if self.invalid_tool and finish not in ('length', 'content_filter'):
            return {'code': 'invalid_tool_arguments', 'message': '上游工具调用格式不完整。'}
        try:
            _check_turn(finish, self.saw_content,
                        [(s['name'], s['args']) for s in self.tools.values()],
                        self.custom_tool_names, self.bridge)
        except _InvalidOutput as exc:
            return {'code': exc.code, 'message': str(exc)}
        return None

    def finish(self, finish_reason: str | None = None, *, force: bool = False) -> list[bytes]:
        """收尾：关掉打开的输出项并下发终止事件（幂等）。"""
        if self.finished:
            return []
        finish_reason = finish_reason or self.pending_finish
        self.finished = True
        self.finish_reason = finish_reason
        out: list[bytes] = []
        if not self.started:
            out += self._created()

        out += self._close_text(_message_phase(finish_reason, bool(self.tools)))
        out += self._close_reason()

        # 上游出现过工具调用却没给 finish_reason 时，仍按工具收尾更贴近实际：
        # 漏掉 arguments.done 会让客户端的参数累积停在半截。
        if force and finish_reason is None and self.tools:
            finish_reason = 'tool_calls'
        try:
            if self.tool_error:
                raise self.tool_error
            has_custom = any(
                state['name'] in self.custom_tool_names
                for state in self.tools.values()
            )
            if has_custom and finish_reason not in ('stop', 'tool_calls', 'length'):
                raise CustomToolArgumentsError(
                    'Custom tool response ended without a complete tool turn.')
            if self.custom_tool_names and any(
                not state['name'] for state in self.tools.values()
            ):
                raise CustomToolArgumentsError(
                    'Upstream tool call has no complete tool name.')
            has_search = any(state['name'] in self.bridge.search_names for state in self.tools.values())
            if has_search and finish_reason not in ('stop', 'tool_calls', 'length'):
                raise ToolSearchArgumentsError('Tool search response ended without a complete tool turn.')
            if finish_reason == 'length' and has_search:
                pass  # Never execute a truncated discovery call.
            elif finish_reason == 'length' and has_custom:
                # A complete wrapper at a length stop is still incomplete and
                # must not be exposed as an executable custom call.
                for state in self.tools.values():
                    if state['name'] in self.custom_tool_names:
                        _custom_input(state['args'])
            elif finish_reason not in ('length', 'content_filter'):
                out += self._close_tools()
            if self.buffer_tool_events and finish_reason in ('length', 'content_filter'):
                for state in self.tools.values():
                    out += self._after_tool(state)
        except (CustomToolArgumentsError, ToolSearchArgumentsError) as exc:
            self.failed = True
            self.failure = {
                'code': 'invalid_tool_search_arguments' if isinstance(exc, ToolSearchArgumentsError)
                else 'invalid_custom_tool_arguments',
                'message': str(exc),
            }
            out.append(_event('response.failed', {
                'type': 'response.failed',
                'response': {
                    'id': self.resp_id,
                    'object': 'response',
                    'created_at': self.created_at,
                    'status': 'failed',
                    'model': self.model,
                    'output': self.items,
                    'error': self.failure,
                    'usage': _usage_object(self.usage),
                    **_response_echo(self.request),
                },
            }))
            return out

        if finish_reason == 'length':
            status, event_name = 'incomplete', 'response.incomplete'
            incomplete_details: dict | None = {'reason': 'max_output_tokens'}
        elif finish_reason == 'content_filter':
            status, event_name = 'incomplete', 'response.incomplete'
            incomplete_details = {'reason': 'content_filter'}
        else:
            status, event_name = 'completed', 'response.completed'
            incomplete_details = None

        response = {
            'id': self.resp_id,
            'object': 'response',
            'created_at': self.created_at,
            'status': status,
            'model': self.model,
            'output': self.items,
            'incomplete_details': incomplete_details,
            'error': None,
            'usage': _usage_object(self.usage),
        }
        response.update(_response_echo(self.request))
        out.append(_event(event_name, {
            'type': event_name,
            'response': response,
        }))
        return out


# SSE 解析缓冲上限（与 Anthropic 层同口径）：上游若持续吐不含换行的数据，
# 缓冲会一直长下去直至吃光内存。
MAX_SSE_BUFFER = 1 << 20


def _truncated_error() -> dict:
    return {'code': 'upstream_truncated', 'message': '上游响应在完成前中断。'}


async def _handle(request: Request) -> JSONResponse | StreamingResponse:
    """两个注册路径共用（`/v1/responses` 与 `/responses`）。"""
    body, err = await gateway._read_json_body(request)
    if err:
        return err

    model = body.get('model')
    if not isinstance(model, str) or not model.strip():
        return _failed('model 必须是字符串', 400, 'invalid_request_error', 'invalid_model')

    # 客户端原样的 Responses 请求体（快照要在 clamp_max_tokens 之前 —— 那一步
    # 会就地改 `max_output_tokens`，之后就看不出客户端原本要了多少）。
    client_body = tap_svc.snapshot(body)

    # 鉴权：与 gateway._authorize 同一套检查、同一顺序（含版本隔离与配额）
    # 映射先算：版本归属判的是**映射后**的实际模型名（issue #47）
    mapped = gateway._map_model(model)
    key, ip, auth_err = gateway._authorize(request, model, mapped=mapped, protocol='responses')
    if auth_err:
        return auth_err

    # 越界的 max_output_tokens 会被上游包装成 503（见 gateway.clamp_max_tokens
    # 的说明）；转换前压回上限，to_chat_request 拿到的就是已收敛的值。
    gateway.clamp_max_tokens(body)

    ua = request.headers.get('user-agent')
    stream = bool(body.get('stream'))
    try:
        bridge = _ToolBridge(body.get('tools'), body.get('input'))
        custom_tool_names = bridge.custom_names
        payload = to_chat_request(body, custom_tool_names, bridge)
    except Exception as exc:  # noqa: BLE001
        gateway._record(key, ip, model, mapped or '', 400, 0, 0, 0, ua, str(exc), False,
                        account_expected=False, protocol='responses')
        if isinstance(exc, _InvalidToolChoice):
            return _failed(str(exc), 400, 'invalid_request_error', 'invalid_tool_choice')
        return _failed(f'请求转换失败：{exc}', 400)

    if not payload.get('messages'):
        return _failed('input 为空：Responses 请求必须带 input 或 instructions',
                       400, 'invalid_request_error', 'empty_input')

    # 思考档位（issue #319）：与 chat 路径同口径，把**实际发往上游**的
    # reasoning_effort 记进请求日志。取转换后的 payload 而不是原始 body ——
    # Responses 的档位藏在 reasoning.effort 里，转换后才变成 reasoning_effort。
    effort = payload.get('reasoning_effort')
    effort = effort.strip()[:16] if isinstance(effort, str) and effort.strip() else None

    if mapped:
        payload['model'] = mapped
    gateway.pin_key_realm_model(payload, key)
    if stream:
        payload.setdefault('stream_options', {})
        if isinstance(payload['stream_options'], dict):
            payload['stream_options'].setdefault('include_usage', True)

    resp_id = 'resp_' + uuid.uuid4().hex[:24]
    # 上游按密钥解析（多上游 / 分组隔离）；绑定缺失或停用时明确报错，不回落。
    try:
        upstream = upstreamsvc.resolve_for_key(key)
    except upstreamsvc.UpstreamUnavailable as exc:
        gateway._record(key, ip, model, mapped or '', 503, 0, 0, 0, ua, str(exc), False,
                        account_expected=False, protocol='responses')
        return _failed(exc.public_message, 503, 'api_error', 'upstream_unavailable')
    url = f'{upstream["base_url"]}/v1/chat/completions'
    backfill = gateway._uses_default_account_log(upstream)
    # 转发头只构造一次：既给 httpx，也给抓包（双视角的一半）
    up_headers = gateway._upstream_headers(upstream)
    # 关联键：让上游的出站转储能精确对回这一轮（见 gateway 同名注释）
    # 关联键只服务抓包：关闭时不发这个头，交给上游自己按会话生成 32 位 ID。
    # 开着时也用 32 位 hex（与上游/官方客户端同形），16 位会改变出站头的形状。
    trace_id = uuid.uuid4().hex if tap_svc.enabled() else None
    if trace_id:
        up_headers['X-Trace-ID'] = trace_id
    started = time.time()
    await imagebudget.apply(payload)

    if not stream:
        try:
            async with grouppool.upstream_client(upstream, upstreamtimeout.read_timeout_seconds(), connect=5) as client:
                resp = await client.post(url, json=payload,
                                         headers=up_headers)
            latency = int((time.time() - started) * 1000)
            usage: dict = {}
            try:
                data = resp.json()
                if isinstance(data, dict) and isinstance(data.get('usage'), dict):
                    usage = data['usage']
            except Exception:  # noqa: BLE001
                data = None
            failure = gateway._http_failure(resp, data)
            if failure and failure.body is not data:
                data, usage = failure.body, {}
            status_code = failure.status if failure else resp.status_code
            error = failure.text[:500] if failure else None
            # 在落日志之前只翻译一次。否则上游的 HTTP 200 会掩盖翻译失败，
            # 还可能因再次翻译抛错为同一请求写入两条日志。
            client_doc = None
            if failure:
                result = _http_error_response(failure)
            else:
                try:
                    if not isinstance(data, dict):
                        raise _InvalidOutput('upstream_invalid_body', '上游返回了无法解析的响应。')
                    client_doc = to_responses_object(data, model, resp_id, custom_tool_names, bridge,
                                                     body.get('parallel_tool_calls'), request=body)
                    result = JSONResponse(client_doc)
                except (_InvalidOutput, CustomToolArgumentsError, ToolSearchArgumentsError) as exc:
                    if isinstance(exc, _InvalidOutput):
                        code = exc.code
                    elif isinstance(exc, ToolSearchArgumentsError):
                        code = 'invalid_tool_search_arguments'
                    else:
                        code = 'invalid_custom_tool_arguments'
                    status_code = 502
                    result = _failed(str(exc), status_code, 'api_error', code)
                    error = result.body.decode()
            # 整份 usage 交过去（而不是只取 credit）：扣费与提示词缓存三段
            # 都在这一份里，分开取就会出现「某条协议缓存永远是空的」（issue #69）。
            gateway._record(
                key, ip, model, mapped or '', status_code,
                _as_int(usage.get('prompt_tokens')), _as_int(usage.get('completion_tokens')),
                latency, ua, error, False,
                usage=usage, effort=effort, protocol='responses',
                **gateway._account_fields(resp, failure, backfill=backfill),
            )
            tap_svc.capture(
                body=client_body, headers=request.headers.items(), key=key, ua=ua,
                path='/v1/responses', protocol='responses',
                status=status_code, latency_ms=latency, stream=False,
                payload=data, usage=usage,
                error=error,
                upstream_body=payload, upstream_headers=up_headers,
                trace_id=trace_id, client_response=client_doc,
            )
            return result
        except Exception as exc:  # noqa: BLE001
            diagnostic = gateway._upstream_diagnostic(exc, upstream)
            latency = int((time.time() - started) * 1000)
            gateway._record(key, ip, model, mapped or '', 502, 0, 0, latency, ua, diagnostic, False,
                            account_expected=backfill and gateway._account_expected_after_error(exc), protocol='responses')
            tap_svc.capture(
                body=client_body, headers=request.headers.items(), key=key, ua=ua,
                path='/v1/responses', protocol='responses', status=502,
                latency_ms=latency, stream=False, error=diagnostic,
                upstream_body=payload, upstream_headers=up_headers, trace_id=trace_id,
            )
            return _failed(gateway._UPSTREAM_UNAVAILABLE, 502)

    # ── 流式 ──
    client = grouppool.upstream_client(upstream, upstreamtimeout.read_timeout_seconds(), connect=5)
    try:
        req = client.build_request('POST', url, json=payload,
                                   headers=up_headers)
        resp = await client.send(req, stream=True)
    except Exception as exc:  # noqa: BLE001
        diagnostic = gateway._upstream_diagnostic(exc, upstream)
        await client.aclose()
        latency = int((time.time() - started) * 1000)
        gateway._record(key, ip, model, mapped or '', 502, 0, 0, latency, ua, diagnostic, True,
                        account_expected=backfill and gateway._account_expected_after_error(exc), protocol='responses')
        return _failed(gateway._UPSTREAM_UNAVAILABLE, 502)


    # 上游直接报错：**开流之前**用真实状态码回掉。
    # 若开始流式（HTTP 200 已定），状态码就没法再改了——错误只能裹进事件里，
    # 而客户端会把「流正常结束」当成成功，错误就显得像「空回答」。
    failure, chunks = await gateway._stream_handshake(resp, client, limit=MAX_SSE_BUFFER)
    if failure:
        latency = int((time.time() - started) * 1000)
        gateway._record(key, ip, model, mapped or '', failure.status, 0, 0, latency, ua,
                        failure.text[:500], True, effort=effort, protocol='responses',
                        **gateway._account_fields(resp, failure, backfill=backfill))
        return _http_error_response(failure)

    account_fields = gateway._account_fields(resp, backfill=backfill)
    # 抓包用的原始流缓冲（`pending` 会被逐行消费，拼不出完整响应，同 gateway）
    raw_stream = tap_svc.RawStream()
    # 回给客户端的那条流（Responses 事件）。`raw_stream` 是上游 OpenAI 形态，
    # 这一份才是客户端手里的报文。
    client_stream = tap_svc.RawStream()

    async def gen():
        pending = ''
        events = streamdecode.SSEEvents(MAX_SSE_BUFFER)
        translator = _StreamTranslator(
            model, resp_id, custom_tool_names=custom_tool_names, bridge=bridge,
            defer_finish=True, request=body)
        error_text: str | None = None
        stream_error = None
        first_token_ms: int | None = None
        # 首帧延迟：第一个**带负载的 `data:` 帧**到达时刻（不区分 role/推理/正文）。
        # 与首字分开记，口径见 `gateway._has_data_frame` / `gateway._record`。
        first_frame_ms: int | None = None
        # chunk 边界可能把 `data:` 行切开，留一段残片跨块判定（见 gateway 同名注释）。
        first_frame_buf = ''
        # 内容空闲看门狗（issue #485）：按「距上一个数据帧」计时，保活帧
        # （SSE 注释）不续命。按数据帧而不是按正文 delta，是为了别误杀
        # 长时间只有 tool_calls 增量的合法流。
        # 断开时走下面既有的 response.failed 收尾。
        idle_limit = config.STREAM_IDLE_TIMEOUT
        last_activity_at = time.monotonic()
        read_failed = False
        single_message = False

        async def read_body():
            """保留真实 SSE。兼容请求流式但返回一次性 Chat JSON 的上游。"""
            nonlocal read_failed, single_message
            headers = getattr(resp, 'headers', {}) or {}
            mime = str(headers.get('content-type', '')).partition(';')[0].strip().lower()
            check_json = mime == 'application/json' or mime.endswith('+json')
            raw = bytearray()
            try:
                async for part in chunks:
                    if check_json and not raw:
                        head = part.lstrip()
                        if not head:
                            continue
                        check_json = head.startswith(b'{')
                    if not check_json:
                        yield part
                    elif len(raw) + len(part) <= MAX_SSE_BUFFER:
                        raw.extend(part)
                    else:
                        read_failed = True
                        return
            except (httpx.HTTPError, OSError):
                # 保留流中已经收到的错误帧。取消任务和客户端断开仍由外层处理。
                read_failed = True
                return
            if raw:
                try:
                    doc = json.loads(raw)
                    frame = json.dumps(doc, ensure_ascii=False, separators=(',', ':')).encode()
                except (ValueError, RecursionError):
                    read_failed = True
                    return
                choices = doc.get('choices')
                single_message = (isinstance(choices, list) and bool(choices)
                                  and isinstance(choices[0], dict)
                                  and isinstance(choices[0].get('message'), dict))
                yield b'data: ' + frame + b'\n\n'

        try:
            async for piece in streamdecode.translated_chunks(read_body()):
                if await request.is_disconnected():
                    error_text = gateway.CLIENT_DISCONNECTED
                    return
                raw_stream.feed(piece)
                # 首帧打点：只记一次；与 last_activity_at 是两个独立变量，
                # 不存在互相覆盖（一个记首次到达，一个记最近活跃）。
                if first_frame_ms is None:
                    first_frame_buf += piece
                    if gateway._has_data_frame(first_frame_buf):
                        first_frame_ms = int((time.time() - started) * 1000)
                        first_frame_buf = ''
                    elif '\n' in first_frame_buf:
                        first_frame_buf = first_frame_buf.rsplit('\n', 1)[1]
                if streamdecode.has_data_activity(pending, piece):
                    last_activity_at = time.monotonic()
                if idle_limit > 0 and time.monotonic() - last_activity_at > idle_limit:
                    error_text = 'upstream idle for %ds without content' % idle_limit
                    break
                pending += piece

                if len(pending) > MAX_SSE_BUFFER:
                    logger.warning('SSE 缓冲超过 %d 字节仍未见换行，中止转发', MAX_SSE_BUFFER)
                    error_text = '上游响应异常：数据流缺少分隔'
                    break

                while '\n' in pending:
                    line, pending = pending.split('\n', 1)
                    if line.strip().startswith('event:') and line.partition(':')[2].strip() == 'error':
                        # 即使后续 data 只带有非结构化文本，也不能以成功收尾。
                        # 若能解析出具体错误，优先采用下方的脱敏分类。
                        read_failed = True
                    partial = bool(events.parts)
                    parsed = events.line(line)
                    if events.overflow:
                        error_text = '上游响应异常：数据流事件超限'
                        break
                    if not parsed:
                        # 半条 JSON 可能是 finish_reason 后的失败帧。保留这个事实，
                        # 但仍优先处理后面能明确分类的错误。合法的多行事件继续等。
                        if not events.parts and (partial or line.strip().startswith('data:')
                                                 and line.partition(':')[2].lstrip().startswith('{')):
                            read_failed = True
                        if events.done:
                            break
                        continue
                    obj, _ = parsed

                    # 上游可能**中途**回 error 帧（形如 {"error":{...}}，无 choices）
                    err_obj = gateway._stream_event_error(obj, getattr(resp, 'headers', None))
                    if not err_obj and obj.get('type') == 'error':
                        err_obj = {'code': 'upstream_error', 'message': '上游流式请求失败。'}
                    if err_obj:
                        err = obj.get('error')
                        if (err_obj['code'] == 'upstream_error' and isinstance(err, dict)
                                and err.get('code') == 'upstream_truncated'):
                            err_obj = _truncated_error()
                        stream_error = err_obj
                        msg = err_obj.get('message')
                        error_text = str(msg if msg else err_obj)[:500]
                        # 带上上游的 gateway_hint（可执行建议）。收尾时以
                        # response.failed 的 error.message 发给客户端，那里只有
                        # 一个 message 字段位，丢掉它就等于建议消失。
                        mid_hint = None if err_obj.get('type') else gateway._error_hint(obj)
                        if mid_hint:
                            error_text = f'{error_text}（{mid_hint}）'[:500]
                        break

                    for event in translator.feed(obj):
                        client_stream.feed(event.decode('utf-8', 'ignore'))
                        yield event

                    if translator.saw_content and first_token_ms is None:
                        first_token_ms = int((time.time() - started) * 1000)

                if error_text or events.done:
                    break

            if not error_text:
                stream_error = translator.stream_error(
                    done=events.done or single_message, read_failed=read_failed or bool(events.parts))
                if stream_error:
                    error_text = stream_error['message']
            if error_text:
                # 收尾事件已发出就不能再报错了（客户端已按成功处理），所以
                # 先发终止事件之外的失败事件、**不**走 finish()
                if not translator.started:
                    for event in translator._created():
                        client_stream.feed(event.decode('utf-8', 'ignore'))
                        yield event
                failed_event = _event('response.failed', {
                    'type': 'response.failed',
                    'response': {
                        'id': resp_id,
                        'object': 'response',
                        'created_at': translator.created_at,
                        'status': 'failed',
                        'model': model,
                        'output': translator.items,
                        'error': {'code': stream_error['code'] if stream_error else 'upstream_error',
                                  'message': error_text, **gateway._stream_error_fields(stream_error)},
                    },
                })
                client_stream.feed(failed_event.decode('utf-8', 'ignore'))
                yield failed_event
            else:
                for event in translator.finish(None, force=True):
                    client_stream.feed(event.decode('utf-8', 'ignore'))
                    yield event
        except (httpx.HTTPError, OSError):
            error_text = '上游响应读取失败'
            raise
        except (asyncio.CancelledError, GeneratorExit):
            # 客户端断开：Starlette 取消响应任务（CancelledError），或流被提前
            # aclose（GeneratorExit）。都不是上游故障，而是客户端先走了。
            if error_text is None:
                error_text = gateway.CLIENT_DISCONNECTED
            raise
        finally:
            with gateway._shielded_cleanup():
                await resp.aclose()
                await client.aclose()
                latency = int((time.time() - started) * 1000)
                if error_text == gateway.CLIENT_DISCONNECTED and stream_error is None:
                    logger.warning(
                        '客户端断开连接，已中止转发并关闭上游连接（model=%s，耗时 %dms）',
                        model, latency)
                # token 用量必须从 translator 攒下的 usage 取（上游在末帧给）。
                #
                # 此前这里 pt/ct 写死 0 —— 后果是走 /v1/responses 的流式请求在
                # 「请求日志」与「用量统计」里 token 恒为 0（issue #41：客户端
                # Hermes 的消耗完全看不见）。当时 credit 却已经从同一个 usage 取了，
                # 属于「值拿到了却没用上」——与本文件其它几处修过的同类问题一样。
                usage = translator.usage if isinstance(translator.usage, dict) else {}
                log_status, error_text = gateway._stream_log_result(
                    resp.status_code, error_text, stream_error or translator.failure,
                    getattr(resp, 'wb_stream_error', ''))
                gateway._record(
                    key, ip, model, mapped or '', log_status,
                    _as_int(usage.get('prompt_tokens')),
                    _as_int(usage.get('completion_tokens')),
                    latency, ua, error_text, True,
                    usage=usage, first_token=first_token_ms, first_frame=first_frame_ms,
                    effort=effort, protocol='responses', **account_fields,
                )
                tap_svc.capture(
                    body=client_body, headers=request.headers.items(), key=key, ua=ua,
                    path='/v1/responses', protocol='responses', status=log_status,
                    latency_ms=latency, first_token_ms=first_token_ms, stream=True,
                    text=(None if events.overflow or (stream_error or {}).get('code') in upstreamerrors.REQUEST_MESSAGES
                          else raw_stream.text()),
                    usage=usage, error=error_text,
                    upstream_body=payload, upstream_headers=up_headers,
                    trace_id=trace_id, client_response=client_stream.text() or None,
                )

    return StreamingResponse(gen(), status_code=200, media_type='text/event-stream')


@router.post('/v1/responses')
async def responses_v1(request: Request):
    """OpenAI Responses API（SDK 的 baseURL 带 `/v1` 时走这里）。"""
    return await _handle(request)


@router.post('/responses')
async def responses_root(request: Request):
    """OpenAI SDK 的 `responses.create` 是 `{baseURL}/responses`：
    baseURL 只填到域名（不含 `/v1`）时走的是这条路径。"""
    return await _handle(request)
