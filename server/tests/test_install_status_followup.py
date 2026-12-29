"""#623 安装尾段通过回环地址核对管理端和网关，不能把 HTTP 200 当成网关已就绪。"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import unittest


PANEL = b'{"service":"workbuddy-manager","ok":true}'
READY = b'{"service":"workbuddy-manager","upstream_ok":true,"extra":"private-text"}'
OFFLINE = b'{"service":"workbuddy-manager","upstream_ok":false}'


@unittest.skipUnless(shutil.which('bash') and shutil.which('curl'), '安装检查需要 Bash 和 curl')
class InstallerHealth(unittest.TestCase):
    def setUp(self):
        source = (Path(__file__).resolve().parents[2] / 'deploy/install.sh').read_text('utf-8')
        # 只运行最终探测，不启动服务或执行安装。两条路由都使用本机临时端口。
        self.script = ('set -euo pipefail\nok() { echo "OK $*"; }\nwarn() { echo "WARN $*"; }\n'
                       + source[source.index('panel_probe() {'):source.index('# ── 4. 完成')])
        self.hits = []
        self.responses = {}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(handler):
                self.hits.append(handler.path)
                status, body = self.responses[handler.path]
                if not status:
                    return  # 断开连接，模拟请求失败
                handler.send_response(status)
                if status == 302:
                    handler.send_header('Location', '/api/healthz')
                handler.send_header('Content-Length', str(len(body)))
                handler.end_headers()
                handler.wfile.write(body)

            def log_message(handler, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(server.shutdown)
        self.env = {k: v for k, v in os.environ.items()
                    if k.upper() in ('SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'COMSPEC', 'PATH')}
        self.env.update(PY=Path(sys.executable).as_posix(), MANAGER_PORT=str(server.server_port),
                        http_proxy='http://127.0.0.1:1')

    def probe(self, gateway, *, startup='', panel=PANEL):
        self.hits.clear()
        self.responses.update({'/api/healthz': (200, panel), '/healthz': gateway})
        result = subprocess.run([shutil.which('bash'), '--noprofile', '--norc', '-c', self.script],
                                env=dict(self.env, HEALTH_STATUS=startup), capture_output=True,
                                encoding='utf-8', timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('private-text', result.stdout + result.stderr)
        self.assertEqual(self.hits, ['/api/healthz', '/healthz'] if panel == PANEL else ['/api/healthz'])
        return result.stdout

    def test_ready_and_recovered_gateway(self):
        for startup in ('', '503'):
            result = self.probe((200, READY), startup=startup)
            self.assertIn('已连通上游', result)
            self.assertNotIn('WARN', result)

    def test_unavailable_and_previously_confirmed_empty_pool(self):
        for startup in ('', '200', '503'):
            result = self.probe((200, OFFLINE), startup=startup)
            self.assertNotIn('已连通上游', result)
            self.assertIn('启动时已响应' if startup == '503' else '上游暂不可用', result)

    def test_untrusted_gateway_responses_are_not_printed_or_accepted(self):
        for status, body in ((0, b''), (302, READY), (503, READY), (200, b'<html>private-text</html>'),
                             (200, READY.replace(b'manager', b'other')), (200, PANEL),
                             (200, READY.replace(b'true', b'1')), (200, READY.replace(b'true', b'"true"')),
                             (200, READY.replace(b'true', b'false,"upstream_ok":true')),
                             (200, READY + b' ' * 4096)):
            with self.subTest(status=status, size=len(body)):
                result = self.probe((status, body), startup='200')
                self.assertNotIn('已连通上游', result)
                self.assertIn('未能核实', result)

    def test_wrong_panel_service_does_not_probe_gateway(self):
        for panel in (b'{"ok":true}', b'<html>private-text</html>', PANEL.replace(b'true', b'false')):
            result = self.probe((200, READY), panel=panel)
            self.assertNotIn('已连通上游', result)
            self.assertIn('未能确认管理端', result)
