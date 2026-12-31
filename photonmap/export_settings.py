# -*- coding: utf-8 -*-
"""导出文件保存位置与桌面端服务端落盘（落在 launcher.json）。

背景（2026-12-29）：桌面窗口里地图左上角「导出」原来走浏览器 `<a download>`，
而 pywebview 默认 ``ALLOW_DOWNLOADS = False`` 会把下载静默取消，界面却提示
「已导出」。现在桌面模式改由服务端写到「导出文件位置」指定的目录（默认系统
「下载」目录），并把真实路径回报给页面；浏览器网页模式的默认下载行为不变。

只用标准库，不 import launcher（避免拉进 tkinter，供服务端与测试共用）。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

from .credentials import config_path
from .fsutil import replace_with_retry

ALLOWED_EXTENSIONS = (".kml", ".geojson", ".json")
MAX_CONTENT_BYTES = 64 * 1024 * 1024  # 64 MB 纯文本足够覆盖视野导出
MAX_FILENAME_LEN = 120

_LOCK = threading.Lock()
_ILLEGAL_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_DOWNLOADS_GUID = "{374DE290-123F-4565-9164-39C4925E467B}"


def default_download_dir() -> Path:
    """系统「下载」文件夹：Windows 读 Shell Folders（已展开绝对路径），失败回退 ~/Downloads。"""
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders",
            ) as key:
                raw, _ = winreg.QueryValueEx(key, _DOWNLOADS_GUID)
            expanded = Path(os.path.expandvars(str(raw)))
            if "%" not in str(expanded) and str(expanded).strip():
                return expanded
        except Exception:  # 注册表不可读时回退默认位置
            pass
    return Path.home() / "Downloads"


def _read_config(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load_export_prefs() -> dict:
    """读导出位置设置：未配置或配置为空串时用默认下载目录。"""
    data = _read_config(config_path())
    raw_dir = data.get("export_dir")
    configured = raw_dir.strip() if isinstance(raw_dir, str) else ""
    default_dir = default_download_dir()
    effective = Path(configured) if configured else default_dir
    return {
        "export_dir": str(effective),
        "configured_dir": configured,
        "default_dir": str(default_dir),
        "ask_each_time": data.get("export_ask_each_time") is True,
    }


def _atomic_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        replace_with_retry(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def save_export_prefs(
    *, export_dir: str | None = None, ask_each_time: bool | None = None
) -> dict:
    """合并写入导出设置到 launcher.json（保留 folders/exclude_dirs/credentials 等字段）。

    ``export_dir=None`` 表示不改动；传空字符串 ``""`` 表示清除自定义目录、恢复默认。
    非空 ``export_dir`` 会创建目录并落成绝对路径。
    """
    if export_dir is not None:
        if not isinstance(export_dir, str):
            raise ValueError("导出目录必须是字符串")
        if len(export_dir) > 1024 or "\x00" in export_dir:
            raise ValueError("导出目录路径不合法")
        cleaned = export_dir.strip()
        if cleaned:
            target = Path(os.path.expandvars(cleaned)).expanduser()
            target.mkdir(parents=True, exist_ok=True)
            if not target.is_dir():
                raise ValueError(f"不是文件夹：{target}")
            cleaned = str(target.resolve())
    if ask_each_time is not None and not isinstance(ask_each_time, bool):
        raise ValueError("ask_each_time 必须是布尔值")

    path = config_path()
    with _LOCK:
        payload = _read_config(path)
        if export_dir is not None:
            if cleaned:
                payload["export_dir"] = cleaned
            else:
                payload.pop("export_dir", None)
        if ask_each_time is not None:
            if ask_each_time:
                payload["export_ask_each_time"] = True
            else:
                payload.pop("export_ask_each_time", None)
        _atomic_write(path, payload)
    return load_export_prefs()


def clean_export_filename(filename: str) -> str:
    """把任意输入文件名收敛成安全的纯文件名（无目录部分、白名单后缀、限长）。

    只取最后一段（同时兼容 ``/`` 与 ``\\``），防止 ``../../foo.kml`` 写出目标目录。
    """
    if not isinstance(filename, str):
        raise ValueError("文件名必须是字符串")
    base = filename.replace("\\", "/").split("/")[-1]
    base = _ILLEGAL_CHARS.sub("", base).strip().strip(".")
    base = re.sub(r"\s+", " ", base)
    if len(base) > MAX_FILENAME_LEN:
        dot = base.rfind(".")
        ext = base[dot:] if dot > 0 else ""
        keep = max(1, MAX_FILENAME_LEN - len(ext))
        base = (base[:dot][:keep] if ext else base[:MAX_FILENAME_LEN]) + ext
    if len(base) < 3 or Path(base).suffix.lower() not in ALLOWED_EXTENSIONS:
        raise ValueError("只支持导出 .kml、.geojson 或 .json 文件")
    stem = base[: -len(Path(base).suffix)]
    if not stem:
        stem = "export"
        base = stem + Path(base).suffix
    return base


def write_export_file(
    filename: str, content: str, *, target_dir: Path | None = None
) -> Path:
    """把导出文本写入目标目录；同名文件自动加 ``-2``/``-3`` 序号，绝不覆盖旧文件。"""
    name = clean_export_filename(filename)
    if not isinstance(content, str):
        raise ValueError("导出内容必须是字符串")
    size = len(content.encode("utf-8"))
    if size > MAX_CONTENT_BYTES:
        raise ValueError("导出内容超过 64 MB 上限")

    folder = Path(target_dir) if target_dir is not None else Path(load_export_prefs()["export_dir"])
    folder.mkdir(parents=True, exist_ok=True)
    folder = folder.resolve()
    if not folder.is_dir():
        raise ValueError(f"导出目录不可用：{folder}")

    ext = Path(name).suffix
    stem = name[: -len(ext)]
    for seq in range(1, 1000):
        candidate = folder / (name if seq == 1 else f"{stem}-{seq}{ext}")
        try:
            with open(candidate, "x", encoding="utf-8", newline="\n") as fh:
                fh.write(content)
            return candidate
        except FileExistsError:
            continue
        except OSError:
            try:
                if candidate.exists() and candidate.stat().st_size == 0:
                    candidate.unlink()
            except OSError:
                pass
            raise
    raise ValueError(f"同名文件过多，无法分配新文件名：{name}")


def reveal_export_file(raw_path: str, extra_roots: list[Path] | None = None) -> Path:
    """在系统文件管理器里选中已导出的文件。

    安全边界：只允许当前生效导出目录内（或本次导出临时选定的目录内）、
    白名单后缀且真实存在的文件，防止接口被滥用去定位/启动任意路径文件。

    ``extra_roots`` 是「本次导出临时选中的目录」——右键导出让用户现选文件夹后，
    文件不在全局导出目录里，但确实是用户自己刚授权的位置，要能打开。
    """
    if not isinstance(raw_path, str) or not raw_path.strip() or len(raw_path) > 4096:
        raise ValueError("文件路径不合法")
    target = Path(raw_path.strip()).resolve()
    if target.suffix.lower() not in ALLOWED_EXTENSIONS or not target.is_file():
        raise ValueError("文件不存在或不是支持的导出文件")
    roots = [Path(load_export_prefs()["export_dir"]).resolve()]
    for item in extra_roots or []:
        try:
            roots.append(Path(item).resolve())
        except (OSError, ValueError):
            continue
    if not any(target.is_relative_to(base) for base in roots):
        raise ValueError("只能打开导出目录里的文件")

    if sys.platform == "win32":
        subprocess.Popen(["explorer.exe", f"/select,{target}"])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target.parent)])
    return target
