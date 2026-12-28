"""旧签到日志保留可查。分组、目录、版本变动后不能替其他账号判定今日已签。"""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from server import db
from server.routers import accounts
from server.services import pgsync


OLD = """CREATE TABLE checkin_logs (
    id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, uid TEXT, nickname TEXT,
    source TEXT NOT NULL DEFAULT 'manual', kind TEXT NOT NULL DEFAULT 'checkin',
    success INTEGER NOT NULL DEFAULT 0, code INTEGER, message TEXT
)"""


class CheckinScopeTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.group = {'id': 1, 'auth_dir': str(self.root / 'test-only')}
        self.scope = accounts._checkin_scope(self.group, 'cn')
        self.conn = self.enterContext(closing(sqlite3.connect(self.root / 'scope.db')))
        self.conn.row_factory = sqlite3.Row
        self.enterContext(mock.patch.object(db, 'connect', return_value=self.conn))

    def test_legacy_upgrade_repeated_and_old_writer(self):
        self.conn.execute(OLD)
        self.conn.executescript(db.SCHEMA)
        db.add_checkin_log('legacy', 'legacy', 'manual', True, 0, scope=self.scope)
        self.assertEqual(db.checkin_done_since(0, scope=self.scope), {})
        self.assertEqual(len(db.list_checkin_logs()), 1)
        db._migrate(self.conn)
        db._migrate(self.conn)
        self.conn.execute("INSERT INTO checkin_logs(ts,uid,success) VALUES(1, 'rolled-back', 1)")
        db.add_checkin_log('new', 'new', 'manual', True, 0, scope=self.scope)
        self.assertEqual(set(db.checkin_done_since(0, scope=self.scope)), {'new'})
        self.assertEqual(len(db.list_checkin_logs()), 3)
        self.assertNotIn('scope', db.list_checkin_logs()[0])

    def test_only_matching_group_dir_version_and_checkin_kind_count(self):
        self.conn.executescript(db.SCHEMA)
        db.add_checkin_log('user', 'one', 'manual', True, 0, scope=self.scope)
        db.add_checkin_log('other', 'other', 'manual', True, 0, kind='keepalive', scope=self.scope)
        db.add_checkin_log('legacy', 'legacy', 'manual', True, 0)
        self.assertEqual(set(db.checkin_done_since(0, scope=self.scope)), {'user'})
        for group, realm in (
            ({**self.group, 'id': 2}, 'cn'),
            ({**self.group, 'auth_dir': str(self.root / 'moved')}, 'cn'),
            (self.group, 'global'),
        ):
            self.assertEqual(db.checkin_done_since(0, scope=accounts._checkin_scope(group, realm)), {})
        self.assertNotIn('test-only', self.scope)
        self.assertEqual(db.checkin_done_since(0, scope=''), {})

    def test_mirror_export_and_restore_project_shared_columns(self):
        self.conn.execute(OLD)
        self.conn.execute("INSERT INTO checkin_logs(ts,uid,success) VALUES(1,'legacy',1)")
        self.conn.commit()
        src = self.enterContext(closing(pgsync._SqliteSource(self.root / 'scope.db')))
        new = self.enterContext(closing(sqlite3.connect(':memory:')))
        new.executescript(db.SCHEMA)
        self.assertEqual(pgsync.copy_data(src, pgsync._SqliteSink(new))['rows'], 1)
        self.assertEqual(new.execute('SELECT scope FROM checkin_logs').fetchone()[0], '')
        self.conn.executescript(db.SCHEMA)
        db._migrate(self.conn)
        db.add_checkin_log('new', 'new', 'manual', True, 0, scope=self.scope)
        columns = src.columns('checkin_logs')
        cursor = mock.MagicMock()
        pg = mock.MagicMock()
        pg.cursor.return_value.__enter__.return_value = cursor
        sink = pgsync._PgSink(pg)
        sink.prepare('checkin_logs', columns)
        self.assertIn('"scope" TEXT NOT NULL', cursor.execute.call_args.args[0])
        old = self.enterContext(closing(sqlite3.connect(':memory:')))
        old.execute(OLD)
        projected = pgsync.copy_data(src, pgsync._SqliteSink(old))
        self.assertEqual(projected['tables']['checkin_logs'], 2)
        self.assertEqual(old.execute('SELECT COUNT(*) FROM checkin_logs').fetchone()[0], 2)
