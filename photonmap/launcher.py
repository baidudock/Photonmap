"""双击启动器：选照片目录 → 起本地服务 → 打开浏览器。

这个模块只在 GUI 里用；命令行仍然走 cli.py。
"""

from __future__ import annotations

import ctypes
import json
import logging
import logging.handlers
import os
import socket
import sys
import threading
import time
import tkinter as tk
import traceback
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .credentials import load_saved_credentials, save_credentials as _save_credentials_file
from .tiles import tiles_with_max_zoom
from .server import Watcher, build_server

_LOG_NAME = "launcher.log"

# 页面关闭后的宽限期（刷新页面会立刻重新连上，不能一收到就退）
BYE_GRACE = 5.0
# 启动后多久还没等到浏览器连上就放弃（浏览器没打开成功时别留下隐形常驻进程）
CONNECT_TIMEOUT = 120.0
# 长时间没有任何请求（比如浏览器崩溃没发关停信号）就自动退出
IDLE_TIMEOUT = 900.0


def _should_stop(
    now: float,
    ready_at: float,
    last_activity: float,
    bye_at: float | None,
) -> bool:
    """启动器是否该退出：页面关了、一直没连上，或长时间没有请求。"""
    if bye_at is not None and now - bye_at > BYE_GRACE and now - last_activity > BYE_GRACE:
        return True
    if last_activity <= ready_at and now - ready_at > CONNECT_TIMEOUT:
        return True
    return now - last_activity > IDLE_TIMEOUT


def find_free_port(host: str = "127.0.0.1", preferred: int = 8765) -> int:
    """优先用 preferred；被占用就试 preferred+1…+9，最后才让系统随便给一个。

    不直接用系统随机端口，是为了让地址稳定（127.0.0.1:8766 这种比
    59257 好记，也不至于每次启动都变）。
    """
    for port in [preferred, *range(preferred + 1, preferred + 10)]:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind((host, port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((host, 0))
        return int(probe.getsockname()[1])


def _log_dir() -> Path:
    """日志目录，跟派生资源一样放在用户缓存下。"""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "photonmap"


def _write_log(lines: list[str]) -> None:
    """无控制台的 exe 里，异常只能落到文件。"""
    try:
        path = _log_dir() / _LOG_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(time.strftime("%Y-%m-%d %H:%M:%S\n"))
            handle.writelines(lines)
            handle.write("\n")
    except Exception:  # pragma: no cover - 日志写不进去也不能再炸
        pass


def _setup_logging() -> None:
    """把服务端日志落到文件里。

    打包后的 exe 没有控制台，`logging` 默认写到 stderr（为 None），
    请求里抛的异常（比如某张图解码失败）就彻底看不见了。
    """
    root_logger = logging.getLogger()
    if getattr(root_logger, "_photonmap_file", False):
        return
    root_logger._photonmap_file = True
    root_logger.setLevel(logging.INFO)
    try:
        path = _log_dir() / "server.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8"
        )
    except OSError:
        return
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    root_logger.addHandler(handler)


def _config_path() -> Path:
    return _log_dir() / "launcher.json"


def _load_saved_folders() -> list[Path]:
    """上次打开过的照片文件夹（都还存在才用）。"""
    try:
        data = json.loads(_config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    folders = data.get("folders") if isinstance(data, dict) else None
    if not isinstance(folders, list):
        return []
    result: list[Path] = []
    for item in folders:
        if not isinstance(item, str):
            continue
        path = Path(item)
        if path.is_dir() and path not in result:
            result.append(path)
    return result


def _load_saved_excludes() -> list[Path]:
    """上次在设置里排除的子文件夹（都还存在才用）。"""
    try:
        data = json.loads(_config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data.get("exclude_dirs") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    result: list[Path] = []
    for item in items:
        if not isinstance(item, str):
            continue
        path = Path(item)
        if path.is_dir() and path not in result:
            result.append(path)
    return result


def _save_folders(folders, exclude_dirs=None) -> None:
    """保存照片目录与排除的子文件夹。

    `exclude_dirs=None` 时保留 launcher.json 里已有的排除项，
    这样既有的调用方（只传 folders）不会把用户设置抹掉。
    """
    try:
        path = _config_path()
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old = {}
        payload = dict(old) if isinstance(old, dict) else {}
        payload["folders"] = [str(Path(item)) for item in folders]
        if exclude_dirs is not None:
            payload["exclude_dirs"] = [str(Path(item)) for item in exclude_dirs]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


# 地图引擎凭据持久化在 credentials.py（纯标准库，服务端 API 也共用这一份），
# 落到 %LOCALAPPDATA%\photonmap\launcher.json，不再只依赖 localStorage。
def _load_saved_credentials() -> dict:
    return load_saved_credentials()


def _save_credentials(credentials: dict) -> None:
    """保存地图引擎凭据；启动器写配置失败不阻断启动。"""
    try:
        _save_credentials_file(credentials)
    except (OSError, ValueError):
        pass


def _log_exception() -> None:
    """把当前异常（traceback）追加到日志。"""
    _write_log(traceback.format_exc().splitlines(keepends=True))


class LauncherServer:
    """包一层 build_server + Watcher，给出可启动、可停止、可重复停止的服务。"""

    def __init__(
        self,
        root: Path | str | list,
        host: str = "127.0.0.1",
        port: int | None = None,
        workdir: Path | None = None,
        poll_seconds: float = 2.0,
        progress=None,
        exclude_dirs=None,
        credentials=None,
    ) -> None:
        roots = [Path(item) for item in (root if isinstance(root, (list, tuple)) else [root])]
        missing = [item for item in roots if not item.exists()]
        roots = [item for item in roots if item.exists()]
        if not roots:
            raise FileNotFoundError(f"照片目录不存在: {missing[0] if missing else root}")
        self._poll_seconds = max(0.5, poll_seconds)
        self._port = find_free_port(host, 8765) if port is None else port
        self._progress = progress
        # 地图引擎凭据：调用方给的优先，其次是上次保存的。
        # 以前这里一个都不传 —— 桌面模式永远拿不到密钥，只能靠浏览器
        # localStorage，浏览器清一次缓存就全没了（2026-12-28 用户丢了三个密钥）。
        creds = dict(_load_saved_credentials())
        if credentials:
            creds.update({k: v for k, v in credentials.items() if v})
        self.server = build_server(
            roots,
            tiles=tiles_with_max_zoom(18),
            workdir=Path(workdir) if workdir else None,
            host=host,
            port=self._port,
            poll_ms=int(self._poll_seconds * 1000),
            progress=progress,
            exclude_dirs=[Path(item) for item in (exclude_dirs or [])],
            baidu_ak=creds.get("ak"),
            api_key=creds.get("api_key"),
            amap_js_key=creds.get("amap_js_key"),
            amap_js_code=creds.get("amap_js_code"),
            # 目录大时不等全部扫完：服务先起来，照片在后台陆续出现。
            # 以前要等所有缩略图生成完才建服务 —— 几千张的目录用户只能
            # 对着一个打不开的窗口干等。
            background_scan=True,
        )
        self._watcher: Watcher | None = None
        self._thread: threading.Thread | None = None
        self._started = False

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}/"

    def start(self) -> None:
        if self._started:
            return
        self._watcher = Watcher(self.server.library, self._poll_seconds)
        self._watcher.start()
        self.server.watcher = self._watcher
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()
        self._started = True

    def start_scan(self) -> None:
        """启动目录扫描（照片一批批出现）。

        **要在浏览器打开之后调**：先让用户看到页面（哪怕照片还没加载），
        再慢慢加载 —— 而不是让用户对着一个打不开的窗口干等。
        """
        self.server.start_deferred_scan(progress=self._progress)

    def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        watcher = getattr(self.server, "watcher", self._watcher)
        if watcher is not None:
            watcher.stop()
        self._watcher = None
        self.server.shutdown()
        self.server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


def _eta_text(done: int, total: int, started: float | None) -> str:
    """估算还要多久（秒）。

    按已用时间与已完成比例线性外推。前几张慢一些（要建线程池），
    所以估出来的数偏保守 —— 宁可估得久一点，也不要给用户一个跳来跳去的数。
    """
    if started is None or done <= 0 or total <= 0 or done >= total:
        return ""
    elapsed = time.monotonic() - started
    if elapsed <= 0:
        return ""
    per_item = elapsed / done
    remain = max(0, total - done) * per_item
    if remain < 1:
        return "即将完成"
    if remain < 60:
        return "预计还需 %d 秒" % int(remain + 0.5)
    return "预计还需 %d 分钟" % int(remain / 60 + 0.5)


def _progress_text(progress: dict) -> str:
    """启动窗口里的进度文案。

    关键是要让用户知道「**可以先看**」—— 照片在后台一批批出现，
    不用干等到全部加载完。
    """
    done = progress.get("done") or 0
    total = progress.get("total") or 0
    if not total:
        return "正在扫描照片…"
    eta = _eta_text(done, total, progress.get("started"))
    head = "正在加载照片 %d/%d" % (done, total)
    if eta:
        head += "，" + eta
    return head + "\n可以先看地图，后台会继续加载。"


def _show_progress(server, progress: dict | None = None) -> bool:
    """后台加载还在进行吗？

    True 就把启动窗口留着显示进度，False 就收起来。

    两个来源：服务端的 loading_state 是权威的；progress 字典是
    「扫描回调报上来的」数据 —— 目录还没扫完时服务端还不知道总数，
    这时用 progress 显示「正在扫描…」。
    """
    try:
        state = server.server.library.loading_state()
    except Exception:
        state = {}
    if state.get("active"):
        return True
    if progress and progress.get("total") and progress.get("done", 0) < progress["total"]:
        return True
    return False


def _boot(
    root_path: Path,
    progress,
    state: dict,
    on_done,
    workdir: Path | None = None,
    exclude_dirs=None,
) -> threading.Thread:
    """后台线程里建服务；结果写进 state，最后调 on_done()（可能在工作线程里）。"""

    def worker() -> None:
        try:
            server = LauncherServer(
                root_path,
                workdir=workdir,
                progress=progress,
                exclude_dirs=exclude_dirs,
            )
            server.start()
        except Exception as exc:
            state["error"] = exc
            state["server"] = None
        else:
            state["error"] = None
            state["server"] = server
        finally:
            on_done()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    return thread


def _ask_directory() -> str:
    """弹文件夹选择框；取消返回空串。

    用自绘的选择器（photonmap.folder_picker）：系统自带的 askdirectory 左侧
    只有「快速访问」，不列盘符，用户反馈「只能选 C 盘」。
    """
    from .folder_picker import pick_directory

    return pick_directory(title="选择照片目录")


def _error_box(message: str) -> None:
    """出错时弹一个消息框（打包成无控制台窗口后没有别的地方可看）。"""
    messagebox.showerror("PhotonMap", message)


def _enable_dpi_awareness() -> None:
    """Windows 高分屏下别让窗口糊掉。要在建任何 Tk 窗口之前调用。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # pragma: no cover - 非 Windows 或旧系统
        pass


def run_gui(root_path, initial_open: bool = True) -> None:
    """先出窗口，再在后台扫描目录；关窗即停止服务。"""
    roots = [Path(item) for item in (root_path if isinstance(root_path, (list, tuple)) else [root_path])]
    root = tk.Tk()
    root.title("PhotonMap 照片地图")
    root.resizable(False, False)

    frame = ttk.Frame(root, padding=16)
    frame.pack(fill="both", expand=True)

    status_var = tk.StringVar(value="正在扫描照片…")
    url_var = tk.StringVar(value="")
    progress = {"done": 0, "total": 0, "started": None}
    state: dict = {"server": None, "error": None, "opened": False, "scanning": False}
    stopped = {"value": False}

    ttk.Label(frame, text="照片目录").grid(row=0, column=0, sticky="w")
    ttk.Label(frame, text="；".join(str(item) for item in roots), wraplength=380).grid(
        row=0, column=1, sticky="w", padx=(8, 0)
    )
    ttk.Label(frame, text="状态").grid(row=1, column=0, sticky="w", pady=(8, 0))
    ttk.Label(frame, textvariable=status_var, wraplength=380, justify="left").grid(
        row=1, column=1, sticky="w", padx=(8, 0), pady=(8, 0)
    )
    ttk.Label(frame, text="访问地址").grid(row=2, column=0, sticky="w", pady=(8, 0))
    ttk.Entry(frame, textvariable=url_var, state="readonly", width=42).grid(
        row=2, column=1, sticky="we", padx=(8, 0), pady=(8, 0)
    )

    buttons = ttk.Frame(frame)
    buttons.grid(row=3, column=0, columnspan=2, sticky="e", pady=(16, 0))

    def open_page() -> None:
        url = url_var.get()
        if url:
            webbrowser.open(url)

    def stop_app() -> None:
        if stopped["value"]:
            return
        stopped["value"] = True
        server = state.get("server")
        if server is not None:
            try:
                server.stop()
            except Exception:
                _log_exception()
        root.destroy()

    def on_callback_error(exc_type, exc_value, exc_tb) -> None:
        _write_log(traceback.format_exception(exc_type, exc_value, exc_tb))
        _error_box(f"操作失败：{exc_value}")

    ttk.Button(buttons, text="打开网页", command=open_page).pack(side="left", padx=(0, 8))
    ttk.Button(buttons, text="停止", command=stop_app).pack(side="left")

    root.protocol("WM_DELETE_WINDOW", stop_app)
    root.report_callback_exception = on_callback_error

    def report(done: int, total: int) -> None:
        progress["done"] = done
        progress["total"] = total
        # 记一下开始时间，用来估算还要多久
        if progress["started"] is None:
            progress["started"] = time.monotonic()

    def poll() -> None:
        if stopped["value"]:
            return
        error = state.get("error")
        if error is not None:
            _error_box(f"启动失败：{error}")
            stop_app()
            return
        server = state.get("server")
        if server is not None:
            url_var.set(server.url)
            if initial_open and not state.get("opened"):
                state["opened"] = True
                root.after(300, open_page)
            # **浏览器打开之后**才开始扫目录：先让用户看到页面，
            # 照片再一批批出现 —— 而不是让用户对着一个打不开的窗口干等。
            if not state.get("scanning"):
                state["scanning"] = True
                server.start_scan()
            saved = {"roots": [str(item) for item in server.server.library.roots]}
            _save_folders(server.server.library.roots)
            root.after(1000, monitor, server, time.monotonic(), saved)
            # 加载还在继续就把窗口留着，显示进度；加载完了才收起来。
            # （服务是「先起来、后台加载」，浏览器已经能看了。）
            if _show_progress(server, progress):
                status_var.set(_progress_text(progress))
                root.after(300, poll)
                return
            status_var.set("加载完成")
            root.after(300, root.withdraw)
            return
        if progress["total"]:
            status_var.set(_progress_text(progress))
        root.after(200, poll)

    def monitor(launcher_server, ready_at: float, saved: dict) -> None:
        """盯住网页是否还活着：网页关了就把服务和进程一起收掉。"""
        if stopped["value"]:
            return
        live = launcher_server.server
        roots_now = [str(item) for item in getattr(live.library, "roots", [])]
        if roots_now and roots_now != saved["roots"]:
            saved["roots"] = roots_now
            _save_folders(live.library.roots)
        now = time.monotonic()
        last = getattr(live, "last_activity", ready_at)
        bye_at = getattr(live, "bye_at", None)
        if _should_stop(now, ready_at, last, bye_at):
            stop_app()
            return
        root.after(1000, monitor, launcher_server, ready_at, saved)

    _boot(roots, report, state, lambda: None, exclude_dirs=_load_saved_excludes())
    root.after(200, poll)
    root.mainloop()


def _run(argv: list[str] | None = None, dialog=None) -> int:
    argv = list(sys.argv if argv is None else argv)
    dialog = dialog or _ask_directory
    folders: list[Path] = []
    if len(argv) > 1 and argv[1].strip():
        folders = [Path(argv[1].strip())]
    else:
        folders = _load_saved_folders()
        if not folders:
            choice = dialog()
            if not choice:
                return 0
            folders = [Path(choice)]

    valid = [item for item in folders if item.is_dir()]
    if not valid:
        _error_box(f"照片目录不存在：{folders[0]}")
        return 1
    run_gui(valid)
    return 0


def main(argv: list[str] | None = None, dialog=None) -> int:
    """入口：给了目录参数就用它，否则弹选择框。"""
    _setup_logging()
    _enable_dpi_awareness()
    try:
        return _run(argv, dialog)
    except Exception as exc:
        _log_exception()
        _error_box(f"启动器出错：{exc}\n日志：{_log_dir() / _LOG_NAME}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
