/* 验证「地点回收站」在真实页面上的表现。
 *
 * 用户反馈（2026-12-08）：删个地点就弹一条 30 秒倒计时的「可撤销」提示，
 * 很烦；而且 30 秒后页面上再也找不到入口。现在改成常驻的回收站区 ——
 * 设置面板里能看见、能恢复，服务端保留 30 天。
 *
 * 单测（tests/js/geo_trash.test.mjs）验的是渲染函数，这里验真机：
 *   DOM id 对不对得上、CSS 有没有生效、按钮真的接上了 API、
 *   侧栏轮询能把服务端的变化刷到界面上。
 *
 * 注意：shell.js 整体包在 IIFE 里，geoAction / loadGeoFiles 都不在 window 上，
 * 所以这里**不用内部函数造数据**，而是自己 fetch API 改服务端状态，
 * 再等侧栏轮询（POLL_MS，默认 2 秒）把变化刷出来 —— 这样验的才是真实链路。
 *
 * 用法：node tools/e2e_geo_trash.mjs <base> <cdp>
 */

import { mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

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

async function evaluate(expression) {
  const out = await send('Runtime.evaluate', {
    expression, returnByValue: true, awaitPromise: true
  }, session);
  if (out.exceptionDetails) {
    throw new Error(JSON.stringify(out.exceptionDetails).slice(0, 500));
  }
  return out.result.value;
}

/* 页面里直接调 API 的小工具：session 从 #pm-config 读 */
const PAGE_API = `
  const PM_SESSION = JSON.parse(
    document.getElementById('pm-config').textContent
  ).session || '';
  const pmPost = (body) => fetch('/api/geofiles', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(Object.assign({ session: PM_SESSION }, body))
  }).then((r) => r.json());
  const pmList = () => fetch('/api/geofiles', { cache: 'no-store' }).then((r) => r.json());
`;

/* 造一个真的 KML：服务端要复制这个文件，路径必须真实存在 */
const dir = mkdtempSync(join(tmpdir(), 'pm_trash_'));
const kml = join(dir, '西湖.kml');
writeFileSync(kml, `<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2"><Document>
<Placemark><name>断桥</name><Point><coordinates>120.1477,30.2465,0</coordinates></Point></Placemark>
</Document></kml>
`, 'utf8');

try {
  /* 1) 回收站区在设置面板里，初始为空、收起 */
  const initial = await evaluate(`(() => {
    const head = document.getElementById('geo-trash-head');
    const list = document.getElementById('geo-trash-list');
    const count = document.getElementById('geo-trash-count');
    const purge = document.getElementById('geo-trash-purge-all');
    if (!head || !list || !count) return null;
    /* 设置面板默认收起，先把标题露出来量尺寸，再复原 */
    const panel = document.getElementById('settings');
    const wasHidden = panel ? panel.hidden : null;
    if (panel) panel.hidden = false;
    const r = head.getBoundingClientRect();
    const style = getComputedStyle(head);
    const info = {
      exists: true,
      width: r.width,
      height: r.height,
      display: style.display,
      cursor: style.cursor,
      inSettings: panel ? panel.contains(head) : false,
      listHidden: list.hidden,
      count: count.textContent.trim(),
      purgeHidden: purge ? purge.hidden : null,
      /* 撤销提示条必须彻底不存在，不是藏起来 */
      undoBar: !!document.getElementById('geo-undo')
    };
    if (panel) panel.hidden = wasHidden;
    return info;
  })()`);
  check('回收站区存在', !!initial);
  if (!initial) {
    throw new Error('页面里找不到 geo-trash-head，后续检查无法进行');
  }
  check('回收站区在设置面板里', initial.inSettings === true);
  check('回收站区有实际尺寸', initial.width > 0 && initial.height > 0,
    'w=' + initial.width + ' h=' + initial.height);
  check('回收站标题可点击（cursor: pointer）', initial.cursor === 'pointer',
    'got=' + initial.cursor);
  check('空回收站时列表收起', initial.listHidden === true);
  check('空回收站时计数为 0', initial.count === '0', 'got=' + initial.count);
  check('空回收站时「清空」按钮隐藏', initial.purgeHidden === true);
  check('页面上已经没有撤销提示条', initial.undoBar === false);

  /* 2) 导入一个 KML */
  const added = await evaluate(`(async () => {
    ${PAGE_API}
    const data = await pmPost({ action: 'add', paths: ${JSON.stringify([kml])}, folder: '测试' });
    return { added: data.added, entries: (data.entries || []).length };
  })()`);
  check('导入成功', added.added === 1, 'added=' + added.added + ' entries=' + added.entries);

  /* 3) 刷新页面，让侧栏把导入的文件列出来（geofiles 不参与 2 秒轮询，
        只在页面加载与 geoAction 之后拉取）。
        地点列表要等地图 iframe 解析完 KML 再回报，所以这里轮询等，不写死等待时长。 */
  await send('Page.reload', {}, session);
  let placeRows = 0;
  for (let i = 0; i < 20; i += 1) {
    await new Promise((r) => setTimeout(r, 800));
    const n = await evaluate(
      `document.querySelectorAll('#places-list .place-file-row').length`
    );
    placeRows = n || 0;
    if (placeRows > 0) break;
  }
  check('刷新侧栏后地图回报了导入的地点', placeRows > 0, 'rows=' + placeRows);

  const hasRemoveBtn = await evaluate(`(() => {
    /* 原生确认框在 headless 下会卡住，直接放行 —— 本用例要验的是删除后的回收站，
       不是确认框本身。shell.js 里是调用时才查 confirm，覆盖 window 上的一层即可。 */
    window.confirm = () => true;
    const rows = Array.from(document.querySelectorAll('#places-list .place-file-row'));
    const btn = rows
      .map((r) => Array.from(r.querySelectorAll('button'))
        .find((b) => b.textContent.trim() === '移除'))
      .find(Boolean);
    if (!btn) return { found: false, rows: rows.length };
    btn.click();
    return { found: true, rows: rows.length };
  })()`);
  check('每个文件行都挂着「移除」按钮',
    hasRemoveBtn.found === true, 'rows=' + hasRemoveBtn.rows);

  /* 点删除后 geoAction 内部会 loadGeoFiles → renderGeoTrash，稍等它跑完 */
  await new Promise((r) => setTimeout(r, 1500));

  const afterDelete = await evaluate(`(() => {
    const panel = document.getElementById('settings');
    const list = document.getElementById('geo-trash-list');
    const count = document.getElementById('geo-trash-count');
    const purge = document.getElementById('geo-trash-purge-all');
    const rows = Array.from(list.querySelectorAll('.trash-row'));
    const hint = list.querySelector('.trash-row .hint');
    const btn = list.querySelector('.trash-row button');
    const wasHidden = panel ? panel.hidden : null;
    if (panel) panel.hidden = false;
    const box = list.getBoundingClientRect();
    const btnBox = btn ? btn.getBoundingClientRect() : null;
    if (panel) panel.hidden = wasHidden;
    return {
      listHidden: list.hidden,
      count: count.textContent.trim(),
      purgeHidden: purge ? purge.hidden : null,
      rows: rows.map((r) => r.textContent.replace(/\\s+/g, ' ').trim()),
      hint: hint ? hint.textContent.trim() : '',
      listWidth: box.width,
      placeRows: document.querySelectorAll('#places-list .place-file-row').length,
      undoBar: !!document.getElementById('geo-undo'),
      btn: btn ? {
        text: btn.textContent.trim(),
        width: btnBox.width,
        height: btnBox.height
      } : null
    };
  })()`);
  check('点「移除」后地点列表空了', afterDelete.placeRows === 0,
    'rows=' + afterDelete.placeRows);
  check('删除后回收站区自动展开显示', afterDelete.listHidden === false);
  check('计数变成 1', afterDelete.count === '1', 'got=' + afterDelete.count);
  check('「清空」按钮出现', afterDelete.purgeHidden === false);
  check('列出了被删的文件名',
    afterDelete.rows.some((t) => t.includes('西湖.kml')),
    JSON.stringify(afterDelete.rows));
  check('显示剩余天数（30 天）',
    /30 天后过期/.test(afterDelete.hint), 'got=' + afterDelete.hint);
  check('恢复按钮渲染出来且有尺寸',
    !!afterDelete.btn && afterDelete.btn.width > 0,
    afterDelete.btn ? afterDelete.btn.text + ' ' + afterDelete.btn.width + 'x' + afterDelete.btn.height : 'null');
  check('删除时没弹撤销提示条', afterDelete.undoBar === false);

  /* 4) 点「恢复」：真点按钮 */
  const restored = await evaluate(`(async () => {
    ${PAGE_API}
    const btn = document.querySelector('#geo-trash-list .trash-row button');
    if (!btn) return { error: '找不到恢复按钮' };
    btn.click();
    await new Promise((r) => setTimeout(r, 1800));
    const list = await pmList();
    return {
      entries: (list.entries || []).length,
      trashItems: (list.trash_items || []).length,
      count: document.getElementById('geo-trash-count').textContent.trim(),
      listHidden: document.getElementById('geo-trash-list').hidden,
      undoBar: !!document.getElementById('geo-undo'),
      placeRows: document.querySelectorAll('#places-list .place-file-row').length
    };
  })()`);
  check('点恢复后服务端地点回来了', restored.entries === 1, 'entries=' + restored.entries);
  check('点恢复后回收站清空', restored.trashItems === 0, 'items=' + restored.trashItems);
  check('恢复后计数回到 0', restored.count === '0', 'got=' + restored.count);
  check('恢复后列表重新收起', restored.listHidden === true);
  check('恢复后侧栏又列出这个文件', restored.placeRows === 1, 'rows=' + restored.placeRows);
  check('恢复过程中也没冒撤销提示条', restored.undoBar === false);

  /* 收尾：把导入的地点在服务端清掉，别把状态留给下一个脚本 */
  await evaluate(`(async () => {
    ${PAGE_API}
    const list = await pmList();
    for (const entry of (list.entries || [])) {
      await pmPost({ action: 'remove', path: entry.path });
    }
    await pmPost({ action: 'purge-all' });
    return true;
  })()`);
} finally {
  try { rmSync(dir, { recursive: true, force: true }); } catch { /* 忽略 */ }
  await send('Target.closeTarget', { targetId: target.targetId });
  ws.close();
}

const failed = results.filter((r) => !r.ok);
console.log('\n' + (failed.length ? failed.length + ' 项未通过' : '全部通过')
  + '（共 ' + results.length + ' 项）');
process.exitCode = failed.length ? 1 : 0;
