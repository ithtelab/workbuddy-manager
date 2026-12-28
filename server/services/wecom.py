"""企业微信群机器人重登提醒（#584）。只读面板已有标记，不主动探测账号。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time

import httpx

from .. import config, db
from . import credits

logger = logging.getLogger(__name__)
_SETTING = 'wecom_relogin'
_PREFIX = 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key='
_KEY = re.compile(r'[a-zA-Z0-9_-]{8,128}')
_RETRY = (60, 120, 300, 600, 900, 1800)
_BATCH = 80  # 每个 UID 最多 8 个 ASCII 字符 + 省略号；给 2048 字节上限留出余量。
_task: asyncio.Task | None = None


def _load() -> dict:
    cfg = db.get_setting(_SETTING)
    if (not isinstance(cfg, dict) or not isinstance(cfg.get('key'), str)
            or not _KEY.fullmatch(cfg['key'])):
        return {'enabled': False, 'key': ''}
    return cfg


def public_config() -> dict:
    cfg = _load()
    return {
        'enabled': cfg.get('enabled') is True,
        'configured': bool(cfg['key']),
        'last_attempt_at': cfg.get('last_attempt_at'),
        'last_ok': cfg.get('last_ok'),
    }


def _key(webhook: object, saved: str) -> str:
    if not isinstance(webhook, str):
        raise ValueError('请填写企业微信群机器人的完整 Webhook 地址')
    url = webhook.strip()
    if not url:
        return saved
    if not url.startswith(_PREFIX) or not _KEY.fullmatch(url[len(_PREFIX):]):
        raise ValueError('请填写企业微信群机器人的完整 Webhook 地址')
    return url[len(_PREFIX):]


def save_config(body: dict) -> dict:
    enabled = body.get('enabled')
    clear = body.get('clear', False)
    if not isinstance(enabled, bool) or not isinstance(clear, bool) or (clear and enabled):
        raise ValueError('企微提醒设置无效')
    cfg = _load()
    key = '' if clear else _key(body.get('webhook', ''), cfg['key'])
    if enabled and not key:
        raise ValueError('请填写企业微信群机器人的完整 Webhook 地址')
    # 更换机器人时应让新群收到当前提醒。仅暂停再开启则保留已送达记录。
    if key != cfg['key']:
        cfg = {'key': key}
    cfg['enabled'] = enabled
    db.set_setting(_SETTING, cfg)
    return public_config()


def _post(key: str, text: str) -> bool:
    """直接使用 HTTPTransport。AsyncClient 会在 INFO 日志中写出整个 URL 和 key。

    固定 HTTPS 目标，单次请求不跟随重定向。外部异常和响应原文也可能包含凭据，
    只把成功与否交给上层；连接、证书加载、读取都在线程里完成。
    """
    if not _KEY.fullmatch(key):
        return False
    try:
        request = httpx.Request(
            'POST', _PREFIX + key, json={'msgtype': 'text', 'text': {'content': text}},
            extensions={'timeout': httpx.Timeout(8, connect=5).as_dict()},
        )
        with httpx.HTTPTransport(trust_env=False, proxy=config.effective_http_proxy() or None) as transport:
            response = transport.handle_request(request)
            try:
                if response.status_code != 200:
                    return False
                raw = bytearray()
                for chunk in response.iter_raw():
                    if len(raw) + len(chunk) > 16384:
                        return False
                    raw.extend(chunk)
                data = json.loads(raw)
                return isinstance(data, dict) and type(data.get('errcode')) is int and data['errcode'] == 0
            finally:
                response.close()
    except Exception:  # noqa: BLE001
        return False


async def send_test(body: dict) -> bool:
    key = _key(body.get('webhook', ''), _load()['key'])
    if not key:
        raise ValueError('请填写企业微信群机器人的完整 Webhook 地址')
    return await asyncio.to_thread(_post, key, '【WorkBuddy】账号重登提醒测试，企业微信群机器人已连接。')


def _message(batch: list[str]) -> str:
    # 不带昵称、文件名、令牌和错误原文。非标准或过短的 UID 也不原样发送。
    labels = [uid[:8] + '…' if re.fullmatch(r'[a-zA-Z0-9_-]{12,}', uid) else '***' for uid in batch]
    return (f'【WorkBuddy】有 {len(batch)} 个账号需要重新登录\n'
            f'UID 前缀：{"、".join(labels)}\n请前往面板「账号管理」查看并处理。')


async def check_once() -> None:
    cfg = _load()
    if cfg.get('enabled') is not True or time.time() < cfg.get('retry_at', 0):
        return
    # 用首次确认时刻区分两次掉线，覆盖两轮检查之间「已重登又失效」的情况。
    # 只保存事件摘要，避免在通知配置中另存一份已删除账号的 UID。
    events = {key: hashlib.sha256(f'{key}:{at}'.encode()).hexdigest()
              for key, at in credits.session_dead_since(all_scopes=True).items()}
    sent = set(cfg.get('sent', []))
    batch = [uid for uid, event in events.items() if event not in sent][:_BATCH]
    if not batch:
        return
    # 相同 UID 在不同分组可以分别掉线，范围只参与本地去重，不发给机器人。
    uids = [re.sub(r'^[0-9a-f]{64}:', '', key, count=1) for key in batch]
    ok = await asyncio.to_thread(_post, cfg['key'], _message(uids))
    # 网络请求期间管理员可能清除了凭据或更换了机器人，不得把旧设置写回。
    current = _load()
    if current['key'] != cfg['key']:
        return
    now = int(time.time())
    current.update(last_attempt_at=now, last_ok=ok)
    if ok:
        delivered = sent.intersection(events.values())
        delivered.update(events[uid] for uid in batch)
        current.update(sent=sorted(delivered), failures=0, retry_at=0)
    else:
        failures = min(current.get('failures', 0) + 1, len(_RETRY))
        delay = _RETRY[failures - 1]
        current.update(failures=failures, retry_at=now + delay)
        logger.warning('企微重登提醒发送失败，%d 秒后重试，请检查 Webhook 和网络', delay)
    db.set_setting(_SETTING, current)


async def _loop() -> None:
    while True:
        await asyncio.sleep(60)
        try:
            await check_once()
        except Exception:  # noqa: BLE001
            logger.warning('企微重登提醒检查失败，将在下一轮重试')


def start_scheduler() -> None:
    global _task
    if _task is not None and not _task.done():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _task = loop.create_task(_loop())


def stop_scheduler() -> None:
    global _task
    if _task is not None:
        _task.cancel()
        _task = None
