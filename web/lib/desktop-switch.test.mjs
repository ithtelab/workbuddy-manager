import assert from 'node:assert/strict';
import test from 'node:test';
import {desktopSwitchState} from './desktop-switch.ts';

const ready = {ok: true, configured: true, mounted: true, writable: true};

test('只读、未启用、探测中和探测失败均不显示桌面操作或告警', () => {
  assert.equal(desktopSwitchState(false, ready), null);
  assert.equal(desktopSwitchState(true, null), null);
  assert.equal(desktopSwitchState(true, {...ready, ok: false}), null);
  assert.equal(desktopSwitchState(true, {...ready, configured: false}), null);
  assert.equal(desktopSwitchState(true, {...ready, configured: false, mounted: false}), null);
});

test('明确启用失败时区分目录不存在、只读和部署方式', () => {
  for (const [deployment, setup] of Object.entries({
    docker: 'accounts.desktopSetupDocker',
    native: 'accounts.desktopSetupNative',
    windows: 'accounts.desktopSetupWindows',
  })) {
    const config = {...ready, deployment, writable: false};
    assert.deepEqual(desktopSwitchState(true, {...config, mounted: false}),
      {ready: false, setup, reason: 'accounts.desktopNotMounted'});
    assert.deepEqual(desktopSwitchState(true, config),
      {ready: false, setup, reason: 'accounts.desktopNotWritable'});
  }
});

test('旧后端只保留就绪的桌面操作，未就绪不打扰', () => {
  assert.deepEqual(desktopSwitchState(true, ready), {ready: true});
  const legacy = {ok: true, mounted: true, writable: true};
  assert.deepEqual(desktopSwitchState(true, legacy), {ready: true});
  assert.equal(desktopSwitchState(true, {...legacy, writable: false}), null);
  assert.deepEqual(desktopSwitchState(true, {...legacy, products: {cn: {current_uid: 'test'}}}, 'cn'),
    {ready: true});
});

test('单独挂载一个产品时，仅展示对应账号上的操作', () => {
  for (const realm of ['cn', 'global']) {
    const other = realm === 'cn' ? 'global' : 'cn';
    const status = {...ready, deployment: 'docker', products: {
      [realm]: {mounted: true, writable: true},
      [other]: {mounted: false, writable: false},
    }};
    assert.deepEqual(desktopSwitchState(true, status, realm), {ready: true});
    assert.equal(desktopSwitchState(true, status, other), null);
    status.products[other].mounted = true;
    assert.deepEqual(desktopSwitchState(true, status, other),
      {ready: false, reason: 'accounts.desktopNotWritable', setup: 'accounts.desktopSetupDocker'});
  }
});

test('登录态或备份无效时提示检查文件，不允许仅因目录可写而切换', () => {
  const status = {...ready, writable: false, products: {
    cn: {mounted: true, writable: false, invalid: true},
    global: {mounted: false, writable: false},
  }};
  const problem = {ready: false, reason: 'accounts.desktopInvalidSession', setup: null};
  assert.deepEqual(desktopSwitchState(true, status, 'cn'), problem);
  assert.deepEqual(desktopSwitchState(true, status), problem);
  assert.equal(desktopSwitchState(true, status, 'global'), null);
});
