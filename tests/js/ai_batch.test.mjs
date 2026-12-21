/* 批量 AI 识别的前端交互（2026-12-19）。
 *
 * 服务端端点已有 Python 测试；这里验前端这一层：
 *   1. 识别前必须确认，且提示里说清「上传照片 + 会产生费用」
 *   2. 上限 30 张，超了不发请求
 *   3. 成功后拉新数据、toast 报数
 *   4. 部分失败仍然报成功数，并列出失败照片名
 *   5. 用户取消确认时不发请求
 *
 * 从真实源码抠 batchRecognize()，配最小 DOM/fetch 桩件跑。
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SHELL = path.join(HERE, '..', '..', 'photonmap', 'templates', 'shell.js');

function loadBatch({ pending, confirmAnswer = true, fetchImpl }) {
  const html = fs.readFileSync(SHELL, 'utf8');
  const start = html.indexOf('async function batchRecognize(keys, sourceLabel) {');
  const end = html.indexOf("locateSearch.addEventListener('keydown'", start);
  assert.ok(start > 0 && end > start, 'shell.js 里找不到 batchRecognize');
  const source = html.slice(start, end);

  const doc = {
    getElementById(id) {
      if (id === 'activity-text') return { textContent: '' };
      return null;
    },
  };
  const calls = { fetch: [], toasts: [], confirms: [], refreshes: 0 };
  const context = vm.createContext({
    console,
    document: doc,
    PENDING: pending,
    SESSION: 'test-session',
    window: {
      confirm(msg) { calls.confirms.push(msg); return confirmAnswer; },
    },
    PhotoMap: {
      toast(msg) { calls.toasts.push(msg); },
    },
    async refreshNow() { calls.refreshes += 1; },
    async fetch(url, opts) {
      calls.fetch.push({ url, body: JSON.parse(opts.body) });
      return fetchImpl(url, opts, calls);
    },
    setTimeout,
  });
  vm.runInContext(source, context);
  return {
    api: vm.runInContext('({ batchRecognize })', context),
    calls,
  };
}

const okResponse = (payload) => ({
  ok: true,
  json: async () => payload,
});

test('识别前确认，提示包含上传与费用', async () => {
  const pending = [{ key: 'k1', name: 'a.jpg' }];
  const { api, calls } = loadBatch({
    pending,
    fetchImpl: () => okResponse({ ok: true, succeeded: 1, failed: 0, results: [] }),
  });
  await api.batchRecognize(['k1'], '整组');
  assert.equal(calls.confirms.length, 1);
  assert.match(calls.confirms[0], /上传/);
  assert.match(calls.confirms[0], /费用/);
  assert.match(calls.confirms[0], /整组/);
});

test('用户取消确认时不发请求', async () => {
  const { api, calls } = loadBatch({
    pending: [{ key: 'k1', name: 'a.jpg' }],
    confirmAnswer: false,
    fetchImpl: () => { throw new Error('不该发请求'); },
  });
  await api.batchRecognize(['k1'], '整组');
  assert.equal(calls.fetch.length, 0);
  assert.equal(calls.confirms.length, 1);
});

test('超过 30 张直接拒绝，不发请求', async () => {
  const pending = Array.from({ length: 31 }, (_, i) => ({ key: `k${i}`, name: `${i}.jpg` }));
  const { api, calls } = loadBatch({
    pending,
    fetchImpl: () => { throw new Error('不该发请求'); },
  });
  await api.batchRecognize(pending.map((p) => p.key), '整组');
  assert.equal(calls.fetch.length, 0);
  assert.equal(calls.confirms.length, 0, '超限时不该弹确认框');
  assert.ok(calls.toasts.some((t) => /最多识别 30 张/.test(t)), calls.toasts);
});

test('成功后拉新数据并报成功数', async () => {
  const { api, calls } = loadBatch({
    pending: [{ key: 'k1', name: 'a.jpg' }, { key: 'k2', name: 'b.jpg' }],
    fetchImpl: () => okResponse({ ok: true, succeeded: 2, failed: 0, results: [] }),
  });
  await api.batchRecognize(['k1', 'k2'], '整组');
  assert.equal(calls.fetch.length, 1);
  assert.equal(calls.refreshes, 1);
  assert.ok(calls.toasts.some((t) => /2 张/.test(t)), calls.toasts);
});

test('部分失败仍报成功数，并列出失败的照片名', async () => {
  const { api, calls } = loadBatch({
    pending: [{ key: 'k1', name: 'a.jpg' }, { key: 'k2', name: 'b.jpg' }],
    fetchImpl: () => okResponse({
      ok: true,
      succeeded: 1,
      failed: 1,
      results: [
        { key: 'k1', name: 'a.jpg', ok: true },
        { key: 'k2', name: 'b.jpg', ok: false, error: '模型超时' },
      ],
    }),
  });
  await api.batchRecognize(['k1', 'k2'], '整组');
  assert.equal(calls.refreshes, 1);
  assert.ok(calls.toasts.some((t) => /1 张成功/.test(t) && /1 张失败/.test(t)), calls.toasts);
  assert.ok(calls.toasts.some((t) => /b\.jpg/.test(t)), calls.toasts);
});

test('全部失败时不拉新数据', async () => {
  const { api, calls } = loadBatch({
    pending: [{ key: 'k1', name: 'a.jpg' }],
    fetchImpl: () => okResponse({
      ok: true,
      succeeded: 0,
      failed: 1,
      results: [{ key: 'k1', name: 'a.jpg', ok: false, error: '超时' }],
    }),
  });
  await api.batchRecognize(['k1'], '整组');
  assert.equal(calls.refreshes, 0);
  assert.ok(calls.toasts.some((t) => /0 张成功/.test(t)), calls.toasts);
});

test('请求体带上 session 与去重后的 keys', async () => {
  const { api, calls } = loadBatch({
    pending: [{ key: 'k1', name: 'a.jpg' }],
    fetchImpl: () => okResponse({ ok: true, succeeded: 0, failed: 0, results: [] }),
  });
  await api.batchRecognize(['k1'], '整组');
  assert.equal(calls.fetch[0].url, '/api/ai/locate-batch');
  assert.equal(calls.fetch[0].body.session, 'test-session');
  assert.deepEqual(calls.fetch[0].body.keys, ['k1']);
});
