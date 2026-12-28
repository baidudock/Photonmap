/* 验证「定位浮层里的地址搜索」在真实页面上的表现。
 *
 * 单元测试用的是 DOM 桩件，真机上的行为还得实测一遍 ——
 * 尤其是 候选列表真的渲染出来、点候选真的落到正确坐标、
 * 列表点完会收起。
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
const seenDialogs = [];

ws.addEventListener('message', (ev) => {
  const msg = JSON.parse(ev.data);
  if (msg.id && pending.has(msg.id)) {
    const p = pending.get(msg.id);
    pending.delete(msg.id);
    if (msg.error) p.reject(new Error(JSON.stringify(msg.error)));
    else p.resolve(msg.result);
  }
  /* 外部 SDK（例如拿到无效百度 AK）可能弹 window.alert 模态框。
     headless Chrome 里一旦弹窗不点掉，渲染主线程会停在 Wait, UserRequest，
     后续所有 Runtime.evaluate 永久超时，连累整批跑 300 秒超时。
     这里立即点掉并记录下来，保证测试页永远不会被弹窗锁死。 */
  if (msg.method === 'Page.javascriptDialogOpening') {
    seenDialogs.push(String((msg.params && msg.params.message) || ''));
    const sid = msg.sessionId || session;
    ws.send(JSON.stringify({
      id: ++seq,
      method: 'Page.handleJavaScriptDialog',
      params: { accept: true },
      sessionId: sid,
    }));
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

/* 拦截 /api/geocode：用固定数据替掉真实网络请求。
 * 理由：地理编码源是公网服务（Nominatim 有每秒 1 次的限流政策，
 * Photon 偶尔超时），e2e 不该依赖它们当时通不通。
 * 这里验的是「UI 契约」——按钮有没有带对参数、候选有没有列出来、
 * 点候选有没有换算基准并落点。数据源本身的行为由 pytest 用桩件覆盖。 */
await send('Page.addScriptToEvaluateOnNewDocument', {
  source: `
    (() => {
      const original = window.fetch;
      window.__pmGeocodeCalls = [];
      window.fetch = function (input, init) {
        const url = typeof input === 'string' ? input : (input && input.url) || '';
        if (url.indexOf('/api/geocode?') >= 0) {
          window.__pmGeocodeCalls.push(url);
          const body = {
            ok: true,
            query: '断桥',
            engine: 'amap',
            source: 'photon',
            results: [
              { label: '断桥', detail: '北山街道, 杭州市', lat: 30.2609009, lon: 120.1470304, source: 'photon' },
              { label: '断桥残雪', detail: '白堤, 北山街道, 杭州市', lat: 30.261531, lon: 120.147367, source: 'photon' },
              { label: '断桥荷塘', detail: '北山街道, 杭州市', lat: 30.2614859, lon: 120.1468316, source: 'photon' },
              { label: '断桥', detail: '北山街道, 榆林市', lat: 38.4927477, lon: 110.0012326, source: 'photon' }
            ]
          };
          return Promise.resolve(new Response(JSON.stringify(body), {
            status: 200, headers: { 'Content-Type': 'application/json' }
          }));
        }
        return original.apply(this, arguments);
      };
    })();
  `
}, session);

await send('Page.navigate', { url: BASE + '/' }, session);
await new Promise((r) => setTimeout(r, 4000));

async function evaluate(expression) {
  let timer = null;
  try {
    const out = await Promise.race([
      send('Runtime.evaluate', {
        expression, returnByValue: true, awaitPromise: true
      }, session),
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error('evaluate 超时 30s：' + expression.slice(0, 80))), 30000);
      }),
    ]);
    if (out.exceptionDetails) {
      throw new Error(JSON.stringify(out.exceptionDetails).slice(0, 400));
    }
    return out.result.value;
  } finally {
    if (timer) clearTimeout(timer);
  }
}

/* 1) 浮层结构在页面上 */
const layout = await evaluate(`(() => {
  const box = document.getElementById('locate-hits');
  const input = document.getElementById('locate-search');
  return {
    hitsExists: !!box,
    hitsHidden: box ? box.hidden : null,
    inputExists: !!input,
    inputPlaceholder: input ? input.placeholder : ''
  };
})()`);
check('候选列表容器存在', layout.hitsExists);
check('初始状态是收起的', layout.hitsHidden === true);
check('搜索框存在', layout.inputExists);
check('搜索框有提示文字', (layout.inputPlaceholder || '').length > 0,
  JSON.stringify(layout.inputPlaceholder));

/* 2) 打开定位浮层：用 window.__photonmap 暴露的接口 */
const opened = await evaluate(`(() => {
  const api = window.__photonmap;
  if (!api) return { ok: false, reason: 'no __photonmap' };
  const photos = api.photos || [];
  if (!photos.length) return { ok: false, reason: 'no photos' };
  return { ok: true, key: photos[0].key };
})()`);
check('页面有照片可定位', opened.ok, opened.reason || '');

if (opened.ok) {
  await evaluate(`window.__photonmap.openLocate(${JSON.stringify(opened.key)})`);
  await new Promise((r) => setTimeout(r, 2500));

  const overlayState = await evaluate(`(() => {
    const overlay = document.getElementById('locate');
    const hits = document.getElementById('locate-hits');
    return {
      overlayVisible: overlay ? !overlay.hidden : false,
      hitsHidden: hits ? hits.hidden : null
    };
  })()`);
  check('定位浮层已打开', overlayState.overlayVisible);

  /* 3) 真的走搜索按钮：模拟用户在浮层里输入 + 点「搜索」 */
  const searched = await evaluate(`(() => {
    const input = document.getElementById('locate-search');
    const button = document.getElementById('locate-search-go');
    if (!input || !button) return { ok: false, reason: 'missing controls' };
    input.value = '断桥';
    button.click();
    return new Promise((resolve) => {
      let waited = 0;
      const poll = () => {
        const hits = document.getElementById('locate-hits');
        const rows = hits ? hits.querySelectorAll('.locate-hit') : [];
        if (!rows.length && waited < 50) { waited += 1; setTimeout(poll, 200); return; }
        const labels = Array.from(rows).map((r) => {
          const nm = r.querySelector('.nm');
          const hint = r.querySelector('.hint');
          return {
            label: nm ? nm.textContent.trim() : '',
            detail: hint ? hint.textContent.trim() : ''
          };
        });
        resolve({ ok: true, count: rows.length, labels, hitsHidden: hits.hidden });
      };
      poll();
    });
  })()`);

  check('搜索后有候选结果', searched.ok && searched.count > 0,
    searched.count + ' 条');
  if (searched.count) {
    /* 同名地点很多，期望第一条就是离得近的那个（这里用杭州当基准） */
    check('第一条候选是杭州的断桥',
      /杭州/.test(searched.labels[0].detail || ''),
      JSON.stringify(searched.labels[0]));
    check('候选列表显示出来了', searched.hitsHidden === false);
  }

  /* 3.5) 请求确实带了视野中心与引擎 —— 后端靠它排同名地点的优先级 */
  const request = await evaluate(`(() => {
    const calls = window.__pmGeocodeCalls || [];
    return calls.length ? calls[calls.length - 1] : '';
  })()`);
  check('搜索请求带上了引擎', /engine=amap/.test(request), request);
  check('搜索请求带上了视野中心（同名地点靠它排序）',
    /lat=[0-9.]+/.test(request) && /lon=[0-9.]+/.test(request), request);

  /* 4) 点第一条候选 → 坐标落到位、列表收起 */
  const picked = await evaluate(`(() => {
    const hits = document.getElementById('locate-hits');
    const rows = hits ? hits.querySelectorAll('.locate-hit') : [];
    if (!rows.length) return { ok: false, reason: 'no rows' };
    const coordBefore = (document.getElementById('locate-coord') || {}).textContent || '';
    rows[0].click();
    return new Promise((resolve) => setTimeout(() => {
      const coordAfter = (document.getElementById('locate-coord') || {}).textContent || '';
      resolve({
        ok: true,
        coordBefore,
        coordAfter,
        hitsHidden: hits.hidden
      });
    }, 600));
  })()`);
  check('点候选后坐标变了', picked.ok && picked.coordBefore !== picked.coordAfter,
    picked.coordBefore + ' → ' + picked.coordAfter);
  check('点完候选列表收起', picked.hitsHidden === true);
  /* 断桥真实位置约 30.26 / 120.14；GCJ-02 偏移后纬度约 30.27 */
  check('落点在断桥附近',
    /30\.2[5-8]/.test(picked.coordAfter || '') && /120\.1[3-6]/.test(picked.coordAfter || ''),
    picked.coordAfter || '');
}

await send('Target.closeTarget', { targetId: target.targetId });
ws.close();

const failed = results.filter((r) => !r.ok);
console.log('\n' + (results.length - failed.length) + '/' + results.length + ' 通过');
if (failed.length) {
  console.log('失败：');
  failed.forEach((f) => console.log('  - ' + f.name + (f.detail ? '  ' + f.detail : '')));
  process.exitCode = 1;
}
