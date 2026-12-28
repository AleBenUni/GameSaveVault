"""Cross-PC Windows path portability utilities (env tokens + user-profile remapping)."""

from __future__ import annotations

import hashlib
import os
import posixpath
import re
import socket
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


DISK_SYSTEM_JUNK_NAMES = frozenset(
    {
        "$recycle.bin",
        "system volume information",
        "found.000",
        "pagefile.sys",
        "swapfile.sys",
        "hiberfil.sys",
    }
)


_CONTAINER_DIR_NAMES = {
    "games",
    "giochi",
    "game",
    "xboxgames",
    "repacks",
    "epic games",
    "gog games",
    "gog galaxy",
    "steamlibrary",
    "steamapps",
    "common",
    "program files",
    "program files (x86)",
}

_LOCAL_DRIVES_CACHE: Optional[Tuple[float, List[Path]]] = None
_STEAM_USERDATA_CACHE: Optional[Tuple[Tuple[str, str], float, List[Path]]] = None
_STEAM_ACC_MAP_CACHE: Optional[Tuple[Tuple[str, str], float, List[Tuple[Path, str, set[str]]]]] = None
_UBISOFT_SAVEGAMES_CACHE: Optional[Tuple[Tuple[str, str], float, List[Path]]] = None
_UBISOFT_ACC_MAP_CACHE: Optional[Tuple[Tuple[str, str], float, List[Tuple[Path, str, set[str]]]]] = None
_STD_LIB_ROOTS_CACHE: Optional[Tuple[float, List[Path]]] = None
_DIR_CHILD_MAP_CACHE: Dict[str, Tuple[int, float, Dict[str, str]]] = {}
_WIN_ROOTS_CACHE: Optional[Tuple[Tuple[str, ...], float, dict[str, Path]]] = None


def normalize_manifest_rel_path(raw: str) -> str:
    """Normalize a manifest/ZIP relative path using forward slashes without leading slashes."""
    if not raw:
        return ""
    s = str(raw).strip()
    if not s or "\x00" in s:
        return ""
    cleaned = s.replace("\\", "/").lstrip("/")
    if not cleaned or ":" in cleaned:
        return ""
    norm = posixpath.normpath(cleaned)
    if norm in ("", ".", "..") or norm.startswith("../"):
        return ""
    return norm


def normalize_manifest_rel_case_key(rel_norm: str) -> str:
    """Return case-folded manifest relative path key on Windows (nt) for deduplication."""
    norm = normalize_manifest_rel_path(rel_norm)
    return os.path.normcase(norm) if os.name == "nt" else norm


def _safe_is_dir(path: Optional[Path]) -> bool:
    if path is None:
        return False
    try:
        return path.is_dir()
    except OSError:
        return False


def _safe_is_file(path: Optional[Path]) -> bool:
    if path is None:
        return False
    try:
        return path.is_file()
    except OSError:
        return False


def _safe_exists(path: Optional[Path]) -> bool:
    if path is None:
        return False
    try:
        return path.exists()
    except OSError:
        return False


def is_disk_system_junk(name: str) -> bool:
    """Return True for OS volume-root junk files/folders that must never be backed up or discovered."""
    return (name or "").strip().lower() in DISK_SYSTEM_JUNK_NAMES


def is_system_drive_root(folder: Path) -> bool:
    """Return True only when `folder` is the OS system drive root (e.g. C:\\)."""
    try:
        resolved = folder.resolve()
    except OSError:
        resolved = Path(os.path.abspath(str(folder)))
    if resolved.parent != resolved:
        return False
    if os.name == "nt":
        sys_drive = (os.environ.get("SystemDrive") or "").strip().rstrip("\\/").upper()
        if not sys_drive:
            win_dir = (os.environ.get("WINDIR") or "").strip()
            if win_dir:
                sys_drive = Path(win_dir).drive.upper()
        if not sys_drive:
            sys_drive = "C:"
        cand_drive = (resolved.drive or "").strip().rstrip("\\/").upper()
        return bool(sys_drive and cand_drive == sys_drive)
    return str(resolved) == "/"


_is_system_drive_root = is_system_drive_root


def paths_overlap(path_a: Path | str, path_b: Path | str) -> bool:
    """Return True if path_a and path_b are equal or one is an ancestor/descendant of the other."""
    try:
        a_norm = os.path.normcase(os.path.normpath(str(path_a))).rstrip("\\/")
        b_norm = os.path.normcase(os.path.normpath(str(path_b))).rstrip("\\/")
        if not a_norm or not b_norm:
            return False
        if a_norm == b_norm or a_norm.startswith(b_norm + os.sep) or b_norm.startswith(a_norm + os.sep):
            return True
        a_real = os.path.normcase(os.path.realpath(str(path_a))).rstrip("\\/")
        b_real = os.path.normcase(os.path.realpath(str(path_b))).rstrip("\\/")
        if not a_real or not b_real:
            return False
        return a_real == b_real or a_real.startswith(b_real + os.sep) or b_real.startswith(a_real + os.sep)
    except OSError:
        return False


_paths_overlap = paths_overlap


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
    """Return a shutil.copytree ignore callable that skips disk junk, safety backups, patterns, AND symlinks/NTFS junctions."""
    import fnmatch

    def _ignore(src_dir: str, names: List[str]) -> set[str]:
        ignored: set[str] = set()
        for name in names:
            if is_disk_system_junk(name) or (name or "").strip().lower() == ".pre_restore_saves":
                ignored.add(name)
                continue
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
            if _safe_is_dir(p):
                drives.append(p)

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
            if _safe_is_dir(p):
                return p
    user_profile = Path(os.environ.get("USERPROFILE", str(Path.home())))
    fallback = user_profile / "OneDrive"
    if _safe_is_dir(fallback):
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
        if _safe_is_dir(known_docs):
            return known_docs  # type: ignore[return-value]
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

    # Normalize Ubisoft Connect savegames paths across drives/installs while preserving profile UUID:
    # ...\Ubisoft Game Launcher\savegames\<user_uuid>\<game_id>(\...)? (or Ubisoft Connect\savegames) -> %UBISOFT_SAVEGAMES%\<user_uuid>\<game_id>(\...)?
    m_ubi = re.search(
        r"(?:^|\\)(?:ubisoft game launcher|ubisoft connect)\\savegames\\([^\\]+)\\([^\\]+)(?:\\(.*))?$",
        norm_enc,
        flags=re.IGNORECASE,
    )
    if m_ubi:
        user_uuid = m_ubi.group(1)
        game_id = m_ubi.group(2)
        rest = m_ubi.group(3)
        if rest:
            return f"%UBISOFT_SAVEGAMES%\\{user_uuid}\\{game_id}\\{rest}"
        return f"%UBISOFT_SAVEGAMES%\\{user_uuid}\\{game_id}"

    return norm_enc


def extract_ubisoft_account_agnostic_key(raw_path: str) -> Optional[str]:
    """Return secondary cross-PC Ubisoft Connect savegames key independent of profile UUID."""
    if not raw_path:
        return None
    norm = os.path.normcase(os.path.normpath(raw_path.replace("/", "\\")))
    m_tok = re.match(r"^%ubisoft_savegames%\\([^\\]+)\\([^\\]+)(?:\\(.*))?$", norm, flags=re.IGNORECASE)
    if m_tok:
        game_id = m_tok.group(2)
        rest = m_tok.group(3)
        return f"ubisoft_savegames::{game_id}::{rest}" if rest else f"ubisoft_savegames::{game_id}"
    m_raw = re.search(
        r"(?:^|\\)(?:ubisoft game launcher|ubisoft connect)\\savegames\\([^\\]+)\\([^\\]+)(?:\\(.*))?$",
        norm,
        flags=re.IGNORECASE,
    )
    if m_raw:
        game_id = m_raw.group(2)
        rest = m_raw.group(3)
        return f"ubisoft_savegames::{game_id}::{rest}" if rest else f"ubisoft_savegames::{game_id}"
    return None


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


def is_forbidden_library_or_dest_root(
    path: Path,
    extra_forbidden: Sequence[Path] = (),
    allow_temp: bool = True,
    allow_secondary_drive_root: bool = True,
) -> Tuple[bool, str]:
    """
    Validate a library root or backup destination folder.
    Subtree-blocks WINDIR/SystemRoot, exact-root-blocks OS/profile/AppData/Documents/OneDrive roots
    (unless inside \\Temp\\ when allow_temp=True), blocks system drive root C:\\, optionally blocks
    secondary drive roots (allow_secondary_drive_root=False), blocks regular files, and blocks
    overlaps with extra_forbidden.
    """
    raw_str = str(path or "").strip()
    if not raw_str or raw_str in (".", ".."):
        return True, "Percorso non valido o relativo."
    norm_p = Path(os.path.normpath(raw_str))
    if not norm_p.is_absolute():
        return True, "Il percorso deve essere assoluto."
    if _safe_is_file(norm_p):
        return True, "Il percorso selezionato è un file, non una cartella."

    try:
        resolved = norm_p.resolve()
    except OSError:
        resolved = Path(os.path.abspath(str(norm_p)))

    if resolved.parent == resolved:
        if is_system_drive_root(resolved):
            return True, "Non puoi usare la radice del disco di sistema."
        if not allow_secondary_drive_root:
            return True, "Non puoi usare l'intera radice di un disco come cartella di destinazione."

    norm_raw = os.path.normcase(os.path.normpath(str(norm_p))).rstrip("\\/")
    norm_res = os.path.normcase(os.path.normpath(str(resolved))).rstrip("\\/")

    sys_drive = (os.environ.get("SystemDrive") or "").strip().rstrip("\\/").upper()
    if not sys_drive:
        win_env = (os.environ.get("WINDIR") or os.environ.get("SystemRoot") or "").strip()
        if win_env:
            sys_drive = Path(win_env).drive.upper()
    if not sys_drive:
        sys_drive = "C:"

    def _norm_forms(cand: object) -> List[str]:
        s = str(cand or "").strip()
        if not s:
            return []
        out: List[str] = []
        p_norm = os.path.normcase(os.path.normpath(s)).rstrip("\\/")
        if p_norm:
            out.append(p_norm)
        try:
            r_norm = os.path.normcase(os.path.normpath(str(Path(s).resolve()))).rstrip("\\/")
            if r_norm and r_norm not in out:
                out.append(r_norm)
        except OSError:
            pass
        return out

    # Subtree-blocked: WINDIR / SystemRoot / <SystemDrive>\Windows
    windir_cands = [
        os.environ.get("WINDIR", ""),
        os.environ.get("SystemRoot", ""),
        f"{sys_drive}\\Windows" if os.name == "nt" else "",
    ]
    for wc in windir_cands:
        for w_norm in _norm_forms(wc):
            for cand_norm in (norm_raw, norm_res):
                if cand_norm == w_norm or cand_norm.startswith(w_norm + os.sep):
                    return True, "Cartella di sistema Windows non consentita."

    roots = get_windows_roots()
    exact_blocked_cands: List[object] = [
        f"{sys_drive}\\Users" if os.name == "nt" else "",
        f"{sys_drive}\\ProgramData" if os.name == "nt" else "",
        os.environ.get("ProgramData", ""),
        roots.get("USERPROFILE"),
        roots["USERPROFILE"].parent if roots.get("USERPROFILE") else None,
        roots["LOCALAPPDATA"].parent if roots.get("LOCALAPPDATA") else None,
        roots.get("APPDATA"),
        roots.get("LOCALAPPDATA"),
        roots.get("LOCALLOW"),
        roots.get("DOCUMENTS"),
        (roots["USERPROFILE"] / "Documents") if roots.get("USERPROFILE") else None,
        roots.get("SAVED_GAMES"),
        roots.get("ONEDRIVE"),
        os.environ.get("OneDrive", ""),
        os.environ.get("OneDriveConsumer", ""),
        os.environ.get("OneDriveCommercial", ""),
        roots.get("PUBLIC"),
        roots.get("PUBLIC_DOCS"),
        roots.get("PROGRAMFILES"),
        roots.get("PROGRAMFILES_X86"),
    ]
    exact_blocked_norms: set[str] = set()
    for c in exact_blocked_cands:
        for nf in _norm_forms(c):
            exact_blocked_norms.add(nf)
    if norm_raw in exact_blocked_norms or norm_res in exact_blocked_norms:
        return True, "Non puoi usare una cartella radice di sistema o del profilo utente."

    for forb in extra_forbidden:
        if forb and paths_overlap(resolved, forb):
            return True, "Il percorso si sovrappone a una cartella riservata o di backup."

    return False, ""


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
                lib_s = cand_lib.strip().replace("/", "\\")
                if not lib_s:
                    continue
                lib_norm = os.path.normpath(lib_s)
                if is_forbidden_library_or_dest_root(Path(lib_norm), allow_temp=True)[0]:
                    continue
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
                    if any(is_disk_system_junk(p) or p.lower() == ".pre_restore_saves" for p in rel_parts):
                        return None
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
            "UBISOFT_SAVEGAMES",
            "USERPROFILE",
        ):
            return None
        if tok_u == "LOCALAPPDATA" and "\\temp\\" not in norm_lower:
            return None

    parts = [p for p in norm.split("\\") if p and not p.endswith(":")]
    if len(parts) < 2:
        return None
    if (
        parts[0].lower() in ("windows", "programdata")
        or any(is_disk_system_junk(p) or p.lower() == ".pre_restore_saves" for p in parts)
    ):
        return None
    if parts[0].lower() == "users":
        # Allow Temp-hosted library fixtures in tests, reject real user profile save trees
        if "\\temp\\" not in norm_lower:
            return None

    # Check explicit game library marker directories anywhere in the path
    m_marker = re.search(
        r"(?:^|\\)(?:games|giochi|xboxgames|repacks|epic games|gog games|gog galaxy\\games|ea games|origin games|amazon games\\library|battle\.net|steamapps\\common)\\([^\\]+\\.+)$",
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
    candidates: List[Path] = []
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
    candidates.extend(
        [
            roots["PROGRAMFILES_X86"] / "Steam" / "userdata",
            roots["PROGRAMFILES"] / "Steam" / "userdata",
        ]
    )
    for drv in get_local_drives():
        try:
            candidates.append(drv / "Steam" / "userdata")
            candidates.append(drv / "Program Files (x86)" / "Steam" / "userdata")
        except OSError:
            continue
    found: List[Path] = []
    seen: set[str] = set()
    for c in candidates:
        if _safe_is_dir(c):
            k = os.path.normcase(os.path.normpath(str(c)))
            if k not in seen:
                seen.add(k)
                found.append(c)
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
                    try:
                        if is_reparse_or_link(acc):
                            continue
                        if acc.is_dir(follow_symlinks=False) and acc.name.isdigit():
                            appids: set[str] = set()
                            try:
                                with os.scandir(acc.path) as app_it:
                                    for app_entry in app_it:
                                        try:
                                            if (
                                                not is_reparse_or_link(app_entry)
                                                and app_entry.is_dir(follow_symlinks=False)
                                                and app_entry.name.isdigit()
                                            ):
                                                appids.add(app_entry.name)
                                        except OSError:
                                            continue
                            except OSError:
                                pass
                            entries.append((udir, acc.name, appids))
                    except OSError:
                        continue
        except OSError:
            continue
    # Keep real Steam accounts (!= "0") ahead of anonymous/shared userdata\0 across all directories
    entries.sort(key=lambda item: (1 if item[1] == "0" else 0, item[1]))
    _STEAM_ACC_MAP_CACHE = (env_sig, now, entries)
    return entries


def remap_steam_userdata_path(
    path_str: str,
    preserve_explicit_account: bool = False,
) -> Optional[str]:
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

    # 1b. If the exact non-zero Steam account exists on this PC (even without <appid> yet),
    # always map back to that exact account instead of hijacking a different local Steam account.
    if acc_id and acc_id != "0":
        for udir, a_name, _ in acc_index:
            if a_name == acc_id:
                cand = udir / a_name / appid
                target = cand / rest if rest else cand
                return os.path.normpath(str(target))

    if preserve_explicit_account and acc_id:
        target_udir = userdata_dirs[0]
        for udir, a_name, _ in acc_index:
            if a_name == acc_id:
                target_udir = udir
                break
        cand = target_udir / acc_id / appid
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


def _find_local_ubisoft_savegames_dirs(use_registry: bool = True) -> List[Path]:
    """Locate existing Ubisoft Connect savegames directories (Registry InstallDir + standard paths, 5s cache)."""
    global _UBISOFT_SAVEGAMES_CACHE
    env_sig = (
        os.environ.get("ProgramFiles(x86)", ""),
        os.environ.get("ProgramFiles", ""),
    )
    now = time.monotonic()
    if (
        use_registry
        and _UBISOFT_SAVEGAMES_CACHE is not None
        and _UBISOFT_SAVEGAMES_CACHE[0] == env_sig
        and (now - _UBISOFT_SAVEGAMES_CACHE[1]) < 5.0
    ):
        return list(_UBISOFT_SAVEGAMES_CACHE[2])

    roots = get_windows_roots()
    candidates: List[Path] = []
    if os.name == "nt" and use_registry:
        try:
            import winreg

            for hive, subkey, val_name in (
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Ubisoft\Launcher", "InstallDir"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Ubisoft\Launcher", "InstallDir"),
                (winreg.HKEY_CURRENT_USER, r"Software\Ubisoft\Launcher", "InstallDir"),
            ):
                try:
                    with winreg.OpenKey(hive, subkey) as k:
                        val, _ = winreg.QueryValueEx(k, val_name)
                        if val:
                            candidates.append(Path(str(val).strip()) / "savegames")
                except OSError:
                    continue
        except Exception:
            pass
    candidates.extend(
        [
            roots["PROGRAMFILES_X86"] / "Ubisoft" / "Ubisoft Game Launcher" / "savegames",
            roots["PROGRAMFILES"] / "Ubisoft" / "Ubisoft Game Launcher" / "savegames",
            roots["PROGRAMFILES_X86"] / "Ubisoft" / "Ubisoft Connect" / "savegames",
            roots["PROGRAMFILES"] / "Ubisoft" / "Ubisoft Connect" / "savegames",
            roots["PROGRAMFILES_X86"] / "Ubisoft Connect" / "savegames",
            roots["PROGRAMFILES"] / "Ubisoft Connect" / "savegames",
        ]
    )
    for drv in get_local_drives():
        try:
            candidates.append(drv / "Ubisoft" / "Ubisoft Game Launcher" / "savegames")
            candidates.append(drv / "Ubisoft Game Launcher" / "savegames")
            candidates.append(drv / "Ubisoft" / "Ubisoft Connect" / "savegames")
            candidates.append(drv / "Ubisoft Connect" / "savegames")
            candidates.append(drv / "Program Files (x86)" / "Ubisoft" / "Ubisoft Game Launcher" / "savegames")
            candidates.append(drv / "Program Files (x86)" / "Ubisoft" / "Ubisoft Connect" / "savegames")
        except OSError:
            continue

    found: List[Path] = []
    seen: set[str] = set()
    for c in candidates:
        if _safe_is_dir(c) and not is_reparse_or_link(c):
            k = os.path.normcase(os.path.normpath(str(c)))
            if k not in seen:
                seen.add(k)
                found.append(c)
    if use_registry:
        _UBISOFT_SAVEGAMES_CACHE = (env_sig, now, found)
    return list(found)


def _get_ubisoft_accounts_index() -> List[Tuple[Path, str, set[str]]]:
    """Return cached list of (savegames_dir, user_uuid, {game_id, ...}) across local Ubisoft Connect folders."""
    global _UBISOFT_ACC_MAP_CACHE
    env_sig = (
        os.environ.get("ProgramFiles(x86)", ""),
        os.environ.get("ProgramFiles", ""),
    )
    now = time.monotonic()
    if (
        _UBISOFT_ACC_MAP_CACHE is not None
        and _UBISOFT_ACC_MAP_CACHE[0] == env_sig
        and (now - _UBISOFT_ACC_MAP_CACHE[1]) < 5.0
    ):
        return _UBISOFT_ACC_MAP_CACHE[2]

    sdirs = _find_local_ubisoft_savegames_dirs()
    entries: List[Tuple[Path, str, set[str]]] = []
    for sdir in sdirs:
        try:
            with os.scandir(sdir) as it:
                for acc in it:
                    try:
                        if is_reparse_or_link(acc) or acc.name.startswith(".") or not acc.is_dir(follow_symlinks=False):
                            continue
                        gids: set[str] = set()
                        try:
                            with os.scandir(acc.path) as g_it:
                                for g_de in g_it:
                                    try:
                                        if (
                                            not is_reparse_or_link(g_de)
                                            and g_de.is_dir(follow_symlinks=False)
                                            and not g_de.name.startswith(".")
                                        ):
                                            gids.add(g_de.name.lower())
                                    except OSError:
                                        continue
                        except OSError:
                            pass
                        entries.append((sdir, acc.name, gids))
                    except OSError:
                        continue
        except OSError:
            continue
    entries.sort(key=lambda item: item[1].lower())
    _UBISOFT_ACC_MAP_CACHE = (env_sig, now, entries)
    return entries


def remap_ubisoft_savegames_path(
    path_str: str,
    preserve_explicit_account: bool = False,
) -> Optional[str]:
    """
    Remap '%UBISOFT_SAVEGAMES%\\<uuid>\\<game_id>...' or
    '...\\Ubisoft Game Launcher\\savegames\\<uuid>\\<game_id>...' to this PC's Ubisoft Connect profile.
    """
    if not path_str:
        return None
    s = path_str.strip().replace("/", "\\")
    orig_uuid: Optional[str] = None
    game_id: Optional[str] = None
    rest: str = ""

    m_tok = re.match(r"^%UBISOFT_SAVEGAMES%\\([^\\]+)\\([^\\]+)(?:\\(.*))?$", s, flags=re.IGNORECASE)
    if m_tok:
        orig_uuid = m_tok.group(1)
        game_id = m_tok.group(2)
        rest = m_tok.group(3) or ""
    else:
        m_raw = re.search(
            r"(?:^|\\)(?:ubisoft game launcher|ubisoft connect)\\savegames\\([^\\]+)\\([^\\]+)(?:\\(.*))?$",
            s,
            flags=re.IGNORECASE,
        )
        if m_raw:
            orig_uuid = m_raw.group(1)
            game_id = m_raw.group(2)
            rest = m_raw.group(3) or ""

    if not game_id:
        return None

    sdirs = _find_local_ubisoft_savegames_dirs()
    if not sdirs:
        return None

    acc_index = _get_ubisoft_accounts_index()
    orig_uuid_low = (orig_uuid or "").lower()
    game_id_low = game_id.lower()

    # 1. Exact (user_uuid, game_id) match on this PC
    if orig_uuid_low:
        for sdir, a_name, gids in acc_index:
            if a_name.lower() == orig_uuid_low and game_id_low in gids:
                cand = sdir / a_name / game_id
                target = cand / rest if rest else cand
                return os.path.normpath(str(target))

    # 1b. Exact user_uuid exists on this PC (never hijack a sibling profile)
    if orig_uuid_low:
        for sdir, a_name, _ in acc_index:
            if a_name.lower() == orig_uuid_low:
                cand = sdir / a_name / game_id
                target = cand / rest if rest else cand
                return os.path.normpath(str(target))

    if preserve_explicit_account and orig_uuid:
        cand = sdirs[0] / orig_uuid / game_id
        target = cand / rest if rest else cand
        return os.path.normpath(str(target))

    # 2. Any local Ubisoft profile that already has <game_id>
    for sdir, a_name, gids in acc_index:
        if game_id_low in gids:
            cand = sdir / a_name / game_id
            target = cand / rest if rest else cand
            return os.path.normpath(str(target))

    # 3. Primary local Ubisoft profile on this PC
    if acc_index:
        sdir, a_name, _ = acc_index[0]
        cand = sdir / a_name / game_id
        target = cand / rest if rest else cand
        return os.path.normpath(str(target))
    if orig_uuid:
        cand = sdirs[0] / orig_uuid / game_id
        target = cand / rest if rest else cand
        return os.path.normpath(str(target))
    return None


def _get_standard_drive_library_roots() -> List[Path]:
    """Return existing standard game library folders on local drives (cached for 5s)."""
    global _STD_LIB_ROOTS_CACHE
    now = time.monotonic()
    if _STD_LIB_ROOTS_CACHE is not None and (now - _STD_LIB_ROOTS_CACHE[0]) < 5.0:
        return list(_STD_LIB_ROOTS_CACHE[1])

    roots: List[Path] = []
    for drv in get_local_drives():
        try:
            for sub in (
                "Games",
                "Giochi",
                "Game",
                "XboxGames",
                "Epic Games",
                "GOG Games",
                "GOG Galaxy\\Games",
                "EA Games",
                "Origin Games",
                "Amazon Games\\Library",
                "Battle.net",
                "SteamLibrary\\steamapps\\common",
            ):
                cand_root = drv / sub
                if _safe_is_dir(cand_root):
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
                try:
                    if is_reparse_or_link(item) or is_disk_system_junk(item.name):
                        continue
                    if item.is_dir(follow_symlinks=False):
                        children[item.name.lower()] = item.path
                except OSError:
                    continue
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


def _kfm_documents_fallback(candidate_path: str, roots: dict[str, Path]) -> Optional[str]:
    """Bidirectional OneDrive KFM fallback between %DOCUMENTS%, %USERPROFILE%\\Documents, and %ONEDRIVE%\\Documents."""
    if not candidate_path:
        return None
    norm = os.path.normpath(candidate_path)
    norm_lower = os.path.normcase(norm)

    docs_base = roots.get("DOCUMENTS")
    up_base = roots.get("USERPROFILE")
    od_base = roots.get("ONEDRIVE")

    up_docs = (up_base / "Documents") if up_base is not None else None
    od_docs = (od_base / "Documents") if od_base is not None else None

    bases = [b for b in (docs_base, up_docs, od_docs) if b is not None]
    for src_base in bases:
        src_norm = os.path.normpath(str(src_base))
        src_lower = os.path.normcase(src_norm)
        if not norm_lower.startswith(src_lower + os.sep):
            continue
        rel = norm[len(src_norm) + 1 :]
        if not rel:
            continue
        for alt_base in bases:
            alt_norm = os.path.normpath(str(alt_base))
            if os.path.normcase(alt_norm) == src_lower:
                continue
            cand = Path(alt_norm) / rel
            if _safe_exists(cand):
                return os.path.normpath(str(cand))
    return None


def decode_portable_path(
    stored_path: str,
    game_library_roots: Optional[Iterable[str]] = None,
    preserve_explicit_account: bool = False,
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
        remapped_steam = remap_steam_userdata_path(s, preserve_explicit_account=preserve_explicit_account)
        if remapped_steam is not None:
            return remapped_steam

    if s.upper().startswith("%UBISOFT_SAVEGAMES%"):
        remapped_ubi = remap_ubisoft_savegames_path(s, preserve_explicit_account=preserve_explicit_account)
        if remapped_ubi is not None:
            return remapped_ubi

    token_match = re.match(r"^%([A-Za-z0-9_]+)%([\\/].*)?$", s)
    if token_match:
        tok = token_match.group(1).upper()
        rest = (token_match.group(2) or "").lstrip("\\/")
        base = roots.get(tok)
        if base is not None:
            resolved = os.path.normpath(str(base / rest)) if rest else os.path.normpath(str(base))
            if not _safe_exists(Path(resolved)):
                if tok in ("DOCUMENTS", "USERPROFILE", "ONEDRIVE"):
                    kfm_alt = _kfm_documents_fallback(resolved, roots)
                    if kfm_alt is not None:
                        return kfm_alt
                remapped_br = remap_minecraft_bedrock_path(
                    resolved, roots, preserve_explicit_account=preserve_explicit_account
                )
                if remapped_br is not None:
                    return remapped_br
                remapped_steam = remap_steam_userdata_path(
                    resolved, preserve_explicit_account=preserve_explicit_account
                )
                if remapped_steam is not None:
                    return remapped_steam
                remapped_ubi = remap_ubisoft_savegames_path(
                    resolved, preserve_explicit_account=preserve_explicit_account
                )
                if remapped_ubi is not None:
                    return remapped_ubi
                if tok in ("PROGRAMFILES", "PROGRAMFILES_X86"):
                    remapped_lib = remap_game_library_path(resolved, game_library_roots=game_library_roots)
                    if remapped_lib is not None:
                        return remapped_lib
            return resolved

    expanded = os.path.normpath(os.path.expandvars(s))

    if _safe_exists(Path(expanded)):
        return expanded

    kfm_expanded = _kfm_documents_fallback(expanded, roots)
    if kfm_expanded is not None:
        return kfm_expanded

    remapped_user = remap_foreign_user_path(expanded, roots)
    if remapped_user is not None:
        if _safe_exists(Path(remapped_user)):
            return remapped_user
        kfm_remapped = _kfm_documents_fallback(remapped_user, roots)
        if kfm_remapped is not None:
            return kfm_remapped
        remapped_br = remap_minecraft_bedrock_path(
            remapped_user, roots, preserve_explicit_account=preserve_explicit_account
        )
        if remapped_br is not None:
            return remapped_br
        return remapped_user

    remapped_br = remap_minecraft_bedrock_path(
        expanded, roots, preserve_explicit_account=preserve_explicit_account
    )
    if remapped_br is not None:
        return remapped_br

    remapped_steam = remap_steam_userdata_path(
        expanded, preserve_explicit_account=preserve_explicit_account
    )
    if remapped_steam is not None:
        return remapped_steam

    remapped_ubi = remap_ubisoft_savegames_path(
        expanded, preserve_explicit_account=preserve_explicit_account
    )
    if remapped_ubi is not None:
        return remapped_ubi

    remapped_lib = remap_game_library_path(expanded, game_library_roots=game_library_roots)
    if remapped_lib is not None:
        return remapped_lib

    return expanded


def stable_entry_id(source_path: Path | str) -> str:
    """Compute deterministic short SHA-1 ID for a save directory path."""
    norm = os.path.normcase(os.path.normpath(str(source_path)))
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]


_BEDROCK_XUID_RE = re.compile(
    r"^(.*?\\[^\\]+\\users)\\(\d+)\\(games\\com\.mojang(?:\\.*)?)$",
    flags=re.IGNORECASE,
)


def remap_minecraft_bedrock_path(
    path_str: str,
    roots: Optional[dict[str, Path]] = None,
    preserve_explicit_account: bool = False,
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

    # Re-anchor users_dir under this PC's roaming/local AppData if path came from another machine/drive
    if not _safe_is_dir(users_dir):
        r = roots or get_windows_roots()
        base_name = users_dir.parent.name
        for root_key in ("APPDATA", "LOCALAPPDATA"):
            base_root = r.get(root_key)
            if base_root is None:
                continue
            cand_users = base_root / base_name / "Users"
            if _safe_is_dir(cand_users):
                users_dir = cand_users
                break

    if not _safe_is_dir(users_dir):
        return None

    exact_user_dir = users_dir / orig_xuid
    if _safe_is_dir(exact_user_dir):
        cand = exact_user_dir / tail
        return os.path.normpath(str(cand))

    if preserve_explicit_account and orig_xuid:
        return os.path.normpath(str(users_dir / orig_xuid / tail))

    try:
        numeric_users = sorted(
            d.name for d in users_dir.iterdir() if _safe_is_dir(d) and not is_reparse_or_link(d) and d.name.isdigit()
        )
    except OSError:
        numeric_users = []

    if numeric_users:
        # Prefer numeric XUID account that already has this exact world/subfolder
        for uid in numeric_users:
            cand = users_dir / uid / tail
            if _safe_exists(cand):
                return os.path.normpath(str(cand))
        return os.path.normpath(str(users_dir / numeric_users[0] / tail))
    return None


def extract_bedrock_xuid_agnostic_key(raw_path: str) -> Optional[str]:
    """Return secondary Bedrock cross-PC match key independent of numeric XUID."""
    if not raw_path:
        return None
    norm = os.path.normcase(os.path.normpath(raw_path.replace("/", "\\")))
    m = re.search(
        r"(?:^|\\)([^\\]+\\users)\\(\d+)\\(games\\com\.mojang(?:\\.*)?)$",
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
