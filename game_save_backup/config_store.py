"""Configuration persistence, multi-PC portability, and merging with discovered/archived saves."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Dict, List, Optional

from .discovery import _safe_is_dir, normalize_path_key, suggest_default_game_roots
from .minecraft_utils import (
    expand_legacy_minecraft_manifest,
    is_legacy_monolithic_minecraft_path,
)
from .models import BackupConfig, EntryStatus, SaveEntry, SourceType, SyncState
from .path_utils import (
    canonical_portable_key,
    decode_portable_path,
    detect_onedrive_root,
    encode_portable_path,
    extract_bedrock_xuid_agnostic_key,
    extract_game_dir_relative_tail,
    extract_steam_account_agnostic_key,
    get_machine_id,
)
from .steam_resolver import SteamResolver


def default_destination_dir() -> str:
    od = detect_onedrive_root()
    if od is not None:
        return str(od / "Data" / "GameSavesBackup")
    user_profile = Path(os.environ.get("USERPROFILE", str(Path.home())))
    return str(user_profile / "Documents" / "GameSavesBackup")


class ConfigStore:
    """Loads, saves, exports, imports, and merges SaveEntry state across PCs."""

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path

    def load(self, steam_resolver: Optional[SteamResolver] = None) -> BackupConfig:
        machine_id = get_machine_id()
        if self.config_path.is_file():
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                overrides = dict(raw.get("machine_overrides") or {})
                pc_cfg = overrides.get(machine_id)

                if isinstance(pc_cfg, dict) and pc_cfg.get("destination_dir"):
                    dest_dir = decode_portable_path(str(pc_cfg["destination_dir"]))
                elif raw.get("destination_dir"):
                    dest_dir = decode_portable_path(str(raw["destination_dir"]))
                else:
                    dest_dir = default_destination_dir()

                if isinstance(pc_cfg, dict) and pc_cfg.get("game_library_roots") is not None:
                    raw_libs = list(pc_cfg["game_library_roots"])
                elif raw.get("game_library_roots") is not None and not overrides:
                    raw_libs = list(raw["game_library_roots"])
                elif raw.get("game_library_roots") is not None and machine_id in overrides:
                    raw_libs = list(raw["game_library_roots"])
                else:
                    # Brand-new PC opening shared config: auto-detect this PC's game roots cleanly!
                    raw_libs = suggest_default_game_roots(steam_resolver)

                lib_roots = [decode_portable_path(str(p)) for p in raw_libs if str(p).strip()]

                sync_baselines = (
                    dict(pc_cfg.get("sync_baselines") or {})
                    if isinstance(pc_cfg, dict) and isinstance(pc_cfg.get("sync_baselines"), dict)
                    else {}
                )

                return BackupConfig(
                    destination_dir=dest_dir,
                    heavy_warning_mb=max(10, int(raw.get("heavy_warning_mb", 500))),
                    compression_mode=str(raw.get("compression_mode", "deflate_max")),
                    keep_previous_count=max(1, min(10, int(raw.get("keep_previous_count", 2)))),
                    online_appid_lookup=bool(raw.get("online_appid_lookup", True)),
                    enable_heuristics=bool(raw.get("enable_heuristics", True)),
                    group_entries=bool(raw.get("group_entries", True)),
                    download_icons=bool(raw.get("download_icons", True)),
                    theme_mode=str(raw.get("theme_mode", "Dark")),
                    game_library_roots=lib_roots,
                    entries=dict(raw.get("entries") or {}),
                    machine_overrides=overrides,
                    sync_baselines=sync_baselines,
                )
            except Exception:
                pass

        return BackupConfig(
            destination_dir=default_destination_dir(),
            game_library_roots=suggest_default_game_roots(steam_resolver),
        )

    def save(self, config: BackupConfig, entries: Optional[List[SaveEntry]] = None) -> None:
        if entries is not None:
            active_ids = {e.entry_id for e in entries}
            for e in entries:
                prev_saved = config.entries.get(e.entry_id)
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
                        for old_id, old_d in config.entries.items()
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
            for cid, cdict in config.entries.items()
            if isinstance(cdict, dict)
            and not cdict.get("is_custom")
            and is_legacy_monolithic_minecraft_path(decode_portable_path(str(cdict.get("source_path", ""))))
        ]
        for cid in obsolete_cids:
            config.entries.pop(cid, None)

        machine_id = get_machine_id()
        encoded_dest = encode_portable_path(config.destination_dir)
        encoded_libs = [encode_portable_path(p) for p in config.game_library_roots]

        config.machine_overrides[machine_id] = {
            "destination_dir": encoded_dest,
            "game_library_roots": encoded_libs,
            "sync_baselines": dict(config.sync_baselines or {}),
        }

        payload = {
            "version": 2,
            "destination_dir": encoded_dest,
            "heavy_warning_mb": config.heavy_warning_mb,
            "compression_mode": config.compression_mode,
            "keep_previous_count": config.keep_previous_count,
            "online_appid_lookup": config.online_appid_lookup,
            "enable_heuristics": config.enable_heuristics,
            "group_entries": config.group_entries,
            "download_icons": config.download_icons,
            "theme_mode": config.theme_mode,
            "game_library_roots": encoded_libs,
            "entries": config.entries,
            "machine_overrides": config.machine_overrides,
        }
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.config_path)

    def export_to(self, target_file: Path, config: BackupConfig, entries: Optional[List[SaveEntry]] = None) -> None:
        self.save(config, entries)
        target_file.write_text(self.config_path.read_text(encoding="utf-8"), encoding="utf-8")

    def import_from(self, source_file: Path, steam_resolver: Optional[SteamResolver] = None) -> BackupConfig:
        raw = json.loads(source_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Il file selezionato non è una configurazione valida.")
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.config_path)
        return self.load(steam_resolver)


def load_manifest_if_exists(snapshot_dir: Path) -> Optional[dict]:
    manifest_path = snapshot_dir / "manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def compute_manifest_files_signature(files_list: Optional[list]) -> str:
    """Return deterministic SHA-256 fingerprint over a manifest entry's verified file records."""
    if not isinstance(files_list, list):
        return ""
    rows = []
    for f in files_list:
        if isinstance(f, dict) and "rel_path" in f:
            rows.append((str(f["rel_path"]), int(f.get("size", 0) or 0), str(f.get("sha256", ""))))
    rows.sort()
    h = hashlib.sha256()
    for rel, sz, sha in rows:
        h.update(f"{rel}|{sz}|{sha}\n".encode("utf-8", errors="replace"))
    return h.hexdigest()[:24]


def build_sync_baseline_entry(
    mitem: dict,
    local_mtime_ns: int,
    file_count: int,
    total_bytes: int,
) -> dict:
    """Build compact per-PC alignment baseline record for two-sided conflict detection."""
    return {
        "backup_sig": compute_manifest_files_signature(mitem.get("files")),
        "local_mtime_ns": int(local_mtime_ns or 0),
        "local_file_count": int(file_count or 0),
        "local_total_bytes": int(total_bytes or 0),
        "updated_at": str(mitem.get("updated_at") or ""),
        "machine_id": str(mitem.get("machine_id") or ""),
    }


def _cross_pc_match_keys(raw_or_decoded_path: str, game_library_roots: Optional[List[str]] = None) -> List[str]:
    """Generate ordered cross-PC equivalence keys for a save path (decoded, portable, game-dir tail, and Bedrock fallback)."""
    if not raw_or_decoded_path:
        return []
    keys: List[str] = []
    decoded = decode_portable_path(raw_or_decoded_path, game_library_roots=game_library_roots)
    for k in (
        normalize_path_key(decoded),
        canonical_portable_key(raw_or_decoded_path),
        canonical_portable_key(decoded),
    ):
        if k and k not in keys:
            keys.append(k)
    for p in (raw_or_decoded_path, decoded):
        sk = extract_steam_account_agnostic_key(p)
        if sk and sk not in keys:
            keys.append(sk)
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
    seen_keys: Dict[str, str] = {}
    seen_local_paths: set[str] = set()
    lib_roots = config.game_library_roots if config else None

    expanded_manifest, legacy_superseded_ids = expand_legacy_minecraft_manifest(
        current_manifest, snapshot_dir=snapshot_dir
    )

    manifest_by_id: Dict[str, dict] = {}
    manifest_key_to_id: Dict[str, str] = {}
    manifest_ts: Optional[str] = None
    manifest_machine: Optional[str] = None
    if expanded_manifest:
        manifest_ts = str(expanded_manifest.get("timestamp", "")) or None
        manifest_machine = str(expanded_manifest.get("machine_id", "")) or None
        for item in expanded_manifest.get("entries", []):
            eid = str(item.get("entry_id", ""))
            if eid:
                manifest_by_id[eid] = item
                for mk in _cross_pc_match_keys(str(item.get("source_path", "")), lib_roots):
                    manifest_key_to_id.setdefault(mk, eid)

    config_key_to_id: Dict[str, str] = {}
    for cid, citem in (config.entries or {}).items():
        if isinstance(citem, dict):
            for ck in _cross_pc_match_keys(str(citem.get("source_path", "")), lib_roots):
                config_key_to_id.setdefault(ck, cid)

    # 1. Start with disk-discovered entries, reconciling cross-PC entry_ids with manifest/config
    for entry in discovered:
        local_norm = normalize_path_key(entry.source_path) if entry.source_path else ""
        if local_norm and local_norm in seen_local_paths:
            continue
        entry_keys = _cross_pc_match_keys(entry.source_path, lib_roots)

        # If this local path matches a manifest entry or config entry created on another PC,
        # adopt that entry_id so Corrente archives and selection state stay unified across PCs!
        if entry.entry_id not in manifest_by_id:
            for ek in entry_keys:
                if ek in manifest_key_to_id and manifest_key_to_id[ek] not in merged_by_id:
                    entry.entry_id = manifest_key_to_id[ek]
                    break
        if entry.entry_id not in config.entries and entry.entry_id not in manifest_by_id:
            for ek in entry_keys:
                if ek in config_key_to_id and config_key_to_id[ek] not in merged_by_id:
                    entry.entry_id = config_key_to_id[ek]
                    break

        saved = config.entries.get(entry.entry_id)
        if not saved:
            for ek in entry_keys:
                alt_cid = config_key_to_id.get(ek)
                if alt_cid and alt_cid in config.entries and alt_cid not in merged_by_id:
                    saved = config.entries[alt_cid]
                    break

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
                alt_mid = manifest_key_to_id.get(ek)
                if alt_mid and alt_mid in manifest_by_id and alt_mid not in merged_by_id:
                    mitem = manifest_by_id[alt_mid]
                    entry.entry_id = alt_mid
                    break

        # On a PC without PC-1's config.json, auto-confirm heuristic candidates already in Corrente
        if mitem is not None and not saved and entry.is_candidate and not entry.selected:
            entry.selected = True
            entry.status = EntryStatus.READY

        _attach_manifest_metadata(entry, mitem, manifest_ts, manifest_machine)
        merged_by_id[entry.entry_id] = entry
        if local_norm:
            seen_local_paths.add(local_norm)
        for ek in entry_keys:
            seen_keys.setdefault(ek, entry.entry_id)

    # 2. Bring in custom entries (and previously selected entries whose folder disappeared)
    for eid, saved in config.entries.items():
        if eid in merged_by_id:
            continue
        raw_saved_path = str(saved.get("source_path", ""))
        decoded_saved_path = decode_portable_path(raw_saved_path, game_library_roots=lib_roots)
        saved_keys = _cross_pc_match_keys(raw_saved_path, lib_roots)
        if any(k in seen_keys for k in saved_keys):
            continue

        is_custom = bool(saved.get("is_custom", False))
        if eid in legacy_superseded_ids or (not is_custom and is_legacy_monolithic_minecraft_path(decoded_saved_path)):
            continue
        was_selected = bool(saved.get("selected", False))
        is_ignored = bool(saved.get("ignored", False))
        mitem = manifest_by_id.get(eid)
        if mitem is None:
            for sk in saved_keys:
                alt_mid = manifest_key_to_id.get(sk)
                if alt_mid and alt_mid in manifest_by_id:
                    mitem = manifest_by_id[alt_mid]
                    eid = alt_mid
                    break
        if eid in merged_by_id:
            continue
        in_manifest = mitem is not None

        if not (is_custom or in_manifest or (was_selected and not is_ignored)):
            continue

        restored = SaveEntry.from_config_dict(saved)
        restored.entry_id = eid
        restored.source_path = decoded_saved_path
        restored.exists = _safe_is_dir(Path(restored.source_path))
        if not is_custom and not in_manifest and restored.exists:
            # Folder still exists on disk but is no longer emitted by discovery
            # (e.g. a studio parent folder that was split into per-game subfolders)
            continue
        _attach_manifest_metadata(restored, mitem, manifest_ts, manifest_machine)

        if not restored.exists:
            if restored.in_current_backup:
                restored.status = EntryStatus.ARCHIVED_ONLY
                restored.sync_state = SyncState.BACKUP_ONLY
                src_pc = f" da {restored.backup_machine_id}" if restored.backup_machine_id else ""
                restored.status_detail = (
                    f"Solo in backup{src_pc} • conservato automaticamente ({restored.backup_file_count or 0} file)"
                )
            else:
                restored.status = EntryStatus.MISSING
                restored.status_detail = "Cartella non trovata su questo PC"

        merged_by_id[eid] = restored
        for sk in saved_keys:
            seen_keys[sk] = eid

    # 3. Bring in any entries present in Corrente/manifest.json (e.g. from another PC or purged config.json)
    for eid, mitem in manifest_by_id.items():
        if eid in merged_by_id:
            continue
        raw_mpath = str(mitem.get("source_path", ""))
        source_path = decode_portable_path(raw_mpath, game_library_roots=lib_roots)
        m_keys = _cross_pc_match_keys(raw_mpath, lib_roots)
        matched_existing_id = next((seen_keys[k] for k in m_keys if k in seen_keys), None)
        if matched_existing_id is not None and matched_existing_id in merged_by_id:
            existing = merged_by_id[matched_existing_id]
            _attach_manifest_metadata(existing, mitem, manifest_ts, manifest_machine)
            continue

        try:
            stype = SourceType(str(mitem.get("source_type", SourceType.SYSTEM.value)))
        except ValueError:
            stype = SourceType.SYSTEM

        exists_now = bool(source_path and _safe_is_dir(Path(source_path)))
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
            src_pc = f" da {entry.backup_machine_id}" if entry.backup_machine_id else ""
            entry.status_detail = (
                f"Solo in backup{src_pc} • conservato automaticamente ({entry.backup_file_count or 0} file)"
            )
        merged_by_id[eid] = entry
        for mk in m_keys:
            seen_keys[mk] = eid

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
    entry.backup_file_count = int(mitem.get("verified_count", mitem.get("file_count", 0)))
    entry.backup_uncompressed_bytes = int(mitem.get("uncompressed_bytes", 0))
    entry.backup_compressed_bytes = int(mitem.get("compressed_bytes", 0))
    entry.archived_zip_rel_path = str(mitem.get("zip_rel_path", "")) or None
    entry.archived_zip_subpath = str(mitem.get("zip_subpath", "") or "") or None
    entry.legacy_parent_entry_id = str(mitem.get("legacy_parent_entry_id", "") or "") or None
    entry.last_backup_timestamp = str(mitem.get("updated_at") or manifest_ts or "") or None
    entry.backup_machine_id = str(mitem.get("machine_id") or manifest_machine or "") or None
    mtime_ns = int(mitem.get("latest_mtime_ns", 0) or 0)
    if mtime_ns <= 0:
        files_list = mitem.get("files")
        if isinstance(files_list, list) and files_list:
            mtime_ns = max((int(f.get("mtime_ns", 0) or 0) for f in files_list if isinstance(f, dict)), default=0)
    entry.backup_latest_mtime_ns = mtime_ns if mtime_ns > 0 else None
