"""额度排队浏览器验收：在 web/ 构建静态导出后，运行 python dev/verify_credit_queue_ui.py。

依赖 Python Playwright 与 Chromium。拦截所有浏览器请求，静态资源来自 web/out，
排队 API 走本进程 FastAPI 路由和模拟上游，账号文件仅位于临时目录。
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest
from urllib.parse import unquote, urlsplit

import httpx
from fastapi import FastAPI
from playwright.async_api import async_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / 'web'
OUT = WEB / 'out'
sys.path.insert(0, str(ROOT))

from server import security
from server.routers import accounts
from server.services import creditqueue, wb2api
from server.tests.test_credit_queue import CreditQueueTest


class BrowserTest(CreditQueueTest):
    async def test_tasks_queue(self):
        self.save(enabled=False)
        self.account('a', 100)
        self.account('b', 500)
        other = self.group(2)
        other.update(base_url=self.default['base_url'], name='Test-group-' + 'B' * 50)
        app = FastAPI()
        app.include_router(accounts.router)
        user = {'role': 'admin', 'username': 'test'}
        app.dependency_overrides[security.current_user] = lambda: user
        mocks = {
            '/api/me': user,
            '/api/accounts/daily-plan': {k: {'enabled': False, 'hour': 9, 'last_run': ''}
                                        for k in ('claim', 'compensation', 'full', 'checkin')},
            '/api/accounts/refresh-plan': {'enabled': False, 'interval_days': 5, 'hour': 3},
            '/api/accounts/task-scheduler': {'conflicts': [], 'upstream': {}, 'panel': {}},
            '/api/settings/upstream': {'available': False},
            '/api/task-run': {'running': False, 'lines': [], 'available': True},
            '/api/task-logs': {'logs': [], 'total': 0},
            '/api/checkin-logs': {'items': [], 'total': 0},
            '/api/upstreams': {'items': []},
        }

        async def route_request(route):
            request = route.request
            url = urlsplit(request.url)
            if url.netloc != 'queue.test':
                return await route.abort()
            path = unquote(url.path)
            if path.startswith('/api/accounts/credit-queue'):
                response = await client.request(request.method, path, content=request.post_data_buffer,
                                                headers={'Content-Type': 'application/json'})
                return await route.fulfill(json=response.json(), status=response.status_code)
            if path.startswith('/api/'):
                return await route.fulfill(json=mocks.get(path, {}))
            asset = (OUT / path.lstrip('/')).resolve()
            if asset.is_dir():
                asset = asset / 'index.html'
            if not asset.resolve().is_relative_to(OUT) or not asset.is_file():
                return await route.fulfill(status=404)
            return await route.fulfill(path=asset)

        async with async_playwright() as playwright, httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://queue.test',
        ) as client:
            browser = await playwright.chromium.launch()
            page = await browser.new_page(viewport={'width': 1280, 'height': 960}, reduced_motion='reduce')
            page.set_default_timeout(7000)
            errors = []
            page.on('pageerror', lambda e: errors.append(str(e)))
            await page.route('**/*', route_request)
            section = page.locator('section[aria-labelledby="credit-queue-title"]')
            toggle = section.get_by_role('switch')
            slots = section.locator('#credit-queue-slots')

            async def language(code, width):
                words = json.loads((WEB / 'lib/i18n/locales' / f'{code}.json').read_text(encoding='utf-8'))
                await page.set_viewport_size({'width': width, 'height': 1000})
                await page.evaluate('(lang) => localStorage.setItem("workbuddy-manager:locale", lang)', code)
                await page.reload()
                await expect(section).to_contain_text(words['creditQueue']['title'])
                return words

            await page.goto('http://queue.test/tasks/')
            words = await language('zh-CN', 1280)
            save = section.get_by_role('button', name=words['common']['save'], exact=True)
            await expect(toggle).not_to_be_checked()
            await toggle.click()
            await slots.fill('0')
            await expect(save).to_be_disabled()
            await slots.fill('1')
            await save.click()
            dialog = page.get_by_role('alertdialog')
            await expect(dialog).to_be_visible()
            self.assertFalse(creditqueue.status()['plan']['enabled'])
            await dialog.get_by_role('button', name=words['common']['save']).click()
            run = section.get_by_role('button', name=words['tasks']['planRunNow'])
            await run.click()
            await expect(section).to_contain_text('排队停用 1', timeout=10000)
            self.assertEqual([w[:2] for w in self.writes], [('a', True)])
            await slots.fill('3')
            self.save(slots=1)
            await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            await expect(section).to_contain_text(words['creditQueue']['stale'])
            await expect(slots).to_have_value('3')
            await expect(save).to_be_disabled()
            await section.get_by_role('button', name=words['settings']['revert']).click()
            await expect(slots).to_have_value('1')

            for code, width in [('zh-CN', 1280), ('en', 360), ('zh-TW', 390), ('ja', 390), ('ko', 390)]:
                words = await language(code, width)
                await expect(section).to_contain_text(words['creditQueue']['reason']['local_pool'])
                await expect(section).not_to_contain_text('creditQueue.')
                self.assertTrue(await section.evaluate(
                    '(el) => el.scrollWidth <= el.clientWidth + 1 && el.getBoundingClientRect().right <= innerWidth'
                ), code)
                if code in ('zh-CN', 'en'):
                    await section.screenshot(path=ROOT / 'dev' / f'.verify-queue-{code}.png', animations='disabled')

            words = await language('zh-CN', 390)
            await toggle.click()
            await save.click()
            restore = words['creditQueue']['restore']
            await section.get_by_role('button', name=restore).click()
            await expect(dialog).to_be_visible()
            self.assertEqual(len(self.writes), 1)
            wb2api.set_manual_disabled.side_effect = TimeoutError()
            await dialog.get_by_role('button', name=restore).click()
            await expect(section).to_contain_text(words['creditQueue']['pendingHelp'], timeout=10000)
            self.assertEqual(len(self.writes), 1)
            wb2api.set_manual_disabled.side_effect = self.write
            await section.get_by_role('button', name=restore).click()
            await dialog.get_by_role('button', name=restore).click()
            await expect(section).not_to_contain_text(words['creditQueue']['pendingHelp'], timeout=10000)
            await expect(section.locator('li').first).to_contain_text('排队停用 0', timeout=10000)
            self.assertEqual([w[:2] for w in self.writes], [('a', True), ('a', False)])
            self.assertFalse(creditqueue.status()['plan']['enabled'])
            user['role'] = 'viewer'
            await page.reload(wait_until='networkidle')
            await expect(toggle).to_have_count(0)
            self.assertFalse(errors, errors)
            await browser.close()


if __name__ == '__main__':
    unittest.main(defaultTest='BrowserTest.test_tasks_queue')
