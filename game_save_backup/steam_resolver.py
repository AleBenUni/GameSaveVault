"""Resolve Steam installation paths, library folders, and Steam AppIDs -> game names."""

from __future__ import annotations

import http.client
import json
import os
import re
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Set

from . import __version__
from .path_utils import _safe_is_dir, _safe_is_file

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows fallback
    winreg = None


KNOWN_SPECIAL_APPIDS: Dict[str, str] = {
    "0": "Steam Client / Config",
    "7": "Steam Client UI Config",
    "480": "Spacewar (OnlineFix / Test AppID)",
    "760": "Steam Screenshots",
    "228980": "Steamworks Common Redistributables",
    "241100": "Steam Controller Configs",
    "250820": "SteamVR",
}

MAX_STEAM_API_BYTES = 512 * 1024  # 512 KiB safety cap for Steam Store appdetails JSON


class SteamResolver:
    """Resolves Steam AppIDs via local manifests, cache, and optional Steam Store API."""

    def __init__(self, cache_path: Path, steam_roots_override: Optional[List[Path]] = None) -> None:
        self.cache_path = cache_path
        self._lock = threading.Lock()
        self._cache: Dict[str, str] = {}
        self._local_names: Dict[str, str] = dict(KNOWN_SPECIAL_APPIDS)
        self._session_misses: Set[str] = set()
        self.steam_roots: List[Path] = []
        self.steam_library_folders: List[Path] = []
        self.steam_common_dirs: List[Path] = []

        self._load_cache()
        self._discover_steam_environment(steam_roots_override)

    def _load_cache(self) -> None:
        if _safe_is_file(self.cache_path):
            try:
                data = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._cache = {str(k): str(v) for k, v in data.items() if v}
            except Exception:
                self._cache = {}

    def save_cache(self) -> None:
        with self._lock:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(
                json.dumps(self._cache, ensure_ascii=False, indent=2, sort_keys=True),
                encoding="utf-8",
            )

    def _discover_steam_environment(self, override: Optional[List[Path]]) -> None:
        candidates: List[Path] = []
        if override is not None:
            candidates.extend(override)
        else:
            candidates.extend(self._find_steam_roots_from_system())

        seen: Set[str] = set()
        for root in candidates:
            try:
                resolved = root.resolve()
            except OSError:
                continue
            key = str(resolved).lower()
            if key in seen or not _safe_is_dir(resolved):
                continue
            seen.add(key)
            self.steam_roots.append(resolved)

        self._scan_steam_libraries()

    @staticmethod
    def _find_steam_roots_from_system() -> List[Path]:
        roots: List[Path] = []
        if winreg is not None:
            reg_locations = [
                (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
            ]
            for hive, subkey, value_name in reg_locations:
                try:
                    with winreg.OpenKey(hive, subkey) as key:
                        val, _ = winreg.QueryValueEx(key, value_name)
                        if val:
                            roots.append(Path(str(val)))
                except OSError:
                    continue

        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        roots.append(Path(pf86) / "Steam")
        roots.append(Path(pf) / "Steam")
        return roots

    def _scan_steam_libraries(self) -> None:
        lib_seen: Set[str] = set()
        for root in self.steam_roots:
            self._add_library_folder(root, lib_seen)
            vdf_path = root / "steamapps" / "libraryfolders.vdf"
            if not _safe_is_file(vdf_path):
                vdf_path = root / "config" / "libraryfolders.vdf"
            if _safe_is_file(vdf_path):
                for lib_path in self._parse_libraryfolders_vdf(vdf_path):
                    self._add_library_folder(lib_path, lib_seen)

        for lib in self.steam_library_folders:
            steamapps = lib / "steamapps"
            if not _safe_is_dir(steamapps):
                continue
            common_dir = steamapps / "common"
            if _safe_is_dir(common_dir):
                self.steam_common_dirs.append(common_dir)
            try:
                with os.scandir(steamapps) as it:
                    for entry in it:
                        try:
                            is_acf = (
                                entry.is_file(follow_symlinks=False)
                                and entry.name.startswith("appmanifest_")
                                and entry.name.endswith(".acf")
                            )
                        except OSError:
                            continue
                        if is_acf:
                            appid, name = self._parse_appmanifest(Path(entry.path))
                            if appid and name:
                                self._local_names[appid] = name
            except OSError:
                continue

    def _add_library_folder(self, path: Path, seen: Set[str]) -> None:
        try:
            resolved = path.resolve()
        except OSError:
            return
        key = str(resolved).lower()
        if key not in seen and _safe_is_dir(resolved):
            seen.add(key)
            self.steam_library_folders.append(resolved)

    @staticmethod
    def _parse_libraryfolders_vdf(vdf_path: Path) -> List[Path]:
        paths: List[Path] = []
        try:
            content = vdf_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return paths

        # Modern format: "path" "D:\\SteamLibrary"
        for match in re.finditer(r'"path"\s+"([^"]+)"', content, flags=re.IGNORECASE):
            raw = match.group(1).replace("\\\\", "\\")
            paths.append(Path(raw))

        # Legacy format: "1" "D:\\SteamLibrary"
        for match in re.finditer(r'"\d+"\s+"([A-Za-z]:\\[^"]+)"', content):
            raw = match.group(1).replace("\\\\", "\\")
            paths.append(Path(raw))

        return paths

    @staticmethod
    def _parse_appmanifest(acf_path: Path) -> tuple[Optional[str], Optional[str]]:
        try:
            content = acf_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return None, None
        appid_m = re.search(r'"appid"\s+"(\d+)"', content, flags=re.IGNORECASE)
        name_m = re.search(r'"name"\s+"([^"]+)"', content, flags=re.IGNORECASE)
        appid = appid_m.group(1) if appid_m else None
        name = name_m.group(1).strip() if name_m else None
        return appid, name

    def get_userdata_dirs(self) -> List[Path]:
        dirs: List[Path] = []
        for root in self.steam_roots:
            ud = root / "userdata"
            if _safe_is_dir(ud):
                dirs.append(ud)
        return dirs

    def cached_count(self) -> int:
        with self._lock:
            return len(self._cache)

    def cached_items_snapshot(self) -> List[tuple[str, str]]:
        with self._lock:
            return list(self._cache.items())

    def resolve_local_only(self, appid: str) -> Optional[str]:
        appid = str(appid).strip()
        if appid in self._local_names:
            return self._local_names[appid]
        with self._lock:
            return self._cache.get(appid)

    def resolve_online(self, appid: str, timeout: float = 3.5) -> Optional[str]:
        """Query Steam Store public API for AppID name, caching hits locally."""
        appid = str(appid).strip()
        if not appid.isdigit():
            return None
        cached = self.resolve_local_only(appid)
        if cached:
            return cached
        with self._lock:
            if appid in self._session_misses:
                return None

        url = f"https://store.steampowered.com/api/appdetails?appids={appid}&filters=basic"
        req = urllib.request.Request(
            url,
            headers={"User-Agent": f"GameSaveVault/{__version__}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                geturl = getattr(resp, "geturl", None)
                if callable(geturl):
                    final_url = str(geturl() or "")
                    if final_url and not final_url.lower().startswith("https://"):
                        raise ValueError("Steam Store API redirected to non-HTTPS URL")
                raw_bytes = resp.read(MAX_STEAM_API_BYTES + 1)
            if len(raw_bytes) > MAX_STEAM_API_BYTES:
                raise ValueError("Steam Store API response exceeded size limit")
            payload = json.loads(raw_bytes.decode("utf-8", errors="ignore"))
            if isinstance(payload, dict):
                entry = payload.get(appid)
                if isinstance(entry, dict) and entry.get("success") and isinstance(entry.get("data"), dict):
                    name = str(entry["data"].get("name", "")).strip()
                    if name:
                        with self._lock:
                            self._cache[appid] = name
                        self.save_cache()
                        return name
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            json.JSONDecodeError,
            OSError,
            ValueError,
        ):
            pass

        with self._lock:
            self._session_misses.add(appid)
        return None
