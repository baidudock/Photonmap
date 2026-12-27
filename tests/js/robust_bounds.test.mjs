/* 地图视野范围的抗离群计算（PhotoMap.robustLatLngBounds）。
 *
 * 回归点：fitAll 原来直接用全部照片的极值定视野，一张坏 EXIF 坐标就能把
 * 地图拉到天涯海角。实测有 989 张南极坐标的照片，把地图压到 zoom 1、
 * 中心落在南纬 45 度，国内的照片一张都看不见。
 *
 * 这里钉住三件事：
 *   1. 离群点被剔出范围，但照片本身一个都不少（只是不参与定视野）；
 *   2. 范围落在密集区，不是落在「极值框的中心」；
 *   3. 全都是正常坐标时，范围就是全量（不误伤）。
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.join(HERE, '..', '..');
const PHOTO_MAP_JS = path.join(ROOT, 'photonmap', 'templates', 'photo_map.js');

function loadPhotoMap() {
  const sandbox = { console };
  vm.createContext(sandbox);
  vm.runInContext(
    'window = globalThis; document = { addEventListener() {}, querySelector() { return null; } };',
    sandbox
  );
  vm.runInContext(fs.readFileSync(PHOTO_MAP_JS, 'utf8'), sandbox);
  return sandbox.PhotoMap;
}

/* 江苏一带的一小片密集团 + 一堆南极离群点（复刻真实数据的形态） */
function makePhotos({ dense = 200, outliers = 100 } = {}) {
  const photos = [];
  for (let i = 0; i < dense; i++) {
    photos.push({
      lat: 30.2 + (i % 20) * 0.05 + Math.random() * 0.02,
      lon: 120.1 + (i % 17) * 0.06 + Math.random() * 0.02
    });
  }
  for (let i = 0; i < outliers; i++) {
    photos.push({ lat: -74.6 + Math.random() * 0.2, lon: 84.3 + Math.random() * 0.2 });
  }
  return photos;
}

test('离群点被剔出视野范围，但照片一个都不少', () => {
  const PhotoMap = loadPhotoMap();
  const photos = makePhotos();
  const bounds = PhotoMap.robustLatLngBounds(photos);

  assert.ok(bounds, '应当算出范围');
  assert.equal(bounds.total, photos.length);
  assert.ok(bounds.trimmed > 0, '离群点应当被剔掉一些');
  assert.equal(bounds.count + bounds.trimmed, bounds.total);

  // 范围落在密集区（江苏），而不是南极
  assert.ok(bounds.minLat > 29, `南边界应当在国内，实际 ${bounds.minLat}`);
  assert.ok(bounds.maxLat < 32, `北边界应当在国内，实际 ${bounds.maxLat}`);
  assert.ok(bounds.minLon > 118, `西边界应当在国内，实际 ${bounds.minLon}`);
  assert.ok(bounds.maxLon < 123, `东边界应当在国内，实际 ${bounds.maxLon}`);
});

test('范围中心落在密集区，而不是极值框的中心', () => {
  const PhotoMap = loadPhotoMap();
  const photos = makePhotos();
  const bounds = PhotoMap.robustLatLngBounds(photos);

  const midLat = (bounds.minLat + bounds.maxLat) / 2;
  const midLon = (bounds.minLon + bounds.maxLon) / 2;
  assert.ok(midLat > 29 && midLat < 32, `中心纬度应在江苏，实际 ${midLat}`);
  assert.ok(midLon > 118 && midLon < 123, `中心经度应在江苏，实际 ${midLon}`);

  /* 极值框（含离群点）的中心会跑到南半球去 —— 这正是要修的 bug */
  const allLats = photos.map((p) => p.lat);
  const allLons = photos.map((p) => p.lon);
  const naiveMidLat = (Math.min(...allLats) + Math.max(...allLats)) / 2;
  assert.ok(naiveMidLat < 0, '极值框的中心应当在南半球（用来证明 bug 真实存在）');
});

test('全正常坐标时范围覆盖全部，不误伤', () => {
  const PhotoMap = loadPhotoMap();
  const photos = [
    { lat: 31.23, lon: 121.47 },
    { lat: 31.24, lon: 121.48 },
    { lat: 31.30, lon: 121.55 },
    { lat: 31.20, lon: 121.40 }
  ];
  const bounds = PhotoMap.robustLatLngBounds(photos);
  assert.equal(bounds.trimmed, 0, '正常数据不该被剔除');
  assert.equal(bounds.count, 4);
  assert.ok(bounds.minLat <= 31.20);
  assert.ok(bounds.maxLat >= 31.30);
  assert.ok(bounds.minLon <= 121.40);
  assert.ok(bounds.maxLon >= 121.55);
});

test('样本太少时不剔除（免得误伤正常照片）', () => {
  const PhotoMap = loadPhotoMap();
  /* 20 张以下不做离群剔除：几张照片里剔一张就是「少看一张照片」 */
  const few = [];
  for (let i = 0; i < 10; i++) few.push({ lat: 30.2 + i * 0.01, lon: 120.1 + i * 0.01 });
  const bounds = PhotoMap.robustLatLngBounds(few);
  assert.equal(bounds.trimmed, 0);
  assert.equal(bounds.count, 10);
});

test('坐标非法的照片不参与计算', () => {
  const PhotoMap = loadPhotoMap();
  const bounds = PhotoMap.robustLatLngBounds([
    { lat: 30.2, lon: 120.1 },
    { lat: NaN, lon: 120.2 },
    { lat: 30.3, lon: null },
    { lat: null, lon: null },
    { lat: 'x', lon: 'y' }
  ]);
  assert.ok(bounds);
  assert.equal(bounds.total, 1, '只有一个有效坐标');
  assert.equal(bounds.trimmed, 0);
});

test('全部坐标非法时返回 null（调用方按固定缩放级别处理）', () => {
  const PhotoMap = loadPhotoMap();
  assert.equal(PhotoMap.robustLatLngBounds([]), null);
  assert.equal(PhotoMap.robustLatLngBounds([{ lat: NaN, lon: 1 }]), null);
});

test('四个引擎的 fitAll 都走抗离群范围', () => {
  const TEMPLATES = path.join(ROOT, 'photonmap', 'templates');
  const files = ['leaflet.html', 'amap_maps.html', 'google_maps.html', 'baidu_maps.html'];
  for (const name of files) {
    const src = fs.readFileSync(path.join(TEMPLATES, name), 'utf8');
    assert.ok(
      src.includes('PhotoMap.robustLatLngBounds'),
      `${name} 的 fitAll 应当使用抗离群范围`
    );
  }
});
