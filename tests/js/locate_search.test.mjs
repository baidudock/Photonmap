/* 定位浮层里的地址搜索：候选列表。
 *
 * 背景：以前搜地名是「盲取第一条」——「断桥」全国有十几个（杭州、榆林、
 * 大同、福州…），搜索服务按自己的相关性排序，返回的第一条很可能不是用户
 * 想去的那一个。现在改成把候选列出来让用户挑。
 *
 * 这里把 shell.js 里负责渲染候选列表的那段抠出来，配最小 DOM 桩件跑一遍。
 * 重点验四件事：
 *   1. 候选按服务端给的顺序渲染（服务端已按离当前视野的距离排过）
 *   2. 点候选会先把 WGS-84 换算到浮层底图的基准，再落点
 *   3. 点完候选列表要收起（不然一直挂在面板上）
 *   4. 标签与详情里的特殊字符要转义（地名里带 < & 是常事）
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
    this.type = '';
    this.hidden = false;
    this.value = '';
    this.id = '';
    this.isFragment = false;
  }
  get childElementCount() { return this.children.length; }
  set innerHTML(value) {
    if (value === '') this.children.length = 0;
    this._html = value;
  }
  get innerHTML() { return this._html || ''; }
  appendChild(child) {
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
  querySelectorAll(selector) {
    /* 只支持 .class 与标签两种够用的选择器 */
    const out = [];
    const walk = (node) => {
      for (const child of node.children) {
        if (selector.startsWith('.')) {
          if (child.className.split(/\s+/).includes(selector.slice(1))) out.push(child);
        } else if (child.tagName === selector) {
          out.push(child);
        }
        walk(child);
      }
    };
    walk(this);
    return out;
  }
  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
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

/* ---------------------- 抠出候选列表逻辑 ---------------------- */

function loadLocateSearch(options = {}) {
  const html = fs.readFileSync(SHELL, 'utf8');
  const start = html.indexOf('/* 搜索结果的候选列表。');
  const end = html.indexOf('/* 免密钥地址搜索');
  assert.ok(start > 0 && end > start, 'shell.js 里找不到候选列表那一段');

  const source = html.slice(start, end);

  const document = new StubDocument();
  const points = [];

  /* 浮层底图基准换算：测试里换成「+1」标记，好确认确实换算过 */
  const PhotoMap = {
    esc(text) {
      return String(text)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    },
    coord: {
      convert(lat, lon, target, source) {
        return { lat: lat + (target === 'gcj02' ? 1 : 0), lon, target, source };
      },
    },
  };

  const context = vm.createContext({
    document,
    PhotoMap,
    console,
    overlayEngine: options.overlayEngine || 'gcj02',
    setPoint(lat, lon) { points.push({ lat, lon }); },
    toOverlay(lat, lon) {
      return PhotoMap.coord.convert(lat, lon, context.overlayEngine, 'wgs84');
    },
  });
  vm.runInContext(source, context);

  const api = vm.runInContext('({ renderLocateHits })', context);
  const box = document.getElementById('locate-hits');
  return { api, box, points, document };
}

/* ---------------------- 用例 ---------------------- */

test('候选列表渲染出全部结果并保持顺序', () => {
  const { api, box } = loadLocateSearch();
  api.renderLocateHits([
    { label: '断桥', detail: '北山街道, 杭州市', lat: 30.26, lon: 120.14 },
    { label: '断桥荷塘', detail: '北山街道, 杭州市', lat: 30.261, lon: 120.147 },
    { label: '断桥残雪', detail: '白堤, 杭州市', lat: 30.2615, lon: 120.1474 },
  ]);
  const rows = box.querySelectorAll('.locate-hit');
  assert.equal(rows.length, 3);
  assert.equal(box.hidden, false);
  /* 顺序必须跟服务端给的一致（服务端已按距离排过） */
  assert.match(rows[0].innerHTML, /断桥</);
  assert.match(rows[1].innerHTML, /断桥荷塘</);
  assert.match(rows[2].innerHTML, /断桥残雪</);
});

test('点候选会先换算到浮层底图基准再落点', () => {
  const { api, box, points } = loadLocateSearch();
  api.renderLocateHits([{ label: '断桥', detail: '', lat: 30.26, lon: 120.14 }]);
  box.querySelectorAll('.locate-hit')[0].dispatch('click', {});
  assert.equal(points.length, 1);
  /* 浮层底图是 GCJ-02，换算后纬度 +1 —— 说明确实过了 toOverlay */
  assert.equal(points[0].lat, 31.26);
  assert.equal(points[0].lon, 120.14);
});

test('点完候选列表要收起', () => {
  const { api, box } = loadLocateSearch();
  api.renderLocateHits([{ label: '断桥', detail: '', lat: 30.26, lon: 120.14 }]);
  assert.equal(box.hidden, false);
  box.querySelectorAll('.locate-hit')[0].dispatch('click', {});
  assert.equal(box.hidden, true);
});

test('空结果时列表保持收起', () => {
  const { api, box } = loadLocateSearch();
  api.renderLocateHits([]);
  assert.equal(box.hidden, true);
  assert.equal(box.querySelectorAll('.locate-hit').length, 0);
});

test('地名里的尖括号被转义，不会当成 HTML', () => {
  const { api, box } = loadLocateSearch();
  api.renderLocateHits([
    { label: '<script>alert(1)</script>', detail: 'A&B 区', lat: 30, lon: 120 }
  ]);
  const row = box.querySelectorAll('.locate-hit')[0];
  assert.ok(row.innerHTML.includes('&lt;script&gt;'), '尖括号应被转义');
  assert.ok(row.innerHTML.includes('A&amp;B'), '& 应被转义');
  assert.ok(!row.innerHTML.includes('<script>'), '不能出现可执行的 script 标签');
});
