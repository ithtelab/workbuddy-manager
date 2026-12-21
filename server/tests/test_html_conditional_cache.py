"""HTML revalidation saves transfers while preserving updates and dynamic data."""
from __future__ import annotations

import hashlib
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from server import config


class HtmlConditionalCacheTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Load the real routes with a minimal static root, even without web/out.
        # Do not reload server.main or start its lifespan / background services.
        cls.mount_tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.mount_tmp.cleanup)
        mount_root = Path(cls.mount_tmp.name)
        (mount_root / '_next').mkdir()
        spec = importlib.util.spec_from_file_location(
            'server._html_cache_test_app', Path(__file__).resolve().parents[1] / 'main.py')
        assert spec is not None and spec.loader is not None
        cls.main = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.main
        cls.addClassCleanup(sys.modules.pop, spec.name, None)
        with mock.patch.object(config, 'STATIC_DIR', mount_root):
            spec.loader.exec_module(cls.main)

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.static = Path(self.tmp.name)
        (self.static / 'index.html').write_text('<html>home</html>', encoding='utf-8')
        (self.static / '404.html').write_text('<html>missing</html>', encoding='utf-8')
        for page in ('login', 'accounts'):
            directory = self.static / page
            directory.mkdir()
            (directory / 'index.html').write_text(f'<html>{page}</html>', encoding='utf-8')
            (directory / 'index.txt').write_text('flight-data', encoding='utf-8')
        patch = mock.patch.object(config, 'STATIC_DIR', self.static)
        patch.start()
        self.addCleanup(patch.stop)
        self.client = TestClient(self.main.app)
        self.addCleanup(self.client.close)

    def test_html_paths_revalidate_without_body(self) -> None:
        for path in ('/', '/index.html', '/login', '/login/', '/login/index.html', '/accounts'):
            with self.subTest(path=path):
                first = self.client.get(path)
                self.assertEqual(first.status_code, 200)
                self.assertTrue(first.content)
                second = self.client.get(path, headers={'If-None-Match': first.headers['etag']})
                self.assertEqual(second.status_code, 304)
                self.assertEqual(second.content, b'')
                self.assertEqual(second.headers['etag'], first.headers['etag'])
                self.assertEqual(second.headers['cache-control'], 'no-cache')
                self.assertNotIn('content-length', second.headers)

    def test_weak_list_and_wildcard_etags(self) -> None:
        etag = self.client.get('/login').headers['etag']
        for value in ('W/' + etag, '"different", W/' + etag, '*'):
            with self.subTest(value=value):
                response = self.client.get('/login', headers={'If-None-Match': value})
                self.assertEqual(response.status_code, 304)
                self.assertEqual(response.content, b'')

    def test_html_has_content_etag_and_no_last_modified(self) -> None:
        response = self.client.get('/accounts')
        expected = '"' + hashlib.md5(
            (self.static / 'accounts' / 'index.html').read_bytes(), usedforsecurity=False).hexdigest() + '"'
        self.assertEqual(response.headers['etag'], expected)
        # 发布包把 mtime 归一化成 1970，Last-Modified 不能当校验器用，故不下发。
        self.assertNotIn('last-modified', response.headers)

    def test_if_modified_since_alone_never_returns_304(self) -> None:
        for value in ('invalid-date', 'Thu, 01 Jan 1970 00:00:00 GMT', 'Mon, 21 Dec 2026 00:00:00 GMT'):
            with self.subTest(value=value):
                response = self.client.get('/login', headers={'If-Modified-Since': value})
                self.assertEqual(response.status_code, 200)
                self.assertIn('<html>login</html>', response.text)

    def test_mismatched_etag_returns_full_html(self) -> None:
        first = self.client.get('/login')
        response = self.client.get('/login', headers={
            'If-None-Match': '"old-version"',
            'If-Modified-Since': 'Thu, 01 Jan 1970 00:00:00 GMT',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, first.content)

    def test_updated_page_returns_new_html(self) -> None:
        first = self.client.get('/login')
        page = self.static / 'login' / 'index.html'
        old = page.stat()
        page.write_text('<html>updated login version</html>', encoding='utf-8')
        os.utime(page, (old.st_atime, old.st_mtime + 5))
        response = self.client.get('/login', headers={'If-None-Match': first.headers['etag']})
        self.assertEqual(response.status_code, 200)
        self.assertIn('updated login version', response.text)
        self.assertNotEqual(response.headers['etag'], first.headers['etag'])

    def test_same_size_same_mtime_update_is_not_304(self) -> None:
        """复现发布包升级场景：mtime 都是 1970，HTML 只换了等长的 chunk 哈希。"""
        page = self.static / 'accounts' / 'index.html'
        page.write_text('<html>chunk-aaaa.js</html>', encoding='utf-8')
        os.utime(page, (0, 0))
        first = self.client.get('/accounts')
        self.assertEqual(first.status_code, 200)
        # 新版本覆盖文件：内容变了，但字节数相同、mtime 仍是 1970。
        page.write_text('<html>chunk-bbbb.js</html>', encoding='utf-8')
        os.utime(page, (0, 0))
        self.assertEqual(page.stat().st_size, len('<html>chunk-aaaa.js</html>'))
        response = self.client.get('/accounts', headers={
            'If-None-Match': first.headers['etag'],
            'If-Modified-Since': 'Thu, 01 Jan 1970 00:00:00 GMT',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn('chunk-bbbb.js', response.text)
        self.assertNotEqual(response.headers['etag'], first.headers['etag'])
        # 内容没变时仍然返回 304（保留 PR #520 的优化）。
        again = self.client.get('/accounts', headers={'If-None-Match': response.headers['etag']})
        self.assertEqual(again.status_code, 304)
        self.assertEqual(again.content, b'')

    def test_304_retains_security_headers(self) -> None:
        first = self.client.get('/login')
        response = self.client.get('/login', headers={'If-None-Match': first.headers['etag']})
        self.assertEqual(response.status_code, 304)
        for name in ('x-content-type-options', 'x-frame-options', 'referrer-policy',
                     'permissions-policy', 'content-security-policy'):
            self.assertEqual(response.headers[name], first.headers[name])

    def test_missing_page_never_becomes_304(self) -> None:
        response = self.client.get('/missing-page', headers={'If-None-Match': '*'})
        self.assertEqual(response.status_code, 404)
        self.assertIn('missing', response.text)

    def test_health_api_remains_uncached(self) -> None:
        response = self.client.get('/api/healthz', headers={'If-None-Match': '*'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response.headers['cache-control'])
        self.assertIn('application/json', response.headers['content-type'])

    def test_gateway_error_remains_uncached_json(self) -> None:
        response = self.client.get('/v1/cache-test-missing', headers={'If-None-Match': '*'})
        self.assertEqual(response.status_code, 404)
        self.assertIn('no-store', response.headers['cache-control'])
        self.assertIn('application/json', response.headers['content-type'])

    def test_rsc_payload_keeps_existing_behavior(self) -> None:
        first = self.client.get('/login/index.txt', headers={'RSC': '1'})
        response = self.client.get('/login/index.txt', headers={
            'RSC': '1', 'If-None-Match': first.headers['etag'],
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, 'flight-data')


if __name__ == '__main__':
    unittest.main()
