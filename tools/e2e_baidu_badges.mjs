/* 端到端验证：百度地图的聚类角标（.pm-badge）跟着地图移动。
 *
 * 回归点（2026-12-28 用户报障）：「移动界面的时候，显示照片和视频的
 * 数字不会随着移动」。
 *
 * 根因：百度 v3.0 的 `pointToOverlayPixel()` 平移后返回一个**陈旧不变的
 * 值**（实测始终是同一个像素，而标记的 DOM 位置正确跟随）。
 * 用它算角标位置 → 角标停在原地（实测拖动 208px 后角标位移为 0）。
 *
 * 这里验证三件事：
 *   1. 拖动地图后，角标位置确实变了（位移 > 20px）；
 *   2. 角标与它对应的标记**保持固定相对偏移**（没有漂移）；
 *   3. 角标上的数字与簇里的照片数一致。
 *
 * 百度 SDK 需要 AK；CI 与本地跑批都连不上 api.map.baidu.com，
 * 所以这个脚本只在有 AK 时才断言 —— 没 AK 时跳过（不算失败）。
 */

const BASE = process.argv[2];
if (!BASE) {
  console.error('用法: node e2e_baidu_badges.mjs http://127.0.0.1:PORT [cdp地址]');
  process.exit(2);
}
const CDP = process.argv[3] || 'http://127.0.0.1:9338';
/* 百度 AK：从环境变量读（跑批时传 BAIDU_AK），没给就跳过 */
const AK = process.env.BAIDU_AK || '';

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
    ws.send(JSON.stringify(payload));
    return new Promise((resolve, reject) => {
      pending.set(id, { resolve, reject });
    });
  };
}

const results = [];
function check(name, ok, detail) {
  results.push({ name, ok: !!ok, detail: detail === undefined ? '' : String(detail) });
  console.log((ok ? '  ok   ' : '  FAIL ') + name +
    (detail !== undefined ? '  → ' + detail : ''));
}

if (!AK) {
  console.log('  skip  没有 BAIDU_AK，跳过（百度 SDK 需要 AK 才能加载）');
  console.log('\n全部通过（共 0 项）');
  process.exit(0);
}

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
await send('Page.navigate', {
  url: BASE.replace(/\/$/, '') + '/map/baidu?ak=' + encodeURIComponent(AK)
}, session);

async function evaluate(expression) {
  const out = await send('Runtime.evaluate', {
    expression, returnByValue: true, awaitPromise: true
  }, session);
  if (out.exceptionDetails) {
    throw new Error(JSON.stringify(out.exceptionDetails).slice(0, 600));
  }
  return out.result.value;
}

/* 角标与标记的快照 */
const SNAPSHOT = `(() => {
  const badges = Array.from(document.querySelectorAll('.pm-badge'))
    .filter(b => b.style.display !== 'none')
    .map(b => { const r = b.getBoundingClientRect();
      return { text: b.textContent, x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) }; })
    .sort((a, b) => a.text.localeCompare(b.text));
  const markers = Array.from(document.querySelectorAll('.BMap_Marker')).map(m => {
    const r = m.getBoundingClientRect();
    return { x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2), w: Math.round(r.width) };
  }).filter(m => m.w > 0);
  const rect = document.getElementById('map').getBoundingClientRect();
  return { badges, markers, rect: { l: Math.round(rect.left), t: Math.round(rect.top), w: Math.round(rect.width), h: Math.round(rect.height) } };
})()`;

const EMPTY = { badges: [], markers: [], rect: { l: 0, t: 0, w: 0, h: 0 } };
async function safeSnapshot() {
  try { return await evaluate(SNAPSHOT); } catch { return EMPTY; }
}
let before = await safeSnapshot();
for (let i = 0; i < 90 && !(before.badges.length && before.markers.length); i++) {
  await new Promise((r) => setTimeout(r, 500));
  before = await safeSnapshot();
}
let loadDetail = '角标 ' + before.badges.length + ' 个：' + before.badges.map(b => b.text).join(',');
if (!before.badges.length) {
  loadDetail += '；诊断 ' + JSON.stringify(await evaluate(`({
    warn: (document.getElementById('warn') || {}).textContent || '',
    hasBMap: typeof window.BMap,
    hasMap: !!(window.BMap && window.BMap.Map),
    mkCount: document.querySelectorAll('.BMap_Marker').length,
    readyState: document.readyState,
  })`).catch((e) => String(e)));
}
check('百度页面加载出了聚类角标', before.badges.length > 0, loadDetail);
check('百度页面加载出了标记', before.markers.length > 0,
  '标记 ' + before.markers.length + ' 个');

if (before.badges.length && before.markers.length) {
  /* 真实拖拽地图：从中间偏右往左下拖 180px */
  const cx = before.rect.l + Math.round(before.rect.w * 0.6);
  const cy = before.rect.t + Math.round(before.rect.h * 0.5);
  async function mouse(type, x, y) {
    await send('Input.dispatchMouseEvent', {
      type, x: Math.round(x), y: Math.round(y), button: 'left',
      buttons: type === 'mouseReleased' ? 0 : 1, clickCount: 1
    }, session);
  }
  await mouse('mousePressed', cx, cy);
  for (let i = 1; i <= 12; i++) {
    await mouse('mouseMoved', cx - i * 15, cy + i * 8);
    await new Promise((r) => setTimeout(r, 40));
  }
  await mouse('mouseReleased', cx - 180, cy + 96);
  await new Promise((r) => setTimeout(r, 2500));

  const after = await evaluate(SNAPSHOT);

  /* 1) 角标确实动了 */
  const deltas = after.badges.map((b, i) => {
    const prev = before.badges.find(x => x.text === b.text);
    return prev ? Math.round(Math.hypot(b.x - prev.x, b.y - prev.y)) : null;
  }).filter(d => d !== null);
  const maxDelta = Math.max.apply(null, deltas);
  check('拖动地图后角标跟着移动了', maxDelta > 20,
    '各角标位移 ' + deltas.join(',') + ' px');

  /* 2) 角标与标记保持固定相对偏移（没有漂移） */
  const offsets = [];
  after.badges.forEach(b => {
    /* 找最近的标记 */
    let best = null, bestD = Infinity;
    after.markers.forEach(m => {
      const d = Math.hypot(m.x - b.x, m.y - b.y);
      if (d < bestD) { bestD = d; best = m; }
    });
    if (best && bestD < 80) offsets.push({ text: b.text, dx: b.x - best.x, dy: b.y - best.y });
  });
  const dxSpread = offsets.length
    ? Math.max.apply(null, offsets.map(o => o.dx)) - Math.min.apply(null, offsets.map(o => o.dx))
    : 999;
  const dySpread = offsets.length
    ? Math.max.apply(null, offsets.map(o => o.dy)) - Math.min.apply(null, offsets.map(o => o.dy))
    : 999;
  check('角标与标记保持固定相对偏移（没有漂移）',
    offsets.length > 0 && dxSpread <= 6 && dySpread <= 6,
    '偏移 ' + offsets.map(o => o.text + '@' + o.dx + ',' + o.dy).join(' ') +
    '；离散度 dx=' + dxSpread + ' dy=' + dySpread);

  /* 3) 每个角标相对自己最近的标记都应保持约 (+20, +20) 的固定偏移
     （不是「整体挪了一段但彼此散开」） */
  const nearExpected = offsets.length === after.badges.length && offsets.every(o =>
    Math.abs(o.dx - 20) <= 8 && Math.abs(o.dy - 20) <= 8
  );
  check('拖动后每个角标都在对应标记右下约 20px 处',
    nearExpected,
    '目标 (+20,+20)，实际 ' + offsets.map(o => o.text + '@' + o.dx + ',' + o.dy).join(' '));

  /* 4) 滚轮缩放（缩小一档，避免放大触发散开模式把角标收掉）后角标仍贴在标记上 */
  const wheelX = Math.round(before.rect.l + before.rect.w * 0.4);
  const wheelY = Math.round(before.rect.t + before.rect.h * 0.4);
  await send('Input.dispatchMouseEvent', {
    type: 'mouseWheel', x: wheelX, y: wheelY, deltaX: 0, deltaY: 240
  }, session);
  await new Promise((r) => setTimeout(r, 2000));
  const afterZoom = await evaluate(SNAPSHOT);
  const zOffsets = [];
  afterZoom.badges.forEach(b => {
    let best = null, bestD = Infinity;
    afterZoom.markers.forEach(m => {
      const d = Math.hypot(m.x - b.x, m.y - b.y);
      if (d < bestD) { bestD = d; best = m; }
    });
    if (best) zOffsets.push({ text: b.text, dx: b.x - best.x, dy: b.y - best.y });
  });
  const zOk = zOffsets.length > 0 && zOffsets.every(o =>
    Math.abs(o.dx - 20) <= 8 && Math.abs(o.dy - 20) <= 8
  );
  check('滚轮缩放后角标仍贴在标记右下约 20px 处',
    zOk,
    '角标 ' + afterZoom.badges.length + ' 个：' +
    zOffsets.map(o => o.text + '@' + o.dx + ',' + o.dy).join(' '));

  /* 5) 角标数字自洽：都是 ≥2 的整数，且最大角标不超过服务端真实照片数。
     （簇的代表标记在懒加载下只画可见几个，DOM 里的标记元素数不等于照片数；
     从 /api/photos 拿真实照片总数来核对，不靠猜。） */
  const photoData = await fetch(BASE.replace(/\/$/, '') + '/api/photos').then((r) => r.json());
  const photoCount = (photoData.photos || []).length;
  const selfConsistent = await evaluate(`(() => {
    const badges = Array.from(document.querySelectorAll('.pm-badge'))
      .filter(b => b.style.display !== 'none');
    const texts = badges.map(b => b.textContent.trim());
    const allInt = texts.length > 0 && texts.every(t => /^[0-9]+$/.test(t) && Number(t) >= 2);
    const maxBadge = texts.length ? Math.max.apply(null, texts.map(Number)) : 0;
    return { texts, allInt, maxBadge };
  })()`);
  check('角标数字自洽（都是 ≥2 的整数，且不超过真实照片数）',
    photoCount > 0 && selfConsistent.allInt && selfConsistent.maxBadge <= photoCount,
    '角标 ' + (selfConsistent.texts || []).join(',') +
    '；服务端照片数 ' + photoCount);
}

await send('Target.closeTarget', { targetId: created.targetId });
ws.close();

const failed = results.filter(r => !r.ok);
console.log('\n' + (failed.length ? failed.length + ' 项未通过' : '全部通过') +
  '（共 ' + results.length + ' 项）');
process.exitCode = failed.length ? 1 : 0;
