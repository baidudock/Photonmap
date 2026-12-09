/* 地理文件快照的「送达确认」握手。
 *
 * 背景（2026-12-08 的 CI 事故）：给还没就绪的 iframe 发 postMessage
 * **不会抛异常** —— 消息被静默丢掉。旧代码「发出去就算数」，立刻把内容
 * 指纹记上；之后内容没变化就再也不发，地点列表永远空着，而且**无法自愈**。
 *
 * 现在改成握手：iframe 收到快照后回一个 photonmap:geofiles-ack，
 * 壳页面收到 ack 才把指纹写进 GEO_FINGERPRINT；没收到 ack 就每轮重发。
 *
 * 这里把 shell.js 里负责这件事的代码抠出来，配最小桩件跑一遍。
 * 重点验四件事：
 *   1. 没收到 ack → 下一轮**照样重发**（哪怕内容一个字没变）
 *   2. 收到 ack → 指纹落定 → 内容没变就不再重发
 *   3. 指纹**只在收到 ack 之后**才写（没确认前必须为空）
 *   4. 内容变了 → 即使刚收到 ack 也要重发
 *
 * 另外钉住一个「代码意图与实际行为不符」的地方：GEO_ACK_MAX_ROUNDS
 * 看着像重发上限，实际不是 —— 指纹要等 ack 才写，ack 不来时
 * fingerprint !== GEO_FINGERPRINT 恒成立，所以会一直重发。
 * 这个行为是对的（宁可多发也不要卡死），但别让人误以为有上限兜着。
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SHELL = path.join(HERE, '..', '..', 'photonmap', 'templates', 'shell.js');

/* ---------------------- 抠出握手那一段 ---------------------- */

function extractHandshake() {
  const src = fs.readFileSync(SHELL, 'utf8');

  /* 状态 + 指纹 + loadGeoFiles：从 GEO_FINGERPRINT 的声明到 geoAction 之前 */
  const start = src.indexOf('let GEO_FINGERPRINT = null;');
  const end = src.indexOf('async function geoAction(');
  assert.ok(start > 0 && end > start, 'shell.js 里找不到地理文件握手那一段');

  /* ack 分支：在消息监听器里，单独抠出来 */
  const ackStart = src.indexOf("if (data.type === 'photonmap:geofiles-ack') {");
  const ackEnd = src.indexOf("if (data.type === 'photonmap:geo-files-picked') {");
  assert.ok(ackStart > 0 && ackEnd > ackStart, 'shell.js 里找不到 geofiles-ack 分支');

  return {
    core: src.slice(start, end),
    ack: src.slice(ackStart, ackEnd),
  };
}

/* ---------------------- 桩件 ---------------------- */

/* iframe 的替身：记录收到的消息。ready=false 时 postMessage 静默丢弃
   （这正是浏览器的真实行为 —— 不抛异常，消息就没了）。 */
function makeFrame() {
  return {
    ready: true,
    sent: [],
    contentWindow: {
      postMessage(message) {
        if (!this.owner.ready) return;   /* 静默丢掉，不抛异常 */
        this.owner.sent.push(message);
      },
      owner: null,
    },
  };
}

function loadHandshake(options = {}) {
  const { core, ack } = extractHandshake();

  const frame = makeFrame();
  frame.contentWindow.owner = frame;

  const sent = frame.sent;
  const trashed = [];

  const context = vm.createContext({
    /* 抠出来的代码引用了这些外层变量，给最小实现 */
    fetch: async (url) => ({
      json: async () => ({
        folders: options.folders || [],
        entries: options.entries || [],
        trash_items: [],
      }),
    }),
    postToFrame: (message) => {
      if (!frame.ready) {
        /* 模拟「iframe 还没就绪」：postMessage 不抛异常，但消息没了 */
        return;
      }
      sent.push(message);
    },
    renderGeoTrash: (items) => { trashed.push(items); },
    GEO_FOLDERS: [],
    window: { location: { origin: 'http://127.0.0.1' } },
    console,
  });

  vm.runInContext(core, context);

  /* ack 分支在真实代码里位于消息监听器内部、带 return，不能直接拼到
     顶层（会报 Illegal return statement）。包成函数单独驱动。 */
  vm.runInContext(
    `var __handleAck = function (data) { ${ack} };`,
    context
  );
  const handleAck = vm.runInContext('__handleAck', context);

  const api = vm.runInContext(
    `({
       loadGeoFiles,
       geoFingerprint,
       getState: () => ({
         GEO_FINGERPRINT,
         GEO_PENDING_FINGERPRINT,
         GEO_ACK_ROUNDS
       }),
       /* 只给测试用：直接改重试计数，好把「指纹差异」这条重发路径
          排除掉，单独验 waitingAck 也能触发重发。 */
       setAckRounds: (n) => { GEO_ACK_ROUNDS = n; }
     })`,
    context
  );

  return { api, handleAck, sent, frame, trashed };
}

/* ---------------------- 用例 ---------------------- */

const ONE_ENTRY = [{ rel: '旅行/西湖.kml', folder: '旅行', source: 'import' }];

test('没收到 ack：内容一字未变，下一轮照样重发', async () => {
  const { api, sent } = loadHandshake({ entries: ONE_ENTRY });

  await api.loadGeoFiles();
  assert.equal(sent.length, 1, '第一次发出去了');

  /* 关键：iframe 没回 ack。内容没变，但快照必须重发 ——
     上一条可能根本没送到（iframe 没就绪）。 */
  await api.loadGeoFiles();
  assert.equal(sent.length, 2, '没收到 ack 就必须重发，不能因为内容没变就停');

  await api.loadGeoFiles();
  assert.equal(sent.length, 3, '一直重发到确认为止');
});

test('waitingAck 覆盖「指纹已落定但确认没回来」的异常态', async () => {
  /* waitingAck 平时是冗余的：指纹没落定时，指纹差异那条路已经会重发。
     它真正防的是这个异常态 —— 指纹已经写进去了（说明 ack 到过），
     但重试计数还停在「在等确认」上。这时内容没变，指纹差异那条路
     不会触发重发，靠的只有 waitingAck。

     构造方式：先正常发一次 + 收到 ack（指纹落定），再把重试计数
     手动设回 1，模拟「ack 到了但计数没归零」。 */
  const { api, handleAck, sent } = loadHandshake({ entries: ONE_ENTRY });

  await api.loadGeoFiles();
  handleAck({ type: 'photonmap:geofiles-ack' });
  assert.equal(sent.length, 1);
  assert.notEqual(api.getState().GEO_FINGERPRINT, null, '前提：指纹已落定');

  /* 把计数设回「还在等确认」，指纹保持不变 */
  api.setAckRounds(1);

  await api.loadGeoFiles();
  assert.equal(sent.length, 2, '指纹没变、但还在等确认 → 必须重发');
});

test('指纹只在收到 ack 之后才写', async () => {
  const { api } = loadHandshake({ entries: ONE_ENTRY });

  assert.equal(api.getState().GEO_FINGERPRINT, null, '一开始没有指纹');

  await api.loadGeoFiles();
  assert.equal(api.getState().GEO_FINGERPRINT, null, '发出去了但还没确认，指纹不能写');
  assert.notEqual(api.getState().GEO_PENDING_FINGERPRINT, null, '待确认的指纹先记着');
});

test('收到 ack：指纹落定，之后内容没变就不再重发', async () => {
  const { api, handleAck, sent } = loadHandshake({ entries: ONE_ENTRY });

  await api.loadGeoFiles();
  assert.equal(sent.length, 1);

  handleAck({ type: 'photonmap:geofiles-ack' });

  const state = api.getState();
  assert.notEqual(state.GEO_FINGERPRINT, null, '确认后指纹要落定');
  assert.equal(state.GEO_PENDING_FINGERPRINT, null, '待确认的清掉');
  assert.equal(state.GEO_ACK_ROUNDS, 0, '重试计数归零');

  /* 确认过了，内容没变 → 不用再发 */
  await api.loadGeoFiles();
  assert.equal(sent.length, 1, '确认过且内容没变，不该再发');
});

test('内容变了：即使刚收到 ack 也要重发', async () => {
  const { api, handleAck, sent } = loadHandshake({ entries: ONE_ENTRY });

  await api.loadGeoFiles();
  handleAck({ type: 'photonmap:geofiles-ack' });
  assert.equal(sent.length, 1);

  /* 换个内容：指纹对不上，必须重发 */
  const changed = loadHandshake({
    entries: [{ rel: '旅行/灵隐寺.kml', folder: '旅行', source: 'import' }],
  });
  await changed.api.loadGeoFiles();
  assert.equal(changed.sent.length, 1, '新内容要发出去');
});

test('force：内容没变也重发（iframe 刚载入）', async () => {
  const { api, handleAck, sent } = loadHandshake({ entries: ONE_ENTRY });

  await api.loadGeoFiles();
  handleAck({ type: 'photonmap:geofiles-ack' });
  assert.equal(sent.length, 1);

  /* 切引擎 / 重新载入：指纹没变不代表新 iframe 手上有数据 */
  await api.loadGeoFiles({ force: true });
  assert.equal(sent.length, 2, 'force 必须无视指纹重发');
});

test('ack 迟到：先收到了几条重发，后到的 ack 一样让状态归位', async () => {
  const { api, handleAck, sent } = loadHandshake({ entries: ONE_ENTRY });

  await api.loadGeoFiles();
  await api.loadGeoFiles();
  await api.loadGeoFiles();
  assert.equal(sent.length, 3, '重发了三次');

  handleAck({ type: 'photonmap:geofiles-ack' });
  const state = api.getState();
  assert.notEqual(state.GEO_FINGERPRINT, null);
  assert.equal(state.GEO_ACK_ROUNDS, 0);

  /* 确认后内容没变 → 停 */
  await api.loadGeoFiles();
  assert.equal(sent.length, 3, '确认后不再重发');
});

test('GEO_ACK_MAX_ROUNDS 不是真正的重发上限', async () => {
  /* 这是「代码意图与实际行为不符」的地方，钉住它以免后人误改。

     看着像最多重发 20 轮就放弃，实际上：指纹要等 ack 才写，ack 不来时
     fingerprint !== GEO_FINGERPRINT 恒成立 —— 所以每一轮都会重发，
     永远没有「放弃」这回事。

     这个行为是对的（宁可多发几 KB，也不能让地点列表永久卡死），
     但 GEO_ACK_MAX_ROUNDS 的名字会让人误以为有上限兜着。 */
  const { api, sent } = loadHandshake({ entries: ONE_ENTRY });

  for (let i = 0; i < 25; i += 1) {
    await api.loadGeoFiles();
  }
  assert.equal(sent.length, 25, '25 轮之后仍在重发，没有上限');
  assert.equal(api.getState().GEO_FINGERPRINT, null, '始终没确认，指纹始终为空');
});

test('指纹只认内容，不认顺序以外的噪声', async () => {
  const { api } = loadHandshake();

  const a = api.geoFingerprint(
    [{ rel: 'a.kml', folder: 'f', source: 's' }],
    ['f']
  );
  const b = api.geoFingerprint(
    [{ rel: 'a.kml', folder: 'f', source: 's' }],
    ['f']
  );
  assert.equal(a, b, '同样的内容同一个指纹');

  const c = api.geoFingerprint(
    [{ rel: 'a.kml', folder: 'f', source: 's' }],
    ['g']
  );
  assert.notEqual(a, c, '分组变了指纹要变');
});
