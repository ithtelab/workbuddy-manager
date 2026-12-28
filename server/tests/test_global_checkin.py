"""国际版每日签到：以 2026-12-16 官方 WorkBuddy AI 5.12.5 抓包为契约。

抓包确认（workbuddyai / workbuddy-ai 桌面端，账号已登录）：

    POST https://www.workbuddy.ai/v2/billing/meter/daily-checkin
    Content-Type: application/json
    Authorization: Bearer <accessToken>
    X-User-Id / X-Domain / X-Device-Token
    User-Agent: 完整 Electron 桌面 UA
    X-Request-ID: 32 位 hex，响应原样回显
    X-Client-Version / X-Client-Platform / X-Client-Product

    请求体：{}
    响应：HTTP 200 {"code":0,...,"data":{"credit":25,...}}
"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server.services import realm, tencent  # noqa: E402

CAPTURED_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) WorkBuddyAI/5.12.5 workbuddy-ai/5.12.5 '
    'Chrome/138.0.7204.251 Electron/37.10.3 Safari/537.36'
)

GLOBAL_AUTH = {
    'access_token': 'AT',
    'uid': 'g-uid-1',
    'domain': 'www.workbuddy.ai',
    'realm': 'global',
    'device_token': 'v3:device-token',
}


class _Resp:
    def __init__(self, payload: dict) -> None:
        self._payload = payload
        self.status_code = 200

    def json(self) -> dict:
        return self._payload


class _Client:
    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.calls: list[tuple[str, dict]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url: str, **kw) -> _Resp:
        self.calls.append((url, kw))
        if url.endswith('/checkin-activity-status'):
            return _Resp({'code': 0, 'data': {'active': True, 'todayCheckedIn': False}})
        return _Resp(self.payload)


class GlobalCheckinRequestTest(unittest.TestCase):
    def _run(self, payload: dict | None = None) -> tuple[int, str, _Client]:
        client = _Client(payload or {'code': 0, 'msg': 'OK', 'data': {'credit': 25}})
        with mock.patch.object(tencent, '_account_http_client', return_value=client), \
             mock.patch.object(realm, 'client_version', return_value='5.12.5'):
            code, message = asyncio.run(tencent.checkin(dict(GLOBAL_AUTH), 'global'))
        return code, message, client

    def test_global_checkin_matches_captured_request(self) -> None:
        code, message, client = self._run()
        self.assertEqual((code, message), (0, '签到成功'))
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(client.calls[0][0], 'https://www.workbuddy.ai/billing/meter/checkin-activity-status')
        url, kw = client.calls[1]
        self.assertEqual(url, 'https://www.workbuddy.ai/v2/billing/meter/daily-checkin')
        self.assertEqual(kw['json'], {}, '抓包请求体是空 JSON 对象 {}')

        h = kw['headers']
        expected = {
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'Authorization': 'Bearer AT',
            'X-User-Id': 'g-uid-1',
            'X-Domain': 'www.workbuddy.ai',
            'X-Device-Token': 'v3:device-token',
            'User-Agent': CAPTURED_UA,
            'X-Client-Version': '5.12.5',
            'X-Client-Platform': 'windows',
            'X-Client-Product': 'workbuddy-ai',
        }
        for key, value in expected.items():
            self.assertEqual(h.get(key), value, key)
        self.assertRegex(h.get('X-Request-ID', ''), r'^[0-9a-f]{32}$')
        # 抓包里的国际版签到没有通用 billing/chat 头，不应凭旧实现补进去。
        for key in ('Origin', 'Referer', 'X-CodeBuddy-Request', 'X-Requested-With',
                    'Accept-Language', 'X-Machine-ID', 'X-Session-ID'):
            self.assertNotIn(key, h, f'{key} 不在官方国际版签到抓包请求头里')

    def test_request_id_is_fresh_per_request(self) -> None:
        with mock.patch.object(realm, 'client_version', return_value='5.12.5'):
            first = realm.checkin_headers('global', GLOBAL_AUTH)['X-Request-ID']
            second = realm.checkin_headers('global', GLOBAL_AUTH)['X-Request-ID']
        self.assertRegex(first, r'^[0-9a-f]{32}$')
        self.assertRegex(second, r'^[0-9a-f]{32}$')
        self.assertNotEqual(first, second)

    def test_global_checkin_pins_complete_desktop_profile(self) -> None:
        """通用出站默认 5.11.3 时，签到不能拼成 5.11.3 + 5.12.5 的 Chromium 内核。"""
        with mock.patch.object(realm, 'client_version', return_value='5.11.3'):
            h = realm.checkin_headers('global', GLOBAL_AUTH)
            ua = realm.checkin_ua('global')
        self.assertEqual(h['X-Client-Version'], '5.12.5')
        self.assertEqual(ua, CAPTURED_UA)
        self.assertIn('WorkBuddyAI/5.12.5 workbuddy-ai/5.12.5', ua)
        self.assertNotIn('5.11.3', ua)

    def test_global_without_device_token_uses_stable_fingerprint(self) -> None:
        """没有真实 X-Device-Token 时退回与 chat/billing 同源的稳定设备头。"""
        auth = dict(GLOBAL_AUTH)
        auth.pop('device_token')
        with mock.patch.object(realm, 'device_token_for', return_value=''):
            h = realm.checkin_headers('global', auth)
        fp = realm.device_fingerprint_headers(auth['uid'])
        self.assertNotIn('X-Device-Token', h)
        self.assertEqual(h.get('X-Machine-ID'), fp['X-Machine-ID'])
        self.assertEqual(h.get('X-Session-ID'), fp['X-Session-ID'])
        self.assertRegex(h['X-Machine-ID'], r'^[0-9a-f]{36}$')
        self.assertRegex(h['X-Session-ID'], r'^[0-9a-f]{36}$')
        # 稳定头不能把被禁的 Origin/Referer/X-CodeBuddy-Request 又带回来。
        for key in ('Origin', 'Referer', 'X-CodeBuddy-Request', 'X-Requested-With',
                    'Accept-Language'):
            self.assertNotIn(key, h)

    def test_global_already_checked_in_english(self) -> None:
        code, message, _ = self._run({'code': 10001, 'msg': 'Already checked in today'})
        self.assertEqual(code, 10001)
        self.assertIn('已签到', message)

    def test_saas_client_name_keeps_ua_opt_out(self) -> None:
        with mock.patch.object(realm, 'attribution_client_name', return_value='SaaS'):
            h = realm.checkin_headers('global', GLOBAL_AUTH)
        self.assertNotIn('User-Agent', h)

    def test_cn_keeps_existing_billing_headers(self) -> None:
        cn_auth = dict(GLOBAL_AUTH, domain='www.codebuddy.cn', realm='cn')
        with mock.patch.object(realm, 'client_version', return_value='5.12.5'):
            h = realm.checkin_headers('cn', cn_auth)
        self.assertEqual(h['User-Agent'], 'WorkBuddy/5.12.5')
        self.assertEqual(h['X-CodeBuddy-Request'], '1')
        self.assertEqual(h['Origin'], 'https://www.codebuddy.cn')
        self.assertRegex(h.get('X-Machine-ID', ''), r'^[0-9a-f]{36}$')


class CompensationRealmGateTest(unittest.IsolatedAsyncioTestCase):
    async def test_global_compensation_skips_before_status_request(self) -> None:
        """签到放开不能顺带放开补偿：国际版连 compensation-status 都不该打。"""
        from server.routers import accounts as accounts_router

        accounts = [
            {'file': 'cn.json', 'uid': 'c1', 'nickname': 'CN'},
            {'file': 'global.json', 'uid': 'g1', 'nickname': 'Global'},
        ]

        def read(filename, *args):
            return {
                'auth': {
                    'accessToken': 'AT',
                    'realm': 'global' if filename == 'global.json' else 'cn',
                    'domain': 'www.workbuddy.ai' if filename == 'global.json' else 'www.codebuddy.cn',
                },
                'account': {'uid': 'g1' if filename == 'global.json' else 'c1', 'enterpriseId': ''},
            }

        status = mock.AsyncMock(return_value=(True, {'claimed': False}, ''))
        claim = mock.AsyncMock(return_value=('claimed', 500, '已领取 +500 积分'))
        with mock.patch.object(realm, '_read_global_config',
                               return_value={'enabled': True, 'chat_base': '', 'billing_base': ''}), \
             mock.patch.object(accounts_router, '_group', return_value={'id': None}), \
             mock.patch.object(accounts_router, '_require_dir', return_value=Path('.')), \
             mock.patch.object(accounts_router.wb2api, 'list_auth_accounts', return_value=accounts), \
             mock.patch.object(accounts_router.wb2api, 'read_account_file', side_effect=read), \
             mock.patch.object(accounts_router.tencent, 'compensation_status', status), \
             mock.patch.object(accounts_router.tencent, 'compensation_already_claimed', return_value=False), \
             mock.patch.object(accounts_router.tencent, 'claim_compensation', claim):
            out = await accounts_router.claim_compensation_all(upstream_id=None, user={})

        self.assertEqual(status.await_count, 1, '只允许对国内版查询补偿状态')
        self.assertEqual(status.await_args.args[0]['uid'], 'c1')
        self.assertEqual(claim.await_count, 1)
        self.assertEqual(out['skipped'], 1)
        self.assertEqual(out['claimed'], 1)
        rows = {r['nickname']: r for r in out['results']}
        self.assertEqual(rows['Global']['status'], 'skipped')


if __name__ == '__main__':
    unittest.main()
