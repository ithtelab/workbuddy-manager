"""更新启动与状态发布之间的并发交错。只使用临时文件和模拟的子进程。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from server.services import updater


class UpdateStartRace(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.status = root / 'update-status.json'
        self.lock = root / 'update.lock'
        self.log = root / 'update.log'
        self.enterContext(patch.multiple(updater, STATUS_FILE=self.status, LOCK_FILE=self.lock,
                                         LOG_FILE=self.log))
        self.enterContext(patch.multiple(updater.config, ROOT=root, DATA_DIR=root, WB2API_MODE='docker'))
        self.enterContext(patch.object(updater.config, 'stored_http_proxy', return_value=''))
        self.enterContext(patch.object(updater.db, 'get_setting', return_value=''))
        for name, value in (
            ('_updater_script', Path(__file__)), ('_upstream_dir', root), ('_app_version', '2.19.1'),
            ('can_control_docker', True), ('github_token', ''), ('github_mirror', ''),
        ):
            self.enterContext(patch.object(updater, name, return_value=value))
        self.proc = Mock(pid=59991)
        self.spawn = self.enterContext(patch.object(updater.subprocess, 'Popen', return_value=self.proc))

    def test_losing_claim_cannot_remove_winner_status(self):
        # 另一个请求在当前请求快速查锁后、原子抢占前写下状态。
        current = b'{"running":true,"target":"both","upstream_pending":true}'
        self.status.write_bytes(current)
        with patch.object(updater, '_lock_active', return_value=False), \
                patch.object(updater, '_claim_lock', return_value=False):
            self.assertFalse(updater.start_update('both')[0])
        self.spawn.assert_not_called()
        self.assertEqual(self.status.read_bytes(), current)
        self.assertFalse(self.log.exists())

    def test_fast_worker_keeps_its_state_and_private_staging_file(self):
        for running, result in ((True, None), (False, True), (False, False)):
            with self.subTest(running=running, result=result):
                saved = json.dumps({'running': running, 'ok': result, 'pid': self.proc.pid,
                                    'upstream_pending': result is False, 'step': 'worker'}).encode()
                staging = self.status.with_suffix('.tmp')

                def fast_worker(*args, **kwargs):
                    self.status.write_bytes(saved)
                    staging.write_bytes(b'next worker snapshot')
                    return self.proc

                self.spawn.side_effect = fast_worker
                self.assertTrue(updater.start_update('both')[0])
                self.assertEqual(self.status.read_bytes(), saved)
                self.assertEqual(staging.read_bytes(), b'next worker snapshot')
                self.assertEqual(self.lock.read_text(), str(self.proc.pid))
                updater._release_lock()

    def test_spawn_failure_releases_lock_and_preserves_previous_state(self):
        old = b'{"running":false,"ok":false,"upstream_pending":true}'
        self.status.write_bytes(old)
        self.spawn.side_effect = OSError('test spawn failed')
        self.assertFalse(updater.start_update('both')[0])
        self.assertEqual(self.status.read_bytes(), old)
        self.assertFalse(self.lock.exists())
        self.spawn.side_effect = None
        self.assertTrue(updater.start_update('both')[0])
        state = json.loads(self.status.read_bytes())
        self.assertTrue(state['running'])
        self.assertEqual(state['pid'], self.proc.pid)
        self.assertNotIn('upstream_pending', state)

    def test_unwritable_status_does_not_leave_a_lock(self):
        self.status.mkdir()
        self.assertFalse(updater.start_update('both')[0])
        self.assertTrue(self.status.is_dir())
        self.assertFalse(self.lock.exists())
        self.spawn.assert_not_called()

    def test_new_lock_survives_a_poll_before_its_first_pid_write(self):
        write = os.write
        seen = []

        def while_claiming(fd, data):
            seen.append(updater._lock_active())
            return write(fd, data)

        with patch.object(os, 'write', side_effect=while_claiming):
            self.assertTrue(updater._claim_lock())
        self.assertEqual(seen, [True])
        self.assertTrue(self.lock.is_file())

    def test_abandoned_empty_lock_is_reclaimable(self):
        self.lock.touch()
        self.assertFalse(updater._claim_lock())
        stale = time.time() - 30
        os.utime(self.lock, (stale, stale))
        self.assertTrue(updater._claim_lock())
        self.assertEqual(self.lock.read_text(), str(os.getpid()))

    def test_dead_pid_observation_does_not_remove_replacement_lock(self):
        self.lock.write_text('101', encoding='ascii')

        def changed_while_polling(pid):
            self.assertEqual(pid, 101)
            new = self.lock.with_suffix('.new')
            new.write_text('99009', encoding='ascii')
            new.replace(self.lock)
            return False

        with patch.object(updater, '_pid_alive', side_effect=changed_while_polling):
            self.assertTrue(updater._lock_active())
        self.assertEqual(self.lock.read_text(), '99009')

    def test_placeholder_cannot_publish_over_worker_snapshot(self):
        # 模拟独占发布前一刻，worker 已将完整状态原子换入。
        result = b'{"running":false,"ok":false,"upstream_pending":true}'
        original = Path.rename if os.name == 'nt' else os.link

        def publish(source, target):
            self.status.write_bytes(result)
            return original(source, target)

        obj, method = (Path, 'rename') if os.name == 'nt' else (os, 'link')
        with patch.object(obj, method, new=publish):
            updater._write_initial_status('both', self.proc.pid)
        self.assertEqual(self.status.read_bytes(), result)
        self.assertEqual(list(self.status.parent.iterdir()), [self.status])
