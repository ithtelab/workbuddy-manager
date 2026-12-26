"""#529 离线验收图片预算设置。先在 web 执行 npm run build:export。

安装 Python 的 playwright 和 Chromium 后运行 python dev/verify_image_budget_ui.py。
页面使用真实静态产物。所有请求均由本地夹具处理，不连接在线服务或写入用户设置。
指定 WB_SHOTS 目录可保留各语言和屏幕宽度的截图。
"""
from __future__ import annotations

import json
import mimetypes
import os
from pathlib import Path
from urllib.parse import unquote, urlsplit

WEB = Path(__file__).resolve().parents[1] / 'web'
OUT = (WEB / 'out').resolve()
ENDPOINT = '/api/settings/image-budget'


def main() -> None:
    from playwright.sync_api import expect, sync_playwright

    if not (OUT / 'settings/system/index.html').exists():
        raise SystemExit('请先在 web 下运行 npm run build:export')
    shots = Path(os.environ['WB_SHOTS']) if os.environ.get('WB_SHOTS') else None
    if shots:
        shots.mkdir(exist_ok=True, parents=True)

    config = {
        'mode': 'off', 'available': True, 'trigger_count': 20,
        'trigger_total_bytes': 8388608, 'trigger_single_bytes': 2097152,
        'keep_current': 20, 'keep_history': 10, 'max_history': 40,
    }
    fixtures = {
        '/api/me': {'username': 'test-user', 'role': 'admin'},
        '/api/settings/upstream': {'available': True},
        '/api/settings/model-map': {},
        '/api/users': [],
        '/api/settings/gateway-cors': {
            'enabled': False, 'origins': [], 'max_age': 600, 'max_origins': 64,
            'prefixes': ['/v1', '/v2'], 'admin_origins': [],
        },
        '/api/system/check-update': {'manager': {'has_update': False}, 'upstream': {}},
        '/api/system/update-status': {'running': False, 'logs': []},
        '/api/system/versions': {'manager': 'test', 'upstream_connected': False, 'upstream_accounts': 0},
    }
    failures = set()
    calls = []
    errors = []

    def serve(route):
        url = urlsplit(route.request.url)
        path = unquote(url.path)
        if url.hostname != 'manager.test':
            return route.abort()
        if path == ENDPOINT:
            method = route.request.method
            calls.append(method)
            if method in failures:
                failures.remove(method)
                return route.fulfill(status=503, json={'detail': 'temporary failure'})
            if method == 'PUT':
                data = route.request.post_data_json
                assert set(data) == {'mode'} and data['mode'] in ('auto', 'on', 'off')
                config.update(data)
            return route.fulfill(json=config)
        if path in fixtures:
            return route.fulfill(json=fixtures[path])
        if path.startswith('/api/'):
            return route.fulfill(status=503, json={'detail': 'offline test'})
        file = (OUT / path.lstrip('/')).resolve()
        if file.is_dir():
            file = file / 'index.html'
        if not file.is_relative_to(OUT) or not file.is_file():
            return route.fulfill(status=404)
        mime = {'.js': 'application/javascript', '.css': 'text/css',
                '.html': 'text/html; charset=utf-8'}.get(file.suffix)
        route.fulfill(path=file, content_type=mime or mimetypes.guess_type(file.name)[0])

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=pw.chromium.executable_path)
        page = browser.new_page(viewport={'width': 1365, 'height': 980}, locale='zh-CN')
        page.route('**/*', serve)
        page.on('pageerror', lambda exc: errors.append(str(exc)))
        page.add_init_script("localStorage.setItem('workbuddy-manager:dock-tip-dismissed', 'true')")
        panel = page.locator('section[aria-labelledby="image-budget-title"]')
        selector = page.locator('#image-budget-mode')
        save = panel.get_by_role('button', name='保存图片预算')

        def visit():
            page.goto('http://manager.test/settings/system/')

        def select(label):
            selector.click()
            page.get_by_role('option', name=label, exact=True).click()
            expect(selector).to_contain_text(label)
            expect(page.locator('[data-slot=select-content]')).to_have_count(0)

        visit()
        expect(selector).to_contain_text('关闭')
        expect(save).to_be_disabled()
        select('自动')
        failures.add('PUT')
        save.click()
        expect(save).to_be_enabled()
        assert config['mode'] == 'off'
        save.click()
        expect(save).to_be_disabled()
        assert calls.count('PUT') == 2 and config['mode'] == 'auto'
        visit()
        expect(selector).to_contain_text('自动')
        select('始终应用')
        save.click()
        expect(save).to_be_disabled()
        assert config['mode'] == 'on'

        # 删除可选依赖后，已保存的模式仍可显式关闭。
        config['available'] = False
        visit()
        expect(selector).to_contain_text('始终应用')
        expect(panel).to_contain_text('Pillow')
        select('关闭')
        save.click()
        expect(selector).to_be_disabled()
        assert config['mode'] == 'off'
        config['available'] = True
        failures.add('GET')
        visit()
        error = page.locator('[role=status]').filter(has_text='无法读取图片预算配置')
        error.get_by_role('button').click()
        expect(selector).to_contain_text('关闭')

        for locale in ('zh-CN', 'zh-TW', 'en', 'ja', 'ko'):
            strings = json.loads((WEB / 'lib/i18n/locales' / f'{locale}.json').read_text(
                encoding='utf8'))['imageBudget']
            for width in (320, 390, 1280):
                page.set_viewport_size({'width': width, 'height': 900})
                config['available'] = width != 320
                page.evaluate("lng => localStorage.setItem('workbuddy-manager:locale', lng)", locale)
                page.evaluate("theme => localStorage.setItem('theme', theme)", 'dark' if width == 320 else 'light')
                visit()
                expect(panel).to_contain_text(strings['title'])
                expect(selector).to_contain_text(strings['off'])
                if config['available']:
                    for mode in ('on', 'auto'):
                        select(strings[mode])
                        assert selector.locator('[data-slot=select-value]').evaluate(
                            'el => el.scrollWidth <= el.clientWidth + 1'), (locale, width, mode)
                else:
                    expect(selector).to_be_disabled()
                    panel.locator('summary').click()
                panel.scroll_into_view_if_needed()
                page.evaluate('() => window.scrollTo(0, document.documentElement.scrollHeight)')
                text = panel.inner_text()
                assert 'imageBudget.' not in text and '{' not in text
                assert all(value in text for value in ('20', '8 MiB', '2 MiB', '40'))
                assert panel.evaluate("""el => el.getBoundingClientRect().left >= 0 &&
                    el.getBoundingClientRect().right <= innerWidth + 1 && el.scrollWidth <= el.clientWidth + 1
                """), (width, locale)
                if shots:
                    panel.screenshot(path=shots / f'budget-{locale}-{width}.png')
            print(f'{locale} OK')

        previous = len(calls)
        fixtures['/api/me']['role'] = 'viewer'
        page.evaluate('() => sessionStorage.clear()')
        visit()
        expect(page.locator('[data-slot="tabs-content"][data-state="active"]')).to_be_visible()
        expect(panel).to_have_count(0)
        assert len(calls) == previous, '只读用户不应调用管理员接口'
        assert not errors, errors
        browser.close()
        print('image budget UI OK')


if __name__ == '__main__':
    main()
