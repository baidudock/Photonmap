/* 右键照片 / 簇导出 KML 的单测（2026-12-31）。
 *
 * 覆盖：
 *  1. ClusterView.clusterOf 反查所属簇，并把簇作为第四参传给 onMarkerContext
 *  2. exportPhotoRows 单张导出：一个 Placemark、分层地址命名、兜底名
 *  3. exportPhotoRows 簇导出：簇内每行都落盘、簇中心折回 WGS-84 再反查、带拍摄轨迹
 *  4. 三个实时引擎模板右键菜单接线；谷歌静态模板保持原样
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';
import Geo from '../../photonmap/templates/geo_import.js';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.join(HERE, '..', '..');
const TEMPLATES = path.join(ROOT, 'photonmap', 'templates');

function fakeDom() {
  function El(tag) {
    this.tagName = tag;
    this.children = [];
    this.listeners = {};
    this._text = '';
    this.hidden = false;
    this.disabled = false;
    this.className = '';
    this.value = '';
    this.files = [];
    this.attrs = {};
  }
  El.prototype.setAttribute = function (name, value) { this.attrs[name] = value; };
  El.prototype.getAttribute = function (name) {
    return Object.prototype.hasOwnProperty.call(this.attrs, name) ? this.attrs[name] : null;
  };
  El.prototype.appendChild = function (child) {
    this.children.push(child);
    if (this.tagName === 'select' && this.children.length === 1) this.value = child.value;
    return child;
  };
  El.prototype.remove = function () {
    const parent = this.parentNode;
    if (!parent) return;
    const i = parent.children.indexOf(this);
    if (i >= 0) parent.children.splice(i, 1);
  };
  El.prototype.addEventListener = function (type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  };
  El.prototype.click = function () { (this.listeners.click || []).forEach((fn) => fn({})); };
  Object.defineProperty(El.prototype, 'textContent', {
    get() { return this._text; },
    set(value) { this._text = String(value); this.children = []; }
  });
  El.prototype.querySelector = function (selector) {
    const want = selector.replace('.', '');
    const walk = (node) => {
      for (const child of node.children) {
        if (child.className === want) return child;
        const hit = walk(child);
        if (hit) return hit;
      }
      return null;
    };
    return walk(this);
  };
  return El;
}

const El = fakeDom();

function withDom(fn) {
  const saved = {
    document: globalThis.document,
    Blob: globalThis.Blob,
    URL: globalThis.URL,
    window: globalThis.window
  };
  globalThis.Blob = function () {};
  globalThis.URL = { createObjectURL: () => 'blob:x', revokeObjectURL() {} };
  globalThis.document = {
    createElement: (tag) => new El(tag),
    body: { appendChild() {}, removeChild() {} }
  };
  globalThis.window = { addEventListener() {}, innerWidth: 100, innerHeight: 100 };
  return Promise.resolve().then(fn).finally(() => {
    for (const key of Object.keys(saved)) {
      if (saved[key] === undefined) delete globalThis[key];
      else globalThis[key] = saved[key];
    }
  });
}

function loadPhotoMap() {
  const sandbox = { console };
  vm.createContext(sandbox);
  vm.runInContext(
    'window = globalThis; document = { addEventListener() {}, querySelector() { return null; }, createElement() { return { className: "" }; }, body: { appendChild() {} } };',
    sandbox
  );
  vm.runInContext(fs.readFileSync(path.join(TEMPLATES, 'photo_map.js'), 'utf8'), sandbox);
  return sandbox.PhotoMap;
}

test('ClusterView: clusterOf 反查所属簇，右键回调收到簇', () => {
  const PhotoMap = loadPhotoMap();
  const view = Object.create(PhotoMap.ClusterView.prototype);
  const cluster = { indices: [2, 5, 9], rep: 5, size: 3, centerLat: 30.25, centerLon: 120.13 };
  view.clusters = [cluster];
  view.markers = [];
  view.photos = [
    { lat: 30.1, lon: 120.1 }, { lat: 30.1, lon: 120.1 }, { lat: 30.25, lon: 120.13 }
  ];

  assert.equal(view.clusterOf(5), cluster);
  assert.deepEqual(JSON.parse(JSON.stringify(view.clusterOf(0))), {
    indices: [0], size: 1, rep: 0
  });

  const contexts = [];
  view.onMarkerContext = function () { contexts.push(Array.prototype.slice.call(arguments)); };
  view.adapter = {
    createMarker: function (lat, lon, p, onClick, z, onContext) {
      return { onContext };
    }
  };
  view.createMarkerAt(2);
  assert.equal(typeof view.markers[2].onContext, 'function');
  view.markers[2].onContext(100, 200);
  assert.equal(contexts.length, 1);
  assert.equal(contexts[0][0], 2);
  assert.equal(contexts[0][1], 100);
  assert.equal(contexts[0][2], 200);
  assert.equal(contexts[0][3], cluster);
});

test('右键导出此照片: 单张 KML、分层命名与反查失败兜底', async () => {
  await withDom(async () => {
    const saved = [];
    const container = new El('div');
    const adapter = { container, fromPixel: () => null, getZoom: () => 15 };
    const fakeFetch = async () => ({
      ok: true,
      json: async () => ({
        ok: true, label: '断桥',
        hierarchy: { state: '浙江省', city: '杭州市', name: '断桥' }
      })
    });
    const geo = Geo.mount(container, adapter, {
      convert: (lat, lon) => ({ lat, lon }),
      system: 'wgs84', live: true, fetch: fakeFetch,
      onSaveExport: (info) => { saved.push(info); }
    });

    await geo.exportPhoto({
      key: 'a.jpg', name: 'DSC_0001.jpg', taken_at: '2024-05-01 10:00:00',
      wgs_lat: 30.258, wgs_lon: 120.150, lat: 30.258, lon: 120.150
    }, 'kml');
    assert.equal(saved.length, 1);
    assert.equal(saved[0].filename, '浙江省_杭州市_断桥.kml');
    assert.equal(saved[0].count, 1);
    /* 右键导出要带 pickFolder 标记：桌面模式据此先弹文件夹选择面板 */
    assert.equal(saved[0].pickFolder, true, '右键「导出此照片」应要求先选保存文件夹');
    assert.equal((saved[0].content.match(/<Placemark>/g) || []).length, 1);
    assert.ok(saved[0].content.includes('DSC_0001.jpg'));
    assert.ok(saved[0].content.includes('120.150000,30.258000,0'));

    const geo2 = Geo.mount(container, adapter, {
      convert: (lat, lon) => ({ lat, lon }),
      system: 'wgs84', live: true,
      fetch: async () => ({ ok: false, json: async () => ({ ok: false }) }),
      onSaveExport: (info) => { saved.push(info); }
    });
    await geo2.exportPhoto({
      key: 'b.jpg', name: 'DSC_0002.jpg',
      wgs_lat: 30.258, wgs_lon: 120.150
    }, 'kml');
    assert.equal(saved[1].filename, 'photo-30.25800_120.15000.kml');
  });
});

test('右键导出此簇: 簇内每行都进 KML，中心折回 WGS-84，含拍摄轨迹', async () => {
  await withDom(async () => {
    const saved = [];
    const seenUrls = [];
    const container = new El('div');
    const adapter = { container, fromPixel: () => null, getZoom: () => 14 };
    /* 模拟百度 BD-09：中心传入 BD-09，折回 WGS-84 后再反查 */
    const fakeFetch = async (url) => {
      seenUrls.push(url);
      return {
        ok: true,
        json: async () => ({
          ok: true, label: '西湖区',
          hierarchy: { state: '浙江省', city: '杭州市', district: '西湖区' }
        })
      };
    };
    const rows = [
      { key: '1', name: 'IMG_1.jpg', taken_at: '2024-05-01 10:00:00', wgs_lat: 30.25, wgs_lon: 120.13 },
      { key: '2', name: 'VID_2.mp4', kind: 'video', taken_at: '2024-05-01 10:01:00', wgs_lat: 30.251, wgs_lon: 120.131 },
      { key: '3', name: 'IMG_3.jpg', taken_at: '2024-05-02 09:00:00', wgs_lat: 30.252, wgs_lon: 120.132 }
    ];
    const geo = Geo.mount(container, adapter, {
      convert: (lat, lon, to, from) => (from === 'bd09' ? { lat: lat - 0.006, lon: lon - 0.006 } : { lat, lon }),
      system: 'bd09', live: true, fetch: fakeFetch,
      onSaveExport: (info) => { saved.push(info); }
    });

    await geo.exportPhotoRows(rows, { lat: 30.256, lon: 120.136 }, 'kml');
    assert.equal(saved.length, 1);
    assert.equal(saved[0].filename, '浙江省_杭州市_西湖区.kml');
    assert.equal(saved[0].count, 3);
    /* 右键导出要带 pickFolder 标记 */
    assert.equal(saved[0].pickFolder, true, '右键「导出此簇」应要求先选保存文件夹');
    assert.equal((saved[0].content.match(/<Point>/g) || []).length, 3);
    assert.ok(saved[0].content.includes('IMG_1.jpg'));
    assert.ok(saved[0].content.includes('VID_2.mp4'));
    assert.ok(saved[0].content.includes('IMG_3.jpg'));
    assert.ok(saved[0].content.includes('<gx:Track>'));
    assert.equal(seenUrls.length, 1);
    assert.ok(seenUrls[0].includes('lat=30.25') && seenUrls[0].includes('lon=120.13'),
      '簇中心应先折回 WGS-84 再反查: ' + seenUrls[0]);
    const meta = Geo.readViewMeta(saved[0].content, 'x.kml');
    assert.equal(meta.zoom, 14);
    assert.equal(meta.lat, 30.25);
    assert.equal(meta.lon, 120.13);
  });
});

test('模板接线: 三个实时引擎都有簇与单张的导出菜单，谷歌模板保持原样', () => {
  for (const name of ['leaflet.html', 'baidu_maps.html', 'amap_maps.html']) {
    const text = fs.readFileSync(path.join(TEMPLATES, name), 'utf8');
    assert.ok(text.includes("'导出此簇（'"), name + ' 缺少「导出此簇」菜单项');
    assert.ok(text.includes("'导出此照片'"), name + ' 缺少「导出此照片」菜单项');
    assert.ok(text.includes('geo.exportPhotoRows('), name + ' 没有调用 exportPhotoRows');
    assert.ok(text.includes('function (index, cx, cy, cluster)'), name + ' 右键没有传递簇');
  }
  const google = fs.readFileSync(path.join(TEMPLATES, 'google_maps.html'), 'utf8');
  assert.ok(!google.includes('导出此簇') && !google.includes('导出此照片'));
});
