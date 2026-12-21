/**
 * 整页滚动条可见性的回归测试（#549）。
 *
 * 站点用的是文档级滚动（没有内部滚动容器），视口滚动条是唯一的右侧滚动条。
 * `web/app/layout.tsx` 曾给 <html> 与 <body> 都挂上 `hide-scrollbar`，
 * 把这根滚动条彻底隐藏（页面仍可滚轮滚动，但看不出位置、也无法拖动）。
 *
 * 这里钉住两件事：
 *   1. 文档根的 <html>/<body> 使用带可见细滚动条的 `scroll-slim`，而不是 `hide-scrollbar`；
 *   2. `globals.css` 确实定义了 `.scroll-slim` 的滚动条样式，避免类名拼错后静默失效。
 *
 * 跑法：`node --test web/lib/page-scrollbar.test.mjs`
 */
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';

const layout = readFileSync(new URL('../app/layout.tsx', import.meta.url), 'utf8');
const globals = readFileSync(new URL('../app/globals.css', import.meta.url), 'utf8');

function openingTag(source, tag) {
  const match = source.match(new RegExp(`<${tag}\\b[\\s\\S]*?>`));
  assert.ok(match, `layout.tsx 中应存在 <${tag}> 开标签`);
  return match[0];
}

for (const tag of ['html', 'body']) {
  test(`<${tag}> 文档根保留可见细滚动条（scroll-slim），不使用 hide-scrollbar`, () => {
    const openTag = openingTag(layout, tag);
    assert.match(
      openTag,
      /scroll-slim/,
      `<${tag}> 应使用仓库既有的 scroll-slim 细滚动条类`,
    );
    assert.doesNotMatch(
      openTag,
      /hide-scrollbar/,
      `<${tag}> 不应再挂 hide-scrollbar，否则文档级滚动条会被 display:none 隐藏（#549）`,
    );
  });
}

test('globals.css 为 scroll-slim 提供了可见的滚动条样式', () => {
  assert.match(globals, /\.scroll-slim\s*\{/, '应定义 .scroll-slim 基础样式');
  assert.match(
    globals,
    /\.scroll-slim::-webkit-scrollbar\s*\{[^}]*width\s*:/,
    '.scroll-slim::-webkit-scrollbar 应给出宽度，保证 WebKit 内核下可见',
  );
});
