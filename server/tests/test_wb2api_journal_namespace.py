"""systemd journal namespace 下的上游日志读取（issue #516）。

跑 `LogNamespace=` 的部署里，`journalctl -u <unit>` 读默认 namespace 是空的；
面板必须先用 `systemctl show -p LogNamespace` 问出 namespace，再带
`--namespace` 查询。否则账号回填与任务日志会静默失效——看起来像上游没写日志。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

LINE = ('2026-12-03T19:29:00.123456+0000 workbuddy2api[812]: '
        '2026-12-03T19:29:00.123456789Z | #971 | 19:29:00 | deepseek-v4.1-flash '
        '| stream | 200 | uid=3a3a19b1 | TTFB=1083ms | tok=20 | 15.3tok/s | total=1.3s |')


class JournalNamespaceTest(unittest.TestCase):
    def setUp(self) -> None:
        from server.services import wb2api

        wb2api._JOURNAL_NS_CACHE.clear()

    def test_namespace_flag_is_added(self) -> None:
        from server.services import wb2api

        proc = mock.Mock(returncode=0, stdout=LINE + '\n', stderr='')
        with mock.patch.object(wb2api, '_journal_namespace', return_value='workbuddy'), \
                mock.patch('subprocess.run', return_value=proc) as run:
            lines = wb2api._journal_lines(100, timestamps=True)
        self.assertEqual(len(lines), 1, lines)
        cmd = run.call_args[0][0]
        self.assertIn('--namespace=workbuddy', cmd)

    def test_no_namespace_keeps_plain_query(self) -> None:
        from server.services import wb2api

        proc = mock.Mock(returncode=0, stdout=LINE + '\n', stderr='')
        with mock.patch.object(wb2api, '_journal_namespace', return_value=''), \
                mock.patch('subprocess.run', return_value=proc) as run:
            wb2api._journal_lines(100, timestamps=False)
        cmd = run.call_args[0][0]
        self.assertFalse(any(str(x).startswith('--namespace=') for x in cmd), cmd)

    def test_namespace_comes_from_systemctl_show(self) -> None:
        from server.services import wb2api

        proc = mock.Mock(returncode=0, stdout='workbuddy\n', stderr='')
        with mock.patch('subprocess.run', return_value=proc) as run:
            self.assertEqual(wb2api._journal_namespace(), 'workbuddy')
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[:2], ['systemctl', 'show'])
        self.assertIn('-p', cmd)
        self.assertIn('LogNamespace', cmd)

    def test_systemctl_failure_is_not_fatal(self) -> None:
        from server.services import wb2api

        with mock.patch('subprocess.run', side_effect=FileNotFoundError('systemctl')):
            self.assertEqual(wb2api._journal_namespace(), '')

    def test_journal_line_with_hostname_matches(self) -> None:
        """systemd 257 的 short-iso-precise 带主机名（issue #539），不能被丢弃。"""
        from server.services import wb2api

        hosted = '2026-12-16T06:21:07.520001+00:00 myhost ' + LINE.split(' ', 1)[1]
        proc = mock.Mock(returncode=0, stdout=hosted + '\n', stderr='')
        with mock.patch.object(wb2api, '_journal_namespace', return_value=''), \
                mock.patch('subprocess.run', return_value=proc):
            lines = wb2api._journal_lines(100, timestamps=True)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn('deepseek-v4.1-flash', lines[0])

    def test_systemd_prefers_redirected_chat_file(self) -> None:
        """unit 把 stdout 重定向到文件时，systemd 模式优先读该文件（issue #539）。"""
        from server import config
        from server.services import wb2api

        old = (config.WB2API_MODE, config.WB2API_CHAT_LOG_FILE)
        self.addCleanup(lambda: (setattr(config, 'WB2API_MODE', old[0]),
                                 setattr(config, 'WB2API_CHAT_LOG_FILE', old[1])))
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / 'chat.log'
            f.write_text(LINE + '\n', encoding='utf-8')
            config.WB2API_MODE = 'systemd'
            config.WB2API_CHAT_LOG_FILE = f
            with mock.patch.object(wb2api, '_journal_lines',
                                   side_effect=AssertionError('不该走 journalctl')):
                got = wb2api.read_container_logs(50, timestamps=True, path=f)
        self.assertEqual(len(got), 1, got)


if __name__ == '__main__':
    unittest.main()
