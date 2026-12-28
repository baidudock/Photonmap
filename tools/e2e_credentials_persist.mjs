/* 端到端验证：地图密钥保存到服务端 launcher.json 后，清空 localStorage 再刷新仍在。
 *
 * 用户报障（2026-12-28）：「每次更新，能不能不要把百度AK和高德JS API和安全密码丢了？」
 * 根因是以前只写 localStorage（清缓存 / WebView2 profile 重建就丢）。
 *
 * 验证链：
 *   1. 在设置面板填入三个密钥，点「保存并应用」；
 *   2. 百度与高德官方 Tab 变为可用；
 *   3. 彻底清空 localStorage（模拟清缓存 / 换存储 profile）后刷新整个页面；
 *   4. 重新打开设置，三个输入框仍自动带出密钥，Tab 仍可用 —— 来自服务端而非浏览器缓存。
 *
 * 全程离线：不切换到外部 SDK 引擎页，只验壳页面的设置与 Tab 状态。
 * 测试服务的 LOCALAPPDATA 已由 run_e2e.mjs 指到独立临时目录，不会碰真实配置。
 */

const BASE = process.argv[2];
if (!BASE) {
  console.error('用法: node e2e_credentials_persist.mjs http://127.0.0.1:PORT [cdp地址]');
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
    ws.send(JSON.stringify({ id, method, params: params || {}, sessionId }));
    return new Promise((resolve, reject) => pending.set(id, { resolve, reject }));
  };
}

const results = [];
function check(name, ok, detail) {
  results.push({ name, ok: !!ok });
  console.log((ok ? '  ok   ' : '  FAIL ') + name + (detail !== undefined ? '  → ' + detail : ''));
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const version = await fetch(CDP + '/json/version').then((r) => r.json());
const ws = await connect(version.webSocketDebuggerUrl);
const send = makeSender(ws);

const created = await send('Target.createTarget', { url: 'about:blank' });
const attached = await send('Target.attachToTarget', { targetId: created.targetId, flatten: true });
const session = attached.sessionId;
await send('Page.enable', {}, session);
await send('Runtime.enable', {}, session);

async function evaluate(expression) {
  const out = await send('Runtime.evaluate', {
    expression, returnByValue: true, awaitPromise: true,
  }, session);
  if (out.exceptionDetails) {
    throw new Error(JSON.stringify(out.exceptionDetails).slice(0, 500));
  }
  return out.result.value;
}

async function waitForShell() {
  for (let i = 0; i < 80; i++) {
    try {
      const ok = await evaluate(`!!(window.__photonmap &&
        document.getElementById('key-baidu') &&
        document.querySelector('#tabs button.gear') &&
        document.querySelectorAll('#tabs button[data-engine]').length > 1)`);
      if (ok) return true;
    } catch { /* 导航途中 */ }
    await sleep(250);
  }
  return false;
}

const OPEN_SETTINGS = `(() => {
  if (document.getElementById('settings').hidden) {
    document.querySelector('#tabs button.gear').click();
  }
  return !document.getElementById('settings').hidden;
})()`;

try {
  await send('Page.navigate', { url: BASE }, session);
  check('壳页面加载完成', await waitForShell());

  const saved = {
    ak: 'e2e-baidu-ak-001',
    amap_js_key: 'e2e-amap-key-002',
    amap_js_code: 'e2e-amap-code-003',
  };

  check('设置面板可以打开', await evaluate(OPEN_SETTINGS));
  await evaluate(`(() => {
    document.getElementById('key-baidu').value = ${JSON.stringify(saved.ak)};
    document.getElementById('key-amap-js').value = ${JSON.stringify(saved.amap_js_key)};
    document.getElementById('key-amap-js-code').value = ${JSON.stringify(saved.amap_js_code)};
    document.getElementById('settings-save').click();
  })()`);

  let hint = '';
  for (let i = 0; i < 40; i++) {
    await sleep(150);
    hint = await evaluate(`document.getElementById('settings-hint').textContent || ''`);
    if (hint) break;
  }
  check('保存成功提示已落盘保留', hint.indexOf('重启后也会保留') >= 0, hint);

  const tabsNow = await evaluate(`(() => {
    const b = document.querySelector('#tabs button[data-engine="baidu"]');
    const a = document.querySelector('#tabs button[data-engine="amap-js"]');
    return { baidu: !!(b && !b.disabled), amapJs: !!(a && !a.disabled) };
  })()`);
  check('保存后百度与高德官方 Tab 立即可用', tabsNow.baidu && tabsNow.amapJs, JSON.stringify(tabsNow));

  // 模拟浏览器缓存 / localStorage 被清空，再整页刷新
  await evaluate('localStorage.clear()');
  check('localStorage 已清空', (await evaluate('localStorage.length')) === 0);
  await send('Page.reload', {}, session);
  await sleep(500);
  check('清空缓存后壳页面重新加载完成', await waitForShell());
  check('刷新后重新打开设置面板', await evaluate(OPEN_SETTINGS));

  const after = await evaluate(`(() => ({
    ak: document.getElementById('key-baidu').value,
    amapKey: document.getElementById('key-amap-js').value,
    amapCode: document.getElementById('key-amap-js-code').value,
    lsLen: localStorage.length,
    baiduTab: !document.querySelector('#tabs button[data-engine="baidu"]').disabled,
    amapTab: !document.querySelector('#tabs button[data-engine="amap-js"]').disabled,
  }))()`);
  check('localStorage 为空时三个输入框的值仍从服务端完全带出',
    after.ak === saved.ak && after.amapKey === saved.amap_js_key && after.amapCode === saved.amap_js_code,
    JSON.stringify(after));
  check('localStorage 为空时百度与高德官方 Tab 仍可用', after.baiduTab && after.amapTab);

  // 直接不带 query 请求 /map/baidu 的 HTML，服务端渲染也应带上保存的 AK
  const engineHasAk = await evaluate(`fetch('/map/baidu', { cache: 'no-store' })
    .then(r => r.text()).then(t => t.indexOf(${JSON.stringify(saved.ak)}) >= 0)`);
  check('服务端默认引擎参数已更新（不带 query 的 /map/baidu 也带 AK）', engineHasAk);
} finally {
  /* 本脚本与后续 e2e 共用同一个 serve_fixed 服务进程。测试填入的是假 AK，
     若不清理，服务端 engine_options / shell 会一直带着假 AK，导致后面的脚本
     （如 e2e_locate_search）拿假 AK 去拉真实百度 SDK、触发 AK 验证弹窗卡死页面。
     注意 SESSION 在 shell.js 闭包里，全局 evaluate 拿不到；会话号在 #pm-config
     的 JSON 里。清理后必须核验服务端真的清掉了，否则本测试直接判红。 */
  let cleaned = false;
  let cleanDetail = '';
  try {
    const sessionToken = await evaluate(
      `JSON.parse(document.getElementById('pm-config').textContent).session`
    );
    const res = await fetch(BASE.replace(/\/$/, '') + '/api/credentials', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        session: sessionToken,
        credentials: { ak: '', amap_js_key: '', amap_js_code: '' },
      }),
    });
    const engineStillHasFake = await fetch(BASE.replace(/\/$/, '') + '/map/baidu', { cache: 'no-store' })
      .then((r) => r.text())
      .then((t) => t.indexOf('e2e-baidu-ak-001') >= 0);
    cleaned = res.ok && !engineStillHasFake;
    if (!cleaned) cleanDetail = 'HTTP ' + res.status + ' engineStillHasFake=' + engineStillHasFake;
  } catch (err) {
    cleanDetail = String(err && err.message || err);
  }
  check('清理后共享服务端已无测试假密钥（不污染后续用例）', cleaned, cleanDetail);
  await send('Target.closeTarget', { targetId: created.targetId });
  ws.close();
}

const failed = results.filter((r) => !r.ok);
console.log('\n' + (failed.length ? failed.length + ' 项未通过' : '全部通过') + '（共 ' + results.length + ' 项）');
process.exitCode = failed.length ? 1 : 0;
