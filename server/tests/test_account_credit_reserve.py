"""#599：单账号余额保留值的存储、权限、分组和并发回归。"""
from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import config, security
from server.routers import accounts
from server.services import accountcache, filelock, spendguard, tencent, wb2api


def _document(**fields: object) -> dict:
    return {
        'account': {'uid': 'example', 'nickname': '样例'},
        'auth': {'accessToken': 'private-at', 'refreshToken': 'private-rt'},
        'device_token': 'private-dt', 'weight': 2, 'skip_tasks': True,
        'future_metadata': {'nested': 1}, **fields,
    }


class ReserveFileTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.path = self.directory / 'workbuddy-custom.json.disabled'
        self.path.write_text(json.dumps(_document()), encoding='utf-8')

    def _save(self, value: object) -> dict:
        return wb2api.set_account_credit_reserve(self.path.name, value, self.directory)

    def _read(self) -> dict:
        return json.loads(self.path.read_text(encoding='utf-8'))

    def test_only_changes_top_level_key_and_skips_redundant_writes(self) -> None:
        with mock.patch.object(tencent, '_atomic_write_json', wraps=tencent._atomic_write_json) as write:
            self.assertFalse(self._save(0)['changed'])
            self.assertTrue(self._save(1_000_000)['changed'])
            self.assertEqual(self._read(), _document(credit_reserve=1_000_000))
            self.assertFalse(self._save(1_000_000)['changed'])
            self.assertTrue(self._save(0)['changed'])
            self.assertEqual(self._read(), _document())
            self.assertEqual(write.call_count, 2)

    def test_invalid_stored_type_is_visible_and_can_be_repaired(self) -> None:
        for invalid in (True, 1.0, None, 'private-invalid', -1, 1_000_001):
            with self.subTest(invalid=invalid):
                self.path.write_text(json.dumps(_document(credit_reserve=invalid)), encoding='utf-8')
                row, = wb2api.list_auth_accounts(self.directory)
                self.assertIs(type(row['credit_reserve']), int)
                self.assertIn('credit_reserve', row['invalid_reason'])
                self.assertNotIn('private-', str(row))
                self.assertTrue(self._save(1)['changed'])
                self.assertIs(type(self._read()['credit_reserve']), int)

    def test_ambiguous_reserve_keys_cannot_be_silently_rewritten(self) -> None:
        for suffix in ('"Credit_Reserve": 75', '"credit_reserve": 75, "credit_reserve": 0'):
            malformed = json.dumps(_document())[:-1] + ', ' + suffix + '}'
            self.path.write_text(malformed, encoding='utf-8')
            for operation in (
                lambda: self._save(0),
                lambda: wb2api.set_account_weight(self.path.name, 2, self.directory),
                lambda: wb2api.set_account_proxy(self.path.name, 'route', self.directory),
                lambda: wb2api.set_account_skip_tasks(self.path.name, False, self.directory),
                lambda: tencent.update_auth_tokens(self.path.name, {'access_token': 'new'}, self.directory),
                lambda: tencent.write_auth_file({'uid': 'example', 'access_token': 'new',
                                                'expires_at': 0}, self.directory),
            ):
                with self.assertRaises(ValueError):
                    operation()
                self.assertEqual(self.path.read_text(encoding='utf-8'), malformed)
        # 未知嵌套字段不属于账号保留值配置。
        nested = _document(meta={'Credit_Reserve': 'not-configuration'})
        self.path.write_text(json.dumps(nested), encoding='utf-8')
        self._save(20)
        self.assertEqual(self._read(), dict(nested, credit_reserve=20))

    def test_relogin_and_refresh_keep_value_in_renamed_disabled_file(self) -> None:
        self._save(80)
        login = {'uid': 'example', 'access_token': 'new', 'expires_at': 123}
        self.assertEqual(tencent.write_auth_file(login, self.directory), (self.path.name, True))
        tencent.update_auth_tokens(self.path.name, {'access_token': 'renewed'}, self.directory)
        saved = self._read()
        self.assertEqual(saved['credit_reserve'], 80)
        self.assertEqual(saved['auth']['accessToken'], 'renewed')
        self.assertEqual(saved['device_token'], 'private-dt')
        self.assertTrue(saved['skip_tasks'])
        self.assertEqual(saved['weight'], 2)
        tencent.write_auth_file(dict(login, credit_reserve=0), self.directory)
        self.assertNotIn('credit_reserve', self._read())

    def test_upstream_flat_file_refresh_and_relogin_do_not_create_duplicate(self) -> None:
        raw = {'uid': 'example', 'accessToken': 'private-at', 'refreshToken': 'private-rt'}
        self.path.write_text(json.dumps(raw), encoding='utf-8')
        self._save(100)
        row, = wb2api.list_auth_accounts(self.directory)
        self.assertEqual((row['uid'], row['credit_reserve'], row['invalid_reason']), ('example', 100, ''))
        tencent.update_auth_tokens(self.path.name, {'access_token': 'renewed'}, self.directory)
        self.assertEqual(self._read()['accessToken'], 'renewed')
        self.assertNotIn('auth', self._read())
        login = {'uid': 'example', 'access_token': 'login', 'expires_at': 123}
        self.assertEqual(tencent.write_auth_file(login, self.directory), (self.path.name, True))
        self.assertEqual(self._read()['credit_reserve'], 100)
        self.assertCountEqual(self.directory.iterdir(), [self.path, filelock.refresh_lock_path(self.path)])

    def test_rebuild_does_not_erase_an_unreadable_or_invalid_setting(self) -> None:
        login = {'uid': 'example', 'access_token': 'login', 'expires_at': 123}
        path = self.directory / 'workbuddy-example.json'
        self.path.rename(path)
        for content in ('{', '[]', json.dumps(_document(credit_reserve=False))):
            path.write_text(content, encoding='utf-8')
            with self.assertRaises(ValueError):
                tencent.write_auth_file(login, self.directory)
            self.assertEqual(path.read_text(encoding='utf-8'), content)

    def test_refuses_traversal_symlink_and_corrupt_files(self) -> None:
        for name in ('../workbuddy-a.json', 'other.json', 'workbuddy-a.json.tmp'):
            with self.assertRaises(ValueError):
                wb2api.set_account_credit_reserve(name, 1, self.directory)
        link = self.directory / 'workbuddy-link.json'
        try:
            link.symlink_to(self.path)
        except OSError:  # Windows 未授予创建符号链接的权限时仍验证拒绝路径。
            link.write_bytes(self.path.read_bytes())
            with mock.patch.object(Path, 'is_symlink', return_value=True), self.assertRaises(ValueError):
                wb2api.set_account_credit_reserve(link.name, 1, self.directory)
        else:
            with self.assertRaises(ValueError):
                wb2api.set_account_credit_reserve(link.name, 1, self.directory)
        self.assertEqual(self._read(), _document())
        for bad in ('[1]', '{"auth":false}', '{"auth":'):
            self.path.write_text(bad, encoding='utf-8')
            with self.assertRaises(ValueError):
                self._save(1)
            self.assertEqual(self.path.read_text(encoding='utf-8'), bad)

    def test_interleaved_external_refresh_rereads_and_never_clobbers(self) -> None:
        original = wb2api._read_account_json

        def refreshing(path: Path) -> dict:
            snapshot = original(path)
            refreshed = original(path)
            refreshed['auth']['accessToken'] += '-new'
            path.write_text(json.dumps(refreshed), encoding='utf-8')
            return snapshot

        with mock.patch.object(wb2api, '_read_account_json', side_effect=refreshing):
            with self.assertRaises(OSError):
                self._save(10)
        self.assertNotIn('credit_reserve', self._read())
        self.assertEqual(self._read()['auth']['accessToken'], 'private-at-new-new-new')
        # 第一次读期间令牌刚被替换，下一次读取稳定。
        reads = iter((refreshing, original))
        with mock.patch.object(wb2api, '_read_account_json', side_effect=lambda p: next(reads)(p)):
            self._save(10)
        self.assertEqual(self._read()['auth']['accessToken'], 'private-at-new-new-new-new')
        self.assertEqual(self._read()['credit_reserve'], 10)
        self.assertCountEqual(self.directory.iterdir(), [self.path, filelock.refresh_lock_path(self.path)])

    def test_refresh_during_fsync_is_detected_before_replace(self) -> None:
        def external_write(_fd: int) -> None:
            if sync.call_count == 1:
                updated = self._read()
                updated['auth']['accessToken'] = 'saved-during-fsync'
                self.path.write_text(json.dumps(updated), encoding='utf-8')

        with mock.patch.object(tencent.os, 'fsync', side_effect=external_write) as sync:
            self._save(2)
        self.assertEqual(sync.call_count, 2)
        self.assertEqual(self._read()['auth']['accessToken'], 'saved-during-fsync')
        self.assertEqual(self._read()['credit_reserve'], 2)
        self.assertCountEqual(self.directory.iterdir(), [self.path, filelock.refresh_lock_path(self.path)])


class ReserveRouteTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.path = base / 'workbuddy-example.json'
        self.path.write_text(json.dumps(_document()), encoding='utf-8')
        self.url = f'/api/accounts/{self.path.name}/credit-reserve'
        self.other = base / 'second' / self.path.name
        self.other.parent.mkdir()
        self.other.write_bytes(self.path.read_bytes())
        default = {'id': None, 'is_default': True, 'auth_dir': str(base), 'name': '默认',
                   'base_url': 'http://127.0.0.1', 'api_key': ''}
        self.group = default
        groups = {2: dict(default, id=2, is_default=False, auth_dir=str(self.other.parent)),
                  3: dict(default, id=3, is_default=False, auth_dir='')}
        self._patch(accounts.upstreamsvc, 'default_upstream', return_value=default)
        self._patch(accounts.upstreamsvc, 'get_upstream', side_effect=groups.get)
        self._patch(accounts.upstreamsvc, 'uses_local_group_pool', return_value=False)
        self._patch(accounts.reload, 'request_reload_or_restart')
        self._patch(accounts, '_PROBE_ACCOUNT_GAP_SECONDS', new=0)
        self.restart = self._patch(accounts.reload, 'request_restart')
        self._patch(security, 'load_users', return_value={})
        self.audit = self._patch(security, 'audit')
        self._patch(wb2api, 'get_status', return_value={'connected': False, 'accounts': []})
        self._patch(wb2api, '_session_dead_cached', return_value=set())
        self._patch(config, 'AUTH_DIR', new=base)
        self._patch(accountcache, '_cache', new={})
        self.invalidate = self._patch(accountcache, 'invalidate', wraps=accountcache.invalidate)
        for name in ('account_added_times', 'account_notes', 'checkin_done_since', 'record_account_added'):
            self._patch(accounts.db, name, return_value={})
        self.app = FastAPI()
        self.app.include_router(accounts.router)
        self.app.dependency_overrides[security.current_user] = lambda: {'role': 'admin'}
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)

    def _patch(self, obj, name, **kwargs):
        patcher = mock.patch.object(obj, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_permissions(self) -> None:
        body = {'credit_reserve': 1}
        self.app.dependency_overrides.clear()
        self.assertEqual(self.client.put(self.url, json=body).status_code, 401)
        self.app.dependency_overrides[security.current_user] = lambda: {'role': 'viewer'}
        self.assertEqual(self.client.put(self.url, json=body).status_code, 403)
        self.assertEqual(self.path.read_bytes(), self.other.read_bytes())
        self.audit.assert_not_called()

    def test_group_isolation_list_cache_audit_and_no_restart(self) -> None:
        def reserve(group: int) -> int:
            r = self.client.get('/api/accounts', params={'upstream_id': group})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertNotIn('private-', r.text)
            return r.json()['accounts'][0]['credit_reserve']

        self.assertEqual([reserve(0), reserve(2)], [0, 0])
        url = self.url + '?upstream_id=2'
        r = self.client.put(url, json={'credit_reserve': 120})
        self.assertEqual(r.json(), {'ok': True, 'file': self.other.name,
                                    'credit_reserve': 120, 'changed': True, 'reload_triggered': False})
        self.assertFalse(self.client.put(url, json={'credit_reserve': 120}).json()['changed'])
        self.invalidate.assert_called_once_with(2)
        self.audit.assert_called_once()
        self.assertIn('credit_reserve=120', str(self.audit.call_args))
        self.assertNotIn('private-', str(self.audit.call_args))
        self.assertEqual([reserve(0), reserve(2)], [0, 120])
        self.assertEqual(self.client.put(url, json={'credit_reserve': 0}).status_code, 200)
        self.assertEqual(reserve(2), 0)
        self.assertNotIn('credit_reserve', json.loads(self.other.read_text(encoding='utf-8')))
        self.restart.assert_not_called()

    def test_expected_uid_rejects_a_stale_dialog_without_disclosing_either_uid(self) -> None:
        for uid in ('', '  ', 5, False, None):
            r = self.client.put(self.url, json={'credit_reserve': 1, 'expected_uid': uid})
            self.assertEqual(r.status_code, 400, r.text)
        r = self.client.put(self.url, json={'credit_reserve': 1, 'expected_uid': 'former-owner'})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertNotIn('former-owner', r.text)
        self.assertNotIn('example', r.text)
        self.assertEqual(self.path.read_bytes(), self.other.read_bytes())
        self.audit.assert_not_called()
        self.invalidate.assert_not_called()
        r = self.client.put(self.url, json={'credit_reserve': 1, 'expected_uid': 'example'})
        self.assertEqual(r.status_code, 200, r.text)

    def test_duplicate_active_uid_blocks_enabling_but_allows_clearing(self) -> None:
        copy = self.path.with_name('workbuddy-copy.json')
        copy.write_text(json.dumps({'uid': 'example', 'accessToken': 'private-copy'}), encoding='utf-8')
        rows = wb2api.list_auth_accounts()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(not row['invalid_reason'] for row in rows))
        r = self.client.put(self.url, json={'credit_reserve': 40})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn('重复文件', r.json()['detail'])
        self.audit.assert_not_called()
        self.path.write_text(json.dumps(_document(credit_reserve=40)), encoding='utf-8')
        rows = self.client.get('/api/accounts').json()['accounts']
        self.assertTrue(all(row['credit_reserve_conflict'] for row in rows))
        self.assertTrue(all('重复文件' in row['invalid_reason'] for row in rows))
        self.assertEqual(self.client.put(self.url, json={'credit_reserve': 0}).status_code, 200)
        self.assertFalse(any(row.get('credit_reserve_conflict') for row in wb2api.list_auth_accounts()))
        copy.rename(copy.with_suffix('.json.disabled'))
        self.assertEqual(self.client.put(self.url, json={'credit_reserve': 40}).status_code, 200)
        self.assertFalse(any(row.get('credit_reserve_conflict') for row in wb2api.list_auth_accounts()))

    def test_pool_reports_active_setting_only_when_verified_and_preserves_configured_value(self) -> None:
        row = {'uid': 'example', 'credit_reserve': 12}
        for value in (0, 1_000_000, None, True, False, 1.0, '9', -1, 1_000_001):
            wb2api.merge_pool_status([row], {'accounts': [{'uid': 'example', 'credit_reserve': value}]})
            self.assertEqual(row['credit_reserve'], 12)
            if type(value) is int and 0 <= value <= 1_000_000:
                self.assertEqual(row['active_credit_reserve'], value)
            else:
                self.assertNotIn('active_credit_reserve', row)
        wb2api.merge_pool_status([row], {'accounts': [{'uid': 'example'}]})
        self.assertNotIn('active_credit_reserve', row)

    def test_ambiguous_put_and_upload_never_disable_a_guard(self) -> None:
        self.path.write_text(json.dumps(_document(credit_reserve=44)), encoding='utf-8')
        before = self.path.read_bytes()
        for suffix in ('"Credit_Reserve": 8, "credit_reserve": 0',
                       '"credit_reserve": 8, "credit_reserve": 0'):
            r = self.client.put(self.url, content='{' + suffix + '}',
                                headers={'content-type': 'application/json'})
            self.assertEqual(r.status_code, 400, r.text)
            bad = json.dumps(_document())[:-1] + ', ' + suffix + '}'
            upload = self.client.post('/api/accounts/upload?overwrite=true',
                                      files={'files': ('accounts.json', '[' + bad + ']')})
            self.assertTrue(upload.json()['rejected'])
            self.assertNotIn('private-', upload.text)
            self.assertEqual(self.path.read_bytes(), before)

    def test_rejections_do_not_mutate_audit_or_disclose_secrets(self) -> None:
        self.path.write_text(json.dumps(_document(credit_reserve=55)), encoding='utf-8')
        self.other.write_bytes(self.path.read_bytes())
        before = self.path.read_bytes()
        for bad in (True, False, 0.0, 1.2, -1, 1_000_001, None, '3', [], {}, 'private-at'):
            r = self.client.put(self.url, json={'credit_reserve': bad})
            self.assertEqual(r.status_code, 400, r.text)
            self.assertNotIn('private-', r.text)
        self.assertEqual(self.client.put(self.url + '?credit_reserve=0', json={}).status_code, 400)
        body = {'credit_reserve': 1}
        self.assertEqual(self.client.put(self.url, json=dict(body, upstream_id=2)).status_code, 400)
        for group_id, code in ((3, 409), (99, 404), ('bad', 422)):
            r = self.client.put(self.url, params={'upstream_id': group_id}, json=body)
            self.assertEqual(r.status_code, code, r.text)
        missing_url = self.url.replace('example', 'missing')
        self.assertEqual(self.client.put(missing_url, json=body).status_code, 404)
        with mock.patch.object(tencent, '_atomic_write_json', side_effect=OSError('private-at')):
            r = self.client.put(self.url, json=body)
            self.assertEqual(r.status_code, 409)
            self.assertNotIn('private-', r.text)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.other.read_bytes(), before)
        self.audit.assert_not_called()
        self.invalidate.assert_not_called()
        self.restart.assert_not_called()

    def test_save_conflict_never_applies_to_a_replacement_account(self) -> None:
        self.path.write_text(json.dumps(_document(credit_reserve=20)), encoding='utf-8')
        replacement = _document(account={'uid': 'another'}, credit_reserve=190)

        def swap(_fd: int) -> None:
            self.path.write_text(json.dumps(replacement), encoding='utf-8')

        with mock.patch.object(tencent.os, 'fsync', side_effect=swap):
            r = self.client.put(self.url, json={'credit_reserve': 0})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(json.loads(self.path.read_text(encoding='utf-8')), replacement)
        self.audit.assert_not_called()
        self.invalidate.assert_not_called()

    def test_export_import_round_trip_rejects_bad_values_and_keeps_omitted(self) -> None:
        self.client.put(self.url, json={'credit_reserve': 25})
        data = self.client.get('/api/accounts/export').content
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            content = json.loads(z.read(self.path.name))

        def upload(doc: dict) -> dict:
            return self.client.post('/api/accounts/upload?upstream_id=2&overwrite=true',
                                    files={'files': ('account.json', json.dumps(doc))}).json()

        with mock.patch.object(tencent, '_atomic_write_json', wraps=tencent._atomic_write_json) as write:
            self.assertTrue(upload(content)['ok'])
            write.assert_called_once()
        flat = {'uid': 'example', 'access_token': 'private-new'}
        self.assertTrue(upload(flat)['ok'])
        saved = json.loads(self.other.read_text(encoding='utf-8'))
        self.assertEqual(saved['credit_reserve'], 25)
        self.assertEqual(saved['device_token'], 'private-dt')
        self.assertEqual(saved['auth']['accessToken'], 'private-new')
        self.assertTrue(upload(dict(content, credit_reserve=False))['rejected'])
        self.assertEqual(json.loads(self.other.read_text(encoding='utf-8')), saved)
        self.assertTrue(upload(dict(flat, credit_reserve=0))['ok'])
        self.assertNotIn('credit_reserve', json.loads(self.other.read_text(encoding='utf-8')))

    def test_probe_paths_keep_invalid_raw_value_for_fail_closed_check(self) -> None:
        self.path.write_text(json.dumps(_document(credit_reserve=None, realm='global')), encoding='utf-8')
        with mock.patch.object(tencent, 'probe_account', return_value=(False, spendguard.PROBE_MESSAGE)) as one, \
                mock.patch.object(tencent, 'probe_model', return_value={'status': 'credit_reserve'}) as model, \
                mock.patch.object(wb2api, 'clear_model_block') as clear:
            test_url = f'/api/accounts/{self.path.name}/test'
            single = self.client.post(test_url)
            self.assertEqual(single.json(), {'ok': False, 'message': spendguard.PROBE_MESSAGE,
                                             'status': 'credit_reserve'})
            one.return_value = (False, 'code=402')
            self.assertEqual(self.client.post(test_url).json(), {'ok': False, 'message': 'code=402'})
            response = self.client.post('/api/accounts/probe-models',
                                        json={'accounts': [self.path.name], 'models': ['test-model']})
            for probe in (one, model):
                self.assertIsNone(probe.call_args.args[0]['credit_reserve'])
                self.assertEqual(probe.call_args.args[0]['realm'], 'global')
                self.assertEqual(probe.call_args.args[0]['_spend_path'], self.path)
            disabled = self.path.with_suffix('.json.disabled')
            self.path.rename(disabled)
            self.client.post(test_url)
            self.assertEqual(one.call_args.args[0]['_spend_path'], disabled)
            self.assertEqual(response.json()['summary']['credit_reserve'], 1)
            clear.assert_not_called()

    def _batch(self):
        response = self.client.post('/api/accounts/probe-models',
                                    json={'accounts': [self.path.name], 'models': ['a', 'b', 'c']})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('private-', response.text)
        return response.json()['results']

    def test_probe_reads_new_settings_after_queueing_and_before_each_model(self) -> None:
        original = accounts._load

        def enqueue_then_save(name, directory):
            raw = original(name, directory)
            if 'credit_reserve' not in raw:
                wb2api.set_account_credit_reserve(name, 50, directory)
            return raw

        async def probe(auth, model):
            if model == 'a':
                wb2api.set_account_credit_reserve(self.path.name, 90, self.path.parent)
                tencent.update_auth_tokens(self.path.name, {'access_token': 'private-new'}, self.path.parent)
            return {'status': 'credit_reserve' if auth['credit_reserve'] == 90 else 'no_model'}

        with mock.patch.object(accounts, '_load', side_effect=enqueue_then_save), \
                mock.patch.object(tencent, 'probe_model', side_effect=probe) as run:
            results = self._batch()
        self.assertEqual([r['status'] for r in results], ['no_model', 'credit_reserve', 'credit_reserve'])
        auths = [call.args[0] for call in run.await_args_list]
        self.assertEqual([a['credit_reserve'] for a in auths], [50, 90, 90])
        self.assertEqual([a['access_token'] for a in auths], ['private-at', 'private-new', 'private-new'])

    def test_probe_stops_if_group_account_or_realm_changes(self) -> None:
        async def change_during_probe(auth, model):
            raw = _document()
            if change == 'group':
                self.group['auth_dir'] = str(self.other.parent)
            elif change == 'uid':
                raw['account']['uid'] = 'replacement'
            elif change == 'realm':
                raw['realm'] = 'global'
            elif change == 'disabled':
                self.path.rename(self.path.with_suffix('.json.disabled'))
                return {'status': 'no_model'}
            elif change == 'removed':
                self.path.unlink()
                return {'status': 'no_model'}
            self.path.write_text(json.dumps(raw), encoding='utf-8')
            return {'status': 'no_model'}

        for change in ('group', 'uid', 'realm', 'removed', 'disabled'):
            with self.subTest(change=change):
                self.group['auth_dir'] = str(self.path.parent)
                self.path.write_text(json.dumps(_document()), encoding='utf-8')
                with mock.patch.object(tencent, 'probe_model', side_effect=change_during_probe) as run, \
                        mock.patch.object(wb2api, 'clear_model_block') as clear:
                    results = self._batch()
                run.assert_awaited_once()
                clear.assert_not_called()
                self.assertEqual([row['code'] for row in results[1:]], ['account_changed'] * 2)
