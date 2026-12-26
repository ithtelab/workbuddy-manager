"""#529 图片预算的快速旁路、分区、资源边界与回退。无需真实账号或图片。"""
from __future__ import annotations

import asyncio
import base64
import copy
import io
import random
import sqlite3
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from server.services import imagebudget as budget

_PREFIX = 'data:image/png;base64,'
_SAMPLE = _PREFIX + 'A' * 65536
_NEW = 'data:image/jpeg;base64,changed'


def _part(url=_SAMPLE):
    return {'type': 'image_url', 'image_url': {'url': url, 'detail': 'low'}}


def _body(count=21, url=_SAMPLE):
    return {'messages': [{'role': 'user', 'content': [_part(url) for _ in range(count)]}]}


def _history(count, url=_SAMPLE):
    return {'messages': [
        *_body(count, url)['messages'],
        {'role': 'assistant', 'content': 'done'},
        {'role': 'user', 'content': 'next question'},
    ]}


class BudgetPolicyTest(unittest.TestCase):
    def test_requires_complete_stable_pillow_release_and_codecs(self):
        image = SimpleNamespace()
        codecs = {'jpg', 'zlib'}
        pil = SimpleNamespace(Image=image, features=SimpleNamespace(check_codec=codecs.__contains__))
        self.addCleanup(budget._pillow.cache_clear)
        with patch.dict('sys.modules', {'PIL': pil}):
            for version in ('12.99.99', '13', '13.0', '13.invalid', '13.0.0rc1',
                            '13.0.0.dev1', '14.1.0b1', '13.0.0.1', '13.0.0\n', None):
                with self.subTest(version=version):
                    budget._pillow.cache_clear()
                    image.__version__ = version
                    self.assertIsNone(budget._pillow())
            for version in ('13.0.0', '13.0.0.post1', '13.1.2', '14.0.0'):
                budget._pillow.cache_clear()
                image.__version__ = version
                self.assertIs(budget._pillow(), image)
            codecs.remove('jpg')
            budget._pillow.cache_clear()
            self.assertIsNone(budget._pillow())

    def test_corrupt_or_missing_setting_is_off(self):
        for value in (None, True, 1, {}, 'on', {'mode': []}, {'mode': 'unknown'},
                      {'mode': 'on', 'custom': 1}, {'mode': 'off'}):
            with patch.object(budget.db, 'get_setting', return_value=value):
                self.assertEqual(budget.mode(), 'off')
        for mode in ('auto', 'on'):
            with patch.object(budget.db, 'get_setting', return_value={'mode': mode}):
                self.assertEqual(budget.mode(), mode)

    def test_auto_thresholds_strictly_above_in_base64_bytes(self):
        def eligible(sizes, mode='auto'):
            # 已有 11 张历史图，令最早的一张满足压缩条件，不受最近十张保护。
            images = tuple(budget._Image('', size, 'PNG') for size in sizes)
            return bool(budget._eligible(images, len(images), mode))

        self.assertFalse(eligible([65536] * 20))
        self.assertTrue(eligible([65536] * 21))
        self.assertFalse(eligible([65536] * 21, 'off'))
        self.assertTrue(eligible([65536] * 11, 'on'))
        mib = 1024 * 1024
        self.assertFalse(eligible([2 * mib, *([65536] * 10)]))
        self.assertTrue(eligible([2 * mib + 4, *([65536] * 10)]))
        self.assertFalse(eligible([mib // 2] * 16))
        self.assertTrue(eligible([mib // 2] * 16 + [4]))
        self.assertFalse(eligible([1024] * 30, 'on'))

    def test_protected_regions_and_multi_step_tool_round(self):
        body = _history(42)
        messages = body['messages']
        messages.extend([
            *_body(10)['messages'],
            {'role': 'assistant', 'content': None},
            {'role': 'tool', 'content': [_part()]},
            {'role': 'user', 'content': [_part() for _ in range(11)]},
        ])
        refs, split = budget._scan(messages)
        self.assertEqual((len(refs), split), (64, 42))
        work = budget._eligible(tuple(ref.image for ref in refs), split, 'auto')
        self.assertEqual([i for i, _, omit in work if omit], [0, 1])
        self.assertEqual([i for i, _, omit in work if not omit], [*range(2, 32), 42, 43])

    def test_never_omit_current_without_a_turn_boundary(self):
        refs, split = budget._scan(_body(60)['messages'])
        work = budget._eligible(tuple(ref.image for ref in refs), split, 'on')
        self.assertEqual((split, len(work)), (0, 40))
        self.assertFalse(any(omit for _, _, omit in work))


class BudgetWorkerTest(unittest.IsolatedAsyncioTestCase):
    async def test_no_image_no_setting_no_thread_no_log(self):
        messages = [None, {}, {'role': 'user', 'content': _SAMPLE},
                    {'role': 'assistant', 'content': [_part()]},
                    {'role': 'system', 'content': [_part()]},
                    {'role': 'tool', 'content': 'ordinary output'},
                    {'role': 'user', 'content': [
                        None, 'abc', {}, {'type': 'text', 'text': _SAMPLE},
                        {'type': 'file', 'image_url': _SAMPLE},
                        {'type': 'input_image', 'image_url': _SAMPLE, 'detail': 'original'},
                        {'type': 'image_url', 'image_url': {'url': _SAMPLE, 'detail': 'original'}},
                        _part('https://example.test/remote.png'), _part('file:///a.png'),
                        _part('data:image/svg+xml;base64,AA=='), _part('data:text/plain,hi'),
                    ]}]
        with (patch.object(budget, 'mode') as mode, patch.object(budget, '_run') as run,
              self.assertNoLogs(budget.logger, 'INFO')):
            for value in (None, {}, [], messages):
                await budget.apply({'messages': value})
            mode.assert_not_called()
            run.assert_not_called()

    async def test_off_auto_below_trigger_and_protected_images_skip_codec(self):
        with patch.object(budget, '_process') as process:
            for policy, body in (('off', _history(60)), ('auto', _history(11)),
                                 ('on', _body(20)), ('auto', _body(1, _PREFIX + 'A' * 2097156)),
                                 ('on', _history(22, _PREFIX + 'AQ=='))):
                before = copy.deepcopy(body)
                with patch.object(budget, 'mode', return_value=policy):
                    await budget.apply(body)
                self.assertEqual(body, before)
            process.assert_not_called()

    async def test_mixed_content_preserves_text_tools_details_and_order(self):
        body = _history(41)
        parts = body['messages'][0]['content']
        parts[1] = {'type': 'input_image', 'image_url': _SAMPLE, 'detail': 'high'}
        text = {'type': 'text', 'text': 'secret prompt ' + _SAMPLE}
        parts.insert(1, text)
        parts.insert(3, _part('https://example.test/image.jpg'))
        body['tools'] = [{'name': 'read', 'arguments': _SAMPLE}]
        expected = copy.deepcopy(body)
        expected_parts = expected['messages'][0]['content']
        expected_parts[0] = {'type': 'text', 'text': '[历史截图已省略]'}
        expected_parts[2]['image_url'] = _NEW
        expected_parts[4]['image_url']['url'] = _NEW

        with (patch.object(budget, 'mode', return_value='auto'),
              patch.object(budget, '_process', return_value=({0: None, 1: _NEW, 2: _NEW}, 0)),
              self.assertLogs(budget.logger, 'INFO') as captured):
            await budget.apply(body)
        self.assertEqual(body, expected)
        self.assertIs(parts[1], text)
        self.assertEqual(len(captured.output), 1)
        line = captured.output[0]
        self.assertIn('compressed=2 kept=38 omitted=1', line)
        self.assertNotIn('secret prompt', line)
        self.assertNotIn('base64,', line)
        self.assertNotIn('AAAA', line)

    async def test_unavailable_or_failed_worker_does_not_even_omit_old_history(self):
        body = _history(41)
        before = copy.deepcopy(body)
        with (patch.object(budget, 'mode', return_value='on'),
              patch.object(budget, '_pillow', return_value=None),
              patch.object(budget, '_convert') as convert,
              self.assertLogs(budget.logger, 'INFO') as captured):
            await budget.apply(body)
            convert.assert_not_called()
            self.assertIn('pillow_unavailable', ''.join(captured.output))
        self.assertEqual(body, before)
        with (patch.object(budget, 'mode', return_value='on'),
              patch.object(budget, '_process', side_effect=RuntimeError('sensitive data')),
              self.assertLogs(budget.logger, 'WARNING') as captured):
            await budget.apply(body)
            self.assertNotIn('sensitive data', ''.join(captured.output))
        self.assertEqual(body, before)
        with (patch.object(budget, 'mode', side_effect=OSError('db error')),
              self.assertLogs(budget.logger, 'WARNING')):
            await budget.apply(body)
        self.assertEqual(body, before)

    async def test_size_limits_before_decode(self):
        with (patch.object(budget, 'mode', return_value='on'), patch.object(budget, '_process') as process):
            for limit in ('_MAX_IMAGES', '_MAX_TOTAL', '_MAX_SINGLE'):
                with patch.object(budget, limit, 1):
                    await budget.apply(_history(42))
            process.assert_not_called()

    async def test_locked_database_does_not_block_loop_or_queue_reads(self):
        conn = sqlite3.connect(':memory:', check_same_thread=False)
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.execute('CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)')
        self.enterContext(patch.object(budget.db, '_conn', conn))
        self.enterContext(patch.object(budget.db, '_lock', threading.RLock()))
        budget.db.set_setting(budget.SETTING_KEY, {'mode': 'on'})
        held, release = threading.Event(), threading.Event()

        def lock_database():
            with budget.db._lock:
                held.set()
                release.wait(timeout=3)
                held.clear()

        body = _body()
        before = copy.deepcopy(body)
        heartbeat = []
        # 模拟事件循环在单调时钟截止之前就触发超时，解锁后仍然不能开始解码。
        with (patch.object(budget, '_TIMEOUT', 0.1),
              patch.object(budget, 'time', SimpleNamespace(monotonic=lambda: 100.0)),
              patch.object(budget.db, 'get_setting', wraps=budget.db.get_setting) as read,
              patch.object(budget, '_process') as decode,
              self.assertLogs(budget.logger, 'INFO') as logs):
            lock = asyncio.create_task(asyncio.to_thread(lock_database))
            try:
                self.assertTrue(await asyncio.to_thread(held.wait, 1))
                asyncio.get_running_loop().call_soon(lambda: heartbeat.append(held.is_set()))
                await budget.apply(body)
                self.assertEqual(heartbeat, [True])
                self.assertTrue(held.is_set(), '读配置必须在锁释放前超时旁路')
                await budget.apply(body)
                read.assert_called_once_with(budget.SETTING_KEY)
                self.assertEqual(body, before)
            finally:
                release.set()
                await lock
                self.assertTrue(await asyncio.to_thread(budget._SLOT.acquire, timeout=3))
                budget._SLOT.release()
            decode.assert_not_called()
            self.assertIn('skipped=timeout', ''.join(logs.output))
            self.assertIn('skipped=busy', ''.join(logs.output))

    async def test_late_result_discarded_using_deadline_before_setting_read(self):
        now = 100.0
        deadlines = []

        def read():
            nonlocal now
            now += 0.5
            return 'on'

        def decode(jobs, deadline, stopped):
            nonlocal now
            deadlines.append(deadline)
            now += 1.75  # 最后一张解码完成时总耗时已超限，但事件循环尚未执行超时回调。
            return {0: _NEW}, 0

        body = _body()
        before = copy.deepcopy(body)
        with (patch.object(budget, 'time', SimpleNamespace(monotonic=lambda: now)),
              patch.object(budget, '_TIMEOUT', 2), patch.object(budget, 'mode', side_effect=read),
              patch.object(budget, '_process', side_effect=decode),
              self.assertLogs(budget.logger, 'WARNING') as logs):
            await budget.apply(body)
        self.assertEqual(deadlines, [102.0])
        self.assertEqual(body, before)
        self.assertIn('skipped=timeout', ''.join(logs.output))

    async def _exercise_slot(self, cancel):
        entered, finish = threading.Event(), threading.Event()

        def block(pillow, image, omit):
            entered.set()
            finish.wait(timeout=3)
            return _NEW

        body = _body(22)  # 有两张候选图，第一张完成时若已取消就不应再解第二张。
        before = copy.deepcopy(body)
        with (patch.object(budget, 'mode', return_value='on'),
              patch.object(budget, '_TIMEOUT', 2 if cancel else 0.1),
              patch.object(budget, '_pillow', return_value=object()),
              patch.object(budget, '_convert', side_effect=block) as worker):
            try:
                task = asyncio.create_task(budget.apply(body))
                self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                # 事件循环仍能处理别的请求。忙时不把第二个大请求放入无界队列。
                await budget.apply(_body())
                if cancel:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                else:
                    await task
                self.assertFalse(finish.is_set())
                await budget.apply(_body())
                self.assertEqual(worker.call_count, 1)
                self.assertEqual(body, before)
            finally:
                finish.set()
                self.assertTrue(await asyncio.to_thread(budget._SLOT.acquire, timeout=3))
                budget._SLOT.release()
            # 即使后台线程返回了改动，超时或已取消的请求体也不能再被它改写。
            self.assertEqual(body, before)
            self.assertEqual(worker.call_count, 1)
            await budget.apply(body)
            self.assertEqual(worker.call_count, 3)
            self.assertEqual(body['messages'][0]['content'][:2], [_part(_NEW), _part(_NEW)])

    async def test_timeout_holds_slot_until_thread_finishes(self):
        await self._exercise_slot(cancel=False)

    async def test_cancellation_holds_slot_until_thread_finishes(self):
        await self._exercise_slot(cancel=True)


class RealCodecTest(unittest.IsolatedAsyncioTestCase):
    """可选依赖装好时再覆盖实际解码器。其余用例在最小安装下也执行。"""

    def setUp(self):
        self.pillow = budget._pillow()
        if self.pillow is None:
            self.skipTest('requires Pillow>=13 with JPEG and PNG')
        self.enterContext(patch.object(budget, 'mode', return_value='on'))

    def _sample(self, fmt='PNG', mode='RGB', **kw):
        pixels = random.Random(123).randbytes(256 * 128 * len(mode))
        with self.pillow.frombytes(mode, (256, 128), pixels) as image:
            data = io.BytesIO()
            image.save(data, format=fmt, **kw)
            return f'data:image/{fmt.lower()};base64,' + base64.b64encode(data.getvalue()).decode()

    async def test_real_png_jpeg_compression_and_omission(self):
        for url in (self._sample(), self._sample('JPEG', quality=100, subsampling=0)):
            body = _history(41, url)
            await budget.apply(body)
            parts = body['messages'][0]['content']
            self.assertEqual(parts[0], {'type': 'text', 'text': '[历史截图已省略]'})
            changed = parts[1]['image_url']['url']
            self.assertLess(len(changed), len(url))
            self.assertTrue(changed.startswith('data:image/jpeg;base64,'))
            with self.pillow.open(io.BytesIO(base64.b64decode(changed.split(',')[1]))) as result:
                result.load()
                self.assertEqual(result.size, (256, 128))
            self.assertTrue(all(x == _part(changed) for x in parts[1:31]))
            self.assertTrue(all(x == _part(url) for x in parts[31:]))

    async def test_budget_does_not_require_image_math_or_process_integer_modes(self):
        with self.pillow.new('I;16', (64, 64), 128) as image:
            data = io.BytesIO()
            image.save(data, format='PNG')
        encoded = base64.b64encode(data.getvalue()).decode('ascii')
        url = _PREFIX + encoded
        # 即使处于可省略的历史区，不支持的格式或像素模式也要保留原图。
        with patch.dict(sys.modules, {'PIL.ImageMath': None, 'PIL._imagingmath': None}):
            for fmt in ('PNG', 'TIFF'):
                ref = budget._Image(url, len(encoded), fmt)
                self.assertEqual(budget._convert(self.pillow, ref, True), url)
            body = _body(21, self._sample())
            await budget.apply(body)
            result = body['messages'][0]['content'][0]['image_url']['url']
            self.assertTrue(result.startswith('data:image/jpeg;base64,'))

    async def test_transparency_metadata_and_limits_preserve_images(self):
        for url in (self._sample(mode='RGBA'), self._sample(icc_profile=b'profile')):
            body = _history(41, url)
            before = copy.deepcopy(body)
            await budget.apply(body)
            self.assertEqual(body, before)
        for limit in ('_MAX_PIXELS', '_MAX_SIDE'):
            body = _history(41, self._sample())
            before = copy.deepcopy(body)
            with patch.object(budget, limit, 10):
                await budget.apply(body)
            self.assertEqual(body, before)

    async def test_bad_base64_bad_image_and_low_gain_fallback(self):
        body = _body(24)
        parts = body['messages'][0]['content']
        parts[0] = _part(_PREFIX + '!' * 65536)
        parts[1] = _part('data:image/jpeg;base64,' + 'A' * 65536)
        parts[2] = _part(self._sample())
        parts[3] = _part(self._sample().replace('image/png', 'image/jpeg'))
        before = copy.deepcopy(parts)
        with self.assertLogs(budget.logger, 'WARNING') as captured:
            await budget.apply(body)
            self.assertIn('failed=3', ''.join(captured.output))
        self.assertEqual(parts[:2], before[:2])
        self.assertNotEqual(parts[2], before[2])
        self.assertEqual(parts[3:], before[3:])

        with self.pillow.new('RGB', (32, 32), 'red') as im:
            data = io.BytesIO()
            im.save(data, format='PNG')
        body = _body(21, _PREFIX + base64.b64encode(data.getvalue()).decode())
        before = copy.deepcopy(body)
        with patch.object(budget, '_MIN_COMPRESS', 1):
            await budget.apply(body)
        self.assertEqual(body, before, '转成 JPEG 会更大，必须保留 PNG')
