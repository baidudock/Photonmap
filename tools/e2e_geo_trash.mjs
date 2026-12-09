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

/* 轮询等待条件成立。全程不刷新页面（Page.reload 会触发 pagehide →
   sendBeacon('/api/bye')，把服务端那边的会话状态搅乱），
   靠侧栏自己的 2 秒轮询把界面刷到目标状态 ——
   这也正好是真实用户的使用路径。
 *
   **表达式抛异常不算失败**：轮询等待的中间态经常是「元素还没渲染出来」，
   比如 Page.reload 之后 document.getElementById(...) 返回 null，
   读 .textContent 就抛 TypeError。那是「条件还没成立」，
   不是「条件永远不成立」—— 应该继续等，不是直接崩掉。
   （2026-12-09 在 CI 上因此挂过：reload 后立刻查元素，
   页面还没渲染完，evaluate 抛异常，waitUntil 没接住，整个脚本崩了。）
 */
async function waitUntil(expression, label, timeoutMs = 20000) {
  const deadline = Date.now() + timeoutMs;
  let last;
  let lastError = null;
  while (Date.now() < deadline) {
    try {
      last = await evaluate(expression);
    } catch (err) {
      /* 中间态异常（如元素还没渲染）—— 当作条件未成立，继续等 */
      lastError = err;
      last = undefined;
    }
    if (last) return last;
    await new Promise((r) => setTimeout(r, 400));
  }
  const detail = lastError
    ? '最后一次抛异常：' + String(lastError.message || lastError).slice(0, 200)
    : '最后一次=' + JSON.stringify(last);
  throw new Error('等待超时：' + label + '（' + detail + '）');
}

/* 页面里直接调 API 的小工具：session 从 #pm-config 读 */
const PAGE_API = `
  const PM_SESSION = JSON.parse(
    document.getElementById('pm-config').textContent
  ).session || '';
  /* 显式检查状态码与响应体：服务端出错时返回的是 HTML 错误页，
     直接 res.json() 只会得到「Unexpected token '<'」，看不出真实原因。 */
  const pmRead = async (res, label) => {
    const text = await res.text();
    if (!res.ok) {
      throw new Error(label + ' → HTTP ' + res.status + '：' + text.slice(0, 160));
    }
    try {
      return JSON.parse(text);
    } catch (err) {
      throw new Error(label + ' 返回的不是 JSON：' + text.slice(0, 160));
    }
  };
  const pmPost = (body) => fetch('/api/geofiles', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(Object.assign({ session: PM_SESSION }, body))
  }).then((r) => pmRead(r, 'POST ' + (body && body.action)));
  const pmList = () => fetch('/api/geofiles', { cache: 'no-store' })
    .then((r) => pmRead(r, 'GET /api/geofiles'));
`;

/* 造一个真的 KML：服务端要复制这个文件，路径必须真实存在 */const dir = mkdtempSync(join(tmpdir(), 'pm_trash_'));
const makeKml = (name, lon, lat) => {
  const file = join(dir, `${name}.kml`);
  writeFileSync(file, `<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2"><Document>
<Placemark><name>${name}</name><Point><coordinates>${lon},${lat},0</coordinates></Point></Placemark>
</Document></kml>
`, 'utf8');
  return file;
};
const kml = makeKml('西湖', 120.1477, 30.2465);
const kml2 = makeKml('灵隐寺', 120.1021, 30.2408);

try {
  /* 0) 清场。所有 e2e 脚本共用同一个测试服务（同一个 workdir），前面的
        脚本可能留下地理文件与回收站条目 —— 不清掉的话「空回收站」这类
        断言会误报，而且本脚本自己也会把状态留给后面的脚本。 */
  const cleaned = await evaluate(`(async () => {
    ${PAGE_API}
    const list = await pmList();
    for (const entry of (list.entries || [])) {
      await pmPost({ action: 'remove', path: entry.path });
    }
    await pmPost({ action: 'purge-all' });
    const after = await pmList();
    return {
      entries: (after.entries || []).length,
      items: (after.trash_items || []).length
    };
  })()`);
  check('开场清场：服务端没有残留的地点与回收站条目',
    cleaned.entries === 0 && cleaned.items === 0,
    'entries=' + cleaned.entries + ' items=' + cleaned.items);

  /* 清场后刷新一次页面：服务端已经是空的，刷新后侧栏与回收站都从零开始。
     不刷新的话，上一个脚本留下的地点行还挂在界面上 —— 等轮询去清它
     不可靠（iframe 收到空列表后不一定回报，侧栏就一直显示旧行）。 */
  await send('Page.reload', {}, session);
  await waitUntil(
    `document.getElementById('geo-trash-count').textContent.trim() === '0'`
    + ` && document.querySelectorAll('#places-list .place-file-row').length === 0`,
    '刷新后界面回到干净状态',
    30000
  );
  /* 刷新后 confirm 的覆盖会丢，重新设一次（后面要点删除/彻底删除） */
  await evaluate('window.confirm = () => true');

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
        地点列表要等地图 iframe 解析完 KML 再回报，所以这里轮询等，不写死等待时长。

        轮询次数给到 60 次（≈48 秒）：这条链是
        页面重载 → iframe 起来 → 解析 KML → postMessage 回来 → 渲染地点行，
        五步串行，CI runner 上机器忙的时候 16 秒不够用。
        2026-12-08 就因为这个超时把 CI 弄红过（本地连跑三次挂了两次），
        而且挂的是「刷新侧栏后地图回报了导入的地点 rows=0」——
        后面十几项全跟着塌，因为地点都没列出来。
        多等一会儿不花钱，少一次假失败省事。 */
  await send('Page.reload', {}, session);
  let placeRows = 0;
  for (let i = 0; i < 60; i += 1) {
    await new Promise((r) => setTimeout(r, 800));
    const n = await evaluate(
      `document.querySelectorAll('#places-list .place-file-row').length`
    );
    placeRows = n || 0;
    if (placeRows > 0) break;
  }
  if (placeRows === 0) {
    /* 诊断：地点行没出来，到底是 iframe 没加载、还是 iframe 没回报？
       这两者的区别在 CI 上很关键 —— 本地一直过，CI 一直不过，
       光看「rows=0」猜不出来是哪一环断的。 */
    const diag = await evaluate(`(() => {
      const f = document.getElementById('map-frame') || document.querySelector('iframe');
      let inner = null;
      try {
        inner = f && f.contentWindow ? {
          href: f.contentWindow.location.href,
          ready: f.contentWindow.document.readyState,
          geoApi: typeof f.contentWindow.GeoImport
        } : null;
      } catch (err) {
        inner = { error: String(err) };
      }
      return {
        frameExists: !!f,
        frameSrc: f ? f.getAttribute('src') : null,
        frameLoaded: f ? f.contentDocument && f.contentDocument.readyState : null,
        inner: inner,
        shellState: document.readyState,
        geoPlaces: typeof window.GEO_PLACES !== 'undefined'
          ? (window.GEO_PLACES || []).length : 'undefined',
        geoFolders: typeof window.GEO_FOLDERS !== 'undefined'
          ? (window.GEO_FOLDERS || []).length : 'undefined',
        fingerprint: typeof window.GEO_FINGERPRINT !== 'undefined'
          ? window.GEO_FINGERPRINT : 'undefined',
        entries: typeof window.GEO_ENTRIES !== 'undefined'
          ? (window.GEO_ENTRIES || []).length : 'undefined'
      };
    })()`);
    console.log('  [诊断] 地点行没出来 ' + JSON.stringify(diag));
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

  /* 点删除后 geoAction 内部会 loadGeoFiles → renderGeoTrash，稍等它跑完。
     这里轮询等，不写死时长 —— 删除是「点击 → HTTP → 重新拉注册表 → 重画」，
     一圈异步下来 1.5 秒不一定够（CI runner 忙的时候更不够）。
     2026-12-08 就是这里超时，导致后面十几项一起塌。 */
  let afterDelete = null;
  for (let i = 0; i < 30; i += 1) {
    await new Promise((r) => setTimeout(r, 400));
    const snap = await evaluate(`(() => {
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
    /* 回收站已经有条目、计数也对上了，且**地点列表已经空了**，才算这一圈跑完。
       两个条件缺一不可：回收站更新与地点列表移除是两条独立的渲染路径，
       只等其中一个会出现「回收站说删了、地点列表还留着」的中间态 ——
       后面「点恢复」就会读到多余的条目（entries=2），再连锁塌好几项。 */
    if (snap && snap.rows.length > 0 && snap.count === '1' && snap.placeRows === 0) {
      afterDelete = snap;
      break;
    }
    afterDelete = snap;
  }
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
    /* 恢复也是「点击 → HTTP → 重新拉注册表 → 重画」，轮询等它落定。
       固定等 1.8 秒在 CI runner 上不够 —— 2026-12-08 本地连跑三次，
       有一次就是这里读到旧值 entries=2，后面几项跟着挂。
       同样要等**地点列表重新列出来**：服务端 entries 回来了不等于
       侧栏已经画上（渲染是另一条异步路径）。 */
    for (let i = 0; i < 30; i += 1) {
      await new Promise((r) => setTimeout(r, 400));
      const list = await pmList();
      const rows = document.querySelectorAll('#places-list .place-file-row').length;
      if ((list.entries || []).length === 1 && (list.trash_items || []).length === 0
          && rows === 1) break;
    }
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

  /* 5) 轮询同步：绕过 geoAction 直接改服务端，界面应当自己跟上。
        这是本轮补的缺口 —— 以前 geofiles 只在页面加载与 geoAction 之后拉，
        回收站里的条目过期、或别的标签页删了东西，本页面看不到。 */
  await evaluate(`(async () => {
    ${PAGE_API}
    const list = await pmList();
    const path = (list.entries || [])[0].path;
    await pmPost({ action: 'remove', path: path });
    return true;
  })()`);
  /* 轮询间隔 2 秒。但**不能只等固定时长**：浏览器对同一域最多 6 个并发
     连接，侧栏正在批量取缩略图时 /api/geofiles 会排在后面，
     4.5 秒经常不够（本地单跑能过、全量连跑就挂）。所以等条件成立。 */
  const diag = await evaluate(`(async () => {
    window.__pmCalls = { geo: 0, delta: 0 };
    const orig = window.fetch;
    window.fetch = function (u, o) {
      const s = String(u);
      if (s.indexOf('/api/geofiles') >= 0) window.__pmCalls.geo += 1;
      if (s.indexOf('/api/photos/delta') >= 0) window.__pmCalls.delta += 1;
      return orig.call(this, u, o);
    };
    await new Promise((r) => setTimeout(r, 6000));
    return {
      calls: window.__pmCalls,
      count: document.getElementById('geo-trash-count').textContent.trim()
    };
  })()`);
  console.log('  [诊断] 6 秒内请求数 ' + JSON.stringify(diag));

  const polled = await waitUntil(`(() => {
    const list = document.getElementById('geo-trash-list');
    const count = document.getElementById('geo-trash-count').textContent.trim();
    if (count !== '1' || list.hidden) return null;
    return {
      count: count,
      listHidden: list.hidden,
      rows: Array.from(list.querySelectorAll('.trash-row'))
        .map((r) => r.textContent.replace(/\\s+/g, ' ').trim())
    };
  })()`, '轮询把外部删除同步到回收站');
  check('外部改动经轮询自动同步到回收站区',
    polled.count === '1' && polled.rows.some((t) => t.includes('西湖.kml')),
    'count=' + polled.count + ' rows=' + JSON.stringify(polled.rows));
  check('轮询同步后列表是展开的', polled.listHidden === false);

  /* 6) 单条彻底删除：一次删整个文件夹会形成一个含多个文件的批次，
        用户只想扔掉其中一个，不该为了它把整批都清了。 */
  const twoInBatch = await evaluate(`(async () => {
    ${PAGE_API}
    /* 先把上一段留下的清理干净，再造一个「一批两个文件」的场景 */
    await pmPost({ action: 'purge-all' });
    await pmPost({
      action: 'add',
      paths: ${JSON.stringify([kml, kml2])},
      folder: '批量'
    });
    const data = await pmPost({ action: 'remove-folder', folder: '批量' });
    return {
      entries: (data.entries || []).length,
      items: (data.trash_items || []).length,
      tokens: Array.from(new Set((data.trash_items || []).map((i) => i.token)))
    };
  })()`);
  check('删整个文件夹形成一个含 2 条明细的批次',
    twoInBatch.items === 2 && twoInBatch.tokens.length === 1,
    'items=' + twoInBatch.items + ' batches=' + twoInBatch.tokens.length);

  const beforePurge = await waitUntil(`(() => {
    const rows = Array.from(
      document.querySelectorAll('#geo-trash-list .trash-row')
    );
    const count = document.getElementById('geo-trash-count').textContent.trim();
    const purgeBtns = Array.from(
      document.querySelectorAll('#geo-trash-list .trash-row button.danger')
    ).length;
    if (count !== '2' || purgeBtns !== 2) return null;
    return {
      count: count,
      rows: rows.map((r) => r.textContent.replace(/\\s+/g, ' ').trim()),
      purgeBtns: purgeBtns
    };
  })()`, '界面列出同批次的两条文件');
  check('界面列出了同一批次的两条文件、各有彻底删除',
    beforePurge.count === '2' && beforePurge.purgeBtns === 2,
    'count=' + beforePurge.count + ' purgeBtns=' + beforePurge.purgeBtns);

  const afterPurge = await evaluate(`(async () => {
    ${PAGE_API}
    window.confirm = () => true;
    const btns = Array.from(
      document.querySelectorAll('#geo-trash-list .trash-row button.danger')
    );
    /* 点最后一条（「灵隐寺」那行）的彻底删除 */
    const target = btns[btns.length - 1];
    if (!target) return { error: '找不到彻底删除按钮' };
    target.click();
    /* 服务端落定 + 界面重画，等条件成立 */
    for (let i = 0; i < 30; i += 1) {
      await new Promise((r) => setTimeout(r, 400));
      const snap = await pmList();
      const count = document.getElementById('geo-trash-count').textContent.trim();
      if ((snap.trash_items || []).length === 1 && count === '1') break;
    }
    const list = await pmList();
    return {
      items: (list.trash_items || []).length,
      rels: (list.trash_items || []).map((i) => i.rel),
      count: document.getElementById('geo-trash-count').textContent.trim()
    };
  })()`);
  check('点「彻底删除」只删掉那一条',
    afterPurge.items === 1, 'items=' + afterPurge.items + ' rels=' + JSON.stringify(afterPurge.rels));
  check('同批次的另一个文件还在',
    String(JSON.stringify(afterPurge.rels || [])).includes('西湖.kml'),
    JSON.stringify(afterPurge.rels));
  check('界面计数跟着变成 1', afterPurge.count === '1', 'got=' + afterPurge.count);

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
