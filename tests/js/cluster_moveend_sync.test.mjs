/* 懒加载下平移/程序跳转后的标记补齐与角标一致性。
 *
 * 真实复现（2026-12-28 百度真实数据）：
 *   在低 zoom 处只建了视口内一部分簇的代表标记；随后平移或 centerAndZoom
 *   到另一个街区，onMove 只跑 syncBadges()，不给新进入视口的簇建标记 ——
 *   屏幕上出现「只有数字、没有照片缩略图」的角标。
 *
 * 验证三点：
 *   1. 代表标记尚未建立（lazy）时，syncBadges 绝不画孤立数字角标；
 *   2. adapter 提供 onMoveEnd 时，平移结束触发 update()：新进入视口的簇
 *      补建代表标记并显示角标，离开视口的旧标记被回收；
 *   3. destroy() 会解绑 onMoveEnd 监听，不泄漏回调。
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
    appendChild(child) { this.children.push(child); return child; },
    removeChild(child) {
      const i = this.children.indexOf(child);
      if (i >= 0) this.children.splice(i, 1);
      return child;
    },
    addEventListener() {},
    removeEventListener() {},
    getBoundingClientRect() { return { left: 0, top: 0, width: 800, height: 600 }; }
  };
}

function loadPhotoMap() {
  const sandbox = { console, stubEl };
  vm.createContext(sandbox);
  vm.runInContext(
    'window = globalThis;' +
    'window.addEventListener = function () {};' +
    'window.removeEventListener = function () {};' +
    'window.setTimeout = function (fn) { return 0; };' +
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

/* 假地图：1 单位 = 1 像素；viewOffset 模拟地图平移，toPixel 按当前视口偏移换算 */
function makePanAdapter(state) {
  let moveCb = null;
  let moveEndCb = null;
  const adapter = {
    container: {
      getBoundingClientRect() { return { left: 0, top: 0, width: 800, height: 600 }; }
    },
    offsetX: 0,
    offsetY: 0,
    getZoom() { return 10; },
    toPixel(lat, lon) { return { x: lon - adapter.offsetX, y: lat - adapter.offsetY }; },
    fromPixel(x, y) { return { lat: y + adapter.offsetY, lon: x + adapter.offsetX }; },
    createMarker(lat, lon) {
      state.created += 1;
      return { lat, lon, visible: true };
    },
    setMarkerPosition(m, lat, lon) { m.lat = lat; m.lon = lon; },
    setMarkerVisible(m, v) { m.visible = v; },
    removeMarker(m) { m.removed = true; state.removed += 1; },
    setMarkerDraggable() {},
    onZoomChange() { return function () {}; },
    onMove(cb) { moveCb = cb; return function () { moveCb = null; }; },
    onMoveEnd(cb) { moveEndCb = cb; return function () { moveEndCb = null; }; }
  };
  return {
    adapter,
    panTo(offsetX, offsetY) {
      adapter.offsetX = offsetX;
      adapter.offsetY = offsetY;
      // 百度真实顺序：moving（或滚动中）→ moveend；这里分别暴露以便单测验证中间态
      if (moveCb) moveCb();
    },
    fireMoveEnd() { if (moveEndCb) moveEndCb(); },
    hasMoveEndListener() { return moveEndCb !== null; }
  };
}

function makePhotos() {
  // 簇 A：中心 (100, 100)，3 张照片；簇 B：中心 (2000, 1500)，4 张照片（初始在视口外很远）
  const rows = [];
  for (let i = 0; i < 3; i++) rows.push({ key: 'a' + i, name: 'a' + i, lat: 100 + i * 0.1, lon: 100 + i * 0.1 });
  for (let i = 0; i < 4; i++) rows.push({ key: 'b' + i, name: 'b' + i, lat: 1500 + i * 0.1, lon: 2000 + i * 0.1 });
  return rows;
}

test('代表标记未建立时，syncBadges 不画孤立数字角标；moveend 后补建并显示', () => {
  const state = { created: 0, removed: 0 };
  const PhotoMap = loadPhotoMap();
  const sim = makePanAdapter(state);
  const view = new PhotoMap.ClusterView(makePhotos(), sim.adapter, { gap: 80, lazy: true });

  // 初始：簇 A 在视口内，簇 B 在视口外
  const shownBadges = () => view.badges.filter((b) => b.style.display === 'block');
  assert.equal(shownBadges().length, 1, '初始只该显示簇 A 的角标');
  assert.equal(shownBadges()[0].textContent, '3');

  // 平移到簇 B 所在位置（offsetX=1700, offsetY=1200 -> 簇 B 像素约 (300, 300)，簇 A 移到 (-1600,-1100)）
  sim.panTo(1700, 1200);
  // moveend 之前：角标同步不能把簇 A 的角标留在远处、也不能给未建标记的簇 B 画角标
  assert.equal(shownBadges().length, 0, 'moveend 前没有代表标记就不该有数字角标');

  // 触发 moveend -> update() 补建簇 B 的代表标记并回收簇 A
  sim.fireMoveEnd();
  const after = shownBadges();
  assert.equal(after.length, 1, 'moveend 后新区域簇 B 应该出现角标');
  assert.equal(after[0].textContent, '4');
  // 角标应在簇 B 代表标记右下 (20,20)
  const left = parseFloat(after[0].style.left);
  const top = parseFloat(after[0].style.top);
  assert.ok(left > 290 && left < 350, '角标横坐标应接近簇 B 中心+20，实际 ' + left);
  assert.ok(top > 290 && top < 350, '角标纵坐标应接近簇 B 中心+20，实际 ' + top);

  // 销毁后解绑 onMoveEnd
  assert.equal(sim.hasMoveEndListener(), true);
  view.destroy();
  assert.equal(sim.hasMoveEndListener(), false, 'destroy 后应解绑 onMoveEnd');
});
