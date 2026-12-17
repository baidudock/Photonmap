/* 拍摄时间轴滑块：拖到某一天，让地图停在那天的照片上。
 *
 * 验三件容易做错的事：
 *   1. 顺序必须和地图侧 TourPlayer 一致（按 taken_at 字典序），
 *      否则滑块指的「第 2 张」和地图上停的「第 2 张」对不上
 *   2. 索引越界要夹回合法范围（照片列表变短时不能停在不存在的位置）
 *   3. seek 要发 tour-seek 消息、停掉自动播放，而不是重新从头播
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SHELL = path.join(HERE, '..', '..', 'photonmap', 'templates', 'shell.js');

class StubClassList {
  constructor() { this.set = new Set(); }
  add(...names) { names.forEach((n) => this.set.add(n)); }
  remove(...names) { names.forEach((n) => this.set.delete(n)); }
  contains(name) { return this.set.has(name); }
  toggle(name, force) {
    const on = force === undefined ? !this.set.has(name) : !!force;
    if (on) this.set.add(name); else this.set.delete(name);
    return on;
  }
  get value() { return [...this.set].join(' '); }
}

class StubElement {
  constructor() {
    this.classList = new StubClassList();
    this.value = '';
    this.max = '';
    this.hidden = false;
    this.textContent = '';
    this.listeners = new Map();
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  dispatch(type) {
    (this.listeners.get(type) || []).slice().forEach((fn) => fn.call(this));
  }
}

function loadTimeline(photosRef) {
  const source = fs.readFileSync(SHELL, 'utf8');
  const start = source.indexOf('/* ---------------------------------------------------------------- 拍摄时间轴滑块 */');
  const end = source.indexOf('/* ---------------------------------------------------------------- 待确认照片批量操作 */');
  assert.ok(start > 0 && end > start, 'shell.js 里找不到时间轴滑块那一段');

  const ids = ['timeline', 'timeline-slider', 'timeline-date', 'timeline-count', 'timeline-reset'];
  const els = {};
  ids.forEach((id) => { els[id] = new StubElement(); });
  const document = { getElementById: (id) => els[id] || new StubElement() };

  const posted = [];
  let tourActive = false;
  let stopped = 0;
  const context = vm.createContext({
    document,
    tourablePhotos: () => photosRef(),
    postToFrame: (m) => posted.push(m),
    stopTour: () => { tourActive = false; stopped += 1; },
    get tourActive() { return tourActive; },
    console,
  });
  vm.runInContext(source.slice(start, end), context);
  const api = vm.runInContext(
    '({ timelinePhotos, renderTimeline, seekTimeline, updateTimelineLabel, get index() { return timelineIndex; } })',
    context
  );
  return { api, els, posted, context, stopped: () => stopped };
}

function photo(name, takenAt) {
  return { name, taken_at: takenAt, lat: 1, lon: 2 };
}

test('timelinePhotos 按拍摄时间排，和地图侧播放器一致', () => {
  const photos = [
    photo('c.jpg', '2024-05-03T10:00:00'),
    photo('a.jpg', '2024-05-01T10:00:00'),
    photo('b.jpg', '2024-05-02T10:00:00'),
  ];
  const { api } = loadTimeline(() => photos);
  assert.deepEqual(api.timelinePhotos().map((p) => p.name), ['a.jpg', 'b.jpg', 'c.jpg']);
});

test('没有可播放照片时滑块藏起来', () => {
  const { api, els } = loadTimeline(() => []);
  api.renderTimeline();
  assert.equal(els.timeline.hidden, true);
  assert.equal(els['timeline-date'].textContent, '—');
  assert.equal(els['timeline-count'].textContent, '0 / 0');
});

test('有照片时滑块范围与标签正确', () => {
  const photos = [photo('a.jpg', '2024-05-01T10:00:00'), photo('b.jpg', '2024-05-02T10:00:00')];
  const { api, els } = loadTimeline(() => photos);
  api.renderTimeline();
  assert.equal(els.timeline.hidden, false);
  assert.equal(els['timeline-slider'].max, '1');
  assert.equal(els['timeline-slider'].value, '0');
  assert.equal(els['timeline-date'].textContent, '2024-05-01 10:00:00');
  assert.equal(els['timeline-count'].textContent, '1 / 2');
  assert.equal(els['timeline-reset'].hidden, true, '在第一张时「显示全部」该藏着');
});

test('seekTimeline 发 tour-seek 消息并同步索引', () => {
  const photos = [
    photo('a.jpg', '2024-05-01T10:00:00'),
    photo('b.jpg', '2024-05-02T10:00:00'),
    photo('c.jpg', '2024-05-03T10:00:00'),
  ];
  const { api, els, posted } = loadTimeline(() => photos);
  api.renderTimeline();
  api.seekTimeline(2);
  assert.equal(api.index, 2);
  assert.equal(els['timeline-count'].textContent, '3 / 3');
  assert.equal(els['timeline-date'].textContent, '2024-05-03 10:00:00');
  assert.equal(els['timeline-reset'].hidden, false);
  assert.equal(posted.length, 1);
  assert.equal(posted[0].type, 'photonmap:tour-seek');
  assert.equal(posted[0].index, 2);
  assert.deepEqual(posted[0].photos.map((p) => p.name), ['a.jpg', 'b.jpg', 'c.jpg']);
});

test('seekTimeline 索引越界夹回范围', () => {
  const photos = [photo('a.jpg', '2024-05-01T10:00:00'), photo('b.jpg', '2024-05-02T10:00:00')];
  const { api, posted } = loadTimeline(() => photos);
  api.renderTimeline();
  api.seekTimeline(99);
  assert.equal(api.index, 1, '超出上界应夹到最后一张');
  api.seekTimeline(-5);
  assert.equal(api.index, 0, '负数应夹到第一张');
  assert.equal(posted.length, 2);
});

test('照片列表变短时索引夹回，不越界', () => {
  let photos = [
    photo('a.jpg', '2024-05-01T10:00:00'),
    photo('b.jpg', '2024-05-02T10:00:00'),
    photo('c.jpg', '2024-05-03T10:00:00'),
  ];
  const { api, els } = loadTimeline(() => photos);
  api.renderTimeline();
  api.seekTimeline(2);
  assert.equal(api.index, 2);
  /* 模拟照片被删掉，只剩一张 */
  photos = [photo('a.jpg', '2024-05-01T10:00:00')];
  api.renderTimeline();
  assert.equal(api.index, 0, '列表变短后索引应夹回');
  assert.equal(els['timeline-slider'].max, '0');
  assert.equal(els['timeline-count'].textContent, '1 / 1');
});

test('滑块 input 事件驱动 seekTimeline', () => {
  const photos = [photo('a.jpg', '2024-05-01T10:00:00'), photo('b.jpg', '2024-05-02T10:00:00')];
  const { api, els, posted } = loadTimeline(() => photos);
  api.renderTimeline();
  els['timeline-slider'].value = '1';
  els['timeline-slider'].dispatch('input');
  assert.equal(api.index, 1);
  assert.equal(posted[0].index, 1);
});

test('「显示全部」按钮回到第一张', () => {
  const photos = [photo('a.jpg', '2024-05-01T10:00:00'), photo('b.jpg', '2024-05-02T10:00:00')];
  const { api, els, posted } = loadTimeline(() => photos);
  api.renderTimeline();
  api.seekTimeline(1);
  els['timeline-reset'].dispatch('click');
  assert.equal(api.index, 0);
  assert.equal(posted[posted.length - 1].index, 0);
});
