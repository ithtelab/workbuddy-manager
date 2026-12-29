"""#611 单号单日流水：本地读取、旧记录消歧、积分口径与权限。"""
from __future__ import annotations

import datetime
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import config, db, security, upstreamsvc
from server.routers import accounts, gateway
from server.services import credits, wb2api


class AccountCreditFlowTest(unittest.TestCase):
    uid = 'AB_CD123-account'
    file = 'workbuddy-one.json'

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.auth = self.root / 'auth'
        self.enterContext(mock.patch.multiple(config, DB_PATH=self.root / 'test.db', AUTH_DIR=self.auth,
                                             upstream_api_key=lambda: ''))
        self.enterContext(mock.patch.object(db, '_conn', None))
        self.addCleanup(db.connect().close)
        self.today = db.day_of()
        self.day = (datetime.date.fromisoformat(self.today) - datetime.timedelta(days=1)).isoformat()
        self.start = db.day_start_ts(self.day)
        self.write_account(self.auth, self.file, self.uid)
        self.app = FastAPI()
        self.app.include_router(accounts.router)
        self.app.dependency_overrides[security.current_user] = lambda: {'role': 'viewer'}
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)

    def write_account(self, directory, filename, uid, realm='cn'):
        directory.mkdir(exist_ok=True)
        (directory / filename).write_text(json.dumps({
            'account': {'uid': uid, 'nickname': 'private-nickname', 'enterpriseId': 'private-org'},
            'auth': {'accessToken': 'private-token', 'realm': realm},
        }), encoding='utf-8')

    def get(self, filename=file, **query):
        return self.client.get(f'/api/accounts/{filename}/credit-flow', params=query)

    def read(self, filename=file, **query):
        response = self.get(filename, **query)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def request(self, credit, *, ts=None, account='private-nickname(ab_cd123)', **fields):
        db.add_request_log(**{
            'ts': ts or self.start, 'key_id': 1, 'status': 200, 'ip': '10.1.2.3',
            'model': 'model-a', 'ua': 'private-agent', 'error': 'private-error',
            'credit': credit, 'account': account, **fields,
        })

    def income(self, amount, *, uid=uid, kind='credit', scope=''):
        db.add_task_logs([{'ts': self.start, 'kind': kind, 'credits': amount, 'uid': uid,
                           'message': 'private-message', 'scope': scope, 'dedup_key': str(amount)}])

    def test_local_viewer_daily_flow_matches_ledger_and_settled_usage(self):
        self.income(10)
        self.income(5, kind='keepalive')
        self.income(20, uid='AB_CD123-other')
        self.request(2.25, account='AB_CD123')
        self.request(3.5, ts=self.start + 2, protocol='video', task_id='finished', settled=True)
        self.request(0, ts=self.start + 3)
        self.request(None, ts=self.start + 4)
        self.request(99, ts=self.start - 1)
        self.request(99, ts=db.day_start_ts(self.today))
        self.request(99, realm='global')
        self.request(99, account=None)
        self.request(99, account='private-nickname(ABXCD123)')
        self.request(99, account='AB_CD123(other-id)')
        self.request(99, protocol='video', task_id='pending')
        self.request(99, key_id=None)
        with mock.patch.object(wb2api, 'get_status') as status, mock.patch.object(credits, 'get_credits') as live:
            data = self.read(day=self.day)
        status.assert_not_called()
        live.assert_not_called()
        self.assertEqual((data['day'], data['today']), (self.day, self.today))
        self.assertEqual((data['total'], data['income'], data['expense'], data['net']), (5, 10, 5.75, 4.25))
        self.assertEqual(data['missing_credit'], 1)
        self.assertFalse(data['ambiguous'])
        self.assertEqual([item['credits'] for item in data['items']], [None, 0, 3.5, 2.25, 10])
        self.assertEqual(data['items'][0], {
            'ts': self.start + 4, 'time': time.strftime('%H:%M:%S', time.localtime(self.start + 4)),
            'kind': 'expense', 'model': 'model-a', 'credits': None,
        })
        self.assertEqual(data['items'][-1]['kind'], 'income')
        for private in ('private-', '10.1.2.3', self.uid, self.file, str(self.root)):
            self.assertNotIn(private, json.dumps(data))
        self.assertEqual(self.read()['expense'], 99)

    def test_pages_have_stable_ties_and_whole_day_totals(self):
        self.income(2)
        for n in range(1, 5):
            self.request(n)
        for page, expected in enumerate(([4, 3], [2, 1], [2], []), 1):
            result = self.read(day=self.day, page=page, page_size=2)
            self.assertEqual([r['credits'] for r in result['items']], expected)
            self.assertEqual((result['total'], result['net']), (5, -8))
        self.assertEqual(self.read()['items'], [])
        self.assertFalse(self.read()['ambiguous'])

    def test_day_ends_at_next_local_midnight_even_on_short_days(self):
        end = self.start + 23 * 3600
        self.request(3, ts=end - 1)
        self.request(9, ts=end)
        with mock.patch.object(db, 'day_start_ts', side_effect=[self.start, end]) as midnight:
            self.assertEqual(self.read(day=self.day)['expense'], 3)
        self.assertEqual(midnight.call_args_list, [mock.call(self.day), mock.call(self.today)])

    def test_package_uses_delivered_day_and_expiry_is_not_usage(self):
        account = accounts._auth_dict(wb2api.read_account_file(self.file, self.auth), self.auth)
        scope = credits._billing_scope(account)
        credits.record_balance(self.uid, '', 100, [{'at': self.start, 'amount': 100}], scope=scope)
        credits.record_balance(self.uid, '', 100, [
            {'at': self.start + 100000, 'amount': 100, 'created': self.start + 60},
        ], scope=scope)
        self.assertEqual(self.read()['total'], 0)
        result = self.read(day=self.day)
        self.assertEqual((result['income'], result['expense'], result['net']), (100, 0, 100))
        self.assertEqual(result['items'][0]['ts'], self.start + 60)

    def test_new_income_uses_billing_scope_and_repeated_refills(self):
        other = self.root / 'other'
        self.write_account(other, self.file, self.uid)
        group = upstreamsvc.create_upstream('other', config.WB2API_BASE, auth_dir=other)
        for directory, values in ((self.auth, (100, 110, 100, 110)), (other, (300, 380))):
            account = accounts._auth_dict(wb2api.read_account_file(self.file, directory), directory)
            for value in values:
                credits.record_balance(self.uid, '', value, scope=credits._billing_scope(account))
        self.assertEqual(self.read()['income'], 20)
        self.assertEqual(self.read(upstream_id=group['id'])['income'], 80)
        self.income(100)
        self.request(200)
        self.request(3, account_upstream_id=0)
        self.request(4, account_upstream_id=group['id'])
        self.request(5, protocol='video', task_id='old', video_upstream_id=group['id'], settled=True)
        for group_id, expense in ((0, 3), (group['id'], 9)):
            data = self.read(day=self.day, upstream_id=group_id)
            self.assertEqual((data['income'], data['expense']), (0, expense))
            self.assertTrue(data['ambiguous'])

    def test_version_and_disabled_collision(self):
        filename = 'workbuddy-global.json.disabled'
        self.write_account(self.auth, filename, self.uid, 'global')
        self.income(10)
        self.request(3)
        self.request(8, realm='global')
        self.assertEqual(self.read(day=self.day)['expense'], 3)
        self.assertEqual(self.read(filename, day=self.day)['expense'], 8)
        self.assertEqual(self.read(filename, day=self.day)['income'], 0)
        self.write_account(self.auth, 'workbuddy-old.json.disabled', 'ab_cd123-different')
        self.request(4, account_upstream_id=0)
        result = self.read(day=self.day)
        self.assertTrue(result['ambiguous'])
        self.assertEqual(result['total'], 0)
        self.write_account(self.auth, 'workbuddy-duplicate.json', self.uid)
        self.assertEqual(self.get().status_code, 409)

    def test_alternating_bills_keep_one_baseline_per_source_across_moves_and_deletes(self):
        other = self.root / 'other'
        moved = self.root / 'moved'
        self.write_account(other, self.file, self.uid)
        self.write_account(moved, self.file, self.uid)
        group = upstreamsvc.create_upstream('other', config.WB2API_BASE, auth_dir=other)
        account = wb2api.list_auth_accounts(self.auth)[0]

        def observe(path, value):
            return credits.record_balance(self.uid, '', value, scope=credits._billing_scope(account, path),
                                          ledger=credits.ledger_scope(account, path), owner=credits.session_scope(path))

        def balance(path):
            snap = credits.snapshot_entries(accounts=[account], auth_dir=path)
            return [item['credits'] for item in snap['accounts']]

        for path, value, income in ((self.auth, 100, None), (other, 300, None),
                                    (self.auth, 110, 10), (other, 380, 80)):
            self.assertEqual(observe(path, value), income)
        self.assertEqual((self.read()['income'], self.read(upstream_id=group['id'])['income']), (10, 80))
        self.assertEqual(balance(self.auth), [110])
        self.assertEqual(balance(other), [380])
        self.assertEqual(credits.snapshot_entries()['count'], 1)
        self.assertEqual(credits._load_snapshot()[self.uid]['credits'], 380)
        self.assertEqual(len(credits._load_snapshot()[self.uid]['other_bills']), 1)
        credits.move_session(self.uid, self.auth, moved, account)
        self.assertEqual(balance(self.auth), [])
        self.assertEqual(balance(moved), [110])
        self.assertEqual(observe(moved, 125), 15)
        self.assertEqual(observe(other, 385), 5)
        credits.forget(self.uid, other)
        self.assertEqual(balance(other), [])
        self.assertEqual(balance(moved), [125])
        self.assertNotIn('other_bills', credits._load_snapshot()[self.uid])
        credits.forget(self.uid, moved)
        self.assertNotIn(self.uid, credits._load_snapshot())

    def test_alternating_realms_keep_legacy_scoped_baseline(self):
        filename = 'workbuddy-global.json'
        self.write_account(self.auth, filename, self.uid, 'global')
        domestic, international = (
            credits.ledger_scope({'realm': version, 'enterprise_id': 'private-org'}, self.auth)
            for version in ('cn', 'global'))
        db.set_setting(credits._SNAP_KEY, {self.uid: {'credits': 100, 'at': 1, 'billing_scope': domestic}})
        self.assertIsNone(credits.record_balance(self.uid, '', 300, scope=international))
        self.assertEqual(credits.record_balance(self.uid, '', 110, scope=domestic), 10)
        self.assertEqual(credits.record_balance(self.uid, '', 380, scope=international), 80)
        self.assertEqual((self.read()['income'], self.read(filename)['income']), (10, 80))

    def test_gateway_snapshots_group_before_key_rebind(self):
        other = self.root / 'other'
        self.write_account(other, self.file, self.uid)
        group = upstreamsvc.create_upstream('other', config.WB2API_BASE, auth_dir=other)
        key = {'id': 1, 'upstream_id': None}
        with mock.patch.object(gateway.keysvc, 'touch'):
            for group_id, amount in ((None, 4), (group['id'], 7)):
                key['upstream_id'] = group_id
                gateway._record(key, '127.0.0.1', 'model-a', 'model-a', 200, 1, 1, 1, None, None,
                                False, credit=amount, account='AB_CD123')
        self.assertEqual(self.read()['expense'], 4)
        self.assertEqual(self.read(upstream_id=group['id'])['expense'], 7)
        self.assertEqual(db.query_one('SELECT SUM(credit) AS total FROM usage_daily')['total'], 11)

    def test_legacy_migration_and_redaction(self):
        self.request(0.012345, model='Bearer private-token')
        db.execute('ALTER TABLE request_logs DROP COLUMN account_upstream_id')
        db.execute('ALTER TABLE upstreams DROP COLUMN account_rebound_at')
        db._migrate(db.connect())
        db._migrate(db.connect())
        self.assertIsNone(db.query_one('SELECT account_upstream_id FROM request_logs')[0])
        data = self.read(day=self.day)
        self.assertEqual(data['expense'], 0.012345)
        self.assertNotIn('private-token', json.dumps(data))

    def test_pool_rebind_blocks_previous_identity_and_inflight_requests(self):
        old, new = self.root / 'old', self.root / 'new'
        self.write_account(old, self.file, 'AB_CD123-previous')
        self.write_account(new, self.file, 'AB_CD123-next')
        group = upstreamsvc.create_upstream('one', 'http://localhost:1', auth_dir=old)
        gid = group['id']
        self.request(4, account_upstream_id=gid)
        account = wb2api.list_auth_accounts(old)[0]
        self.income(12, uid=account['uid'], scope=credits.ledger_scope(account, old))
        upstreamsvc.update_upstream(gid, {
            'name': 'alias', 'auth_dir': str(old / '..' / 'old'), 'base_url': 'http://127.0.0.1:1/',
        })
        alias = self.read(day=self.day, upstream_id=gid)
        self.assertEqual((alias['income'], alias['expense']), (12, 4))
        change = self.start + 3600
        with mock.patch.object(upstreamsvc.time, 'time', return_value=change):
            upstreamsvc.update_upstream(gid, {'auth_dir': str(new)})
        self.request(7, ts=change, account_upstream_id=gid)
        self.request(8, ts=change + 3, account_upstream_id=gid, latency_ms=4000)
        self.request(9, ts=change + 5, account_upstream_id=gid, latency_ms=5)
        result = self.read(day=self.day, upstream_id=gid)
        self.assertTrue(result['ambiguous'])
        self.assertEqual((result['total'], result['expense']), (1, 9))
        upstreamsvc.update_upstream(gid, {'base_url': 'http://127.0.0.1:2'})
        self.assertEqual(self.read(day=self.day, upstream_id=gid)['total'], 0)

    def test_historical_short_uid_reuse_needs_a_distinct_account(self):
        self.request(1, ts=self.start + 100)
        self.request(2, ts=self.start + 200)
        self.request(4, ts=self.start + 300)
        self.request(8, ts=self.start + 400)
        with mock.patch.object(db.time, 'time', return_value=self.start + 200):
            db.record_account_added(self.uid, self.auth)
        self.assertEqual(self.read(day=self.day)['expense'], 15, '同一账号重新添加保留原流水')
        with mock.patch.object(db.time, 'time', return_value=self.start + 10):
            db.record_account_added('ab_cd123-old', self.auth)
        result = self.read(day=self.day)
        self.assertEqual(result['expense'], 12)
        self.assertTrue(result['ambiguous'])
        with mock.patch.object(db.time, 'time', return_value=self.start + 380):
            db.record_account_added('AB_CD123-later', self.auth)
        self.assertEqual(self.read(day=self.day)['expense'], 4)

    def test_revision_or_group_change_discards_result(self):
        revision = wb2api.account_revision(self.auth / self.file)
        self.assertEqual(self.get(account_revision=revision).status_code, 200)
        self.assertEqual(self.get(account_revision='stale').status_code, 409)

        def replace(**kwargs):
            self.write_account(self.auth, self.file, 'new-identity')
            return {'income': 999}

        with mock.patch.object(db, 'account_credit_flow', replace):
            response = self.get(account_revision=revision)
        self.assertEqual(response.status_code, 409)
        self.assertNotIn('999', response.text)

        other = self.root / 'next'
        self.write_account(other, self.file, self.uid)
        group = upstreamsvc.create_upstream('alias', config.WB2API_BASE, auth_dir=self.auth)

        def rebind(**kwargs):
            upstreamsvc.update_upstream(group['id'], {'auth_dir': str(other)})
            return {'income': 888}

        with mock.patch.object(db, 'account_credit_flow', rebind):
            response = self.get(upstream_id=group['id'])
        self.assertEqual(response.status_code, 409)
        self.assertNotIn('888', response.text)

    def test_validates_inputs_and_requires_login(self):
        for invalid in ({'day': '2026-02-30'}, {'day': ''}, {'day': '2999-01-01'}, {'day': '20240102'},
                        {'page': 0}, {'page_size': 101}, {'page': 2 ** 63}, {'upstream_id': 2 ** 63}):
            self.assertEqual(self.get(**invalid).status_code, 400)
        self.assertEqual(self.get('not-auth.json').status_code, 400)
        self.assertEqual(self.get('workbuddy-missing.json').status_code, 404)
        self.assertEqual(self.get(upstream_id=555).status_code, 404)
        group = upstreamsvc.create_upstream('empty', config.WB2API_BASE)
        self.assertEqual(self.get(upstream_id=group['id']).status_code, 409)
        self.app.dependency_overrides.clear()
        with mock.patch.object(security, 'load_users', return_value={}):
            self.assertEqual(self.get().status_code, 401)
