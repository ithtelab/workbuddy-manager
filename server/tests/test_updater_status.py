"""更新状态判定的回归测试。

背景：管理端更新最后一步是 `systemctl restart`，而 systemd 默认
KillMode=control-group 会把更新进程（连同一个 cgroup 里的所有进程）一起终止。
旧逻辑一看到「标记运行中但进程没了」就判为「异常中断」，
于是更新明明成功、界面却显示「更新未完成」。

这里覆盖两条判定证据：
  1. 状态里记了目标版本，且已部署版本等于它
  2. 日志里出现「管理端已更新到 X，重启服务以生效」且 X 等于已部署版本

运行：python -m unittest discover -s server/tests -t . -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server.services import updater  # noqa: E402


class UpdateLanded(unittest.TestCase):
    def setUp(self) -> None:
        self._orig = updater.current_version

    def tearDown(self) -> None:
        updater.current_version = self._orig

    def _at(self, version: str) -> None:
        updater.current_version = lambda: version  # type: ignore[assignment]

    def test_target_version_matches(self) -> None:
        self._at('v1.0.5')
        self.assertTrue(updater._update_landed({'target_version': '1.0.5', 'logs': []}))

    def test_target_version_mismatch(self) -> None:
        self._at('v1.0.4')
        self.assertFalse(updater._update_landed({'target_version': '1.0.5', 'logs': []}))

    def test_legacy_worker_without_target_version_uses_log(self) -> None:
        """旧版脚本不写 target_version，靠日志行兜底（过渡兼容）。"""
        self._at('v1.0.5')
        status = {
            'target_version': '',
            'logs': [
                {'text': '== 更新管理端 =='},
                {'text': '管理端已更新到 v1.0.5，重启服务以生效'},
                {'text': '$ systemctl restart workbuddy-web'},
            ],
        }
        self.assertTrue(updater._update_landed(status))

    def test_log_version_does_not_match_current(self) -> None:
        """日志说更新到了 X，但磁盘上还是旧版本 → 仍算失败。"""
        self._at('v1.0.4')
        status = {
            'logs': [{'text': '管理端已更新到 v1.0.5，重启服务以生效'}],
        }
        self.assertFalse(updater._update_landed(status))

    def test_no_evidence_is_failure(self) -> None:
        self._at('v1.0.4')
        self.assertFalse(updater._update_landed({'logs': []}))


class PendingRestart(unittest.TestCase):
    """#595：更新后旧进程仍提供轮询，磁盘版本和运行版本需要分别判断。"""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.marker = self.root / '.version'
        self.marker.write_text('v2.0.0\n', encoding='utf-8')
        (self.root / 'server').mkdir()
        (self.root / 'server' / 'main.py').write_text("    version='2.0.0',\n", encoding='utf-8')
        self.enterContext(mock.patch.object(updater.config, 'ROOT', self.root))
        self.enterContext(mock.patch.object(updater, 'STATUS_FILE', self.root / 'status.json'))
        self.enterContext(mock.patch.object(updater, 'LOCK_FILE', self.root / 'update.lock'))
        self.enterContext(mock.patch.object(updater, '_running_upstream_id', return_value=''))
        self.enterContext(mock.patch.object(updater, 'can_control_docker', return_value=False))
        updater.STATUS_FILE.write_text(json.dumps({
            'running': False, 'ok': True, 'restart_required': True,
            'target_version': '2.0.0', 'restart_requested_at': 100.5,
        }), encoding='utf-8')

    def test_polling_old_process_preserves_installed_marker(self) -> None:
        with mock.patch.object(updater, '_LOADED_AT', 100.0), \
                mock.patch.object(updater, '_app_version', return_value='1.0.0'):
            status = updater.read_status()
        self.assertEqual(status['version'], 'v1.0.0')
        self.assertTrue(status['restart_required'])
        self.assertEqual(self.marker.read_text().strip(), 'v2.0.0')

    def test_only_new_process_running_target_clears_pending_restart(self) -> None:
        with mock.patch.object(updater, '_app_version', return_value='2.0.0'):
            with mock.patch.object(updater, '_LOADED_AT', 100.0):
                self.assertTrue(updater.read_status()['restart_required'], '同版本重装仍须重启')
            with mock.patch.object(updater, '_LOADED_AT', 101.0):
                status = updater.read_status()
                self.assertFalse(status['restart_required'])
                self.assertIn('服务已重启', status['step'])

    def test_successful_command_does_not_prove_old_service_reloaded(self) -> None:
        state = json.loads(updater.STATUS_FILE.read_text(encoding='utf-8'))
        state.update(restart_required=False, step='更新完成（服务已重启）')
        updater.STATUS_FILE.write_text(json.dumps(state), encoding='utf-8')
        with mock.patch.object(updater, '_LOADED_AT', 100.0), \
             mock.patch.object(updater, '_app_version', return_value='1.0.0'):
            self.assertTrue(updater.read_status()['restart_required'])

    def test_started_from_wrong_directory_does_not_report_success(self) -> None:
        with mock.patch.object(updater, '_LOADED_AT', 102.0), \
                mock.patch.object(updater, '_app_version', return_value='1.0.0'), \
                mock.patch.object(updater.config, 'WB2API_MODE', 'native'):
            status = updater.read_status()
        self.assertFalse(status['ok'])
        self.assertFalse(status['restart_required'])
        self.assertTrue(status['version_mismatch'])
        self.assertTrue(status['upstream_self_managed'])
        self.assertIn('启动目录', status['step'])

    def test_legacy_only_missing_systemctl_can_recover_after_manual_restart(self) -> None:
        # v2.13.1 更新器在重启前已写过一次 ok=true，但收尾又落成失败。
        rows = [
            {'level': 'info', 'text': '管理端已更新到 v2.0.0，重启服务以生效'},
            {'level': 'info', 'text': '$ systemctl restart workbuddy-web'},
            {'level': 'error', 'text': "命令不存在: [Errno 2] No such file or directory: 'systemctl'"},
            {'level': 'error', 'text': '更新失败：重启服务失败（systemctl 返回 127）。新代码已就位，'
                                       '请在服务器上手动执行：systemctl restart workbuddy-web'},
            {'level': 'info', 'text': '更新未完成，请检查上方日志'},
        ]
        state = {'running': False, 'ok': False, 'target': 'manager', 'finished_at': 100,
                 'target_version': '2.0.0', 'logs': rows}

        def read(logs, version='2.0.0', loaded=101):
            updater.STATUS_FILE.write_text(json.dumps({**state, 'logs': logs}), encoding='utf-8')
            with mock.patch.object(updater, '_LOADED_AT', loaded), \
                 mock.patch.object(updater, '_app_version', return_value=version):
                return updater.read_status()

        status = read(rows)
        self.assertTrue(status['ok'])
        self.assertEqual(status['logs'], rows)
        self.assertFalse(read(rows, version='1.0.0')['ok'])
        self.assertFalse(read(rows, loaded=99)['ok'])
        self.assertFalse(read(rows[1:])['ok'])
        self.assertFalse(read([{'level': 'error', 'text': '安装失败'}, *rows])['ok'])
        self.assertFalse(read([*rows[:3], {'level': 'error', 'text':
                              rows[3]['text'].replace('127', '1')}, rows[-1]])['ok'])

    def test_stale_marker_still_heals_when_loaded_code_matches_disk(self) -> None:
        self.marker.write_text('v1.0.0\n', encoding='utf-8')
        with mock.patch.object(updater, '_app_version', return_value='2.0.0'):
            self.assertEqual(updater.current_version(), 'v2.0.0')
        self.assertEqual(self.marker.read_text().strip(), 'v2.0.0')


class VersionCompare(unittest.TestCase):
    """版本比较必须是「严格更新」，否则回滚场景会冒出降级提示。

    真实事故：更新到 v1.0.5 后，6 小时缓存里还存着 v1.0.4，
    旧逻辑用「不相等」判断，于是界面显示「管理端：v1.0.5 → v1.0.4」。
    """

    def test_newer_detected(self) -> None:
        for remote, current in [
            ('v1.0.5', 'v1.0.4'),
            ('1.0.10', '1.0.9'),   # 数字段按数值比，不能按字符串
            ('v1.1.0', 'v1.0.99'),
            ('v2.0.0', 'v1.99.99'),
            ('v1.0.1', 'v1.0'),
        ]:
            self.assertTrue(updater._version_newer(remote, current), f'{remote} > {current}')

    def test_equal_is_not_an_update(self) -> None:
        for a, b in [('v1.0.5', '1.0.5'), ('1.0.5', 'v1.0.5'), ('v1.0', 'v1.0.0')]:
            self.assertFalse(updater._version_newer(a, b), f'{a} == {b}')

    def test_older_is_not_an_update(self) -> None:
        """降级（当前版本领先于远端）不能提示更新——这就是本次事故。"""
        for remote, current in [
            ('v1.0.4', 'v1.0.5'),
            ('v1.0.9', 'v1.0.10'),
            ('v1.0', 'v1.1'),
        ]:
            self.assertFalse(updater._version_newer(remote, current), f'{remote} < {current}')

    def test_unparseable_never_claims_update(self) -> None:
        self.assertFalse(updater._version_newer('latest', 'v1.0.5'))
        self.assertFalse(updater._version_newer('v1.0.5', 'unknown'))
        self.assertFalse(updater._version_newer('', 'v1.0.5'))

    def test_prerelease_suffix_ignored(self) -> None:
        self.assertTrue(updater._version_newer('v1.0.6-rc1', 'v1.0.5'))
        self.assertFalse(updater._version_newer('v1.0.5-rc1', 'v1.0.5'))


class RemoteCheckOnlyManager(unittest.TestCase):
    """上游随包分发后，版本检测不能再请求外部上游仓库。"""

    def test_only_manager_release_is_queried(self) -> None:
        calls: list[str] = []

        def fake_gh(url: str):
            calls.append(url)
            return {'tag_name': 'v9.9.9', 'html_url': '',
                    'assets': [{'name': 'x.tar.gz'}], 'body': ''}

        with mock.patch.object(updater, '_gh_get', side_effect=fake_gh):
            out = updater._fetch_remote_versions()

        self.assertEqual(out['manager']['latest'], 'v9.9.9')
        self.assertNotIn('upstream', out, '不应再有独立的上游版本结果')
        self.assertTrue(calls)
        self.assertTrue(all('workbuddy-manager' in url for url in calls),
                        f'版本检测请求了非管理端仓库：{calls}')


class CanControlDockerAndIsRunningTests(unittest.TestCase):
    """非 docker 模式不探测 docker CLI，is_running 不触发 docker 探测。"""

    def setUp(self) -> None:
        self._orig_mode = updater.config.WB2API_MODE
        self._orig_cache = updater._docker_ok_cache
        updater._docker_ok_cache = None

    def tearDown(self) -> None:
        updater.config.WB2API_MODE = self._orig_mode
        updater._docker_ok_cache = self._orig_cache

    def test_non_docker_modes_skip_docker_info(self) -> None:
        for mode in ('native', 'systemd'):
            updater.config.WB2API_MODE = mode
            updater._docker_ok_cache = None
            with mock.patch.object(updater.subprocess, 'run') as run:
                self.assertFalse(updater.can_control_docker(), f'{mode} 模式不应声称可控 docker')
            run.assert_not_called()

    def test_docker_mode_probes_docker_info(self) -> None:
        updater.config.WB2API_MODE = 'docker'
        proc = mock.Mock(returncode=0)
        with mock.patch.object(updater.subprocess, 'run', return_value=proc) as run:
            self.assertTrue(updater.can_control_docker())
        run.assert_called_once()

    def test_is_running_lightweight_without_docker_probe(self) -> None:
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            status_file = Path(tmp) / 'update-status.json'
            with mock.patch.object(updater, 'STATUS_FILE', status_file), \
                 mock.patch.object(updater, '_lock_active', return_value=False), \
                 mock.patch.object(updater, 'can_control_docker') as probe_docker:
                self.assertFalse(updater.is_running())

                status_file.write_text(json.dumps({'running': True, 'pid': 12345}), encoding='utf-8')
                with mock.patch.object(updater, '_pid_alive', return_value=True):
                    self.assertTrue(updater.is_running())
                with mock.patch.object(updater, '_pid_alive', return_value=False):
                    self.assertFalse(updater.is_running())
            probe_docker.assert_not_called()


if __name__ == '__main__':
    unittest.main()
