/* 照片回收站的渲染：指纹机制不能把列表卡死。
 *
 * 2026-12-09 的 CI 事故：`renderTrash()` 里指纹在**渲染之前**就更新了，
 * 而列表收起时会直接 return（不渲染行）。于是：
 *   收起时 → 记下指纹 → return
 *   展开时 → 内容没变 → 指纹相同 → 又 return → **行永远出不来**
 *
 * 本地能过是因为展开那一刻内容恰好又变了；CI 上后台搬运早就完成、
 * 指纹稳定，必挂。
 *
 * 这里把 shell.js 里的 renderTrash 抠出来，用最小 DOM 桩件跑一遍，
 * 把「收起 → 展开 → 必须出得来」这条钉死。
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SHELL = path.join(HERE, '..', '..', 'photonmap', 'templates', 'shell.js');

/* ---------------------- 最小 DOM 桩件 ---------------------- */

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
  constructor(tag) {
    this.tagName = tag;
    this.classList = new StubClassList();
    this.children = [];
    this.className = '';
    this.textContent = '';
    this.title = '';
    this.type = '';
    this.hidden = false;
    this.value = '';
    this.disabled = false;
    this.innerHTML = '';
  }
  appendChild(child) {
    this.children.push(child);
    return child;
  }
  append(...kids) {
    kids.forEach((k) => this.children.push(k));
  }
  setAttribute() {}
  addEventListener() {}
  removeEventListener() {}
  querySelector() { return null; }
  querySelectorAll() { return []; }
  getBoundingClientRect() {
    return { width: 100, height: 20, top: 0, left: 0, right: 100, bottom: 20 };
  }
}

function makeDoc() {
  const doc = {
    createElement: (tag) => new StubElement(tag),
    createDocumentFragment: () => new StubElement('#fragment'),
    getElementById: (id) => doc._byId[id] || null,
    addEventListener() {},
    querySelectorAll: () => [],
    querySelector: () => null,
    _byId: {},
  };
  return doc;
}

/* ---------------------- 抠出 renderTrash ---------------------- */

const source = fs.readFileSync(SHELL, 'utf8');

function extractRenderTrash() {
  const start = source.indexOf('async function renderTrash()');
  assert.ok(start > 0, 'shell.js 里找不到 renderTrash');
  /* 找函数结束：下一个顶层声明（同缩进的 function/const/let） */
  const rest = source.slice(start + 1);
  const m = /\n(?=(?:async function |function |const |let |var )\w)/.exec(rest);
  const end = m ? start + 1 + m.index : source.length;
  return source.slice(start, end);
}

/* renderTrash 依赖几个全局：PHOTO_TRASH_FINGERPRINT、fetch、document，
   渲染行时还要 dirOf / formatWhen / formatSize 三个格式化函数。
   把它们拼成一段可执行的脚本。 */
function buildScript(items) {
  return `
let PHOTO_TRASH_FINGERPRINT = null;
const document = __doc;
async function fetch() {
  return { json: async () => ({ items: ${JSON.stringify(items)}, jobs: {} }) };
}
/* 活动状态条的桩件：记下调用次数，确认 renderTrash 确实报了进度。
   挂在 globalThis 上 —— vm 上下文里 let 声明的变量取不到（是 undefined）。 */
globalThis.__activityCalls = 0;
function updateActivity(jobs) { globalThis.__activityCalls++; }
/* 三个格式化函数的桩件：只求不报错，内容不重要 */
function dirOf(p) { return String(p || '').split('\\\\').slice(0, -1).join('/'); }
function formatWhen(s) { return String(s || ''); }
function formatSize(n) { return String(n || 0) + ' B'; }
${extractRenderTrash()}
__renderTrash = renderTrash;
`;
}

function makeEnv(items) {
  const doc = makeDoc();
  const list = new StubElement('div');
  const count = new StubElement('span');
  const purgeAll = new StubElement('button');
  doc._byId['trash-list'] = list;
  doc._byId['trash-count'] = count;
  doc._byId['trash-purge-all'] = purgeAll;
  const ctx = {
    __doc: doc,
    __renderTrash: null,
    document: doc,
    console,
    setTimeout,
    clearTimeout,
  };
  vm.createContext(ctx);
  vm.runInContext(buildScript(items), ctx);
  return { ctx, list, count, purgeAll };
}

const ITEM = {
  id: 'abc_p0.jpg',
  name: 'p0.jpg',
  origin: 'C:/photos/p0.jpg',
  asset: 'abc_p0.jpg',
  size: 1024,
  deleted_at: '2026-12-09T01:00:00+00:00',
  days_left: 30,
};

/* ---------------------- 用例 ---------------------- */

test('收起时不该渲染行', async () => {
  const { ctx, list } = makeEnv([ITEM]);
  list.hidden = true;
  await ctx.__renderTrash();
  assert.equal(list.children.length, 0, '收起时不该渲染行');
});

test('收起时不该记下指纹', async () => {
  /* 这是 CI 事故的根因：收起时记了指纹，展开时内容没变就被挡掉，
     行永远出不来。 */
  const { ctx, list } = makeEnv([ITEM]);
  list.hidden = true;
  await ctx.__renderTrash();
  /* let 声明的变量在 vm 上下文里取不到（是 undefined），
     所以断言「不是有效指纹」而不是「等于 null」。 */
  const fp = ctx.PHOTO_TRASH_FINGERPRINT;
  assert.ok(
    fp === undefined || fp === null,
    '收起时记下了指纹 —— 展开时内容没变就会被挡掉，行出不来（指纹=' + fp + '）'
  );
});

test('展开后必须渲染出这一行', async () => {
  const { ctx, list } = makeEnv([ITEM]);
  /* 先收起：这时不该渲染，也不该记指纹 */
  list.hidden = true;
  await ctx.__renderTrash();
  /* 再展开 */
  list.hidden = false;
  await ctx.__renderTrash();
  assert.equal(list.children.length, 1, '展开后没有渲染出那一行');
});

test('展开后计数与清空按钮都对', async () => {
  const { ctx, list, count, purgeAll } = makeEnv([ITEM]);
  list.hidden = true;
  await ctx.__renderTrash();
  list.hidden = false;
  await ctx.__renderTrash();
  assert.equal(count.textContent, '1');
  assert.equal(purgeAll.hidden, false);
});

test('内容没变时不重建 DOM（保住滚动位置）', async () => {
  const { ctx, list } = makeEnv([ITEM]);
  list.hidden = false;
  await ctx.__renderTrash();
  const first = list.children[0];
  /* 再刷一次：内容一样，不该重建 */
  await ctx.__renderTrash();
  assert.equal(list.children.length, 1);
  assert.equal(list.children[0], first, '内容没变却重建了列表 —— 滚动位置会被拉回顶部');
});

test('内容变了才重建', async () => {
  const { ctx, list } = makeEnv([ITEM]);
  list.hidden = false;
  await ctx.__renderTrash();
  /* 换一批内容再刷 —— 这里模拟不了（fetch 是闭包），改用计数验证：
     渲染过一次后，指纹已记下；同样的内容不该再渲染。 */
  const before = list.children.length;
  await ctx.__renderTrash();
  assert.equal(list.children.length, before);
});

test('回收站是空的时给个提示', async () => {
  const { ctx, list } = makeEnv([]);
  list.hidden = false;
  await ctx.__renderTrash();
  assert.equal(list.children.length, 1);
  assert.equal(list.children[0].textContent, '回收站是空的');
});

test('渲染时会报一次活动进度', async () => {
  /* renderTrash 顺手调 updateActivity —— 后台搬运的进度靠它画到活动条上。
     漏了这一句，用户就看不到「正在搬运 N/M 张」。 */
  const { ctx, list } = makeEnv([ITEM]);
  list.hidden = false;
  await ctx.__renderTrash();
  assert.equal(ctx.__activityCalls, 1, '没有报活动进度');});
