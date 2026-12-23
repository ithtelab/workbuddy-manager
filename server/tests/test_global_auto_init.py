"""国际版账号自动初始化与 14017 冷却自愈回归测试。

覆盖整条链路：
  1. `tencent.detect_region`：内嵌 JSON 解析、白名单校验、不支持国家拒绝、CN 无操作；
  2. `tencent.registration_status` / `claim_trial`：识别信封 `msg` 里的 `region required` 与 `14051`；
  3. `tencent.init_global_account`：显式地区必经「提交 → 激活 → trial」、缺省地区自动检测、
     网络/鉴权失败不误提交、关闭 `auto_detect` 时不越权提交；
  4. `wb2api.cooling_14017_uids` / `clear_14017_cooling`：精准筛选 14017、跳过 disabled/manual_disabled、
     多号合并一次停启上游；
  5. `globalinit` 服务与后台 14017 自愈巡检：开关、更新中跳过、断连跳过、失败退避、成功自愈；
  6. 路由与上传集成：`POST /api/accounts/{filename}/init`、`POST /api/accounts/auto-init`、
     `POST /api/accounts/upload`（国际版自动初始化且非阻断）。
"""
from __future__ import annotations

import asyncio
import datetime
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from server import config, db, security  # noqa: E402
from server.routers import accounts as accounts_router, auth as auth_router, tokens as tokens_router  # noqa: E402
from server.services import credits as creditsvc, globalinit, realm, tencent, wb2api  # noqa: E402


class _Resp:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    def __init__(self, responses: list[_Resp] | Exception) -> None:
        self._responses = responses
        self.calls: list[tuple[str, str, dict]] = []

    def __call__(self, *a, **k):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url: str, **kw):
        self.calls.append(('POST', url, kw))
        if isinstance(self._responses, Exception):
            raise self._responses
        return self._responses.pop(0)

    async def get(self, url: str, **kw):
        self.calls.append(('GET', url, kw))
        if isinstance(self._responses, Exception):
            raise self._responses
        return self._responses.pop(0)


_GLOBAL_AUTH = {
    'access_token': 'AT-GL',
    'uid': 'gl-uid-1',
    'nickname': 'GlobalOne',
    'realm': 'global',
    'domain': 'www.workbuddy.ai',
}

_CN_AUTH = {
    'access_token': 'AT-CN',
    'uid': 'cn-uid-1',
    'nickname': 'CnOne',
    'realm': 'cn',
    'domain': 'copilot.tencent.com',
}


class DetectRegionAndStatusTest(unittest.TestCase):
    def setUp(self) -> None:
        realm.invalidate()

    def test_detect_region_parses_nested_json_string(self) -> None:
        inner = json.dumps({'code': 0, 'data': {'IOS2': 'sg', 'enName': 'Singapore'}})
        client = _FakeClient([_Resp({'code': 0, 'data': inner})])
        with mock.patch.object(config, 'http_client', client):
            ok, ios2, msg = asyncio.run(tencent.detect_region(_GLOBAL_AUTH))
        self.assertTrue(ok, msg)
        self.assertEqual(ios2, 'SG')
        self.assertEqual(len(client.calls), 1)
        method, url, kw = client.calls[0]
        self.assertEqual(method, 'POST')
        self.assertTrue(url.endswith('/billing/area/get-user-area-info'))
        self.assertEqual(kw['json'], {'action': 'getUserAreaInfo'})
        self.assertEqual(kw['headers'].get('X-User-Id'), 'gl-uid-1')

    def test_detect_region_rejects_unsupported_country(self) -> None:
        inner = json.dumps({'code': 0, 'data': {'IOS2': 'US', 'enName': 'United States'}})
        client = _FakeClient([_Resp({'code': 0, 'data': inner})])
        with mock.patch.object(config, 'http_client', client):
            ok, ios2, msg = asyncio.run(tencent.detect_region(_GLOBAL_AUTH))
        self.assertFalse(ok)
        self.assertEqual(ios2, 'US')
        self.assertIn('不在国际版支持名单内', msg)

    def test_detect_region_handles_errors_and_cn_noop(self) -> None:
        client = _FakeClient(RuntimeError('timeout'))
        with mock.patch.object(config, 'http_client', client):
            ok_cn, ios2_cn, _ = asyncio.run(tencent.detect_region(_CN_AUTH))
            self.assertFalse(ok_cn)
            self.assertEqual(ios2_cn, '')
            self.assertEqual(client.calls, [], '国内版不应发任何出站请求')

            ok_err, ios2_err, msg = asyncio.run(tencent.detect_region(_GLOBAL_AUTH))
            self.assertFalse(ok_err)
            self.assertEqual(ios2_err, '')
            self.assertIn('检测地区异常', msg)

    def test_detect_region_handles_inner_nonzero_code_and_empty_ios2(self) -> None:
        c1 = _FakeClient([_Resp({'code': 0, 'data': json.dumps({'code': 500, 'data': {}})})])
        with mock.patch.object(config, 'http_client', c1):
            ok, ios2, msg = asyncio.run(tencent.detect_region(_GLOBAL_AUTH))
        self.assertFalse(ok)
        self.assertEqual(ios2, '')
        self.assertIn('code=500', msg)

        c2 = _FakeClient([_Resp({'code': 0, 'data': {'code': 0, 'data': {}}})])
        with mock.patch.object(config, 'http_client', c2):
            ok2, ios2_2, msg2 = asyncio.run(tencent.detect_region(_GLOBAL_AUTH))
        self.assertFalse(ok2)
        self.assertEqual(ios2_2, '')
        self.assertIn('未检测到', msg2)

    def test_registration_status_reads_region_required_from_msg(self) -> None:
        """即便业务码不是 500，信封 msg 含 region required 也必须判为未注册。"""
        client = _FakeClient([_Resp({
            'code': 400, 'msg': 'register failed:register region required', 'data': None,
        })])
        with mock.patch.object(config, 'http_client', client):
            ok, msg = asyncio.run(tencent.registration_status(_GLOBAL_AUTH))
        self.assertFalse(ok)
        self.assertEqual(msg, '尚未完成地区注册')

    def test_claim_trial_treats_14051_in_msg_as_idempotent_success(self) -> None:
        client = _FakeClient([_Resp({
            'code': 409, 'msg': 'code=14051 trial already claimed', 'data': None,
        }, status_code=409)])
        with mock.patch.object(config, 'http_client', client):
            ok, msg = asyncio.run(tencent.claim_trial(_GLOBAL_AUTH))
        self.assertTrue(ok)
        self.assertIn('幂等', msg)


class InitGlobalAccountTest(unittest.TestCase):
    def setUp(self) -> None:
        realm.invalidate()

    def test_cn_account_is_noop_with_zero_http_calls(self) -> None:
        with mock.patch.object(tencent, 'registration_status', mock.AsyncMock()) as reg, \
             mock.patch.object(tencent, 'detect_region', mock.AsyncMock()) as det, \
             mock.patch.object(tencent, 'submit_region', mock.AsyncMock()) as sub, \
             mock.patch.object(tencent, 'claim_trial', mock.AsyncMock()) as tri:
            res = asyncio.run(tencent.init_global_account(_CN_AUTH))
        self.assertTrue(res['ok'])
        self.assertFalse(res['activated'])
        reg.assert_not_awaited()
        det.assert_not_awaited()
        sub.assert_not_awaited()
        tri.assert_not_awaited()

    def test_explicit_region_calls_submit_then_register_then_trial(self) -> None:
        order: list[str] = []

        async def fake_sub(auth, reg):
            order.append(f'submit:{reg}')
            return True, f'地区已提交（{reg}）'

        async def fake_reg(auth):
            order.append('register')
            return True, '地区注册已完成'

        async def fake_trial(auth):
            order.append('trial')
            return True, 'trial 已领取'

        with mock.patch.object(tencent, 'submit_region', fake_sub), \
             mock.patch.object(tencent, 'registration_status', fake_reg), \
             mock.patch.object(tencent, 'claim_trial', fake_trial):
            res = asyncio.run(tencent.init_global_account(_GLOBAL_AUTH, region='sg'))

        self.assertEqual(order, ['submit:SG', 'register', 'trial'])
        self.assertTrue(res['ok'])
        self.assertTrue(res['registered'])
        self.assertTrue(res['trial_claimed'])
        self.assertTrue(res['activated'])
        self.assertEqual(res['region'], 'SG')
        self.assertEqual(res['region_source'], 'explicit')

    def test_explicit_region_stops_before_trial_if_register_fails(self) -> None:
        with mock.patch.object(tencent, 'submit_region',
                               mock.AsyncMock(return_value=(True, '地区已提交（SG）'))), \
             mock.patch.object(tencent, 'registration_status',
                               mock.AsyncMock(return_value=(False, '注册状态未知 code=502'))), \
             mock.patch.object(tencent, 'claim_trial', mock.AsyncMock()) as tri:
            res = asyncio.run(tencent.init_global_account(_GLOBAL_AUTH, region='SG'))

        self.assertFalse(res['ok'])
        self.assertFalse(res['registered'])
        self.assertFalse(res['trial_claimed'])
        tri.assert_not_awaited()

    def test_omitted_region_already_registered_skips_detect_and_submit(self) -> None:
        with mock.patch.object(tencent, 'registration_status',
                               mock.AsyncMock(return_value=(True, '地区注册已完成'))), \
             mock.patch.object(tencent, 'detect_region', mock.AsyncMock()) as det, \
             mock.patch.object(tencent, 'submit_region', mock.AsyncMock()) as sub, \
             mock.patch.object(tencent, 'claim_trial',
                               mock.AsyncMock(return_value=(True, 'trial 此前已领取（幂等）'))):
            res = asyncio.run(tencent.init_global_account(_GLOBAL_AUTH))

        self.assertTrue(res['ok'])
        self.assertTrue(res['registered'])
        self.assertTrue(res['trial_claimed'])
        self.assertFalse(res['activated'])
        self.assertEqual(res['region_source'], 'existing')
        det.assert_not_awaited()
        sub.assert_not_awaited()

    def test_omitted_region_unactivated_auto_detects_and_activates(self) -> None:
        order: list[str] = []
        reg_seq = [(False, '尚未完成地区注册'), (True, '地区注册已完成')]

        async def fake_reg(auth):
            order.append('register')
            return reg_seq.pop(0)

        async def fake_det(auth):
            order.append('detect')
            return True, 'HK', '检测到地区 HK'

        async def fake_sub(auth, reg):
            order.append(f'submit:{reg}')
            return True, f'地区已提交（{reg}）'

        async def fake_tri(auth):
            order.append('trial')
            return True, 'trial 已领取'

        with mock.patch.object(tencent, 'registration_status', fake_reg), \
             mock.patch.object(tencent, 'detect_region', fake_det), \
             mock.patch.object(tencent, 'submit_region', fake_sub), \
             mock.patch.object(tencent, 'claim_trial', fake_tri):
            res = asyncio.run(tencent.init_global_account(_GLOBAL_AUTH, auto_detect=True))

        self.assertEqual(order, ['register', 'detect', 'submit:HK', 'register', 'trial'])
        self.assertTrue(res['ok'])
        self.assertTrue(res['activated'])
        self.assertEqual(res['region'], 'HK')
        self.assertEqual(res['region_source'], 'detected')

    def test_omitted_region_network_error_does_not_auto_submit(self) -> None:
        with mock.patch.object(tencent, 'registration_status',
                               mock.AsyncMock(return_value=(False, '查询注册状态异常: timeout'))), \
             mock.patch.object(tencent, 'detect_region', mock.AsyncMock()) as det, \
             mock.patch.object(tencent, 'submit_region', mock.AsyncMock()) as sub:
            res = asyncio.run(tencent.init_global_account(_GLOBAL_AUTH, auto_detect=True))

        self.assertFalse(res['ok'])
        self.assertIn('timeout', res['message'])
        det.assert_not_awaited()
        sub.assert_not_awaited()

    def test_omitted_region_auto_detect_false_does_not_call_detect(self) -> None:
        with mock.patch.object(tencent, 'registration_status',
                               mock.AsyncMock(return_value=(False, '尚未完成地区注册'))), \
             mock.patch.object(tencent, 'detect_region', mock.AsyncMock()) as det, \
             mock.patch.object(tencent, 'submit_region', mock.AsyncMock()) as sub:
            res = asyncio.run(tencent.init_global_account(_GLOBAL_AUTH, auto_detect=False))

        self.assertFalse(res['ok'])
        self.assertIn('14017', res['message'])
        det.assert_not_awaited()
        sub.assert_not_awaited()

    def test_omitted_region_unsupported_detected_country_fails_safely(self) -> None:
        with mock.patch.object(tencent, 'registration_status',
                               mock.AsyncMock(return_value=(False, '尚未完成地区注册'))), \
             mock.patch.object(tencent, 'detect_region',
                               mock.AsyncMock(return_value=(False, 'US', '不在国际版支持名单内'))), \
             mock.patch.object(tencent, 'submit_region', mock.AsyncMock()) as sub:
            res = asyncio.run(tencent.init_global_account(_GLOBAL_AUTH, auto_detect=True))

        self.assertFalse(res['ok'])
        self.assertEqual(res['region'], 'US')
        sub.assert_not_awaited()

    def test_trial_failure_reports_registered_but_not_ok(self) -> None:
        with mock.patch.object(tencent, 'submit_region',
                               mock.AsyncMock(return_value=(True, '地区已提交（SG）'))), \
             mock.patch.object(tencent, 'registration_status',
                               mock.AsyncMock(return_value=(True, '地区注册已完成'))), \
             mock.patch.object(tencent, 'claim_trial',
                               mock.AsyncMock(return_value=(False, '领取 trial 失败 code=500'))):
            res = asyncio.run(tencent.init_global_account(_GLOBAL_AUTH, region='SG'))

        self.assertFalse(res['ok'])
        self.assertTrue(res['registered'])
        self.assertFalse(res['trial_claimed'])


class Cooling14017StateTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self._old_cfg = config.UPSTREAM_CONFIG
        self._old_dir = config.UPSTREAM_DIR
        config.UPSTREAM_DIR = root
        config.UPSTREAM_CONFIG = root / 'config.json'
        config.UPSTREAM_CONFIG.write_text(
            json.dumps({'state_file': './data/state.json'}), encoding='utf-8')
        self.state_path = root / 'data' / 'state.json'
        self.state_path.parent.mkdir(parents=True)
        self.addCleanup(self._restore_cfg)

        self.state_path.write_text(json.dumps({
            'accounts': {
                'u-14017-a': {
                    'until': '2099-01-01T00:00:00Z',
                    'reason': 'trial not activated (14017)',
                    'disabled': False,
                    'manual_disabled': False,
                    'cool_kind': 1,
                },
                'u-14017-b': {
                    'until': '2099-01-01T00:00:00Z',
                    'reason': '429 code=14017 The trial version is not yet activated',
                    'disabled': False,
                    'manual_disabled': False,
                    'cool_kind': 1,
                },
                'u-disabled': {
                    'until': '2099-01-01T00:00:00Z',
                    'reason': '14017',
                    'disabled': True,
                    'manual_disabled': False,
                },
                'u-manual': {
                    'until': '2099-01-01T00:00:00Z',
                    'reason': '14017',
                    'disabled': False,
                    'manual_disabled': True,
                },
                'u-expired': {
                    'until': '2020-01-01T00:00:00Z',
                    'reason': '14017',
                    'disabled': False,
                    'manual_disabled': False,
                },
                'u-other': {
                    'until': '2099-01-01T00:00:00Z',
                    'reason': '429 rate limit 2140179',
                    'disabled': False,
                    'manual_disabled': False,
                },
            },
        }), encoding='utf-8')

    def _restore_cfg(self) -> None:
        config.UPSTREAM_CONFIG = self._old_cfg
        config.UPSTREAM_DIR = self._old_dir

    def test_cooling_14017_uids_filters_precisely(self) -> None:
        now = datetime.datetime(2026, 12, 22, tzinfo=datetime.timezone.utc)
        self.assertEqual(wb2api.cooling_14017_uids(now), ['u-14017-a', 'u-14017-b'])

    def test_clear_14017_cooling_batches_single_restart(self) -> None:
        with mock.patch.object(
            wb2api, '_set_upstream_running',
            new=mock.AsyncMock(side_effect=[(True, 'stopped'), (True, 'started')]),
        ) as ctl:
            cleared = asyncio.run(wb2api.clear_14017_cooling(['u-14017-a', 'u-14017-b', 'u-other']))

        self.assertEqual(cleared, 2)
        self.assertEqual(ctl.await_count, 2, '多账号清理只应停启一次上游')
        self.assertEqual(ctl.await_args_list[0].args, (False,))
        self.assertEqual(ctl.await_args_list[1].args, (True,))

        after = json.loads(self.state_path.read_text(encoding='utf-8'))['accounts']
        self.assertEqual(after['u-14017-a']['until'], '0001-01-01T00:00:00Z')
        self.assertEqual(after['u-14017-b']['until'], '0001-01-01T00:00:00Z')
        # 其他账号纹丝不动
        self.assertEqual(after['u-other']['until'], '2099-01-01T00:00:00Z')
        self.assertTrue(after['u-disabled']['disabled'])
        self.assertTrue(after['u-manual']['manual_disabled'])

    def test_clear_14017_cooling_noop_when_no_matching_target(self) -> None:
        with mock.patch.object(wb2api, '_set_upstream_running', new=mock.AsyncMock()) as ctl:
            cleared = asyncio.run(wb2api.clear_14017_cooling(['u-other']))
        self.assertEqual(cleared, 0)
        ctl.assert_not_awaited()


class GlobalInitSchedulerTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self._orig = (
            config.AUTH_DIR, config.UPSTREAM_CONFIG, config.UPSTREAM_DIR,
            config.DB_PATH, config.GLOBAL_AUTO_INIT,
        )
        config.AUTH_DIR = root / 'auths'
        config.AUTH_DIR.mkdir()
        config.UPSTREAM_DIR = root
        config.UPSTREAM_CONFIG = root / 'config.json'
        config.UPSTREAM_CONFIG.write_text(
            json.dumps({'state_file': './data/state.json'}), encoding='utf-8')
        self.state_path = root / 'data' / 'state.json'
        self.state_path.parent.mkdir(parents=True)
        config.DB_PATH = root / 'sched.db'
        config.GLOBAL_AUTO_INIT = True
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        db.connect()
        globalinit._failed_at.clear()
        realm.invalidate()
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        globalinit._failed_at.clear()
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        (config.AUTH_DIR, config.UPSTREAM_CONFIG, config.UPSTREAM_DIR,
         config.DB_PATH, config.GLOBAL_AUTO_INIT) = self._orig

    def _write_global(self, uid: str) -> None:
        (config.AUTH_DIR / f'workbuddy-{uid}.json').write_text(json.dumps({
            'account': {'uid': uid, 'nickname': uid},
            'auth': {
                'accessToken': 'AT-' + uid,
                'refreshToken': 'RT-' + uid,
                'expiresAt': 4102444800,
                'domain': 'www.workbuddy.ai',
                'realm': 'global',
            },
        }), encoding='utf-8')

    def _write_state_14017(self, *uids: str) -> None:
        self.state_path.write_text(json.dumps({
            'accounts': {
                u: {
                    'until': '2099-01-01T00:00:00Z',
                    'reason': '429 code=14017 trial not activated',
                    'disabled': False,
                    'manual_disabled': False,
                    'cool_kind': 1,
                }
                for u in uids
            },
        }), encoding='utf-8')

    def test_skips_when_disabled_updating_empty_or_disconnected(self) -> None:
        self._write_global('g1')
        self._write_state_14017('g1')

        with mock.patch.object(config, 'GLOBAL_AUTO_INIT', False), \
             mock.patch.object(wb2api, 'get_status', new=mock.AsyncMock()) as st:
            out = asyncio.run(globalinit.run_14017_once(now=100.0))
        self.assertEqual(out['skipped'], 'disabled')
        st.assert_not_awaited()

        with mock.patch.object(globalinit.updater, 'is_running', return_value=True), \
             mock.patch.object(wb2api, 'get_status', new=mock.AsyncMock()) as st:
            out = asyncio.run(globalinit.run_14017_once(now=100.0))
        self.assertEqual(out['skipped'], 'updating')
        st.assert_not_awaited()

        self._write_state_14017()
        with mock.patch.object(wb2api, 'get_status', new=mock.AsyncMock()) as st:
            out = asyncio.run(globalinit.run_14017_once(now=100.0))
        self.assertEqual(out['skipped'], 'none')
        st.assert_not_awaited()

        self._write_state_14017('g1')
        with mock.patch.object(wb2api, 'get_status',
                               new=mock.AsyncMock(return_value={'connected': False})), \
             mock.patch.object(tencent, 'init_global_account', new=mock.AsyncMock()) as init_fn:
            out = asyncio.run(globalinit.run_14017_once(now=100.0))
        self.assertEqual(out['skipped'], 'disconnected')
        init_fn.assert_not_awaited()

    def test_heals_14017_accounts_and_clears_cooling_in_one_batch(self) -> None:
        self._write_global('g1')
        self._write_global('g2')
        self._write_state_14017('g1', 'g2')

        init_ok = {
            'ok': True, 'registered': True, 'trial_claimed': True,
            'region': 'SG', 'region_source': 'detected', 'activated': True,
            'message': '已自动检测地区（SG）并完成激活；trial 已领取',
        }
        with mock.patch.object(wb2api, 'get_status',
                               new=mock.AsyncMock(return_value={'connected': True})), \
             mock.patch.object(tencent, 'init_global_account',
                               new=mock.AsyncMock(return_value=init_ok)) as init_fn, \
             mock.patch.object(wb2api, '_set_upstream_running',
                               new=mock.AsyncMock(side_effect=[(True, 'stopped'), (True, 'started')])) as ctl, \
             mock.patch.object(creditsvc, 'get_credits',
                               new=mock.AsyncMock(return_value=(True, 350, 'ok', False, None, []))):
            out = asyncio.run(globalinit.run_14017_once(now=1000.0))

        self.assertEqual(out['processed'], 2)
        self.assertEqual(out['succeeded'], 2)
        self.assertEqual(out['activated'], 2)
        self.assertEqual(out['cooling_cleared'], 2)
        self.assertEqual(init_fn.await_count, 2)
        self.assertEqual(ctl.await_count, 2)
        self.assertEqual(wb2api.cooling_14017_uids(), [])

    def test_failure_backoff_prevents_repeated_hits_until_window_expires(self) -> None:
        self._write_global('g-bad')
        self._write_state_14017('g-bad')
        init_fail = {
            'ok': False, 'registered': False, 'trial_claimed': False,
            'region': 'US', 'region_source': '', 'activated': False,
            'message': '检测到的地区不在白名单',
        }
        with mock.patch.object(wb2api, 'get_status',
                               new=mock.AsyncMock(return_value={'connected': True})), \
             mock.patch.object(tencent, 'init_global_account',
                               new=mock.AsyncMock(return_value=init_fail)) as init_fn:
            first = asyncio.run(globalinit.run_14017_once(now=1000.0))
            second = asyncio.run(globalinit.run_14017_once(now=1100.0))
            third = asyncio.run(globalinit.run_14017_once(
                now=1000.0 + globalinit._FAIL_BACKOFF_SECONDS + 1.0))

        self.assertEqual(first['failed'], 1)
        self.assertEqual(second['skipped'], 'backoff')
        self.assertEqual(third['failed'], 1)
        self.assertEqual(init_fn.await_count, 2, '退避窗口内不该重打腾讯')


class GlobalInitRoutesAndUploadTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self._orig = (
            config.AUTH_DIR, config.DB_PATH, config.USERS_FILE,
            config.UPSTREAM_CONFIG, config.UPSTREAM_DIR, config.GLOBAL_AUTO_INIT,
        )
        config.AUTH_DIR = root / 'auths'
        config.AUTH_DIR.mkdir()
        config.DB_PATH = root / 'routes.db'
        config.USERS_FILE = root / 'users.json'
        config.UPSTREAM_DIR = root
        config.UPSTREAM_CONFIG = root / 'config.json'
        config.UPSTREAM_CONFIG.write_text(
            json.dumps({'state_file': './data/state.json'}), encoding='utf-8')
        self.state_path = root / 'data' / 'state.json'
        self.state_path.parent.mkdir(parents=True)
        self.state_path.write_text(json.dumps({'accounts': {}}), encoding='utf-8')
        config.GLOBAL_AUTO_INIT = True
        realm.invalidate()

        if db._conn is not None:
            db._conn.close()
        db._conn = None
        db.connect()
        security._fail.clear()
        security._user_fail.clear()
        security.save_users({'secret': 'S' * 32, 'users': [
            {'username': 'admin', 'role': 'admin',
             'pwd_hash': security.make_hash('admin-pw')}], 'api_keys': []})

        app = FastAPI()
        app.include_router(auth_router.router)
        app.include_router(tokens_router.router)
        app.include_router(accounts_router.router)
        self.client = TestClient(app)
        r = self.client.post('/api/login', json={'username': 'admin', 'password': 'admin-pw'})
        self.assertEqual(r.status_code, 200, r.text)
        self.client.cookies.update(dict(r.cookies))
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        self.client.cookies.clear()
        security._fail.clear()
        security._user_fail.clear()
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        (config.AUTH_DIR, config.DB_PATH, config.USERS_FILE,
         config.UPSTREAM_CONFIG, config.UPSTREAM_DIR, config.GLOBAL_AUTO_INIT) = self._orig

    def _write_account(self, uid: str, realm_val: str = 'global') -> str:
        name = f'workbuddy-{uid}.json'
        domain = 'www.workbuddy.ai' if realm_val == 'global' else 'copilot.tencent.com'
        (config.AUTH_DIR / name).write_text(json.dumps({
            'account': {'uid': uid, 'nickname': f'User-{uid}'},
            'auth': {
                'accessToken': f'AT-{uid}',
                'refreshToken': f'RT-{uid}',
                'expiresAt': 4102444800,
                'domain': domain,
                'realm': realm_val,
            },
        }), encoding='utf-8')
        return name

    def test_single_account_init_endpoint(self) -> None:
        fname = self._write_account('g-single', 'global')
        self.state_path.write_text(json.dumps({
            'accounts': {
                'g-single': {
                    'until': '2099-01-01T00:00:00Z',
                    'reason': '14017',
                    'disabled': False,
                    'manual_disabled': False,
                },
            },
        }), encoding='utf-8')
        init_ok = {
            'ok': True, 'registered': True, 'trial_claimed': True,
            'region': 'SG', 'region_source': 'explicit', 'activated': True,
            'message': '地区已提交（SG）；trial 已领取',
        }
        with mock.patch.object(tencent, 'init_global_account',
                               new=mock.AsyncMock(return_value=init_ok)) as init_fn, \
             mock.patch.object(wb2api, '_set_upstream_running',
                               new=mock.AsyncMock(side_effect=[(True, 'stopped'), (True, 'started')])), \
             mock.patch.object(creditsvc, 'get_credits',
                               new=mock.AsyncMock(return_value=(True, 350, 'ok', False, None, []))):
            r = self.client.post(f'/api/accounts/{fname}/init', json={'region': 'SG'})

        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body['ok'])
        self.assertTrue(body['cooling_cleared'])
        self.assertEqual(body['credits'], 350)
        self.assertEqual(body['region'], 'SG')
        self.assertEqual(init_fn.await_args.kwargs['region'], 'SG')

    def test_single_account_init_validates_region_and_handles_cn(self) -> None:
        fname_cn = self._write_account('cn-one', 'cn')
        r_bad = self.client.post(f'/api/accounts/{fname_cn}/init', json={'region': 'ZZ'})
        self.assertEqual(r_bad.status_code, 400)

        r_cn = self.client.post(f'/api/accounts/{fname_cn}/init')
        self.assertEqual(r_cn.status_code, 200, r_cn.text)
        self.assertTrue(r_cn.json()['ok'])
        self.assertTrue(r_cn.json()['skipped'])

        r_missing = self.client.post('/api/accounts/workbuddy-missing.json/init')
        self.assertEqual(r_missing.status_code, 404)

    def test_batch_auto_init_endpoint_only_14017(self) -> None:
        self._write_account('g-cool', 'global')
        self._write_account('g-ok', 'global')
        self._write_account('cn-skip', 'cn')
        self.state_path.write_text(json.dumps({
            'accounts': {
                'g-cool': {
                    'until': '2099-01-01T00:00:00Z',
                    'reason': 'code=14017',
                    'disabled': False,
                    'manual_disabled': False,
                },
            },
        }), encoding='utf-8')
        init_ok = {
            'ok': True, 'registered': True, 'trial_claimed': True,
            'region': 'SG', 'region_source': 'detected', 'activated': True,
            'message': '已自动检测地区（SG）并完成激活；trial 已领取',
        }
        with mock.patch.object(tencent, 'init_global_account',
                               new=mock.AsyncMock(return_value=init_ok)) as init_fn, \
             mock.patch.object(wb2api, '_set_upstream_running',
                               new=mock.AsyncMock(side_effect=[(True, 'stopped'), (True, 'started')])), \
             mock.patch.object(creditsvc, 'get_credits',
                               new=mock.AsyncMock(return_value=(True, 350, 'ok', False, None, []))):
            r = self.client.post('/api/accounts/auto-init', json={'only_14017': True})

        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body['total'], 1)
        self.assertEqual(body['succeeded'], 1)
        self.assertEqual(body['cooling_cleared'], 1)
        self.assertEqual(body['results'][0]['uid'], 'g-cool')
        self.assertTrue(body['results'][0]['cooling_cleared'])
        self.assertEqual(body['results'][0]['credits'], 350)
        init_fn.assert_awaited_once()

    def test_batch_auto_init_rejects_invalid_region_and_non_default_only_14017(self) -> None:
        r_bad = self.client.post('/api/accounts/auto-init', json={'region': 'XX'})
        self.assertEqual(r_bad.status_code, 400)

        grp_dir = Path(self._tmp.name) / 'grp-auths'
        grp_dir.mkdir()
        grp = {'id': 9, 'name': 'B组', 'auth_dir': str(grp_dir),
               'is_default': False, 'base_url': 'http://127.0.0.1:9999'}
        with mock.patch('server.routers.accounts.upstreamsvc.get_upstream', return_value=grp):
            r_409 = self.client.post('/api/accounts/auto-init?upstream_id=9',
                                     json={'only_14017': True})
        self.assertEqual(r_409.status_code, 409)

    def test_upload_global_account_triggers_nonblocking_auto_init(self) -> None:
        payload = {
            'account': {'uid': 'up-gl-1', 'nickname': 'UpGlobal'},
            'auth': {
                'accessToken': 'AT-UP', 'refreshToken': 'RT-UP',
                'expiresAt': 4102444800, 'domain': 'www.workbuddy.ai', 'realm': 'global',
            },
        }
        init_ok = {
            'ok': True, 'registered': True, 'trial_claimed': True,
            'region': 'SG', 'region_source': 'detected', 'activated': True,
            'message': '已自动检测地区（SG）并完成激活；trial 已领取',
        }
        with mock.patch.object(tencent, 'init_global_account',
                               new=mock.AsyncMock(return_value=init_ok)) as init_fn, \
             mock.patch('server.routers.accounts.reload.request_reload_or_restart'):
            r = self.client.post('/api/accounts/upload', files=[
                ('files', ('up-gl.json', json.dumps(payload), 'application/json')),
            ])
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body['ok'])
        self.assertEqual(body['added'][0]['uid'], 'up-gl-1')
        self.assertTrue(body['added'][0]['init']['ok'])
        self.assertEqual(body['added'][0]['init']['region'], 'SG')
        init_fn.assert_awaited_once()

        # 初始化抛异常时不阻断导入，也不泄露内部异常细节
        payload2 = {
            'account': {'uid': 'up-gl-2', 'nickname': 'UpGlobal2'},
            'auth': {
                'accessToken': 'AT-UP2', 'refreshToken': 'RT-UP2',
                'expiresAt': 4102444800, 'domain': 'www.workbuddy.ai', 'realm': 'global',
            },
        }
        with mock.patch.object(tencent, 'init_global_account',
                               new=mock.AsyncMock(side_effect=RuntimeError('secret-internal-boom'))), \
             mock.patch('server.routers.accounts.reload.request_reload_or_restart'):
            r2 = self.client.post('/api/accounts/upload', files=[
                ('files', ('up-gl-2.json', json.dumps(payload2), 'application/json')),
            ])
        self.assertEqual(r2.status_code, 200, r2.text)
        body2 = r2.json()
        self.assertTrue(body2['ok'])
        self.assertEqual(body2['added'][0]['uid'], 'up-gl-2')
        self.assertFalse(body2['added'][0]['init']['ok'])
        self.assertNotIn('secret-internal-boom', r2.text)
        self.assertTrue((config.AUTH_DIR / 'workbuddy-up-gl-2.json').exists())

        # 关闭 WB_GLOBAL_AUTO_INIT 后导入国际版不调 init_global_account
        payload3 = {
            'account': {'uid': 'up-gl-3', 'nickname': 'UpGlobal3'},
            'auth': {
                'accessToken': 'AT-UP3', 'refreshToken': 'RT-UP3',
                'expiresAt': 4102444800, 'domain': 'www.workbuddy.ai', 'realm': 'global',
            },
        }
        with mock.patch.object(config, 'GLOBAL_AUTO_INIT', False), \
             mock.patch.object(tencent, 'init_global_account', new=mock.AsyncMock()) as init_off, \
             mock.patch('server.routers.accounts.reload.request_reload_or_restart'):
            r3 = self.client.post('/api/accounts/upload', files=[
                ('files', ('up-gl-3.json', json.dumps(payload3), 'application/json')),
            ])
        self.assertEqual(r3.status_code, 200, r3.text)
        self.assertNotIn('init', r3.json()['added'][0])
        init_off.assert_not_awaited()

    def test_non_default_group_single_init_skips_default_state_and_uses_risk_cache(self) -> None:
        grp_dir = Path(self._tmp.name) / 'grp-single-auths'
        grp_dir.mkdir()
        fname = 'workbuddy-g-grp.json'
        (grp_dir / fname).write_text(json.dumps({
            'account': {'uid': 'g-grp', 'nickname': 'GrpGlobal'},
            'auth': {
                'accessToken': 'AT-GRP', 'refreshToken': 'RT-GRP',
                'expiresAt': 4102444800, 'domain': 'www.workbuddy.ai', 'realm': 'global',
            },
        }), encoding='utf-8')
        grp = {'id': 11, 'name': 'C组', 'auth_dir': str(grp_dir),
               'is_default': False, 'base_url': 'http://127.0.0.1:9998'}
        init_ok = {
            'ok': True, 'registered': True, 'trial_claimed': True,
            'region': 'SG', 'region_source': 'detected', 'activated': True,
            'message': '已自动检测地区（SG）并完成激活；trial 已领取',
        }
        with mock.patch('server.routers.accounts.upstreamsvc.get_upstream', return_value=grp), \
             mock.patch.object(tencent, 'init_global_account',
                               new=mock.AsyncMock(return_value=init_ok)) as init_fn, \
             mock.patch.object(wb2api, 'clear_14017_cooling', new=mock.AsyncMock()) as clr, \
             mock.patch.object(creditsvc, 'get_credits',
                               new=mock.AsyncMock(return_value=(True, 350, 'ok', False, None, []))):
            r = self.client.post(f'/api/accounts/{fname}/init?upstream_id=11')

        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body['ok'])
        self.assertFalse(body['cooling_cleared'])
        clr.assert_not_awaited()
        sent_auth = init_fn.await_args.args[0]
        self.assertTrue(sent_auth.get('_risk_cached'), '非默认分组必须只读本地风险缓存')

    def test_api_token_scope_enforced_on_init_endpoints(self) -> None:
        fname = self._write_account('g-tok', 'global')
        ro = self.client.post('/api/tokens', json={'name': 'ro', 'scope': 'readonly'}).json()['token']
        adm = self.client.post('/api/tokens', json={'name': 'adm', 'scope': 'admin'}).json()['token']
        self.client.cookies.clear()

        r_ro1 = self.client.post(f'/api/accounts/{fname}/init',
                                 headers={'Authorization': f'Bearer {ro}'})
        r_ro2 = self.client.post('/api/accounts/auto-init',
                                 headers={'Authorization': f'Bearer {ro}'})
        self.assertEqual(r_ro1.status_code, 403)
        self.assertEqual(r_ro2.status_code, 403)

        init_ok = {
            'ok': True, 'registered': True, 'trial_claimed': True,
            'region': 'SG', 'region_source': 'detected', 'activated': False,
            'message': 'trial 此前已领取（幂等）',
        }
        with mock.patch.object(tencent, 'init_global_account',
                               new=mock.AsyncMock(return_value=init_ok)), \
             mock.patch.object(creditsvc, 'get_credits',
                               new=mock.AsyncMock(return_value=(True, 350, 'ok', False, None, []))):
            r_adm = self.client.post(f'/api/accounts/{fname}/init',
                                     headers={'Authorization': f'Bearer {adm}'})
        self.assertEqual(r_adm.status_code, 200, r_adm.text)
        self.assertTrue(r_adm.json()['ok'])


if __name__ == '__main__':
    unittest.main()
