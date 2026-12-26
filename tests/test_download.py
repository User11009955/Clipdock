import atexit
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_TEST_ROOT = tempfile.mkdtemp(prefix="clipdock-download-tests-")
_ORIGINAL_LOCALAPPDATA = os.environ.get("LOCALAPPDATA")
os.environ["LOCALAPPDATA"] = os.path.join(_TEST_ROOT, "Local")
os.makedirs(os.environ["LOCALAPPDATA"], exist_ok=True)
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import app

if _ORIGINAL_LOCALAPPDATA is None:
    os.environ.pop("LOCALAPPDATA", None)
else:
    os.environ["LOCALAPPDATA"] = _ORIGINAL_LOCALAPPDATA


def _teardown_test_root():
    shutil.rmtree(_TEST_ROOT, ignore_errors=True)


atexit.register(_teardown_test_root)


class ProgressLineTests(unittest.TestCase):
    def test_clipdock_prog_format(self):
        job = {}
        matched = app._handle_progress_line(job, "CLIPDOCK_PROG: 42.5%| 3.20MiB/s| 00:10")
        self.assertTrue(matched)
        self.assertEqual(job["progress"], {"percent": 42.5, "speed": "3.20MiB/s", "eta": "00:10"})

    def test_download_prefix_format(self):
        job = {}
        matched = app._handle_progress_line(job, "download: 10%| 1.00MiB/s| 00:01")
        self.assertTrue(matched)
        self.assertEqual(job["progress"]["percent"], 10.0)
        self.assertEqual(job["progress"]["speed"], "1.00MiB/s")
        self.assertEqual(job["progress"]["eta"], "00:01")

    def test_postprocess_prefix_switches_stage(self):
        job = {}
        matched = app._handle_progress_line(job, "[Merger] Merging formats into output.mp4")
        self.assertFalse(matched)
        self.assertEqual(job["progress"]["stage"], "Processing...")
        self.assertIsNone(job["progress"]["percent"])


class DownloadArgumentTests(unittest.TestCase):
    def _capture_cmd(self, format_choice="video", options=None, url="https://example.com/video"):
        job_id = "dlargtest"
        job = {
            "id": job_id,
            "status": "queued",
            "url": url,
            "title": "Test",
            "download_retries": 0,
            "save_dir": "",
            "cancelled": False,
            "progress": {"percent": None, "speed": "", "eta": ""},
        }
        with mock.patch.object(app, "jobs", {job_id: job}), \
             mock.patch.object(app, "DOWNLOAD_DIR", tempfile.mkdtemp(prefix="clipdock-dl-", dir=_TEST_ROOT)), \
             mock.patch.object(app, "_fail_job") as fail_job, \
             mock.patch.object(app, "_run_download_cmd", return_value=(1, ["ERROR: test"], False)) as run:
            app.run_download(job_id, job["url"], format_choice, None, options or {})
        self.assertTrue(fail_job.called)
        return run.call_args.args[1]

    def test_force_ipv4_in_ytdlp_base(self):
        with mock.patch.object(app, "FORCE_IPV4", True):
            base = app._ytdlp_base()
        self.assertIn("--force-ipv4", base)

    def test_force_ipv4_off_by_default(self):
        with mock.patch.object(app, "FORCE_IPV4", False):
            base = app._ytdlp_base()
        self.assertNotIn("--force-ipv4", base)

    def test_ytdlp_base_passes_plugins_directory(self):
        base = app._ytdlp_base()
        self.assertIn("--plugin-dirs", base)
        value = base[base.index("--plugin-dirs") + 1]
        self.assertEqual(value, os.path.join(app.RESOURCE_DIR, "plugins"))

    def test_format_rank_prefers_direct_http_over_hls(self):
        hls = {
            "height": 1440,
            "vcodec": "vp09.00.50.08",
            "protocol": "m3u8_native",
            "tbr": 28962.5,
        }
        direct_webm = {
            "height": 1440,
            "vcodec": "vp9",
            "protocol": "https",
            "tbr": 3160.2,
        }
        direct_mp4 = {
            "height": 1440,
            "vcodec": "av01.0.12M.08",
            "protocol": "http",
            "tbr": 1855.3,
        }
        self.assertGreater(app._format_rank(direct_webm), app._format_rank(hls))
        self.assertGreater(app._format_rank(direct_mp4), app._format_rank(hls))
        # Если прямых форматов нет, HLS-форматы по-прежнему сравниваются по tbr.
        hls_low = {"height": 1440, "vcodec": "vp9", "protocol": "m3u8_native", "tbr": 1000}
        self.assertGreater(app._format_rank(hls), app._format_rank(hls_low))

    def test_parallel_mode_values(self):
        self.assertEqual(app._parallel_mode("all"), "all")
        self.assertEqual(app._parallel_mode("auto"), "all")
        self.assertEqual(app._parallel_mode("1"), "all")
        self.assertEqual(app._parallel_mode("youtube"), "youtube")
        self.assertEqual(app._parallel_mode("off"), "off")
        self.assertEqual(app._parallel_mode("0"), "off")

    def test_tool_env_exposes_parallel_settings(self):
        with mock.patch.object(app, "PARALLEL_DOWNLOAD_MODE", "youtube"), \
             mock.patch.object(app, "YOUTUBE_CONNECTIONS", 3):
            env = app._tool_env()
        self.assertEqual(env["CLIPDOCK_YOUTUBE_PARALLEL"], "youtube")
        self.assertEqual(env["CLIPDOCK_YOUTUBE_CONNECTIONS"], "3")

    def test_tool_env_uses_per_job_connections(self):
        with mock.patch.object(app, "YOUTUBE_CONNECTIONS", 5):
            self.assertEqual(app._tool_env()["CLIPDOCK_YOUTUBE_CONNECTIONS"], "5")
            self.assertEqual(app._tool_env(2)["CLIPDOCK_YOUTUBE_CONNECTIONS"], "2")
            self.assertEqual(app._tool_env(99)["CLIPDOCK_YOUTUBE_CONNECTIONS"], "6")
            self.assertEqual(app._tool_env(0)["CLIPDOCK_YOUTUBE_CONNECTIONS"], "1")

    def test_start_download_snapshots_parallel_connections(self):
        client = app.app.test_client()
        with mock.patch.object(app, "YOUTUBE_CONNECTIONS", 6), \
             mock.patch.object(app.download_executor, "submit") as submit:
            resp = client.post("/api/download", json={
                "url": "https://example.com/video",
                "format": "video",
                "title": "Parallel snapshot test",
            })
            self.assertEqual(resp.status_code, 200)
            job_id = resp.get_json()["job_id"]
            try:
                self.assertEqual(app.jobs[job_id]["parallel_connections"], 6)
            finally:
                app.jobs.pop(job_id, None)
        self.assertTrue(submit.called)

    def test_youtube_domain_detection_not_substring(self):
        for url in (
            "https://www.youtube.com/watch?v=x",
            "https://m.youtube.com/watch?v=x",
            "https://music.youtube.com/watch?v=x",
            "https://youtu.be/x",
            "https://www.youtube-nocookie.com/embed/x",
        ):
            with self.subTest(url=url):
                self.assertTrue(app._is_youtube_url(url))
        for url in (
            "https://example.com/watch?v=youtube.com",
            "https://notyoutube.com/watch?v=x",
            "https://youtube.com.evil.example/watch?v=x",
            "https://example.com/youtu.be",
        ):
            with self.subTest(url=url):
                self.assertFalse(app._is_youtube_url(url))

    def test_youtube_trim_uses_local_trim_for_audio(self):
        url = "https://www.youtube.com/watch?v=lyOAqxGlVm8"
        cmd = self._capture_cmd(
            format_choice="audio",
            options={"start": "0", "end": "02:00:00", "embed_metadata": True},
            url=url,
        )
        self.assertNotIn("--download-sections", cmd)
        self.assertNotIn("-x", cmd)
        self.assertEqual(cmd[cmd.index("-f") + 1], "bestaudio/best")
        self.assertIn("--write-thumbnail", cmd)
        self.assertIn("--convert-thumbnails", cmd)

    def test_youtube_trim_uses_local_trim_for_video_and_m4a(self):
        url = "https://www.youtube.com/watch?v=lyOAqxGlVm8"
        for format_choice in ("video", "m4a"):
            with self.subTest(format_choice=format_choice):
                cmd = self._capture_cmd(
                    format_choice=format_choice,
                    options={"start": "10", "end": "20"},
                    url=url,
                )
                self.assertNotIn("--download-sections", cmd)

    def test_non_youtube_trim_still_uses_ytdlp_sections(self):
        cmd = self._capture_cmd(options={"start": "10", "end": "20"})
        self.assertIn("--download-sections", cmd)
        self.assertIn("*10-20", cmd)

    def test_http_chunk_size_can_be_disabled(self):
        for value, expected in (("10M", True), ("2M", True), ("", False), ("0", False), ("off", False)):
            with self.subTest(value=value):
                with mock.patch.object(app, "HTTP_CHUNK_SIZE", value):
                    cmd = self._capture_cmd()
                if expected:
                    self.assertIn("--http-chunk-size", cmd)
                    self.assertEqual(cmd[cmd.index("--http-chunk-size") + 1], value)
                else:
                    self.assertNotIn("--http-chunk-size", cmd)


class SettingsApiTests(unittest.TestCase):
    def setUp(self):
        self.client = app.app.test_client()
        with app._settings_lock:
            self._saved_settings = dict(app.APP_SETTINGS)
            self._saved_save_dir = app.SAVE_DIR
            self._saved_retries = app.DOWNLOAD_RETRIES
            self._saved_parallel = app.YOUTUBE_CONNECTIONS
        self._settings_exists = os.path.isfile(app.SETTINGS_FILE)
        self._settings_bytes = b""
        if self._settings_exists:
            with open(app.SETTINGS_FILE, "rb") as f:
                self._settings_bytes = f.read()

    def tearDown(self):
        with app._settings_lock:
            app.APP_SETTINGS.clear()
            app.APP_SETTINGS.update(self._saved_settings)
            app.SAVE_DIR = self._saved_save_dir
            app.DOWNLOAD_RETRIES = self._saved_retries
            app.YOUTUBE_CONNECTIONS = self._saved_parallel
        try:
            if self._settings_exists:
                with open(app.SETTINGS_FILE, "wb") as f:
                    f.write(self._settings_bytes)
            elif os.path.exists(app.SETTINGS_FILE):
                os.remove(app.SETTINGS_FILE)
        except OSError:
            pass

    def _post(self, **overrides):
        body = {
            "save_dir": "",
            "download_retries": 3,
            "parallel_connections": 4,
            "use_browser_cookies": True,
        }
        body.update(overrides)
        return self.client.post("/api/settings", json=body)

    def test_get_settings_includes_parallel_connections(self):
        with mock.patch.object(app, "YOUTUBE_CONNECTIONS", 5):
            resp = self.client.get("/api/settings")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["parallel_connections"], 5)

    def test_post_accepts_bounds_and_persists(self):
        for value in (1, 6):
            with self.subTest(value=value):
                resp = self._post(parallel_connections=value)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.get_json()["parallel_connections"], value)
                self.assertEqual(app.YOUTUBE_CONNECTIONS, value)
                self.assertEqual(app.APP_SETTINGS["parallel_connections"], value)
                with open(app.SETTINGS_FILE, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                self.assertEqual(saved["parallel_connections"], value)

    def test_post_rejects_invalid_parallel_connections(self):
        baseline = app.YOUTUBE_CONNECTIONS
        for value in (0, 7, -1, "abc", True, False):
            with self.subTest(value=value):
                resp = self._post(parallel_connections=value)
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(
                    resp.get_json()["error"],
                    "Parallel connections must be a number from 1 to 6",
                )
                self.assertEqual(app.YOUTUBE_CONNECTIONS, baseline)

    def test_post_without_parallel_connections_keeps_current(self):
        first = self._post(parallel_connections=5)
        self.assertEqual(first.status_code, 200)
        body = {
            "save_dir": "",
            "download_retries": 3,
            "use_browser_cookies": True,
        }
        second = self.client.post("/api/settings", json=body)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.get_json()["parallel_connections"], 5)
        self.assertEqual(app.YOUTUBE_CONNECTIONS, 5)

    def test_post_rolls_back_parallel_connections_on_write_failure(self):
        self.assertEqual(self._post(parallel_connections=4).status_code, 200)
        with mock.patch.object(app, "_write_settings_locked", return_value=False):
            resp = self._post(parallel_connections=6)
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(app.YOUTUBE_CONNECTIONS, 4)
        self.assertEqual(app.APP_SETTINGS.get("parallel_connections"), 4)


class TerminateProcessTests(unittest.TestCase):
    class FakeProc:
        def __init__(self):
            self.pid = 12345
            self.terminated = False
            self.killed = False
            self.waited = False

        def poll(self):
            return None

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True

        def wait(self, timeout=None):
            self.waited = True
            return 0

    def test_windows_uses_taskkill_tree(self):
        proc = self.FakeProc()
        with mock.patch.object(app.os, "name", "nt"), \
             mock.patch.object(app.subprocess, "run") as run:
            app._terminate_process(proc)
        run.assert_called_once()
        args = run.call_args.args[0]
        self.assertEqual(args[:4], ["taskkill", "/F", "/T", "/PID"])
        self.assertEqual(args[4], "12345")

    def test_posix_kills_process_group(self):
        proc = self.FakeProc()
        with mock.patch.object(app.os, "name", "posix"), \
             mock.patch.object(app.os, "getpgid", return_value=proc.pid, create=True), \
             mock.patch.object(app.os, "killpg", create=True) as killpg:
            app._terminate_process(proc)
        killpg.assert_called_once_with(proc.pid, app.signal.SIGTERM)
        self.assertTrue(proc.waited)
        self.assertFalse(proc.killed)


if __name__ == "__main__":
    unittest.main()
