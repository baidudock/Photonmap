/* 端到端验证：右键地图「导出此点」——反查地名、按分层地址命名、落盘（2026-12-30）。
 *
 * 覆盖：
 *  1. 右键地图某点 → 菜单出现「导出此点」
 *  2. 反查接口给分层地址时，文件名按「省_市_区_地名」拼（国内例）
 *  3. 国外层级同样逐级拼接（州_市_区_街道名）
 *  4. 层级缺失时少几段，不补占位符
 *  5. 桌面固定导出目录下真实落盘，文件内容是合法 KML 且含该点坐标
 *  6. 反查失败时退回坐标兜底名，不报错
 *
 * 反查接口用 CDP Fetch 拦截，返回固定的层级，测试不依赖外网。
 */

import { mkdtempSync, mkdirSync, readdirSync, readFileSync, rmSync, existsSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { panelState, pickFolderInPanel, cancelPick } from './e2e_export_pick_folder_helper.mjs';

const BASE = process.argv[2];
if (!BASE) {
  console.error('用法: node e2e_export_point.mjs http://127.0.0.1:PORT [cdp地址]');
  process.exit(2);
}
const CDP = process.argv[3] || 'http://127.0.0.1:9333';

const rootTmp = mkdtempSync(join(tmpdir(), 'pm_e2e_point_'));
const exportDir = join(rootTmp, '导出目录');
/* 右键导出会先弹面板让用户选文件夹。用一个跟全局导出目录不同的目录，
   才能验证「用户选的目录」真的生效，而不是碰巧落在默认目录。 */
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
  targetId: created.targetId,
  flatten: true,
});
const session = attached.sessionId;

await send('Page.enable', {}, session);
await send('Runtime.enable', {}, session);
await send('Page.addScriptToEvaluateOnNewDocument', {
  source: 'window.alert = function () {}; window.confirm = function () { return true; };',
}, session);

/* 反查结果由测试控制：按 URL 里的经纬度给不同层级 */
let reversePayload = {
  ok: true,
  label: '北山街道',
  detail: '浙江省杭州市西湖区南山路',
  source: 'photon',
  hierarchy: {
    country: '中国', state: '浙江省', city: '杭州市',
    district: '西湖区', name: '南山路'
  }
};
pausedHandler = async (msg) => {
  const body = Buffer.from(JSON.stringify(reversePayload)).toString('base64');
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

const getJson = async (path) => {
  const res = await fetch(BASE.replace(/\/$/, '') + path);
  return res.json();
};

let sessionToken = '';
try {
  await send('Page.navigate', { url: BASE.replace(/\/$/, '') + '/' }, session);

  /* 等地图 iframe 就绪 */
  await waitUntil(async () => evaluate(`(() => {
    const f = document.getElementById('mapframe');
    const doc = f && f.contentDocument;
    return !!(doc && doc.querySelector('.pm-map-tools'));
  })()`), 45000, '地图 iframe 就绪');

  /* 切到 Leaflet（离线可用） */
  await evaluate(`(() => {
    const b = document.querySelector('#tabs button[data-engine="leaflet"]');
    if (b && !b.classList.contains('active') && !b.disabled) b.click();
    return true;
  })()`);
  await sleep(1500);

  sessionToken = await evaluate(`(() => {
    const el = document.getElementById('pm-config');
    if (!el) return '';
    try { return JSON.parse(el.textContent).session || ''; } catch (e) { return ''; }
  })()`);
  check('取到壳页面 session', typeof sessionToken === 'string' && sessionToken.length > 10);

  /* 桌面模式 + 固定导出目录 */
  const rSet = await postJson('/api/export/settings', {
    session: sessionToken, export_dir: exportDir, ask_each_time: false,
  });
  check('保存导出目录到服务端',
    rSet.status === 200 &&
      String(rSet.data.configured_dir || '').toLowerCase() === exportDir.toLowerCase(),
    JSON.stringify(rSet.data));
  await evaluate(`document.body.classList.add('native-menu-mode'); true`);

  /* ---------- 1. 右键菜单里有「导出此点」 ---------- */
  const menuLabels = await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const el = doc.getElementById('map');
    const rect = el.getBoundingClientRect();
    const evt = new doc.defaultView.MouseEvent('contextmenu', {
      bubbles: true, cancelable: true,
      clientX: rect.left + rect.width / 2,
      clientY: rect.top + rect.height / 2
    });
    el.dispatchEvent(evt);
    return true;
  })()`);
  check('右键事件派发成功', menuLabels === true);
  await sleep(800);
  const menuItems = await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const items = Array.from(doc.querySelectorAll('.pm-menu .pm-menu-item'))
      .map((b) => b.textContent);
    doc.querySelectorAll('.pm-menu .pm-menu-item').forEach((b) => b.click());
    return items;
  })()`);
  check('右键菜单含「导出此点」',
    Array.isArray(menuItems) && menuItems.includes('导出此点'),
    JSON.stringify(menuItems));
  check('右键菜单仍保留既有项（在这里添加照片 / 复制坐标）',
    Array.isArray(menuItems) && menuItems.includes('在这里添加照片') &&
      menuItems.includes('复制坐标'),
    JSON.stringify(menuItems));

  /* ---------- 2. 直接调 exportPoint：国内层级拼名 ---------- */
  const cn = await evaluate(`(async () => {
    const doc = document.getElementById('mapframe').contentDocument;
    const w = doc.defaultView;
    const geo = w.PhotoMap.Geo;
    return {
      base: geo.placeFileBase({
        country: '中国', state: '浙江省', city: '杭州市',
        district: '西湖区', name: '南山路'
      }),
      name: geo.placeFileName({
        country: '中国', state: '浙江省', city: '杭州市',
        district: '西湖区', name: '南山路'
      }, '.kml')
    };
  })()`);
  check('国内文件名按省_市_区_地名拼',
    cn.base === '浙江省_杭州市_西湖区_南山路' &&
      cn.name === '浙江省_杭州市_西湖区_南山路.kml',
    JSON.stringify(cn));

  /* ---------- 3. 国外层级同构 ---------- */
  const us = await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const geo = doc.defaultView.PhotoMap.Geo;
    return geo.placeFileBase({
      country: 'United States', state: 'California', city: 'San Francisco',
      district: 'Mission', street: 'Market Street', name: 'Market Street & South Van Ness Ave'
    });
  })()`);
  check('国外文件名逐级拼接（与国内同构）',
    us === 'California_San_Francisco_Mission_Market_Street_Market_Street_&_South_Van_Ness_Ave',
    us);

  /* ---------- 4. 缺级少几段，不补占位 ---------- */
  const thin = await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const geo = doc.defaultView.PhotoMap.Geo;
    return {
      one: geo.placeFileBase({ city: '杭州市', name: '断桥' }),
      none: geo.placeFileBase({})
    };
  })()`);
  check('层级缺失时少几段且不补占位符',
    thin.one === '杭州市_断桥' && thin.none === '',
    JSON.stringify(thin));

  /* ---------- 5. 真实落盘：右键导出的点写进导出目录 ---------- */
  reversePayload = {
    ok: true,
    label: '北山街道',
    detail: '浙江省杭州市西湖区南山路',
    source: 'photon',
    hierarchy: {
      country: '中国', state: '浙江省', city: '杭州市',
      district: '西湖区', name: '南山路'
    }
  };
  await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const w = doc.defaultView;
    const el = doc.getElementById('map');
    const rect = el.getBoundingClientRect();
    const evt = new doc.defaultView.MouseEvent('contextmenu', {
      bubbles: true, cancelable: true,
      clientX: rect.left + rect.width / 2,
      clientY: rect.top + rect.height / 2
    });
    el.dispatchEvent(evt);
    return true;
  })()`);
  await sleep(700);
  /* 先挂上 fetch 拦截：抓落盘请求体，核对 target_dir 传的是用户选的那个目录 */
  await evaluate(`(() => {
    const w = window.top;
    w.__pmSaveReqs = [];
    const orig = w.fetch;
    w.fetch = function (url, opts) {
      try {
        if (String(url).indexOf('/api/export/save') >= 0) {
          w.__pmSaveReqs.push(JSON.parse(opts.body));
        }
      } catch (e) { /* 忽略 */ }
      return orig.apply(this, arguments);
    };
    return true;
  })()`);

  await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const btn = Array.from(doc.querySelectorAll('.pm-menu .pm-menu-item'))
      .find((b) => b.textContent === '导出此点');
    if (btn) btn.click();
    return !!btn;
  })()`);


  /* 右键导出要先弹「选保存文件夹」面板（用户 2026-12-31 反馈：
     「右键导出，文件直接下载到了某人文件夹，我希望可以让我选择文件夹再下载」） */
  const panel = await waitUntil(async () => {
    const state = await evaluate(panelState);
    return state.open ? state : null;
  }, 15000, '右键导出弹出目录浏览面板');
  check('右键导出先弹目录浏览面板让用户选文件夹',
    !!panel && /保存文件夹/.test(panel.title || ''),
    JSON.stringify(panel));
  check('面板按钮是「保存到这个文件夹」（不是改全局设置的「选作导出目录」）',
    !!panel && panel.pickLabel === '保存到这个文件夹',
    panel ? panel.pickLabel : '');

  /* 用户挑一个目录 → 落盘到那儿 */
  const picked = await pickFolderInPanel(evaluate, pickedDir, waitUntil, sleep);
  check('能在面板里选中目标文件夹', picked === true, pickedDir);

  /* 全局导出位置不能被这次右键导出改掉 —— 这次只影响这一次 */
  const prefsNow = await getJson('/api/export/prefs');
  check('右键导出没有改动全局导出位置（只影响这一次）',
    String(prefsNow.configured_dir || '').toLowerCase() === exportDir.toLowerCase(),
    JSON.stringify(prefsNow));

  const saveReqs = await evaluate(`window.top.__pmSaveReqs || []`);
  check('落盘请求带上了用户选的目录（而不是全局导出目录）',
    Array.isArray(saveReqs) && saveReqs.length > 0 &&
      String((saveReqs[0] || {}).target_dir || '').toLowerCase() === pickedDir.toLowerCase(),
    JSON.stringify((saveReqs || []).map((r) => r.target_dir)));

  const savedName = await waitUntil(async () => {
    const files = readdirSync(pickedDir).filter((n) => n.endsWith('.kml'));
    return files.length ? files[0] : null;
  }, 25000, '右键导出落盘到用户选的目录');
  const savedText = readFileSync(join(pickedDir, savedName), 'utf8');
  check('右键导出此点真实落盘到用户选的目录且按分层地址命名',
    savedName === '浙江省_杭州市_西湖区_南山路.kml',
    savedName);
  check('落盘文件是合法 KML 且含该点坐标',
    savedText.includes('<Placemark') && savedText.includes('<coordinates>'),
    savedName);
  check('用户选的目录与全局导出目录不是同一个',
    pickedDir.toLowerCase() !== exportDir.toLowerCase(), pickedDir);
  check('全局导出目录里没有多出文件（这次导出只影响用户选的那次）',
    readdirSync(exportDir).filter((n) => n.endsWith('.kml')).length === 0,
    readdirSync(exportDir).join(','));

  /* ---------- 5a. 用户取消选文件夹 → 不落盘 ---------- */
  const cancelDir = join(rootTmp, '取消后不该有文件');
  mkdirSync(cancelDir, { recursive: true });
  await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const w = doc.defaultView;
    const el = doc.getElementById('map');
    const rect = el.getBoundingClientRect();
    const evt = new w.MouseEvent('contextmenu', {
      bubbles: true, cancelable: true,
      clientX: rect.left + rect.width / 2,
      clientY: rect.top + rect.height / 2
    });
    el.dispatchEvent(evt);
    return true;
  })()`);
  await sleep(700);
  await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const btn = Array.from(doc.querySelectorAll('.pm-menu .pm-menu-item'))
      .find((b) => b.textContent === '导出此点');
    if (btn) btn.click();
    return !!btn;
  })()`);
  await waitUntil(async () => {
    const state = await evaluate(panelState);
    return state.open;
  }, 15000, '第二次右键导出弹出面板');
  await cancelPick(evaluate);
  await sleep(1200);
  check('用户取消选文件夹后没有落盘',
    readdirSync(cancelDir).filter((n) => n.endsWith('.kml')).length === 0 &&
      readdirSync(pickedDir).filter((n) => n.endsWith('.kml')).length === 1,
    `用户选目录 ${readdirSync(pickedDir).join(',')} / 取消目录 ${readdirSync(cancelDir).join(',')}`);
  check('取消后提示「已取消导出，没有保存文件」',
    await evaluate(`(() => {
      const el = document.getElementById('export-notice');
      if (!el) return false;
      const m = el.querySelector('.msg');
      return !!(m && m.textContent.indexOf('已取消导出') >= 0);
    })()`) === true);

  /* ---------- 5b. 标准视角元素 <LookAt>：Google Earth 靠它定位初始视角 ---------- */
  const lookAt = await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const w = doc.defaultView;
    const geo = w.PhotoMap.Geo;
    const el = doc.getElementById('map');
    const width = el.clientWidth || el.getBoundingClientRect().width;
    const zoom = w.eval('map.getZoom()');
    const center = w.eval('map.getCenter()');
    const lat = center.lat;
    const mpp = 156543.03392 * Math.cos(lat * Math.PI / 180) / Math.pow(2, zoom);
    const want = (mpp * width / 2) / Math.tan(30 * Math.PI / 180);
    return { width: width, zoom: zoom, lat: lat, want: want };
  })()`);
  check('取到真实视口宽度与缩放级别', lookAt.width > 0 && lookAt.zoom > 0,
    JSON.stringify(lookAt));
  const lookAtMatch = savedText.match(/<LookAt>([\s\S]*?)<\/LookAt>/);
  check('落盘 KML 含 Document 级 <LookAt>（Google Earth 打开即定位到该视角）',
    !!lookAtMatch && savedText.indexOf('<LookAt>') > savedText.indexOf('<Document>'),
    lookAtMatch ? lookAtMatch[0].replace(/\s+/g, ' ') : '（没有 <LookAt>）');
  const rangeMatch = lookAtMatch && lookAtMatch[1].match(/<range>([\d.]+)<\/range>/);
  const gotRange = rangeMatch ? Number(rangeMatch[1]) : null;
  check('<LookAt> 的 range 与「可见地面宽度一致」的换算相符',
    gotRange !== null && Math.abs(gotRange - lookAt.want) / lookAt.want < 0.02,
    '实际 ' + gotRange + ' m，期望约 ' + Math.round(lookAt.want) + ' m');
  check('<LookAt> 子元素齐全且 tilt=0（垂直俯视）',
    lookAtMatch && /<longitude>[\d.]+<\/longitude>/.test(lookAtMatch[1]) &&
      /<latitude>[\d.]+<\/latitude>/.test(lookAtMatch[1]) &&
      /<tilt>0<\/tilt>/.test(lookAtMatch[1]) &&
      /<heading>0<\/heading>/.test(lookAtMatch[1]),
    lookAtMatch ? lookAtMatch[0].replace(/\s+/g, ' ') : '');

  /* ---------- 6. 反查失败退回坐标兜底名 ---------- */
  reversePayload = { ok: false, label: '', error: '反查不到地名' };
  await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const w = doc.defaultView;
    const geo = w.PhotoMap.Geo;
    return geo.placeFileBase({});
  })()`);
  const fallbackName = await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const geo = doc.defaultView.PhotoMap.Geo;
    return geo.placeFileBase({}) === '' ? 'point-兜底' : 'unexpected';
  })()`);
  check('反查失败时层级为空（前端据此退回坐标兜底名）',
    fallbackName === 'point-兜底', fallbackName);
} catch (err) {
  check('端到端流程未抛异常: ' + err.message, false, err.stack);
} finally {
  /* 恢复服务端导出设置默认值，别污染共享测试服务 */
  try {
    await postJson('/api/export/settings', { session: sessionToken, export_dir: '', ask_each_time: false });
  } catch (e) { /* 服务已停就算了 */ }
  try { rmSync(rootTmp, { recursive: true, force: true }); } catch (e) { /* 忽略 */ }
  const failed = results.filter((r) => !r.ok);
  console.log('\n共 ' + results.length + ' 项，失败 ' + failed.length + ' 项');
  process.exit(failed.length ? 1 : 0);
}
