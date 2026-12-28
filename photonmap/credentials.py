# -*- coding: utf-8 -*-
"""地图引擎凭据的服务端持久化（落在 launcher.json 的 credentials 字段）。

以前三个密钥只存在页面 localStorage 里：清浏览器缓存、换浏览器、
或者桌面程序换用 WebView2 存储，密钥就全没了。
现在密钥与照片目录、排除子文件夹放在同一份 launcher.json 里：
安装包覆盖升级不会动 %LOCALAPPDATA%\\photonmap\\launcher.json。

这个模块只用标准库，不 import launcher（避免拉进 tkinter，供服务端与测试共用）。
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from .fsutil import replace_with_retry

# 与 engine_options / 前端 option 名一致：百度 AK、高德 JS Key、高德安全密钥
CREDENTIAL_KEYS = ("ak", "amap_js_key", "amap_js_code")

_LOCK = threading.Lock()


def config_path() -> Path:
    """与 launcher._config_path()、api.photos._settings_path() 同一路径。"""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "photonmap" / "launcher.json"


def _read_config(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load_saved_credentials() -> dict:
    """读出已保存的凭据（缺哪个就不给哪个，读取失败返回空 dict）。"""
    saved = _read_config(config_path()).get("credentials")
    if not isinstance(saved, dict):
        return {}
    return {
        name: saved[name].strip()
        for name in CREDENTIAL_KEYS
        if isinstance(saved.get(name), str) and saved[name].strip()
    }


def save_credentials(credentials: dict) -> dict:
    """把凭据合并写入 launcher.json（原子替换，保留其它配置项）。

    只处理 CREDENTIAL_KEYS 里出现在 credentials 中的键：
    - 非空字符串：写入（去掉首尾空白）；
    - 空字符串：显式清除这一项；
    - 没传的名字：保持原值不动。

    返回合并后的完整凭据 dict。写盘失败抛 OSError，由调用方决定怎么提示。
    """
    if not isinstance(credentials, dict):
        raise ValueError("credentials 必须是 dict")
    path = config_path()
    with _LOCK:
        payload = _read_config(path)
        merged = load_saved_credentials()
        for name in CREDENTIAL_KEYS:
            if name not in credentials:
                continue
            value = credentials[name]
            if not isinstance(value, str):
                raise ValueError(f"凭据 {name} 必须是字符串")
            value = value.strip()
            if value:
                merged[name] = value
            else:
                merged.pop(name, None)
        payload["credentials"] = merged
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(
            f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            replace_with_retry(tmp, path)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
    return merged
