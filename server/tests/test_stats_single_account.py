"""单账号模式的并发上限取自运行中上游，切换时不丢失其他账号的在途数。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server.routers import stats


class SingleAccountCapacityTest(unittest.IsolatedAsyncioTestCase):
    async def _read(self, accounts: list[dict], *, pool: dict | None = None, **status) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / 'config.json'
            config.write_text(json.dumps({'pool': pool or {}}), encoding='utf-8')
            payload = {'connected': True, 'accounts': accounts, **status}
            with mock.patch.object(stats.config, 'UPSTREAM_CONFIG', config), \
                    mock.patch.object(stats, '_upstream_status_cached', return_value=payload), \
                    mock.patch.object(stats.db, 'query_one', return_value={'n': 0}), \
                    mock.patch.object(stats, '_peaks', return_value={}), \
                    mock.patch.object(stats, '_series', return_value={}):
                return await stats.realtime(days=1, user={'role': 'admin'})

    async def test_each_present_realm_counts_once_but_old_requests_still_count(self) -> None:
        out = await self._read(
            [{'realm': 'cn', 'in_flight': 2}, {'realm': 'global', 'in_flight': 1},
             {'realm': 'cn', 'in_flight': 2}, {'realm': 'global', 'in_flight': 0}],
            pool={'max_in_flight': 2, 'max_in_flight_global': 1},
            single_account={'enabled': True, 'cn': {'state': 'busy'}, 'global': {'state': 'ready'}},
            healthy=4, in_flight_full=3, sticky_sessions=8,
        )
        self.assertEqual(out['capacity'], 3)
        self.assertEqual(out['inflight'], 5)
        self.assertEqual(out['busy_accounts'], 3)
        self.assertEqual(out['accounts_total'], 4)
        self.assertEqual(out['healthy'], 4)
        self.assertEqual(out['full_accounts'], 3)
        self.assertEqual(out['sticky'], 8)

    async def test_configured_but_not_loaded_or_malformed_status_counts_all_accounts(self) -> None:
        for fields in ({}, {'single_account': True}, {'single_account': {}},
                       {'single_account': {'enabled': False}}, {'single_account': {'enabled': 1}},
                       {'single_account': {'enabled': 'true'}}):
            with self.subTest(fields=fields):
                out = await self._read([{}, {}, {'realm': 'global'}],
                                       pool={'single_account': True}, **fields)
                self.assertEqual(out['capacity'], 8)

    async def test_zero_limits_depend_on_populated_realms(self) -> None:
        pool = {'max_in_flight': 0, 'max_in_flight_global': 0}
        for realms, capacity in (([], 0), (['global', 'global'], 2),
                                 (['cn', 'cn'], None), (['cn', 'global'], None)):
            with self.subTest(realms=realms):
                out = await self._read([{'realm': realm} for realm in realms], pool=pool,
                                       single_account={'enabled': True})
                self.assertEqual(out['capacity'], capacity)
                self.assertEqual(out['per_account_limit'], 0)
                self.assertEqual(out['per_account_limit_global'], 2)

    async def test_old_rows_without_realms_share_domestic_capacity(self) -> None:
        out = await self._read([{}, {'realm': None}, {'realm': 'cn'}, {'realm': 'unknown'}],
                               single_account={'enabled': True})
        self.assertEqual(out['capacity'], 3)

    async def test_fixed_counts_cap_capacity_not_actual_inflight(self) -> None:
        accounts = ([{'in_flight': 3}] * 4) + [{'realm': 'global', 'in_flight': 2}]
        for active, single, capacity in (
            ({'limit': 2, 'cn': 0, 'global': 0}, False, 8),
            ({'limit': 2, 'cn': 1, 'global': 1}, True, 5),
            ({'limit': 0, 'cn': 0, 'global': 0}, False, 14),
            ({'limit': 100, 'cn': 4, 'global': 1}, False, 14),
            ({'limit': True, 'cn': 0, 'global': 0}, False, 14),
            ({'limit': 2, 'cn': -1, 'global': 0}, False, 14),
            ({'limit': 2}, False, 14),
            (None, False, 14),
        ):
            with self.subTest(active=active, single=single):
                out = await self._read(accounts, pool={'active_account_limit': 1},
                                       single_account={'enabled': single}, active_accounts=active)
                self.assertEqual(out['capacity'], capacity)
                self.assertEqual(out['busy_accounts'], 5)
                self.assertEqual(out['inflight'], 14)
                self.assertEqual(out['accounts_total'], 5)
