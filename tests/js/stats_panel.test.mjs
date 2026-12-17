/* 海拔与轨迹统计。
 *
 * 侧栏加了个统计面板：总里程、时间跨度、拍摄时长、海拔高低与累计爬升。
 * 数据都是现成的 —— 海拔在读 EXIF 时就解析进 PhotoRecord.altitude，
 * 也随 photo_row 传到了前端；距离用 shell.js 里已有的球面距离公式。
 *
 * 这里把 shell.js 里负责统计的那段逻辑抠出来跑，重点验三件容易算错的事：
 *   1. 累计爬升不是净高差（先爬到 800 再下到 100，爬升是 700 不是 100）
 *   2. 没有海拔/没有时间的照片不能把统计算崩，也不能被当成 0
 *   3. 格式化不能出现 NaN
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SHELL = path.join(HERE, '..', '..', 'photonmap', 'templates', 'shell.js');

/* ---------------------- 够用的 DOM 桩件 ---------------------- */

class StubClassList {
  constructor() { this.set = new Set(); }
  add(...names) { names.forEach((n) => this.set.add(n)); }
  remove(...names) { names.forEach((n) => this.set.delete(n)); }
  contains(name) { return this.set.has(name); }
  toggle(name, force) {
    const on = force === undefined ? !this.set.has(name) : !!force;
    if (on) this.set.add(name); else this.set.delete(name);
    return on;
  }
  get value() { return [...this.set].join(' '); }
}

class StubElement {
  constructor(tag, doc) {
    this.tagName = tag;
    this.doc = doc;
    this.classList = new StubClassList();
    this.children = [];
    this.listeners = new Map();
    this.className = '';
    this.textContent = '';
    this.title = '';
    this.hidden = false;
    this.open = false;
    this.value = '';
    this.dataset = {};
    this.id = '';
    this.isFragment = false;
  }
  get childElementCount() { return this.children.length; }
  set innerHTML(value) { if (value === '') this.children.length = 0; }
  get innerHTML() { return ''; }
  appendChild(child) {
    if (child && child.isFragment) {
      child.children.slice().forEach((node) => this.children.push(node));
      child.children.length = 0;
      return child;
    }
    this.children.push(child);
    return child;
  }
  removeChild(child) {
    const index = this.children.indexOf(child);
    if (index >= 0) this.children.splice(index, 1);
    return child;
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  removeEventListener() {}
  dispatch(type, event) {
    (this.listeners.get(type) || []).slice().forEach((fn) => fn.call(this, event));
  }
  setOpen(value) {
    const changed = this.open !== value;
    this.open = value;
    if (changed) this.dispatch('toggle', { target: this });
  }
}

class StubDocument {
  constructor() {
    this.elements = new Map();
    this.documentElement = new StubElement('html', this);
    this.body = new StubElement('body', this);
  }
  getElementById(id) {
    if (!this.elements.has(id)) {
      this.elements.set(id, new StubElement('div', this));
    }
    return this.elements.get(id);
  }
  createElement(tag) { return new StubElement(tag, this); }
  createDocumentFragment() {
    const frag = new StubElement('#fragment', this);
    frag.isFragment = true;
    return frag;
  }
}

/* ---------------------- 抠出统计逻辑 ---------------------- */

function loadStats(photos) {
  const html = fs.readFileSync(SHELL, 'utf8');
  const start = html.indexOf('/* ---------------------------------------------------------------- 侧栏 */');
  const end = html.indexOf('/* ---------------------------------------------------------------- 待确认照片批量操作 */');
  assert.ok(start > 0 && end > start, 'shell.js 里找不到侧栏渲染那一段');

  const source = html.slice(start, end);

  const document = new StubDocument();
  const storage = new Map();
  const localStorage = {
    getItem: (k) => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => storage.set(k, String(v)),
  };

  const PhotoMap = {
    renderList() {},
    coord: { convert: (lat, lon) => ({ lat, lon }) },
  };

  const context = vm.createContext({
    document,
    localStorage,
    PhotoMap,
    PHOTOS: photos || [],
    PENDING: [],
    PHOTO_SYSTEM: 'wgs84',
    gotoPoint() {},
    openLocate() {},
    console,
  });
  vm.runInContext(source, context);

  const api = vm.runInContext(
    `({
      altitudeStats, trackStats, parseTakenAt,
      formatMetric, formatDistance, formatDuration, formatSpan,
      renderStats
    })`,
    context
  );
  return { api, document };
}

/* 一张照片：默认给坐标和拍摄时间 */
function photo(overrides) {
  return Object.assign({
    key: 'k',
    name: 'a.jpg',
    folder: '旅行',
    lat: 30,
    lon: 120,
    altitude: 100,
    taken_at: '2024-05-01 10:00:00',
  }, overrides || {});
}

/* 跨 realm 的对象统一转成普通 JS 再比较 */
function plain(value) {
  return JSON.parse(JSON.stringify(value));
}

/* ---------------------- 海拔统计 ---------------------- */

test('海拔统计：最高、最低、平均', () => {
  const { api } = loadStats([]);
  const result = plain(api.altitudeStats([
    photo({ altitude: 100 }),
    photo({ altitude: 300 }),
    photo({ altitude: 200 }),
  ]));
  assert.equal(result.count, 3);
  assert.equal(result.min, 100);
  assert.equal(result.max, 300);
  assert.equal(result.avg, 200);
});

test('海拔统计：累计爬升按向上增量累加，不是净高差', () => {
  const { api } = loadStats([]);
  /* 先爬到 800，再下到 100：爬升 700、下降 700，净高差只有 -100 */
  const result = plain(api.altitudeStats([
    photo({ altitude: 100 }),
    photo({ altitude: 800 }),
    photo({ altitude: 100 }),
  ]));
  assert.equal(result.gain, 700, '爬升应是向上增量之和');
  assert.equal(result.loss, 700, '下降应是向下增量之和');
});

test('海拔统计：没有海拔的照片被单独计数，不当成 0', () => {
  const { api } = loadStats([]);
  const result = plain(api.altitudeStats([
    photo({ altitude: 100 }),
    photo({ altitude: null }),
    photo({ altitude: undefined }),
  ]));
  assert.equal(result.count, 1, '只有一张有海拔');
  assert.equal(result.missing, 2, '两张没有');
  assert.equal(result.min, 100, '没海拔的不能把最小值拉成 0');
});

test('海拔统计：一张都没有时给出空结果而不是崩', () => {
  const { api } = loadStats([]);
  const result = plain(api.altitudeStats([photo({ altitude: null })]));
  assert.equal(result.count, 0);
  assert.equal(result.max, null);
  assert.equal(result.gain, null);
});

test('海拔统计：空数组不报错', () => {
  const { api } = loadStats([]);
  const result = plain(api.altitudeStats([]));
  assert.equal(result.count, 0);
  assert.equal(result.missing, 0);
});

test('海拔统计：没有拍摄时间的照片不参与爬升计算', () => {
  /* 服务端把没拍摄时间的照片排在最后。它们的先后与时间无关，
     算进爬升会得出假的高差 —— 比如「100 → 无时间(999) → 200」
     会算出 899 的爬升，而真实路径根本没经过那个高度。 */
  const { api } = loadStats([]);
  const result = plain(api.altitudeStats([
    photo({ altitude: 100, taken_at: '2024-05-01 10:00:00' }),
    photo({ altitude: 200, taken_at: '2024-05-01 11:00:00' }),
    photo({ altitude: 999, taken_at: '' }),
  ]));
  assert.equal(result.gain, 100, '爬升只算有时间的照片之间的高差');
  assert.equal(result.loss, 0);
  /* 但它仍然算「有海拔」，会进最高点统计 */
  assert.equal(result.max, 999, '最高海拔仍要算上所有有海拔的照片');
});

/* ---------------------- 轨迹统计 ---------------------- */

test('轨迹统计：两点之间算距离', () => {
  const { api } = loadStats([]);
  /* 纬度差 0.1 度 ≈ 11.1 公里 */
  const result = plain(api.trackStats([
    photo({ lat: 30, lon: 120, taken_at: '2024-05-01 10:00:00' }),
    photo({ lat: 30.1, lon: 120, taken_at: '2024-05-01 11:00:00' }),
  ]));
  assert.equal(result.count, 2);
  assert.ok(
    Math.abs(result.distanceKm - 11.1) < 0.2,
    '纬度差 0.1 度应约 11.1 公里，实际 ' + result.distanceKm
  );
});

test('轨迹统计：多段累加，总里程大于单段', () => {
  const { api } = loadStats([]);
  const result = plain(api.trackStats([
    photo({ lat: 30, lon: 120, taken_at: '2024-05-01 10:00:00' }),
    photo({ lat: 30.1, lon: 120, taken_at: '2024-05-01 11:00:00' }),
    photo({ lat: 30.2, lon: 120, taken_at: '2024-05-01 12:00:00' }),
  ]));
  assert.ok(
    Math.abs(result.distanceKm - 22.2) < 0.4,
    '两段各约 11.1 公里，合计应约 22.2，实际 ' + result.distanceKm
  );
});

test('轨迹统计：没有拍摄时间的照片不参与', () => {
  const { api } = loadStats([]);
  const result = plain(api.trackStats([
    photo({ lat: 30, lon: 120, taken_at: '2024-05-01 10:00:00' }),
    photo({ lat: 35, lon: 125, taken_at: '' }),
  ]));
  assert.equal(result.count, 1, '没时间的照片排不出轨迹');
});

test('轨迹统计：时间跨度与拍摄时长', () => {
  const { api } = loadStats([]);
  const result = plain(api.trackStats([
    photo({ taken_at: '2024-05-01 10:00:00' }),
    photo({ taken_at: '2024-05-04 10:00:00' }),
  ]));
  assert.ok(Math.abs(result.spanDays - 3) < 0.01, '跨了 3 天');
  assert.ok(Math.abs(result.durationHours - 72) < 0.1, '72 小时');
});

test('轨迹统计：只有一张照片时里程为 0', () => {
  const { api } = loadStats([]);
  const result = plain(api.trackStats([photo()]));
  assert.equal(result.count, 1);
  assert.equal(result.distanceKm, 0);
});

test('parseTakenAt 解析拍摄时间，坏格式返回 null', () => {
  const { api } = loadStats([]);
  const stamp = api.parseTakenAt('2024-05-01 10:00:00');
  assert.ok(isFinite(stamp), '应该能解析出时间戳');
  assert.equal(api.parseTakenAt(''), null);
  assert.equal(api.parseTakenAt(null), null);
  assert.equal(api.parseTakenAt('不是时间'), null);
});

/* ---------------------- 格式化 ---------------------- */

test('formatMetric 无效值显示成「—」而不是 NaN', () => {
  const { api } = loadStats([]);
  assert.equal(api.formatMetric(null, 'm', 1), '—');
  assert.equal(api.formatMetric(undefined, 'm', 1), '—');
  assert.equal(api.formatMetric(NaN, 'm', 1), '—');
  assert.equal(api.formatMetric(Infinity, 'm', 1), '—');
  assert.equal(api.formatMetric(100.25, 'm', 1), '100.3 m');
});

test('formatDistance 按量级选单位', () => {
  const { api } = loadStats([]);
  assert.equal(api.formatDistance(0.5), '500 m');
  assert.equal(api.formatDistance(5.25), '5.25 km');
  assert.equal(api.formatDistance(1234), '1234 km');
});

test('formatDuration 与 formatSpan 按量级选格式', () => {
  const { api } = loadStats([]);
  assert.equal(api.formatDuration(0.5), '30 分钟');
  assert.equal(api.formatDuration(5), '5.0 小时');
  assert.equal(api.formatDuration(72), '3.0 天');
  assert.equal(api.formatSpan(0.5), '12 小时');
  assert.equal(api.formatSpan(3), '3.0 天');
  assert.equal(api.formatSpan(45), '45 天');
});

/* ---------------------- 面板渲染 ---------------------- */

test('renderStats 把数值填进面板', () => {
  const { api, document } = loadStats([]);
  api.renderStats([
    photo({ altitude: 100, lat: 30, lon: 120, taken_at: '2024-05-01 10:00:00' }),
    photo({ altitude: 300, lat: 30.1, lon: 120, taken_at: '2024-05-01 11:00:00' }),
  ]);

  assert.equal(document.getElementById('stat-alt-max').textContent, '300.0 m');
  assert.equal(document.getElementById('stat-alt-min').textContent, '100.0 m');
  assert.equal(document.getElementById('stat-alt-avg').textContent, '200.0 m');
  assert.ok(
    document.getElementById('stat-distance').textContent.includes('km'),
    '里程应带 km 单位'
  );
});

test('renderStats 没有海拔时隐藏海拔分组并说明原因', () => {
  const { api, document } = loadStats([]);
  api.renderStats([photo({ altitude: null })]);

  assert.equal(document.getElementById('stats-altitude').hidden, true);
  const note = document.getElementById('stats-note');
  assert.equal(note.hidden, false, '应该给出说明');
  assert.ok(note.textContent.includes('海拔'), '说明里要提到海拔：' + note.textContent);
});

test('renderStats 部分照片没海拔时给出会被排除的数量', () => {
  const { api, document } = loadStats([]);
  api.renderStats([
    photo({ altitude: 100 }),
    photo({ altitude: null }),
  ]);
  assert.equal(document.getElementById('stats-altitude').hidden, false);
  const note = document.getElementById('stats-note');
  assert.ok(note.textContent.includes('1'), '说明里应有被排除的张数：' + note.textContent);
});

test('renderStats 空数据时不崩，面板显示「—」', () => {
  const { api, document } = loadStats([]);
  api.renderStats([]);
  assert.equal(document.getElementById('stat-alt-max').textContent, '—');
  assert.equal(document.getElementById('stat-distance').textContent, '—');
});
