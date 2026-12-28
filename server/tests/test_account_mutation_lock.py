"""账号改名、移动和删除不能与同一目录的凭证轮换交错。只使用临时文件和模拟服务。"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from fastapi import HTTPException

from server import config, db, upstreamsvc
from server.routers import accounts
from server.services import accountrisk, creditqueue, credits, filelock, reload, renew, tencent, wb2api


class AccountMutationLockTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.src = root / 'a'
        self.dst = root / 'b'
        self.src.mkdir()
        self.dst.mkdir()
        self.path = self.src / 'workbuddy_legacy.json'
        self.stopped = self.path.with_name(self.path.name + '.disabled')
        self.raw = {'account': {'uid': 'legacy'}, 'auth': {
            'accessToken': 'before', 'refreshToken': 'fixture', 'expiresAt': 1, 'realm': 'cn'}}
        self.path.write_text(json.dumps(self.raw), encoding='utf-8')
        self.original = self.path.read_bytes()
        self.groups = {
            i: {'id': i, 'name': path.name, 'auth_dir': str(path), 'is_default': False,
                'base_url': 'http://127.0.0.1:1', 'api_key': ''}
            for i, path in ((1, self.src), (2, self.dst))
        }
        def patch(obj, name, **kw):
            return self.enterContext(mock.patch.object(obj, name, **kw))

        patch(config, 'AUTH_DIR', new=self.src)
        patch(accounts, '_group', side_effect=self.groups.__getitem__)
        patch(upstreamsvc, 'forward_api_key', return_value='')
        self.local = patch(upstreamsvc, 'uses_local_group_pool', return_value=False)
        self.manual = patch(wb2api, 'set_manual_disabled', return_value=(False, '', 'no_route'))
        patch(wb2api, 'account_disabled', return_value=False)
        patch(creditqueue, '_writes', new={})
        patch(creditqueue, 'note_manual_change')
        self.forget = patch(credits, 'forget')
        self.moved = patch(credits, 'move_session')
        self.added = patch(db, 'move_account_added')
        self.invalidate = patch(accounts, '_invalidate_account_cache')
        self.restart = patch(reload, 'request_restart', return_value=True)
        self.reload = patch(reload, 'request_reload_or_restart', return_value=True)

    def assert_no_changes(self):
        for action in (self.forget, self.moved, self.added, self.invalidate, self.restart, self.reload):
            action.assert_not_called()

    async def assert_busy(self, operation):
        with self.assertRaises(HTTPException) as failure:
            await operation
        self.assertEqual(failure.exception.status_code, 409)
        self.assertIn('续期', failure.exception.detail)

    def move(self):
        return accounts.account_move(self.path.name, {'to_upstream_id': 2}, 1)

    async def test_renewal_can_finish_before_delete_disable_or_move(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def rotate(_):
            started.set()
            await finish.wait()
            return True, 'ok', {'access_token': 'after', 'refresh_token': 'rotated'}

        with mock.patch.object(tencent, 'refresh_token', side_effect=rotate), \
                mock.patch.object(credits, 'credentials_changed'), \
                mock.patch.object(accountrisk, 'note_refresh_success'):
            task = asyncio.create_task(renew.refresh_and_save(
                self.path.name, self.src, renew._account_payload(self.raw, self.src)))
            try:
                await asyncio.wait_for(started.wait(), timeout=3)
                await self.assert_busy(accounts.account_delete(self.path.name, 1))
                await self.assert_busy(self.move())
                for local in (False, True):
                    self.local.return_value = local
                    await self.assert_busy(accounts.account_set_disabled(
                        self.path.name, {'disabled': True}, 1))
                self.assert_no_changes()
                self.assertEqual(self.path.read_bytes(), self.original)
                self.assertFalse(self.stopped.exists())
            finally:
                finish.set()
                result = await task
        self.assertTrue(result[0])
        updated = self.path.read_bytes()
        self.assertEqual(json.loads(updated)['auth']['refreshToken'], 'rotated')
        self.assertTrue((await self.move())['ok'])
        self.assertEqual((self.dst / self.path.name).read_bytes(), updated)
        self.added.assert_called_once_with('legacy', self.src, self.dst)

    async def test_destination_busy_releases_source_and_preserves_disabled_form_and_backup(self):
        self.path.rename(self.stopped)
        backup = self.dst / (self.path.name + '.bak')
        backup.write_bytes(b'backup')
        with filelock.refresh_lock(self.dst / self.path.name):
            await self.assert_busy(self.move())
            with filelock.refresh_lock(self.path):
                await self.assert_busy(accounts.account_set_disabled(self.stopped.name, {'disabled': False}, 1))
                await self.assert_busy(accounts.account_delete(self.stopped.name, 1))
        self.assert_no_changes()
        self.assertEqual(self.stopped.read_bytes(), self.original)
        self.assertEqual((await self.move())['file'], self.stopped.name)
        self.assertEqual((self.dst / self.stopped.name).read_bytes(), self.original)
        self.assertEqual(backup.read_bytes(), b'backup')
        for directory in (self.src, self.dst):
            lock = filelock.refresh_lock_path(directory / self.path.name)
            self.assertEqual(list(directory.glob('.wb-refresh-*.lock')), [lock])
            self.assertEqual(lock.read_bytes(), b'')

    async def test_batch_delete_skips_busy_and_does_not_reload_all_failed(self):
        other = self.src / 'workbuddy.json'
        other.write_text('{"uid":"other"}', encoding='utf-8')
        body = {'upstream_id': 1, 'files': [self.path.name, 'workbuddy-missing.json']}
        with filelock.refresh_lock(self.stopped):
            failed = await accounts.accounts_batch_delete(body)
            self.assertEqual(failed['failed'], 2)
            self.assertFalse(failed['reload_triggered'])
            self.assert_no_changes()
            body['files'].append(other.name)
            partial = await accounts.accounts_batch_delete(body)
        self.assertEqual([item['ok'] for item in partial['results']], [False, False, True])
        self.assertIn('续期', partial['results'][0]['message'])
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertFalse(other.exists())
        self.forget.assert_called_once_with('other', self.src)
        self.invalidate.assert_called_once_with(self.groups[1])
        self.restart.assert_called_once()
        self.assertTrue((await accounts.account_delete(self.path.name, 1))['success'])
        self.assertFalse(self.path.exists())
        self.assertEqual(filelock.refresh_lock_path(self.path).read_bytes(), b'')

    async def test_busy_rename_does_not_block_batch_or_remote_state_only_operation(self):
        other = self.src / 'workbuddy-other.json'
        other.write_text('{"account":{"uid":"other"}}', encoding='utf-8')
        with filelock.refresh_lock(self.path):
            result = await accounts.accounts_batch_set_disabled({
                'upstream_id': 1, 'files': [self.path.name, other.name], 'disabled': True})
            self.assertEqual([item['ok'] for item in result['results']], [False, True])
            self.assertIn('续期', result['results'][0]['message'])
            self.manual.return_value = (True, 'ok', 'ok')
            res = await accounts.account_set_disabled(self.path.name, {'disabled': True}, 1)
            self.assertEqual(res['via'], 'manual_disabled')
        self.restart.assert_called_once()
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertTrue((self.src / (other.name + '.disabled')).is_file())

    async def test_metadata_edits_return_conflict_and_retry_with_rotated_credentials(self):
        request = mock.Mock(body=mock.AsyncMock(return_value=b'{"credit_reserve":5}'))
        edits = (
            lambda: accounts.account_set_proxy(self.path.name, {'proxy': 'test'}, 1),
            lambda: accounts.account_set_weight(self.path.name, {'weight': 2}, 1),
            lambda: accounts.account_credit_reserve(self.path.name, request, {'credit_reserve': 5}, 1),
            lambda: accounts.account_set_skip_tasks({'uid': 'legacy', 'enabled': True, 'upstream_id': 1}),
        )
        with mock.patch.object(config, 'account_proxy'), mock.patch.object(accounts.security, 'audit') as audit, \
                mock.patch.object(credits, 'invalidate') as invalidate:
            with filelock.refresh_lock(self.stopped):
                for submit in edits:
                    await self.assert_busy(submit())
                self.assertEqual(self.path.read_bytes(), self.original)
                self.assert_no_changes()
                invalidate.assert_not_called()
                audit.assert_not_called()
                self.raw['auth']['refreshToken'] = 'rotated'
                self.path.write_text(json.dumps(self.raw), encoding='utf-8')
            for submit in edits:
                self.assertTrue((await submit())['ok'])
        self.assertEqual(json.loads(self.path.read_bytes()), {
            **self.raw, 'proxy': 'test', 'weight': 2, 'credit_reserve': 5, 'skip_tasks': True})

    async def test_old_script_replacing_credentials_during_fsync_cannot_be_overwritten(self):
        def replace(_fd):
            self.raw['auth']['refreshToken'] += 'x'
            self.path.write_text(json.dumps(self.raw), encoding='utf-8')

        with mock.patch.object(config, 'account_proxy'), mock.patch.object(tencent.os, 'fsync', side_effect=replace):
            for submit in (
                lambda: accounts.account_set_proxy(self.path.name, {'proxy': 'test'}, 1),
                lambda: accounts.account_set_weight(self.path.name, {'weight': 2}, 1),
                lambda: accounts.account_set_skip_tasks({'uid': 'legacy', 'enabled': True, 'upstream_id': 1}),
            ):
                with self.assertRaises(HTTPException) as failure:
                    await submit()
                self.assertEqual(failure.exception.status_code, 409)
                self.assertEqual(json.loads(self.path.read_bytes()), self.raw)
        self.assert_no_changes()
        self.assertFalse(list(self.src.glob('*.tmp')))

    async def test_skip_tasks_retry_never_changes_a_replacement_account(self):
        replacement = {'account': {'uid': 'legacy', 'enterpriseId': 'another'}}

        def swap(_fd):
            self.path.write_text(json.dumps(replacement), encoding='utf-8')

        with mock.patch.object(tencent.os, 'fsync', side_effect=swap) as sync:
            with self.assertRaises(HTTPException) as failure:
                await accounts.account_set_skip_tasks({'file': self.path.name, 'enabled': True, 'upstream_id': 1})
        self.assertEqual(failure.exception.status_code, 409)
        sync.assert_called_once()
        self.assertEqual(json.loads(self.path.read_bytes()), replacement)
        self.assert_no_changes()

    async def test_proxy_config_lock_spans_validation_and_account_write_in_that_order(self):
        events = []
        real_file_lock = filelock.file_lock
        real_write = tencent._atomic_write_json

        @contextmanager
        def observe(path):
            name = 'config' if path == config.UPSTREAM_CONFIG else 'account'
            with real_file_lock(path):
                events.append('enter ' + name)
                try:
                    yield
                finally:
                    events.append('exit ' + name)

        def write(*args, **kwargs):
            events.append('write')
            real_write(*args, **kwargs)

        with mock.patch.object(filelock, 'file_lock', side_effect=observe), \
                mock.patch.object(config, 'account_proxy', side_effect=lambda _: events.append('verify')), \
                mock.patch.object(credits, 'invalidate'), mock.patch.object(tencent, '_atomic_write_json', write):
            result = await accounts.account_set_proxy(self.path.name, {'proxy': 'test'}, 1)
        self.assertTrue(result['ok'])
        self.assertEqual(events, ['enter config', 'verify', 'enter account', 'write', 'exit account', 'exit config'])

    async def test_move_rejects_other_form_and_same_directory_without_side_effects(self):
        conflict = self.dst / self.stopped.name
        conflict.write_bytes(b'other')
        for target in (self.dst, self.src):
            self.groups[2]['auth_dir'] = str(target)
            with self.assertRaises(HTTPException) as failure:
                await self.move()
            self.assertEqual(failure.exception.status_code, 409)
        self.assertEqual(conflict.read_bytes(), b'other')
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assert_no_changes()

    async def test_lock_errors_and_nonregular_inputs_fail_closed(self):
        lock = filelock.refresh_lock_path(self.path)
        lock.write_bytes(b'not a lock')
        for op in (self.move(), accounts.account_delete(self.path.name, 1),
                   accounts.account_set_disabled(self.path.name, {'disabled': True}, 1)):
            with self.assertRaises(HTTPException) as failure:
                await op
            self.assertEqual(failure.exception.status_code, 400)
        self.assertEqual(lock.read_bytes(), b'not a lock')
        self.assertEqual(self.path.read_bytes(), self.original)
        self.path.unlink()
        self.path.mkdir()
        with self.assertRaises(HTTPException):
            await self.move()
        self.assertTrue(self.path.is_dir())
        self.assert_no_changes()
