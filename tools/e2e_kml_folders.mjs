/* 端到端验证：KML 导入后的「按内部 Folder 分组 + 名称标签 + 隐藏地图项 + 自动定位视野」。
 *
 * 对照用户提供的参考效果（按创作时期分文件夹、图上显示画作名称、可勾选隐藏地图项），
 * 用真实浏览器（headless Chrome + CDP）与临时服务端验证：
 *   1. 导入后地图视野移到 KML 范围（不再只看到原照片区域的几个点）；
 *   2. 名称标签**默认不画**（导入的 KML 里名字多半是文件名，全铺开没法看），
 *      用工具列的「名称」开关才画出来；
 *   3. 侧栏按「目录 → 文件 → KML 内部 <Folder> → 地点」建树，
 *      目录行、文件行、Folder 行、单点都有显隐复选框；
 *   4. 取消勾选整组后，对应地图上的名称标签消失，其余组还在；
 *   5. 取消勾选**整个目录**（含子目录）后，该目录下的点全部消失；
 *   6. 侧栏的「名称」开关与地图工具列同步；
 *   7. 收尾清理服务端注册表（硬断言），不留假数据给其它 e2e 用例。
 */

const BASE = process.argv[2];
if (!BASE) {
  console.error('用法: node e2e_kml_folders.mjs http://127.0.0.1:PORT [cdp地址]');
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

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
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
await send('Page.addScriptToEvaluateOnNewDocument', {
  source: `
    window.__alerts = [];
    window.alert = function (text) { window.__alerts.push(String(text)); };
  `
}, session);
await send('Page.navigate', { url: BASE + '/' }, session);
await sleep(4000);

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

/* 精简版梵高名画 KML：5 个时期文件夹、9 个 Placemark，覆盖嵌套 Folder 与多色样式 */
const KML = `<?xml version="1.0" encoding="utf-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2"><Document>
  <name>梵高名画创作地（测试夹具）</name>
  <Style id="period_1"><IconStyle><color>ff2b579a</color></IconStyle></Style>
  <Style id="period_2"><IconStyle><color>ff00cc00</color></IconStyle></Style>
  <Folder><name>1. 荷兰早期</name>
    <Placemark><name>Old Tower at Nuenen /《纽南的老教堂塔》</name>
      <styleUrl>#period_1</styleUrl><Point><coordinates>5.5467,51.4664,0</coordinates></Point></Placemark>
    <Placemark><name>Water Mill at Gennep /《根讷普水车磨坊》</name>
      <styleUrl>#period_1</styleUrl><Point><coordinates>5.4750,51.4167,0</coordinates></Point></Placemark>
    <Folder><name>海牙时期</name>
      <Placemark><name>View of Paris from Vinck /《从文克看巴黎》</name>
        <styleUrl>#period_1</styleUrl><Point><coordinates>4.3000,52.0800,0</coordinates></Point></Placemark>
    </Folder>
  </Folder>
  <Folder><name>2. 安特卫普与巴黎时期</name>
    <Placemark><name>Le Moulin de la Galette /《煎饼磨坊》</name>
      <styleUrl>#period_2</styleUrl><Point><coordinates>2.3372,48.8843,0</coordinates></Point></Placemark>
    <Placemark><name>Terrace of a Café on Montmartre /《蒙马特咖啡馆露台》</name>
      <styleUrl>#period_2</styleUrl><Point><coordinates>2.3390,48.8840,0</coordinates></Point></Placemark>
    <Placemark><name>Boulevard de Clichy /《克利希大道》</name>
      <styleUrl>#period_2</styleUrl><Point><coordinates>2.3370,48.8835,0</coordinates></Point></Placemark>
  </Folder>
  <Folder><name>3. 阿尔勒时期</name>
    <Placemark><name>Wheatfield with Crows /《麦田群鸦》(1890)</name>
      <styleUrl>#period_2</styleUrl><Point><coordinates>4.7500,43.6700,0</coordinates></Point></Placemark>
    <Placemark><name>Bedroom in Arles /《阿尔勒的卧室》</name>
      <styleUrl>#period_2</styleUrl><Point><coordinates>4.7490,43.6710,0</coordinates></Point></Placemark>
    <Placemark><name>Café Terrace at Night /《夜间露天咖啡座》</name>
      <styleUrl>#period_2</styleUrl><Point><coordinates>4.7470,43.6720,0</coordinates></Point></Placemark>
  </Folder>
</Document></kml>`;

/* 导入时的目录层级：浏览器只有选了文件夹才会给 webkitRelativePath，
   克隆出来的文件要自己补上，否则侧栏只剩一个平铺的文件。 */
const REL = '旅行/2024/梵高名画创作地.kml';
const DIR_NAMES = ['旅行', '2024'];
const KML_FOLDERS = ['1. 荷兰早期', '海牙时期', '2. 安特卫普与巴黎时期', '3. 阿尔勒时期'];

let sessionToken = '';
try {
  sessionToken = await evaluate(`(() => {
    const el = document.getElementById('pm-config');
    return el ? (JSON.parse(el.textContent || '{}').session || '') : '';
  })()`);
  /* 开场清场：不让前面用例残留的 KML 混进计数与视野 */
  const reg0 = await fetch(BASE + '/api/geofiles').then((r) => r.json());
  for (const entry of (reg0.entries || [])) {
    await fetch(BASE + '/api/geofiles', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session: sessionToken, action: 'remove', path: entry.path })
    });
  }
  const clean0 = await fetch(BASE + '/api/geofiles').then((r) => r.json());
  check('开场清场：服务端没有残留地理文件', (clean0.entries || []).length === 0,
    '残留=' + (clean0.entries || []).length);

  /* 1) 模拟在地图页选文件导入（带目录层级） */
  const picked = await evaluate(`(() => {
    const frame = document.getElementById('mapframe');
    const win = frame.contentWindow;
    const doc = frame.contentDocument;
    /* 目录入口的输入框：带 webkitdirectory 的那个 */
    const input = doc.querySelector('input[webkitdirectory]');
    if (!input) return { ok: false, why: '没有目录模式的文件输入框' };
    const kml = ${JSON.stringify(KML)};
    const file = new win.File([kml], '梵高名画创作地.kml',
      { type: 'application/vnd.google-earth.kml+xml' });
    Object.defineProperty(file, 'webkitRelativePath', { value: ${JSON.stringify(REL)} });
    const dt = new win.DataTransfer();
    dt.items.add(file);
    input.files = dt.files;
    input.dispatchEvent(new win.Event('change', { bubbles: true }));
    return { ok: true };
  })()`);
  check('地图页接受了 KML 文件', picked.ok, JSON.stringify(picked));

  /* 目录模式先弹文件清单：确认后才入库（用户要能看清文件夹里有哪些文件） */
  const panel = await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const wrap = doc.querySelector('.pm-geo-pick');
    if (!wrap) return { ok: false, why: '没有文件清单面板' };
    const btn = doc.querySelector('.pm-geo-pick-ok');
    if (!btn) return { ok: false, why: '清单面板里没有「导入所选」' };
    btn.click();
    return { ok: true };
  })()`);
  check('目录导入先弹清单面板并确认后才入库', panel.ok, JSON.stringify(panel));
  await sleep(3000);

  /* 2) 名称标签默认不画：导入的 KML 里名字多半是文件名，全铺开没法看 */
  const before = await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    return {
      labels: doc.querySelectorAll('.pm-geo-label').length,
      pins: doc.querySelectorAll('.pm-geo-pin').length,
      dots: doc.querySelectorAll('.pm-geo-dot').length
    };
  })()`);
  check('导入后默认不画名称标签（只留圆点）',
    before.labels === 0 && before.pins === 0 && before.dots === 9,
    JSON.stringify(before));

  /* 3) 点工具列的「名称」开关 → 9 个名称标签与彩色图钉出现 */
  const toggled = await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const btn = doc.querySelector('.pm-map-tools .pm-tool-labels');
    if (!btn) return { ok: false, why: '工具列里没有「名称」开关' };
    btn.click();
    return { ok: true, title: btn.title };
  })()`);
  check('工具列里有「名称」开关并已点下', toggled.ok, JSON.stringify(toggled));
  await sleep(1200);
  const labels = await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const nodes = Array.from(doc.querySelectorAll('.pm-geo-label'));
    const pins = Array.from(doc.querySelectorAll('.pm-geo-pin'));
    return {
      labels: nodes.length,
      pins: pins.length,
      texts: nodes.map((n) => n.textContent),
      colors: Array.from(new Set(pins.map((p) => p.style.background)))
    };
  })()`);
  check('打开开关后 9 个 Placemark 全画出了名称标签', labels.labels === 9,
    '标签数=' + labels.labels + ' ' + JSON.stringify(labels.texts.slice(0, 3)));
  check('图钉按 KML IconStyle 分色渲染', labels.pins === 9 && labels.colors.length >= 2,
    '图钉数=' + labels.pins + ' 颜色=' + JSON.stringify(labels.colors));
  check('名称含画作名与中文译名',
    labels.texts.some((t) => t.includes('Wheatfield with Crows') && t.includes('麦田群鸦')),
    JSON.stringify(labels.texts.find((t) => t.includes('Wheatfield')) || ''));

  /* 4) 导入后视野自动移到 KML 范围：Leaflet 只给视野内的 marker 建 DOM，
     9 个欧洲点全部渲染且落在地图容器矩形内，即证明视野已适配到这份 KML */
  const view = await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const canvas = doc.getElementById('map');
    const box = canvas.getBoundingClientRect();
    const marks = Array.from(doc.querySelectorAll('.pm-geo-label')).map((n) => {
      const r = n.getBoundingClientRect();
      /* 标签向右延伸最多 220px，贴右边缘时文字会被容器裁掉一截；
         判「点位锚点在视野内」才准确反映视野适配。 */
      return { x: r.left, y: r.top, inside: r.left >= box.left - 2 && r.left <= box.right + 2 &&
               r.top >= box.top - 2 && r.top <= box.bottom + 2 };
    });
    const xs = marks.map((m) => m.x), ys = marks.map((m) => m.y);
    return {
      total: marks.length,
      inside: marks.filter((m) => m.inside).length,
      spanX: Math.round(Math.max(...xs) - Math.min(...xs)),
      spanY: Math.round(Math.max(...ys) - Math.min(...ys)),
      box: [Math.round(box.left), Math.round(box.top), Math.round(box.width), Math.round(box.height)],
      center: (() => { try { const c = doc.defaultView.eval('map.getCenter()'); return [c.lat, c.lng]; } catch (e) { return String(e); } })()
    };
  })()`);
  check('导入后视野移到 KML 所在区域，9 个欧洲点位全在视野内',
    view.total === 9 && view.inside === 9 && view.spanX > 40 && view.spanY > 30 &&
    Array.isArray(view.center) && view.center[0] > 40 && view.center[0] < 54 &&
    view.center[1] > 2 && view.center[1] < 8,
    JSON.stringify(view));

  /* 5) 侧栏树：目录 → 文件 → KML 内部 Folder → 地点，每一级都有显隐复选框 */
  const tree = await evaluate(`(() => {
    const places = document.getElementById('places-list');
    const folders = Array.from(places.querySelectorAll('.place-toggle-name'))
      .map((n) => n.textContent);
    const checks = places.querySelectorAll('.geo-item-check input').length;
    const itemNames = Array.from(places.querySelectorAll('.geo-item-name'))
      .map((n) => n.textContent);
    const fileRows = places.querySelectorAll('.place-file-row').length;
    return { folders, checks, itemNames, fileRows };
  })()`);
  check('侧栏按「目录 → 文件 → KML 内部 Folder」建树',
    DIR_NAMES.concat(KML_FOLDERS).every((f) => tree.folders.includes(f)),
    JSON.stringify(tree.folders));
  check('侧栏列出全部 9 个地点名并配显隐复选框',
    tree.itemNames.length === 9 &&
    tree.checks === 9 + tree.folders.length + tree.fileRows,
    '地点=' + tree.itemNames.length + ' 复选框=' + tree.checks +
    ' 目录行=' + tree.folders.length + ' 文件行=' + tree.fileRows);

  /* 6) 取消勾选「3. 阿尔勒时期」整组 → 该组 3 个标签消失，其余 6 个仍在 */
  const hidden = await evaluate(`(() => {
    const places = document.getElementById('places-list');
    let target = null;
    places.querySelectorAll('.place-folder-row').forEach((row) => {
      const name = row.querySelector('.place-toggle-name');
      if (name && name.textContent === '3. 阿尔勒时期') {
        target = row.querySelector('.geo-item-check input');
      }
    });
    if (!target) return { ok: false, why: '没找到分组复选框' };
    target.checked = false;
    target.dispatchEvent(new Event('change', { bubbles: true }));
    return { ok: true };
  })()`);
  check('找到「3. 阿尔勒时期」的分组显隐开关', hidden.ok, JSON.stringify(hidden));
  await sleep(1200);
  const afterHide = await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    const texts = Array.from(doc.querySelectorAll('.pm-geo-label')).map((n) => n.textContent);
    return { count: texts.length, arles: texts.filter((t) => t.includes('阿尔勒') || t.includes('Café Terrace')).length };
  })()`);
  check('隐藏整组后该组标签消失、其余组保留',
    afterHide.count === 6 && afterHide.arles === 0,
    JSON.stringify(afterHide));

  /* 7) 整个目录隐藏：取消勾选目录行「旅行」→ 该目录下 9 个点全部消失 */
  const dirOff = await evaluate(`(() => {
    const places = document.getElementById('places-list');
    let target = null;
    places.querySelectorAll('.place-folder-row').forEach((row) => {
      const name = row.querySelector('.place-toggle-name');
      if (name && name.textContent === '旅行') {
        target = row.querySelector('.geo-item-check input');
      }
    });
    if (!target) return { ok: false, why: '没找到目录行的复选框' };
    target.checked = false;
    target.dispatchEvent(new Event('change', { bubbles: true }));
    return { ok: true };
  })()`);
  check('目录行上有整组显隐开关（「旅行」）', dirOff.ok, JSON.stringify(dirOff));
  await sleep(1200);
  const afterDir = await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    return {
      labels: doc.querySelectorAll('.pm-geo-label').length,
      dots: doc.querySelectorAll('.pm-geo-dot').length
    };
  })()`);
  check('隐藏整个目录后该目录下的点全部消失',
    afterDir.labels === 0 && afterDir.dots === 0,
    JSON.stringify(afterDir));

  /* 8) 重新勾选目录 → 点全部回来 */
  const dirOn = await evaluate(`(() => {
    const places = document.getElementById('places-list');
    let target = null;
    places.querySelectorAll('.place-folder-row').forEach((row) => {
      const name = row.querySelector('.place-toggle-name');
      if (name && name.textContent === '旅行') {
        target = row.querySelector('.geo-item-check input');
      }
    });
    if (!target) return { ok: false, why: '没找到目录行的复选框' };
    target.checked = true;
    target.dispatchEvent(new Event('change', { bubbles: true }));
    return { ok: true };
  })()`);
  check('重新勾选目录行', dirOn.ok, JSON.stringify(dirOn));
  await sleep(1200);
  const afterDirOn = await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    return {
      labels: doc.querySelectorAll('.pm-geo-label').length,
      dots: doc.querySelectorAll('.pm-geo-dot').length
    };
  })()`);
  check('重新显示后 9 个点全部回来',
    afterDirOn.labels === 9 && afterDirOn.dots === 0,
    JSON.stringify(afterDirOn));

  /* 9) 侧栏的「名称」开关：点一下地图上的名字全部收起 */
  const sideToggle = await evaluate(`(() => {
    const btn = document.getElementById('geo-labels-toggle');
    if (!btn) return { ok: false, why: '侧栏没有「名称」开关' };
    const before = btn.textContent;
    btn.click();
    return { ok: true, before: before, after: btn.textContent };
  })()`);
  check('侧栏有「名称」开关且可点', sideToggle.ok, JSON.stringify(sideToggle));
  await sleep(1200);
  const afterSide = await evaluate(`(() => {
    const doc = document.getElementById('mapframe').contentDocument;
    return {
      labels: doc.querySelectorAll('.pm-geo-label').length,
      dots: doc.querySelectorAll('.pm-geo-dot').length,
      btn: (document.getElementById('geo-labels-toggle') || {}).textContent
    };
  })()`);
  check('侧栏关掉名称后地图上的名字全部收起',
    afterSide.labels === 0 && afterSide.dots === 9,
    JSON.stringify(afterSide));
} finally {
  /* 清理注册表：硬断言，避免假数据污染其它 e2e 用例 */
  if (sessionToken) {
    const reg = await fetch(BASE + '/api/geofiles').then((r) => r.json());
    for (const entry of (reg.entries || [])) {
      await fetch(BASE + '/api/geofiles', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session: sessionToken, action: 'remove', path: entry.path })
      });
    }
    const after = await fetch(BASE + '/api/geofiles').then((r) => r.json());
    check('测试结束已清空服务端地理文件注册表', (after.entries || []).length === 0,
      '残留=' + (after.entries || []).length);
  }
  await send('Target.closeTarget', { targetId: created.targetId });
  ws.close();
}

const failed = results.filter((r) => !r.ok);
console.log('\n' + (failed.length ? failed.length + ' 项未通过' : '全部通过') +
  '（共 ' + results.length + ' 项）');
process.exitCode = failed.length ? 1 : 0;
