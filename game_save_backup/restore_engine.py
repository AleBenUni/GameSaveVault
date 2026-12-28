"""Guided restore engine with zip-slip protection, optional safety copy, and SHA-256 verification."""

from __future__ import annotations

import datetime
import hashlib
import os
import re
import shutil
import stat
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from .backup_engine import (
    CHUNK_SIZE,
    CURRENT_DIR_NAME,
    MAX_UNVERIFIED_ENTRY_BYTES,
    MAX_UNVERIFIED_MEMBER_BYTES,
    ZIP_READ_ERRORS,
    BackupEngine,
    make_zip_rel_path,
    safe_snapshot_zip_path,
    sanitize_filename,
    sha256_file,
    verify_zip_against_records,
)
from .config_store import (
    _cross_pc_match_keys,
    _exact_match_keys,
    _safe_int,
    has_distinct_local_account_conflict,
    load_manifest_if_exists,
    load_manifest_status,
)
from .discovery import make_entry_id, normalize_path_key
from .i18n import tr
from .minecraft_utils import (
    expand_legacy_minecraft_manifest,
    is_ignored_temp_or_safety_dir,
    is_minecraft_world_parent,
)
from .models import EntryStatus, GameBackupResult, SaveEntry, SourceType, SyncState, VerifiedFileRecord
from .path_utils import (
    _safe_exists,
    _safe_is_dir,
    _safe_is_file,
    decode_portable_path,
    get_machine_id,
    get_windows_roots,
    is_disk_system_junk,
    is_reparse_or_link,
    is_system_drive_root,
    make_copytree_ignore,
    normalize_manifest_rel_case_key,
    normalize_manifest_rel_path,
    paths_overlap,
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
    version: int = 1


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
    if not _safe_is_dir(root_dir):
        return
    stack = [root_dir]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for de in it:
                    try:
                        if is_reparse_or_link(de) or is_disk_system_junk(de.name):
                            continue
                        if de.is_file(follow_symlinks=False) and de.name.startswith(".__gsv_tmp__"):
                            os.unlink(de.path)
                        elif de.is_dir(follow_symlinks=False):
                            if is_ignored_temp_or_safety_dir(de.name):
                                continue
                            stack.append(Path(de.path))
                    except OSError:
                        pass
        except OSError:
            pass


_PF_ALLOWED_SAVE_RE = re.compile(
    r"^\\(?:"
    r"steam\\(?:userdata\\\d+\\\d+(?:\\|$)|steamapps\\common\\[^\\]+\\.+)"
    r"|(?:ubisoft\\)?(?:ubisoft game launcher|ubisoft connect)\\savegames\\[^\\]+\\[^\\]+(?:\\|$)"
    r"|epic games\\[^\\]+\\.+"
    r"|gog galaxy\\games\\[^\\]+\\.+"
    r"|gog games\\[^\\]+\\.+"
    r"|ea games\\[^\\]+\\.+"
    r"|origin games\\[^\\]+\\.+"
    r"|amazon games\\library\\[^\\]+\\.+"
    r"|battle\.net\\[^\\]+\\.+"
    r")",
    re.IGNORECASE,
)
_PF_STEAM_SAVE_RE = _PF_ALLOWED_SAVE_RE


def _norm_case_path(path_obj: Path | str) -> str:
    s = os.path.normcase(os.path.normpath(str(path_obj)))
    if len(s) > 3:
        s = s.rstrip("\\/")
    return s


def _is_subtree_of(norm_path: str, prefix_norm: str) -> bool:
    return bool(prefix_norm) and (norm_path == prefix_norm or norm_path.startswith(prefix_norm + os.sep))


def _blocked_restore_containers() -> Tuple[List[str], List[str], Set[str]]:
    """Return (windir_norms, pf_norms, exact_blocked_norms) for restore target validation."""
    roots = get_windows_roots()
    windir_norms: List[str] = []
    pf_norms: List[str] = []
    exact_blocked: Set[str] = set()

    def _add_norm(target_set: Set[str], val: object) -> None:
        s = str(val or "").strip()
        if not s:
            return
        target_set.add(_norm_case_path(s))
        try:
            target_set.add(_norm_case_path(Path(s).resolve()))
        except OSError:
            pass

    def _add_norm_list(target_list: List[str], val: object) -> None:
        s = str(val or "").strip()
        if not s:
            return
        n1 = _norm_case_path(s)
        if n1 not in target_list:
            target_list.append(n1)
        try:
            n2 = _norm_case_path(Path(s).resolve())
            if n2 not in target_list:
                target_list.append(n2)
        except OSError:
            pass

    for env_k in ("WINDIR", "SystemRoot"):
        ev = os.environ.get(env_k, "").strip()
        if ev:
            _add_norm_list(windir_norms, ev)
    sys_drive = (os.environ.get("SystemDrive") or "C:").strip().rstrip("\\/")
    if os.name == "nt" and sys_drive:
        _add_norm_list(windir_norms, f"{sys_drive}\\Windows")
        _add_norm(exact_blocked, f"{sys_drive}\\Users")

    for env_k in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        ev = os.environ.get(env_k, "").strip()
        if ev:
            _add_norm_list(pf_norms, ev)
    for rk in ("PROGRAMFILES", "PROGRAMFILES_X86"):
        rv = roots.get(rk)
        if rv:
            _add_norm_list(pf_norms, rv)

    for v in roots.values():
        _add_norm(exact_blocked, v)
    for env_k in ("WINDIR", "SystemRoot", "ProgramData", "PUBLIC", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        _add_norm(exact_blocked, os.environ.get(env_k, ""))

    up_vals: List[Path] = []
    if roots.get("USERPROFILE"):
        up_vals.append(roots["USERPROFILE"])
    if os.environ.get("USERPROFILE", "").strip():
        up_vals.append(Path(os.environ["USERPROFILE"].strip()))
    for up in up_vals:
        _add_norm(exact_blocked, up)
        _add_norm(exact_blocked, up / "Documents")
        _add_norm(exact_blocked, up / "Documents" / "My Games")
        _add_norm(exact_blocked, up / "AppData")
        _add_norm(exact_blocked, up / "AppData" / "Roaming")
        _add_norm(exact_blocked, up / "AppData" / "Local")
        _add_norm(exact_blocked, up / "AppData" / "LocalLow")

    od_vals: List[Path] = []
    if roots.get("ONEDRIVE"):
        od_vals.append(roots["ONEDRIVE"])
    for od_env in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
        ov = os.environ.get(od_env, "").strip()
        if ov:
            od_vals.append(Path(ov))
    for od in od_vals:
        _add_norm(exact_blocked, od)
        _add_norm(exact_blocked, od / "Documents")
        _add_norm(exact_blocked, od / "Documents" / "My Games")

    for dk in ("DOCUMENTS",):
        dv = roots.get(dk)
        if dv:
            _add_norm(exact_blocked, dv)
            _add_norm(exact_blocked, dv / "My Games")
            _add_norm(exact_blocked, dv / "Steam")
            _add_norm(exact_blocked, dv / "Electronic Arts")
            _add_norm(exact_blocked, dv / "Rockstar Games")

    pub_docs_raw = roots.get("PUBLIC_DOCS") or roots.get("PUBLIC_DOCUMENTS")
    if pub_docs_raw:
        pub_docs = Path(pub_docs_raw)
        _add_norm(exact_blocked, pub_docs)
        _add_norm(exact_blocked, pub_docs / "Steam")
        _add_norm(exact_blocked, pub_docs / "uPlay")
    pub_env = os.environ.get("PUBLIC", "").strip()
    if pub_env:
        _add_norm(exact_blocked, Path(pub_env) / "Documents")
        _add_norm(exact_blocked, Path(pub_env) / "Documents" / "Steam")
        _add_norm(exact_blocked, Path(pub_env) / "Documents" / "uPlay")

    roaming_vals: List[Path] = []
    if roots.get("APPDATA"):
        roaming_vals.append(roots["APPDATA"])
    if os.environ.get("APPDATA", "").strip():
        roaming_vals.append(Path(os.environ["APPDATA"].strip()))
    shared_emu_containers = (
        "Goldberg SteamEmu Saves",
        "GSE Saves",
        "Goldberg EOS Emu Saves",
        "Goldberg UplayEmu Saves",
        "SmartSteamEmu",
        "EMPRESS",
        "FLT",
        "SKIDROW",
        "CPY_SAVES",
        "OnlineFix",
        "CreamAPI",
        "VACE",
        "CODEX",
        "RUNE",
        "GOLDBERG",
        "uPlay",
        "Socialclub",
    )
    for rm in roaming_vals:
        _add_norm(exact_blocked, rm)
        _add_norm(exact_blocked, rm / ".minecraft")
        _add_norm(exact_blocked, rm / ".minecraft" / "saves")
        _add_norm(exact_blocked, rm / "Minecraft Bedrock")
        _add_norm(exact_blocked, rm / "Minecraft Bedrock" / "Users")
        _add_norm(exact_blocked, rm / "Minecraft Bedrock Preview")
        _add_norm(exact_blocked, rm / "Minecraft Bedrock Preview" / "Users")
        _add_norm(exact_blocked, rm / "2Minecraft Bedrock")
        _add_norm(exact_blocked, rm / "2Minecraft Bedrock" / "Users")
        for sc in shared_emu_containers:
            _add_norm(exact_blocked, rm / sc)

    local_vals: List[Path] = []
    if roots.get("LOCALAPPDATA"):
        local_vals.append(roots["LOCALAPPDATA"])
    if os.environ.get("LOCALAPPDATA", "").strip():
        local_vals.append(Path(os.environ["LOCALAPPDATA"].strip()))
    for la in local_vals:
        _add_norm(exact_blocked, la)
        _add_norm(exact_blocked, la / "My Games")
        uwp_mojang = la / "Packages" / "Microsoft.MinecraftUWP_8wekyb3d8bbwe" / "LocalState" / "games" / "com.mojang"
        _add_norm(exact_blocked, uwp_mojang)
        _add_norm(exact_blocked, uwp_mojang / "minecraftWorlds")
        uwp_beta_mojang = la / "Packages" / "Microsoft.MinecraftWindowsBeta_8wekyb3d8bbwe" / "LocalState" / "games" / "com.mojang"
        _add_norm(exact_blocked, uwp_beta_mojang)
        _add_norm(exact_blocked, uwp_beta_mojang / "minecraftWorlds")

    return windir_norms, pf_norms, exact_blocked


_BLOCKED_BEDROCK_CONTAINER_RE = re.compile(
    r"(?:\\games\\com\.mojang(?:\\minecraftworlds)?$|\\minecraft\s+bedrock[^\\]*(?:\\users)?$)",
    flags=re.IGNORECASE,
)


def _is_valid_original_restore_target(
    orig_source: str,
    vault_root: Optional[Path] = None,
) -> Tuple[bool, str]:
    """Validate that an original-path restore target is non-empty, absolute, and safe."""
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
    if is_system_drive_root(resolved):
        return False, f"Ripristino sulla radice dell'unità di sistema bloccato per sicurezza: '{resolved}'."
    if _safe_is_file(resolved):
        return False, f"La destinazione '{resolved}' è un file esistente."

    norm_res = _norm_case_path(resolved)
    windir_norms, pf_norms, exact_blocked = _blocked_restore_containers()
    if any(_is_subtree_of(norm_res, wn) for wn in windir_norms):
        return False, f"Ripristino su cartella Windows di sistema bloccato per sicurezza: '{resolved}'."
    for pn in pf_norms:
        if _is_subtree_of(norm_res, pn):
            rel_pf = norm_res[len(pn):]
            if not _PF_ALLOWED_SAVE_RE.match(rel_pf):
                return False, f"Ripristino in Programmi bloccato per sicurezza: '{resolved}'."
    if resolved.parent != resolved and (
        norm_res in exact_blocked or _BLOCKED_BEDROCK_CONTAINER_RE.search(norm_res)
    ):
        return False, f"Ripristino su cartella di sistema o contenitore condiviso bloccato per sicurezza: '{resolved}'."
    if vault_root is not None and paths_overlap(resolved, vault_root):
        return False, f"La destinazione '{resolved}' si sovrappone alla cartella dei backup '{vault_root}'."
    return True, ""


def _validate_custom_restore_root(
    custom_target_root: Path,
    vault_root: Optional[Path] = None,
) -> Tuple[bool, str]:
    """Validate custom_target_root against relative, system, container, and vault-overlap paths."""
    s = str(custom_target_root or "").strip()
    if not s or s in (".", ".."):
        return False, "Cartella di destinazione personalizzata vuota o relativa."
    p = Path(os.path.normpath(s))
    if not p.is_absolute():
        return False, f"Cartella di destinazione personalizzata non assoluta bloccata: '{s}'."
    try:
        resolved = p.resolve()
    except OSError:
        resolved = Path(os.path.abspath(str(p)))
    if _safe_is_file(resolved):
        return False, f"La destinazione personalizzata '{resolved}' è un file esistente."
    if is_system_drive_root(resolved):
        return False, f"Ripristino sulla radice dell'unità di sistema bloccato per sicurezza: '{resolved}'."

    norm_res = _norm_case_path(resolved)
    windir_norms, pf_norms, exact_blocked = _blocked_restore_containers()
    if any(_is_subtree_of(norm_res, wn) for wn in windir_norms):
        return False, f"Ripristino su cartella Windows di sistema bloccato per sicurezza: '{resolved}'."
    if any(_is_subtree_of(norm_res, pn) for pn in pf_norms):
        return False, f"Ripristino in Programmi bloccato per sicurezza: '{resolved}'."
    if resolved.parent != resolved and norm_res in exact_blocked:
        return False, f"Ripristino su cartella di sistema o contenitore condiviso bloccato per sicurezza: '{resolved}'."
    if vault_root is not None and paths_overlap(resolved, vault_root):
        return False, f"La destinazione '{resolved}' si sovrappone alla cartella dei backup '{vault_root}'."
    return True, ""


def _unlink_readonly_safe(fpath: Path) -> None:
    """Unlink a file, clearing Windows FILE_ATTRIBUTE_READONLY on PermissionError before retrying."""
    try:
        fpath.unlink(missing_ok=True)
    except PermissionError:
        try:
            os.chmod(fpath, stat.S_IWRITE)
            fpath.unlink(missing_ok=True)
        except OSError:
            pass
    except OSError:
        pass


def _replace_readonly_safe(src: Path, dst: Path) -> None:
    """Atomically replace dst with src, clearing Windows READONLY attribute on dst if needed."""
    try:
        os.replace(src, dst)
    except PermissionError:
        if _safe_exists(dst):
            try:
                os.chmod(dst, stat.S_IWRITE)
            except OSError:
                pass
        os.replace(src, dst)


def _prune_orphaned_target_files(
    target_dir: Path,
    restored_rel_norm: set[str],
    *,
    allow_full_prune: bool,
) -> None:
    """Remove leftover LevelDB/SQLite/chunk files in target_dir not present in the restored snapshot."""
    if not _safe_is_dir(target_dir):
        return
    is_mc_world = (
        is_minecraft_world_parent(target_dir.parent)
        or _safe_is_file(target_dir / "level.dat")
        or _safe_is_file(target_dir / "levelname.txt")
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
                    try:
                        if is_reparse_or_link(de) or is_disk_system_junk(de.name):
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
        except OSError:
            continue

    prune_all = allow_full_prune and (is_mc_world or not has_executables)
    for fpath, is_volatile_db in extra_files:
        if allow_full_prune and (prune_all or is_volatile_db):
            _unlink_readonly_safe(fpath)

    if allow_full_prune and prune_all and real_subdirs:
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


_PRECEDENTE_NUM_RE = re.compile(r"^Precedente_(\d+)$")
_PRECEDENTE_REC_RE = re.compile(r"^Precedente_Recovered_.+$")


def list_available_snapshots(destination_root: Path) -> List[SnapshotInfo]:
    snapshots: List[SnapshotInfo] = []
    numbered_slots: List[Tuple[int, str]] = []
    recovered_slots: List[str] = []
    try:
        if _safe_is_dir(destination_root):
            with os.scandir(destination_root) as it:
                for de in it:
                    try:
                        if is_reparse_or_link(de) or not de.is_dir(follow_symlinks=False):
                            continue
                        m_num = _PRECEDENTE_NUM_RE.match(de.name)
                        if m_num:
                            numbered_slots.append((int(m_num.group(1)), de.name))
                        elif _PRECEDENTE_REC_RE.match(de.name):
                            recovered_slots.append(de.name)
                    except OSError:
                        continue
    except OSError:
        pass

    numbered_slots.sort(key=lambda item: item[0])
    recovered_slots.sort(reverse=True)
    slot_names = [CURRENT_DIR_NAME] + [name for _, name in numbered_slots] + recovered_slots

    for slot in slot_names:
        slot_dir = destination_root / slot
        manifest = load_manifest_if_exists(slot_dir, allow_recovery=(slot == CURRENT_DIR_NAME))
        if not manifest:
            continue
        manifest, _ = expand_legacy_minecraft_manifest(manifest, snapshot_dir=slot_dir)
        raw_entries = manifest.get("entries")
        clean_entries = [e for e in raw_entries if isinstance(e, dict)] if isinstance(raw_entries, list) else []
        snapshots.append(
            SnapshotInfo(
                slot_name=slot,
                slot_dir=slot_dir,
                timestamp=str(manifest.get("timestamp") or tr("engine.restore_unknown_date")),
                compression_mode=str(manifest.get("compression_mode") or "deflate_max"),
                entries=clean_entries,
                total_compressed_bytes=_safe_int(manifest.get("total_compressed_bytes"), 0, min_v=0),
                total_uncompressed_bytes=_safe_int(manifest.get("total_uncompressed_bytes"), 0, min_v=0),
                version=_safe_int(manifest.get("version"), 1, min_v=1),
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
    vault_root = snapshot.slot_dir.parent
    if custom_target_root is not None:
        ok_custom, custom_err = _validate_custom_restore_root(custom_target_root, vault_root=vault_root)
        if not ok_custom:
            for item in selected_items:
                eid_c = str(item.get("entry_id") or "")
                name_c = str(item.get("name") or eid_c)
                results.append(
                    RestoreItemResult(
                        entry_id=eid_c,
                        name=name_c,
                        target_path=str(custom_target_root),
                        success=False,
                        errors=[custom_err],
                    )
                )
            return results

    total = max(1, len(selected_items))
    item_weights = [max(4096, _safe_int(it.get("uncompressed_bytes"), 0, min_v=0)) for it in selected_items]
    total_work_bytes = max(1, sum(item_weights))
    done_work_bytes = 0
    ts_tag = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    last_prog_ts = 0.0
    used_custom_targets: Set[str] = set()
    used_original_targets: Set[str] = set()

    snapshot_targets: Dict[str, Set[str]] = {}
    for s_it in list(snapshot.entries) + list(selected_items):
        if not isinstance(s_it, dict):
            continue
        s_eid = str(s_it.get("entry_id") or "")
        s_raw = str(s_it.get("source_path") or "").strip()
        if not s_raw:
            continue
        s_dec = decode_portable_path(s_raw, game_library_roots=game_library_roots, preserve_explicit_account=True)
        s_norm = normalize_path_key(s_dec)
        if s_norm:
            snapshot_targets.setdefault(s_norm, set()).add(s_eid)

    def _decode_target_with_collision_guard(raw_p: str, eid_cur: str, force_preserve: bool) -> str:
        s_raw = (raw_p or "").strip()
        if not s_raw:
            return raw_p
        if force_preserve:
            return decode_portable_path(s_raw, game_library_roots=game_library_roots, preserve_explicit_account=True)
        dec_default = decode_portable_path(
            s_raw, game_library_roots=game_library_roots, preserve_explicit_account=False
        )
        dec_explicit = decode_portable_path(
            s_raw, game_library_roots=game_library_roots, preserve_explicit_account=True
        )
        dec_norm = normalize_path_key(dec_default)
        exp_norm = normalize_path_key(dec_explicit)
        if dec_norm != exp_norm:
            other_owners = snapshot_targets.get(dec_norm, set()) - {eid_cur}
            if other_owners or dec_norm in used_original_targets:
                return dec_explicit
        return dec_default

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
                    errors=[tr("engine.restore_cancelled")],
                    cancelled=True,
                )
            )
            break

        eid = str(item.get("entry_id") or "")
        name = str(item.get("name") or eid)
        zip_rel = str(item.get("zip_rel_path") or "")
        zip_subpath = str(item.get("zip_subpath") or "").replace("\\", "/").strip("/")
        sub_prefix = f"{zip_subpath}/" if zip_subpath else ""
        raw_source = str(item.get("source_path") or "")
        force_preserve_acc = bool(item.get("_gsv_preserve_explicit_account"))
        per_item_override = item.get("_gsv_target_override")
        if isinstance(per_item_override, str) and per_item_override.strip():
            orig_source = _decode_target_with_collision_guard(per_item_override, eid, force_preserve_acc)
        elif target_path_overrides and eid in target_path_overrides:
            ov = target_path_overrides[eid]
            orig_source = (
                _decode_target_with_collision_guard(ov, eid, force_preserve_acc)
                if isinstance(ov, str)
                else ov
            )
        else:
            orig_source = _decode_target_with_collision_guard(raw_source, eid, force_preserve_acc)

        if custom_target_root is not None:
            base_folder = sanitize_filename(name, eid)
            chosen_folder = base_folder
            if os.path.normcase(chosen_folder) in used_custom_targets:
                eid_suffix = sanitize_filename(eid[:6], str(idx)) if eid else str(idx)
                chosen_folder = f"{base_folder}_{eid_suffix}"
                col_n = 2
                while os.path.normcase(chosen_folder) in used_custom_targets:
                    chosen_folder = f"{base_folder}_{eid_suffix}_{col_n}"
                    col_n += 1
            used_custom_targets.add(os.path.normcase(chosen_folder))
            target_dir = custom_target_root / chosen_folder
        else:
            ok_target, target_err = _is_valid_original_restore_target(orig_source, vault_root=vault_root)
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
            norm_target = normalize_path_key(orig_source)
            if norm_target in used_original_targets:
                results.append(
                    RestoreItemResult(
                        entry_id=eid,
                        name=name,
                        target_path=str(orig_source),
                        success=False,
                        errors=[f"Collisione di destinazione nello stesso batch di ripristino: '{orig_source}'."],
                    )
                )
                done_work_bytes += item_weight
                continue
            used_original_targets.add(norm_target)
            target_dir = Path(orig_source)

        if on_progress:
            on_progress(
                done_work_bytes / total_work_bytes,
                tr("engine.restore_prep_prog", idx=idx, total=total, name=name),
            )

        zip_path = safe_snapshot_zip_path(snapshot.slot_dir, zip_rel)
        if zip_path is None or not _safe_is_file(zip_path):
            results.append(
                RestoreItemResult(
                    entry_id=eid,
                    name=name,
                    target_path=str(target_dir),
                    success=False,
                    errors=[f"Archivio non trovato o percorso non valido: {zip_rel or '(vuoto)'}"],
                )
            )
            done_work_bytes += item_weight
            continue

        raw_files = item.get("files")
        manifest_errors: List[str] = []
        expected_records: List[VerifiedFileRecord] = []
        expected_map: Dict[str, VerifiedFileRecord] = {}
        expected_case_keys: Set[str] = set()
        if raw_files is None:
            if _safe_int(getattr(snapshot, "version", 1), 1, min_v=1) >= 2:
                manifest_errors.append(
                    "Manifest v2 privo del campo 'files': ripristino bloccato per sicurezza."
                )
        elif not isinstance(raw_files, list):
            manifest_errors.append("Campo 'files' non valido nel manifest: ripristino bloccato.")
        else:
            for f in raw_files:
                if not isinstance(f, dict):
                    manifest_errors.append("Record file non valido nel manifest.")
                    continue
                raw_f_rel = str(f.get("rel_path") or "").strip().replace("\\", "/")
                if not raw_f_rel or raw_f_rel.startswith("/") or ":" in raw_f_rel:
                    manifest_errors.append(f"Percorso relativo non valido nel manifest: '{f.get('rel_path')}'")
                    continue
                rec = VerifiedFileRecord.from_dict(f)
                if not rec.rel_path:
                    manifest_errors.append(f"Percorso relativo non valido nel manifest: '{f.get('rel_path')}'")
                    continue
                ck = normalize_manifest_rel_case_key(rec.rel_path)
                if ck in expected_case_keys:
                    manifest_errors.append(f"Collisione di percorso nel manifest: '{rec.rel_path}'")
                    continue
                expected_case_keys.add(ck)
                expected_records.append(rec)
                expected_map[rec.rel_path] = rec
            if not manifest_errors and not expected_map:
                manifest_errors.append("Manifest con lista file vuota (files: []): ripristino bloccato per sicurezza.")

        if manifest_errors:
            results.append(
                RestoreItemResult(
                    entry_id=eid,
                    name=name,
                    target_path=str(target_dir),
                    success=False,
                    errors=manifest_errors,
                )
            )
            done_work_bytes += item_weight
            continue

        try:
            resolved_td_check = target_dir.resolve()
        except OSError:
            resolved_td_check = Path(os.path.abspath(str(target_dir)))
        is_drive_root = resolved_td_check.parent == resolved_td_check

        # Clean up any stale temporary extraction files left by an abrupt prior exit
        _cleanup_temp_restore_files(target_dir)

        safety_path_str: Optional[str] = None
        if create_safety_backup and _safe_is_dir(target_dir):
            has_any = False
            try:
                with os.scandir(target_dir) as it:
                    for de in it:
                        try:
                            if (
                                is_reparse_or_link(de)
                                or is_disk_system_junk(de.name)
                                or is_ignored_temp_or_safety_dir(de.name)
                            ):
                                continue
                            has_any = True
                            break
                        except OSError:
                            continue
            except OSError:
                has_any = False
            if has_any:
                safety_dir: Optional[Path] = None
                try:
                    if is_drive_root:
                        safety_parent = target_dir / ".pre_restore_saves"
                        safety_parent.mkdir(parents=True, exist_ok=True)
                        base_safety_name = f"drive_root_{ts_tag}"
                    elif is_minecraft_world_parent(target_dir.parent):
                        safety_parent = target_dir.parent.parent / ".pre_restore_saves"
                        safety_parent.mkdir(parents=True, exist_ok=True)
                        base_safety_name = f"{target_dir.name}.pre_restore_{ts_tag}"
                    else:
                        safety_parent = target_dir.parent
                        base_safety_name = f"{target_dir.name}.pre_restore_{ts_tag}"
                    safety_dir = safety_parent / base_safety_name
                    suffix_idx = 1
                    while _safe_exists(safety_dir):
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
                    if safety_dir is not None and _safe_exists(safety_dir):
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
        verified_names: Set[str] = set()
        seen_zip_names: Set[str] = set()
        restored_rel_norm: set[str] = set()
        was_cancelled = False
        staged_ops: List[Tuple[Path, Path, Optional[VerifiedFileRecord], str]] = []
        current_tmp_dest: Optional[Path] = None

        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            resolved_target = target_dir.resolve()

            with zipfile.ZipFile(zip_path, "r") as zf:
                norm_sub_prefix = ""
                if sub_prefix:
                    cleaned_sub = normalize_manifest_rel_path(sub_prefix.rstrip("/"))
                    norm_sub_prefix = f"{cleaned_sub}/" if cleaned_sub else sub_prefix
                file_pairs: List[Tuple[zipfile.ZipInfo, Optional[str]]] = []
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    if not norm_sub_prefix:
                        file_pairs.append((info, None))
                        continue
                    raw_fn = info.filename.replace("\\", "/")
                    if not raw_fn or raw_fn.startswith("/") or ":" in raw_fn:
                        continue
                    full_norm = normalize_manifest_rel_path(raw_fn)
                    if full_norm and full_norm.startswith(norm_sub_prefix):
                        rel_slice = full_norm[len(norm_sub_prefix) :]
                        if rel_slice:
                            file_pairs.append((info, rel_slice))

                if not file_pairs:
                    errors.append("Nessun file trovato nell'archivio per questa voce.")
                entry_total_uncomp = max(1, sum(max(1, i.file_size) for i, _ in file_pairs))
                entry_done_uncomp = 0
                entry_streamed_bytes = 0
                total_files_in_entry = max(1, len(file_pairs))

                # Phase 1: Stream all members into .__gsv_tmp__* (CRC-32 verified to EOF, byte-capped size + SHA-256 checked)
                for f_idx, (info, pre_rel_norm) in enumerate(file_pairs, start=1):
                    if _wait_or_check_cancel(cancel_event, pause_event):
                        was_cancelled = True
                        errors.append(tr("engine.restore_cancelled"))
                        break
                    if pre_rel_norm is not None:
                        rel_norm = pre_rel_norm
                    else:
                        raw_fn = info.filename.replace("\\", "/")
                        if not raw_fn or raw_fn.startswith("/") or ":" in raw_fn:
                            errors.append(f"Percorso non sicuro nell'archivio bloccato: {info.filename}")
                            break
                        rel_norm = normalize_manifest_rel_path(raw_fn)
                        if not rel_norm:
                            errors.append(f"Percorso non sicuro nell'archivio bloccato: {info.filename}")
                            break
                    dest_file = (resolved_target / rel_norm).resolve()
                    # Strict zip-slip guard (rejects both escapes outside target_dir AND target_dir itself)
                    if dest_file == resolved_target or resolved_target not in dest_file.parents:
                        errors.append(f"Percorso non sicuro nell'archivio bloccato: {info.filename}")
                        break

                    rel_case_k = normalize_manifest_rel_case_key(rel_norm)
                    if rel_case_k in seen_zip_names:
                        errors.append(
                            f"File duplicato o collisione maiuscole/minuscole nell'archivio: '{rel_norm}'"
                        )
                        break
                    seen_zip_names.add(rel_case_k)

                    if expected_map and rel_norm not in expected_map:
                        errors.append(f"File inatteso nell'archivio non dichiarato nel manifest: '{rel_norm}'")
                        break

                    rec = expected_map.get(rel_norm)
                    member_cap = max(0, int(rec.size)) if rec is not None else MAX_UNVERIFIED_MEMBER_BYTES
                    if rec is not None and info.file_size > member_cap:
                        errors.append(
                            f"Verifica pre-commit fallita (dimensione) per '{rel_norm}'"
                        )
                        break
                    if rec is None and (
                        info.file_size > MAX_UNVERIFIED_MEMBER_BYTES
                        or (entry_streamed_bytes + info.file_size) > MAX_UNVERIFIED_ENTRY_BYTES
                    ):
                        errors.append(
                            f"Limite dimensione sicurezza superato durante il ripristino di '{rel_norm}'"
                        )
                        break

                    dest_file.parent.mkdir(parents=True, exist_ok=True)
                    tmp_dest = dest_file.with_name(f".__gsv_tmp__{dest_file.name}")
                    current_tmp_dest = tmp_dest
                    aborted_mid_file = False
                    oversize_aborted = False
                    h = hashlib.sha256() if rec is not None else None
                    actual_size = 0
                    with zf.open(info, "r") as src_s, open(tmp_dest, "wb") as dst_f:
                        while True:
                            if _wait_or_check_cancel(cancel_event, pause_event):
                                aborted_mid_file = True
                                break
                            read_n = min(CHUNK_SIZE, (member_cap - actual_size) + 1)
                            chunk = src_s.read(read_n)
                            if not chunk:
                                break
                            if actual_size + len(chunk) > member_cap:
                                if rec is not None:
                                    errors.append(
                                        f"Verifica pre-commit fallita (dimensione) per '{rel_norm}'"
                                    )
                                else:
                                    errors.append(
                                        f"Limite dimensione sicurezza superato durante il ripristino di '{rel_norm}'"
                                    )
                                oversize_aborted = True
                                break
                            if rec is None and (entry_streamed_bytes + len(chunk)) > MAX_UNVERIFIED_ENTRY_BYTES:
                                errors.append(
                                    f"Limite dimensione totale sicurezza superato durante il ripristino di '{name}'"
                                )
                                oversize_aborted = True
                                break
                            dst_f.write(chunk)
                            if h is not None:
                                h.update(chunk)
                            actual_size += len(chunk)
                            entry_streamed_bytes += len(chunk)
                            entry_done_uncomp += len(chunk)
                            if on_progress:
                                now_t = time.monotonic()
                                if (now_t - last_prog_ts) >= 0.06:
                                    last_prog_ts = now_t
                                    sub_frac = min(0.98, entry_done_uncomp / entry_total_uncomp)
                                    overall_frac = (done_work_bytes + item_weight * sub_frac) / total_work_bytes
                                    on_progress(
                                        overall_frac,
                                        tr(
                                            "engine.restore_extract_prog",
                                            idx=idx,
                                            total=total,
                                            name=name,
                                            f_idx=f_idx,
                                            f_total=total_files_in_entry,
                                        ),
                                    )
                    if aborted_mid_file:
                        was_cancelled = True
                        errors.append(tr("engine.restore_cancelled"))
                        break
                    if oversize_aborted:
                        break

                    if info.file_size == 0:
                        entry_done_uncomp += 1

                    if rec is not None:
                        actual_hash = h.hexdigest() if h is not None else sha256_file(tmp_dest)
                        if actual_size != rec.size:
                            errors.append(
                                f"Verifica pre-commit fallita (dimensione) per '{rel_norm}'"
                            )
                            staged_ops.append((tmp_dest, dest_file, rec, rel_norm))
                            current_tmp_dest = None
                            break
                        if actual_hash != rec.sha256:
                            errors.append(
                                f"Verifica pre-commit fallita (SHA-256) per '{rel_norm}'"
                            )
                            staged_ops.append((tmp_dest, dest_file, rec, rel_norm))
                            current_tmp_dest = None
                            break
                        verified_names.add(rel_norm)

                    staged_ops.append((tmp_dest, dest_file, rec, rel_norm))
                    current_tmp_dest = None

            if expected_map and verified_names != set(expected_map.keys()) and not errors and not was_cancelled:
                errors.append(
                    f"Ripristinati {len(verified_names)}/{len(expected_map)} file rispetto al manifest."
                )

            # Phase 2: Atomic commit onto target_dir ONLY when 100% of Phase 1 succeeded
            if not errors and not was_cancelled:
                for tmp_dest, dest_file, rec, rel_norm in staged_ops:
                    _replace_readonly_safe(tmp_dest, dest_file)
                    if rec is not None and rec.mtime_ns and rec.mtime_ns > 0:
                        try:
                            os.utime(dest_file, ns=(rec.mtime_ns, rec.mtime_ns))
                        except (OSError, OverflowError, ValueError):
                            pass
                    restored_files += 1
                    restored_rel_norm.add(os.path.normcase(rel_norm))
                verified_files = len(verified_names) if expected_map else 0
        except ZIP_READ_ERRORS as exc:
            errors.append(f"Errore durante il ripristino: {exc}")
        finally:
            if current_tmp_dest is not None and _safe_exists(current_tmp_dest):
                _unlink_readonly_safe(current_tmp_dest)
            for tmp_dest, _, _, _ in staged_ops:
                if _safe_exists(tmp_dest):
                    _unlink_readonly_safe(tmp_dest)

        if not errors and not was_cancelled and restored_rel_norm:
            has_item_warnings = bool(item.get("warnings"))
            _prune_orphaned_target_files(
                target_dir,
                restored_rel_norm,
                allow_full_prune=(
                    custom_target_root is None
                    and not has_item_warnings
                    and bool(expected_map)
                    and not is_drive_root
                ),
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
            if was_cancelled:
                msg_done = tr("engine.restore_cancelled_item", name=name)
            elif errors:
                msg_done = tr("engine.restore_failed_item", idx=idx, total=total, name=name)
            else:
                msg_done = tr("engine.restore_done_item", idx=idx, total=total, name=name)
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
        total_compressed_bytes=_safe_int(manifest.get("total_compressed_bytes"), 0, min_v=0),
        total_uncompressed_bytes=_safe_int(manifest.get("total_uncompressed_bytes"), 0, min_v=0),
        version=_safe_int(manifest.get("version"), 1, min_v=1),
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

    snapshot_targets: Dict[str, Set[str]] = {}
    for item in snap.entries:
        s_eid = str(item.get("entry_id") or "")
        s_raw = str(item.get("source_path") or "").strip()
        if s_raw:
            s_dec = decode_portable_path(s_raw, game_library_roots=game_library_roots, preserve_explicit_account=True)
            s_norm = normalize_path_key(s_dec)
            if s_norm:
                snapshot_targets.setdefault(s_norm, set()).add(s_eid)

    selected_manifest_items: List[dict] = []
    missing_results: List[RestoreItemResult] = []
    claimed_fuzzy_ids: Set[str] = set()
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
                    if cand_id in claimed_fuzzy_ids:
                        continue
                    res_owner = reserved_ids.get(cand_id)
                    if res_owner is not None and res_owner != owner_tag:
                        continue
                    if has_distinct_local_account_conflict(
                        e.source_path,
                        str(cand.get("source_path") or ""),
                        game_library_roots=game_library_roots,
                    ):
                        continue
                    mitem = cand
                    if cand_id:
                        claimed_fuzzy_ids.add(cand_id)
                    break
                if mitem is not None:
                    break
        if mitem is not None:
            # Attach per-item target override on a shallow copy so two pulled entries cannot overwrite each other's target
            item_copy = dict(mitem)
            if e.status == EntryStatus.ARCHIVED_ONLY:
                item_copy["_gsv_preserve_explicit_account"] = True
            if e.source_path:
                sp_clean = e.source_path.strip()
                if sp_clean.startswith("%"):
                    if e.status == EntryStatus.ARCHIVED_ONLY:
                        item_copy["_gsv_target_override"] = decode_portable_path(
                            sp_clean,
                            game_library_roots=game_library_roots,
                            preserve_explicit_account=True,
                        )
                    else:
                        dec_def = decode_portable_path(
                            sp_clean,
                            game_library_roots=game_library_roots,
                            preserve_explicit_account=False,
                        )
                        dec_exp = decode_portable_path(
                            sp_clean,
                            game_library_roots=game_library_roots,
                            preserve_explicit_account=True,
                        )
                        def_norm = normalize_path_key(dec_def)
                        exp_norm = normalize_path_key(dec_exp)
                        mitem_eid = str(mitem.get("entry_id") or "")
                        collides = def_norm != exp_norm and bool(snapshot_targets.get(def_norm, set()) - {mitem_eid})
                        item_copy["_gsv_target_override"] = dec_exp if collides else dec_def
                else:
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
    if not _safe_is_file(legacy_zip_path):
        return None

    import hashlib
    import json

    current_dir = Path(destination_root) / CURRENT_DIR_NAME
    # Refuse to overwrite an existing unreadable/locked/corrupt Corrente/manifest.json
    manifest_check, manifest_err = load_manifest_status(current_dir, allow_recovery=True, retries=5)
    if manifest_err is not None:
        return None

    current_dir.mkdir(parents=True, exist_ok=True)
    zip_rel = make_zip_rel_path(entry)
    dest_zip = safe_snapshot_zip_path(current_dir, zip_rel)
    if dest_zip is None:
        return None
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = dest_zip.with_suffix(".tmp.zip")
    prev_zip_bak = dest_zip.with_suffix(".prev.bak.zip")
    if _safe_exists(prev_zip_bak):
        _unlink_readonly_safe(prev_zip_bak)
    had_prev_zip = _safe_is_file(dest_zip)

    cleaned_prefix = normalize_manifest_rel_path(zip_prefix.replace("\\", "/").strip("/"))
    if not cleaned_prefix:
        return None
    prefix_norm = cleaned_prefix + "/"
    records: List[VerifiedFileRecord] = []
    seen_case_keys: Set[str] = set()

    try:
        with zipfile.ZipFile(legacy_zip_path, "r") as src_zf:
            matching: List[Tuple[zipfile.ZipInfo, str]] = []
            for info in src_zf.infolist():
                if info.is_dir():
                    continue
                raw_fn = info.filename.replace("\\", "/")
                if not raw_fn or raw_fn.startswith("/") or ":" in raw_fn:
                    continue
                full_norm = normalize_manifest_rel_path(raw_fn)
                if full_norm and full_norm.startswith(prefix_norm):
                    rel_path = full_norm[len(prefix_norm) :]
                    if rel_path:
                        matching.append((info, rel_path))
            if not matching:
                return None

            total_imported = 0
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9, allowZip64=True) as dst_zf:
                for info, rel_path in sorted(matching, key=lambda x: x[1]):
                    rel_case_k = normalize_manifest_rel_case_key(rel_path)
                    if rel_case_k in seen_case_keys:
                        return None
                    seen_case_keys.add(rel_case_k)
                    if info.file_size > MAX_UNVERIFIED_MEMBER_BYTES or (total_imported + info.file_size) > MAX_UNVERIFIED_ENTRY_BYTES:
                        return None
                    dt = info.date_time if (1980 <= info.date_time[0] <= 2107) else (1980, 1, 1, 0, 0, 0)
                    zinfo = zipfile.ZipInfo(filename=rel_path, date_time=dt)
                    zinfo.compress_type = zipfile.ZIP_DEFLATED

                    h = hashlib.sha256()
                    size = 0
                    with src_zf.open(info, "r") as r_stream, dst_zf.open(zinfo, "w", force_zip64=True) as w_stream:
                        while True:
                            read_n = min(CHUNK_SIZE, (MAX_UNVERIFIED_MEMBER_BYTES - size) + 1)
                            chunk = r_stream.read(read_n)
                            if not chunk:
                                break
                            if (size + len(chunk)) > MAX_UNVERIFIED_MEMBER_BYTES or (total_imported + len(chunk)) > MAX_UNVERIFIED_ENTRY_BYTES:
                                return None
                            h.update(chunk)
                            size += len(chunk)
                            total_imported += len(chunk)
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

        if not records:
            return None

        # Verify tmp_zip BEFORE replacing dest_zip so any existing archive is never destroyed by a bad write
        ok, vcount, _ = verify_zip_against_records(tmp_zip, records)
        if not ok:
            return None

        # Re-read manifest with retry right before committing so we never evict existing Corrente entries
        manifest, manifest_err = load_manifest_status(current_dir, allow_recovery=True, retries=5)
        if manifest_err is not None:
            return None

        if had_prev_zip:
            BackupEngine._rename_resilient(dest_zip, prev_zip_bak, retries=5)
        try:
            BackupEngine._rename_resilient(tmp_zip, dest_zip, retries=5)
        except OSError:
            if had_prev_zip and _safe_is_file(prev_zip_bak) and not _safe_exists(dest_zip):
                try:
                    BackupEngine._rename_resilient(prev_zip_bak, dest_zip, retries=5)
                except OSError:
                    pass
            raise
    except ZIP_READ_ERRORS:
        return None
    finally:
        if _safe_exists(tmp_zip):
            try:
                tmp_zip.unlink()
            except OSError:
                pass

    def _rollback_dest_zip() -> None:
        if had_prev_zip and _safe_is_file(prev_zip_bak):
            try:
                BackupEngine._rename_resilient(prev_zip_bak, dest_zip, retries=5)
            except OSError:
                pass
        elif not had_prev_zip and _safe_exists(dest_zip):
            try:
                dest_zip.unlink()
            except OSError:
                pass

    try:
        comp_size = dest_zip.stat().st_size
    except OSError:
        _rollback_dest_zip()
        return None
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
    if manifest is None:
        manifest = {
            "version": 2,
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "machine_id": get_machine_id(),
            "compression_mode": "deflate_max",
            "entries": [],
        }
    raw_entries = manifest.get("entries")
    existing_entries = [
        item
        for item in (raw_entries if isinstance(raw_entries, list) else [])
        if isinstance(item, dict) and str(item.get("entry_id", "")) != entry.entry_id
    ]
    existing_entries.append(result.to_manifest_dict())
    manifest["entries"] = existing_entries
    manifest["total_files_verified"] = sum(_safe_int(i.get("verified_count"), 0, min_v=0) for i in existing_entries)
    manifest["total_uncompressed_bytes"] = sum(_safe_int(i.get("uncompressed_bytes"), 0, min_v=0) for i in existing_entries)
    manifest["total_compressed_bytes"] = sum(_safe_int(i.get("compressed_bytes"), 0, min_v=0) for i in existing_entries)

    tmp_manifest = manifest_path.with_suffix(".tmp")
    try:
        tmp_manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        BackupEngine._rename_resilient(tmp_manifest, manifest_path, retries=5)
    except OSError:
        try:
            if _safe_exists(tmp_manifest):
                tmp_manifest.unlink()
        except OSError:
            pass
        _rollback_dest_zip()
        return None

    if _safe_exists(prev_zip_bak):
        try:
            prev_zip_bak.unlink()
        except OSError:
            pass
    return result

