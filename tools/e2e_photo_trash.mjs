/* 端到端验证：删除照片要「即时响应、后台搬运」。
 *
 * 用户反馈（2026-12-09）：删除照片时反应太慢。
 * 根因：接口要等两件事做完才返回 —— trash.move() 复制文件（几十 MB 要几百毫秒）
 * + library.refresh() 重扫整个目录（几千张好几秒）。
 *
 * 现在改成：索引里定点摘掉（毫秒级）→ 立刻返回 → 文件在后台搬。
 * 这个脚本验的是真机上的表现：
 *   1. 点「移到回收站」后，照片**立刻**从列表消失（不等接口返回）；
 *   2. 接口响应在 1 秒内；
 *   3. 后台搬完之后，文件真的进了回收站；
 *   4. 回收站列表能列出这张照片，还原能放回去。
 *
 * 用法：node tools/e2e_photo_trash.mjs <base> <cdp>
 */

const BASE = process.argv[2];
if (!BASE) {
  console.error('用法: node e2e_photo_trash.mjs http://127.0.0.1:PORT/ [cdp地址]');
  process.exit(2);
}
const ROOT_URL = BASE.endsWith('/') ? BASE : BASE + '/';
const CDP = process.argv[3] || 'http://127.0.0.1:9338';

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
await new Promise((r) => setTimeout(r, 4500));

async function evaluate(expression) {
  const out = await send('Runtime.evaluate', {
    expression, returnByValue: true, awaitPromise: true
  }, session);
  if (out.exceptionDetails) {
    throw new Error(JSON.stringify(out.exceptionDetails).slice(0, 600));
  }
  return out.result.value;
}

/* 轮询等待条件成立。
 *
 * **表达式抛异常不算失败**：轮询的中间态经常是「元素还没渲染出来」，
 * 比如 document.getElementById(...) 返回 null，读 .textContent 就抛
 * TypeError。那是「条件还没成立」，不是「条件永远不成立」——
 * 应该继续等，不是直接崩掉整个脚本。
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
    await new Promise((r) => setTimeout(r, 300));
  }
  const detail = lastError
    ? '最后一次抛异常：' + String(lastError.message || lastError).slice(0, 200)
    : '最后一次=' + JSON.stringify(last);
  throw new Error('等待超时：' + label + '（' + detail + '）');
}

/* 页面里直接调 API 的小工具 */
const PAGE_API = `
  const PM_SESSION = JSON.parse(
    document.getElementById('pm-config').textContent
  ).session || '';
  const pmRead = async (res, label) => {
    const text = await res.text();
    if (!res.ok) {
      throw new Error(label + ' → HTTP ' + res.status + '：' + text.slice(0, 160));
    }
    try { return JSON.parse(text); } catch (err) {
      throw new Error(label + ' 返回的不是 JSON：' + text.slice(0, 160));
    }
  };
  const pmTrashList = () => fetch('/api/trash', { cache: 'no-store' })
    .then((r) => pmRead(r, 'GET /api/trash'));
  const pmOpenTokens = (keys) => fetch('/api/locate/open', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ members: keys, session: PM_SESSION })
  }).then((r) => pmRead(r, 'POST /api/locate/open'));
`;

try {
  /* 0) 开场清场：回收站里不能有上一轮留下的东西 */
  const cleaned = await evaluate(`(async () => {
    ${PAGE_API}
    const list = await pmTrashList();
    for (const item of (list.items || [])) {
      await fetch('/api/trash/purge', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session: PM_SESSION, id: item.id })
      });
    }
    const after = await pmTrashList();
    return { items: (after.items || []).length };
  })()`);
  check('开场清场：回收站是空的', cleaned.items === 0, 'items=' + cleaned.items);

  /* 1) 页面拿到了照片 */
  const ready = await waitUntil(`(() => {
    const pm = window.__photonmap;
    if (!pm) return null;
    const total = pm.photos.length + pm.pending.length;
    return total > 0 ? { total: total, located: pm.photos.length } : null;
  })()`, '页面拉到照片', 20000);
  check('页面已拉到照片', ready.total > 0, '共 ' + ready.total + ' 张');

  /* 2) 走真实界面：选中一张 → 移到回收站。
        这一步量的是「点了之后多久从列表里消失」——
        乐观更新的话应该是一瞬间（< 200ms），不等接口。 */
  const instant = await evaluate(`(async () => {
    const pm = window.__photonmap;
    const before = pm.photos.length + pm.pending.length;
    const target = pm.photos[0] || pm.pending[0];
    if (!target) return { error: '没有照片可删' };
    /* 走真实的确认浮层（右键照片会弹的那个） */
    pm.openTrashConfirm([target.key]);
    const confirm = document.getElementById('trash-confirm');
    if (!confirm || confirm.hidden) return { error: '确认浮层没打开' };
    const okBtn = document.getElementById('trash-confirm-ok');
    const t0 = performance.now();
    okBtn.click();
    /* 等照片从列表里消失 —— 乐观更新的话应该几乎立刻 */
    const deadline = performance.now() + 3000;
    while (performance.now() < deadline) {
      const after = pm.photos.length + pm.pending.length;
      if (after < before) {
        return {
          before: before,
          after: after,
          ms: Math.round(performance.now() - t0)
        };
      }
      await new Promise((r) => setTimeout(r, 10));
    }
    return { error: '3 秒内照片没从列表消失', before: before };
  })()`);
  check('点删除后照片立刻从列表消失', !instant.error && instant.ms < 500,
    instant.error ? instant.error : ('耗时 ' + instant.ms + ' ms，' +
      instant.before + ' → ' + instant.after + ' 张'));

  /* 3) 接口本身要快：单独调一次，量响应时间 */
  const timing = await evaluate(`(async () => {
    ${PAGE_API}
    const pm = window.__photonmap;
    /* 取**最后**一张：第一步删的是第一张（乐观更新后 pm.photos[0] 已经变了，
       但服务端可能还没同步完 —— 取最后一张能确保两张不是同一张）。 */
    const pool = pm.photos.length ? pm.photos : pm.pending;
    const key = pool[pool.length - 1].key;
    const tok = await pmOpenTokens([key]);
    const token = (tok.tokens || {})[key];
    const t0 = performance.now();
    const res = await fetch('/api/photos/trash', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        session: PM_SESSION,
        items: [{ key: key, token: token }]
      })
    });
    const data = await pmRead(res, 'POST /api/photos/trash');
    return {
      ms: Math.round(performance.now() - t0),
      moved: (data.moved || []).length,
      errors: (data.errors || []).length,
      key: key
    };
  })()`);
  check('删除接口 1 秒内返回', timing.ms < 1000, '耗时 ' + timing.ms + ' ms');
  check('接口报告搬走 1 张', timing.moved === 1 && timing.errors === 0,
    'moved=' + timing.moved + ' errors=' + timing.errors);

  /* 4) 后台搬完之后，回收站里确实有它。
        注意是**两张**：第一步（界面路径）删了一张，第二步（API）又删了一张。
        后台搬运要一点时间，两张不一定同时到位，所以等条件成立。 */
  const inTrash = await waitUntil(`(async () => {
    ${PAGE_API}
    const list = await pmTrashList();
    const items = list.items || [];
    return items.length >= 2 ? { count: items.length, names: items.map(i => i.name) } : null;
  })()`, '后台搬运完成，回收站里有两条', 20000);
  check('后台搬运完成后回收站里有条目', inTrash.count >= 2,
    inTrash.count + ' 条：' + JSON.stringify(inTrash.names));

  /* 5) 侧栏回收站区能列出来（界面路径，不只是 API）。
        注意两点：
        a) 回收站区默认收起，收起时根本不渲染行（renderTrash 里
           `if (list.hidden) return;`）—— 所以要先展开；
        b) 展开是异步渲染（`await renderTrash()`），要点完等一会儿。 */
  const expanded = await evaluate(`(async () => {
    const head = document.getElementById('trash-head');
    const list = document.getElementById('trash-list');
    if (!head || !list) return null;
    if (list.hidden) head.click();
    return { hidden: list.hidden };
  })()`);
  check('回收站区可以展开', expanded && expanded.hidden === false,
    JSON.stringify(expanded));

  const uiTrash = await waitUntil(`(() => {
    const count = document.getElementById('trash-count');
    const list = document.getElementById('trash-list');
    if (!count || !list) return null;
    const rows = Array.from(list.querySelectorAll('.trash-row'));
    if (rows.length < 2) return null;
    return {
      count: count.textContent.trim(),
      rows: rows.map((r) => r.textContent.replace(/\\s+/g, ' ').trim())
    };
  })()`, '侧栏回收站区列出了照片', 20000);
  check('侧栏回收站区列出这两条', uiTrash.count === '2' && uiTrash.rows.length === 2,
    'count=' + uiTrash.count + ' ' + JSON.stringify(uiTrash.rows));

  /* 6) 还原：能放回原处。两张都还原（前面删了两张） */
  const restored = await evaluate(`(async () => {
    ${PAGE_API}
    const list = await pmTrashList();
    const items = list.items || [];
    for (const item of items) {
      await fetch('/api/trash/restore', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session: PM_SESSION, id: item.id })
      });
    }
    await new Promise((r) => setTimeout(r, 400));
    const after = await pmTrashList();
    const pm = window.__photonmap;
    return {
      restored: items.length,
      left: (after.items || []).length
    };
  })()`);
  check('还原成功，回收站清空', restored.left === 0,
    '还原 ' + restored.restored + ' 张，left=' + restored.left);

  /* 还原后照片要回到列表。这里直接调 API（没走界面上的「还原」按钮），
     所以客户端不知道要刷新 —— 得靠侧栏的 2 秒轮询把服务端的增量拉回来。
     这正是「别的标签页删了东西，本页面也会跟上」那条链路。 */
  const backInList = await waitUntil(`(() => {
    const pm = window.__photonmap;
    const total = pm.photos.length + pm.pending.length;
    return total === ${ready.total} ? total : null;
  })()`, '轮询把还原的照片同步回列表', 20000);
  check('还原后照片回到列表', backInList === ready.total,
    backInList + ' 张 / 原 ' + ready.total + ' 张');
} finally {
  /* 收尾：把回收站里的照片**还原回原处**，别删掉 ——
     后面还有脚本要用同一批测试照片（e2e_stats_panel 要按海拔算统计），
     这里删掉一张，那个脚本算出来的平均海拔就不对了。
     同一个服务进程跑所有脚本，数据是共享的。 */
  try {
    const restored = await evaluate(`(async () => {
      ${PAGE_API}
      const list = await pmTrashList();
      for (const item of (list.items || [])) {
        await fetch('/api/trash/restore', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ session: PM_SESSION, id: item.id })
        });
      }
      await new Promise((r) => setTimeout(r, 300));
      const after = await pmTrashList();
      return { left: (after.items || []).length };
    })()`);
    if (restored && restored.left === 0) {
      console.log('  ok   收尾：回收站里的照片已全部还原');
    }
  } catch { /* 页面可能已经关了 */ }
  await send('Target.closeTarget', { targetId: created.targetId });
  ws.close();
}

const failed = results.filter((r) => !r.ok);
console.log('\n结果：' + (results.length - failed.length) + '/' + results.length + ' 项通过');
if (failed.length) {
  console.log('失败项：');
  failed.forEach((r) => console.log('  - ' + r.name + '  ' + r.detail));
  process.exit(1);
}
console.log('全部通过');
process.exit(0);
