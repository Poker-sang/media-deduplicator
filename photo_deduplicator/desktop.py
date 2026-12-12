from __future__ import annotations

import base64
import io
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps
from send2trash import send2trash

from . import engine
from .native_frame import install_native_frame, resize_edge, snap_hover, start_window_drag
from .settings import SECTIONS, SettingsStore


def settings_path() -> Path:
    root = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent
    return root / "settings.yml"


def _check_file(path: Path, expected: engine.FileStamp | None) -> None:
    if path.resolve(strict=True) != path or engine.file_stamp(path) != expected:
        raise ValueError("文件已变化，请重新扫描")


def _move_file(path: Path, target: Path, expected: engine.FileStamp) -> None:
    _check_file(path, expected)
    if target.parent.resolve() != target.parent:
        raise ValueError("目标文件夹包含链接")
    target.parent.mkdir(parents=True, exist_ok=True)
    original, index = target, 1
    while True:
        try:
            output = target.open("xb")
            break
        except FileExistsError:
            target = original.with_name(f"{original.stem} ({index}){original.suffix}")
            index += 1

    created = None
    try:
        with output:
            created = os.fstat(output.fileno())
            with path.open("rb") as source:
                shutil.copyfileobj(source, output)
        if not os.path.samestat(created, target.lstat()):
            raise ValueError("目标文件已被替换")
        shutil.copystat(path, target)
        copied = target.lstat()
        if not os.path.samestat(created, copied) or copied.st_size != expected.size:
            raise ValueError("目标文件已变化或复制不完整")
        _check_file(path, expected)
    except Exception:
        # Never clean up another file that has taken the destination's name.
        if created and created.st_ino and target.exists() and os.path.samestat(created, target.lstat()):
            target.unlink()
        raise
    path.unlink()


def _file_result(message: str, moved: int, errors: list[str]) -> dict:
    if not errors:
        return {"message": message, "tone": "success"}
    return {"message": f"{message}，{len(errors)} 个文件未移动", "tone": "warning" if moved else "error"}


class DesktopAPI:
    def __init__(self, path: Path | None = None) -> None:
        self._store = SettingsStore(path or settings_path())
        self._window = None
        self._lock = threading.RLock()
        self._operation = threading.Lock()
        self._cancel = threading.Event()
        self._files: dict[str, engine.MediaFeature] = {}
        self._preview_cache: dict[str, str] = {}
        self._started = 0.0
        self._maximized = False
        self._worker: threading.Thread | None = None
        self._scan_args: dict = {}
        self._snapshot: dict[Path, engine.FileStamp] = {}
        self._merge_settings: dict | None = None  # Exposed only once no duplicate groups remain.
        self._state = {
            "scanning": False, "cancelling": False, "stage": "准备就绪",
            "detail": "选择基准文件夹，然后开始扫描", "progress": 0,
            "groups": [], "errors": [], "scanned": 0, "compared": 0,
            "elapsed": 0, "revision": 0, "merge_settings": None, "folder_counts": [],
        }

    def get_settings(self) -> dict:
        return self._store.get()

    def save_settings(self, values: dict) -> dict:
        try:
            self._store.save(values)
            return {"ok": True}
        except (OSError, ValueError) as exc:
            return {"error": f"设置保存失败：{exc}"}

    def get_state(self, revision: int = -1) -> dict:
        with self._lock:
            data = dict(self._state)
            if data["scanning"]:
                data["elapsed"] = round(time.perf_counter() - self._started, 1)
            if revision == data["revision"]:
                data.pop("groups")
            return data

    def choose_path(self, kind: str, current: str = "") -> Any:
        import webview
        if self._window is None:
            return {"error": "窗口尚未就绪"}
        path = Path(current) if current else Path.home()
        directory = path if path.is_dir() else path.parent
        while not directory.is_dir() and directory != directory.parent:
            directory = directory.parent
        if kind == "folder":
            selected = self._window.create_file_dialog(webview.FileDialog.FOLDER, directory=str(directory))
        else:
            extensions = engine.SUPPORTED_EXTENSIONS if kind == "image" else engine.SUPPORTED_VIDEO_EXTENSIONS
            patterns = ";".join("*" + ext for ext in sorted(extensions))
            title = "图片" if kind == "image" else "视频"
            selected = self._window.create_file_dialog(webview.FileDialog.OPEN, directory=str(directory), file_types=(f"{title} ({patterns})", "所有文件 (*.*)"))
        return str(selected[0]) if selected else None

    @staticmethod
    def _folder(value: str) -> Path:
        if not value.strip():
            raise ValueError("请先选择有效的基准文件夹")
        path = Path(value.strip()).expanduser()
        if not path.is_dir():
            raise ValueError(f"文件夹不存在或无法访问：{path}")
        return path.resolve()

    def _scan_arguments(self, s: dict) -> tuple[Any, dict]:
        photo = s["media_tab"] == 0
        folder_key, reference_key, second_key, mode_key, prefixes = SECTIONS["photo" if photo else "video"]
        mode = s[mode_key]
        base = self._folder(s[folder_key])
        prefix = prefixes[mode]
        arguments: dict = {
            "recursive": s[f"{prefix}_recursive"],
            "sensitivity": {"严格": "strict", "平衡": "balanced", "宽松": "loose"}[s[f"{prefix}_sensitivity"]],
        }
        if photo:
            arguments["detect_crops"] = s[f"{prefix}_crop"]
        if mode == 0:
            arguments["folder"] = base
            fn = engine.scan_folder if photo else engine.scan_video_folder
        elif mode == 1:
            raw = s[reference_key].strip()
            reference = Path(raw).expanduser()
            if not raw or reference.is_symlink() or not reference.is_file():
                raise ValueError("请选择有效的基准图片" if photo else "请选择有效的基准视频")
            extensions = engine.SUPPORTED_EXTENSIONS if photo else engine.SUPPORTED_VIDEO_EXTENSIONS
            if reference.suffix.lower() not in extensions:
                raise ValueError("基准文件的格式不受支持")
            arguments.update(reference=reference.resolve(), folder=base)
            fn = engine.scan_reference if photo else engine.scan_video_reference
        else:
            second = self._folder(s[second_key])
            if base == second:
                raise ValueError("两个文件夹相同，请使用“文件夹内去重”模式")
            arguments.update(first_folder=base, second_folder=second)
            fn = engine.scan_folders if photo else engine.scan_video_folders
        return fn, arguments

    def start_scan(self, settings: dict) -> dict:
        if not self._operation.acquire(blocking=False):
            return {"error": "正在处理文件，请稍后重试"}
        try:
            with self._lock:
                if self._state["scanning"]:
                    return {"error": "扫描正在进行"}
                s = self._store.save(settings)
                fn, arguments = self._scan_arguments(s)
                self._reset()
                self._cancel.clear()
                self._started = time.perf_counter()
                self._state.update(scanning=True, stage="正在扫描", detail="准备读取文件…", progress=0, cancelling=False)
                try:
                    self._worker = threading.Thread(target=self._scan_worker, args=(fn, arguments, s), daemon=True, name="media-scan")
                    self._worker.start()
                except RuntimeError as exc:
                    self._state.update(scanning=False, stage="扫描失败", detail=str(exc))
                    raise
            return {"ok": True}
        except Exception as exc:
            return {"error": str(exc)}
        finally:
            self._operation.release()

    def _scan_worker(self, fn, arguments: dict, settings: dict) -> None:
        def progress(stage: str, current: int, total: int, detail: str) -> None:
            with self._lock:
                engine.check_cancelled(self._cancel)
                self._state.update(stage=stage, detail=f"{current}/{total} · {detail}", progress=100 * current / total if total else 0)

        try:
            counts, snapshot, can_merge = self._inventory(arguments, self._cancel)
            engine.check_cancelled(self._cancel)
            result = fn(**arguments, progress=progress, cancel=self._cancel)
            groups = []
            file_map = {}
            for index, group in enumerate(result.groups):
                files = []
                for feature in group.images:
                    engine.check_cancelled(self._cancel)
                    file_id = secrets.token_hex(12)
                    file_map[file_id] = feature
                    files.append({
                        "id": file_id, "name": feature.path.name, "path": str(feature.path),
                        "size": feature.file_size, "dimensions": feature.dimensions,
                        "format": feature.display_format, "quality": feature.quality_score,
                        "recommended": feature.path == group.recommended.path,
                        "stats": f"{feature.duration_label} / {feature.bitrate_label}" if isinstance(feature, engine.VideoFeature) else "",
                    })
                groups.append({
                    "id": f"{self._state['revision']}-{index}", "index": index, "files": files,
                    "confidence": group.confidence, "kind": group.kind, "reasons": group.recommendation_reasons,
                })

            # Publish the entire result or honour a cancellation, never both.
            with self._lock:
                engine.check_cancelled(self._cancel)
                self._files = file_map
                self._scan_args = arguments
                self._snapshot = snapshot
                self._merge_settings = settings if can_merge and not result.errors else None
                self._state.update(
                    scanning=False, cancelling=False, stage="扫描完成", detail=f"发现 {len(groups)} 个重复分组" if groups else "没有发现符合条件的重复文件",
                    groups=groups, errors=result.errors, scanned=result.scanned_count, compared=result.compared_count, folder_counts=counts,
                    elapsed=round(time.perf_counter() - self._started, 1), progress=100, revision=self._state["revision"] + 1,
                    merge_settings=None if groups else self._merge_settings,
                )
        except engine.ScanCancelled:
            with self._lock:
                self._state.update(scanning=False, cancelling=False, stage="扫描已停止", detail="可调整参数后重新扫描", progress=0, elapsed=round(time.perf_counter() - self._started, 1))
        except Exception as exc:
            with self._lock:
                self._state.update(scanning=False, cancelling=False, stage="扫描失败", detail=str(exc), errors=[str(exc)], progress=0, elapsed=round(time.perf_counter() - self._started, 1))

    def cancel_scan(self) -> dict:
        with self._lock:
            if self._state["scanning"]:
                self._cancel.set()
                self._state.update(cancelling=True, stage="正在停止", detail="等待当前文件处理完成…")
        return {"ok": True}

    def _reset(self) -> None:
        self._scan_args = {}
        self._snapshot = {}
        self._merge_settings = None
        self._state["merge_settings"] = None
        self._files.clear()
        self._preview_cache.clear()
        self._state.update(groups=[], errors=[], scanned=0, compared=0, elapsed=0, folder_counts=[], revision=self._state["revision"] + 1)

    def clear_results(self) -> dict:
        with self._operation, self._lock:
            if not self._state["scanning"]:
                self._reset()
                self._state.update(stage="准备就绪", detail="选择基准文件夹，然后开始扫描", progress=0)
        return {"ok": True}

    def dismiss_errors(self) -> dict:
        with self._lock:
            self._state["errors"] = []
        return {"ok": True}

    def get_preview(self, file_id: str) -> Any:
        with self._lock:
            if file_id in self._preview_cache:
                return self._preview_cache[file_id]
            feature = self._files.get(file_id)
        if feature is None:
            return {"error": "文件不在当前结果中"}
        try:
            if isinstance(feature, engine.VideoFeature):
                image = Image.fromarray(feature.preview_rgb).convert("RGB")
                image.thumbnail((1600, 1200), Image.Resampling.LANCZOS)
            else:
                with Image.open(feature.path) as source:
                    # Resize before copying to bound memory for large camera photos.
                    image = ImageOps.exif_transpose(source)
                    image.thumbnail((1600, 1200), Image.Resampling.LANCZOS)
                    if image.mode in ("RGBA", "LA") or "transparency" in image.info:
                        rgba = image.convert("RGBA")
                        image = Image.new("RGB", rgba.size, "#15171c")
                        image.paste(rgba, mask=rgba.getchannel("A"))
                    else:
                        image = image.convert("RGB")
            output = io.BytesIO()
            image.save(output, format="JPEG", quality=88)
            data = "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")
            with self._lock:
                if file_id in self._files:
                    if len(self._preview_cache) >= 24:
                        self._preview_cache.pop(next(iter(self._preview_cache)))
                    self._preview_cache[file_id] = data
            return data
        except Exception as exc:
            return {"error": f"无法预览：{exc}"}

    def open_file(self, file_id: str, folder: bool = False) -> dict:
        with self._lock:
            feature = self._files.get(file_id)
        if feature is None or not feature.path.exists():
            return {"error": "文件不存在或不在当前结果中"}
        try:
            if folder:
                subprocess.Popen(["explorer.exe", "/select,", str(feature.path)])
            else:
                os.startfile(str(feature.path))
            return {"ok": True}
        except OSError as exc:
            return {"error": str(exc)}

    def recycle(self, file_ids: list[str]) -> dict:
        if not self._operation.acquire(blocking=False):
            return {"error": "正在处理文件，请稍后重试"}
        try:
            with self._lock:
                if self._state["scanning"]:
                    return {"error": "扫描期间无法清理文件"}
                if not isinstance(file_ids, list) or not file_ids or any(not isinstance(i, str) or i not in self._files for i in file_ids):
                    return {"error": "勾选的文件不在当前结果中，请重新扫描"}
                selected = dict.fromkeys(file_ids)
                paths = [self._files[key].path for key in selected]
                # The last good copy may be a file the user did not select.
                try:
                    for group in self._state["groups"]:
                        if not any(f["id"] in selected for f in group["files"]):
                            continue
                        for item in group["files"]:
                            path = self._files[item["id"]].path
                            _check_file(path, self._snapshot.get(path))
                except (OSError, ValueError):
                    self._merge_settings = None
                    return {"error": "分组中的文件已变化或无法访问，请重新扫描"}

            errors = []
            removed = set()
            for path in paths:
                try:
                    _check_file(path, self._snapshot[path])
                    send2trash(str(path))
                    removed.add(path)
                except Exception as exc:
                    errors.append(f"{path.name}：{exc}")

            moved = len(removed)
            with self._lock:
                groups = []
                for group in self._state["groups"]:
                    remaining = [f for f in group["files"] if self._files[f["id"]].path not in removed]
                    if len(remaining) < 2:
                        continue
                    reasons = group["reasons"]
                    if not any(f["recommended"] for f in remaining):
                        best = max(remaining, key=lambda f: (f["quality"], f["size"]))
                        remaining = [{**f, "recommended": f is best} for f in remaining]
                        reasons = ["根据剩余文件的画质重新推荐保留项"]
                    groups.append({**group, "files": remaining, "reasons": reasons})

                active = {f["id"] for group in groups for f in group["files"]}
                for key in self._files.keys() - active:
                    del self._files[key]
                    self._preview_cache.pop(key, None)
                removed_keys = {self._snapshot.pop(path).identity for path in removed}
                linked = any(stamp.identity in removed_keys for stamp in self._snapshot.values())
                try:
                    counts, current, can_merge = self._inventory(self._scan_args)
                    if linked or not can_merge or current != self._snapshot:
                        self._merge_settings = None
                except (OSError, ValueError):
                    counts = []
                    self._merge_settings = None
                self._state["folder_counts"] = counts
                self._state["merge_settings"] = None if groups else self._merge_settings
                detail = f"已将 {moved} 个文件移入回收站"
                if linked:
                    detail += "，仍有其他硬链接，请重新扫描"
                elif groups:
                    detail += f"，剩余 {len(groups)} 个重复分组"
                elif self._state["merge_settings"] is not None:
                    detail += "，重复项已清理，可合并到基准"
                else:
                    detail += "，重复项已清理；如需合并，请重新扫描确认"
                self._state.update(stage="清理完成", detail=detail, groups=groups,
                                   errors=[*self._state["errors"], *errors], progress=100,
                                   revision=self._state["revision"] + 1)
            return _file_result(f"已将 {moved} 个文件移入系统回收站", moved, errors)
        finally:
            self._operation.release()

    @staticmethod
    def _inventory(arguments: dict, cancel: threading.Event | None = None) -> tuple[list[dict], dict[Path, engine.FileStamp], bool]:
        photo = "detect_crops" in arguments
        listing = engine.list_images if photo else engine.list_videos
        recursive = arguments["recursive"]
        base = arguments.get("folder") or arguments["first_folder"]
        paths = listing(base, recursive, cancel)
        counts = [{"label": "基准文件夹", "path": str(base), "count": len(paths)}]
        can_merge = False
        if "second_folder" in arguments:
            other = arguments["second_folder"]
            sources = listing(other, recursive, cancel)
            counts.append({"label": "对比文件夹", "path": str(other), "count": len(sources)})
            can_merge = not other.is_relative_to(base) and not base.is_relative_to(other)
            paths.extend(sources)
        elif "reference" in arguments:
            reference = arguments["reference"]
            exists = reference.is_file()
            counts.append({"label": "基准图片" if photo else "基准视频", "path": str(reference), "count": int(exists)})
            can_merge = exists and not reference.is_relative_to(base)
            if exists:
                paths.append(reference)

        snapshot = {}
        identities = set()
        for path in paths:
            engine.check_cancelled(cancel)
            stamp = engine.file_stamp(path)
            snapshot[path] = stamp
            if can_merge:
                # Only a linked source would manufacture a new copy during merge.
                if not path.is_relative_to(base) and stamp.identity in identities:
                    can_merge = False
                identities.add(stamp.identity)
        return counts, snapshot, can_merge

    def merge_to_base(self, settings: dict) -> dict:
        if not self._operation.acquire(blocking=False):
            return {"error": "正在处理文件，请稍后重试"}
        try:
            with self._lock:
                if self._state["scanning"] or self._state["merge_settings"] is None or self._state["merge_settings"] != settings:
                    return {"error": "请先在单文件或文件夹对比模式下完成扫描，确认没有重复文件"}
                self._state["merge_settings"] = None
                try:
                    _, arguments = self._scan_arguments(settings)
                    _, current, can_merge = self._inventory(arguments)
                except (OSError, ValueError):
                    return {"error": "文件夹或文件无法访问，请重新扫描后合并"}
                if not can_merge or arguments != self._scan_args or current != self._snapshot:
                    return {"error": "文件夹内容已变化，请重新扫描后合并"}
                if "reference" in arguments:
                    reference = arguments["reference"]
                    base, other, paths = arguments["folder"], reference.parent, [reference]
                else:
                    base, other = arguments["first_folder"], arguments["second_folder"]
                    paths = [p for p in current if p.is_relative_to(other)]
                self._reset()
                moved, errors = 0, []
                for path in paths:
                    try:
                        _move_file(path, base / path.relative_to(other), current[path])
                        moved += 1
                    except Exception as exc:
                        errors.append(f"{path}：{exc}")
                message = f"已将 {moved} 个文件合并到基准文件夹"
                self._state.update(stage="合并完成", detail=message, errors=errors, progress=0)
                return _file_result(message, moved, errors)
        finally:
            self._operation.release()

    def window_action(self, action: str) -> dict:
        if self._window is None:
            return {"error": "窗口尚未就绪"}
        if action == "minimize":
            self._window.minimize()
        elif action == "maximize":
            self._window.restore() if self._maximized else self._window.maximize()
        elif action == "close":
            self._cancel.set()
            self._window.destroy()
        return {"ok": True}

    def resize_edge(self, edge: int) -> dict:
        if self._window is not None:
            resize_edge(self._window, edge)
        return {"ok": True}

    def snap_hover(self, active: bool) -> dict:
        if self._window is not None:
            snap_hover(self._window, active)
        return {"ok": True}

    def drag_window(self) -> dict:
        if self._window is not None:
            start_window_drag(self._window)
        return {"ok": True}

    def resize_window(self, width: int, height: int) -> dict:
        if self._window is not None and not self._maximized:
            self._window.resize(max(1000, min(7680, int(width))), max(680, min(4320, int(height))))
        return {"ok": True}


def run() -> None:
    import webview
    api = DesktopAPI()
    html = Path(__file__).resolve().parent / "web" / "index.html"
    if not html.is_file():
        raise RuntimeError("缺少界面资源，请先在 frontend 中运行 npm run build")
    window = webview.create_window(
        "本地媒体去重", str(html), js_api=api, width=1280, height=840,
        min_size=(1000, 680), frameless=True, resizable=True, easy_drag=False, shadow=True,
        background_color="#101115", text_select=False,
    )
    api._window = window
    window.events.before_show += lambda: install_native_frame(window)
    def maximized():
        api._maximized = True
    def restored():
        api._maximized = False
    def closing():
        api._cancel.set()
    window.events.maximized += maximized
    window.events.restored += restored
    window.events.closing += closing
    webview.start(gui="edgechromium", debug=False, private_mode=True, icon=str(Path(__file__).parent / "app.ico"))
