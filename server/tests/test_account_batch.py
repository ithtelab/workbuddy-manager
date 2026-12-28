"""批量管理账号（issue #553）：批量停用 / 启用 / 删除。

钉住批量端点与单账号端点**必须一致**、又**必须不同**的几件事：

  1. 批量停用逐账号复用单账号路径：优先上游 `manual_disabled` 状态位，不可用时
     回退改名；单条失败不中断整批，结果逐条给出成功/失败原因。
  2. 改名回退需要上游重载——整批**只触发一次**（逐条重载会把上游重启 N 遍）。
  3. 删除是不可逆的凭证文件删除：只对会话管理员开放（API Token 不行），
     删完忘掉积分快照缓存、失效列表缓存，同样只重载一次。
  4. 文件名仍走白名单校验：目录穿越不能借批量入口绕过（只记该条失败）。
  5. 前端入口与文案真的接上了（选中 → 调用 API → 提示）。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, db, security  # noqa: E402
from server.routers import accounts as acct_router  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
UID1 = '553aaaaabbbbcccc0001'
UID2 = '553aaaaabbbbcccc0002'
UID3 = '553aaaaabbbbcccc0003'


def _auth_doc(uid: str, nickname: str) -> dict:
    return {
        'account': {'uid': uid, 'nickname': nickname, 'enterpriseId': 'e'},
        'auth': {'accessToken': 'tok-' + uid, 'refreshToken': 'ref-' + uid,
                 'expiresAt': 4102444800, 'domain': 'copilot.tencent.com',
                 'realm': 'cn'},
    }


class BatchRouteTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self._orig = (config.AUTH_DIR, config.DB_PATH, config.USERS_FILE)
        config.AUTH_DIR = self.dir / 'auths'
        config.AUTH_DIR.mkdir()
        config.DB_PATH = self.dir / 'test.db'
        config.USERS_FILE = self.dir / 'users.json'
        db._conn = None
        db.connect()
        security.save_users({
            'secret': 'S',
            'users': [
                {'username': 'admin', 'role': 'admin', 'pwd_hash': security.make_hash('p')},
                {'username': 'viewer', 'role': 'viewer', 'pwd_hash': security.make_hash('p')},
            ],
            'api_keys': [],
        })
        self.f1 = f'workbuddy-{UID1}.json'
        self.f2 = f'workbuddy-{UID2}.json'
        (config.AUTH_DIR / self.f1).write_text(
            json.dumps(_auth_doc(UID1, '一号'), ensure_ascii=False), encoding='utf-8')
        (config.AUTH_DIR / self.f2).write_text(
            json.dumps(_auth_doc(UID2, '二号'), ensure_ascii=False), encoding='utf-8')

        from fastapi.testclient import TestClient
        from server.main import app
        self.client = TestClient(app)

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.AUTH_DIR, config.DB_PATH, config.USERS_FILE = self._orig
        try:
            self._tmp.cleanup()
        except PermissionError:
            pass

    def _login(self, username: str) -> None:
        r = self.client.post('/api/login', json={'username': username, 'password': 'p'})
        self.assertEqual(r.status_code, 200, r.text)

    def _names(self) -> list[str]:
        return sorted(p.name for p in config.AUTH_DIR.iterdir() if not p.match('.wb-refresh-*.lock'))

    # ── 权限 ─────────────────────────────────────────────────

    def test_anonymous_requires_login(self) -> None:
        for path, payload in (
            ('/api/accounts/batch-disabled', {'files': [self.f1], 'disabled': True}),
            ('/api/accounts/batch-delete', {'files': [self.f1]}),
        ):
            r = self.client.post(path, json=payload)
            self.assertEqual(r.status_code, 401, f'{path}: {r.text}')

    def test_viewer_forbidden(self) -> None:
        self._login('viewer')
        for path, payload in (
            ('/api/accounts/batch-disabled', {'files': [self.f1], 'disabled': True}),
            ('/api/accounts/batch-delete', {'files': [self.f1]}),
        ):
            r = self.client.post(path, json=payload)
            self.assertEqual(r.status_code, 403, f'{path}: {r.text}')
        self.assertEqual(self._names(), [self.f1, self.f2])

    # ── 参数校验 ─────────────────────────────────────────────

    def test_body_validation(self) -> None:
        self._login('admin')
        bad_payloads = [
            ({'files': [self.f1], 'disabled': 'true'}, 'disabled 非布尔'),
            ({'files': [self.f1], 'disabled': 1}, 'disabled 是数字'),
            ({'disabled': True}, '缺 files'),
            ({'files': [], 'disabled': True}, '空 files'),
            ({'files': self.f1, 'disabled': True}, 'files 不是数组'),
            ({'files': ['', self.f1], 'disabled': True}, 'files 含空串'),
            ({'files': [self.f1], 'disabled': True, 'upstream_id': 'abc'}, 'upstream_id 非法'),
            ({'files': [self.f1], 'disabled': True, 'upstream_id': True}, 'upstream_id 是布尔'),
        ]
        for payload, why in bad_payloads:
            r = self.client.post('/api/accounts/batch-disabled', json=payload)
            self.assertEqual(r.status_code, 400, f'{why}: {r.text}')
        for payload, why in [
            ({}, '缺 files'),
            ({'files': ['  ']}, 'files 含空白'),
            ({'files': [self.f1], 'upstream_id': 'abc'}, 'upstream_id 非法'),
        ]:
            r = self.client.post('/api/accounts/batch-delete', json=payload)
            self.assertEqual(r.status_code, 400, f'{why}: {r.text}')

    def test_unknown_upstream_id_is_404(self) -> None:
        self._login('admin')
        r = self.client.post('/api/accounts/batch-disabled',
                             json={'files': [self.f1], 'disabled': True, 'upstream_id': 999999})
        self.assertEqual(r.status_code, 404, r.text)

    # ── 批量停用 / 启用 ─────────────────────────────────────

    def test_disable_uses_state_bit_for_all_without_rename(self) -> None:
        self._login('admin')
        calls: list[tuple] = []

        async def fake_manual(uid: str, disabled: bool, reason: str = '', **kw: object):
            calls.append((uid, disabled, reason))
            return True, '已通过上游状态位停用', 'ok'

        reload_calls: list = []

        def fake_reload(upstream=None):
            reload_calls.append(upstream)
            return True

        with mock.patch.object(acct_router.wb2api, 'set_manual_disabled', fake_manual), \
             mock.patch('server.routers.accounts.reload.request_restart', fake_reload):
            r = self.client.post('/api/accounts/batch-disabled',
                                 json={'files': [self.f1, self.f2], 'disabled': True})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertTrue(data['ok'])
        self.assertEqual((data['total'], data['succeeded'], data['failed']), (2, 2, 0))
        self.assertFalse(data['reload_triggered'])
        self.assertEqual(reload_calls, [], '状态位路径不需要重载')
        # 文件没被改名（走状态位才是「只摘流量、任务照常」）
        self.assertEqual(self._names(), [self.f1, self.f2])
        self.assertEqual({(u, d) for u, d, _ in calls}, {(UID1, True), (UID2, True)})
        self.assertTrue(all(x['via'] == 'manual_disabled' for x in data['results']))

    def test_disable_falls_back_to_rename_and_reloads_once(self) -> None:
        self._login('admin')
        reload_calls: list = []

        async def fake_manual(uid: str, disabled: bool, reason: str = '', **kw: object):
            return False, '上游未启用管理接口', 'no_route'

        def fake_reload(upstream=None):
            reload_calls.append(upstream)
            return True

        with mock.patch.object(acct_router.wb2api, 'set_manual_disabled', fake_manual), \
             mock.patch('server.routers.accounts.reload.request_restart', fake_reload):
            r = self.client.post('/api/accounts/batch-disabled',
                                 json={'files': [self.f1, self.f2], 'disabled': True})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual((data['succeeded'], data['failed']), (2, 0))
        self.assertTrue(data['reload_triggered'])
        self.assertEqual(len(reload_calls), 1, '批量改名回退只能重载一次上游')
        self.assertEqual(self._names(), [self.f1 + '.disabled', self.f2 + '.disabled'])
        self.assertTrue(all(x['via'] == 'rename' for x in data['results']))

    def test_reload_false_defers_reload_to_caller(self) -> None:
        self._login('admin')
        reload_calls: list = []

        async def fake_manual(uid: str, disabled: bool, reason: str = '', **kw: object):
            return False, '上游未启用管理接口', 'no_route'

        with mock.patch.object(acct_router.wb2api, 'set_manual_disabled', fake_manual), \
             mock.patch('server.routers.accounts.reload.request_restart',
                        lambda upstream=None: reload_calls.append(upstream) or True):
            r = self.client.post('/api/accounts/batch-disabled',
                                 json={'files': [self.f1], 'disabled': True, 'reload': False})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()['reload_triggered'])
        self.assertEqual(reload_calls, [])
        self.assertIn('请手动重启', r.json()['results'][0]['message'])

    def test_partial_failure_does_not_abort_batch(self) -> None:
        self._login('admin')
        missing = 'workbuddy-nosuchuuid0000.json'

        async def fake_manual(uid: str, disabled: bool, reason: str = '', **kw: object):
            return False, '上游未启用管理接口', 'no_route'

        reload_calls: list = []
        with mock.patch.object(acct_router.wb2api, 'set_manual_disabled', fake_manual), \
             mock.patch('server.routers.accounts.reload.request_restart',
                        lambda upstream=None: reload_calls.append(upstream) or True):
            r = self.client.post('/api/accounts/batch-disabled',
                                 json={'files': [missing, self.f1], 'disabled': True})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertFalse(data['ok'])
        self.assertEqual((data['total'], data['succeeded'], data['failed']), (2, 1, 1))
        self.assertFalse(data['results'][0]['ok'])
        self.assertTrue(data['results'][1]['ok'])
        self.assertEqual(self._names(), [self.f1 + '.disabled', self.f2])
        self.assertEqual(len(reload_calls), 1)

    def test_enable_clears_rename_and_state_bit(self) -> None:
        self._login('admin')
        (config.AUTH_DIR / self.f1).rename(config.AUTH_DIR / (self.f1 + '.disabled'))
        calls: list[tuple] = []

        async def fake_manual(uid: str, disabled: bool, reason: str = '', **kw: object):
            calls.append((uid, disabled))
            return True, '已通过上游状态位启用', 'ok'

        async def fake_revive(uid: str, **kw: object):
            return False, '', False

        with mock.patch.object(acct_router.wb2api, 'set_manual_disabled', fake_manual), \
             mock.patch.object(acct_router, '_revive_if_disabled', fake_revive), \
             mock.patch('server.routers.accounts.reload.request_restart',
                        lambda upstream=None: True):
            r = self.client.post('/api/accounts/batch-disabled',
                                 json={'files': [self.f1 + '.disabled'], 'disabled': False})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['succeeded'], 1)
        self.assertEqual(self._names(), [self.f1, self.f2], '改名标记没清掉')
        self.assertIn((UID1, False), calls)

    def test_illegal_filename_is_rejected_per_item(self) -> None:
        self._login('admin')
        outside = self.dir / 'outside.json'
        outside.write_text('{}', encoding='utf-8')
        async def fake_manual(uid: str, disabled: bool, reason: str = '', **kw: object):
            return False, 'no', 'no_route'
        with mock.patch.object(acct_router.wb2api, 'set_manual_disabled', fake_manual), \
             mock.patch('server.routers.accounts.reload.request_restart',
                        lambda upstream=None: True):
            r = self.client.post('/api/accounts/batch-disabled',
                                 json={'files': ['../outside.json', self.f1], 'disabled': True})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertFalse(data['results'][0]['ok'])
        self.assertTrue(data['results'][1]['ok'])
        self.assertTrue(outside.exists(), '目录穿越文件被删/改动了')
        self.assertEqual(self._names(), [self.f1 + '.disabled', self.f2])

    # ── 批量删除 ─────────────────────────────────────────────

    def test_batch_delete_removes_files_and_reports_partial(self) -> None:
        self._login('admin')
        missing = 'workbuddy-nosuchuuid0000.json'
        forgot: list[tuple[str, Path]] = []
        reload_calls: list = []
        with mock.patch('server.routers.accounts.creditsvc.forget',
                        lambda uid, directory: forgot.append((uid, directory))), \
             mock.patch('server.routers.accounts.reload.request_restart',
                        lambda upstream=None: reload_calls.append(upstream) or True):
            r = self.client.post('/api/accounts/batch-delete',
                                 json={'files': [self.f1, missing]})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertFalse(data['ok'])
        self.assertEqual((data['total'], data['succeeded'], data['failed']), (2, 1, 1))
        self.assertTrue(data['results'][0]['ok'])
        self.assertFalse(data['results'][1]['ok'])
        self.assertEqual(self._names(), [self.f2])
        self.assertEqual(forgot, [(UID1, config.AUTH_DIR)])
        self.assertEqual(len(reload_calls), 1)
        self.assertTrue(data['reload_triggered'])

    def test_batch_delete_all_missing_does_not_reload(self) -> None:
        self._login('admin')
        reload_calls: list = []
        with mock.patch('server.routers.accounts.reload.request_restart',
                        lambda upstream=None: reload_calls.append(upstream) or True):
            r = self.client.post('/api/accounts/batch-delete',
                                 json={'files': ['workbuddy-nosuchuuid0000.json']})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()['ok'])
        self.assertEqual(reload_calls, [], '一个都没删掉就不该重载上游')

    def test_batch_delete_accepts_disabled_form_and_rejects_traversal(self) -> None:
        self._login('admin')
        disabled_name = self.f2 + '.disabled'
        (config.AUTH_DIR / self.f2).rename(config.AUTH_DIR / disabled_name)
        outside = self.dir / 'outside.json'
        outside.write_text('{}', encoding='utf-8')
        with mock.patch('server.routers.accounts.creditsvc.forget'), \
             mock.patch('server.routers.accounts.reload.request_restart',
                        lambda upstream=None: True):
            r = self.client.post('/api/accounts/batch-delete',
                                 json={'files': ['../outside.json', disabled_name, self.f1]})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual(data['succeeded'], 2)
        self.assertEqual([x['ok'] for x in data['results']], [False, True, True])
        self.assertTrue(outside.exists(), '目录穿越文件被删了')
        self.assertEqual(self._names(), [])


class BatchFrontendWiringTest(unittest.TestCase):
    """前端入口必须真的接上：选区状态、复选框、API 调用与后端路径。"""

    PAGE = ROOT / 'web' / 'app' / '(main)' / 'accounts' / 'page.tsx'
    API = ROOT / 'web' / 'lib' / 'api.ts'

    def test_api_client_targets_batch_endpoints_with_body(self) -> None:
        api = self.API.read_text(encoding='utf-8')
        self.assertIn("'/api/accounts/batch-disabled'", api)
        self.assertIn("'/api/accounts/batch-delete'", api)
        self.assertIn('batchSetDisabled', api)
        self.assertIn('batchRemove', api)

    def test_page_has_selection_and_batch_actions(self) -> None:
        page = self.PAGE.read_text(encoding='utf-8')
        self.assertIn('selectedUids', page)
        self.assertIn('type="checkbox"', page)
        self.assertIn('accountApi.batchSetDisabled', page)
        self.assertIn('accountApi.batchRemove', page)
        self.assertIn('accounts.batchDeleteTitle', page)


if __name__ == '__main__':
    unittest.main()
