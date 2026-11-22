"""Cross-PC Windows path portability utilities (env tokens + user-profile remapping)."""

from __future__ import annotations

import hashlib
import os
import re
import socket
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple


_CONTAINER_DIR_NAMES = {
    "games",
    "giochi",
    "game",
    "xboxgames",
    "repacks",
    "steamlibrary",
    "steamapps",
    "common",
    "program files",
    "program files (x86)",
}

_LOCAL_DRIVES_CACHE: Optional[Tuple[float, List[Path]]] = None
_STEAM_USERDATA_CACHE: Optional[Tuple[Tuple[str, str], float, List[Path]]] = None
_STEAM_ACC_MAP_CACHE: Optional[Tuple[Tuple[str, str], float, List[Tuple[Path, str, set[str]]]]] = None
_STD_LIB_ROOTS_CACHE: Optional[Tuple[float, List[Path]]] = None
_DIR_CHILD_MAP_CACHE: Dict[str, Tuple[int, float, Dict[str, str]]] = {}
_WIN_ROOTS_CACHE: Optional[Tuple[Tuple[str, ...], float, dict[str, Path]]] = None


def is_reparse_or_link(entry_or_path: object) -> bool:
    """Return True if a DirEntry or Path is a symlink or Windows NTFS junction (without flagging OneDrive cloud placeholders)."""
    try:
        if hasattr(entry_or_path, "is_symlink") and entry_or_path.is_symlink():
            return True
    except OSError:
        return True
    try:
        if hasattr(entry_or_path, "is_junction") and entry_or_path.is_junction():
            return True
    except OSError:
        return True
    raw = getattr(entry_or_path, "path", None)
    if raw is None:
        raw = str(entry_or_path)
    try:
        if hasattr(os.path, "isjunction") and os.path.isjunction(raw):
            return True
    except OSError:
        return True
    return False


def make_copytree_ignore(*patterns: str):
    """Return a shutil.copytree ignore callable that skips matching patterns AND symlinks/NTFS junctions."""
    import fnmatch

    def _ignore(src_dir: str, names: List[str]) -> set[str]:
        ignored: set[str] = set()
        for name in names:
            if any(fnmatch.fnmatch(name, pat) for pat in patterns):
                ignored.add(name)
                continue
            if is_reparse_or_link(os.path.join(src_dir, name)):
                ignored.add(name)
        return ignored

    return _ignore


def get_local_drives() -> List[Path]:
    """
    Return mounted local fixed and removable drives (C:\\ .. Z:\\),
    skipping disconnected network shares (DRIVE_REMOTE) and optical drives (DRIVE_CDROM)
    so path remapping and discovery never hang on unreachable network mounts.
    """
    global _LOCAL_DRIVES_CACHE
    now = time.monotonic()
    if _LOCAL_DRIVES_CACHE is not None and (now - _LOCAL_DRIVES_CACHE[0]) < 5.0:
        return list(_LOCAL_DRIVES_CACHE[1])

    drives: List[Path] = []
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            bitmask = int(kernel32.GetLogicalDrives())
            for i in range(2, 26):  # C (index 2) .. Z (index 25)
                if bitmask & (1 << i):
                    drv_str = f"{chr(ord('A') + i)}:\\"
                    dtype = int(kernel32.GetDriveTypeW(ctypes.c_wchar_p(drv_str)))
                    # 2 = DRIVE_REMOVABLE, 3 = DRIVE_FIXED (skip 4 = DRIVE_REMOTE, 5 = DRIVE_CDROM)
                    if dtype in (2, 3):
                        drives.append(Path(drv_str))
        except Exception:
            drives = []

    if not drives:
        for code in range(ord("C"), ord("Z") + 1):
            p = Path(f"{chr(code)}:\\")
            try:
                if p.is_dir():
                    drives.append(p)
            except OSError:
                continue

    _LOCAL_DRIVES_CACHE = (now, drives)
    return list(drives)


def get_machine_id() -> str:
    """Return normalized hostname to scope PC-specific overrides cleanly."""
    try:
        name = socket.gethostname().strip().lower()
        return name or "default"
    except Exception:
        return "default"


def detect_onedrive_root() -> Optional[Path]:
    """Locate OneDrive root directory dynamically on the current Windows PC."""
    for var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        val = os.environ.get(var, "").strip()
        if val:
            p = Path(val)
            if p.is_dir():
                return p
    user_profile = Path(os.environ.get("USERPROFILE", str(Path.home())))
    fallback = user_profile / "OneDrive"
    if fallback.is_dir():
        return fallback
    return None


def _get_windows_known_folder(guid_str: str) -> Optional[Path]:
    """Query Windows SHGetKnownFolderPath for a FOLDERID GUID string, returning None on failure."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        import uuid

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", ctypes.c_uint32),
                ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        u = uuid.UUID(guid_str)
        guid = _GUID(
            u.time_low,
            u.time_mid,
            u.time_hi_version,
            (ctypes.c_ubyte * 8)(*u.bytes[8:]),
        )
        p_path = ctypes.c_wchar_p()
        hr = ctypes.windll.shell32.SHGetKnownFolderPath(
            ctypes.byref(guid),
            0,
            None,
            ctypes.byref(p_path),
        )
        if hr == 0 and p_path.value:
            val = p_path.value
            ctypes.windll.ole32.CoTaskMemFree(p_path)
            return Path(val)
        if p_path:
            ctypes.windll.ole32.CoTaskMemFree(p_path)
    except Exception:
        return None
    return None


def resolve_known_documents_dir(user_profile: Optional[Path] = None) -> Path:
    """
    Resolve the user's real Documents directory, handling OneDrive Known Folder Move (KFM).
    Only queries Windows SHGetKnownFolderPath when USERPROFILE matches the real OS profile
    so overridden test/sandbox environments stay completely isolated.
    """
    up = user_profile if user_profile is not None else Path(os.environ.get("USERPROFILE", str(Path.home())))
    fallback = up / "Documents"
    if os.name != "nt":
        return fallback
    real_profile = _get_windows_known_folder("{5E6C858F-0E22-4760-9AFE-EA3317B67173}")
    if real_profile is None:
        return fallback
    try:
        if os.path.normcase(os.path.normpath(str(up))) != os.path.normcase(os.path.normpath(str(real_profile))):
            return fallback
        known_docs = _get_windows_known_folder("{FDD39AD0-238F-46AF-ADB4-6C85480369C7}")
        if known_docs is not None and known_docs.is_dir():
            return known_docs
    except OSError:
        return fallback
    return fallback


def get_windows_roots() -> dict[str, Path]:
    """Return canonical resolved base folders for the current Windows user/PC."""
    global _WIN_ROOTS_CACHE
    env_sig = (
        os.environ.get("USERPROFILE", ""),
        os.environ.get("LOCALAPPDATA", ""),
        os.environ.get("APPDATA", ""),
        os.environ.get("PUBLIC", ""),
        os.environ.get("ProgramFiles(x86)", ""),
        os.environ.get("ProgramFiles", ""),
        os.environ.get("OneDrive", ""),
        os.environ.get("OneDriveConsumer", ""),
        os.environ.get("OneDriveCommercial", ""),
    )
    now = time.monotonic()
    if _WIN_ROOTS_CACHE is not None and _WIN_ROOTS_CACHE[0] == env_sig and (now - _WIN_ROOTS_CACHE[1]) < 5.0:
        return _WIN_ROOTS_CACHE[2]

    user_profile = Path(os.environ.get("USERPROFILE", str(Path.home())))
    local = Path(os.environ.get("LOCALAPPDATA", str(user_profile / "AppData" / "Local")))
    roaming = Path(os.environ.get("APPDATA", str(user_profile / "AppData" / "Roaming")))
    locallow = local.parent / "LocalLow"
    public_root = Path(os.environ.get("PUBLIC", r"C:\Users\Public"))
    pf86 = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
    pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    documents = resolve_known_documents_dir(user_profile)

    roots: dict[str, Path] = {
        "APPDATA": roaming,
        "LOCALAPPDATA": local,
        "LOCALLOW": locallow,
        "PUBLIC_DOCS": public_root / "Documents",
        "SAVED_GAMES": user_profile / "Saved Games",
        "DOCUMENTS": documents,
        "USERPROFILE": user_profile,
        "PUBLIC": public_root,
        "PROGRAMFILES_X86": pf86,
        "PROGRAMFILES": pf,
    }
    od = detect_onedrive_root()
    roots["ONEDRIVE"] = od if od is not None else (user_profile / "OneDrive")
    _WIN_ROOTS_CACHE = (env_sig, now, roots)
    return roots


def encode_portable_path(raw_path: str) -> str:
    """Convert an absolute Windows path on this PC into a portable %TOKEN% path when possible."""
    if not raw_path:
        return raw_path
    stripped = raw_path.strip()
    if stripped.startswith("%"):
        return stripped

    norm_raw = os.path.normpath(stripped)
    norm_lower = os.path.normcase(norm_raw)
    roots = get_windows_roots()

    ordered_tokens = (
        "APPDATA",
        "LOCALAPPDATA",
        "LOCALLOW",
        "PUBLIC_DOCS",
        "SAVED_GAMES",
        "DOCUMENTS",
        "ONEDRIVE",
        "USERPROFILE",
        "PUBLIC",
        "PROGRAMFILES_X86",
        "PROGRAMFILES",
    )
    for token in ordered_tokens:
        base = roots.get(token)
        if base is None:
            continue
        base_norm = os.path.normpath(str(base))
        base_lower = os.path.normcase(base_norm)
        if norm_lower == base_lower:
            return f"%{token}%"
        prefix = base_lower + os.sep
        if norm_lower.startswith(prefix):
            rel = norm_raw[len(base_norm) + 1 :]
            return f"%{token}%\\{rel}"
    return norm_raw


def canonical_portable_path(raw_path: str) -> str:
    """
    Convert any local, foreign-PC, or tokenized Windows path into a canonical portable
    representation so two PCs with different usernames or Steam drives generate identical keys.
    """
    if not raw_path:
        return ""
    s = raw_path.strip()
    if not s:
        return ""

    # If it's a raw path from another PC's C:\Users\<other_user>\..., remap to current roots first
    if not s.startswith("%"):
        remapped_user = remap_foreign_user_path(os.path.normpath(s))
        if remapped_user is not None:
            s = remapped_user

    encoded = encode_portable_path(s)
    norm_enc = encoded.replace("/", "\\")

    # Normalize Steam userdata paths across drives/installs while preserving account_id:
    # ...\Steam\userdata\<acc_id>\<appid>(\...)? -> %STEAM_USERDATA%\<acc_id>\<appid>(\...)?
    m_steam = re.search(r"(?:^|\\)steam\\userdata\\(\d+)\\(\d+)(?:\\(.*))?$", norm_enc, flags=re.IGNORECASE)
    if m_steam:
        acc_id = m_steam.group(1)
        appid = m_steam.group(2)
        rest = m_steam.group(3)
        if rest:
            return f"%STEAM_USERDATA%\\{acc_id}\\{appid}\\{rest}"
        return f"%STEAM_USERDATA%\\{acc_id}\\{appid}"

    return norm_enc


def extract_steam_account_agnostic_key(raw_path: str) -> Optional[str]:
    """Return secondary cross-PC Steam userdata key independent of Steam account_id."""
    if not raw_path:
        return None
    norm = os.path.normcase(os.path.normpath(raw_path.replace("/", "\\")))
    m_tok = re.match(r"^%steam_userdata%\\(?:(\d+)\\)?(\d+)(?:\\(.*))?$", norm, flags=re.IGNORECASE)
    if m_tok:
        appid = m_tok.group(2)
        rest = m_tok.group(3)
        return f"steam_userdata::{appid}::{rest}" if rest else f"steam_userdata::{appid}"
    m_raw = re.search(r"(?:^|\\)steam\\userdata\\(\d+)\\(\d+)(?:\\(.*))?$", norm, flags=re.IGNORECASE)
    if m_raw:
        appid = m_raw.group(2)
        rest = m_raw.group(3)
        return f"steam_userdata::{appid}::{rest}" if rest else f"steam_userdata::{appid}"
    return None


def canonical_portable_key(raw_path: str) -> str:
    """Case-folded canonical portable key for cross-PC entry matching and ID generation."""
    return os.path.normcase(os.path.normpath(canonical_portable_path(raw_path)))


def extract_game_dir_relative_tail(
    raw_path: str,
    game_library_roots: Optional[Iterable[str]] = None,
) -> Optional[str]:
    """
    For a portable save inside a game installation directory (e.g. 'G:\\Forza Horizon 6\\Saves'
    or 'D:\\Games\\Forza Horizon 6\\Saves'), extract '<GameFolder>\\<SaveSubpath>' so two PCs
    with games installed on different drives/folders can match and remap them automatically.
    """
    if not raw_path:
        return None
    s = raw_path.strip().replace("/", "\\")
    norm = os.path.normpath(s)
    norm_lower = os.path.normcase(norm)

    # Never treat Minecraft Bedrock / UWP com.mojang trees as game-install library folders
    if "\\games\\com.mojang" in norm_lower or norm_lower.endswith("\\games\\com.mojang"):
        return None

    if game_library_roots:
        cand_norms: List[str] = []
        seen_cands: set[str] = set()
        for lib in game_library_roots:
            if not lib:
                continue
            for cand_lib in (str(lib), decode_portable_path(str(lib))):
                lib_norm = os.path.normpath(cand_lib.replace("/", "\\"))
                lib_clean = lib_norm.rstrip("\\")
                if not lib_clean:
                    continue
                lk = os.path.normcase(lib_clean)
                if lk not in seen_cands:
                    seen_cands.add(lk)
                    cand_norms.append(lib_clean)
        cand_norms.sort(key=len, reverse=True)
        for lib_clean in cand_norms:
            prefix = os.path.normcase(lib_clean) + "\\"
            if norm_lower.startswith(prefix):
                rel = norm[len(lib_clean) + 1 :]
                rel_parts = [p for p in rel.split("\\") if p]
                if len(rel_parts) >= 2:
                    return "\\".join(rel_parts)

    # Exclude user-profile save locations (AppData, Documents, Saved Games, OneDrive, Steam userdata)
    # from generic marker matching so folders like ...\AppData\...\games\... never collide across editions.
    if s.startswith("%"):
        tok_m = re.match(r"^%([A-Za-z0-9_]+)%", s)
        tok_u = tok_m.group(1).upper() if tok_m else ""
        if tok_u in (
            "APPDATA",
            "LOCALLOW",
            "DOCUMENTS",
            "SAVED_GAMES",
            "PUBLIC_DOCS",
            "PUBLIC",
            "ONEDRIVE",
            "STEAM_USERDATA",
            "USERPROFILE",
        ):
            return None
        if tok_u == "LOCALAPPDATA" and "\\temp\\" not in norm_lower:
            return None

    parts = [p for p in norm.split("\\") if p and not p.endswith(":")]
    if len(parts) < 2:
        return None
    if parts[0].lower() in ("windows", "programdata"):
        return None
    if parts[0].lower() == "users":
        # Allow Temp-hosted library fixtures in tests, reject real user profile save trees
        if "\\temp\\" not in norm_lower:
            return None

    # Check explicit game library marker directories anywhere in the path
    m_marker = re.search(
        r"(?:^|\\)(?:games|giochi|xboxgames|repacks|steamapps\\common)\\([^\\]+\\.+)$",
        norm,
        flags=re.IGNORECASE,
    )
    if m_marker:
        tail = m_marker.group(1).strip("\\")
        if "\\" in tail:
            return tail

    if s.startswith("%") or parts[0].lower() == "users":
        return None

    # Strip leading generic library container folders (e.g. Games, Giochi, SteamLibrary\steamapps\common)
    idx = 0
    while idx < len(parts) - 1 and parts[idx].lower() in _CONTAINER_DIR_NAMES:
        idx += 1
    remaining = parts[idx:]
    if len(remaining) < 2:
        return None
    return "\\".join(remaining)


def _find_local_steam_userdata_dirs() -> List[Path]:
    """Locate existing Steam/userdata directories on the current PC (cached for 5s, env-aware)."""
    global _STEAM_USERDATA_CACHE
    env_sig = (
        os.environ.get("ProgramFiles(x86)", ""),
        os.environ.get("ProgramFiles", ""),
    )
    now = time.monotonic()
    if (
        _STEAM_USERDATA_CACHE is not None
        and _STEAM_USERDATA_CACHE[0] == env_sig
        and (now - _STEAM_USERDATA_CACHE[1]) < 5.0
    ):
        return list(_STEAM_USERDATA_CACHE[2])

    roots = get_windows_roots()
    candidates: List[Path] = [
        roots["PROGRAMFILES_X86"] / "Steam" / "userdata",
        roots["PROGRAMFILES"] / "Steam" / "userdata",
    ]
    if os.name == "nt":
        try:
            import winreg

            for hive, subkey, val_name in (
                (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
            ):
                try:
                    with winreg.OpenKey(hive, subkey) as k:
                        val, _ = winreg.QueryValueEx(k, val_name)
                        if val:
                            candidates.append(Path(str(val)) / "userdata")
                except OSError:
                    continue
        except Exception:
            pass
    for drv in get_local_drives():
        try:
            candidates.append(drv / "Steam" / "userdata")
            candidates.append(drv / "Program Files (x86)" / "Steam" / "userdata")
        except OSError:
            continue
    found: List[Path] = []
    seen: set[str] = set()
    for c in candidates:
        try:
            if c.is_dir():
                k = os.path.normcase(os.path.normpath(str(c)))
                if k not in seen:
                    seen.add(k)
                    found.append(c)
        except OSError:
            continue
    _STEAM_USERDATA_CACHE = (env_sig, now, found)
    return list(found)


def _get_steam_accounts_index() -> List[Tuple[Path, str, set[str]]]:
    """Return cached list of (udir, acc_id, {appid, ...}) across local Steam userdata folders (5s TTL)."""
    global _STEAM_ACC_MAP_CACHE
    env_sig = (
        os.environ.get("ProgramFiles(x86)", ""),
        os.environ.get("ProgramFiles", ""),
    )
    now = time.monotonic()
    if (
        _STEAM_ACC_MAP_CACHE is not None
        and _STEAM_ACC_MAP_CACHE[0] == env_sig
        and (now - _STEAM_ACC_MAP_CACHE[1]) < 5.0
    ):
        return _STEAM_ACC_MAP_CACHE[2]

    userdata_dirs = _find_local_steam_userdata_dirs()
    entries: List[Tuple[Path, str, set[str]]] = []
    for udir in userdata_dirs:
        try:
            with os.scandir(udir) as it:
                for acc in it:
                    if is_reparse_or_link(acc):
                        continue
                    if acc.is_dir(follow_symlinks=False) and acc.name.isdigit():
                        appids: set[str] = set()
                        try:
                            with os.scandir(acc.path) as app_it:
                                for app_entry in app_it:
                                    if app_entry.is_dir(follow_symlinks=False) and app_entry.name.isdigit():
                                        appids.add(app_entry.name)
                        except OSError:
                            pass
                        entries.append((udir, acc.name, appids))
        except OSError:
            continue
    # Keep real Steam accounts (!= "0") ahead of anonymous/shared userdata\0 across all directories
    entries.sort(key=lambda item: (1 if item[1] == "0" else 0, item[1]))
    _STEAM_ACC_MAP_CACHE = (env_sig, now, entries)
    return entries


def remap_steam_userdata_path(path_str: str) -> Optional[str]:
    """
    Remap '%STEAM_USERDATA%\\<appid>...' or '<OtherDrive>:\\...\\Steam\\userdata\\<acc>\\<appid>...'
    to the current PC's active Steam userdata folder.
    """
    if not path_str:
        return None
    s = path_str.strip().replace("/", "\\")
    acc_id: Optional[str] = None
    appid: Optional[str] = None
    rest: str = ""

    m_tok = re.match(r"^%STEAM_USERDATA%\\(?:(\d+)\\)?(\d+)(?:\\(.*))?$", s, flags=re.IGNORECASE)
    if m_tok:
        acc_id = m_tok.group(1)
        appid = m_tok.group(2)
        rest = m_tok.group(3) or ""
    else:
        m_raw = re.search(r"(?:^|\\)steam\\userdata\\(\d+)\\(\d+)(?:\\(.*))?$", s, flags=re.IGNORECASE)
        if m_raw:
            acc_id = m_raw.group(1)
            appid = m_raw.group(2)
            rest = m_raw.group(3) or ""

    if not appid:
        return None

    userdata_dirs = _find_local_steam_userdata_dirs()
    if not userdata_dirs:
        return None

    acc_index = _get_steam_accounts_index()

    # 1. Prefer exact (acc_id, appid) match if present on this PC
    if acc_id:
        for udir, a_name, appids in acc_index:
            if a_name == acc_id and appid in appids:
                cand = udir / a_name / appid
                target = cand / rest if rest else cand
                return os.path.normpath(str(target))

    # 1b. If the exact Steam account exists on this PC (even without <appid> yet),
    # always map back to that exact account instead of hijacking a different local Steam account.
    if acc_id:
        for udir, a_name, _ in acc_index:
            if a_name == acc_id:
                cand = udir / a_name / appid
                target = cand / rest if rest else cand
                return os.path.normpath(str(target))

    # 2. Prefer any non-zero local Steam account on this PC that already has this <appid> folder
    for udir, a_name, appids in acc_index:
        if a_name != "0" and appid in appids:
            cand = udir / a_name / appid
            target = cand / rest if rest else cand
            return os.path.normpath(str(target))

    # 3. Otherwise map into the primary non-zero local Steam account directory (across all userdata dirs)
    primary_udir = userdata_dirs[0]
    primary_nonzero = [a_name for udir, a_name, _ in acc_index if udir == primary_udir and a_name != "0"]
    all_nonzero = [(udir, a_name) for udir, a_name, _ in acc_index if a_name != "0"]
    all_any = [(udir, a_name) for udir, a_name, _ in acc_index]

    if acc_id and acc_id != "0" and acc_id in primary_nonzero:
        chosen_acc = primary_udir / acc_id
    elif primary_nonzero:
        chosen_acc = primary_udir / primary_nonzero[0]
    elif all_nonzero:
        chosen_acc = all_nonzero[0][0] / all_nonzero[0][1]
    elif acc_id:
        chosen_acc = primary_udir / acc_id
    elif all_any:
        chosen_acc = all_any[0][0] / all_any[0][1]
    else:
        return None

    target = chosen_acc / appid / rest if rest else chosen_acc / appid
    return os.path.normpath(str(target))


def _get_standard_drive_library_roots() -> List[Path]:
    """Return existing standard game library folders on local drives (cached for 5s)."""
    global _STD_LIB_ROOTS_CACHE
    now = time.monotonic()
    if _STD_LIB_ROOTS_CACHE is not None and (now - _STD_LIB_ROOTS_CACHE[0]) < 5.0:
        return list(_STD_LIB_ROOTS_CACHE[1])

    roots: List[Path] = []
    for drv in get_local_drives():
        try:
            for sub in ("Games", "Giochi", "Game", "XboxGames", "SteamLibrary\\steamapps\\common"):
                cand_root = drv / sub
                if cand_root.is_dir():
                    roots.append(cand_root)
            if drv.drive.upper() != "C:":
                roots.append(drv)
        except OSError:
            continue
    _STD_LIB_ROOTS_CACHE = (now, roots)
    return list(roots)


def _get_cached_dir_children_map(root: Path, rk: str) -> Dict[str, str]:
    """Return lowercase subdirectory name -> full path map for `root`, invalidated automatically by mtime_ns."""
    now = time.monotonic()
    cached = _DIR_CHILD_MAP_CACHE.get(rk)
    if cached is not None and (now - cached[1]) < 3.0 and cached[0] == -1:
        return cached[2]

    try:
        st_mtime = os.stat(root).st_mtime_ns
    except OSError:
        _DIR_CHILD_MAP_CACHE[rk] = (-1, now, {})
        return {}
    if cached is not None and cached[0] == st_mtime:
        return cached[2]

    children: Dict[str, str] = {}
    try:
        with os.scandir(root) as it:
            for item in it:
                if item.is_dir(follow_symlinks=False):
                    children[item.name.lower()] = item.path
    except OSError:
        return {}
    _DIR_CHILD_MAP_CACHE[rk] = (st_mtime, now, children)
    return children


def remap_game_library_path(
    path_str: str,
    game_library_roots: Optional[Iterable[str]] = None,
) -> Optional[str]:
    """
    If path_str is a portable save inside a game installation folder from another PC
    (e.g. 'G:\\Forza Horizon 6\\Saves' on PC 1), locate '<GameFolder>' inside the current
    PC's game_library_roots (e.g. 'D:\\Games\\Forza Horizon 6\\Saves' on PC 2).
    """
    tail = extract_game_dir_relative_tail(path_str, game_library_roots=game_library_roots)
    if not tail:
        return None
    tail_parts = tail.split("\\")
    game_folder = tail_parts[0]
    sub_rel = "\\".join(tail_parts[1:])

    search_roots: List[Path] = []
    if game_library_roots:
        for r in game_library_roots:
            if r:
                search_roots.append(Path(decode_portable_path(str(r))))

    search_roots.extend(_get_standard_drive_library_roots())

    seen: set[str] = set()
    game_folder_lower = game_folder.lower()
    for root in search_roots:
        try:
            rk = os.path.normcase(os.path.normpath(str(root)))
            if rk in seen:
                continue
            seen.add(rk)
            children_map = _get_cached_dir_children_map(root, rk)
            matched_dir = children_map.get(game_folder_lower)
            if matched_dir is not None:
                return os.path.normpath(str(Path(matched_dir) / sub_rel))
        except OSError:
            continue
    return None


def decode_portable_path(
    stored_path: str,
    game_library_roots: Optional[Iterable[str]] = None,
) -> str:
    """
    Resolve %TOKEN% placeholders and automatically remap another PC's user profile,
    Steam userdata folder, or game installation library path to the current PC.
    """
    if not stored_path:
        return stored_path
    s = stored_path.strip()
    roots = get_windows_roots()

    if s.upper().startswith("%STEAM_USERDATA%"):
        remapped_steam = remap_steam_userdata_path(s)
        if remapped_steam is not None:
            return remapped_steam

    token_match = re.match(r"^%([A-Za-z0-9_]+)%([\\/].*)?$", s)
    if token_match:
        tok = token_match.group(1).upper()
        rest = (token_match.group(2) or "").lstrip("\\/")
        base = roots.get(tok)
        if base is not None:
            resolved = os.path.normpath(str(base / rest)) if rest else os.path.normpath(str(base))
            try:
                if not Path(resolved).exists():
                    remapped_br = remap_minecraft_bedrock_path(resolved, roots)
                    if remapped_br is not None:
                        return remapped_br
                    remapped_steam = remap_steam_userdata_path(resolved)
                    if remapped_steam is not None:
                        return remapped_steam
                    if tok in ("PROGRAMFILES", "PROGRAMFILES_X86"):
                        remapped_lib = remap_game_library_path(resolved, game_library_roots=game_library_roots)
                        if remapped_lib is not None:
                            return remapped_lib
            except OSError:
                pass
            return resolved

    expanded = os.path.normpath(os.path.expandvars(s))

    try:
        if Path(expanded).exists():
            return expanded
    except OSError:
        pass

    remapped_user = remap_foreign_user_path(expanded, roots)
    if remapped_user is not None:
        try:
            if Path(remapped_user).exists():
                return remapped_user
        except OSError:
            pass
        remapped_br = remap_minecraft_bedrock_path(remapped_user, roots)
        if remapped_br is not None:
            return remapped_br
        return remapped_user

    remapped_br = remap_minecraft_bedrock_path(expanded, roots)
    if remapped_br is not None:
        return remapped_br

    remapped_steam = remap_steam_userdata_path(expanded)
    if remapped_steam is not None:
        return remapped_steam

    remapped_lib = remap_game_library_path(expanded, game_library_roots=game_library_roots)
    if remapped_lib is not None:
        return remapped_lib

    return expanded


def stable_entry_id(source_path: Path | str) -> str:
    """Compute deterministic short SHA-1 ID for a save directory path."""
    norm = os.path.normcase(os.path.normpath(str(source_path)))
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]


_BEDROCK_XUID_RE = re.compile(
    r"^(.*?\\(?:2?minecraft bedrock)\\users)\\(\d+)\\(games\\com\.mojang(?:\\.*)?)$",
    flags=re.IGNORECASE,
)


def remap_minecraft_bedrock_path(
    path_str: str,
    roots: Optional[dict[str, Path]] = None,
) -> Optional[str]:
    """Remap a Bedrock XUID folder to this PC's active numeric XUID when exact XUID is absent."""
    if not path_str:
        return None
    norm = os.path.normpath(path_str.replace("/", "\\"))
    m = _BEDROCK_XUID_RE.match(norm)
    if not m:
        return None

    users_dir = Path(m.group(1))
    orig_xuid = m.group(2)
    tail = m.group(3)

    # Re-anchor users_dir under this PC's roaming APPDATA if path came from another machine/drive
    if not users_dir.is_dir():
        r = roots or get_windows_roots()
        base_name = users_dir.parent.name
        cand_users = r["APPDATA"] / base_name / "Users"
        if cand_users.is_dir():
            users_dir = cand_users

    if not users_dir.is_dir():
        return None

    exact_user_dir = users_dir / orig_xuid
    if exact_user_dir.is_dir():
        cand = exact_user_dir / tail
        return os.path.normpath(str(cand))

    try:
        numeric_users = sorted(
            d.name for d in users_dir.iterdir() if d.is_dir() and not d.is_symlink() and d.name.isdigit()
        )
    except OSError:
        numeric_users = []

    if numeric_users:
        # Prefer numeric XUID account that already has this exact world/subfolder
        for uid in numeric_users:
            cand = users_dir / uid / tail
            if cand.exists():
                return os.path.normpath(str(cand))
        return os.path.normpath(str(users_dir / numeric_users[0] / tail))
    return None


def extract_bedrock_xuid_agnostic_key(raw_path: str) -> Optional[str]:
    """Return secondary Bedrock cross-PC match key independent of numeric XUID."""
    if not raw_path:
        return None
    norm = os.path.normcase(os.path.normpath(raw_path.replace("/", "\\")))
    m = re.search(
        r"(?:^|\\)((?:2?minecraft bedrock)\\users)\\(\d+)\\(games\\com\.mojang(?:\\.*)?)$",
        norm,
        flags=re.IGNORECASE,
    )
    if not m:
        return None
    return f"bedrock_xuid::{m.group(1)}::{m.group(3)}"


def remap_foreign_user_path(path_str: str, roots: Optional[dict[str, Path]] = None) -> Optional[str]:
    """If path points under a different Windows user's profile, translate known subtrees to current PC."""
    if roots is None:
        roots = get_windows_roots()

    m = re.match(r"^[A-Za-z]:\\Users\\([^\\]+)\\(.+)$", path_str, flags=re.IGNORECASE)
    if not m:
        return None

    foreign_user = m.group(1).lower()
    subpath = m.group(2)
    current_user = roots["USERPROFILE"].name.lower()
    if foreign_user in ("public", "default", "all users"):
        return None
    if foreign_user == current_user:
        up_norm = os.path.normcase(os.path.normpath(str(roots["USERPROFILE"])))
        p_norm = os.path.normcase(os.path.normpath(path_str))
        if p_norm == up_norm or p_norm.startswith(up_norm + os.sep):
            return None

    sub_lower = subpath.lower()
    mappings: Tuple[Tuple[str, str], ...] = (
        ("appdata\\roaming\\", "APPDATA"),
        ("appdata\\local\\", "LOCALAPPDATA"),
        ("appdata\\locallow\\", "LOCALLOW"),
        ("documents\\", "DOCUMENTS"),
        ("saved games\\", "SAVED_GAMES"),
        ("onedrive\\", "ONEDRIVE"),
    )
    for prefix, token in mappings:
        if sub_lower.startswith(prefix):
            base = roots.get(token)
            if base is not None:
                rel = subpath[len(prefix) :]
                return os.path.normpath(str(base / rel))
    return os.path.normpath(str(roots["USERPROFILE"] / subpath))
