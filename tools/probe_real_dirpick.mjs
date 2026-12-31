/* 真实目录选择器复验：用 CDP 的 DOM.setFileInputFiles 传入真实目录路径，
 * 走浏览器自己的 webkitdirectory 展开逻辑（而不是用 defineProperty 伪造
 * webkitRelativePath），看清单面板是否真的弹出来、里面是否真的列出了文件。
 *
 * 用法: node tools/probe_real_dirpick.mjs <站点URL> <cdp地址> <目录路径>
 */
import fs from 'node:fs';

const BASE = process.argv[2];
const CDP = process.argv[3];
const DIR = process.argv[4];
const SHOT = process.argv[5];   // 可选：把清单面板截一张图存到这里
if (!BASE || !CDP || !DIR) {
  console.error('用法: node probe_real_dirpick.mjs http://127.0.0.1:PORT http://127.0.0.1:CDP <目录路径>');
  process.exit(2);
}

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

const version = await (await fetch(CDP + '/json/version')).json();
const ws = await connect(version.webSocketDebuggerUrl);
const send = makeSender(ws);

const { targetId } = await send('Target.createTarget', { url: 'about:blank' });
const { sessionId } = await send('Target.attachToTarget', { targetId, flatten: true });
const S = (m, p) => send(m, p, sessionId);

await S('Page.enable');
await S('Runtime.enable');
await S('DOM.enable');
await S('Page.navigate', { url: BASE });
await sleep(6000);

/* 找到地图 iframe 里的那个隐藏 file input。
   iframe 是独立文档树，DOM.requestNode 在父帧拿不到子帧节点，
   直接把 Runtime 拿到的 objectId 交给 setFileInputFiles（Playwright
   走目录上传也是这条 CDP 路径）。 */
const objRes = await S('Runtime.evaluate', {
  expression: `document.getElementById('mapframe').contentDocument.querySelector('input[webkitdirectory]')`,
  returnByValue: false
});
const inputObjectId = (objRes.result && objRes.result.objectId) || '';
console.log('找到 file input 对象:', inputObjectId || '(没有)');

/* 关键：用真实目录路径触发浏览器的目录展开 */
const setRes = await S('DOM.setFileInputFiles', {
  objectId: inputObjectId,
  files: [DIR]
});
console.log('setFileInputFiles 目录:', JSON.stringify(setRes));

await sleep(1200);

/* 读一下 input.files 与清单面板 */
const probe = await S('Runtime.evaluate', {
  expression: `(() => {
    const frame = document.getElementById('mapframe');
    const doc = frame.contentDocument;
    const input = doc.querySelector('input[webkitdirectory]');
    const files = Array.from(input.files || []);
    const wrap = doc.querySelector('.pm-geo-pick');
    const rows = Array.from(doc.querySelectorAll('.pm-geo-pick-row'));
    const panel = doc.querySelector('.pm-geo-pick-panel');
    let rect = null;
    if (panel) {
      const r = panel.getBoundingClientRect();
      rect = { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) };
    }
    const cs = wrap ? getComputedStyle(wrap) : null;
    return JSON.stringify({
      fileCount: files.length,
      rels: files.map((f) => f.webkitRelativePath),
      names: files.map((f) => f.name),
      panelExists: !!wrap,
      panelHidden: wrap ? wrap.hidden : null,
      panelDisplay: cs ? cs.display : null,
      panelVisibility: cs ? cs.visibility : null,
      panelOpacity: cs ? cs.opacity : null,
      panelZ: cs ? cs.zIndex : null,
      rowCount: rows.length,
      rowTexts: rows.map((r) => r.textContent),
      panelRect: rect,
      iframeRect: (() => { const r = frame.getBoundingClientRect(); return { w: Math.round(r.width), h: Math.round(r.height) }; })()
    });
  })()`,
  returnByValue: true
});
console.log('探针结果:');
console.log(probe.result.value);

/* 截图：清单面板是浮在地图上的 iframe 内元素，截图能把「到底看不看得见」
   变成一眼可判的证据，不用再靠读数值猜。 */
if (SHOT) {
  const shot = await S('Page.captureScreenshot', { format: 'png' });
  fs.writeFileSync(SHOT, Buffer.from(shot.data, 'base64'));
  console.log('已截图:', SHOT);
}

ws.close();
process.exit(0);
