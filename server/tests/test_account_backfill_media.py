"""#583 真实媒体流水是 credit / task，视频提交和复查都写流水但共用一条请求记录。"""
from __future__ import annotations

import datetime
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import config, db
from server.services import accountlog


IMAGE = ('| #388 | 13:08:26 | hunyuan-image-alpha | image | 200 | Demo(aaaaaaaa) | '
         'credit=7.26 | task=- | total=13.0s | line=- |')
EDIT = ('| #385 | 13:07:51 | hunyuan-image-alpha | edit | 400 | Edit(bbbbbbbb) | '
        'credit=- | task=- | total=1.0s | line=__direct__ |')
VIDEO = ('| #389 | 13:08:26 | minimax-video-h3 | video | 200 | Video(cccccccc) | '
         'credit=- | task=task-abc | total=1.5s | line=- |')
STAMP = '2026-12-26T13:08:26.123456789Z '
TS = int(datetime.datetime(2026, 12, 26, 13, 8, 26, tzinfo=datetime.timezone.utc).timestamp())


class MediaAccountLogTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(config, 'DB_PATH', self.root / 'logs.db'))
        self.enterContext(mock.patch.object(db, '_conn', None))
        self.enterContext(mock.patch.object(db, '_request_log_writes', 0))
        self.enterContext(mock.patch.object(accountlog, '_last', {}))
        self.addCleanup(db.connect().close)

    def _accounts(self) -> list[str | None]:
        return [row['account'] for row in db.query('SELECT account FROM request_logs ORDER BY id')]

    def test_native_file_backfills_images_edits_and_video_without_warning(self) -> None:
        # 原生文件只写时分秒，按本机时区构造日期锚点。
        ts = int(datetime.datetime(2026, 12, 26, 13, 8, 26).timestamp())
        log = self.root / 'server.out.log'
        log.write_text('\n'.join([EDIT, IMAGE, VIDEO]), encoding='utf-8')
        os.utime(log, (ts, ts))
        self.enterContext(mock.patch.object(config, 'WB2API_MODE', 'native'))
        self.enterContext(mock.patch.object(config, 'WB2API_CHAT_LOG_FILE', log))
        clock = self.enterContext(mock.patch.object(accountlog, 'time'))
        clock.time.return_value = ts + 90
        db.add_request_log(ts=ts - 35, model='hunyuan-image-alpha', protocol='image',
                           status=400, latency_ms=1015, account_expected=1)
        db.add_request_log(ts=ts, model='alias', mapped_model='cn:hunyuan-image-alpha',
                           protocol='image', status=200, latency_ms=13015, account_expected=1)
        db.add_request_log(ts=ts, model='global:minimax-video-h3', protocol='video',
                           task_id='task-abc', status=200, latency_ms=1520, account_expected=1)

        self.assertTrue(accountlog._has_pending_accounts(ts - 35, ts))
        self.assertEqual(accountlog._collect_once(), 3)
        self.assertEqual(self._accounts(), ['Edit(bbbbbbbb)', 'Demo(aaaaaaaa)', 'Video(cccccccc)'])
        self.assertFalse(accountlog._has_pending_accounts(ts - 35, ts))
        self.assertEqual(accountlog.status()['hint'], '')
        self.assertEqual(accountlog._collect_once(), 0)

    def test_docker_video_poll_and_submit_can_only_match_their_own_task(self) -> None:
        # 同模型、同秒、耗时相同。提交后又复查一次，不能把复查的账号填给另一个任务。
        for task in ('task-other', 'task-abc'):
            db.add_request_log(ts=TS, model='minimax-video-h3', protocol='video',
                               status=200, latency_ms=1500, task_id=task)
        events = accountlog.parse_request_lines([
            STAMP + VIDEO,
            STAMP + VIDEO.replace('#389', '#391').replace('credit=-', 'credit=57.14'),
        ])
        self.assertEqual([e['total_ms'] for e in events], [1500, 1500])
        self.assertEqual(db.attach_request_accounts(events), 1)
        self.assertEqual(self._accounts(), [None, 'Video(cccccccc)'])
        self.assertEqual(db.attach_request_accounts(events), 0)
        self.assertTrue(accountlog._has_pending_accounts(TS, TS))

    def test_same_model_chat_and_media_are_disjoint_even_for_late_chat(self) -> None:
        model = 'hunyuan-image-alpha'
        chat = STAMP + f'| #390 | 13:08:26 | {model} | stream | 200 | uid=abcd1234 | TTFB=1ms | tok=7 | total=13s |'
        db.add_request_log(ts=TS, model=model, protocol='image', status=200,
                           latency_ms=13000, completion_tokens=7)
        db.add_request_log(ts=TS + 6, model=model, protocol='image', status=200,
                           latency_ms=19000, completion_tokens=7)
        self.assertEqual(db.attach_request_accounts(accountlog.parse_request_lines([chat])), 0)
        db.add_request_log(ts=TS, model=model, protocol='responses', status=200,
                           latency_ms=13000, completion_tokens=7)
        events = accountlog.parse_request_lines([STAMP + IMAGE, chat])
        self.assertEqual(db.attach_request_accounts(events), 2)
        self.assertEqual(self._accounts(), ['Demo(aaaaaaaa)', None, 'abcd1234'])

    def test_no_account_edit_does_not_mark_chat_or_suppress_real_error(self) -> None:
        rejected = STAMP + EDIT.replace('Edit(bbbbbbbb)', '-').replace('400', '503')
        for protocol in ('chat', 'image'):
            db.add_request_log(ts=TS, model='hunyuan-image-alpha', protocol=protocol,
                               status=503, latency_ms=1000, account_expected=1)
        self.enterContext(mock.patch.object(config, 'WB2API_MODE', 'systemd'))
        self.enterContext(mock.patch.object(accountlog.wb2api, 'read_container_logs',
                                            return_value=([rejected], None)))
        clock = self.enterContext(mock.patch.object(accountlog, 'time'))
        clock.time.return_value = TS + 90
        self.assertEqual(accountlog._collect_once(), 0)
        self.assertEqual([r['account_expected'] for r in db.query(
            'SELECT account_expected FROM request_logs ORDER BY id')], [1, 0])
        self.assertIn('60 秒', accountlog.status()['hint'])
        db.execute("DELETE FROM request_logs WHERE protocol = 'chat'")
        self.assertEqual(accountlog.status()['hint'], '')

    def test_simultaneous_image_error_and_success_with_equal_latency(self) -> None:
        for status in (200, 400):
            db.add_request_log(ts=TS, model='hunyuan-image-alpha', protocol='image',
                               status=status, latency_ms=1000)
        events = accountlog.parse_request_lines([STAMP + EDIT, STAMP + IMAGE])
        self.assertEqual(db.attach_request_accounts(events), 2)
        self.assertEqual(self._accounts(), ['Demo(aaaaaaaa)', 'Edit(bbbbbbbb)'])

    def test_video_failure_without_task_number_cannot_match_a_pending_task(self) -> None:
        for task in ('task-abc', None):
            db.add_request_log(ts=TS, model='minimax-video-h3', protocol='video',
                               status=200 if task else 400, task_id=task)
        failed = VIDEO.replace('task-abc', '-').replace('200', '400')
        self.assertEqual(db.attach_request_accounts(accountlog.parse_request_lines([STAMP + failed])), 1)
        self.assertEqual(self._accounts(), [None, 'Video(cccccccc)'])

    def test_corrupt_metrics_do_not_block_the_next_line(self) -> None:
        broken = IMAGE.replace('13:08:26', '99:99:99')
        events = accountlog.parse_request_lines_with_mtime([broken, VIDEO], TS)
        self.assertEqual([event['task_id'] for event in events], ['task-abc'])
        self.assertIsNone(accountlog._total_ms('total=' + '9' * 400 + 's'))
        self.assertIsNone(accountlog._tok('tok=' + '9' * 5000))

    def test_ignore_other_credit_lines_and_ambiguous_media_matches(self) -> None:
        self.assertEqual(accountlog.parse_request_lines([
            STAMP + IMAGE.replace(' image ', ' checkin '),
            STAMP + VIDEO.replace('task=task-abc | ', ''),
        ]), [])
        for realm in ('cn', 'global'):
            db.add_request_log(ts=TS, model=f'{realm}:hunyuan-image-alpha', protocol='image',
                               status=200, latency_ms=13000)
        self.assertEqual(db.attach_request_accounts(accountlog.parse_request_lines([STAMP + IMAGE])), 0)
        self.assertEqual(self._accounts(), [None, None])
