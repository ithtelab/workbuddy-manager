import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from server.services import modelrecovery as recovery


class ModelRecoverySchedulerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.group = {'id': None, 'enabled': True, 'auth_dir': '/auths',
                      'base_url': 'http://gateway', 'api_key': 'test'}
        self.account = {'uid': 'u1', 'rate_limited_models': [
            {'model': 'deepseek-v4.1-flash', 'reason': '11102 model not available'}]}
        self.patches = [
            patch.object(recovery.config, 'DATA_DIR', Path(self.temp.name)),
            patch.object(recovery.updater, 'is_running', return_value=False),
            patch.object(recovery.upstreamsvc, 'list_upstreams', return_value=[self.group]),
            patch.object(recovery.wb2api, 'get_status', new=AsyncMock(return_value={'connected': True, 'accounts': [self.account]})),
            patch.object(recovery.wb2api, 'list_auth_accounts', return_value=[{'uid': 'u1', 'file': 'workbuddy-u1.json'}]),
            patch.object(recovery.asyncio, 'sleep', new=AsyncMock()),
        ]
        for p in self.patches:
            p.start(); self.addCleanup(p.stop)
        recovery._entries = {}

    async def test_automatic_success_after_first_delay(self):
        with patch.object(recovery, '_probe', new=AsyncMock(return_value={'status': 'ok', 'gateway_synced': True})) as probe:
            self.assertEqual((await recovery.run_once(1000))['checked'], 0)
            self.assertEqual((await recovery.run_once(1030))['recovered'], 1)
            probe.assert_awaited_once_with(self.group, 'workbuddy-u1.json', 'deepseek-v4.1-flash', 'u1')
            self.assertEqual(recovery._entries, {})

    async def test_known_real_quota_is_never_probed_early(self):
        self.account['rate_limited_models'][0]['reason'] = '6004 model rate limit'
        with patch.object(recovery, '_probe', new=AsyncMock()) as probe:
            await recovery.run_once(1000)
            await recovery.run_once(5000)
            probe.assert_not_awaited()

    async def test_failed_probe_backs_off_and_persists(self):
        with patch.object(recovery, '_probe', new=AsyncMock(return_value={'status': 'no_model'})) as probe:
            await recovery.run_once(1000)
            await recovery.run_once(1030)
            await recovery.run_once(1040)
            self.assertEqual(probe.await_count, 1)
            recovery._entries = {}
            recovery._load()
            self.assertEqual(next(iter(recovery._entries.values()))['next_at'], 1090)

    async def test_small_probe_failure_respects_reported_reset(self):
        with patch.object(recovery, '_probe', new=AsyncMock(return_value={
            'status': 'rate', 'message': '将在 2026-10-28 10:56:44 UTC+8 重置'})):
            await recovery.run_once(1000)
            await recovery.run_once(1030)
            self.assertGreater(next(iter(recovery._entries.values()))['next_at'], 1030 + 600)

    async def test_disabled_account_is_not_probed(self):
        self.account['manual_disabled'] = True
        with patch.object(recovery, '_probe', new=AsyncMock()) as probe:
            await recovery.run_once(1000)
            await recovery.run_once(5000)
            probe.assert_not_awaited()

    async def test_reserve_skip_preserves_model_block_and_failure_count(self):
        with patch.object(recovery, '_probe', new=AsyncMock(return_value={'status': 'credit_reserve'})) as probe:
            await recovery.run_once(1000)
            entry = next(iter(recovery._entries.values()))
            entry['failures'] = 2
            self.assertEqual((await recovery.run_once(1030))['recovered'], 0)
            self.assertEqual(entry['failures'], 2)
            self.assertGreater(entry['next_at'], 1060)
            await recovery.run_once(1060)
            self.assertEqual(probe.await_count, 1)

    async def test_same_address_group_recovers_only_its_own_missing_model(self):
        from server.routers import accounts
        from server.services import grouppool

        grouppool.reset_state()
        self.addCleanup(grouppool.reset_state)
        self.group.update(id=42, auth_dir=self.temp.name, base_url='http://127.0.0.1:7863')
        path = Path(self.temp.name) / 'workbuddy-u1.json'
        path.write_text('{"account":{"uid":"u1"},"auth":{"accessToken":"test"}}', encoding='utf-8')
        local = grouppool._runtime_for(grouppool._group_key(self.group), 'u1')
        other = grouppool._runtime_for(grouppool._group_key({**self.group, 'id': 43}), 'u1')
        until = time.time() + 600
        local.model_blocks['chat'] = other.model_blocks['chat'] = (until, grouppool._MODEL_MISSING_REASON)
        local.model_blocks['rate'] = (until, grouppool._MODEL_RATE_REASON)
        with patch.object(accounts, '_group', return_value=self.group), \
                patch.object(recovery.upstreamsvc, 'uses_local_group_pool', return_value=True), \
                patch.object(accounts.accountrisk, 'local_pauses', return_value={}), \
                patch.object(grouppool.creditsvc, 'snapshot_entries', return_value={}), \
                patch.object(recovery.wb2api, 'clear_model_block', new=AsyncMock()) as clear, \
                patch.object(accounts.tencent, 'probe_model', return_value={'status': 'ok'}) as probe:
            await recovery.run_once(1000)
            self.assertEqual((await recovery.run_once(1030))['recovered'], 1)
            self.assertEqual(probe.await_args.args[1], 'chat')
            manual = await accounts.probe_models(
                {'accounts': [path.name], 'models': ['rate']}, upstream_id=42, user={'role': 'admin'})
            self.assertFalse(manual['results'][0]['gateway_synced'])
            recovery.wb2api.get_status.assert_not_awaited()
            clear.assert_not_awaited()
        self.assertEqual(set(local.model_blocks), {'rate'})
        self.assertEqual(set(other.model_blocks), {'chat'})

    async def test_disabled_or_conflicting_file_is_never_selected_for_recovery(self):
        with patch.object(recovery.wb2api, 'list_auth_accounts', return_value=[
                {'file': 'workbuddy-u1.json', 'uid': 'u1', 'credit_reserve_conflict': True},
                {'file': 'workbuddy-copy.json.disabled', 'uid': 'u1'},
        ]), patch.object(recovery, '_probe', new=AsyncMock()) as probe:
            await recovery.run_once(1000)
            await recovery.run_once(1030)
            probe.assert_not_awaited()

    async def test_replaced_uid_cannot_receive_a_queued_probe(self):
        from server.routers import accounts

        with patch.object(accounts, '_group', return_value=self.group), \
                patch.object(recovery.wb2api, 'read_account_file', return_value={'account': {'uid': 'u2'}}), \
                patch.object(accounts, 'probe_models', new=AsyncMock()) as probe:
            await recovery.run_once(1000)
            self.assertEqual((await recovery.run_once(1030))['recovered'], 0)
            probe.assert_not_awaited()

    async def test_missing_admin_route_stops_rechecking(self):
        with patch.object(recovery, '_probe', new=AsyncMock(return_value={'status': 'ok', 'gateway_sync_skipped': True})):
            await recovery.run_once(1000)
            self.assertEqual((await recovery.run_once(1030))['checked'], 1)
            self.assertEqual(recovery._entries, {})

    async def test_one_account_is_checked_once_per_scan(self):
        self.account['rate_limited_models'].append({'model': 'glm-5.3', 'reason': '11102 model not available'})
        with patch.object(recovery, '_probe', new=AsyncMock(return_value={'status': 'ok', 'gateway_synced': True})) as probe:
            await recovery.run_once(1000)
            self.assertEqual((await recovery.run_once(1030))['checked'], 1)
            self.assertEqual(probe.await_count, 1)

    async def test_skips_when_update_running_without_calling_read_status(self):
        with patch.object(recovery.updater, 'is_running', return_value=True), \
             patch.object(recovery.updater, 'read_status') as read_status:
            self.assertEqual(await recovery.run_once(1000), {'checked': 0, 'recovered': 0})
        read_status.assert_not_called()

    async def test_run_once_never_calls_read_status_or_docker(self):
        with patch.object(recovery.updater, 'read_status') as read_status, \
             patch.object(recovery.updater, 'can_control_docker') as probe_docker:
            await recovery.run_once(1000)
        read_status.assert_not_called()
        probe_docker.assert_not_called()
