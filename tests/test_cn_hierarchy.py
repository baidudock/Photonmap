"""中国地址分层补全：Photon 字段错位、缺市/缺区县、街道→区县。

真实样本取自 Photon 对景德镇与江苏几个坐标的反查结果（见 docs / 项目记忆）；
行政区划数据来自民政部 2025 年末口径（cn_admin）与 netnr/zoning（cn_towns）。
"""

from __future__ import annotations

import pytest

from photonmap import cn_admin, cn_towns, geocode


def test_cn_admin_index_loads_official_levels():
    assert len(cn_admin.INDEX.by_code) == 3212
    assert cn_admin.INDEX.province_code("江西省") == "360000"
    assert cn_admin.INDEX.level_of("360200") == "city"
    assert cn_admin.INDEX.level_of("360202") == "county"
    assert cn_admin.INDEX.parent_city("360202") == "景德镇市"
    # 直辖市区县直接挂省级，没有「市辖区」这一层，不臆造市名
    assert cn_admin.INDEX.parent_city("110101") is None
    assert cn_admin.INDEX.parent_province("110101") == "北京市"


def test_cn_admin_find_disambiguates_by_province():
    # 西湖区在杭州与南昌都有，给省码必须选本省
    assert cn_admin.INDEX.find("西湖区", "330000") == "330106"
    assert cn_admin.INDEX.find("西湖区", "360000") == "360103"
    # 跨省唯一名才允许不指定省
    assert cn_admin.INDEX.find("昌江区") == "360202"


def test_cn_towns_index_maps_street_to_county():
    assert cn_towns.INDEX.county_of("平江街道", "320000") == "320508"
    assert cn_towns.INDEX.county_of("平江街道", "360000") is None
    # 同市校验：给错市就不补，避免跨市误配
    assert cn_towns.INDEX.county_of("平江街道", "320000", "320500") == "320508"
    assert cn_towns.INDEX.county_of("平江街道", "320000", "320100") is None


@pytest.mark.parametrize("props,expected", [
    # 景德镇陶溪川：county=昌江区 被漏读、district 是街道 → 补出景德镇市 + 昌江区
    (
        {"country": "中国", "state": "江西省", "county": "昌江区",
         "district": "新枫街道", "name": "昌江大桥"},
        {"country": "中国", "state": "江西省", "city": "景德镇市", "district": "昌江区",
         "street": "新枫街道", "name": "昌江大桥"},
    ),
    # 景德镇古窑：city 被填成「珠山区」、county 才是「景德镇市」→ 归位
    (
        {"country": "中国", "state": "江西省", "city": "珠山区",
         "county": "景德镇市", "district": "太白园街道",
         "street": "广场南路", "name": "Luckin"},
        {"country": "中国", "state": "江西省", "city": "景德镇市", "district": "珠山区",
         "street": "广场南路", "name": "Luckin"},
    ),
    # 苏州平江路：district 是街道 → 由街道补出姑苏区
    (
        {"country": "中国", "state": "江苏省", "city": "苏州市",
         "district": "平江街道", "street": "平江路",
         "locality": "历史街区社区", "name": "通利桥"},
        {"country": "中国", "state": "江苏省", "city": "苏州市", "district": "姑苏区",
         "street": "平江路", "name": "通利桥"},
    ),
    # 南京、无锡、扬州、常州同口径
    (
        {"country": "中国", "state": "江苏省", "city": "南京市",
         "district": "夫子庙街道", "street": "平江府路", "name": "莫泰酒店"},
        {"country": "中国", "state": "江苏省", "city": "南京市", "district": "秦淮区",
         "street": "平江府路", "name": "莫泰酒店"},
    ),
    (
        {"country": "中国", "state": "江苏省", "city": "扬州市",
         "district": "瘦西湖街道", "locality": "瘦西湖街道",
         "street": "瘦西湖街道", "name": "长春路"},
        {"country": "中国", "state": "江苏省", "city": "扬州市", "district": "邗江区",
         "street": "瘦西湖街道", "name": "长春路"},
    ),
    # 直辖市：省与市同名，只留省市名中的一级，不重复
    (
        {"country": "中国", "state": "北京市", "city": "东城区",
         "district": "东华门街道", "name": "故宫"},
        {"country": "中国", "state": "北京市", "district": "东城区",
         "street": "东华门街道", "name": "故宫"},
    ),
])
def test_normalize_cn_hierarchy_real_samples(props, expected):
    got = geocode.normalize_cn_hierarchy(props)
    assert got == expected


def test_normalize_cn_hierarchy_leaves_foreign_and_unknown_alone():
    foreign = {"country": "美国", "state": "California", "city": "San Francisco",
               "district": "Mission", "name": "Ferry Building"}
    assert geocode.normalize_cn_hierarchy(foreign) == {}
    assert geocode.normalize_cn_hierarchy({"country": "中国", "city": "景德镇市"}) == {}
    assert geocode.normalize_cn_hierarchy(None) == {}


def test_normalize_does_not_guess_ambiguous_town():
    """同省同名、或不属于已知地级市的街道不补区县，宁缺勿误判。"""
    props = {"country": "中国", "state": "江苏省", "city": "苏州市",
             "district": "不存在的街道", "name": "某处"}
    got = geocode.normalize_cn_hierarchy(props)
    assert "district" not in got
    assert got["city"] == "苏州市"


def test_reverse_photon_uses_normalized_hierarchy(monkeypatch):
    """真实 Photon 响应结构经过 _reverse_photon 后 hierarchy 补齐，label 不变。"""
    props = {"osm_type": "W", "osm_id": 195443866, "osm_key": "highway",
             "osm_value": "secondary", "type": "street", "name": "昌江大桥",
             "district": "新枫街道", "county": "昌江区", "state": "江西省",
             "country": "中国", "countrycode": "CN"}
    geocoder = geocode.Geocoder()
    monkeypatch.setattr(geocoder, "_get_json",
                        lambda url, **kw: {"features": [{"properties": props}]})
    result = geocoder._reverse_photon(29.2812, 117.2035)
    assert result["label"] == "新枫街道"  # 既有短地名不变
    assert result["hierarchy"]["city"] == "景德镇市"
    assert result["hierarchy"]["district"] == "昌江区"
    assert result["hierarchy"]["state"] == "江西省"


def test_reverse_photon_foreign_still_uses_original_mapping(monkeypatch):
    props = {"state": "California", "city": "San Francisco",
             "district": "Mission", "name": "Ferry Building",
             "country": "美国"}
    geocoder = geocode.Geocoder()
    monkeypatch.setattr(geocoder, "_get_json",
                        lambda url, **kw: {"features": [{"properties": props}]})
    result = geocoder._reverse_photon(37.7955, -122.3937)
    assert result["hierarchy"] == {
        "country": "美国", "state": "California", "city": "San Francisco",
        "district": "Mission", "name": "Ferry Building",
    }
