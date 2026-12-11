import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from shopmap import material_importer as mi
from shopmap.importer_gui import ImportStep, SchedStep
from shopmap.publish import batch
from shopmap.settings import MAIN_FIELD, PLATFORM_FIELD


class PublishedCleanupTests(unittest.TestCase):
    def test_both_platforms_and_unique_full_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            paths = [folder / f"KF123456 ({i}).mp4" for i in range(5)]
            for path in paths:
                path.write_bytes(b"video")
            rows = []
            for i, platform in enumerate(("douyin", "tmall", None, "douyin", "tmall")):
                path = paths[i] if i != 4 else folder / "elsewhere" / paths[i].name
                cells = {MAIN_FIELD["视频路径"]: str(path)}
                if platform:
                    cells[PLATFORM_FIELD[platform]["workid"]] = "123"
                rows.append({"recordId": str(i), "cells": cells})
            rows.append({**rows[3], "recordId": "another"})
            with patch.object(batch.dws, "read_rows", return_value=rows):
                index = batch.existing_index()
            keep, skipped, retained = batch.skip_published(mi.scan_folder(folder), index, delete=True)
            self.assertEqual([it.path for it in keep], paths[2:])
            self.assertEqual(skipped, [p.name for p in paths[:2]])
            self.assertFalse(retained)
            self.assertEqual([p.exists() for p in paths], [False, False, True, True, True])

    def test_locked_and_changed_files_still_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "KF123456.mp4"
            path.write_bytes(b"a")
            items = mi.scan_folder(path.parent)
            index = {mi.path_key(path): {"workid": "1"}}
            with patch.object(Path, "unlink", side_effect=PermissionError("占用")):
                keep, skipped, retained = batch.skip_published(items, index, delete=True)
            self.assertEqual((keep, skipped, len(retained)), ([], [path.name], 1))
            path.write_bytes(b"changed")
            keep, skipped, retained = batch.skip_published(items, index, delete=True)
            self.assertEqual((keep, skipped, len(retained)), ([], [path.name], 1))
            self.assertEqual(path.read_bytes(), b"changed")

    def test_shortened_and_empty_days_keep_their_dates(self):
        item = mi.VideoItem(Path("b/clip.mp4"), "clip.mp4", hit=True, goods={"光合商品ID": "1"})
        result = batch.build_days([("a", []), ("b", [item])], 25, "2030-01-01", {},
                                  cleaned_folders={"a", "b"})
        self.assertEqual([d["count"] for d in result["days"]], [0, 1])
        self.assertEqual(result["plan"][0]["text"], "2030-01-02 07:00")

    def test_all_published_informs_without_error_or_preview(self):
        step = Mock()
        step.import_step.cleaned_folders = {}
        with patch("shopmap.importer_gui.ui.info") as info, patch("shopmap.importer_gui.ui.error") as error:
            ImportStep._show_cleanup(step.import_step, "day", frozenset(), ["a.mp4"], [])
            SchedStep._confirm_scan(step, [("day", [])], 25, "2030-01-01", {})
        info.assert_called_once()
        error.assert_not_called()
        step._set_busy.assert_called_once_with("")
        step._worker.assert_not_called()
