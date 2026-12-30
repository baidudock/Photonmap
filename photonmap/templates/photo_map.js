/* 照片地图的公共脚本：按屏幕像素距离聚合标记 + 胶卷视图 + 大图灯箱。
   各地图模板（Leaflet / Google Maps / 百度地图）共用这一份逻辑。 */
(function (global) {
  'use strict';

  var ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

  function esc(value) {
    return String(value === undefined || value === null ? '' : value).replace(
      /[&<>"']/g,
      function (c) { return ESCAPES[c]; }
    );
  }

  function num(value, digits) {
    var n = Number(value);
    return isFinite(n) ? n.toFixed(digits === undefined ? 6 : digits) : '';
  }

  /* 候选依据的可靠度分级（2026-12-19）。
     顺序与后端 geo.CANDIDATE_KIND_RANKS 一致：数字越小越可靠。
     前端只做**展示分级**（颜色深浅），不参与排序 —— 排序仍由服务端决定，
     前端擅自改顺序会与后端的依据可靠度口径不一致。 */
  var CANDIDATE_KIND_TIERS = {
    interpolated: 0,  // 时间插值：两点之间按时间线性推
    neighbor: 1,      // 时间邻近：直接用最近那张的位置
    duplicate: 2,     // 图像副本：同一张图，但可能是巧合
    anchor: 3,        // 人工标定：用户自己点的
    sequence: 4,      // 连拍序号
    ai_name: 5,       // AI 识别地名
    folder: 6,        // 同目录
    place_name: 7,    // 目录地名：外网解析目录名里的词，可能指错地方
    median: 2         // 组内中位数（簇级推断专用）：多张已定位照片的公共位置
  };

  /* 依据可靠度 → 展示等级。
     strong：可靠（时间类与人工标定）；medium：有据但会认错（副本/连拍/AI）；
     weak：最弱（同目录、目录地名）。颜色由 CSS 的 .tier-* 类决定。 */
  function candidateTier(kind) {
    var rank = CANDIDATE_KIND_TIERS[kind];
    if (rank === undefined) return 'medium';
    if (rank <= 3) return 'strong';
    if (rank <= 5) return 'medium';
    return 'weak';
  }

  function coordText(lat, lon, digits) {
    var a = num(lat, digits);
    var b = num(lon, digits);
    return a === '' ? '' : a + ', ' + b;
  }

  /* Escape 只交给最上层的 UI（灯箱 > 右键菜单 > 胶卷）。在 capture 阶段先定归属，
     这样与各组件 keydown 监听器的注册顺序无关。 */
  document.addEventListener('keydown', function (event) {
    if (event.key !== 'Escape') return;
    if (document.querySelector('.pm-backdrop.pm-open')) event.__pmEscOwner = 'lightbox';
    else if (document.querySelector('.pm-menu.pm-open')) event.__pmEscOwner = 'menu';
    else if (document.querySelector('.pm-strip.pm-open')) event.__pmEscOwner = 'strip';
  }, true);

  /* 同一格子里照片过多时（坐标几乎完全相同）整格合并成一簇，
     否则两两比较会退化成 O(n²)。 */
  var MAX_COMPARE = 64;

  function withinGap(a, b, gap) {
    var dx = a.x - b.x;
    var dy = a.y - b.y;
    return dx * dx + dy * dy < gap * gap;
  }

  /* 按屏幕像素距离聚合：桶宽 = gap，只查 3×3 邻桶 + 单链合并（连通分量）。
     两点的像素距离只随 zoom 变化、与平移无关，所以只需在缩放结束后重算。 */
  function clusterByPixel(positions, gap) {
    var n = positions.length;
    var parent = new Array(n);
    var i;

    for (i = 0; i < n; i++) parent[i] = i;

    function find(x) {
      while (parent[x] !== x) {
        parent[x] = parent[parent[x]];
        x = parent[x];
      }
      return x;
    }

    function union(a, b) {
      var ra = find(a);
      var rb = find(b);
      if (ra === rb) return;
      if (ra < rb) parent[rb] = ra; else parent[ra] = rb;
    }

    var buckets = {};
    for (i = 0; i < n; i++) {
      var p = positions[i];
      if (!p) continue;
      var key = Math.floor(p.x / gap) + ':' + Math.floor(p.y / gap);
      if (!buckets[key]) buckets[key] = [];
      buckets[key].push(i);
    }

    Object.keys(buckets).forEach(function (key) {
      var list = buckets[key];
      var a, b, k;

      if (list.length > MAX_COMPARE) {
        for (k = 1; k < list.length; k++) union(list[0], list[k]);
      } else {
        for (a = 0; a < list.length; a++) {
          for (b = a + 1; b < list.length; b++) {
            if (withinGap(positions[list[a]], positions[list[b]], gap)) union(list[a], list[b]);
          }
        }
      }

      var parts = key.split(':');
      var bx = Number(parts[0]);
      var by = Number(parts[1]);
      for (var dx = -1; dx <= 1; dx++) {
        for (var dy = -1; dy <= 1; dy++) {
          if (!dx && !dy) continue;
          /* 只处理字典序更大的邻桶，避免同一对比较两次 */
          var okey = (bx + dx) + ':' + (by + dy);
          if (okey <= key) continue;
          var other = buckets[okey];
          if (!other) continue;
          if (other.length > MAX_COMPARE) {
            for (k = 0; k < other.length; k++) union(list[0], other[k]);
            continue;
          }
          for (a = 0; a < list.length; a++) {
            for (b = 0; b < other.length; b++) {
              if (withinGap(positions[list[a]], positions[other[b]], gap)) union(list[a], other[b]);
            }
          }
        }
      }
    });

    var groups = {};
    var result = [];
    for (i = 0; i < n; i++) {
      var root = find(i);
      if (!groups[root]) groups[root] = [];
      groups[root].push(i);
    }
    Object.keys(groups).forEach(function (root) { result.push(groups[root]); });
    return result;
  }

  /* 照片的身份：优先用唯一的标记图路径，退化到文件名，再带上坐标。
     服务端每次轮询都会返回全新的对象，所以只能按内容比对。 */
  function photoKey(p) {
    if (!p) return '';
    return (p.marker || p.name || '') + '@' + num(p.lat, 7) + ',' + num(p.lon, 7);
  }

  /* 坐标是否可用：地图 SDK 遇到非法坐标会直接抛异常，
     那会中断整个页面的脚本，所以先自己挡一道。 */
  function validLatLng(lat, lon) {
    return typeof lat === 'number' && typeof lon === 'number' &&
      isFinite(lat) && isFinite(lon);
  }

  function samePhotos(a, b) {
    if (!a || !b || a.length !== b.length) return false;
    for (var i = 0; i < a.length; i++) {
      if (photoKey(a[i]) !== photoKey(b[i])) return false;
    }
    return true;
  }

  /* 聚合视图：每张照片一个常驻标记，缩放后重算簇，
     每簇只显示「离簇中心最近」的那张作为代表，其余隐藏；
     代表标记右下角叠一个数量角标。 */
  /* 放大到这一级且簇内不超过 SPIDER_MAX 张时，散开成独立标记 */
  var SPIDER_ZOOM = 15;
  var SPIDER_MAX = 16;

  function ClusterView(photos, adapter, options) {
    options = options || {};
    this.photos = photos || [];
    this.adapter = adapter;
    this.gap = options.gap || 80;
    this.onSelect = options.onSelect || function () {};
    /* 单张照片的标记可以被拖动改位置（只有 live 模式给这个回调） */
    this.onDrag = options.onDrag || null;
    /* 右键标记：回调收到 (照片下标, clientX, clientY)，由模板弹菜单 */
    this.onMarkerContext = options.onMarkerContext || null;
    /* 标记按需创建：几千张照片一次全建标记是最重的一笔开销 ——
       Leaflet 是几千个 DOM 节点，高德/百度每个都是重量级 Overlay。
       实际要显示的只有「簇的代表」和「散开圈的成员」，比照片数少得多；
       视口外的更不用画。这里只保留眼下用得上的，其余回收。 */
    this.lazy = options.lazy !== false;
    /* 视口外多留一圈缓冲：平移时不会立刻露出空白 */
    this.viewportMargin = options.viewportMargin || 160;
    this.markers = [];
    this.clusters = [];
    this.badges = [];
    this.init();
  }

  /* 视口范围（容器像素坐标）。取不到就返回 null，表示「范围未知，全画」。 */
  ClusterView.prototype.viewport = function () {
    if (!this.adapter.container || !this.adapter.container.getBoundingClientRect) return null;
    var rect = this.adapter.container.getBoundingClientRect();
    if (!rect || (!rect.width && !rect.height)) return null;
    var m = this.viewportMargin;
    return {
      left: -m,
      top: -m,
      right: rect.width + m,
      bottom: rect.height + m
    };
  };

  /* 这个像素点在不在要画的范围内。范围未知时一律算在范围内。 */
  ClusterView.prototype.inViewport = function (pt) {
    var vp = this.viewport();
    if (!vp || !pt) return true;
    return pt.x >= vp.left && pt.x <= vp.right &&
      pt.y >= vp.top && pt.y <= vp.bottom;
  };

  /* 取第 i 张照片的标记，没有就建一个。
     模板里「把某个标记挪回去」这类操作用它 —— 标记可能被回收过。 */
  ClusterView.prototype.getMarker = function (i) {
    if (i === null || i === undefined) return null;
    if (i < 0 || i >= this.photos.length) return null;
    if (this.markers[i]) return this.markers[i];
    return this.createMarkerAt(i);
  };

  /* 为第 i 张照片建标记。坐标无效时返回 null。 */
  ClusterView.prototype.createMarkerAt = function (i) {
    var self = this;
    var p = this.photos[i];
    if (!p || !validLatLng(p.lat, p.lon)) {
      this.markers[i] = null;
      return null;
    }
    var handle = this.adapter.createMarker(
      p.lat, p.lon, p, function () { self.select(i); }, 0,
      this.onMarkerContext
        ? (function (index) {
            /* 右键时把所属簇一起给出去：簇代表标记的右键要能导出整簇，
               单张的右键还是原来的菜单。 */
            return function (cx, cy) {
              self.onMarkerContext(index, cx, cy, self.clusterOf(index));
            };
          })(i)
        : null
    );
    this.markers[i] = handle;
    return handle;
  };

  /* 回收标记：从地图上摘掉，位置留着等下次重建。
     句柄回收后已失效，所以置 null —— 下次用到时重新建。 */
  ClusterView.prototype.recycleMarker = function (i) {
    var handle = this.markers[i];
    if (!handle) return;
    if (this.adapter.removeMarker) this.adapter.removeMarker(handle);
    this.markers[i] = null;
  };

  ClusterView.prototype.init = function () {
    var self = this;

    this.layer = document.createElement('div');
    this.layer.className = 'pm-cluster-layer';
    document.body.appendChild(this.layer);

    /* 标记池：下标与 photos 一一对应。
       懒加载模式下先全置 null，用到哪个建哪个；
       非懒加载模式（lazy: false）保持旧行为，一次全建。 */
    this.markers = [];
    for (var i = 0; i < this.photos.length; i++) this.markers.push(null);
    if (!this.lazy) {
      for (var j = 0; j < this.photos.length; j++) this.createMarkerAt(j);
    }

    /* 地图事件的解绑函数由 adapter 返回，destroy() 时用来摘掉监听 */
    this.unbindZoom = this.adapter.onZoomChange(function () { self.update(); }) || null;
    /* 平移时只更新角标位置：标记本身不用动（它们跟着地图走），
       视口外的标记要等下一次 update() 才回收 —— 平移中频繁重建标记反而卡。 */
    this.unbindMove = this.adapter.onMove(function () { self.syncBadges(); }) || null;
    /* 平移 / 程序跳转结束时要重算一次视口内的懒加载标记（新进入视口的簇补建代表标记、
       离开视口的回收），否则 syncBadges 会给还没建标记的簇画出孤立的数字角标。
       没提供 onMoveEnd 的适配器保持原行为不变。 */
    this.unbindMoveEnd = this.adapter.onMoveEnd
      ? (this.adapter.onMoveEnd(function () { self.update(); }) || null)
      : null;
    this.onResize = function () {
      setTimeout(function () { self.update(); }, 150);
    };
    window.addEventListener('resize', this.onResize);

    this.update();
  };

  /* 销毁视图：移除所有标记、角标层与地图事件监听。 */
  ClusterView.prototype.destroy = function () {
    var self = this;
    this.markers.forEach(function (handle) {
      if (handle && self.adapter.removeMarker) self.adapter.removeMarker(handle);
    });
    this.markers = [];
    this.clusters = [];
    this.badges = [];
    if (this.layer && this.layer.parentNode) this.layer.parentNode.removeChild(this.layer);
    this.layer = null;
    if (this.unbindZoom) { this.unbindZoom(); this.unbindZoom = null; }
    if (this.unbindMove) { this.unbindMove(); this.unbindMove = null; }
    if (this.unbindMoveEnd) { this.unbindMoveEnd(); this.unbindMoveEnd = null; }
    if (this.onResize) { window.removeEventListener('resize', this.onResize); this.onResize = null; }
  };

  /* 替换照片列表：内容没变只重算聚类，变了就整体重建标记。 */
  ClusterView.prototype.setPhotos = function (photos) {
    photos = photos || [];
    if (samePhotos(this.photos, photos)) { this.update(); return; }
    this.destroy();
    this.photos = photos;
    this.init();
  };

  ClusterView.prototype.update = function () {
    var self = this;
    var positions = this.photos.map(function (p) {
      if (!validLatLng(p.lat, p.lon)) return null;
      var pt = self.adapter.toPixel(p.lat, p.lon);
      return pt ? { x: pt.x, y: pt.y } : null;
    });

    var clusters = [];

    clusterByPixel(positions, this.gap).forEach(function (idxs) {
      var cx = 0, cy = 0, count = 0;
      idxs.forEach(function (i) {
        var pt = positions[i];
        if (!pt) return;
        cx += pt.x; cy += pt.y; count++;
      });
      if (count) { cx /= count; cy /= count; }

      var rep = idxs[0];
      var best = Infinity;
      idxs.forEach(function (i) {
        var pt = positions[i];
        if (!pt) return;
        var d = Math.hypot(pt.x - cx, pt.y - cy);
        if (d < best) { best = d; rep = i; }
      });

      var centerLat = self.photos[rep].lat;
      var centerLon = self.photos[rep].lon;
      if (count > 1) {
        var ll = self.adapter.fromPixel(cx, cy);
        if (ll) { centerLat = ll.lat; centerLon = ll.lon; }
      }

      /* 放得够大时，把「挤在同一小块地方」的少数几张拆成一圈单独显示，
         这样每张都能单独点开、单独拖动；照片太多时拆开反而没法看，仍按整体处理。 */
      var zoom = self.adapter.getZoom ? self.adapter.getZoom() : 0;
      var spider = (
        idxs.length > 1 &&
        idxs.length <= SPIDER_MAX &&
        zoom >= SPIDER_ZOOM
      );

      if (spider) {
        var n = idxs.length;
        var radius = Math.max(72, (n * 76) / (2 * Math.PI));
        idxs.forEach(function (i, k) {
          var angle = (2 * Math.PI * k) / n - Math.PI / 2;
          var point = self.adapter.fromPixel(
            cx + radius * Math.cos(angle),
            cy + radius * Math.sin(angle)
          );
          if (!point) return;
          /* 散开的成员位置是算出来的，不在 positions 里，
             得单独跟视口比一次。 */
          if (self.lazy && !self.inViewport({ x: cx + radius * Math.cos(angle),
                                              y: cy + radius * Math.sin(angle) })) {
            self.recycleMarker(i);
            return;
          }
          var handle = self.getMarker(i);
          if (!handle) return;
          self.adapter.setMarkerPosition(handle, point.lat, point.lon);
          self.adapter.setMarkerVisible(handle, true);
          if (self.adapter.setMarkerDraggable) {
            self.adapter.setMarkerDraggable(
              handle,
              !!self.onDrag,
              self.onDrag ? (function (index) {
                return function (drop) { self.onDrag(index, drop); };
              })(i) : null
            );
          }
        });
      } else {
        idxs.forEach(function (i) {
          if (i !== rep) {
            /* 簇里的其他成员不单独画。标记已存在就藏起来，
               顺带把懒加载下没必要留的标记回收掉。 */
            if (self.markers[i]) {
              self.adapter.setMarkerVisible(self.markers[i], false);
              if (self.lazy) self.recycleMarker(i);
            }
            return;
          }
          /* 代表标记：簇中心在视口外就不画 */
          if (self.lazy && !self.inViewport({ x: cx, y: cy })) {
            self.recycleMarker(i);
            return;
          }
          var handle = self.getMarker(i);
          if (!handle) return;
          self.adapter.setMarkerPosition(handle, centerLat, centerLon);
          self.adapter.setMarkerVisible(handle, true);

          /* 只有「一张照片独占一个标记」时才能拖：
             聚类代表标记代表好几张，拖它该移到哪张说不清。 */
          if (self.adapter.setMarkerDraggable) {
            var single = idxs.length === 1 && !!self.onDrag;
            self.adapter.setMarkerDraggable(
              handle,
              single,
              single ? function (point) { self.onDrag(rep, point); } : null
            );
          }
        });
      }

      clusters.push({
        indices: idxs,
        rep: rep,
        size: idxs.length,
        centerLat: centerLat,
        centerLon: centerLon,
        spidered: !!spider
      });
    });

    this.clusters = clusters;

    this.syncBadges();
  };

  /* 角标跟随地图移动：用簇中心的经纬度重新换算当前像素，
     避免用缩放时算出的旧像素坐标（平移后会偏移）。 */
  ClusterView.prototype.syncBadges = function () {
    var self = this;
    var rect = this.adapter.container.getBoundingClientRect();
    var used = 0;

    this.clusters.forEach(function (c) {
      if (c.size < 2 || c.spidered) return;
      /* 懒加载下代表标记还没建出来（或已被回收）时绝不单画数字角标 */
      if (self.lazy && !self.markers[c.rep]) return;
      var pt = self.adapter.toPixel(c.centerLat, c.centerLon);
      if (!pt) return;
      /* 视口外的簇不显示角标 */
      if (self.lazy && !self.inViewport(pt)) return;

      var badge = self.badges[used];
      if (!badge) {
        badge = document.createElement('div');
        badge.className = 'pm-badge';
        self.layer.appendChild(badge);
        self.badges.push(badge);
      }
      badge.textContent = String(c.size);
      badge.style.display = 'block';
      badge.style.left = (rect.left + pt.x + 20) + 'px';
      badge.style.top = (rect.top + pt.y + 20) + 'px';
      used++;
    });

    for (var i = used; i < this.badges.length; i++) this.badges[i].style.display = 'none';
  };

  ClusterView.prototype.select = function (photoIndex) {
    var cluster = this.clusterOf(photoIndex);
    /* 散开的簇（放大后围成一圈）：点哪张就从哪张开始看，上一张/下一张只在这一圈里循环。
       第三参 scoped 告诉模板：直接开灯箱、把照片集限定为本簇，不要弹胶卷。 */
    if (cluster.spidered) {
      this.onSelect(photoIndex, cluster.indices, true);
      return;
    }
    this.onSelect(photoIndex, cluster.indices);
  };

  /* 反查某张照片属于哪个簇。找不到就当成「自己一个」的单张簇。
     模板的右键菜单靠它判断「这是簇还是单张」，好决定要不要给「导出此簇」。 */
  ClusterView.prototype.clusterOf = function (photoIndex) {
    var found = null;
    this.clusters.forEach(function (c) {
      if (!found && c.indices.indexOf(photoIndex) !== -1) found = c;
    });
    if (!found) return { indices: [photoIndex], size: 1, rep: photoIndex };
    return found;
  };

  /* 待确认定位的照片：位置还没定下来，先按推断出的候选位置显示，
     角标是个「?」，提醒用户这里只是猜测。
     这些标记不参与聚类——位置本来就不确定，聚在一起没有意义。 */
  function PendingView(photos, adapter, options) {
    options = options || {};
    this.photos = photos || [];
    this.adapter = adapter;
    this.onSelect = options.onSelect || function () {};
    /* 右键待确认标记：菜单里给的是「定位到这里…」而不是「改动位置」 */
    this.onMarkerContext = options.onMarkerContext || null;
    this.markers = [];
    this.badges = [];
    this.init();
  }

  PendingView.prototype.init = function () {
    var self = this;

    this.layer = document.createElement('div');
    this.layer.className = 'pm-cluster-layer';
    document.body.appendChild(this.layer);

    /* 没有候选位置的照片画不出标记（位置是空的），
       用 null 占位保持下标与 photos 一一对应。 */
    this.markers = [];
    this.photos.forEach(function (p, i) {
      var point = p.candidate;
      if (!point || !validLatLng(point.lat, point.lon)) {
        self.markers.push(null);
        return;
      }
      /* 待确认的「?」标记压在已定位照片下面：
         同一位置有真有假时，点击优先给已定位的那张 */
      var handle = self.adapter.createMarker(
        point.lat, point.lon, p, function () { self.select(i); }, -1000,
        self.onMarkerContext
          ? (function (index) {
              return function (cx, cy) { self.onMarkerContext(index, cx, cy); };
            })(i)
          : null
      );
      self.markers.push(handle);
    });

    this.unbindMove = this.adapter.onMove(function () { self.syncBadges(); }) || null;
    this.syncBadges();
  };

  PendingView.prototype.syncBadges = function () {
    var self = this;
    var rect = this.adapter.container.getBoundingClientRect();
    var used = 0;

    this.photos.forEach(function (p) {
      var point = p.candidate;
      if (!point || !validLatLng(point.lat, point.lon)) return;
      var pt = self.adapter.toPixel(point.lat, point.lon);
      if (!pt) return;

      var badge = self.badges[used];
      if (!badge) {
        badge = document.createElement('div');
        badge.className = 'pm-badge pm-pending-badge';
        badge.textContent = '?';
        badge.title = '位置待确认';
        self.layer.appendChild(badge);
        self.badges.push(badge);
      }
      badge.style.display = 'block';
      badge.style.left = (rect.left + pt.x + 20) + 'px';
      badge.style.top = (rect.top + pt.y + 20) + 'px';
      used++;
    });

    for (var i = used; i < this.badges.length; i++) this.badges[i].style.display = 'none';
  };

  PendingView.prototype.select = function (photoIndex) {
    this.onSelect(photoIndex, this.photos[photoIndex]);
  };

  PendingView.prototype.destroy = function () {
    var self = this;
    this.markers.forEach(function (handle) {
      if (handle && self.adapter.removeMarker) self.adapter.removeMarker(handle);
    });
    this.markers = [];
    this.badges = [];
    if (this.layer && this.layer.parentNode) this.layer.parentNode.removeChild(this.layer);
    this.layer = null;
    if (this.unbindMove) { this.unbindMove(); this.unbindMove = null; }
  };

  PendingView.prototype.setPhotos = function (photos) {
    photos = photos || [];
    var same = photos.length === this.photos.length;
    if (same) {
      for (var i = 0; i < photos.length; i++) {
        var a = photos[i].candidate;
        var b = this.photos[i].candidate;
        var aLat = a ? a.lat : null;
        var bLat = b ? b.lat : null;
        if (photoKey(photos[i]) !== photoKey(this.photos[i]) || aLat !== bLat) {
          same = false;
          break;
        }
      }
    }
    if (same) { this.syncBadges(); return; }
    this.destroy();
    this.photos = photos;
    this.init();
  };

  /* 胶卷：底部横向排列某一簇的全部缩略图，点其中一张打开灯箱。 */
  function Filmstrip(photos, options) {
    options = options || {};
    this.photos = photos || [];
    this.onPick = options.onPick || function () {};
    this.onClose = options.onClose || function () {};
    /* 改这个库的能力（只有 serve 模式给）：多选移动 / 导入 / 删除。
       静态导出没有写盘的通路，三个回调都不给，工具栏整条不显示。 */
    this.onMoveSelected = options.onMoveSelected || null;
    this.onAddPhotos = options.onAddPhotos || null;
    this.onTrashSelected = options.onTrashSelected || null;
    /* 「返回」：把地图移回这一簇所在的位置 */
    this.onReturn = options.onReturn || null;
    this.canEdit = !!options.canEdit &&
      !!(this.onMoveSelected || this.onAddPhotos || this.onTrashSelected);
    this.indices = [];
    this.rendered = [];
    this.keys = [];
    this.selecting = false;
    this.selected = {};
    this.build();
    this.bind();
  }

  Filmstrip.prototype.build = function () {
    var root = document.createElement('div');
    root.className = 'pm-strip';
    /* 「改变位置」和「删除」是两个入口、同一个勾选态：点任一个进去，
       进去之后两个动作按钮同时出现，用户点哪个就执行哪个。
       不为删除单独做一套勾选逻辑。 */
    var entries = [];
    if (this.canEdit) {
      if (this.onMoveSelected) {
        entries.push('<button type="button" class="pm-strip-btn pm-strip-move">移位</button>');
      }
      if (this.onAddPhotos) {
        entries.push('<button type="button" class="pm-strip-btn pm-strip-add">添加</button>');
      }
      if (this.onTrashSelected) {
        entries.push('<button type="button" class="pm-strip-btn pm-strip-del">删除</button>');
      }
    }
    var bar = entries.length ? [
      '<div class="pm-strip-bar">',
      '  <span class="pm-strip-info"></span>',
      entries.join(''),
      '  <button type="button" class="pm-strip-btn pm-strip-all" hidden>全选</button>',
      '  <button type="button" class="pm-strip-btn pm-strip-apply" hidden>移位</button>',
      '  <button type="button" class="pm-strip-btn pm-strip-trash pm-strip-danger" hidden>删除</button>',
      '  <button type="button" class="pm-strip-btn pm-strip-cancel" hidden>取消</button>',
      '  <button type="button" class="pm-strip-btn pm-strip-return">返回</button>',
      '</div>'
    ].join('') : '';
    root.innerHTML = [
      '<button type="button" class="pm-strip-close" title="关闭">×</button>',
      bar,
      '<div class="pm-strip-track"></div>'
    ].join('');
    document.body.appendChild(root);
    this.el = root;
    this.track = root.querySelector('.pm-strip-track');
    this.info = root.querySelector('.pm-strip-info');
    this.moveBtn = root.querySelector('.pm-strip-move');
    this.addBtn = root.querySelector('.pm-strip-add');
    this.delBtn = root.querySelector('.pm-strip-del');
    this.allBtn = root.querySelector('.pm-strip-all');
    this.applyBtn = root.querySelector('.pm-strip-apply');
    this.trashBtn = root.querySelector('.pm-strip-trash');
    this.cancelBtn = root.querySelector('.pm-strip-cancel');
    this.returnBtn = root.querySelector('.pm-strip-return');
  };

  Filmstrip.prototype.bind = function () {
    var self = this;

    this.el.querySelector('.pm-strip-close').addEventListener('click', function () {
      self.close();
    });

    function on(node, handler) {
      if (node) node.addEventListener('click', handler);
    }
    on(this.moveBtn, function () { self.enterSelect(); });
    on(this.delBtn, function () { self.enterSelect(); });
    on(this.addBtn, function () { self.applyAdd(); });
    on(this.allBtn, function () { self.toggleAll(); });
    on(this.applyBtn, function () { self.applyMove(); });
    on(this.trashBtn, function () { self.applyTrash(); });
    on(this.cancelBtn, function () { self.exitSelect(); });
    on(this.returnBtn, function () { self.applyReturn(); });

    this.track.addEventListener('click', function (event) {
      var node = event.target;
      while (node && node !== self.track && !node.classList.contains('pm-strip-item')) {
        node = node.parentNode;
      }
      if (!node || node === self.track) return;
      var k = Number(node.dataset.index);
      /* 用 rendered（当前照片表里的真实下标）而不是打开时的旧下标：
         照片列表会随定位/轮询整体替换，旧下标早就漂了 */
      if (!isFinite(k) || self.rendered[k] === undefined) return;
      /* 选择态下点缩略图 = 勾选/取消；平时 = 打开灯箱 */
      if (self.selecting) { self.toggle(k); return; }
      self.onPick(k, self.rendered[k], self.rendered.slice());
    });

    /* 胶卷是横向排的：把鼠标滚轮的纵向滚动换成横向滚动，
       照片多到超出屏幕时不用去抓滚动条 */
    this.track.addEventListener('wheel', function (event) {
      if (!self.el.classList.contains('pm-open')) return;
      if (self.track.scrollWidth <= self.track.clientWidth + 1) return;
      var delta = Math.abs(event.deltaY) >= Math.abs(event.deltaX) ? event.deltaY : event.deltaX;
      if (!delta) return;
      event.preventDefault();
      self.track.scrollLeft += delta;
    }, { passive: false });

    document.addEventListener('keydown', function (event) {
      if (event.key !== 'Escape') return;
      if (event.__pmEscOwner && event.__pmEscOwner !== 'strip') return;
      if (!self.el.classList.contains('pm-open')) return;
      /* Esc 先退出选择态，再关胶卷 */
      if (self.selecting) { self.exitSelect(); return; }
      self.close();
    });
  };

  /* 胶卷里记的是照片的业务 key（serve 模式是服务端 key，静态导出退到 marker+坐标），
     不是数组下标——照片列表一换，下标就指向别的照片了。 */
  function stripKey(p) {
    return (p && (p.key || photoKey(p))) || '';
  }

  Filmstrip.prototype.open = function (indices) {
    var self = this;
    this.exitSelect();
    this.indices = indices || [];
    this.keys = this.indices
      .map(function (i) { return stripKey(self.photos[i]); })
      .filter(Boolean);
    this.render();
  };

  /* 按当前的 photos 重新定位每一项；找不到的（照片被删了）直接跳过 */
  Filmstrip.prototype.render = function () {
    var self = this;
    this.track.innerHTML = '';
    this.rendered = [];
    this.keys.forEach(function (key) {
      var index = self.photos.findIndex(function (p) { return stripKey(p) === key; });
      if (index < 0) return;
      var p = self.photos[index];
      var fig = document.createElement('figure');
      fig.className = 'pm-strip-item';
      fig.dataset.index = String(self.rendered.length);
      fig.dataset.key = key;
      fig.title = p.name || '';
      var img = document.createElement('img');
      img.loading = 'lazy';
      img.decoding = 'async';
      img.src = p.thumb || p.marker || '';
      img.alt = p.name || '';
      fig.appendChild(img);
      self.track.appendChild(fig);
      self.rendered.push(index);
    });
    /* 整簇照片都被删掉时别留一个空框在屏幕上 */
    if (!this.rendered.length) { this.close(); return; }
    this.el.classList.add('pm-open');
    this.syncSelection();
  };

  Filmstrip.prototype.close = function () {
    this.exitSelect();
    this.el.classList.remove('pm-open');
    this.onClose();
  };

  /* 更新胶卷引用的照片表；打开状态下要重画缩略图。 */
  Filmstrip.prototype.setPhotos = function (photos) {
    this.photos = photos || [];
    if (this.el.classList.contains('pm-open')) this.render();
  };

  /* -- 多选移动 --------------------------------------------------------- */

  Filmstrip.prototype.enterSelect = function () {
    this.selecting = true;
    this.selected = {};
    this.syncSelection();
  };

  Filmstrip.prototype.exitSelect = function () {
    if (!this.canEdit) return;
    this.selecting = false;
    this.selected = {};
    this.syncSelection();
  };

  Filmstrip.prototype.toggle = function (k) {
    if (this.selected[k]) delete this.selected[k];
    else this.selected[k] = true;
    this.syncSelection();
  };

  Filmstrip.prototype.toggleAll = function () {
    var self = this;
    var all = this.selectedCount() < this.rendered.length;
    this.selected = {};
    if (all) this.rendered.forEach(function (_, k) { self.selected[k] = true; });
    this.syncSelection();
  };

  Filmstrip.prototype.selectedCount = function () {
    var self = this;
    var count = 0;
    this.rendered.forEach(function (_, k) { if (self.selected[k]) count++; });
    return count;
  };

  Filmstrip.prototype.selectedIndices = function () {
    var self = this;
    var out = [];
    this.rendered.forEach(function (photoIndex, k) {
      if (self.selected[k]) out.push(photoIndex);
    });
    return out;
  };

  Filmstrip.prototype.syncSelection = function () {
    var self = this;
    if (!this.canEdit) return;
    var count = this.selectedCount();
    var total = this.rendered.length;
    var selecting = this.selecting;
    this.el.classList.toggle('pm-selecting', selecting);

    /* 按钮按回调是否存在生成，所以每个都可能为 null */
    function show(node, visible) { if (node) node.hidden = !visible; }
    show(this.moveBtn, !selecting);
    show(this.addBtn, !selecting);
    show(this.delBtn, !selecting);
    show(this.allBtn, selecting);
    show(this.applyBtn, selecting && !!this.onMoveSelected);
    show(this.trashBtn, selecting && !!this.onTrashSelected);
    show(this.cancelBtn, selecting);

    if (this.applyBtn) {
      this.applyBtn.disabled = count === 0;
      this.applyBtn.textContent = count ? '移动到所选（' + count + '）' : '移动到…';
    }
    if (this.trashBtn) {
      this.trashBtn.disabled = count === 0;
      this.trashBtn.textContent = count ? '删除所选（' + count + '）' : '删除所选';
    }
    if (this.allBtn) this.allBtn.textContent = count && count === total ? '取消全选' : '全选';
    if (this.info) {
      this.info.textContent = selecting ? '点缩略图勾选照片，再选下面的操作' : '';
    }
    Array.prototype.forEach.call(this.track.children, function (fig) {
      var k = Number(fig.dataset.index);
      fig.classList.toggle('pm-selected', !!self.selected[k]);
    });
  };

  /* 「+ 添加照片」不进勾选态：导入的目标是整簇的位置，跟勾选无关。
     传当前解析出的下标，模板据此算簇中心与所在文件夹。 */
  Filmstrip.prototype.applyAdd = function () {
    if (!this.onAddPhotos) return;
    this.onAddPhotos(this.rendered.slice());
  };

  Filmstrip.prototype.applyMove = function () {
    var indices = this.selectedIndices();
    if (!indices.length || !this.onMoveSelected) return;
    var handler = this.onMoveSelected;
    this.exitSelect();
    handler(indices);
  };

  Filmstrip.prototype.applyTrash = function () {
    var indices = this.selectedIndices();
    if (!indices.length || !this.onTrashSelected) return;
    var handler = this.onTrashSelected;
    this.exitSelect();
    handler(indices);
  };

  Filmstrip.prototype.applyReturn = function () {
    if (this.onReturn) this.onReturn();
  };

  /* 右键菜单：和角标、胶卷一样是 body 级 fixed DOM 层，
     三套地图共用，不依赖各家的 Popup / InfoWindow API（行为与 z-index 差异太大）。
     items = [{label, danger, disabled, onSelect}] */
  function ContextMenu(options) {
    options = options || {};
    this.onClose = options.onClose || function () {};
    this.bound = false;
    this.build();
  }

  ContextMenu.prototype.build = function () {
    var root = document.createElement('div');
    root.className = 'pm-menu';
    document.body.appendChild(root);
    this.el = root;
  };

  ContextMenu.prototype.isOpen = function () {
    return this.el.classList.contains('pm-open');
  };

  ContextMenu.prototype.open = function (clientX, clientY, items) {
    var self = this;
    this.close(true);
    this.el.innerHTML = '';
    (items || []).forEach(function (item) {
      var button = document.createElement('button');
      button.type = 'button';
      button.className = 'pm-menu-item' + (item.danger ? ' pm-menu-danger' : '');
      button.textContent = item.label || '';
      if (item.disabled) {
        button.disabled = true;
      } else {
        button.addEventListener('click', function () {
          self.close();
          if (item.onSelect) item.onSelect();
        });
      }
      self.el.appendChild(button);
    });
    /* 先显示再量尺寸：贴着视口右/下边缘时要翻回来，不能溢出屏幕 */
    this.el.classList.add('pm-open');
    var width = this.el.offsetWidth;
    var height = this.el.offsetHeight;
    this.el.style.left = Math.min(Math.max(8, clientX), window.innerWidth - width - 8) + 'px';
    this.el.style.top = Math.min(Math.max(8, clientY), window.innerHeight - height - 8) + 'px';
    this.bind();
  };

  ContextMenu.prototype.close = function (silent) {
    var wasOpen = this.isOpen();
    this.el.classList.remove('pm-open');
    this.unbind();
    if (wasOpen && !silent) this.onClose();
  };

  /* 关闭时机挂在 open/close 上，不常驻：菜单没开时不该拦任何事件 */
  ContextMenu.prototype.bind = function () {
    if (this.bound) return;
    var self = this;
    this.bound = true;
    this._onPointerDown = function (event) {
      if (self.el.contains(event.target)) return;
      self.close();
    };
    this._onKey = function (event) {
      if (event.key !== 'Escape') return;
      if (event.__pmEscOwner && event.__pmEscOwner !== 'menu') return;
      self.close();
    };
    this._onViewport = function () { self.close(); };
    document.addEventListener('pointerdown', this._onPointerDown, true);
    document.addEventListener('keydown', this._onKey);
    window.addEventListener('resize', this._onViewport);
    window.addEventListener('scroll', this._onViewport, true);
  };

  ContextMenu.prototype.unbind = function () {
    if (!this.bound) return;
    this.bound = false;
    document.removeEventListener('pointerdown', this._onPointerDown, true);
    document.removeEventListener('keydown', this._onKey);
    window.removeEventListener('resize', this._onViewport);
    window.removeEventListener('scroll', this._onViewport, true);
  };

  /* 一句话的轻提示：复制坐标这类操作需要反馈，但 alert() 会挡住地图 */
  var toastTimer = null;
  function toast(text) {
    var el = document.querySelector('.pm-toast');
    if (!el) {
      el = document.createElement('div');
      el.className = 'pm-toast';
      document.body.appendChild(el);
    }
    el.textContent = text;
    el.classList.add('pm-open');
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      el.classList.remove('pm-open');
      toastTimer = null;
    }, 1400);
  }

  /* ---------------------------------------------------------------- 视频缩略图
     视频没有 Pillow 能解的帧，只能借浏览器的解码器在页面里截首帧，
     传回服务端缓存（/api/thumb），之后就和照片的缩略图一样用。
     截不出来的（多半是 HEVC 编解码不支持）只记一次，不再反复下载。 */

  var VIDEO_PLACEHOLDER = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(
    '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">' +
    '<rect width="64" height="64" rx="10" fill="#1d242b" stroke="#4a5560" stroke-width="2"/>' +
    '<path d="M26 20l16 12-16 12z" fill="#c3c9d0"/></svg>'
  );
  var VIDEO_MAX_BYTES = 200 * 1024 * 1024;
  var VIDEO_FAILED_KEY = 'photonmap.videoThumbFailed';
  var VIDEO_TIMEOUT_MS = 15000;

  function videoFailedList() {
    try {
      var list = JSON.parse(localStorage.getItem(VIDEO_FAILED_KEY) || '[]');
      return Array.isArray(list) ? list : [];
    } catch (e) {
      return [];
    }
  }

  function rememberVideoFailure(key) {
    try {
      var list = videoFailedList();
      if (list.indexOf(key) < 0) {
        list.push(key);
        if (list.length > 500) list = list.slice(list.length - 500);
        localStorage.setItem(VIDEO_FAILED_KEY, JSON.stringify(list));
      }
    } catch (e) {}
  }

  /* photos 里只挑 kind==="video" 且还没有缩略图的；并发 2。
     onThumb(key, thumbUrl, markerUrl) 由页面负责替换所有该 key 的图片。 */
  /* 视频标记：不参与照片聚类（视频通常远少于照片），独立成一层，
     好在图层控件里单独开关。 */
  function VideoMarkers(photos, adapter, options) {
    options = options || {};
    this.adapter = adapter;
    this.onSelect = options.onSelect || function () {};
    this.onMarkerContext = options.onMarkerContext || null;
    this.photos = [];
    this.markers = [];
    this.setPhotos(photos || []);
  }

  VideoMarkers.prototype.setPhotos = function (photos) {
    var self = this;
    this.clear();
    this.photos = photos || [];
    this.photos.forEach(function (photo, index) {
      if (!validLatLng(photo.lat, photo.lon)) {
        self.markers.push(null);
        return;
      }
      var handle = self.adapter.createVideoMarker(
        photo.lat,
        photo.lon,
        photo,
        function () { self.onSelect(index, photo); },
        self.onMarkerContext
          ? (function (i) {
              return function (cx, cy) { self.onMarkerContext(i, cx, cy); };
            })(index)
          : null
      );
      self.markers.push(handle);
    });
  };

  VideoMarkers.prototype.clear = function () {
    var self = this;
    this.markers.forEach(function (handle) {
      if (handle && self.adapter.removeMarker) self.adapter.removeMarker(handle);
    });
    this.markers = [];
  };

  VideoMarkers.prototype.destroy = function () { this.clear(); };

  /* ------------------------------------------------------------------
   * 轨迹播放：按拍摄时间依次走过每一张照片
   *
   * 照片地图现在能看「有哪些照片在哪」，但看不出「这一趟是怎么走的」。
   * 播放模式把地图变成一个放映机：按时间顺序一张张推进，
   * 每张弹出来看一眼。
   *
   * 只用照片自带的数据（taken_at / lat / lon），不依赖服务端额外接口。
   */
  function TourPlayer(photos, adapter, options) {
    options = options || {};
    this.adapter = adapter;
    this.onShow = options.onShow || function () {};
    this.onStateChange = options.onStateChange || function () {};
    this.onFinish = options.onFinish || function () {};
    /* 每张停留多少毫秒 */
    this.interval = options.interval || 2200;
    this.zoom = options.zoom;
    this.photos = [];
    this.index = -1;
    this.timer = null;
    this.playing = false;
    this.setPhotos(photos || []);
  }

  /* 只收有坐标与拍摄时间的照片：没时间的排不出先后，没坐标的走不过去。 */
  TourPlayer.prototype.setPhotos = function (photos) {
    var self = this;
    this.photos = (photos || []).filter(function (p) {
      if (!validLatLng(p.lat, p.lon)) return false;
      if (!p.taken_at) return false;
      return true;
    }).sort(function (a, b) {
      /* taken_at 是 ISO 字符串，字典序就是时间序 */
      var ta = String(a.taken_at || '');
      var tb = String(b.taken_at || '');
      if (ta === tb) return 0;
      return ta < tb ? -1 : 1;
    });
    this.index = -1;
    this.emitState();
  };

  TourPlayer.prototype.count = function () { return this.photos.length; };

  TourPlayer.prototype.current = function () {
    if (this.index < 0 || this.index >= this.photos.length) return null;
    return this.photos[this.index];
  };

  TourPlayer.prototype.emitState = function () {
    this.onStateChange({
      playing: this.playing,
      index: this.index,
      count: this.photos.length,
      photo: this.current()
    });
  };

  TourPlayer.prototype.goto = function (index) {
    if (!this.photos.length) return null;
    var i = Math.max(0, Math.min(index, this.photos.length - 1));
    this.index = i;
    var photo = this.photos[i];
    if (this.adapter.panTo) {
      this.adapter.panTo(photo.lat, photo.lon, this.zoom);
    }
    this.onShow(photo, i, this.photos.length);
    this.emitState();
    return photo;
  };

  TourPlayer.prototype.next = function () {
    if (!this.photos.length) return null;
    if (this.index >= this.photos.length - 1) {
      this.pause();
      this.onFinish();
      return null;
    }
    return this.goto(this.index + 1);
  };

  TourPlayer.prototype.prev = function () {
    if (!this.photos.length) return null;
    return this.goto(Math.max(0, this.index - 1));
  };

  TourPlayer.prototype.play = function () {
    var self = this;
    if (!this.photos.length || this.playing) return;
    this.playing = true;
    /* 从头开始还是接着上次？已经在中间了就接着走 */
    if (this.index < 0 || this.index >= this.photos.length - 1) {
      this.goto(0);
    } else {
      this.goto(this.index + 1);
    }
    this.emitState();
    this.schedule();
  };

  TourPlayer.prototype.schedule = function () {
    var self = this;
    if (!this.playing) return;
    this.timer = setTimeout(function () {
      self.timer = null;
      self.next();
      self.schedule();
    }, this.interval);
  };

  TourPlayer.prototype.pause = function () {
    this.playing = false;
    if (this.timer) {
      clearTimeout(this.timer);
      this.timer = null;
    }
    this.emitState();
  };

  TourPlayer.prototype.toggle = function () {
    if (this.playing) this.pause();
    else this.play();
  };

  TourPlayer.prototype.destroy = function () {
    this.pause();
    this.photos = [];
    this.index = -1;
  };

  /* ------------------------------------------------------------------
   * 播放条：轨迹播放时的控制界面
   *
   * 与 TourPlayer 分开：播放器管「走到第几张」，播放条管「显示什么、
   * 用户按了哪个键」。两者通过回调连接。
   */
  function TourBar(player, options) {
    options = options || {};
    this.player = player;
    this.onOpenPhoto = options.onOpenPhoto || function () {};
    this.root = document.createElement('div');
    this.root.className = 'pm-tour';

    this.btnPrev = this.makeButton('‹', '上一张');
    this.btnPlay = this.makeButton('▶', '播放 / 暂停');
    this.btnNext = this.makeButton('›', '下一张');
    this.btnClose = this.makeButton('✕', '退出播放');

    this.photo = document.createElement('img');
    this.photo.className = 'pm-tour-photo';
    this.photo.alt = '';
    this.photo.loading = 'lazy';

    this.title = document.createElement('div');
    this.title.className = 'pm-tour-title';
    this.time = document.createElement('div');
    this.time.className = 'pm-tour-time';

    const info = document.createElement('div');
    info.className = 'pm-tour-info';
    info.appendChild(this.title);
    info.appendChild(this.time);

    this.count = document.createElement('div');
    this.count.className = 'pm-tour-count';

    this.progress = document.createElement('div');
    this.progress.className = 'pm-tour-progress';
    this.progressBar = document.createElement('div');
    this.progressBar.className = 'pm-tour-progress-bar';
    this.progress.appendChild(this.progressBar);

    this.root.appendChild(this.btnPrev);
    this.root.appendChild(this.btnPlay);
    this.root.appendChild(this.btnNext);
    this.root.appendChild(this.photo);
    this.root.appendChild(info);
    this.root.appendChild(this.progress);
    this.root.appendChild(this.count);
    this.root.appendChild(this.btnClose);

    document.body.appendChild(this.root);
    this.bind();
  }

  TourBar.prototype.makeButton = function (text, title) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'pm-tour-btn';
    button.textContent = text;
    button.title = title;
    return button;
  };

  TourBar.prototype.bind = function () {
    const self = this;
    this.btnPrev.addEventListener('click', function () { self.player.prev(); });
    this.btnNext.addEventListener('click', function () { self.player.next(); });
    this.btnPlay.addEventListener('click', function () { self.player.toggle(); });
    this.btnClose.addEventListener('click', function () { self.close(); });
    /* 点照片本身：打开大图 */
    this.photo.addEventListener('click', function () {
      const photo = self.player.current();
      if (photo) self.onOpenPhoto(photo);
    });
  };

  TourBar.prototype.open = function () {
    this.root.classList.add('pm-open');
  };

  TourBar.prototype.close = function () {
    this.root.classList.remove('pm-open');
  };

  /* 按播放器的状态刷新界面。 */
  TourBar.prototype.update = function (state) {
    const photo = state.photo;
    this.btnPlay.textContent = state.playing ? '❚❚' : '▶';
    this.btnPrev.disabled = !photo;
    this.btnNext.disabled = !photo;
    if (!photo) {
      this.title.textContent = '没有可播放的照片';
      this.time.textContent = '需要拍摄时间与坐标';
      this.count.textContent = '0 / 0';
      this.progressBar.style.width = '0%';
      this.photo.removeAttribute('src');
      return;
    }
    this.title.textContent = photo.title || photo.name || '';
    this.time.textContent = String(photo.taken_at || '').replace('T', ' ').slice(0, 19);
    this.count.textContent = (state.index + 1) + ' / ' + state.count;
    const ratio = state.count > 1 ? state.index / (state.count - 1) : 0;
    this.progressBar.style.width = Math.round(ratio * 100) + '%';
    const src = photo.thumb || photo.marker || '';
    if (src && this.photo.getAttribute('src') !== src) this.photo.setAttribute('src', src);
  };

  TourBar.prototype.destroy = function () {
    if (this.root && this.root.parentNode) this.root.parentNode.removeChild(this.root);
  };

  /* ------------------------------------------------------------------
   * 轨迹播放的公共接线
   *
   * 四个地图模板都要能播轨迹，逻辑却不该抄四遍。
   * 这里做成一个工厂：模板给适配器与打开大图的回调，
   * 拿回去一个「开始 / 停止」的控制对象，剩下的消息处理也一并接上。
   * ------------------------------------------------------------------ */
  function createTour(options) {
    options = options || {};
    const adapter = options.adapter;
    const onOpenPhoto = options.onOpenPhoto || function () {};

    let player = null;
    let bar = null;

    function ensure() {
      if (player) return player;
      player = new TourPlayer([], adapter, {
        zoom: options.zoom,
        interval: options.interval,
        onShow: function (photo, index, count) {
          if (bar) bar.update({ playing: player.playing, index: index, count: count, photo: photo });
        },
        onStateChange: function (state) {
          if (bar) bar.update(state);
        },
        onFinish: function () {
          /* 放完了就把条收起来，但保留最后一张的画面 */
          if (bar) bar.update({ playing: false, index: state_index(), count: player.count(), photo: player.current() });
        }
      });
      return player;
    }

    function state_index() {
      return player ? player.index : -1;
    }

    function start(photos) {
      const p = ensure();
      p.setPhotos(photos || []);
      if (!p.count()) return false;
      if (!bar) {
        bar = new TourBar(p, { onOpenPhoto: onOpenPhoto });
      }
      bar.open();
      p.play();
      return true;
    }

    function stop() {
      if (player) player.pause();
      if (bar) bar.close();
    }

    /* 时间轴滑块拖到某一张：不自动播放，只把地图移过去并显示那一帧。
       复用 start() 建好的播放器与播放条 —— 滑块只是把「自动往前走」
       换成「手动指定第几张」，底层仍是同一个 TourPlayer.goto()。 */
    function seek(photos, index) {
      const p = ensure();
      p.setPhotos(photos || []);
      if (!p.count()) return false;
      if (!bar) {
        bar = new TourBar(p, { onOpenPhoto: onOpenPhoto });
      }
      bar.open();
      p.pause();
      p.goto(index);
      return true;
    }

    function destroy() {
      if (player) player.destroy();
      if (bar) bar.destroy();
      player = null;
      bar = null;
    }

    /* 接上壳页面发来的指令 */
    window.addEventListener('message', function (event) {
      if (event.origin !== window.location.origin) return;
      const data = event.data;
      if (!data || !data.type) return;
      if (data.type === 'photonmap:tour-start') {
        start(data.photos || []);
      } else if (data.type === 'photonmap:tour-stop') {
        stop();
      } else if (data.type === 'photonmap:tour-seek') {
        seek(data.photos || [], Number(data.index) || 0);
      }
    });

    return {
      start: start, stop: stop, seek: seek, destroy: destroy,
      player: ensure, bar: function () { return bar; }
    };
  }

  function VideoThumb(photos, options) {
    options = options || {};
    this.session = options.session || '';
    this.onThumb = options.onThumb || function () {};
    this.maxConcurrent = options.maxConcurrent || 2;
    this.failed = videoFailedList();
    this.seen = {};
    this.queue = [];
    this.running = 0;
    this.setPhotos(photos || []);
  }

  VideoThumb.prototype.placeholder = function () { return VIDEO_PLACEHOLDER; };

  VideoThumb.prototype.setPhotos = function (photos) {
    var self = this;
    photos.forEach(function (p) {
      if (!p || p.kind !== 'video' || p.thumb) return;
      if (self.failed.indexOf(p.key) >= 0 || self.seen[p.key]) return;
      self.seen[p.key] = true;
      self.watch(p);
    });
  };

  /* 只截视口附近的视频：几百个视频同时预载会把磁盘和网络打满 */
  VideoThumb.prototype.watch = function (photo) {
    var self = this;
    var img = this.findThumb(photo.key);
    if (!window.IntersectionObserver || !img) {
      this.enqueue(photo);
      return;
    }
    var observer = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (!entry.isIntersecting) return;
        observer.disconnect();
        self.enqueue(photo);
      });
    }, { rootMargin: '200px' });
    observer.observe(img);
  };

  VideoThumb.prototype.findThumb = function (key) {
    var selector = 'img[data-pm-key="' +
      (window.CSS && CSS.escape ? CSS.escape(key) : key) + '"]';
    return document.querySelector(selector);
  };

  VideoThumb.prototype.enqueue = function (photo) {
    this.queue.push(photo);
    this.pump();
  };

  VideoThumb.prototype.pump = function () {
    var self = this;
    while (this.running < this.maxConcurrent && this.queue.length) {
      var photo = this.queue.shift();
      this.running++;
      this.extract(photo, function () {
        self.running--;
        self.pump();
      });
    }
  };

  VideoThumb.prototype.extract = function (photo, done) {
    var self = this;
    var finished = false;
    var video = document.createElement('video');
    var timer = null;
    function finish(ok) {
      if (finished) return;
      finished = true;
      if (timer) clearTimeout(timer);
      video.removeAttribute('src');
      try { video.load(); } catch (e) {}
      if (!ok) {
        rememberVideoFailure(photo.key);
        if (self.failed.indexOf(photo.key) < 0) self.failed.push(photo.key);
      }
      done();
    }
    if (!photo.media || (photo.size && photo.size > VIDEO_MAX_BYTES)) {
      finish(false);
      return;
    }
    video.muted = true;
    video.playsInline = true;
    video.preload = 'auto';
    video.addEventListener('error', function () { finish(false); });
    video.addEventListener('loadeddata', function () {
      try {
        var target = isFinite(video.duration) && video.duration > 0.2
          ? Math.min(0.1, video.duration / 2)
          : 0;
        if (target <= 0) { self.grab(video, photo, finish); return; }
        video.currentTime = target;
      } catch (e) { finish(false); }
    });
    video.addEventListener('seeked', function () { self.grab(video, photo, finish); });
    timer = setTimeout(function () { finish(false); }, VIDEO_TIMEOUT_MS);
    video.src = photo.media;
  };

  VideoThumb.prototype.grab = function (video, photo, finish) {
    var self = this;
    try {
      var w = video.videoWidth;
      var h = video.videoHeight;
      if (!w || !h) { finish(false); return; }
      var scale = Math.min(1, 640 / Math.max(w, h));
      var canvas = document.createElement('canvas');
      canvas.width = Math.max(1, Math.round(w * scale));
      canvas.height = Math.max(1, Math.round(h * scale));
      canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
      canvas.toBlob(function (blob) {
        if (!blob) { finish(false); return; }
        self.upload(photo.key, blob, finish);
      }, 'image/jpeg', 0.8);
    } catch (e) {
      finish(false);
    }
  };

  VideoThumb.prototype.upload = function (key, blob, finish) {
    var self = this;
    var reader = new FileReader();
    reader.onload = function () {
      var text = String(reader.result || '');
      var comma = text.indexOf(',');
      var data = comma >= 0 ? text.slice(comma + 1) : text;
      fetch('/api/thumb', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session: self.session, key: key, data: data })
      }).then(function (res) {
        if (!res.ok) throw new Error('HTTP ' + res.status);
        return res.json();
      }).then(function (body) {
        if (body && body.ok) {
          self.onThumb(key, body.thumb, body.marker);
          finish(true);
        } else {
          finish(false);
        }
      }).catch(function () { finish(false); });
    };
    reader.onerror = function () { finish(false); };
    reader.readAsDataURL(blob);
  };

  function Lightbox(photos, options) {
    options = options || {};
    this.allPhotos = photos || [];
    this.photos = this.allPhotos;
    this.index = 0;
    this.scale = 1;
    this.panX = 0;
    this.panY = 0;
    this.coordLabel = options.coordLabel || 'WGS-84';
    this.mapLabel = options.mapLabel || '';
    this.build();
    this.bind();
  }

  Lightbox.prototype.build = function () {
    var root = document.createElement('div');
    root.className = 'pm-backdrop';
    root.innerHTML = [
      '<div class="pm-stage"><img class="pm-full" alt="" />' +
      '<video class="pm-video" controls playsinline preload="metadata" hidden></video>' +
      '<div class="pm-video-error" hidden></div>' +
      '<button type="button" class="pm-live-btn" hidden>LIVE</button></div>',
      '<div class="pm-panel">',
      '  <div class="pm-info"></div>',
      '  <div class="pm-tools">',
      '    <button type="button" data-act="zoom-out" title="缩小">−</button>',
      '    <button type="button" data-act="zoom-in" title="放大">＋</button>',
      '    <button type="button" data-act="reset" title="还原">1:1</button>',
      '  </div>',
      '  <div class="pm-actions"></div>',
      '</div>',
      '<button type="button" class="pm-nav pm-prev" title="上一张">‹</button>',
      '<button type="button" class="pm-nav pm-next" title="下一张">›</button>',
      '<button type="button" class="pm-close" title="关闭">×</button>',
      '<div class="pm-counter"></div>'
    ].join('');
    document.body.appendChild(root);

    this.el = root;
    this.img = root.querySelector('.pm-full');
    this.video = root.querySelector('.pm-video');
    this.videoError = root.querySelector('.pm-video-error');
    this.liveBtn = root.querySelector('.pm-live-btn');
    this.info = root.querySelector('.pm-info');
    this.actions = root.querySelector('.pm-actions');
    this.counter = root.querySelector('.pm-counter');
  };

  Lightbox.prototype.bind = function () {
    var self = this;

    this.el.querySelector('.pm-close').addEventListener('click', function () { self.close(); });
    /* livp：静态图上的 LIVE 按钮，点了播放内嵌视频 */
    this.liveBtn.addEventListener('click', function (event) {
      event.stopPropagation();
      self.playLivp();
    });
    /* 视频编码不受支持时（常见于 HEVC），<video> 只会静默失败 */
    this.video.addEventListener('error', function () {
      if (!self.video.getAttribute('src')) return;
      self.showVideoError();
    });
    this.el.querySelector('.pm-prev').addEventListener('click', function () { self.step(-1); });
    this.el.querySelector('.pm-next').addEventListener('click', function () { self.step(1); });
    /* 点图片本身、点图片外的空白、点背景都算关闭；但拖拽平移之后那一下不算 */
    this.el.addEventListener('click', function (event) {
      if (self.movedPx > 3) { self.movedPx = 0; return; }
      var target = event.target;
      if (
        target === self.el ||
        target === self.img ||
        (target.classList && target.classList.contains('pm-stage'))
      ) {
        self.close();
      }
    });

    this.el.querySelector('.pm-tools').addEventListener('click', function (event) {
      var act = event.target.getAttribute('data-act');
      if (act === 'zoom-in') self.zoom(1.25);
      if (act === 'zoom-out') self.zoom(0.8);
      if (act === 'reset') { self.scale = 1; self.panX = 0; self.panY = 0; self.apply(); }
    });

    this.el.addEventListener('wheel', function (event) {
      if (!self.el.classList.contains('pm-open')) return;
      event.preventDefault();
      self.zoom(event.deltaY < 0 ? 1.15 : 1 / 1.15);
    }, { passive: false });

    this.stage = this.el.querySelector('.pm-stage');
    var dragging = false;
    var lastX = 0;
    var lastY = 0;
    this.stage.addEventListener('mousedown', function (event) {
      if (self.scale <= 1) return;
      dragging = true;
      self.movedPx = 0;
      lastX = event.clientX;
      lastY = event.clientY;
      self.stage.classList.add('pm-dragging');
    });
    window.addEventListener('mousemove', function (event) {
      if (!dragging) return;
      self.movedPx += Math.abs(event.clientX - lastX) + Math.abs(event.clientY - lastY);
      self.panX += event.clientX - lastX;
      self.panY += event.clientY - lastY;
      lastX = event.clientX;
      lastY = event.clientY;
      self.apply();
    });
    window.addEventListener('mouseup', function () {
      dragging = false;
      if (self.stage) self.stage.classList.remove('pm-dragging');
    });

    document.addEventListener('keydown', function (event) {
      if (!self.el.classList.contains('pm-open')) return;
      if (event.key === 'Escape') {
        if (event.__pmEscOwner && event.__pmEscOwner !== 'lightbox') return;
        self.close();
      }
      if (event.key === 'ArrowLeft') self.step(-1);
      if (event.key === 'ArrowRight') self.step(1);
      if (event.key === '+' || event.key === '=') self.zoom(1.25);
      if (event.key === '-') self.zoom(0.8);
    });
  };

  Lightbox.prototype.show = function (index) {
    if (!this.photos.length) return;
    this.index = (index + this.photos.length) % this.photos.length;
    var p = this.photos[this.index];

    this.resetVideo();
    if (p.kind === 'video') {
      this.img.hidden = true;
      this.img.removeAttribute('src');
      this.liveBtn.hidden = true;
      this.video.hidden = false;
      this.video.src = p.media || '';
      this.watchVideoSize();
      this.tryPlay();
    } else {
      this.img.hidden = false;
      this.img.src = p.full || p.thumb || '';
      this.img.alt = p.name || '';
      this.liveBtn.hidden = !p.livp_media;
    }
    this.scale = 1;
    this.panX = 0;
    this.panY = 0;
    this.movedPx = 0;
    this.apply();

    this.info.innerHTML = this.infoHtml(p);
    this.actions.innerHTML = this.actionsHtml(p);
    this.counter.textContent = (this.index + 1) + ' / ' + this.photos.length;
    this.el.classList.add('pm-open');
  };

  Lightbox.prototype.infoHtml = function (p) {
    var rows = [];
    function row(label, value) {
      if (value === undefined || value === null || value === '') return;
      rows.push('<div class="pm-kv"><span>' + esc(label) + '</span><b>' + esc(value) + '</b></div>');
    }
    row('拍摄时间', p.taken_at);
    row('坐标 · WGS-84', coordText(p.wgs_lat, p.wgs_lon));
    if (p.wgs_lat !== undefined && (p.lat !== p.wgs_lat || p.lon !== p.wgs_lon)) {
      row('坐标 · ' + this.mapLabel, coordText(p.lat, p.lon));
    }
    row('海拔', p.altitude === null || p.altitude === undefined ? '' : Number(p.altitude).toFixed(1) + ' m');
    row('文件名', p.name);
    return rows.join('');
  };

  Lightbox.prototype.actionsHtml = function (p) {
    var html = '';
    if (p.original) {
      html += '<a class="pm-btn" href="' + esc(p.original) + '" target="_blank" rel="noopener">打开本地原图</a>';
    }
    return html;
  };

  Lightbox.prototype.step = function (delta) {
    this.show(this.index + delta);
  };

  Lightbox.prototype.zoom = function (factor) {
    var next = this.scale * factor;
    if (next < 1) next = 1;
    if (next > 6) next = 6;
    this.scale = next;
    if (this.scale === 1) {
      this.panX = 0;
      this.panY = 0;
    }
    this.apply();
  };

  Lightbox.prototype.apply = function () {
    this.img.style.transform =
      'translate(' + this.panX + 'px,' + this.panY + 'px) scale(' + this.scale + ')';
    this.img.classList.toggle('pm-zoomed', this.scale > 1);
  };

  Lightbox.prototype.close = function () {
    this.resetVideo();
    this.el.classList.remove('pm-open');
  };

  /* 切到别的照片或关闭灯箱时，把播放器停掉并清空 src，别让它在后台继续解码 */
  Lightbox.prototype.resetVideo = function () {
    if (!this.video) return;
    try { this.video.pause(); } catch (e) {}
    this.video.removeAttribute('src');
    try { this.video.load(); } catch (e) {}
    this.video.hidden = true;
    this.videoError.hidden = true;
  };

  /* 打开视频（或 livp 的 LIVE）后直接播，不用再点播放键。
     浏览器可能因自动播放策略拒绝（非用户手势时），忽略即可，用户仍可手动点。 */
  Lightbox.prototype.tryPlay = function () {
    var video = this.video;
    if (!video) return;
    var result = video.play();
    if (result && result.catch) result.catch(function () {});
  };

  /* livp：在灯箱里切换到内嵌视频；关掉灯箱再打开会回到静态图 */
  Lightbox.prototype.playLivp = function () {
    var p = this.photos[this.index];
    if (!p || !p.livp_media) return;
    this.resetVideo();
    this.img.hidden = true;
    this.liveBtn.hidden = true;
    this.video.hidden = false;
    this.video.src = p.livp_media;
    this.watchVideoSize();
    this.tryPlay();
  };

  Lightbox.prototype.showVideoError = function () {    var p = this.photos[this.index];
    this.video.hidden = true;
    this.videoError.hidden = false;
    /* 两种可能：浏览器不支持这个编码，或者服务端转码失败（缺 ffmpeg）。
       分不出来，所以两种都写上，别让用户以为是浏览器的问题。 */
    this.videoError.innerHTML = '视频播不出来（浏览器不支持该编码，或服务端转码失败），可 ' +
      '<a href="' + esc((p && p.media) || '') + '" target="_blank" rel="noopener">打开原文件</a>';
  };

  /* 不支持的编码不一定触发 error：浏览器会把时间轴走完，但 videoWidth 一直是 0，
     表现就是黑屏。所以元数据就绪后量一下画面尺寸，为 0 就当不支持。
     注意：HEVC 视频首次点开要等服务端转码几秒，这期间 readyState 还是 0，
     不能因此判成「不支持」——必须等真正拿到元数据（readyState >= 1）再判断。 */
  Lightbox.prototype.watchVideoSize = function () {
    var self = this;
    var video = this.video;
    if (!video) return;
    var checked = false;
    function check() {
      if (checked || !video.getAttribute('src')) return;
      if (video.readyState < 1) return;
      checked = true;
      if (video.videoWidth === 0) self.showVideoError();
    }
    video.addEventListener('loadedmetadata', check, { once: true });
    setTimeout(check, 2500);
  };

  /* 打开全局图集（侧边栏点击、单独一簇的照片）。 */
  Lightbox.prototype.open = function (index) {
    this.photos = this.allPhotos;
    this.show(index);
  };

  /* 打开某一簇的子集，页码与左右切换都只在簇内进行。 */
  Lightbox.prototype.setPhotos = function (photos, index) {
    this.photos = (photos && photos.length) ? photos : this.allPhotos;
    this.show(index || 0);
  };

  /* 更新完整图集（服务端照片列表变化时调用）。
     若当前正在看完整图集就同步刷新；正在看某一簇的子集时不动它。 */
  Lightbox.prototype.setAllPhotos = function (photos) {
    var showingAll = this.photos === this.allPhotos;
    this.allPhotos = photos || [];
    if (!showingAll) return;
    this.photos = this.allPhotos;
    if (!this.allPhotos.length) { this.close(); return; }
    if (this.el.classList.contains('pm-open')) this.show(this.index);
  };

  /* 侧边栏列表：只放缩略图和文件名，不显示坐标与时间。 */
  /* onEdit 给列表项加一个次级入口（比如「改位置」），静态导出不用它。 */
  function renderList(container, photos, onOpen, onEdit) {
    container.innerHTML = '';
    /* 先攒进文档片段，最后一次性挂上去。
       逐条 appendChild 会让浏览器每插一条就重排一次，
       几千张照片的列表能卡出明显停顿。 */
    var fragment = document.createDocumentFragment();
    photos.forEach(function (p, i) {
      var el = document.createElement('div');
      el.className = 'item';
      el.dataset.index = String(i);
      var thumbSrc = p.thumb || (p.kind === 'video' ? VIDEO_PLACEHOLDER : '');
      if (thumbSrc) {
        /* 用 DOM 而不是拼 HTML 字符串：省掉每条一次 HTML 解析，
           文本也顺带不用再转义。 */
        var img = document.createElement('img');
        /* loading 要在 src 之前设好，否则浏览器已经开始下载了 */
        img.loading = 'lazy';
        img.decoding = 'async';
        img.alt = '';
        img.dataset.pmKey = p.key || '';
        img.src = thumbSrc;
        el.appendChild(img);
      } else {
        var noimg = document.createElement('span');
        noimg.className = 'noimg';
        el.appendChild(noimg);
      }
      var nm = document.createElement('span');
      nm.className = 'nm';
      nm.textContent = p.name;
      el.appendChild(nm);
      /* 副本标记：同一张照片还有几份副本被折叠了。
         只在代表行上显示（副本行带 dup_of），用户知道东西没丢。 */
      if (p.dup_count > 0 && !p.dup_of) {
        var dupBadge = document.createElement('span');
        dupBadge.className = 'dup-badge';
        dupBadge.textContent = '+' + p.dup_count;
        dupBadge.title = '还有 ' + p.dup_count + ' 份重复（同一张照片的不同副本）';
        el.appendChild(dupBadge);
      }
      el.addEventListener('click', function () {
        Array.prototype.forEach.call(container.children, function (child) {
          child.classList.toggle('active', child === el);
        });
        if (onOpen) onOpen(i);
      });
      if (onEdit) {
        var button = document.createElement('button');
        button.type = 'button';
        button.className = 'pm-edit';
        button.textContent = '改位置';
        button.title = '修改这张照片的位置';
        button.addEventListener('click', function (event) {
          event.stopPropagation();
          onEdit(i, p);
        });
        el.appendChild(button);
      }
      fragment.appendChild(el);
    });
    container.appendChild(fragment);
  }

  function highlight(container, index) {
    Array.prototype.forEach.call(container.children, function (child) {
      child.classList.toggle('active', Number(child.dataset.index) === index);
    });
  }

  /* 不同的坐标点数量：全挤在一个点时按固定缩放级别展示，
     否则 fitBounds 会把地图缩到街道级别。 */
  function coordCount(photos) {
    var seen = {};
    (photos || []).forEach(function (p) {
      seen[num(p.lat, 6) + '|' + num(p.lon, 6)] = true;
    });
    return Object.keys(seen).length;
  }

  /* ---------------------------------------------------------------- 视野范围（抗离群）
     为什么需要它：fitAll 原来直接用全部照片的极值定视野。
     一张坏 EXIF 坐标就能把整张地图拉到天涯海角 —— 实测有 989 张
     南极坐标的照片，把地图压到 zoom 1、中心落在南纬 45 度，
     国内的照片一张都看不见。

     判据是「绝对距离」而不是「百分之几」：离群坐标的问题是离得太远
     （真实数据里的南极点离中位数 12000 公里），而正常照片之间的
     差异只有几公里（实测 86 张夹具里最远的只差 4.9 公里）。
     按比例剔除会把这种正常差异也当成离群点剔掉。

     做法：以坐标中位数为中心，剔除距离超过 outlierKm 的点，
     迭代几轮直到不再收缩。被剔掉的点仍然正常显示在地图上
     （只是不参与决定视野）。 */
  function robustLatLngBounds(photos, options) {
    options = options || {};
    /* 离群阈值（公里）：超过这个距离的点不参与定视野 */
    var outlierKm = options.outlierKm === undefined ? 200 : options.outlierKm;
    var rounds = options.rounds === undefined ? 6 : options.rounds;
    var pts = (photos || []).filter(function (p) {
      return p && validLatLng(p.lat, p.lon);
    });
    if (!pts.length) return null;

    function medianOf(values) {
      var sorted = values.slice().sort(function (a, b) { return a - b; });
      var mid = sorted.length >> 1;
      return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
    }

    function boxOf(list) {
      var minLat = Infinity, minLon = Infinity, maxLat = -Infinity, maxLon = -Infinity;
      list.forEach(function (p) {
        if (p.lat < minLat) minLat = p.lat;
        if (p.lat > maxLat) maxLat = p.lat;
        if (p.lon < minLon) minLon = p.lon;
        if (p.lon > maxLon) maxLon = p.lon;
      });
      return { minLat: minLat, minLon: minLon, maxLat: maxLat, maxLon: maxLon };
    }

    var current = pts;
    for (var i = 0; i < rounds; i++) {
      var mLat = medianOf(current.map(function (p) { return p.lat; }));
      var mLon = medianOf(current.map(function (p) { return p.lon; }));
      /* 经度要按 cos(纬度) 缩放，不然高纬度的地方经度差被严重低估 */
      var scale = Math.abs(Math.cos((mLat * Math.PI) / 180));
      if (!isFinite(scale) || scale < 0.01) scale = 0.01;
      /* 纬度 1 度约 111 公里 */
      var keep = current.filter(function (p) {
        var dLat = (p.lat - mLat) * 111;
        var dLon = (p.lon - mLon) * scale * 111;
        return Math.sqrt(dLat * dLat + dLon * dLon) <= outlierKm;
      });
      /* 全被剔光（中位数本身就在远处）时保留原来的，别把范围清空 */
      if (!keep.length) break;
      if (keep.length === current.length) break;
      current = keep;
    }
    var out = boxOf(current);
    out.count = current.length;
    out.total = pts.length;
    out.trimmed = pts.length - current.length;
    return out;
  }

  /* ---------------------------------------------------------------- 坐标换算
     与 photonmap/coords.py 是同一套算法、常量也逐字对齐。
     服务端一律给 WGS-84，要画到国内底图上时在这里换算一次。
     （以前 shell.html 里另有一份副本，两份实现迟早会漂移，收到这里统一。） */
  var GCJ_A = 6378245.0;
  var GCJ_EE = 0.00669342162296594323;
  var CN_LON = [72.004, 137.8347];
  var CN_LAT = [0.8293, 55.8271];

  function outOfChina(lat, lon) {
    return !(lon >= CN_LON[0] && lon <= CN_LON[1] && lat >= CN_LAT[0] && lat <= CN_LAT[1]);
  }

  function transformLat(x, y) {
    var ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * Math.sqrt(Math.abs(x));
    ret += (20.0 * Math.sin(6.0 * x * Math.PI) + 20.0 * Math.sin(2.0 * x * Math.PI)) * 2.0 / 3.0;
    ret += (20.0 * Math.sin(y * Math.PI) + 40.0 * Math.sin(y / 3.0 * Math.PI)) * 2.0 / 3.0;
    ret += (160.0 * Math.sin(y / 12.0 * Math.PI) + 320 * Math.sin(y * Math.PI / 30.0)) * 2.0 / 3.0;
    return ret;
  }

  function transformLon(x, y) {
    var ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * Math.sqrt(Math.abs(x));
    ret += (20.0 * Math.sin(6.0 * x * Math.PI) + 20.0 * Math.sin(2.0 * x * Math.PI)) * 2.0 / 3.0;
    ret += (20.0 * Math.sin(y * Math.PI) + 40.0 * Math.sin(y / 3.0 * Math.PI)) * 2.0 / 3.0;
    ret += (150.0 * Math.sin(x / 12.0 * Math.PI) + 300.0 * Math.sin(x / 30.0 * Math.PI)) * 2.0 / 3.0;
    return ret;
  }

  function wgs84ToGcj02(lat, lon) {
    if (outOfChina(lat, lon)) return { lat: lat, lon: lon };
    var dLat = transformLat(lon - 105.0, lat - 35.0);
    var dLon = transformLon(lon - 105.0, lat - 35.0);
    var radLat = lat / 180.0 * Math.PI;
    var magic = 1 - GCJ_EE * Math.pow(Math.sin(radLat), 2);
    var sqrtMagic = Math.sqrt(magic);
    dLat = (dLat * 180.0) / ((GCJ_A * (1 - GCJ_EE)) / (magic * sqrtMagic) * Math.PI);
    dLon = (dLon * 180.0) / (GCJ_A / sqrtMagic * Math.cos(radLat) * Math.PI);
    return { lat: lat + dLat, lon: lon + dLon };
  }

  function gcj02ToWgs84(lat, lon) {
    if (outOfChina(lat, lon)) return { lat: lat, lon: lon };
    var wlat = lat, wlon = lon;
    for (var i = 0; i < 30; i++) {
      var g = wgs84ToGcj02(wlat, wlon);
      var dLat = g.lat - lat;
      var dLon = g.lon - lon;
      if (Math.abs(dLat) < 1e-9 && Math.abs(dLon) < 1e-9) break;
      wlat -= dLat;
      wlon -= dLon;
    }
    return { lat: wlat, lon: wlon };
  }

  function gcj02ToBd09(lat, lon) {
    if (outOfChina(lat, lon)) return { lat: lat, lon: lon };
    var z = Math.sqrt(lat * lat + lon * lon) + 0.00002 * Math.sin(lat * Math.PI * 3000.0 / 180.0);
    var theta = Math.atan2(lat, lon) + 0.000003 * Math.cos(lon * Math.PI * 3000.0 / 180.0);
    return { lat: z * Math.sin(theta) + 0.006, lon: z * Math.cos(theta) + 0.0065 };
  }

  function bd09ToGcj02(lat, lon) {
    if (outOfChina(lat, lon)) return { lat: lat, lon: lon };
    var x = lon - 0.0065;
    var y = lat - 0.006;
    var z = Math.sqrt(x * x + y * y) - 0.00002 * Math.sin(y * Math.PI * 3000.0 / 180.0);
    var theta = Math.atan2(y, x) - 0.000003 * Math.cos(x * Math.PI * 3000.0 / 180.0);
    return { lat: z * Math.sin(theta), lon: z * Math.cos(theta) };
  }

  /* 统一的换算入口。source 省略时按 WGS-84 解释。 */
  function convertCoord(lat, lon, target, source) {
    target = (target || 'wgs84').toLowerCase();
    source = (source || 'wgs84').toLowerCase();
    if (source === target) return { lat: lat, lon: lon };
    if (source === 'wgs84' && target === 'gcj02') return wgs84ToGcj02(lat, lon);
    if (source === 'gcj02' && target === 'wgs84') return gcj02ToWgs84(lat, lon);
    if (source === 'gcj02' && target === 'bd09') return gcj02ToBd09(lat, lon);
    if (source === 'bd09' && target === 'gcj02') return bd09ToGcj02(lat, lon);
    if (source === 'wgs84' && target === 'bd09') {
      var g2 = wgs84ToGcj02(lat, lon);
      return gcj02ToBd09(g2.lat, g2.lon);
    }
    if (source === 'bd09' && target === 'wgs84') {
      var g = bd09ToGcj02(lat, lon);
      return gcj02ToWgs84(g.lat, g.lon);
    }
    return { lat: lat, lon: lon };
  }

  /* ---------------------------------------------------------------- 热力图
     照片密度热力层：四个引擎共用一份实现，走 adapter.toPixel 投影，
     自建 canvas 叠在地图上，不依赖任何第三方热力库（导出页完全离线可用）。
     纯函数 heatDensity / heatColor 不碰 DOM，node 侧可直接单测。 */
  var HEAT_STOPS = [
    [0.00, 0, 0, 255, 0],
    [0.25, 0, 255, 255, 90],
    [0.50, 0, 255, 60, 160],
    [0.75, 255, 220, 0, 220],
    [1.00, 255, 40, 0, 255]
  ];

  /* 值 → RGBA：在色标之间线性插值。value 约定已归一化到 [0, 1]。 */
  function heatColor(value, stops) {
    stops = stops || HEAT_STOPS;
    var v = isFinite(value) ? Math.max(0, Math.min(1, value)) : 0;
    var i = 0;
    while (i < stops.length - 2 && v > stops[i + 1][0]) i++;
    var lo = stops[i];
    var hi = stops[i + 1];
    var span = hi[0] - lo[0];
    var t = span > 0 ? (v - lo[0]) / span : 0;
    return {
      r: Math.round(lo[1] + (hi[1] - lo[1]) * t),
      g: Math.round(lo[2] + (hi[2] - lo[2]) * t),
      b: Math.round(lo[3] + (hi[3] - lo[3]) * t),
      a: Math.round(lo[4] + (hi[4] - lo[4]) * t)
    };
  }

  /* 核密度：把点画到 cell×cell 的灰度网格（半径 radius，高斯衰减），
     返回归一化到 [0,1] 的 Float32Array。点用视口像素坐标 {x, y}。 */
  function heatDensity(points, width, height, cell, radius) {
    var cols = Math.max(1, Math.ceil(width / cell));
    var rows = Math.max(1, Math.ceil(height / cell));
    var field = new Float32Array(cols * rows);
    var r = radius > 0 ? radius : cell * 4;
    var i, j;
    for (i = 0; i < points.length; i++) {
      var p = points[i];
      if (!p || !isFinite(p.x) || !isFinite(p.y)) continue;
      var cx = Math.floor(p.x / cell);
      var cy = Math.floor(p.y / cell);
      var reach = Math.ceil(r / cell);
      for (var dy = -reach; dy <= reach; dy++) {
        var gy = cy + dy;
        if (gy < 0 || gy >= rows) continue;
        for (var dx = -reach; dx <= reach; dx++) {
          var gx = cx + dx;
          if (gx < 0 || gx >= cols) continue;
          var px = (gx + 0.5) * cell;
          var py = (gy + 0.5) * cell;
          var d2 = (px - p.x) * (px - p.x) + (py - p.y) * (py - p.y);
          if (d2 > r * r) continue;
          field[gy * cols + gx] += Math.exp(-d2 / (2 * (r / 2) * (r / 2)));
        }
      }
    }
    var max = 0;
    for (j = 0; j < field.length; j++) if (field[j] > max) max = field[j];
    if (max > 0) for (j = 0; j < field.length; j++) field[j] /= max;
    return { cols: cols, rows: rows, cell: cell, values: field };
  }

  /* 把密度网格着色到 canvas：先放大到画布尺寸再逐像素上色。
     imageData 抽象成 {data, width, height} 便于 node 测试注入桩。 */
  function heatPaint(grid, imageData, stops) {
    var data = imageData.data;
    var w = imageData.width;
    var h = imageData.height;
    for (var y = 0; y < h; y++) {
      var gy = Math.min(grid.rows - 1, Math.floor(y / grid.cell));
      for (var x = 0; x < w; x++) {
        var gx = Math.min(grid.cols - 1, Math.floor(x / grid.cell));
        var v = grid.values[gy * grid.cols + gx];
        var c = heatColor(v, stops);
        var idx = (y * w + x) * 4;
        data[idx] = c.r;
        data[idx + 1] = c.g;
        data[idx + 2] = c.b;
        data[idx + 3] = v > 0.02 ? c.a : 0;
      }
    }
    return imageData;
  }

  function Heatmap(container, adapter, getPhotos, options) {
    this.container = container;
    this.adapter = adapter;
    this.getPhotos = getPhotos;
    this.opts = options || {};
    this.cell = this.opts.cell || 8;
    this.radius = this.opts.radius || 28;
    this.canvas = null;
    this.button = null;
    this.visible = false;
    this._unbind = [];
    this._raf = 0;
  }

  Heatmap.prototype._ensureCanvas = function () {
    if (this.canvas) return;
    var canvas = document.createElement('canvas');
    canvas.className = 'pm-heatmap';
    canvas.style.position = 'absolute';
    canvas.style.left = '0';
    canvas.style.top = '0';
    canvas.style.pointerEvents = 'none';
    canvas.style.zIndex = '650';
    canvas.style.display = 'none';
    this.container.appendChild(canvas);
    this.canvas = canvas;
  };

  Heatmap.prototype.show = function () {
    this.visible = true;
    this._ensureCanvas();
    this.canvas.style.display = '';
    this.redraw();
  };

  Heatmap.prototype.hide = function () {
    this.visible = false;
    if (this.canvas) this.canvas.style.display = 'none';
  };

  Heatmap.prototype.toggle = function () {
    if (this.visible) this.hide(); else this.show();
    return this.visible;
  };

  Heatmap.prototype.redraw = function () {
    if (!this.visible || !this.canvas) return;
    var rect = this.container.getBoundingClientRect();
    var w = Math.max(1, Math.round(rect.width));
    var h = Math.max(1, Math.round(rect.height));
    var dpr = this.opts.dpr || 1;
    this.canvas.width = Math.round(w * dpr);
    this.canvas.height = Math.round(h * dpr);
    this.canvas.style.width = w + 'px';
    this.canvas.style.height = h + 'px';
    var ctx = this.canvas.getContext('2d');
    if (!ctx) return;
    var photos = this.getPhotos() || [];
    var points = [];
    for (var i = 0; i < photos.length; i++) {
      var p = photos[i];
      if (!p || !isFinite(p.lat) || !isFinite(p.lon)) continue;
      var pt = this.adapter.toPixel(p.lat, p.lon);
      if (pt && isFinite(pt.x) && isFinite(pt.y)) points.push(pt);
    }
    var grid = heatDensity(points, w, h, this.cell, this.radius);
    var image = ctx.createImageData(this.canvas.width, this.canvas.height);
    heatPaint(grid, image, this.opts.stops);
    ctx.putImageData(image, 0, 0);
  };

  /* 调度重绘：连续 move 事件合并到一帧，避免拖动时每次都算密度。 */
  Heatmap.prototype._schedule = function () {
    var self = this;
    if (!self.visible) return;
    if (self._raf && typeof cancelAnimationFrame === 'function') {
      cancelAnimationFrame(self._raf);
    }
    var run = function () { self._raf = 0; self.redraw(); };
    if (typeof requestAnimationFrame === 'function') self._raf = requestAnimationFrame(run);
    else self.redraw();
  };

  Heatmap.prototype.mount = function () {
    var self = this;
    this._ensureCanvas();
    var tools = this.container.querySelector('.pm-map-tools');
    if (!tools) {
      tools = document.createElement('div');
      tools.className = 'pm-map-tools';
      this.container.appendChild(tools);
    }
    var button = document.createElement('button');
    button.type = 'button';
    button.className = 'pm-tool';
    button.textContent = '热力';
    button.title = '显示照片密度热力图';
    button.addEventListener('click', function () {
      var on = self.toggle();
      button.classList.toggle('pm-tool-on', on);
      button.title = on ? '隐藏热力图' : '显示照片密度热力图';
    });
    tools.appendChild(button);
    this.button = button;

    if (typeof this.adapter.onZoomChange === 'function') {
      this._unbind.push(this.adapter.onZoomChange(function () { self._schedule(); }));
    }
    if (typeof this.adapter.onMove === 'function') {
      this._unbind.push(this.adapter.onMove(function () { self._schedule(); }));
    }
    return this;
  };

  Heatmap.prototype.destroy = function () {
    this.hide();
    var unbind;
    while (this._unbind.length) {
      unbind = this._unbind.pop();
      if (typeof unbind === 'function') unbind();
    }
    if (this.button && this.button.parentNode) this.button.parentNode.removeChild(this.button);
    if (this.canvas && this.canvas.parentNode) this.canvas.parentNode.removeChild(this.canvas);
    this.button = null;
    this.canvas = null;
  };

  function createHeatmap(container, adapter, getPhotos, options) {
    return new Heatmap(container, adapter, getPhotos, options).mount();
  }

  /* 合并而不是覆盖：geo_import.js 也往 PhotoMap 上挂东西，
     谁先加载都不能把对方的抹掉 */
  global.PhotoMap = Object.assign(global.PhotoMap || {}, {
    Heatmap: Heatmap,
    createHeatmap: createHeatmap,
    heatColor: heatColor,
    heatDensity: heatDensity,
    heatPaint: heatPaint,
    esc: esc,
    num: num,
    candidateTier: candidateTier,
    CANDIDATE_KIND_TIERS: CANDIDATE_KIND_TIERS,
    coordText: coordText,
    clusterByPixel: clusterByPixel,
    ClusterView: ClusterView,
    PendingView: PendingView,
    Filmstrip: Filmstrip,
    ContextMenu: ContextMenu,
    toast: toast,
    Lightbox: Lightbox,
    VideoThumb: VideoThumb,
    TourPlayer: TourPlayer,
    TourBar: TourBar,
    createTour: createTour,
    VIDEO_PLACEHOLDER: VIDEO_PLACEHOLDER,
    VideoMarkers: VideoMarkers,
    renderList: renderList,
    highlight: highlight,
    coordCount: coordCount,
    robustLatLngBounds: robustLatLngBounds,
    coord: {
      LABELS: { wgs84: 'WGS-84', gcj02: 'GCJ-02', bd09: 'BD-09' },
      convert: convertCoord,
      wgs84ToGcj02: wgs84ToGcj02,
      gcj02ToWgs84: gcj02ToWgs84,
      gcj02ToBd09: gcj02ToBd09,
      bd09ToGcj02: bd09ToGcj02
    }
  });
})(window);
