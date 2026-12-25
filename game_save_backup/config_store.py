"""Configuration persistence, multi-PC portability, and merging with discovered/archived saves."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

_CONFIG_IO_LOCK = threading.Lock()
_SNAPSHOT_STATE_LOCK = threading.Lock()
_ACTIVE_ROTATIONS: Set[str] = set()

_STEAM_LOCAL_ACC_RE = re.compile(r"^(.*\\userdata\\)(\d+)(?:\\.+)?$", re.IGNORECASE)
_STEAM_MANIFEST_ACC_RE = re.compile(
    r"(?:^%STEAM_USERDATA%\\(\d+)\\(\d+)(?:\\.*)?$|\\userdata\\(\d+)(?:\\.*)?$)",
    re.IGNORECASE,
)
_BEDROCK_LOCAL_XUID_RE = re.compile(
    r"^(.*\\([^\\]+)\\users\\)(\d+)(\\games\\com\.mojang\\.*)$",
    re.IGNORECASE,
)
_BEDROCK_MANIFEST_XUID_RE = re.compile(
    r"\\([^\\]+)\\users\\(\d+)\\games\\com\.mojang\\",
    re.IGNORECASE,
)
_UBISOFT_LOCAL_ACC_RE = re.compile(
    r"^(.*\\(?:ubisoft game launcher|ubisoft connect)\\savegames\\)([^\\]+)(?:\\.+)?$",
    re.IGNORECASE,
)
_UBISOFT_MANIFEST_ACC_RE = re.compile(
    r"(?:^%UBISOFT_SAVEGAMES%\\([^\\]+)\\([^\\]+)(?:\\.*)?$|\\(?:ubisoft game launcher|ubisoft connect)\\savegames\\([^\\]+)\\([^\\]+)(?:\\.*)?$)",
    re.IGNORECASE,
)


def _safe_int(val: object, default: int, min_v: Optional[int] = None, max_v: Optional[int] = None) -> int:
    try:
        if val is None or isinstance(val, bool):
            out = default
        else:
            out = int(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        out = default
    if min_v is not None:
        out = max(min_v, out)
    if max_v is not None:
        out = min(max_v, out)
    return out


def _atomic_write_text(target: Path, content: str, retries: int = 4) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.stem}_", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        last_exc: Optional[OSError] = None
        for attempt in range(retries):
            try:
                os.replace(tmp_path, target)
                return
            except OSError as exc:
                last_exc = exc
                time.sleep(0.05 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass

from .discovery import normalize_path_key, suggest_default_game_roots
from .i18n import tr
from .minecraft_utils import (
    expand_legacy_minecraft_manifest,
    is_legacy_monolithic_minecraft_path,
)
from .models import BackupConfig, EntryStatus, SaveEntry, SourceType, SyncState
from .path_utils import (
    _get_steam_accounts_index,
    _get_ubisoft_accounts_index,
    _safe_exists,
    _safe_is_dir,
    _safe_is_file,
    canonical_portable_key,
    decode_portable_path,
    detect_onedrive_root,
    encode_portable_path,
    extract_bedrock_xuid_agnostic_key,
    extract_game_dir_relative_tail,
    extract_steam_account_agnostic_key,
    extract_ubisoft_account_agnostic_key,
    get_machine_id,
    get_windows_roots,
    is_forbidden_library_or_dest_root,
    normalize_manifest_rel_path,
    paths_overlap,
)
from .steam_resolver import SteamResolver


def normalize_theme_mode(raw_theme: object) -> str:
    """Normalize theme_mode to one of ('Dark', 'Light', 'System')."""
    return {"dark": "Dark", "light": "Light", "system": "System"}.get(
        str(raw_theme or "Dark").strip().lower(), "Dark"
    )


def normalize_language_code(raw_lang: object) -> str:
    """Normalize language preference ('auto', 'it', 'en', or custom locale code)."""
    val = str(raw_lang or "auto").strip().lower()
    return val or "auto"


def _is_valid_config_dest(dest_str: str) -> bool:
    s = str(dest_str or "").strip()
    if not s:
        return False
    norm_p = Path(os.path.normpath(s))
    if not norm_p.is_absolute():
        return False
    forbidden, _ = is_forbidden_library_or_dest_root(
        norm_p,
        allow_temp=True,
        allow_secondary_drive_root=False,
    )
    return not forbidden


def _sanitize_game_library_roots(raw_libs: Iterable[object], dest_dir: str) -> List[str]:
    lib_roots: List[str] = []
    seen_keys: set[str] = set()
    dest_path = Path(dest_dir) if dest_dir else None
    for item in raw_libs:
        if item is None or not str(item).strip():
            continue
        dec_lib = decode_portable_path(str(item))
        p_lib = Path(dec_lib)
        try:
            resolved_lib = p_lib.resolve()
        except OSError:
            resolved_lib = Path(os.path.abspath(dec_lib))
        is_drive_root = resolved_lib.parent == resolved_lib
        extra_forb = () if (is_drive_root or dest_path is None) else (dest_path,)
        forbidden, _ = is_forbidden_library_or_dest_root(
            p_lib,
            extra_forbidden=extra_forb,
            allow_temp=True,
            allow_secondary_drive_root=True,
        )
        if forbidden:
            continue
        lk = normalize_path_key(dec_lib)
        if lk not in seen_keys:
            seen_keys.add(lk)
            lib_roots.append(dec_lib)
    return lib_roots


def switch_config_destination(config: BackupConfig, new_dest_dir: str) -> None:
    """Persist current sync_baselines under old destination_dir and activate baselines for new_dest_dir."""
    old_dest = str(getattr(config, "destination_dir", "") or "").strip()
    new_dest = str(new_dest_dir or "").strip()
    by_dest: Dict[str, Dict[str, dict]] = {}
    raw_by_dest = getattr(config, "sync_baselines_by_dest", None)
    if isinstance(raw_by_dest, dict):
        for dk, dv in raw_by_dest.items():
            if isinstance(dv, dict) and dk:
                by_dest[str(dk)] = dict(dv)
    if old_dest:
        old_enc = encode_portable_path(old_dest)
        old_canon = canonical_portable_key(old_dest)
        for existing_k in [k for k in by_dest if old_canon and canonical_portable_key(k) == old_canon]:
            by_dest.pop(existing_k, None)
        if old_enc:
            by_dest[old_enc] = dict(config.sync_baselines or {})

    new_baselines: Dict[str, dict] = {}
    if new_dest:
        new_enc = encode_portable_path(new_dest)
        new_canon = canonical_portable_key(new_dest)
        if new_enc in by_dest:
            new_baselines = dict(by_dest[new_enc])
        elif new_canon:
            for k, v in by_dest.items():
                if canonical_portable_key(k) == new_canon:
                    new_baselines = dict(v)
                    break
    config.destination_dir = new_dest
    config.sync_baselines_by_dest = by_dest
    config.sync_baselines = new_baselines


def default_destination_dir() -> str:
    od = detect_onedrive_root()
    if od is not None:
        return str(od / "Data" / "GameSavesBackup")
    user_profile = Path(os.environ.get("USERPROFILE", str(Path.home())))
    return str(user_profile / "Documents" / "GameSavesBackup")


def _read_text_with_retry(path: Path, retries: int = 5) -> str:
    """Read UTF-8 text retrying transient OneDrive/AV locks with short backoff."""
    last_exc: Optional[OSError] = None
    for attempt in range(max(1, retries)):
        try:
            return path.read_text(encoding="utf-8")
        except OSError as exc:
            last_exc = exc
            if attempt + 1 < retries:
                time.sleep(0.05 * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def _replace_with_retry(src: Path, dst: Path, retries: int = 5) -> bool:
    """Atomically replace/rename with short retry backoff for transient Windows/OneDrive locks."""
    for attempt in range(max(1, retries)):
        try:
            os.replace(src, dst)
            return True
        except OSError:
            if attempt + 1 < retries:
                time.sleep(0.08 * (attempt + 1))
    return False


def _backup_config_copy(config_path: Path, tag: str) -> None:
    """Best-effort backup copy of config.json (only for corruption/import rollback, never fails caller)."""
    try:
        if not _safe_is_file(config_path):
            return
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        bak = config_path.with_name(f"{config_path.stem}.{tag}.{ts}.bak")
        shutil.copy2(config_path, bak)
    except OSError:
        pass


class ConfigStore:
    """Loads, saves, exports, imports, and merges SaveEntry state across PCs."""

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self.load_failed: bool = False
        self.load_failed_reason: Optional[str] = None
        self.last_load_error: Optional[str] = None

    def load(self, steam_resolver: Optional[SteamResolver] = None) -> BackupConfig:
        machine_id = get_machine_id()
        self.load_failed = False
        self.load_failed_reason = None
        self.last_load_error = None
        exists_on_disk = False
        try:
            exists_on_disk = self.config_path.is_file()
        except OSError as exc:
            self.load_failed = True
            self.load_failed_reason = "locked"
            self.last_load_error = f"Impossibile accedere a config.json: {exc}"
            exists_on_disk = False

        if exists_on_disk:
            try:
                raw_text = _read_text_with_retry(self.config_path, retries=5)
                raw = json.loads(raw_text)
                if not isinstance(raw, dict):
                    raise ValueError("Config root is not a JSON object")
                raw_overrides = raw.get("machine_overrides")
                overrides = (
                    {str(k): v for k, v in raw_overrides.items() if isinstance(v, dict)}
                    if isinstance(raw_overrides, dict)
                    else {}
                )
                pc_cfg = overrides.get(machine_id)

                raw_prev_dest: Optional[str] = None
                if isinstance(pc_cfg, dict) and pc_cfg.get("destination_dir"):
                    raw_prev_dest = str(pc_cfg["destination_dir"])
                    dest_dir = decode_portable_path(raw_prev_dest)
                elif raw.get("destination_dir"):
                    raw_prev_dest = str(raw["destination_dir"])
                    dest_dir = decode_portable_path(raw_prev_dest)
                else:
                    dest_dir = default_destination_dir()

                if not _is_valid_config_dest(dest_dir):
                    dest_dir = default_destination_dir()

                if isinstance(pc_cfg, dict) and isinstance(pc_cfg.get("game_library_roots"), list):
                    raw_libs = list(pc_cfg["game_library_roots"])
                elif isinstance(raw.get("game_library_roots"), list) and not overrides:
                    raw_libs = list(raw["game_library_roots"])
                elif isinstance(raw.get("game_library_roots"), list) and machine_id in overrides:
                    raw_libs = list(raw["game_library_roots"])
                else:
                    # Brand-new PC opening shared config: auto-detect this PC's game roots cleanly!
                    raw_libs = suggest_default_game_roots(steam_resolver)

                lib_roots = _sanitize_game_library_roots(raw_libs, dest_dir)

                sync_baselines_by_dest: Dict[str, Dict[str, dict]] = {}
                if isinstance(pc_cfg, dict) and isinstance(pc_cfg.get("sync_baselines_by_dest"), dict):
                    for dk, dv in pc_cfg["sync_baselines_by_dest"].items():
                        if isinstance(dv, dict) and str(dk).strip():
                            sync_baselines_by_dest[str(dk)] = {
                                str(eid): dict(b) for eid, b in dv.items() if isinstance(b, dict)
                            }

                enc_dest = encode_portable_path(dest_dir)
                dest_canon = canonical_portable_key(dest_dir)
                sync_baselines: Dict[str, dict] = {}
                matched_dest_baselines = False
                if enc_dest and enc_dest in sync_baselines_by_dest:
                    sync_baselines = dict(sync_baselines_by_dest[enc_dest])
                    matched_dest_baselines = True
                elif dest_canon:
                    for dk, dv in sync_baselines_by_dest.items():
                        if canonical_portable_key(dk) == dest_canon:
                            sync_baselines = dict(dv)
                            matched_dest_baselines = True
                            break

                if (
                    not matched_dest_baselines
                    and isinstance(pc_cfg, dict)
                    and isinstance(pc_cfg.get("sync_baselines"), dict)
                    and raw_prev_dest
                ):
                    prev_dec = decode_portable_path(raw_prev_dest)
                    if (
                        normalize_path_key(prev_dec) == normalize_path_key(dest_dir)
                        or canonical_portable_key(raw_prev_dest) == dest_canon
                    ):
                        sync_baselines = {
                            str(k): dict(v) for k, v in pc_cfg["sync_baselines"].items() if isinstance(v, dict)
                        }
                        if enc_dest:
                            sync_baselines_by_dest[enc_dest] = dict(sync_baselines)

                raw_entries = raw.get("entries")
                clean_entries = (
                    {str(k): v for k, v in raw_entries.items() if isinstance(v, dict)}
                    if isinstance(raw_entries, dict)
                    else {}
                )

                comp_raw = str(raw.get("compression_mode") or "deflate_max")
                theme_raw = normalize_theme_mode(raw.get("theme_mode"))
                lang_raw = normalize_language_code(raw.get("language"))

                return BackupConfig(
                    destination_dir=dest_dir,
                    heavy_warning_mb=_safe_int(raw.get("heavy_warning_mb"), 500, min_v=10),
                    compression_mode=comp_raw,
                    keep_previous_count=_safe_int(raw.get("keep_previous_count"), 2, min_v=1, max_v=10),
                    online_appid_lookup=bool(raw.get("online_appid_lookup", True)),
                    enable_heuristics=bool(raw.get("enable_heuristics", True)),
                    group_entries=bool(raw.get("group_entries", True)),
                    download_icons=bool(raw.get("download_icons", True)),
                    theme_mode=theme_raw,
                    game_library_roots=lib_roots,
                    entries=clean_entries,
                    machine_overrides=overrides,
                    sync_baselines=sync_baselines,
                    sync_baselines_by_dest=sync_baselines_by_dest,
                    language=lang_raw,
                )
            except (json.JSONDecodeError, ValueError) as exc:
                self.load_failed = True
                self.load_failed_reason = "corrupt"
                self.last_load_error = f"config.json corrotto: {exc}"
                _backup_config_copy(self.config_path, "corrupt")
            except OSError as exc:
                # Transient OneDrive/AV lock: mark degraded so save() refuses to overwrite existing config.json
                self.load_failed = True
                self.load_failed_reason = "locked"
                self.last_load_error = f"config.json temporaneamente illeggibile: {exc}"

        return BackupConfig(
            destination_dir=default_destination_dir(),
            game_library_roots=suggest_default_game_roots(steam_resolver),
        )

    @staticmethod
    def _build_save_payload(config: BackupConfig, entries: Optional[List[SaveEntry]] = None) -> dict:
        if entries is not None:
            active_ids = {e.entry_id for e in entries}
            for e in entries:
                prev_saved = config.entries.get(e.entry_id)
                # Do not auto-persist brand-new non-custom ARCHIVED_ONLY entries that already live
                # in Corrente/manifest.json (preserves ignored=True, explicit deselection, and custom entries).
                if (
                    not e.exists
                    and e.status == EntryStatus.ARCHIVED_ONLY
                    and not e.is_custom
                    and not e.ignored
                    and e.selected
                    and prev_saved is None
                ):
                    continue
                new_dict = e.to_config_dict()
                # If this entry does not exist locally on this PC (e.g. game installed only on another PC),
                # preserve its original stored portable source_path so the other PC's path is never lost.
                if not e.exists and isinstance(prev_saved, dict) and prev_saved.get("source_path"):
                    new_dict["source_path"] = prev_saved["source_path"]

                # Remove any stale duplicate record with a different ID that points to the same canonical portable path
                canon_k = canonical_portable_key(str(new_dict.get("source_path", "")))
                if canon_k:
                    stale_ids = [
                        old_id
                        for old_id, old_d in list(config.entries.items())
                        if old_id != e.entry_id
                        and old_id not in active_ids
                        and isinstance(old_d, dict)
                        and canonical_portable_key(str(old_d.get("source_path", ""))) == canon_k
                    ]
                    for old_id in stale_ids:
                        config.entries.pop(old_id, None)

                config.entries[e.entry_id] = new_dict

        # Clean out obsolete monolithic Minecraft container records superseded by per-world entries
        obsolete_cids = [
            cid
            for cid, cdict in list(config.entries.items())
            if isinstance(cdict, dict)
            and not cdict.get("is_custom")
            and is_legacy_monolithic_minecraft_path(decode_portable_path(str(cdict.get("source_path", ""))))
        ]
        for cid in obsolete_cids:
            config.entries.pop(cid, None)

        machine_id = get_machine_id()
        encoded_dest = encode_portable_path(config.destination_dir)
        dest_canon = canonical_portable_key(config.destination_dir)
        encoded_libs = [encode_portable_path(p) for p in list(config.game_library_roots)]

        by_dest: Dict[str, Dict[str, dict]] = {}
        raw_by_dest = getattr(config, "sync_baselines_by_dest", None)
        if isinstance(raw_by_dest, dict):
            for dk, dv in raw_by_dest.items():
                if isinstance(dv, dict) and str(dk).strip():
                    if dest_canon and canonical_portable_key(str(dk)) == dest_canon:
                        continue
                    by_dest[str(dk)] = dict(dv)
        if encoded_dest:
            by_dest[encoded_dest] = dict(config.sync_baselines or {})
        config.sync_baselines_by_dest = by_dest

        config.machine_overrides[machine_id] = {
            "destination_dir": encoded_dest,
            "game_library_roots": encoded_libs,
            "sync_baselines": dict(config.sync_baselines or {}),
            "sync_baselines_by_dest": {dk: dict(dv) for dk, dv in by_dest.items()},
        }

        theme_norm = normalize_theme_mode(getattr(config, "theme_mode", "Dark"))
        lang_norm = normalize_language_code(getattr(config, "language", "auto"))

        return {
            "version": 2,
            "destination_dir": encoded_dest,
            "heavy_warning_mb": config.heavy_warning_mb,
            "compression_mode": config.compression_mode,
            "keep_previous_count": config.keep_previous_count,
            "online_appid_lookup": config.online_appid_lookup,
            "enable_heuristics": config.enable_heuristics,
            "group_entries": config.group_entries,
            "download_icons": config.download_icons,
            "theme_mode": theme_norm,
            "language": lang_norm,
            "game_library_roots": encoded_libs,
            "entries": dict(config.entries),
            "machine_overrides": dict(config.machine_overrides),
        }

    def save(self, config: BackupConfig, entries: Optional[List[SaveEntry]] = None, *, force: bool = False) -> None:
        with _CONFIG_IO_LOCK:
            if self.load_failed and not force:
                if self.load_failed_reason == "locked":
                    return
                try:
                    if self.config_path.is_file():
                        return
                except OSError:
                    return
            payload = self._build_save_payload(config, entries)
            _atomic_write_text(self.config_path, json.dumps(payload, ensure_ascii=False, indent=2))
            if force:
                self.load_failed = False
                self.load_failed_reason = None
                self.last_load_error = None

    def export_to(self, target_file: Path, config: BackupConfig, entries: Optional[List[SaveEntry]] = None) -> None:
        if self.load_failed and paths_overlap(Path(target_file), self.config_path):
            raise PermissionError(
                f"Esportazione bloccata: '{target_file}' coincide con il file di configurazione protetto."
            )
        self.save(config, entries)
        with _CONFIG_IO_LOCK:
            payload = self._build_save_payload(config, entries)
            _atomic_write_text(target_file, json.dumps(payload, ensure_ascii=False, indent=2))

    def import_from(self, source_file: Path, steam_resolver: Optional[SteamResolver] = None) -> BackupConfig:
        raw = json.loads(_read_text_with_retry(source_file, retries=5))
        if not isinstance(raw, dict):
            raise ValueError("Il file selezionato non è una configurazione valida.")
        recognized_keys = ("destination_dir", "entries", "machine_overrides", "game_library_roots")
        has_version = "version" in raw and _safe_int(raw.get("version"), 0) >= 1
        has_known_field = any(k in raw for k in recognized_keys)
        if not has_known_field or (not has_version and "entries" not in raw and "destination_dir" not in raw):
            raise ValueError("Il file selezionato non sembra una configurazione di GameSaveVault.")
        if "entries" in raw and not isinstance(raw["entries"], dict):
            raise ValueError("Campo 'entries' non valido nel file di configurazione.")
        if "machine_overrides" in raw and not isinstance(raw["machine_overrides"], dict):
            raise ValueError("Campo 'machine_overrides' non valido nel file di configurazione.")
        if "game_library_roots" in raw and not isinstance(raw["game_library_roots"], list):
            raise ValueError("Campo 'game_library_roots' non valido nel file di configurazione.")

        machine_id = get_machine_id()
        raw_overrides = raw.get("machine_overrides")
        cand_raw_dest = None
        if isinstance(raw_overrides, dict) and isinstance(raw_overrides.get(machine_id), dict):
            cand_raw_dest = raw_overrides[machine_id].get("destination_dir")
        if not cand_raw_dest:
            cand_raw_dest = raw.get("destination_dir")
        if cand_raw_dest is not None and str(cand_raw_dest).strip():
            cand_dec_dest = decode_portable_path(str(cand_raw_dest).strip())
            if not _is_valid_config_dest(cand_dec_dest):
                raise ValueError(f"Cartella di destinazione non valida nel file di configurazione: {cand_dec_dest}")

        with _CONFIG_IO_LOCK:
            _backup_config_copy(self.config_path, "before_import")
            _atomic_write_text(self.config_path, json.dumps(raw, ensure_ascii=False, indent=2))
            self.load_failed = False
            self.load_failed_reason = None
            self.last_load_error = None
        return self.load(steam_resolver)


def mark_rotation_active(destination_root: Path) -> str:
    """Register destination_root as currently undergoing snapshot rotation."""
    key = normalize_path_key(str(destination_root))
    with _SNAPSHOT_STATE_LOCK:
        _ACTIVE_ROTATIONS.add(key)
    return key


def unmark_rotation_active(dest_key: str) -> None:
    """Clear active rotation mark for destination_root."""
    with _SNAPSHOT_STATE_LOCK:
        _ACTIVE_ROTATIONS.discard(dest_key)


def is_any_rotation_active() -> bool:
    """Return True while any snapshot rotation is actively moving Corrente/Precedente_* folders."""
    with _SNAPSHOT_STATE_LOCK:
        return bool(_ACTIVE_ROTATIONS)


def _is_valid_manifest_file(manifest_path: Path) -> bool:
    try:
        if not _safe_is_file(manifest_path):
            return False
        data = json.loads(_read_text_with_retry(manifest_path, retries=4))
        return isinstance(data, dict) and isinstance(data.get("entries"), list)
    except Exception:
        return False


def recover_interrupted_rotation_if_needed(destination_root: Path) -> bool:
    """Safely recover Corrente / Precedente_1 after a crashed rotation (never while a rotation is active)."""
    dest_key = normalize_path_key(str(destination_root))
    with _SNAPSHOT_STATE_LOCK:
        if dest_key in _ACTIVE_ROTATIONS:
            return False
        _ACTIVE_ROTATIONS.add(dest_key)
    recovered = False
    try:
        current_dir = destination_root / "Corrente"
        staging_dir = destination_root / "_InCorso"
        old_cur_tmp = destination_root / "_OldCurrent_Tmp"
        prev1_dir = destination_root / "Precedente_1"

        if not _safe_exists(current_dir):
            if _is_valid_manifest_file(staging_dir / "manifest.json"):
                if _replace_with_retry(staging_dir, current_dir):
                    recovered = True
            if not _safe_exists(current_dir) and _is_valid_manifest_file(old_cur_tmp / "manifest.json"):
                if _replace_with_retry(old_cur_tmp, current_dir):
                    recovered = True

        if _safe_exists(current_dir) and _safe_exists(old_cur_tmp):
            if not _safe_exists(prev1_dir):
                if _replace_with_retry(old_cur_tmp, prev1_dir):
                    recovered = True
            elif _is_valid_manifest_file(old_cur_tmp / "manifest.json"):
                # Both Corrente and Precedente_1 exist while _OldCurrent_Tmp holds a valid snapshot:
                # shift existing Precedente_k slots upward (or park in Precedente_Recovered) so it is never lost.
                shifted_ok = True
                try:
                    existing_slots = []
                    for k in range(1, 20):
                        if _safe_exists(destination_root / f"Precedente_{k}"):
                            existing_slots.append(k)
                        else:
                            break
                    for k in reversed(existing_slots):
                        src_slot = destination_root / f"Precedente_{k}"
                        dst_slot = destination_root / f"Precedente_{k + 1}"
                        if not _safe_exists(dst_slot):
                            if not _replace_with_retry(src_slot, dst_slot):
                                shifted_ok = False
                                break
                    if shifted_ok and not _safe_exists(prev1_dir):
                        if _replace_with_retry(old_cur_tmp, prev1_dir):
                            recovered = True
                except OSError:
                    shifted_ok = False
                if _safe_exists(old_cur_tmp):
                    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
                    park = destination_root / f"Precedente_Recovered_{ts}"
                    suffix = 1
                    while _safe_exists(park):
                        park = destination_root / f"Precedente_Recovered_{ts}_{suffix}"
                        suffix += 1
                    if _replace_with_retry(old_cur_tmp, park):
                        recovered = True
        return recovered
    finally:
        with _SNAPSHOT_STATE_LOCK:
            _ACTIVE_ROTATIONS.discard(dest_key)


def load_manifest_status(
    snapshot_dir: Path,
    *,
    allow_recovery: bool = False,
    retries: int = 5,
) -> Tuple[Optional[dict], Optional[str]]:
    """
    Load snapshot_dir/manifest.json with transient-lock retry and explicit error differentiation.
    Returns:
      (manifest_dict, None)   -> loaded successfully
      (None, None)            -> manifest.json genuinely does not exist
      (None, error_message)   -> manifest.json exists (or could not be stat'd) and failed to read/parse
    """
    manifest_path = snapshot_dir / "manifest.json"
    try:
        exists = manifest_path.is_file()
    except OSError as exc:
        return None, f"Impossibile accedere a {manifest_path}: {exc}"

    if not exists:
        if allow_recovery and snapshot_dir.name == "Corrente":
            try:
                cur_exists = snapshot_dir.exists()
            except OSError:
                cur_exists = False
            if not cur_exists:
                recover_interrupted_rotation_if_needed(snapshot_dir.parent)
                try:
                    exists = manifest_path.is_file()
                except OSError as exc:
                    return None, f"Impossibile accedere a {manifest_path}: {exc}"
        if not exists:
            return None, None

    try:
        raw_text = _read_text_with_retry(manifest_path, retries=retries)
    except OSError as exc:
        return None, f"Impossibile leggere {manifest_path} (file bloccato da OneDrive/antivirus?): {exc}"
    try:
        data = json.loads(raw_text)
    except (json.JSONDecodeError, ValueError) as exc:
        return None, f"Manifest corrotto ({manifest_path}): {exc}"
    if not isinstance(data, dict):
        return None, f"Manifest non valido ({manifest_path}): radice JSON non è un oggetto."
    entries = data.get("entries")
    if entries is not None and not isinstance(entries, list):
        return None, f"Manifest non valido ({manifest_path}): campo 'entries' non è una lista."
    return data, None


def load_manifest_if_exists(snapshot_dir: Path, *, allow_recovery: bool = False) -> Optional[dict]:
    manifest, _ = load_manifest_status(snapshot_dir, allow_recovery=allow_recovery)
    return manifest


def compute_manifest_files_signature(files_list: Optional[list]) -> str:
    """Return deterministic SHA-256 fingerprint over a manifest entry's verified file records."""
    if not isinstance(files_list, list):
        return ""
    rows = []
    for f in files_list:
        if isinstance(f, dict) and "rel_path" in f:
            rel_norm = normalize_manifest_rel_path(str(f.get("rel_path") or ""))
            if not rel_norm:
                continue
            rows.append((rel_norm, _safe_int(f.get("size"), 0, min_v=0), str(f.get("sha256", ""))))
    rows.sort()
    h = hashlib.sha256()
    for rel, sz, sha in rows:
        h.update(f"{rel}|{sz}|{sha}\n".encode("utf-8", errors="replace"))
    return h.hexdigest()[:24]


def compute_files_meta_signature(files_or_tuples: Optional[Iterable]) -> str:
    """Return deterministic zero-I/O SHA-256 fingerprint over (rel_norm, size, mtime_ns) records."""
    if files_or_tuples is None:
        return ""
    rows: List[Tuple[str, int, int]] = []
    for item in files_or_tuples:
        if isinstance(item, dict):
            rel_raw = item.get("rel_path")
            sz_raw = item.get("size")
            mt_raw = item.get("mtime_ns")
        elif isinstance(item, (tuple, list)) and len(item) >= 3:
            rel_raw, sz_raw, mt_raw = item[0], item[1], item[2]
        elif hasattr(item, "rel_path") and hasattr(item, "size") and hasattr(item, "mtime_ns"):
            rel_raw = getattr(item, "rel_path")
            sz_raw = getattr(item, "size")
            mt_raw = getattr(item, "mtime_ns")
        else:
            continue
        rel_norm = normalize_manifest_rel_path(str(rel_raw or ""))
        if not rel_norm:
            continue
        rows.append((rel_norm, _safe_int(sz_raw, 0, min_v=0), _safe_int(mt_raw, 0, min_v=0)))
    if not rows:
        return ""
    rows.sort()
    h = hashlib.sha256()
    for rel, sz, mt in rows:
        h.update(f"{rel}|{sz}|{mt}\n".encode("utf-8", errors="replace"))
    return h.hexdigest()[:24]


def build_sync_baseline_entry(
    mitem: dict,
    local_mtime_ns: int,
    file_count: int,
    total_bytes: int,
    local_files: Optional[Iterable] = None,
) -> dict:
    """Build compact per-PC alignment baseline record for two-sided conflict detection."""
    meta_src = local_files if local_files is not None else mitem.get("files")
    return {
        "backup_sig": compute_manifest_files_signature(mitem.get("files")),
        "local_meta_sig": compute_files_meta_signature(meta_src),
        "local_mtime_ns": _safe_int(local_mtime_ns, 0, min_v=0),
        "local_file_count": _safe_int(file_count, 0, min_v=0),
        "local_total_bytes": _safe_int(total_bytes, 0, min_v=0),
        "updated_at": str(mitem.get("updated_at") or ""),
        "machine_id": str(mitem.get("machine_id") or ""),
    }


def _extract_account_scope(raw_path: str) -> Optional[tuple[str, str]]:
    """Return ('steam', account_id), ('bedrock', xuid), or ('ubisoft', uuid) for account-scoped save paths."""
    if not raw_path:
        return None
    norm = raw_path.replace("/", "\\").strip()
    m_st = _STEAM_MANIFEST_ACC_RE.search(norm)
    if m_st:
        return ("steam", m_st.group(1) or m_st.group(3))
    m_br = _BEDROCK_MANIFEST_XUID_RE.search(norm)
    if m_br:
        return ("bedrock", f"{m_br.group(1).lower()}:{m_br.group(2)}")
    m_ub = _UBISOFT_MANIFEST_ACC_RE.search(norm)
    if m_ub:
        return ("ubisoft", (m_ub.group(1) or m_ub.group(3)).lower())
    return None


_STEAM_APPID_RE = re.compile(r"(?:^%STEAM_USERDATA%\\|\\userdata\\)(\d+)\\(\d+)(?:\\|$)", re.IGNORECASE)
_RAW_USER_DOCS_RE = re.compile(
    r"^[A-Za-z]:\\Users\\[^\\]+\\(?:OneDrive(?:[^\\]*)\\)?Documents\\(.+)$",
    flags=re.IGNORECASE,
)
_TOK_DOCS_RE = re.compile(
    r"^(?:%DOCUMENTS%|%USERPROFILE%\\Documents|%ONEDRIVE%\\Documents)\\(.+)$",
    flags=re.IGNORECASE,
)


def _has_diff_account_scope(path_a: str, path_b: str) -> bool:
    sa = _extract_account_scope(path_a)
    sb = _extract_account_scope(path_b)
    return sa is not None and sb is not None and sa != sb


def has_distinct_local_account_conflict(
    local_path: str,
    manifest_raw_path: str,
    *,
    game_library_roots: Optional[List[str]] = None,
    manifest_source_type: Optional[str] = None,
    manifest_is_custom: bool = False,
) -> bool:
    """Return True if local_path and manifest_raw_path belong to DIFFERENT Steam accounts / Bedrock XUIDs
    or distinct existing local directories on the current PC.
    """
    if not local_path or not manifest_raw_path:
        return False
    loc_norm = local_path.replace("/", "\\").strip()
    man_norm = manifest_raw_path.replace("/", "\\").strip()

    m_loc_st = _STEAM_LOCAL_ACC_RE.match(loc_norm)
    m_man_st = _STEAM_MANIFEST_ACC_RE.search(man_norm)
    m_man_app = _STEAM_APPID_RE.search(man_norm)
    man_appid = m_man_app.group(2) if m_man_app else None

    if m_man_st:
        man_acc = m_man_st.group(1) or m_man_st.group(3)
        loc_acc = m_loc_st.group(2) if m_loc_st else None
        if loc_acc is None:
            loc_scope = _extract_account_scope(loc_norm)
            if loc_scope and loc_scope[0] == "steam":
                loc_acc = loc_scope[1]
        if loc_acc is not None and loc_acc != man_acc:
            if m_loc_st:
                sibling = Path(m_loc_st.group(1)) / man_acc
                if man_acc == "0":
                    if man_appid and _safe_is_dir(sibling / man_appid):
                        return True
                elif _safe_is_dir(sibling):
                    return True
            for _, a_name, appids in _get_steam_accounts_index():
                if a_name == man_acc:
                    if man_acc != "0" or (man_appid and man_appid in appids):
                        return True

    m_loc_br = _BEDROCK_LOCAL_XUID_RE.match(loc_norm)
    m_man_br = _BEDROCK_MANIFEST_XUID_RE.search(man_norm)
    if m_loc_br and m_man_br:
        loc_cont = m_loc_br.group(2).lower()
        loc_xuid = m_loc_br.group(3)
        man_cont = m_man_br.group(1).lower()
        man_xuid = m_man_br.group(2)
        if loc_cont != man_cont:
            return True
        if loc_xuid != man_xuid:
            sibling = Path(m_loc_br.group(1)) / man_xuid
            if _safe_is_dir(sibling):
                return True

    m_loc_ub = _UBISOFT_LOCAL_ACC_RE.match(loc_norm)
    m_man_ub = _UBISOFT_MANIFEST_ACC_RE.search(man_norm)
    if m_man_ub:
        man_ub_acc = (m_man_ub.group(1) or m_man_ub.group(3)).lower()
        loc_ub_acc = m_loc_ub.group(2).lower() if m_loc_ub else None
        if loc_ub_acc is None:
            loc_scope = _extract_account_scope(loc_norm)
            if loc_scope and loc_scope[0] == "ubisoft":
                loc_ub_acc = loc_scope[1]
        if loc_ub_acc is not None and loc_ub_acc != man_ub_acc:
            if m_loc_ub:
                sibling = Path(m_loc_ub.group(1)) / (m_man_ub.group(1) or m_man_ub.group(3))
                if _safe_is_dir(sibling):
                    return True
            for _, a_name, _ in _get_ubisoft_accounts_index():
                if a_name.lower() == man_ub_acc:
                    return True

    local_cmp = (
        decode_portable_path(loc_norm, game_library_roots=game_library_roots)
        if loc_norm.startswith("%")
        else loc_norm
    )
    dec_man = decode_portable_path(man_norm, game_library_roots=game_library_roots)
    if dec_man and _safe_is_dir(Path(dec_man)):
        dec_man_key = normalize_path_key(dec_man)
        if dec_man_key != normalize_path_key(local_cmp):
            # If the manifest/config entry is a non-custom GAME_DIR whose folder lies outside all
            # active game_library_roots configured on this PC (e.g. a migrated/foreign library),
            # allow cross-PC/library reconciliation instead of treating it as a duplicate active copy.
            if (
                manifest_source_type == SourceType.GAME_DIR.value
                and not manifest_is_custom
                and game_library_roots
            ):
                in_active_lib = False
                for lib in game_library_roots:
                    if not lib:
                        continue
                    lib_k = normalize_path_key(decode_portable_path(str(lib))).rstrip("\\/")
                    if lib_k and (dec_man_key == lib_k or dec_man_key.startswith(lib_k + os.sep)):
                        in_active_lib = True
                        break
                if not in_active_lib:
                    return False
            return True

    return False


def _exact_match_keys(raw_or_decoded_path: str, game_library_roots: Optional[List[str]] = None) -> List[str]:
    """Return exact (account-preserving) equivalence keys without collapsing different Steam/Bedrock accounts."""
    if not raw_or_decoded_path:
        return []
    keys: List[str] = []
    raw_scope = _extract_account_scope(raw_or_decoded_path)
    decoded = decode_portable_path(raw_or_decoded_path, game_library_roots=game_library_roots)
    dec_scope = _extract_account_scope(decoded) if decoded else None
    same_account = (raw_scope is None) or (dec_scope == raw_scope)

    candidates = [canonical_portable_key(raw_or_decoded_path)]
    if same_account and decoded:
        candidates.insert(0, normalize_path_key(decoded))
        candidates.append(canonical_portable_key(decoded))
    for k in candidates:
        if k and k not in keys:
            keys.append(k)
    return keys


def _extract_documents_rel_tail(path_str: str, roots: dict[str, Path]) -> Optional[str]:
    if not path_str:
        return None
    s = path_str.strip().replace("/", "\\")
    m_tok = _TOK_DOCS_RE.match(s)
    if m_tok:
        return m_tok.group(1).strip("\\") or None
    norm = os.path.normpath(s)
    m_raw = _RAW_USER_DOCS_RE.match(norm)
    if m_raw:
        return m_raw.group(1).strip("\\") or None
    norm_lower = os.path.normcase(norm)
    for base in (
        roots.get("DOCUMENTS"),
        (roots["USERPROFILE"] / "Documents") if roots.get("USERPROFILE") else None,
        (roots["ONEDRIVE"] / "Documents") if roots.get("ONEDRIVE") else None,
    ):
        if base is None:
            continue
        b_norm = os.path.normpath(str(base))
        b_lower = os.path.normcase(b_norm)
        if norm_lower.startswith(b_lower + os.sep):
            rel = norm[len(b_norm) + 1 :].strip("\\")
            if rel:
                return rel
    return None


def _cross_pc_match_keys(raw_or_decoded_path: str, game_library_roots: Optional[List[str]] = None) -> List[str]:
    """Generate ordered cross-PC equivalence keys for a save path (decoded, portable, game-dir tail, KFM docs_rel, and Bedrock fallback)."""
    if not raw_or_decoded_path:
        return []
    keys: List[str] = list(_exact_match_keys(raw_or_decoded_path, game_library_roots=game_library_roots))
    decoded = decode_portable_path(raw_or_decoded_path, game_library_roots=game_library_roots)
    for k in (
        normalize_path_key(decoded),
        canonical_portable_key(decoded),
    ):
        if k and k not in keys:
            keys.append(k)
    for p in (raw_or_decoded_path, decoded):
        sk = extract_steam_account_agnostic_key(p)
        if sk and sk not in keys:
            keys.append(sk)
    for p in (raw_or_decoded_path, decoded):
        uk = extract_ubisoft_account_agnostic_key(p)
        if uk and uk not in keys:
            keys.append(uk)
    for p in (raw_or_decoded_path, decoded):
        tail = extract_game_dir_relative_tail(p, game_library_roots=game_library_roots)
        if tail:
            tk = "gamedir_tail::" + os.path.normcase(os.path.normpath(tail))
            if tk not in keys:
                keys.append(tk)
    for p in (raw_or_decoded_path, decoded):
        bk = extract_bedrock_xuid_agnostic_key(p)
        if bk and bk not in keys:
            keys.append(bk)
    roots = get_windows_roots()
    up_docs = (roots["USERPROFILE"] / "Documents") if roots.get("USERPROFILE") else None
    od_docs = (roots["ONEDRIVE"] / "Documents") if roots.get("ONEDRIVE") else None
    for p in (raw_or_decoded_path, decoded):
        docs_rel = _extract_documents_rel_tail(p, roots)
        if docs_rel:
            both_targets_exist = (
                up_docs is not None
                and od_docs is not None
                and normalize_path_key(up_docs) != normalize_path_key(od_docs)
                and _safe_is_dir(up_docs / docs_rel)
                and _safe_is_dir(od_docs / docs_rel)
            )
            if not both_targets_exist:
                dk = "docs_rel::" + os.path.normcase(os.path.normpath(docs_rel))
                if dk not in keys:
                    keys.append(dk)
    return keys


def merge_entries(
    discovered: List[SaveEntry],
    config: BackupConfig,
    current_manifest: Optional[dict],
    snapshot_dir: Optional[Path] = None,
) -> List[SaveEntry]:
    """
    Merge disk-discovered entries, persisted config entries, and Corrente backup manifest
    across multiple PCs (reconciling different usernames, Steam drives, and game library roots).
    """
    merged_by_id: Dict[str, SaveEntry] = {}
    seen_keys: Dict[str, List[str]] = {}
    exact_seen_keys: Dict[str, List[str]] = {}
    seen_local_paths: set[str] = set()
    lib_roots = config.game_library_roots if config else None

    expanded_manifest, legacy_superseded_ids = expand_legacy_minecraft_manifest(
        current_manifest, snapshot_dir=snapshot_dir
    )

    manifest_by_id: Dict[str, dict] = {}
    manifest_key_to_ids: Dict[str, List[str]] = {}
    exact_manifest_key_to_ids: Dict[str, List[str]] = {}
    manifest_ts: Optional[str] = None
    manifest_machine: Optional[str] = None
    if expanded_manifest and isinstance(expanded_manifest.get("entries"), list):
        manifest_ts = str(expanded_manifest.get("timestamp", "")) or None
        manifest_machine = str(expanded_manifest.get("machine_id", "")) or None
        for item in expanded_manifest["entries"]:
            if not isinstance(item, dict):
                continue
            eid = str(item.get("entry_id") or "")
            if eid:
                manifest_by_id[eid] = item
                raw_sp = str(item.get("source_path") or "")
                for exk in _exact_match_keys(raw_sp, lib_roots):
                    exact_manifest_key_to_ids.setdefault(exk, [])
                    if eid not in exact_manifest_key_to_ids[exk]:
                        exact_manifest_key_to_ids[exk].append(eid)
                for mk in _cross_pc_match_keys(raw_sp, lib_roots):
                    manifest_key_to_ids.setdefault(mk, [])
                    if eid not in manifest_key_to_ids[mk]:
                        manifest_key_to_ids[mk].append(eid)

    config_key_to_ids: Dict[str, List[str]] = {}
    exact_config_key_to_ids: Dict[str, List[str]] = {}
    sorted_config_items = sorted(
        ((cid, citem) for cid, citem in (config.entries or {}).items() if isinstance(citem, dict)),
        key=lambda kv: bool(kv[1].get("ignored", False)),
    )
    for cid, citem in sorted_config_items:
        raw_cp = str(citem.get("source_path") or "")
        for exk in _exact_match_keys(raw_cp, lib_roots):
            exact_config_key_to_ids.setdefault(exk, [])
            if cid not in exact_config_key_to_ids[exk]:
                exact_config_key_to_ids[exk].append(cid)
        for ck in _cross_pc_match_keys(raw_cp, lib_roots):
            config_key_to_ids.setdefault(ck, [])
            if cid not in config_key_to_ids[ck]:
                config_key_to_ids[ck].append(cid)

    # Pre-reserve exact manifest/config ID matches so fuzzy cross-PC fallback keys (e.g. Steam/Bedrock multi-account)
    # on an earlier entry can never steal the exact ID belonging to another local entry in this batch.
    reserved_manifest_ids: Dict[str, str] = {}
    reserved_config_ids: Dict[str, str] = {}
    for entry in discovered:
        local_norm = normalize_path_key(entry.source_path) if entry.source_path else ""
        if not local_norm:
            continue
        exact_keys = _exact_match_keys(entry.source_path, lib_roots)
        if entry.entry_id in manifest_by_id:
            reserved_manifest_ids.setdefault(entry.entry_id, local_norm)
        for exk in exact_keys:
            for cand_id in exact_manifest_key_to_ids.get(exk, ()):
                reserved_manifest_ids.setdefault(cand_id, local_norm)
        if entry.entry_id in (config.entries or {}) and isinstance(config.entries.get(entry.entry_id), dict):
            reserved_config_ids.setdefault(entry.entry_id, local_norm)
        for exk in exact_keys:
            for cand_id in exact_config_key_to_ids.get(exk, ()):
                reserved_config_ids.setdefault(cand_id, local_norm)

    # Also pre-reserve existing custom entries from config.entries so an auto-discovered
    # duplicate portable copy on another drive can never hijack a local custom entry's ID ([A4]).
    for cid, citem in (config.entries or {}).items():
        if not isinstance(citem, dict) or not citem.get("is_custom"):
            continue
        raw_cp = str(citem.get("source_path") or "")
        if not raw_cp:
            continue
        dec_cp = decode_portable_path(raw_cp, game_library_roots=lib_roots)
        if not dec_cp or not _safe_is_dir(Path(dec_cp)):
            continue
        local_norm = normalize_path_key(dec_cp)
        exact_keys = _exact_match_keys(raw_cp, lib_roots)
        if cid in manifest_by_id:
            reserved_manifest_ids.setdefault(cid, local_norm)
        for exk in exact_keys:
            for cand_id in exact_manifest_key_to_ids.get(exk, ()):
                reserved_manifest_ids.setdefault(cand_id, local_norm)
        reserved_config_ids.setdefault(cid, local_norm)

    def _can_claim_manifest(cand_id: str, owner_norm: str, local_source: str) -> bool:
        if cand_id in merged_by_id:
            return False
        res_owner = reserved_manifest_ids.get(cand_id)
        if res_owner is not None and res_owner != owner_norm:
            return False
        m_obj = manifest_by_id.get(cand_id)
        c_match = (config.entries or {}).get(cand_id)
        m_is_custom = bool(isinstance(c_match, dict) and c_match.get("is_custom"))
        if m_obj is not None and has_distinct_local_account_conflict(
            local_source,
            str(m_obj.get("source_path") or ""),
            game_library_roots=lib_roots,
            manifest_source_type=str(m_obj.get("source_type") or ""),
            manifest_is_custom=m_is_custom,
        ):
            return False
        return True

    def _can_claim_config(cand_id: str, owner_norm: str, local_source: str) -> bool:
        if cand_id in merged_by_id:
            return False
        res_owner = reserved_config_ids.get(cand_id)
        if res_owner is not None and res_owner != owner_norm:
            return False
        c_obj = (config.entries or {}).get(cand_id)
        if isinstance(c_obj, dict) and has_distinct_local_account_conflict(
            local_source,
            str(c_obj.get("source_path") or ""),
            game_library_roots=lib_roots,
            manifest_source_type=str(c_obj.get("source_type") or ""),
            manifest_is_custom=bool(c_obj.get("is_custom", False)),
        ):
            return False
        return True

    claimed_config_ids: Set[str] = set()

    # 1. Start with disk-discovered entries, reconciling cross-PC entry_ids with manifest/config
    for entry in discovered:
        local_norm = normalize_path_key(entry.source_path) if entry.source_path else ""
        if local_norm and local_norm in seen_local_paths:
            continue
        entry_exact_keys = _exact_match_keys(entry.source_path, lib_roots)
        entry_keys = _cross_pc_match_keys(entry.source_path, lib_roots)

        # If this local path matches a manifest entry or config entry created on another PC,
        # adopt that entry_id so Corrente archives and selection state stay unified across PCs!
        if entry.entry_id not in manifest_by_id:
            adopted_mid = None
            for exk in entry_exact_keys:
                for cand_mid in exact_manifest_key_to_ids.get(exk, ()):
                    if _can_claim_manifest(cand_mid, local_norm, entry.source_path):
                        adopted_mid = cand_mid
                        break
                if adopted_mid:
                    break
            if adopted_mid is None:
                for ek in entry_keys:
                    for cand_mid in manifest_key_to_ids.get(ek, ()):
                        if _can_claim_manifest(cand_mid, local_norm, entry.source_path):
                            adopted_mid = cand_mid
                            break
                    if adopted_mid:
                        break
            if adopted_mid:
                entry.entry_id = adopted_mid
        if entry.entry_id not in config.entries and entry.entry_id not in manifest_by_id:
            adopted_cid = None
            for exk in entry_exact_keys:
                for cand_cid in exact_config_key_to_ids.get(exk, ()):
                    if cand_cid in claimed_config_ids:
                        continue
                    if _can_claim_config(cand_cid, local_norm, entry.source_path):
                        adopted_cid = cand_cid
                        break
                if adopted_cid:
                    break
            if adopted_cid is None:
                for ek in entry_keys:
                    for cand_cid in config_key_to_ids.get(ek, ()):
                        if cand_cid in claimed_config_ids:
                            continue
                        c_obj = (config.entries or {}).get(cand_cid)
                        if not isinstance(c_obj, dict):
                            continue
                        if c_obj.get("ignored") and _has_diff_account_scope(
                            entry.source_path, str(c_obj.get("source_path") or "")
                        ):
                            continue
                        if _can_claim_config(cand_cid, local_norm, entry.source_path):
                            adopted_cid = cand_cid
                            break
                    if adopted_cid:
                        break
            if adopted_cid:
                entry.entry_id = adopted_cid

        saved_cid: Optional[str] = None
        saved = config.entries.get(entry.entry_id)
        if isinstance(saved, dict):
            saved_cid = entry.entry_id
        else:
            saved = None
            for exk in entry_exact_keys:
                for alt_cid in exact_config_key_to_ids.get(exk, ()):
                    if alt_cid in claimed_config_ids:
                        continue
                    c_obj = config.entries.get(alt_cid)
                    if isinstance(c_obj, dict) and _can_claim_config(alt_cid, local_norm, entry.source_path):
                        saved = c_obj
                        saved_cid = alt_cid
                        break
                if saved is not None:
                    break
            if saved is None:
                for ek in entry_keys:
                    for alt_cid in config_key_to_ids.get(ek, ()):
                        if alt_cid in claimed_config_ids:
                            continue
                        c_obj = config.entries.get(alt_cid)
                        if not isinstance(c_obj, dict):
                            continue
                        if c_obj.get("ignored") and _has_diff_account_scope(
                            entry.source_path, str(c_obj.get("source_path") or "")
                        ):
                            continue
                        if _can_claim_config(alt_cid, local_norm, entry.source_path):
                            saved = c_obj
                            saved_cid = alt_cid
                            break
                    if saved is not None:
                        break
        if saved_cid:
            claimed_config_ids.add(saved_cid)

        if saved:
            if saved.get("ignored"):
                entry.ignored = True
            # If an older config had saved an unrecognized folder as an unchecked Candidate,
            # allow automatic promotion when newer discovery matched it to a real known/Steam game.
            was_unconfirmed_candidate = bool(saved.get("is_candidate")) and not bool(saved.get("selected"))
            if was_unconfirmed_candidate and not entry.is_candidate:
                pass
            else:
                entry.selected = bool(saved.get("selected", entry.selected))
            if saved.get("is_custom"):
                entry.is_custom = True
            if saved.get("name") and saved.get("is_custom"):
                entry.name = str(saved["name"])
            if entry.is_candidate and entry.selected:
                entry.status = EntryStatus.READY

        mitem = manifest_by_id.get(entry.entry_id)
        if mitem is None:
            for ek in entry_keys:
                for alt_mid in manifest_key_to_ids.get(ek, ()):
                    if alt_mid in manifest_by_id and _can_claim_manifest(alt_mid, local_norm, entry.source_path):
                        mitem = manifest_by_id[alt_mid]
                        entry.entry_id = alt_mid
                        break
                if mitem is not None:
                    break

        # On a PC without PC-1's config.json, auto-confirm heuristic candidates already in Corrente
        if mitem is not None and not saved and entry.is_candidate and not entry.selected:
            entry.selected = True
            entry.status = EntryStatus.READY

        _attach_manifest_metadata(entry, mitem, manifest_ts, manifest_machine)
        if entry.entry_id not in merged_by_id:
            merged_by_id[entry.entry_id] = entry
        if local_norm:
            seen_local_paths.add(local_norm)
        for exk in entry_exact_keys:
            exact_seen_keys.setdefault(exk, [])
            if entry.entry_id not in exact_seen_keys[exk]:
                exact_seen_keys[exk].append(entry.entry_id)
        for ek in entry_keys:
            seen_keys.setdefault(ek, [])
            if entry.entry_id not in seen_keys[ek]:
                seen_keys[ek].append(entry.entry_id)

    # Pre-reserve explicit account targets across BOTH remaining Step 2 config entries
    # and remaining Step 3 manifest entries so dict-order or cross-step remapping never lets
    # a foreign account (e.g. 20002) steal a local account's target path (e.g. 10001).
    reserved_targets: Dict[str, Set[str]] = {}
    for r_eid, r_mitem in manifest_by_id.items():
        if r_eid in merged_by_id:
            continue
        r_raw = str(r_mitem.get("source_path", ""))
        if not r_raw:
            continue
        r_exp = decode_portable_path(r_raw, game_library_roots=lib_roots, preserve_explicit_account=True)
        r_norm = normalize_path_key(r_exp) if r_exp else ""
        if r_norm:
            reserved_targets.setdefault(r_norm, set()).add(r_eid)

    for c_eid, c_saved in (config.entries or {}).items():
        if not isinstance(c_saved, dict) or c_eid in merged_by_id or c_eid in claimed_config_ids:
            continue
        c_raw = str(c_saved.get("source_path") or "")
        if not c_raw:
            continue
        c_dec = decode_portable_path(c_raw, game_library_roots=lib_roots)
        c_exact_keys = _exact_match_keys(c_raw, lib_roots)
        if any(hid in merged_by_id for k in c_exact_keys for hid in exact_seen_keys.get(k, ())):
            continue
        c_keys = _cross_pc_match_keys(c_raw, lib_roots)
        c_fuzzy_hit = False
        for k in c_keys:
            for fuzzy_hit in seen_keys.get(k, ()):
                if fuzzy_hit in merged_by_id:
                    hit_entry = merged_by_id[fuzzy_hit]
                    if (
                        c_eid not in manifest_by_id
                        and not _has_diff_account_scope(hit_entry.source_path, c_raw)
                        and not has_distinct_local_account_conflict(
                            hit_entry.source_path,
                            c_raw,
                            game_library_roots=lib_roots,
                            manifest_source_type=str(c_saved.get("source_type") or ""),
                            manifest_is_custom=bool(c_saved.get("is_custom", False)),
                        )
                    ):
                        c_fuzzy_hit = True
                        break
            if c_fuzzy_hit:
                break
        if c_fuzzy_hit:
            continue
        c_is_custom = bool(c_saved.get("is_custom", False))
        if c_eid in legacy_superseded_ids or (not c_is_custom and is_legacy_monolithic_minecraft_path(c_dec)):
            continue
        c_in_manifest = c_eid in manifest_by_id
        if not c_in_manifest:
            for sk in c_keys:
                for alt_mid in manifest_key_to_ids.get(sk, ()):
                    if alt_mid in manifest_by_id and alt_mid not in merged_by_id:
                        man_sp = str(manifest_by_id[alt_mid].get("source_path") or "")
                        if _has_diff_account_scope(c_raw, man_sp):
                            continue
                        if not has_distinct_local_account_conflict(
                            c_dec,
                            man_sp,
                            game_library_roots=lib_roots,
                            manifest_source_type=str(manifest_by_id[alt_mid].get("source_type") or ""),
                        ):
                            c_in_manifest = True
                            break
                if c_in_manifest:
                    break
        if not (c_is_custom or c_in_manifest):
            continue
        c_exp = decode_portable_path(c_raw, game_library_roots=lib_roots, preserve_explicit_account=True)
        c_norm = normalize_path_key(c_exp) if c_exp else ""
        if c_norm:
            reserved_targets.setdefault(c_norm, set()).add(c_eid)

    step2_raw_paths: Dict[str, str] = {}

    # 2. Bring in custom entries and config entries still present in Corrente/manifest.json
    for eid, saved in (config.entries or {}).items():
        if not isinstance(saved, dict) or eid in merged_by_id or eid in claimed_config_ids:
            continue
        raw_saved_path = str(saved.get("source_path") or "")
        if not raw_saved_path:
            continue
        decoded_saved_path = decode_portable_path(raw_saved_path, game_library_roots=lib_roots)
        saved_exact_keys = _exact_match_keys(raw_saved_path, lib_roots)
        saved_keys = _cross_pc_match_keys(raw_saved_path, lib_roots)
        exact_hit = next(
            (hid for k in saved_exact_keys for hid in exact_seen_keys.get(k, ()) if hid in merged_by_id),
            None,
        )
        if exact_hit is not None:
            continue
        fuzzy_matched = False
        for k in saved_keys:
            for fuzzy_hit in seen_keys.get(k, ()):
                if fuzzy_hit in merged_by_id:
                    hit_entry = merged_by_id[fuzzy_hit]
                    # Only consider already-seen via fuzzy key if this isn't a distinct account entry
                    if (
                        eid not in manifest_by_id
                        and not _has_diff_account_scope(hit_entry.source_path, raw_saved_path)
                        and not has_distinct_local_account_conflict(
                            hit_entry.source_path,
                            raw_saved_path,
                            game_library_roots=lib_roots,
                            manifest_source_type=str(saved.get("source_type") or ""),
                            manifest_is_custom=bool(saved.get("is_custom", False)),
                        )
                    ):
                        fuzzy_matched = True
                        break
            if fuzzy_matched:
                break
        if fuzzy_matched:
            continue

        is_custom = bool(saved.get("is_custom", False))
        if eid in legacy_superseded_ids or (not is_custom and is_legacy_monolithic_minecraft_path(decoded_saved_path)):
            continue
        orig_cid = eid
        mitem = manifest_by_id.get(eid)
        if mitem is None:
            for sk in saved_keys:
                for alt_mid in manifest_key_to_ids.get(sk, ()):
                    if alt_mid in manifest_by_id and alt_mid not in merged_by_id:
                        man_sp = str(manifest_by_id[alt_mid].get("source_path") or "")
                        if _has_diff_account_scope(raw_saved_path, man_sp):
                            continue
                        if not has_distinct_local_account_conflict(
                            decoded_saved_path,
                            man_sp,
                            game_library_roots=lib_roots,
                            manifest_source_type=str(manifest_by_id[alt_mid].get("source_type") or ""),
                        ):
                            mitem = manifest_by_id[alt_mid]
                            eid = alt_mid
                            break
                if mitem is not None:
                    break
        if eid in merged_by_id:
            continue
        in_manifest = mitem is not None

        # Never resurrect disappeared non-custom entries that are no longer in Corrente (prevents zombie MISSING errors)
        if not (is_custom or in_manifest):
            continue

        restored = SaveEntry.from_config_dict(saved)
        restored.entry_id = eid
        dec_saved_norm = normalize_path_key(decoded_saved_path) if decoded_saved_path else ""
        explicit_saved = decode_portable_path(
            raw_saved_path, game_library_roots=lib_roots, preserve_explicit_account=True
        )
        explicit_norm = normalize_path_key(explicit_saved) if explicit_saved else ""
        collides_other_target = bool(
            dec_saved_norm
            and dec_saved_norm != explicit_norm
            and (reserved_targets.get(dec_saved_norm, set()) - {eid, orig_cid})
        )
        used_local_norm = ""
        if dec_saved_norm and (dec_saved_norm in seen_local_paths or collides_other_target):
            if explicit_norm and explicit_norm not in seen_local_paths:
                restored.source_path = explicit_saved
                restored.exists = _safe_is_dir(Path(restored.source_path))
                used_local_norm = explicit_norm
            else:
                restored.source_path = raw_saved_path
                restored.exists = False
        else:
            restored.source_path = decoded_saved_path
            restored.exists = _safe_is_dir(Path(restored.source_path))
            used_local_norm = dec_saved_norm
        if not is_custom and not in_manifest and restored.exists:
            # Folder still exists on disk but is no longer emitted by discovery
            # (e.g. a studio parent folder that was split into per-game subfolders)
            continue
        if used_local_norm:
            seen_local_paths.add(used_local_norm)
        _attach_manifest_metadata(restored, mitem, manifest_ts, manifest_machine)

        if not restored.exists:
            if restored.in_current_backup:
                restored.status = EntryStatus.ARCHIVED_ONLY
                restored.sync_state = SyncState.BACKUP_ONLY
                if restored.backup_machine_id:
                    restored.status_detail = tr(
                        "engine.archived_auto_from",
                        pc=restored.backup_machine_id,
                        count=restored.backup_file_count or 0,
                    )
                else:
                    restored.status_detail = tr(
                        "engine.archived_auto",
                        count=restored.backup_file_count or 0,
                    )
            else:
                restored.status = EntryStatus.MISSING
                restored.status_detail = tr("engine.missing_dir")

        merged_by_id[eid] = restored
        step2_raw_paths[eid] = raw_saved_path
        for exk in saved_exact_keys:
            exact_seen_keys.setdefault(exk, [])
            if eid not in exact_seen_keys[exk]:
                exact_seen_keys[exk].append(eid)
        for sk in saved_keys:
            seen_keys.setdefault(sk, [])
            if eid not in seen_keys[sk]:
                seen_keys[sk].append(eid)

    # 3. Bring in any entries present in Corrente/manifest.json (e.g. from another PC or purged config.json)
    for eid, mitem in manifest_by_id.items():
        if eid in merged_by_id:
            continue
        raw_mpath = str(mitem.get("source_path", ""))
        source_path = decode_portable_path(raw_mpath, game_library_roots=lib_roots)
        m_exact_keys = _exact_match_keys(raw_mpath, lib_roots)
        m_keys = _cross_pc_match_keys(raw_mpath, lib_roots)
        absorbed = False
        cand_existing_ids: List[str] = []
        for k in m_exact_keys:
            for cid in exact_seen_keys.get(k, ()):
                if cid not in cand_existing_ids:
                    cand_existing_ids.append(cid)
        for k in m_keys:
            for cid in seen_keys.get(k, ()):
                if cid not in cand_existing_ids:
                    cand_existing_ids.append(cid)
        for matched_existing_id in cand_existing_ids:
            existing = merged_by_id.get(matched_existing_id)
            if existing is None:
                continue
            orig_raw_existing = step2_raw_paths.get(matched_existing_id, existing.source_path)
            # Never absorb a second distinct manifest entry (e.g. second Steam account / Bedrock XUID)
            # into an existing entry that is ALREADY linked to its own manifest item or belongs to another account!
            if (
                not existing.in_current_backup
                and not _has_diff_account_scope(existing.source_path, raw_mpath)
                and not _has_diff_account_scope(orig_raw_existing, raw_mpath)
                and not has_distinct_local_account_conflict(
                    existing.source_path, raw_mpath, game_library_roots=lib_roots
                )
                and not has_distinct_local_account_conflict(
                    orig_raw_existing, raw_mpath, game_library_roots=lib_roots
                )
            ):
                _attach_manifest_metadata(existing, mitem, manifest_ts, manifest_machine)
                absorbed = True
                break
        if absorbed:
            continue

        stype = SourceType.from_any(mitem.get("source_type"), default=SourceType.SYSTEM)

        dec_norm = normalize_path_key(source_path) if source_path else ""
        explicit_path = decode_portable_path(
            raw_mpath, game_library_roots=lib_roots, preserve_explicit_account=True
        )
        explicit_norm = normalize_path_key(explicit_path) if explicit_path else ""
        collides_other_target = bool(
            dec_norm and dec_norm != explicit_norm and (reserved_targets.get(dec_norm, set()) - {eid})
        )
        if dec_norm and (dec_norm in seen_local_paths or collides_other_target):
            if explicit_norm and explicit_norm not in seen_local_paths:
                source_path = explicit_path
                exists_now = bool(source_path and _safe_is_dir(Path(source_path)))
                seen_local_paths.add(explicit_norm)
            else:
                # Remapping collapsed onto an already-claimed local account folder:
                # keep raw portable path so this entry stays cleanly ARCHIVED_ONLY without aliasing the local folder.
                source_path = raw_mpath
                exists_now = False
        else:
            exists_now = bool(source_path and _safe_is_dir(Path(source_path)))
            if dec_norm:
                seen_local_paths.add(dec_norm)
        entry = SaveEntry(
            entry_id=eid,
            name=str(mitem.get("name", eid)),
            source_path=source_path,
            source_type=stype,
            root_label=str(mitem.get("root_label", "Backup")),
            selected=True,
            exists=exists_now,
            appid=str(mitem["appid"]) if mitem.get("appid") else None,
            status=EntryStatus.READY if exists_now else EntryStatus.ARCHIVED_ONLY,
        )
        _attach_manifest_metadata(entry, mitem, manifest_ts, manifest_machine)
        if not exists_now:
            entry.sync_state = SyncState.BACKUP_ONLY
            if entry.backup_machine_id:
                entry.status_detail = tr(
                    "engine.archived_auto_from",
                    pc=entry.backup_machine_id,
                    count=entry.backup_file_count or 0,
                )
            else:
                entry.status_detail = tr(
                    "engine.archived_auto",
                    count=entry.backup_file_count or 0,
                )
        merged_by_id[eid] = entry
        for exk in m_exact_keys:
            exact_seen_keys.setdefault(exk, [])
            if eid not in exact_seen_keys[exk]:
                exact_seen_keys[exk].append(eid)
        for mk in m_keys:
            seen_keys.setdefault(mk, [])
            if eid not in seen_keys[mk]:
                seen_keys[mk].append(eid)

    visible = [e for e in merged_by_id.values() if not e.ignored]
    visible.sort(
        key=lambda e: (
            bool(e.is_candidate and not e.selected),
            e.status == EntryStatus.ARCHIVED_ONLY,
            e.name.lower(),
        )
    )
    return visible


def _attach_manifest_metadata(
    entry: SaveEntry,
    mitem: Optional[dict],
    manifest_ts: Optional[str],
    manifest_machine: Optional[str] = None,
) -> None:
    if not mitem:
        if entry.exists:
            entry.sync_state = SyncState.LOCAL_ONLY
        return
    entry.in_current_backup = True
    vc = mitem.get("verified_count")
    fc = mitem.get("file_count")
    entry.backup_file_count = _safe_int(vc if vc is not None else fc, 0, min_v=0)
    entry.backup_uncompressed_bytes = _safe_int(mitem.get("uncompressed_bytes"), 0, min_v=0)
    entry.backup_compressed_bytes = _safe_int(mitem.get("compressed_bytes"), 0, min_v=0)
    entry.archived_zip_rel_path = str(mitem.get("zip_rel_path") or "") or None
    entry.archived_zip_subpath = str(mitem.get("zip_subpath") or "") or None
    entry.legacy_parent_entry_id = str(mitem.get("legacy_parent_entry_id") or "") or None
    entry.last_backup_timestamp = str(mitem.get("updated_at") or manifest_ts or "") or None
    entry.backup_machine_id = str(mitem.get("machine_id") or manifest_machine or "") or None
    mtime_ns = _safe_int(mitem.get("latest_mtime_ns"), 0, min_v=0)
    if mtime_ns <= 0:
        files_list = mitem.get("files")
        if isinstance(files_list, list) and files_list:
            mtime_ns = max((_safe_int(f.get("mtime_ns"), 0, min_v=0) for f in files_list if isinstance(f, dict)), default=0)
    entry.backup_latest_mtime_ns = mtime_ns if mtime_ns > 0 else None
