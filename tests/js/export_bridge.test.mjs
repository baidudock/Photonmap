/* 地图「导出」的前端桥接单测：
 * 1. 给了 onSaveExport 桥接时：内容、文件名、计数交给桥接，不在 iframe 里直接 <a download>
 * 2. 没给桥接（如静态页或纯前端调用）时：保持原来的 <a download> 下载与成功提示
 * 3. 收到壳页面回发的 photonmap:export-download 消息时：触发本地下载并给出指定提示；跨源消息忽略
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import Geo from '../../photonmap/templates/geo_import.js';

function makeEl(tag) {
  const node = {
    tagName: tag, children: [], listeners: {}, attrs: {}, style: {},
    className: '', value: '', files: [], disabled: false, hidden: false,
    clientWidth: 1000, clientHeight: 800, _text: '',
    setAttribute(k, v) { node.attrs[k] = v; },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(node.attrs, k) ? node.attrs[k] : null; },
    appendChild(c) { node.children.push(c); return c; },
    remove() {
      if (node.parentNode) {
        const i = node.parentNode.children.indexOf(node);
        if (i >= 0) node.parentNode.children.splice(i, 1);
      }
    },
    addEventListener(type, fn) { (node.listeners[type] = node.listeners[type] || []).push(fn); },
    click() { (node.listeners.click || []).forEach((fn) => fn({})); },
    getBoundingClientRect() { return { width: node.clientWidth, height: node.clientHeight }; },
    querySelector(sel) {
      const want = sel.replace(/^\./, '');
      const walk = (n) => {
        for (const c of n.children) {
          if (c.className === want) return c;
          const hit = walk(c);
          if (hit) return hit;
        }
        return null;
      };
      return walk(node);
    },
  };
  Object.defineProperty(node, 'textContent', {
    get() { return node._text; },
    set(v) { node._text = String(v); node.children = []; },
  });
  return node;
}

function makeAdapter() {
  const container = makeEl('div');
  return {
    container,
    fromPixel(x, y) { return { lat: 31.0 - y * 0.001, lon: 120.0 + x * 0.001 }; },
    getZoom() { return 12; },
    on() {}, off() {},
    addMarker() { return {}; },
    removeMarker() {}, addLine() { return {}; }, removeLine() {}, fitBounds() {},
  };
}

function setupEnv() {
  const savedDoc = globalThis.document;
  const savedWin = globalThis.window;
  const savedURL = globalThis.URL;
  const winListeners = {};
  const downloads = [];
  const statuses = [];
  globalThis.document = {
    createElement(tag) {
      const el = makeEl(tag);
      if (tag === 'a') {
        el.click = function () { downloads.push({ filename: el.download, href: el.href }); };
      }
      return el;
    },
    body: makeEl('body'),
  };
  globalThis.window = {
    location: { origin: 'http://127.0.0.1:9999' },
    addEventListener(type, fn) { (winListeners[type] = winListeners[type] || []).push(fn); },
    PhotoMap: { toast(text) { statuses.push(text); } },
  };
  globalThis.URL = {
    createObjectURL() { return 'blob:test-export'; },
    revokeObjectURL() {},
  };
  return {
    downloads, statuses, winListeners,
    restore() {
      globalThis.document = savedDoc;
      globalThis.window = savedWin;
      globalThis.URL = savedURL;
    },
  };
}

function mountForExport(opts) {
  const container = makeEl('div');
  Geo.mount(container, makeAdapter(), Object.assign({
    convert: (lat, lon) => ({ lat, lon }),
    system: 'wgs84',
    live: true,
    getPhotos: () => [
      { name: 'a.jpg', lat: 30.5, lon: 120.5, taken_at: '2026-05-01 10:00:00' },
    ],
    fetch: async () => ({ ok: false, json: async () => ({}) }),
  }, opts));
  const tools = container.querySelector('.pm-map-tools');
  const btn = tools.children.find((c) => c.textContent === '导出');
  assert.ok(btn, '应当有「导出」按钮');
  return btn;
}

test('有 onSaveExport 桥接时：交给桥接，不在本地触发 <a download>', async () => {
  const env = setupEnv();
  try {
    const saved = [];
    const btn = mountForExport({ onSaveExport: (info) => saved.push(info) });
    btn.click();
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(saved.length, 1);
    assert.ok(saved[0].filename.endsWith('.kml'));
    assert.ok(saved[0].content.includes('<kml'));
    assert.equal(saved[0].count, 1);
    assert.equal(saved[0].format, 'KML');
    /* 工具条「导出」（视野导出）不弹文件夹选择 —— 行为与原来一致 */
    assert.equal(saved[0].pickFolder, false);
    assert.equal(env.downloads.length, 0, '桥接模式下不该在 iframe 本地直接下载');
  } finally {
    env.restore();
  }
});

test('无桥接时：保持原有 <a download> 下载与已导出提示', async () => {
  const env = setupEnv();
  try {
    const btn = mountForExport({});
    btn.click();
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(env.downloads.length, 1);
    assert.ok(env.downloads[0].filename.endsWith('.kml'));
    assert.ok(env.statuses.some((s) => s.includes('已导出')));
  } finally {
    env.restore();
  }
});

test('收到壳页面 photonmap:export-download 回发时：执行本地下载并回报指定提示，跨源忽略', () => {
  const env = setupEnv();
  try {
    mountForExport({ onSaveExport: () => {} });
    const listeners = env.winListeners.message || [];
    assert.ok(listeners.length >= 1, 'mount 应当注册消息监听');
    for (const fn of listeners) {
      fn({
        origin: 'http://evil.example',
        data: { type: 'photonmap:export-download', filename: 'bad.kml', content: '<kml/>' },
      });
    }
    assert.equal(env.downloads.length, 0, '跨源消息必须忽略');
    for (const fn of listeners) {
      fn({
        origin: 'http://127.0.0.1:9999',
        data: {
          type: 'photonmap:export-download',
          filename: 'fallback.kml', content: '<kml/>', mime: 'application/octet-stream',
          reportText: '已打开「另存为」窗口',
        },
      });
    }
    assert.equal(env.downloads.length, 1);
    assert.equal(env.downloads[0].filename, 'fallback.kml');
    assert.ok(env.statuses.includes('已打开「另存为」窗口'));
  } finally {
    env.restore();
  }
});
