"""Guided restore engine with zip-slip protection, optional safety copy, and SHA-256 verification."""

from __future__ import annotations

import datetime
import os
import shutil
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from .backup_engine import (
    CHUNK_SIZE,
    CURRENT_DIR_NAME,
    make_zip_rel_path,
    sanitize_filename,
    sha256_file,
    verify_zip_against_records,
)
from .config_store import (
    _cross_pc_match_keys,
    _exact_match_keys,
    has_distinct_local_account_conflict,
    load_manifest_if_exists,
)
from .discovery import make_entry_id, normalize_path_key
from .minecraft_utils import (
    expand_legacy_minecraft_manifest,
    is_ignored_temp_or_safety_dir,
    is_minecraft_world_parent,
)
from .models import EntryStatus, GameBackupResult, SaveEntry, SourceType, SyncState, VerifiedFileRecord
from .path_utils import (
    decode_portable_path,
    get_machine_id,
    get_windows_roots,
    is_reparse_or_link,
    make_copytree_ignore,
)


@dataclass
class SnapshotInfo:
    slot_name: str
    slot_dir: Path
    timestamp: str
    compression_mode: str
    entries: List[dict]
    total_compressed_bytes: int
    total_uncompressed_bytes: int


@dataclass
class RestoreItemResult:
    entry_id: str
    name: str
    target_path: str
    success: bool
    restored_files: int = 0
    verified_files: int = 0
    safety_backup_path: Optional[str] = None
    errors: List[str] = field(default_factory=list)
    cancelled: bool = False


def _wait_or_check_cancel(
    cancel_event: Optional[threading.Event],
    pause_event: Optional[threading.Event],
) -> bool:
    """Block while pause_event is set; return True if cancel_event is set."""
    if cancel_event is not None and cancel_event.is_set():
        return True
    while pause_event is not None and pause_event.is_set():
        if cancel_event is not None and cancel_event.is_set():
            return True
        time.sleep(0.06)
    return bool(cancel_event is not None and cancel_event.is_set())


def _cleanup_temp_restore_files(root_dir: Path) -> None:
    """Remove leftover atomic temporary files created during an interrupted restore/sync."""
    if not root_dir.is_dir():
        return
    stack = [root_dir]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for de in it:
                    try:
                        if is_reparse_or_link(de):
                            continue
                        if de.is_dir(follow_symlinks=False):
                            stack.append(Path(de.path))
                        elif de.is_file(follow_symlinks=False) and de.name.startswith(".__gsv_tmp__"):
                            os.unlink(de.path)
                    except OSError:
                        pass
        except OSError:
            pass


def _is_valid_original_restore_target(orig_source: str) -> Tuple[bool, str]:
    """Validate that an original-path restore target is non-empty, absolute, and not a drive or OS root."""
    s = (orig_source or "").strip()
    if not s or s in (".", ".."):
        return False, "Percorso di destinazione vuoto o relativo nel manifest."
    p = Path(os.path.normpath(s))
    if not p.is_absolute():
        return False, f"Percorso di destinazione non assoluto bloccato: '{s}'."
    try:
        resolved = p.resolve()
    except OSError:
        resolved = Path(os.path.abspath(str(p)))
    if resolved.parent == resolved:
        return False, f"Ripristino sulla radice di un'unità bloccato per sicurezza: '{resolved}'."

    norm_res = os.path.normcase(os.path.normpath(str(resolved)))
    roots = get_windows_roots()
    forbidden = {os.path.normcase(os.path.normpath(str(v))) for v in roots.values()}
    for env_k in ("WINDIR", "SystemRoot", "ProgramData"):
        ev = os.environ.get(env_k, "").strip()
        if ev:
            forbidden.add(os.path.normcase(os.path.normpath(ev)))
    if norm_res in forbidden:
        return False, f"Ripristino su cartella di sistema bloccato per sicurezza: '{resolved}'."
    return True, ""


def _prune_orphaned_target_files(
    target_dir: Path,
    restored_rel_norm: set[str],
    *,
    allow_full_prune: bool,
) -> None:
    """Remove leftover LevelDB/SQLite/chunk files in target_dir not present in the restored snapshot."""
    if not target_dir.is_dir():
        return
    is_mc_world = (
        is_minecraft_world_parent(target_dir.parent)
        or (target_dir / "level.dat").is_file()
        or (target_dir / "levelname.txt").is_file()
    )

    extra_files: List[Tuple[Path, bool]] = []
    real_subdirs: List[Path] = []
    has_executables = False
    stack = [target_dir]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for de in it:
                    if is_reparse_or_link(de):
                        continue
                    if de.is_dir(follow_symlinks=False):
                        if is_ignored_temp_or_safety_dir(de.name):
                            continue
                        sub_p = Path(de.path)
                        real_subdirs.append(sub_p)
                        stack.append(sub_p)
                    elif de.is_file(follow_symlinks=False):
                        if de.name.startswith(".__gsv_tmp__"):
                            continue
                        fname_low = de.name.lower()
                        ext_low = Path(fname_low).suffix
                        if ext_low in (".exe", ".dll", ".sys", ".msi"):
                            has_executables = True
                        rel_norm = os.path.normcase(os.path.relpath(de.path, target_dir).replace("\\", "/"))
                        if rel_norm in restored_rel_norm:
                            continue
                        is_volatile_db = (
                            fname_low in ("current", "lock", "session.lock")
                            or fname_low.startswith("manifest-")
                            or ext_low in (".ldb", ".log")
                            or fname_low.endswith(("-wal", "-shm", "-journal"))
                        )
                        extra_files.append((Path(de.path), is_volatile_db))
        except OSError:
            continue

    prune_all = allow_full_prune and (is_mc_world or not has_executables)
    for fpath, is_volatile_db in extra_files:
        if prune_all or is_volatile_db:
            try:
                fpath.unlink(missing_ok=True)
            except OSError:
                pass

    if prune_all and real_subdirs:
        for p_root in sorted(real_subdirs, key=lambda p: len(p.parts), reverse=True):
            if p_root == target_dir or is_ignored_temp_or_safety_dir(p_root.name) or is_reparse_or_link(p_root):
                continue
            try:
                with os.scandir(p_root) as sub_it:
                    is_empty = not any(sub_it)
                if is_empty:
                    p_root.rmdir()
            except OSError:
                pass


def list_available_snapshots(destination_root: Path) -> List[SnapshotInfo]:
    snapshots: List[SnapshotInfo] = []
    slot_names = [CURRENT_DIR_NAME] + [f"Precedente_{i}" for i in range(1, 11)]
    for slot in slot_names:
        slot_dir = destination_root / slot
        manifest = load_manifest_if_exists(slot_dir)
        if not manifest:
            continue
        manifest, _ = expand_legacy_minecraft_manifest(manifest, snapshot_dir=slot_dir)
        raw_entries = manifest.get("entries")
        clean_entries = [e for e in raw_entries if isinstance(e, dict)] if isinstance(raw_entries, list) else []
        snapshots.append(
            SnapshotInfo(
                slot_name=slot,
                slot_dir=slot_dir,
                timestamp=str(manifest.get("timestamp") or "Data sconosciuta"),
                compression_mode=str(manifest.get("compression_mode") or "deflate_max"),
                entries=clean_entries,
                total_compressed_bytes=int(manifest.get("total_compressed_bytes") or 0),
                total_uncompressed_bytes=int(manifest.get("total_uncompressed_bytes") or 0),
            )
        )
    return snapshots


def restore_snapshot_entries(
    snapshot: SnapshotInfo,
    selected_items: List[dict],
    *,
    custom_target_root: Optional[Path] = None,
    create_safety_backup: bool = True,
    game_library_roots: Optional[List[str]] = None,
    target_path_overrides: Optional[Dict[str, str]] = None,
    cancel_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
    on_progress: Optional[Callable[[float, str], None]] = None,
) -> List[RestoreItemResult]:
    """Extract selected games from snapshot and verify every restored file with SHA-256."""
    results: List[RestoreItemResult] = []
    total = max(1, len(selected_items))
    item_weights = [max(4096, int(it.get("uncompressed_bytes", 0) or 0)) for it in selected_items]
    total_work_bytes = max(1, sum(item_weights))
    done_work_bytes = 0
    ts_tag = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    last_prog_ts = 0.0

    for idx, item in enumerate(selected_items, start=1):
        item_weight = item_weights[idx - 1]
        if _wait_or_check_cancel(cancel_event, pause_event):
            eid_c = str(item.get("entry_id", ""))
            name_c = str(item.get("name", eid_c))
            results.append(
                RestoreItemResult(
                    entry_id=eid_c,
                    name=name_c,
                    target_path="",
                    success=False,
                    errors=["Interrotto dall'utente"],
                    cancelled=True,
                )
            )
            break

        eid = str(item.get("entry_id") or "")
        name = str(item.get("name") or eid)
        zip_rel = str(item.get("zip_rel_path") or "")
        zip_subpath = str(item.get("zip_subpath") or "").strip("/").replace("\\", "/")
        sub_prefix = f"{zip_subpath}/" if zip_subpath else ""
        raw_source = str(item.get("source_path") or "")
        per_item_override = item.get("_gsv_target_override")
        if isinstance(per_item_override, str) and per_item_override.strip():
            orig_source = per_item_override
        elif target_path_overrides and eid in target_path_overrides:
            orig_source = target_path_overrides[eid]
        else:
            orig_source = decode_portable_path(raw_source, game_library_roots=game_library_roots)

        if custom_target_root is not None:
            target_dir = custom_target_root / sanitize_filename(name, eid)
        else:
            ok_target, target_err = _is_valid_original_restore_target(orig_source)
            if not ok_target:
                results.append(
                    RestoreItemResult(
                        entry_id=eid,
                        name=name,
                        target_path=str(orig_source),
                        success=False,
                        errors=[target_err],
                    )
                )
                done_work_bytes += item_weight
                continue
            target_dir = Path(orig_source)

        if on_progress:
            on_progress(
                done_work_bytes / total_work_bytes,
                f"[{idx}/{total}] Preparazione e verifica {name}...",
            )

        zip_path = snapshot.slot_dir / zip_rel
        if not zip_rel or not zip_path.is_file():
            results.append(
                RestoreItemResult(
                    entry_id=eid,
                    name=name,
                    target_path=str(target_dir),
                    success=False,
                    errors=[f"Archivio non trovato: {zip_path}"],
                )
            )
            done_work_bytes += item_weight
            continue

        raw_files = item.get("files")
        expected_records = [
            VerifiedFileRecord.from_dict(f)
            for f in (raw_files if isinstance(raw_files, list) else [])
            if isinstance(f, dict) and f.get("rel_path")
        ]
        expected_map: Dict[str, VerifiedFileRecord] = {r.rel_path: r for r in expected_records}

        # Clean up any stale temporary extraction files left by an abrupt prior exit
        _cleanup_temp_restore_files(target_dir)

        safety_path_str: Optional[str] = None
        if create_safety_backup and target_dir.is_dir():
            try:
                with os.scandir(target_dir) as it:
                    has_any = any(it)
            except OSError:
                has_any = False
            if has_any:
                safety_dir: Optional[Path] = None
                try:
                    if is_minecraft_world_parent(target_dir.parent):
                        safety_parent = target_dir.parent.parent / ".pre_restore_saves"
                        safety_parent.mkdir(parents=True, exist_ok=True)
                    else:
                        safety_parent = target_dir.parent
                    base_safety_name = f"{target_dir.name}.pre_restore_{ts_tag}"
                    safety_dir = safety_parent / base_safety_name
                    suffix_idx = 1
                    while safety_dir.exists():
                        safety_dir = safety_parent / f"{base_safety_name}_{suffix_idx}"
                        suffix_idx += 1
                    shutil.copytree(
                        target_dir,
                        safety_dir,
                        ignore=make_copytree_ignore(".__gsv_tmp__*"),
                        ignore_dangling_symlinks=True,
                    )
                    safety_path_str = str(safety_dir)
                except (OSError, shutil.Error) as exc:
                    if safety_dir is not None and safety_dir.exists():
                        shutil.rmtree(safety_dir, ignore_errors=True)
                    results.append(
                        RestoreItemResult(
                            entry_id=eid,
                            name=name,
                            target_path=str(target_dir),
                            success=False,
                            errors=[f"Impossibile creare copia di sicurezza in '{safety_dir or target_dir.parent}': {exc}"],
                        )
                    )
                    done_work_bytes += item_weight
                    continue

        errors: List[str] = []
        restored_files = 0
        verified_files = 0
        restored_rel_norm: set[str] = set()
        was_cancelled = False

        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            resolved_target = target_dir.resolve()

            with zipfile.ZipFile(zip_path, "r") as zf:
                bad_crc = None if sub_prefix else zf.testzip()
                if bad_crc is not None:
                    errors.append(f"CRC corrotto nell'archivio per '{bad_crc}'")
                else:
                    file_infos = [
                        i
                        for i in zf.infolist()
                        if not i.is_dir()
                        and (not sub_prefix or i.filename.replace("\\", "/").startswith(sub_prefix))
                    ]
                    entry_total_uncomp = max(1, sum(max(1, i.file_size) for i in file_infos))
                    entry_done_uncomp = 0
                    total_files_in_entry = max(1, len(file_infos))

                    for f_idx, info in enumerate(file_infos, start=1):
                        if _wait_or_check_cancel(cancel_event, pause_event):
                            was_cancelled = True
                            errors.append("Interrotto dall'utente")
                            break
                        raw_fn = info.filename.replace("\\", "/")
                        rel_norm = raw_fn[len(sub_prefix) :] if sub_prefix else raw_fn
                        if not rel_norm:
                            continue
                        dest_file = (resolved_target / rel_norm).resolve()
                        # Zip-slip guard
                        if resolved_target != dest_file and resolved_target not in dest_file.parents:
                            errors.append(f"Percorso non sicuro nell'archivio bloccato: {info.filename}")
                            continue

                        dest_file.parent.mkdir(parents=True, exist_ok=True)
                        tmp_dest = dest_file.with_name(f".__gsv_tmp__{dest_file.name}")
                        aborted_mid_file = False
                        try:
                            with zf.open(info, "r") as src_s, open(tmp_dest, "wb") as dst_f:
                                chunk_cnt = 0
                                while True:
                                    if (chunk_cnt & 3) == 0 and _wait_or_check_cancel(cancel_event, pause_event):
                                        aborted_mid_file = True
                                        break
                                    chunk = src_s.read(CHUNK_SIZE)
                                    if not chunk:
                                        break
                                    dst_f.write(chunk)
                                    entry_done_uncomp += len(chunk)
                                    chunk_cnt += 1
                                    if on_progress:
                                        now_t = time.monotonic()
                                        if (now_t - last_prog_ts) >= 0.06:
                                            last_prog_ts = now_t
                                            sub_frac = min(0.98, entry_done_uncomp / entry_total_uncomp)
                                            overall_frac = (done_work_bytes + item_weight * sub_frac) / total_work_bytes
                                            on_progress(
                                                overall_frac,
                                                f"[{idx}/{total}] Estrazione {name} ({f_idx}/{total_files_in_entry})...",
                                            )
                            if aborted_mid_file:
                                tmp_dest.unlink(missing_ok=True)
                                was_cancelled = True
                                errors.append("Interrotto dall'utente")
                                break
                            os.replace(tmp_dest, dest_file)
                        finally:
                            if tmp_dest.exists():
                                try:
                                    tmp_dest.unlink()
                                except OSError:
                                    pass

                        if info.file_size == 0:
                            entry_done_uncomp += 1
                        restored_files += 1
                        restored_rel_norm.add(os.path.normcase(rel_norm))

                        # Verify restored file on disk against manifest SHA-256
                        rec = expected_map.get(rel_norm)
                        if rec is not None:
                            if rec.mtime_ns and rec.mtime_ns > 0:
                                try:
                                    os.utime(dest_file, ns=(rec.mtime_ns, rec.mtime_ns))
                                except OSError:
                                    pass
                            actual_size = dest_file.stat().st_size
                            actual_hash = sha256_file(dest_file)
                            if actual_size != rec.size:
                                errors.append(
                                    f"Verifica post-ripristino fallita (dimensione) per '{rel_norm}'"
                                )
                            elif actual_hash != rec.sha256:
                                errors.append(
                                    f"Verifica post-ripristino fallita (SHA-256) per '{rel_norm}'"
                                )
                            else:
                                verified_files += 1
                        else:
                            verified_files += 1
        except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
            errors.append(f"Errore durante il ripristino: {exc}")

        if expected_map and verified_files != len(expected_map) and not errors:
            errors.append(
                f"Ripristinati {verified_files}/{len(expected_map)} file rispetto al manifest."
            )

        if not errors and not was_cancelled and restored_rel_norm:
            has_item_warnings = bool(item.get("warnings"))
            _prune_orphaned_target_files(
                target_dir,
                restored_rel_norm,
                allow_full_prune=(custom_target_root is None and not has_item_warnings),
            )

        done_work_bytes += item_weight
        results.append(
            RestoreItemResult(
                entry_id=eid,
                name=name,
                target_path=str(target_dir),
                success=len(errors) == 0 and not was_cancelled,
                restored_files=restored_files,
                verified_files=verified_files,
                safety_backup_path=safety_path_str,
                errors=errors,
                cancelled=was_cancelled,
            )
        )
        if on_progress:
            msg_done = (
                f"Interrotto su: {name}"
                if was_cancelled
                else f"[{idx}/{total}] Ripristinato e verificato: {name}"
            )
            on_progress(done_work_bytes / total_work_bytes, msg_done)
        if was_cancelled:
            break

    return results


def sync_pull_entries_from_current(
    destination_root: Path,
    entries_to_pull: List[SaveEntry],
    *,
    create_safety_backup: bool = True,
    game_library_roots: Optional[List[str]] = None,
    cancel_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
    on_progress: Optional[Callable[[float, str], None]] = None,
) -> List[RestoreItemResult]:
    """
    Pull (extract & verify SHA-256) specific SaveEntry items from Corrente onto the current PC,
    mapping each entry directly to its resolved local source_path on this PC.
    """
    current_dir = Path(destination_root) / CURRENT_DIR_NAME
    manifest = load_manifest_if_exists(current_dir)
    if not manifest:
        return [
            RestoreItemResult(
                entry_id=e.entry_id,
                name=e.name,
                target_path=e.source_path,
                success=False,
                errors=["Impossibile leggere il manifest di backup 'Corrente' (assente o temporaneamente bloccato)."],
            )
            for e in entries_to_pull
        ]
    manifest, _ = expand_legacy_minecraft_manifest(manifest, snapshot_dir=current_dir)

    raw_entries = manifest.get("entries")
    clean_entries = [i for i in raw_entries if isinstance(i, dict)] if isinstance(raw_entries, list) else []
    snap = SnapshotInfo(
        slot_name=CURRENT_DIR_NAME,
        slot_dir=current_dir,
        timestamp=str(manifest.get("timestamp") or ""),
        compression_mode=str(manifest.get("compression_mode") or "deflate_max"),
        entries=clean_entries,
        total_compressed_bytes=int(manifest.get("total_compressed_bytes") or 0),
        total_uncompressed_bytes=int(manifest.get("total_uncompressed_bytes") or 0),
    )

    by_id: Dict[str, dict] = {}
    by_exact_key: Dict[str, dict] = {}
    by_key_items: Dict[str, List[dict]] = {}
    for item in snap.entries:
        eid = str(item.get("entry_id") or "")
        if eid:
            by_id[eid] = item
            raw_sp = str(item.get("source_path") or "")
            for exk in _exact_match_keys(raw_sp, game_library_roots):
                by_exact_key.setdefault(exk, item)
            for mk in _cross_pc_match_keys(raw_sp, game_library_roots):
                bucket = by_key_items.setdefault(mk, [])
                if item not in bucket:
                    bucket.append(item)

    # Pre-reserve exact manifest IDs among entries_to_pull so fuzzy matching cannot hijack another account's item
    reserved_ids: Dict[str, str] = {}
    for e in entries_to_pull:
        owner_tag = normalize_path_key(e.source_path) if e.source_path else e.entry_id
        if e.entry_id in by_id:
            reserved_ids.setdefault(e.entry_id, owner_tag)
        elif e.source_path:
            for exk in _exact_match_keys(e.source_path, game_library_roots):
                if exk in by_exact_key:
                    mid = str(by_exact_key[exk].get("entry_id") or "")
                    if mid:
                        reserved_ids.setdefault(mid, owner_tag)
                    break

    selected_manifest_items: List[dict] = []
    missing_results: List[RestoreItemResult] = []
    for e in entries_to_pull:
        owner_tag = normalize_path_key(e.source_path) if e.source_path else e.entry_id
        mitem = by_id.get(e.entry_id)
        if mitem is None and e.source_path:
            for exk in _exact_match_keys(e.source_path, game_library_roots):
                if exk in by_exact_key:
                    mitem = by_exact_key[exk]
                    break
        if mitem is None and e.source_path:
            for ek in _cross_pc_match_keys(e.source_path, game_library_roots):
                for cand in by_key_items.get(ek, ()):
                    cand_id = str(cand.get("entry_id") or "")
                    res_owner = reserved_ids.get(cand_id)
                    if res_owner is not None and res_owner != owner_tag:
                        continue
                    if has_distinct_local_account_conflict(e.source_path, str(cand.get("source_path") or "")):
                        continue
                    mitem = cand
                    break
                if mitem is not None:
                    break
        if mitem is not None:
            # Attach per-item target override on a shallow copy so two pulled entries cannot overwrite each other's target
            item_copy = dict(mitem)
            if e.source_path:
                item_copy["_gsv_target_override"] = e.source_path
            selected_manifest_items.append(item_copy)
        else:
            missing_results.append(
                RestoreItemResult(
                    entry_id=e.entry_id,
                    name=e.name,
                    target_path=e.source_path,
                    success=False,
                    errors=["Voce non trovata nel manifest 'Corrente'."],
                )
            )

    if not selected_manifest_items:
        return missing_results

    restored = restore_snapshot_entries(
        snap,
        selected_manifest_items,
        custom_target_root=None,
        create_safety_backup=create_safety_backup,
        game_library_roots=game_library_roots,
        cancel_event=cancel_event,
        pause_event=pause_event,
        on_progress=on_progress,
    )
    return restored + missing_results


def import_legacy_zip_subfolder_to_current(
    destination_root: Path,
    legacy_zip_path: Path,
    zip_prefix: str,
    entry: SaveEntry,
) -> Optional[GameBackupResult]:
    """Import a subfolder from a legacy flat backup ZIP into Corrente with full SHA-256 verification."""
    if not legacy_zip_path.is_file():
        return None

    import hashlib
    import json

    current_dir = Path(destination_root) / CURRENT_DIR_NAME
    current_dir.mkdir(parents=True, exist_ok=True)
    zip_rel = make_zip_rel_path(entry)
    dest_zip = current_dir / zip_rel
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = dest_zip.with_suffix(".tmp.zip")

    prefix_norm = zip_prefix.strip("/").replace("\\", "/") + "/"
    records: List[VerifiedFileRecord] = []

    try:
        with zipfile.ZipFile(legacy_zip_path, "r") as src_zf:
            matching = [
                info
                for info in src_zf.infolist()
                if not info.is_dir() and info.filename.replace("\\", "/").startswith(prefix_norm)
            ]
            if not matching:
                return None

            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9, allowZip64=True) as dst_zf:
                for info in sorted(matching, key=lambda x: x.filename):
                    rel_path = info.filename.replace("\\", "/")[len(prefix_norm) :]
                    if not rel_path:
                        continue
                    dt = info.date_time if info.date_time[0] >= 1980 else (1980, 1, 1, 0, 0, 0)
                    zinfo = zipfile.ZipInfo(filename=rel_path, date_time=dt)
                    zinfo.compress_type = zipfile.ZIP_DEFLATED

                    h = hashlib.sha256()
                    size = 0
                    with src_zf.open(info, "r") as r_stream, dst_zf.open(zinfo, "w", force_zip64=True) as w_stream:
                        while True:
                            chunk = r_stream.read(CHUNK_SIZE)
                            if not chunk:
                                break
                            h.update(chunk)
                            size += len(chunk)
                            w_stream.write(chunk)

                    try:
                        mtime_ns = int(time.mktime((*dt, 0, 0, -1)) * 1_000_000_000)
                    except (OverflowError, OSError, ValueError):
                        mtime_ns = 0

                    records.append(
                        VerifiedFileRecord(
                            rel_path=rel_path,
                            size=size,
                            mtime_ns=max(0, mtime_ns),
                            sha256=h.hexdigest(),
                        )
                    )

        os.replace(tmp_zip, dest_zip)
    finally:
        if tmp_zip.exists():
            try:
                tmp_zip.unlink()
            except OSError:
                pass
    ok, vcount, errs = verify_zip_against_records(dest_zip, records)
    if not ok:
        if dest_zip.exists():
            dest_zip.unlink()
        return None

    comp_size = dest_zip.stat().st_size
    uncomp_size = sum(r.size for r in records)
    result = GameBackupResult(
        entry_id=entry.entry_id,
        name=entry.name,
        source_path=entry.source_path,
        root_label=entry.root_label,
        source_type=entry.source_type.value,
        zip_rel_path=zip_rel,
        status=EntryStatus.PRESERVED,
        file_count=len(records),
        verified_count=vcount,
        uncompressed_bytes=uncomp_size,
        compressed_bytes=comp_size,
        reused_from_previous=True,
        appid=entry.appid,
        files=records,
    )

    manifest_path = current_dir / "manifest.json"
    manifest = load_manifest_if_exists(current_dir) or {
        "version": 2,
        "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "machine_id": get_machine_id(),
        "compression_mode": "deflate_max",
        "entries": [],
    }
    existing_entries = [
        item for item in manifest.get("entries", []) if str(item.get("entry_id", "")) != entry.entry_id
    ]
    existing_entries.append(result.to_manifest_dict())
    manifest["entries"] = existing_entries
    manifest["total_files_verified"] = sum(int(i.get("verified_count", 0)) for i in existing_entries)
    manifest["total_uncompressed_bytes"] = sum(int(i.get("uncompressed_bytes", 0)) for i in existing_entries)
    manifest["total_compressed_bytes"] = sum(int(i.get("compressed_bytes", 0)) for i in existing_entries)

    tmp_manifest = manifest_path.with_suffix(".tmp")
    tmp_manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_manifest, manifest_path)
    return result

