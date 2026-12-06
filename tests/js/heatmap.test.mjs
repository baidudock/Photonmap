/* 照片密度热力图：四引擎共用 canvas 实现，不依赖第三方热力库。
 *
 * 回归点：
 *   1. 纯函数 heatColor / heatDensity / heatPaint 不碰 DOM，node 可直接测；
 *   2. 密度随点的聚集增大、空场为 0、归一化到 [0,1]；
 *   3. mount 在工具列插一个按钮、监听走 adapter 契约并返回解绑；
 *   4. toggle 显隐 canvas、destroy 摘监听与节点，不留悬挂引用。
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.join(HERE, '..', '..');
const PHOTO_MAP_JS = path.join(ROOT, 'photonmap', 'templates', 'photo_map.js');

function stubEl(tag) {
  return {
    tagName: String(tag || 'div').toUpperCase(),
    className: '',
    style: {},
    children: [],
    textContent: '',
    title: '',
    type: '',
    parentNode: null,
    listeners: {},
    appendChild(child) { child.parentNode = this; this.children.push(child); return child; },
    removeChild(child) {
      const i = this.children.indexOf(child);
      if (i >= 0) this.children.splice(i, 1);
      child.parentNode = null;
      return child;
    },
    addEventListener(name, fn) { (this.listeners[name] ||= []).push(fn); },
    removeEventListener(name, fn) {
      this.listeners[name] = (this.listeners[name] || []).filter(f => f !== fn);
    },
    querySelector(selector) {
      return this.children.find(c => '.' + c.className === selector) || null;
    },
    getBoundingClientRect() { return { left: 0, top: 0, width: 400, height: 300 }; },
    getContext() { return null; },
    classList: {
      toggle() {}, add() {}, remove() {}
    }
  };
}

function loadPhotoMap() {
  const sandbox = { console, stubEl };
  vm.createContext(sandbox);
  vm.runInContext(
    'window = globalThis;' +
    'window.addEventListener = function () {};' +
    'window.removeEventListener = function () {};' +
    'document = {' +
    '  addEventListener() {},' +
    '  querySelector() { return null; },' +
    '  createElement(tag) { return stubEl(tag); },' +
    '  body: { appendChild() {}, removeChild() {} }' +
    '};',
    sandbox
  );
  vm.runInContext(fs.readFileSync(PHOTO_MAP_JS, 'utf8'), sandbox);
  return sandbox.PhotoMap;
}

/* ---------------------------------------------------------------- 纯函数 */

/* vm 沙箱里建的对象与测试文件的 Object 不是同一 realm，deepEqual 会因原型
   不同而失败；统一 JSON round-trip 再比（与项目其他 JS 测试同一约定）。 */
const plain = v => JSON.parse(JSON.stringify(v));

test('heatColor 在色标端点与中点插值，越界被钳制', () => {
  const pm = loadPhotoMap();
  assert.deepEqual(plain(pm.heatColor(0)), { r: 0, g: 0, b: 255, a: 0 });
  assert.deepEqual(plain(pm.heatColor(1)), { r: 255, g: 40, b: 0, a: 255 });
  assert.deepEqual(plain(pm.heatColor(0.5)), { r: 0, g: 255, b: 60, a: 160 });
  // 越界钳制到端点
  assert.deepEqual(plain(pm.heatColor(-3)), plain(pm.heatColor(0)));
  assert.deepEqual(plain(pm.heatColor(9)), plain(pm.heatColor(1)));
  // NaN 落在最低档
  assert.deepEqual(plain(pm.heatColor(NaN)), plain(pm.heatColor(0)));
});

test('heatDensity 空场全 0，单点归一到 1', () => {
  const pm = loadPhotoMap();
  const empty = pm.heatDensity([], 100, 100, 10, 20);
  assert.equal(empty.cols, 10);
  assert.equal(empty.rows, 10);
  assert.ok([...empty.values].every(v => v === 0));

  const one = pm.heatDensity([{ x: 50, y: 50 }], 100, 100, 10, 20);
  const max = Math.max(...one.values);
  assert.ok(Math.abs(max - 1) < 1e-9, `最大值应为 1，实际 ${max}`);
});

test('heatDensity 聚集点比离散点产生更高的峰值密度', () => {
  const pm = loadPhotoMap();
  const clustered = [
    { x: 50, y: 50 }, { x: 52, y: 48 }, { x: 49, y: 51 }, { x: 51, y: 49 }
  ];
  const spread = [
    { x: 10, y: 10 }, { x: 90, y: 10 }, { x: 10, y: 90 }, { x: 90, y: 90 }
  ];
  // 两者各自归一化后峰值都是 1，比较「非零格子数」：聚集的更集中。
  const a = pm.heatDensity(clustered, 100, 100, 10, 20);
  const b = pm.heatDensity(spread, 100, 100, 10, 20);
  const count = g => [...g.values].filter(v => v > 0.01).length;
  assert.ok(count(a) < count(b), '聚集点影响范围应更小');
});

test('heatDensity 忽略非法坐标点', () => {
  const pm = loadPhotoMap();
  const g = pm.heatDensity(
    [{ x: NaN, y: 50 }, { x: 50, y: 50 }, null, { x: 1, y: undefined }],
    100, 100, 10, 20
  );
  assert.ok([...g.values].some(v => v > 0), '至少有一个有效点');
});

test('heatPaint 把密度网格着色到 imageData，低密度区完全透明', () => {
  const pm = loadPhotoMap();
  const grid = pm.heatDensity([{ x: 50, y: 50 }], 100, 100, 10, 20);
  const image = { width: 100, height: 100, data: new Uint8ClampedArray(100 * 100 * 4) };
  pm.heatPaint(grid, image);
  // 中心不透明
  const center = (50 * 100 + 50) * 4;
  assert.ok(image.data[center + 3] > 0, '中心应可见');
  // 远处透明
  const far = (5 * 100 + 5) * 4;
  assert.equal(image.data[far + 3], 0, '远处应透明');
});

/* ---------------------------------------------------------------- mount 生命周期 */

function makeAdapter(state) {
  return {
    container: stubEl('div'),
    getZoom() { return 5; },
    toPixel(lat, lon) { return { x: (lon + 100) * 4, y: (lat + 100) * 4 }; },
    onZoomChange(cb) {
      state.zoomCbs.push(cb);
      return () => { state.zoomBound = false; };
    },
    onMove(cb) {
      state.moveCbs.push(cb);
      return () => { state.moveBound = false; };
    }
  };
}

test('mount 插入工具按钮并订阅两个 adapter 事件', () => {
  const pm = loadPhotoMap();
  const state = { zoomCbs: [], moveCbs: [], zoomBound: true, moveBound: true };
  const adapter = makeAdapter(state);
  const photos = [{ lat: 10, lon: 20 }, { lat: 11, lon: 21 }];
  const heat = pm.createHeatmap(adapter.container, adapter, () => photos);

  assert.equal(state.zoomCbs.length, 1);
  assert.equal(state.moveCbs.length, 1);
  assert.equal(heat.button.textContent, '热力');
  assert.equal(heat.button.className, 'pm-tool');
  // 按钮挂在共享工具列里，canvas 直接挂在容器上
  const tools = adapter.container.children.find(c => c.className === 'pm-map-tools');
  assert.ok(tools, '应建出工具列');
  assert.ok(tools.children.includes(heat.button));
  assert.ok(adapter.container.children.includes(heat.canvas));
});

test('toggle 显隐 canvas；无 getContext 时 show 不抛错', () => {
  const pm = loadPhotoMap();
  const state = { zoomCbs: [], moveCbs: [] };
  const adapter = makeAdapter(state);
  const heat = pm.createHeatmap(adapter.container, adapter, () => []);

  assert.equal(heat.visible, false);
  assert.equal(heat.canvas.style.display, 'none');
  assert.equal(heat.toggle(), true);
  assert.equal(heat.canvas.style.display, '');
  assert.equal(heat.toggle(), false);
  assert.equal(heat.canvas.style.display, 'none');
});

test('destroy 解绑监听并移除按钮与 canvas 节点', () => {
  const pm = loadPhotoMap();
  const state = { zoomCbs: [], moveCbs: [], zoomBound: true, moveBound: true };
  const adapter = makeAdapter(state);
  const heat = pm.createHeatmap(adapter.container, adapter, () => []);
  heat.show();

  const tools = adapter.container.children.find(c => c.className === 'pm-map-tools');
  heat.destroy();
  assert.equal(state.zoomBound, false, 'onZoomChange 的解绑函数应被调用');
  assert.equal(state.moveBound, false, 'onMove 的解绑函数应被调用');
  assert.equal(heat.button, null);
  assert.equal(heat.canvas, null);
  assert.equal(tools.children.length, 0, '工具列里的按钮应被摘掉');
  assert.ok(!adapter.container.children.some(c => c.className === 'pm-heatmap'),
            'canvas 节点应被移除');
});

test('getPhotos 用 getter：替换照片数组后 redraw 取到新数据', () => {
  const pm = loadPhotoMap();
  const state = { zoomCbs: [], moveCbs: [] };
  const adapter = makeAdapter(state);
  let photos = [{ lat: 10, lon: 20 }];
  const heat = pm.createHeatmap(adapter.container, adapter, () => photos);
  let seen = null;
  heat.redraw = function () { seen = this.getPhotos(); };
  photos = [{ lat: 30, lon: 40 }];
  heat.show();
  assert.equal(seen, photos, '应取到替换后的新数组，而非挂载时的引用');
});
