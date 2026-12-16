import pytest

from photonmap import geocode


def test_baidu_mercator_converts_to_hangzhou():
    # 百度网页搜索「西湖」第一条（西湖风景区）返回的 x/y（BD-09 墨卡托，已除以 100）
    lat, lon = geocode.baidu_mc_to_wgs84(13372712.44, 3511297.99)
    assert lat == pytest.approx(30.25, abs=0.3)
    assert lon == pytest.approx(120.13, abs=0.5)


def test_engine_sources_amap_uses_osm_without_key(monkeypatch):
    """高德没配 key 时不该再指望百度网页搜索（它要人机验证）。"""
    geocoder = geocode.Geocoder()
    order = []
    monkeypatch.setattr(geocoder, "_baidu_web", lambda q, n, near=None: order.append("baidu") or [])
    monkeypatch.setattr(geocoder, "_nominatim", lambda q, n, near=None: order.append("nominatim") or [])
    monkeypatch.setattr(geocoder, "_photon", lambda q, n, near=None: order.append("photon") or [])

    geocoder.search("西湖", engine="amap")
    assert order == ["nominatim", "photon"]


def test_engine_sources_leaflet_uses_osm(monkeypatch):
    geocoder = geocode.Geocoder()
    order = []
    monkeypatch.setattr(geocoder, "_baidu_web", lambda q, n, near=None: order.append("baidu") or [])
    monkeypatch.setattr(geocoder, "_nominatim", lambda q, n, near=None: order.append("nominatim") or [])
    monkeypatch.setattr(geocoder, "_photon", lambda q, n, near=None: order.append("photon") or [])

    geocoder.search("西湖", engine="leaflet")
    assert order == ["nominatim", "photon"]


def test_engine_sources_baidu_tries_baidu_first(monkeypatch):
    geocoder = geocode.Geocoder()
    order = []
    monkeypatch.setattr(geocoder, "_baidu_web", lambda q, n, near=None: order.append("baidu") or [])
    monkeypatch.setattr(geocoder, "_nominatim", lambda q, n, near=None: order.append("nominatim") or [])
    monkeypatch.setattr(geocoder, "_photon", lambda q, n, near=None: order.append("photon") or [])

    geocoder.search("西湖", engine="baidu")
    assert order == ["baidu", "nominatim", "photon"]


def test_amap_key_is_used_first_when_configured(monkeypatch):
    geocoder = geocode.Geocoder(amap_key="key")
    order = []
    monkeypatch.setattr(geocoder, "_amap", lambda q, n, near=None: order.append("amap") or [])
    monkeypatch.setattr(geocoder, "_baidu_web", lambda q, n, near=None: order.append("baidu") or [])
    monkeypatch.setattr(geocoder, "_nominatim", lambda q, n, near=None: order.append("nominatim") or [])
    monkeypatch.setattr(geocoder, "_photon", lambda q, n, near=None: order.append("photon") or [])

    geocoder.search("西湖", engine="amap")
    assert order == ["amap", "nominatim", "photon"]


def test_place_label_prefers_district_then_city():
    assert geocode._place_label({"city": "杭州市", "city_district": "西湖区"}, "") == "西湖区"
    assert geocode._place_label({"city": "杭州市"}, "") == "杭州市"
    assert geocode._place_label({}, "西湖区, 杭州市, 浙江省") == "西湖区"
    assert geocode._place_label(None, "") == ""


def test_reverse_returns_short_label(monkeypatch):
    geocoder = geocode.Geocoder()
    monkeypatch.setattr(geocoder, "_reverse_nominatim", lambda lat, lon: {
        "label": "西湖区", "detail": "西湖区, 杭州市", "source": "nominatim"
    })
    result = geocoder.reverse(30.25, 120.13, engine="leaflet")
    assert result["label"] == "西湖区"
    assert result["source"] == "nominatim"


def test_reverse_falls_back_to_photon(monkeypatch):
    geocoder = geocode.Geocoder()
    monkeypatch.setattr(geocoder, "_reverse_nominatim", lambda lat, lon: None)
    monkeypatch.setattr(geocoder, "_reverse_photon", lambda lat, lon: {
        "label": "西湖", "detail": "杭州市", "source": "photon"
    })
    assert geocoder.reverse(30.25, 120.13)["source"] == "photon"


def test_reverse_invalid_coords():
    assert geocode.Geocoder().reverse(999, 0) is None
    assert geocode.Geocoder().reverse("x", 0) is None


def test_cache_is_per_engine(monkeypatch):
    geocoder = geocode.Geocoder()
    hits = []

    def fake_baidu(q, n, near=None):
        hits.append("baidu")
        return [{"label": "百度", "detail": "", "lat": 30.0, "lon": 120.0, "source": "baidu"}]

    monkeypatch.setattr(geocoder, "_baidu_web", fake_baidu)
    monkeypatch.setattr(geocoder, "_nominatim", lambda q, n, near=None: [])
    monkeypatch.setattr(geocoder, "_photon", lambda q, n, near=None: [])

    first = geocoder.search("西湖", engine="baidu")
    second = geocoder.search("西湖", engine="leaflet")
    assert first and first[0]["source"] == "baidu"
    assert second == []
    assert hits == ["baidu"]


# -- 视图偏置（near）----------------------------------------------------


# -- 响应速度：慢源不能拖住快源 ------------------------------------------


def test_fast_source_result_returned_without_waiting_for_slow_one():
    """慢源还在跑时就该返回快源的结果。

    实测 Photon 1.9 秒有结果、Nominatim 经代理 6.5 秒后超时。
    串行等到底就是让用户白等 6 秒。
    """
    import threading
    import time

    geocoder = geocode.Geocoder()
    slow_done = threading.Event()

    def slow_fetch(query, limit, near=None):
        # 比快源慢很多，但仍在超时之内
        slow_done.wait(timeout=3.0)
        return [{"label": "慢源", "detail": "", "lat": 1.0, "lon": 2.0, "source": "slow"}]

    def fast_fetch(query, limit, near=None):
        return [{"label": "快源", "detail": "", "lat": 3.0, "lon": 4.0, "source": "fast"}]

    geocoder._sources = lambda engine: [("slow", slow_fetch), ("fast", fast_fetch)]

    started = time.monotonic()
    results = geocoder.search_all("测试", 5, engine="leaflet")
    elapsed = time.monotonic() - started

    assert [r["source"] for r in results] == ["fast"]
    # 不能等慢源那 3 秒
    assert elapsed < 2.0, f"等了 {elapsed:.1f} 秒才返回"


def test_search_delegates_to_search_all():
    """search() 必须走并发那条路（否则又变回串行）。"""
    geocoder = geocode.Geocoder()
    called = []

    def fake_search_all(query, limit=5, engine=None, near=None):
        called.append((query, limit, engine, near))
        return [{"label": "x", "detail": "", "lat": 0.0, "lon": 0.0, "source": "s"}]

    geocoder.search_all = fake_search_all
    geocoder.search("断桥", 5, engine="leaflet", near=(30.0, 120.0))
    assert called == [("断桥", 5, "leaflet", (30.0, 120.0))]


def test_throttle_locks_are_per_source():
    """限流是按源的：Nominatim 在等限流窗口时不能把 Photon 堵住。

    以前一把全局锁，锁住期间还 sleep，两个源实际是串行的。
    """
    geocoder = geocode.Geocoder()
    geocoder._throttle("nominatim")
    geocoder._throttle("photon")
    assert geocoder._throttle_locks["nominatim"] is not geocoder._throttle_locks["photon"]


def test_search_sorts_by_distance_to_near():
    """同名地点（「断桥」全国好几个）要按离视野中心的远近排序。"""
    geocoder = geocode.Geocoder()
    results = [
        {"label": "榆林断桥", "detail": "", "lat": 38.49, "lon": 110.00, "source": "osm"},
        {"label": "杭州断桥", "detail": "", "lat": 30.26, "lon": 120.14, "source": "osm"},
        {"label": "大同断桥", "detail": "", "lat": 39.67, "lon": 113.43, "source": "osm"},
    ]
    ordered = geocode._sort_by_distance(results, (30.26, 120.14))
    assert ordered[0]["label"] == "杭州断桥"
    # 榆林（110.0°E）比大同（113.4°E）离杭州更远，排在最后
    assert ordered[-1]["label"] == "榆林断桥"


def test_sort_by_distance_keeps_order_without_near():
    results = [{"label": "a", "lat": 1.0, "lon": 1.0}, {"label": "b", "lat": 2.0, "lon": 2.0}]
    assert geocode._sort_by_distance(results, None) == results


def test_exact_name_match_wins_over_closer_one():
    """搜「天安门」要的是天安门，不是离得更近的地铁站「天安门东」。"""
    results = [
        {"label": "天安门东", "lat": 39.9063, "lon": 116.3949},
        {"label": "天安门", "lat": 39.9073, "lon": 116.3912},
        {"label": "天安门广场", "lat": 39.9027, "lon": 116.3914},
    ]
    ordered = geocode._sort_by_relevance(results, "天安门", (39.9087, 116.3975))
    assert ordered[0]["label"] == "天安门"


def test_exact_match_first_then_by_distance():
    """完全匹配的有多个时，之间再按距离排。"""
    results = [
        # 离杭州更远的那条（纬度更高）
        {"label": "断桥", "lat": 30.2705, "lon": 120.1465},
        {"label": "断桥", "lat": 30.2609, "lon": 120.1470},
    ]
    ordered = geocode._sort_by_relevance(results, "断桥", (30.2465, 120.1477))
    assert ordered[0]["lon"] == 120.1470


def test_relevance_sort_without_near_keeps_exact_first():
    results = [
        {"label": "西湖东", "lat": 30.3, "lon": 120.2},
        {"label": "西湖", "lat": 30.1, "lon": 120.1},
    ]
    ordered = geocode._sort_by_relevance(results, "西湖", None)
    assert ordered[0]["label"] == "西湖"


def test_merge_results_dedupes_same_point():
    merged = geocode._merge_results([
        {"label": "断桥", "lat": 30.2609009, "lon": 120.1470304, "source": "nominatim"},
        {"label": "断桥", "lat": 30.2609009, "lon": 120.1470304, "source": "photon"},
        {"label": "西湖", "lat": 30.2459837, "lon": 120.1431317, "source": "photon"},
    ])
    assert len(merged) == 2
    assert merged[0]["source"] == "nominatim"


def test_search_all_merges_sources(monkeypatch):
    """一个源失败不能拖垮整体：慢源挂了，快源的结果照样要用。"""
    geocoder = geocode.Geocoder()
    monkeypatch.setattr(
        geocoder, "_nominatim",
        lambda q, n, near=None: (_ for _ in ()).throw(RuntimeError("超时")),
    )
    monkeypatch.setattr(
        geocoder, "_photon",
        lambda q, n, near=None: [
            {"label": "断桥", "detail": "", "lat": 30.26, "lon": 120.14, "source": "photon"}
        ],
    )
    results = geocoder.search_all("断桥", engine="leaflet")
    assert len(results) == 1
    assert results[0]["source"] == "photon"


def test_search_all_dedupes_across_sources(monkeypatch):
    geocoder = geocode.Geocoder()
    monkeypatch.setattr(
        geocoder, "_nominatim",
        lambda q, n, near=None: [
            {"label": "断桥", "detail": "", "lat": 30.2609, "lon": 120.1470, "source": "nominatim"}
        ],
    )
    monkeypatch.setattr(
        geocoder, "_photon",
        lambda q, n, near=None: [
            {"label": "断桥", "detail": "", "lat": 30.2609, "lon": 120.1470, "source": "photon"},
            {"label": "西湖", "detail": "", "lat": 30.2459, "lon": 120.1431, "source": "photon"},
        ],
    )
    results = geocoder.search_all("断桥", engine="leaflet")
    assert len(results) == 2


# -- 数据源的具体修法 ----------------------------------------------------


def test_photon_lang_is_supported():
    """Photon 只接受 default/de/en/fr，传 zh 会直接 400。"""
    assert geocode.PHOTON_LANG in ("default", "de", "en", "fr")
    assert geocode.PHOTON_LANG != "zh"


def test_baidu_web_returns_empty_on_captcha(monkeypatch):
    """百度的 content 是 [[]] 空壳 + need_recaptcha 时，当作这一源失败。"""
    geocoder = geocode.Geocoder()
    monkeypatch.setattr(
        geocoder, "_get_json",
        lambda *a, **k: {
            "content": [[]],
            "result": {"anti_session": {"need_recaptcha": True}},
        },
    )
    assert geocoder._baidu_web("断桥", 5) == []


def test_baidu_web_parses_normal_payload(monkeypatch):
    geocoder = geocode.Geocoder()
    monkeypatch.setattr(
        geocoder, "_get_json",
        lambda *a, **k: {
            "content": [
                {"name": "断桥", "addr": "杭州市西湖区", "x": 13372712.44, "y": 3511297.99}
            ],
            "result": {},
        },
    )
    results = geocoder._baidu_web("断桥", 5)
    assert len(results) == 1
    assert results[0]["lat"] == pytest.approx(30.25, abs=0.3)
    assert results[0]["lon"] == pytest.approx(120.13, abs=0.5)


def test_nominatim_sends_viewbox_when_near_given(monkeypatch):
    """有视野中心时要把 viewbox 发过去，同名地点才有优先权。"""
    geocoder = geocode.Geocoder()
    seen = {}

    def fake_get_json(url, *a, **k):
        seen["url"] = url
        return []

    monkeypatch.setattr(geocoder, "_get_json", fake_get_json)
    geocoder._nominatim("断桥", 5, near=(30.2465, 120.1477))
    assert "viewbox=" in seen["url"]

    seen.clear()
    geocoder._nominatim("断桥", 5, near=None)
    assert "viewbox=" not in seen["url"]


def test_photon_does_not_send_bbox(monkeypatch):
    """Photon 的 bbox 是硬过滤：加了以后在杭州搜「故宫」直接 0 条。

    搜外地景点是常事，只用 lat/lon 软偏置即可。
    """
    geocoder = geocode.Geocoder()
    seen = {}

    def fake_get_json(url, *a, **k):
        seen["url"] = url
        return {"features": []}

    monkeypatch.setattr(geocoder, "_get_json", fake_get_json)
    geocoder._photon("故宫", 5, near=(30.2465, 120.1477))
    assert "bbox=" not in seen["url"]
    assert "lat=30.2465" in seen["url"]
    assert "lang=default" in seen["url"]


def test_nominatim_viewbox_is_bias_not_filter(monkeypatch):
    """Nominatim 的 viewbox 默认只是偏置，不加 bounded 就是软过滤。"""
    geocoder = geocode.Geocoder()
    seen = {}

    def fake_get_json(url, *a, **k):
        seen["url"] = url
        return []

    monkeypatch.setattr(geocoder, "_get_json", fake_get_json)
    geocoder._nominatim("故宫", 5, near=(30.2465, 120.1477))
    assert "viewbox=" in seen["url"]
    # 加了 bounded 就成了硬过滤，跨城就搜不到了
    assert "bounded=" not in seen["url"]


# ---------------------------------------------------------------------------
# FolderPlaceResolver：目录名地名解析（缓存 / 负缓存 / 熔断）
# ---------------------------------------------------------------------------


class _FakeGeocoder:
    """记调用次数的假 geocoder：search 返回预设结果或抛错。"""

    def __init__(self, results=None, error=False):
        self.results = results if results is not None else []
        self.error = error
        self.calls: list[str] = []

    def search(self, query, limit=1, engine=None, near=None):
        self.calls.append(query)
        if self.error:
            raise OSError("网络不通")
        return self.results


def _resolver(geocoder, **kwargs) -> geocode.FolderPlaceResolver:
    return geocode.FolderPlaceResolver(geocoder=geocoder, **kwargs)


class TestFolderPlaceResolver:
    def test_解析成功并缓存(self):
        """同一个 token 只查一次外网，之后走缓存。"""
        fake = _FakeGeocoder(results=[{"lat": 30.24, "lon": 120.14}])
        resolver = _resolver(fake)
        assert resolver("西湖") == (30.24, 120.14)
        assert resolver("西湖") == (30.24, 120.14)
        assert resolver("西湖") == (30.24, 120.14)
        assert fake.calls == ["西湖"], "缓存后不该再查外网"

    def test_查不到记负缓存(self):
        """空结果也缓存：几十张待确认照片不该反复撞外网。"""
        fake = _FakeGeocoder(results=[])
        resolver = _resolver(fake)
        assert resolver("IMG") is None
        assert resolver("IMG") is None
        assert fake.calls == ["IMG"]

    def test_网络故障安静降级(self):
        """geocoder 抛异常要变成 None，不能把主流程拖垮。"""
        fake = _FakeGeocoder(error=True)
        resolver = _resolver(fake)
        assert resolver("西湖") is None

    def test_连续失败熔断(self):
        """连续 3 个 token 全失败后停止查询，离线不陪外网超时。"""
        fake = _FakeGeocoder(error=True)
        resolver = _resolver(fake)
        for token in ("西湖", "断桥", "灵隐寺"):
            assert resolver(token) is None
        assert len(fake.calls) == 3, "熔断前的三次都真的查了"
        assert resolver("雷峰塔") is None
        assert len(fake.calls) == 3, "熔断后不再查外网"

    def test_成功重置失败计数(self):
        """失败两次后成功一次，计数要清零——不能误熔断。"""
        class _Flaky:
            def __init__(self):
                self.calls = []
                self.fail = True

            def search(self, query, limit=1, engine=None, near=None):
                self.calls.append(query)
                if self.fail:
                    raise OSError("网络抖动")
                return [{"lat": 1.0, "lon": 2.0}]

        fake = _Flaky()
        resolver = _resolver(fake)
        assert resolver("西湖") is None
        assert resolver("断桥") is None
        fake.fail = False
        assert resolver("灵隐寺") == (1.0, 2.0)
        fake.fail = True
        # 计数已清零：还要再失败 3 次才熔断
        assert resolver("雷峰塔") is None
        assert resolver("苏堤") is None
        assert resolver("白堤") is None
        assert resolver("杨公堤") is None
        assert len(fake.calls) == 6, "失败2 + 成功1 + 失败3 = 6 次真实调用，第 4 次失败触发熔断"

    def test_near_provider_给查询当偏好(self):
        """near_provider 的返回要传给 geocoder.search。"""
        seen = {}

        class _Spy:
            def search(self, query, limit=1, engine=None, near=None):
                seen["near"] = near
                return []

        resolver = _resolver(
            _Spy(), near_provider=lambda: (30.0, 120.0)
        )
        resolver("西湖")
        assert seen["near"] == (30.0, 120.0)

    def test_near_provider_抛错不拦查询(self):
        """near 只是排序偏好，提供者挂了查询照常。"""

        class _Spy:
            def search(self, query, limit=1, engine=None, near=None):
                return [{"lat": 1.0, "lon": 2.0}]

        resolver = _resolver(_Spy(), near_provider=lambda: 1 / 0)
        assert resolver("西湖") == (1.0, 2.0)

    def test_负缓存过期后重试(self):
        """失败缓存过期后允许再试——网络可能恢复了。"""
        fake = _FakeGeocoder(results=[])
        resolver = _resolver(fake)
        assert resolver("西湖") is None
        # 手动把缓存时间戳拨回 TTL 之前
        token = "西湖"
        at, point = resolver._cache[token]
        resolver._cache[token] = (at - geocode.FAILED_TTL - 1, point)
        assert resolver("西湖") is None
        assert len(fake.calls) == 2, "过期后应该重新查"
