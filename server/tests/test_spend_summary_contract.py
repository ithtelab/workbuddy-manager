"""个人汇总的来源拆分、冻结与消费核验。仅使用合成账单。"""
from __future__ import annotations

import json
import unittest
from unittest import mock

import httpx

from server.services import spendbalance


def _cycle(total, used, remain, frozen=0, **extra):
    return {
        'CapacityUnit': 'credits', 'CycleTotalCapacity': total, 'CycleUsedCapacity': used,
        'CycleRemainCapacity': remain, 'CycleFrozenCapacity': frozen, **extra,
    }


def _summary(**extra):
    return {
        'Packages': [
            _cycle('150', '50.18999999', '99.81000001', PackageCode='primary', TotalCount=23),
            _cycle('10', '0', '10', PackageCode='bonus', TotalCount=1),
        ],
        'TotalCredits': '109.81000001',
        'SubscriptionPackageCode': '', 'SubscriptionPackageName': '体验版',
        'IsPaidUser': False, 'IsProtectedPriceUser': False,
        'CreditGroups': [
            _cycle(10, 0, 10, Kind='plan_base', Name='基础', TotalCount=1),
            _cycle(0, 0, 0, Kind='plan_bonus', TotalCount=0),
            _cycle(0, 0, 0, Kind='addon', TotalCount=0),
            _cycle(150, '50.18999999', '99.81000001', Kind='benefit', TotalCount=23),
            _cycle(0, 0, 0, Kind='model_exclusive', TotalCount=0),
        ],
        **extra,
    }


def _response(data):
    return httpx.Response(200, json={'code': 0, 'data': data})


class VerifiedSummaryContractTests(unittest.TestCase):
    def assert_rejected(self, data, reason=None):
        response = _response(data)
        for parse in (spendbalance.read_balance, spendbalance.summary_breakdown):
            with self.assertRaises(ValueError) as result:
                parse(response, uid='u')
            if reason is not None:
                self.assertEqual(spendbalance.failure_reason(result.exception), reason)

    def test_source_labels_do_not_increase_the_balance_or_escape_in_the_result(self):
        for data in (_summary(), _summary(SubscriptionPackageCode='plan-1', IsPaidUser=True, ProTrialStatus=1)):
            response = _response(data)
            self.assertEqual(spendbalance.read_balance(response, uid='u'), 109.81000001)
            self.assertEqual(spendbalance.summary_breakdown(response, uid='u'), {
                'general': 109.81000001, 'frozen': 0, 'plan_base': 10, 'plan_bonus': 0,
                'benefit': 99.81000001, 'addon': 0, 'model_exclusive': 0,
            })

    def test_legacy_missing_frozen_is_not_an_explicit_zero(self):
        data = _summary(CreditGroups=[])
        del data['Packages'][0]['CycleFrozenCapacity']
        response = _response(data)
        self.assertEqual(spendbalance.summary_breakdown(response, uid='u'), {'general': 109.81000001})
        self.assertEqual(spendbalance.read_balance(response, uid='u'), 109.81000001)

    def test_subscription_metadata_is_optional_and_case_insensitive(self):
        base = {'Packages': [_cycle(90, 5, 85, PackageCode='p')]}
        for metadata in (
            {}, {'subscriptionpackagecode': ''}, {'SubscriptionPackageName': ''},
            {'ispaiduser': True}, {'IsProtectedPriceUser': False}, {'ProTrialStatus': 0},
        ):
            with self.subTest(metadata=metadata):
                response = _response(base | metadata)
                self.assertEqual(spendbalance.summary_breakdown(response, uid='u'), {'general': 85, 'frozen': 0})
        self.assert_rejected(_summary(isPaidUser=False), 'schema')

    def test_reject_unverified_subscription_fields_and_types(self):
        for key, values in (
            ('SubscriptionPackageCode', [False, [], 'bad code', 'x' * 129, None]),
            ('SubscriptionPackageName', [1, {}, 'unknown\nplan', '名' * 257, None]),
            ('IsPaidUser', [0, 1, 'false', None]),
            ('IsProtectedPriceUser', [None, 1, 'true', {}]),
            ('ProTrialStatus', [False, '1', 1.0, 2**63, None]),
            ('UnknownCredits', [100]),
        ):
            for value in values:
                with self.subTest(key=key, value=value):
                    self.assert_rejected(_summary(**{key: value}), 'schema')
        self.assert_rejected(_summary(ProTrialStatus=-1), 'schema')
        data = _summary()
        data['Packages'][0]['IsPaidUser'] = True
        self.assert_rejected(data, 'schema')

    def test_mixed_freeze_conventions_and_exclusive_deduction_preserve_one_unit(self):
        # 套餐中第一笔包含冻结，第二笔已扣冻结；来源组正好反过来。
        data = _summary(
            Packages=[_cycle(60, 3, 57, '6.99999999', PackageCode='a'),
                      _cycle(90, 5, 80, 5, PackageCode='b')],
            CreditGroups=[_cycle(60, 3, '50.00000001', '6.99999999', Kind='addon'),
                          _cycle(90, 5, 85, 5, Kind='model_exclusive')],
            TotalCredits='130.00000001',
        )
        expected = {'general': 50.00000001, 'model_exclusive': 80, 'addon': 50.00000001, 'frozen': 11.99999999}
        response = _response(data)
        self.assertEqual(spendbalance.summary_breakdown(response, uid='u'), expected)
        self.assertEqual(spendbalance.read_balance(response, uid='u'), expected['general'])

    def test_exclusive_only_is_a_confirmed_zero_for_general_use(self):
        data = _summary(CreditGroups=[_cycle(160, '50.18999999', '109.81000001', Kind='model_exclusive')])
        self.assertEqual(spendbalance.read_balance(_response(data), uid='u'), 0)
        self.assertEqual(spendbalance.summary_breakdown(_response(data), uid='u'),
                         {'general': 0, 'model_exclusive': 109.81000001, 'frozen': 0})

    def test_old_references_do_not_fabricate_new_source_fields(self):
        for groups in ([], [{'PackageCode': 'primary'}, {'PackageCode': 'bonus'}],
                       [{'GroupName': 'all', 'Credits': '109.81000001'}]):
            self.assertEqual(spendbalance.summary_breakdown(_response(_summary(CreditGroups=groups)), uid='u'),
                             {'general': 109.81000001, 'frozen': 0})

    def test_unverifiable_or_mixed_groups_never_fall_back_to_packages(self):
        groups = _summary()['CreditGroups']
        for invalid in (
            groups[:-2], groups + [groups[-1]], groups + [{'GroupName': 'legacy'}],
            [{'PackageCode': 'primary'}, *groups], groups + [None],
            [_cycle(160, '50.18999999', '109.81000001', Kind='other')],
            # 余量相同但用量与总量不符。
            [_cycle(170, '60.18999999', '109.81000001', Kind='plan_base')],
            # 余量相同但冻结与用量不符。
            [_cycle(160, '49.18999999', '109.81000001', 1, Kind='plan_base')],
        ):
            with self.subTest(groups=invalid):
                self.assert_rejected(_summary(CreditGroups=invalid), 'group_mismatch')

    def test_group_shape_ownership_and_precision(self):
        for fields in (
            {'Kind': ''}, {'Kind': 'PLAN_BASE'}, {'Kind': []}, {'Kind': 'benefit'}, {'Name': 3},
            {'Name': '   '}, {'Name': 'a\x7fb'}, {'Success': False}, {'Status': False},
            {'TotalCount': True}, {'TotalCount': '1'}, {'TotalCount': 2**63}, {'CapacityUnit': 'point'},
            {'OriginUnit': 'points'}, {'HasMore': False}, {'TotalCredits': 10}, {'PackageCode': 'bonus'},
            {'CycleFrozenCapacity': True}, {'CycleUsedCapacity': -0.0}, {'CycleTotalCapacity': '1e1'},
            {'CycleRemainCapacity': '9.999999999'}, {'CycleRemainCapacity': '9.99999999'},
            {'CycleRemainCapacity': '9.99999999', 'CycleFrozenCapacity': '0.00000001'},
        ):
            data = _summary()
            data['CreditGroups'][0].update(fields)
            with self.subTest(fields=fields):
                self.assert_rejected(data, 'group_mismatch')
        for key in ('Kind', 'CapacityUnit', 'CycleTotalCapacity', 'CycleUsedCapacity', 'CycleRemainCapacity'):
            data = _summary()
            del data['CreditGroups'][0][key]
            self.assert_rejected(data, 'group_mismatch')
        for fields in ({'UID': 'another'}, {'TenantId': 'other'}, {'EnterpriseId': 'x'}):
            data = _summary()
            data['CreditGroups'][0].update(fields)
            self.assert_rejected(data, 'identity')

    def test_group_may_omit_only_optional_information(self):
        group = _cycle(160, '50.18999999', '109.81000001', Kind='benefit', Uid='u')
        del group['CycleFrozenCapacity']
        self.assertEqual(spendbalance.read_balance(_response(_summary(CreditGroups=[group])), uid='u'), 109.81000001)
        self.assert_rejected(_summary(CreditGroups=[group | {'kind': 'benefit'}]), 'schema')

    def test_field_names_and_units_are_ascii_but_labels_allow_unicode(self):
        for key in ('Kind', 'ſtatus', 'İsPaidUser'):
            data = _summary()
            group = data['CreditGroups'][0]
            del group['Kind']
            group[key] = 'plan_base'
            self.assert_rejected(data, 'schema')
        for field in ('OriginUnit', 'CapacityUnit'):
            data = _summary()
            data['CreditGroups'][0][field] = 'credİts'
            self.assert_rejected(data, 'group_mismatch')
        data = _summary(SubscriptionPackageName='会员标准版')
        data['CreditGroups'][0]['Name'] = '✨ 基础积分'
        self.assertEqual(spendbalance.read_balance(_response(data), uid='u'), 109.81000001)

    def test_personal_summary_requires_a_valid_user_before_reading_amounts(self):
        for uid in ('', ' ', ' u', 'u ', None, False, 1):
            for parse in (spendbalance.read_balance, spendbalance.summary_breakdown):
                with self.assertRaises(ValueError) as result:
                    parse(_response(_summary()), uid=uid)
                self.assertEqual(spendbalance.failure_reason(result.exception), 'identity')

    def test_diagnostics_use_stable_categories_only(self):
        self.assert_rejected(_summary(HasMore=True), 'incomplete')
        self.assert_rejected(_summary(TotalCredits='109.81000002'), 'amount')
        self.assert_rejected(_summary(UserId='other'), 'identity')
        self.assert_rejected(_summary(UserId=None), 'identity')
        self.assert_rejected(_summary(Packages=[_cycle(10, 0, 10, PackageCode='point', CapacityUnit='points')]),
                             'incomplete')
        for code in (None, '0', False, 0.0):
            with self.assertRaises(ValueError) as result:
                spendbalance.summary_breakdown(httpx.Response(200, json={'code': code, 'data': _summary()}), uid='u')
            self.assertEqual(spendbalance.failure_reason(result.exception), 'schema')
        self.assertEqual(spendbalance.failure_reason(ValueError('secret group_mismatch')), 'unverified')
        self.assertEqual(spendbalance.failure_reason(json.JSONDecodeError('error', 'secret', 0)), 'schema')
        for body in (b'not json', b'{"msg":"\xff"}', b'[' * 5000 + b']' * 5000):
            with self.assertRaises(ValueError) as result:
                spendbalance.summary_breakdown(httpx.Response(200, content=body), uid='u')
            self.assertEqual(spendbalance.failure_reason(result.exception), 'schema')
        for response in (
            httpx.Response(200, json={'code': 0, 'data': _summary()}, headers={'Age': '60'}),
            httpx.Response(500, json={'code': 0, 'data': _summary()}),
            httpx.Response(200, json={'code': 1, 'data': _summary()}),
        ):
            with self.assertRaises(ValueError) as result:
                spendbalance.summary_breakdown(response, uid='u')
            self.assertEqual(spendbalance.failure_reason(result.exception), 'unverified')

    @mock.patch('server.services.spendbalance.time.time', lambda: 1_800_000_000)
    def test_personal_earliest_expiry_is_only_published_after_full_verification(self):
        data = _summary()
        verification = {}
        spendbalance.read_balance(_response(data), uid='u', verification=verification)
        self.assertEqual(verification, {})
        data['Packages'][0].update(CycleEndTime=2100000000, DeductionEndTime='2030-01-01 08:00:00')
        data['Packages'][1].update(ExpiredTime=1893455999999)
        response = _response(data)
        spendbalance.read_balance(response, uid='u', verification=verification)
        self.assertEqual(verification, {'valid_until': 1893455999})
        self.assertNotIn('valid_until', spendbalance.summary_breakdown(response, uid='u'))
        data['CreditGroups'][0]['CycleRemainCapacity'] = 9
        verification = {}
        with self.assertRaises(ValueError):
            spendbalance.read_balance(_response(data), uid='u', verification=verification)
        self.assertEqual(verification, {})


class VerifiedEnterpriseContractTests(unittest.TestCase):
    @staticmethod
    def read(data=None, outer=None, verification=None):
        quota = {'limitNum': 200, 'credit': 45, **(data or {})}
        response = httpx.Response(200, json={'code': 0, 'data': quota, **(outer or {})})
        return spendbalance.read_balance(response, uid='sample', enterprise=True, enterprise_id='team',
                                         verification=verification)

    def assert_rejected(self, reason, data=None, outer=None):
        verification = {}
        with self.assertRaises(ValueError) as result:
            self.read(data, outer, verification)
        self.assertEqual(spendbalance.failure_reason(result.exception), reason)
        self.assertNotIn('valid_until', verification)

    def test_legacy_and_echoed_enterprise_bills_use_only_the_current_assigned_quota(self):
        self.assertEqual(self.read(), 155)
        self.assertEqual(self.read({'cycleEndTime': '', 'credit': 149.999999}), 50.000001)
        self.assertEqual(self.read({'credit': 150}), 50)
        self.assertEqual(self.read({'credit': 200}), 0)
        owner = {'uid': 'sample', 'UserId': 'sample', 'enterpriseId': 'team', 'tenant_id': 'team'}
        self.assertEqual(self.read({**owner, 'success': True, 'ok': True, 'requestId': 'synthetic'}, owner), 155)
        self.assertEqual(spendbalance.read_balance(_response({'limitNum': 1, 'credit': 0}), enterprise=True), 1)
        with self.assertRaises(ValueError) as result:
            spendbalance.read_balance(_response({'limitNum': 1, 'credit': 0, **owner}), enterprise=True)
        self.assertEqual(spendbalance.failure_reason(result.exception), 'identity')

    def test_enterprise_identity_and_success_are_checked_in_both_layers(self):
        for layer in ('data', 'outer'):
            for field in ('uid', 'userId', 'user_id', 'enterpriseId', 'enterprise_id', 'tenantId', 'tenant_id'):
                for value in ('other', None, '', False):
                    with self.subTest(layer=layer, field=field, value=value):
                        self.assert_rejected('identity', **{layer: {field: value}})
            for values in ({'success': False}, {'ok': 1}, {'error': {}}, {'code': 7}):
                with self.subTest(layer=layer, values=values):
                    self.assert_rejected('unverified', **{layer: values})
        self.assert_rejected('identity', {'uid': 'sample', 'userId': 'another'})
        self.assert_rejected('identity', {'tenantId': 'team'}, {'enterpriseId': 'another'})

    def test_enterprise_duplicate_amounts_or_ambiguous_sources_do_not_authorize(self):
        for layer in ('data', 'outer'):
            for values in ({'used_num': 45}, {'limit_num': 200}, {'Response': {}}, {'Accounts': []}, {'Packages': []}):
                with self.subTest(layer=layer, values=values):
                    self.assert_rejected('amount', **{layer: values})
        for values in ({'credit': 45}, {'limitNum': 200}):
            self.assert_rejected('amount', outer=values)
        for values in ({'credit': 201}, {'credit': 149.99999999}, {'limitNum': -1}, {'credit': '1'}, {'data': {}}):
            self.assert_rejected('amount', values)
        for raw in ('-0', '-0.0'):
            response = httpx.Response(200, text='{"code":0,"data":{"limitNum":200,"credit":' + raw + '}}')
            with self.assertRaises(ValueError) as result:
                spendbalance.read_balance(response, enterprise=True)
            self.assertEqual(spendbalance.failure_reason(result.exception), 'amount')

    @mock.patch('server.services.spendbalance.time.time', lambda: 1_800_000_000)
    def test_enterprise_expiry_accepts_fractional_seconds_and_uses_the_earliest_deadline(self):
        for value in ('2030-01-01 08:00:00', '2030-01-01T08:00:00.000', '2030-01-01 08:00:00.999999'):
            verification = {}
            self.assertEqual(self.read({'cycleEndTime': '2035-01-01T12:00:00.000'},
                                       {'cycleEndTime': value}, verification), 155)
            self.assertEqual(verification, {'valid_until': 1893456000})
        for layer in ('data', 'outer'):
            for value in ('2020-01-01 12:00:00', '2035-02-30 12:00:00', '2035-01-01T12:00:00.0000001',
                          '2035-01-01T12:00:00Z', None, 2192909064):
                with self.subTest(layer=layer, value=value):
                    self.assert_rejected('incomplete', **{layer: {'cycleEndTime': value}})
        self.assert_rejected('amount', {'cycleEndTime': '2035-01-01T12:00:00.000', 'credit': 201})
