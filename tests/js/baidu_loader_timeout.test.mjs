/* 百度 SDK 加载器超时恢复：15 秒超时后晚到的 initBaidu 仍要初始化地图。
 *
 * 回归点（2026-12-28 实测）：慢网络下 getscript 超过 15 秒才回来，
 * 旧加载器把 done 置 true 锁死，导致页面上 BMap.Map 已存在，
 * 地图却永远不初始化（0 标记、0 角标，只剩超时警告）。
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const TPL = path.join(HERE, '..', '..', 'photonmap', 'templates', 'baidu_maps.html');

function loadLoader() {
  const html = fs.readFileSync(TPL, 'utf8');
  const marker = '/* ---- SDK 异步加载器（就绪后自动调用 window._pmOnBaiduReady） ---- */';
  const start = html.indexOf(marker);
  const end = html.indexOf('</script>', start);
  assert.ok(start > 0 && end > start, '找不到百度加载器脚本块');
  const source = html.slice(start, end).replace('"{{ options.ak }}"', '"test-ak"');

  const els = {};
  const appendedScripts = [];
  const removedNodes = [];
  const timers = [];
  const readyCalls = [];

  function makeEl(tag) {
    const el = {
      tagName: tag,
      _id: '',
      textContent: '',
      style: {},
      classes: [],
      classList: { add(c) { if (!el.classes.includes(c)) el.classes.push(c); } },
      parentNode: {
        removeChild(node) {
          removedNodes.push(node);
          for (const k of Object.keys(els)) if (els[k] === node) delete els[k];
        },
      },
    };
    Object.defineProperty(el, 'id', {
      get() { return el._id; },
      set(v) { el._id = v; els[v] = el; },
    });
    return el;
  }

  const loading = makeEl('div');
  loading.id = 'pm-loading';

  const context = {
    console,
    document: {
      createElement(tag) {
        const el = makeEl(tag);
        if (tag === 'script') appendedScripts.push(el);
        return el;
      },
      getElementById(id) { return els[id] || null; },
      head: {
        appendChild(node) {
          /* script 标签不是通过 createElement 回调 append 的普通 div，
             但 loader 里的 script 也是 createElement('script') 建的 */
          if (appendedScripts.indexOf(node) < 0) appendedScripts.push(node);
        },
      },
      body: { insertBefore(node) { els[node.id] = node; } },
      firstChild: null,
    },
    setTimeout(fn, ms) {
      const t = { fn, ms, cleared: false };
      timers.push(t);
      return t;
    },
    clearTimeout(t) { if (t) t.cleared = true; },
  };
  vm.createContext(context);
  context.window = context;
  context.window._pmOnBaiduReady = function () { readyCalls.push(1); };
  vm.runInContext(source, context);
  return { context, els, timers, readyCalls, removedNodes, appendedScripts, loading };
}

test('15 秒超时只提示警告，SDK 晚到回调后撤掉警告并初始化一次', () => {
  const t = loadLoader();
  assert.equal(t.appendedScripts.length, 1);
  assert.equal(t.timers.length, 1);
  assert.equal(t.timers[0].ms, 15000);

  // 15 秒到：SDK 还没回调
  t.timers[0].fn();
  assert.equal(t.readyCalls.length, 0, '超时时不能提前初始化');
  assert.match(t.els.warn.textContent, /加载超时/);
  assert.ok(t.loading.classes.includes('hidden'), '超时时收起加载占位');

  // 第 20 秒 SDK 终于加载完并回调 initBaidu
  t.context.window.initBaidu();
  assert.equal(t.readyCalls.length, 1, '晚到的 initBaidu 必须把地图初始化起来');
  assert.equal(t.els.warn, undefined, '就绪后必须撤掉超时警告');
  assert.ok(t.removedNodes.length === 1, '警告节点从 DOM 移除');

  // 万一回调重复触发也不重复初始化
  t.context.window.initBaidu();
  assert.equal(t.readyCalls.length, 1);
});

test('15 秒内正常回调：初始化一次并清掉超时定时器', () => {
  const t = loadLoader();
  t.context.window.initBaidu();
  assert.equal(t.readyCalls.length, 1);
  assert.equal(t.timers[0].cleared, true);
  assert.equal(t.els.warn, undefined);
});
