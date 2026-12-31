/* 端到端验证：地图左上角「导入」按钮 → postMessage → 壳页面 → 服务端注册表。
 *
 * 走真实的浏览器（headless Chrome + CDP）与真实的服务端实例（临时工作目录，
 * 不碰用户自己的数据）。验证这些事：
 *   1. 地图工具列里「导入」按钮存在，且排在「导出」下面；
 *   2. 侧栏设置面板里已经没有导入按钮了；
 *   3. 模拟「选文件」：给隐藏输入框塞一个 File 并触发 change，
 *      文件应当被壳页面收下、入库、登记，且不分组；
 *   4. 模拟「选文件夹」：webkitRelativePath 有值时应当按第一段分组；
 *   5. 导入的要素画到了地图上，壳页面也提示了结果。
 *
 * 两个坑：
 *   - 壳页面导入完会弹 alert，模态弹窗会把渲染进程卡住，之后的
 *     Runtime.evaluate 永远不回来 —— 导航前先把 alert 打桩。
 *   - 标签页可能被上一次的弹窗卡死，所以每次用浏览器级会话新开一个干净标签页。
 */

const BASE = process.argv[2];
if (!BASE) {
  console.error('用法: node e2e_import_button.mjs http://127.0.0.1:PORT [cdp地址]');
  process.exit(2);
}
const CDP = process.argv[3] || 'http://127.0.0.1:9333';

function connect(wsUrl) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(wsUrl);
    ws.addEventListener('open', () => resolve(ws));
    ws.addEventListener('error', () => reject(new Error('websocket 连接失败')));
  });
}

let seq = 0;
function makeSender(ws) {
  const pending = new Map();
  ws.addEventListener('message', (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.id && pending.has(msg.id)) {
      const { resolve, reject } = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error) reject(new Error(JSON.stringify(msg.error)));
      else resolve(msg.result);
    }
  });
  return function send(method, params, sessionId) {
    seq += 1;
    const id = seq;
    const payload = { id, method, params: params || {} };
    if (sessionId) payload.sessionId = sessionId;
    return new Promise((resolve, reject) => {
      pending.set(id, { resolve, reject });
      ws.send(JSON.stringify(payload));
    });
  };
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

const results = [];
function check(name, ok, detail) {
  results.push({ name, ok: !!ok, detail: detail === undefined ? '' : String(detail) });
  console.log((ok ? '  ok   ' : '  FAIL ') + name +
    (detail !== undefined ? '  → ' + detail : ''));
}

/* 浏览器级连接：新建一个干净标签页，免得被上次的模态弹窗卡死 */
const version = await fetch(CDP + '/json/version').then((r) => r.json());
const ws = await connect(version.webSocketDebuggerUrl);
const send = makeSender(ws);

const created = await send('Target.createTarget', { url: 'about:blank' });
const attached = await send('Target.attachToTarget', {
  targetId: created.targetId,
  flatten: true
});
const session = attached.sessionId;

await send('Page.enable', {}, session);
await send('Runtime.enable', {}, session);
/* 壳页面导入完会弹 alert —— 弹窗会阻塞渲染进程，后面的 evaluate 就再也回不来。
   先把 alert 换成收集器，把弹出的文字记下来（最后还要核对内容）。 */
await send('Page.addScriptToEvaluateOnNewDocument', {
  source: `
    window.__alerts = [];
    window.alert = function (text) { window.__alerts.push(String(text)); };
  `
}, session);
await send('Page.navigate', { url: BASE + '/' }, session);
await sleep(4000);

async function evaluate(expression) {
  const res = await send('Runtime.evaluate', {
    expression,
    awaitPromise: true,
    returnByValue: true
  }, session);
  if (res.exceptionDetails) {
    throw new Error('页面里抛异常: ' +
      JSON.stringify(res.exceptionDetails.exception || res.exceptionDetails));
  }
  return res.result.value;
}

/* 1) 地图工具列的按钮顺序 */
const tools = await evaluate(`(() => {
  const frame = document.getElementById('mapframe');
  const doc = frame && frame.contentDocument;
  const box = doc && doc.querySelector('.pm-map-tools');
  if (!box) return { ok: false, labels: [] };
  return {
    ok: true,
    labels: Array.from(box.children).map((c) => (c.tagName === 'SELECT' ? c.value : c.textContent))
  };
})()`);
check('地图工具列里存在「导入」按钮', tools.ok && tools.labels.includes('导入'),
  JSON.stringify(tools.labels));
check('地图工具列里存在「导入目录」按钮（浏览模式的对话框选不了文件夹）',
  tools.ok && tools.labels.includes('导入目录'), JSON.stringify(tools.labels));
check('「导入」排在「导出」下面',
  tools.ok && tools.labels.indexOf('导入') > tools.labels.indexOf('导出'),
  JSON.stringify(tools.labels));
check('没有光秃秃的「文件夹」按钮', tools.ok && !tools.labels.includes('文件夹'),
  JSON.stringify(tools.labels));

/* 1b) 导出格式是个小按钮，点一下轮换 —— 原生下拉框有 81px 宽，
       在这列 38px 的小按钮里比例完全不对 */
const fmt = await evaluate(`(() => {
  const doc = document.getElementById('mapframe').contentDocument;
  const btn = doc && doc.querySelector('.pm-export-format');
  if (!btn) return { ok: false };
  const before = btn.textContent;
  const width = Math.round(btn.getBoundingClientRect().width);
  btn.click();
  const after = btn.textContent;
  btn.click();
  return { ok: true, tag: btn.tagName, width: width, before: before, after: after,
           back: btn.textContent };
})()`);
check('导出格式不是原生下拉框', fmt.ok && fmt.tag === 'BUTTON', JSON.stringify(fmt));
check('导出格式按钮点一下能轮换格式',
  fmt.ok && fmt.before === 'KML' && fmt.after === 'JSON' && fmt.back === 'KML',
  JSON.stringify(fmt));
check('导出格式按钮的宽度与同列按钮相称',
  fmt.ok && fmt.width <= 60, '宽度=' + fmt.width + 'px');

/* 2) 侧栏没有导入按钮；地点列表独立于设置面板，排在统计之上 */
const sidebar = await evaluate(`(() => {
  const settings = document.getElementById('settings');
  const places = document.getElementById('places-list');
  const stats = document.getElementById('stats-block');
  return {
    hasFilesBtn: !!document.getElementById('geo-import-files'),
    hasFolderBtn: !!document.getElementById('geo-import-folder'),
    placesOutsideSettings: !!places && !settings.contains(places),
    placesAboveStats: !!places && !!stats &&
      !!(places.compareDocumentPosition(stats) & Node.DOCUMENT_POSITION_FOLLOWING)
  };
})()`);
check('侧栏没有「导入文件」按钮', !sidebar.hasFilesBtn);
check('侧栏没有「导入文件夹」按钮', !sidebar.hasFolderBtn);
check('地点列表独立于设置面板', sidebar.placesOutsideSettings);
check('地点列表排在统计之上', sidebar.placesAboveStats);

/* 3) 模拟选文件：在地图页的隐藏输入框里塞一个 File 并触发 change */
const picked = await evaluate(`(() => {
  const frame = document.getElementById('mapframe');
  const win = frame.contentWindow;
  const doc = frame.contentDocument;
  /* 浏览模式入口：普通多选输入框，不带 webkitdirectory */
  const input = doc.querySelector('input.pm-geo-file-input');
  if (!input) return { ok: false, why: '地图页里没有浏览模式的文件输入框' };
  const kml = '<kml><Placemark><name>西湖</name><Point><coordinates>120.13,30.25</coordinates></Point></Placemark></kml>';
  const file = new win.File([kml], '西湖.kml', { type: 'application/vnd.google-earth.kml+xml' });
  const dt = new win.DataTransfer();
  dt.items.add(file);
  input.files = dt.files;
  input.dispatchEvent(new win.Event('change', { bubbles: true }));
  return { ok: true, count: input.files.length };
})()`);
check('地图页的文件输入框接受了选中的文件', picked.ok, JSON.stringify(picked));

await sleep(2500);

/* 4) 文件应当进了服务端的注册表 */
const reg = await fetch(BASE + '/api/geofiles').then((r) => r.json());
const entries = reg.entries || [];
check('选中的文件已入库并登记', entries.length === 1,
  '条目数=' + entries.length + ' ' +
  JSON.stringify(entries.map((e) => ({ rel: e.rel, folder: e.folder }))));
if (entries.length) {
  check('直接选的文件没有文件夹分组', !entries[0].folder, JSON.stringify(entries[0].folder));
  check('保留原文件名', String(entries[0].rel || '').endsWith('西湖.kml'),
    JSON.stringify(entries[0].rel));
}

/* 5) 模拟选文件夹：目录模式先弹文件清单，确认后才按第一段分组入库 */
const picked2 = await evaluate(`(() => {
  const frame = document.getElementById('mapframe');
  const win = frame.contentWindow;
  const doc = frame.contentDocument;
  /* 目录模式入口：带 webkitdirectory 的那个 */
  const input = doc.querySelector('input[webkitdirectory]');
  if (!input) return { ok: false, why: '地图页里没有目录模式的文件输入框' };
  const kml = '<kml><Placemark><name>青岛</name><Point><coordinates>120.38,36.07</coordinates></Point></Placemark></kml>';
  const file = new win.File([kml], '青岛.kml', { type: 'application/vnd.google-earth.kml+xml' });
  /* 目录模式选中时浏览器才会给 webkitRelativePath，克隆出来的要补上 */
  Object.defineProperty(file, 'webkitRelativePath', { value: '旅行/2024/青岛.kml' });
  const dt = new win.DataTransfer();
  dt.items.add(file);
  input.files = dt.files;
  input.dispatchEvent(new win.Event('change', { bubbles: true }));
  return { ok: true };
})()`);
check('地图页的文件输入框接受了带相对路径的文件', picked2.ok);

/* 目录模式会先弹清单面板：用户得先看清文件夹里有哪些文件 */
const panel = await evaluate(`(() => {
  const doc = document.getElementById('mapframe').contentDocument;
  const wrap = doc.querySelector('.pm-geo-pick');
  if (!wrap) return { ok: false, why: '没有文件清单面板' };
  const rows = Array.from(doc.querySelectorAll('.pm-geo-pick-row'));
  const names = rows.map((r) => {
    const n = r.querySelector('.pm-geo-pick-name');
    return n ? n.textContent : '';
  });
  return { ok: true, hidden: wrap.hidden, names: names };
})()`);
check('选文件夹时弹出文件清单面板', panel.ok && panel.hidden === false, JSON.stringify(panel));
check('清单里能看到文件夹里的具体文件',
  !!(panel.names && panel.names.includes('旅行/2024/青岛.kml')), JSON.stringify(panel.names));

/* 清单确认之后才入库 */
await evaluate(`(() => {
  const doc = document.getElementById('mapframe').contentDocument;
  const btn = doc.querySelector('.pm-geo-pick-ok');
  if (btn) btn.click();
  return true;
})()`);

await sleep(2500);

const reg2 = await fetch(BASE + '/api/geofiles').then((r) => r.json());
const entries2 = reg2.entries || [];
const folderEntry = entries2.find((e) => String(e.rel || '').includes('旅行'));
check('选文件夹时按相对路径的第一段分组',
  !!folderEntry && folderEntry.folder === '旅行',
  JSON.stringify(entries2.map((e) => ({ rel: e.rel, folder: e.folder }))));
check('文件夹里的文件保留完整相对路径',
  !!folderEntry && String(folderEntry.rel).includes('旅行/2024/青岛.kml'),
  JSON.stringify(folderEntry && folderEntry.rel));

/* 5b) 浏览模式一次选多个文件：用户在系统对话框里已经挑好了，
       这里直接入库，不再多弹一层清单面板 */
const picked3 = await evaluate(`(() => {
  const frame = document.getElementById('mapframe');
  const win = frame.contentWindow;
  const doc = frame.contentDocument;
  const input = doc.querySelector('input.pm-geo-file-input');
  if (!input) return { ok: false, why: '没有浏览模式的文件输入框' };
  const dt = new win.DataTransfer();
  for (const name of ['黄山.kml', '苏州.kml']) {
    const kml = '<kml><Placemark><name>' + name + '</name>' +
      '<Point><coordinates>118,30</coordinates></Point></Placemark></kml>';
    dt.items.add(new win.File([kml], name,
      { type: 'application/vnd.google-earth.kml+xml' }));
  }
  input.files = dt.files;
  /* 数量要在 dispatch 之前取：change 处理器会清空 input.value，
     文件列表随之被清掉（否则连续选同一个文件不再触发 change）。 */
  const count = input.files.length;
  input.dispatchEvent(new win.Event('change', { bubbles: true }));
  return { ok: true, count: count };
})()`);
check('浏览模式一次选了多个文件', picked3.ok && picked3.count === 2, JSON.stringify(picked3));

await sleep(2500);

const panelHidden = await evaluate(`(() => {
  const doc = document.getElementById('mapframe').contentDocument;
  const wrap = doc.querySelector('.pm-geo-pick');
  return { present: !!wrap, hidden: wrap ? wrap.hidden : true };
})()`);
check('浏览模式多选不再弹清单面板',
  panelHidden.hidden === true, JSON.stringify(panelHidden));

const reg3 = await fetch(BASE + '/api/geofiles').then((r) => r.json());
const looseEntries = (reg3.entries || []).filter((e) =>
  /黄山|苏州/.test(String(e.rel || '')));
check('浏览模式选的文件都入库了', looseEntries.length === 2,
  JSON.stringify((reg3.entries || []).map((e) => ({ rel: e.rel, folder: e.folder }))));
check('浏览模式没有目录层级，不分组',
  looseEntries.length === 2 && looseEntries.every((e) => !e.folder),
  JSON.stringify(looseEntries.map((e) => ({ rel: e.rel, folder: e.folder }))));

/* 6) 地图上应当画出导入的要素 */
const drawn = await evaluate(`(() => {
  const doc = document.getElementById('mapframe').contentDocument;
  const marks = doc.querySelectorAll('.leaflet-marker-icon, .pm-geo-marker, path');
  return { count: marks.length };
})()`);
check('导入的要素画到地图上了', drawn.count > 0, '标记数=' + drawn.count);

/* 7) 壳页面应当给过导入成功的提示 */
const alerts = await evaluate('window.__alerts || []');
check('导入完成后壳页面提示过结果', alerts.length > 0, JSON.stringify(alerts));

/* 8) 侧栏地点列表的按钮比例：行内小控件不能被撑成整行，
       展开/收起按钮上要带文件夹名。地点已移出设置面板，
       所以设置面板保持收起时这些控件依然可见、量得到宽度。 */
const sidebarSizes = await evaluate(`(() => {
  const places = document.getElementById('places-list');
  const acts = [];
  places.querySelectorAll('.place-act, .place-folder-act').forEach(function (el) {
    acts.push(Math.round(el.getBoundingClientRect().width));
  });
  const toggles = [];
  places.querySelectorAll('.place-toggle').forEach(function (el) {
    toggles.push({ w: Math.round(el.getBoundingClientRect().width),
                   text: (el.textContent || '').trim() });
  });
  return { acts: acts, toggles: toggles,
           settingsHidden: document.getElementById('settings').hidden };
})()`);
check('设置面板收起时地点列表仍可见',
  sidebarSizes.settingsHidden && sidebarSizes.acts.length > 0,
  'settingsHidden=' + sidebarSizes.settingsHidden +
  ' acts=' + JSON.stringify(sidebarSizes.acts));
check('地点列表的行内小控件没有被撑成整行',
  sidebarSizes.acts.length > 0 && sidebarSizes.acts.every((w) => w <= 64),
  JSON.stringify(sidebarSizes.acts));
check('展开/收起按钮上带文件夹名',
  sidebarSizes.toggles.length > 0 &&
  sidebarSizes.toggles.every((t) => t.text.length > 1),
  JSON.stringify(sidebarSizes.toggles));

/* 收尾：关掉测试标签页，别留一堆空窗口 */
await send('Target.closeTarget', { targetId: created.targetId });
/* 关掉 WebSocket，否则事件循环一直被吊着，进程不退出 */
ws.close();

const failed = results.filter((r) => !r.ok);
console.log('\n' + (failed.length ? failed.length + ' 项未通过' : '全部通过') +
  '（共 ' + results.length + ' 项）');
/* 用 exitCode 而不是 process.exit()：stdout 接到管道时是异步写的，
   process.exit() 会把还没刷出去的输出丢掉。 */
process.exitCode = failed.length ? 1 : 0;
