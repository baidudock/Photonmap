/* 壳页面的脚本：从 shell.html 里搬出来的（2026-12-04）。
 *
 * 以前这三千多行内联在 HTML 里，改代码要在模板里翻、也没法单测。
 * 现在独立成文件，服务端把配置放在 <script type="application/json"> 里，
 * 这里读回来。
 *
 * 配置不放在 data-* 属性上：HTML 属性会把 JSON 里的引号转义成 &quot;，
 * 值会被截断，JSON.parse 直接报错。
 */
(function () {
  'use strict';

  const CONFIG = JSON.parse(document.getElementById('pm-config').textContent);
  const ENGINES = CONFIG.engines || [];
  const TILES = CONFIG.tiles || [];
  const AMAP_TILES = CONFIG.amapTiles || [];
  const POLL_MS = Number(CONFIG.pollMs || 2000);
  const SESSION = CONFIG.session || '';
  /* AI 识别要不要用（没装 anthropic 或没凭据时是 false）。
     用 let 而不是 const：服务端在后台算这个（import anthropic 要好几秒），
     页面打开时可能还不知道 —— 算完了再改。 */
  let AI_AVAILABLE = !!CONFIG.aiAvailable;
  const SERVER_KEYS = CONFIG.keys || {};

/* AI 识别要不要用（没装 anthropic 或没凭据时是 false） */
/* 服务端启动时配置的密钥（页面只在本机访问，暴露在这里是可以的） */

let PHOTOS = [];

/* 照片与视频分开数：视频在库里是独立的一类（kind === 'video'），
   混在一起数的话用户问「一共几张照片（视频）」时看不到答案。
   单位也跟着变 —— 照片用「张」，视频用「个」。

   **顶层定义**：侧栏顶部、文件夹分组、分组统计都要用同一套措辞，
   不然用户在不同地方看到不同的数，对不上。 */
function splitCount(list) {
  let photos = 0;
  let videos = 0;
  (list || []).forEach(function (item) {
    if (item && item.kind === 'video') videos += 1;
    else photos += 1;
  });
  return { photos: photos, videos: videos };
}

/* 把一组媒体说成「8 张照片、2 个视频」。 */
function describeMedia(list) {
  const c = splitCount(list);
  const parts = [];
  if (c.photos) parts.push(c.photos + ' 张照片');
  if (c.videos) parts.push(c.videos + ' 个视频');
  return parts.length ? parts.join('、') : '0 张';
}

/* 按后端给的 photo_count / video_count 说（分组统计用，它没有原始数组）。 */
function describeCounts(photoCount, videoCount) {
  const parts = [];
  if (photoCount) parts.push(photoCount + ' 张照片');
  if (videoCount) parts.push(videoCount + ' 个视频');
  return parts.length ? parts.join('、') : '0 张';
}
let PENDING = [];
let GROUPS = [];
/* 定位后是否直接改写照片 EXIF（设置里的开关，存 localStorage） */
let writeExif = false;
try { writeExif = localStorage.getItem('photonmap.writeExif') === '1'; } catch (e) {}
/* 服务端返回的坐标基准：照片与候选位置都在这个基准上 */
let PHOTO_SYSTEM = 'wgs84';
let version = -1;
/* 已经收到的行的内容摘要 {key: 摘要}：增量拉取时发给服务端，
   服务端只回「变了的」和「没了的」。null 表示还没拿到过，走全量。 */
let knownDigests = null;
/* 上次响应里的数据代号：内容没变时用它短路，不必再传整个摘要字典。
   null 表示还没拿到过（首次加载走全量）。 */
let knownToken = null;
/* 默认打开高德（混合底图）；高德不可用时退回第一个可用引擎 */
const PREFERRED_ENGINE = 'amap';
let currentEngine = (function () {
  const usable = ENGINES.filter(function (e) { return e.available; });
  const preferred = usable.filter(function (e) { return e.id === PREFERRED_ENGINE; })[0];
  return (preferred || usable[0] || ENGINES[0] || { id: 'leaflet' }).id;
})();
let locateTarget = null;
let locateMap = null;
let locateInitial = null;
let locateToken = '';
let locatePoll = null;
/* 浮层的用途：single 改单张照片；same / shift 改一整簇 */
let locateMode = 'single';
let locateGroup = null;
/* 多选移动：要写入的照片 key 与各自的一次性令牌 */
let locateMembers = [];
let locateTokens = {};
let locateIsLocated = false;
/* AI 识别用哪张照片：单张时是它自己，整簇时是簇里的代表图 */
let locateAiKey = '';

/* ---------------------------------------------------------------- 密钥 */

/* 用户在页面上临时填的密钥，存在浏览器本地。
   凭据名就是引擎声明的 option 名（ak / amap_js_key / amap_js_code）。
   百度历史上是存在 photonmap.key.baidu 下的，option 名却叫 ak ——
   别名表保证改名不会让用户存的 AK 失效。 */
const CREDENTIAL_ALIASES = { ak: 'baidu' };
function credentialName(name) {
  return CREDENTIAL_ALIASES[name] || name;
}
function storedKey(name) {
  try {
    const key = String(credentialName(name)).replace(/_/g, '-');
    return localStorage.getItem('photonmap.key.' + key) || '';
  }
  catch (e) { return ''; }
}
function storeKey(name, value) {
  try {
    const key = String(credentialName(name)).replace(/_/g, '-');
    localStorage.setItem('photonmap.key.' + key, value || '');
  } catch (e) {}
}
function credential(name) {
  return storedKey(name) || (SERVER_KEYS[credentialName(name)] || '');
}

/* ---------------------------------------------------------------- 引擎 Tab */

const tabs = document.getElementById('tabs');
const frame = document.getElementById('mapframe');

function engineSrc(id) {
  const params = new URLSearchParams();
  /* 密钥按引擎声明的凭据名逐个带上（百度是 ak，高德官方是 key + 安全密钥） */
  const spec = ENGINES.find(function (e) { return e.id === id; });
  const names = (spec && spec.option) ? [].concat(spec.option) : [];
  names.forEach(function (name) {
    const value = credential(name);
    if (value) params.set(name, value);
  });
  const query = params.toString();
  return '/map/' + id + (query ? '?' + query : '');
}

function buildTabs() {
  tabs.innerHTML = '';
  ENGINES.forEach(function (engine) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = engine.label;
    button.dataset.engine = engine.id;
    button.addEventListener('click', function () { switchEngine(engine.id); });
    tabs.appendChild(button);
  });
  const gear = document.createElement('button');
  gear.type = 'button';
  gear.className = 'gear';
  gear.textContent = '⚙';
  gear.title = '设置';
  gear.addEventListener('click', toggleSettings);
  tabs.appendChild(gear);
  refreshTabs();
}

function refreshTabs() {
  Array.prototype.forEach.call(tabs.querySelectorAll('button[data-engine]'), function (button) {
    const engine = ENGINES.find(function (e) { return e.id === button.dataset.engine; });
    /* 引擎声明了必需的凭据，就看那些凭据有没有填 */
    const required = (engine && engine.required) ? engine.required : [];
    const hasKey = engine.available || required.every(function (name) { return credential(name); });
    button.disabled = !hasKey;
    button.title = hasKey ? '' : (engine.label + '：缺少密钥，点右上角「设置」填写');
    button.classList.toggle('active', button.dataset.engine === currentEngine);
  });
}

function switchEngine(id) {
  /* 点的是当前已经在看的引擎 Tab：不重设 frame.src。
     以前每次点击都会重设 src，把已经加载好的地图 iframe 整个销毁重开
     （重新拉几 MB 照片 HTML + 百度 SDK + 瓦片 + 图标），白白多等好几秒。 */
  if (id === currentEngine && frame.src) {
    refreshTabs();
    return;
  }
  currentEngine = id;
  frame.src = engineSrc(id);
  refreshTabs();
}

/* ---------------------------------------------------------------- 密钥设置 */

const settingsPanel = document.getElementById('settings');
const settingsHint = document.getElementById('settings-hint');

function toggleSettings() {
  settingsPanel.hidden = !settingsPanel.hidden;
  if (!settingsPanel.hidden) {
    document.getElementById('key-baidu').value = credential('ak');
    document.getElementById('key-amap-js').value = credential('amap_js_key');
    document.getElementById('key-amap-js-code').value = credential('amap_js_code');
    /* 设置面板排在待确认照片前面：打开时滚到它，别让用户看到的是那堆照片 */
    settingsPanel.scrollIntoView({ block: 'start' });
  }
}

/* 设置面板里「照片文件夹」那块自己也能折起来：
   平时用不着切文件夹，把它收起来设置面板短一大截。 */
const folderBlock = document.getElementById('folder-block');
if (folderBlock) {
  const FOLDER_BLOCK_KEY = 'photonmap:folder-block-open';
  try {
    folderBlock.open = localStorage.getItem(FOLDER_BLOCK_KEY) === '1';
  } catch (e) {}
  folderBlock.addEventListener('toggle', function () {
    try { localStorage.setItem(FOLDER_BLOCK_KEY, folderBlock.open ? '1' : '0'); } catch (e) {}
  });
}

/* 「定位后直接写入 EXIF」开关：仅影响本机浏览器，存 localStorage */
const writeExifBox = document.getElementById('write-exif');
if (writeExifBox) {
  writeExifBox.checked = writeExif;
  writeExifBox.addEventListener('change', function () {
    writeExif = writeExifBox.checked;
    try { localStorage.setItem('photonmap.writeExif', writeExif ? '1' : '0'); } catch (e) {}
  });
}

async function saveMapCredentials() {
  const values = {
    ak: document.getElementById('key-baidu').value.trim(),
    amap_js_key: document.getElementById('key-amap-js').value.trim(),
    amap_js_code: document.getElementById('key-amap-js-code').value.trim(),
  };
  storeKey('ak', values.ak);
  storeKey('amap_js_key', values.amap_js_key);
  storeKey('amap_js_code', values.amap_js_code);
  /* 同步到内存里的服务端初始密钥：即使本机浏览器禁用了 localStorage，本次会话也不丢 */
  SERVER_KEYS.baidu = values.ak;
  SERVER_KEYS.amap_js_key = values.amap_js_key;
  SERVER_KEYS.amap_js_code = values.amap_js_code;
  refreshTabs();
  /* 当前引擎的凭据齐了就重新加载地图页 */
  const spec = ENGINES.find(function (e) { return e.id === currentEngine; });
  const required = (spec && spec.required) ? spec.required : [];
  if (spec && (spec.available || required.every(function (name) { return credential(name); }))) {
    frame.src = engineSrc(currentEngine);
  }
  /* 同时落到服务端 launcher.json：清浏览器缓存、WebView2 换 profile、
     覆盖安装新版本都不会把这三个密钥弄丢（2026-12-28 用户要求） */
  try {
    const res = await fetch('/api/credentials', {
      method: 'POST',
      cache: 'no-store',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session: SESSION, credentials: values }),
    });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    settingsHint.textContent = '已保存到本机，重启后也会保留。';
  } catch (err) {
    settingsHint.textContent = '已应用到当前页面，但写入配置文件失败（' + err.message + '），重启后可能要重填。';
  }
  setTimeout(function () { settingsHint.textContent = ''; }, 5000);
}

document.getElementById('settings-save').addEventListener('click', saveMapCredentials);

/* ------------------------------------------------- 定位数据备份 / 恢复 */

/* ------------------------------------------- 导出文件位置与桌面落盘 */

let EXPORT_PREFS = { export_dir: '', default_dir: '', configured_dir: '', ask_each_time: false };
let exportPrefsLoaded = false;

function isDesktopShell() {
  const cls = (typeof document !== 'undefined' && document.body)
    ? document.body.classList : null;
  const hasNativeClass = !!(cls && typeof cls.contains === 'function' &&
    cls.contains('native-menu-mode'));
  return hasNativeClass || !!(typeof window !== 'undefined' && window.pywebview);
}

function applyExportPrefsUi(data) {
  EXPORT_PREFS = Object.assign({
    export_dir: '', default_dir: '', configured_dir: '', ask_each_time: false,
  }, data || {});
  const input = document.getElementById('export-dir');
  const ask = document.getElementById('export-ask-each');
  const hint = document.getElementById('export-dir-hint');
  if (input) {
    input.value = EXPORT_PREFS.configured_dir || '';
    input.placeholder = EXPORT_PREFS.default_dir
      ? ('默认：' + EXPORT_PREFS.default_dir) : '系统「下载」目录';
  }
  if (ask) ask.checked = !!EXPORT_PREFS.ask_each_time;
  if (hint) {
    hint.textContent = EXPORT_PREFS.ask_each_time
      ? '已开启「每次询问」：导出时弹出「另存为」窗口，可在窗口里自选保存目录或取消（取消则不落盘）'
      : ('当前生效目录：' + (EXPORT_PREFS.export_dir || '') +
         (EXPORT_PREFS.configured_dir ? '' : '（系统默认下载目录）'));
  }
}

async function loadExportPrefs() {
  try {
    const res = await fetch('/api/export/prefs', { cache: 'no-store' });
    const data = await res.json();
    if (res.ok && data.ok) {
      exportPrefsLoaded = true;
      applyExportPrefsUi(data);
    }
  } catch (err) { /* 拉取失败先保持默认，点保存时再明确报错 */ }
}

async function saveExportPrefs(patch, okMessage) {
  const hint = document.getElementById('export-dir-hint');
  try {
    const res = await fetch('/api/export/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(Object.assign({ session: SESSION }, patch)),
    });
    const data = await res.json();
    if (!res.ok || !data.ok) throw new Error((data && data.error) || ('HTTP ' + res.status));
    applyExportPrefsUi(data);
    if (okMessage && hint) hint.textContent = okMessage + '；' + hint.textContent;
    return data;
  } catch (err) {
    if (hint) hint.textContent = '保存失败：' + err.message;
    PhotoMap.toast('导出位置保存失败：' + err.message);
    return null;
  }
}

let exportNoticeTimer = null;

function hideExportNotice() {
  const el = document.getElementById('export-notice');
  if (el) el.remove();
  if (exportNoticeTimer) { clearTimeout(exportNoticeTimer); exportNoticeTimer = null; }
}

function showExportNotice(text, savedPath, isError) {
  hideExportNotice();
  const card = document.createElement('div');
  card.id = 'export-notice';
  if (isError) card.style.borderColor = '#d96570';
  const msg = document.createElement('div');
  msg.className = 'msg';
  msg.textContent = text;
  card.appendChild(msg);
  if (savedPath && !isError) {
    const openBtn = document.createElement('button');
    openBtn.type = 'button';
    openBtn.className = 'open-dir';
    openBtn.id = 'export-notice-open';
    openBtn.textContent = '打开所在文件夹';
    openBtn.addEventListener('click', async function () {
      try {
        const res = await fetch('/api/export/reveal', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ session: SESSION, path: savedPath }),
        });
        const data = await res.json();
        if (!res.ok || !data.ok) throw new Error((data && data.error) || ('HTTP ' + res.status));
      } catch (err) {
        PhotoMap.toast('打开文件夹失败：' + err.message);
      }
    });
    card.appendChild(openBtn);
  }
  const closeBtn = document.createElement('button');
  closeBtn.type = 'button';
  closeBtn.id = 'export-notice-close';
  closeBtn.textContent = '关闭';
  closeBtn.addEventListener('click', hideExportNotice);
  card.appendChild(closeBtn);
  document.body.appendChild(card);
  exportNoticeTimer = setTimeout(hideExportNotice, isError ? 30000 : 20000);
}

async function saveExportOnServer(filename, content, targetDir) {
  const body = { session: SESSION, filename: filename, content: content };
  /* targetDir 只在「这次导出用户现选了文件夹」时带上；
     不带就走全局导出目录（老行为不变）。 */
  if (targetDir) body.target_dir = targetDir;
  const res = await fetch('/api/export/save', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok || !data.ok) throw new Error((data && data.error) || ('HTTP ' + res.status));
  return data;
}

/* 右键导出要用户先选保存文件夹（2026-12-31 用户反馈：
   「右键导出，文件直接下载到了某人文件夹，我希望可以让我选择文件夹再下载」）。
   复用设置面板里那套目录浏览面板（#browse + /api/browse）——
   同一套「↑ 上一级 / 盘符 / 粘路径」的操作，不另造一个。

   返回 Promise：选好文件夹 resolve 该路径；取消 resolve null（这次导出不落盘）。 */
function pickExportFolder() {
  return new Promise((resolve) => {
    const dialog = document.getElementById('browse');
    if (!dialog) { resolve(EXPORT_PREFS.export_dir || ''); return; }
    const title = dialog.querySelector('.head');
    if (title) title.textContent = '选择这次导出的保存文件夹';
    const pick = document.getElementById('browse-pick');
    if (pick) pick.textContent = '保存到这个文件夹';
    BROWSE_MODE = 'export-once';
    dialog.hidden = false;
    loadBrowseDrives();
    browseTo(EXPORT_PREFS.export_dir || '');
    /* 面板的「选择当前文件夹」按钮在 browse-pick 的监听里统一处理，
       这里只登记一次性回调，拿到路径后立刻收起面板。 */
    EXPORT_ONCE_RESOLVE = resolve;
  });
}

async function handleMapExport(info) {
  if (!info || typeof info.content !== 'string' || typeof info.filename !== 'string') return;
  if (isDesktopShell()) await loadExportPrefs();
  const label = (info.count != null ? (info.count + ' 个点到 ') : '') + (info.format || '文件');
  if (isDesktopShell() && !EXPORT_PREFS.ask_each_time) {
    /* 右键导出：先问保存文件夹，再落盘。
       用户取消选择就不落盘（不静默写回下载目录 —— 那正是用户嫌的）。 */
    let targetDir = '';
    if (info.pickFolder) {
      targetDir = await pickExportFolder();
      if (!targetDir) { showExportNotice('已取消导出，没有保存文件', '', false); return; }
    }
    try {
      const saved = await saveExportOnServer(info.filename, info.content, targetDir || undefined);
      showExportNotice('已导出 ' + label + ' → ' + saved.path, saved.path, false);
    } catch (err) {
      showExportNotice('导出失败：' + err.message, '', true);
    }
    return;
  }
  /* 浏览器模式保持原 <a download>；桌面勾选「每次询问」时由 pywebview 另存为弹窗接过去 */
  const sourceWin = frame.contentWindow;
  if (!sourceWin) return;
  const reportText = (isDesktopShell() && EXPORT_PREFS.ask_each_time)
    ? ('已打开「另存为」窗口，请确认 ' + (info.format || '') + ' 保存位置（取消则不保存）')
    : (info.reportText || ('已导出到 ' + info.filename));
  sourceWin.postMessage({
    type: 'photonmap:export-download',
    filename: info.filename,
    content: info.content,
    mime: info.mime,
    reportText: reportText,
  }, window.location.origin);
}

document.getElementById('export-dir-save').addEventListener('click', function () {
  saveExportPrefs({ export_dir: document.getElementById('export-dir').value.trim() }, '已保存导出位置');
});
document.getElementById('export-dir-reset').addEventListener('click', function () {
  saveExportPrefs({ export_dir: '' }, '已恢复默认下载目录');
});
document.getElementById('export-ask-each').addEventListener('change', function () {
  saveExportPrefs({ ask_each_time: this.checked });
});
document.getElementById('export-dir-browse').addEventListener('click', function () {
  const dialog = document.getElementById('browse');
  const title = dialog.querySelector('.head');
  if (title) title.textContent = '选择导出文件保存文件夹';
  const pick = document.getElementById('browse-pick');
  if (pick) pick.textContent = '选作导出目录';
  BROWSE_MODE = 'export';
  dialog.hidden = false;
  loadBrowseDrives();
  browseTo(document.getElementById('export-dir').value.trim() || EXPORT_PREFS.export_dir || '');
});
document.getElementById('export-block').addEventListener('toggle', function () {
  if (this.open) loadExportPrefs();
});

function locationBackupFileName() {
  const now = new Date();
  const pad = function (n) { return String(n).padStart(2, '0'); };
  const stamp = now.getFullYear() + pad(now.getMonth() + 1) + pad(now.getDate());
  return 'photonmap-location-backup-' + stamp + '.json';
}

/* 生成一份 JSON 文件下载。文件名带日期，方便留好几份、不会互相覆盖。 */
function downloadLocationBackup(data) {
  const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = locationBackupFileName();
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
  return anchor.download;
}

/* 把备份交给服务端写回旁车文件。路径匹配只在服务端做，
   前端只负责把用户选的文件原样送过去 + 带上当前会话。 */
async function postLocationBackup(data, overwrite) {
  const res = await fetch('/api/location-backup/restore', {
    method: 'POST',
    cache: 'no-store',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(Object.assign({}, data, {
      session: SESSION,
      overwrite: !!overwrite,
    })),
  });
  if (!res.ok) throw new Error('HTTP ' + res.status);
  return await res.json();
}

const backupHint = document.getElementById('backup-hint');

document.getElementById('backup-export').addEventListener('click', async function () {
  const button = this;
  button.disabled = true;
  try {
    if (isDesktopShell()) await loadExportPrefs();
    const res = await fetch('/api/location-backup', { cache: 'no-store' });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    if (data.format !== 'photonmap-location-backup') throw new Error('备份格式不对');
    if (isDesktopShell() && !EXPORT_PREFS.ask_each_time) {
      const saved = await saveExportOnServer(
        locationBackupFileName(), JSON.stringify(data, null, 2)
      );
      backupHint.textContent = '已导出 ' + data.count + ' 条标定 → ' + saved.path;
      showExportNotice('已导出定位标定备份（' + data.count + ' 条）→ ' + saved.path, saved.path, false);
    } else {
      const name = downloadLocationBackup(data);
      backupHint.textContent = '已导出 ' + data.count + ' 条标定 → ' + name;
    }
    PhotoMap.toast('已导出 ' + data.count + ' 条定位标定');
  } catch (err) {
    backupHint.textContent = '导出失败：' + err.message;
  } finally {
    button.disabled = false;
  }
});

document.getElementById('backup-restore').addEventListener('click', async function () {
  const button = this;
  const fileEl = document.getElementById('backup-restore-file');
  const file = fileEl.files && fileEl.files[0];
  if (!file) { backupHint.textContent = '请先选择备份文件。'; return; }
  let data;
  try {
    data = JSON.parse(await file.text());
  } catch (err) {
    backupHint.textContent = '不是合法的 JSON 文件。';
    return;
  }
  if (!data || data.format !== 'photonmap-location-backup' || !Array.isArray(data.entries)) {
    backupHint.textContent = '不是 PhotonMap 定位备份文件。';
    return;
  }
  const overwrite = document.getElementById('backup-overwrite').checked;
  if (overwrite && !window.confirm(
    '已勾选「覆盖已有的标定」：当前已有的定位结果会被备份里的坐标替换。\n确定继续？'
  )) return;
  button.disabled = true;
  backupHint.textContent = '正在恢复 ' + data.entries.length + ' 条…';
  try {
    const result = await postLocationBackup(data, overwrite);
    let text = '恢复 ' + result.restored + ' 条';
    if (result.skipped) text += '，跳过已有 ' + result.skipped + ' 条';
    if (result.missing) text += '，当前目录找不到 ' + result.missing + ' 条';
    if (result.ambiguous) text += '，匹配不唯一 ' + result.ambiguous + ' 条';
    if (result.invalid) text += '，不合法 ' + result.invalid + ' 条';
    backupHint.textContent = text + '。';
    PhotoMap.toast(text);
    /* 恢复写的是旁车文件，服务端已局部刷新索引；这里拉一次增量让界面同步 */
    await refreshNow();
  } catch (err) {
    backupHint.textContent = '恢复失败：' + err.message;
  } finally {
    button.disabled = false;
  }
});

/* ---------------------------------------------------------------- 地址搜索 */

const geoInput = document.getElementById('geo-search');
const geoResults = document.getElementById('geo-results');

/* 让当前引擎的地图跳到某个点。
   坐标一律 WGS-84（服务端只认这个基准），由引擎页按自己的底图基准换算。 */
/* 问 iframe 里的地图「你现在看的是哪儿」，定位浮层默认落在视野中心 */
let viewRequestResolve = null;

function askMapView(timeoutMs) {
  return new Promise(function (resolve) {
    if (!frame.contentWindow) { resolve(null); return; }
    viewRequestResolve = resolve;
    frame.contentWindow.postMessage({ type: 'photonmap:get-view' }, window.location.origin);
    setTimeout(function () {
      if (viewRequestResolve === resolve) {
        viewRequestResolve = null;
        resolve(null);
      }
    }, timeoutMs || 800);
  });
}

/* 记住上一次确认/拖动用的位置：浮层默认落在那里，而不是南极（PHOTOS[0] 可能是坏坐标） */
function lastLocatePoint() {
  try {
    const raw = localStorage.getItem('photonmap.lastLocate');
    if (!raw) return null;
    const point = JSON.parse(raw);
    if (point && isFinite(point.lat) && isFinite(point.lon)) return point;
  } catch (e) {}
  return null;
}

function rememberLocatePoint(lat, lon) {
  if (!isFinite(lat) || !isFinite(lon)) return;
  try {
    localStorage.setItem('photonmap.lastLocate', JSON.stringify({ lat: lat, lon: lon }));
  } catch (e) {}
}

function gotoPoint(lat, lon, zoom) {
  if (!frame.contentWindow) return;
  frame.contentWindow.postMessage(
    { type: 'photonmap:goto', lat: lat, lon: lon, zoom: zoom || 16 }, '*'
  );
}

/* 导入地理文件后的地点列表：文件夹 → 文件 → 地点名。
   文字一律 textContent，文件来自本地磁盘，当不可信数据处理。 */
const placesHead = document.getElementById('places-head');
const placesCount = document.getElementById('places-count');
const placesList = document.getElementById('places-list');
/* 名称标签开关：地图页默认不画名字，这里与地图页同步同一个状态 */
const geoLabelsToggle = document.getElementById('geo-labels-toggle');
if (geoLabelsToggle) {
  geoLabelsToggle.addEventListener('click', function () {
    GEO_LABELS = !GEO_LABELS;
    paintGeoLabelsToggle();
    postToFrame({ type: 'photonmap:geo-control', action: 'labels', visible: GEO_LABELS });
  });
}
let GEO_PLACES = [];
let GEO_FOLDERS = [];
/* 上一次发给 iframe 的地理文件指纹。轮询每 2 秒拉一次注册表，
   但**只有内容真的变了才重发** —— 每次都发的话 iframe 会 clear + 重画，
   地图上的地点会肉眼可见地闪。 */
let GEO_FINGERPRINT = null;
/* 待确认的指纹：发出去了，等 iframe 回 ack */
let GEO_PENDING_FINGERPRINT = null;
/* 已经重试了几轮还没等到 ack。超过上限就不再每轮重发（内容变了会重置） */
let GEO_ACK_ROUNDS = 0;
const GEO_ACK_MAX_ROUNDS = 20;

function geoFingerprint(entries, folders) {
  const list = Array.isArray(entries) ? entries : [];
  const rows = list.map(function (entry) {
    if (!entry || typeof entry !== 'object') return '';
    return [entry.rel || '', entry.folder || '', entry.source || ''].join('\u0001');
  });
  const groups = Array.isArray(folders) ? folders.join('\u0001') : '';
  return rows.join('\u0002') + '\u0003' + groups;
}

/* 地理文件注册表：服务重启后据此恢复地图；增删移动都只改配置，不碰原文件。
 *
 * options.force：iframe 刚载入（首次打开、切引擎）时必须重发一次 ——
 * 指纹没变不代表新 iframe 手上有数据。 */
async function loadGeoFiles(options) {
  const force = !!(options && options.force);
  const fit = !!(options && options.fit);
  try {
    const res = await fetch('/api/geofiles', { cache: 'no-store' });
    const data = await res.json();
    GEO_FOLDERS = data.folders || [];
    const entries = data.entries || [];
    const fingerprint = geoFingerprint(entries, GEO_FOLDERS);
    /* 内容变了要重发；内容没变但还没收到 iframe 的确认，也要重发 ——
       那说明上一条消息没送到（iframe 当时没就绪）。
       **指纹只在 iframe 回 ack 之后才记下来**（见上面的说明）。 */
    const waitingAck = GEO_ACK_ROUNDS > 0 && GEO_ACK_ROUNDS <= GEO_ACK_MAX_ROUNDS;
    if (force || fingerprint !== GEO_FINGERPRINT || waitingAck) {
      /* 单独 try：往 iframe 发消息失败（iframe 正在重载、contentWindow
         还没就绪）不能连累下面的回收站刷新 —— 两件事互不依赖。
         以前共用一个 try，结果 iframe 一抖回收站就不更新了。 */
      try {
        postToFrame({ type: 'photonmap:load-geofiles', entries: entries,
                      fit: fit });
        /* 记下「在等确认」，指纹等 ack 回来再写进 GEO_FINGERPRINT */
        GEO_PENDING_FINGERPRINT = fingerprint;
        GEO_ACK_ROUNDS += 1;
      } catch (err) {
        /* 下一轮轮询会重发（靠 GEO_ACK_ROUNDS 兜底） */
        GEO_ACK_ROUNDS += 1;
      }
    }
    /* 删除的地点进回收站区（保留 30 天）。以前这里弹「可撤销」提示条，
       30 秒后消失、页面上再也找不回来 —— 现在直接列在设置里的回收站。
       轮询也会走到这里：回收站里的条目过期、或在别的标签页被删掉，
       界面能自己跟上，不用手动刷新。 */
    renderGeoTrash(data.trash_items || []);
  } catch (err) {
    /* 服务暂时不可用：下一轮轮询会再试 */
  }
}

async function geoAction(action, extra) {
  const body = Object.assign({ action: action, session: SESSION }, extra || {});
  const res = await fetch('/api/geofiles', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body)
  });
  if (!res.ok) throw new Error('HTTP ' + res.status);
  const data = await res.json();
  await loadGeoFiles();
  return data;
}

/* ---------------------------------------------------------------- 地点回收站
   删除地点（导入的地理文件）= 条目与副本移进服务端回收站，
   磁盘原文件一律不动。回收站保留 30 天，页面上直接能看见、能恢复。

   以前是弹一条「可撤销」提示条：30 秒后自动收起，页面上再也找不到入口，
   用户反馈「老出现可撤销提示」很烦 —— 现在没有提示条了，回收站区是常驻的。 */
const geoTrashHead = document.getElementById('geo-trash-head');
const geoTrashCount = document.getElementById('geo-trash-count');
const geoTrashList = document.getElementById('geo-trash-list');
const geoTrashPurgeAll = document.getElementById('geo-trash-purge-all');

/* 同一次删除可能是一个批次里的多个文件；恢复是按批次来的，
   所以同一批次的行要归到一起，恢复按钮也只挂一个。 */
/* 上一次渲染的回收站数据。轮询每 2 秒调一次 renderGeoTrash，
   数据没变就跳过重绘 —— 否则用户刚展开的列表会被反复重建。 */
let GEO_TRASH_FINGERPRINT = null;
/* 照片回收站的内容指纹：没变就不重建列表（见 renderTrash） */
let PHOTO_TRASH_FINGERPRINT = null;

/* ---------------------------------------------------------------- 活动状态条

   侧栏顶部的一条小提示，只在「有活正在后台跑」时出现。

   两种来源：
     1. 后台任务进度（服务端 /api/trash 返回的 jobs）—— 搬运照片进回收站
     2. 启动加载进度（扫描目录、生成缩略图）—— /api/loading

   有了它，用户看到照片从列表里消失时不会以为删失败了；
   第一次加载照片时也知道「可以先看，后台还在继续」。 */

/* 把后台任务进度画到状态条上。jobs 形如 {"移到回收站": [2, 10]} */
const JOB_LABELS = {
  '移到回收站': '正在搬进回收站',
  '清空回收站': '正在清空回收站'
};

/* 加载进度（与 jobs 是两条独立通道：一个是后台任务，一个是启动扫描）
 *
 * **elapsed 与 active 是两回事**：
 *   elapsed —— 已经加载了多久（>0 说明加载确实开始了）；
 *   active  —— 服务端此刻还在处理。
 * 页面打开时扫描往往还没启动（服务先起来、浏览器后打开），
 * 此时服务端报 active=false。如果只用 active 判断要不要轮询，
 * 页面就会永远等不到「加载开始」的那一刻 —— 活动条一直空着，
 * 用户看到的是空列表加一个永远不动的界面。
 * 所以判断「要不要继续轮询」要用 elapsed || active。
 */
const LOADING_STATE = {
  active: false, done: 0, total: 0, elapsed: null, checked: false,
  finished: false, started: false,
};

/* 剩余时间：按已用时间与已完成比例线性外推。
 * 前几张慢一些（要建线程池），估出来的数偏保守 ——
 * 宁可估得久一点，也不要给用户一个跳来跳去的数。 */
function etaText(done, total, elapsed) {
  if (!elapsed || elapsed <= 0) return '';
  if (!done || !total || done >= total) return '';
  /* elapsed 是服务端算好的「已经过了多少秒」——
   * 服务端那边用 time.monotonic() 基准，跟浏览器时钟不同源，
   * 前端直接相减会得到乱七八糟的数。 */
  const remain = Math.max(0, total - done) * (elapsed / done);
  if (remain < 1) return '即将完成';
  if (remain < 60) return '预计还需 ' + Math.round(remain) + ' 秒';
  return '预计还需 ' + Math.round(remain / 60) + ' 分钟';
}

function updateActivity(jobs) {
  const el = document.getElementById('activity');
  const text = document.getElementById('activity-text');
  if (!el || !text) return;
  const names = Object.keys(jobs || {});
  if (names.length) {
    const parts = names.map(function (name) {
      const pair = jobs[name] || [0, 0];
      const done = pair[0] || 0;
      const total = pair[1] || 0;
      const label = JOB_LABELS[name] || name;
      return total ? (label + ' ' + done + '/' + total + ' 张') : (label + '…');
    });
    text.textContent = parts.join('，');
    el.hidden = false;
    return;
  }
  if (LOADING_STATE.started && !LOADING_STATE.finished) {
    /* 启动加载：告诉用户可以先看，不用干等 */
    const done = LOADING_STATE.done;
    const total = LOADING_STATE.total;
    let head;
    if (total) {
      /* 加载的是**照片和视频**，别只写「照片」—— 视频数对不上，
         用户会以为少了几个。 */
      head = '正在加载 ' + done + '/' + total + ' 项（照片、视频）';
      const remain = total - done;
      if (remain > 0) head += '，还剩 ' + remain + ' 项';
    } else {
      head = '正在加载照片、视频…';
    }
    const eta = etaText(done, total, LOADING_STATE.elapsed);
    if (eta) head += '，' + eta;
    text.textContent = head + '，可以先看地图，后台会继续加载。';
    el.hidden = false;
    return;
  }
  el.hidden = true;
}

/* 单条「彻底删除」按钮：一次删除可能带好几个文件（删整个文件夹），
   用户往往只想扔掉其中一个，不必为了它把整批都清掉。 */
function makeGeoTrashPurgeButton(token, rel, name) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'danger';
  button.textContent = '彻底删除';
  button.title = '从回收站里彻底删掉，找不回来';
  button.addEventListener('click', async function () {
    if (!confirm('彻底删除「' + (name || '这一项') + '」？\n'
      + '回收站里的副本会被删掉，之后就找不回来了。')) return;
    button.disabled = true;
    button.textContent = '删除中…';
    try {
      const data = await geoAction('purge-item', { token: token, rel: rel });
      PhotoMap.toast(data.removed ? '已彻底删除' : '没找到这一项');
    } catch (err) {
      button.disabled = false;
      button.textContent = '彻底删除';
      alert('删除失败：' + err.message);
    }
  });
  return button;
}

function renderGeoTrash(items) {
  const list = Array.isArray(items) ? items : [];
  const fingerprint = JSON.stringify(list);
  if (fingerprint === GEO_TRASH_FINGERPRINT) return;
  GEO_TRASH_FINGERPRINT = fingerprint;

  geoTrashCount.textContent = String(list.length);
  geoTrashPurgeAll.hidden = !list.length;
  geoTrashList.textContent = '';
  if (!list.length) {
    geoTrashList.hidden = true;
    return;
  }

  /* 按批次分组：同一批次的文件挨在一起，恢复按钮放在组标题上 */
  const groups = new Map();
  list.forEach(function (item) {
    const token = item.token || '';
    if (!groups.has(token)) groups.set(token, []);
    groups.get(token).push(item);
  });

  const fragment = document.createDocumentFragment();
  groups.forEach(function (rows, token) {
    const head = document.createElement('div');
    head.className = 'trash-row';
    const meta = document.createElement('div');
    meta.className = 'meta';
    const nm = document.createElement('div');
    nm.className = 'nm';
    /* 文字走 textContent：路径来自本地磁盘，当不可信数据处理 */
    nm.textContent = rows.length === 1
      ? (rows[0].name || '未命名')
      : (rows[0].name || '未命名') + ' 等 ' + rows.length + ' 项';
    const hint = document.createElement('div');
    hint.className = 'hint';
    const days = rows[0].days_left;
    hint.textContent = days > 0
      ? days + ' 天后过期'
      : '即将过期';
    meta.appendChild(nm);
    meta.appendChild(hint);
    head.appendChild(meta);

    const acts = document.createElement('div');
    acts.className = 'acts';
    const restore = document.createElement('button');
    restore.type = 'button';
    restore.textContent = '恢复';
    restore.title = '把这个地点放回地图（副本原样搬回）';
    restore.addEventListener('click', async function () {
      restore.disabled = true;
      restore.textContent = '恢复中…';
      try {
        const data = await geoAction('restore', { token: token });
        PhotoMap.toast(data.restored
          ? '已恢复 ' + data.restored + ' 项'
          : '没找到可恢复的内容');
      } catch (err) {
        restore.disabled = false;
        restore.textContent = '恢复';
        alert('恢复失败：' + err.message);
      }
    });
    acts.appendChild(restore);
    acts.appendChild(makeGeoTrashPurgeButton(
      token, rows[0].rel || '', rows[0].name || ''
    ));
    head.appendChild(acts);
    fragment.appendChild(head);

    /* 一批里有多个文件时，把名字逐条列出来（每条都能单独彻底删除） */
    if (rows.length > 1) {
      rows.slice(1).forEach(function (row) {
        const line = document.createElement('div');
        line.className = 'trash-row';
        const lineMeta = document.createElement('div');
        lineMeta.className = 'meta';
        const lineNm = document.createElement('div');
        lineNm.className = 'nm';
        lineNm.textContent = row.name || '未命名';
        lineMeta.appendChild(lineNm);
        line.appendChild(lineMeta);
        const lineActs = document.createElement('div');
        lineActs.className = 'acts';
        lineActs.appendChild(makeGeoTrashPurgeButton(
          token, row.rel || '', row.name || ''
        ));
        line.appendChild(lineActs);
        fragment.appendChild(line);
      });
    }
  });

  geoTrashList.appendChild(fragment);
  geoTrashList.hidden = false;
}

geoTrashHead.addEventListener('click', async function (event) {
  if (event.target && event.target.id === 'geo-trash-purge-all') return;
  geoTrashList.hidden = !geoTrashList.hidden;
});

geoTrashPurgeAll.addEventListener('click', async function (event) {
  event.stopPropagation();
  if (!confirm('清空地点回收站？\n里面的副本会彻底删除，找不回来。')) return;
  geoTrashPurgeAll.disabled = true;
  try {
    const data = await geoAction('purge-all', {});
    PhotoMap.toast(data.removed
      ? '已清空，' + data.removed + ' 项被彻底删除'
      : '回收站本来就是空的');
  } catch (err) {
    alert('清空失败：' + err.message);
  } finally {
    geoTrashPurgeAll.disabled = false;
  }
});

/* 按文件聚合：一个文件可能有多个地点，操作按钮只挂一次 */
function groupPlaces(list) {
  const byFile = new Map();
  list.forEach(function (place) {
    const key = place.path || place.rel || place.file || '未命名';
    let group = byFile.get(key);
    if (!group) {
      /* 文件名取导入时的原名（rel 末段），不是服务端副本的哈希名 */
      const relName = String(place.rel || '').split('/').pop();
      group = {
        file: relName || place.file || '未命名',
        rel: String(place.rel || ''),
        /* 目录树用的显示路径：分组在最外层，导入时的层级与文件名原样保留 */
        display: String(place.display || place.rel || ''),
        path: place.path || '',
        folder: place.folder || '',
        source: place.source || '',
        places: []
      };
      byFile.set(key, group);
    }
    group.places.push(place);
  });
  return Array.from(byFile.values());
}

/* 收起状态记在本地：目录树每次重绘（地图回报地点、增删文件），
   用户手动收起的文件夹不该每次又弹开。 */
const COLLAPSE_KEY = 'photonmap:collapsed-folders';
let COLLAPSED_FOLDERS = loadCollapsedFolders();

function loadCollapsedFolders() {
  try {
    const raw = localStorage.getItem(COLLAPSE_KEY);
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed.map(String) : [];
  } catch (err) {
    return [];
  }
}

function isCollapsed(path) {
  return COLLAPSED_FOLDERS.indexOf(path) >= 0;
}

function setCollapsed(path, collapsed) {
  const index = COLLAPSED_FOLDERS.indexOf(path);
  if (collapsed && index < 0) COLLAPSED_FOLDERS.push(path);
  if (!collapsed && index >= 0) COLLAPSED_FOLDERS.splice(index, 1);
  try {
    localStorage.setItem(COLLAPSE_KEY, JSON.stringify(COLLAPSED_FOLDERS));
  } catch (err) {
    /* 隐私模式下写不了，忽略即可：收起状态只是便利功能 */
  }
}

/* 目录树里的文件夹节点：可以收起/展开，也可以整个删掉 */
function renderFolderNode(node, container, depth) {
  Array.from(node.dirs.keys()).forEach(function (key) {
    const dir = node.dirs.get(key);
    const body = document.createElement('div');
    body.className = 'place-folder-body';
    body.hidden = isCollapsed(dir.path);
    renderFolderNode(dir, body, depth + 1);
    container.appendChild(renderFolderRow(dir, depth, body));
    container.appendChild(body);
  });
  node.files.forEach(function (group) {
    renderFileRow(group, container, depth + 1);
  });
}

function renderFolderRow(dir, depth, body, extra) {
  const row = document.createElement('div');
  row.className = 'place-folder-row';
  row.style.paddingLeft = (depth * 12 + 4) + 'px';

  /* 展开/收起：按钮上直接带文件夹名 ——
     一个控件两件事，名字不用再单独占一行。 */
  const toggle = document.createElement('button');
  toggle.type = 'button';
  toggle.className = 'place-toggle';
  const caret = document.createElement('span');
  caret.className = 'place-toggle-caret';
  const label = document.createElement('span');
  label.className = 'place-toggle-name';
  label.textContent = dir.name;
  label.title = dir.path;
  toggle.appendChild(caret);
  toggle.appendChild(label);
  toggle.addEventListener('click', function (ev) {
    ev.stopPropagation();
    body.hidden = !body.hidden;
    setCollapsed(dir.path, body.hidden);
    paintToggle();
  });
  function paintToggle() {
    const collapsed = body.hidden;
    caret.textContent = collapsed ? '▶' : '▼';
    toggle.title = (collapsed ? '展开' : '收起') + '文件夹「' + dir.name + '」';
    toggle.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
  }
  paintToggle();
  row.appendChild(toggle);

  /* 额外控件（地图项树的整组显隐开关）：普通地点树不传，行为与从前一致 */
  if (extra) row.appendChild(extra);

  row.appendChild(renderRemoveFolderButton(dir));
  return row;
}

/* 删整个文件夹：导入副本连副本一起移走，磁盘上的原文件一概不动。
   删掉的东西进回收站（保留 30 天），设置里的「地点回收站」能恢复。 */
function renderRemoveFolderButton(dir) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'place-act place-folder-act';
  button.textContent = '删除';
  button.title = '删除这个文件夹及其中的文件（删了进回收站，30 天内可恢复）';
  button.addEventListener('click', async function (ev) {
    ev.stopPropagation();
    const total = countFiles(dir);
    const tip = '删除文件夹「' + dir.name + '」'
      + (total ? '及其中的 ' + total + ' 个文件' : '')
      + '？\n导入的副本会被移走，磁盘上的原文件不受影响。\n'
      + '（删掉的东西在回收站里保留 30 天，之后自动清除）';
    if (!confirm(tip)) return;
    try {
      await geoAction('remove-folder', { folder: dir.path });
      PhotoMap.toast('已移到回收站，30 天内可以恢复');
    } catch (err) {
      alert('删除失败：' + err.message);
    }
  });
  return button;
}

/* 文件夹里一共几个文件（含子目录），确认框里要说清楚 */
function countFiles(node) {
  let total = node.files.length;
  node.dirs.forEach(function (dir) {
    total += countFiles(dir);
  });
  return total;
}

/* 文件行：文件名 + 归类下拉 + 移除按钮；下面缩进列出该文件的地点 */
function renderFileRow(group, container, depth) {
  const row = document.createElement('div');
  row.className = 'place-file-row';
  row.style.paddingLeft = (depth * 12 + 4) + 'px';
  const name = document.createElement('span');
  name.className = 'place-file';
  name.textContent = group.file;
  name.title = group.path || group.rel || group.file;
  row.appendChild(name);
  if (group.path) {
    row.appendChild(renderMoveSelect(group));
    row.appendChild(renderRemoveButton(group));
  }
  container.appendChild(row);

  group.places.forEach(function (place) {
    const hit = document.createElement('div');
    hit.className = 'place-hit';
    hit.style.paddingLeft = (depth * 12 + 20) + 'px';
    const label = document.createElement('span');
    /* 显示的是文件名（云和梯田.kml → 云和梯田），不是文件内部记的旧地名。
       那个地名是导出时写进去的，用户改了文件名就跟着显示新的。 */
    label.textContent = place.name || place.place || group.file || '(未命名)';
    /* 旧地名留作线索：文件内部记录的地名与显示名不一致时才提一句 */
    const origin = place.place && place.place !== label.textContent ? place.place : '';
    label.title = (origin ? '原记录地名：' + origin + '　' : '') +
                  '跳到此处（缩放 ' + (place.zoom ? place.zoom : '默认') + '）';
    label.addEventListener('click', function () {
      gotoPoint(Number(place.lat), Number(place.lon), place.zoom);
    });
    hit.appendChild(label);
    container.appendChild(hit);
  });
}

/* 归类下拉：现有分组随时可改，也能就地新建一个 */
function renderMoveSelect(group) {
  const select = document.createElement('select');
  select.className = 'place-move';
  select.title = '归到哪个分组（只改归类，不动文件）';
  const blank = document.createElement('option');
  blank.value = '';
  blank.textContent = '未分组';
  select.appendChild(blank);
  GEO_FOLDERS.forEach(function (name) {
    const option = document.createElement('option');
    option.value = name;
    option.textContent = name;
    select.appendChild(option);
  });
  /* 当前分组未必在列表里：别处刚导入的文件夹这时才出现。
     少了这一项，浏览器会把选中值清空，看着像变成了「未分组」。 */
  if (group.folder && GEO_FOLDERS.indexOf(group.folder) < 0) {
    const option = document.createElement('option');
    option.value = group.folder;
    option.textContent = group.folder;
    select.appendChild(option);
  }
  const fresh = document.createElement('option');
  fresh.value = '__new__';
  fresh.textContent = '＋ 新分组…';
  select.appendChild(fresh);
  select.value = group.folder || '';
  select.addEventListener('change', async function () {
    let target = select.value;
    if (target === '__new__') {
      const typed = prompt('新分组叫什么名字？', group.folder || '');
      if (typed === null) { select.value = group.folder || ''; return; }
      target = typed.trim();
      if (!target) { select.value = group.folder || ''; return; }
    }
    try {
      await geoAction('move', { path: group.path, folder: target });
    } catch (err) {
      alert('移动失败：' + err.message);
      select.value = group.folder || '';
    }
  });
  return select;
}

function renderRemoveButton(group) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'place-act';
  button.textContent = '移除';
  button.title = '从地图移除（移除后进回收站，30 天内可恢复）';
  button.addEventListener('click', async function () {
    const isCopy = group.source === 'import';
    const tip = isCopy
      ? '从地图移除「' + group.file + '」？\n导入的副本会被移走，磁盘上的原文件不受影响。\n'
        + '（移除的东西在回收站里保留 30 天，之后自动清除）'
      : '从地图移除「' + group.file + '」？磁盘文件不会删除。';
    if (!confirm(tip)) return;
    try {
      await geoAction('remove', { path: group.path });
      PhotoMap.toast('已移到回收站，30 天内可以恢复');
    } catch (err) {
      alert('移除失败：' + err.message);
    }
  });
  return button;
}

function renderPlaces(places) {
  GEO_PLACES = Array.isArray(places) ? places.slice() : [];
  /* 老协议（只有地点、没有地图项）没有名称标签这一说，开关藏起来 */
  if (geoLabelsToggle) geoLabelsToggle.hidden = true;
  placesList.textContent = '';
  const list = GEO_PLACES.filter(function (p) {
    return p && isFinite(Number(p.lat)) && isFinite(Number(p.lon));
  });
  placesHead.hidden = !list.length;
  placesCount.textContent = String(list.length);
  if (!list.length) return;

  /* 有目录结构的按「文件夹 → 子文件夹 → 文件 → 地点」展开；
     平铺导入的（多选文件）直接列文件，不加文件夹层级。
     树的层级按显示路径来：分组在最外层，导入时的目录名与文件名原样保留。 */
  const root = { name: '', path: '', dirs: new Map(), files: [] };
  const loose = [];
  groupPlaces(list).forEach(function (group) {
    const segments = String(group.display || '').split('/').filter(Boolean);
    if (segments.length > 1) {
      let node = root;
      for (let i = 0; i < segments.length - 1; i++) {
        const segment = segments[i];
        if (!node.dirs.has(segment)) {
          const childPath = node.path ? node.path + '/' + segment : segment;
          node.dirs.set(segment, {
            name: segment, path: childPath, dirs: new Map(), files: []
          });
        }
        node = node.dirs.get(segment);
      }
      node.files.push(group);
      return;
    }
    loose.push(group);
  });
  renderFolderNode(root, placesList, 0);
  loose.forEach(function (group) { renderFileRow(group, placesList, 0); });
}

/* ---------------- 地图项（KML 内部 Folder + 单项显隐） ----------------
   参考地图导入 KML 后按创作时期分文件夹、可勾选隐藏地图项。
   这里由地图 iframe 的 onItems 协议驱动，只增不改既有的 places 树；
   老 iframe 不发 geo-items 时侧栏照旧走 renderPlaces。 */
let GEO_ITEMS = [];
/* 地图上各点的名称标签：默认不显示。导入的 KML 里 <name> 常常就是文件名，
   几百个点铺开名字没法看；需要时用侧栏或地图工具列的「名称」按钮打开。 */
let GEO_LABELS = false;

function geoItemKey(item) {
  return item.path || item.rel || item.owner || '未命名';
}

/* 按 id 找地图项：整组显隐开关要算「这一组现在是不是都开着」 */
function geoItemById(id) {
  for (let i = 0; i < GEO_ITEMS.length; i++) {
    if (GEO_ITEMS[i].id === id) return GEO_ITEMS[i];
  }
  return null;
}

/* 一个目录节点下面所有文件的全部点位 id：目录树的整组显隐按这个批量下发 */
function geoIdsUnder(node) {
  const ids = [];
  node.files.forEach(function (group) {
    group.items.forEach(function (item) { ids.push(item.id); });
  });
  node.dirs.forEach(function (dir) {
    geoIdsUnder(dir).forEach(function (id) { ids.push(id); });
  });
  return ids;
}

/* 一组点位一起显示/隐藏：本地状态先改，再通知地图页 */
function applyGeoGroupVisible(ids, visible) {
  const idSet = new Set(ids);
  GEO_ITEMS.forEach(function (item) {
    if (idSet.has(item.id)) item.visible = visible;
  });
  postToFrame({ type: 'photonmap:geo-control', action: 'group-visibility',
                ids: ids, visible: visible });
  renderGeoItems(GEO_ITEMS);
}

/* 名称标签开关的按钮状态：与地图页回报的状态保持一致 */
function paintGeoLabelsToggle() {
  if (!geoLabelsToggle) return;
  geoLabelsToggle.hidden = !GEO_ITEMS.length;
  geoLabelsToggle.textContent = GEO_LABELS ? '名称 ✓' : '名称';
  geoLabelsToggle.className = GEO_LABELS ? 'on' : '';
  geoLabelsToggle.title = (GEO_LABELS ? '隐藏' : '显示') + '地图上各点的名称标签';
}

function geoItemVisibleInFolder(group, folder) {
  return group.items.every(function (item) {
    const f = String(item.kmlFolder || '');
    if (folder && f !== folder && f.indexOf(folder + '/') !== 0) return true;
    return item.visible !== false;
  });
}

function makeGeoCheck(checked, title, onChange) {
  const label = document.createElement('label');
  label.className = 'geo-item-check';
  const input = document.createElement('input');
  input.type = 'checkbox';
  input.checked = checked;
  input.title = title;
  input.addEventListener('change', function () { onChange(input.checked); });
  label.appendChild(input);
  return label;
}

function renderGeoItems(items, state) {
  GEO_ITEMS = Array.isArray(items) ? items.slice() : [];
  /* 地图页每次回报地图项都带上名称标签的开关状态 */
  if (state && typeof state.labels === 'boolean') GEO_LABELS = state.labels;
  paintGeoLabelsToggle();
  placesList.textContent = '';
  const list = GEO_ITEMS.filter(function (p) {
    return p && isFinite(Number(p.lat)) && isFinite(Number(p.lon));
  });
  placesHead.hidden = !list.length;
  placesCount.textContent = String(list.length);
  if (!list.length) return;

  const byFile = new Map();
  list.forEach(function (item) {
    const key = geoItemKey(item);
    let group = byFile.get(key);
    if (!group) {
      const relName = String(item.rel || '').split('/').pop();
      const displayName = relName || String(item.path || item.owner || '').split(/[\\/]/).pop() || '未命名';
      group = {
        file: displayName,
        rel: String(item.rel || ''),
        display: String(item.display || item.rel || ''),
        path: String(item.path || ''),
        folder: '',
        source: String(item.source || ''),
        key: key,
        items: []
      };
      byFile.set(key, group);
    }
    group.items.push(item);
  });

  /* 先按导入时的目录层级建树（分组/子目录/文件），保留既有的折叠与删除；
     每个文件行下面再展开 KML 内部 <Folder> 与地点显隐开关。 */
  const root = { name: '', path: '', dirs: new Map(), files: [] };
  const loose = [];
  byFile.forEach(function (group) {
    const segments = String(group.display || '').split('/').filter(Boolean);
    if (segments.length > 1) {
      let node = root;
      for (let i = 0; i < segments.length - 1; i++) {
        const seg = segments[i];
        if (!node.dirs.has(seg)) {
          const childPath = node.path ? node.path + '/' + seg : seg;
          node.dirs.set(seg, { name: seg, path: childPath, dirs: new Map(), files: [] });
        }
        node = node.dirs.get(seg);
      }
      node.files.push(group);
    } else {
      loose.push(group);
    }
  });
  renderGeoDirNode(root, placesList, 0);
  loose.forEach(function (group) { renderGeoFileRow(group, placesList, 0); });
}

function renderGeoDirNode(node, container, depth) {
  node.dirs.forEach(function (dir, name) {
    const body = document.createElement('div');
    body.className = 'place-folder-body';
    body.hidden = isCollapsed(dir.path);
    renderGeoDirNode(dir, body, depth + 1);
    container.appendChild(renderGeoDirRow(dir, depth, body));
    container.appendChild(body);
  });
  node.files.forEach(function (group) { renderGeoFileRow(group, container, depth + 1); });
}

/* 目录树里的文件夹行：收起/展开、删除之外，再加一个「整组显隐」开关 ——
   隐藏这个文件夹（含子目录）里的全部地图项。 */
function renderGeoDirRow(dir, depth, body) {
  const ids = geoIdsUnder(dir);
  const check = makeGeoCheck(ids.every(function (id) {
    const item = geoItemById(id);
    return !item || item.visible !== false;
  }), '勾选显示、取消隐藏文件夹「' + dir.name + '」里的全部地图项', function (visible) {
    applyGeoGroupVisible(ids, visible);
  });
  return renderFolderRow(dir, depth, body, check);
}

function renderGeoFileRow(group, container, depth) {
  const row = document.createElement('div');
  row.className = 'place-file-row';
  row.style.paddingLeft = (depth * 12 + 4) + 'px';
  const name = document.createElement('span');
  name.className = 'place-file';
  name.textContent = group.file;
  name.title = group.path || group.rel || group.file;
  row.appendChild(name);

  /* 整个文件一起显示/隐藏 */
  const ids = group.items.map(function (item) { return item.id; });
  row.appendChild(makeGeoCheck(ids.every(function (id) {
    const item = geoItemById(id);
    return !item || item.visible !== false;
  }), '勾选显示、取消隐藏「' + group.file + '」里的全部地图项', function (visible) {
    applyGeoGroupVisible(ids, visible);
  }));

  const fit = document.createElement('button');
  fit.type = 'button';
  fit.className = 'geo-item-fit';
  fit.textContent = '定位';
  fit.title = '把地图视野移到这个文件的所有点位';
  fit.addEventListener('click', function (ev) {
    ev.stopPropagation();
    postToFrame({ type: 'photonmap:geo-control', action: 'fit', owner: group.key });
  });
  row.appendChild(fit);

  if (group.path) {
    row.appendChild(renderMoveSelect(group));
    row.appendChild(renderRemoveButton(group));
  }
  container.appendChild(row);

  /* KML 内部 <Folder> 层级：没有 folder 名的要素直接列在文件行下面 */
  const root = { name: '', path: '', dirs: new Map(), items: [] };
  group.items.forEach(function (item) {
    const parts = String(item.kmlFolder || '').split('/').filter(Boolean);
    let node = root;
    for (let i = 0; i < parts.length; i++) {
      const seg = parts[i];
      if (!node.dirs.has(seg)) {
        const childPath = node.path ? node.path + '/' + seg : seg;
        node.dirs.set(seg, { name: seg, path: childPath, dirs: new Map(), items: [] });
      }
      node = node.dirs.get(seg);
    }
    node.items.push(item);
  });
  renderGeoFolderNode(root, container, depth, group.key);
}

function renderGeoFolderNode(node, container, depth, fileKey) {
  node.dirs.forEach(function (dir, name) {
    const body = document.createElement('div');
    body.className = 'place-folder-body';
    const collapseKey = 'kml:' + fileKey + ':' + dir.path;
    body.hidden = isCollapsed(collapseKey);
    renderGeoFolderNode(dir, body, depth + 1, fileKey);
    container.appendChild(renderGeoFolderRow(dir, body, collapseKey, depth, fileKey));
    container.appendChild(body);
  });
  node.items.forEach(function (item) { renderGeoItemRow(item, container, depth); });
}

function renderGeoFolderRow(dir, body, collapseKey, depth, fileKey) {
  const row = document.createElement('div');
  row.className = 'place-folder-row';
  row.style.paddingLeft = (depth * 12 + 4) + 'px';

  const toggle = document.createElement('button');
  toggle.type = 'button';
  toggle.className = 'place-toggle';
  const caret = document.createElement('span');
  caret.className = 'place-toggle-caret';
  const label = document.createElement('span');
  label.className = 'place-toggle-name';
  label.textContent = dir.name;
  label.title = dir.path;
  toggle.appendChild(caret);
  toggle.appendChild(label);
  function paintToggle() {
    caret.textContent = body.hidden ? '▶' : '▼';
    toggle.title = (body.hidden ? '展开' : '收起') + '「' + dir.name + '」';
    toggle.setAttribute('aria-expanded', body.hidden ? 'false' : 'true');
  }
  toggle.addEventListener('click', function (ev) {
    ev.stopPropagation();
    body.hidden = !body.hidden;
    setCollapsed(collapseKey, body.hidden);
    paintToggle();
  });
  paintToggle();
  row.appendChild(toggle);

  const group = { items: GEO_ITEMS.filter(function (item) {
    if (geoItemKey(item) !== fileKey) return false;
    const f = String(item.kmlFolder || '');
    return f === dir.path || f.indexOf(dir.path + '/') === 0;
  }) };
  row.appendChild(makeGeoCheck(geoItemVisibleInFolder(group, dir.path),
    '勾选显示、取消隐藏「' + dir.name + '」整组地图项', function (visible) {
      GEO_ITEMS.forEach(function (item) {
        if (geoItemKey(item) !== fileKey) return;
        const f = String(item.kmlFolder || '');
        if (f === dir.path || f.indexOf(dir.path + '/') === 0) item.visible = visible;
      });
      postToFrame({ type: 'photonmap:geo-control', action: 'folder-visibility',
                    owner: fileKey, folder: dir.path, visible: visible });
      renderGeoItems(GEO_ITEMS);
    }));
  return row;
}

function renderGeoItemRow(item, container, depth) {
  const hit = document.createElement('div');
  hit.className = 'place-hit geo-item-row';
  hit.style.paddingLeft = (depth * 12 + 20) + 'px';
  hit.appendChild(makeGeoCheck(item.visible !== false,
    '勾选显示、取消隐藏「' + (item.name || '未命名') + '」', function (visible) {
      item.visible = visible;
      postToFrame({ type: 'photonmap:geo-control', action: 'visibility',
                    id: item.id, visible: visible });
      renderGeoItems(GEO_ITEMS);
    }));
  const label = document.createElement('span');
  label.className = 'geo-item-name';
  label.textContent = item.name || '（未命名）';
  label.title = item.name ? '跳到此处：' + item.name : '跳到此处';
  label.addEventListener('click', function () {
    gotoPoint(Number(item.lat), Number(item.lon), 16);
  });
  hit.appendChild(label);
  container.appendChild(hit);
}

/* ---------------- 导入 ---------------- */

const GEO_SUFFIX = /\.(kml|kmz|gpx|geojson|json)$/i;

function readFileBase64(file) {
  return new Promise(function (resolve, reject) {
    const reader = new FileReader();
    reader.onload = function () {
      const text = String(reader.result || '');
      const comma = text.indexOf(',');
      resolve(comma >= 0 ? text.slice(comma + 1) : '');
    };
    reader.onerror = function () { reject(reader.error || new Error('读取文件失败')); };
    reader.readAsDataURL(file);
  });
}

/* 导入的文件送到服务端存成副本并登记。浏览器出于隐私不给出绝对路径，
   不落库就谈不上重启后还在，也删不掉。 */
async function importGeoFiles(items, fit) {
  if (!items.length) return null;
  const payload = [];
  for (const item of items) {
    payload.push({
      name: item.name,
      rel: item.rel,
      folder: item.folder || '',
      data: await readFileBase64(item.file)
    });
  }
  const res = await fetch('/api/geofiles/upload', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ session: SESSION, files: payload })
  });
  if (!res.ok) throw new Error('HTTP ' + res.status);
  const data = await res.json();
  await loadGeoFiles({ fit: !!fit });
  return data;
}

function reportImport(data) {
  if (!data) return;
  const skipped = (data.skipped || []).length;
  let text = '已导入 ' + (data.added || 0) + ' 个地理文件（存在服务端，重启后仍在）';
  if (skipped) text += '，跳过 ' + skipped + ' 个不支持的文件';
  alert(text);
}

/* 地图左上角「导入」按钮选好的文件，由地图页递过来（文件本体随消息一起过来，
   相对路径单独带上 —— postMessage 的结构化克隆不保留 webkitRelativePath）。
   入库与登记仍由这一侧做：注册表在服务端，地图那边只负责画。 */
async function importPickedFiles(picked) {
  const list = Array.isArray(picked) ? picked : [];
  const usable = list.filter(function (item) {
    if (!item || !item.file) return false;
    return GEO_SUFFIX.test(item.name || item.file.name || '');
  });
  if (!usable.length) {
    if (list.length) alert('选中的不是地理文件（支持 KML / KMZ / GPX / GeoJSON）');
    return;
  }
  const items = usable.map(function (item) {
    const name = item.name || item.file.name;
    /* 选文件夹时 rel 是「文件夹/子目录/文件」，第一段就是分组用的文件夹名；
       直接选文件时 rel 就是文件名，不分组。 */
    const rel = item.rel || name;
    const parts = rel.split('/');
    return {
      name: name,
      rel: rel,
      folder: parts.length > 1 ? parts[0] : '',
      file: item.file
    };
  });
  try {
    reportImport(await importGeoFiles(items, true));
  } catch (err) {
    alert('导入失败：' + err.message);
  }
}

/* 主地图上把单张照片拖到新位置后点「保存」：
   先拿一次性令牌再写入，结果回给地图页决定收起还是恢复原位置。 */
async function saveDraggedPhoto(msg) {
  const reply = function (ok, error) {
    if (!frame.contentWindow) return;
    frame.contentWindow.postMessage(
      { type: 'photonmap:move-result', ok: ok, key: msg.key, error: error || '' }, '*'
    );
  };
  try {
    const opened = await fetch('/api/locate/open', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key: msg.key, session: SESSION })
    });
    if (!opened.ok) throw new Error('HTTP ' + opened.status);
    const token = (await opened.json()).token;
    const res = await fetch('/api/locate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        key: msg.key,
        lat: msg.lat,
        lon: msg.lon,
        system: msg.system || 'wgs84',
        session: SESSION,
        token: token,
        write_exif: writeExif
      })
    });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const chosen = PhotoMap.coord.convert(
      msg.lat, msg.lon, 'wgs84', msg.system || 'wgs84'
    );
    rememberLocatePoint(chosen.lat, chosen.lon);
    reply(true);
    version = -1;
    await refreshNow();
  } catch (err) {
    reply(false, err.message);
  }
}

async function geoSearch() {
  const query = geoInput.value.trim();
  if (!query) return;
  geoResults.innerHTML = '<div class="hint">正在搜索…</div>';
  let data;
  try {
    /* 带上当前视野中心：同名地点按距离排优先级 */
    const view = await askMapView(600);
    let url = '/api/geocode?q=' + encodeURIComponent(query) +
              '&engine=' + encodeURIComponent(currentEngine);
    if (view) {
      const wgs = PhotoMap.coord.convert(view.lat, view.lon, 'wgs84', view.system || 'wgs84');
      url += '&lat=' + wgs.lat.toFixed(6) + '&lon=' + wgs.lon.toFixed(6);
    }
    const res = await fetch(url);
    data = await res.json();
  } catch (err) {
    geoResults.innerHTML = '<div class="hint">搜索失败：' + PhotoMap.esc(err.message) + '</div>';
    return;
  }
  const hits = (data && data.results) || [];
  if (!hits.length) {
    geoResults.innerHTML =
      '<div class="hint">没找到「' + PhotoMap.esc(query) + '」，换个说法试试</div>';
    return;
  }
  geoResults.innerHTML = '';
  hits.forEach(function (item) {
    const row = document.createElement('div');
    row.className = 'geo-hit';
    row.innerHTML =
      '<div class="nm">' + PhotoMap.esc(item.label) + '</div>' +
      '<div class="hint">' + PhotoMap.esc(item.detail || '') + '</div>';
    /* 选中后收起结果，别一直挂在那里 */
    row.addEventListener('click', function () {
      geoResults.innerHTML = '';
      gotoPoint(item.lat, item.lon);
    });
    geoResults.appendChild(row);
  });
}

document.getElementById('geo-search-go').addEventListener('click', geoSearch);
geoInput.addEventListener('keydown', function (event) {
  if (event.key === 'Enter') {
    event.preventDefault();
    geoSearch();
  }
});

/* ---------------------------------------------------------------- 侧栏 */

/* 已定位照片按文件夹分组。分组默认收起，展开状态记在本地：
   列表每次轮询都会重画，不记住的话用户刚点开的文件夹又合上了。 */
const OPEN_FOLDER_KEY = 'photonmap:open-photo-folders';
let OPEN_FOLDERS = loadOpenFolders();

function loadOpenFolders() {
  try {
    const raw = localStorage.getItem(OPEN_FOLDER_KEY);
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed.map(String) : [];
  } catch (err) {
    return [];
  }
}

function isOpenFolder(name) {
  return OPEN_FOLDERS.indexOf(name) >= 0;
}

function setOpenFolder(name, open) {
  const index = OPEN_FOLDERS.indexOf(name);
  if (open && index < 0) OPEN_FOLDERS.push(name);
  if (!open && index >= 0) OPEN_FOLDERS.splice(index, 1);
  try {
    localStorage.setItem(OPEN_FOLDER_KEY, JSON.stringify(OPEN_FOLDERS));
  } catch (err) {
    /* 隐私模式下写不了，忽略即可：只是便利功能 */
  }
}

/* 所有照片文件夹再收进一个一级折叠块。
   实测一台机器上就有两百多个文件夹，全平铺出来侧栏根本没法看：
   点开一级块才列出各个文件夹，再点某个文件夹才看到里面的照片。 */
const GROUPS_KEY = 'photonmap:open-photo-groups';

function loadGroupsOpen() {
  try {
    return localStorage.getItem(GROUPS_KEY) === '1';
  } catch (err) {
    return false;
  }
}

function setGroupsOpen(open) {
  try {
    localStorage.setItem(GROUPS_KEY, open ? '1' : '0');
  } catch (err) {
    /* 同上，写不了就当没记住 */
  }
}

/* ------------------------------------------------------------------
 * 轨迹播放
 *
 * 按拍摄时间依次走过每一张照片。地图 iframe 那边负责移动地图与显示照片，
 * 这边只负责发起与停止 —— 两边用 postMessage 通信。
 * ------------------------------------------------------------------ */

/* 能参与播放的照片：既有坐标又有拍摄时间。 */
/* ---------------------------------------------------------------- 海拔与轨迹统计 */

/* 海拔统计：只在有海拔数据的照片上算。
   相机不写 GPS 海拔是很常见的（尤其手机网络定位的照片），
   所以「有多少张没有海拔」本身也是有用的信息。 */
function altitudeStats(photos) {
  const values = [];
  /* raw 只收「有海拔且有拍摄时间」的照片：
     爬升/下降是沿着时间走的，没有拍摄时间的照片排在哪里都是随意的
     （服务端把没时间的排在最后），把它们算进去会算出假的高差。 */
  const raw = [];
  let missing = 0;
  (photos || []).forEach(function (p) {
    /* null/undefined 要先单独排掉：Number(null) 是 0 而不是 NaN，
       直接 Number() 会把「没有海拔」当成「海拔 0 米」，
       把最低海拔拉下来。 */
    if (p.altitude === null || p.altitude === undefined || p.altitude === '') {
      missing += 1;
      return;
    }
    const alt = Number(p.altitude);
    if (!isFinite(alt)) {
      missing += 1;
      return;
    }
    values.push(alt);
    if (parseTakenAt(p.taken_at) !== null) raw.push(alt);
  });
  if (!values.length) {
    return { count: 0, missing: missing, min: null, max: null, avg: null, gain: null, loss: null };
  }
  const sum = values.reduce(function (acc, v) { return acc + v; }, 0);
  /* 爬升与下降按**原始顺序**（照片在列表里的顺序 = 拍摄时间顺序）算，
     不能按高度排序后再算 —— 排完序高度只增不减，下降就没了。
     「先爬到 800 再下到 100」应该是爬升 700、下降 700，
     而不是净高差 100：这才是「走了多少山路」的意思。 */
  let gain = 0;
  let loss = 0;
  for (let i = 1; i < raw.length; i += 1) {
    const diff = raw[i] - raw[i - 1];
    if (diff > 0) gain += diff;
    else loss -= diff;
  }
  const sorted = values.slice().sort(function (a, b) { return a - b; });
  return {
    count: values.length,
    missing: missing,
    min: sorted[0],
    max: sorted[sorted.length - 1],
    avg: sum / values.length,
    gain: gain,
    loss: loss
  };
}

/* 两点间的球面距离（米）。大圆距离，够用了。
   放在这儿是因为轨迹统计要用它，而统计函数得和别的代码段
   一起被测试抽出来 —— 放在段外的话单测里会找不到这个函数。 */
function distanceM(lat1, lon1, lat2, lon2) {
  const rad = Math.PI / 180;
  const dLat = (lat2 - lat1) * rad;
  const dLon = (lon2 - lon1) * rad;
  const a = Math.sin(dLat / 2) * Math.sin(dLat / 2) +
    Math.cos(lat1 * rad) * Math.cos(lat2 * rad) * Math.sin(dLon / 2) * Math.sin(dLon / 2);
  return 6371000 * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
}

/* 把 "YYYY-MM-DD HH:MM:SS" 解析成毫秒时间戳。
   没有时间的照片返回 null —— EXIF 里没有拍摄时间很常见。 */
function parseTakenAt(text) {
  if (!text) return null;
  const stamp = Date.parse(String(text).replace(' ', 'T'));
  return isFinite(stamp) ? stamp : null;
}

/* 轨迹统计：总里程、时间跨度、拍摄时长。
   photos 要按拍摄时间排好序（服务端的行本来就是这个顺序）。 */
function trackStats(photos) {
  const points = [];
  (photos || []).forEach(function (p) {
    const lat = Number(p.lat);
    const lon = Number(p.lon);
    const time = parseTakenAt(p.taken_at);
    if (!isFinite(lat) || !isFinite(lon) || time === null) return;
    points.push({ lat: lat, lon: lon, time: time });
  });
  if (!points.length) {
    return { count: 0, distanceKm: 0, spanDays: 0, durationHours: 0, first: null, last: null };
  }
  points.sort(function (a, b) { return a.time - b.time; });
  let meters = 0;
  for (let i = 1; i < points.length; i += 1) {
    meters += distanceM(points[i - 1].lat, points[i - 1].lon, points[i].lat, points[i].lon);
  }
  const first = points[0].time;
  const last = points[points.length - 1].time;
  return {
    count: points.length,
    distanceKm: meters / 1000,
    spanDays: (last - first) / 86400000,
    durationHours: (last - first) / 3600000,
    first: first,
    last: last
  };
}

/* 数字格式化：带单位，保留合适的小数位。
   空的/无效的值统一显示成「—」，别显示 "NaN m"。 */
function formatMetric(value, unit, digits) {
  if (value === null || value === undefined || !isFinite(value)) return '—';
  return Number(value).toFixed(digits) + (unit ? ' ' + unit : '');
}

/* 距离：米以下显示米，之上显示公里 */
function formatDistance(km) {
  if (!isFinite(km)) return '—';
  if (km < 1) return Math.round(km * 1000) + ' m';
  if (km < 100) return km.toFixed(2) + ' km';
  return Math.round(km) + ' km';
}

/* 时长：按跨度给不同的精度 —— 几分钟和几十天不该用同一个格式 */
function formatDuration(hours) {
  if (!isFinite(hours) || hours <= 0) return '—';
  if (hours < 1) return Math.round(hours * 60) + ' 分钟';
  if (hours < 48) return hours.toFixed(1) + ' 小时';
  return (hours / 24).toFixed(1) + ' 天';
}

/* 天数：说「跨了几天」比说「多少小时」直观 */
function formatSpan(days) {
  if (!isFinite(days) || days <= 0) return '—';
  if (days < 1) return Math.round(days * 24) + ' 小时';
  return days.toFixed(days < 10 ? 1 : 0) + ' 天';
}

/* 把统计结果填进面板。photos 是已定位的照片（未筛选的全局集合）。 */
function renderStats(photos) {
  const alt = altitudeStats(photos);
  const track = trackStats(photos);

  const set = function (id, text) {
    const el = document.getElementById(id);
    if (el) el.textContent = text;
  };

  /* 没有任何可用的点时显示「—」而不是「0 m」：
     「没有数据」和「里程真的是 0」是两回事，别混。 */
  const hasTrack = track.count > 0;
  set('stat-distance', hasTrack ? formatDistance(track.distanceKm) : '—');
  set('stat-span', hasTrack ? formatSpan(track.spanDays) : '—');
  set('stat-duration', hasTrack ? formatDuration(track.durationHours) : '—');

  set('stat-alt-max', formatMetric(alt.max, 'm', 1));
  set('stat-alt-min', formatMetric(alt.min, 'm', 1));
  set('stat-alt-avg', formatMetric(alt.avg, 'm', 1));
  set('stat-alt-gain', formatMetric(alt.gain, 'm', 0));

  /* 没海拔数据时说明原因，而不是留一堆「—」让人猜 */
  const altGroup = document.getElementById('stats-altitude');
  if (altGroup) altGroup.hidden = alt.count === 0;

  const note = document.getElementById('stats-note');
  if (note) {
    const notes = [];
    if (alt.count === 0) {
      notes.push('这些照片的 EXIF 里没有海拔数据，无法统计海拔。');
    } else if (alt.missing > 0) {
      /* 说清「只影响海拔那一组」，免得看着像整份统计都不可信 */
      notes.push('海拔统计基于 ' + alt.count + ' 张有海拔数据的照片，其余 '
        + alt.missing + ' 张未计入。');
    }
    if (track.count === 0) {
      notes.push('缺少拍摄时间，无法计算轨迹里程。');
    }
    note.textContent = notes.join(' ');
    note.hidden = notes.length === 0;
  }
}

/* ---------------------------------------------------------------- 按文件名筛选 */

/* 当前筛选词（空串 = 不筛选）。放在模块级，renderLists 直接读它。 */
let photoQuery = '';

/* 去掉扩展名，只留文件名主干。
   用户输入「海」要能命中「海边.jpg」，但不该被扩展名里的字母干扰
   （比如 ".jpeg" 里的 e 反而会命中一大片）。 */
function photoStem(name) {
  if (!name) return '';
  const text = String(name);
  const dot = text.lastIndexOf('.');
  /* 点在开头或结尾都不算扩展名（如 ".gitignore"、无扩展名的 "照片"） */
  if (dot <= 0 || dot === text.length - 1) return text;
  return text.slice(0, dot);
}

/* 把筛选词拆成若干段，全部都要命中（AND）。
   这样 "青岛 海" 能同时命中 "青岛海边.jpg"，
   而不是一个词命中就放过。 */
function queryTerms(query) {
  return String(query || '')
    .toLowerCase()
    .split(/\s+/)
    .filter(function (t) { return t.length > 0; });
}

/* 判断一条照片是否命中筛选词。
   比文件名，也比照片的文件夹名 —— 用户记得「在青岛那个文件夹里」时有用。 */
function matchesQuery(photo, terms) {
  if (!terms.length) return true;
  if (!photo) return false;
  const haystack = (
    photoStem(photo.name) + ' ' + (photo.folder || '')
  ).toLowerCase();
  return terms.every(function (term) {
    return haystack.indexOf(term) !== -1;
  });
}

/* 按筛选词过滤一组照片 */
function filterPhotos(photos, terms) {
  if (!terms.length) return photos;
  return photos.filter(function (p) { return matchesQuery(p, terms); });
}

/* 重复照片的折叠。
 *
 * 服务端按图像指纹把「同一张图」的多份副本标出来了（dup_of 指向代表行），
 * 侧栏默认把副本收起来，只留一条并标出「还有 N 份重复」。
 *
 * 为什么这是纯前端的事：显示重复与否是**显示偏好**，不是数据问题。
 * 服务端已经算好了分组，前端只决定显不显示 —— 用户随时能切，
 * 不该为了换个显示方式去让服务端重算整个库。
 */
let showDuplicates = false;

/* 读回上次的偏好（纯显示偏好，存本地就够了） */
try {
  showDuplicates = localStorage.getItem('photonmap.showDuplicates') === '1';
} catch (err) {
  /* 隐私模式下 localStorage 可能不可读：用默认值 */
}

function isDuplicate(row) {
  return !!(row && row.dup_of);
}

/* 把一组行分成「代表」与「副本」。
   副本要挂在代表身上（dup_of），代表行没有 dup_of。 */
function splitDuplicates(rows) {
  const representatives = [];
  const copiesByRepresentative = new Map();
  rows.forEach(function (row) {
    if (isDuplicate(row)) {
      const owner = row.dup_of;
      if (!copiesByRepresentative.has(owner)) copiesByRepresentative.set(owner, []);
      copiesByRepresentative.get(owner).push(row);
      return;
    }
    representatives.push(row);
  });
  return { representatives: representatives, copies: copiesByRepresentative };
}

/* 代表行上的副本数：服务端给了 dup_count 就用它，
   没给（比如从旧缓存来的）就现数一遍。 */
function duplicateCount(row, copiesByRepresentative) {
  if (typeof row.dup_count === 'number' && row.dup_count > 0) return row.dup_count;
  const list = copiesByRepresentative.get(row.key);
  return list ? list.length : 0;
}

/* 设置筛选词。只改值，不重画 —— 重画由调用方决定。
   分开是有意的：设置筛选词可能连着改好几处状态
   （清空按钮的显隐、列表重画），揉在一起会重复渲染。 */
function setQuery(value) {
  photoQuery = String(value || '');
}

function tourablePhotos() {
  return PHOTOS.filter(function (p) {
    return typeof p.lat === 'number' && typeof p.lon === 'number'
      && isFinite(p.lat) && isFinite(p.lon)
      && !!p.taken_at;
  });
}

let tourActive = false;

function startTour() {
  const photos = tourablePhotos();
  if (!photos.length) {
    PhotoMap.toast('没有可播放的照片（需要坐标与拍摄时间）');
    return;
  }
  tourActive = true;
  /* 照片列表变了就停掉：正在放的照片可能已经不存在了 */
  postToFrame({ type: 'photonmap:tour-start', photos: photos });
}

function stopTour() {
  tourActive = false;
  postToFrame({ type: 'photonmap:tour-stop' });
}

document.getElementById('tour-start').addEventListener('click', function () {
  if (tourActive) stopTour();
  else startTour();
});

/* ---------------------------------------------------------------- 拍摄时间轴滑块 */

/* 滑块按拍摄时间走，顺序要和地图侧 TourPlayer.setPhotos() 一致 ——
   那边按 taken_at 字符串字典序排，这里照做。两边顺序若不一致，
   滑块指的「第 3 张」和地图上停的「第 3 张」会对不上。 */
function timelinePhotos() {
  return tourablePhotos().slice().sort(function (a, b) {
    const ta = String(a.taken_at || '');
    const tb = String(b.taken_at || '');
    if (ta === tb) return 0;
    return ta < tb ? -1 : 1;
  });
}

let timelineIndex = 0;

/* 照片列表变化后刷新滑块范围与当前显示。
   有可播放照片才露出滑块；否则藏起来，别留一条拖不动的空槽。 */
function renderTimeline() {
  const box = document.getElementById('timeline');
  const slider = document.getElementById('timeline-slider');
  const photos = timelinePhotos();
  box.hidden = photos.length === 0;
  if (!photos.length) {
    timelineIndex = 0;
    updateTimelineLabel();
    return;
  }
  /* 列表可能变短，夹回合法范围 */
  if (timelineIndex >= photos.length) timelineIndex = photos.length - 1;
  if (timelineIndex < 0) timelineIndex = 0;
  slider.max = String(photos.length - 1);
  slider.value = String(timelineIndex);
  updateTimelineLabel();
}

function updateTimelineLabel() {
  const photos = timelinePhotos();
  const date = document.getElementById('timeline-date');
  const count = document.getElementById('timeline-count');
  const reset = document.getElementById('timeline-reset');
  if (!photos.length) {
    date.textContent = '—';
    count.textContent = '0 / 0';
    reset.hidden = true;
    return;
  }
  const photo = photos[timelineIndex];
  /* ISO 字符串按字典序排，显示时把 T 换回空格并截到秒 */
  date.textContent = String(photo.taken_at || '').replace('T', ' ').slice(0, 19);
  count.textContent = (timelineIndex + 1) + ' / ' + photos.length;
  reset.hidden = timelineIndex === 0;
}

/* 拖到某一张：停掉自动播放，让地图移到那张照片并显示。 */
function seekTimeline(index) {
  const photos = timelinePhotos();
  if (!photos.length) return;
  if (tourActive) stopTour();
  timelineIndex = Math.max(0, Math.min(Number(index) || 0, photos.length - 1));
  document.getElementById('timeline-slider').value = String(timelineIndex);
  updateTimelineLabel();
  postToFrame({ type: 'photonmap:tour-seek', photos: photos, index: timelineIndex });
}

document.getElementById('timeline-slider').addEventListener('input', function () {
  seekTimeline(this.value);
});
document.getElementById('timeline-reset').addEventListener('click', function () {
  seekTimeline(0);
});

function renderLists() {
  const list = document.getElementById('list');
  const pendingList = document.getElementById('pending-list');

  /* 筛选词生效时只显示命中的照片。
     地图侧的标记不受影响 —— 地图是独立 iframe、自己从 /api/photos 拉数据，
     这里筛的是侧栏列表，两边本来就该解耦。 */
  const terms = queryTerms(photoQuery);
  const shownPhotos = filterPhotos(PHOTOS, terms);
  const shownPending = filterPhotos(PENDING, terms);
  const filtering = terms.length > 0;

  /* **筛选态下斜杠两边必须是纯数字**：e2e 断言
     ``/\\d+\\s*\\/\\s*\\d+/``（tools/e2e_photo_search.mjs）——
     「3 张照片 / 8 张照片」匹配不上，描述要放到斜杠外面。 */
  if (filtering) {
    /* 筛选态：斜杠两边必须是纯数字（e2e 断言 /\\d+\\s*\\/\\s*\\d+/），
       所以这里用「命中/总数」，照片与视频的拆分放在后面。 */
    const c1 = splitCount(shownPhotos);
    const c0 = splitCount(PHOTOS);
    const kinds = [];
    if (c0.photos) kinds.push(c1.photos + ' / ' + c0.photos + ' 张照片');
    if (c0.videos) kinds.push(c1.videos + ' / ' + c0.videos + ' 个视频');
    document.getElementById('count').textContent =
      '筛选出 ' + (kinds.length ? kinds.join('、') : '0 张') + '已定位，'
      + shownPending.length + ' / ' + PENDING.length + ' 张待确认';
  } else {
    document.getElementById('count').textContent =
      '已定位 ' + describeMedia(PHOTOS) + '，待确认 ' + describeMedia(PENDING);
  }

  document.getElementById('pending-head').hidden = shownPending.length === 0;
  document.getElementById('pending-count').textContent = String(shownPending.length);
  ['pending-pick-all', 'pending-same', 'pending-assign'].forEach(function (id) {
    document.getElementById(id).hidden = shownPending.length === 0;
  });
  document.getElementById('pending-pick-all').textContent = '全选';
  /* 「显示重复」按钮只在真有重复副本时才出现。
     计数显示的是**实际列出来的条数**（折叠后少了副本），
     但待确认总数仍按真实数算 —— 用户要知道自己有多少事要办。 */
  const hasDuplicates = shownPending.some(isDuplicate) || shownPhotos.some(isDuplicate);
  const dupButton = document.getElementById('show-duplicates');
  dupButton.hidden = !hasDuplicates;
  dupButton.textContent = showDuplicates ? '隐藏重复' : '显示重复';
  dupButton.classList.toggle('on', showDuplicates);
  document.getElementById('located-head').hidden = shownPhotos.length === 0;
  document.getElementById('located-count').textContent = String(shownPhotos.length);
  /* 播放按钮只在「有照片既有坐标又有拍摄时间」时才出现：
     没有时间的排不出先后，没坐标的走不过去。 */
  document.getElementById('tour-start').hidden = !tourablePhotos().length;
  /* 时间轴滑块跟着照片列表走 —— 新增/删除/改时间都要刷新范围 */
  renderTimeline();

  pendingList.innerHTML = '';
  /* 攒进文档片段最后一次性挂上：逐条 appendChild 会让浏览器反复重排 */
  const pendingFragment = document.createDocumentFragment();
  /* 重复照片折叠：副本默认收起来，代表行标出「还有 N 份」。
     用户点「显示重复」后全部铺开。 */
  const pendingSplit = splitDuplicates(shownPending);
  const pendingCopies = pendingSplit.copies;
  const pendingShown = showDuplicates
    ? shownPending
    : pendingSplit.representatives;
  pendingShown.forEach(function (photo) {
    const row = document.createElement('div');
    row.className = 'pending';
    row.dataset.key = photo.key;
    const candidate = photo.candidate;
    /* 代表行标出还有几份副本 —— 用户知道东西没丢，只是不重复列了 */
    const dupCount = duplicateCount(photo, pendingCopies);
    if (dupCount > 0) {
      row.classList.add('has-dups');
    }
    /* 用 DOM 而不是拼 HTML 字符串：文本不用再转义，也省掉每条一次解析 */
    const pick = document.createElement('input');
    pick.type = 'checkbox';
    pick.className = 'pick';
    pick.title = '勾选后可批量处理';
    row.appendChild(pick);
    const img = document.createElement('img');
    img.loading = 'lazy';
    img.decoding = 'async';
    img.alt = '';
    /* 没有缩略图时不设 src，但保留元素占位，布局才不会跳。
     * **视频抽不出帧时要显出这是个视频** —— 空白方块看不出是什么，
     * 用户会以为是加载坏了。给个占位类，用 CSS 画播放三角。 */
    if (photo.thumb) {
      img.src = photo.thumb;
    } else if (photo.kind === 'video') {
      img.className = 'video-placeholder';
      img.title = '视频（暂时取不到封面）';
    }
    row.appendChild(img);
    const body = document.createElement('div');
    const nm = document.createElement('div');
    nm.className = 'nm';
    nm.textContent = photo.name;
    body.appendChild(nm);
    /* 依据分两行显示（2026-12-19）：
       第一行「依据类型 · 置信度」，第二行「来自哪张照片」。
       原来挤成一行「候选：很可能（来自 XXX·时间插值）」，
       依据类型埋在括号末尾，扫一眼看不出这位置靠不靠谱。
       这里用 DOM 拼，文本天然免转义。 */
    /* 「还有 N 份重复」**独立于有没有候选**，而且要放在这一行的**第一个**
       hint 位置。
       以前这半句是拼在依据摘要后面的（所以与候选绑在一起），
       2026-12-19 拆分依据显示时如果把它留在候选分支里，
       「没有候选的行」就丢掉这句提示了（e2e_dup_copies 抓到了这个）。
       放在最前面还有个好处：行里第一个 hint 就是「还有几份副本」，
       与改动前「扫一眼就能看到副本数」的观感一致。 */
    if (dupCount > 0) {
      const dupEl = document.createElement('div');
      dupEl.className = 'hint cand-detail';
      dupEl.textContent = '还有 ' + dupCount + ' 份重复';
      body.appendChild(dupEl);
    }
    if (candidate) {
      const head = document.createElement('div');
      head.className = 'hint cand-head';
      const kind = document.createElement('span');
      const tier = PhotoMap.candidateTier ? PhotoMap.candidateTier(candidate.kind) : 'medium';
      kind.className = 'cand-kind tier-' + tier;
      kind.textContent = candidate.kind_label || candidate.kind || '推断位置';
      const conf = document.createElement('span');
      conf.className = 'cand-conf';
      conf.textContent = candidate.confidence || '';
      head.appendChild(kind);
      head.appendChild(conf);
      body.appendChild(head);
      const detail = document.createElement('div');
      detail.className = 'hint cand-detail';
      detail.textContent = '来自 ' + (candidate.source_name || '');
      body.appendChild(detail);
    } else {
      const hintEl = document.createElement('div');
      hintEl.className = 'hint';
      hintEl.textContent = '没有可推断的候选位置，请直接在地图上标出';
      body.appendChild(hintEl);
    }
    row.appendChild(body);
    /* 勾选框只管选择，不要顺带打开定位浮层 */
    pick.addEventListener('click', function (event) {
      event.stopPropagation();
    });
    row.addEventListener('click', function () { openLocate(photo.key); });
    pendingFragment.appendChild(row);
  });
  pendingList.appendChild(pendingFragment);

  /* 已定位照片按文件夹分组，最外层再收进一个一级折叠块。
     实测两三百个文件夹，全平铺出来侧栏没法看：
     先点开「文件夹」这一级，才列出各个文件夹，再点某个才看到照片。 */
  list.innerHTML = '';
  const groups = new Map();
  /* 已定位的重复照片也折叠：同一张图的多个副本不必都占一行 */
  const locatedSplit = splitDuplicates(shownPhotos);
  const locatedShown = showDuplicates
    ? shownPhotos
    : locatedSplit.representatives;
  locatedShown.forEach(function (photo) {
    const folder = photo.folder || '（根目录）';
    if (!groups.has(folder)) groups.set(folder, []);
    /* 只存照片本身：下标由各分组内的位置决定，
       全局下标在筛选后会变，存下来反而会指错照片。 */
    groups.get(folder).push(photo);
  });

  const groupBox = document.createElement('details');
  groupBox.className = 'photo-groups';
  const groupSummary = document.createElement('summary');
  groupSummary.textContent = '文件夹（' + groups.size + ' 个）';
  groupSummary.title = '按文件夹查看照片';
  groupBox.appendChild(groupSummary);
  const groupBody = document.createElement('div');
  groupBody.className = 'photo-groups-items';
  groupBox.appendChild(groupBody);

  /* 一级块没展开时连文件夹节点都不建：
     两百多个 <details> 建出来也是白建，看都看不到。 */
  function fillGroups() {
    if (groupBody.childElementCount) return;
    const groupFragment = document.createDocumentFragment();
    groups.forEach(function (items, folder) {
      const details = document.createElement('details');
      details.className = 'photo-folder';
      const summary = document.createElement('summary');
      /* 文件夹里照片和视频都有，分开数 */
      summary.textContent = folder + '（' + describeMedia(items) + '）';
      summary.title = folder;
      details.appendChild(summary);
      const inner = document.createElement('div');
      inner.className = 'photo-folder-items';
      details.appendChild(inner);

      /* 分组收起时不建里面的照片节点：几千张照片全建出来，
         侧栏又长又卡，而用户多数时候只想看文件夹名字。 */
      function fillItems() {
        if (inner.childElementCount) return;
        PhotoMap.renderList(inner, items, function (i) {
          /* i 是分组内的下标：items 里装的就是照片本身 */
          const photo = items[i];
          if (!photo) return;
          const wgs = PhotoMap.coord.convert(photo.lat, photo.lon, 'wgs84', PHOTO_SYSTEM);
          gotoPoint(wgs.lat, wgs.lon, 17);
        }, function (i, photo) {
          /* 已定位的照片也能随时改位置 */
          openLocate(photo.key);
        });
      }

      details.open = isOpenFolder(folder);
      /* 筛选时强制展开命中的文件夹：用户输入关键词是为了「看到结果」，
         折叠着等于没筛。筛选后剩下的照片通常不多，建 DOM 的开销可控。
         不筛选时仍按记住的状态折叠 —— 几百个文件夹全展开会卡。 */
      if (filtering) details.open = true;
      if (details.open) fillItems();
      details.addEventListener('toggle', function () {
        /* 筛选期间的展开状态是临时的，不写回本地：
         否则清掉筛选后用户会莫名其妙看到一堆文件夹全开着。 */
        if (!filtering) setOpenFolder(folder, details.open);
        if (details.open) fillItems();
      });
      groupFragment.appendChild(details);
    });
    groupBody.appendChild(groupFragment);
  }

  groupBox.open = loadGroupsOpen();
  /* 筛选时把一级块也展开：不然连文件夹都看不到 */
  if (filtering) groupBox.open = true;
  if (groupBox.open) fillGroups();
  groupBox.addEventListener('toggle', function () {
    /* 同上：筛选期间的展开是临时的，不该改掉用户记住的状态 */
    if (!filtering) setGroupsOpen(groupBox.open);
    if (groupBox.open) fillGroups();
  });
  list.appendChild(groupBox);

  /* 统计面板跟着数据一起更新。
     用的是全部照片而不是筛选后的：统计是全局概览，
     筛选只是浏览手段，不该让「总里程」随筛选词变。 */
  renderStats(PHOTOS);
}

/* ---------------------------------------------------------------- 按文件名筛选：交互 */

/* 输入即筛选，不用按回车 —— 照片列表就在旁边，打字就能看到结果。 */
const photoSearchInput = document.getElementById('photo-search');
const photoSearchClear = document.getElementById('photo-search-clear');

function applyPhotoQuery(value) {
  setQuery(value);
  const clearBtn = document.getElementById('photo-search-clear');
  if (clearBtn) clearBtn.hidden = !String(value || '');
  renderLists();
}

if (photoSearchInput) {
  photoSearchInput.addEventListener('input', function () {
    applyPhotoQuery(this.value);
  });
  /* 回车与 Esc 的默认行为都不合适：回车会提交表单（这里没表单但会失焦），
     Esc 在 type=search 上也不总是清空。自己处理更可控。 */
  photoSearchInput.addEventListener('keydown', function (event) {
    if (event.key === 'Escape') {
      this.value = '';
      applyPhotoQuery('');
    }
  });
}

if (photoSearchClear) {
  photoSearchClear.addEventListener('click', function () {
    if (photoSearchInput) photoSearchInput.value = '';
    applyPhotoQuery('');
    if (photoSearchInput) photoSearchInput.focus();
  });
}

/* ---------------------------------------------------------------- 待确认照片批量操作 */

function checkedPendingKeys() {
  const keys = [];
  document.querySelectorAll('#pending-list .pending').forEach(function (row) {
    const box = row.querySelector('.pick');
    if (box && box.checked) keys.push(row.dataset.key);
  });
  return keys;
}

document.getElementById('pending-pick-all').addEventListener('click', function () {
  const boxes = Array.prototype.slice.call(document.querySelectorAll('#pending-list .pick'));
  if (!boxes.length) return;
  const allChecked = boxes.every(function (box) { return box.checked; });
  boxes.forEach(function (box) { box.checked = !allChecked; });
  this.textContent = allChecked ? '全选' : '取消全选';
});

/* 「显示重复」开关：只改显示，不动数据。
   偏好记在 localStorage —— 记住一次就不用每次重新勾。 */
document.getElementById('show-duplicates').addEventListener('click', function () {
  showDuplicates = !showDuplicates;
  try {
    localStorage.setItem('photonmap.showDuplicates', showDuplicates ? '1' : '0');
  } catch (err) {
    /* 隐私模式下 localStorage 可能不可写：不影响功能 */
  }
  renderLists();
});

document.getElementById('pending-same').addEventListener('click', function () {
  const keys = checkedPendingKeys();
  if (!keys.length) { alert('先勾选要处理的照片。'); return; }
  openLocateMany(keys);
});

document.getElementById('pending-assign').addEventListener('click', async function () {
  const keys = checkedPendingKeys();
  if (!keys.length) { alert('先勾选要处理的照片。'); return; }
  const button = this;
  button.disabled = true;
  try {
    await applyKeysAssign(keys);
  } catch (err) {
    alert('批量写入失败：' + err.message);
  } finally {
    button.disabled = false;
  }
});

/* ---------------------------------------------------------------- 分组批量定位 */

/* 浮层只负责挑点，写入一律走服务端的批量接口。
   批量写入要令牌：每张照片一个，服务端按 key 逐张校验。 */
async function openToken(key) {
  try {
    const res = await fetch('/api/locate/open', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key: key, session: SESSION })
    });
    if (!res.ok) return '';
    const data = await res.json();
    return data.token || '';
  } catch (err) {
    return '';
  }
}

async function openGroupTokens(groupId) {
  const res = await fetch('/api/locate/open', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ group: groupId, session: SESSION })
  });
  if (!res.ok) throw new Error('HTTP ' + res.status);
  const data = await res.json();
  return data.tokens || {};
}

/* 给一批照片一次签发令牌（整簇平移时簇里的照片既有已定位也有待确认）。 */
async function openTokens(keys) {
  const res = await fetch('/api/locate/open', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ members: keys, session: SESSION })
  });
  if (!res.ok) throw new Error('HTTP ' + res.status);
  const data = await res.json();
  return data.tokens || {};
}

async function postBatch(payload) {
  const body = {
    session: SESSION,
    system: PHOTO_SYSTEM,
    mode: payload.mode,
    write_exif: writeExif,
    items: payload.items
  };
  if (payload.target) body.target = payload.target;
  if (payload.anchor_key) body.anchor_key = payload.anchor_key;
  const res = await fetch('/api/locate/batch', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body)
  });
  if (!res.ok) throw new Error('HTTP ' + res.status);
  const data = await res.json();
  version = -1;
  await refreshNow();
  return data;
}

function reportBatch(data) {
  const written = (data.written || []).length;
  const errors = data.errors || [];
  let message = '已写入 ' + written + ' 张照片的位置';
  if (errors.length) {
    message += '，' + errors.length + ' 张没写成功：\n' +
      errors.map(function (item) { return item.key + '：' + item.error; }).join('\n');
  }
  alert(message);
}

/* 按各自候选填充：每张照片用它自己的候选位置。 */
async function tokensForKeys(keys) {
  const res = await fetch('/api/locate/open', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ members: keys, session: SESSION })
  });
  const data = await res.json();
  return data.tokens || {};
}

/* 按 key 列表套用各自候选位置（时间簇 / 合并后的地点行 / 任意勾选都走这里） */
async function applyKeysAssign(keys) {
  const tokens = await tokensForKeys(keys);
  const items = [];
  keys.forEach(function (key) {
    const photo = PENDING.find(function (p) { return p.key === key; });
    const candidate = photo && photo.candidate;
    if (!candidate || !tokens[key]) return;
    items.push({ key: key, lat: candidate.lat, lon: candidate.lon, token: tokens[key] });
  });
  if (!items.length) {
    alert('这些照片都推不出候选位置，请用「整簇同点」手动指定一个点。');
    return;
  }
  reportBatch(await postBatch({ mode: 'assign', items: items }));
}

async function applyGroupAssign(group) {
  return applyKeysAssign(group.pending_members);
}

/* 整簇钉在同一个点。 */
async function applyGroupSame(group, point) {
  const tokens = await openGroupTokens(group.id);
  const items = group.pending_members.map(function (key) {
    return { key: key, token: tokens[key] };
  });
  if (!items.length) return;
  reportBatch(await postBatch({ mode: 'same', items: items, target: point }));
}

/* 整簇平移：保留组内相对位置。
   待确认的照片本身没有位置，用它的候选位置当作平移起点。 */
async function applyGroupShift(group, point) {
  const anchorKey = group.located_members[0];
  if (!anchorKey) {
    alert('这一簇里没有已定位的照片，没法按锚点平移。');
    return;
  }
  const keys = group.members.slice();
  const tokens = await openTokens(keys);
  const items = keys.map(function (key) {
    const item = { key: key, token: tokens[key] };
    if (group.located_members.indexOf(key) < 0) {
      const photo = PENDING.find(function (p) { return p.key === key; });
      if (photo && photo.candidate) {
        item.lat = photo.candidate.lat;
        item.lon = photo.candidate.lon;
      }
    }
    return item;
  });
  reportBatch(await postBatch({
    mode: 'shift', items: items, target: point, anchor_key: anchorKey
  }));
}

function groupTitle(group) {
  if (!group.start) return '没有拍摄时间';
  if (!group.end || group.end === group.start) return group.start;
  return group.start + ' – ' + group.end;
}

/* 分簇只看时间：同一地点分开拍的几段会变成好几个簇。
   「按地点合并」把这些簇按推断坐标归并成一条，一次处理整片地方。 */
const MERGE_RADIUS_M = 300;
let mergeByPlace = false;
let GROUP_ROWS = [];
/* 用户手动把任意几段合成一组（相册之间其实在同一地点时，只有人知道） */
let MANUAL_MERGES = [];

/* 把「有待确认照片」的时间簇整理成侧栏要显示的行 */
function buildGroupRows(actionable) {
  const manualIds = {};
  MANUAL_MERGES.forEach(function (merge) {
    merge.groupIds.forEach(function (id) { manualIds[id] = true; });
  });
  const pool = actionable.filter(function (group) { return !manualIds[group.id]; });

  const rows = mergeByPlace ? buildPlaceRows(pool) : pool.map(function (group) {
    return {
      kind: 'time',
      group: group,
      groupIds: [group.id],
      members: (group.members || []).slice(),
      keys: group.pending_members || [],
      count: group.count,
      photo_count: group.photo_count || 0,
      video_count: group.video_count || 0,
      pending: group.pending_count,
      thumb: group.thumb,
      guess: group.guess,
      title: groupTitle(group),
      range: ''
    };
  });

  /* 手动合并出来的组放在最前面，方便连续处理 */
  const manualRows = [];
  MANUAL_MERGES.forEach(function (merge) {
    const groups = merge.groupIds
      .map(function (id) { return actionable.find(function (g) { return g.id === id; }); })
      .filter(Boolean);
    if (!groups.length) return;
    const row = {
      kind: 'manual',
      manual: merge,
      groups: groups,
      groupIds: merge.groupIds.slice(),
      members: [],
      keys: [],
      count: 0,
      pending: 0,
      thumb: groups[0].thumb,
      guess: groups[0].guess,
      title: '手动合并 · ' + groups.length + ' 个时间段',
      range: (groups[0].start || '') + ' – ' + (groups[groups.length - 1].end || groups[groups.length - 1].start || '')
    };
    groups.forEach(function (group) {
      row.members = row.members.concat(group.members || []);
      row.keys = row.keys.concat(group.pending_members || []);
      row.count += group.count;
      row.pending += group.pending_count;
    });
    manualRows.push(row);
  });

  return manualRows.concat(rows);
}

function buildPlaceRows(actionable) {

  /* 合并键：优先用「文件夹（相册）」——待确认照片大多没有坐标，
     同一相册基本就是同一地点；没有文件夹的再按推断坐标 300 米内归并 */
  const byFolder = {};
  const placed = [];
  const rows = [];

  function addToRow(row, group) {
    row.groups.push(group);
    row.groupIds.push(group.id);
    row.members = row.members.concat(group.members || []);
    row.keys = row.keys.concat(group.pending_members || []);
    row.count += group.count;
    row.pending += group.pending_count;
  }

  actionable.forEach(function (group) {
    const folder = (group.folder || '').trim();
    if (folder) {
      const key = folder.toLowerCase();
      if (byFolder[key]) {
        addToRow(byFolder[key], group);
        return;
      }
      const row = {
        kind: 'folder',
        folder: folder,
        groups: [group],
        groupIds: [group.id],
        members: (group.members || []).slice(),
        keys: (group.pending_members || []).slice(),
        count: group.count,
      photo_count: group.photo_count || 0,
      video_count: group.video_count || 0,
        pending: group.pending_count,
        thumb: group.thumb,
        guess: group.guess,
        title: '',
        range: ''
      };
      byFolder[key] = row;
      rows.push(row);
      return;
    }

    if (group.guess) {
      const hit = placed.find(function (row) {
        return distanceM(row.lat, row.lon, group.guess.lat, group.guess.lon) <= MERGE_RADIUS_M;
      });
      if (hit) {
        addToRow(hit, group);
        return;
      }
      const row = {
        kind: 'place',
        groups: [group],
        groupIds: [group.id],
        members: (group.members || []).slice(),
        lat: group.guess.lat,
        lon: group.guess.lon,
        keys: (group.pending_members || []).slice(),
        count: group.count,
      photo_count: group.photo_count || 0,
      video_count: group.video_count || 0,
        pending: group.pending_count,
        thumb: group.thumb,
        guess: group.guess,
        title: '',
        range: ''
      };
      placed.push(row);
      rows.push(row);
      return;
    }

    /* 既没有文件夹也没有坐标：单独列出，只能手动指定 */
    rows.push({
      kind: 'time',
      group: group,
      groupIds: [group.id],
      members: (group.members || []).slice(),
      keys: group.pending_members || [],
      count: group.count,
      photo_count: group.photo_count || 0,
      video_count: group.video_count || 0,
      pending: group.pending_count,
      thumb: group.thumb,
      guess: null,
      title: groupTitle(group),
      range: ''
    });
  });

  rows.forEach(function (row) {
    if (row.kind === 'time') return;  /* 单独列出的簇没有 groups */
    const first = row.groups[0];
    const last = row.groups[row.groups.length - 1];
    const span = row.groups.length > 1
      ? (first.start || '') + ' – ' + (last.end || last.start || '')
      : '';
    if (row.kind === 'folder') {
      row.title = row.folder + (row.groups.length > 1
        ? '（' + row.groups.length + ' 个时间段）'
        : '');
      row.range = span;
    } else if (row.kind === 'place') {
      row.title = row.groups.length > 1
        ? '同一地点 · ' + row.groups.length + ' 个时间段'
        : groupTitle(first);
      row.range = span;
    }
  });
  return rows;
}

function renderGroups() {
  const host = document.getElementById('groups-list');
  const head = document.getElementById('groups-head');
  const applyBtn = document.getElementById('groups-apply');
  /* 待确认 0 张的簇没有任何能做的操作（按钮全是禁用的），列出来只会淹没真正要处理的簇 */
  const actionable = GROUPS.filter(function (group) { return group.pending_count > 0; });
  const pickAll = document.getElementById('groups-pick-all');
  const sameBtn = document.getElementById('groups-same');
  const mergeBtn = document.getElementById('groups-merge');
  const mergePicked = document.getElementById('groups-merge-picked');
  GROUP_ROWS = buildGroupRows(actionable);

  head.hidden = GROUP_ROWS.length === 0;
  document.getElementById('groups-title').textContent = mergeByPlace ? '按地点合并' : '按时间分组';
  document.getElementById('groups-count').textContent = String(GROUP_ROWS.length);
  applyBtn.hidden = GROUP_ROWS.length === 0;
  pickAll.hidden = GROUP_ROWS.length === 0;
  sameBtn.hidden = GROUP_ROWS.length === 0;
  mergeBtn.hidden = actionable.length === 0;
  mergePicked.hidden = GROUP_ROWS.length === 0;
  mergeBtn.textContent = mergeByPlace ? '按时间分组' : '按地点合并';
  pickAll.textContent = '全选';
  host.innerHTML = '';

  GROUP_ROWS.forEach(function (info, rowIndex) {
    const row = document.createElement('div');
    row.className = 'group';
    const guess = info.guess;
    /* 推断依据分两行显示（2026-12-19）：
       第一行「依据类型 + 置信度」，第二行「具体怎么推出来的」。
       原来挤成一行，basis 这段话（往往最长）会被截断，看不出依据。
       只是换显示方式，行序、坐标、操作按钮都没变。

       这块用 DOM 拼而不是 innerHTML 字符串：文本天然免转义，
       也不会被 test_p3_cleanups 的「innerHTML 必须转义」守卫盯上
       （守卫无法静态判断中间变量内部是否已转义）。 */
    const guessEl = document.createElement('div');
    guessEl.className = 'guess';
    if (guess) {
      const tier = PhotoMap.candidateTier ? PhotoMap.candidateTier(guess.kind) : 'medium';
      const kindLabel = guess.kind_label || guess.kind || '推断位置';
      const head = document.createElement('span');
      head.className = 'guess-head';
      const kind = document.createElement('span');
      kind.className = 'guess-kind tier-' + tier;
      kind.textContent = kindLabel;
      const conf = document.createElement('span');
      conf.className = 'guess-conf';
      conf.textContent = guess.confidence || '';
      head.appendChild(kind);
      head.appendChild(conf);
      guessEl.appendChild(head);
      const basis = document.createElement('span');
      basis.className = 'guess-basis';
      /* 按地点归并的簇没有单一依据，用坐标 + 置信度即可 */
      basis.textContent = info.kind === 'place'
        ? '约 ' + Number(info.lat).toFixed(5) + ', ' + Number(info.lon).toFixed(5)
        : (guess.basis || '');
      guessEl.appendChild(basis);
    } else {
      const basis = document.createElement('span');
      basis.className = 'guess-basis';
      basis.textContent = info.kind === 'folder'
        ? '这一组按文件夹归并，没有推断坐标，请手动指定一个点'
        : '这一簇推不出位置，需要手动指定一个点';
      guessEl.appendChild(basis);
    }
    row.innerHTML =
      '<div class="row">' +
        (info.thumb
          ? '<img class="thumb" src="' + PhotoMap.esc(info.thumb) + '" alt="" />'
          : '') +
        '<div><div class="nm">' + PhotoMap.esc(info.title) + '</div>' +
        (info.range ? '<div class="hint">' + PhotoMap.esc(info.range) + '</div>' : '') +
        '<div class="hint">共 ' + describeCounts(info.photo_count, info.video_count)
          + '，待确认 ' + info.pending + ' 张</div>' +
        '</div>' +
      '</div>' +
      '<div class="acts"></div>';
    /* 推断依据用 DOM 节点挂进去（见上面的说明） */
    row.querySelector('.row > div').appendChild(guessEl);
    const acts = row.querySelector('.acts');

    function addAction(text, title, handler, disabled) {
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = text;
      button.title = title;
      button.disabled = !!disabled;
      button.addEventListener('click', handler);
      acts.appendChild(button);
      return button;
    }

    addAction('各自候选', '每张照片用它自己的候选位置',
      function () { applyKeysAssign(info.keys); }, info.pending === 0);
    addAction('整簇同点', '这一组待确认的照片钉在同一个点',
      function () { openLocateMany(info.keys); }, info.pending === 0);
    /* 批量 AI 识别：只在 AI 可用、且这一组有待确认照片时出现。
       默认（没装 AI 依赖 / 没配凭据）界面上完全没有这个按钮 ——
       既有功能与默认界面不变。 */
    if (AI_AVAILABLE && info.pending > 0) {
      addAction('AI 识别整组', '把这一组待确认的照片发给 AI 猜地名（会产生 API 用量）',
        function () { batchRecognize(info.keys, info.title); }, false);
    }
    /* 平移按「簇内相对位置」算，只在单个时间簇上有意义 */
    if (info.kind === 'time') {
      addAction('整簇平移', '整簇平移到指定位置，组内相对位置不变',
        function () { openGroupPoint(info.group, 'shift'); }, info.count === 0);
    }
    if (info.kind === 'manual') {
      addAction('取消合并', '拆回原来的时间段', function () {
        MANUAL_MERGES = MANUAL_MERGES.filter(function (m) { return m !== info.manual; });
        renderGroups();
      }, false);
    }

    /* 点这一行（不是按钮）展开缩略图，用来看照片判断位置准不准 */
    row.querySelector('.row').addEventListener('click', function () {
      toggleGroupPhotos(row, info);
    });

    const label = document.createElement('label');
    const box = document.createElement('input');
    box.type = 'checkbox';
    box.dataset.row = String(rowIndex);
    label.appendChild(box);
    label.appendChild(document.createTextNode('选中'));
    acts.appendChild(label);

    host.appendChild(row);
  });
}

/* ---------------------------------------------------------------- 分组缩略图 + 预览 */

function photoIndex() {
  const map = {};
  PHOTOS.concat(PENDING).forEach(function (photo) { if (photo.key) map[photo.key] = photo; });
  return map;
}

function toggleGroupPhotos(row, info) {
  const existing = row.querySelector('.group-photos');
  if (existing) { existing.remove(); return; }
  const pool = photoIndex();
  const photos = (info.members || []).map(function (key) { return pool[key]; }).filter(Boolean);
  const box = document.createElement('div');
  box.className = 'group-photos';
  if (!photos.length) {
    box.innerHTML = '<div class="hint">这组没有可显示的照片</div>';
    row.appendChild(box);
    return;
  }
  photos.forEach(function (photo, index) {
    const img = document.createElement('img');
    img.loading = 'lazy';
    img.decoding = 'async';
    const src = photo.thumb || photo.marker || '';
    if (src) {
      img.src = src;
    } else if (photo.kind === 'video') {
      img.className = 'video-placeholder';
      img.title = '视频（暂时取不到封面）';
    }
    img.alt = photo.name || '';
    img.title = photo.name || '';
    if (photo.status === 'pending') img.className = 'pending-shot';
    img.addEventListener('click', function (event) {
      event.stopPropagation();
      openPreview(photos, index);
    });
    box.appendChild(img);
  });
  row.appendChild(box);
}

let previewList = [];
let previewIndex = 0;

function previewCaption(photo) {
  const parts = [photo.name || ''];
  if (photo.taken_at) parts.push('拍摄 ' + photo.taken_at);
  if (photo.status === 'pending') {
    const candidate = photo.candidate;
    parts.push(candidate
      ? '待确认 · 候选 ' + Number(candidate.lat).toFixed(6) + ', ' + Number(candidate.lon).toFixed(6)
      : '待确认 · 没有候选位置');
  } else if (typeof photo.lat === 'number') {
    parts.push('坐标 ' + Number(photo.lat).toFixed(6) + ', ' + Number(photo.lon).toFixed(6));
  }
  return parts.join(' · ');
}

function showPreview() {
  const photo = previewList[previewIndex];
  if (!photo) return;
  const box = document.getElementById('photo-preview');
  box.hidden = false;
  box.querySelector('img').src = photo.full || ('/files/full/' + photo.key);
  box.querySelector('.cap').textContent = previewCaption(photo) +
    (previewList.length > 1 ? '（' + (previewIndex + 1) + '/' + previewList.length + '）' : '');
}

function openPreview(photos, index) {
  previewList = photos || [];
  previewIndex = Math.max(0, Math.min(index || 0, previewList.length - 1));
  showPreview();
}

function closePreview() {
  document.getElementById('photo-preview').hidden = true;
  previewList = [];
}

function stepPreview(delta) {
  if (previewList.length < 2) return;
  previewIndex = (previewIndex + delta + previewList.length) % previewList.length;
  showPreview();
}

(function bindPreview() {
  const box = document.getElementById('photo-preview');
  box.querySelector('.close').addEventListener('click', closePreview);
  box.querySelector('.nav.prev').addEventListener('click', function (event) {
    event.stopPropagation();
    stepPreview(-1);
  });
  box.querySelector('.nav.next').addEventListener('click', function (event) {
    event.stopPropagation();
    stepPreview(1);
  });
  box.addEventListener('click', function (event) {
    if (event.target === box) closePreview();
  });
  document.addEventListener('keydown', function (event) {
    if (box.hidden) return;
    if (event.key === 'Escape') { closePreview(); return; }
    if (event.key === 'ArrowLeft') stepPreview(-1);
    if (event.key === 'ArrowRight') stepPreview(1);
  });
})();

async function loadGroups() {
  try {
    const res = await fetch('/api/groups?system=' + encodeURIComponent(PHOTO_SYSTEM),
                            { cache: 'no-store' });
    const data = await res.json();
    GROUPS = data.groups || [];
    renderGroups();
  } catch (err) {
    /* 服务暂时不可用，等下一轮 */
  }
}

/* 勾选的分组合并成一件事：
   - 全选：一次勾上所有还有待确认照片的簇
   - 所选同点：把这些簇里的待确认照片一起钉到同一个点（复用定位浮层 + 批量接口） */
document.getElementById('groups-pick-all').addEventListener('click', function () {
  const boxes = Array.prototype.slice.call(
    document.querySelectorAll('#groups-list input[type=checkbox]')
  );
  if (!boxes.length) return;
  const allChecked = boxes.every(function (box) { return box.checked; });
  boxes.forEach(function (box) { box.checked = !allChecked; });
  this.textContent = allChecked ? '全选' : '取消全选';
});

document.getElementById('groups-merge').addEventListener('click', function () {
  mergeByPlace = !mergeByPlace;
  renderGroups();
});

/* 把勾选的若干行合成一组：不同相册其实在同一地点时，由人来指定 */
document.getElementById('groups-merge-picked').addEventListener('click', function () {
  const boxes = Array.prototype.slice.call(
    document.querySelectorAll('#groups-list input[type=checkbox]:checked')
  );
  if (boxes.length < 2) {
    alert('至少勾选两行再合并。');
    return;
  }
  const ids = [];
  let firstRow = null;
  boxes.forEach(function (box) {
    const row = GROUP_ROWS[Number(box.dataset.row)];
    if (!row) return;
    if (!firstRow) firstRow = row;
    (row.groupIds || []).forEach(function (id) { if (ids.indexOf(id) === -1) ids.push(id); });
    /* 勾选里包含已有的手动合并 → 把那条并进来，别留空壳 */
    if (row.kind === 'manual') {
      MANUAL_MERGES = MANUAL_MERGES.filter(function (m) { return m !== row.manual; });
    }
  });
  if (ids.length < 2) {
    alert('这几行其实是同一段，不用合并。');
    return;
  }
  MANUAL_MERGES.push({ groupIds: ids, thumb: firstRow ? firstRow.thumb : '' });
  renderGroups();
});

function checkedGroupKeys() {
  const keys = [];
  const boxes = Array.prototype.slice.call(
    document.querySelectorAll('#groups-list input[type=checkbox]:checked')
  );
  boxes.forEach(function (box) {
    const row = GROUP_ROWS[Number(box.dataset.row)];
    if (!row) return;
    row.keys.forEach(function (key) { keys.push(key); });
  });
  return keys;
}

document.getElementById('groups-same').addEventListener('click', function () {
  if (!document.querySelector('#groups-list input[type=checkbox]:checked')) {
    alert('先勾选要处理的分组。');
    return;
  }
  const keys = checkedGroupKeys();
  if (!keys.length) {
    alert('所选分组里没有待确认的照片。');
    return;
  }
  openLocateMany(keys);
});

document.getElementById('groups-apply').addEventListener('click', async function () {
  const keys = checkedGroupKeys();
  if (!keys.length) {
    alert('先勾选要处理的分组。');
    return;
  }
  const button = this;
  button.disabled = true;
  try {
    await applyKeysAssign(keys);
  } catch (err) {
    alert('批量写入失败：' + err.message);
  } finally {
    button.disabled = false;
  }
});

/* ---------------------------------------------------------------- 照片文件夹 */

let FOLDER_ROOTS = [];
let FOLDER_EXCLUDES = [];
let browseCurrent = '';
let BROWSE_MODE = 'roots';
/* 「这次导出选文件夹」模式下的一次性回调：
   选好文件夹后 resolve 路径给 handleMapExport，取消则 resolve null。
   用完立刻置空 —— 不能让下一次导出拿到上一次的回调。 */
let EXPORT_ONCE_RESOLVE = null;

async function loadFolders() {
  try {
    const res = await fetch('/api/folders', { cache: 'no-store' });
    const data = await res.json();
    FOLDER_ROOTS = data.roots || [];
    FOLDER_EXCLUDES = data.excludes || [];
    renderFolders();
  } catch (err) {
    /* 服务暂时不可用，等下次打开设置再说 */
  }
}

/* 完整路径拆成「最后一级目录名 + 上级目录」：
   列表里显示具体的文件夹名，完整路径留在 title 里备查。 */
function splitFolderPath(path) {
  const text = String(path || '');
  const trimmed = text.replace(/[\\/]+$/, '');
  const cut = Math.max(trimmed.lastIndexOf('\\'), trimmed.lastIndexOf('/'));
  if (cut <= 0) return { name: trimmed || text, parent: '' };
  return { name: trimmed.slice(cut + 1), parent: trimmed.slice(0, cut) };
}

function renderFolders() {
  const host = document.getElementById('folder-list');
  host.innerHTML = '';
  if (!FOLDER_ROOTS.length) {
    host.innerHTML = '<div class="hint">还没有照片文件夹</div>';
    return;
  }
  FOLDER_ROOTS.forEach(function (path, index) {
    const row = document.createElement('div');
    row.className = 'folder-row';
    const parts = splitFolderPath(path);
    const name = document.createElement('span');
    name.className = 'path';
    name.textContent = parts.name;
    name.title = path;
    const parent = document.createElement('span');
    parent.className = 'parent';
    parent.textContent = parts.parent;
    parent.title = path;
    const excludeBtn = document.createElement('button');
    excludeBtn.type = 'button';
    excludeBtn.className = 'exclude-btn';
    excludeBtn.textContent = '排除子文件夹';
    excludeBtn.title = '浏览并排除 ' + path + ' 下的子文件夹';
    excludeBtn.addEventListener('click', function () { openBrowseExcludes(path); });
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.textContent = '移除';
    remove.title = path;
    remove.addEventListener('click', function () {
      if (FOLDER_ROOTS.length <= 1) {
        alert('至少要保留一个文件夹。');
        return;
      }
      FOLDER_ROOTS.splice(index, 1);
      /* 移除根目录时，顺手清掉它下面的排除项，免得留下无效配置 */
      const prefix = path.replace(/[\\/]+$/, '').toLowerCase();
      FOLDER_EXCLUDES = FOLDER_EXCLUDES.filter(function (item) {
        const lower = String(item || '').replace(/[\\/]+$/, '').toLowerCase();
        return !(lower === prefix || lower.indexOf(prefix + '\\') === 0
                 || lower.indexOf(prefix + '/') === 0);
      });
      renderFolders();
    });
    row.appendChild(name);
    if (parts.parent) row.appendChild(parent);
    row.appendChild(excludeBtn);
    row.appendChild(remove);
    host.appendChild(row);
  });
  renderExcludes();
}

function renderExcludes() {
  const host = document.getElementById('exclude-list');
  if (!host) return;
  host.innerHTML = '';
  FOLDER_EXCLUDES.forEach(function (path, index) {
    const row = document.createElement('div');
    row.className = 'exclude-row';
    const label = document.createElement('span');
    label.className = 'path';
    label.textContent = '不扫描：' + path;
    label.title = path;
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.textContent = '取消排除';
    remove.title = path;
    remove.addEventListener('click', function () {
      FOLDER_EXCLUDES.splice(index, 1);
      renderFolders();
    });
    row.appendChild(label);
    row.appendChild(remove);
    host.appendChild(row);
  });
}

document.getElementById('folder-apply').addEventListener('click', async function () {
  if (!FOLDER_ROOTS.length) {
    alert('至少要有一个文件夹。');
    return;
  }
  const button = this;
  button.disabled = true;
  try {
    const res = await fetch('/api/folders', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        folders: FOLDER_ROOTS,
        excludes: FOLDER_EXCLUDES,
        session: SESSION
      })
    });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    location.reload();
  } catch (err) {
    alert('切换文件夹失败：' + err.message);
  } finally {
    button.disabled = false;
  }
});

/* 目录浏览请求的序号：只有**最新一次** browseTo 的结果才生效。
   少了这个保护就有竞态 —— 面板打开时会先 browseTo(当前导出目录)，
   用户随后又 browseTo(别的目录)，两个请求谁先回不确定：
   先发的那次如果后到，会把面板位置覆盖回去，用户点的目录就白点了。
   （2026-12-31 端到端测试踩到：target_dir 变成了全局导出目录而不是用户选的那个。） */
let browseSeq = 0;

async function browseTo(path) {
  const seq = ++browseSeq;
  let data;
  try {
    const res = await fetch('/api/browse', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        path: path || '',
        session: SESSION
      })
    });
    data = await res.json();
  } catch (err) {
    if (seq === browseSeq) alert('读取目录失败：' + err.message);
    return;
  }
  /* 已经有更新的请求在跑了 → 这次的结果过期，丢掉 */
  if (seq !== browseSeq) return;
  if (!data.ok) {
    alert(data.error || '无法读取目录');
    return;
  }
  browseCurrent = data.path || '';
  document.getElementById('browse-path').value = browseCurrent;
  document.getElementById('browse-path').placeholder = '可粘贴完整路径后回车，例如 D:\\Photos';
  const up = document.getElementById('browse-up');
  /* parent 为 null 表示已经在最上层（磁盘列表），再往上没有意义；
     parent 为空串表示「上一层是磁盘列表」——盘符根目录（C:\）就是这样。
     以前把空串当成 falsy 禁用了「↑」，用户卡在 C 盘根上，磁盘列表再也回不去，
     D 盘根本不出现（反馈：只能选 C 盘）。 */
  up.disabled = data.parent === null || data.parent === undefined;
  up.dataset.parent = up.disabled ? '' : data.parent;
  renderBrowseDrives();
  const list = document.getElementById('browse-list');
  list.innerHTML = '';
  const dirs = data.dirs || [];
  if (!dirs.length) {
    list.innerHTML = '<div class="hint">没有子文件夹</div>';
    return;
  }
  dirs.forEach(function (dir) {
    const item = document.createElement('div');
    item.className = 'browse-item';
    item.textContent = dir.name;
    item.title = dir.path;
    item.addEventListener('click', function () { browseTo(dir.path); });
    list.appendChild(item);
  });
}

/* 盘符快捷行：把本机在的盘（D 盘之类）直接列出来，一点就到。
   磁盘列表那一层（path 为空）返回的就是盘符，缓存下来免得每次都问服务端。 */
let BROWSE_DRIVES = [];

function renderBrowseDrives() {
  const host = document.getElementById('browse-drives');
  if (!host) return;
  host.innerHTML = '';
  const current = (browseCurrent || '').replace(/[\\/]+$/, '').toLowerCase();
  BROWSE_DRIVES.forEach(function (drive) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = drive.name;
    button.title = drive.path;
    const path = (drive.path || '').replace(/[\\/]+$/, '').toLowerCase();
    if (path && path === current) button.classList.add('active');
    button.addEventListener('click', function () { browseTo(drive.path); });
    host.appendChild(button);
  });
}

async function loadBrowseDrives() {
  if (BROWSE_DRIVES.length) {
    renderBrowseDrives();
    return;
  }
  try {
    const res = await fetch('/api/browse', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: '', session: SESSION })
    });
    const data = await res.json();
    if (data.ok) BROWSE_DRIVES = data.dirs || [];
  } catch (err) {
    /* 拉不到盘符也还能用路径输入框，不影响主流程 */
  }
  renderBrowseDrives();
}

/* 目录浏览：挑照片文件夹，或挑某个已选文件夹下要排除的子文件夹 */
let BROWSE_EXCLUDE_ROOT = '';

function openBrowse() {
  const dialog = document.getElementById('browse');
  const title = dialog.querySelector('.head');
  if (title) title.textContent = '挑照片文件夹';
  const pick = document.getElementById('browse-pick');
  if (pick) pick.textContent = '选择当前文件夹';
  BROWSE_MODE = 'roots';
  dialog.hidden = false;
  loadBrowseDrives();
  browseTo(FOLDER_ROOTS[FOLDER_ROOTS.length - 1] || '');
}

function openBrowseExcludes(root) {
  const dialog = document.getElementById('browse');
  const title = dialog.querySelector('.head');
  if (title) title.textContent = '排除子文件夹（' + splitFolderPath(root).name + '）';
  const pick = document.getElementById('browse-pick');
  if (pick) pick.textContent = '排除此文件夹';
  BROWSE_MODE = 'exclude';
  BROWSE_EXCLUDE_ROOT = root;
  dialog.hidden = false;
  loadBrowseDrives();
  browseTo(root || '');
}

document.getElementById('folder-add').addEventListener('click', function () {
  openBrowse();
});

document.getElementById('exclude-add').addEventListener('click', function () {
  openBrowseExcludes(FOLDER_ROOTS[0] || '');
});

document.getElementById('browse-up').addEventListener('click', function () {
  if (this.disabled) return;
  browseTo(this.dataset.parent || '');
});

/* 路径可以直接粘：Ctrl+V 之后回车就跳过去 */
document.getElementById('browse-go').addEventListener('click', function () {
  const raw = document.getElementById('browse-path').value.trim();
  if (raw) browseTo(raw);
});

document.getElementById('browse-path').addEventListener('keydown', function (event) {
  if (event.key !== 'Enter') return;
  event.preventDefault();
  const raw = this.value.trim();
  if (raw) browseTo(raw);
});

document.getElementById('browse-cancel').addEventListener('click', function () {
  document.getElementById('browse').hidden = true;
  /* 取消也要把等待中的导出收尾（resolve null = 这次不落盘），
     否则那个 Promise 永远挂着，导出流程卡死。 */
  const resolve = EXPORT_ONCE_RESOLVE;
  EXPORT_ONCE_RESOLVE = null;
  if (resolve) resolve(null);
});

document.getElementById('browse-pick').addEventListener('click', function () {
  if (!browseCurrent) {
    alert('先进入一个文件夹。');
    return;
  }
  /* 「这次导出选文件夹」：只影响这一次导出，不改全局导出位置。 */
  if (BROWSE_MODE === 'export-once') {
    document.getElementById('browse').hidden = true;
    const resolve = EXPORT_ONCE_RESOLVE;
    EXPORT_ONCE_RESOLVE = null;
    if (resolve) resolve(browseCurrent);
    return;
  }
  if (BROWSE_MODE === 'export') {
    document.getElementById('export-dir').value = browseCurrent;
    document.getElementById('browse').hidden = true;
    saveExportPrefs({ export_dir: browseCurrent }, '已保存导出位置');
    return;
  }
  if (BROWSE_MODE === 'exclude') {
    const target = browseCurrent.replace(/[\\/]+$/, '').toLowerCase();
    const inside = FOLDER_ROOTS.some(function (root) {
      const base = String(root || '').replace(/[\\/]+$/, '').toLowerCase();
      return target !== base
        && (target.indexOf(base + '\\') === 0 || target.indexOf(base + '/') === 0);
    });
    if (!inside) {
      alert('只能排除已选照片文件夹下的子文件夹。');
      return;
    }
    if (FOLDER_EXCLUDES.some(function (item) {
      return String(item || '').replace(/[\\/]+$/, '').toLowerCase() === target;
    })) {
      alert('这个子文件夹已经在排除列表里了。');
      return;
    }
    FOLDER_EXCLUDES.push(browseCurrent);
  } else if (FOLDER_ROOTS.indexOf(browseCurrent) === -1) {
    FOLDER_ROOTS.push(browseCurrent);
  }
  document.getElementById('browse').hidden = true;
  renderFolders();
});

loadFolders();

/* ---------------------------------------------------------------- 定位确认 */

const overlayEl = document.getElementById('locate');
const locateMapEl = document.getElementById('locate-map');
const locateCands = document.getElementById('locate-cands');
const locateCoord = document.getElementById('locate-coord');
const locateSearch = document.getElementById('locate-search');

/* 定位用的底图：优先百度地图（带地址搜索），没有 AK 时退回高德瓦片。
   两种底图的坐标基准不同，提交时会告诉服务端用哪个基准换算回 WGS-84。 */
let overlayEngine = 'wgs84';
let bmapReady = false;

/* WGS-84 → GCJ-02 / BD-09 的换算放在 photo_map.js 里（PhotoMap.coord），
   与 photonmap/coords.py 是同一套算法、同一份常量。
   候选位置与搜索结果都是 WGS-84，画到国内底图上要先偏移。 */

/* 坐标 → 当前底图的基准。source 省略时按 WGS-84 解释。 */
function toOverlay(lat, lon, source) {
  return PhotoMap.coord.convert(lat, lon, overlayEngine, source || 'wgs84');
}

function loadBaiduApi(ak) {
  return new Promise(function (resolve, reject) {
    if (window.BMap && window.BMap.Map) { resolve(); return; }
    const script = document.createElement('script');
    let settled = false;
    function cleanup() {
      clearTimeout(timer);
      script.onerror = null;
      if (window.__photonmapBaiduReady === onReady) {
        try { delete window.__photonmapBaiduReady; } catch (e) { window.__photonmapBaiduReady = undefined; }
      }
    }
    function onReady() {
      if (settled) return;
      settled = true;
      cleanup();
      resolve();
    }
    const timer = setTimeout(function () {
      if (settled) return;
      settled = true;
      cleanup();
      reject(new Error('百度地图加载超时'));
    }, 12000);
    script.src = 'https://api.map.baidu.com/api?v=3.0&ak=' + encodeURIComponent(ak) +
                 '&callback=__photonmapBaiduReady&t=' + Date.now();
    script.onerror = function () {
      if (settled) return;
      settled = true;
      cleanup();
      reject(new Error('百度地图加载失败'));
    };
    window.__photonmapBaiduReady = onReady;
    document.head.appendChild(script);
  });
}

/* 打开浮层前的准备：挑底图。

   优先百度地图（有 AK 时自带地址搜索），没有 AK 就用高德瓦片：
   基准 GCJ-02，境内数据比 OSM 详细得多。 */
async function prepareOverlay() {
  /* 就地编辑，坐标基准跟着主地图走（Google 不同图层基准还不一样） */
  const view = await askMapView();
  overlayEngine = (view && view.system) ? view.system : 'gcj02';
  bmapReady = false;
  const ak = credential('ak');
  if (ak) {
    try {
      await loadBaiduApi(ak);
      bmapReady = true;
    } catch (err) {
      bmapReady = false;
    }
  }
  locateSearch.disabled = false;
  locateSearch.placeholder = bmapReady
    ? '搜索地址或地名，例如：杭州市西湖区断桥'
    : '搜索地址或地名，例如：杭州市西湖区断桥（OpenStreetMap）';
}

/* AI 识别的落点提示。
   单独一小行放在搜索框下面：AI 猜的地名是什么、落在哪，用户得看得见。 */
let locateAiNote = '';

function renderAiNote() {
  const note = document.getElementById('locate-ai-note');
  if (!note) return;
  note.textContent = locateAiNote;
  note.hidden = !locateAiNote;
}

/* 渲染浮层里的「换一个候选位置」按钮组。
   抽成独立函数：AI 识别之后候选会变（多出「AI 识别地名」这一类），
   得能重画一遍，而不用重新打开浮层。

   2026-12-19：把依据从「挤成一行的文本」改成分行卡片。
   原来一行是「很可能 · IMG_0001（时间邻近）（相差 5 分钟）」，
   依据类型、来源、时间差混在一起，看不出哪个信息最重要；
   现在第一行是依据类型（按可靠度分色），第二行是具体来源与时间差。
   **只是换个显示方式**，候选的顺序、坐标、点击行为都没变。 */
function renderLocateCandidates(photo) {
  locateCands.innerHTML = '';
  const candidates = (photo && photo.candidates) || [];
  if (!candidates.length) return;
  locateCands.innerHTML = '<div class="cands-title">换一个候选位置：</div>';
  candidates.forEach(function (candidate) {
    const button = document.createElement('button');
    button.type = 'button';
    const minutes = Math.round(candidate.delta_seconds / 60);
    const tier = PhotoMap.candidateTier ? PhotoMap.candidateTier(candidate.kind) : 'medium';
    const kindLabel = candidate.kind_label || candidate.kind || '推断位置';
    /* 置信度单独成一行：它是「这条依据有多可信」，
       与「依据是什么」是两件事，混在一行里反而互相干扰。 */
    button.innerHTML =
      '<span class="cand-head">' +
        '<span class="cand-kind tier-' + PhotoMap.esc(tier) + '">' +
          PhotoMap.esc(kindLabel) +
        '</span>' +
        '<span class="cand-conf">' + PhotoMap.esc(candidate.confidence || '') + '</span>' +
      '</span>' +
      '<span class="cand-detail">' +
        PhotoMap.esc(candidate.source_name || '') +
        (minutes ? '（相差 ' + minutes + ' 分钟）' : '') +
      '</span>';
    button.addEventListener('click', function () {
      /* 候选坐标已经是浮层底图的基准（服务端按 system 换算过） */
      setPoint(candidate.lat, candidate.lon);
    });
    locateCands.appendChild(button);
  });
}

async function openLocate(key) {
  locateMode = 'single';
  locateGroup = null;
  locateTarget = null;
  locateToken = '';
  overlayEl.hidden = false;
  await prepareOverlay();

  const data = await fetch('/api/photos?system=' + overlayEngine, { cache: 'no-store' });
  const payload = await data.json();
  const photo = (payload.pending || []).find(function (p) { return p.key === key; }) ||
                 (payload.photos || []).find(function (p) { return p.key === key; });
  if (!photo) { closeLocate(); return; }
  locateTarget = photo;
  locateIsLocated = photo.status !== 'pending';
  locateAiKey = key;

  /* 换一枚一次性令牌：服务端只在浮层真的打开时才发放，
     提交坐标时必须带上，浮层没开过的路径拿不到令牌。 */
  locateToken = await openToken(key);

  document.getElementById('locate-title').innerHTML =
    (locateIsLocated ? '修改照片位置 ' : '确认照片位置 ') +
    '<small>' + PhotoMap.esc(photo.name) + ' —— 拖动图上的标记到照片真正拍下的位置，或搜索地址，然后点「确认位置」。</small>';
  document.getElementById('locate-clear').hidden = !locateIsLocated;
  document.getElementById('locate-ai').hidden = !AI_AVAILABLE;
  document.getElementById('locate-coord-input').value = '';

  renderLocateCandidates(photo);

  /* 初始点：待确认用候选位置，已定位用它自己的位置，
     都没有就退到第一张照片（侧栏列表是库基准，要先换算）。 */
  let point;
  if (photo.candidate) {
    point = photo.candidate;
  } else if (locateIsLocated) {
    point = { lat: photo.lat, lon: photo.lon };
  } else {
    const remembered = lastLocatePoint();
    if (remembered) {
      point = toOverlay(remembered.lat, remembered.lon, 'wgs84');
    } else {
      const view = await askMapView();
      point = view
        ? toOverlay(view.lat, view.lon, 'wgs84')
        : toOverlay(31.2304, 121.4737, PHOTO_SYSTEM);
    }
  }
  buildOverlayMap(point);
  setPoint(point.lat, point.lon);

  /* 拖动事件在各家 SDK 里不一定可靠，定时比对一下位置 */
}

/* 胶卷里多选的任意几张照片：一次性打开浮层，确认后整批钉到同一个点。 */
async function openLocateMany(keys) {
  keys = (keys || []).filter(Boolean);
  if (!keys.length) return;
  locateMode = 'multi';
  locateGroup = null;
  locateTarget = null;
  locateIsLocated = false;
  locateAiKey = '';
  locateMembers = [];
  locateTokens = {};
  overlayEl.hidden = false;
  await prepareOverlay();

  let tokens = {};
  try {
    const res = await fetch('/api/locate/open', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ members: keys, session: SESSION })
    });
    const payload = await res.json();
    tokens = payload.tokens || {};
  } catch (err) {
    closeLocate();
    alert('打开移动浮层失败：' + err.message);
    return;
  }
  const usable = keys.filter(function (k) { return tokens[k]; });
  if (!usable.length) {
    closeLocate();
    alert('这些照片没有可写入的位置');
    return;
  }
  locateMembers = usable;
  locateTokens = tokens;

  document.getElementById('locate-title').innerHTML =
    '移动照片位置 <small>共 ' + usable.length + ' 张 —— 拖点或搜地址选好位置，' +
    '然后点「确认位置」。</small>';
  document.getElementById('locate-clear').hidden = true;
  document.getElementById('locate-ai').hidden = true;
  document.getElementById('locate-coord-input').value = '';
  locateCands.innerHTML = '';
  locateAiNote = '';
  renderAiNote();

  /* 初始点：优先用第一张的候选位置；没有候选就落在当前地图视野中心，
     再不行才退到某张已定位照片（待确认照片的 lat/lon 是 0，绝不能直接用） */
  const all = PHOTOS.concat(PENDING);
  const first = all.find(function (p) { return p.key === usable[0]; });
  let point = null;
  if (first && first.status === 'pending' && first.candidate) {
    point = toOverlay(first.candidate.lat, first.candidate.lon, PHOTO_SYSTEM);
  }
  if (!point) {
    const remembered = lastLocatePoint();
    if (remembered) point = toOverlay(remembered.lat, remembered.lon, 'wgs84');
  }
  if (!point) {
    const view = await askMapView();
    if (view) point = toOverlay(view.lat, view.lon, 'wgs84');
  }
  if (!point) {
    const located = PHOTOS.find(function (p) {
      return typeof p.lat === 'number' && (Math.abs(p.lat) > 1e-6 || Math.abs(p.lon) > 1e-6);
    });
    point = located
      ? toOverlay(located.lat, located.lon, PHOTO_SYSTEM)
      : toOverlay(31.2304, 121.4737, PHOTO_SYSTEM);
  }
  buildOverlayMap(point);
  setPoint(point.lat, point.lon);

}

/* 改一整簇：浮层只负责挑一个点，写入由批量接口做。 */async function openGroupPoint(group, mode) {
  locateMode = mode;
  locateGroup = group;
  locateTarget = null;
  locateToken = '';
  /* 整簇时用簇里的代表图来识别地名 */
  locateAiKey = group.members[0] || '';
  locateIsLocated = false;
  overlayEl.hidden = false;
  await prepareOverlay();

  const title = document.getElementById('locate-title');
  title.innerHTML = (mode === 'same' ? '给整簇定一个位置 ' : '整簇平移 ') +
    '<small>' + PhotoMap.esc(groupTitle(group)) + ' —— ' +
    (mode === 'same'
      ? '拖动标记或搜索地名，选中的点会套用到这一簇的所有待确认照片。'
      : '拖动标记或搜索地名，选中的点是整簇平移后的锚点位置，组内相对位置保持不变。') +
    '</small>';
  document.getElementById('locate-clear').hidden = true;
  document.getElementById('locate-ai').hidden = !AI_AVAILABLE;
  document.getElementById('locate-coord-input').value = '';
  locateCands.innerHTML = '';
  locateAiNote = '';
  renderAiNote();

  let point;
  if (group.guess) {
    point = toOverlay(group.guess.lat, group.guess.lon, PHOTO_SYSTEM);
  } else {
    const anchor = group.located_members.length
      ? PHOTOS.find(function (p) { return p.key === group.located_members[0]; })
      : null;
    const remembered = lastLocatePoint();
    if (anchor) {
      point = toOverlay(anchor.lat, anchor.lon, PHOTO_SYSTEM);
    } else if (remembered) {
      point = toOverlay(remembered.lat, remembered.lon, 'wgs84');
    } else {
      const view = await askMapView();
      point = view
        ? toOverlay(view.lat, view.lon, 'wgs84')
        : toOverlay(31.2304, 121.4737, PHOTO_SYSTEM);
    }
  }
  buildOverlayMap(point);
  setPoint(point.lat, point.lon);

}

function postToFrame(message) {
  if (!frame.contentWindow) return;
  frame.contentWindow.postMessage(message, window.location.origin);
}

/* 浮层不自带地图了：在主地图（iframe）里放一个可拖动的标记，
   这里只维护「当前点」，把 setPoint 转成消息发过去。 */
let editPoint = { lat: 0, lon: 0 };

function buildOverlayMap(point) {
  if (locateMap) { destroyOverlayMap(); }
  locateInitial = { lat: point.lat, lon: point.lon };
  editPoint = { lat: point.lat, lon: point.lon };
  locateMap = {
    engine: overlayEngine,
    setPoint: function (lat, lon) {
      editPoint = { lat: lat, lon: lon };
      postToFrame({ type: 'photonmap:edit-move', lat: lat, lon: lon });
    },
    getPoint: function () { return editPoint; },
    search: (overlayEngine === 'bd09' && bmapReady) ? searchBaidu : searchOsm,
    destroy: function () { postToFrame({ type: 'photonmap:edit-end' }); }
  };
  /* 面板盖在底部，把地图中心往上让一点，免得标记被面板挡住 */
  const panel = document.querySelector('#locate .panel');
  const pan = panel ? Math.round(panel.getBoundingClientRect().height / 2) : 0;
  postToFrame({ type: 'photonmap:edit-start', lat: point.lat, lon: point.lon, pan: pan });
}

function destroyOverlayMap() {
  if (locateMap) { try { locateMap.destroy(); } catch (e) {} locateMap = null; }
  locateInitial = null;
}

function setPoint(lat, lon) {
  if (!locateMap) return;
  locateMap.setPoint(lat, lon);
  locateInitial = { lat: lat, lon: lon };
  showCoord(lat, lon);
}

function showCoord(lat, lon) {
  const labels = { wgs84: 'WGS-84', gcj02: 'GCJ-02', bd09: 'BD-09' };
  locateCoord.textContent = lat.toFixed(6) + ', ' + lon.toFixed(6) +
    '（' + (labels[overlayEngine] || overlayEngine) + '）';
}

/* iframe 里拖动标记 → 同步回面板上的坐标。
   本次会话的基准（overlayEngine）在打开浮层时就定死：底图可能中途换层
   （Google 的卫星/路网基准不同），不能把同一个数字按新基准重新解释，
   而是把点从地图当前基准换算回会话基准。 */
function applyEditPoint(lat, lon, system) {
  let point = { lat: lat, lon: lon };
  if (system && system !== overlayEngine) {
    point = PhotoMap.coord.convert(lat, lon, overlayEngine, system);
  }
  editPoint = point;
  locateInitial = point;
  if (!overlayEl.hidden) showCoord(point.lat, point.lon);
}

/* 百度地址搜索 */
function searchBaidu(keyword) {
  if (!keyword) return;
  const search = new BMap.PlaceSearch({
    pageCapacity: 8,
    onSearchComplete: function (res) {
      const poi = res.getPoi && res.getPoi(0);
      if (!poi) { alert('没找到「' + keyword + '」，换个说法试试'); return; }
      setPoint(poi.point.lat, poi.point.lng);
    }
  });
  search.search(keyword);
}

/* 搜索结果的候选列表。

   同名地点全国遍地都是（「断桥」在杭州、榆林、大同都有），
   以前直接取第一条，用户点的很可能不是想去的地方 ——
   现在把候选列出来让用户自己挑。 */
let locateHits = [];

function renderLocateHits(hits) {
  locateHits = hits || [];
  const box = document.getElementById('locate-hits');
  if (!box) return;
  box.innerHTML = '';
  if (!locateHits.length) { box.hidden = true; return; }
  locateHits.forEach(function (item) {
    const row = document.createElement('button');
    row.type = 'button';
    row.className = 'locate-hit';
    row.innerHTML =
      '<span class="nm">' + PhotoMap.esc(item.label) + '</span>' +
      '<span class="hint">' + PhotoMap.esc(item.detail || '') + '</span>';
    row.addEventListener('click', function () {
      /* 服务端返回的是 WGS-84，浮层底图可能是 GCJ-02／BD-09，落点前先换算 */
      const moved = toOverlay(item.lat, item.lon);
      setPoint(moved.lat, moved.lon);
      box.hidden = true;
    });
    box.appendChild(row);
  });
  box.hidden = false;
}

/* 免密钥地址搜索：走服务端的 /api/geocode（高德 → Nominatim → Photon）。
   服务端代理是为了统一限流与缓存，也免得把 key 暴露在浏览器里。
   返回的坐标是 WGS-84，浮层底图可能是 GCJ-02／BD-09，落点前先换算。 */
async function searchOsm(keyword) {
  if (!keyword) return;
  const button = document.getElementById('locate-search-go');
  button.disabled = true;
  try {
    /* 带上当前视野中心：同名地点按距离排优先级 */
    const view = await askMapView(600);
    let url = '/api/geocode?q=' + encodeURIComponent(keyword) +
              '&engine=' + encodeURIComponent(currentEngine);
    if (view) {
      const wgs = PhotoMap.coord.convert(view.lat, view.lon, 'wgs84', view.system || 'wgs84');
      url += '&lat=' + wgs.lat.toFixed(6) + '&lon=' + wgs.lon.toFixed(6);
    }
    const res = await fetch(url);
    const data = await res.json();
    const hits = (data && data.results) || [];
    if (!hits.length) {
      renderLocateHits([]);
      alert('没找到「' + keyword + '」，换个说法试试');
      return;
    }
    renderLocateHits(hits);
    /* 只有一条时直接落点，不用让用户多点一次 */
    if (hits.length === 1) {
      const moved = toOverlay(hits[0].lat, hits[0].lon);
      setPoint(moved.lat, moved.lon);
      renderLocateHits([]);
    }
  } catch (err) {
    alert('搜索失败：' + err.message);
  } finally {
    button.disabled = false;
  }
}

document.getElementById('locate-search-go').addEventListener('click', function () {
  if (locateMap && locateMap.search) locateMap.search(locateSearch.value.trim());
});

/* AI 识别：模型只给地名，地名再走一次地理编码换成坐标。 */
document.getElementById('locate-ai').addEventListener('click', async function () {
  if (!locateAiKey) return;
  const button = this;
  button.disabled = true;
  const original = button.textContent;
  button.textContent = '识别中…';
  try {
    const res = await fetch('/api/ai/locate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key: locateAiKey, session: SESSION })
    });
    if (!res.ok) {
      const detail = await res.text();
      throw new Error('HTTP ' + res.status + ' ' + detail.slice(0, 120));
    }
    const data = await res.json();
    const names = data.suggestions || [];
    if (!names.length) {
      alert('这张照片里没看出明显的地点线索，换一张试试。');
      return;
    }
    /* 服务端已经把地名解析成坐标（places），直接落点，不用再搜一次。
     * 没有坐标的地名退回「填进搜索框」，让用户自己搜。
     *
     * 结果渲染进 #locate-hits（搜索结果那一栏），**不要动 #locate-cands**：
     * 那一栏是证据候选（目录地名、人工标定、时间插值……），
     * 以前 AI 识别直接覆盖它，用户点一次就把候选全冲没了。 */
    const places = data.places || [];
    const hits = places.map(function (place) {
      return {
        label: place.name,
        detail: place.label || '',
        lat: place.lat,
        lon: place.lon
      };
    });
    const unresolved = names.filter(function (name) {
      return !places.some(function (place) { return place.name === name; });
    });
    if (hits.length) {
      renderLocateHits(hits);
      /* 只有一条时直接落点，不用让用户多点一次 */
      if (hits.length === 1) {
        const moved = toOverlay(hits[0].lat, hits[0].lon);
        setPoint(moved.lat, moved.lon);
        renderLocateHits([]);
        /* 落点后说清楚这是 AI 认的地名 —— 标记落在地图上，
           用户不看到这句就不知道 AI 认为这是哪儿。 */
        locateAiNote = 'AI 认出这处像是「' + hits[0].label + '」，可以拖动微调。';
        renderAiNote();
      }
    }
    if (unresolved.length) {
      /* 解析不出坐标的地名：填进搜索框，让用户点「搜索」自己挑 */
      locateSearch.value = unresolved[0];
      if (!hits.length) {
        alert('AI 猜的是「' + unresolved.join('、') + '」，但没能定位到具体位置，已填进搜索框。');
      }
    }
    /* 候选列表里现在多了「AI 识别地名」这一类，拉一次新数据让它出现 */
    await refreshNow();
    const updated = PENDING.find(function (p) { return p.key === locateAiKey; });
    if (updated) renderLocateCandidates(updated);
  } catch (err) {
    alert('AI 识别失败：' + err.message);
  } finally {
    button.disabled = false;
    button.textContent = original;
  }
});

/* 批量 AI 识别（2026-12-19）。
   * 只给「待确认」的照片猜地名 —— 已定位的不需要猜；
   * 一次最多 30 张（与服务端 MAX_AI_BATCH 一致），多了提示分批；
   * 识别前必须确认：每张照片都会发给外部模型，会产生 API 费用。
   这条是 opt-in 的显式操作，不点不发 —— 与 README 的隐私承诺一致。 */
async function batchRecognize(keys, sourceLabel) {
  const pending = PENDING.filter(function (p) { return keys.indexOf(p.key) >= 0; });
  if (!pending.length) {
    PhotoMap.toast('这一组没有待确认的照片');
    return;
  }
  const limit = 30;
  if (pending.length > limit) {
    PhotoMap.toast('一次最多识别 ' + limit + ' 张，请分批操作');
    return;
  }
  const tip =
    '把「' + (sourceLabel || '选中的') + '」这 ' + pending.length + ' 张照片发给 AI 识别地名？\n\n' +
    '· 每张照片都会压缩后上传到外部模型，会产生 API 用量费用；\n' +
    '· 不点这一步不会上传任何照片；\n' +
    '· 识别结果只是候选，仍需你确认后才写进照片。';
  if (!window.confirm(tip)) return;

  const buttonText = 'AI 识别中…';
  const holder = document.getElementById('activity-text');
  const previous = holder ? holder.textContent : '';
  if (holder) holder.textContent = '正在识别 ' + pending.length + ' 张照片的地名，请稍候…';
  try {
    const res = await fetch('/api/ai/locate-batch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        keys: pending.map(function (p) { return p.key; }),
        session: SESSION
      })
    });
    if (!res.ok) {
      const detail = await res.text();
      throw new Error('HTTP ' + res.status + ' ' + detail.slice(0, 120));
    }
    const data = await res.json();
    const failed = data.failed || 0;
    const succeeded = data.succeeded || 0;
    if (succeeded) {
      /* 候选列表里多了「AI 识别地名」这类，拉一次新数据让它们出现 */
      await refreshNow();
    }
    if (failed) {
      const bad = (data.results || []).filter(function (r) { return !r.ok; });
      const names = bad.slice(0, 3).map(function (r) { return r.name || r.key; });
      PhotoMap.toast('识别完成：' + succeeded + ' 张成功，' + failed + ' 张失败' +
        (names.length ? '（' + names.join('、') + (bad.length > 3 ? '…' : '') + '）' : ''));
    } else {
      PhotoMap.toast('已识别 ' + succeeded + ' 张照片的地名');
    }
  } catch (err) {
    PhotoMap.toast('批量识别失败：' + err.message);
  } finally {
    if (holder) holder.textContent = previous;
  }
}

locateSearch.addEventListener('keydown', function (event) {
  if (event.key !== 'Enter') return;
  event.preventDefault();
  if (locateMap && locateMap.search) locateMap.search(locateSearch.value.trim());
});

function closeLocate() {
  destroyOverlayMap();
  overlayEl.hidden = true;
  renderLocateHits([]);
  locateTarget = null;
  locateToken = '';
  locateMode = 'single';
  locateGroup = null;
  locateMembers = [];
  locateTokens = {};
  document.getElementById('locate-ok').blur();
  document.getElementById('locate-cancel').blur();
}

document.getElementById('locate-cancel').addEventListener('click', closeLocate);

document.getElementById('locate-ok').addEventListener('click', async function () {
  /* 只有浮层确实开着时才写入 */
  if (overlayEl.hidden) return;
  if (!locateMap) return;
  const point = locateMap.getPoint();
  const button = this;
  const original = button.textContent;
  button.disabled = true;
  button.textContent = '保存中…';
  try {
    if (locateMode === 'single') {
      if (!locateTarget) throw new Error('没有选中的照片');
      if (!locateToken) {
        alert('这个页面没有拿到定位令牌，请刷新页面后再试。');
        return;
      }
      const res = await fetch('/api/locate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          key: locateTarget.key,
          lat: point.lat,
          lon: point.lon,
          system: overlayEngine,
          session: SESSION,
          token: locateToken,
          write_exif: writeExif
        })
      });
      if (!res.ok) throw new Error('HTTP ' + res.status);
    } else if (locateMode === 'multi') {
      /* 多选：整批钉到浮层当前点（服务端按 system 折回 WGS-84） */
      const items = locateMembers.map(function (k) {
        return { key: k, token: locateTokens[k] };
      });
      const res = await fetch('/api/locate/batch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          mode: 'same',
          target: { lat: point.lat, lon: point.lon },
          system: overlayEngine,
          items: items,
          session: SESSION
        })
      });
      const data = await res.json().catch(function () { return {}; });
      if (!res.ok) throw new Error('HTTP ' + res.status);
      if (data.errors && data.errors.length) {
        alert('有 ' + data.errors.length + ' 张没有写成功：' + data.errors[0].error);
      }
    } else if (locateMode === 'same') {
      /* 浮层底图的基准换算回列表用的基准 */
      const target = PhotoMap.coord.convert(point.lat, point.lon, PHOTO_SYSTEM, overlayEngine);
      await applyGroupSame(locateGroup, target);
    } else if (locateMode === 'shift') {
      const target = PhotoMap.coord.convert(point.lat, point.lon, PHOTO_SYSTEM, overlayEngine);
      await applyGroupShift(locateGroup, target);
    }
    const chosen = PhotoMap.coord.convert(point.lat, point.lon, 'wgs84', overlayEngine);
    rememberLocatePoint(chosen.lat, chosen.lon);
    closeLocate();
    version = -1;   // 强制下次轮询拉取最新数据
    await refreshNow();
  } catch (err) {
    const message = err.message === 'HTTP 409'
      ? '服务已经重启过，请刷新页面后再试。'
      : '保存位置失败：' + err.message;
    alert(message);
  } finally {
    button.disabled = false;
    button.textContent = original;
  }
});

/* 清除定位：删掉人工标定的位置，照片退回相机 GPS（或回到待确认）。 */
document.getElementById('locate-clear').addEventListener('click', async function () {
  if (overlayEl.hidden || !locateTarget || locateMode !== 'single') return;
  const button = this;
  button.disabled = true;
  try {
    const token = await openToken(locateTarget.key);
    if (!token) throw new Error('这个页面没有拿到定位令牌，请刷新页面后再试。');
    const res = await fetch('/api/locate/clear', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        key: locateTarget.key,
        token: token,
        session: SESSION,
        write_exif: writeExif
      })
    });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    closeLocate();
    version = -1;
    await refreshNow();
  } catch (err) {
    alert('清除位置失败：' + err.message);
  } finally {
    button.disabled = false;
  }
});

/* 直接输入经纬度：按当前底图的基准解释。 */
document.getElementById('locate-coord-input').addEventListener('keydown', function (event) {
  if (event.key !== 'Enter') return;
  event.preventDefault();
  const text = this.value.replace(/，/g, ',');
  const parts = text.split(',');
  if (parts.length !== 2) {
    alert('坐标格式：纬度, 经度');
    return;
  }
  const lat = parseFloat(parts[0]);
  const lon = parseFloat(parts[1]);
  if (!isFinite(lat) || !isFinite(lon) || lat < -90 || lat > 90 || lon < -180 || lon > 180) {
    alert('坐标超出范围');
    return;
  }
  setPoint(lat, lon);
});

/* 主地图里点了「?」标记 → 打开同一个确认浮层 */
window.addEventListener('message', function (event) {
  /* 只认同源 iframe 发来的消息，别被别的页面/窗口冒充 */
  if (event.origin !== window.location.origin) return;
  if (!frame.contentWindow || event.source !== frame.contentWindow) return;
  const data = event.data;
  if (!data) return;
  if (data.type === 'photonmap:edit-point') {
    applyEditPoint(data.lat, data.lon, data.system);
    return;
  }
  if (data.type === 'photonmap:view' && viewRequestResolve) {
    const resolve = viewRequestResolve;
    viewRequestResolve = null;
    resolve({ lat: data.lat, lon: data.lon, system: data.system || null });
    return;
  }
  if (data.type === 'photonmap:pending-click') {
    const photo = PENDING.find(function (p) { return p.key === data.key; });
    if (photo) openLocate(photo.key);
    return;
  }
  /* 胶卷里多选后点「移动到…」 */
  if (data.type === 'photonmap:move-photos') {
    openLocateMany(data.keys || []);
    return;
  }
  /* 主地图上把单张照片拖到了新位置，用户点了「保存」 */
  if (data.type === 'photonmap:drag-move') {
    saveDraggedPhoto(data);
    return;
  }
  /* 右键单张照片 →「改动位置」/「定位到这里…」：复用现成的确认浮层 */
  if (data.type === 'photonmap:edit-location') {
    if (data.key) openLocate(data.key);
    return;
  }
  /* 右键照片 / 胶卷「删除所选」 */
  if (data.type === 'photonmap:trash-photos') {
    openTrashConfirm(data.keys || []);
    return;
  }
  /* 右键地图空白 / 胶卷「+ 添加照片」 */
  if (data.type === 'photonmap:add-photos') {
    openImport(data);
  }
  /* 地图 iframe 导入地理文件后回报的地点列表 */
  if (data.type === 'photonmap:places') {
    renderPlaces(data.places);
    return;
  }
  /* 新版：按 KML 内部 Folder 分组的地图项列表（含显隐状态） */
  if (data.type === 'photonmap:geo-items') {
    renderGeoItems(data.items, { labels: data.labels });
    return;
  }
  /* iframe 确认收到了地理文件快照：这时才把指纹记下来，
     下一轮内容没变化就不用再发（见 loadGeoFiles 上面的说明）。 */
  if (data.type === 'photonmap:geofiles-ack') {
    if (GEO_PENDING_FINGERPRINT !== null) {
      GEO_FINGERPRINT = GEO_PENDING_FINGERPRINT;
      GEO_PENDING_FINGERPRINT = null;
    }
    GEO_ACK_ROUNDS = 0;
    return;
  }
  /* 地图左上角「导入」按钮选好的文件：入库交给这一侧 */
  if (data.type === 'photonmap:geo-files-picked') {
    importPickedFiles(data.files);
    return;
  }
  /* 地图左上角「导出」的文件内容：桌面默认写盘到导出目录，其余走浏览器下载/另存为 */
  if (data.type === 'photonmap:export-file') {
    handleMapExport(data.info);
    return;
  }
});

/* ---------------------------------------------------------------- 移到回收站 */

const trashConfirmEl = document.getElementById('trash-confirm');
let trashTargetKeys = [];

function findPhotoByKey(key) {
  return PHOTOS.find(function (p) { return p.key === key; }) ||
         PENDING.find(function (p) { return p.key === key; }) || null;
}

/* 删除是这次唯一会动用户原文件的动作，所以要先看清删的是哪几张。
   不用 window.confirm()：它只能给一行文字，认不出照片。 */
function openTrashConfirm(keys) {
  keys = (keys || []).filter(Boolean);
  if (!keys.length) return;
  trashTargetKeys = keys;

  const host = document.getElementById('trash-confirm-list');
  host.innerHTML = '';
  const LIMIT = 12;
  keys.slice(0, LIMIT).forEach(function (key) {
    const photo = findPhotoByKey(key);
    const row = document.createElement('div');
    row.className = 'pm-file-row';
    const img = document.createElement('img');
    img.loading = 'lazy';
    img.decoding = 'async';
    img.alt = '';
    if (photo && photo.thumb) {
      img.src = photo.thumb;
    } else if (photo && photo.kind === 'video') {
      img.className = 'video-placeholder';
      img.title = '视频（暂时取不到封面）';
    }
    const nm = document.createElement('span');
    nm.className = 'nm';
    nm.textContent = photo ? photo.name : key;
    nm.title = nm.textContent;
    row.appendChild(img);
    row.appendChild(nm);
    host.appendChild(row);
  });
  if (keys.length > LIMIT) {
    const more = document.createElement('div');
    more.className = 'pm-file-row';
    const nm = document.createElement('span');
    nm.className = 'nm';
    nm.textContent = '…等共 ' + keys.length + ' 张';
    more.appendChild(nm);
    host.appendChild(more);
  }

  document.getElementById('trash-confirm-count').textContent = String(keys.length);
  document.getElementById('trash-confirm-status').textContent = '';
  const ok = document.getElementById('trash-confirm-ok');
  ok.disabled = false;
  ok.textContent = '移到回收站';
  trashConfirmEl.hidden = false;
}

function closeTrashConfirm() {
  trashConfirmEl.hidden = true;
  trashTargetKeys = [];
}

document.getElementById('trash-confirm-cancel').addEventListener('click', closeTrashConfirm);

document.getElementById('trash-confirm-ok').addEventListener('click', async function () {
  const keys = trashTargetKeys.slice();
  if (!keys.length) return;
  const button = this;
  const status = document.getElementById('trash-confirm-status');
  button.disabled = true;
  button.textContent = '处理中…';
  status.textContent = '';
  /* 先把照片从界面上摘掉，再去问服务器（乐观更新）。
     以前是「等服务器搬完文件 → 再刷新界面」，几十 MB 的照片要几百毫秒，
     几千张的目录还要重扫好几秒 —— 用户看到的就是按了删除半天没反应。
     现在点完立刻消失，服务器那边已经把索引摘掉、文件在后台慢慢搬。 */
  const removedKeys = new Set(keys);
  const beforePhotos = PHOTOS;
  const beforePending = PENDING;
  PHOTOS = PHOTOS.filter(function (p) { return !removedKeys.has(p.key); });
  PENDING = PENDING.filter(function (p) { return !removedKeys.has(p.key); });
  closeTrashConfirm();
  await applyPhotos();
  PhotoMap.toast('已移到回收站 ' + keys.length + ' 张');
  try {
    /* 批量写入要令牌：每张照片一枚，服务端先整体验一遍再动手 */
    const tokens = await openTokens(keys);
    const items = keys
      .filter(function (key) { return tokens[key]; })
      .map(function (key) { return { key: key, token: tokens[key] }; });
    if (!items.length) throw new Error('没有拿到令牌，请刷新页面后再试');

    const res = await fetch('/api/photos/trash', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session: SESSION, items: items })
    });
    if (res.status === 409) throw new Error('服务已经重启过，请刷新页面后再试');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    const errors = data.errors || [];
    if (errors.length) {
      PhotoMap.toast('有 ' + errors.length + ' 张没能移进回收站');
      console.warn('移到回收站失败：', errors);
    }
    /* 让轮询去同步真实的库状态（服务端可能少移了几张） */
    version = -1;
    await refreshNow();
    renderTrash();
  } catch (err) {
    /* 请求本身失败了：照片可能还在磁盘上，把界面上摘掉的放回去，
       别让用户以为删掉了。 */
    PHOTOS = beforePhotos;
    PENDING = beforePending;
    await applyPhotos();
    button.disabled = false;
    button.textContent = '移到回收站';
    alert('移到回收站失败：' + err.message);
  }
});

/* ---------------------------------------------------------------- 添加照片 */

const importEl = document.getElementById('import');
const IMPORT_EXTS = ['.jpg', '.jpeg', '.heic', '.heif', '.png', '.tif', '.tiff',
                     '.webp', '.dng', '.livp'];
/* 与服务端 importer.MAX_IMPORT_BYTES / MAX_IMPORT_BATCH 对齐：
   先在前端拦一道，省得几十 MB 白上传一次再被拒 */
const IMPORT_MAX_BYTES = 50 * 1024 * 1024;
const IMPORT_MAX_FILES = 50;

let importFiles = [];
let importBusy = false;
let importCancelled = false;

function extOf(name) {
  const text = String(name || '');
  const index = text.lastIndexOf('.');
  return index < 0 ? '' : text.slice(index).toLowerCase();
}

function formatSize(bytes) {
  const n = Number(bytes) || 0;
  if (n >= 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + ' MB';
  if (n >= 1024) return Math.round(n / 1024) + ' KB';
  return n + ' B';
}

function dirOf(path) {
  return String(path || '').replace(/[\\/][^\\/]*$/, '');
}

function formatWhen(iso) {
  const when = new Date(iso);
  if (isNaN(when.getTime())) return '';
  function pad(n) { return n < 10 ? '0' + n : String(n); }
  return pad(when.getMonth() + 1) + '-' + pad(when.getDate()) +
         ' ' + pad(when.getHours()) + ':' + pad(when.getMinutes());
}

/* 胶卷传来的 folder 是服务端 _folder_label 的结果：单根目录时是相对路径，
   多根目录时带「根名/」前缀（同名根还带 #序号）。拆回 (root, sub)。 */
function matchFolder(folder, roots) {
  let text = String(folder || '').replace(/\\/g, '/').replace(/^\/+|\/+$/g, '');
  if (!text || !roots.length) return null;
  if (roots.length === 1) return { root: roots[0], sub: text };
  text = text.replace(/^([^/#]+)#\d+(?=$|\/)/, '$1');   // 去掉同名根的 #序号
  const slash = text.indexOf('/');
  const head = slash < 0 ? text : text.slice(0, slash);
  const rest = slash < 0 ? '' : text.slice(slash + 1);
  const hit = roots.find(function (root) {
    const base = String(root).replace(/\\/g, '/').replace(/\/+$/, '');
    return base.slice(base.lastIndexOf('/') + 1) === head;
  });
  return hit ? { root: hit, sub: rest } : null;
}

async function fillImportRoots(preferredFolder) {
  const select = document.getElementById('import-root');
  let roots = FOLDER_ROOTS;
  if (!roots.length) {
    try {
      const res = await fetch('/api/folders', { cache: 'no-store' });
      roots = (await res.json()).roots || [];
      FOLDER_ROOTS = roots;
    } catch (err) {
      roots = [];
    }
  }
  select.innerHTML = '';
  roots.forEach(function (root) {
    const option = document.createElement('option');
    option.value = root;
    option.textContent = root;
    option.title = root;
    select.appendChild(option);
  });

  let chosen = null;
  const fromMessage = matchFolder(preferredFolder, roots);
  if (fromMessage) {
    chosen = fromMessage;
  } else {
    /* 记住上次导入的位置，比每次从第一个根目录开始省事 */
    let remembered = null;
    try { remembered = JSON.parse(localStorage.getItem('photonmap.lastImport') || 'null'); } catch (e) {}
    if (remembered && roots.indexOf(remembered.root) >= 0) {
      chosen = { root: remembered.root, sub: remembered.sub || '' };
    }
  }
  select.value = chosen ? chosen.root : (roots[0] || '');
  document.getElementById('import-sub').value = chosen ? chosen.sub : '';
}

function resetImport() {
  importEl.hidden = true;
  importFiles = [];
  importBusy = false;
  importCancelled = false;
  document.getElementById('import-list').innerHTML = '';
  document.getElementById('import-progress').textContent = '';
  document.getElementById('import-file').value = '';
  const ok = document.getElementById('import-ok');
  ok.disabled = true;
  ok.textContent = '导入';
  const cancel = document.getElementById('import-cancel');
  cancel.disabled = false;
  cancel.textContent = '取消';
}

async function openImport(msg) {
  /* iframe 给的是当前底图基准，先折回 WGS-84：服务端只认这个基准 */
  const point = PhotoMap.coord.convert(
    Number(msg.lat), Number(msg.lon), 'wgs84', msg.system || 'wgs84'
  );
  const usable = isFinite(point.lat) && isFinite(point.lon) &&
                 point.lat >= -90 && point.lat <= 90 && point.lon >= -180 && point.lon <= 180;
  const text = usable ? point.lat.toFixed(6) + ', ' + point.lon.toFixed(6) : '';
  document.getElementById('import-coord').textContent =
    text ? text + '（WGS-84）' : '未指定，导入后进待确认';
  document.getElementById('import-coord-input').value = text;

  importFiles = [];
  importBusy = false;
  importCancelled = false;
  document.getElementById('import-list').innerHTML = '';
  document.getElementById('import-progress').textContent = '';
  document.getElementById('import-file').value = '';
  document.getElementById('import-ok').disabled = true;
  document.getElementById('import-ok').textContent = '导入';
  document.getElementById('import-cancel').disabled = false;
  document.getElementById('import-cancel').textContent = '取消';

  await fillImportRoots(msg.folder || '');
  importEl.hidden = false;
}

/* 留空 = 不写坐标（照片进待确认队列）；填了就必须合法 */
function readImportCoords() {
  const text = document.getElementById('import-coord-input').value.replace(/，/g, ',').trim();
  if (!text) return null;
  const parts = text.split(',');
  if (parts.length !== 2) throw new Error('坐标要写成「纬度, 经度」');
  const lat = Number(parts[0]);
  const lon = Number(parts[1]);
  if (!isFinite(lat) || !isFinite(lon)) throw new Error('坐标不是数字');
  if (lat < -90 || lat > 90 || lon < -180 || lon > 180) throw new Error('坐标超出范围');
  return { lat: lat, lon: lon };
}

function addImportFiles(fileList) {
  const progress = document.getElementById('import-progress');
  Array.prototype.forEach.call(fileList || [], function (file) {
    if (importFiles.length >= IMPORT_MAX_FILES) {
      progress.textContent = '一次最多 ' + IMPORT_MAX_FILES + ' 张，其余的请分批导入';
      return;
    }
    const ext = extOf(file.name);
    let reason = '';
    if (IMPORT_EXTS.indexOf(ext) < 0) reason = '不支持的类型 ' + (ext || '（无扩展名）');
    else if (file.size > IMPORT_MAX_BYTES) reason = '超过 50MB 上限';
    else if (!file.size) reason = '空文件';
    importFiles.push({ file: file, reason: reason, state: reason ? 'err' : '', stateText: '' });
  });
  renderImportList();
}

function setRowState(item, state, text) {
  item.state = state;
  item.stateText = text;
  if (item.row) {
    item.row.className = 'pm-file-row' + (state ? ' ' + state : '');
    if (item.statusEl) item.statusEl.textContent = text;
  }
}

function renderImportList() {
  const host = document.getElementById('import-list');
  host.innerHTML = '';
  importFiles.forEach(function (item, index) {
    const row = document.createElement('div');
    row.className = 'pm-file-row' + (item.state ? ' ' + item.state : '');
    item.row = row;
    const nm = document.createElement('span');
    nm.className = 'nm';
    nm.textContent = item.file.name;
    nm.title = item.file.name;
    const st = document.createElement('span');
    st.className = 'st';
    st.textContent = item.stateText || item.reason || formatSize(item.file.size);
    item.statusEl = st;
    row.appendChild(nm);
    row.appendChild(st);
    if (!importBusy) {
      const rm = document.createElement('button');
      rm.type = 'button';
      rm.className = 'rm';
      rm.textContent = '×';
      rm.title = '从列表里移除';
      rm.addEventListener('click', function () {
        importFiles.splice(index, 1);
        renderImportList();
      });
      row.appendChild(rm);
    }
    host.appendChild(row);
  });
  const ready = importFiles.filter(function (item) { return !item.reason; }).length;
  const ok = document.getElementById('import-ok');
  ok.disabled = !ready || importBusy;
  ok.textContent = ready ? '导入 ' + ready + ' 张' : '导入';
}

function readFileAsBase64(file) {
  return new Promise(function (resolve, reject) {
    const reader = new FileReader();
    reader.onload = function () {
      const text = String(reader.result || '');
      const comma = text.indexOf(',');
      resolve(comma >= 0 ? text.slice(comma + 1) : text);
    };
    reader.onerror = function () { reject(new Error('读取文件失败')); };
    reader.readAsDataURL(file);
  });
}

document.getElementById('import-pick').addEventListener('click', function () {
  document.getElementById('import-file').click();
});

document.getElementById('import-file').addEventListener('change', function () {
  addImportFiles(this.files);
  this.value = '';          // 清空才能再次选中同一批文件
});

document.getElementById('import-cancel').addEventListener('click', function () {
  if (importBusy) {
    /* 上传中点取消 = 停止后续，已经传上去的不回滚 */
    importCancelled = true;
    this.textContent = '停止中…';
    this.disabled = true;
    return;
  }
  resetImport();
});

document.getElementById('import-ok').addEventListener('click', async function () {
  if (importBusy) return;
  let point;
  try {
    point = readImportCoords();
  } catch (err) {
    alert(err.message);
    return;
  }
  const root = document.getElementById('import-root').value;
  const sub = document.getElementById('import-sub').value.trim();
  if (!root) {
    alert('还没有照片文件夹，请先在右上角 ⚙ 里添加。');
    return;
  }
  const queue = importFiles.filter(function (item) { return !item.reason; });
  if (!queue.length) return;

  importBusy = true;
  importCancelled = false;
  document.getElementById('import-cancel').textContent = '停止';
  renderImportList();

  const progress = document.getElementById('import-progress');
  let done = 0;
  let failed = 0;
  /* 串行上传：base64 会让体积涨 37%，并发几张就能把服务端内存顶到几百 MB */
  for (let i = 0; i < queue.length; i++) {
    if (importCancelled) break;
    const item = queue[i];
    progress.textContent = '正在导入 ' + (i + 1) + '/' + queue.length;
    setRowState(item, '', '上传中…');
    try {
      const data = await readFileAsBase64(item.file);
      const payload = {
        session: SESSION, root: root, sub: sub, name: item.file.name, data: data
      };
      if (point) { payload.lat = point.lat; payload.lon = point.lon; payload.system = 'wgs84'; }
      const res = await fetch('/api/photos/import', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      const body = await res.json().catch(function () { return {}; });
      if (res.status === 409) throw new Error('服务已经重启过，请刷新页面后再试');
      if (!res.ok || body.ok === false) throw new Error(body.error || ('HTTP ' + res.status));
      done++;
      setRowState(item, 'ok', body.name && body.name !== item.file.name
        ? '已导入为 ' + body.name : '已导入');
    } catch (err) {
      failed++;
      setRowState(item, 'err', err.message || '失败');
    }
  }

  importBusy = false;
  progress.textContent = '';
  const cancel = document.getElementById('import-cancel');
  cancel.disabled = false;
  cancel.textContent = '取消';
  renderImportList();

  try {
    localStorage.setItem('photonmap.lastImport', JSON.stringify({ root: root, sub: sub }));
  } catch (e) {}

  if (done) {
    version = -1;
    await refreshNow();
    await renderTrash();
  }
  let message = '已导入 ' + done + ' 张';
  if (failed) message += '，' + failed + ' 张没成功';
  if (importCancelled) message += '（已停止，剩下的没有上传）';
  alert(message);
  /* 全成功就收起来；有失败就留着，好看清哪几张、什么原因 */
  if (!failed) resetImport();
});

/* ---------------------------------------------------------------- 回收站 */

document.getElementById('trash-head').addEventListener('click', async function (event) {
  /* 点「清空」不要顺手把列表也展开了 */
  if (event.target && event.target.id === 'trash-purge-all') return;
  const list = document.getElementById('trash-list');
  list.hidden = !list.hidden;
  if (!list.hidden) await renderTrash();
});

/* 一键清空回收站：不可恢复，所以要再确认一次 */
document.getElementById('trash-purge-all').addEventListener('click', async function (event) {
  event.stopPropagation();
  const button = this;
  let count = 0;
  try {
    const res = await fetch('/api/trash', { cache: 'no-store' });
    count = ((await res.json()).items || []).length;
  } catch (err) {
    alert('读取回收站失败：' + err.message);
    return;
  }
  if (!count) return;
  if (!window.confirm('清空回收站里的 ' + count + ' 张照片？这一步不可恢复。')) return;
  button.disabled = true;
  try {
    const res = await fetch('/api/trash/purge-all', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session: SESSION })
    });
    const body = await res.json().catch(function () { return {}; });
    if (!res.ok || body.ok === false) throw new Error(body.error || ('HTTP ' + res.status));
    /* 删除在后台跑（2026-12-09）：接口立刻返回，文件一个个删。
       进度由侧栏的活动条显示（/api/trash 的 jobs 字段）。 */
    PhotoMap.toast('正在清空回收站 ' + (body.pending || count) + ' 张…');
    version = -1;
    await refreshNow();
    await renderTrash();
  } catch (err) {
    alert('清空失败：' + err.message);
  } finally {
    button.disabled = false;
  }
});

/* 列表折叠时只更新计数（一次轻量 GET），展开时才渲染条目 */
/* 照片回收站的保留期，与服务端 photonmap/trash.py 的 TRASH_TTL_DAYS 对齐。
   只用来给用户看「还剩几天」，真正的清理在服务端。 */
const PHOTO_TRASH_TTL_DAYS = 30;

/* 还剩几天过期。时间戳读不懂时返回 null —— 这一条就不显示期限，
   不猜也不编。与服务端一致：向上取整，刚删显示 30 天。 */
function trashDaysLeft(deletedAt) {
  if (!deletedAt) return null;
  const stamp = Date.parse(deletedAt);
  if (!Number.isFinite(stamp)) return null;
  const left = (stamp + PHOTO_TRASH_TTL_DAYS * 86400000 - Date.now()) / 86400000;
  if (left <= 0) return 0;
  return Math.ceil(left);
}

async function renderTrash() {
  let items = [];
  let jobs = {};
  try {
    const res = await fetch('/api/trash', { cache: 'no-store' });
    const data = await res.json();
    items = data.items || [];
    jobs = data.jobs || {};
  } catch (err) {
    return;
  }
  /* 后台任务的进度（删除照片的搬运）：让用户知道「还在搬」，不是卡住了 */
  updateActivity(jobs);
  /* 指纹：内容没变就不重建 DOM。回收站区每 2 秒跟着轮询刷一次，
     不挡一下的话列表会反复重建 —— 用户的滚动位置会被拉回顶部。

     **只在真的渲染完才记指纹**：列表收起时下面会直接 return（不渲染行），
     这时候要是把指纹记下了，等用户展开时内容没变 → 指纹相同 → 又 return
     → 行永远出不来。2026-12-09 就是这么把 CI 弄红的（本地能过是因为
     展开那一刻内容恰好又变了）。 */
  const fingerprint = JSON.stringify(items.map(function (item) {
    return [item.id, item.name, item.deleted_at, item.size, item.days_left];
  }));
  const list = document.getElementById('trash-list');
  if (list.hidden) {
    /* 收着：不渲染，也不记指纹 —— 展开时一定要渲染一次 */
    return;
  }
  if (fingerprint === PHOTO_TRASH_FINGERPRINT) return;
  PHOTO_TRASH_FINGERPRINT = fingerprint;

  document.getElementById('trash-count').textContent = String(items.length);
  const purgeAll = document.getElementById('trash-purge-all');
  purgeAll.hidden = items.length === 0;
  purgeAll.textContent = items.length > 1 ? '清空（' + items.length + '）' : '清空';

  list.innerHTML = '';
  if (!items.length) {
    const empty = document.createElement('div');
    empty.className = 'hint';
    empty.textContent = '回收站是空的';
    list.appendChild(empty);
    return;
  }
  items.forEach(function (item) {
    const row = document.createElement('div');
    row.className = 'trash-row';

    const img = document.createElement('img');
    img.loading = 'lazy';
    img.decoding = 'async';
    img.alt = '';
    if (item.thumb) img.src = item.thumb;

    const meta = document.createElement('div');
    meta.className = 'meta';
    const nm = document.createElement('div');
    nm.className = 'nm';
    nm.textContent = item.name;
    nm.title = item.origin || item.name;
    const hint = document.createElement('div');
    hint.className = 'hint';
    hint.textContent = [dirOf(item.origin), formatWhen(item.deleted_at), formatSize(item.size)]
      .filter(Boolean).join(' · ');
    hint.title = item.origin || '';
    meta.appendChild(nm);
    meta.appendChild(hint);

    const acts = document.createElement('div');
    acts.className = 'acts';
    const restore = document.createElement('button');
    restore.type = 'button';
    restore.textContent = '还原';
    const purge = document.createElement('button');
    purge.type = 'button';
    purge.className = 'danger';
    purge.textContent = '彻底删除';

    async function act(path, okMessage) {
      restore.disabled = true;
      purge.disabled = true;
      try {
        const res = await fetch(path, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ session: SESSION, id: item.id })
        });
        const body = await res.json().catch(function () { return {}; });
        if (res.status === 409) throw new Error(body.error || '原目录已经不在了，还原不回去');
        if (!res.ok || body.ok === false) throw new Error(body.error || ('HTTP ' + res.status));
        version = -1;
        await refreshNow();
        await renderTrash();
      } catch (err) {
        restore.disabled = false;
        purge.disabled = false;
        alert(okMessage + '失败：' + err.message);
      }
    }

    restore.addEventListener('click', function () { act('/api/trash/restore', '还原'); });
    purge.addEventListener('click', function () {
      /* 这一步不可恢复，所以要再确认一次 */
      if (!window.confirm('彻底删除 ' + item.name + '？这一步不可恢复。')) return;
      act('/api/trash/purge', '删除');
    });

    acts.appendChild(restore);
    acts.appendChild(purge);
    row.appendChild(img);
    row.appendChild(meta);
    row.appendChild(acts);
    list.appendChild(row);
  });
}

/* Esc 关掉这两个对话框（导入进行中时不关，免得误触丢掉队列） */
document.addEventListener('keydown', function (event) {
  if (event.key !== 'Escape') return;
  /* 目录浏览面板：Esc 等同「取消」——选导出文件夹时要把等待中的导出收尾 */
  const browseEl = document.getElementById('browse');
  if (browseEl && !browseEl.hidden) {
    browseEl.hidden = true;
    const resolve = EXPORT_ONCE_RESOLVE;
    EXPORT_ONCE_RESOLVE = null;
    if (resolve) resolve(null);
    return;
  }
  if (!trashConfirmEl.hidden) { closeTrashConfirm(); return; }
  if (!importEl.hidden && !importBusy) resetImport();
});

/* ---------------------------------------------------------------- 分隔条 */

const splitter = document.getElementById('splitter');
const sideDock = document.getElementById('side-dock');
const sideRestore = document.getElementById('side-restore');

/* 侧栏宽度的取值范围：
   - 下限留 120px，够看见文件名就行，不再被 220px 卡着；
   - 上限给地图留 32px，侧栏可以拉到几乎占满整屏。 */
const SIDE_MIN = 120;
const SIDE_DEFAULT = 300;
/* 拖到这个宽度以内就吸边收起（留一点余量，拖起来不容易误触） */
const SNAP_COLLAPSE = 64;

let sideCollapsed = false;
let lastSideWidth = SIDE_DEFAULT;
/* 当前宽度由 JS 单独记一份，不从 DOM 反读：
   反读要等浏览器把 CSS 变量回写到元素上，回读不及时就会把
   拖出来的正确宽度覆盖回旧值，而且每次抬手都强制一次重排。 */
let currentSideWidth = SIDE_DEFAULT;

function sideMaxWidth() {
  return Math.max(SIDE_MIN, window.innerWidth - 32);
}

function setSideWidth(width, remember) {
  const w = Math.min(Math.max(Math.round(width), SIDE_MIN), sideMaxWidth());
  currentSideWidth = w;
  document.documentElement.style.setProperty('--side-w', w + 'px');
  if (remember) {
    lastSideWidth = w;
    try { localStorage.setItem('photonmap.sideWidth', String(w)); } catch (e) {}
  }
  return w;
}

/* 吸边收起：侧栏宽度归零，地图铺满 */
function collapseSide() {
  if (!sideCollapsed) {
    /* 收起前记住宽度，展开时原样还回来 */
    if (currentSideWidth > 1) lastSideWidth = currentSideWidth;
    currentSideWidth = 0;
  }
  sideCollapsed = true;
  document.body.classList.add('side-collapsed');
}

function expandSide(width) {
  sideCollapsed = false;
  document.body.classList.remove('side-collapsed');
  setSideWidth(width || lastSideWidth || SIDE_DEFAULT, true);
}

function toggleSidebar() {
  if (sideCollapsed) expandSide();
  else collapseSide();
}

(function restoreSideWidth() {
  let saved = 0;
  try { saved = Number(localStorage.getItem('photonmap.sideWidth')) || 0; } catch (e) {}
  if (saved) {
    lastSideWidth = saved;
    setSideWidth(saved, false);
  }
})();

/* 拖动改宽度。
   两个要点：
   1) 拖动期间必须让 iframe 停掉指针事件 —— 指针压在 iframe 上时，
      父文档收不到 pointermove，拖拽当场就断，这是以前
      「左右移动不灵活」的真正原因；
   2) 用 Pointer Events 而不是 mouse 事件，触屏与触控板行为一致。
   单击/双击也在 pointerup 里判，不听 click —— 拖完之后浏览器还会
   补一个 click，拿它当单击就会莫名其妙地吸边。 */
function startResize(event, startWidth, handlers) {
  event.preventDefault();
  const startX = event.clientX;
  /* 收起状态下按下时，宽度直接以指针位置算（侧栏贴着左沿）；
     否则以起始宽度加偏移算。 */
  const startedCollapsed = sideCollapsed;
  const base = startedCollapsed ? 0 : startWidth;
  let moved = false;
  document.body.classList.add('side-dragging');
  try { event.target.setPointerCapture(event.pointerId); } catch (e) {}

  function onMove(e) {
    const dx = e.clientX - startX;
    if (!moved && Math.abs(dx) > 3) moved = true;
    if (!moved) return;
    const w = startedCollapsed ? e.clientX : base + dx;
    if (w <= SNAP_COLLAPSE) {
      /* 拖到左沿：先塌到 0 给出吸边预告，抬手再正式收起 */
      currentSideWidth = 0;
      document.documentElement.style.setProperty('--side-w', '0px');
      return;
    }
    if (sideCollapsed) {
      sideCollapsed = false;
      document.body.classList.remove('side-collapsed');
    }
    setSideWidth(w, false);
  }

  function onUp() {
    document.body.classList.remove('side-dragging');
    document.removeEventListener('pointermove', onMove);
    document.removeEventListener('pointerup', onUp);
    document.removeEventListener('pointercancel', onUp);
    if (!moved) {
      handlers.tap();
      return;
    }
    const current = currentSideWidth;
    if (current <= 1) {
      /* 吸到左沿：正式收起，回到拖动前的宽度 */
      lastSideWidth = base || lastSideWidth;
      collapseSide();
    } else {
      setSideWidth(current, true);
    }
  }

  document.addEventListener('pointermove', onMove);
  document.addEventListener('pointerup', onUp);
  document.addEventListener('pointercancel', onUp);
}

/* 单击与双击的判定：两次按下间隔在 320ms 内算双击。
   分隔条的单击是吸边，双击是回到默认宽度。 */
function tapCounter(handlers) {
  let count = 0;
  let timer = null;
  return function tap() {
    count += 1;
    if (count >= 2) {
      clearTimeout(timer);
      timer = null;
      count = 0;
      handlers.double();
      return;
    }
    clearTimeout(timer);
    timer = setTimeout(function () {
      timer = null;
      count = 0;
      handlers.single();
    }, 320);
  };
}

const splitterTap = tapCounter({
  single: function () { toggleSidebar(); },
  double: function () { expandSide(SIDE_DEFAULT); },
});

splitter.addEventListener('pointerdown', function (event) {
  if (event.button !== 0) return;
  startResize(event, currentSideWidth, {
    tap: splitterTap,
  });
});

/* 键盘也能调：分隔条聚焦后用左右方向键改宽度 */
splitter.addEventListener('keydown', function (event) {
  const step = event.shiftKey ? 40 : 12;
  let next = null;
  if (event.key === 'ArrowLeft') next = (sideCollapsed ? 0 : lastSideWidth) - step;
  else if (event.key === 'ArrowRight') next = (sideCollapsed ? 0 : lastSideWidth) + step;
  if (next === null) return;
  event.preventDefault();
  if (next <= SNAP_COLLAPSE) collapseSide();
  else expandSide(next);
});

/* 侧栏头部的「靠边」按钮：单击就把侧栏贴到左沿收起 */
sideDock.addEventListener('click', function () {
  collapseSide();
});

/* 收起后左沿的把手：单击拉回来，拖动则直接定宽度 */
sideRestore.addEventListener('pointerdown', function (event) {
  if (event.button !== 0) return;
  startResize(event, 0, {
    tap: function () { expandSide(); },
  });
});

/* 窗口尺寸变了，之前记住的宽度可能超范围，重新夹一次 */
window.addEventListener('resize', function () {
  if (sideCollapsed) return;
  setSideWidth(lastSideWidth, false);
});

/* ---------------------------------------------------------------- 轮询 */

let videoThumb = null;

/* 视频首帧截好后：替换侧栏里所有该 key 的图片，并通知地图 iframe 换标记图标 */
function handleVideoThumb(key, thumb, marker) {
  const selector = 'img[data-pm-key="' + (window.CSS && CSS.escape ? CSS.escape(key) : key) + '"]';
  document.querySelectorAll(selector).forEach(function (img) {
    img.src = thumb;
  });
  postToFrame({ type: 'photonmap:thumb-ready', key: key, thumb: thumb, marker: marker });
}

async function refreshNow(skipTokenCheck) {
  /* 增量拉取：把手上已有的 {key: 摘要} 发给服务端，只要差异。
     几千张照片的全量 JSON 有好几 MB，每两秒传一遍就是几 MB 的来回。

     再往前一步：内容没变时连摘要字典都不必传。服务端有个数据代号
     （行内容任何变化才加一），带上它就能让服务端回一句「没变」。
     5000 张时摘要字典约 210KB，上下行各一趟；短路后只剩几十字节。
     老协议（带 known）仍然保留：代号对不上时用它只拉变化的那几行。 */
  let body;
  if (!skipTokenCheck && knownToken !== null && knownDigests) {
    body = JSON.stringify({ if_token: knownToken, system: PHOTO_SYSTEM });
  } else {
    body = knownDigests
      ? JSON.stringify({ known: knownDigests, system: PHOTO_SYSTEM })
      : JSON.stringify({ system: PHOTO_SYSTEM });
  }

  const res = await fetch('/api/photos/delta', {
    method: 'POST',
    cache: 'no-store',
    headers: { 'Content-Type': 'application/json' },
    body: body,
  });
  const data = await res.json();

  if (typeof data.token === 'number') knownToken = data.token;
  if (data.digests) knownDigests = data.digests;

  /* 内容变了但这次没带 known：立刻用已有摘要再拉一次增量，
     不等下一个轮询周期（否则用户要多等两秒才看到变化）。 */
  if (data.token_mismatch) {
    await refreshNow(true);
    return;
  }

  /* 全量：服务端第一次没收到 known，直接给了完整列表 */
  if (data.photos) {
    PHOTOS = data.photos || [];
    PENDING = data.pending || [];
    PHOTO_SYSTEM = data.system || 'wgs84';
    version = data.version;
    await applyPhotos();
    return;
  }

  /* 增量：只有内容变了才重画 */
  if (!data.changed || !data.changed.length) {
    /* 没有变化，但版本可能动了（结构变了要重算分组） */
    if (data.version !== version) {
      version = data.version;
      await loadGroups();
    }
    return;
  }

  version = data.version;
  applyChanged(data.changed, data.removed || []);
  await applyPhotos();
}

/* 把变更的行并进现有的照片列表。
   changed 里既有新增的也有内容变了的，靠 key 区分。 */
function applyChanged(changed, removed) {
  const byKey = new Map();
  PHOTOS.forEach(function (p) { byKey.set(p.key, p); });
  PENDING.forEach(function (p) { byKey.set(p.key, p); });

  changed.forEach(function (row) {
    const copy = Object.assign({}, row);
    delete copy.digest;
    byKey.set(row.key, copy);
  });

  const removedSet = new Set(removed);
  PHOTOS = [];
  PENDING = [];
  byKey.forEach(function (row) {
    if (removedSet.has(row.key)) return;
    /* 待确认的照片 status 是 'pending'（kind 是 photo/video，不是状态） */
    if (row.status === 'pending') {
      PENDING.push(row);
    } else {
      PHOTOS.push(row);
    }
  });
}

/* 照片列表变了：重画侧栏、通知视频缩略图、重算分组 */
async function applyPhotos() {
  renderLists();
  if (!videoThumb) {
    videoThumb = new PhotoMap.VideoThumb(PHOTOS, {
      session: SESSION,
      onThumb: handleVideoThumb,
    });
  } else {
    videoThumb.setPhotos(PHOTOS);
  }
  await loadGroups();
}

async function poll() {
  try {
    await refreshNow();
  } catch (err) {
    /* 服务暂时不可用，等下一轮 */
  }
  /* 地理文件与地点回收站也一起刷：回收站里的条目像照片一样会自动过期，
     别的标签页删了东西也该在本页面看到。loadGeoFiles 内部按指纹判断，
     数据没变不会重画地图，开销就是一次本地 GET。 */
  try {
    await loadGeoFiles();
  } catch (err) {
    /* 同上，下一轮再试 */
  }
  /* 照片回收站也刷：照片是**后台**搬进回收站的（删除要即时反馈，
     文件搬运挪到了后台线程），搬完前回收站里还看不到它。
     不刷的话用户会以为没删成功。renderTrash 内部有指纹，不变就不重建 DOM。 */
  try {
    await renderTrash();
  } catch (err) {
    /* 同上，下一轮再试 */
  }
  /* 加载进度：启动时目录大，照片在后台一批批出现。
     **条件不能只看 active**：页面打开时扫描往往还没开始（服务先起来、
     浏览器后打开），服务端此时报 active=false —— 只看 active 的话
     这一轮不查、下一轮也因为 active 还是 false 而不查，
     **轮询永远不会开始**，活动条就一直停在「处理中…」。
     所以用「started（已开始）|| !finished（还没确认结束）」。
     加载完成（finished=true）后自然停下来。 */
  if (LOADING_STATE.started || !LOADING_STATE.finished) {
    try {
      const res = await fetch('/api/loading', { cache: 'no-store' });
      const data = await res.json();
      LOADING_STATE.active = !!data.active;
      LOADING_STATE.done = data.done || 0;
      LOADING_STATE.total = data.total || 0;
      LOADING_STATE.elapsed = data.elapsed || null;
      LOADING_STATE.checked = true;
      LOADING_STATE.finished = !!data.finished;
      LOADING_STATE.started = !!data.started;
      updateActivity({});
    } catch (err) {
      /* 服务暂时不可用，下一轮再试 */
    }
  }
  setTimeout(poll, POLL_MS);
}

buildTabs();
frame.addEventListener('load', function () {
  /* iframe 重新载入（首次打开、切引擎）后重放已注册的地理文件。
     这里必须 force：指纹没变不代表新 iframe 手上有数据。 */
  loadGeoFiles({ force: true });
});
frame.src = engineSrc(currentEngine);
loadGeoFiles({ force: true });
/* 先问一次加载状态：服务是「先起来、后台加载」的，
   页面打开时可能正在生成缩略图 —— 要让用户知道「可以先看」。 */
fetch('/api/loading', { cache: 'no-store' })
  .then(function (res) { return res.json(); })
  .then(function (data) {
    LOADING_STATE.active = !!data.active;
    LOADING_STATE.done = data.done || 0;
    LOADING_STATE.total = data.total || 0;
    LOADING_STATE.elapsed = data.elapsed || null;
    LOADING_STATE.checked = true;
    LOADING_STATE.finished = !!data.finished;
    LOADING_STATE.started = !!data.started;
    updateActivity({});
  })
  .catch(function () { /* 服务还没就绪，下一轮轮询会再问 */ });
/* AI 可用性：服务端在后台算（import anthropic 要好几秒）。
   ready=false 表示还没算完 —— 隔 1.5 秒再问，最多问 20 次。
   **只问一次是不够的**：页面打开那一瞬间后台还没算完，拿到的永远是
   False，「AI 识别地名」按钮就永远不显示。 */
function probeAi(triesLeft) {
  fetch('/api/ai', { cache: 'no-store' })
    .then(function (res) { return res.json(); })
    .then(function (data) {
      if (data.available && !AI_AVAILABLE) {
        AI_AVAILABLE = true;
        const btn = document.getElementById('locate-ai');
        if (btn) btn.hidden = false;
        /* 分组行里的「AI 识别整组」按钮是渲染时按 AI_AVAILABLE 决定
           要不要画的，探测完成得重画一次才会出现 —— 否则后台探测
           虽然成功，界面上却一直看不到批量入口。 */
        renderGroups();
      }
      if (!data.ready && !AI_AVAILABLE && triesLeft > 0) {
        setTimeout(function () { probeAi(triesLeft - 1); }, 1500);
      }
    })
    .catch(function () { /* 算不了就不显示那个按钮 */ });
}
probeAi(20);
poll();

/* 页面关闭 / 跳走时通知本地服务，启动器据此退出（刷新会立刻重连，不会误杀） */
window.addEventListener('pagehide', function () {
  try {
    if (navigator.sendBeacon) {
      navigator.sendBeacon('/api/bye?session=' + encodeURIComponent(SESSION));
    }
  } catch (e) {}
});

/* ---------------------------------------------------------------- 桌面原生菜单桥接

   桌面窗口用 pywebview 的左上角菜单（见 desktop.py）承载低频入口，
   菜单回调通过 window.evaluate_js 调这里；浏览器模式没有原生菜单，
   侧栏入口全部照常显示，这段逻辑也不会被触发。 */
function nativeMenuAction(action) {
  if (!action) return;
  const reveal = function (ids) {
    ids.forEach(function (id) {
      const el = document.getElementById(id);
      if (el) el.setAttribute('data-native-shown', '1');
    });
  };
  const openSettingsAt = function (id) {
    if (settingsPanel.hidden) toggleSettings();
    const el = document.getElementById(id);
    if (el && el.tagName === 'DETAILS') el.open = true;
    if (el) el.scrollIntoView({ block: 'start' });
  };

  if (action.indexOf('engine:') === 0) {
    const engine = action.slice(7);
    const button = document.querySelector('#tabs button[data-engine="' + engine + '"]');
    if (button && !button.disabled) button.click();
    return;
  }
  switch (action) {
    case 'folders':
      openSettingsAt('folder-block');
      break;
    case 'excludes':
      openSettingsAt('folder-block');
      document.getElementById('exclude-add').click();
      break;
    case 'backup':
      openSettingsAt('backup-block');
      break;
    case 'keys':
      openSettingsAt('key-baidu');
      break;
    case 'export-settings':
      openSettingsAt('export-block');
      break;
    case 'write-exif':
      openSettingsAt('write-exif');
      break;
    case 'settings-close':
      if (!settingsPanel.hidden) toggleSettings();
      break;
    case 'trash':
      openSettingsAt('trash-head');
      if (document.getElementById('trash-list').hidden) {
        document.getElementById('trash-head').click();
      }
      break;
    case 'geo-trash':
      openSettingsAt('geo-trash-head');
      if (geoTrashList.hidden) geoTrashHead.click();
      break;
    case 'pending':
      document.getElementById('pending-head').scrollIntoView({ block: 'start' });
      break;
    case 'groups':
      reveal(['groups-head', 'groups-list']);
      document.getElementById('groups-head').scrollIntoView({ block: 'start' });
      break;
    case 'tour':
      document.getElementById('tour-start').click();
      break;
    case 'dock':
      sideDock.click();
      break;
    case 'stats': {
      reveal(['stats-block']);
      const stats = document.getElementById('stats-block');
      stats.open = true;
      stats.scrollIntoView({ block: 'start' });
      break;
    }
    case 'search':
      reveal(['geo-search-bar', 'geo-results']);
      document.getElementById('geo-search').focus();
      break;
  }
}
window.photonmapMenu = nativeMenuAction;

/* pywebview 注入了 window.pywebview 就是桌面原生窗口模式；
   desktop.py 在页面 loaded 后还会补加一次，防止注入晚于本脚本。 */
if (window.pywebview) document.body.classList.add('native-menu-mode');

/* 暴露给端到端测试与调试用的接口。
   IIFE 把内部状态挡住了，测试要看到 PHOTOS / knownDigests 这些就得从这里拿。
   只读用的为主，_pmInternals 里是引用而不是拷贝。 */
window.__photonmap = {
  nativeMenuAction: nativeMenuAction,
  get photos() { return PHOTOS; },
  get pending() { return PENDING; },
  get knownDigests() { return knownDigests; },
  get version() { return version; },
  get photoSystem() { return PHOTO_SYSTEM; },
  get serverKeys() { return SERVER_KEYS; },
  /* 供测试注入照片后重画 */
  setPhotos: function (photos) {
    PHOTOS = photos;
    renderLists();
  },
  /* 供测试注入待确认照片后重画 */
  setPending: function (pending) {
    PENDING = pending;
    renderLists();
  },
  /* 重复照片的折叠状态：供测试断言 */
  get showDuplicates() { return showDuplicates; },
  tourablePhotos: tourablePhotos,
  startTour: startTour,
  stopTour: stopTour,
  /* 时间轴滑块：供端到端测试驱动与断言 */
  timelinePhotos: timelinePhotos,
  seekTimeline: seekTimeline,
  get timelineIndex() { return timelineIndex; },
  refreshNow: refreshNow,
  applyChanged: applyChanged,
  /* 定位浮层：供端到端测试打开并驱动搜索 */
  openLocate: openLocate,
  closeLocate: closeLocate,
  locateSearch: searchOsm,
  /* 删除确认浮层：右键照片才会弹，端到端测试模拟右键很麻烦，
     这里开一个口子让测试走真实界面路径（点确认 → 乐观更新 → 后台搬运）。 */
  openTrashConfirm: openTrashConfirm,
};

})();
