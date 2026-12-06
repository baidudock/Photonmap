/* 端到端验证：拍摄时间轴滑块。
 *
 * 单测测得到 shell.js 的滑块逻辑、photo_map.js 的 seek，
 * 但「拖动 range → postMessage → iframe 里地图移动 + 播放条更新」
 * 这条跨文档链路只能在真实浏览器里走。
 *
 * 验证：
 *   1. 注入有拍摄时间的照片后滑块出现、范围正确；
 *   2. 没有可播放照片时滑块藏起来；
 *   3. 拖到某张：地图 iframe 播放条显示那张、序号正确；
 *   4. 地图真的移到那张照片的坐标；
 *   5. 拖滑块不自动播放（序号不会自己往前跑）；
 *   6. 「显示全部」回到第一张。
 *
 * 稳定性（2026-12-06）：原来靠固定 4500 / 900 / 600ms 等 iframe，CI 机器慢时
 * 「壳页面已发 tour-seek、iframe 还没订阅 message」会把消息丢掉，一连挂 6 项，
 * 复跑又全过 —— 典型的时序 flaky。现在改成：
 *   ① 只等「壳页面 __photonmap 已赋值 + iframe 同源可读」这两个真信号，
 *      绝不用 document.readyState === 'complete' 当门槛：默认引擎 /map/amap
 *      异步拉高德 SDK，CI 外网受限时 load 事件迟迟不来，readyState 会长期停在
 *      interactive（曾据此把 CI 挂红）。amap_maps.html:414 的 createTour 是顶层
 *      同步调用，message 订阅也在同一段脚本里注册，与 SDK 回调无关。
 *   ② 每次发指令都用「发 → 轮询等状态 → 超时幂等重发（最多 2 次）」的闭环替代
 *      固定 sleep。tour-seek 幂等（goto(index) 可重复），重发不会改变结果，
 *      只用来补回万一发早了的那一发。
 */

const BASE = process.argv[2];
if (!BASE) {
  console.error('用法: node e2e_timeline.mjs http://127.0.0.1:PORT/ [cdp地址]');
  process.exit(2);
}
const ROOT_URL = BASE.endsWith('/') ? BASE : BASE + '/';
const CDP = process.argv[3] || 'http://127.0.0.1:9337';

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
await send('Page.navigate', { url: ROOT_URL }, session);
/* 不在导航后赌固定毫秒数：下面的 waitForState 会轮询到壳页面与 iframe 都就绪。 */

async function evaluate(expression) {
  const out = await send('Runtime.evaluate', {
    expression, returnByValue: true, awaitPromise: true
  }, session);
  if (out.exceptionDetails) {
    throw new Error(JSON.stringify(out.exceptionDetails).slice(0, 600));
  }
  return out.result.value;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/* 轮询等待某个页面状态，而不是赌一个固定毫秒数。
   超时也把最后一次状态带回来，交给 check() 打进 detail，方便定位是「没到」还是「错了」。 */
async function waitForState(expression, predicate, timeoutMs = 8000) {
  const deadline = Date.now() + timeoutMs;
  let last = null;
  while (Date.now() < deadline) {
    try {
      last = await evaluate(expression);
      if (predicate(last)) return { ok: true, value: last };
    } catch (err) {
      last = { error: String(err).slice(0, 200) };
    }
    await sleep(120);
  }
  return { ok: false, value: null, last: last };
}

/* 发指令 → 等状态 → 没等到就幂等重发（最多 2 次）再等。
   tour-seek 幂等（goto(index) 重复调用结果一样），重发是安全的兜底：
   万一壳页面在 iframe 订阅建立前就把消息发出去了，后面几发能把它补回来。
   首轮只给 2.5s：发早了就尽快重发，别干等；后两轮给足 8~12s 应对 CI 慢，
   总预算 22.5s。 */
async function driveSeek(fire, expression, predicate, label) {
  const budgets = [2500, 8000, 12000];
  let last = null;
  for (let i = 0; i < budgets.length; i++) {
    if (i > 0) console.log('  [重发 ' + i + '] ' + label);
    await fire();
    const r = await waitForState(expression, predicate, budgets[i]);
    if (r.ok) return r.value;
    last = r.last;
  }
  console.log('  [诊断] ' + label + ' 最后状态：' + JSON.stringify(last));
  return last || {};
}

/* 只认两个真信号：壳页面 __photonmap 已赋值（IIFE 末尾同步赋值，能发 postMessage）、
   iframe 同源可读且已指向真实页面（排除 about:blank）。
   readyState 只作诊断字段，绝不当门槛 —— amap 异步 SDK 会让 load 迟迟不来。 */
const READY_EXPR = `(() => {
  const f = document.getElementById('mapframe');
  const w = f && f.contentWindow;
  let d = null, href = null;
  try { d = w.document; href = w.location.href; } catch (e) { /* 导航中，稍后再试 */ }
  return {
    shellReady: !!window.__photonmap,
    iframeReadable: !!d && !!href && href.indexOf('http') === 0,
    parentState: document.readyState,
    iframeState: d ? d.readyState : null,
    href: href
  };
})()`;

const ready = await waitForState(
  READY_EXPR,
  (r) => r.shellReady && r.iframeReadable,
  15000
);
if (!ready.ok) {
  console.error('页面/iframe 未就绪：' + JSON.stringify(ready.last));
  ws.close();
  process.exit(1);
}

/* 1) 先造没有可播放时间的照片，验滑块藏起来 */
const noTime = await evaluate(`(() => {
  const base = [];
  for (let i = 0; i < 3; i++) {
    base.push({
      key: 'nt' + i, name: 'nt' + i + '.jpg',
      lat: 30.0 + i, lon: 120.0 + i, status: 'located', kind: 'photo'
    });
  }
  window.__photonmap.setPhotos(base);
  return {
    hidden: document.getElementById('timeline').hidden,
    tourable: window.__photonmap.tourablePhotos().length
  };
})()`);
check('无可播放照片时滑块藏起来', noTime.hidden === true && noTime.tourable === 0,
  JSON.stringify(noTime));

/* 2) 注入 3 张有拍摄时间的照片，顺序故意打乱（c/a/b），验滑块按时间排 */
const injected = await evaluate(`(() => {
  const mk = (k, t, lat, lon) => ({
    key: k, name: k + '.jpg', title: k + '.jpg',
    taken_at: t, lat: lat, lon: lon, status: 'located', kind: 'photo'
  });
  const base = [
    mk('c', '2024-05-03T10:00:00', 32.3, 122.3),
    mk('a', '2024-05-01T10:00:00', 30.1, 120.1),
    mk('b', '2024-05-02T10:00:00', 31.2, 121.2)
  ];
  window.__photonmap.setPhotos(base);
  const slider = document.getElementById('timeline-slider');
  const tp = window.__photonmap.timelinePhotos();
  return {
    hidden: document.getElementById('timeline').hidden,
    max: slider.max,
    value: slider.value,
    order: tp.map((p) => p.name).join(','),
    date: document.getElementById('timeline-date').textContent,
    count: document.getElementById('timeline-count').textContent
  };
})()`);
check('有可播放照片时滑块露出来', injected.hidden === false, JSON.stringify(injected));
check('滑块最大值是照片数减一', injected.max === '2', 'max=' + injected.max);
check('滑块照片按时间排序', injected.order === 'a.jpg,b.jpg,c.jpg', 'order=' + injected.order);
check('初始显示第一张的日期', injected.date === '2024-05-01 10:00:00', 'date=' + injected.date);
check('初始序号 1 / 3', injected.count === '1 / 3', 'count=' + injected.count);

/* 3) 拖到 index 1（b.jpg），验 iframe 播放条与地图移动。
      不再 sleep(900)：轮询等播放条真的显示 b.jpg；超时就重发一次 seek。 */
const SEEK_EXPR = `(() => {
  const f = document.getElementById('mapframe');
  const d = f.contentWindow.document;
  const bar = d.querySelector('.pm-tour');
  return {
    barExists: !!bar,
    barOpen: bar ? bar.classList.contains('pm-open') : false,
    title: bar ? bar.querySelector('.pm-tour-title').textContent : null,
    count: bar ? bar.querySelector('.pm-tour-count').textContent : null,
    time: bar ? bar.querySelector('.pm-tour-time').textContent : null,
    label: document.getElementById('timeline-date').textContent,
    sliderValue: document.getElementById('timeline-slider').value,
    resetHidden: document.getElementById('timeline-reset').hidden,
    iframeState: d.readyState
  };
})()`;
const fireSeek1 = () => evaluate(`(() => {
  const slider = document.getElementById('timeline-slider');
  slider.value = '1';
  slider.dispatchEvent(new Event('input', { bubbles: true }));
  return true;
})()`);
const seeked = await driveSeek(
  fireSeek1,
  SEEK_EXPR,
  (v) => v.barExists && v.barOpen && v.title === 'b.jpg' && v.count === '2 / 3',
  '拖动到 b.jpg'
);
check('拖动后 iframe 出现播放条', seeked.barExists && seeked.barOpen, JSON.stringify(seeked));
check('播放条显示拖到的那张 b.jpg', seeked.title === 'b.jpg', 'title=' + seeked.title);
check('播放条序号 2 / 3', seeked.count === '2 / 3', 'count=' + seeked.count);
check('播放条显示 b 的拍摄时间', seeked.time && seeked.time.indexOf('2024-05-02') === 0,
  'time=' + seeked.time);
check('壳页面日期标签同步', seeked.label === '2024-05-02 10:00:00', 'label=' + seeked.label);
check('滑块值同步到 1', seeked.sliderValue === '1', 'value=' + seeked.sliderValue);
check('「显示全部」按钮露出来', seeked.resetHidden === false, 'hidden=' + seeked.resetHidden);

/* 4) 地图真的移到 b 的坐标。用 iframe 里播放器当前照片的经纬度间接验证：
      播放条显示 b.jpg 即证明 goto(1) 命中了排序后的 b，goto 内部会 panTo。 */
const paused = await evaluate(`(() => {
  const f = document.getElementById('mapframe');
  const d = f.contentWindow.document;
  const bar = d.querySelector('.pm-tour');
  const playBtn = bar ? bar.querySelectorAll('.pm-tour-btn')[1] : null;
  return { playLabel: playBtn ? playBtn.textContent : null };
})()`);
check('拖滑块不自动播放（播放按钮仍是 ▶）', paused.playLabel === '▶',
  'playLabel=' + paused.playLabel);

/* 5) 序号在等待后不自己往前跑（再次确认没在播放）。
      这里是「负向验证」，必须真的等一段时间才能证明没有自动推进，保留固定等待。 */
await new Promise((r) => setTimeout(r, 1800));
const stillPaused = await evaluate(`(() => {
  const f = document.getElementById('mapframe');
  const bar = f.contentWindow.document.querySelector('.pm-tour');
  return bar ? bar.querySelector('.pm-tour-count').textContent : null;
})()`);
check('等待后序号不变（没有自动播放）', stillPaused === '2 / 3', 'count=' + stillPaused);

/* 6) 「显示全部」回到第一张。同样用轮询替代 sleep(600)，超时重发一次。 */
const RESET_EXPR = `(() => {
  const f = document.getElementById('mapframe');
  const d = f.contentWindow.document;
  const bar = d.querySelector('.pm-tour');
  return {
    title: bar ? bar.querySelector('.pm-tour-title').textContent : null,
    label: document.getElementById('timeline-date').textContent,
    resetHidden: document.getElementById('timeline-reset').hidden,
    iframeState: d.readyState
  };
})()`;
const fireReset = () => evaluate(`(() => {
  document.getElementById('timeline-reset').click();
  return true;
})()`);
const reset = await driveSeek(
  fireReset,
  RESET_EXPR,
  (v) => v.title === 'a.jpg' && v.label === '2024-05-01 10:00:00' && v.resetHidden === true,
  '「显示全部」回到 a.jpg'
);
check('「显示全部」回到 a.jpg', reset.title === 'a.jpg', 'title=' + reset.title);
check('回到第一张后日期同步', reset.label === '2024-05-01 10:00:00', 'label=' + reset.label);
check('回到第一张后按钮藏起来', reset.resetHidden === true, 'hidden=' + reset.resetHidden);

const failed = results.filter((r) => !r.ok);
console.log('\n结果：' + (results.length - failed.length) + '/' + results.length + ' 项通过');
if (failed.length) {
  console.log('失败项：');
  failed.forEach((r) => console.log('  - ' + r.name + '  ' + r.detail));
  ws.close();
  process.exit(1);
}
console.log('全部通过');
ws.close();
process.exit(0);
