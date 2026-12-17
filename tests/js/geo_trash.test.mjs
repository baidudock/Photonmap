/* 地点回收站：删除的地点列在设置里的回收站区，保留 30 天。
 *
 * 以前删除地点只弹一条「可撤销」提示条：30 秒后自动收起，页面上再也找不到
 * 入口（东西还在服务端回收站里，但用户不知道去哪儿捞）。用户反馈
 * 「老出现可撤销提示」很烦 —— 现在没有提示条了，回收站区是常驻的。
 *
 * 这里把 shell.js 里负责渲染回收站的那段抠出来，配最小 DOM 桩件跑一遍。
 * 重点验四件事：
 *   1. 每条被删的地点都列出来（用户想找的是「我删的那个文件」）
 *   2. 显示还剩几天过期
 *   3. 同一次删除的多个文件归到一组，只挂一个「恢复」按钮
 *   4. 恢复按钮把批次 token 传给服务端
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
    this.disabled = false;
    this.isFragment = false;
  }
  get childElementCount() { return this.children.length; }
  set innerHTML(value) {
    if (value === '') this.children.length = 0;
    this._html = value;
  }
  get innerHTML() { return this._html || ''; }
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
  click() { this.dispatch('click', { target: this }); }
  /* 找出所有 className 命中 cls 的后代 */
  all(cls) {
    const out = [];
    const walk = (node) => {
      for (const child of node.children) {
        if (String(child.className).split(/\s+/).includes(cls)) out.push(child);
        walk(child);
      }
    };
    walk(this);
    return out;
  }
  /* 递归收集文本 */
  get text() {
    let out = this.textContent || '';
    for (const child of this.children) out += ' ' + child.text;
    return out.replace(/\s+/g, ' ').trim();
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

/* ---------------------- 抠出回收站渲染逻辑 ---------------------- */

function loadGeoTrash() {
  const html = fs.readFileSync(SHELL, 'utf8');
  const start = html.indexOf('/* ---------------------------------------------------------------- 地点回收站');
  /* 段落终点不能取下一个大标题（「侧栏」在 862 行）：中间还夹着「导入」
     整段，那里引用了 geoInput 等外层变量，抠出来跑必然报 ReferenceError。
     回收站段的真实边界是紧随其后的「按文件聚合」注释。 */
  const end = html.indexOf('/* 按文件聚合：一个文件可能有多个地点，操作按钮只挂一次 */');
  assert.ok(start > 0 && end > start, 'shell.js 里找不到地点回收站那一段');

  const source = html.slice(start, end);

  const document = new StubDocument();
  const calls = [];
  const toasts = [];

  const context = vm.createContext({
    document,
    console,
    confirm: () => true,
    alert: (msg) => { calls.push({ alert: msg }); },
    geoAction: async (action, extra) => {
      calls.push({ action, extra });
      return { ok: true, restored: 1, removed: 1 };
    },
    PhotoMap: { toast: (msg) => { toasts.push(msg); } },
  });
  vm.runInContext(source, context);

  const api = vm.runInContext(
    '({ renderGeoTrash, geoTrashList, geoTrashCount, geoTrashPurgeAll })',
    context
  );
  return { api, document, calls, toasts };
}

/* ---------------------- 用例 ---------------------- */

test('回收站区列出被删的地点', () => {
  const { api } = loadGeoTrash();
  api.renderGeoTrash([
    { token: 't1', name: '旅行/西湖.kml', days_left: 29, at: 100 },
  ]);
  assert.equal(api.geoTrashCount.textContent, '1');
  assert.equal(api.geoTrashList.hidden, false);
  const rows = api.geoTrashList.all('trash-row');
  assert.equal(rows.length, 1);
  assert.match(rows[0].text, /旅行\/西湖\.kml/);
});

test('显示还剩几天过期', () => {
  const { api } = loadGeoTrash();
  api.renderGeoTrash([
    { token: 't1', name: '旅行/西湖.kml', days_left: 12, at: 100 },
  ]);
  const rows = api.geoTrashList.all('trash-row');
  assert.match(rows[0].text, /12 天后过期/);
});

test('同一次删除的多个文件归到一组，只挂一个恢复按钮', () => {
  const { api } = loadGeoTrash();
  api.renderGeoTrash([
    { token: 't1', rel: 'a.kml', name: '旅行/西湖.kml', days_left: 29, at: 100 },
    { token: 't1', rel: 'b.kml', name: '旅行/灵隐寺.kml', days_left: 29, at: 100 },
    { token: 't2', rel: 'c.kml', name: '别处/断桥.kml', days_left: 5, at: 200 },
  ]);
  /* 恢复是按批次的：两个批次各一个，绝不随文件数增加 */
  const all = api.geoTrashList.all('acts').length;
  const restoreBtns = api.geoTrashList.all('acts').reduce((sum, box) => {
    const btn = box.children.find((c) => c.textContent === '恢复');
    return sum + (btn ? 1 : 0);
  }, 0);
  assert.equal(restoreBtns, 2, '两个批次各一个恢复按钮');
  assert.ok(all >= 2, 'acts 容器数 = ' + all);
  const rows = api.geoTrashList.all('trash-row');
  /* 批次一：组标题 + 第二个文件单独一行；批次二：组标题一行 */
  assert.equal(rows.length, 3);
  assert.match(rows[0].text, /旅行\/西湖\.kml 等 2 项/);
});

test('每个文件都有「彻底删除」，带的是自己那一条的 rel', () => {
  const { api } = loadGeoTrash();
  api.renderGeoTrash([
    { token: 't1', rel: '旅行/西湖.kml', name: '旅行/西湖.kml', days_left: 29, at: 100 },
    { token: 't1', rel: '旅行/灵隐寺.kml', name: '旅行/灵隐寺.kml', days_left: 29, at: 100 },
  ]);
  const rows = api.geoTrashList.all('trash-row');
  assert.equal(rows.length, 2, '两条文件各占一行');
  rows.forEach((row, index) => {
    /* 组标题行的 acts 里是「恢复 + 彻底删除」，后续行只有「彻底删除」，
       所以按文字找，别按位置取。 */
    const btn = row.children
      .filter((c) => c.className === 'acts')
      .flatMap((c) => c.children)
      .find((c) => c && c.textContent === '彻底删除');
    assert.ok(btn, '第 ' + index + ' 行没有彻底删除按钮');
    assert.equal(btn.className, 'danger');
  });
});

test('点恢复把批次 token 传给服务端', () => {
  const { api, calls } = loadGeoTrash();
  api.renderGeoTrash([
    { token: 'tok-abc', name: '旅行/西湖.kml', days_left: 29, at: 100 },
  ]);
  const acts = api.geoTrashList.all('acts');
  const button = acts[0].children[0];
  assert.equal(button.textContent, '恢复');
  button.click();
  /* geoAction 是 async，等一拍让它跑完 */
  return new Promise((resolve) => setTimeout(resolve, 10)).then(() => {
    const call = calls.find((c) => c.action === 'restore');
    assert.ok(call, '应当调了 restore');
    assert.equal(call.extra.token, 'tok-abc');
  });
});

test('回收站为空时列表收起、计数为 0、清空按钮隐藏', () => {
  const { api } = loadGeoTrash();
  api.renderGeoTrash([]);
  assert.equal(api.geoTrashCount.textContent, '0');
  assert.equal(api.geoTrashList.hidden, true);
  assert.equal(api.geoTrashPurgeAll.hidden, true);
});

test('地点名里的尖括号被转义，不会当成 HTML', () => {
  const { api } = loadGeoTrash();
  api.renderGeoTrash([
    { token: 't1', name: '<script>alert(1)</script>', days_left: 3, at: 100 },
  ]);
  const rows = api.geoTrashList.all('trash-row');
  /* 走的是 textContent，页面上只会显示字面量，不会变成可执行脚本 */
  assert.ok(rows[0].text.includes('<script>'), '应当按字面量显示');
});

test('没有 geo-undo 撤销条了', () => {
  /* 用户反馈「老出现可撤销提示」—— 提示条整条拿掉，不是藏起来 */
  const html = fs.readFileSync(SHELL, 'utf8');
  assert.ok(!html.includes('showUndoBar'), 'shell.js 里不该再有 showUndoBar');
  assert.ok(!html.includes('geo-undo'), 'shell.js 里不该再有 geo-undo');

  const shellHtml = fs.readFileSync(
    path.join(HERE, '..', '..', 'photonmap', 'templates', 'shell.html'),
    'utf8'
  );
  assert.ok(!shellHtml.includes('geo-undo'), 'shell.html 里不该再有 geo-undo');
});
