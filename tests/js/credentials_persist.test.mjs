/* 设置里「保存并应用」地图密钥：同时写 localStorage 与服务端 launcher.json。
 *
 * 从真实 shell.js 抠出 saveMapCredentials，用最小 DOM/fetch 桩件验证。
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SHELL = path.join(HERE, '..', '..', 'photonmap', 'templates', 'shell.js');

function loadSaver({ fetchImpl } = {}) {
  const code = fs.readFileSync(SHELL, 'utf8');
  const start = code.indexOf('async function saveMapCredentials()');
  const end = code.indexOf('/* ------------------------------------------------- 定位数据备份 / 恢复 */', start);
  assert.ok(start > 0 && end > start, 'shell.js 里找不到 saveMapCredentials');

  const values = { 'key-baidu': '  ak-new  ', 'key-amap-js': ' amap-new ', 'key-amap-js-code': ' code-new ' };
  const hints = { textContent: '' };
  const stored = {};
  const fetchCalls = [];
  let refreshCount = 0;
  const context = vm.createContext({
    console,
    document: {
      getElementById(id) {
        if (id === 'settings-hint') return hints;
        return { value: values[id] || '', addEventListener() {} };
      },
    },
    SESSION: 'sess-cred',
    SERVER_KEYS: { baidu: '', amap_js_key: '', amap_js_code: '' },
    ENGINES: [
      { id: 'baidu', available: false, option: ['ak'], required: ['ak'] },
      { id: 'amap-js', available: false, option: ['amap_js_key', 'amap_js_code'], required: ['amap_js_key'] },
    ],
    currentEngine: 'baidu',
    frame: { src: '' },
    settingsHint: hints,
    engineSrc(id) { return '/map/' + id + '?ak=' + encodeURIComponent(stored.ak || ''); },
    storeKey(name, value) { stored[name] = value || ''; },
    credential(name) { return stored[name] || ''; },
    refreshTabs() { refreshCount += 1; },
    async fetch(url, opts) {
      fetchCalls.push({ url, opts, body: opts && opts.body ? JSON.parse(opts.body) : null });
      if (fetchImpl) return fetchImpl(url, opts);
      return { ok: true, status: 200 };
    },
    setTimeout() { return 0; },
  });
  vm.runInContext(code.slice(start, end), context);
  return { context, stored, hints, fetchCalls, getRefreshCount: () => refreshCount };
}

test('保存密钥：trim 后写 localStorage、SERVER_KEYS 与服务端 /api/credentials', async () => {
  const t = loadSaver();
  await t.context.saveMapCredentials();

  assert.deepEqual(JSON.parse(JSON.stringify(t.stored)), {
    ak: 'ak-new', amap_js_key: 'amap-new', amap_js_code: 'code-new',
  });
  assert.equal(t.context.SERVER_KEYS.baidu, 'ak-new');
  assert.equal(t.context.SERVER_KEYS.amap_js_key, 'amap-new');
  assert.equal(t.context.SERVER_KEYS.amap_js_code, 'code-new');
  assert.equal(t.getRefreshCount(), 1);
  assert.match(t.context.frame.src, /\/map\/baidu\?ak=ak-new/);

  assert.equal(t.fetchCalls.length, 1);
  const call = t.fetchCalls[0];
  assert.equal(call.url, '/api/credentials');
  assert.equal(call.opts.method, 'POST');
  assert.equal(call.opts.headers['Content-Type'], 'application/json');
  assert.deepEqual(call.body, {
    session: 'sess-cred',
    credentials: { ak: 'ak-new', amap_js_key: 'amap-new', amap_js_code: 'code-new' },
  });
  assert.match(t.hints.textContent, /重启后也会保留/);
});

test('配置文件写入失败：页面内已生效，并如实提示重启可能要重填', async () => {
  const t = loadSaver({
    fetchImpl: async () => ({ ok: false, status: 500 }),
  });
  await t.context.saveMapCredentials();

  assert.equal(t.stored.ak, 'ak-new');
  assert.equal(t.context.SERVER_KEYS.baidu, 'ak-new');
  assert.match(t.hints.textContent, /写入配置文件失败/);
});
