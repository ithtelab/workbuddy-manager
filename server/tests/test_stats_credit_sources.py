"""#611 仪表盘按日与按小时使用单号明细的账单来源。"""
from __future__ import annotations

import datetime
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import config, db, upstreamsvc
from server.routers import stats
from server.services import credits, wb2api


class CreditSourceTest(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.default, self.other = root / 'auth', root / 'group'
        self.enterContext(mock.patch.multiple(config, DB_PATH=root / 'test.db', AUTH_DIR=self.default,
                                             upstream_api_key=lambda: ''))
        self.enterContext(mock.patch.object(db, '_conn', None))
        self.addCleanup(db.connect().close)
        self.today = db.day_of()
        self.start = db.day_start_ts(self.today)
        upstreamsvc.create_upstream('local', config.WB2API_BASE, auth_dir=self.other)

    def account(self, directory: Path, uid: str, realm: str) -> str:
        directory.mkdir(exist_ok=True)
        path = directory / f'workbuddy-{realm}-{uid}.json'
        path.write_text(json.dumps({'account': {'uid': uid}, 'auth': {'accessToken': 'fake', 'realm': realm}}),
                        encoding='utf-8')
        account = next(a for a in wb2api.list_auth_accounts(directory) if a['file'] == path.name)
        return credits.ledger_scope(account, directory)

    def income(self, uid: str, amount: int, scope: str = '', *, ts: int | None = None) -> None:
        db.add_task_logs([{'uid': uid, 'ts': self.start if ts is None else ts, 'credits': amount,
                           'kind': 'credit', 'scope': scope, 'dedup_key': f'{uid}|{scope}|{amount}'}])

    def check_income(self, realm: str | None, expected: int) -> None:
        for days in (1, 7):
            data = stats.credits_flow(days=days, realm=realm, user={'role': 'viewer'})
            self.assertEqual(data['today']['income'], expected)
            self.assertEqual(data['daily'][-1]['income'], expected)
            if days == 1:
                self.assertEqual(sum(row['income'] for row in data['hourly']), expected)

    def test_all_groups_and_same_uid_across_editions(self) -> None:
        for directory, uid, version, amount in (
                (self.default, 'same', 'cn', 10), (self.default, 'same', 'global', 30),
                (self.other, 'different', 'cn', 50)):
            self.income(uid, amount, self.account(directory, uid, version))
        self.check_income('cn', 60)
        self.check_income('global', 30)
        self.check_income(None, 90)

    def test_legacy_conflicts_excluded_only_when_edition_is_unclear(self) -> None:
        self.account(self.default, 'shared', 'cn')
        self.account(self.other, 'shared', 'global')
        self.account(self.other, 'solo', 'cn')
        self.account(self.default, 'solo', 'cn')
        self.income('shared', 500)
        self.income('solo', 100)
        self.income('solo', 50, 'unrelated-source')
        self.check_income('cn', 100)
        self.check_income('global', 0)
        self.check_income(None, 650)

    def test_aliases_scan_each_physical_directory_once_and_keep_disabled_groups(self) -> None:
        upstreamsvc.create_upstream('alias', config.WB2API_BASE, auth_dir=self.default / '..' / 'auth')
        upstreamsvc.create_upstream('remote', 'http://localhost:123')
        gid = next(g['id'] for g in upstreamsvc.list_upstreams() if g['name'] == 'local')
        upstreamsvc.update_upstream(gid, {'enabled': False})
        self.income('inactive', 10, self.account(self.other, 'inactive', 'cn'))
        self.income('active', 20, self.account(self.default, 'active', 'cn'))
        with mock.patch.object(wb2api, 'list_auth_accounts', wraps=wb2api.list_auth_accounts) as calls:
            data = stats.credits_flow(days=1, realm='cn', user={})
            self.assertEqual(data['today']['income'], 30)
            self.assertEqual(calls.call_count, 2)
            self.check_income(None, 30)
            self.assertEqual(calls.call_count, 2)

    def test_large_pools_do_not_bind_all_uids_or_include_unmatched_credits(self) -> None:
        accounts = [{'uid': f'uid-{n}', 'realm': 'cn'} for n in range(5000)]
        self.income('uid-4999', 5, credits.ledger_scope(accounts[-1], self.default))
        self.income('outside', 25)
        self.income('uid-4999', 30, 'wrong-scope')
        db.connect().setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        with mock.patch.object(wb2api, 'list_auth_accounts', side_effect=lambda d: accounts if d == self.default else []):
            self.check_income('cn', 5)

    def test_minimal_sqlite_uses_the_same_source_filter(self) -> None:
        self.income('account', 4, self.account(self.other, 'account', 'global'))
        self.income('account', 6)
        self.income('account', 100, self.account(self.default, 'account', 'cn'))
        query = db.query

        def no_json(sql, args=()):
            if 'json_each' in sql:
                raise sqlite3.OperationalError('no such table: json_each')
            return query(sql, args)

        with mock.patch.object(db, 'query', no_json):
            self.check_income('global', 4)
            self.check_income('cn', 100)
            self.check_income(None, 110)

    def test_hourly_stops_at_the_next_local_midnight(self) -> None:
        tomorrow = (datetime.date.fromisoformat(self.today) + datetime.timedelta(days=1)).isoformat()
        until = self.start + 23 * 3600
        self.income('row', 11, ts=until - 1)
        self.income('row', 22, ts=until)
        with mock.patch.object(db, 'day_start_ts', side_effect={self.today: self.start, tomorrow: until}.__getitem__):
            result = stats.credits_flow(days=1, user={})
        self.assertEqual(result['today']['income'], 11)
        self.assertEqual(sum(h['income'] for h in result['hourly']), 11)
