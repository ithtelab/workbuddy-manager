"""在指定静态目录下独立注册真实路由，避免共享 server.main 的首次导入状态。"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI

from server import config


def load_static_app(case: type[unittest.TestCase], static: Path) -> FastAPI:
    # /_next 与 SPA 路由只在模块加载时注册。不能 reload 全局 server.main，
    # 否则之前持有 app 的测试会与后续用例看到不同的配置和路由。
    spec = importlib.util.spec_from_file_location(
        f'server._static_{case.__name__}', Path(__file__).resolve().parents[1] / 'main.py')
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    case.addClassCleanup(sys.modules.pop, spec.name, None)
    with mock.patch.object(config, 'STATIC_DIR', static):
        spec.loader.exec_module(module)
    return module.app
