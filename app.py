import os
import sys
import time
import shutil
import uuid
import glob
import hashlib
import html
import json
import re
import signal
import subprocess
import threading
import urllib.request
import webbrowser
import zipfile
from urllib.parse import urlsplit
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, request, jsonify, send_file, render_template, g

FROZEN = bool(getattr(sys, "frozen", False))
if FROZEN:
    RESOURCE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable)))
    EXE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    RESOURCE_DIR = os.path.dirname(os.path.abspath(__file__))
    EXE_DIR = RESOURCE_DIR
BASE_DIR = RESOURCE_DIR
SUBPROCESS_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

app = Flask(
    __name__,
    template_folder=os.path.join(RESOURCE_DIR, "templates"),
    static_folder=os.path.join(RESOURCE_DIR, "static"),
)
app.config["MAX_CONTENT_LENGTH"] = 3 * 1024 * 1024 + 64 * 1024

jobs = {}
_jobs_lock = threading.Lock()
_info_cache = {}
_info_cache_lock = threading.Lock()

def _env_seconds(name, default, minimum=1, maximum=3600):
    try:
        value = float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default
    return min(maximum, max(minimum, value))


TAB_HEARTBEAT_TTL = _env_seconds("CLIPDOCK_TAB_HEARTBEAT_TTL", 180, 60, 3600)
IDLE_SHUTDOWN_DELAY = _env_seconds("CLIPDOCK_IDLE_SHUTDOWN_DELAY", 90, 15, 3600)
_TAB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_lifecycle_lock = threading.Lock()
_active_tabs = {}
_active_requests = 0
_active_file_transfers = 0
_idle_since = None
_shutdown_requested = threading.Event()


@app.before_request
def _track_request_start():
    global _active_requests, _idle_since
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        sfs = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs and sfs not in ("same-origin", "none"):
            g._clipdock_lifecycle_tracked = False
            return jsonify({"error": "Cross-site requests are not allowed"}), 403
        origin = (request.headers.get("Origin") or "").strip()
        if origin:
            try:
                origin_host = (urlsplit(origin).netloc or "").lower()
            except ValueError:
                origin_host = ""
            if not origin_host or origin_host != (request.host or "").lower():
                g._clipdock_lifecycle_tracked = False
                return jsonify({"error": "Cross-site requests are not allowed"}), 403
    with _lifecycle_lock:
        if _shutdown_requested.is_set() and request.path != "/api/health":
            g._clipdock_lifecycle_tracked = False
            return jsonify({"error": "ClipDock is shutting down"}), 503
        _active_requests += 1
        _idle_since = None
        g._clipdock_lifecycle_tracked = True


@app.teardown_request
def _track_request_end(_error=None):
    global _active_requests
    if not getattr(g, "_clipdock_lifecycle_tracked", False):
        return
    with _lifecycle_lock:
        _active_requests = max(0, _active_requests - 1)


# Путь к файлу cookies в формате Netscape (экспорт из браузера)
COOKIES_FILE = os.environ.get("CLIPDOCK_COOKIES_FILE", "").strip()
LEGACY_COOKIES_FILE = os.path.join(EXE_DIR, "cookies.txt")

if os.environ.get("LOCALAPPDATA"):
    APP_DATA_DIR = os.path.join(os.environ["LOCALAPPDATA"], "ClipDock")
else:
    APP_DATA_DIR = os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
        "clipdock",
    )
COOKIE_DIR = os.path.join(APP_DATA_DIR, "cookies")
SETTINGS_FILE = os.path.join(APP_DATA_DIR, "settings.json")
TOOLS_DIR = os.path.join(APP_DATA_DIR, "bin") if FROZEN else os.path.join(BASE_DIR, "bin")
DOWNLOAD_DIR = os.path.join(APP_DATA_DIR, "downloads") if FROZEN else os.path.join(BASE_DIR, "downloads")
os.makedirs(APP_DATA_DIR, exist_ok=True)
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

_settings_lock = threading.RLock()


def _read_settings():
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def _write_settings_locked():
    try:
        tmp = SETTINGS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(APP_SETTINGS, f, ensure_ascii=False, indent=2)
        os.replace(tmp, SETTINGS_FILE)
        return True
    except OSError:
        return False


def _bounded_int(value, default, minimum, maximum):
    try:
        return max(minimum, min(maximum, int(value)))
    except (TypeError, ValueError):
        return default


APP_SETTINGS = _read_settings()
if not isinstance(APP_SETTINGS.get("cookie_profiles"), dict):
    APP_SETTINGS["cookie_profiles"] = {}

IN_DOCKER = os.environ.get("CLIPDOCK_IN_DOCKER", "").strip().lower() in ("1", "true", "yes", "on")


def _find_deno():
    for candidate in (
        os.path.join(TOOLS_DIR, "deno.exe"),
        os.path.join(TOOLS_DIR, "deno"),
        os.path.join(RESOURCE_DIR, "bin", "deno.exe"),
        os.path.join(RESOURCE_DIR, "bin", "deno"),
    ):
        if os.path.isfile(candidate):
            return candidate
    return shutil.which("deno") or ""


def _find_ytdlp_exe():
    for candidate in (
        os.path.join(TOOLS_DIR, "yt-dlp.exe"),
        os.path.join(TOOLS_DIR, "yt-dlp"),
    ):
        if os.path.isfile(candidate):
            return candidate
    return shutil.which("yt-dlp") or ""


# JS-рантайм для решения YouTube-челленджей (yt-dlp-ejs)
DENO_PATH = _find_deno()

# Куда сразу перемещать готовые файлы (пусто — скачивание через браузер, как раньше)
if "save_dir" in APP_SETTINGS:
    _configured_save_dir = APP_SETTINGS.get("save_dir", "")
elif "CLIPDOCK_SAVE_DIR" in os.environ:
    _configured_save_dir = os.environ.get("CLIPDOCK_SAVE_DIR", "")
elif FROZEN:
    _configured_save_dir = os.path.join(os.path.expanduser("~"), "Downloads", "ClipDock")
else:
    _configured_save_dir = ""
SAVE_DIR = "" if IN_DOCKER else (_configured_save_dir.strip() if isinstance(_configured_save_dir, str) else "")
PROXY = os.environ.get("CLIPDOCK_PROXY", "").strip()
FORCE_IPV4 = os.environ.get("CLIPDOCK_FORCE_IPV4", "").strip().lower() in ("1", "true", "yes", "on")
# Когда использовать cookies: "fallback" (сначала без них, с ними только при bot-wall),
# "off" (никогда), "always" (сначала с ними, без них — только если cookies не читаются)
COOKIE_MODE = os.environ.get("CLIPDOCK_COOKIE_MODE", "fallback").strip().lower()
# Необязательный список player_client для yt-dlp, например "visionos,ios_producer"
YOUTUBE_CLIENTS = os.environ.get("CLIPDOCK_YOUTUBE_CLIENTS", "").strip()
INFO_CACHE_TTL = int(os.environ.get("CLIPDOCK_INFO_CACHE_TTL", "300"))
HISTORY_FILE = os.path.join(APP_DATA_DIR, "history.json")
LEGACY_HISTORY_FILE = os.path.join(EXE_DIR, "history.json")
HISTORY_LIMIT = 100

# Настройки скорости загрузки (можно переопределить переменными окружения)
CONCURRENT_FRAGMENTS = os.environ.get("CLIPDOCK_CONCURRENT_FRAGMENTS", "8")
HTTP_CHUNK_SIZE = os.environ.get("CLIPDOCK_HTTP_CHUNK_SIZE", "10M").strip()
CHUNK_OFF_VALUES = ("", "0", "off", "false", "no", "none")


def _parallel_mode(value):
    value = (value or "all").strip().lower()
    if value in CHUNK_OFF_VALUES:
        return "off"
    if value == "youtube":
        return "youtube"
    return "all"


PARALLEL_DOWNLOAD_MODE = _parallel_mode(os.environ.get("CLIPDOCK_YOUTUBE_PARALLEL", "all"))
YOUTUBE_CONNECTIONS = _bounded_int(
    APP_SETTINGS.get("parallel_connections", os.environ.get("CLIPDOCK_YOUTUBE_CONNECTIONS", "4")),
    4, 1, 6,
)
DOWNLOAD_TIMEOUT = int(os.environ.get("CLIPDOCK_DOWNLOAD_TIMEOUT", str(24 * 3600)))
DOWNLOAD_RETRIES = _bounded_int(
    APP_SETTINGS.get("download_retries", os.environ.get("CLIPDOCK_DOWNLOAD_RETRIES", "3")),
    3, 0, 10,
)
MAX_WORKERS = int(os.environ.get("CLIPDOCK_MAX_WORKERS", "4"))
CLEANUP_MAX_AGE = int(os.environ.get("CLIPDOCK_CLEANUP_MAX_AGE", str(3600)))
CLEANUP_INTERVAL = int(os.environ.get("CLIPDOCK_CLEANUP_INTERVAL", "600"))

# Очередь скачиваний: не больше MAX_WORKERS процессов yt-dlp одновременно
download_executor = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="clipdock-dl")

def _chromium_cookie_paths(name):
    """Возможные пути к cookies Chromium-браузера для текущей ОС."""
    home = os.path.expanduser("~")
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", "")
        bases = {
            "brave": [os.path.join(local, "BraveSoftware", "Brave-Browser", "User Data")],
            "edge": [os.path.join(local, "Microsoft", "Edge", "User Data")],
            "chrome": [os.path.join(local, "Google", "Chrome", "User Data")],
            "chromium": [os.path.join(local, "Chromium", "User Data")],
        }.get(name, [])
    elif sys.platform == "darwin":
        support = os.path.join(home, "Library", "Application Support")
        bases = {
            "brave": [os.path.join(support, "BraveSoftware", "Brave-Browser")],
            "edge": [os.path.join(support, "Microsoft Edge")],
            "chrome": [os.path.join(support, "Google", "Chrome")],
            "chromium": [os.path.join(support, "Chromium")],
        }.get(name, [])
    else:
        config = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
        bases = {
            "brave": [
                os.path.join(config, "BraveSoftware", "Brave-Browser"),
                os.path.join(home, ".var", "app", "com.brave.Browser", "config", "BraveSoftware", "Brave-Browser"),
            ],
            "edge": [
                os.path.join(config, "microsoft-edge"),
                os.path.join(home, ".var", "app", "com.microsoft.Edge", "config", "microsoft-edge"),
            ],
            "chrome": [
                os.path.join(config, "google-chrome"),
                os.path.join(home, ".var", "app", "com.google.Chrome", "config", "google-chrome"),
            ],
            "chromium": [
                os.path.join(config, "chromium"),
                os.path.join(home, ".var", "app", "org.chromium.Chromium", "config", "chromium"),
            ],
        }.get(name, [])
    paths = []
    for base in bases:
        paths.append(os.path.join(base, "Default", "Network", "Cookies"))
        paths.append(os.path.join(base, "Default", "Cookies"))
    return paths

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SUBTITLE_EXTS = (".srt", ".vtt", ".ass", ".ssa", ".lrc")


def _migrate_legacy_history():
    if not os.path.isfile(LEGACY_HISTORY_FILE) or os.path.exists(HISTORY_FILE):
        return
    try:
        os.makedirs(APP_DATA_DIR, exist_ok=True)
        shutil.copy2(LEGACY_HISTORY_FILE, HISTORY_FILE)
    except OSError:
        pass


def _load_history():
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, list):
                return data
    except (OSError, ValueError):
        pass
    return []


_migrate_legacy_history()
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
        "subtitle_paths": list(job.get("subtitle_paths") or []),
        "folder": job.get("folder", ""),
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


def _history_subtitle_paths(entry):
    raw_paths = entry.get("subtitle_paths")
    if isinstance(raw_paths, list):
        return [path for path in raw_paths if isinstance(path, str) and path]
    media_path = entry.get("path") or ""
    subtitles = entry.get("subtitles") or []
    if not media_path or not isinstance(subtitles, list):
        return []
    base_dir = os.path.dirname(media_path)
    paths = []
    for name in subtitles:
        if not isinstance(name, str) or not name:
            continue
        paths.append(name if os.path.isabs(name) else os.path.join(base_dir, name))
    return paths


def _history_existing_subtitles(entry):
    return [path for path in _history_subtitle_paths(entry) if os.path.isfile(path)]


def _history_first_existing_file(entry):
    if not entry:
        return None
    media_path = entry.get("path") or ""
    if media_path and os.path.isfile(media_path):
        return media_path
    for subtitle_path in _history_subtitle_paths(entry):
        if os.path.isfile(subtitle_path):
            return subtitle_path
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


def _clear_info_cache():
    with _info_cache_lock:
        _info_cache.clear()


def _is_file_readable(path):
    try:
        with open(path, "rb"):
            return True
    except OSError:
        return False


def _firefox_cookie_paths():
    """Пути к cookies.sqlite профилей Firefox для текущей ОС."""
    home = os.path.expanduser("~")
    if os.name == "nt":
        roots = [os.path.join(os.environ.get("APPDATA", ""), "Mozilla", "Firefox", "Profiles")]
    elif sys.platform == "darwin":
        roots = [os.path.join(home, "Library", "Application Support", "Firefox", "Profiles")]
    else:
        roots = [
            os.path.join(home, ".mozilla", "firefox"),
            os.path.join(home, "snap", "firefox", "common", ".mozilla", "firefox"),
            os.path.join(home, ".var", "app", "org.mozilla.firefox", ".mozilla", "firefox"),
        ]
    paths = []
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        try:
            entries = sorted(os.listdir(root))
        except OSError:
            continue
        for entry in entries:
            profile = os.path.join(root, entry)
            if not os.path.isdir(profile):
                continue
            candidates = [profile]
            if entry == "Profiles":
                try:
                    candidates = [os.path.join(profile, sub) for sub in sorted(os.listdir(profile))]
                except OSError:
                    continue
            for candidate in candidates:
                path = os.path.join(candidate, "cookies.sqlite")
                if os.path.isfile(path):
                    paths.append(path)
    return paths


def _firefox_cookie_path():
    """Путь к cookies.sqlite первого профиля Firefox."""
    paths = _firefox_cookie_paths()
    return paths[0] if paths else None


def _browser_cookies_available(name):
    if name == "firefox":
        return any(_is_file_readable(path) for path in _firefox_cookie_paths())
    return any(os.path.isfile(path) and _is_file_readable(path) for path in _chromium_cookie_paths(name))


_COOKIE_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")
_COOKIE_DOMAIN_ALIASES = {
    "youtu.be": "youtube.com",
    "youtube-nocookie.com": "youtube.com",
    "twitter.com": "x.com",
    "redd.it": "reddit.com",
}


def _ascii_hostname(value):
    value = (value or "").strip().lower().rstrip(".")
    if not value:
        return ""
    try:
        return value.encode("idna").decode("ascii")
    except UnicodeError:
        return ""


def _normalize_cookie_domain(value):
    value = (value or "").strip().lower()
    if "://" in value:
        try:
            value = urlsplit(value).hostname or ""
        except ValueError:
            return None
    value = value.strip().strip(".")
    if value.startswith("www."):
        value = value[4:]
    value = _ascii_hostname(value)
    if len(value) > 253 or "." not in value or not _COOKIE_DOMAIN_RE.fullmatch(value):
        return None
    if ".." in value or any(not part or len(part) > 63 for part in value.split(".")):
        return None
    for alias, canonical in sorted(_COOKIE_DOMAIN_ALIASES.items(), key=lambda item: len(item[0]), reverse=True):
        if value == alias:
            value = canonical
            break
        if value.endswith("." + alias):
            value = value[:-len(alias)] + canonical
            break
    if value == "youtube.com" or value.endswith(".youtube.com"):
        return "youtube.com"
    return value


def _cookie_file_for_domain(domain):
    digest = hashlib.sha256(domain.encode("utf-8")).hexdigest()
    return os.path.join(COOKIE_DIR, f"{digest}.txt")


def _cookie_rows_match_domain(lines, domain):
    for line in lines:
        raw = line[len("#HttpOnly_"):] if line.startswith("#HttpOnly_") else line
        parts = raw.split("\t")
        if len(parts) < 7:
            continue
        row_domain = _normalize_cookie_domain(parts[0])
        if not row_domain:
            continue
        if (
            row_domain == domain
            or row_domain.endswith("." + domain)
            or domain.endswith("." + row_domain)
        ):
            return True
    return False


def _migrate_cookie_profiles():
    with _settings_lock:
        raw_profiles = APP_SETTINGS.get("cookie_profiles", {})
        raw_is_dict = isinstance(raw_profiles, dict)
        if not raw_is_dict:
            raw_profiles = {}
        normalized = {}
        changed = not raw_is_dict
        for raw_domain in list(raw_profiles):
            domain = _normalize_cookie_domain(raw_domain)
            if not domain:
                changed = True
                continue
            if domain != raw_domain:
                changed = True
                old_path = _cookie_file_for_domain(raw_domain)
                new_path = _cookie_file_for_domain(domain)
                if os.path.isfile(old_path) and not os.path.exists(new_path):
                    try:
                        os.replace(old_path, new_path)
                    except OSError:
                        pass
            normalized[domain] = True
        if changed or normalized != raw_profiles:
            APP_SETTINGS["cookie_profiles"] = normalized
            _write_settings_locked()


_migrate_cookie_profiles()


def _cookie_domain_for_url(url):
    try:
        raw_host = urlsplit(url).hostname or ""
    except ValueError:
        return None
    host = _normalize_cookie_domain(raw_host)
    if not host:
        return None
    if host == "youtube.com" or host.endswith(".youtube.com"):
        return "youtube.com"
    with _settings_lock:
        profiles = []
        for raw_domain in APP_SETTINGS.get("cookie_profiles", {}):
            domain = _normalize_cookie_domain(raw_domain)
            if domain:
                profiles.append(domain)
    matches = [
        domain for domain in profiles
        if host == domain or host.endswith("." + domain)
    ]
    return max(matches, key=len) if matches else None


def _cookie_args(url=None):
    """Вернуть cookies только для подходящего сайта, затем legacy/browser fallback."""
    domain = _cookie_domain_for_url(url or "")
    if domain:
        with _settings_lock:
            profile_configured = domain in APP_SETTINGS.get("cookie_profiles", {})
        profile_path = _cookie_file_for_domain(domain)
        if profile_configured and os.path.isfile(profile_path):
            return ["--cookies", profile_path]

    # Поддержка ранее заданного глобального файла из переменной окружения.
    if COOKIES_FILE and os.path.isfile(COOKIES_FILE):
        return ["--cookies", COOKIES_FILE]

    # Старый cookies.txt используется только для YouTube, а не для сторонних сайтов.
    if domain == "youtube.com" and os.path.isfile(LEGACY_COOKIES_FILE):
        return ["--cookies", LEGACY_COOKIES_FILE]

    with _settings_lock:
        use_browser_cookies = APP_SETTINGS.get("use_browser_cookies", True)
    if not use_browser_cookies:
        return []

    configured = os.environ.get("CLIPDOCK_COOKIES_BROWSER", "").strip().lower()
    browsers = [configured] if configured else ["brave", "edge", "chrome", "chromium", "firefox"]
    for name in browsers:
        # Файл cookies заблокирован, пока браузер запущен, — тогда пропускаем
        if _browser_cookies_available(name):
            return ["--cookies-from-browser", name]
    return []


def _tool_env(parallel_connections=None):
    env = os.environ.copy()
    if FROZEN:
        current_path = env.get("PATH", "")
        env["PATH"] = TOOLS_DIR + (os.pathsep + current_path if current_path else "")
    if parallel_connections is None:
        with _settings_lock:
            parallel_connections = YOUTUBE_CONNECTIONS
    connections = _bounded_int(parallel_connections, 4, 1, 6)
    env["CLIPDOCK_YOUTUBE_PARALLEL"] = PARALLEL_DOWNLOAD_MODE
    env["CLIPDOCK_YOUTUBE_CONNECTIONS"] = str(connections)
    return env


def _is_youtube_url(url):
    """True для youtube.com и его поддоменов/алиасов (youtu.be, youtube-nocookie.com и т.п.)."""
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return False
    return _normalize_cookie_domain(host) == "youtube.com"


def _ytdlp_base():
    if FROZEN:
        exe = _find_ytdlp_exe()
        if not exe:
            raise RuntimeError("yt-dlp.exe is not installed")
        base = [exe]
    else:
        base = [sys.executable, "-u", "-m", "yt_dlp"]
    # yt-dlp сканирует дочерние папки указанной директории в поиске yt_dlp_plugins.
    base += ["--plugin-dirs", os.path.join(RESOURCE_DIR, "plugins")]
    if DENO_PATH and os.path.isfile(DENO_PATH):
        base += ["--js-runtimes", f"deno:{DENO_PATH}"]
    if PROXY:
        base += ["--proxy", PROXY]
    if FORCE_IPV4:
        base += ["--force-ipv4"]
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
    "login required",
    "login details are needed",
    "requires authentication",
    "registered users",
    "confirm your age",
    "age-restricted",
    "use --cookies",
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


def _cookie_plan(url=None):
    """Список попыток (use_cookies, cookie_args) согласно CLIPDOCK_COOKIE_MODE."""
    cookies = _cookie_args(url)
    if not cookies or COOKIE_MODE in ("off", "never", "no", "none"):
        return [(False, [])]
    if COOKIE_MODE in ("always", "only", "on"):
        return [(True, cookies), (False, [])]
    return [(False, []), (True, cookies)]


def _run_ytdlp(args, timeout, url=None):
    """Запуск yt-dlp из venv без cookies, с ними — только если YouTube потребовал вход."""
    base = _ytdlp_base()
    plan = _cookie_plan(url)
    last = None
    for idx, (use_cookies, cookies) in enumerate(plan):
        result = subprocess.run(
            base + cookies + args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=_tool_env(),
            creationflags=SUBPROCESS_NO_WINDOW,
        )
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


def _last_ytdlp_error(stderr):
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    errors = [line for line in lines if line.startswith("ERROR:")]
    if errors:
        return errors[-1]
    if lines:
        return lines[-1]
    return "yt-dlp failed"


def _cleanup_job_files(job_id):
    """Удалить недокачанные/временные файлы задачи из downloads/."""
    for path in glob.glob(os.path.join(DOWNLOAD_DIR, f"{job_id}.*")):
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass


def _remove_file_quiet(path):
    try:
        if path and os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


def _fail_job(job_id, job, error):
    _cleanup_job_files(job_id)
    with _jobs_lock:
        job["error"] = error
        job["status"] = "error"
        job["allocated_connections"] = 0
        job["updated"] = time.time()


def _cancel_job_download(job_id, job):
    _fail_job(job_id, job, "Download cancelled")


def _finish_job_result(job_id, job, chosen, final_filename, saved, saved_subtitles, saved_subtitle_paths):
    with _jobs_lock:
        if job.get("cancelled"):
            cancelled = True
        else:
            job["saved"] = saved
            job["file"] = chosen
            job["filename"] = final_filename
            job["subtitles"] = saved_subtitles
            job["subtitle_paths"] = saved_subtitle_paths
            job["progress"] = {"percent": 100.0, "speed": "", "eta": "", "stage": ""}
            job["status"] = "done"
            job["allocated_connections"] = 0
            job["updated"] = time.time()
            cancelled = False
    if cancelled:
        _remove_file_quiet(chosen)
        for path in saved_subtitle_paths:
            _remove_file_quiet(path)
        _cleanup_job_files(job_id)
        with _jobs_lock:
            job["error"] = "Download cancelled"
            job["status"] = "error"
            job["allocated_connections"] = 0
            job["updated"] = time.time()
        return False
    _record_history(job_id, job)
    return True


def _terminate_process(proc):
    """Завершить процесс yt-dlp вместе с дочерними (ffmpeg и т.п.)."""
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                creationflags=SUBPROCESS_NO_WINDOW,
            )
            return
        pid = proc.pid
        getpgid = getattr(os, "getpgid", None)
        killpg = getattr(os, "killpg", None)
        pgid = None
        if getpgid and killpg:
            try:
                pgid = getpgid(pid)
            except OSError:
                pgid = None
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        if pgid is not None and pgid == pid and killpg:
            killpg(pgid, signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                killpg(pgid, sigkill)
        else:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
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
        return False
    if line.startswith("CLIPDOCK_PROG:"):
        line = line[len("CLIPDOCK_PROG:"):].strip()
    elif line.startswith("download:"):
        line = line[len("download:"):].strip()
    else:
        return False
    parts = line.split("|")
    if len(parts) < 3:
        return False
    pct_raw = parts[0].strip()
    if not pct_raw.endswith("%") and pct_raw.upper() not in ("NA", "N/A"):
        return False
    try:
        percent = float(pct_raw.rstrip("%").strip())
    except ValueError:
        percent = None
    job["progress"] = {"percent": percent, "speed": parts[1].strip(), "eta": parts[2].strip()}
    job["updated"] = time.time()
    return True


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


_MEDIA_EXTS = {
    ".mp4", ".mkv", ".webm", ".mov", ".avi", ".flv", ".ts", ".3gp", ".m4v",
    ".m4a", ".mp3", ".opus", ".ogg", ".aac", ".wav", ".flac",
}


def _is_only_subtitle_error(output):
    error_lines = [line.strip() for line in output if line.strip().startswith("ERROR:")]
    return bool(error_lines) and all("subtitle" in line.lower() for line in error_lines)


def _has_ready_media_file(job_id):
    if not job_id:
        return False
    for path in glob.glob(os.path.join(DOWNLOAD_DIR, f"{job_id}.*")):
        base = os.path.basename(path)
        if (
            os.path.isfile(path)
            and ".part" not in base
            and not base.endswith(".ytdl")
            and os.path.splitext(base)[1].lower() in _MEDIA_EXTS
        ):
            return True
    return False


def _run_download_cmd(job, args, options=None, is_subs_only=False):
    """Запустить yt-dlp с чтением прогресса; вернуть (returncode, output, timed_out)."""
    options = options or {}
    subtitles_enabled = bool(options.get("subtitles")) and not is_subs_only
    timed_out = threading.Event()

    def subtitle_only_failure(code, output):
        return (
            subtitles_enabled
            and code != 0
            and _is_only_subtitle_error(output)
            and _has_ready_media_file(job.get("id"))
        )

    def run_once(cmdline):
        if job.get("cancelled") or timed_out.is_set():
            return 1, []
        popen_kwargs = (
            {"creationflags": SUBPROCESS_NO_WINDOW}
            if os.name == "nt"
            else {"start_new_session": True}
        )
        proc = subprocess.Popen(
            cmdline,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=_tool_env(job.get("allocated_connections")),
            **popen_kwargs,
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
        error_lines = []
        try:
            for raw in proc.stdout:
                line = raw.rstrip("\r\n")
                if _handle_progress_line(job, line):
                    continue
                clean = _ANSI_RE.sub("", line).strip()
                if clean.startswith("ERROR:"):
                    error_lines.append(clean)
                lines.append(line)
                if len(lines) > 200:
                    lines = lines[-200:]
            proc.wait()
        finally:
            timer.cancel()
            if proc.poll() is None:
                _terminate_process(proc)
            with _jobs_lock:
                job["process"] = None
        return proc.returncode, lines + error_lines

    def cookie_attempts():
        plan = _cookie_plan(job.get("url"))
        code, output = 1, []
        for idx, (use_cookies, cookies) in enumerate(plan):
            code, output = run_once(_ytdlp_base() + cookies + args)
            if (
                code == 0
                or job.get("cancelled")
                or timed_out.is_set()
                or subtitle_only_failure(code, output)
                or idx == len(plan) - 1
            ):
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
    retries = _bounded_int(job.get("download_retries", DOWNLOAD_RETRIES), DOWNLOAD_RETRIES, 0, 10)
    for attempt in range(retries + 1):
        code, output = cookie_attempts()
        if (
            code == 0
            or job.get("cancelled")
            or timed_out.is_set()
            or subtitle_only_failure(code, output)
        ):
            break
        if attempt < retries and _is_transient_download_error(output):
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


def _unique_dir(parent, name):
    os.makedirs(parent, exist_ok=True)
    base = str(name or "download").strip() or "download"
    candidate = os.path.join(parent, base)
    index = 1
    while True:
        try:
            os.makedirs(candidate, exist_ok=False)
            return candidate
        except FileExistsError:
            candidate = os.path.join(parent, f"{base} ({index})")
            index += 1


def _prepare_save_target(save_dir, safe_title, job_id, multiple_files):
    os.makedirs(save_dir, exist_ok=True)
    if multiple_files:
        folder = _unique_dir(save_dir, safe_title or job_id)
        return folder, folder
    return save_dir, ""


_WINDOWS_PATH_BUDGET = 250


def _suffix_len_for_save(file_path, job_id):
    base = os.path.basename(file_path)
    rest = base[len(job_id) + 1:] if base.startswith(job_id + ".") else base
    if rest and "." in rest:
        return 1 + len(rest)
    return len(os.path.splitext(base)[1])


def _fit_title_for_save(save_dir, safe_title, job_id, files, multiple_files):
    """На Windows не дать пути в подпапке выйти за классический MAX_PATH."""
    if not safe_title or not save_dir or os.name != "nt":
        return safe_title
    max_suffix = max((_suffix_len_for_save(path, job_id) for path in files), default=0)
    budget = _WINDOWS_PATH_BUDGET - len(os.path.abspath(save_dir))
    if multiple_files:
        max_base = max(1, (budget - 2 - max_suffix) // 2)
    else:
        max_base = max(1, budget - 1 - max_suffix)
    if len(safe_title) <= max_base:
        return safe_title
    fitted = safe_title[:max_base].rstrip(" .")
    return fitted or job_id[:max_base]


_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _safe_filename_base(title, limit=100):
    text = str(title or "")
    cleaned = "".join(" " if ord(ch) < 32 else ch for ch in text)
    cleaned = "".join(ch for ch in cleaned if ch not in r'\/:*?"<>|')
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    cleaned = cleaned[:limit].strip(" .")
    if not cleaned:
        return ""
    stem = cleaned.split(".", 1)[0].strip().upper()
    if stem in _WINDOWS_RESERVED_NAMES:
        cleaned = "_" + cleaned
    return cleaned


def _strip_duplicate_extension(base, ext):
    """Убрать из имени уже введённое пользователем расширение перед склейкой с ext."""
    if not base or not ext:
        return base
    suffix = ext if ext.startswith(".") else "." + ext
    if base.lower().endswith(suffix.lower()):
        trimmed = base[:-len(suffix)].rstrip(" .")
        if trimmed:
            return trimmed
    return base


def _preferred_filename_base(job, ext=""):
    custom = _safe_filename_base(job.get("custom_filename"))
    base = custom or _safe_filename_base(job.get("title"))
    return _strip_duplicate_extension(base, ext)


def _parse_timestamp(value):
    s = (value or "").strip()
    if not s:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return float(s)
    parts = s.split(":")
    if not 2 <= len(parts) <= 3:
        return None
    for idx, part in enumerate(parts):
        if idx == len(parts) - 1:
            if not re.fullmatch(r"\d+(?:\.\d+)?", part):
                return None
        elif not part.isdigit():
            return None
    total = 0.0
    for part in parts:
        total = total * 60 + float(part)
    return total


def _build_section(start, end):
    start = (start or "").strip()
    end = (end or "").strip()
    if not start and not end:
        return None
    start_val = _parse_timestamp(start) if start else 0.0
    end_val = _parse_timestamp(end) if end else None
    if (start and start_val is None) or (end and end_val is None):
        return None
    if start_val is not None and start_val <= 0 and end_val is None:
        return None
    return f"*{start or '0'}-{end or 'inf'}"


def _trim_bounds(options):
    start_raw = (options.get("start") or "").strip()
    end_raw = (options.get("end") or "").strip()
    start = _parse_timestamp(start_raw) if start_raw else 0.0
    end = _parse_timestamp(end_raw) if end_raw else None
    if start is None:
        start = 0.0
    return start, end


def _read_title_marker(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = [line.strip() for line in f if line.strip()]
        for line in reversed(lines):
            if line.upper() == "NA":
                continue
            return line
        return ""
    except OSError:
        return ""
    finally:
        _remove_file_quiet(path)


def _set_job_stage(job, stage):
    with _jobs_lock:
        job["progress"] = {"percent": None, "speed": "", "eta": "", "stage": stage}
        job["updated"] = time.time()


def _run_ffmpeg_job(job, args):
    """Запустить ffmpeg с возможностью отмены и вернуть (returncode, последняя ошибка)."""
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"] + list(args)
    popen_kwargs = (
        {"creationflags": SUBPROCESS_NO_WINDOW}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_tool_env(),
        **popen_kwargs,
    )
    with _jobs_lock:
        job["process"] = proc
    deadline = time.monotonic() + DOWNLOAD_TIMEOUT
    try:
        while proc.poll() is None:
            if job.get("cancelled"):
                _terminate_process(proc)
                break
            if time.monotonic() >= deadline:
                _terminate_process(proc)
                break
            time.sleep(0.2)
        try:
            _, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            _terminate_process(proc)
            _, err = proc.communicate()
    finally:
        with _jobs_lock:
            if job.get("process") is proc:
                job["process"] = None
    lines = [line.strip() for line in (err or "").splitlines() if line.strip()]
    return proc.returncode, (lines[-1] if lines else "")


def _run_trim_to(job, source, destination, start, end):
    _remove_file_quiet(destination)
    # -ss как выходная опция: при -c copy входной seek в WebM/Opus даёт неточную длительность
    args = ["-i", source]
    if start and start > 0:
        args += ["-ss", f"{start:.3f}"]
    if end is not None and end > start:
        args += ["-t", f"{end - start:.3f}"]
    args += ["-map", "0", "-c", "copy", destination]
    returncode, detail = _run_ffmpeg_job(job, args)
    if (
        returncode != 0
        or not os.path.isfile(destination)
        or os.path.getsize(destination) == 0
    ):
        _remove_file_quiet(destination)
        return False, detail or "ffmpeg trim failed"
    return True, ""


def _trim_media_file(job, source, start, end):
    base, ext = os.path.splitext(source)
    temp_path = f"{base}.trim{ext}"
    ok, detail = _run_trim_to(job, source, temp_path, start, end)
    if not ok:
        return False, detail
    try:
        os.replace(temp_path, source)
    except OSError as exc:
        _remove_file_quiet(temp_path)
        return False, str(exc)
    return True, ""


def _convert_audio_to_mp3(job, source, destination, thumbnail, title, embed_metadata):
    _remove_file_quiet(destination)
    args = ["-i", source]
    has_cover = bool(embed_metadata and thumbnail and os.path.isfile(thumbnail))
    if has_cover:
        args += ["-i", thumbnail, "-map", "0:a:0", "-map", "1:v:0", "-c:v", "copy",
                 "-disposition:v:0", "attached_pic", "-id3v2_version", "3",
                 "-metadata:s:v", "title=Album cover", "-metadata:s:v", "comment=Cover (front)"]
    else:
        args += ["-map", "0:a:0", "-vn"]
    args += ["-c:a", "libmp3lame", "-q:a", "0"]
    if embed_metadata and title:
        args += ["-metadata", f"title={title}"]
    args += ["-f", "mp3", destination]
    returncode, detail = _run_ffmpeg_job(job, args)
    if returncode != 0 or not os.path.isfile(destination) or os.path.getsize(destination) == 0:
        _remove_file_quiet(destination)
        return False, detail or "ffmpeg audio conversion failed"
    return True, ""


def _prepare_trimmed_youtube_audio(job_id, job, options, start, end):
    files = [
        f for f in glob.glob(os.path.join(DOWNLOAD_DIR, f"{job_id}.*"))
        if os.path.isfile(f) and ".part" not in os.path.basename(f)
    ]
    raw_candidates = [
        f for f in files
        if os.path.splitext(f)[1].lower() in _MEDIA_EXTS
    ]
    if not raw_candidates:
        return False, "Downloaded audio file was not found"
    raw = max(raw_candidates, key=os.path.getsize)
    ext = os.path.splitext(raw)[1]
    trimmed = os.path.join(DOWNLOAD_DIR, f"{job_id}.trimmed{ext}")
    output = os.path.join(DOWNLOAD_DIR, f"{job_id}.mp3")

    _set_job_stage(job, "Trimming...")
    ok, detail = _run_trim_to(job, raw, trimmed, start, end)
    if not ok:
        return False, f"Trim failed: {detail}" if detail else "Trim failed"
    if job.get("cancelled"):
        _remove_file_quiet(trimmed)
        return False, "Download cancelled"

    _set_job_stage(job, "Converting...")
    embed = bool(options.get("embed_metadata"))
    thumbnail = ""
    if embed:
        for candidate in files:
            if os.path.splitext(candidate)[1].lower() in (".jpg", ".jpeg", ".png", ".webp"):
                thumbnail = candidate
                break
    ok, detail = _convert_audio_to_mp3(job, trimmed, output, thumbnail, job.get("title"), embed)
    if not ok:
        _remove_file_quiet(trimmed)
        _remove_file_quiet(output)
        return False, f"Audio conversion failed: {detail}" if detail else "Audio conversion failed"
    _remove_file_quiet(raw)
    _remove_file_quiet(trimmed)
    return True, ""


_SUB_CLOCK_RE = re.compile(r"^(?:(\d{1,3}):)?(\d{1,2}):(\d{2})[.,](\d{1,3})$")
_ASS_CLOCK_RE = re.compile(r"^(\d+):(\d{2}):(\d{2})\.(\d{2})$")
_TIMING_LINE_RE = re.compile(r"^\s*(\S+)\s*-->\s*(\S+)(.*)$")


def _parse_sub_clock(token):
    match = _SUB_CLOCK_RE.fullmatch((token or "").strip())
    if not match:
        return None
    ms = int(match.group(4).ljust(3, "0")[:3])
    return (
        int(match.group(1) or 0) * 3600
        + int(match.group(2)) * 60
        + int(match.group(3))
        + ms / 1000.0
    )


def _format_sub_clock(seconds, sep=","):
    total_ms = max(0, int(round(seconds * 1000)))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    h, rem = divmod(total_s, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def _shift_srt_vtt_text(text, start, end, is_vtt=False):
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    duration = (end - start) if end is not None else None
    out_blocks = []
    index = 0
    changed = False
    for block in re.split(r"\n\s*\n", normalized):
        lines = block.split("\n")
        timing_idx = next((i for i, line in enumerate(lines) if "-->" in line), -1)
        if timing_idx < 0:
            out_blocks.append(block)
            continue
        match = _TIMING_LINE_RE.match(lines[timing_idx])
        if not match:
            out_blocks.append(block)
            continue
        cue_start = _parse_sub_clock(match.group(1))
        cue_end = _parse_sub_clock(match.group(2))
        if cue_start is None or cue_end is None:
            out_blocks.append(block)
            continue
        new_start = cue_start - start
        new_end = cue_end - start
        if duration is not None and new_start >= duration - 0.0005:
            changed = True
            continue
        if new_end <= 0.0005:
            changed = True
            continue
        new_start = max(0.0, new_start)
        if duration is not None:
            new_end = min(duration, new_end)
        if new_end <= new_start:
            changed = True
            continue
        sep = "," if "," in match.group(1) else "."
        new_timing = (
            f"{_format_sub_clock(new_start, sep)} --> "
            f"{_format_sub_clock(new_end, sep)}{match.group(3)}"
        )
        prefix = lines[:timing_idx]
        if prefix and prefix[-1].strip().isdigit():
            index += 1
            prefix = prefix[:-1] + [str(index)]
        out_blocks.append("\n".join(prefix + [new_timing] + lines[timing_idx + 1:]))
        changed = True
    if not changed:
        return text
    result = "\n\n".join(out_blocks).rstrip()
    return (result + "\n") if result else ""


def _parse_ass_clock(token):
    match = _ASS_CLOCK_RE.fullmatch((token or "").strip())
    if not match:
        return None
    return (
        int(match.group(1)) * 3600
        + int(match.group(2)) * 60
        + int(match.group(3))
        + int(match.group(4)) / 100.0
    )


def _format_ass_clock(seconds):
    total_cs = max(0, int(round(seconds * 100)))
    h = total_cs // 360000
    rem = total_cs % 360000
    m = rem // 6000
    rem %= 6000
    s = rem // 100
    cs = rem % 100
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _shift_ass_text(text, start, end):
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    duration = (end - start) if end is not None else None
    changed = False
    out_lines = []
    for line in normalized.split("\n"):
        stripped = line.lstrip()
        if not (stripped.startswith("Dialogue:") or stripped.startswith("Comment:")):
            out_lines.append(line)
            continue
        kind, rest = stripped.split(":", 1)
        fields = rest.split(",", 9)
        if len(fields) < 10:
            out_lines.append(line)
            continue
        cue_start = _parse_ass_clock(fields[1])
        cue_end = _parse_ass_clock(fields[2])
        if cue_start is None or cue_end is None:
            out_lines.append(line)
            continue
        new_start = cue_start - start
        new_end = cue_end - start
        if (duration is not None and new_start >= duration - 0.005) or new_end <= 0.005:
            changed = True
            continue
        new_start = max(0.0, new_start)
        if duration is not None:
            new_end = min(duration, new_end)
        if new_end <= new_start:
            changed = True
            continue
        fields[1] = _format_ass_clock(new_start)
        fields[2] = _format_ass_clock(new_end)
        indent = line[:len(line) - len(stripped)]
        out_lines.append(indent + kind + ":" + ",".join(fields))
        changed = True
    if not changed:
        return text
    result = "\n".join(out_lines).rstrip()
    return (result + "\n") if result else ""


def _shift_subtitle_file(path, start, end):
    if not start and end is None:
        return
    if end is not None and end <= start:
        return
    ext = os.path.splitext(path)[1].lower()
    if ext not in (".srt", ".vtt", ".ass", ".ssa"):
        return
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        if ext in (".srt", ".vtt"):
            updated = _shift_srt_vtt_text(text, start, end, ext == ".vtt")
        else:
            updated = _shift_ass_text(text, start, end)
        if updated != text:
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(updated)
    except OSError:
        pass


def _subtitle_to_txt(path):
    """Преобразовать SRT/VTT в чистый текст без таймкодов, тегов и дублей строк."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read()
    except OSError:
        return None
    lines = []
    recent = []
    skip_block = False
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            skip_block = False
            continue
        upper = s.upper()
        if not skip_block and (
            upper == "NOTE"
            or upper.startswith(("NOTE ", "NOTE\t"))
            or upper in ("STYLE", "REGION")
        ):
            skip_block = True
            continue
        if skip_block or s.isdigit() or "-->" in s:
            continue
        if upper.startswith("WEBVTT") or s.startswith(("Kind:", "Language:")):
            continue
        s = re.sub(r"<[^>]+>", "", s)
        s = re.sub(r"\{\\[^}]*\}", "", s)
        s = html.unescape(s).replace("\xa0", " ").strip()
        if not s:
            continue
        key = s.casefold()
        if key in recent[-2:]:
            continue
        recent.append(key)
        if len(recent) > 2:
            recent = recent[-2:]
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


def _allocate_parallel_connections(job_id, budget):
    """Выделить задаче долю общего бюджета соединений. Вызывать под _jobs_lock."""
    job = jobs.get(job_id)
    if not job:
        return 0
    budget = _bounded_int(budget, 4, 1, 6)
    if job.get("is_subs_only"):
        job["allocated_connections"] = 0
        return 1
    other_allocated = 0
    allocated_jobs = 0
    total_active = 1
    for other_id, other in jobs.items():
        if other_id == job_id or not isinstance(other, dict):
            continue
        if other.get("is_subs_only"):
            continue
        status = other.get("status")
        if status == "downloading":
            alloc = _bounded_int(other.get("allocated_connections", 0), 0, 0, 6)
            if alloc > 0:
                other_allocated += alloc
                allocated_jobs += 1
        if status in ("queued", "downloading"):
            total_active += 1
    target_concurrent = min(MAX_WORKERS, max(1, total_active))
    remaining_slots = max(1, target_concurrent - allocated_jobs)
    remaining_budget = max(0, budget - other_allocated)
    allocated = max(1, min(budget, (remaining_budget + remaining_slots - 1) // remaining_slots))
    job["allocated_connections"] = allocated
    return allocated


def run_download(job_id, url, format_choice, format_id, options=None):
    options = options or {}
    job = jobs.get(job_id)
    if not job:
        return
    is_subs_only = format_choice == "subs"
    with _jobs_lock:
        if job.get("cancelled"):
            job["error"] = "Download cancelled"
            job["status"] = "error"
            job["allocated_connections"] = 0
            job["updated"] = time.time()
            return
        job["status"] = "downloading"
        job["is_subs_only"] = is_subs_only
        job["updated"] = time.time()
        budget = _bounded_int(job.get("parallel_connections", YOUTUBE_CONNECTIONS), YOUTUBE_CONNECTIONS, 1, 6)
        _allocate_parallel_connections(job_id, budget)

    out_template = os.path.join(DOWNLOAD_DIR, f"{job_id}.%(ext)s")

    sub_format = (options.get("sub_format") or "srt").strip().lower()
    if sub_format not in ("srt", "vtt", "ass", "txt", "embed"):
        sub_format = "srt"
    sub_lang = (options.get("subtitle_lang") or "").strip()
    sub_kind = (options.get("subtitle_kind") or "").strip().lower()
    sidecar_subtitles = False
    section = None
    local_trim = False
    trim_start, trim_end = 0.0, None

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
            "--retries", "10",
            "--fragment-retries", "10",
            "--socket-timeout", "30",
            "--newline",
            "--progress-template", "download:CLIPDOCK_PROG:%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
        ]
        if HTTP_CHUNK_SIZE.lower() not in CHUNK_OFF_VALUES:
            cmd += ["--http-chunk-size", HTTP_CHUNK_SIZE]

        section = _build_section(options.get("start"), options.get("end"))
        local_trim = bool(section) and _is_youtube_url(url)
        if section:
            trim_start, trim_end = _trim_bounds(options)
            # На YouTube ffmpeg-загрузчик с открытым Range режется googlevideo,
            # поэтому качаем нативно (чанками) и обрезаем уже локальный файл.
            if not local_trim:
                cmd += ["--download-sections", section]

        if options.get("sponsorblock") and _is_youtube_url(url):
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
            if local_trim:
                # Сначала быстро качаем исходный аудиопоток, затем режем и конвертируем локально.
                cmd += ["-f", "bestaudio/best"]
                if options.get("embed_metadata"):
                    cmd += ["--write-thumbnail", "--convert-thumbnails", "jpg"]
            else:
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

    title_marker = os.path.join(DOWNLOAD_DIR, f"{job_id}.title")
    cmd += [
        "--print-to-file", "pre_process:%(title)s", title_marker,
        "-o", out_template, "--", url,
    ]

    try:
        returncode, output, timed_out = _run_download_cmd(job, cmd, options, is_subs_only)
        resolved_title = _read_title_marker(title_marker)
        if resolved_title and not str(job.get("title") or "").strip():
            job["title"] = resolved_title
        if job.get("cancelled"):
            _cancel_job_download(job_id, job)
            return
        if timed_out:
            _fail_job(job_id, job, "Download timed out")
            return
        if returncode != 0:
            only_sub_errors = bool(
                options.get("subtitles")
                and not is_subs_only
                and _is_only_subtitle_error(output)
            )
            if not only_sub_errors:
                _fail_job(job_id, job, _last_ytdlp_error("\n".join(output)))
                return

        if local_trim and format_choice == "audio":
            ok, error = _prepare_trimmed_youtube_audio(job_id, job, options, trim_start, trim_end)
            if job.get("cancelled"):
                _cancel_job_download(job_id, job)
                return
            if not ok:
                _fail_job(job_id, job, error)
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
                has_error = any(line.strip().startswith("ERROR:") for line in output)
                error = _last_ytdlp_error("\n".join(output)) if has_error else "No subtitles were downloaded"
                _fail_job(job_id, job, error)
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
            save_dir = job.get("save_dir", SAVE_DIR)
            safe_title = _preferred_filename_base(job, ext)
            safe_title = _fit_title_for_save(
                save_dir, safe_title, job_id, all_subs, len(all_subs) > 1
            )
            rest = os.path.basename(chosen)[len(job_id) + 1:]
            if safe_title:
                filename = f"{safe_title}.{rest}" if rest else f"{safe_title}{ext}"
            else:
                filename = os.path.basename(chosen)

            if job.get("cancelled"):
                _cancel_job_download(job_id, job)
                return

            target_dir = DOWNLOAD_DIR
            final_filename = filename
            saved = False
            folder_path = ""
            job["folder"] = ""
            if save_dir:
                try:
                    target_dir, folder_path = _prepare_save_target(
                        save_dir, safe_title, job_id, len(all_subs) > 1
                    )
                    dest = _unique_destination(target_dir, filename)
                    shutil.move(chosen, dest)
                    chosen = dest
                    final_filename = os.path.basename(dest)
                    saved = True
                    job["folder"] = folder_path
                except OSError:
                    saved = False
                    if folder_path:
                        try:
                            os.rmdir(folder_path)
                        except OSError:
                            pass
                    folder_path = ""
                    job["folder"] = ""
                    target_dir = DOWNLOAD_DIR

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

            _finish_job_result(
                job_id, job, chosen, final_filename, saved,
                saved_subtitles, saved_subtitle_paths,
            )
            return

        media_valid = [
            f for f in valid
            if os.path.splitext(f)[1].lower() not in _SUBTITLE_EXTS
        ]
        if not media_valid:
            has_error = any(line.strip().startswith("ERROR:") for line in output)
            error = _last_ytdlp_error("\n".join(output)) if has_error else "Download completed but no media file was found"
            _fail_job(job_id, job, error)
            return

        if format_choice == "audio":
            target = [f for f in media_valid if f.endswith(".mp3")]
        elif format_choice == "m4a":
            target = [f for f in media_valid if f.lower().endswith((".m4a", ".opus", ".webm", ".ogg", ".aac", ".mp3"))]
        else:
            target = [f for f in media_valid if f.endswith(".mp4")]
        chosen = target[0] if target else media_valid[0]

        if local_trim and format_choice != "audio":
            _set_job_stage(job, "Trimming...")
            ok, detail = _trim_media_file(job, chosen, trim_start, trim_end)
            if job.get("cancelled"):
                _cancel_job_download(job_id, job)
                return
            if not ok:
                _fail_job(job_id, job, f"Trim failed: {detail}" if detail else "Trim failed")
                return

        subtitle_files = []
        if sidecar_subtitles:
            for f in files:
                base = os.path.basename(f)
                ext_lower = os.path.splitext(base)[1].lower()
                if base.startswith(job_id + ".") and ext_lower in _SUBTITLE_EXTS:
                    subtitle_files.append(f)
            if section:
                for f in subtitle_files:
                    _shift_subtitle_file(f, trim_start, trim_end)
            if sub_format == "txt":
                converted_subs = []
                for f in subtitle_files:
                    conv = _subtitle_to_txt(f)
                    converted_subs.append(conv or f)
                subtitle_files = converted_subs

        ext = os.path.splitext(chosen)[1]
        save_dir = job.get("save_dir", SAVE_DIR)
        safe_title = _preferred_filename_base(job, ext)
        safe_title = _fit_title_for_save(
            save_dir, safe_title, job_id, [chosen] + subtitle_files, len(subtitle_files) > 0
        )
        filename = f"{safe_title}{ext}" if safe_title else os.path.basename(chosen)

        if job.get("cancelled"):
            _cancel_job_download(job_id, job)
            return

        target_dir = DOWNLOAD_DIR
        final_filename = filename
        saved = False
        folder_path = ""
        job["folder"] = ""
        if save_dir:
            try:
                target_dir, folder_path = _prepare_save_target(
                    save_dir, safe_title, job_id, len(subtitle_files) > 0
                )
                dest = _unique_destination(target_dir, filename)
                shutil.move(chosen, dest)
                chosen = dest
                final_filename = os.path.basename(dest)
                saved = True
                job["folder"] = folder_path
            except OSError:
                saved = False
                if folder_path:
                    try:
                        os.rmdir(folder_path)
                    except OSError:
                        pass
                folder_path = ""
                job["folder"] = ""
                target_dir = DOWNLOAD_DIR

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

        _finish_job_result(
            job_id, job, chosen, final_filename, saved,
            saved_subtitles, saved_subtitle_paths,
        )
        return
    except Exception as e:
        _fail_job(job_id, job, str(e))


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


_cleanup_lock = threading.Lock()
_cleanup_started = False


def _ensure_cleanup_loop():
    global _cleanup_started
    with _cleanup_lock:
        if _cleanup_started:
            return
        threading.Thread(
            target=_cleanup_loop,
            daemon=True,
            name="clipdock-cleanup",
        ).start()
        _cleanup_started = True


def _reveal_path(path):
    try:
        if os.name == "nt":
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
            return True
        if sys.platform == "darwin":
            opener = shutil.which("open") or "/usr/bin/open"
            subprocess.Popen([opener, "-R", os.path.normpath(path)])
            return True
        opener = shutil.which("xdg-open")
        if not opener:
            return False
        subprocess.Popen([opener, os.path.dirname(path)])
        return True
    except OSError:
        return False


def _track_file_transfer(response):
    global _active_file_transfers, _idle_since
    with _lifecycle_lock:
        _active_file_transfers += 1
        _idle_since = None
    released = threading.Event()

    def release_transfer():
        global _active_file_transfers
        if released.is_set():
            return
        released.set()
        with _lifecycle_lock:
            _active_file_transfers = max(0, _active_file_transfers - 1)

    response.call_on_close(release_transfer)
    return response


def _has_active_downloads():
    with _jobs_lock:
        return any(
            job.get("status") in ("queued", "downloading")
            for job in jobs.values()
        )


def _idle_shutdown_loop(server, stop_event):
    global _idle_since
    while not stop_event.wait(5):
        now = time.monotonic()
        should_stop = False
        with _lifecycle_lock:
            active_downloads = _has_active_downloads()
            stale_last_seen = None
            for tab_id, last_seen in list(_active_tabs.items()):
                if now - last_seen > TAB_HEARTBEAT_TTL:
                    _active_tabs.pop(tab_id, None)
                    if stale_last_seen is None or last_seen > stale_last_seen:
                        stale_last_seen = last_seen

            can_stop = (
                not _active_tabs
                and not active_downloads
                and _active_requests == 0
                and _active_file_transfers == 0
            )
            if can_stop:
                if _idle_since is None:
                    _idle_since = now
                    if stale_last_seen is not None:
                        # Вкладка без leave-сигнала уже молчала TTL, не ждём эту паузу повторно.
                        _idle_since = min(_idle_since, stale_last_seen)
                if now - _idle_since >= IDLE_SHUTDOWN_DELAY:
                    _shutdown_requested.set()
                    should_stop = True
            else:
                _idle_since = None

        if should_stop:
            stop_event.set()
            try:
                server.pull_trigger()
            except Exception:
                pass
            return


def _serve_waitress_with_idle_shutdown(server):
    stop_event = threading.Event()
    threading.Thread(
        target=_idle_shutdown_loop,
        args=(server, stop_event),
        daemon=True,
        name="clipdock-idle-shutdown",
    ).start()
    try:
        while not stop_event.is_set() and server._map:
            server.asyncore.loop(
                timeout=server.adj.asyncore_loop_timeout,
                map=server._map,
                use_poll=server.adj.asyncore_use_poll,
                count=1,
            )
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        _shutdown_requested.set()
        try:
            server.task_dispatcher.shutdown(timeout=5)
        finally:
            server.asyncore.close_all(server._map, ignore_all=True)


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
    vcodec = str(fmt.get("vcodec") or "none").lower()
    protocol = str(fmt.get("protocol") or "").split("+")[0].lower()
    is_h264 = vcodec.startswith("avc") or "h264" in vcodec
    codec_pref = 1 if (height <= 1080 and is_h264) else 0
    is_direct_http = 1 if protocol in ("http", "https") else 0
    return (codec_pref, is_direct_http, fmt.get("tbr") or 0)


@app.route("/")
def index():
    return render_template("index.html", in_docker=IN_DOCKER)


@app.route("/api/health")
def health_check():
    status = "stopping" if _shutdown_requested.is_set() else "ready"
    return jsonify({"status": status})


@app.route("/api/presence/<tab_id>", methods=["POST"])
def register_tab_presence(tab_id):
    if not _TAB_ID_RE.fullmatch(tab_id):
        return jsonify({"error": "Invalid tab identifier"}), 400
    if _shutdown_requested.is_set():
        return jsonify({"error": "ClipDock is shutting down"}), 503
    now = time.monotonic()
    with _lifecycle_lock:
        stale_tabs = [
            stale_id for stale_id, last_seen in _active_tabs.items()
            if now - last_seen > TAB_HEARTBEAT_TTL
        ]
        for stale_id in stale_tabs:
            _active_tabs.pop(stale_id, None)
        _active_tabs[tab_id] = now
    return jsonify({"ok": True})


@app.route("/api/presence/<tab_id>/leave", methods=["POST"])
def unregister_tab_presence(tab_id):
    if not _TAB_ID_RE.fullmatch(tab_id):
        return jsonify({"error": "Invalid tab identifier"}), 400
    with _lifecycle_lock:
        _active_tabs.pop(tab_id, None)
    return jsonify({"ok": True})


@app.errorhandler(413)
def request_too_large(_error):
    return jsonify({"error": "Cookies files must be 3 MB or smaller"}), 413


def _settings_payload():
    with _settings_lock:
        profiles = {}
        for raw_domain in APP_SETTINGS.get("cookie_profiles", {}):
            domain = _normalize_cookie_domain(raw_domain)
            if domain:
                profiles[domain] = True
        save_dir = SAVE_DIR
        retries = DOWNLOAD_RETRIES
        parallel_connections = YOUTUBE_CONNECTIONS
        use_browser_cookies = APP_SETTINGS.get("use_browser_cookies", True)
    if os.path.isfile(LEGACY_COOKIES_FILE):
        profiles.setdefault("youtube.com", True)
    cookies = []
    for domain in sorted(profiles):
        path = _cookie_file_for_domain(domain)
        legacy = domain == "youtube.com" and os.path.isfile(LEGACY_COOKIES_FILE)
        cookies.append({
            "domain": domain,
            "configured": os.path.isfile(path) or legacy,
        })
    return {
        "save_dir": save_dir,
        "download_retries": retries,
        "parallel_connections": parallel_connections,
        "use_browser_cookies": use_browser_cookies,
        "cookies": cookies,
    }


@app.route("/api/settings", methods=["GET"])
def get_settings():
    return jsonify(_settings_payload())


@app.route("/api/settings", methods=["POST"])
def update_settings():
    global SAVE_DIR, DOWNLOAD_RETRIES, YOUTUBE_CONNECTIONS
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Settings must be sent as a JSON object"}), 400
    raw_save_dir = "" if IN_DOCKER else data.get("save_dir", SAVE_DIR)
    if not isinstance(raw_save_dir, str) or len(raw_save_dir) > 1024:
        return jsonify({"error": "Invalid save folder"}), 400
    save_dir = os.path.expanduser(os.path.expandvars(raw_save_dir.strip()))
    if save_dir and not os.path.isabs(save_dir):
        return jsonify({"error": "Enter an absolute folder path"}), 400
    if save_dir:
        try:
            os.makedirs(save_dir, exist_ok=True)
            if not os.path.isdir(save_dir):
                raise OSError("Path is not a folder")
            probe = os.path.join(save_dir, f".clipdock-write-test-{uuid.uuid4().hex}")
            try:
                with open(probe, "wb"):
                    pass
            finally:
                try:
                    os.remove(probe)
                except OSError:
                    pass
        except OSError as e:
            return jsonify({"error": f"Cannot use this folder: {e}"}), 400

    raw_retries = data.get("download_retries", DOWNLOAD_RETRIES)
    if isinstance(raw_retries, bool):
        return jsonify({"error": "Retries must be a number from 0 to 10"}), 400
    try:
        retries = int(raw_retries)
    except (TypeError, ValueError):
        return jsonify({"error": "Retries must be a number from 0 to 10"}), 400
    if retries < 0 or retries > 10:
        return jsonify({"error": "Retries must be a number from 0 to 10"}), 400
    raw_parallel = data.get("parallel_connections", YOUTUBE_CONNECTIONS)
    if isinstance(raw_parallel, bool):
        return jsonify({"error": "Parallel connections must be a number from 1 to 6"}), 400
    try:
        parallel_connections = int(raw_parallel)
    except (TypeError, ValueError):
        return jsonify({"error": "Parallel connections must be a number from 1 to 6"}), 400
    if parallel_connections < 1 or parallel_connections > 6:
        return jsonify({"error": "Parallel connections must be a number from 1 to 6"}), 400
    use_browser_cookies = data.get(
        "use_browser_cookies",
        APP_SETTINGS.get("use_browser_cookies", True),
    )
    if not isinstance(use_browser_cookies, bool):
        return jsonify({"error": "Browser cookies setting must be true or false"}), 400

    with _settings_lock:
        previous = dict(APP_SETTINGS)
        APP_SETTINGS["save_dir"] = save_dir
        APP_SETTINGS["download_retries"] = retries
        APP_SETTINGS["parallel_connections"] = parallel_connections
        APP_SETTINGS["use_browser_cookies"] = use_browser_cookies
        if not _write_settings_locked():
            APP_SETTINGS.clear()
            APP_SETTINGS.update(previous)
            return jsonify({"error": "Could not save settings"}), 500
        SAVE_DIR = save_dir
        DOWNLOAD_RETRIES = retries
        YOUTUBE_CONNECTIONS = parallel_connections
    _clear_info_cache()
    return jsonify(_settings_payload())


@app.route("/api/settings/cookies", methods=["POST"])
def upload_cookie_profile():
    domain = _normalize_cookie_domain(request.form.get("domain", ""))
    upload = request.files.get("file")
    if not domain:
        return jsonify({"error": "Enter a valid website domain, such as youtube.com"}), 400
    if not upload or not upload.filename:
        return jsonify({"error": "Choose a cookies.txt file"}), 400
    content = upload.stream.read(3 * 1024 * 1024 + 1)
    if len(content) > 3 * 1024 * 1024:
        return jsonify({"error": "Cookies file is larger than 3 MB"}), 413
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return jsonify({"error": "Cookies file must be a Netscape-format text file"}), 400
    header_ok = any(
        "netscape http cookie file" in line.lower() or "http cookie file" in line.lower()
        for line in text.splitlines()[:10]
    )
    cookie_rows = [
        line for line in text.splitlines()
        if (line.startswith("#HttpOnly_") or (line and not line.startswith("#")))
        and len(line.split("\t")) >= 7
    ]
    if not header_ok or not cookie_rows:
        return jsonify({"error": "This does not look like a Netscape cookies.txt export"}), 400
    if not _cookie_rows_match_domain(cookie_rows, domain):
        return jsonify({"error": f"No cookies for {domain} were found in this file"}), 400

    normalized_content = text.encode("utf-8")
    with _settings_lock:
        try:
            os.makedirs(COOKIE_DIR, exist_ok=True)
            target = _cookie_file_for_domain(domain)
            temp = target + "." + uuid.uuid4().hex + ".tmp"
            with open(temp, "wb") as f:
                f.write(normalized_content)
            try:
                os.chmod(temp, 0o600)
            except OSError:
                pass
        except OSError:
            try:
                if "temp" in locals() and os.path.exists(temp):
                    os.remove(temp)
            except OSError:
                pass
            return jsonify({"error": "Could not store the cookies file"}), 500

        profiles = APP_SETTINGS.setdefault("cookie_profiles", {})
        had_profile = domain in profiles
        previous_profile = profiles.get(domain)
        profiles[domain] = True
        if not _write_settings_locked():
            try:
                if had_profile:
                    profiles[domain] = previous_profile
                else:
                    profiles.pop(domain, None)
                os.remove(temp)
            except OSError:
                pass
            return jsonify({"error": "Could not save cookie settings"}), 500
        try:
            os.replace(temp, target)
        except OSError:
            if had_profile:
                profiles[domain] = previous_profile
            else:
                profiles.pop(domain, None)
            _write_settings_locked()
            try:
                os.remove(temp)
            except OSError:
                pass
            return jsonify({"error": "Could not store the cookies file"}), 500
        _clear_info_cache()
    return jsonify(_settings_payload())


@app.route("/api/settings/cookies/<domain>", methods=["DELETE"])
def delete_cookie_profile(domain):
    domain = _normalize_cookie_domain(domain)
    if not domain:
        return jsonify({"error": "Invalid website domain"}), 400
    with _settings_lock:
        paths = [_cookie_file_for_domain(domain)]
        if domain == "youtube.com":
            paths.append(LEGACY_COOKIES_FILE)
        for path in paths:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError:
                return jsonify({"error": "Could not remove the cookies file"}), 500
        profiles = APP_SETTINGS.get("cookie_profiles", {})
        if domain in profiles:
            previous_profile = profiles.pop(domain)
            if not _write_settings_locked():
                profiles[domain] = previous_profile
                return jsonify({"error": "Could not save cookie settings"}), 500
        _clear_info_cache()
    return jsonify(_settings_payload())


@app.route("/api/settings/cookies", methods=["DELETE"])
def delete_all_cookie_profiles():
    with _settings_lock:
        failed = False
        listing_failed = False
        try:
            if os.path.isdir(COOKIE_DIR):
                for name in os.listdir(COOKIE_DIR):
                    path = os.path.join(COOKIE_DIR, name)
                    if os.path.isfile(path):
                        try:
                            os.remove(path)
                        except FileNotFoundError:
                            pass
                        except OSError:
                            failed = True
        except OSError:
            failed = True
            listing_failed = True
        try:
            os.remove(LEGACY_COOKIES_FILE)
        except FileNotFoundError:
            pass
        except OSError:
            failed = True

        if listing_failed:
            _clear_info_cache()
            return jsonify({"error": "Could not remove all cookies files"}), 500

        previous_profiles = dict(APP_SETTINGS.get("cookie_profiles", {}))
        remaining_profiles = {}
        for domain, value in previous_profiles.items():
            if os.path.exists(_cookie_file_for_domain(domain)):
                remaining_profiles[domain] = value
        if os.path.exists(LEGACY_COOKIES_FILE) and "youtube.com" in previous_profiles:
            remaining_profiles["youtube.com"] = previous_profiles["youtube.com"]
        APP_SETTINGS["cookie_profiles"] = remaining_profiles
        if not _write_settings_locked():
            APP_SETTINGS["cookie_profiles"] = previous_profiles
            _clear_info_cache()
            return jsonify({"error": "Could not save cookie settings"}), 500
        _clear_info_cache()
        if failed:
            return jsonify({"error": "Could not remove all cookies files"}), 500
    return jsonify(_settings_payload())


def _string_field(data, key, default=""):
    value = data.get(key, default)
    return value.strip() if isinstance(value, str) else default


def _is_http_url(url):
    if not isinstance(url, str) or not url:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(parts.netloc)


@app.route("/api/info", methods=["POST"])
def get_info():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    url = _string_field(data, "url")
    if not url:
        return jsonify({"error": "No URL provided"}), 400
    if not _is_http_url(url):
        return jsonify({"error": "URL must start with http:// or https://"}), 400

    cached = _cache_get(url)
    if cached is not None:
        return jsonify(cached)

    cmd = ["--no-playlist", "-j", "--", url]
    try:
        result = _run_ytdlp(cmd, timeout=60, url=url)
        if result.returncode != 0:
            return jsonify({"error": _last_ytdlp_error(result.stderr)}), 400

        info = parse_ytdlp_json(result.stdout)

        # Build quality options — keep best format per resolution.
        # H.264 preferred only up to 1080p (YouTube has no H.264 above that).
        best_by_height = {}
        for f in info.get("formats") or []:
            if not isinstance(f, dict):
                continue
            height = f.get("height")
            vcodec = str(f.get("vcodec") or "none").lower()
            if height and vcodec != "none" and f.get("format_id"):
                existing = best_by_height.get(height)
                if existing is None or _format_rank(f) > _format_rank(existing):
                    best_by_height[height] = f

        formats = []
        for height, f in best_by_height.items():
            formats.append({
                "id": f.get("format_id"),
                "label": f"{height}p",
                "height": height,
                "vcodec": f.get("vcodec") or "",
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
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    url = _string_field(data, "url")
    if not url:
        return jsonify({"error": "No URL provided"}), 400
    if not _is_http_url(url):
        return jsonify({"error": "URL must start with http:// or https://"}), 400

    cmd = ["--flat-playlist", "--playlist-end", "100", "-J", "--", url]
    try:
        result = _run_ytdlp(cmd, timeout=60, url=url)
        if result.returncode != 0:
            return jsonify({"error": _last_ytdlp_error(result.stderr)}), 400

        info = json.loads(result.stdout)
        entries = info.get("entries") or []
        urls = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            candidate = entry.get("webpage_url") or entry.get("url")
            if _is_http_url(candidate):
                urls.append(candidate)
            if len(urls) >= 100:
                break
        return jsonify({"urls": urls})
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timed out fetching playlist info"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/download", methods=["POST"])
def start_download():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    url = _string_field(data, "url")
    format_choice = data.get("format", "video")
    if not isinstance(format_choice, str) or format_choice not in ("video", "audio", "m4a", "subs"):
        format_choice = "video"
    format_id = data.get("format_id")
    format_id = format_id.strip() if isinstance(format_id, str) and format_id.strip() else None
    title = _string_field(data, "title")
    custom_filename = _string_field(data, "filename")
    if custom_filename and not _safe_filename_base(custom_filename):
        return jsonify({"error": "Invalid file name"}), 400
    options = {
        "start": _string_field(data, "start"),
        "end": _string_field(data, "end"),
        "sponsorblock": bool(data.get("sponsorblock")),
        "embed_metadata": bool(data.get("embed_metadata")),
        "subtitles": bool(data.get("subtitles")),
        "sub_format": _string_field(data, "sub_format", "srt").lower() or "srt",
        "subtitle_lang": _string_field(data, "subtitle_lang"),
        "subtitle_kind": _string_field(data, "subtitle_kind").lower(),
    }

    if not url:
        return jsonify({"error": "No URL provided"}), 400
    if not _is_http_url(url):
        return jsonify({"error": "URL must start with http:// or https://"}), 400
    start_value = _parse_timestamp(options["start"]) if options["start"] else None
    end_value = _parse_timestamp(options["end"]) if options["end"] else None
    if options["start"] and start_value is None:
        return jsonify({"error": "Invalid trim start time"}), 400
    if options["end"] and end_value is None:
        return jsonify({"error": "Invalid trim end time"}), 400
    if end_value is not None and end_value <= 0:
        return jsonify({"error": "Trim end must be greater than zero"}), 400
    if start_value is not None and end_value is not None and start_value >= end_value:
        return jsonify({"error": "Trim start must be before trim end"}), 400

    with _settings_lock:
        save_dir = SAVE_DIR
        download_retries = DOWNLOAD_RETRIES
        parallel_connections = YOUTUBE_CONNECTIONS

    job_id = uuid.uuid4().hex[:10]
    now = time.time()
    job = {
        "id": job_id,
        "status": "queued",
        "url": url,
        "title": title,
        "custom_filename": custom_filename,
        "save_dir": save_dir,
        "download_retries": download_retries,
        "parallel_connections": parallel_connections,
        "allocated_connections": 0,
        "is_subs_only": format_choice == "subs",
        "folder": "",
        "subtitle_paths": [],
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


@app.route("/api/jobs")
def list_active_jobs():
    with _jobs_lock:
        records = sorted(
            (
                (job.get("created", 0), job_id, job)
                for job_id, job in jobs.items()
                if job.get("status") in ("queued", "downloading")
            ),
            key=lambda item: item[0],
        )
        active = [
            {
                "job_id": job_id,
                "status": job.get("status"),
                "url": job.get("url", ""),
                "title": job.get("title", ""),
                "progress": job.get("progress") or {"percent": None, "speed": "", "eta": ""},
            }
            for _, job_id, job in records
        ]
    return jsonify({"jobs": active})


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
            job["allocated_connections"] = 0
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
    return _track_file_transfer(send_file(file_path, as_attachment=True, download_name=filename))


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
    return _track_file_transfer(send_file(path, as_attachment=True, download_name=name))


@app.route("/api/reveal/<job_id>", methods=["POST"])
def reveal_file(job_id):
    with _jobs_lock:
        job = jobs.get(job_id)
        if not job or job["status"] != "done":
            return jsonify({"error": "File not ready"}), 404
        file_path = job.get("file")
    if not file_path or not os.path.isfile(file_path):
        return jsonify({"error": "File not found"}), 404
    if not _reveal_path(file_path):
        return jsonify({"error": "Open in folder is not available in this environment"}), 501
    return jsonify({"ok": True})


@app.route("/api/history")
def get_history():
    with _history_lock:
        kept = []
        changed = False
        for entry in HISTORY:
            media_path = entry.get("path") or ""
            has_media = bool(media_path and os.path.isfile(media_path))
            existing_subs = _history_existing_subtitles(entry)
            if not has_media and not existing_subs:
                changed = True
                continue
            kept.append((dict(entry), has_media, existing_subs))
        if changed:
            HISTORY[:] = [entry for entry, _has_media, _subs in kept]
            _save_history_locked()
    result = []
    for entry, has_media, existing_subtitles in reversed(kept):
        media_path = entry.get("path") or ""
        media_ext = os.path.splitext(media_path)[1].lstrip(".").upper() if has_media else ""
        subtitle_names = [os.path.basename(path) for path in existing_subtitles]
        subtitle_exts = sorted({
            ext for ext in (
                os.path.splitext(path)[1].lstrip(".").upper() for path in existing_subtitles
            ) if ext
        })
        result.append({
            "id": entry.get("id"),
            "url": entry.get("url", ""),
            "title": entry.get("title", ""),
            "filename": entry.get("filename", ""),
            "saved": bool(entry.get("saved")),
            "finished_at": entry.get("finished_at"),
            "has_media": has_media,
            "media_ext": media_ext,
            "subtitles": subtitle_names,
            "subtitle_exts": subtitle_exts,
            "exists": bool(has_media or existing_subtitles),
        })
    return jsonify(result)


_HISTORY_CLEAR_RANGES = {
    "1h": 3600,
    "24h": 24 * 3600,
    "7d": 7 * 24 * 3600,
    "30d": 30 * 24 * 3600,
}


@app.route("/api/history", methods=["DELETE"])
def delete_history():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid request body"}), 400
    has_range = "range" in data
    has_ids = "ids" in data
    if has_range == has_ids:
        return jsonify({"error": "Provide either range or ids"}), 400

    if has_range:
        range_name = data.get("range")
        if not isinstance(range_name, str):
            return jsonify({"error": "Invalid range"}), 400
        if range_name != "all" and range_name not in _HISTORY_CLEAR_RANGES:
            return jsonify({"error": "Invalid range"}), 400
        with _history_lock:
            if range_name == "all":
                removed = len(HISTORY)
                HISTORY.clear()
            else:
                cutoff = time.time() - _HISTORY_CLEAR_RANGES[range_name]
                kept = []
                for entry in HISTORY:
                    try:
                        finished_at = float(entry.get("finished_at"))
                    except (TypeError, ValueError):
                        kept.append(entry)
                        continue
                    if finished_at >= cutoff:
                        continue
                    kept.append(entry)
                removed = len(HISTORY) - len(kept)
                HISTORY[:] = kept
            _save_history_locked()
            remaining = len(HISTORY)
        return jsonify({"ok": True, "removed": removed, "remaining": remaining})

    ids = data.get("ids")
    if not isinstance(ids, list) or not ids:
        return jsonify({"error": "Invalid ids"}), 400
    if any(not isinstance(entry_id, str) or not entry_id.strip() for entry_id in ids):
        return jsonify({"error": "Invalid ids"}), 400
    wanted = set(ids)
    with _history_lock:
        kept = [entry for entry in HISTORY if entry.get("id") not in wanted]
        removed = len(HISTORY) - len(kept)
        HISTORY[:] = kept
        _save_history_locked()
        remaining = len(HISTORY)
    return jsonify({"ok": True, "removed": removed, "remaining": remaining})


@app.route("/api/history/reveal/<entry_id>", methods=["POST"])
def reveal_history_file(entry_id):
    entry = _find_history(entry_id)
    target = _history_first_existing_file(entry)
    if not target:
        return jsonify({"error": "File not found"}), 404
    if not _reveal_path(target):
        return jsonify({"error": "Open in folder is not available in this environment"}), 501
    return jsonify({"ok": True})


@app.route("/api/history/file/<entry_id>")
def history_file(entry_id):
    entry = _find_history(entry_id)
    target = _history_first_existing_file(entry)
    if not target:
        return jsonify({"error": "File not found"}), 404
    media_path = entry.get("path") or ""
    if target == media_path:
        download_name = entry.get("filename") or os.path.basename(target)
    else:
        download_name = os.path.basename(target)
    return _track_file_transfer(
        send_file(
            target,
            as_attachment=True,
            download_name=download_name,
        )
    )


YTDLP_DOWNLOAD_URL = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe"
DENO_DOWNLOAD_URL = "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-pc-windows-msvc.zip"
FFMPEG_DOWNLOAD_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"


def _launcher_log(message):
    try:
        os.makedirs(APP_DATA_DIR, exist_ok=True)
        path = os.path.join(APP_DATA_DIR, "launcher.log")
        try:
            if os.path.isfile(path) and os.path.getsize(path) > 2 * 1024 * 1024:
                old = path + ".old"
                if os.path.exists(old):
                    os.remove(old)
                os.replace(path, old)
        except OSError:
            pass
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except OSError:
        pass


def _show_message(message, error=True):
    if os.name == "nt":
        try:
            import ctypes
            flags = 0x10 if error else 0x40
            ctypes.windll.user32.MessageBoxW(0, str(message), "ClipDock", flags)
            return
        except Exception:
            pass
    stream = sys.stderr if error else sys.stdout
    if stream is not None:
        try:
            print(message, file=stream)
        except Exception:
            pass


def _download_url(url, destination, timeout=120):
    tmp = destination + ".tmp"
    last_error = None
    for attempt in range(3):
        try:
            request_obj = urllib.request.Request(url, headers={"User-Agent": "ClipDock/1.0"})
            with urllib.request.urlopen(request_obj, timeout=timeout) as response, open(tmp, "wb") as output:
                shutil.copyfileobj(response, output)
            if os.path.getsize(tmp) == 0:
                raise OSError("empty response")
            os.replace(tmp, destination)
            return
        except Exception as exc:
            last_error = exc
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            if attempt < 2:
                time.sleep(1.5)
    raise RuntimeError(f"download failed: {last_error}")


def _download_zip_entries(url, entries, timeout=300):
    tmp_zip = os.path.join(TOOLS_DIR, f".download-{uuid.uuid4().hex}.zip.tmp")
    cleanup_paths = [tmp_zip]
    extracted = []
    try:
        _download_url(url, tmp_zip, timeout=timeout)
        with zipfile.ZipFile(tmp_zip) as archive:
            names = archive.namelist()
            for destination, predicate in entries:
                member = next((name for name in names if predicate(name)), None)
                if not member:
                    raise RuntimeError(f"file not found in archive: {os.path.basename(destination)}")
                tmp_out = destination + "." + uuid.uuid4().hex + ".tmp"
                cleanup_paths.append(tmp_out)
                with archive.open(member) as source, open(tmp_out, "wb") as output:
                    shutil.copyfileobj(source, output)
                if os.path.getsize(tmp_out) == 0:
                    raise RuntimeError(f"empty file in archive: {os.path.basename(destination)}")
                extracted.append((tmp_out, destination))
        for tmp_out, destination in extracted:
            os.replace(tmp_out, destination)
    finally:
        for path in cleanup_paths:
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass


def _ensure_frozen_tools():
    if not FROZEN:
        return
    os.makedirs(TOOLS_DIR, exist_ok=True)
    stamp = os.path.join(APP_DATA_DIR, "yt-dlp-update.stamp")
    ytdlp = os.path.join(TOOLS_DIR, "yt-dlp.exe")
    if not os.path.isfile(ytdlp):
        _launcher_log("Downloading yt-dlp.exe...")
        _download_url(YTDLP_DOWNLOAD_URL, ytdlp)
        try:
            with open(stamp, "w", encoding="utf-8") as handle:
                handle.write(time.strftime("%Y-%m-%d %H:%M:%S"))
        except OSError:
            pass
    deno = os.path.join(TOOLS_DIR, "deno.exe")
    if not os.path.isfile(deno) and not shutil.which("deno"):
        try:
            _launcher_log("Downloading deno.exe...")
            _download_zip_entries(
                DENO_DOWNLOAD_URL,
                [(deno, lambda name: name.replace("\\", "/").lower().endswith("/deno.exe") or name.lower() == "deno.exe")],
            )
        except Exception as exc:
            _launcher_log(f"Could not download deno.exe: {exc}")
    ffmpeg = os.path.join(TOOLS_DIR, "ffmpeg.exe")
    ffprobe = os.path.join(TOOLS_DIR, "ffprobe.exe")

    def matches_ffmpeg(name):
        normalized = name.replace("\\", "/").lower()
        return normalized.endswith("/ffmpeg.exe") or normalized == "ffmpeg.exe"

    def matches_ffprobe(name):
        normalized = name.replace("\\", "/").lower()
        return normalized.endswith("/ffprobe.exe") or normalized == "ffprobe.exe"

    if (not os.path.isfile(ffmpeg) or not os.path.isfile(ffprobe)) and not (
        shutil.which("ffmpeg") and shutil.which("ffprobe")
    ):
        try:
            _launcher_log("Downloading ffmpeg.exe and ffprobe.exe...")
            _download_zip_entries(
                FFMPEG_DOWNLOAD_URL,
                [(ffmpeg, matches_ffmpeg), (ffprobe, matches_ffprobe)],
            )
        except Exception as exc:
            _launcher_log(f"Could not download ffmpeg/ffprobe: {exc}")
    global DENO_PATH
    DENO_PATH = _find_deno()


def _maybe_update_ytdlp():
    if not FROZEN:
        return
    if os.environ.get("CLIPDOCK_NO_UPDATE", "").strip().lower() in ("1", "true", "yes", "on"):
        return
    stamp = os.path.join(APP_DATA_DIR, "yt-dlp-update.stamp")
    try:
        if os.path.isfile(stamp) and time.time() - os.path.getmtime(stamp) < 86400:
            return
    except OSError:
        pass
    exe = _find_ytdlp_exe()
    if not exe:
        return
    try:
        _launcher_log("Updating yt-dlp.exe...")
        result = subprocess.run(
            [exe, "-U"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            env=_tool_env(),
            creationflags=SUBPROCESS_NO_WINDOW,
        )
        if result.returncode == 0:
            try:
                with open(stamp, "w", encoding="utf-8") as handle:
                    handle.write(time.strftime("%Y-%m-%d %H:%M:%S"))
            except OSError:
                pass
            _launcher_log("yt-dlp updated.")
        else:
            detail = (result.stderr or result.stdout or "").strip()[-300:]
            _launcher_log(f"yt-dlp update failed: {detail}")
    except Exception as exc:
        _launcher_log(f"yt-dlp update error: {exc}")


def _local_url(host, port):
    display_host = host if host not in ("", "0.0.0.0", "::") else "127.0.0.1"
    if ":" in display_host and not display_host.startswith("["):
        display_host = f"[{display_host}]"
    return f"http://{display_host}:{port}"


_LOCAL_HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _health_status(url):
    try:
        with _LOCAL_HTTP_OPENER.open(url + "/api/health", timeout=1.5) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return str(payload.get("status") or "")
    except Exception:
        return ""


def _health_ready(url):
    return _health_status(url) == "ready"


def _open_browser(url):
    if os.environ.get("CLIPDOCK_NO_BROWSER", "").strip().lower() in ("1", "true", "yes", "on"):
        return
    browser = os.environ.get("CLIPDOCK_BROWSER", "").strip()
    if browser:
        try:
            subprocess.Popen([browser, url])
            return
        except OSError as exc:
            _launcher_log(f"Could not open CLIPDOCK_BROWSER '{browser}': {exc}")
    webbrowser.open(url)


def _run_frozen_launcher():
    port = int(os.environ.get("PORT", "8899"))
    host = os.environ.get("HOST", "127.0.0.1")
    url = _local_url(host, port)
    no_browser = os.environ.get("CLIPDOCK_NO_BROWSER", "").strip().lower() in ("1", "true", "yes", "on")
    mutex = None
    kernel32 = None
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        wait_deadline = time.monotonic() + 300
        while True:
            mutex = kernel32.CreateMutexW(None, False, "Local\\ClipDock-Exe")
            if not mutex:
                _launcher_log("CreateMutexW failed; continuing without single-instance guard.")
                break
            if ctypes.get_last_error() != 183:
                break
            kernel32.CloseHandle(mutex)
            mutex = None
            if _health_status(url) == "ready":
                if not no_browser:
                    _open_browser(url)
                return 0
            if time.monotonic() >= wait_deadline:
                _launcher_log("Another ClipDock instance is still starting; gave up after 300 seconds.")
                return 1
            time.sleep(0.5)
    try:
        status = _health_status(url)
        if status == "ready":
            if not no_browser:
                _open_browser(url)
            return 0
        if status == "stopping":
            for _ in range(120):
                time.sleep(0.5)
                status = _health_status(url)
                if status == "":
                    break
                if status == "ready":
                    if not no_browser:
                        _open_browser(url)
                    return 0
        try:
            _ensure_frozen_tools()
        except Exception as exc:
            _launcher_log(f"Tool setup failed: {exc}")
            _show_message(
                f"Не удалось подготовить инструменты ClipDock:\n{exc}\n\n"
                f"Подробности: {os.path.join(APP_DATA_DIR, 'launcher.log')}"
            )
            return 1
        _maybe_update_ytdlp()
        try:
            from waitress.server import create_server
        except ImportError:
            create_server = None
        if not create_server:
            _show_message("В сборке ClipDock отсутствует waitress. Переустановите приложение.")
            return 1
        try:
            server = create_server(app, host=host, port=port, threads=8)
        except Exception as exc:
            _launcher_log(f"Server start failed on {host}:{port}: {exc}")
            _show_message(
                f"Не удалось запустить сервер ClipDock на {host}:{port}:\n{exc}\n\n"
                "Возможно, порт уже занят другой программой."
            )
            return 1

        def open_browser_when_ready():
            for _ in range(120):
                if _health_ready(url):
                    if not no_browser:
                        _open_browser(url)
                    return
                time.sleep(0.5)

        threading.Thread(target=open_browser_when_ready, daemon=True, name="clipdock-open-browser").start()
        auto_shutdown = os.environ.get("CLIPDOCK_AUTO_SHUTDOWN", "1")
        try:
            if auto_shutdown.strip().lower() in ("1", "true", "yes", "on"):
                _serve_waitress_with_idle_shutdown(server)
            else:
                server.run()
        except Exception as exc:
            _launcher_log(f"Server runtime error: {exc}")
            _show_message(
                f"Сервер ClipDock завершился с ошибкой:\n{exc}\n\n"
                f"Подробности: {os.path.join(APP_DATA_DIR, 'launcher.log')}"
            )
            return 1
        return 0
    finally:
        if mutex and kernel32:
            try:
                kernel32.CloseHandle(mutex)
            except Exception:
                pass


_ensure_cleanup_loop()


if __name__ == "__main__":
    if FROZEN:
        raise SystemExit(_run_frozen_launcher())
    port = int(os.environ.get("PORT", 8899))
    host = os.environ.get("HOST", "127.0.0.1")
    try:
        from waitress.server import create_server
    except ImportError:
        create_server = None
    if create_server:
        server = create_server(app, host=host, port=port, threads=8)
        if os.environ.get("CLIPDOCK_AUTO_SHUTDOWN", "").strip().lower() in ("1", "true", "yes", "on"):
            _serve_waitress_with_idle_shutdown(server)
        else:
            server.run()
    else:
        app.run(host=host, port=port, threaded=True)
