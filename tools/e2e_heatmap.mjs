/* 端到端验证：地图左上角工具列的「热力」按钮 → 照片密度热力层。
 *
 * 走真实浏览器（headless Chrome + CDP）与真实服务端（tools/serve_fixed.py，
 * 临时工作目录，不碰用户数据）。验证这些事：
 *   1. 工具列里有「热力」按钮，样式与同列按钮相称（不是被撑成整行的大按钮）；
 *   2. 默认关闭：点一下才出现 canvas，再点一下收起来；
 *   3. **canvas 上真的画出了像素** —— 这是单元测试覆盖不到的路径
 *      （单测里 getContext 是空桩），必须用真实浏览器读回像素验证；
 *   4. 缩放后热力层会重绘（onZoomChange 生效），像素仍在；
 *   5. 按钮的 aria/active 状态（pm-tool-on）跟着开关走。
 *
 * 两个坑：
 *   - 地图在 iframe 里，canvas 在 iframe 文档中，取像素要用 iframe 的
 *     contentDocument + contentWindow，跟外层文档不是一个 realm。
 *   - headless Chrome 的 devicePixelRatio 是 1，但 canvas 尺寸取决于
 *     容器 getBoundingClientRect —— iframe 初始可能还没布局完，
 *     所以取像素前要先等到容器有实际宽高。
 */

const BASE = process.argv[2];
if (!BASE) {
  console.error('用法: node e2e_heatmap.mjs http://127.0.0.1:PORT [cdp地址]');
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
await send('Page.navigate', { url: BASE + '/' }, session);
await sleep(5000);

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

/* 1) 工具列里有「热力」按钮，尺寸与同列按钮相称 */
const btn = await evaluate(`(() => {
  const doc = document.getElementById('mapframe').contentDocument;
  const box = doc.querySelector('.pm-map-tools');
  if (!box) return { ok: false, why: '没有工具列' };
  const labels = Array.from(box.children).map((c) => c.textContent);
  const target = Array.from(box.querySelectorAll('button'))
    .find((b) => b.textContent.trim() === '热力');
  if (!target) return { ok: false, labels: labels };
  const rect = target.getBoundingClientRect();
  const siblings = Array.from(box.querySelectorAll('button'))
    .filter((b) => b !== target)
    .map((b) => Math.round(b.getBoundingClientRect().width));
  return {
    ok: true,
    labels: labels,
    cls: target.className,
    w: Math.round(rect.width),
    h: Math.round(rect.height),
    siblings: siblings,
    title: target.title || ''
  };
})()`);
check('工具列里有「热力」按钮', btn.ok, JSON.stringify(btn.labels || btn.why));
check('「热力」按钮用的是 pm-tool 样式', btn.ok && btn.cls.includes('pm-tool'), btn.cls);
check('「热力」按钮尺寸与同列按钮相称',
  btn.ok && btn.w <= 64 && btn.siblings.every((w) => Math.abs(w - btn.w) <= 24),
  '热力宽=' + btn.w + 'px 同列=' + JSON.stringify(btn.siblings));

/* 2) 默认关闭（canvas 节点在 mount 时就建好，但 display:none）；点一下出现，再点一下收起 */
const toggle = await evaluate(`(() => {
  const doc = document.getElementById('mapframe').contentDocument;
  const button = Array.from(doc.querySelectorAll('.pm-map-tools button'))
    .find((b) => b.textContent.trim() === '热力');
  const canvasOf = () => doc.querySelector('canvas.pm-heatmap');
  const before = canvasOf();
  const beforeState = {
    exists: !!before,
    display: before ? before.style.display : null,
    on: button.className.includes('pm-tool-on')
  };
  button.click();
  const after = canvasOf();
  const mid = {
    hasCanvas: !!after,
    display: after ? after.style.display : null,
    on: button.className.includes('pm-tool-on'),
    title: button.title || ''
  };
  if (after) button.click();
  const off = {
    display: after ? after.style.display : null,
    on: button.className.includes('pm-tool-on')
  };
  return { ok: true, before: beforeState, mid: mid, off: off };
})()`);
check('默认热力层是关闭的（canvas 隐藏、按钮无激活态）',
  toggle.before.display === 'none' && !toggle.before.on,
  JSON.stringify(toggle.before));
check('点一下出现 canvas', toggle.mid.hasCanvas, JSON.stringify(toggle.mid));
check('开启时按钮加上 pm-tool-on 状态', toggle.mid.on, JSON.stringify(toggle.mid));
check('再点一下收起 canvas',
  toggle.off.display === 'none' && !toggle.off.on, JSON.stringify(toggle.off));

/* 3) 关键：canvas 上真的画出了像素。
      getContext 在单元测试里是空桩，这里必须用真实浏览器读回像素。 */
const painted = await evaluate(`(() => {
  const doc = document.getElementById('mapframe').contentDocument;
  const button = Array.from(doc.querySelectorAll('.pm-map-tools button'))
    .find((b) => b.textContent.trim() === '热力');
  if (button.className.includes('pm-tool-on')) button.click();  // 确保是关的
  button.click();  // 打开

  const canvas = doc.querySelector('canvas.pm-heatmap');
  if (!canvas) return { ok: false, why: '没有 canvas' };
  const ctx = canvas.getContext('2d');
  if (!ctx) return { ok: false, why: '拿不到 2d 上下文' };

  const w = canvas.width;
  const h = canvas.height;
  if (!w || !h) return { ok: false, why: 'canvas 尺寸为 0：' + w + 'x' + h };

  const data = ctx.getImageData(0, 0, w, h).data;
  let opaque = 0;
  let colored = 0;
  let maxAlpha = 0;
  for (let i = 0; i < data.length; i += 4) {
    const a = data[i + 3];
    if (a > 0) opaque++;
    if (a > maxAlpha) maxAlpha = a;
    /* 有颜色分量（不是纯灰度）说明走的是 heatColor 的色标 */
    if (a > 0 && (data[i] > 0 || data[i + 1] > 0 || data[i + 2] > 0)) colored++;
  }
  return {
    ok: true, w: w, h: h,
    total: w * h,
    opaque: opaque,
    colored: colored,
    maxAlpha: maxAlpha,
    pct: Math.round(opaque / (w * h) * 1000) / 10
  };
})()`);
check('热力 canvas 有实际尺寸', painted.ok && painted.w > 0 && painted.h > 0,
  painted.w + 'x' + painted.h);
check('canvas 上真的画出了非透明像素',
  painted.ok && painted.opaque > 0,
  '不透明像素=' + painted.opaque + ' (' + painted.pct + '%) maxAlpha=' + painted.maxAlpha);
check('像素走的是色标（有彩色分量，不是一片灰）',
  painted.ok && painted.colored > 0,
  '彩色像素=' + painted.colored + '/' + (painted.opaque || 0));
check('热力覆盖范围合理（不是全屏也不是一两个点）',
  painted.ok && painted.pct > 0.1 && painted.pct < 90,
  '占比=' + painted.pct + '%');

/* 3b) 投影正确性：不能拿「簇代表的位置」当基准 —— 簇是懒建的，
       代表点与全部照片点的分布本来就不同，比出来的差值没有意义。
       正确做法：取 PHOTOS 里每张照片的经纬度，用地图自身的投影算出
       期望像素位置，再检查这些位置上是否真的有热力像素。 */
const alignment = await evaluate(`(() => {
  const doc = document.getElementById('mapframe').contentDocument;
  const win = document.getElementById('mapframe').contentWindow;
  const canvas = doc.querySelector('canvas.pm-heatmap');
  const ctx = canvas.getContext('2d');
  const data = ctx.getImageData(0, 0, canvas.width, canvas.height).data;

  /* PHOTOS / adapter / map 都是顶层 let|const，属于全局词法绑定，
     不挂在 window 上。Runtime.evaluate 默认在外层 realm 求值，
     所以要用 iframe 窗口自己的 eval —— 它的全局环境就是地图页。 */
  let photos = [];
  try {
    photos = win.eval('PHOTOS') || [];
  } catch (e) {
    return { ok: false, why: '取不到 PHOTOS: ' + e.message };
  }
  photos = photos.filter((p) => p && isFinite(p.lat) && isFinite(p.lon));
  if (!photos.length) return { ok: false, why: 'PHOTOS 里没有带坐标的照片' };

  /* 直接用热力层自己的 adapter 投影 —— 与实现走同一条路径 */
  let toPixel = null;
  try {
    toPixel = win.eval('adapter').toPixel;
  } catch (e) {
    return { ok: false, why: '取不到 adapter: ' + e.message };
  }
  if (typeof toPixel !== 'function') {
    return { ok: false, why: 'adapter.toPixel 不是函数' };
  }

  /* 半径：热力核半径 28px，容差取 36px */
  const TOL = 36;
  let hits = 0;
  const misses = [];
  for (const p of photos) {
    const pt = toPixel(p.lat, p.lon);
    if (!pt || !isFinite(pt.x) || !isFinite(pt.y)) { misses.push({ p: p, why: '投影失败' }); continue; }
    let found = false;
    for (let dy = -TOL; dy <= TOL && !found; dy += 2) {
      for (let dx = -TOL; dx <= TOL && !found; dx += 2) {
        const x = Math.round(pt.x + dx);
        const y = Math.round(pt.y + dy);
        if (x < 0 || y < 0 || x >= canvas.width || y >= canvas.height) continue;
        if (data[(y * canvas.width + x) * 4 + 3] > 0) found = true;
      }
    }
    if (found) hits++;
    else misses.push({ lat: p.lat, lon: p.lon, x: Math.round(pt.x), y: Math.round(pt.y) });
  }
  return {
    ok: true, photos: photos.length, hits: hits, misses: misses,
    ratio: Math.round(hits / photos.length * 1000) / 10
  };
})()`);
check('每张照片的投影位置都有热力像素（投影正确）',
  alignment.ok && alignment.ratio >= 99,
  JSON.stringify(alignment));

/* 4) 缩放后热力层重绘：onZoomChange 生效，canvas 重新绘制过 */
const afterZoom = await evaluate(`(() => {
  const doc = document.getElementById('mapframe').contentDocument;
  const canvas = doc.querySelector('canvas.pm-heatmap');
  if (!canvas) return { ok: false };
  const before = canvas.getContext('2d')
    .getImageData(0, 0, canvas.width, canvas.height).data.slice();
  let beforeOpaque = 0;
  for (let i = 3; i < before.length; i += 4) if (before[i] > 0) beforeOpaque++;

  /* 触发一次缩放：Leaflet 地图的缩放按钮在地图页里 */
  const zoomIn = doc.querySelector('.leaflet-control-zoom-in');
  let zoomed = false;
  if (zoomIn) { zoomIn.click(); zoomed = true; }
  return new Promise((resolve) => {
    setTimeout(() => {
      const after = canvas.getContext('2d')
        .getImageData(0, 0, canvas.width, canvas.height).data;
      let afterOpaque = 0;
      for (let i = 3; i < after.length; i += 4) if (after[i] > 0) afterOpaque++;
      /* 像素内容不能与缩放前完全一致 —— 缩放会改变投影后的像素分布 */
      let changed = false;
      for (let i = 0; i < after.length; i += 4) {
        if (after[i + 3] !== before[i + 3]) { changed = true; break; }
      }
      resolve({ ok: true, zoomed: zoomed, beforeOpaque: beforeOpaque,
                afterOpaque: afterOpaque, changed: changed });
    }, 1200);
  });
})()`);
check('地图缩放按钮存在', afterZoom.ok && afterZoom.zoomed, JSON.stringify(afterZoom));
check('缩放后热力层重绘（像素分布有变化）',
  afterZoom.ok && afterZoom.changed,
  'before=' + afterZoom.beforeOpaque + ' after=' + afterZoom.afterOpaque +
  ' changed=' + afterZoom.changed);
check('缩放后热力层仍非空',
  afterZoom.ok && afterZoom.afterOpaque > 0, 'after=' + afterZoom.afterOpaque);

/* 5) 收尾：关掉热力，确认能干净地恢复 */
const cleanup = await evaluate(`(() => {
  const doc = document.getElementById('mapframe').contentDocument;
  const button = Array.from(doc.querySelectorAll('.pm-map-tools button'))
    .find((b) => b.textContent.trim() === '热力');
  if (button && button.className.includes('pm-tool-on')) button.click();
  const canvas = doc.querySelector('canvas.pm-heatmap');
  return {
    on: button ? button.className.includes('pm-tool-on') : null,
    display: canvas ? canvas.style.display : 'removed'
  };
})()`);
check('关掉后状态复位', !cleanup.on, JSON.stringify(cleanup));

await send('Target.closeTarget', { targetId: created.targetId });
ws.close();

const failed = results.filter((r) => !r.ok);
console.log('\n' + (failed.length ? failed.length + ' 项未通过' : '全部通过') +
  '（共 ' + results.length + ' 项）');
process.exitCode = failed.length ? 1 : 0;
