"""回收站：恢复、清空。

从 :mod:`photonmap.live` 的 LiveHandler 拆出来（2026-12-04）。
"""

from __future__ import annotations

import logging
import time

from ..library import ASSET_PREFIX

log = logging.getLogger("photonmap.server")


class TrashApi:
    """回收站：恢复、清空。"""


    def _trash_payload(self) -> dict:
        """回收站列表。缩略图还在 assets 目录里（删照片不删派生资源），
        所以这里能直接给出可用的缩略图 URL。"""
        thumbs = self.server.library.assets_dir / "thumbs"
        items = []
        for entry in self.server.trash.list():
            row = dict(entry)
            asset = str(row.get("asset") or "")
            row["thumb"] = (
                f"{ASSET_PREFIX}/thumbs/{asset}.jpg"
                if asset and (thumbs / f"{asset}.jpg").is_file()
                else ""
            )
            items.append(row)
        return {"ok": True, "items": items}

    def _handle_trash_action(self, action: str) -> None:
        """还原 / 彻底删除回收站里的照片。id 只用来查索引，不接受路径。"""
        payload = self._read_json()
        if payload is None:
            return
        if payload.get("session") != self.server.session:
            self.send_error(409, "Stale Session")
            return
        item_id = payload.get("id")
        if not isinstance(item_id, str) or not item_id:
            self.send_error(400, "Bad Request")
            return
        try:
            if action == "restore":
                target = self.server.trash.restore(item_id)
                # 定点加回索引：只处理这一张，不重扫整个目录。
                # 以前用 library.refresh()，几千张的目录要好几秒 ——
                # 点一下「还原」等半天。
                if not self.server.library.add_one(target):
                    # 定点加不进去（解码失败之类）：退回整目录重扫兜底，
                    # 宁可慢也不能让还原的照片在界面上消失。
                    self.server.library.refresh()
                print(f"[{time.strftime('%H:%M:%S')}] 已从回收站还原：{target}", flush=True)
                self._send_json({"ok": True, "path": str(target)})
                return
            if not self.server.trash.purge(item_id):
                self._send_error_json(500, "删除失败，文件可能正被其它程序占用")
                return
            print(f"[{time.strftime('%H:%M:%S')}] 已彻底删除：{item_id}", flush=True)
            self._send_json({"ok": True})
        except KeyError:
            self.send_error(404, "Not Found")
        except FileNotFoundError as exc:
            # 原目录被用户手工删掉了：属于状态冲突，不是「找不到」
            self._send_error_json(409, str(exc))
        except OSError as exc:
            log.exception("回收站操作失败")
            self._send_error_json(500, f"操作失败：{exc}")

    def _handle_trash_purge_all(self) -> None:
        """清空回收站（不可恢复，一次性删掉所有）。"""
        payload = self._read_json()
        if payload is None:
            return
        if payload.get("session") != self.server.session:
            self.send_error(409, "Stale Session")
            return
        deleted, failed = self.server.trash.purge_all()
        print(
            f"[{time.strftime('%H:%M:%S')}] 已清空回收站：{deleted} 张"
            + (f"（{len(failed)} 张失败）" if failed else ""),
            flush=True,
        )
        self._send_json({"ok": True, "deleted": deleted, "failed": failed})

