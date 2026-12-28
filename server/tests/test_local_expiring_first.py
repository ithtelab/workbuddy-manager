"""本地组的临期首选只影响正常的首次分配，不做额外查账或登录。"""
from __future__ import annotations

import json
import time
import unittest
from decimal import Decimal
from unittest import mock

import httpx

from server import upstreamsvc
from server.services import credits, grouppool, renew, tencent
from server.tests.test_local_single_account import SingleGroupFixture


class ExpiryRankTest(unittest.TestCase):
    # UTC 15:59，距离东八区次日零点还有一分钟。
    NOW = 21000 * 86400 + 15 * 3600 + 59 * 60

    def rank(self, entries, balance=100, reserve=0):
        rows = [{'at': self.NOW + seconds, 'amount': amount} for seconds, amount in entries]
        with mock.patch.object(credits, 'cached_expiring_credits', return_value=(balance, rows)):
            return grouppool._expiry_rank({'credit_reserve': reserve}, self.NOW)

    def test_local_midnight_and_rolling_seven_day_boundary(self):
        entries = [(60, 90), (-1, 3), (0, 50), (59, 8), (1, 2), (61, 7)]
        self.assertEqual(self.rank(entries), (21000, -10))
        self.assertEqual(self.rank([(60, 90), (61, 7)]), (21001, -97))
        self.assertEqual(self.rank([(7 * 86400, 3), (7 * 86400 + 1, 9)]), (21007, -3))
        self.assertIsNone(self.rank([(7 * 86400 + 1, 9)]))

    def test_invalid_and_depleted_buckets_and_reserve(self):
        self.assertIsNone(self.rank([(1, float('inf')), (2, float('nan')), (3, '7'), (4, True),
                                     (5, 0), (6, -1), (7.5, 3)]))
        self.assertIsNone(self.rank([(10, 50)], reserve=100))
        self.assertIsNone(self.rank([(10, 50)], reserve=False))
        self.assertEqual(self.rank([(10, 50)], reserve=90), (21000, -10))
        self.assertEqual(self.rank([(1, 0.1), (2, 0.2)]), (21000, Decimal('-0.3')))


class LocalExpiryTest(SingleGroupFixture, unittest.IsolatedAsyncioTestCase):
    A, B = 'aaa-long-uid', 'bbb-long-uid'

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.multiple(credits, _cache={}, _waits={}, _pending_checks={}))
        self.lookup = self.enterContext(mock.patch.object(tencent, 'fetch_credits', side_effect=AssertionError))
        self.set_mode()
        self.deadline = int(time.time()) + 3600

    def set_mode(self, *, single=False, expiring=True):
        self.group = upstreamsvc.update_upstream(self.group['id'], {
            'local_single_account': single, 'local_expiring_first': expiring})
        self.client = grouppool.GroupPoolClient(self.group)

    async def seed(self, path, amount=20, at=None):
        auth = renew._account_payload(json.loads(path.read_text(encoding='utf-8')), path.parent)
        auth['_credit_file'] = path.name
        rows = [{'at': self.deadline if at is None else at, 'amount': amount}]
        with mock.patch.object(tencent, 'fetch_credits', return_value=(True, 100, 'ok', rows)):
            ok, *_ = await credits.get_credits(auth, force=True, record=False)
            self.assertTrue(ok)

    async def test_only_new_conversations_and_search_consult_local_cache(self):
        await self.seed(self.b)
        self.set_mode(expiring=False)
        with mock.patch.object(credits, 'cached_expiring_credits', side_effect=AssertionError):
            self.assertEqual((await self.chat(conv='bound')).status_code, 200)
            self.set_mode(expiring=True)
            self.assertEqual((await self.chat(conv='bound')).status_code, 200)
        self.assertEqual((await self.chat(conv='new')).status_code, 200)
        self.assertEqual((await self.client.post('/v1/tools/search', json={'query': 'test'})).status_code, 200)
        await self.seed(self.a, amount=90)
        self.assertEqual((await self.chat(conv='new')).status_code, 200)
        self.assertEqual((await self.chat(conv='newer')).status_code, 200)
        self.assertEqual(self.calls, [self.A, self.A, self.B, self.B, self.B, self.A])
        self.lookup.assert_not_called()

    async def test_single_account_ignores_priority_on_first_bind_and_after_restart(self):
        self.set_mode(single=True)
        await self.seed(self.b)
        with mock.patch.object(credits, 'cached_expiring_credits', side_effect=AssertionError):
            await self.chat()
            saved = self.raw()
            grouppool.reset_state()
            self.set_mode(single=True, expiring=False)
            self.set_mode(single=True)
            self.assertEqual(self.raw(), saved)
            await self.chat(conv='next')
        self.assertEqual(self.calls, [self.A, self.A])

    async def test_equal_ranks_keep_existing_weights_and_earlier_day_beats_more_credit(self):
        await self.seed(self.a, amount=99, at=self.deadline + 86400)
        await self.seed(self.b, amount=1)
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.calls, [self.B])
        await self.seed(self.a, amount=1)
        await self.seed(self.put('later', weight=80), amount=99, at=self.deadline + 86400)
        await self.seed(self.put('less', weight=80), amount=0.5)
        self.put('unknown', weight=80)
        for i in range(10):
            await self.chat(conv=f'tie{i}')
        self.assertEqual(self.calls[1:].count(self.A), 9)
        self.assertEqual(self.calls[1:].count(self.B), 1)
        self.lookup.assert_not_called()

    async def test_another_directory_changed_credential_and_old_cache_cannot_rank(self):
        other = self.root / 'other'
        other.mkdir()
        await self.seed(self.put(self.B, directory=other))
        await self.chat()
        await self.seed(self.b)
        raw = json.loads(self.b.read_text(encoding='utf-8'))
        raw['auth']['refreshToken'] = 'new-synthetic'
        self.b.write_text(json.dumps(raw), encoding='utf-8')
        grouppool.reset_state()
        await self.chat()
        await self.seed(self.b)
        for scope, item in credits._cache[self.B].items():
            credits._cache[self.B][scope] = item._replace(at=time.time() - 61)
        grouppool.reset_state()
        await self.chat()
        self.assertEqual(self.calls, [self.A] * 3)
        self.lookup.assert_not_called()

    async def test_priority_does_not_override_health_realm_or_retries(self):
        await self.seed(self.b)
        global_path = self.put('world-uid', zone='global')
        await self.seed(global_path, amount=80)
        accounts = grouppool._load_group_accounts(self.directory)

        def pick(tried=None):
            result = grouppool._select_next_account(
                self.gkey, accounts, target_realm='cn', bare_model='m',
                tried=tried or set(), expiring_first=True)
            return result['uid']

        self.assertEqual(pick(), self.B)
        rt = grouppool._runtime_for(self.gkey, self.B)
        for key, value in [('cool_until', time.time() + 300), ('disabled', True), ('manual_disabled', True),
                           ('in_flight', 2), ('model_blocks', {'m': (time.time() + 300, 'blocked')})]:
            with self.subTest(key=key), mock.patch.object(rt, key, value):
                self.assertEqual(pick(), self.A)
        with mock.patch.object(credits, 'cached_expiring_credits', side_effect=AssertionError):
            self.assertEqual(pick({'already-tried'}), self.A)

    async def test_same_conversation_id_keeps_each_realms_original_binding(self):
        heavy = self.put('world-heavy', zone='global', weight=9)
        await self.seed(self.put('world-first', zone='global'))
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual((await self.chat('global:m')).status_code, 200)
        await self.seed(self.b)
        await self.seed(heavy, amount=90)
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual((await self.chat('global:m')).status_code, 200)
        self.assertEqual(self.calls, [self.A, 'world-first'] * 2)
        self.lookup.assert_not_called()

    async def test_denial_or_wait_never_replays_an_expiring_request(self):
        await self.seed(self.b)
        for status, body in ((429, {'code': 429}), (401, {'code': 12153}), (403, {'code': 11140})):
            async def deny(request):
                return httpx.Response(status, headers={'Retry-After': '70'}, json=body)
            self.behavior = deny
            grouppool.reset_state()
            self.calls.clear()
            with self.subTest(status=status):
                self.assertGreaterEqual((await self.chat()).status_code, 400)
                self.assertEqual(self.calls, [self.B])
        self.lookup.assert_not_called()

    async def test_priority_never_replaces_the_reserve_guard_or_retries_a_refused_check(self):
        raw = json.loads(self.b.read_text(encoding='utf-8'))
        raw['credit_reserve'] = 10
        self.b.write_text(json.dumps(raw), encoding='utf-8')
        await self.seed(self.b)

        async def denied(auth):
            auth['_spend_check'].observe(httpx.Response(429, headers={'Retry-After': '70'}, json={'code': 429}))
            return False, None, 'limited', []

        with mock.patch.object(tencent, 'fetch_credits', side_effect=denied) as check:
            response = await self.chat()
        self.assertEqual(response.status_code, 429)
        check.assert_awaited_once()
        self.assertEqual(check.await_args.args[0]['uid'], self.B)
        self.assertEqual(self.calls, [])

    async def test_ambiguous_uid_never_wins_priority(self):
        await self.seed(self.b)
        duplicate = self.directory / 'workbuddy-extra.json'
        duplicate.write_bytes(self.b.read_bytes())
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.calls, [self.A])
        self.lookup.assert_not_called()
