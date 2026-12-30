"""地理编码：地名搜索与逆地理。

从 :mod:`photonmap.live` 的 LiveHandler 拆出来（2026-12-04）。
"""

from __future__ import annotations

import logging
from urllib.parse import parse_qs

from .common import ENGINES

log = logging.getLogger("photonmap.server")


def _parse_near(lat_text: str, lon_text: str) -> tuple[float, float] | None:
    """解析前端传来的视野中心（WGS-84）；不合法就当没有。"""
    try:
        lat = float(lat_text)
        lon = float(lon_text)
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return lat, lon


class GeocodeApi:
    """地理编码：地名搜索与逆地理。"""


    # -- 各个响应 ---------------------------------------------------------

    def _geocode_payload(self, parsed) -> dict:
        """地址搜索。坐标一律 WGS-84，由前端按当前底图的基准换算。"""
        params = parse_qs(parsed.query)
        query = params.get("q", [""])[0].strip()
        if not query:
            return {"ok": False, "error": "缺少搜索词"}
        limit = params.get("limit", ["5"])[0]
        try:
            limit = max(1, min(10, int(limit)))
        except (TypeError, ValueError):
            limit = 5
        # 搜索跟着当前选中的地图引擎走：高德/百度用国内 POI，其余用 OSM
        engine = params.get("engine", [""])[0].strip().lower()
        if engine not in ENGINES:
            engine = None
        # 当前视野中心（WGS-84）：同名地点用来排优先级
        near = _parse_near(params.get("lat", [""])[0], params.get("lon", [""])[0])
        # 用 search_all：各源并发取、合并去重。Nominatim 偶尔超时，
        # 但 Photon 的结果照样能用 —— 「一个源失败就整个搜不到」太脆。
        results = self.server.geocoder.search_all(
            query, limit, engine=engine, near=near
        )
        return {
            "ok": True,
            "query": query,
            "engine": engine or "",
            "results": results,
            "source": results[0]["source"] if results else "",
        }

    def _geocode_reverse_payload(self, parsed) -> dict:
        """坐标 → 地名，用于给导出的视野文件命名。坐标一律 WGS-84。"""
        query = parse_qs(parsed.query)
        try:
            lat = float(query.get("lat", [""])[0])
            lon = float(query.get("lon", [""])[0])
        except (TypeError, ValueError):
            return {"ok": False, "error": "坐标无效"}
        engine = query.get("engine", [""])[0].strip().lower()
        if engine not in ENGINES:
            engine = None
        result = self.server.geocoder.reverse(lat, lon, engine=engine)
        if result is None:
            return {"ok": False, "label": "", "error": "反查不到地名"}
        # hierarchy 是分层地址（省/市/区/街道/地名），给导出文件名拼段用；
        # 缺级就少一段，前端负责跳过空段。
        return {"ok": True, "label": result["label"], "detail": result.get("detail", ""),
                "source": result.get("source", ""),
                "hierarchy": result.get("hierarchy") or {}}

