/* 端到端验证：右键照片 / 簇导出 KML（2026-12-31）。
 *
 * 覆盖：
 *  1. 右键缩成一簇的代表标记 → 菜单出现「导出此簇（N 个）」→ 落盘 KML 含簇内全部点位
 *  2. 放大后右键单张照片标记 → 菜单出现「导出此照片」→ 落盘 KML 只含这一张
 *  3. 两条菜单都保留既有的「改动位置 / 复制坐标 / 删除照片」
 *  4. 文件名按反查的分层地址（省_市_区_地名）命名
 *
 * 反查接口用 CDP Fetch 拦截，测试不依赖外网。
 */

import { mkdtempSync, mkdirSync, readdirSync, readFileSync, rmSync } from 'node:fs';
import { panelState, pickFolderInPanel } from './e2e_export_pick_folder_helper.mjs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const BASE = process.argv[2];
if (!BASE) {
  console.error('用法: node e2e_export_photo_cluster.mjs http://127.0.0.1:PORT [cdp地址]');
  process.exit(2);
}
const CDP = process.argv[3] || 'http://127.0.0.1:9333';

const rootTmp = mkdtempSync(join(tmpdir(), 'pm_e2e_pcluster_'));
const exportDir = join(rootTmp, '导出目录');
/* 右键导出会先弹面板让用户选文件夹 —— 单独一个目录，
   用来验证落盘位置确实是用户选的那个。 */
const pickedDir = join(rootTmp, '用户选的目录');
mkdirSync(exportDir, { recursive: true });
mkdirSync(pickedDir, { recursive: true });

function connect(wsUrl) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(wsUrl);
    ws.addEventListener('open', () => resolve(ws));
    ws.addEventListener('error', () => reject(new Error('websocket 连接失败')));
  });
}

let seq = 0;
let pausedHandler = null;
function makeSender(ws) {
  const pending = new Map();
  ws.addEventListener('message', (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.id && pending.has(msg.id)) {
      const { resolve, reject } = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error) reject(new Error(JSON.stringify(msg.error)));
      else resolve(msg.result);
      return;
    }
    if (msg.method === 'Fetch.requestPaused' && pausedHandler) {
      pausedHandler(msg).catch(() => {});
    }
  });
  return function send(method, params, sessionId) {
    const id = ++seq;
    return new Promise((resolve, reject) => {
      pending.set(id, { resolve, reject });
      ws.send(JSON.stringify({ id, method, params: params || {}, sessionId }));
    });
  };
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const results = [];
function check(name, ok, detail) {
  results.push({ name, ok: !!ok });
  console.log((ok ? '  ok   ' : '  FAIL ') + name +
    (detail !== undefined ? '  → ' + String(detail) : ''));
}

async function waitUntil(fn, timeoutMs, label) {
  const deadline = Date.now() + timeoutMs;
  let last = null;
  while (Date.now() < deadline) {
    last = await fn();
    if (last) return last;
    await sleep(250);
  }
  throw new Error('等待超时: ' + label + '（最后状态 ' + JSON.stringify(last) + '）');
}

const version = await fetch(CDP + '/json/version').then((r) => r.json());
const ws = await connect(version.webSocketDebuggerUrl);
const send = makeSender(ws);

const created = await send('Target.createTarget', { url: 'about:blank' });
const attached = await send('Target.attachToTarget', {
  targetId: created.targetId, flatten: true,
});
const session = attached.sessionId;

await send('Page.enable', {}, session);
await send('Runtime.enable', {}, session);
await send('Page.addScriptToEvaluateOnNewDocument', {
  source: 'window.alert = function () {}; window.confirm = function () { return true; };',
}, session);

pausedHandler = async (msg) => {
  const body = Buffer.from(JSON.stringify({
    ok: true, label: '西湖区', source: 'photon',
    detail: '浙江省杭州市西湖区',
    hierarchy: {
      country: '中国', state: '浙江省', city: '杭州市', district: '西湖区'
    }
  })).toString('base64');
  await send('Fetch.fulfillRequest', {
    requestId: msg.params.requestId,
    responseCode: 200,
    responseHeaders: [{ name: 'Content-Type', value: 'application/json' }],
    body,
  }, msg.sessionId || session).catch(() => {});
};
await send('Fetch.enable', {
  patterns: [{ urlPattern: '*/api/geocode/reverse*' }],
}, session);

async function evaluate(expression) {
  const res = await Promise.race([
    send('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true }, session),
    new Promise((_, reject) => setTimeout(() => reject(new Error('evaluate 超时 30s')), 30000)),
  ]);
  if (res.exceptionDetails) {
    throw new Error('页面里抛异常: ' +
      JSON.stringify(res.exceptionDetails.exception || res.exceptionDetails));
  }
  return res.result.value;
}

const postJson = async (path, body) => {
  const res = await fetch(BASE.replace(/\/$/, '') + path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  return { status: res.status, data: await res.json().catch(() => ({})) };
};

let sessionToken = '';
try {
  await send('Page.navigate', { url: BASE.replace(/\/$/, '') + '/' }, session);
  await waitUntil(async () => evaluate(`(() => {
    const f = document.getElementById('mapframe');
    const doc = f && f.contentDocument;
    return !!(doc && doc.querySelector('.pm-map-tools'));
  })()`), 45000, '地图 iframe 就绪');

  await evaluate(`(() => {
    const b = document.querySelector('#tabs button[data-engine="leaflet"]');
    if (b && !b.classList.contains('active') && !b.disabled) b.click();
    return true;
  })()`);
  await sleep(1500);

  sessionToken = await evaluate(`(() => {
    const el = document.getElementById('pm-config');
    try { return JSON.parse(el.textContent).session || ''; } catch (e) { return ''; }
  })()`);
  const rSet = await postJson('/api/export/settings', {
    session: sessionToken, export_dir: exportDir, ask_each_time: false,
  });
  check('保存导出目录到服务端',
    rSet.status === 200 &&
      String(rSet.data.configured_dir || '').toLowerCase() === exportDir.toLowerCase(),
    JSON.stringify(rSet.data));
  await evaluate(`document.body.classList.add('native-menu-mode'); true`);

  /* ---------- 1. 簇右键菜单 + 落盘 ---------- */
  const clusterInfo = await evaluate(`(() => {
    const f = document.getElementById('mapframe');
    const w = f.contentWindow;
    w.eval('clusterView.update()');
    const c = w.eval('clusterView.clusters')
      .filter((c) => c.size > 1 && !c.spidered)
      .sort((a, b) => b.size - a.size)[0];
    if (!c) return null;
    w.eval('clusterView.onMarkerContext')(c.rep, 120, 120, c);
    return { rep: c.rep, size: c.size, indices: c.indices };
  })()`);
  check('找到多张照片组成的簇并弹出右键菜单', !!clusterInfo, JSON.stringify(clusterInfo));
  await sleep(600);
  const clusterMenu = await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    return Array.from(doc.querySelectorAll('.pm-menu .pm-menu-item'))
      .map((b) => b.textContent);
  })()`);
  check('簇菜单含「导出此簇（N 个）」',
    Array.isArray(clusterMenu) &&
      clusterMenu.includes('导出此簇（' + clusterInfo.size + ' 个）'),
    JSON.stringify(clusterMenu));
  check('簇菜单保留既有项（改动位置 / 复制坐标 / 删除照片）',
    Array.isArray(clusterMenu) &&
      ['改动位置', '复制坐标', '删除照片'].every((s) => clusterMenu.includes(s)),
    JSON.stringify(clusterMenu));

  await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const btn = Array.from(doc.querySelectorAll('.pm-menu .pm-menu-item'))
      .find((b) => b.textContent.indexOf('导出此簇') === 0);
    if (btn) btn.click();
    return !!btn;
  })()`);

  /* 右键导出会先弹「选保存文件夹」面板 */
  const clusterPanel = await waitUntil(async () => {
    const state = await evaluate(panelState);
    return state.open ? state : null;
  }, 15000, '簇导出弹出目录浏览面板');
  check('簇导出先弹目录浏览面板让用户选文件夹',
    !!clusterPanel && /保存文件夹/.test(clusterPanel.title || ''),
    JSON.stringify(clusterPanel));
  check('簇导出能在面板里选中目标文件夹',
    await pickFolderInPanel(evaluate, pickedDir, waitUntil, sleep) === true, pickedDir);

  const clusterFile = await waitUntil(() => {
    const files = readdirSync(pickedDir).filter((n) => n.endsWith('.kml'));
    return files.length ? files[0] : null;
  }, 25000, '簇导出落盘');
  const clusterKml = readFileSync(join(pickedDir, clusterFile), 'utf8');
  const clusterPoints = (clusterKml.match(/<Point>/g) || []).length;
  check('簇导出按分层地址命名并真实落盘',
    clusterFile === '浙江省_杭州市_西湖区.kml', clusterFile);
  check('簇导出 KML 含簇内全部点位',
    clusterPoints === clusterInfo.size,
    '期望 ' + clusterInfo.size + '，实际 ' + clusterPoints);

  /* ---------- 2. 单张照片右键菜单 + 落盘 ---------- */
  const singleIdx = await evaluate(`(() => {
    const f = document.getElementById('mapframe');
    const w = f.contentWindow;
    /* 夹具里所有照片都共点成簇，这里把簇视图临时切成单张，
       走真实的 photoMenu / exportPhotoRows 链路验证单张导出。 */
    const photo = Object.assign({}, w.eval('activePhotos[0]'));
    w.eval('clusterView.setPhotos').call(w.eval('clusterView'), [photo]);
    w.eval('clusterView.update()');
    const view = w.eval('clusterView');
    const c = view.clusterOf(0);
    view.onMarkerContext(0, 120, 120, c);
    return { idx: 0, name: photo.name };
  })()`);
  check('找到单张照片并弹出右键菜单', !!singleIdx, JSON.stringify(singleIdx));
  await sleep(600);
  const singleMenu = await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    return Array.from(doc.querySelectorAll('.pm-menu .pm-menu-item'))
      .map((b) => b.textContent);
  })()`);
  check('单张照片菜单含「导出此照片」，且不含「导出此簇」',
    Array.isArray(singleMenu) && singleMenu.includes('导出此照片') &&
      !singleMenu.some((s) => s.indexOf('导出此簇') === 0),
    JSON.stringify(singleMenu));
  check('单张照片菜单保留既有项',
    Array.isArray(singleMenu) &&
      ['改动位置', '复制坐标', '删除照片'].every((s) => singleMenu.includes(s)),
    JSON.stringify(singleMenu));

  await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const btn = Array.from(doc.querySelectorAll('.pm-menu .pm-menu-item'))
      .find((b) => b.textContent === '导出此照片');
    if (btn) btn.click();
    return !!btn;
  })()`);

  await waitUntil(async () => {
    const state = await evaluate(panelState);
    return state.open;
  }, 15000, '单张导出弹出目录浏览面板');
  check('单张导出能在面板里选中目标文件夹',
    await pickFolderInPanel(evaluate, pickedDir, waitUntil, sleep) === true, pickedDir);

  const singleFile = await waitUntil(() => {
    const files = readdirSync(pickedDir).filter((n) => n.endsWith('.kml'))
      .filter((n) => n !== clusterFile);
    return files.length ? files[0] : null;
  }, 25000, '单张导出落盘');
  const singleKml = readFileSync(join(pickedDir, singleFile), 'utf8');
  check('单张照片导出按分层地址命名并落盘',
    singleFile === '浙江省_杭州市_西湖区-2.kml' ||
      singleFile === '浙江省_杭州市_西湖区.kml',
    singleFile);
  check('单张导出 KML 只含一个点位且含该照片名',
    (singleKml.match(/<Point>/g) || []).length === 1 &&
      singleKml.includes(singleIdx.name),
    singleIdx.name);
  check('右键导出只落用户选的目录，全局导出目录里没有文件',
    readdirSync(exportDir).filter((n) => n.endsWith('.kml')).length === 0,
    readdirSync(exportDir).join(','));
} catch (err) {
  check('端到端流程未抛异常: ' + err.message, false, err.stack);
} finally {
  try {
    await postJson('/api/export/settings', { session: sessionToken, export_dir: '', ask_each_time: false });
  } catch (e) { /* 服务已停就算了 */ }
  try { rmSync(rootTmp, { recursive: true, force: true }); } catch (e) { /* 忽略 */ }
  const failed = results.filter((r) => !r.ok);
  console.log('\n共 ' + results.length + ' 项，失败 ' + failed.length + ' 项');
  process.exit(failed.length ? 1 : 0);
}
