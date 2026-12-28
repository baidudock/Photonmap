/* 百度页轮询减负：if_token 没变时只收轻量响应、不重画；变了才拉全量刷新。 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const TPL = path.join(HERE, '..', '..', 'photonmap', 'templates', 'baidu_maps.html');
const SOURCE = fs.readFileSync(TPL, 'utf8').replace(/\r\n/g, '\n');

function buildPoll(responses) {
  const start = SOURCE.indexOf('let knownToken =');
  assert.ok(start >= 0, 'baidu_maps.html 应有 knownToken 声明');
  const end = SOURCE.indexOf('\napplyPhotos(PHOTOS, PENDING);', start);
  assert.ok(end > start);
  const code = SOURCE.slice(start, end);

  const calls = [];
  const applied = [];
  const context = vm.createContext({
    COORD_SYSTEM: 'bd09',
    version: 5,
    POLL_MS: 2000,
    applyPhotos: (photos, pending) => { applied.push([photos, pending]); },
    setTimeout: () => 1, // 不自动排下一轮，测试手动 await poll()
    fetch: async (url, opts) => {
      calls.push({ url, opts });
      const next = responses.shift();
      return {
        json: async () => next,
      };
    },
  });
  // 模板里 knownToken 由 Jinja 渲染；把那一行替换成给定初始 token
  const runnable = code.replace(
    /let knownToken = [^;]+;/,
    'let knownToken = 42;'
  );
  vm.runInContext(runnable, context);
  return { context, calls, applied };
}

test('token 未变化时只请求 delta 短路，不拉全量也不重画', async () => {
  const env = buildPoll([{ unchanged: true, token_mismatch: false, version: 5, token: 42 }]);
  await env.context.poll();
  assert.equal(env.calls.length, 1);
  assert.equal(env.calls[0].url, '/api/photos/delta');
  assert.equal(JSON.parse(env.calls[0].opts.body).if_token, 42);
  assert.equal(env.applied.length, 0);
});

test('token_mismatch（含 version 不变的内容更新）时拉一次全量重画', async () => {
  const env = buildPoll([
    { unchanged: false, token_mismatch: true, version: 5, token: 99 },
    { version: 5, photos: [{ key: 'k1' }], pending: [] },
  ]);
  await env.context.poll();
  assert.equal(env.calls.length, 2);
  assert.equal(env.calls[1].url, '/api/photos?system=bd09');
  assert.equal(env.applied.length, 1);
  assert.equal(env.applied[0][0][0].key, 'k1');
  // 更新后的 knownToken 已推进，下一轮继续短路
  const known = vm.runInContext('knownToken', env.context);
  assert.equal(known, 99);
});
