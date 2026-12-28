"""模型目录：给「模型中心」页提供带细节的模型清单。

数据来源分两级，UI 会如实标注当前用的是哪一级：

  1. **腾讯模型接口**（首选）：用本地账号直连腾讯，能拿到显示名（`name`）、
     真实上下文（maxInputTokens）、最大输出、以及**推理档位**
     （`reasoning.supportedEfforts`）。这些字段上游的 `/v1/models` 会丢掉。
  2. **上游 /v1/models**（回退）：只给 id / 上下文 / 最大输出。腾讯接口调不通
     （账号全过期、网络问题）时用这一级，保证页面不空白。

为什么需要缓存：每次进页面都打腾讯接口既慢又容易被风控。这里缓存 5 分钟，
并在失败时做短暂的负缓存，避免连续失败时反复重试。

安全：不返回任何凭据；只暴露模型元数据。
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
import time

from .. import config
from . import modelpromotions, native_modality, tencent, wb2api
from .media_model_fallback import builtin_media_models
from .realm import GLOBAL, routable_realm

# 成功缓存 5 分钟：模型清单变化很慢，没必要每次进页面都打腾讯
_TTL_OK = 300
# 失败负缓存 60 秒：避免连续失败时反复重试（尤其账号全过期时）
_TTL_FAIL = 60

# 缓存**按版本分键**：国内版与国际版的模型清单完全不同，若共用一份，
# 后拉取的那个会把前一个覆盖掉（两个版本的模型无法共存）。
_cache: dict[str, dict] = {}
# 同一事件循环、同一版本的并发目录请求共用一次取数，避免缓存失效时惊群。
# 同步路由在工作线程自建事件循环。换号或改线路使缓存失效后同样不能复用旧任务。
_inflight: dict[tuple[str, int, int], asyncio.Task] = {}


def _slot(realm: str) -> dict:
    return _cache.setdefault(realm, {'at': 0.0, 'ttl': 0, 'payload': None})


# 系列归属：腾讯接口不返回，这里按模型 id 的前缀做**命名约定推导**。
# 仅为便于分组浏览，UI 上会标明是推导值；认不出的一律归入「其他」，
# 不做猜测性归类。
_SERIES_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (('glm',), '智谱 GLM'),
    (('deepseek',), 'DeepSeek'),
    (('kimi', 'moonshot'), 'Kimi'),
    (('minimax',), 'MiniMax'),
    (('hy', 'hunyuan'), '腾讯混元'),
    (('auto',), '自动选择'),
)


def series_of(model_id: str) -> str:
    """按 id 前缀推导系列名。认不出返回「其他」。"""
    mid = (model_id or '').lower()
    for prefixes, label in _SERIES_RULES:
        if mid.startswith(prefixes):
            return label
    return '其他'


def _generation_kind(model: dict) -> str:
    """统一目录条目的生成类型；聊天模型返回空串。"""
    raw = str(model.get('generation_kind') or '').strip().lower()
    if raw in ('image', 'video'):
        return raw
    if model.get('video_generation') is True:
        return 'video'
    if model.get('image_generation') is True:
        return 'image'
    modalities = model.get('modalities')
    if isinstance(modalities, dict):
        output = modalities.get('output')
        if isinstance(output, list):
            lowered = {str(x).strip().lower() for x in output}
            if 'video' in lowered:
                return 'video'
            if 'image' in lowered:
                return 'image'
    tags = model.get('tags')
    return tencent.generation_kind_of(
        str(model.get('id') or ''), tags if isinstance(tags, (list, tuple)) else [])


def _merge_builtin_media(items: list[dict], realm: str) -> tuple[list[dict], int]:
    """腾讯没下发某一类媒体模型时，用客户端随包内置条目补上这一类。

    顺序照官方客户端：先看配置目录里有没有对应标签的模型，有就用目录里的；
    一条都没有才落到随包 `product.json` 的内置模型——官方把它当最后的兜底，
    正常账号走不到，所以腾讯已经下发了生图（或视频）模型时不再往里塞内置条目，
    免得把没在目录里出现的模型摆给用户选。

    远端条目优先：同 id 不覆盖，避免用静态元数据盖掉账号实际可用的名称或能力。
    返回 ``(合并后的清单, 使用兜底元数据的条目数)``。
    """
    out = list(items)
    by_id = {str(m.get('id') or ''): m for m in out if isinstance(m, dict)}
    builtins = builtin_media_models(realm)
    added = 0
    # 第一遍：同 id 的远端条目只补它缺的元数据，不覆盖远端已经给出的类型与能力。
    for builtin in builtins:
        existing = by_id.get(str(builtin.get('id') or ''))
        if existing is None or _generation_kind(existing):
            continue
        # 远端可能只给了 id、没带 tags/videoGeneration。
        enriched = False
        for field in ('name', 'tags', 'modalities', 'videoGeneration'):
            if not existing.get(field) and builtin.get(field) is not None:
                existing[field] = deepcopy(builtin[field])
                enriched = True
        if enriched:
            added += 1
    # 第二遍：某一类（生图 / 视频）远端一条都没给，才补这一类的内置模型。
    delivered = {_generation_kind(m) for m in out if isinstance(m, dict)}
    for builtin in builtins:
        mid = str(builtin.get('id') or '')
        if not mid or mid in by_id or _generation_kind(builtin) in delivered:
            continue
        out.append(builtin)
        by_id[mid] = builtin
        added += 1
    return out, added


def _load_token(acct: dict) -> str:
    """列表与实际请求之间可能发生换号、停用、续期或改线路。核对后再使用同一份凭证。"""
    from . import accountrisk

    filename = str(acct.get('file') or '')
    uid = str(acct.get('uid') or '').strip()
    if not uid or not filename.endswith('.json') or acct.get('disabled_by_panel'):
        return ''
    try:
        raw = wb2api.read_account_file(filename)
        if routable_realm(raw) != acct.get('realm'):
            return ''
        if 'account_revision' in acct:
            revision = wb2api.account_revision(config.AUTH_DIR / filename)
            if not revision or revision != acct['account_revision']:
                return ''
        profile = raw.get('account', raw) or {}
        auth = raw.get('auth') or {}
        current = {
            'uid': profile.get('uid') or raw.get('uid'),
            'enterprise_id': profile.get('enterpriseId') or raw.get('enterpriseId') or raw.get('enterprise_id'),
            'domain': auth.get('domain') or raw.get('domain'),
            'proxy': raw.get('proxy'),
            'proxy_session': raw.get('proxy_session'),
        }
        if any(str(value or '') != str(acct.get(field) or '') for field, value in current.items()):
            return ''
        if current['proxy'] and config.route_session_name(
                {**current, 'nickname': profile.get('nickname')}) != config.route_session_name(acct):
            return ''
        expiry = wb2api.account_expiry(auth.get('expiresAt') or raw.get('expiresAt') or raw.get('expires_at'))
        if (expiry <= time.time() or expiry != acct.get('expires_at')
                or wb2api.account_expiry(raw.get('refresh_succeeded_at')) != acct.get('refresh_succeeded_at', 0)):
            return ''
        if (uid in wb2api._session_dead_cached(config.AUTH_DIR)
                or accountrisk.paused_cached(uid, config.AUTH_DIR)):
            return ''
        token = auth.get('accessToken') or raw.get('accessToken') or raw.get('access_token')
        return token.strip() if isinstance(token, str) else ''
    except Exception:  # noqa: BLE001
        return ''


# ── 推理档位静态兜底表（按版本分表，镜像上游 effort_catalog.go）──
#
# 来源：上游 2026-09-15 PR #92 引入的产品级兜底表（其注释注明照抄官方参考仓库
# 的 CODEBUDDY_FALLBACK_MODELS / WORKBUDDY_FALLBACK_MODELS）。腾讯接口对部分
# 模型不返回 supportedEfforts，而官方客户端确实支持多档强度——只依赖远端会让
# 模型中心显示「不支持推理」，与真实能力不符（用户报的 issue #8）。
#
# **两个版本的表绝不混用**：同一模型在两个版本下的档位可能不同
# （deepseek-v4.1-flash：国内版 low/high/max，国际版 high/max）。
# 这张表是「远端没给时的兜底」，远端给了就以远端为准（见 _decorate）。
#
# _EFFORT_EXTEND 是**产品能力已更新、模型接口元数据还没跟上**时的补档：
# 2026-10 issue #238，国际版官方客户端已能选 Max，但模型接口仍只回 high。
# 只在远端/兜底已有档位时追加，不会给未知模型凭空造档位。
_EFFORT_FALLBACK: dict[str, dict[str, dict]] = {
    'cn': {
        'deepseek-v4-flash': {'efforts': ['low', 'high', 'max']},
        'deepseek-v4.1-flash': {'efforts': ['low', 'high', 'max'], 'default': 'high'},
        'deepseek-v4-pro': {'efforts': ['low', 'high', 'xhigh'], 'default': 'high'},
        'hy4-preview': {'efforts': ['high'], 'default': 'high'},
        'hy4-preview-x': {'efforts': ['high']},
        'hy3': {'efforts': ['low', 'high'], 'default': 'high'},
        'hy3-x': {'efforts': ['low', 'high'], 'default': 'high'},
        'glm-5.3': {'efforts': ['low', 'high', 'max'], 'default': 'high'},
        'glm-5.3-flash': {'efforts': ['low', 'high', 'max'], 'default': 'high'},
        'glm-5.2': {'efforts': ['high', 'xhigh'], 'default': 'high'},
        'glm-5.1': {'efforts': ['medium']},
        'glm-5v-turbo': {'efforts': ['medium']},
        'kimi-k3-1': {'efforts': ['medium']},
        'kimi-k2.7': {'efforts': ['medium']},
        'kimi-k2.6': {'efforts': ['medium']},
        'minimax-m3': {'efforts': ['medium']},
    },
    'global': {
        'fast-model': {'efforts': ['medium']},
        'balanced-model': {'efforts': ['medium']},
        'primary-model': {'efforts': ['high']},
        'hy4-preview-f': {'efforts': ['high'], 'default': 'high'},
        'hy3': {'efforts': ['low', 'high'], 'default': 'high'},
        'deepseek-v4.1-flash': {'efforts': ['high', 'max'], 'default': 'high'},
        'gpt-6-astra': {'efforts': ['low', 'medium', 'high', 'xhigh', 'max'], 'default': 'high'},
        'gpt-5.6-sol': {'efforts': ['low', 'medium', 'high', 'xhigh', 'max'], 'default': 'high'},
        'gpt-5.6-terra': {'efforts': ['low', 'medium', 'high', 'xhigh', 'max'], 'default': 'high'},
        'gpt-5.6-luna': {'efforts': ['low', 'medium', 'high', 'xhigh', 'max'], 'default': 'high'},
        'gpt-5.5': {'efforts': ['low', 'medium', 'high', 'xhigh'], 'default': 'high'},
        'gpt-5.4': {'efforts': ['low', 'medium', 'high', 'xhigh'], 'default': 'high'},
        'gpt-5.3-codex': {'efforts': ['medium']},
        'gemini-3.5-flash': {'efforts': ['medium']},
        'glm-5.3': {'efforts': ['low', 'high', 'max'], 'default': 'high'},
        'glm-5.2': {'efforts': ['high', 'xhigh'], 'default': 'high'},
        'kimi-k3': {'efforts': ['medium']},
        'kimi-k2.6': {'efforts': ['medium']},
    },
}

_EFFORT_EXTEND: dict[str, dict[str, list[str]]] = {
    # issue #238：官方客户端已可选 Max，接口 supportedEfforts 仍为 ['high']。
    'global': {'deepseek-v4.1-flash': ['max']},
}


def _decorate(items: list[dict], realm: str = 'cn') -> list[dict]:
    """规范化模型条目，并按三级规则补齐推理档位。

    三级（镜像上游 `EffortListing`，2026-09-15 PR #92 引入）：
      1. 远端返回了档位 → 用它（权威）；
      2. 远端没有 → 用**产品级静态兜底表**（按 realm 分表，见 _EFFORT_FALLBACK）；
      3. 两者皆无 → 空数组（界面显示「—」，不编造）。

    为什么必须有第 2 级：腾讯接口对部分模型（如 deepseek-v4.1-flash）不返回
    supportedEfforts，而官方客户端确实支持多档强度。只依赖远端会让模型中心
    显示「不支持推理」，与真实能力不符（用户报的 issue #8 即此）。

    兜底表**按版本分表且不混用**：同一模型在两个版本下的档位可能不同
    （deepseek-v4.1-flash：国内版三档、国际版 high/max），混用会把国际版
    显示成支持国内版的档位。

    远端元数据滞后于产品客户端时，`_EFFORT_EXTEND` 在已有档位上补差
    （issue #238）；只在 efforts 非空时追加，避免给未知模型造档位。
    """
    out = []
    for m in items:
        mid = str(m.get('id') or '')
        if not mid:
            continue
        remote = [str(x) for x in (m.get('efforts') or []) if x]
        default = str(m.get('default_effort') or '').strip()
        if remote:
            efforts, eff_default = remote, default
        else:
            cap = _EFFORT_FALLBACK.get(realm, {}).get(mid)
            efforts = list(cap['efforts']) if cap else []
            eff_default = str(cap.get('default') or '') if cap else ''
        if efforts:
            for extra in _EFFORT_EXTEND.get(realm, {}).get(mid, ()):
                if extra not in efforts:
                    efforts.append(extra)
        # 默认档必须在支持列表内才有效（镜像上游的 containsEffort 校验）
        if eff_default and eff_default not in efforts:
            eff_default = ''
        generation_kind = _generation_kind(m)
        modalities = m.get('modalities') if isinstance(m.get('modalities'), dict) else None
        out.append({
            'id': mid,
            'generation_kind': generation_kind,
            'image_generation': generation_kind == 'image',
            'video_generation': generation_kind == 'video',
            'modalities': modalities,
            # 视频模型能力（官方 videoGeneration）：生视频台据此给真实选项，而不是猜。
            # 直连腾讯时条目上已是解析好的 `video_capability`；回退到上游 /v1/models 时
            # 条目可能原样带着 `videoGeneration`，这里一并认，免得两种来源表现不同。
            'video_capability': (m.get('video_capability')
                                 if isinstance(m.get('video_capability'), dict)
                                 else tencent.video_capability_of(m)),
            # 官方客户端的默认视频模型（/v3/config 的 defaultVideoModel）。
            'is_default_video': m.get('is_default_video') is True,
            **native_modality.describe(mid),
            'name': m.get('name') or '',
            'context_length': int(m.get('context_length') or 0),
            'max_output_tokens': int(m.get('max_output_tokens') or 0),
            'efforts': efforts,
            'series': series_of(mid),
            # 默认推理档位；空 = 未声明（由上游自行回退到硬编码默认）
            'default_effort': eff_default,
            # 平台图片输入声明保留 true/false/unknown 与官方来源冲突。
            'supports_images': m.get('supports_images') if type(m.get('supports_images')) is bool else None,
            'image_input_conflict': m.get('image_input_conflict') is True,
            'image_input_sources': dict(m.get('image_input_sources') or {}),
            # ── 上游 2026-09-15 补齐的目录字段 ──
            # 模型描述（腾讯的 descriptionZh，中文）
            'description': str(m.get('description') or ''),
            # 积分倍率（如 "x0.05"）：同一 prompt 在不同模型上的扣费倍率，
            # 用户据此挑更省的模型。仅展示，不参与选号（与上游口径一致）。
            'credits': str(m.get('credits') or ''),
            'vendor': str(m.get('vendor') or ''),
            'tags': list(m.get('tags') or []),
            'is_default': bool(m.get('is_default')),
            'supports_reasoning': bool(m.get('supports_reasoning')),
            'supports_tool_call': bool(m.get('supports_tool_call')),
            'only_reasoning': bool(m.get('only_reasoning')),
            'reasoning_summary': str(m.get('reasoning_summary') or ''),
        })
    return out


def _unavailable(errors: list[str]) -> dict:
    return {'models': [], 'source': 'none', 'source_label': '暂无可用的模型数据来源',
            'via': '', 'errors': errors}


def _present(result: dict, now: float) -> dict:
    """只将当前有效的展示字段返回给客户端，不在缓存或模型价格上原地修改。"""
    out = dict(result)
    rules = out.pop('_promotion_rules', None)
    if rules:
        out['models'] = [
            {**m, **modelpromotions.active(rules[m['id']], now)} if m['id'] in rules else m
            for m in result['models']
        ]
    return out


async def catalog(realm: str = 'cn', force: bool = False) -> dict:
    """返回**指定版本**的模型清单与统计。结果带 source / fetched_at 等元信息。

    realm 区分国内版与国际版：两边的模型几乎不重叠（国际版以 gpt-* 等为主），
    必须分开取、分开缓存，否则会互相覆盖。
    """
    if routable_realm({'realm': realm}) != realm:
        return dict(_unavailable(['该版本已停用，未请求模型目录']), cached=False, cache_age=0)
    slot = _slot(realm)
    now = time.time()
    # 手动刷新也遵守服务端等待时间，避免多个入口持续重试同一份目录。
    if slot['payload'] is not None and (
        now < slot.get('retry_until', 0) or (not force and now - slot['at'] < slot['ttl'])
    ):
        out = _present(slot['payload'], now)
        out['cached'] = True
        out['cache_age'] = int(now - slot['at'])
        return out

    loop = asyncio.get_running_loop()
    key = (realm, id(loop), id(slot))
    task = _inflight.get(key)
    if task is None:
        task = asyncio.create_task(_refresh_catalog(realm, force, slot, key))
        _inflight[key] = task
    result = await asyncio.shield(task)
    return dict(_present(result, time.time()), cached=False, cache_age=0)


async def _refresh_catalog(realm: str, force: bool, slot: dict, key: tuple[str, int, int]) -> dict:
    """把写缓存和清理放在共享任务里，即使等候者已超时也不遗留过期结果。"""
    try:
        if _cache.get(realm) is not slot:
            return _unavailable(['目录已失效，请重新获取'])
        result = await _build(realm, force=force)
        if routable_realm({'realm': realm}) != realm:
            return _unavailable(['该版本已停用，已丢弃目录结果'])
        if _cache.get(realm) is not slot:
            return _unavailable(['目录已失效，请重新获取'])
        slot.update({
            'at': time.time(),
            'ttl': _TTL_OK if result.get('source') == 'tencent' and not result.get('partial') else _TTL_FAIL,
            'payload': result,
        })
        return result
    finally:
        _inflight.pop(key, None)


async def _build(realm: str, force: bool = False) -> dict:
    """依次尝试：腾讯接口（多个账号）→ 上游 /v1/models。

    候选账号**只取该版本的**——否则可能拿国际版账号去问国内版端点
    （或反过来），既取不到模型也平白多一次失败。
    """
    errors: list[str] = []
    slot = _slot(realm)
    # 只对普通可用性故障保留原来的候选上限，明确拒绝或要求等待时立即停止。
    try:
        rows = [a for a in wb2api.list_auth_accounts() if a.get('realm') == realm]
        candidates = [
            a for a in rows
            if not a.get('realm_unavailable')
            and not a.get('disabled_by_panel') and not a.get('invalid_reason')
            and not a.get('is_expired') and a.get('remain_seconds', 0) > 0
        ]
        candidates.sort(key=lambda a: a.get('remain_seconds', 0), reverse=True)
    except Exception:  # noqa: BLE001
        return _unavailable(['读取本地账号失败'])
    if not candidates:
        errors.append(f'没有可用的{"国际版" if realm == "global" else "国内版"}账号')
        if any(a.get('proxy') or a.get('realm_unavailable') or a.get('disabled_by_panel')
               or a.get('invalid_reason') for a in rows):
            return _unavailable(errors)

    retry_after = 0
    attempted = False

    def on_failure(status: int, signal: str, wait: int | None) -> None:
        nonlocal retry_after
        retry_after = max(retry_after, _TTL_FAIL, wait or 0)

    for acct in candidates[:3]:
        token = _load_token(acct)
        if not token:
            continue
        attempted = True
        notes: list[str] = []
        promotion_rules: dict = {}

        def current(account=acct, expected=token) -> bool:
            return _cache.get(realm) is slot and _load_token(account) == expected

        ok, data = await tencent.fetch_models(
            {'access_token': token, 'realm': realm,
             'domain': acct.get('domain', ''),
             'proxy': acct.get('proxy', ''),
             'proxy_session': config.route_session_name(acct)},
            include_generation=True,
            notes=notes,
            on_failure=on_failure,
            promotion_rules=promotion_rules,
            current=current,
        )
        if not current():
            return _unavailable(['查询期间账号或线路已变化，请重新获取模型目录'])
        if retry_after:
            slot['retry_until'] = max(slot.get('retry_until', 0), time.time() + retry_after)
            errors.append(f'模型服务拒绝请求或暂不可用，请在 {retry_after} 秒后重试')
            if not ok or not isinstance(data, list) or not data:
                return _unavailable(errors)
        if ok and isinstance(data, list) and data:
            merged, builtin_added = _merge_builtin_media(data, realm)
            return {
                'models': _decorate(merged, realm),
                'source': 'tencent',
                'source_label': ('腾讯模型接口 + 客户端内置媒体模型兜底'
                                 if builtin_added else
                                 '腾讯模型接口（含显示名与推理档位）'),
                'via': acct.get('nickname') or acct.get('uid') or '',
                'errors': errors + notes,
                'partial': bool(retry_after or notes),
                '_promotion_rules': promotion_rules,
            }
        if acct.get('proxy'):
            return _unavailable(['账号绑定线路的模型查询失败，请检查线路'])
        errors.append(f'{acct.get("nickname") or acct.get("uid")} 的模型查询失败')

    if candidates and not attempted:
        return _unavailable(['可查询模型的账号已变更或暂停，请稍后重试'])

    # 回退：上游 /v1/models（字段少，但至少保证页面有内容）。
    # 注意上游的清单里带 `cn:` / `global:` 前缀，必须按版本挑出属于本版本的那些，
    # 否则两个版本的模型会混在一页里。
    ok, data = await wb2api.get_models()
    if ok:
        items = data if isinstance(data, list) else (
            data.get('data') if isinstance(data, dict) else None
        )
        if isinstance(items, list) and items:
            picked = [_strip_realm_prefix(m) for m in items if _belongs(m, realm)]
            picked = [_map_upstream_model_fields(m) for m in picked if m.get('id')]
            if picked:
                merged, builtin_added = _merge_builtin_media(picked, realm)
                return {
                    'models': _decorate(merged, realm),
                    'source': 'upstream',
                    'source_label': ('上游 /v1/models + 客户端内置媒体模型兜底'
                                     if builtin_added else
                                     '上游 /v1/models（无显示名；推理档位取上游透出值）'),
                    'via': 'workbuddy2api',
                    'errors': errors,
                }
            errors.append(f'上游清单里没有{"国际版" if realm == "global" else "国内版"}条目')
    else:
        errors.append(f'上游 /v1/models 失败: {data}')

    return _unavailable(errors)


# 上游 /v1/models 的字段名 → 我们内部统一的字段名。
# 上游 2026-09-15 起大幅补齐了这些字段（PR 见其 commit 318182a/31e3b45/b67f061），
# 此前 /v1/models 只有 id/context_length/max_output_tokens，所以我们才要直连腾讯。
_UPSTREAM_FIELD_MAP = {
    'reasoning_supported_efforts': 'efforts',
    'reasoning_default_effort': 'default_effort',
    'reasoning_summary': 'reasoning_summary',
}


def _map_upstream_model_fields(m: dict) -> dict:
    """把上游 `/v1/models` 的字段名映射成我们内部统一的形状。

    两处来源不同、名字不同，必须在入口处收敛，否则 _decorate 要认两套命名：
      * 推理档位：上游叫 `reasoning_supported_efforts`（它的命名），
        腾讯接口叫 `reasoning.supportedEfforts`（我们直连时解析出来的）；
      * 其余字段（name/description/credits/tags/vendor/能力标志）**两边同名**，
        直接透传即可。

    历史上这里只映射了档位字段——那时上游 /v1/models 里没有别的字段可映射。
    """
    out = dict(m)
    for src, dst in _UPSTREAM_FIELD_MAP.items():
        if src in m:
            if dst == 'efforts':
                out[dst] = [str(x) for x in (m.get(src) or []) if x]
            else:
                out[dst] = str(m.get(src) or '')
    if 'supports_images' in m:
        out['supports_images'] = m.get('supports_images') if type(m.get('supports_images')) is bool else None
        out['image_input_sources'] = {'upstream_models': out['supports_images']}
    return out


def _strip_realm_prefix(m: dict) -> dict:
    """去掉上游模型名的 `cn:` / `global:` 前缀，返回新 dict。

    上游 `/v1/models` 输出的名字带版本前缀（网关侧约定），界面展示时不需要，
    而且同一个裸名可能在两个版本各有一份；保留前缀会导致显示成 `cn:glm-5.2`。
    """
    mid = str(m.get('id') or '')
    for pref in ('cn:', 'global:'):
        if mid.lower().startswith(pref):
            mid = mid[len(pref):]
            break
    return {**m, 'id': mid}


def _belongs(m: dict, realm: str) -> bool:
    """上游清单里的这一条是否属于指定版本。

    带前缀的按前缀判定；不带前缀的（老版本上游）默认算国内版，
    与国际版的「裸名默认 CN」口径一致。
    """
    mid = catalog_key(m.get('id')) if isinstance(m, dict) else ''
    return bool(mid) and realm == (GLOBAL if mid.startswith('global:') else 'cn')


def catalog_key(raw: object, realm: str = '') -> str:
    """按实际路由比对。只有已知来源版本的腾讯目录才可给国际版裸名补前缀。"""
    if not isinstance(raw, str):
        return ''
    name = raw.strip()
    prefix, sep, rest = name.partition(':')
    if sep and prefix.lower() in ('cn', GLOBAL):
        if realm and prefix.lower() != realm:
            return ''
        realm, name = prefix.lower(), rest.strip()
        if name.lower().startswith(('cn:', 'global:')):
            return ''
    if not name:
        return ''
    return 'global:' + name if realm == GLOBAL else name


async def authoritative_models(realm: str = '') -> dict[str, dict] | None:
    """仅在所需版本都取得完整直连目录时收缩列表，避免空结果或单侧故障误删。"""
    known: dict[str, dict] = {}
    for version in ([realm] if realm in ('cn', GLOBAL) else ['cn', GLOBAL]):
        try:
            cat = await asyncio.wait_for(catalog(version), timeout=5)
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(cat, dict) or cat.get('source') != 'tencent' or cat.get('partial'):
            return None
        models = cat.get('models')
        if not isinstance(models, list) or not models:
            return None
        has_chat = False
        for model in models:
            mid = catalog_key(model.get('id'), version) if isinstance(model, dict) else ''
            if not mid:
                return None
            has_chat |= not _generation_kind(model)
            known[mid] = model
        if not has_chat:  # 只有媒体条目或内置兜底时，没有依据裁剪聊天模型。
            return None
    return known


def invalidate(realm: str | None = None) -> None:
    """清空缓存（手动刷新、账号变动后调用）。不传 realm 则全清。"""
    if realm is None:
        _cache.clear()
        return
    _cache.pop(realm, None)


def cached_ids(realm: str, *, chat_only: bool = False) -> set[str] | None:
    """**缓存里**的模型 id 集合；没有可用缓存时返回 None。

    只读缓存、**不发网络请求**：调用方是「保存密钥」这类路径，不能因为要校验
    模型名就等一次上游往返（上游慢或挂着时，保存会被拖住甚至超时）。
    拿不到就返回 None，让调用方**跳过校验**——宁可这次不提示，也不要给假警报。

    缓存按版本区分，id 保持模型中心的原始拼写，通常为不带版本前缀的裸名。
    导出聊天客户端配置时可传 chat_only，排除生图、视频和对应的静态兜底模型。
    """
    slot = _cache.get(realm)
    payload = (slot or {}).get('payload')
    models = (payload or {}).get('models') if isinstance(payload, dict) else None
    if not models or routable_realm({'realm': realm}) != realm:
        return None
    return {str(m['id']) for m in models if isinstance(m, dict) and m.get('id')
            and (not chat_only or not _generation_kind(m))} or None


def fetch_ids_blocking(realm: str) -> dict:
    """**同步**拉一次该版本的模型目录，返回 `catalog()` 的结果（给同步路由用）。

    为什么要这个同步桥：本应用的路由多数写成 `def`，跑在线程池里——这是刻意的，
    为的是让 sqlite、子进程、写盘这些阻塞动作不去占用事件循环。而 `catalog()`
    是 async，所以这里在线程内自建一个临时事件循环跑一次。

    为什么自建循环是安全的（不是碰运气）：
      * 上游的 HTTP 客户端全部是「每次调用新建 + `async with` 用完即弃」
        （见 `config.http_client`），**不绑定任何事件循环**，所以临时循环既不会
        与主循环抢资源，也不会复用跨循环的连接池；
      * 线程池里的工作线程本身没有运行中的循环，`asyncio.run` 不会撞上
        「已有事件循环」的限制；
      * `asyncio.run` 的信号处理只在主线程生效，工作线程里是空操作。

    若当前线程**已经**在跑事件循环（正常不会发生：同步路由在线程池线程里），
    就不敢自建第二个循环，直接返回一个"没拉到"的结果，让调用方按"取不到"处理
    ——宁可少一个模型名，也不要在这里把请求卡死。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        return {'models': [], 'source': 'none', 'source_label': '', 'via': '',
                'errors': ['当前上下文已有事件循环，未实时拉取模型清单']}
    return asyncio.run(catalog(realm))


def summarize(models: list[dict]) -> dict:
    """统计卡数据。全部由清单真实计算，不含推测项。

    容忍未经过 `_decorate` 的原始条目（缺 series 时现场推导），
    这样调用方不必先确保装饰过，统计口径也不会因入口不同而漂移。
    """
    ids = [m.get('id', '') for m in models]
    reasoning = [m for m in models if m.get('efforts')]
    image = [m for m in models if _generation_kind(m) == 'image']
    video = [m for m in models if _generation_kind(m) == 'video']
    # 「大上下文」按 128K 起算（常见分档线），仅作浏览辅助
    large = [m for m in models if (m.get('context_length') or 0) >= 131072]
    max_ctx = max((m.get('context_length') or 0 for m in models), default=0)
    series = sorted({m.get('series') or series_of(str(m.get('id') or '')) for m in models})
    return {
        'total': len(models),
        'chat': len(models) - len(image) - len(video),
        'image': len(image),
        'video': len(video),
        'reasoning': len(reasoning),
        'large_context': len(large),
        'max_context': max_ctx,
        'series': series,
        'unique_ids': len(set(ids)),
    }
