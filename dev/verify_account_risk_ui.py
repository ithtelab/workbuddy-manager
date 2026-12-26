"""Offline account-risk browser regression. Run after npm run build:export in web.

Requires Python Playwright and Chromium. Uses web/out by default. WB_BASE can
point at a local static server. All panel APIs are mocked in either mode.
WB_SHOTS and WB_CHROMIUM override the screenshot directory and browser.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
from urllib.parse import parse_qs, unquote, urlsplit

from playwright.sync_api import expect, sync_playwright


WEB = Path(__file__).resolve().parents[1] / 'web'
OUT = (WEB / 'out').resolve()
RISK = '/api/account-risk'


def main() -> None:
    local_server = os.environ.get('WB_BASE', '').rstrip('/')
    base = local_server or 'http://risk.test'
    origin = urlsplit(base)
    if local_server:
        if origin.scheme not in ('http', 'https') or origin.hostname not in ('localhost', '127.0.0.1', '::1'):
            raise SystemExit('WB_BASE must point to a local static server.')
    elif not (OUT / 'settings/upstream/index.html').is_file():
        raise SystemExit('Run npm run build:export in web first.')
    shots = Path(os.environ.get('WB_SHOTS', str(Path(tempfile.gettempdir()) / 'wb-risk-ui')))
    shots.mkdir(parents=True, exist_ok=True)

    now = int(time.time())
    common = dict(realm='cn', expires_at=now + 86400 * 30, remain_seconds=86400 * 30,
                  is_expired=False, in_pool=True, disabled=False, success_count=2, credits=100)
    review = dict(until=now + 300, last_failure_at=now, failures=3, needs_review=True, paused=True)
    accounts = [
        dict(common, uid='good', nickname='正常账号', file='workbuddy-good.json', healthy=True),
        dict(common, uid='paused', nickname='保护暂停账号', file='workbuddy-paused.json',
             healthy=False, manual_disabled=False, refresh_risk=review),
        dict(common, uid='soft', nickname='11140软冷却账号', file='workbuddy-soft.json',
             healthy=False, cooling=True),
        dict(common, uid='manual', nickname='人工停用账号', file='workbuddy-manual.json',
             healthy=False, manual_disabled=True, manual_reason='account-risk: operator text'),
        dict(common, uid='auto', nickname='自动到期账号', file='workbuddy-auto.json', healthy=False,
             refresh_risk=dict(until=now + 300, last_failure_at=now, failures=1, needs_review=False, paused=True)),
    ]
    user = dict(username='regression', role='admin')
    zero = dict(income=0, expense=0, net=0)
    fixtures = {
        '/api/me': user,
        '/api/upstreams': dict(items=[dict(id=1, name='测试分组', auth_dir='/auths', enabled=True, is_default=True)]),
        '/api/accounts': dict(total=len(accounts), accounts=accounts, manageable=True),
        '/api/upstream/status': dict(connected=True, accounts=accounts, total=len(accounts), healthy=1, disabled=1),
        '/api/accounts/refresh-credits': dict(total=len(accounts), succeeded=len(accounts), failed=[],
                                              credits={a['uid']: 100 for a in accounts}, meta={}),
        '/api/accounts/admin-api-status': dict(enabled=True),
        '/api/accounts/order': dict(order=[]),
        '/api/stats/daily': [],
        '/api/stats/credits': dict(today=zero, week=zero, total=zero, daily=[]),
        '/api/settings/upstream': {
            'available': True, 'listen': ':7863', 'api_key_masked': 'wbk_****', 'auth_dir': '/auths',
            'schedule': {}, 'pool': {}, 'cooldown': {}, 'features': {}, 'session_sticky': {},
            'prompt': {}, 'server': {}, 'upstream': {}, 'global': {}, 'admin': {},
        },
        '/api/system/check-update': dict(has_any=False, manager=dict(has_update=False), upstream={}),
        '/api/system/changelog': dict(current='', entries=[]),
        '/api/users': [],
    }
    warning = dict(id='paused-event', uid='paused', nickname='保护暂停账号', note='主力测试号', group='测试分组',
                   realm='cn', operation='token_refresh', http_status=429, ts=now, historical=False,
                   detail='token refresh throttled (http 429)', detail_cn='令牌刷新限流（HTTP 429）',
                   acknowledged=False, paused=True, action_error='', pause_until=now + 300, needs_review=True, failures=3)
    travel = dict(warning, id='travel-event', uid='good', nickname='正常账号', note='旅行测试号',
                  operation='travel', http_status=500, ts=now - 60, detail='claim record=1: grant credits failed',
                  detail_cn='领奖失败：record=1: grant credits failed', paused=False, pause_until=0,
                  needs_review=False, failures=0)
    history = dict(travel, id='history-event', historical=True, ts=now - 86400)
    events = {event['id']: event for event in [warning, travel, history]}
    unknown = False
    queries = []
    writes = []
    errors = []

    def serve(route):
        request = route.request
        url = urlsplit(request.url)
        if (url.scheme, url.netloc) != (origin.scheme, origin.netloc):
            return route.abort()
        path = unquote(url.path)
        if origin.path and path.startswith(origin.path + '/'):
            path = path[len(origin.path):]
        if path == RISK:
            params = parse_qs(url.query)
            assert request.method == 'GET' and params.get('realm') == ['cn']
            assert params.get('all_groups') == ['true']
            queries.append(params)
            include_ack = params.get('include_acknowledged') == ['true']
            # Confirmation and resumption are independent. Active pauses remain visible.
            items = [dict(e, paused=None if unknown else e['paused']) for e in events.values()
                     if include_ack or not e['acknowledged'] or e['paused']]
            return route.fulfill(json=dict(items=items, total=len(items), failed_groups=['测试分组'] if unknown else []))
        if path.startswith(RISK + '/'):
            assert request.method == 'POST' and user['role'] == 'admin'
            ident, action = path[len(RISK) + 1:].split('/')
            writes.append((ident, action))
            if action == 'acknowledge':
                events[ident]['acknowledged'] = True
            else:
                assert action == 'resume' and ident == warning['id'] and not unknown
                warning.update(paused=False, needs_review=False, pause_until=0)
                review.update(until=0, needs_review=False, paused=False)
                accounts[1]['healthy'] = True
            return route.fulfill(json={'ok': True})
        if path.startswith('/api/'):
            return route.fulfill(json=fixtures.get(path, {}))
        if local_server and request.method == 'GET':
            return route.continue_()
        asset = (OUT / path.lstrip('/')).resolve()
        if asset.is_dir():
            asset = (asset / 'index.html').resolve()
        if not asset.is_relative_to(OUT) or not asset.is_file():
            return route.fulfill(status=404)
        return route.fulfill(path=asset)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get('WB_CHROMIUM'))
        page = browser.new_page(viewport={'width': 1440, 'height': 1000}, locale='zh-CN',
                                reduced_motion='reduce', service_workers='block')
        page.set_default_timeout(8000)
        page.clock.install()
        page.add_init_script("""if (!localStorage.getItem('workbuddy-manager:locale'))
                                    localStorage.setItem('workbuddy-manager:locale', 'zh-CN');
                                localStorage.setItem('theme', 'dark');
                                localStorage.setItem('workbuddy-manager:dock-tip-dismissed', 'true');""")
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.route('**/*', serve)
        panel = page.get_by_role('region', name='账号保护预警')
        toggle = page.locator('[data-slot="risk-review-toggle"]')
        ack = panel.get_by_role('button', name='确认当前预警', exact=True)
        resume = panel.get_by_role('button', name='已复核，解除保护暂停', exact=True)
        archived = panel.get_by_role('checkbox', name='查看已确认的历史预警')

        def visit(path):
            before = len(queries)
            page.goto(base + path, wait_until='networkidle')
            expect(panel).to_have_count(0)
            assert len(queries) == before, 'Do not fetch warnings before opening the review panel'

        def open_review():
            visit('/settings/upstream/')
            expect(toggle).to_have_attribute('aria-expanded', 'false')
            toggle.click()
            expect(toggle).to_have_attribute('aria-expanded', 'true')
            expect(panel).to_be_visible()

        def check_accounts(paused):
            visit('/accounts/')
            expected = {
                '正常账号': '在线', '保护暂停账号': '暂停·需人工复核' if paused else '在线',
                '11140软冷却账号': '冷却中', '人工停用账号': '已停用', '自动到期账号': '刷新限流暂停',
            }
            for nickname, status in expected.items():
                expect(page.locator('tbody tr').filter(has_text=nickname)).to_contain_text(status)

        def check_layout(region, width, name):
            page.set_viewport_size({'width': width, 'height': 900})
            region.evaluate("el => el.scrollIntoView({block: 'center'})")
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), name
            assert region.evaluate('''el => [el, ...el.querySelectorAll('button, ul, li')].every(
                node => node.scrollWidth <= node.clientWidth + 1)'''), name
            page.screenshot(path=shots / f'risk-settings-{name}.png')

        visit('/dashboard/')
        check_accounts(True)
        page.screenshot(path=shots / 'risk-accounts.png')
        user['role'] = 'viewer'
        open_review()
        expect(panel).to_contain_text('暂停·需人工复核')
        expect(resume).to_have_count(0)
        expect(ack).to_have_count(0)

        user['role'] = 'admin'
        unknown = True
        open_review()
        expect(panel).to_contain_text('暂停状态待确认')
        expect(panel).to_contain_text('暂时无法确认')
        expect(resume).to_have_count(0)
        expect(ack).to_be_disabled()
        unknown = False
        panel.get_by_role('button', name='重试', exact=True).click()
        expect(ack).to_be_enabled()
        assert writes == []
        for detail in ('暂停·需人工复核', '主力测试号', '旅行测试号', '猫猫旅行', '领奖失败',
                       '历史记录（未据此自动暂停）', '429 本身不能证明账号被封'):
            expect(panel).to_contain_text(detail)
        for width in (1440, 390, 320):
            check_layout(panel, width, width)
            resume.click(trial=True)
        for locale in ('zh-TW', 'en', 'ja', 'ko'):
            words = json.loads((WEB / f'lib/i18n/locales/{locale}.json').read_text(encoding='utf-8'))['risk']
            page.evaluate("lang => localStorage.setItem('workbuddy-manager:locale', lang)", locale)
            visit('/settings/upstream/')
            toggle.click()
            translated = page.get_by_role('region', name=words['title'])
            expect(translated).to_contain_text(words['review'])
            check_layout(translated, 320, f'{locale}-320')
            for key in ('acknowledge', 'resume'):
                translated.get_by_role('button', name=words[key], exact=True).click(trial=True)
        page.evaluate("localStorage.setItem('workbuddy-manager:locale', 'zh-CN')")
        open_review()
        ack.click()
        expect(ack).to_have_count(0)
        assert sorted(writes) == sorted((ident, 'acknowledge') for ident in events)
        expect(panel).to_contain_text('暂停·需人工复核')
        expect(panel).not_to_contain_text('历史记录（未据此自动暂停）')
        archived.check()
        expect(panel).to_contain_text('历史记录（未据此自动暂停）')
        with page.expect_response(lambda response: urlsplit(response.url).path.endswith(RISK)):
            page.clock.fast_forward(31_000)
        expect(panel).to_have_attribute('aria-busy', 'false')
        toggle.click()
        expect(panel).to_have_count(0)
        closed_count = len(queries)
        page.clock.fast_forward(31_000)
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        assert len(queries) == closed_count, 'Review heartbeat must stop on close'
        page.set_viewport_size({'width': 1440, 'height': 1000})
        check_accounts(True)

        open_review()
        expect(panel).to_contain_text('暂停·需人工复核')
        expect(ack).to_have_count(0)
        resume.click()
        expect(panel).to_contain_text('当前没有需要处理的预警')
        expect(resume).to_have_count(0)
        assert writes[-1] == ('paused-event', 'resume') and len(writes) == len(events) + 1
        archived.check()
        expect(panel).to_contain_text('历史记录（未据此自动暂停）')
        expect(panel).to_contain_text('主力测试号')
        expect(resume).to_have_count(0)
        check_accounts(False)
        events.clear()
        open_review()
        expect(panel).to_contain_text('当前没有需要处理的预警')
        archived.check()
        expect(panel).to_contain_text('暂无预警记录')
        assert not errors, errors
        browser.close()
    print('PASS account-risk review, acknowledgements, history, role restrictions and responsive layout')


if __name__ == '__main__':
    main()
