"""Group multiple save folder locations belonging to the same game into unified cards."""

from __future__ import annotations

import re
from collections import OrderedDict
from typing import Dict, List, Optional, Tuple

from .models import GameGroup, SaveEntry, SourceType

# Canonical game dictionary mapping normalized alphanumeric keys -> (Official Title, Steam AppID)
KNOWN_GAME_CATALOG: Dict[str, Tuple[str, Optional[str]]] = {
    # MotoGP series
    "motogp19": ("MotoGP 19", "984780"),
    "motogp20": ("MotoGP 20", "1161490"),
    "motogp21": ("MotoGP 21", "1447000"),
    "motogp22": ("MotoGP 22", "1710580"),
    "motogp23": ("MotoGP 23", "2100160"),
    "motogp24": ("MotoGP 24", "2581700"),
    "motogp25": ("MotoGP 25", "3077390"),
    "motogp26": ("MotoGP 26", None),
    # RIDE series
    "ride3": ("RIDE 3", "759740"),
    "ride4": ("RIDE 4", "1259980"),
    "ride5": ("RIDE 5", "1650010"),
    "ride6": ("RIDE 6", "2815070"),
    # Racing & Simulators
    "forzahorizon4": ("Forza Horizon 4", "1293830"),
    "forzahorizon5": ("Forza Horizon 5", "1551360"),
    "forzahorizon6": ("Forza Horizon 6", "2483190"),
    "assettocorsa": ("Assetto Corsa", "244210"),
    "actoolscontentmanager": ("Assetto Corsa", "244210"),
    "beamng": ("BeamNG.drive", "284160"),
    "beamngdrive": ("BeamNG.drive", "284160"),
    "rimsracing": ("RiMS Racing", "1346010"),
    "ttisleofmanrideontheedge3": ("TT Isle Of Man: Ride on the Edge 3", "1924170"),
    "trackdayr": ("TrackDayR", "1511630"),
    "f12020": ("F1 2020", "1080110"),
    "f12021": ("F1 2021", "1134570"),
    "f122": ("F1 22", "1692250"),
    "f123": ("F1 23", "2108330"),
    "f124": ("F1 24", "2488620"),
    "f1manager22": ("F1 Manager 2022", "1708520"),
    "f1manager23": ("F1 Manager 2023", "2287220"),
    "f1manager24": ("F1 Manager 2024", "2591280"),
    "f1manager2024": ("F1 Manager 2024", "2591280"),
    "motorsportmanager": ("Motorsport Manager", "415200"),
    "automation": ("Automation - The Car Company Tycoon Game", "293760"),
    # Simulation & Management
    "farmingsimulator2019": ("Farming Simulator 19", "787860"),
    "farmingsimulator19": ("Farming Simulator 19", "787860"),
    "farmingsimulator2022": ("Farming Simulator 22", "1248130"),
    "farmingsimulator22": ("Farming Simulator 22", "1248130"),
    "gss2": ("Gas Station Simulator", "1149620"),
    "gasstationsimulator": ("Gas Station Simulator", "1149620"),
    "cardealersimulator": ("Car Dealer Simulator", "2404880"),
    "carmechanicsimulator2018": ("Car Mechanic Simulator 2018", "645630"),
    "carmechanicsimulator2018backup": ("Car Mechanic Simulator 2018", "645630"),
    "carmechanicsimulator2021": ("Car Mechanic Simulator 2021", "1190000"),
    "carmechanicsimulator2021demo": ("Car Mechanic Simulator 2021", "1190000"),
    "citiesskylines": ("Cities: Skylines", "255710"),
    "citiesskylinesii": ("Cities: Skylines II", "949230"),
    "citiesskylines2": ("Cities: Skylines II", "949230"),
    "jurassicworldevolution2": ("Jurassic World Evolution 2", "1244460"),
    "pcbuildingsimulator": ("PC Building Simulator", "621060"),
    "pcbs2": ("PC Building Simulator 2", None),
    "pbs2": ("PC Building Simulator 2", None),
    "pcbuildingsimulator2": ("PC Building Simulator 2", None),
    "animalshelter": ("Animal Shelter", "1239320"),
    "animalshelter2": ("Animal Shelter 2", "2658510"),
    "dealerslife2": ("Dealer's Life 2", "1343670"),
    "plagueincevolved": ("Plague Inc: Evolved", "246620"),
    "polybridge2": ("Poly Bridge 2", "1062160"),
    "kerbalspaceprogram": ("Kerbal Space Program", "220200"),
    "worldbox": ("WorldBox - God Simulator", "1206560"),
    "worldboxgodsimulator": ("WorldBox - God Simulator", "1206560"),
    "presidentsim": ("I Am Your President", "844980"),
    "presidentsimulator": ("I Am Your President", "844980"),
    "iamyourpresident": ("I Am Your President", "844980"),
    "uploadlabs": ("Upload Labs", "3606890"),
    "honeycomb": ("Honeycomb: The World Beyond", "1510440"),
    "honeycombtheworldbeyond": ("Honeycomb: The World Beyond", "1510440"),
    # Action, Sandbox & Adventure
    "cyberpunk2077": ("Cyberpunk 2077", "1091500"),
    "watchdogslegion": ("Watch Dogs: Legion", "2239550"),
    "3353": ("Watch Dogs: Legion", "2239550"),
    "teardown": ("Teardown", "1167630"),
    "thelongdrive": ("The Long Drive", "1017180"),
    "trailmakers": ("Trailmakers", "585420"),
    "raft": ("Raft", "648800"),
    "goat2": ("Goat Simulator 3", "850190"),
    "goatsimulator3": ("Goat Simulator 3", "850190"),
    "childrenofsilentown": ("Children of Silentown", "1108000"),
    "gettingoverit": ("Getting Over It with Bennett Foddy", "240720"),
    "gettingoveritwithbennettfoddy": ("Getting Over It with Bennett Foddy", "240720"),
    "fortnitegame": ("Fortnite", None),
    "fortnite": ("Fortnite", None),
    "thegameoflife2": ("The Game of Life 2", "1455630"),
    "monopolyplus": ("Monopoly Plus", "562810"),
    "gtav": ("Grand Theft Auto V", "271590"),
    "gta5": ("Grand Theft Auto V", "271590"),
    "grandtheftautov": ("Grand Theft Auto V", "271590"),
    "reddeadredemption2": ("Red Dead Redemption 2", "1174180"),
    "rdr2": ("Red Dead Redemption 2", "1174180"),
    "gtaiv": ("Grand Theft Auto IV", "12210"),
    "gta4": ("Grand Theft Auto IV", "12210"),
    "grandtheftautoiv": ("Grand Theft Auto IV", "12210"),
    "maxpayne3": ("Max Payne 3", "204100"),
    "lanoire": ("L.A. Noire", "110800"),
    "reddeadredemption": ("Red Dead Redemption", "2668510"),
    "bully": ("Bully: Scholarship Edition", "12200"),
    "bullyscholarshipedition": ("Bully: Scholarship Edition", "12200"),
    "minecraftdungeons": ("Minecraft Dungeons", "1672970"),
    "minecraftlegends": ("Minecraft Legends", "1928870"),
    # EA / BioWare & Battle.net titles
    "thesims4": ("The Sims 4", "1222670"),
    "needforspeedheat": ("Need for Speed Heat", "1222680"),
    "needforspeedunbound": ("Need for Speed Unbound", "1846380"),
    "masseffectlegendaryedition": ("Mass Effect Legendary Edition", "1328670"),
    "deadspace2023": ("Dead Space", "1693980"),
    "diabloii": ("Diablo II", None),
    "diabloiiresurrected": ("Diablo II: Resurrected", None),
    "diabloiii": ("Diablo III", None),
    "diabloiv": ("Diablo IV", "2344520"),
    "starcraftii": ("StarCraft II", None),
    "warcraftiii": ("Warcraft III", None),
    "overwatch": ("Overwatch 2", "2357570"),
    # Console Emulators (Switch / 3DS / Xbox 360 / PS Vita)
    "mariokart8deluxe": ("Mario Kart 8 Deluxe (Switch / Yuzu)", None),
    "0100152000022000": ("Mario Kart 8 Deluxe (Switch / Yuzu)", None),
    "littlefriendspuppyisland": ("Little Friends: Puppy Island (Switch / Yuzu)", "2172900"),
    "010023801a52a000": ("Little Friends: Puppy Island (Switch / Yuzu)", "2172900"),
    "supermario3dland": ("Super Mario 3D Land (3DS / Citra)", None),
    "00031600": ("Super Mario 3D Land (3DS / Citra)", None),
    "0004000000031600": ("Super Mario 3D Land (3DS / Citra)", None),
    "4d5307e6": ("Halo 3 (Xbox 360 / Xenia)", None),
    "4d53085b": ("Halo: Reach (Xbox 360 / Xenia)", None),
    "5454082b": ("Red Dead Redemption (Xbox 360 / Xenia)", None),
    "pcse00120": ("Persona 4 Golden (PS Vita / Vita3K)", "1113000"),
    "pcsb00245": ("Persona 4 Golden (PS Vita / Vita3K)", "1113000"),
    "pcse00023": ("Gravity Rush (PS Vita / Vita3K)", None),
}

# Reverse lookup by Steam AppID -> Official Display Title
APPID_TO_CANONICAL_NAME: Dict[str, str] = {
    appid: title for title, appid in KNOWN_GAME_CATALOG.values() if appid
}

# Trailing location/emulator suffixes appended by discovery.py
_TRAILING_TAG_RE = re.compile(
    r"\s*\(("
    r"Documents[^)]*|AppData/[^)]*|Saved Games[^)]*|Rockstar[^)]*|Epic[^)]*|GOG[^)]*|Heroic[^)]*|"
    r"EA App|EA/BioWare|Battle\.net|Amazon Games|itch\.io|Playnite|"
    r"Steam userdata/[^)]+|Public/[^)]+|Docs/[^)]+|"
    r"Goldberg[^)]*|GSE[^)]*|SmartSteamEmu[^)]*|EMPRESS[^)]*|"
    r"FLT[^)]*|SKIDROW[^)]*|CPY[^)]*|OnlineFix[^)]*|CreamAPI[^)]*|"
    r"RUNE[^)]*|CODEX[^)]*|ALI213[^)]*|3DMGAME[^)]*|SteamEmu[^)]*|VACE[^)]*|"
    r"Cartella Gioco[^)]*|Xbox/Store[^)]*|Ubisoft Connect|Personalizzato|Users|2Minecraft[^)]*|Mondi|Legacy UWP[^)]*|"
    r"Yuzu[^)]*|Sudachi[^)]*|Suyu[^)]*|Eden[^)]*|Citra[^)]*|Azahar[^)]*|Lime3DS[^)]*|Ryujinx[^)]*|"
    r"Dolphin[^)]*|PCSX2[^)]*|RPCS3[^)]*|PPSSPP[^)]*|Cemu[^)]*|RetroArch[^)]*|"
    r"DuckStation[^)]*|Xenia[^)]*|Vita3K[^)]*|DeSmuME[^)]*|melonDS[^)]*|mGBA[^)]*|Flycast[^)]*|ScummVM[^)]*|"
    r"(?:Switch|3DS|Wii U|PS3|PSP|Xbox 360|PS Vita):[^)]*|"
    r"Godot|Ren'Py|Vecchi Backup[^)]*|"
    r"[^)]*portatile|Saves|SaveGames|SaveData|Save|Profile|OfflineStorage|userdata|GhostLap"
    r")\)\s*$",
    flags=re.IGNORECASE,
)

# Strip auto-backup suffixes like "_SaveBackup_20261114_192603_256fa6c4" or trailing version numbers
_SAVE_BACKUP_SUFFIX_RE = re.compile(r"[_-]savebackup[_-].*$", flags=re.IGNORECASE)
_VERSION_SUFFIX_RE = re.compile(r"\s+\d+(?:\.\d+){1,4}\s*$")

_PRIORITY_ORDER: Dict[SourceType, int] = {
    SourceType.OFFICIAL: 0,
    SourceType.EMULATOR: 1,
    SourceType.GAME_DIR: 2,
    SourceType.CUSTOM: 3,
    SourceType.SYSTEM: 4,
    SourceType.CANDIDATE: 5,
}


_ENGINE_SUFFIXES: Tuple[str, ...] = (
    "shipping",
    "savedata",
    "savegames",
    "win64",
    "win32",
    "saves",
    "saved",
    "save",
    "game",
)

_STOP_STEMS: set[str] = {
    "game",
    "games",
    "steam",
    "windows",
    "client",
    "server",
    "launcher",
    "edition",
    "saved",
    "saves",
    "userdata",
    "appdata",
    "default",
    "local",
    "common",
    "system",
    "backup",
    "minecraft",
}

_RUNTIME_GAME_ALIASES: Dict[str, Tuple[str, Optional[str]]] = {}


def normalize_alnum_key(raw: str) -> str:
    """Reduce a raw folder or game name to its canonical lowercase alphanumeric lookup key."""
    s = _SAVE_BACKUP_SUFFIX_RE.sub("", raw.strip())
    s = _VERSION_SUFFIX_RE.sub("", s)
    s = re.sub(r"[®™©]", "", s)
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _extract_leading_title_stem(title: str) -> Optional[str]:
    """Return a clean pre-subtitle normalized stem (e.g. 'Automation - The...' -> 'automation')."""
    base = re.split(r"\s+(?:[-–—:]|\(|™|®)\s*", title.strip(), maxsplit=1)[0].strip()
    if not base:
        return None
    stem = normalize_alnum_key(base)
    if len(stem) < 5 or stem in _STOP_STEMS:
        return None
    return stem


def _build_static_stem_index() -> Dict[str, Tuple[str, Optional[str]]]:
    candidates: Dict[str, List[Tuple[str, Optional[str]]]] = {}
    for title, appid in KNOWN_GAME_CATALOG.values():
        stem = _extract_leading_title_stem(title)
        if stem:
            candidates.setdefault(stem, []).append((title, appid))
    out: Dict[str, Tuple[str, Optional[str]]] = {}
    for stem, vals in candidates.items():
        unique_titles = {v[0] for v in vals}
        if len(unique_titles) == 1 and stem not in KNOWN_GAME_CATALOG:
            out[stem] = vals[0]
    return out


_STATIC_STEM_INDEX: Dict[str, Tuple[str, Optional[str]]] = _build_static_stem_index()


def set_runtime_game_aliases(titles_and_appids: List[Tuple[str, Optional[str]]]) -> None:
    """Register dynamic game aliases from Steam manifests/cache so matching works automatically for any game."""
    global _RUNTIME_GAME_ALIASES
    full_map: Dict[str, Tuple[str, Optional[str]]] = {}
    stem_buckets: Dict[str, List[Tuple[str, Optional[str]]]] = {}

    for raw_title, appid in titles_and_appids:
        clean_title = re.sub(r"\s*\([^)]*\)\s*$", "", str(raw_title or "").strip()).strip()
        if not clean_title or re.match(r"^AppID\s+\d+$", clean_title, flags=re.IGNORECASE):
            continue
        k = normalize_alnum_key(clean_title)
        if len(k) >= 3 and k not in _STOP_STEMS:
            # Prefer known catalog title/appid if this appid is already canonical
            if appid and appid in APPID_TO_CANONICAL_NAME:
                pair = (APPID_TO_CANONICAL_NAME[appid], appid)
            else:
                pair = (clean_title, appid)
            full_map.setdefault(k, pair)
            stem = _extract_leading_title_stem(clean_title)
            if stem:
                stem_buckets.setdefault(stem, []).append(pair)

    for stem, vals in stem_buckets.items():
        if len({v[0].lower() for v in vals}) == 1:
            full_map.setdefault(stem, vals[0])

    _RUNTIME_GAME_ALIASES = full_map


def _lookup_catalog_entry(key: str) -> Optional[Tuple[str, Optional[str]]]:
    """Look up exact key or engine-suffix-stripped stem (e.g. 'automationgame' -> 'automation') in static + runtime catalogs."""
    if not key:
        return None
    for idx in (KNOWN_GAME_CATALOG, _STATIC_STEM_INDEX, _RUNTIME_GAME_ALIASES):
        if key in idx:
            return idx[key]

    # Strip Unreal/Windows engine suffixes such as '...Game', '...Win64', '...Shipping'
    for suffix in _ENGINE_SUFFIXES:
        if key.endswith(suffix) and len(key) - len(suffix) >= 4:
            stem = key[: -len(suffix)]
            if stem in _STOP_STEMS:
                continue
            for idx in (KNOWN_GAME_CATALOG, _STATIC_STEM_INDEX, _RUNTIME_GAME_ALIASES):
                if stem in idx:
                    return idx[stem]
    return None


def humanize_folder_name(raw_name: str) -> str:
    """Convert raw folder names (e.g. 'CarDealerSimulator', 'motogp20') into clean titles."""
    cleaned = _SAVE_BACKUP_SUFFIX_RE.sub("", raw_name.strip())
    cleaned = _VERSION_SUFFIX_RE.sub("", cleaned).strip()
    if re.match(r"^AppID\s+\d+$", cleaned, flags=re.IGNORECASE):
        return cleaned
    hit = _lookup_catalog_entry(normalize_alnum_key(cleaned))
    if hit is not None:
        return hit[0]

    # Replace underscores with spaces if no spaces exist
    if "_" in cleaned and " " not in cleaned:
        cleaned = cleaned.replace("_", " ")

    # Split camelCase (e.g. "CarDealerSimulator" -> "Car Dealer Simulator")
    cleaned = re.sub(r"([a-z])([A-Z])", r"\1 \2", cleaned)
    # Split letters followed by numbers (e.g. "ForzaHorizon5" -> "Forza Horizon 5")
    cleaned = re.sub(r"([a-zA-Z])(\d)", r"\1 \2", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or raw_name


def resolve_canonical_game_info(
    raw_name: str, existing_appid: Optional[str] = None
) -> Tuple[str, Optional[str]]:
    """Return (pretty_game_title, resolved_steam_appid) for any raw folder/game name."""
    if existing_appid and existing_appid in APPID_TO_CANONICAL_NAME:
        return APPID_TO_CANONICAL_NAME[existing_appid], existing_appid

    hit = _lookup_catalog_entry(normalize_alnum_key(raw_name))
    if hit is not None:
        title, catalog_appid = hit
        return title, existing_appid or catalog_appid

    return humanize_folder_name(raw_name), existing_appid


_VARIANT_EDITION_SUFFIXES: Tuple[str, ...] = (
    "publictest",
    "experimental",
    "definitive",
    "remastered",
    "education",
    "playtest",
    "enhanced",
    "prologue",
    "complete",
    "preview",
    "insider",
    "edition",
    "backup",
    "trial",
    "alpha",
    "beta",
    "demo",
    "goty",
    "test",
    "ptr",
    "pts",
)


def is_recognized_known_game(raw_name: str, existing_appid: Optional[str] = None) -> bool:
    """Return True if raw_name or appid resolves directly to a known or Steam-installed game."""
    if existing_appid and existing_appid in APPID_TO_CANONICAL_NAME:
        return True
    return _lookup_catalog_entry(normalize_alnum_key(raw_name)) is not None


def is_recognized_game_variant(raw_name: str, existing_appid: Optional[str] = None) -> bool:
    """Return True if raw_name is a known game or a recognizable edition/variant (Preview, Beta, Demo, PTR, etc.)."""
    if is_recognized_known_game(raw_name, existing_appid):
        return True
    key = normalize_alnum_key(raw_name)
    if not key:
        return False
    # Iteratively strip trailing edition/variant suffixes (e.g. 'ForzaHorizon5Preview' -> 'forzahorizon5')
    cur = key
    for _ in range(2):
        matched_suffix = False
        for suf in _VARIANT_EDITION_SUFFIXES:
            if cur.endswith(suf) and len(cur) - len(suf) >= 4:
                stem = cur[: -len(suf)]
                if stem in _STOP_STEMS:
                    continue
                if _lookup_catalog_entry(stem) is not None:
                    return True
                cur = stem
                matched_suffix = True
                break
        if not matched_suffix:
            break
    return False


_MINECRAFT_WORLD_TAG_RE = re.compile(
    r"\s+\((?:(?:2Minecraft|Legacy UWP|Shared)\s*•\s*)*(?:Mondo(?:\s+(?:Java|Bedrock))?:|Dati Bedrock:).*\)\s*$",
    flags=re.IGNORECASE,
)


def extract_base_game_name(entry: SaveEntry) -> str:
    """Strip location/emulator tag suffix to recover a clean game title."""
    name = entry.name.strip()
    if "(Impostazioni globali)" in name:
        return name
    stripped = _MINECRAFT_WORLD_TAG_RE.sub("", name).strip()
    stripped = _TRAILING_TAG_RE.sub("", stripped).strip()
    base = stripped or name
    pretty, _ = resolve_canonical_game_info(base, entry.appid)
    return pretty


def compute_group_key(entry: SaveEntry) -> Tuple[str, str]:
    """Return (group_key, candidate_display_name) for a SaveEntry."""
    name = entry.name.strip()
    if "(Impostazioni globali)" in name:
        return f"settings:{normalize_alnum_key(name)}", name

    base = extract_base_game_name(entry)
    pretty, resolved_appid = resolve_canonical_game_info(base, entry.appid)
    if resolved_appid and not entry.appid:
        entry.appid = resolved_appid

    if re.match(r"^AppID\s+\d+$", pretty, flags=re.IGNORECASE) and entry.appid:
        return f"appid:{entry.appid}", pretty

    cleaned = re.sub(r"[®™©]", "", pretty)
    alnum = normalize_alnum_key(cleaned)
    if not alnum:
        return f"id:{entry.entry_id}", pretty
    return f"name:{alnum}", cleaned.strip() or pretty


def _choose_best_display_name(names: List[str], appid: Optional[str] = None) -> str:
    """Prefer canonical title or readable spaced titles over raw folder names."""
    if appid and appid in APPID_TO_CANONICAL_NAME:
        return APPID_TO_CANONICAL_NAME[appid]

    for n in names:
        k = normalize_alnum_key(n)
        if k in KNOWN_GAME_CATALOG:
            return KNOWN_GAME_CATALOG[k][0]

    def score(n: str) -> Tuple[int, int, int]:
        is_appid = 1 if re.match(r"^AppID\s+\d+$", n, flags=re.IGNORECASE) else 0
        has_spaces = 0 if " " in n else 1
        return (is_appid, has_spaces, -len(n))

    return min(names, key=score)


def group_save_entries(entries: List[SaveEntry], enabled: bool = True) -> List[GameGroup]:
    """Group SaveEntry items by game, preserving a clean deterministic order."""
    if not enabled:
        return [
            GameGroup(
                group_key=f"single:{e.entry_id}",
                display_name=e.name,
                entries=[e],
                primary_appid=e.appid,
                primary_source_type=e.source_type,
            )
            for e in entries
        ]

    buckets: "OrderedDict[str, List[SaveEntry]]" = OrderedDict()
    raw_names: Dict[str, List[str]] = {}

    for entry in entries:
        gkey, disp = compute_group_key(entry)
        buckets.setdefault(gkey, []).append(entry)
        raw_names.setdefault(gkey, []).append(disp)

    groups: List[GameGroup] = []
    for gkey, items in buckets.items():
        primary_appid: Optional[str] = next((e.appid for e in items if e.appid), None)
        best_name = _choose_best_display_name(raw_names[gkey], primary_appid)
        primary_type = min((e.source_type for e in items), key=lambda t: _PRIORITY_ORDER.get(t, 99))
        groups.append(
            GameGroup(
                group_key=gkey,
                display_name=best_name,
                entries=items,
                primary_appid=primary_appid,
                primary_source_type=primary_type,
            )
        )
    return groups
