"""面板查账与网关共享目录的回执。所有账号和 HTTP 响应均为临时模拟数据。"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

import httpx

from server import config, db
from server.routers import accounts
from server.services import credits, filelock, grouppool, poolbalance, realm, tencent, wb2api


def package(code, amount, at=None):
    row = {'PackageCode': code, 'CapacityUnit': 'credits', 'CycleTotalCapacity': amount,
           'CycleUsedCapacity': 0, 'CycleRemainCapacity': amount}
    if at:
        row['CycleEndTime'] = at
    return row


def success(**fields):
    return httpx.Response(200, json={'code': 0, 'data': fields})


class PoolBalanceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = self.root / 'auths'
        self.directory.mkdir()
        self.file = self.directory / 'workbuddy-user.json'
        self.snapshot = self.directory / (
            '.wb-balance-2f3512b5d2a3e9ce0a5a2aede7f97eab59d009c0dcca1aac7cd13a4bdd9454cd.snapshot')
        self.config = self.root / 'config.json'
        self.config.write_text('{"pool":{"credit_floor":100}}', encoding='utf-8')
        self.doc = {'account': {'uid': 'sample-635'}, 'refresh_succeeded_at': int(time.time()) - 10,
                    'auth': {'accessToken': 'fake-at', 'refreshToken': 'fake-rt',
                             'realm': 'cn', 'expiresAt': 2100000000}}
        self.save()
        self.enterContext(mock.patch.multiple(config, AUTH_DIR=self.directory, UPSTREAM_CONFIG=self.config,
                                              CHECKIN_DELAY_MIN_SECONDS=0, CHECKIN_DELAY_MAX_SECONDS=0))
        self.enterContext(mock.patch.multiple(credits, _cache={}, _pending_checks={}, _restrictions={}, _waits={}))
        self.enterContext(mock.patch.object(wb2api, '_SESSION_DEAD_CACHE', {'at': 0, 'set': set()}))
        self.enterContext(mock.patch.object(wb2api, 'get_status', return_value={'connected': True, 'accounts': []}))
        self.enterContext(mock.patch.object(realm, 'global_enabled', return_value=True))
        settings = {}
        self.enterContext(mock.patch.object(db, 'get_setting', side_effect=settings.get))
        self.enterContext(mock.patch.object(db, 'set_setting', side_effect=settings.__setitem__))
        self.enterContext(mock.patch.object(db, 'add_task_logs'))
        self.done = self.enterContext(mock.patch.object(db, 'checkin_done_since', return_value={}))
        self.logs = self.enterContext(mock.patch.object(db, 'add_checkin_log'))
        self.checkin = self.enterContext(mock.patch.object(tencent, 'checkin', return_value=(0, 'ok')))
        self.enterContext(mock.patch.object(credits, '_save_wait'))
        self.enterContext(mock.patch.object(tencent, '_account_http_client', self.client))
        self.calls = []
        self.responses = []
        self.at = int(time.time()) + 86400

    def save(self):
        self.file.write_text(json.dumps(self.doc), encoding='utf-8')

    def client(self, *_):
        async def reply(request):
            self.calls.append(request.url.path)
            item = self.responses.pop(0)
            return await item() if callable(item) else item
        return httpx.AsyncClient(transport=httpx.MockTransport(reply))

    async def query(self, response=None, *, force=True, strict=False, directory=None):
        if response is not None:
            self.responses.append(response)
        directory = directory or self.directory
        auth = accounts._auth_dict(wb2api.read_account_file(self.file.name, directory), directory)
        auth.update(_credit_file=self.file.name, _strict_credits=strict)
        return await credits.get_credits(auth, force=force, record=False)

    def snapshot_data(self):
        return json.loads(self.snapshot.read_text(encoding='ascii'))

    async def test_exact_signed_snapshot_matches_gateway_fixture_and_cache_does_not_renew(self):
        body = success(Packages=[package('long', 100, 1900086400), package('undated', 3911),
                                 package('first', '50.12345677', 1900003600),
                                 package('small', '0.00000001', 1900003600)])
        when = 1900000000123456700
        self.doc['refresh_succeeded_at'] = 1800000000
        self.save()
        with mock.patch.object(time, 'time_ns', return_value=when), \
                mock.patch.object(time, 'time', return_value=when / 1e9):
            result = await self.query(body)
            self.assertEqual(result[:2], (True, 4061.12345678))
            self.assertEqual(self.snapshot_data(), {
                'started_at_ns': when, 'credits_e8': 406112345678,
                'expiries': [[1900003600, 5012345678], [1900086400, 10000000000]],
                'proof': 'fc208666d88da8dd1686268467eb2c95916431a9612da054f4b8a4a7afef892b',
            })
            before = self.snapshot.stat()
            self.assertTrue((await self.query(force=False))[3])
            self.assertEqual(self.snapshot.stat().st_mtime_ns, before.st_mtime_ns)
            self.assertEqual(len(self.calls), 1)
        self.assertEqual([r['file'] for r in wb2api.list_auth_accounts(self.directory)], [self.file.name])
        if os.name == 'posix':
            self.assertEqual(before.st_mode & 0o777, 0o600)

    async def test_group_strict_disabled_and_changed_session_never_publish(self):
        response = success(Packages=[package('a', 10, self.at)])
        other = self.root / 'another'
        other.mkdir()
        (other / self.file.name).write_bytes(self.file.read_bytes())
        self.assertTrue((await self.query(response, directory=other))[0])
        self.assertFalse(list(other.glob('*.snapshot')))
        self.assertTrue((await self.query(response, strict=True))[0])
        original = self.file
        self.file = self.file.rename(self.file.with_suffix('.json.disabled'))
        self.assertTrue((await self.query(response))[0])
        self.file = self.file.rename(original)

        async def rotate():
            self.doc['auth']['refreshToken'] = 'another-rt'
            self.save()
            return response

        self.assertFalse((await self.query(rotate))[0])
        self.assertFalse(self.snapshot.exists())

    async def test_late_reply_does_not_replace_newer_values(self):
        entered, finish = asyncio.Event(), asyncio.Event()

        async def old():
            entered.set()
            await finish.wait()
            return success(Packages=[package('old', 89)])

        task = asyncio.create_task(self.query(old))
        await asyncio.wait_for(entered.wait(), 3)
        try:
            await self.query(success(Packages=[package('new', 4061, self.at)]))
        finally:
            finish.set()
        result = await task
        self.assertTrue(result[3])
        self.assertEqual(self.snapshot_data()['credits_e8'], 4061 * 10**8)
        self.assertEqual(self.snapshot_data()['expiries'], [[self.at, 4061 * 10**8]])

    async def test_exact_batches_and_unverifiable_details(self):
        free = 'TCACA_code_007_nzdH5h4Nl0'
        for amount, expected in [(3, [[self.at, 300000000]]), (4, [])]:
            self.responses.extend([success(Packages=[package(free, 3)]), success(Accounts=[
                {'PackageCode': free, 'CycleCapacityRemainPrecise': str(amount), 'CycleEndTime': self.at}])])
            self.assertTrue((await self.query())[0])
            self.assertEqual(self.snapshot_data()['expiries'], expected)
        self.assertEqual(len(self.calls), 4)

    async def test_only_general_balance_when_model_specific_credits_cannot_be_attributed(self):
        regular, special = package('general', '5.00000001', self.at), package('extra', 30, self.at)
        groups = []
        for row, kind in [(regular, 'benefit'), (special, 'model_exclusive')]:
            group = {**row, 'Kind': kind}
            del group['PackageCode'], group['CycleEndTime']
            groups.append(group)
        result = await self.query(success(Packages=[regular, special], CreditGroups=groups))
        self.assertEqual(result[:2], (True, 35.00000001))
        self.assertEqual(self.snapshot_data()['credits_e8'], 500000001)
        self.assertEqual(self.snapshot_data()['expiries'], [])
        self.assertIsNone(credits.cached_expiring_credits(grouppool._parse_group_account(self.file, self.doc)))

    async def test_enterprise_unlimited_and_legacy_accounts(self):
        self.doc['account']['enterpriseId'] = 'org'
        self.save()
        self.assertTrue((await self.query(success(limitNum=-1, credit=100)))[0])
        self.assertFalse(self.snapshot.exists())
        await self.query(success(limitNum=500, credit=90, enterpriseId='org', uid='sample-635'))
        self.assertEqual(self.snapshot_data()['credits_e8'], 410 * 10**8)
        self.doc['account'].pop('enterpriseId')
        self.save()
        result = await self.query(success(Accounts=[
            {'CapacityRemain': 8, 'CycleEndTime': self.at, 'DeductionEndTime': self.at - 100}]))
        self.assertEqual(result[5][0]['at'], self.at)
        self.assertEqual(self.snapshot_data()['expiries'], [[self.at, 8 * 10**8]])

    async def test_incomplete_wrong_owner_stale_and_refusals_do_not_publish(self):
        for response in [
            success(Packages=[]),
            success(Packages=[package('a', 10, self.at)], CreditGroups=[{}]),
            success(Packages=[package('a', 10, self.at)], TotalCredits=999),
            success(Packages=[package('a', 10, int(time.time()) - 1)]),
            success(Packages=[package('a', 10)], uid='another-user'),
            success(Accounts=[{'CapacityRemain': -8}]),
            httpx.Response(403, json={'code': 12153}),
            httpx.Response(200, headers={'Age': '1'}, json={'code': 0, 'data': {'Packages': [package('a', 10)]}}),
        ]:
            with self.subTest(response=response):
                await self.query(response)
                self.assertFalse(self.snapshot.exists())
        self.assertFalse(self.responses)

    async def test_read_only_directory_and_atomic_replacement_failure_are_nonfatal(self):
        with mock.patch.object(poolbalance.tempfile, 'mkstemp', side_effect=PermissionError('private-path')):
            with self.assertLogs(poolbalance.__name__) as records:
                self.assertEqual((await self.query(success(Packages=[package('a', 42)])))[:2], (True, 42))
            self.assertNotIn('private-path', str(records.output))
        self.assertFalse(self.snapshot.exists())
        await self.query(success(Packages=[package('a', 100)]))
        with mock.patch.object(poolbalance.os, 'replace', side_effect=OSError):
            with self.assertLogs(poolbalance.__name__):
                self.assertTrue((await self.query(success(Packages=[package('a', 50)])))[0])
        self.assertEqual(self.snapshot_data()['credits_e8'], 100 * 10**8)
        self.assertFalse(list(self.directory.glob('*.tmp')))

    async def test_shared_volume_root_panel_transfers_new_receipt_to_account_owner(self):
        owner = mock.Mock(st_uid=10001, st_mode=0o100600)
        with mock.patch.object(filelock.os, 'fchown', create=True) as share, \
                mock.patch.object(filelock.os, 'geteuid', create=True, return_value=0), \
                mock.patch.object(Path, 'lstat', return_value=owner):
            filelock._share_new_lock(123, self.file)
        share.assert_called_once_with(123, 10001, -1)
        with mock.patch.object(poolbalance, '_share_new_lock') as share:
            await self.query(success(Packages=[package('a', 8)]))
        self.assertEqual(share.call_args.args[1], self.file)

    async def test_invalidated_during_atomic_write_or_too_late_never_publishes(self):
        with mock.patch.object(poolbalance, '_share_new_lock', side_effect=lambda *_: credits.invalidate()):
            self.assertFalse((await self.query(success(Packages=[package('a', 8)])))[0])
        self.assertFalse(self.snapshot.exists())
        self.doc['refresh_succeeded_at'] = int(time.time()) - 1000
        self.save()
        receipt = poolbalance.Observation(time.time_ns() - 121 * 10**9)
        receipt.amounts(Decimal(50), [])
        poolbalance.publish(receipt, self.directory, self.file.name, lambda _: True)
        self.assertFalse(self.snapshot.exists())

    async def test_other_writer_or_renewal_in_progress_and_stale_receipts(self):
        response = success(Packages=[package('a', 13, self.at)])
        with filelock.refresh_lock(self.file):
            self.assertTrue((await self.query(response))[0])
        self.assertFalse(self.snapshot.exists())
        await self.query(response)
        before = self.snapshot.read_bytes()
        stale = poolbalance.Observation(self.snapshot_data()['started_at_ns'] - 1)
        stale.amounts(Decimal(89), [])
        with self.assertLogs(poolbalance.__name__):
            poolbalance.publish(stale, self.directory, self.file.name, lambda _: True)
        self.assertEqual(self.snapshot.read_bytes(), before)
        self.assertFalse(list(self.directory.glob('*.tmp')))

    async def test_linked_target_is_ignored_and_no_temp_file_leaks(self):
        self.snapshot.hardlink_to(self.file)
        before = self.file.read_bytes()
        with self.assertLogs(poolbalance.__name__):
            self.assertTrue((await self.query(success(Packages=[package('a', 13)])))[0])
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(self.snapshot.read_bytes(), before)
        self.assertFalse(list(self.directory.glob('*.tmp')))

    async def test_single_checkin_and_scheduled_one_feed_same_receipt(self):
        self.responses.extend([success(Packages=[package('a', 10)]), success(Packages=[package('a', 20)])])
        result = await accounts.account_checkin(self.file.name, 0, {})
        self.assertEqual(result['credits'], 10)
        self.assertEqual(self.snapshot_data()['credits_e8'], 10 * 10**8)
        row, = wb2api.list_auth_accounts(self.directory)
        self.done.return_value = {'sample-635': int(time.time())}
        key, = credits._cache['sample-635']
        entry = credits._cache['sample-635'][key]
        credits._cache['sample-635'][key] = entry._replace(started=time.time() - 90)
        self.assertTrue(accounts._checkin_needs_request(
            accounts._group(0), row, {('cn', 'sample-635'): self.done.return_value['sample-635']}))
        result = await accounts._checkin_batch(0, scheduled=row, current=lambda: True)
        self.assertTrue(result['already'])
        self.assertEqual(self.snapshot_data()['credits_e8'], 20 * 10**8)
        self.assertEqual(len(self.calls), 2)
        self.checkin.assert_awaited_once()
        self.logs.assert_called_once()

    async def test_no_receipt_when_credentials_issued_after_start_or_expired(self):
        now = int(time.time())
        self.doc['refresh_succeeded_at'] = now + 60
        self.save()
        self.assertTrue((await self.query(success(Packages=[package('a', 10)])))[0])
        self.doc['refresh_succeeded_at'] = now - 86400
        self.doc['auth']['expiresAt'] = now - 1
        self.save()
        self.assertTrue((await self.query(success(Packages=[package('a', 10)])))[0])
        self.assertFalse(self.snapshot.exists())

    async def test_bulk_floor_and_expiry_modes_share_account_pacing_and_skip_repeated_checkin(self):
        self.responses.append(success(Packages=[package('a', 4061, self.at)]))
        out = await accounts.checkin_all(None, {})
        self.assertEqual((out['succeeded'], out['already']), (1, 0))
        self.assertEqual(self.snapshot_data()['credits_e8'], 4061 * 10**8)
        self.done.return_value = {'sample-635': int(time.time())}
        out = await accounts.checkin_all(None, {})
        self.assertEqual((out['total'], out['already']), (0, 1))
        self.assertEqual(len(self.calls), 1)
        credits.invalidate()
        self.config.write_text('{"pool":{"expiring_first":true}}', encoding='utf-8')
        self.responses.append(success(Packages=[package('a', 4000, self.at)]))
        out = await accounts.checkin_all(None, {})
        self.assertEqual((out['total'], out['already']), (0, 1))
        self.assertEqual(self.snapshot_data()['credits_e8'], 4000 * 10**8)
        self.assertEqual(len(self.calls), 2)
        self.checkin.assert_awaited_once()
        self.logs.assert_called_once()

    async def test_local_group_uses_only_its_own_session_without_touching_default_pool(self):
        other = self.root / 'local'
        other.mkdir()
        local = other / self.file.name
        local.write_bytes(self.file.read_bytes())
        group = {'id': 7, 'auth_dir': str(other), 'base_url': config.WB2API_BASE,
                 'local_expiring_first': True, 'local_single_account': False}
        self.responses.append(success(Packages=[package('a', 48, self.at)]))
        with mock.patch.object(accounts, '_group', return_value=group), \
                mock.patch.object(grouppool, 'group_pool_status', return_value={'accounts': []}):
            self.assertEqual((await accounts.checkin_all(7, {}))['succeeded'], 1)
            account = grouppool._parse_group_account(local, self.doc)
            self.assertEqual(credits.cached_expiring_credits(account)[0], 48)
            self.assertIsNone(credits.cached_expiring_credits(grouppool._parse_group_account(self.file, self.doc)))
            group['local_single_account'] = True
            self.assertEqual((await accounts.checkin_all(7, {}))['succeeded'], 1)
        wb2api.get_status.assert_not_awaited()
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(list(other.glob('*.snapshot')))
        self.assertFalse(self.snapshot.exists())

    async def test_completed_checkin_rechecks_if_an_actual_bucket_or_cache_has_expired(self):
        self.done.return_value = {'sample-635': int(time.time()) - 100}
        self.responses.extend(success(Packages=[package('a', n, self.at)]) for n in (10, 20, 30))
        await accounts.checkin_all(None, {})
        cache = credits._cache['sample-635']
        scope, = cache
        cache[scope] = cache[scope]._replace(expiries=[{'amount': 10, 'at': int(time.time()) - 1}])
        await accounts.checkin_all(None, {})
        cache = credits._cache['sample-635']
        cache[scope] = cache[scope]._replace(at=time.time() - credits.TTL_SECONDS - 1)
        await accounts.checkin_all(None, {})
        self.assertEqual(self.snapshot_data()['credits_e8'], 30 * 10**8)
        self.checkin.assert_not_awaited()
        self.logs.assert_not_called()
        self.assertEqual(len(self.calls), 3)

    async def test_no_extra_billing_when_disabled_after_rejection_or_changed_login(self):
        for pool in [{}, {'credit_floor': 0}, {'expiring_first': True, 'expiring_soon': '0'},
                     {'expiring_first': True, 'single_account': True}]:
            self.config.write_text(json.dumps({'pool': pool}), encoding='utf-8')
            self.assertEqual((await accounts.checkin_all(None, {}))['succeeded'], 1)
        self.config.write_text('{"pool":{"credit_floor":100}}', encoding='utf-8')
        self.checkin.return_value = (-3, 'rejected')
        self.assertEqual((await accounts.checkin_all(None, {}))['succeeded'], 0)

        for key in ('accessToken', 'refreshToken'):
            async def changed(*_):
                self.doc['auth'][key] = 'changed'
                self.save()
                return 0, 'ok'

            self.checkin.side_effect = changed
            self.assertEqual((await accounts.checkin_all(None, {}))['succeeded'], 1)
        self.assertFalse(self.calls)

    async def test_failed_bill_does_not_replay_or_cancel_checkin_and_obeys_retry_after(self):
        self.responses.append(httpx.Response(429, headers={'Retry-After': '120'}))
        self.assertEqual((await accounts.checkin_all(None, {}))['succeeded'], 1)
        self.done.return_value = {'sample-635': int(time.time())}
        self.assertEqual((await accounts.checkin_all(None, {}))['already'], 1)
        self.checkin.assert_awaited_once()
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.snapshot.exists())
