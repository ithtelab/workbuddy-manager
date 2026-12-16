"""批量签到（`POST /api/accounts/checkin-all`）的统计口径。

## 背景

2026-12-16 抓包确认国际版（workbuddy.ai）已有每日签到：官方桌面端
`POST /v2/billing/meter/daily-checkin` 返回 200 code=0（+25 积分）。
因此国际版个人账号和国内版一样进入 `checkin_all` 的统计与请求，不再被跳过。

## 正确口径

`total` / `succeeded` 统计本次需要真正处理的账号（含国际版个人账号）。
只有不支持签到的账号（`checkin_supported=false`，例如企业账号）才以
`skipped=true` 返回、不计入分母；`skip_tasks=true` 是用户显式设置，单独计数。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config  # noqa: E402

CN_UID = 'aaaa1111-0000-0000-0000-000000000001'
CN2_UID = 'aaaa1111-0000-0000-0000-000000000002'
GL_UID = 'bbbb2222-0000-0000-0000-000000000001'
ENT_UID = 'cccc3333-0000-0000-0000-000000000001'


def _acc(file: str, uid: str, nickname: str, **extra) -> dict:
    return {'file': file, 'uid': uid, 'nickname': nickname, **extra}


def _raw(uid: str, realm: str) -> dict:
    return {
        'auth': {
            'accessToken': 'AT',
            'domain': 'www.workbuddy.ai' if realm == 'global' else 'www.codebuddy.cn',
            'realm': realm,
        },
        'account': {'uid': uid, 'enterpriseId': ''},
        'device_token': 'dt',
    }


class CheckinAllScopeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = (config.AUTH_DIR, config.DB_PATH, config.USERS_FILE)
        root = Path(self._tmp.name)
        config.AUTH_DIR = root / 'auths'
        config.DB_PATH = root / 'm.db'
        config.USERS_FILE = root / 'users.json'

        from server import db
        db._conn = None
        db.connect()
        self._db = db

        from server import security
        security.save_users({'secret': 'S', 'users': [
            {'username': 'admin', 'role': 'admin', 'pwd_hash': security.make_hash('p')}],
            'api_keys': []})

        from fastapi.testclient import TestClient
        from server.main import app
        self.c = TestClient(app)
        self.assertEqual(
            self.c.post('/api/login',
                        json={'username': 'admin', 'password': 'p'}).status_code, 200)

    def tearDown(self) -> None:
        if self._db._conn is not None:
            self._db._conn.close()
        self._db._conn = None
        config.AUTH_DIR, config.DB_PATH, config.USERS_FILE = self._orig
        self._tmp.cleanup()

    def _run(self, accounts: list, realm_by_uid: dict) -> dict:
        """跑一次批量签到，出站请求全部换成本地桩。"""
        from server.services import realm, tencent, wb2api

        uid_by_file = {a['file']: a['uid'] for a in accounts}

        def _read(f: str, auth_dir=None) -> dict:
            uid = uid_by_file[f]
            return _raw(uid, realm_by_uid.get(uid, 'cn'))

        checkin = mock.AsyncMock(return_value=(0, '签到成功'))
        with mock.patch.object(realm, '_read_global_config',
                               return_value={'enabled': True, 'chat_base': '',
                                             'billing_base': ''}), \
             mock.patch.object(realm, 'invalidate'), \
             mock.patch.object(wb2api, 'list_auth_accounts', return_value=accounts), \
             mock.patch.object(wb2api, 'read_account_file', side_effect=_read), \
             mock.patch.object(tencent, 'checkin', checkin):
            r = self.c.post('/api/accounts/checkin-all')
        self.assertEqual(r.status_code, 200, r.text)
        out = r.json()
        out['__checkin_calls'] = checkin.call_count
        out['__checkin_realms'] = [c.args[1] for c in checkin.await_args_list]
        return out

    def test_global_account_included_in_batch(self) -> None:
        """2 个国内 + 1 个国际 → 3 个都签，国际版不再被当作不适用。"""
        accounts = [_acc('workbuddy-a.json', CN_UID, '甲'),
                    _acc('workbuddy-b.json', CN2_UID, '乙'),
                    _acc('workbuddy-g.json', GL_UID, '国际号')]
        out = self._run(accounts, {CN_UID: 'cn', CN2_UID: 'cn', GL_UID: 'global'})

        self.assertEqual(out['total'], 3, '国际版个人账号应计入可签到分母')
        self.assertEqual(out['succeeded'], 3)
        self.assertEqual(out['skipped'], 0)
        self.assertEqual(out['already'], 0)
        self.assertEqual(out['__checkin_calls'], 3, '国际版也应真正发起签到调用')
        self.assertIn('global', out['__checkin_realms'])

    def test_global_result_is_success_not_skipped(self) -> None:
        accounts = [_acc('workbuddy-a.json', CN_UID, '甲'),
                    _acc('workbuddy-g.json', GL_UID, '国际号')]
        out = self._run(accounts, {CN_UID: 'cn', GL_UID: 'global'})

        by_nick = {r['nickname']: r for r in out['results']}
        self.assertTrue(by_nick['甲']['ok'])
        self.assertTrue(by_nick['国际号']['ok'])
        self.assertFalse(by_nick['国际号'].get('skipped', False))
        self.assertEqual(by_nick['国际号']['code'], 0)

    def test_all_global_is_checkin_target(self) -> None:
        """整池都是国际版个人账号 → 全部可签到，不再报 0 个目标。"""
        accounts = [_acc('workbuddy-g.json', GL_UID, '国际号')]
        out = self._run(accounts, {GL_UID: 'global'})

        self.assertEqual(out['total'], 1)
        self.assertEqual(out['succeeded'], 1)
        self.assertEqual(out['skipped'], 0)
        self.assertEqual(out['__checkin_calls'], 1)

    def test_unsupported_account_skipped(self) -> None:
        """企业等不支持签到的账号仍跳过，不计入分母、不发请求。"""
        accounts = [_acc('workbuddy-a.json', CN_UID, '甲'),
                    _acc('workbuddy-e.json', ENT_UID, '企业号', checkin_supported=False)]
        out = self._run(accounts, {CN_UID: 'cn', ENT_UID: 'cn'})

        self.assertEqual(out['total'], 1)
        self.assertEqual(out['succeeded'], 1)
        self.assertEqual(out['skipped'], 1)
        self.assertEqual(out['__checkin_calls'], 1)
        row = {r['nickname']: r for r in out['results']}['企业号']
        self.assertTrue(row['skipped'])
        self.assertEqual(row['code'], -2)
        self.assertIn('不支持签到', row['message'])

    def test_cn_only_unchanged(self) -> None:
        """全是国内版时口径不变（回归保护）。"""
        accounts = [_acc('workbuddy-a.json', CN_UID, '甲'),
                    _acc('workbuddy-b.json', CN2_UID, '乙')]
        out = self._run(accounts, {CN_UID: 'cn', CN2_UID: 'cn'})

        self.assertEqual(out['total'], 2)
        self.assertEqual(out['succeeded'], 2)
        self.assertEqual(out['skipped'], 0)


if __name__ == '__main__':
    unittest.main()
