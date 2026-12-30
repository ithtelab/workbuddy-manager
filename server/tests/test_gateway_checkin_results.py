"""#633 网关的签到回执、失败明细与每个版本的任务结果。"""
import hashlib
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from server import config, db, upstreamsvc
from server.routers import accounts
from server.services import accountcache, accountrisk, realm, tasklog, wb2api

CN = 'abcd1234-cn'
GL = 'abcd1234-gl'
CN_SCOPE = '0a318d71f4f85ea2d716730ec498534095892241e93606ee52fd18cc2e00970d'
TEAM_SCOPE = 'c76c41a2f8c76482bf1823eb30072e40185494bbb81fba84e46c01aa586e2505'
GL_SCOPE = '903255036e1cbb997e2112f17fa5c0134d1328f680d07ae06d5cce694bf5d759'
SKIP = '未能确认签到活动，已跳过签到: 签到服务暂时不可用'
DONE = 'total=1 ok=1 already=0 fail=0 skipped=0 fail_checkin=0 fail_resource=0'


class GatewayCheckin(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.conn = self.enterContext(closing(sqlite3.connect(':memory:', check_same_thread=False)))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(db.SCHEMA)
        self.enterContext(patch.object(db, 'connect', return_value=self.conn))
        self.enterContext(patch.object(config, 'AUTH_DIR', self.root))
        self.enterContext(patch.object(config, 'DATA_DIR', self.root))
        self.enterContext(patch.object(config, 'checkin_delay_bounds', return_value=(0, 0)))
        self.enterContext(patch.object(wb2api, '_session_dead_cached', return_value=set()))
        self.enterContext(patch.object(realm, 'global_enabled', return_value=True))
        self.enterContext(patch.object(upstreamsvc, 'list_upstreams', return_value=[]))
        self.enterContext(patch.object(accountrisk, 'handle_tasks'))
        self.credits = self.enterContext(patch.object(
            accounts.creditsvc, 'get_credits', return_value=(False, None, '', False, None, [])))
        self.checkin = self.enterContext(patch.object(accounts.tencent, 'checkin', return_value=(0, '签到成功')))
        accountcache.clear()
        self.addCleanup(accountcache.clear)
        self.write(CN, 'cn')
        self.now = int(time.time())
        self.row = {'uid': CN, 'realm': 'cn', 'checkin_at': self.now,
                    'checkin_scope': CN_SCOPE, 'refresh_succeeded_at': 0}
        self.status = self.enterContext(patch.object(wb2api, 'get_status', return_value=self.snapshot(self.row)))

    def write(self, uid, version, **extra):
        data = {'accessToken': 'fixture', 'uid': uid, 'realm': version,
                'nickname': version + '-name', **extra}
        (self.root / f'workbuddy-{uid}.json').write_text(json.dumps(data), encoding='utf-8')

    @staticmethod
    def snapshot(*rows):
        return wb2api._status_accounts({'accounts': list(rows), 'total': len(rows)})

    async def listed(self):
        result = await accounts.list_accounts(upstream_id=0, user={})
        return {row['uid']: row['checkin_today'] for row in result['accounts']}

    async def test_confirmed_receipt_updates_list_single_and_batch_without_writing_manual_log(self):
        self.write(GL, 'global')
        self.status.return_value = self.snapshot(self.row, {'uid': GL, 'realm': 'global',
                                                          'checkin_at': self.now, 'checkin_scope': GL_SCOPE})
        self.assertEqual(await self.listed(), {CN: self.now, GL: self.now})
        for uid in (CN, GL):
            row = await accounts.account_checkin(f'workbuddy-{uid}.json', upstream_id=0, user={})
            self.assertTrue(row['already'])
            self.assertEqual(row['checkin_today'], self.now)
        result = await accounts.checkin_all(upstream_id=0, user={})
        self.assertEqual((result['already'], result['total']), (2, 0))
        self.checkin.assert_not_awaited()
        self.assertEqual(db.count_checkin_logs(), 0)

    async def test_batch_rechecks_gateway_receipt_after_waiting(self):
        self.status.side_effect = [self.snapshot(), self.snapshot(self.row)]
        result = await accounts.checkin_all(upstream_id=0, user={})
        self.assertEqual((result['already'], result['total']), (1, 0))
        self.checkin.assert_not_awaited()
        self.assertEqual(db.count_checkin_logs(), 0)

    async def test_manual_unconfirmed_is_neither_inactive_nor_failed_and_never_reads_balance(self):
        self.status.return_value = self.snapshot()
        unknown = (-4, '未能确认签到活动，已跳过签到')
        self.checkin.side_effect = [unknown, unknown, (429, '签到请求过于频繁，请稍后再试')]
        result = await accounts.account_checkin(f'workbuddy-{CN}.json', 0, user={})
        self.assertTrue(result['unconfirmed'] and result['skipped'])
        self.assertFalse(result['ok'])
        self.write(GL, 'global')
        batch = await accounts.checkin_all(upstream_id=0, user={})
        self.assertEqual((batch['total'], batch['succeeded'], batch['unconfirmed']), (1, 0, 1))
        self.assertEqual((batch['already'], batch['skipped'], batch['inactive'], batch['skip_tasks']), (0, 0, 0, 0))
        self.assertEqual(sum(1 for row in batch['results'] if row.get('unconfirmed')), 1)
        self.credits.assert_not_awaited()
        logs = accounts.checkin_logs()['items']
        self.assertEqual(sum(1 for row in logs if row.get('level') == 'info'), 2)
        self.assertFalse(any(row['success'] for row in logs))
        self.assertEqual(db.checkin_done_since(0), {})

    async def test_live_status_with_same_credits_invalidates_cached_list(self):
        self.status.return_value = self.snapshot({'uid': CN, 'realm': 'cn', 'credits': 12})
        self.assertIsNone((await self.listed())[CN])
        self.status.return_value = self.snapshot({**self.row, 'credits': 12})
        await accounts.upstream_status(upstream_id=0, user={})
        self.assertEqual((await self.listed())[CN], self.now)
        with patch.object(accounts, '_today_start', return_value=self.now + 1):
            self.assertIsNone((await self.listed())[CN])

    async def test_no_account_receipt_from_credits_summary_old_day_wrong_login_or_incomplete_status(self):
        db.add_task_logs(tasklog.parse_lines([
            f'checkin done: realm=cn {DONE}', f'checkin {CN}: 签到成功', f'checkin {CN}: 今日已签到',
        ]))
        for changes in (
                {'checkin_at': None}, {'checkin_at': True}, {'checkin_at': str(self.now)},
                {'checkin_at': accounts._today_start() - 1}, {'checkin_at': self.now + 3600},
                {'checkin_scope': ''}, {'checkin_scope': TEAM_SCOPE}, {'checkin_scope': GL_SCOPE},
                {'realm': ''}, {'realm': 'global'}, {'refresh_succeeded_at': self.now}):
            with self.subTest(changes=changes):
                accountcache.clear()
                self.status.return_value = self.snapshot({**self.row, 'credits': 100, **changes})
                self.assertIsNone((await self.listed())[CN])
        self.status.return_value = {**self.snapshot(self.row), 'status_error': 'incomplete'}
        accountcache.clear()
        self.assertIsNone((await self.listed())[CN])
        self.status.return_value = self.snapshot({**self.row, 'checkin_scope': TEAM_SCOPE})
        self.assertFalse((await accounts.account_checkin(f'workbuddy-{CN}.json', 0, user={}))['already'])
        self.checkin.assert_awaited_once()

    async def test_enterprise_and_personal_receipts_are_distinct(self):
        self.write(CN, 'cn', enterpriseId='team')
        db.add_checkin_log(CN, 'fixture', 'manual', True, scope=accounts._checkin_scope(accounts._group(0), 'cn'))
        self.assertIsNone((await self.listed())[CN])
        self.status.return_value = self.snapshot({**self.row, 'checkin_scope': TEAM_SCOPE})
        await accounts.upstream_status(upstream_id=0, user={})
        self.assertEqual((await self.listed())[CN], self.now)

    def test_billing_scope_matches_gateway_json_escaping(self):
        self.assertEqual(wb2api.gateway_billing_scope('<&>', 'global', '企业\u2028\u2029'),
                         'b2242509e33591753198916277b505450616ad780bdf4f21f8ccda3cb174af4e')

    async def test_scoped_summary_and_failure_survive_collection_and_repeated_reads(self):
        self.write(GL, 'global')
        digest = hashlib.sha256(GL.encode()).hexdigest()
        lines = [
            f'checkin done: realm=cn {DONE}',
            f'checkin done: realm=global {DONE}',
            f'checkin realm=global uid_sha256={digest}: {SKIP}',
            f'user-resource realm=cn uid_sha256={digest}: http 503',
            'WARN: school (scripts/school_open_day_2026.py): exec: "python3": executable file not found in %PATH%',
            'WARN: cat (scripts/task_runner.py): exec: "python3": executable file not found in %PATH%',
        ]
        lines = ['2026-12-30T05:00:01.132Z 2026/12/30 13:00:01 ' + line for line in lines]
        with patch.object(tasklog, '_read_logs', return_value=lines):
            self.assertEqual(await tasklog._collect_once(), (6, 6))
            self.assertEqual(await tasklog._collect_once(), (6, 0))
        gl = accounts.task_logs(realm='global')
        self.assertEqual((gl['total'], gl['stats']['total']), (2, 2))
        self.assertEqual(set(gl['stats']['by_kind']), {'checkin'})
        row, summary = gl['logs']
        self.assertEqual((row['uid'], row['nickname'], row['level']), (GL, 'global-name', 'info'))
        self.assertEqual((summary['uid'], summary['realm']), ('', 'global'))
        self.assertNotIn(digest, str(gl))
        cn = accounts.task_logs(realm='cn')
        self.assertEqual(set(cn['stats']['by_kind']), {'cat', 'school', 'checkin', 'user-resource'})
        self.assertEqual(cn['total'], 4)
        self.assertTrue(all(row['realm'] == 'cn' and not row['uid'] for row in cn['logs']))
        self.assertEqual(accounts.task_logs(limit=1, offset=1, realm='global')['logs'], [summary])
        self.assertEqual(accounts.task_logs(kind='cat', realm='global')['total'], 0)
        visible = accounts.checkin_logs(realm='global')
        self.assertEqual(visible['total'], 2)
        self.assertFalse(visible['items'][0]['success'])
        self.assertEqual(visible['items'][0]['level'], 'info')
        self.assertEqual(accounts.checkin_logs(realm='cn')['total'], 1)
        self.assertEqual(accounts.task_logs()['total'], 6)

    async def test_historical_rows_preserve_mixed_round_but_not_cn_only_scripts_in_global_view(self):
        self.write(GL, 'global')
        old = tasklog.parse_lines([
            'checkin done: total=2 ok=1 already=0 fail=1 skipped=0 fail_checkin=1 fail_resource=0',
            'WARN: school (scripts/school_open_day_2026.py): exit status 1',
            'WARN: cat (scripts/task_runner.py): exit status 2',
        ])
        old.append({'ts': 1, 'uid': GL, 'kind': 'checkin', 'level': 'error', 'message': SKIP, 'dedup_key': 'old'})
        db.add_task_logs(old)
        for version in ('cn', 'global'):
            result = accounts.checkin_logs(realm=version)
            self.assertTrue(any(not row['realm'] and not row['uid'] for row in result['items']))
        gl = accounts.task_logs(realm='global')
        self.assertEqual([r['level'] for r in gl['logs']], ['info', 'warn'])
        self.assertEqual(accounts.task_logs(realm='cn')['total'], 3)
        self.assertEqual(tasklog.parse_line(f'checkin {CN}: 签到成功')['level'], 'ok')
        self.assertEqual(tasklog.parse_line(f'checkin {GL}: 签到失败，请稍后重试')['level'], 'error')
        self.assertEqual(tasklog.parse_line(f'checkin {GL}: 未能确认签到活动，已跳过签到: http 429')['level'], 'error')

    def test_gateway_skips_and_separate_balance_errors(self):
        self.assertIsNone(tasklog.parse_line(f'checkin done: realm=other {DONE}'))
        self.assertIsNone(tasklog.parse_line(f'checkin done: realm=cn realm=global {DONE}'))
        self.assertIsNone(tasklog.parse_line(f'travel done: realm=cn {DONE}'))
        prefix = 'checkin realm=global uid_sha256=' + hashlib.sha256(GL.encode()).hexdigest() + ': '
        for reason in ('', ': 签到响应无效', ': 签到线路不可用', ': 签到服务暂时不可用'):
            row = tasklog.parse_line(prefix + '未能确认签到活动，已跳过签到' + reason)
            self.assertEqual(row['level'], 'info')
        denied = tasklog.parse_line(prefix + '未能确认签到活动，已跳过签到: upstream auth (http 401): 上游拒绝了签到请求')
        self.assertEqual(denied['level'], 'error')
        skipped = tasklog.parse_line('checkin done: realm=global total=1 ok=0 already=0 fail=0 skipped=1 '
                                     'fail_checkin=0 fail_resource=0')
        self.assertEqual(skipped['level'], 'info')
        ok = tasklog.parse_line('checkin done: realm=cn total=1 ok=1 already=0 fail=0 skipped=0 '
                                'fail_checkin=0 fail_resource=1')
        self.assertEqual(ok['level'], 'ok')
        self.assertIn('余额查询失败 1', ok['message'])

    async def test_manual_log_keeps_original_version_after_account_changes_version(self):
        self.status.return_value = self.snapshot()
        self.checkin.return_value = (-4, '未能确认签到活动，已跳过签到')
        await accounts.account_checkin(f'workbuddy-{CN}.json', 0, user={})
        self.write(CN, 'global')
        await accounts.checkin_all(upstream_id=0, user={})
        for version, source in (('cn', 'manual'), ('global', 'manual-batch')):
            result = accounts.checkin_logs(realm=version)
            self.assertEqual((result['total'], result['local_total']), (1, 2))
            row, = result['items']
            self.assertEqual((row['realm'], row['source'], row['level']), (version, source, 'info'))
            self.assertNotIn('scope', row)

    def test_unknown_full_uid_is_never_resolved_via_another_accounts_prefix(self):
        db.add_checkin_log(GL, '', 'manual', False)
        self.assertEqual(accounts.checkin_logs(realm='cn')['total'], 0)
        self.assertEqual(accounts.checkin_logs()['items'][0]['nickname'], '')
        self.assertTrue(accounts._uid_matches_realm(CN[:8], accounts._realm_uid_filter('cn'), 'cn'))
        self.write(GL, 'global')
        self.assertFalse(accounts._uid_matches_realm(CN[:8], accounts._realm_uid_filter('cn'), 'cn'))
        self.assertEqual(accounts.checkin_logs(realm='global')['total'], 1)

    def test_unscoped_legacy_aliases_must_be_unambiguous_across_groups(self):
        other = self.root / 'group'
        other.mkdir()
        (other / f'workbuddy-{CN}.json').write_text(json.dumps({
            'accessToken': 'fixture', 'uid': CN, 'realm': 'global', 'nickname': 'other-name',
        }), encoding='utf-8')
        with patch.object(upstreamsvc, 'list_upstreams', return_value=[{'auth_dir': str(other)}]):
            mapping = accounts._realm_uid_filter('cn')
            resolve = accounts._nickname_resolver()
            for token in (CN, CN[:8], f'workbuddy-{CN}.json'):
                self.assertFalse(accounts._uid_matches_realm(token, mapping, 'cn'))
                self.assertFalse(accounts._uid_matches_realm(token, mapping, 'global'))
                self.assertEqual(resolve(token), '')

    def test_large_other_realm_does_not_displace_a_valid_page(self):
        cn = tasklog.parse_line(f'checkin done: realm=cn {DONE}')
        gl = tasklog.parse_line(f'checkin done: realm=global {DONE}')
        db.add_task_logs([gl] + [{**cn, 'ts': i, 'dedup_key': str(i)} for i in range(1, 2002)])
        for read, key in ((accounts.task_logs, 'logs'), (accounts.checkin_logs, 'items')):
            result = read(realm='global', limit=1)
            self.assertEqual((result['total'], result[key][0]['realm']), (1, 'global'))
            other = read(realm='cn', limit=1, offset=2000)
            self.assertEqual((other['total'], other[key][0]['ts']), (2001, 1))

    def test_migration_preserves_old_rows_without_guessing_a_realm(self):
        self.conn.execute('ALTER TABLE checkin_logs DROP COLUMN realm')
        db.add_checkin_log(CN, '', 'manual', True, scope='fixture', realm='cn')
        self.assertIn(CN, db.checkin_done_since(0, scope='fixture'))
        self.assertEqual(db.list_checkin_logs()[0]['realm'], '')
        self.conn.execute('DROP TABLE task_logs')
        self.conn.execute('''CREATE TABLE task_logs (
            id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, uid TEXT, kind TEXT NOT NULL,
            level TEXT DEFAULT 'ok', credits INTEGER DEFAULT 0, message TEXT,
            dedup_key TEXT NOT NULL UNIQUE, scope TEXT NOT NULL DEFAULT '')''')
        self.conn.execute("INSERT INTO task_logs(ts,uid,kind,dedup_key) VALUES(1,'','checkin','legacy')")
        db._migrate(self.conn)
        db._migrate(self.conn)
        self.assertEqual(db.list_checkin_logs()[0]['realm'], '')
        db.add_task_logs([tasklog.parse_line(f'checkin done: realm=cn {DONE}')])
        self.assertEqual([row['realm'] for row in db.list_task_logs()], ['', 'cn'])
        self.assertEqual(accounts.checkin_logs(realm='global')['total'], 1)
