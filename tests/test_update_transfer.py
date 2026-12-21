import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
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


class NativeUpdateApplyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp_root = Path(temp.name).resolve()
        self.enterContext(patch.object(tempfile, "tempdir", str(self.temp_root)))

        install = tempfile.TemporaryDirectory()
        self.addCleanup(install.cleanup)
        self.install_dir = Path(install.name).resolve()
        self.target_exe = self.install_dir / update._MAIN
        self.old_bytes = b"OLD-EXECUTABLE-BINARY-CONTENT"
        self.target_exe.write_bytes(self.old_bytes)

        self.new_bytes = b"NEW-EXECUTABLE-BINARY-CONTENT-V9"
        self.release = update.Release(
            "9.0.0", "修复与降误报", update._LIGHT,
            f"{update._DOWNLOAD}/v9.0.0/{update._LIGHT}",
            len(self.new_bytes), hashlib.sha256(self.new_bytes).hexdigest(),
        )

    def _stage_asset(self, name: str, data: bytes) -> Path:
        work = Path(tempfile.mkdtemp(prefix=update._PREFIX, dir=self.temp_root)).resolve()
        asset = work / name
        asset.write_bytes(data)
        return asset

    def _write_job(self, asset: Path, *, setup: bool = False, sha256: str | None = None,
                   old_size: int | None = None, old_time: int | None = None,
                   wait_pids: list[dict[str, int]] | None = None) -> Path:
        st = self.target_exe.stat()
        digest = sha256 if sha256 is not None else hashlib.sha256(asset.read_bytes()).hexdigest()
        mutex = update._MUTEX_PREFIX + hashlib.sha256(str(self.target_exe).encode()).hexdigest()
        job = {
            "exe": str(self.target_exe),
            "asset": str(asset),
            "waitPids": wait_pids if wait_pids is not None else [],
            "size": asset.stat().st_size,
            "sha256": digest,
            "version": "9.0.0",
            "setup": setup,
            "mutex": mutex,
            "oldSize": st.st_size if old_size is None else old_size,
            "oldTime": st.st_mtime_ns if old_time is None else old_time,
        }
        job_file = asset.parent / update._JOB_FILE
        job_file.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
        return job_file

    def test_launch_update_light_spawns_native_exe_without_powershell(self):
        asset = self._stage_asset(update._LIGHT, self.new_bytes)
        with patch.object(update, "_installed_target", return_value=self.target_exe), \
             patch.object(update, "_collect_wait_pids", return_value=[{"pid": 1234, "creationTime": 99}]), \
             patch.object(update, "_start_detached") as starter:
            update.launch_update(self.release, asset)
        starter.assert_called_once()
        cmd = starter.call_args.args[0]
        env = starter.call_args.kwargs["env"]
        job_file = asset.parent / update._JOB_FILE
        self.assertEqual(cmd, [str(asset), "--apply-update", str(job_file)])
        self.assertEqual(env.get("PYINSTALLER_RESET_ENVIRONMENT"), "1")
        self.assertNotIn("_MEIPASS2", env)
        self.assertFalse(any("powershell" in part.lower() for part in cmd))
        job = json.loads(job_file.read_text(encoding="utf-8"))
        self.assertEqual(job["exe"], str(self.target_exe))
        self.assertEqual(job["asset"], str(asset))
        self.assertFalse(job["setup"])
        self.assertEqual(job["oldSize"], len(self.old_bytes))
        self.assertEqual(job["oldTime"], self.target_exe.stat().st_mtime_ns)
        update.discard_download(asset)
        self.assertFalse(asset.parent.exists())

    def test_launch_update_setup_copies_helper_and_spawns_apply_update(self):
        setup_bytes = b"OFFLINE-SETUP-BINARY"
        setup_release = update.Release(
            "9.0.0", "", update._SETUP,
            f"{update._DOWNLOAD}/v9.0.0/{update._SETUP}",
            len(setup_bytes), hashlib.sha256(setup_bytes).hexdigest(),
        )
        asset = self._stage_asset(update._SETUP, setup_bytes)
        with patch.object(update, "_installed_target", return_value=self.target_exe), \
             patch.object(update, "_collect_wait_pids", return_value=[]), \
             patch.object(update, "_start_detached") as starter:
            update.launch_update(setup_release, asset)
        helper = asset.parent / update._HELPER_EXE
        job_file = asset.parent / update._JOB_FILE
        self.assertTrue(helper.is_file())
        self.assertEqual(helper.read_bytes(), self.old_bytes)
        self.assertEqual(starter.call_args.args[0], [str(helper), "--apply-update", str(job_file)])
        job = json.loads(job_file.read_text(encoding="utf-8"))
        self.assertTrue(job["setup"])
        update.discard_download(asset)
        self.assertFalse(asset.parent.exists())

    def test_apply_update_job_replaces_exe_restarts_and_cleans_staged(self):
        asset = self._stage_asset(update._LIGHT, self.new_bytes)
        job_file = self._write_job(asset)
        with patch.object(update, "_start_detached") as starter:
            update.apply_update_job(job_file)
        self.assertEqual(self.target_exe.read_bytes(), self.new_bytes)
        self.assertFalse(asset.parent.exists())
        self.assertEqual([p.name for p in self.install_dir.iterdir()], [update._MAIN])
        starter.assert_called_once()
        self.assertEqual(starter.call_args.args[0], [str(self.target_exe)])
        env = starter.call_args.kwargs["env"]
        self.assertEqual(env[update._NOTICE], "9.0.0")
        self.assertEqual(env[update._NOTICE_EXE], str(self.target_exe))
        self.assertEqual(env[update._CLEANUP_DIR], str(asset.parent))
        self.assertEqual(env["PYINSTALLER_RESET_ENVIRONMENT"], "1")

    def test_apply_update_job_rolls_back_when_restart_fails(self):
        asset = self._stage_asset(update._LIGHT, self.new_bytes)
        job_file = self._write_job(asset)
        with patch.object(update, "_start_detached", side_effect=OSError("模拟重启失败")):
            with self.assertRaisesRegex(OSError, "模拟重启失败"):
                update.apply_update_job(job_file)
        self.assertEqual(self.target_exe.read_bytes(), self.old_bytes)
        self.assertEqual([p.name for p in self.install_dir.iterdir()], [update._MAIN])
        self.assertFalse(asset.parent.exists())

    def test_apply_update_job_rejects_sha256_mismatch_and_cleans_up(self):
        asset = self._stage_asset(update._LIGHT, self.new_bytes)
        job_file = self._write_job(asset, sha256="0" * 64)
        with patch.object(update, "_start_detached") as starter:
            with self.assertRaisesRegex(RuntimeError, "更新附件复核失败"):
                update.apply_update_job(job_file)
        starter.assert_not_called()
        self.assertEqual(self.target_exe.read_bytes(), self.old_bytes)
        self.assertFalse(asset.parent.exists())

    def test_apply_update_job_rejects_old_time_or_size_change(self):
        asset = self._stage_asset(update._LIGHT, self.new_bytes)
        job_file = self._write_job(asset, old_time=self.target_exe.stat().st_mtime_ns - 1000)
        with patch.object(update, "_start_detached") as starter:
            with self.assertRaisesRegex(RuntimeError, "原程序文件已改变"):
                update.apply_update_job(job_file)
        starter.assert_not_called()
        self.assertEqual(self.target_exe.read_bytes(), self.old_bytes)
        self.assertFalse(asset.parent.exists())

    def test_apply_update_job_setup_mode_runs_installer_and_checks_exit_code(self):
        setup_bytes = b"OFFLINE-SETUP-BINARY"
        asset = self._stage_asset(update._SETUP, setup_bytes)
        job_file = self._write_job(asset, setup=True)
        with patch.object(update.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run:
            update.apply_update_job(job_file)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], [str(asset), "--update-dir", str(self.install_dir)])
        self.assertFalse(asset.parent.exists())

        asset2 = self._stage_asset(update._SETUP, setup_bytes)
        job_file2 = self._write_job(asset2, setup=True)
        with patch.object(update.subprocess, "run", return_value=SimpleNamespace(returncode=7)):
            with self.assertRaisesRegex(RuntimeError, "安装器退出码：7"):
                update.apply_update_job(job_file2)
        self.assertFalse(asset2.parent.exists())

    def test_apply_update_cli_and_main_entry_interception(self):
        import main as entry_main
        asset = self._stage_asset(update._LIGHT, self.new_bytes)
        job_file = self._write_job(asset)
        with patch.object(update, "_start_detached"):
            rc = entry_main._maybe_apply_update(["main.py", "--apply-update", str(job_file)])
        self.assertEqual(rc, 0)
        self.assertEqual(self.target_exe.read_bytes(), self.new_bytes)

        bad_asset = self._stage_asset(update._LIGHT, self.new_bytes)
        bad_job = self._write_job(bad_asset, sha256="f" * 64)
        with patch.object(update, "_show_update_error") as show_err:
            rc = update.apply_update_cli(str(bad_job))
        self.assertEqual(rc, 1)
        show_err.assert_called_once()
        self.assertIn("复核失败", show_err.call_args.args[0])

    def test_real_subprocess_main_py_apply_update_rolls_back_invalid_pe_without_gui(self):
        import os
        import subprocess
        import sys
        asset = self._stage_asset(update._LIGHT, self.new_bytes)
        job_file = self._write_job(asset)
        main_py = Path(__file__).resolve().parents[1] / "main.py"
        env = dict(os.environ, TEMP=str(self.temp_root), TMP=str(self.temp_root),
                   SHOPMAP_UPDATE_NO_POPUP="1")
        proc = subprocess.run(
            [sys.executable, str(main_py), "--apply-update", str(job_file)],
            cwd=str(main_py.parent),
            env=env,
            capture_output=True,
            timeout=30,
        )
        # 假字节不是有效 PE，重启失败会触发真实子进程回滚并退出码 1，且原文件保持完整
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.target_exe.read_bytes(), self.old_bytes)
        self.assertFalse(asset.parent.exists())

    def test_consume_update_notice_cleans_staged_directory(self):
        import os
        asset = self._stage_asset(update._LIGHT, self.new_bytes)
        with patch.dict(os.environ, {update._CLEANUP_DIR: str(asset.parent)}, clear=False):
            update.consume_update_notice()
        self.assertFalse(asset.parent.exists())

    def test_no_powershell_or_wscript_in_software_update(self):
        source = (Path(__file__).resolve().parents[1] / "shopmap" / "software_update.py").read_text("utf-8")
        for forbidden in ("powershell", "-EncodedCommand", "WScript.Shell", "CreateToolhelp32Snapshot"):
            self.assertNotIn(forbidden, source)

    def test_replace_file_retries_on_transient_sharing_violation(self):
        import os
        if os.name != "nt":
            self.skipTest("Windows ReplaceFileW retry test")
        stage = self.install_dir / "stage.tmp"
        backup = self.install_dir / "stage.tmp.bak"
        stage.write_bytes(self.new_bytes)
        real_kernel = update._kernel32()
        attempts = {"n": 0}

        def flaky_replace(target, replacement, bak, flags, excl, resv):
            attempts["n"] += 1
            if attempts["n"] < 3:
                update.ctypes.set_last_error(32)  # ERROR_SHARING_VIOLATION
                return 0
            return real_kernel.ReplaceFileW(target, replacement, bak, flags, excl, resv)

        fake_kernel = SimpleNamespace(ReplaceFileW=flaky_replace)
        with patch.object(update, "_kernel32", return_value=fake_kernel), \
             patch.object(update.time, "sleep") as sleeper:
            update._replace_file(self.target_exe, stage, backup)
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(sleeper.call_count, 2)
        self.assertEqual(self.target_exe.read_bytes(), self.new_bytes)
        self.assertEqual(backup.read_bytes(), self.old_bytes)
        backup.unlink(missing_ok=True)
