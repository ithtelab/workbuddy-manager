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
                (reload, 'request_restart'), (reload, 'request_reload_or_restart'),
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
