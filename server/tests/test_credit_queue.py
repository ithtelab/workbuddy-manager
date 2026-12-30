"""额度排队使用临时账号目录、内存配置和可变的模拟上游，不访问任何真实账号。"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from fastapi import FastAPI
import httpx

from server import config, db, security, upstreamsvc
from server.routers import accounts
from server.services import creditqueue as queue, credits, realm, taskrun, tencent, updater, wb2api


class CreditQueueTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.groups = []
        self.pool = {}
        self.values = {}
        self.writes = []
        self.queries = []
        self.data = {}
        self.dead = set()
        self.snapshots = []
        self.failures = {}
        self.default = self.group(None)
        self.patch(config, 'UPSTREAM_CONFIG', self.root / 'config.json')
        self.patch(upstreamsvc, 'default_upstream', lambda: self.default)
        self.patch(upstreamsvc, 'list_upstreams', lambda: deepcopy(self.groups))
        self.patch(db, 'get_setting', lambda k, default=None: deepcopy(self.data.get(k, default)))
        self.patch(db, 'set_setting', lambda k, value: self.data.__setitem__(k, deepcopy(value)))
        self.patch(queue, '_next_due', 0.0)
        self.patch(queue, '_running', None)
        self.patch(queue, '_scheduler', None)
        self.patch(wb2api, '_session_dead_cached', lambda directory: self.dead)
        self.read_snapshot = credits.snapshot_entries
        self.patch(credits, 'snapshot_entries', lambda **_: {'accounts': self.snapshots})
        self.patch(queue.accountcache, 'invalidate', mock.Mock())
        self.patch(taskrun, 'is_running', mock.Mock(return_value=False))
        self.patch(updater, 'is_running', mock.Mock(return_value=False))
        self.patch(queue.reload, 'state', lambda: {'running': False})
        self.patch(wb2api, 'get_status', mock.AsyncMock(side_effect=self.get_status))
        self.admin_write = wb2api.set_manual_disabled
        self.patch(wb2api, 'set_manual_disabled', mock.AsyncMock(side_effect=self.write))
        self.patch(credits, 'get_credits', mock.AsyncMock(side_effect=self.credits))
        self.patch(wb2api, 'set_account_disabled', mock.Mock(side_effect=AssertionError('rename')))
        self.patch(wb2api, 'revive_account', mock.AsyncMock(side_effect=AssertionError('revive')))
        self.patch(security, 'audit', mock.Mock())
        self.save()

    async def asyncTearDown(self):
        await queue.stop_scheduler()
        self.assertFalse(queue._guard.locked())
        wb2api.set_account_disabled.assert_not_called()
        wb2api.revive_account.assert_not_awaited()

    def patch(self, obj, name, value):
        self.enterContext(mock.patch.object(obj, name, value))

    def group(self, ident):
        path = self.root / str(ident or 0)
        path.mkdir()
        g = {'id': ident, 'name': f'group-{ident}', 'auth_dir': str(path), 'enabled': True,
             'is_default': ident is None, 'base_url': f'http://127.0.0.1:{9500 + (ident or 0)}',
             'api_key': f'secret-{ident}'}
        self.groups.append(g)
        self.pool[g['base_url']] = {}
        return g

    def account(self, uid, value, *, group=None, realm='cn', expired=False, renamed=False, **extra):
        group = group or self.default
        path = Path(group['auth_dir']) / (f'workbuddy-{uid}.json' + ('.disabled' if renamed else ''))
        path.write_text(json.dumps({'account': {'uid': uid}, 'auth': {
            'accessToken': 'fake-token', 'realm': realm, 'expiresAt': 1 if expired else 0,
        }}), encoding='utf-8')
        entry = {'uid': uid, 'realm': realm, 'credits': 100, 'disabled': False,
                 'manual_disabled': False, 'manual_reason': '', 'cooling': False, **extra}
        self.pool[group['base_url']][uid] = entry
        self.values[uid] = value
        return entry

    def get_status(self, *, base_url, api_key):
        g = next(g for g in self.groups if g['base_url'] == base_url)
        self.assertEqual(api_key, g['api_key'])
        return {'connected': True, 'accounts': deepcopy(list(self.pool[base_url].values()))}

    def write(self, uid, disable, reason='', *, base_url, api_key, report_rejection=False):
        self.writes.append((uid, disable, base_url, api_key))
        if uid in self.failures:
            return False, 'secret network failure', self.failures[uid]
        self.pool[base_url][uid].update(manual_disabled=disable, manual_reason=reason)
        return True, 'ok', 'ok'

    def credits(self, auth, *, force, nickname):
        uid = auth['uid']
        self.queries.append(uid)
        self.assertTrue(force)
        self.assertIn('_risk_auth_dir', auth)
        value = self.values[uid]
        if isinstance(value, Exception):
            raise value
        return value != 'bad', value, 'never log this', False, None, []

    def save(self, **kw):
        queue.set_plan({**queue._DEFAULT, 'enabled': True, **kw})

    async def run_once(self, *, restore=False):
        await queue.start_round(restore=restore)
        self.assertFalse(queue.status()['running'])
        return queue.status()['groups'][0]

    def test_defaults_validation_and_stale_edit(self):
        self.data.clear()
        self.assertEqual(queue.status()['plan'], {**queue._DEFAULT, 'revision': ''})
        self.data[queue._KEY] = {'enabled': 1, 'slots': True, 'threshold': 5, 'interval_minutes': 0}
        self.assertEqual(queue.status()['plan'], {**queue._DEFAULT, 'threshold': 5, 'revision': ''})
        for field, bad in (('enabled', 1), ('slots', 0), ('slots', 51), ('slots', True),
                           ('threshold', -1), ('threshold', 1_000_001), ('threshold', 1.0),
                           ('interval_minutes', 0), ('interval_minutes', 1441)):
            with self.subTest(field=field, value=bad), self.assertRaises(ValueError):
                self.save(**{field: bad})
        self.save(slots=50, interval_minutes=1440, threshold=0)
        old = queue.status()['plan']
        self.save()
        with self.assertRaises(queue.QueueConflict):
            queue.set_plan(old)

    async def test_first_run_keeps_two_highest_and_reports_counts_only(self):
        for i in range(6):
            self.account(str(i), 300 + i)
        info = await self.run_once()
        self.assertEqual([w[0] for w in self.writes], ['0', '1', '2', '3'])
        self.assertEqual(info['managed'], 4)
        self.assertEqual(info['last_round']['active'], 2)
        self.assertTrue(all(a['manual_reason'].startswith(queue._PREFIX)
                            for a in list(self.pool[self.default['base_url']].values())[:4]))
        self.queries.clear()
        await self.run_once()
        self.assertEqual(self.queries, ['4', '5'])
        payload = json.dumps(queue.status())
        for part in ('secret-', 'fake-token', 'workbuddy-', 'credits_at_disable', 'manual_reason'):
            self.assertNotIn(part, payload)

    async def test_unknown_active_and_last_known_account_never_disabled(self):
        for i, value in enumerate(('bad', None, RuntimeError('secret'), False, float('nan'), -1)):
            self.account(str(i), value)
        self.account('healthy', 5)
        info = await self.run_once()
        self.assertEqual(info['last_round']['unknown'], 6)
        self.assertFalse(self.writes)

    async def test_low_pool_retains_one_then_recovers_from_top_valid_snapshot(self):
        for i in range(4):
            self.account(str(i), i)
        result = await self.run_once()
        self.assertEqual(result['last_round']['active'], 1)
        self.assertEqual([w[0] for w in self.writes], ['0', '1', '2'])
        self.queries.clear()
        self.writes.clear()
        self.values.update({'1': 100, '2': 200})
        self.snapshots = [{'uid': uid, 'credits': v} for uid, v in [('0', 600), ('1', 140), ('2', 900)]]
        result = await self.run_once()
        self.assertEqual(self.queries, ['3', '2', '0', '1'])
        self.assertEqual([w[:2] for w in self.writes], [('2', False), ('3', True), ('1', False)])
        self.assertEqual(result['last_round']['active'], 2)
        self.assertEqual(result['managed'], 2)

    async def test_candidate_order_ignores_other_groups_snapshot_for_same_uid(self):
        self.save(slots=1)
        for i in range(3):
            self.account(str(i), 100 + i)
        await self.run_once()
        self.queries.clear()
        self.values['2'] = 0
        self.patch(credits, 'snapshot_entries', self.read_snapshot)
        credits.record_balance('0', '', 150, scope=credits._billing_scope({}, self.default['auth_dir']))
        credits.record_balance('1', '', 900, scope=credits._billing_scope({}, self.root / 'other'))
        await self.run_once()
        self.assertEqual(self.queries, ['2', '0'])

    async def test_one_slot_enable_before_disable_and_unknown_candidate_untouched(self):
        self.save(slots=1)
        for i, value in enumerate((5, 10, 25, 100)):
            self.account(str(i), value)
        await self.run_once()
        self.writes.clear()
        self.values.update({'0': None, '1': 'bad', '2': 100, '3': 99.5})
        info = await self.run_once()
        self.assertEqual([w[:2] for w in self.writes], [('2', False), ('3', True)])
        self.assertEqual(info['last_round']['unknown'], 2)
        self.assertEqual(info['last_round']['active'], 1)

    async def test_rotation_and_threshold_equality(self):
        self.account('a', 100)
        self.account('b', 200)
        self.account('c', 300)
        await self.run_once()
        self.writes.clear()
        self.values.update({'b': 99, 'c': 100})
        result = await self.run_once()
        self.assertEqual([w[:2] for w in self.writes], [('b', True), ('a', False)])
        self.assertEqual(result['last_round']['active'], 2)

    async def test_manual_cooling_disabled_expired_paused_and_missing_skip(self):
        self.account('manual', 1000, manual_disabled=True, manual_reason='运维停用')
        self.account('spoof', 1000, manual_disabled=True, manual_reason=queue._PREFIX + '余额 1')
        self.account('cool', 1000, manual_disabled=True, manual_reason='手动冷却（到期 2099）')
        self.account('sys', 1000, disabled=True)
        self.account('old', 1000, expired=True)
        self.account('dead', 1000)
        self.dead.add('dead')
        self.account('rename', 1000, renamed=True)
        self.account('paused', 1000, refresh_risk={'until': time.time() + 500})
        self.account('cold', 1000, cooling=True)
        self.account('away', 1000)
        del self.pool[self.default['base_url']]['away']
        self.account('active', 10)
        result = await self.run_once()
        self.assertEqual(self.queries, ['active'])
        self.assertFalse(self.writes)
        self.assertEqual(result['last_round']['active'], 1)

    async def test_manual_enable_exemption_persists_until_save(self):
        a = self.account('a', 1)
        b = self.account('b', 200)
        c = self.account('c', 300)
        await self.run_once()
        self.writes.clear()
        a.update(manual_disabled=False, manual_reason='')
        result = await self.run_once()
        self.assertEqual(result['exempt'], 1)
        self.assertEqual([w[:2] for w in self.writes], [('b', True)])
        self.assertFalse(a['manual_disabled'])
        self.assertTrue(b['manual_disabled'])
        self.assertFalse(c['manual_disabled'])
        await self.run_once()
        self.assertFalse(a['manual_disabled'])
        self.save()
        self.assertEqual(queue.status()['groups'][0]['exempt'], 0)
        await self.run_once()
        self.assertTrue(a['manual_disabled'])
        self.assertFalse(b['manual_disabled'])

    async def test_explicit_restore_requires_off_and_respects_new_reason_and_risk(self):
        self.save(slots=1)
        a = self.account('a', 11)
        b = self.account('b', 12)
        self.account('c', 13)
        self.account('d', 100)
        await self.run_once()
        a['manual_reason'] = '手动冷却（到期 2099）'
        b['disabled'] = True
        with self.assertRaises(queue.QueueConflict):
            queue.start_round(restore=True)
        self.save(enabled=False)
        self.assertEqual(len(self.writes), 3)
        self.queries.clear()
        self.writes.clear()
        with self.assertRaises(queue.QueueConflict):
            queue.start_round()
        after = await self.run_once(restore=True)
        self.assertEqual([w[:2] for w in self.writes], [('c', False)])
        self.assertFalse(self.queries)
        self.assertEqual(after['managed'], 1)
        self.assertTrue(a['manual_disabled'])
        b['disabled'] = False
        after = await self.run_once(restore=True)
        self.assertEqual(after['managed'], 0)
        self.assertFalse(b['manual_disabled'])

    async def test_no_route_stops_group_and_recovers(self):
        for uid in 'abc':
            self.account(uid, 5)
        self.failures['a'] = 'no_route'
        blocked = await self.run_once()
        self.assertEqual(blocked['last_round']['reason'], 'no_route')
        self.assertEqual(blocked['managed'], 0)
        self.assertEqual(len(self.writes), 1)
        self.failures.clear()
        recovered = await self.run_once()
        self.assertEqual(recovered['last_round']['reason'], '')
        self.assertEqual(recovered['managed'], 2)

    async def test_failed_write_does_not_consume_a_slot_or_create_ownership(self):
        for uid in 'abcd':
            self.account(uid, 7)
        self.failures.update({'a': 'not_found', 'b': 'error'})
        result = await self.run_once()
        self.assertEqual(result['last_round']['failed'], 2)
        self.assertEqual(result['managed'], 1)
        self.assertEqual(result['last_round']['active'], 3)

    async def test_concurrent_user_change_aborts_before_writing(self):
        a = self.account('a', 5)
        b = self.account('b', 200)

        def take_over(*args, **kwargs):
            b.update(manual_disabled=True, manual_reason='administrator')
            return self.credits(*args, **kwargs)

        credits.get_credits.side_effect = take_over
        info = await self.run_once()
        self.assertFalse(self.writes)
        self.assertFalse(a['manual_disabled'])
        self.assertEqual(info['last_round']['reason'], 'changed')

    async def test_disabled_mid_round_stops_remaining_calls(self):
        self.account('a', 1)
        self.account('b', 200)

        def disable(*args, **kwargs):
            self.save(enabled=False)
            return self.credits(*args, **kwargs)

        credits.get_credits.side_effect = disable
        info = await self.run_once()
        self.assertFalse(self.writes)
        self.assertEqual(self.queries, ['a'])
        self.assertEqual(info['last_round']['reason'], 'changed')

    async def test_group_and_realm_isolation_shared_endpoint_never_written(self):
        self.save(slots=1)
        other = self.group(2)
        unsupported = self.group(3)
        unsupported['base_url'] = self.default['base_url']
        disabled = self.group(4)
        disabled['enabled'] = False
        for g in (self.default, other):
            for realm in ('cn', 'global'):
                self.account(realm + '1', 100, group=g, realm=realm)
                self.account(realm + '2', 300, group=g, realm=realm)
        groups = queue.status()['groups']
        self.assertEqual([g['reason'] for g in groups], ['', '', 'local_pool', 'group_disabled'])
        await self.run_once()
        self.assertEqual(self.writes, [
            (realm + '1', True, g['base_url'], g['api_key'])
            for g in (self.default, other) for realm in ('cn', 'global')])
        self.assertEqual([g['managed'] for g in queue.status()['groups']], [2, 2, 0, 0])

    async def test_unavailable_or_conflicting_realms_do_not_consume_cn_slots(self):
        self.save(slots=1)
        self.account('cn1', 100)
        self.account('cn2', 300)
        self.account('global', 900, realm='global')['realm'] = 'cn'
        self.account('legacy', 900).pop('realm')
        self.account('conflict', 900, realm='global')['realm'] = 'cn'
        self.account('wrong-domain', 900)
        self.account('mixed-domains', 900)
        self.account('upstream-blocked', 900, realm_unavailable=True)
        # 旧版上游可能统一回报 cn，或省略版本。以原始凭证为准。
        base = Path(self.default['auth_dir'])
        for uid in ('legacy', 'conflict', 'wrong-domain', 'mixed-domains'):
            file = base / f'workbuddy-{uid}.json'
            raw = json.loads(file.read_text('utf-8'))
            if uid == 'conflict':
                raw['realm'] = 'cn'
            elif uid == 'mixed-domains':
                raw['domain'] = 'eu.workbuddy.ai'
                raw['auth']['domain'] = 'codebuddy.cn'
            else:
                raw['auth']['domain'] = 'eu.workbuddy.ai'
                if uid == 'legacy':
                    raw['auth'].pop('realm')
            file.write_text(json.dumps(raw), encoding='utf-8')
        with mock.patch.object(realm, 'global_enabled', return_value=False):
            result = await self.run_once()
        self.assertEqual(result['last_round']['reason'], '')
        self.assertEqual(result['last_round']['active'], 1)
        self.assertEqual(self.queries, ['cn1', 'cn2'])
        self.assertEqual([w[:2] for w in self.writes], [('cn1', True)])

    async def test_reopening_global_preserves_manual_protection_and_standby(self):
        self.save(slots=1)
        a = self.account('a', 1, realm='global')
        b = self.account('b', 150, realm='global')
        self.account('c', 300, realm='global')
        await self.run_once()
        a.update(manual_disabled=False, manual_reason='')
        queue.note_manual_change(self.default, 'a', False)
        self.queries.clear()
        self.writes.clear()
        # 关闭国际版后，不能把此时池中同 uid 的国内版状态当成管理员的启停操作。
        saved = deepcopy((a, b))
        a.update(realm='cn', manual_disabled=True, manual_reason='manual')
        b.update(realm='cn', manual_disabled=False, manual_reason='')
        with mock.patch.object(realm, 'global_enabled', return_value=False):
            result = await self.run_once()
        self.assertEqual(result['last_round']['reason'], '')
        self.assertEqual(result['last_round']['active'], 0)
        self.assertEqual((result['exempt'], result['managed']), (1, 1))
        self.assertFalse(self.queries)
        self.assertFalse(self.writes)
        a.update(saved[0])
        b.update(saved[1])
        result = await self.run_once()
        self.assertEqual((result['exempt'], result['managed']), (1, 1))
        self.assertEqual(self.queries, ['a', 'c'])
        self.assertFalse(self.writes)

    async def test_disabled_global_cannot_be_restored_until_routable_again(self):
        a = self.account('a', 1, realm='global')
        self.account('b', 300, realm='global')
        await self.run_once()
        self.save(enabled=False)
        self.writes.clear()
        with mock.patch.object(realm, 'global_enabled', return_value=False):
            result = await self.run_once(restore=True)
        self.assertEqual(result['last_round']['reason'], '')
        self.assertEqual(result['managed'], 1)
        self.assertTrue(a['manual_disabled'])
        self.assertFalse(self.writes)
        self.assertEqual((await self.run_once(restore=True))['managed'], 0)
        self.assertEqual([w[:2] for w in self.writes], [('a', False)])

    async def test_recheck_native_realm_after_listing_before_balance_query(self):
        self.account('a', 1)
        self.account('b', 300)
        file = Path(self.default['auth_dir']) / 'workbuddy-a.json'

        def switched(**kwargs):
            raw = json.loads(file.read_text('utf-8'))
            raw['auth']['realm'] = 'global'
            file.write_text(json.dumps(raw), encoding='utf-8')
            return self.get_status(**kwargs)

        wb2api.get_status.side_effect = switched
        with mock.patch.object(realm, 'global_enabled', return_value=False):
            result = await self.run_once()
        self.assertEqual(result['last_round']['reason'], 'changed')
        self.assertIsNone(result['last_round']['active'])
        self.assertNotIn('a', self.queries)
        self.assertFalse(self.writes)

    async def test_global_disabled_between_query_and_write_invalidates_decision(self):
        self.account('a', 1, realm='global')
        self.account('b', 300, realm='global')
        with mock.patch.object(realm, 'global_enabled', return_value=True) as enabled:
            def switched(**kwargs):
                if self.queries:
                    enabled.return_value = False
                return self.get_status(**kwargs)

            wb2api.get_status.side_effect = switched
            result = await self.run_once()
        self.assertEqual(self.queries, ['a', 'b'])
        self.assertEqual(result['last_round']['reason'], 'changed')
        self.assertEqual(result['managed'], 0)
        self.assertFalse(self.writes)

    async def test_scope_change_never_restores_to_another_upstream(self):
        self.account('a', 1)
        self.account('b', 100)
        await self.run_once()
        self.save(enabled=False)
        self.default['base_url'] = 'http://example.invalid'
        wb2api.get_status.reset_mock()
        info = await self.run_once(restore=True)
        self.assertEqual(info['reason'], 'scope_changed')
        wb2api.get_status.assert_not_awaited()

    async def test_maintenance_or_status_failure_short_circuits(self):
        self.account('a', 1)
        self.account('b', 100)
        for probe, reason in ((taskrun.is_running, 'task_busy'), (updater.is_running, 'updating')):
            probe.return_value = True
            result = await self.run_once()
            self.assertEqual(result['last_round']['reason'], reason)
            probe.return_value = False
        wb2api.get_status.assert_not_awaited()
        wb2api.get_status.side_effect = lambda **_: {'connected': False}
        result = await self.run_once()
        self.assertEqual(result['last_round']['reason'], 'offline')
        self.assertFalse(self.writes)
        self.assertFalse(self.queries)

    async def test_started_twice_manual_interlock_and_cancellation(self):
        self.account('a', 2)
        self.account('b', 500)
        started = asyncio.Event()

        async def observed(*args, **kwargs):
            started.set()
            return self.credits(*args, **kwargs)

        credits.get_credits.side_effect = observed
        async with queue.manual_change(self.default):
            running = queue.start_round()
            with self.assertRaises(queue.QueueConflict):
                queue.start_round()
            await asyncio.wait_for(started.wait(), timeout=2)
            self.assertFalse(self.writes)
        await running
        self.assertFalse(self.writes)
        self.assertEqual(queue.status()['groups'][0]['last_round']['reason'], 'changed')
        await self.run_once()
        self.assertEqual(len(self.writes), 1)
        queue.start_scheduler()
        queue.start_round()
        await queue.stop_scheduler()
        self.assertFalse(queue.status()['running'])

    async def test_api_read_write_roles_validation_and_audit(self):
        app = FastAPI()
        app.include_router(accounts.router)
        user = {'username': 'demo', 'role': 'viewer'}
        app.dependency_overrides[security.current_user] = lambda: user
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url='http://test') as client:
            path = '/api/accounts/credit-queue'
            self.assertEqual((await client.get(path)).status_code, 200)
            self.assertEqual((await client.put(path, json=queue._DEFAULT)).status_code, 403)
            for action in ('run', 'restore'):
                self.assertEqual((await client.post(f'{path}/{action}')).status_code, 403)
            security.audit.assert_not_called()
            user['role'] = 'admin'
            self.assertEqual((await client.put(path, json={'slots': 1})).status_code, 400)
            self.assertEqual((await client.put(path, json=queue._DEFAULT)).status_code, 200)
            self.assertEqual((await client.post(path + '/run')).status_code, 409)
            self.assertEqual((await client.post(path + '/restore')).status_code, 202)
            await queue._running
            self.assertEqual([c.args[1] for c in security.audit.call_args_list],
                             ['update_credit_queue', 'restore_credit_queue'])


    async def test_unconfirmed_write_retains_identity_until_late_echo_or_restart(self):
        a = self.account('a', 10)
        self.account('b', 300)
        delayed = {}

        def timeout(uid, disabled, reason, **kwargs):
            delayed.update(uid=uid, reason=reason)
            raise TimeoutError()

        wb2api.set_manual_disabled.side_effect = timeout
        status = await self.run_once()
        self.assertEqual(status['pending'], 1)
        self.assertEqual(status['managed'], 0)
        self.assertFalse(a['manual_disabled'])
        # 模拟进程重启后读到延迟到达的上游状态及上轮持久化的意图。
        self.data = json.loads(json.dumps(self.data))
        a.update(manual_disabled=True, manual_reason=delayed['reason'])
        wb2api.set_manual_disabled.side_effect = self.write
        self.save(enabled=False)
        status = await self.run_once(restore=True)
        self.assertEqual(status['pending'], 0)
        self.assertEqual(status['managed'], 0)
        self.assertFalse(a['manual_disabled'])

    async def test_success_without_confirmed_replacement_keeps_last_available_account(self):
        self.save(slots=1)
        self.account('a', 100)
        b = self.account('b', 400)
        await self.run_once()
        self.values['b'] = 0
        self.writes.clear()
        wb2api.set_manual_disabled.side_effect = lambda *a, **kw: (True, 'ok', 'ok')
        status = await self.run_once()
        self.assertEqual(status['last_round']['failed'], 1)
        self.assertFalse(b['manual_disabled'])
        self.assertEqual(status['pending'], 1)
        self.assertEqual(status['managed'], 0)
        await self.run_once()
        self.assertEqual(wb2api.set_manual_disabled.await_count, 2)

    async def test_disabling_interrupts_long_pause_between_queries(self):
        self.account('a', 1)
        self.account('b', 100)
        self.patch(queue.taskpacing, 'delay_bounds', lambda: (600, 600))
        started = asyncio.Event()

        def observed(*args, **kwargs):
            started.set()
            return self.credits(*args, **kwargs)

        credits.get_credits.side_effect = observed
        running = queue.start_round()
        await asyncio.wait_for(started.wait(), 2)
        self.save(enabled=False)
        await asyncio.wait_for(running, 2)
        self.assertEqual(self.queries, ['a'])
        self.assertFalse(self.writes)
        await self.run_once(restore=True)

    async def test_manual_reenable_then_save_reclaims_immediately(self):
        a = self.account('a', 1)
        self.account('b', 300)
        await self.run_once()
        self.assertTrue(a['manual_disabled'])
        a.update(manual_disabled=False, manual_reason='')
        queue.note_manual_change(self.default, 'a', False)
        self.assertEqual(queue.status()['groups'][0]['managed'], 0)
        self.assertEqual(queue.status()['groups'][0]['exempt'], 1)
        self.save()
        await self.run_once()
        self.assertTrue(a['manual_disabled'])

    async def test_duplicate_uid_and_corrupt_status_fail_closed(self):
        a = self.account('a', 1)
        self.account('b', 200)
        path = Path(self.default['auth_dir'])
        duplicate = path / 'workbuddy-copy.json'
        duplicate.write_bytes((path / 'workbuddy-a.json').read_bytes())
        self.assertEqual((await self.run_once())['last_round']['reason'], 'ambiguous')
        duplicate.unlink()
        del a['manual_disabled']
        self.assertEqual((await self.run_once())['last_round']['reason'], 'ambiguous')
        self.assertFalse(self.queries)
        self.assertFalse(self.writes)

    async def test_incomplete_plan_fails_closed_and_invalid_summary_not_leaked(self):
        self.account('a', 1)
        self.account('b', 200)
        await self.run_once()
        plan = self.data[queue._KEY]
        plan['slots'] = 0
        self.assertFalse(queue.status()['plan']['enabled'])
        plan.update(slots=1, revision='secret-not-a-revision')
        self.data[queue._state_key(self.default)]['last_round']['reason'] = 'secret-error'
        status = queue.status()
        self.assertFalse(status['plan']['enabled'])
        self.assertIsNone(status['groups'][0]['last_round'])
        self.assertNotIn('secret', str(status))
        with self.assertRaises(queue.QueueConflict):
            queue.start_round()

    async def test_unresolvable_group_path_does_not_block_other_groups(self):
        broken = self.group(1)
        broken['auth_dir'] = 'bad' + chr(0) + 'path'
        another = self.group(2)
        a = self.account('a', 1, group=another)
        self.account('b', 200, group=another)
        await self.run_once()
        self.assertEqual(queue.status()['groups'][1]['reason'], 'missing_dir')
        self.assertTrue(a['manual_disabled'])

    async def test_manual_takeover_preserved_on_restore_even_with_identical_reason(self):
        a = self.account('a', 1)
        self.account('b', 300)
        await self.run_once()
        self.assertTrue(a['manual_disabled'])
        result = await accounts._apply_account_disabled(
            'workbuddy-a.json', {'disabled': True, 'reason': a['manual_reason']},
            self.default, Path(self.default['auth_dir']), mock.Mock())
        self.assertTrue(result['ok'])
        self.assertEqual(queue.status()['groups'][0]['managed'], 0)
        self.save(enabled=False)
        await self.run_once(restore=True)
        self.assertTrue(a['manual_disabled'])

    async def test_exempt_zero_never_replaces_last_positive_balance(self):
        self.save(slots=1)
        a = self.account('a', 0)
        b = self.account('b', 350)
        await self.run_once()
        a.update(manual_disabled=False, manual_reason='')
        queue.note_manual_change(self.default, 'a', False)
        self.writes.clear()
        for amount in (350, 49):
            self.values['b'] = amount
            result = await self.run_once()
            self.assertEqual(result['last_round']['active'], 2)
            self.assertFalse(self.writes)
            self.assertFalse(b['manual_disabled'])

    async def test_all_low_exempt_accounts_allow_temporary_extra_slot(self):
        self.save(slots=1)
        a = self.account('a', 1)
        b = self.account('b', 2)
        c = self.account('c', 350)
        await self.run_once()
        a.update(manual_disabled=False, manual_reason='')
        queue.note_manual_change(self.default, 'a', False)
        c.update(manual_disabled=True, manual_reason='人工停用')
        self.values['b'] = 300
        self.writes.clear()
        await self.run_once()
        await self.run_once()
        self.assertEqual([w[:2] for w in self.writes], [('b', False)])
        self.assertFalse(a['manual_disabled'])
        self.assertFalse(b['manual_disabled'])
        self.assertTrue(c['manual_disabled'])

    async def test_restore_before_late_disable_echo_preserves_token_across_retries(self):
        self.save(slots=1)
        a = self.account('a', 1)
        b = self.account('b', 300)
        wb2api.set_manual_disabled.side_effect = TimeoutError()
        self.assertEqual((await self.run_once())['pending'], 1)
        old_reason = wb2api.set_manual_disabled.call_args.args[2]
        self.data = json.loads(json.dumps(self.data))
        wb2api.set_manual_disabled.side_effect = self.write
        self.values.update(a=350, b=80)
        self.assertEqual((await self.run_once())['pending'], 1)
        self.assertFalse(b['manual_disabled'])
        self.values.update(a=1, b=300)
        await self.run_once()
        self.assertEqual(wb2api.set_manual_disabled.await_count, 1)
        self.save(enabled=False)
        self.assertEqual((await self.run_once(restore=True))['pending'], 1)
        a.update(manual_disabled=True, manual_reason=old_reason)
        self.assertEqual((await self.run_once(restore=True))['pending'], 0)
        self.assertEqual([w[:2] for w in self.writes], [('a', False)])

    async def test_manual_disable_supersedes_pending_intent(self):
        self.account('a', 1)
        self.account('b', 300)
        wb2api.set_manual_disabled.side_effect = TimeoutError()
        self.assertEqual((await self.run_once())['pending'], 1)
        wb2api.set_manual_disabled.side_effect = self.write
        await accounts._apply_account_disabled(
            'workbuddy-a.json', {'disabled': True}, self.default,
            Path(self.default['auth_dir']), mock.Mock())
        self.save(enabled=False)
        self.assertEqual((await self.run_once(restore=True))['pending'], 0)
        self.assertEqual([w[:2] for w in self.writes], [('a', True)])

    async def test_auto_enable_status_offline_never_creates_exemption(self):
        self.save(slots=1)
        a = self.account('a', 1)
        self.account('b', 300)
        await self.run_once()
        self.values.update(a=350, b=5)
        self.writes.clear()

        def enable_then_offline(*args, **kwargs):
            result = self.write(*args, **kwargs)
            wb2api.get_status.side_effect = lambda **_: {'connected': False}
            return result

        wb2api.set_manual_disabled.side_effect = enable_then_offline
        self.assertEqual((await self.run_once())['last_round']['reason'], 'offline')
        self.assertFalse(a['manual_disabled'])
        self.data = json.loads(json.dumps(self.data))
        wb2api.set_manual_disabled.side_effect = self.write
        wb2api.get_status.side_effect = self.get_status
        self.values.update(a=10, b=300)
        self.assertEqual((await self.run_once())['exempt'], 0)
        self.assertEqual([w[:2] for w in self.writes], [('a', False), ('a', True)])

    async def test_manually_disabled_during_unconfirmed_auto_enable_never_restored(self):
        self.save(slots=1)
        a = self.account('a', 1)
        self.account('b', 300)
        await self.run_once()
        self.values.update(a=350, b=5)
        wb2api.set_manual_disabled.side_effect = TimeoutError()
        self.assertEqual((await self.run_once())['pending'], 1)
        a['manual_reason'] = '人工停用'
        wb2api.set_manual_disabled.side_effect = self.write
        self.save(enabled=False)
        self.assertEqual((await self.run_once(restore=True))['pending'], 0)
        self.assertTrue(a['manual_disabled'])
        self.assertEqual([w[:2] for w in self.writes], [('a', True)])

    async def test_duplicate_non_default_endpoints_and_directories_all_skipped(self):
        first = self.group(1)
        self.group(2)['base_url'] = first['base_url'].replace('127.0.0.1', 'localhost') + '/'
        third = self.group(3)
        self.group(4)['auth_dir'] = third['auth_dir']
        self.account('a', 1, group=first)
        self.account('b', 350, group=first)
        self.account('c', 1, group=third)
        self.account('d', 350, group=third)
        await self.run_once()
        self.assertEqual([g['reason'] for g in queue.status()['groups']], [''] + ['duplicate'] * 4)
        self.assertFalse(self.queries)
        self.assertFalse(self.writes)

    async def test_cleared_directory_keeps_outstanding_managed_records_visible(self):
        group = self.group(1)
        path = group['auth_dir']
        a = self.account('a', 1, group=group)
        self.account('b', 350, group=group)
        await self.run_once()
        group['auth_dir'] = ''
        self.save(enabled=False)
        await self.run_once(restore=True)
        summary = queue.status()['groups'][1]
        self.assertEqual(summary['managed'], 1)
        self.assertEqual(summary['reason'], 'missing_dir')
        self.assertTrue(a['manual_disabled'])
        group['auth_dir'] = path
        await self.run_once(restore=True)
        self.assertFalse(a['manual_disabled'])

    def set_enterprise(self, uid, enterprise):
        file = Path(self.default['auth_dir']) / f'workbuddy-{uid}.json'
        data = json.loads(file.read_text('utf-8'))
        data['account']['enterpriseId'] = enterprise
        file.write_text(json.dumps(data), encoding='utf-8')

    async def test_tenant_change_of_target_or_backup_invalidates_balance(self):
        self.account('a', 1)
        self.account('b', 350)
        for uid in ('a', 'b'):
            self.set_enterprise('a', '')
            self.set_enterprise('b', '')

            def changed(auth, **kwargs):
                if auth['uid'] == 'b':
                    self.set_enterprise(uid, 'new-enterprise')
                return self.credits(auth, **kwargs)

            credits.get_credits.side_effect = changed
            self.assertEqual((await self.run_once())['last_round']['reason'], 'changed')
            self.assertFalse(self.writes)

    async def test_tenant_mismatch_prevents_enable_until_original_restored(self):
        a = self.account('a', 1)
        self.account('b', 350)
        self.set_enterprise('a', 'old')
        await self.run_once()
        self.set_enterprise('a', 'new')
        self.save(enabled=False)
        self.assertEqual((await self.run_once(restore=True))['managed'], 1)
        self.assertTrue(a['manual_disabled'])
        self.set_enterprise('a', 'old')
        await self.run_once(restore=True)
        self.assertFalse(a['manual_disabled'])

    async def test_incomplete_cooling_risk_and_manual_status_fail_closed(self):
        a = self.account('a', 1)
        b = self.account('b', 350, cool_remaining_sec=100)
        del b['cooling']
        self.assertEqual((await self.run_once())['last_round']['reason'], 'ambiguous')
        b['cooling'] = False
        await self.run_once()
        b.update(cool_remaining_sec=0, refresh_risk={'needs_review': True})
        await self.run_once()
        b['refresh_risk'] = {'paused': True}
        await self.run_once()
        self.assertFalse(self.writes)
        b['refresh_risk'] = None
        await self.run_once()
        self.assertTrue(a['manual_disabled'])
        self.save(enabled=False)
        reason = a.pop('manual_reason')
        for missing in (None, 42, ''):
            if missing is not None:
                a['manual_reason'] = missing
            result = await self.run_once(restore=True)
            self.assertEqual(result['managed'], 1)
            self.assertTrue(a['manual_disabled'])
        a['manual_reason'] = reason
        await self.run_once(restore=True)
        self.assertFalse(a['manual_disabled'])

    async def test_real_billing_parser_rejects_unverified_totals_for_automatic_decisions(self):
        responses = [
            {'Accounts': [{}]}, {'Accounts': [None]}, {'Accounts': [{'CapacityRemain': None}]},
            {'Accounts': [{'CapacityRemain': '20'}]}, {'Accounts': [{'CycleCapacitySize': 500}]},
            {'Accounts': [{'CapacityRemain': 12}, {'CapacityRemain': True}]},
            {'Accounts': [{'CapacityRemain': float('nan')}]},
            {'Accounts': [{'CapacityRemain': 0, 'CycleCapacitySize': '120'}]},
            {'credit': 50}, {'limitNum': 500}, {'limitNum': 500, 'credit': None},
        ]
        bills = {}
        self.save(slots=20)
        for i, payload in enumerate(responses):
            uid = str(i)
            self.account(uid, 0)
            bills[uid] = payload
            if 'Accounts' not in payload:
                self.set_enterprise(uid, 'enterprise')
        for uid, payload in (
                ('free', {'Accounts': [{'CapacityRemain': 0}]}),
                ('healthy', {'Accounts': [{'CapacityUnit': 'point'}, {'CapacityRemain': 240}]}),
                ('cycle', {'Accounts': [{'CycleCapacitySize': 300, 'CycleCapacityRemain': 120}]}),
                ('business', {'limitNum': 400, 'credit': 0})):
            self.account(uid, 0)
            bills[uid] = payload
        self.set_enterprise('business', 'enterprise')
        client = mock.MagicMock()
        client.__aenter__.return_value = client
        self.patch(tencent, '_account_http_client', lambda auth: client)

        async def parse(auth, **kwargs):
            # 严格校验需要原始回执，保留上方故意构造的非法 NaN 报文。
            body = json.dumps({'code': 0, 'data': bills[auth['uid']]}).encode()
            resp = httpx.Response(200, content=body)
            client.post = mock.AsyncMock(return_value=resp)
            ok, amount, message, expiries = await tencent.fetch_credits(auth)
            return ok, amount, message, False, None, expiries

        credits.get_credits.side_effect = parse
        result = await self.run_once()
        self.assertEqual(result['last_round']['unknown'], len(responses))
        self.assertEqual([w[:2] for w in self.writes], [('free', True)])
        # 普通展示也不能将未知套餐当成明确的零余额。
        ok, amount, *_ = await parse({'uid': '0', 'access_token': 'fake-token', 'realm': 'cn'})
        self.assertFalse(ok)
        self.assertIsNone(amount)

    async def test_explicit_rejection_drops_only_new_intent_while_ambiguous_errors_keep_it(self):
        self.account('a', 0)
        self.account('b', 350)
        client = mock.MagicMock()
        client.__aenter__.return_value = client
        self.patch(config, 'http_client', lambda *a, **kw: client)
        wb2api.set_manual_disabled.side_effect = self.admin_write
        for code in (400, 401, 403, 405, 422, 429):
            client.post = mock.AsyncMock(return_value=httpx.Response(code))
            result = await self.run_once()
            self.assertEqual(result['last_round']['failed'], 1)
            self.assertEqual(result['pending'], 0)
        client.post = mock.AsyncMock(return_value=httpx.Response(504))
        result = await self.run_once()
        self.assertEqual(result['pending'], 1)
        await self.run_once()
        self.assertEqual(client.post.await_count, 1)
