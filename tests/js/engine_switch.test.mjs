/* 切引擎 Tab：点击当前已加载的 Tab 不重复重载 iframe；切到别的引擎正常换地址。 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SHELL = path.join(HERE, '..', '..', 'photonmap', 'templates', 'shell.js');
const SOURCE = fs.readFileSync(SHELL, 'utf8');

function loadSwitch(initialEngine, initialSrc) {
  const start = SOURCE.indexOf('function switchEngine(id) {');
  assert.ok(start >= 0);
  const end = SOURCE.indexOf('\n}\n', start);
  const code = SOURCE.slice(start, end + 3);
  const frame = { src: initialSrc };
  let refreshCount = 0;
  const context = vm.createContext({
    currentEngine: initialEngine,
    frame,
    engineSrc: (id) => '/map/' + id + '?x=1',
    refreshTabs: () => { refreshCount += 1; },
  });
  vm.runInContext(code, context);
  return {
    context,
    frame,
    get currentEngine() { return context.currentEngine; },
    get refreshCount() { return refreshCount; },
  };
}

test('点击当前已加载的 Tab 不重设 frame.src', () => {
  const env = loadSwitch('baidu', 'http://127.0.0.1:8765/map/baidu?x=1');
  vm.runInContext("switchEngine('baidu')", env.context);
  assert.equal(env.frame.src, 'http://127.0.0.1:8765/map/baidu?x=1');
  assert.equal(env.currentEngine, 'baidu');
  assert.equal(env.refreshCount, 1);
});

test('切换到其它引擎时正常更新 frame.src', () => {
  const env = loadSwitch('leaflet', 'http://127.0.0.1:8765/map/leaflet');
  vm.runInContext("switchEngine('baidu')", env.context);
  assert.equal(env.currentEngine, 'baidu');
  assert.equal(env.frame.src, '/map/baidu?x=1');
});

test('当前引擎但 frame.src 为空时仍会加载', () => {
  const env = loadSwitch('baidu', '');
  vm.runInContext("switchEngine('baidu')", env.context);
  assert.equal(env.frame.src, '/map/baidu?x=1');
});
