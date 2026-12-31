import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import zlib from 'node:zlib';
import { fileURLToPath } from 'node:url';
import Geo from '../../photonmap/templates/geo_import.js';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SOURCE_FILE = path.join(HERE, '..', '..', 'photonmap', 'templates', 'geo_import.js');

test('xml: 元素、属性、文本', () => {
  const root = Geo.parseXml('<a x="1"><b>hello</b></a>');
  assert.equal(root.name, 'a');
  assert.equal(root.attrs.x, '1');
  const b = Geo.findFirst(root, 'b');
  assert.equal(b.text, 'hello');
});

test('xml: CDATA 与注释被正确处理', () => {
  const root = Geo.parseXml('<a><!-- 注释 --><b><![CDATA[<raw> & stuff]]></b></a>');
  assert.equal(Geo.findFirst(root, 'b').text, '<raw> & stuff');
});

test('xml: 自闭合标签与实体引用', () => {
  const root = Geo.parseXml('<a t="x &amp; y"><b/><c>&#65;&#x42;</c></a>');
  assert.equal(root.attrs.t, 'x & y');
  assert.equal(Geo.findFirst(root, 'c').text, 'AB');
});

test('xml: 命名空间前缀保留但按本地名匹配', () => {
  const root = Geo.parseXml('<kml xmlns:gx="x"><gx:Track><when>1</when></gx:Track></kml>');
  const t = Geo.findFirst(root, 'track');
  assert.ok(t);
  assert.equal(t.name, 'gx:Track');
});

test('xml: 畸形输入不抛异常', () => {
  assert.doesNotThrow(() => Geo.parseXml('<a><b></a>'));
  assert.doesNotThrow(() => Geo.parseXml('not xml at all'));
});

test('xml: findAll 递归收集所有同名后代', () => {
  const root = Geo.parseXml('<a><b>1</b><c><b>2</b></c></a>');
  const bs = Geo.findAll(root, 'b');
  assert.equal(bs.length, 2);
  assert.deepEqual(bs.map((n) => n.text), ['1', '2']);
});

test('xml: childText 拼接匹配子节点的文本', () => {
  const root = Geo.parseXml('<a><n>x</n><n>y</n><m>z</m></a>');
  assert.equal(Geo.childText(root, 'n'), 'xy');
  assert.equal(Geo.childText(root, 'missing'), '');
});

test('xml: localName 去前缀并转小写', () => {
  assert.equal(Geo.localName('gx:Track'), 'track');
  assert.equal(Geo.localName('PLACEMARK'), 'placemark');
  assert.equal(Geo.localName('plain'), 'plain');
});

test('xml: 顶层不是元素时返回空节点', () => {
  const root = Geo.parseXml('not xml at all');
  assert.equal(root.name, '');
  assert.equal(root.local, '');
  assert.deepEqual(root.attrs, {});
  assert.deepEqual(root.children, []);
  assert.equal(root.text, '');
});

test('xml: 未闭合的标签自动闭合，不抛异常', () => {
  const root = Geo.parseXml('<a><b>hi');
  assert.equal(root.name, 'a');
  assert.equal(Geo.findFirst(root, 'b').text, 'hi');
});

test('xml: XML 声明与 DOCTYPE 被忽略', () => {
  const root = Geo.parseXml('<?xml version="1.0"?><!DOCTYPE kml><kml><a>1</a></kml>');
  assert.equal(root.name, 'kml');
  assert.equal(Geo.findFirst(root, 'a').text, '1');
});

test('xml: 未知实体原样保留', () => {
  const root = Geo.parseXml('<a t="&nbsp; &amp;">&unknown;</a>');
  assert.equal(root.attrs.t, '&nbsp; &');
  assert.equal(root.text, '&unknown;');
});

test('xml: 深层嵌套不爆调用栈', () => {
  const depth = 20000;
  const xml = '<n>'.repeat(depth) + 'x' + '</n>'.repeat(depth);
  const root = Geo.parseXml(xml);
  let found = null;
  assert.doesNotThrow(() => {
    found = Geo.findAll(root, 'n');
  });
  assert.equal(found.length, depth - 1);
  assert.doesNotThrow(() => {
    assert.ok(Geo.findFirst(root, 'n'));
  });
});

test('xml: 引号没闭合时不丢掉已解析出的内容', () => {
  const root = Geo.parseXml('<a b="c>');
  assert.equal(root.name, 'a');
  assert.equal(root.attrs.b, 'c');

  const partial = Geo.parseXml('<a><b>hi</b><c d="e>');
  assert.equal(partial.name, 'a');
  assert.equal(Geo.findFirst(partial, 'b').text, 'hi');
});

test('kml: Point / LineString / Polygon', () => {
  const kml = `<?xml version="1.0" encoding="UTF-8"?>
    <kml xmlns="http://www.opengis.net/kml/2.2"><Document>
      <Placemark><name>点</name><Point><coordinates>120.5,30.5,0</coordinates></Point></Placemark>
      <Placemark><LineString><coordinates>120.5,30.5,0 121.0,31.0,0</coordinates></LineString></Placemark>
      <Placemark><Polygon><outerBoundaryIs><LinearRing><coordinates>120,30 121,30 121,31 120,30</coordinates></LinearRing></outerBoundaryIs></Polygon></Placemark>
    </Document></kml>`;
  const features = Geo.parseKml(kml);
  assert.equal(features.length, 3);
  assert.equal(features[0].type, 'point');
  assert.deepEqual(features[0].coords, [[30.5, 120.5]]);
  assert.equal(features[0].name, '点');
  assert.equal(features[1].type, 'line');
  assert.equal(features[1].coords.length, 2);
  assert.equal(features[2].type, 'polygon');
});

test('kml: MultiGeometry 与嵌套 Folder、gx:Track', () => {
  const kml = `<kml><Document><Folder><Placemark><MultiGeometry>
      <Point><coordinates>1,2</coordinates></Point>
      <LineString><coordinates>1,2 3,4</coordinates></LineString>
    </MultiGeometry></Placemark></Folder>
    <Placemark><gx:Track xmlns:gx="http://www.google.com/kml/ext/2.2">
      <gx:coord>1 2</gx:coord><gx:coord>3 4</gx:coord></gx:Track></Placemark>
    </Document></kml>`;
  const features = Geo.parseKml(kml);
  assert.equal(features.length, 3);
  assert.ok(features.some((f) => f.type === 'line'));
});

test('kml: description 里的 HTML 被剥成纯文本', () => {
  const kml = `<kml><Placemark><description><![CDATA[<script>alert(1)</script><b>粗体</b>]]></description>
    <Point><coordinates>1,2</coordinates></Point></Placemark></kml>`;
  const f = Geo.parseKml(kml)[0];
  assert.ok(!f.desc.includes('<script>'));
  assert.ok(!f.desc.includes('<'));
  assert.ok(f.desc.includes('粗体'));
});

test('kml: 非法样式颜色退回默认色', () => {
  const kml = `<kml><Placemark><Style><LineStyle><color>not-a-color</color></LineStyle></Style>
    <LineString><coordinates>1,2 3,4</coordinates></LineString></Placemark></kml>`;
  const f = Geo.parseKml(kml)[0];
  assert.equal(f.style.color, '#ff5533');
});

test('kml: aabbggrr 颜色转成 #rrggbb', () => {
  const kml = `<kml><Placemark><Style><LineStyle><color>ff0000ff</color><width>5</width></LineStyle></Style>
    <LineString><coordinates>1,2 3,4</coordinates></LineString></Placemark></kml>`;
  const f = Geo.parseKml(kml)[0];
  assert.equal(f.style.color, '#ff0000');
  assert.equal(f.style.width, 5);
});

test('kml: name 里的 HTML 也被剥成纯文本', () => {
  const kml = `<kml><Placemark><name><![CDATA[<img src=x onerror=1>地点]]></name>
    <Point><coordinates>1,2</coordinates></Point></Placemark></kml>`;
  const f = Geo.parseKml(kml)[0];
  assert.ok(!f.name.includes('<'));
  assert.ok(f.name.includes('地点'));
});

test('kml: PolyStyle 的填充色与内环被忽略', () => {
  const kml = `<kml><Placemark><Style><PolyStyle><color>ff00ff00</color><fillColor>ff0000ff</fillColor></PolyStyle></Style>
    <Polygon><outerBoundaryIs><LinearRing><coordinates>1,2 3,4 5,6 1,2</coordinates></LinearRing></outerBoundaryIs>
    <innerBoundaryIs><LinearRing><coordinates>1,2 1,3 2,3 1,2</coordinates></LinearRing></innerBoundaryIs></Polygon></Placemark></kml>`;
  const f = Geo.parseKml(kml)[0];
  assert.equal(f.type, 'polygon');
  assert.equal(f.coords.length, 4);              // 只有外环
  assert.equal(f.style.color, '#00ff00');         // aabbggrr -> rrggbb
  assert.equal(f.style.fill, '#ff0000ff');        // 填充色带 alpha
});

test('kml: 单个点写成 "lon lat" 也能认出来', () => {
  const kml = `<kml><Placemark><Point><coordinates>120.5 30.5</coordinates></Point></Placemark></kml>`;
  const f = Geo.parseKml(kml)[0];
  assert.equal(f.type, 'point');
  assert.deepEqual(f.coords, [[30.5, 120.5]]);
});

test('kml: Track 与 gx:Track 同名时要素数量不串', () => {
  // XML 解析器按本地名匹配结束标签，这里两种 Track 同时出现最容易串
  const kml = `<kml><Document>
    <Placemark><name>轨迹</name><gx:Track xmlns:gx="http://www.google.com/kml/ext/2.2">
      <when>2020-01-01</when><gx:coord>1 2</gx:coord><gx:coord>3 4</gx:coord></gx:Track></Placemark>
    <Placemark><name>空 Track</name><Track><when>2020-01-01</when></Track></Placemark>
  </Document></kml>`;
  const features = Geo.parseKml(kml);
  assert.equal(features.length, 1);
  assert.equal(features[0].type, 'line');
  assert.deepEqual(features[0].coords, [[2, 1], [4, 3]]);
});

test('kml: 荒唐的线宽退回默认值', () => {
  const kml = `<kml><Placemark><Style><LineStyle><color>ff0000ff</color><width>1e999</width></LineStyle></Style>
    <LineString><coordinates>1,2 3,4</coordinates></LineString></Placemark></kml>`;
  const f = Geo.parseKml(kml)[0];
  assert.equal(f.style.width, 3);
});

test('kml: CDATA 里的实体编码标签被清干净', () => {
  // CDATA 里的实体按 CDATA 语义保持字面量，stripHtml 必须先解码再删标签
  const kml = `<kml><Placemark><description><![CDATA[&lt;script&gt;alert(1)&lt;/script&gt;]]></description>
    <Point><coordinates>1,2</coordinates></Point></Placemark></kml>`;
  const f = Geo.parseKml(kml)[0];
  assert.ok(!f.desc.includes('<'));
});

test('kml: 双重编码的标签被清干净', () => {
  const kml = `<kml><Placemark><name>&amp;lt;script&amp;gt;</name>
    <Point><coordinates>1,2</coordinates></Point></Placemark></kml>`;
  const f = Geo.parseKml(kml)[0];
  assert.ok(!f.name.includes('<'));
});

test('kml: 没有闭合 > 的实体编码标签被清干净', () => {
  const kml = `<kml><Placemark><description>&lt;img src=x onerror=alert(1)</description>
    <Point><coordinates>1,2</coordinates></Point></Placemark></kml>`;
  const f = Geo.parseKml(kml)[0];
  assert.ok(!f.desc.includes('<'));
});

test('kml: 正常描述里的 & 仍显示成 &', () => {
  const kml = `<kml><Placemark><description><![CDATA[<b>粗体</b> &amp; 更多]]></description>
    <Point><coordinates>1,2</coordinates></Point></Placemark></kml>`;
  const f = Geo.parseKml(kml)[0];
  assert.equal(f.desc, '粗体 & 更多');
});

test('kml: 正文里的 > 保留下来（只有 < 能开启标记）', () => {
  const kml = `<kml><Placemark><description>温度 &gt; 30</description>
    <Point><coordinates>1,2</coordinates></Point></Placemark></kml>`;
  const f = Geo.parseKml(kml)[0];
  assert.equal(f.desc, '温度 > 30');
  assert.ok(!f.desc.includes('<'));
});

test('kml: StyleMap 的 key 是子元素，normal 那对才生效', () => {
  const kml = `<kml><Document>
    <StyleMap id="m1">
      <Pair><key>highlight</key><Style><LineStyle><color>ff00ff00</color><width>9</width></LineStyle></Style></Pair>
      <Pair><key>normal</key><Style><LineStyle><color>ff0000ff</color><width>2</width></LineStyle></Style></Pair>
    </StyleMap>
    <Placemark><styleUrl>#m1</styleUrl>
      <LineString><coordinates>1,2 3,4</coordinates></LineString></Placemark>
  </Document></kml>`;
  const f = Geo.parseKml(kml)[0];
  assert.equal(f.style.color, '#ff0000');
  assert.equal(f.style.width, 2);
});

test('kml: gx:MultiTrack 的每一段都是一条线', () => {
  const kml = `<kml><Placemark><gx:MultiTrack xmlns:gx="http://www.google.com/kml/ext/2.2">
      <gx:Track><gx:coord>1 2</gx:coord><gx:coord>3 4</gx:coord></gx:Track>
      <gx:Track><gx:coord>5 6</gx:coord></gx:Track>
    </gx:MultiTrack></Placemark></kml>`;
  const features = Geo.parseKml(kml);
  assert.equal(features.length, 2);
  assert.equal(features[0].type, 'line');
  assert.equal(features[1].type, 'line');
  assert.deepEqual(features[1].coords, [[6, 5]]);
});

test('kml: 样式表里的 id 是 __proto__ 时不能出事', () => {
  // 普通对象上 styles['__proto__'] 会走 setter，样式节点被当成原型，
  // 原型链上的 'text'/'children' 这些名字会被误命中
  const kml = `<kml><Document>
    <Style id="__proto__"><LineStyle><color>ff00ff00</color><width>7</width></LineStyle></Style>
    <Style id="text"><LineStyle><color>ff0000ff</color><width>8</width></LineStyle></Style>
    <Placemark><styleUrl>#__proto__</styleUrl>
      <LineString><coordinates>1,2 3,4</coordinates></LineString></Placemark>
  </Document></kml>`;
  const f = Geo.parseKml(kml)[0];
  assert.equal(f.style.color, '#00ff00');
  assert.equal(f.style.width, 7);
});

test('kml: styleUrl 只查文档级样式表，Placemark 内联的同名样式不参与', () => {
  // Placemark 内联的 <Style id="s1"> 不是文档级样式，不能进样式表 ——
  // 否则 id 撞车会把真正的文档级 #s1 顶掉
  const kml = `<kml><Document>
    <Style id="s1"><LineStyle><color>ff00ff00</color><width>6</width></LineStyle></Style>
    <Placemark><styleUrl>#s1</styleUrl>
      <LineString><coordinates>1,2 3,4</coordinates></LineString></Placemark>
    <Placemark><Style id="s1"><LineStyle><color>ff0000ff</color><width>1</width></LineStyle></Style>
      <LineString><coordinates>5,6 7,8</coordinates></LineString></Placemark>
  </Document></kml>`;
  const fs = Geo.parseKml(kml);
  assert.equal(fs.length, 2);
  assert.equal(fs[0].style.color, '#00ff00');   // 引用 #s1 的那个拿文档级
  assert.equal(fs[0].style.width, 6);
  assert.equal(fs[1].style.color, '#ff0000');   // 另一个拿自己的内联 Style
  assert.equal(fs[1].style.width, 1);
});

test('kml: Placemark 自己的内联 Style 优先于 styleUrl', () => {
  // KML 规范：Placemark 的内联 Style 优先于 styleUrl
  const kml = `<kml><Document>
    <Style id="s1"><LineStyle><color>ff00ff00</color><width>6</width></LineStyle></Style>
    <Placemark><Style id="s1"><LineStyle><color>ff0000ff</color><width>1</width></LineStyle></Style>
      <styleUrl>#s1</styleUrl>
      <LineString><coordinates>1,2 3,4</coordinates></LineString></Placemark>
  </Document></kml>`;
  const f = Geo.parseKml(kml)[0];
  assert.equal(f.style.color, '#ff0000');   // 用自己的内联 Style
  assert.equal(f.style.width, 1);
});

test('kml: styleUrl 指向文档级 Style 时样式生效', () => {
  const kml = `<kml><Document>
    <Style id="s1"><LineStyle><color>ff00ff00</color><width>6</width></LineStyle></Style>
    <Placemark><name>路线</name><styleUrl>#s1</styleUrl>
      <LineString><coordinates>1,2 3,4</coordinates></LineString></Placemark>
  </Document></kml>`;
  const f = Geo.parseKml(kml)[0];
  assert.equal(f.style.color, '#00ff00');
  assert.equal(f.style.width, 6);
});

test('kml: styleUrl 指向 StyleMap 时走 normal 那对', () => {
  const kml = `<kml><Document>
    <Style id="s1"><LineStyle><color>ff00ff00</color><width>6</width></LineStyle></Style>
    <StyleMap id="m1">
      <Pair><key>normal</key><styleUrl>#s1</styleUrl></Pair>
    </StyleMap>
    <Placemark><styleUrl>#m1</styleUrl>
      <LineString><coordinates>1,2 3,4</coordinates></LineString></Placemark>
  </Document></kml>`;
  const f = Geo.parseKml(kml)[0];
  assert.equal(f.style.color, '#00ff00');
  assert.equal(f.style.width, 6);
});

test('kml: styleUrl 找不着时退回默认样式，不报错', () => {
  const kml = `<kml><Placemark><styleUrl>#nope</styleUrl>
    <LineString><coordinates>1,2 3,4</coordinates></LineString></Placemark></kml>`;
  const f = Geo.parseKml(kml)[0];
  assert.equal(f.style.color, '#ff5533');
  assert.equal(f.style.width, 3);
});

test('gpx: trk/trkseg、rte、wpt', () => {
  const gpx = `<gpx><trk><trkseg><trkpt lat="30.5" lon="120.5"/><trkpt lat="31" lon="121"/></trkseg></trk>
    <rte><rtept lat="1" lon="2"/></rte><wpt lat="3" lon="4"><name>点</name></wpt></gpx>`;
  const features = Geo.parseGpx(gpx);
  const lines = features.filter((f) => f.type === 'line');
  const points = features.filter((f) => f.type === 'point');
  assert.equal(lines.length, 2);
  assert.equal(points.length, 1);
  assert.equal(points[0].name, '点');
  assert.deepEqual(points[0].coords, [[3, 4]]);
});

test('gpx: 多个 trkseg 拆成多条线', () => {
  const gpx = `<gpx><trk><name>轨迹</name>
    <trkseg><trkpt lat="1" lon="2"/></trkseg>
    <trkseg><trkpt lat="3" lon="4"/><trkpt lat="5" lon="6"/></trkseg></trk></gpx>`;
  const features = Geo.parseGpx(gpx);
  assert.equal(features.length, 2);
  assert.equal(features[0].name, '轨迹');
  assert.deepEqual(features[1].coords, [[3, 4], [5, 6]]);
});

test('geojson: FeatureCollection / MultiPolygon / GeometryCollection', () => {
  const gj = {
    type: 'FeatureCollection',
    features: [
      { type: 'Feature', properties: { name: 'A' }, geometry: { type: 'Point', coordinates: [120.5, 30.5] } },
      { type: 'Feature', geometry: { type: 'MultiPolygon', coordinates: [[[[1, 2], [3, 4], [5, 6], [1, 2]]]] } },
      { type: 'Feature', geometry: { type: 'GeometryCollection', geometries: [{ type: 'Point', coordinates: [7, 8] }] } }
    ]
  };
  const features = Geo.parseGeoJson(gj);
  assert.equal(features.length, 3);   // Point 一个 + MultiPolygon 一环一个 + GeometryCollection 摊平出一个点
  assert.equal(features[0].name, 'A');
  assert.equal(features[1].type, 'polygon');
  assert.equal(features[2].type, 'point');
});

test('geojson: 非 4326 的 crs 被拒绝', () => {
  assert.throws(() => Geo.parseGeoJson({ type: 'FeatureCollection', crs: { type: 'name', properties: { name: 'EPSG:3857' } }, features: [] }), /3857/);
  // 没有 crs 成员时按 WGS-84 解释，不报错
  assert.deepEqual(
    Geo.parseGeoJson({ type: 'FeatureCollection', features: [] }),
    []
  );
});

test('geojson: 嵌在里面的 FeatureCollection 的 crs 也要查', () => {
  const gj = {
    type: 'FeatureCollection',
    features: [{
      type: 'FeatureCollection',
      crs: { type: 'name', properties: { name: 'EPSG:3857' } },
      features: [{ type: 'Feature', geometry: { type: 'Point', coordinates: [1, 2] } }]
    }]
  };
  assert.throws(() => Geo.parseGeoJson(gj), /3857/);
});

test('geojson: 常见的 4326 写法都放行', () => {
  for (const name of [
    'EPSG:4326',
    'epsg:4326',
    'crs84',
    'urn:ogc:def:crs:epsg:6.6:4326',
    'urn:ogc:def:crs:EPSG::4326',
    'urn:ogc:def:crs:OGC:1.3:CRS84',
    'http://www.opengis.net/def/crs/epsg/0/4326'
  ]) {
    const gj = { type: 'FeatureCollection', crs: { type: 'name', properties: { name } }, features: [] };
    assert.deepEqual(Geo.parseGeoJson(gj), [], name);
  }
});

test('geojson: crs 串里带 4326 但其实是别的坐标系要被拒', () => {
  // 子串匹配会把这种实际是 Web Mercator 的文件放行，坐标偏到几千公里外
  for (const name of [
    'urn:ogc:def:crs:EPSG:3857:foo4326',
    'urn:ogc:def:crs:EPSG:3857:4326foo',
    'epsg:3857'
  ]) {
    const gj = { type: 'FeatureCollection', crs: { type: 'name', properties: { name } }, features: [] };
    assert.throws(() => Geo.parseGeoJson(gj), /3857/, name);
  }
});

test('geojson: MultiPoint / MultiLineString 摊平', () => {
  const gj = {
    type: 'FeatureCollection',
    features: [
      { type: 'Feature', geometry: { type: 'MultiPoint', coordinates: [[1, 2], [3, 4]] } },
      { type: 'Feature', geometry: { type: 'MultiLineString', coordinates: [[[1, 2], [3, 4]], [[5, 6], [7, 8]]] } }
    ]
  };
  const features = Geo.parseGeoJson(gj);
  assert.equal(features.filter((f) => f.type === 'point').length, 2);
  assert.equal(features.filter((f) => f.type === 'line').length, 2);
  assert.deepEqual(features[0].coords, [[2, 1]]);   // [lon, lat] -> [lat, lon]
});

test('geojson: properties 只取白名单字段，颜色要校验', () => {
  const gj = {
    type: 'FeatureCollection',
    features: [
      { type: 'Feature', properties: { title: 'T', description: 'D', evil: '<script>x</script>', stroke: 'not-a-color' },
        geometry: { type: 'LineString', coordinates: [[1, 2], [3, 4]] } }
    ]
  };
  const f = Geo.parseGeoJson(gj)[0];
  assert.equal(f.name, 'T');
  assert.equal(f.desc, 'D');
  assert.equal(f.style.color, '#ff5533');   // 非法颜色退回默认
});

test('geojson: 合法的颜色进 style', () => {
  const gj = {
    type: 'FeatureCollection',
    features: [
      { type: 'Feature', properties: { stroke: '#00ff00', fill: '#0000ff', 'stroke-width': 2 },
        geometry: { type: 'Polygon', coordinates: [[[1, 2], [3, 4], [5, 6], [1, 2]]] } }
    ]
  };
  const f = Geo.parseGeoJson(gj)[0];
  assert.equal(f.style.color, '#00ff00');
  assert.equal(f.style.fill, '#0000ff55');
  assert.equal(f.style.width, 2);
});

test('parse: 按扩展名分派', () => {
  assert.equal(Geo.parse('{"type":"Point","coordinates":[1,2]}', 'a.geojson').format, 'geojson');
  assert.equal(Geo.parse('<kml></kml>', 'a.kml').format, 'kml');
  assert.equal(Geo.parse('<gpx></gpx>', 'a.gpx').format, 'gpx');
});

test('parse: .json 也当 geojson，认不出的扩展名报错', () => {
  assert.equal(Geo.parse('{"type":"Point","coordinates":[1,2]}', 'a.json').format, 'geojson');
  assert.throws(() => Geo.parse('x', 'a.txt'), /不支持的文件类型/);
});

test('umd: 浏览器侧挂到 window.PhotoMap.Geo', () => {
  const src = fs.readFileSync(SOURCE_FILE, 'utf8');
  const sandbox = {};
  vm.createContext(sandbox);
  // 浏览器里 window 就是全局对象
  vm.runInContext('globalThis.window = globalThis;', sandbox);
  // 沙箱里没有 document：源文件若在顶层碰 document 就会在这里抛错
  vm.runInContext(src, sandbox);
  assert.equal(typeof sandbox.PhotoMap.Geo.parseXml, 'function');
  assert.equal(vm.runInContext('window === globalThis', sandbox), true);
  assert.equal(sandbox.window.PhotoMap.Geo.parseXml('<a x="1"/>').attrs.x, '1');
});

/* 造一个最小 zip：entries 是 [{name, data: Buffer, method: 0|8|99}]
   method 就是 zip 的压缩方式（0=stored，8=deflate，99=不认识的） */
function makeZip(entries) {
  const locals = [];
  const centrals = [];
  let offset = 0;
  for (const e of entries) {
    const nameBuf = Buffer.from(e.name, 'utf8');
    const raw = e.data;
    const method = e.method === undefined ? 0 : e.method;
    const body = method === 8 ? zlib.deflateRawSync(raw) : raw;
    const crc = typeof zlib.crc32 === 'function' ? zlib.crc32(raw) : 0;
    const local = Buffer.alloc(30);
    local.writeUInt32LE(0x04034b50, 0);
    local.writeUInt16LE(20, 4);
    local.writeUInt16LE(method, 8);
    local.writeUInt32LE(crc, 14);
    local.writeUInt32LE(body.length, 18);
    local.writeUInt32LE(raw.length, 22);
    local.writeUInt16LE(nameBuf.length, 26);
    locals.push(local, nameBuf, body);
    const central = Buffer.alloc(46);
    central.writeUInt32LE(0x02014b50, 0);
    central.writeUInt16LE(20, 4);
    central.writeUInt16LE(20, 6);
    central.writeUInt16LE(method, 10);
    central.writeUInt32LE(crc, 16);
    central.writeUInt32LE(body.length, 20);
    central.writeUInt32LE(raw.length, 24);
    central.writeUInt16LE(nameBuf.length, 28);
    central.writeUInt32LE(offset, 42);
    centrals.push(central, nameBuf);
    offset += local.length + nameBuf.length + body.length;
  }
  const centralBuf = Buffer.concat(centrals);
  const end = Buffer.alloc(22);
  end.writeUInt32LE(0x06054b50, 0);
  end.writeUInt16LE(entries.length, 8);
  end.writeUInt16LE(entries.length, 10);
  end.writeUInt32LE(centralBuf.length, 12);
  end.writeUInt32LE(offset, 16);
  return Buffer.concat([...locals, centralBuf, end]);
}

function toArrayBuffer(buf) {
  return buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.length);
}

test('kmz: stored 条目能解出 kml 文本', async () => {
  const kml = '<kml><Placemark><Point><coordinates>1,2</coordinates></Point></Placemark></kml>';
  const zip = makeZip([{ name: 'doc.kml', data: Buffer.from(kml, 'utf8'), method: 0 }]);
  const out = await Geo.readKmz(toArrayBuffer(zip));
  assert.ok(out.text.includes('<kml>'));
  assert.equal(out.name, 'doc.kml');
});

test('kmz: deflate 条目能解出 kml 文本', async () => {
  const kml = '<kml><Document/></kml>';
  const zip = makeZip([{ name: 'doc.kml', data: Buffer.from(kml, 'utf8'), method: 8 }]);
  const out = await Geo.readKmz(toArrayBuffer(zip));
  assert.ok(out.text.includes('<Document/>'));
});

test('kmz: 只取第一个 kml，图片条目被忽略', async () => {
  const zip = makeZip([
    { name: 'files/logo.png', data: Buffer.from([1, 2, 3]), method: 0 },
    { name: 'doc.kml', data: Buffer.from('<kml/>', 'utf8'), method: 0 }
  ]);
  const out = await Geo.readKmz(toArrayBuffer(zip));
  assert.equal(out.name, 'doc.kml');
  assert.equal(out.text, '<kml/>');
});

test('kmz: 不支持的压缩方式给出明确错误', async () => {
  const zip = makeZip([{ name: 'doc.kml', data: Buffer.from('<kml/>'), method: 99 }]);
  await assert.rejects(() => Geo.readKmz(toArrayBuffer(zip)), /压缩方式/);
});

test('kmz: 不是 zip 的文件给出明确错误', async () => {
  await assert.rejects(
    () => Geo.readKmz(toArrayBuffer(Buffer.from('not a zip at all'))),
    /KMZ/
  );
});

test('kmz: 里没有 .kml 时给出明确错误', async () => {
  const zip = makeZip([{ name: 'files/logo.png', data: Buffer.from([1, 2, 3]), method: 0 }]);
  await assert.rejects(() => Geo.readKmz(toArrayBuffer(zip)), /\.kml/);
});

test('kmz: 解出来的 kml 能直接喂给解析器', async () => {
  const kml = '<kml><Placemark><Point><coordinates>120.5,30.5,0</coordinates></Point></Placemark></kml>';
  const zip = makeZip([{ name: 'doc.kml', data: Buffer.from(kml, 'utf8'), method: 8 }]);
  const out = await Geo.readKmz(toArrayBuffer(zip));
  const features = Geo.parseKml(out.text);
  assert.equal(features.length, 1);
  assert.deepEqual(features[0].coords, [[30.5, 120.5]]);
});

/* 假 adapter：只记录调用，用来验 GeoLayer 的调度与换算 */
function fakeAdapter() {
  const calls = [];
  const handlers = {};
  return {
    calls,
    handlers,
    createGeoPoint: (lat, lon, style, onClick, label) => {
      calls.push(['point', lat, lon, style, label]);
      handlers.onClick = onClick;
      return { kind: 'point', lat, lon, onClick };
    },
    createGeoLine: (coords, style) => {
      calls.push(['line', coords.length, style]);
      return { kind: 'line', coords };
    },
    createGeoArea: (coords, style) => {
      calls.push(['area', coords.length, style]);
      return { kind: 'area', coords };
    },
    removeGeo: (handle) => calls.push(['remove', handle.kind]),
    fitBounds: (a, b, c, d) => calls.push(['fit', a, b, c, d]),
    setGeoVisible: (v) => calls.push(['visible', v]),
    setGeoItemVisible: (handle, v) => calls.push(['visible', v])
  };
}

test('layer: 要素按当前底图基准换算后绘制', () => {
  const adapter = fakeAdapter();
  const layer = Geo.createLayer(adapter, {
    convert: (lat, lon, target, source) => (target === 'gcj02' ? { lat: lat + 1, lon: lon + 1 } : { lat, lon }),
    system: 'gcj02'
  });
  layer.addFeatures([{ type: 'point', coords: [[30, 120]], name: '', desc: '', style: {}, sourceSystem: 'wgs84' }]);
  assert.deepEqual(adapter.calls[0].slice(0, 3), ['point', 31, 121]);
});

test('layer: 源基准不是 wgs84 时先折回 wgs84 再存', () => {
  const adapter = fakeAdapter();
  const layer = Geo.createLayer(adapter, {
    convert: (lat, lon, target, source) => (source === 'gcj02' ? { lat: lat - 1, lon: lon - 1 } : { lat, lon }),
    system: 'wgs84'
  });
  layer.addFeatures([{ type: 'point', coords: [[30, 120]], style: {}, sourceSystem: 'gcj02' }]);
  assert.deepEqual(adapter.calls[0].slice(0, 3), ['point', 29, 119]);
});

test('layer: clear 会逐个移除要素', () => {
  const adapter = fakeAdapter();
  const layer = Geo.createLayer(adapter, { convert: (l, o) => ({ lat: l, lon: o }), system: 'wgs84' });
  layer.addFeatures([
    { type: 'point', coords: [[1, 2]], style: {}, sourceSystem: 'wgs84' },
    { type: 'line', coords: [[1, 2], [3, 4]], style: {}, sourceSystem: 'wgs84' }
  ]);
  layer.clear();
  assert.equal(layer.count(), 0);
  assert.equal(adapter.calls.filter((c) => c[0] === 'remove').length, 2);
});

test('layer: fit 用要素范围调 fitBounds', () => {
  const adapter = fakeAdapter();
  const layer = Geo.createLayer(adapter, { convert: (l, o) => ({ lat: l, lon: o }), system: 'wgs84' });
  layer.addFeatures([
    { type: 'point', coords: [[10, 20]], style: {}, sourceSystem: 'wgs84' },
    { type: 'point', coords: [[30, 40]], style: {}, sourceSystem: 'wgs84' }
  ]);
  layer.fit();
  const fit = adapter.calls.find((c) => c[0] === 'fit');
  assert.deepEqual(fit.slice(1), [10, 20, 30, 40]);
});

test('layer: redraw 换基准时先收掉旧的再重画', () => {
  const adapter = fakeAdapter();
  let offset = 0;
  const layer = Geo.createLayer(adapter, {
    convert: (lat, lon, target) => (target === 'gcj02' ? { lat: lat + offset, lon: lon + offset } : { lat, lon }),
    system: 'wgs84'
  });
  layer.addFeatures([{ type: 'point', coords: [[30, 120]], style: {}, sourceSystem: 'wgs84' }]);
  offset = 5;
  layer.redraw('gcj02');
  const removes = adapter.calls.filter((c) => c[0] === 'remove');
  assert.equal(removes.length, 1);
  const points = adapter.calls.filter((c) => c[0] === 'point');
  assert.equal(points.length, 2);
  assert.deepEqual(points[1].slice(0, 3), ['point', 35, 125]);
  assert.equal(layer.count(), 1);
});

test('layer: 点的点击回调到 onSelect', () => {
  const adapter = fakeAdapter();
  let picked = null;
  const layer = Geo.createLayer(adapter, {
    convert: (l, o) => ({ lat: l, lon: o }),
    system: 'wgs84',
    onSelect: (feature) => { picked = feature; }
  });
  const feature = { type: 'point', coords: [[1, 2]], name: '点', style: {}, sourceSystem: 'wgs84' };
  layer.addFeatures([feature]);
  assert.equal(typeof adapter.handlers.onClick, 'function');
  adapter.handlers.onClick();
  assert.equal(picked, feature);
});

test('layer: setVisible 交给 adapter', () => {
  const adapter = fakeAdapter();
  const layer = Geo.createLayer(adapter, { convert: (l, o) => ({ lat: l, lon: o }), system: 'wgs84' });
  layer.setVisible(false);
  assert.deepEqual(adapter.calls.find((c) => c[0] === 'visible'), ['visible', false]);
});

test('layer: 样式缺省时用默认色', () => {
  const adapter = fakeAdapter();
  const layer = Geo.createLayer(adapter, { convert: (l, o) => ({ lat: l, lon: o }), system: 'wgs84' });
  layer.addFeatures([{ type: 'line', coords: [[1, 2], [3, 4]], style: {}, sourceSystem: 'wgs84' }]);
  const lineCall = adapter.calls.find((c) => c[0] === 'line');
  assert.equal(lineCall[2].color, '#ff5533');
  assert.equal(lineCall[2].width, 3);
});

test('layer: 没有要素时 fit 不调 fitBounds', () => {
  const adapter = fakeAdapter();
  const layer = Geo.createLayer(adapter, { convert: (l, o) => ({ lat: l, lon: o }), system: 'wgs84' });
  layer.fit();
  assert.equal(adapter.calls.filter((c) => c[0] === 'fit').length, 0);
  assert.equal(layer.bounds(), null);
});

test('layer: 缺 convert 时明确报错', () => {
  assert.throws(() => Geo.createLayer(fakeAdapter(), {}), /convert/);
});

/* 名称标签：导入的 KML 里 <name> 常常就是照片/视频的文件名
   （PhotonMap 自己导出的就是「2026-09-30 145921.mov」这种），
   一屏铺开几百个文件名没法看 —— 所以默认不画，需要时再打开。 */

test('layer: 名称标签默认不画', () => {
  const adapter = fakeAdapter();
  const layer = Geo.createLayer(adapter, { convert: (l, o) => ({ lat: l, lon: o }), system: 'wgs84' });
  layer.addFeatures([
    { type: 'point', coords: [[1, 2]], name: '2026-09-30 145921.mov', style: {}, sourceSystem: 'wgs84' }
  ]);
  const points = adapter.calls.filter((c) => c[0] === 'point');
  assert.equal(points.length, 1);
  assert.equal(points[0][4], '', '默认不该画名称标签');
  assert.equal(layer.labelsVisible(), false);
});

test('layer: 打开名称标签会重画并带上名字，再关掉又去掉', () => {
  const adapter = fakeAdapter();
  const layer = Geo.createLayer(adapter, { convert: (l, o) => ({ lat: l, lon: o }), system: 'wgs84' });
  layer.addFeatures([
    { type: 'point', coords: [[1, 2]], name: '西湖', style: {}, sourceSystem: 'wgs84' }
  ]);
  layer.setLabelsVisible(true);
  let points = adapter.calls.filter((c) => c[0] === 'point');
  assert.equal(points.length, 2, '打开标签要重画一遍');
  assert.equal(points[1][4], '西湖');
  assert.equal(layer.labelsVisible(), true);

  layer.setLabelsVisible(false);
  points = adapter.calls.filter((c) => c[0] === 'point');
  assert.equal(points.length, 3);
  assert.equal(points[2][4], '');
  assert.equal(layer.labelsVisible(), false);
});

test('layer: 切换名称标签时保留逐项显隐状态', () => {
  const adapter = fakeAdapter();
  const layer = Geo.createLayer(adapter, { convert: (l, o) => ({ lat: l, lon: o }), system: 'wgs84' });
  layer.addFeatures([
    { type: 'point', coords: [[1, 2]], name: '甲', style: {}, sourceSystem: 'wgs84' },
    { type: 'point', coords: [[3, 4]], name: '乙', style: {}, sourceSystem: 'wgs84' }
  ]);
  const ids = layer.items().map((it) => it.id);
  layer.setItemVisible(ids[0], false);
  layer.setLabelsVisible(true);
  const live = layer.items();
  assert.equal(live[0].visible, false, '藏起来的那一项不该因为重画又冒出来');
  assert.equal(live[1].visible, true);
});

/* 极简 DOM 桩：够 mount() 把工具条、按钮、信息条建出来并跑一遍导入流程 */
function fakeDom() {
  function El(tag) {
    this.tagName = tag;
    this.children = [];
    this.listeners = {};
    this._text = '';
    this.hidden = false;
    this.disabled = false;
    this.className = '';
    this.value = '';
    this.files = [];
    this.attrs = {};
  }
  El.prototype.setAttribute = function (name, value) { this.attrs[name] = value; };
  El.prototype.getAttribute = function (name) {
    return Object.prototype.hasOwnProperty.call(this.attrs, name) ? this.attrs[name] : null;
  };
  El.prototype.appendChild = function (child) {
    this.children.push(child);
    /* 浏览器里 select 的默认选中项是第一个 option，桩上也照做 */
    if (this.tagName === 'select' && this.children.length === 1) this.value = child.value;
    return child;
  };
  El.prototype.remove = function () {
    const parent = this.parentNode;
    if (!parent) return;
    const i = parent.children.indexOf(this);
    if (i >= 0) parent.children.splice(i, 1);
  };
  El.prototype.addEventListener = function (type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  };
  El.prototype.click = function () { (this.listeners.click || []).forEach((fn) => fn({})); };
  Object.defineProperty(El.prototype, 'textContent', {
    get() { return this._text; },
    set(value) { this._text = String(value); this.children = []; }
  });
  El.prototype.querySelector = function (selector) {
    const want = selector.replace('.', '');
    const walk = (node) => {
      for (const child of node.children) {
        if (child.className === want) return child;
        const hit = walk(child);
        if (hit) return hit;
      }
      return null;
    };
    return walk(this);
  };
  return El;
}

function fakeFile(name, text) {
  return {
    name,
    text: async () => text,
    arrayBuffer: async () => new ArrayBuffer(0)
  };
}

/* 目录模式下的文件：webkitRelativePath 有值（「文件夹/子目录/文件」）。
   浏览器不告诉页面绝对路径，只有这个相对路径能还原层级。 */
function fakeFolderFile(rel, text) {
  const file = fakeFile(rel.split('/').pop(), text);
  file.webkitRelativePath = rel;
  return file;
}

/* 导入有两个入口，对应两个文件输入框：
   - pm-geo-file-input：普通文件对话框（浏览模式），能进目录、看得见文件、
     按住 Ctrl / Shift 原生多选，选完直接导入；
   - pm-geo-folder-input：目录对话框（webkitdirectory），整夹收进来，
     先列清单让用户挑。
   下面的 findFileInput 取的是目录输入框（目录相关用例都在用它），
   findPlainFileInput 取的是浏览模式那个。 */
function findFileInput(container) {
  return container.children.find((c) =>
    c.tagName === 'input' && String(c.className || '').includes('pm-geo-folder-input')) || null;
}

function findPlainFileInput(container) {
  return container.children.find((c) =>
    c.tagName === 'input' && String(c.className || '').includes('pm-geo-file-input')) || null;
}

test('mount: 建出工具条，导入后要素进层里', async () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const adapter = fakeAdapter();
    const container = new El('div');
    const geo = Geo.mount(container, adapter, {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84'
    });
    const tools = container.querySelector('.pm-map-tools');
    assert.ok(tools, '工具条应该建在地图容器里');
    const labels = tools.children.map((c) => c.textContent);
    assert.ok(labels.includes('导入'));
    assert.ok(labels.includes('导入目录'),
      '目录整夹导入要有独立入口（浏览模式的对话框里选不了文件夹）');
    assert.ok(!labels.includes('定位'), '地图上不该再有「定位」按钮');
    assert.ok(!labels.includes('清空'), '地图上不该再有「清空」按钮');

    const kml = '<kml><Placemark><name>点</name><Point><coordinates>120.5,30.5</coordinates></Point></Placemark></kml>';
    const result = await geo.addFiles([fakeFile('a.kml', kml)]);
    assert.equal(result.added, 1);
    assert.deepEqual(result.errors, []);
    assert.equal(geo.count(), 1);
    assert.equal(adapter.calls.filter((c) => c[0] === 'point').length, 1);
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: 坏文件不影响其它文件', async () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const adapter = fakeAdapter();
    const container = new El('div');
    const geo = Geo.mount(container, adapter, {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84'
    });
    const kml = '<kml><Placemark><Point><coordinates>1,2</coordinates></Point></Placemark></kml>';
    const result = await geo.addFiles([
      fakeFile('坏文件.txt', 'x'),
      fakeFile('好文件.kml', kml)
    ]);
    assert.equal(result.added, 1);
    assert.equal(result.errors.length, 1);
    assert.ok(result.errors[0].includes('坏文件.txt'));
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: 源基准按规范默认 WGS-84，工具列里不再有基准下拉', () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const container = new El('div');
    Geo.mount(container, fakeAdapter(), { convert: (l, o) => ({ lat: l, lon: o }), system: 'wgs84' });
    const tools = container.querySelector('.pm-map-tools');
    const selects = tools.children.filter((c) => c.tagName === 'select');
    assert.equal(selects.length, 0, '工具列里不该再有坐标基准下拉');
    assert.ok(!tools.children.some((c) => c.className === 'pm-geo-source'));
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: options.sourceSystem 能指定导入文件的源基准', async () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const adapter = fakeAdapter();
    const container = new El('div');
    const seen = [];
    const geo = Geo.mount(container, adapter, {
      convert: (l, o, target, source) => {
        seen.push(source);
        return { lat: l, lon: o };
      },
      system: 'wgs84',
      sourceSystem: 'gcj02'
    });
    const kml = '<kml><Placemark><Point><coordinates>120.5,30.5</coordinates></Point></Placemark></kml>';
    await geo.addFiles([fakeFile('a.kml', kml)]);
    assert.ok(seen.length > 0, '应当走过坐标换算');
    /* 折 WGS-84 那一步用源基准；落到底图基准那一步的源是 WGS-84 */
    assert.ok(seen.includes('gcj02'), '源基准应当传给坐标换算');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: 工具列里有「名称」开关，点一下才画标签', async () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const adapter = fakeAdapter();
    const container = new El('div');
    const geo = Geo.mount(container, adapter, {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84'
    });
    const tools = container.querySelector('.pm-map-tools');
    const button = tools.children.find((c) => c.className.indexOf('pm-tool-labels') >= 0);
    assert.ok(button, '工具列里应该有「名称」开关');
    assert.equal(button.textContent, '名称');

    const kml = '<kml><Placemark><name>点</name><Point><coordinates>120.5,30.5</coordinates></Point></Placemark></kml>';
    await geo.addFiles([fakeFile('a.kml', kml)]);
    assert.equal(adapter.calls.filter((c) => c[0] === 'point')[0][4], '',
      '导入后默认不画名称');

    button.click();
    const points = adapter.calls.filter((c) => c[0] === 'point');
    assert.equal(points[points.length - 1][4], '点', '点一下开关就该画出名字');
    assert.ok(button.className.indexOf('pm-tool-on') >= 0, '打开后按钮应当点亮');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: control 的 labels 动作能开关名称标签', async () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const adapter = fakeAdapter();
    const container = new El('div');
    const geo = Geo.mount(container, adapter, {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84'
    });
    const kml = '<kml><Placemark><name>点</name><Point><coordinates>120.5,30.5</coordinates></Point></Placemark></kml>';
    await geo.addFiles([fakeFile('a.kml', kml)]);
    geo.control({ type: 'photonmap:geo-control', action: 'labels', visible: true });
    let points = adapter.calls.filter((c) => c[0] === 'point');
    assert.equal(points[points.length - 1][4], '点');
    geo.control({ type: 'photonmap:geo-control', action: 'labels', visible: false });
    points = adapter.calls.filter((c) => c[0] === 'point');
    assert.equal(points[points.length - 1][4], '');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: control 的 group-visibility 能按 id 一批隐藏', async () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const adapter = fakeAdapter();
    const container = new El('div');
    const geo = Geo.mount(container, adapter, {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84'
    });
    const kml = '<kml><Placemark><name>点</name><Point><coordinates>120.5,30.5</coordinates></Point></Placemark></kml>';
    await geo.addFiles([fakeFile('a.kml', kml), fakeFile('b.kml', kml)]);
    const ids = geo.geoItems().map((it) => it.id);
    assert.equal(ids.length, 2);
    geo.control({ type: 'photonmap:geo-control', action: 'group-visibility',
                  ids: [ids[0]], visible: false });
    const live = geo.layer.items();
    assert.equal(live[0].visible, false, '名单里的那一个要藏起来');
    assert.equal(live[1].visible, true, '名单外的不能跟着藏');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

/* ---------------- 视野导出 ---------------- */
test('视野导出: viewportBounds 由容器角点取范围', () => {
  const bounds = Geo.viewportBounds({
    container: { clientWidth: 800, clientHeight: 600 },
    fromPixel: (x, y) => ({ lat: 30 - y / 100, lon: 120 + x / 100 })
  });
  assert.deepEqual(bounds, { minLat: 24, maxLat: 30, minLon: 120, maxLon: 128 });
  assert.equal(Geo.viewportBounds({ container: null }), null);
  assert.equal(Geo.viewportBounds({ container: { clientWidth: 0, clientHeight: 0 } }), null);
});

test('视野导出: 只留在范围内的已定位照片与视频', () => {
  const bounds = { minLat: 30, maxLat: 31, minLon: 120, maxLon: 121 };
  const rows = [
    { name: 'in.jpg', lat: 30.5, lon: 120.5 },
    { name: 'video.mov', lat: 30.6, lon: 120.6, kind: 'video' },
    { name: 'edge.jpg', lat: 30, lon: 121 },
    { name: 'south.jpg', lat: 29.9, lon: 120.5 },
    { name: 'east.jpg', lat: 30.5, lon: 121.1 },
    { name: 'bad.jpg', lat: null, lon: 120.5 }
  ];
  assert.deepEqual(
    Geo.selectInViewport(rows, bounds).map((r) => r.name),
    ['in.jpg', 'video.mov', 'edge.jpg']
  );
  assert.deepEqual(Geo.selectInViewport(rows, null), []);
});

test('视野导出: 视野跨 180 度经线时按两段区间判断', () => {
  const bounds = { minLat: 0, maxLat: 1, minLon: 179, maxLon: -179 };
  const rows = [
    { name: 'west.jpg', lat: 0.5, lon: 179.5 },
    { name: 'east.jpg', lat: 0.5, lon: -179.5 },
    { name: 'out.jpg', lat: 0.5, lon: 0 }
  ];
  assert.deepEqual(Geo.selectInViewport(rows, bounds).map((r) => r.name), ['west.jpg', 'east.jpg']);
});

test('视野导出: KML 按日期分组、含视频类型、写 WGS-84 坐标并转义', () => {
  const rows = [
    {
      name: 'IMG_1.JPG', title: 'A & B <家>', taken_at: '2026-10-01 10:00:00',
      lat: 30.1234567, lon: 120.1234567, wgs_lat: 30.1, wgs_lon: 120.1, altitude: 12.5
    },
    {
      name: 'VID_2.MOV', title: '视频', taken_at: '2026-10-02 11:00:00',
      lat: 30.2, lon: 120.2, wgs_lat: 30.2, wgs_lon: 120.2, kind: 'video'
    }
  ];
  const kml = Geo.buildViewportKml(rows);
  /* 声明了 gx 命名空间：带时间的轨迹要用 gx:Track */
  assert.ok(kml.includes('<kml xmlns="http://www.opengis.net/kml/2.2" ' +
    'xmlns:gx="http://www.google.com/kml/ext/2.2">'));
  assert.ok(kml.includes('<name>2026-10-01</name>'));
  assert.ok(kml.includes('<name>2026-10-02</name>'));
  assert.ok(kml.includes('A &amp; B &lt;家&gt;'));
  assert.ok(kml.includes('<coordinates>120.100000,30.100000,0</coordinates>'));
  assert.ok(kml.includes('类型：视频'));
  assert.ok(kml.includes('海拔：12.5 m'));
  /* 没有缩略图和媒体路径：用户选的是「仅点位元数据」 */
  assert.ok(!kml.includes('<img'));
  assert.ok(!kml.includes('file://'));
});

test('视野导出: KML 缺 WGS 字段时退回当前基准坐标', () => {
  const kml = Geo.buildViewportKml([{ name: 'x.jpg', lat: 31.2, lon: 121.3 }]);
  assert.ok(kml.includes('<coordinates>121.300000,31.200000,0</coordinates>'));
});

test('视野导出: GeoJSON 结构、类型标记与 WGS-84 顺序', () => {
  const rows = [
    { name: 'a.jpg', title: '照片', taken_at: '2026-10-01 10:00:00', lat: 30.1, lon: 120.1, wgs_lat: 30.1, wgs_lon: 120.1 },
    { name: 'b.mov', title: '视频', lat: 30.2, lon: 120.2, wgs_lat: 30.2, wgs_lon: 120.2, kind: 'video' }
  ];
  const doc = JSON.parse(Geo.buildViewportGeoJson(rows));
  assert.equal(doc.type, 'FeatureCollection');
  assert.equal(doc.features.length, 2);
  assert.deepEqual(doc.features[0].geometry.coordinates, [120.1, 30.1]);
  assert.deepEqual(doc.features[0].properties.wgs84, [120.1, 30.1]);
  assert.equal(doc.features[0].properties.kind, 'photo');
  assert.equal(doc.features[1].properties.kind, 'video');
  assert.ok(!('thumb' in doc.features[0].properties));
  assert.ok(!('full' in doc.features[0].properties));
});

test('视野导出: 文件名按地点命名并清理非法字符', () => {
  assert.equal(Geo.safeFileName('杭州市西湖区', '.kml'), '杭州市西湖区.kml');
  assert.equal(Geo.safeFileName('a/b:c*d', '.geojson'), 'abcd.geojson');
  assert.equal(Geo.safeFileName('   ', '.kml'), 'photos-viewport.kml');
});

test('视野导出: 视角元数据写进 KML 并能读回', () => {
  const view = { place: '西湖区', lat: 30.25, lon: 120.13, zoom: 15, system: 'wgs84' };
  const kml = Geo.buildViewportKml(
    [{ name: 'a.jpg', lat: 30.25, lon: 120.13, wgs_lat: 30.25, wgs_lon: 120.13 }],
    { name: '西湖区', view }
  );
  assert.ok(kml.includes('<Data name="photonmap">'));
  const meta = Geo.readViewMeta(kml, '西湖区.kml');
  assert.equal(meta.place, '西湖区');
  assert.equal(meta.zoom, 15);
  assert.equal(meta.lat, 30.25);
  assert.equal(meta.lon, 120.13);
});

test('视野导出: 视角元数据写进 GeoJSON 并能读回', () => {
  const view = { place: '三亚', lat: 18.25, lon: 109.5, zoom: 14, system: 'wgs84' };
  const text = Geo.buildViewportGeoJson([], { name: '三亚', view });
  const meta = Geo.readViewMeta(text, '三亚.geojson');
  assert.equal(meta.place, '三亚');
  assert.equal(meta.zoom, 14);
  assert.equal(Geo.readViewMeta('{"type":"FeatureCollection"}', 'x.geojson'), null);
});

test('视野导出: 反查地名走后端并在失败时返回空串', async () => {
  const seen = [];
  const fakeFetch = async (url) => {
    seen.push(url);
    return { ok: true, json: async () => ({ ok: true, label: '西湖区' }) };
  };
  assert.equal(await Geo.reversePlace(30.25, 120.13, 'amap', fakeFetch), '西湖区');
  assert.ok(seen[0].includes('/api/geocode/reverse?lat=30.25'));
  assert.ok(seen[0].includes('engine=amap'));
  assert.equal(await Geo.reversePlace(0, 0, 'leaflet', async () => ({ ok: false })), '');
});

test('视野导出: 导出按钮按地名命名并写入视角', async () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  const blobs = [];
  globalThis.document = {
    createElement: (tag) => new El(tag),
    body: { appendChild() {}, removeChild() {} }
  };
  const savedBlob = globalThis.Blob;
  const savedURL = globalThis.URL;
  globalThis.Blob = function (parts) { blobs.push(parts.join('')); };
  globalThis.URL = { createObjectURL: () => 'blob:x', revokeObjectURL() {} };
  try {
    const bounds = { minLat: 30, maxLat: 31, minLon: 120, maxLon: 121 };
    const adapter = Object.assign(fakeAdapter(), {
      container: { clientWidth: 100, clientHeight: 100 },
      fromPixel: (x, y) => ({ lat: 31 - y / 100, lon: 120 + x / 100 }),
      getZoom: () => 14
    });
    const container = new El('div');
    const messages = [];
    const names = [];
    Geo.mount(container, adapter, {
      convert: (l, o) => ({ lat: l, lon: o }), system: 'wgs84', live: true,
      getPhotos: () => [{ name: 'a.jpg', lat: 30.5, lon: 120.5, wgs_lat: 30.5, wgs_lon: 120.5 }],
      fetch: async () => ({ ok: true, json: async () => ({ ok: true, label: '杭州市/西湖区' }) }),
      onStatus: (text) => messages.push(text),
      download: null
    });
    /* 拦截 createElement('a') 的 download 属性：桩里没有真实下载 */
    const button = container.querySelector('.pm-map-tools').children
      .find((c) => c.textContent === '导出');
    button.click();
    /* 等反查的 Promise 结算 */
    await new Promise((resolve) => setTimeout(resolve, 0));
    assert.equal(blobs.length, 1);
    assert.ok(blobs[0].includes('<Data name="photonmap">'));
    assert.ok(blobs[0].includes('西湖区'));
    assert.ok(messages.some((m) => m.includes('西湖区')));
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
    globalThis.Blob = savedBlob;
    globalThis.URL = savedURL;
  }
});

test('视野导出: loadEntries 从服务端恢复地理文件与分组', async () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const view = { place: '三亚', lat: 18.25, lon: 109.5, zoom: 14, system: 'wgs84' };
    const text = Geo.buildViewportGeoJson(
      [{ name: 'a.jpg', lat: 18.25, lon: 109.5, wgs_lat: 18.25, wgs_lon: 109.5 }],
      { view }
    );
    const fetched = [];
    const fetcher = async (url) => {
      fetched.push(url);
      return { ok: true, text: async () => text };
    };
    const emitted = [];
    const geo = Geo.mount(new El('div'), fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }), system: 'wgs84',
      onPlaces: (places) => emitted.push(places),
      fetch: fetcher
    });
    const result = await geo.loadEntries([
      { path: 'C:\\trip\\三亚.geojson', folder: '旅行' }
    ]);
    assert.equal(result.loaded, 1);
    assert.deepEqual(result.errors, []);
    assert.ok(fetched[0].includes('path='));
    const last = emitted[emitted.length - 1];
    assert.equal(last[0].place, '三亚');
    assert.equal(last[0].folder, '旅行');
    assert.equal(last[0].path, 'C:\\trip\\三亚.geojson');
    assert.equal(last[0].zoom, 14);
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('视野导出: 导入文件回报地点列表（含文件夹分组）', async () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const view = { place: '西湖', lat: 30.25, lon: 120.13, zoom: 15, system: 'wgs84' };
    const text = Geo.buildViewportGeoJson(
      [{ name: 'a.jpg', lat: 30.25, lon: 120.13, wgs_lat: 30.25, wgs_lon: 120.13 }],
      { view }
    );
    const placesSeen = [];
    const geo = Geo.mount(new El('div'), fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }), system: 'wgs84',
      onPlaces: (places) => placesSeen.push(places)
    });
    const file = {
      name: '西湖.geojson',
      webkitRelativePath: '旅行/西湖.geojson',
      text: async () => text
    };
    const result = await geo.addFiles([file], true);
    assert.equal(result.added, 1);
    assert.equal(placesSeen.length, 1);
    assert.equal(placesSeen[0][0].place, '西湖');
    assert.equal(placesSeen[0][0].folder, '旅行');
    assert.equal(placesSeen[0][0].file, '西湖.geojson');
    assert.equal(placesSeen[0][0].zoom, 15);
    geo.clear();
    assert.equal(placesSeen[placesSeen.length - 1].length, 0);
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: 只有 serve 模式显示导出按钮，点击可生成文件', async () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  const blobs = [];
  globalThis.document = {
    createElement: (tag) => new El(tag),
    body: { appendChild() {}, removeChild() {} }
  };
  const savedBlob = globalThis.Blob;
  const savedURL = globalThis.URL;
  globalThis.Blob = function (parts) { blobs.push(parts.join('')); };
  globalThis.URL = { createObjectURL: () => 'blob:x', revokeObjectURL() {} };
  try {
    const photos = [{ name: 'a.jpg', lat: 30.5, lon: 120.5, wgs_lat: 30.5, wgs_lon: 120.5 }];
    const bounds = { minLat: 30, maxLat: 31, minLon: 120, maxLon: 121 };
    const adapter = Object.assign(fakeAdapter(), {
      container: { clientWidth: 100, clientHeight: 100 },
      fromPixel: (x, y) => ({
        lat: bounds.maxLat - (y / 100) * (bounds.maxLat - bounds.minLat),
        lon: bounds.minLon + (x / 100) * (bounds.maxLon - bounds.minLon)
      })
    });
    /* 静态导出不该出现导出入口 */
    const staticContainer = new El('div');
    Geo.mount(staticContainer, adapter, {
      convert: (l, o) => ({ lat: l, lon: o }), system: 'wgs84', live: false,
      getPhotos: () => photos
    });
    const staticLabels = staticContainer.querySelector('.pm-map-tools').children
      .map((c) => c.textContent);
    assert.ok(!staticLabels.includes('导出'));

    const container = new El('div');
    const messages = [];
    const geo = Geo.mount(container, adapter, {
      convert: (l, o) => ({ lat: l, lon: o }), system: 'wgs84', live: true,
      getPhotos: () => photos,
      fetch: async () => ({ ok: false }),   /* 反查失败也要能导出 */
      onStatus: (text) => messages.push(text)
    });
    const tools = container.querySelector('.pm-map-tools');
    const exportButton = tools.children.find((c) => c.textContent === '导出');
    assert.ok(exportButton);
    exportButton.click();
    await new Promise((resolve) => setTimeout(resolve, 0));
    assert.equal(blobs.length, 1);
    assert.ok(blobs[0].includes('<Placemark>'));
    assert.ok(messages.some((m) => m.includes('KML')));

    /* 切到 GeoJSON 再导一次：格式是个小按钮，点一下轮换 */
    const format = tools.children.find((c) => String(c.className).indexOf('pm-export-format') >= 0);
    assert.ok(format, '导出格式控件不见了');
    assert.equal(format.textContent, 'KML');
    format.click();
    assert.equal(format.textContent, 'JSON');
    exportButton.click();
    await new Promise((resolve) => setTimeout(resolve, 0));
    assert.equal(JSON.parse(blobs[1]).features.length, 1);
    assert.ok(messages.some((m) => m.includes('GeoJSON')));
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
    globalThis.Blob = savedBlob;
    globalThis.URL = savedURL;
  }
});

/* ---------------- 持久化模式下的导入入口与注册表恢复 ---------------- */

test('mount: persist 模式的导入入口在地图上，排在「导出」下面', () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const container = new El('div');
    Geo.mount(container, fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84',
      live: true,
      persist: true,
      getPhotos: () => []
    });
    const labels = container.querySelector('.pm-map-tools').children.map((c) => c.textContent);
    assert.ok(labels.includes('导入'), '持久化模式也该有地图内的导入按钮');
    assert.ok(labels.includes('导入目录'), '目录整夹导入要有独立入口');
    assert.ok(!labels.includes('文件夹'), '不该再有一个光秃秃的「文件夹」按钮');
    assert.ok(labels.indexOf('导入') > labels.indexOf('导出'),
      '导入按钮要排在导出按钮下面');
    assert.ok(!labels.includes('定位'), '地图上不该再有「定位」按钮');
    assert.ok(!labels.includes('清空'), '地图上不该再有「清空」按钮');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: 导出格式是小按钮，不是原生下拉框', () => {
  /* 原生 select 带上「GeoJSON」字样实测有 81px 宽，
     而同一列的按钮只有 38px —— 比例完全不对，所以换成了同尺寸的小按钮。 */
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const container = new El('div');
    Geo.mount(container, fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84',
      live: true,
      getPhotos: () => []
    });
    const tools = container.querySelector('.pm-map-tools');
    const format = tools.children.find((c) => String(c.className).indexOf('pm-export-format') >= 0);
    assert.ok(format, '工具列里没有导出格式控件');
    assert.equal(String(format.tagName).toUpperCase(), 'BUTTON', '导出格式不该是原生下拉框');
    assert.ok(String(format.className).indexOf('pm-tool') >= 0,
      '导出格式要跟同列按钮共用同一套样式');
    assert.equal(format.textContent, 'KML');
    /* 点一下换一个，再点回来 */
    format.click();
    assert.equal(format.textContent, 'JSON');
    format.click();
    assert.equal(format.textContent, 'KML');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: 撤掉「定位」「清空」按钮后 fit / clear API 仍在', () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const adapter = fakeAdapter();
    const container = new El('div');
    const geo = Geo.mount(container, adapter, {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84',
      live: true,
      persist: true,
      getPhotos: () => []
    });
    assert.equal(typeof geo.fit, 'function');
    assert.equal(typeof geo.clear, 'function');
    geo.fit();
    geo.clear();
    assert.equal(geo.count(), 0);
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: 静态导出模式保留临时导入入口', () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const container = new El('div');
    Geo.mount(container, fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84'
    });
    const labels = container.querySelector('.pm-map-tools').children.map((c) => c.textContent);
    assert.ok(labels.includes('导入'));
    assert.ok(labels.includes('导入目录'), '目录整夹导入要有独立入口');
    assert.ok(!labels.includes('文件夹'), '不该再有一个光秃秃的「文件夹」按钮');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: 两个导入输入框分工明确 —— 浏览模式不带目录属性，目录模式带', () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  /* 浏览器支持目录模式时，input 上有 webkitdirectory 这个属性 */
  El.prototype.webkitdirectory = true;
  try {
    const container = new El('div');
    Geo.mount(container, fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84'
    });
    /* 浏览模式：普通多选框，不带 webkitdirectory ——
       带了这个属性，浏览器会把对话框切成「只能选文件夹」模式，
       列表区只显示子目录，用户看到的文件夹里只有 KML 时就是一片空白
       （2026-12-29 用户反馈）。 */
    const plain = findPlainFileInput(container);
    assert.ok(plain, '要有浏览模式的文件输入框');
    assert.equal(plain.type, 'file');
    assert.equal(plain.multiple, true, '要能一次选多个');
    assert.notEqual(plain.getAttribute('webkitdirectory'), '',
      '浏览模式的输入框不能带 webkitdirectory，否则对话框里看不到文件');
    assert.ok(!('accept' in plain) || !plain.accept,
      '不能设 accept：带扩展名过滤时目录选择器会藏掉不匹配的文件');

    /* 目录模式：带 webkitdirectory，整夹收进来 */
    const folder = findFileInput(container);
    assert.ok(folder, '要有目录模式的文件输入框');
    assert.equal(folder.type, 'file');
    assert.equal(folder.multiple, true);
    assert.equal(folder.getAttribute('webkitdirectory'), '',
      '目录模式的输入框要能选文件夹');
    assert.ok(!('accept' in folder) || !folder.accept,
      '目录模式也不能设 accept：否则整个文件夹里的文件会漏掉');
  } finally {
    delete El.prototype.webkitdirectory;
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: persist 模式把选中的文件交给壳页面，相对路径一并带上', async () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const picked = [];
    const container = new El('div');
    Geo.mount(container, fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84',
      live: true,
      persist: true,
      getPhotos: () => [],
      onPickFiles: (files) => picked.push(...files)
    });
    /* 浏览模式选单个文件：没有相对路径，直接递过去（老路径不变） */
    const plain = findPlainFileInput(container);
    plain.files = [fakeFile('西湖.kml', '')];
    plain.listeners.change[0]();
    assert.equal(picked.length, 1, '直接选的文件要递过去');
    assert.equal(picked[0].name, '西湖.kml');
    assert.equal(picked[0].rel, '', '直接选中的文件没有相对路径');
    assert.ok(picked[0].file, '文件本体也要递过去');

    /* 选文件夹：先弹清单，确认后才递过去，且带上完整相对路径 */
    const folder = findFileInput(container);
    folder.files = [fakeFolderFile('旅行/2024/青岛.kml', '')];
    folder.listeners.change[0]();
    assert.equal(picked.length, 1, '清单还没确认之前不递过去');
    findByClass(container, 'pm-geo-pick-ok').click();
    assert.equal(picked.length, 2, '确认后递过去');
    assert.equal(picked[1].rel, '旅行/2024/青岛.kml', '文件夹里的文件要带上相对路径');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: 浏览模式选多个文件直接导入，不再多弹一层清单面板', () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const picked = [];
    const container = new El('div');
    Geo.mount(container, fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84',
      persist: true,
      onPickFiles: (files) => picked.push(...files)
    });
    const plain = findPlainFileInput(container);
    /* 用户已经在系统对话框里用 Ctrl / Shift 挑好了 */
    plain.files = [fakeFile('西湖.kml', ''), fakeFile('青岛.kml', '')];
    plain.listeners.change[0]();
    assert.equal(findByClass(container, 'pm-geo-pick'), null,
      '浏览模式不该再弹清单面板');
    assert.equal(picked.length, 2, '选中的文件直接导入');
    assert.equal(picked[0].rel, '西湖.kml', '浏览模式没有目录层级，用文件名顶着');
    assert.equal(picked[1].rel, '青岛.kml');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: 浏览模式里同名文件要错开，不能互相覆盖', () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const picked = [];
    const container = new El('div');
    Geo.mount(container, fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84',
      persist: true,
      onPickFiles: (files) => picked.push(...files)
    });
    const plain = findPlainFileInput(container);
    plain.files = [fakeFile('西湖.kml', ''), fakeFile('西湖.kml', ''), fakeFile('西湖.kml', '')];
    plain.listeners.change[0]();
    assert.equal(picked.length, 3);
    /* 服务端按路径存副本，同名会互相覆盖 —— 这里必须错开 */
    assert.equal(picked[0].rel, '西湖.kml');
    assert.equal(picked[1].rel, '西湖 (2).kml');
    assert.equal(picked[2].rel, '西湖 (3).kml');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: 静态模式下选中的文件按相对路径分组：选文件不分组，选文件夹按第一段分组', async () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const kml = '<kml><Placemark><Point><coordinates>1,2</coordinates></Point></Placemark></kml>';
    const container = new El('div');
    const geo = Geo.mount(container, fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84'
    });
    const plain = findPlainFileInput(container);
    plain.files = [fakeFile('散装.kml', kml)];
    plain.listeners.change[0]();
    await new Promise((r) => setTimeout(r, 0));

    const folder = findFileInput(container);
    folder.files = [fakeFolderFile('旅行/子目录/整夹.kml', kml)];
    folder.listeners.change[0]();
    /* 目录模式要先过清单面板，确认后才导入 */
    findByClass(container, 'pm-geo-pick-ok').click();
    await new Promise((r) => setTimeout(r, 0));

    const places = geo.places();
    const loose = places.find((p) => p.file === '散装.kml');
    const inFolder = places.find((p) => p.file === '整夹.kml');
    assert.equal(loose.folder, '', '直接选的文件不该分组');
    assert.equal(inFolder.folder, '旅行', '文件夹里的文件按第一段分组');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('loadEntries: 注册表里的 KMZ 副本能恢复到地图上', async () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const kml = '<kml><Placemark><Point><coordinates>120.5,30.5</coordinates></Point></Placemark></kml>';
    const zip = makeZip([{ name: 'doc.kml', data: Buffer.from(kml, 'utf8'), method: 0 }]);
    const container = new El('div');
    const geo = Geo.mount(container, fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84',
      fetch: async () => ({ ok: true, arrayBuffer: async () => toArrayBuffer(zip) })
    });
    const result = await geo.loadEntries([
      { path: 'C://work//geofiles//a1b2.kmz', rel: '旅行/a.kmz', folder: '旅行', source: 'import' }
    ]);
    assert.equal(result.loaded, 1);
    assert.deepEqual(result.errors, []);
    assert.equal(geo.places()[0].rel, '旅行/a.kmz');
    assert.equal(geo.places()[0].source, 'import');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('loadEntries: 地点带相对路径，侧栏据此还原文件夹层级', async () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const text = JSON.stringify({
      type: 'FeatureCollection',
      photonmap: { place: '西湖区', lat: 30.25, lon: 120.13, zoom: 15, system: 'wgs84' },
      features: [{ type: 'Feature', geometry: { type: 'Point', coordinates: [120.13, 30.25] },
                   properties: { name: '西湖' } }]
    });
    const container = new El('div');
    const geo = Geo.mount(container, fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84',
      fetch: async () => ({ ok: true, text: async () => text })
    });
    await geo.loadEntries([
      { path: 'C://work//geofiles//a1b2.geojson', rel: '旅行/2024/西湖.geojson',
        folder: '旅行', source: 'import' }
    ]);
    const place = geo.places()[0];
    assert.equal(place.rel, '旅行/2024/西湖.geojson');
    assert.equal(place.place, '西湖区');
    assert.equal(place.zoom, 15);
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('loadEntries: 地点带显示路径，侧栏目录树照它还原层级', async () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const text = JSON.stringify({
      type: 'FeatureCollection',
      photonmap: { place: '西湖区', lat: 30.25, lon: 120.13, zoom: 15, system: 'wgs84' },
      features: [{ type: 'Feature', geometry: { type: 'Point', coordinates: [120.13, 30.25] },
                   properties: { name: '西湖' } }]
    });
    const container = new El('div');
    const geo = Geo.mount(container, fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84',
      fetch: async () => ({ ok: true, text: async () => text })
    });
    await geo.loadEntries([
      { path: 'C://work//geofiles//旅行//2024//西湖.geojson', rel: '旅行/2024/西湖.geojson',
        folder: '归档', source: 'import', display: '归档/旅行/2024/西湖.geojson' }
    ]);
    const place = geo.places()[0];
    /* rel 记的是导入时的样子，display 是侧栏实际显示的路径 */
    assert.equal(place.rel, '旅行/2024/西湖.geojson');
    assert.equal(place.display, '归档/旅行/2024/西湖.geojson');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('地点的显示名取文件名，不取文件内部记的旧地名', async () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    /* 文件叫「云和梯田.kml」，内部 ExtendedData 记的地名是导出时的旧名「崇头镇」 */
    const kml = '<?xml version="1.0" encoding="UTF-8"?>' +
      '<kml xmlns="http://www.opengis.net/kml/2.2"><Document>' +
      '<name>崇头镇</name>' +
      '<ExtendedData><Data name="photonmap"><value>' +
      JSON.stringify({ place: '崇头镇', lat: 28.05, lon: 119.46, zoom: 13, system: 'wgs84' }) +
      '</value></Data></ExtendedData>' +
      '<Placemark><name>一张照片</name><Point><coordinates>119.46,28.05,0</coordinates></Point></Placemark>' +
      '</Document></kml>';
    const geo = Geo.mount(new El('div'), fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }), system: 'wgs84'
    });
    await geo.addFiles([fakeFile('云和梯田.kml', kml)]);
    const place = geo.places()[0];
    /* 显示名是文件名的主名部分 */
    assert.equal(place.name, '云和梯田');
    /* 文件内部记的旧地名仍留着，只是不再当显示名 */
    assert.equal(place.place, '崇头镇');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

/* ---------------- KML 分组树、名称标签与显隐开关（方案 1） ---------------- */

test('kml: 保留内部 Folder 层级（含嵌套、中文名与文档顺序）', () => {
  const kml = `<kml><Document>
    <Placemark><name>直属点</name><Point><coordinates>1,2</coordinates></Point></Placemark>
    <Folder><name>1. 荷兰早期</name>
      <Placemark><name>老教堂塔</name><Point><coordinates>3,4</coordinates></Point></Placemark>
      <Folder><name>子时期</name>
        <Placemark><name>风车</name><Point><coordinates>5,6</coordinates></Point></Placemark>
      </Folder>
    </Folder>
    <Folder><name>2. 巴黎时期</name>
      <Placemark><name>麦田群鸦</name><Point><coordinates>7,8</coordinates></Point></Placemark>
    </Folder>
  </Document></kml>`;
  const fs = Geo.parseKml(kml);
  assert.deepEqual(fs.map((f) => f.name), ['直属点', '老教堂塔', '风车', '麦田群鸦']);
  assert.deepEqual(fs.map((f) => f.folder), ['', '1. 荷兰早期', '1. 荷兰早期/子时期', '2. 巴黎时期']);
});

test('geoPinHtml: 颜色与名称标签进 DOM，名字做 HTML 转义', () => {
  const html = Geo.geoPinHtml({ color: '#9a572b' }, '<img src=x onerror=1> & 麦田');
  assert.ok(html.includes('background:#9a572b'));
  assert.ok(html.includes('pm-geo-label'));
  assert.ok(!html.includes('<img'));
  assert.ok(html.includes('&lt;img'));
  assert.ok(html.includes('&amp; 麦田'));
});

test('layer: 名称标签传给 createGeoPoint，缺名时不传', () => {
  const adapter = fakeAdapter();
  /* 名称标签默认不画（导入的 KML 里名字多半是文件名），
     这里显式打开，验的是「开了以后名字怎么传给引擎」。 */
  const layer = Geo.createLayer(adapter, {
    convert: (l, o) => ({ lat: l, lon: o }),
    system: 'wgs84',
    showLabels: true
  });
  layer.addFeatures([
    { type: 'point', coords: [[30, 120]], name: '画作 A', style: {}, sourceSystem: 'wgs84' },
    { type: 'point', coords: [[31, 121]], name: '', style: {}, sourceSystem: 'wgs84' }
  ]);
  const points = adapter.calls.filter((c) => c[0] === 'point');
  assert.equal(points[0][4], '画作 A');
  assert.equal(points[1][4], '');
});

test('layer: 单项与按文件夹显隐、按 id 或 owner 定视野', () => {
  const adapter = fakeAdapter();
  const layer = Geo.createLayer(adapter, { convert: (l, o) => ({ lat: l, lon: o }), system: 'wgs84' });
  layer.addFeatures([
    { type: 'point', coords: [[10, 20]], name: 'A', folder: '荷兰/早期', style: {}, sourceSystem: 'wgs84' },
    { type: 'point', coords: [[11, 21]], name: 'B', folder: '荷兰/早期/子期', style: {}, sourceSystem: 'wgs84' },
    { type: 'point', coords: [[30, 40]], name: 'C', folder: '巴黎', style: {}, sourceSystem: 'wgs84' }
  ], 'a.kml');
  const ids = layer.items().map((it) => it.id);
  assert.equal(layer.setItemVisible(ids[0], false), true);
  assert.equal(layer.items()[0].visible, false);
  assert.deepEqual(adapter.calls.find((c) => c[0] === 'visible'), ['visible', false]);

  assert.equal(layer.setFolderVisible('a.kml', '荷兰', false), 2);
  assert.equal(layer.items()[1].visible, false);
  assert.equal(layer.items()[2].visible, true);

  layer.fitOwner('a.kml', '巴黎');
  assert.deepEqual(adapter.calls.filter((c) => c[0] === 'fit').pop().slice(1), [30, 40, 30, 40]);
  layer.fitIds([ids[0], ids[1]]);
  assert.deepEqual(adapter.calls.filter((c) => c[0] === 'fit').pop().slice(1), [10, 20, 11, 21]);
});

test('mount: onItems 回报 KML Folder 与要素，显隐控制回传状态', async () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const adapter = fakeAdapter();
    const emitted = [];
    const geo = Geo.mount(new El('div'), adapter, {
      convert: (l, o) => ({ lat: l, lon: o }), system: 'wgs84',
      onItems: (items) => emitted.push(items)
    });
    const kml = `<kml><Document><Folder><name>1. 荷兰早期</name>
      <Placemark><name>老教堂塔</name><Point><coordinates>5.5,51.4</coordinates></Point></Placemark>
      <Placemark><name>风车</name><Point><coordinates>5.6,51.5</coordinates></Point></Placemark>
    </Folder></Document></kml>`;
    const res = await geo.addFiles([fakeFile('梵高.kml', kml)]);
    assert.equal(res.added, 2);
    const items = emitted[emitted.length - 1];
    assert.equal(items.length, 2);
    assert.equal(items[0].name, '老教堂塔');
    assert.equal(items[0].kmlFolder, '1. 荷兰早期');
    assert.equal(items[0].visible, true);
    assert.ok(adapter.calls.some((c) => c[0] === 'fit'), '主动导入后视野应移到这批要素');

    geo.control({ action: 'visibility', id: items[0].id, visible: false });
    assert.equal(geo.geoItems()[0].visible, false);
    assert.equal(emitted[emitted.length - 1][0].visible, false);

    geo.control({ action: 'folder-visibility', owner: items[0].owner, folder: '1. 荷兰早期', visible: false });
    assert.ok(geo.geoItems().every((it) => !it.visible));
    geo.control({ action: 'visibility', id: items[0].id, visible: true });
    assert.equal(geo.geoItems()[0].visible, true);
    assert.equal(geo.geoItems()[1].visible, false);
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: autoFitOnImport 为 false 时不改视野（老调用方语义）', async () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const adapter = fakeAdapter();
    const geo = Geo.mount(new El('div'), adapter, {
      convert: (l, o) => ({ lat: l, lon: o }), system: 'wgs84', autoFitOnImport: false
    });
    const kml = '<kml><Placemark><Point><coordinates>1,2</coordinates></Point></Placemark></kml>';
    await geo.addFiles([fakeFile('a.kml', kml)]);
    assert.equal(adapter.calls.filter((c) => c[0] === 'fit').length, 0);
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('loadEntries: 显示名取文件名的最后一段，不受 rel 里目录名影响', async () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const text = JSON.stringify({
      type: 'FeatureCollection',
      photonmap: { place: '崇头镇', lat: 28.05, lon: 119.46, zoom: 13, system: 'wgs84' },
      features: [{ type: 'Feature', geometry: { type: 'Point', coordinates: [119.46, 28.05] },
                   properties: { name: '一张照片' } }]
    });
    const geo = Geo.mount(new El('div'), fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84',
      fetch: async () => ({ ok: true, text: async () => text })
    });
    await geo.loadEntries([
      { path: 'C://work//geofiles//旅行//云和梯田.geojson', rel: '旅行/云和梯田.geojson',
        folder: '旅行', source: 'import', display: '旅行/云和梯田.geojson' }
    ]);
    const place = geo.places()[0];
    assert.equal(place.name, '云和梯田');
    assert.equal(place.place, '崇头镇');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

/* ---- 导入文件夹时的文件清单面板 ---- */

/* 按类名找元素：桩里的 className 可能是多个类拼起来的，
   querySelector 只认全等，所以这里自己走一遍树。 */
function findByClass(root, cls) {
  const stack = [root];
  while (stack.length) {
    const node = stack.shift();
    for (const child of (node.children || [])) {
      const names = String(child.className || '').split(/\s+/);
      if (names.includes(cls)) return child;
      stack.push(child);
    }
  }
  return null;
}

function findAllByClass(root, cls) {
  const out = [];
  const stack = [root];
  while (stack.length) {
    const node = stack.shift();
    for (const child of (node.children || [])) {
      const names = String(child.className || '').split(/\s+/);
      if (names.includes(cls)) out.push(child);
      stack.push(child);
    }
  }
  return out;
}

function folderPickFiles() {
  const kml = '<kml><Placemark><Point><coordinates>1,2</coordinates></Point></Placemark></kml>';
  return [
    fakeFolderFile('旅行/2024/青岛.kml', kml),
    fakeFolderFile('旅行/2024/西湖.kml', kml),
    fakeFolderFile('旅行/说明.txt', '不是地理文件')
  ];
}

test('mount: 选文件夹时先弹文件清单，把文件夹里的文件逐条列出来', () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const container = new El('div');
    const picked = [];
    Geo.mount(container, fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84',
      persist: true,
      onPickFiles: (files) => picked.push(...files)
    });
    const input = findFileInput(container);
    input.files = folderPickFiles();
    input.listeners.change[0]();

    const wrap = findByClass(container, 'pm-geo-pick');
    assert.ok(wrap, '应当弹出文件清单面板');
    assert.equal(wrap.hidden, false, '面板应当是打开的');
    const rows = findAllByClass(container, 'pm-geo-pick-row');
    assert.equal(rows.length, 3, '文件夹里的三个文件都要列出来');
    assert.equal(findByClass(rows[0], 'pm-geo-pick-name').textContent, '旅行/2024/青岛.kml');
    assert.equal(findByClass(rows[2], 'pm-geo-pick-name').textContent, '旅行/说明.txt');
    /* 不支持的文件标出来，且不参与选择 */
    assert.ok(findByClass(rows[2], 'pm-geo-pick-tag'), '不支持的文件要有标记');
    assert.equal(picked.length, 0, '还没确认之前不该导入');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: 清单里 Ctrl 选一部分 → 导入时不带文件夹', () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const container = new El('div');
    const picked = [];
    Geo.mount(container, fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84',
      persist: true,
      onPickFiles: (files) => picked.push(...files)
    });
    const input = findFileInput(container);
    input.files = folderPickFiles();
    input.listeners.change[0]();

    const onCount = () => findAllByClass(container, 'pm-geo-pick-row')
      .filter((r) => r.className.includes('pm-geo-pick-row-on')).length;

    /* 默认全选能导入的两个 */
    assert.equal(onCount(), 2);

    /* 全不选，再 Ctrl 点第一个 → 加选它 */
    findByClass(container, 'pm-geo-pick-none').click();
    assert.equal(onCount(), 0);
    let rows = findAllByClass(container, 'pm-geo-pick-row');
    rows[0].listeners.click[0]({ ctrlKey: true });
    assert.equal(onCount(), 1, 'Ctrl 点一下是加选');

    /* 再 Ctrl 点第二个 → 两个都选中 */
    rows = findAllByClass(container, 'pm-geo-pick-row');
    rows[1].listeners.click[0]({ ctrlKey: true });
    assert.equal(onCount(), 2);

    /* 再 Ctrl 点第一个 → 取消它，只剩第二个 */
    rows = findAllByClass(container, 'pm-geo-pick-row');
    rows[0].listeners.click[0]({ ctrlKey: true });
    assert.equal(onCount(), 1);

    findByClass(container, 'pm-geo-pick-ok').click();
    assert.equal(picked.length, 1, '只导入选中的那一个');
    assert.equal(picked[0].rel, '西湖.kml', '只选一部分时不带文件夹');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: 清单里全部选中 → 导入时带文件夹', () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const container = new El('div');
    const picked = [];
    Geo.mount(container, fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84',
      persist: true,
      onPickFiles: (files) => picked.push(...files)
    });
    const input = findFileInput(container);
    input.files = folderPickFiles();
    input.listeners.change[0]();

    findByClass(container, 'pm-geo-pick-ok').click();
    assert.equal(picked.length, 2, '能导入的两个都导入');
    assert.equal(picked[0].rel, '旅行/2024/青岛.kml', '全选时保留完整相对路径');
    assert.equal(picked[1].rel, '旅行/2024/西湖.kml');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: 直接选单个文件不走清单面板（老路径不变）', () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const container = new El('div');
    const picked = [];
    Geo.mount(container, fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84',
      persist: true,
      onPickFiles: (files) => picked.push(...files)
    });
    const input = findPlainFileInput(container);
    input.files = [fakeFile('西湖.kml', '<kml/>')];
    input.listeners.change[0]();
    assert.equal(findByClass(container, 'pm-geo-pick'), null, '不该弹清单面板');
    assert.equal(picked.length, 1);
    assert.equal(picked[0].rel, '', '直接选的文件没有相对路径');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

/* 2026-12-29 用户反馈：「导入文件夹还是看不到具体文件」。
 * 根因：目录模式判据只看 webkitRelativePath，
 * 而有些环境（WebView2 的原生对话框、部分 Edge 版本）选文件夹后
 * **不填**相对路径，只把文件堆回来 → 判成「直接选了多个文件」→
 * 整包静默导入 → 用户既看不到清单也没法挑着传。
 * 修复：一次选多个文件一律走清单面板（单文件仍走老路径）。 */

test('mount: 选了多个文件（浏览器没给相对路径）也要弹清单，不能静默整包导入', () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const container = new El('div');
    const picked = [];
    Geo.mount(container, fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84',
      persist: true,
      onPickFiles: (files) => picked.push(...files)
    });
    const input = findFileInput(container);
    /* 没有 webkitRelativePath —— 模拟 WebView2 选文件夹后的返回 */
    input.files = [fakeFile('甲.kml', ''), fakeFile('乙.kml', '')];
    input.listeners.change[0]();

    assert.ok(findByClass(container, 'pm-geo-pick'), '应当弹清单面板');
    const rows = findAllByClass(container, 'pm-geo-pick-row');
    assert.equal(rows.length, 2, '两个文件都要列出来');
    assert.equal(picked.length, 0, '确认之前不导入');

    findByClass(container, 'pm-geo-pick-ok').click();
    assert.equal(picked.length, 2, '确认后两个都导入');
    assert.equal(picked[0].rel, '甲.kml', '没有相对路径就用文件名');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: 单个文件仍走老路径（直接导入，不弹面板）', () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const container = new El('div');
    const picked = [];
    Geo.mount(container, fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84',
      persist: true,
      onPickFiles: (files) => picked.push(...files)
    });
    const input = findPlainFileInput(container);
    input.files = [fakeFile('西湖.kml', '')];
    input.listeners.change[0]();
    assert.equal(findByClass(container, 'pm-geo-pick'), null, '单文件不该弹面板');
    assert.equal(picked.length, 1, '单文件直接导入');
    assert.equal(picked[0].rel, '');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});

test('mount: 导入面板标题上带版本号，用户能确认自己跑的是哪一版', () => {
  const El = fakeDom();
  const savedDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new El(tag) };
  try {
    const container = new El('div');
    Geo.mount(container, fakeAdapter(), {
      convert: (l, o) => ({ lat: l, lon: o }),
      system: 'wgs84',
      persist: true,
      appVersion: '0.2.24',
      onPickFiles: () => {}
    });
    const input = findFileInput(container);
    input.files = [fakeFolderFile('旅行/a.kml', ''), fakeFolderFile('旅行/b.kml', '')];
    input.listeners.change[0]();
    const ver = findByClass(container, 'pm-geo-pick-ver');
    assert.ok(ver, '面板标题上要有版本标记');
    assert.equal(ver.textContent, 'v0.2.24');
  } finally {
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
});
