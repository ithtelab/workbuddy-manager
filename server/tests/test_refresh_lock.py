"""共享账号目录下，另一个面板或上游可能正在续期或刚完成密钥轮换。"""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

import httpx

from server import config
from server.services import accountrisk, credits, filelock, grouppool, renew, tencent, wb2api


class RefreshLockTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.base / 'workbuddy-a.json'
        self.raw = {
            'account': {'uid': 'account', 'enterpriseId': 'org'},
            'auth': {'accessToken': 'old-at', 'refreshToken': 'old-rt', 'expiresAt': 1, 'realm': 'cn'},
        }
        self.write()
        self.payload = renew._account_payload(self.raw, self.base)
        self.enterContext(mock.patch.object(config, 'AUTH_DIR', self.base))
        self.enterContext(mock.patch.object(renew.upstreamsvc, 'list_upstreams', return_value=[]))
        self.enterContext(mock.patch.dict(renew._last_fail_log, {}, clear=True))
        self.enterContext(mock.patch.dict(renew._backoff, {}, clear=True))
        self.enterContext(mock.patch.dict(renew._unsaved, {}, clear=True))
        self.enterContext(mock.patch.dict(grouppool._runtime_by_group, {}, clear=True))
        self.logs = self.enterContext(mock.patch.object(renew.db, 'add_task_logs'))
        self.reject = self.enterContext(mock.patch.object(credits, 'note_session_failure'))
        self.notify = self.enterContext(mock.patch.object(accountrisk, 'note_refresh_success'))
        self.enterContext(mock.patch.object(credits, 'credentials_changed'))
        self.real_refresh = tencent.refresh_token
        self.refresh = self.enterContext(mock.patch.object(tencent, 'refresh_token'))
        self.refresh.return_value = True, 'ok', {'access_token': 'new-at', 'refresh_token': 'new-rt'}

    def write(self):
        self.path.write_text(json.dumps(self.raw), encoding='utf-8')

    def run_refresh(self):
        return renew.refresh_and_save(self.path.name, self.base, self.payload)

    async def test_retry_only_local_rename_and_recheck_original(self):
        original = os.replace
        attempts = []

        def busy(source, target):
            if Path(target) == self.path:
                attempts.append(source)
                if len(attempts) == 1:
                    raise OSError(errno.EBUSY, 'in use')
            original(source, target)

        with mock.patch.object(os, 'replace', busy):
            self.assertTrue((await self.run_refresh())[0])
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        self.refresh.assert_awaited_once()
        self.assertEqual(json.loads(self.path.read_text())['auth']['refreshToken'], 'new-rt')
        self.assertFalse(list(self.base.glob('*.tmp')))

    async def test_rename_delay_never_overwrites_a_later_login(self):
        original = os.replace

        def busy(source, target):
            if Path(target) == self.path:
                self.raw['auth'].update(accessToken='later-at', refreshToken='later-rt')
                self.write()
                raise OSError(errno.EBUSY, 'in use')
            original(source, target)

        with mock.patch.object(os, 'replace', busy):
            self.assertFalse((await self.run_refresh())[0])
        self.refresh.assert_awaited_once()
        self.assertEqual(json.loads(self.path.read_text())['auth']['accessToken'], 'later-at')
        self.assertFalse(list(self.base.glob('*.tmp')))

    async def test_uncertain_outcome_blocks_more_refreshes_after_restart(self):
        self.refresh.side_effect = self.real_refresh
        self.enterContext(mock.patch.object(accountrisk, 'paused', return_value=False))
        def reply(request):
            return httpx.Response(200, json={'code': 0, 'data': {'refreshToken': 'private-fixture'}})
        self.enterContext(mock.patch.object(tencent, '_account_http_client',
                          side_effect=lambda _: httpx.AsyncClient(transport=httpx.MockTransport(reply))))
        ok, message, info = await self.run_refresh()
        self.assertFalse(ok)
        self.assertEqual(info['refresh_wait'], 60)
        self.assertNotIn('private-fixture', message)
        wait_file = filelock.refresh_lock_path(self.path).with_suffix('.wait')
        record = wait_file.read_text('utf-8')
        self.assertEqual(json.loads(record)['state'], 'wait')
        for secret in ('account', 'org', 'private-fixture', 'old-at', 'old-rt'):
            self.assertNotIn(secret, record)
        renew._backoff.clear()
        again = (await self.run_refresh())[2]
        self.assertTrue(again['refresh_skipped'])
        self.assertGreater(again['refresh_wait'], 0)
        self.refresh.assert_awaited_once()
        self.reject.assert_not_called()

    async def test_unsaved_rotation_survives_restart_and_access_only_change(self):
        with mock.patch.object(tencent, '_atomic_write_json', side_effect=OSError()):
            self.assertTrue((await self.run_refresh())[2]['refresh_unsaved'])
        renew._unsaved.clear()
        self.raw['auth'].update(accessToken='changed-but-same-rt')
        self.write()
        self.payload = renew._account_payload(self.raw, self.base)
        self.assertTrue((await self.run_refresh())[2]['refresh_unsaved'])
        self.refresh.assert_awaited_once()
        self.raw['auth'].update(refreshToken='new-login-rt')
        self.write()
        self.payload = renew._account_payload(self.raw, self.base)
        self.assertTrue((await self.run_refresh())[0])
        self.assertEqual(self.refresh.await_count, 2)
        self.assertFalse(filelock.refresh_lock_path(self.path).with_suffix('.wait').exists())

    async def test_unsafe_record_does_not_issue_a_request_or_modify_file(self):
        marker = filelock.refresh_lock_path(self.path).with_suffix('.wait')
        for raw in (b'', b'{}', b'{"state":"pending"}', b'x' * 513):
            marker.write_bytes(raw)
            ok, message, fields = await self.run_refresh()
            self.assertFalse(ok)
            self.assertTrue(fields['refresh_skipped'])
            self.assertNotIn(str(self.base), message)
            self.assertEqual(marker.read_bytes(), raw)
        marker.unlink()
        os.link(self.path, marker)
        self.assertFalse((await self.run_refresh())[0])
        self.refresh.assert_not_awaited()
        self.reject.assert_not_called()

    async def test_rotated_but_superseded_token_is_not_reused(self):
        for index, field in enumerate(('accessToken', 'expiresAt', 'domain', 'proxy', 'device_token', 'proxy_session')):
            with self.subTest(field=field):
                self.raw = {'account': {'uid': 'account', 'enterpriseId': 'org'},
                            'auth': {'accessToken': 'old-at', 'refreshToken': f'old-{index}',
                                     'expiresAt': 1, 'realm': 'cn'}}
                self.write()
                self.payload = renew._account_payload(self.raw, self.base)

                def change_while_in_flight(_):
                    if field in ('accessToken', 'expiresAt', 'domain'):
                        self.raw['auth'][field] = 2 if field == 'expiresAt' else 'updated'
                    else:
                        self.raw[field] = 'updated'
                    self.write()
                    return True, 'ok', {'access_token': 'old-at' if index % 2 else 'rotated-at',
                                        'refresh_token': 'rotated-rt'}

                self.refresh.reset_mock()
                self.refresh.side_effect = change_while_in_flight
                ok, _, fields = await self.run_refresh()
                self.assertFalse(ok)
                self.assertTrue(fields['refresh_skipped'])
                self.assertTrue(fields['refresh_unsaved'])
                self.assertEqual(json.loads(self.path.read_bytes()), self.raw)
                self.payload = renew._account_payload(self.raw, self.base)
                self.assertTrue((await self.run_refresh())[2]['refresh_unsaved'])
                renew._unsaved.clear()
                self.assertTrue((await self.run_refresh())[2]['refresh_unsaved'])
                self.refresh.assert_awaited_once()
                self.refresh.side_effect = None
                self.raw['auth']['refreshToken'] = 'relogin'
                self.write()
                self.payload = renew._account_payload(self.raw, self.base)
                self.assertTrue((await self.run_refresh())[0])

    async def test_unsaved_memory_guard_still_applies_if_wait_update_failed(self):
        with mock.patch.object(tencent, '_atomic_write_json', side_effect=OSError()):
            self.assertTrue((await self.run_refresh())[2]['refresh_unsaved'])
        filelock.refresh_lock_path(self.path).with_suffix('.wait').unlink()
        self.raw['auth']['accessToken'] = 'some-other-at'
        self.write()
        self.payload = renew._account_payload(self.raw, self.base)
        self.assertTrue((await self.run_refresh())[2]['refresh_unsaved'])
        self.refresh.assert_awaited_once()

    async def test_business_waits_and_confirmation_are_not_interchangeable(self):
        self.refresh.side_effect = self.real_refresh
        self.enterContext(mock.patch.object(accountrisk, 'paused', return_value=False))
        pause = self.enterContext(mock.patch.object(accountrisk, 'pause_refresh', return_value=True))
        for body, flag in (({'code': 6020}, 'refresh_throttled'),
                           ({'error': {'code': '429'}}, 'refresh_throttled'),
                           ({'code': 503}, 'refresh_wait')):
            def reply(request):
                return httpx.Response(200, json={**body, 'retry_after': 870, 'msg': 'private-fixture'})
            with mock.patch.object(tencent, '_account_http_client',
                                   side_effect=lambda _: httpx.AsyncClient(transport=httpx.MockTransport(reply))):
                ok, message, info = await self.run_refresh()
            self.assertFalse(ok)
            self.assertTrue(info[flag])
            self.assertEqual(info['retry_after'], 870)
            self.assertNotIn('private-fixture', message)
            self.reject.assert_not_called()
        self.assertEqual(pause.await_count, 2)

    async def test_saved_credentials_are_authoritative_when_invalidation_fails(self):
        self.refresh.return_value[2]['expires_at'] = int(time.time()) + 3600
        credits.credentials_changed.side_effect = ValueError('fixture-sensitive-text')
        with self.assertLogs(renew.logger, level='WARNING') as logs:
            self.assertTrue((await self.run_refresh())[0])
            self.assertTrue((await self.run_refresh())[0])
        self.assertNotIn('fixture-sensitive-text', str(logs.output))
        self.refresh.assert_awaited_once()
        self.assertEqual(json.loads(self.path.read_text('utf-8'))['auth']['accessToken'], 'new-at')

    async def test_expired_access_echo_is_not_a_success_and_backs_off(self):
        self.refresh.side_effect = self.real_refresh
        calls = []

        def reply(request):
            calls.append(request.url.path)
            return httpx.Response(200, json={'code': 0, 'data': {
                'accessToken': 'old-at', 'refreshToken': 'old-rt'}})

        self.enterContext(mock.patch.object(accountrisk, 'paused', return_value=False))
        self.enterContext(mock.patch.object(tencent, '_account_http_client',
                          side_effect=lambda _: httpx.AsyncClient(transport=httpx.MockTransport(reply))))
        before = self.path.read_bytes()
        for _ in range(3):
            ok, message, info = await self.run_refresh()
            self.assertFalse(ok)
            self.assertNotIn('old-rt', message)
            self.assertGreater(info['refresh_wait'], 0)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(len(calls), 1)
        self.notify.assert_not_awaited()
        self.reject.assert_not_called()
        credits.credentials_changed.assert_not_called()

    async def test_rotated_refresh_token_saved_but_expired_access_stays_expired(self):
        self.refresh.return_value = True, 'ok', {'access_token': 'old-at', 'refresh_token': 'rotated-rt'}
        ok, _, fields = await self.run_refresh()
        self.assertFalse(ok)
        self.assertGreater(fields['refresh_wait'], 0)
        disk = wb2api.read_account_file(self.path.name)
        self.assertEqual(disk['auth']['refreshToken'], 'rotated-rt')
        self.assertEqual(disk['auth']['expiresAt'], 1)
        self.assertNotIn('refresh_succeeded_at', disk)
        self.payload = renew._account_payload(disk, self.base)
        self.assertTrue((await self.run_refresh())[2]['refresh_skipped'])
        self.refresh.assert_awaited_once()
        self.notify.assert_not_awaited()
        self.reject.assert_not_called()

    async def test_rotated_refresh_token_not_replayed_after_disk_failure(self):
        with mock.patch.object(tencent, '_atomic_write_json', side_effect=OSError('private fixture')):
            ok, message, fields = await self.run_refresh()
        self.assertFalse(ok)
        self.assertTrue(fields['refresh_unsaved'])
        self.assertNotIn('private fixture', message)
        self.assertNotIn('old-rt', repr(renew._unsaved))
        self.assertTrue((await self.run_refresh())[2]['refresh_skipped'])
        self.refresh.assert_awaited_once()
        self.notify.assert_not_awaited()
        self.raw['auth']['refreshToken'] = 'relogin-rt'
        self.write()
        self.payload = renew._account_payload(self.raw, self.base)
        self.assertTrue((await self.run_refresh())[0])
        self.assertEqual(self.refresh.await_count, 2)

    async def test_lock_owner_reuses_valid_expiry_extension_and_rt_rotation(self):
        now = int(time.time())
        self.enterContext(mock.patch.object(grouppool, '_account_paused', return_value=False))
        for rotate in (False, True):
            with self.subTest(rotate=rotate):
                self.raw['refresh_succeeded_at'] = now
                self.raw['auth'].update(refreshToken='old-rt', expiresAt=1)
                self.write()
                self.payload = renew._account_payload(self.raw, self.base)
                account, = grouppool._load_group_accounts(self.base)
                rt = 'renewed' if rotate else 'old-rt'
                self.raw['auth'].update(expiresAt=now + 600, refreshToken=rt)
                self.write()
                self.assertTrue((await self.run_refresh())[0])
                self.assertTrue(await grouppool._try_refresh_account_token(account))
                self.assertEqual(account['expires_at'], now + 600)
                self.assertEqual(account['refresh_token'], rt)
        self.refresh.assert_not_awaited()

    async def test_disk_rollback_does_not_replace_current_session_or_retry(self):
        self.enterContext(mock.patch.object(grouppool, '_account_paused', return_value=False))
        now = int(time.time())
        self.raw['refresh_succeeded_at'] = now
        self.write()
        self.payload = renew._account_payload(self.raw, self.base)
        account, = grouppool._load_group_accounts(self.base)
        self.raw['refresh_succeeded_at'] = now - 120
        self.raw['auth'].update(accessToken='earlier-at', refreshToken='earlier-rt', expiresAt=now + 600)
        self.write()
        before = self.path.read_bytes()
        self.assertFalse((await self.run_refresh())[0])
        self.assertFalse(await grouppool._try_refresh_account_token(account))
        self.assertEqual(account['access_token'], 'old-at')
        self.assertEqual(account['_refresh_failure'], 'account_changed')
        self.assertEqual(grouppool._classify_failure('g', 'account', '', 0, 0, '',
                         auth_signal=account['_refresh_failure']), 'account_changed')
        self.assertEqual(before, self.path.read_bytes())
        self.refresh.assert_not_awaited()

    async def test_concurrent_expiry_only_extension_is_not_overwritten(self):
        def extend(_):
            self.raw['auth']['expiresAt'] = int(time.time()) + 3600
            self.raw['refresh_succeeded_at'] = int(time.time())
            self.write()
            return True, 'ok', {'access_token': 'late'}

        self.refresh.side_effect = extend
        ok, _, fields = await self.run_refresh()
        self.assertFalse(ok)
        self.assertTrue(fields['refresh_skipped'])
        self.assertEqual(wb2api.read_account_file(self.path.name), self.raw)
        self.notify.assert_not_awaited()

    async def test_busy_means_skip_even_for_forced_plan(self):
        with filelock.refresh_lock(self.path):
            result, _, fields = await self.run_refresh()
            self.assertFalse(result)
            self.assertEqual(fields, {'refresh_busy': True})
            stats = await renew.refresh_all(force=True)
            self.assertEqual(stats, dict(checked=0, skipped=1, failed=0, renewed=0))
        self.refresh.assert_not_called()
        self.reject.assert_not_called()
        self.logs.assert_not_called()
        self.assertTrue((await self.run_refresh())[0])

    async def test_other_process_does_not_trigger_group_reauth(self):
        account, = grouppool._load_group_accounts(self.base)
        client = grouppool.GroupPoolClient({})
        attempt = grouppool._Attempt.start('test', account)
        with filelock.refresh_lock(self.path), mock.patch.object(grouppool, '_classify_failure') as classify:
            refreshed, error = await client._prepare_dispatch('test', attempt, 'test')
        self.assertFalse(refreshed)
        self.assertEqual(error.status_code, 503)
        self.assertEqual(error.json()['error']['reason'], 'busy')
        classify.assert_not_called()
        self.refresh.assert_not_called()
        self.reject.assert_not_called()

    async def test_backoff_respects_retry_after_and_group_never_counts_it_as_reauth(self):
        clock = self.enterContext(mock.patch.object(renew, '_refresh_clock', return_value=2000))
        self.enterContext(mock.patch.object(accountrisk, 'paused', return_value=False))
        self.enterContext(mock.patch.object(accountrisk, 'paused_cached', return_value=False))
        self.refresh.side_effect = self.real_refresh
        calls = []
        def reply(request):
            calls.append(request.url.path)
            return httpx.Response(503, headers={'Retry-After': '741'},
                                  json={'code': 12153, 'msg': 'private-fixture'})
        self.enterContext(mock.patch.object(tencent, '_account_http_client',
                          side_effect=lambda _: httpx.AsyncClient(transport=httpx.MockTransport(reply))))
        ok, message, fields = await self.run_refresh()
        self.assertFalse(ok)
        self.assertNotIn('private-fixture', message)
        self.assertEqual(fields['refresh_wait'], 741)
        clock.return_value += 1
        account, = grouppool._load_group_accounts(self.base)
        client = grouppool.GroupPoolClient({})
        attempt = grouppool._Attempt.start('test', account)
        with mock.patch.object(grouppool, '_classify_failure') as classify:
            _, error = await client._prepare_dispatch('test', attempt, 'test')
        self.assertEqual(error.status_code, 503)
        self.assertEqual(error.headers['retry-after'], '740')
        self.assertEqual(error.json()['error']['code'], 'auth_gateway_unavailable')
        classify.assert_not_called()
        self.assertEqual((await renew.refresh_all(force=True))['skipped'], 1)
        self.assertEqual(calls, ['/v2/plugin/auth/token/refresh'])
        self.reject.assert_not_called()
        self.notify.assert_not_called()
        self.logs.assert_not_called()
        self.assertNotIn('old-rt', repr(renew._backoff))

    async def test_transient_wait_is_bounded_scoped_and_reset_after_success(self):
        clock = self.enterContext(mock.patch.object(renew, '_refresh_clock', return_value=1000))
        self.refresh.return_value = False, 'timeout', {'refresh_transient': True}
        for i, seconds in enumerate((60, 120, 240, 480, 960, 1800, 1800), 1):
            ok, _, fields = await self.run_refresh()
            self.assertFalse(ok)
            self.assertEqual(fields['refresh_wait'], seconds)
            clock.return_value += seconds - 0.25
            self.assertEqual((await self.run_refresh())[2], {'refresh_wait': 1, 'refresh_skipped': True})
            self.assertEqual(self.refresh.await_count, i)
            clock.return_value += 0.25
        self.refresh.return_value = True, 'ok', {'access_token': 'new-at'}
        self.assertTrue((await self.run_refresh())[0])
        self.assertFalse(renew._backoff)
        self.reject.assert_not_called()

    async def test_new_login_does_not_inherit_temporary_network_wait(self):
        self.enterContext(mock.patch.object(accountrisk, 'paused', return_value=False))
        self.refresh.side_effect = self.real_refresh
        def timeout(_):
            raise httpx.ReadTimeout('private-fixture')
        self.enterContext(mock.patch.object(tencent, '_account_http_client',
                          side_effect=lambda _: httpx.AsyncClient(transport=httpx.MockTransport(timeout))))
        ok, message, fields = await self.run_refresh()
        self.assertFalse(ok)
        self.assertEqual(fields['refresh_wait'], 60)
        self.assertNotIn('private-fixture', message)
        self.raw['auth'].update(refreshToken='fresh-rt', accessToken='fresh-at')
        self.write()
        self.payload = renew._account_payload(self.raw, self.base)
        self.refresh.side_effect = None
        self.assertTrue((await self.run_refresh())[0])
        self.assertEqual(self.refresh.await_count, 2)
        self.reject.assert_not_called()

    async def test_adopt_verified_disk_rotation_without_resending_old_token(self):
        self.raw['auth'].update(accessToken='rotated', refreshToken='rotated-rt',
                                expiresAt=int(time.time()) + 3600)
        self.raw['note'] = 'private'
        self.write()
        data = self.path.read_bytes()
        ok, _, fields = await self.run_refresh()
        self.assertTrue(ok)
        self.assertEqual(fields['access_token'], 'rotated')
        self.assertEqual(fields['refresh_token'], 'rotated-rt')
        self.assertNotIn('note', fields)
        self.assertEqual(self.path.read_bytes(), data)
        self.refresh.assert_not_called()
        self.notify.assert_not_called()

    async def test_reject_new_owner_invalid_token_or_expiry_and_route_change(self):
        for update in ({'realm': 'global'}, {'account': {'uid': 'someone'}},
                       {'account': {'uid': 'account', 'enterpriseId': 'another'}},
                       {'proxy': 'moved'}, {'device_token': 'changed'},
                       {'auth': {'accessToken': 'invalid token', 'expiresAt': int(time.time()) + 500}},
                       {'auth': {'accessToken': 'new', 'expiresAt': 0}},
                       {'auth': {'accessToken': 'new', 'expiresAt': 1}}):
            with self.subTest(key=next(iter(update))):
                self.path.write_text(json.dumps({**self.raw, **update}), encoding='utf-8')
                self.assertFalse((await self.run_refresh())[0])
        self.refresh.assert_not_called()

    async def test_do_not_overwrite_another_enterprise_when_response_arrives(self):
        def switch(_):
            self.raw['account']['enterpriseId'] = 'another'
            self.write()
            return True, 'ok', {'access_token': 'new'}
        self.refresh.side_effect = switch
        self.assertFalse((await self.run_refresh())[0])
        self.assertEqual(wb2api.read_account_file(self.path.name), self.raw)
        self.notify.assert_not_called()

    async def test_aliases_disabled_and_case_insensitive_names_share_empty_lock(self):
        alias = self.base / 'Workbuddy-A.JSON.disabled'
        with filelock.refresh_lock(alias):
            with self.assertRaises(filelock.RefreshLockBusy):
                with filelock.refresh_lock(self.path):
                    self.fail('同一账号同时取得了两把锁')
            with filelock.refresh_lock(self.base / 'workbuddy-b.json'):
                pass
        self.assertEqual(filelock.refresh_lock_path(self.path).read_bytes(), b'')
        self.path.with_name(self.path.name + '.disabled').write_bytes(self.path.read_bytes())
        self.assertFalse((await self.run_refresh())[0])
        self.refresh.assert_not_called()

    async def test_unsafe_or_linked_lock_file_no_request(self):
        lock = filelock.refresh_lock_path(self.path)
        lock.write_bytes(b'not a lock')
        self.assertFalse((await self.run_refresh())[0])
        self.assertEqual(lock.read_bytes(), b'not a lock')
        lock.unlink()
        other = self.base / 'other'
        other.touch()
        os.link(other, lock)
        self.assertFalse((await self.run_refresh())[0])
        lock.unlink()
        try:
            lock.symlink_to(other)
        except OSError:
            if os.name != 'nt':
                raise
        else:
            self.assertFalse((await self.run_refresh())[0])
        self.refresh.assert_not_called()

    async def test_no_lock_side_effect_outside_account_directory(self):
        self.assertFalse((await renew.refresh_and_save('../workbuddy-a.json', self.base, self.payload))[0])
        self.assertFalse(list(self.base.glob('*.lock')))
        self.refresh.assert_not_called()

    async def test_unknown_expiry_does_not_reuse_old_expired_time(self):
        self.assertTrue((await self.run_refresh())[0])
        saved = wb2api.read_account_file(self.path.name)
        self.assertEqual(saved['auth']['expiresAt'], 0)
        self.assertGreater(saved['refresh_succeeded_at'], 0)
        self.assertEqual((await renew.renew_once())['checked'], 0)
        self.refresh.assert_awaited_once()

    async def test_short_lifetime_uses_issue_time_not_account_mtime(self):
        now = int(time.time())
        self.refresh.return_value = True, 'ok', {'access_token': 'new', 'expires_at': now + 3600}
        self.assertTrue((await self.run_refresh())[0])
        stamp = wb2api.read_account_file(self.path.name)['refresh_succeeded_at']
        os.utime(self.path, (now - 400, now - 400))
        account, = wb2api.list_auth_accounts(self.base)
        self.assertEqual(account['issued_at'], stamp)
        self.assertEqual(account['ttl_seconds'], now + 3600 - stamp)
        self.assertEqual((await renew.renew_once(stamp + 30))['checked'], 0)
        self.refresh.assert_awaited_once()
        self.assertTrue(renew._needs_renew(now + 3600, now + 2880, now))
        self.assertFalse(renew._needs_renew(now + 3600, now + 2879, now))
        self.assertTrue(renew._needs_renew(now + 3600, now + 3601, now))
        self.assertTrue(renew._needs_renew(now + 3600, now, now + 1))
        self.assertFalse(renew._needs_renew(now + 1, now, now))
        self.assertTrue(renew._needs_renew(now + 1, now + 1, now))
        self.assertTrue(renew._needs_renew(now + 2, now + 1, now))
        self.assertFalse(renew._needs_renew(now + 60 * 86400, now + 56 * 86400, now))

    async def test_legacy_flat_keys_do_not_leave_stale_credentials(self):
        self.raw = {'uid': 'account', 'access_token': 'old-at', 'refresh_token': 'old-rt',
                    'expires_at': 1, 'weight': 4}
        self.write()
        self.assertEqual((await renew.renew_once())['renewed'], 1)
        saved = wb2api.read_account_file(self.path.name)
        self.assertNotIn('auth', saved)
        self.assertEqual(saved['weight'], 4)
        for key, alias, value in (('access_token', 'accessToken', 'new-at'),
                                  ('refresh_token', 'refreshToken', 'new-rt'), ('expires_at', 'expiresAt', 0)):
            self.assertEqual((saved[key], saved[alias]), (value, value))

    async def test_disabled_groups_excluded_and_same_named_directories_have_scoped_logs(self):
        groups = []
        for part in ('a', 'b', 'c'):
            directory = self.base / part / 'auths'
            directory.mkdir(parents=True)
            (directory / self.path.name).write_bytes(self.path.read_bytes())
            groups.append({'auth_dir': str(directory), 'enabled': part != 'b'})
        self.path.unlink()
        self.refresh.return_value = False, 'busy', {}
        with mock.patch.object(renew.upstreamsvc, 'list_upstreams', return_value=groups):
            self.assertEqual((await renew.refresh_all(force=True))['failed'], 2)
        entries = [call.args[0][0] for call in self.logs.call_args_list]
        self.assertEqual({entry['scope'] for entry in entries}, {groups[0]['auth_dir'], groups[2]['auth_dir']})
        self.assertEqual(len({entry['dedup_key'] for entry in entries}), 2)
        self.assertTrue(all(str(self.base) not in entry['dedup_key'] for entry in entries))
