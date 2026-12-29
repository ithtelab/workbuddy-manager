"""低配机上的更新路径（issue #526）。

现场：阿里云 2 vCPU / 1.7 GiB / 普通云盘，面板点「全部更新」后整机失去响应约
30 分钟，只能控制台强制重启。sysstat 实测：内存只到 73%、swap 全程 0，
**磁盘 util 95% / await 250ms / iowait 88%** —— 拖死整机的是构建 IO，不是内存。
重启后 `upstream/.upstream-id` 已经是新 hash、源码也是新的，容器 `CreatedAt`
却停在几天前：界面认为「已更新」，实际跑的还是旧代码（半更新状态）。

这里钉三件事：
  1. `.upstream-id` 只在容器真的换成新镜像之后才落盘；重建失败或被跳过时
     必须保持旧值，界面才会继续提示「随包上游与本机不一致」（而不是谎报已更新）；
  2. 源码没变、标识还是旧的（上次重建没完成）→ 重试时必须重建，不能只补写
     一个标记了事；
  3. 构建前预检除内存/磁盘余量外，还要看**当前 iowait** —— 现场那台机器内存
     和磁盘都不算紧张，真正的信号是 iowait 80%+。
"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parents[2]
_UPDATE = _ROOT / 'deploy' / 'update.py'

OLD_ID = 'a' * 64
NEW_ID = 'b' * 64


def _load():
    spec = importlib.util.spec_from_file_location('wb_update_526', _UPDATE)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


class _Rep:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def log(self, text: str, level: str = 'info') -> None:
        self.lines.append((level, text))

    def step(self, text: str) -> None:
        self.lines.append(('step', text))

    def text(self) -> str:
        return '\n'.join(t for _l, t in self.lines)

    def levels(self, level: str) -> str:
        return '\n'.join(t for lv, t in self.lines if lv == level)


class MarkerCommitTest(unittest.TestCase):
    """`.upstream-id` = 「运行中的上游是哪一版」，只能在容器真换了之后写。"""

    def setUp(self) -> None:
        self.mod = _load()
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.up = root / 'upstream'
        self.pkg = root / 'pkg'          # 解压后的发布包根目录
        self.bundle = self.pkg / 'upstream'
        self.up.mkdir(parents=True)
        self.bundle.mkdir(parents=True)
        # 一律按字节写：Windows 上 write_text 会把 \n 翻成 \r\n，而同步逻辑会
        # 把 CRLF 判成「需要就地修好」（issue #202），那样「已同步」的场景就测不成。
        for d, version, uid in ((self.up, 'old', OLD_ID), (self.bundle, 'new', NEW_ID)):
            (d / 'docker-compose.yml').write_bytes(b'services: {}\n')
            (d / 'VERSION.txt').write_bytes(version.encode() + b'\n')
            (d / '.upstream-id').write_bytes(uid.encode() + b'\n')
        self.mod.UPSTREAM_DIR = self.up
        self.rep = _Rep()
        self.rebuild_calls: list[int] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _wire(self, rebuild):
        """把下载/重建/清缓存换成桩，只留下「同步 + 落标记」的真实逻辑。"""
        patches = [
            mock.patch.object(self.mod, '_release_root',
                              return_value=(self.pkg, {})),
            mock.patch.object(self.mod, 'enforce_local_bind'),
            mock.patch.object(self.mod, '_clear_version_cache'),
            mock.patch.object(self.mod, 'rebuild_upstream', rebuild),
            mock.patch.object(self.mod.shutil, 'disk_usage',
                              side_effect=lambda _p: mock.Mock(free=10 * 1024 ** 3)),
            mock.patch.object(self.mod, '_warn_build_resources'),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _marker(self) -> str:
        return (self.up / '.upstream-id').read_text(encoding='utf-8').strip()

    def test_sync_does_not_write_marker(self) -> None:
        """源码同步阶段绝不能碰 `.upstream-id` —— 这是半更新状态的根源。"""
        n = self.mod._sync_bundled_upstream(self.bundle, self.rep)
        self.assertGreater(n, 0, '源码应该有改动')
        self.assertEqual((self.up / 'VERSION.txt').read_text(encoding='utf-8'), 'new\n')
        self.assertEqual(self._marker(), OLD_ID,
                         '同步阶段就写了新标识：构建一旦失败，界面会谎报「已更新」')

    def test_marker_written_after_successful_rebuild(self) -> None:
        def fake_rebuild(rep):
            self.rebuild_calls.append(1)
            # 重建成功时，容器用的就是这份源码；此刻磁场上标识仍是旧的
            self.assertEqual(self._marker(), OLD_ID)
            return True

        self._wire(fake_rebuild)
        self.mod.update_upstream(self.rep)
        self.assertEqual(len(self.rebuild_calls), 1)
        self.assertEqual(self._marker(), NEW_ID, '重建成功后没把上游标识落盘')
        self.assertIn('上游标识已同步', self.rep.text())

    def test_partial_sync_is_retryable_and_never_marks_success(self) -> None:
        rebuild = mock.Mock(return_value=True)
        self._wire(rebuild)
        compose = self.up / 'docker-compose.yml'
        custom = b'services: {}\r\n# keep this network\r\n'
        compose.write_bytes(custom)
        old_files = set(self.up.iterdir())
        replace = self.mod.os.replace

        def full_disk(src, dst):
            if Path(dst) == self.up / 'VERSION.txt':
                raise OSError('disk full')
            return replace(src, dst)

        with mock.patch.object(self.mod.os, 'replace', side_effect=full_disk):
            with self.assertRaisesRegex(RuntimeError, r'VERSION\.txt'):
                self.mod.update_upstream(self.rep)
        rebuild.assert_not_called()
        self.assertEqual(self._marker(), OLD_ID)
        self.assertEqual((self.up / 'VERSION.txt').read_bytes(), b'old\n')
        self.assertEqual(compose.read_bytes(), custom)
        self.assertEqual(set(self.up.iterdir()), old_files)
        self.mod.update_upstream(self.rep)
        self.assertEqual(self._marker(), NEW_ID)
        self.assertEqual((self.up / 'VERSION.txt').read_bytes(), b'new\n')
        self.assertEqual(compose.read_bytes(), custom)
        self.mod.update_upstream(self.rep)
        rebuild.assert_called_once()

    def test_source_id_with_missing_compose_is_incomplete(self) -> None:
        rebuild = mock.Mock(return_value=True)
        self._wire(rebuild)
        (self.bundle / 'docker-compose.yml').unlink()
        with self.assertRaisesRegex(RuntimeError, 'docker-compose.yml'):
            self.mod.update_upstream(self.rep)
        rebuild.assert_not_called()
        self.assertEqual(self._marker(), OLD_ID)

    def test_sync_does_not_follow_script_directory_into_user_data(self) -> None:
        rebuild = mock.Mock(return_value=True)
        self._wire(rebuild)
        data = self.up / 'data'
        data.mkdir()
        (data / 'helper.py').write_bytes(b'preserve')
        (self.bundle / 'scripts').mkdir()
        (self.bundle / 'scripts' / 'helper.py').write_bytes(b'new')
        try:
            (self.up / 'scripts').symlink_to(data, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f'无法在临时目录创建链接 {exc}')
        with self.assertRaisesRegex(RuntimeError, 'helper.py'):
            self.mod.update_upstream(self.rep)
        rebuild.assert_not_called()
        self.assertEqual((data / 'helper.py').read_bytes(), b'preserve')
        self.assertEqual(self._marker(), OLD_ID)

    def test_unreadable_user_compose_never_overwritten(self) -> None:
        rebuild = mock.Mock(return_value=True)
        self._wire(rebuild)
        compose = self.up / 'docker-compose.yml'
        compose.write_bytes(b'services: {}\n# custom\n')
        read = Path.read_bytes

        def deny(path, *args, **kwargs):
            if path == compose:
                raise PermissionError('read denied')
            return read(path, *args, **kwargs)

        with mock.patch.object(Path, 'read_bytes', deny):
            with self.assertRaisesRegex(RuntimeError, 'docker-compose.yml'):
                self.mod.update_upstream(self.rep)
        rebuild.assert_not_called()
        self.assertEqual(compose.read_bytes(), b'services: {}\n# custom\n')
        self.assertEqual(self._marker(), OLD_ID)

    def test_marker_kept_when_rebuild_raises(self) -> None:
        """构建失败（IO 打满 / 被重启打断）时标识保持旧值，交给界面提示不一致。"""
        def boom(rep):
            self.rebuild_calls.append(1)
            raise RuntimeError('上游重建失败')

        self._wire(boom)
        with self.assertRaises(RuntimeError):
            self.mod.update_upstream(self.rep)
        self.assertEqual(self._marker(), OLD_ID, '重建失败却提前落盘了新标识')
        self.assertIn('容器仍是旧版本', self.rep.levels('error'))

    def test_marker_kept_when_rebuild_skipped(self) -> None:
        """跳过重建（docker 不可用 / auths 没挂载卷）同样不能写新标识。"""
        self._wire(lambda rep: False)
        self.mod.update_upstream(self.rep)
        self.assertEqual(self._marker(), OLD_ID, '没重建却写了新标识')
        self.assertIn('未重建', self.rep.levels('warn'))

    def test_retry_after_failed_rebuild_rebuilds_again(self) -> None:
        """上次「源码已同步、重建失败」：重试时源码没变，但必须重建，不能只补标记。"""
        self._wire(lambda rep: False)
        self.mod.update_upstream(self.rep)          # 第一次：重建被跳过
        self.assertEqual(self._marker(), OLD_ID)

        def ok(rep):
            self.rebuild_calls.append(1)
            return True

        self.mod.rebuild_upstream = ok  # type: ignore[assignment]
        self.rep = _Rep()
        self.mod.update_upstream(self.rep)
        self.assertEqual(self.rebuild_calls, [1], '重试时只补写标记、没有重建容器')
        self.assertEqual(self._marker(), NEW_ID)

    def test_already_synced_is_noop(self) -> None:
        """源码与标识都已是包内那份：不重建、不改标识（每次更新都白等一次构建）。"""
        (self.up / 'VERSION.txt').write_bytes(b'new\n')
        (self.up / '.upstream-id').write_bytes(NEW_ID.encode() + b'\n')
        self._wire(lambda rep: self.rebuild_calls.append(1))
        self.mod.update_upstream(self.rep)
        self.assertEqual(self.rebuild_calls, [])
        self.assertIn('无需重建', self.rep.text())
        self.assertEqual(self._marker(), NEW_ID)

    def test_marker_write_failure_is_reported(self) -> None:
        """标记写不进去要单独报错（issue #240：目录不是持久化挂载 / 无写权限）。"""
        with mock.patch.object(self.mod.os, 'replace', side_effect=OSError('read-only')):
            ok = self.mod._write_upstream_marker(self.bundle, self.rep)
        self.assertFalse(ok)
        self.assertEqual(self._marker(), OLD_ID)
        self.assertFalse(list(self.up.glob('.wb-sync-*')))
        self.assertIn('上游标识写入失败', self.rep.levels('error'))

    def test_marker_missing_in_package_is_tolerated(self) -> None:
        """包里没带 `.upstream-id`（老包）时不做任何事、也不报错。"""
        (self.bundle / '.upstream-id').unlink()
        self.assertTrue(self.mod._write_upstream_marker(self.bundle, self.rep))
        self.assertEqual(self._marker(), OLD_ID)


class RebuildResultTest(unittest.TestCase):
    """`rebuild_upstream` 的返回值决定要不要落标记，边界必须钉死。"""

    def setUp(self) -> None:
        self.mod = _load()
        self.rep = _Rep()
        self.run_calls: list[list[str]] = []

    def _patch(self, ids=('old-container-id', 'new-container-id'), *,
               persisted=True, unusable=''):
        seq = list(ids)

        def fake_run(cmd, **kw):
            self.run_calls.append(list(cmd))
            return 0, ''

        patches = [
            mock.patch.object(self.mod, '_docker_unusable_hint', return_value=unusable),
            mock.patch.object(self.mod, '_missing_copy_sources', return_value=[]),
            mock.patch.object(self.mod, '_compose_cmd', return_value=['docker', 'compose']),
            mock.patch.object(self.mod, 'run', side_effect=fake_run),
            mock.patch.object(self.mod, 'wait_upstream_ready'),
            mock.patch.object(self.mod, '_container_id',
                              side_effect=lambda name: seq.pop(0) if seq else ''),
            mock.patch.object(self.mod, '_auths_persisted', return_value=persisted),
            mock.patch.object(self.mod, '_warn_build_resources'),
            mock.patch.object(self.mod.shutil, 'disk_usage',
                              side_effect=lambda _p: mock.Mock(free=10 * 1024 ** 3)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _stage_release(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.mod.UPSTREAM_DIR = root / 'installed'
        for directory, version in ((self.mod.UPSTREAM_DIR, OLD_ID), (root / 'upstream', NEW_ID)):
            directory.mkdir()
            (directory / 'docker-compose.yml').write_bytes(b'services: {}\n')
            (directory / '.upstream-id').write_text(version, encoding='utf-8')
        self.mod.WB2API_MODE = 'docker'
        self.mod.STATUS_FILE = root / 'update-status.json'
        self.mod._release_root = mock.Mock(return_value=(root, {}))
        self.mod._clear_version_cache = mock.Mock()
        self.mod.update_manager = mock.Mock()

    def test_unconfirmed_start_leaves_previous_marker_and_retry_rebuilds(self) -> None:
        self._patch(ids=('old', 'crashed', 'crashed', 'running'))
        self._stage_release()
        self.mod.wait_upstream_ready.side_effect = [False, True]
        with self.assertRaisesRegex(RuntimeError, '启动'):
            self.mod.update_upstream(self.rep)
        self.assertEqual(self.mod._upstream_marker(self.mod.UPSTREAM_DIR), OLD_ID)
        self.mod.update_upstream(self.rep)
        self.assertEqual(self.mod._upstream_marker(self.mod.UPSTREAM_DIR), NEW_ID)
        self.mod.update_upstream(self.rep)
        self.assertEqual(len(self.run_calls), 2)

    def test_failed_start_cannot_finish_successfully_or_rebuild_twice(self) -> None:
        self._patch(ids=('old', 'crashed', 'crashed', 'crashed-again'))
        self._stage_release()
        self.mod.wait_upstream_ready.return_value = False
        for target in ('both', 'upstream'):
            with self.subTest(target=target), mock.patch.object(sys, 'argv', ['update.py', '--target', target]):
                self.assertEqual(self.mod.main(), 1)
                state = json.loads(self.mod.STATUS_FILE.read_text(encoding='utf-8'))
                self.assertFalse(state['ok'])
                self.assertFalse(state['running'])
                self.assertEqual(self.mod._upstream_marker(self.mod.UPSTREAM_DIR), OLD_ID)
        self.mod.update_manager.assert_not_called()
        self.assertEqual(len(self.run_calls), 2)

    def test_skipped_rebuild_still_allows_manager_update(self) -> None:
        self._patch(persisted=False)
        self._stage_release()
        for reason in ('没有 Docker 权限', ''):  # 第二轮检查账号目录没有持久化的情形。
            self.mod._docker_unusable_hint.return_value = reason
            self.mod.update_manager.reset_mock()
            with self.subTest(reason=reason), mock.patch.object(sys, 'argv', ['update.py', '--target', 'both']):
                # 管理端仍可升级，但明确要求更新两者时不能把跳过上游报成成功。
                self.assertEqual(self.mod.main(), 1)
                state = json.loads(self.mod.STATUS_FILE.read_text(encoding='utf-8'))
                self.assertFalse(state['ok'])
                self.assertTrue(state['upstream_pending'])
                self.assertEqual(self.mod._upstream_marker(self.mod.UPSTREAM_DIR), OLD_ID)
                self.mod.update_manager.assert_called_once()
        self.mod.wait_upstream_ready.assert_not_called()
        self.assertEqual(self.run_calls, [])

    def test_success_returns_true(self) -> None:
        self._patch()
        self.assertTrue(self.mod.rebuild_upstream(self.rep))

    def test_docker_unusable_returns_false(self) -> None:
        self._patch(unusable='没有 docker.sock 权限')
        self.assertFalse(self.mod.rebuild_upstream(self.rep))

    def test_auths_not_persisted_returns_false(self) -> None:
        self._patch(persisted=False)
        self.assertFalse(self.mod.rebuild_upstream(self.rep))

    def test_container_not_replaced_returns_false(self) -> None:
        """compose 返回 0 却沿用旧容器（#334）：跑着的不是新代码，不能算成功。"""
        self._patch(ids=('same-id-123456789', 'same-id-123456789'))
        self.assertFalse(self.mod.rebuild_upstream(self.rep))
        self.assertIn('未变化', self.rep.text())

    def test_unknown_container_id_counts_as_success(self) -> None:
        """读不到容器 ID 时不能把成功的重建判成失败（会白落一次标记）。"""
        self._patch(ids=('', ''))
        self.assertTrue(self.mod.rebuild_upstream(self.rep))


class GatewayReadinessTest(unittest.TestCase):
    """#623 进程是否已启动与账号池能否立即接单是两个不同的判断。"""

    def setUp(self) -> None:
        self.mod = _load()
        self.rep = _Rep()
        self.enterContext(mock.patch.object(self.mod.time, 'sleep'))

    def test_health_requires_gateway_response_without_redirect(self) -> None:
        live = b'{"service":"workbuddy2api","healthy":1,"total":2}'
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                seen.append(self.path)
                status, service, body = self.server.fixture
                if self.path == '/landing':
                    status, service, body = 200, 'workbuddy2api', live
                self.send_response(status)
                if status == 302:
                    self.send_header('Location', '/landing')
                if service:
                    self.send_header('X-Service', service)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f'http://127.0.0.1:{server.server_port}/healthz'
                for status, service, body, expected in [
                    (200, 'workbuddy2api', live, 200),
                    (200, '', b'{"healthy":1,"total":2}', 200),
                    (503, 'workbuddy2api', b'{"service":"workbuddy2api","total":0,"healthy":0}', 503),
                    (503, '', live, 503),  # 反代可能移除 X-Service，在途占满时仍有 healthy 账号。
                    (503, '', b'{"healthy":0,"total":0}', None),
                    (503, '', b'{"error":"unavailable"}', None),
                    (503, 'workbuddy2api', b'{"service":"workbuddy2api","healthy":3,"total":2}', None),
                    (503, 'workbuddy2api', b'{"service":"workbuddy2api","healthy":false,"total":0}', None),
                    (200, '', b'<html>Login</html>', None),
                    (200, 'another-service', live, None),
                    (200, '', b'{"service":"other","healthy":1,"total":2}', None),
                    (200, '', b'{"healthy":0,"healthy":1,"total":2}', None),
                    (200, '', live + b' ' * 4096, None),
                    (302, '', b'', None),
                    (502, 'workbuddy2api', live, None),
                ]:
                    with self.subTest(status=status, service=service, body=body[:80]):
                        server.fixture = status, service, body
                        self.assertEqual(self.mod.wait_health(url, 1, self.rep), expected)
                self.assertNotIn('/landing', seen)
            finally:
                server.shutdown()
                thread.join(3)

    def test_probe_failure_retries_then_stops_without_sensitive_details(self) -> None:
        opener = mock.Mock()
        opener.open.side_effect = [ConnectionRefusedError('private-id'), TimeoutError('private-id')]
        with mock.patch.object(self.mod, '_probe_opener', return_value=opener):
            self.assertFalse(self.mod.wait_health('http://localhost/healthz', 2, self.rep))
        self.assertEqual(opener.open.call_count, 2)
        self.assertNotIn('private-id', self.rep.text())

    def test_started_but_unservable_is_not_a_startup_failure(self) -> None:
        with mock.patch.object(self.mod, 'wait_health', return_value=503):
            self.assertTrue(self.mod.wait_upstream_ready(self.rep))
        self.assertIn('无法接单', self.rep.levels('warn'))
        self.assertNotIn('上游已就绪', self.rep.text())


class BuildResourceWarningTest(unittest.TestCase):
    """构建前预检：内存 / 磁盘余量 / 当前 iowait，只警告不阻断。"""

    def setUp(self) -> None:
        self.mod = _load()
        self._tmp = tempfile.TemporaryDirectory()
        self.mod.UPSTREAM_DIR = Path(self._tmp.name)
        self.rep = _Rep()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _warn(self, mem_kb=2_000_000, free_gb=10.0, iowait=1.0, disk_error=False):
        disk = mock.Mock(free=int(free_gb * 1024 ** 3))
        patches = [
            mock.patch.object(self.mod, '_mem_available_kb', return_value=mem_kb),
            mock.patch.object(self.mod, '_iowait_percent', return_value=iowait),
            mock.patch.object(self.mod.shutil, 'disk_usage',
                              side_effect=(OSError('no such dir') if disk_error
                                           else None),
                              return_value=None if disk_error else disk),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.mod._warn_build_resources(self.rep)
        return self.rep.levels('warn')

    def test_no_warning_on_healthy_host(self) -> None:
        self.assertEqual(self._warn(), '')

    def test_warns_on_low_memory(self) -> None:
        out = self._warn(mem_kb=200 * 1024)
        self.assertIn('可用内存', out)
        self.assertIn('镜像模式', out, '必须给出低配机可执行的替代路径')

    def test_warns_on_low_disk(self) -> None:
        out = self._warn(free_gb=1.5)
        self.assertIn('磁盘余量', out)

    def test_warns_on_busy_io(self) -> None:
        """现场机器内存 73%、swap 为 0，真正拖死它的是 iowait：必须单独报出来。"""
        out = self._warn(iowait=85.0)
        self.assertIn('磁盘 IO 等待 85%', out)
        self.assertIn('#526', out)

    def test_unknown_values_do_not_crash_or_warn(self) -> None:
        """容器里 /proc 不全、目录还不存在时：不报错，也不误报。"""
        self.assertEqual(self._warn(mem_kb=0, iowait=None, disk_error=True), '')

    def test_iowait_percent_uses_deltas(self) -> None:
        """占比看的是两次采样之间的增量，不是开机以来的平均值。"""
        seq = [(1000, 10), (2000, 110)]        # Δtotal=1000，Δiowait=100 → 10%
        with mock.patch.object(self.mod, '_cpu_times', side_effect=seq), \
                mock.patch.object(self.mod.time, 'sleep'):
            self.assertAlmostEqual(self.mod._iowait_percent(), 10.0, places=3)

    def test_iowait_percent_rejects_bad_samples(self) -> None:
        with mock.patch.object(self.mod, '_cpu_times',
                               side_effect=[None, None]), \
                mock.patch.object(self.mod.time, 'sleep'):
            self.assertIsNone(self.mod._iowait_percent())
        # 计数器没动（/proc/stat 读不到变化）→ 不知道，不当作「不忙」
        with mock.patch.object(self.mod, '_cpu_times',
                               side_effect=[(100, 5), (100, 5)]), \
                mock.patch.object(self.mod.time, 'sleep'):
            self.assertIsNone(self.mod._iowait_percent())


if __name__ == '__main__':
    unittest.main()
