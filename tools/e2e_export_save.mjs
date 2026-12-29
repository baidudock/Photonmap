/* 端到端验证：KML / GeoJSON 与定位备份的导出位置与桌面落盘（2026-12-29）。
 *
 * 覆盖：
 *  1. 浏览器网页模式（默认）：地图「导出」仍走浏览器下载到下载目录（既有行为不变）
 *  2. 桌面窗口模式（native-menu-mode）+ 固定导出目录：点「导出」真实写盘到配置目录，
 *     界面提示卡显示完整路径，磁盘文件为合法 KML 且含 Placemark；同名再导不覆盖（自动 -2）
 *  3. 设置面板「导出文件位置」：原生菜单 export-settings 打开对应分组；输入目录保存生效；
 *     「每次询问」开关持久化
 *  4. 桌面模式勾选「每次询问」：回退 <a download> 落到浏览器下载目录（服务端不再重复写盘）
 *  5. 桌面定位备份导出：写入导出目录并在 backup-hint 显示完整路径
 *
 * 测试全程使用临时目录；finally 里把服务端导出设置恢复默认，不污染共享测试服务。
 * 反查地名接口用 CDP Fetch 拦成即时空结果，避免外网超时拖慢测试（文件名走兜底 photos-viewport）。
 */

import { mkdtempSync, mkdirSync, readdirSync, readFileSync, rmSync, existsSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const BASE = process.argv[2];
if (!BASE) {
  console.error('用法: node e2e_export_save.mjs http://127.0.0.1:PORT [cdp地址]');
  process.exit(2);
}
const CDP = process.argv[3] || 'http://127.0.0.1:9333';

const rootTmp = mkdtempSync(join(tmpdir(), 'pm_e2e_export_'));
const dirA = join(rootTmp, '导出目录A');
const dirB = join(rootTmp, '导出目录B');
const downloadDir = join(rootTmp, '浏览器下载');
for (const d of [dirA, dirB, downloadDir]) {
  mkdirSync(d, { recursive: true });
}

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
  throw new Error('等待超时：' + label + '（最后值 ' + JSON.stringify(last) + '）');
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
await send('Browser.setDownloadBehavior', {
  behavior: 'allow',
  downloadPath: downloadDir,
  eventsEnabled: true,
});

/* 反查地名外部请求在离线环境会等超时：即时回「查不到」让导出用兜底名 photos-viewport */
pausedHandler = async (msg) => {
  const body = Buffer.from(JSON.stringify({ ok: false, label: '' })).toString('base64');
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

function listDownloads() {
  return readdirSync(downloadDir).filter((n) => !n.endsWith('.crdownload'));
}

let sessionToken = '';
try {
  await send('Page.navigate', { url: BASE.replace(/\/$/, '') + '/' }, session);
  /* 等地图 iframe 的导出按钮出现（Leaflet 离线即可用） */
  await waitUntil(async () => evaluate(`(() => {
    const f = document.getElementById('mapframe');
    const doc = f && f.contentDocument;
    if (!doc) return false;
    const tools = doc.querySelector('.pm-map-tools');
    if (!tools) return false;
    return Array.from(tools.querySelectorAll('button')).some((b) => b.textContent === '导出');
  })()`), 45000, '地图导出按钮出现');

  /* 确保用 Leaflet（离线瓦片、无需外网 SDK） */
  await evaluate(`(() => {
    const b = document.querySelector('#tabs button[data-engine="leaflet"]');
    if (b && !b.classList.contains('active') && !b.disabled) b.click();
    return true;
  })()`);
  await waitUntil(async () => evaluate(`(() => {
    const f = document.getElementById('mapframe');
    const doc = f && f.contentDocument;
    if (!doc || !f.contentWindow.location.href.includes('/map/leaflet')) return false;
    const tools = doc.querySelector('.pm-map-tools');
    if (!tools) return false;
    const hasBtn = Array.from(tools.querySelectorAll('button')).some((b) => b.textContent === '导出');
    const count = f.contentWindow.eval('PHOTOS.length');
    return hasBtn && count > 0;
  })()`), 45000, 'Leaflet 地图与照片加载完成');

  sessionToken = await evaluate(
    `JSON.parse(document.getElementById('pm-config').textContent).session`
  );
  check('取到壳页面 session', typeof sessionToken === 'string' && sessionToken.length > 10);

  const clickMapExport = () => evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const btn = Array.from(doc.querySelectorAll('.pm-map-tools button'))
      .find((b) => b.textContent === '导出');
    if (!btn) return false;
    btn.click();
    return true;
  })()`);

  /* ---------- 1. 浏览器默认模式：走浏览器下载目录，不弹服务端提示卡 ---------- */
  const beforeDownloads = listDownloads().length;
  await clickMapExport();
  await waitUntil(() => listDownloads().length > beforeDownloads, 20000, '浏览器模式下载 KML');
  const dlFiles = listDownloads().filter((n) => n.endsWith('.kml'));
  check('浏览器默认模式导出到浏览器下载目录',
    dlFiles.length >= 1 && readFileSync(join(downloadDir, dlFiles[0]), 'utf8').includes('<kml'),
    dlFiles.join(','));
  const noNoticeInBrowser = await evaluate(`!document.getElementById('export-notice')`);
  check('浏览器默认模式不出现桌面端服务端落盘提示卡', noNoticeInBrowser === true);

  /* ---------- 2. 桌面模式 + 固定导出目录：服务端写盘 + 路径提示卡 + 防覆盖 ---------- */
  const rSetA = await postJson('/api/export/settings', {
    session: sessionToken, export_dir: dirA, ask_each_time: false,
  });
  check('保存导出目录 A 到服务端',
    rSetA.status === 200 &&
      String(rSetA.data.configured_dir || '').toLowerCase() === dirA.toLowerCase(),
    JSON.stringify(rSetA.data));

  await evaluate(`document.body.classList.add('native-menu-mode'); true`);
  const beforeB = readdirSync(downloadDir).length;
  await clickMapExport();
  const noticePath1 = await waitUntil(async () => evaluate(`(() => {
    const el = document.getElementById('export-notice');
    if (!el) return null;
    const open = document.getElementById('export-notice-open');
    return open ? el.querySelector('.msg').textContent : null;
  })()`), 15000, '桌面模式服务端落盘提示卡');
  check('提示卡显示真实完整路径且在目录 A 内',
    typeof noticePath1 === 'string' &&
      noticePath1.toLowerCase().includes(dirA.toLowerCase()) &&
      noticePath1.endsWith('.kml'),
    noticePath1);
  check('导出的 KML 真实存在且包含照片点',
    existsSync(join(dirA, 'photos-viewport.kml')) &&
      readFileSync(join(dirA, 'photos-viewport.kml'), 'utf8').includes('<Placemark'),
    readdirSync(dirA).join(','));
  check('桌面固定目录导出不再走浏览器下载目录', listDownloads().length === beforeB);

  await evaluate(`document.getElementById('export-notice-close').click(); true`);
  await clickMapExport();
  await waitUntil(async () => evaluate(`(() => {
    const el = document.getElementById('export-notice');
    if (!el) return false;
    const m = el.querySelector('.msg').textContent;
    return m.indexOf('photos-viewport-2.kml') >= 0;
  })()`), 15000, '同名第二次导出出现 -2 序号文件');
  check('同名导出自动加序号不覆盖旧文件',
    existsSync(join(dirA, 'photos-viewport.kml')) &&
    existsSync(join(dirA, 'photos-viewport-2.kml')),
    readdirSync(dirA).join(','));

  /* ---------- 3. 设置面板与菜单入口、UI 保存目录与开关 ---------- */
  const menuUi = await evaluate(`(() => {
    window.photonmapMenu('export-settings');
    const settings = document.getElementById('settings');
    const block = document.getElementById('export-block');
    return { hidden: settings.hidden, open: block.open };
  })()`);
  check('原生菜单 export-settings 打开设置面板与导出位置分组',
    menuUi.hidden === false && menuUi.open === true, JSON.stringify(menuUi));

  await waitUntil(async () => (await getJson('/api/export/prefs')).export_dir !== '', 5000, '读取导出配置');
  await evaluate(`(async () => {
    document.getElementById('export-dir').value = ${JSON.stringify(dirB)};
    document.getElementById('export-dir-save').click();
    return true;
  })()`);
  await waitUntil(async () =>
    String((await getJson('/api/export/prefs')).configured_dir || '').toLowerCase() === dirB.toLowerCase(),
  10000, '输入新目录点保存生效');
  const dirBHl = await evaluate(`document.getElementById('export-dir-hint').textContent`);
  check('设置面板保存目录 B 成功且提示更新', dirBHl.includes(dirB), dirBHl);

  await evaluate(`document.getElementById('export-ask-each').click(); true`);
  await waitUntil(async () => (await getJson('/api/export/prefs')).ask_each_time === true, 10000,
    '勾选每次询问开关保存');

  /* ---------- 4. 桌面模式勾选「每次询问」：回退浏览器下载/另存为，不重复写服务端目录 ---------- */
  const dirBFilesBefore = readdirSync(dirB).length;
  const dlBeforeAsk = listDownloads().length;
  await clickMapExport();
  await waitUntil(() => listDownloads().length > dlBeforeAsk, 20000, '每次询问回退浏览器下载通道');
  check('每次询问模式下导出回退到浏览器下载通道（测试环境无原生另存弹窗即落下载目录）',
    readdirSync(dirB).length === dirBFilesBefore,
    `dirB 文件数=${readdirSync(dirB).length}`);

  await evaluate(`document.getElementById('export-ask-each').click(); true`);
  await waitUntil(async () => (await getJson('/api/export/prefs')).ask_each_time === false, 10000,
    '取消每次询问开关保存');

  /* 外部（接口/另一窗口）改了 ask_each_time，未刷新页面直接导出也必须按最新值走 */
  const extSet = await postJson('/api/export/settings', { session: sessionToken, ask_each_time: true });
  if (extSet.status !== 200 || !extSet.data.ask_each_time) {
    throw new Error('外部 POST 设置 ask_each_time 未生效：' + JSON.stringify(extSet));
  }
  const dlBeforeExt = listDownloads().length;
  await clickMapExport();
  try {
    await waitUntil(() => listDownloads().length > dlBeforeExt, 20000, '外部开启每次询问后导出回退下载');
  } catch (waitErr) {
    const diag = await evaluate(`(async () => ({
      prefsVar: EXPORT_PREFS,
      loadedVar: exportPrefsLoaded,
      serverPrefs: await fetch('/api/export/prefs', {cache:'no-store'}).then(r => r.json()).catch(e => ({err:String(e)})),
      notice: document.getElementById('export-notice') ? document.getElementById('export-notice').textContent : '',
    }))()`);
    throw new Error(waitErr.message + ' | 诊断=' + JSON.stringify({
      diag, dirA: readdirSync(dirA), dirB: readdirSync(dirB), downloads: readdirSync(downloadDir),
    }));
  }
  check('外部改动每次询问开关后下次导出立即按最新配置分流（不读旧缓存）',
    readdirSync(dirB).length === dirBFilesBefore,
    `dirB 文件数=${readdirSync(dirB).length}`);
  await postJson('/api/export/settings', { session: sessionToken, ask_each_time: false });

  /* ---------- 5. 桌面定位备份导出同样写进导出目录 ---------- */
  await evaluate(`window.photonmapMenu('backup'); true`);
  await evaluate(`document.getElementById('backup-export').click(); true`);
  const backupPathText = await waitUntil(async () => {
    const t = await evaluate(`document.getElementById('backup-hint').textContent`);
    return t && t.toLowerCase().includes(dirB.toLowerCase()) ? t : null;
  }, 15000, '定位备份导出到目录 B 的提示');
  const backupNameMatch = backupPathText.match(/photonmap-location-backup-\d{8}\.json/);
  const backupFile = backupNameMatch ? join(dirB, backupNameMatch[0]) : '';
  check('定位备份 JSON 在导出目录 B 真实落盘且格式正确',
    !!backupFile && existsSync(backupFile) &&
      JSON.parse(readFileSync(backupFile, 'utf8')).format === 'photonmap-location-backup',
    backupFile);
} catch (err) {
  check('脚本执行未抛异常', false, err && err.stack ? err.stack : String(err));
} finally {
  try {
    if (sessionToken) {
      await postJson('/api/export/settings', {
        session: sessionToken, export_dir: '', ask_each_time: false,
      });
    }
  } catch { /* 恢复失败不吞主错误 */ }
  try { await send('Browser.setDownloadBehavior', { behavior: 'default' }); } catch {}
  try { await send('Target.closeTarget', { targetId: created.targetId }); } catch {}
  ws.close();
  try { rmSync(rootTmp, { recursive: true, force: true }); } catch {}
}

const failed = results.filter((r) => !r.ok);
console.log('\n' + (failed.length ? failed.length + ' 项未通过' : '全部通过') +
  '（共 ' + results.length + ' 项）');
process.exitCode = failed.length ? 1 : 0;
