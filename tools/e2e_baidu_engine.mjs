/* 端到端验证：百度地图引擎页（/map/baidu）在真实浏览器里不再报错、能初始化。
 *
 * 背景（7585d03 异步加载改造留下的 bug）：整段主逻辑被包进
 * _pmOnBaiduReady 却漏了末尾的 `};`，渲染出来的 JS 直接
 * `SyntaxError: Unexpected end of input`，脚本根本不执行、地图不初始化，
 * 表现出来是「百度 AK 错误，不知什么原因，之前是好的」—— AK 其实没问题。
 *
 * CI 连不上 api.map.baidu.com，测试服务也不配 AK —— loader 遇到空 ak 会
 * 直接 return（`if (!ak) return`），不发外网请求。所以这里不依赖 SDK 下载成功，
 * 验证的正是失效现场：**服务端渲染出来的页面，在真实 Chrome 里解析与执行**。
 *
 * 四层检查：
 *   1. 真实打开页面，收集 Runtime.exceptionThrown；
 *   2. 页面 DOM 与异步加载契约；
 *   3. 取回同一 URL 的源码，DOMParser 抽出内联脚本，new Function 逐块语法检查
 *      （百度漏 `};` 就靠这条抓），并钉住「只有一份主逻辑 / 正确闭合 /
 *      PARENT_ORIGIN 在顶层」；
 *   4. 用 mock globals 在页面里沙箱执行主脚本并调用就绪回调，断言不抛错。
 */

const BASE = process.argv[2];
if (!BASE) {
  console.error('用法: node e2e_baidu_engine.mjs http://127.0.0.1:PORT [cdp地址]');
  process.exit(2);
}
const CDP = process.argv[3] || 'http://127.0.0.1:9333';
const ROUTE = '/map/baidu';

function connect(wsUrl) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(wsUrl);
    ws.addEventListener('open', () => resolve(ws));
    ws.addEventListener('error', () => reject(new Error('websocket 连接失败')));
  });
}

let seq = 0;
function makeSender(ws, onEvent) {
  const pending = new Map();
  ws.addEventListener('message', (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.id && pending.has(msg.id)) {
      const { resolve, reject } = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error) reject(new Error(JSON.stringify(msg.error)));
      else resolve(msg.result);
    } else if (msg.method && onEvent) {
      onEvent(msg);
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
const exceptions = [];
const send = makeSender(ws, (msg) => {
  if (msg.method === 'Runtime.exceptionThrown') {
    const d = msg.params.exceptionDetails;
    exceptions.push((d.exception && d.exception.description) || d.text || 'unknown');
  }
});

const created = await send('Target.createTarget', { url: 'about:blank' });
const attached = await send('Target.attachToTarget', {
  targetId: created.targetId, flatten: true
});
const session = attached.sessionId;

await send('Page.enable', {}, session);
await send('Runtime.enable', {}, session);
await send('Page.navigate', { url: BASE + ROUTE }, session);
/* loader 无 key 时立即 return，不用等 15s 超时；留点时间让脚本与资源都执行完 */
await sleep(2500);

async function evaluate(expression) {
  const res = await send('Runtime.evaluate', {
    expression, awaitPromise: true, returnByValue: true
  }, session);
  if (res.exceptionDetails) {
    throw new Error('页面里抛异常: ' +
      JSON.stringify(res.exceptionDetails.exception || res.exceptionDetails));
  }
  return res.result.value;
}

/* 1) 真实页面的 DOM 与异步加载契约 */
const dom = await evaluate(`(() => {
  const scripts = Array.from(document.querySelectorAll('script[src]')).map(s => s.src);
  const warn = document.getElementById('warn');
  return {
    hasLoading: !!document.getElementById('pm-loading'),
    loadingText: (document.getElementById('pm-loading') || {}).textContent || '',
    hasMap: !!document.getElementById('map'),
    warnText: warn ? warn.textContent : '',
    externalSdk: scripts.filter(s => s.indexOf('api.map.baidu.com') >= 0),
    localScripts: scripts.filter(s => s.indexOf('/files/') >= 0)
  };
})()`);
check('页面有 #pm-loading 加载占位层', dom.hasLoading, dom.loadingText.trim());
check('页面有 #map 容器', dom.hasMap);
check('没有同步的外网 SDK <script src>', dom.externalSdk.length === 0,
  JSON.stringify(dom.externalSdk));
check('本地公共脚本已引用（photo_map.js / geo_import.js）',
  dom.localScripts.some(s => s.indexOf('photo_map.js') >= 0) &&
  dom.localScripts.some(s => s.indexOf('geo_import.js') >= 0),
  JSON.stringify(dom.localScripts));
check('没配 AK 时给出可操作的提示', dom.warnText.indexOf('百度地图 AK') >= 0,
  dom.warnText);

/* 2~4) 取回服务端渲染的同一份页面，在浏览器里做语法 / 结构 / 沙箱执行检查 */
const report = await evaluate(`(async () => {
  const html = await fetch('${ROUTE}', { cache: 'no-store' }).then(r => r.text());
  const doc = new DOMParser().parseFromString(html, 'text/html');
  const blocks = Array.from(doc.querySelectorAll('script'))
    .filter(s => !s.src && s.textContent.trim())
    .map(s => s.textContent);

  const syntaxErrors = [];
  blocks.forEach((code, i) => {
    try { new Function(code); }
    catch (e) { syntaxErrors.push(i + ': ' + e.message); }
  });

  const main = blocks.find(c => c.indexOf('window._pmOnBaiduReady = function') >= 0) || '';
  const count = (re) => (main.match(re) || []).length;
  const structure = {
    blocks: blocks.length,
    readyCount: count(/window\\._pmOnBaiduReady = function/g),
    closed: main.trim().endsWith('};'),
    adapterCount: count(/const adapter = \\{/g),
    clusterCount: count(/new PhotoMap\\.ClusterView\\(/g),
    heatmapCount: count(/PhotoMap\\.createHeatmap\\(/g),
    originBeforeReady: main.indexOf('const PARENT_ORIGIN =') >= 0 &&
      main.indexOf('const PARENT_ORIGIN =') < main.indexOf('window._pmOnBaiduReady = function'),
    activePhotosDefined: main.indexOf('let activePhotos = PHOTOS.slice();') >= 0,
    activePhotosUsed: main.indexOf('new PhotoMap.ClusterView(activePhotos, adapter') >= 0,
    hasAsyncContract: html.indexOf('callback=initBaidu') >= 0 &&
      html.indexOf('window.initBaidu = function') >= 0,
    hasPoll: main.indexOf('async function poll()') >= 0,
    hasDrag: main.indexOf('function onPhotoDragged(') >= 0
  };

  /* 万能桩：吸收任意属性 / 调用 / new，让模板脚本只暴露自身的作用域错误 */
  function mk(name) {
    return new Proxy(function () {}, {
      get(t, p) {
        if (p === 'then') return undefined;
        if (p === Symbol.toPrimitive) return () => 0;
        return mk(name + '.' + String(p));
      },
      apply() { return mk(name + '()'); },
      construct() { return mk('new ' + name); }
    });
  }
  function el() {
    return {
      style: {}, classList: { add() {}, remove() {}, toggle() {} },
      addEventListener() {}, appendChild() {}, insertBefore() {}, removeChild() {},
      querySelector() { return el(); }, querySelectorAll() { return []; },
      getBoundingClientRect() { return { left: 0, top: 0, width: 800, height: 600 }; },
      setAttribute() {}, getAttribute() { return null; }, remove() {}, focus() {},
      textContent: '', innerHTML: '', hidden: false, value: '', scrollTop: 0
    };
  }
  const document = {
    getElementById() { return el(); }, createElement() { return el(); },
    querySelector() { return el(); }, querySelectorAll() { return []; },
    head: el(), body: el(), documentElement: el(), addEventListener() {},
    location: { protocol: 'http:', origin: location.origin }
  };
  const mockWindow = new Proxy({
    location: { protocol: 'http:', origin: location.origin },
    parent: null
  }, {
    get(t, p) { return (p in t) ? t[p] : mk('window.' + String(p)); },
    set(t, p, v) { t[p] = v; return true; }
  });

  let topError = null;
  let readyType = 'undefined';
  let readyError = null;
  try {
    const fn = new Function(
      'window', 'document', 'AMap', 'BMap', 'PhotoMap', 'fetch',
      'setTimeout', 'clearTimeout', 'setInterval', 'navigator',
      'localStorage', 'CSS', 'alert', 'encodeURIComponent', 'decodeURIComponent',
      main
    );
    fn(mockWindow, document, mk('AMap'), mk('BMap'), mk('PhotoMap'),
      () => Promise.resolve({ json: () => Promise.resolve({}) }),
      () => 0, () => {}, () => 0, { clipboard: null },
      { getItem() { return null; }, setItem() {} }, { escape: x => x }, () => {},
      encodeURIComponent, decodeURIComponent);
    readyType = typeof mockWindow._pmOnBaiduReady;
    if (readyType === 'function') {
      try { mockWindow._pmOnBaiduReady(); }
      catch (e) { readyError = e.message; }
    }
  } catch (e) {
    topError = e.message;
  }
  return { syntaxErrors, structure, topError, readyType, readyError };
})()`);

check('内联脚本逐块语法正确', report.syntaxErrors.length === 0,
  JSON.stringify(report.syntaxErrors));
check('页面带百度异步加载契约', report.structure.hasAsyncContract);
check('主脚本里就绪回调只有一份', report.structure.readyCount === 1,
  '计数=' + report.structure.readyCount);
check('主脚本以 }; 正确闭合', report.structure.closed);
check('顶层只有一份 adapter / 聚类 / 热力图（没有残留的旧主逻辑）',
  report.structure.adapterCount === 1 && report.structure.clusterCount === 1 &&
  report.structure.heatmapCount === 1,
  JSON.stringify(report.structure));
check('PARENT_ORIGIN 定义在顶层（postToParent 才能取到）',
  report.structure.originBeforeReady);
check('百度过滤视图 activePhotos 有定义且被聚类使用',
  report.structure.activePhotosDefined && report.structure.activePhotosUsed);
check('完整版逻辑仍在：poll 与拖动改位置没被删掉',
  report.structure.hasPoll && report.structure.hasDrag);
check('主脚本顶层执行不抛错', report.topError === null, report.topError || '');
check('就绪回调是函数且能调用成功',
  report.readyType === 'function' && report.readyError === null,
  'type=' + report.readyType + ' error=' + (report.readyError || ''));

/* 5) 真实页面不能有任何未捕获异常 —— 修复前这里必现 Unexpected end of input */
check('真实页面没有未捕获异常', exceptions.length === 0,
  JSON.stringify(exceptions));

await send('Target.closeTarget', { targetId: created.targetId });
ws.close();

const failed = results.filter((r) => !r.ok);
console.log('\n' + (failed.length ? failed.length + ' 项未通过' : '全部通过') +
  '（共 ' + results.length + ' 项）');
process.exitCode = failed.length ? 1 : 0;
