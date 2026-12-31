/* 地理信息文件导入：解析 KML/KMZ/GPX/GeoJSON 并画到地图上。
   纯逻辑部分不碰 document，方便在 node 里单测。

   导入的文件来自互联网，一律当不可信数据：
   - 名称/描述是**纯文本**，只能经 `textContent` 渲染；
     要放进 HTML 必须用 `photo_map.js` 里现成的 `PhotoMap.esc()`。
   - 颜色必须过正则校验（`validColor`）才准进 style。

   已知限制（最小解析器的有意取舍）：
   - 裸 `<`（合法 XML 不允许）处理不一致：后面跟空白 → 该段（到下一个 `>` 为止）
     被当成坏标签跳过；后面跟非空白 → 会造出一个假元素。KML/GPX 里不会出现裸 `<`。 */
(function (root, factory) {
  'use strict';
  var api = factory();
  if (typeof module === 'object' && module.exports) {
    module.exports = api;
  } else {
    root.PhotoMap = root.PhotoMap || {};
    root.PhotoMap.Geo = api;
  }
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  var ENTITIES = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'" };

  /* HTML 那边额外认的实体（比 XML 预定义多一个 nbsp） */
  var ENTITIES_HTML = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: ' ' };

  /* 去掉命名空间前缀并转小写：gx:Track -> track */
  function localName(tag) {
    var s = tag === undefined || tag === null ? '' : String(tag);
    var i = s.indexOf(':');
    if (i >= 0) s = s.slice(i + 1);
    return s.toLowerCase();
  }

  /* 实体反转义：只认 XML 预定义实体与数字字符引用，未知实体原样保留。
     extra 是额外要认的实体表（HTML 那边多一个 nbsp）；不传就只有 XML 预定义实体。 */
  function decodeEntities(text, extra) {
    var table = extra ? ENTITIES_HTML : ENTITIES;
    return String(text).replace(
      /&(#[0-9]+|#[xX][0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]*);/g,
      function (match, body) {
        if (body.charAt(0) === '#') {
          var hex = body.charAt(1) === 'x' || body.charAt(1) === 'X';
          var code = hex ? parseInt(body.slice(2), 16) : parseInt(body.slice(1), 10);
          if (isNaN(code) || code < 0 || code > 0x10ffff) return match;
          return String.fromCodePoint(code);
        }
        var key = body.toLowerCase();
        return Object.prototype.hasOwnProperty.call(table, key) ? table[key] : match;
      }
    );
  }

  function makeNode(name) {
    return { name: name, local: localName(name), attrs: {}, children: [], text: '' };
  }

  /* 找到开始标签的 '>'（跳过引号里的 '>'） */
  function tagEnd(src, start) {
    var quote = '';
    for (var i = start + 1; i < src.length; i++) {
      var c = src.charAt(i);
      if (quote) {
        if (c === quote) quote = '';
        continue;
      }
      if (c === '"' || c === "'") { quote = c; continue; }
      if (c === '>') return i;
    }
    return -1;
  }

  /* 跳过 <!DOCTYPE ...>（含内部子集 [...]） */
  function skipDecl(src, start) {
    var depth = 0;
    for (var i = start + 2; i < src.length; i++) {
      var c = src.charAt(i);
      if (c === '[') depth++;
      else if (c === ']') depth--;
      else if (c === '>' && depth <= 0) return i + 1;
    }
    return src.length;
  }

  /* 解析标签上的属性：名字保留 ':' 前缀，值反转义 */
  function parseAttrs(text) {
    var attrs = {};
    var i = 0;
    while (i < text.length) {
      while (i < text.length && /\s/.test(text.charAt(i))) i++;
      if (i >= text.length) break;
      var nameStart = i;
      while (i < text.length && !/[\s=/]/.test(text.charAt(i))) i++;
      if (i === nameStart) { i++; continue; }
      var name = text.slice(nameStart, i);
      while (i < text.length && /\s/.test(text.charAt(i))) i++;
      var value = '';
      if (text.charAt(i) === '=') {
        i++;
        while (i < text.length && /\s/.test(text.charAt(i))) i++;
        var quote = text.charAt(i);
        if (quote === '"' || quote === "'") {
          i++;
          var quotedStart = i;
          while (i < text.length && text.charAt(i) !== quote) i++;
          value = text.slice(quotedStart, i);
          i++;
        } else {
          var bareStart = i;
          while (i < text.length && !/[\s>]/.test(text.charAt(i))) i++;
          value = text.slice(bareStart, i);
        }
      }
      attrs[name] = decodeEntities(value);
    }
    return attrs;
  }

  /* 最小 XML 解析器：容忍畸形输入，任何情况下都不抛异常。
     节点结构 { name, local, attrs, children, text }。 */
  function parseXml(text) {
    var src = text === undefined || text === null ? '' : String(text);
    var root = null;
    var stack = [];

    function current() {
      return stack.length ? stack[stack.length - 1] : null;
    }

    /* raw=true 表示 CDATA 片段，实体不解析 */
    function addText(chunk, raw) {
      var node = current();
      if (!node) return;
      node.text += raw ? chunk : decodeEntities(chunk);
    }

    /* 结束标签：匹配到栈上的元素就顺带把它上面的未闭合标签一起关掉；
       找不到匹配就忽略（不抛异常）。 */
    function closeTag(name) {
      var want = localName(name);
      for (var i = stack.length - 1; i >= 0; i--) {
        if (stack[i].local === want) {
          stack.length = i;
          return;
        }
      }
    }

    var i = 0;
    while (i < src.length) {
      var lt = src.indexOf('<', i);
      if (lt < 0) {
        addText(src.slice(i), false);
        break;
      }
      if (lt > i) addText(src.slice(i, lt), false);

      if (src.slice(lt, lt + 4) === '<!--') {
        var commentEnd = src.indexOf('-->', lt + 4);
        if (commentEnd < 0) break;
        i = commentEnd + 3;
        continue;
      }
      if (src.slice(lt, lt + 9) === '<![CDATA[') {
        var cdataEnd = src.indexOf(']]>', lt + 9);
        if (cdataEnd < 0) {
          addText(src.slice(lt + 9), true);
          break;
        }
        addText(src.slice(lt + 9, cdataEnd), true);
        i = cdataEnd + 3;
        continue;
      }
      if (src.slice(lt, lt + 2) === '<?') {
        var piEnd = src.indexOf('?>', lt + 2);
        if (piEnd < 0) break;
        i = piEnd + 2;
        continue;
      }
      if (src.slice(lt, lt + 2) === '<!') {
        i = skipDecl(src, lt);
        continue;
      }
      if (src.slice(lt, lt + 2) === '</') {
        var closeEnd = src.indexOf('>', lt);
        if (closeEnd < 0) break;
        closeTag(src.slice(lt + 2, closeEnd).trim());
        i = closeEnd + 1;
        continue;
      }

      var end = tagEnd(src, lt);
      if (end < 0) {
        /* 引号没闭合（文件被截断就是这个形状）：退一步用第一个 '>' 当标签结尾，
           实在没有就把标签算到文件末尾。别在这里 break —— 那样会把已经解析出来的
           内容一起丢掉，用户只看到「导入成功但一条要素都没有」。 */
        end = src.indexOf('>', lt + 1);
        if (end < 0) end = src.length;
      }
      var body = src.slice(lt + 1, end);
      var selfClosing = /\/\s*$/.test(body);
      if (selfClosing) body = body.replace(/\/\s*$/, '');
      var nameMatch = /^([^\s\/]+)/.exec(body);
      if (!nameMatch) {
        i = end + 1;
        continue;
      }
      var node = makeNode(nameMatch[1]);
      node.attrs = parseAttrs(body.slice(nameMatch[1].length));
      var parent = current();
      if (parent) {
        parent.children.push(node);
      } else if (!root) {
        root = node;
      }
      if (!selfClosing) stack.push(node);
      i = end + 1;
    }

    return root || makeNode('');
  }

  /* 只在后代里找，不含 node 自身。
     用显式栈迭代遍历（深嵌套的畸形文件不能靠递归，否则爆调用栈），
     顺序与递归的前序遍历一致：先父后子、同层按文档顺序。 */
  function findAll(node, name) {
    var want = localName(name);
    var out = [];
    if (!node || !node.children) return out;
    var stack = [];
    var i;
    var kids = node.children;
    for (i = kids.length - 1; i >= 0; i--) stack.push(kids[i]);
    while (stack.length) {
      var cur = stack.pop();
      if (cur.local === want) out.push(cur);
      var children = cur.children || [];
      for (i = children.length - 1; i >= 0; i--) stack.push(children[i]);
    }
    return out;
  }

  function findFirst(node, name) {
    var found = findAll(node, name);
    return found.length ? found[0] : null;
  }

  /* 拼接匹配子节点的直接文本 */
  function childText(node, name) {
    if (!node || !node.children) return '';
    var want = localName(name);
    var out = '';
    for (var i = 0; i < node.children.length; i++) {
      if (node.children[i].local === want) out += node.children[i].text;
    }
    return out;
  }

  /* ---------------- 要素与样式 ---------------- */

  /* 默认样式：线 #ff5533 宽 3，面填充 #ff553355（末两位是 alpha） */
  var DEFAULT_COLOR = '#ff5533';
  var DEFAULT_FILL_RGB = '#ff5533';
  var DEFAULT_FILL_ALPHA = '55';
  var DEFAULT_WIDTH = 3;

  /* GeoJSON properties 的白名单：只有这几个字段会被取用，其余一律忽略 */
  var NAME_KEYS = ['name', 'title', 'label'];
  var DESC_KEYS = ['description', 'desc'];

  /* 剥掉 HTML 标签得到纯文本。顺序很要紧，一步都不能换：
     1. 先反转义实体 —— CDATA 里的实体按 CDATA 语义本就该保持字面量，
        不先解就永远清不掉 `&lt;script&gt;`；
     2. 再删标签；
     3. 最后把残留的 < 也去掉 —— 像 `&lt;img src=x onerror=alert(1)`
        这种没有闭合 > 的实体编码标签，前两步都清不掉。
     三步做完，输出里不可能残留 < ：HTML 里只有 < 能开启标记，没有 < 就构不成任何标签，
     即便将来有人误用 innerHTML 也安全。`>` 单独出现只是普通文本（正文里的「温度 > 30」），
     留着比删掉好。 */
  function stripHtml(text) {
    var s = text === undefined || text === null ? '' : String(text);
    s = decodeEntities(s, ENTITIES_HTML);
    s = s.replace(/<[^>]*>/g, '');
    s = s.replace(/</g, '');
    return s.trim();
  }

  /* 颜色必须先过这一关才准进 style */
  function validColor(value) {
    var s = value === undefined || value === null ? '' : String(value).trim();
    return /^#?[0-9a-fA-F]{6}([0-9a-fA-F]{2})?$/.test(s);
  }

  /* CSS 风格的 #rrggbb / #rrggbbaa -> { color: '#rrggbb', alpha: 'aa'|null } */
  function parseCssColor(value) {
    if (!validColor(value)) return null;
    var s = String(value).trim().toLowerCase();
    if (s.charAt(0) === '#') s = s.slice(1);
    return { color: '#' + s.slice(0, 6), alpha: s.length === 8 ? s.slice(6, 8) : null };
  }

  /* KML 的颜色是 aabbggrr -> { color: '#rrggbb', alpha: 'aa' }。
     6 位按 rrggbb 解释（有些工具这么写），不合法返回 null（调用方退回默认色）。 */
  function parseKmlColor(value) {
    var s = String(value === undefined || value === null ? '' : value).trim().toLowerCase();
    var m = /^([0-9a-f]{8})$/.exec(s);
    if (m) {
      var v = m[1];
      return { color: '#' + v.slice(6, 8) + v.slice(4, 6) + v.slice(2, 4), alpha: v.slice(0, 2) };
    }
    m = /^([0-9a-f]{6})$/.exec(s);
    if (m) return { color: '#' + m[1], alpha: 'ff' };
    return null;
  }

  /* 第一个直接子节点（按本地名） */
  function childNode(node, name) {
    if (!node || !node.children) return null;
    var want = localName(name);
    for (var i = 0; i < node.children.length; i++) {
      if (node.children[i].local === want) return node.children[i];
    }
    return null;
  }

  /* 统一要素结构：coords 一律 [lat, lon]（保持文件自己的基准）。
     folder 是 KML 内部的 <Folder> 路径（用 '/' 连接），不是导入文件的目录；
     非 KML 或 Document 直属要素留空串 —— 纯加法，老调用方不用改。 */
  function makeFeature(type, coords, name, desc, style, folder) {
    return {
      type: type,
      coords: coords,
      name: name || '',
      desc: desc || '',
      style: {
        color: style.color,
        width: style.width,
        fill: style.fill
      },
      sourceSystem: 'wgs84',
      folder: folder || ''
    };
  }

  function defaultStyle() {
    return {
      color: DEFAULT_COLOR,
      width: DEFAULT_WIDTH,
      fill: DEFAULT_FILL_RGB + DEFAULT_FILL_ALPHA
    };
  }

  /* ---------------- KML ---------------- */

  /* 文档级的样式表：<Style id="..."> 与 <StyleMap id="...">。
     真实 KML（Google Earth 导出的）几乎都用 <styleUrl> 引用这里的样式，
     不接上这条引用的话导入后全是默认色。

     两点讲究：
     - 字典用 Object.create(null)：普通对象上 id 为 '__proto__' 的 Style 会走
       Object.prototype 的 setter，样式节点被当成原型，'text'/'children' 这些
       原型链上的名字会被误命中；
     - 只收文档级的 Style/StyleMap：Placemark 里内联的 <Style id="..."> 不算，
       否则 id 撞车时可能顶掉真正的文档级样式。 */
  function collectStyleTables(root) {
    var styles = Object.create(null);
    var maps = Object.create(null);
    var i;
    /* 迭代遍历（深嵌套不能递归）。skip 为真表示在 Placemark 或 Pair 子树里，
       那里的 Style 是就地的、不是可被 styleUrl 引用的文档级样式。 */
    var stack = [];
    var kids = root.children || [];
    for (i = kids.length - 1; i >= 0; i--) stack.push([kids[i], false]);
    while (stack.length) {
      var item = stack.pop();
      var node = item[0];
      var skip = item[1];
      var collect = !skip;
      if (node.local === 'placemark' || node.local === 'pair') skip = true;
      if (collect && node.local === 'style' && node.attrs.id) styles[node.attrs.id] = node;
      if (collect && node.local === 'stylemap' && node.attrs.id) maps[node.attrs.id] = node;
      var children = node.children || [];
      for (i = children.length - 1; i >= 0; i--) stack.push([children[i], skip]);
    }
    return { styles: styles, maps: maps };
  }

  /* styleUrl 的文本：'#style1' 或 'style1'，去掉前导 # */
  function styleUrlId(text) {
    var s = String(text === undefined || text === null ? '' : text).trim();
    if (s.charAt(0) === '#') s = s.slice(1);
    return s;
  }

  /* 按 id 找样式：先找 <Style>，再找 <StyleMap> 里 key=normal 的那一对。
     StyleMap 的 Pair 里可能内联 <Style>，也可能再用 <styleUrl> 指向别处。
     depth 有限制，免得 StyleMap 互相引用时绕圈。 */
  function resolveStyleUrl(text, tables, depth) {
    var id = styleUrlId(text);
    if (!id || !tables) return null;
    /* 只认自有属性：id 是文件里来的，不能碰到原型链上的东西 */
    if (Object.prototype.hasOwnProperty.call(tables.styles, id)) return tables.styles[id];
    if (!Object.prototype.hasOwnProperty.call(tables.maps, id)) return null;
    var map = tables.maps[id];
    if (!map) return null;
    var level = depth || 0;
    if (level > 3) return null;
    var pairs = findAll(map, 'pair');
    var fallback = null;
    for (var i = 0; i < pairs.length; i++) {
      /* KML 里 key 是子元素 <key>normal</key>，不是属性 */
      var key = String(childText(pairs[i], 'key')).trim().toLowerCase();
      var s = childNode(pairs[i], 'style');
      if (!s) {
        var pairUrl = childText(pairs[i], 'styleurl');
        if (pairUrl) s = resolveStyleUrl(pairUrl, tables, level + 1);
      }
      if (!s) continue;
      if (key === 'normal') return s;
      if (!fallback) fallback = s;
    }
    return fallback;
  }

  /* Placemark 的样式节点：自己的 <Style> → <styleUrl> 指向的 <Style>
     → <styleUrl> 指向的 <StyleMap> 里 key=normal 的那一对。
     找不到就返回 null（调用方退回默认样式，不报错）。 */
  function placemarkStyleNode(pm, tables) {
    var direct = childNode(pm, 'style');
    if (direct) return direct;
    var url = childText(pm, 'styleurl');
    if (!url) return null;
    return resolveStyleUrl(url, tables, 0);
  }

  /* Placemark 的样式：LineStyle / PolyStyle / IconStyle 里的颜色与线宽。
     颜色是 aabbggrr，转成 #rrggbb；alpha 存在 style.fill 的 alpha 位上。
     读不到或非法就退回默认样式。 */
  function kmlStyle(pm, tables) {
    var st = defaultStyle();
    var node = placemarkStyleNode(pm, tables);
    if (!node) return st;
    var outline = null, outlineAlpha = null;
    var fill = null, fillAlpha = null;

    var line = findFirst(node, 'linestyle');
    if (line) {
      var c = parseKmlColor(childText(line, 'color'));
      if (c) { outline = c.color; outlineAlpha = c.alpha; }
      var w = parseFloat(childText(line, 'width'));
      if (isFinite(w) && w > 0) st.width = w;
    }
    var poly = findFirst(node, 'polystyle');
    if (poly) {
      var fc = parseKmlColor(childText(poly, 'fillcolor'));
      if (fc) { fill = fc.color; fillAlpha = fc.alpha; }
      var oc = parseKmlColor(childText(poly, 'color'));
      if (oc) { outline = oc.color; if (!fill) outlineAlpha = oc.alpha; }
    }
    var icon = findFirst(node, 'iconstyle');
    if (icon && !outline) {
      var ic = parseKmlColor(childText(icon, 'color'));
      if (ic) { outline = ic.color; outlineAlpha = ic.alpha; }
    }

    if (outline) st.color = outline;
    st.fill = (fill || DEFAULT_FILL_RGB) + (fillAlpha || outlineAlpha || DEFAULT_FILL_ALPHA);
    return st;
  }

  /* KML 的 coordinates：空格分隔，每段 lon,lat[,ele] */
  function parseKmlCoordinates(text) {
    var out = [];
    var parts = String(text === undefined || text === null ? '' : text).split(/\s+/);
    for (var i = 0; i < parts.length; i++) {
      if (!parts[i]) continue;
      var seg = parts[i].split(',');
      var lon = parseFloat(seg[0]);
      var lat = parseFloat(seg[1]);
      if (isNaN(lon) || isNaN(lat)) continue;
      out.push([lat, lon]);
    }
    return out;
  }

  /* 单个点：坐标是 "lon,lat"。有些工具写成 "lon lat"，单点时宽容一点，
     否则这个点会被整条丢掉。 */
  function parseKmlPoint(text) {
    var s = String(text === undefined || text === null ? '' : text).trim();
    if (!s) return null;
    var coords = parseKmlCoordinates(s);
    if (coords.length) return coords[0];
    var parts = s.split(/\s+/);
    if (parts.length < 2) return null;
    var lon = parseFloat(parts[0]);
    var lat = parseFloat(parts[1]);
    if (isNaN(lon) || isNaN(lat)) return null;
    return [lat, lon];
  }

  /* Polygon 只取外环（innerBoundaryIs 暂时忽略），环多于一条时取第一条 */
  function kmlPolygonRing(polygon) {
    var outer = childNode(polygon, 'outerboundaryis');
    if (!outer) return [];
    var ring = childNode(outer, 'linearring') || findFirst(outer, 'linearring');
    if (!ring) return [];
    return parseKmlCoordinates(childText(ring, 'coordinates'));
  }

  /* gx:Track 的 gx:coord：空格分隔的 lon lat [ele] */
  function parseTrackCoords(track) {
    var out = [];
    var coords = findAll(track, 'coord');
    for (var i = 0; i < coords.length; i++) {
      /* gx:coord 是**逗号**分隔的（lon,lat,alt），
         跟普通 LineString 的 coordinates（空格分隔）不一样。
         早先按空白切，seg[1] 是 undefined，整条轨迹被当成空的 ——
         导入 gx:Track 得到的线是空的。 */
      var seg = String(coords[i].text).trim().split(/[,\s]+/);
      var lon = parseFloat(seg[0]);
      var lat = parseFloat(seg[1]);
      if (isNaN(lon) || isNaN(lat)) continue;
      out.push([lat, lon]);
    }
    return out;
  }

  /* Placemark 里的几何：Point / LineString / Polygon / MultiGeometry / gx:Track */
  function collectKmlGeometries(node, name, desc, style, out, folder) {
    var kids = node.children || [];
    for (var i = 0; i < kids.length; i++) {
      var k = kids[i];
      var coords;
      if (k.local === 'point') {
        var p = parseKmlPoint(childText(k, 'coordinates'));
        if (p) out.push(makeFeature('point', [p], name, desc, style, folder));
      } else if (k.local === 'linestring') {
        coords = parseKmlCoordinates(childText(k, 'coordinates'));
        if (coords.length) out.push(makeFeature('line', coords, name, desc, style, folder));
      } else if (k.local === 'polygon') {
        coords = kmlPolygonRing(k);
        if (coords.length) out.push(makeFeature('polygon', coords, name, desc, style, folder));
      } else if (k.local === 'multigeometry') {
        collectKmlGeometries(k, name, desc, style, out, folder);
      } else if (k.local === 'multitrack') {
        /* gx:MultiTrack：一堆 gx:Track，递归下去每段一条线 */
        collectKmlGeometries(k, name, desc, style, out, folder);
      } else if (k.local === 'track') {
        coords = parseTrackCoords(k);
        if (coords.length) out.push(makeFeature('line', coords, name, desc, style, folder));
      }
    }
  }

  function parseKml(text) {
    var root = parseXml(text);
    var features = [];
    /* 先收文档级的样式表，Placemark 的 styleUrl 才找得到 */
    var tables = collectStyleTables(root);
    /* 迭代遍历（不递归，深嵌套 <Folder> 不爆栈），顺路记下 KML 内部的
       <Folder> 层级 —— 参考地图里的「按创作时期分组、可隐藏地图项」
       就靠这份 folder 路径还原，原来扁平的 findAll 把它丢掉了。 */
    var stack = [[root, '']];
    while (stack.length) {
      var frame = stack.pop();
      var node = frame[0];
      var folder = frame[1];
      if (node.local === 'placemark') {
        var name = stripHtml(childText(node, 'name'));
        var desc = stripHtml(childText(node, 'description'));
        collectKmlGeometries(node, name, desc, kmlStyle(node, tables), features, folder);
        continue;
      }
      var kids = node.children || [];
      for (var i = kids.length - 1; i >= 0; i--) {
        var child = kids[i];
        var sub = folder;
        if (child.local === 'folder') {
          var fname = stripHtml(childText(child, 'name'));
          sub = fname ? (folder ? folder + '/' + fname : fname) : folder;
        }
        stack.push([child, sub]);
      }
    }
    return features;
  }

  /* ---------------- GPX ---------------- */

  /* trkpt / rtept / wpt 的坐标：lat、lon 是属性 */
  function gpxPoint(node) {
    var lat = parseFloat(node.attrs.lat);
    var lon = parseFloat(node.attrs.lon);
    if (isNaN(lat) || isNaN(lon)) return null;
    return [lat, lon];
  }

  function gpxPoints(nodes) {
    var out = [];
    for (var i = 0; i < nodes.length; i++) {
      var p = gpxPoint(nodes[i]);
      if (p) out.push(p);
    }
    return out;
  }

  function parseGpx(text) {
    var root = parseXml(text);
    var features = [];

    var trks = findAll(root, 'trk');
    for (var i = 0; i < trks.length; i++) {
      var trk = trks[i];
      var name = stripHtml(childText(trk, 'name'));
      var desc = stripHtml(childText(trk, 'desc'));
      var segs = findAll(trk, 'trkseg');
      for (var j = 0; j < segs.length; j++) {
        var coords = gpxPoints(findAll(segs[j], 'trkpt'));
        if (coords.length) features.push(makeFeature('line', coords, name, desc, defaultStyle()));
      }
    }

    var rtes = findAll(root, 'rte');
    for (var k = 0; k < rtes.length; k++) {
      var rte = rtes[k];
      var rcoords = gpxPoints(findAll(rte, 'rtept'));
      if (rcoords.length) {
        features.push(makeFeature('line', rcoords, stripHtml(childText(rte, 'name')),
          stripHtml(childText(rte, 'desc')), defaultStyle()));
      }
    }

    var wpts = findAll(root, 'wpt');
    for (var w = 0; w < wpts.length; w++) {
      var wpt = wpts[w];
      var p = gpxPoint(wpt);
      if (!p) continue;
      features.push(makeFeature('point', [p], stripHtml(childText(wpt, 'name')),
        stripHtml(childText(wpt, 'desc')), defaultStyle()));
    }

    return features;
  }

  /* ---------------- GeoJSON ---------------- */

  /* 旧式的 crs 成员：只认 WGS-84，其余（投影坐标）直接拒绝，不做投影换算。
     判定必须有锚点：子串匹配会把 `urn:...:3857:foo4326` 这种实际是 Web Mercator
     的文件放行，坐标被当成 WGS-84 解释会偏到几千公里外。 */
  var WGS84_CRS = [
    'epsg:4326',
    'crs84',
    'urn:ogc:def:crs:ogc:1.3:crs84',
    'urn:ogc:def:crs:ogc::crs84',
    'urn:ogc:def:crs:epsg::4326',
    'http://www.opengis.net/def/crs/epsg/0/4326'
  ];

  function isWgs84Crs(name) {
    var s = String(name === undefined || name === null ? '' : name).trim().toLowerCase();
    if (!s) return false;
    if (WGS84_CRS.indexOf(s) >= 0) return true;
    /* URN 形式做结构化解析：最后一段必须正好是 4326，且 epsg 必须作为
       一个完整的段出现（不是子串）。这样 urn:ogc:def:crs:epsg:6.6:4326
       这类老写法也认，而 urn:...:3857:foo4326 这种带尾巴的一律不认。 */
    if (s.indexOf('urn:') !== 0) return false;
    var parts = s.split(':');
    if (parts.length < 2) return false;
    if (parts[parts.length - 1] !== '4326') return false;
    for (var i = 0; i < parts.length - 1; i++) {
      if (parts[i] === 'epsg') return true;
    }
    return false;
  }

  function checkGeoJsonCrs(obj) {
    if (!obj || !obj.crs) return;
    var name = '';
    if (obj.crs.properties && obj.crs.properties.name) name = String(obj.crs.properties.name);
    else if (obj.crs.name) name = String(obj.crs.name);
    name = name.trim();
    if (isWgs84Crs(name)) return;
    throw new Error('不支持的坐标系: ' + (name || '未知') + '（只支持 WGS-84 / EPSG:4326）');
  }

  /* properties 的白名单字段：取第一个有值的 */
  function propertyText(props, keys) {
    if (!props || typeof props !== 'object') return '';
    for (var i = 0; i < keys.length; i++) {
      var v = props[keys[i]];
      if (v === undefined || v === null || typeof v === 'object') continue;
      var s = stripHtml(String(v));
      if (s) return s;
    }
    return '';
  }

  function pickColor(props, keys) {
    for (var i = 0; i < keys.length; i++) {
      if (!Object.prototype.hasOwnProperty.call(props, keys[i])) continue;
      var c = parseCssColor(props[keys[i]]);
      if (c) return c;
    }
    return null;
  }

  /* GeoJSON properties 里的样式：颜色要校验，不合法就退回默认 */
  function geoJsonStyle(props) {
    var st = defaultStyle();
    if (!props || typeof props !== 'object') return st;
    var alpha = null;
    var c = pickColor(props, ['stroke', 'color', 'marker-color']);
    if (c) {
      st.color = c.color;
      if (c.alpha) alpha = c.alpha;
    }
    var f = pickColor(props, ['fill']);
    if (f) st.fill = f.color + (f.alpha || alpha || DEFAULT_FILL_ALPHA);
    else if (alpha) st.fill = DEFAULT_FILL_RGB + alpha;
    var w = Number(props['stroke-width']);
    if (isFinite(w) && w > 0) st.width = w;
    return st;
  }

  /* GeoJSON 坐标是 [lon, lat] -> 输出 [lat, lon] */
  function geoJsonRing(ring) {
    var out = [];
    if (!ring || !ring.length) return out;
    for (var i = 0; i < ring.length; i++) {
      var c = ring[i];
      if (!c || c.length < 2) continue;
      var lon = Number(c[0]);
      var lat = Number(c[1]);
      if (isNaN(lon) || isNaN(lat)) continue;
      out.push([lat, lon]);
    }
    return out;
  }

  function geoJsonPoint(coords) {
    if (!coords || coords.length < 2) return null;
    var lon = Number(coords[0]);
    var lat = Number(coords[1]);
    if (isNaN(lon) || isNaN(lat)) return null;
    return [lat, lon];
  }

  function collectGeoJsonGeometry(geom, name, desc, style, out) {
    if (!geom || typeof geom !== 'object') return;
    var type = String(geom.type || '').toLowerCase();
    var i, c, ring;
    if (type === 'point') {
      c = geoJsonPoint(geom.coordinates);
      if (c) out.push(makeFeature('point', [c], name, desc, style));
    } else if (type === 'multipoint') {
      var pts = geom.coordinates || [];
      for (i = 0; i < pts.length; i++) {
        c = geoJsonPoint(pts[i]);
        if (c) out.push(makeFeature('point', [c], name, desc, style));
      }
    } else if (type === 'linestring') {
      ring = geoJsonRing(geom.coordinates);
      if (ring.length) out.push(makeFeature('line', ring, name, desc, style));
    } else if (type === 'multilinestring') {
      var lines = geom.coordinates || [];
      for (i = 0; i < lines.length; i++) {
        ring = geoJsonRing(lines[i]);
        if (ring.length) out.push(makeFeature('line', ring, name, desc, style));
      }
    } else if (type === 'polygon') {
      /* 只取外环，内环（洞）暂时忽略 */
      ring = geoJsonRing((geom.coordinates || [])[0]);
      if (ring.length) out.push(makeFeature('polygon', ring, name, desc, style));
    } else if (type === 'multipolygon') {
      var polys = geom.coordinates || [];
      for (i = 0; i < polys.length; i++) {
        ring = geoJsonRing((polys[i] || [])[0]);
        if (ring.length) out.push(makeFeature('polygon', ring, name, desc, style));
      }
    } else if (type === 'geometrycollection') {
      var geoms = geom.geometries || [];
      for (i = 0; i < geoms.length; i++) {
        collectGeoJsonGeometry(geoms[i], name, desc, style, out);
      }
    }
  }

  function collectGeoJson(obj, out) {
    if (!obj || typeof obj !== 'object') return;
    /* 嵌在里面的 FeatureCollection 也可能自带 crs，一并查 */
    checkGeoJsonCrs(obj);
    var type = String(obj.type || '').toLowerCase();
    var i;
    if (type === 'featurecollection') {
      var list = obj.features || [];
      for (i = 0; i < list.length; i++) collectGeoJson(list[i], out);
      return;
    }
    if (type === 'feature') {
      var props = obj.properties || {};
      var name = propertyText(props, NAME_KEYS);
      var desc = propertyText(props, DESC_KEYS);
      collectGeoJsonGeometry(obj.geometry, name, desc, geoJsonStyle(props), out);
      return;
    }
    if (type === 'geometrycollection') {
      var geoms = obj.geometries || [];
      for (i = 0; i < geoms.length; i++) collectGeoJsonGeometry(geoms[i], '', '', defaultStyle(), out);
      return;
    }
    /* 裸的几何对象 */
    collectGeoJsonGeometry(obj, '', '', defaultStyle(), out);
  }

  function parseGeoJson(obj) {
    if (typeof obj === 'string') {
      try {
        obj = JSON.parse(obj);
      } catch (e) {
        throw new Error('不是有效的 JSON');
      }
    }
    if (!obj || typeof obj !== 'object') throw new Error('GeoJSON 内容为空');
    checkGeoJsonCrs(obj);
    var features = [];
    collectGeoJson(obj, features);
    return features;
  }

  /* ---------------- 分派 ---------------- */

  /* 按小写扩展名分派；.json 也当 geojson */
  function parse(text, filename) {
    var name = filename === undefined || filename === null ? '' : String(filename);
    var lower = name.toLowerCase();
    var dot = lower.lastIndexOf('.');
    var ext = dot >= 0 ? lower.slice(dot + 1) : '';
    if (ext === 'kml') return { features: parseKml(text), format: 'kml' };
    if (ext === 'gpx') return { features: parseGpx(text), format: 'gpx' };
    if (ext === 'geojson' || ext === 'json') {
      return { features: parseGeoJson(text), format: 'geojson' };
    }
    throw new Error('不支持的文件类型: ' + name);
  }

  /* ---------------- KMZ（就是 zip） ----------------

     浏览器没有 zip 库，这里只解析 zip 的结构本身，不整包解压：
     末尾的 End of Central Directory 记着中央目录在哪、里面有几个条目；
     每个条目再指回自己的本地头，本地头后面才是数据。
     只支持 stored（0）与 deflate（8）两种压缩方式 —— 这两种覆盖了绝大多数 KMZ。 */

  var ZIP_EOCD = 0x06054b50;
  var ZIP_CENTRAL = 0x02014b50;
  var ZIP_LOCAL = 0x04034b50;

  function u16(bytes, offset) {
    return bytes[offset] | (bytes[offset + 1] << 8);
  }

  function u32(bytes, offset) {
    return (bytes[offset] | (bytes[offset + 1] << 8) |
            (bytes[offset + 2] << 16) | (bytes[offset + 3] << 24)) >>> 0;
  }

  function decodeUtf8(bytes) {
    return new TextDecoder('utf-8').decode(bytes);
  }

  /* 末尾的 EOCD 前面可能还有最多 65535 字节的注释，所以要往回扫 */
  function findEndOfCentralDirectory(bytes) {
    var limit = Math.max(0, bytes.length - 22 - 65535);
    for (var i = bytes.length - 22; i >= limit; i--) {
      if (u32(bytes, i) === ZIP_EOCD) return i;
    }
    return -1;
  }

  async function inflateRaw(bytes) {
    if (typeof DecompressionStream === 'undefined') {
      throw new Error('当前浏览器不支持 KMZ，请改用 .kml');
    }
    var stream = new Blob([bytes]).stream()
      .pipeThrough(new DecompressionStream('deflate-raw'));
    var buffer = await new Response(stream).arrayBuffer();
    return new Uint8Array(buffer);
  }

  /* 读出 zip 里的全部条目：[{ name, bytes }]，按中央目录的顺序 */
  async function readZip(buffer) {
    var bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
    var eocd = findEndOfCentralDirectory(bytes);
    if (eocd < 0) throw new Error('这不是一个有效的 KMZ（zip）文件');
    var count = u16(bytes, eocd + 10);
    var pos = u32(bytes, eocd + 16);
    var entries = [];
    var i;
    for (i = 0; i < count; i++) {
      if (u32(bytes, pos) !== ZIP_CENTRAL) break;
      var method = u16(bytes, pos + 10);
      var compSize = u32(bytes, pos + 20);
      var nameLen = u16(bytes, pos + 28);
      var extraLen = u16(bytes, pos + 30);
      var commentLen = u16(bytes, pos + 32);
      var localOffset = u32(bytes, pos + 42);
      entries.push({
        name: decodeUtf8(bytes.subarray(pos + 46, pos + 46 + nameLen)),
        method: method,
        compSize: compSize,
        localOffset: localOffset
      });
      pos += 46 + nameLen + extraLen + commentLen;
    }
    /* 数据在本地头后面。本地头里的文件名/extra 长度可能与中央目录写的不一样，
       所以要重新读一遍本地头再定位数据起点，不能直接拿中央目录的偏移。 */
    var out = [];
    for (i = 0; i < entries.length; i++) {
      var entry = entries[i];
      if (u32(bytes, entry.localOffset) !== ZIP_LOCAL) {
        throw new Error('KMZ 里的条目损坏: ' + entry.name);
      }
      var start = entry.localOffset + 30 + u16(bytes, entry.localOffset + 26) +
                  u16(bytes, entry.localOffset + 28);
      var raw = bytes.subarray(start, start + entry.compSize);
      if (entry.method === 0) {
        out.push({ name: entry.name, bytes: raw });
      } else if (entry.method === 8) {
        out.push({ name: entry.name, bytes: await inflateRaw(raw) });
      } else {
        throw new Error('不支持的压缩方式: ' + entry.method);
      }
    }
    return out;
  }

  /* KMZ 里取第一个 .kml。KMZ 里的图片用不上（点标记统一自绘），所以只取 kml。 */
  async function readKmz(buffer) {
    var entries = await readZip(buffer);
    for (var i = 0; i < entries.length; i++) {
      var name = String(entries[i].name).toLowerCase();
      if (name.length > 4 && name.slice(-4) === '.kml') {
        return { name: entries[i].name, text: decodeUtf8(entries[i].bytes) };
      }
    }
    throw new Error('KMZ 里没有找到 .kml');
  }

  /* ---------------- 图层 ----------------

     导入的要素一律先折成 WGS-84 存着（内部只有一种基准），
     画到地图上的时候再按当前底图基准换算一遍。
     底图基准变了（Leaflet 换底图）就 redraw 一次。 */

  var GEO_DEFAULT_COLOR = '#ff5533';
  var GEO_DEFAULT_WIDTH = 3;
  var GEO_DEFAULT_FILL = '#ff553355';

  function normalizeGeoStyle(style) {
    var s = style || {};
    var width = Number(s.width);
    return {
      color: s.color || GEO_DEFAULT_COLOR,
      width: isFinite(width) && width > 0 ? width : GEO_DEFAULT_WIDTH,
      fill: s.fill || GEO_DEFAULT_FILL
    };
  }

  function escHtml(value) {
    return String(value === undefined || value === null ? '' : value)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  /* 导入要素的统一「彩色图钉 + 名称标签」内容：四个地图模板共用，
     名字只经 escHtml 进 innerHTML，外部 KML 不能注入脚本。 */
  function geoPinHtml(style, label) {
    var color = style && validColor(style.color) ? style.color : GEO_DEFAULT_COLOR;
    var text = label ? '<span class="pm-geo-label">' + escHtml(label) + '</span>' : '';
    return '<div class="pm-geo-pin-wrap">' +
      '<span class="pm-geo-pin" style="background:' + color + '"></span>' + text + '</div>';
  }

  function createLayer(adapter, options) {
    var opts = options || {};
    var convert = opts.convert;
    if (typeof convert !== 'function') {
      throw new Error('createLayer 需要 convert 函数');
    }
    var system = opts.system || 'wgs84';
    var items = [];
    var nextId = 1;
    /* 名称标签默认**不画**：导入的 KML 里 <name> 常常就是照片/视频的文件名
       （PhotonMap 自己导出的 KML 就是这样），几百个点全铺名字会把地图糊成一片。
       需要时用图层 API 或地图工具列的「名称」按钮打开。 */
    var showLabels = opts.showLabels === true;

    function mapCoords(coords, target, source) {
      var out = [];
      for (var i = 0; i < coords.length; i++) {
        var p = convert(coords[i][0], coords[i][1], target, source);
        out.push([p.lat, p.lon]);
      }
      return out;
    }

    function draw(item) {
      var coords = mapCoords(item.wgsCoords, system);
      var style = normalizeGeoStyle(item.feature.style);
      if (item.feature.type === 'point') {
        var label = showLabels ? (item.feature.name || '') : '';
        item.handle = adapter.createGeoPoint(
          coords[0][0], coords[0][1], style,
          function () {
            if (typeof opts.onSelect === 'function') opts.onSelect(item.feature);
          },
          label
        );
      } else if (item.feature.type === 'polygon') {
        item.handle = adapter.createGeoArea(coords, style);
      } else {
        item.handle = adapter.createGeoLine(coords, style);
      }
      item.visible = true;
    }

    function applyVisible(item, visible) {
      if (item.visible === visible) return;
      item.visible = visible;
      if (typeof adapter.setGeoItemVisible === 'function' && item.handle) {
        adapter.setGeoItemVisible(item.handle, visible);
      } else if (visible) {
        draw(item);
      } else if (item.handle) {
        adapter.removeGeo(item.handle);
        item.handle = null;
      }
    }

    function boxOf(list) {
      if (!list.length) return null;
      var box = {
        minLat: Infinity, minLon: Infinity,
        maxLat: -Infinity, maxLon: -Infinity
      };
      for (var i = 0; i < list.length; i++) {
        var coords = list[i].wgsCoords;
        for (var j = 0; j < coords.length; j++) {
          var lat = coords[j][0];
          var lon = coords[j][1];
          if (lat < box.minLat) box.minLat = lat;
          if (lat > box.maxLat) box.maxLat = lat;
          if (lon < box.minLon) box.minLon = lon;
          if (lon > box.maxLon) box.maxLon = lon;
        }
      }
      return box;
    }

    function fitBox(box) {
      if (!box) return;
      /* box 是 WGS-84；高德/百度底图要折到当前坐标系再交给 fitBounds */
      var sw = convert(box.minLat, box.minLon, system, 'wgs84');
      var ne = convert(box.maxLat, box.maxLon, system, 'wgs84');
      adapter.fitBounds(
        Math.min(sw.lat, ne.lat), Math.min(sw.lon, ne.lon),
        Math.max(sw.lat, ne.lat), Math.max(sw.lon, ne.lon)
      );
    }

    var layer = {
      /* 加要素：features 里每项的 sourceSystem 说明它自己的坐标是什么基准。
         owner 用来把要素归到导入文件，后续按文件/文件夹显隐与定位。
         返回真正加进去的条数（坐标为空或非法的会跳过）。 */
      addFeatures: function (features, owner) {
        var added = 0;
        var list = features || [];
        for (var i = 0; i < list.length; i++) {
          var feature = list[i];
          if (!feature || !feature.coords || !feature.coords.length) continue;
          var item = {
            id: (owner || 'geo') + '#' + (nextId++),
            owner: owner || '',
            feature: feature,
            wgsCoords: mapCoords(feature.coords, 'wgs84', feature.sourceSystem || 'wgs84')
          };
          draw(item);
          items.push(item);
          added++;
        }
        return added;
      },
      /* 清空：把画出来的都收掉 */
      clear: function () {
        for (var i = 0; i < items.length; i++) {
          if (items[i].handle) adapter.removeGeo(items[i].handle);
        }
        items = [];
      },
      /* 换底图基准：先收掉旧的，再按新基准重画（保持单项显隐状态） */
      redraw: function (newSystem) {
        var old = items;
        items = [];
        system = newSystem || system;
        for (var i = 0; i < old.length; i++) {
          var wasVisible = old[i].visible;
          if (old[i].handle) adapter.removeGeo(old[i].handle);
          draw(old[i]);
          items.push(old[i]);
          applyVisible(old[i], wasVisible);
        }
      },
      /* 视野移到所有要素的范围 */
      fit: function () {
        fitBox(layer.bounds());
      },
      /* 按要素 id 或文件/KML 文件夹定位视野 */
      fitIds: function (ids) {
        var wanted = {};
        for (var i = 0; i < (ids || []).length; i++) wanted[ids[i]] = true;
        var picked = [];
        for (var j = 0; j < items.length; j++) {
          if (wanted[items[j].id]) picked.push(items[j]);
        }
        fitBox(boxOf(picked));
      },
      fitOwner: function (owner, folder) {
        var picked = [];
        for (var i = 0; i < items.length; i++) {
          var item = items[i];
          if (owner && item.owner !== owner) continue;
          if (folder !== undefined && folder !== null && folder !== '' &&
              item.feature.folder !== folder &&
              String(item.feature.folder || '').indexOf(folder + '/') !== 0) continue;
          picked.push(item);
        }
        fitBox(boxOf(picked));
      },
      /* 单项显隐：参考地图里「隐藏地图项」的最小粒度 */
      setItemVisible: function (id, visible) {
        for (var i = 0; i < items.length; i++) {
          if (items[i].id === id) { applyVisible(items[i], !!visible); return true; }
        }
        return false;
      },
      /* 按导入文件 + KML 内部文件夹显隐（含嵌套子文件夹） */
      setFolderVisible: function (owner, folder, visible) {
        var count = 0;
        for (var i = 0; i < items.length; i++) {
          var item = items[i];
          if (owner && item.owner !== owner) continue;
          var f = String(item.feature.folder || '');
          if (folder && f !== folder && f.indexOf(folder + '/') !== 0) continue;
          applyVisible(item, !!visible);
          count++;
        }
        return count;
      },
      /* 名称标签总开关：开 → 每个点旁边画出名字；关 → 只留图钉。
         切换要重画（标签是画在图标里的，不是另开一层 DOM），
         重画时逐项的显隐状态照旧保留。 */
      setLabelsVisible: function (visible) {
        var next = !!visible;
        if (next === showLabels) return items.length;
        showLabels = next;
        for (var i = 0; i < items.length; i++) {
          var item = items[i];
          var wasVisible = item.visible !== false;
          if (item.handle) adapter.removeGeo(item.handle);
          item.handle = null;
          draw(item);
          applyVisible(item, wasVisible);
        }
        return items.length;
      },
      /* 当前是不是在画名称标签 */
      labelsVisible: function () {
        return showLabels;
      },
      items: function () {
        return items.slice();
      },
      /* 整层显隐 */
      setVisible: function (visible) {
        if (typeof adapter.setGeoVisible === 'function') {
          adapter.setGeoVisible(visible);
        }
      },
      count: function () {
        return items.length;
      },
      /* 要素范围（WGS-84）：没有要素时返回 null */
      bounds: function () {
        return boxOf(items);
      }
    };
    return layer;
  }

  /* ---------------- 视野导出 ----------------

     把当前地图视野里的照片/视频导成 KML / GeoJSON。纯文本生成，不打包缩略图
     和媒体（用户选的是「仅点位元数据」）；坐标一律 WGS-84，与文档里其它
     导出器一致。纯函数不碰 document，node 里可以直接单测。 */

  function xmlEscape(value) {
    return String(value === null || value === undefined ? '' : value)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&apos;');
  }

  /* 优先取 WGS-84 字段，缺了再退回行里的当前基准（只用于 wgs84 引擎） */
  function wgsPair(row) {
    var lat = Number(row.wgs_lat);
    var lon = Number(row.wgs_lon);
    if (!isFinite(lat) || !isFinite(lon)) {
      lat = Number(row.lat);
      lon = Number(row.lon);
    }
    return { lat: lat, lon: lon };
  }

  function round6(value) {
    return Math.round(value * 1000000) / 1000000;
  }

  /* 从适配器的容器像素角点取视野范围；返回的基准与 rows 里的 lat/lon 一致
     （Leaflet 系是 WGS-84，高德 GCJ-02，百度 BD-09），所以筛选不用换算。 */
  function viewportBounds(adapter) {
    var el = adapter && adapter.container;
    if (!el || typeof adapter.fromPixel !== 'function') return null;
    var width = el.clientWidth || (el.getBoundingClientRect && el.getBoundingClientRect().width);
    var height = el.clientHeight || (el.getBoundingClientRect && el.getBoundingClientRect().height);
    if (!width || !height) return null;
    var a = adapter.fromPixel(0, 0);
    var b = adapter.fromPixel(width, height);
    if (!a || !b || !isFinite(a.lat) || !isFinite(a.lon) ||
        !isFinite(b.lat) || !isFinite(b.lon)) return null;
    return {
      minLat: Math.min(a.lat, b.lat),
      maxLat: Math.max(a.lat, b.lat),
      minLon: Math.min(a.lon, b.lon),
      maxLon: Math.max(a.lon, b.lon)
    };
  }

  /* 待确认的照片不导出：它们在地图上是候选位置的「?」标记，
     写进地理文件会被当成真实坐标用。只筛已定位的 rows。 */
  function selectInViewport(rows, bounds) {
    if (!bounds || !Array.isArray(rows)) return [];
    return rows.filter(function (row) {
      if (!row || !isFinite(Number(row.lat)) || !isFinite(Number(row.lon))) return false;
      var lat = Number(row.lat);
      var lon = Number(row.lon);
      if (lat < bounds.minLat || lat > bounds.maxLat) return false;
      /* 视野跨 180° 经线时 minLon > maxLon，要按两段区间判断 */
      var lonOk = bounds.minLon <= bounds.maxLon
        ? (lon >= bounds.minLon && lon <= bounds.maxLon)
        : (lon >= bounds.minLon || lon <= bounds.maxLon);
      return lonOk;
    });
  }

  function kindLabel(row) {
    if (row.kind === 'video') return '视频';
    return row.livp ? 'Live Photo' : '照片';
  }

  /* 视野元数据：写进导出文件，导入后据此在侧栏显示地点并恢复缩放。
     KML 放 <ExtendedData><Data name="photonmap">，GeoJSON 放顶层 photonmap 成员。 */
  function viewData(view) {
    var v = view || {};
    return {
      place: String(v.place || ''),
      lat: Number(v.lat),
      lon: Number(v.lon),
      zoom: Number(v.zoom),
      system: String(v.system || 'wgs84')
    };
  }

  /* ---------------- zoom → KML <LookAt> 的 range ----------------
     KML 的标准视角元素是 <LookAt>（<Camera> 是它的兄弟，只能二选一）。
     写 Document 级 <LookAt>，Google Earth 打开文件时会从当前视角飞过去，
     直接落到导出时的位置与缩放 —— 不需要 gx:Tour。

     <LookAt> 里没有「缩放级别」这种概念，只有 <range>：视点到目标点的直线距离（米）。
     tilt=0（垂直向下看）时，range 就等于视点高度，所以换算的目标是
     「让 Google Earth 里看到的地面范围 = 导出时网页地图里看到的地面范围」。

     推导：
       1. 墨卡托下每像素代表的地面长度 mpp = 156543.03392 · cos(lat) / 2^zoom
          （256 px 瓦片、地球赤道周长 40075016.686 m）
       2. 视口在地面上覆盖的宽度 W = mpp · viewportWidthPx
       3. 视点距离 range = (W / 2) / tan(hfov / 2)
          hfov 取 Google Earth 默认水平视场角 60°（1/tan(30°) ≈ 1.7320508）。
          tilt=0 时可视地面宽度 = 2 · range · tan(hfov/2)，与上式互为逆运算。

     依赖视口像素宽：同一 zoom 下视口越宽，range 越大。这是有意的 ——
     「可见范围一致」比「zoom 数字一致」更贴近用户看到的东西。 */
  var EARTH_CIRCUMFERENCE = 40075016.686;   /* 赤道周长（米） */
  var TILE_SIZE = 256;                      /* 瓦片边长（像素） */
  var GE_HFOV_DEG = 60;                     /* Google Earth 默认水平视场角 */
  var GE_TAN_HALF_FOV = Math.tan(GE_HFOV_DEG * Math.PI / 360);

  /* 由 zoom 与视口像素宽换算成 KML <range>（米）。参数不合法时返回 null。 */
  function zoomToRange(zoom, lat, viewportWidthPx) {
    /* null/undefined 不能当成 0：Number(null) 是 0，
       那样「没有缩放级别」会变成「全球视角」，写出离谱的视距。 */
    if (zoom === null || zoom === undefined) return null;
    if (viewportWidthPx === null || viewportWidthPx === undefined) return null;
    var z = Number(zoom);
    var w = Number(viewportWidthPx);
    if (!isFinite(z) || z < 0) return null;
    if (!isFinite(w) || w <= 0) return null;
    /* 纬度在 ±85.06° 之外是墨卡托的无效区，cos 会跑到 0 或反号 */
    var clampedLat = Math.max(-85, Math.min(85, Number(lat) || 0));
    var mpp = EARTH_CIRCUMFERENCE * Math.cos(clampedLat * Math.PI / 180) /
      (TILE_SIZE * Math.pow(2, z));
    var groundWidth = mpp * w;
    var range = (groundWidth / 2) / GE_TAN_HALF_FOV;
    return isFinite(range) && range > 0 ? range : null;
  }

  /* KML 的 <LookAt> 片段：标准视角元素，Google Earth 靠它定位初始视角。
     longitude/latitude 是被看的目标点（WGS-84），range 是视距（米），
     tilt=0 表示垂直向下俯视，heading=0 表示正北朝上。
     altitudeMode 用 clampToGround：目标点贴在地面上（导出的是地面点位）。 */
  function lookAtXml(view) {
    var v = view || {};
    var lat = Number(v.lat);
    var lon = Number(v.lon);
    if (!isFinite(lat) || !isFinite(lon)) return '';
    /* range 缺失/null 都不能当成 0：视距 0 会让 Google Earth 贴到地面 */
    if (v.range === null || v.range === undefined) return '';
    var range = Number(v.range);
    if (!isFinite(range) || range <= 0) return '';
    return [
      '    <LookAt>',
      '      <longitude>' + lon.toFixed(6) + '</longitude>',
      '      <latitude>' + lat.toFixed(6) + '</latitude>',
      '      <altitude>0</altitude>',
      '      <range>' + Number(range).toFixed(2) + '</range>',
      '      <tilt>0</tilt>',
      '      <heading>0</heading>',
      '      <altitudeMode>clampToGround</altitudeMode>',
      '    </LookAt>'
    ].join('\n');
  }

  /* 把地名变成可作文件名的短串；非法字符去掉，限长，空了用兜底名 */
  function safeFileName(place, extension) {
    var base = String(place || '').trim()
      .replace(/[\\/:*?"<>|\x00-\x1f]/g, '')
      .replace(/\s+/g, ' ')
      .slice(0, 60)
      .replace(/[. ]+$/, '');
    return (base || 'photos-viewport') + (extension || '');
  }

  /* ---------------- 导出文件名：按分层地址拼 ----------------
     规则：省（州）_市_区_地名，各段用下划线连；**缺级直接跳过，不补占位符**。
     国内例：浙江省_杭州市_西湖区_三潭印月.kml；
     国外同构逐级拼（州/省_市_区_街道名）：California_San_Francisco_Mission_Market_Street.kml。
     层级来自服务端 /api/geocode/reverse 的 hierarchy（多源合并），前端只负责拼。

     段序固定：country 不进文件名（只作国内国外判别的依据），
     省/州 → 市 → 区 → 街道 → 地名。同一层里若多级同值（如区与街道同名）只留一段。 */

  var NAME_LEVELS = ['state', 'city', 'district', 'street', 'name'];

  function levelText(value) {
    if (value === undefined || value === null) return '';
    return String(value).trim();
  }

  /* 拼出文件名的基名（不含扩展名）。层级缺失就少一段，绝不补「未知」之类占位。

     段内的空格也换成下划线：整串只以下划线分隔，
     「San Francisco」写成 San_Francisco 才看得出是一段而不是两段。 */
  function placeFileBase(levels) {
    var parts = [];
    var seen = {};
    var src = levels || {};
    for (var i = 0; i < NAME_LEVELS.length; i++) {
      var key = NAME_LEVELS[i];
      var text = levelText(src[key]);
      if (!text) continue;
      /* 同一段值重复出现（如直辖市 city 与 state 同名）只保留第一段 */
      if (seen[text]) continue;
      seen[text] = true;
      parts.push(text.replace(/\s+/g, '_'));
    }
    return parts.join('_');
  }

  /* 完整文件名（含扩展名）。hierarchy 可以是服务端返回的对象，
     也可以是旧接口那种只有一段短地名的字符串（兼容既有调用方）。 */
  function placeFileName(levels, extension) {
    var base = '';
    if (levels && typeof levels === 'object') {
      base = placeFileBase(levels);
    } else {
      base = levelText(levels);
    }
    if (!base) return 'photos-viewport' + (extension || '');
    return safeFileName(base, extension);
  }

  /* 单个地理点的 KML：只有一个 Placemark，带坐标与地名。
     与 buildViewportKml 同构（同样的 ExtendedData 视野元数据），
     这样导入后侧栏能照常显示地点。 */
  function buildPointKml(point, options) {
    var opts = options || {};
    var p = point || {};
    var lat = Number(p.lat);
    var lon = Number(p.lon);
    var lines = [
      '<?xml version="1.0" encoding="UTF-8"?>',
      '<kml xmlns="http://www.opengis.net/kml/2.2">',
      '  <Document>',
      '    <name>' + xmlEscape(String(opts.name || 'PhotonMap 导出点')) + '</name>'
    ];
    if (opts.view) {
      /* 标准视角元素：Google Earth 打开文件时直接落到这个位置与缩放。
         放在 <name> 之后、ExtendedData 之前，Document 级视角必须是 Feature 的子元素。 */
      var lookAt = lookAtXml(opts.view);
      if (lookAt) lines.push(lookAt);
      /* ExtendedData 要用 <Data name><value>…</value></Data>，
         读回时 childText(root, 'value') 靠的就是 value 这层 */
      lines.push('    <ExtendedData>',
        '      <Data name="photonmap"><value>' +
          xmlEscape(JSON.stringify(viewData(opts.view))) + '</value></Data>',
        '    </ExtendedData>');
    }
    lines.push('    <Placemark>');
    lines.push('      <name>' + xmlEscape(String(p.name || opts.name || '')) + '</name>');
    var desc = [];
    if (p.name) desc.push('地名：' + p.name);
    if (p.detail) desc.push('地址：' + p.detail);
    desc.push('坐标：' + lat.toFixed(6) + ', ' + lon.toFixed(6) + ' (WGS-84)');
    lines.push('      <description>' + xmlEscape(desc.join('\n')) + '</description>');
    lines.push('      <Point><coordinates>' + lon.toFixed(6) + ',' + lat.toFixed(6) +
      ',0</coordinates></Point>');
    lines.push('    </Placemark>');
    lines.push('  </Document>', '</kml>', '');
    return lines.join('\n');
  }

  /* 单个地理点的 GeoJSON：一个 Feature。 */
  function buildPointGeoJson(point, options) {
    var opts = options || {};
    var p = point || {};
    var lat = Number(p.lat);
    var lon = Number(p.lon);
    var doc = {
      type: 'FeatureCollection',
      name: String(opts.name || 'PhotonMap 导出点'),
      features: [{
        type: 'Feature',
        geometry: { type: 'Point', coordinates: [round6(lon), round6(lat)] },
        properties: {
          name: String(p.name || ''),
          detail: String(p.detail || ''),
          wgs84: [round6(lon), round6(lat)]
        }
      }]
    };
    if (opts.view) doc.photonmap = viewData(opts.view);
    return JSON.stringify(doc, null, 2);
  }

  /* 拍摄轨迹：gx:Track（带时间）+ 普通 LineString（兜底）。
     与 Python 端的 KmlExporter 保持一致 —— 两条线都出，
     不认 gx 扩展的软件还能看到普通那条。
     只有既��坐标又有拍摄时间的照片能进 Track（KML 的 Track 强制要求时间）。 */
  function kmlRouteLines(rows) {
    var timed = [];
    var all = [];
    rows.forEach(function (row) {
      var pair = wgsPair(row);
      if (!isFinite(pair.lat) || !isFinite(pair.lon)) return;
      var item = { row: row, lat: pair.lat, lon: pair.lon, taken: row.taken_at };
      all.push(item);
      if (row.taken_at) timed.push(item);
    });
    if (all.length < 2) return [];

    /* 按拍摄时间排；没时间的排在最后（保持原有相对顺序） */
    timed.sort(function (a, b) {
      var ta = String(a.taken);
      var tb = String(b.taken);
      return ta < tb ? -1 : (ta > tb ? 1 : 0);
    });

    var out = [];
    if (timed.length >= 2) {
      out.push('    <Placemark>');
      out.push('      <name>拍摄轨迹（带时间）</name>');
      out.push('      <description>按拍摄时间连接的轨迹，共 ' + timed.length +
        ' 个点。在 Google Earth 里拖时间轴可以看这一趟是怎么走的。</description>');
      out.push('      <gx:Track>');
      out.push('        <altitudeMode>clampToGround</altitudeMode>');
      timed.forEach(function (it) {
        out.push('        <when>' + xmlEscape(String(it.taken)) + '</when>');
      });
      timed.forEach(function (it) {
        var alt = isFinite(Number(it.row.altitude)) ? Number(it.row.altitude) : 0;
        out.push('        <gx:coord>' + it.lon.toFixed(6) + ',' + it.lat.toFixed(6) + ',' +
          alt.toFixed(1) + '</gx:coord>');
      });
      out.push('      </gx:Track>');
      out.push('    </Placemark>');
    }

    /* 普通线：所有点都进 */
    out.push('    <Placemark>');
    out.push('      <name>拍摄轨迹</name>');
    out.push('      <LineString>');
    out.push('        <tessellate>1</tessellate>');
    out.push('        <coordinates>' + all.map(function (it) {
      return it.lon.toFixed(6) + ',' + it.lat.toFixed(6) + ',0';
    }).join(' ') + '</coordinates>');
    out.push('      </LineString>');
    out.push('    </Placemark>');
    return out;
  }

  function buildViewportKml(rows, options) {
    var opts = options || {};
    var groups = {};
    rows.forEach(function (row) {
      var key = row.taken_at ? String(row.taken_at).slice(0, 10) : '未知日期';
      (groups[key] = groups[key] || []).push(row);
    });
    var lines = [
      '<?xml version="1.0" encoding="UTF-8"?>',
      '<kml xmlns="http://www.opengis.net/kml/2.2" xmlns:gx="http://www.google.com/kml/ext/2.2">',
      '  <Document>',
      '    <name>' + xmlEscape(opts.name || 'PhotonMap 当前视野') + '</name>'
    ];
    if (opts.view) {
      /* 标准视角元素：Google Earth 打开文件时直接落到这个位置与缩放 */
      var lookAt = lookAtXml(opts.view);
      if (lookAt) lines.push(lookAt);
      lines.push(
        '    <ExtendedData>',
        '      <Data name="photonmap">',
        '        <value>' + xmlEscape(JSON.stringify(viewData(opts.view))) + '</value>',
        '      </Data>',
        '    </ExtendedData>'
      );
    }
    Object.keys(groups).sort().forEach(function (key) {
      lines.push('    <Folder>', '      <name>' + xmlEscape(key) + '</name>');
      groups[key].forEach(function (row) {
        var pair = wgsPair(row);
        if (!isFinite(pair.lat) || !isFinite(pair.lon)) return;
        var desc = [];
        if (row.taken_at) desc.push('拍摄时间：' + row.taken_at);
        desc.push('类型：' + kindLabel(row));
        if (isFinite(Number(row.altitude))) desc.push('海拔：' + row.altitude + ' m');
        desc.push('坐标：' + pair.lat.toFixed(6) + ', ' + pair.lon.toFixed(6) + ' (WGS-84)');
        lines.push(
          '      <Placemark>',
          '        <name>' + xmlEscape(row.title || row.name || '') + '</name>',
          '        <description>' + xmlEscape(desc.join('\n')) + '</description>',
          '        <Point><coordinates>' + pair.lon.toFixed(6) + ',' +
            pair.lat.toFixed(6) + ',0</coordinates></Point>',
          '      </Placemark>'
        );
      });
      lines.push('    </Folder>');
    });
    /* 拍摄轨迹：放在点位之后 */
    var route = kmlRouteLines(rows);
    for (var ri = 0; ri < route.length; ri++) lines.push(route[ri]);
    lines.push('  </Document>', '</kml>', '');
    return lines.join('\n');
  }

  function buildViewportGeoJson(rows, options) {
    var opts = options || {};
    var features = [];
    rows.forEach(function (row) {
      var pair = wgsPair(row);
      if (!isFinite(pair.lat) || !isFinite(pair.lon)) return;
      features.push({
        type: 'Feature',
        geometry: { type: 'Point', coordinates: [round6(pair.lon), round6(pair.lat)] },
        properties: {
          name: row.name || '',
          title: row.title || '',
          taken_at: row.taken_at || '',
          kind: row.kind === 'video' ? 'video' : 'photo',
          livp: !!row.livp,
          altitude: isFinite(Number(row.altitude)) ? Number(row.altitude) : null,
          /* 与 exporters/geojson.py 一致：wgs84 是 [lon, lat] */
          wgs84: [round6(pair.lon), round6(pair.lat)]
        }
      });
    });
    var doc = {
      type: 'FeatureCollection',
      name: opts.name || 'PhotonMap 当前视野',
      features: features
    };
    if (opts.view) doc.photonmap = viewData(opts.view);
    return JSON.stringify(doc, null, 2);
  }

  /* 读取导出文件里的视野元数据。KML 走 ExtendedData，GeoJSON 走顶层 photonmap。 */
  function readViewMeta(text, filename) {
    try {
      var name = String(filename || '').toLowerCase();
      if (name.slice(-4) === '.kml' || name.slice(-4) === '.kmz') {
        var root = parseXml(String(text));
        var datas = findAll(root, 'data');
        for (var i = 0; i < datas.length; i++) {
          if (datas[i].attrs && datas[i].attrs.name === 'photonmap') {
            var value = childText(datas[i], 'value');
            var obj = JSON.parse(value);
            return normalizeViewMeta(obj);
          }
        }
        return null;
      }
      if (name.slice(-8) === '.geojson' || name.slice(-5) === '.json') {
        var doc = JSON.parse(String(text));
        return doc && doc.photonmap ? normalizeViewMeta(doc.photonmap) : null;
      }
    } catch (e) {}
    return null;
  }

  function normalizeViewMeta(obj) {
    if (!obj || typeof obj !== 'object') return null;
    var lat = Number(obj.lat);
    var lon = Number(obj.lon);
    var zoom = Number(obj.zoom);
    if (!isFinite(lat) || !isFinite(lon)) return null;
    return {
      place: String(obj.place || ''),
      lat: lat,
      lon: lon,
      zoom: isFinite(zoom) ? zoom : null,
      system: String(obj.system || 'wgs84')
    };
  }

  /* 当前基准映射到反查接口偏好的引擎：百度系 BD-09、高德系 GCJ-02、其余走 OSM */
  function systemEngine(system) {
    if (system === 'bd09') return 'baidu';
    if (system === 'gcj02') return 'amap';
    return 'leaflet';
  }

  /* 反查地名：只取短标签，失败一律当空串，不阻断导出 */
  function reversePlace(lat, lon, engine, fetcher) {
    return reversePlaceFull(lat, lon, engine, fetcher).then(function (info) {
      return info.label || '';
    });
  }

  /* 反查地名（完整）：返回 {label, detail, hierarchy, source}。
     hierarchy 是分层地址（省/市/区/街道/地名），供导出文件名拼段；
     失败一律返回空对象，不阻断导出。 */
  function reversePlaceFull(lat, lon, engine, fetcher) {
    var doFetch = fetcher || (typeof fetch === 'function' ? fetch : null);
    if (!doFetch) return Promise.resolve({ label: '', detail: '', hierarchy: {}, source: '' });
    var url = '/api/geocode/reverse?lat=' + encodeURIComponent(lat) +
      '&lon=' + encodeURIComponent(lon) + '&engine=' + encodeURIComponent(engine || 'leaflet');
    return Promise.resolve(doFetch(url, { cache: 'no-store' }))
      .then(function (res) { return res && res.ok ? res.json() : null; })
      .then(function (data) {
        if (!data || !data.ok) return { label: '', detail: '', hierarchy: {}, source: '' };
        return {
          label: String(data.label || ''),
          detail: String(data.detail || ''),
          hierarchy: (data.hierarchy && typeof data.hierarchy === 'object') ? data.hierarchy : {},
          source: String(data.source || '')
        };
      })
      .catch(function () { return { label: '', detail: '', hierarchy: {}, source: '' }; });
  }

  function containerSize(adapter) {
    var el = adapter && adapter.container;
    if (!el) return null;
    var width = el.clientWidth || (el.getBoundingClientRect && el.getBoundingClientRect().width);
    var height = el.clientHeight || (el.getBoundingClientRect && el.getBoundingClientRect().height);
    return width && height ? { width: width, height: height } : null;
  }

  /* 视口宽度（像素）：zoom → KML <range> 换算要用。
     取不到就返回 null —— 换算不出视距时不写 <LookAt>，不写错的视距。 */
  function viewportWidthPx(adapter) {
    var size = containerSize(adapter);
    return size ? size.width : null;
  }

  function downloadText(text, filename, mime) {
    var blob = new Blob([text], { type: mime });
    var url = URL.createObjectURL(blob);
    var link = document.createElement('a');
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    /* 立刻 revoke 会让部分浏览器来不及开始下载 */
    setTimeout(function () { URL.revokeObjectURL(url); }, 3000);
  }

  /* ------------------------------------------------------------------
     选文件夹时的文件挑选：多选语义与相对路径规则（纯函数，可单测）

     浏览器的目录选择器是「整包收」的：选了文件夹，里面所有文件都回来，
     用户既看不见具体有哪些文件，也没法只挑几个上传。所以导入文件夹时
     要自己列一个清单出来，让用户用 Ctrl / Shift 挑。
     ------------------------------------------------------------------ */

  /* 与资源管理器一致：单击只选这一个，Ctrl 加选或减选，Shift 连选一段。 */
  function applyPickAction(state, index, mods) {
    var selected = (state && state.selected ? state.selected.slice() : []);
    var anchor = state && typeof state.anchor === 'number' ? state.anchor : index;
    mods = mods || {};
    if (mods.shift && anchor >= 0) {
      /* Shift：选锚点到当前之间的整段（锚点不动，可以连续扩选） */
      var lo = Math.min(anchor, index);
      var hi = Math.max(anchor, index);
      var range = [];
      for (var i = lo; i <= hi; i++) range.push(i);
      if (mods.ctrl) {
        /* Ctrl+Shift：把这一段加进已有选择 */
        var set = {};
        selected.forEach(function (n) { set[n] = true; });
        range.forEach(function (n) { set[n] = true; });
        selected = Object.keys(set).map(Number).sort(function (a, b) { return a - b; });
      } else {
        selected = range;
      }
      return { selected: selected, anchor: anchor };
    }
    if (mods.ctrl) {
      /* Ctrl：加选或减选这一个 */
      var pos = selected.indexOf(index);
      if (pos >= 0) selected.splice(pos, 1);
      else selected.push(index);
      selected.sort(function (a, b) { return a - b; });
      return { selected: selected, anchor: index };
    }
    /* 普通单击：只留这一个 */
    return { selected: [index], anchor: index };
  }

  /* 相对路径的第一段就是用户选中的那个文件夹 */
  function rootOf(rel) {
    var text = String(rel || '');
    var cut = text.indexOf('/');
    return cut > 0 ? text.slice(0, cut) : '';
  }

  /* 去掉第一段（顶层文件夹）后的路径 */
  function stripRoot(rel) {
    var text = String(rel || '');
    var cut = text.indexOf('/');
    return cut >= 0 ? text.slice(cut + 1) : text;
  }

  function baseName(rel) {
    var text = String(rel || '');
    var cut = text.lastIndexOf('/');
    return cut >= 0 ? text.slice(cut + 1) : text;
  }

  /* 导入时每个文件该用什么相对路径：
     - 某个顶层文件夹下的文件**全被选中** → 保留完整相对路径（带文件夹）；
     - 只选中了一部分 → 不带文件夹（平铺）。
     平铺时若两个文件同名，保留子目录路径，否则服务端会按同一路径互相覆盖。 */
  function planImportRels(rels, selectedIndexes) {
    var list = (rels || []).map(function (rel) { return String(rel || ''); });
    var picked = {};
    (selectedIndexes || []).forEach(function (i) { picked[i] = true; });
    var total = {};
    var chosen = {};
    list.forEach(function (rel, i) {
      var root = rootOf(rel);
      total[root] = (total[root] || 0) + 1;
      if (picked[i]) chosen[root] = (chosen[root] || 0) + 1;
    });
    var used = {};
    var out = [];
    for (var i = 0; i < list.length; i++) {
      var rel = list[i];
      var root = rootOf(rel);
      if (!picked[i]) {
        out.push({ rel: rel, selected: false, keepFolder: false });
        continue;
      }
      var keep = chosen[root] === total[root];
      var finalRel = rel;
      if (!keep) {
        /* 平铺：先用文件名；撞名就退回子目录路径；再撞就保留完整路径 */
        var candidates = [baseName(rel), stripRoot(rel), rel];
        finalRel = candidates[candidates.length - 1];
        for (var c = 0; c < candidates.length; c++) {
          if (!used[candidates[c]]) { finalRel = candidates[c]; break; }
        }
      }
      used[finalRel] = true;
      out.push({ rel: finalRel, selected: true, keepFolder: keep });
    }
    return out;
  }

  /* ---------------- 导入工具 ----------------

     工具条、文件选择框、源基准下拉、信息条都在这里建，
     地图模板只要调一次 mount()，四个模板就不用各写一遍跑偏。 */

  function mount(container, adapter, options) {
    var opts = options || {};

    function report(text) {
      if (typeof opts.onStatus === 'function') {
        opts.onStatus(text);
        return;
      }
      /* photo_map.js 的 toast 是全局的；node 里没有 window，就安静地跳过 */
      var pm = (typeof window !== 'undefined') ? window.PhotoMap : null;
      if (pm && typeof pm.toast === 'function') pm.toast(text);
    }

    /* 导出落盘：给了 opts.onSaveExport（serve 模式壳页面桥接）就交给壳页面处理，
       壳页面决定走「另存为 / 浏览器下载」时会回发 photonmap:export-download 消息触发本地下载。
       静态 HTML 与无桥接环境（如 node 测试）保持原来的 <a download> 行为。

       meta.pickFolder 为真表示「这次导出要先问保存文件夹」——
       右键导出（导出此点 / 此簇 / 此照片）用这个标记，桌面模式会先弹文件夹选择面板。
       视野导出按钮不设这个标记，行为与原来一致。 */
    function deliverViewportExport(text, filename, mime, meta) {
      if (typeof opts.onSaveExport === 'function') {
        opts.onSaveExport({
          filename: filename,
          content: text,
          mime: mime,
          count: meta.count,
          format: meta.format,
          place: meta.place || '',
          reportText: meta.reportText,
          pickFolder: meta.pickFolder === true
        });
        return;
      }
      downloadText(text, filename, mime);
      report(meta.reportText);
    }

    /* ---------------- 右键「导出此点」 ----------------
       右键地图某一点 → 反查该点的地名 → 按分层地址（省_市_区_地名）命名，
       导出一个只含该坐标的 KML / GeoJSON。

       与视野导出共用 deliverViewportExport，所以保存位置两条通路都一样：
       桌面走导出目录 / 另存为弹窗，浏览器走浏览器下载。 */
    function exportPoint(lat, lon, format) {
      var system = opts.system || 'wgs84';
      var wgs = opts.convert ? opts.convert(lat, lon, 'wgs84', system)
        : { lat: lat, lon: lon };
      var isGeoJson = format === 'geojson' || format === 'json';

      function emit(info) {
        var levels = (info && info.hierarchy) ? info.hierarchy : {};
        var place = (info && info.label) ? info.label : '';
        /* 文件名：分层地址优先（省_市_区_地名）；反查不到就退回坐标兜底 */
        var base = placeFileBase(levels);
        if (!base) base = 'point-' + Number(wgs.lat).toFixed(5) + '_' + Number(wgs.lon).toFixed(5);
        var zoom = typeof adapter.getZoom === 'function' ? adapter.getZoom() : null;
        var view = {
          place: place || base,
          lat: Number(wgs.lat),
          lon: Number(wgs.lon),
          zoom: zoom,
          /* KML <LookAt> 的视距：由 zoom 与视口宽度换算，Google Earth 靠它定位 */
          range: zoomToRange(zoom, Number(wgs.lat), viewportWidthPx(adapter)),
          system: 'wgs84'
        };
        var point = {
          lat: Number(wgs.lat),
          lon: Number(wgs.lon),
          name: place || base,
          detail: (info && info.detail) ? info.detail : ''
        };
        var reportText = '已导出此点到 ' + (isGeoJson ? 'GeoJSON' : 'KML') +
          (place ? '（' + place + '）' : '');
        if (isGeoJson) {
          deliverViewportExport(
            buildPointGeoJson(point, { name: base, view: view }),
            safeFileName(base, '.geojson'),
            'application/geo+json;charset=utf-8',
            { count: 1, format: 'GeoJSON', place: place, reportText: reportText, pickFolder: true }
          );
        } else {
          deliverViewportExport(
            buildPointKml(point, { name: base, view: view }),
            safeFileName(base, '.kml'),
            'application/vnd.google-earth.kml+xml;charset=utf-8',
            { count: 1, format: 'KML', place: place, reportText: reportText, pickFolder: true }
          );
        }
      }

      if (opts.live) {
        /* 返回 Promise：调用方（右键菜单、测试）能等它导出完成 */
        return reversePlaceFull(wgs.lat, wgs.lon, systemEngine(system), opts.fetch)
          .then(emit)
          .catch(function () { emit(null); });
      }
      emit(null);
      return Promise.resolve();
    }

    /* ---------------- 右键「导出此簇 / 此照片」 ----------------
       簇 = 地图上挤在一起的一组照片/视频；单张也走这条通路。
       把传入的每一行点位写进一个 KML（按拍摄日期分组，附带拍摄轨迹）。
       center 是地图当前基准下的中心点（簇中心，可为 null），反查前折回 WGS-84。

       与视野导出同一套命名与落盘通路：文件名按中心点的分层地址拼
       （省_市_区_地名），保存位置同样可选。 */
    function exportPhotoRows(rows, center, format) {
      var list = (rows || []).filter(function (row) {
        if (!row) return false;
        var pair = wgsPair(row);
        return isFinite(pair.lat) && isFinite(pair.lon);
      });
      if (!list.length) return Promise.resolve(null);

      var system = opts.system || 'wgs84';
      var isGeoJson = format === 'geojson' || format === 'json';
      var zoom = typeof adapter.getZoom === 'function' ? adapter.getZoom() : null;
      var cLat = center && isFinite(Number(center.lat)) ? Number(center.lat) : NaN;
      var cLon = center && isFinite(Number(center.lon)) ? Number(center.lon) : NaN;
      if (isFinite(cLat) && isFinite(cLon)) {
        var wgsCenter = opts.convert ? opts.convert(cLat, cLon, 'wgs84', system)
          : { lat: cLat, lon: cLon };
        cLat = Number(wgsCenter.lat);
        cLon = Number(wgsCenter.lon);
      }
      if (!isFinite(cLat) || !isFinite(cLon)) {
        /* 没给中心（单张照片）或换算失败：用第一张的坐标兜底 */
        var first = wgsPair(list[0]);
        cLat = first.lat;
        cLon = first.lon;
      }

      function emit(info) {
        var levels = (info && info.hierarchy) ? info.hierarchy : {};
        var place = (info && info.label) ? info.label : '';
        var base = placeFileBase(levels);
        if (!base) {
          base = (list.length === 1
            ? 'photo-' : 'cluster-' + list.length + '-') +
            Number(cLat).toFixed(5) + '_' + Number(cLon).toFixed(5);
        }
        var view = {
          place: place || base,
          lat: cLat,
          lon: cLon,
          zoom: zoom,
          /* KML <LookAt> 的视距：由 zoom 与视口宽度换算，Google Earth 靠它定位 */
          range: zoomToRange(zoom, cLat, viewportWidthPx(adapter)),
          system: 'wgs84'
        };
        var reportText = (list.length === 1
          ? '已导出此照片到 ' : '已导出 ' + list.length + ' 个点到 ') +
          (isGeoJson ? 'GeoJSON' : 'KML') + (place ? '（' + place + '）' : '');
        if (isGeoJson) {
          deliverViewportExport(
            buildViewportGeoJson(list, { name: base, view: view }),
            safeFileName(base, '.geojson'),
            'application/geo+json;charset=utf-8',
            { count: list.length, format: 'GeoJSON', place: place, reportText: reportText, pickFolder: true }
          );
        } else {
          deliverViewportExport(
            buildViewportKml(list, { name: base, view: view }),
            safeFileName(base, '.kml'),
            'application/vnd.google-earth.kml+xml;charset=utf-8',
            { count: list.length, format: 'KML', place: place, reportText: reportText, pickFolder: true }
          );
        }
      }

      if (opts.live) {
        return reversePlaceFull(cLat, cLon, systemEngine(system), opts.fetch)
          .then(emit)
          .catch(function () { emit(null); });
      }
      emit(null);
      return Promise.resolve();
    }

    if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
      window.addEventListener('message', function (event) {
        if (event.origin !== window.location.origin) return;
        var data = event.data;
        if (!data || data.type !== 'photonmap:export-download') return;
        if (typeof data.content !== 'string' || typeof data.filename !== 'string') return;
        downloadText(data.content, data.filename, data.mime || 'application/octet-stream');
        report(data.reportText || ('已导出 ' + data.filename));
      });
    }

    var layer = createLayer(adapter, {
      convert: opts.convert,
      system: opts.system,
      /* 名称标签默认关闭（导入的 KML 里名字多半是文件名，全铺开没法看） */
      showLabels: opts.showLabels === true,
      onSelect: function (feature) { showInfo(feature); }
    });

    /* 左上角那列工具：容器已经有了就复用，四个引擎的工具都排在同一列里 */
    var tools = container.querySelector('.pm-map-tools');
    if (!tools) {
      tools = document.createElement('div');
      tools.className = 'pm-map-tools';
      container.appendChild(tools);
    }

    function makeButton(text, title, handler) {
      var button = document.createElement('button');
      button.type = 'button';
      button.className = 'pm-tool';
      button.textContent = text;
      button.title = title;
      button.addEventListener('click', handler);
      tools.appendChild(button);
      return button;
    }

    /* 源坐标基准：KML/GPX/GeoJSON 规范上是 WGS-84，
       国内不少工具导出的其实是 GCJ-02。地图上不再给基准切换的控件，
       统一按规范取 WGS-84；确实需要按 GCJ-02 读时由调用方传
       options.sourceSystem（'wgs84' / 'gcj02'）。 */
    var sourceSystem = opts.sourceSystem || 'wgs84';

    /* 导入有两个入口，对应两种「挑东西」的习惯：

       1) 「导入」—— 普通文件对话框（浏览模式）。能进到某个文件夹里、
          看得见里面的文件，按住 Ctrl / Shift 原生多选，选完直接导入。
          这就是平时在资源管理器里挑文件的做法。
       2) 「导入目录」—— 目录对话框。整个文件夹连子目录一起收进来，
          先列清单让用户用 Ctrl / Shift 挑要哪几个；全选时保留文件夹层级。

       早先只有一个入口、且带 webkitdirectory：浏览器会把对话框切成
       「只能选文件夹」模式，列表区只显示子目录 —— 用户的文件夹里只有
       KML 文件、没有子目录时就是一片空白，非要点了「确定」才看得到
       文件（2026-12-29 用户反馈：「选中某个文件夹时显示空，点击确定后
       才会看到可上传的文件供选择」）。一个输入框没法既是浏览模式、
       又带目录层级，所以拆成两个入口。 */
    var importInput = document.createElement('input');
    importInput.type = 'file';
    importInput.multiple = true;
    importInput.hidden = true;
    importInput.className = 'pm-geo-file-input';
    /* 不设 accept：带扩展名过滤时目录选择器会藏掉不匹配的文件，
       整个文件夹导入就会漏东西。过滤放到前端按后缀做。 */
    importInput.addEventListener('change', function () {
      var files = Array.from(importInput.files || []);
      /* 清空：否则连续选同一个文件不会再触发 change */
      importInput.value = '';
      if (!files.length) return;
      /* 用户已经在系统对话框里用 Ctrl / Shift 挑好了，
         这里直接导入，不再多弹一层清单面板。 */
      var rels = files.length > 1 ? plainRels(files) : null;
      if (opts.persist) {
        /* 有服务端：入库交给壳页面 —— 注册表与落盘都在那边，
           重启后仍在。地图这边只负责把选中的文件递过去。 */
        pickForParent(files, rels);
      } else {
        /* 静态导出的 HTML：没有服务端可用，只能临时画在地图上。 */
        addFiles(files, rels);
      }
    });
    container.appendChild(importInput);

    var folderInput = document.createElement('input');
    folderInput.type = 'file';
    folderInput.multiple = true;
    folderInput.hidden = true;
    folderInput.className = 'pm-geo-folder-input';
    /* 目录模式：浏览器是「整包收」的，所有文件一次性回来，
       每个文件的 webkitRelativePath 是「文件夹/子目录/文件」。
       仍然不设 accept —— 带扩展名过滤会漏掉整个文件夹里的文件。 */
    if ('webkitdirectory' in folderInput) folderInput.setAttribute('webkitdirectory', '');
    folderInput.addEventListener('change', function () {
      var files = Array.from(folderInput.files || []);
      folderInput.value = '';
      if (!files.length) return;
      /* 整夹收进来：用户看不见里面到底有什么，也没法只挑几个上传。
         所以先弹自己写的清单面板，让用户用 Ctrl / Shift 挑。 */
      openPickPanel(files);
    });
    container.appendChild(folderInput);

    /* ---------------- 导入文件夹时的文件清单面板 ----------------

       浏览器的目录选择器是「整包收」的：选了文件夹，里面所有文件一次性回来。
       用户既看不见具体有哪些文件，也没法只挑几个上传。
       所以目录模式先弹自己写的清单：逐条列出文件，用 Ctrl / Shift 挑，
       确认后按「某个文件夹下的文件全选了 → 保留层级；只选了一部分 → 平铺」
       的规则算出每个文件最终的相对路径，再走原有的入库 / 绘制通道。 */

    var pickPanel = null;
    var pickCtx = null;

    /* 后缀白名单：与服务端 geofiles.py 的 ALLOWED_SUFFIXES、壳页面的
       GEO_SUFFIX 三处保持一致。不支持的文件照样列出来（用户要看得到
       文件夹里到底有什么），但标出来且不许选 —— 否则用户选完才发现
       有几个被悄悄丢掉。 */
    function supportedGeoName(name) {
      return /\.(kml|kmz|gpx|geojson|json)$/i.test(String(name || ''));
    }

    /* 浏览模式（普通文件对话框）下的相对路径：浏览器不告诉页面目录层级，
       只能用文件名顶着。同名的文件（可能来自不同目录）要错开 ——
       服务端按路径存副本，同名会互相覆盖，后一个把前一个顶掉。
       按资源管理器的习惯加「(2)」序号。 */
    function plainRels(files) {
      var used = {};
      var out = [];
      for (var i = 0; i < files.length; i++) {
        var name = (files[i] && files[i].name) || ('文件' + (i + 1));
        var rel = name;
        if (used[rel]) {
          var dot = name.lastIndexOf('.');
          var stem = dot > 0 ? name.slice(0, dot) : name;
          var ext = dot > 0 ? name.slice(dot) : '';
          var n = 2;
          while (used[stem + ' (' + n + ')' + ext]) n++;
          rel = stem + ' (' + n + ')' + ext;
        }
        used[rel] = true;
        out.push(rel);
      }
      return out;
    }

    function buildPickPanel() {
      var wrap = document.createElement('div');
      wrap.className = 'pm-geo-pick';
      wrap.hidden = true;

      var panel = document.createElement('div');
      panel.className = 'pm-geo-pick-panel';
      wrap.appendChild(panel);

      var head = document.createElement('div');
      head.className = 'pm-geo-pick-head';
      var title = document.createElement('strong');
      title.textContent = '选择要导入的文件';
      /* 版本号标在标题旁边：用户报「还是看不到文件」时，
         一眼就能确认自己跑的是不是新代码（2026-12-29 的排查就卡在这）。 */
      if (opts.appVersion) {
        var ver = document.createElement('span');
        ver.className = 'pm-geo-pick-ver';
        ver.textContent = 'v' + opts.appVersion;
        title.appendChild(ver);
      }
      head.appendChild(title);
      var close = document.createElement('button');
      close.type = 'button';
      close.className = 'pm-geo-pick-close';
      close.textContent = '×';
      close.title = '取消';
      close.addEventListener('click', function () { hidePickPanel(); });
      head.appendChild(close);
      panel.appendChild(head);

      var hint = document.createElement('div');
      hint.className = 'pm-geo-pick-hint';
      hint.textContent = '按住 Ctrl 加选或减选，按住 Shift 连选一段。' +
        '某个文件夹下的文件全部选中时保留文件夹层级；只选一部分时不带文件夹。';
      panel.appendChild(hint);

      var list = document.createElement('div');
      list.className = 'pm-geo-pick-list';
      panel.appendChild(list);

      var foot = document.createElement('div');
      foot.className = 'pm-geo-pick-foot';
      var count = document.createElement('span');
      count.className = 'pm-geo-pick-count';
      foot.appendChild(count);

      var all = document.createElement('button');
      all.type = 'button';
      all.className = 'pm-tool pm-geo-pick-all';
      all.textContent = '全选';
      all.addEventListener('click', function () { setAllPicked(true); });
      foot.appendChild(all);

      var none = document.createElement('button');
      none.type = 'button';
      none.className = 'pm-tool pm-geo-pick-none';
      none.textContent = '全不选';
      none.addEventListener('click', function () { setAllPicked(false); });
      foot.appendChild(none);

      var cancel = document.createElement('button');
      cancel.type = 'button';
      cancel.className = 'pm-tool pm-geo-pick-cancel';
      cancel.textContent = '取消';
      cancel.addEventListener('click', function () { hidePickPanel(); });
      foot.appendChild(cancel);

      var ok = document.createElement('button');
      ok.type = 'button';
      ok.className = 'pm-tool pm-geo-pick-ok';
      ok.textContent = '导入所选';
      ok.addEventListener('click', function () { confirmPicked(); });
      foot.appendChild(ok);

      panel.appendChild(foot);
      container.appendChild(wrap);

      /* Esc 取消：面板是遮在地图上的浮层，没有它就只能用鼠标点「取消」 */
      if (document && typeof document.addEventListener === 'function') {
        document.addEventListener('keydown', function (ev) {
          if (!pickCtx) return;
          if (ev.key === 'Escape' || ev.key === 'Esc') hidePickPanel();
        });
      }

      return { wrap: wrap, list: list, count: count, ok: ok };
    }

    function hidePickPanel() {
      pickCtx = null;
      if (pickPanel) {
        pickPanel.wrap.hidden = true;
        pickPanel.list.textContent = '';
      }
    }

    /* 打开清单：逐条列出选中的文件夹里的文件，默认全选能导入的那些 ——
       与原来的「整个文件夹收进来」一致，用户不点任何东西直接确认，
       行为跟以前一模一样。 */
    function openPickPanel(files) {
      if (!pickPanel) pickPanel = buildPickPanel();
      var rows = [];
      for (var i = 0; i < files.length; i++) {
        var file = files[i];
        var rel = file.webkitRelativePath || file.name || '';
        rows.push({
          file: file,
          rel: rel,
          name: file.name || '',
          ok: supportedGeoName(file.name || rel)
        });
      }
      var selected = [];
      for (var j = 0; j < rows.length; j++) {
        if (rows[j].ok) selected.push(j);
      }
      pickCtx = { rows: rows, state: { selected: selected, anchor: 0 } };
      renderPickPanel();
      pickPanel.wrap.hidden = false;
    }

    function renderPickPanel() {
      if (!pickCtx || !pickPanel) return;
      var rows = pickCtx.rows;
      var state = pickCtx.state;
      var list = pickPanel.list;
      list.textContent = '';
      for (var i = 0; i < rows.length; i++) {
        (function (index) {
          var row = rows[index];
          var on = state.selected.indexOf(index) >= 0;
          var el = document.createElement('div');
          el.className = 'pm-geo-pick-row' + (on ? ' pm-geo-pick-row-on' : '') +
                         (row.ok ? '' : ' pm-geo-pick-row-bad');
          var box = document.createElement('input');
          box.type = 'checkbox';
          box.checked = on;
          box.disabled = !row.ok;
          box.addEventListener('click', function (ev) { ev.stopPropagation(); });
          box.addEventListener('change', function () { togglePicked(index); });
          el.appendChild(box);
          var name = document.createElement('span');
          name.className = 'pm-geo-pick-name';
          name.textContent = row.rel;
          name.title = row.rel;
          el.appendChild(name);
          if (!row.ok) {
            var tag = document.createElement('span');
            tag.className = 'pm-geo-pick-tag';
            tag.textContent = '不支持';
            el.appendChild(tag);
          }
          el.addEventListener('click', function (ev) {
            if (!row.ok) return;
            applyPickState(applyPickAction(state, index, {
              ctrl: !!(ev.ctrlKey || ev.metaKey),
              shift: !!ev.shiftKey
            }));
          });
          list.appendChild(el);
        })(i);
      }
      var usable = 0;
      for (var k = 0; k < rows.length; k++) {
        if (rows[k].ok) usable++;
      }
      pickPanel.count.textContent = '已选 ' + state.selected.length + ' / 可导入 ' + usable +
        '（共 ' + rows.length + ' 个文件）';
    }

    /* Shift 连选时可能扫过不支持的文件，不能带进去 */
    function applyPickState(next) {
      var rows = pickCtx.rows;
      next.selected = next.selected.filter(function (i) {
        return rows[i] && rows[i].ok;
      });
      pickCtx.state = next;
      renderPickPanel();
    }

    function togglePicked(index) {
      applyPickState(applyPickAction(pickCtx.state, index, { ctrl: true }));
    }

    function setAllPicked(all) {
      var rows = pickCtx.rows;
      var selected = [];
      if (all) {
        for (var i = 0; i < rows.length; i++) {
          if (rows[i].ok) selected.push(i);
        }
      }
      applyPickState({ selected: selected, anchor: pickCtx.state.anchor });
    }

    /* 确认导入：按「某个文件夹下能导入的文件是否全选了」决定要不要带文件夹，
       再把最终相对路径交给原有的两条通道。 */
    function confirmPicked() {
      if (!pickCtx) return;
      var rows = pickCtx.rows;
      var state = pickCtx.state;
      /* 只算能导入的文件：某个文件夹下的这些文件全选了 → 保留层级；
         只选了一部分 → 平铺（不带文件夹）。 */
      var usable = [];
      for (var i = 0; i < rows.length; i++) {
        if (rows[i].ok) usable.push(i);
      }
      var rels = usable.map(function (i) { return rows[i].rel; });
      var picked = [];
      for (var j = 0; j < usable.length; j++) {
        if (state.selected.indexOf(usable[j]) >= 0) picked.push(j);
      }
      var plan = planImportRels(rels, picked);
      var files = [];
      var finalRels = [];
      for (var k = 0; k < usable.length; k++) {
        if (!plan[k].selected) continue;
        files.push(rows[usable[k]].file);
        finalRels.push(plan[k].rel);
      }
      hidePickPanel();
      if (!files.length) {
        report('没有选中要导入的文件');
        return;
      }
      if (opts.persist) {
        pickForParent(files, finalRels);
      } else {
        addFiles(files, finalRels);
      }
    }

    /* 「定位」「清空」这两个按钮已经从地图上撤掉：
       清空会误伤已导入的图层，定位在侧栏点地点时本来就会做。
       但 fit/clear 两个 API 留着 —— 引擎页收到新的注册表快照时
       要先 geo.clear() 再重画，得走同一套 API。 */

    /* 导出当前视野：getPhotos 由模板注入（serve 模式 PHOTOS 会被整体替换，
       必须在点击时现取，不能挂载时缓存数组）。只在 serve 模式显示按钮。 */
    if (opts.live && typeof opts.getPhotos === 'function') {
      /* 导出格式：一个小按钮，显示当前格式，点一下换一个。
         原来用的是原生下拉框 —— 那个下拉箭头加上「GeoJSON」字样足有 80px 宽，
         放在这列 38px 的小按钮旁边格外突兀，比例完全不对。 */
      var exportGeoJson = false;
      var exportFormat = makeButton('KML', '导出文件的格式：当前 KML，点击切换到 GeoJSON',
        function () {
          exportGeoJson = !exportGeoJson;
          exportFormat.textContent = exportGeoJson ? 'JSON' : 'KML';
          exportFormat.title = '导出文件的格式：当前 ' +
            (exportGeoJson ? 'GeoJSON' : 'KML') + '，点击切换';
        });
      exportFormat.className = 'pm-tool pm-export-format';

      makeButton('导出', '导出当前视野内的照片与视频（按地点命名，含视角，WGS-84）', function () {
        var bounds = viewportBounds(adapter);
        var size = containerSize(adapter);
        if (!bounds || !size) { report('取不到当前视野范围，导出取消'); return; }
        var rows = selectInViewport(opts.getPhotos(), bounds);
        if (!rows.length) { report('当前视野内没有已定位的照片或视频'); return; }

        /* 视野中心折回 WGS-84：文件名与导入后的跳转都用它 */
        var center = adapter.fromPixel(size.width / 2, size.height / 2);
        var wgs = center ? opts.convert(center.lat, center.lon, 'wgs84', opts.system) : null;
        var zoom = typeof adapter.getZoom === 'function' ? adapter.getZoom() : null;
        var system = opts.system || 'wgs84';

        function emit(info) {
          var place = (info && info.label) ? info.label : '';
          var levels = (info && info.hierarchy) ? info.hierarchy : {};
          var viewLat = wgs ? wgs.lat : (bounds.minLat + bounds.maxLat) / 2;
          var viewLon = wgs ? wgs.lon : (bounds.minLon + bounds.maxLon) / 2;
          var view = {
            place: place || '',
            lat: viewLat,
            lon: viewLon,
            zoom: zoom,
            /* KML <LookAt> 的视距：由 zoom 与视口宽度换算，Google Earth 靠它定位 */
            range: zoomToRange(zoom, viewLat, size.width),
            system: 'wgs84'   /* 文件里存的视角坐标固定 WGS-84 */
          };
          /* 文件名按分层地址拼（省_市_区_地名），与右键「导出此点」同一套规则；
             层级拿不到时退回旧的短地名，再不行用兜底名。 */
          var name = placeFileName(levels, '') || place || 'photos-viewport';
          var isGeoJson = exportGeoJson;
          var reportText = '已导出 ' + rows.length + ' 个点到 ' + (isGeoJson ? 'GeoJSON' : 'KML') +
            (place ? '（' + place + '）' : '');
          if (isGeoJson) {
            deliverViewportExport(
              buildViewportGeoJson(rows, { name: name, view: view }),
              safeFileName(name, '.geojson'),
              'application/geo+json;charset=utf-8',
              { count: rows.length, format: 'GeoJSON', place: place || '', reportText: reportText }
            );
          } else {
            deliverViewportExport(
              buildViewportKml(rows, { name: name, view: view }),
              safeFileName(name, '.kml'),
              'application/vnd.google-earth.kml+xml;charset=utf-8',
              { count: rows.length, format: 'KML', place: place || '', reportText: reportText }
            );
          }
        }

        if (opts.live && wgs) {
          reversePlaceFull(wgs.lat, wgs.lon, systemEngine(system), opts.fetch).then(emit);
        } else {
          emit(null);
        }
      });
    }

    /* 导入按钮排在「导出」下面：两个都是跟文件打交道的动作，
       挨在一列里比一个塞在侧栏、一个在地图上好找。
       两个入口各管一种挑法：
         - 「导入」是普通文件对话框：能进到文件夹里挑文件，Ctrl / Shift 多选；
         - 「导入目录」是目录对话框：整夹连子目录收进来，先列清单再挑。 */
    makeButton('导入', '导入 KML / KMZ / GPX / GeoJSON 文件：可以进到文件夹里挑文件，按住 Ctrl / Shift 多选',
      function () { importInput.click(); });
    makeButton('导入目录', '导入整个文件夹：先列出文件夹里的文件清单，可按住 Ctrl / Shift 挑要哪几个；全选时保留文件夹层级',
      function () { folderInput.click(); });

    /* 名称标签开关：导入的 KML 里点位名常常就是文件名（PhotonMap 自己导出的
       就是这样），一屏铺开几百个文件名没法看 —— 所以默认不画名字，
       需要时点这个按钮打开。侧栏也有同一个开关，两边状态一致。 */
    var labelsOn = !!opts.showLabels;
    var labelsButton = makeButton('名称',
      (labelsOn ? '隐藏' : '显示') + '地图上各点的名称标签',
      function () {
        setLabels(!labelsOn);
      });

    /* 只改按钮的样子，不发消息 —— 状态同步由调用方决定。 */
    function paintLabelsButton() {
      labelsButton.className = 'pm-tool pm-tool-labels' + (labelsOn ? ' pm-tool-on' : '');
      labelsButton.title = (labelsOn ? '隐藏' : '显示') + '地图上各点的名称标签';
    }

    function setLabels(on) {
      labelsOn = !!on;
      layer.setLabelsVisible(labelsOn);
      paintLabelsButton();
      emitItems();
    }

    paintLabelsButton();

    /* 底部信息条：点开要素时显示名称与描述。
       内容一律走 textContent —— 导入的文件来自互联网，当不可信数据处理。 */
    var info = document.createElement('div');
    info.className = 'pm-geo-info';
    info.hidden = true;
    container.appendChild(info);

    function showInfo(feature) {
      if (!feature) return;
      info.textContent = '';
      var title = document.createElement('strong');
      title.textContent = feature.name || '(未命名)';
      info.appendChild(title);
      if (feature.desc) {
        var desc = document.createElement('div');
        desc.textContent = feature.desc;
        info.appendChild(desc);
      }
      var close = document.createElement('button');
      close.type = 'button';
      close.className = 'pm-geo-info-close';
      close.textContent = '×';
      close.title = '关闭';
      close.addEventListener('click', hideInfo);
      info.appendChild(close);
      info.hidden = false;
      if (typeof opts.onSelect === 'function') opts.onSelect(feature);
    }

    function hideInfo() {
      info.hidden = true;
      info.textContent = '';
    }

    async function parseFile(file) {
      var name = file.name || '';
      var lower = name.toLowerCase();
      if (lower.slice(-4) === '.kmz') {
        /* KMZ 是 zip：先解压取出里面的 kml，parse() 只认扩展名，认不出 .kmz */
        var kmz = await readKmz(await file.arrayBuffer());
        return { features: parseKml(kmz.text), meta: readViewMeta(kmz.text, 'doc.kml') };
      }
      var text = await file.text();
      var parsed = parse(text, name);
      return { features: parsed.features, meta: readViewMeta(text, name) };
    }

    /* 侧栏地点条目：从文件的视角元数据来，没有元数据的用要素范围兜底 */
    var places = [];
    /* 地图项条目（按要素）：给壳页面还原 KML 内部 <Folder> 层级、显示名称、
       控制单项/分组显隐。老调用方不传 onItems 时完全走原 places 路径。 */
    var geoItems = [];

    function emitItems() {
      if (typeof opts.onItems === 'function') {
        /* 第二个参数带当前状态：名称标签开没开。侧栏的开关按钮靠它回显。 */
        opts.onItems(geoItems.slice(), { labels: layer.labelsVisible() });
      }
    }

    function collectAdded(before, file) {
      var list = layer.items().slice(before);
      for (var i = 0; i < list.length; i++) {
        var it = list[i];
        var f = it.feature;
        var style = normalizeGeoStyle(f.style);
        geoItems.push({
          id: it.id,
          owner: it.owner,
          name: f.name || '',
          kmlFolder: f.folder || '',
          color: style.color,
          visible: it.visible,
          path: file.path || '',
          rel: file.rel || '',
          display: file.display || file.rel || '',
          file: displayLabel(file.name || ''),
          source: file.source || '',
          lat: it.wgsCoords[0][0],
          lon: it.wgsCoords[0][1]
        });
      }
      return list;
    }

    /* 分组文件夹：相对路径的第一段就是用户选中的那个文件夹。
       直接选中单个文件时相对路径里没有 '/' → 不分组。
       「导入」（浏览模式）拿不到目录层级，文件名就是全部 → 不分组；
       「导入目录」保留完整相对路径 → 按第一段分组。 */
    function folderOfRel(rel) {
      var parts = String(rel || '').split('/');
      return parts.length > 1 ? parts[0] : '';
    }

    /* 把选中的文件递给壳页面去入库。
       相对路径要单独带上：postMessage 的结构化克隆不保留
       File.webkitRelativePath，只剩 name 与文件本体。
       rels 是清单面板算好的最终路径（部分选择时已经平铺、不带文件夹）；
       不给时就用文件自带的相对路径 —— 老路径原样保留。 */
    function pickForParent(files, rels) {
      if (typeof opts.onPickFiles !== 'function') {
        report('当前环境无法导入文件');
        return;
      }
      opts.onPickFiles(files.map(function (file, index) {
        return {
          name: file.name,
          rel: (rels && typeof rels[index] === 'string')
            ? rels[index]
            : (file.webkitRelativePath || ''),
          file: file
        };
      }));
    }

    function emitPlaces() {
      /* 新协议 onItems 带上了每个要素的名称、Folder 与显隐状态，
         由壳页面统一渲染地图项树；老调用方没传 onItems 时照旧走 onPlaces。 */
      if (typeof opts.onItems === 'function') return;
      if (typeof opts.onPlaces === 'function') {
        opts.onPlaces(places.slice());
      }
    }

    /* 给人看的名字：导入时的文件名（去扩展名）。
       文件内部记的地名（导出时写的旧名）只当线索，不当显示名 ——
       用户改了文件名，就该按新名字显示。 */
    function displayLabel(name) {
      var text = String(name || '').replace(/\\/g, '/');
      var base = text.split('/').pop() || '';
      var dot = base.lastIndexOf('.');
      return dot > 0 ? base.slice(0, dot) : base;
    }

    function addPlace(meta, file, folder, rel) {
      var fileName = file.name || '文件';
      var zoom = meta && isFinite(meta.zoom) ? meta.zoom : null;
      places.push({
        place: (meta && meta.place) || fileName,
        /* 显示名：文件名的主名部分（云和梯田.kml → 云和梯田）。
           文件内部记的地名（place）可能是导出时的旧名，不跟着改。 */
        name: displayLabel(fileName),
        file: fileName,
        folder: folder || '',
        /* 完整相对路径：侧栏据此还原文件夹层级（导入文件夹时是「旅行/2024/西湖.kml」） */
        rel: rel || file.rel || '',
        /* 侧栏目录树里实际显示的路径：分组在最外层，导入时的层级与文件名原样保留 */
        display: (file && file.display) || rel || file.rel || '',
        path: file.path || '',
        /* import = 服务端存的副本；disk = 用户磁盘上的原文件。
           移除时的提示不一样，所以要带上。 */
        source: file.source || '',
        lat: meta ? meta.lat : null,
        lon: meta ? meta.lon : null,
        zoom: zoom,
        system: (meta && meta.system) || 'wgs84'
      });
    }

    /* 逐个文件解析：某个文件坏了不影响其它文件 */
    async function addFiles(files, rels) {
      var added = 0;
      var errors = [];
      for (var i = 0; i < files.length; i++) {
        var file = files[i];
        /* 相对路径可能被清单面板改写（部分选择时平铺、不带文件夹） */
        var rel = (rels && typeof rels[i] === 'string')
          ? rels[i]
          : (file.webkitRelativePath || '');
        var folder = folderOfRel(rel);
        try {
          var parsed = await parseFile(file);
          var features = parsed.features;
          for (var j = 0; j < features.length; j++) {
            features[j].sourceSystem = sourceSystem;
          }
          var owner = file.path || file.rel || file.name || 'geo';
          var before = layer.items().length;
          var count = layer.addFeatures(features, owner);
          var addedItems = collectAdded(before, file);
          added += count;
          /* 没带视角元数据的外来文件：用这份文件自己的要素范围兜底。
             主动导入后把视野移到这批要素上 —— 否则用户看到的还是原来照片
             所在的区域，KML 里的点全在视野之外，看着就像「只有几个点」。 */
          var meta = parsed.meta;
          var box = null;
          if (count) {
            var minLat = Infinity, minLon = Infinity, maxLat = -Infinity, maxLon = -Infinity;
            for (var k = 0; k < addedItems.length; k++) {
              var xy = addedItems[k].wgsCoords[0];
              if (!xy || !isFinite(xy[0]) || !isFinite(xy[1])) continue;
              var lat = xy[0], lon = xy[1];
              if (lat < minLat) minLat = lat;
              if (lat > maxLat) maxLat = lat;
              if (lon < minLon) minLon = lon;
              if (lon > maxLon) maxLon = lon;
            }
            if (isFinite(minLat)) box = { minLat: minLat, minLon: minLon, maxLat: maxLat, maxLon: maxLon };
          }
          if (!meta && box) {
            meta = {
              place: '', lat: (box.minLat + box.maxLat) / 2,
              lon: (box.minLon + box.maxLon) / 2, zoom: null, system: 'wgs84'
            };
          }
          if (box && opts.autoFitOnImport !== false) {
            layer.fitIds(addedItems.map(function (it) { return it.id; }));
          }
          addPlace(meta, file, folder, rel);
        } catch (err) {
          errors.push((file.name || '文件') + '：' +
                      (err && err.message ? err.message : String(err)));
        }
      }
      emitPlaces();
      emitItems();
      var summary = '已导入 ' + added + ' 个要素';
      if (errors.length) {
        /* 文件夹里混着非地理文件是常事，如实报跳过几个，别只丢一条错误让人以为全失败 */
        summary += '，跳过 ' + errors.length + ' 个文件（' + errors[0] + '）';
      }
      report(summary);
      return { added: added, errors: errors, places: places.slice() };
    }

    /* 条目显示名：副本的磁盘名是内容哈希，给人看的必须是导入时的原文件名 */
    function displayName(entry) {
      var rel = String((entry && entry.rel) || '');
      if (rel) {
        var parts = rel.split('/');
        if (parts[parts.length - 1]) return parts[parts.length - 1];
      }
      return String((entry && entry.path) || '文件').split(/[\\/]/).pop() || '文件';
    }

    /* 从服务端注册表恢复：逐条取文件内容，沿用导入流程画到地图上。
       路径只在服务端配置里，页面只需要按 path 取内容。 */
    async function loadEntries(entries, fetcher) {
      var doFetch = fetcher || opts.fetch || (typeof fetch === 'function' ? fetch : null);
      if (!doFetch) return { loaded: 0, errors: ['当前环境无法读取文件'] };
      var list = Array.isArray(entries) ? entries : [];
      var loaded = 0;
      /* 先并发把内容取回来，再按注册表顺序画：几十个文件逐个等太久，
         用户看着像卡住了 */
      var fetched = await Promise.all(list.map(function (entry) {
        if (!entry || !entry.path) return null;
        var url = '/api/geofiles/content?path=' + encodeURIComponent(entry.path);
        return doFetch(url, { cache: 'no-store' })
          .then(function (res) {
            if (!res || !res.ok) throw new Error('HTTP ' + (res ? res.status : 0));
            return res;
          })
          .then(function (res) {
            var name = displayName(entry);
            if (name.toLowerCase().slice(-4) === '.kmz') {
              /* KMZ 是 zip：得按二进制解开，parse() 只认扩展名，认不出 .kmz */
              return res.arrayBuffer().then(function (buffer) {
                return readKmz(buffer).then(function (kmz) {
                  return { entry: entry, text: kmz.text, name: 'doc.kml' };
                });
              });
            }
            return res.text().then(function (text) {
              return { entry: entry, text: text, name: name };
            });
          })
          .catch(function (err) {
            return {
              entry: entry,
              error: (err && err.message) ? err.message : String(err)
            };
          });
      }));

      var errors = [];
      fetched.forEach(function (item) {
        if (!item) return;
        var entry = item.entry;
        if (item.error) {
          errors.push(nameOf(entry) + '：' + item.error);
          return;
        }
        try {
          var features = parse(item.text, item.name).features || [];
          for (var j = 0; j < features.length; j++) {
            features[j].sourceSystem = sourceSystem;
          }
          var owner = entry.path || entry.rel || displayName(entry);
          var before = layer.items().length;
          var count = layer.addFeatures(features, owner);
          collectAdded(before, {
            name: displayName(entry), path: entry.path, rel: entry.rel || '',
            display: entry.display || entry.rel || '', source: entry.source || ''
          });
          loaded += count;
          var meta = readViewMeta(item.text, item.name);
          if (!meta && count) {
            /* 外来文件没有视角元数据：用这一份要素自己的范围兜底 */
            var box = { minLat: Infinity, minLon: Infinity, maxLat: -Infinity, maxLon: -Infinity };
            for (var k = 0; k < features.length; k++) {
              var coords = features[k].coords || [];
              for (var m = 0; m < coords.length; m++) {
                var p = opts.convert(coords[m][0], coords[m][1], 'wgs84', sourceSystem);
                box.minLat = Math.min(box.minLat, p.lat);
                box.maxLat = Math.max(box.maxLat, p.lat);
                box.minLon = Math.min(box.minLon, p.lon);
                box.maxLon = Math.max(box.maxLon, p.lon);
              }
            }
            if (isFinite(box.minLat)) {
              meta = {
                place: '', lat: (box.minLat + box.maxLat) / 2,
                lon: (box.minLon + box.maxLon) / 2, zoom: null, system: 'wgs84'
              };
            }
          }
          addPlace(meta, { name: item.name, path: entry.path,
                           source: entry.source || '', display: entry.display || '' },
                   entry.folder || '', entry.rel || '');
        } catch (err) {
          errors.push(nameOf(entry) + '：' +
                      (err && err.message ? err.message : String(err)));
        }
      });
      emitPlaces();
      emitItems();
      return { loaded: loaded, errors: errors };
    }

    /* 壳页面发来的地图项控制：单项/文件夹显隐、按文件或文件夹定位视野。
       一条消息入口，四个地图模板只管转发，不用各自实现控制逻辑。 */
    function control(msg) {
      var data = msg || {};
      if (data.action === 'visibility') {
        layer.setItemVisible(data.id, data.visible !== false);
      } else if (data.action === 'folder-visibility') {
        layer.setFolderVisible(data.owner || '', data.folder || '', data.visible !== false);
      } else if (data.action === 'group-visibility') {
        /* 侧栏目录树里的一个文件夹（含子目录）：那边已经算清了哪些点位归它，
           直接按 id 一批一批设，不必两边再对一遍路径规则。 */
        var ids = data.ids || [];
        for (var g = 0; g < ids.length; g++) {
          layer.setItemVisible(ids[g], data.visible !== false);
        }
      } else if (data.action === 'labels') {
        labelsOn = data.visible !== false;
        layer.setLabelsVisible(labelsOn);
        paintLabelsButton();
      } else if (data.action === 'fit') {
        layer.fitOwner(data.owner || '', data.folder || '');
        return;
      } else {
        return;
      }
      var live = layer.items();
      var byId = Object.create(null);
      for (var i = 0; i < live.length; i++) byId[live[i].id] = live[i].visible;
      for (var j = 0; j < geoItems.length; j++) {
        if (Object.prototype.hasOwnProperty.call(byId, geoItems[j].id)) {
          geoItems[j].visible = byId[geoItems[j].id];
        }
      }
      emitItems();
    }

    function nameOf(entry) {
      var parts = String(entry.path || '文件').split(/[\\/]/);
      return parts[parts.length - 1] || '文件';
    }

    return {
      layer: layer,
      addFiles: addFiles,
      loadEntries: loadEntries,
      places: function () { return places.slice(); },
      geoItems: function () { return geoItems.slice(); },
      control: control,
      clear: function () {
        layer.clear();
        places = [];
        geoItems = [];
        hideInfo();
        emitPlaces();
        emitItems();
      },
      fit: function () { layer.fit(); },
      fitOwner: function (owner, folder) { layer.fitOwner(owner, folder); },
      fitIds: function (ids) { layer.fitIds(ids); },
      setVisible: function (visible) { layer.setVisible(visible); },
      redraw: function (system) { layer.redraw(system); },
      count: function () { return layer.count(); },
      /* 右键「导出此点」：反查地名 → 按分层地址命名 → 导出一个点的 KML/GeoJSON */
      exportPoint: exportPoint,
      /* 右键「导出此簇 / 此照片」：按传入的照片行导出 KML/GeoJSON */
      exportPhotoRows: exportPhotoRows,
      exportCluster: exportPhotoRows,
      exportPhoto: function (photo, format) { return exportPhotoRows([photo], null, format); }
    };
  }

  return {
    version: 1,
    localName: localName,
    parseXml: parseXml,
    findAll: findAll,
    findFirst: findFirst,
    childText: childText,
    parseKml: parseKml,
    parseGpx: parseGpx,
    parseGeoJson: parseGeoJson,
    parse: parse,
    readZip: readZip,
    readKmz: readKmz,
    createLayer: createLayer,
    geoPinHtml: geoPinHtml,
    mount: mount,
    applyPickAction: applyPickAction,
    planImportRels: planImportRels,
    rootOf: rootOf,
    stripRoot: stripRoot,
    baseName: baseName,
    viewportBounds: viewportBounds,
    selectInViewport: selectInViewport,
    buildViewportKml: buildViewportKml,
    buildViewportGeoJson: buildViewportGeoJson,
    readViewMeta: readViewMeta,
    safeFileName: safeFileName,
    placeFileBase: placeFileBase,
    placeFileName: placeFileName,
    buildPointKml: buildPointKml,
    buildPointGeoJson: buildPointGeoJson,
    /* zoom → KML <LookAt> 的 range（米）：Google Earth 打开文件时的初始视距 */
    zoomToRange: zoomToRange,
    lookAtXml: lookAtXml,
    systemEngine: systemEngine,
    reversePlace: reversePlace,
    reversePlaceFull: reversePlaceFull
  };
});
