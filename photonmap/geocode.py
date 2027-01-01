"""地理编码：把地名、地址解析成坐标。

放在服务端做代理而不是让浏览器直连，有三个理由：
- Nominatim 的使用政策要求带可识别的 User-Agent，并且每秒不超过一次请求；
- 限流和缓存只有放在服务端才管得住；
- 可选的高德 key 不能进浏览器。

回退顺序：高德（有 key 时）→ 百度网页版 → Nominatim → Photon。
高德返回的是 GCJ-02，要折回 WGS-84；Nominatim 与 Photon 本来就是 WGS-84。
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

from . import cn_admin, cn_towns, coords

log = logging.getLogger(__name__)

USER_AGENT = "photonmap/0.1 (local photo map)"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
NOMINATIM_REVERSE_URL = "https://nominatim.openstreetmap.org/reverse"
PHOTON_URL = "https://photon.komoot.io/api/"
PHOTON_REVERSE_URL = "https://photon.komoot.io/reverse/"
AMAP_URL = "https://restapi.amap.com/v3/geocode/geo"
AMAP_REVERSE_URL = "https://restapi.amap.com/v3/geocode/regeo"
# 百度网页版搜索：免密钥，国内 POI 覆盖好；返回 BD-09 墨卡托坐标
BAIDU_SEARCH_URL = "https://map.baidu.com/"

DEFAULT_TIMEOUT = 6.0
CACHE_TTL = 600.0
CACHE_MAX = 256
# 有快源（Photon 通常 1 秒内）先出结果时，最多等它这么久。
# 实测 Photon 0.9 秒、Nominatim 经代理 6.5 秒后超时 —— 等到底就是白等 6 秒。
FAST_SOURCE_WAIT = 2.5
# Nominatim 的使用政策：每秒最多一次请求
MIN_INTERVAL = 1.1

# Photon 只支持 default/de/en/fr 四种语言，传中文会直接 400。
# 传 "zh" 的整条链路（搜索与反查）都会静默失败，所以统一走常量。
PHOTON_LANG = "default"
# Nominatim 支持中文（accept-language=zh-CN），不用改。
NOMINATIM_LANG = "zh-CN"

# 百度墨卡托 → 经纬度的分段拟合系数（百度 JS 里那一套，原样搬过来）
_BD_MC_BANDS = [12890594.86, 8362377.87, 5591021, 3481989.83, 1678043.12, 0]
_BD_MC2LL = [
    [1.410526172116255e-8, 0.00000898305509648872, -1.9939833816331,
     200.9824383106796, -187.2403703815547, 91.6087516669843,
     -23.38765649603339, 2.57121317296198, -0.03801003308653, 17337981.2],
    [-7.435856389565537e-9, 0.000008983055097726239, -0.78625201886289,
     96.32687599759846, -1.85204757529826, -59.36935905485877,
     47.40033549296737, -16.50741931063887, 2.28786674699375, 10260144.86],
    [-3.030883460898826e-8, 0.00000898305509983578, 0.30071316287616,
     59.74293618442277, 7.357984074871, -25.38371002664745,
     13.45380521110908, -3.29883767235584, 0.32710905363475, 6856817.37],
    [-1.981981304930552e-8, 0.000008983055099779535, 0.03278182852591,
     40.31678527705744, 0.65659298677277, -4.44255534477492,
     0.85341911805263, 0.12923347998204, -0.04625736007561, 4482777.06],
    [3.09191371068437e-9, 0.000008983055096812155, 0.00006995724062,
     23.10934304144901, -0.00023663490511, -0.6321817810242,
     -0.00663494467273, 0.03430082397953, -0.00466043876332, 2555164.4],
    [2.890871144776878e-9, 0.000008983055095805407, -3.068298e-8,
     7.47137025468032, -0.00000353937994, -0.02145144861037,
     -0.00001234426596, 0.00010322952773, -0.00000323890364, 826088.5],
]


def baidu_mc_to_wgs84(x: float, y: float) -> tuple[float, float]:
    """百度墨卡托（BD09MC）→ WGS-84。"""
    factors = _BD_MC2LL[-1]
    for band, row in zip(_BD_MC_BANDS, _BD_MC2LL):
        if abs(y) >= band:
            factors = row
            break
    lng = factors[0] + factors[1] * abs(x)
    ratio = abs(y) / factors[9]
    lat = factors[2]
    for power, factor in enumerate(factors[3:9], start=1):
        lat += factor * ratio**power
    if x < 0:
        lng = -lng
    if y < 0:
        lat = -lat
    return coords.convert(lat, lng, coords.WGS84, source=coords.BD09)


def _place_label(address: dict, detail: str) -> str:
    """从地址组件里挑一个短地名当文件名：优先区县，其次城市/乡镇。

    Nominatim / Photon 返回的字段层级不完全一致，这里按「够短又能认地方」
    的顺序取第一个；都没有时用 display_name 的第一段。
    """
    if not isinstance(address, dict):
        return ""
    for key in ("city_district", "district", "suburb", "town", "city", "county",
                "village", "state", "country"):
        value = address.get(key)
        if value and isinstance(value, str) and value.strip():
            return value.strip()
    if detail:
        first = str(detail).split(",")[0].strip()
        return first
    return ""


# 层级字段的中文名：导出文件名按「省_市_区_地名」拼，这里先定好各源字段的口径。
# 顺序即优先级，从粗到细。
HIERARCHY_FIELDS = ("country", "state", "city", "district", "street", "name")


def _clean_level(value) -> str:
    """层级值清洗：空串、None、非字符串一律当没有。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        return ""
    return value.strip()


def _extract_hierarchy(props: dict, mapping: dict) -> dict:
    """按字段映射从一个源的属性里抽层级。

    ``mapping`` 是「本层级 → 源字段名」的字典，例如
    ``{"state": "province", "city": "city"}``。源字段名不存在或为空就跳过，
    **不补占位符** —— 缺一级就直接少一段，文件名仍能读懂。
    """
    out: dict = {}
    if not isinstance(props, dict):
        return out
    for level, source_key in mapping.items():
        value = _clean_level(props.get(source_key))
        if value:
            out[level] = value
    return out


def merge_hierarchy(levels: list[dict]) -> dict:
    """合并多个源给出的层级：先到先得，后来者只补空缺。

    实测各源的可用性差别很大：Photon 稳定给出 state/city/district/name，
    Nominatim 的 address 结构不同，页面自抓的百度网页版只有一段地址文字。
    所以规则是「谁先给谁算，后面的只填空位」，不覆盖已定的层级。
    """
    merged: dict = {}
    for level in levels:
        if not isinstance(level, dict):
            continue
        for key, value in level.items():
            if key in HIERARCHY_FIELDS and not merged.get(key):
                text = _clean_level(value)
                if text:
                    merged[key] = text
    return merged


# OSM 里乡镇/街道级名称的后缀；这些不能当区/县级填进 hierarchy.district
_CN_TOWN_SUFFIXES = ("街道", "镇", "乡", "苏木")


def _is_cn_town(name: str) -> bool:
    return any(name.endswith(suffix) for suffix in _CN_TOWN_SUFFIXES)


def normalize_cn_hierarchy(props: dict) -> dict:
    """把 Photon 的中国地址层级归一到「省 / 地级市 / 区县 / 街道 / 地名」。

    OSM 的 ``addr:*`` 在中国没有统一口径：景德镇一带把「珠山区」填进 city、
    「景德镇市」填进 county；苏州一带把「平江街道」填进 district、区县名干脆缺席。
    直接按源字段映射会缺市名、缺区县，或让街道名占住区县位。

    这里用民政部 2025 年末省/市/区县代码表（``cn_admin.INDEX``）按名称定级，
    再由区县代码反查所属地级市，补上缺失的层级。返回空 dict 表示不是中国地址
    或省名无法定位，调用方退回原字段映射，国外与既有链路完全不变。
    """
    if not isinstance(props, dict):
        return {}
    country = _clean_level(props.get("country"))
    state = _clean_level(props.get("state"))
    if country and country != "中国":
        return {}
    idx = cn_admin.INDEX
    prov_code = idx.province_code(state)
    if not prov_code:
        return {}

    city = district = ""
    city_code = district_code = ""
    towns: list[str] = []
    for key in ("city", "county", "district", "locality"):
        value = _clean_level(props.get(key))
        if not value or value == state:
            continue
        code = idx.find(value, prov_code)
        # 同名跨省时只认本省；全国唯一但不属于本省的也不能拿来配
        if code and idx.parent_province(code) != state:
            code = None
        if not code:
            if _is_cn_town(value):
                towns.append(value)
            continue
        kind = idx.level_of(code)
        if kind == "city" and not city:
            city, city_code = value, code
        elif kind == "county" and not district:
            district, district_code = value, code

    # 街道名 → 补区县（苏州「平江街道」→「姑苏区」）；同省重名或与已知市
    # 冲突时 TownIndex.county_of 返回 None，宁缺勿误判。
    if not district:
        for town in towns:
            code = cn_towns.INDEX.county_of(town, prov_code, city_code or None)
            if code:
                district, district_code = idx.by_code[code], code
                break

    # 区县 → 补地级市（景德镇「昌江区」→「景德镇市」）
    if district_code and not city:
        city = idx.parent_city(district_code) or ""
    if not state:
        state = idx.parent_province(district_code or city_code) or ""

    street = _clean_level(props.get("street"))
    if not street and towns:
        street = towns[0]
    if not street:
        street = _clean_level(props.get("locality"))
    if street == district:
        street = ""

    out = {
        "country": country,
        "state": state,
        "city": city,
        "district": district,
        "street": street,
        "name": _clean_level(props.get("name")),
    }
    return {key: value for key, value in out.items() if value}


def _hierarchy_enough(hierarchy: dict) -> bool:
    """层级是否已经够用来拼文件名。

    「省_市_区_地名」四段里，拿到前三段（省/市/区）与拿到具体地名都算够。
    只有空层级或只剩一两个粗粒度层级时才算不够 —— 那时值得再问一个源。
    """
    if not hierarchy:
        return False
    fine = bool(hierarchy.get("name") or hierarchy.get("street"))
    coarse = sum(1 for key in ("state", "city", "district") if hierarchy.get(key))
    return fine and coarse >= 1


def _merge_results(results: list[dict]) -> list[dict]:
    """合并多个源的搜索结果，按坐标去重。

    同一个地点 Nominatim 叫「断桥」、Photon 也叫「断桥」，坐标却略有差别
    （OSM 里是同一个 way，差别来自取点精度）。按 6 位小数（约 10cm）归一化
    当作同一个点，只保留先出现的那条。
    """
    merged: list[dict] = []
    seen: set[tuple] = set()
    for item in results:
        lat = item.get("lat")
        lon = item.get("lon")
        if lat is None or lon is None:
            continue
        key = (round(float(lat), 6), round(float(lon), 6))
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    return merged


def _sort_by_distance(
    results: list[dict], near: tuple[float, float] | None
) -> list[dict]:
    """把离 near 最近的排到前面。

    同名地点全国遍地都是（「断桥」「西湖」都有好几个），
    搜索服务各自的排序对用户毫无意义 —— 只有离当前视野近的那个才对。
    near 为空时保持原样（各源自己的相关性排序）。
    """
    if not near or not results:
        return results
    lat0, lon0 = near

    def distance(item: dict) -> float:
        lat = item.get("lat")
        lon = item.get("lon")
        if lat is None or lon is None:
            return float("inf")
        # 等距圆柱近似：几十公里量级够用，只用来排序
        dlat = (float(lat) - lat0) * 111.0
        dlon = (float(lon) - lon0) * 111.0 * 0.83
        return dlat * dlat + dlon * dlon

    return sorted(results, key=distance)


def _sort_by_relevance(
    results: list[dict], query: str, near: tuple[float, float] | None
) -> list[dict]:
    """排序：名称完全匹配的优先，其次按离视野中心的远近。

    只按距离排会有问题：搜「天安门」，离得最近的可能是三条「天安门东」
    （地铁站），完全匹配的「天安门」反而被挤到后面 —— 但用户搜
    「天安门」要的多半是「天安门」本身，不是地铁站。

    排序键是 (名称完全匹配, 距离)：完全匹配的先，同为完全匹配的再按距离。
    """
    query = (query or "").strip()
    if not results:
        return results

    def exact(item: dict) -> int:
        label = str(item.get("label") or "").strip()
        return 0 if label == query else 1

    ordered = _sort_by_distance(results, near)
    # 稳定排序：距离相同时保持原顺序
    return sorted(ordered, key=exact)



class Geocoder:
    """地名 → WGS-84 坐标。线程安全。"""

    def __init__(self, amap_key: str | None = None, timeout: float = DEFAULT_TIMEOUT):
        self.amap_key = (amap_key or "").strip() or None
        self.timeout = timeout
        self._lock = threading.Lock()
        # 每个源一把限流锁：不同源互不阻塞（见 _throttle 的说明）
        self._throttle_locks: dict[str, threading.Lock] = {}
        self._last_call: dict[str, float] = {}
        self._cache: dict[tuple, tuple[float, list[dict]]] = {}

    # -- 对外 -------------------------------------------------------------

    def search(
        self,
        query: str,
        limit: int = 5,
        engine: str | None = None,
        near: tuple[float, float] | None = None,
    ) -> list[dict]:
        """解析地名。

        engine 决定优先用哪套数据：amap → 高德（有 key 时）；
        baidu → 百度；其余（leaflet / google）→ OSM。
        near 是当前地图视野中心（WGS-84），用来把同名结果排到前面 ——
        「断桥」全国有十几个，不给位置就只会按字母序瞎排。
        返回 [{label, detail, lat, lon, source}]，坐标一律 WGS-84。
        全部源都失败时返回空列表（调用方据此提示"没找到"）。

        实现上直接走 :meth:`search_all`：各源并发取、合并去重。
        以前这里是「按顺序试，第一个有结果的源就用」——
        Nominatim 慢且经常超时（经代理尤其敏感），串行等它
        要 6.5 秒才轮到 Photon，用户白等。并发后 2.5 秒就有结果。
        """
        return self.search_all(query, limit, engine=engine, near=near)

    def search_all(
        self,
        query: str,
        limit: int = 5,
        engine: str | None = None,
        near: tuple[float, float] | None = None,
    ) -> list[dict]:
        """把所有数据源的结果合并起来（去重后按距离排）。

        和 :meth:`search` 的区别是「一个源失败不拖垮整体」：
        Nominatim 偶尔会超时（它对代理尤其敏感），这时 Photon 的结果
        照样能用。两边的源并发去取，谁先回来算谁的，最后合并。
        """
        query = (query or "").strip()
        if not query:
            return []

        engine = (engine or "").strip().lower() or None
        near_key = (round(near[0], 1), round(near[1], 1)) if near else None
        cache_key = ("all", engine, self.amap_key is not None, query, limit, near_key)
        hit = self._cache_get(cache_key)
        if hit is not None:
            return hit

        sources = self._sources(engine)
        results: list[dict] = []
        errors: list[str] = []
        lock = threading.Lock()

        def run(name: str, fetch) -> None:
            try:
                found = fetch(query, limit, near)
            except Exception as exc:
                with lock:
                    errors.append(f"{name}: {exc}")
                return
            if not found:
                return
            with lock:
                results.extend(found)

        def merge_locked() -> list[dict]:
            """在锁内把已有结果合并、排序、截断。"""
            return _sort_by_relevance(_merge_results(list(results)), query, near)[:limit]

        # 并发取：慢源（Nominatim）超时也不耽误快源（Photon）的结果。
        #
        # **不能 join 到底**：Photon 0.9 秒就有结果，Nominatim 经代理要 6.5 秒
        # 然后超时。等所有源都结束才返回，用户要白等 6 秒 ——
        # 明明已经有能用的结果了。
        # 所以设一个「够用就好」的等待上限：先返回的源有结果就返回，
        # 慢源留着后台跑，结果回来后补进缓存。
        fast_deadline = time.monotonic() + FAST_SOURCE_WAIT
        threads = [
            threading.Thread(target=run, args=(name, fetch), daemon=True)
            for name, fetch in sources
        ]
        for thread in threads:
            thread.start()

        def wait_for_results(deadline: float) -> bool:
            """等到有结果、到截止时刻、或所有源都结束。

            **不能按顺序 join**：源列表里 Nominatim 排在前面（慢），
            先 join 它就把整个窗口耗满了 —— Photon 其实 1.9 秒就有结果，
            却要等满 2.5 秒才被看见。所以改成轮询：
            谁先出结果就用谁的，到截止时刻就撒手。

            「所有源都结束」也要提前退出：源全都返回空时
            （比如测试里的桩件）没必要再等满整个窗口。
            """
            while time.monotonic() < deadline:
                with lock:
                    if results:
                        return True
                if not any(thread.is_alive() for thread in threads):
                    break
                time.sleep(0.05)
            with lock:
                return bool(results)

        got_results = wait_for_results(fast_deadline)
        if not got_results:
            # 一个都没拿到：再等等看是不是只是慢（还没到各自的超时）
            wait_for_results(time.monotonic() + self.timeout + 2)

        with lock:
            if errors:
                log.info("地理编码源失败：%s", "；".join(errors))
            if not results:
                return []
            merged = merge_locked()
        self._cache_put(cache_key, merged)

        # 慢源可能还在跑：它回来后把更全的结果补进缓存，
        # 下次搜同一个词就能直接命中（免掉再等一次）。
        if any(thread.is_alive() for thread in threads):
            def top_up() -> None:
                for thread in threads:
                    thread.join(timeout=self.timeout + 2)
                with lock:
                    if not results:
                        return
                    fuller = merge_locked()
                if len(fuller) > len(merged):
                    self._cache_put(cache_key, fuller)

            threading.Thread(target=top_up, daemon=True).start()

        return merged

    def reverse(self, lat: float, lon: float, engine: str | None = None) -> dict | None:
        """坐标 → 地名。返回 ``{label, detail, source, hierarchy}``，全失败返回 None。

        用于给导出的视野文件起一个能看懂的名字。坐标一律按 WGS-84 传入。
        地名取尽量短的一级（区/县/市），detail 留完整地址备用。

        ``hierarchy`` 是给导出文件名用的分层地址（省/市/区/街道/地名），
        由**多个源合并**而成：哪个源先给上哪一级就用哪一级的值，
        后面的源只补空缺。实测各源可用性差别很大（Photon 最全，
        Nominatim 常超时、百度网页版被人机验证拦），所以不能只靠单一源。
        """
        try:
            lat, lon = float(lat), float(lon)
        except (TypeError, ValueError):
            return None
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return None

        engine = (engine or "").strip().lower() or None
        # 坐标保留 3 位（约百米）做缓存键：同一处的反复导出不必重复请求
        cache_key = ("reverse", engine, self.amap_key is not None, round(lat, 3), round(lon, 3))
        hit = self._cache_get(cache_key)
        if hit is not None:
            return hit[0] if hit else None

        # 第一源给 label/detail（既有行为：先到先得），各源的层级一起合并。
        # 层级够了就收手：既省时间（Nominatim 超时要等满 6 秒），
        # 也保证「先到先得」的取名行为不变。
        first: dict | None = None
        levels: list[dict] = []
        for name, fetch in self._reverse_sources(engine):
            try:
                result = fetch(lat, lon)
            except Exception as exc:  # 网络问题、返回格式不对……都当这一源失败
                log.info("反向地理编码源 %s 失败: %s", name, exc)
                continue
            if not result:
                continue
            if first is None:
                first = result
            hierarchy = result.get("hierarchy")
            if hierarchy:
                levels.append(hierarchy)
            merged = merge_hierarchy(levels)
            if _hierarchy_enough(merged):
                break

        if first is None:
            return None
        merged = merge_hierarchy(levels)
        out = dict(first)
        out["hierarchy"] = merged
        self._cache_put(cache_key, [out])
        return out

    def _reverse_sources(self, engine: str | None) -> list[tuple[str, object]]:
        """反查的数据源顺序：有 key 先用国内源，其余用 OSM。"""
        osm = [("nominatim", self._reverse_nominatim), ("photon", self._reverse_photon)]
        if engine in ("amap", "amap-js"):
            chain = [("amap", self._reverse_amap)] if self.amap_key else []
            return chain + osm
        if engine == "baidu":
            return [("baidu", self._reverse_baidu)] + osm
        chain = [("amap", self._reverse_amap)] if self.amap_key else []
        return chain + osm

    def _reverse_nominatim(self, lat: float, lon: float) -> dict | None:
        self._throttle("nominatim")
        params = urllib.parse.urlencode({
            "format": "jsonv2", "lat": lat, "lon": lon,
            "zoom": 12, "addressdetails": 1, "accept-language": NOMINATIM_LANG,
        })
        payload = self._get_json(f"{NOMINATIM_REVERSE_URL}?{params}")
        if not isinstance(payload, dict) or payload.get("error"):
            return None
        address = payload.get("address") or {}
        detail = payload.get("display_name") or ""
        label = _place_label(address, detail)
        if not label:
            return None
        # Nominatim 的 address 层级：state=省/州、county 或 city_district=区/县、
        # city=市、town/village=乡镇、suburb=街区。字段名不统一，逐个兜着取。
        hierarchy = _extract_hierarchy(address, {
            "country": "country",
            "state": "state",
            "city": "city",
            "district": "city_district",
        })
        for key in ("county", "town", "village", "suburb", "township"):
            value = _clean_level(address.get(key))
            if value:
                hierarchy.setdefault("district", value)
                break
        for key in ("road", "pedestrian", "footway", "residential", "place"):
            value = _clean_level(address.get(key))
            if value:
                hierarchy.setdefault("street", value)
                break
        name = _clean_level(address.get("attraction") or address.get("building")
                            or address.get("name") or address.get("residential"))
        if name:
            hierarchy.setdefault("name", name)
        return {"label": label, "detail": detail, "source": "nominatim",
                "hierarchy": hierarchy}

    def _reverse_photon(self, lat: float, lon: float) -> dict | None:
        self._throttle("photon")
        params = urllib.parse.urlencode(
            {"lat": lat, "lon": lon, "lang": PHOTON_LANG, "limit": 1}
        )
        payload = self._get_json(f"{PHOTON_REVERSE_URL}?{params}")
        features = (payload.get("features") or []) if isinstance(payload, dict) else []
        if not features:
            return None
        props = features[0].get("properties") or {}
        label = _place_label(props, "")
        if not label:
            return None
        detail = ", ".join(str(v) for v in (
            props.get("street"), props.get("district"), props.get("city"), props.get("country")
        ) if v)
        # 中国地址：OSM 把 city/county/district 填得参差不齐，按民政部区划表归位
        # 并补齐缺失的市/区县；国外或省名对不上时退回原字段映射，行为不变。
        hierarchy = normalize_cn_hierarchy(props)
        if not hierarchy:
            hierarchy = _extract_hierarchy(props, {
                "country": "country",
                "state": "state",
                "city": "city",
                "district": "district",
                "street": "street",
                "name": "name",
            })
            locality = _clean_level(props.get("locality"))
            if locality:
                hierarchy.setdefault("street", locality)
        return {"label": label, "detail": detail, "source": "photon",
                "hierarchy": hierarchy}

    def _reverse_amap(self, lat: float, lon: float) -> dict | None:
        self._throttle("amap")
        # 高德要 GCJ-02：从 WGS-84 转过去
        g = coords.convert(lat, lon, coords.GCJ02)
        params = urllib.parse.urlencode({
            "key": self.amap_key, "location": f"{g[1]},{g[0]}",
            "output": "json", "extensions": "base",
        })
        payload = self._get_json(f"{AMAP_REVERSE_URL}?{params}")
        if str(payload.get("status")) != "1":
            return None
        component = (payload.get("regeocode") or {}).get("addressComponent") or {}
        parts = [v for v in (component.get("city"), component.get("district"),
                             component.get("township")) if v]
        if not parts:
            return None
        label = "".join(parts[:2]) if len(parts) > 1 else parts[0]
        detail = (payload.get("regeocode") or {}).get("formatted_address") or ""
        # 高德的 addressComponent 给的是标准行政层级：province/city/district/township。
        hierarchy = _extract_hierarchy(component, {
            "country": "country",
            "state": "province",
            "city": "city",
            "district": "district",
            "street": "township",
        })
        return {"label": label, "detail": detail, "source": "amap",
                "hierarchy": hierarchy}

    def _reverse_baidu(self, lat: float, lon: float) -> dict | None:
        """百度网页版反查，免密钥。返回 BD-09 附近信息，这里只取地址文字。

        同一个端点也有人机验证（content 是 [[]] 空壳），跟搜索一样处理：
        拿不到就当这一源失败，交给后面的 Nominatim / Photon。
        """
        self._throttle("baidu")
        wgs = coords.convert(lat, lon, coords.BD09)
        params = urllib.parse.urlencode({
            "qt": "s", "wd": f"{wgs[1]},{wgs[0]}", "ie": "utf-8",
        })
        payload = self._get_json(
            f"{BAIDU_SEARCH_URL}?{params}",
            referer="https://map.baidu.com/", user_agent=BROWSER_UA,
        )
        if not isinstance(payload, dict):
            return None
        anti = (payload.get("result") or {}).get("anti_session") or {}
        if anti.get("need_recaptcha"):
            log.info("百度网页反查要求人机验证，改用后面的数据源")
            return None
        content = payload.get("content") or []
        if not content or not isinstance(content[0], dict):
            return None
        name = content[0].get("name")
        if not name:
            return None
        return {"label": name, "detail": content[0].get("addr") or "", "source": "baidu"}

    def _sources(self, engine: str | None) -> list[tuple[str, object]]:
        """按选中的地图引擎给出一串数据源，前面的优先。"""
        osm = [("nominatim", self._nominatim), ("photon", self._photon)]
        if engine in ("amap", "amap-js"):
            # 高德没有免密钥的搜索接口：配了 key 就用高德官方，
            # 没有就用 OSM（百度网页搜索现在要人机验证，等于没有）。
            chain: list[tuple[str, object]] = []
            if self.amap_key:
                chain.append(("amap", self._amap))
            return chain + osm
        if engine == "baidu":
            # 百度端点虽然常被验证码挡住，但用户既然选了百度引擎，
            # 还是先试一下（命中就用它，它对国内 POI 最准）。
            return [("baidu", self._baidu_web)] + osm
        if engine is None:
            # 老调用方不指定引擎：有高德 key 就先用高德，其余退回 OSM
            chain = [("amap", self._amap)] if self.amap_key else []
            return chain + osm
        return osm

    # -- 各数据源 ---------------------------------------------------------

    def _amap(self, query: str, limit: int, near=None) -> list[dict]:
        """高德地理编码。境内效果最好，但需要 key。返回的是 GCJ-02。"""
        self._throttle("amap")
        params = urllib.parse.urlencode(
            {"key": self.amap_key, "address": query, "output": "json"}
        )
        payload = self._get_json(f"{AMAP_URL}?{params}")
        results = []
        for item in (payload.get("geocodes") or [])[:limit]:
            location = item.get("location") or ""
            parts = location.split(",")
            if len(parts) != 2:
                continue
            try:
                lon, lat = float(parts[0]), float(parts[1])
            except ValueError:
                continue
            # 高德给的是 GCJ-02，折回 WGS-84
            lat, lon = coords.convert(lat, lon, coords.WGS84, source=coords.GCJ02)
            results.append(
                {
                    "label": item.get("formatted_address") or query,
                    "detail": item.get("formatted_address") or "",
                    "lat": round(lat, 7),
                    "lon": round(lon, 7),
                    "source": "amap",
                }
            )
        return results

    def _baidu_web(self, query: str, limit: int, near=None) -> list[dict]:
        """百度网页版的 POI 搜索，免密钥。返回的是 BD-09 墨卡托坐标。

        百度现在给这个端点挂了「人机验证」：不挂浏览器 Cookie 时
        ``content`` 里只回一个空壳，``result.anti_session.need_recaptcha``
        为 true。所以这里不用它当主源 —— 拿不到东西就当这一源失败，
        让后面的 Nominatim / Photon 顶上。
        """
        self._throttle("baidu")
        params = urllib.parse.urlencode(
            {"qt": "s", "wd": query, "rn": limit, "ie": "utf-8"}
        )
        payload = self._get_json(
            f"{BAIDU_SEARCH_URL}?{params}",
            referer="https://map.baidu.com/",
            user_agent=BROWSER_UA,
        )
        if not isinstance(payload, dict):
            return []
        # 人机验证：content 是 [[]] 这种空壳，当作失败
        anti = (payload.get("result") or {}).get("anti_session") or {}
        if anti.get("need_recaptcha"):
            log.info("百度网页搜索要求人机验证，改用后面的数据源")
            return []
        results = []
        for item in (payload.get("content") or [])[:limit]:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            x, y = item.get("x"), item.get("y")
            if not name or x is None or y is None:
                continue
            try:
                x, y = float(x), float(y)
                # 百度网页接口给的是墨卡托 ×100
                if abs(x) > 1e8 or abs(y) > 1e8:
                    x, y = x / 100.0, y / 100.0
                lat, lon = baidu_mc_to_wgs84(x, y)
            except (TypeError, ValueError):
                continue
            results.append(
                {
                    "label": name,
                    "detail": item.get("addr") or "",
                    "lat": round(lat, 7),
                    "lon": round(lon, 7),
                    "source": "baidu",
                }
            )
        return results

    def _nominatim(
        self, query: str, limit: int, near: tuple[float, float] | None = None
    ) -> list[dict]:
        """OpenStreetMap 的 Nominatim。免密钥，WGS-84。

        有 near 时加 viewbox：Nominatim 会优先返回框内的同名地点，
        「断桥」在榆林、大同、福州都有，没框就只有靠事后排序。
        """
        self._throttle("nominatim")
        params: dict[str, object] = {
            "format": "jsonv2",
            "q": query,
            # 多取一些，最后按距离筛到 limit
            "limit": max(limit, 10) if near else limit,
            "accept-language": NOMINATIM_LANG,
        }
        if near:
            # viewbox 是 left,top,right,bottom（纬度 top > bottom）。
            # Nominatim 的 viewbox 默认只是「偏置」不是过滤（bounded 不传），
            # 框内的排前面、框外的照样返回 —— 跨城搜索也能搜到。
            lat, lon = near
            span = 0.5
            params["viewbox"] = (
                f"{lon - span},{lat + span},{lon + span},{lat - span}"
            )
        payload = self._get_json(
            f"{NOMINATIM_URL}?{urllib.parse.urlencode(params)}"
        )
        results = []
        for item in payload if isinstance(payload, list) else []:
            try:
                lat, lon = float(item["lat"]), float(item["lon"])
            except (KeyError, TypeError, ValueError):
                continue
            full = item.get("display_name") or ""
            results.append(
                {
                    "label": item.get("name") or full.split(",")[0] or query,
                    "detail": full,
                    "lat": round(lat, 7),
                    "lon": round(lon, 7),
                    "source": "nominatim",
                }
            )
        return results

    def _photon(
        self, query: str, limit: int, near: tuple[float, float] | None = None
    ) -> list[dict]:
        """Photon（OSM 的另一套搜索服务）。免密钥，WGS-84。

        注意：Photon 只接受 default/de/en/fr，传 zh 会直接 400。
        有 near 时加 lat/lon 让它优先返回附近的同名地点。
        """
        self._throttle("photon")
        params: dict[str, object] = {
            "q": query,
            # 有 near 时多取一些，最后按距离排到前面（同名地点常有好几个）
            "limit": max(limit, 10) if near else limit,
            "lang": PHOTON_LANG,
        }
        if near:
            params["lat"] = near[0]
            params["lon"] = near[1]
            # **不要加 bbox**：Photon 的 bbox 是硬过滤（只返回框内的），
            # 加了在杭州搜「故宫」直接 0 条 —— 用户搜外地景点是常事。
            # 只用 lat/lon 偏置（软偏置，框外的照样返回）就够了，
            # 同名地点的先后由服务端的 _sort_by_relevance 按距离排。
            # 光靠 lat/lon 偏置对长中文查询召回一般，但跨城能搜到更重要。
        payload = self._get_json(f"{PHOTON_URL}?{urllib.parse.urlencode(params)}")
        results = []
        for feature in (payload.get("features") or [])[:limit]:
            coords_ = feature.get("geometry") or {}
            position = coords_.get("coordinates") or []
            if len(position) < 2:
                continue
            try:
                lon, lat = float(position[0]), float(position[1])
            except (TypeError, ValueError):
                continue
            props = feature.get("properties") or {}
            label = props.get("name") or query
            detail = ", ".join(
                str(part)
                for part in (props.get("street"), props.get("district"), props.get("city"))
                if part
            )
            results.append(
                {
                    "label": label,
                    "detail": detail,
                    "lat": round(lat, 7),
                    "lon": round(lon, 7),
                    "source": "photon",
                }
            )
        return results

    # -- 内部工具 ---------------------------------------------------------

    def _get_json(self, url: str, referer: str | None = None, user_agent: str | None = None):
        headers = {"User-Agent": user_agent or USER_AGENT, "Accept": "application/json"}
        if referer:
            headers["Referer"] = referer
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            body = response.read()
        return json.loads(body.decode("utf-8"))

    def _throttle(self, source: str) -> None:
        """同一个源两次请求之间至少隔 MIN_INTERVAL 秒。

        **限流是按源算的，不是全局互斥** —— 以前用一把全局锁，
        锁住期间还在 sleep 等限流窗口，于是 Nominatim 在等窗口时
        把锁占着，Photon 只能排队：两个源实际还是串行，
        搜索要多等 6 秒（实测 7.1 秒，其中 Photon 自己只要 0.9 秒）。

        改成每个源一把锁：同一源的请求仍然严格间隔开（满足
        Nominatim「每秒最多一次」的使用政策），不同源互不阻塞。
        """
        lock = self._throttle_locks.setdefault(source, threading.Lock())
        with lock:
            now = time.monotonic()
            last = self._last_call.get(source, 0.0)
            wait = MIN_INTERVAL - (now - last)
            if wait > 0:
                time.sleep(wait)
                now = time.monotonic()
            self._last_call[source] = now

    def _cache_get(self, key: tuple) -> list[dict] | None:
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                return None
            stamp, results = entry
            if time.monotonic() - stamp > CACHE_TTL:
                self._cache.pop(key, None)
                return None
            return results

    def _cache_put(self, key: tuple, results: list[dict]) -> None:
        with self._lock:
            if len(self._cache) >= CACHE_MAX:
                oldest = min(self._cache, key=lambda k: self._cache[k][0])
                self._cache.pop(oldest, None)
            self._cache[key] = (time.monotonic(), results)


def search(
    query: str,
    limit: int = 5,
    amap_key: str | None = None,
    near: tuple[float, float] | None = None,
) -> list[dict]:
    """一次性查询（不保留缓存）。"""
    return Geocoder(amap_key=amap_key).search(query, limit, near=near)


# ---------------------------------------------------------------------------
# 目录名地名解析器（给证据索引的 place_resolver 用）
# ---------------------------------------------------------------------------

# 连续失败的 token 查询达到这个数就熔断：目录名地名的查询全靠外网
# （Nominatim / Photon），离线或 CI 上每次 reindex 都白等 6 秒超时不可接受。
FAILURE_THRESHOLD = 3
# 熔断持续时长：过了这段时间再试一次（网络可能恢复了）
BLOCK_SECONDS = 900.0
# 查询失败的结果缓存这么久；过期后允许重试。成功结果永久缓存——
# 目录名不变，解析结果也不会变。
FAILED_TTL = 600.0


class FolderPlaceResolver:
    """把目录名里的地名 token 解析成坐标，带缓存与熔断。

    证据索引（``evidence.EvidenceIndex``）的 ``place_resolver`` 就是它：
    目录名「云南行程」抽出「云南」，这里查外网拿到坐标，作为
    「目录地名」候选。三个保护缺一不可：

    * **缓存**：同一目录几十张待确认照片会触发几十次同名 token 查询，
      不缓存就是几十次外网请求。
    * **负缓存**：查不到的地名（「IMG」「新建文件夹」）也记下来，
      不然每次 reindex 都要重新撞一遍外网。
    * **熔断**：连续 ``FAILURE_THRESHOLD`` 个 token 全失败（离线、断网）
      就停 ``BLOCK_SECONDS`` 秒——只牺牲一次恢复机会，不让每次
      请求都陪外网超时。
    """

    def __init__(
        self,
        geocoder: Geocoder | None = None,
        near_provider: Callable[[], tuple[float, float] | None] | None = None,
    ):
        # geocoder 惰性建：调用方常在启动路径上构造 resolver，
        # 而 Geocoder 本身轻（纯 urllib），这里允许外部注入复用实例
        self._geocoder = geocoder
        self.near_provider = near_provider
        self._lock = threading.Lock()
        # token → (解析时间, 坐标或 None)。None 是负缓存。
        self._cache: dict[str, tuple[float, tuple[float, float] | None]] = {}
        self._consecutive_failures = 0
        self._blocked_until = 0.0

    def _geocoder_instance(self) -> Geocoder:
        if self._geocoder is None:
            self._geocoder = Geocoder()
        return self._geocoder

    def __call__(self, token: str) -> tuple[float, float] | None:
        """解析一个地名 token；查不到返回 None（安静降级）。"""
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(token)
            if cached is not None:
                at, point = cached
                # 成功永久有效；失败过期后允许重试
                if point is not None or now - at < FAILED_TTL:
                    return point
            if now < self._blocked_until:
                return None

        near = None
        if self.near_provider is not None:
            try:
                near = self.near_provider()
            except Exception:  # noqa: BLE001 —— near 只是排序偏好，失败不拦查询
                near = None
        try:
            results = self._geocoder_instance().search(
                token, limit=1, engine=None, near=near
            )
            point = (results[0]["lat"], results[0]["lon"]) if results else None
        except Exception:  # noqa: BLE001 —— 网络故障安静降级，绝不拖垮主流程
            point = None

        with self._lock:
            self._cache[token] = (time.monotonic(), point)
            if point is None:
                self._consecutive_failures += 1
                if self._consecutive_failures >= FAILURE_THRESHOLD:
                    self._blocked_until = time.monotonic() + BLOCK_SECONDS
            else:
                self._consecutive_failures = 0
        return point
