"""Flow-class egress routing, sticky binding, health/failover, limits (stdlib only).

These tests intentionally do not import FastAPI/httpx: they exercise pure routing
logic in `server.services.egress` and `server.config`, using temporary SQLite
settings and small fakes for the HTTP client. Integration suites that need the
full dependency stack are listed in the final report as not runnable offline.
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import config, db
from server.services import egress


class _EgressBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = self.root / 'config.json'
        self.cfg.write_text(json.dumps({'proxies': {
            'px-a': {'url': 'socks5://u:p@a.example:1080', 'weight': 100},
            'px-b': {'url': 'socks5://u:p@b.example:1080', 'weight': 100},
            'px-c': {'url': 'http://c.example:8080', 'weight': 100},
        }}), encoding='utf-8')
        for name, value in (('UPSTREAM_CONFIG', self.cfg), ('HTTP_PROXY', ''),
                            ('DEFAULT_ACCOUNT_PROXY', '')):
            p = mock.patch.object(config, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(config, 'DB_PATH', self.root / 'm.db')
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self._close_db)
        db._conn = None
        db.connect()
        for key in ('proxy_pool', 'proxy_routing', 'proxy_sticky', 'http_proxy',
                    'global_proxy_enabled'):
            db.set_setting(key, None if key in ('proxy_pool', 'proxy_routing') else {})
        db.set_setting('proxy_pool', {})
        egress.reset_runtime_state()

    def _close_db(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None

    def _pool(self, **over) -> None:
        db.set_setting('proxy_pool', {'enabled': True, 'strategy': 'priority',
                                      'interval_seconds': 300, **over})
        config._RECENT_CALLS.clear()
        config._ROUND_ROBIN['cursor'] = 0

    def _routing(self, **over) -> None:
        db.set_setting('proxy_routing', over)


class TrafficClassRoutingTest(_EgressBase):
    def test_inherit_defaults_keep_legacy_resolution(self) -> None:
        self._pool()
        decision = egress.select_route({'uid': 'u1'}, 'account')
        self.assertEqual(decision.source, 'pool')
        self.assertEqual(decision.route, 'px-a')

    def test_inference_direct_and_account_proxy_are_independent(self) -> None:
        self._pool()
        self._routing(inference_mode='direct', account_mode='proxy')
        inf = egress.select_route({'uid': 'u1'}, 'inference')
        acc = egress.select_route({'uid': 'u1'}, 'account')
        self.assertEqual((inf.route, inf.proxy), ('direct', ''))
        self.assertEqual(acc.route, 'px-a')

    def test_inference_proxy_and_account_direct_are_independent(self) -> None:
        self._pool()
        self._routing(inference_mode='proxy', account_mode='direct')
        inf = egress.select_route({'uid': 'u1'}, 'inference')
        acc = egress.select_route({'uid': 'u1'}, 'account')
        self.assertIn(inf.route, ('px-a', 'px-b', 'px-c'))
        self.assertEqual((acc.route, acc.proxy), ('direct', ''))

    def test_proxy_mode_without_routes_raises(self) -> None:
        self._routing(inference_mode='proxy')
        with self.assertRaises(ValueError):
            egress.select_route({'uid': 'u1'}, 'inference')

    def test_hops_for_default_upstream_can_be_separated(self) -> None:
        self._pool()
        self._routing(inference_mode='direct', account_mode='inherit')
        self.assertEqual(egress.hop_decision('inference').proxy, '')
        self.assertIsNone(egress.hop_decision('account'))

    def test_config_rejects_invalid_modes_and_clamps_limits(self) -> None:
        db.set_setting('proxy_routing', {
            'inference_mode': 'bogus', 'account_mode': 'PROXY',
            'exit_concurrency': -5, 'exit_rate_per_min': 1_000_000_000,
            'max_accounts_per_exit': 0, 'failure_threshold': 0})
        cfg = config.proxy_routing_config()
        self.assertEqual(cfg['inference_mode'], 'inherit')
        self.assertEqual(cfg['account_mode'], 'proxy')
        self.assertEqual(cfg['exit_concurrency'], 0)
        self.assertEqual(cfg['exit_rate_per_min'], 1_000_000)
        self.assertEqual(cfg['max_accounts_per_exit'], 1)
        self.assertEqual(cfg['failure_threshold'], 1)


class StickyHashTest(_EgressBase):
    def test_hash_mode_binds_same_account_to_same_route(self) -> None:
        self._pool(strategy='round_robin', interval_seconds=0)
        self._routing(sticky_mode='hash')
        first = config.resolve_account_proxy({'uid': 'uid-1'})
        self.assertEqual(first, config.resolve_account_proxy({'uid': 'uid-1'}))
        seen = {config.resolve_account_proxy({'uid': f'uid-{i}'}) for i in range(1, 30)}
        self.assertEqual(len(seen), 3, 'hash 模式应稳定覆盖多条线路')

    def test_window_sticky_unchanged_and_off_switches(self) -> None:
        self._pool(strategy='round_robin', interval_seconds=300)
        first = config.resolve_account_proxy({'uid': 'uid-1'})
        self.assertEqual(config.resolve_account_proxy({'uid': 'uid-1'}), first)
        self._routing(sticky_mode='off')
        seen = [config.resolve_account_proxy({'uid': 'uid-1'}) for _ in range(3)]
        self.assertEqual(len(set(seen)), 3, 'off 模式应按池策略每次重挑')


class HealthFailoverTest(_EgressBase):
    def test_failed_route_cools_and_account_fails_closed(self) -> None:
        self._pool(strategy='priority')
        self._routing(failure_threshold=1, failure_cooldown_seconds=60,
                      account_failover='fail_closed')
        egress.note_failure('px-a', 'ConnectError')
        self.assertTrue(egress.is_cooling('px-a'))
        # Pool now picks px-b (healthy) under fail_closed: no silent direct.
        decision = egress.select_route({'uid': 'u1'}, 'account')
        self.assertEqual(decision.route, 'px-b')
        self.assertNotEqual(decision.proxy, '')

    def test_all_routes_cooling_fail_closed_raises(self) -> None:
        self._pool(strategy='priority')
        self._routing(failure_threshold=1, failure_cooldown_seconds=60)
        for name in ('px-a', 'px-b', 'px-c'):
            egress.note_failure(name)
        with self.assertRaises(egress.EgressError):
            egress.select_route({'uid': 'u1'}, 'account')

    def test_failover_pool_switches_when_all_cooling(self) -> None:
        self._pool(strategy='priority')
        self._routing(failure_threshold=1, failure_cooldown_seconds=60,
                      account_failover='pool')
        for name in ('px-a', 'px-b', 'px-c'):
            egress.note_failure(name)
        with self.assertRaises(egress.EgressError):
            egress.select_route({'uid': 'u1'}, 'account')

    def test_failover_direct_explicitly_allows_direct(self) -> None:
        self._pool(strategy='priority')
        self._routing(failure_threshold=1, failure_cooldown_seconds=60,
                      account_failover='direct')
        for name in ('px-a', 'px-b', 'px-c'):
            egress.note_failure(name)
        decision = egress.select_route({'uid': 'u1'}, 'account')
        self.assertEqual((decision.route, decision.proxy), ('direct', ''))

    def test_success_resets_cooldown_window(self) -> None:
        self._pool()
        self._routing(failure_threshold=1, failure_cooldown_seconds=60)
        egress.note_failure('px-a')
        self.assertTrue(egress.is_cooling('px-a'))
        egress.note_success('px-a', 123)
        self.assertFalse(egress.is_cooling('px-a'))
        self.assertEqual(egress.health_snapshot()['px-a']['latency_ms'], 123)

    def test_bound_route_cooling_uses_failover_policy_not_silent_switch(self) -> None:
        self._pool()
        self._routing(failure_threshold=1, failure_cooldown_seconds=60,
                      account_failover='direct')
        egress.note_failure('px-a')
        # Inherit mode picks pool; account failover=direct only applies when
        # no healthy pool candidate remains.
        decision = egress.select_route({'uid': 'u1', 'proxy': 'px-a'}, 'account')
        self.assertEqual(decision.route, 'direct')


class LimitAndCapacityTest(_EgressBase):
    def test_exit_concurrency_caps_and_releases(self) -> None:
        self._routing(exit_concurrency=1, account_concurrency=1)
        active = 0
        peak = 0

        async def go():
            nonlocal active, peak
            async def one():
                nonlocal active, peak
                async with egress.limiter.guard(route='px-a', account_id='u1'):
                    active += 1
                    peak = max(peak, active)
                    await asyncio.sleep(0.01)
                    active -= 1
            await asyncio.gather(one(), one(), one())

        asyncio.run(go())
        self.assertEqual(peak, 1)

    def test_rate_limit_spaces_requests_per_minute(self) -> None:
        self._routing(exit_rate_per_min=2)

        async def go():
            starts = []
            async def one():
                async with egress.limiter.guard(route='px-a', account_id='u1'):
                    starts.append(asyncio.get_running_loop().time())
            await asyncio.gather(one(), one())
            # 第三次在同一分钟窗口内必须排队等待，而不是立即放行。
            third = asyncio.create_task(one())
            await asyncio.sleep(0.05)
            blocked = not third.done()
            third.cancel()
            try:
                await third
            except asyncio.CancelledError:
                pass
            return starts, blocked

        starts, blocked = asyncio.run(go())
        self.assertEqual(len(starts), 2)
        self.assertTrue(blocked, '超过每分钟速率上限的请求必须被阻塞排队')

    def test_capacity_warns_single_exit_and_direct_many_accounts(self) -> None:
        report = egress.capacity_report(100, 1, inference_mode='direct',
                                        account_mode='proxy')
        self.assertFalse(report['ok'])
        self.assertGreaterEqual(report['recommended_exits'], 34)
        joined = ' '.join(report['warnings'])
        self.assertIn('单 IP', joined)
        self.assertIn('direct', joined)

    def test_capacity_ok_when_enough_exits(self) -> None:
        report = egress.capacity_report(10, 5, inference_mode='proxy',
                                        account_mode='proxy')
        self.assertTrue(report['ok'], report)

    def test_warn_capacity_deduplicates_identical_report(self) -> None:
        report = egress.capacity_report(100, 1, inference_mode='direct')
        self.assertTrue(egress.warn_capacity(report))
        self.assertFalse(egress.warn_capacity(report))


class BoundClientFailoverTest(_EgressBase):
    class _Resp:
        status_code = 200
        headers = {}
        def __init__(self): self.closed = False
        async def aclose(self): self.closed = True
        async def aread(self): return b'{}'
        async def aiter_bytes(self):
            yield b'data: {"choices":[]}\n'

    class _Client:
        def __init__(self, fail=False):
            self.fail = fail
            self.calls = 0
            self.closed = False
        async def post(self, *a, **kw):
            self.calls += 1
            if self.fail:
                raise ConnectionError('proxy down')
            return BoundClientFailoverTest._Resp()
        async def aclose(self): self.closed = True

    def test_transport_failure_fail_closed_raises_explicit_error(self) -> None:
        self._pool(strategy='priority')
        self._routing(failure_threshold=1, failure_cooldown_seconds=60,
                      account_failover='fail_closed')
        bad = self._Client(fail=True)
        decision = egress.select_route({'uid': 'u1'}, 'account')
        bound = egress.BoundClient(bad, decision, uid='u1', timeout=1, connect=1)
        with self.assertRaises(egress.EgressError) as ctx:
            asyncio.run(bound.post('http://x'))
        self.assertIn('fail-closed', str(ctx.exception))
        self.assertTrue(egress.is_cooling(decision.route))

    def test_transport_failure_failover_direct_retries_on_direct(self) -> None:
        self._pool(strategy='priority')
        self._routing(failure_threshold=1, failure_cooldown_seconds=60,
                      account_failover='direct')
        bad = self._Client(fail=True)
        decision = RouteDecision = egress.select_route({'uid': 'u1'}, 'account')
        # Force the bound route + explicit failover policy for this call.
        decision = egress.RouteDecision(
            'socks5://u:p@a.example:1080', 'px-a', 'bound', 'account', 'direct',
            explicit=True)
        bound = egress.BoundClient(bad, decision, auth={'uid': 'u1'}, uid='u1',
                                   timeout=1, connect=1)
        good = self._Client()
        with mock.patch.object(config, 'http_client', return_value=good) as make:
            resp = asyncio.run(bound.post('http://x'))
        self.assertEqual(make.call_args.kwargs['proxy'], '')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(bound.egress_route, 'direct')
        self.assertEqual(bad.calls, 1)
        self.assertEqual(good.calls, 1)

    def test_non_transport_error_not_counted_as_route_failure(self) -> None:
        self._pool(strategy='priority')
        self._routing(failure_threshold=1, failure_cooldown_seconds=60,
                      account_failover='fail_closed')
        class _Boom:
            async def post(self, *a, **kw):
                raise ValueError('bad body')
        decision = egress.select_route({'uid': 'u1'}, 'account')
        bound = egress.BoundClient(_Boom(), decision, uid='u1')
        with self.assertRaises(ValueError):
            asyncio.run(bound.post('http://x'))
        self.assertFalse(egress.is_cooling(decision.route))


class EnvRoutingConfigTest(_EgressBase):
    def test_env_defaults_apply_when_db_unset(self) -> None:
        db.set_setting('proxy_routing', {})
        with mock.patch.dict('os.environ', {
                'WB_ROUTING_INFERENCE_MODE': 'direct',
                'WB_ROUTING_ACCOUNT_MODE': 'proxy',
                'WB_ROUTING_ACCOUNT_FAILOVER': 'pool',
                'WB_ROUTING_EXIT_CONCURRENCY': '7',
                'WB_ROUTING_MAX_ACCOUNTS_PER_EXIT': '5'}):
            cfg = config.proxy_routing_config()
        self.assertEqual(cfg['inference_mode'], 'direct')
        self.assertEqual(cfg['account_mode'], 'proxy')
        self.assertEqual(cfg['account_failover'], 'pool')
        self.assertEqual(cfg['exit_concurrency'], 7)
        self.assertEqual(cfg['max_accounts_per_exit'], 5)

    def test_panel_setting_overrides_env(self) -> None:
        self._pool()
        db.set_setting('proxy_routing', {'inference_mode': 'proxy'})
        with mock.patch.dict('os.environ', {'WB_ROUTING_INFERENCE_MODE': 'direct'}):
            self.assertEqual(config.proxy_routing_config()['inference_mode'], 'proxy')
            self.assertEqual(egress.select_route({'uid': 'u1'}, 'inference').route,
                             'px-a')

    def test_proxy_mode_rejects_bound_direct_route(self) -> None:
        self._routing(inference_mode='proxy')
        with self.assertRaises(ValueError):
            egress.select_route({'uid': 'u1', 'proxy': '__direct__'}, 'inference')

    def test_legacy_sentinel_like_route_names_remain_usable(self) -> None:
        # Old deployments may already have a route literally named "direct"/"global";
        # they must not become disabled, and their labels must not collide internally.
        self.assertNotIn('direct', config.RESERVED_PROXY_ROUTES)
        self.assertNotIn('global', config.RESERVED_PROXY_ROUTES)
        self.cfg.write_text(json.dumps({'proxies': {
            'direct': 'socks5://u:p@d.example:1080',
            'global': 'http://g.example:8080'}}))
        self._pool(strategy='priority')
        self.assertEqual(config.proxy_route_enabled()['direct'], True)
        self.assertEqual(egress._route_label('direct'), 'route:direct')
        d = egress.select_route({'uid': 'u1'}, 'account')
        self.assertEqual(d.route, 'route:direct')
        self.assertEqual(d.proxy, 'socks5://u:p@d.example:1080')


class HistoricalCallShapeTest(_EgressBase):
    """默认 inherit + 无代理时，传给 config.http_client 的参数必须与旧实现一字不差。"""

    def test_unbound_account_client_call_shape(self) -> None:
        with mock.patch.object(config, 'http_client') as hc:
            egress.open_client({}, 'account', timeout=15, connect=5)
            hc.assert_called_once_with(15, connect=5)

    def test_bound_account_client_call_shape(self) -> None:
        self._pool()
        with mock.patch.object(config, 'http_client') as hc:
            egress.open_client({'proxy': 'px-b'}, 'account', timeout=15, connect=5)
            self.assertEqual(hc.call_args.kwargs['proxy'],
                             'socks5://u:p@b.example:1080')

    def test_inference_direct_passes_empty_proxy(self) -> None:
        self._routing(inference_mode='direct')
        with mock.patch.object(config, 'http_client') as hc:
            egress.open_client({'proxy': 'px-a'}, 'inference', timeout=30, connect=5)
            self.assertEqual(hc.call_args.kwargs['proxy'], '')


class LimiterContextTest(_EgressBase):
    def test_async_with_bound_client_does_not_deadlock_account_limit(self) -> None:
        self._routing(exit_concurrency=1, account_concurrency=1)
        decision = egress.select_route({'uid': 'u1'}, 'account')
        bound = egress.BoundClient(BoundClientFailoverTest._Client(), decision, uid='u1')

        async def go():
            async with bound as client:
                resp = await client.post('http://x')
                await resp.aclose()
        asyncio.run(go())

    def test_guard_releases_on_cancellation(self) -> None:
        self._routing(account_concurrency=1)

        async def go():
            holder_entered = asyncio.Event()

            async def holder():
                async with egress.limiter.guard(route='px-a', account_id='u1'):
                    holder_entered.set()
                    await asyncio.sleep(10)

            async def waiter():
                async with egress.limiter.guard(route='px-a', account_id='u1'):
                    pass

            holder_task = asyncio.create_task(holder())
            await asyncio.wait_for(holder_entered.wait(), timeout=1)
            waiting = asyncio.create_task(waiter())
            await asyncio.sleep(0.05)
            self.assertFalse(waiting.done(), '同账号第二并发应等待名额')
            waiting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiting
            # 等待者被取消后名额仍由 holder 持有。
            probe = asyncio.create_task(waiter())
            await asyncio.sleep(0.05)
            self.assertFalse(probe.done(), 'holder 持有名额期间第三方不得越权进入')
            probe.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await probe
            # 取消持有者（async with 内）必须释放名额供后续请求使用。
            holder_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await holder_task
            state = await asyncio.wait_for(
                egress.limiter.acquire(route='px-a', account_id='u1'), timeout=1)
            egress.limiter.release(state)

        asyncio.run(go())

    def test_stream_releases_only_after_close(self) -> None:
        self._pool(strategy='priority')
        self._routing(exit_concurrency=1)
        class _Stream:
            status_code = 200
            async def aiter_bytes(self):
                yield b'x'
            async def aclose(self):
                pass
        class _C:
            async def post(self, *a, **kw):
                return _Stream()
            async def send(self, req, stream=False):
                return _Stream()
            async def aclose(self):
                pass
        decision = egress.select_route({'uid': 'u1'}, 'account')
        self.assertNotEqual(decision.route, 'direct')
        bound = egress.BoundClient(_C(), decision, uid='u1')

        async def go():
            resp = await bound.send(object(), stream=True)
            # While stream is open, the exit slot must still be held: a second
            # acquire on the same route must NOT complete immediately.
            blocked = asyncio.create_task(
                egress.limiter.acquire(route=decision.route, account_id='u2'))
            await asyncio.sleep(0.05)
            self.assertFalse(blocked.done(), '流式响应未关闭就释放了出口并发名额')
            await resp.aclose()
            second = await asyncio.wait_for(blocked, timeout=1)
            egress.limiter.release(second)
        asyncio.run(go())


class MigrationTest(unittest.TestCase):
    def test_new_request_log_columns_migrate_idempotently(self) -> None:
        import sqlite3
        from server import config, db
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        path = root / 'old.db'
        conn = sqlite3.connect(path)
        conn.executescript(
            'CREATE TABLE request_logs ('
            ' id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, key_id INTEGER,'
            ' ip TEXT, model TEXT, mapped_model TEXT, status INTEGER DEFAULT 0,'
            ' prompt_tokens INTEGER DEFAULT 0, completion_tokens INTEGER DEFAULT 0,'
            ' latency_ms INTEGER DEFAULT 0, ua TEXT, error TEXT, stream INTEGER DEFAULT 0);')
        conn.execute('INSERT INTO request_logs(ts, latency_ms) VALUES(1, 1234)')
        conn.commit(); conn.close()
        with mock.patch.object(config, 'DB_PATH', path):
            db._conn = None
            db.connect()
            db.connect()
            cols = [r['name'] for r in db.query('PRAGMA table_info(request_logs)')]
            self.assertEqual(cols.count('first_byte_ms'), 1)
            self.assertEqual(cols.count('egress_route'), 1)
            row = db.query_one('SELECT first_byte_ms, egress_route FROM request_logs WHERE ts=1')
            self.assertIsNone(row['first_byte_ms'])
            self.assertIsNone(row['egress_route'])
            db.add_request_log(ts=2, model='m', status=200, first_byte_ms=12,
                               egress_route='px-a')
            row2 = db.query_one('SELECT first_byte_ms, egress_route FROM request_logs WHERE ts=2')
            self.assertEqual(row2['first_byte_ms'], 12)
            self.assertEqual(row2['egress_route'], 'px-a')
            if db._conn is not None:
                db._conn.close()
            db._conn = None


class CredentialSafetyTest(unittest.TestCase):
    def test_runtime_health_error_redacts_credentials(self) -> None:
        egress.reset_runtime_state()
        egress.note_failure('px-a', 'ConnectError: socks5://user:secret@proxy.example:1080 failed')
        err = egress.health_snapshot()['px-a']['last_error']
        self.assertNotIn('secret', err)
        self.assertIn('***@', err)


class ConfigCompatTest(_EgressBase):
    def test_old_users_without_new_settings_see_old_behavior(self) -> None:
        # No proxy_routing setting, no WB_ROUTING_* env, no pool => direct.
        self._routing()
        old = config.proxy_routing_config()
        self.assertEqual(old, config.DEFAULT_ROUTING)
        # Old resolution path: bound route wins; disabled raises same wording.
        self._account = {'proxy': 'px-a'}
        self.assertEqual(config.resolve_account_proxy(self._account), 'socks5://u:p@a.example:1080')
        self.assertEqual(config.resolve_account_proxy({'proxy': '__direct__'}), '')

    def test_health_threshold_custom(self) -> None:
        egress.reset_runtime_state()
        self._routing(failure_threshold=2, failure_cooldown_seconds=1)
        self.assertFalse(egress.note_failure('px-a'))
        self.assertFalse(egress.is_cooling('px-a'))
        self.assertTrue(egress.note_failure('px-a'))
        self.assertTrue(egress.is_cooling('px-a'))

    def test_capacity_direct_warning_with_zero_exits(self) -> None:
        report = egress.capacity_report(100, 0, inference_mode='direct',
                                        account_mode='direct')
        self.assertFalse(report['ok'])
        self.assertTrue(any('单 IP' in w for w in report['warnings']))


class ReviewerFixTest(_EgressBase):
    def test_bound_direct_is_treated_as_direct_not_proxy_route(self) -> None:
        self._pool()
        self._routing(account_mode='proxy', account_failover='fail_closed')
        with self.assertRaises(ValueError):
            egress.select_route({'uid': 'u1', 'proxy': '__direct__'}, 'account')
        # inherit + bound direct is direct label and does not cool/limit as proxy
        self._routing(account_mode='inherit')
        d = egress.select_route({'uid': 'u1', 'proxy': '__direct__'}, 'account')
        self.assertEqual((d.route, d.proxy, d.explicit), ('direct', '', True))
        egress.note_failure(d.route)
        self.assertFalse(egress.is_cooling('direct'))

    def test_pool_failover_requires_enabled_pool(self) -> None:
        # pool disabled + account_failover=pool: no failover route should be picked.
        self._routing(account_failover='pool', failure_threshold=1,
                      failure_cooldown_seconds=60)
        egress.note_failure('px-a')
        # resolve bound px-a -> cooling -> failover pool disabled -> EgressError
        with self.assertRaises(egress.EgressError):
            egress.select_route({'uid': 'u1', 'proxy': 'px-a'}, 'account')

    def test_stream_call_goes_through_bound_client(self) -> None:
        self._pool()
        class _StreamCtx:
            async def __aenter__(self):
                class R:
                    status_code = 200
                    async def aclose(self): pass
                return R()
            async def __aexit__(self, *a): return False
        class _C:
            def stream(self, *a, **kw):
                return _StreamCtx()
            async def aclose(self): pass
        d = egress.select_route({'uid': 'u1'}, 'account')
        bound = egress.BoundClient(_C(), d, uid='u1')
        async def go():
            async with bound.stream('GET', 'http://x') as r:
                self.assertEqual(r.status_code, 200)
        asyncio.run(go())

    def test_client_pool_keys_include_loop(self) -> None:
        # Simulate an installed httpx so http_client can run without the real dep.
        import asyncio as _a
        import sys, types
        from unittest import mock
        class _Timeout:
            def __init__(self, timeout, connect=None):
                self.connect = connect
                self.read = timeout
                self.write = timeout
                self.pool = timeout
        fake = types.ModuleType('httpx')
        fake.Timeout = _Timeout
        fake.Limits = lambda **kw: kw
        fake.AsyncClient = lambda **kw: None
        class Fake:
            is_closed = False
            async def aclose(self): self.is_closed = True
        async def get_key():
            with mock.patch.dict(sys.modules, {'httpx': fake}), \
                    mock.patch.object(config, '_build_client', return_value=Fake()):
                c = config.http_client(1, connect=1)
                keys = list(config._CLIENTS)
                await c.aclose()
                return keys
        keys = _a.run(get_key())
        self.assertTrue(keys and isinstance(keys[0][-1], int))
        config._CLIENTS.clear(); config._CLIENT_ACTIVE.clear()


class CancellationAndFailoverLimitTest(_EgressBase):
    def test_cancellation_releases_owned_slot(self) -> None:
        self._pool(strategy='priority')
        self._routing(exit_concurrency=1, account_mode='inherit')
        class _Slow:
            async def post(self, *a, **kw):
                await asyncio.sleep(10)
            async def aclose(self): pass
        d = egress.select_route({'uid': 'u1'}, 'account')
        self.assertNotEqual(d.route, 'direct', '必须走真实非直连出口才能验证名额')
        bound = egress.BoundClient(_Slow(), d, uid='u1')
        async def go():
            task = asyncio.create_task(bound.post('http://x'))
            await asyncio.sleep(0.01)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            # 原出口名额必须已释放，下一请求才能立刻进入。
            st = await asyncio.wait_for(
                egress.limiter.acquire(route=d.route, account_id='u2'), timeout=0.5)
            egress.limiter.release(st)
        asyncio.run(go())

    def test_failover_acquires_alternate_route_slot(self) -> None:
        self._pool(strategy='priority')
        self._routing(exit_concurrency=1, account_failover='direct',
                      failure_threshold=1, failure_cooldown_seconds=60)
        d = egress.RouteDecision('socks5://u:p@a:1080', 'px-a', 'bound', 'account',
                                 'direct', explicit=True)
        class _Bad:
            async def post(self, *a, **kw): raise ConnectionError('down')
            async def aclose(self): pass
        class _Good:
            async def post(self, *a, **kw):
                return type('R', (), {'status_code': 200, 'aclose': lambda s: asyncio.sleep(0)})()
            async def aclose(self): pass
        bound = egress.BoundClient(_Bad(), d, auth={'uid': 'u1'}, uid='u1')
        with mock.patch.object(config, 'http_client', return_value=_Good()):
            resp = asyncio.run(bound.post('http://x'))
        self.assertEqual(bound.egress_route, 'direct')
        # 原 px-a 出口名额必须已释放（不能因失败切换泄漏）。
        async def check():
            st = await asyncio.wait_for(
                egress.limiter.acquire(route='px-a', account_id='u2'), timeout=0.5)
            egress.limiter.release(st)
        asyncio.run(check())


class ReviewerRound2Test(_EgressBase):
    def test_bound_enter_adopts_inner_context_object(self) -> None:
        class _Inner:
            async def get(self, *a, **kw):
                class R: status_code = 200
                return R()
        class _Ctx:
            async def __aenter__(self): return _Inner()
            async def __aexit__(self, *a): return False
        d = egress.select_route({'uid': 'u1'}, 'account')
        bound = egress.BoundClient(_Ctx(), d, uid='u1')
        async def go():
            async with bound as client:
                r = await client.get('http://x')
                self.assertEqual(r.status_code, 200)
        asyncio.run(go())

    def test_hop_proxy_mode_internal_target_is_direct(self) -> None:
        self._routing(inference_mode='proxy')
        d = egress.hop_decision('inference', upstream={'base_url': 'http://127.0.0.1:7863'})
        self.assertEqual((d.route, d.proxy), ('direct', ''))

    def test_hop_proxy_mode_uses_pool_for_public_target(self) -> None:
        self._pool()
        self._routing(inference_mode='proxy')
        d = egress.hop_decision('inference', upstream={'base_url': 'https://public.example'})
        self.assertIn(d.route, ('px-a', 'px-b', 'px-c'))

    def test_proxy_mode_skips_cooling_pool_route(self) -> None:
        self._pool(strategy='priority')
        self._routing(inference_mode='proxy', failure_threshold=1,
                      failure_cooldown_seconds=60, inference_failover='fail_closed')
        egress.note_failure('px-a')
        d = egress.select_route({'uid': 'u1'}, 'inference')
        self.assertEqual(d.route, 'px-b')

    def test_stream_midbody_failure_marks_route_unhealthy(self) -> None:
        self._pool()
        self._routing(failure_threshold=1, failure_cooldown_seconds=60,
                      account_mode='inherit')
        class _BrokenStream:
            status_code = 200
            async def aiter_bytes(self):
                yield b'chunk'
                raise ConnectionError('tunnel reset')
            async def aclose(self): pass
        class _C:
            async def send(self, req, stream=False): return _BrokenStream()
            async def aclose(self): pass
        d = egress.select_route({'uid': 'u1'}, 'account')
        bound = egress.BoundClient(_C(), d, uid='u1')
        async def go():
            resp = await bound.send(object(), stream=True)
            try:
                async for _ in resp.aiter_bytes():
                    pass
            except ConnectionError:
                pass
        asyncio.run(go())
        self.assertTrue(egress.is_cooling(d.route))

    def test_one_off_transport_error_preserves_original_type(self) -> None:
        self._routing(failure_threshold=3, failure_cooldown_seconds=60,
                      account_failover='fail_closed')
        class _C:
            async def post(self, *a, **kw): raise ConnectionError('blip')
            async def aclose(self): pass
        d = egress.select_route({'uid': 'u1'}, 'account')
        bound = egress.BoundClient(_C(), d, uid='u1')
        with self.assertRaises(ConnectionError):
            asyncio.run(bound.post('http://x'))
        self.assertFalse(egress.is_cooling(d.route))

    def test_borrowed_context_exit_uses_owner_not_adopted_client(self) -> None:
        class _Owner:
            def __init__(self): self.exited = False
            async def __aenter__(self): return _Owner._Inner()
            async def __aexit__(self, *a):
                self.exited = True
                return False
            class _Inner:
                async def get(self, *a, **kw):
                    class R: status_code = 200
                    return R()
        owner = _Owner()
        d = egress.select_route({'uid': 'u1'}, 'account')
        bound = egress.BoundClient(owner, d, uid='u1')
        async def go():
            async with bound as client:
                r = await client.get('http://x')
                self.assertEqual(r.status_code, 200)
        asyncio.run(go())
        self.assertTrue(owner.exited)


class ReviewerRound3Test(_EgressBase):
    def test_failover_does_not_close_borrowed_shared_client(self) -> None:
        self._pool(strategy='priority')
        self._routing(failure_threshold=1, failure_cooldown_seconds=60,
                      account_failover='direct')
        class _Shared:
            def __init__(self):
                self.closed = False
                self.calls = 0
            async def post(self, *a, **kw):
                self.calls += 1
                raise ConnectionError('proxy down')
            async def aclose(self):
                self.closed = True
        class _Borrowed:
            def __init__(self, target):
                self._target = target
                self.released = 0
            def __getattr__(self, name):
                return getattr(self._target, name)
            async def __aenter__(self):
                return self._target
            async def __aexit__(self, *a):
                self.released += 1
                return False
            async def aclose(self):
                self.released += 1
        shared = _Shared()
        owner = _Borrowed(shared)
        d = egress.RouteDecision('socks5://u:p@a:1080', 'px-a', 'bound', 'account',
                                 'direct', explicit=True)
        bound = egress.BoundClient(owner, d, auth={'uid': 'u1'}, uid='u1')
        class _Good:
            async def post(self, *a, **kw):
                return type('R', (), {'status_code': 200})()
            async def aclose(self):
                pass
        with mock.patch.object(config, 'http_client', return_value=_Good()):
            async def go():
                async with bound as client:
                    resp = await client.post('http://x')
                    self.assertEqual(resp.status_code, 200)
            asyncio.run(go())
        self.assertFalse(shared.closed, 'failover 误关了连接池共享的底层 client')
        self.assertEqual(owner.released, 1, '借用 owner 只能归还一次（避免引用计数多减）')

    def test_legacy_direct_route_cools_and_fails_over(self) -> None:
        self.cfg.write_text(json.dumps({'proxies': {
            'direct': 'socks5://u:p@d.example:1080',
            'px-b': 'socks5://u:p@b.example:1080'}}))
        self._pool(strategy='priority')
        self._routing(failure_threshold=1, failure_cooldown_seconds=60,
                      account_failover='pool')
        d = egress.select_route({'uid': 'u1'}, 'account')
        self.assertEqual(d.route, 'route:direct')
        egress.note_failure(d.route)
        self.assertTrue(egress.is_cooling(d.route))
        d2 = egress.select_route({'uid': 'u1'}, 'account')
        self.assertEqual((d2.route, d2.source), ('px-b', 'pool'))

    def test_failover_pool_retries_on_healthy_alternate(self) -> None:
        self._pool(strategy='priority')
        self._routing(failure_threshold=1, failure_cooldown_seconds=60,
                      account_failover='pool')
        d = egress.RouteDecision('socks5://u:p@a.example:1080', 'px-a', 'bound',
                                 'account', 'pool', explicit=True)
        class _Bad:
            async def post(self, *a, **kw): raise ConnectionError('down')
            async def aclose(self): pass
        class _Good:
            async def post(self, *a, **kw):
                return type('R', (), {'status_code': 200})()
            async def aclose(self): pass
        bound = egress.BoundClient(_Bad(), d, auth={'uid': 'u1'}, uid='u1')
        with mock.patch.object(config, 'http_client', return_value=_Good()):
            resp = asyncio.run(bound.post('http://x'))
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn(bound.egress_route, ('px-a', 'direct'))

    def test_hop_direct_ignores_global_proxy_label(self) -> None:
        self._pool(strategy='priority')
        self._routing(inference_mode='direct')
        db.set_setting('http_proxy', 'http://global.example:8080')
        db.set_setting('global_proxy_enabled', True)
        d = egress.hop_decision('inference', upstream={'base_url': 'https://public.example'})
        self.assertEqual((d.route, d.source), ('direct', 'class-direct'))
        self.assertEqual(d.proxy, '')
        self.assertEqual(egress.hop_route_label({'base_url': 'https://public.example'}),
                         'direct')

    def test_hop_proxy_global_takes_precedence_and_pool_label_logged(self) -> None:
        self._pool(strategy='priority')
        self._routing(inference_mode='proxy')
        db.set_setting('http_proxy', 'http://global.example:8080')
        db.set_setting('global_proxy_enabled', True)
        d = egress.hop_decision('inference', upstream={'base_url': 'https://public.example'})
        self.assertEqual((d.route, d.source), ('global', 'global'))
        self.assertEqual(egress.hop_route_label({'base_url': 'https://public.example'}),
                         'global')
        db.set_setting('http_proxy', {})
        db.set_setting('global_proxy_enabled', False)
        self.assertEqual(egress.hop_route_label({'base_url': 'https://public.example'}),
                         'pool')

    def test_hash_remaps_few_accounts_when_adding_route(self) -> None:
        w = {'a': 100, 'b': 100, 'c': 100}
        before = [egress.weighted_hash_pick(f'u-{i}', ['a', 'b', 'c'], w) for i in range(200)]
        after = [egress.weighted_hash_pick(f'u-{i}', ['a', 'b', 'c', 'd'], {**w, 'd': 100})
                 for i in range(200)]
        moved = sum(x != y for x, y in zip(before, after))
        self.assertLess(moved, 200 * 0.45, '一致性哈希增线不应让大多数账号换出口')
        self.assertEqual(before, [egress.weighted_hash_pick(f'u-{i}', ['a', 'b', 'c'], w)
                                  for i in range(200)])

    def test_is_egress_error_walks_cause_chain(self) -> None:
        inner = egress.EgressError('cooling')
        outer = RuntimeError('login hint')
        outer.__cause__ = inner
        self.assertTrue(egress.is_egress_error(outer))
        self.assertFalse(egress.is_egress_error(ConnectionError('x')))


class ReviewerRound3HopTest(_EgressBase):
    def test_upstream_hop_client_uses_inference_class_for_failover(self) -> None:
        self.cfg.write_text(json.dumps({'proxies': {
            'px-a': {'url': 'socks5://u:p@a.example:1080', 'weight': 100},
            'px-b': {'url': 'socks5://u:p@b.example:1080', 'weight': 100},
        }}), encoding='utf-8')
        self._pool(strategy='priority')
        # 关键反例：account_failover=fail_closed，若 hop 错用 account 类别则不会兜底切换。
        self._routing(inference_mode='proxy', inference_failover='pool',
                      account_mode='direct', account_failover='fail_closed')

        class _Bad:
            async def post(self, *a, **kw): raise ConnectionError('down')
            async def aclose(self): pass

        class _Good:
            async def post(self, *a, **kw):
                return type('R', (), {'status_code': 200})()
            async def aclose(self): pass

        with mock.patch.object(config, 'http_client', side_effect=[_Bad(), _Good()]):
            bound = egress.upstream_hop_client({'base_url': 'https://public.example'},
                                               timeout=5, connect=3, klass='inference')
        self.assertEqual(bound.egress_kind, 'inference')
        self.assertEqual(bound.egress_failover, 'pool')
        with mock.patch.object(config, 'http_client', return_value=_Good()):
            resp = asyncio.run(bound.post('http://upstream.example'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(bound.egress_route, 'px-b')


class TransportLimitsTest(_EgressBase):
    def test_keepalive_env_is_clamped_and_applied(self) -> None:
        import os
        import sys
        import types
        from server import config
        fake = types.ModuleType('httpx')
        class Limits:
            def __init__(self, **kw):
                self.kw = kw
        fake.Limits = Limits
        with mock.patch.dict(sys.modules, {'httpx': fake}), \
                mock.patch.dict(os.environ, {
                    'WB_HTTP_MAX_CONNECTIONS': '200',
                    'WB_HTTP_MAX_KEEPALIVE': '50',
                    'WB_HTTP_KEEPALIVE_SECONDS': '30'}):
            lim = config._transport_limits()
            self.assertEqual(lim.kw['max_connections'], 200)
            self.assertEqual(lim.kw['max_keepalive_connections'], 50)
            self.assertEqual(lim.kw['keepalive_expiry'], 30.0)
        with mock.patch.dict(sys.modules, {'httpx': fake}), \
                mock.patch.dict(os.environ, {
                    'WB_HTTP_MAX_CONNECTIONS': '-5',
                    'WB_HTTP_MAX_KEEPALIVE': '999999',
                    'WB_HTTP_KEEPALIVE_SECONDS': '0'}):
            lim = config._transport_limits()
            self.assertEqual(lim.kw['max_connections'], 1)
            self.assertEqual(lim.kw['max_keepalive_connections'], 1)
            self.assertEqual(lim.kw['keepalive_expiry'], 1.0)

    def test_probe_and_health_errors_redact_credentials(self) -> None:
        self.assertNotIn('secret', egress._safe_error('socks5://u:secret@h:1080'))
        self.assertIn('***@', egress._safe_error('socks5://u:secret@h:1080'))

    def test_capacity_reports_bound_accounts_per_route(self) -> None:
        # bound_counts 存在时逐线路告警（与 /api/proxy-routes 的 shared_warning 同口径）
        report = egress.capacity_report(5, 2,
                                        {'px-a': 4, 'px-b': 1},
                                        inference_mode='proxy', account_mode='proxy')
        self.assertTrue(any('px-a' in w and '4' in w for w in report['warnings']))

    def test_global_proxy_not_tracked_in_route_health(self) -> None:
        self._routing(failure_threshold=1, failure_cooldown_seconds=60)
        egress.note_failure('global', 'ConnectError')
        self.assertFalse(egress.is_cooling('global'))
        egress.note_failure('direct')
        self.assertFalse(egress.is_cooling('direct'))

    def test_legacy_global_route_uses_prefixed_label_and_health(self) -> None:
        self.cfg.write_text(json.dumps({'proxies': {
            'global': 'socks5://u:p@g.example:1080',
            'px-b': 'socks5://u:p@b.example:1080'}}))
        self._pool(strategy='priority')
        self._routing(failure_threshold=1, failure_cooldown_seconds=60,
                      account_failover='pool')
        d = egress.select_route({'uid': 'u1'}, 'account')
        self.assertEqual(d.route, 'route:global')
        egress.note_failure(d.route)
        self.assertTrue(egress.is_cooling('route:global'))
        d2 = egress.select_route({'uid': 'u1'}, 'account')
        self.assertEqual(d2.route, 'px-b')


class RoutePriorityTest(_EgressBase):
    def test_priority_changes_priority_pool_order_without_touching_legacy(self) -> None:
        self.cfg.write_text(json.dumps({'proxies': {
            'px-a': {'url': 'socks5://u:p@a.example:1080', 'weight': 10, 'priority': 0},
            'px-b': {'url': 'socks5://u:p@b.example:1080', 'weight': 500, 'priority': 10},
        }}))
        self._pool(strategy='priority')
        # priority tier (10) beats higher weight in the lower tier (0)
        self.assertEqual(egress.select_route({'uid': 'u1'}, 'account').route, 'px-b')
        # Old configs without priority remain ordered purely by weight.
        self.cfg.write_text(json.dumps({'proxies': {
            'px-a': {'url': 'socks5://u:p@a.example:1080', 'weight': 10},
            'px-b': {'url': 'socks5://u:p@b.example:1080', 'weight': 500},
        }}))
        self.assertEqual(egress.select_route({'uid': 'u1'}, 'account').route, 'px-b')

    def test_priority_fields_parsed_and_invalid_falls_back_to_zero(self) -> None:
        self.cfg.write_text(json.dumps({'proxies': {
            'px-a': {'url': 'socks5://u:p@a.example:1080', 'priority': -20},
            'px-b': {'url': 'socks5://u:p@b.example:1080', 'priority': 'bad'},
            'px-c': {'url': 'socks5://u:p@c.example:1080', 'priority': True},
        }}))
        self.assertEqual(config.proxy_route_priorities(),
                         {'px-a': -20, 'px-b': 0, 'px-c': 0})


class TierPriorityTest(_EgressBase):
    def test_tier_priority_limits_pool_to_highest_available_tier(self) -> None:
        self.cfg.write_text(json.dumps({'proxies': {
            'px-top': {'url': 'socks5://u:p@top.example:1080', 'weight': 1, 'priority': 10},
            'px-low': {'url': 'socks5://u:p@low.example:1080', 'weight': 1000, 'priority': 0},
        }}))
        self._pool(strategy='priority')
        for _ in range(3):
            self.assertEqual(egress.select_route({'uid': 'u1'}, 'account').route, 'px-top')
        # Top tier disabled -> lower tier becomes the active pool candidate.
        self.cfg.write_text(json.dumps({'proxies': {
            'px-top': {'url': 'socks5://u:p@top.example:1080', 'weight': 1,
                       'priority': 10, 'enabled': False},
            'px-low': {'url': 'socks5://u:p@low.example:1080', 'weight': 1000, 'priority': 0},
        }}))
        self.assertEqual(egress.select_route({'uid': 'u1'}, 'account').route, 'px-low')

    def test_top_tier_cooling_falls_to_lower_tier(self) -> None:
        self.cfg.write_text(json.dumps({'proxies': {
            'px-top': {'url': 'socks5://u:p@top.example:1080', 'weight': 1, 'priority': 10},
            'px-low': {'url': 'socks5://u:p@low.example:1080', 'weight': 1000, 'priority': 0},
        }}))
        self._pool(strategy='priority')
        self._routing(failure_threshold=1, failure_cooldown_seconds=60)
        egress.note_failure('px-top')
        self.assertEqual(egress.select_route({'uid': 'u1'}, 'account').route, 'px-low')


if __name__ == '__main__':
    unittest.main()
