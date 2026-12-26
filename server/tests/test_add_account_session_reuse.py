"""国际版授权页复用浏览器登录态（issue #480）—— 面板侧能做的只有「认出来 + 说清」。

现象（维护者已定性）：那张授权页是**腾讯托管**的，它会沿用浏览器里既有的登录会话 ——
重新打开链接就直接落到上一次的「授权成功」页；在那张页上点「切换账号」再授权
GitHub 等渠道，被告知登录超时；回到面板一看，「导入的还是原来那个 X 账号」。

面板既读不到那边的 Cookie，也无权决定授权页认可哪个会话，所以这边能做的只有两件
事，且都是文案 + 分支，没法用后端行为测试盖住（弹窗是前端组件），只能锁源码形状：

1. **等待授权时先说清**（`addAccount.sessionReuseHint`）：换渠道 / 换号要用无痕窗口
   或先清站点数据，别在那张「已授权」页里点「切换账号」；
2. **事后认出来**：后端回的 `updated=true`（授权回来的号本就在池子里）时停掉自动
   关闭、收起那张已经用过的链接、亮出「换新链接 + 无痕窗口」的说法，并保留
   「重新获取」入口。重登（`target`）本来就该是同一个号，不能误报。

写错了都不会报错，只是用户继续在「授权成功 → 切换账号 → 登录超时 → 还是原来的号」
里打转 —— 所以这几条值得钉住。
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

_ROOT = Path(__file__).resolve().parents[2]
_DIALOG = (_ROOT / 'web' / 'components' / 'common' / 'accounts'
           / 'AddAccountDialog.tsx')
_LOCALES_DIR = _ROOT / 'web' / 'lib' / 'i18n' / 'locales'
_LOCALES = ['zh-CN', 'zh-TW', 'en', 'ja', 'ko']
_KEYS = ('sessionReuseHint', 'sessionReuseNotice')


def _code(path: Path) -> str:
    """读出源码并**剥掉注释**：注释里正解释着「不要这么写」，搜全文会误判。"""
    src = path.read_text(encoding='utf-8')
    src = re.sub(r'/\*.*?\*/', '', src, flags=re.S)
    src = re.sub(r'\{/\*.*?\*/\}', '', src, flags=re.S)
    return re.sub(r'//[^\n]*', '', src)


class SessionReuseTest(unittest.TestCase):
    def _src(self) -> str:
        self.assertTrue(_DIALOG.is_file(), f'找不到 {_DIALOG}')
        return _code(_DIALOG)

    def test_waiting_phase_explains_session_reuse(self) -> None:
        """等待授权时就该把「授权页沿用浏览器登录态」摆出来。"""
        src = self._src()
        self.assertIn(
            "t('addAccount.sessionReuseHint')", src,
            '弹窗没有显示 sessionReuseHint —— 用户仍要自己猜「登录超时」是怎么回事')

    def test_existing_account_is_detected_only_when_adding(self) -> None:
        """`updated` 且非重登 → 复用提示；重登本来就该是同一个号，不能误报。"""
        src = self._src()
        self.assertRegex(
            src, r'res\.updated\s*&&\s*!target\?\.uid',
            '没有用「updated 且不是重登」判定复用 —— 重登也会被误报成复用浏览器登录态')
        self.assertIn(
            "t('addAccount.sessionReuseNotice')", src,
            '认出来了却没告诉用户（sessionReuseNotice 没渲染）')

    def test_auto_close_is_suppressed_on_reuse(self) -> None:
        """复用时不能 1.6 秒就自动关窗，否则那句提示等于没写。"""
        src = self._src()
        self.assertRegex(
            src, r'if\s*\(\s*!reused\s*\)\s*\{\s*closeTimer\s*=\s*window\.setTimeout\(',
            '成功分支仍在无条件自动关闭 —— 复用提示一闪而过')
        self.assertIn('window.clearTimeout(closeTimer)', src, '关闭或切换授权时应取消自动关窗')
        self.assertNotRegex(
            src, r'(?<!\n)\n\s*window\.setTimeout\(\(\) => onOpenChange\(false\), 1600\);',
            '还留着一条无条件的自动关闭')

    def test_stale_link_is_hidden_and_retry_stays(self) -> None:
        """已经用过的那张链接要收起来（点回去又是「授权成功」页），并保留重新获取。"""
        src = self._src()
        self.assertIn(
            'authUrl && phase !== \'reviveFailed\' && !reuseNotice', src,
            '复用提示下仍显示旧链接 —— 点回去正是 issue #480 的那张「授权成功」页')
        self.assertIn(
            'phase === \'error\' || reuseNotice', src,
            '「重新获取」按钮没在复用提示下出现 —— 用户没有拿新链接的入口')

    def test_keys_present_in_every_locale(self) -> None:
        """文案要五种语言都有，且不能是空串 / 抄中文进英文。"""
        han = re.compile(r'[㐀-䶿一-鿿]')
        for loc in _LOCALES:
            data = json.loads((_LOCALES_DIR / f'{loc}.json').read_text(encoding='utf-8'))
            block = data.get('addAccount') or {}
            for key in _KEYS:
                val = block.get(key)
                self.assertIsInstance(val, str, f'{loc}.json 缺 addAccount.{key}')
                self.assertTrue(val.strip(), f'{loc}.json 的 addAccount.{key} 是空串')
                if loc == 'en':
                    self.assertIsNone(han.search(val),
                                      f'en.json 的 addAccount.{key} 夹了汉字')


if __name__ == '__main__':
    unittest.main()
