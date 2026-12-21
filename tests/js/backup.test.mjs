/* 定位数据备份 / 恢复的前端交互（2026-12-21）。
 *
 * 服务端端点已有 Python 测试；这里验前端这一层：
 *   1. 导出从 /api/location-backup 拉数据并生成带日期的 JSON 文件
 *   2. 恢复必须选文件、必须认得备份格式，否则不发请求
 *   3. 请求体带 session 与 overwrite（覆盖是显式勾选，默认不勾）
 *   4. 勾选覆盖时要确认，取消不发请求
 *   5. 结果里恢复/跳过/找不到的条数都要报给用户
 *
 * 从真实源码抠出整段备份逻辑，配最小 DOM/fetch 桩件跑。
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SHELL = path.join(HERE, '..', '..', 'photonmap', 'templates', 'shell.js');

const BACKUP = {
  format: 'photonmap-location-backup',
  version: 1,
  created_at: '2026-12-21T00:00:00+00:00',
  count: 2,
  entries: [
    { rel: 'no_gps.jpg', name: 'no_gps.jpg', lat: 30.2, lon: 120.1, source: 'manual' },
    { rel: 'trip/a.jpg', name: 'a.jpg', lat: 31.2, lon: 121.4, source: 'manual' },
  ],
};

function loadBackup({
  confirmAnswer = true,
  fetchImpl,
  fileText = JSON.stringify(BACKUP),
  checked = false,
} = {}) {
  const html = fs.readFileSync(SHELL, 'utf8');
  const start = html.indexOf('/* ------------------------------------------------- 定位数据备份 / 恢复 */');
  const end = html.indexOf('/* ---------------------------------------------------------------- 地址搜索 */', start);
  assert.ok(start > 0 && end > start, 'shell.js 里找不到备份那段');
  const source = html.slice(start, end);

  const calls = {
    fetch: [], downloads: [], toasts: [], confirms: [], refreshes: 0,
    revoked: [], appended: [],
  };
  const listeners = {};
  const els = {};
  function el(id) {
    if (!els[id]) {
      els[id] = {
        id, textContent: '', disabled: false, checked: false, files: [],
        addEventListener(ev, fn) { listeners[id + ':' + ev] = fn; },
        remove() {}, click() { calls.downloads.push(this.download); },
      };
    }
    return els[id];
  }
  if (fileText !== null) {
    el('backup-restore-file').files = [{ text: async () => fileText }];
  }
  el('backup-overwrite').checked = checked;

  const document = {
    getElementById: el,
    createElement(tag) {
      return {
        tagName: tag, href: '', download: '',
        remove() {}, click() { calls.downloads.push(this.download); },
      };
    },
    body: { appendChild(node) { calls.appended.push(node); } },
  };

  const context = vm.createContext({
    console,
    document,
    SESSION: 'test-session',
    window: { confirm(msg) { calls.confirms.push(msg); return confirmAnswer; } },
    PhotoMap: { toast(msg) { calls.toasts.push(msg); } },
    async refreshNow() { calls.refreshes += 1; },
    async fetch(url, opts) {
      calls.fetch.push({ url, opts, body: opts && opts.body ? JSON.parse(opts.body) : null });
      return fetchImpl(url, opts, calls);
    },
    Blob: class {
      constructor(parts, opts) { this.parts = parts; this.type = opts && opts.type; }
    },
    URL: {
      createObjectURL() { return 'blob:test'; },
      revokeObjectURL(url) { calls.revoked.push(url); },
    },
    setTimeout,
  });
  vm.runInContext(source, context);
  return { els, calls, click: (id, ev) => listeners[id + ':' + ev] };
}

const okResponse = (payload) => ({ ok: true, json: async () => payload });
const RESULT = {
  ok: true, restored: 1, skipped: 1, missing: 0, ambiguous: 0, invalid: 0,
  details: [],
};

test('导出：拉备份并生成带日期的 JSON 文件', async () => {
  const { els, calls, click } = loadBackup({
    fetchImpl: () => okResponse(BACKUP),
  });
  await click('backup-export', 'click')();
  assert.equal(calls.fetch.length, 1);
  assert.equal(calls.fetch[0].url, '/api/location-backup');
  assert.equal(calls.downloads.length, 1);
  assert.match(calls.downloads[0], /^photonmap-location-backup-\d{8}\.json$/);
  assert.match(els['backup-hint'].textContent, /已导出 2 条/);
  assert.match(calls.toasts[0], /2 条/);
  assert.equal(els['backup-export'].disabled, false);
});

test('导出失败时给出提示、不下载', async () => {
  const { els, calls, click } = loadBackup({
    fetchImpl: () => ({ ok: false, status: 500 }),
  });
  await click('backup-export', 'click')();
  assert.equal(calls.downloads.length, 0);
  assert.match(els['backup-hint'].textContent, /导出失败/);
});

test('恢复没选文件时直接提示，不发请求', async () => {
  const { els, calls, click } = loadBackup({
    fileText: null,
    fetchImpl: () => { throw new Error('不该发请求'); },
  });
  await click('backup-restore', 'click')();
  assert.equal(calls.fetch.length, 0);
  assert.match(els['backup-hint'].textContent, /请先选择备份文件/);
});

test('恢复会校验备份格式，随便一个 JSON 不发请求', async () => {
  const { els, calls, click } = loadBackup({
    fileText: '{"foo":"bar"}',
    fetchImpl: () => { throw new Error('不该发请求'); },
  });
  await click('backup-restore', 'click')();
  assert.equal(calls.fetch.length, 0);
  assert.match(els['backup-hint'].textContent, /不是 PhotonMap 定位备份文件/);
});

test('恢复：请求体带 session 与备份内容，默认不带 overwrite', async () => {
  const { els, calls, click } = loadBackup({
    fetchImpl: () => okResponse(RESULT),
  });
  await click('backup-restore', 'click')();
  assert.equal(calls.fetch.length, 1);
  const sent = calls.fetch[0];
  assert.equal(sent.url, '/api/location-backup/restore');
  assert.equal(sent.opts.method, 'POST');
  assert.equal(sent.body.session, 'test-session');
  assert.equal(sent.body.format, 'photonmap-location-backup');
  assert.equal(sent.body.entries.length, 2);
  assert.equal(sent.body.overwrite, false);
  assert.match(els['backup-hint'].textContent, /恢复 1 条/);
  assert.equal(calls.refreshes, 1);
  assert.equal(els['backup-restore'].disabled, false);
});

test('勾选覆盖时先确认，取消则不发请求', async () => {
  const { calls, click } = loadBackup({
    checked: true,
    confirmAnswer: false,
    fetchImpl: () => { throw new Error('不该发请求'); },
  });
  await click('backup-restore', 'click')();
  assert.equal(calls.confirms.length, 1);
  assert.match(calls.confirms[0], /覆盖/);
  assert.equal(calls.fetch.length, 0);
});

test('确认覆盖后 overwrite 为 true', async () => {
  const { calls, click } = loadBackup({
    checked: true,
    fetchImpl: () => okResponse(RESULT),
  });
  await click('backup-restore', 'click')();
  assert.equal(calls.confirms.length, 1);
  assert.equal(calls.fetch[0].body.overwrite, true);
});

test('结果里跳过/找不到/不合法都要报出来', async () => {
  const { els, click } = loadBackup({
    fetchImpl: () => okResponse({
      ok: true, restored: 1, skipped: 2, missing: 3, ambiguous: 4, invalid: 5,
      details: [],
    }),
  });
  await click('backup-restore', 'click')();
  const text = els['backup-hint'].textContent;
  assert.match(text, /恢复 1 条/);
  assert.match(text, /跳过已有 2 条/);
  assert.match(text, /找不到 3 条/);
  assert.match(text, /匹配不唯一 4 条/);
  assert.match(text, /不合法 5 条/);
});
