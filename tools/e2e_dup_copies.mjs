/* 验证「重复照片折叠」在真实页面上的表现。
 *
 * 背景：同一张照片常有多个副本（IMG_0001.jpg 与 IMG_0001.jpeg）。
 * 服务端按图像指纹分组，给副本行打了 dup_of（指向代表）与 dup_count（副本数）。
 * 侧栏默认把副本收起来，代表行标出「还有 N 份重复」，
 * 用户点「显示重复」后全部铺开。
 *
 * 单元测试用的是抠出来的函数与 DOM 桩件，真机上的行为还得实测一遍 ——
 * Especially 折叠后的行数、代表行的提示文字、开关按钮的显隐与切换。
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
await new Promise((r) => setTimeout(r, 4000));

async function evaluate(expression) {
  const out = await send('Runtime.evaluate', {
    expression, returnByValue: true, awaitPromise: true
  }, session);
  if (out.exceptionDetails) {
    throw new Error(JSON.stringify(out.exceptionDetails).slice(0, 400));
  }
  return out.result.value;
}

/* 1) 注入带副本标记的行 */
const injected = await evaluate(`(() => {
  const base = {
    lat: 31.23, lon: 121.47, thumb: '', status: 'pending',
    candidate: null, candidates: [], folder: '照片', size: 1000
  };
  const rows = [
    Object.assign({}, base, { key: 'k1', name: 'IMG_0001.jpg', dup_count: 2 }),
    Object.assign({}, base, { key: 'k2', name: 'IMG_0001.jpeg', dup_of: 'k1' }),
    Object.assign({}, base, { key: 'k3', name: 'IMG_0001.png', dup_of: 'k1' }),
    Object.assign({}, base, { key: 'k4', name: 'IMG_0002.jpg' })
  ];
  window.__photonmap.setPending(rows);
  return {
    pendingCount: window.__photonmap.pending.length,
    showDuplicates: window.__photonmap.showDuplicates
  };
})()`);
check('注入了 4 行待确认', injected.pendingCount === 4, JSON.stringify(injected));
check('默认不显示重复', injected.showDuplicates === false);

/* 2) 折叠后：副本不占行，代表行带提示 */
const collapsed = await evaluate(`(() => {
  const rows = Array.from(document.querySelectorAll('#pending-list .pending'));
  const names = rows.map((r) => (r.querySelector('.nm') || {}).textContent || '');
  const hints = rows.map((r) => (r.querySelector('.hint') || {}).textContent || '');
  const button = document.getElementById('show-duplicates');
  return {
    rowCount: rows.length,
    names: names,
    hints: hints,
    buttonHidden: button ? button.hidden : null,
    buttonText: button ? button.textContent : null
  };
})()`);
check('折叠后只剩 2 行（4 行减去 2 个副本）', collapsed.rowCount === 2,
  'rows=' + collapsed.rowCount);
check('副本不再出现在列表里',
  !collapsed.names.includes('IMG_0001.jpeg') && !collapsed.names.includes('IMG_0001.png'),
  JSON.stringify(collapsed.names));
check('代表行还在', collapsed.names.includes('IMG_0001.jpg'));
check('代表行标出还有 2 份重复',
  collapsed.hints.some((h) => h.includes('还有 2 份重复')),
  JSON.stringify(collapsed.hints));
check('「显示重复」按钮可见', collapsed.buttonHidden === false);
check('按钮文字是「显示重复」', collapsed.buttonText === '显示重复',
  JSON.stringify(collapsed.buttonText));

/* 3) 点开关：全部铺开 */
const expanded = await evaluate(`(() => {
  const button = document.getElementById('show-duplicates');
  button.click();
  return new Promise((resolve) => setTimeout(() => {
    const rows = Array.from(document.querySelectorAll('#pending-list .pending'));
    const names = rows.map((r) => (r.querySelector('.nm') || {}).textContent || '');
    resolve({
      rowCount: rows.length,
      names: names,
      buttonText: button.textContent,
      showDuplicates: window.__photonmap.showDuplicates
    });
  }, 300));
})()`);
check('点开后 4 行全在', expanded.rowCount === 4, 'rows=' + expanded.rowCount);
check('副本回来了',
  expanded.names.includes('IMG_0001.jpeg') && expanded.names.includes('IMG_0001.png'),
  JSON.stringify(expanded.names));
check('按钮文字变成「隐藏重复」', expanded.buttonText === '隐藏重复',
  JSON.stringify(expanded.buttonText));
check('状态标记为显示重复', expanded.showDuplicates === true);

/* 4) 再点一次：收回 */
const recollapsed = await evaluate(`(() => {
  const button = document.getElementById('show-duplicates');
  button.click();
  return new Promise((resolve) => setTimeout(() => {
    const rows = Array.from(document.querySelectorAll('#pending-list .pending'));
    resolve({ rowCount: rows.length, buttonText: button.textContent });
  }, 300));
})()`);
check('再点一次又收回 2 行', recollapsed.rowCount === 2,
  'rows=' + recollapsed.rowCount);
check('按钮文字回到「显示重复」', recollapsed.buttonText === '显示重复');

/* 5) 没有副本时按钮不该出现
   注意：真实加载的照片里**确实有副本**（服务端算出来的），
   所以要把已定位那批也换成无副本的，否则按钮保持可见是对的。 */
const noDups = await evaluate(`(() => {
  window.__photonmap.setPhotos([
    { key: 'p1', name: 'B.jpg', lat: 31, lon: 121, status: 'located',
      thumb: '', folder: '照片', size: 1, taken_at: '2024-05-01 10:00:00' }
  ]);
  window.__photonmap.setPending([
    { key: 'x1', name: 'A.jpg', lat: 31, lon: 121, status: 'pending',
      candidate: null, candidates: [], folder: '照片', size: 1 }
  ]);
  return new Promise((resolve) => setTimeout(() => {
    const button = document.getElementById('show-duplicates');
    resolve({
      hidden: button ? button.hidden : null,
      photosHaveDup: window.__photonmap.photos.some(function (p) { return !!p.dup_of; })
    });
  }, 200));
})()`);
check('没有副本时按钮隐藏', noDups.hidden === true, JSON.stringify(noDups));

/* 收尾 */
await send('Target.closeTarget', { targetId: target.targetId });
ws.close();

const failed = results.filter((r) => !r.ok);
console.log('\n' + (failed.length ? failed.length + ' 项未通过' : '全部通过')
  + '（共 ' + results.length + ' 项）');
process.exitCode = failed.length ? 1 : 0;
