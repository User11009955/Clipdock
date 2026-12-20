import os
import sys
import time
import shutil
import uuid
import glob
import json
import re
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, request, jsonify, send_file, render_template

app = Flask(__name__)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

jobs = {}
_jobs_lock = threading.Lock()
_info_cache = {}
_info_cache_lock = threading.Lock()

# Путь к файлу cookies в формате Netscape (экспорт из браузера)
COOKIES_FILE = os.environ.get("CLIPDOCK_COOKIES_FILE") or os.path.join(BASE_DIR, "cookies.txt")

# JS-рантайм для решения YouTube-челленджей (yt-dlp-ejs)
DENO_PATH = os.path.join(BASE_DIR, "bin", "deno.exe")

# Куда сразу перемещать готовые файлы (пусто — скачивание через браузер, как раньше)
SAVE_DIR = os.environ.get("CLIPDOCK_SAVE_DIR", "").strip()
PROXY = os.environ.get("CLIPDOCK_PROXY", "").strip()
# Когда использовать cookies: "fallback" (сначала без них, с ними только при bot-wall),
# "off" (никогда), "always" (сначала с ними, без них — только если cookies не читаются)
COOKIE_MODE = os.environ.get("CLIPDOCK_COOKIE_MODE", "fallback").strip().lower()
# Необязательный список player_client для yt-dlp, например "visionos,ios_producer"
YOUTUBE_CLIENTS = os.environ.get("CLIPDOCK_YOUTUBE_CLIENTS", "").strip()
INFO_CACHE_TTL = int(os.environ.get("CLIPDOCK_INFO_CACHE_TTL", "300"))
HISTORY_FILE = os.path.join(BASE_DIR, "history.json")
HISTORY_LIMIT = 100

# Настройки скорости загрузки (можно переопределить переменными окружения)
CONCURRENT_FRAGMENTS = os.environ.get("CLIPDOCK_CONCURRENT_FRAGMENTS", "8")
HTTP_CHUNK_SIZE = os.environ.get("CLIPDOCK_HTTP_CHUNK_SIZE", "10M")
DOWNLOAD_TIMEOUT = int(os.environ.get("CLIPDOCK_DOWNLOAD_TIMEOUT", str(24 * 3600)))
DOWNLOAD_RETRIES = int(os.environ.get("CLIPDOCK_DOWNLOAD_RETRIES", "2"))
MAX_WORKERS = int(os.environ.get("CLIPDOCK_MAX_WORKERS", "2"))
CLEANUP_MAX_AGE = int(os.environ.get("CLIPDOCK_CLEANUP_MAX_AGE", str(3600)))
CLEANUP_INTERVAL = int(os.environ.get("CLIPDOCK_CLEANUP_INTERVAL", "600"))

# Очередь скачиваний: не больше MAX_WORKERS процессов yt-dlp одновременно
download_executor = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="clipdock-dl")

# Профили браузеров Chromium для чтения cookies
_BROWSER_COOKIE_PATHS = {
    "brave": os.path.join(os.environ.get("LOCALAPPDATA", ""), "BraveSoftware", "Brave-Browser", "User Data", "Default", "Network", "Cookies"),
    "edge": os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "Edge", "User Data", "Default", "Network", "Cookies"),
    "chrome": os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Chrome", "User Data", "Default", "Network", "Cookies"),
    "chromium": os.path.join(os.environ.get("LOCALAPPDATA", ""), "Chromium", "User Data", "Default", "Network", "Cookies"),
}

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SUBTITLE_EXTS = (".srt", ".vtt", ".ass", ".ssa", ".lrc")


def _load_history():
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, list):
                return data
    except (OSError, ValueError):
        pass
    return []


HISTORY = _load_history()
_history_lock = threading.Lock()


def _save_history_locked():
    try:
        tmp = HISTORY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(HISTORY[-HISTORY_LIMIT:], f, ensure_ascii=False, indent=1)
        os.replace(tmp, HISTORY_FILE)
    except OSError:
        pass


def _record_history(job_id, job):
    entry = {
        "id": job_id,
        "url": job.get("url", ""),
        "title": job.get("title", ""),
        "filename": job.get("filename", ""),
        "path": job.get("file", ""),
        "saved": bool(job.get("saved")),
        "subtitles": job.get("subtitles", []),
        "finished_at": time.time(),
    }
    with _history_lock:
        HISTORY[:] = [e for e in HISTORY if e.get("id") != job_id]
        HISTORY.append(entry)
        del HISTORY[:-HISTORY_LIMIT]
        _save_history_locked()


def _find_history(entry_id):
    with _history_lock:
        for entry in HISTORY:
            if entry.get("id") == entry_id:
                return dict(entry)
    return None


def _cache_get(url):
    now = time.time()
    with _info_cache_lock:
        item = _info_cache.get(url)
        if item and now - item[0] <= INFO_CACHE_TTL:
            return item[1]
        if item:
            _info_cache.pop(url, None)
    return None


def _cache_set(url, data):
    now = time.time()
    with _info_cache_lock:
        if len(_info_cache) >= 200:
            expired = [k for k, v in _info_cache.items() if now - v[0] > INFO_CACHE_TTL]
            for k in expired:
                _info_cache.pop(k, None)
            if len(_info_cache) >= 200:
                oldest = min(_info_cache, key=lambda k: _info_cache[k][0])
                _info_cache.pop(oldest, None)
        _info_cache[url] = (now, data)


def _is_file_readable(path):
    try:
        with open(path, "rb"):
            return True
    except OSError:
        return False


def _firefox_cookie_path():
    """Путь к cookies.sqlite первого профиля Firefox."""
    profiles_dir = os.path.join(os.environ.get("APPDATA", ""), "Mozilla", "Firefox", "Profiles")
    if not os.path.isdir(profiles_dir):
        return None
    try:
        for profile in os.listdir(profiles_dir):
            path = os.path.join(profiles_dir, profile, "cookies.sqlite")
            if os.path.isfile(path):
                return path
    except OSError:
        return None
    return None


def _browser_cookies_available(name):
    if name == "firefox":
        path = _firefox_cookie_path()
        return bool(path and _is_file_readable(path))
    path = _BROWSER_COOKIE_PATHS.get(name)
    return bool(path and os.path.isfile(path) and _is_file_readable(path))


def _cookie_args():
    """Аргументы yt-dlp для передачи cookies."""
    if os.path.isfile(COOKIES_FILE):
        return ["--cookies", COOKIES_FILE]

    configured = os.environ.get("CLIPDOCK_COOKIES_BROWSER", "").strip().lower()
    browsers = [configured] if configured else ["brave", "edge", "chrome", "chromium", "firefox"]
    for name in browsers:
        # Файл cookies заблокирован, пока браузер запущен, — тогда пропускаем
        if _browser_cookies_available(name):
            return ["--cookies-from-browser", name]
    return []


def _ytdlp_base():
    base = [sys.executable, "-u", "-m", "yt_dlp"]
    if os.path.isfile(DENO_PATH):
        base += ["--js-runtimes", f"deno:{DENO_PATH}"]
    if PROXY:
        base += ["--proxy", PROXY]
    if YOUTUBE_CLIENTS:
        base += ["--extractor-args", f"youtube:player_client={YOUTUBE_CLIENTS}"]
    return base


_COOKIE_ERROR_MARKERS = (
    "could not copy chrome cookie database",
    "failed to decrypt",
    "failed to extract cookies",
    "could not find local state",
    "permission denied",
    "cookie database",
)

# Ошибки, после которых имеет смысл повторить запрос с cookies
_NEEDS_COOKIES_MARKERS = (
    "sign in to confirm",
    "not a bot",
    "login_required",
    "protect our community",
    "requested format is not available",
    "no video formats found",
    "unable to extract",
    "only images are available",
)


def _is_cookie_read_error(err):
    return any(marker in err for marker in _COOKIE_ERROR_MARKERS)


def _needs_cookies(err):
    return any(marker in err for marker in _NEEDS_COOKIES_MARKERS)


def _cookie_plan():
    """Список попыток (use_cookies, cookie_args) согласно CLIPDOCK_COOKIE_MODE."""
    cookies = _cookie_args()
    if not cookies or COOKIE_MODE in ("off", "never", "no", "none"):
        return [(False, [])]
    if COOKIE_MODE in ("always", "only", "on"):
        return [(True, cookies), (False, [])]
    return [(False, []), (True, cookies)]


def _run_ytdlp(args, timeout):
    """Запуск yt-dlp из venv без cookies, с ними — только если YouTube потребовал вход."""
    base = _ytdlp_base()
    plan = _cookie_plan()
    last = None
    for idx, (use_cookies, cookies) in enumerate(plan):
        result = subprocess.run(base + cookies + args, capture_output=True, text=True, timeout=timeout)
        last = result
        if result.returncode == 0 or idx == len(plan) - 1:
            break
        err = (result.stderr or "").lower()
        next_uses_cookies = plan[idx + 1][0]
        if next_uses_cookies:
            if not _needs_cookies(err):
                break
        elif use_cookies and not _is_cookie_read_error(err):
            break
    return last


def parse_ytdlp_json(stdout):
    """Parse yt-dlp JSON output.

    With ``-j`` yt-dlp prints one JSON object per line. Some extractors
    emit multiple videos even with ``--no-playlist``, so stdout contains
    several objects and a plain ``json.loads`` raises "Extra data".
    Return the first valid object.
    """
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        return json.loads(line)
    raise ValueError("yt-dlp returned no data")


def _cleanup_job_files(job_id):
    """Удалить недокачанные/временные файлы задачи из downloads/."""
    for path in glob.glob(os.path.join(DOWNLOAD_DIR, f"{job_id}.*")):
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass


def _terminate_process(proc):
    """Завершить процесс yt-dlp вместе с дочерними (ffmpeg и т.п.)."""
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            proc.terminate()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


_POSTPROCESS_PREFIXES = (
    "[Merger]",
    "[ExtractAudio]",
    "[SponsorBlock]",
    "[EmbedThumbnail]",
    "[EmbedSubtitle]",
    "[Metadata]",
    "[ModifyChapters]",
    "[SubtitlesConvertor]",
    "[VideoRemuxer]",
    "[FixupM3u8]",
)


def _handle_progress_line(job, line):
    line = _ANSI_RE.sub("", line).strip()
    if any(line.startswith(prefix) for prefix in _POSTPROCESS_PREFIXES):
        job["progress"] = {"percent": None, "speed": "", "eta": "", "stage": "Processing..."}
        job["updated"] = time.time()
        return
    if line.startswith("download:"):
        line = line[len("download:"):].strip()
    parts = line.split("|")
    if len(parts) < 3:
        return
    pct_raw = parts[0].strip()
    if not pct_raw.endswith("%") and pct_raw.upper() not in ("NA", "N/A"):
        return
    try:
        percent = float(pct_raw.rstrip("%").strip())
    except ValueError:
        percent = None
    job["progress"] = {"percent": percent, "speed": parts[1].strip(), "eta": parts[2].strip()}
    job["updated"] = time.time()


def _is_transient_download_error(output):
    err = "\n".join(output).lower()
    markers = (
        "unable to download video data",
        "http error 403",
        "http error 429",
        "http error 500",
        "http error 502",
        "http error 503",
        "http error 504",
        "connection reset",
        "connection aborted",
        "remote end closed",
        "incompleteread",
        "timed out",
    )
    return any(marker in err for marker in markers)


def _run_download_cmd(job, args):
    """Запустить yt-dlp с чтением прогресса; вернуть (returncode, output, timed_out)."""
    timed_out = threading.Event()

    def run_once(cmdline):
        proc = subprocess.Popen(
            cmdline,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        with _jobs_lock:
            job["process"] = proc
        if job.get("cancelled"):
            _terminate_process(proc)

        def on_timeout():
            timed_out.set()
            _terminate_process(proc)

        timer = threading.Timer(DOWNLOAD_TIMEOUT, on_timeout)
        timer.daemon = True
        timer.start()
        lines = []
        try:
            for raw in proc.stdout:
                line = raw.rstrip("\r\n")
                lines.append(line)
                if len(lines) > 200:
                    lines = lines[-200:]
                _handle_progress_line(job, line)
            proc.wait()
        finally:
            timer.cancel()
            if proc.poll() is None:
                _terminate_process(proc)
            with _jobs_lock:
                job["process"] = None
        return proc.returncode, lines

    def cookie_attempts():
        plan = _cookie_plan()
        code, output = 1, []
        for idx, (use_cookies, cookies) in enumerate(plan):
            code, output = run_once(_ytdlp_base() + cookies + args)
            if code == 0 or job.get("cancelled") or timed_out.is_set() or idx == len(plan) - 1:
                break
            err = "\n".join(output).lower()
            next_uses_cookies = plan[idx + 1][0]
            if next_uses_cookies:
                if not _needs_cookies(err):
                    break
            elif use_cookies and not _is_cookie_read_error(err):
                break
        return code, output

    code, output = 1, []
    for attempt in range(DOWNLOAD_RETRIES + 1):
        code, output = cookie_attempts()
        if code == 0 or job.get("cancelled") or timed_out.is_set():
            break
        if attempt < DOWNLOAD_RETRIES and _is_transient_download_error(output):
            # Свежий запуск yt-dlp получает новые подписанные ссылки — помогает при случайных 403/429/5xx
            if job.get("id"):
                _cleanup_job_files(job["id"])
            for _ in range(15):
                if job.get("cancelled") or timed_out.is_set():
                    break
                time.sleep(0.1)
            if job.get("cancelled") or timed_out.is_set():
                break
            continue
        break
    return code, output, timed_out.is_set()


def _unique_destination(directory, filename):
    base, ext = os.path.splitext(filename)
    candidate = os.path.join(directory, filename)
    n = 1
    while os.path.exists(candidate):
        candidate = os.path.join(directory, f"{base} ({n}){ext}")
        n += 1
    return candidate


def _build_section(start, end):
    start = (start or "").strip()
    end = (end or "").strip()
    if not start and not end:
        return None
    return f"*{start or '0'}-{end or 'inf'}"


def _subtitle_to_txt(path):
    """Преобразовать SRT/VTT в чистый текст без таймкодов, тегов и дублей строк."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read()
    except OSError:
        return None
    lines = []
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.isdigit() or "-->" in s:
            continue
        if s.upper().startswith(("WEBVTT", "NOTE ")):
            continue
        if s.startswith(("Kind:", "Language:")):
            continue
        s = re.sub(r"<[^>]+>", "", s)
        s = re.sub(r"\{\\[^}]*\}", "", s)
        s = s.replace("&nbsp;", " ").strip()
        if not s:
            continue
        if lines and lines[-1].casefold() == s.casefold():
            continue
        lines.append(s)
    txt_path = os.path.splitext(path)[0] + ".txt"
    try:
        with open(txt_path, "w", encoding="utf-8") as f:
            if lines:
                f.write("\n".join(lines) + "\n")
    except OSError:
        return None
    try:
        if os.path.abspath(txt_path) != os.path.abspath(path):
            os.remove(path)
    except OSError:
        pass
    return txt_path


def run_download(job_id, url, format_choice, format_id, options=None):
    options = options or {}
    job = jobs.get(job_id)
    if not job:
        return
    with _jobs_lock:
        if job.get("cancelled"):
            job["status"] = "error"
            job["error"] = "Download cancelled"
            job["updated"] = time.time()
            return
        job["status"] = "downloading"
        job["updated"] = time.time()

    out_template = os.path.join(DOWNLOAD_DIR, f"{job_id}.%(ext)s")
    is_subs_only = format_choice == "subs"

    sub_format = (options.get("sub_format") or "srt").strip().lower()
    if sub_format not in ("srt", "vtt", "ass", "txt", "embed"):
        sub_format = "srt"
    sub_lang = (options.get("subtitle_lang") or "").strip()
    sub_kind = (options.get("subtitle_kind") or "").strip().lower()
    sidecar_subtitles = False

    if is_subs_only:
        cmd = [
            "--no-playlist",
            "--skip-download",
            "--retries", "10",
            "--socket-timeout", "30",
            "--newline",
        ]
        fmt = sub_format if sub_format in ("srt", "vtt", "ass") else "srt"
        if sub_lang and sub_kind == "manual":
            cmd += ["--write-subs", "--sub-langs", sub_lang]
        elif sub_lang and sub_kind == "auto":
            cmd += ["--write-auto-subs", "--sub-langs", sub_lang]
        else:
            cmd += [
                "--ignore-errors", "--sleep-subtitles", "1",
                "--write-subs", "--write-auto-subs",
                "--sub-langs", "ru,ru-RU,ru-orig,ru-en,en,en-US,en-GB,en-orig,en-ru",
            ]
        # Для TXT сначала получаем srt, а затем вырезаем текст на постобработке
        cmd += ["--sub-format", f"{fmt}/srt/vtt/best", "--convert-subs", fmt]
    else:
        cmd = [
            "--no-playlist",
            "--concurrent-fragments", CONCURRENT_FRAGMENTS,
            "--http-chunk-size", HTTP_CHUNK_SIZE,
            "--retries", "10",
            "--fragment-retries", "10",
            "--socket-timeout", "30",
            "--newline",
            "--progress-template", "download:%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
        ]

        section = _build_section(options.get("start"), options.get("end"))
        if section:
            cmd += ["--download-sections", section]

        is_youtube = "youtube.com" in url or "youtu.be" in url
        if options.get("sponsorblock") and is_youtube:
            cmd += ["--sponsorblock-remove", "sponsor,selfpromo"]

        if options.get("subtitles"):
            # Ошибка одного языка субтитров (например 429 на авто-перевод) не должна валить всё скачивание
            cmd += ["--ignore-errors", "--sleep-subtitles", "1"]
            if sub_lang and sub_kind == "manual":
                cmd += ["--write-subs", "--sub-langs", sub_lang]
            elif sub_lang and sub_kind == "auto":
                cmd += ["--write-auto-subs", "--sub-langs", sub_lang]
            else:
                # Точные коды языков: шаблоны вроде ru.*,en.* матчат сотни авто-переводов и ловят 429
                cmd += [
                    "--write-subs", "--write-auto-subs",
                    "--sub-langs", "ru,ru-RU,ru-orig,ru-en,en,en-US,en-GB,en-orig,en-ru",
                ]
            if sub_format == "embed" and format_choice not in ("audio", "m4a"):
                cmd += ["--embed-subs", "--sub-format", "srt/vtt/best"]
            else:
                fmt = sub_format if sub_format in ("srt", "vtt", "ass") else "srt"
                # Сначала просим нужный формат, чтобы не гонять лишнюю конвертацию
                cmd += ["--sub-format", f"{fmt}/srt/vtt/best", "--convert-subs", fmt]
                sidecar_subtitles = True

        if format_choice == "audio":
            cmd += ["-x", "--audio-format", "mp3", "--audio-quality", "0"]
            if options.get("embed_metadata"):
                cmd += ["--embed-thumbnail", "--embed-metadata", "--convert-thumbnails", "jpg"]
        elif format_choice == "m4a":
            # Оригинальный аудиопоток без пересжатия в mp3
            cmd += ["-f", "bestaudio[ext=m4a]/bestaudio[acodec^=opus]/bestaudio/best"]
            if options.get("embed_metadata"):
                cmd += ["--embed-thumbnail", "--embed-metadata", "--convert-thumbnails", "jpg"]
        elif format_id:
            cmd += [
                "-f",
                f"{format_id}+bestaudio[acodec^=mp4a]/{format_id}+bestaudio/{format_id}/best",
                "--merge-output-format",
                "mp4",
            ]
        else:
            cmd += ["-f", "bestvideo+bestaudio/best", "--merge-output-format", "mp4"]

    cmd += ["-o", out_template, "--", url]

    try:
        returncode, output, timed_out = _run_download_cmd(job, cmd)
        if job.get("cancelled"):
            _cleanup_job_files(job_id)
            job["status"] = "error"
            job["error"] = "Download cancelled"
            job["updated"] = time.time()
            return
        if timed_out:
            _cleanup_job_files(job_id)
            job["status"] = "error"
            job["error"] = "Download timed out"
            job["updated"] = time.time()
            return
        if returncode != 0:
            error_lines = [line.strip() for line in output if line.strip().startswith("ERROR:")]
            only_sub_errors = bool(
                options.get("subtitles")
                and not is_subs_only
                and error_lines
                and all("subtitle" in line.lower() for line in error_lines)
            )
            if not only_sub_errors:
                _cleanup_job_files(job_id)
                all_lines = [line.strip() for line in output if line.strip()]
                job["status"] = "error"
                job["error"] = all_lines[-1] if all_lines else "Download failed"
                job["updated"] = time.time()
                return

        files = glob.glob(os.path.join(DOWNLOAD_DIR, f"{job_id}.*"))
        valid = [
            f for f in files
            if os.path.isfile(f)
            and ".part" not in os.path.basename(f)
            and not f.endswith(".ytdl")
        ]

        if is_subs_only:
            sub_valid = [f for f in valid if os.path.splitext(f)[1].lower() in _SUBTITLE_EXTS]
            if not sub_valid:
                _cleanup_job_files(job_id)
                err_lines = [line.strip() for line in output if line.strip().startswith("ERROR:")]
                job["status"] = "error"
                job["error"] = err_lines[-1] if err_lines else "No subtitles were downloaded"
                job["updated"] = time.time()
                return

            all_subs = list(sub_valid)
            if sub_format == "txt":
                converted_subs = []
                for f in all_subs:
                    conv = _subtitle_to_txt(f)
                    converted_subs.append(conv or f)
                all_subs = converted_subs
            chosen = all_subs[0]
            subtitle_files = all_subs[1:]
            ext = os.path.splitext(chosen)[1]
            title = job.get("title", "").strip()
            safe_title = "".join(c for c in title if c not in r'\/:*?"<>|').strip(" .")[:100].strip(" .") if title else ""
            rest = os.path.basename(chosen)[len(job_id) + 1:]
            if safe_title:
                filename = f"{safe_title}.{rest}" if rest else f"{safe_title}{ext}"
            else:
                filename = os.path.basename(chosen)

            target_dir = DOWNLOAD_DIR
            final_filename = filename
            job["saved"] = False
            if SAVE_DIR:
                try:
                    os.makedirs(SAVE_DIR, exist_ok=True)
                    dest = _unique_destination(SAVE_DIR, filename)
                    shutil.move(chosen, dest)
                    chosen = dest
                    final_filename = os.path.basename(dest)
                    target_dir = SAVE_DIR
                    job["saved"] = True
                except OSError:
                    job["saved"] = False

            saved_subtitles = []
            saved_subtitle_paths = []
            for sub_file in subtitle_files:
                rest = os.path.basename(sub_file)[len(job_id) + 1:]
                if not rest:
                    continue
                sub_name = f"{safe_title}.{rest}" if safe_title else rest
                try:
                    if target_dir == DOWNLOAD_DIR and os.path.abspath(sub_file) == os.path.abspath(os.path.join(DOWNLOAD_DIR, sub_name)):
                        saved_subtitles.append(sub_name)
                        saved_subtitle_paths.append(sub_file)
                        continue
                    sub_dest = _unique_destination(target_dir, sub_name)
                    shutil.move(sub_file, sub_dest)
                    saved_subtitles.append(os.path.basename(sub_dest))
                    saved_subtitle_paths.append(sub_dest)
                except OSError:
                    pass

            for f in files:
                if f == chosen or f in subtitle_files:
                    continue
                try:
                    if os.path.exists(f):
                        os.remove(f)
                except OSError:
                    pass

            job["status"] = "done"
            job["file"] = chosen
            job["filename"] = final_filename
            job["subtitles"] = saved_subtitles
            job["subtitle_paths"] = saved_subtitle_paths
            job["progress"] = {"percent": 100.0, "speed": "", "eta": "", "stage": ""}
            job["updated"] = time.time()
            _record_history(job_id, job)
            return

        media_valid = [
            f for f in valid
            if os.path.splitext(f)[1].lower() not in _SUBTITLE_EXTS
        ]
        if not media_valid:
            _cleanup_job_files(job_id)
            err_lines = [line.strip() for line in output if line.strip().startswith("ERROR:")]
            job["status"] = "error"
            job["error"] = err_lines[-1] if err_lines else "Download completed but no media file was found"
            job["updated"] = time.time()
            return

        if format_choice == "audio":
            target = [f for f in media_valid if f.endswith(".mp3")]
        elif format_choice == "m4a":
            target = [f for f in media_valid if f.lower().endswith((".m4a", ".opus", ".webm", ".ogg", ".aac", ".mp3"))]
        else:
            target = [f for f in media_valid if f.endswith(".mp4")]
        chosen = target[0] if target else media_valid[0]

        subtitle_files = []
        if sidecar_subtitles:
            for f in files:
                base = os.path.basename(f)
                ext_lower = os.path.splitext(base)[1].lower()
                if base.startswith(job_id + ".") and ext_lower in _SUBTITLE_EXTS:
                    subtitle_files.append(f)
            if sub_format == "txt":
                converted_subs = []
                for f in subtitle_files:
                    conv = _subtitle_to_txt(f)
                    converted_subs.append(conv or f)
                subtitle_files = converted_subs

        ext = os.path.splitext(chosen)[1]
        title = job.get("title", "").strip()
        # Sanitize title for filename
        if title:
            safe_title = "".join(c for c in title if c not in r'\/:*?"<>|').strip(" .")[:100].strip(" .")
            filename = f"{safe_title}{ext}" if safe_title else os.path.basename(chosen)
        else:
            filename = os.path.basename(chosen)

        target_dir = DOWNLOAD_DIR
        final_filename = filename
        job["saved"] = False
        if SAVE_DIR:
            try:
                os.makedirs(SAVE_DIR, exist_ok=True)
                dest = _unique_destination(SAVE_DIR, filename)
                shutil.move(chosen, dest)
                chosen = dest
                final_filename = os.path.basename(dest)
                target_dir = SAVE_DIR
                job["saved"] = True
            except OSError:
                job["saved"] = False

        saved_subtitles = []
        saved_subtitle_paths = []
        media_base = os.path.splitext(final_filename)[0]
        for sub_file in subtitle_files:
            base = os.path.basename(sub_file)
            rest = base[len(job_id) + 1:]
            if not rest:
                continue
            sub_name = f"{media_base}.{rest}"
            try:
                if target_dir == DOWNLOAD_DIR and os.path.abspath(sub_file) == os.path.abspath(os.path.join(DOWNLOAD_DIR, sub_name)):
                    saved_subtitles.append(sub_name)
                    saved_subtitle_paths.append(sub_file)
                    continue
                sub_dest = _unique_destination(target_dir, sub_name)
                shutil.move(sub_file, sub_dest)
                saved_subtitles.append(os.path.basename(sub_dest))
                saved_subtitle_paths.append(sub_dest)
            except OSError:
                pass

        for f in files:
            if f == chosen or f in subtitle_files:
                continue
            try:
                if os.path.exists(f):
                    os.remove(f)
            except OSError:
                pass

        job["status"] = "done"
        job["file"] = chosen
        job["filename"] = final_filename
        job["subtitles"] = saved_subtitles
        job["subtitle_paths"] = saved_subtitle_paths
        job["progress"] = {"percent": 100.0, "speed": "", "eta": "", "stage": ""}
        job["updated"] = time.time()
        _record_history(job_id, job)
    except Exception as e:
        _cleanup_job_files(job_id)
        job["status"] = "error"
        job["error"] = str(e)
        job["updated"] = time.time()


def _cleanup_once():
    """Удалить старые файлы из downloads/ и завершённые записи jobs."""
    now = time.time()
    with _jobs_lock:
        active_ids = {jid for jid, j in jobs.items() if j.get("status") in ("queued", "downloading")}
        stale_jobs = [
            jid for jid, j in jobs.items()
            if j.get("status") not in ("queued", "downloading")
            and now - j.get("updated", j.get("created", now)) > CLEANUP_MAX_AGE
        ]

    for name in os.listdir(DOWNLOAD_DIR):
        if any(name.startswith(jid + ".") for jid in active_ids):
            continue
        path = os.path.join(DOWNLOAD_DIR, name)
        try:
            if os.path.isfile(path) and now - os.path.getmtime(path) > CLEANUP_MAX_AGE:
                os.remove(path)
        except OSError:
            pass

    with _jobs_lock:
        for jid in stale_jobs:
            jobs.pop(jid, None)


def _cleanup_loop():
    while True:
        time.sleep(CLEANUP_INTERVAL)
        try:
            _cleanup_once()
        except Exception:
            pass


def _reveal_path(path):
    if os.name == "nt":
        subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(path)])


def _extract_subtitles(info):
    """Чистый список дорожек субтитров из JSON yt-dlp (без live_chat и лишних переводов)."""
    manual = []
    auto_orig = []
    auto_trans = []

    for code, tracks in (info.get("subtitles") or {}).items():
        if code == "live_chat" or not tracks:
            continue
        name = tracks[0].get("name") or code
        manual.append({"code": code, "name": name, "kind": "manual", "translated": False})

    for code, tracks in (info.get("automatic_captions") or {}).items():
        if code == "live_chat" or not tracks:
            continue
        name = tracks[0].get("name") or code
        is_translated = any("tlang=" in str(t.get("url") or "") for t in tracks)
        if not is_translated:
            auto_orig.append({"code": code, "name": name, "kind": "auto", "translated": False})
        elif code in ("ru", "en") or code.startswith(("ru-", "en-")):
            auto_trans.append({"code": code, "name": name, "kind": "auto", "translated": True})

    return manual + auto_orig + auto_trans


def _format_rank(fmt):
    height = fmt.get("height") or 0
    vcodec = (fmt.get("vcodec") or "none").lower()
    is_h264 = vcodec.startswith("avc") or "h264" in vcodec
    codec_pref = 1 if (height <= 1080 and is_h264) else 0
    return (codec_pref, fmt.get("tbr") or 0)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/info", methods=["POST"])
def get_info():
    data = request.json
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400

    cached = _cache_get(url)
    if cached is not None:
        return jsonify(cached)

    cmd = ["--no-playlist", "-j", "--", url]
    try:
        result = _run_ytdlp(cmd, timeout=60)
        if result.returncode != 0:
            return jsonify({"error": result.stderr.strip().split("\n")[-1]}), 400

        info = parse_ytdlp_json(result.stdout)

        # Build quality options — keep best format per resolution.
        # H.264 preferred only up to 1080p (YouTube has no H.264 above that).
        best_by_height = {}
        for f in info.get("formats", []):
            height = f.get("height")
            vcodec = (f.get("vcodec") or "none").lower()
            if height and vcodec != "none":
                existing = best_by_height.get(height)
                if existing is None or _format_rank(f) > _format_rank(existing):
                    best_by_height[height] = f

        formats = []
        for height, f in best_by_height.items():
            formats.append({
                "id": f["format_id"],
                "label": f"{height}p",
                "height": height,
                "vcodec": f.get("vcodec", ""),
            })
        formats.sort(key=lambda x: x["height"], reverse=True)

        payload = {
            "title": info.get("title", ""),
            "thumbnail": info.get("thumbnail", ""),
            "duration": info.get("duration"),
            "uploader": info.get("uploader", ""),
            "formats": formats,
            "subtitles": _extract_subtitles(info),
        }
        _cache_set(url, payload)
        return jsonify(payload)
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timed out fetching video info"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/playlist", methods=["POST"])
def get_playlist_info():
    data = request.json
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400

    cmd = ["--flat-playlist", "-J", "--", url]
    try:
        result = _run_ytdlp(cmd, timeout=60)
        if result.returncode != 0:
            return jsonify({"error": result.stderr.strip().split("\n")[-1]}), 400

        info = json.loads(result.stdout)
        entries = info.get("entries", [])
        urls = [entry.get("url") for entry in entries if entry.get("url")]
        return jsonify({"urls": urls})
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timed out fetching playlist info"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/download", methods=["POST"])
def start_download():
    data = request.json
    url = data.get("url", "").strip()
    format_choice = data.get("format", "video")
    format_id = data.get("format_id")
    title = data.get("title", "")
    if format_choice not in ("video", "audio", "m4a", "subs"):
        format_choice = "video"
    options = {
        "start": (data.get("start") or "").strip(),
        "end": (data.get("end") or "").strip(),
        "sponsorblock": bool(data.get("sponsorblock")),
        "embed_metadata": bool(data.get("embed_metadata")),
        "subtitles": bool(data.get("subtitles")),
        "sub_format": (data.get("sub_format") or "srt").strip().lower(),
        "subtitle_lang": (data.get("subtitle_lang") or "").strip(),
        "subtitle_kind": (data.get("subtitle_kind") or "").strip().lower(),
    }

    if not url:
        return jsonify({"error": "No URL provided"}), 400

    job_id = uuid.uuid4().hex[:10]
    now = time.time()
    job = {
        "id": job_id,
        "status": "queued",
        "url": url,
        "title": title,
        "created": now,
        "updated": now,
        "progress": {"percent": None, "speed": "", "eta": ""},
        "cancelled": False,
        "process": None,
        "saved": False,
    }
    with _jobs_lock:
        jobs[job_id] = job

    download_executor.submit(run_download, job_id, url, format_choice, format_id, options)
    return jsonify({"job_id": job_id})


@app.route("/api/status/<job_id>")
def check_status(job_id):
    with _jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404
        payload = {
            "status": job["status"],
            "error": job.get("error"),
            "filename": job.get("filename"),
            "saved": bool(job.get("saved")),
            "subtitles": job.get("subtitles", []),
            "progress": job.get("progress") or {"percent": None, "speed": "", "eta": ""},
        }
    return jsonify(payload)


@app.route("/api/cancel/<job_id>", methods=["POST"])
def cancel_download(job_id):
    with _jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404
        if job.get("status") not in ("queued", "downloading"):
            return jsonify({"error": "Job is not active"}), 400
        job["cancelled"] = True
        job["updated"] = time.time()
        if job.get("status") == "queued" and job.get("process") is None:
            job["status"] = "error"
            job["error"] = "Download cancelled"
            return jsonify({"status": "cancelled"})
        proc = job.get("process")
    if proc is not None:
        _terminate_process(proc)
    return jsonify({"status": "cancelled"})


@app.route("/api/file/<job_id>")
def download_file(job_id):
    with _jobs_lock:
        job = jobs.get(job_id)
        if not job or job["status"] != "done":
            return jsonify({"error": "File not ready"}), 404
        file_path = job["file"]
        filename = job["filename"]
    if not os.path.isfile(file_path):
        return jsonify({"error": "File is no longer available"}), 404
    return send_file(file_path, as_attachment=True, download_name=filename)


@app.route("/api/subtitle/<job_id>/<int:index>")
def download_subtitle(job_id, index):
    with _jobs_lock:
        job = jobs.get(job_id)
        if not job or job["status"] != "done":
            return jsonify({"error": "File not ready"}), 404
        paths = list(job.get("subtitle_paths") or [])
        names = list(job.get("subtitles") or [])
    if index < 0 or index >= len(paths):
        return jsonify({"error": "Subtitle not found"}), 404
    path = paths[index]
    if not os.path.isfile(path):
        return jsonify({"error": "Subtitle is no longer available"}), 404
    name = names[index] if index < len(names) else os.path.basename(path)
    return send_file(path, as_attachment=True, download_name=name)


@app.route("/api/reveal/<job_id>", methods=["POST"])
def reveal_file(job_id):
    with _jobs_lock:
        job = jobs.get(job_id)
        if not job or job["status"] != "done":
            return jsonify({"error": "File not ready"}), 404
        file_path = job.get("file")
    if not file_path or not os.path.isfile(file_path):
        return jsonify({"error": "File not found"}), 404
    _reveal_path(file_path)
    return jsonify({"ok": True})


@app.route("/api/history")
def get_history():
    with _history_lock:
        entries = list(reversed(HISTORY))
    result = []
    for entry in entries:
        path = entry.get("path") or ""
        result.append({
            "id": entry.get("id"),
            "url": entry.get("url", ""),
            "title": entry.get("title", ""),
            "filename": entry.get("filename", ""),
            "saved": bool(entry.get("saved")),
            "finished_at": entry.get("finished_at"),
            "exists": bool(path and os.path.isfile(path)),
        })
    return jsonify(result)


@app.route("/api/history/reveal/<entry_id>", methods=["POST"])
def reveal_history_file(entry_id):
    entry = _find_history(entry_id)
    if not entry or not entry.get("path") or not os.path.isfile(entry["path"]):
        return jsonify({"error": "File not found"}), 404
    _reveal_path(entry["path"])
    return jsonify({"ok": True})


@app.route("/api/history/file/<entry_id>")
def history_file(entry_id):
    entry = _find_history(entry_id)
    if not entry or not entry.get("path") or not os.path.isfile(entry["path"]):
        return jsonify({"error": "File not found"}), 404
    return send_file(entry["path"], as_attachment=True, download_name=entry.get("filename") or os.path.basename(entry["path"]))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8899))
    host = os.environ.get("HOST", "127.0.0.1")
    threading.Thread(target=_cleanup_loop, daemon=True).start()
    try:
        from waitress import serve
    except ImportError:
        serve = None
    if serve:
        serve(app, host=host, port=port, threads=8)
    else:
        app.run(host=host, port=port, threaded=True)
