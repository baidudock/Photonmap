/* KML 标准视角元素 <LookAt> 的单测（2026-12-31）。
 *
 * 覆盖：
 *  1. zoomToRange 换算：与手算一致、纬度影响、非法入参返回 null
 *  2. <LookAt> 片段：必需子元素齐全、顺序正确（KML 规范对子元素顺序有要求）
 *  3. 单点 KML 与视野 KML 都带 Document 级 <LookAt>，且与 ExtendedData 同时存在
 *  4. 没有视距（range 缺失）时不写 <LookAt> —— 不能写错的视距
 *  5. 导回 PhotonMap 仍能读出自定义元数据（既有导入不受影响）
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import Geo from '../../photonmap/templates/geo_import.js';

/* 墨卡托每像素地面长度（米）：156543.03392 · cos(lat) / 2^zoom */
function mpp(zoom, lat) {
  return 156543.03392 * Math.cos(lat * Math.PI / 180) / Math.pow(2, zoom);
}
/* 视距 = (地面宽度/2) / tan(60°/2) */
function expectedRange(zoom, lat, widthPx) {
  return (mpp(zoom, lat) * widthPx / 2) / Math.tan(60 * Math.PI / 360);
}

test('zoomToRange: 与手算一致（960px 视口，zoom 15，北纬 30 度）', () => {
  const got = Geo.zoomToRange(15, 30.25, 960);
  const want = expectedRange(15, 30.25, 960);
  assert.ok(Math.abs(got - want) / want < 1e-9, `${got} vs ${want}`);
  /* zoom 15 在北纬 30 度约 4.12 m/px，960px 视口可见地面约 3.96 km，
     GE 默认 60° 视场角下视距约 3.43 km —— 量级对得上才算对 */
  assert.ok(got > 3000 && got < 4000, String(got));
});

test('zoomToRange: 纬度越高，同 zoom 下可见范围越小', () => {
  const eq = Geo.zoomToRange(12, 0, 800);
  const north = Geo.zoomToRange(12, 60, 800);
  assert.ok(north < eq, `${north} 应小于 ${eq}`);
  /* 赤道处 zoom 12 约 38.2 m/px，800px 视口可见地面约 30.6 km，视距约 26.5 km */
  assert.ok(eq > 25000 && eq < 28000, String(eq));
  /* 北纬 60 度处 cos(60°)=0.5，恰好减半 */
  assert.ok(Math.abs(north / eq - 0.5) < 1e-9, String(north / eq));
});

test('zoomToRange: zoom 每大一级，视距减半', () => {
  const a = Geo.zoomToRange(12, 30, 800);
  const b = Geo.zoomToRange(13, 30, 800);
  assert.ok(Math.abs(a / b - 2) < 1e-9, String(a / b));
});

test('zoomToRange: 视口越宽视距越大（线性）', () => {
  const a = Geo.zoomToRange(10, 30, 400);
  const b = Geo.zoomToRange(10, 30, 800);
  assert.ok(Math.abs(b / a - 2) < 1e-9, String(b / a));
});

test('zoomToRange: 非法入参返回 null（宁可不写视距，也不写错的）', () => {
  assert.equal(Geo.zoomToRange(null, 30, 800), null);
  assert.equal(Geo.zoomToRange(NaN, 30, 800), null);
  assert.equal(Geo.zoomToRange(12, 30, 0), null);
  assert.equal(Geo.zoomToRange(12, 30, null), null);
  assert.equal(Geo.zoomToRange(12, 30, undefined), null);
});

test('zoomToRange: 极纬度被夹到墨卡托有效范围，不出 NaN', () => {
  const v = Geo.zoomToRange(5, 89.9, 800);
  assert.ok(isFinite(v) && v > 0, String(v));
});

test('lookAtXml: 子元素齐全且顺序符合 KML 规范', () => {
  const xml = Geo.lookAtXml({ lat: 30.258, lon: 120.15, range: 1234.5 });
  assert.ok(xml.includes('<LookAt>'));
  assert.ok(xml.includes('<longitude>120.150000</longitude>'));
  assert.ok(xml.includes('<latitude>30.258000</latitude>'));
  assert.ok(xml.includes('<altitude>0</altitude>'));
  assert.ok(xml.includes('<range>1234.50</range>'));
  assert.ok(xml.includes('<tilt>0</tilt>'));
  assert.ok(xml.includes('<heading>0</heading>'));
  assert.ok(xml.includes('<altitudeMode>clampToGround</altitudeMode>'));
  /* KML 规范要求这些子元素按固定顺序出现 */
  const order = ['<longitude>', '<latitude>', '<altitude>', '<range>',
    '<tilt>', '<heading>', '<altitudeMode>'];
  let at = -1;
  for (const tag of order) {
    const idx = xml.indexOf(tag);
    assert.ok(idx > at, `${tag} 顺序不对`);
    at = idx;
  }
});

test('lookAtXml: 坐标或视距无效时返回空串', () => {
  assert.equal(Geo.lookAtXml(null), '');
  assert.equal(Geo.lookAtXml({ lat: NaN, lon: 120, range: 100 }), '');
  assert.equal(Geo.lookAtXml({ lat: 30, lon: 120 }), '');
  assert.equal(Geo.lookAtXml({ lat: 30, lon: 120, range: null }), '');
});

test('单点 KML: 带 Document 级 <LookAt>，且自定义元数据仍可读回', () => {
  const view = {
    place: '三潭印月', lat: 30.2326, lon: 120.1414,
    zoom: 16, range: 800, system: 'wgs84'
  };
  const kml = Geo.buildPointKml(
    { lat: 30.2326, lon: 120.1414, name: '三潭印月' },
    { name: '浙江省_杭州市_西湖区_三潭印月', view }
  );
  assert.ok(kml.includes('<LookAt>'));
  assert.ok(kml.includes('<range>800.00</range>'));
  /* LookAt 必须挂在 Document 下（Feature 的子元素），不能在根 kml 下 */
  assert.ok(kml.includes('<Document>'));
  const docIdx = kml.indexOf('<Document>');
  const lookIdx = kml.indexOf('<LookAt>');
  assert.ok(lookIdx > docIdx && lookIdx < kml.indexOf('</Document>'));
  /* PhotonMap 自己的元数据不受影响 */
  const meta = Geo.readViewMeta(kml, 'x.kml');
  assert.equal(meta.place, '三潭印月');
  assert.equal(meta.zoom, 16);
});

test('视野 KML: 带 Document 级 <LookAt>，按日期分组的点位不受影响', () => {
  const view = {
    place: '西湖区', lat: 30.25, lon: 120.13,
    zoom: 14, range: 2500, system: 'wgs84'
  };
  const kml = Geo.buildViewportKml(
    [
      { name: 'a.jpg', taken_at: '2024-05-01 10:00:00', wgs_lat: 30.25, wgs_lon: 120.13 },
      { name: 'b.jpg', taken_at: '2024-05-02 10:00:00', wgs_lat: 30.26, wgs_lon: 120.14 }
    ],
    { name: '浙江省_杭州市_西湖区', view }
  );
  assert.ok(kml.includes('<LookAt>'));
  assert.ok(kml.includes('<range>2500.00</range>'));
  assert.ok(kml.includes('<Folder>'));
  assert.equal((kml.match(/<Point>/g) || []).length, 2);
  const meta = Geo.readViewMeta(kml, 'x.kml');
  assert.equal(meta.zoom, 14);
});

test('没有视距时不写 <LookAt>：不写错的视距比不写强', () => {
  const kml = Geo.buildPointKml(
    { lat: 30.2326, lon: 120.1414, name: 'x' },
    { name: 'x', view: { place: 'x', lat: 30.2326, lon: 120.1414, zoom: null } }
  );
  assert.ok(!kml.includes('<LookAt>'));
  /* 自定义元数据照旧 */
  assert.ok(kml.includes('<ExtendedData>'));
});
