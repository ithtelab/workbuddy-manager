"""#620 完整代理地址导入。只读写临时线路表，不访问外部网络。"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import mock

from server import config, db
from server.services import filelock, proxyroutes, reload
from server.tests.test_proxy_routes_api import _Base


class ProxyImportUrlsTest(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.refresh = self.enterContext(mock.patch.object(
            reload, 'proxy_routes_changed', return_value={'reload_scheduled': True}))

    def _post(self, text: str) -> dict:
        response = self.client.post('/api/proxy-routes/import', json={'text': text})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_plain_urls_and_named_lines_share_one_atomic_write(self) -> None:
        text = '\r\n'.join([
            '\ufeffHTTP://Example.invalid:80/', '', '# note',
            'socks5h://usr%40local:pw=42@[2001:db8::1]:1080',
            'proxy-001 = socks5://one.invalid:1080',
            'two: https://two.invalid:443', 'three http://three.invalid:3128',
        ])
        with mock.patch.object(proxyroutes, '_save', wraps=proxyroutes._save) as save:
            body = self._post(text)
            self.assertEqual((body['imported'], body['skipped'], body['problems']), (5, 0, []))
            self.assertTrue(body['reload_scheduled'])
            self.assertEqual(self._routes(), {
                'px-a': 'socks5://user:secret@eu.example.dev:10000',
                'proxy-001': 'socks5://one.invalid:1080',
                'proxy-002': 'http://example.invalid:80',
                'proxy-003': 'socks5h://usr%40local:pw%3D42@[2001:db8::1]:1080',
                'two': 'https://two.invalid:443',
                'three': 'http://three.invalid:3128',
            })
            again = self._post(text)
            self.assertEqual((again['imported'], again['skipped'], again['problems']), (3, 2, []))
            self.assertFalse(again['reload_scheduled'])
            save.assert_called_once()
            self.refresh.assert_awaited_once()

    def test_auto_names_skip_existing_missing_default_and_invalid_entries(self) -> None:
        self._account('workbuddy-two.json', 'uid-2', '小李', 'proxy-002')
        config_doc = json.loads(self.cfg.read_bytes())
        config_doc['proxies'].update({
            'proxy-001': {'url': 'http://old.invalid:80', 'weight': 9, 'enabled': False},
            'proxy-004': {'malformed': True},
        })
        self.cfg.write_text(json.dumps(config_doc), encoding='utf-8')
        with mock.patch.object(config, 'DEFAULT_ACCOUNT_PROXY', 'proxy-003'):
            body = self._post('http://new.invalid:80\nproxy-005=broken')
        self.assertEqual(body['imported'], 1)
        self.assertEqual(len(body['problems']), 1)
        self.assertEqual(self._account_proxy('workbuddy-two.json'), 'proxy-002')
        config_doc['proxies']['proxy-006'] = 'http://new.invalid:80'
        self.assertEqual(json.loads(self.cfg.read_bytes()), config_doc)

    def test_normalized_duplicates_skip_without_reenabling_or_unbinding(self) -> None:
        proxyroutes.upsert('px-a', None, weight=7, enabled=False)
        before = self.cfg.read_bytes()
        result = self._post('socks5://user:s%65cret@EU.example.dev:10000/\n'
                            'socks5://user:secret@eu.example.dev:10000')
        self.assertEqual((result['imported'], result['skipped'], result['problems']), (0, 2, []))
        self.assertFalse(result['reload_scheduled'])
        self.refresh.assert_not_awaited()
        self.assertEqual(self.cfg.read_bytes(), before)
        self.assertEqual(self._account_proxy('workbuddy-one.json'), 'px-a')

    def test_explicit_names_take_precedence_and_distinct_credentials_survive(self) -> None:
        body = self._post('http://u:p1@host.invalid:80\nhttp://u:p2@host.invalid:80\n'
                          'http://u:p2@host.invalid:80\nsite=http://u:p1@host.invalid:80')
        self.assertEqual((body['imported'], body['skipped']), (2, 2))
        self.assertEqual(self._routes()['proxy-001'], 'http://u:p2@host.invalid:80')
        self.assertEqual(self._routes()['site'], 'http://u:p1@host.invalid:80')

    def test_named_update_keeps_options_and_frees_old_address(self) -> None:
        proxyroutes.upsert('px-a', None, weight=21, enabled=False)
        text = 'socks5://user:secret@eu.example.dev:10000\npx-a=http://u:***@new.invalid:8080'
        body = self._post(text)
        self.assertEqual((body['imported'], body['skipped']), (2, 0))
        self.assertEqual(self._routes()['px-a'], {
            'url': 'http://u:secret@new.invalid:8080', 'weight': 21, 'enabled': False})
        self.assertEqual(self._routes()['proxy-001'], 'socks5://user:secret@eu.example.dev:10000')
        self.assertEqual(self._account_proxy('workbuddy-one.json'), 'px-a')
        self.assertFalse(self._post(text)['reload_scheduled'])

    def test_rejections_report_original_line_numbers_and_never_return_secrets(self) -> None:
        text = '\n'.join([
            '# note', 'http://user:PRIVATE@a.invalid:80', '', 'user:PRIVATE@b.invalid:80',
            'ftp://user:PRIVATE@c.invalid:90', 'http://user:PRIVATE@d.invalid:70000',
            'https://user:***@e.invalid:443', 'socks5://user:PRIVATE@[invalid:1080',
            'f.invalid:80', 'missing-port',
        ])
        result = self._post(text)
        self.assertEqual(result['imported'], 1)
        self.assertEqual([x.split('：')[0] for x in result['problems']],
                         [f'第 {i} 行' for i in range(4, 11)])
        audit = db.query('SELECT detail FROM audit_logs ORDER BY id DESC LIMIT 1')[0]['detail']
        for content in (audit, str(result), str(list(self._routes()))):
            for value in ('PRIVATE', 'user', '.invalid'):
                self.assertNotIn(value, content)

    def test_unnamed_urls_respect_batch_limit_before_any_writes(self) -> None:
        before = self.cfg.read_bytes()
        text = '\n'.join(f'http://h{i}.invalid:80' for i in range(proxyroutes.MAX_IMPORT))
        response = self.client.post('/api/proxy-routes/import',
                                    json={'text': text + '\nname=https://other.invalid:443'})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.cfg.read_bytes(), before)
        self.refresh.assert_not_awaited()
        self.assertEqual(self._post(text)['imported'], proxyroutes.MAX_IMPORT)

    def test_unescaped_delimiters_cannot_silently_change_the_destination(self) -> None:
        text = '\n'.join(f'http://user:1234{char}PRIVATE@host.invalid:80'
                         for char in ('/', '?', '#', '%2F'))
        result = self._post(text)
        self.assertEqual((result['imported'], len(result['problems'])), (1, 3))
        self.assertNotIn('PRIVATE', str(result))
        self.assertEqual(self._routes()['proxy-001'], 'http://user:1234%2FPRIVATE@host.invalid:80')

    def test_named_and_edited_routes_never_truncate_credentials_into_a_new_destination(self) -> None:
        original = self.cfg.read_bytes()
        for char in ('/', '?', '#'):
            with self.subTest(delimiter=char):
                bad = f'http://user:1234{char}PRIVATE@host.invalid:80'
                for prefix in ('px-a=', 'px-a: ', 'px-a '):
                    result = self._post(prefix + bad)
                    self.assertEqual((result['imported'], len(result['problems'])), (0, 1))
                    self.assertNotIn('PRIVATE', str(result))
                response = self.client.put('/api/proxy-routes/px-a', json={'url': bad})
                self.assertEqual(response.status_code, 400, response.text)
                self.assertNotIn('PRIVATE', response.text)
        self.assertEqual(self.cfg.read_bytes(), original)
        self.refresh.assert_not_awaited()
        self.assertEqual(self._post('px-a=http://user:1234%23PRIVATE@host.invalid:80/')['imported'], 1)
        self.assertEqual(self._routes()['px-a'], 'http://user:1234%23PRIVATE@host.invalid:80')

    def test_preview_preserves_line_names_and_leaves_config_untouched(self) -> None:
        before = self.cfg.read_bytes()
        text = 'http://example.invalid:80\nproxy-001=\nhttp://example.invalid:80'
        rows, problems = proxyroutes.parse_import(text)
        self.assertEqual(rows, {'proxy-002': {'url': 'http://example.invalid:80'}})
        self.assertEqual(len(problems), 1)
        self.assertEqual(self.cfg.read_bytes(), before)
        self.assertEqual(self._post(text)['skipped'], 1)
        self.assertEqual(self._routes()['proxy-002'], 'http://example.invalid:80')

    def test_reject_writes_to_an_unrecognized_existing_table(self) -> None:
        raw = json.loads(self.cfg.read_bytes())
        raw['proxies'] = [{'name': 'legacy', 'url': 'http://private.invalid:8000'}]
        self.cfg.write_text(json.dumps(raw), encoding='utf-8')
        before = self.cfg.read_bytes()
        for suffix, payload in (('/import', {'text': 'http://office.invalid:8888'}),
                                ('', {'name': 'new', 'url': 'http://new.invalid:8888'})):
            response = self.client.post('/api/proxy-routes' + suffix, json=payload)
            self.assertEqual(response.status_code, 409, response.text)
            self.assertNotIn('private.invalid', response.text)
            self.assertEqual(self.cfg.read_bytes(), before)
        self.refresh.assert_not_awaited()

    def test_busy_import_returns_conflict_before_assigning_names(self) -> None:
        before = self.cfg.read_bytes()
        url = 'http://office.invalid:8080'
        with filelock.refresh_lock(self.cfg):
            response = self.client.post('/api/proxy-routes/import', json={'text': url})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertNotIn('office.invalid', response.text)
        self.assertEqual(before, self.cfg.read_bytes())
        self.refresh.assert_not_awaited()
        self.assertEqual(self._post(url)['imported'], 1)
        self.assertEqual(self._routes()['proxy-001'], url)

    def test_concurrent_imports_do_not_lose_names_or_duplicate_the_same_url(self) -> None:
        start = Barrier(4)

        def run(index: int) -> dict:
            start.wait(timeout=10)
            return proxyroutes.import_routes(f'http://h{index % 2}.invalid:80')

        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(run, range(4)))
        self.assertEqual(sum(r['changed'] for r in results), 2)
        self.assertEqual(sum(r['skipped'] for r in results), 2)
        routes = self._routes()
        self.assertEqual(set(routes), {'px-a', 'proxy-001', 'proxy-002'})
        self.assertEqual({routes['proxy-001'], routes['proxy-002']},
                         {'http://h0.invalid:80', 'http://h1.invalid:80'})
