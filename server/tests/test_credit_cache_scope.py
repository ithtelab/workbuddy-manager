"""同一 UID 可以在不同分组使用不同账单，余额及到期包必须匹配来源。"""
from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

from server import config, db
from server.routers import accounts, balance
from server.services import accountcache, accountrisk, credits, globalinit, grouppool, realm, tencent, wb2api


class CreditCacheScopeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.groups = {}
        for gid, enterprise in ((1, ''), (2, 'orgA')):
            path = root / str(gid)
            path.mkdir()
            doc = {'account': {'uid': 'same', 'enterpriseId': enterprise},
                   'auth': {'accessToken': 'test-placeholder', 'expiresAt': 4102444800,
                            'domain': 'www.codebuddy.cn', 'realm': 'cn'}}
            (path / 'workbuddy-account.json').write_text(json.dumps(doc), encoding='utf8')
            self.groups[gid] = {'id': gid, 'auth_dir': str(path), 'base_url': 'https://example.invalid',
                                'is_default': False, 'name': f'test-{gid}'}
        self.values = {'': 123, 'orgA': 456}
        self.settings = {}
        self.logs = []
        self.enterContext(mock.patch.object(db, 'get_setting', side_effect=self.settings.get))
        self.enterContext(mock.patch.object(db, 'set_setting', side_effect=self.settings.__setitem__))
        self.enterContext(mock.patch.object(db, 'add_task_logs', side_effect=self.logs.extend))
        self.enterContext(mock.patch.object(accounts, '_group', side_effect=self.groups.get))
        self.enterContext(mock.patch.object(accountrisk, 'batch_status', return_value={'connected': False}))
        self.enterContext(mock.patch.object(credits, '_cache', {}))
        self.enterContext(mock.patch.object(credits, '_pending_checks', {}))
        self.enterContext(mock.patch.object(credits, '_restrictions', {}))
        self.enterContext(mock.patch.object(credits, '_waits', {}))
        self.enterContext(mock.patch.object(accountcache, '_cache', {}))
        self.enterContext(mock.patch.object(wb2api, '_SESSION_DEAD_CACHE', {'at': 0, 'set': set()}))
        self.enterContext(mock.patch.object(balance, '_pool_cache', {}))
        self.enterContext(mock.patch.object(realm, 'global_enabled', return_value=True))
        self.real_fetch = tencent.fetch_credits
        self.fetch = self.enterContext(mock.patch.object(tencent, 'fetch_credits', side_effect=self.lookup))
        self.a, self.b = (Path(self.groups[k]['auth_dir']) for k in (1, 2))
        self.filename = 'workbuddy-account.json'

    async def lookup(self, auth):
        value = self.values[auth.get('enterprise_id', '')]
        return True, value, 'ok', [{'at': 4102444800, 'amount': value}]

    async def read(self, group, force=False):
        result = await accounts.refresh_all_credits(
            upstream_id=group, force=force, user={'role': 'admin'})
        row = result['meta']['same']
        self.assertEqual(row['expiries'][0]['amount'], result['credits']['same'])
        self.assertEqual(row['cached'], row['cache_age'] is not None)
        return result['credits']['same'], row['cached']

    def mark(self, directory):
        for _ in range(2):
            credits.note_session_failure('same', directory)

    async def row(self, gid):
        status = {'connected': True, 'accounts': [{'uid': 'same', 'credits': 20}]}
        with mock.patch.object(accounts.upstreamsvc, 'uses_local_group_pool', return_value=False), \
                mock.patch.object(accounts.upstreamsvc, 'forward_api_key', return_value=''), \
                mock.patch.object(wb2api, 'get_status', return_value=status), \
                mock.patch.object(db, 'account_notes', return_value={}), \
                mock.patch.object(db, 'account_added_times', return_value={}), \
                mock.patch.object(db, 'checkin_done_since', return_value={}):
            return (await accounts.list_accounts(gid))['accounts'][0]

    async def test_same_uid_rejections_and_recovery_are_isolated_between_directories(self):
        # 文件名、UID、账号类型和域名完全相同，仅目录不同。
        (self.b / self.filename).write_bytes((self.a / self.filename).read_bytes())
        self.assertFalse((await self.row(1))['needs_relogin'])
        self.assertEqual(await self.read(2), (123, False))
        with mock.patch.object(tencent, 'fetch_credits', return_value=(False, None, '查询失败 code=401', [])):
            for _ in range(2):
                self.assertFalse((await accounts.account_credits(self.filename, True, 1))['ok'])
        self.assertEqual(await self.read(2), (123, True))
        self.assertEqual(await self.read(2, True), (123, False))
        self.assertTrue((await self.row(1))['needs_relogin'])
        self.assertIsNone((await self.row(1))['credits'])
        self.assertFalse((await self.row(2))['needs_relogin'])
        self.assertEqual((await self.row(2))['credits'], 20)
        self.mark(self.b)
        with mock.patch.object(tencent, 'probe_account', return_value=(True, 'ok')):
            self.assertTrue((await accounts.account_test(self.filename, 1))['ok'])
        self.assertFalse((await self.row(1))['needs_relogin'])
        self.assertTrue((await self.row(2))['needs_relogin'])
        for forbidden in (self.a.parent.name, 'test-placeholder', 'orgA', 'www.codebuddy.cn'):
            self.assertNotIn(forbidden, repr(self.settings))

    @staticmethod
    def restricted_client(*args, **kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(401, json={
            'code': 12153, 'message': '账号访问受限，您的账号因安全策略限制，当前无法访问，错误码 7d76aea1',
        })))

    async def test_policy_billing_reply_overrides_relogin_and_pool_snapshot_until_recovery(self):
        self.mark(self.a)
        self.assertTrue((await self.row(1))['needs_relogin'])
        with mock.patch.object(tencent, 'fetch_credits', self.real_fetch), \
                mock.patch.object(tencent, '_account_http_client', self.restricted_client):
            result = await accounts.refresh_all_credits(upstream_id=1, force=True, user={'role': 'admin'})
            self.assertEqual(result['meta']['same']['auth_status'], 'account_restricted')
            self.assertIsNone(result['credits']['same'])
            self.assertFalse(credits.session_dead_since(all_scopes=True))
            self.assertEqual(credits.session_dead_uids(self.a), {'same'})
            self.assertEqual((await self.row(2))['credits'], 20)
            self.mark(self.b)
            self.assertEqual(len(credits.session_dead_since(all_scopes=True)), 1)
            # 企业额度也认同一条政策诊断，且单号接口返回相同的固定枚举。
            single = await accounts.account_credits(self.filename, True, 2)
            self.assertEqual(single['auth_status'], 'account_restricted')
        for gid in (1, 2):
            row = await self.row(gid)
            self.assertEqual(row['auth_status'], 'account_restricted')
            self.assertFalse(row['needs_relogin'])
            self.assertFalse(row['disabled'])
            self.assertFalse(row['disabled_reason'])
            self.assertIsNone(row['credits'])
            self.assertNotIn('重新登录', row['invalid_reason'])
        old = {'uid': 'same', 'credits': 888, 'needs_relogin': True, 'invalid_reason': wb2api._RELOGIN_REASON}
        wb2api.merge_pool_status([old], {}, self.a)
        self.assertEqual(old['auth_status'], 'account_restricted')
        self.assertFalse(old['needs_relogin'])
        self.assertIsNone(old['credits'])
        for private in ('7d76aea1', 'test-placeholder', 'orgA'):
            self.assertNotIn(private, repr((result, single, self.settings, self.logs, credits._restrictions)))
        self.assertEqual(await self.read(1, True), (123, False))
        self.assertFalse((await self.row(1)).get('auth_status'))
        self.assertFalse((await self.row(1))['needs_relogin'])
        self.assertEqual((await self.row(2))['auth_status'], 'account_restricted')
        # 真实上游仍禁用时不能被余额成功覆盖。
        live = {'uid': 'same', 'disabled': True, 'disabled_reason': 'account restricted by upstream (policy restriction)'}
        wb2api.merge_pool_status([old], {'accounts': [live]}, self.a)
        self.assertEqual(old['auth_status'], 'account_restricted')
        self.assertTrue(old['disabled'])

    async def test_temporary_policy_diagnosis_is_bound_to_credentials_and_does_not_extend_on_timeout(self):
        def merged():
            return wb2api.merge_pool_status([{'uid': 'same', 'file': self.filename}], {
                'accounts': [{'uid': 'same', 'disabled': False, 'credits': 888}]}, self.a)[0]

        with mock.patch.object(credits, 'time') as clock:
            clock.time.return_value = 1000
            self.fetch.return_value = (False, None, '查询失败 account_restricted（HTTP 401）', [])
            self.fetch.side_effect = None
            await accounts.account_credits(self.filename, True, 1)
            self.assertEqual(merged()['auth_status'], 'account_restricted')
            self.fetch.return_value = (False, None, '查询异常: account_restricted', [])
            clock.time.return_value += credits.TTL_SECONDS - 1
            failure = await accounts.account_credits(self.filename, True, 1)
            self.assertNotIn('auth_status', failure)
            self.assertEqual(merged()['auth_status'], 'account_restricted')
            clock.time.return_value += 2
            self.assertEqual(merged()['credits'], 888)
            self.assertFalse(credits._restrictions)
            self.fetch.return_value = (False, None, '查询失败 account_restricted（HTTP 401）', [])
            await accounts.account_credits(self.filename, True, 1)
            self.assertEqual((await self.row(1))['auth_status'], 'account_restricted')
            path = self.a / self.filename
            doc = json.loads(path.read_text(encoding='utf8'))
            doc['auth']['accessToken'] = 'another-token'
            path.write_text(json.dumps(doc), encoding='utf8')
            self.assertFalse(merged().get('auth_status'))
            self.assertFalse((await self.row(1)).get('auth_status'))
            self.assertEqual(merged()['credits'], 888)
            await accounts.account_credits(self.filename, True, 1)
            self.assertEqual(merged()['auth_status'], 'account_restricted')
            credits.credentials_changed('same', self.a)
            self.assertFalse(credits._restrictions)

    async def test_concurrent_group_reads_do_not_cancel_each_other(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def lookup(auth):
            if Path(auth['_risk_auth_dir']) == self.a:
                started.set()
                await finish.wait()
                return False, None, '查询失败 code=12153', []
            return await self.lookup(auth)

        self.fetch.side_effect = lookup
        credits.note_session_failure('same', self.a)
        pending = asyncio.create_task(accounts.account_credits(self.filename, True, 1))
        await asyncio.wait_for(started.wait(), 2)
        self.assertEqual(await self.read(2, True), (456, False))
        finish.set()
        self.assertFalse((await pending)['ok'])
        self.assertTrue((await self.row(1))['needs_relogin'])
        self.assertEqual(await self.read(2), (456, True))
        self.assertFalse(credits._pending_checks)

    async def test_legacy_marks_only_apply_to_default_and_follow_a_move(self):
        self.assertEqual(await self.read(1), (123, False))
        self.settings[credits._SESSION_DEAD_KEY] = {'same': time.time()}
        with mock.patch.object(config, 'AUTH_DIR', self.a):
            self.assertTrue((await self.row(1))['needs_relogin'])
            self.assertFalse((await self.row(2))['needs_relogin'])
            self.assertTrue(credits.session_dead_uids(self.a / '..' / '1'))
            (self.b / self.filename).unlink()
            with mock.patch.object(db, 'move_account_added'), \
                    mock.patch.object(accounts.reload, 'request_reload_or_restart'):
                await accounts.account_move(self.filename, {'to_upstream_id': 2}, 1)
            self.assertFalse(credits.session_dead_uids())
            self.assertTrue((await self.row(2))['needs_relogin'])
            snap = credits.snapshot_entries(accounts=wb2api.list_auth_accounts(self.b), auth_dir=self.b)
            self.assertEqual(snap['accounts'][0]['credits'], 123)
        self.assertEqual(credits.session_dead_uids(self.b), {'same'})

    async def test_manual_refresh_only_updates_the_matching_flat_file_and_session(self):
        for directory in (self.a, self.b):
            (directory / self.filename).write_text(json.dumps({
                'uid': 'same', 'accessToken': 'old', 'refreshToken': 'rt', 'realm': 'cn',
            }), encoding='utf-8')
        rejected = False, '登录被拒绝', {'session_rejected': True}
        success = True, 'ok', {'access_token': 'replaced'}
        with mock.patch.object(tencent, 'refresh_token', side_effect=[rejected, success, rejected, success]), \
                mock.patch.object(accountrisk, 'note_refresh_success'):
            for index, expected in ((1, False), (2, True), (1, False)):
                result = await accounts._refresh_one_token(self.filename, self.a if index == 1 else self.b)
                self.assertEqual(result['ok'], expected)
            self.assertTrue((await self.row(1))['needs_relogin'])
            self.assertFalse((await self.row(2))['needs_relogin'])
            self.assertTrue((await accounts._refresh_one_token(self.filename, self.a))['ok'])
            self.assertFalse((await self.row(1))['needs_relogin'])

    async def test_external_credential_rotation_rejects_delayed_replies_and_cache_hits(self):
        self.assertEqual(await self.read(1), (123, False))

        async def rotate(auth):
            path = self.a / self.filename
            doc = json.loads(path.read_text(encoding='utf-8'))
            doc['auth']['accessToken'] = 'new-test-token'
            path.write_text(json.dumps(doc), encoding='utf-8')
            return False, None, '查询失败 code=401', []

        credits.note_session_failure('same', self.a)
        with mock.patch.object(tencent, 'fetch_credits', side_effect=rotate):
            result = await accounts.account_credits(self.filename, True, 1)
        self.assertFalse(result['ok'])
        self.assertNotIn('401', result['message'])
        self.assertFalse(credits.session_dead_uids(self.a))
        self.values[''] = 125
        self.assertEqual(await self.read(1), (125, False))
        self.assertEqual(await self.read(1), (125, True))
        self.assertNotIn('new-test-token', repr(self.settings))

    async def test_overlapping_valid_requests_both_return_but_only_latest_updates_cache(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def delayed(auth):
            if not started.is_set():
                started.set()
                await finish.wait()
                return True, 100, 'ok', []
            return await self.lookup(auth)

        self.fetch.side_effect = delayed
        pending = asyncio.create_task(accounts.account_credits(self.filename, True, 1))
        await asyncio.wait_for(started.wait(), 2)
        self.assertEqual(await self.read(1, True), (123, False))
        finish.set()
        older = await pending
        self.assertEqual(older['credits'], 123)
        self.assertTrue(older['cached'])
        self.assertEqual(older['expiries'][0]['amount'], 123)
        self.assertEqual(await self.read(1), (123, True))
        self.assertFalse(credits._pending_checks)
        self.assertEqual(credits._load_snapshot()['same']['credits'], 123)

    async def test_batch_checkin_discards_pre_checkin_reply_including_income_and_expiry(self):
        self.assertEqual(await self.read(2), (456, False))
        self.assertEqual(await self.read(1), (123, False))
        started, finish = asyncio.Event(), asyncio.Event()

        async def old_balance(auth):
            started.set()
            await finish.wait()
            return True, 888, 'ok', [{'amount': 888, 'at': 4102444800}]

        with mock.patch.object(tencent, 'fetch_credits', side_effect=old_balance):
            pending = asyncio.create_task(accounts.account_credits(self.filename, True, 1))
            await asyncio.wait_for(started.wait(), 2)
            with mock.patch.object(accounts.upstreamsvc, 'uses_local_group_pool', return_value=False), \
                    mock.patch.object(accounts.upstreamsvc, 'forward_api_key', return_value=''), \
                    mock.patch.object(wb2api, 'get_status', return_value={'accounts': [{'uid': 'same'}]}), \
                    mock.patch.object(db, 'checkin_done_since', return_value={}), \
                    mock.patch.object(db, 'add_checkin_log'), \
                    mock.patch.object(tencent, 'checkin', return_value=(0, '签到成功')) as sent:
                result = await accounts.checkin_all(1)
                self.assertEqual(result['succeeded'], 1)
                sent.assert_awaited_once()
            finish.set()
            old = await pending
        self.assertFalse(old['ok'])
        self.assertIsNone(old['credits'])
        self.assertFalse(old['expiries'])
        self.assertEqual(credits._load_snapshot()['same']['credits'], 123)
        self.assertEqual(self.logs, [])
        self.assertEqual(await self.read(2), (456, True))
        self.values[''] = 150
        self.assertEqual(await self.read(1), (150, False))
        self.assertEqual([entry['credits'] for entry in self.logs], [27])

    def _write_global(self, filename, uid, token='before'):
        doc = {'account': {'uid': uid}, 'auth': {
            'accessToken': token, 'realm': 'global', 'domain': 'www.workbuddy.ai', 'expiresAt': 4102444800,
        }}
        (self.a / filename).write_text(json.dumps(doc), encoding='utf8')

    async def test_global_init_invalidates_each_completed_account_before_the_batch_finishes(self):
        self._write_global(self.filename, 'same')
        self._write_global('workbuddy-second.json', 'other')
        self.assertEqual((await accounts.account_credits(self.filename, True, 1))['credits'], 123)
        self.assertEqual(await self.read(2), (456, False))
        complete, release = asyncio.Event(), asyncio.Event()

        async def initialize(auth, **kwargs):
            if auth['uid'] == 'same':
                complete.set()
            else:
                await release.wait()
            return {'ok': True, 'activated': True}

        with mock.patch.object(tencent, 'init_global_account', side_effect=initialize):
            task = asyncio.create_task(globalinit.init_accounts(
                self.a, is_default_group=False, refresh_credits=False))
            await asyncio.wait_for(complete.wait(), 2)
            self.assertFalse(task.done())
            self.values[''] = 190
            try:
                self.assertEqual((await accounts.account_credits(self.filename, False, 1))['credits'], 190)
            finally:
                release.set()
                result = await task
        self.assertEqual(result['succeeded'], 2)
        self.assertTrue((await accounts.account_credits(self.filename, False, 1))['cached'])
        self.assertEqual(await self.read(2), (456, True))

    async def test_old_global_init_cannot_invalidate_the_new_session_or_clear_cooling(self):
        self._write_global(self.filename, 'same')
        started, finish = asyncio.Event(), asyncio.Event()

        async def delayed(auth, **kwargs):
            started.set()
            await finish.wait()
            return {'ok': True, 'activated': True}

        with mock.patch.object(tencent, 'init_global_account', side_effect=delayed), \
                mock.patch.object(wb2api, 'cooling_14017_uids', return_value=['same']), \
                mock.patch.object(wb2api, 'clear_14017_cooling') as clear:
            task = asyncio.create_task(globalinit.init_accounts(self.a))
            await asyncio.wait_for(started.wait(), 2)
            self._write_global(self.filename, 'same', 'new-value')
            credits.credentials_changed('same', self.a)
            self.assertEqual(await self.read(1), (123, False))
            finish.set()
            result = await task
            self.assertEqual(result['failed'], 1)
            clear.assert_not_awaited()
        self.assertEqual(await self.read(1), (123, True))
        self.fetch.assert_awaited_once()
        self.assertNotIn('new-value', repr(result))

    async def test_invalidate_also_scopes_pending_work_even_before_first_cached_value(self):
        auths = [{'_risk_auth_dir': directory, 'uid': uid}
                 for directory, uid in ((self.a, 'same'), (self.a, 'other'), (self.b, 'same'))]
        for clear, expected in (
            (lambda: credits.invalidate('same', auth_dir=self.a), [False, True, True]),
            (lambda: credits.invalidate('same'), [False, True, False]),
            (lambda: credits.invalidate(auth_dir=self.a), [False, False, True]),
            (lambda: credits.invalidate(), [False, False, False]),
        ):
            credits.invalidate()
            gate = asyncio.Event()

            async def delayed(auth):
                await gate.wait()
                return await self.lookup(auth)

            self.fetch.side_effect = delayed
            pending = [asyncio.create_task(credits.get_credits(a, record=False)) for a in auths]
            await asyncio.sleep(0)
            self.assertEqual(len(credits._pending_checks), 3)
            clear()
            gate.set()
            self.assertEqual([reply[0] for reply in await asyncio.gather(*pending)], expected)
            self.assertFalse(credits._pending_checks)

    async def test_invalidated_call_cannot_cancel_a_newer_query_or_mark_it_as_rejected(self):
        gates = [asyncio.Event(), asyncio.Event()]
        started = [asyncio.Event(), asyncio.Event()]
        count = 0

        async def delayed(auth):
            nonlocal count
            index = count
            count += 1
            started[index].set()
            await gates[index].wait()
            if index == 0:
                return False, None, '查询失败 code=401', []
            return await self.lookup(auth)

        self.fetch.side_effect = delayed
        credits.note_session_failure('same', self.a)
        stale = asyncio.create_task(accounts.account_credits(self.filename, True, 1))
        await asyncio.wait_for(started[0].wait(), 2)
        credits.invalidate('same', auth_dir=self.a)
        current = asyncio.create_task(accounts.account_credits(self.filename, True, 1))
        await asyncio.wait_for(started[1].wait(), 2)
        self.assertEqual(count, 2)
        gates[0].set()
        self.assertFalse((await stale)['ok'])
        self.assertFalse(credits.session_dead_uids(self.a))
        self.assertEqual(len(credits._pending_checks), 1)
        gates[1].set()
        self.assertEqual((await current)['credits'], 123)
        self.assertEqual(await self.read(1), (123, True))
        self.assertFalse(credits._pending_checks)

    async def test_cancelled_newer_query_does_not_resurrect_previous_balance(self):
        finish = asyncio.Event()

        async def delayed(auth):
            await finish.wait()
            return await self.lookup(auth)

        self.fetch.side_effect = delayed
        first = asyncio.create_task(accounts.account_credits(self.filename, True, 1))
        second = asyncio.create_task(accounts.account_credits(self.filename, True, 1))
        await asyncio.sleep(0)
        second.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await second
        finish.set()
        self.assertFalse((await first)['ok'])
        self.assertFalse(credits._pending_checks)
        self.assertNotIn(credits._SNAP_KEY, self.settings)
        self.assertEqual(await self.read(1), (123, False))

    async def test_late_success_cannot_clear_a_newer_rejection_or_republish_after_expiry(self):
        for rejected in (True, False):
            credits.invalidate()
            credits.clear_session_dead('same', self.a)
            started, finish = asyncio.Event(), asyncio.Event()

            async def lookup(auth):
                if not started.is_set():
                    started.set()
                    await finish.wait()
                    return True, 999, 'old', []
                if rejected:
                    return False, None, '查询失败 code=401', []
                return await self.lookup(auth)

            self.fetch.side_effect = lookup
            with mock.patch.object(credits, 'time') as clock:
                clock.time.return_value = 1000
                credits.note_session_failure('same', self.a)
                old = asyncio.create_task(accounts.account_credits(self.filename, True, 1))
                await asyncio.wait_for(started.wait(), 2)
                newest = await accounts.account_credits(self.filename, True, 1)
                self.assertEqual(newest['ok'], not rejected)
                clock.time.return_value += credits.TTL_SECONDS + 1
                finish.set()
                self.assertFalse((await old)['ok'])
                self.assertEqual(bool(credits.session_dead_uids(self.a)), rejected)
                self.assertEqual(credits._load_snapshot().get('same', {}).get('credits'),
                                 None if rejected else 123)
                self.assertFalse(credits._pending_checks)

    async def test_reimport_drops_only_old_results_after_successful_write(self):
        # 已经发出的请求在导入之后才返回。不得用旧成功覆盖余额或把旧失败算在新账号上。
        self.mark(self.b)
        for reply in ((False, None, '查询失败 code=401', []),
                      (False, None, '查询失败 account_restricted（HTTP 401）', []),
                      (True, 999, 'ok', [])):
            self.mark(self.a)
            started, finish = asyncio.Event(), asyncio.Event()

            async def delayed(auth):
                started.set()
                await finish.wait()
                return reply

            self.fetch.side_effect = delayed
            pending = asyncio.create_task(accounts.account_credits(self.filename, True, 1))
            await asyncio.wait_for(started.wait(), 2)
            upload = mock.Mock(filename='account.json', read=mock.AsyncMock(
                return_value=b'{"uid":"same","accessToken":"reimported-test"}'))
            with mock.patch.object(accounts.security, 'audit'), mock.patch.object(accounts, 'client_ip'), \
                    mock.patch.object(accounts.reload, 'request_reload_or_restart'):
                result = await accounts.upload_accounts(mock.Mock(), [upload], 1, overwrite=True)
            self.assertEqual(len(result['overwritten']), 1)
            finish.set()
            self.assertFalse((await pending)['ok'])
            self.assertEqual(set(), credits.session_dead_uids(self.a))
            self.assertEqual({'same'}, credits.session_dead_uids(self.b))
            self.assertNotIn(credits._SNAP_KEY, self.settings)
            self.assertNotIn('reimported-test', repr(self.settings))
            self.assertFalse(credits._restrictions)
            self.assertFalse(credits._pending_checks)
        credits.note_session_failure('same', self.a)
        self.assertEqual(set(), credits.session_dead_uids(self.a))

    async def test_relogin_and_deletion_keep_other_groups_balance_and_alert(self):
        self.assertEqual(await self.read(1), (123, False))
        self.assertEqual(await self.read(2), (456, False))
        self.mark(self.a)
        self.mark(self.b)
        login = {'uid': 'same', 'nickname': 'updated', 'access_token': 'new-login',
                 'domain': 'www.codebuddy.cn', 'expires_at': 4102444800, 'realm': 'cn'}
        with mock.patch.object(accounts.upstreamsvc, 'uses_local_group_pool', return_value=True), \
                mock.patch.object(grouppool, 'clear_local_relogin') as clear:
            accounts._save_and_finish(login, 'cn', '', 'test-state', self.groups[1])
            clear.assert_called_once_with(self.groups[1], 'same')
        self.assertFalse(credits.session_dead_uids(self.a))
        self.assertEqual({'same'}, credits.session_dead_uids(self.b))
        self.assertEqual(await self.read(2), (456, True))
        self.assertFalse(credits.cached_credits('same', scope=credits._billing_scope(login, self.a)))
        self.mark(self.a)
        with mock.patch.object(accounts.reload, 'request_restart'):
            await accounts.account_delete(self.filename, 1)
        self.assertFalse(credits.session_dead_uids(self.a))
        self.assertEqual({'same'}, credits.session_dead_uids(self.b))
        self.assertEqual(await self.read(2), (456, True))
        self.assertEqual(credits._load_snapshot()['same']['credits'], 456)

    async def test_switch_groups_and_refresh_without_cross_charging(self):
        self.assertEqual(await self.read(1), (123, False))
        self.assertEqual(await self.read(2), (456, False))
        self.assertEqual(await self.read(2, True), (456, False))
        self.assertEqual(await self.read(1), (123, True))
        self.assertEqual(self.fetch.await_count, 3)
        self.assertEqual(self.logs, [])
        self.values['orgA'] = 460
        self.assertEqual(await self.read(2, True), (460, False))
        self.assertEqual([log['credits'] for log in self.logs], [4])
        for state in (credits._cache, self.settings):
            self.assertNotIn('test-placeholder', repr(state))
            self.assertNotIn('orgA', repr(state))
        credits.invalidate('same')
        self.assertEqual(await self.read(1), (123, False))
        self.assertEqual(await self.read(2), (460, False))
        self.assertEqual([log['credits'] for log in self.logs], [4])
        credits.forget('same')
        self.assertNotIn('same', credits._cache)
        self.assertEqual(credits.snapshot_entries()['accounts'], [])

    async def test_each_source_field_is_significant(self):
        base = {'uid': 'same', '_risk_auth_dir': self.groups[1]['auth_dir'],
                'realm': 'cn', 'domain': 'www.codebuddy.cn', 'access_token': 'test-placeholder'}
        for new in ({'_risk_auth_dir': self.groups[2]['auth_dir']},
                    {'realm': 'global'}, {'domain': 'other.example'}, {'enterprise_id': 'orgA'}):
            with self.subTest(new=new):
                credits.invalidate()
                await credits.get_credits(base, record=False)
                changed = dict(base, **new)
                self.assertFalse((await credits.get_credits(changed, record=False))[3])
                self.assertTrue((await credits.get_credits(changed, record=False))[3])
                self.assertTrue((await credits.get_credits(base, record=False))[3])

    async def test_cache_ages_are_per_scope_and_expired_entries_are_not_reused(self):
        a = {'uid': 'same', 'realm': 'cn'}
        b = dict(a, enterprise_id='orgA')
        with mock.patch.object(credits, 'time') as timer:
            timer.time.return_value = 100
            await credits.get_credits(a, record=False)
            timer.time.return_value = 120
            await credits.get_credits(b, record=False)
            timer.time.return_value = 150
            self.assertEqual((await credits.get_credits(a, record=False))[3:5], (True, 50))
            self.assertEqual((await credits.get_credits(b, record=False))[3:5], (True, 30))
            timer.time.return_value = 161
            self.assertEqual((await credits.get_credits(a, record=False))[3:5], (False, None))
            self.assertEqual((await credits.get_credits(b, record=False))[3:5], (True, 41))
            self.assertEqual(self.fetch.await_count, 3)
            timer.time.return_value = 90
            self.assertFalse((await credits.get_credits(a, record=False))[3])
        credits.invalidate()
        self.assertFalse(credits._cache)

    async def test_registered_totals_keep_precision_in_each_billing_scope(self):
        self.values.update({'': 0.99999999, 'orgA': 100.00000001})
        for gid, value in ((1, 0.99999999), (2, 100.00000001)):
            self.assertEqual(await self.read(gid), (value, False))
        for gid, path, value in ((1, self.a, 0.99999999), (2, self.b, 100.00000001)):
            self.assertEqual(await self.read(gid), (value, True))
            members = balance._local_members(str(path), 'merged')
            self.assertEqual(balance._snapshot_total(members, str(path)), value)
        self.assertEqual(self.fetch.await_count, 2)
        self.assertEqual(self.logs, [])

    async def test_strict_summary_never_hides_or_renews_display_expiries(self):
        auth = {'uid': 'same', 'realm': 'cn', 'access_token': 'fixture'}
        strict = dict(auth, _strict_credits=True)
        requests = []

        def send(request):
            requests.append(request.url.path)
            return httpx.Response(200, json={'code': 0, 'data': {'Packages': [{
                'PackageCode': 'fixture', 'CycleTotalCapacity': 500, 'CycleUsedCapacity': 0,
                'CycleRemainCapacity': 500, 'CapacityUnit': 'credits',
                'CycleEndTime': '2099-12-31 23:59:59',
            }]}})

        with mock.patch.object(tencent, 'fetch_credits', self.real_fetch), \
                mock.patch.object(tencent, '_account_http_client', side_effect=lambda *_:
                                  httpx.AsyncClient(transport=httpx.MockTransport(send))), \
                mock.patch.object(credits, 'time') as clock:
            clock.time.return_value = 100
            display = await credits.get_credits(auth)
            self.assertEqual(display[:2], (True, 500))
            self.assertEqual(display[-1][0]['amount'], 500)
            baseline = self.settings[credits._SNAP_KEY]
            clock.time.return_value = 140
            checked = await credits.get_credits(strict, force=True)
            self.assertEqual((checked[1], checked[3], checked[-1]), (500, False, []))
            self.assertEqual((await credits.get_credits(auth))[3:], (True, 40, display[-1]))
            self.assertEqual(self.settings[credits._SNAP_KEY], baseline)
            clock.time.return_value = 161
            self.assertFalse((await credits.get_credits(strict))[3])
            self.assertIsNone(credits.cached_credits('same', scope=credits._billing_scope(auth)))
            self.assertEqual((await credits.get_credits(auth))[3:], (False, None, display[-1]))
        self.assertEqual(requests, ['/billing/meter/get-user-resource-summary'] * 4)
        self.assertEqual(self.logs, [])

    async def test_strict_balance_or_session_change_evicts_only_its_own_display_entry(self):
        auth = {'uid': 'same', 'access_token': 'first', 'realm': 'cn'}
        other = dict(auth, enterprise_id='orgA')
        scope = credits._billing_scope(auth)
        await credits.get_credits(auth)
        await credits.get_credits(other)
        baseline = self.settings[credits._SNAP_KEY]
        self.values[''] = 75
        strict = dict(auth, _strict_credits=True)
        result = await credits.get_credits(strict)
        self.assertEqual((result[1], result[3]), (75, False))
        self.assertEqual(baseline, self.settings[credits._SNAP_KEY])
        self.assertIsNone(credits.cached_credits('same', scope=scope))
        self.assertTrue((await credits.get_credits(other))[3])
        self.assertFalse((await credits.get_credits(auth))[3])
        await credits.get_credits(dict(strict, access_token='changed'), force=True)
        self.assertIsNone(credits.cached_credits('same', scope=scope))
        self.assertTrue((await credits.get_credits(other))[3])

    async def test_strict_and_display_race_cannot_return_other_kind_of_balance(self):
        auth = {'uid': 'same', 'access_token': 'first', 'realm': 'cn'}
        strict = dict(auth, _strict_credits=True)
        for first, second in ((auth, strict), (strict, auth)):
            credits.invalidate()
            entered, release = asyncio.Event(), asyncio.Event()

            async def send(request):
                if not entered.is_set():
                    entered.set()
                    await release.wait()
                if request.get('_strict_credits'):
                    return True, 42.001, 'ok', []
                return True, 42, 'ok', [{'at': 3000, 'amount': 42}]

            self.fetch.side_effect = send
            slow = asyncio.create_task(credits.get_credits(first, force=True))
            await asyncio.wait_for(entered.wait(), 2)
            fast = await credits.get_credits(second, force=True)
            release.set()
            self.assertTrue(fast[0])
            self.assertFalse((await slow)[0])
            self.assertFalse(credits._pending_checks)

    async def test_projection_belongs_to_one_read_and_is_not_cached_as_expiry(self):
        auth = {'uid': 'same', 'realm': 'global', 'access_token': 'fixture'}
        early, late = 1798732799, 1798819199
        self.settings[credits._SNAP_KEY] = {
            'same': {'credits': 60, 'at': 50, 'packages': [[late, 60]],
                     'billing_scope': credits._billing_scope(auth)},
        }
        dates = [{'at': at, 'amount': 30, 'created': 0} for at in (early, late)]
        calls = []

        def send(request):
            name = request.url.path.rsplit('-', 1)[-1]
            calls.append(name)
            code = 'TCACA_code_007_nzdH5h4Nl0'
            if name == 'summary':
                data = {'Packages': [{'PackageCode': code, 'CycleRemainCapacity': 60,
                                      'TotalCount': 2, 'ExpiredTime': late}]}
            else:
                data = {'Accounts': [{'PackageCode': code, 'CycleRemainCapacity': 30, 'CycleEndTime': at}
                                     for at in (late, early)]}
            return httpx.Response(200, json={'code': 0, 'data': data})

        with mock.patch.object(tencent, 'fetch_credits', self.real_fetch), \
                mock.patch.object(tencent, '_account_http_client', side_effect=lambda *_:
                                  httpx.AsyncClient(transport=httpx.MockTransport(send))):
            for force in (True, False, True):
                result = await credits.get_credits(auth, force=force)
                self.assertEqual(result[3], not force)
                self.assertEqual(result[-1], dates)
        self.assertNotIn('_credit_projection', auth)
        self.assertEqual(calls, ['summary', 'packages'] * 2)
        self.assertEqual(self.logs, [])
        self.assertEqual(credits._load_snapshot()['same']['packages'], [[early, 30, 0], [late, 30, 0]])

    async def test_runtime_realm_override_does_not_merge_bills(self):
        a = {'uid': 'same', 'realm': 'global', 'access_token': 'fake-global'}
        await credits.get_credits(a)
        before = credits._billing_scope(a)
        self.assertIsNotNone(credits.cached_credits('same', scope=before))
        with mock.patch.object(realm, 'global_enabled', return_value=False):
            self.assertEqual(credits._billing_scope(a), before)
            self.assertIsNone(credits.cached_credits('same', scope=before))
            self.assertIsNone(credits.cache_age('same', scope=before))
            self.assertFalse(credits.snapshot_entries(accounts=[a])['accounts'])
            self.assertEqual(credits.snapshot_entries()['count'], 1)
            for force in (False, True):
                ok, value, message, cached, age, expiry = await credits.get_credits(a, force=force)
                self.assertEqual((ok, value, cached, age, expiry), (False, None, False, None, []))
                self.assertIn('版本', message)
            self.assertEqual(self.fetch.await_count, 1)
            domestic = await credits.get_credits(dict(a, realm='cn'), record=False)
            self.assertTrue(domestic[0])
            self.assertFalse(domestic[3])
            self.assertEqual(self.fetch.await_count, 2)
        self.assertEqual(credits.snapshot_entries(accounts=[a])['count'], 1)

    async def test_unroutable_bills_do_not_use_missing_uid_or_legacy_snapshot_fallbacks(self):
        self.settings[credits._SNAP_KEY] = {'same': 470}
        with mock.patch.object(realm, 'global_enabled', return_value=False):
            for info in ({'realm': 'global'}, {'domain': 'www.workbuddy.ai'},
                         {'realm': 'cn', 'auth': {'realm': 'global'}},
                         {'realm': 'cn', '_stored_realm': 'global'},
                         {'realm': 'cn', 'realm_unavailable': True}):
                with self.subTest(info=info):
                    self.assertFalse((await credits.get_credits(info))[0])
                    row = dict(info, uid='same')
                    self.assertFalse((await credits.get_credits(row))[0])
                    self.assertFalse(credits.snapshot_entries(accounts=[row])['accounts'])
        self.fetch.assert_not_awaited()
        self.assertFalse(credits._pending_checks)
        self.assertFalse(credits._cache)

    async def test_closing_global_during_query_discards_result_without_marking_failure(self):
        a = {'uid': 'same', 'realm': 'global', 'access_token': 'fake-global'}
        enabled = True

        async def delayed(_auth):
            nonlocal enabled
            enabled = False
            return False, None, '查询失败 code=401', []

        self.fetch.side_effect = delayed
        with mock.patch.object(realm, 'global_enabled', side_effect=lambda: enabled):
            result = await credits.get_credits(a)
        self.assertFalse(result[0])
        self.assertIn('版本', result[2])
        self.assertFalse(credits._pending_checks)
        self.assertFalse(credits._cache)
        self.assertFalse(self.settings)

    async def test_scoped_snapshots_do_not_leak_to_another_group(self):
        await self.read(2)
        with mock.patch.object(accountrisk, 'local_pauses', return_value={}):
            a, b = (grouppool.group_pool_status(g)['accounts'][0] for g in self.groups.values())
        self.assertIsNone(a['credits'])
        self.assertEqual(b['credits'], 456)
        for gid, group in self.groups.items():
            path = Path(group['auth_dir'])
            rows = wb2api.list_auth_accounts(path)
            snap = credits.snapshot_entries(accounts=rows, auth_dir=path)
            self.assertEqual(snap['count'], int(gid == 2))
        self.assertEqual(credits.snapshot_entries()['count'], 1)
        self.settings[credits._SNAP_KEY] = {'same': 90}
        self.assertEqual(credits.snapshot_entries(accounts=rows, auth_dir=path)['accounts'][0]['credits'], 90)

    async def test_key_balance_offline_and_empty_pool_do_not_borrow_a_different_bill(self):
        await self.read(2)
        for status in ({'connected': False},
                       {'connected': True, 'accounts': [{'uid': 'same', 'credits': 0}]}):
            for group_id, expected in ((1, 0), (2, 456)):
                for is_default in (False, True):
                    group = dict(self.groups[group_id], is_default=is_default)
                    balance._pool_cache.clear()
                    with self.subTest(group=group_id, status=status, is_default=is_default), \
                            mock.patch.object(balance.upstreamsvc, 'resolve_for_key', return_value=group), \
                            mock.patch.object(balance.upstreamsvc, 'uses_local_group_pool', return_value=False), \
                            mock.patch.object(balance.upstreamsvc, 'forward_api_key', return_value=''), \
                            mock.patch.object(wb2api, 'get_status', return_value=status):
                        self.assertEqual(await balance._pool_credits({}, 'cn'), expected)
