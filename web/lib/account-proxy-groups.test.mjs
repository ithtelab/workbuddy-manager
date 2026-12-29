import assert from 'node:assert/strict';
import {test} from 'node:test';
import {groupAccountProxies} from './account-proxy-groups.ts';

test('account proxy groups preserve the route list with an older panel or no successful probes', () => {
  assert.deepEqual(groupAccountProxies([]), []);
  assert.deepEqual(groupAccountProxies(['b', 'a']), [{region: '', names: ['b', 'a']}]);
});

test('group by observed exit, keep exact route names and exclude stale entries', () => {
  const routes = Object.freeze(['unknown', 'work', 'travel', 'two', 'next']);
  const metadata = Object.freeze({work: 'jp', two: 'JP', next: ' US ', travel: 'France', gone: 'HK'});
  assert.deepEqual(groupAccountProxies(routes, metadata), [
    {region: 'France', names: ['travel']},
    {region: 'JP', names: ['work', 'two']},
    {region: 'US', names: ['next']},
    {region: '', names: ['unknown']},
  ]);
});

test('special names never read inherited region values or modify objects', () => {
  const regions = JSON.parse('{"__proto__":"AU","invalid":42}');
  assert.deepEqual(groupAccountProxies(['constructor', 'invalid', '__proto__', 'toString'], regions), [
    {region: 'AU', names: ['__proto__']},
    {region: '', names: ['constructor', 'invalid', 'toString']},
  ]);
});
