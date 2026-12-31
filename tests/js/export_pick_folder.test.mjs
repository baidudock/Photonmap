/* 右键导出「先选文件夹再保存」的前端流程（2026-12-31）。
 *
 * 用户反馈：「右键导出，文件直接下载到了某人文件夹，
 * 我希望可以让我选择文件夹再下载」。
 *
 * 覆盖：
 *  1. 桌面模式 + 右键导出（info.pickFolder）→ 先弹目录浏览面板，
 *     选好文件夹后带着 target_dir 落盘
 *  2. 用户取消 → 不落盘（不静默写回下载目录）
 *  3. 工具条「导出」（视野导出，不带 pickFolder）→ 行为不变，
 *     直接落到全局导出目录，请求体里没有 target_dir
 *  4. 浏览器模式 → 仍走原来的浏览器下载通道，不弹面板
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SHELL = path.join(HERE, '..', '..', 'photonmap', 'templates', 'shell.js');

const EXPORT_BLOCK_START = '/* ------------------------------------------- 导出文件位置与桌面落盘 */';
const EXPORT_HELPER_START = '/* 生成一份 JSON 文件下载。文件名带日期，方便留好几份、不会互相覆盖。 */';
const BROWSE_BLOCK_START = '/* ---------------------------------------------------------------- 照片文件夹 */';

/* 从真实源码抠出要测的三段（都要精确，否则会带进一堆无关的 DOM 依赖）：
   1. 导出落盘那一段（EXPORT_PREFS / handleMapExport / pickExportFolder）
   2. 目录浏览那一段（BROWSE_MODE / browseTo / loadBrowseDrives）
   3. 面板按钮的点击处理（browse-pick / browse-cancel）
   中间用标记切开，只保留真正相关的那几段。 */
function loadExportShell({ desktop = true, askEachTime = false } = {}) {
  const html = fs.readFileSync(SHELL, 'utf8');
  const exportStart = html.indexOf(EXPORT_BLOCK_START);
  const exportEnd = html.indexOf(EXPORT_HELPER_START, exportStart);
  const browseStart = html.indexOf(BROWSE_BLOCK_START);
  const pickStart = html.indexOf("document.getElementById('browse-pick').addEventListener");
  const cancelStart = html.indexOf("document.getElementById('browse-cancel').addEventListener");
  const browseEnd = html.indexOf('loadFolders();', browseStart) + 'loadFolders();'.length;
  const pickEnd = html.indexOf('loadFolders();', pickStart);
  assert.ok(exportStart > 0 && exportEnd > exportStart, 'shell.js 里找不到导出落盘那段');
  assert.ok(browseStart > exportEnd, 'shell.js 里找不到目录浏览那段');
  assert.ok(pickStart > browseStart && cancelStart > browseStart, 'shell.js 里找不到浏览面板的按钮处理');

  const source = [
    html.slice(exportStart, exportEnd),
    html.slice(browseStart, browseEnd),
    html.slice(cancelStart, pickEnd),
    html.slice(pickStart, pickEnd),
  ].join('\n');

  const calls = {
    fetch: [], toasts: [], notices: [], alerts: [], posted: [],
  };
  const listeners = {};
  const els = {};

  const head = { textContent: '' };
  const msg = { textContent: '' };

  function el(id) {
    if (els[id]) return els[id];
    const node = {
      id, textContent: '', value: '', disabled: false, hidden: false,
      checked: false, files: [], className: '', dataset: {}, innerHTML: '',
      children: [],
      appendChild(child) { this.children.push(child); return child; },
      querySelector(sel) {
        if (sel === '.head') return head;
        if (sel === '.msg') return msg;
        return null;
      },
      addEventListener(ev, fn) { (listeners[id + ':' + ev] = listeners[id + ':' + ev] || []).push(fn); },
      remove() {},
      click() {},
    };
    els[id] = node;
    return node;
  }

  const document = {
    getElementById: el,
    createElement(tag) {
      return {
        tagName: tag, textContent: '', className: '', style: {}, id: '',
        appendChild() {}, remove() {}, addEventListener() {}, click() {},
      };
    },
    body: {
      classList: { contains: (c) => desktop && c === 'native-menu-mode' },
      appendChild(node) { calls.notices.push(node); },
    },
  };

  const context = vm.createContext({
    console,
    document,
    window: { location: { origin: 'http://127.0.0.1:9999' } },
    SESSION: 'test-session',
    PhotoMap: { toast(msg) { calls.toasts.push(msg); } },    setTimeout,
    clearTimeout,
    alert(msg) { calls.alerts.push(String(msg)); },
    /* 浏览器模式的下载通道要一个 frame.contentWindow 才能 postMessage */
    frame: { contentWindow: { postMessage() { calls.posted.push(true); } } },
    async fetch(url, opts) {
      const body = opts && opts.body ? JSON.parse(opts.body) : null;
      calls.fetch.push({ url, opts, body });
      if (url === '/api/export/prefs') {
        return {
          ok: true,
          json: async () => ({
            ok: true, export_dir: 'D:\\默认导出', configured_dir: 'D:\\默认导出',
            default_dir: 'D:\\默认导出', ask_each_time: askEachTime,
          }),
        };
      }
      if (url === '/api/export/save') {
        return { ok: true, json: async () => ({ ok: true, path: (body.target_dir || 'D:\\默认导出') + '\\out.kml' }) };
      }
      if (url === '/api/browse') {
        /* 浏览接口返回的 path 就是「当前所在目录」——
           browseTo 会把它写进 browseCurrent，面板点「保存到这个文件夹」
           时用的就是它。 */
        return {
          ok: true,
          json: async () => ({
            ok: true, path: 'D:\\我选的文件夹', parent: 'D:\\',
            dirs: [{ name: '子目录', path: 'D:\\我选的文件夹\\子目录' }],
          }),
        };
      }
      return { ok: true, json: async () => ({}) };
    },
  });
  /* 抠出的源码里会用 window.location.origin（postMessage 的目标源），
     所以 window 要单独给，不能让 context.window = context 把它盖掉。 */
  vm.runInContext(source, context);
  return { els, calls, listeners, context };
}

/* 造一个「乱序返回」的 /api/browse：先发的请求后到，且两次返回不同目录。
   面板打开时会先 browseTo(全局导出目录)，用户随后又 browseTo(别的目录)，
   两个请求谁先回不确定 —— 少了请求序号保护，先发后到的那个会把面板位置覆盖回去
   （踩过：target_dir 变成全局导出目录，而不是用户选的那个）。 */
function loadExportShellWithRacyBrowse() {
  const base = loadExportShell();
  const context = base.context;
  const origFetch = context.fetch;
  const seen = [];
  context.fetch = async function (url, opts) {
    if (String(url) !== '/api/browse') return origFetch(url, opts);
    const body = JSON.parse(opts.body);
    const index = seen.length;
    seen.push(body.path);
    const path = body.path;
    return new Promise((resolve) => {
      /* 第一个请求延迟最久，后面的先回 —— 制造乱序 */
      setTimeout(() => {
        resolve({
          ok: true,
          json: async () => ({ ok: true, path: path, parent: 'D:\\', dirs: [] }),
        });
      }, 60 - index * 30);
    });
  };
  return { ...base, context, seen };
}

function fire(listeners, id, ev) {
  const fns = listeners[id + ':' + ev] || [];
  return Promise.all(fns.map((fn) => fn({})));
}

/* 等面板把当前目录读到（browseTo 是异步的：先 /api/browse 再写 browseCurrent） */
async function waitBrowseReady(calls) {
  for (let i = 0; i < 50; i++) {
    if (calls.fetch.some((c) => c.url === '/api/browse')) {
      await new Promise((r) => setTimeout(r, 5));
      return true;
    }
    await new Promise((r) => setTimeout(r, 5));
  }
  return false;
}

test('右键导出：桌面模式先弹目录面板，选好文件夹后带 target_dir 落盘', async () => {
  const { els, calls, listeners, context } = loadExportShell();
  const handleMapExport = context.handleMapExport;

  const pending = handleMapExport({
    filename: '西湖.kml', content: '<kml/>', mime: 'application/xml',
    count: 1, format: 'KML', reportText: '已导出此点到 KML', pickFolder: true,
  });

  /* 等异步流程跑到「面板已弹出、目录已读到」这一步 */
  assert.ok(await waitBrowseReady(calls), '应当请求目录列表');
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(els['browse'].hidden, false, '右键导出应弹出目录浏览面板');
  assert.match(els['browse'].querySelector('.head').textContent, /保存文件夹/);
  assert.equal(els['browse-pick'].textContent, '保存到这个文件夹');
  assert.equal(calls.fetch.filter((c) => c.url === '/api/export/save').length, 0,
    '还没选文件夹就不该落盘');

  /* 用户挑好文件夹 → 点「保存到这个文件夹」 */
  await fire(listeners, 'browse-pick', 'click');
  await pending;

  const save = calls.fetch.find((c) => c.url === '/api/export/save');
  assert.ok(save, '应当调用落盘接口');
  assert.equal(save.body.target_dir, 'D:\\我选的文件夹', '落盘要带上用户选的目录');
});

test('右键导出：用户取消则不落盘', async () => {
  const { els, calls, listeners, context } = loadExportShell();
  const pending = context.handleMapExport({
    filename: '西湖.kml', content: '<kml/>', mime: 'application/xml',
    count: 1, format: 'KML', reportText: '', pickFolder: true,
  });
  assert.ok(await waitBrowseReady(calls), '应当请求目录列表');
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(els['browse'].hidden, false);

  await fire(listeners, 'browse-cancel', 'click');
  await pending;

  assert.equal(calls.fetch.filter((c) => c.url === '/api/export/save').length, 0,
    '取消后不该落盘');
  assert.equal(els['browse'].hidden, true, '取消后面板要收起');
});

test('工具条视野导出（不带 pickFolder）：行为不变，不弹面板也不带 target_dir', async () => {
  const { els, calls, context } = loadExportShell();
  /* 面板元素先建出来，好断言它没被打开 */
  els['browse'] = { hidden: true };
  await context.handleMapExport({
    filename: 'photos-viewport.kml', content: '<kml/>', mime: 'application/xml',
    count: 3, format: 'KML', reportText: '已导出 3 个点到 KML',
  });
  assert.equal(els['browse'].hidden, true, '视野导出不该弹目录面板');
  const save = calls.fetch.find((c) => c.url === '/api/export/save');
  assert.ok(save, '应当调用落盘接口');
  assert.equal(save.body.target_dir, undefined, '视野导出不带 target_dir（仍落全局目录）');
});

test('浏览器模式：仍走浏览器下载通道，不弹面板也不请求服务端落盘', async () => {
  const { els, calls, context } = loadExportShell({ desktop: false });
  els['browse'] = { hidden: true };
  await context.handleMapExport({
    filename: '西湖.kml', content: '<kml/>', mime: 'application/xml',
    count: 1, format: 'KML', reportText: '已导出', pickFolder: true,
  });
  assert.equal(els['browse'].hidden, true, '浏览器模式不该弹目录面板');
  assert.equal(calls.fetch.filter((c) => c.url === '/api/export/save').length, 0,
    '浏览器模式不请求服务端落盘');
});

test('目录浏览请求乱序返回时：旧结果不覆盖新结果（请求序号保护）', async () => {
  const { els, calls, listeners, context, seen } = loadExportShellWithRacyBrowse();
  const pending = context.handleMapExport({
    filename: '西湖.kml', content: '<kml/>', mime: 'application/xml',
    count: 1, format: 'KML', reportText: '', pickFolder: true,
  });
  /* 面板打开时会先请求一次（全局导出目录） */
  await new Promise((r) => setTimeout(r, 10));
  /* 用户马上切到另一个目录 —— 这次请求会先回来 */
  await context.browseTo('D:\\用户选的目录');
  /* 等两个请求都落地（先发的那次延迟 60ms） */
  await new Promise((r) => setTimeout(r, 150));

  assert.ok(seen.length >= 2, '应当发过两次目录请求', JSON.stringify(seen));
  /* 面板位置应是最后一次请求的目录，不是先发后到的那次 */
  assert.equal(els['browse-path'].value, 'D:\\用户选的目录',
    '面板位置应是最新一次请求的目录（旧结果不得覆盖）');

  await fire(listeners, 'browse-pick', 'click');
  await pending;

  const save = calls.fetch.find((c) => c.url === '/api/export/save');
  assert.ok(save, '应当调用落盘接口');
  assert.equal(save.body.target_dir, 'D:\\用户选的目录',
    '落盘目录应是用户选的那个，不是被旧请求覆盖回去的');
});
