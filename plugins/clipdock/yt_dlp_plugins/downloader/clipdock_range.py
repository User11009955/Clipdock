"""Parallel HTTP Range downloader for ClipDock (yt-dlp downloader plugin).

Uses yt-dlp's own request stack (self.ydl.urlopen), so cookies, headers,
proxy, TLS settings and --force-ipv4 are inherited automatically.
"""

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait as wait_futures
from urllib.parse import urlsplit

from yt_dlp.downloader.http import HttpFD
from yt_dlp.networking import Request
from yt_dlp.utils import int_or_none, parse_http_range
from yt_dlp.utils.networking import HTTPHeaderDict

__all__ = ['ClipdockRangeFD']

PLUGIN_NAME = 'clipdock_range'
MIN_PARALLEL_SIZE = 20 * 1024 * 1024
DEFAULT_CHUNK_SIZE = 10 * 1024 * 1024
DEFAULT_CONNECTIONS = 4
MAX_CONNECTIONS = 6
CHUNK_RETRIES = 3
READ_BLOCK = 256 * 1024
PROGRESS_INTERVAL = 0.4
RETRYABLE_STATUSES = (403, 429, 500, 502, 503, 504)
STARTUP_FALLBACK_STATUSES = (403, 416, 429)
LIVE_STATUSES = ('is_live', 'is_upcoming', 'post_live')


class _UnexpectedStatusError(RuntimeError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _parallel_mode():
    value = os.environ.get('CLIPDOCK_YOUTUBE_PARALLEL', 'all').strip().lower()
    if value in ('0', 'false', 'no', 'off'):
        return 'off'
    if value == 'youtube':
        return 'youtube'
    return 'all'


def _env_connections():
    raw = os.environ.get('CLIPDOCK_YOUTUBE_CONNECTIONS', str(DEFAULT_CONNECTIONS))
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = DEFAULT_CONNECTIONS
    return max(1, min(MAX_CONNECTIONS, value))


def _is_youtube_info(info_dict):
    extractor = str(info_dict.get('extractor_key') or info_dict.get('extractor') or '').lower()
    if 'youtube' in extractor:
        return True
    for key in ('webpage_url', 'original_url'):
        value = info_dict.get(key)
        if not value:
            continue
        try:
            host = (urlsplit(value).hostname or '').lower()
        except ValueError:
            continue
        if host.startswith('www.'):
            host = host[4:]
        if host == 'youtube.com' or host.endswith('.youtube.com'):
            return True
        if host == 'youtu.be' or host == 'youtube-nocookie.com' or host.endswith('.youtube-nocookie.com'):
            return True
    return False


class ClipdockRangeFD(HttpFD):
    """Download HTTP(S) streams in parallel bounded Range chunks."""

    @classmethod
    def should_use(cls, info_dict, params=None):
        mode = _parallel_mode()
        if mode == 'off':
            return False
        if _env_connections() <= 1:
            return False
        if mode == 'youtube' and not _is_youtube_info(info_dict):
            return False
        if info_dict.get('is_live') or info_dict.get('live_status') in LIVE_STATUSES:
            return False
        if info_dict.get('fragments') or info_dict.get('section_start') or info_dict.get('section_end'):
            return False
        protocol = str(info_dict.get('protocol') or 'https').split('+')[0].lower()
        if protocol not in ('http', 'https'):
            return False
        return True

    def _probe_total(self, url, base_headers, request_extensions):
        headers = HTTPHeaderDict(base_headers)
        headers['Range'] = 'bytes=0-0'
        resp = None
        try:
            resp = self.ydl.urlopen(Request(url, headers=headers, extensions=request_extensions))
            if getattr(resp, 'status', None) != 206:
                return None
            content_range = resp.headers.get('Content-Range')
            start, _end, total = parse_http_range(content_range)
            if start != 0 or not total or total <= 0:
                return None
            return int(total)
        except Exception:
            return None
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass

    def real_download(self, filename, info_dict):
        connections = _env_connections()
        mode = _parallel_mode()
        if (
            not isinstance(filename, str)
            or filename == '-'
            or mode == 'off'
            or (mode == 'youtube' and not _is_youtube_info(info_dict))
            or connections <= 1
        ):
            return super().real_download(filename, info_dict)
        if info_dict.get('is_live') or info_dict.get('live_status') in LIVE_STATUSES:
            return super().real_download(filename, info_dict)
        if info_dict.get('fragments') or info_dict.get('section_start') or info_dict.get('section_end'):
            return super().real_download(filename, info_dict)
        protocol = str(info_dict.get('protocol') or 'https').split('+')[0].lower()
        if protocol not in ('http', 'https') or info_dict.get('request_data') is not None:
            return super().real_download(filename, info_dict)
        known_size = int_or_none(info_dict.get('filesize')) or int_or_none(info_dict.get('filesize_approx'))
        if known_size is not None and known_size < MIN_PARALLEL_SIZE:
            return super().real_download(filename, info_dict)

        url = info_dict.get('url')
        if not url:
            return super().real_download(filename, info_dict)
        base_headers = HTTPHeaderDict(
            {'Accept-Encoding': 'identity'},
            info_dict.get('http_headers') or {},
        )
        request_extensions = {}
        try:
            impersonate_target = self._get_impersonate_target(info_dict)
            if impersonate_target is not None:
                request_extensions['impersonate'] = impersonate_target
        except Exception:
            pass

        total = self._probe_total(url, base_headers, request_extensions)
        if total is None or total < MIN_PARALLEL_SIZE:
            return super().real_download(filename, info_dict)

        chunk_size = int_or_none(self.params.get('http_chunk_size')) or DEFAULT_CHUNK_SIZE
        if chunk_size <= 0:
            chunk_size = DEFAULT_CHUNK_SIZE

        tmpfilename = self.temp_name(filename)
        try:
            stream, tmpfilename = self.sanitize_open(tmpfilename, 'wb')
        except OSError as exc:
            self.report_warning(f'clipdock_range: could not open temp file: {exc}')
            return False
        final_filename = self.undo_temp_name(tmpfilename)
        start_time = time.time()
        ctx_id = info_dict.get('ctx_id')

        chunk_progress = {}
        completed_chunks = 0
        write_lock = threading.Lock()
        error_lock = threading.Lock()
        error_ref = [None]
        stop_event = threading.Event()

        def hook(status, current, speed=None, eta=None, elapsed=None, finished=False):
            now = time.time()
            if finished:
                payload = {
                    'status': 'finished',
                    'downloaded_bytes': total,
                    'total_bytes': total,
                    'filename': final_filename,
                    'elapsed': now - start_time,
                    'ctx_id': ctx_id,
                }
            else:
                payload = {
                    'status': 'downloading',
                    'downloaded_bytes': current,
                    'total_bytes': total,
                    'tmpfilename': tmpfilename,
                    'filename': final_filename,
                    'eta': eta,
                    'speed': speed,
                    'elapsed': elapsed if elapsed is not None else now - start_time,
                    'ctx_id': ctx_id,
                }
            self._hook_progress(payload, info_dict)

        def fetch_chunk(start, end):
            nonlocal completed_chunks
            expected = end - start + 1
            last_error = None
            for attempt in range(CHUNK_RETRIES):
                if stop_event.is_set():
                    return
                with write_lock:
                    chunk_progress[start] = 0
                resp = None
                try:
                    headers = HTTPHeaderDict(base_headers)
                    headers['Range'] = f'bytes={start}-{end}'
                    resp = self.ydl.urlopen(
                        Request(url, headers=headers, extensions=request_extensions)
                    )
                    status = getattr(resp, 'status', None)
                    if status != 206:
                        raise _UnexpectedStatusError(
                            status, f'HTTP {status} instead of 206 for range {start}-{end}'
                        )
                    cr_start, cr_end, _cr_total = parse_http_range(resp.headers.get('Content-Range'))
                    if cr_start != start or (cr_end is not None and cr_end != end):
                        raise RuntimeError(f'unexpected Content-Range for range {start}-{end}')
                    received = 0
                    while received < expected and not stop_event.is_set():
                        data = resp.read(min(READ_BLOCK, expected - received))
                        if not data:
                            break
                        with write_lock:
                            stream.seek(start + received)
                            stream.write(data)
                            received += len(data)
                            chunk_progress[start] = received
                    try:
                        resp.close()
                    except Exception:
                        pass
                    resp = None
                    if stop_event.is_set():
                        return
                    if received != expected:
                        raise IOError(f'short read: {received}/{expected} bytes for range {start}-{end}')
                    with write_lock:
                        chunk_progress[start] = expected
                        completed_chunks += 1
                    return
                except Exception as exc:
                    last_error = exc
                    if resp is not None:
                        try:
                            resp.close()
                        except Exception:
                            pass
                    status = getattr(exc, 'status', None)
                    retryable = status is None or status in RETRYABLE_STATUSES or status >= 500
                    if attempt < CHUNK_RETRIES - 1 and retryable:
                        if stop_event.wait(0.5 * (attempt + 1)):
                            return
                        continue
                    break
            if last_error is not None and not stop_event.is_set():
                with error_lock:
                    if error_ref[0] is None:
                        error_ref[0] = last_error
                stop_event.set()

        success = False
        try:
            with ThreadPoolExecutor(max_workers=connections, thread_name_prefix='clipdock-range') as executor:
                futures = [
                    executor.submit(fetch_chunk, start, min(start + chunk_size - 1, total - 1))
                    for start in range(0, total, chunk_size)
                ]
                last_hook = 0.0
                while True:
                    _done, pending = wait_futures(futures, timeout=0.25)
                    now = time.time()
                    if stop_event.is_set():
                        for future in pending:
                            future.cancel()
                    with write_lock:
                        current = sum(chunk_progress.values())
                    if now - last_hook >= PROGRESS_INTERVAL or not pending:
                        speed = self.calc_speed(start_time, now, current) if current > 0 else None
                        eta = self.calc_eta(start_time, now, total, current) if current > 0 else None
                        hook('downloading', current, speed=speed, eta=eta, elapsed=now - start_time)
                        last_hook = now
                    if not pending:
                        break
                stream.flush()
            with write_lock:
                current = sum(chunk_progress.values())
                done_chunks = completed_chunks
            total_chunks = (total + chunk_size - 1) // chunk_size
            success = (
                error_ref[0] is None
                and not stop_event.is_set()
                and done_chunks == total_chunks
                and current == total
            )
        except Exception as exc:
            with error_lock:
                if error_ref[0] is None:
                    error_ref[0] = exc
            success = False
        finally:
            try:
                stream.close()
            except Exception:
                pass

        if not success:
            self.try_remove(tmpfilename)
            detail = error_ref[0]
            detail_status = getattr(detail, 'status', None)
            # Если сервер ответил 403/416/429 на старте (до первого завершённого чанка),
            # откатываемся на штатный HttpFD: он умеет cookies/ретраи/другой сценарий запросов.
            if detail_status in STARTUP_FALLBACK_STATUSES and completed_chunks == 0:
                self.report_warning(
                    f'clipdock_range: got HTTP {detail_status} at start; falling back to standard downloader'
                )
                return super().real_download(filename, info_dict)
            if detail is not None:
                if detail_status is not None:
                    self.report_warning(f'clipdock_range: chunk failed with HTTP {detail_status}; download aborted')
                else:
                    self.report_warning(f'clipdock_range: chunk failed ({detail}); download aborted')
            return False

        self.try_rename(tmpfilename, final_filename)
        if self.params.get('updatetime'):
            # Best effort mtime update; probe response is closed already, so leave current mtime if unavailable.
            pass
        hook('finished', total, finished=True)
        return True
