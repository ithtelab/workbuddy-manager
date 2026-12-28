"""不同入口同时刷新同一份账号文件时，只允许一轮请求和一次凭证落盘。"""
from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from server import config
from server.routers import accounts
from server.services import accountrisk, credits, grouppool, renew, tencent, wb2api


class CoordinatedRefreshTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.name = 'workbuddy-sample.json'
        self.path = self.directory / self.name
        self.write(self.path)
        self.enterContext(mock.patch.object(config, 'AUTH_DIR', self.directory))
        self.enterContext(mock.patch.object(renew.upstreamsvc, 'list_upstreams', return_value=[]))
        self.enterContext(mock.patch.object(renew, '_record'))
        self.enterContext(mock.patch.dict(renew._last_fail_log, {}, clear=True))
        self.note = self.enterContext(mock.patch.object(credits, 'note_session_failure'))
        self.clear = self.enterContext(mock.patch.object(credits, 'clear_session_dead'))
        self.risk = self.enterContext(mock.patch.object(accountrisk, 'note_refresh_success'))
        self.original_refresh = tencent.refresh_token
        self.refresh = self.enterContext(mock.patch.object(tencent, 'refresh_token'))
        self.refresh.side_effect = self.wait_for_reply
        self.sent = asyncio.Event()
        self.finish = asyncio.Event()
        self.reply = True, '刷新成功', {'access_token': 'new-at', 'refresh_token': 'new-rt'}

    def write(self, path, uid='sample', token='old'):
        path.write_text(json.dumps({
            'account': {'uid': uid, 'nickname': 'Test'},
            'auth': {'accessToken': token + '-at', 'refreshToken': token + '-rt',
                     'realm': 'cn', 'expiresAt': int(time.time()) + 300},
            'weight': 2,
        }), encoding='utf-8')

    async def wait_for_reply(self, _auth):
        self.sent.set()
        await asyncio.wait_for(self.finish.wait(), timeout=5)
        return self.reply

    def manual(self):
        return accounts._refresh_one_token(self.name, self.directory)

    async def test_manual_scheduled_and_group_requests_share_one_write(self):
        account = grouppool._load_group_accounts(self.directory)[0]
        first = asyncio.create_task(self.manual())
        await asyncio.wait_for(self.sent.wait(), 2)
        with mock.patch.object(tencent, '_atomic_write_json', wraps=tencent._atomic_write_json) as write:
            others = asyncio.gather(renew.refresh_all(force=True),
                                    grouppool._try_refresh_account_token(account), self.manual())
            await asyncio.sleep(0)
            self.finish.set()
            plan, group, second = await others
            self.assertTrue((await first)['ok'] and second['ok'])
            self.assertEqual(plan['renewed'], 1)
            self.assertTrue(group)
            self.refresh.assert_awaited_once()
            write.assert_called_once()
        self.clear.assert_called_once_with('sample', self.directory)
        self.assertEqual(account['access_token'], 'new-at')
        saved = json.loads(self.path.read_text(encoding='utf-8'))
        self.assertEqual(saved['auth']['refreshToken'], 'new-rt')
        self.assertEqual(saved['weight'], 2)

    async def test_late_failure_after_relogin_does_not_mark_new_login(self):
        self.reply = False, '登录会话失效', {'session_rejected': True}
        pending = asyncio.create_task(self.manual())
        await asyncio.wait_for(self.sent.wait(), 2)
        self.write(self.path, token='login')
        self.finish.set()
        self.assertFalse((await pending)['ok'])
        self.note.assert_not_called()

    async def test_old_result_cannot_overwrite_new_login_or_another_account(self):
        for uid in ('sample', 'someone-else'):
            with self.subTest(uid=uid):
                self.sent.clear()
                self.finish.clear()
                # 每个场景使用独立凭证。上一轮已轮换但未落盘的旧 RT 必须保持停用。
                self.write(self.path, token=f'old-{uid}')
                pending = asyncio.create_task(self.manual())
                await asyncio.wait_for(self.sent.wait(), 2)
                self.write(self.path, uid=uid, token='relogin')
                saved = self.path.read_bytes()
                self.finish.set()
                self.assertFalse((await pending)['ok'])
                self.assertEqual(self.path.read_bytes(), saved)
                self.clear.assert_not_called()
                self.risk.assert_not_called()

    async def test_late_group_401_uses_already_rotated_file(self):
        account = grouppool._load_group_accounts(self.directory)[0]
        self.write(self.path, token='current')
        self.finish.set()
        self.assertTrue(await grouppool._try_refresh_account_token(account))
        self.assertEqual(account['access_token'], 'current-at')
        self.assertEqual(account['refresh_token'], 'current-rt')
        self.refresh.assert_not_called()

    async def test_group_never_reuses_another_uid_or_a_deleted_file(self):
        account = grouppool._load_group_accounts(self.directory)[0]
        self.finish.set()
        self.write(self.path, uid='another')
        self.assertFalse(await grouppool._try_refresh_account_token(account))
        self.path.unlink()
        self.assertFalse(await grouppool._try_refresh_account_token(account))
        self.refresh.assert_not_called()

    async def test_cancellation_does_not_lose_an_already_sent_rotation(self):
        first = asyncio.create_task(self.manual())
        await asyncio.wait_for(self.sent.wait(), 2)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.finish.set()
        self.assertTrue((await self.manual())['ok'])
        self.refresh.assert_awaited_once()
        self.assertEqual(wb2api.read_account_file(self.name)['auth']['refreshToken'], 'new-rt')

    async def test_separate_group_files_do_not_share_credentials(self):
        alt = self.directory / 'other'
        alt.mkdir()
        self.write(alt / self.name, token='second')

        async def run(auth):
            await asyncio.sleep(0)
            return True, '刷新成功', {'access_token': 'new-' + auth['access_token']}

        self.refresh.side_effect = run
        a, b = await asyncio.gather(self.manual(), accounts._refresh_one_token(self.name, alt))
        self.assertTrue(a['ok'] and b['ok'])
        self.assertEqual(self.refresh.await_count, 2)
        self.assertEqual(wb2api.read_account_file(self.name)['auth']['accessToken'], 'new-old-at')
        self.assertEqual(wb2api.read_account_file(self.name, alt)['auth']['accessToken'], 'new-second-at')

    async def test_rejection_is_counted_once_but_next_attempt_can_recover(self):
        self.reply = False, '登录会话失效', {'session_rejected': True}
        self.finish.set()
        a, b = await asyncio.gather(self.manual(), self.manual())
        self.assertFalse(a['ok'] or b['ok'])
        self.refresh.assert_awaited_once()
        expected = credits.session_fingerprint(
            self.name, renew._account_payload(wb2api.read_account_file(self.name, self.directory), self.directory))
        self.note.assert_called_once_with('sample', self.directory, session=expected)
        self.clear.assert_not_called()
        self.reply = True, '刷新成功', {'access_token': 'restored-at'}
        self.assertTrue((await self.manual())['ok'])
        self.assertEqual(self.refresh.await_count, 2)
        self.clear.assert_called_once_with('sample', self.directory)

    async def test_risk_notification_failure_does_not_discard_rotated_credentials(self):
        self.finish.set()
        self.risk.side_effect = RuntimeError('unavailable')
        self.assertTrue((await self.manual())['ok'])
        self.risk.assert_awaited_once()
        self.assertEqual(wb2api.read_account_file(self.name)['auth']['refreshToken'], 'new-rt')

    async def test_group_write_failure_neither_retries_nor_claims_recovery(self):
        account = grouppool._load_group_accounts(self.directory)[0]
        self.finish.set()
        with mock.patch.object(tencent, '_atomic_write_json', side_effect=OSError('read-only')):
            self.assertFalse(await grouppool._try_refresh_account_token(account))
        self.assertEqual(account['access_token'], 'old-at')
        self.clear.assert_not_called()

    async def test_renamed_file_keeps_its_disabled_state_after_manual_refresh(self):
        disabled = self.path.with_name(self.name + '.disabled')
        self.path.rename(disabled)
        self.finish.set()
        self.assertTrue((await self.manual())['ok'])
        self.assertEqual(wb2api.read_account_file(disabled.name)['auth']['refreshToken'], 'new-rt')
        self.assertFalse(self.path.exists())

    async def test_scheduler_checks_same_directory_only_once(self):
        self.finish.set()
        with mock.patch.object(renew.upstreamsvc, 'list_upstreams',
                               return_value=[{'auth_dir': str(self.directory)}]):
            self.assertEqual((await renew.refresh_all(force=True))['renewed'], 1)
        self.refresh.assert_awaited_once()

    async def test_scheduler_does_not_refresh_a_file_disabled_during_wait(self):
        self.finish.set()

        async def disable():
            self.path.rename(self.path.with_name(self.name + '.disabled'))

        with mock.patch.object(renew.taskpacing.AccountPacer, 'wait', side_effect=disable):
            stats = await renew.refresh_all(force=True)
        self.assertEqual(stats['skipped'], 1)
        self.refresh.assert_not_called()

    async def test_scheduler_does_not_refresh_a_just_renewed_account(self):
        self.finish.set()

        async def update():
            tencent.update_auth_tokens(self.name, {'expires_at': int(time.time()) + 10 * 86400})

        with mock.patch.object(renew.taskpacing.AccountPacer, 'wait', side_effect=update):
            stats = await renew.renew_once()
        self.assertEqual(stats['checked'], 0)
        self.refresh.assert_not_called()

    async def test_malformed_json_never_breaks_other_accounts(self):
        self.finish.set()
        for i, raw in enumerate(([], {'account': 'bad'}, {'auth': [1]})):
            name = f'workbuddy-bad-{i}.json'
            (self.directory / name).write_text(json.dumps(raw), encoding='utf-8')
            self.assertFalse((await accounts._refresh_one_token(name, self.directory))['ok'])
        for i, exp in enumerate(('unknown', True, 10**400, -1)):
            name = f'workbuddy-odd-{i}.json'
            raw = {'account': {'uid': f'odd-{i}'}, 'auth': {'accessToken': 'at', 'expiresAt': exp}}
            (self.directory / name).write_text(json.dumps(raw), encoding='utf-8')
        items = wb2api.list_auth_accounts()
        self.assertEqual(len(items), 5)
        for item in items:
            if item['uid'].startswith('odd-'):
                self.assertEqual(item['expires_at'], 0)
                self.assertFalse(item['is_expired'])
        self.assertEqual((await renew.renew_once())['renewed'], 1)
        self.refresh.assert_awaited_once()

    async def test_file_replaced_while_waiting_for_risk_check_is_not_submitted(self):
        # 拿到发请求的机会时，应再次确认当前文件仍是初始凭证。
        async def change_login(*_args):
            self.write(self.path, token='login')
            return False

        self.refresh.side_effect = self.original_refresh
        with mock.patch.object(tencent, '_account_http_client') as client, \
             mock.patch.object(accountrisk, 'paused', side_effect=change_login):
            self.assertFalse((await self.manual())['ok'])
            client.return_value.__aenter__.return_value.post.assert_not_called()


if __name__ == '__main__':
    unittest.main()
