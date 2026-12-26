import hashlib
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PLUGIN_PACKAGE_ROOT = os.path.join(_REPO_ROOT, "plugins", "clipdock")
for _p in (_REPO_ROOT, _PLUGIN_PACKAGE_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from yt_dlp import YoutubeDL
from yt_dlp.downloader.http import HttpFD
from yt_dlp_plugins.downloader.clipdock_range import ClipdockRangeFD, _env_connections


class RangeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, payload, ignore_range=False, probe_only_status=None, fail_once_starts=None,
                 truncate_once_starts=None, delay=0.0):
        super().__init__(("127.0.0.1", 0), RangeHandler)
        self.payload = payload
        self.ignore_range = ignore_range
        self.probe_only_status = probe_only_status
        self.fail_once_starts = set(fail_once_starts or [])
        self.truncate_once_starts = set(truncate_once_starts or [])
        self.delay = delay
        self.lock = threading.Lock()
        self.requests = []
        self.start_counts = {}
        self.active = 0
        self.max_active = 0


class RangeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send_empty(self, status):
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def _headers(self, status, length, content_range=None):
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if content_range:
            self.send_header("Content-Range", content_range)
        self.send_header("Connection", "close")
        self.end_headers()

    def do_GET(self):
        server = self.server
        payload = server.payload
        total = len(payload)
        range_header = self.headers.get("Range")
        with server.lock:
            server.requests.append(range_header)
        if range_header:
            spec = range_header.lower().replace("bytes=", "").split(",")[0].strip()
            start_s, _, end_s = spec.partition("-")
            try:
                start = int(start_s) if start_s else 0
                end = int(end_s) if end_s else total - 1
            except ValueError:
                self._send_empty(416)
                return
            end = min(end, total - 1)
            if start > end or start >= total:
                self._send_empty(416)
                return
            with server.lock:
                count = server.start_counts.get(start, 0) + 1
                server.start_counts[start] = count
            if server.probe_only_status and range_header.replace(" ", "").lower() != "bytes=0-0":
                self._send_empty(server.probe_only_status)
                return
            if start in server.fail_once_starts and count == 1:
                self._send_empty(503)
                return
            with server.lock:
                server.active += 1
                server.max_active = max(server.max_active, server.active)
            try:
                if server.ignore_range:
                    self._headers(200, total)
                    self._stream(payload, 0, total - 1, server)
                else:
                    length = end - start + 1
                    self._headers(206, length, f"bytes {start}-{end}/{total}")
                    if start in server.truncate_once_starts and count == 1:
                        half = max(1, length // 2)
                        self.wfile.write(payload[start:start + half])
                        self.wfile.flush()
                        self.close_connection = True
                    else:
                        self._stream(payload, start, end, server)
            finally:
                with server.lock:
                    server.active -= 1
        else:
            self._headers(200, total)
            self._stream(payload, 0, total - 1, server)

    def do_HEAD(self):
        total = len(self.server.payload)
        self._headers(200, total)

    def _stream(self, payload, start, end, server):
        pos = start
        block = 256 * 1024
        try:
            while pos <= end:
                if server.delay:
                    time.sleep(server.delay)
                chunk = payload[pos:pos + block]
                self.wfile.write(chunk)
                pos += len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


def _start_server(payload, **kwargs):
    server = RangeServer(payload, **kwargs)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _make_payload(size):
    block = hashlib.sha256(b"clipdock-range-payload").digest()
    data = bytearray()
    index = 0
    while len(data) < size:
        data.extend(hashlib.sha256(block + str(index).encode()).digest())
        index += 1
    return bytes(data[:size])


class RangePluginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="clipdock-range-tests-"))
        cls.payload = _make_payload(22 * 1024 * 1024)
        cls.payload_sha = hashlib.sha256(cls.payload).hexdigest()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _make_downloader(self):
        ydl = YoutubeDL({"quiet": True, "no_warnings": True, "noprogress": True})
        fd = ClipdockRangeFD(ydl, ydl.params)
        hooks = []
        fd.add_progress_hook(hooks.append)
        return ydl, fd, hooks

    def _base_env(self, **overrides):
        env = {
            "CLIPDOCK_YOUTUBE_PARALLEL": "all",
            "CLIPDOCK_YOUTUBE_CONNECTIONS": "4",
        }
        env.update(overrides)
        return mock.patch.dict(os.environ, env, clear=False)

    def _info(self, server, filename, filesize=True):
        port = server.server_address[1]
        info = {
            "url": f"http://127.0.0.1:{port}/video.bin",
            "protocol": "https",
            "http_headers": {"User-Agent": "clipdock-test"},
            "ctx_id": "test",
        }
        if filesize:
            info["filesize"] = len(server.payload)
        return info

    def test_four_threads_sha256_progress_and_parallel(self):
        server = _start_server(self.payload, delay=0.001)
        try:
            with self._base_env():
                _ydl, fd, hooks = self._make_downloader()
                out = self.tmp / "four-threads.bin"
                ok = fd.real_download(str(out), self._info(server, out))
            self.assertTrue(ok)
            self.assertTrue(out.is_file())
            self.assertEqual(hashlib.sha256(out.read_bytes()).hexdigest(), self.payload_sha)
            self.assertGreaterEqual(server.max_active, 2)
            self.assertFalse(Path(str(out) + ".part").exists())
            downloading = [h for h in hooks if h.get("status") == "downloading"]
            finished = [h for h in hooks if h.get("status") == "finished"]
            self.assertTrue(downloading, hooks)
            for h in downloading:
                self.assertIn("downloaded_bytes", h)
                self.assertEqual(h.get("total_bytes"), len(self.payload))
                self.assertIn("speed", h)
                self.assertIn("eta", h)
            self.assertTrue(finished)
            self.assertEqual(finished[-1].get("total_bytes"), len(self.payload))
            self.assertEqual(finished[-1].get("downloaded_bytes"), len(self.payload))
        finally:
            server.shutdown()
            server.server_close()

    def test_fallback_for_small_file(self):
        small = _make_payload(1024 * 1024)
        server = _start_server(small)
        try:
            with self._base_env(), \
                 mock.patch.object(HttpFD, "real_download", return_value=True) as fallback:
                _ydl, fd, _hooks = self._make_downloader()
                ok = fd.real_download(str(self.tmp / "small.bin"), self._info(server, "small.bin", filesize=False))
            self.assertTrue(ok)
            fallback.assert_called_once()
        finally:
            server.shutdown()
            server.server_close()

    def test_fallback_when_server_has_no_range_support(self):
        server = _start_server(self.payload, ignore_range=True)
        try:
            with self._base_env(), \
                 mock.patch.object(HttpFD, "real_download", return_value=True) as fallback:
                _ydl, fd, _hooks = self._make_downloader()
                ok = fd.real_download(str(self.tmp / "no-range.bin"), self._info(server, "no-range.bin"))
            self.assertTrue(ok)
            fallback.assert_called_once()
        finally:
            server.shutdown()
            server.server_close()

    def test_retry_single_chunk_failure(self):
        chunk_start = 10 * 1024 * 1024
        server = _start_server(self.payload, fail_once_starts=[chunk_start], delay=0.001)
        try:
            with self._base_env():
                _ydl, fd, _hooks = self._make_downloader()
                out = self.tmp / "retry.bin"
                ok = fd.real_download(str(out), self._info(server, out))
            self.assertTrue(ok)
            self.assertEqual(hashlib.sha256(out.read_bytes()).hexdigest(), self.payload_sha)
            self.assertGreaterEqual(server.start_counts.get(chunk_start, 0), 2)
        finally:
            server.shutdown()
            server.server_close()

    def test_retry_after_partial_chunk_truncation(self):
        chunk_start = 10 * 1024 * 1024
        server = _start_server(self.payload, truncate_once_starts=[chunk_start], delay=0.001)
        try:
            with self._base_env():
                _ydl, fd, _hooks = self._make_downloader()
                out = self.tmp / "truncated-retry.bin"
                ok = fd.real_download(str(out), self._info(server, out))
            self.assertTrue(ok)
            self.assertTrue(out.is_file())
            self.assertEqual(hashlib.sha256(out.read_bytes()).hexdigest(), self.payload_sha)
            self.assertGreaterEqual(server.start_counts.get(chunk_start, 0), 2)
        finally:
            server.shutdown()
            server.server_close()

    def test_fallback_on_403_416_or_429_at_start(self):
        for status in (403, 416, 429):
            with self.subTest(status=status):
                server = _start_server(self.payload, probe_only_status=status)
                try:
                    with self._base_env(), \
                         mock.patch.object(HttpFD, "real_download", return_value=True) as fallback:
                        _ydl, fd, _hooks = self._make_downloader()
                        with mock.patch.object(fd, "report_warning") as warning:
                            ok = fd.real_download(str(self.tmp / f"fallback-{status}.bin"), self._info(server, f"fallback-{status}.bin"))
                    self.assertTrue(ok)
                    fallback.assert_called_once()
                    warning.assert_called()
                finally:
                    server.shutdown()
                    server.server_close()

    def test_connections_are_bounded_to_six(self):
        cases = (("99", 6), ("7", 6), ("6", 6), ("4", 4), ("1", 1), ("0", 1), ("abc", 4))
        for raw, expected in cases:
            with self.subTest(raw=raw):
                with self._base_env(CLIPDOCK_YOUTUBE_CONNECTIONS=raw):
                    self.assertEqual(_env_connections(), expected)

    def test_mode_selection(self):
        youtube = {"extractor_key": "Youtube", "url": "https://example.invalid/v", "protocol": "https"}
        other = {"extractor_key": "Generic", "webpage_url": "https://example.com/v", "protocol": "https"}
        with self._base_env(CLIPDOCK_YOUTUBE_PARALLEL="all"):
            self.assertTrue(ClipdockRangeFD.should_use(youtube))
            self.assertTrue(ClipdockRangeFD.should_use(other))
        with self._base_env(CLIPDOCK_YOUTUBE_PARALLEL="youtube"):
            self.assertTrue(ClipdockRangeFD.should_use(youtube))
            self.assertFalse(ClipdockRangeFD.should_use(other))
        with self._base_env(CLIPDOCK_YOUTUBE_PARALLEL="off"):
            self.assertFalse(ClipdockRangeFD.should_use(youtube))
            self.assertFalse(ClipdockRangeFD.should_use(other))
        with self._base_env(CLIPDOCK_YOUTUBE_PARALLEL="all", CLIPDOCK_YOUTUBE_CONNECTIONS="1"):
            self.assertFalse(ClipdockRangeFD.should_use(youtube))


if __name__ == "__main__":
    unittest.main()
