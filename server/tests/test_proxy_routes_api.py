"""「设置 → 代理」的接口：线路表 CRUD 与全局出口代理。

三条最要紧的性质（写成用例而不是只写在注释里）：

  1. **凭据不回显**：代理地址里带用户名密码，列表接口只能出现脱敏串；
  2. **只动 `proxies` 段**：写线路时上游 config.json 的其它键（api_key / schedule…）
     一个都不能丢 —— 丢一次就是用户的口令没了；
  3. **改名 / 删除要管绑定**：线路改名后账号要跟着改，删除前要让人确认，
     确认后账号改回默认出口（而不是留在一条不存在的线路上、请求直接失败）。
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest import mock

import yaml
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from server import config, db, security
from server.routers import proxies
from server.services import filelock, proxyroutes, reload, wb2api

ADMIN = {'username': 'admin', 'role': 'admin'}


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.auth_dir = self.root / 'auths'
        self.auth_dir.mkdir()
        self.cfg = self.root / 'config.json'
        self.cfg.write_text(json.dumps({
            # 线路表旁边必须留着别的键：写线路时它们要原样保留
            'api_key': 'wbk_keep-me',
            'schedule': {'checkin': '08:00'},
            'proxies': {'px-a': 'socks5://user:secret@eu.example.dev:10000'},
        }, ensure_ascii=False), encoding='utf-8')
        for name, value in (('AUTH_DIR', self.auth_dir), ('UPSTREAM_CONFIG', self.cfg),
                            ('WB2API_CONFIG_MOUNT', 'directory'),
                            ('DEFAULT_ACCOUNT_PROXY', ''), ('HTTP_PROXY', '')):
            patch = mock.patch.object(config, name, value)
            patch.start()
            self.addCleanup(patch.stop)

        self.db_path = self.root / 'manager.db'
        patch = mock.patch.object(config, 'DB_PATH', self.db_path)
        patch.start()
        self.addCleanup(patch.stop)
        db._conn = None
        db.connect()
        self.addCleanup(self._close_db)

        self._account('workbuddy-one.json', 'uid-1', '小王', 'px-a')
        self._account('workbuddy-two.json', 'uid-2', '小李', '')

        app = FastAPI()
        app.include_router(proxies.router)
        app.dependency_overrides[security.current_user] = lambda: ADMIN
        app.dependency_overrides[security.require_session_admin] = lambda: ADMIN
        self.client = TestClient(app)

    def _close_db(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None

    def _account(self, name: str, uid: str, nickname: str, proxy: str) -> None:
        doc = {'account': {'uid': uid, 'nickname': nickname},
               'auth': {'accessToken': 'token'}}
        if proxy:
            doc['proxy'] = proxy
        (self.auth_dir / name).write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')

    def _account_proxy(self, name: str) -> str:
        raw = json.loads((self.auth_dir / name).read_text(encoding='utf-8'))
        return str(raw.get('proxy') or '')

    def _routes(self) -> dict:
        return json.loads(self.cfg.read_text(encoding='utf-8')).get('proxies') or {}


class ProxyRoutesApiTest(_Base):
    def test_renewing_account_blocks_rename_and_forced_delete_before_config_save(self) -> None:
        self._account('workbuddy-two.json', 'uid-2', '小李', 'px-a')
        one, two = self.auth_dir / 'workbuddy-one.json', self.auth_dir / 'workbuddy-two.json'
        before = self.cfg.read_bytes(), one.read_bytes(), two.read_bytes()
        url = '/api/proxy-routes/px-a'
        with filelock.refresh_lock(two.with_name(two.name + '.disabled')), \
                mock.patch.object(proxyroutes, '_save', wraps=proxyroutes._save) as save, \
                mock.patch.object(reload, 'proxy_routes_changed', return_value={}) as reload_routes:
            for response in (self.client.put(url, json={'new_name': 'px-new'}),
                             self.client.delete(url + '?force=1')):
                self.assertEqual(response.status_code, 409, response.text)
                self.assertIn('续期', response.json()['detail'])
            save.assert_not_called()
            reload_routes.assert_not_called()
            self.assertEqual((self.cfg.read_bytes(), one.read_bytes(), two.read_bytes()), before)
            # 任意一把锁忙，已取得的锁必须全部释放。
            with filelock.refresh_lock(one):
                pass
            rotated = json.loads(two.read_bytes())
            rotated['auth'] = {'accessToken': 'new-access', 'refreshToken': 'new-refresh'}
            two.write_text(json.dumps(rotated), encoding='utf-8')
        result = self.client.put(url, json={'new_name': 'px-new'})
        self.assertEqual(result.json()['bound_updated'], 2)
        self.assertEqual(json.loads(two.read_bytes()), {**rotated, 'proxy': 'px-new'})

    def test_batch_and_auto_assign_skip_only_busy_accounts(self) -> None:
        url = '/api/proxy-routes/px-a'
        two = self.auth_dir / 'workbuddy-two.json'
        self._account('workbuddy-three.json', 'uid-3', '小张', '')
        before = two.read_bytes()
        with filelock.refresh_lock(two):
            batch = self.client.post(url + '/accounts', json={'files': [two.name, 'workbuddy-three.json']})
            auto = self.client.post(url + '/auto-assign', json={'count': 3})
            for response, updated in ((batch, 1), (auto, 0)):
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()['updated'], updated)
                self.assertEqual(len(response.json()['skipped']), 1)
                self.assertIn('续期', response.json()['skipped'][0])
            self.assertEqual(two.read_bytes(), before)
            self.assertEqual(self._account_proxy('workbuddy-three.json'), 'px-a')
        self.assertEqual(self.client.post(url + '/auto-assign', json={'count': 1}).json()['updated'], 1)
        with filelock.refresh_lock(two):
            unbind = self.client.post(url + '/accounts', json={'files': [two.name], 'bound': False})
            self.assertEqual(unbind.json()['updated'], 0)
            self.assertEqual(len(unbind.json()['skipped']), 1)
            self.assertEqual(self._account_proxy(two.name), 'px-a')

    def test_flat_account_keeps_rotated_credentials_through_proxy_edits(self) -> None:
        path = self.auth_dir / 'workbuddy-two.json'
        flat = {'uid': 'legacy', 'accessToken': 'old', 'refreshToken': 'old-rt', 'credit_reserve': 100}
        path.write_text(json.dumps(flat), encoding='utf-8')
        rows = proxyroutes.account_rows(self.auth_dir)
        with filelock.refresh_lock(path):
            flat.update(accessToken='fresh', refreshToken='fresh-rt')
            path.write_text(json.dumps(flat), encoding='utf-8')
        with mock.patch.object(proxyroutes, 'account_rows', return_value=rows):
            result = proxyroutes.set_binding('px-a', [path.name], auth_dir=self.auth_dir)
        self.assertEqual(result['updated'], 1)
        self.assertEqual(json.loads(path.read_bytes()), {**flat, 'proxy': 'px-a'})
        updated = proxyroutes.rename('px-a', 'px-new', auth_dir=self.auth_dir)
        self.assertEqual(updated['bound_updated'], 2)
        self.assertEqual(json.loads(path.read_bytes()), {**flat, 'proxy': 'px-new'})
        removed = proxyroutes.delete('px-new', auth_dir=self.auth_dir, clear_bindings=True)
        self.assertEqual(removed['bound_cleared'], 2)
        self.assertEqual(json.loads(path.read_bytes()), flat)

    def test_route_edits_hold_all_affected_locks_through_config_and_binding_writes(self) -> None:
        self._account('workbuddy-two.json', 'uid-2', '小李', 'px-a')
        paths = [self.auth_dir / name for name in ('workbuddy-one.json', 'workbuddy-two.json')]
        actual_write = proxyroutes._atomic_write_json
        writes = []

        def checked_write(path, payload, **kwargs):
            for account in paths:
                with self.assertRaises(filelock.RefreshLockBusy):
                    with filelock.refresh_lock(account):
                        self.fail('保存线路或绑定时不能允许续期并发写回')
            writes.append(path)
            actual_write(path, payload, **kwargs)

        with mock.patch.object(proxyroutes, '_atomic_write_json', side_effect=checked_write):
            proxyroutes.rename('px-a', 'px-new', auth_dir=self.auth_dir)
            proxyroutes.delete('px-new', auth_dir=self.auth_dir, clear_bindings=True)
        self.assertEqual(writes, [self.cfg, *paths] * 2)

    def test_uncoordinated_file_replacement_is_not_overwritten_during_binding(self) -> None:
        path = self.auth_dir / 'workbuddy-two.json'
        latest = json.loads(path.read_bytes())
        latest['auth'] = {'accessToken': 'fresh', 'refreshToken': 'rotated'}
        actual_write = proxyroutes._atomic_write_json

        def concurrent_write(target, payload, **kwargs):
            actual_write(path, latest)
            actual_write(target, payload, **kwargs)

        with mock.patch.object(proxyroutes, '_atomic_write_json', side_effect=concurrent_write):
            result = proxyroutes.set_binding('px-a', [path.name], auth_dir=self.auth_dir)
        self.assertEqual(result['updated'], 0)
        self.assertEqual(len(result['skipped']), 1)
        self.assertEqual(json.loads(path.read_bytes()), latest)

    def test_changed_owner_or_route_blocks_config_save(self) -> None:
        path = self.auth_dir / 'workbuddy-one.json'
        before = self.cfg.read_bytes()
        selected = proxyroutes.bindings('px-a', self.auth_dir)
        for uid, proxy in (('replacement', 'px-a'), ('uid-1', '__direct__')):
            with self.subTest(uid=uid, proxy=proxy), \
                    mock.patch.object(proxyroutes, '_affected_accounts', return_value=selected):
                self._account(path.name, uid, '新账号', proxy)
                current = path.read_bytes()
                response = self.client.put('/api/proxy-routes/px-a', json={'new_name': 'px-new'})
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(self.cfg.read_bytes(), before)
                self.assertEqual(path.read_bytes(), current)

    def test_invalid_lock_keeps_route_and_account_unchanged_without_disclosing_details(self) -> None:
        path = self.auth_dir / 'workbuddy-one.json'
        before = self.cfg.read_bytes(), path.read_bytes()
        lock = filelock.refresh_lock_path(path)
        lock.write_bytes(b'not-an-empty-lock')
        blocked = self.client.delete('/api/proxy-routes/px-a?force=1')
        self.assertEqual(blocked.status_code, 409, blocked.text)
        skipped = self.client.post('/api/proxy-routes/px-a/accounts',
                                   json={'files': [path.name], 'bound': False})
        self.assertEqual(skipped.json()['updated'], 0)
        self.assertEqual(len(skipped.json()['skipped']), 1)
        for response in (blocked, skipped):
            self.assertNotIn(lock.name, response.text)
            self.assertNotIn('not-an-empty-lock', response.text)
        self.assertEqual((self.cfg.read_bytes(), path.read_bytes()), before)
        self.assertEqual(lock.read_bytes(), b'not-an-empty-lock')

    def test_rejects_invalid_proxy_host_before_replacing_config(self) -> None:
        before = self.cfg.read_bytes()
        for host in ('bad name', 'bad%ww', 'bad\tname', 'bad|name'):
            with self.subTest(host=host):
                url = f'http://u:private-pw@{host}:8080'
                result = self.client.post('/api/proxy-routes', json={'name': 'test', 'url': url})
                self.assertEqual(result.status_code, 400)
                self.assertNotIn('private-pw', result.text)
        self.assertEqual(before, self.cfg.read_bytes())

    def test_reserved_names_cannot_be_created_or_imported(self) -> None:
        for name in ('__pool__', '__direct__', '.', '..'):
            with self.subTest(name=name):
                result = self.client.post('/api/proxy-routes', json={
                    'name': name, 'url': 'http://example.invalid:8080'})
                self.assertEqual(result.status_code, 400)
                renamed = self.client.put('/api/proxy-routes/px-a', json={'new_name': name})
                self.assertEqual(renamed.status_code, 400)
                imported = self.client.post('/api/proxy-routes/import',
                                            json={'text': name + '=http://example.invalid:8080'})
                self.assertEqual(imported.json()['imported'], 0)
                self.assertNotIn(name, self._routes())

    def test_removing_legacy_reserved_name_keeps_direct_choice(self) -> None:
        config_data = json.loads(self.cfg.read_text(encoding='utf-8'))
        config_data['proxies']['__direct__'] = 'http://example.invalid:8080'
        self.cfg.write_text(json.dumps(config_data), encoding='utf-8')
        self._account('workbuddy-force.json', 'forced', 'forced', '__direct__')
        result = self.client.delete('/api/proxy-routes/__direct__?force=1')
        self.assertEqual(result.status_code, 200)
        self.assertNotIn('__direct__', self._routes())
        self.assertEqual(self._account_proxy('workbuddy-force.json'), '__direct__')

    def test_list_masks_credentials(self) -> None:
        body = self.client.get('/api/proxy-routes').json()
        route = body['routes'][0]
        self.assertEqual(route['name'], 'px-a')
        self.assertEqual(route['scheme'], 'socks5')
        self.assertTrue(route['has_auth'])
        self.assertIn('***', route['masked'])
        self.assertNotIn('secret', json.dumps(body, ensure_ascii=False),
                         '列表里出现了代理密码')
        self.assertEqual(route['bound'], 1, '绑定账号数不对')

    def test_reads_are_session_admin_only(self) -> None:
        """列表与全局设置是**仅会话管理员**可读。

        脱敏串里留着用户名 —— 而住宅代理的用户名往往就是账号标识
        （`api07…_c_CN_city_Shanghai_s_…`），只读令牌 / 只读账号不该看到它。
        这里按源码钉住这两个依赖，免得日后被顺手放宽（接口在鉴权上属于
        「凭据载体」那一类，与账号导出同级）。
        """
        source = (Path(__file__).resolve().parents[1] / 'routers' / 'proxies.py'
                  ).read_text(encoding='utf-8')
        for head in ("@router.get('/proxy-routes')", "@router.get('/settings/proxy')"):
            with self.subTest(endpoint=head):
                block = source.split(head, 1)[1].split(') -> dict:', 1)[0]
                self.assertIn('require_session_admin', block,
                              f'{head} 不再要求会话管理员')

    def test_create_validates_scheme_and_name(self) -> None:
        bad_scheme = self.client.post('/api/proxy-routes',
                                      json={'name': 'px-b', 'url': 'socks4://h:1080'})
        self.assertEqual(bad_scheme.status_code, 400)
        bad_name = self.client.post('/api/proxy-routes',
                                    json={'name': '有中文', 'url': 'http://h:8080'})
        self.assertEqual(bad_name.status_code, 400)
        ok = self.client.post('/api/proxy-routes',
                              json={'name': 'px-b', 'url': 'http://user:pw@h:8080'})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(self._routes()['px-b'], 'http://user:pw@h:8080')
        self.assertEqual(ok.json()['masked'], 'http://user:***@h:8080')

    def test_create_keeps_other_config_keys(self) -> None:
        self.client.post('/api/proxy-routes', json={'name': 'px-b', 'url': 'http://h:1'})
        cfg = json.loads(self.cfg.read_text(encoding='utf-8'))
        self.assertEqual(cfg['api_key'], 'wbk_keep-me', '写线路把 api_key 弄丢了')
        self.assertEqual(cfg['schedule'], {'checkin': '08:00'}, '写线路弄丢了其它配置')

    def test_masked_url_on_create_is_rejected(self) -> None:
        """新建时地址里还留着 `***`：明确拒绝，而不是存一条没密码的记录。"""
        response = self.client.post('/api/proxy-routes',
                                    json={'name': 'px-new', 'url': 'socks5://u:***@h:1080'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('***', response.json()['detail'])
        self.assertNotIn('px-new', self._routes())

    def test_duplicate_is_rejected(self) -> None:
        again = self.client.post('/api/proxy-routes',
                                 json={'name': 'px-a', 'url': 'http://h:1'})
        self.assertEqual(again.status_code, 409)

    def test_edit_with_masked_password_keeps_the_secret(self) -> None:
        masked = self.client.get('/api/proxy-routes').json()['routes'][0]['masked']
        changed = masked.replace('eu.example.dev', 'new.example.dev')
        response = self.client.put('/api/proxy-routes/px-a', json={'url': changed})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self._routes()['px-a'],
                         'socks5://user:secret@new.example.dev:10000',
                         '提交脱敏串时没有沿用原来的密码')

    def test_edit_with_new_password_replaces_it(self) -> None:
        self.client.put('/api/proxy-routes/px-a',
                        json={'url': 'socks5://user:brand-new@eu.example.dev:10000'})
        self.assertEqual(self._routes()['px-a'],
                         'socks5://user:brand-new@eu.example.dev:10000')

    def test_edit_without_url_keeps_credentials_but_new_address_clears_them(self) -> None:
        """只改权重不动凭据。粘贴不含认证的新地址时，不能把原密码带过去。"""
        endpoint = '/api/proxy-routes/px-a'
        original = self._routes()['px-a']
        response = self.client.put(endpoint, json={'weight': 50})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self._routes()['px-a']['url'], original)
        replacement = 'https://new.example.dev:443'
        response = self.client.put(endpoint, json={'url': replacement})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self._routes()['px-a'], {'url': replacement, 'weight': 50, 'enabled': True})
        self.assertEqual(response.json()['masked'], replacement)

    def test_edit_can_remove_password_while_keeping_username(self) -> None:
        response = self.client.put('/api/proxy-routes/px-a',
                                   json={'url': 'socks5://user:@eu.example.dev:10000'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self._routes()['px-a'], 'socks5://user@eu.example.dev:10000')

    def test_import_reuses_only_explicitly_masked_password(self) -> None:
        for url, expected in (
            ('http://u:***@example.dev:8080', 'http://u:secret@example.dev:8080'),
            ('http://other.example.dev:8080', 'http://other.example.dev:8080'),
        ):
            response = self.client.post('/api/proxy-routes/import', json={'text': f'px-a={url}'})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['imported'], 1)
            self.assertEqual(self._routes()['px-a'], expected)

    def test_rename_follows_bound_accounts(self) -> None:
        response = self.client.put('/api/proxy-routes/px-a',
                                   json={'new_name': 'px-cn', 'url': ''})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['bound_updated'], 1)
        self.assertIn('px-cn', self._routes())
        self.assertNotIn('px-a', self._routes())
        self.assertEqual(self._account_proxy('workbuddy-one.json'), 'px-cn',
                         '改名后账号仍绑着旧名字 —— 那些请求会直接失败')

    def test_delete_requires_force_when_accounts_are_bound(self) -> None:
        blocked = self.client.delete('/api/proxy-routes/px-a')
        self.assertEqual(blocked.status_code, 409)
        self.assertIn('px-a', self._routes())
        forced = self.client.delete('/api/proxy-routes/px-a?force=1')
        self.assertEqual(forced.status_code, 200, forced.text)
        self.assertEqual(forced.json()['bound_cleared'], 1)
        self.assertNotIn('px-a', self._routes())
        self.assertEqual(self._account_proxy('workbuddy-one.json'), '',
                         '删除线路后账号还留着绑定 —— 按设计会让请求失败')

    def test_import_reports_per_line_problems(self) -> None:
        text = '\n'.join([
            '# 注释行会被跳过',
            'px-x=http://user:pw@h1:8080',
            'px-y socks5://user:pw@h2:1080',
            '坏名字! =http://h3:8080',
            '',
        ])
        response = self.client.post('/api/proxy-routes/import', json={'text': text})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['imported'], 2)
        self.assertEqual(len(body['problems']), 1)
        self.assertEqual(self._routes()['px-y'], 'socks5://user:pw@h2:1080')

    def test_probe_reports_failure_reason(self) -> None:
        self.client.post('/api/proxy-routes', json={'name': 'px-dead',
                                                    'url': 'http://127.0.0.1:1'})
        body = self.client.post('/api/proxy-routes/probe', json={'name': 'px-dead'}).json()
        self.assertFalse(body['ok'])
        self.assertIn('Error', body['error'], f'没把失败原因说出来：{body}')
        self.assertGreaterEqual(body['ms'], 0)

    def test_writes_are_audited_without_secrets(self) -> None:
        self.client.post('/api/proxy-routes',
                         json={'name': 'px-b', 'url': 'http://user:pw@h:8080'})
        rows = db.query("SELECT action, target, detail FROM audit_logs ORDER BY id DESC")
        self.assertTrue(rows, '写线路没有留下审计记录')
        self.assertEqual(rows[0]['action'], 'create_proxy_route')
        self.assertEqual(rows[0]['target'], 'px-b')
        self.assertNotIn('pw', rows[0]['detail'], '审计详情里出现了密码')


class ProxyReloadTest(_Base):
    """#594：配置文件原子替换后，只重启单文件挂载的上游。测试绝不调用本机 Docker。"""

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(mock.patch.object(config, 'WB2API_MODE', 'docker'))
        self.enterContext(mock.patch.object(config, 'WB2API_CONFIG_MOUNT', 'auto'))
        self.enterContext(mock.patch.object(config, 'WB2API_CONTAINER', 'upstream-test'))
        self.inspect = self.enterContext(mock.patch.object(reload.subprocess, 'run'))
        self.inspect.return_value.stdout = b'[{"Destination":"/app/config.json","RW":false}]'
        self.control = self.enterContext(mock.patch.object(reload.updater, 'can_control_docker',
                                                           return_value=True))

        def schedule():
            self.assertTrue(asyncio.get_running_loop().is_running(), '线程池内无法提交重载（#419）')
            return True

        self.schedule = self.enterContext(mock.patch.object(reload, 'request_restart',
                                                            side_effect=schedule))

    def test_create_edit_rename_and_delete(self) -> None:
        created = self.client.post('/api/proxy-routes', json={
            'name': 'px-b', 'url': 'http://h:8080', 'weight': 30, 'enabled': False})
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(self._routes()['px-b'],
                         {'url': 'http://h:8080', 'weight': 30, 'enabled': False})
        cmd = self.inspect.call_args.args[0]
        self.assertEqual(cmd[:2], ['docker', 'inspect'])
        self.assertIn('{{json .Mounts}}', cmd)
        self.assertEqual(cmd[-1], 'upstream-test')
        self.assertLessEqual(self.inspect.call_args.kwargs['timeout'], 8)
        edited = self.client.put('/api/proxy-routes/px-b', json={'weight': 50})
        renamed = self.client.put('/api/proxy-routes/px-b', json={'new_name': 'px-c'})
        self.assertEqual(renamed.json()['weight'], 50)
        self.assertFalse(renamed.json()['enabled'])
        self.assertEqual(self._routes()['px-c']['url'], 'http://h:8080')
        deleted = self.client.delete('/api/proxy-routes/px-c')
        for response in (created, edited, renamed, deleted):
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()['reload_scheduled'])
            self.assertNotIn('reload_hint', response.json())
        self.assertEqual(self.schedule.call_count, 4)

    def test_priority_survives_create_list_edit_and_rename(self) -> None:
        created = self.client.post('/api/proxy-routes', json={
            'name': 'px-priority', 'url': 'http://priority.invalid:8080', 'priority': 42})
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()['priority'], 42)
        self.assertEqual(self._routes()['px-priority']['priority'], 42)
        listed = self.client.get('/api/proxy-routes')
        self.assertEqual(listed.status_code, 200, listed.text)
        row = next(item for item in listed.json()['routes'] if item['name'] == 'px-priority')
        self.assertEqual(row['priority'], 42)
        renamed = self.client.put('/api/proxy-routes/px-priority', json={'new_name': 'px-priority-2'})
        self.assertEqual(renamed.status_code, 200, renamed.text)
        self.assertEqual(renamed.json()['priority'], 42)
        self.assertEqual(self._routes()['px-priority-2']['priority'], 42)

    def test_binding_failure_is_reported_after_config_was_saved(self) -> None:
        for rename in (False, True):
            with self.subTest(rename=rename):
                name = 'px-rename' if rename else 'px-delete'
                created = self.client.post('/api/proxy-routes', json={'name': name, 'url': 'http://h:80'})
                self.assertEqual(created.status_code, 200, created.text)
                self._account('workbuddy-two.json', 'uid-2', '小李', name)
                url = '/api/proxy-routes/' + name
                with mock.patch.object(proxyroutes, '_write_binding', side_effect=OSError('PRIVATE_VALUE')):
                    response = (self.client.put(url, json={'new_name': 'renamed'}) if rename
                                else self.client.delete(url + '?force=1'))
                body = response.json()
                self.assertTrue(body['reload_scheduled'])
                self.assertEqual(body['bound_failed'], 1)
                self.assertEqual(body['bound_updated' if rename else 'bound_cleared'], 0)
                self.assertNotIn(name, self._routes())
                self.assertEqual(self._account_proxy('workbuddy-two.json'), name)
                self.assertNotIn('PRIVATE_VALUE', response.text)
                audit = db.query('SELECT detail FROM audit_logs ORDER BY id DESC LIMIT 1')[0]['detail']
                self.assertIn('失败 1 台', audit)
                self.assertNotIn('PRIVATE_VALUE', audit)

    def test_batch_atomic_and_idempotent(self) -> None:
        text = 'x=http://h:80\ny=http://h:8081\nz=http://name:***@h:8080'
        with mock.patch.object(proxyroutes, '_save', wraps=proxyroutes._save) as save:
            for scheduled in (True, False):
                body = self.client.post('/api/proxy-routes/import', json={'text': text}).json()
                self.assertEqual(body['imported'], 2)
                self.assertEqual(len(body['problems']), 1)
                self.assertEqual(body['reload_scheduled'], scheduled)
            save.assert_called_once()
        self.assertTrue({'x', 'y'}.issubset(self._routes()))
        self.assertNotIn('z', self._routes())
        self.schedule.assert_called_once_with()
        self.inspect.assert_called_once()

    def test_validates_weight_and_enabled_before_write(self) -> None:
        before = self.cfg.read_bytes()
        for weight in (1.5, False, True, '2.5', '1_0', 10**80, 0, 1001):
            with self.subTest(weight=weight):
                response = self.client.put('/api/proxy-routes/px-a', json={'weight': weight})
                self.assertEqual(response.status_code, 400, response.text)
        overflow = self.client.put('/api/proxy-routes/px-a', content='{"weight":1e999}',
                                   headers={'content-type': 'application/json'})
        self.assertEqual(overflow.status_code, 400, overflow.text)
        for enabled in ('false', 0, 1, {}, []):
            response = self.client.post('/api/proxy-routes', json={
                'name': 'px-b', 'url': 'http://h:80', 'enabled': enabled})
            self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(self.cfg.read_bytes(), before)
        self.schedule.assert_not_called()
        self.inspect.assert_not_called()

    def test_default_port_and_masked_ipv6_round_trip(self) -> None:
        created = self.client.post('/api/proxy-routes', json={
            'name': 'web', 'url': 'https://u:pw@[::1]:443', 'enabled': False, 'weight': 1})
        self.assertEqual(created.json()['masked'], 'https://u:***@[::1]:443')
        again = self.client.put('/api/proxy-routes/web',
                                json={'url': created.json()['masked'], 'enabled': '', 'weight': None})
        self.assertFalse(again.json()['reload_scheduled'])
        self.assertFalse(again.json()['enabled'])
        self.assertEqual(again.json()['weight'], 1)
        self.schedule.assert_called_once_with()
        moved = self.client.put('/api/proxy-routes/web',
                                json={'url': 'https://u:***@[::2]:443', 'weight': 1000})
        self.assertTrue(moved.json()['reload_scheduled'])
        self.assertEqual(self._routes()['web']['url'], 'https://u:pw@[::2]:443')
        self.assertEqual(self._routes()['web']['weight'], 1000)

    def test_no_reload_for_unchanged_failed_or_unrelated_writes(self) -> None:
        masked = self.client.get('/api/proxy-routes').json()['routes'][0]['masked']
        with mock.patch.object(proxyroutes, '_save') as save:
            same = self.client.put('/api/proxy-routes/px-a', json={'url': masked})
            self.assertFalse(same.json()['reload_scheduled'])
            skipped = self.client.post('/api/proxy-routes/import', json={'text': '# only'})
            self.assertFalse(skipped.json()['reload_scheduled'])
            save.assert_not_called()
        with mock.patch.object(proxyroutes, '_atomic_write_json', side_effect=OSError('full')):
            self.assertEqual(self.client.put('/api/proxy-routes/px-a', json={'weight': 9}).status_code,
                             409)
        self.assertEqual(self.client.delete('/api/proxy-routes/px-a').status_code, 409)
        self.assertEqual(self.client.put('/api/proxy-routes/px-a', json={'weight': 0}).status_code, 400)
        self.assertEqual(self.client.post('/api/proxy-routes/px-a/auto-assign',
                                          json={'count': 1}).json()['updated'], 1)
        self.assertEqual(self.client.post('/api/proxy-routes/px-a/accounts',
                                          json={'files': ['workbuddy-two.json'], 'bound': False}
                                          ).json()['updated'], 1)
        self.assertEqual(self.client.put('/api/settings/proxy-pool', json={'enabled': True}).status_code,
                         200)
        self.inspect.assert_not_called()
        self.schedule.assert_not_called()

    def test_custom_source_directory_and_nested_file(self) -> None:
        for weight, mounts, needed in (
            (1, [{'Destination': '/conf'}], False),
            (2, [{'Source': str(self.cfg.parent), 'Destination': '/elsewhere'}], False),
            (3, [{'Source': str(self.cfg), 'Destination': '/custom/settings.json'}], True),
            (4, [{'Destination': '/app'}, {'Destination': '/app/config.json'}], True),
        ):
            with self.subTest(mounts=mounts):
                self.inspect.return_value.stdout = json.dumps(mounts).encode()
                body = self.client.put('/api/proxy-routes/px-a', json={'weight': weight}).json()
                self.assertEqual(body['reload_scheduled'], needed)
                self.assertNotIn('reload_hint', body)
        self.assertEqual(self.schedule.call_count, 2)

    def test_unknown_mounts_and_no_socket_never_claim_success(self) -> None:
        self.inspect.side_effect = [
            subprocess.CalledProcessError(1, 'docker', stderr=b'secret'),
            FileNotFoundError(), subprocess.TimeoutExpired('docker', 4),
            mock.Mock(stdout=b'not json'), mock.Mock(stdout=b'null'), mock.Mock(stdout=b'[]')]
        for weight in range(1, 7):
            body = self.client.put('/api/proxy-routes/px-a', json={'weight': weight}).json()
            self.assertFalse(body['reload_scheduled'])
            self.assertEqual(body['reload_hint'], 'unknown')
            self.assertEqual(self._routes()['px-a']['weight'], weight)
            self.assertNotIn('secret', str(body))
        self.schedule.assert_not_called()

    def test_explicit_file_requires_control_and_loop(self) -> None:
        config.WB2API_CONFIG_MOUNT = 'file'
        self.control.return_value = False
        body = self.client.put('/api/proxy-routes/px-a', json={'weight': 3}).json()
        self.assertFalse(body['reload_scheduled'])
        self.assertEqual(body['reload_hint'], 'manual')
        self.schedule.assert_not_called()
        self.control.return_value = True
        self.schedule.side_effect = None
        self.schedule.return_value = False
        body = self.client.put('/api/proxy-routes/px-a', json={'weight': 4}).json()
        self.assertEqual(body['reload_hint'], 'manual')
        self.schedule.return_value = True
        body = self.client.put('/api/proxy-routes/px-a', json={'weight': 5}).json()
        self.assertTrue(body['reload_scheduled'])
        self.inspect.assert_not_called()

    def test_hot_reload_needs_no_docker_access(self) -> None:
        for i, mode in enumerate(('docker', 'native', 'systemd'), start=1):
            config.WB2API_MODE = mode
            config.WB2API_CONFIG_MOUNT = 'directory' if mode == 'docker' else 'file'
            body = self.client.put('/api/proxy-routes/px-a', json={'weight': i}).json()
            self.assertFalse(body['reload_scheduled'])
            self.assertNotIn('reload_hint', body)
        self.inspect.assert_not_called()
        self.schedule.assert_not_called()
        self.control.assert_not_called()

    def test_concurrent_settings_and_route_edits_preserve_both(self) -> None:
        start = Barrier(5, timeout=10)

        def edit(i: int):
            start.wait()
            if i:
                proxyroutes.upsert(f'route-{i}', 'http://h:8080')
            else:
                wb2api.save_upstream_config({'reasoning_as_content': True})

        with ThreadPoolExecutor(max_workers=5) as pool:
            list(pool.map(edit, range(5)))
        cfg = json.loads(self.cfg.read_text(encoding='utf-8'))
        self.assertTrue(cfg['reasoning_as_content'])
        self.assertEqual(set(cfg['proxies']), {'px-a', 'route-1', 'route-2', 'route-3', 'route-4'})
        self.assertEqual(cfg['api_key'], 'wbk_keep-me')

    def test_compose_mount_defaults(self) -> None:
        root = Path(__file__).resolve().parents[2]
        standalone = yaml.safe_load((root / 'docker-compose.yml').read_text(encoding='utf-8'))
        full = yaml.safe_load((root / 'docker-compose.full.yml').read_text(encoding='utf-8'))
        self.assertEqual(standalone['services']['workbuddy-manager']['environment']
                         ['WB2API_CONFIG_MOUNT'], '${WB2API_CONFIG_MOUNT:-auto}')
        self.assertEqual(full['services']['workbuddy-manager']['environment']
                         ['WB2API_CONFIG_MOUNT'], 'directory')
        self.assertTrue(any(v.endswith(':/conf') for v in full['services']['workbuddy2api']['volumes']))


class DockerProxyReloadWorkerTest(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_reports_failure_and_later_reload_still_works(self) -> None:
        # 锁住队列，先提交两次修改再放行，验证合并与第二次保存的恢复路径。
        lock = asyncio.Lock()
        self.enterContext(mock.patch.multiple(
            reload, _lock=lock, _worker=None, _pending=False, COALESCE_SECONDS=0,
            _state={**reload.state(), 'restart_count': 0}))
        self.enterContext(mock.patch.multiple(
            config, WB2API_MODE='docker', WB2API_CONTAINER='upstream-test', WB2API_CONFIG_MOUNT='file'))
        self.enterContext(mock.patch.object(reload.updater, 'can_control_docker', return_value=True))
        self.enterContext(mock.patch.object(wb2api, '_DOCKER_RESTART_TIMEOUT', 0.05))
        hung = mock.Mock(communicate=asyncio.Event().wait)
        done = mock.Mock(returncode=0, communicate=mock.AsyncMock(return_value=(b'', b'')))
        child = self.enterContext(mock.patch.object(asyncio, 'create_subprocess_exec',
                                                     side_effect=[hung, done]))
        async with lock:
            for _ in range(2):
                self.assertTrue((await reload.proxy_routes_changed())['reload_scheduled'])
        await asyncio.wait_for(reload._worker, timeout=5)
        hung.kill.assert_called_once_with()
        child.assert_awaited_once()
        state = reload.state()
        self.assertFalse(state['running'] or state['pending'])
        self.assertFalse(state['last_ok'])
        self.assertIn('docker restart', state['last_message'])
        self.assertTrue((await reload.proxy_routes_changed())['reload_scheduled'])
        await asyncio.wait_for(reload._worker, timeout=5)
        self.assertTrue(reload.state()['last_ok'])
        self.assertEqual(reload.state()['restart_count'], 2)


class ProxyDailyProbeApiTest(_Base):
    def test_daily_probe_requires_explicit_opt_in_and_persists_without_changing_routes(self):
        endpoint = '/api/settings/proxy-probe'
        original = self.cfg.read_bytes()
        with mock.patch.object(proxyroutes, 'probe_route') as outbound:
            self.assertIs(self.client.get('/api/proxy-routes').json()['probe_daily'], False)
            for invalid in ({}, {'enabled': None}, {'enabled': 1}, {'enabled': 'false'}):
                self.assertEqual(self.client.put(endpoint, json=invalid).status_code, 400)
            self.assertIs(self.client.get('/api/proxy-routes').json()['probe_daily'], False)
            for value in (True, True, False):
                response = self.client.put(endpoint, json={'enabled': value})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), {'enabled': value})
                self.assertIs(db.get_setting('proxy_probe_daily'), value)
                self.assertIs(self.client.get('/api/proxy-routes').json()['probe_daily'], value)
        outbound.assert_not_called()
        self.assertEqual(self.cfg.read_bytes(), original)

    def test_daily_probe_rejects_api_tokens_and_viewers(self):
        def by_token(request: Request):
            request.state.token_id = 42
            return ADMIN

        overrides = self.client.app.dependency_overrides
        del overrides[security.require_session_admin]
        for auth in (by_token, lambda: {'username': 'viewer', 'role': 'viewer'}):
            overrides[security.current_user] = auth
            response = self.client.put('/api/settings/proxy-probe', json={'enabled': True})
            self.assertEqual(response.status_code, 403)
            self.assertIs(db.get_setting('proxy_probe_daily', False), False)


class ProxySettingsApiTest(_Base):
    def test_env_is_the_default_source(self) -> None:
        with mock.patch.object(config, 'HTTP_PROXY', 'http://env-proxy:7890'):
            body = self.client.get('/api/settings/proxy').json()
        self.assertEqual(body['source'], 'env')
        self.assertFalse(body['http_configured'])
        self.assertIn('env-proxy', body['env_http_proxy'])
        self.assertEqual(body['effective'], 'http://env-proxy:7890')

    def test_save_overrides_env_and_masks_on_read(self) -> None:
        with mock.patch.object(config, 'HTTP_PROXY', 'http://env-proxy:7890'):
            saved = self.client.put('/api/settings/proxy',
                                    json={'http_proxy': 'socks5://u:pw@h:1080'})
            self.assertEqual(saved.status_code, 200, saved.text)
            body = self.client.get('/api/settings/proxy').json()
        self.assertEqual(body['source'], 'panel')
        self.assertTrue(body['http_configured'])
        self.assertEqual(body['effective'], 'socks5://u:***@h:1080')
        self.assertEqual(body['env_http_proxy'], 'http://env-proxy:7890',
                         '面板设置生效时也要把环境变量的值显示出来（用户要能分辨）')
        self.assertNotIn('pw@', json.dumps(body), '读接口回显了代理密码')
        self.assertEqual(db.get_setting('http_proxy'), 'socks5://u:pw@h:1080',
                         '完整地址应落在面板设置里（服务端要用）')
        self.assertEqual(config.effective_http_proxy(), 'socks5://u:pw@h:1080')

    def test_masked_value_keeps_the_stored_password(self) -> None:
        self.client.put('/api/settings/proxy', json={'http_proxy': 'socks5://u:pw@h:1080'})
        self.client.put('/api/settings/proxy', json={'http_proxy': 'socks5://u:***@h:2080'})
        self.assertEqual(db.get_setting('http_proxy'), 'socks5://u:pw@h:2080')

    def test_masked_value_without_stored_secret_is_rejected(self) -> None:
        response = self.client.put('/api/settings/proxy',
                                   json={'http_proxy': 'socks5://u:***@h:1080'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('***', response.json()['detail'])

    def test_clear_falls_back_to_env(self) -> None:
        self.client.put('/api/settings/proxy', json={'http_proxy': 'http://panel:1111'})
        self.client.put('/api/settings/proxy', json={'http_proxy': ''})
        with mock.patch.object(config, 'HTTP_PROXY', 'http://env-proxy:7890'):
            body = self.client.get('/api/settings/proxy').json()
        self.assertEqual(body['source'], 'env')
        self.assertEqual(body['effective'], 'http://env-proxy:7890')

    def test_global_probe_says_so_when_nothing_is_configured(self) -> None:
        with mock.patch.object(config, 'HTTP_PROXY', ''):
            body = self.client.post('/api/settings/proxy/probe').json()
        self.assertFalse(body['ok'])
        self.assertIn('没有配置', body['error'])


class UpdaterEnvInjectionTest(_Base):
    """面板里配的代理要交给更新器进程（它只认环境变量）。"""

    def test_proxies_are_passed_to_the_updater(self) -> None:
        self.client.put('/api/settings/proxy', json={
            'http_proxy': 'socks5://u:pw@h:1080',
            'update_proxy': 'http://u:pw@up:7890',
        })
        from server.services import updater

        script = self.root / 'update.py'
        script.write_text('# 占位：只为让「脚本存在」这一检查通过\n', encoding='utf-8')
        seen: dict = {}

        class _FakeProc:
            pid = 1

        def fake_popen(cmd, **kwargs):
            seen.update(kwargs.get('env') or {})
            return _FakeProc()

        # LOCK_FILE 也要指到临时目录：不 patch 时它落在仓库的 data/ 下，而
        # `_claim_lock()` 会真的建锁并把 pid 改写成假 worker pid（1）。下次跑
        # 同一用例时 `_lock_active()` 认为更新仍在进行，这条与锁无关的用例就会
        # 莫名其妙变红 —— 套件因此不可重复。
        with mock.patch.object(updater, '_updater_script', return_value=script), \
                mock.patch.object(updater, '_lock_active', return_value=False), \
                mock.patch.object(updater.subprocess, 'Popen', fake_popen), \
                mock.patch.object(updater, '_write_initial_status'), \
                mock.patch.object(updater, 'STATUS_FILE', self.root / 'status.json'), \
                mock.patch.object(updater, 'LOG_FILE', self.root / 'update.log'), \
                mock.patch.object(updater, 'LOCK_FILE', self.root / 'update.lock'):
            ok, message = updater.start_update('manager')
        self.assertTrue(ok, message)
        self.assertEqual(seen.get('WB_HTTP_PROXY'), 'socks5://u:pw@h:1080')
        self.assertEqual(seen.get('WB_UPDATE_PROXY'), 'http://u:pw@up:7890')


if __name__ == '__main__':
    unittest.main()


class ProxyWriteFailureTest(_Base):
    """配置文件读得到、写不进去时必须**说清原因**，不能裸露成 500（issue #341）。

    现场：界面上只弹一句英文 `Internal Server Error`，而真实原因是面板进程对
    `config.json` 没有写权限（只读挂载 / root 属主 / SELinux 标签）。读得到、
    写不了是最迷惑的一种 —— 页面能把线路全列出来，一保存就 500。
    """

    def test_readonly_config_reports_409_with_path(self) -> None:
        real = proxyroutes._atomic_write_json

        def boom(path, payload):
            raise PermissionError(13, 'Permission denied')

        with mock.patch.object(proxyroutes, '_atomic_write_json', side_effect=boom):
            response = self.client.post('/api/proxy-routes',
                                        json={'name': 'px-new', 'url': 'socks5://h.example.dev:1080'})
        self.assertEqual(response.status_code, 409,
                         f'写失败不该是 5xx：{response.status_code} {response.text}')
        detail = response.json()['detail']
        self.assertIn(str(self.cfg), detail, '提示里要有具体文件路径')
        self.assertIn('写权限', detail, '提示里要说清是权限问题')
        self.assertTrue(real)  # 原函数仍在（没被误改）

    def test_write_failure_does_not_touch_the_file(self) -> None:
        """写失败后配置文件必须原样（不能留下半截或丢了别的键）。"""
        before = self.cfg.read_text(encoding='utf-8')
        with mock.patch.object(proxyroutes, '_atomic_write_json',
                               side_effect=OSError('disk full')):
            self.client.post('/api/proxy-routes',
                             json={'name': 'px-new', 'url': 'socks5://h.example.dev:1080'})
        self.assertEqual(self.cfg.read_text(encoding='utf-8'), before)


class DirectRouteBindingTest(unittest.TestCase):
    """账号绑「仅直连」（`__direct__`）不能被当成不存在的线路（issue #342）。

    `__direct__` 是与上游 `DirectRouteName` 同一个保留名，`auths/*.json` 里就写它。
    面板侧此前把它当普通线路名去查表，于是抛「代理线路 '__direct__' 不存在」——
    而这个绑定是**合法**的，上游完全认。
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        cfg = root / 'config.json'
        cfg.write_text(json.dumps({'proxies': {'px-a': 'socks5://h.example.dev:1080'}}),
                       encoding='utf-8')
        for name, value in (('UPSTREAM_CONFIG', cfg), ('HTTP_PROXY', ''),
                            ('DEFAULT_ACCOUNT_PROXY', '')):
            patch = mock.patch.object(config, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_direct_route_returns_empty_not_error(self) -> None:
        from server import config as cfg
        self.assertEqual(cfg.resolve_account_proxy({'proxy': cfg.DIRECT_ROUTE}), '')

    def test_direct_route_bypasses_pool_and_global(self) -> None:
        """即使代理池开着、全局代理配了，也要直连（这才是「仅直连」的语义）。"""
        from server import config as cfg
        with mock.patch.object(cfg, 'proxy_pool_config',
                               return_value={'enabled': True, 'strategy': 'weight', 'interval_seconds': 0}),                 mock.patch.object(cfg, 'pool_routes',
                                  return_value={'px-a': 'socks5://h.example.dev:1080'}),                 mock.patch.object(cfg, 'global_http_proxy',
                                  return_value='http://global.example.dev:3128'):
            self.assertEqual(cfg.resolve_account_proxy({'proxy': cfg.DIRECT_ROUTE}), '')

    def test_unknown_route_still_rejected(self) -> None:
        from server import config as cfg
        with self.assertRaises(ValueError) as ctx:
            cfg.resolve_account_proxy({'proxy': 'px-gone'})
        self.assertIn('不存在', str(ctx.exception))

    def test_constant_matches_upstream_reserved_name(self) -> None:
        """与上游 `internal/upstream/transport.go` 的 DirectRouteName 必须是同一个值。"""
        from server import config as cfg
        self.assertEqual(cfg.DIRECT_ROUTE, '__direct__')
