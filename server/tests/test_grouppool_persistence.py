"""本地分组池冷却状态持久化（重启恢复、防御校验、DB 故障降级）。"""
from __future__ import annotations

import json
import math
import time
import unittest
from pathlib import Path
import tempfile
from unittest import mock

try:
    from server.services import grouppool
except ImportError:  # offline sandbox: stub optional HTTP deps only
    import sys
    import types
    _fake_httpx = types.ModuleType('httpx')
    _fake_httpx.Headers = dict
    _fake_httpx.Response = object
    _fake_httpx.AsyncClient = object
    _fake_anyio = types.ModuleType('anyio')
    _fake_anyio.get_cancelled_exc_class = lambda: Exception
    sys.modules.setdefault('httpx', _fake_httpx)
    sys.modules.setdefault('anyio', _fake_anyio)
    from server.services import grouppool

from server import config, db


class GroupPoolPersistenceTest(unittest.TestCase):
    def setUp(self) -> None:
        grouppool.stop_persistence()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.auth_dir = self.root / 'local'
        self.auth_dir.mkdir()
        for uid in ('u1', 'u2', 'u3'):
            (self.auth_dir / f'workbuddy-{uid}.json').write_text(json.dumps({
                'account': {'uid': uid, 'nickname': 'test'},
                'auth': {'accessToken': 'fake-token'},
            }), encoding='utf-8')
        self.group = {
            'id': 7, 'name': 'local', 'auth_dir': str(self.auth_dir),
            'base_url': 'http://localhost:7863/', 'is_default': False,
        }
        self.gkey = grouppool._group_key(self.group)
        self.patch = mock.patch.multiple(config, DB_PATH=self.root / 'manager.db')
        self.patch.start()
        self.addCleanup(self.patch.stop)
        db._conn = None
        self.addCleanup(self._close_db)
        self.addCleanup(grouppool.stop_persistence)
        self.addCleanup(grouppool.reset_state)

    @staticmethod
    def _close_db() -> None:
        if db._conn is not None:
            db._conn.close()
            db._conn = None

    def start(self) -> None:
        grouppool.start_persistence(upstreams=[self.group])

    def restart(self) -> None:
        grouppool.stop_persistence()
        grouppool.reset_state()
        self.start()

    def test_cooling_and_model_blocks_survive_restart_without_ephemeral_state(self) -> None:
        self.start()
        now = time.time()
        grouppool._classify_failure(
            self.gkey, 'u1', 'glm-5.3', 429, 6004, 'rate limited',
            headers={'Retry-After': '3600'})
        grouppool._classify_failure(
            self.gkey, 'u2', 'm', 429, 429, 'rate limit',
            headers={'Retry-After': '600'})
        reset = d_u1 = grouppool._runtime_for(self.gkey, 'u1').model_blocks['glm-5.3'][0]
        rt1 = grouppool._runtime_for(self.gkey, 'u1')
        rt1.in_flight = 2
        rt1.swrr_current = 9.5
        grouppool.flush_pending()
        self.restart()

        rt1 = grouppool._runtime_for(self.gkey, 'u1')
        self.assertIn('glm-5.3', rt1.model_blocks)
        self.assertAlmostEqual(rt1.model_blocks['glm-5.3'][0], reset, delta=2.0)
        self.assertEqual(rt1.in_flight, 0, 'in_flight 属于临时状态，不得持久化')
        self.assertEqual(rt1.swrr_current, 0.0, 'swrr_current 不得持久化')
        rt2 = grouppool._runtime_for(self.gkey, 'u2')
        self.assertGreater(rt2.cool_until, now + 40)
        self.assertEqual(rt2.cool_reason, '429 rate limit')
        # 恢复后模型级屏蔽仍生效，其它模型可选。
        self.assertFalse(rt1.healthy_for_model(time.time(), 'glm-5.3'))
        self.assertTrue(rt1.healthy_for_model(time.time(), 'other-model'))

    def test_disabled_and_manual_disabled_are_not_persisted(self) -> None:
        self.start()
        grouppool._classify_failure(
            self.gkey, 'u1', 'm', 403, 11140, 'request illegal')
        rt = grouppool._runtime_for(self.gkey, 'u1')
        rt.manual_disabled = True
        rt.manual_reason = 'panel'
        self.assertTrue(rt.disabled)
        # 同时产生真实的冷却字段并置脏，确保 flush 确实写出快照。
        grouppool._classify_failure(self.gkey, 'u1', 'm', 429, 429, 'rate limit')
        grouppool.flush_pending()
        payload = db.get_setting(grouppool._persist_key_for(self.gkey))
        self.assertIsNotNone(payload)
        rec = payload['accounts']['u1']
        self.assertNotIn('disabled', rec)
        self.assertNotIn('disabled_reason', rec)
        self.assertNotIn('manual_disabled', rec)
        self.assertNotIn('manual_reason', rec)
        self.assertEqual(rec['cool_reason'], '429 rate limit')
        self.restart()
        rt = grouppool._runtime_for(self.gkey, 'u1')
        self.assertFalse(rt.disabled)
        self.assertFalse(rt.manual_disabled)
        self.assertEqual(rt.disabled_reason, '')
        self.assertEqual(rt.manual_reason, '')

    def test_corrupt_payload_is_validated_and_unknown_uid_dropped(self) -> None:
        now = time.time()
        payload = {
            'version': 1,
            'group_key': self.gkey,
            'auth_dir': str(self.auth_dir.resolve()),
            'accounts': {
                'u1': {
                    'cool_until': float('nan'),
                    'cool_reason': '429 rate limit',
                    'model_blocks': {'bad': [now + 100]},
                    'rate_streak': 99,
                    'rate_until': now + 100,
                    'disabled': True,
                    'manual_disabled': True,
                    'in_flight': 5,
                    'swrr_current': 7,
                },
                'u2': {
                    'cool_until': now + 100,
                    'cool_reason': 'evil\nreason',
                },
                'u3': {
                    'model_blocks': {'glm-5.3': [now + 100, '6004 model rate limit']},
                    'rate_streak': 99,
                    'rate_until': now + 100,
                },
                'ghost': {'cool_until': now + 100, 'cool_reason': '429 rate limit'},
            },
        }
        db.set_setting(grouppool._persist_key_for(self.gkey), payload)
        self.start()
        bucket = grouppool._runtime_by_group.get(self.gkey, {})
        self.assertNotIn('ghost', bucket, '目录里不存在的 uid 必须丢弃')
        u1 = bucket['u1']
        self.assertEqual(u1.cool_until, 0.0)
        self.assertEqual(u1.cool_reason, '')
        self.assertEqual(u1.model_blocks, {})
        self.assertEqual(u1.rate_streak, 8, 'rate_streak 须钳制到 0..8')
        self.assertAlmostEqual(u1.rate_until, now + 100, delta=2.0)
        self.assertFalse(u1.disabled)
        self.assertFalse(u1.manual_disabled)
        self.assertEqual(u1.in_flight, 0)
        self.assertEqual(u1.swrr_current, 0.0)
        # 整条记录里的冷却原因非法且没有其它有效字段 → 该 uid 不恢复任何状态。
        self.assertNotIn('u2', bucket)
        u3 = bucket['u3']
        self.assertEqual(u3.model_blocks['glm-5.3'][1], '6004 model rate limit')
        self.assertIsInstance(u3.model_blocks['glm-5.3'], tuple)
        self.assertEqual(u3.rate_streak, 8)

    def test_stale_rate_streak_is_discarded_but_recent_tombstone_kept(self) -> None:
        now = time.time()
        payload = {
            'version': 1,
            'group_key': self.gkey,
            'auth_dir': str(self.auth_dir.resolve()),
            'accounts': {
                'u1': {'rate_streak': 5, 'rate_until': now - 7200},
                'u2': {'rate_streak': 5, 'rate_until': now - 600},
            },
        }
        db.set_setting(grouppool._persist_key_for(self.gkey), payload)
        self.start()
        self.assertEqual(grouppool._runtime_for(self.gkey, 'u1').rate_streak, 0)
        u2 = grouppool._runtime_for(self.gkey, 'u2')
        self.assertEqual(u2.rate_streak, 5)
        self.assertAlmostEqual(u2.rate_until, now - 600, delta=2.0)

    def test_removed_account_is_pruned_from_persisted_state(self) -> None:
        self.start()
        grouppool._classify_failure(self.gkey, 'u1', 'm', 429, 429, 'rate limit')
        grouppool.flush_pending()
        grouppool.stop_persistence()
        grouppool.reset_state()
        (self.auth_dir / 'workbuddy-u1.json').unlink()
        self.start()
        grouppool.flush_pending()
        payload = db.get_setting(grouppool._persist_key_for(self.gkey))
        self.assertNotIn('u1', (payload or {}).get('accounts', {}))
        self.assertNotIn('u1', grouppool._runtime_by_group.get(self.gkey, {}))

    def test_db_failure_never_breaks_classification_or_flush(self) -> None:
        with mock.patch.object(db, 'get_setting', side_effect=RuntimeError('db down')), \
                mock.patch.object(db, 'set_setting', side_effect=RuntimeError('db down')), \
                mock.patch.object(db, 'query', side_effect=RuntimeError('db down')):
            grouppool.start_persistence(upstreams=[self.group])
            verdict = grouppool._classify_failure(
                self.gkey, 'u1', 'm', 429, 429, 'rate limit')
            self.assertEqual(verdict, 'rate_limit')
            grouppool.flush_pending()
            grouppool.stop_persistence()
        rt = grouppool._runtime_for(self.gkey, 'u1')
        self.assertGreater(rt.cool_until, time.time())

    def test_invalid_version_or_group_key_is_ignored(self) -> None:
        now = time.time()
        key = grouppool._persist_key_for(self.gkey)
        db.set_setting(key, {
            'version': 2, 'group_key': self.gkey,
            'accounts': {'u1': {'cool_until': now + 100, 'cool_reason': '429 rate limit'}},
        })
        self.start()
        self.assertEqual(grouppool._runtime_for(self.gkey, 'u1').cool_until, 0.0)
        grouppool.stop_persistence()
        grouppool.reset_state()
        db.set_setting(key, {
            'version': 1, 'group_key': 'other',
            'accounts': {'u1': {'cool_until': now + 100, 'cool_reason': '429 rate limit'}},
        })
        self.start()
        self.assertEqual(grouppool._runtime_for(self.gkey, 'u1').cool_until, 0.0)

    def test_group_key_normalizes_auth_dir_trailing_slash(self) -> None:
        a = grouppool._group_key({'id': 9, 'auth_dir': str(self.auth_dir)})
        b = grouppool._group_key({'id': 9, 'auth_dir': str(self.auth_dir) + '/'})
        self.assertEqual(a, b)
        self.assertTrue(a.endswith(str(self.auth_dir)))


class PersistenceHardeningTest(GroupPoolPersistenceTest):
    def test_group_key_is_lexical_and_symlink_independent(self) -> None:
        link = self.root / 'link'
        link.symlink_to(self.auth_dir)
        a = grouppool._group_key({'id': 9, 'auth_dir': str(self.auth_dir)})
        b = grouppool._group_key({'id': 9, 'auth_dir': str(link)})
        c = grouppool._group_key({'id': 9, 'auth_dir': str(self.auth_dir) + '//'})
        self.assertEqual(a, c)
        self.assertNotEqual(a, b, '不同配置路径按词法归一化，不应随符号链接目标漂移')

    def test_unreadable_account_file_prevents_pruning(self) -> None:
        self.start()
        grouppool._classify_failure(self.gkey, 'u1', 'm', 429, 429, 'rate limit')
        grouppool.flush_pending()
        # 账号文件半写入/损坏：不能在快照时误判为“已删除账号”而清掉冷却。
        (self.auth_dir / 'workbuddy-u1.json').write_text('{broken', encoding='utf-8')
        grouppool._classify_failure(self.gkey, 'u2', 'm', 429, 429, 'rate limit')
        grouppool.flush_pending()
        payload = db.get_setting(grouppool._persist_key_for(self.gkey))
        self.assertIn('u1', payload['accounts'], '不确定的账号文件不得触发快照裁剪')
        self.assertIn('u2', payload['accounts'])

    def test_build_payload_error_is_requeued_without_losing_other_groups(self) -> None:
        self.start()
        grouppool._classify_failure(self.gkey, 'u1', 'm', 429, 429, 'rate limit')
        real_build = grouppool._build_persist_payload
        calls = {'n': 0}

        def flaky(gkey, snapshot, now):
            calls['n'] += 1
            if calls['n'] == 1:
                raise RuntimeError('boom')
            return real_build(gkey, snapshot, now)

        with mock.patch.object(grouppool, '_build_persist_payload', side_effect=flaky):
            grouppool.flush_pending()
            self.assertIsNone(db.get_setting(grouppool._persist_key_for(self.gkey)))
            self.assertIn(self.gkey, grouppool._persist_dirty)
            grouppool.flush_pending()
        payload = db.get_setting(grouppool._persist_key_for(self.gkey))
        self.assertIn('u1', payload['accounts'])

    def test_prune_does_not_touch_similar_wildcard_keys(self) -> None:
        db.set_setting('grouppoolXstate:v1:unrelated', {'keep': True})
        db.set_setting('grouppool_state:v1:stale', {'stale': True})
        self.start()
        self.assertEqual(db.get_setting('grouppoolXstate:v1:unrelated'), {'keep': True})
        self.assertIsNone(db.get_setting('grouppool_state:v1:stale'))


class PersistenceCleanupTest(GroupPoolPersistenceTest):
    def test_forget_account_removes_memory_and_persisted_state(self) -> None:
        self.start()
        grouppool._classify_failure(self.gkey, 'u1', 'm', 429, 429, 'rate limit')
        grouppool._classify_failure(self.gkey, 'u2', 'm', 429, 429, 'rate limit')
        grouppool.flush_pending()
        grouppool.forget_account(self.group, 'u1')
        self.assertNotIn('u1', grouppool._runtime_by_group.get(self.gkey, {}))
        payload = db.get_setting(grouppool._persist_key_for(self.gkey))
        self.assertNotIn('u1', payload['accounts'])
        self.assertIn('u2', payload['accounts'])

    def test_forget_group_removes_memory_persisted_and_sticky(self) -> None:
        self.start()
        grouppool._classify_failure(self.gkey, 'u1', 'm', 429, 429, 'rate limit')
        grouppool._sticky_by_group[self.gkey] = {'conv:1': ('u1', time.time())}
        grouppool.flush_pending()
        grouppool.forget_group(self.group)
        self.assertNotIn(self.gkey, grouppool._runtime_by_group)
        self.assertNotIn(self.gkey, grouppool._sticky_by_group)
        self.assertIsNone(db.get_setting(grouppool._persist_key_for(self.gkey)))

    def test_multiworker_merge_write_keeps_other_uids(self) -> None:
        # 模拟另一 worker 已写入 u2 冷却快照，本进程再写 u1 快照时不应覆盖 u2。
        self.start()
        grouppool._classify_failure(self.gkey, 'u1', 'm', 429, 429, 'rate limit')
        grouppool.flush_pending()
        payload = db.get_setting(grouppool._persist_key_for(self.gkey))
        payload['accounts']['u2'] = {
            'cool_until': time.time() + 500,
            'cool_reason': '429 rate limit',
        }
        db.set_setting(grouppool._persist_key_for(self.gkey), payload)
        grouppool.stop_persistence()
        grouppool.reset_state()
        # 重启加载后两个账号都恢复；本进程继续持久化新状态不会丢掉 u2。
        self.start()
        self.assertIn('u2', grouppool._runtime_by_group.get(self.gkey, {}))
        grouppool.forget_account(self.group, 'u1')
        grouppool.flush_pending()
        after = db.get_setting(grouppool._persist_key_for(self.gkey))
        self.assertIn('u2', after['accounts'])

    def test_multiworker_later_writer_does_not_erase_unknown_uid(self) -> None:
        self.start()
        # 另一个 worker 在库里写入 u2 的冷却，本进程内存里只有 u1（未加载 u2）。
        db.set_setting(grouppool._persist_key_for(self.gkey), {
            'version': 1, 'group_key': self.gkey,
            'auth_dir': str(self.auth_dir), 'accounts': {
                'u2': {'cool_until': time.time() + 500, 'cool_reason': '429 rate limit'},
            },
        })
        grouppool._classify_failure(self.gkey, 'u1', 'm', 429, 429, 'rate limit')
        grouppool.flush_pending()
        after = db.get_setting(grouppool._persist_key_for(self.gkey))
        self.assertIn('u2', after['accounts'], '后写 worker 不得覆盖其它 worker 的 u2 冷却')
        self.assertIn('u1', after['accounts'])
