import asyncio
import json
from pathlib import Path
import tempfile
import shutil
import sqlite3
import subprocess
import time
import unittest
from unittest import mock

from server import config, db, upstreamsvc
from server.services import accountrisk, tencent, wb2api


class AccountRiskTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node is required for the frontend status test')
    def test_frontend_safety_pause_status(self):
        node = shutil.which('node')
        version = subprocess.check_output([node, '--version'], text=True).strip().lstrip('v')
        if tuple(map(int, version.split('.')[:2])) < (22, 6):
            self.skipTest('Node >= 22.6 is required')
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run([node, '--experimental-strip-types', str(root/'web/lib/account-risk-status.test.mjs')],
                                cwd=root, capture_output=True, text=True, encoding='utf-8', timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.original = config.DB_PATH, config.AUTH_DIR, config.USERS_FILE
        config.DB_PATH = self.root / 'manager.db'
        config.AUTH_DIR = self.root / 'auths'
        config.AUTH_DIR.mkdir()
        config.USERS_FILE = self.root / 'users.json'
        db._conn = None
        db.connect()
        self.now = int(time.time())
        self.uid = 'abcd1234-0000-0000-0000-000000000001'
        self.filename = 'workbuddy-test.json'
        (config.AUTH_DIR / self.filename).write_text(json.dumps({
            'account': {'uid': self.uid, 'nickname': 'risk-test'},
            'auth': {'accessToken': 'at', 'refreshToken': 'rt', 'expiresAt': self.now + 86400,
                     'realm': 'cn', 'domain': 'copilot.tencent.com'},
        }), encoding='utf-8')
        self.pool = {'connected': True, 'accounts': [{'uid': self.uid, 'realm': 'cn', 'disabled': False}]}
        self.status_patch = mock.patch.object(wb2api, 'get_status', new=mock.AsyncMock(side_effect=lambda **kw: self.pool))
        self.status_patch.start()
        accountrisk.initialize()
        accountrisk._clear_warnings_cache()
        db.set_setting('account_risk_enabled_at', self.now)

    def tearDown(self):
        self.status_patch.stop()
        if db._conn:
            db._conn.close()
        db._conn = None
        config.DB_PATH, config.AUTH_DIR, config.USERS_FILE = self.original
        self.temp.cleanup()

    def risk(self, **kwargs):
        return dict({'until':self.now+300, 'last_failure_at':self.now, 'failures':1,
                     'needs_review':False, 'retry_after_sec':300, 'paused':True}, **kwargs)

    def event(self, **kwargs):
        return dict({'ts': self.now, 'uid': self.uid[:8], 'kind': 'keepalive',
                     'message': 'upstream soft_rate (http 429): Too Many Requests'}, **kwargs)

    async def apply_pause(self, uid, wait, **kwargs):
        self.assertEqual(uid, self.uid)
        self.pool['accounts'][0]['refresh_risk'] = self.risk(until=self.now+wait)
        return True, '', 'ok', {'uid':uid, 'refresh_risk':self.pool['accounts'][0]['refresh_risk']}

    def warnings(self, **kwargs):
        """既有用例默认绕过 20 秒缓存，避免测试里外部改动 pool 后读到旧快照。"""
        accountrisk._clear_warnings_cache()
        return asyncio.run(accountrisk.warnings(**kwargs))

    def test_429_pauses_one_account_without_manual_state_or_restart(self):
        with mock.patch.object(wb2api, 'set_refresh_risk', new=mock.AsyncMock(side_effect=self.apply_pause)) as action, \
             mock.patch.object(wb2api, 'set_manual_disabled') as manual, mock.patch.object(wb2api, 'restart_container') as restart:
            asyncio.run(accountrisk.handle_tasks([self.event()]))
            asyncio.run(accountrisk.handle_tasks([self.event()]))
            action.assert_awaited_once()
            manual.assert_not_called(); restart.assert_not_called()
        self.assertTrue(self.warnings()['items'][0]['paused'])

    def test_native_callback_is_not_applied_again_from_logs(self):
        self.pool['accounts'][0]['refresh_risk'] = self.risk()
        with mock.patch.object(wb2api, 'set_refresh_risk', new=mock.AsyncMock()) as action:
            asyncio.run(accountrisk.handle_tasks([self.event()]))
            action.assert_not_awaited()

    def test_expired_native_event_replay_does_not_repause(self):
        self.pool['accounts'][0]['refresh_risk'] = self.risk(until=self.now-1)
        with mock.patch.object(wb2api, 'set_refresh_risk', new=mock.AsyncMock()) as action:
            asyncio.run(accountrisk.handle_tasks([self.event()]))
            action.assert_not_awaited()
        self.assertFalse(asyncio.run(accountrisk.paused(self.uid, config.AUTH_DIR)))

    def test_historical_logs_only_warn(self):
        with mock.patch.object(wb2api, 'set_refresh_risk', new=mock.AsyncMock()) as action:
            asyncio.run(accountrisk.handle_tasks([self.event(ts=self.now-86400)]))
            action.assert_not_awaited()
        self.assertTrue(self.warnings()['items'][0]['historical'])

    def test_model_quota_and_500_only_warn(self):
        with mock.patch.object(wb2api, 'set_refresh_risk', new=mock.AsyncMock()) as action:
            asyncio.run(accountrisk.handle_tasks([self.event(kind='checkin', message='http 429 quota'),
                self.event(kind='travel', message='http 500 grant credits failed')]))
            action.assert_not_awaited()
        self.assertEqual(len(self.warnings()['items']), 2)

    def test_prefix_is_not_risk_state(self):
        self.pool['accounts'][0].update(manual_disabled=True, manual_reason='account-risk: arbitrary operator reason')
        self.assertFalse(asyncio.run(accountrisk.paused(self.uid, config.AUTH_DIR)))
        self.assertEqual(self.warnings()['items'], [])

    def test_cached_pause_expires_during_status_outage(self):
        self.pool['accounts'][0]['refresh_risk'] = self.risk()
        self.assertTrue(asyncio.run(accountrisk.paused(self.uid, config.AUTH_DIR)))
        self.pool = {'connected':False}
        with mock.patch.object(accountrisk.time, 'time', return_value=self.now+301):
            self.assertFalse(asyncio.run(accountrisk.paused(self.uid, config.AUTH_DIR)))

    def test_review_remains_during_outage_until_explicit_clear(self):
        self.pool['accounts'][0]['refresh_risk'] = self.risk(needs_review=True, failures=3, until=self.now-1)
        self.assertTrue(asyncio.run(accountrisk.paused(self.uid, config.AUTH_DIR)))
        self.pool = {'connected':False}
        self.assertTrue(asyncio.run(accountrisk.paused(self.uid, config.AUTH_DIR)))

    def test_acknowledge_does_not_resume_and_history_is_readable(self):
        self.pool['accounts'][0]['refresh_risk'] = self.risk()
        item = self.warnings()['items'][0]
        self.assertTrue(accountrisk.acknowledge(item['id']))
        self.assertTrue(self.warnings()['items'][0]['paused'])
        self.pool['accounts'][0]['refresh_risk']['until'] = self.now-1
        self.assertEqual(self.warnings()['items'], [])
        self.assertEqual(self.warnings(include_acknowledged=True)['items'][0]['id'], item['id'])

    def test_missing_route_warns_without_permanent_file_fallback(self):
        with mock.patch.object(wb2api, 'set_refresh_risk', new=mock.AsyncMock(return_value=(False, '', 'no_route', {}))), \
             mock.patch.object(wb2api, 'set_account_disabled') as rename:
            self.assertFalse(asyncio.run(accountrisk.pause_refresh(self.uid, config.AUTH_DIR)))
            rename.assert_not_called()
        self.assertTrue((config.AUTH_DIR/self.filename).exists())
        self.assertEqual(self.warnings()['items'][0]['action_error'], 'no_route')

    def test_retry_after_boundaries(self):
        import httpx
        for header, body, expected in [('1',{},300),('900',{},900),('999999999',{},21600),('',{'retry_after':1200},1200),('',{'retry_policy':{'retry_after':1800}},1800),('',{},300)]:
            response = httpx.Response(429,headers={'retry-after':header},json=body)
            self.assertEqual(tencent._refresh_retry_after(response),expected)

    def test_direct_failure_same_second_is_not_hidden_by_ack(self):
        with mock.patch.object(accountrisk.time, 'time', return_value=self.now), \
             mock.patch.object(wb2api, 'set_refresh_risk', new=mock.AsyncMock(side_effect=self.apply_pause)) as action:
            asyncio.run(accountrisk.pause_refresh(self.uid,config.AUTH_DIR))
            item=self.warnings()['items'][0]
            accountrisk.acknowledge(item['id'])
            self.pool['accounts'][0]['refresh_risk'] = self.risk(until=0,failures=0)
            asyncio.run(accountrisk.pause_refresh(self.uid,config.AUTH_DIR))
            self.assertEqual(action.await_count,2)
            self.assertFalse(self.warnings()['items'][0]['acknowledged'])

    def test_review_recovery_uses_dedicated_api_only(self):
        self.pool['accounts'][0].update(refresh_risk=self.risk(needs_review=True,failures=3),manual_disabled=True,disabled=True)
        item=self.warnings()['items'][0]
        with mock.patch.object(wb2api, 'clear_refresh_risk', new=mock.AsyncMock(return_value=(True,'','ok',{'refresh_risk':self.risk(until=0,needs_review=False,failures=0),'manual_disabled':True,'disabled':True}))) as clear, \
             mock.patch.object(wb2api, 'set_manual_disabled') as manual, mock.patch.object(wb2api, 'revive_account') as revive:
            self.assertTrue(asyncio.run(accountrisk.resume(item['id']))[0])
            clear.assert_awaited_once();manual.assert_not_called();revive.assert_not_called()

    def test_scope_does_not_leak(self):
        accountrisk.record(config.AUTH_DIR,wb2api.list_auth_accounts()[0],'token_refresh',429,self.now)
        other={**upstreamsvc.default_upstream(),'id':9,'name':'other','auth_dir':str(self.root/'other')}
        Path(other['auth_dir']).mkdir()
        with mock.patch.object(upstreamsvc,'get_upstream',return_value=other):
            self.assertEqual(self.warnings(group_id=9)['items'],[])

    def test_refresh_guard_prevents_network(self):
        payload={'uid':self.uid,'refresh_token':'rt','_risk_auth_dir':str(config.AUTH_DIR)}
        with mock.patch.object(accountrisk,'paused',new=mock.AsyncMock(return_value=True)), mock.patch.object(tencent,'_account_http_client') as network:
            self.assertFalse(asyncio.run(tencent.refresh_token(payload))[0]);network.assert_not_called()

    def test_warning_and_recovery_permissions(self):
        from fastapi.testclient import TestClient
        from server.main import app
        from server import security
        with TestClient(app) as client:
            with mock.patch.object(security,'load_users',return_value={'secret':'test-only','users':[]}):
                self.assertEqual(client.get('/api/account-risk').status_code,401)
            app.dependency_overrides[security.current_user]=lambda:{'username':'viewer','role':'viewer'}
            try:
                self.assertEqual(client.get('/api/account-risk').status_code,200)
                for action in ('acknowledge','resume'):
                    self.assertEqual(client.post('/api/account-risk/id/'+action).status_code,403)
            finally:app.dependency_overrides.pop(security.current_user,None)

    def test_keepalive_summary_denominator(self):
        from server.services import tasklog
        event=tasklog.parse_line('2026-11-01T01:00:00Z keepalive done: checked=49 ok=35 failed=14 skipped=0')
        self.assertIn('尝试 49，成功 35，失败 14',event['message'])

    def test_warnings_include_account_note_task_and_backfilled_detail(self):
        db.set_account_note(self.uid, '传说中的小菜叶')
        raw_msg = 'claim record=63955533: upstream server (http 500): {"code":500,"msg":"grant credits failed"}'
        db.add_task_logs([{
            'ts': self.now,
            'uid': self.uid[:8],
            'kind': 'travel',
            'level': 'error',
            'credits': 0,
            'message': raw_msg,
            'dedup_key': 'travel-err-1',
            'scope': accountrisk.scope_of(config.AUTH_DIR),
        }])
        # Simulate a legacy row created before `detail` existed (empty detail)
        accountrisk.record(config.AUTH_DIR, {'uid': self.uid, 'nickname': '134****4653', 'realm': 'cn'},
                           'travel', 500, self.now)
        items = self.warnings()['items']
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['note'], '传说中的小菜叶')
        self.assertEqual(items[0]['operation'], 'travel')
        self.assertIn('grant credits failed', items[0]['detail'])
        self.assertIn('领奖失败', items[0]['detail_cn'])

    def test_school_and_cat_errors_are_classified(self):
        asyncio.run(accountrisk.handle_tasks([
            self.event(kind='school', message='http 502 bad gateway'),
            self.event(kind='cat', message='http 429 rate limited'),
        ]))
        ops = {(it['operation'], it['http_status']) for it in self.warnings()['items']}
        self.assertEqual(ops, {('school', 502), ('cat', 429)})

    def test_multi_group_collector_routes_events_to_secondary_group_scope(self):
        from server.services import tasklog
        sec_dir = self.root / 'auths-group-b'
        sec_dir.mkdir()
        sec_uid = 'feedbeef-0000-0000-0000-000000000002'
        (sec_dir / 'workbuddy-sec.json').write_text(json.dumps({
            'account': {'uid': sec_uid, 'nickname': '138****9999'},
            'auth': {'accessToken': 'at2', 'refreshToken': 'rt2', 'expiresAt': self.now + 86400,
                     'realm': 'cn', 'domain': 'copilot.tencent.com'},
        }), encoding='utf-8')
        db.set_account_note(sec_uid, '二组备用号')
        sec_group = {
            'id': 2, 'name': '分组二', 'base_url': 'http://127.0.0.1:17863',
            'api_key': '', 'container': 'wb2api-group-b',
            'auth_dir': str(sec_dir), 'enabled': True, 'is_default': False,
        }
        default_group = upstreamsvc.default_upstream()
        log_line = f'2026-11-21T01:00:01Z travel {sec_uid[:8]}: claim record=1: upstream server (http 500): grant credits failed'

        async def fake_read_logs(name, limit):
            return [log_line] if name == 'wb2api-group-b' else []

        with mock.patch.object(upstreamsvc, 'list_upstreams', side_effect=lambda include_default=True: (
                [default_group, sec_group] if include_default else [sec_group])), \
             mock.patch.object(upstreamsvc, 'get_upstream', return_value=sec_group), \
             mock.patch.object(tasklog, '_read_logs', side_effect=fake_read_logs):
            parsed, added = asyncio.run(tasklog._collect_once())
            self.assertEqual((parsed, added), (1, 1))
            # Default group must NOT get a bogus account_not_found warning
            self.assertEqual(self.warnings()['items'], [])
            sec_items = self.warnings(group_id=2)['items']
            self.assertEqual(len(sec_items), 1)
            self.assertEqual(sec_items[0]['uid'], sec_uid)
            self.assertEqual(sec_items[0]['action_error'], '')
            self.assertEqual(sec_items[0]['note'], '二组备用号')

    def test_warnings_cache_hit_skips_status_refresh(self):
        first = asyncio.run(accountrisk.warnings())
        self.assertEqual(wb2api.get_status.await_count, 1)
        second = asyncio.run(accountrisk.warnings())
        self.assertEqual(wb2api.get_status.await_count, 1, '第二次调用应命中 20 秒缓存')
        self.assertEqual(second, first)
        # 缓存失效后必须重新拉取分组状态，证明上面命中的是 TTL 缓存而不是别的原因。
        accountrisk._clear_warnings_cache()
        asyncio.run(accountrisk.warnings())
        self.assertEqual(wb2api.get_status.await_count, 2)

    def test_active_only_filters_acknowledged_and_historical_in_sql(self):
        account = {'uid': self.uid, 'nickname': 'risk-test', 'realm': 'cn'}
        recent_id, _ = accountrisk.record(config.AUTH_DIR, account, 'travel', 500, self.now,
                                          detail='recent unhandled')
        acked_id, _ = accountrisk.record(config.AUTH_DIR, account, 'school', 502, self.now - 10,
                                         detail='acknowledged')
        self.assertTrue(accountrisk.acknowledge(acked_id))
        accountrisk.record(config.AUTH_DIR, account, 'cat', 503, self.now - 20,
                           historical=True, detail='historical')
        accountrisk._clear_warnings_cache()
        with mock.patch.object(db, 'query', wraps=db.query) as query:
            active = asyncio.run(accountrisk.warnings(active_only=True))
        sql = [call.args[0] for call in query.call_args_list if 'account_risk_events' in call.args[0]]
        self.assertTrue(any('acknowledged=0' in text for text in sql), 'active_only 必须在 SQL 层过滤')
        self.assertEqual([item['id'] for item in active['items']], [recent_id])
        self.assertEqual(active['total'], 1)
        # 完整视图仍保留「未确认的历史回填」；已确认且未暂停的记录只在 history 里。
        self.assertEqual(len(self.warnings(include_acknowledged=True)['items']), 3)

    def test_review_and_other_realm_survive_a_full_window_of_newer_warnings(self):
        account = self.pool['accounts'][0]
        account['refresh_risk'] = self.risk(needs_review=True, failures=3, last_failure_at=self.now-40)
        paused, = self.warnings()['items']
        self.assertTrue(accountrisk.acknowledge(paused['id']))
        global_id, _ = accountrisk.record(config.AUTH_DIR, {'uid': 'g', 'realm': 'global'},
                                          'travel', 500, self.now-30)
        for age in range(4):
            accountrisk.record(config.AUTH_DIR, account, 'travel', 500, self.now-age, detail='recent')
        with mock.patch.object(accountrisk, '_WARNINGS_LIMIT', 3):
            for active_only in (False, True):
                with self.subTest(active_only=active_only):
                    cn = self.warnings(realm='cn', active_only=active_only)
                    self.assertEqual([w['id'] for w in cn['items'] if w['paused']], [paused['id']])
                    self.assertEqual(cn['total'], 4)
                    other = self.warnings(realm='global', active_only=active_only)
                    self.assertEqual([w['id'] for w in other['items']], [global_id])

    def test_acknowledged_history_does_not_hide_pending_work_before_limit(self):
        account = self.pool['accounts'][0]
        pending, _ = accountrisk.record(config.AUTH_DIR, account, 'checkin', 500, self.now-10)
        for age in range(3):
            newer, _ = accountrisk.record(config.AUTH_DIR, account, 'travel', 500, self.now-age)
            self.assertTrue(accountrisk.acknowledge(newer))
        with mock.patch.object(accountrisk, '_WARNINGS_LIMIT', 2):
            self.assertEqual([w['id'] for w in self.warnings()['items']], [pending])
            self.assertEqual(self.warnings(include_acknowledged=True)['total'], 2)

    def test_outdated_review_does_not_clear_a_later_pause(self):
        account = self.pool['accounts'][0]
        account['refresh_risk'] = self.risk(needs_review=True, failures=3, last_failure_at=self.now-30)
        first, = self.warnings()['items']
        account['refresh_risk'] = self.risk(needs_review=True, failures=4)
        self.warnings()
        with mock.patch.object(wb2api, 'clear_refresh_risk', return_value=(True, '', 'ok', {})) as clear:
            ok, _ = asyncio.run(accountrisk.resume(first['id']))
            self.assertFalse(ok)
            clear.assert_not_called()

    def test_new_pause_survives_inflight_review(self):
        account = self.pool['accounts'][0]
        account['refresh_risk'] = self.risk(needs_review=True, failures=3, last_failure_at=self.now-30)
        first, = self.warnings()['items']

        async def delayed_clear(*args, **kwargs):
            account['refresh_risk'] = self.risk(needs_review=True, failures=4)
            accountrisk.observe_pause(config.AUTH_DIR, account)
            return True, '', 'ok', {}

        with mock.patch.object(wb2api, 'clear_refresh_risk', side_effect=delayed_clear):
            ok, _ = asyncio.run(accountrisk.resume(first['id']))
        self.assertFalse(ok)
        self.assertTrue(accountrisk.paused_cached(self.uid, config.AUTH_DIR))

    def test_backfill_details_uses_one_batch_query(self):
        raw = 'claim record=63955533: upstream server (http 500): {"msg":"grant credits failed"}'
        scope = accountrisk.scope_of(config.AUTH_DIR)
        db.add_task_logs([
            {'ts': self.now, 'uid': self.uid[:8], 'kind': 'travel', 'level': 'error',
             'scope': scope, 'credits': 0, 'message': raw, 'dedup_key': 'batch-travel'},
            {'ts': self.now - 1, 'uid': self.uid[:8], 'kind': 'school', 'level': 'error',
             'scope': scope, 'credits': 0, 'message': 'school run (http 502): bad gateway', 'dedup_key': 'batch-school'},
        ])
        account = {'uid': self.uid, 'nickname': 'risk-test', 'realm': 'cn'}
        travel_id, _ = accountrisk.record(config.AUTH_DIR, account, 'travel', 500, self.now)
        school_id, _ = accountrisk.record(config.AUTH_DIR, account, 'school', 502, self.now - 1)
        rows = db.query('SELECT * FROM account_risk_events WHERE scope=? ORDER BY ts DESC',
                        (accountrisk.scope_of(config.AUTH_DIR),))
        self.assertEqual(len(rows), 2)
        with mock.patch.object(db, 'query', wraps=db.query) as query, \
             mock.patch.object(db, 'query_one', side_effect=AssertionError('不应逐行查询')):
            details = accountrisk._backfill_details(rows)
        self.assertEqual(query.call_count, 1, '两条候选记录应合并成一次 SELECT')
        self.assertIn('grant credits failed', details[travel_id])
        self.assertIn('bad gateway', details[school_id])
        self.assertEqual(db.query_one('SELECT detail FROM account_risk_events WHERE id=?',
                                      (travel_id,))['detail'], details[travel_id])

    def test_429_is_a_status_not_a_counter_or_identifier(self):
        from server.services import tasklog
        lines = ['keepalive ok expires=429', 'refresh: http 401 request_id=429',
                 'reward=429', 'refresh: http 4290', 'claim record=429: unknown failure']
        events = [tasklog.parse_line(f'keepalive {self.uid[:8]}: {message}') for message in lines]
        for event in events:
            self.assertIsNone(accountrisk.classify_task(event), event)
            event['ts'] = self.now
        with mock.patch.object(wb2api, 'set_refresh_risk', new=mock.AsyncMock()) as pause:
            asyncio.run(accountrisk.handle_tasks(events, directory=config.AUTH_DIR))
            pause.assert_not_awaited()
        self.assertEqual(self.warnings()['items'], [])
        self.assertEqual(accountrisk.classify_task(self.event(message='refresh: HTTP/1.1 429 Too Many Requests')),
                         ('token_refresh', 429))

    def test_backfill_requires_origin_status_and_unambiguous_detail(self):
        scope = accountrisk.scope_of(config.AUTH_DIR)
        account = {'uid': self.uid}
        accountrisk.record(config.AUTH_DIR, account, 'travel', 500, self.now)
        base = {'ts': self.now, 'uid': self.uid[:8], 'kind': 'travel', 'level': 'error'}
        db.add_task_logs([
            {**base, 'dedup_key': 'legacy', 'message': 'http 500 legacy'},
            {**base, 'dedup_key': 'other', 'scope': scope + '-other', 'message': 'http 500 other group'},
            {**base, 'dedup_key': 'retry', 'scope': scope, 'message': 'http 500 — 5s 后重试(1/3)'},
            {**base, 'dedup_key': 'wrong', 'scope': scope, 'message': 'http 502 wrong status'},
        ])
        self.assertEqual(self.warnings()['items'][0]['detail'], '')
        db.add_task_logs([{**base, 'dedup_key': 'right', 'scope': scope, 'message': 'http 500 right'}])
        self.pool['accounts'].append({'uid': self.uid[:8] + '-colliding', 'realm': 'cn'})
        self.assertEqual(self.warnings()['items'][0]['detail'], '')
        self.pool['accounts'].pop()
        db.add_task_logs([{**base, 'dedup_key': 'second', 'scope': scope, 'message': 'http 500 second'}])
        self.assertEqual(self.warnings()['items'][0]['detail'], '')
        db.add_task_logs([{**base, 'uid': self.uid, 'dedup_key': 'full',
                           'scope': scope, 'message': 'http 500 exact uid'}])
        self.assertEqual(self.warnings()['items'][0]['detail'], 'http 500 exact uid')

    def test_task_and_warning_details_redact_before_write_and_on_legacy_reads(self):
        from server.services import tasklog
        secret = 'sensitive-test-marker'
        raw = f'http 502 Authorization: Bearer {secret}'
        line = time.strftime('%Y/%m/%d %H:%M:%S', time.localtime(self.now)) + f' travel {self.uid[:8]}: {raw}'
        with mock.patch.object(tasklog, '_read_logs', return_value=[line]):
            self.assertEqual(asyncio.run(tasklog._collect_once()), (1, 1))
        self.assertNotIn(secret, db.query_one('SELECT message FROM task_logs')['message'])
        self.assertNotIn(secret, db.query_one('SELECT detail FROM account_risk_events')['detail'])
        db.execute('UPDATE task_logs SET message=?', (raw,))
        db.execute('UPDATE account_risk_events SET detail=?', (raw,))
        self.assertNotIn(secret, str(db.list_task_logs()))
        event, = self.warnings()['items']
        self.assertEqual((event['ts'], event['http_status']), (self.now, 502))
        self.assertNotIn(secret, str(event))

    def test_taskrun_5xx_is_info_severity(self):
        account = {'uid': self.uid, 'nickname': 'risk-test', 'realm': 'cn'}
        accountrisk.record(config.AUTH_DIR, account, 'taskrun', 500, self.now)
        accountrisk.record(config.AUTH_DIR, account, 'travel', 500, self.now - 1)
        items = {item['operation']: item for item in self.warnings()['items']}
        self.assertEqual(items['taskrun']['severity'], 'info')
        self.assertEqual(items['travel']['severity'], 'warning')
        self.assertEqual(accountrisk._warning_severity('token_refresh', 429, True), 'critical')


class RetryNoiseTest(unittest.TestCase):
    """issue #405：重试中间态不算预警；确认后 total 必须与列表一致。"""

    setUp = AccountRiskTest.setUp
    tearDown = AccountRiskTest.tearDown
    warnings = AccountRiskTest.warnings

    def test_retry_intermediate_is_not_classified(self):
        self.assertIsNone(accountrisk.classify_task({
            'kind': 'checkin',
            'message': 'upstream server (http 500): {"code":10001} — 5s 后重试(1/3)',
        }))
        self.assertEqual(
            accountrisk.classify_task({
                'kind': 'checkin',
                'message': 'upstream server (http 500): final failure',
            }),
            ('checkin', 500),
        )

    def test_acknowledged_total_matches_items(self):
        event = {'ts': self.now, 'uid': self.uid[:8], 'kind': 'checkin',
                 'message': 'upstream server (http 500): boom'}
        asyncio.run(accountrisk.handle_tasks([event], directory=config.AUTH_DIR))
        first = self.warnings()
        self.assertEqual(1, len(first['items']))
        self.assertEqual(1, first['total'], 'total 应与列表一致')
        self.assertTrue(accountrisk.acknowledge(first['items'][0]['id']))
        after = self.warnings()
        self.assertEqual([], after['items'])
        self.assertEqual(0, after['total'],
                         '确认后 total 必须归零，否则前端角标永远消不掉')

    def test_collect_hands_only_fresh_events_to_risk(self):
        from server.services import tasklog
        event = {'ts': self.now, 'uid': self.uid[:8], 'kind': 'checkin',
                 'message': 'upstream server (http 500): boom',
                 'dedup_key': 'test-fresh-only'}
        handled: list[list[dict]] = []

        async def fake_handle_tasks(events, directory=None):
            handled.append(list(events))

        async def fake_read_logs(_name, _limit):
            return ['raw']

        with mock.patch.object(tasklog, '_log_containers', lambda: [None]), \
             mock.patch.object(tasklog, '_read_logs', fake_read_logs), \
             mock.patch.object(tasklog, 'parse_lines', lambda _lines: [dict(event)]), \
             mock.patch.object(accountrisk, 'handle_tasks', fake_handle_tasks):
            asyncio.run(tasklog._collect_once())
            asyncio.run(tasklog._collect_once())

        self.assertEqual(1, len(handled), '同一批日志第二次采集不应再交给预警')
        self.assertEqual('test-fresh-only', handled[0][0]['dedup_key'])

    def test_same_event_from_independent_groups_does_not_collide(self):
        from server.services import tasklog
        other = self.root / 'group-b'
        other.mkdir()
        shutil.copyfile(config.AUTH_DIR / self.filename, other / self.filename)
        group = {'id': 2, 'name': 'B', 'container': 'wb-test-b', 'auth_dir': str(other)}
        line = f'2026-09-12T09:00:01Z travel {self.uid[:8]}: http 500'
        with mock.patch.object(upstreamsvc, 'list_upstreams', return_value=[group]), \
                mock.patch.object(tasklog, '_read_logs', return_value=[line]):
            self.assertEqual(asyncio.run(tasklog._collect_once()), (2, 2))
            self.assertEqual(asyncio.run(tasklog._collect_once()), (2, 0))
        expected = {accountrisk.scope_of(other), accountrisk.scope_of(config.AUTH_DIR)}
        self.assertEqual({r['scope'] for r in db.query('SELECT scope FROM task_logs')}, expected)
        self.assertEqual({r['scope'] for r in db.query('SELECT scope FROM account_risk_events')}, expected)
        self.assertNotIn(str(other), str(db.list_task_logs()))

    def test_group_without_one_reliable_directory_never_pauses_default(self):
        from server.services import tasklog
        orphan = {'container': 'wb-orphan', 'auth_dir': ''}
        shared = {'container': 'wb-shared', 'auth_dir': str(config.AUTH_DIR)}
        conflict = {'container': 'wb-shared', 'auth_dir': str(self.root / 'other')}
        line = f'2026-09-12T09:00:01Z keepalive {self.uid[:8]}: http 429'

        async def read(name, limit):
            return [line] if name else []

        with mock.patch.object(upstreamsvc, 'list_upstreams', return_value=[orphan, shared, conflict]), \
                mock.patch.object(tasklog, '_read_logs', side_effect=read), \
                mock.patch.object(accountrisk, 'handle_tasks') as handle:
            self.assertEqual(asyncio.run(tasklog._collect_once()), (2, 2))
            handle.assert_not_awaited()

    def test_existing_legacy_key_is_not_replayed_after_upgrade(self):
        from server.services import tasklog
        stamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(self.now))
        line = f'{stamp} keepalive {self.uid[:8]}: http 429'
        event = tasklog.parse_line(line)
        # 使用升级前的表结构重新打开临时库，验证真实初始化、增列与旧键兼容。
        old = self.root / 'upgrade.db'
        conn = sqlite3.connect(str(old))
        try:
            conn.execute('''CREATE TABLE task_logs(
                id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, uid TEXT, kind TEXT NOT NULL, level TEXT,
                credits INTEGER, message TEXT, dedup_key TEXT NOT NULL UNIQUE)''')
            conn.execute('INSERT INTO task_logs(ts, uid, kind, level, credits, message, dedup_key) '
                         'VALUES (:ts, :uid, :kind, :level, :credits, :message, :dedup_key)', event)
            conn.commit()
        finally:
            conn.close()
        db._conn.close()
        db._conn = None
        config.DB_PATH = old
        db.connect()
        self.assertEqual(db.query_one('SELECT scope FROM task_logs')['scope'], '')
        with mock.patch.object(tasklog, '_read_logs', return_value=[line]), \
                mock.patch.object(accountrisk, 'handle_tasks') as handle:
            self.assertEqual(asyncio.run(tasklog._collect_once()), (1, 0))
            handle.assert_not_awaited()
        self.assertEqual(len(db.list_task_logs()), 1)

    def test_startup_replay_is_isolated_to_registered_source(self):
        other = self.root / 'group-b'
        other.mkdir()
        shutil.copyfile(config.AUTH_DIR / self.filename, other / self.filename)
        source = accountrisk.scope_of(other)
        base = {'ts': self.now, 'uid': self.uid[:8], 'kind': 'travel', 'level': 'error'}
        db.add_task_logs([
            {**base, 'scope': source, 'dedup_key': 'good', 'message': 'http 502 second group'},
            {**base, 'scope': '', 'dedup_key': 'legacy', 'message': 'http 500 no origin'},
            {**base, 'scope': source + '-deleted', 'dedup_key': 'old', 'message': 'http 500 old group'},
        ])
        with mock.patch.object(accountrisk, '_groups', return_value=[{'auth_dir': source}]), \
                mock.patch.object(wb2api, 'list_auth_accounts', wraps=wb2api.list_auth_accounts) as read:
            asyncio.run(accountrisk._replay_recent_tasks())
            read.assert_called_once_with(other.resolve())
        row, = db.query('SELECT * FROM account_risk_events')
        self.assertEqual((row['scope'], row['uid'], row['http_status']), (source, self.uid, 502))
