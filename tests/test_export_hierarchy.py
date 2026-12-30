"""导出文件名的分层地名：服务端反查的层级提取与多源合并。

命名规则（前端 placeFileBase）依赖服务端给出「省/市/区/街道/地名」这几级，
缺级就少一段。这里钉住服务端给出的层级内容，缺了会让文件名退化。
"""

from photonmap import geocode


# ---------------------------------------------------------------- 层级提取


def test_photon_hierarchy_has_all_levels():
    """Photon 的字段名就是行政层级的口语叫法，逐个映射对。"""
    props = {
        "country": "中国", "state": "浙江省", "city": "杭州市",
        "district": "西湖区", "street": "南山路", "name": "三潭印月",
    }
    got = geocode._extract_hierarchy(props, {
        "country": "country", "state": "state", "city": "city",
        "district": "district", "street": "street", "name": "name",
    })
    assert got == {
        "country": "中国", "state": "浙江省", "city": "杭州市",
        "district": "西湖区", "street": "南山路", "name": "三潭印月",
    }


def test_extract_hierarchy_skips_missing_levels():
    """缺级直接少一段，不补占位符。"""
    got = geocode._extract_hierarchy({"city": "杭州市"}, {
        "state": "state", "city": "city", "district": "district",
    })
    assert got == {"city": "杭州市"}
    assert "state" not in got and "district" not in got


def test_extract_hierarchy_ignores_blank_and_non_string():
    """空串、None、非字符串一律当没有这一级。"""
    got = geocode._extract_hierarchy(
        {"state": "  ", "city": None, "district": 42}, {
            "state": "state", "city": "city", "district": "district",
        }
    )
    assert got == {}


def test_extract_hierarchy_tolerates_non_dict():
    assert geocode._extract_hierarchy(None, {"city": "city"}) == {}
    assert geocode._extract_hierarchy("x", {"city": "city"}) == {}


# ---------------------------------------------------------------- 多源合并


def test_merge_hierarchy_first_source_wins():
    """先到先得：第一个源给了就不被后面的覆盖。"""
    merged = geocode.merge_hierarchy([
        {"state": "浙江省", "city": "杭州市"},
        {"state": "江西省", "city": "南昌市", "district": "西湖区"},
    ])
    assert merged["state"] == "浙江省"
    assert merged["city"] == "杭州市"
    assert merged["district"] == "西湖区", "后面源的空缺层级要补上"


def test_merge_hierarchy_ignores_unknown_keys():
    merged = geocode.merge_hierarchy([{"state": "浙江省", "osm_id": "12345"}])
    assert merged == {"state": "浙江省"}


def test_merge_hierarchy_tolerates_non_dict_entries():
    assert geocode.merge_hierarchy([None, "x", {"city": "杭州市"}]) == {"city": "杭州市"}
    assert geocode.merge_hierarchy([]) == {}


def test_hierarchy_enough_requires_fine_and_coarse():
    """够不够拼文件名：有具体地名 + 至少一级粗粒度层级。"""
    assert geocode._hierarchy_enough({"name": "三潭印月", "city": "杭州市"})
    assert geocode._hierarchy_enough({"street": "南山路", "state": "浙江省"})
    # 只有粗粒度层级，没有具体地名 → 不够
    assert not geocode._hierarchy_enough({"state": "浙江省", "city": "杭州市"})
    # 只有地名，没有行政层级 → 不够（拼出来只有一段，辨识度低）
    assert not geocode._hierarchy_enough({"name": "三潭印月"})
    assert not geocode._hierarchy_enough({})
    assert not geocode._hierarchy_enough(None)


# ---------------------------------------------------------------- reverse 集成


def test_reverse_returns_hierarchy_from_single_source(monkeypatch):
    geocoder = geocode.Geocoder()
    monkeypatch.setattr(geocoder, "_reverse_nominatim", lambda lat, lon: {
        "label": "北山街道", "detail": "浙江省杭州市西湖区",
        "source": "photon",
        "hierarchy": {
            "country": "中国", "state": "浙江省", "city": "杭州市",
            "district": "北山街道", "name": "南山路",
        },
    })
    result = geocoder.reverse(30.25, 120.13, engine="leaflet")
    assert result["hierarchy"]["state"] == "浙江省"
    assert result["hierarchy"]["city"] == "杭州市"
    # 既有字段不变
    assert result["label"] == "北山街道"
    assert result["source"] == "photon"


def test_reverse_merges_hierarchy_from_multiple_sources(monkeypatch):
    """第一个源层级不全时，后面的源补空缺（Photon 常缺 locality 之类）。"""
    geocoder = geocode.Geocoder()
    monkeypatch.setattr(geocoder, "_reverse_nominatim", lambda lat, lon: {
        "label": "西湖区", "detail": "西湖区, 杭州市", "source": "nominatim",
        "hierarchy": {"state": "浙江省", "city": "杭州市"},
    })
    monkeypatch.setattr(geocoder, "_reverse_photon", lambda lat, lon: {
        "label": "西湖区", "detail": "杭州市", "source": "photon",
        "hierarchy": {"district": "西湖区", "name": "断桥"},
    })
    result = geocoder.reverse(30.25, 120.13, engine="leaflet")
    hierarchy = result["hierarchy"]
    assert hierarchy["state"] == "浙江省"
    assert hierarchy["city"] == "杭州市"
    assert hierarchy["district"] == "西湖区"
    assert hierarchy["name"] == "断桥"
    # label 仍是先到先得（既有行为不能变）
    assert result["label"] == "西湖区"


def test_reverse_keeps_label_from_first_source(monkeypatch):
    """多源合并只补层级，不改既有取名行为。"""
    geocoder = geocode.Geocoder()
    monkeypatch.setattr(geocoder, "_reverse_nominatim", lambda lat, lon: {
        "label": "第一个源", "detail": "d1", "source": "nominatim",
        "hierarchy": {"state": "浙江省"},
    })
    monkeypatch.setattr(geocoder, "_reverse_photon", lambda lat, lon: {
        "label": "第二个源", "detail": "d2", "source": "photon",
        "hierarchy": {"city": "杭州市", "name": "断桥"},
    })
    result = geocoder.reverse(30.25, 120.13, engine="leaflet")
    assert result["label"] == "第一个源"
    assert result["detail"] == "d1"
    assert result["source"] == "nominatim"
    assert result["hierarchy"]["city"] == "杭州市"


def test_reverse_without_hierarchy_still_works(monkeypatch):
    """老式返回（没有 hierarchy 字段）不能报错，hierarchy 给空字典。"""
    geocoder = geocode.Geocoder()
    monkeypatch.setattr(geocoder, "_reverse_nominatim", lambda lat, lon: {
        "label": "西湖区", "detail": "d", "source": "nominatim",
    })
    monkeypatch.setattr(geocoder, "_reverse_photon", lambda lat, lon: None)
    result = geocoder.reverse(30.25, 120.13, engine="leaflet")
    assert result["hierarchy"] == {}
    assert result["label"] == "西湖区"


def test_reverse_stops_early_when_hierarchy_is_enough(monkeypatch):
    """层级够了就不等后面的源（Nominatim 超时要等满 6 秒）。"""
    geocoder = geocode.Geocoder()
    called = []

    def first(lat, lon):
        called.append("nominatim")
        return {
            "label": "北山街道", "detail": "d", "source": "photon",
            "hierarchy": {"state": "浙江省", "city": "杭州市",
                          "district": "西湖区", "name": "南山路"},
        }

    def second(lat, lon):
        called.append("photon")
        return {
            "label": "x", "detail": "d", "source": "photon",
            "hierarchy": {"city": "别的市"},
        }

    monkeypatch.setattr(geocoder, "_reverse_nominatim", first)
    monkeypatch.setattr(geocoder, "_reverse_photon", second)
    geocoder.reverse(30.25, 120.13, engine="leaflet")
    assert called == ["nominatim"], "第一源层级已够，不该再问第二个源"


def test_reverse_asks_next_source_when_hierarchy_is_thin(monkeypatch):
    """层级太薄（只有粗粒度）时继续问下一个源。"""
    geocoder = geocode.Geocoder()
    calls = []

    def first(lat, lon):
        calls.append("nominatim")
        return {
            "label": "杭州市", "detail": "d", "source": "nominatim",
            "hierarchy": {"state": "浙江省", "city": "杭州市"},
        }

    def second(lat, lon):
        calls.append("photon")
        return {
            "label": "断桥", "detail": "d", "source": "photon",
            "hierarchy": {"district": "西湖区", "name": "断桥"},
        }

    monkeypatch.setattr(geocoder, "_reverse_nominatim", first)
    monkeypatch.setattr(geocoder, "_reverse_photon", second)
    result = geocoder.reverse(30.25, 120.13, engine="leaflet")
    assert calls == ["nominatim", "photon"]
    assert result["hierarchy"]["name"] == "断桥"
