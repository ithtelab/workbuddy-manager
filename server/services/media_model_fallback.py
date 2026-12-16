"""客户端内置媒体模型兜底。

腾讯的模型接口只返回账号当前下发的聊天模型时，官方桌面端仍会使用随包
``product.json`` 里的媒体模型条目；远程产品配置按 id 合并，不会删除这些内置项。
管理端没有那份产品配置，因此这里保留同一份经过核对的国内版媒体元数据。

来源：本机 WorkBuddy 客户端
``resources/app.asar.unpacked/cli/product.json``（2026-12-08 核对）。
只收录媒体模型，不复制聊天模型、提示词或其它产品配置。
"""
from __future__ import annotations

from copy import deepcopy


_BUILTIN_MEDIA_MODELS: dict[str, list[dict]] = {
    'cn': [
        {
            'id': 'hunyuan-image-alpha',
            'name': 'Hunyuan Image Alpha',
            'tags': ['text-to-image'],
            'modalities': {'input': ['text'], 'output': ['image']},
        },
        {
            'id': 'hunyuan-image-alpha-edit',
            'name': 'Hunyuan Image Alpha Edit',
            'tags': ['image-to-image'],
            'modalities': {'input': ['text', 'image'], 'output': ['image']},
        },
        {
            'id': 'hunyuan-image-v3.0',
            'name': 'Hunyuan-Image-V3',
            'tags': ['text-to-image'],
            'modalities': {'input': ['text'], 'output': ['image']},
        },
        {
            'id': 'kling-v3-t2v',
            'name': 'Kling-V3-T2V',
            'tags': ['text-to-video'],
            'modalities': {'input': ['text'], 'output': ['video']},
            'videoGeneration': {
                'minSeconds': 3,
                'maxSeconds': 15,
                'defaultSeconds': 5,
            },
        },
        {
            'id': 'kling-v3-i2v',
            'name': 'Kling-V3-I2V',
            'tags': ['image-to-video'],
            'modalities': {'input': ['text', 'image'], 'output': ['video']},
            'videoGeneration': {
                'minSeconds': 3,
                'maxSeconds': 15,
                'defaultSeconds': 5,
            },
        },
        {
            'id': 'kling-video-v3',
            'name': 'Kling-Video-V3',
            'tags': ['text-to-video', 'image-to-video'],
            'modalities': {'input': ['text', 'image'], 'output': ['video']},
            'videoGeneration': {
                'minSeconds': 3,
                'maxSeconds': 15,
                'defaultSeconds': 5,
            },
        },
    ],
    # 国际版没有随包 product.json 可核对，保留远端返回结果，不拿国内版清单硬套。
    'global': [],
}


def builtin_media_models(realm: str) -> list[dict]:
    """返回指定版本的客户端内置媒体模型副本。"""
    return deepcopy(_BUILTIN_MEDIA_MODELS.get(str(realm or '').lower(), []))
