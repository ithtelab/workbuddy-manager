"""同址独立目录的启停只修改分组本身，不碰默认上游的同 uid 账号。"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from fastapi import HTTPException

from server import config, upstreamsvc
from server.routers import accounts
from server.services import accountcache, credits, grouppool, reload, wb2api


class LocalGroupDisabledTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.main = root / 'default'
        self.local = root / 'local'
        self.main.mkdir()
        self.local.mkdir()
        self.group = {
            'id': 3, 'name': 'local', 'auth_dir': str(self.local), 'is_default': False,
            'api_key': '', 'base_url': 'http://localhost:9763/', 'container': 'shared',
        }
        self.enterContext(mock.patch.object(config, 'AUTH_DIR', self.main))
        self.enterContext(mock.patch.object(config, 'WB2API_BASE', 'http://127.0.0.1:9763'))
        self.enterContext(mock.patch.object(config, 'upstream_api_key', return_value=''))
        self.enterContext(mock.patch.object(upstreamsvc, 'get_upstream', return_value=self.group))
        self.enterContext(mock.patch.object(credits, 'snapshot_entries', return_value={'accounts': []}))
        self.enterContext(mock.patch.object(accountcache, '_cache', {}))
        self.enterContext(mock.patch.object(grouppool, '_runtime_by_group', {}))
        self.calls = [
            self.enterContext(mock.patch.object(owner, name, side_effect=AssertionError(name)))
            for owner, name in (
                (wb2api, 'set_manual_disabled'), (wb2api, 'account_disabled'),
                (wb2api, 'revive_account'), (wb2api, 'get_status'),
                (wb2api, 'restart_container'),
            )
        ]
        self.name = 'workbuddy-a.json'
        self.put(self.main, 'a')
        self.put(self.local, 'a')
        self.original = (self.main / self.name).read_bytes()

    def tearDown(self):
        for call in self.calls:
            call.assert_not_called()
        self.assertEqual([f.name for f in self.main.iterdir()], [self.name])
        self.assertEqual((self.main / self.name).read_bytes(), self.original)

    @staticmethod
    def put(directory: Path, uid: str):
        record = {'account': {'uid': uid}, 'auth': {'accessToken': directory.name + '-token'}}
        (directory / f'workbuddy-{uid}.json').write_text(json.dumps(record), encoding='utf-8')

    async def toggle(self, disabled, filename=None):
        return await accounts.account_set_disabled(
            filename or self.name, {'disabled': disabled}, upstream_id=3, user={'role': 'admin'})

    def live_uids(self):
        return [a['uid'] for a in grouppool.group_pool_status(self.group)['accounts']]

    async def test_local_toggle_idempotent_and_visible_to_next_request(self):
        contents = (self.local / self.name).read_bytes()
        accountcache.put((3,), {'group': 'local'})
        accountcache.put((None,), {'group': 'default'})
        self.assertEqual(self.live_uids(), ['a'])
        result = await self.toggle(True)
        self.assertTrue(result['ok'])
        self.assertTrue(result['changed'])
        self.assertFalse(result['reload_triggered'])
        self.assertEqual(result['via'], 'rename')
        self.assertEqual(self.live_uids(), [])
        self.assertIsNone(accountcache.get((3,)))
        self.assertEqual(accountcache.get((None,)), {'group': 'default'})
        self.assertFalse((await self.toggle(True))['changed'])
        result = await self.toggle(False)  # 页面还持有未改名的文件名
        self.assertTrue(result['changed'])
        self.assertFalse(result['reload_triggered'])
        self.assertEqual(self.live_uids(), ['a'])
        self.assertEqual((self.local / self.name).read_bytes(), contents)
        self.assertFalse((await self.toggle(False, self.name + '.disabled'))['changed'])

    async def test_local_batch_handles_missing_file_and_never_restarts_shared_container(self):
        self.put(self.local, 'b')
        files = [self.name, 'workbuddy-missing.json', 'workbuddy-b.json']
        for disabled in (True, False):
            result = await accounts.accounts_batch_set_disabled(
                {'upstream_id': 3, 'files': files, 'disabled': disabled}, user={'role': 'admin'})
            self.assertEqual((result['succeeded'], result['failed']), (2, 1))
            self.assertFalse(result['reload_triggered'])
            self.assertFalse(result['results'][1]['ok'])
            self.assertEqual(self.live_uids(), [] if disabled else ['a', 'b'])

    async def test_local_ban_is_not_cleared_by_manual_enable(self):
        await self.toggle(True)
        grouppool._classify_failure(
            grouppool._group_key(self.group), 'a', 'model', 403, 11140, 'request illegal')
        with self.assertRaises(HTTPException) as failure:
            await self.toggle(False)
        self.assertEqual(failure.exception.status_code, 409)
        self.assertEqual(self.live_uids(), [])
        self.assertTrue(grouppool.local_account_disabled(self.group, 'a'))

    async def test_conflicting_files_are_never_overwritten_or_reported_as_success(self):
        active = self.local / self.name
        inactive = self.local / (self.name + '.disabled')
        original = active.read_bytes()
        inactive.write_bytes(self.original)
        for disabled in (True, False):
            with self.assertRaises(HTTPException) as failure:
                await self.toggle(disabled)
            self.assertEqual(failure.exception.status_code, 400)
            self.assertEqual(active.read_bytes(), original)
            self.assertEqual(inactive.read_bytes(), self.original)

    async def test_directory_cannot_be_renamed_as_account(self):
        directory = self.local / 'workbuddy-b.json'
        directory.mkdir()
        for disabled in (True, False):
            with self.assertRaises(HTTPException) as failure:
                await self.toggle(disabled, directory.name)
            self.assertIn(failure.exception.status_code, (400, 409))
        self.assertTrue(directory.is_dir())

    async def test_remote_group_still_uses_its_own_admin_api(self):
        self.group.update(base_url='http://127.0.0.1:9764', api_key='test-key')
        with mock.patch.object(wb2api, 'set_manual_disabled', return_value=(True, 'ok', 'ok')) as disable:
            result = await self.toggle(True)
        self.assertEqual(result['via'], 'manual_disabled')
        self.assertTrue((self.local / self.name).is_file())
        disable.assert_awaited_once_with(
            'a', True, '面板手动停用', base_url=self.group['base_url'], api_key='test-key')

    async def test_login_and_relogin_keep_shared_upstream_out_of_the_flow(self):
        result = {'uid': 'a', 'access_token': 'new-local', 'refresh_token': 'new-refresh',
                  'realm': 'cn', 'expires_at': 4102444800, 'nickname': 'local'}
        with mock.patch.object(accounts, '_login_targets', {'relogin': 'a'}), \
             mock.patch.object(accounts, '_schedule_revive_after_login') as revive, \
             mock.patch.object(credits, 'clear_session_dead'), \
             mock.patch.object(reload, 'request_reload_or_restart') as hotload:
            await accounts._revive_after_login('a', self.group)
            saved = await accounts._finish_and_revive(result, 'cn', '', 'login', self.group)
            self.assertTrue(saved['updated'])
            out = await accounts._finish_and_revive(result, 'cn', '', 'relogin', self.group)
            self.assertTrue(out['revive']['ok'])
            self.assertFalse(out['revive']['attempted'])
            hotload.assert_not_called()
            revive.assert_not_called()
        self.assertEqual(wb2api.read_account_file(self.name, self.local)['auth']['accessToken'], 'new-local')

    async def test_relogin_never_clears_local_protection(self):
        await self.toggle(True)
        out = await accounts._revive_inline('a', self.group)
        self.assertFalse(out['ok'])
        self.assertTrue(out['still_disabled'])
        self.assertEqual(self.live_uids(), [])
        await self.toggle(False)
        grouppool._classify_failure(
            grouppool._group_key(self.group), 'a', 'model', 403, 11140, 'request illegal')
        out = await accounts._revive_inline('a', self.group)
        self.assertFalse(out['ok'])
        self.assertTrue(out['still_disabled'])
        self.assertTrue(grouppool.local_account_disabled(self.group, 'a'))

    async def test_successful_relogin_matches_normalized_directory(self):
        alias = {**self.group, 'auth_dir': str(self.local) + '/./'}
        target = {**self.group, 'auth_dir': str(self.local.resolve())}
        before = grouppool._group_key(alias)
        grouppool._classify_failure(before, 'a', 'chat', 401, 401, 'access token revoked')
        self.assertTrue(grouppool.local_account_disabled(target, 'a'))
        result = {'uid': 'a', 'access_token': 'new-at', 'refresh_token': 'new-rt',
                  'realm': 'cn', 'expires_at': 4102444800, 'nickname': 'local'}
        with mock.patch.object(accounts, '_login_targets', {'login': 'a'}), \
             mock.patch.object(credits, 'clear_session_dead'):
            saved = await accounts._finish_and_revive(result, 'cn', '', 'login', target)
        self.assertTrue(saved['revive']['ok'])
        self.assertFalse(grouppool.local_account_disabled(alias, 'a'))
        self.assertEqual(before, grouppool._group_key(target))

    async def test_local_changes_cannot_restart_or_probe_shared_instance(self):
        with mock.patch.object(reload, '_request_group_reload') as hotload, \
             mock.patch.object(reload, '_restart_container_bg') as background:
            self.assertFalse(reload.request_reload_or_restart('a', upstream=self.group))
            self.assertFalse(reload.request_restart(self.group))
            self.assertFalse((await reload.restart_now(upstream=self.group))[0])
            hotload.assert_not_called()
            background.assert_not_called()

    async def test_local_refresh_does_not_need_upstream_reload(self):
        result = {'uid': 'a', 'nickname': 'local', 'message': '续期成功', 'ok': True, 'expires_at': 4102444800}
        with mock.patch.object(accounts, '_refresh_one_token', return_value=result), \
             mock.patch.object(reload, 'restart_now') as restart:
            one = await accounts.account_refresh(self.name, upstream_id=3, user={'role': 'admin'})
            all_tokens = await accounts.refresh_all_tokens(upstream_id=3, user={'role': 'admin'})
            restart.assert_not_called()
        self.assertTrue(one['ok'])
        self.assertFalse(one['reload_triggered'])
        self.assertIn('本地分组', one['message'])
        self.assertEqual(all_tokens['succeeded'], 1)
        self.assertFalse(all_tokens['reload_required'])
        self.assertFalse(all_tokens['reload_triggered'])
        self.assertFalse(all_tokens['reload_error'])
