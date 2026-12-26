/* 验证「海拔与轨迹统计」面板在真实页面上的表现。
 *
 * 单元测试用的是 DOM 桩件，真机行为还得实测：
 * 面板是否真的出现、数值是否合理、没有数据时是否说人话。
 *
 * 用 headless Chrome + CDP 直连：Node 自带的 WebSocket 就能连，不用装 puppeteer。
 */

const BASE = process.argv[2];
const CDP = process.argv[3] || 'http://127.0.0.1:9336';

function connect(url) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(url);
    ws.addEventListener('open', () => resolve(ws));
    ws.addEventListener('error', () => reject(new Error('ws 连接失败')));
  });
}

let seq = 0;
const pending = new Map();

const version = await fetch(CDP + '/json/version').then((r) => r.json());
const ws = await connect(version.webSocketDebuggerUrl);
ws.addEventListener('message', (ev) => {
  const msg = JSON.parse(ev.data);
  if (msg.id && pending.has(msg.id)) {
    const p = pending.get(msg.id);
    pending.delete(msg.id);
    if (msg.error) p.reject(new Error(JSON.stringify(msg.error)));
    else p.resolve(msg.result);
  }
});

function send(method, params, sessionId) {
  seq += 1;
  const id = seq;
  return new Promise((resolve, reject) => {
    pending.set(id, { resolve, reject });
    const payload = { id, method, params: params || {} };
    if (sessionId) payload.sessionId = sessionId;
    ws.send(JSON.stringify(payload));
  });
}

const results = [];
function check(name, ok, detail) {
  results.push({ name, ok, detail });
  console.log((ok ? '  OK   ' : '  FAIL ') + name + (detail ? '  ' + detail : ''));
}

const target = await send('Target.createTarget', { url: 'about:blank' });
const attached = await send('Target.attachToTarget', { targetId: target.targetId, flatten: true });
const session = attached.sessionId;

await send('Page.enable', {}, session);
await send('Runtime.enable', {}, session);
await send('Page.navigate', { url: BASE + '/' }, session);
await new Promise((r) => setTimeout(r, 4500));

/* 2026-12-26：统计面板从左侧栏迁到顶部菜单，先点「统计」再验证面板表现。 */
await evaluate(`(() => {
  const btn = document.querySelector('.top-menu button[data-panel="stats"]');
  if (!btn) throw new Error('顶部菜单缺少「统计」入口');
  btn.click();
  return true;
})()`);
await new Promise((r) => setTimeout(r, 300));

async function evaluate(expression) {
  const out = await send('Runtime.evaluate', {
    expression, returnByValue: true, awaitPromise: true
  }, session);
  if (out.exceptionDetails) {
    throw new Error(JSON.stringify(out.exceptionDetails).slice(0, 400));
  }
  return out.result.value;
}

/* 1) 面板存在 */
const panel = await evaluate(`(() => {
  const block = document.getElementById('stats-block');
  if (!block) return null;
  const r = block.getBoundingClientRect();
  const text = (id) => {
    const el = document.getElementById(id);
    return el ? el.textContent.trim() : null;
  };
  return {
    exists: true,
    visible: r.width > 0 && r.height > 0,
    open: block.open,
    distance: text('stat-distance'),
    span: text('stat-span'),
    duration: text('stat-duration'),
    altMax: text('stat-alt-max'),
    altMin: text('stat-alt-min'),
    altAvg: text('stat-alt-avg'),
    altGain: text('stat-alt-gain'),
    altHidden: document.getElementById('stats-altitude').hidden,
    note: text('stats-note'),
    noteHidden: document.getElementById('stats-note').hidden
  };
})()`);
check('统计面板存在', !!panel);
if (!panel) {
  console.log('\n面板不存在，后续检查跳过');
  await send('Target.closeTarget', { targetId: target.targetId });
  ws.close();
  process.exitCode = 1;
  process.exit(0);
}
check('统计面板可见', panel.visible);
check('统计面板默认收起（不占地方）', panel.open === false, 'open=' + panel.open);

/* 2) 数值：不该是 NaN 或空白 */
const metrics = {
  '总里程': panel.distance,
  '时间跨度': panel.span,
  '拍摄时长': panel.duration,
  '最高海拔': panel.altMax,
  '最低海拔': panel.altMin,
  '平均海拔': panel.altAvg,
  '累计爬升': panel.altGain
};
Object.entries(metrics).forEach(([name, value]) => {
  check(name + ' 有值',
    !!value && value !== '' && !String(value).includes('NaN')
    && !String(value).includes('undefined'),
    JSON.stringify(value));
});

/* 3) 数值应当与测试数据对得上
   测试数据：西湖 12/42/72 米，青岛 88/118/148 米
   → 最低 12、最高 148、平均 (12+42+72+88+118+148)/6 = 80
   → 累计爬升：按时间顺序 12→42→72→88→118→148 = 30+30+16+30+30 = 136 */
check('最高海拔与测试数据一致',
  panel.altMax === '148.0 m', 'got=' + panel.altMax);
check('最低海拔与测试数据一致',
  panel.altMin === '12.0 m', 'got=' + panel.altMin);
check('平均海拔与测试数据一致',
  panel.altAvg === '80.0 m', 'got=' + panel.altAvg);
check('累计爬升与测试数据一致',
  panel.altGain === '136 m', 'got=' + panel.altGain);
check('总里程大于 0（坐标是递进的）',
  /km|m$/.test(panel.distance || '') && !/^0 /.test(panel.distance || ''),
  'got=' + panel.distance);
check('时间跨度跨了几个月（4 月到 7 月）',
  /天/.test(panel.span || ''), 'got=' + panel.span);

/* 4) 展开面板看布局 */
await evaluate(`(() => {
  const b = document.getElementById('stats-block');
  b.open = true;
  return true;
})()`);
await new Promise((r) => setTimeout(r, 300));

const opened = await evaluate(`(() => {
  const b = document.getElementById('stats-block');
  const rows = Array.from(b.querySelectorAll('.stats-row')).map((r) => {
    const label = r.children[0] ? r.children[0].textContent.trim() : '';
    const value = r.children[1] ? r.children[1].textContent.trim() : '';
    return label + '=' + value;
  });
  const body = b.querySelector('.stats-body');
  return {
    open: b.open,
    rowCount: rows.length,
    rows: rows,
    bodyHeight: body ? body.getBoundingClientRect().height : 0
  };
})()`);
check('展开后能看到内容', opened.open === true && opened.bodyHeight > 40,
  'rows=' + opened.rowCount + ' height=' + opened.bodyHeight);
check('指标行数正确（轨迹 3 + 海拔 4）', opened.rowCount === 7,
  'rows=' + opened.rowCount + ' ' + JSON.stringify(opened.rows));

/* 5) 筛选不应改变统计（统计是全局概览） */
const afterFilter = await evaluate(`(() => {
  const before = {
    distance: document.getElementById('stat-distance').textContent.trim(),
    altMax: document.getElementById('stat-alt-max').textContent.trim()
  };
  const input = document.getElementById('photo-search');
  input.value = 'p0';
  input.dispatchEvent(new Event('input', { bubbles: true }));
  return new Promise((resolve) => setTimeout(() => {
    const after = {
      distance: document.getElementById('stat-distance').textContent.trim(),
      altMax: document.getElementById('stat-alt-max').textContent.trim()
    };
    input.value = '';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    resolve({ before, after });
  }, 500));
})()`);
check('筛选不改变总里程',
  afterFilter.before.distance === afterFilter.after.distance,
  afterFilter.before.distance + ' vs ' + afterFilter.after.distance);
check('筛选不改变最高海拔',
  afterFilter.before.altMax === afterFilter.after.altMax,
  afterFilter.before.altMax + ' vs ' + afterFilter.after.altMax);

/* 收尾 */
await send('Target.closeTarget', { targetId: target.targetId });
ws.close();

const failed = results.filter((r) => !r.ok);
console.log('\n' + (failed.length ? failed.length + ' 项未通过' : '全部通过')
  + '（共 ' + results.length + ' 项）');
process.exitCode = failed.length ? 1 : 0;
