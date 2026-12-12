from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

import yaml
from PIL import Image

from photo_deduplicator import engine
from photo_deduplicator.desktop import DesktopAPI
from photo_deduplicator.settings import DEFAULTS, SettingsStore
from test_engine import make_scene


class SettingsTests(unittest.TestCase):
    def test_yaml_round_trip_preserves_paths_and_independent_mode_options(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.yml"
            store = SettingsStore(path)
            values = {**store.get(), "photo_base_folder": r"H:\照片 #1\目录", "reference_path": "C:/含空格的路径/图片.png",
                      "compare_second_folder": r"C:\对比目录", "video_base_folder": r"D:\视频", "video_reference_path": "D:/a.mp4",
                      "video_second_folder": "D:/b", "photo_mode": 2, "video_mode": 1, "media_tab": 1,
                      "folder_crop": True, "reference_recursive": False, "reference_sensitivity": "宽松",
                      "video_compare_sensitivity": "严格"}
            store.save(values)
            self.assertEqual(SettingsStore(path).get(), values)
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
            self.assertEqual(document["photo"]["folder"], values["photo_base_folder"])
            self.assertEqual(document["photo"]["options"]["folder"], {"crop": True})
            self.assertEqual(document["photo"]["options"]["reference"], {"recursive": False, "sensitivity": "宽松"})
            self.assertFalse(path.with_name("settings.yml.tmp").exists())

    def test_invalid_config_cannot_be_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.yml"
            text = 'photo:\n  folder: [wrong, type]\n'
            path.write_text(text, encoding="utf-8")
            with self.assertRaises(RuntimeError):
                SettingsStore(path)
            self.assertEqual(path.read_text(), text)

    def test_default_values_are_omitted_and_restored_when_options_reset(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.yml"
            store = SettingsStore(path)
            store.save({"folder_crop": True})
            self.assertIn("options:", path.read_text())
            store.save({"folder_crop": False})
            self.assertEqual(yaml.safe_load(path.read_text()), {"media":"photo", "photo":{"mode":"folder"}, "video":{"mode":"folder"}})
            self.assertEqual(SettingsStore(path).get(), DEFAULTS)

    def test_invalid_save_keeps_previous_file_and_values(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.yml"
            store = SettingsStore(path)
            store.save({"photo_base_folder": "photos"})
            previous = path.read_bytes()
            with self.assertRaises(ValueError):
                store.save({"media_tab": True})
            self.assertEqual(path.read_bytes(), previous)
            self.assertEqual(store.get()["media_tab"], 0)


class BridgeTests(unittest.TestCase):
    def scan(self, api, settings):
        self.assertEqual(api.start_scan(settings), {"ok": True})
        api._worker.join(5)
        state = api.get_state()
        self.assertEqual(state["stage"], "扫描完成", state["detail"])
        return state

    def test_recycle_checks_selected_and_retained_files_before_moving(self):
        for changed in ("copy.bmp", "keep.bmp"):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                for name in ("copy.bmp", "keep.bmp"):
                    Image.new("RGB", (32, 32), "blue").save(root / name)
                api = DesktopAPI(root / "settings.yml")
                result = self.scan(api, {"photo_base_folder": str(root)})
                files = result["groups"][0]["files"]
                selected = next(f["id"] for f in files if f["name"] == "copy.bmp")
                # A replacement can have the same size and timestamp as the original.
                stat = (root / changed).stat()
                replacement = root / "new.bmp"
                Image.new("RGB", (32, 32), "red").save(replacement)
                os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                replacement.replace(root / changed)
                with patch("photo_deduplicator.desktop.send2trash") as trash:
                    self.assertIn("error", api.recycle([selected]))
                    trash.assert_not_called()

    def test_recycle_only_accepts_ids_from_current_groups(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("a.png", "b.png"):
                Image.new("RGB", (32, 32), "blue").save(root / name)
            api = DesktopAPI(root / "settings.yml")
            settings = {**api.get_settings(), "photo_base_folder": str(root)}
            old_id = self.scan(api, settings)["groups"][0]["files"][0]["id"]
            first, second = self.scan(api, settings)["groups"][0]["files"]
            with patch("photo_deduplicator.desktop.send2trash", side_effect=lambda p: Path(p).unlink()) as trash:
                self.assertIn("error", api.recycle([old_id]))
                self.assertEqual(api.recycle([first["id"]])["tone"], "success")
                self.assertIn("error", api.recycle([second["id"]]))
                self.assertIn("error", api.get_preview(second["id"]))
                trash.assert_called_once()

    def test_merge_preserves_files_changed_during_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / "base"
            base.mkdir()
            source = root / "photo.png"
            Image.new("RGB", (32, 32), "blue").save(source)
            api = DesktopAPI(root / "settings.yml")
            settings = {**api.get_settings(), "photo_mode": 1, "photo_base_folder": str(base),
                        "reference_path": str(source)}
            self.scan(api, settings)

            def change_source(reader, writer):
                writer.write(reader.read())
                source.write_bytes(b"edited")

            with patch("photo_deduplicator.desktop.shutil.copyfileobj", side_effect=change_source):
                self.assertEqual(api.merge_to_base(settings)["tone"], "error")
            self.assertEqual(source.read_bytes(), b"edited")
            self.assertFalse((base / source.name).exists())
            self.assertIsNone(api.get_state()["merge_settings"])

            Image.new("RGB", (32, 32), "blue").save(source)
            self.scan(api, settings)

            def replace_target(original, target):
                replacement = root / "replacement.png"
                replacement.write_bytes(b"another file")
                replacement.replace(target)

            with patch("photo_deduplicator.desktop.shutil.copystat", side_effect=replace_target):
                self.assertEqual(api.merge_to_base(settings)["tone"], "error")
            self.assertTrue(source.exists())
            self.assertEqual((base / source.name).read_bytes(), b"another file")

    def test_merge_does_not_turn_hard_links_into_new_copies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / "base"
            base.mkdir()
            source = root / "source.png"
            Image.new("RGB", (32, 32), "blue").save(source)
            linked = base / "linked.png"
            linked.hardlink_to(source)
            api = DesktopAPI(root / "settings.yml")
            settings = {**api.get_settings(), "photo_mode": 1, "photo_base_folder": str(base),
                        "reference_path": str(source)}
            result = self.scan(api, settings)
            self.assertEqual(result["groups"], [])
            self.assertIsNone(result["merge_settings"])
            self.assertIn("error", api.merge_to_base(settings))
            self.assertTrue(source.samefile(linked))

    def test_removing_one_link_does_not_certify_the_remaining_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / "base"
            base.mkdir()
            source = root / "source.png"
            image = Image.new("RGB", (32, 32), "blue")
            image.save(source)
            image.save(base / "a.png")
            (base / "b.png").hardlink_to(base / "a.png")
            api = DesktopAPI(root / "settings.yml")
            settings = {**api.get_settings(), "photo_mode": 1, "photo_base_folder": str(base),
                        "reference_path": str(source)}
            files = self.scan(api, settings)["groups"][0]["files"]
            selected = next(f["id"] for f in files if Path(f["path"]).parent == base)
            with patch("photo_deduplicator.desktop.send2trash", side_effect=lambda p: Path(p).unlink()):
                api.recycle([selected])
            self.assertEqual(len(list(base.glob("*.png"))), 1)
            self.assertIsNone(api.get_state()["merge_settings"])
            self.assertIn("重新扫描", api.get_state()["detail"])
            self.assertIn("error", api.merge_to_base(settings))

    def test_recycle_enables_merge_without_rescan_for_reference_and_folder(self):
        for mode in (1, 2):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                base, other = root / "base", root / "other"
                base.mkdir(); other.mkdir()
                reference = other / "keep.png"
                scene = make_scene(reference)
                scene.save(base / "copy1.png"); scene.save(base / "copy2.png")
                api = DesktopAPI(root / "settings.yml")
                settings = {**api.get_settings(), "photo_mode": mode, "photo_base_folder": str(base),
                            "compare_second_folder": str(other), "reference_path": str(reference)}
                api.start_scan(settings); api._worker.join(15)
                files = api.get_state()["groups"][0]["files"]
                ids = [f["id"] for f in files if Path(f["path"]).parent == base]
                self.assertEqual(len(ids), 2)
                self.assertIsNone(api.get_state()["merge_settings"])
                with patch("photo_deduplicator.desktop.send2trash", side_effect=OSError("denied")):
                    api.recycle([ids[0]])
                self.assertEqual(len(api.get_state()["groups"][0]["files"]), 3)
                with patch("photo_deduplicator.desktop.send2trash", side_effect=lambda p: Path(p).unlink()):
                    api.recycle([ids[0]])
                    self.assertEqual(len(api.get_state()["groups"][0]["files"]), 2)
                    self.assertIsNone(api.get_state()["merge_settings"])
                    api.recycle([ids[1]])
                self.assertEqual(api.get_state()["groups"], [])
                self.assertEqual(api.get_state()["merge_settings"], settings)
                self.assertEqual(api.merge_to_base(settings)["tone"], "success")
                self.assertTrue((base / "keep.png").exists())
                self.assertFalse(reference.exists())

    def test_recycle_does_not_certify_changed_or_unreadable_files(self):
        for unreadable in (False, True):
            with self.subTest(unreadable=unreadable), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                base, other = root / "base", root / "other"
                base.mkdir(); other.mkdir()
                make_scene(other / "keep.png").save(base / "copy.png")
                if unreadable:
                    (other / "broken.png").write_bytes(b"invalid image")
                api = DesktopAPI(root / "settings.yml")
                settings = {**api.get_settings(), "photo_mode": 2, "photo_base_folder": str(base), "compare_second_folder": str(other)}
                api.start_scan(settings); api._worker.join(15)
                file_id = next(f["id"] for f in api.get_state()["groups"][0]["files"] if Path(f["path"]).parent == base)
                api.dismiss_errors()
                if not unreadable:
                    make_scene(other / "added-after-scan.png")
                with patch("photo_deduplicator.desktop.send2trash", side_effect=lambda p: Path(p).unlink()):
                    api.recycle([file_id])
                self.assertIsNone(api.get_state()["merge_settings"])
                self.assertIn("error", api.merge_to_base(settings))

    def test_scan_counts_follow_media_and_recursion_and_clear_with_results(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base, other = root / "base", root / "other"
            base.mkdir(); other.mkdir()
            (base / "nested").mkdir()
            for path in (base / "a.png", base / "nested" / "b.jpg", other / "c.png", other / "d.png", other / "e.mp4"):
                path.touch()
            (base / "notes.txt").touch()
            api = DesktopAPI(root / "settings.yml")
            settings = {**api.get_settings(), "photo_mode": 2, "video_mode": 2,
                        "photo_base_folder": str(base), "compare_second_folder": str(other),
                        "video_base_folder": str(base), "video_second_folder": str(other)}
            for media, recursive, expected in ((0, True, [2, 2]), (0, False, [1, 2]), (1, True, [0, 1])):
                settings.update(media_tab=media, compare_recursive=recursive)
                with patch.object(engine, "scan_folders" if media == 0 else "scan_video_folders", return_value=engine.ScanResult([], 0, 0, [])):
                    api.start_scan(settings); api._worker.join(5)
                self.assertEqual([item["count"] for item in api.get_state()["folder_counts"]], expected)
                self.assertEqual(len(api.get_state(api.get_state()["revision"])["folder_counts"]), 2)
            api.clear_results()
            self.assertEqual(api.get_state()["folder_counts"], [])

    def test_reference_merge_moves_only_reference_and_rejects_already_inside(self):
        for photo in (True, False):
            with self.subTest(photo=photo), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                base = root / "base"
                base.mkdir()
                reference = root / ("reference.png" if photo else "reference.mp4")
                reference.write_bytes(b"reference")
                sibling = root / "unrelated.png"
                sibling.write_bytes(b"keep")
                api = DesktopAPI(root / "settings.yml")
                settings = {**api.get_settings(), "media_tab": 0 if photo else 1,
                            "photo_mode" if photo else "video_mode": 1,
                            "photo_base_folder" if photo else "video_base_folder": str(base),
                            "reference_path" if photo else "video_reference_path": str(reference)}
                function = "scan_reference" if photo else "scan_video_reference"
                with patch.object(engine, function, return_value=engine.ScanResult([], 1, 0, [])):
                    api.start_scan(settings); api._worker.join(5)
                self.assertIsNotNone(api.get_state()["merge_settings"])
                self.assertEqual([item["count"] for item in api.get_state()["folder_counts"]], [0, 1])
                self.assertIn("message", api.merge_to_base(settings))
                self.assertEqual((base / reference.name).read_bytes(), b"reference")
                self.assertFalse(reference.exists())
                self.assertTrue(sibling.exists())
                settings["reference_path" if photo else "video_reference_path"] = str(base / reference.name)
                with patch.object(engine, function, return_value=engine.ScanResult([], 1, 0, [])):
                    api.start_scan(settings); api._worker.join(5)
                self.assertIsNone(api.get_state()["merge_settings"])
                self.assertIn("error", api.merge_to_base(settings))

    def test_merge_requires_clean_scan_and_preserves_collisions_and_subfolders(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base, other = root / "base", root / "other"
            base.mkdir(); other.mkdir()
            (other / "nested").mkdir()
            (base / "same.png").write_bytes(b"base")
            (other / "same.png").write_bytes(b"other")
            (other / "nested" / "new.png").write_bytes(b"nested")
            (other / "notes.txt").write_text("keep")
            api = DesktopAPI(root / "settings.yml")
            settings = {**api.get_settings(), "photo_mode": 2, "photo_base_folder": str(base), "compare_second_folder": str(other)}
            self.assertIn("error", api.merge_to_base(settings))
            with patch.object(engine, "scan_folders", return_value=engine.ScanResult([], 3, 0, [])):
                api.start_scan(settings)
                api._worker.join(5)
            self.assertIsNotNone(api.get_state()["merge_settings"])
            self.assertIn("error", api.merge_to_base({**settings, "compare_recursive": False}))
            self.assertIn("message", api.merge_to_base(settings))
            self.assertEqual((base / "same.png").read_bytes(), b"base")
            self.assertEqual((base / "same (1).png").read_bytes(), b"other")
            self.assertEqual((base / "nested" / "new.png").read_bytes(), b"nested")
            self.assertFalse((other / "same.png").exists())
            self.assertTrue((other / "notes.txt").exists())
            self.assertIsNone(api.get_state()["merge_settings"])

    def test_merge_rejects_changes_after_scan_and_scan_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base, other = root / "base", root / "other"
            base.mkdir(); other.mkdir()
            api = DesktopAPI(root / "settings.yml")
            settings = {**api.get_settings(), "photo_mode": 2, "photo_base_folder": str(base), "compare_second_folder": str(other)}
            with patch.object(engine, "scan_folders", return_value=engine.ScanResult([], 0, 0, [])):
                api.start_scan(settings); api._worker.join(5)
            (other / "new.png").write_bytes(b"new")
            self.assertIn("error", api.merge_to_base(settings))
            self.assertTrue((other / "new.png").exists())
            with patch.object(engine, "scan_folders", return_value=engine.ScanResult([], 0, 0, ["unreadable"])):
                api.start_scan(settings); api._worker.join(5)
            api.dismiss_errors()
            self.assertIn("error", api.merge_to_base(settings))

    def test_all_six_modes_route_with_the_shared_folder_and_independent_options(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base, other = root / "基准", root / "对比"
            base.mkdir(); other.mkdir()
            image, video = root / "基准.png", root / "基准.mp4"
            image.touch(); video.touch()
            api = DesktopAPI(root / "settings.yml")
            settings = api.get_settings()
            settings.update(photo_base_folder=str(base), video_base_folder=str(base),
                            compare_second_folder=str(other), video_second_folder=str(other),
                            reference_path=str(image), video_reference_path=str(video),
                            folder_sensitivity="严格", reference_sensitivity="宽松", reference_crop=True,
                            video_reference_sensitivity="严格", video_compare_sensitivity="宽松",
                            folder_recursive=False, video_compare_recursive=False)
            names = (("scan_folder", "scan_reference", "scan_folders"), ("scan_video_folder", "scan_video_reference", "scan_video_folders"))
            sensitivities = (("strict", "loose", "balanced"), ("balanced", "strict", "loose"))
            for media in range(2):
                for mode in range(3):
                    with self.subTest(media=media, mode=mode):
                        settings.update(media_tab=media, photo_mode=mode, video_mode=mode)
                        with patch.object(engine, names[media][mode], return_value=engine.ScanResult([], 2, 1, [])) as scan:
                            result = self.scan(api, settings)
                            arguments = scan.call_args.kwargs
                            self.assertEqual(arguments["folder" if mode < 2 else "first_folder"], base)
                            if media == 0:
                                self.assertEqual(arguments["detect_crops"], mode == 1)
                            else:
                                self.assertNotIn("detect_crops", arguments)
                            self.assertEqual(arguments["sensitivity"], sensitivities[media][mode])
                            self.assertEqual(arguments["recursive"], (media, mode) not in ((0, 0), (1, 2)))
                            if mode == 1:
                                self.assertEqual(arguments["reference"], image if media == 0 else video)
                            elif mode == 2:
                                self.assertEqual(arguments["second_folder"], other)
                            self.assertFalse(result["scanning"])
                            self.assertEqual(result["scanned"], 2)

    def test_real_results_preview_and_recycle_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / "照片"
            base.mkdir()
            source = make_scene(base / "原图.png")
            source.resize((450, 300)).save(base / "压缩.jpg", quality=45)
            api = DesktopAPI(root / "settings.yml")
            settings = api.get_settings()
            settings.update(photo_base_folder=str(base), folder_recursive=False)
            self.assertEqual(api.start_scan(settings), {"ok": True})
            api._worker.join(timeout=15)
            result = api.get_state()
            self.assertEqual(len(result["groups"]), 1)
            files = result["groups"][0]["files"]
            self.assertEqual(len(files), 2)
            self.assertEqual(sum(f["recommended"] for f in files), 1)
            self.assertTrue(api.get_preview(files[0]["id"]).startswith("data:image/jpeg;base64,"))
            self.assertNotIn("groups", api.get_state(result["revision"]))
            self.assertIn("error", api.get_preview("arbitrary-path"))
            with patch("photo_deduplicator.desktop.send2trash") as recycle:
                self.assertIn("error", api.recycle(["unknown"]))
                recycle.assert_not_called()
                answer = api.recycle([files[0]["id"], files[0]["id"]])
                recycle.assert_called_once()
                self.assertIn("1 个文件", answer["message"])
                self.assertEqual(answer["tone"], "success")
            self.assertEqual(api.get_state()["groups"], [])

    def test_recycle_failure_and_partial_success_have_distinct_tones(self):
        for outcomes, tone in (([OSError("denied"), OSError("denied")], "error"), ([None, OSError("denied")], "warning")):
            with self.subTest(tone=tone), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                make_scene(root / "one.png").save(root / "two.png")
                api = DesktopAPI(root / "settings.yml")
                api.start_scan({**api.get_settings(), "photo_base_folder": str(root)})
                api._worker.join(15)
                ids = [f["id"] for f in api.get_state()["groups"][0]["files"]]
                with patch("photo_deduplicator.desktop.send2trash", side_effect=outcomes):
                    self.assertEqual(api.recycle(ids)["tone"], tone)

    def test_empty_path_is_rejected_instead_of_scanning_the_working_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            api = DesktopAPI(Path(directory) / "settings.yml")
            self.assertIn("error", api.start_scan(api.get_settings()))
            self.assertFalse(api.get_state()["scanning"])

    def test_cancel_does_not_publish_partial_results(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("a.png", "b.png"):
                Image.new("RGB", (32, 32), "blue").save(root / name)
            completed = engine.scan_folder(root)
            api = DesktopAPI(root / "settings.yml")
            settings = {**api.get_settings(), "photo_base_folder": str(root)}
            started = Event()

            def wait_for_cancel(**arguments):
                started.set()
                self.assertTrue(arguments["cancel"].wait(timeout=5))
                return completed

            with patch.object(engine, "scan_folder", side_effect=wait_for_cancel):
                self.assertEqual(api.start_scan(settings), {"ok": True})
                self.assertTrue(started.wait(timeout=5))
                api.cancel_scan()
                api._worker.join(timeout=5)
                result = api.get_state()
                self.assertFalse(result["scanning"])
                self.assertFalse(result["cancelling"])
                self.assertEqual(result["stage"], "扫描已停止")
                self.assertEqual(result["groups"], [])
                self.assertEqual(result["folder_counts"], [])


if __name__ == "__main__":
    unittest.main()
