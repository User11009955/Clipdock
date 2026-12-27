import atexit
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_TEST_ROOT = tempfile.mkdtemp(prefix="clipdock-history-tests-")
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


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="history-", dir=_TEST_ROOT))
        self.client = app.app.test_client()
        with app._history_lock:
            self._old_history = list(app.HISTORY)
            app.HISTORY.clear()
        self._old_history_file = app.HISTORY_FILE
        app.HISTORY_FILE = str(self.tmp / "history.json")

    def tearDown(self):
        with app._history_lock:
            app.HISTORY[:] = self._old_history
        app.HISTORY_FILE = self._old_history_file
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_history_cleans_dead_entries_and_returns_metadata(self):
        media = self.tmp / "alive.mp4"
        media.write_bytes(b"video")
        sub = self.tmp / "alive.srt"
        sub.write_text("1\n00:00:00,000 --> 00:00:01,000\nhello\n", encoding="utf-8")
        old_sub = self.tmp / "old.srt"
        old_sub.write_text("old subtitle", encoding="utf-8")
        missing_media = self.tmp / "gone.mp4"
        missing_sub = self.tmp / "gone.srt"
        old_missing_media = self.tmp / "oldgone.mp4"
        with app._history_lock:
            app.HISTORY[:] = [
                {
                    "id": "alive", "url": "https://example.com/alive", "title": "Alive",
                    "filename": "alive.mp4", "path": str(media), "saved": True,
                    "subtitles": ["alive.srt"], "subtitle_paths": [str(sub)],
                    "folder": str(self.tmp), "finished_at": 10.0,
                },
                {
                    "id": "dead", "url": "https://example.com/dead", "title": "Dead",
                    "filename": "gone.mp4", "path": str(missing_media), "saved": True,
                    "subtitles": ["gone.srt"], "subtitle_paths": [str(missing_sub)],
                    "finished_at": 20.0,
                },
                {
                    "id": "oldsub", "url": "https://example.com/oldsub", "title": "Old sub",
                    "filename": "old.mp4", "path": str(old_missing_media), "saved": True,
                    "subtitles": ["old.srt"], "finished_at": 30.0,
                },
                {
                    "id": "olddead", "url": "https://example.com/olddead", "title": "Old dead",
                    "filename": "oldgone.mp4", "path": str(old_missing_media), "saved": True,
                    "subtitles": ["oldgone.srt"], "finished_at": 40.0,
                },
            ]
        resp = self.client.get("/api/history")
        self.assertEqual(resp.status_code, 200)
        items = {item["id"]: item for item in resp.get_json()}
        self.assertEqual(set(items), {"alive", "oldsub"})
        self.assertTrue(items["alive"]["exists"])
        self.assertTrue(items["alive"]["has_media"])
        self.assertEqual(items["alive"]["media_ext"], "MP4")
        self.assertEqual(items["alive"]["subtitles"], ["alive.srt"])
        self.assertEqual(items["alive"]["subtitle_exts"], ["SRT"])
        self.assertTrue(items["oldsub"]["exists"])
        self.assertFalse(items["oldsub"]["has_media"])
        self.assertEqual(items["oldsub"]["media_ext"], "")
        self.assertEqual(items["oldsub"]["subtitles"], ["old.srt"])
        self.assertEqual(items["oldsub"]["subtitle_exts"], ["SRT"])
        with open(app.HISTORY_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual([entry["id"] for entry in saved], ["alive", "oldsub"])

    def test_history_subtitle_only_entry_reveal_and_file(self):
        sub = self.tmp / "only.srt"
        content = b"1\n00:00:00,000 --> 00:00:01,000\nsubtitle\n"
        sub.write_bytes(content)
        entry = {
            "id": "subonly", "url": "https://example.com/video", "title": "Subtitle only",
            "filename": "video.mp4", "path": str(self.tmp / "missing.mp4"), "saved": True,
            "subtitles": ["only.srt"], "subtitle_paths": [str(sub)],
            "folder": "", "finished_at": 1.0,
        }
        with app._history_lock:
            app.HISTORY[:] = [entry]
        items = self.client.get("/api/history").get_json()
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertFalse(item["has_media"])
        self.assertEqual(item["media_ext"], "")
        self.assertEqual(item["subtitles"], ["only.srt"])
        self.assertEqual(item["subtitle_exts"], ["SRT"])
        self.assertTrue(item["exists"])
        with mock.patch.object(app, "_reveal_path", return_value=True) as reveal:
            resp = self.client.post("/api/history/reveal/subonly")
        self.assertEqual(resp.status_code, 200)
        reveal.assert_called_once_with(str(sub))
        resp = self.client.get("/api/history/file/subonly")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, content)
        self.assertIn("only.srt", resp.headers.get("Content-Disposition", ""))
        resp.close()

    def test_history_all_files_missing_returns_404_on_actions(self):
        with app._history_lock:
            app.HISTORY[:] = [{
                "id": "gone", "url": "https://example.com/gone", "title": "Gone",
                "filename": "gone.mp4", "path": str(self.tmp / "gone.mp4"), "saved": True,
                "subtitles": ["gone.srt"], "subtitle_paths": [str(self.tmp / "gone.srt")],
                "finished_at": 1.0,
            }]
        self.assertEqual(self.client.get("/api/history").get_json(), [])
        self.assertEqual(self.client.post("/api/history/reveal/gone").status_code, 404)
        self.assertEqual(self.client.get("/api/history/file/gone").status_code, 404)

    def _seed_history_entries(self):
        now = time.time()
        specs = [
            ("m30", 1800, "Recent", "recent.mp4"),
            ("h2", 7200, "Two hours", "two.mp4"),
            ("d3", 3 * 86400, "Three days", "three.mp4"),
            ("d10", 10 * 86400, "Ten days", "ten.mp4"),
            ("d40", 40 * 86400, "Forty days", "forty.mp4"),
        ]
        files = {}
        entries = []
        for entry_id, age, title, filename in specs:
            path = self.tmp / filename
            path.write_bytes(b"media-" + entry_id.encode())
            files[entry_id] = path
            entries.append({
                "id": entry_id,
                "url": f"https://example.com/{entry_id}",
                "title": title,
                "filename": filename,
                "path": str(path),
                "saved": True,
                "subtitles": [],
                "subtitle_paths": [],
                "folder": "",
                "finished_at": now - age,
            })
        with app._history_lock:
            app.HISTORY[:] = entries
        return files

    def test_delete_history_by_range_removes_old_entries_and_keeps_files(self):
        all_ids = ["m30", "h2", "d3", "d10", "d40"]
        cases = (
            ("1h", {"m30"}),
            ("24h", {"m30", "h2"}),
            ("7d", {"m30", "h2", "d3"}),
            ("30d", {"m30", "h2", "d3", "d10"}),
            ("all", set(all_ids)),
        )
        for range_name, expected_removed in cases:
            with self.subTest(range=range_name):
                files = self._seed_history_entries()
                resp = self.client.delete("/api/history", json={"range": range_name})
                self.assertEqual(resp.status_code, 200)
                body = resp.get_json()
                self.assertTrue(body["ok"])
                self.assertEqual(body["removed"], len(expected_removed))
                remaining_ids = [entry_id for entry_id in all_ids if entry_id not in expected_removed]
                self.assertEqual(body["remaining"], len(remaining_ids))
                with app._history_lock:
                    self.assertEqual([entry["id"] for entry in app.HISTORY], remaining_ids)
                with open(app.HISTORY_FILE, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                self.assertEqual([entry["id"] for entry in saved], remaining_ids)
                # Очистка истории не должна трогать скачанные файлы.
                for path in files.values():
                    self.assertTrue(path.is_file(), path)

    def test_delete_history_by_ids_removes_only_selected_entries(self):
        files = self._seed_history_entries()
        resp = self.client.delete("/api/history", json={"ids": ["h2", "d10", "missing"]})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body, {"ok": True, "removed": 2, "remaining": 3})
        with app._history_lock:
            self.assertEqual([entry["id"] for entry in app.HISTORY], ["m30", "d3", "d40"])
        with open(app.HISTORY_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual([entry["id"] for entry in saved], ["m30", "d3", "d40"])
        for path in files.values():
            self.assertTrue(path.is_file(), path)

    def test_delete_history_rejects_invalid_payloads(self):
        self._seed_history_entries()
        bad_payloads = (
            None,
            {},
            {"range": "2h"},
            {"range": 24},
            {"range": ["24h"]},
            {"range": "24h", "ids": ["h2"]},
            {"ids": []},
            {"ids": "h2"},
            {"ids": [""]},
            {"ids": ["h2", "  "]},
            {"ids": ["h2", 5]},
            {"ids": [None]},
        )
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                if payload is None:
                    resp = self.client.delete("/api/history", data="not-json", content_type="application/json")
                else:
                    resp = self.client.delete("/api/history", json=payload)
                self.assertEqual(resp.status_code, 400)
                with app._history_lock:
                    self.assertEqual(len(app.HISTORY), 5)
        resp = self.client.delete("/api/history", json={"range": "24h"})
        self.assertEqual(resp.status_code, 200)


class SaveFolderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="savefolder-", dir=_TEST_ROOT))
        self.downloads = self.tmp / "downloads"
        self.save_dir = self.tmp / "saved"
        self.downloads.mkdir()
        self.save_dir.mkdir()
        self._old_download_dir = app.DOWNLOAD_DIR
        self._old_history_file = app.HISTORY_FILE
        with app._history_lock:
            self._old_history = list(app.HISTORY)
            app.HISTORY.clear()
        app.DOWNLOAD_DIR = str(self.downloads)
        app.HISTORY_FILE = str(self.tmp / "history.json")

    def tearDown(self):
        app.DOWNLOAD_DIR = self._old_download_dir
        app.HISTORY_FILE = self._old_history_file
        with app._history_lock:
            app.HISTORY[:] = self._old_history
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_job(self, job_id, title, format_choice, options, files, side_effect=None, url="https://example.com/video", custom_filename=""):
        for name, content in files.items():
            (self.downloads / name).write_bytes(content)
        job = {
            "id": job_id,
            "status": "queued",
            "url": url,
            "title": title,
            "custom_filename": custom_filename,
            "save_dir": str(self.save_dir),
            "download_retries": 0,
            "parallel_connections": 4,
            "allocated_connections": 0,
            "folder": "",
            "subtitle_paths": [],
            "created": 1.0,
            "updated": 1.0,
            "progress": {"percent": None, "speed": "", "eta": ""},
            "cancelled": False,
            "process": None,
            "saved": False,
        }
        app.jobs[job_id] = job
        try:
            if side_effect is None:
                cmd_ctx = mock.patch.object(app, "_run_download_cmd", return_value=(0, [], False))
            else:
                cmd_ctx = mock.patch.object(app, "_run_download_cmd", side_effect=side_effect)
            with cmd_ctx:
                app.run_download(job_id, job["url"], format_choice, None, options)
        finally:
            app.jobs.pop(job_id, None)
        return job

    def test_unique_dir_creates_numbered_folders(self):
        first = app._unique_dir(str(self.tmp), "My Video")
        second = app._unique_dir(str(self.tmp), "My Video")
        third = app._unique_dir(str(self.tmp), "My Video")
        self.assertEqual(
            [os.path.basename(p) for p in (first, second, third)],
            ["My Video", "My Video (1)", "My Video (2)"],
        )
        for path in (first, second, third):
            self.assertTrue(os.path.isdir(path))

    def test_media_with_sidecar_subtitles_creates_unique_folder(self):
        job_id = "jobwithsubs"
        job = self._run_job(
            job_id,
            "My Video",
            "video",
            {"subtitles": True, "sub_format": "srt"},
            {
                f"{job_id}.mp4": b"video-data",
                f"{job_id}.en.srt": b"en",
                f"{job_id}.ru.srt": b"ru",
            },
        )
        self.assertEqual(job["status"], "done")
        self.assertTrue(job["saved"])
        folder = self.save_dir / "My Video"
        self.assertEqual(Path(job["folder"]), folder)
        self.assertEqual(Path(job["file"]), folder / "My Video.mp4")
        self.assertEqual((folder / "My Video.mp4").read_bytes(), b"video-data")
        self.assertEqual(len(job["subtitle_paths"]), 2)
        self.assertTrue(all(Path(p).is_file() for p in job["subtitle_paths"]))
        self.assertTrue(all(Path(p).parent == folder for p in job["subtitle_paths"]))
        self.assertEqual(job["allocated_connections"], 0)

        # Повторная загрузка с тем же названием должна получить "My Video (1)".
        job_id2 = "jobwithsubs2"
        job2 = self._run_job(
            job_id2,
            "My Video",
            "video",
            {"subtitles": True, "sub_format": "srt"},
            {f"{job_id2}.mp4": b"second", f"{job_id2}.en.srt": b"sub"},
        )
        self.assertEqual(job2["status"], "done")
        self.assertEqual(Path(job2["folder"]), self.save_dir / "My Video (1)")
        with open(app.HISTORY_FILE, "r", encoding="utf-8") as f:
            saved_history = {entry["id"]: entry for entry in json.load(f)}
        self.assertEqual(saved_history[job_id]["folder"], str(folder))
        self.assertEqual(saved_history[job_id]["subtitle_paths"], job["subtitle_paths"])
        items = {item["id"]: item for item in app.app.test_client().get("/api/history").get_json()}
        self.assertEqual(items[job_id]["media_ext"], "MP4")
        self.assertEqual(len(items[job_id]["subtitles"]), 2)
        self.assertEqual(items[job_id]["subtitle_exts"], ["SRT"])

    def test_single_media_file_has_no_subfolder(self):
        job_id = "jobsingle"
        job = self._run_job(
            job_id,
            "Solo",
            "video",
            {},
            {f"{job_id}.mp4": b"solo-video"},
        )
        self.assertEqual(job["status"], "done")
        self.assertTrue(job["saved"])
        self.assertEqual(job["folder"], "")
        self.assertEqual(Path(job["file"]), self.save_dir / "Solo.mp4")
        self.assertTrue((self.save_dir / "Solo.mp4").is_file())
        self.assertFalse((self.save_dir / "Solo").exists())

    def test_subs_mode_creates_folder_only_for_multiple_subtitles(self):
        multi_id = "jobsubsmulti"
        multi = self._run_job(
            multi_id,
            "Subs Title",
            "subs",
            {"sub_format": "srt"},
            {f"{multi_id}.en.srt": b"en", f"{multi_id}.ru.srt": b"ru"},
        )
        self.assertEqual(multi["status"], "done")
        self.assertEqual(Path(multi["folder"]), self.save_dir / "Subs Title")
        self.assertTrue(Path(multi["file"]).is_file())
        self.assertTrue(all(Path(p).parent == self.save_dir / "Subs Title" for p in multi["subtitle_paths"]))

        single_id = "jobsubssingle"
        single = self._run_job(
            single_id,
            "Subs Solo",
            "subs",
            {"sub_format": "srt"},
            {f"{single_id}.en.srt": b"en"},
        )
        self.assertEqual(single["status"], "done")
        self.assertEqual(single["folder"], "")
        self.assertEqual(Path(single["file"]), self.save_dir / "Subs Solo.en.srt")
        self.assertFalse((self.save_dir / "Subs Solo").exists())


    def test_empty_title_is_resolved_from_ytdlp_title_marker(self):
        job_id = "jobnotitle"
        captured = {}

        def fake_run(job, args, options, is_subs_only):
            fmt = args[args.index("--print-to-file") + 1]
            marker = args[args.index("--print-to-file") + 2]
            captured["fmt"] = fmt
            Path(marker).write_text("NA\nResolved Video Title\nNA\n", encoding="utf-8")
            (self.downloads / f"{job_id}.mp4").write_bytes(b"video")
            return 0, [], False

        job = self._run_job(job_id, "", "video", {}, {}, side_effect=fake_run)
        self.assertEqual(captured.get("fmt"), "pre_process:%(title)s")
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["title"], "Resolved Video Title")
        self.assertEqual(job["filename"], "Resolved Video Title.mp4")
        self.assertTrue((self.save_dir / "Resolved Video Title.mp4").is_file())

    def test_empty_title_resolved_for_subs_only_using_pre_process_marker(self):
        job_id = "jobsubsnotitle"
        captured = {}

        def fake_run(job, args, options, is_subs_only):
            fmt = args[args.index("--print-to-file") + 1]
            marker = args[args.index("--print-to-file") + 2]
            captured["fmt"] = fmt
            Path(marker).write_text("NA\nSubs Only Title\n", encoding="utf-8")
            (self.downloads / f"{job_id}.en.srt").write_bytes(b"1\n00:00:00,000 --> 00:00:01,000\ntext\n")
            return 0, [], False

        job = self._run_job(
            job_id, "", "subs", {"sub_format": "srt"}, {}, side_effect=fake_run
        )
        self.assertEqual(captured.get("fmt"), "pre_process:%(title)s")
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["title"], "Subs Only Title")
        self.assertEqual(job["filename"], "Subs Only Title.en.srt")
        self.assertTrue(Path(job["file"]).is_file())

    def test_long_title_with_subtitles_fits_windows_path_limit(self):
        job_id = "joblongtitle"
        long_title = "Очень длинное название видео с пробелами " * 8

        def fake_run(job, args, options, is_subs_only):
            (self.downloads / f"{job_id}.mp4").write_bytes(b"video")
            (self.downloads / f"{job_id}.en.srt").write_bytes(b"sub")
            return 0, [], False

        job = self._run_job(
            job_id, long_title, "video",
            {"subtitles": True, "sub_format": "srt"},
            {}, side_effect=fake_run,
        )
        self.assertEqual(job["status"], "done")
        self.assertTrue(job["saved"])
        self.assertTrue(Path(job["file"]).is_file())
        self.assertTrue(all(Path(p).is_file() for p in job["subtitle_paths"]))
        if os.name == "nt":
            self.assertLessEqual(len(os.path.abspath(job["file"])), 260)
            for path in job["subtitle_paths"]:
                self.assertLessEqual(len(os.path.abspath(path)), 260)

    def test_local_trim_shifts_and_clips_sidecar_subtitles(self):
        job_id = "jobtrimsubs"
        srt = (
            "1\n01:00:05,000 --> 01:00:10,000\nfirst line\n\n"
            "2\n01:04:58,000 --> 01:05:05,000\nedge line\n\n"
            "3\n01:05:10,000 --> 01:05:15,000\nlate line\n"
        )

        def fake_run(job, args, options, is_subs_only):
            (self.downloads / f"{job_id}.mp4").write_bytes(b"video")
            (self.downloads / f"{job_id}.en.srt").write_text(srt, encoding="utf-8")
            return 0, [], False

        with mock.patch.object(app, "_trim_media_file", return_value=(True, "")):
            job = self._run_job(
                job_id, "Trimmed", "video",
                {"start": "01:00:00", "end": "01:05:00", "subtitles": True, "sub_format": "srt"},
                {}, side_effect=fake_run, url="https://www.youtube.com/watch?v=test",
            )
        self.assertEqual(job["status"], "done")
        self.assertEqual(len(job["subtitle_paths"]), 1)
        content = Path(job["subtitle_paths"][0]).read_text(encoding="utf-8")
        self.assertIn("00:00:05,000 --> 00:00:10,000", content)
        self.assertIn("00:04:58,000 --> 00:05:00,000", content)
        self.assertNotIn("late line", content)
        self.assertNotIn("01:00:", content)

    def test_local_trim_txt_sidecar_contains_only_trimmed_segment(self):
        job_id = "jobtrimtxt"
        srt = (
            "1\n01:00:05,000 --> 01:00:10,000\nfirst line\n\n"
            "2\n01:04:58,000 --> 01:05:05,000\nedge line\n\n"
            "3\n01:05:10,000 --> 01:05:15,000\nlate line\n"
        )

        def fake_run(job, args, options, is_subs_only):
            (self.downloads / f"{job_id}.mp4").write_bytes(b"video")
            (self.downloads / f"{job_id}.en.srt").write_text(srt, encoding="utf-8")
            return 0, [], False

        with mock.patch.object(app, "_trim_media_file", return_value=(True, "")):
            job = self._run_job(
                job_id, "Trim Txt", "video",
                {"start": "01:00:00", "end": "01:05:00", "subtitles": True, "sub_format": "txt"},
                {}, side_effect=fake_run, url="https://www.youtube.com/watch?v=test",
            )
        self.assertEqual(job["status"], "done")
        self.assertEqual(len(job["subtitle_paths"]), 1)
        sub_path = Path(job["subtitle_paths"][0])
        self.assertEqual(sub_path.suffix.lower(), ".txt")
        content = sub_path.read_text(encoding="utf-8")
        self.assertIn("first line", content)
        self.assertIn("edge line", content)
        self.assertNotIn("late line", content)
        self.assertNotIn("-->", content)

    def test_non_youtube_trim_shifts_and_clips_sidecar_subtitles(self):
        job_id = "jobsiteTrim"
        srt = (
            "1\n01:00:05,000 --> 01:00:10,000\nfirst line\n\n"
            "2\n01:04:58,000 --> 01:05:05,000\nedge line\n\n"
            "3\n01:05:10,000 --> 01:05:15,000\nlate line\n"
        )
        captured = {}

        def fake_run(job, args, options, is_subs_only):
            captured["args"] = list(args)
            (self.downloads / f"{job_id}.mp4").write_bytes(b"video")
            (self.downloads / f"{job_id}.en.srt").write_text(srt, encoding="utf-8")
            return 0, [], False

        with mock.patch.object(app, "_trim_media_file") as trim_mock:
            job = self._run_job(
                job_id, "Site Trim", "video",
                {"start": "01:00:00", "end": "01:05:00", "subtitles": True, "sub_format": "srt"},
                {}, side_effect=fake_run, url="https://example.com/watch/123",
            )
        trim_mock.assert_not_called()
        self.assertIn("--download-sections", captured.get("args", []))
        self.assertEqual(job["status"], "done")
        self.assertEqual(len(job["subtitle_paths"]), 1)
        content = Path(job["subtitle_paths"][0]).read_text(encoding="utf-8")
        self.assertIn("00:00:05,000 --> 00:00:10,000", content)
        self.assertIn("00:04:58,000 --> 00:05:00,000", content)
        self.assertNotIn("late line", content)
        self.assertNotIn("01:00:", content)

    def test_non_youtube_trim_txt_sidecar_contains_only_trimmed_segment(self):
        job_id = "jobsiteTrimTxt"
        srt = (
            "1\n01:00:05,000 --> 01:00:10,000\nfirst line\n\n"
            "2\n01:04:58,000 --> 01:05:05,000\nedge line\n\n"
            "3\n01:05:10,000 --> 01:05:15,000\nlate line\n"
        )

        def fake_run(job, args, options, is_subs_only):
            (self.downloads / f"{job_id}.mp4").write_bytes(b"video")
            (self.downloads / f"{job_id}.en.srt").write_text(srt, encoding="utf-8")
            return 0, [], False

        with mock.patch.object(app, "_trim_media_file") as trim_mock:
            job = self._run_job(
                job_id, "Site Trim Txt", "video",
                {"start": "01:00:00", "end": "01:05:00", "subtitles": True, "sub_format": "txt"},
                {}, side_effect=fake_run, url="https://example.com/watch/456",
            )
        trim_mock.assert_not_called()
        self.assertEqual(job["status"], "done")
        self.assertEqual(len(job["subtitle_paths"]), 1)
        sub_path = Path(job["subtitle_paths"][0])
        self.assertEqual(sub_path.suffix.lower(), ".txt")
        content = sub_path.read_text(encoding="utf-8")
        self.assertIn("first line", content)
        self.assertIn("edge line", content)
        self.assertNotIn("late line", content)
        self.assertNotIn("-->", content)

    def test_post_download_accepts_valid_filename_and_rejects_invalid(self):
        client = app.app.test_client()
        before = set(app.jobs)
        with mock.patch.object(app.download_executor, "submit") as submit:
            resp = client.post("/api/download", json={
                "url": "https://example.com/video",
                "format": "video",
                "title": "Original Title",
                "filename": "My Custom Name",
            })
            self.assertEqual(resp.status_code, 200)
            job_id = resp.get_json()["job_id"]
            with app._jobs_lock:
                job = dict(app.jobs[job_id])
            self.assertEqual(job["custom_filename"], "My Custom Name")
            self.assertEqual(job["title"], "Original Title")
            self.assertTrue(submit.called)
            with app._jobs_lock:
                app.jobs.pop(job_id, None)
            self.assertEqual(set(app.jobs), before)

            for bad_name in ("///...", r'\\/:*?"<>|', "..."):
                with self.subTest(filename=bad_name):
                    resp = client.post("/api/download", json={
                        "url": "https://example.com/video",
                        "format": "video",
                        "filename": bad_name,
                    })
                    self.assertEqual(resp.status_code, 400)
                    self.assertEqual(resp.get_json()["error"], "Invalid file name")
            self.assertEqual(set(app.jobs), before)

    def test_custom_filename_video_with_subtitles_and_duplicate_extension(self):
        job_id = "jobcustomvideo"
        srt = "1\n00:00:00,000 --> 00:00:01,000\nline\n"
        job = self._run_job(
            job_id, "Original Video Title", "video",
            {"subtitles": True, "sub_format": "srt"},
            {
                f"{job_id}.mp4": b"video-data",
                f"{job_id}.en.srt": srt.encode("utf-8"),
            },
            custom_filename="clip.mp4",
        )
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["title"], "Original Video Title")
        self.assertEqual(job["filename"], "clip.mp4")
        self.assertTrue(job["saved"])
        folder = self.save_dir / "clip"
        self.assertEqual(Path(job["folder"]), folder)
        self.assertEqual(Path(job["file"]), folder / "clip.mp4")
        self.assertFalse((folder / "clip.mp4.mp4").exists())
        self.assertEqual((folder / "clip.mp4").read_bytes(), b"video-data")
        self.assertEqual(len(job["subtitle_paths"]), 1)
        self.assertEqual(Path(job["subtitle_paths"][0]), folder / "clip.en.srt")
        with open(app.HISTORY_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        entry = [item for item in saved if item["id"] == job_id][0]
        self.assertEqual(entry["title"], "Original Video Title")

    def test_custom_filename_audio_does_not_duplicate_extension_or_change_title(self):
        job_id = "jobcustomaudio"
        job = self._run_job(
            job_id, "Song Title", "audio", {},
            {f"{job_id}.mp3": b"audio-data"},
            custom_filename="track.mp3",
        )
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["title"], "Song Title")
        self.assertEqual(job["filename"], "track.mp3")
        self.assertEqual(Path(job["file"]), self.save_dir / "track.mp3")
        self.assertFalse((self.save_dir / "track.mp3.mp3").exists())

    def test_custom_filename_respects_windows_path_limit(self):
        job_id = "jobcustomlong"
        long_name = "Очень длинное пользовательское имя файла " * 8
        job = self._run_job(
            job_id, "Short Title", "video",
            {"subtitles": True, "sub_format": "srt"},
            {
                f"{job_id}.mp4": b"video",
                f"{job_id}.en.srt": b"sub",
            },
            custom_filename=long_name,
        )
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["title"], "Short Title")
        self.assertTrue(Path(job["file"]).is_file())
        self.assertTrue(all(Path(p).is_file() for p in job["subtitle_paths"]))
        self.assertNotEqual(Path(job["file"]).stem, long_name.strip())
        if os.name == "nt":
            self.assertLessEqual(len(os.path.abspath(job["file"])), 260)
            for path in job["subtitle_paths"]:
                self.assertLessEqual(len(os.path.abspath(path)), 260)

    def test_custom_filename_subs_mode_file_and_folder(self):
        job_id = "jobcustomsubs"
        job = self._run_job(
            job_id, "Original Subs Title", "subs",
            {"sub_format": "srt"},
            {
                f"{job_id}.en.srt": b"en",
                f"{job_id}.ru.srt": b"ru",
            },
            custom_filename="My Custom Name",
        )
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["title"], "Original Subs Title")
        folder = self.save_dir / "My Custom Name"
        self.assertEqual(Path(job["folder"]), folder)
        self.assertEqual(Path(job["file"]).parent, folder)
        self.assertEqual(Path(job["file"]).name, "My Custom Name.en.srt")
        names = sorted(Path(p).name for p in job["subtitle_paths"])
        self.assertEqual(names, ["My Custom Name.ru.srt"])
        self.assertTrue((folder / "My Custom Name.en.srt").is_file())
        self.assertTrue((folder / "My Custom Name.ru.srt").is_file())

        single_id = "jobcustomsubssolo"
        single = self._run_job(
            single_id, "Original Subs Solo", "subs",
            {"sub_format": "srt"},
            {f"{single_id}.ru.srt": b"ru"},
            custom_filename="Solo Subs.srt",
        )
        self.assertEqual(single["status"], "done")
        self.assertEqual(single["folder"], "")
        self.assertEqual(Path(single["file"]), self.save_dir / "Solo Subs.ru.srt")

    def test_cancel_during_audio_trim_leaves_no_temp_files(self):
        job_id = "jobcanceltrim"

        def fake_run(job, args, options, is_subs_only):
            (self.downloads / f"{job_id}.webm").write_bytes(b"raw")
            return 0, [], False

        def fake_trim(job, source, destination, start, end):
            Path(destination).write_bytes(b"partial")
            job["cancelled"] = True
            return False, "cancelled"

        with mock.patch.object(app, "_run_trim_to", side_effect=fake_trim):
            job = self._run_job(
                job_id, "Cancelled Trim", "audio",
                {"start": "00:10", "end": "00:20"},
                {}, side_effect=fake_run, url="https://www.youtube.com/watch?v=test",
            )
        self.assertEqual(job["status"], "error")
        self.assertEqual(job["error"], "Download cancelled")
        leftovers = list(self.downloads.glob(f"{job_id}.*"))
        self.assertEqual(leftovers, [])


class ParallelBudgetTests(unittest.TestCase):
    def _make_jobs(self, count):
        ids = [f"budget{i}" for i in range(count)]
        with app._jobs_lock:
            for job_id in ids:
                app.jobs[job_id] = {
                    "id": job_id,
                    "status": "queued",
                    "is_subs_only": False,
                    "allocated_connections": 0,
                }
        return ids

    def test_allocate_budget_expected_distribution(self):
        cases = (
            (1, 6, [6]),
            (2, 6, [3, 3]),
            (3, 6, [2, 2, 2]),
            (4, 6, [2, 2, 1, 1]),
            (4, 5, [2, 1, 1, 1]),
        )
        for count, budget, expected in cases:
            with self.subTest(count=count, budget=budget):
                with mock.patch.object(app, "MAX_WORKERS", 4), \
                     mock.patch.dict(app.jobs, {}, clear=True):
                    ids = self._make_jobs(count)
                    got = []
                    for job_id in ids:
                        app.jobs[job_id]["status"] = "downloading"
                        with app._jobs_lock:
                            got.append(app._allocate_parallel_connections(job_id, budget))
                    self.assertEqual(got, expected)
                    self.assertEqual(
                        [app.jobs[job_id]["allocated_connections"] for job_id in ids],
                        expected,
                    )

    def test_allocate_budget_reuses_released_slot(self):
        with mock.patch.object(app, "MAX_WORKERS", 4), \
             mock.patch.dict(app.jobs, {}, clear=True):
            ids = self._make_jobs(5)
            for job_id in ids[:4]:
                app.jobs[job_id]["status"] = "downloading"
                with app._jobs_lock:
                    app._allocate_parallel_connections(job_id, 6)
            self.assertEqual(
                [app.jobs[job_id]["allocated_connections"] for job_id in ids[:4]],
                [2, 2, 1, 1],
            )
            app.jobs[ids[0]]["status"] = "done"
            app.jobs[ids[0]]["allocated_connections"] = 0
            app.jobs[ids[4]]["status"] = "downloading"
            with app._jobs_lock:
                allocated = app._allocate_parallel_connections(ids[4], 6)
            self.assertEqual(allocated, 2)
            self.assertEqual(app.jobs[ids[4]]["allocated_connections"], 2)
            self.assertEqual(
                sum(j["allocated_connections"] for j in app.jobs.values() if j["status"] == "downloading"),
                6,
            )

    def test_subs_only_does_not_consume_media_budget(self):
        job = {
            "id": "subs", "status": "downloading", "is_subs_only": True,
            "allocated_connections": 3,
        }
        with mock.patch.dict(app.jobs, {}, clear=True):
            app.jobs["subs"] = job
            with app._jobs_lock:
                allocated = app._allocate_parallel_connections("subs", 6)
        self.assertEqual(allocated, 1)
        self.assertEqual(job["allocated_connections"], 0)

    def test_run_download_cmd_uses_allocated_connections(self):
        captured = {}

        class FakeProc:
            pid = 123
            returncode = 0

            def __init__(self):
                self.stdout = []

            def poll(self):
                return 0

            def wait(self):
                return 0

        def fake_popen(cmdline, **kwargs):
            captured["env"] = kwargs.get("env") or {}
            return FakeProc()

        job = {
            "id": "allocjob",
            "status": "downloading",
            "allocated_connections": 2,
            "parallel_connections": 6,
            "cancelled": False,
            "process": None,
        }
        with mock.patch.object(app.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(app, "_cookie_args", return_value=[]), \
             mock.patch.object(app, "_ytdlp_base", return_value=["yt-dlp"]):
            app._run_download_cmd(job, ["--version"], {}, False)
        self.assertEqual(captured["env"].get("CLIPDOCK_YOUTUBE_CONNECTIONS"), "2")

    def test_fail_job_resets_allocated_connections(self):
        with tempfile.TemporaryDirectory(dir=_TEST_ROOT) as tmp:
            job = {
                "id": "failed", "status": "downloading",
                "allocated_connections": 4, "updated": 0,
            }
            with mock.patch.object(app, "DOWNLOAD_DIR", tmp):
                app._fail_job("failed", job, "boom")
            self.assertEqual(job["status"], "error")
            self.assertEqual(job["allocated_connections"], 0)


if __name__ == "__main__":
    unittest.main()
