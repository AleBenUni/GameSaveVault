"""Automatic discovery of official, emulated, portable, and heuristic game save folders."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .grouping import (
    APPID_TO_CANONICAL_NAME,
    KNOWN_GAME_CATALOG,
    humanize_folder_name,
    is_recognized_game_variant,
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
    _safe_is_dir,
    _safe_is_file,
    detect_onedrive_root,
    get_local_drives,
    is_forbidden_library_or_dest_root,
    is_reparse_or_link,
    paths_overlap,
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
    program_data: Optional[Path] = None
    use_system_registry: bool = False

    @classmethod
    def from_environment(cls) -> "SystemRoots":
        user_profile = Path(os.environ.get("USERPROFILE", str(Path.home())))
        local = Path(os.environ.get("LOCALAPPDATA", str(user_profile / "AppData" / "Local")))
        roaming = Path(os.environ.get("APPDATA", str(user_profile / "AppData" / "Roaming")))
        locallow = local.parent / "LocalLow"
        public = Path(os.environ.get("PUBLIC", r"C:\Users\Public"))
        pf86 = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        prog_data = Path(os.environ.get("ProgramData", r"C:\ProgramData"))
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
            program_data=prog_data,
            use_system_registry=True,
        )

    def document_roots(self) -> List[Path]:
        """Return primary Documents root plus legacy %USERPROFILE%\\Documents when distinct (OneDrive KFM)."""
        roots: List[Path] = [self.documents]
        fallback_docs = self.user_profile / "Documents"
        try:
            real_primary = os.path.normcase(os.path.realpath(str(self.documents)))
            real_fallback = os.path.normcase(os.path.realpath(str(fallback_docs)))
            if (
                real_fallback != real_primary
                and _safe_is_dir(fallback_docs)
                and not is_reparse_or_link(fallback_docs)
            ):
                roots.append(fallback_docs)
        except OSError:
            pass
        return roots


# Pre-populated game folders from the user's baseline script (checked dynamically if present)
SEED_FOLDERS: Dict[str, List[str]] = {
    "Documents": [
        "Assetto Corsa",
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
    ],
    "LocalLow": [
        "Abyte Entertainment",
        "Animal Shelter Team",
        "Colossal Order",
        "Daedalic Entertainment GmbH",
        "Dream Parable",
        "Dry Cactus",
        "Flashbulb",
        "Genesz",
        "mkarpenko",
        "Ndemic Creations",
        "Playsport Games",
        "Red Dot Games",
        "Redbeet Interactive",
        "Studio14b",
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
    "mojang studios",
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
    "flighting",
    "premium_cache",
    "treatments",
}

# Non-game subtrees skipped during heuristic traversal so cache/crash dirs don't consume scan budget or trigger hits
NON_GAME_SUBTREE_DIRS: Set[str] = {
    "cache",
    "caches",
    "shadercache",
    "shader cache",
    "shader_cache",
    "d3dscache",
    "dx12cache",
    "pipelinecache",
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
    "crashpad",
    "minidumps",
    "dumps",
    "diagnostics",
    "diagoutputdir",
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
    "flighting",
    "premium_cache",
    "treatments",
    "blob_storage",
    "service worker",
    "indexeddb",
    "local storage",
    "session storage",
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
    "qbittorrent",
    "jdownloader 2",
    "filezilla",
    "malwarebytes",
    "mbam",
    "vencord",
    "easyanticheat",
    "sentry",
    "asus",
    "asus_framework",
    "creative",
    "creative_technology_ltd",
    "cisco packet tracer",
    "packettracer",
    "eclipse",
    "samsung",
    "asp.net",
    "awstoolkit",
    "gnupg",
    "winsparkle",
    "install4j",
    "virtualstore",
    "toastnotificationmanagercompat",
    "modelli di office personalizzati",
    "scan",
    "gameanalytics",
    "slickui",
    "splash",
    "apps",
    "comms",
    "dbg",
    "neo",
    "downloaded installations",
    "package cache",
    "temporary internet files",
    "windowsoobeapphost",
    "firebase-heartbeat",
    "__firapp_default",
    "google-vscode-extension",
    "cloud-code",
    "rstudio",
    "godot",
    "renpy",
    "ryujinx",
    "citra-emu",
    "prismlauncher",
    "modrinthapp",
    "heroic",
    "legendary",
    "gog galaxy",
    "multimc",
    "atlauncher",
    "gdlauncher",
    "gdlauncher_next",
    "gdlauncher_carbon",
    ".lunarclient",
    "lunarclient",
    "ea desktop",
    "electronic arts",
    "ea games",
    "amazon games",
    "itch",
    "playnite",
    "duckstation",
    "xenia",
    "vita3k",
    "melonds",
    "desmume",
    "mgba",
    "flycast",
    "scummvm",
}

# Roots handled by dedicated scanners (skipped in top-level heuristic candidate scanning)
DEDICATED_SCANNER_ROOTS: Set[str] = {
    "my games",
    "steam",
    "minecraft bedrock",
    "minecraft bedrock preview",
    "rockstar games",
    "electronic arts",
    "ea games",
    "bioware",
    "yuzu",
    "sudachi",
    "suyu",
    "eden",
    "citra",
    "citra-emu",
    "azahar",
    "lime3ds",
    "ryujinx",
    "dolphin emulator",
    "pcsx2",
    "rpcs3",
    "ppsspp",
    "cemu",
    "retroarch",
    "duckstation",
    "xenia",
    "vita3k",
    "melonds",
    "desmume",
    "mgba",
    "flycast",
    "scummvm",
    "multimc",
    "atlauncher",
    "gdlauncher",
    "gdlauncher_next",
    "gdlauncher_carbon",
    ".lunarclient",
    "mojang",
    "dungeons",
    "legends",
    "amazon games",
    "itch",
    "playnite",
}

# Obsolete manual Bedrock duplicate containers explicitly excluded from active discovery
# (historical manifests continue to expand read-only via minecraft_utils.py)
_IGNORED_BEDROCK_CONTAINERS: Set[str] = {
    "2minecraft bedrock",
}

# Known Windows Store / System packages that are NOT games
IGNORED_UWP_PREFIXES: Tuple[str, ...] = (
    "microsoft.windows",
    "microsoftwindows.",
    "microsoft.aad",
    "microsoft.ui.",
    "microsoft.vclibs",
    "microsoft.net",
    "microsoft.heif",
    "microsoft.webp",
    "microsoft.vp9",
    "microsoft.av1",
    "microsoft.desktopappinstaller",
    "microsoft.store",
    "microsoft.storepurchaseapp",
    "microsoft.windowscalculator",
    "microsoft.windowsnotepad",
    "microsoft.paint",
    "microsoft.screensketch",
    "microsoft.windowsterminal",
    "microsoft.yourphone",
    "microsoft.xboxgamingoverlay",
    "microsoft.xboxgameoverlay",
    "microsoft.gamingapp",
    "microsoft.gamingservices",
    "microsoft.xboxidentityprovider",
    "microsoft.edge",
    "microsoft.bing",
    "microsoft.zune",
    "microsoft.todos",
    "microsoft.outlookforwindows",
    "microsoft.office",
    "microsoft.gethelp",
    "microsoft.getstarted",
    "microsoft.people",
    "microsoft.photos",
    "microsoft.sec",
    "microsoft.winget",
    "microsoft.powerautomate",
    "microsoft.rawimage",
    "microsoft.mpeg2",
    "microsoft.webmedia",
    "microsoft.services",
    "microsoft.copilot",
    "microsoft.teams",
    "microsoft.6365217ce6eb4",
    "windows.",
    "nvidiacorp.",
    "appup.",
    "clipchamp.",
    "activesync",
    "b9eced6f.",
    "5319275a.",
    "realtek",
    "dolby",
    "intel",
    "amd",
    "synaptics",
    "elan",
    "appleinc.",
    "spotifyab.",
    "whatsapp",
    "telegram",
    "discord",
    "hp.",
    "dell.",
    "lenovo.",
    "asus.",
    "acer.",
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
    ".plr",
    ".wld",
    ".ck3",
    ".eu4",
    ".hoi4",
    ".v3",
    ".sii",
    ".fch",
    ".fwl",
    ".celeste",
    ".dsv",
    ".gci",
    ".ps2",
    ".mcd",
}

_CHROMIUM_DIR_MARKERS: Set[str] = {
    "local storage",
    "session storage",
    "indexeddb",
    "blob_storage",
    "service worker",
    "gpucache",
    "code cache",
    "dawncache",
}

_CHROMIUM_FILE_MARKERS: Set[str] = {
    "cookies",
    "cookies-journal",
    "network persistent state",
    "transportsecurity",
    "local state",
}

_WEAK_PROFILE_DIR_NAMES: Set[str] = {
    "profile",
    "profiles",
    "userprofiles",
    "localprofile",
}

_UWP_STRICT_SAVE_DIRS: Set[str] = {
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
    "savefiles",
    "connectedstorage",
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


def _entry_is_dir(entry: os.DirEntry) -> bool:
    try:
        return entry.is_dir(follow_symlinks=False)
    except OSError:
        return False


def _entry_is_file(entry: os.DirEntry) -> bool:
    try:
        return entry.is_file(follow_symlinks=False)
    except OSError:
        return False


def _is_safe_real_dir(path: Path, anchor: Optional[Path] = None) -> bool:
    """Return True if path is a real directory and no segment from anchor to path is a link/junction."""
    if not _safe_is_dir(path) or is_reparse_or_link(path):
        return False
    if anchor is None:
        return True
    try:
        norm_path = Path(os.path.normpath(str(path)))
        norm_anchor = Path(os.path.normpath(str(anchor)))
        rel = norm_path.relative_to(norm_anchor)
    except ValueError:
        return True
    cur = norm_anchor
    if is_reparse_or_link(cur):
        return False
    for part in rel.parts:
        cur = cur / part
        if is_reparse_or_link(cur):
            return False
    return True


def _resolve_console_title_name(
    raw_keys: Sequence[str],
    fallback_name: str,
) -> Tuple[str, Optional[str]]:
    """Resolve a console TitleID/Serial against known & runtime catalogs, keeping fallback_name if unrecognized."""
    for raw_key in raw_keys:
        key = str(raw_key or "").strip()
        if not key:
            continue
        if is_recognized_known_game(key):
            pretty, appid = resolve_canonical_game_info(key)
            if pretty:
                return pretty, appid
    return fallback_name, None


def _clean_launcher_title(raw: object) -> str:
    txt = str(raw or "").replace("\u00a0", " ")
    return re.sub(r"\s+", " ", txt).strip()


def _collect_epic_manifests(program_data: Optional[Path]) -> List[Tuple[str, Path]]:
    """Collect (DisplayName, InstallLocation) pairs from Epic Games Launcher .item manifests."""
    if program_data is None:
        return []
    manifests_dir = program_data / "Epic" / "EpicGamesLauncher" / "Data" / "Manifests"
    if not _is_safe_real_dir(manifests_dir, program_data):
        return []

    results: List[Tuple[str, Path]] = []
    seen: Set[str] = set()
    try:
        entries = sorted(os.scandir(manifests_dir), key=lambda x: x.name.lower())
    except OSError:
        return []

    for item in entries:
        if not _entry_is_file(item) or is_reparse_or_link(item):
            continue
        if not item.name.lower().endswith(".item"):
            continue
        try:
            data = json.loads(Path(item.path).read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if bool(data.get("bIsIncompleteInstall", False)):
            continue
        if data.get("bIsApplication") is False:
            continue

        cats = data.get("AppCategories")
        if isinstance(cats, list):
            cats_low = {str(c).strip().lower() for c in cats if str(c).strip()}
            if cats_low & {"engines", "plugins", "addons", "dlc"} and "games" not in cats_low:
                continue

        main_app = str(data.get("MainGameAppName") or "").strip()
        app_name = str(data.get("AppName") or "").strip()
        if main_app and app_name and main_app != app_name:
            continue

        display_name = _clean_launcher_title(data.get("DisplayName"))
        install_raw = str(data.get("InstallLocation") or "").strip()
        if not display_name or not install_raw:
            continue
        install_dir = Path(install_raw)
        if not _safe_is_dir(install_dir) or is_reparse_or_link(install_dir):
            continue
        key = normalize_path_key(install_dir)
        if key in seen:
            continue
        seen.add(key)
        results.append((display_name, install_dir))

    return results


def _collect_gog_installs(roots: SystemRoots) -> Tuple[List[Path], List[Tuple[str, Path]]]:
    """Collect GOG Galaxy library roots and (title, install_dir) pairs from config/DB/registry/files."""
    candidate_roots: List[Tuple[Path, Optional[Path]]] = []
    games: List[Tuple[str, Path]] = []
    seen_games: Set[str] = set()

    def _add_game(raw_title: object, p: Path) -> None:
        if not _is_safe_real_dir(p):
            return
        title = _clean_launcher_title(raw_title) or p.name
        key = normalize_path_key(p)
        if key in seen_games:
            return
        seen_games.add(key)
        games.append((title, p))

    if roots.program_data is not None:
        galaxy_dir = roots.program_data / "GOG.com" / "Galaxy"
        if _is_safe_real_dir(galaxy_dir, roots.program_data):
            cfg_path = galaxy_dir / "config.json"
            if _safe_is_file(cfg_path) and not is_reparse_or_link(cfg_path):
                try:
                    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                    if isinstance(cfg, dict):
                        lp = cfg.get("libraryPath")
                        if isinstance(lp, str) and lp.strip():
                            candidate_roots.append((Path(lp.strip()), None))
                        ips = cfg.get("installationPaths")
                        if isinstance(ips, list):
                            for item in ips:
                                if isinstance(item, str) and item.strip():
                                    candidate_roots.append((Path(item.strip()), None))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
                    pass

            db_path = galaxy_dir / "storage" / "galaxy-2.0.db"
            if (
                _is_safe_real_dir(db_path.parent, galaxy_dir)
                and _safe_is_file(db_path)
                and not is_reparse_or_link(db_path)
            ):
                conn: Optional[sqlite3.Connection] = None
                try:
                    db_uri = f"{db_path.resolve().as_uri()}?mode=ro"
                    conn = sqlite3.connect(db_uri, uri=True, timeout=0.5)
                    cur = conn.cursor()
                    ibp_cols = {str(r[1]) for r in cur.execute("PRAGMA table_info(InstalledBaseProducts)").fetchall()}
                    if {"productId", "installationPath"}.issubset(ibp_cols):
                        ld_cols = {str(r[1]) for r in cur.execute("PRAGMA table_info(LimitedDetails)").fetchall()}
                        titles_by_pid: Dict[str, str] = {}
                        if {"productId", "title"}.issubset(ld_cols):
                            for pid, tval in cur.execute("SELECT productId, title FROM LimitedDetails").fetchall():
                                if pid is not None and tval:
                                    titles_by_pid[str(pid)] = str(tval)
                        for pid, ipath in cur.execute(
                            "SELECT productId, installationPath FROM InstalledBaseProducts"
                        ).fetchall():
                            if ipath:
                                p_dir = Path(str(ipath).strip())
                                t_str = titles_by_pid.get(str(pid), "") if pid is not None else ""
                                _add_game(t_str or p_dir.name, p_dir)
                except (OSError, sqlite3.Error, ValueError):
                    pass
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except sqlite3.Error:
                            pass

    if roots.use_system_registry and os.name == "nt":
        try:
            import winreg

            for reg_sub in (r"SOFTWARE\WOW6432Node\GOG.com\Games", r"SOFTWARE\GOG.com\Games"):
                try:
                    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_sub) as parent_k:
                        idx = 0
                        while True:
                            try:
                                sub_name = winreg.EnumKey(parent_k, idx)
                                idx += 1
                            except OSError:
                                break
                            try:
                                with winreg.OpenKey(parent_k, sub_name) as game_k:
                                    g_path = ""
                                    for val_k in ("path", "PATH"):
                                        try:
                                            v, _ = winreg.QueryValueEx(game_k, val_k)
                                            if v:
                                                g_path = str(v).strip()
                                                break
                                        except OSError:
                                            continue
                                    if not g_path:
                                        continue
                                    g_name = ""
                                    for name_k in ("gameName", "GAMENAME", "GameName"):
                                        try:
                                            v, _ = winreg.QueryValueEx(game_k, name_k)
                                            if v:
                                                g_name = str(v).strip()
                                                break
                                        except OSError:
                                            continue
                                    _add_game(g_name or Path(g_path).name, Path(g_path))
                            except OSError:
                                continue
                except OSError:
                    continue

            for paths_sub in (
                r"SOFTWARE\WOW6432Node\GOG.com\GalaxyClient\paths",
                r"SOFTWARE\GOG.com\GalaxyClient\paths",
            ):
                try:
                    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, paths_sub) as pk:
                        lp_val, _ = winreg.QueryValueEx(pk, "libraryPath")
                        if lp_val:
                            candidate_roots.append((Path(str(lp_val).strip()), None))
                except OSError:
                    continue
        except Exception:
            pass

    for drv in get_local_drives():
        candidate_roots.append((drv / "GOG Games", drv))
        candidate_roots.append((drv / "GOG Galaxy" / "Games", drv))
    candidate_roots.append((roots.program_files_x86 / "GOG Galaxy" / "Games", roots.program_files_x86))
    candidate_roots.append((roots.program_files / "GOG Galaxy" / "Games", roots.program_files))

    existing_roots: List[Path] = []
    seen_roots: Set[str] = set()
    for r, anchor in candidate_roots:
        if not _is_safe_real_dir(r, anchor):
            continue
        rk = normalize_path_key(r)
        if rk in seen_roots:
            continue
        seen_roots.add(rk)
        existing_roots.append(r)

    for lib_root in existing_roots:
        try:
            with os.scandir(lib_root) as it:
                for sub_de in it:
                    if not _entry_is_dir(sub_de) or is_reparse_or_link(sub_de):
                        continue
                    sub_dir = Path(sub_de.path)
                    try:
                        with os.scandir(sub_dir) as sub_it:
                            for f_de in sub_it:
                                if (
                                    _entry_is_file(f_de)
                                    and not is_reparse_or_link(f_de)
                                    and f_de.name.lower().startswith("goggame-")
                                    and f_de.name.lower().endswith(".info")
                                ):
                                    try:
                                        info = json.loads(Path(f_de.path).read_text(encoding="utf-8-sig"))
                                        if isinstance(info, dict) and info.get("name"):
                                            _add_game(info["name"], sub_dir)
                                            break
                                    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
                                        continue
                    except OSError:
                        continue
        except OSError:
            continue

    return existing_roots, games


def _collect_heroic_installs(roaming_appdata: Path) -> Tuple[List[Path], List[Tuple[str, Path]]]:
    """Collect Heroic Games Launcher library roots and (title, install_dir) pairs."""
    heroic_dir = roaming_appdata / "heroic"
    if not _is_safe_real_dir(heroic_dir, roaming_appdata):
        return [], []

    lib_roots: List[Path] = []
    seen_roots: Set[str] = set()
    games: List[Tuple[str, Path]] = []
    seen_games: Set[str] = set()

    def _add_lib(raw: object) -> None:
        if not isinstance(raw, str) or not raw.strip():
            return
        p = Path(raw.strip())
        if not _is_safe_real_dir(p):
            return
        rk = normalize_path_key(p)
        if rk not in seen_roots:
            seen_roots.add(rk)
            lib_roots.append(p)

    def _add_game(raw_title: object, raw_path: object) -> None:
        if not isinstance(raw_path, str) or not raw_path.strip():
            return
        p = Path(raw_path.strip())
        if not _is_safe_real_dir(p):
            return
        title = _clean_launcher_title(raw_title) or p.name
        gk = normalize_path_key(p)
        if gk not in seen_games:
            seen_games.add(gk)
            games.append((title, p))

    cfg_path = heroic_dir / "config.json"
    if _safe_is_file(cfg_path) and not is_reparse_or_link(cfg_path):
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(cfg, dict):
                ds = cfg.get("defaultSettings")
                if isinstance(ds, dict):
                    _add_lib(ds.get("defaultInstallPath"))
                _add_lib(cfg.get("defaultInstallPath"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            pass

    store_files = (
        heroic_dir / "legendaryConfig" / "legendary" / "installed.json",
        heroic_dir / "gog_store" / "installed.json",
        heroic_dir / "nile_config" / "nile" / "installed.json",
    )
    for sf in store_files:
        if not _is_safe_real_dir(sf.parent, heroic_dir) or not _safe_is_file(sf) or is_reparse_or_link(sf):
            continue
        try:
            data = json.loads(sf.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            continue

        items: List[dict] = []
        if isinstance(data, list):
            items = [x for x in data if isinstance(x, dict)]
        elif isinstance(data, dict):
            if isinstance(data.get("installed"), list):
                items = [x for x in data["installed"] if isinstance(x, dict)]
            else:
                items = [v for v in data.values() if isinstance(v, dict)]

        for item in items:
            if bool(item.get("is_dlc", False)):
                continue
            install_raw = item.get("install_path") or item.get("installPath") or item.get("path")
            title_raw = item.get("title") or item.get("app_title") or item.get("name")
            _add_game(title_raw, install_raw)

    return lib_roots, games


def _collect_ea_installs(roots: SystemRoots) -> Tuple[List[Path], List[Tuple[str, Path]]]:
    """Collect EA App / Origin library roots and (title, install_dir) pairs from INI configs, registry, and standard paths."""
    lib_roots: List[Path] = []
    seen_roots: Set[str] = set()
    games: List[Tuple[str, Path]] = []
    seen_games: Set[str] = set()

    def _add_lib(raw: object) -> None:
        if not isinstance(raw, str) or not raw.strip():
            return
        p = Path(raw.strip())
        if not _is_safe_real_dir(p):
            return
        rk = normalize_path_key(p)
        if rk not in seen_roots:
            seen_roots.add(rk)
            lib_roots.append(p)

    def _add_game(raw_title: object, raw_path: object) -> None:
        if not isinstance(raw_path, str) or not raw_path.strip():
            return
        p = Path(raw_path.strip())
        if not _is_safe_real_dir(p):
            return
        title = _clean_launcher_title(raw_title) or p.name
        gk = normalize_path_key(p)
        if gk not in seen_games:
            seen_games.add(gk)
            games.append((title, p))

    # EA Desktop user_*.ini -> user.downloadinplacedir=...
    ea_desktop_dir = roots.local_appdata / "Electronic Arts" / "EA Desktop"
    if _is_safe_real_dir(ea_desktop_dir, roots.local_appdata):
        try:
            for de in os.scandir(ea_desktop_dir):
                if (
                    _entry_is_file(de)
                    and not is_reparse_or_link(de)
                    and de.name.lower().startswith("user_")
                    and de.name.lower().endswith(".ini")
                ):
                    try:
                        txt = Path(de.path).read_text(encoding="utf-8", errors="ignore")
                        for ln in txt.splitlines():
                            if "=" not in ln:
                                continue
                            k, v = ln.split("=", 1)
                            if k.strip().lower() == "user.downloadinplacedir" and v.strip():
                                _add_lib(v.strip().strip('"'))
                    except OSError:
                        continue
        except OSError:
            pass

    if roots.use_system_registry and os.name == "nt":
        try:
            import winreg

            for parent_sub in (
                r"SOFTWARE\WOW6432Node\EA Games",
                r"SOFTWARE\EA Games",
                r"SOFTWARE\WOW6432Node\Origin Games",
                r"SOFTWARE\Origin Games",
            ):
                try:
                    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, parent_sub) as pk:
                        idx = 0
                        while True:
                            try:
                                sub_name = winreg.EnumKey(pk, idx)
                                idx += 1
                            except OSError:
                                break
                            try:
                                with winreg.OpenKey(pk, sub_name) as gk:
                                    g_path = ""
                                    for val_k in ("Install Dir", "InstallDir", "InstallLocation"):
                                        try:
                                            v, _ = winreg.QueryValueEx(gk, val_k)
                                            if v:
                                                g_path = str(v).strip()
                                                break
                                        except OSError:
                                            continue
                                    if g_path:
                                        g_title = sub_name
                                        try:
                                            dn, _ = winreg.QueryValueEx(gk, "DisplayName")
                                            if dn:
                                                g_title = str(dn).strip()
                                        except OSError:
                                            pass
                                        _add_game(g_title, g_path)
                            except OSError:
                                continue
                except OSError:
                    continue
        except Exception:
            pass

    for pf in (roots.program_files, roots.program_files_x86):
        _add_lib(str(pf / "EA Games"))
        _add_lib(str(pf / "Origin Games"))
    for drv in get_local_drives():
        _add_lib(str(drv / "EA Games"))
        _add_lib(str(drv / "Origin Games"))

    return lib_roots, games


def _collect_battlenet_installs(roots: SystemRoots) -> Tuple[List[Path], List[Tuple[str, Path]]]:
    """Collect Battle.net library roots and installed Blizzard titles."""
    lib_roots: List[Path] = []
    seen_roots: Set[str] = set()
    games: List[Tuple[str, Path]] = []
    seen_games: Set[str] = set()

    def _add_lib(raw: object) -> None:
        if not isinstance(raw, str) or not raw.strip():
            return
        p = Path(raw.strip())
        if not _is_safe_real_dir(p):
            return
        rk = normalize_path_key(p)
        if rk not in seen_roots:
            seen_roots.add(rk)
            lib_roots.append(p)

    def _add_game(raw_title: object, raw_path: object) -> None:
        if not isinstance(raw_path, str) or not raw_path.strip():
            return
        p = Path(raw_path.strip())
        if not _is_safe_real_dir(p):
            return
        title = _clean_launcher_title(raw_title) or p.name
        gk = normalize_path_key(p)
        if gk not in seen_games:
            seen_games.add(gk)
            games.append((title, p))

    bnet_cfg = roots.roaming_appdata / "Battle.net" / "Battle.net.config"
    if _is_safe_real_dir(bnet_cfg.parent, roots.roaming_appdata) and _safe_is_file(bnet_cfg) and not is_reparse_or_link(bnet_cfg):
        try:
            cfg = json.loads(bnet_cfg.read_text(encoding="utf-8-sig"))
            if isinstance(cfg, dict):
                client = cfg.get("Client")
                if isinstance(client, dict):
                    inst = client.get("Install")
                    if isinstance(inst, dict):
                        _add_lib(inst.get("DefaultInstallPath"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            pass

    if roots.use_system_registry and os.name == "nt":
        try:
            import winreg

            for reg_sub in (
                r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
            ):
                try:
                    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_sub) as pk:
                        idx = 0
                        while True:
                            try:
                                sub_name = winreg.EnumKey(pk, idx)
                                idx += 1
                            except OSError:
                                break
                            try:
                                with winreg.OpenKey(pk, sub_name) as uk:
                                    pub, _ = winreg.QueryValueEx(uk, "Publisher")
                                    if "blizzard" not in str(pub or "").lower():
                                        continue
                                    loc, _ = winreg.QueryValueEx(uk, "InstallLocation")
                                    dn = sub_name
                                    try:
                                        dn_v, _ = winreg.QueryValueEx(uk, "DisplayName")
                                        if dn_v:
                                            dn = str(dn_v).strip()
                                    except OSError:
                                        pass
                                    if dn.lower() != "battle.net":
                                        _add_game(dn, str(loc or ""))
                            except OSError:
                                continue
                except OSError:
                    continue
        except Exception:
            pass

    for pf in (roots.program_files_x86, roots.program_files):
        _add_lib(str(pf / "Battle.net"))
    for drv in get_local_drives():
        _add_lib(str(drv / "Battle.net"))

    return lib_roots, games


def _collect_amazon_games_installs(roots: SystemRoots) -> Tuple[List[Path], List[Tuple[str, Path]]]:
    """Collect Amazon Games library roots and (title, install_dir) pairs from GameInstallInfo.sqlite."""
    lib_roots: List[Path] = []
    seen_roots: Set[str] = set()
    games: List[Tuple[str, Path]] = []
    seen_games: Set[str] = set()

    def _add_lib(raw: object) -> None:
        if not isinstance(raw, str) or not raw.strip():
            return
        p = Path(raw.strip())
        if not _is_safe_real_dir(p):
            return
        rk = normalize_path_key(p)
        if rk not in seen_roots:
            seen_roots.add(rk)
            lib_roots.append(p)

    def _add_game(raw_title: object, raw_path: object) -> None:
        if not isinstance(raw_path, str) or not raw_path.strip():
            return
        p = Path(raw_path.strip())
        if not _is_safe_real_dir(p):
            return
        title = _clean_launcher_title(raw_title) or p.name
        gk = normalize_path_key(p)
        if gk not in seen_games:
            seen_games.add(gk)
            games.append((title, p))

    amz_db = roots.local_appdata / "Amazon Games" / "Data" / "Games" / "Sql" / "GameInstallInfo.sqlite"
    if _is_safe_real_dir(amz_db.parent, roots.local_appdata) and _safe_is_file(amz_db) and not is_reparse_or_link(amz_db):
        conn: Optional[sqlite3.Connection] = None
        try:
            db_uri = f"{amz_db.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(db_uri, uri=True, timeout=0.5)
            cur = conn.cursor()
            cols = {str(r[1]) for r in cur.execute("PRAGMA table_info(DbSet)").fetchall()}
            if {"ProductTitle", "InstallDirectory"}.issubset(cols):
                has_inst_col = "Installed" in cols
                sql = (
                    "SELECT ProductTitle, InstallDirectory, Installed FROM DbSet"
                    if has_inst_col
                    else "SELECT ProductTitle, InstallDirectory, 1 FROM DbSet"
                )
                for title, idir, is_inst in cur.execute(sql).fetchall():
                    if has_inst_col and not is_inst:
                        continue
                    if idir:
                        _add_game(title, str(idir))
                        p_dir = Path(str(idir).strip())
                        if p_dir.parent != p_dir:
                            _add_lib(str(p_dir.parent))
        except (OSError, sqlite3.Error, ValueError):
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    for drv in get_local_drives():
        _add_lib(str(drv / "Amazon Games" / "Library"))
    for pf in (roots.program_files, roots.program_files_x86):
        _add_lib(str(pf / "Amazon Games" / "Library"))

    return lib_roots, games


def _collect_itch_installs(roots: SystemRoots) -> Tuple[List[Path], List[Tuple[str, Path]]]:
    """Collect itch.io desktop library roots and (title, install_dir) pairs from butler.db."""
    lib_roots: List[Path] = []
    seen_roots: Set[str] = set()
    games: List[Tuple[str, Path]] = []
    seen_games: Set[str] = set()

    def _add_lib(p: Path) -> None:
        if not _is_safe_real_dir(p):
            return
        rk = normalize_path_key(p)
        if rk not in seen_roots:
            seen_roots.add(rk)
            lib_roots.append(p)

    def _add_game(raw_title: object, p: Path) -> None:
        if not _is_safe_real_dir(p):
            return
        title = _clean_launcher_title(raw_title) or p.name
        gk = normalize_path_key(p)
        if gk not in seen_games:
            seen_games.add(gk)
            games.append((title, p))

    itch_db = roots.roaming_appdata / "itch" / "db" / "butler.db"
    if _is_safe_real_dir(itch_db.parent, roots.roaming_appdata) and _safe_is_file(itch_db) and not is_reparse_or_link(itch_db):
        conn: Optional[sqlite3.Connection] = None
        try:
            db_uri = f"{itch_db.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(db_uri, uri=True, timeout=0.5)
            cur = conn.cursor()
            loc_cols = {str(r[1]) for r in cur.execute("PRAGMA table_info(install_locations)").fetchall()}
            loc_map: Dict[str, Path] = {}
            if {"id", "path"}.issubset(loc_cols):
                for lid, lpath in cur.execute("SELECT id, path FROM install_locations").fetchall():
                    if lid is not None and lpath:
                        lp = Path(str(lpath).strip())
                        loc_map[str(lid)] = lp
                        _add_lib(lp)
            cave_cols = {str(r[1]) for r in cur.execute("PRAGMA table_info(caves)").fetchall()}
            game_cols = {str(r[1]) for r in cur.execute("PRAGMA table_info(games)").fetchall()}
            if {"game_id", "install_location_id", "install_folder_name"}.issubset(cave_cols):
                titles_by_gid: Dict[str, str] = {}
                if {"id", "title"}.issubset(game_cols):
                    for gid, title in cur.execute("SELECT id, title FROM games").fetchall():
                        if gid is not None and title:
                            titles_by_gid[str(gid)] = str(title)
                for gid, lid, folder_name in cur.execute(
                    "SELECT game_id, install_location_id, install_folder_name FROM caves"
                ).fetchall():
                    base_lp = loc_map.get(str(lid))
                    if base_lp is None or not folder_name:
                        continue
                    cand_dir = base_lp / str(folder_name).strip()
                    if _is_safe_real_dir(cand_dir, base_lp):
                        _add_game(titles_by_gid.get(str(gid), "") or cand_dir.name, cand_dir)
        except (OSError, sqlite3.Error, ValueError):
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    return lib_roots, games


def _collect_playnite_installs(
    roots: SystemRoots,
    portable_roots: Optional[Iterable[Path]] = None,
) -> Tuple[List[Path], List[Tuple[str, Path]]]:
    """Collect installed games from Playnite library JSON files (Roaming + portable)."""
    lib_roots: List[Path] = []
    seen_roots: Set[str] = set()
    games: List[Tuple[str, Path]] = []
    seen_games: Set[str] = set()

    def _add_lib(p: Path) -> None:
        if not _is_safe_real_dir(p):
            return
        rk = normalize_path_key(p)
        if rk not in seen_roots:
            seen_roots.add(rk)
            lib_roots.append(p)

    def _add_game(raw_title: object, raw_path: object) -> None:
        if not isinstance(raw_path, str) or not raw_path.strip():
            return
        p = Path(raw_path.strip())
        if not _is_safe_real_dir(p):
            return
        title = _clean_launcher_title(raw_title) or p.name
        gk = normalize_path_key(p)
        if gk not in seen_games:
            seen_games.add(gk)
            games.append((title, p))
        if p.parent != p:
            _add_lib(p.parent)

    games_dirs: List[Tuple[Path, Path]] = [
        (roots.roaming_appdata / "Playnite" / "library" / "games", roots.roaming_appdata)
    ]
    for cand in portable_roots or []:
        if (
            _safe_is_file(cand / "Playnite.DesktopApp.exe")
            or _safe_is_file(cand / "Playnite.FullscreenApp.exe")
            or "playnite" in cand.name.lower()
        ):
            games_dirs.append((cand / "library" / "games", cand))

    seen_gdirs: Set[str] = set()
    for gdir, anchor in games_dirs:
        if not _is_safe_real_dir(gdir, anchor):
            continue
        gk_dir = normalize_path_key(gdir)
        if gk_dir in seen_gdirs:
            continue
        seen_gdirs.add(gk_dir)
        try:
            count = 0
            with os.scandir(gdir) as it:
                for de in it:
                    if count >= 2000:
                        break
                    if not _entry_is_file(de) or is_reparse_or_link(de) or not de.name.lower().endswith(".json"):
                        continue
                    count += 1
                    try:
                        st = de.stat(follow_symlinks=False)
                        if st.st_size > 256 * 1024:
                            continue
                        obj = json.loads(Path(de.path).read_text(encoding="utf-8-sig"))
                    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if not bool(obj.get("IsInstalled", False)):
                        continue
                    _add_game(obj.get("Name"), obj.get("InstallDirectory"))
        except OSError:
            continue

    return lib_roots, games


def suggest_default_game_roots(
    steam_resolver: Optional[SteamResolver] = None,
    roots: Optional[SystemRoots] = None,
) -> List[str]:
    """Return existing common game installation root directories on mounted local drives."""
    roots = roots or SystemRoots.from_environment()
    candidates: List[Path] = []
    local_drives = get_local_drives()
    for drive in local_drives:
        drive_letter = drive.drive[:1].upper()
        if not _safe_is_dir(drive) or is_reparse_or_link(drive):
            continue
        for sub in ("Games", "Giochi", "Game", "XboxGames", "Repacks", "Epic Games"):
            p = drive / sub
            if _safe_is_dir(p) and not is_reparse_or_link(p):
                candidates.append(p)

        # On secondary drives (D:..Z:), check if games are stored directly in the drive root (e.g. G:\ and I:\)
        if drive_letter != "C":
            try:
                has_gaming_root = _safe_is_file(drive / ".GamingRoot")
                known_hits = 0
                with os.scandir(drive) as it:
                    for item in it:
                        if not _entry_is_dir(item) or is_reparse_or_link(item):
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
            candidates.append(common)

    for pf_base in (roots.program_files, roots.program_files_x86):
        candidates.append(pf_base / "Epic Games")

    for _, install_dir in _collect_epic_manifests(roots.program_data):
        if install_dir.parent != install_dir:
            candidates.append(install_dir.parent)

    gog_roots, gog_installs = _collect_gog_installs(roots)
    candidates.extend(gog_roots)
    for _, install_dir in gog_installs:
        if install_dir.parent != install_dir:
            candidates.append(install_dir.parent)

    heroic_roots, heroic_installs = _collect_heroic_installs(roots.roaming_appdata)
    candidates.extend(heroic_roots)
    for _, install_dir in heroic_installs:
        if install_dir.parent != install_dir:
            candidates.append(install_dir.parent)

    ea_roots, ea_installs = _collect_ea_installs(roots)
    candidates.extend(ea_roots)
    for _, install_dir in ea_installs:
        if install_dir.parent != install_dir:
            candidates.append(install_dir.parent)

    bnet_roots, bnet_installs = _collect_battlenet_installs(roots)
    candidates.extend(bnet_roots)
    for _, install_dir in bnet_installs:
        if install_dir.parent != install_dir:
            candidates.append(install_dir.parent)

    amz_roots, amz_installs = _collect_amazon_games_installs(roots)
    candidates.extend(amz_roots)
    for _, install_dir in amz_installs:
        if install_dir.parent != install_dir:
            candidates.append(install_dir.parent)

    itch_roots, itch_installs = _collect_itch_installs(roots)
    candidates.extend(itch_roots)
    for _, install_dir in itch_installs:
        if install_dir.parent != install_dir:
            candidates.append(install_dir.parent)

    playnite_roots, playnite_installs = _collect_playnite_installs(roots)
    candidates.extend(playnite_roots)
    for _, install_dir in playnite_installs:
        if install_dir.parent != install_dir:
            candidates.append(install_dir.parent)

    seen: Set[str] = set()
    result: List[str] = []
    for p in candidates:
        if (
            not _safe_is_dir(p)
            or is_reparse_or_link(p)
            or is_forbidden_library_or_dest_root(p, allow_temp=True, allow_secondary_drive_root=True)[0]
        ):
            continue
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
        self._dynamic_dedicated_roots: Set[str] = set()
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
        self._dynamic_dedicated_roots.clear()
        self._entries.clear()
        self._set_excluded_roots(excluded_roots)

        epic_installs = _collect_epic_manifests(self.roots.program_data)
        _, gog_installs = _collect_gog_installs(self.roots)
        _, heroic_installs = _collect_heroic_installs(self.roots.roaming_appdata)
        _, ea_installs = _collect_ea_installs(self.roots)
        _, bnet_installs = _collect_battlenet_installs(self.roots)
        _, amz_installs = _collect_amazon_games_installs(self.roots)
        _, itch_installs = _collect_itch_installs(self.roots)
        portable_launcher_cands = self._iter_portable_candidates(game_library_roots)
        _, playnite_installs = _collect_playnite_installs(self.roots, portable_roots=portable_launcher_cands)

        # 1. Dedicated & official platforms
        self._discover_minecraft(game_library_roots=game_library_roots)
        self._discover_steam_userdata()
        self._discover_ubisoft()
        self._discover_rockstar_games()
        self._discover_ea_and_battlenet_saves()
        self._discover_uwp_xbox(enable_heuristics=enable_heuristics)

        # 2. Standalone / DRM-Free / SteamEmu in Roaming & Public\Documents & Documents + Console Emulators
        self._discover_roaming_emulators()
        self._discover_public_and_docs_emulators()
        self._discover_console_emulators(game_library_roots=game_library_roots)

        # Seed dynamic aliases from Steam, Epic, GOG, Heroic, EA, Battle.net, Amazon, itch, Playnite BEFORE Step 3/4/5
        pre_step3_pairs: List[Tuple[str, Optional[str]]] = []
        for aid, sname in self.steam_resolver._local_names.items():
            pre_step3_pairs.append((sname, aid))
        for aid, sname in self.steam_resolver.cached_items_snapshot():
            pre_step3_pairs.append((sname, aid))
        all_launcher_installs = (
            epic_installs
            + gog_installs
            + heroic_installs
            + ea_installs
            + bnet_installs
            + amz_installs
            + itch_installs
            + playnite_installs
        )
        for title, _ in all_launcher_installs:
            pre_step3_pairs.append((title, None))
        for ent in self._entries:
            pre_step3_pairs.append((ent.name, ent.appid))
        set_runtime_game_aliases(pre_step3_pairs)

        # 3. Portable saves inside launcher installs & game library folders ("percorso dell'app")
        probed_install_keys: Set[str] = set()
        for title, install_dir in all_launcher_installs:
            if (
                self._is_inside_excluded(install_dir)
                or is_reparse_or_link(install_dir)
                or not _safe_is_dir(install_dir)
            ):
                continue
            ikey = normalize_path_key(install_dir)
            if ikey in probed_install_keys:
                continue
            probed_install_keys.add(ikey)
            try:
                self._inspect_single_game_install_dir(install_dir, display_name_override=title)
            except OSError:
                continue

        for lib_root_str in game_library_roots or []:
            lib_root = Path(lib_root_str)
            if _safe_is_dir(lib_root) and not is_reparse_or_link(lib_root) and not self._is_inside_excluded(lib_root):
                self._discover_in_game_library(lib_root, probed_install_keys=probed_install_keys)

        # 4. User seed list + high-confidence game folders (My Games, Saved Games)
        self._discover_seed_folders()
        self._discover_my_games_and_saved_games()

        # Refresh dynamic aliases from Steam manifests, launcher titles, cache, and discovered entries
        # so engine-suffixed folders (e.g. '<GameTitle>Game') auto-match and promote automatically.
        dynamic_pairs: List[Tuple[str, Optional[str]]] = list(pre_step3_pairs)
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
                if _entry_is_dir(c)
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
                    _entry_is_file(e)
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
                        if _entry_is_file(item):
                            return True
                        if _entry_is_dir(item) and depth < max_depth:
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

    def _iter_portable_candidates(self, game_library_roots: Optional[List[str]]) -> List[Path]:
        """Return deduplicated non-reparse, non-excluded root and depth-1 subdirectories under game_library_roots."""
        cands: List[Path] = []
        seen: Set[str] = set()

        def _push(p: Path) -> None:
            if not _safe_is_dir(p) or is_reparse_or_link(p) or self._is_inside_excluded(p):
                return
            k = normalize_path_key(p)
            if k not in seen:
                seen.add(k)
                cands.append(p)

        for lib_str in game_library_roots or []:
            lib_p = Path(lib_str)
            if not _safe_is_dir(lib_p) or is_reparse_or_link(lib_p) or self._is_inside_excluded(lib_p):
                continue
            _push(lib_p)
            try:
                with os.scandir(lib_p) as it:
                    for sub in it:
                        if (
                            _entry_is_dir(sub)
                            and not is_reparse_or_link(sub)
                            and not self._is_inside_excluded(sub.path)
                            and not sub.name.startswith(".")
                            and not is_ignored_temp_or_safety_dir(sub.name)
                        ):
                            _push(Path(sub.path))
            except OSError:
                continue
        return cands

    # ------------------------------------------------------------------
    # 1. Official launchers & Minecraft (per-world isolated discovery)
    # ------------------------------------------------------------------
    @staticmethod
    def _format_bedrock_edition_title(folder_name: str) -> str:
        """Derive a clean display title for any GDK Bedrock container folder."""
        cleaned = (folder_name or "").strip()
        if cleaned.lower() == "minecraft bedrock":
            return "Minecraft Bedrock"
        if " " in cleaned:
            return re.sub(r"\s+", " ", cleaned)
        return humanize_folder_name(cleaned)

    def _discover_bedrock_gdk_containers(self) -> None:
        """Structurally discover any GDK Bedrock Edition container (Stable, Preview, Education, custom forks)."""
        for base_dir in (self.roots.roaming_appdata, self.roots.local_appdata):
            if not _safe_is_dir(base_dir) or is_reparse_or_link(base_dir) or self._is_inside_excluded(base_dir):
                continue
            try:
                candidates = sorted(os.scandir(base_dir), key=lambda x: x.name.lower())
            except OSError:
                continue
            for item in candidates:
                if not _entry_is_dir(item) or is_reparse_or_link(item) or self._is_inside_excluded(item.path):
                    continue
                low = item.name.lower()
                if (
                    low in IGNORED_VENDOR_NAMES
                    or low in _IGNORED_BEDROCK_CONTAINERS
                    or low.startswith(".")
                    or is_ignored_temp_or_safety_dir(item.name)
                ):
                    continue
                container_path = Path(item.path)
                users_dir = container_path / "Users"
                matched_users = False
                if _is_safe_real_dir(users_dir, container_path) and not self._is_inside_excluded(users_dir):
                    if low == "minecraft bedrock":
                        matched_users = True
                    else:
                        try:
                            with os.scandir(users_dir) as u_it:
                                for u_de in u_it:
                                    if (
                                        not _entry_is_dir(u_de)
                                        or is_reparse_or_link(u_de)
                                        or u_de.name.startswith(".")
                                        or is_ignored_temp_or_safety_dir(u_de.name)
                                    ):
                                        continue
                                    u_path = Path(u_de.path)
                                    if _is_safe_real_dir(u_path / "games" / "com.mojang", u_path):
                                        matched_users = True
                                        break
                        except OSError:
                            matched_users = False

                if matched_users:
                    self._dynamic_dedicated_roots.add(normalize_path_key(container_path))
                    game_prefix = self._format_bedrock_edition_title(item.name)
                    self._discover_bedrock_users_root(users_dir, edition_tag="", game_prefix=game_prefix)
                    continue

                # Standalone/portable Bedrock layout without Users/<id> indirection
                direct_cm = container_path / "games" / "com.mojang"
                direct_worlds = direct_cm / "minecraftWorlds"
                if (
                    _is_safe_real_dir(direct_cm, container_path)
                    and _is_safe_real_dir(direct_worlds, direct_cm)
                    and not self._is_inside_excluded(direct_cm)
                    and self._dir_has_any_content(direct_worlds)
                ):
                    self._dynamic_dedicated_roots.add(normalize_path_key(container_path))
                    game_prefix = self._format_bedrock_edition_title(item.name)
                    self._discover_bedrock_com_mojang(direct_cm, tag_prefix="", game_prefix=game_prefix)

    def _discover_bedrock_uwp_packages(self) -> None:
        """Structurally discover any UWP package containing LocalState\\games\\com.mojang (Stable, Preview/Beta, Education)."""
        packages_dir = self.roots.local_appdata / "Packages"
        if not _is_safe_real_dir(packages_dir, self.roots.local_appdata) or self._is_inside_excluded(packages_dir):
            return
        try:
            pkgs = sorted(os.scandir(packages_dir), key=lambda x: x.name.lower())
        except OSError:
            return
        for pkg in pkgs:
            try:
                if (
                    not _entry_is_dir(pkg)
                    or is_reparse_or_link(pkg)
                    or self._is_inside_excluded(pkg.path)
                    or is_ignored_temp_or_safety_dir(pkg.name)
                ):
                    continue
                pkg_low = pkg.name.lower()
                if any(pkg_low.startswith(pref) for pref in IGNORED_UWP_PREFIXES):
                    continue
                pkg_path = Path(pkg.path)
                com_mojang = pkg_path / "LocalState" / "games" / "com.mojang"
                if not _is_safe_real_dir(com_mojang, pkg_path) or self._is_inside_excluded(com_mojang):
                    continue
                self._dynamic_dedicated_roots.add(normalize_path_key(pkg_path))
                if pkg_low.startswith("microsoft.minecraftuwp_"):
                    game_prefix = "Minecraft Bedrock"
                elif pkg_low.startswith("microsoft.minecraftwindowsbeta_") or (
                    "minecraft" in pkg_low and ("beta" in pkg_low or "preview" in pkg_low)
                ):
                    game_prefix = "Minecraft Bedrock Preview"
                elif "minecraft" in pkg_low and "education" in pkg_low:
                    game_prefix = "Minecraft Education"
                else:
                    friendly = self._clean_uwp_package_name(pkg.name)
                    pretty, _ = resolve_canonical_game_info(friendly)
                    game_prefix = pretty
                self._discover_bedrock_com_mojang(com_mojang, tag_prefix="Legacy UWP • ", game_prefix=game_prefix)
            except OSError:
                continue

    def _discover_minecraft(self, game_library_roots: Optional[List[str]] = None) -> None:
        # GDK Bedrock Editions (structural scan: Stable, Preview, Education, or any custom com.mojang GDK container)
        self._discover_bedrock_gdk_containers()

        # Java Edition: each world subfolder inside .minecraft\saves as its own entry
        java_saves = self.roots.roaming_appdata / ".minecraft" / "saves"
        if _is_safe_real_dir(java_saves, self.roots.roaming_appdata):
            self._discover_minecraft_worlds_in_folder(
                java_saves,
                game_prefix="Minecraft Java",
                root_prefix="Mondo Java",
                is_bedrock=False,
            )

        # Legacy UWP Bedrock packages (structural scan: UWP Stable, WindowsBeta/Preview, Education, etc.)
        self._discover_bedrock_uwp_packages()

        # Third-party Minecraft launchers (Prism, Modrinth, CurseForge, MultiMC, ATLauncher, GDLauncher, Lunar Client)
        launcher_scans: List[Tuple[Path, Optional[Path], str, Tuple[str, ...]]] = [
            (self.roots.roaming_appdata / "PrismLauncher" / "instances", self.roots.roaming_appdata, "PrismLauncher", ("minecraft/saves", ".minecraft/saves")),
            (self.roots.roaming_appdata / "ModrinthApp" / "profiles", self.roots.roaming_appdata, "ModrinthApp", ("saves",)),
            (self.roots.user_profile / "curseforge" / "minecraft" / "Instances", self.roots.user_profile, "CurseForge", ("saves",)),
            (self.roots.roaming_appdata / "MultiMC" / "instances", self.roots.roaming_appdata, "MultiMC", (".minecraft/saves", "minecraft/saves", "saves")),
            (self.roots.local_appdata / "MultiMC" / "instances", self.roots.local_appdata, "MultiMC", (".minecraft/saves", "minecraft/saves", "saves")),
            (self.roots.user_profile / "MultiMC" / "instances", self.roots.user_profile, "MultiMC", (".minecraft/saves", "minecraft/saves", "saves")),
            (self.roots.roaming_appdata / "ATLauncher" / "instances", self.roots.roaming_appdata, "ATLauncher", ("saves", ".minecraft/saves", "minecraft/saves")),
            (self.roots.local_appdata / "ATLauncher" / "instances", self.roots.local_appdata, "ATLauncher", ("saves", ".minecraft/saves", "minecraft/saves")),
            (self.roots.user_profile / "ATLauncher" / "instances", self.roots.user_profile, "ATLauncher", ("saves", ".minecraft/saves", "minecraft/saves")),
        ]
        gd_rels = ("saves", ".minecraft/saves", "minecraft/saves", "instance/saves")
        for gd_name in ("gdlauncher", "gdlauncher_next", "gdlauncher_carbon"):
            for gd_base in (self.roots.roaming_appdata, self.roots.local_appdata):
                launcher_scans.append((gd_base / gd_name / "instances", gd_base, "GDLauncher", gd_rels))
                launcher_scans.append((gd_base / gd_name / "data" / "instances", gd_base, "GDLauncher", gd_rels))
        for lunar_anchor in (self.roots.user_profile, self.roots.roaming_appdata):
            lunar_base = lunar_anchor / ".lunarclient"
            launcher_scans.append((lunar_base / "offline", lunar_anchor, "Lunar Client", ("saves",)))
            launcher_scans.append((lunar_base / "profiles", lunar_anchor, "Lunar Client", ("saves",)))

        portable_cands = self._iter_portable_candidates(game_library_roots)
        for cand in portable_cands:
            clow = cand.name.lower()
            inst_dir = cand / "instances"
            if _is_safe_real_dir(inst_dir, cand):
                if (
                    _safe_is_file(cand / "MultiMC.exe")
                    or _safe_is_file(cand / "multimc.cfg")
                    or clow == "multimc"
                ):
                    launcher_scans.append((inst_dir, cand, "MultiMC", (".minecraft/saves", "minecraft/saves", "saves")))
                elif _safe_is_file(cand / "ATLauncher.exe") or clow == "atlauncher":
                    launcher_scans.append((inst_dir, cand, "ATLauncher", ("saves", ".minecraft/saves", "minecraft/saves")))

        seen_launcher_roots: Set[str] = set()
        for inst_root, inst_anchor, lname, rels in launcher_scans:
            if not _is_safe_real_dir(inst_root, inst_anchor) or self._is_inside_excluded(inst_root):
                continue
            rk = normalize_path_key(inst_root)
            if rk in seen_launcher_roots:
                continue
            seen_launcher_roots.add(rk)
            self._scan_minecraft_launcher_instances(inst_root, lname, rels)

        # Minecraft Dungeons & Minecraft Legends
        spinoff_specs = (
            (self.roots.saved_games / "Mojang Studios" / "Dungeons", self.roots.saved_games, "Minecraft Dungeons (Saved Games/Mojang Studios)", "Saved Games/Mojang Studios", "1672970"),
            (self.roots.local_appdata / "Dungeons", self.roots.local_appdata, "Minecraft Dungeons (AppData/Local)", "AppData/Local", "1672970"),
            (self.roots.saved_games / "Mojang Studios" / "Legends", self.roots.saved_games, "Minecraft Legends (Saved Games/Mojang Studios)", "Saved Games/Mojang Studios", "1928870"),
            (self.roots.local_appdata / "Legends", self.roots.local_appdata, "Minecraft Legends (AppData/Local)", "AppData/Local", "1928870"),
        )
        for sp_path, sp_anchor, sp_name, sp_root_lbl, sp_appid in spinoff_specs:
            if _is_safe_real_dir(sp_path, sp_anchor) and not self._is_inside_excluded(sp_path):
                self._add_entry(
                    sp_name,
                    sp_path,
                    SourceType.OFFICIAL,
                    sp_root_lbl,
                    appid=sp_appid,
                )

        mojang_local = self.roots.local_appdata / "Mojang"
        if _is_safe_real_dir(mojang_local, self.roots.local_appdata) and not self._is_inside_excluded(mojang_local):
            try:
                for sub_de in sorted(os.scandir(mojang_local), key=lambda x: x.name.lower()):
                    if not _entry_is_dir(sub_de) or is_reparse_or_link(sub_de) or self._is_inside_excluded(sub_de.path):
                        continue
                    slow = sub_de.name.lower()
                    if "dungeon" in slow:
                        self._add_entry(
                            "Minecraft Dungeons (AppData/Local/Mojang)",
                            Path(sub_de.path),
                            SourceType.OFFICIAL,
                            "AppData/Local/Mojang",
                            appid="1672970",
                        )
                    elif "legend" in slow:
                        self._add_entry(
                            "Minecraft Legends (AppData/Local/Mojang)",
                            Path(sub_de.path),
                            SourceType.OFFICIAL,
                            "AppData/Local/Mojang",
                            appid="1928870",
                        )
            except OSError:
                pass

    def _discover_bedrock_users_root(
        self, users_root: Path, edition_tag: str, *, game_prefix: str = "Minecraft Bedrock"
    ) -> None:
        try:
            subdirs = sorted(os.scandir(users_root), key=lambda x: x.name.lower())
        except OSError:
            return
        for user_de in subdirs:
            if not _entry_is_dir(user_de) or is_reparse_or_link(user_de) or self._is_inside_excluded(user_de.path):
                continue
            if is_ignored_temp_or_safety_dir(user_de.name) or user_de.name.startswith("."):
                continue
            user_path = Path(user_de.path)
            shared_tag = "Shared • " if user_de.name.lower() == "shared" else ""
            full_tag = f"{edition_tag}{shared_tag}"
            com_mojang = user_path / "games" / "com.mojang"
            if _is_safe_real_dir(com_mojang, user_path):
                self._discover_bedrock_com_mojang(com_mojang, tag_prefix=full_tag, game_prefix=game_prefix)

            # Preserve any unexpected non-'games' subfolders under Users\<id>
            try:
                for extra in sorted(os.scandir(user_path), key=lambda x: x.name.lower()):
                    if not _entry_is_dir(extra) or is_reparse_or_link(extra):
                        continue
                    el = extra.name.lower()
                    if (
                        el == "games"
                        or el in NON_GAME_SUBTREE_DIRS
                        or extra.name.startswith(".")
                        or is_ignored_temp_or_safety_dir(extra.name)
                    ):
                        continue
                    self._add_entry(
                        f"{game_prefix} ({full_tag}Dati Bedrock: {extra.name})",
                        Path(extra.path),
                        SourceType.OFFICIAL,
                        f"{full_tag}Dati Bedrock: {extra.name}",
                    )
            except OSError:
                continue

    def _discover_bedrock_com_mojang(
        self, com_mojang: Path, tag_prefix: str, *, game_prefix: str = "Minecraft Bedrock"
    ) -> None:
        worlds_dir = com_mojang / "minecraftWorlds"
        if _safe_is_dir(worlds_dir) and not is_reparse_or_link(worlds_dir):
            self._discover_minecraft_worlds_in_folder(
                worlds_dir,
                game_prefix=game_prefix,
                root_prefix=f"{tag_prefix}Mondo Bedrock",
                tag_prefix=f"{tag_prefix}Mondo: ",
                is_bedrock=True,
            )

        try:
            subdirs = sorted(os.scandir(com_mojang), key=lambda x: x.name.lower())
        except OSError:
            return
        for item in subdirs:
            if not _entry_is_dir(item) or is_reparse_or_link(item):
                continue
            il = item.name.lower()
            if il == "minecraftworlds" or il in NON_GAME_SUBTREE_DIRS:
                continue
            if is_ignored_temp_or_safety_dir(item.name) or item.name.startswith("."):
                continue
            self._add_entry(
                f"{game_prefix} ({tag_prefix}Dati Bedrock: {item.name})",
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
            if not _entry_is_dir(item) or is_reparse_or_link(item) or self._is_inside_excluded(item.path):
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
                    if not _entry_is_dir(item) or is_reparse_or_link(item) or self._is_inside_excluded(item.path):
                        continue
                    if is_ignored_temp_or_safety_dir(item.name) or item.name.startswith("."):
                        continue
                    inst_path = Path(item.path)
                    for rel in rel_candidates:
                        saves_dir = inst_path / rel
                        if _is_safe_real_dir(saves_dir, inst_path):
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
            if not _safe_is_dir(userdata_dir) or is_reparse_or_link(userdata_dir):
                continue
            try:
                with os.scandir(userdata_dir) as accounts_it:
                    for acc in accounts_it:
                        if not _entry_is_dir(acc) or is_reparse_or_link(acc) or not acc.name.isdigit():
                            continue
                        self._scan_steam_account_userdata(Path(acc.path), acc.name)
            except OSError:
                continue

    def _scan_steam_account_userdata(self, account_dir: Path, account_id: str) -> None:
        try:
            with os.scandir(account_dir) as it:
                for item in it:
                    if not _entry_is_dir(item) or is_reparse_or_link(item):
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
        savegames_candidates: List[Tuple[Path, Optional[Path]]] = [
            (pf / "Ubisoft" / "Ubisoft Game Launcher" / "savegames", pf)
            for pf in (self.roots.program_files_x86, self.roots.program_files)
        ]
        if os.name == "nt" and self.roots.use_system_registry:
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
                                inst_dir = Path(str(val).strip())
                                savegames_candidates.append((inst_dir / "savegames", inst_dir))
                    except OSError:
                        continue
            except Exception:
                pass

        seen_roots: Set[str] = set()
        for savegames_root, anchor in savegames_candidates:
            if not _is_safe_real_dir(savegames_root, anchor) or self._is_inside_excluded(savegames_root):
                continue
            rk = normalize_path_key(savegames_root)
            if rk in seen_roots:
                continue
            seen_roots.add(rk)
            try:
                with os.scandir(savegames_root) as users_it:
                    for user_dir in users_it:
                        if not _entry_is_dir(user_dir) or is_reparse_or_link(user_dir):
                            continue
                        with os.scandir(user_dir.path) as games_it:
                            for gdir in games_it:
                                if _entry_is_dir(gdir) and not is_reparse_or_link(gdir):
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

    def _discover_rockstar_games(self) -> None:
        """Discover per-title / per-Profile save folders under Documents\\Rockstar Games."""
        for docs_root in self.roots.document_roots():
            rockstar_root = docs_root / "Rockstar Games"
            if (
                not _is_safe_real_dir(rockstar_root, docs_root)
                or self._is_inside_excluded(rockstar_root)
            ):
                continue
            try:
                title_dirs = sorted(os.scandir(rockstar_root), key=lambda x: x.name.lower())
            except OSError:
                continue
            for title_de in title_dirs:
                if (
                    not _entry_is_dir(title_de)
                    or is_reparse_or_link(title_de)
                    or self._is_inside_excluded(title_de.path)
                ):
                    continue
                tlow = title_de.name.lower()
                if (
                    tlow in ("social club", "launcher")
                    or tlow in NON_GAME_SUBTREE_DIRS
                    or tlow in IGNORED_VENDOR_NAMES
                    or tlow.startswith(".")
                    or is_ignored_temp_or_safety_dir(title_de.name)
                ):
                    continue
                title_path = Path(title_de.path)
                pretty_title, resolved_appid = resolve_canonical_game_info(title_de.name)

                profiles_dir = title_path / "Profiles"
                added_profiles = False
                if (
                    _safe_is_dir(profiles_dir)
                    and not is_reparse_or_link(profiles_dir)
                    and not self._is_inside_excluded(profiles_dir)
                ):
                    try:
                        prof_entries = sorted(os.scandir(profiles_dir), key=lambda x: x.name.lower())
                    except OSError:
                        prof_entries = []
                    for prof_de in prof_entries:
                        if (
                            not _entry_is_dir(prof_de)
                            or is_reparse_or_link(prof_de)
                            or self._is_inside_excluded(prof_de.path)
                            or prof_de.name.startswith(".")
                            or is_ignored_temp_or_safety_dir(prof_de.name)
                        ):
                            continue
                        prof_path = Path(prof_de.path)
                        if not self._dir_has_any_content(prof_path):
                            continue
                        self._add_entry(
                            f"{pretty_title} (Rockstar/{prof_de.name})",
                            prof_path,
                            SourceType.OFFICIAL,
                            f"Documents/Rockstar Games/{title_de.name}",
                            appid=resolved_appid,
                        )
                        added_profiles = True

                if not added_profiles and self._dir_has_any_content(title_path):
                    self._add_entry(
                        f"{pretty_title} (Rockstar Games)",
                        title_path,
                        SourceType.OFFICIAL,
                        "Documents/Rockstar Games",
                        appid=resolved_appid,
                    )

    def _discover_ea_and_battlenet_saves(self) -> None:
        """Discover per-title EA App / Origin / BioWare and Battle.net / Blizzard save folders in Documents."""
        ea_skip = {"ea desktop", "origin", "ea app", "launcher", "cache", "logs"}
        for docs_root in self.roots.document_roots():
            for vendor_dir_name, tag_lbl in (
                ("Electronic Arts", "EA App"),
                ("EA Games", "EA App"),
                ("BioWare", "EA/BioWare"),
            ):
                vendor_root = docs_root / vendor_dir_name
                if not _is_safe_real_dir(vendor_root, docs_root) or self._is_inside_excluded(vendor_root):
                    continue
                try:
                    children = sorted(os.scandir(vendor_root), key=lambda x: x.name.lower())
                except OSError:
                    continue
                for child_de in children:
                    if (
                        not _entry_is_dir(child_de)
                        or is_reparse_or_link(child_de)
                        or self._is_inside_excluded(child_de.path)
                    ):
                        continue
                    clow = child_de.name.lower()
                    if (
                        clow in ea_skip
                        or clow in NON_GAME_STUDIO_SUBFOLDERS
                        or clow in NON_GAME_SUBTREE_DIRS
                        or clow.startswith(".")
                        or is_ignored_temp_or_safety_dir(child_de.name)
                    ):
                        continue
                    cpath = Path(child_de.path)
                    if not self._dir_has_any_content(cpath):
                        continue
                    pretty, appid = resolve_canonical_game_info(child_de.name)
                    self._add_entry(
                        f"{pretty} ({tag_lbl})",
                        cpath,
                        SourceType.OFFICIAL,
                        f"Documents/{vendor_dir_name}",
                        appid=appid,
                    )

            for bnet_folder in (
                "Diablo II",
                "Diablo III",
                "Diablo IV",
                "StarCraft",
                "StarCraft II",
                "Warcraft III",
                "Heroes of the Storm",
                "Overwatch",
                "Hearthstone",
            ):
                bp = docs_root / bnet_folder
                if (
                    _is_safe_real_dir(bp, docs_root)
                    and not self._is_inside_excluded(bp)
                    and self._dir_has_any_content(bp)
                ):
                    pretty, appid = resolve_canonical_game_info(bnet_folder)
                    self._add_entry(
                        f"{pretty} (Battle.net)",
                        bp,
                        SourceType.OFFICIAL,
                        "Documents/Battle.net",
                        appid=appid,
                    )

    def _discover_uwp_xbox(self, *, enable_heuristics: bool = True) -> None:
        packages_dir = self.roots.local_appdata / "Packages"
        if not _is_safe_real_dir(packages_dir, self.roots.local_appdata):
            return
        try:
            with os.scandir(packages_dir) as it:
                for pkg in it:
                    try:
                        if not _entry_is_dir(pkg) or is_reparse_or_link(pkg) or self._is_inside_excluded(pkg.path):
                            continue
                        pkg_lower = pkg.name.lower()
                        if any(pkg_lower.startswith(pref) for pref in IGNORED_UWP_PREFIXES):
                            continue
                        pkg_path = Path(pkg.path)
                        wgs_dir = pkg_path / "SystemAppData" / "wgs"
                        if _is_safe_real_dir(wgs_dir, pkg_path) and self._dir_has_any_content(wgs_dir):
                            friendly = self._clean_uwp_package_name(pkg.name)
                            pretty, appid = resolve_canonical_game_info(friendly)
                            self._add_entry(
                                f"{pretty} (Xbox/Store)",
                                wgs_dir,
                                SourceType.OFFICIAL,
                                "Packages UWP/Xbox",
                                appid=appid,
                            )
                            continue
                        if (
                            not enable_heuristics
                            or normalize_path_key(pkg_path) in self._dynamic_dedicated_roots
                            or self._overlaps_seen_path(pkg_path)
                        ):
                            continue
                        for state_name in ("LocalState", "RoamingState"):
                            state_dir = pkg_path / state_name
                            if not _is_safe_real_dir(state_dir, pkg_path) or self._is_inside_excluded(state_dir):
                                continue
                            reason, has_autocloud = self._analyze_uwp_state_dir(state_dir)
                            if not reason:
                                continue
                            friendly = self._clean_uwp_package_name(pkg.name)
                            pretty, appid = resolve_canonical_game_info(friendly)
                            promote = is_recognized_game_variant(friendly, appid) or has_autocloud
                            self._add_entry(
                                f"{pretty} (Xbox/Store)",
                                state_dir,
                                SourceType.OFFICIAL if promote else SourceType.CANDIDATE,
                                f"Packages UWP/{state_name}",
                                selected=promote,
                                is_candidate=not promote,
                                appid=appid,
                                notes="" if promote else reason,
                            )
                            break
                    except OSError:
                        continue
        except OSError:
            pass

    @staticmethod
    def _analyze_uwp_state_dir(state_dir: Path) -> Tuple[Optional[str], bool]:
        """Strict game-save detector for UWP Packages\\<pkg>\\LocalState or RoamingState (avoids app noise)."""
        stack: List[Tuple[Path, int]] = [(state_dir, 0)]
        visited = 0
        max_items = 250
        strong_reason: Optional[str] = None
        has_autocloud = False

        while stack and visited < max_items:
            cur, depth = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        visited += 1
                        if visited > max_items:
                            break
                        if is_reparse_or_link(entry):
                            continue
                        lname = entry.name.lower()
                        if _entry_is_dir(entry):
                            if (
                                is_ignored_temp_or_safety_dir(entry.name)
                                or lname in NON_GAME_SUBTREE_DIRS
                                or lname in _CHROMIUM_DIR_MARKERS
                                or lname == "unity"
                            ):
                                continue
                            sub_path = Path(entry.path)
                            ue_save_games = sub_path / "SaveGames"
                            ue_win_no_editor = sub_path / "Config" / "WindowsNoEditor"
                            ue_win = sub_path / "Config" / "Windows"
                            if lname == "saved" and (
                                (
                                    _safe_is_dir(ue_save_games)
                                    and not is_reparse_or_link(ue_save_games)
                                    and SaveDiscovery._dir_has_any_content(ue_save_games, max_depth=3)
                                )
                                or (_safe_is_dir(ue_win_no_editor) and not is_reparse_or_link(ue_win_no_editor))
                                or (_safe_is_dir(ue_win) and not is_reparse_or_link(ue_win))
                            ):
                                if not strong_reason:
                                    strong_reason = "Motore Unreal (Saved)"
                            elif (
                                lname in _UWP_STRICT_SAVE_DIRS or _SAVE_SUBDIR_NAME_RE.match(lname)
                            ) and SaveDiscovery._dir_has_any_content(sub_path, max_depth=3):
                                if not strong_reason:
                                    strong_reason = f"Sottocartella '{entry.name}'"
                            if depth < 3:
                                stack.append((sub_path, depth + 1))
                        elif _entry_is_file(entry):
                            if lname == "steam_autocloud.vdf":
                                has_autocloud = True
                                if not strong_reason:
                                    strong_reason = "Steam Cloud (steam_autocloud.vdf)"
                                continue
                            ext = Path(lname).suffix
                            if ext in SAVE_FILE_EXTENSIONS:
                                if not strong_reason:
                                    strong_reason = f"File di salvataggio ({ext})"
                            elif lname in _MS_PROFILE_FILE_MARKERS:
                                if not strong_reason:
                                    strong_reason = f"File '{entry.name}'"
                        if strong_reason and has_autocloud:
                            return strong_reason, True
            except OSError:
                continue
        return strong_reason, has_autocloud

    @staticmethod
    def _clean_uwp_package_name(pkg_name: str) -> str:
        base = pkg_name.split("_", 1)[0]
        parts = base.split(".")
        if len(parts) >= 2:
            return parts[-1]
        return base

    # ------------------------------------------------------------------
    # 2. Standalone / DRM-Free / SteamEmu & Console Emulators
    # ------------------------------------------------------------------
    def _discover_roaming_emulators(self) -> None:
        non_steam_roots = {"Goldberg UplayEmu Saves", "Goldberg EOS Emu Saves"}
        for folder_name, label in ROAMING_EMU_APPID_ROOTS.items():
            emu_root = self.roots.roaming_appdata / folder_name
            if not _is_safe_real_dir(emu_root, self.roots.roaming_appdata):
                continue
            self._scan_emulator_appid_tree(
                emu_root,
                label,
                f"Roaming/{folder_name}",
                is_steam_appid=(folder_name not in non_steam_roots),
            )

        steam_roaming = self.roots.roaming_appdata / "Steam"
        if _is_safe_real_dir(steam_roaming, self.roots.roaming_appdata):
            for sub in ROAMING_STEAM_SUBEMU_ROOTS:
                sub_dir = steam_roaming / sub
                if _is_safe_real_dir(sub_dir, steam_roaming):
                    self._scan_emulator_appid_tree(sub_dir, sub, f"Roaming/Steam/{sub}")

    def _discover_public_and_docs_emulators(self) -> None:
        public_steam = self.roots.public_documents / "Steam"
        if _is_safe_real_dir(public_steam, self.roots.public_documents):
            try:
                with os.scandir(public_steam) as it:
                    for emu_dir in it:
                        if _entry_is_dir(emu_dir) and not is_reparse_or_link(emu_dir):
                            self._scan_emulator_appid_tree(
                                Path(emu_dir.path),
                                f"Public/{emu_dir.name}",
                                f"Public/Documents/Steam/{emu_dir.name}",
                            )
            except OSError:
                pass

        for folder in ("EMPRESS", "OnlineFix", "uPlay", "Socialclub", "Goldberg SteamEmu Saves"):
            p = self.roots.public_documents / folder
            if _is_safe_real_dir(p, self.roots.public_documents):
                self._scan_emulator_appid_tree(p, f"Public/{folder}", f"Public/Documents/{folder}")

        for docs_root in self.roots.document_roots():
            for folder in ("CPY_SAVES", "SKIDROW", "FLT", "Steam", "Goldberg SteamEmu Saves"):
                p = docs_root / folder
                if _is_safe_real_dir(p, docs_root) and not self._is_inside_excluded(p):
                    self._scan_emulator_appid_tree(p, f"Docs/{folder}", f"Documents/{folder}")

    def _scan_yuzu_like_save_root(
        self,
        save_root: Path,
        emu_label: str,
        root_label: str,
        *,
        anchor: Optional[Path] = None,
    ) -> None:
        """Scan Switch emulator save tree (<space>/<profile>/<TitleID_16hex>) for Yuzu and forks."""
        if not _is_safe_real_dir(save_root, anchor) or self._is_inside_excluded(save_root):
            return
        found_titles = False
        try:
            with os.scandir(save_root) as it_space:
                for space_dir in it_space:
                    if not _entry_is_dir(space_dir) or is_reparse_or_link(space_dir) or self._is_inside_excluded(space_dir.path):
                        continue
                    with os.scandir(space_dir.path) as it_prof:
                        for prof_dir in it_prof:
                            if not _entry_is_dir(prof_dir) or is_reparse_or_link(prof_dir) or self._is_inside_excluded(prof_dir.path):
                                continue
                            with os.scandir(prof_dir.path) as it_title:
                                for title_dir in it_title:
                                    if (
                                        not _entry_is_dir(title_dir)
                                        or is_reparse_or_link(title_dir)
                                        or self._is_inside_excluded(title_dir.path)
                                        or title_dir.name.startswith(".")
                                        or is_ignored_temp_or_safety_dir(title_dir.name)
                                    ):
                                        continue
                                    tpath = Path(title_dir.path)
                                    if not self._dir_has_any_content(tpath):
                                        continue
                                    pretty, appid = _resolve_console_title_name(
                                        (title_dir.name,),
                                        f"Switch Title {title_dir.name.upper()}",
                                    )
                                    self._add_entry(
                                        f"{pretty} ({emu_label}/{prof_dir.name[:8]})",
                                        tpath,
                                        SourceType.EMULATOR,
                                        root_label,
                                        appid=appid,
                                    )
                                    found_titles = True
        except OSError:
            pass
        if not found_titles and self._dir_has_any_content(save_root):
            self._add_entry(
                f"{emu_label} (Salvataggi Switch)",
                save_root,
                SourceType.EMULATOR,
                root_label,
            )

    def _discover_console_emulators(self, game_library_roots: Optional[List[str]] = None) -> None:
        """Discover console emulator save directories (Switch, 3DS, GC/Wii, PS2, PS3, PSP, Wii U, RetroArch) and Godot/Ren'Py."""
        portable_cands = self._iter_portable_candidates(game_library_roots)

        # 1. Switch Yuzu-family: Yuzu, Sudachi, Suyu, Eden (Roaming + portable user\nand\user\save)
        yuzu_roots: List[Tuple[Path, str, str, Path]] = [
            (
                self.roots.roaming_appdata / emu_dir / "nand" / "user" / "save",
                emu_label,
                f"Roaming/{emu_dir}",
                self.roots.roaming_appdata,
            )
            for emu_dir, emu_label in (
                ("yuzu", "Yuzu"),
                ("sudachi", "Sudachi"),
                ("suyu", "Suyu"),
                ("eden", "Eden"),
            )
        ]
        for cand in portable_cands:
            p_yuzu = cand / "user" / "nand" / "user" / "save"
            if _is_safe_real_dir(p_yuzu, cand):
                cname_low = cand.name.lower()
                if "sudachi" in cname_low or _safe_is_file(cand / "sudachi.exe"):
                    plbl = "Sudachi"
                elif "suyu" in cname_low or _safe_is_file(cand / "suyu.exe"):
                    plbl = "Suyu"
                elif "eden" in cname_low or _safe_is_file(cand / "eden.exe"):
                    plbl = "Eden"
                elif "yuzu" in cname_low or _safe_is_file(cand / "yuzu.exe"):
                    plbl = "Yuzu"
                else:
                    plbl = f"Switch: {humanize_folder_name(cand.name)}"
                yuzu_roots.append((p_yuzu, plbl, f"Portatile/{cand.name}", cand))
        seen_yuzu: Set[str] = set()
        for y_save, y_lbl, y_root_lbl, y_anchor in yuzu_roots:
            yk = normalize_path_key(y_save)
            if yk in seen_yuzu:
                continue
            seen_yuzu.add(yk)
            self._scan_yuzu_like_save_root(y_save, y_lbl, y_root_lbl, anchor=y_anchor)

        # 2. Nintendo 3DS: Citra, Azahar, Lime3DS (Roaming + portable user\sdmc\Nintendo 3DS)
        roots_3ds: List[Tuple[Path, str, str, Path]] = [
            (
                self.roots.roaming_appdata / emu_folder / "sdmc" / "Nintendo 3DS",
                emu_label,
                f"Roaming/{emu_folder}",
                self.roots.roaming_appdata,
            )
            for emu_folder, emu_label in (("Citra", "Citra"), ("Azahar", "Azahar"), ("Lime3DS", "Lime3DS"))
        ]
        for cand in portable_cands:
            p_3ds = cand / "user" / "sdmc" / "Nintendo 3DS"
            if _is_safe_real_dir(p_3ds, cand):
                cname_low = cand.name.lower()
                if "azahar" in cname_low or _safe_is_file(cand / "azahar.exe"):
                    plbl = "Azahar"
                elif "lime3ds" in cname_low or _safe_is_file(cand / "lime3ds-gui.exe") or _safe_is_file(cand / "lime3ds.exe"):
                    plbl = "Lime3DS"
                elif "citra" in cname_low or _safe_is_file(cand / "citra-qt.exe") or _safe_is_file(cand / "citra.exe"):
                    plbl = "Citra"
                else:
                    plbl = f"3DS: {humanize_folder_name(cand.name)}"
                roots_3ds.append((p_3ds, plbl, f"Portatile/{cand.name}", cand))
        seen_3ds: Set[str] = set()
        for root_3ds, emu_label, r3ds_lbl, r3ds_anchor in roots_3ds:
            if not _is_safe_real_dir(root_3ds, r3ds_anchor) or self._is_inside_excluded(root_3ds):
                continue
            k3 = normalize_path_key(root_3ds)
            if k3 in seen_3ds:
                continue
            seen_3ds.add(k3)
            found_3ds_titles = False
            try:
                for id0_de in sorted(os.scandir(root_3ds), key=lambda x: x.name.lower()):
                    if not _entry_is_dir(id0_de) or is_reparse_or_link(id0_de) or id0_de.name.startswith("."):
                        continue
                    for id1_de in sorted(os.scandir(id0_de.path), key=lambda x: x.name.lower()):
                        if not _entry_is_dir(id1_de) or is_reparse_or_link(id1_de) or id1_de.name.startswith("."):
                            continue
                        id1_path = Path(id1_de.path)
                        title_root = id1_path / "title"
                        if not _is_safe_real_dir(title_root, id1_path):
                            continue
                        for high_de in sorted(os.scandir(title_root), key=lambda x: x.name.lower()):
                            if not _entry_is_dir(high_de) or is_reparse_or_link(high_de) or high_de.name.startswith("."):
                                continue
                            for low_de in sorted(os.scandir(high_de.path), key=lambda x: x.name.lower()):
                                if (
                                    not _entry_is_dir(low_de)
                                    or is_reparse_or_link(low_de)
                                    or self._is_inside_excluded(low_de.path)
                                    or low_de.name.startswith(".")
                                    or is_ignored_temp_or_safety_dir(low_de.name)
                                ):
                                    continue
                                low_path = Path(low_de.path)
                                if not self._dir_has_any_content(low_path):
                                    continue
                                tid_full = (high_de.name + low_de.name).lower()
                                tid_low = low_de.name.lower()
                                pretty, appid = _resolve_console_title_name(
                                    (tid_full, tid_low),
                                    f"3DS Title {low_de.name.upper()}",
                                )
                                self._add_entry(
                                    f"{pretty} ({emu_label}/sdmc)",
                                    low_path,
                                    SourceType.EMULATOR,
                                    r3ds_lbl,
                                    appid=appid,
                                )
                                found_3ds_titles = True
            except OSError:
                pass
            if not found_3ds_titles and self._dir_has_any_content(root_3ds):
                self._add_entry(
                    f"Nintendo 3DS ({emu_label}/sdmc)",
                    root_3ds,
                    SourceType.EMULATOR,
                    r3ds_lbl,
                )

        # 3. Ryujinx: %APPDATA%\Ryujinx\bis\user\save\<SaveID> + portable\bis\user\save
        ryujinx_roots: List[Tuple[Path, Path, str]] = [
            (self.roots.roaming_appdata / "Ryujinx" / "bis" / "user" / "save", self.roots.roaming_appdata, "Roaming/Ryujinx")
        ]
        for cand in portable_cands:
            p_ryu = cand / "portable" / "bis" / "user" / "save"
            if _is_safe_real_dir(p_ryu, cand):
                ryujinx_roots.append((p_ryu, cand, f"Portatile/{cand.name}"))
        seen_ryu: Set[str] = set()
        for ryujinx_save_root, ryu_anchor, ryu_lbl in ryujinx_roots:
            if not _is_safe_real_dir(ryujinx_save_root, ryu_anchor) or self._is_inside_excluded(ryujinx_save_root):
                continue
            rk_ryu = normalize_path_key(ryujinx_save_root)
            if rk_ryu in seen_ryu:
                continue
            seen_ryu.add(rk_ryu)
            try:
                for slot_dir in sorted(os.scandir(ryujinx_save_root), key=lambda x: x.name.lower()):
                    if (
                        not _entry_is_dir(slot_dir)
                        or is_reparse_or_link(slot_dir)
                        or self._is_inside_excluded(slot_dir.path)
                        or slot_dir.name.startswith(".")
                        or is_ignored_temp_or_safety_dir(slot_dir.name)
                    ):
                        continue
                    slot_path = Path(slot_dir.path)
                    if not self._dir_has_any_content(slot_path):
                        continue
                    pretty, appid = _resolve_console_title_name(
                        (slot_dir.name,),
                        f"Switch Save {slot_dir.name}",
                    )
                    self._add_entry(
                        f"{pretty} (Ryujinx)",
                        slot_path,
                        SourceType.EMULATOR,
                        ryu_lbl,
                        appid=appid,
                    )
            except OSError:
                pass

        # 4. Dolphin Emulator (GameCube & Wii: Documents, Roaming + portable User\)
        dolphin_roots: List[Tuple[Path, Path, str]] = [
            (d / "Dolphin Emulator", d, "Documents/Dolphin Emulator") for d in self.roots.document_roots()
        ] + [(self.roots.roaming_appdata / "Dolphin Emulator", self.roots.roaming_appdata, "Roaming/Dolphin Emulator")]
        for cand in portable_cands:
            dol_user = cand / "User"
            has_dol_marker = (
                _safe_is_file(cand / "portable.txt")
                or _safe_is_file(cand / "Dolphin.exe")
                or _safe_is_file(cand / "DolphinQt.exe")
                or "dolphin" in cand.name.lower()
            )
            if (
                has_dol_marker
                and _is_safe_real_dir(dol_user, cand)
                and (_is_safe_real_dir(dol_user / "GC", dol_user) or _is_safe_real_dir(dol_user / "Wii", dol_user))
            ):
                dolphin_roots.append((dol_user, cand, f"Portatile/{cand.name}"))
        seen_dolphin: Set[str] = set()
        for dol_root, dol_anchor, dol_lbl in dolphin_roots:
            if not _is_safe_real_dir(dol_root, dol_anchor) or self._is_inside_excluded(dol_root):
                continue
            dk = normalize_path_key(dol_root)
            if dk in seen_dolphin:
                continue
            seen_dolphin.add(dk)

            gc_dir = dol_root / "GC"
            if _is_safe_real_dir(gc_dir, dol_root) and not self._is_inside_excluded(gc_dir):
                found_gc = False
                try:
                    for reg_de in sorted(os.scandir(gc_dir), key=lambda x: x.name.lower()):
                        if (
                            not _entry_is_dir(reg_de)
                            or is_reparse_or_link(reg_de)
                            or self._is_inside_excluded(reg_de.path)
                            or reg_de.name.startswith(".")
                            or is_ignored_temp_or_safety_dir(reg_de.name)
                        ):
                            continue
                        reg_path = Path(reg_de.path)
                        if self._dir_has_any_content(reg_path):
                            self._add_entry(
                                f"Dolphin GameCube (Dolphin/GC/{reg_de.name})",
                                reg_path,
                                SourceType.EMULATOR,
                                dol_lbl,
                            )
                            found_gc = True
                except OSError:
                    pass
                if not found_gc and self._dir_has_any_content(gc_dir):
                    self._add_entry(
                        "Dolphin GameCube (Dolphin/GC)",
                        gc_dir,
                        SourceType.EMULATOR,
                        dol_lbl,
                    )

            wii_dir = dol_root / "Wii"
            wii_title = wii_dir / "title"
            found_wii = False
            if _is_safe_real_dir(wii_title, dol_root) and not self._is_inside_excluded(wii_title):
                try:
                    for high_de in sorted(os.scandir(wii_title), key=lambda x: x.name.lower()):
                        if not _entry_is_dir(high_de) or is_reparse_or_link(high_de) or high_de.name.startswith("."):
                            continue
                        if high_de.name.lower() == "00000001":
                            continue
                        for low_de in sorted(os.scandir(high_de.path), key=lambda x: x.name.lower()):
                            if (
                                not _entry_is_dir(low_de)
                                or is_reparse_or_link(low_de)
                                or self._is_inside_excluded(low_de.path)
                                or low_de.name.startswith(".")
                                or is_ignored_temp_or_safety_dir(low_de.name)
                            ):
                                continue
                            tpath = Path(low_de.path)
                            if not self._dir_has_any_content(tpath):
                                continue
                            tid_full = (high_de.name + low_de.name).lower()
                            tid_low = low_de.name.lower()
                            pretty, appid = _resolve_console_title_name(
                                (tid_full, tid_low),
                                f"Wii Title {low_de.name.upper()}",
                            )
                            self._add_entry(
                                f"{pretty} (Dolphin/Wii)",
                                tpath,
                                SourceType.EMULATOR,
                                dol_lbl,
                                appid=appid,
                            )
                            found_wii = True
                except OSError:
                    pass
            if not found_wii and _is_safe_real_dir(wii_dir, dol_root) and not self._is_inside_excluded(wii_dir) and self._dir_has_any_content(wii_dir):
                self._add_entry(
                    "Dolphin Wii (Dolphin/Wii)",
                    wii_dir,
                    SourceType.EMULATOR,
                    dol_lbl,
                )

        # 5. PCSX2 (memcards & sstates: Documents, Roaming + portable.ini)
        pcsx2_roots: List[Tuple[Path, Path, str]] = [
            (d / "PCSX2", d, "Documents/PCSX2") for d in self.roots.document_roots()
        ] + [(self.roots.roaming_appdata / "PCSX2", self.roots.roaming_appdata, "Roaming/PCSX2")]
        for cand in portable_cands:
            has_p2_marker = (
                _safe_is_file(cand / "portable.ini")
                or _safe_is_file(cand / "pcsx2-qt.exe")
                or _safe_is_file(cand / "pcsx2-qtx64.exe")
                or _safe_is_file(cand / "pcsx2-qtx64-avx2.exe")
                or _safe_is_file(cand / "pcsx2.exe")
                or "pcsx2" in cand.name.lower()
            )
            if has_p2_marker and (
                _is_safe_real_dir(cand / "memcards", cand) or _is_safe_real_dir(cand / "sstates", cand)
            ):
                pcsx2_roots.append((cand, cand, f"Portatile/{cand.name}"))
        seen_pcsx2: Set[str] = set()
        for p2_root, p2_anchor, p2_lbl in pcsx2_roots:
            if not _is_safe_real_dir(p2_root, p2_anchor) or self._is_inside_excluded(p2_root):
                continue
            pk = normalize_path_key(p2_root)
            if pk in seen_pcsx2:
                continue
            seen_pcsx2.add(pk)
            for sub_name, disp in (("memcards", "PCSX2 Memory Cards (PCSX2)"), ("sstates", "PCSX2 Save States (PCSX2)")):
                sub_p = p2_root / sub_name
                if (
                    _is_safe_real_dir(sub_p, p2_root)
                    and not self._is_inside_excluded(sub_p)
                    and self._dir_has_any_content(sub_p)
                ):
                    self._add_entry(disp, sub_p, SourceType.EMULATOR, p2_lbl)

        # 6. RPCS3 (roaming + portable)
        rpcs3_roots: List[Tuple[Path, Path, str]] = [
            (self.roots.roaming_appdata / "rpcs3", self.roots.roaming_appdata, "Roaming/rpcs3")
        ]
        for cand in portable_cands:
            hdd_home = cand / "dev_hdd0" / "home"
            if _is_safe_real_dir(hdd_home, cand):
                rpcs3_roots.append((cand, cand, f"Portatile/{cand.name}"))
        seen_rpcs3: Set[str] = set()
        for rp_root, rp_anchor, rp_lbl in rpcs3_roots:
            home_dir = rp_root / "dev_hdd0" / "home"
            if not _is_safe_real_dir(home_dir, rp_anchor) or self._is_inside_excluded(home_dir):
                continue
            hk = normalize_path_key(home_dir)
            if hk in seen_rpcs3:
                continue
            seen_rpcs3.add(hk)
            try:
                for uid_de in sorted(os.scandir(home_dir), key=lambda x: x.name.lower()):
                    if not _entry_is_dir(uid_de) or is_reparse_or_link(uid_de) or uid_de.name.startswith("."):
                        continue
                    uid_path = Path(uid_de.path)
                    savedata_dir = uid_path / "savedata"
                    if not _is_safe_real_dir(savedata_dir, uid_path) or self._is_inside_excluded(savedata_dir):
                        continue
                    for tid_de in sorted(os.scandir(savedata_dir), key=lambda x: x.name.lower()):
                        if (
                            not _entry_is_dir(tid_de)
                            or is_reparse_or_link(tid_de)
                            or self._is_inside_excluded(tid_de.path)
                            or tid_de.name.startswith(".")
                            or is_ignored_temp_or_safety_dir(tid_de.name)
                        ):
                            continue
                        tpath = Path(tid_de.path)
                        if not self._dir_has_any_content(tpath):
                            continue
                        pretty, appid = _resolve_console_title_name(
                            (tid_de.name,),
                            f"PS3 Save {tid_de.name}",
                        )
                        self._add_entry(
                            f"{pretty} (RPCS3/{uid_de.name})",
                            tpath,
                            SourceType.EMULATOR,
                            rp_lbl,
                            appid=appid,
                        )
            except OSError:
                pass

        # 7. PPSSPP (Documents, Roaming, portable)
        ppsspp_savedata_roots: List[Tuple[Path, Path, str]] = [
            (d / "PPSSPP" / "PSP" / "SAVEDATA", d, "Documents/PPSSPP") for d in self.roots.document_roots()
        ] + [(self.roots.roaming_appdata / "PPSSPP" / "PSP" / "SAVEDATA", self.roots.roaming_appdata, "Roaming/PPSSPP")]
        for cand in portable_cands:
            has_exe = _safe_is_file(cand / "PPSSPPWindows64.exe") or _safe_is_file(cand / "PPSSPPWindows.exe")
            mem_sd = cand / "memstick" / "PSP" / "SAVEDATA"
            direct_sd = cand / "PSP" / "SAVEDATA"
            if _is_safe_real_dir(mem_sd, cand):
                ppsspp_savedata_roots.append((mem_sd, cand, f"Portatile/{cand.name}"))
            elif has_exe and _is_safe_real_dir(direct_sd, cand):
                ppsspp_savedata_roots.append((direct_sd, cand, f"Portatile/{cand.name}"))
        seen_ppsspp: Set[str] = set()
        for sd_dir, sd_anchor, psp_lbl in ppsspp_savedata_roots:
            if not _is_safe_real_dir(sd_dir, sd_anchor) or self._is_inside_excluded(sd_dir):
                continue
            sk = normalize_path_key(sd_dir)
            if sk in seen_ppsspp:
                continue
            seen_ppsspp.add(sk)
            try:
                for gid_de in sorted(os.scandir(sd_dir), key=lambda x: x.name.lower()):
                    if (
                        not _entry_is_dir(gid_de)
                        or is_reparse_or_link(gid_de)
                        or self._is_inside_excluded(gid_de.path)
                        or gid_de.name.startswith(".")
                        or is_ignored_temp_or_safety_dir(gid_de.name)
                    ):
                        continue
                    gpath = Path(gid_de.path)
                    if not self._dir_has_any_content(gpath):
                        continue
                    pretty, appid = _resolve_console_title_name(
                        (gid_de.name,),
                        f"PSP Save {gid_de.name}",
                    )
                    self._add_entry(
                        f"{pretty} (PPSSPP)",
                        gpath,
                        SourceType.EMULATOR,
                        psp_lbl,
                        appid=appid,
                    )
            except OSError:
                pass

        # 8. Cemu (roaming + portable)
        cemu_roots: List[Tuple[Path, Path, str]] = [
            (self.roots.roaming_appdata / "Cemu", self.roots.roaming_appdata, "Roaming/Cemu")
        ]
        for cand in portable_cands:
            mlc_save = cand / "mlc01" / "usr" / "save"
            if _is_safe_real_dir(mlc_save, cand):
                cemu_roots.append((cand, cand, f"Portatile/{cand.name}"))
        seen_cemu: Set[str] = set()
        for cm_root, cm_anchor, cm_lbl in cemu_roots:
            save_root = cm_root / "mlc01" / "usr" / "save"
            if not _is_safe_real_dir(save_root, cm_anchor) or self._is_inside_excluded(save_root):
                continue
            ck = normalize_path_key(save_root)
            if ck in seen_cemu:
                continue
            seen_cemu.add(ck)
            try:
                for high_de in sorted(os.scandir(save_root), key=lambda x: x.name.lower()):
                    if not _entry_is_dir(high_de) or is_reparse_or_link(high_de) or high_de.name.startswith("."):
                        continue
                    for low_de in sorted(os.scandir(high_de.path), key=lambda x: x.name.lower()):
                        if (
                            not _entry_is_dir(low_de)
                            or is_reparse_or_link(low_de)
                            or self._is_inside_excluded(low_de.path)
                            or low_de.name.startswith(".")
                            or is_ignored_temp_or_safety_dir(low_de.name)
                        ):
                            continue
                        low_path = Path(low_de.path)
                        tid_full = (high_de.name + low_de.name).lower()
                        tid_low = low_de.name.lower()
                        pretty, appid = _resolve_console_title_name(
                            (tid_full, tid_low),
                            f"Wii U Title {low_de.name.upper()}",
                        )

                        user_dir = low_path / "user"
                        found_user = False
                        if _is_safe_real_dir(user_dir, low_path) and not self._is_inside_excluded(user_dir):
                            try:
                                for uid_de in sorted(os.scandir(user_dir), key=lambda x: x.name.lower()):
                                    if (
                                        not _entry_is_dir(uid_de)
                                        or is_reparse_or_link(uid_de)
                                        or self._is_inside_excluded(uid_de.path)
                                        or uid_de.name.startswith(".")
                                        or is_ignored_temp_or_safety_dir(uid_de.name)
                                    ):
                                        continue
                                    upath = Path(uid_de.path)
                                    if self._dir_has_any_content(upath):
                                        self._add_entry(
                                            f"{pretty} (Cemu/{uid_de.name})",
                                            upath,
                                            SourceType.EMULATOR,
                                            cm_lbl,
                                            appid=appid,
                                        )
                                        found_user = True
                            except OSError:
                                pass
                        if not found_user and self._dir_has_any_content(low_path):
                            self._add_entry(
                                f"{pretty} (Cemu)",
                                low_path,
                                SourceType.EMULATOR,
                                cm_lbl,
                                appid=appid,
                            )
            except OSError:
                pass

        # 9. RetroArch (saves & states roaming + portable)
        retro_roots: List[Tuple[Path, Path, str]] = [
            (self.roots.roaming_appdata / "RetroArch", self.roots.roaming_appdata, "Roaming/RetroArch")
        ]
        for cand in portable_cands:
            if _safe_is_file(cand / "retroarch.cfg") or _safe_is_file(cand / "retroarch.exe"):
                retro_roots.append((cand, cand, f"Portatile/{cand.name}"))
        seen_retro: Set[str] = set()
        for ra_root, ra_anchor, ra_lbl in retro_roots:
            if not _is_safe_real_dir(ra_root, ra_anchor) or self._is_inside_excluded(ra_root):
                continue
            rk = normalize_path_key(ra_root)
            if rk in seen_retro:
                continue
            seen_retro.add(rk)
            for sub_name, disp in (("saves", "RetroArch Saves (RetroArch)"), ("states", "RetroArch Save States (RetroArch)")):
                sub_p = ra_root / sub_name
                if (
                    _is_safe_real_dir(sub_p, ra_root)
                    and not self._is_inside_excluded(sub_p)
                    and self._dir_has_any_content(sub_p)
                ):
                    self._add_entry(disp, sub_p, SourceType.EMULATOR, ra_lbl)

        # 9b. DuckStation (PS1: Documents, Roaming, Local + portable)
        duck_roots: List[Tuple[Path, Path, str]] = (
            [(d / "DuckStation", d, "Documents/DuckStation") for d in self.roots.document_roots()]
            + [
                (self.roots.roaming_appdata / "DuckStation", self.roots.roaming_appdata, "Roaming/DuckStation"),
                (self.roots.local_appdata / "DuckStation", self.roots.local_appdata, "AppData/Local/DuckStation"),
            ]
        )
        for cand in portable_cands:
            has_duck_marker = (
                _safe_is_file(cand / "duckstation-qt-x64-ReleaseLTCG.exe")
                or _safe_is_file(cand / "duckstation-qt-x64.exe")
                or _safe_is_file(cand / "duckstation.exe")
                or "duckstation" in cand.name.lower()
            )
            if has_duck_marker and (
                _is_safe_real_dir(cand / "memcards", cand) or _is_safe_real_dir(cand / "savestates", cand)
            ):
                duck_roots.append((cand, cand, f"Portatile/{cand.name}"))
        seen_duck: Set[str] = set()
        for dk_root, dk_anchor, dk_lbl in duck_roots:
            if not _is_safe_real_dir(dk_root, dk_anchor) or self._is_inside_excluded(dk_root):
                continue
            dk_k = normalize_path_key(dk_root)
            if dk_k in seen_duck:
                continue
            seen_duck.add(dk_k)
            for sub_name, disp in (
                ("memcards", "DuckStation Memory Cards (DuckStation)"),
                ("savestates", "DuckStation Save States (DuckStation)"),
            ):
                sub_p = dk_root / sub_name
                if (
                    _is_safe_real_dir(sub_p, dk_root)
                    and not self._is_inside_excluded(sub_p)
                    and self._dir_has_any_content(sub_p)
                ):
                    self._add_entry(disp, sub_p, SourceType.EMULATOR, dk_lbl)

        # 9c. Xenia / Xenia Canary (Xbox 360: Documents/Local/Roaming + portable content\<XUID>\<TitleID>)
        xenia_roots: List[Tuple[Path, Path, str]] = (
            [(d / "Xenia" / "content", d, "Documents/Xenia") for d in self.roots.document_roots()]
            + [
                (self.roots.local_appdata / "Xenia" / "content", self.roots.local_appdata, "AppData/Local/Xenia"),
                (self.roots.roaming_appdata / "Xenia" / "content", self.roots.roaming_appdata, "Roaming/Xenia"),
            ]
        )
        for cand in portable_cands:
            has_xenia_marker = (
                _safe_is_file(cand / "xenia.exe")
                or _safe_is_file(cand / "xenia_canary.exe")
                or _safe_is_file(cand / "xenia-canary.exe")
                or _safe_is_file(cand / "xenia.config.toml")
                or _safe_is_file(cand / "xenia-canary.config.toml")
                or "xenia" in cand.name.lower()
            )
            if has_xenia_marker and _is_safe_real_dir(cand / "content", cand):
                xenia_roots.append((cand / "content", cand, f"Portatile/{cand.name}"))
        seen_xenia: Set[str] = set()
        for x_content, x_anchor, x_lbl in xenia_roots:
            if not _is_safe_real_dir(x_content, x_anchor) or self._is_inside_excluded(x_content):
                continue
            xk = normalize_path_key(x_content)
            if xk in seen_xenia:
                continue
            seen_xenia.add(xk)
            try:
                for xuid_de in sorted(os.scandir(x_content), key=lambda x: x.name.lower()):
                    if not _entry_is_dir(xuid_de) or is_reparse_or_link(xuid_de) or xuid_de.name.startswith("."):
                        continue
                    for tid_de in sorted(os.scandir(xuid_de.path), key=lambda x: x.name.lower()):
                        if (
                            not _entry_is_dir(tid_de)
                            or is_reparse_or_link(tid_de)
                            or self._is_inside_excluded(tid_de.path)
                            or tid_de.name.startswith(".")
                            or is_ignored_temp_or_safety_dir(tid_de.name)
                        ):
                            continue
                        tpath = Path(tid_de.path)
                        if not self._dir_has_any_content(tpath):
                            continue
                        pretty, appid = _resolve_console_title_name(
                            (tid_de.name,),
                            f"Xbox 360 Title {tid_de.name.upper()}",
                        )
                        self._add_entry(
                            f"{pretty} (Xenia/{xuid_de.name[:8]})",
                            tpath,
                            SourceType.EMULATOR,
                            x_lbl,
                            appid=appid,
                        )
            except OSError:
                pass

        # 9d. Vita3K (PS Vita: Roaming/Local + config.yml pref-path + portable ux0\user\00\savedata)
        vita_roots: List[Tuple[Path, Optional[Path], str]] = [
            (
                self.roots.roaming_appdata / "Vita3K" / "Vita3K" / "ux0" / "user" / "00" / "savedata",
                self.roots.roaming_appdata,
                "Roaming/Vita3K",
            ),
            (
                self.roots.local_appdata / "Vita3K" / "Vita3K" / "ux0" / "user" / "00" / "savedata",
                self.roots.local_appdata,
                "AppData/Local/Vita3K",
            ),
        ]
        vita_cfg = self.roots.roaming_appdata / "Vita3K" / "Vita3K" / "config.yml"
        if _safe_is_file(vita_cfg) and not is_reparse_or_link(vita_cfg):
            try:
                for ln in vita_cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
                    m_pref = re.match(r"^\s*pref-path\s*:\s*(.+)$", ln, flags=re.IGNORECASE)
                    if m_pref:
                        pref_p = Path(m_pref.group(1).strip().strip('"').strip("'"))
                        if _is_safe_real_dir(pref_p):
                            vita_roots.append((pref_p / "ux0" / "user" / "00" / "savedata", pref_p, "Vita3K"))
                        break
            except OSError:
                pass
        for cand in portable_cands:
            for rel_vita in (Path("ux0") / "user" / "00" / "savedata", Path("data") / "ux0" / "user" / "00" / "savedata"):
                v_sd = cand / rel_vita
                if _is_safe_real_dir(v_sd, cand):
                    vita_roots.append((v_sd, cand, f"Portatile/{cand.name}"))
        seen_vita: Set[str] = set()
        for v_sd, v_anchor, v_lbl in vita_roots:
            if not _is_safe_real_dir(v_sd, v_anchor) or self._is_inside_excluded(v_sd):
                continue
            vk = normalize_path_key(v_sd)
            if vk in seen_vita:
                continue
            seen_vita.add(vk)
            try:
                for tid_de in sorted(os.scandir(v_sd), key=lambda x: x.name.lower()):
                    if (
                        not _entry_is_dir(tid_de)
                        or is_reparse_or_link(tid_de)
                        or self._is_inside_excluded(tid_de.path)
                        or tid_de.name.startswith(".")
                        or is_ignored_temp_or_safety_dir(tid_de.name)
                    ):
                        continue
                    tpath = Path(tid_de.path)
                    if not self._dir_has_any_content(tpath):
                        continue
                    pretty, appid = _resolve_console_title_name((tid_de.name,), f"PS Vita {tid_de.name.upper()}")
                    self._add_entry(
                        f"{pretty} (Vita3K)",
                        tpath,
                        SourceType.EMULATOR,
                        v_lbl,
                        appid=appid,
                    )
            except OSError:
                pass

        # 9e. DeSmuME (Nintendo DS: Battery & States in Roaming/Documents + portable)
        desmume_roots: List[Tuple[Path, Path, str]] = (
            [(d / "DeSmuME", d, "Documents/DeSmuME") for d in self.roots.document_roots()]
            + [(self.roots.roaming_appdata / "DeSmuME", self.roots.roaming_appdata, "Roaming/DeSmuME")]
        )
        for cand in portable_cands:
            has_des_marker = "desmume" in cand.name.lower() or any(
                _safe_is_file(cand / exe_n)
                for exe_n in ("DeSmuME.exe", "DeSmuME_0.9.13_x64.exe", "DeSmuME_VS2019_x64_release.exe")
            )
            if not has_des_marker:
                try:
                    with os.scandir(cand) as it_d:
                        has_des_marker = any(
                            _entry_is_file(f) and f.name.lower().startswith("desmume") and f.name.lower().endswith(".exe")
                            for f in it_d
                        )
                except OSError:
                    pass
            if has_des_marker and (
                _is_safe_real_dir(cand / "Battery", cand) or _is_safe_real_dir(cand / "States", cand)
            ):
                desmume_roots.append((cand, cand, f"Portatile/{cand.name}"))
        seen_desmume: Set[str] = set()
        for dm_root, dm_anchor, dm_lbl in desmume_roots:
            if not _is_safe_real_dir(dm_root, dm_anchor) or self._is_inside_excluded(dm_root):
                continue
            dmk = normalize_path_key(dm_root)
            if dmk in seen_desmume:
                continue
            seen_desmume.add(dmk)
            for sub_name, disp in (
                ("Battery", "DeSmuME Saves (DeSmuME/Battery)"),
                ("States", "DeSmuME Save States (DeSmuME/States)"),
            ):
                sub_p = dm_root / sub_name
                if (
                    _is_safe_real_dir(sub_p, dm_root)
                    and not self._is_inside_excluded(sub_p)
                    and self._dir_has_any_content(sub_p)
                ):
                    self._add_entry(disp, sub_p, SourceType.EMULATOR, dm_lbl)

        # 9f. melonDS (Nintendo DS: Roaming/Local/Documents + portable saves/states & melonDS.ini/toml)
        melonds_roots: List[Tuple[Path, Path, str]] = (
            [(d / "melonDS", d, "Documents/melonDS") for d in self.roots.document_roots()]
            + [
                (self.roots.roaming_appdata / "melonDS", self.roots.roaming_appdata, "Roaming/melonDS"),
                (self.roots.local_appdata / "melonDS", self.roots.local_appdata, "AppData/Local/melonDS"),
            ]
        )
        for cand in portable_cands:
            if (
                _safe_is_file(cand / "melonDS.exe")
                or _safe_is_file(cand / "melonDS.ini")
                or _safe_is_file(cand / "melonDS.toml")
                or "melonds" in cand.name.lower()
            ):
                melonds_roots.append((cand, cand, f"Portatile/{cand.name}"))
        seen_melonds: Set[str] = set()
        for md_root, md_anchor, md_lbl in melonds_roots:
            if not _is_safe_real_dir(md_root, md_anchor) or self._is_inside_excluded(md_root):
                continue
            mdk = normalize_path_key(md_root)
            if mdk in seen_melonds:
                continue
            seen_melonds.add(mdk)
            for sub_name, disp in (
                ("saves", "melonDS Saves (melonDS)"),
                ("states", "melonDS Save States (melonDS)"),
            ):
                sub_p = md_root / sub_name
                if (
                    _is_safe_real_dir(sub_p, md_root)
                    and not self._is_inside_excluded(sub_p)
                    and self._dir_has_any_content(sub_p)
                ):
                    self._add_entry(disp, sub_p, SourceType.EMULATOR, md_lbl)
            for cfg_name in ("melonDS.ini", "melonDS.toml"):
                cfg_p = md_root / cfg_name
                if _safe_is_file(cfg_p) and not is_reparse_or_link(cfg_p):
                    try:
                        for ln in cfg_p.read_text(encoding="utf-8", errors="ignore").splitlines():
                            if "=" not in ln:
                                continue
                            k_cfg, v_cfg = ln.split("=", 1)
                            kl = k_cfg.strip().lower()
                            if kl in ("savefilepath", "savestatepath"):
                                raw_v = v_cfg.strip().strip('"').strip("'")
                                if not raw_v:
                                    continue
                                target_p = Path(raw_v) if Path(raw_v).is_absolute() else (md_root / raw_v)
                                if (
                                    _is_safe_real_dir(target_p)
                                    and not self._is_inside_excluded(target_p)
                                    and not is_forbidden_library_or_dest_root(target_p, allow_temp=True)[0]
                                    and self._dir_has_any_content(target_p)
                                ):
                                    lbl_d = "melonDS Saves (melonDS)" if kl == "savefilepath" else "melonDS Save States (melonDS)"
                                    self._add_entry(lbl_d, target_p, SourceType.EMULATOR, md_lbl)
                    except OSError:
                        pass

        # 9g. mGBA (GBA: Roaming/Documents + portable saves/states & config.ini)
        mgba_roots: List[Tuple[Path, Path, str]] = (
            [(d / "mGBA", d, "Documents/mGBA") for d in self.roots.document_roots()]
            + [(self.roots.roaming_appdata / "mGBA", self.roots.roaming_appdata, "Roaming/mGBA")]
        )
        for cand in portable_cands:
            if (
                _safe_is_file(cand / "mGBA.exe")
                or _safe_is_file(cand / "mgba-sdl.exe")
                or "mgba" in cand.name.lower()
            ):
                mgba_roots.append((cand, cand, f"Portatile/{cand.name}"))
        seen_mgba: Set[str] = set()
        for mg_root, mg_anchor, mg_lbl in mgba_roots:
            if not _is_safe_real_dir(mg_root, mg_anchor) or self._is_inside_excluded(mg_root):
                continue
            mgk = normalize_path_key(mg_root)
            if mgk in seen_mgba:
                continue
            seen_mgba.add(mgk)
            for sub_name, disp in (("saves", "mGBA Saves (mGBA)"), ("states", "mGBA Save States (mGBA)")):
                sub_p = mg_root / sub_name
                if (
                    _is_safe_real_dir(sub_p, mg_root)
                    and not self._is_inside_excluded(sub_p)
                    and self._dir_has_any_content(sub_p)
                ):
                    self._add_entry(disp, sub_p, SourceType.EMULATOR, mg_lbl)
            mg_cfg = mg_root / "config.ini"
            if _safe_is_file(mg_cfg) and not is_reparse_or_link(mg_cfg):
                try:
                    for ln in mg_cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
                        if "=" not in ln:
                            continue
                        k_cfg, v_cfg = ln.split("=", 1)
                        kl = k_cfg.strip().lower()
                        if kl in ("savegamepath", "savestatepath"):
                            raw_v = v_cfg.strip().strip('"').strip("'")
                            if not raw_v:
                                continue
                            target_p = Path(raw_v) if Path(raw_v).is_absolute() else (mg_root / raw_v)
                            if (
                                _is_safe_real_dir(target_p)
                                and not self._is_inside_excluded(target_p)
                                and not is_forbidden_library_or_dest_root(target_p, allow_temp=True)[0]
                                and self._dir_has_any_content(target_p)
                            ):
                                lbl_m = "mGBA Saves (mGBA)" if kl == "savegamepath" else "mGBA Save States (mGBA)"
                                self._add_entry(lbl_m, target_p, SourceType.EMULATOR, mg_lbl)
                except OSError:
                    pass

        # 9h. Flycast (Dreamcast: Roaming/Local/Documents + portable data\)
        flycast_roots: List[Tuple[Path, Path, str]] = (
            [(d / "Flycast" / "data", d, "Documents/Flycast") for d in self.roots.document_roots()]
            + [
                (self.roots.roaming_appdata / "Flycast" / "data", self.roots.roaming_appdata, "Roaming/Flycast"),
                (self.roots.local_appdata / "Flycast" / "data", self.roots.local_appdata, "AppData/Local/Flycast"),
            ]
        )
        for cand in portable_cands:
            if (
                (_safe_is_file(cand / "flycast.exe") or "flycast" in cand.name.lower())
                and _is_safe_real_dir(cand / "data", cand)
            ):
                flycast_roots.append((cand / "data", cand, f"Portatile/{cand.name}"))
        seen_flycast: Set[str] = set()
        for fc_data, fc_anchor, fc_lbl in flycast_roots:
            if not _is_safe_real_dir(fc_data, fc_anchor) or self._is_inside_excluded(fc_data):
                continue
            fck = normalize_path_key(fc_data)
            if fck in seen_flycast:
                continue
            seen_flycast.add(fck)
            if self._dir_has_any_content(fc_data):
                self._add_entry("Flycast VMU Saves (Flycast)", fc_data, SourceType.EMULATOR, fc_lbl)

        # 9i. ScummVM (Roaming/Documents + scummvm.ini savepath + portable)
        scumm_roots: List[Tuple[Path, Optional[Path], str]] = (
            [(d / "ScummVM" / "Saved games", d, "Documents/ScummVM") for d in self.roots.document_roots()]
            + [(self.roots.roaming_appdata / "ScummVM" / "Saved games", self.roots.roaming_appdata, "Roaming/ScummVM")]
        )
        scumm_ini = self.roots.roaming_appdata / "ScummVM" / "scummvm.ini"
        if _safe_is_file(scumm_ini) and not is_reparse_or_link(scumm_ini):
            try:
                for ln in scumm_ini.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if "=" not in ln:
                        continue
                    k_s, v_s = ln.split("=", 1)
                    if k_s.strip().lower() == "savepath" and v_s.strip():
                        sp = Path(v_s.strip().strip('"').strip("'"))
                        if _is_safe_real_dir(sp) and not is_forbidden_library_or_dest_root(sp, allow_temp=True)[0]:
                            scumm_roots.append((sp, None, "ScummVM"))
            except OSError:
                pass
        for cand in portable_cands:
            if _safe_is_file(cand / "scummvm.exe") or "scummvm" in cand.name.lower():
                for sub_s in ("Saved games", "saves"):
                    sp = cand / sub_s
                    if _is_safe_real_dir(sp, cand):
                        scumm_roots.append((sp, cand, f"Portatile/{cand.name}"))
        seen_scumm: Set[str] = set()
        for sc_dir, sc_anchor, sc_lbl in scumm_roots:
            if not _is_safe_real_dir(sc_dir, sc_anchor) or self._is_inside_excluded(sc_dir):
                continue
            sck = normalize_path_key(sc_dir)
            if sck in seen_scumm:
                continue
            seen_scumm.add(sck)
            if self._dir_has_any_content(sc_dir):
                self._add_entry("ScummVM Saves (ScummVM)", sc_dir, SourceType.EMULATOR, sc_lbl)

        # Godot & Ren'Py dedicated per-game user save roots
        self._scan_engine_per_game_root(
            self.roots.roaming_appdata / "Godot" / "app_userdata",
            engine_tag="Godot",
            root_label="Roaming/Godot",
            anchor=self.roots.roaming_appdata,
        )
        self._scan_engine_per_game_root(
            self.roots.roaming_appdata / "RenPy",
            engine_tag="Ren'Py",
            root_label="Roaming/RenPy",
            skip_names={"launcher", "persistent", "sync", "backups", "temp", "tmp"},
            anchor=self.roots.roaming_appdata,
        )

        # 10. Structural auto-detection of unknown/future console emulator forks (Switch, 3DS, Wii U, PS3)
        self._discover_structural_emulator_forks()

    def _discover_structural_emulator_forks(self) -> None:
        """Detect future/unlisted console emulator forks structurally via unmistakable NAND/SDMC/HDD save layouts."""
        for base_dir, base_lbl in (
            (self.roots.roaming_appdata, "Roaming"),
            (self.roots.local_appdata, "AppData/Local"),
        ):
            if not _safe_is_dir(base_dir) or is_reparse_or_link(base_dir) or self._is_inside_excluded(base_dir):
                continue
            try:
                subdirs = sorted(os.scandir(base_dir), key=lambda x: x.name.lower())
            except OSError:
                continue
            for item in subdirs:
                if not _entry_is_dir(item) or is_reparse_or_link(item) or self._is_inside_excluded(item.path):
                    continue
                low = item.name.lower()
                if (
                    low in IGNORED_VENDOR_NAMES
                    or low in DEDICATED_SCANNER_ROOTS
                    or low in _IGNORED_BEDROCK_CONTAINERS
                    or low.startswith(".")
                    or is_ignored_temp_or_safety_dir(item.name)
                ):
                    continue
                item_path = Path(item.path)
                if normalize_path_key(item_path) in self._dynamic_dedicated_roots:
                    continue
                if self._overlaps_seen_path(item_path):
                    continue

                emu_name = humanize_folder_name(item.name)
                root_lbl = f"{base_lbl}/{item.name}"

                yuzu_save = item_path / "nand" / "user" / "save"
                if _is_safe_real_dir(yuzu_save, item_path) and not self._is_inside_excluded(yuzu_save):
                    self._dynamic_dedicated_roots.add(normalize_path_key(item_path))
                    self._scan_yuzu_like_save_root(yuzu_save, f"Switch: {emu_name}", root_lbl, anchor=item_path)
                    continue

                ryu_save = item_path / "bis" / "user" / "save"
                if _is_safe_real_dir(ryu_save, item_path) and not self._is_inside_excluded(ryu_save):
                    self._dynamic_dedicated_roots.add(normalize_path_key(item_path))
                    try:
                        for slot_dir in sorted(os.scandir(ryu_save), key=lambda x: x.name.lower()):
                            if (
                                not _entry_is_dir(slot_dir)
                                or is_reparse_or_link(slot_dir)
                                or self._is_inside_excluded(slot_dir.path)
                                or slot_dir.name.startswith(".")
                                or is_ignored_temp_or_safety_dir(slot_dir.name)
                            ):
                                continue
                            slot_path = Path(slot_dir.path)
                            if not self._dir_has_any_content(slot_path):
                                continue
                            pretty, appid = _resolve_console_title_name(
                                (slot_dir.name,), f"Switch Save {slot_dir.name}"
                            )
                            self._add_entry(
                                f"{pretty} (Switch: {emu_name})",
                                slot_path,
                                SourceType.EMULATOR,
                                root_lbl,
                                appid=appid,
                            )
                    except OSError:
                        pass
                    continue

                root_3ds = item_path / "sdmc" / "Nintendo 3DS"
                if _is_safe_real_dir(root_3ds, item_path) and not self._is_inside_excluded(root_3ds):
                    self._dynamic_dedicated_roots.add(normalize_path_key(item_path))
                    found_3ds = False
                    try:
                        for id0_de in sorted(os.scandir(root_3ds), key=lambda x: x.name.lower()):
                            if not _entry_is_dir(id0_de) or is_reparse_or_link(id0_de) or id0_de.name.startswith("."):
                                continue
                            for id1_de in sorted(os.scandir(id0_de.path), key=lambda x: x.name.lower()):
                                if not _entry_is_dir(id1_de) or is_reparse_or_link(id1_de) or id1_de.name.startswith("."):
                                    continue
                                title_root = Path(id1_de.path) / "title"
                                if not _is_safe_real_dir(title_root, Path(id1_de.path)):
                                    continue
                                for high_de in sorted(os.scandir(title_root), key=lambda x: x.name.lower()):
                                    if not _entry_is_dir(high_de) or is_reparse_or_link(high_de) or high_de.name.startswith("."):
                                        continue
                                    for low_de in sorted(os.scandir(high_de.path), key=lambda x: x.name.lower()):
                                        if (
                                            not _entry_is_dir(low_de)
                                            or is_reparse_or_link(low_de)
                                            or self._is_inside_excluded(low_de.path)
                                            or low_de.name.startswith(".")
                                            or is_ignored_temp_or_safety_dir(low_de.name)
                                        ):
                                            continue
                                        low_path = Path(low_de.path)
                                        if not self._dir_has_any_content(low_path):
                                            continue
                                        tid_full = (high_de.name + low_de.name).lower()
                                        tid_low = low_de.name.lower()
                                        pretty, appid = _resolve_console_title_name(
                                            (tid_full, tid_low), f"3DS Title {low_de.name.upper()}"
                                        )
                                        self._add_entry(
                                            f"{pretty} (3DS: {emu_name}/sdmc)",
                                            low_path,
                                            SourceType.EMULATOR,
                                            root_lbl,
                                            appid=appid,
                                        )
                                        found_3ds = True
                    except OSError:
                        pass
                    if not found_3ds and self._dir_has_any_content(root_3ds):
                        self._add_entry(
                            f"Nintendo 3DS (3DS: {emu_name}/sdmc)",
                            root_3ds,
                            SourceType.EMULATOR,
                            root_lbl,
                        )
                    continue

                cemu_save = item_path / "mlc01" / "usr" / "save"
                if _is_safe_real_dir(cemu_save, item_path) and not self._is_inside_excluded(cemu_save):
                    self._dynamic_dedicated_roots.add(normalize_path_key(item_path))
                    try:
                        for high_de in sorted(os.scandir(cemu_save), key=lambda x: x.name.lower()):
                            if not _entry_is_dir(high_de) or is_reparse_or_link(high_de) or high_de.name.startswith("."):
                                continue
                            for low_de in sorted(os.scandir(high_de.path), key=lambda x: x.name.lower()):
                                if (
                                    not _entry_is_dir(low_de)
                                    or is_reparse_or_link(low_de)
                                    or self._is_inside_excluded(low_de.path)
                                    or low_de.name.startswith(".")
                                    or is_ignored_temp_or_safety_dir(low_de.name)
                                ):
                                    continue
                                low_path = Path(low_de.path)
                                tid_full = (high_de.name + low_de.name).lower()
                                tid_low = low_de.name.lower()
                                pretty, appid = _resolve_console_title_name(
                                    (tid_full, tid_low), f"Wii U Title {low_de.name.upper()}"
                                )
                                user_dir = low_path / "user"
                                found_user = False
                                if _is_safe_real_dir(user_dir, low_path) and not self._is_inside_excluded(user_dir):
                                    for uid_de in sorted(os.scandir(user_dir), key=lambda x: x.name.lower()):
                                        if (
                                            not _entry_is_dir(uid_de)
                                            or is_reparse_or_link(uid_de)
                                            or self._is_inside_excluded(uid_de.path)
                                            or uid_de.name.startswith(".")
                                            or is_ignored_temp_or_safety_dir(uid_de.name)
                                        ):
                                            continue
                                        upath = Path(uid_de.path)
                                        if self._dir_has_any_content(upath):
                                            self._add_entry(
                                                f"{pretty} (Wii U: {emu_name}/{uid_de.name})",
                                                upath,
                                                SourceType.EMULATOR,
                                                root_lbl,
                                                appid=appid,
                                            )
                                            found_user = True
                                if not found_user and self._dir_has_any_content(low_path):
                                    self._add_entry(
                                        f"{pretty} (Wii U: {emu_name})",
                                        low_path,
                                        SourceType.EMULATOR,
                                        root_lbl,
                                        appid=appid,
                                    )
                    except OSError:
                        pass
                    continue

                rpcs3_home = item_path / "dev_hdd0" / "home"
                if _is_safe_real_dir(rpcs3_home, item_path) and not self._is_inside_excluded(rpcs3_home):
                    self._dynamic_dedicated_roots.add(normalize_path_key(item_path))
                    try:
                        for uid_de in sorted(os.scandir(rpcs3_home), key=lambda x: x.name.lower()):
                            if not _entry_is_dir(uid_de) or is_reparse_or_link(uid_de) or uid_de.name.startswith("."):
                                continue
                            savedata_dir = Path(uid_de.path) / "savedata"
                            if not _is_safe_real_dir(savedata_dir, Path(uid_de.path)) or self._is_inside_excluded(savedata_dir):
                                continue
                            for tid_de in sorted(os.scandir(savedata_dir), key=lambda x: x.name.lower()):
                                if (
                                    not _entry_is_dir(tid_de)
                                    or is_reparse_or_link(tid_de)
                                    or self._is_inside_excluded(tid_de.path)
                                    or tid_de.name.startswith(".")
                                    or is_ignored_temp_or_safety_dir(tid_de.name)
                                ):
                                    continue
                                tpath = Path(tid_de.path)
                                if not self._dir_has_any_content(tpath):
                                    continue
                                pretty, appid = _resolve_console_title_name(
                                    (tid_de.name,), f"PS3 Save {tid_de.name}"
                                )
                                self._add_entry(
                                    f"{pretty} (PS3: {emu_name}/{uid_de.name})",
                                    tpath,
                                    SourceType.EMULATOR,
                                    root_lbl,
                                    appid=appid,
                                )
                    except OSError:
                        pass

    def _scan_engine_per_game_root(
        self,
        root: Path,
        *,
        engine_tag: str,
        root_label: str,
        skip_names: Optional[Set[str]] = None,
        anchor: Optional[Path] = None,
    ) -> None:
        """Scan an engine-managed save root (Godot / Ren'Py) into individual game entries."""
        if not _is_safe_real_dir(root, anchor) or self._is_inside_excluded(root):
            return
        excluded = (skip_names or set()) | NON_GAME_STUDIO_SUBFOLDERS
        try:
            subdirs = sorted(os.scandir(root), key=lambda x: x.name.lower())
        except OSError:
            return
        for item in subdirs:
            if not _entry_is_dir(item) or is_reparse_or_link(item) or self._is_inside_excluded(item.path):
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
            if _entry_is_dir(item):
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
            elif _entry_is_file(item):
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
                children = [c for c in it if _entry_is_dir(c) and not is_reparse_or_link(c)]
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
    def _discover_in_game_library(
        self, library_root: Path, probed_install_keys: Optional[Set[str]] = None
    ) -> None:
        if self._is_inside_excluded(library_root) or is_reparse_or_link(library_root):
            return
        try:
            with os.scandir(library_root) as it:
                game_dirs = [
                    Path(e.path)
                    for e in it
                    if _entry_is_dir(e)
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
            gkey = normalize_path_key(game_dir)
            if probed_install_keys is not None:
                if gkey in probed_install_keys:
                    continue
                probed_install_keys.add(gkey)
            try:
                self._inspect_single_game_install_dir(game_dir)
            except OSError:
                continue

    def _inspect_single_game_install_dir(
        self, game_dir: Path, *, display_name_override: Optional[str] = None
    ) -> None:
        if self._is_inside_excluded(game_dir) or is_reparse_or_link(game_dir):
            return
        if display_name_override:
            pretty_game_name, catalog_appid = resolve_canonical_game_info(display_name_override)
            if not catalog_appid:
                _, dir_appid = resolve_canonical_game_info(game_dir.name)
                catalog_appid = dir_appid
        else:
            pretty_game_name, catalog_appid = resolve_canonical_game_info(game_dir.name)
        appid_hint = self._read_steam_appid_txt(game_dir) or catalog_appid

        # Check root and common binary subdirectories (depth <= 2) for emulator configs
        dirs_to_probe: List[Path] = [game_dir]
        try:
            with os.scandir(game_dir) as it1:
                for d1 in it1:
                    if not _entry_is_dir(d1) or is_reparse_or_link(d1) or self._is_inside_excluded(d1.path):
                        continue
                    d1_path = Path(d1.path)
                    if d1.name.lower() in ("bin", "binaries", "win64", "x64", "x86", "engine", "game"):
                        dirs_to_probe.append(d1_path)
                        try:
                            with os.scandir(d1_path) as it2:
                                for d2 in it2:
                                    if (
                                        _entry_is_dir(d2)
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
        if _safe_is_dir(steam_settings) and not is_reparse_or_link(steam_settings):
            local_save_txt = steam_settings / "local_save.txt"
            if _safe_is_file(local_save_txt) and not is_reparse_or_link(local_save_txt):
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
            if _safe_is_file(configs_user_ini) and not is_reparse_or_link(configs_user_ini):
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
            if _safe_is_file(ini_file) and not is_reparse_or_link(ini_file):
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
            if not _safe_is_dir(candidate) or is_reparse_or_link(candidate):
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
            if _safe_is_file(p) and not is_reparse_or_link(p):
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
        """Reject drive roots, game_dir ancestors, Windows/OneDrive/profile roots, and shared multi-game containers."""
        if is_reparse_or_link(target):
            return None
        try:
            res = target.resolve()
            gd_res = game_dir.resolve()
            pd_res = probe_dir.resolve()
        except OSError:
            return None

        if not _safe_is_dir(res) or is_reparse_or_link(res) or res.parent == res:
            return None
        if res == gd_res or res in gd_res.parents or res == pd_res or res in pd_res.parents:
            return None
        if self._overlaps_excluded(res):
            return None

        res_norm = normalize_path_key(res)

        # Subtree-block WINDIR / SystemRoot / <SystemDrive>\Windows
        sys_drive = (os.environ.get("SystemDrive") or "").strip().rstrip("\\/").upper()
        if not sys_drive:
            win_env = (os.environ.get("WINDIR") or os.environ.get("SystemRoot") or "").strip()
            if win_env:
                sys_drive = Path(win_env).drive.upper()
        if not sys_drive:
            sys_drive = "C:"
        for wc in (
            os.environ.get("WINDIR", "").strip(),
            os.environ.get("SystemRoot", "").strip(),
            f"{sys_drive}\\Windows" if os.name == "nt" else "",
        ):
            if not wc:
                continue
            wp = Path(wc)
            try:
                w_res = wp.resolve()
            except OSError:
                w_res = wp
            w_norm = normalize_path_key(w_res)
            if (
                res == w_res
                or w_res in res.parents
                or res in w_res.parents
                or res_norm == w_norm
                or res_norm.startswith(w_norm + os.sep)
            ):
                return None

        protected_roots: List[Path] = [
            self.roots.user_profile,
            self.roots.user_profile.parent,
            self.roots.local_appdata,
            self.roots.local_appdata.parent,
            self.roots.local_appdata / "My Games",
            self.roots.locallow_appdata,
            self.roots.roaming_appdata,
            self.roots.roaming_appdata / "Steam",
            self.roots.saved_games,
            self.roots.public_documents,
            self.roots.public_documents.parent,
            self.roots.public_documents / "Steam",
            self.roots.program_files_x86,
            self.roots.program_files,
        ]
        if self.roots.program_data is not None:
            protected_roots.append(self.roots.program_data)
        for docs_root in self.roots.document_roots():
            protected_roots.extend(
                [
                    docs_root,
                    docs_root / "My Games",
                    docs_root / "Rockstar Games",
                ]
            )
        od_root = detect_onedrive_root()
        if od_root is not None:
            protected_roots.extend(
                [
                    od_root,
                    od_root / "Documents",
                    od_root / "Documents" / "My Games",
                    od_root / "Documents" / "Rockstar Games",
                ]
            )
        for env_k in (
            "ProgramData",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "PUBLIC",
            "OneDrive",
            "OneDriveConsumer",
            "OneDriveCommercial",
        ):
            ev = os.environ.get(env_k, "").strip()
            if ev:
                protected_roots.append(Path(ev))

        for base_p in protected_roots:
            try:
                base_res = base_p.resolve()
            except OSError:
                base_res = base_p
            if (
                res == base_res
                or res in base_res.parents
                or res in base_p.parents
                or res_norm == normalize_path_key(base_res)
                or res_norm == normalize_path_key(base_p)
            ):
                return None

        # Exact-block shared multi-game Minecraft/Rockstar containers (never bypassable via appid_hint)
        shared_non_emu_roots: Set[str] = set()
        for cont in (
            self.roots.roaming_appdata / ".minecraft",
            self.roots.roaming_appdata / ".minecraft" / "saves",
            self.roots.roaming_appdata / "Minecraft Bedrock",
            self.roots.roaming_appdata / "Minecraft Bedrock" / "Users",
            self.roots.roaming_appdata / "Minecraft Bedrock Preview",
            self.roots.roaming_appdata / "Minecraft Bedrock Preview" / "Users",
            *[docs_root / "Rockstar Games" for docs_root in self.roots.document_roots()],
        ):
            shared_non_emu_roots.add(normalize_path_key(cont))
            try:
                shared_non_emu_roots.add(normalize_path_key(cont.resolve()))
            except OSError:
                pass
        for dyn_k in self._dynamic_dedicated_roots:
            shared_non_emu_roots.add(dyn_k)
            shared_non_emu_roots.add(normalize_path_key(Path(dyn_k) / "Users"))
        if res_norm in shared_non_emu_roots:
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
        for docs_root in self.roots.document_roots():
            for doc_emu in ("CPY_SAVES", "SKIDROW", "FLT", "Steam", "Goldberg SteamEmu Saves"):
                shared_emu_roots.add(normalize_path_key(docs_root / doc_emu))

        pub_steam_norm = normalize_path_key(self.roots.public_documents / "Steam")
        is_shared_emu = (
            res_norm in shared_emu_roots
            or normalize_path_key(res.parent) == pub_steam_norm
        )
        if is_shared_emu:
            if appid_hint and appid_hint.isdigit():
                sub = res / appid_hint
                if _safe_is_dir(sub) and not is_reparse_or_link(sub) and not self._overlaps_excluded(sub):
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
                    if _entry_is_file(item):
                        total_checked += 1
                        fname_lower = item.name.lower()
                        if fname_lower in ("steamuserid.cfg", "steam_autocloud.vdf", "desktop.ini"):
                            continue
                        ext = Path(fname_lower).suffix
                        if ext in (".pak", ".vpk", ".bik", ".mp4", ".dll", ".exe"):
                            continue
                        has_non_asset_file = True
                        return True
                    if _entry_is_dir(item):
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
                    if not _entry_is_dir(item) or is_reparse_or_link(item) or self._is_inside_excluded(item.path):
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
            if not _safe_is_dir(base_dir) or is_reparse_or_link(base_dir) or self._is_inside_excluded(base_dir):
                continue
            try:
                subdirs = sorted(os.scandir(base_dir), key=lambda x: x.name.lower())
            except OSError:
                continue
            for item in subdirs:
                if not _entry_is_dir(item) or is_reparse_or_link(item) or self._is_inside_excluded(item.path):
                    continue
                name_lower = item.name.lower()
                if (
                    name_lower in IGNORED_VENDOR_NAMES
                    or name_lower.startswith(".")
                    or is_ignored_temp_or_safety_dir(item.name)
                ):
                    continue
                if name_lower in DEDICATED_SCANNER_ROOTS or name_lower in _IGNORED_BEDROCK_CONTAINERS:
                    continue
                if name_lower in {k.lower() for k in ROAMING_EMU_APPID_ROOTS}:
                    continue
                item_path = Path(item.path)
                item_key = normalize_path_key(item_path)
                if item_key in self._seen_paths or item_key in self._dynamic_dedicated_roots:
                    continue
                self._scan_heuristic_directory(item_path, label)

    @staticmethod
    def _contains_minecraft_java_world(saves_dir: Path, *, strict: bool = False) -> bool:
        """Return True if saves_dir contains at least one valid Minecraft Java world subfolder (level.dat)."""
        try:
            with os.scandir(saves_dir) as it:
                for item in it:
                    if (
                        not _entry_is_dir(item)
                        or is_reparse_or_link(item)
                        or item.name.startswith(".")
                        or is_ignored_temp_or_safety_dir(item.name)
                    ):
                        continue
                    wpath = Path(item.path)
                    if not (_safe_is_file(wpath / "level.dat") and not is_reparse_or_link(wpath / "level.dat")):
                        continue
                    if not strict:
                        return True
                    if (
                        _safe_is_dir(wpath / "region")
                        or _safe_is_dir(wpath / "playerdata")
                        or _safe_is_dir(wpath / "data")
                        or _safe_is_file(wpath / "level.dat_old")
                    ):
                        return True
        except OSError:
            return False
        return False

    def _try_heuristic_minecraft_container(self, item_path: Path) -> bool:
        """Detect unlisted/future Minecraft Java launchers structurally via saves/<world>/level.dat."""
        found = False
        launcher_title = item_path.name
        inst_rels = (".minecraft/saves", "minecraft/saves", "instance/saves", "saves")
        for sub_name in ("instances", "profiles", "data/instances"):
            sub_root = item_path / sub_name
            if not _is_safe_real_dir(sub_root, item_path) or self._is_inside_excluded(sub_root):
                continue
            try:
                inst_entries = sorted(os.scandir(sub_root), key=lambda x: x.name.lower())
            except OSError:
                continue
            for inst_de in inst_entries:
                if (
                    not _entry_is_dir(inst_de)
                    or is_reparse_or_link(inst_de)
                    or self._is_inside_excluded(inst_de.path)
                    or inst_de.name.startswith(".")
                    or is_ignored_temp_or_safety_dir(inst_de.name)
                ):
                    continue
                inst_path = Path(inst_de.path)
                for rel in inst_rels:
                    saves_dir = inst_path / rel
                    if (
                        _is_safe_real_dir(saves_dir, inst_path)
                        and not self._is_inside_excluded(saves_dir)
                        and self._contains_minecraft_java_world(saves_dir, strict=False)
                    ):
                        self._discover_minecraft_worlds_in_folder(
                            saves_dir,
                            game_prefix=f"Minecraft ({launcher_title}: {inst_de.name})",
                            root_prefix="Mondo",
                            tag_prefix="Mondo: ",
                            is_bedrock=False,
                        )
                        found = True
                        break

        if not found:
            for direct_rel in (".minecraft/saves", "minecraft/saves", "saves"):
                saves_dir = item_path / direct_rel
                if (
                    _is_safe_real_dir(saves_dir, item_path)
                    and not self._is_inside_excluded(saves_dir)
                    and self._contains_minecraft_java_world(saves_dir, strict=True)
                ):
                    self._discover_minecraft_worlds_in_folder(
                        saves_dir,
                        game_prefix=f"Minecraft ({launcher_title})",
                        root_prefix="Mondo",
                        tag_prefix="Mondo: ",
                        is_bedrock=False,
                    )
                    found = True
                    break

        if found:
            self._dynamic_dedicated_roots.add(normalize_path_key(item_path))
        return found

    def _scan_heuristic_directory(self, item_path: Path, label: str) -> None:
        """Analyze one top-level folder heuristically, splitting studio/Minecraft containers when appropriate."""
        if self._try_heuristic_minecraft_container(item_path):
            return

        name_lower = item_path.name.lower()
        is_known_studio = name_lower in STUDIO_CONTAINER_FOLDERS

        # Try expanding studio/publisher children first when appropriate so newly installed
        # games under existing studios (or unknown LocalLow/Saved Games studios) are separated cleanly.
        if self._try_heuristic_studio_children(item_path, label, is_known_studio=is_known_studio):
            return

        # Never add a parent folder if a more specific child save folder inside it was already discovered
        if self._overlaps_seen_path(item_path):
            return

        is_recognized_title = is_recognized_game_variant(item_path.name)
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
            "users",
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
            if is_recognized_game_variant(studio_path.name):
                return False

        try:
            entries = list(os.scandir(studio_path))
        except OSError:
            return False

        has_direct_save_file = any(
            _entry_is_file(e)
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
                if _entry_is_dir(c)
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
            child_known = is_recognized_game_variant(child.name)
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
        Inspect folder up to depth 4 while ignoring cache/crash/log/Chromium noise and return
        (reason_if_save_dir, has_steam_autocloud).
        Combines dedicated save markers, engine fingerprints (Unreal/Unity/RPG Maker),
        Steam64 profile IDs, MS ConnectedStorage, and known-game data context.
        """
        stack: List[Tuple[Path, int]] = [(folder, 0)]
        visited_items = 0
        max_items = 450

        strong_reason: Optional[str] = None
        weak_profile_reason: Optional[str] = None
        has_autocloud = False
        has_unity_marker = False
        saw_chromium_marker = False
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

                        if _entry_is_dir(entry):
                            if is_ignored_temp_or_safety_dir(entry.name):
                                continue
                            if lname == "unity":
                                has_unity_marker = True
                                continue
                            if lname in _CHROMIUM_DIR_MARKERS:
                                saw_chromium_marker = True
                                continue
                            if lname in NON_GAME_SUBTREE_DIRS:
                                continue

                            subdir_path = Path(entry.path)
                            if lname == "mods":
                                saw_mods_dir = True
                            elif lname in ("settings", "config", "config_local"):
                                saw_settings_dir = True

                            ue_save_games = subdir_path / "SaveGames"
                            ue_win_no_editor = subdir_path / "Config" / "WindowsNoEditor"
                            ue_win = subdir_path / "Config" / "Windows"
                            if _STEAM64_SEARCH_RE.search(entry.name) and SaveDiscovery._dir_has_any_content(subdir_path, max_depth=3):
                                if not strong_reason:
                                    strong_reason = f"Cartella profilo Steam ({entry.name})"
                            elif lname == "saved" and (
                                (_safe_is_dir(ue_save_games) and not is_reparse_or_link(ue_save_games) and SaveDiscovery._dir_has_any_content(ue_save_games, max_depth=3))
                                or (_safe_is_dir(ue_win_no_editor) and not is_reparse_or_link(ue_win_no_editor))
                                or (_safe_is_dir(ue_win) and not is_reparse_or_link(ue_win))
                            ):
                                if not strong_reason:
                                    strong_reason = "Motore Unreal (Saved)"
                            elif SaveDiscovery._is_save_dir_name(lname) and SaveDiscovery._dir_has_any_content(subdir_path, max_depth=3):
                                if lname in _WEAK_PROFILE_DIR_NAMES:
                                    if not weak_profile_reason:
                                        weak_profile_reason = f"Sottocartella '{entry.name}'"
                                elif not strong_reason:
                                    strong_reason = f"Sottocartella '{entry.name}'"

                            if depth < 4:
                                stack.append((subdir_path, depth + 1))

                        elif _entry_is_file(entry):
                            if lname == "steamuserid.cfg" or lname == "desktop.ini":
                                continue
                            if lname in _CHROMIUM_FILE_MARKERS:
                                saw_chromium_marker = True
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
        if weak_profile_reason and (known_game or not saw_chromium_marker):
            return weak_profile_reason, has_autocloud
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
