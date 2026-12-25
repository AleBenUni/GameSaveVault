"""Backup engine: pre-flight sizing, max-compression ZIP, SHA-256 verification, and 3-slot rotation."""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import json
import lzma
import os
import posixpath
import re
import shutil
import stat
import threading
import time
import zipfile
import zlib
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from .config_store import (
    _attach_manifest_metadata,
    _cross_pc_match_keys,
    _exact_match_keys,
    _is_valid_manifest_file,
    _safe_int,
    build_sync_baseline_entry,
    compute_files_meta_signature,
    compute_manifest_files_signature,
    has_distinct_local_account_conflict,
    load_manifest_if_exists,
    load_manifest_status,
    mark_rotation_active,
    recover_interrupted_rotation_if_needed,
    unmark_rotation_active,
)
from .discovery import normalize_path_key
from .i18n import tr
from .minecraft_utils import (
    _bucket_legacy_member,
    classify_legacy_minecraft_container,
    expand_legacy_minecraft_manifest,
    is_ignored_temp_or_safety_dir,
)
from .models import (
    BackupRunReport,
    EntryStatus,
    GameBackupResult,
    SaveEntry,
    SyncState,
    VerifiedFileRecord,
)
from .path_utils import (
    _safe_exists,
    _safe_is_dir,
    _safe_is_file,
    canonical_portable_key,
    decode_portable_path,
    encode_portable_path,
    get_machine_id,
    is_disk_system_junk,
    is_reparse_or_link,
    normalize_manifest_rel_case_key,
    normalize_manifest_rel_path,
)

CHUNK_SIZE = 1024 * 1024  # 1 MB streaming buffer
MAX_UNVERIFIED_MEMBER_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB safety cap for unverified/legacy ZIP members
MAX_UNVERIFIED_ENTRY_BYTES = 8 * 1024 * 1024 * 1024   # 8 GiB total safety cap per unverified/legacy entry
CURRENT_DIR_NAME = "Corrente"
PREV_1_DIR_NAME = "Precedente_1"
PREV_2_DIR_NAME = "Precedente_2"
STAGING_DIR_NAME = "_InCorso"

ZIP_READ_ERRORS = (
    zipfile.BadZipFile,
    zipfile.LargeZipFile,
    zlib.error,
    lzma.LZMAError,
    EOFError,
    OSError,
    RuntimeError,
)

_ZIP_MIN_MTIME = 315619200.0   # 1980-01-02 00:00:00 UTC (safe across all UTC-12..+14 timezones)
_ZIP_MAX_MTIME = 4354732800.0  # 2107-12-31 00:00:00 UTC (safe across all UTC-12..+14 timezones)

_EXPLICIT_STEAM_ACC_RE = re.compile(r"(?:^%STEAM_USERDATA%\\|\\userdata\\)(\d+)(?:\\.+)?$", re.IGNORECASE)
_EXPLICIT_BEDROCK_XUID_RE = re.compile(
    r"\\([^\\]+)\\users\\(\d+)\\games\\com\.mojang\\",
    re.IGNORECASE,
)
_EXPLICIT_UBISOFT_ACC_RE = re.compile(
    r"(?:^%UBISOFT_SAVEGAMES%\\([^\\]+)\\[^\\]+(?:\\.*)?$|(?:^|\\)(?:ubisoft game launcher|ubisoft connect)\\savegames\\([^\\]+)\\[^\\]+(?:\\.*)?$)",
    re.IGNORECASE,
)


def safe_snapshot_zip_path(snapshot_dir: Path, zip_rel: str) -> Optional[Path]:
    """Resolve a manifest zip_rel_path safely inside snapshot_dir, rejecting path traversal or absolute paths."""
    if not zip_rel or not isinstance(zip_rel, str):
        return None
    cleaned = zip_rel.strip().replace("\\", "/")
    if not cleaned or cleaned.startswith("/") or ":" in cleaned:
        return None
    norm = posixpath.normpath(cleaned)
    if norm in ("", ".", "..") or norm.startswith("../") or norm.startswith("/"):
        return None
    try:
        base = snapshot_dir.resolve()
        candidate = (base / norm).resolve()
        if candidate == base or base not in candidate.parents:
            return None
        return candidate
    except OSError:
        return None


def _safe_zip_datetime(mtime: float) -> Tuple[int, int, int, int, int, int]:
    """Convert a filesystem mtime into a valid ZIP DOS date_time tuple within 1980..2107."""
    try:
        clamped = max(_ZIP_MIN_MTIME, min(_ZIP_MAX_MTIME, float(mtime)))
        lt = time.localtime(clamped)
        dt = (lt[0], lt[1], lt[2], lt[3], lt[4], lt[5])
        if 1980 <= dt[0] <= 2107:
            return dt
    except (OSError, ValueError, OverflowError, TypeError):
        pass
    return (1980, 1, 1, 0, 0, 0)


def _paths_overlap(path_a: Path | str, path_b: Path | str) -> bool:
    """Return True if path_a and path_b are equal or one is an ancestor/descendant of the other."""
    try:
        a_norm = os.path.normcase(os.path.normpath(str(path_a))).rstrip("\\/")
        b_norm = os.path.normcase(os.path.normpath(str(path_b))).rstrip("\\/")
        if a_norm == b_norm or a_norm.startswith(b_norm + os.sep) or b_norm.startswith(a_norm + os.sep):
            return True
        a_real = os.path.normcase(os.path.realpath(str(path_a))).rstrip("\\/")
        b_real = os.path.normcase(os.path.realpath(str(path_b))).rstrip("\\/")
        return a_real == b_real or a_real.startswith(b_real + os.sep) or b_real.startswith(a_real + os.sep)
    except OSError:
        return False


def _has_explicit_account_mismatch(path_a: str, path_b: str) -> bool:
    """Return True if both paths embed an explicit Steam account ID, Bedrock XUID, or Ubisoft profile UUID and they differ."""
    if not path_a or not path_b:
        return False
    na = path_a.strip().replace("/", "\\")
    nb = path_b.strip().replace("/", "\\")
    ma_s = _EXPLICIT_STEAM_ACC_RE.search(na)
    mb_s = _EXPLICIT_STEAM_ACC_RE.search(nb)
    if ma_s and mb_s and ma_s.group(1) != mb_s.group(1):
        return True
    ma_b = _EXPLICIT_BEDROCK_XUID_RE.search(na)
    mb_b = _EXPLICIT_BEDROCK_XUID_RE.search(nb)
    if ma_b and mb_b and (ma_b.group(1).lower(), ma_b.group(2)) != (mb_b.group(1).lower(), mb_b.group(2)):
        return True
    ma_u = _EXPLICIT_UBISOFT_ACC_RE.search(na)
    mb_u = _EXPLICIT_UBISOFT_ACC_RE.search(nb)
    if ma_u and mb_u:
        ua = (ma_u.group(1) or ma_u.group(2) or "").lower()
        ub = (mb_u.group(1) or mb_u.group(2) or "").lower()
        if ua and ub and ua != ub:
            return True
    return False


def format_bytes(num_bytes: Optional[int]) -> str:
    if num_bytes is None:
        return "—"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} TB"


_DOS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def sanitize_filename(name: str, fallback: str = "backup") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name or "").strip(" .")[:90].strip(" .")
    if not cleaned:
        cleaned = (fallback or "backup").strip(" .")[:90].strip(" .") or "backup"
    if cleaned.split(".", 1)[0].upper() in _DOS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"[:90].strip(" .") or "_backup"
    return cleaned


def make_zip_rel_path(entry: SaveEntry) -> str:
    cat = sanitize_filename(entry.source_type.value, "Altro")
    base = sanitize_filename(entry.name, entry.entry_id)
    short_id = entry.entry_id[:6]
    return f"{cat}/{base}__{short_id}.zip"


def estimate_entry_work_seconds(
    size_bytes: int,
    file_count: int,
    is_unchanged: bool = False,
    compression_mode: str = "standard",
    is_preserved_only: bool = False,
) -> float:
    """Estimate wall-clock seconds needed to process a single entry during backup.

    Distinguishes three real physical regimes:
    - Preserved archive (copy .zip + verify SHA-256 stream): ~150 MB/s + 0.7 ms/file + 25 ms base
    - Unchanged local entry (hash local files + copy .zip + verify SHA-256 stream): ~95 MB/s + 1.1 ms/file + 35 ms base
    - Modified/new local entry (hash + Deflate-9 or LZMA compress + verify SHA-256):
        * Deflate-9 ('standard'): ~12.8 MB/s combined + 2.6 ms/file + 60 ms base
        * LZMA ('max'/'lzma'): ~3.1 MB/s combined + 3.4 ms/file + 80 ms base
    """
    sz = float(max(0, size_bytes))
    fc = float(max(1, file_count))
    mb = sz / (1024.0 * 1024.0)

    if is_preserved_only:
        return 0.025 + (mb / 150.0) + (fc * 0.0007)

    if is_unchanged:
        return 0.035 + (mb / 95.0) + (fc * 0.0011)

    mode = str(compression_mode).strip().lower()
    is_lzma = mode in ("max", "lzma") or mode.startswith("max")
    if is_lzma:
        return 0.080 + (mb / 3.1) + (fc * 0.0034)
    return 0.060 + (mb / 12.8) + (fc * 0.0026)



def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _compute_local_files_signature(
    local_files: List[Tuple[str, int, int, Path]],
    cancel_event: Optional[threading.Event] = None,
    max_bytes: int = 96 * 1024 * 1024,
) -> Optional[str]:
    """Compute SHA-256 manifest signature for local_files if within max_bytes budget."""
    total_sz = sum(max(0, int(t[1])) for t in local_files)
    if total_sz > max_bytes:
        return None
    rows: List[Tuple[str, int, str]] = []
    for rel, sz, _mt, fpath in local_files:
        if cancel_event is not None and cancel_event.is_set():
            return None
        try:
            digest = sha256_file(fpath)
        except OSError:
            return None
        norm_rel = normalize_manifest_rel_path(str(rel)) or str(rel).replace("\\", "/")
        rows.append((norm_rel, int(sz), digest))
    rows.sort()
    h = hashlib.sha256()
    for rel, sz, sha in rows:
        h.update(f"{rel}|{sz}|{sha}\n".encode("utf-8", errors="replace"))
    return h.hexdigest()[:24]


def _inspect_local_dir(
    path: Path, cancel_event: Optional[threading.Event] = None
) -> Tuple[int, int, int, List[Tuple[str, int, int, Path]], List[str]]:
    """Return (total_bytes, file_count, latest_mtime_ns, file_tuples, errors) without following symlinks."""
    total_bytes = 0
    file_count = 0
    latest_mtime_ns = 0
    files: List[Tuple[str, int, int, Path]] = []
    errors: List[str] = []
    stack = [path]

    while stack:
        if cancel_event is not None and cancel_event.is_set():
            break
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for item in it:
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    if is_reparse_or_link(item):
                        continue
                    if is_ignored_temp_or_safety_dir(item.name) or is_disk_system_junk(item.name):
                        continue
                    try:
                        if item.is_file(follow_symlinks=False):
                            st = item.stat(follow_symlinks=False)
                            total_bytes += st.st_size
                            file_count += 1
                            if st.st_mtime_ns > latest_mtime_ns:
                                latest_mtime_ns = st.st_mtime_ns
                            rel = os.path.relpath(item.path, path).replace("\\", "/")
                            files.append((rel, st.st_size, st.st_mtime_ns, Path(item.path)))
                        elif item.is_dir(follow_symlinks=False):
                            stack.append(Path(item.path))
                    except OSError as exc:
                        errors.append(f"{item.path}: {exc}")
        except OSError as exc:
            errors.append(f"{cur}: {exc}")

    return total_bytes, file_count, latest_mtime_ns, files, errors


def compute_dir_size(path: Path, cancel_event: Optional[threading.Event] = None) -> Tuple[int, int, List[str]]:
    """Return (total_bytes, file_count, errors) without following symlinks."""
    total_b, fcount, _, _, errs = _inspect_local_dir(path, cancel_event=cancel_event)
    return total_b, fcount, errs


def _determine_entry_sync_state_ex(
    local_files: List[Tuple[str, int, int, Path]],
    local_latest_mtime_ns: int,
    mitem: Optional[dict],
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[SyncState, bool]:
    """Compare local directory files against a Corrente manifest entry across PCs.

    Returns (sync_state, all_files_hashed), where all_files_hashed is True only if
    every local file was cryptographically verified via SHA-256 against mitem.
    """
    if cancel_event is not None and cancel_event.is_set():
        return SyncState.UNKNOWN, False
    if not mitem:
        return SyncState.LOCAL_ONLY, False

    prev_files = mitem.get("files")
    backup_mtime_ns = _safe_int(mitem.get("latest_mtime_ns"), 0, min_v=0)
    if isinstance(prev_files, list) and prev_files and backup_mtime_ns <= 0:
        backup_mtime_ns = max((_safe_int(f.get("mtime_ns"), 0, min_v=0) for f in prev_files if isinstance(f, dict)), default=0)

    if not isinstance(prev_files, list):
        backup_fcount = _safe_int(mitem.get("file_count"), -1)
        if backup_fcount >= 0 and backup_fcount != len(local_files):
            if backup_mtime_ns > local_latest_mtime_ns + 2_000_000_000:
                return SyncState.BACKUP_NEWER, False
            return SyncState.LOCAL_NEWER, False
        if backup_mtime_ns > 0 and abs(backup_mtime_ns - local_latest_mtime_ns) > 2_000_000_000:
            if backup_mtime_ns > local_latest_mtime_ns + 2_000_000_000:
                return SyncState.BACKUP_NEWER, False
            return SyncState.LOCAL_NEWER, False
        return SyncState.UNKNOWN, False

    if len(prev_files) != len(local_files):
        if backup_mtime_ns > local_latest_mtime_ns + 2_000_000_000:
            return SyncState.BACKUP_NEWER, False
        return SyncState.LOCAL_NEWER, False

    prev_map: Dict[str, Tuple[int, int, str]] = {}
    for f in prev_files:
        if isinstance(f, dict) and "rel_path" in f:
            rel_k = normalize_manifest_rel_path(str(f["rel_path"]))
            if not rel_k:
                continue
            prev_map[rel_k] = (
                _safe_int(f.get("size"), 0, min_v=0),
                _safe_int(f.get("mtime_ns"), 0, min_v=0),
                str(f.get("sha256", "") or ""),
            )

    needs_hash_check: List[Tuple[Path, str, int, int, int]] = []
    skipped_unhashed = False
    for rel, sz, mt_ns, fpath in local_files:
        norm_rel = normalize_manifest_rel_path(rel)
        old = prev_map.get(norm_rel) if norm_rel else None
        if old is None or old[0] != sz:
            if backup_mtime_ns > local_latest_mtime_ns + 2_000_000_000:
                return SyncState.BACKUP_NEWER, False
            return SyncState.LOCAL_NEWER, False
        # If mtime differs by more than 1ms, or file is small (<= 8 MB), verify SHA-256 to be 100% certain
        if abs(mt_ns - old[1]) > 1_000_000 or sz <= 8 * 1024 * 1024:
            needs_hash_check.append((fpath, old[2], mt_ns, old[1], sz))
        else:
            skipped_unhashed = True

    # Always prioritize files whose timestamp actually changed before unchanged <= 8 MB files
    # so unchanged files cannot starve the 96 MB pre-flight hash budget.
    needs_hash_check.sort(key=lambda item: (0 if abs(item[2] - item[3]) > 1_000_000 else 1, item[4]))

    # Cap pre-flight hash verification to 96 MB total so UI scan remains sub-second
    hashed_bytes = 0
    for fpath, expected_sha, mt_ns, old_mt_ns, _ in needs_hash_check:
        if cancel_event is not None and cancel_event.is_set():
            return SyncState.UNKNOWN, False
        try:
            st_sz = fpath.stat().st_size
            if hashed_bytes + st_sz > 96 * 1024 * 1024:
                # Never silently report IN_SYNC when an unhashed file's timestamp shifted (> 1ms)
                if abs(mt_ns - old_mt_ns) > 1_000_000 or old_mt_ns <= 0:
                    if backup_mtime_ns > local_latest_mtime_ns + 2_000_000_000:
                        return SyncState.BACKUP_NEWER, False
                    return SyncState.LOCAL_NEWER, False
                skipped_unhashed = True
                continue
            hashed_bytes += st_sz
            if sha256_file(fpath) != expected_sha:
                if backup_mtime_ns > local_latest_mtime_ns + 2_000_000_000:
                    return SyncState.BACKUP_NEWER, False
                return SyncState.LOCAL_NEWER, False
        except OSError:
            # Never claim IN_SYNC when a file could not be read/hashed (prevents poisoning sync_baselines)
            if abs(mt_ns - old_mt_ns) > 1_000_000:
                if backup_mtime_ns > local_latest_mtime_ns + 2_000_000_000:
                    return SyncState.BACKUP_NEWER, False
                return SyncState.LOCAL_NEWER, False
            return SyncState.UNKNOWN, False

    if cancel_event is not None and cancel_event.is_set():
        return SyncState.UNKNOWN, False
    return SyncState.IN_SYNC, (not skipped_unhashed)


def _determine_entry_sync_state(
    local_files: List[Tuple[str, int, int, Path]],
    local_latest_mtime_ns: int,
    mitem: Optional[dict],
    cancel_event: Optional[threading.Event] = None,
) -> SyncState:
    """Compare local directory files against a Corrente manifest entry across PCs."""
    state, _ = _determine_entry_sync_state_ex(
        local_files, local_latest_mtime_ns, mitem, cancel_event=cancel_event
    )
    return state


_UNSET_MANIFEST = object()


def analyze_entries(
    entries: List[SaveEntry],
    heavy_warning_mb: int,
    progress_cb: Optional[Callable[[int, int, SaveEntry], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    current_manifest: Optional[dict] = _UNSET_MANIFEST,  # type: ignore[assignment]
    game_library_roots: Optional[List[str]] = None,
    snapshot_dir: Optional[Path] = None,
    sync_baselines: Optional[Dict[str, dict]] = None,
    sync_baselines_by_dest: Optional[Dict[str, Dict[str, dict]]] = None,
    destination_dir: Optional[Path | str] = None,
) -> None:
    """Populate size, file_count, multi-PC sync_state, and pre-flight warning/missing status on entries in-place."""
    threshold_bytes = max(1, heavy_warning_mb) * 1024 * 1024
    total = len(entries)

    dest_str = str(destination_dir or (snapshot_dir.parent if snapshot_dir is not None else "") or "").strip()
    dest_enc = encode_portable_path(dest_str) if dest_str else ""
    dest_canon = canonical_portable_key(dest_str) if dest_str else ""
    active_baselines = sync_baselines
    dest_bucket_key: Optional[str] = None
    if isinstance(sync_baselines_by_dest, dict) and dest_str:
        if dest_enc and isinstance(sync_baselines_by_dest.get(dest_enc), dict):
            dest_bucket_key = dest_enc
        elif dest_canon:
            for k, v in sync_baselines_by_dest.items():
                if isinstance(v, dict) and canonical_portable_key(k) == dest_canon:
                    dest_bucket_key = k
                    break
        if active_baselines is None:
            if dest_bucket_key is not None:
                active_baselines = sync_baselines_by_dest[dest_bucket_key]
            elif dest_enc:
                active_baselines = sync_baselines_by_dest.setdefault(dest_enc, {})
                dest_bucket_key = dest_enc

    manifest_provided = current_manifest is not _UNSET_MANIFEST
    manifest_input = current_manifest if manifest_provided else None
    expanded_manifest, _ = expand_legacy_minecraft_manifest(manifest_input, snapshot_dir=snapshot_dir)
    manifest_by_id: Dict[str, dict] = {}
    exact_manifest_key_to_id: Dict[str, str] = {}
    manifest_key_to_ids: Dict[str, List[str]] = {}
    manifest_ts: Optional[str] = None
    manifest_machine: Optional[str] = None
    if expanded_manifest and isinstance(expanded_manifest.get("entries"), list):
        manifest_ts = str(expanded_manifest.get("timestamp", "")) or None
        manifest_machine = str(expanded_manifest.get("machine_id", "")) or None
        for item in expanded_manifest["entries"]:
            if isinstance(item, dict) and item.get("entry_id"):
                eid = str(item["entry_id"])
                manifest_by_id[eid] = item
                raw_sp = str(item.get("source_path") or "")
                for exk in _exact_match_keys(raw_sp, game_library_roots):
                    exact_manifest_key_to_id.setdefault(exk, eid)
                for mk in _cross_pc_match_keys(raw_sp, game_library_roots):
                    bucket = manifest_key_to_ids.setdefault(mk, [])
                    if eid not in bucket:
                        bucket.append(eid)

    # Pre-reserve exact manifest IDs so an earlier multi-account entry cannot match another account's manifest item
    reserved_manifest_ids: Dict[str, str] = {}
    for e in entries:
        loc_k = normalize_path_key(e.source_path) if e.source_path else ""
        owner_tag = loc_k or e.entry_id
        if e.entry_id in manifest_by_id:
            reserved_manifest_ids.setdefault(e.entry_id, owner_tag)
        elif e.source_path:
            for exk in _exact_match_keys(e.source_path, game_library_roots):
                if exk in exact_manifest_key_to_id:
                    reserved_manifest_ids.setdefault(exact_manifest_key_to_id[exk], owner_tag)
                    break

    claimed_manifest_ids: Set[str] = set()

    for idx, entry in enumerate(entries, start=1):
        if cancel_event is not None and cancel_event.is_set():
            break
        p = Path(entry.source_path) if entry.source_path else None
        try:
            is_dir = p is not None and p.is_dir()
        except OSError as exc:
            entry.exists = False
            entry.size_bytes = None
            entry.file_count = None
            entry.status = EntryStatus.INACCESSIBLE
            entry.status_detail = f"Errore accesso percorso: {exc}"
            if progress_cb is not None:
                progress_cb(idx, total, entry)
            continue

        loc_k = normalize_path_key(entry.source_path) if entry.source_path else ""
        owner_tag = loc_k or entry.entry_id
        mitem = manifest_by_id.get(entry.entry_id)
        if mitem is None and entry.source_path:
            for exk in _exact_match_keys(entry.source_path, game_library_roots):
                cand_mid = exact_manifest_key_to_id.get(exk)
                if cand_mid and cand_mid not in claimed_manifest_ids:
                    res_owner = reserved_manifest_ids.get(cand_mid)
                    if res_owner is None or res_owner == owner_tag:
                        mitem = manifest_by_id.get(cand_mid)
                        break
        if mitem is None and entry.source_path:
            for ek in _cross_pc_match_keys(entry.source_path, game_library_roots):
                for cand_mid in manifest_key_to_ids.get(ek, ()):
                    if cand_mid in claimed_manifest_ids:
                        continue
                    res_owner = reserved_manifest_ids.get(cand_mid)
                    if res_owner is not None and res_owner != owner_tag:
                        continue
                    cand_item = manifest_by_id.get(cand_mid)
                    if cand_item is not None and has_distinct_local_account_conflict(
                        entry.source_path,
                        str(cand_item.get("source_path") or ""),
                        game_library_roots=game_library_roots,
                        manifest_source_type=str(cand_item.get("source_type") or ""),
                    ):
                        continue
                    mitem = cand_item
                    break
                if mitem is not None:
                    break

        if mitem is not None:
            mid = str(mitem.get("entry_id") or "")
            if mid:
                claimed_manifest_ids.add(mid)
            _attach_manifest_metadata(entry, mitem, manifest_ts, manifest_machine)
        elif manifest_provided:
            entry.in_current_backup = False

        if not is_dir:
            entry.exists = False
            entry.size_bytes = None
            entry.file_count = None
            if entry.in_current_backup or mitem is not None:
                entry.in_current_backup = True
                entry.status = EntryStatus.ARCHIVED_ONLY
                entry.sync_state = SyncState.BACKUP_ONLY
                if entry.backup_machine_id:
                    entry.status_detail = tr(
                        "engine.archived_only_from",
                        pc=entry.backup_machine_id,
                        count=entry.backup_file_count or 0,
                        size=format_bytes(entry.backup_compressed_bytes),
                    )
                else:
                    entry.status_detail = tr(
                        "engine.archived_only",
                        count=entry.backup_file_count or 0,
                        size=format_bytes(entry.backup_compressed_bytes),
                    )
            else:
                entry.status = EntryStatus.MISSING
                entry.sync_state = SyncState.UNKNOWN
                entry.status_detail = tr("engine.missing_dir")
        else:
            entry.exists = True
            total_b, fcount, latest_mt, file_tuples, errs = _inspect_local_dir(p, cancel_event=cancel_event)
            if cancel_event is not None and cancel_event.is_set():
                break
            entry.size_bytes = total_b
            entry.file_count = fcount
            entry.local_latest_mtime_ns = latest_mt if latest_mt > 0 else None
            entry.warnings = errs

            if mitem is not None or entry.in_current_backup:
                if errs:
                    entry.sync_state = SyncState.UNKNOWN
                else:
                    raw_state, all_files_hashed = _determine_entry_sync_state_ex(
                        file_tuples, latest_mt, mitem, cancel_event=cancel_event
                    )
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    if raw_state == SyncState.IN_SYNC:
                        base = active_baselines.get(entry.entry_id) if active_baselines is not None else None
                        if (
                            not all_files_hashed
                            and mitem is not None
                            and isinstance(base, dict)
                            and base.get("backup_sig")
                        ):
                            cur_sig = compute_manifest_files_signature(mitem.get("files"))
                            backup_changed = bool(cur_sig) and cur_sig != base.get("backup_sig")
                            local_changed = (
                                latest_mt != _safe_int(base.get("local_mtime_ns"), 0)
                                or fcount != _safe_int(base.get("local_file_count"), -1)
                                or total_b != _safe_int(base.get("local_total_bytes"), -1)
                            )
                            if not local_changed:
                                base_meta_sig = str(base.get("local_meta_sig") or "")
                                if base_meta_sig:
                                    cur_meta_sig = compute_files_meta_signature(file_tuples)
                                    if cur_meta_sig != base_meta_sig:
                                        local_changed = True
                            if backup_changed or local_changed:
                                local_sig = _compute_local_files_signature(
                                    file_tuples, cancel_event=cancel_event
                                )
                                if cancel_event is not None and cancel_event.is_set():
                                    break
                                if cur_sig and local_sig is not None and local_sig == cur_sig:
                                    entry.sync_state = SyncState.IN_SYNC
                                    base_rec = build_sync_baseline_entry(
                                        mitem, latest_mt, fcount, total_b, local_files=file_tuples
                                    )
                                    active_baselines[entry.entry_id] = base_rec
                                    if isinstance(sync_baselines_by_dest, dict) and (dest_bucket_key or dest_enc):
                                        sync_baselines_by_dest.setdefault(
                                            dest_bucket_key or dest_enc, {}
                                        )[entry.entry_id] = base_rec
                                elif backup_changed and local_changed:
                                    entry.sync_state = SyncState.CONFLICT
                                elif backup_changed and not local_changed:
                                    entry.sync_state = SyncState.BACKUP_NEWER
                                else:
                                    entry.sync_state = SyncState.LOCAL_NEWER
                            else:
                                entry.sync_state = SyncState.IN_SYNC
                        else:
                            entry.sync_state = SyncState.IN_SYNC
                            if active_baselines is not None and mitem is not None:
                                base_rec = build_sync_baseline_entry(
                                    mitem, latest_mt, fcount, total_b, local_files=file_tuples
                                )
                                active_baselines[entry.entry_id] = base_rec
                                if isinstance(sync_baselines_by_dest, dict) and (dest_bucket_key or dest_enc):
                                    sync_baselines_by_dest.setdefault(
                                        dest_bucket_key or dest_enc, {}
                                    )[entry.entry_id] = base_rec
                    elif (
                        active_baselines is not None
                        and mitem is not None
                        and raw_state in (SyncState.BACKUP_NEWER, SyncState.LOCAL_NEWER)
                    ):
                        base = active_baselines.get(entry.entry_id)
                        if isinstance(base, dict) and base.get("backup_sig"):
                            cur_sig = compute_manifest_files_signature(mitem.get("files"))
                            backup_changed = bool(cur_sig) and cur_sig != base.get("backup_sig")
                            local_changed = (
                                latest_mt != _safe_int(base.get("local_mtime_ns"), 0)
                                or fcount != _safe_int(base.get("local_file_count"), -1)
                                or total_b != _safe_int(base.get("local_total_bytes"), -1)
                            )
                            if not local_changed:
                                base_meta_sig = str(base.get("local_meta_sig") or "")
                                if base_meta_sig:
                                    cur_meta_sig = compute_files_meta_signature(file_tuples)
                                    if cur_meta_sig != base_meta_sig:
                                        local_changed = True
                            if not local_changed:
                                if not backup_changed:
                                    local_changed = True
                                else:
                                    local_sig = _compute_local_files_signature(
                                        file_tuples, cancel_event=cancel_event
                                    )
                                    if cancel_event is not None and cancel_event.is_set():
                                        break
                                    if local_sig is not None and local_sig != base.get("backup_sig"):
                                        local_changed = True
                            if backup_changed and local_changed:
                                entry.sync_state = SyncState.CONFLICT
                            elif backup_changed and not local_changed:
                                entry.sync_state = SyncState.BACKUP_NEWER
                            elif local_changed and not backup_changed:
                                entry.sync_state = SyncState.LOCAL_NEWER
                            else:
                                entry.sync_state = raw_state
                        else:
                            entry.sync_state = raw_state
                    else:
                        entry.sync_state = raw_state
            else:
                entry.sync_state = SyncState.LOCAL_ONLY

            if errs and fcount == 0:
                entry.status = EntryStatus.INACCESSIBLE
                entry.status_detail = tr("engine.inaccessible", err=errs[0])
            elif total_b > threshold_bytes:
                entry.status = EntryStatus.HEAVY
                entry.status_detail = tr(
                    "engine.heavy_dir",
                    size=format_bytes(total_b),
                    limit=heavy_warning_mb,
                )
            elif entry.is_candidate and not entry.selected:
                entry.status = EntryStatus.CANDIDATE
                entry.status_detail = entry.notes or tr("engine.heuristic_found")
            elif errs:
                entry.status = EntryStatus.WARNING
                entry.status_detail = tr("engine.unreadable_paths", count=len(errs))
            else:
                entry.status = EntryStatus.READY
                if entry.sync_state == SyncState.CONFLICT:
                    if entry.backup_machine_id:
                        entry.status_detail = tr(
                            "engine.conflict_detail_pc",
                            pc=entry.backup_machine_id,
                            count=fcount,
                            size=format_bytes(total_b),
                        )
                    else:
                        entry.status_detail = tr(
                            "engine.conflict_detail_other",
                            count=fcount,
                            size=format_bytes(total_b),
                        )
                elif entry.sync_state == SyncState.BACKUP_NEWER:
                    if entry.backup_machine_id:
                        entry.status_detail = tr(
                            "engine.backup_newer_pc",
                            pc=entry.backup_machine_id,
                            count=fcount,
                            size=format_bytes(total_b),
                        )
                    else:
                        entry.status_detail = tr(
                            "engine.backup_newer",
                            count=fcount,
                            size=format_bytes(total_b),
                        )
                elif entry.sync_state == SyncState.IN_SYNC:
                    entry.status_detail = tr("engine.in_sync", count=fcount, size=format_bytes(total_b))
                elif entry.sync_state == SyncState.LOCAL_NEWER:
                    entry.status_detail = tr("engine.local_newer", count=fcount, size=format_bytes(total_b))
                else:
                    entry.status_detail = tr("engine.file_summary", count=fcount, size=format_bytes(total_b))

        if progress_cb is not None:
            progress_cb(idx, total, entry)


def verify_zip_against_records(
    zip_path: Path,
    expected_records: List[VerifiedFileRecord],
) -> Tuple[bool, int, List[str]]:
    """Verify ZIP integrity (CRC32 via testzip) and exact SHA-256 + size of every file."""
    errors: List[str] = []
    if not _safe_is_file(zip_path):
        return False, 0, [f"Archivio mancante: {zip_path}"]

    norm_expected_map: Dict[str, VerifiedFileRecord] = {}
    expected_case_keys: Set[str] = set()
    for rec in expected_records:
        raw_rel = str(rec.rel_path or "").strip().replace("\\", "/")
        if not raw_rel or raw_rel.startswith("/") or ":" in raw_rel:
            return False, 0, [f"Percorso relativo non valido nel manifest: '{rec.rel_path}'"]
        norm_rel = normalize_manifest_rel_path(raw_rel)
        if not norm_rel:
            return False, 0, [f"Percorso relativo non valido nel manifest: '{rec.rel_path}'"]
        case_k = normalize_manifest_rel_case_key(norm_rel)
        if case_k in expected_case_keys:
            return False, 0, [f"Collisione di percorso nel manifest: '{norm_rel}'"]
        expected_case_keys.add(case_k)
        norm_expected_map[norm_rel] = rec

    verified_count = 0

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            archive_files = [info for info in zf.infolist() if not info.is_dir()]
            archive_names: Set[str] = set()
            seen_case_keys: Set[str] = set()
            info_norm_pairs: List[Tuple[zipfile.ZipInfo, str]] = []
            for info in archive_files:
                raw_fn = info.filename.replace("\\", "/")
                if not raw_fn or raw_fn.startswith("/") or ":" in raw_fn:
                    errors.append(f"Percorso non sicuro nell'archivio: '{info.filename}'")
                    continue
                norm_fn = normalize_manifest_rel_path(raw_fn)
                if not norm_fn:
                    errors.append(f"Percorso non sicuro nell'archivio: '{info.filename}'")
                    continue
                case_k = normalize_manifest_rel_case_key(norm_fn)
                if case_k in seen_case_keys:
                    errors.append(f"File duplicato o collisione maiuscole/minuscole nell'archivio: '{norm_fn}'")
                seen_case_keys.add(case_k)
                archive_names.add(norm_fn)
                info_norm_pairs.append((info, norm_fn))

            missing_in_zip = set(norm_expected_map.keys()) - archive_names
            extra_in_zip = archive_names - set(norm_expected_map.keys())
            if missing_in_zip:
                sample = sorted(missing_in_zip)[:5]
                errors.append(f"Mancano {len(missing_in_zip)} file nell'archivio (es. {', '.join(sample)})")
            if extra_in_zip:
                sample = sorted(extra_in_zip)[:5]
                errors.append(f"Trovati {len(extra_in_zip)} file inattesi nell'archivio (es. {', '.join(sample)})")

            if errors:
                return False, 0, errors

            verified_names: Set[str] = set()
            for info, norm_fn in info_norm_pairs:
                rec = norm_expected_map.get(norm_fn)
                if rec is None:
                    continue
                max_sz = max(0, int(rec.size))
                if info.file_size > max_sz:
                    errors.append(
                        f"Dimensione errata per '{info.filename}': attesi {max_sz} B, trovati {info.file_size} B"
                    )
                    continue
                h = hashlib.sha256()
                actual_size = 0
                oversize = False
                with zf.open(info, "r") as member_stream:
                    while True:
                        read_n = min(CHUNK_SIZE, (max_sz - actual_size) + 1)
                        chunk = member_stream.read(read_n)
                        if not chunk:
                            break
                        if actual_size + len(chunk) > max_sz:
                            errors.append(
                                f"Dimensione errata per '{info.filename}': attesi {max_sz} B, superato limite durante decompressione"
                            )
                            oversize = True
                            break
                        actual_size += len(chunk)
                        h.update(chunk)

                if oversize:
                    continue
                actual_hash = h.hexdigest()
                if actual_size != max_sz:
                    errors.append(
                        f"Dimensione errata per '{info.filename}': attesi {max_sz} B, trovati {actual_size} B"
                    )
                elif actual_hash != rec.sha256:
                    errors.append(f"SHA-256 non corrispondente per '{info.filename}'")
                else:
                    verified_names.add(norm_fn)
                    verified_count = len(verified_names)
    except ZIP_READ_ERRORS as exc:
        errors.append(f"Errore lettura archivio {zip_path.name}: {exc}")
        return False, verified_count, errors

    return len(errors) == 0 and verified_names == set(norm_expected_map.keys()), verified_count, errors


class BackupEngine:
    """Executes backup + max compression + full file verification + configurable N-version rotation."""

    def __init__(
        self,
        destination_root: Path,
        compression_mode: str = "deflate_max",
        keep_previous_count: int = 2,
    ) -> None:
        self.destination_root = destination_root
        self.compression_mode = compression_mode if compression_mode in ("deflate_max", "lzma") else "deflate_max"
        self.keep_previous_count = max(1, min(10, int(keep_previous_count)))
        self._last_rotation_warning: str = ""

    @property
    def current_dir(self) -> Path:
        return self.destination_root / CURRENT_DIR_NAME

    def previous_dir(self, index: int) -> Path:
        return self.destination_root / f"Precedente_{index}"

    @property
    def prev1_dir(self) -> Path:
        return self.previous_dir(1)

    @property
    def prev2_dir(self) -> Path:
        return self.previous_dir(2)

    @property
    def staging_dir(self) -> Path:
        return self.destination_root / STAGING_DIR_NAME

    def check_free_space(self, estimated_bytes: int) -> Tuple[bool, int]:
        """Check free space on destination drive. Returns (enough_space, free_bytes)."""
        probe = self.destination_root
        while not _safe_exists(probe) and probe.parent != probe:
            probe = probe.parent
        try:
            usage = shutil.disk_usage(probe)
            # Need at most ~estimated_bytes (worst case uncompressed) + 50 MB buffer
            return usage.free >= (estimated_bytes + 50 * 1024 * 1024), usage.free
        except OSError:
            return True, 0

    def _protect_old_current_tmp(self) -> Optional[str]:
        """Park _OldCurrent_Tmp holding a valid or sole snapshot into Precedente_Recovered_* without deleting it."""
        old_current_tmp = self.destination_root / "_OldCurrent_Tmp"
        if not _safe_exists(old_current_tmp):
            return None
        needs_preserve = (not _safe_exists(self.current_dir)) or _is_valid_manifest_file(
            old_current_tmp / "manifest.json"
        )
        if not needs_preserve:
            return None
        ts_tag = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        rec_dir = self.destination_root / f"Precedente_Recovered_{ts_tag}"
        suffix = 2
        while _safe_exists(rec_dir):
            rec_dir = self.destination_root / f"Precedente_Recovered_{ts_tag}_{suffix}"
            suffix += 1
        try:
            self._rename_resilient(old_current_tmp, rec_dir)
            return None
        except OSError as exc:
            return (
                f"Impossibile mettere al sicuro '_OldCurrent_Tmp' in '{rec_dir.name}': {exc}. "
                "Operazione annullata per proteggere lo snapshot esistente."
            )

    @staticmethod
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

    def run_backup(
        self,
        entries: List[SaveEntry],
        *,
        purge_ids: Optional[Set[str]] = None,
        game_library_roots: Optional[List[str]] = None,
        cancel_event: Optional[threading.Event] = None,
        pause_event: Optional[threading.Event] = None,
        on_log: Optional[Callable[[str, str], None]] = None,
        on_entry_status: Optional[Callable[[SaveEntry, EntryStatus, str], None]] = None,
        on_progress: Optional[Callable[[float, str], None]] = None,
    ) -> BackupRunReport:
        """Back up selected local entries, preserve archived entries, verify all files, and rotate."""
        start_time = time.monotonic()
        ts_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        purge_set = purge_ids or set()

        def log(level: str, msg: str) -> None:
            if on_log is not None:
                on_log(level, msg)

        def set_progress(frac: float, detail: str) -> None:
            if on_progress is not None:
                on_progress(max(0.0, min(1.0, frac)), detail)

        report = BackupRunReport(
            timestamp=ts_str,
            destination_root=str(self.destination_root),
            compression_mode=self.compression_mode,
        )

        self._last_rotation_warning = ""
        self.destination_root.mkdir(parents=True, exist_ok=True)
        # If a previous rotation failed leaving Corrente absent (or _OldCurrent_Tmp orphaned),
        # recover cleanly before cleaning up any leftover _InCorso staging directory!
        recover_interrupted_rotation_if_needed(self.destination_root)
        prot_err = self._protect_old_current_tmp()
        if prot_err:
            log("ERROR", prot_err)
            report.global_errors.append(prot_err)
            report.duration_seconds = time.monotonic() - start_time
            return report
        if _safe_exists(self.staging_dir):
            # Never destroy a valid _InCorso snapshot if Corrente is still missing (e.g. recovery failed due to lock)
            if not _safe_exists(self.current_dir) and _is_valid_manifest_file(self.staging_dir / "manifest.json"):
                msg = (
                    f"Impossibile recuperare '{self.staging_dir}' in 'Corrente': backup annullato per "
                    f"proteggere l'unico snapshot valido in '{self.staging_dir}'."
                )
                log("ERROR", msg)
                report.global_errors.append(msg)
                report.duration_seconds = time.monotonic() - start_time
                return report
            try:
                self._rmtree_resilient(self.staging_dir)
            except OSError as exc:
                msg = f"Impossibile ripulire la cartella temporanea '{self.staging_dir}': {exc}"
                log("ERROR", msg)
                report.global_errors.append(msg)
                report.duration_seconds = time.monotonic() - start_time
                return report
        self.staging_dir.mkdir(parents=True, exist_ok=True)

        prev_manifest, prev_manifest_err = load_manifest_status(self.current_dir, allow_recovery=True, retries=5)
        if prev_manifest_err is not None:
            msg = (
                f"Backup annullato per proteggere Corrente: {prev_manifest_err}. "
                "Riprova tra qualche secondo quando OneDrive/antivirus ha rilasciato il file."
            )
            log("ERROR", msg)
            report.global_errors.append(msg)
            try:
                self._rmtree_resilient(self.staging_dir)
            except OSError:
                pass
            report.duration_seconds = time.monotonic() - start_time
            return report
        prev_manifest, _ = expand_legacy_minecraft_manifest(prev_manifest, snapshot_dir=self.current_dir)
        prev_entries_by_id: Dict[str, dict] = {}
        prev_key_to_ids: Dict[str, List[str]] = {}
        exact_prev_key_to_id: Dict[str, str] = {}
        prev_compression = None
        if prev_manifest and isinstance(prev_manifest.get("entries"), list):
            prev_compression = prev_manifest.get("compression_mode")
            for item in prev_manifest["entries"]:
                if not isinstance(item, dict):
                    continue
                eid = str(item.get("entry_id") or "")
                if eid:
                    prev_entries_by_id[eid] = item
                    raw_sp = str(item.get("source_path") or "")
                    for exk in _exact_match_keys(raw_sp, game_library_roots):
                        exact_prev_key_to_id.setdefault(exk, eid)
                    for pk in _cross_pc_match_keys(raw_sp, game_library_roots):
                        bucket = prev_key_to_ids.setdefault(pk, [])
                        if eid not in bucket:
                            bucket.append(eid)

        # Work on isolated SaveEntry copies so worker threads never mutate caller/UI SaveEntry objects in-place
        work_entries: List[SaveEntry] = [dataclasses.replace(e, warnings=list(e.warnings)) for e in entries]

        # Pre-reserve exact prev_manifest IDs so earlier multi-account entries cannot steal another local entry's ID
        reserved_prev_ids: Dict[str, str] = {}
        for e in work_entries:
            if e.entry_id in purge_set:
                continue
            loc_k = normalize_path_key(e.source_path) if e.source_path else ""
            if e.entry_id in prev_entries_by_id:
                reserved_prev_ids.setdefault(e.entry_id, loc_k)
            elif e.source_path:
                for exk in _exact_match_keys(e.source_path, game_library_roots):
                    if exk in exact_prev_key_to_id:
                        reserved_prev_ids.setdefault(exact_prev_key_to_id[exk], loc_k)
                        break

        # Split work:
        # 1) Selected entries whose local folder exists -> scan, reuse if unchanged or compress, verify.
        # 2) Selected entries whose local folder is missing AND NOT in prev_manifest -> error/missing warning.
        # 3) Entries in prev_manifest NOT in (1) and NOT in purge_set -> preserve & re-verify from Corrente.
        selected_local: List[SaveEntry] = []
        missing_unbacked: List[SaveEntry] = []
        overlapping_dest: List[SaveEntry] = []
        entry_by_id: Dict[str, SaveEntry] = {}

        for e in work_entries:
            if e.entry_id in purge_set:
                continue
            loc_k = normalize_path_key(e.source_path) if e.source_path else ""
            # Reconcile cross-PC entry_id if Corrente came from another PC (never stealing another local entry's exact ID)
            if e.entry_id not in prev_entries_by_id and e.source_path:
                adopted_id = None
                for exk in _exact_match_keys(e.source_path, game_library_roots):
                    cand_eid = exact_prev_key_to_id.get(exk)
                    if not cand_eid or cand_eid in entry_by_id:
                        continue
                    owner = reserved_prev_ids.get(cand_eid)
                    if owner is not None and owner != loc_k:
                        continue
                    adopted_id = cand_eid
                    break
                if adopted_id is None:
                    for ek in _cross_pc_match_keys(e.source_path, game_library_roots):
                        for cand_eid in prev_key_to_ids.get(ek, ()):
                            if cand_eid in entry_by_id:
                                continue
                            owner = reserved_prev_ids.get(cand_eid)
                            if owner is not None and owner != loc_k:
                                continue
                            cand_prev = prev_entries_by_id.get(cand_eid)
                            if cand_prev is not None and has_distinct_local_account_conflict(
                                e.source_path,
                                str(cand_prev.get("source_path") or ""),
                                game_library_roots=game_library_roots,
                                manifest_source_type=str(cand_prev.get("source_type") or ""),
                            ):
                                continue
                            adopted_id = cand_eid
                            break
                        if adopted_id is not None:
                            break
                if adopted_id:
                    e.entry_id = adopted_id
            if e.entry_id in entry_by_id:
                continue
            entry_by_id[e.entry_id] = e
            if e.selected:
                if e.source_path and _safe_is_dir(Path(e.source_path)):
                    if _paths_overlap(Path(e.source_path), self.destination_root):
                        overlapping_dest.append(e)
                    else:
                        selected_local.append(e)
                elif e.entry_id not in prev_entries_by_id:
                    missing_unbacked.append(e)

        selected_local_ids = {e.entry_id for e in selected_local}
        preserved_prev_items: List[dict] = [
            item
            for eid, item in prev_entries_by_id.items()
            if eid not in selected_local_ids and eid not in purge_set
        ]

        # Weight progress by realistic predicted seconds (distinguishing unchanged vs modified entries)
        same_comp = prev_compression == self.compression_mode
        local_weights: List[float] = []
        for e in selected_local:
            is_unch = (
                same_comp
                and e.entry_id in prev_entries_by_id
                and e.sync_state == SyncState.IN_SYNC
            )
            local_weights.append(
                estimate_entry_work_seconds(
                    size_bytes=e.size_bytes or 0,
                    file_count=e.file_count or 1,
                    is_unchanged=is_unch,
                    compression_mode=self.compression_mode,
                    is_preserved_only=False,
                )
            )
        pres_weights: List[float] = [
            estimate_entry_work_seconds(
                size_bytes=_safe_int(item.get("uncompressed_bytes") or item.get("compressed_bytes"), 0, min_v=0),
                file_count=max(1, _safe_int(item.get("file_count"), 1, min_v=1)),
                is_unchanged=True,
                compression_mode=self.compression_mode,
                is_preserved_only=True,
            )
            for item in preserved_prev_items
        ]
        total_weight = max(0.05, sum(local_weights) + sum(pres_weights))
        completed_weight = 0.0

        # Block any entry that equals, contains, or is inside destination_root (prevents recursive self-backup)
        for e in overlapping_dest:
            msg = (
                f"Cartella esclusa per sicurezza: '{e.source_path}' si sovrappone alla cartella di destinazione "
                f"dei backup '{self.destination_root}' (rischio backup ricorsivo)."
            )
            log("ERROR", f"[{e.name}] {msg}")
            if on_entry_status:
                on_entry_status(e, EntryStatus.ERROR, msg)
            report.results.append(
                GameBackupResult(
                    entry_id=e.entry_id,
                    name=e.name,
                    source_path=e.source_path,
                    root_label=e.root_label,
                    source_type=e.source_type.value,
                    zip_rel_path="",
                    status=EntryStatus.ERROR,
                    errors=[msg],
                )
            )
            report.error_count += 1

        # Handle selected items whose folder disappeared and weren't backed up yet
        for e in missing_unbacked:
            msg = f"Cartella assente: {e.source_path}"
            log("ERROR", f"[{e.name}] {msg}")
            if on_entry_status:
                on_entry_status(e, EntryStatus.MISSING, msg)
            report.results.append(
                GameBackupResult(
                    entry_id=e.entry_id,
                    name=e.name,
                    source_path=e.source_path,
                    root_label=e.root_label,
                    source_type=e.source_type.value,
                    zip_rel_path="",
                    status=EntryStatus.MISSING,
                    errors=[msg],
                )
            )
            report.error_count += 1

        # 1. Process selected local entries
        for idx_local, entry in enumerate(selected_local):
            if self._wait_or_check_cancel(cancel_event, pause_event):
                report.cancelled = True
                break

            w_entry = local_weights[idx_local]
            base_frac = completed_weight / total_weight
            span_frac = w_entry / total_weight
            set_progress(
                base_frac,
                tr("engine.backup_hashing_prog", idx=idx_local + 1, total=len(selected_local), name=entry.name),
            )
            if on_entry_status:
                on_entry_status(entry, EntryStatus.RUNNING, tr("engine.backup_hashing_status"))

            result = self._backup_and_verify_single(
                entry=entry,
                prev_item=prev_entries_by_id.get(entry.entry_id),
                prev_compression=prev_compression,
                cancel_event=cancel_event,
                pause_event=pause_event,
                log=log,
                on_entry_status=on_entry_status,
                progress_cb=lambda sub_frac, txt, bf=base_frac, sf=span_frac: set_progress(
                    bf + (sub_frac * sf), txt
                ),
            )
            if self._wait_or_check_cancel(cancel_event, pause_event):
                report.cancelled = True
                break

            report.results.append(result)
            self._tally_result(report, result)
            completed_weight += w_entry
            set_progress(completed_weight / total_weight, tr("engine.backup_done_item", name=entry.name))

        # 2. Preserve & verify previously backed-up games (e.g. uninstalled or unchecked)
        if not report.cancelled:
            for idx_pres, prev_item in enumerate(preserved_prev_items):
                if self._wait_or_check_cancel(cancel_event, pause_event):
                    report.cancelled = True
                    break

                w_pres = pres_weights[idx_pres]
                eid = str(prev_item.get("entry_id", ""))
                entry_obj = entry_by_id.get(eid)
                name = entry_obj.name if entry_obj else str(prev_item.get("name", eid))
                base_frac = completed_weight / total_weight
                set_progress(base_frac, tr("engine.preserve_prog", name=name))
                if entry_obj and on_entry_status:
                    on_entry_status(entry_obj, EntryStatus.VERIFYING, tr("engine.preserve_status"))

                result = self._preserve_and_verify_previous(prev_item, log=log)
                if entry_obj and on_entry_status:
                    if result.status == EntryStatus.ERROR:
                        on_entry_status(entry_obj, EntryStatus.ERROR, "; ".join(result.errors))
                    elif not (entry_obj.source_path and _safe_is_dir(Path(entry_obj.source_path))):
                        on_entry_status(
                            entry_obj,
                            EntryStatus.ARCHIVED_ONLY,
                            tr("engine.preserved_verified", verified=result.verified_count, total=result.file_count),
                        )
                    else:
                        on_entry_status(
                            entry_obj,
                            EntryStatus.PRESERVED,
                            tr("engine.preserved_verified", verified=result.verified_count, total=result.file_count),
                        )

                report.results.append(result)
                self._tally_result(report, result)
                completed_weight += w_pres
                set_progress(completed_weight / total_weight, tr("engine.verified_item", name=name))

        report.total_entries = len(report.results)

        if report.cancelled:
            log("INFO", tr("engine.cancelled_log"))
            try:
                self._rmtree_resilient(self.staging_dir)
            except OSError:
                pass
            report.duration_seconds = time.monotonic() - start_time
            return report

        # Write manifest inside staging before rotating (keep previous verified archives even if new run errored)
        manifest_entries: List[dict] = []
        for r in report.results:
            if r.zip_rel_path and (r.status != EntryStatus.ERROR or r.reused_from_previous):
                md = r.to_manifest_dict()
                if r.status == EntryStatus.ERROR and r.reused_from_previous:
                    md["status"] = EntryStatus.PRESERVED.value
                    md["errors"] = []
                elif r.reused_from_previous and r.status == EntryStatus.WARNING and not r.warnings:
                    md["status"] = EntryStatus.PRESERVED.value
                manifest_entries.append(md)
        if not manifest_entries:
            msg = tr("engine.no_valid_backup")
            log("WARNING" if (report.error_count == 0 and report.warning_count == 0) else "ERROR", msg)
            report.global_errors.append(msg)
            try:
                self._rmtree_resilient(self.staging_dir)
            except OSError:
                pass
            report.duration_seconds = time.monotonic() - start_time
            return report

        manifest_payload = {
            "version": 2,
            "timestamp": ts_str,
            "machine_id": get_machine_id(),
            "compression_mode": self.compression_mode,
            "total_files_verified": report.total_files_verified,
            "total_uncompressed_bytes": report.total_uncompressed_bytes,
            "total_compressed_bytes": report.total_compressed_bytes,
            "entries": manifest_entries,
        }
        manifest_path = self.staging_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest_payload, ensure_ascii=False, indent=2), encoding="utf-8")

        # Rotate: Precedente_N <- ... <- Precedente_1 <- Corrente <- _InCorso
        set_progress(0.98, tr("engine.rotating_prog"))
        ok_rot, rot_err = self._rotate_snapshots()
        if ok_rot:
            report.rotated = True
            report.committed_manifest = manifest_payload
            if self._last_rotation_warning:
                log("WARNING", self._last_rotation_warning)
            else:
                log("INFO", tr("engine.rotation_done_log"))
            set_progress(1.0, tr("engine.completed_prog"))
        else:
            report.global_errors.append(rot_err)
            log("ERROR", rot_err)
            set_progress(1.0, "Rotazione non completata!")

        report.duration_seconds = time.monotonic() - start_time
        return report

    def _backup_and_verify_single(
        self,
        entry: SaveEntry,
        prev_item: Optional[dict],
        prev_compression: Optional[str],
        cancel_event: Optional[threading.Event],
        log: Callable[[str, str], None],
        on_entry_status: Optional[Callable[[SaveEntry, EntryStatus, str], None]],
        progress_cb: Callable[[float, str], None],
        pause_event: Optional[threading.Event] = None,
    ) -> GameBackupResult:
        source_root = Path(entry.source_path)
        zip_rel = make_zip_rel_path(entry)
        dest_zip = self.staging_dir / zip_rel
        dest_zip.parent.mkdir(parents=True, exist_ok=True)

        # Step 1: Collect and hash all readable files in source_root
        records: List[VerifiedFileRecord] = []
        read_warnings: List[str] = []
        total_uncompressed = 0

        file_paths: List[Tuple[Path, str, int, int]] = []
        stack = [source_root]
        while stack:
            if self._wait_or_check_cancel(cancel_event, pause_event):
                return GameBackupResult(
                    entry_id=entry.entry_id,
                    name=entry.name,
                    source_path=entry.source_path,
                    root_label=entry.root_label,
                    source_type=entry.source_type.value,
                    zip_rel_path="",
                    status=EntryStatus.ERROR,
                    errors=["Annullato"],
                )
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for item in it:
                        if is_reparse_or_link(item):
                            continue
                        if is_ignored_temp_or_safety_dir(item.name) or is_disk_system_junk(item.name):
                            continue
                        try:
                            if item.is_file(follow_symlinks=False):
                                st = item.stat(follow_symlinks=False)
                                rel = os.path.relpath(item.path, source_root).replace("\\", "/")
                                file_paths.append((Path(item.path), rel, st.st_size, st.st_mtime_ns))
                            elif item.is_dir(follow_symlinks=False):
                                stack.append(Path(item.path))
                        except OSError as exc:
                            read_warnings.append(f"Impossibile accedere a '{item.path}': {exc}")
            except OSError as exc:
                read_warnings.append(f"Impossibile leggere cartella '{cur}': {exc}")

        file_paths.sort(key=lambda t: t[1])
        total_files = len(file_paths)
        expected_total_bytes = max(1, sum(t[2] for t in file_paths))
        expect_reuse = (
            prev_item is not None
            and prev_compression == self.compression_mode
            and entry.sync_state == SyncState.IN_SYNC
        )
        hash_phase_span = 0.42 if expect_reuse else 0.14

        for idx, (fpath, rel, size, mtime_ns) in enumerate(file_paths, start=1):
            if self._wait_or_check_cancel(cancel_event, pause_event):
                return GameBackupResult(
                    entry_id=entry.entry_id,
                    name=entry.name,
                    source_path=entry.source_path,
                    root_label=entry.root_label,
                    source_type=entry.source_type.value,
                    zip_rel_path="",
                    status=EntryStatus.ERROR,
                    errors=["Annullato"],
                )
            try:
                digest = sha256_file(fpath)
                records.append(VerifiedFileRecord(rel_path=rel, size=size, mtime_ns=mtime_ns, sha256=digest))
                total_uncompressed += size
            except OSError as exc:
                read_warnings.append(f"File saltato (bloccato o illeggibile) '{rel}': {exc}")
            if idx % 8 == 0 or idx == total_files or size >= 4 * 1024 * 1024:
                b_frac = min(1.0, total_uncompressed / expected_total_bytes)
                f_frac = idx / max(1, total_files)
                progress_cb(
                    hash_phase_span * (0.7 * b_frac + 0.3 * f_frac),
                    f"{entry.name}: hashing {idx}/{total_files}",
                )

        if not records:
            if prev_item is not None and str(prev_item.get("zip_rel_path", "")):
                reason = read_warnings[0] if read_warnings else "cartella locale vuota (0 file)"
                warn_msg = f"Cartella locale vuota o illeggibile ({reason}): conservato il backup precedente in Corrente."
                log("WARNING", f"[{entry.name}] {warn_msg}")
                pres_res = self._preserve_and_verify_previous(prev_item, log=log)
                if read_warnings and pres_res.status != EntryStatus.ERROR:
                    pres_res.status = EntryStatus.WARNING
                    status_detail = f"File locali illeggibili ({read_warnings[0]}): conservato backup precedente"
                else:
                    status_detail = "Conservato backup precedente (cartella locale vuota)"
                if on_entry_status:
                    on_entry_status(entry, pres_res.status, status_detail)
                return pres_res

            if read_warnings:
                err_msg = f"Nessun file leggibile ({read_warnings[0]})"
                log("ERROR", f"[{entry.name}] {err_msg}")
                if on_entry_status:
                    on_entry_status(entry, EntryStatus.ERROR, err_msg)
                return GameBackupResult(
                    entry_id=entry.entry_id,
                    name=entry.name,
                    source_path=entry.source_path,
                    root_label=entry.root_label,
                    source_type=entry.source_type.value,
                    zip_rel_path="",
                    status=EntryStatus.ERROR,
                    warnings=read_warnings,
                    errors=[err_msg],
                )

            empty_msg = "Cartella salvataggi vuota (0 file): nessun archivio creato."
            log("WARNING", f"[{entry.name}] {empty_msg}")
            if on_entry_status:
                on_entry_status(entry, EntryStatus.WARNING, "Cartella vuota (0 file)")
            return GameBackupResult(
                entry_id=entry.entry_id,
                name=entry.name,
                source_path=entry.source_path,
                root_label=entry.root_label,
                source_type=entry.source_type.value,
                zip_rel_path="",
                status=EntryStatus.WARNING,
                warnings=[empty_msg],
            )

        # Step 2: Check if identical to previous verified Corrente archive (and standalone ZIP, same compression)
        if (
            prev_item is not None
            and not prev_item.get("zip_subpath")
            and not read_warnings
            and prev_compression == self.compression_mode
            and self._records_match_previous(records, prev_item)
        ):
            prev_zip_rel = str(prev_item.get("zip_rel_path", ""))
            prev_zip_path = safe_snapshot_zip_path(self.current_dir, prev_zip_rel)
            if prev_zip_path is not None and _safe_is_file(prev_zip_path):
                try:
                    if on_entry_status:
                        on_entry_status(entry, EntryStatus.VERIFYING, tr("engine.unchanged_verifying"))
                    progress_cb(0.6, tr("engine.unchanged_copying", name=entry.name))
                    shutil.copy2(prev_zip_path, dest_zip)
                    ok, vcount, verrs = verify_zip_against_records(dest_zip, records)
                    if ok:
                        comp_size = dest_zip.stat().st_size
                        detail = tr("engine.unchanged_verified", verified=vcount, total=len(records))
                        if on_entry_status:
                            on_entry_status(entry, EntryStatus.UNCHANGED, detail)
                        log("INFO", f"[{entry.name}] {detail}")
                        return GameBackupResult(
                            entry_id=entry.entry_id,
                            name=entry.name,
                            source_path=entry.source_path,
                            root_label=entry.root_label,
                            source_type=entry.source_type.value,
                            zip_rel_path=zip_rel,
                            status=EntryStatus.UNCHANGED,
                            file_count=len(records),
                            verified_count=vcount,
                            uncompressed_bytes=total_uncompressed,
                            compressed_bytes=comp_size,
                            reused_from_previous=True,
                            appid=entry.appid,
                            machine_id=str(prev_item.get("machine_id") or get_machine_id()),
                            updated_at=str(prev_item.get("updated_at") or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                            latest_mtime_ns=max((r.mtime_ns for r in records), default=0),
                            warnings=[],
                            files=records,
                        )
                    else:
                        log(
                            "WARNING",
                            f"[{entry.name}] Archivio precedente non ha superato la verifica, ricreo da zero: {'; '.join(verrs)}",
                        )
                        if _safe_exists(dest_zip):
                            dest_zip.unlink()
                except ZIP_READ_ERRORS:
                    if _safe_exists(dest_zip):
                        try:
                            dest_zip.unlink()
                        except OSError:
                            pass

        # Step 3: Compress with maximum compression into staging temp zip
        tmp_zip = dest_zip.with_suffix(".tmp.zip")
        if _safe_exists(tmp_zip):
            tmp_zip.unlink()

        zip_kwargs: dict
        if self.compression_mode == "lzma":
            zip_kwargs = {"compression": zipfile.ZIP_LZMA}
        else:
            zip_kwargs = {"compression": zipfile.ZIP_DEFLATED, "compresslevel": 9}

        written_records: List[VerifiedFileRecord] = []
        compressed_so_far_bytes = 0
        total_rec_bytes = max(1, total_uncompressed)
        was_cancelled_in_zip = False
        has_orphan_member = False
        if on_entry_status:
            on_entry_status(entry, EntryStatus.RUNNING, tr("engine.compressing_status", count=len(records)))
        try:
            with zipfile.ZipFile(tmp_zip, "w", allowZip64=True, **zip_kwargs) as zf:
                for idx, rec in enumerate(records, start=1):
                    if self._wait_or_check_cancel(cancel_event, pause_event):
                        was_cancelled_in_zip = True
                        break
                    fpath = source_root / rec.rel_path
                    dst_opened = False
                    try:
                        st = fpath.stat()
                        dt = _safe_zip_datetime(st.st_mtime)
                        zinfo = zipfile.ZipInfo(filename=rec.rel_path, date_time=dt)
                        zinfo.external_attr = (st.st_mode & 0xFFFF) << 16
                        if self.compression_mode == "lzma":
                            zinfo.compress_type = zipfile.ZIP_LZMA
                        else:
                            zinfo.compress_type = zipfile.ZIP_DEFLATED

                        # Compute SHA-256 while writing exact compressed bytes so TOCTOU is also caught!
                        h_live = hashlib.sha256()
                        actual_written_size = 0
                        with open(fpath, "rb") as src_f:
                            # Pre-read first chunk before opening zf member so locked files don't create orphan members
                            first_chunk = src_f.read(CHUNK_SIZE)
                            dst_opened = True
                            with zf.open(zinfo, "w", force_zip64=True) as dst_f:
                                chunk = first_chunk
                                while chunk:
                                    if self._wait_or_check_cancel(cancel_event, pause_event):
                                        was_cancelled_in_zip = True
                                        break
                                    h_live.update(chunk)
                                    actual_written_size += len(chunk)
                                    compressed_so_far_bytes += len(chunk)
                                    dst_f.write(chunk)
                                    if actual_written_size >= 2 * CHUNK_SIZE:
                                        b_frac = min(1.0, compressed_so_far_bytes / total_rec_bytes)
                                        f_frac = (idx - 0.5) / max(1, len(records))
                                        progress_cb(
                                            0.14 + 0.71 * (0.8 * b_frac + 0.2 * f_frac),
                                            tr(
                                                "engine.compressing_prog_bytes",
                                                name=entry.name,
                                                idx=idx,
                                                total=len(records),
                                                done=format_bytes(compressed_so_far_bytes),
                                                total_bytes=format_bytes(total_rec_bytes),
                                            ),
                                        )
                                    chunk = src_f.read(CHUNK_SIZE)
                        if was_cancelled_in_zip or (cancel_event is not None and cancel_event.is_set()):
                            was_cancelled_in_zip = True
                            break

                        written_records.append(
                            VerifiedFileRecord(
                                rel_path=rec.rel_path,
                                size=actual_written_size,
                                mtime_ns=rec.mtime_ns,
                                sha256=h_live.hexdigest(),
                            )
                        )
                    except OSError as exc:
                        if dst_opened:
                            has_orphan_member = True
                        read_warnings.append(f"Errore compressione '{rec.rel_path}': {exc}")

                    if idx % 5 == 0 or idx == len(records):
                        b_frac = min(1.0, compressed_so_far_bytes / total_rec_bytes)
                        f_frac = idx / max(1, len(records))
                        progress_cb(
                            0.14 + 0.71 * (0.8 * b_frac + 0.2 * f_frac),
                            tr("engine.compressing_prog", name=entry.name, idx=idx, total=len(records)),
                        )

            if was_cancelled_in_zip or (cancel_event is not None and cancel_event.is_set()):
                if _safe_exists(tmp_zip):
                    try:
                        tmp_zip.unlink()
                    except OSError:
                        pass
                return GameBackupResult(
                    entry_id=entry.entry_id,
                    name=entry.name,
                    source_path=entry.source_path,
                    root_label=entry.root_label,
                    source_type=entry.source_type.value,
                    zip_rel_path="",
                    status=EntryStatus.ERROR,
                    errors=["Annullato"],
                )

            if not written_records:
                if _safe_exists(tmp_zip):
                    try:
                        tmp_zip.unlink()
                    except OSError:
                        pass
                if prev_item is not None and str(prev_item.get("zip_rel_path", "")):
                    pres_res = self._preserve_and_verify_previous(prev_item, log=log)
                    if pres_res.status != EntryStatus.ERROR and read_warnings:
                        pres_res.status = EntryStatus.WARNING
                        warn_detail = f"File locali illeggibili ({read_warnings[0]}): conservato archivio precedente"
                        log("WARNING", f"[{entry.name}] {warn_detail}")
                        if on_entry_status:
                            on_entry_status(entry, EntryStatus.WARNING, warn_detail)
                    elif pres_res.status == EntryStatus.ERROR and on_entry_status:
                        on_entry_status(entry, EntryStatus.ERROR, "; ".join(pres_res.errors))
                    return pres_res
                err_msg = f"Impossibile comprimere i file ({read_warnings[0] if read_warnings else 'nessun file scritto'})"
                if on_entry_status:
                    on_entry_status(entry, EntryStatus.ERROR, err_msg)
                return GameBackupResult(
                    entry_id=entry.entry_id,
                    name=entry.name,
                    source_path=entry.source_path,
                    root_label=entry.root_label,
                    source_type=entry.source_type.value,
                    zip_rel_path="",
                    status=EntryStatus.ERROR,
                    warnings=read_warnings,
                    errors=[err_msg],
                )

            # If a mid-stream read error left an incomplete member inside tmp_zip, repack cleanly with only written_records
            if has_orphan_member and written_records:
                repack_zip = dest_zip.with_suffix(".repack.zip")
                valid_names = {r.rel_path for r in written_records}
                try:
                    with zipfile.ZipFile(tmp_zip, "r") as zin, zipfile.ZipFile(
                        repack_zip, "w", allowZip64=True, **zip_kwargs
                    ) as zout:
                        for item_info in zin.infolist():
                            if item_info.filename in valid_names:
                                with zin.open(item_info, "r") as s_in, zout.open(item_info, "w", force_zip64=True) as d_out:
                                    shutil.copyfileobj(s_in, d_out, CHUNK_SIZE)
                    self._rename_resilient(repack_zip, tmp_zip)
                finally:
                    if _safe_exists(repack_zip):
                        try:
                            repack_zip.unlink()
                        except OSError:
                            pass
            self._rename_resilient(tmp_zip, dest_zip)
        except ZIP_READ_ERRORS as exc:
            err_msg = f"Errore creazione archivio ZIP: {exc}"
            log("ERROR", f"[{entry.name}] {err_msg}")
            if _safe_exists(tmp_zip):
                try:
                    tmp_zip.unlink()
                except OSError:
                    pass
            if prev_item is not None and str(prev_item.get("zip_rel_path", "")):
                pres_res = self._preserve_and_verify_previous(prev_item, log=log)
                if pres_res.status != EntryStatus.ERROR:
                    pres_res.status = EntryStatus.ERROR
                    pres_res.errors = [err_msg]
                    log("WARNING", f"[{entry.name}] Archivio precedente verificato conservato in Corrente.")
                    if on_entry_status:
                        on_entry_status(entry, EntryStatus.ERROR, f"{err_msg} (archivio precedente conservato)")
                    return pres_res
            if on_entry_status:
                on_entry_status(entry, EntryStatus.ERROR, err_msg)
            return GameBackupResult(
                entry_id=entry.entry_id,
                name=entry.name,
                source_path=entry.source_path,
                root_label=entry.root_label,
                source_type=entry.source_type.value,
                zip_rel_path="",
                status=EntryStatus.ERROR,
                warnings=read_warnings,
                errors=[err_msg],
            )

        # Step 4: Full ZIP + SHA-256 verification
        if on_entry_status:
            on_entry_status(entry, EntryStatus.VERIFYING, tr("engine.verifying_sha_status", count=len(written_records)))
        progress_cb(0.85, tr("engine.verifying_sha_prog", name=entry.name))

        ok_ver, verified_count, ver_errors = verify_zip_against_records(dest_zip, written_records)
        if not ok_ver:
            for ve in ver_errors:
                log("ERROR", f"[{entry.name}] VERIFICA FALLITA: {ve}")
            try:
                if _safe_exists(dest_zip):
                    dest_zip.unlink()
            except OSError:
                pass
            err_summary = "; ".join(ver_errors)
            if prev_item is not None and str(prev_item.get("zip_rel_path", "")):
                pres_res = self._preserve_and_verify_previous(prev_item, log=log)
                if pres_res.status != EntryStatus.ERROR:
                    pres_res.status = EntryStatus.ERROR
                    pres_res.errors = list(ver_errors)
                    log("WARNING", f"[{entry.name}] Archivio precedente verificato conservato in Corrente.")
                    if on_entry_status:
                        on_entry_status(
                            entry,
                            EntryStatus.ERROR,
                            f"Verifica fallita (archivio precedente conservato): {err_summary}",
                        )
                    return pres_res
            if on_entry_status:
                on_entry_status(entry, EntryStatus.ERROR, f"Verifica fallita: {err_summary}")
            return GameBackupResult(
                entry_id=entry.entry_id,
                name=entry.name,
                source_path=entry.source_path,
                root_label=entry.root_label,
                source_type=entry.source_type.value,
                zip_rel_path="",
                status=EntryStatus.ERROR,
                file_count=len(written_records),
                verified_count=verified_count,
                warnings=read_warnings,
                errors=ver_errors,
            )

        comp_size = dest_zip.stat().st_size
        final_uncomp = sum(r.size for r in written_records)

        if read_warnings:
            for w in read_warnings:
                log("WARNING", f"[{entry.name}] {w}")
            # Avoid hybrid multi-session ZIPs ([C1]): preserve prev_item ONLY if prev_item was complete
            # (not prev_item.get("warnings")) AND every readable file in written_records is unchanged in prev_item.
            can_preserve_prev = (
                prev_item is not None
                and bool(str(prev_item.get("zip_rel_path", "")))
                and not prev_item.get("warnings")
                and self._written_records_subset_of_previous(written_records, prev_item)
            )
            if can_preserve_prev:
                partial_bak = dest_zip.with_suffix(".partial.zip")
                parked_partial = False
                try:
                    if _safe_is_file(dest_zip):
                        if _safe_exists(partial_bak):
                            partial_bak.unlink()
                        self._rename_resilient(dest_zip, partial_bak)
                        parked_partial = True
                except OSError:
                    parked_partial = False
                pres_res = self._preserve_and_verify_previous(prev_item, log=log)
                if pres_res.status != EntryStatus.ERROR:
                    if parked_partial and _safe_exists(partial_bak):
                        try:
                            partial_bak.unlink()
                        except OSError:
                            pass
                    pres_res.status = EntryStatus.WARNING
                    log(
                        "WARNING",
                        f"[{entry.name}] Alcuni file erano bloccati: conservato l'archivio precedente completo.",
                    )
                    if on_entry_status:
                        on_entry_status(
                            entry,
                            EntryStatus.WARNING,
                            tr("engine.locked_kept_prev", count=len(read_warnings)),
                        )
                    return pres_res
                # Previous archive was missing or corrupted: restore our newly verified partial ZIP onto dest_zip
                if parked_partial and _safe_is_file(partial_bak):
                    try:
                        if _safe_exists(dest_zip):
                            dest_zip.unlink()
                        self._rename_resilient(partial_bak, dest_zip)
                    except OSError as exc:
                        err_msg = f"Impossibile ripristinare archivio parziale dopo fallback fallito: {exc}"
                        log("ERROR", f"[{entry.name}] {err_msg}")
                        if on_entry_status:
                            on_entry_status(entry, EntryStatus.ERROR, err_msg)
                        return GameBackupResult(
                            entry_id=entry.entry_id,
                            name=entry.name,
                            source_path=entry.source_path,
                            root_label=entry.root_label,
                            source_type=entry.source_type.value,
                            zip_rel_path="",
                            status=EntryStatus.ERROR,
                            warnings=read_warnings,
                            errors=[err_msg],
                        )
            detail = tr(
                "engine.verified_partial",
                verified=verified_count,
                total=len(written_records),
                skipped=len(read_warnings),
            )
            status = EntryStatus.WARNING
        else:
            detail = tr(
                "engine.verified_ok",
                verified=verified_count,
                total=len(written_records),
                size=format_bytes(comp_size),
            )
            status = EntryStatus.OK
            log("INFO", f"[{entry.name}] {detail}")

        if on_entry_status:
            on_entry_status(entry, status, detail)

        return GameBackupResult(
            entry_id=entry.entry_id,
            name=entry.name,
            source_path=entry.source_path,
            root_label=entry.root_label,
            source_type=entry.source_type.value,
            zip_rel_path=zip_rel,
            status=status,
            file_count=len(written_records),
            verified_count=verified_count,
            uncompressed_bytes=final_uncomp,
            compressed_bytes=comp_size,
            appid=entry.appid,
            machine_id=get_machine_id(),
            updated_at=datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            latest_mtime_ns=max((r.mtime_ns for r in written_records), default=0),
            warnings=read_warnings,
            files=written_records,
        )

    def _preserve_and_verify_previous(
        self,
        prev_item: dict,
        log: Callable[[str, str], None],
    ) -> GameBackupResult:
        eid = str(prev_item.get("entry_id", ""))
        name = str(prev_item.get("name", eid))
        source_path = str(prev_item.get("source_path", ""))
        root_label = str(prev_item.get("root_label", "Backup"))
        source_type = str(prev_item.get("source_type", "Sistema"))
        zip_rel = str(prev_item.get("zip_rel_path", ""))
        raw_subpath = str(prev_item.get("zip_subpath", "") or "").replace("\\", "/").strip("/")
        zip_subpath = normalize_manifest_rel_path(raw_subpath) if raw_subpath else ""
        if raw_subpath and not zip_subpath:
            err = f"Sottopercorso archivio non valido per gioco conservato: {raw_subpath}"
            log("ERROR", f"[{name}] {err}")
            return GameBackupResult(
                entry_id=eid,
                name=name,
                source_path=source_path,
                root_label=root_label,
                source_type=source_type,
                zip_rel_path="",
                status=EntryStatus.ERROR,
                errors=[err],
            )
        appid = prev_item.get("appid")
        raw_files = prev_item.get("files")
        expected_records = [
            VerifiedFileRecord.from_dict(f)
            for f in (raw_files if isinstance(raw_files, list) else [])
            if isinstance(f, dict) and f.get("rel_path")
        ]
        prev_warnings = [str(w) for w in (prev_item.get("warnings") or []) if w]

        src_zip = safe_snapshot_zip_path(self.current_dir, zip_rel)
        if zip_subpath:
            out_zip_rel = f"{sanitize_filename(source_type, 'Altro')}/{sanitize_filename(name, eid)}__{eid[:6]}.zip"
        else:
            out_zip_rel = zip_rel
        dst_zip = safe_snapshot_zip_path(self.staging_dir, out_zip_rel)

        if src_zip is None or dst_zip is None or not _safe_is_file(src_zip):
            err = f"Archivio precedente mancante o percorso non valido per gioco conservato: {zip_rel}"
            log("ERROR", f"[{name}] {err}")
            return GameBackupResult(
                entry_id=eid,
                name=name,
                source_path=source_path,
                root_label=root_label,
                source_type=source_type,
                zip_rel_path="",
                status=EntryStatus.ERROR,
                errors=[err],
            )
        dst_zip.parent.mkdir(parents=True, exist_ok=True)

        try:
            if zip_subpath:
                sub_prefix = f"{zip_subpath}/"
                comp_const = zipfile.ZIP_LZMA if self.compression_mode == "lzma" else zipfile.ZIP_DEFLATED
                z_kwargs = {"compresslevel": 9} if comp_const == zipfile.ZIP_DEFLATED else {}
                tmp_dst = dst_zip.with_suffix(".tmp.zip")
                expected_size_map = {r.rel_path: max(0, int(r.size)) for r in expected_records if r.rel_path}
                total_copied = 0
                try:
                    with zipfile.ZipFile(src_zip, "r") as s_zf, zipfile.ZipFile(
                        tmp_dst, "w", compression=comp_const, allowZip64=True, **z_kwargs
                    ) as d_zf:
                        for info in sorted(s_zf.infolist(), key=lambda x: x.filename):
                            if info.is_dir():
                                continue
                            raw_fn = info.filename.replace("\\", "/")
                            if raw_fn.startswith("/") or ":" in raw_fn:
                                continue
                            norm_fn = normalize_manifest_rel_path(raw_fn)
                            if not norm_fn or not norm_fn.startswith(sub_prefix):
                                continue
                            rel_out = norm_fn[len(sub_prefix) :]
                            if not rel_out:
                                continue
                            if expected_size_map and rel_out not in expected_size_map:
                                raise zipfile.BadZipFile(f"File inatteso nell'archivio conservato: {rel_out}")
                            member_cap = expected_size_map.get(rel_out, MAX_UNVERIFIED_MEMBER_BYTES)
                            if info.file_size > member_cap:
                                raise zipfile.BadZipFile(
                                    f"Dimensione file '{rel_out}' oltre il limite atteso ({member_cap} B)"
                                )
                            dt = info.date_time if (1980 <= info.date_time[0] <= 2107) else (1980, 1, 1, 0, 0, 0)
                            zinfo = zipfile.ZipInfo(filename=rel_out, date_time=dt)
                            zinfo.compress_type = comp_const
                            copied = 0
                            with s_zf.open(info, "r") as r_st, d_zf.open(zinfo, "w", force_zip64=True) as w_st:
                                while True:
                                    read_n = min(CHUNK_SIZE, (member_cap - copied) + 1)
                                    chunk = r_st.read(read_n)
                                    if not chunk:
                                        break
                                    if copied + len(chunk) > member_cap:
                                        raise zipfile.BadZipFile(
                                            f"Dimensione file '{rel_out}' oltre il limite atteso ({member_cap} B)"
                                        )
                                    if not expected_size_map and (total_copied + len(chunk)) > MAX_UNVERIFIED_ENTRY_BYTES:
                                        raise zipfile.BadZipFile(
                                            f"Limite dimensione totale sicurezza superato per '{name}'"
                                        )
                                    w_st.write(chunk)
                                    copied += len(chunk)
                                    total_copied += len(chunk)
                    os.replace(tmp_dst, dst_zip)
                finally:
                    if _safe_exists(tmp_dst):
                        tmp_dst.unlink(missing_ok=True)
            else:
                shutil.copy2(src_zip, dst_zip)
        except ZIP_READ_ERRORS as exc:
            err = f"Impossibile copiare archivio conservato: {exc}"
            log("ERROR", f"[{name}] {err}")
            return GameBackupResult(
                entry_id=eid,
                name=name,
                source_path=source_path,
                root_label=root_label,
                source_type=source_type,
                zip_rel_path="",
                status=EntryStatus.ERROR,
                errors=[err],
            )

        ok, vcount, verrs = verify_zip_against_records(dst_zip, expected_records)
        if not ok:
            for ve in verrs:
                log("ERROR", f"[{name}] Archivio conservato corrotto: {ve}")
            try:
                dst_zip.unlink()
            except OSError:
                pass
            return GameBackupResult(
                entry_id=eid,
                name=name,
                source_path=source_path,
                root_label=root_label,
                source_type=source_type,
                zip_rel_path="",
                status=EntryStatus.ERROR,
                file_count=len(expected_records),
                verified_count=vcount,
                errors=verrs,
            )

        comp_size = dst_zip.stat().st_size
        uncomp_size = sum(r.size for r in expected_records)
        log("INFO", f"[{name}] Conservato & verificato ({vcount}/{len(expected_records)} file)")
        return GameBackupResult(
            entry_id=eid,
            name=name,
            source_path=source_path,
            root_label=root_label,
            source_type=source_type,
            zip_rel_path=out_zip_rel,
            status=EntryStatus.PRESERVED,
            file_count=len(expected_records),
            verified_count=vcount,
            uncompressed_bytes=uncomp_size,
            compressed_bytes=comp_size,
            reused_from_previous=True,
            appid=appid,
            machine_id=str(prev_item.get("machine_id") or "") or None,
            updated_at=str(prev_item.get("updated_at") or "") or None,
            latest_mtime_ns=_safe_int(prev_item.get("latest_mtime_ns"), 0, min_v=0)
            or max((r.mtime_ns for r in expected_records), default=0),
            warnings=prev_warnings,
            files=expected_records,
        )

    @staticmethod
    def _written_records_subset_of_previous(
        written_records: List[VerifiedFileRecord],
        prev_item: dict,
    ) -> bool:
        prev_files = prev_item.get("files")
        if not isinstance(prev_files, list) or not prev_files:
            return False
        prev_map: Dict[str, Tuple[int, str]] = {}
        for f in prev_files:
            if not isinstance(f, dict) or not f.get("rel_path"):
                continue
            rel_norm = normalize_manifest_rel_path(str(f["rel_path"]))
            if not rel_norm:
                continue
            prev_map[normalize_manifest_rel_case_key(rel_norm)] = (
                _safe_int(f.get("size"), -1),
                str(f.get("sha256") or ""),
            )
        if not prev_map:
            return False
        for rec in written_records:
            rel_norm = normalize_manifest_rel_path(rec.rel_path)
            if not rel_norm:
                return False
            old = prev_map.get(normalize_manifest_rel_case_key(rel_norm))
            if old is None or old[0] != rec.size or old[1] != rec.sha256:
                return False
        return True

    @staticmethod
    def _records_match_previous(records: List[VerifiedFileRecord], prev_item: dict) -> bool:
        prev_files = prev_item.get("files")
        if not isinstance(prev_files, list) or len(prev_files) != len(records):
            return False
        prev_map: Dict[str, Tuple[int, str]] = {}
        for f in prev_files:
            if not isinstance(f, dict) or not f.get("rel_path"):
                return False
            rel_k = normalize_manifest_rel_path(str(f["rel_path"]))
            if not rel_k:
                return False
            prev_map[rel_k] = (_safe_int(f.get("size"), -1), str(f.get("sha256") or ""))
        for rec in records:
            rel_k = normalize_manifest_rel_path(rec.rel_path)
            old = prev_map.get(rel_k) if rel_k else None
            if old is None or old[0] != rec.size or old[1] != rec.sha256:
                return False
        return True

    @staticmethod
    def _tally_result(report: BackupRunReport, result: GameBackupResult) -> None:
        report.total_files_verified += result.verified_count
        report.total_uncompressed_bytes += result.uncompressed_bytes
        report.total_compressed_bytes += result.compressed_bytes
        if result.status == EntryStatus.OK:
            report.ok_count += 1
        elif result.status in (EntryStatus.UNCHANGED, EntryStatus.PRESERVED):
            report.unchanged_count += 1
        elif result.status == EntryStatus.WARNING:
            report.warning_count += 1
        elif result.status in (EntryStatus.ERROR, EntryStatus.MISSING):
            report.error_count += 1

    def _rotate_snapshots(self) -> Tuple[bool, str]:
        """Rotate Precedente_N <- ... <- Precedente_1 <- Corrente <- _InCorso non-destructively with rollback."""
        self._last_rotation_warning = ""
        moves_done: List[Tuple[Path, Path]] = []
        trash_dirs: List[Path] = []
        old_current_tmp = self.destination_root / "_OldCurrent_Tmp"
        rot_key = mark_rotation_active(self.destination_root)
        try:
            prot_err = self._protect_old_current_tmp()
            if prot_err:
                return False, prot_err

            # 1. Move Corrente to a temporary slot FIRST so a locked Corrente never destroys Precedente_N
            if _safe_exists(self.current_dir):
                if _safe_exists(old_current_tmp):
                    if _is_valid_manifest_file(old_current_tmp / "manifest.json"):
                        return False, "Impossibile ruotare: '_OldCurrent_Tmp' contiene già uno snapshot valido."
                    self._rmtree_resilient(old_current_tmp)
                self._rename_resilient(self.current_dir, old_current_tmp)
                moves_done.append((self.current_dir, old_current_tmp))

            # 2. Park oldest slot(s) into temporary _Trash_* paths instead of deleting before commit
            for idx in range(self.keep_previous_count, 11):
                old_slot = self.previous_dir(idx)
                if _safe_exists(old_slot):
                    trash_slot = self.destination_root / f"_Trash_Prev_{idx}"
                    if _safe_exists(trash_slot):
                        self._rmtree_resilient(trash_slot)
                    self._rename_resilient(old_slot, trash_slot)
                    moves_done.append((old_slot, trash_slot))
                    trash_dirs.append(trash_slot)

            # 3. Shift Precedente_{k} -> Precedente_{k+1}
            for idx in range(self.keep_previous_count - 1, 0, -1):
                src_slot = self.previous_dir(idx)
                dst_slot = self.previous_dir(idx + 1)
                if _safe_exists(src_slot):
                    self._rename_resilient(src_slot, dst_slot)
                    moves_done.append((src_slot, dst_slot))

            # 4. Commit _InCorso -> Corrente and _OldCurrent_Tmp -> Precedente_1
            self._rename_resilient(self.staging_dir, self.current_dir)
            moves_done.append((self.staging_dir, self.current_dir))

            if _safe_exists(old_current_tmp):
                self._rename_resilient(old_current_tmp, self.previous_dir(1))
                moves_done.append((old_current_tmp, self.previous_dir(1)))

            # 5. Now that Corrente is safely committed, delete parked old slots best-effort
            for tdir in trash_dirs:
                try:
                    self._rmtree_resilient(tdir)
                except OSError:
                    pass
            return True, ""
        except OSError as exc:
            # [A10] If _InCorso -> Corrente already committed validly and only a trailing step
            # (e.g. _OldCurrent_Tmp -> Precedente_1) failed, keep the new Corrente intact and warn.
            if not _safe_exists(self.staging_dir) and _is_valid_manifest_file(self.current_dir / "manifest.json"):
                for tdir in trash_dirs:
                    try:
                        self._rmtree_resilient(tdir)
                    except OSError:
                        pass
                self._last_rotation_warning = (
                    f"Corrente aggiornato, ma spostamento di '_OldCurrent_Tmp' non riuscito ({exc}); "
                    "verrà recuperato al prossimo avvio."
                )
                return True, ""
            # Roll back every rename in reverse order so Corrente and all Precedente_* slots stay intact
            for orig_src, moved_dst in reversed(moves_done):
                if _safe_exists(moved_dst) and not _safe_exists(orig_src):
                    try:
                        self._rename_resilient(moved_dst, orig_src, retries=2)
                    except OSError:
                        pass
            return (
                False,
                f"Errore durante la rotazione delle cartelle (possibile file bloccato da OneDrive o Esplora Risorse): {exc}. "
                f"I nuovi file verificati sono comunque al sicuro in '{self.staging_dir}'.",
            )
        finally:
            unmark_rotation_active(rot_key)

    @staticmethod
    def _rename_resilient(src: Path, dst: Path, retries: int = 5) -> None:
        last_exc: Optional[OSError] = None
        for attempt in range(retries):
            try:
                os.replace(src, dst)
                return
            except OSError as exc:
                last_exc = exc
                time.sleep(0.35 * (attempt + 1))
        if last_exc is not None:
            raise last_exc

    @staticmethod
    def _rmtree_resilient(path: Path, retries: int = 4) -> None:
        def _clear_readonly(func, p, exc) -> None:
            if isinstance(exc, PermissionError):
                try:
                    os.chmod(p, stat.S_IWRITE)
                    func(p)
                    return
                except OSError:
                    pass
            raise exc

        last_exc: Optional[OSError] = None
        for attempt in range(retries):
            try:
                if _safe_exists(path):
                    shutil.rmtree(path, onexc=_clear_readonly)
                return
            except OSError as exc:
                last_exc = exc
                time.sleep(0.35 * (attempt + 1))
        if last_exc is not None:
            raise last_exc


def remove_entry_from_current_backup(
    destination_root: Path | str,
    entry_id: str,
    *,
    source_path: Optional[str] = None,
    game_library_roots: Optional[List[str]] = None,
) -> Tuple[bool, str]:
    """Remove a single entry (or a virtual expanded legacy Minecraft world slice) from Corrente/manifest.json."""
    current_dir = Path(destination_root) / CURRENT_DIR_NAME
    manifest_path = current_dir / "manifest.json"
    manifest, load_err = load_manifest_status(current_dir, allow_recovery=True, retries=5)
    if load_err is not None:
        return False, load_err
    if manifest is None:
        return True, "Nessun manifest Corrente presente."

    raw_entries = manifest.get("entries")
    entries = [i for i in raw_entries if isinstance(i, dict)] if isinstance(raw_entries, list) else []
    target_exact_keys = set(_exact_match_keys(source_path, game_library_roots)) if source_path else set()
    target_keys = set(_cross_pc_match_keys(source_path, game_library_roots)) if source_path else set()

    kept: List[dict] = []
    removed_item: Optional[dict] = None
    for item in entries:
        if str(item.get("entry_id") or "") == entry_id:
            removed_item = item
        else:
            kept.append(item)

    if removed_item is None and target_exact_keys:
        new_kept_exact: List[dict] = []
        for item in kept:
            if removed_item is None:
                item_exact_keys = set(_exact_match_keys(str(item.get("source_path") or ""), game_library_roots))
                if target_exact_keys & item_exact_keys:
                    removed_item = item
                    continue
            new_kept_exact.append(item)
        kept = new_kept_exact

    if removed_item is None and target_keys:
        new_kept_cross: List[dict] = []
        for item in kept:
            if removed_item is None:
                raw_isp = str(item.get("source_path") or "")
                # Never delete a different explicit Steam account / Bedrock XUID via fuzzy fallback
                if not (
                    source_path
                    and (
                        has_distinct_local_account_conflict(
                            source_path, raw_isp, game_library_roots=game_library_roots
                        )
                        or _has_explicit_account_mismatch(source_path, raw_isp)
                    )
                ):
                    item_keys = set(_cross_pc_match_keys(raw_isp, game_library_roots))
                    if target_keys & item_keys:
                        removed_item = item
                        continue
            new_kept_cross.append(item)
        kept = new_kept_cross

    if removed_item is None:
        # Check if entry_id (or source_path) matches a virtual per-world slice expanded from a legacy monolithic Minecraft archive
        expanded, _ = expand_legacy_minecraft_manifest(manifest, snapshot_dir=current_dir)
        virtual_child = None
        if expanded and isinstance(expanded.get("entries"), list):
            for vitem in expanded["entries"]:
                if not isinstance(vitem, dict):
                    continue
                if str(vitem.get("entry_id") or "") == entry_id:
                    virtual_child = vitem
                    break
            if virtual_child is None and target_exact_keys:
                for vitem in expanded["entries"]:
                    if not isinstance(vitem, dict):
                        continue
                    vk_ex = set(_exact_match_keys(str(vitem.get("source_path") or ""), game_library_roots))
                    if target_exact_keys & vk_ex:
                        virtual_child = vitem
                        break
            if virtual_child is None and target_keys:
                for vitem in expanded["entries"]:
                    if not isinstance(vitem, dict):
                        continue
                    raw_vsp = str(vitem.get("source_path") or "")
                    if source_path and (
                        has_distinct_local_account_conflict(
                            source_path, raw_vsp, game_library_roots=game_library_roots
                        )
                        or _has_explicit_account_mismatch(source_path, raw_vsp)
                    ):
                        continue
                    vk = set(_cross_pc_match_keys(raw_vsp, game_library_roots))
                    if target_keys & vk:
                        virtual_child = vitem
                        break
        if virtual_child is not None and virtual_child.get("legacy_parent_entry_id") and virtual_child.get("zip_subpath"):
            parent_id = str(virtual_child["legacy_parent_entry_id"])
            sub_prefix = str(virtual_child["zip_subpath"]).replace("\\", "/").strip("/") + "/"
            new_kept: List[dict] = []
            for item in entries:
                if str(item.get("entry_id") or "") != parent_id:
                    new_kept.append(item)
                    continue
                orig_files = item.get("files") if isinstance(item.get("files"), list) else []
                rem_files = [
                    f
                    for f in orig_files
                    if not (
                        isinstance(f, dict)
                        and normalize_manifest_rel_path(str(f.get("rel_path") or "")).startswith(sub_prefix)
                    )
                ]
                classified = classify_legacy_minecraft_container(str(item.get("source_path") or ""))
                has_remaining_world_bucket = False
                if classified is not None and rem_files:
                    ckind = classified[0]
                    has_remaining_world_bucket = any(
                        _bucket_legacy_member(ckind, normalize_manifest_rel_path(str(f.get("rel_path") or "")))
                        is not None
                        for f in rem_files
                        if isinstance(f, dict)
                    )
                if rem_files and has_remaining_world_bucket:
                    updated_parent = dict(item)
                    updated_parent["files"] = rem_files
                    updated_parent["file_count"] = len(rem_files)
                    updated_parent["verified_count"] = len(rem_files)
                    updated_parent["uncompressed_bytes"] = sum(
                        _safe_int(f.get("size"), 0, min_v=0) for f in rem_files if isinstance(f, dict)
                    )
                    new_kept.append(updated_parent)
                else:
                    removed_item = item
            kept = new_kept
        else:
            return True, "Voce non presente in Corrente."

    manifest["entries"] = kept
    manifest["total_files_verified"] = sum(_safe_int(i.get("verified_count"), 0, min_v=0) for i in kept)
    manifest["total_uncompressed_bytes"] = sum(_safe_int(i.get("uncompressed_bytes"), 0, min_v=0) for i in kept)
    manifest["total_compressed_bytes"] = sum(_safe_int(i.get("compressed_bytes"), 0, min_v=0) for i in kept)

    # Atomically commit manifest.json FIRST so a failed write never leaves a dangling reference to a deleted ZIP
    tmp = manifest_path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        BackupEngine._rename_resilient(tmp, manifest_path, retries=5)
    except OSError as exc:
        try:
            if _safe_exists(tmp):
                tmp.unlink()
        except OSError:
            pass
        return False, f"Impossibile aggiornare manifest Corrente: {exc}"

    if removed_item is not None:
        zip_rel = str(removed_item.get("zip_rel_path") or "")
        still_used = any(str(i.get("zip_rel_path") or "") == zip_rel for i in kept)
        if zip_rel and not still_used:
            zip_path = safe_snapshot_zip_path(current_dir, zip_rel)
            if zip_path is not None and _safe_is_file(zip_path):
                try:
                    zip_path.unlink()
                except OSError:
                    # Manifest is already updated cleanly; locked orphan ZIP will be cleaned on next rotation
                    pass
    return True, "Voce rimossa dal backup Corrente."

