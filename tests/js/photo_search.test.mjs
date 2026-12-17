/* 按文件名筛选照片。
 *
 * 侧栏加了个搜索框：输入即筛选，命中的照片留在列表里，其余隐藏。
 * 筛的是「文件名（去掉扩展名）+ 所在文件夹名」，大小写不敏感，
 * 多个词用空格分开且全部要命中。
 *
 * 这里把 shell.js 里负责筛选的那段逻辑抠出来，配最小 DOM 桩件跑一遍。
 * 重点验三件容易做错的事：
 *   1. 筛选后分组里的下标不能指错照片（点开要是对的那张）
 *   2. 扩展名不该参与匹配（搜「jpg」不该命中所有照片）
 *   3. 筛选只影响侧栏，不影响地图（地图是独立 iframe，本来就解耦）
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
  /* 真实 DOM 里 innerHTML = '' 会清空子节点。
     桩件不实现的话，重画时旧内容会留着，
     「fillGroups 建过就不重建」的守卫就会误判。 */
  set innerHTML(value) {
    if (value === '') this.children.length = 0;
  }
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

/* ---------------------- 抠出筛选逻辑 ---------------------- */

function loadSearch(photos, pending) {
  const html = fs.readFileSync(SHELL, 'utf8');
  const start = html.indexOf('/* ---------------------------------------------------------------- 侧栏 */');
  const end = html.indexOf('/* ---------------------------------------------------------------- 待确认照片批量操作 */');
  assert.ok(start > 0 && end > start, 'shell.js 里找不到侧栏渲染那一段');

  /* 计数措辞的辅助函数在文件顶部定义，侧栏渲染段要用，抽取时一并带上。 */
  const helperStart = html.indexOf('/* 照片与视频分开数');
  const helperEnd = html.indexOf('let PENDING');
  assert.ok(helperStart > 0 && helperEnd > helperStart, 'shell.js 里找不到顶部的计数辅助函数');
  const source = html.slice(helperStart, helperEnd) + html.slice(start, end);

  const document = new StubDocument();
  const storage = new Map();
  const localStorage = {
    getItem: (k) => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => storage.set(k, String(v)),
  };

  /* 记录每次渲染出来的照片名，用来验「列表里显示了哪些照片」 */
  const rendered = [];
  const PhotoMap = {
    renderList(container, items) {
      rendered.push(...items.map((p) => p.name));
      items.forEach((photo) => {
        const row = new StubElement('div', document);
        row.textContent = photo.name;
        container.appendChild(row);
      });
    },
    coord: { convert: (lat, lon) => ({ lat, lon }) },
  };

  const context = vm.createContext({
    document,
    localStorage,
    PhotoMap,
    PHOTOS: photos,
    PENDING: pending || [],
    PHOTO_SYSTEM: 'wgs84',
    gotoPoint() {},
    openLocate() {},
    console,
  });
  vm.runInContext(source, context);

  const api = vm.runInContext(
    '({ renderLists, photoStem, queryTerms, matchesQuery, filterPhotos, setQuery })',
    context
  );
  return { api, document, rendered, storage };
}

function makePhotos(spec) {
  const photos = [];
  Object.entries(spec).forEach(([folder, names]) => {
    names.forEach((name, i) => {
      photos.push({
        key: folder + '/' + i,
        name,
        folder,
        lat: 30 + i / 1000,
        lon: 120 + i / 1000,
      });
    });
  });
  return photos;
}

/* ---------------------- 纯函数：用例 ---------------------- */

test('photoStem 去掉扩展名', () => {
  const { api } = loadSearch([]);
  assert.equal(api.photoStem('海边.jpg'), '海边');
  assert.equal(api.photoStem('海边.JPEG'), '海边');
  assert.equal(api.photoStem('海边'), '海边');
  /* 开头或结尾的点不算扩展名 */
  assert.equal(api.photoStem('.gitignore'), '.gitignore');
  assert.equal(api.photoStem('照片.'), '照片.');
  assert.equal(api.photoStem(''), '');
  assert.equal(api.photoStem(null), '');
});

test('queryTerms 按空格拆词并全小写', () => {
  const { api } = loadSearch([]);
  /* 数组是在 vm 沙箱里建的，与本文件的 Array 不是同一 realm，
     deepEqual 会因原型不同而失败 —— 统一比 JSON。 */
  const terms = (q) => JSON.parse(JSON.stringify(api.queryTerms(q)));
  assert.deepEqual(terms('青岛 海'), ['青岛', '海']);
  assert.deepEqual(terms('  青岛   海  '), ['青岛', '海']);
  assert.deepEqual(terms(''), []);
  assert.deepEqual(terms('   '), []);
  assert.deepEqual(terms('ABC'), ['abc']);
});

test('matchesQuery 大小写不敏感，且忽略扩展名', () => {
  const { api } = loadSearch([]);
  const terms = api.queryTerms('Qingdao');
  assert.ok(api.matchesQuery({ name: 'qingdao-beach.jpg' }, terms));
  assert.ok(api.matchesQuery({ name: 'QINGDAO.jpg' }, terms));
  /* 扩展名不该参与匹配 */
  const jpg = api.queryTerms('jpg');
  assert.equal(api.matchesQuery({ name: '海边.jpg' }, jpg), false);
});

test('matchesQuery 多个词必须全部命中', () => {
  const { api } = loadSearch([]);
  const both = api.queryTerms('青岛 海');
  assert.ok(api.matchesQuery({ name: '青岛海边.jpg' }, both));
  /* 只命中一个不算 */
  assert.equal(api.matchesQuery({ name: '青岛车站.jpg' }, both), false);
});

test('matchesQuery 也匹配文件夹名', () => {
  const { api } = loadSearch([]);
  const terms = api.queryTerms('旅行');
  assert.ok(api.matchesQuery({ name: 'IMG_0001.jpg', folder: '旅行' }, terms));
});

test('空筛选词时全部命中', () => {
  const { api } = loadSearch([]);
  const photos = [{ name: 'a.jpg' }, { name: 'b.jpg' }];
  assert.equal(api.filterPhotos(photos, []).length, 2);
});

/* ---------------------- 渲染：用例 ---------------------- */

test('筛选后列表只显示命中的照片', () => {
  const photos = makePhotos({
    旅行: ['青岛海边.jpg', '青岛车站.jpg', '厦门鼓浪屿.jpg'],
  });
  const { api, rendered } = loadSearch(photos);

  api.setQuery('青岛');
  api.renderLists();

  assert.deepEqual(JSON.parse(JSON.stringify(rendered)), ['青岛海边.jpg', '青岛车站.jpg']);
});

test('筛选按文件夹分组，命中项归到自己的文件夹', () => {
  const photos = makePhotos({
    旅行: ['青岛海边.jpg', '厦门.jpg'],
    工作: ['青岛会议.jpg'],
  });
  const { api, rendered } = loadSearch(photos);

  api.setQuery('青岛');
  api.renderLists();

  /* 两个文件夹各建一条分组行，照片分散在两组里 */
  assert.equal(rendered.length, 2, '应渲染出两张照片');
  assert.deepEqual(
    JSON.parse(JSON.stringify(rendered)).sort(),
    ['青岛会议.jpg', '青岛海边.jpg']
  );
});

test('没有命中时不建任何照片行', () => {
  const photos = makePhotos({ 旅行: ['青岛.jpg'] });
  const { api, rendered } = loadSearch(photos);

  api.setQuery('不存在的地名');
  api.renderLists();

  /* 没有命中的照片，一个文件夹都建不出来，
     自然也就没有任何照片行 —— 不是「建了空的列表」。 */
  assert.equal(rendered.length, 0, '不该渲染出任何照片行');
});

test('筛选期间的临时展开不写回本地状态', () => {
  /* 筛选时强制展开文件夹只为让用户看见结果，
     这个状态是临时的：清掉筛选后不该把「全展开」记成用户的偏好。 */
  const photos = makePhotos({ 旅行: ['青岛.jpg', '厦门.jpg'] });
  const { api, storage } = loadSearch(photos);

  api.setQuery('青岛');
  api.renderLists();

  assert.equal(
    storage.get('photonmap:open-photo-groups'),
    undefined,
    '筛选时不该记住一级块的展开状态'
  );
  assert.equal(
    storage.get('photonmap:open-photo-folders'),
    undefined,
    '筛选时不该记住文件夹的展开状态'
  );
});

test('清空筛选后恢复成原来的折叠状态', () => {
  const photos = makePhotos({ 旅行: ['青岛.jpg', '厦门.jpg'] });
  const { api, rendered } = loadSearch(photos);

  api.setQuery('青岛');
  api.renderLists();
  const afterFilter = rendered.length;

  api.setQuery('');
  api.renderLists();

  /* 一级块默认是收起的（几百个文件夹全展开会卡），
     清掉筛选后回到折叠状态，照片行不重建 —— 这是既有设计。 */
  assert.ok(afterFilter >= 1, '筛选时应渲染出命中的照片');
  assert.equal(
    rendered.length,
    afterFilter,
    '清空后回到折叠状态，不该再多渲染照片行'
  );
});

test('筛选后计数显示「命中数 / 总数」', () => {
  const photos = makePhotos({ 旅行: ['青岛.jpg', '厦门.jpg', '北京.jpg'] });
  const { api, document } = loadSearch(photos);

  api.setQuery('青岛');
  api.renderLists();

  const count = document.getElementById('count').textContent;
  assert.ok(count.includes('1'), '计数里应有命中数：' + count);
  assert.ok(count.includes('3'), '计数里应有总数：' + count);
  assert.ok(count.includes('筛选出'), '筛选时计数文案应变化：' + count);
});

test('没有筛选时计数仍是原来的文案', () => {
  const photos = makePhotos({ 旅行: ['青岛.jpg', '厦门.jpg'] });
  const { api, document } = loadSearch(photos);

  api.renderLists();
  const count = document.getElementById('count').textContent;
  assert.ok(count.includes('已定位'), '未筛选时应是原来的文案：' + count);
  assert.ok(!count.includes('筛选出'), '未筛选时不该出现筛选文案：' + count);
});

test('待确认列表也受筛选影响', () => {
  const photos = makePhotos({ 旅行: ['青岛.jpg'] });
  const pending = makePhotos({ 待定: ['青岛待定.jpg', '厦门待定.jpg'] });
  const { api, document } = loadSearch(photos, pending);

  api.setQuery('青岛');
  api.renderLists();

  const pendingCount = document.getElementById('pending-count').textContent;
  assert.equal(pendingCount, '1', '待确认列表应只剩命中的一张');
});

test('筛选后点开照片定位到的是对的那张', () => {
  /* 这是最容易做错的一处：分组内用下标反查照片，
     筛选后如果还拿全局下标，就会点开另一张照片。 */
  const photos = makePhotos({
    旅行: ['青岛海边.jpg', '青岛车站.jpg', '厦门鼓浪屿.jpg'],
  });

  const html = fs.readFileSync(SHELL, 'utf8');
  const start = html.indexOf('/* ---------------------------------------------------------------- 侧栏 */');
  const end = html.indexOf('/* ---------------------------------------------------------------- 待确认照片批量操作 */');
  /* 顶部计数辅助函数一并抽进来，理由同上。 */
  const helperStart = html.indexOf('/* 照片与视频分开数');
  const helperEnd = html.indexOf('let PENDING');
  const source = html.slice(helperStart, helperEnd) + html.slice(start, end);

  const document = new StubDocument();
  const storage = new Map();
  const localStorage = {
    getItem: (k) => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => storage.set(k, String(v)),
  };

  const gotoed = [];
  const opened = [];
  const PhotoMap = {
    renderList(container, items, onOpen) {
      items.forEach((photo, i) => {
        const row = new StubElement('div', document);
        row.textContent = photo.name;
        row.onOpen = () => onOpen(i);
        container.appendChild(row);
      });
    },
    coord: { convert: (lat, lon) => ({ lat, lon }) },
  };

  const context = vm.createContext({
    document,
    localStorage,
    PhotoMap,
    PHOTOS: photos,
    PENDING: [],
    PHOTO_SYSTEM: 'wgs84',
    gotoPoint(lat, lon) { gotoed.push([lat, lon]); },
    openLocate(key) { opened.push(key); },
    console,
  });
  vm.runInContext(source, context);

  const api = vm.runInContext('({ renderLists, setQuery })', context);

  api.setQuery('厦门');
  api.renderLists();

  /* 找出渲染出来的「厦门鼓浪屿.jpg」那一行，触发它的 onOpen */
  const list = document.getElementById('list');
  const rows = [];
  (function walk(node) {
    node.children.forEach((child) => {
      if (child.onOpen) rows.push(child);
      walk(child);
    });
  })(list);

  assert.equal(rows.length, 1, '筛选后应只剩一行');
  assert.equal(rows[0].textContent, '厦门鼓浪屿.jpg');

  rows[0].onOpen();

  /* 厦门那张的坐标：photos 数组里的第 2 条（index 2 → lat 30.002） */
  assert.equal(gotoed.length, 1, '应只定位一次');
  assert.ok(
    Math.abs(gotoed[0][0] - 30.002) < 1e-9,
    '定位到的应是「厦门鼓浪屿.jpg」，实际 lat=' + gotoed[0][0]
  );
});
