"""续期巡检按目录尊重国际版关停状态，测试不读真实账号、不出站。"""
import unittest
from pathlib import Path
from unittest import mock

from server import config, upstreamsvc
from server.services import grouppool, realm, renew, wb2api


class RenewRealmStatusTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.files = {}
        self.groups = []
        root = Path('renew-realm-fixtures').resolve()
        self.default = {'is_default': True, 'base_url': 'http://127.0.0.1:9',
                        'auth_dir': str(root), 'api_key': 'default-key'}

        def patch(*args, **kwargs):
            return self.enterContext(mock.patch.object(*args, **kwargs))

        patch(config, 'AUTH_DIR', root)
        patch(config, 'http_client', side_effect=AssertionError('unexpected network request'))
        patch(realm, 'global_enabled', return_value=True)
        patch(upstreamsvc, 'default_upstream', return_value=self.default)
        patch(upstreamsvc, 'list_upstreams', return_value=self.groups)
        patch(wb2api, 'list_auth_accounts', side_effect=lambda d: list(self.files.get(d, {}).values()))
        patch(wb2api, 'read_account_file', side_effect=lambda name, d: self.files[d][name])
        self.remote = patch(wb2api, 'get_status', return_value={'accounts': []})
        self.local = patch(grouppool, 'group_pool_status', return_value={'accounts': []})
        self.wait = patch(renew.taskpacing.AccountPacer, 'wait')
        self.save = patch(renew, 'refresh_and_save', return_value=(True, 'ok', {}))
        patch(renew, '_record')

    def add(self, uid, directory=None, edition='global', expires=100):
        name = f'workbuddy-{uid}.json'
        self.files.setdefault(directory, {})[name] = {
            'file': name, 'uid': uid, 'realm': edition, 'expires_at': expires,
            'access_token': 'test-at', 'refresh_token': 'test-rt',
        }

    async def test_plan_and_automatic_renewal_honor_pause_then_reopen(self):
        self.add('abroad')
        self.remote.return_value = {'accounts': [{'uid': 'abroad', 'realm_unavailable': True}]}
        for force in (False, True):
            result = await renew.refresh_all(force=force, now=99)
            self.assertEqual(result, {'checked': 0, 'renewed': 0, 'failed': 0, 'skipped': 1})
        self.wait.assert_not_awaited()
        self.save.assert_not_awaited()
        self.remote.return_value = {'accounts': [{'uid': 'abroad', 'realm_unavailable': False}]}
        self.assertEqual((await renew.renew_once(now=99))['renewed'], 1)
        self.save.assert_awaited_once()
        self.assertEqual(self.remote.await_count, 3)

    async def test_mixed_groups_only_query_own_status_once(self):
        other = config.AUTH_DIR.parent / 'other'
        local = config.AUTH_DIR.parent / 'local'
        self.groups.extend([
            {'id': 1, 'auth_dir': str(other), 'base_url': 'http://127.0.0.1:1', 'api_key': 'other-key'},
            {'id': 2, 'auth_dir': str(local), 'base_url': self.default['base_url']},
        ])
        for directory in (None, other, local):
            self.add('same', directory)
            self.add('another', directory)
        self.add('domestic', edition='cn')
        self.remote.side_effect = [
            {'accounts': [{'uid': 'same', 'realm_unavailable': True}]},
            {'accounts': [{'uid': 'another', 'realm_unavailable': True}]},
        ]
        self.local.return_value = {'accounts': [{'uid': 'another', 'realm_unavailable': True}]}
        result = await renew.refresh_all(force=True)
        self.assertEqual((result['renewed'], result['skipped']), (4, 3))
        self.assertEqual(self.remote.await_args_list, [
            mock.call(base_url=self.default['base_url'], api_key='default-key'),
            mock.call(base_url=self.groups[0]['base_url'], api_key='other-key'),
        ])
        self.local.assert_called_once_with(self.groups[1])
        self.assertEqual([(c.args[1], c.args[2]['uid']) for c in self.save.await_args_list],
                         [(None, 'another'), (None, 'domestic'), (other, 'same'), (local, 'same')])

    async def test_no_status_for_domestic_or_not_due(self):
        self.add('domestic', edition='cn')
        self.add('later', expires=9999999999)
        self.assertEqual((await renew.renew_once(now=99))['renewed'], 1)
        self.remote.assert_not_awaited()
        self.local.assert_not_called()

    async def test_removed_group_does_not_fall_back_to_default(self):
        directory = config.AUTH_DIR.parent / 'removed'
        self.add('same', directory)
        row = next(iter(self.files[directory].values()))
        with mock.patch.object(renew, '_iter_accounts', return_value=[(directory, row)]):
            self.assertEqual((await renew.refresh_all(force=True))['skipped'], 1)
        self.remote.assert_not_awaited()
        self.local.assert_not_called()
        self.save.assert_not_awaited()

    async def test_status_failure_keeps_local_eligibility(self):
        self.add('abroad')
        self.remote.side_effect = TimeoutError()
        self.assertEqual((await renew.refresh_all(force=True))['renewed'], 1)
        self.save.assert_awaited_once()
