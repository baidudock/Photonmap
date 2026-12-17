/* 侧栏照片列表的层级结构。
 *
 * 已定位照片按文件夹分组，而文件夹可能有几百个 —— 全平铺在侧栏里
 * 根本没法看。所以所有文件夹收进一个一级折叠块：
 *
 *   照片 4507
 *   └─ ▸ 文件夹（269 个）      ← 一级，收起时不建下面的节点
 *      ├─ ▸ 某个文件夹（135 张） ← 二级，点开才看到照片
 *      └─ ▸ 另一个文件夹（61 张）
 *
 * 这里把 shell.js 里渲染照片列表的那段逻辑抠出来，配最小 DOM 桩件
 * 跑一遍，验证：一级块默认收起、展开才建文件夹节点、各文件夹的展开
 * 状态照旧记住、重画后一级块仍按记住的状态展开。
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
// 壳页面的脚本 2026-12-04 从 shell.html 搬到了独立的 shell.js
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
    this.dataset = {};
    this.id = '';
    this.isFragment = false;
  }
  get childElementCount() { return this.children.length; }
  appendChild(child) {
    /* 真实 DOM 里挂片段是把里面的节点搬过来，不是把片段本身塞进去 */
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
  /* 模拟浏览器：details 的 open 变化会派发 toggle 事件 */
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
  querySelectorAll() { return []; }
  addEventListener() {}
  removeEventListener() {}
}

/* ---------------------- 抠出渲染照片列表那段逻辑 ---------------------- */

function loadLists(photos, storageSeed) {
  const html = fs.readFileSync(SHELL, 'utf8');
  const start = html.indexOf('/* ---------------------------------------------------------------- 侧栏 */');
  const end = html.indexOf('/* ---------------------------------------------------------------- 待确认照片批量操作 */');
  assert.ok(start > 0 && end > start, 'shell.js 里找不到侧栏渲染那一段');

  /* 计数措辞的几个辅助函数定义在文件**顶部**（splitCount / describeMedia /
     describeCounts），但侧栏渲染段落要用它们。抽取时把这段也带上，
     否则 renderLists 一跑就 `describeMedia is not defined`。
     注意：这是从真实源码里抠，不是复制逻辑。 */
  const helperStart = html.indexOf('/* 照片与视频分开数');
  const helperEnd = html.indexOf('let PENDING');
  assert.ok(helperStart > 0 && helperEnd > helperStart, 'shell.js 里找不到顶部的计数辅助函数');
  const helpers = html.slice(helperStart, helperEnd);

  /* 只取到 renderLists 为止：后面的批量操作用到别的外部函数 */
  const source = helpers + html.slice(start, end);

  const document = new StubDocument();
  const storage = new Map(Object.entries(storageSeed || {}));
  const localStorage = {
    getItem: (k) => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => storage.set(k, String(v)),
  };

  /* renderList 造多少行都行，这里只要它往 inner 里塞东西 */
  const rendered = [];
  const PhotoMap = {
    renderList(container, items) {
      rendered.push(items.length);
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
    PENDING: [],
    PHOTO_SYSTEM: 'wgs84',
    gotoPoint() {},
    openLocate() {},
    console,
  });
  vm.runInContext(source, context);

  const api = vm.runInContext(
    '({ renderLists, loadGroupsOpen, setGroupsOpen, isOpenFolder, setOpenFolder })',
    context
  );
  return { api, document, storage, rendered, context };
}

/* 造一批照片：folder 字段就是分组依据 */
function makePhotos(spec) {
  const photos = [];
  Object.entries(spec).forEach(([folder, count]) => {
    for (let i = 0; i < count; i += 1) {
      photos.push({
        key: folder + '/' + i,
        name: 'p' + i + '.jpg',
        folder: folder,
        lat: 30 + i / 1000,
        lon: 120 + i / 1000,
      });
    }
  });
  return photos;
}

/* 取到侧栏里的照片列表容器 */
function listOf(document) { return document.getElementById('list'); }

/* ---------------------- 用例 ---------------------- */

test('照片列表：所有文件夹收在一个一级折叠块下', () => {
  const photos = makePhotos({ '旅行': 12, '工作': 5, '家': 3 });
  const { api, document } = loadLists(photos);
  api.renderLists();

  const list = listOf(document);
  assert.equal(list.children.length, 1, '侧栏里应只有一个一级折叠块');
  const groupBox = list.children[0];
  assert.equal(groupBox.className, 'photo-groups');
  assert.match(groupBox.children[0].textContent, /文件夹（3 个）/);
});

test('照片列表：一级块默认收起，里面连文件夹节点都不建', () => {
  const photos = makePhotos({ '旅行': 12, '工作': 5, '家': 3 });
  const { api, document, rendered } = loadLists(photos);
  api.renderLists();

  const groupBox = listOf(document).children[0];
  assert.equal(groupBox.open, false, '一级块应默认收起');
  const body = groupBox.children[1];
  assert.equal(body.childElementCount, 0, '收起时不该建文件夹节点');
  assert.equal(rendered.length, 0, '收起时不该建任何照片行');
});

test('照片列表：展开一级块才列出各个文件夹', () => {
  const photos = makePhotos({ '旅行': 12, '工作': 5, '家': 3 });
  const { api, document } = loadLists(photos);
  api.renderLists();

  const groupBox = listOf(document).children[0];
  groupBox.setOpen(true);

  const body = groupBox.children[1];
  assert.equal(body.childElementCount, 3, '展开后应列出三个文件夹');
  const labels = body.children.map((d) => d.children[0].textContent);
  assert.deepEqual(labels, ['旅行（12 张照片）', '工作（5 张照片）', '家（3 张照片）']);
});

test('照片列表：二级文件夹点开才建照片行', () => {
  const photos = makePhotos({ '旅行': 12, '工作': 5 });
  const { api, document, rendered } = loadLists(photos);
  api.renderLists();

  const groupBox = listOf(document).children[0];
  groupBox.setOpen(true);
  assert.equal(rendered.length, 0, '展开一级块还不该建照片行');

  const travel = groupBox.children[1].children[0];
  travel.setOpen(true);
  assert.deepEqual(rendered, [12], '只有点开的文件夹才建照片行');
});

test('照片列表：一级块的展开状态记在本地', () => {
  const photos = makePhotos({ '旅行': 12 });
  const { api, document, storage } = loadLists(photos);
  api.renderLists();

  listOf(document).children[0].setOpen(true);
  assert.equal(storage.get('photonmap:open-photo-groups'), '1');
});

test('照片列表：重画后一级块仍按记住的状态展开', () => {
  const photos = makePhotos({ '旅行': 12, '工作': 5 });
  const first = loadLists(photos);
  first.api.renderLists();
  listOf(first.document).children[0].setOpen(true);

  /* 换一个新实例（相当于刷新页面），状态从 localStorage 里读 */
  const second = loadLists(photos, Object.fromEntries(first.storage));
  second.api.renderLists();

  const groupBox = listOf(second.document).children[0];
  assert.equal(groupBox.open, true, '一级块应按记住的状态展开');
  assert.equal(groupBox.children[1].childElementCount, 2,
    '展开时要把文件夹都建出来');
});

test('照片列表：二级文件夹的展开状态照旧记住', () => {
  const photos = makePhotos({ '旅行': 12, '工作': 5 });
  const first = loadLists(photos);
  first.api.renderLists();
  const groupBox = listOf(first.document).children[0];
  groupBox.setOpen(true);
  groupBox.children[1].children[0].setOpen(true);

  const second = loadLists(photos, Object.fromEntries(first.storage));
  second.api.renderLists();
  const box = listOf(second.document).children[0];
  assert.equal(box.open, true);
  const travel = box.children[1].children[0];
  assert.equal(travel.open, true, '「旅行」应保持展开');
  assert.equal(travel.children[1].childElementCount, 12,
    '展开的文件夹里照片行要建出来');
});

test('照片列表：没有文件夹名时归到「（根目录）」', () => {
  const photos = makePhotos({ '': 4 });
  const { api, document } = loadLists(photos);
  api.renderLists();

  const groupBox = listOf(document).children[0];
  groupBox.setOpen(true);
  const labels = groupBox.children[1].children.map((d) => d.children[0].textContent);
  assert.deepEqual(labels, ['（根目录）（4 张照片）']);
});
