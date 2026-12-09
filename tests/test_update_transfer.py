import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

from shopmap import software_update as update


class BrokenStream(io.BytesIO):
    def read(self, size):
        if self.tell():
            raise TimeoutError("The read operation timed out")
        return super().read(4)


class UpdateTransferTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.enterContext(patch.object(tempfile, "tempdir", temp.name))
        self.enterContext(patch.object(update.time, "sleep"))
        self.payload = b"example data"
        self.release = update.Release("9.0.0", "", update._LIGHT,
                                      f"{update._DOWNLOAD}/v9.0.0/{update._LIGHT}",
                                      len(self.payload), hashlib.sha256(self.payload).hexdigest())

    def test_metadata_timeout_retries_and_reports_stage(self):
        with patch.object(update, "_open", side_effect=URLError(TimeoutError())) as op:
            with self.assertRaisesRegex(ValueError, "获取 GitHub 版本信息.*3 次"):
                update.check_update()
        self.assertEqual(op.call_count, 3)

    def test_resume_or_restart_if_range_ignored(self):
        for status in (200, 206):
            with self.subTest(status=status):
                data = self.payload[4:] if status == 206 else self.payload
                second = io.BytesIO(data)
                second.status = status
                second.headers = {"Content-Range": "bytes 4-11/12"}
                progress = []
                with patch.object(update, "_open", side_effect=[BrokenStream(self.payload), second]) as op:
                    path = update.download_update(self.release, progress.append)
                self.assertEqual(op.call_args.args, (self.release.url, 4))
                self.assertEqual(path.read_bytes(), self.payload)
                self.assertEqual(progress[-1], 100)
                update.discard_download(path)

    def test_wrong_range_and_hash_rejected(self):
        for wrong_range in (True, False):
            response = io.BytesIO(b"xxxxxxxx")
            response.status = 206
            response.headers = {"Content-Range": "bytes 0-7/12" if wrong_range else "bytes 4-11/12"}
            with patch.object(update, "_open", side_effect=[BrokenStream(self.payload), response]):
                with self.assertRaisesRegex(ValueError, "续传范围|SHA-256"):
                    update.download_update(self.release, lambda _: None)
            self.assertEqual(list(self.directory.iterdir()), [])

    def test_repeated_download_timeout_leaves_no_partial_file(self):
        with patch.object(update, "_open", side_effect=TimeoutError()) as op:
            with self.assertRaisesRegex(ValueError, "下载更新包.*3 次"):
                update.download_update(self.release, lambda _: None)
        self.assertEqual(op.call_count, 3)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_domestic_update_without_github_access(self):
        mirror = "https://updates.example.com/shopmap"
        r = self.release
        meta = {"draft": False, "prerelease": False, "tag_name": "v"+r.version, "assets": [
            {"state":"uploaded", "name":r.name, "size":r.size, "digest":"sha256:"+r.sha256,
             "browser_download_url":r.url}]}
        sources = {mirror+"/latest.json":json.dumps(meta).encode(),
                   mirror+"/v"+r.version+"/"+r.name:self.payload}
        with patch.object(update, "UPDATE_MIRROR", mirror), \
             patch.object(update, "_open", side_effect=lambda url: io.BytesIO(sources[url])):
            release = update.check_update()
            self.assertEqual(release, r)
            path = update.download_update(release, lambda _: None)
            self.assertEqual(path.read_bytes(), self.payload)
            update.discard_download(path)

    def test_office_share_checks_and_copies_without_http(self):
        r = self.release
        share = self.directory / "办公室共享"
        folder = share / ("v"+r.version)
        folder.mkdir(parents=True)
        asset = folder / r.name
        asset.write_bytes(self.payload)
        data = {"draft":False, "prerelease":False, "tag_name":"v"+r.version,
                "assets":[{"name":r.name, "state":"uploaded", "size":r.size,
                           "digest":"sha256:"+r.sha256, "browser_download_url":r.url}]}
        (share/"latest.json").write_text(json.dumps(data), encoding="utf-8")
        with patch.object(update, "_office_share", return_value=share), \
             patch.object(update, "_open", side_effect=AssertionError("不应访问网络接口")):
            self.assertEqual(update.check_update(), r)
            path = update.download_update(r, lambda _: None)
            self.assertEqual(path.read_bytes(), self.payload)
            update.discard_download(path)
            asset.write_bytes(b"x"*r.size)
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                update.download_update(r, lambda _: None)
            (share/"latest.json").unlink()
            with self.assertRaisesRegex(ValueError, "办公网络"):
                update.check_update()

    def test_mirror_offline_uses_official_asset_but_bad_hash_is_not_installed(self):
        with patch.object(update, "UPDATE_MIRROR", "https://updates.example.com"), \
             patch.object(update, "_open", side_effect=[URLError("offline"), io.BytesIO(self.payload)]) as op:
            path = update.download_update(self.release, lambda _: None)
            self.assertEqual(op.call_args.args, (self.release.url,))
            update.discard_download(path)
        with patch.object(update, "UPDATE_MIRROR", "https://updates.example.com"), \
             patch.object(update, "_open", return_value=io.BytesIO(b"x" * len(self.payload))) as op:
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                update.download_update(self.release, lambda _: None)
            op.assert_called_once()
            self.assertEqual(list(self.directory.iterdir()), [])
