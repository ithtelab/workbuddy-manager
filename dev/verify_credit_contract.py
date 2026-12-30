"""离线复核面板与打包网关的个人账单解析、余额交接和保底决策。

安装 server/requirements.txt 并缓存上游 Go 依赖后运行
python -I -B dev/verify_credit_contract.py /path/to/workbuddy2api
"""
from __future__ import annotations

import argparse
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import httpx

DEV = Path(__file__).resolve().parent
sys.path.insert(0, str(DEV.parent))
from server.services import spendbalance  # noqa: E402

CN = 'www.codebuddy.cn'
GLOBAL = 'www.workbuddy.ai'


def _cycle(total, used, remain, frozen=0, **fields):
    return dict(CapacityUnit='credits', CycleTotalCapacity=total, CycleUsedCapacity=used,
                CycleRemainCapacity=remain, CycleFrozenCapacity=frozen, **fields)


def _cases():
    # 合成国内五组、国际四组账单。保留 JSON 数字和十进制字符串两种金额格式。
    meta = dict(SubscriptionPackageCode='', SubscriptionPackageName='示例订阅',
                IsPaidUser=False, IsProtectedPriceUser=False)
    empty = [_cycle(0, 0, 0, Kind=k, TotalCount=0) for k in ('plan_bonus', 'addon')]
    groups = [
        _cycle(15, 0, 15, Kind='plan_base', Name='基础', TotalCount=1), *empty,
        _cycle(40, 4.99999999, 35.00000001, Kind='benefit', Name='活动', TotalCount=7),
        _cycle(0, 0, 0, Kind='model_exclusive', TotalCount=0),
    ]
    cn = dict(meta, Packages=[
        _cycle('40', '4.99999999', '35.00000001', PackageCode='reward', TotalCount=7),
        _cycle(15, 0, 15, PackageCode='base', TotalCount=1),
    ], CreditGroups=groups, TotalCredits='50.00000001')
    intl = dict(meta, ProTrialStatus=1, TotalCredits=71.25,
                Packages=[_cycle('72', '0.75', '71.25', PackageCode='trial', TotalCount=1)],
                CreditGroups=[_cycle(72, 0.75, 71.25, Kind='plan_base', Name='Trial', TotalCount=1),
                              *empty, _cycle(0, 0, 0, Kind='benefit', TotalCount=0)])
    yield 'domestic', CN, cn, dict(general=50.00000001, frozen=0, plan_base=15, benefit=35.00000001,
                                   plan_bonus=0, addon=0, model_exclusive=0)
    yield 'international', GLOBAL, intl, dict(general=71.25, frozen=0, plan_base=71.25,
                                              plan_bonus=0, addon=0, benefit=0)

    # 套餐余量含冻结或已扣冻结，来源组反过来。扣除专属后恰好等于 50，不可放行。
    for label, remain, exclusive in [('gross', 80, 25), ('net', 75, 30)]:
        data = dict(Packages=[_cycle(90, 10, remain, 5, PackageCode='bundle')],
                    CreditGroups=[_cycle(50, 0, 50, Kind='addon'),
                                  _cycle(40, 10, exclusive, 5, Kind='model_exclusive')])
        yield label, CN, data, dict(general=50, frozen=5, addon=50, model_exclusive=25)
    yield 'only_exclusive', CN, dict(cn, CreditGroups=[
        _cycle(55, 4.99999999, 50.00000001, Kind='model_exclusive'),
    ]), dict(general=0, frozen=0, model_exclusive=50.00000001)
    refs = [dict(PackageCode='base'), dict(PackageCode='reward')]
    yield 'legacy', CN, dict(cn, CreditGroups=refs), dict(general=50.00000001, frozen=0)

    # 负例均保留足额套餐。若任何一端忽略冲突直接累加套餐，检查必须失败。
    yield 'unknown', CN, dict(cn, CreditGroups=[*groups[:-1], dict(groups[-1], Kind='future')]), 'group_mismatch'
    yield 'duplicate', CN, dict(cn, CreditGroups=[*groups, groups[-1]]), 'group_mismatch'
    yield 'mixed', CN, dict(cn, CreditGroups=[*refs, *groups]), 'group_mismatch'
    conflict = _cycle(56, 5.99999999, 50.00000001, Kind='addon')
    yield 'conflict', CN, dict(cn, CreditGroups=[conflict]), 'group_mismatch'
    yield 'wrong_uid', CN, dict(cn, CreditGroups=[dict(groups[0], UID='other'), *groups[1:]]), 'identity'
    yield 'missing_page', CN, dict(cn, PageNumber=1, PageSize=2, TotalCount=3, HasMore=True), 'incomplete'
    yield 'total', CN, dict(cn, TotalCredits='50.00000002'), 'amount'
    yield 'trial_type', GLOBAL, dict(intl, ProTrialStatus=True), 'schema'


def _check_panel(name: str, body: str, expected: dict | str) -> None:
    response = httpx.Response(200, content=body.encode())
    for parse in (spendbalance.read_balance, spendbalance.summary_breakdown):
        want = expected
        if isinstance(expected, dict) and parse is spendbalance.read_balance:
            want = expected['general']
        try:
            got = parse(response, uid='sample')
        except ValueError as exc:
            got = spendbalance.failure_reason(exc)
        if got != want:
            raise AssertionError(f'{name} {parse.__name__}: {got!r} != {want!r}')


def _publish_samples(directory: Path) -> None:
    """由 Go 在装载旧余额后调用，经过真实的 Python 发布流程，不读写用户目录。"""
    from server.services import poolbalance

    for uid, total, days in [('early', '4061.12345678', 1), ('later', '3284', 4), ('changed', '500', 1)]:
        observation = poolbalance.Observation(time.time_ns())
        observation.amounts(Decimal(total), [(int(time.time()) + days * 86400, Decimal('50.12345678'))])
        poolbalance.publish(observation, directory, f'workbuddy-{uid}.json',
                            lambda a: a['uid'] == uid and a['access_token'] == f'synthetic-{uid}')
    if len(list(directory.glob('.wb-balance-*.snapshot'))) != 3:
        raise AssertionError('未生成三个临时查账回执')


def verify(source: Path) -> None:
    cases = []
    for name, domain, data, expected in _cases():
        body = json.dumps({'code': 0, 'data': data}, ensure_ascii=False, allow_nan=False)
        _check_panel(name, body, expected)
        case = dict(name=name, body=body, domain=domain)
        if isinstance(expected, dict):
            case['units'] = int(Decimal(str(expected['general'])) * 100_000_000)
        else:
            case['reason'] = expected
        cases.append(case)

    # 测试仅在编译时加入，绝不改写已核对摘要的上游源码。
    virtual = source.resolve() / 'internal/upstream/zz_manager_credit_contract_test.go'
    if not virtual.parent.is_dir() or virtual.exists():
        raise ValueError(f'无法添加虚拟测试 {virtual}')
    with tempfile.TemporaryDirectory() as directory:
        fixtures = Path(directory) / 'cases.json'
        fixtures.write_text(json.dumps(cases, ensure_ascii=False), encoding='utf-8')
        overlay = Path(directory) / 'overlay.json'
        overlay.write_text(json.dumps({'Replace': {str(virtual): str(DEV / 'credit_contract_test.go')}}),
                           encoding='utf-8')
        env = dict(os.environ, GOWORK='off', GOFLAGS='-mod=readonly', GOPROXY='off', GOTOOLCHAIN='local',
                   WB_CREDIT_CONTRACT_CASES=str(fixtures), WB_CREDIT_PYTHON=sys.executable,
                   WB_CREDIT_DRIVER=str(Path(__file__).resolve()), WB_DATA_DIR=directory,
                   WB_DB=str(Path(directory) / 'test.db'), WB_UPSTREAM_CONFIG=str(Path(directory) / 'config.json'))
        result = subprocess.run(['go', 'test', '-json', '-count=1', f'-overlay={overlay}',
                                 '-run', '^TestManagerCreditContract$', './internal/upstream'],
                                cwd=source, env=env, stdout=subprocess.PIPE, encoding='utf-8', timeout=90)
        # go test 没有匹配到任何测试也能返回成功，逐个确认子测试实际执行。
        events = [json.loads(line) for line in result.stdout.splitlines()]
        passed = {e.get('Test') for e in events if e['Action'] == 'pass'}
        expected = [c['name'] for c in cases] + ['shared_balance']
        missing = [name for name in expected if 'TestManagerCreditContract/' + name not in passed]
        if result.returncode or missing or not cases:
            details = ''.join(e.get('Output', '') for e in events)
            raise RuntimeError(f'网关积分核验回归未全部通过 {missing}\n{details}')
    print(f'面板与网关的 {len(cases)} 组个人积分账单核验一致，余额交接通过', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--publish-samples', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.publish_samples:
        _publish_samples(args.source)
    else:
        verify(args.source)
