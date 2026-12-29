"""#620 出口检测使用回环代理或内存传输，不向真实线路和第三方发送请求。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest import mock

import httpx

from server import config, db
from server.services import proxyroutes as pr
from server.tests.test_proxy_routes_api import _Base

EXIT = {'ok': True, 'ms': 32, 'exit_ip': '192.0.2.41', 'country': 'JP',
        'city': 'Tokyo', 'org': 'AS64500 Example'}
SECOND = {**EXIT, 'exit_ip': '198.51.100.7', 'country': 'US', 'city': 'Seattle'}


class ExitHistoryTest(_Base):
    def _listing(self, name='px-a'):
        response = self.client.get('/api/proxy-routes')
        self.assertEqual(response.status_code, 200)
        return next(row['probe'] for row in response.json()['routes'] if row['name'] == name)

    def test_real_loopback_proxy_survives_restart_and_failure_replaces_success(self):
        calls = []

        class Proxy(BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append(self.path)
                self.send_response(200 if len(calls) == 1 else 407)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps({**EXIT, 'ip': EXIT['exit_ip'],
                                             'extra': 'private response data'}).encode())

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(('127.0.0.1', 0), Proxy) as httpd:
            worker = Thread(target=httpd.serve_forever, args=(0.01,), daemon=True)
            worker.start()
            try:
                pr.upsert('px-a', f'http://tester:proxy-secret@127.0.0.1:{httpd.server_port}')
                target = 'http://127.0.0.1:1/test'
                with mock.patch.object(config, 'PROXY_PROBE_URL', target):
                    result = self.client.post('/api/proxy-routes/probe', json={'name': ' px-a '})
                    self.assertEqual(result.status_code, 200, result.text)
                    probe = result.json()
                    self.assertEqual(calls, [target])
                    self.assertTrue(probe['ok'])
                    self.assertEqual(probe['exit_info'], 'JP · Tokyo · AS64500 Example')
                    self.assertEqual(probe['exit_ip'], EXIT['exit_ip'])
                    self.assertEqual(probe['country'], 'JP')
                    self.assertGreater(probe['at'], 0)
                    self.assertGreaterEqual(probe['ms'], 0)
                    self.assertFalse(set(probe) & {'_source', '_started', '_pending', 'extra'})
                    self._close_db()
                    self.assertEqual(self._listing(), probe)
                    stored = str(db.get_setting('proxy_health'))
                    for secret in ('proxy-secret', 'tester', 'private response data'):
                        self.assertNotIn(secret, stored)
                    failure = self.client.post('/api/proxy-routes/probe', json={'name': 'px-a'}).json()
                    self.assertFalse(failure['ok'])
                    self.assertIn('407', failure['error'])
                    self.assertEqual(self._listing(), failure)
                    self.assertFalse(set(failure) & {'country', 'city', 'org', 'exit_ip', 'exit_info'})
                    self.assertNotIn('Tokyo', str(db.get_setting('proxy_health')))
            finally:
                httpd.shutdown()
                worker.join(2)

    def test_no_credentials_in_proxy_exceptions_or_metadata(self):
        with mock.patch.object(httpx, 'AsyncClient', side_effect=httpx.ProxyError(
                '407 proxy authentication required socks5://user:secret@host:8080')):
            result = self.client.post('/api/proxy-routes/probe', json={'name': 'px-a'}).json()
        self.assertEqual(result['error'], 'ProxyError')
        self.assertIn('代理认证失败', result['hint'])
        self.assertNotIn('secret', str(db.get_setting('proxy_health')))
        self.assertNotIn('user', str(result))
        response = pr.record_probe('px-a', {**EXIT, 'country': 'x\ninjected',
                                            'org': 'http://user:secret@localhost:123',
                                            'city': 'org secret', 'unrelated': 'secret'})
        self.assertEqual(response['exit_info'], '')
        self.assertNotIn('secret', str(db.get_setting('proxy_health')))
        self.assertEqual(self._listing(), response)

    def test_probe_target_secrets_never_return_through_settings_or_exit_info(self):
        target = 'https://priv-user:p%40ss@check.invalid:8443/v1/ip?token=tok%2B123&k=other#frag'
        seen = []

        def fake_http(request):
            seen.append(request.url.params['token'])
            return httpx.Response(200, json={
                'ip': '192.0.2.8', 'country': 'JP', 'city': 'priv-user', 'org': 'AS42 tok+123',
            })

        with mock.patch.object(config, 'PROXY_PROBE_URL', target):
            displayed = self.client.get('/api/settings/proxy').json()['probe_url']
            self.assertEqual(displayed, 'https://check.invalid:8443/v1/ip')
            client = httpx.AsyncClient
            transport = httpx.MockTransport(fake_http)
            with mock.patch.object(httpx, 'AsyncClient', side_effect=lambda **kw: client(transport=transport)):
                result = self.client.post('/api/proxy-routes/probe', json={'name': 'px-a'}).json()
            self.assertEqual(seen, ['tok+123'])
            self.assertEqual(result['exit_info'], 'JP')
            self.assertEqual(self._listing(), result)
            self.assertEqual(config.PROXY_PROBE_URL, target)
            raw = str(db.get_setting('proxy_health'))
            for secret in ('priv-user', 'tok+123', 'p@ss', 'other', 'frag'):
                self.assertNotIn(secret, raw)
            reflected = pr.record_probe('px-a', {**EXIT, 'city': 'tok%2B123', 'org': 'other'})
            self.assertEqual(reflected['exit_info'], 'JP')

    def test_probe_url_display_preserves_safe_paths_and_rejects_secret_paths(self):
        for target, expected in (
            ('https://ipinfo.io/json', 'https://ipinfo.io/json'),
            ('http://[::1]:9876/test', 'http://[::1]:9876/test'),
            ('https://example.invalid/check/token/abcdef', 'https://example.invalid'),
            ('https://example.invalid/%3Ftoken%3Dhidden', 'https://example.invalid'),
            ('https://invalid:port/private', ''), ('file:///tmp/test', ''),
        ):
            with self.subTest(target=target), mock.patch.object(config, 'PROXY_PROBE_URL', target):
                self.assertEqual(self.client.get('/api/settings/proxy').json()['probe_url'], expected)
                self.assertEqual(config.PROXY_PROBE_URL, target)

    def _probe_response(self, response):
        client = httpx.AsyncClient
        transport = httpx.MockTransport(lambda request: response)
        with mock.patch.object(httpx, 'AsyncClient', side_effect=lambda **kw: client(transport=transport)):
            return asyncio.run(pr.probe_route('px-a'))

    def test_default_target_requires_an_exit_ip_even_on_http_success(self):
        with mock.patch.object(config, 'PROXY_PROBE_URL', 'https://ipinfo.io/json'):
            for reply in (httpx.Response(200, html='<html>sign in</html>'),
                          httpx.Response(200, json={}),
                          httpx.Response(200, json={'country': 'JP'}),
                          httpx.Response(200, json={'ip': 'invalid', 'country': 'JP'})):
                result = self._probe_response(reply)
                self.assertFalse(result['ok'])
                self.assertNotIn('country', self._listing())
                self.assertFalse(self._listing()['ok'])

    @mock.patch.object(config, 'PROXY_PROBE_URL', 'https://health.invalid/ping')
    def test_custom_targets_and_invalid_fields(self):
        result = self._probe_response(httpx.Response(200, text='2001:db8::3\n'))
        self.assertEqual(result['exit_ip'], '2001:db8::3')
        self.assertFalse(result['country'])
        result = self._probe_response(httpx.Response(200, json={
            'query': '192.0.2.5', 'countryCode': 'FR', 'city': ['unsupported'], 'org': 'a' * 500}))
        self.assertEqual(result['exit_info'], 'FR')
        self.assertEqual(result['org'], '')
        invalid = self._probe_response(httpx.Response(200, json={'ip': 'fake', 'country': 'JP'}))
        self.assertFalse(invalid['ok'])
        self.assertFalse(invalid.get('exit_ip'))
        self.assertFalse(invalid.get('country'))
        self.assertFalse(self._probe_response(httpx.Response(200, json=[]))['ok'])
        failure = self._probe_response(httpx.Response(200, json={'status': 'fail', 'country': 'JP'}))
        self.assertFalse(failure['ok'])
        self.assertNotIn('country', failure)
        self.assertEqual(self._probe_response(httpx.Response(200, json={'country': 'JP'}))['country'], 'JP')
        self.assertTrue(self._probe_response(httpx.Response(200, text='ok'))['ok'])
        self.assertFalse(self._probe_response(httpx.Response(200, text='a' * 65537))['ok'])

    def test_route_updates_import_and_recreate(self):
        pr.record_probe('px-a', EXIT)
        pr.upsert('px-a', None, weight=41)
        self.assertEqual(self._listing()['country'], 'JP')
        pr.upsert('px-a', 'socks5://user:changed@eu.example.dev:10000')
        self.assertIsNone(self._listing())
        pr.record_probe('px-a', EXIT)
        pr.import_routes('px-a=http://fresh.invalid:8080')
        self.assertIsNone(self._listing())
        pr.record_probe('px-a', EXIT)
        pr.rename('px-a', 'renamed', auth_dir=self.auth_dir)
        self.assertIsNone(self._listing('renamed'))
        pr.record_probe('renamed', SECOND)
        pr.delete('renamed', auth_dir=self.auth_dir, clear_bindings=True)
        pr.upsert('renamed', 'http://fresh.invalid:8080')
        self.assertIsNone(self._listing('renamed'))

    def test_no_unverified_history_after_legacy_upgrade_or_external_edits(self):
        db.set_setting('proxy_health', {'px-a': {**EXIT, 'at': 1, 'error': 'legacy'}})
        self.assertIsNone(self._listing())
        pr.record_probe('px-a', EXIT)
        with mock.patch.object(config, 'PROXY_PROBE_URL', 'http://127.0.0.1:1/guest'):
            self.assertIsNone(self._listing())
        copy = self.root / 'other.json'
        copy.write_bytes(self.cfg.read_bytes())
        with mock.patch.object(config, 'UPSTREAM_CONFIG', copy):
            self.assertIsNone(self._listing())
        self.cfg.write_text(json.dumps({'proxies': {'px-a': 'http://other.invalid:8080'}}))
        self.assertIsNone(self._listing())

    def test_concurrent_distinct_routes_do_not_lose_results(self):
        names = [f'route-{n}' for n in range(12)]
        pr.import_routes('\n'.join(f'{name}=http://{name}.invalid:8080' for name in names))
        with ThreadPoolExecutor(max_workers=6) as workers:
            results = list(workers.map(lambda name: pr.record_probe(name, EXIT), names))
        self.assertEqual(pr.health(), dict(zip(names, results)))
        self.assertNotIn('_source', str(pr.health()))

    def test_pending_result_is_rejected_after_recreate_or_newer_probe(self):
        url, ticket = pr._begin_probe('px-a', False)
        pr.delete('px-a', auth_dir=self.auth_dir, clear_bindings=True)
        pr.upsert('px-a', url)
        with self.assertRaises(pr.RouteError) as conflict:
            pr.record_probe('px-a', EXIT, ticket=ticket)
        self.assertEqual(conflict.exception.status, 409)
        self.assertIsNone(self._listing())

        async def check():
            db.set_setting('proxy_probe_daily', True)
            ready, finish = asyncio.Event(), asyncio.Event()

            async def delayed(*args, **kwargs):
                if ready.is_set():
                    return SECOND
                ready.set()
                await finish.wait()
                return EXIT

            with mock.patch.object(pr, 'probe_url', delayed):
                first = asyncio.create_task(pr.probe_route('px-a', background=True))
                await asyncio.wait_for(ready.wait(), timeout=4)
                second = await pr.probe_route('px-a')
                self.assertEqual(second['country'], 'US')
                finish.set()
                with self.assertRaises(pr.RouteError) as stale:
                    await first
                self.assertEqual(stale.exception.status, 409)

        asyncio.run(check())
        self.assertEqual(self._listing()['country'], 'US')

    def test_background_guard_checks_enabled_pending_and_recent(self):
        with mock.patch.object(pr, 'probe_url', return_value=EXIT) as check:
            with self.assertRaises(pr.RouteError):
                asyncio.run(pr.probe_route('px-a', background=True))
            db.set_setting('proxy_probe_daily', True)
            pr.upsert('px-a', None, enabled=False)
            with self.assertRaises(pr.RouteError):
                asyncio.run(pr.probe_route('px-a', background=True))
            pr.upsert('px-a', None, enabled=True)
            pr._begin_probe('px-a', False)
            with self.assertRaises(pr.RouteError):
                asyncio.run(pr.probe_route('px-a', background=True))
            check.assert_not_awaited()
            table = db.get_setting('proxy_health')
            table['px-a']['_started'] = int(time.time()) - 75
            db.set_setting('proxy_health', table)
            asyncio.run(pr.probe_route('px-a', background=True))
            with self.assertRaises(pr.RouteError):
                asyncio.run(pr.probe_route('px-a', background=True))
            check.assert_awaited_once()
            asyncio.run(pr.probe_route('px-a'))
            self.assertEqual(check.await_count, 2)

    def test_failed_persistence_does_not_silently_report_success(self):
        with mock.patch.object(db, 'set_setting', side_effect=sqlite3.OperationalError('secret')):
            with mock.patch.object(pr, 'probe_url') as check:
                response = self.client.post('/api/proxy-routes/probe', json={'name': 'px-a'})
            check.assert_not_awaited()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('secret', response.text)
        self.assertFalse(db.connect().in_transaction)
        self.assertIsNone(self._listing())
