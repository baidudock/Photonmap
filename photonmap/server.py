"""photonmap 本地服务入口。

实现拆在 :mod:`photonmap.library`（照片库）与 :mod:`photonmap.live`
（HTTP 服务）里；这里继续导出原有的公共名字，保持
``from photonmap.server import ...`` 可用。

**只导出公开名。** 下划线开头的名字表示「模块内部」，从兼容层再导出
等于取消了这个约定（2026-12-04 收敛）。要那些私有名就从真实模块导入：

- ``photonmap.library``：``_entry_from_json`` / ``_record_to_json`` /
  ``_file_stamp`` / ``_shift_row`` 等
- ``photonmap.live``：``_FullCache`` / ``_PhotosCache`` / ``_prune_cache`` 等
"""

from __future__ import annotations

# 照片库层
from .library import (
    ASSET_PREFIX,
    PhotoLibrary,
    asset_key,
)

# HTTP 服务层
# 搬去 photonmap/api/ 的常量与函数（2026-12-04 拆分 LiveHandler 时动的）：
# 它们原先在 live.py 里，现在住在 api.common，live 又从那儿转出来。
from .api.common import (
    AMAP_TILES,
    ENGINES,
    FULL_MAX_SIZE,
    GOOGLE_TILES,
    MIME_TYPES,
    encode_full_image,
)
from .live import (
    FULL_CACHE_BYTES,
    FULL_CACHE_SIZE,
    GZIP_MIN_SIZE,
    LOOPBACK_HOSTS,
    TRANSCODE_CACHE_BYTES,
    LiveHandler,
    LiveServer,
    TokenStore,
    Watcher,
    build_server,
    default_tile_system,
    default_workdir,
    install_static_files,
    make_env,
    render_engine_page,
    render_shell,
    serve,
)

# 兼容：这些名字以前可以直接从 photonmap.server 拿到，继续 re-export。
from . import coords
from .exif_reader import read_exif, read_photo
from .exporters.html_base import COORD_LABELS, TEMPLATE_DIR, photo_row
from .ffmpeg_tools import extract_frame, transcode_h264
from .fsutil import copy_with_retry, replace_with_retry, write_text_atomic
from .geocode import Geocoder
from .geo import prepare_timeline, suggest_sorted
from .groups import build_groups, infer
from .imaging import extract_livp_video, open_image
from .importer import MAX_IMPORT_BYTES, import_photo, resolve_subfolder
from .locate import (
    read_sidecar,
    remove_sidecar,
    restore_backup,
    sidecar_path,
    write_exif_gps,
    write_sidecar,
)
from .models import PhotoRecord, finite_or_none
from .scanner import MEDIA_EXTENSIONS, VIDEO_EXTENSIONS, scan_directory
from .thumbnail import make_square_thumbnail, make_thumbnail, safe_stem
from .trash import TrashStore
from .video_meta import (
    has_pcm_audio,
    read_video_location,
    video_codec,
    video_dimensions,
)
