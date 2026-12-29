"""#623 列表缓存不能覆盖已读到的网关状态。只使用临时账号和合成状态。"""
from __future__ import annotations

import asyncio
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from server.routers import accounts
from server.services import accountcache, credits, wb2api
from .test_account_cache_444 import _CacheCase


def _row(**changes):
    return {
        'uid': 'only', 'realm': 'cn', 'credits': 70, 'refresh_succeeded_at': 0,
        'cooling': False, 'manual_disabled': False, 'disabled': False, **changes,
    }


def _status(*rows):
    return wb2api._status_accounts({'accounts': list(rows), 'total': len(rows)})


class PoolCacheSync(_CacheCase):
    def setUp(self):
        super().setUp()
        self.path = self._write('workbuddy-only.json', 'only')

    def _advance_login(self):
        stat = self.auth_dir.stat()
        doc = json.loads(self.path.read_text(encoding='utf8'))
        doc['refresh_succeeded_at'] = 1790000000
        doc['auth']['accessToken'] = 'next-synthetic-login'
        self.path.write_text(json.dumps(doc), encoding='utf8')
        # 模拟原地覆盖。目录时间只反映成员变化，不能用来判断文件内容是否变化。
        os.utime(self.auth_dir, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    def _live(self):
        r = self.client.get('/api/upstream/status')
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_confirmed_join_or_departure_is_visible_on_immediate_retry(self):
        empty, loaded = _status(), _status(_row())
        for before, after in ((empty, loaded), (loaded, empty)):
            with self.subTest(before=before['total']):
                accountcache.clear()
                with mock.patch.object(wb2api, 'get_status', new=mock.AsyncMock(
                        side_effect=[before, after, after])) as fetch:
                    self.assertEqual(self._list()['pool_synced'], before['total'])
                    self.assertEqual(self._live()['total'], after['total'])
                    retried = self._list()
                    self.assertEqual(retried['pool_synced'], after['total'])
                    self.assertEqual(retried['accounts'][0]['credits'], 70 if after['total'] else None)
                    self.assertEqual(self._list(), retried)
                    self.assertEqual(fetch.await_count, 3)

    def test_live_refusal_and_recovery_replace_cached_login_state(self):
        good = _status(_row())
        refused = _status(_row(disabled=True, disabled_reason='401 token revoked'))
        with mock.patch.object(wb2api, 'get_status', new=mock.AsyncMock(
                side_effect=[good, refused, refused, good, good])):
            self.assertEqual(self._list()['accounts'][0]['credits'], 70)
            self.assertTrue(self._live()['accounts'][0]['disabled'])
            revoked = self._list()['accounts'][0]
            self.assertIsNone(revoked['credits'])
            self.assertEqual(revoked['auth_status'], 'token_revoked')
            self.assertFalse(self._live()['accounts'][0]['disabled'])
            recovered = self._list()['accounts'][0]
            self.assertEqual(recovered['credits'], 70)
            self.assertFalse(recovered.get('auth_status'))

    def test_reorder_and_changing_counters_do_not_cancel_a_cache_hit(self):
        self._write('workbuddy-next.json', 'next')
        first = _status(_row(cooling=True, cool_remaining_sec=21), _row(uid='next'))
        next_read = _status(_row(uid='next', in_flight=1), _row(cooling=True, cool_remaining_sec=20))
        with mock.patch.object(wb2api, 'get_status', new=mock.AsyncMock(
                side_effect=[first, next_read])) as fetch:
            cached = self._list()
            self.assertEqual(self._live()['total'], 2)
            self.assertEqual(self._list(), cached)
            self.assertEqual(fetch.await_count, 2)

    def test_model_limits_and_first_failure_or_success_invalidate_only_on_transition(self):
        limit = {'model': 'm', 'reason': '6004', 'until': '2030-01-01T03:00:00Z',
                 'reset_at': '2030-01-01T04:00:00Z', 'remaining_sec': 9}
        with mock.patch.object(wb2api, 'get_status', return_value=_status(_row())) as fetch:
            cached = self._list()
            for fields, changed in (
                ({'rate_limited_models': [limit]}, True),
                ({'rate_limited_models': [{**limit, 'remaining_sec': 8}]}, False),
                ({'rate_limited_models': [{**limit, 'reset_at': '2030-01-02T04:00:00Z'}]}, True),
                ({'rate_limited_models': [{**limit, 'reason': 'updated'}]}, True),
                ({}, True),
                ({'err_total': 1}, True),
                ({'err_total': 2}, False),
                ({'err_total': 2, 'success_count': 1}, True),
                ({'err_total': 3, 'success_count': 2}, False),
            ):
                with self.subTest(fields=fields):
                    fetch.return_value = _status(_row(**fields))
                    self._live()
                    before = fetch.await_count
                    current = self._list()
                    self.assertEqual(fetch.await_count - before, int(changed))
                    if changed:
                        row = current['accounts'][0]
                        self.assertEqual(row['rate_limited_models'], fields.get('rate_limited_models', []))
                        self.assertEqual(row['err_total'], fields.get('err_total'))
                        self.assertEqual(row['success_count'], fields.get('success_count'))
                    else:
                        self.assertEqual(current, cached)
                    cached = current

    def test_other_group_billing_update_keeps_the_live_request_and_coalesced_readers(self):
        other = self.auth_dir.parent / 'other'
        other.mkdir()

        async def check():
            entered, release = asyncio.Event(), asyncio.Event()

            async def fetch(**_):
                entered.set()
                await release.wait()
                return _status(_row())

            with mock.patch.object(wb2api, 'get_status', new=mock.AsyncMock(side_effect=fetch)) as read:
                live = asyncio.create_task(accounts.upstream_status(None))
                await asyncio.wait_for(entered.wait(), 2)
                credits.note_session_failure('only', other)
                credits.note_session_failure('only', other)
                pending = asyncio.create_task(accounts.list_accounts(None))
                await asyncio.sleep(0)
                release.set()
                status, listed = await asyncio.wait_for(asyncio.gather(live, pending), 2)
                self.assertTrue(status['connected'])
                self.assertEqual(listed['pool_synced'], 1)
                self.assertEqual(listed['accounts'][0]['credits'], 70)
                self.assertEqual(read.await_count, 1)

        asyncio.run(check())

    def test_billing_restriction_during_a_status_read_drops_balance_without_faking_disconnect(self):
        auth = accounts._auth_dict(json.loads(self.path.read_text(encoding='utf8')), self.auth_dir)
        auth['_credit_file'] = self.path.name

        async def fetch(**_):
            await credits.get_credits(auth, force=True, record=False)
            return _status(_row())

        denied = (False, None, '查询失败 account_restricted', [])
        with mock.patch.object(credits, '_restrictions', {}), mock.patch.object(credits, '_cache', {}), \
             mock.patch.object(credits, '_waits', {}), mock.patch.object(credits, '_pending_checks', {}), \
             mock.patch.object(credits.tencent, 'fetch_credits', return_value=denied), \
             mock.patch.object(wb2api, 'get_status', new=fetch):
            listed = self._list()
            self.assertTrue(listed['pool_available'])
            self.assertEqual(listed['accounts'][0]['auth_status'], 'account_restricted')
            self.assertIsNone(listed['accounts'][0]['credits'])
            credits._clear_restriction((credits.session_scope(self.auth_dir), 'only'))
            self.assertEqual(accountcache.stats()['entries'], 0)

    def test_pre_alert_balance_cannot_refill_the_cache_after_a_billing_update(self):
        async def check():
            read = accountcache.Read(self.group, '')
            key = accounts._account_cache_key(read, self.auth_dir)
            signature = accounts._pool_signature(_status(_row()))
            self.assertTrue(read.accept(key, signature))
            credits.note_session_failure('only', self.auth_dir)
            credits.note_session_failure('only', self.auth_dir)
            accountcache.put(key, {'accounts': [_row()]}, read=read, signature=signature)
            self.assertIsNone(accountcache.get(key))

        asyncio.run(check())
        with mock.patch.object(wb2api, 'get_status', return_value=_status(_row())):
            row = self._list()['accounts'][0]
            self.assertTrue(row['needs_relogin'])
            self.assertIsNone(row['credits'])

    def test_in_place_login_replacement_drops_old_balance_before_gateway_reload(self):
        old = _status(_row())
        new = _status(_row(refresh_succeeded_at=1790000000, credits=16))
        with mock.patch.object(wb2api, 'get_status', new=mock.AsyncMock(
                side_effect=[old, old, new])) as fetch:
            previous = self._list()['accounts'][0]
            self.assertEqual(previous['credits'], 70)
            self._advance_login()
            changed = self._list()['accounts'][0]
            self.assertNotEqual(changed['account_revision'], previous['account_revision'])
            self.assertFalse(changed['in_pool'])
            self.assertIsNone(changed['credits'])
            self.assertEqual(self._list()['accounts'][0]['credits'], 16)
            self.assertEqual(fetch.await_count, 3)

    def test_login_replaced_during_status_request_is_not_confirmed_by_old_reply(self):
        async def fetch(**_):
            self._advance_login()
            return _status(_row())

        with mock.patch.object(wb2api, 'get_status', new=fetch):
            listed = self._list()['accounts'][0]
            self.assertEqual(listed['refresh_succeeded_at'], 1790000000)
            self.assertFalse(listed['in_pool'])
            self.assertIsNone(listed['credits'])

    def test_disabled_filename_never_inherits_a_pool_balance_or_cooldown(self):
        self.path.rename(self.path.with_suffix('.json.disabled'))
        state = _status(_row(cooling=True, cool_remaining_sec=60, rate_limited_models=[{'model': 'm'}]))
        with mock.patch.object(wb2api, 'get_status', return_value=state):
            for has_active in (False, True):
                with self.subTest(has_active=has_active):
                    if has_active:
                        self._write('workbuddy-active.json', 'only')
                    listed = self._list()
                    self.assertEqual(listed['pool_synced'], int(has_active))
                    paused = next(a for a in listed['accounts'] if a['disabled_by_panel'])
                    self.assertFalse(paused['in_pool'])
                    self.assertIsNone(paused['credits'])
                    self.assertFalse(paused.get('cooling'))
                    self.assertFalse(paused.get('rate_limited_models'))
                    self.assertEqual(paused['invalid_reason_code'], 'panel_disabled')
                    if has_active:
                        active = next(a for a in listed['accounts'] if not a['disabled_by_panel'])
                        self.assertEqual(active['credits'], 70)
                        self.assertTrue(active['cooling'])

    def test_disabled_file_preserves_known_protection_for_single_checkin(self):
        self.path.rename(self.path.with_suffix('.json.disabled'))
        state = _status(_row(disabled=True, disabled_reason='401 token revoked',
                             refresh_risk={'needs_review': True}))
        with mock.patch.object(wb2api, 'get_status', return_value=state):
            paused = self._list()['accounts'][0]
            self.assertFalse(paused['in_pool'])
            self.assertIsNone(paused['credits'])
            self.assertTrue(paused['disabled'])
            self.assertEqual(paused['auth_status'], 'token_revoked')
            self.assertTrue(paused['refresh_risk']['needs_review'])
            self.assertTrue(accounts._checkin_block_reason(paused, single=True))

    def _refresh(self, *, file=None, force=True):
        async def balance(auth, **_):
            credits = 70 if auth['_credit_file'] == self.path.name else 2
            return True, credits, '', False, None, []

        with mock.patch.object(accounts.accountrisk, 'batch_status', return_value=_status(_row())), \
             mock.patch.object(accounts.creditsvc, 'get_credits', side_effect=balance) as query:
            result = asyncio.run(accounts.refresh_all_credits(force, None, file, {'role': 'admin'}))
            return result, query.await_count

    def test_bulk_credits_do_not_overwrite_active_file_with_disabled_copy(self):
        archived = self._write('workbuddy-archived.json.disabled', 'only')
        for force in (True, False):
            result, calls = self._refresh(force=force)
            self.assertEqual((calls, result['succeeded'], result['skipped']), (1, 1, 1))
            self.assertEqual(result['credits'], {'only': 70})
            self.assertEqual(result['meta']['only']['account_revision'], wb2api.account_revision(self.path))
        result, calls = self._refresh(file=archived.name)
        self.assertEqual((calls, result['credits']), (1, {'only': 2}))
        self.assertEqual(result['meta']['only']['account_revision'], wb2api.account_revision(archived))

    def test_explicit_file_takes_precedence_over_disabled_alias(self):
        self._write(self.path.name + '.disabled', 'other')
        result, calls = self._refresh(file=self.path.name)
        self.assertEqual((calls, result['credits']), (1, {'only': 70}))

    def test_disabled_file_cannot_replay_cached_balance_on_automatic_refresh(self):
        self.path.rename(self.path.with_suffix('.json.disabled'))
        result, calls = self._refresh(force=False)
        self.assertEqual((calls, result['skipped']), (0, 1))
        self.assertIsNone(result['credits'].get('only'))

    def test_bulk_credits_require_a_unique_source_for_each_uid(self):
        self._write('workbuddy-another.json', 'only')
        with mock.patch.object(wb2api, 'get_status', return_value=_status(_row())):
            listed = self._list()
            self.assertEqual(listed['pool_synced'], 0)
            for row in listed['accounts']:
                self.assertEqual(row['invalid_reason_code'], 'ambiguous_identity')
                self.assertIsNone(row['credits'])
        result, calls = self._refresh()
        self.assertEqual((calls, result['skipped']), (0, 2))
        self.assertIsNone(result['credits'].get('only'))
        result, calls = self._refresh(file=self.path.name)
        self.assertEqual((calls, result['credits']), (1, {'only': 70}))

    def test_confirmed_source_wins_over_a_duplicate_regardless_of_file_order(self):
        other = self._write('workbuddy-another.json', 'only')
        for evidence in ('session', 'enterprise', 'file'):
            with self.subTest(evidence=evidence):
                rows = wb2api.list_auth_accounts(self.auth_dir)
                selected = next(a for a in rows if a['file'] == self.path.name)
                duplicate = next(a for a in rows if a['file'] == other.name)
                status = _row()
                if evidence == 'session':
                    duplicate['refresh_succeeded_at'] = 1790000000
                elif evidence == 'enterprise':
                    duplicate['enterprise_id'] = 'other'
                    status['enterprise_id'] = ''
                else:
                    status = wb2api.LocalPoolAccount(status, selected)
                wb2api.merge_pool_status(rows, {'accounts': [status]}, self.auth_dir)
                self.assertTrue(selected['in_pool'])
                self.assertEqual(selected['credits'], 70)
                self.assertFalse(duplicate['in_pool'])
                self.assertIsNone(duplicate['credits'])
                self.assertEqual(accounts._credit_sources(rows), [selected])

    def test_change_of_gateway_or_key_never_reuses_a_previous_success(self):
        for field, value in (('base_url', 'http://127.0.0.1:2'), ('api_key', 'rotated-test-key')):
            with self.subTest(field=field), mock.patch.dict(self.group):
                accountcache.clear()
                with mock.patch.object(wb2api, 'get_status', new=mock.AsyncMock(
                        side_effect=[_status(_row()), {'connected': False, 'status_error': 'unauthorized'}])):
                    self.assertEqual(self._list()['pool_synced'], 1)
                    self.group[field] = value
                    changed = self._list()
                    self.assertFalse(changed['pool_available'])
                    self.assertIsNone(changed['accounts'][0]['credits'])

    def test_slow_old_list_cannot_restore_the_balance_after_a_newer_failure(self):
        # 两个事件循环分别发起读取。先发出的成功回执晚于最新失败才返回。
        entered, release = threading.Event(), threading.Event()

        async def fetch(**_):
            if not entered.is_set():
                entered.set()
                self.assertTrue(await asyncio.to_thread(release.wait, 5))
                return _status(_row())
            return {'connected': False, 'status_error': 'unauthorized'}

        with mock.patch.object(wb2api, 'get_status', new=fetch), ThreadPoolExecutor(1) as worker:
            first = worker.submit(self._list)
            try:
                self.assertTrue(entered.wait(5))
                self.assertFalse(self._live()['connected'])
            finally:
                release.set()
            self.assertIsNone(first.result(timeout=5)['accounts'][0]['credits'])
            self.assertIsNone(self._list()['accounts'][0]['credits'])

    def test_list_joins_an_in_progress_status_even_when_old_list_is_cached(self):
        self.assertEqual(self._list()['pool_synced'], 0)

        async def check():
            entered, release = asyncio.Event(), asyncio.Event()

            async def fetch(**_):
                entered.set()
                await release.wait()
                return _status(_row())

            with mock.patch.object(wb2api, 'get_status', new=mock.AsyncMock(side_effect=fetch)) as read:
                live = asyncio.create_task(accounts.upstream_status(None))
                await asyncio.wait_for(entered.wait(), 2)
                retry = asyncio.create_task(accounts.list_accounts(None))
                await asyncio.sleep(0)
                release.set()
                status, listed = await asyncio.wait_for(asyncio.gather(live, retry), 2)
                self.assertEqual(status['total'], 1)
                self.assertEqual(listed['pool_synced'], 1)
                self.assertEqual(read.await_count, 1)

        asyncio.run(check())
