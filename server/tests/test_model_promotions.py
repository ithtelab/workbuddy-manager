"""所有活动、目录、价格和凭据均为本地合成数据。"""
from __future__ import annotations

from datetime import datetime
import json
import unittest
from unittest import mock

import httpx

from server import db
from server.routers import accounts, gateway
from server.services import grouppool, modelcatalog, modelpromotions, tencent, wb2api


def _time(hhmm, day=10):
    return int(datetime.fromisoformat(f'2026-03-{day:02}T{hhmm}:00+08:00').timestamp())


def _offer(**changes):
    return {
        'enabled': True, 'modelIds': ['available'],
        'badge': {'label': '积分活动'}, 'hover': {'textZh': '活动持续至次日凌晨'},
        'schedule': {'timezone': 'Asia/Shanghai', 'daily': [{'start': '22:00', 'end': '2:30'}]},
        **changes,
    }


def _fields(*raw, now=None):
    rules = modelpromotions.for_catalog({'modelPromotions': list(raw)}, {'available': {}})
    return modelpromotions.active(rules.get('available', []), now or _time('23:00'))


class PromotionRulesTest(unittest.TestCase):
    def test_exact_model_only_and_explicit_enabled(self):
        for override in ({'enabled': False}, {'enabled': 1}, {'enabled': 'true'},
                         {'modelIds': ['missing']}, {'modelIds': ['global:available']},
                         {'modelIds': ['available ']}, {'modelIds': ['*']}, {'modelIds': 'available'},
                         {'modelIds': [None, {}]}, {'priority': True}, {'priority': 2**42}):
            with self.subTest(override=override):
                self.assertEqual(_fields(_offer(**override)), {})

    def test_overnight_and_earliest_verified_end(self):
        offer = _offer()
        self.assertFalse(_fields(offer, now=_time('21:59')))
        for now in (_time('22:00'), _time('00:00', 11), _time('02:29', 11)):
            self.assertEqual(_fields(offer, now=now)['promotion_ends_at'], _time('02:30', 11))
        self.assertFalse(_fields(offer, now=_time('02:30', 11)))
        offer['schedule'].update(validFrom='2026-03-10T14:15:00Z', validUntil='2026-03-10T15:30:00Z')
        self.assertFalse(_fields(offer, now=_time('22:14')))
        self.assertEqual(_fields(offer, now=_time('22:15'))['promotion_ends_at'], _time('23:30'))
        self.assertFalse(_fields(offer, now=_time('23:30')))

    def test_malformed_windows_never_become_all_day(self):
        for schedule in (None, 'night', {'timezone': 'local'}, {'daily': []}, {'weekly': [1]},
                         {'validFrom': '2026-03-10'}, {'validUntil': 'unknown'},
                         {'timezone': 'Asia/Shanghai', 'daily': [{'start': '24:00', 'end': '03:00'}]},
                         {'timezone': 'Asia/Shanghai', 'daily': [{'start': '22:00', 'end': '22:00'}]},
                         {'daily': [{'start': '22:00', 'end': '02:30'}]}):
            with self.subTest(schedule=schedule):
                self.assertEqual(_fields(_offer(schedule=schedule)), {})

    def test_no_price_inference_from_copy_and_no_tracking(self):
        copy = _offer(badge={'label': '优惠时段'}, hover={'textZh': '当天 22:00–23:00 积分5折'},
                      trackingId='internal', id='internal', schedule={})
        out = _fields(copy)
        self.assertEqual(out, {'promotion_numeric': False, 'promotion_label': '优惠时段',
                               'promotion_hint': '当天 22:00–23:00 积分5折'})
        for factor in (False, True, 1, 3, -1, '0.2', float('nan'), float('inf')):
            self.assertFalse(_fields(_offer(discount={'factor': factor}))['promotion_numeric'])
        for factor in (0, 0.25):
            numeric = _offer(discount={'factor': factor, 'discountedCredits': 'x0'},
                             badge={}, hover={}, schedule={})
            self.assertEqual(_fields(numeric), {'promotion_numeric': True})

    def test_priority_considers_only_active_events(self):
        expired = _offer(priority=10, schedule={'validUntil': '2026-03-01T00:00:00Z'})
        live = _offer(priority=5, badge={'label': '有效活动'})
        self.assertEqual(_fields(expired, _offer(), live)['promotion_label'], '有效活动')

    def test_reject_controls_contacts_credentials_and_injected_content(self):
        for unsafe in ('test\nmore', 'x\u202ey', 'a' * 181, '13012345678', 'xxx@example.invalid',
                       'sk-password', 'Authorization: Bearer data', 'wbk_demo', 'user@example.org',
                       'https://unsafe.invalid/test', '<a>link</a>', '[活动](url)', None, {}, 1234):
            with self.subTest(value=unsafe):
                self.assertEqual(_fields(_offer(badge={'label': unsafe}, hover={'textZh': unsafe})), {})
                self.assertFalse(modelpromotions.alias_target(unsafe))
        self.assertFalse(modelpromotions.public_fields({'promotion_numeric': 1, 'promotion_label': '活动'}))
        self.assertFalse(modelpromotions.public_fields({'promotion_numeric': True, 'promotion_ends_at': 1}))
        self.assertEqual(modelpromotions.alias_target('global:chat-1.2'), {'alias_of': 'global:chat-1.2'})


class PromotionCatalogTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        modelcatalog.invalidate()
        self.addCleanup(modelcatalog.invalidate)
        self.paths = []
        self.enterContext(mock.patch.object(tencent, '_hdr', return_value={}))
        self.enterContext(mock.patch.object(tencent, 'chat_base', return_value='https://offline.invalid'))
        self.enterContext(mock.patch.object(tencent, '_account_http_client',
                                            side_effect=lambda *_: httpx.AsyncClient(
                                                transport=httpx.MockTransport(self.respond))))

    def respond(self, req):
        self.paths.append(req.url.path)
        data = {'models': [{'id': 'available', 'maxOutputTokens': 999, 'credits': 'x2'},
                           {'id': 'hidden', 'maxOutputTokens': 900}],
                'agents': [{'name': 'cli', 'models': ['available']}]}
        if req.url.path == '/v3/config':
            data['modelPromotions'] = [
                _offer(id='event-video', tags=['text-to-video'], modelIds=['available', 'hidden', 'absent'],
                       trackingId='internal-tracking', discount={'factor': 0, 'discountedCredits': 'x0'}),
            ]
        else:
            data['modelPromotions'] = [_offer(badge={'label': '忽略企业端点活动'}, priority=99, schedule={})]
        return httpx.Response(200, json={'code': 0, 'data': data})

    async def test_dynamic_cached_fields_no_extra_calls_or_new_models(self):
        a = {'file': 'workbuddy-a.json', 'uid': 'one', 'realm': 'cn', 'remain_seconds': 900}
        with mock.patch.object(wb2api, 'list_auth_accounts', return_value=[a]), \
                mock.patch.object(modelcatalog, '_load_token', return_value='local'), \
                mock.patch.object(modelcatalog.time, 'time', return_value=_time('02:29')) as clock:
            first = await modelcatalog.catalog('cn')
            clock.return_value = _time('02:30')
            second = await modelcatalog.catalog('cn')
        self.assertCountEqual(self.paths, ['/v3/config', '/console/enterprises/personal/models'])
        self.assertTrue(second['cached'])
        self.assertEqual(first['models'][0]['promotion_label'], '积分活动')
        self.assertTrue(first['models'][0]['promotion_numeric'])
        self.assertNotIn('promotion_label', second['models'][0])
        for result in (first, second):
            names = {m['id'] for m in result['models']}
            self.assertFalse(names & {'hidden', 'absent', 'event-video'})
            self.assertEqual(result['models'][0]['credits'], 'x2')
            self.assertNotIn('internal-tracking', json.dumps(result))
            self.assertNotIn('_promotion_rules', result)

    async def test_same_host_group_only_projects_current_verified_fields(self):
        with mock.patch.object(tencent.time, 'time', return_value=_time('23:00')):
            ok, rows = await tencent.fetch_models({'access_token': 'local', 'realm': 'cn'})
            self.assertTrue(ok)
            listed = grouppool._listed_model(rows[0], 'cn', _time('23:00'))
            scoped = gateway._scope_models({'data': [listed]}, {'realm': 'cn'}, local_catalog=True)
        row = scoped['data'][0]
        self.assertEqual(row['promotion_label'], '积分活动')
        self.assertEqual(row['credits'], 'x2')
        self.assertNotIn('internal-tracking', json.dumps(row))

    async def test_panel_and_scoped_alias_share_only_matching_realm_fields(self):
        current = {'source': 'tencent', 'models': [
            {'id': 'available', 'promotion_label': '积分活动', 'promotion_numeric': False}]}
        payload = {'data': [{'id': 'cn:available', 'credits': 'x2'}, {'id': 'cn:unavailable'}]}
        key = {'realm': 'cn', 'models': ['alias']}
        with mock.patch.object(wb2api, 'get_models', return_value=(True, payload)), \
                mock.patch.object(db, 'get_setting', return_value={'alias': 'available'}), \
                mock.patch.object(modelcatalog, 'catalog', return_value=current):
            panel = await accounts.models(realm='cn', user={'role': 'admin'})
            scoped = gateway._scope_models(payload, key)
            result = await gateway._drop_models_outside_catalog(scoped, key)
        self.assertEqual(panel['models'], [{'id': 'available', 'credits': 'x2',
                                            'promotion_label': '积分活动', 'promotion_numeric': False}])
        self.assertEqual(len(result['data']), 1)
        for row in (result['data'][0], gateway._as_anthropic_models(result)['data'][0]):
            self.assertEqual(row['id'], 'alias')
            self.assertEqual(row['alias_of'], 'available')
            self.assertEqual(row['promotion_label'], '积分活动')

    def test_raw_upstream_cannot_forge_metadata(self):
        payload = {'data': [{'id': 'available', 'alias_of': 'not-real', 'promotion_label': '冒用',
                             'promotion_numeric': True, 'promotion_link': 'private', 'modelPromotions': [{}]}]}
        self.assertEqual(gateway._scope_models(payload, {}), {'data': [{'id': 'available'}]})
