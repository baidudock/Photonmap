/* 轮询的数据代号短路（2026-12-21）。
 *
 * 老协议每轮上传整个 {key: 摘要}（5000 张约 210KB），服务端还要重算后
 * 把整份摘要回传。现在内容没变时只发一个 token、只收一句「没变」。
 *
 * 从真实源码抠 refreshNow()，配最小桩件验：
 *   1. 首次仍走全量（不带 known 也不带 if_token）
 *   2. 之后无变化时只发 if_token，不动列表、不重画
 *   3. 短路响应里版本变了仍要重算分组
 *   4. 代号对不上时立刻用已有摘要补拉一次，不等下一轮
 *   5. 老协议（带 known）随时可用，行为不变
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SHELL = path.join(HERE, '..', '..', 'photonmap', 'templates', 'shell.js');

const FULL = {
  version: 7,
  token: 42,
  session: 's',
  system: 'wgs84',
  photos: [{ key: 'a', name: 'a.jpg', status: 'located' }],
  pending: [],
  changed: [],
  removed: [],
  digests: { a: 'deadbeef' },
};

function loadRefresh(responses, initial = {}) {
  const html = fs.readFileSync(SHELL, 'utf8');
  const start = html.indexOf('async function refreshNow(skipTokenCheck) {');
  const end = html.indexOf('/* 把变更的行并进现有的照片列表。', start);
  assert.ok(start > 0 && end > start, 'shell.js 里找不到 refreshNow');
  const source = html.slice(start, end);

  const calls = { fetch: [], applyPhotos: 0, loadGroups: 0, applyChanged: [] };
  const queue = [...responses];
  const context = vm.createContext({
    console,
    async fetch(url, opts) {
      calls.fetch.push({ url, body: JSON.parse(opts.body) });
      if (!queue.length) throw new Error('桩件没有更多响应了');
      const payload = queue.shift();
      return { ok: true, json: async () => payload };
    },
    async applyPhotos() { calls.applyPhotos += 1; },
    async loadGroups() { calls.loadGroups += 1; },
    applyChanged(changed, removed) { calls.applyChanged.push({ changed, removed }); },
    setTimeout,
  });
  /* 变量声明一起塞进 vm：refreshNow 用的是模块级 let，抠出来后得给等价物 */
  vm.runInContext(
    'var knownDigests = null; var knownToken = null;' +
    ' var PHOTO_SYSTEM = "wgs84"; var version = -1;',
    context
  );
  vm.runInContext(source, context);
  if (initial.knownDigests !== undefined) {
    vm.runInContext('knownDigests = ' + JSON.stringify(initial.knownDigests), context);
  }
  if (initial.knownToken !== undefined) {
    vm.runInContext('knownToken = ' + JSON.stringify(initial.knownToken), context);
  }
  if (initial.version !== undefined) {
    vm.runInContext('version = ' + JSON.stringify(initial.version), context);
  }
  return {
    calls,
    context,
    refreshNow: vm.runInContext('refreshNow', context),
    state: () => vm.runInContext(
      '({ knownDigests, knownToken, version, PHOTO_SYSTEM })', context
    ),
  };
}

test('首次拉取走全量，不带 known 也不带 if_token', async () => {
  const r = loadRefresh([FULL]);
  await r.refreshNow();
  assert.equal(r.calls.fetch.length, 1);
  assert.deepEqual(r.calls.fetch[0].body, { system: 'wgs84' });
  assert.equal(r.calls.applyPhotos, 1);
  assert.deepEqual(r.state().knownDigests, FULL.digests);
  assert.equal(r.state().knownToken, 42);
  assert.equal(r.state().version, 7);
});

test('无变化时只发 if_token，不传摘要字典', async () => {
  const r = loadRefresh(
    [{ unchanged: true, token_mismatch: false, version: 7, token: 42,
       session: 's', system: 'wgs84' }],
    { knownDigests: FULL.digests, knownToken: 42, version: 7 }
  );
  await r.refreshNow();
  assert.equal(r.calls.fetch.length, 1);
  assert.deepEqual(r.calls.fetch[0].body, { if_token: 42, system: 'wgs84' });
  /* vm 里造的对象原型与宿主不同，deepEqual 会误报 —— 序列化后比值 */
  assert.equal(
    JSON.stringify(r.state().knownDigests), JSON.stringify(FULL.digests),
    '摘要字典不能被短路响应清掉'
  );
  assert.equal(r.calls.applyPhotos, 0);
  assert.equal(r.calls.loadGroups, 0);
  assert.equal(r.state().knownToken, 42);
});

test('短路时版本变了仍要重算分组', async () => {
  const r = loadRefresh(
    [{ unchanged: true, token_mismatch: false, version: 8, token: 42,
       session: 's', system: 'wgs84' }],
    { knownDigests: FULL.digests, knownToken: 42, version: 7 }
  );
  await r.refreshNow();
  assert.equal(r.calls.loadGroups, 1);
  assert.equal(r.state().version, 8);
  assert.equal(r.calls.applyPhotos, 0);
});

test('代号对不上时立刻用已有摘要补拉，不等下一轮', async () => {
  const delta = {
    version: 8, token: 43, session: 's', system: 'wgs84',
    changed: [{ key: 'a', name: 'a.jpg', status: 'located', digest: 'new' }],
    removed: [],
    digests: { a: 'new' },
  };
  const r = loadRefresh(
    [{ token_mismatch: true, unchanged: false, version: 8, token: 43,
       session: 's', system: 'wgs84' }, delta],
    { knownDigests: FULL.digests, knownToken: 42, version: 7 }
  );
  await r.refreshNow();
  assert.equal(r.calls.fetch.length, 2, '应当是短路 + 立刻补拉，共两次');
  assert.deepEqual(r.calls.fetch[0].body, { if_token: 42, system: 'wgs84' });
  assert.deepEqual(r.calls.fetch[1].body, { known: FULL.digests, system: 'wgs84' });
  assert.equal(r.calls.applyChanged.length, 1);
  assert.equal(r.calls.applyPhotos, 1);
  assert.equal(r.state().knownToken, 43);
  assert.equal(JSON.stringify(r.state().knownDigests), JSON.stringify(delta.digests));
});

test('老协议（显式跳过短路）随时可用', async () => {
  const delta = {
    version: 7, token: 42, session: 's', system: 'wgs84',
    changed: [], removed: [], digests: FULL.digests,
  };
  const r = loadRefresh(
    [delta],
    { knownDigests: FULL.digests, knownToken: 42, version: 7 }
  );
  await r.refreshNow(true);
  assert.equal(r.calls.fetch.length, 1);
  assert.deepEqual(r.calls.fetch[0].body, { known: FULL.digests, system: 'wgs84' });
});

test('没有摘要字典时不短路，走全量', async () => {
  const r = loadRefresh([FULL], { knownToken: 42 });
  await r.refreshNow();
  assert.deepEqual(r.calls.fetch[0].body, { system: 'wgs84' });
});
