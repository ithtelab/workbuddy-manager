"""视频模型能力（官方 `models[].videoGeneration`）的解析与透传。

为什么值得测：生视频台的分辨率 / 秒数 / 宽高比 / 音频开关**取自模型自己声明的能力**，
不是我们猜的清单。解析一旦漂了，界面会静默给出上游不认的选项——用户提交成功、
出片却不是他选的规格，而这类错误不会抛异常。

两条最容易踩的边界：
  · 「上游没说」与「显式 false」必须分开（缺失不能补成 false）；
  · `complete` 复刻官方 `hasCompleteVideoGeneration`，它决定走严格校验还是兜底。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server.services import modelcatalog, tencent  # noqa: E402

FULL = {
    'resolutions': ['720P', '1080P'],
    'defaultResolution': '1080P',
    'minSeconds': 3,
    'maxSeconds': 15,
    'defaultSeconds': 5,
    'aspectRatios': ['16:9', '9:16', '1:1'],
    'defaultAspectRatio': '16:9',
    'maxPromptLength': 2500,
    'maxReferenceVideos': 0,
    'maxReferenceImages': 3,
    'maxReferenceAudios': 0,
    'maxReferenceMaterials': 3,
    'allowMixedReferenceMaterials': False,
    'audioMode': 'switchable',
    'defaultEnableAudio': True,
    'supportsFirstFrame': True,
    'supportsFirstLastFrame': False,
    'lastFrameRequiresFirstFrame': False,
    'framesExclusiveWithReferenceMaterials': True,
    'referenceAudioRequiresVisualMaterial': True,
}


class VideoCapabilityParseTest(unittest.TestCase):

    def test_full_capability_is_complete(self) -> None:
        cap = tencent.video_capability_of({'videoGeneration': FULL})
        self.assertIsNotNone(cap)
        assert cap is not None
        self.assertTrue(cap['complete'])
        self.assertEqual(cap['resolutions'], ['720P', '1080P'])
        self.assertEqual(cap['defaultResolution'], '1080P')
        self.assertEqual(cap['audioMode'], 'switchable')
        self.assertEqual(cap['minSeconds'], 3)
        self.assertEqual(cap['maxSeconds'], 15)

    def test_seconds_only_is_incomplete(self) -> None:
        """本机随包配置里的 kling 就是这种：只有秒数范围，官方会降级到兜底。"""
        cap = tencent.video_capability_of({
            'videoGeneration': {'minSeconds': 3, 'maxSeconds': 15, 'defaultSeconds': 5},
        })
        assert cap is not None
        self.assertFalse(cap['complete'])
        self.assertNotIn('resolutions', cap)
        self.assertNotIn('audioMode', cap)

    def test_supported_seconds_list(self) -> None:
        cap = tencent.video_capability_of({
            'videoGeneration': {**FULL, 'minSeconds': 4, 'maxSeconds': 8,
                                'supportedSeconds': [4, 8], 'defaultSeconds': 4},
        })
        assert cap is not None
        self.assertEqual(cap['supportedSeconds'], [4, 8])
        self.assertTrue(cap['complete'])

    def test_default_must_be_inside_the_list(self) -> None:
        """官方判定：默认分辨率 / 宽高比 / 秒数不在可选列表里就算能力不完整。"""
        cap = tencent.video_capability_of({
            'videoGeneration': {**FULL, 'defaultResolution': '4K'},
        })
        assert cap is not None
        self.assertFalse(cap['complete'])

    def test_missing_stays_missing_and_false_stays_false(self) -> None:
        cap = tencent.video_capability_of({
            'videoGeneration': {**FULL, 'audioMode': '', 'supportsFirstLastFrame': False},
        })
        assert cap is not None
        self.assertNotIn('audioMode', cap, '空串等于没说，不能补成某个枚举值')
        self.assertIs(cap['supportsFirstLastFrame'], False, '显式 false 必须保留')
        self.assertFalse(cap['complete'])

    def test_absent_or_garbage_returns_none(self) -> None:
        self.assertIsNone(tencent.video_capability_of({'id': 'x'}))
        self.assertIsNone(tencent.video_capability_of({'videoGeneration': {}}))
        self.assertIsNone(tencent.video_capability_of({'videoGeneration': 'nope'}))
        self.assertIsNone(tencent.video_capability_of('not-a-dict'))

    def test_parse_model_payload_carries_capability(self) -> None:
        items, order = tencent._parse_model_payload(
            {'models': [{
                'id': 'minimax-video-h3',
                'tags': ['text-to-video'],
                'videoGeneration': FULL,
            }]},
            'cn',
            include_generation=True,
        )
        self.assertEqual(order, ['minimax-video-h3'])
        cap = items['minimax-video-h3']['video_capability']
        self.assertIsNotNone(cap)
        self.assertTrue(cap['complete'])
        self.assertEqual(items['minimax-video-h3']['generation_kind'], 'video')

    def test_catalog_decorate_passes_capability_through(self) -> None:
        out = modelcatalog._decorate(
            [{'id': 'minimax-video-h3', 'video_capability': tencent.video_capability_of(
                {'videoGeneration': FULL})}],
            'cn',
        )
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0]['video_capability']['complete'])
        self.assertEqual(out[0]['video_capability']['resolutions'], ['720P', '1080P'])

    def test_catalog_decorate_tolerates_missing(self) -> None:
        out = modelcatalog._decorate([{'id': 'minimax-video-h3'}], 'cn')
        self.assertIsNone(out[0]['video_capability'])


if __name__ == '__main__':
    unittest.main()
