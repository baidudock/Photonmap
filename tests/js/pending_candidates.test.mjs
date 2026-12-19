/* 待确认区里的「推断依据」摘要行（2026-12-19）。
 *
 * 背景：这一栏是用户判断「这个候选位置靠不靠谱」的第一入口。
 * 原来是挤成一行：「候选：很可能（来自 H1_01.jpg 与 H1_02.jpg 之间·时间插值）」，
 * 依据类型藏在括号末尾，扫一眼看不出这位置是怎么来的。
 *
 * 现在分两行：
 *   第一行  依据类型（按可靠度分色） + 置信度
 *   第二行  来自哪张照片（+ 副本数）
 *
 * 这里把待确认区渲染那一段抠出来，配最小 DOM 桩件跑一遍。
 * 重点验：
 *   1. 依据类型与来源分行，不再挤在一行里
 *   2. 依据类型按可靠度分色
 *   3. 没有候选时给的是「请手动标点」的提示，不是空
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SHELL = path.join(HERE, '..', '..', 'photonmap', 'templates', 'shell.js');
const PHOTO_MAP_JS = path.join(HERE, '..', '..', 'photonmap', 'templates', 'photo_map.js');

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
    this.title = '';
    this.type = '';
    this.hidden = false;
    this.value = '';
    this.id = '';
    this.dataset = {};
    this.isFragment = false;
  }
  get childElementCount() { return this.children.length; }
  set innerHTML(value) {
    if (value === '') this.children.length = 0;
    this._html = value;
  }
  get innerHTML() { return this._html || ''; }
  /* 浏览器里 textContent 会剥掉标签、还原实体；这里照着做一份简化版。 */
  get textContent() {
    if (this._text !== undefined) return this._text;
    const html = this._html || '';
    if (!html) return this.children.map((c) => c.textContent || '').join('');
    return html
      .replace(/<[^>]*>/g, '')
      .replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>')
      .replace(/&quot;/g, '"').replace(/&#39;/g, "'");
  }
  set textContent(value) { this._text = value; }
  appendChild(child) {
    this.children.push(child);
    return child;
  }
  removeChild(child) {
    const index = this.children.indexOf(child);
    if (index >= 0) this.children.splice(index, 1);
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
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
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

/* ---------------------- 加载 photo_map.js 拿 PhotoMap ---------------------- */

function loadPhotoMap() {
  const sandbox = { console };
  vm.createContext(sandbox);
  vm.runInContext(
    'window = globalThis; document = { addEventListener() {}, querySelector() { return null; } };',
    sandbox
  );
  vm.runInContext(fs.readFileSync(PHOTO_MAP_JS, 'utf8'), sandbox);
  return sandbox.PhotoMap;
}

/* ---------------------- 抠出待确认区的渲染逻辑 ---------------------- */

/* 把抠出来的循环包成一个可调用的函数。
 * shownPending 在 shell.js 里是 renderLists() 的局部变量，
 * 所以这里把它当参数传进去，而不是塞进 vm 的全局。
 * dupCount 用来模拟「这张照片还有几份副本」。 */
function makeRenderer(shownPending, dupCount = 0) {
  const html = fs.readFileSync(SHELL, 'utf8');
  /* 从「重复照片折叠」那几行开始抠 —— pendingCopies / pendingShown
     都在这里定义，是循环的前置。 */
  const marker = 'const pendingSplit = splitDuplicates(shownPending);';
  const start = html.indexOf(marker);
  const end = html.indexOf('pendingList.appendChild(pendingFragment);', start);
  assert.ok(start > 0 && end > start, 'shell.js 里找不到待确认区渲染循环');
  const body = html.slice(start, end);
  const source = 'function renderPendingStub(shownPending) {' +
    ' const pendingFragment = document.createDocumentFragment();' +
    ' const showDuplicates = true;' +
    ' ' + body +
    ' pendingList.appendChild(pendingFragment);' +
    ' }';

  const document = new StubDocument();
  const pendingList = document.getElementById('pending-list');
  const opened = [];
  const context = vm.createContext({
    document,
    console,
    pendingList,
    PhotoMap: loadPhotoMap(),
    PENDING: shownPending,
    PHOTOS: [],
    openLocate(key) { opened.push(key); },
    splitDuplicates(list) { return { copies: [], representatives: list }; },
    duplicateCount() { return dupCount; },
  });
  vm.runInContext(source, context);
  context.renderPendingStub(shownPending);
  return { box: pendingList, opened };
}

/* ---------------------- 用例 ---------------------- */

const CANDIDATE = {
  key: 'k1',
  name: 'H1_01.jpg',
  thumb: '',
  kind: 'photo',
  candidate: {
    lat: 30.25, lon: 120.13, confidence: '很可能',
    source_name: 'H1_01.jpg 与 H1_02.jpg 之间',
    kind: 'interpolated', kind_label: '时间插值', delta_seconds: 0,
  },
};

test('待确认行按行显示依据类型与来源', () => {
  const { box } = makeRenderer([CANDIDATE]);
  const rows = box.querySelectorAll('.pending');
  assert.equal(rows.length, 1);
  const head = rows[0].querySelector('.cand-head');
  const detail = rows[0].querySelector('.cand-detail');
  assert.ok(head, '要有依据类型那一行');
  assert.ok(detail, '要有来源那一行');
  assert.match(head.textContent, /时间插值/);
  assert.match(head.textContent, /很可能/);
  assert.match(detail.textContent, /H1_01\.jpg 与 H1_02\.jpg 之间/);
});

test('待确认行的依据类型按可靠度分色', () => {
  const { box } = makeRenderer([CANDIDATE]);
  const kind = box.querySelectorAll('.pending')[0].querySelector('.cand-kind');
  assert.match(kind.className, /tier-strong/);
});

test('弱依据（目录地名）显示为最弱一档', () => {
  const { box } = makeRenderer([{
    ...CANDIDATE,
    candidate: {
      lat: 30.25, lon: 120.13, confidence: '存疑',
      source_name: '目录名里的地名', kind: 'place_name',
      kind_label: '目录地名', delta_seconds: 0,
    },
  }]);
  const kind = box.querySelectorAll('.pending')[0].querySelector('.cand-kind');
  assert.match(kind.className, /tier-weak/);
});

test('没有候选时给手动标点的提示', () => {
  const { box } = makeRenderer([{ ...CANDIDATE, candidate: null }]);
  const row = box.querySelectorAll('.pending')[0];
  assert.match(row.textContent, /没有可推断的候选位置/);
  assert.equal(row.querySelector('.cand-head'), null);
});

test('待确认行仍能点开定位浮层', () => {
  const { box, opened } = makeRenderer([CANDIDATE]);
  const row = box.querySelectorAll('.pending')[0];
  row.dispatch('click', {});
  assert.equal(opened.length, 1);
  assert.equal(opened[0], 'k1');
});

/* -- 副本提示：2026-12-19 拆分依据显示时踩过的坑 ---------------------- */
/* 「还有 N 份重复」这半句以前是拼在依据摘要后面的，
   拆分显示时若把它留在候选分支里，「没有候选的行」就丢了这句提示
   （e2e_dup_copies.mjs 抓到的真实回归）。 */
test('副本提示与有没有候选无关', () => {
  const withCandidate = makeRenderer([CANDIDATE], 2);
  const withoutCandidate = makeRenderer([{ ...CANDIDATE, candidate: null }], 2);
  assert.match(withCandidate.box.querySelectorAll('.pending')[0].textContent, /还有 2 份重复/);
  assert.match(withoutCandidate.box.querySelectorAll('.pending')[0].textContent, /还有 2 份重复/);
});

test('副本提示是这一行的第一个 hint（与改动前的观感一致）', () => {
  const { box } = makeRenderer([{ ...CANDIDATE, candidate: null }], 2);
  const first = box.querySelectorAll('.pending')[0].querySelector('.hint');
  assert.ok(first, '要有 hint 元素');
  assert.match(first.textContent, /还有 2 份重复/);
});

test('没有副本时不显示副本提示', () => {
  const { box } = makeRenderer([CANDIDATE], 0);
  assert.doesNotMatch(box.querySelectorAll('.pending')[0].textContent, /份重复/);
});
