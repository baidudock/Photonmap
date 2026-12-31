import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import Geo from '../../photonmap/templates/geo_import.js';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.join(HERE, '..', '..');

/* 极简 DOM 桩：够 mount() 把工具条、按钮建出来 */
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

test('命名: 国内按省_市_区_地名拼', () => {
  assert.equal(
    Geo.placeFileBase({
      country: '中国', state: '浙江省', city: '杭州市',
      district: '西湖区', name: '三潭印月'
    }),
    '浙江省_杭州市_西湖区_三潭印月'
  );
});

test('命名: 缺级直接跳过，不补占位符', () => {
  /* 只有市与地名 → 少两段，而不是补「未知_未知」 */
  assert.equal(Geo.placeFileBase({ city: '杭州市', name: '断桥' }), '杭州市_断桥');
  /* 只有地名 → 就一段 */
  assert.equal(Geo.placeFileBase({ name: '断桥' }), '断桥');
  /* 全空 → 空串（调用方再兜底） */
  assert.equal(Geo.placeFileBase({}), '');
  assert.equal(Geo.placeFileBase(null), '');
});

test('命名: 国外逐级拼接，与国内同构', () => {
  assert.equal(
    Geo.placeFileBase({
      country: 'United States', state: 'California', city: 'San Francisco',
      district: 'Mission', street: 'Market Street', name: 'Market Street & South Van Ness Avenue'
    }),
    'California_San_Francisco_Mission_Market_Street_Market_Street_&_South_Van_Ness_Avenue'
  );
});

test('命名: 国家不进文件名，非法字符按文件名规则清理', () => {
  assert.equal(
    Geo.placeFileName({ country: '中国', state: '浙江省', city: '杭州市' }, '.kml'),
    '浙江省_杭州市.kml'
  );
  /* 斜杠冒号等 Windows 非法字符要去掉 */
  assert.equal(
    Geo.placeFileName({ state: 'a/b', city: 'c:d' }, '.kml'),
    'ab_cd.kml'
  );
  /* 全空 → 兜底名 */
  assert.equal(Geo.placeFileName({}, '.kml'), 'photos-viewport.kml');
  /* 兼容旧的纯字符串入参 */
  assert.equal(Geo.placeFileName('西湖区', '.kml'), '西湖区.kml');
});

test('命名: 同一层出现重复值只保留一段', () => {
  /* 直辖市：state 与 city 同为「上海市」时不该拼成「上海市_上海市_…」 */
  assert.equal(
    Geo.placeFileBase({ state: '上海市', city: '上海市', district: '黄浦区', name: '外滩' }),
    '上海市_黄浦区_外滩'
  );
});

test('单点导出: KML 含该坐标与地名，视角元数据可读回', () => {
  const view = { place: '三潭印月', lat: 30.2326, lon: 120.1414, zoom: 16, system: 'wgs84' };
  const kml = Geo.buildPointKml(
    { lat: 30.2326, lon: 120.1414, name: '三潭印月', detail: '浙江省杭州市西湖区南山路' },
    { name: '浙江省_杭州市_西湖区_三潭印月', view }
  );
  assert.ok(kml.includes('<Placemark>'));
  assert.ok(kml.includes('120.141400,30.232600,0'));
  assert.ok(kml.includes('三潭印月'));
  const meta = Geo.readViewMeta(kml, 'x.kml');
  assert.equal(meta.place, '三潭印月');
  assert.equal(meta.zoom, 16);
});

test('单点导出: GeoJSON 含该坐标与地名', () => {
  const text = Geo.buildPointGeoJson(
    { lat: 37.7749, lon: -122.4194, name: 'Mission', detail: 'San Francisco' },
    { name: 'California_San_Francisco_Mission' }
  );
  const doc = JSON.parse(text);
  assert.equal(doc.type, 'FeatureCollection');
  assert.equal(doc.features.length, 1);
  assert.deepEqual(doc.features[0].geometry.coordinates, [-122.4194, 37.7749]);
  assert.equal(doc.features[0].properties.name, 'Mission');
});

test('单点导出: 反查层级拼出文件名，反查失败退回坐标兜底', async () => {
  const savedDocument = globalThis.document;
  const savedBlob = globalThis.Blob;
  const savedURL = globalThis.URL;
  const savedWindow = globalThis.window;
  const saved = [];
  try {
    globalThis.Blob = function () {};
    globalThis.URL = { createObjectURL: () => 'blob:x', revokeObjectURL() {} };
    globalThis.document = {
      createElement: (tag) => new El(tag),
      body: { appendChild() {}, removeChild() {} }
    };
    globalThis.window = { addEventListener() {}, innerWidth: 100, innerHeight: 100 };

    const fakeFetch = async () => ({
      ok: true,
      json: async () => ({
        ok: true,
        label: '北山街道',
        detail: '浙江省杭州市西湖区南山路',
        hierarchy: {
          country: '中国', state: '浙江省', city: '杭州市',
          district: '西湖区', name: '南山路'
        }
      })
    });

    const container = new El('div');
    const adapter = { container, fromPixel: () => null, getZoom: () => 12 };
    const geo = Geo.mount(container, adapter, {
      convert: (lat, lon) => ({ lat, lon }),
      system: 'wgs84',
      live: true,
      fetch: fakeFetch,
      onSaveExport: (info) => { saved.push(info); }
    });

    await geo.exportPoint(30.2326, 120.1414, 'kml');
    assert.equal(saved.length, 1);
    assert.equal(saved[0].filename, '浙江省_杭州市_西湖区_南山路.kml');
    assert.ok(saved[0].content.includes('<Placemark>'));
    /* 右键导出要带 pickFolder 标记：桌面模式据此先弹文件夹选择面板 */
    assert.equal(saved[0].pickFolder, true, '右键「导出此点」应要求先选保存文件夹');

    /* 反查失败：退回坐标兜底名，且不抛错 */
    const geo2 = Geo.mount(container, adapter, {
      convert: (lat, lon) => ({ lat, lon }),
      system: 'wgs84',
      live: true,
      fetch: async () => ({ ok: false, json: async () => ({ ok: false }) }),
      onSaveExport: (info) => { saved.push(info); }
    });
    await geo2.exportPoint(30.2326, 120.1414, 'kml');
    assert.equal(saved.length, 2);
    assert.equal(saved[1].filename, 'point-30.23260_120.14140.kml');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
    if (savedBlob === undefined) delete globalThis.Blob;
    else globalThis.Blob = savedBlob;
    if (savedURL === undefined) delete globalThis.URL;
    else globalThis.URL = savedURL;
    if (savedWindow === undefined) delete globalThis.window;
    else globalThis.window = savedWindow;
  }
});

test('右键菜单: 三个引擎模板都有「导出此点」', () => {
  for (const name of ['leaflet.html', 'baidu_maps.html', 'amap_maps.html']) {
    const text = fs.readFileSync(path.join(ROOT, 'photonmap', 'templates', name), 'utf8');
    assert.ok(text.includes("'导出此点'"), name + ' 缺少「导出此点」菜单项');
    assert.ok(text.includes('geo.exportPoint('), name + ' 菜单项没有调用 exportPoint');
  }
});

test('右键菜单: 谷歌模板不启用右键菜单（静态导出无写盘通路），保持原样', () => {
  const text = fs.readFileSync(path.join(ROOT, 'photonmap', 'templates', 'google_maps.html'), 'utf8');
  assert.ok(!text.includes('导出此点'));
});
