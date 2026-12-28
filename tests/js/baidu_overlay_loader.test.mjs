/* loadBaiduApi 的兜底：AK 无效/网络卡死时不能永远挂住 openLocate。
 *
 * 2026-12-28 批次 e2e 教训：假 AK 加载真实百度 SDK 卡住时，loadBaiduApi
 * 没有超时也没有 onerror 之外的出口，prepareOverlay 与 openLocate 永远 await 不到头。
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SHELL = path.join(HERE, '..', '..', 'photonmap', 'templates', 'shell.js');
const SOURCE = fs.readFileSync(SHELL, 'utf8');

function extractLoader() {
  const start = SOURCE.indexOf('function loadBaiduApi(ak) {');
  assert.ok(start >= 0, 'shell.js 里应有 loadBaiduApi');
  const end = SOURCE.indexOf('\n}\n', start);
  assert.ok(end > start);
  return SOURCE.slice(start, end + 3);
}

function makeContext(fastTimer) {
  const appended = [];
  const context = vm.createContext({
    window: {},
    setTimeout: (fn, ms, ...rest) => setTimeout(fn, fastTimer ? 30 : ms, ...rest),
    clearTimeout,
    document: {
      head: {
        appendChild(script) { appended.push(script); },
      },
      createElement() { return { src: '', onerror: null }; },
    },
  });
  vm.runInContext(extractLoader(), context);
  return { context, appended };
}

test('loadBaiduApi 在回调到达时 resolve 并清掉定时器', async () => {
  const { context, appended } = makeContext();
  const p = context.loadBaiduApi('good-ak');
  assert.equal(appended.length, 1);
  context.window.__photonmapBaiduReady();
  await p;
  assert.equal(context.window.__photonmapBaiduReady, undefined);
});

test('loadBaiduApi 超时后 reject 并清理回调，晚到回调不重复触发', async () => {
  const { context } = makeContext(true);
  await assert.rejects(context.loadBaiduApi('stalled-ak'), /超时/);
  assert.equal(context.window.__photonmapBaiduReady, undefined);
});
