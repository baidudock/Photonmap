/* 定位浮层里的「换一个候选位置」按钮组。
 *
 * 背景：这一栏是**证据候选**（时间插值、同一张图、目录地名、人工标定、
 * AI 识别地名……），每条都带依据说明，用户靠它判断该点哪个。
 *
 * 2026-12-17 抽出这个函数的原因：AI 识别之后候选会变（多出「AI 识别地名」
 * 这一类），得能重画一遍而不用重新打开浮层。以前这段代码内嵌在 openLocate
 * 里，AI 识别那阵子另写了一份渲染，两处各画各的。
 *
 * 重点验三件事：
 *   1. 每条候选都渲染出置信度、来源与依据类型
 *   2. 点候选直接落点（坐标已是浮层底图基准，服务端换算过）
 *   3. 没有候选时这一栏清空，不留残渣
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
    this.isFragment = false;
  }
  get childElementCount() { return this.children.length; }
  set innerHTML(value) {
    if (value === '') this.children.length = 0;
    this._html = value;
  }
  get innerHTML() { return this._html || ''; }
  /* 2026-12-19：候选改成 innerHTML 渲染后，断言要从 HTML 里取纯文本。
     浏览器里 textContent 会自动去掉标签，这里照着做一份简化版：
     去标签、还原实体。没有单独设过 textContent 时才用 HTML 里的文字。 */
  get textContent() {
    if (this._text !== undefined) return this._text;
    const html = this._html || '';
    if (!html) return '';
    return html
      .replace(/<[^>]*>/g, '')
      .replace(/&amp;/g, '&')
      .replace(/&lt;/g, '<')
      .replace(/&gt;/g, '>')
      .replace(/&quot;/g, '"')
      .replace(/&#39;/g, "'");
  }
  set textContent(value) { this._text = value; }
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

/* ---------------------- 抠出候选渲染逻辑 ---------------------- */

/* 加载 photo_map.js 拿 PhotoMap（2026-12-19）。
 * 候选渲染现在用到 PhotoMap.esc 与 PhotoMap.candidateTier，
 * 抠出来的片段在 vm 里独立跑，得把这个全局补进去 ——
 * 生产环境里 shell.js 与 photo_map.js 是一起加载的，本来就有。 */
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

function loadCandidates() {
  const html = fs.readFileSync(SHELL, 'utf8');
  const start = html.indexOf('/* 渲染浮层里的「换一个候选位置」按钮组。');
  const end = html.indexOf('async function openLocate(key)');
  assert.ok(start > 0 && end > start, 'shell.js 里找不到候选渲染那一段');

  const source = html.slice(start, end);

  const document = new StubDocument();
  const points = [];
  /* locateCands 在 shell.js 里是模块级常量（指向 #locate-cands），
   * 抠出来的片段只用到它，这里补一个等价物。 */
  const locateCands = document.getElementById('locate-cands');

  const context = vm.createContext({
    document,
    console,
    locateCands,
    PhotoMap: loadPhotoMap(),
    setPoint(lat, lon) { points.push({ lat, lon }); },
  });
  vm.runInContext(source, context);

  const api = vm.runInContext('({ renderLocateCandidates })', context);
  const box = document.getElementById('locate-cands');
  return { api, box, points };
}

/* ---------------------- 用例 ---------------------- */

test('候选逐条渲染出置信度、来源与依据类型', () => {
  const { api, box } = loadCandidates();
  api.renderLocateCandidates({
    candidates: [
      {
        lat: 30.24, lon: 120.14, confidence: '很可能',
        source_name: 'IMG_0001.jpg 与 IMG_0002.jpg 之间',
        kind_label: '时间插值', delta_seconds: 0,
      },
      {
        lat: 30.25, lon: 120.15, confidence: '可能',
        source_name: 'AI 识别「西湖」', kind_label: 'AI 识别地名', delta_seconds: 0,
      },
    ],
  });
  const rows = box.querySelectorAll('button');
  assert.equal(rows.length, 2);
  assert.match(rows[0].textContent, /很可能/);
  assert.match(rows[0].textContent, /时间插值/);
  assert.match(rows[1].textContent, /AI 识别地名/);
  assert.match(rows[1].textContent, /AI 识别「西湖」/);
});

test('点候选直接落点', () => {
  const { api, box, points } = loadCandidates();
  api.renderLocateCandidates({
    candidates: [
      { lat: 30.24, lon: 120.14, confidence: '可能', source_name: 'AI 识别「西湖」',
        kind_label: 'AI 识别地名', delta_seconds: 0 },
    ],
  });
  box.querySelectorAll('button')[0].dispatch('click', {});
  assert.equal(points.length, 1);
  assert.equal(points[0].lat, 30.24);
  assert.equal(points[0].lon, 120.14);
});

test('有时间差时标出相差多少分钟', () => {
  const { api, box } = loadCandidates();
  api.renderLocateCandidates({
    candidates: [
      { lat: 31, lon: 121, confidence: '可能', source_name: 'IMG_0009.jpg',
        kind_label: '时间邻近', delta_seconds: 600 },
    ],
  });
  assert.match(box.querySelectorAll('button')[0].textContent, /相差 10 分钟/);
});

test('没有候选时这一栏清空，不留残渣', () => {
  const { api, box } = loadCandidates();
  api.renderLocateCandidates({
    candidates: [
      { lat: 31, lon: 121, confidence: '可能', source_name: 'x',
        kind_label: '时间邻近', delta_seconds: 0 },
    ],
  });
  assert.equal(box.querySelectorAll('button').length, 1);
  api.renderLocateCandidates({ candidates: [] });
  assert.equal(box.querySelectorAll('button').length, 0);
  assert.equal(box.innerHTML, '');
});

test('传入 undefined 也不报错', () => {
  const { api, box } = loadCandidates();
  api.renderLocateCandidates(undefined);
  assert.equal(box.querySelectorAll('button').length, 0);
});

/* ---------------------- AI 识别不能覆盖候选列表 ---------------------- */

/* 抠出 AI 识别那一段，验证它**不动** #locate-cands。
 *
 * 背景（2026-12-17）：AI 识别原来把结果渲染进 #locate-cands，
 * 直接 `innerHTML = ...` 覆盖掉——用户点一次「AI 识别地名」，
 * 证据候选（时间插值、目录地名、人工标定……）就全没了，
 * 而且没法恢复。修法是让 AI 结果走 #locate-hits（搜索结果那一栏），
 * 候选那一栏保持不动。 */
function loadAiHandler() {
  const html = fs.readFileSync(SHELL, 'utf8');
  const start = html.indexOf("document.getElementById('locate-ai').addEventListener");
  assert.ok(start > 0, 'shell.js 里找不到 AI 识别那一段');
  const end = html.indexOf("locateSearch.addEventListener('keydown'", start);
  assert.ok(end > start, '找不到 AI 识别那一段的结束位置');

  const source = html.slice(start, end);

  const document = new StubDocument();
  const points = [];
  const candsBox = document.getElementById('locate-cands');
  const hitsBox = document.getElementById('locate-hits');
  const searchInput = document.getElementById('locate-search');
  const alerts = [];
  const notes = [];

  const context = vm.createContext({
    document,
    console,
    alert(message) { alerts.push(message); },
    locateCands: candsBox,
    locateSearch: searchInput,
    locateAiKey: 'photo-1',
    SESSION: 'sess',
    PENDING: [],
    setPoint(lat, lon) { points.push({ lat, lon }); },
    toOverlay(lat, lon) { return { lat, lon }; },
    renderLocateHits(hits) {
      hitsBox.hidden = !hits || !hits.length;
      hitsBox._hits = hits || [];
    },
    async refreshNow() { /* 数据已刷新 */ },
    /* locateAiNote 在 shell.js 里是模块级变量（提示文本），
     * 抠出来的片段只写它，这里补一个等价的存法。 */
    renderAiNote() { notes.push(context.locateAiNote); },
  });
  context.locateAiNote = '';

  /* fetch 换成假的：返回两条地名，其中一条带坐标 */
  context.fetch = async () => ({
    ok: true,
    json: async () => ({
      ok: true,
      suggestions: ['西湖', '断桥'],
      places: [
        { name: '西湖', lat: 30.24, lon: 120.14, label: '西湖' },
      ],
    }),
  });

  vm.runInContext(source, context);
  const button = document.getElementById('locate-ai');
  /* AI 处理器是 async 的，事件派发不等它完成 —— 拿到处理器本身来 await */
  const handler = vm.runInContext(
    "document.getElementById('locate-ai').listeners.get('click')[0]",
    context
  );
  return { button, candsBox, hitsBox, searchInput, alerts, points, context, handler, notes };
}

test('AI 识别不会清空候选列表', async () => {
  const { handler, candsBox, alerts } = loadAiHandler();
  /* 先摆两条证据候选进去 */
  candsBox.innerHTML = '<div>证据候选</div>';
  candsBox.children.push({ tagName: 'button' });

  await handler.call({ disabled: false, textContent: 'AI 识别地名' });

  /* 候选那一栏还在 —— AI 结果去了 #locate-hits */
  assert.ok(candsBox.innerHTML.includes('证据候选'), 'AI 识别不该覆盖候选列表');
  assert.equal(candsBox.children.length, 1);
});

test('AI 识别把地名放进搜索结果那一栏', async () => {
  const { handler, hitsBox, points, notes } = loadAiHandler();
  await handler.call({ disabled: false, textContent: 'AI 识别地名' });
  /* 只有一条结果时直接落点并收起列表（不用让用户多点一次） */
  assert.equal(hitsBox.hidden, true);
  assert.equal(points.length, 1, '应该已经落点');
  assert.equal(points[0].lat, 30.24);
  assert.equal(points[0].lon, 120.14);
  /* 落点后要说明 AI 认为这是哪儿 —— 标记落在地图上，
     用户看不到这句就不知道 AI 猜的是什么 */
  assert.ok(notes.length > 0, '应该有落点提示');
  assert.match(notes[notes.length - 1], /西湖/);
});

test('多条结果时列在搜索结果栏让用户挑', async () => {
  const { handler, hitsBox, context } = loadAiHandler();
  context.fetch = async () => ({
    ok: true,
    json: async () => ({
      ok: true,
      suggestions: ['西湖', '断桥'],
      places: [
        { name: '西湖', lat: 30.24, lon: 120.14, label: '西湖' },
        { name: '断桥', lat: 30.26, lon: 120.15, label: '断桥' },
      ],
    }),
  });
  await handler.call({ disabled: false, textContent: 'AI 识别地名' });
  assert.equal(hitsBox.hidden, false, '多条结果应列出来让用户挑');
  assert.equal(hitsBox._hits.length, 2);
});

test('解析不出坐标的地名填进搜索框', async () => {
  const { handler, searchInput, alerts } = loadAiHandler();
  await handler.call({ disabled: false, textContent: 'AI 识别地名' });
  /* 「断桥」没解析出坐标 → 填进搜索框让用户自己搜 */
  assert.equal(searchInput.value, '断桥');
  /* 「西湖」解析成功了，已经直接落点，不必再提醒 */
  assert.equal(alerts.length, 0, alerts.join(' | '));
});

test('全部地名都解析不出坐标时提醒用户', async () => {
  const { handler, searchInput, alerts, context } = loadAiHandler();
  /* 换成全都查不到坐标的假响应 */
  context.fetch = async () => ({
    ok: true,
    json: async () => ({
      ok: true,
      suggestions: ['虚构地名'],
      places: [],
    }),
  });
  await handler.call({ disabled: false, textContent: 'AI 识别地名' });
  assert.equal(searchInput.value, '虚构地名');
  assert.equal(alerts.length, 1, alerts.join(' | '));
  assert.match(alerts[0], /没能定位到具体位置/);
});

/* ------------------------------------------------------------------ */
/* 2026-12-19：依据可视化（分行 + 按可靠度分色）                          */
/* ------------------------------------------------------------------ */

test('候选按行显示依据类型与来源，不挤在一行里', () => {
  const { api, box } = loadCandidates();
  api.renderLocateCandidates({
    candidates: [
      {
        lat: 30.24, lon: 120.14, confidence: '很可能',
        source_name: 'IMG_0001.jpg 与 IMG_0002.jpg 之间',
        kind: 'interpolated', kind_label: '时间插值', delta_seconds: 0,
      },
    ],
  });
  const html = box.querySelectorAll('button')[0].innerHTML;
  /* 依据类型与来源分成两个元素，不在同一个文本节点里 */
  assert.match(html, /cand-kind/);
  assert.match(html, /cand-detail/);
  assert.match(html, /时间插值/);
  assert.match(html, /IMG_0001\.jpg 与 IMG_0002\.jpg 之间/);
});

test('依据类型按可靠度分色：时间插值最强、目录地名最弱', () => {
  const { api, box } = loadCandidates();
  api.renderLocateCandidates({
    candidates: [
      { lat: 1, lon: 2, confidence: '很可能', source_name: 'a',
        kind: 'interpolated', kind_label: '时间插值', delta_seconds: 0 },
      { lat: 1, lon: 2, confidence: '存疑', source_name: 'b',
        kind: 'place_name', kind_label: '目录地名', delta_seconds: 0 },
      { lat: 1, lon: 2, confidence: '可能', source_name: 'c',
        kind: 'ai_name', kind_label: 'AI 识别地名', delta_seconds: 0 },
    ],
  });
  const rows = box.querySelectorAll('button');
  assert.match(rows[0].innerHTML, /tier-strong/);
  assert.match(rows[1].innerHTML, /tier-weak/);
  assert.match(rows[2].innerHTML, /tier-medium/);
});

test('候选顺序与点击行为不变（依据展示不影响排序）', () => {
  const { api, box, points } = loadCandidates();
  api.renderLocateCandidates({
    candidates: [
      { lat: 10, lon: 20, confidence: '很可能', source_name: 'first',
        kind: 'interpolated', kind_label: '时间插值', delta_seconds: 0 },
      { lat: 30, lon: 40, confidence: '可能', source_name: 'second',
        kind: 'place_name', kind_label: '目录地名', delta_seconds: 60 },
    ],
  });
  const rows = box.querySelectorAll('button');
  assert.equal(rows.length, 2);
  /* 顺序按服务端给的来，前端不自己重排 */
  assert.match(rows[0].innerHTML, /first/);
  assert.match(rows[1].innerHTML, /second/);
  rows[1].dispatch('click', {});
  assert.equal(points.length, 1);
  assert.equal(points[0].lat, 30);
});

test('候选里的用户可控文本被转义，不会拼成 HTML', () => {
  const { api, box } = loadCandidates();
  api.renderLocateCandidates({
    candidates: [
      { lat: 1, lon: 2, confidence: '可能',
        source_name: '<img src=x onerror=alert(1)>',
        kind: 'folder', kind_label: '同目录', delta_seconds: 0 },
    ],
  });
  const html = box.querySelectorAll('button')[0].innerHTML;
  assert.ok(!html.includes('<img'), '不该出现未转义的标签');
  assert.match(html, /&lt;img/);
});

test('缺少 kind 时按中等等级显示，不报错', () => {
  const { api, box } = loadCandidates();
  api.renderLocateCandidates({
    candidates: [
      { lat: 1, lon: 2, confidence: '可能', source_name: 'x', delta_seconds: 0 },
    ],
  });
  const html = box.querySelectorAll('button')[0].innerHTML;
  assert.match(html, /tier-medium/);
});
