"""Lightweight JSON-backed internationalization (i18n) helper for GameSaveVault."""

from __future__ import annotations

import ctypes
import json
import os
import sys
import threading
from pathlib import Path
from typing import Dict, List, Optional, Tuple

_LOCK = threading.RLock()
_catalogs: Dict[str, Dict[str, str]] = {}
_lang_names: Dict[str, str] = {}
# Keep Italian as import-time default so standalone unit tests calling UI helpers
# without GameSaveBackupApp.__init__ work identically on any Windows UI locale.
_active_lang: str = "it"
_loaded: bool = False
_last_data_dir: Optional[Path] = None


def _candidate_builtin_locale_dirs() -> List[Path]:
    """Return existing built-in locale directories (source tree and PyInstaller frozen bundles)."""
    candidates: List[Path] = [Path(__file__).resolve().parent / "locales"]
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            mp = Path(str(meipass))
            candidates.append(mp / "game_save_backup" / "locales")
            candidates.append(mp / "locales")
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "_internal" / "game_save_backup" / "locales")
        candidates.append(exe_dir / "locales")

    seen: set[str] = set()
    existing: List[Path] = []
    for cand in candidates:
        try:
            norm_k = os.path.normcase(os.path.normpath(str(cand)))
            if norm_k in seen:
                continue
            seen.add(norm_k)
            if cand.is_dir():
                existing.append(cand)
        except OSError:
            continue
    return existing


def _load_locale_file(json_path: Path) -> Optional[Dict[str, str]]:
    """Safely read and parse a UTF-8 JSON locale catalog, returning None on any error."""
    try:
        raw_text = json_path.read_text(encoding="utf-8-sig")
        raw = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    return {
        k: v
        for k, v in raw.items()
        if isinstance(k, str) and isinstance(v, str)
    }


def _reload_catalogs(data_dir: Optional[Path] = None) -> None:
    """Reload built-in locales and optional external user locales from data_dir/locales."""
    global _loaded, _last_data_dir
    with _LOCK:
        _catalogs.clear()
        _lang_names.clear()

        for loc_dir in _candidate_builtin_locale_dirs():
            try:
                files = sorted(loc_dir.glob("*.json"), key=lambda p: p.stem.lower())
            except OSError:
                continue
            for json_path in files:
                code = json_path.stem.strip().lower()
                if code in ("", "auto"):
                    continue
                data = _load_locale_file(json_path)
                if data is None:
                    continue
                if code not in _catalogs:
                    _catalogs[code] = data
                else:
                    _catalogs[code] = {**data, **_catalogs[code]}
                lang_name = data.get("_lang_name", "").strip()
                if lang_name:
                    _lang_names.setdefault(code, lang_name)
                else:
                    _lang_names.setdefault(code, code.upper())

        if data_dir is not None:
            _last_data_dir = Path(data_dir)
        ext_dir = Path(data_dir) if data_dir is not None else _last_data_dir
        if ext_dir is not None:
            ext_locales_dir = ext_dir / "locales"
            try:
                has_ext = ext_locales_dir.is_dir()
            except OSError:
                has_ext = False
            if has_ext:
                try:
                    ext_files = sorted(ext_locales_dir.glob("*.json"), key=lambda p: p.stem.lower())
                except OSError:
                    ext_files = []
                for json_path in ext_files:
                    code = json_path.stem.strip().lower()
                    if code in ("", "auto"):
                        continue
                    ext_data = _load_locale_file(json_path)
                    if ext_data is None:
                        continue
                    if code in _catalogs:
                        _catalogs[code] = {**_catalogs[code], **ext_data}
                    else:
                        _catalogs[code] = ext_data
                    ext_name = ext_data.get("_lang_name", "").strip()
                    if ext_name:
                        _lang_names[code] = ext_name
                    else:
                        _lang_names[code] = _lang_names.get(code) or code.upper()

        _catalogs.setdefault("it", {})
        _catalogs.setdefault("en", {})
        _lang_names.setdefault("it", "Italiano")
        _lang_names.setdefault("en", "English")
        _loaded = True


def resolve_auto_language() -> str:
    """Resolve 'auto' to 'it' on Italian Windows UI locales and 'en' everywhere else."""
    if os.name == "nt" or sys.platform == "win32":
        try:
            lang_id = int(ctypes.windll.kernel32.GetUserDefaultUILanguage())
            if (lang_id & 0x3FF) == 0x10:
                return "it"
        except Exception:
            pass
    return "en"


def set_language(lang: str, data_dir: Optional[Path] = None) -> str:
    """Activate a language ('auto', 'it', 'en', or external locale code) and return the active code."""
    global _active_lang
    with _LOCK:
        _reload_catalogs(data_dir=data_dir)
        norm = str(lang or "auto").strip().lower().replace("-", "_")
        if not norm or norm == "auto":
            target = resolve_auto_language()
        else:
            target = norm

        if target not in _catalogs:
            base = target.split("_", 1)[0] if "_" in target else ""
            if base and base in _catalogs:
                target = base
            else:
                target = "en" if "en" in _catalogs else "it"

        _active_lang = target
        return _active_lang


def get_language() -> str:
    """Return the currently active language code."""
    with _LOCK:
        return _active_lang


def list_available_languages(data_dir: Optional[Path] = None) -> List[Tuple[str, str]]:
    """Return available (code, display_name) pairs, built-ins first followed by sorted external locales."""
    with _LOCK:
        if data_dir is not None or not _loaded:
            _reload_catalogs(data_dir=data_dir)
        ordered: List[str] = []
        for code in ("it", "en"):
            if code in _catalogs:
                ordered.append(code)
        extras = sorted(
            (c for c in _catalogs if c not in ("it", "en")),
            key=lambda c: (_lang_names.get(c, c).lower(), c),
        )
        ordered.extend(extras)
        return [(c, _lang_names.get(c, c.upper())) for c in ordered]


def tr(key: str, **kwargs: object) -> str:
    """Translate key using active language with automatic fallback: active -> en -> it -> key."""
    with _LOCK:
        if not _loaded:
            _reload_catalogs()
        if not key or key == "_lang_name":
            return str(key)
        candidates: List[str] = []
        for lang_code in (_active_lang, "en", "it"):
            val = _catalogs.get(lang_code, {}).get(key)
            if val and val not in candidates:
                candidates.append(val)
        text = candidates[0] if candidates else str(key)
    if kwargs:
        for cand in candidates or [text]:
            try:
                return cand.format(**kwargs)
            except (KeyError, ValueError, IndexError, TypeError):
                continue
        return text
    return text
