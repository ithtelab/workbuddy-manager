import test from 'node:test';
import assert from 'node:assert/strict';
import {chatProxyDisplay, shouldPollChatProxy} from './chat-proxy.ts';

test('pending save displays saved config target instead of stale runtime value', () => {
  const state = {
    available: true,
    inference_direct: false, // 运行期仍是旧的（走 socks）
    chat_uses_socks: true,
    effective_source: 'upstream',
    config_inference_direct: true, // 已保存“关闭”→ 直连
    pending_reload: true,
  };
  const view = chatProxyDisplay(state);
  assert.equal(view.checked, false, '开关应显示已保存的目标（关闭），而非旧运行期值');
  assert.equal(view.usesSocks, false);
  assert.equal(view.pending, true);
  assert.equal(view.showEnvOverride, false, 'pending 期间不误报环境变量覆盖');
  assert.equal(shouldPollChatProxy(state), true);
});

test('after reload completes runtime value wins and env override warning returns', () => {
  const committed = {
    available: true,
    inference_direct: true,
    chat_uses_socks: false,
    effective_source: 'upstream',
    config_inference_direct: true,
    pending_reload: false,
  };
  const view = chatProxyDisplay(committed);
  assert.equal(view.checked, false);
  assert.equal(view.pending, false);
  assert.equal(view.showEnvOverride, false);
  assert.equal(shouldPollChatProxy(committed), false);

  const overridden = {...committed, config_inference_direct: false, inference_direct: true};
  const warn = chatProxyDisplay(overridden);
  assert.equal(warn.pending, false);
  assert.equal(warn.showEnvOverride, true);
});

test('null/loading state stays unchecked and does not poll', () => {
  assert.deepEqual(chatProxyDisplay(null), {
    checked: false, usesSocks: null, pending: false, showEnvOverride: false,
  });
  assert.equal(shouldPollChatProxy(null), false);
});
