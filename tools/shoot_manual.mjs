/* 给使用说明书拍界面截图。
 *
 * 拍的是「说明书里讲到的那一面」—— 界面导览、补录定位、回收站、
 * 活动状态条等等。图片存到 docs/images/manual/ 下。
 *
 * 用法：
 *   node tools/shoot_manual.mjs <base> <cdp> [输出目录]
 *
 * 依赖无头 Chrome 的 CDP（跟 tools/run_e2e.mjs 一样）。
 */

import fs from 'node:fs';
import path from 'node:path';

const BASE = process.argv[2];
if (!BASE) {
  console.error('用法: node tools/shoot_manual.mjs http://127.0.0.1:PORT/ [cdp] [输出目录]');
  process.exit(2);
}
const ROOT_URL = BASE.endsWith('/') ? BASE : BASE + '/';
const CDP = process.argv[3] || 'http://127.0.0.1:9402';
const OUT_DIR = process.argv[4] || path.join('docs', 'images', 'manual');

fs.mkdirSync(OUT_DIR, { recursive: true });

function connect(wsUrl) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(wsUrl);
    ws.addEventListener('open', () => resolve(ws));
    ws.addEventListener('error', () => reject(new Error('websocket 连接失败')));
  });
}

let seq = 0;
const pending = new Map();
function makeSender(ws) {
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
await send('Emulation.setDeviceMetricsOverride', {
  width: 1440, height: 900, deviceScaleFactor: 1, mobile: false
}, session);

await send('Page.navigate', { url: ROOT_URL }, session);
await new Promise((r) => setTimeout(r, 6000));

async function evaluate(expression) {
  const out = await send('Runtime.evaluate', {
    expression, returnByValue: true, awaitPromise: true
  }, session);
  if (out.exceptionDetails) {
    throw new Error(JSON.stringify(out.exceptionDetails).slice(0, 500));
  }
  return out.result.value;
}

async function shoot(name, caption) {
  const shot = await send('Page.captureScreenshot', {
    format: 'png', captureBeyondViewport: false
  }, session);
  const file = path.join(OUT_DIR, name + '.png');
  fs.writeFileSync(file, Buffer.from(shot.data, 'base64'));
  const kb = Math.round(fs.statSync(file).size / 1024);
  console.log('  拍到 ' + name + '.png（' + kb + ' KB）' + (caption ? '  ' + caption : ''));
  return file;
}

/* 侧栏滚动到某个区块（截图要能看到目标区块） */
async function scrollTo(selector) {
  await evaluate(`(() => {
    const el = document.querySelector(${JSON.stringify(selector)});
    if (el) el.scrollIntoView({ block: 'start' });
    return !!el;
  })()`);
  await new Promise((r) => setTimeout(r, 400));
}

/* 侧栏滚回顶部 */
async function scrollTop() {
  await evaluate(`(() => {
    const side = document.getElementById('side');
    if (side) side.scrollTop = 0;
    return true;
  })()`);
  await new Promise((r) => setTimeout(r, 300));
}

console.log('拍说明书截图…');

/* 1) 界面总览：顶栏 + 侧栏 + 地图 */
await scrollTop();
await shoot('01-overview', '界面总览');

/* 2) 设置面板：回收站 / 密钥 / 开关 / 照片文件夹 */
const settingsOpened = await evaluate(`(() => {
  const btn = document.getElementById('settings-toggle')
    || document.querySelector('[data-settings-toggle]');
  if (btn) { btn.click(); return true; }
  /* 没有专门的按钮就点开 #settings */
  const s = document.getElementById('settings');
  if (s) { s.hidden = false; return true; }
  return false;
})()`);
await new Promise((r) => setTimeout(r, 500));
console.log('  设置面板：' + (settingsOpened ? '已打开' : '找不到入口'));
await shoot('02-settings', '设置面板');

/* 3) 回收站：先真删几张，让列表有内容可拍。
   **删最后 3 张**，别动前面的 —— 第 4 步要用 pm.photos[0] 打开定位浮层，
   删了第一张的话服务端就按那个 key 找不到照片了。 */
const deleted = await evaluate(`(async () => {
  const pm = window.__photonmap;
  if (!pm) return 0;
  const targets = pm.photos.slice(-3);
  if (!targets.length) return 0;
  const keys = targets.map(function (p) { return p.key; });
  const res = await fetch('/api/locate/open', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      members: keys,
      session: JSON.parse(document.getElementById('pm-config').textContent).session
    })
  });
  const data = await res.json();
  const items = keys
    .filter(function (key) { return data.tokens[key]; })
    .map(function (key) { return { key: key, token: data.tokens[key] }; });
  if (!items.length) return 0;
  await fetch('/api/photos/trash', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      session: JSON.parse(document.getElementById('pm-config').textContent).session,
      items: items
    })
  });
  return items.length;
})()`);
console.log('  为截图删了 ' + deleted + ' 张（回收站里有内容可拍）');
await new Promise((r) => setTimeout(r, 2500));

await evaluate(`(() => {
  const head = document.getElementById('trash-head');
  const list = document.getElementById('trash-list');
  if (head && list && list.hidden) head.click();
  return true;
})()`);
await new Promise((r) => setTimeout(r, 1200));
await shoot('03-trash', '回收站');

/* 4) 补录定位浮层。
   走**真实界面路径**：点侧栏里的第一张照片（真实用户就是这么打开浮层的）。
   openLocate 内部要 await prepareOverlay()（加载地图引擎），要等久一点。 */
const locateOpened = await evaluate(`(async () => {
  /* 先收起设置面板，别让它遮住浮层 */
  const settings = document.getElementById('settings');
  if (settings && !settings.hidden) settings.hidden = true;
  const pm = window.__photonmap;
  if (!pm) return 'no-pm';
  const target = pm.pending[0] || pm.photos[0];
  if (!target) return 'no-photo(photos=' + pm.photos.length + ',pending=' + pm.pending.length + ')';
  const diag = 'key=' + target.key;
  try {
    await pm.openLocate(target.key);
  } catch (err) {
    return 'error:' + (err && err.message ? err.message : String(err)) + ' ' + diag;
  }
  const el = document.getElementById('locate');
  if (el && !el.hidden) return 'ok';
  /* 没开成：看看服务端能不能按这个 key 找到照片 */
  try {
    const res = await fetch('/api/photos?system=gcj02', { cache: 'no-store' });
    const data = await res.json();
    const all = (data.photos || []).concat(data.pending || []);
    const hit = all.filter(function (p) { return p.key === target.key; });
    return 'closed ' + diag + ' 服务端能找到=' + hit.length + '/' + all.length;
  } catch (err) {
    return 'closed ' + diag;
  }
})()`);
console.log('  定位浮层：' + locateOpened);
await new Promise((r) => setTimeout(r, 2500));
await shoot('04-locate', '补录定位');

/* 关掉浮层，别挡住后面的截图 */
await evaluate(`(() => {
  const pm = window.__photonmap;
  if (pm && pm.closeLocate) pm.closeLocate();
  return true;
})()`);
await new Promise((r) => setTimeout(r, 800));

/* 5) 活动状态条：拍**两种**真实文案，各放说明书对应章节。
   要在没有真实任务时拍 —— 否则轮询会立刻把文案覆盖掉。
   文案必须与 updateActivity() 里的实际输出一致，别拼两种场景。 */
await evaluate(`(async () => {
  /* 等后台任务排空（删照片的搬运） */
  for (let i = 0; i < 40; i++) {
    const res = await fetch('/api/trash', { cache: 'no-store' });
    const data = await res.json();
    if (!data.jobs || !Object.keys(data.jobs).length) break;
    await new Promise(function (r) { setTimeout(r, 250); });
  }
  return true;
})()`);
await new Promise((r) => setTimeout(r, 800));

/* 5a) 首次加载照片的提示（对应「不用干等」章节） */
await evaluate(`(() => {
  const el = document.getElementById('activity');
  const text = document.getElementById('activity-text');
  if (!el || !text) return false;
  /* 文案要跟界面上真实显示的一致（2026-12-10 改了加载提示）：
     现在会多一句「还剩 N 张」与「预计还需 X 秒」。 */
  text.textContent = '正在加载照片 120/800 张，还剩 680 张，预计还需 18 秒，可以先看地图，后台会继续加载。';
  el.hidden = false;
  return true;
})()`);
await new Promise((r) => setTimeout(r, 400));
await shoot('05-activity', '加载进度提示');

/* 5b) 删除照片后的后台搬运提示（对应「照片回收站」章节） */
await evaluate(`(() => {
  const el = document.getElementById('activity');
  const text = document.getElementById('activity-text');
  if (!el || !text) return false;
  text.textContent = '正在搬进回收站 3/12 张';
  el.hidden = false;
  return true;
})()`);
await new Promise((r) => setTimeout(r, 400));
await shoot('08-moving', '搬运进度提示');

/* 还原 */
await evaluate(`(() => {
  const el = document.getElementById('activity');
  if (el) el.hidden = true;
  return true;
})()`);

/* 6) 统计面板 */
await evaluate(`(() => {
  const head = document.getElementById('stats-block')
    ? document.querySelector('#stats-block summary')
    : null;
  if (head) { head.click(); return true; }
  return false;
})()`);
await new Promise((r) => setTimeout(r, 600));
await shoot('06-stats', '统计');

/* 7) 播放轨迹 / 时间轴 */
await evaluate(`(() => {
  const pm = window.__photonmap;
  if (!pm || !pm.timelinePhotos) return false;
  pm.seekTimeline(2);
  return true;
})()`);
await new Promise((r) => setTimeout(r, 900));
await shoot('07-timeline', '时间轴');

console.log('拍完了，图片在 ' + OUT_DIR);
await send('Target.closeTarget', { targetId: created.targetId });
ws.close();
process.exit(0);
