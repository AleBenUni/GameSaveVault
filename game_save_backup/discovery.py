"""Automatic discovery of official, emulated, portable, and heuristic game save folders."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

from .grouping import (
    APPID_TO_CANONICAL_NAME,
    KNOWN_GAME_CATALOG,
    is_recognized_known_game,
    normalize_alnum_key,
    resolve_canonical_game_info,
    set_runtime_game_aliases,
)
from .minecraft_utils import (
    is_ignored_temp_or_safety_dir,
    read_bedrock_world_name,
)
from .models import EntryStatus, SaveEntry, SourceType
from .path_utils import (
    get_local_drives,
    is_reparse_or_link,
    resolve_known_documents_dir,
    stable_entry_id,
)
from .steam_resolver import SteamResolver


@dataclass
class SystemRoots:
    """Windows base paths used during save discovery (injectable for tests)."""

    user_profile: Path
    documents: Path
    local_appdata: Path
    locallow_appdata: Path
    roaming_appdata: Path
    saved_games: Path
    public_documents: Path
    program_files_x86: Path
    program_files: Path

    @classmethod
    def from_environment(cls) -> "SystemRoots":
        user_profile = Path(os.environ.get("USERPROFILE", str(Path.home())))
        local = Path(os.environ.get("LOCALAPPDATA", str(user_profile / "AppData" / "Local")))
        roaming = Path(os.environ.get("APPDATA", str(user_profile / "AppData" / "Roaming")))
        locallow = local.parent / "LocalLow"
        public = Path(os.environ.get("PUBLIC", r"C:\Users\Public"))
        pf86 = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        documents = resolve_known_documents_dir(user_profile)

        return cls(
            user_profile=user_profile,
            documents=documents,
            local_appdata=local,
            locallow_appdata=locallow,
            roaming_appdata=roaming,
            saved_games=user_profile / "Saved Games",
            public_documents=public / "Documents",
            program_files_x86=pf86,
            program_files=pf,
        )

    def document_roots(self) -> List[Path]:
        """Return primary Documents root plus legacy %USERPROFILE%\\Documents when distinct (OneDrive KFM)."""
        roots: List[Path] = [self.documents]
        fallback_docs = self.user_profile / "Documents"
        try:
            real_primary = os.path.normcase(os.path.realpath(str(self.documents)))
            real_fallback = os.path.normcase(os.path.realpath(str(fallback_docs)))
            if real_fallback != real_primary and _safe_is_dir(fallback_docs):
                roots.append(fallback_docs)
        except OSError:
            pass
        return roots


# Pre-populated game folders from the user's baseline script (checked dynamically if present)
SEED_FOLDERS: Dict[str, List[str]] = {
    "Documents": [
        "Assetto Corsa",
        "CD Projekt Red",
        "MOD",
        "Teardown",
        "TheLongDrive",
        "TrackdayR",
        "TrailMakers",
    ],
    "Local": [
        "AcTools Content Manager",
        "BeamNG",
        "CarDealerSimulator",
        "CD Projekt Red",
        "Colossal Order",
        "Daedalic Entertainment GmbH",
        "F1Manager24",
        "FortniteGame",
        "ForzaHorizon5",
        "ForzaHorizon6",
        "Frontier Developments",
        "Goat2",
        "GSS2",
        "Honeycomb",
        "motogp20",
        "motogp21",
        "motogp22",
        "motogp23",
        "motogp24",
        "motogp25",
        "motogp26",
        "ride4",
        "ride5",
        "ride6",
        "Teardown",
        "TT Isle of Man Ride on the Edge 3",
    ],
    "LocalLow": [
        "Abyte Entertainment",
        "Animal Shelter Team",
        "Bennett Foddy",
        "Colossal Order",
        "Daedalic Entertainment GmbH",
        "Dream Parable",
        "Dry Cactus",
        "Epic Games Publishing",
        "Flashbulb",
        "Genesz",
        "mkarpenko",
        "Ndemic Creations",
        "Playsport Games",
        "Red Dot Games",
        "Redbeet Interactive",
        "Squad",
        "Studio14b",
        "TDR",
        "The Irregular Corp",
    ],
    "Roaming": [
        "RiMS Racing",
        "TT Isle of Man Ride on the Edge 3",
    ],
    "SavedGames": [
        "CD Projekt Red",
        "Frontier Developments",
    ],
}

# Studio / publisher parent folders whose subdirectories are the actual individual games
STUDIO_CONTAINER_FOLDERS: Set[str] = {
    "cd projekt red",
    "colossal order",
    "daedalic entertainment gmbh",
    "frontier developments",
    "abyte entertainment",
    "animal shelter team",
    "bennett foddy",
    "dream parable",
    "dry cactus",
    "epic games publishing",
    "flashbulb",
    "genesz",
    "ndemic creations",
    "playsport games",
    "red dot games",
    "redbeet interactive",
    "squad",
    "tdr",
    "the irregular corp",
    "mkarpenko",
    "studio14b",
    "marmalade game studio",
}

#Subfolders inside studio/LocalLow directories that are NOT game titles
NON_GAME_STUDIO_SUBFOLDERS: Set[str] = {
    "unity",
    "crashes",
    "crashdumps",
    "crashreports",
    "logs",
    "log",
    "cache",
    "caches",
    "temp",
    "tmp",
    "ksplauncher",
    "launcher",
    "reportqueue",
    "galaxy",
    "webview2",
    "ebwebview",
    "dlss",
    "benchmarkresults",
    "backups",
    ".sentry-native",
}

# Non-game subtrees skipped during heuristic traversal so cache/crash dirs don't consume scan budget or trigger hits
NON_GAME_SUBTREE_DIRS: Set[str] = {
    "cache",
    "caches",
    "shadercache",
    "shader cache",
    "d3dscache",
    "gpucache",
    "grshadercache",
    "code cache",
    "dawncache",
    "graphitedawncache",
    "logs",
    "log",
    "crashes",
    "crashdumps",
    "crashreports",
    "crashreportclient",
    ".sentry-native",
    "temp",
    "tmp",
    "webview2",
    "ebwebview",
    "cef",
    "telemetry",
    "analytics",
    "reportqueue",
    "locales",
    "redist",
    "__pycache__",
    "node_modules",
    "dlss",
    "benchmarkresults",
}

# Known non-game folders ignored by the heuristic scanner
IGNORED_VENDOR_NAMES: Set[str] = {
    "microsoft",
    "windows",
    "google",
    "mozilla",
    "firefox",
    "adobe",
    "nvidia",
    "nvidia corporation",
    "amd",
    "ati",
    "intel",
    "python",
    "pip",
    "uv",
    "npm",
    "npm-cache",
    "yarn",
    "node_modules",
    "jetbrains",
    "visual studio",
    "visualstudio",
    "vscode",
    "code",
    "cursor",
    "discord",
    "discordptb",
    "spotify",
    "telegram desktop",
    "whatsapp",
    "slack",
    "zoom",
    "onedrive",
    "dropbox",
    "icloud",
    "temp",
    "tmp",
    "crashdumps",
    "d3dscache",
    "packages",
    "programs",
    "connecteddevicesplatform",
    "elevateddiagnostics",
    "peerdistrep",
    "peerdistrepub",
    "publisher",
    "publishers",
    "squirreltemp",
    "CEF",
    "cef",
    "electron",
    "updater",
    "logitech",
    "razer",
    "corsair",
    "steelseries",
    "realtek",
    "valve",
    "steam",
    "epicgameslauncher",
    "epic games",
    "epic",
    "ubisoft game launcher",
    "ea",
    "origin",
    "battle.net",
    "blizzard",
    "riot games",
    "gog.com",
    "redengine",
    "ksplauncher",
    "yuzu",
    "citra",
    "7-zip",
    "winrar",
    "vlc",
    "obs-studio",
    "git",
    "github",
    "docker",
    "wsl",
    "antigravity",
    "antigravity-updater",
    ".gemini",
    ".vscode",
    ".git",
    "desktop.ini",
    "my music",
    "my pictures",
    "my videos",
    "immagini",
    "musica",
    "video",
    "feedbackhub",
    "windowsapps",
    "fontcache",
    "iconcache",
    "application data",
    "dati applicazioni",
    "cronologia",
    "history",
    "cache",
    "caches",
    "shader cache",
    "shadercache",
    "dxgi",
    "gamesavebackup",
    "gamesavesbackup",
    "gamesavevault",
    "gamesave manager",
    "identities",
    "network",
    "speech",
    "themes",
    "default",
    "com.docker.cli",
    "powertoys",
    "everything",
    "notepad++",
    "audacity",
    "blender foundation",
    "libreoffice",
    "office",
    "edge",
    "brave",
    "opera",
    "vivaldi",
    "java",
    "oracle",
    "sun",
    "dotnet",
    ".dotnet",
    "nuget",
    "pyinstaller",
    "customtkinter",
    "crashreportclient",
    "unrealengine",
    "unrealenginelauncher",
    "wemod",
    "wand",
    "whirlwindfx",
    "moza",
    "moza pit house",
    "moza racing",
    "moza firmware manager",
    "moza updater",
    "motec",
    "qbittorrent",
    "jdownloader 2",
    "filezilla",
    "malwarebytes",
    "mbam",
    "ghelper",
    "geek uninstaller",
    "rapidcrc",
    "upscayl",
    "upscayl-updater",
    "vencord",
    "easyanticheat",
    "sentry",
    "dlss swapper",
    "dji studio",
    "frameview",
    "asus",
    "asus_framework",
    "creative",
    "creative_technology_ltd",
    "cisco packet tracer",
    "packettracer",
    "embarcadero",
    "eclipse",
    "digidna",
    "amuletteam",
    "deskreen",
    "samsung",
    "abb industrial it",
    "asp.net",
    "awstoolkit",
    "patch_my_pc,_llc",
    "gnupg",
    "winsparkle",
    "install4j",
    "virtualstore",
    "toastnotificationmanagercompat",
    "vortxengine",
    "ryuuopensteamtool",
    "fh6allinonetrainer",
    "forza_mods_aio",
    "f1-2022_steam_client",
    "revolusound mod manager",
    "modelli di office personalizzati",
    "my cheat tables",
    "scan",
    "sidesync",
    "gameanalytics",
    "slickui",
    "splash",
    "apps",
    "comms",
    "dbg",
    "neo",
    "acloader",
    "acsdkinslog",
    "downloaded installations",
    "package cache",
    "temporary internet files",
    "windowsoobeapphost",
    "firebase-heartbeat",
    "__firapp_default",
    "com.bridge.dev",
    "com.ryuu.manifest-tool",
    "google-vscode-extension",
    "vscode-beggar",
    "cloud-code",
    "unmined",
    "dolphin emulator",
    "rstudio",
    "godot",
    "renpy",
    "ryujinx",
    "citra-emu",
    "azahar",
    "prismlauncher",
    "modrinthapp",
}

# Known Windows Store / System packages that are NOT games
IGNORED_UWP_PREFIXES: Tuple[str, ...] = (
    "microsoft.windows",
    "microsoft.ui.",
    "microsoft.vclibs",
    "microsoft.net",
    "microsoft.heif",
    "microsoft.webp",
    "microsoft.vp9",
    "microsoft.av1",
    "microsoft.desktopappinstaller",
    "microsoft.storepurchaseapp",
    "microsoft.windowscalculator",
    "microsoft.windowsnotepad",
    "microsoft.paint",
    "microsoft.screensketch",
    "microsoft.windowsterminal",
    "microsoft.yourphone",
    "microsoft.xboxgamingoverlay",
    "microsoft.gamingapp",
    "microsoft.gamingservices",
    "microsoft.xboxidentityprovider",
    "microsoft.edge",
    "microsoft.bing",
    "microsoft.zune",
    "microsoft.todos",
    "microsoft.outlookforwindows",
    "microsoft.office",
    "windows.",
    "nvidiacorp.",
    "appup.",
)

# Heuristic markers indicating a folder likely holds game saves
SAVE_DIR_KEYWORDS: Set[str] = {
    "save",
    "saves",
    "savegame",
    "savegames",
    "save_games",
    "savedata",
    "save_data",
    "autosave",
    "autosaves",
    "quicksave",
    "quicksaves",
    "manualsave",
    "manualsaves",
    "slots",
    "savefiles",
    "userprofiles",
    "playerprofiles",
    "profile",
    "profiles",
    "localprofile",
    "backendprofile",
    "playerprefs",
    "connectedstorage",
    "user_steamlocalstoragedirectory",
    "localstorage_shared",
    "snapshots",
    "career",
    "campaign",
    "worlds",
    "replays",
    "data (user)",
}

SAVE_FILE_EXTENSIONS: Set[str] = {
    ".sav",
    ".save",
    ".sl2",
    ".sl3",
    ".ess",
    ".fos",
    ".skse",
    ".rpgsave",
    ".rmmzsave",
    ".rxdata",
    ".rvdata",
    ".rvdata2",
    ".rpgmvo",
    ".sol",
    ".srm",
    ".mcr",
    ".mcworld",
    ".ue4save",
    ".gvas",
    ".es3",
    ".cgs",
    ".crp",
    ".career",
    ".sandbox",
    ".carauto",
    ".carchkpt",
    ".ctauto",
    ".ctchkpt",
    ".sandauto",
    ".chsthry",
    ".gls",
    ".sfs",
    ".loadmeta",
    ".tlds",
    ".rgd",
    ".profile",
    ".binary",
}

_DATA_FILE_EXTENSIONS: Set[str] = {
    ".json",
    ".xml",
    ".ini",
    ".cfg",
    ".dat",
    ".bin",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".bytes",
    ".toml",
    ".yaml",
    ".yml",
    ".data",
}

_SAVE_SUBDIR_NAME_RE = re.compile(
    r"^(?:auto|quick|manual|slot|campaign|career|world|profile|save)[_-]?(?:save|slot|game|profile)?[-_]?\d+$",
    flags=re.IGNORECASE,
)
_SAVE_FILENAME_RE = re.compile(
    r"^(?:auto|quick|manual|career|sandbox|world|slot|save|player|profile|campaign|progress|userconfig)"
    r"[_-]?(?:save|slot|game|file|data|backup|selections|settings)?[-_]?\d*"
    r"(?:\.(?:dat|bin|json|xml|db|sqlite|sqlite3|ini|cfg|sav|save|bak|bin\d*)|$)",
    flags=re.IGNORECASE,
)
_STEAM64_SEARCH_RE = re.compile(r"(?:^|[^0-9])(7656119\d{10})(?:[^0-9]|$)")
_MS_PROFILE_FILE_MARKERS: Set[str] = {
    "forzauserconfigselections",
    "lastusedprofile",
    "userconfigselections",
}

# Emulator folders inside %APPDATA%\Roaming where subfolders are per-game / AppID
ROAMING_EMU_APPID_ROOTS: Dict[str, str] = {
    "Goldberg SteamEmu Saves": "Goldberg SteamEmu",
    "GSE Saves": "Goldberg GSE",
    "Goldberg EOS Emu Saves": "Goldberg EOS",
    "Goldberg UplayEmu Saves": "Goldberg Uplay",
    "SmartSteamEmu": "SmartSteamEmu",
    "EMPRESS": "EMPRESS",
    "FLT": "FLT",
    "SKIDROW": "SKIDROW",
    "CPY_SAVES": "CPY",
    "OnlineFix": "OnlineFix",
    "CreamAPI": "CreamAPI",
    "VACE": "VACE",
}

ROAMING_STEAM_SUBEMU_ROOTS: Tuple[str, ...] = ("CODEX", "RUNE", "GOLDBERG", "EMPRESS", "FLT")

# Portable emulator folders inside a game's installation folder
PORTABLE_SAVE_DIR_NAMES: Tuple[str, ...] = (
    "ALI213",
    "3DMGAME",
    "Goldberg SteamEmu Saves",
    "GSE Saves",
    "SmartSteamEmu",
    "OfflineStorage",
    "Profile",
    "userdata",
    "Save",
    "Saves",
    "SaveGames",
    "SaveData",
)


def make_entry_id(source_path: Path) -> str:
    return stable_entry_id(source_path)


def normalize_path_key(path: Path | str) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def suggest_default_game_roots(steam_resolver: Optional[SteamResolver] = None) -> List[str]:
    """Return existing common game installation root directories on mounted local drives."""
    candidates: List[Path] = []
    for drive in get_local_drives():
        drive_letter = drive.drive[:1].upper()
        if not _safe_is_dir(drive):
            continue
        for sub in ("Games", "Giochi", "Game", "XboxGames", "Repacks"):
            p = drive / sub
            if _safe_is_dir(p):
                candidates.append(p)

        # On secondary drives (D:..Z:), check if games are stored directly in the drive root (e.g. G:\ and I:\)
        if drive_letter != "C":
            try:
                has_gaming_root = _safe_is_file(drive / ".GamingRoot")
                known_hits = 0
                with os.scandir(drive) as it:
                    for item in it:
                        if not item.is_dir(follow_symlinks=False):
                            continue
                        if normalize_alnum_key(item.name) in KNOWN_GAME_CATALOG:
                            known_hits += 1
                            if known_hits >= 2:
                                break
                if has_gaming_root or known_hits >= 2:
                    candidates.append(drive)
            except OSError:
                pass

    if steam_resolver is not None:
        for common in steam_resolver.steam_common_dirs:
            if _safe_is_dir(common):
                candidates.append(common)

    seen: Set[str] = set()
    result: List[str] = []
    for p in candidates:
        key = normalize_path_key(p)
        if key not in seen:
            seen.add(key)
            result.append(str(p))
    return result


class SaveDiscovery:
    """Scans system, launcher, emulator, game-install, and heuristic locations."""

    def __init__(
        self,
        roots: SystemRoots,
        steam_resolver: SteamResolver,
        excluded_roots: Optional[Iterable[str | Path]] = None,
    ) -> None:
        self.roots = roots
        self.steam_resolver = steam_resolver
        self._base_excluded_roots: List[str] = [str(r) for r in (excluded_roots or []) if r]
        self._excluded_keys: Set[str] = set()
        self._seen_paths: Set[str] = set()
        self._seen_realpaths: Set[str] = set()
        self._entries: List[SaveEntry] = []

    def _set_excluded_roots(self, extra_roots: Optional[Iterable[str | Path]] = None) -> None:
        self._excluded_keys.clear()
        combined: List[str | Path] = list(self._base_excluded_roots)
        if extra_roots:
            combined.extend(r for r in extra_roots if r)
        for item in combined:
            try:
                norm_k = normalize_path_key(item)
                if norm_k:
                    self._excluded_keys.add(norm_k)
                real_k = normalize_path_key(os.path.realpath(str(item)))
                if real_k:
                    self._excluded_keys.add(real_k)
            except OSError:
                continue

    def _is_inside_excluded(self, path_or_str: Path | str) -> bool:
        """Return True if path equals or is inside an excluded root (e.g. backup destination_dir)."""
        if not self._excluded_keys:
            return False
        candidates = [normalize_path_key(path_or_str)]
        try:
            rk = normalize_path_key(os.path.realpath(str(path_or_str)))
            if rk and rk != candidates[0]:
                candidates.append(rk)
        except OSError:
            pass
        for cand in candidates:
            for excl in self._excluded_keys:
                excl_clean = excl.rstrip("\\/")
                if cand == excl_clean or cand.startswith(excl_clean + os.sep):
                    return True
        return False

    def _overlaps_excluded(self, path_or_str: Path | str) -> bool:
        """Return True if path equals, is inside, or contains an excluded root (prevents recursive backup)."""
        if not self._excluded_keys:
            return False
        candidates = [normalize_path_key(path_or_str)]
        try:
            rk = normalize_path_key(os.path.realpath(str(path_or_str)))
            if rk and rk != candidates[0]:
                candidates.append(rk)
        except OSError:
            pass
        for cand in candidates:
            cand_clean = cand.rstrip("\\/")
            for excl in self._excluded_keys:
                excl_clean = excl.rstrip("\\/")
                if (
                    cand_clean == excl_clean
                    or cand_clean.startswith(excl_clean + os.sep)
                    or excl_clean.startswith(cand_clean + os.sep)
                ):
                    return True
        return False

    def _overlaps_seen_path(self, path_or_str: Path | str) -> bool:
        """Return True if path (or its realpath target) equals, contains, or is inside any registered entry."""
        key = normalize_path_key(path_or_str)
        if key in self._seen_paths:
            return True
        key_pref = key + os.sep
        for seen in self._seen_paths:
            if seen.startswith(key_pref) or key.startswith(seen + os.sep):
                return True
        try:
            real_key = normalize_path_key(os.path.realpath(str(path_or_str)))
        except OSError:
            real_key = key
        if real_key in self._seen_realpaths:
            return True
        real_pref = real_key + os.sep
        for seen_r in self._seen_realpaths:
            if seen_r.startswith(real_pref) or real_key.startswith(seen_r + os.sep):
                return True
        return False

    def discover_all(
        self,
        game_library_roots: Optional[List[str]] = None,
        *,
        enable_heuristics: bool = True,
        excluded_roots: Optional[Iterable[str | Path]] = None,
    ) -> List[SaveEntry]:
        self._seen_paths.clear()
        self._seen_realpaths.clear()
        self._entries.clear()
        self._set_excluded_roots(excluded_roots)

        # 1. Dedicated & official platforms
        self._discover_minecraft()
        self._discover_steam_userdata()
        self._discover_ubisoft()
        self._discover_uwp_xbox()

        # 2. Standalone / DRM-Free / SteamEmu in Roaming & Public\Documents & Documents + Console Emulators (Yuzu/Ryujinx/Citra)
        self._discover_roaming_emulators()
        self._discover_public_and_docs_emulators()
        self._discover_console_emulators()

        # 3. Portable emulators inside game installation folders ("percorso dell'app")
        for lib_root_str in game_library_roots or []:
            lib_root = Path(lib_root_str)
            if _safe_is_dir(lib_root) and not is_reparse_or_link(lib_root) and not self._is_inside_excluded(lib_root):
                self._discover_in_game_library(lib_root)

        # 4. User seed list + high-confidence game folders (My Games, Saved Games)
        self._discover_seed_folders()
        self._discover_my_games_and_saved_games()

        # Register dynamic aliases from Steam manifests, cache, and discovered titles
        # so engine-suffixed folders (e.g. '<GameTitle>Game') auto-match and promote automatically.
        dynamic_pairs: List[Tuple[str, Optional[str]]] = []
        for aid, sname in self.steam_resolver._local_names.items():
            dynamic_pairs.append((sname, aid))
        for aid, sname in self.steam_resolver._cache.items():
            dynamic_pairs.append((sname, aid))
        for ent in self._entries:
            dynamic_pairs.append((ent.name, ent.appid))
        set_runtime_game_aliases(dynamic_pairs)

        # 5. Heuristic scan for unknown games in Documents / AppData
        if enable_heuristics:
            self._discover_heuristic_candidates()

        return list(self._entries)

    def _add_entry(
        self,
        name: str,
        path: Path,
        source_type: SourceType,
        root_label: str,
        *,
        selected: bool = True,
        is_candidate: bool = False,
        appid: Optional[str] = None,
        notes: str = "",
    ) -> None:
        try:
            resolved_str = os.path.normpath(str(path))
        except OSError:
            return

        resolved_path = Path(resolved_str)
        if is_ignored_temp_or_safety_dir(resolved_path.name):
            return
        if is_reparse_or_link(resolved_path):
            return
        if self._overlaps_excluded(resolved_str):
            return

        key = normalize_path_key(resolved_str)
        if self._overlaps_seen_path(resolved_str):
            return
        if not _safe_is_dir(resolved_path):
            return

        if not self._dir_has_any_content(resolved_path):
            return

        self._seen_paths.add(key)
        try:
            self._seen_realpaths.add(normalize_path_key(os.path.realpath(resolved_str)))
        except OSError:
            self._seen_realpaths.add(key)
        self._entries.append(
            SaveEntry(
                entry_id=make_entry_id(resolved_path),
                name=name,
                source_path=resolved_str,
                source_type=source_type,
                root_label=root_label,
                selected=selected,
                is_candidate=is_candidate,
                appid=appid,
                notes=notes,
                status=EntryStatus.CANDIDATE if is_candidate else EntryStatus.READY,
            )
        )

    def _add_folder_or_studio_children(
        self,
        folder_path: Path,
        root_label: str,
        source_type: SourceType,
        *,
        selected: bool = True,
        is_candidate: bool = False,
        notes: str = "",
    ) -> None:
        """If folder_path is a studio container (e.g. 'CD Projekt Red', 'Colossal Order', 'Red Dot Games'),
        add its per-game subdirectories instead of lumping the studio into one generic card.
        Also resolves canonical game titles and Steam AppIDs for raw folder names (e.g. 'motogp20' -> 'MotoGP 20').
        """
        if not _safe_is_dir(folder_path) or is_reparse_or_link(folder_path) or self._is_inside_excluded(folder_path):
            return

        folder_name = folder_path.name
        folder_lower = folder_name.lower()

        if folder_lower in ("redengine", "gog.com", "ksplauncher"):
            return

        is_known_studio = folder_lower in STUDIO_CONTAINER_FOLDERS

        # In AppData/LocalLow or Saved Games, studios almost always group <CompanyName>\<GameName>
        is_unity_company_container = False
        lbl_low = root_label.lower()
        try:
            raw_entries = list(os.scandir(folder_path))
        except OSError:
            raw_entries = []
        child_dirs = sorted(
            (
                Path(c.path)
                for c in raw_entries
                if c.is_dir(follow_symlinks=False)
                and not is_reparse_or_link(c)
                and not self._is_inside_excluded(c.path)
                and c.name.lower() not in NON_GAME_STUDIO_SUBFOLDERS
                and c.name.lower() not in IGNORED_VENDOR_NAMES
                and not c.name.startswith(".")
                and not is_ignored_temp_or_safety_dir(c.name)
            ),
            key=lambda p: p.name.lower(),
        )
        if not is_known_studio and ("locallow" in lbl_low or "saved games" in lbl_low):
            if normalize_alnum_key(folder_name) not in KNOWN_GAME_CATALOG:
                has_direct_save = any(
                    e.is_file(follow_symlinks=False)
                    and (
                        Path(e.name).suffix.lower() in SAVE_FILE_EXTENSIONS
                        or _SAVE_FILENAME_RE.match(e.name)
                        or e.name.lower() == "steam_autocloud.vdf"
                    )
                    for e in raw_entries
                )
                if (
                    not has_direct_save
                    and 1 <= len(child_dirs) <= 12
                    and not self._has_single_game_child_layout(
                        child_dirs, folder_name, is_known_studio=False, allow_name_prefix=False
                    )
                ):
                    is_unity_company_container = True

        if (is_known_studio or is_unity_company_container) and child_dirs:
            # Guard even known studios (e.g. 'Squad') if their Local folder holds single-game Unreal/save subdirs
            if not (
                is_known_studio
                and any(s.name.lower() in ("saved", "savegames", "config") or self._is_save_dir_name(s.name.lower()) for s in child_dirs)
            ):
                added_any_child = False
                for child in child_dirs:
                    if not self._dir_has_any_content(child):
                        continue
                    pretty_title, resolved_appid = resolve_canonical_game_info(child.name)
                    sub_label = f"{root_label}/{folder_name}"
                    # Keep note if child is a specific variant (e.g. Backup or Demo)
                    variant_suffix = ""
                    if "backup" in child.name.lower():
                        variant_suffix = " - Backup"
                    elif "demo" in child.name.lower():
                        variant_suffix = " - Demo"
                    self._add_entry(
                        f"{pretty_title} ({sub_label}{variant_suffix})",
                        child,
                        source_type,
                        sub_label,
                        selected=selected,
                        is_candidate=is_candidate,
                        appid=resolved_appid,
                        notes=notes,
                    )
                    added_any_child = True

                if added_any_child:
                    return

        # Standard single-game folder (or studio folder with files directly in root)
        pretty_title, resolved_appid = resolve_canonical_game_info(folder_name)
        self._add_entry(
            f"{pretty_title} ({root_label})",
            folder_path,
            source_type,
            root_label,
            selected=selected,
            is_candidate=is_candidate,
            appid=resolved_appid,
            notes=notes,
        )

    @staticmethod
    def _dir_has_any_content(path: Path, max_depth: int = 10) -> bool:
        """Return True if directory contains at least one file within bounded depth."""
        stack: List[Tuple[Path, int]] = [(path, 0)]
        while stack:
            cur, depth = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for item in it:
                        if is_reparse_or_link(item):
                            continue
                        if item.is_file(follow_symlinks=False):
                            return True
                        if item.is_dir(follow_symlinks=False) and depth < max_depth:
                            stack.append((Path(item.path), depth + 1))
            except OSError:
                continue
        return False

    def _resolve_appid_label(self, appid: str, prefix: str) -> str:
        resolved = self.steam_resolver.resolve_local_only(appid)
        if not resolved and appid in APPID_TO_CANONICAL_NAME:
            resolved = APPID_TO_CANONICAL_NAME[appid]
        if resolved:
            pretty, _ = resolve_canonical_game_info(resolved, appid)
            return f"{pretty} ({prefix} - {appid})"
        return f"AppID {appid} ({prefix})"

    # ------------------------------------------------------------------
    # 1. Official launchers & Minecraft (per-world isolated discovery)
    # ------------------------------------------------------------------
    def _discover_minecraft(self) -> None:
        # GDK Bedrock Edition (split cleanly per world + account/pack folder)
        bedrock_users = self.roots.roaming_appdata / "Minecraft Bedrock" / "Users"
        if _safe_is_dir(bedrock_users):
            self._discover_bedrock_users_root(bedrock_users, edition_tag="")

        # Secondary Bedrock backup folder if present (e.g. 2Minecraft Bedrock\Users)
        bedrock_alt = self.roots.roaming_appdata / "2Minecraft Bedrock" / "Users"
        if _safe_is_dir(bedrock_alt):
            self._discover_bedrock_users_root(bedrock_alt, edition_tag="2Minecraft • ")

        # Java Edition: each world subfolder inside .minecraft\saves as its own entry
        java_saves = self.roots.roaming_appdata / ".minecraft" / "saves"
        if _safe_is_dir(java_saves):
            self._discover_minecraft_worlds_in_folder(
                java_saves,
                game_prefix="Minecraft Java",
                root_prefix="Mondo Java",
                is_bedrock=False,
            )

        # Legacy UWP Bedrock fallback (per-world + account data)
        legacy_uwp = (
            self.roots.local_appdata
            / "Packages"
            / "Microsoft.MinecraftUWP_8wekyb3d8bbwe"
            / "LocalState"
            / "games"
            / "com.mojang"
        )
        if _safe_is_dir(legacy_uwp):
            self._discover_bedrock_com_mojang(legacy_uwp, tag_prefix="Legacy UWP • ")

        # Third-party Minecraft launchers (Prism, Modrinth, CurseForge): per world per instance
        prism_instances = self.roots.roaming_appdata / "PrismLauncher" / "instances"
        if _safe_is_dir(prism_instances):
            self._scan_minecraft_launcher_instances(
                prism_instances, "PrismLauncher", ("minecraft/saves", ".minecraft/saves")
            )

        modrinth_profiles = self.roots.roaming_appdata / "ModrinthApp" / "profiles"
        if _safe_is_dir(modrinth_profiles):
            self._scan_minecraft_launcher_instances(modrinth_profiles, "ModrinthApp", ("saves",))

        curse_instances = self.roots.user_profile / "curseforge" / "minecraft" / "Instances"
        if _safe_is_dir(curse_instances):
            self._scan_minecraft_launcher_instances(curse_instances, "CurseForge", ("saves",))

    def _discover_bedrock_users_root(self, users_root: Path, edition_tag: str) -> None:
        try:
            subdirs = sorted(os.scandir(users_root), key=lambda x: x.name.lower())
        except OSError:
            return
        for user_de in subdirs:
            if not user_de.is_dir(follow_symlinks=False) or is_reparse_or_link(user_de):
                continue
            if is_ignored_temp_or_safety_dir(user_de.name) or user_de.name.startswith("."):
                continue
            user_path = Path(user_de.path)
            shared_tag = "Shared • " if user_de.name.lower() == "shared" else ""
            full_tag = f"{edition_tag}{shared_tag}"
            com_mojang = user_path / "games" / "com.mojang"
            if _safe_is_dir(com_mojang) and not is_reparse_or_link(com_mojang):
                self._discover_bedrock_com_mojang(com_mojang, tag_prefix=full_tag)

            # Preserve any unexpected non-'games' subfolders under Users\<id>
            try:
                for extra in sorted(os.scandir(user_path), key=lambda x: x.name.lower()):
                    if not extra.is_dir(follow_symlinks=False) or is_reparse_or_link(extra):
                        continue
                    if extra.name.lower() == "games" or is_ignored_temp_or_safety_dir(extra.name):
                        continue
                    self._add_entry(
                        f"Minecraft Bedrock ({full_tag}Dati Bedrock: {extra.name})",
                        Path(extra.path),
                        SourceType.OFFICIAL,
                        f"{full_tag}Dati Bedrock: {extra.name}",
                    )
            except OSError:
                continue

    def _discover_bedrock_com_mojang(self, com_mojang: Path, tag_prefix: str) -> None:
        worlds_dir = com_mojang / "minecraftWorlds"
        if _safe_is_dir(worlds_dir) and not is_reparse_or_link(worlds_dir):
            self._discover_minecraft_worlds_in_folder(
                worlds_dir,
                game_prefix="Minecraft Bedrock",
                root_prefix=f"{tag_prefix}Mondo Bedrock",
                tag_prefix=f"{tag_prefix}Mondo: ",
                is_bedrock=True,
            )

        try:
            subdirs = sorted(os.scandir(com_mojang), key=lambda x: x.name.lower())
        except OSError:
            return
        for item in subdirs:
            if not item.is_dir(follow_symlinks=False) or is_reparse_or_link(item):
                continue
            if item.name.lower() == "minecraftworlds":
                continue
            if is_ignored_temp_or_safety_dir(item.name) or item.name.startswith("."):
                continue
            self._add_entry(
                f"Minecraft Bedrock ({tag_prefix}Dati Bedrock: {item.name})",
                Path(item.path),
                SourceType.OFFICIAL,
                f"{tag_prefix}Dati Bedrock: {item.name}",
            )

    def _discover_minecraft_worlds_in_folder(
        self,
        worlds_dir: Path,
        *,
        game_prefix: str,
        root_prefix: str,
        tag_prefix: str = "Mondo: ",
        is_bedrock: bool = False,
    ) -> None:
        try:
            world_dirs = sorted(os.scandir(worlds_dir), key=lambda x: x.name.lower())
        except OSError:
            return

        parsed: List[Tuple[Path, str]] = []
        title_counts: Dict[str, int] = {}
        for item in world_dirs:
            if not item.is_dir(follow_symlinks=False) or is_reparse_or_link(item):
                continue
            if is_ignored_temp_or_safety_dir(item.name) or item.name.startswith("."):
                continue
            wpath = Path(item.path)
            if not self._dir_has_any_content(wpath):
                continue
            wtitle = read_bedrock_world_name(wpath) if is_bedrock else item.name
            parsed.append((wpath, wtitle))
            k = wtitle.lower()
            title_counts[k] = title_counts.get(k, 0) + 1

        for wpath, wtitle in parsed:
            label = f"{wtitle} [{wpath.name[:6]}]" if title_counts.get(wtitle.lower(), 0) > 1 else wtitle
            self._add_entry(
                f"{game_prefix} ({tag_prefix}{label})",
                wpath,
                SourceType.OFFICIAL,
                f"{root_prefix}: {label}",
            )

    def _scan_minecraft_launcher_instances(
        self, root: Path, launcher_name: str, rel_candidates: Tuple[str, ...]
    ) -> None:
        try:
            with os.scandir(root) as it:
                for item in it:
                    if not item.is_dir(follow_symlinks=False) or is_reparse_or_link(item):
                        continue
                    if is_ignored_temp_or_safety_dir(item.name) or item.name.startswith("."):
                        continue
                    for rel in rel_candidates:
                        saves_dir = Path(item.path) / rel
                        if _safe_is_dir(saves_dir) and not is_reparse_or_link(saves_dir):
                            self._discover_minecraft_worlds_in_folder(
                                saves_dir,
                                game_prefix=f"Minecraft ({launcher_name}: {item.name})",
                                root_prefix="Mondo",
                                tag_prefix="Mondo: ",
                                is_bedrock=False,
                            )
                            break
        except OSError:
            pass

    def _discover_steam_userdata(self) -> None:
        # Scans ALL AppID subfolders inside Steam/userdata/<account_id>/<appid>,
        # even if no appmanifest_*.acf exists (covers Goldberg/emulators saving into Steam userdata!).
        for userdata_dir in self.steam_resolver.get_userdata_dirs():
            try:
                with os.scandir(userdata_dir) as accounts_it:
                    for acc in accounts_it:
                        if not acc.is_dir(follow_symlinks=False) or is_reparse_or_link(acc) or not acc.name.isdigit():
                            continue
                        self._scan_steam_account_userdata(Path(acc.path), acc.name)
            except OSError:
                continue

    def _scan_steam_account_userdata(self, account_dir: Path, account_id: str) -> None:
        try:
            with os.scandir(account_dir) as it:
                for item in it:
                    if not item.is_dir(follow_symlinks=False) or is_reparse_or_link(item):
                        continue
                    appid = item.name
                    if not appid.isdigit():
                        continue
                    if appid in ("0", "7"):
                        continue
                    if appid == "760":
                        # Screenshots folder can be huge -> add as unchecked candidate
                        self._add_entry(
                            f"Steam Screenshots ({account_id})",
                            Path(item.path),
                            SourceType.CANDIDATE,
                            f"Steam userdata/{account_id}",
                            selected=False,
                            is_candidate=True,
                            appid=appid,
                            notes="Cartella screenshot Steam (può essere molto pesante)",
                        )
                        continue
                    label = self._resolve_appid_label(appid, f"Steam userdata/{account_id}")
                    self._add_entry(
                        label,
                        Path(item.path),
                        SourceType.OFFICIAL,
                        f"Steam userdata/{account_id}",
                        appid=appid,
                    )
        except OSError:
            pass

    def _discover_ubisoft(self) -> None:
        for pf in (self.roots.program_files_x86, self.roots.program_files):
            savegames_root = pf / "Ubisoft" / "Ubisoft Game Launcher" / "savegames"
            if not _safe_is_dir(savegames_root) or is_reparse_or_link(savegames_root):
                continue
            try:
                with os.scandir(savegames_root) as users_it:
                    for user_dir in users_it:
                        if not user_dir.is_dir(follow_symlinks=False) or is_reparse_or_link(user_dir):
                            continue
                        with os.scandir(user_dir.path) as games_it:
                            for gdir in games_it:
                                if gdir.is_dir(follow_symlinks=False) and not is_reparse_or_link(gdir):
                                    pretty, appid = resolve_canonical_game_info(gdir.name)
                                    title = pretty if pretty != gdir.name else f"Ubisoft Game {gdir.name}"
                                    self._add_entry(
                                        f"{title} (Ubisoft Connect)",
                                        Path(gdir.path),
                                        SourceType.OFFICIAL,
                                        "Ubisoft Connect",
                                        appid=appid,
                                    )
            except OSError:
                continue

    def _discover_uwp_xbox(self) -> None:
        packages_dir = self.roots.local_appdata / "Packages"
        if not _safe_is_dir(packages_dir):
            return
        try:
            with os.scandir(packages_dir) as it:
                for pkg in it:
                    try:
                        if not pkg.is_dir(follow_symlinks=False) or is_reparse_or_link(pkg):
                            continue
                        pkg_lower = pkg.name.lower()
                        if any(pkg_lower.startswith(pref) for pref in IGNORED_UWP_PREFIXES):
                            continue
                        wgs_dir = Path(pkg.path) / "SystemAppData" / "wgs"
                        if _safe_is_dir(wgs_dir) and not is_reparse_or_link(wgs_dir) and self._dir_has_any_content(wgs_dir):
                            friendly = self._clean_uwp_package_name(pkg.name)
                            pretty, appid = resolve_canonical_game_info(friendly)
                            self._add_entry(
                                f"{pretty} (Xbox/Store)",
                                wgs_dir,
                                SourceType.OFFICIAL,
                                "Packages UWP/Xbox",
                                appid=appid,
                            )
                    except OSError:
                        continue
        except OSError:
            pass

    @staticmethod
    def _clean_uwp_package_name(pkg_name: str) -> str:
        base = pkg_name.split("_", 1)[0]
        parts = base.split(".")
        if len(parts) >= 2:
            return parts[-1]
        return base

    # ------------------------------------------------------------------
    # 2. Standalone / DRM-Free / SteamEmu & Console Emulators (Yuzu / Ryujinx / Citra)
    # ------------------------------------------------------------------
    def _discover_roaming_emulators(self) -> None:
        non_steam_roots = {"Goldberg UplayEmu Saves", "Goldberg EOS Emu Saves"}
        for folder_name, label in ROAMING_EMU_APPID_ROOTS.items():
            emu_root = self.roots.roaming_appdata / folder_name
            if not emu_root.is_dir():
                continue
            self._scan_emulator_appid_tree(
                emu_root,
                label,
                f"Roaming/{folder_name}",
                is_steam_appid=(folder_name not in non_steam_roots),
            )

        steam_roaming = self.roots.roaming_appdata / "Steam"
        if steam_roaming.is_dir():
            for sub in ROAMING_STEAM_SUBEMU_ROOTS:
                sub_dir = steam_roaming / sub
                if sub_dir.is_dir():
                    self._scan_emulator_appid_tree(sub_dir, sub, f"Roaming/Steam/{sub}")

    def _discover_public_and_docs_emulators(self) -> None:
        public_steam = self.roots.public_documents / "Steam"
        if _safe_is_dir(public_steam) and not is_reparse_or_link(public_steam):
            try:
                with os.scandir(public_steam) as it:
                    for emu_dir in it:
                        if emu_dir.is_dir(follow_symlinks=False) and not is_reparse_or_link(emu_dir):
                            self._scan_emulator_appid_tree(
                                Path(emu_dir.path),
                                f"Public/{emu_dir.name}",
                                f"Public/Documents/Steam/{emu_dir.name}",
                            )
            except OSError:
                pass

        for folder in ("EMPRESS", "OnlineFix", "uPlay", "Socialclub", "Goldberg SteamEmu Saves"):
            p = self.roots.public_documents / folder
            if _safe_is_dir(p) and not is_reparse_or_link(p):
                self._scan_emulator_appid_tree(p, f"Public/{folder}", f"Public/Documents/{folder}")

        for docs_root in self.roots.document_roots():
            for folder in ("CPY_SAVES", "SKIDROW", "FLT", "Steam", "Goldberg SteamEmu Saves"):
                p = docs_root / folder
                if _safe_is_dir(p) and not is_reparse_or_link(p) and not self._is_inside_excluded(p):
                    self._scan_emulator_appid_tree(p, f"Docs/{folder}", f"Documents/{folder}")

    def _discover_console_emulators(self) -> None:
        """Discover Nintendo Switch (Yuzu/Ryujinx) and Nintendo 3DS (Citra) save directories."""
        # Yuzu: %APPDATA%\yuzu\nand\user\save\0000000000000000\<ProfileID>\<TitleID_16hex>
        yuzu_save_root = self.roots.roaming_appdata / "yuzu" / "nand" / "user" / "save"
        if _safe_is_dir(yuzu_save_root) and not is_reparse_or_link(yuzu_save_root):
            found_titles = False
            try:
                with os.scandir(yuzu_save_root) as it_space:
                    for space_dir in it_space:
                        if not space_dir.is_dir(follow_symlinks=False) or is_reparse_or_link(space_dir):
                            continue
                        with os.scandir(space_dir.path) as it_prof:
                            for prof_dir in it_prof:
                                if not prof_dir.is_dir(follow_symlinks=False) or is_reparse_or_link(prof_dir):
                                    continue
                                with os.scandir(prof_dir.path) as it_title:
                                    for title_dir in it_title:
                                        if not title_dir.is_dir(follow_symlinks=False) or is_reparse_or_link(title_dir):
                                            continue
                                        tid = title_dir.name.lower()
                                        tpath = Path(title_dir.path)
                                        if not self._dir_has_any_content(tpath):
                                            continue
                                        pretty, appid = resolve_canonical_game_info(tid)
                                        if pretty.lower() == tid:
                                            pretty = f"Switch Title {title_dir.name.upper()} (Yuzu)"
                                        self._add_entry(
                                            f"{pretty} (Yuzu/{prof_dir.name[:8]})",
                                            tpath,
                                            SourceType.EMULATOR,
                                            "Roaming/yuzu",
                                            appid=appid,
                                        )
                                        found_titles = True
            except OSError:
                pass
            if not found_titles and self._dir_has_any_content(yuzu_save_root):
                self._add_entry(
                    "Yuzu (Salvataggi Switch)",
                    yuzu_save_root,
                    SourceType.EMULATOR,
                    "Roaming/yuzu",
                )

        # Citra: %APPDATA%\Citra\sdmc\Nintendo 3DS
        citra_3ds = self.roots.roaming_appdata / "Citra" / "sdmc" / "Nintendo 3DS"
        if _safe_is_dir(citra_3ds) and not is_reparse_or_link(citra_3ds) and self._dir_has_any_content(citra_3ds):
            # Bounded-depth check for Super Mario 3D Land (00031600) in <id0>/<id1>/title/00040000/00031600
            try:
                has_sm3dl = any(citra_3ds.glob("*/*/title/*/00031600"))
            except OSError:
                has_sm3dl = False
            title = "Super Mario 3D Land (3DS / Citra)" if has_sm3dl else "Nintendo 3DS (Citra)"
            self._add_entry(
                f"{title} (Citra/sdmc)",
                citra_3ds,
                SourceType.EMULATOR,
                "Roaming/Citra",
            )

        # Ryujinx: %APPDATA%\Ryujinx\bis\user\save\<SaveID> (or TitleID)
        ryujinx_save_root = self.roots.roaming_appdata / "Ryujinx" / "bis" / "user" / "save"
        if _safe_is_dir(ryujinx_save_root) and not is_reparse_or_link(ryujinx_save_root):
            try:
                for slot_dir in sorted(os.scandir(ryujinx_save_root), key=lambda x: x.name.lower()):
                    if (
                        not slot_dir.is_dir(follow_symlinks=False)
                        or is_reparse_or_link(slot_dir)
                        or is_ignored_temp_or_safety_dir(slot_dir.name)
                    ):
                        continue
                    slot_path = Path(slot_dir.path)
                    if not self._dir_has_any_content(slot_path):
                        continue
                    pretty, appid = resolve_canonical_game_info(slot_dir.name.lower())
                    if pretty.lower() == slot_dir.name.lower():
                        pretty = f"Switch Save {slot_dir.name}"
                    self._add_entry(
                        f"{pretty} (Ryujinx)",
                        slot_path,
                        SourceType.EMULATOR,
                        "Roaming/Ryujinx",
                        appid=appid,
                    )
            except OSError:
                pass

        # Godot & Ren'Py dedicated per-game user save roots
        self._scan_engine_per_game_root(
            self.roots.roaming_appdata / "Godot" / "app_userdata",
            engine_tag="Godot",
            root_label="Roaming/Godot",
        )
        self._scan_engine_per_game_root(
            self.roots.roaming_appdata / "RenPy",
            engine_tag="Ren'Py",
            root_label="Roaming/RenPy",
            skip_names={"launcher", "persistent", "sync", "backups", "temp", "tmp"},
        )

    def _scan_engine_per_game_root(
        self,
        root: Path,
        *,
        engine_tag: str,
        root_label: str,
        skip_names: Optional[Set[str]] = None,
    ) -> None:
        """Scan an engine-managed save root (Godot / Ren'Py) into individual game entries."""
        if not _safe_is_dir(root):
            return
        excluded = (skip_names or set()) | NON_GAME_STUDIO_SUBFOLDERS
        try:
            subdirs = sorted(os.scandir(root), key=lambda x: x.name.lower())
        except OSError:
            return
        for item in subdirs:
            if not item.is_dir(follow_symlinks=False) or is_reparse_or_link(item) or self._is_inside_excluded(item.path):
                continue
            low = item.name.lower()
            if low.startswith(".") or low in excluded or is_ignored_temp_or_safety_dir(item.name):
                continue
            item_path = Path(item.path)
            if not self._dir_has_any_content(item_path):
                continue
            pretty, appid = resolve_canonical_game_info(item.name)
            self._add_entry(
                f"{pretty} ({engine_tag})",
                item_path,
                SourceType.SYSTEM,
                root_label,
                appid=appid,
            )

    def _scan_emulator_appid_tree(
        self, root: Path, emu_label: str, root_label: str, *, is_steam_appid: bool = True
    ) -> None:
        """Split an emulator root into per-AppID / per-game entries when structured as subfolders."""
        has_subdirs = False
        has_root_files = False
        try:
            with os.scandir(root) as it:
                entries = list(it)
        except OSError:
            return

        for item in entries:
            if is_reparse_or_link(item):
                continue
            if item.is_dir(follow_symlinks=False):
                has_subdirs = True
                name = item.name
                sub_path = Path(item.path)
                if name.isdigit() and is_steam_appid:
                    display = self._resolve_appid_label(name, emu_label)
                    self._add_entry(
                        display,
                        sub_path,
                        SourceType.EMULATOR,
                        root_label,
                        appid=name,
                    )
                elif name.lower() == "settings":
                    self._add_entry(
                        f"{emu_label} (Impostazioni globali)",
                        sub_path,
                        SourceType.EMULATOR,
                        root_label,
                    )
                else:
                    # Sometimes contains another layer like CODEX/<User>/<AppID> or non-Steam game IDs (e.g. Uplay 3353)
                    self._add_or_descend_emulator_subfolder(
                        sub_path, emu_label, root_label, is_steam_appid=is_steam_appid
                    )
            elif item.is_file(follow_symlinks=False):
                if item.name.lower() not in ("steam_id.txt", "account_name.txt", "user_steam_id.txt"):
                    has_root_files = True

        # If emulator wrote save files directly in root with no game subfolders
        if has_root_files and not has_subdirs:
            self._add_entry(
                emu_label,
                root,
                SourceType.EMULATOR,
                root_label,
            )

    def _add_or_descend_emulator_subfolder(
        self, path: Path, emu_label: str, root_label: str, *, is_steam_appid: bool = True
    ) -> None:
        try:
            with os.scandir(path) as it:
                children = [c for c in it if c.is_dir(follow_symlinks=False)]
        except OSError:
            children = []
        numeric_children = [c for c in children if c.name.isdigit()] if is_steam_appid else []
        if numeric_children:
            for c in numeric_children:
                display = self._resolve_appid_label(c.name, f"{emu_label}/{path.name}")
                self._add_entry(
                    display,
                    Path(c.path),
                    SourceType.EMULATOR,
                    root_label,
                    appid=c.name,
                )
        else:
            pretty, resolved_appid = resolve_canonical_game_info(path.name)
            self._add_entry(
                f"{pretty} ({emu_label})",
                path,
                SourceType.EMULATOR,
                root_label,
                appid=resolved_appid,
            )

    # ------------------------------------------------------------------
    # 3. Portable emulators inside game install folders ("percorso dell'app")
    # ------------------------------------------------------------------
    def _discover_in_game_library(self, library_root: Path) -> None:
        if self._is_inside_excluded(library_root) or is_reparse_or_link(library_root):
            return
        try:
            with os.scandir(library_root) as it:
                game_dirs = [
                    Path(e.path)
                    for e in it
                    if e.is_dir(follow_symlinks=False)
                    and not is_reparse_or_link(e)
                    and not self._is_inside_excluded(e.path)
                    and e.name.lower()
                    not in (
                        "wpsystem",
                        "windowsapps",
                        "$recycle.bin",
                        "system volume information",
                        "program files",
                        "program files (x86)",
                        "steamworks shared",
                        "video",
                    )
                ]
        except OSError:
            return

        for game_dir in game_dirs:
            try:
                self._inspect_single_game_install_dir(game_dir)
            except OSError:
                continue

    def _inspect_single_game_install_dir(self, game_dir: Path) -> None:
        if self._is_inside_excluded(game_dir) or is_reparse_or_link(game_dir):
            return
        pretty_game_name, catalog_appid = resolve_canonical_game_info(game_dir.name)
        appid_hint = self._read_steam_appid_txt(game_dir) or catalog_appid

        # Check root and common binary subdirectories (depth <= 2) for emulator configs
        dirs_to_probe: List[Path] = [game_dir]
        try:
            with os.scandir(game_dir) as it1:
                for d1 in it1:
                    if not d1.is_dir(follow_symlinks=False) or is_reparse_or_link(d1) or self._is_inside_excluded(d1.path):
                        continue
                    d1_path = Path(d1.path)
                    if d1.name.lower() in ("bin", "binaries", "win64", "x64", "x86", "engine", "game"):
                        dirs_to_probe.append(d1_path)
                        try:
                            with os.scandir(d1_path) as it2:
                                for d2 in it2:
                                    if (
                                        d2.is_dir(follow_symlinks=False)
                                        and not is_reparse_or_link(d2)
                                        and not self._is_inside_excluded(d2.path)
                                        and d2.name.lower()
                                        in (
                                            "win64",
                                            "win32",
                                            "x64",
                                            "binaries",
                                            "thirdparty",
                                        )
                                    ):
                                        dirs_to_probe.append(Path(d2.path))
                        except OSError:
                            pass
        except OSError:
            return

        # Phase A & B: collect explicit INI / Goldberg save paths across ALL probe_dirs first
        # so Phase C (generic Saves/Profile folders) never adds an overlapping parent or child across probe_dirs.
        found_explicit_paths: List[Path] = []
        for probe_dir in dirs_to_probe:
            try:
                self._probe_install_explicit_configs(
                    probe_dir, game_dir, pretty_game_name, appid_hint, found_explicit_paths
                )
            except OSError:
                continue

        # Phase C: known portable save folders inside probe_dirs (skipping ancestors/descendants of explicit paths)
        for probe_dir in dirs_to_probe:
            try:
                self._probe_install_portable_subdirs(
                    probe_dir, game_dir, pretty_game_name, appid_hint, found_explicit_paths
                )
            except OSError:
                continue

    def _probe_install_explicit_configs(
        self,
        probe_dir: Path,
        game_dir: Path,
        game_name: str,
        appid_hint: Optional[str],
        found_explicit_paths: List[Path],
    ) -> None:
        # A. Goldberg local_save.txt / configs.user.ini
        steam_settings = probe_dir / "steam_settings"
        if _safe_is_dir(steam_settings):
            local_save_txt = steam_settings / "local_save.txt"
            if _safe_is_file(local_save_txt):
                target = self._resolve_goldberg_local_save(local_save_txt, probe_dir, game_dir, appid_hint)
                if target is not None:
                    found_explicit_paths.append(target.resolve())
                    self._add_entry(
                        f"{game_name} (Goldberg portatile)",
                        target,
                        SourceType.GAME_DIR,
                        "Cartella Gioco",
                        appid=appid_hint,
                        notes="Rilevato tramite steam_settings/local_save.txt",
                    )
            configs_user_ini = steam_settings / "configs.user.ini"
            if _safe_is_file(configs_user_ini):
                target = self._extract_ini_save_path(
                    configs_user_ini, ("local_save_path",), probe_dir, game_dir, appid_hint
                )
                if target is not None:
                    found_explicit_paths.append(target.resolve())
                    self._add_entry(
                        f"{game_name} (Goldberg GSE portatile)",
                        target,
                        SourceType.GAME_DIR,
                        "Cartella Gioco",
                        appid=appid_hint,
                        notes="Rilevato tramite steam_settings/configs.user.ini",
                    )

        # B. Emulator .ini files (ALI213, 3DMGAME, CODEX, RUNE, SmartSteamEmu, FLT)
        ini_specs = (
            ("ALI213.ini", "ALI213", ("SavePath", "PlayerSavePath")),
            ("3DMGAME.ini", "3DMGAME", ("SavePath",)),
            ("SmartSteamEmu.ini", "SmartSteamEmu", ("StoragePath", "SavePath")),
            ("steam_emu.ini", "SteamEmu/CODEX", ("SavePath", "LocalStorage")),
            ("codex.ini", "CODEX", ("SavePath",)),
            ("rune.ini", "RUNE", ("SavePath",)),
            ("flt.ini", "FLT", ("SavePath",)),
        )
        for ini_name, emu_tag, keys in ini_specs:
            ini_file = probe_dir / ini_name
            if _safe_is_file(ini_file):
                target = self._extract_ini_save_path(ini_file, keys, probe_dir, game_dir, appid_hint)
                if target is not None:
                    found_explicit_paths.append(target.resolve())
                    self._add_entry(
                        f"{game_name} ({emu_tag} portatile)",
                        target,
                        SourceType.GAME_DIR,
                        "Cartella Gioco",
                        appid=appid_hint,
                        notes=f"Rilevato tramite {ini_name}",
                    )

    def _probe_install_portable_subdirs(
        self,
        probe_dir: Path,
        game_dir: Path,
        game_name: str,
        appid_hint: Optional[str],
        found_explicit_paths: List[Path],
    ) -> None:
        # C. Known portable save folders inside probe_dir (skip if ancestor/child of explicit INI path or seen path)
        for sub_name in PORTABLE_SAVE_DIR_NAMES:
            candidate = probe_dir / sub_name
            if not _safe_is_dir(candidate):
                continue
            cand_res = candidate.resolve()
            if any(
                cand_res == exp or cand_res in exp.parents or exp in cand_res.parents
                for exp in found_explicit_paths
            ):
                continue
            if self._overlaps_seen_path(candidate):
                continue
            if self._looks_like_portable_save_dir(candidate):
                self._add_entry(
                    f"{game_name} ({sub_name})",
                    candidate,
                    SourceType.GAME_DIR,
                    "Cartella Gioco",
                    appid=appid_hint,
                    notes=f"Cartella salvataggi locale in {game_dir.name}",
                )

    @staticmethod
    def _read_steam_appid_txt(game_dir: Path) -> Optional[str]:
        p = game_dir / "steam_appid.txt"
        try:
            if p.is_file():
                val = p.read_text(encoding="utf-8", errors="ignore").strip()
                if val.isdigit():
                    return val
        except OSError:
            pass
        return None

    def _sanitize_ini_save_target(
        self,
        target: Path,
        probe_dir: Path,
        game_dir: Path,
        appid_hint: Optional[str] = None,
    ) -> Optional[Path]:
        """Reject drive roots, game_dir ancestors, Windows profile roots, and shared multi-game emulator roots."""
        try:
            res = target.resolve()
            gd_res = game_dir.resolve()
            pd_res = probe_dir.resolve()
        except OSError:
            return None

        if not res.is_dir() or res.parent == res:
            return None
        if res == gd_res or res in gd_res.parents or res == pd_res or res in pd_res.parents:
            return None

        res_norm = normalize_path_key(res)
        forbidden_exact: Set[str] = set()
        for base_p in (
            self.roots.user_profile,
            self.roots.documents,
            self.roots.documents / "My Games",
            self.roots.local_appdata,
            self.roots.local_appdata / "My Games",
            self.roots.locallow_appdata,
            self.roots.roaming_appdata,
            self.roots.roaming_appdata / "Steam",
            self.roots.saved_games,
            self.roots.public_documents,
            self.roots.public_documents / "Steam",
            self.roots.program_files_x86,
            self.roots.program_files,
        ):
            try:
                forbidden_exact.add(normalize_path_key(base_p.resolve()))
            except OSError:
                forbidden_exact.add(normalize_path_key(base_p))
        for env_k in ("WINDIR", "SystemRoot", "ProgramData", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PUBLIC"):
            ev = os.environ.get(env_k, "").strip()
            if ev:
                try:
                    forbidden_exact.add(normalize_path_key(Path(ev).resolve()))
                except OSError:
                    forbidden_exact.add(normalize_path_key(ev))

        if res_norm in forbidden_exact:
            return None

        # Shared multi-game emulator containers (already scanned per-AppID by dedicated emulator scanners)
        shared_emu_roots: Set[str] = set()
        for emu_name in ROAMING_EMU_APPID_ROOTS:
            shared_emu_roots.add(normalize_path_key(self.roots.roaming_appdata / emu_name))
        for sub_emu in ROAMING_STEAM_SUBEMU_ROOTS:
            shared_emu_roots.add(normalize_path_key(self.roots.roaming_appdata / "Steam" / sub_emu))
            shared_emu_roots.add(normalize_path_key(self.roots.public_documents / "Steam" / sub_emu))
        for pub_emu in ("EMPRESS", "OnlineFix", "uPlay", "Socialclub", "Goldberg SteamEmu Saves"):
            shared_emu_roots.add(normalize_path_key(self.roots.public_documents / pub_emu))
        for doc_emu in ("CPY_SAVES", "SKIDROW", "FLT", "Steam", "Goldberg SteamEmu Saves"):
            shared_emu_roots.add(normalize_path_key(self.roots.documents / doc_emu))

        pub_steam_norm = normalize_path_key(self.roots.public_documents / "Steam")
        is_shared_emu = (
            res_norm in shared_emu_roots
            or normalize_path_key(res.parent) == pub_steam_norm
        )
        if is_shared_emu:
            if appid_hint and appid_hint.isdigit():
                sub = res / appid_hint
                if _safe_is_dir(sub):
                    return sub
            return None

        return res

    def _resolve_goldberg_local_save(
        self,
        txt_path: Path,
        probe_dir: Path,
        game_dir: Path,
        appid_hint: Optional[str] = None,
    ) -> Optional[Path]:
        try:
            lines = txt_path.read_text(encoding="utf-8", errors="ignore").strip().splitlines()
        except OSError:
            return None
        raw = lines[0].strip() if lines else ""
        if not raw:
            fallback = probe_dir / "Goldberg SteamEmu Saves"
            return self._sanitize_ini_save_target(fallback, probe_dir, game_dir, appid_hint) if _safe_is_dir(fallback) else None
        raw = os.path.expandvars(raw)
        p = Path(raw)
        if not p.is_absolute():
            p = (probe_dir / p).resolve()
        return self._sanitize_ini_save_target(p, probe_dir, game_dir, appid_hint)

    def _extract_ini_save_path(
        self,
        ini_path: Path,
        keys: Tuple[str, ...],
        probe_dir: Path,
        game_dir: Path,
        appid_hint: Optional[str] = None,
    ) -> Optional[Path]:
        try:
            lines = ini_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            return None
        lowered = {k.lower() for k in keys}
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith((";", "#", "[")):
                continue
            if "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            if k.strip().lower() in lowered:
                val = v.strip().strip('"').strip("'")
                if not val:
                    continue
                val = os.path.expandvars(val)
                p = Path(val)
                if not p.is_absolute():
                    p = (probe_dir / p).resolve()
                sanitized = self._sanitize_ini_save_target(p, probe_dir, game_dir, appid_hint)
                if sanitized is not None:
                    return sanitized
        return None

    @staticmethod
    def _looks_like_portable_save_dir(path: Path) -> bool:
        """Guard against false positives like 20GB asset folders named 'Save' or empty VALVE skeletons."""
        total_checked = 0
        has_non_asset_file = False
        try:
            with os.scandir(path) as it:
                for item in it:
                    if is_reparse_or_link(item):
                        continue
                    if item.is_file(follow_symlinks=False):
                        total_checked += 1
                        fname_lower = item.name.lower()
                        if fname_lower in ("steamuserid.cfg", "steam_autocloud.vdf", "desktop.ini"):
                            continue
                        ext = Path(fname_lower).suffix
                        if ext in (".pak", ".vpk", ".bik", ".mp4", ".dll", ".exe"):
                            continue
                        has_non_asset_file = True
                        return True
                    if item.is_dir(follow_symlinks=False):
                        if (
                            item.name.lower() in NON_GAME_SUBTREE_DIRS
                            or is_ignored_temp_or_safety_dir(item.name)
                        ):
                            continue
                        if SaveDiscovery._dir_has_any_content(Path(item.path), max_depth=3):
                            return True
                    if total_checked >= 50:
                        break
        except OSError:
            return False
        return has_non_asset_file

    # ------------------------------------------------------------------
    # 4. Baseline seed list + My Games / Saved Games
    # ------------------------------------------------------------------
    def _discover_seed_folders(self) -> None:
        root_map: Dict[str, Tuple[List[Path], str]] = {
            "Documents": (self.roots.document_roots(), "Documents"),
            "Local": ([self.roots.local_appdata], "AppData/Local"),
            "LocalLow": ([self.roots.locallow_appdata], "AppData/LocalLow"),
            "Roaming": ([self.roots.roaming_appdata], "AppData/Roaming"),
            "SavedGames": ([self.roots.saved_games], "Saved Games"),
        }
        for key, folder_names in SEED_FOLDERS.items():
            base_dirs, label = root_map[key]
            for base_dir in base_dirs:
                for folder_name in folder_names:
                    p = base_dir / folder_name
                    self._add_folder_or_studio_children(
                        p,
                        label,
                        SourceType.SYSTEM,
                    )

    def _discover_my_games_and_saved_games(self) -> None:
        # Documents\My Games\<Game> (including OneDrive KFM + legacy Documents if distinct)
        for docs_root in self.roots.document_roots():
            self._scan_dedicated_game_root(docs_root / "My Games", "Documents/My Games")
        # AppData\Local\My Games\<Game>
        self._scan_dedicated_game_root(self.roots.local_appdata / "My Games", "AppData/Local/My Games")
        # Saved Games\<Game>
        self._scan_dedicated_game_root(self.roots.saved_games, "Saved Games")

    def _scan_dedicated_game_root(self, root: Path, root_label: str) -> None:
        if not _safe_is_dir(root) or is_reparse_or_link(root) or self._is_inside_excluded(root):
            return
        try:
            with os.scandir(root) as it:
                for item in it:
                    if not item.is_dir(follow_symlinks=False) or is_reparse_or_link(item) or self._is_inside_excluded(item.path):
                        continue
                    if item.name.lower() in IGNORED_VENDOR_NAMES:
                        continue
                    self._add_folder_or_studio_children(
                        Path(item.path),
                        root_label,
                        SourceType.SYSTEM,
                    )
        except OSError:
            pass

    # ------------------------------------------------------------------
    # 5. Heuristic scanner ("Candidati" da verificare & auto-promotion)
    # ------------------------------------------------------------------
    def _discover_heuristic_candidates(self) -> None:
        scan_roots: List[Tuple[Path, str]] = [(d, "Documents") for d in self.roots.document_roots()] + [
            (self.roots.local_appdata, "AppData/Local"),
            (self.roots.locallow_appdata, "AppData/LocalLow"),
            (self.roots.roaming_appdata, "AppData/Roaming"),
        ]
        for base_dir, label in scan_roots:
            if not _safe_is_dir(base_dir) or self._is_inside_excluded(base_dir):
                continue
            try:
                subdirs = sorted(os.scandir(base_dir), key=lambda x: x.name.lower())
            except OSError:
                continue
            for item in subdirs:
                if not item.is_dir(follow_symlinks=False) or is_reparse_or_link(item) or self._is_inside_excluded(item.path):
                    continue
                name_lower = item.name.lower()
                if (
                    name_lower in IGNORED_VENDOR_NAMES
                    or name_lower.startswith(".")
                    or is_ignored_temp_or_safety_dir(item.name)
                ):
                    continue
                if name_lower in ("my games", "steam", "minecraft bedrock", "2minecraft bedrock"):
                    continue
                if name_lower in {k.lower() for k in ROAMING_EMU_APPID_ROOTS}:
                    continue
                item_path = Path(item.path)
                if normalize_path_key(item_path) in self._seen_paths:
                    continue
                self._scan_heuristic_directory(item_path, label)

    def _scan_heuristic_directory(self, item_path: Path, label: str) -> None:
        """Analyze one top-level folder heuristically, splitting studio containers when appropriate."""
        name_lower = item_path.name.lower()
        is_known_studio = name_lower in STUDIO_CONTAINER_FOLDERS

        # Try expanding studio/publisher children first when appropriate so newly installed
        # games under existing studios (or unknown LocalLow/Saved Games studios) are separated cleanly.
        if self._try_heuristic_studio_children(item_path, label, is_known_studio=is_known_studio):
            return

        # Never add a parent folder if a more specific child save folder inside it was already discovered
        if self._overlaps_seen_path(item_path):
            return

        is_recognized_title = is_recognized_known_game(item_path.name)
        reason, has_autocloud = self._analyze_heuristic_candidate(item_path, known_game=is_recognized_title)
        if not reason:
            return

        promote = is_recognized_title or has_autocloud
        self._add_folder_or_studio_children(
            item_path,
            label,
            SourceType.SYSTEM if promote else SourceType.CANDIDATE,
            selected=promote,
            is_candidate=not promote,
            notes="" if promote else reason,
        )

    @staticmethod
    def _has_single_game_child_layout(
        child_dirs: List[Path],
        parent_name: str,
        *,
        is_known_studio: bool = False,
        allow_name_prefix: bool = True,
    ) -> bool:
        """Return True if subdirectories look like slots/subfolders of one game rather than distinct titles."""
        # Universal save/engine container folders ('Saved', 'SaveGames', 'AutoSave-0', etc.)
        # indicate a single-game folder even when the folder name overlaps a known studio (e.g. 'Squad').
        for c in child_dirs:
            c_low = c.name.lower()
            if (
                SaveDiscovery._is_save_dir_name(c_low)
                or c_low in ("saved", "config", "settings", "data", "userdata", "user_data")
                or _SAVE_SUBDIR_NAME_RE.match(c.name)
            ):
                return True
        if is_known_studio:
            return False
        if len(child_dirs) > 16:
            return True
        parent_low = parent_name.lower()
        single_game_hints = {
            "mods",
            "screenshots",
            "user",
            "remote",
            "current",
            "default",
            "common",
            "shared",
            "live",
            "player",
            "players",
            "backups",
            "chunks",
            "dlc",
            "bin",
        }
        for c in child_dirs:
            c_low = c.name.lower()
            if (
                c_low in single_game_hints
                or c.name.isdigit()
                or len(c.name) <= 2
                or c_low.endswith(".cloud")
                or (allow_name_prefix and len(parent_low) >= 4 and c_low.startswith(parent_low))
                or _STEAM64_SEARCH_RE.search(c.name)
            ):
                return True
        return False

    def _try_heuristic_studio_children(
        self, studio_path: Path, root_label: str, *, is_known_studio: bool
    ) -> bool:
        """Scan individual child game directories inside studio containers cleanly without double-counting."""
        is_locallow = "locallow" in root_label.lower()
        if not is_known_studio and not is_locallow:
            # In Documents/Local/Roaming only expand as studio if parent isn't already a game title
            # and contains no direct save files in root.
            if is_recognized_known_game(studio_path.name):
                return False

        try:
            entries = list(os.scandir(studio_path))
        except OSError:
            return False

        has_direct_save_file = any(
            e.is_file(follow_symlinks=False)
            and (
                Path(e.name).suffix.lower() in SAVE_FILE_EXTENSIONS
                or bool(_SAVE_FILENAME_RE.match(e.name))
                or e.name.lower() == "steam_autocloud.vdf"
            )
            for e in entries
        )
        if has_direct_save_file and not is_known_studio:
            return False

        child_dirs = sorted(
            (
                Path(c.path)
                for c in entries
                if c.is_dir(follow_symlinks=False)
                and not is_reparse_or_link(c)
                and not self._is_inside_excluded(c.path)
                and c.name.lower() not in NON_GAME_STUDIO_SUBFOLDERS
                and c.name.lower() not in IGNORED_VENDOR_NAMES
                and not c.name.startswith(".")
                and not is_ignored_temp_or_safety_dir(c.name)
            ),
            key=lambda p: p.name.lower(),
        )
        if not child_dirs:
            return False

        # Never split save-slot / single-game technical folders (AutoSave-0, Saves, remote, numeric IDs)
        if self._has_single_game_child_layout(
            child_dirs,
            studio_path.name,
            is_known_studio=is_known_studio,
            allow_name_prefix=not is_locallow,
        ):
            return False

        matched_children: List[Tuple[Path, str, bool, bool]] = []
        for child in child_dirs:
            if self._overlaps_seen_path(child):
                continue
            child_known = is_recognized_known_game(child.name)
            reason, has_autocloud = self._analyze_heuristic_candidate(child, known_game=child_known)
            if reason:
                matched_children.append((child, reason, child_known, has_autocloud))

        if not matched_children:
            return False

        sub_label = f"{root_label}/{studio_path.name}"
        for child, reason, child_known, has_autocloud in matched_children:
            promote = child_known or has_autocloud
            pretty_title, resolved_appid = resolve_canonical_game_info(child.name)
            variant_suffix = ""
            if "backup" in child.name.lower():
                variant_suffix = " - Backup"
            elif "demo" in child.name.lower():
                variant_suffix = " - Demo"
            self._add_entry(
                f"{pretty_title} ({sub_label}{variant_suffix})",
                child,
                SourceType.SYSTEM if promote else SourceType.CANDIDATE,
                sub_label,
                selected=promote,
                is_candidate=not promote,
                appid=resolved_appid,
                notes="" if promote else reason,
            )
        return True

    @staticmethod
    def _is_save_dir_name(name_lower: str) -> bool:
        if name_lower in SAVE_DIR_KEYWORDS or _SAVE_SUBDIR_NAME_RE.match(name_lower):
            return True
        return any(
            token in name_lower
            for token in (
                "savegame",
                "savedata",
                "autosave",
                "quicksave",
                "manualsave",
                "connectedstorage",
                "user_steamlocalstorage",
            )
        )

    @staticmethod
    def _analyze_heuristic_candidate(
        folder: Path, *, known_game: bool = False
    ) -> Tuple[Optional[str], bool]:
        """
        Inspect folder up to depth 3 while ignoring cache/crash/log noise and return
        (reason_if_save_dir, has_steam_autocloud).
        Combines dedicated save markers, engine fingerprints (Unreal/Unity/RPG Maker),
        Steam64 profile IDs, MS ConnectedStorage, and known-game data context.
        """
        stack: List[Tuple[Path, int]] = [(folder, 0)]
        visited_items = 0
        max_items = 450

        strong_reason: Optional[str] = None
        has_autocloud = False
        has_unity_marker = False
        saw_mods_dir = False
        saw_settings_dir = False
        first_data_hint: Optional[str] = None

        while stack and visited_items < max_items:
            cur, depth = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        visited_items += 1
                        if visited_items > max_items:
                            break
                        if is_reparse_or_link(entry):
                            continue
                        lname = entry.name.lower()

                        if entry.is_dir(follow_symlinks=False):
                            if is_ignored_temp_or_safety_dir(entry.name):
                                continue
                            if lname == "unity":
                                has_unity_marker = True
                                continue
                            if lname in NON_GAME_SUBTREE_DIRS:
                                continue

                            subdir_path = Path(entry.path)
                            if lname == "mods":
                                saw_mods_dir = True
                            elif lname in ("settings", "config", "config_local"):
                                saw_settings_dir = True

                            if _STEAM64_SEARCH_RE.search(entry.name) and SaveDiscovery._dir_has_any_content(subdir_path, max_depth=3):
                                if not strong_reason:
                                    strong_reason = f"Cartella profilo Steam ({entry.name})"
                            elif lname == "saved" and (
                                ((subdir_path / "SaveGames").is_dir() and SaveDiscovery._dir_has_any_content(subdir_path / "SaveGames", max_depth=3))
                                or (subdir_path / "Config" / "WindowsNoEditor").is_dir()
                                or (subdir_path / "Config" / "Windows").is_dir()
                            ):
                                if not strong_reason:
                                    strong_reason = "Motore Unreal (Saved)"
                            elif SaveDiscovery._is_save_dir_name(lname) and SaveDiscovery._dir_has_any_content(subdir_path, max_depth=3):
                                if not strong_reason:
                                    strong_reason = f"Sottocartella '{entry.name}'"

                            if depth < 3:
                                stack.append((subdir_path, depth + 1))

                        elif entry.is_file(follow_symlinks=False):
                            if lname == "steamuserid.cfg" or lname == "desktop.ini":
                                continue
                            if lname == "steam_autocloud.vdf":
                                has_autocloud = True
                                if not strong_reason:
                                    strong_reason = "Steam Cloud (steam_autocloud.vdf)"
                                continue
                            if lname in ("player.log", "player-prev.log", "output_log.txt"):
                                has_unity_marker = True
                                continue

                            ext = Path(lname).suffix
                            if ext in SAVE_FILE_EXTENSIONS:
                                if not strong_reason:
                                    strong_reason = f"File di salvataggio ({ext})"
                            elif (
                                _SAVE_FILENAME_RE.match(lname)
                                or _STEAM64_SEARCH_RE.search(lname)
                                or lname in _MS_PROFILE_FILE_MARKERS
                                or "profilebackup" in lname
                            ):
                                if not strong_reason:
                                    strong_reason = f"File '{entry.name}'"
                            elif ext not in (".log", ".tmp", ".lock", ".url", ".lnk", ".dll", ".exe", ".pak", ".vpk"):
                                if ext in _DATA_FILE_EXTENSIONS or known_game:
                                    if first_data_hint is None:
                                        first_data_hint = entry.name

                        if strong_reason and has_autocloud:
                            return strong_reason, True
            except OSError:
                continue

        if strong_reason:
            return strong_reason, has_autocloud
        if saw_mods_dir and saw_settings_dir and first_data_hint:
            return f"Mod e impostazioni gioco ({first_data_hint})", has_autocloud
        if has_unity_marker and first_data_hint:
            return f"Motore Unity ({first_data_hint})", has_autocloud
        if known_game and first_data_hint:
            return f"Dati gioco riconosciuto ({first_data_hint})", has_autocloud
        return None, has_autocloud

    @staticmethod
    def _heuristic_save_signal(folder: Path, *, known_game: bool = False) -> Optional[str]:
        """Return a short human-readable reason if folder looks like a game save directory."""
        reason, _ = SaveDiscovery._analyze_heuristic_candidate(folder, known_game=known_game)
        return reason
