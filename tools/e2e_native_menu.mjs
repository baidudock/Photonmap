/* 验证桌面原生菜单桥接与侧栏精简：
 * 浏览器模式入口完整；原生菜单模式隐藏已迁移项，菜单动作能把对应面板打开。
 * 用 headless Chrome + CDP 直连，与 e2e_stats_panel.mjs 同一套方式。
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

async function evaluate(expression) {
  const out = await send('Runtime.evaluate', {
    expression, returnByValue: true, awaitPromise: true
  }, session);
  if (out.exceptionDetails) {
    throw new Error(JSON.stringify(out.exceptionDetails).slice(0, 400));
  }
  return out.result.value;
}

const visible = (id) => `(() => {
  const el = document.getElementById(${JSON.stringify(id)});
  if (!el) return false;
  const r = el.getBoundingClientRect();
  return getComputedStyle(el).display !== 'none' && r.width > 0 && r.height > 0;
})()`;

/* 1) 浏览器模式：没有原生菜单，侧栏入口全部可见 */
const browserMode = await evaluate(`(() => ({
  nativeMode: document.body.classList.contains('native-menu-mode'),
  hasBridge: typeof window.photonmapMenu === 'function',
  search: ${visible('geo-search-bar')},
  stats: ${visible('stats-block')},
  dock: ${visible('side-dock')},
  pendingMigrated: document.getElementById('pending-head').hasAttribute('data-native-migrated'),
  list: ${visible('list')}
}))()`);
check('浏览器模式默认不进入原生菜单模式', browserMode.nativeMode === false);
check('桥接函数已挂载', browserMode.hasBridge === true);
check('浏览器模式保留找地点/统计/靠边按钮',
  browserMode.search && browserMode.stats && browserMode.dock);
check('浏览器模式保留核心照片列表', !browserMode.pendingMigrated && browserMode.list);

/* 2) 进入原生菜单模式：迁出项隐藏，核心项保留 */
await evaluate(`document.body.classList.add('native-menu-mode')`);
const nativeMode = await evaluate(`(() => ({
  search: ${visible('geo-search-bar')},
  stats: ${visible('stats-block')},
  dock: ${visible('side-dock')},
  tabs: ${visible('tabs')},
  count: ${visible('count')},
  photoSearch: ${visible('photo-search')},
  placesMigrated: document.getElementById('places-head').hasAttribute('data-native-migrated'),
  pendingMigrated: document.getElementById('pending-head').hasAttribute('data-native-migrated'),
  located: ${visible('located-head')},
  list: ${visible('list')}
}))()`);
check('原生菜单模式隐藏已迁移的找地点/统计/靠边按钮',
  !nativeMode.search && !nativeMode.stats && !nativeMode.dock);
check('原生菜单模式保留引擎切换/计数/筛选',
  nativeMode.tabs && nativeMode.count && nativeMode.photoSearch);
check('原生菜单模式保留地点/待确认/照片与时间轴',
  !nativeMode.placesMigrated && !nativeMode.pendingMigrated
  && nativeMode.located && nativeMode.list);

/* 3) 菜单动作：统计 → 显示并展开 */
await evaluate(`window.photonmapMenu('stats')`);
const stats = await evaluate(`(() => ({
  visible: ${visible('stats-block')},
  open: document.getElementById('stats-block').open
}))()`);
check('菜单「统计」显示并展开统计面板', stats.visible && stats.open === true);

/* 4) 菜单动作：找地点 → 显示搜索框并聚焦 */
await evaluate(`window.photonmapMenu('search')`);
const search = await evaluate(`(() => ({
  visible: ${visible('geo-search-bar')},
  focused: document.activeElement === document.getElementById('geo-search')
}))()`);
check('菜单「找地点」显示搜索框并聚焦', search.visible && search.focused);

/* 5) 菜单动作：排除子文件夹 → 打开设置与排除浏览框 */
await evaluate(`window.photonmapMenu('excludes')`);
const excludes = await evaluate(`(() => ({
  settings: ${visible('settings')},
  folderBlockOpen: document.getElementById('folder-block').open,
  browseVisible: ${visible('browse')},
  pickText: document.getElementById('browse-pick').textContent.trim()
}))()`);
check('菜单「排除子文件夹」打开设置并展开照片文件夹',
  excludes.settings && excludes.folderBlockOpen);
check('菜单「排除子文件夹」直达排除浏览框',
  excludes.browseVisible && excludes.pickText === '排除此文件夹',
  excludes.pickText);

/* 6) 菜单动作：收起设置面板 */
await evaluate(`document.getElementById('browse-cancel').click(); window.photonmapMenu('settings-close')`);
check('菜单「收起设置面板」生效', await evaluate(`document.getElementById('settings').hidden`) === true);

/* 收尾 */
await send('Target.closeTarget', { targetId: target.targetId });
ws.close();

const failed = results.filter((r) => !r.ok);
console.log('\n' + (failed.length ? failed.length + ' 项未通过' : '全部通过')
  + '（共 ' + results.length + ' 项）');
process.exitCode = failed.length ? 1 : 0;
