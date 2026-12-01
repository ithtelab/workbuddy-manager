"""静态资源 MIME 兜底（PR #506）。"""
from __future__ import annotations

import mimetypes
import unittest

from server import staticmime


class StaticMimeTest(unittest.TestCase):
    def test_install_overrides_platform_mapping(self) -> None:
        # 模拟 Windows 注册表把这三类映射成纯文本。
        mimetypes.init()
        for ext in ('.js', '.mjs', '.css'):
            mimetypes.add_type('text/plain', ext)

        staticmime.install()

        self.assertEqual(mimetypes.guess_type('app.js')[0], 'text/javascript')
        self.assertEqual(mimetypes.guess_type('chunk.mjs')[0], 'text/javascript')
        self.assertEqual(mimetypes.guess_type('layout.css')[0], 'text/css')

    def test_install_is_idempotent(self) -> None:
        staticmime.install()
        staticmime.install()
        self.assertEqual(mimetypes.guess_type('app.js')[0], 'text/javascript')


if __name__ == '__main__':
    unittest.main()
