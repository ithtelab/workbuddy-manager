"""wb_autofarm 单元测试（纯函数 + 临时数据库）。

运行：
    /tmp/wbmvenv/bin/python -m unittest autofarm/test_wb_autofarm.py -v
（需要在仓库目录上级：本文件通过相对路径找到 wbm-upstream-v2.12.5 的 server 包）
"""
import os
import random
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
# 兼容两种目录布局：本机开发时在同级 wbm-upstream-v2.12.5；放进上游仓库 contrib/autofarm 时用仓库根（WBM_SRC 可覆盖）
SRC = ''
for _cand in (os.environ.get('WBM_SRC', ''),
              os.path.abspath(os.path.join(HERE, '..', '..')),
              os.path.abspath(os.path.join(HERE, '..', 'wbm-upstream-v2.12.5'))):
    if _cand and os.path.isdir(os.path.join(_cand, 'server')):
        SRC = _cand
        break
for p in ([SRC] if SRC else []) + [HERE]:
    if p not in sys.path:
        sys.path.insert(0, p)

TMP = tempfile.mkdtemp(prefix='autofarm-test-')
os.environ['WB_DATA_DIR'] = os.path.join(TMP, 'data')
os.environ['WB_AUTH_DIR'] = os.path.join(TMP, 'auths')
os.environ['WB_UPSTREAM_CONFIG'] = os.path.join(TMP, 'config.json')
os.environ['WB2API_BASE'] = 'http://127.0.0.1:9'
os.environ['WB_ENABLE_DOCS'] = '0'

import wb_autofarm as af  # noqa: E402
from server import db  # noqa: E402


class _MockExtHandler(BaseHTTPRequestHandler):
    """假的 OpenAI 兼容外部 API：/v1/chat/completions。"""
    requests = []

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get('Content-Length') or 0)
        try:
            body = json.loads(self.rfile.read(n))
        except Exception:  # noqa: BLE001
            body = {}
        _MockExtHandler.requests.append({
            'path': self.path, 'auth': self.headers.get('Authorization'), 'body': body,
        })
        text = json.dumps(body, ensure_ascii=False)
        if '【账号人设生成】' in text:
            content = json.dumps({'background': '陈阿姨今年 67 岁，住在北方一座小城的普通小区，退休前在粮站做会计。老伴身体硬朗，一儿一女都在外地工作，平时爱在楼下和老邻居聊家常、种几盆花。她说话实在又热心，最近正琢磨着把家里的旧账本整理出来，也在意换季时膝盖不舒服。'}, ensure_ascii=False)
        elif 'JSON 字符串数组' in text:
            content = json.dumps(['最近血压有点高，吃点什么好？', '那芹菜木耳怎么吃比较好？', '老伴爱腌咸菜怎么办？'],
                                 ensure_ascii=False)
        else:
            content = '收到'
        data = json.dumps({
            'choices': [{'message': {'role': 'assistant', 'content': content}}],
            'usage': {'prompt_tokens': 9, 'completion_tokens': 7},
        }, ensure_ascii=False).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):  # noqa: D401
        pass


_SERVER = None
_PORT = 0


def setUpModule():  # noqa: N802
    global _SERVER, _PORT
    _SERVER = ThreadingHTTPServer(('127.0.0.1', 0), _MockExtHandler)
    _PORT = _SERVER.server_address[1]
    threading.Thread(target=_SERVER.serve_forever, daemon=True).start()


def tearDownModule():  # noqa: N802
    if _SERVER is not None:
        _SERVER.shutdown()
        _SERVER.server_close()


def _ts(y, mo, d, h, mi=0):
    return int(time.mktime((y, mo, d, h, mi, 0, 0, 0, -1)))


class PureTests(unittest.TestCase):
    def test_personas_complete(self):
        for code in ('elderly', 'middle', 'youth', 'teen'):
            p = af.PERSONAS[code]
            self.assertTrue(p['name'])
            self.assertTrue(p['desc'])
            self.assertGreaterEqual(len(p['topics']), 20, code)
            self.assertEqual(len(set(p['topics'])), len(p['topics']), code)
            for t in p['topics']:
                self.assertLessEqual(len(t), 40, t)  # 保存接口单条上限 40 字
        self.assertIn('体检报告有个指标偏高，拿着单子犯嘀咕', af.PERSONAS['elderly']['topics'])
        self.assertIn('孩子成绩下滑叛逆期，愁', af.PERSONAS['middle']['topics'])
        self.assertIn('护肤品挑花眼，求推荐', af.PERSONAS['youth']['topics'])
        self.assertIn('一道数学题不会做', af.PERSONAS['teen']['topics'])
        self.assertGreaterEqual(len(af.OPEN_STYLES), 4)

    def test_occupations_complete(self):
        self.assertGreaterEqual(len(af.OCCUPATIONS), 50)
        for code, o in af.OCCUPATIONS.items():
            self.assertTrue(o.get('name'), code)
            roles = o.get('roles') or {}
            scenes = o.get('scenes') or {}
            for stage in ('elderly', 'middle', 'youth', 'teen'):
                self.assertTrue(roles.get(stage), f'{code}.roles.{stage}')
                lst = scenes.get(stage) or []
                self.assertGreaterEqual(len(lst), 1, f'{code}.scenes.{stage}')
                for t in lst:
                    self.assertLessEqual(len(t), 40, f'{code}: {t}')
            allsc = [t for stage in ('elderly', 'middle', 'youth', 'teen')
                     for t in (scenes.get(stage) or [])]
            self.assertEqual(len(allsc), len(set(allsc)), code)
        for key in ('accountant', 'programmer', 'engineer_mech', 'engineer_civil',
                    'streamer', 'courier', 'chef',
                    'designer_game', 'designer_ui', 'designer_3d', 'designer_interior',
                    'editor_video', 'dev_frontend', 'dev_java', 'dev_python', 'dev_cpp',
                    'dev_go', 'architect_software', 'engineer_telecom', 'finance_analyst',
                    'food_dev'):
            self.assertIn(key, af.OCCUPATIONS)

    def test_occupation_profile_pool_and_label(self):
        prof = af.normalise_profile('u1', {'persona': 'youth', 'occupation': 'accountant'})
        self.assertEqual(prof['occupation'], 'accountant')
        self.assertEqual(af.occupation_label(prof), '刚学会计或刚入行做财务')
        pool = af.profile_topics(prof)
        self.assertIn('学会计以后到底有没有发展，要不要考证', pool)
        self.assertIn('想换手机，纠结哪一款', pool)  # 人设情景也在
        self.assertEqual(len(pool), len(set(pool)))
        prof_elder = af.normalise_profile('u1', {'persona': 'elderly', 'occupation': 'accountant'})
        self.assertEqual(af.occupation_label(prof_elder), '退休前是会计，干了一辈子财务')
        self.assertIn('退休了还保留记账的习惯，家里人嫌我太抠', af.profile_topics(prof_elder))
        prof_custom = af.normalise_profile('u1', {'persona': 'custom', 'occupation': 'programmer'})
        self.assertEqual(af.occupation_label(prof_custom), '现在做程序员/软件开发')
        self.assertIn('退休前写了几十年代码，现在帮邻居修电脑', af.profile_topics(prof_custom))
        bad = af.normalise_profile('u1', {'persona': 'youth', 'occupation': 'nope'})
        self.assertEqual(bad['occupation'], '')
        self.assertEqual(af.occupation_label(bad), '')
        picked = af.normalise_profile('u1', {'persona': 'youth', 'occupation': 'accountant',
                                             'topics': ['自定义']})
        self.assertEqual(af.profile_topics(picked), ['自定义'])

    def test_time_hint(self):
        s = af._time_hint(_ts(2026, 12, 20, 20, 30))
        self.assertIn('12月20日', s)
        self.assertIn('周日', s)
        self.assertIn('晚上', s)
        self.assertIn('早上', af._time_hint(_ts(2026, 12, 20, 7, 0)))
        self.assertIn('深夜', af._time_hint(_ts(2026, 12, 20, 23, 30)))

    def test_account_run_state(self):
        now = _ts(2026, 12, 20, 12, 0)
        base_acct = {'uid': 'u1', 'usable': True, 'block_reason': '', 'cooling': False,
                     'cool_remaining_sec': 0}
        prof = {'persona': 'youth', 'enabled': True}
        cfg = {'enabled': True, 'daily_credit_cap': 0, 'sim_provider': 'external'}
        stats = {'credits': 0.1}

        def win(**kw):
            return dict({'id': 1, 'uid': 'u1', 'status': 'planned', 'planned_at': now + 600,
                         'finished_at': 0, 'done_turns': 0, 'target_turns': 3,
                         'credits': 0.0, 'error': ''}, **kw)

        # 未设人设 / 未启用 → 未配置
        st = af._account_run_state(base_acct, {'persona': '', 'enabled': False}, cfg, [], stats, now)
        self.assertEqual(st['state'], 'unconfigured')
        self.assertIn('人设', st['detail'])
        st = af._account_run_state(base_acct, {'persona': 'youth', 'enabled': False}, cfg, [], stats, now)
        self.assertEqual(st['state'], 'unconfigured')
        self.assertIn('未启用', st['detail'])
        # 冷却中 → 需暂停（带剩余分钟）
        cooling = dict(base_acct, cooling=True, cool_remaining_sec=605, block_reason='冷却中')
        st = af._account_run_state(cooling, prof, cfg, [], stats, now)
        self.assertEqual(st['state'], 'paused')
        self.assertIn('冷却中', st['detail'])
        self.assertIn('11 分钟', st['detail'])
        # 运行中（进度）
        w_run = win(id=7, status='running', done_turns=1, target_turns=3)
        st = af._account_run_state(base_acct, prof, cfg, [w_run], stats, now)
        self.assertEqual(st['state'], 'running')
        self.assertEqual(st['window_id'], 7)
        self.assertEqual((st['done_turns'], st['target_turns']), (1, 3))
        self.assertIn('1/3', st['detail'])
        # 失败
        w_fail = win(id=8, status='failed', error='boom', finished_at=now - 10)
        st = af._account_run_state(base_acct, prof, cfg, [w_fail], stats, now)
        self.assertEqual(st['state'], 'failed')
        self.assertIn('boom', st['detail'])
        # 部分完成
        w_part = win(id=9, status='partial', done_turns=1, target_turns=3, finished_at=now - 10)
        st = af._account_run_state(base_acct, prof, cfg, [w_part], stats, now)
        self.assertEqual(st['state'], 'partial')
        # 待运行
        w_plan = win(id=10, status='planned', planned_at=now + 3600)
        st = af._account_run_state(base_acct, prof, cfg, [w_plan], stats, now)
        self.assertEqual(st['state'], 'waiting')
        self.assertEqual(st['today_planned'], 1)
        self.assertEqual(st['next_planned_at'], now + 3600)
        # 今日已完成
        w_done = win(id=11, status='done', done_turns=3, target_turns=3, finished_at=now - 5, credits=0.1)
        st = af._account_run_state(base_acct, prof, cfg, [w_done], stats, now)
        self.assertEqual(st['state'], 'done')
        self.assertEqual(st['today_turns'], 3)
        self.assertEqual(st['today_credits'], 0.1)
        # 每日积分到上限 → 需暂停
        st = af._account_run_state(base_acct, prof, dict(cfg, daily_credit_cap=0.1), [], stats, now)
        self.assertEqual(st['state'], 'paused')
        self.assertIn('上限', st['detail'])
        # 待机（总开关关）
        st = af._account_run_state(base_acct, prof, {'enabled': False}, [], stats, now)
        self.assertEqual(st['state'], 'idle')
        self.assertIn('总开关关闭', st['detail'])

    def test_effective_bands(self):
        # 2026-12-19 周六 / 2026-12-21 周一
        sat = _ts(2026, 12, 19, 0, 0)
        mon = _ts(2026, 12, 21, 0, 0)
        self.assertEqual(af._effective_bands({'persona': 'elderly'}, mon), [(6.0, 21.0)])
        self.assertEqual(af._effective_bands({'persona': 'youth'}, mon), [(10.0, 24.0)])
        self.assertEqual(af._effective_bands({'persona': 'teen'}, mon), [(17.0, 24.0)])
        self.assertEqual(af._effective_bands({'persona': 'teen'}, sat), [(9.0, 24.0)])
        self.assertEqual(af._effective_bands({'persona': 'middle'}, mon),
                         [(7.0, 8.5), (12.0, 13.5), (19.0, 22.5)])
        self.assertEqual(af._effective_bands({'persona': 'middle'}, sat), [(8.0, 22.5)])
        # 自定义 / 未设人设 → 用档案 active 时段
        self.assertEqual(af._effective_bands({'persona': 'custom', 'active_start': 9, 'active_end': 22}, mon),
                         [(9.0, 22.0)])
        # 内置人设 + 自定义活跃时段（非默认 8–23）→ 收窄
        self.assertEqual(af._effective_bands({'persona': 'elderly', 'active_start': 9, 'active_end': 20}, mon),
                         [(9.0, 20.0)])

    def test_plan_hours_by_persona_weight_risk(self):
        mon0 = _ts(2026, 12, 21, 0, 0)  # 周一 00:00

        def hours(ts):
            lt = time.localtime(ts)
            return lt.tm_hour + lt.tm_min / 60.0

        # 老人：6–21 点
        prof = af.normalise_profile('u1', {'persona': 'elderly', 'windows_per_day': 3})
        for seed in range(5):
            for it in af.plan_day_windows(mon0, prof, random.Random(seed)):
                self.assertTrue(6.0 <= hours(it['planned_at']) < 21.0)
        # 中年人工作日：早/中/晚三段
        profm = af.normalise_profile('u2', {'persona': 'middle', 'windows_per_day': 4})
        bands = [(7.0, 8.5), (12.0, 13.5), (19.0, 22.5)]
        for seed in range(8):
            for it in af.plan_day_windows(mon0, profm, random.Random(seed)):
                h = hours(it['planned_at'])
                self.assertTrue(any(a <= h < b for a, b in bands), h)
        # 权重：windows_per_day=1、weight=3 → 最多 3 个
        profw = af.normalise_profile('u3', {'persona': 'youth', 'windows_per_day': 1, 'weight': 3})
        lens = [len(af.plan_day_windows(mon0, profw, random.Random(seed))) for seed in range(15)]
        self.assertTrue(all(1 <= x <= 3 for x in lens))
        self.assertTrue(any(x > 1 for x in lens))
        # 风控/受限：+1~2 个窗口（都还在允许时段内）
        profr = af.normalise_profile('u4', {'persona': 'elderly', 'windows_per_day': 1, 'weight': 1})
        for seed in range(8):
            plan = af.plan_day_windows(mon0, profr, random.Random(seed), risk=True)
            self.assertTrue(2 <= len(plan) <= 3)
            for it in plan:
                self.assertTrue(6.0 <= hours(it['planned_at']) < 21.5)

    def test_youth_stages(self):
        self.assertEqual(af.normalise_profile('u', {'persona': 'youth', 'stage': 'college'})['stage'], 'college')
        self.assertEqual(af.normalise_profile('u', {'persona': 'youth', 'stage': 'nope'})['stage'], '')
        self.assertEqual(af.normalise_profile('u', {'persona': 'elderly', 'stage': 'college'})['stage'], '')
        mon = _ts(2026, 12, 21, 0, 0)
        sat = _ts(2026, 12, 19, 0, 0)
        hs = af.normalise_profile('u', {'persona': 'youth', 'stage': 'high_school'})
        self.assertEqual(af._effective_bands(hs, mon), [(17.0, 24.0)])
        self.assertEqual(af._effective_bands(hs, sat), [(9.0, 24.0)])
        col = af.normalise_profile('u', {'persona': 'youth', 'stage': 'college'})
        self.assertEqual(af._effective_bands(col, mon), [(10.0, 24.0)])
        grad = af.normalise_profile('u', {'persona': 'youth', 'stage': 'graduate'})
        self.assertEqual(af._effective_bands(grad, mon), [(7.5, 8.5), (12.0, 13.5), (19.0, 24.0)])
        self.assertEqual(af._effective_bands(grad, sat), [(9.0, 24.0)])
        pool = af.profile_topics(col)
        self.assertIn('选课没抢到想上的课，郁闷', pool)
        self.assertIn('想换手机，纠结哪一款', pool)
        d = af.persona_def_for(col)
        self.assertIn('大学生', d['desc'])
        self.assertIn('大学生', d['name'])
        d2 = af.persona_def_for(af.normalise_profile('u', {'persona': 'youth'}))
        self.assertEqual(d2, af.PERSONAS['youth'])
        prof = af.normalise_profile('u', {'persona': 'youth', 'stage': 'graduate', 'windows_per_day': 3})
        bands = [(7.5, 8.5), (12.0, 13.5), (19.0, 24.0)]
        for seed in range(6):
            for it in af.plan_day_windows(mon, prof, random.Random(seed)):
                lt = time.localtime(it['planned_at'])
                h = lt.tm_hour + lt.tm_min / 60.0
                self.assertTrue(any(a <= h < b for a, b in bands), h)

    def test_monthly_rotation_same_layer(self):
        # 青年：同在人设 youth 内换子阶段 + 换职业，不跨年龄段
        prof = af.normalise_profile('u', {'persona': 'youth', 'persona_auto': True,
                                          'stage': 'college', 'occupation': 'accountant',
                                          'rotation_month': '2026-11', 'enabled': True})
        rng = random.Random(7)
        dec1 = _ts(2026, 12, 1, 0, 5)
        newp = af.rotate_profile_month(prof, dec1, rng)
        self.assertIsNotNone(newp)
        self.assertEqual(newp['persona'], 'youth')
        self.assertIn(newp['stage'], af.PERSONA_STAGES['youth'])
        self.assertNotEqual(newp['stage'], 'college')
        self.assertIn(newp['occupation'], af.OCCUPATIONS)
        self.assertNotEqual(newp['occupation'], 'accountant')
        self.assertEqual(newp['rotation_month'], '2026-12')
        self.assertEqual(newp['updated_at'], dec1)
        # 同一个月内不再轮换
        self.assertIsNone(af.rotate_profile_month(newp, _ts(2026, 12, 20, 9, 0), rng))
        # 下个月再轮换：仍不跨年龄段，且换了另一套场景
        newp2 = af.rotate_profile_month(newp, _ts(2027, 1, 1, 0, 5), random.Random(8))
        self.assertEqual(newp2['persona'], 'youth')
        self.assertNotEqual(newp2['stage'], newp['stage'])
        self.assertNotEqual(newp2['occupation'], newp['occupation'])
        # 其他年龄段：不设子阶段，只换职业；人设不变
        for persona in ('elderly', 'middle', 'teen'):
            p = af.normalise_profile('u', {'persona': persona, 'persona_auto': True,
                                           'occupation': 'teacher', 'rotation_month': '2026-11'})
            np = af.rotate_profile_month(p, dec1, random.Random(3))
            self.assertEqual(np['persona'], persona)
            self.assertEqual(np['stage'], '')
            self.assertNotEqual(np['occupation'], 'teacher')
        # 手动选的人设（persona_auto=False）不轮换；custom 不轮换
        manual = af.normalise_profile('u', {'persona': 'elderly', 'occupation': 'teacher'})
        self.assertIsNone(af.rotate_profile_month(manual, dec1))
        cust = af.normalise_profile('u', {'persona': 'custom', 'persona_auto': True})
        self.assertIsNone(af.rotate_profile_month(cust, dec1))

    def test_plan_stagger_with_occupied(self):
        mon0 = _ts(2026, 12, 21, 0, 0)
        occupied: list[int] = []
        all_times: list[int] = []
        for i in range(5):
            prof = af.normalise_profile('u%d' % i, {'persona': 'youth', 'windows_per_day': 3})
            plan = af.plan_day_windows(mon0, prof, occupied=occupied)
            times = [it['planned_at'] for it in plan]
            # 同账号间隔 ≥ 40 分钟
            times_sorted = sorted(times)
            for a, b in zip(times_sorted, times_sorted[1:]):
                self.assertGreaterEqual(b - a, 40 * 60)
            occupied.extend(times)
            all_times.extend(times)
        all_times.sort()
        # 跨账号错开：任意两个窗口至少隔 5 分钟（实际应远大于）
        min_gap = min(b - a for a, b in zip(all_times, all_times[1:]))
        self.assertGreaterEqual(min_gap, 300, all_times)

    def test_account_risk_flags(self):
        # 限流/冷却不算
        self.assertEqual(af.account_risk_flags({'cooling': True, 'rate_limited_models': ['x'],
                                                'consecutive_fails': 3}), [])
        self.assertEqual(af.account_risk_flags({'manual_disabled': True}), [])
        self.assertIn('刷新风控', af.account_risk_flags({'refresh_risk': {'until': 1}}))
        self.assertIn('需重登', af.account_risk_flags({'needs_relogin': True}))
        self.assertIn('上游禁用', af.account_risk_flags({'disabled': True}))
        self.assertIn('不在账号池', af.account_risk_flags({'in_pool': False}))
        self.assertEqual(af.account_risk_flags({}, {'risk_flag': True}), ['手动标记'])
        # profile 归一化：weight 1~5
        self.assertEqual(af.normalise_profile('u1', {'weight': 9})['weight'], 1)
        self.assertEqual(af.normalise_profile('u1', {'weight': 3})['weight'], 3)
        self.assertTrue(af.normalise_profile('u1', {'risk_flag': True})['risk_flag'])

    def test_pool_summary(self):
        accounts = [
            {'uid': 'u1', 'usable': True, 'profile': {'enabled': True}, 'run_state': {'state': 'running'}},
            {'uid': 'u2', 'usable': False, 'profile': {'enabled': True}, 'run_state': {'state': 'paused'}},
            {'uid': 'u3', 'usable': True, 'profile': {'enabled': False}, 'run_state': {'state': 'unconfigured'}},
        ]
        pool = af._pool_summary(accounts, {'enabled': True, 'daily_credit_cap': 50, 'sim_provider': 'external'},
                                {'total': 5, 'done': 2, 'failed': 1, 'turns': 6, 'credits': 0.2}, 123, 456)
        self.assertEqual(pool['total'], 3)
        self.assertEqual(pool['usable'], 2)
        self.assertEqual(pool['enabled_accounts'], 2)
        self.assertEqual(pool['counts']['running'], 1)
        self.assertEqual(pool['counts']['paused'], 1)
        self.assertEqual(pool['counts']['unconfigured'], 1)
        self.assertTrue(pool['master_enabled'])
        self.assertEqual(pool['today']['done'], 2)
        self.assertEqual(pool['last_tick_at'], 123)
        self.assertFalse(pool['ext_configured'])

    def test_normalise_config(self):
        cfg = af.normalise_config({'enabled': True, 'sim_model': ' glm-5.3-flash ',
                                   'daily_credit_cap': 100, 'turn_pause_min': 10,
                                   'turn_pause_max': 5})
        self.assertTrue(cfg['enabled'])
        self.assertEqual(cfg['sim_model'], 'glm-5.3-flash')
        self.assertEqual(cfg['daily_credit_cap'], 100)
        self.assertEqual(cfg['turn_pause_max'], 10)  # 不能小于 min
        bad = af.normalise_config({'enabled': 'yes', 'turn_pause_min': -3, 'daily_credit_cap': -1})
        self.assertFalse(bad['enabled'])
        self.assertEqual(bad['turn_pause_min'], af.DEFAULT_CONFIG['turn_pause_min'])
        self.assertEqual(bad['daily_credit_cap'], 0)
        # 外部 API 引擎字段
        ext = af.normalise_config({'sim_provider': 'bad', 'ext_mode': 'bad', 'ext_timeout': 1,
                                   'ext_temperature': 9, 'ext_api_base': ' http://a/b ',
                                   'ext_model': ' m ', 'ext_api_key': ' sk-123 '})
        self.assertEqual(ext['sim_provider'], af.DEFAULT_CONFIG['sim_provider'])
        self.assertEqual(ext['ext_mode'], af.DEFAULT_CONFIG['ext_mode'])
        self.assertEqual(ext['ext_timeout'], af.DEFAULT_CONFIG['ext_timeout'])
        self.assertEqual(ext['ext_temperature'], af.DEFAULT_CONFIG['ext_temperature'])
        self.assertEqual(ext['ext_api_base'], 'http://a/b')
        self.assertEqual(ext['ext_model'], 'm')
        self.assertEqual(ext['ext_api_key'], 'sk-123')

    def test_public_config_masks_key(self):
        cfg = af.normalise_config({'ext_api_key': 'sk-abcdefgh', 'ext_api_base': 'http://x', 'ext_model': 'm'})
        pub = af.public_config(cfg)
        self.assertNotIn('ext_api_key', pub)
        self.assertTrue(pub['ext_api_key_set'])
        self.assertEqual(pub['ext_api_key_tail'], 'efgh')
        self.assertTrue(af.ext_configured(cfg))
        self.assertFalse(af.ext_configured(af.normalise_config({'ext_api_base': 'http://x'})))

    def test_parse_script_lines(self):
        self.assertEqual(af.parse_script_lines('["第一句","第二句","第三句"]', 2), ['第一句', '第二句'])
        self.assertEqual(af.parse_script_lines('```json\n["甲","乙"]\n```', 5), ['甲', '乙'])
        self.assertEqual(af.parse_script_lines('1. 最近睡不好\n2. 那要怎么办？\n- 谢谢', 5),
                         ['最近睡不好', '那要怎么办？', '谢谢'])
        self.assertEqual(af.parse_script_lines('', 3), [])
        # JSON 失败回落行切分
        self.assertEqual(af.parse_script_lines('[不是合法json\n第二行', 3), ['[不是合法json', '第二行'])

    def test_build_script_messages(self):
        msgs = af.build_script_messages('elderly', af.PERSONAS['elderly'], '',
                                        '体检报告有个指标偏高，拿着单子犯嘀咕', 4,
                                        background='68 岁退休教师，住县城，老伴健在，爱下棋',
                                        style='发点小牢骚/吐槽',
                                        occupation='退休前是会计，干了一辈子财务',
                                        time_hint='12月20日（周日）晚上 20点')
        self.assertEqual(len(msgs), 2)
        self.assertIn('体检报告有个指标偏高', msgs[1]['content'])
        self.assertIn('退休老人', msgs[1]['content'])
        self.assertIn('退休前是会计，干了一辈子财务', msgs[1]['content'])
        self.assertIn('12月20日（周日）晚上 20点', msgs[1]['content'])
        self.assertIn('68 岁退休教师', msgs[1]['content'])
        self.assertIn('发点小牢骚/吐槽', msgs[1]['content'])
        self.assertIn('不要用“医生说我…”', msgs[1]['content'])
        self.assertIn('4', msgs[1]['content'])
        self.assertIn('JSON', msgs[1]['content'])
        custom = af.build_script_messages('custom', af.PERSONAS['custom'], '一个爱做饭的宝妈', '辅食', 2)
        self.assertIn('爱做饭的宝妈', custom[1]['content'])

    def test_normalise_profile(self):
        p = af.normalise_profile('u1', {'persona': 'elderly', 'enabled': True,
                                        'background': ' 68 岁退休教师，血压偏高 ',
                                        'topics': ['养生保健', '养生保健', ' 旅游出行 '],
                                        'windows_per_day': 99, 'turns_min': 5, 'turns_max': 2,
                                        'active_start': 10, 'active_end': 9})
        self.assertEqual(p['persona'], 'elderly')
        self.assertEqual(p['background'], '68 岁退休教师，血压偏高')
        self.assertEqual(p['topics'], ['养生保健', '旅游出行'])
        self.assertEqual(p['windows_per_day'], 3)  # 99 非法 → 默认
        self.assertEqual(p['turns_max'], p['turns_min'])  # max<min → 跟 min
        self.assertEqual(p['active_end'], p['active_start'] + 1)
        # 未知人设回落 ''
        self.assertEqual(af.normalise_profile('u1', {'persona': 'nope'})['persona'], '')

    def test_profile_topics(self):
        prof = af.normalise_profile('u1', {'persona': 'elderly'})
        self.assertEqual(af.profile_topics(prof), af.PERSONAS['elderly']['topics'])
        prof2 = af.normalise_profile('u1', {'persona': 'elderly', 'topics': ['自定义话题']})
        self.assertEqual(af.profile_topics(prof2), ['自定义话题'])
        prof3 = af.normalise_profile('u1', {'persona': 'custom'})
        self.assertEqual(af.profile_topics(prof3), af.GENERIC_TOPICS)

    def test_clean_user_line(self):
        self.assertEqual(af.clean_user_line('“最近睡不好怎么办？”'), '最近睡不好怎么办？')
        self.assertEqual(af.clean_user_line('用户：我最近血压有点高\n解释：因为...'), '我最近血压有点高')
        self.assertEqual(af.clean_user_line('  「你好」  '), '你好')
        self.assertEqual(af.clean_user_line(''), '')

    def test_fallback_user_line(self):
        self.assertIn('养生', af.fallback_user_line('养生', 1))
        self.assertTrue(af.fallback_user_line('养生', 5))

    def test_resolve_model_for_account(self):
        self.assertEqual(af._resolve_model_for_account('glm-5.3-flash', 'cn'), ('cn', 'glm-5.3-flash', ''))
        self.assertEqual(af._resolve_model_for_account('global:gpt-5', 'global'), ('global', 'gpt-5', ''))
        realm, bare, err = af._resolve_model_for_account('global:gpt-5', 'cn')
        self.assertIsNone(realm)
        self.assertIn('不匹配', err)
        self.assertEqual(af._resolve_model_for_account('', 'cn'), ('cn', 'auto', ''))
        self.assertEqual(af._resolve_model_for_account('cn:glm-5.4', 'cn'), ('cn', 'glm-5.4', ''))

    def test_account_block_reason(self):
        ok = {'uid': 'u', 'in_pool': True}
        self.assertEqual(af.account_block_reason(ok), '')
        self.assertIn('停用', af.account_block_reason(dict(ok, manual_disabled=True, manual_reason='x')))
        self.assertIn('冷却', af.account_block_reason(dict(ok, cooling=True)))
        # WBM 手动冷却：只是从转发流量摘除，养号继续，不阻断
        mc = dict(ok, manual_disabled=True,
                  manual_reason='手动冷却（到期 2026-12-22T11:04:04.038704+00:00）：手动设置冷却')
        self.assertTrue(af.is_manual_cooling(mc))
        self.assertEqual(af.account_block_reason(mc), '')
        self.assertEqual(af.account_block_reason(dict(mc, cooling=True)), '')
        # 全局开关关闭时，手动冷却账号按不可用处理
        self.assertTrue(af.DEFAULT_CONFIG['farm_manual_cooling'])
        self.assertTrue(af.normalise_config({})['farm_manual_cooling'])
        self.assertFalse(af.normalise_config({'farm_manual_cooling': False})['farm_manual_cooling'])
        self.assertIn('关闭冷却期间养号', af.account_block_reason(mc, False))
        self.assertIn('关闭冷却期间养号', af.account_block_reason(dict(mc, cooling=True), False))
        permanent = dict(ok, manual_disabled=True,
                         manual_reason='手动冷却（到期 2099-12-31T23:59:59+00:00）：手动永久冷却')
        self.assertTrue(af.is_manual_cooling(permanent))
        self.assertEqual(af.account_block_reason(permanent), '')
        # 普通手动停用 / 自定义原因里带“冷却”不代表手动冷却，仍阻断
        not_mc = dict(ok, manual_disabled=True, manual_reason='上游冷却中，先摘掉')
        self.assertFalse(af.is_manual_cooling(not_mc))
        self.assertIn('停用', af.account_block_reason(not_mc))
        self.assertFalse(af.is_manual_cooling(dict(ok, manual_disabled=False, manual_reason=mc['manual_reason'])))
        self.assertIn('重登', af.account_block_reason(dict(ok, needs_relogin=True)))
        self.assertIn('不在', af.account_block_reason(dict(ok, in_pool=False)))
        self.assertIn('禁用', af.account_block_reason(dict(ok, disabled=True)))
        self.assertIn('风控', af.account_block_reason(dict(ok, refresh_risk={'x': 1})))

    def test_random_preset_persona_shape(self):
        cur = {'persona': 'youth', 'stage': 'college', 'occupation': 'accountant'}
        for seed in range(25):
            skel = af.random_preset_persona(cur, random.Random(seed))
            self.assertIn(skel['persona'], ('elderly', 'middle', 'youth', 'teen'))
            self.assertNotEqual(skel['persona'], 'youth')
            self.assertNotEqual(skel['occupation'], 'accountant')
            self.assertIn(skel['occupation'], af.OCCUPATIONS)
            self.assertTrue(skel['persona_name'])
            self.assertTrue(skel['occupation_name'])
            self.assertTrue(skel['role'])
            self.assertTrue(skel['persona_desc'])
            if skel['persona'] == 'youth':
                self.assertIn(skel['stage'], af.PERSONA_STAGES['youth'])
                self.assertTrue(skel['stage_name'])
            else:
                self.assertEqual(skel['stage'], '')
                self.assertEqual(skel['stage_name'], '')
            self.assertTrue(1 <= len(skel['hint_topics']) <= 3)
        skel = af.random_preset_persona({'persona': 'custom'}, random.Random(3))
        self.assertIn(skel['persona'], ('elderly', 'middle', 'youth', 'teen'))
        # 重新随机：避开上一份草稿的人设/职业/子阶段
        for seed in range(15):
            avoid = {'persona': 'youth', 'stage': 'college', 'occupation': 'accountant'}
            skel2 = af.random_preset_persona({'persona': 'elderly'}, random.Random(seed), avoid=avoid)
            self.assertNotEqual(skel2['persona'], 'youth')
            self.assertNotEqual(skel2['occupation'], 'accountant')
        # 避免的人设是青年时，若又随机到青年则子阶段也不同
        skel3 = af.random_preset_persona({}, random.Random(11),
                                         avoid={'persona': 'youth', 'stage': 'college'})
        if skel3['persona'] == 'youth':
            self.assertNotEqual(skel3['stage'], 'college')

    def test_build_persona_prompt_and_parse_background(self):
        skel = af.random_preset_persona({}, random.Random(5))
        msgs = af.build_persona_prompt(skel)
        self.assertEqual([m['role'] for m in msgs], ['system', 'user'])
        self.assertIn('【账号人设生成】', msgs[1]['content'])
        self.assertIn(skel['persona_name'], msgs[1]['content'])
        self.assertIn(skel['occupation_name'], msgs[1]['content'])
        self.assertIn('JSON', msgs[1]['content'])
        self.assertEqual(af.parse_persona_background(json.dumps({'background': '  你好\n世界  '}, ensure_ascii=False)), '你好 世界')
        self.assertEqual(af.parse_persona_background('```json\n{"background":"代码块人设"}\n```'), '代码块人设')
        self.assertEqual(af.parse_persona_background('background: 直接文本'), '直接文本')
        self.assertEqual(af.parse_persona_background('纯文本人设'), '纯文本人设')
        self.assertEqual(af.parse_persona_background(''), '')
        self.assertEqual(len(af.parse_persona_background('长' * 600)), 500)

    def test_personas_public_bands(self):
        pub = af._personas_public()
        self.assertEqual(pub['elderly']['bands'], [[6.0, 21.0]])
        self.assertEqual(len(pub['middle']['bands']), 3)
        self.assertEqual(pub['middle']['bands_weekend'], [[8.0, 22.5]])
        self.assertEqual(pub['teen']['bands'], [[17.0, 24.0]])
        self.assertEqual(pub['teen']['bands_weekend'], [[9.0, 24.0]])
        grad = pub['youth']['stages']['graduate']
        self.assertEqual(grad['bands'], [[7.5, 8.5], [12.0, 13.5], [19.0, 24.0]])
        self.assertEqual(grad['bands_weekend'], [[9.0, 24.0]])

    def test_plan_day_windows_shape(self):
        now = _ts(2026, 12, 19, 9, 0)
        prof = af.normalise_profile('u1', {
            'persona': 'elderly', 'windows_per_day': 3,
            'turns_min': 2, 'turns_max': 4, 'active_start': 8, 'active_end': 23,
        })
        plan = af.plan_day_windows(now, prof, random.Random(42))
        self.assertTrue(1 <= len(plan) <= 3)
        end = _ts(2026, 12, 19, 23, 0)
        for item in plan:
            self.assertGreaterEqual(item['planned_at'], now + 60)
            self.assertLessEqual(item['planned_at'], end)
            self.assertIn(item['topic'], af.PERSONAS['elderly']['topics'])
            self.assertTrue(2 <= item['turns'] <= 4)
        self.assertEqual(len({p['topic'] for p in plan}), len(plan))
        # 时间有序
        self.assertEqual([p['planned_at'] for p in plan], sorted(p['planned_at'] for p in plan))

    def test_plan_day_windows_respects_now(self):
        now = _ts(2026, 12, 19, 20, 0)
        prof = af.normalise_profile('u1', {
            'persona': 'youth', 'windows_per_day': 2,
            'turns_min': 1, 'turns_max': 2, 'active_start': 8, 'active_end': 23,
        })
        for seed in range(20):
            plan = af.plan_day_windows(now, prof, random.Random(seed))
            for p in plan:
                self.assertGreaterEqual(p['planned_at'], now + 60)
                # 青年可熬夜：允许到 24:00
                self.assertLessEqual(p['planned_at'], _ts(2026, 12, 20, 0, 0))

    def test_plan_day_windows_empty_when_over(self):
        now = _ts(2026, 12, 19, 23, 30)
        prof = af.normalise_profile('u1', {'persona': 'elderly'})
        self.assertEqual(af.plan_day_windows(now, prof, random.Random(1)), [])

    def test_plan_day_windows_does_not_mutate_occupied(self):
        now = _ts(2026, 12, 19, 9, 0)
        prof = af.normalise_profile('u1', {
            'persona': 'elderly', 'windows_per_day': 3,
            'turns_min': 1, 'turns_max': 2, 'active_start': 8, 'active_end': 23,
        })
        occupied = [now + 1800]
        before = list(occupied)
        af.plan_day_windows(now, prof, random.Random(3), occupied=occupied)
        self.assertEqual(occupied, before)

        class _BoomRng(random.Random):
            calls = 0

            def randint(self, a, b):
                self.calls += 1
                if self.calls > 1:
                    raise RuntimeError('boom')
                return super().randint(a, b)

        # 规划中途抛异常也不能把半截候选时刻写回调用方的 occupied
        with self.assertRaises(RuntimeError):
            af.plan_day_windows(now, prof, _BoomRng(4), occupied=occupied)
        self.assertEqual(occupied, before)

    def test_nav_entry_injection(self):
        html = '<!doctype html><html><body><h1>hi</h1></body></html>'
        out = af._inject_nav_entry(html)
        self.assertIn('autofarm-nav-entry', out)
        self.assertIn('/autofarm', out)
        self.assertTrue(out.endswith('</script></body></html>'))
        self.assertEqual(af._inject_nav_entry(out), out)  # 幂等，不重复注入
        self.assertIn('autofarm-nav-entry', af._inject_nav_entry('<p>no body tag</p>'))

    def test_reasoning_effort_whitelist(self):
        self.assertEqual(af._normalise_reasoning_effort(' High '), 'high')
        self.assertEqual(af._normalise_reasoning_effort('max'), 'max')
        for bad in ('', None, 123, 'ultra', 'high; drop', ['high'], 'x' * 100):
            self.assertIsNone(af._normalise_reasoning_effort(bad), repr(bad))

    def test_plan_uses_custom_topics(self):
        now = _ts(2026, 12, 19, 8, 0)
        prof = af.normalise_profile('u1', {'persona': 'custom', 'topics': ['烘焙', '养花']})
        plan = af.plan_day_windows(now, prof, random.Random(7))
        for p in plan:
            self.assertIn(p['topic'], ('烘焙', '养花'))

    def test_plan_avoids_recent_topics(self):
        now = _ts(2026, 12, 19, 8, 0)
        prof = af.normalise_profile('u1', {'persona': 'elderly', 'windows_per_day': 3,
                                           'turns_min': 1, 'turns_max': 2})
        recent = af.PERSONAS['elderly']['topics'][:20]
        for seed in range(10):
            plan = af.plan_day_windows(now, prof, random.Random(seed), recent_topics=recent)
            self.assertTrue(plan)
            for p in plan:
                self.assertNotIn(p['topic'], recent)
        # 全部都用过 → 退回全量话题，不至于没得排
        plan_all = af.plan_day_windows(now, prof, random.Random(1),
                                       recent_topics=list(af.PERSONAS['elderly']['topics']))
        self.assertTrue(plan_all)

    def test_build_sim_messages(self):
        msgs = af.build_sim_messages('elderly', af.PERSONAS['elderly'], '', '养生保健',
                                     [{'role': 'user', 'content': '我最近睡不好'},
                                      {'role': 'assistant', 'content': '可以试试早睡'}], 2, 4)
        self.assertEqual(msgs[0]['role'], 'system')
        self.assertIn('养生保健', msgs[0]['content'])
        self.assertIn('退休老人', msgs[0]['content'])
        self.assertIn('第 2 轮', msgs[1]['content'])
        self.assertIn('我最近睡不好', msgs[1]['content'])
        # 第一轮没有历史 → 提示开场（带开场方式）；带生活背景进系统提示
        msgs0 = af.build_sim_messages('teen', af.PERSONAS['teen'], '', '数学题', [], 1, 3,
                                      background='15 岁初三男生，爱打篮球', style='直接问一件具体的事',
                                      occupation='对会计/财务专业感兴趣，想以后学这个',
                                      time_hint='12月20日（周日）晚上 20点')
        self.assertIn('第 1 轮', msgs0[1]['content'])
        self.assertIn('开场方式：直接问一件具体的事', msgs0[1]['content'])
        self.assertIn('15 岁初三男生', msgs0[0]['content'])
        self.assertIn('对会计/财务专业感兴趣', msgs0[0]['content'])
        self.assertIn('12月20日（周日）晚上 20点', msgs0[0]['content'])
        self.assertIn('不要用“医生说我…”', msgs0[0]['content'])
        # 自定义人设描述进系统提示
        msgs_c = af.build_sim_messages('custom', af.PERSONAS['custom'], '一个爱做饭的宝妈', '辅食', [], 1, 2)
        self.assertIn('爱做饭的宝妈', msgs_c[0]['content'])


class DbTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db.connect()
        af.init_schema()

    def setUp(self):
        for t in ('autofarm_windows', 'autofarm_messages', 'autofarm_plans'):
            db.execute('DELETE FROM ' + t)
        db.execute("DELETE FROM settings WHERE key IN (?, ?)", (af._CFG_KEY, af._PROFILES_KEY))

    def test_config_roundtrip(self):
        self.assertFalse(af.get_config()['enabled'])
        cfg = af.save_config({'enabled': True, 'sim_account_uid': 'abc'})
        self.assertTrue(cfg['enabled'])
        self.assertEqual(af.get_config()['sim_account_uid'], 'abc')
        cfg2 = af.save_config({'daily_credit_cap': 50})
        self.assertTrue(cfg2['enabled'])  # 合并而非覆盖
        self.assertEqual(cfg2['daily_credit_cap'], 50)

    def test_profiles_roundtrip(self):
        prof = af.normalise_profile('u1', {'nickname': '老王', 'persona': 'elderly', 'enabled': True})
        af.save_profiles({'u1': prof})
        got = af.get_profiles()
        self.assertEqual(got['u1']['persona'], 'elderly')
        self.assertTrue(got['u1']['enabled'])
        self.assertEqual(got['u1']['nickname'], '老王')

    def test_prune_old_logs_keeps_7_days_and_running(self):
        now = _ts(2026, 12, 22, 12, 0)
        self.assertEqual(af.LOG_RETENTION_DAYS, 7)
        self.assertEqual(af._log_cutoff_day(now), '2026-12-16')
        old_id = af._insert_window(
            uid='old', nickname='old', persona='elderly', topic='旧窗口', model='m',
            planned_at=now - 10 * 86400, target_turns=1, source='auto',
            day='2026-12-15', status='done', now=now - 10 * 86400)
        af._insert_message(old_id, 1, 'user', '旧消息', 'm', {}, 0, 10)
        new_id = af._insert_window(
            uid='new', nickname='new', persona='elderly', topic='边界窗口', model='m',
            planned_at=now - 6 * 86400, target_turns=1, source='auto',
            day='2026-12-16', status='done', now=now - 6 * 86400)
        af._insert_message(new_id, 1, 'user', '边界消息', 'm', {}, 0, 10)
        run_id = af._insert_window(
            uid='run', nickname='run', persona='elderly', topic='跨天进行中', model='m',
            planned_at=now - 20 * 86400, target_turns=1, source='auto',
            day='2026-12-01', status='running', now=now - 20 * 86400)
        af._insert_message(run_id, 1, 'user', '运行中消息', 'm', {}, 0, 10)
        db.execute('INSERT INTO autofarm_plans(day, uid, generated_at) VALUES (?,?,?)',
                   ('2026-12-15', 'old', now))
        db.execute('INSERT INTO autofarm_plans(day, uid, generated_at) VALUES (?,?,?)',
                   ('2026-12-16', 'new', now))
        res = af.prune_old_logs(now)
        self.assertEqual(res, {'cutoff_day': '2026-12-16', 'windows': 1, 'messages': 1, 'plans': 1})
        ids = {int(r['id']) for r in db.query('SELECT id FROM autofarm_windows')}
        self.assertNotIn(old_id, ids)
        self.assertIn(new_id, ids)
        self.assertIn(run_id, ids)  # 进行中的窗口不清理
        self.assertIsNone(db.query_one('SELECT 1 FROM autofarm_messages WHERE window_id = ?', (old_id,)))
        self.assertIsNotNone(db.query_one('SELECT 1 FROM autofarm_messages WHERE window_id = ?', (new_id,)))
        self.assertIsNotNone(db.query_one('SELECT 1 FROM autofarm_messages WHERE window_id = ?', (run_id,)))
        self.assertIsNone(db.query_one("SELECT 1 FROM autofarm_plans WHERE day='2026-12-15'"))
        self.assertIsNotNone(db.query_one("SELECT 1 FROM autofarm_plans WHERE day='2026-12-16'"))

    def test_ensure_day_plan_idempotent(self):
        af.save_config({'enabled': True})
        af.save_profiles({
            'u1': af.normalise_profile('u1', {'nickname': '老王', 'persona': 'elderly',
                                               'enabled': True, 'windows_per_day': 3,
                                               'turns_min': 2, 'turns_max': 4,
                                               'active_start': 8, 'active_end': 23}),
            'u2': af.normalise_profile('u2', {'nickname': '小李', 'persona': 'youth',
                                               'enabled': False}),
        })
        now = _ts(2026, 12, 19, 9, 0)
        created = af.ensure_day_plan(now)
        self.assertTrue(1 <= len(created) <= 3)
        rows = db.query("SELECT * FROM autofarm_windows WHERE uid='u1' AND day='2026-12-19'")
        self.assertEqual(len(rows), len(created))
        self.assertEqual(af.ensure_day_plan(now), [])  # 第二次不重复
        self.assertEqual(db.query("SELECT * FROM autofarm_windows WHERE uid='u2'"), [])
        payload = af._today_windows_payload('2026-12-19')
        self.assertEqual(payload['stats']['total'], len(created))
        self.assertEqual(payload['stats']['planned'], len(created))

    def test_ensure_day_plan_disabled_master(self):
        af.save_config({'enabled': False})
        af.save_profiles({'u1': af.normalise_profile('u1', {'persona': 'elderly', 'enabled': True})})
        # ensure_day_plan 本身不检查总开关（tick 里才检查）；调用后应能建出窗口
        created = af.ensure_day_plan(_ts(2026, 12, 19, 9, 0))
        self.assertTrue(created)

    def test_ensure_day_plan_auto_persona(self):
        af.save_config({'enabled': True})
        profiles = {}
        for uid in ('a', 'b', 'c', 'd'):
            profiles[uid] = af.normalise_profile(uid, {'nickname': uid, 'enabled': True,
                                                       'windows_per_day': 1, 'persona': ''})
        af.save_profiles(profiles)
        now = _ts(2026, 12, 21, 0, 30)  # 周一 00:30
        created = af.ensure_day_plan(now)
        self.assertTrue(created)
        got = af.get_profiles()
        personas = [got[uid]['persona'] for uid in ('a', 'b', 'c', 'd')]
        # 4 个启用且没选人设的账号 → 4 种内置人设各分到一个，不重复
        self.assertEqual(sorted(personas), ['elderly', 'middle', 'teen', 'youth'])
        self.assertTrue(all(got[uid]['persona_auto'] for uid in ('a', 'b', 'c', 'd')))
        # 首次自动分配就带上一套同层场景（职业；青年另有子阶段），并记下轮换月份
        for uid in ('a', 'b', 'c', 'd'):
            self.assertIn(got[uid]['occupation'], af.OCCUPATIONS)
            self.assertEqual(got[uid]['rotation_month'], '2026-12')
            if got[uid]['persona'] == 'youth':
                self.assertIn(got[uid]['stage'], af.PERSONA_STAGES['youth'])
            else:
                self.assertEqual(got[uid]['stage'], '')
        self.assertEqual(af.ensure_day_plan(now), [])  # 第二次不重复
        # 每个人的窗口都落在对应人设的允许时段内（周一）
        for uid in ('a', 'b', 'c', 'd'):
            rows = db.query("SELECT planned_at FROM autofarm_windows WHERE uid = ? AND day = '2026-12-21'", (uid,))
            band = af._effective_bands(got[uid], now)
            self.assertEqual(len(rows), 1)
            h = time.localtime(int(rows[0]['planned_at'])).tm_hour + time.localtime(int(rows[0]['planned_at'])).tm_min / 60.0
            self.assertTrue(any(a <= h < b for a, b in band), (uid, h, band))

    def test_ensure_day_plan_risk_extra_and_limit_excluded(self):
        af.save_config({'enabled': True})
        af.save_profiles({
            'r': af.normalise_profile('r', {'nickname': 'r', 'enabled': True, 'persona': 'elderly',
                                            'windows_per_day': 1, 'turns_min': 1, 'turns_max': 1}),
            'l': af.normalise_profile('l', {'nickname': 'l', 'enabled': True, 'persona': 'elderly',
                                            'windows_per_day': 1, 'turns_min': 1, 'turns_max': 1}),
        })
        now = _ts(2026, 12, 21, 0, 30)
        accounts = [
            {'uid': 'r', 'needs_relogin': True},                 # 受限 → 加权 +1~2
            {'uid': 'l', 'cooling': True, 'rate_limited_models': ['x']},  # 限流 → 不算
        ]
        af.ensure_day_plan(now, accounts=accounts)
        nr = db.query_one("SELECT COUNT(*) AS n FROM autofarm_windows WHERE uid = 'r' AND day = '2026-12-21'")['n']
        nl = db.query_one("SELECT COUNT(*) AS n FROM autofarm_windows WHERE uid = 'l' AND day = '2026-12-21'")['n']
        self.assertTrue(2 <= nr <= 3)
        self.assertEqual(nl, 1)

    def test_ensure_day_plan_monthly_rotation(self):
        af.save_config({'enabled': True})
        af.save_profiles({
            'y': af.normalise_profile('y', {'nickname': '青年号', 'persona': 'youth', 'persona_auto': True,
                                            'stage': 'college', 'occupation': 'accountant',
                                            'rotation_month': '2026-11', 'enabled': True,
                                            'windows_per_day': 1, 'turns_min': 1, 'turns_max': 1,
                                            'background': '住省会，爱打游戏'}),
            'e': af.normalise_profile('e', {'nickname': '手动号', 'persona': 'elderly', 'persona_auto': False,
                                            'occupation': 'teacher', 'rotation_month': '2026-11',
                                            'enabled': True, 'windows_per_day': 1,
                                            'turns_min': 1, 'turns_max': 1}),
        })
        self.assertTrue(af.ensure_day_plan(_ts(2026, 12, 21, 0, 30)))
        got = af.get_profiles()
        y = got['y']
        self.assertEqual(y['persona'], 'youth')
        self.assertEqual(y['rotation_month'], '2026-12')
        self.assertIn(y['stage'], af.PERSONA_STAGES['youth'])
        self.assertNotEqual(y['stage'], 'college')
        self.assertIn(y['occupation'], af.OCCUPATIONS)
        self.assertNotEqual(y['occupation'], 'accountant')
        self.assertEqual(y['background'], '住省会，爱打游戏')  # 不覆盖手填背景
        # 手动选人设的档案不动
        self.assertEqual(got['e']['occupation'], 'teacher')
        self.assertEqual(got['e']['rotation_month'], '2026-11')
        # 当月内新的一天（12-22）再排程：同一个月不重复轮换
        self.assertTrue(af.ensure_day_plan(_ts(2026, 12, 22, 0, 30)))
        got2 = af.get_profiles()
        self.assertEqual(got2['y']['stage'], y['stage'])
        self.assertEqual(got2['y']['occupation'], y['occupation'])
        # 跨入 2027-01：在同一个人设里再换一套子阶段/职业
        self.assertTrue(af.ensure_day_plan(_ts(2027, 1, 1, 0, 30)))
        got3 = af.get_profiles()
        self.assertEqual(got3['y']['persona'], 'youth')
        self.assertEqual(got3['y']['rotation_month'], '2027-01')
        self.assertNotEqual(got3['y']['stage'], y['stage'])
        self.assertNotEqual(got3['y']['occupation'], y['occupation'])

    def test_ensure_day_plan_rolls_back_failed_account(self):
        af.save_config({'enabled': True})
        af.save_profiles({
            'bad': af.normalise_profile('bad', {'nickname': 'bad', 'persona': 'elderly', 'enabled': True,
                                                'windows_per_day': 1, 'turns_min': 1, 'turns_max': 1}),
            'good': af.normalise_profile('good', {'nickname': 'good', 'persona': 'elderly', 'enabled': True,
                                                  'windows_per_day': 1, 'turns_min': 1, 'turns_max': 1}),
        })
        orig = af._insert_window

        def flaky(**kw):
            if kw.get('uid') == 'bad':
                raise RuntimeError('boom')
            return orig(**kw)

        with mock.patch.object(af, '_insert_window', side_effect=flaky):
            created = af.ensure_day_plan(_ts(2026, 12, 21, 0, 30))
        self.assertTrue(created)
        # 失败账号：占位行与已插窗口都回滚；成功账号不受影响
        self.assertIsNone(db.query_one("SELECT 1 FROM autofarm_plans WHERE day='2026-12-21' AND uid='bad'"))
        self.assertEqual(db.query("SELECT * FROM autofarm_windows WHERE uid='bad' AND day='2026-12-21'"), [])
        self.assertIsNotNone(db.query_one("SELECT 1 FROM autofarm_plans WHERE day='2026-12-21' AND uid='good'"))
        self.assertTrue(db.query("SELECT * FROM autofarm_windows WHERE uid='good' AND day='2026-12-21'"))
        # 失败账号下一轮可以重新排（占位已清）
        self.assertTrue(af.ensure_day_plan(_ts(2026, 12, 21, 0, 35)))
        self.assertTrue(db.query("SELECT * FROM autofarm_windows WHERE uid='bad' AND day='2026-12-21'"))

    def test_ensure_day_plan_takes_over_legacy_zero_claim_row(self):
        af.save_config({'enabled': True})
        af.save_profiles({
            'u1': af.normalise_profile('u1', {'nickname': '老王', 'persona': 'elderly', 'enabled': True,
                                               'windows_per_day': 1, 'turns_min': 1, 'turns_max': 1}),
        })
        now = _ts(2026, 12, 21, 9, 0)
        # 旧版本/外部写入的遗留占位行 generated_at=0：不能把账号一整天卡死
        db.execute("INSERT INTO autofarm_plans(day, uid, generated_at) VALUES ('2026-12-21', 'u1', 0)")
        created = af.ensure_day_plan(now)
        self.assertTrue(created)
        row = db.query_one("SELECT generated_at FROM autofarm_plans WHERE day='2026-12-21' AND uid='u1'")
        self.assertIsNotNone(row)
        self.assertNotEqual(int(row['generated_at']), 0)
        self.assertTrue(db.query("SELECT * FROM autofarm_windows WHERE uid='u1' AND day='2026-12-21'"))
        # 正常占用（非 0 token）仍必须跳过，不能抢占正在排程的账号
        db.execute("DELETE FROM autofarm_plans WHERE day='2026-12-22' AND uid='u1'")
        db.execute("INSERT INTO autofarm_plans(day, uid, generated_at) VALUES ('2026-12-22', 'u1', 123456)")
        self.assertEqual(af.ensure_day_plan(_ts(2026, 12, 22, 9, 0)), [])
        self.assertEqual(db.query("SELECT * FROM autofarm_windows WHERE uid='u1' AND day='2026-12-22'"), [])

    def test_ensure_day_plan_empty_plan_rolls_back_and_retries(self):
        af.save_config({'enabled': True})
        af.save_profiles({
            'u1': af.normalise_profile('u1', {'nickname': '老王', 'persona': 'elderly', 'enabled': True,
                                               'windows_per_day': 1, 'turns_min': 1, 'turns_max': 1}),
        })
        now = _ts(2026, 12, 21, 9, 0)
        # 还有可用时段却返回空计划 → 视为异常，占位行必须回滚，下一轮可重排
        with mock.patch.object(af, 'plan_day_windows', return_value=[]):
            self.assertEqual(af.ensure_day_plan(now), [])
        self.assertIsNone(db.query_one("SELECT 1 FROM autofarm_plans WHERE day='2026-12-21' AND uid='u1'"))
        self.assertEqual(db.query("SELECT * FROM autofarm_windows WHERE uid='u1' AND day='2026-12-21'"), [])
        self.assertTrue(af.ensure_day_plan(now))
        self.assertTrue(db.query("SELECT * FROM autofarm_windows WHERE uid='u1' AND day='2026-12-21'"))

    def test_ensure_day_plan_partial_insert_rolls_back(self):
        af.save_config({'enabled': True})
        af.save_profiles({
            'bad': af.normalise_profile('bad', {'nickname': 'bad', 'persona': 'elderly', 'enabled': True,
                                                'windows_per_day': 2, 'turns_min': 1, 'turns_max': 1}),
            'good': af.normalise_profile('good', {'nickname': 'good', 'persona': 'elderly', 'enabled': True,
                                                  'windows_per_day': 2, 'turns_min': 1, 'turns_max': 1}),
        })
        now = _ts(2026, 12, 21, 9, 0)
        fixed_plan = [
            {'planned_at': now + 3600, 'topic': '养生保健', 'turns': 1},
            {'planned_at': now + 7200, 'topic': '锻炼身体', 'turns': 1},
        ]
        orig = af._insert_window
        seen = []

        def flaky(**kw):
            if kw.get('uid') == 'bad':
                seen.append(kw['planned_at'])
                if len(seen) >= 2:
                    raise RuntimeError('boom on second window')
            return orig(**kw)

        with mock.patch.object(af, 'plan_day_windows', return_value=fixed_plan), \
                mock.patch.object(af, '_insert_window', side_effect=flaky):
            created = af.ensure_day_plan(now)
        self.assertEqual(len(created), 2)  # 只有 good 的两个窗口保留
        self.assertIsNone(db.query_one("SELECT 1 FROM autofarm_plans WHERE day='2026-12-21' AND uid='bad'"))
        self.assertEqual(db.query("SELECT * FROM autofarm_windows WHERE uid='bad' AND day='2026-12-21'"), [])
        self.assertEqual(
            len(db.query("SELECT * FROM autofarm_windows WHERE uid='good' AND day='2026-12-21'")), 2)
        # 回滚干净后下一轮 bad 能重新排出来
        self.assertTrue(af.ensure_day_plan(now + 300))
        self.assertTrue(db.query("SELECT * FROM autofarm_windows WHERE uid='bad' AND day='2026-12-21'"))

    def test_insert_window_and_detail(self):
        wid = af._insert_window(uid='u1', nickname='老王', persona='elderly', topic='养生保健',
                                model='glm-5.3-flash', planned_at=123, target_turns=2,
                                source='manual', day='2026-12-19')
        af._insert_message(wid, 1, 'user', '你好', 'glm-5.3-flash', {'prompt_tokens': 10}, 0.1, 100)
        d = af._window_detail_sync(wid)
        self.assertEqual(d['window']['status'], 'planned')
        self.assertEqual(len(d['messages']), 1)
        self.assertEqual(d['messages'][0]['content'], '你好')

    def test_claim_window_once_and_finish_clears_manual(self):
        wid = af._insert_window(uid='u1', nickname='老王', persona='elderly', topic='体检', model='m',
                                planned_at=123, target_turns=2, source='manual', day='2026-12-19')
        af._manual_scripts[wid] = ['hi']
        af._manual_backgrounds[wid] = 'bg'
        af._manual_occupations[wid] = 'teacher'
        self.assertTrue(af._claim_window(wid))
        self.assertFalse(af._claim_window(wid))  # 已 running，不能二次认领
        st = db.query_one('SELECT status FROM autofarm_windows WHERE id=?', (wid,))['status']
        self.assertEqual(st, 'running')
        af._finish_window(wid, 'failed', 'x')
        self.assertNotIn(wid, af._manual_scripts)
        self.assertNotIn(wid, af._manual_backgrounds)
        self.assertNotIn(wid, af._manual_occupations)
        st = db.query_one('SELECT status FROM autofarm_windows WHERE id=?', (wid,))['status']
        self.assertEqual(st, 'failed')


class ExternalApiTests(unittest.IsolatedAsyncioTestCase):
    """外部 API 引擎（用本地 mock 的 OpenAI 兼容服务）。"""

    def setUp(self):
        _MockExtHandler.requests.clear()
        db.execute('DELETE FROM settings WHERE key = ?', (af._CFG_KEY,))
        af.save_config({
            'sim_provider': 'external',
            'ext_api_base': f'http://127.0.0.1:{_PORT}/v1',
            'ext_model': 'mock-model',
            'ext_api_key': 'sk-mock-1234',
            'ext_mode': 'script',
        })

    async def test_execute_window_claim_fail_clears_manual(self):
        wid = af._insert_window(uid='u1', nickname='老王', persona='elderly', topic='体检', model='m',
                                planned_at=123, target_turns=1, source='manual', day='2026-12-19')
        db.execute("UPDATE autofarm_windows SET status='cancelled' WHERE id=?", (wid,))
        af._manual_scripts[wid] = ['hi']
        af._manual_backgrounds[wid] = 'bg'
        af._manual_occupations[wid] = 'teacher'
        await af._execute_window_inner(wid)
        self.assertNotIn(wid, af._manual_scripts)
        self.assertNotIn(wid, af._manual_backgrounds)
        self.assertNotIn(wid, af._manual_occupations)

    async def test_tick_skips_other_day_planned_windows(self):
        af.save_config({'enabled': False})
        old_ts = _ts(2026, 12, 18, 10, 0)
        af._insert_window(uid='u1', nickname='老王', persona='elderly', topic='旧窗口', model='m',
                          planned_at=old_ts, target_turns=1, source='auto', day='2026-12-18')
        called = []

        async def fake_exec(w):
            called.append(w)

        orig = af.execute_window
        af.execute_window = fake_exec
        try:
            await af.tick(_ts(2026, 12, 19, 10, 0))
        finally:
            af.execute_window = orig
        self.assertEqual(called, [])  # 跨天遗留的 planned 窗口不补发

    async def test_publish_event_fanout(self):
        q = asyncio.Queue()
        af._sse_queues.add(q)
        try:
            af._publish_event('window_finished', id=5, status='done')
            ev = await asyncio.wait_for(q.get(), timeout=1)
            self.assertEqual(ev['kind'], 'window_finished')
            self.assertEqual(ev['id'], 5)
        finally:
            af._sse_queues.discard(q)

    async def test_save_profile_keeps_auto_rotation_unless_scene_changed(self):
        af.save_profiles({'p': af.normalise_profile('p', {
            'persona': 'youth', 'persona_auto': True, 'stage': 'college',
            'occupation': 'accountant', 'rotation_month': '2026-12'})})
        admin = {'role': 'admin', 'username': 'admin'}
        # 只改权重/窗口等：人设/子阶段/职业没变 → persona_auto 保留（轮换不被误停）
        r = await af.api_save_profile('p', {'persona': 'youth', 'stage': 'college',
                                            'occupation': 'accountant', 'weight': 2}, user=admin)
        self.assertTrue(r['profile']['persona_auto'])
        self.assertEqual(r['profile']['weight'], 2)
        # 手动换了职业 → 视为接管场景，停用自动轮换
        r2 = await af.api_save_profile('p', {'persona': 'youth', 'stage': 'college',
                                             'occupation': 'teacher'}, user=admin)
        self.assertFalse(r2['profile']['persona_auto'])
        self.assertEqual(r2['profile']['occupation'], 'teacher')

    async def test_call_external_chat_ok(self):
        res = await af.call_external_chat([{'role': 'user', 'content': '只回复两个字：收到'}])
        self.assertTrue(res['ok'])
        self.assertEqual(res['content'], '收到')
        req = _MockExtHandler.requests[-1]
        self.assertEqual(req['path'], '/v1/chat/completions')
        self.assertEqual(req['auth'], 'Bearer sk-mock-1234')
        self.assertEqual(req['body']['model'], 'mock-model')
        self.assertEqual(res['model'], 'ext:mock-model')

    async def test_generate_script_lines(self):
        r = await af.generate_script_lines(persona='elderly', persona_def=af.PERSONAS['elderly'],
                                           persona_desc='', topic='养生保健', turns=3)
        self.assertTrue(r['ok'])
        self.assertEqual(len(r['lines']), 3)
        self.assertIn('血压', r['lines'][0])
        self.assertTrue(r['model'].startswith('ext:'))

    async def test_generate_user_line_external(self):
        g = await af.generate_user_line(
            uid='u1', prof={}, persona='elderly', persona_def=af.PERSONAS['elderly'],
            persona_desc='', topic='养生保健', history=[], turn=1, total=2,
            sim_account='', sim_model='glm-5.3-flash',
        )
        self.assertEqual(g['text'], '收到')
        self.assertEqual(g['model'], 'ext:mock-model')
        self.assertEqual(g['error'], '')

    async def test_generate_user_line_external_failure_falls_back(self):
        af.save_config({'ext_api_base': 'http://127.0.0.1:9/v1'})
        g = await af.generate_user_line(
            uid='u1', prof={}, persona='elderly', persona_def=af.PERSONAS['elderly'],
            persona_desc='', topic='养生保健', history=[], turn=1, total=2,
            sim_account='', sim_model='glm-5.3-flash',
        )
        self.assertIn('外部模型调用失败', g['error'])
        self.assertTrue(g['text'])          # 模板句兜底
        self.assertEqual(g['model'], 'ext:mock-model')
        self.assertIsNone(g['credit'])

    async def test_generate_persona_draft_and_confirm(self):
        admin = {'role': 'admin', 'username': 'admin'}
        af.save_profiles({'u1': af.normalise_profile('u1', {
            'persona': 'elderly', 'occupation': 'accountant', 'background': '旧背景', 'topics': ['旧话题']})})
        async def fake_list():
            return [{'uid': 'u1', 'nickname': '测试号', 'usable': True}]
        try:
            with mock.patch.object(af, 'list_accounts_safe', side_effect=fake_list):
                r = await af.api_generate_persona({'uid': 'u1'}, user=admin)
                self.assertTrue(r['ok'])
                draft = r['draft']
                self.assertIn(draft['persona'], ('elderly', 'middle', 'youth', 'teen'))
                self.assertIn(draft['occupation'], af.OCCUPATIONS)
                self.assertTrue(draft['persona_name'] and draft['occupation_name'] and draft['role'])
                self.assertIn('陈阿姨', draft['background'])
                self.assertEqual(draft['topics'], [])
                self.assertEqual(r['model'], 'ext:mock-model')
                req = _MockExtHandler.requests[-1]['body']
                self.assertIn('【账号人设生成】', json.dumps(req, ensure_ascii=False))
                # 生成草稿不会改动档案，必须等确认保存
                before = af.get_profiles()['u1']
                self.assertEqual(before['persona'], 'elderly')
                self.assertEqual(before['topics'], ['旧话题'])
                # 确认应用：把草稿字段写入对应账号
                saved = await af.api_save_profile('u1', {
                    'persona': draft['persona'], 'stage': draft['stage'],
                    'occupation': draft['occupation'], 'background': draft['background'],
                    'topics': draft['topics'],
                }, user=admin)
                prof = saved['profile']
                self.assertEqual(prof['persona'], draft['persona'])
                self.assertEqual(prof['stage'], draft['stage'])
                self.assertEqual(prof['occupation'], draft['occupation'])
                self.assertEqual(prof['background'], draft['background'])
                self.assertEqual(prof['topics'], [])
                self.assertFalse(prof['persona_auto'])
        finally:
            af.save_profiles({})

    async def test_config_farm_manual_cooling_toggle(self):
        admin = {'role': 'admin', 'username': 'admin'}
        old = af.get_config().get('farm_manual_cooling', True)
        try:
            r = await af.api_save_config({'farm_manual_cooling': False}, user=admin)
            self.assertFalse(r['config']['farm_manual_cooling'])
            self.assertFalse(af.get_config()['farm_manual_cooling'])
            r2 = await af.api_save_config({'farm_manual_cooling': True}, user=admin)
            self.assertTrue(r2['config']['farm_manual_cooling'])
            self.assertTrue(af.get_config()['farm_manual_cooling'])
        finally:
            af.save_config({'farm_manual_cooling': old})

    async def test_list_accounts_safe_merges_groups(self):
        groups = [
            {'id': None, 'name': '默认上游', 'is_default': True, 'auth_dir': os.environ['WB_AUTH_DIR']},
            {'id': 2, 'name': 'ZHY', 'is_default': False, 'auth_dir': '/tmp/zhy-auths'},
            {'id': 9, 'name': '坏分组', 'is_default': False, 'auth_dir': '/tmp/bad'},
        ]
        async def fake_list(upstream_id=None, user=None):
            if upstream_id is None:
                return {'accounts': [{'uid': 'u1', 'nickname': '默认号'}]}
            if upstream_id == 2:
                return {'accounts': [{'uid': 'u2', 'nickname': 'ZHY号'},
                                     {'uid': 'u1', 'nickname': '重复号'}]}
            raise RuntimeError('group unreachable')
        with mock.patch.object(af, '_upstream_groups', return_value=groups), \
                mock.patch.object(af.accounts_mod, 'list_accounts', side_effect=fake_list):
            accs = await af.list_accounts_safe()
        self.assertEqual([a['uid'] for a in accs], ['u1', 'u2'])
        self.assertEqual(accs[0]['upstream_id'], None)
        self.assertEqual(accs[0]['upstream_name'], '默认上游')
        self.assertTrue(accs[0]['upstream_is_default'])
        self.assertEqual(accs[1]['upstream_id'], 2)
        self.assertEqual(accs[1]['upstream_name'], 'ZHY')
        self.assertFalse(accs[1]['upstream_is_default'])

    async def test_find_group_account_and_pick_sim_group(self):
        g2 = os.path.join(TMP, 'group2-auths')
        os.makedirs(g2, exist_ok=True)
        with open(os.path.join(g2, 'workbuddy-u2.json'), 'w', encoding='utf-8') as f:
            json.dump({'account': {'uid': 'u2', 'nickname': 'ZHY号'},
                       'auth': {'accessToken': 'tok', 'refreshToken': 'rt',
                                'expiresAt': int(time.time()) + 3600}}, f)
        groups = [
            {'id': None, 'name': '默认上游', 'is_default': True, 'auth_dir': os.environ['WB_AUTH_DIR']},
            {'id': 2, 'name': 'ZHY', 'is_default': False, 'auth_dir': g2},
        ]
        with mock.patch.object(af, '_upstream_groups', return_value=groups):
            grp, acct = af._find_group_account('u2', 2)
            self.assertEqual(grp['id'], 2)
            self.assertEqual(acct['uid'], 'u2')
            self.assertEqual(str(af._group_auth_dir(grp)), g2)
            grp_auto, acct_auto = af._find_group_account('u2')
            self.assertEqual(grp_auto['id'], 2)
            self.assertEqual(acct_auto['uid'], 'u2')
            self.assertEqual(af._find_group_account('u2', 3), (None, None))
        accounts = [
            {'uid': 'u1', 'nickname': '一号', 'realm': 'cn', 'upstream_id': None, 'credits': 10},
            {'uid': 'u2', 'nickname': 'ZHY号', 'realm': 'cn', 'upstream_id': 2, 'credits': 20},
        ]
        uid, nick, gid = af._pick_sim_account('u1', accounts, 'u2', 'glm-5.3-flash')
        self.assertEqual((uid, nick, gid), ('u2', 'ZHY号', 2))
        uid, nick, gid = af._pick_sim_account('u2', accounts, '', 'glm-5.3-flash')
        self.assertEqual((uid, gid), ('u1', None))
        uid, nick, gid = af._pick_sim_account('u3', accounts, '', 'glm-5.3-flash')
        self.assertEqual((uid, gid), ('u2', 2))

    async def test_api_logs_filters_stats_and_retention(self):
        admin = {'role': 'admin', 'username': 'admin'}
        today = af._day_str()
        old_day = af._day_str(int(time.time()) - 10 * 86400)
        ids = []
        try:
            old_id = af._insert_window(uid='log_u1', nickname='日志号', persona='elderly',
                                       topic='旧', model='m', planned_at=1700000000,
                                       target_turns=1, source='auto', day=old_day, status='done')
            ids.append(old_id)
            ok_id = af._insert_window(uid='log_u1', nickname='日志号', persona='elderly',
                                      topic='新完成', model='m', planned_at=int(time.time()),
                                      target_turns=2, source='auto', day=today, status='done')
            ids.append(ok_id)
            db.execute('UPDATE autofarm_windows SET done_turns=2, credits=1.5 WHERE id=?', (ok_id,))
            fail_id = af._insert_window(uid='log_u1', nickname='日志号', persona='elderly',
                                        topic='新失败', model='m', planned_at=int(time.time()),
                                        target_turns=2, source='manual', day=today, status='failed')
            ids.append(fail_id)
            db.execute("UPDATE autofarm_windows SET error='上游失败' WHERE id=?", (fail_id,))
            af._insert_message(ok_id, 1, 'user', '你好', 'm', {}, 0, 10)
            r = await af.api_logs(uid='log_u1', days=7, status=None, limit=200, user=admin)
            self.assertEqual(r['retention_days'], 7)
            self.assertEqual(r['days'], 7)
            self.assertEqual(r['since_day'], af._log_cutoff_day(int(time.time()), 7))
            self.assertEqual(r['total'], 2)  # 10 天前的旧窗口不返回
            self.assertEqual(r['stats']['done'], 1)
            self.assertEqual(r['stats']['failed'], 1)
            self.assertEqual(r['stats']['turns'], 2)
            self.assertEqual(r['stats']['credits'], 1.5)
            self.assertEqual({int(w['id']) for w in r['windows']}, {ok_id, fail_id})
            r2 = await af.api_logs(uid='log_u1', days=7, status='failed', limit=200, user=admin)
            self.assertEqual([int(w['id']) for w in r2['windows']], [fail_id])
            self.assertEqual(r2['stats']['failed'], 1)
            r3 = await af.api_logs(uid='log_u1', days=1, status=None, limit=200, user=admin)
            self.assertIn(ok_id, {int(w['id']) for w in r3['windows']})
        finally:
            db.execute("DELETE FROM autofarm_messages WHERE window_id IN (SELECT id FROM autofarm_windows WHERE uid='log_u1')")
            db.execute("DELETE FROM autofarm_windows WHERE uid='log_u1'")

    async def test_workbuddy_provider_ignores_external(self):
        af.save_config({'sim_provider': 'workbuddy'})
        # provider=workbuddy 时 generate_user_line 不会走外部 API；模拟账号在测试环境无 auth → 模板兜底
        g = await af.generate_user_line(
            uid='u1', prof={}, persona='elderly', persona_def=af.PERSONAS['elderly'],
            persona_desc='', topic='养生保健', history=[], turn=1, total=2,
            sim_account='u1', sim_model='glm-5.3-flash',
        )
        self.assertEqual(len(_MockExtHandler.requests), 0)
        self.assertTrue(g['text'])


if __name__ == '__main__':
    unittest.main(verbosity=2)