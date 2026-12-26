"""Load ClipDock's Range downloader plugin and wire it into yt-dlp.

yt-dlp 2026.12.12 supports plugin namespaces for extractors and
postprocessors only, and validates --downloader names before plugins are
loaded. This extractor-namespace bootstrap loads the downloader plugin from
yt_dlp_plugins/downloader/clipdock_range.py and registers it in yt-dlp's
downloader selection after options are parsed.
"""

import importlib
import importlib.util
from pathlib import Path

_BOOTSTRAPPED = False


def _load_downloader():
    path = Path(__file__).resolve().parent.parent / 'downloader' / 'clipdock_range.py'
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location('_clipdock_range_downloader', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _install():
    global _BOOTSTRAPPED
    if _BOOTSTRAPPED:
        return
    try:
        module = _load_downloader()
        if module is None:
            return
        fd_cls = module.ClipdockRangeFD
        from yt_dlp.downloader import external as external_mod
        from yt_dlp.downloader.http import HttpFD
        if hasattr(external_mod, '_BY_NAME'):
            external_mod._BY_NAME['clipdock_range'] = fd_cls
        ydl_mod = importlib.import_module('yt_dlp.YoutubeDL')
        if getattr(ydl_mod, '_clipdock_range_installed', False):
            _BOOTSTRAPPED = True
            return
        original = ydl_mod.get_suitable_downloader

        def get_suitable_downloader(info_dict, params=None, *args, **kwargs):
            params = params if params is not None else {}
            fd = original(info_dict, params, *args, **kwargs)
            if fd is HttpFD and fd_cls.should_use(info_dict, params):
                return fd_cls
            return fd

        get_suitable_downloader._clipdock_original = original
        ydl_mod.get_suitable_downloader = get_suitable_downloader
        ydl_mod._clipdock_range_installed = True
        _BOOTSTRAPPED = True
    except Exception:
        # Never break yt-dlp if the bootstrap fails.
        pass


_install()
