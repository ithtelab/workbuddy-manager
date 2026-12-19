"""Launcher for workbuddy-manager-farm —— WorkBuddy 自动养号独立实例。

Drop-in replacement for `python -m uvicorn server.main:app --host 0.0.0.0 --port 7864`
mounted from /opt/workbuddy-farm/custom (host: workbuddy-farm/data/custom)。
注意：容器内监听 7864，compose 映射到宿主机 7865（`0.0.0.0:7865:7864`）。

做两件事：
  1. 在 app 上注册 wb_autofarm 的路由（/api/autofarm/*、/autofarm 页面、测试台 account_uid 扩展）；
  2. 在 lifespan 里启动养号调度协程（server.main 原版 lifespan 照常跑）。
"""
from contextlib import asynccontextmanager
import os
import sys

sys.path.insert(0, '/app')

import uvicorn  # noqa: E402

from server.main import app  # noqa: E402
import wb_autofarm  # noqa: E402


def _install_autofarm_lifespan(application) -> None:
    orig = application.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app_):
        async with orig(app_):
            await wb_autofarm.on_startup(app_)
            try:
                yield
            finally:
                await wb_autofarm.on_shutdown()

    application.router.lifespan_context = lifespan


def main() -> None:
    wb_autofarm.install_routes(app)
    _install_autofarm_lifespan(app)
    uvicorn.run(
        app,
        host=os.environ.get('WB_MANAGER_HOST', '0.0.0.0'),
        port=int(os.environ.get('WB_MANAGER_PORT', '7864')),
        timeout_graceful_shutdown=20,
    )


if __name__ == '__main__':
    main()
