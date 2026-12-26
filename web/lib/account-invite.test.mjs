import assert from 'node:assert/strict';
import test from 'node:test';
import {inviteStorageKey, parseInviteLink, readInviteLink, writeInviteLink} from './account-invite.ts';

const admin = {username: 'root', role: 'admin'};
const account = {uid: 'one', realm: 'cn'};
const link = 'https://www.codebuddy.cn/fission/?inviteCode=Test1234';

test('只接受完整的官方邀请链接，不从账号或裸邀请码推导地址', () => {
  assert.equal(parseInviteLink('  ' + link + ' \n'), link);
  assert.equal(parseInviteLink(link.replace('/?', '?')), link.replace('/?', '?'));
  for (const raw of [
    null, '', 'Test1234', link.replace('https:', 'http:'), link.replace('www.', ''),
    link.replace('.cn/', '.cn.example.org/'), link.replace('www.', 'user@www.'),
    link.replace('/fission/', '/login/'), link.replace('/fission/', '/foo/../fission/'),
    link.replace('Test1234', ''), link + '&inviteCode=other', link + '&token=other',
    link + '#fragment', link + '?other=value', link + '/abc', link + '%2Ffoo',
    link + ' more', link + 'x'.repeat(65), link.replace('inviteCode', 'invite\nCode'),
  ]) assert.equal(parseInviteLink(raw), '');
});

test('只为有身份的国内版管理员生成键，区分部署路径、管理员与账号', () => {
  const key = inviteStorageKey('', admin, account);
  assert.ok(key);
  assert.equal(inviteStorageKey('', admin, {uid: 'one'}), key);
  assert.equal(inviteStorageKey('', null, account), null);
  assert.equal(inviteStorageKey('', {role: 'admin'}, account), null);
  assert.equal(inviteStorageKey('', admin, {uid: 123}), null);
  assert.equal(inviteStorageKey('', {...admin, role: 'viewer'}, account), null);
  assert.equal(inviteStorageKey('', {...admin, username: ''}, account), null);
  assert.equal(inviteStorageKey('', admin, {...account, uid: ' '}), null);
  assert.equal(inviteStorageKey('', admin, {...account, realm: 'global'}), null);
  assert.notEqual(inviteStorageKey('/team', admin, account), key);
  assert.notEqual(inviteStorageKey('', {...admin, username: 'admin'}, account), key);
  assert.notEqual(inviteStorageKey('', admin, {...account, uid: 'two'}), key);
  assert.notEqual(
    inviteStorageKey('/a.b', {...admin, username: 'c'}, account),
    inviteStorageKey('/a', {...admin, username: 'b.c'}, account),
  );
});

test('本地保存、覆盖和清除各自独立，非法输入不覆盖，读取时复核格式', (t) => {
  const data = new Map();
  globalThis.window = {localStorage: {
    getItem: (key) => data.get(key) ?? null,
    setItem: (key, value) => data.set(key, value),
    removeItem: (key) => data.delete(key),
  }};
  t.after(() => { delete globalThis.window; });
  const first = inviteStorageKey('', admin, account);
  const second = inviteStorageKey('', admin, {...account, uid: 'two'});
  assert.equal(readInviteLink(first), '');
  assert.equal(writeInviteLink(first, link), true);
  assert.equal(readInviteLink(first), link);
  assert.equal(readInviteLink(second), '');
  assert.equal(writeInviteLink(second, link + '2'), true);
  assert.equal(writeInviteLink(first, 'invalid'), false);
  assert.equal(writeInviteLink(first, ''), false);
  assert.equal(readInviteLink(first), link);
  assert.equal(writeInviteLink(first, link + '3'), true);
  assert.equal(readInviteLink(first), link + '3');
  assert.equal(writeInviteLink(first, null), true);
  assert.equal(data.has(first), false);
  assert.equal(readInviteLink(second), link + '2');
  data.set(second, 'other');
  assert.equal(readInviteLink(second), '');
});

test('浏览器禁止本地存储时能继续使用页面且不误报保存或清除成功', (t) => {
  globalThis.window = {get localStorage() { throw new Error('denied'); }};
  t.after(() => { delete globalThis.window; });
  const key = inviteStorageKey('', admin, account);
  assert.equal(readInviteLink(key), '');
  assert.equal(writeInviteLink(key, link), false);
  assert.equal(writeInviteLink(key, null), false);
});
