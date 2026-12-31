/* 端到端验证：导入文件夹时的「文件清单 + Ctrl/Shift 多选 + 部分选择不带文件夹」。
 *
 * 用户要的是三件事：
 *   1. 选文件夹时能看见里面到底有哪些文件（浏览器的目录选择器是整包收的，
 *      之前既看不见清单也没法只挑几个）；
 *   2. 能用 Ctrl / Shift 挑文件（与资源管理器一致）；
 *   3. 某个文件夹下的文件全部选中 → 保留文件夹层级；
 *      只选了一部分 → 不带文件夹（平铺）。
 *
 * 用真实浏览器（headless Chrome + CDP）与临时服务端验证，
 * 收尾清空服务端注册表，不留假数据给其它 e2e 用例。
 */

import crypto from 'node:crypto';
import fs from 'node:fs/promises';

const BASE = process.argv[2];
if (!BASE) {
  console.error('用法: node e2e_geo_pick_panel.mjs http://127.0.0.1:PORT [cdp地址]');
  process.exit(2);
}
const CDP = process.argv[3] || 'http://127.0.0.1:9333';

/* 开工自检：确认连上的是「当前代码」的服务。
 *
 * 为什么必须有：端口被上一轮遗留的孤儿实例占着时，本脚本会**静默地测着
 * 旧代码** —— 报出来的失败与代码毫无关系。2026-12-29 就这么白排查了
 * 半天（仓库里 tools/serve_fixed.py 的注释记着 2026-08 同类事故）。
 * 这里比对服务提供的模板与本地副本，对不上就直接报错退出，不要假装跑过了。
 *
 * 判定用「哈希集合」而不是单一基准：源码运行、dist 打包版、工作目录里的
 * 副本三者行尾可能不同（LF/CRLF），但都必须源自同一份当前源码。 */
async function checkServiceIsCurrent() {
  const candidates = [
    'dist/PhotonMap/_internal/photonmap/templates/geo_import.js',
    'photonmap/templates/geo_import.js'
  ];
  const local = new Set();
  for (const rel of candidates) {
    try {
      const buf = await fs.readFile(rel);
      local.add(crypto.createHash('sha256').update(buf).digest('hex'));
    } catch { /* 候选不存在就跳过 */ }
  }
  if (!local.size) return;   // 没有本地副本可比（比如在别的机器上跑）→ 不拦
  let served;
  try {
    const res = await fetch(BASE + '/files/geo_import.js');
    if (!res.ok) return;     // 不是 serve 模式（静态导出页）→ 不拦
    served = crypto.createHash('sha256')
      .update(Buffer.from(await res.arrayBuffer())).digest('hex');
  } catch {
    return;                  // 服务还没起来 → 交给后面的步骤报错
  }
  if (!local.has(served)) {
    console.error(
      '连到的服务提供的模板与当前源码不一致 —— 端口 ' +
      new URL(BASE).port + ' 上跑的是别的（多半是上一轮遗留的）实例。\n' +
      '  服务提供: ' + served.slice(0, 16) + '…\n' +
      '  本地副本: ' + [...local].map((h) => h.slice(0, 16) + '…').join(', ') + '\n' +
      '  先查: netstat -ano | findstr ' + new URL(BASE).port +
      '  确认 OwningProcess 是你刚起的那个，再重跑。');
    process.exit(3);
  }
}

await checkServiceIsCurrent();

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
    const payload = { id, method: method, params: params || {} };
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
  results.push({ name, ok: !!ok, detail: detail === undefined ? '' : String(detail) });
  console.log((ok ? '  ok   ' : '  FAIL ') + name +
    (detail !== undefined ? '  → ' + detail : ''));
}

const version = await fetch(CDP + '/json/version').then((r) => r.json());
const ws = await connect(version.webSocketDebuggerUrl);
const send = makeSender(ws);
const created = await send('Target.createTarget', { url: 'about:blank' });
const attached = await send('Target.attachToTarget', {
  targetId: created.targetId, flatten: true
});
const session = attached.sessionId;
await send('Page.enable', {}, session);
await send('Runtime.enable', {}, session);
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
    expression, awaitPromise: true, returnByValue: true
  }, session);
  if (res.exceptionDetails) {
    throw new Error('页面里抛异常: ' +
      JSON.stringify(res.exceptionDetails.exception || res.exceptionDetails));
  }
  return res.result.value;
}

const KML = (name, lon, lat) =>
  '<kml><Placemark><name>' + name + '</name><Point><coordinates>' +
  lon + ',' + lat + '</coordinates></Point></Placemark></kml>';

/* 一个文件夹里的四个文件：三个能导入的 + 一个不支持的 */
const FILES = [
  { name: '青岛.kml', rel: '旅行/2024/青岛.kml', lon: 120.38, lat: 36.07 },
  { name: '西湖.kml', rel: '旅行/2024/西湖.kml', lon: 120.13, lat: 30.25 },
  { name: '黄山.kml', rel: '旅行/2024/黄山.kml', lon: 118.17, lat: 30.13 },
  { name: '说明.txt', rel: '旅行/2024/说明.txt', text: '不是地理文件' }
];

let sessionToken = '';
async function clearRegistry() {
  const reg = await fetch(BASE + '/api/geofiles').then((r) => r.json());
  for (const entry of (reg.entries || [])) {
    await fetch(BASE + '/api/geofiles', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session: sessionToken, action: 'remove', path: entry.path })
    });
  }
  return (await fetch(BASE + '/api/geofiles').then((r) => r.json())).entries || [];
}

/* 在地图页模拟「选文件夹」：给每个文件补上 webkitRelativePath */
async function pickFolder() {
  return await evaluate(`(() => {
    const frame = document.getElementById('mapframe');
    const win = frame.contentWindow;
    const doc = frame.contentDocument;
    /* 目录入口的输入框：带 webkitdirectory 的那个 */
    const input = doc.querySelector('input[webkitdirectory]');
    if (!input) return { ok: false, why: '没有目录模式的文件输入框' };
    const files = ${JSON.stringify(FILES)};
    const dt = new win.DataTransfer();
    for (const f of files) {
      const body = f.text !== undefined ? f.text
        : ('<kml><Placemark><name>' + f.name + '</name><Point><coordinates>' +
           f.lon + ',' + f.lat + '</coordinates></Point></Placemark></kml>');
      const file = new win.File([body], f.name, { type: 'application/octet-stream' });
      Object.defineProperty(file, 'webkitRelativePath', { value: f.rel });
      dt.items.add(file);
    }
    input.files = dt.files;
    input.dispatchEvent(new win.Event('change', { bubbles: true }));
    return { ok: true, count: input.files.length };
  })()`);
}

/* 在地图页模拟「选文件夹但浏览器没给相对路径」：
   WebView2 的原生对话框、部分 Edge 版本选完文件夹只把文件堆回来，
   webkitRelativePath 是空的 —— 这时也必须弹清单。 */
async function pickFolderWithoutRel() {
  return await evaluate(`(() => {
    const frame = document.getElementById('mapframe');
    const win = frame.contentWindow;
    const doc = frame.contentDocument;
    /* 目录入口的输入框：带 webkitdirectory 的那个 */
    const input = doc.querySelector('input[webkitdirectory]');
    if (!input) return { ok: false, why: '没有目录模式的文件输入框' };
    const files = ${JSON.stringify(FILES)};
    const dt = new win.DataTransfer();
    for (const f of files) {
      const body = f.text !== undefined ? f.text
        : ('<kml><Placemark><name>' + f.name + '</name><Point><coordinates>' +
           f.lon + ',' + f.lat + '</coordinates></Point></Placemark></kml>');
      const file = new win.File([body], f.name, { type: 'application/octet-stream' });
      /* 故意不设 webkitRelativePath */
      dt.items.add(file);
    }
    input.files = dt.files;
    input.dispatchEvent(new win.Event('change', { bubbles: true }));
    return { ok: true, count: input.files.length };
  })()`);
}

/* 读清单面板当前状态 */
async function panelState() {
  return await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const wrap = doc.querySelector('.pm-geo-pick');
    if (!wrap) return { ok: false, why: '没有文件清单面板' };
    const rows = Array.from(doc.querySelectorAll('.pm-geo-pick-row'));
    return {
      ok: true,
      hidden: wrap.hidden,
      rows: rows.map((r) => ({
        name: (r.querySelector('.pm-geo-pick-name') || {}).textContent || '',
        on: r.className.indexOf('pm-geo-pick-row-on') >= 0,
        bad: !!r.querySelector('.pm-geo-pick-tag')
      })),
      count: (doc.querySelector('.pm-geo-pick-count') || {}).textContent || ''
    };
  })()`);
}

/* 点清单里的某一行（可带 Ctrl / Shift） */
async function clickRow(index, mods) {
  return await evaluate(`(() => {
    const frame = document.getElementById('mapframe');
    const win = frame.contentWindow;
    const doc = frame.contentDocument;
    const rows = Array.from(doc.querySelectorAll('.pm-geo-pick-row'));
    if (!rows[${index}]) return { ok: false, why: '没有第 ' + ${index} + ' 行' };
    rows[${index}].dispatchEvent(new win.MouseEvent('click', {
      bubbles: true, ctrlKey: ${mods && mods.ctrl ? 'true' : 'false'},
      shiftKey: ${mods && mods.shift ? 'true' : 'false'}
    }));
    return { ok: true };
  })()`);
}

async function clickPanelButton(cls) {
  return await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const btn = doc.querySelector('.${cls}');
    if (!btn) return { ok: false, why: '没有 .${cls}' };
    btn.click();
    return { ok: true };
  })()`);
}

async function registry() {
  const reg = await fetch(BASE + '/api/geofiles').then((r) => r.json());
  return (reg.entries || []).map((e) => ({ rel: e.rel, folder: e.folder }));
}

try {
  sessionToken = await evaluate(`(() => {
    const el = document.getElementById('pm-config');
    return el ? (JSON.parse(el.textContent || '{}').session || '') : '';
  })()`);

  /* 开场清场 */
  const clean0 = await clearRegistry();
  check('开场清场：服务端没有残留地理文件', clean0.length === 0, '残留=' + clean0.length);

  /* 1) 选文件夹 → 弹清单面板，文件逐条列出来 */
  const picked = await pickFolder();
  check('地图页接受了选中的文件夹', picked.ok, JSON.stringify(picked));
  await sleep(600);
  const panel = await panelState();
  check('选文件夹时弹出文件清单面板', panel.ok && panel.hidden === false, JSON.stringify(panel));
  check('清单里逐条列出文件夹里的文件',
    panel.ok && panel.rows.length === 4 &&
    panel.rows[0].name === '旅行/2024/青岛.kml' &&
    panel.rows[3].name === '旅行/2024/说明.txt',
    JSON.stringify(panel.rows && panel.rows.map((r) => r.name)));
  check('不支持的文件被标出来且默认不选',
    panel.ok && panel.rows[3].bad && !panel.rows[3].on &&
    panel.rows[0].on && panel.rows[1].on && panel.rows[2].on,
    JSON.stringify(panel.rows));
  check('面板上显示已选个数', panel.ok && /已选 3/.test(panel.count), panel.count);

  /* 2) Ctrl 点掉中间那个 → 只剩两个 → 导入时应当不带文件夹 */
  await clickRow(1, { ctrl: true });
  await sleep(300);
  const afterCtrl = await panelState();
  check('Ctrl 点一下是取消选中',
    afterCtrl.ok && afterCtrl.rows.filter((r) => r.on).length === 2 &&
    !afterCtrl.rows[1].on,
    JSON.stringify(afterCtrl.rows && afterCtrl.rows.map((r) => r.on)));

  await clickPanelButton('pm-geo-pick-ok');
  await sleep(2500);
  const reg1 = await registry();
  check('只导入选中的两个文件', reg1.length === 2, JSON.stringify(reg1));
  check('部分选择时相对路径不带文件夹',
    reg1.length === 2 && reg1.every((e) => !e.folder) &&
    reg1.map((e) => e.rel).sort().join(',') === '青岛.kml,黄山.kml',
    JSON.stringify(reg1));

  /* 3) 清场后整夹全选 → 保留文件夹层级 */
  await clearRegistry();
  await pickFolder();
  await sleep(600);
  await clickPanelButton('pm-geo-pick-ok');
  await sleep(2500);
  const reg2 = await registry();
  check('全部选中时按第一段分组',
    reg2.length === 3 && reg2.every((e) => e.folder === '旅行'),
    JSON.stringify(reg2));
  check('全部选中时保留完整相对路径',
    reg2.length === 3 &&
    reg2.every((e) => String(e.rel).indexOf('旅行/2024/') === 0),
    JSON.stringify(reg2.map((e) => e.rel)));

  /* 4) Shift 连选一段 */
  await clearRegistry();
  await pickFolder();
  await sleep(600);
  await clickPanelButton('pm-geo-pick-none');
  await sleep(200);
  await clickRow(0, {});
  await sleep(200);
  await clickRow(2, { shift: true });
  await sleep(300);
  const afterShift = await panelState();
  check('Shift 连选一段',
    afterShift.ok && afterShift.rows.filter((r) => r.on).length === 3 &&
    afterShift.rows[0].on && afterShift.rows[1].on && afterShift.rows[2].on,
    JSON.stringify(afterShift.rows && afterShift.rows.map((r) => r.on)));

  await clickPanelButton('pm-geo-pick-ok');
  await sleep(2500);
  const reg3 = await registry();
  check('Shift 选中的三个都导入了', reg3.length === 3, JSON.stringify(reg3));
  check('整夹都选了 → 保留文件夹层级',
    reg3.length === 3 && reg3.every((e) => e.folder === '旅行'),
    JSON.stringify(reg3));

  /* 5) 浏览器不给相对路径时（WebView2 的原生对话框、部分 Edge 版本
        选文件夹后不填 webkitRelativePath）也必须弹清单 ——
        旧判据只看相对路径，会整包静默导入，用户既看不到清单也没法挑着传。 */
  await clearRegistry();
  await pickFolderWithoutRel();
  await sleep(600);
  const noRelState = await panelState();
  check('没有相对路径时也弹清单（不能静默整包导入）',
    noRelState.ok && noRelState.hidden === false, JSON.stringify(noRelState));
  check('清单列出了全部文件',
    noRelState.ok && noRelState.rows.length === FILES.length,
    JSON.stringify(noRelState.rows && noRelState.rows.length));
  const regBefore = await registry();
  check('确认之前没有导入任何文件', regBefore.length === 0, JSON.stringify(regBefore));

  await clickPanelButton('pm-geo-pick-ok');
  await sleep(2500);
  const reg4 = await registry();
  /* 不排序比较：中文的 sort 顺序按码位走，写死顺序容易对不上 */
  const rels4 = reg4.map((e) => e.rel);
  check('确认后按文件名导入（不支持的文件仍然不导）',
    reg4.length === 3 &&
    ['青岛.kml', '西湖.kml', '黄山.kml'].every((r) => rels4.indexOf(r) >= 0),
    JSON.stringify(rels4));
} finally {
  if (sessionToken) {
    const left = await clearRegistry();
    check('测试结束已清空服务端地理文件注册表', left.length === 0, '残留=' + left.length);
  }
  await send('Target.closeTarget', { targetId: created.targetId });
  ws.close();
}

const failed = results.filter((r) => !r.ok);
console.log('\n' + (failed.length ? failed.length + ' 项未通过' : '全部通过') +
  '（共 ' + results.length + ' 项）');
process.exitCode = failed.length ? 1 : 0;
