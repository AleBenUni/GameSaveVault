"""Requirement-driven opaque-box 4-tier E2E test suite for GameSaveVault v1.10.0.

Covers all 9 feature areas (F1..F9) mapped to ORIGINAL_REQUEST.md (R1..R5),
PROJECT.md (#1..#52), SCOPE.md, and todo_roadmap.md Sections 1..5:
- Tier 1 (TestE2ETier1FeatureCoverage): 54 isolated happy-path tests (6 per area).
- Tier 2 (TestE2ETier2BoundaryAndNegative): 54 boundary/negative tests (6 per area).
- Tier 3 (TestE2ETier3Pairwise): 12 cross-feature pairwise combinations.
- Tier 4 (TestE2ETier4RealWorldScenarios): 8 full end-to-end user workflows.

Strict isolation: all tests operate exclusively inside tempfile.TemporaryDirectory(),
use synthetic SystemRoots / os.environ mocks / steam_roots_override, clean up Windows
handles & NTFS junctions before temp cleanup, reset path_utils caches & i18n locale
state in tearDown, and launch real GameSaveBackupApp instances with withdraw().
"""

from __future__ import annotations

import ctypes
import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Tuple
from unittest import mock

import game_save_backup.path_utils as path_utils
import game_save_backup.restore_engine as restore_engine
import game_save_backup.ui as ui_mod
from game_save_backup.backup_engine import (
    CURRENT_DIR_NAME,
    PREV_1_DIR_NAME,
    PREV_2_DIR_NAME,
    BackupEngine,
    analyze_entries,
    make_zip_rel_path,
    remove_entry_from_current_backup,
    sanitize_filename,
    sha256_file,
    verify_zip_against_records,
)
from game_save_backup.config_store import (
    ConfigStore,
    _cross_pc_match_keys,
    build_sync_baseline_entry,
    compute_files_meta_signature,
    has_distinct_local_account_conflict,
    load_manifest_if_exists,
    merge_entries,
    recover_interrupted_rotation_if_needed,
    switch_config_destination,
)
from game_save_backup.discovery import (
    SaveDiscovery,
    SystemRoots,
    make_entry_id,
    normalize_path_key,
    suggest_default_game_roots,
)
from game_save_backup.grouping import group_save_entries
from game_save_backup.i18n import (
    get_language,
    list_available_languages,
    set_language,
    tr,
)
from game_save_backup.icon_manager import IconManager
from game_save_backup.minecraft_utils import (
    classify_legacy_minecraft_container,
    clone_local_minecraft_world_for_conflict,
    expand_legacy_minecraft_manifest,
    is_minecraft_world_path,
)
from game_save_backup.models import (
    BackupConfig,
    BackupRunReport,
    EntryStatus,
    GameBackupResult,
    SaveEntry,
    SourceType,
    SyncState,
    VerifiedFileRecord,
)
from game_save_backup.path_utils import (
    _safe_is_dir,
    _safe_is_file,
    decode_portable_path,
    encode_portable_path,
    extract_game_dir_relative_tail,
    is_disk_system_junk,
    is_forbidden_library_or_dest_root,
    normalize_manifest_rel_case_key,
    normalize_manifest_rel_path,
    remap_minecraft_bedrock_path,
)
from game_save_backup.restore_engine import (
    RestoreItemResult,
    SnapshotInfo,
    _is_valid_original_restore_target,
    import_legacy_zip_subfolder_to_current,
    list_available_snapshots,
    restore_snapshot_entries,
    sync_pull_entries_from_current,
)
from game_save_backup.steam_resolver import SteamResolver
from game_save_backup.ui import (
    ALL_FILTER_TAGS,
    GameSaveBackupApp,
)


def _reset_path_utils_caches() -> None:
    """Clear all module-level caches in path_utils so env mocks never bleed across tests."""
    path_utils._LOCAL_DRIVES_CACHE = None
    path_utils._STEAM_USERDATA_CACHE = None
    path_utils._STEAM_ACC_MAP_CACHE = None
    path_utils._STD_LIB_ROOTS_CACHE = None
    path_utils._DIR_CHILD_MAP_CACHE.clear()
    path_utils._WIN_ROOTS_CACHE = None


class _E2EBaseTestCase(unittest.TestCase):
    """Shared isolated sandbox, Windows handle/junction hygiene, and real-app helpers."""

    def setUp(self) -> None:
        _reset_path_utils_caches()
        set_language("it")
        self._tmp_obj = tempfile.TemporaryDirectory(prefix="gsv_e2e_")
        self.tmp = Path(self._tmp_obj.name).resolve()
        self._junctions: List[Path] = []
        self._open_handles: List[int] = []
        self._e2e_cleanups: List[Callable[[], None]] = []
        self.roots, self.steam_dir, self.data_dir = self._create_sandbox_roots(self.tmp / "pc1")

    def tearDown(self) -> None:
        for fn in reversed(self._e2e_cleanups):
            try:
                fn()
            except Exception:
                pass
        if os.name == "nt":
            k32 = ctypes.windll.kernel32
            for handle in reversed(self._open_handles):
                try:
                    k32.CloseHandle(ctypes.c_void_p(handle))
                except Exception:
                    pass
        self._open_handles.clear()
        for jp in reversed(self._junctions):
            try:
                if jp.exists() or jp.is_symlink():
                    os.rmdir(str(jp))
            except OSError:
                pass
        self._junctions.clear()
        try:
            set_language("it")
            import game_save_backup.i18n as i18n_mod

            i18n_mod._last_data_dir = None
        except Exception:
            pass
        _reset_path_utils_caches()
        self._tmp_obj.cleanup()

    def _create_sandbox_roots(self, base: Path) -> Tuple[SystemRoots, Path, Path]:
        user_profile = base / "UserProfile"
        roots = SystemRoots(
            user_profile=user_profile,
            documents=user_profile / "Documents",
            local_appdata=user_profile / "AppData" / "Local",
            locallow_appdata=user_profile / "AppData" / "LocalLow",
            roaming_appdata=user_profile / "AppData" / "Roaming",
            saved_games=user_profile / "Saved Games",
            public_documents=base / "Public" / "Documents",
            program_files_x86=base / "ProgramFilesX86",
            program_files=base / "ProgramFiles",
            program_data=base / "ProgramData",
            use_system_registry=False,
        )
        for p in (
            roots.user_profile,
            roots.documents,
            roots.local_appdata,
            roots.locallow_appdata,
            roots.roaming_appdata,
            roots.saved_games,
            roots.public_documents,
            roots.program_files_x86,
            roots.program_files,
            roots.program_data,
        ):
            assert p is not None
            p.mkdir(parents=True, exist_ok=True)
        steam_dir = base / "Steam"
        (steam_dir / "steamapps").mkdir(parents=True, exist_ok=True)
        data_dir = base / "AppDataStore"
        data_dir.mkdir(parents=True, exist_ok=True)
        return roots, steam_dir, data_dir

    @staticmethod
    def _write_file(path: Path, content: bytes = b"save-payload-1", mtime_ns: Optional[int] = None) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        if mtime_ns is not None:
            os.utime(path, ns=(mtime_ns, mtime_ns))
        return path

    @staticmethod
    def _write_sparse_large_file(path: Path, size_bytes: int, mtime_ns: Optional[int] = None) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as fh:
            if size_bytes > 0:
                fh.seek(size_bytes - 1)
                fh.write(b"\x01")
        if mtime_ns is not None:
            os.utime(path, ns=(mtime_ns, mtime_ns))
        return path

    @staticmethod
    def _make_entry(
        path: Path,
        name: str = "TestGame",
        source_type: SourceType = SourceType.CUSTOM,
        root_label: str = "Custom",
        selected: bool = True,
        entry_id: Optional[str] = None,
        appid: Optional[str] = None,
    ) -> SaveEntry:
        return SaveEntry(
            entry_id=entry_id or make_entry_id(path),
            name=name,
            source_path=str(path),
            source_type=source_type,
            root_label=root_label,
            selected=selected,
            is_custom=(source_type == SourceType.CUSTOM),
            appid=appid,
        )

    @contextmanager
    def _env_for_roots(self, roots: SystemRoots, extra: Optional[Dict[str, str]] = None) -> Iterator[None]:
        env_map = {
            "USERPROFILE": str(roots.user_profile),
            "APPDATA": str(roots.roaming_appdata),
            "LOCALAPPDATA": str(roots.local_appdata),
            "PUBLIC": str(roots.public_documents.parent),
            "ProgramFiles": str(roots.program_files),
            "ProgramFiles(x86)": str(roots.program_files_x86),
            "ProgramData": str(roots.program_data or (roots.user_profile.parent / "ProgramData")),
            "OneDrive": "",
            "OneDriveConsumer": "",
            "OneDriveCommercial": "",
        }
        if extra:
            env_map.update(extra)
        _reset_path_utils_caches()
        with mock.patch.dict(os.environ, env_map):
            _reset_path_utils_caches()
            try:
                yield
            finally:
                _reset_path_utils_caches()

    @contextmanager
    def _exclusive_win_lock(self, path: Path) -> Iterator[None]:
        if os.name != "nt":
            yield
            return
        k32 = ctypes.windll.kernel32
        handle = k32.CreateFileW(
            str(path),
            0x80000000 | 0x40000000,
            0,  # share=0 (exclusive lock)
            None,
            3,  # OPEN_EXISTING
            0x80,
            None,
        )
        invalid = ctypes.c_void_p(-1).value
        if handle == invalid or handle == 0:
            raise OSError(f"CreateFileW failed for {path}")
        self._open_handles.append(handle)
        try:
            yield
        finally:
            try:
                k32.CloseHandle(ctypes.c_void_p(handle))
            finally:
                if handle in self._open_handles:
                    self._open_handles.remove(handle)

    def _create_junction(self, link_path: Path, target_path: Path) -> Path:
        link_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_path), str(target_path)],
                check=True,
                capture_output=True,
                text=True,
            )
        else:
            link_path.symlink_to(target_path, target_is_directory=True)
        self._junctions.append(link_path)
        return link_path

    def _launch_real_app(
        self,
        data_dir: Path,
        app_dir: Path,
        *,
        dest_dir: Path,
        roots: Optional[SystemRoots] = None,
        steam_dirs: Optional[List[Path]] = None,
        config_overrides: Optional[dict] = None,
        write_config: bool = True,
        raw_config_text: Optional[str] = None,
    ) -> Tuple[GameSaveBackupApp, Callable[[], None]]:
        r = roots or self.roots
        sdirs = steam_dirs if steam_dirs is not None else [self.steam_dir]
        data_dir.mkdir(parents=True, exist_ok=True)
        app_dir.mkdir(parents=True, exist_ok=True)
        dest_dir.mkdir(parents=True, exist_ok=True)

        cfg_path = data_dir / "config.json"
        if raw_config_text is not None:
            cfg_path.write_text(raw_config_text, encoding="utf-8")
        elif write_config and not cfg_path.exists():
            payload = {
                "version": 2,
                "destination_dir": str(dest_dir),
                "heavy_warning_mb": 500,
                "compression_mode": "deflate_max",
                "keep_previous_count": 2,
                "online_appid_lookup": False,
                "enable_heuristics": False,
                "group_entries": True,
                "download_icons": False,
                "theme_mode": "Dark",
                "language": "it",
                "game_library_roots": [],
                "entries": {},
                "machine_overrides": {},
            }
            if config_overrides:
                payload.update(config_overrides)
            cfg_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

        env_ctx = self._env_for_roots(r)
        env_ctx.__enter__()
        p_roots = mock.patch.object(ui_mod.SystemRoots, "from_environment", return_value=r)
        p_steam = mock.patch.object(SteamResolver, "_find_steam_roots_from_system", return_value=sdirs)
        p_icon = mock.patch.object(IconManager, "fetch_game_icon_online", return_value=False)
        p_upd = mock.patch.object(GameSaveBackupApp, "_start_update_check", return_value=None)
        p_roots.start()
        p_steam.start()
        p_icon.start()
        p_upd.start()

        app = GameSaveBackupApp(data_dir, app_dir)
        app.withdraw()
        app.update()

        def _cleanup() -> None:
            try:
                app._cancel_event.set()
                app._pause_event.clear()
                wt = app.__dict__.get("_worker_thread")
                if wt is not None and wt.is_alive():
                    wt.join(timeout=3.0)
                alive = False
                try:
                    alive = bool(app.winfo_exists())
                except Exception:
                    alive = False
                if alive:
                    try:
                        app._on_close()
                    except Exception:
                        try:
                            app.destroy()
                        except Exception:
                            pass
            finally:
                for p in (p_upd, p_icon, p_steam, p_roots):
                    try:
                        p.stop()
                    except Exception:
                        pass
                try:
                    env_ctx.__exit__(None, None, None)
                except Exception:
                    pass

        self._e2e_cleanups.append(_cleanup)
        return app, _cleanup

    def _drain_initial_scan(self, app: GameSaveBackupApp, wait_sec: float = 0.6) -> None:
        """Deterministically wait for after(140, self.start_scan) and drain its worker so _is_busy is False."""
        deadline = time.monotonic() + wait_sec
        while app.__dict__.get("_worker_thread") is None and time.monotonic() < deadline:
            app.update()
            threading.Event().wait(0.02)
        wt = app.__dict__.get("_worker_thread")
        if wt is not None and wt.is_alive():
            wt.join(timeout=5.0)
        for _ in range(50):
            app._poll_events()
            if app._event_queue.empty():
                break
        app.update()

    @staticmethod
    def _find_buttons_by_text(widget, needle: str) -> List[object]:
        found: List[object] = []
        try:
            children = widget.winfo_children()
        except Exception:
            return found
        for child in children:
            try:
                txt = str(child.cget("text"))
                if needle.lower() in txt.lower() and hasattr(child, "invoke"):
                    found.append(child)
            except Exception:
                pass
            found.extend(_E2EBaseTestCase._find_buttons_by_text(child, needle))
        return found

    @staticmethod
    def _find_all_widgets(widget) -> List[object]:
        out: List[object] = []
        try:
            children = widget.winfo_children()
        except Exception:
            return out
        for c in children:
            out.append(c)
            out.extend(_E2EBaseTestCase._find_all_widgets(c))
        return out

    @staticmethod
    def _dummy_app(data_dir: Path, dest_dir: Path) -> GameSaveBackupApp:
        app = GameSaveBackupApp.__new__(GameSaveBackupApp)
        app.data_dir = data_dir
        app.app_dir = data_dir.parent
        app.config_store = ConfigStore(data_dir / "config.json")
        app.config = BackupConfig(destination_dir=str(dest_dir))
        app.entries = []
        app._entries_by_id = {}
        app._open_info_entry_id = None
        app._is_busy = False
        app._is_backup_running = False
        app._is_sync_running = False
        app._restore_running = False
        app._is_paused = False
        app._pause_started_ts = 0.0
        app._paused_total_sec = 0.0
        app._run_estimated_total_sec = 1.0
        app._cancel_event = threading.Event()
        app._pause_event = threading.Event()
        app._event_queue = queue.Queue()
        app._worker_thread = None
        app._active_modal_overlay = None
        app._active_modal_cancel_cb = None
        app._modal_auto_response = None
        app._pending_push_override_ids = set()
        app._active_push_override_ids = set()
        app.dest_var = mock.Mock()
        app.dest_title_lbl = mock.Mock()
        app.group_toggle_var = mock.Mock()
        app.result_banner = mock.Mock()
        app.result_banner_lbl = mock.Mock()
        app.progress_bar = mock.Mock()
        app.percent_label = mock.Mock()
        app.progress_label = mock.Mock()
        app.eta_pill = mock.Mock()
        app.pause_btn = mock.Mock()
        app.cancel_btn = mock.Mock()
        app._set_busy = mock.Mock()
        app._restore_backup_button = mock.Mock()
        app._render_rows = mock.Mock()
        app._update_summary = mock.Mock()
        app._refresh_sidebar_backup_status = mock.Mock()
        app._emit_log = mock.Mock()
        app._show_result_banner = mock.Mock()
        app._sync_settings_widgets = mock.Mock()
        app._preview_theme = mock.Mock()
        app._set_theme_var = mock.Mock()
        app._refresh_cache_and_ignored_box = mock.Mock()
        app._settings_feedback_lbl = mock.Mock()
        app.start_scan = mock.Mock()
        app.show_page = mock.Mock()
        app.after = mock.Mock()
        app.winfo_exists = mock.Mock(return_value=True)
        return app


# ==============================================================================
# TIER 1 — FEATURE COVERAGE (54 ISOLATED HAPPY-PATH TESTS: 6 PER FEATURE AREA)
# ==============================================================================


class TestE2ETier1FeatureCoverage(_E2EBaseTestCase):
    # --- Area F1: Backup Engine Integrity, Rotation & Recovery ---

    def test_E2E_T1_F1_01_no_hybrid_zip_on_partial_lock(self) -> None:
        dest = self.tmp / "Vault_F1_01"
        save_dir = self.tmp / "Saves_F1_01"
        f_a = self._write_file(save_dir / "a.sav", b"alpha-v1")
        f_b = self._write_file(save_dir / "b.sav", b"beta-v1")
        entry = self._make_entry(save_dir, "HybridGuardGame")

        rep1 = BackupEngine(dest).run_backup([entry])
        self.assertTrue(rep1.rotated)
        self.assertEqual(rep1.ok_count, 1)

        f_a.write_bytes(b"alpha-v2-changed")
        with self._exclusive_win_lock(f_b):
            rep2 = BackupEngine(dest).run_backup([entry])

        self.assertTrue(rep2.rotated)
        self.assertEqual(rep2.results[0].status, EntryStatus.WARNING)
        self.assertTrue(rep2.results[0].warnings)
        man = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        assert man is not None
        item = man["entries"][0]
        zip_path = dest / CURRENT_DIR_NAME / item["zip_rel_path"]
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = set(zf.namelist())
            self.assertEqual(names, {"a.sav"})
            self.assertEqual(zf.read("a.sav"), b"alpha-v2-changed")
        recs = [VerifiedFileRecord.from_dict(f) for f in item["files"]]
        ok, vcnt, errs = verify_zip_against_records(zip_path, recs)
        self.assertTrue(ok, f"Verification failed: {errs}")
        self.assertEqual(vcnt, 1)

    def test_E2E_T1_F1_02_unchanged_and_preserved_manifest_warning_isolation(self) -> None:
        dest = self.tmp / "Vault_F1_02"
        save_dir = self.tmp / "Saves_F1_02"
        f_a = self._write_file(save_dir / "a.sav", b"payload-a")
        entry = self._make_entry(save_dir, "WarnIsolationGame")

        rep1 = BackupEngine(dest).run_backup([entry])
        self.assertTrue(rep1.rotated)

        rep2 = BackupEngine(dest).run_backup([entry])
        self.assertTrue(rep2.rotated)
        self.assertEqual(rep2.unchanged_count, 1)
        self.assertEqual(rep2.results[0].warnings, [])

        logs_r3: List[Tuple[str, str]] = []
        with self._exclusive_win_lock(f_a):
            rep3 = BackupEngine(dest).run_backup([entry], on_log=lambda lvl, msg: logs_r3.append((lvl, msg)))

        self.assertTrue(rep3.rotated)
        self.assertTrue(rep3.results[0].reused_from_previous)
        self.assertEqual(rep3.results[0].status, EntryStatus.WARNING)
        self.assertTrue(any("WARNING" in lvl for lvl, _ in logs_r3))
        man = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        assert man is not None
        self.assertEqual(man["entries"][0].get("warnings", []), [])

    def test_E2E_T1_F1_03_recover_old_current_tmp_when_current_missing(self) -> None:
        dest = self.tmp / "Vault_F1_03"
        save_dir = self.tmp / "Saves_F1_03"
        self._write_file(save_dir / "slot.sav", b"v1-data")
        entry = self._make_entry(save_dir, "CrashMidRotation")
        BackupEngine(dest).run_backup([entry])

        old_tmp = dest / "_OldCurrent_Tmp"
        (dest / CURRENT_DIR_NAME).rename(old_tmp)
        self.assertFalse((dest / CURRENT_DIR_NAME).exists())

        self.assertTrue(recover_interrupted_rotation_if_needed(dest))
        self.assertTrue((dest / CURRENT_DIR_NAME / "manifest.json").is_file())
        self.assertFalse(old_tmp.exists())

        self._write_file(save_dir / "slot.sav", b"v2-data")
        rep = BackupEngine(dest).run_backup([entry])
        self.assertTrue(rep.rotated)
        self.assertTrue((dest / PREV_1_DIR_NAME / "manifest.json").is_file())

    def test_E2E_T1_F1_04_recover_old_current_tmp_alongside_current_and_prev1(self) -> None:
        dest = self.tmp / "Vault_F1_04"
        for slot in (CURRENT_DIR_NAME, PREV_1_DIR_NAME, "_OldCurrent_Tmp"):
            self._write_file(
                dest / slot / "manifest.json",
                json.dumps({"version": 2, "timestamp": f"ts-{slot}", "entries": [{"entry_id": slot, "name": slot}]}).encode("utf-8"),
            )
        recovered = recover_interrupted_rotation_if_needed(dest)
        self.assertTrue(recovered)
        self.assertFalse((dest / "_OldCurrent_Tmp").exists())
        snaps = list_available_snapshots(dest)
        slot_names = {s.slot_name for s in snaps}
        self.assertIn(CURRENT_DIR_NAME, slot_names)
        self.assertIn(PREV_1_DIR_NAME, slot_names)
        self.assertTrue(
            PREV_2_DIR_NAME in slot_names or any(n.startswith("Precedente_Recovered_") for n in slot_names),
            f"Expected recovered snapshot in {slot_names}",
        )

    def test_E2E_T1_F1_05_trailing_old_current_tmp_oserror_returns_rotated_true_with_warning(self) -> None:
        dest = self.tmp / "Vault_F1_05"
        save_dir = self.tmp / "Saves_F1_05"
        self._write_file(save_dir / "s.sav", b"v1")
        entry = self._make_entry(save_dir, "TrailingWarnGame")
        engine = BackupEngine(dest)
        engine.run_backup([entry])

        self._write_file(save_dir / "s.sav", b"v2")
        orig_rename = engine._rename_resilient

        def _fail_trailing_old_to_prev1(src: Path, dst: Path, *args, **kwargs) -> None:
            if src.name == "_OldCurrent_Tmp" and dst.name == PREV_1_DIR_NAME:
                raise OSError("trailing lock")
            return orig_rename(src, dst, *args, **kwargs)

        logs: List[Tuple[str, str]] = []
        with mock.patch.object(engine, "_rename_resilient", side_effect=_fail_trailing_old_to_prev1):
            rep = engine.run_backup([entry], on_log=lambda lvl, msg: logs.append((lvl, msg)))

        self.assertTrue(rep.rotated)
        self.assertTrue((dest / CURRENT_DIR_NAME / "manifest.json").is_file())
        self.assertTrue(
            any("WARNING" in lvl or "_OldCurrent_Tmp" in msg for lvl, msg in logs)
            or bool(rep.global_errors),
            "Expected non-fatal warning about _OldCurrent_Tmp",
        )

    def test_E2E_T1_F1_06_empty_vault_backup_and_sanitize_filename_length_trim(self) -> None:
        dest = self.tmp / "Vault_F1_06"
        save_dir = self.tmp / "Saves_F1_06"
        self._write_file(save_dir / "save.dat", b"first-run")
        entry = self._make_entry(save_dir, "CleanFirstRun")
        rep = BackupEngine(dest).run_backup([entry])
        self.assertTrue(rep.rotated)
        self.assertEqual(rep.ok_count, 1)

        long_name = "My.Very.Long.Game.Name..." * 6
        cleaned = sanitize_filename(long_name)
        self.assertLessEqual(len(cleaned), 90)
        self.assertFalse(cleaned.endswith(" "))
        self.assertFalse(cleaned.endswith("."))

    # --- Area F2: Atomic Two-Phase Restore, Pruning & Legacy Import ---

    def test_E2E_T1_F2_01_atomic_two_phase_restore_mtime_and_safety_copy(self) -> None:
        dest = self.tmp / "Vault_F2_01"
        save_dir = self.tmp / "Saves_F2_01"
        fixed_ns = 1_700_000_000_000_000_000
        f1 = self._write_file(save_dir / "slot1.sav", b"slot1-original", mtime_ns=fixed_ns)
        f2 = self._write_file(save_dir / "sub" / "slot2.dat", b"slot2-original", mtime_ns=fixed_ns)
        entry = self._make_entry(save_dir, "RestoreExact")
        BackupEngine(dest).run_backup([entry])

        f1.write_bytes(b"corrupted-1")
        f2.write_bytes(b"corrupted-2")
        snaps = list_available_snapshots(dest)
        res = restore_snapshot_entries(snaps[0], snaps[0].entries, create_safety_backup=True)
        self.assertEqual(len(res), 1)
        self.assertTrue(res[0].success, f"Restore errors: {res[0].errors}")
        self.assertEqual(res[0].verified_files, 2)
        self.assertEqual(f1.read_bytes(), b"slot1-original")
        self.assertEqual(f2.read_bytes(), b"slot2-original")
        self.assertEqual(f1.stat().st_mtime_ns, fixed_ns)
        self.assertIsNotNone(res[0].safety_backup_path)
        self.assertTrue(Path(res[0].safety_backup_path).is_dir())
        self.assertEqual(list(save_dir.rglob(".__gsv_tmp__*")), [])

    def test_E2E_T1_F2_02_prune_orphaned_and_volatile_db_vs_partial_warning(self) -> None:
        dest = self.tmp / "Vault_F2_02"
        save_dir = self.tmp / "Saves_F2_02"
        self._write_file(save_dir / "good.sav", b"good-save")
        entry = self._make_entry(save_dir, "PruneGuardGame")
        BackupEngine(dest).run_backup([entry])

        snaps = list_available_snapshots(dest)
        clean_item = dict(snaps[0].entries[0])
        orphan = self._write_file(save_dir / "old.sav", b"stale-orphan")
        vol_db = self._write_file(save_dir / "MANIFEST-0001", b"stale-leveldb")

        res_clean = restore_snapshot_entries(snaps[0], [clean_item], create_safety_backup=False)
        self.assertTrue(res_clean[0].success)
        self.assertFalse(orphan.exists())
        self.assertFalse(vol_db.exists())

        orphan2 = self._write_file(save_dir / "old.sav", b"keep-orphan")
        vol_db2 = self._write_file(save_dir / "MANIFEST-0001", b"keep-leveldb")
        warn_item = dict(clean_item)
        warn_item["warnings"] = ["File bloccato durante backup"]
        res_warn = restore_snapshot_entries(snaps[0], [warn_item], create_safety_backup=False)
        self.assertTrue(res_warn[0].success)
        self.assertTrue(orphan2.exists())
        self.assertTrue(vol_db2.exists())

    def test_E2E_T1_F2_03_legacy_v1_missing_files_key_restores_without_pruning(self) -> None:
        dest = self.tmp / "Vault_F2_03"
        cur_dir = dest / CURRENT_DIR_NAME
        target_dir = self.tmp / "LegacyTarget_F2_03"
        extra = self._write_file(target_dir / "extra.txt", b"must-survive")
        zip_path = cur_dir / "Personalizzato" / "LegGame__123456.zip"
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("save.dat", b"legacy-v1-save")

        v1_item = {
            "entry_id": "leg_v1_01",
            "name": "LegGame",
            "source_path": str(target_dir),
            "zip_rel_path": "Personalizzato/LegGame__123456.zip",
            "uncompressed_bytes": 14,
        }
        snap = SnapshotInfo(CURRENT_DIR_NAME, cur_dir, "2025-01-01", "deflate_max", [v1_item], 0, 14)
        res = restore_snapshot_entries(snap, [v1_item], create_safety_backup=False)
        self.assertTrue(res[0].success, res[0].errors)
        self.assertEqual(res[0].restored_files, 1)
        self.assertEqual(res[0].verified_files, 0)
        self.assertEqual((target_dir / "save.dat").read_bytes(), b"legacy-v1-save")
        self.assertTrue(extra.is_file())

    def test_E2E_T1_F2_04_distinct_relative_paths_pass_windows_normcase_check(self) -> None:
        dest = self.tmp / "Vault_F2_04"
        save_dir = self.tmp / "Saves_F2_04"
        self._write_file(save_dir / "dir" / "Alpha.sav", b"alpha")
        self._write_file(save_dir / "dir" / "Beta.sav", b"beta")
        entry = self._make_entry(save_dir, "DistinctFiles")
        rep = BackupEngine(dest).run_backup([entry])
        self.assertTrue(rep.rotated)
        snaps = list_available_snapshots(dest)
        item = snaps[0].entries[0]
        zip_path = dest / CURRENT_DIR_NAME / item["zip_rel_path"]
        recs = [VerifiedFileRecord.from_dict(f) for f in item["files"]]
        ok, vcnt, errs = verify_zip_against_records(zip_path, recs)
        self.assertTrue(ok, errs)
        self.assertEqual(vcnt, 2)
        out = self.tmp / "Out_F2_04"
        res = restore_snapshot_entries(snaps[0], [item], custom_target_root=out, create_safety_backup=False)
        self.assertTrue(res[0].success, res[0].errors)

    def test_E2E_T1_F2_05_import_legacy_zip_updates_current_and_cleans_bak(self) -> None:
        dest = self.tmp / "Vault_F2_05"
        save_dir = self.tmp / "Saves_F2_05"
        self._write_file(save_dir / "old.sav", b"old-data")
        entry = self._make_entry(save_dir, "MyGame")
        BackupEngine(dest).run_backup([entry])

        leg_zip = self.tmp / "legacy_flat.zip"
        with zipfile.ZipFile(leg_zip, "w") as zf:
            zf.writestr("MyGame/save1.sav", b"new-1")
            zf.writestr("MyGame/sub/save2.sav", b"new-2")

        res = import_legacy_zip_subfolder_to_current(dest, leg_zip, "MyGame", entry)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res.verified_count, 2)
        dest_zip = dest / CURRENT_DIR_NAME / res.zip_rel_path
        self.assertTrue(dest_zip.is_file())
        self.assertEqual(list(dest_zip.parent.glob("*.prev.bak.zip")), [])
        man = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        assert man is not None
        self.assertTrue(any(e.get("entry_id") == entry.entry_id for e in man["entries"]))

    def test_E2E_T1_F2_06_streaming_bedrock_peek_and_dynamic_snapshots(self) -> None:
        dest = self.tmp / "Vault_F2_06"
        cur_dir = dest / CURRENT_DIR_NAME
        mc_zip = cur_dir / "Ufficiale" / "BedrockMono.zip"
        mc_zip.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(mc_zip, "w") as zf:
            zf.writestr("12345/games/com.mojang/minecraftWorlds/w1/level.dat", b"lvl")
            zf.writestr("12345/games/com.mojang/minecraftWorlds/w1/levelname.txt", b"Sky Island")

        self._write_file(
            cur_dir / "manifest.json",
            json.dumps(
                {
                    "version": 2,
                    "timestamp": "2026-01-01_10-00-00",
                    "entries": [
                        {
                            "entry_id": "mono_br",
                            "name": "Minecraft Bedrock",
                            "source_path": str(self.roots.roaming_appdata / "Minecraft Bedrock" / "Users"),
                            "source_type": "Ufficiale",
                            "zip_rel_path": "Ufficiale/BedrockMono.zip",
                            "files": [
                                {"rel_path": "12345/games/com.mojang/minecraftWorlds/w1/level.dat", "size": 3, "mtime_ns": 1, "sha256": "x"},
                                {"rel_path": "12345/games/com.mojang/minecraftWorlds/w1/levelname.txt", "size": 10, "mtime_ns": 1, "sha256": "y"},
                            ],
                        }
                    ],
                }
            ).encode("utf-8"),
        )
        for idx in (1, 11, 12):
            self._write_file(
                dest / f"Precedente_{idx}" / "manifest.json",
                json.dumps({"version": 2, "timestamp": f"ts-{idx}", "entries": []}).encode("utf-8"),
            )
        self._write_file(
            dest / "Precedente_Recovered_20260101_000000" / "manifest.json",
            json.dumps({"version": 2, "timestamp": "ts-rec", "entries": []}).encode("utf-8"),
        )

        snaps = list_available_snapshots(dest)
        names = [s.slot_name for s in snaps]
        self.assertIn(CURRENT_DIR_NAME, names)
        self.assertIn("Precedente_11", names)
        self.assertIn("Precedente_12", names)
        self.assertIn("Precedente_Recovered_20260101_000000", names)
        cur_snap = next(s for s in snaps if s.slot_name == CURRENT_DIR_NAME)
        self.assertTrue(any("Sky Island" in str(e.get("name", "")) for e in cur_snap.entries))

    # --- Area F3: Path Portability, KFM, Account Conflicts & Target Safety ---

    def test_E2E_T1_F3_01_preserve_explicit_account_and_batch_restore_isolation(self) -> None:
        acc1_dir = self.steam_dir / "userdata" / "10001" / "620"
        acc2_dir = self.steam_dir / "userdata" / "20002" / "620"
        self._write_file(acc1_dir / "remote" / "p1.sav", b"acc1-old")
        self._write_file(acc2_dir / "remote" / "p2.sav", b"acc2-old")

        with self._env_for_roots(self.roots), mock.patch.object(
            path_utils, "_find_local_steam_userdata_dirs", return_value=[self.steam_dir / "userdata"]
        ):
            _reset_path_utils_caches()
            decoded_pres = decode_portable_path(r"%STEAM_USERDATA%\20002\620", preserve_explicit_account=True)
            self.assertIn("20002", decoded_pres)

            e1 = self._make_entry(acc1_dir, "Portal 2 A1", SourceType.OFFICIAL, "Steam")
            e2 = self._make_entry(acc2_dir, "Portal 2 A2", SourceType.OFFICIAL, "Steam")
            dest = self.tmp / "Vault_F3_01"
            BackupEngine(dest).run_backup([e1, e2])
            self._write_file(acc1_dir / "remote" / "p1.sav", b"dirty1")
            self._write_file(acc2_dir / "remote" / "p2.sav", b"dirty2")
            snaps = list_available_snapshots(dest)
            res = restore_snapshot_entries(snaps[0], snaps[0].entries, create_safety_backup=False)
            self.assertEqual(len(res), 2)
            self.assertTrue(all(r.success for r in res))
            self.assertEqual((acc1_dir / "remote" / "p1.sav").read_bytes(), b"acc1-old")
            self.assertEqual((acc2_dir / "remote" / "p2.sav").read_bytes(), b"acc2-old")

    def test_E2E_T1_F3_02_secondary_drive_root_and_temp_sandbox_allowed(self) -> None:
        temp_lib = self.tmp / "Lib" / "Game" / "Saves"
        temp_lib.mkdir(parents=True, exist_ok=True)
        for cand in (Path(r"D:\Games\Hades\Saves"), Path("D:\\"), temp_lib):
            forb, reason = is_forbidden_library_or_dest_root(
                cand, allow_temp=True, allow_secondary_drive_root=True
            )
            self.assertFalse(forb, f"Unexpectedly forbidden {cand}: {reason}")
        self.assertEqual(
            extract_game_dir_relative_tail(r"D:\Hades\Saves", [r"D:\\"]),
            r"Hades\Saves",
        )

    def test_E2E_T1_F3_03_disk_junk_exclusion_and_secondary_drive_root_safety_copy(self) -> None:
        fake_d = self.tmp / "FakeD"
        self._write_file(fake_d / "save.dat", b"real-save")
        self._write_file(fake_d / "$Recycle.Bin" / "x.bin", b"junk")
        self._write_file(fake_d / "System Volume Information" / "y.bin", b"junk")
        self._write_file(fake_d / "pagefile.sys", b"junk")
        self._write_file(fake_d / "hiberfil.sys", b"junk")
        self._write_file(fake_d / ".pre_restore_saves" / "old.dat", b"junk")

        for junk_name in ("$Recycle.Bin", "System Volume Information", "found.000", "pagefile.sys", "swapfile.sys", "hiberfil.sys"):
            self.assertTrue(is_disk_system_junk(junk_name))

        dest = self.tmp / "Vault_F3_03"
        entry = self._make_entry(fake_d, "DriveRootEntry")
        rep = BackupEngine(dest).run_backup([entry])
        self.assertTrue(rep.rotated)
        man = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        assert man is not None
        rel_paths = {f["rel_path"] for f in man["entries"][0]["files"]}
        self.assertEqual(rel_paths, {"save.dat"})

        self._write_file(fake_d / "save.dat", b"corrupted")
        snaps = list_available_snapshots(dest)
        res = restore_snapshot_entries(snaps[0], snaps[0].entries, create_safety_backup=True)
        self.assertTrue(res[0].success, res[0].errors)
        self.assertIsNotNone(res[0].safety_backup_path)
        self.assertEqual((fake_d / "save.dat").read_bytes(), b"real-save")

    def test_E2E_T1_F3_04_multi_steam_account_merge_and_zero_skip(self) -> None:
        u_root = self.steam_dir / "userdata"
        acc1 = u_root / "111111" / "620"
        acc2 = u_root / "222222" / "620"
        self._write_file(u_root / "0" / "7" / "config.vdf", b"steam-zero")
        self._write_file(acc1 / "remote" / "s1.sav", b"1")
        self._write_file(acc2 / "remote" / "s2.sav", b"2")

        e1 = self._make_entry(acc1, "Portal 2 (A1)", SourceType.OFFICIAL, "Steam", entry_id="id_111111")
        e2 = self._make_entry(acc2, "Portal 2 (A2)", SourceType.OFFICIAL, "Steam", entry_id="id_222222")
        cfg = BackupConfig(destination_dir=str(self.tmp / "V"))
        d1 = e1.to_config_dict()
        d1["ignored"] = True
        cfg.entries[e1.entry_id] = d1

        with self._env_for_roots(self.roots), mock.patch.object(
            path_utils, "_find_local_steam_userdata_dirs", return_value=[u_root]
        ):
            _reset_path_utils_caches()
            merged = merge_entries([e1, e2], cfg, current_manifest=None)
            by_id = {e.entry_id: e for e in merged}
            self.assertNotIn("id_111111", by_id)
            self.assertIn("id_222222", by_id)
            self.assertFalse(by_id["id_222222"].ignored)

            decoded = decode_portable_path(r"%STEAM_USERDATA%\999999\620")
            self.assertNotIn(str(os.sep) + "0" + str(os.sep), decoded)
            self.assertTrue("111111" in decoded or "222222" in decoded)

        # Verify winreg SteamPath precedence over ProgramFiles(x86) in _find_local_steam_userdata_dirs()
        pf_steam = self.roots.program_files_x86 / "Steam"
        reg_steam = self.tmp / "RegSteam"
        self._write_file(pf_steam / "userdata" / "222222" / "620" / "remote" / "pf.sav", b"pf")
        self._write_file(reg_steam / "userdata" / "111111" / "620" / "remote" / "reg.sav", b"reg")
        if os.name == "nt":
            import winreg

            class _FakeRegKey:
                def __init__(self, val: str) -> None:
                    self._val = val

                def __enter__(self) -> "_FakeRegKey":
                    return self

                def __exit__(self, *_args) -> bool:
                    return False

            def _fake_open_key(hive, subkey, *_args, **_kwargs):
                if hive == winreg.HKEY_CURRENT_USER and subkey == r"Software\Valve\Steam":
                    return _FakeRegKey(str(reg_steam))
                raise OSError("not found in sandbox")

            def _fake_query_value(key_obj, val_name):
                if isinstance(key_obj, _FakeRegKey) and val_name == "SteamPath":
                    return (key_obj._val, winreg.REG_SZ)
                raise OSError("missing value")

            with self._env_for_roots(self.roots), mock.patch.object(
                path_utils, "get_local_drives", return_value=[]
            ), mock.patch.object(winreg, "OpenKey", side_effect=_fake_open_key), mock.patch.object(
                winreg, "QueryValueEx", side_effect=_fake_query_value
            ):
                _reset_path_utils_caches()
                found_udirs = path_utils._find_local_steam_userdata_dirs()
                self.assertGreaterEqual(len(found_udirs), 2)
                self.assertEqual(normalize_path_key(found_udirs[0]), normalize_path_key(reg_steam / "userdata"))
                self.assertIn(
                    normalize_path_key(pf_steam / "userdata"),
                    [normalize_path_key(p) for p in found_udirs],
                )
                dec_reg = decode_portable_path(r"%STEAM_USERDATA%\999999\620")
                self.assertEqual(
                    normalize_path_key(dec_reg),
                    normalize_path_key(reg_steam / "userdata" / "111111" / "620"),
                )

    def test_E2E_T1_F3_05_kfm_bidirectional_documents_fallback_and_merge(self) -> None:
        _, _, _ = self.roots, self.steam_dir, self.data_dir
        roots_a, _, _ = self._create_sandbox_roots(self.tmp / "pc_a")
        roots_b, _, _ = self._create_sandbox_roots(self.tmp / "pc_b")
        od_b = self.tmp / "pc_b" / "UserProfile" / "OneDrive"
        od_docs_b = od_b / "Documents"
        # Remove standard Documents on PC-B so only OneDrive KFM Documents exists
        shutil.rmtree(roots_b.documents, ignore_errors=True)
        self._write_file(od_docs_b / "MyGame" / "slot.sav", b"pc-b-save")
        self._write_file(roots_a.documents / "MyGame" / "slot.sav", b"pc-a-save")

        with self._env_for_roots(roots_a):
            encoded_a = encode_portable_path(str(roots_a.documents / "MyGame"))
        with self._env_for_roots(roots_b, extra={"OneDrive": str(od_b)}):
            decoded_b = decode_portable_path(encoded_a)
            self.assertEqual(normalize_path_key(decoded_b), normalize_path_key(od_docs_b / "MyGame"))
            keys_b = _cross_pc_match_keys(str(od_docs_b / "MyGame"))
            self.assertIn("docs_rel::mygame", keys_b)

            e_b = self._make_entry(od_docs_b / "MyGame", "MyGame", SourceType.SYSTEM, "Docs", entry_id="pc_b_id")
            manifest = {
                "entries": [
                    {
                        "entry_id": "pc_a_id",
                        "name": "MyGame",
                        "source_path": encoded_a,
                        "source_type": "Sistema",
                        "root_label": "Docs",
                        "zip_rel_path": "Sistema/MyGame__pc_a_id.zip",
                    }
                ]
            }
            merged = merge_entries([e_b], BackupConfig(destination_dir=str(self.tmp / "V")), current_manifest=manifest)
            self.assertEqual(len(merged), 1)
            self.assertEqual(merged[0].entry_id, "pc_a_id")

    def test_E2E_T1_F3_06_safe_roaming_emulator_discovery_and_valid_utime_restore(self) -> None:
        gse_dir = self.roots.roaming_appdata / "Goldberg SteamEmu Saves" / "620"
        self._write_file(gse_dir / "save.dat", b"gse-data")
        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        entries = SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=False)
        self.assertTrue(any(normalize_path_key(e.source_path) == normalize_path_key(gse_dir) for e in entries))

        dest = self.tmp / "Vault_F3_06"
        target_e = next(e for e in entries if normalize_path_key(e.source_path) == normalize_path_key(gse_dir))
        BackupEngine(dest).run_backup([target_e])
        snaps = list_available_snapshots(dest)
        out = self.tmp / "Out_F3_06"
        res = restore_snapshot_entries(snaps[0], snaps[0].entries, custom_target_root=out, create_safety_backup=False)
        self.assertTrue(res[0].success, res[0].errors)

    # --- Area F4: Config Persistence, Corruption/Lock Resilience & Validation ---

    def test_E2E_T1_F4_01_config_roundtrip_export_import_per_dest_baselines(self) -> None:
        cfg_path = self.data_dir / "config.json"
        store = ConfigStore(cfg_path)
        dest_a = str(self.tmp / "VaultA")
        cfg = BackupConfig(
            destination_dir=dest_a,
            theme_mode="Light",
            language="en",
            keep_previous_count=5,
            sync_baselines_by_dest={"destA": {"e1": {"sig": "abc"}}},
        )
        store.save(cfg)
        exp_path = self.tmp / "exported.json"
        store.export_to(exp_path, cfg)

        store2 = ConfigStore(self.data_dir / "config2.json")
        imported = store2.import_from(exp_path)
        self.assertEqual(imported.theme_mode, "Light")
        self.assertEqual(imported.language, "en")
        self.assertEqual(imported.keep_previous_count, 5)
        self.assertIn("destA", imported.sync_baselines_by_dest)

    def test_E2E_T1_F4_02_corrupt_config_bak_and_force_true_recovery(self) -> None:
        cfg_path = self.data_dir / "config.json"
        cfg_path.write_text("{bad-json", encoding="utf-8")
        store = ConfigStore(cfg_path)
        loaded = store.load()
        self.assertTrue(store.load_failed)
        self.assertEqual(store.load_failed_reason, "corrupt")
        self.assertTrue(bool(store.last_load_error))
        self.assertEqual(len(list(self.data_dir.glob("config.corrupt.*.bak"))), 1)

        loaded.destination_dir = str(self.tmp / "RecoveredVault")
        store.save(loaded, force=True)
        self.assertFalse(store.load_failed)
        self.assertIsNone(store.load_failed_reason)
        parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["destination_dir"], encode_portable_path(str(self.tmp / "RecoveredVault")))

        # Verify startup banner when real GameSaveBackupApp launches with corrupt config.json
        ui_data_dir = self.tmp / "Data_F4_02_UI"
        orig_show_banner = GameSaveBackupApp._show_result_banner
        banner_calls: List[str] = []

        def _spy_banner(inst, text: str, border_color: str = "#16A34A") -> None:
            banner_calls.append(str(text))
            orig_show_banner(inst, text, border_color=border_color)

        with mock.patch.object(GameSaveBackupApp, "_show_result_banner", new=_spy_banner):
            app, cleanup = self._launch_real_app(
                ui_data_dir,
                self.tmp / "App_F4_02_UI",
                dest_dir=self.tmp / "V_F4_02_UI",
                raw_config_text="{bad-json",
            )
            try:
                self.assertTrue(app.config_store.load_failed)
                self.assertEqual(app.config_store.load_failed_reason, "corrupt")
                self.assertTrue(bool(app.config_store.last_load_error))
                self.assertGreaterEqual(len(banner_calls), 1, "M4 [A8] startup banner must be shown when load_failed=True")
                banner_txt = str(app.result_banner_lbl.cget("text"))
                self.assertTrue(bool(banner_txt.strip()))
                self.assertTrue(any(tok in banner_txt.lower() for tok in ("corrot", "corrupt", "config")))
            finally:
                cleanup()

    def test_E2E_T1_F4_03_locked_config_in_memory_export_leaves_disk_untouched(self) -> None:
        cfg_path = self.data_dir / "config.json"
        cfg_path.write_text('{"version": 2, "destination_dir": "D:\\\\Orig"}', encoding="utf-8")
        store = ConfigStore(cfg_path)
        store.load_failed = True
        store.load_failed_reason = "locked"
        in_mem_cfg = BackupConfig(destination_dir=str(self.tmp / "InMemDest"), heavy_warning_mb=800)
        exp_path = self.tmp / "in_mem_export.json"
        store.export_to(exp_path, in_mem_cfg)
        exported = json.loads(exp_path.read_text(encoding="utf-8"))
        self.assertEqual(exported["heavy_warning_mb"], 800)
        self.assertIn("Orig", cfg_path.read_text(encoding="utf-8"))

    def test_E2E_T1_F4_04_theme_mode_and_language_normalization_on_load_and_import(self) -> None:
        cfg_path = self.data_dir / "config.json"
        valid_dest = str(self.tmp / "ValidVault")
        cfg_path.write_text(
            json.dumps({"version": 2, "destination_dir": valid_dest, "theme_mode": "light", "language": "EN"}),
            encoding="utf-8",
        )
        store = ConfigStore(cfg_path)
        cfg = store.load()
        self.assertEqual(cfg.theme_mode, "Light")
        self.assertEqual(cfg.language, "en")

        imp_path = self.tmp / "imp_theme.json"
        imp_path.write_text(
            json.dumps({"version": 2, "destination_dir": valid_dest, "theme_mode": "SYSTEM", "entries": {}}),
            encoding="utf-8",
        )
        cfg2 = store.import_from(imp_path)
        self.assertEqual(cfg2.theme_mode, "System")

    def test_E2E_T1_F4_05_valid_destination_dir_accepted(self) -> None:
        app = self._dummy_app(self.data_dir, self.tmp / "Vault_F4_05")
        cand = self.tmp / "MyCleanVault"
        cand.mkdir(parents=True, exist_ok=True)
        ok, reason = app._validate_destination_dir(str(cand))
        self.assertTrue(ok, reason)
        forb, freason = is_forbidden_library_or_dest_root(
            cand, extra_forbidden=[self.data_dir], allow_temp=True, allow_secondary_drive_root=False
        )
        self.assertFalse(forb, freason)

    def test_E2E_T1_F4_06_import_config_resets_ui_state_and_previews_theme(self) -> None:
        dest = self.tmp / "Vault_F4_06"
        dest.mkdir(parents=True, exist_ok=True)
        app = self._dummy_app(self.data_dir, dest)
        stale_entry = self._make_entry(self.tmp / "Stale", "StaleGame")
        app.entries = [stale_entry]
        app._entries_by_id = {stale_entry.entry_id: stale_entry}
        app._open_info_entry_id = stale_entry.entry_id

        imp_file = self.tmp / "imp_ui.json"
        imp_file.write_text(
            json.dumps({"version": 2, "destination_dir": str(dest), "theme_mode": "Light", "entries": {}}),
            encoding="utf-8",
        )
        with mock.patch("game_save_backup.ui.filedialog.askopenfilename", return_value=str(imp_file)):
            app._import_config()

        self.assertEqual(app.entries, [])
        self.assertEqual(app._entries_by_id, {})
        self.assertIsNone(app._open_info_entry_id)
        app._preview_theme.assert_called_with("Light")
        app._refresh_sidebar_backup_status.assert_called()
        app.start_scan.assert_called_once()

    # --- Area F5: Multi-PC Sync Analysis, Baselines, Conflict & Pull/Push ---

    def test_E2E_T1_F5_01_switch_destination_swaps_sync_baselines_by_dest(self) -> None:
        va = str(self.tmp / "VaultA")
        vb = str(self.tmp / "VaultB")
        enc_a = encode_portable_path(va)
        enc_b = encode_portable_path(vb)
        cfg = BackupConfig(
            destination_dir=va,
            sync_baselines={"e1": {"sig": "from_A"}},
            sync_baselines_by_dest={
                enc_a: {"e1": {"sig": "from_A"}},
                enc_b: {"e2": {"sig": "from_B"}},
            },
        )
        switch_config_destination(cfg, vb)
        self.assertEqual(normalize_path_key(cfg.destination_dir), normalize_path_key(vb))
        self.assertEqual(cfg.sync_baselines, {"e2": {"sig": "from_B"}})
        self.assertEqual(cfg.sync_baselines_by_dest[enc_a], {"e1": {"sig": "from_A"}})

    def test_E2E_T1_F5_02_over_96mb_file_conflict_detected_via_local_meta_sig(self) -> None:
        save_dir = self.tmp / "Saves_F5_02"
        mt0 = 1_700_000_000_000_000_000
        mt_local = mt0 + 10_000_000_000
        mt_remote = mt0 + 20_000_000_000
        sz = 100 * 1024 * 1024
        self._write_sparse_large_file(save_dir / "big.bin", sz, mtime_ns=mt_local)
        entry = self._make_entry(save_dir, "HugeSaveGame")

        mitem_baseline = {
            "entry_id": entry.entry_id,
            "name": entry.name,
            "source_path": encode_portable_path(str(save_dir)),
            "latest_mtime_ns": mt0,
            "file_count": 1,
            "files": [{"rel_path": "big.bin", "size": sz, "mtime_ns": mt0, "sha256": "aaa"}],
        }
        baseline = build_sync_baseline_entry(
            mitem_baseline, mt0, 1, sz, local_files=[("big.bin", sz, mt0, save_dir / "big.bin")]
        )
        mitem_remote = {
            "entry_id": entry.entry_id,
            "name": entry.name,
            "source_path": encode_portable_path(str(save_dir)),
            "latest_mtime_ns": mt_remote,
            "file_count": 1,
            "files": [{"rel_path": "big.bin", "size": sz, "mtime_ns": mt_remote, "sha256": "bbb"}],
        }
        cur_manifest = {"timestamp": "2026-01-01", "machine_id": "OTHER-PC", "entries": [mitem_remote]}
        analyze_entries(
            [entry],
            heavy_warning_mb=500,
            current_manifest=cur_manifest,
            sync_baselines={entry.entry_id: baseline},
        )
        self.assertEqual(entry.sync_state, SyncState.CONFLICT)

    def test_E2E_T1_F5_03_manifest_backslash_rel_path_matches_local_in_sync(self) -> None:
        save_dir = self.tmp / "Saves_F5_03"
        f = self._write_file(save_dir / "sub" / "slot.sav", b"identical-content", mtime_ns=1_700_000_000_000_000_000)
        digest = sha256_file(f)
        entry = self._make_entry(save_dir, "SlashNormGame")
        mitem = {
            "entry_id": entry.entry_id,
            "name": entry.name,
            "source_path": encode_portable_path(str(save_dir)),
            "latest_mtime_ns": 1_700_000_000_000_000_000,
            "file_count": 1,
            "uncompressed_bytes": f.stat().st_size,
            "compressed_bytes": 20,
            "files": [{"rel_path": r"sub\slot.sav", "size": f.stat().st_size, "mtime_ns": 1_700_000_000_000_000_000, "sha256": digest}],
        }
        analyze_entries([entry], 500, current_manifest={"timestamp": "t", "machine_id": "PC", "entries": [mitem]})
        self.assertEqual(entry.sync_state, SyncState.IN_SYNC)

    def test_E2E_T1_F5_04_sync_pc_filters_selected_and_resets_in_current_backup(self) -> None:
        dest = self.tmp / "Vault_F5_04"
        self._write_file(dest / CURRENT_DIR_NAME / "manifest.json", json.dumps({"version": 2, "entries": []}).encode("utf-8"))

        e3_dir = self.tmp / "Saves_F5_04_E3"
        self._write_file(e3_dir / "s.sav", b"x")
        e3 = self._make_entry(e3_dir, "ResetBackupFlag")
        e3.in_current_backup = True
        analyze_entries([e3], 500, current_manifest=None)
        self.assertFalse(e3.in_current_backup)
        self.assertEqual(e3.sync_state, SyncState.LOCAL_ONLY)

        app = self._dummy_app(self.data_dir, dest)
        e1 = self._make_entry(self.tmp / "S1", "SelectedConflict", selected=True)
        e1.sync_state = SyncState.CONFLICT
        e2 = self._make_entry(self.tmp / "S2", "UnselectedConflict", selected=False)
        e2.sync_state = SyncState.CONFLICT
        p1 = self._make_entry(self.tmp / "P1", "SelectedPull", selected=True)
        p1.sync_state = SyncState.BACKUP_NEWER
        p2 = self._make_entry(self.tmp / "P2", "UnselectedPull", selected=False)
        p2.sync_state = SyncState.BACKUP_NEWER
        app.entries = [e1, e2, p1, p2]
        captured_msgs: List[str] = []
        captured_btns: List[list] = []

        def _cap_modal(**kwargs):
            captured_msgs.append(kwargs.get("message", ""))
            captured_btns.append(kwargs.get("buttons", []))
            return "close"

        app._show_in_app_modal = mock.Mock(side_effect=_cap_modal)
        app._on_sync_pc_click()
        self.assertTrue(captured_msgs)
        self.assertIn("1 percorsi", captured_msgs[0])
        self.assertGreaterEqual(captured_msgs[0].count("1 percorsi"), 2, "M4 [M5] both conflicts and to_pull must filter on e.selected")
        self.assertNotIn("2 percorsi", captured_msgs[0])
        pull_btns = [b for b in captured_btns[0] if b[0] == "pull_only"]
        self.assertEqual(len(pull_btns), 1)
        self.assertIn("(1 ", pull_btns[0][1])

        app.entries = [p1, p2]
        app._show_in_app_modal = mock.Mock(return_value="pull_only")
        app._execute_multi_pc_sync = mock.Mock()
        app._on_sync_pc_click()
        self.assertEqual(app._execute_multi_pc_sync.call_count, 1)
        self.assertEqual(app._execute_multi_pc_sync.call_args.kwargs.get("pull_entries"), [p1])

    def test_E2E_T1_F5_05_committed_manifest_and_close_drain_reconciliation(self) -> None:
        dest = self.tmp / "Vault_F5_05"
        save_dir = self.tmp / "Saves_F5_05"
        self._write_file(save_dir / "s.sav", b"committed")
        entry = self._make_entry(save_dir, "CommittedManifestGame")
        rep = BackupEngine(dest).run_backup([entry])
        self.assertTrue(rep.rotated)
        self.assertIsInstance(rep.committed_manifest, dict)
        assert rep.committed_manifest is not None
        self.assertEqual(rep.committed_manifest["entries"][0]["entry_id"], entry.entry_id)

        app, cleanup = self._launch_real_app(self.data_dir, self.tmp / "App_F5_05", dest_dir=dest)
        try:
            app.entries = [entry]
            app._entries_by_id = {entry.entry_id: entry}
            app._event_queue.put(("BACKUP_DONE", rep))
            app._on_close()
            reloaded = ConfigStore(self.data_dir / "config.json").load()
            self.assertIn(entry.entry_id, reloaded.sync_baselines)
        finally:
            cleanup()

    def test_E2E_T1_F5_06_sync_pc_defers_mc_clone_until_modals_confirm(self) -> None:
        dest = self.tmp / "Vault_F5_06"
        mc_world = self.roots.roaming_appdata / "Minecraft Bedrock" / "Users" / "12345" / "games" / "com.mojang" / "minecraftWorlds" / "w1"
        self._write_file(mc_world / "level.dat", b"mc-local")
        self._write_file(mc_world / "levelname.txt", b"WorldOne")
        mc_entry = self._make_entry(mc_world, "WorldOne", SourceType.OFFICIAL, "Bedrock")
        BackupEngine(dest).run_backup([mc_entry])
        mc_entry.sync_state = SyncState.CONFLICT
        mc_entry.size_bytes = 600 * 1024 * 1024

        app = self._dummy_app(self.data_dir, dest)
        app.config.heavy_warning_mb = 500
        app.entries = [mc_entry]
        app._entries_by_id = {mc_entry.entry_id: mc_entry}
        app._show_in_app_modal = mock.Mock(side_effect=["resolve_conflicts", "confirm"])
        app._resolve_conflicts_modal = mock.Mock(return_value=([mc_entry], True, True))
        app._execute_multi_pc_sync = mock.Mock()

        with mock.patch.object(ui_mod, "clone_local_minecraft_world_for_conflict", wraps=clone_local_minecraft_world_for_conflict) as clone_spy:
            app._on_sync_pc_click()
            clone_spy.assert_called_once()
            self.assertEqual(clone_spy.call_count, 1)
        app._execute_multi_pc_sync.assert_called_once()
        self.assertEqual(app._execute_multi_pc_sync.call_count, 1)
        self.assertEqual(app._show_in_app_modal.call_count, 2)
        self.assertTrue(app._execute_multi_pc_sync.call_args.kwargs.get("run_backup_after"))
        self.assertTrue(any("__copia_" in p.name for p in mc_world.parent.iterdir()))

    # --- Area F6: UI Lifecycle, Modals, Layout, Custom/Ignore & Filtering ---

    def test_E2E_T1_F6_01_backup_start_and_handle_backup_done_deterministic_status(self) -> None:
        dest = self.tmp / "Vault_F6_01"
        save_dir = self.tmp / "Saves_F6_01"
        self._write_file(save_dir / "s.sav", b"payload")
        e_ok = self._make_entry(save_dir, "HeavyConflictGame")
        e_ok.exists = True
        e_ok.selected = True
        e_ok.size_bytes = 600 * 1024 * 1024
        e_ok.sync_state = SyncState.CONFLICT

        app = self._dummy_app(self.data_dir, dest)
        app.config.heavy_warning_mb = 500
        app.entries = [e_ok]
        app._entries_by_id = {e_ok.entry_id: e_ok}
        app._start_backup_worker = mock.Mock()
        app._show_in_app_modal = mock.Mock(side_effect=["keep_local", "continue"])
        # Trigger backup start when user opts to proceed
        e_ready = self._make_entry(save_dir, "ReadyLocal")
        e_ready.exists = True
        e_ready.selected = True
        app.entries = [e_ready]
        app._entries_by_id = {e_ready.entry_id: e_ready}
        app._on_backup_or_cancel()
        app._start_backup_worker.assert_called_once()

        # Verify _handle_backup_done restores HEAVY + CONFLICT deterministically
        e_ok.sync_state = SyncState.CONFLICT
        app.entries = [e_ok]
        app._entries_by_id = {e_ok.entry_id: e_ok}
        rep = BackupRunReport(
            timestamp="2026-01-01",
            destination_root=str(dest),
            compression_mode="deflate_max",
            rotated=True,
            ok_count=0,
            results=[],
        )
        app._handle_backup_done(rep)
        self.assertEqual(e_ok.status, EntryStatus.HEAVY)

    def test_E2E_T1_F6_02_save_custom_adopts_archived_only_and_passes_appid(self) -> None:
        dest = self.tmp / "Vault_F6_02"
        custom_dir = self.tmp / "CyberpunkCustom"
        self._write_file(custom_dir / "sav.dat", b"cp2077")
        arch_id = "archived_cp_01"
        arch_entry = SaveEntry(
            entry_id=arch_id,
            name="Cyberpunk 2077",
            source_path=str(custom_dir),
            source_type=SourceType.CUSTOM,
            root_label="Personalizzato",
            status=EntryStatus.ARCHIVED_ONLY,
            exists=False,
            in_current_backup=True,
            appid="1091500",
        )
        BackupEngine(dest).run_backup([self._make_entry(custom_dir, "Cyberpunk 2077", entry_id=arch_id, appid="1091500")])

        app, cleanup = self._launch_real_app(
            self.data_dir,
            self.tmp / "App_F6_02",
            dest_dir=dest,
            config_overrides={"download_icons": True},
        )
        try:
            # Drain initial after(140) scan worker so _is_busy is False before invoking Add
            self._drain_initial_scan(app)

            app.entries = [arch_entry]
            app._entries_by_id = {arch_id: arch_entry}
            app.show_page("add")
            app._add_path_var.set(str(custom_dir))
            app._add_name_var.set("Cyberpunk 2077")
            app.update()

            btns = self._find_buttons_by_text(app._pages["add"], "Aggiungi")
            if not btns:
                btns = self._find_buttons_by_text(app._pages["add"], "Add")
            self.assertTrue(btns, "Add button not found on Add page")

            icon_called = threading.Event()

            def _icon_side_effect(*_a, **_kw) -> bool:
                icon_called.set()
                return True

            with mock.patch.object(app.icon_manager, "fetch_game_icon_online", side_effect=_icon_side_effect) as icon_spy:
                btns[0].invoke()
                app.update()
                self.assertTrue(icon_called.wait(timeout=2.0), "Icon download thread did not invoke fetch_game_icon_online")

            matching = [e for e in app.entries if normalize_path_key(e.source_path) == normalize_path_key(custom_dir)]
            self.assertEqual(len(matching), 1)
            self.assertEqual(matching[0].entry_id, arch_id)
            self.assertNotEqual(matching[0].status, EntryStatus.ARCHIVED_ONLY)
            self.assertEqual(matching[0].appid, "1091500")
            self.assertTrue(icon_spy.called)
            passed_appid = (
                icon_spy.call_args.kwargs.get("appid")
                if "appid" in icon_spy.call_args.kwargs
                else (icon_spy.call_args.args[1] if len(icon_spy.call_args.args) > 1 else None)
            )
            self.assertEqual(passed_appid, "1091500", "M4 [UI-M4] save_custom must pass appid='1091500' to fetch_game_icon_online")
            cfg_disk = json.loads((self.data_dir / "config.json").read_text(encoding="utf-8"))
            self.assertIn(arch_id, cfg_disk.get("entries", {}))
            self.assertEqual(cfg_disk["entries"][arch_id].get("appid"), "1091500")
        finally:
            cleanup()

    def test_E2E_T1_F6_03_subfolder_of_ignored_allowed_and_unignore_sets_selected_true(self) -> None:
        ign_parent = self.roots.documents / "GameX"
        sub_dir = ign_parent / "SubSaves"
        self._write_file(sub_dir / "slot1.sav", b"sub-save")

        e_ign = self._make_entry(ign_parent, "GameX", SourceType.SYSTEM, "Documents", selected=False, entry_id="ign_gamex")
        e_ign.ignored = True
        e_ign.is_candidate = False

        ok_sub, _, _, err_sub = GameSaveBackupApp._validate_custom_entry_input(
            str(sub_dir), "GameX Sub", existing_entries=[]
        )
        self.assertTrue(ok_sub, err_sub)

        dest = self.tmp / "Vault_F6_03"
        app = self._dummy_app(self.data_dir, dest)
        d_ign = e_ign.to_config_dict()
        d_ign["selected"] = False
        app.config.entries[e_ign.entry_id] = d_ign
        e_other = self._make_entry(self.roots.documents / "OtherGame", "OtherGame", SourceType.SYSTEM, "Documents")
        e_other.ignored = True
        e_other.selected = False
        e_other.is_candidate = False
        app.config.entries[e_other.entry_id] = e_other.to_config_dict()
        app.entries = [e_other]
        app._entries_by_id = {e_other.entry_id: e_other}

        app._unignore_single(e_other.entry_id)
        self.assertFalse(e_other.ignored)
        self.assertTrue(e_other.selected)
        self.assertTrue(app.config.entries[e_other.entry_id]["selected"])

        # Verify _unignore_all sets selected=True only for non-candidates (is_candidate=False)
        e_nc = self._make_entry(
            self.roots.documents / "NonCandUnign", "NonCandUnign", SourceType.SYSTEM, "Documents", selected=False
        )
        e_nc.ignored = True
        e_nc.is_candidate = False
        e_cand = self._make_entry(
            self.roots.documents / "CandUnign", "CandUnign", SourceType.CANDIDATE, "Documents", selected=False
        )
        e_cand.ignored = True
        e_cand.is_candidate = True
        app.config.entries[e_nc.entry_id] = e_nc.to_config_dict()
        app.config.entries[e_cand.entry_id] = e_cand.to_config_dict()
        app.entries.extend([e_nc, e_cand])
        app._entries_by_id[e_nc.entry_id] = e_nc
        app._entries_by_id[e_cand.entry_id] = e_cand

        app._unignore_all()
        self.assertFalse(e_nc.ignored)
        self.assertTrue(e_nc.selected)
        self.assertTrue(app.config.entries[e_nc.entry_id]["selected"])
        self.assertFalse(app.config.entries[e_ign.entry_id]["ignored"])
        self.assertTrue(app.config.entries[e_ign.entry_id]["selected"])
        self.assertFalse(e_cand.ignored)
        self.assertFalse(e_cand.selected)
        self.assertFalse(app.config.entries[e_cand.entry_id]["selected"])

    def test_E2E_T1_F6_04_bulk_restore_count_remove_purge_and_keep_1_to_10(self) -> None:
        dest = self.tmp / "Vault_F6_04"
        s1 = self.tmp / "S1"
        s2 = self.tmp / "S2"
        s3 = self.tmp / "S3"
        for p in (s1, s2, s3):
            self._write_file(p / "save.dat", b"data")
        entries = [self._make_entry(p, p.name) for p in (s1, s2, s3)]
        BackupEngine(dest).run_backup(entries)

        app, cleanup = self._launch_real_app(self.data_dir, self.tmp / "App_F6_04", dest_dir=dest)
        try:
            self._drain_initial_scan(app)
            app.show_page("restore")
            app.update()
            app._bulk_restore_select(True)
            app.update()
            self.assertEqual(len(app._restore_selected_keys), 3)
            self.assertIn("(3)", str(app._restore_go_btn.cget("text")))

            app._bulk_restore_select(False)
            app.update()
            self.assertEqual(len(app._restore_selected_keys), 0)
            self.assertNotIn("(3)", str(app._restore_go_btn.cget("text")))

            # Remove custom entry purges sync_baselines and sync_baselines_by_dest
            c_entry = entries[0]
            app.entries = list(entries)
            app._entries_by_id = {e.entry_id: e for e in entries}
            app.config.entries[c_entry.entry_id] = c_entry.to_config_dict()
            app.config.sync_baselines[c_entry.entry_id] = {"sig": "x"}
            enc_dest = encode_portable_path(str(dest))
            app.config.sync_baselines_by_dest[enc_dest] = {c_entry.entry_id: {"sig": "x"}}
            c_entry.in_current_backup = False
            with mock.patch.object(app, "_refresh_sidebar_backup_status") as sb_spy:
                app._remove_custom_entry(c_entry.entry_id)
            sb_spy.assert_called()
            self.assertNotIn(c_entry.entry_id, app.config.sync_baselines)
            self.assertNotIn(c_entry.entry_id, app.config.sync_baselines_by_dest.get(enc_dest, {}))

            # Keep count dropdown supports 1..10
            keep_vals = list(app._set_keep_select.cget("values")) if hasattr(app._set_keep_select, "cget") else list(getattr(app._set_keep_select, "_values", []))
            self.assertEqual(keep_vals, [str(i) for i in range(1, 11)])
        finally:
            cleanup()

    def test_E2E_T1_F6_05_settings_theme_revert_on_nav_and_table_column_width(self) -> None:
        dest = self.tmp / "Vault_F6_05"
        app, cleanup = self._launch_real_app(
            self.data_dir,
            self.tmp / "App_F6_05",
            dest_dir=dest,
            config_overrides={"theme_mode": "Dark"},
        )
        try:
            app.show_page("settings")
            app._preview_theme("Light")
            app._set_theme_var.set("Light")
            app.update()

            app.show_page("backup")
            app.update()
            self.assertEqual(app.config.theme_mode, "Dark")
            self.assertEqual(app._set_theme_var.get(), "Dark")

            expected_min = (
                app._col_sel_w
                + app._col_icon_w
                + app._col_game_w
                + app._col_path_min_w
                + app._col_size_w
                + app._col_status_w
                + app._col_actions_w
            )
            self.assertEqual(app._compute_min_table_width(), expected_min)

            # Narrowing path width yields extra space to Stato keeping actions at right edge
            self.assertTrue(hasattr(app, "_col_path_w"), "M4 [UI-B1] explicit _col_path_w contract missing")
            target_w = 1100
            app._col_path_w = 180
            bounds = app._compute_column_bounds(target_w)
            path_w = bounds[3][1] - bounds[3][0]
            status_w = bounds[5][1] - bounds[5][0]
            self.assertEqual(path_w, 180)
            self.assertGreater(status_w, app._col_status_w)
            self.assertEqual(bounds[-1][1], target_w)
        finally:
            cleanup()

    def test_E2E_T1_F6_06_modal_closes_popups_entry_updated_copies_and_is_ui_alive(self) -> None:
        from dataclasses import replace as dc_replace

        dest = self.tmp / "Vault_F6_06"
        save_dir = self.tmp / "Saves_F6_06"
        self._write_file(save_dir / "s.sav", b"1")
        g1_dir = self.tmp / "Grp1_Docs"
        g2_dir = self.tmp / "Grp1_Local"
        self._write_file(g1_dir / "a.sav", b"1")
        self._write_file(g2_dir / "b.sav", b"2")

        app, cleanup = self._launch_real_app(self.data_dir, self.tmp / "App_F6_06", dest_dir=dest)
        try:
            self.assertTrue(hasattr(app, "_is_ui_alive"), "M4 [UI-M1] _is_ui_alive missing")
            self.assertTrue(app._is_ui_alive())

            # Drain initial after(140) scan worker before seeding custom UI rows
            self._drain_initial_scan(app)

            with mock.patch.object(app, "_close_floating_popups", wraps=app._close_floating_popups) as close_spy:
                app._modal_auto_response = "ok"
                app._show_in_app_modal("Test", "Msg", [("ok", "OK", "#2563EB", "#1D4ED8")])
                close_spy.assert_called()

            app.config.group_entries = True
            e_single = self._make_entry(
                save_dir, "AppID 900001", SourceType.OFFICIAL, "Steam", entry_id="single_900001", appid="900001"
            )
            e_g1 = self._make_entry(
                g1_dir, "AppID 900002", SourceType.OFFICIAL, "Documents", entry_id="grp_1", appid="900002"
            )
            e_g2 = self._make_entry(
                g2_dir, "AppID 900002", SourceType.SYSTEM, "AppData/Local", entry_id="grp_2", appid="900002"
            )
            app.entries = [e_single, e_g1, e_g2]
            app._entries_by_id = {x.entry_id: x for x in app.entries}
            app._expanded_groups.add("appid:900002")
            app._render_rows()
            app.update()

            rw_single = app._row_widgets[e_single.entry_id]
            rw_child = app._row_widgets[e_g1.entry_id]
            gw = app._group_widgets["appid:900002"]
            self.assertFalse(rw_single.is_child)
            self.assertTrue(rw_child.is_child)
            child_txt_before = app._table_canvas.itemcget(rw_child.name_id, "text")
            self.assertTrue("Origine:" in child_txt_before or "Origin:" in child_txt_before)

            app._event_queue.put(("ENTRY_UPDATED", dc_replace(e_single, name="Resolved Single Game")))
            app._event_queue.put(("ENTRY_UPDATED", dc_replace(e_g1, name="Resolved Group Game")))
            app._poll_events()

            self.assertEqual(app._entries_by_id[e_single.entry_id].name, "Resolved Single Game")
            self.assertEqual(app._entries_by_id[e_g1.entry_id].name, "Resolved Group Game")
            self.assertEqual(app._table_canvas.itemcget(rw_single.name_id, "text"), "Resolved Single Game")
            self.assertEqual(app._table_canvas.itemcget(gw.name_id, "text"), "Resolved Group Game")
            self.assertEqual(app._table_canvas.itemcget(rw_child.name_id, "text"), child_txt_before)

            self.assertTrue(hasattr(app, "_on_close"))
            app._on_close()
            self.assertFalse(app._is_ui_alive())
        finally:
            cleanup()

    # --- Area F7: SEED_FOLDERS Cleanup & Launcher/Store Discovery ---

    def test_E2E_T1_F7_01_seed_folders_keeps_mod_and_drops_logs_and_2minecraft(self) -> None:
        self._write_file(self.roots.documents / "MOD" / "save.dat", b"mod-save")
        self._write_file(self.roots.documents / "Cyberpunk 2077" / "log.txt", b"log")
        self._write_file(self.roots.local_appdata / "Children of Silentown" / "Player.log", b"log")
        self._write_file(self.roots.locallow_appdata / "TDR" / "x.tmp", b"tmp")
        self._write_file(self.roots.locallow_appdata / "Bennett Foddy" / "Getting Over It" / "Player.log", b"log")
        self._write_file(self.roots.locallow_appdata / "The Irregular Corp" / "PC Building Simulator" / "Player.log", b"log")
        self._write_file(self.roots.locallow_appdata / "Epic Games Publishing" / "PC Building Simulator 2" / "Player.log", b"log")
        self._write_file(
            self.roots.roaming_appdata / "2Minecraft Bedrock" / "Users" / "111" / "games" / "com.mojang" / "minecraftWorlds" / "w1" / "level.dat",
            b"legacy-ignored",
        )
        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        entries = SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=False)
        paths = {normalize_path_key(e.source_path) for e in entries}
        self.assertIn(normalize_path_key(self.roots.documents / "MOD"), paths)
        self.assertNotIn(normalize_path_key(self.roots.documents / "Cyberpunk 2077"), paths)
        self.assertNotIn(normalize_path_key(self.roots.local_appdata / "Children of Silentown"), paths)
        self.assertNotIn(normalize_path_key(self.roots.locallow_appdata / "TDR"), paths)
        for dropped in ("bennett foddy", "the irregular corp", "epic games publishing"):
            self.assertFalse(any(dropped in p.lower() for p in paths))
        self.assertFalse(any("2minecraft bedrock" in p.lower() for p in paths))

    def test_E2E_T1_F7_02_epic_item_manifest_suggest_discover_backup_and_restore(self) -> None:
        epic_lib = self.tmp / "EpicGames"
        game_dir = epic_lib / "AlanWake2"
        save_dir = game_dir / "Saves"
        self._write_file(save_dir / "slot1.sav", b"alan-wake-save")
        manifest_dir = (self.roots.program_data or self.tmp) / "Epic" / "EpicGamesLauncher" / "Data" / "Manifests"
        self._write_file(
            manifest_dir / "aw2.item",
            json.dumps(
                {
                    "DisplayName": "Alan Wake 2",
                    "InstallLocation": str(game_dir),
                    "CatalogNamespace": "fn",
                    "CatalogItemId": "1234",
                    "AppName": "AW2",
                    "bIsIncompleteInstall": False,
                    "bIsApplication": True,
                }
            ).encode("utf-8"),
        )
        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        with self._env_for_roots(self.roots):
            suggested = suggest_default_game_roots(resolver, roots=self.roots)
            self.assertIn(normalize_path_key(epic_lib), {normalize_path_key(s) for s in suggested})
            entries = SaveDiscovery(self.roots, resolver).discover_all(
                game_library_roots=suggested, enable_heuristics=False
            )
        epic_entries = [e for e in entries if normalize_path_key(e.source_path) == normalize_path_key(save_dir)]
        self.assertEqual(len(epic_entries), 1)
        self.assertIn("Alan Wake 2", epic_entries[0].name)

        dest = self.tmp / "Vault_F7_02"
        rep = BackupEngine(dest).run_backup(epic_entries, game_library_roots=suggested)
        self.assertTrue(rep.rotated)
        shutil.rmtree(save_dir)
        snaps = list_available_snapshots(dest)
        res = restore_snapshot_entries(snaps[0], snaps[0].entries, game_library_roots=suggested, create_safety_backup=False)
        self.assertTrue(res[0].success, res[0].errors)
        self.assertEqual((save_dir / "slot1.sav").read_bytes(), b"alan-wake-save")

    def test_E2E_T1_F7_03_rockstar_games_per_title_profile_isolation_and_roundtrip(self) -> None:
        gta_prof = self.roots.documents / "Rockstar Games" / "GTA V" / "Profiles" / "DFE3B7FD"
        rdr_prof = self.roots.documents / "Rockstar Games" / "Red Dead Redemption 2" / "Profiles" / "ABCD1234"
        self._write_file(gta_prof / "SGTA50000", b"gta-save")
        self._write_file(rdr_prof / "SRDR30000", b"rdr-save")

        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        entries = SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=False)
        paths = {normalize_path_key(e.source_path) for e in entries}
        self.assertIn(normalize_path_key(gta_prof), paths)
        self.assertIn(normalize_path_key(rdr_prof), paths)
        self.assertNotIn(normalize_path_key(self.roots.documents / "Rockstar Games"), paths)

        groups = group_save_entries(entries, enabled=True)
        self.assertGreaterEqual(len(groups), 2)

        dest = self.tmp / "Vault_F7_03"
        rep = BackupEngine(dest).run_backup(entries)
        self.assertTrue(rep.rotated)
        shutil.rmtree(gta_prof)
        snaps = list_available_snapshots(dest)
        res = restore_snapshot_entries(snaps[0], snaps[0].entries, create_safety_backup=False)
        self.assertTrue(all(r.success for r in res))
        self.assertEqual((gta_prof / "SGTA50000").read_bytes(), b"gta-save")

    def test_E2E_T1_F7_04_gog_galaxy_config_and_sqlite_db_discovery_and_roundtrip(self) -> None:
        gog_lib = self.tmp / "GOGGames"
        w3_dir = gog_lib / "Witcher3"
        w3_save = w3_dir / "Saves"
        self._write_file(w3_save / "s.sav", b"geralt-save")
        galaxy_dir = (self.roots.program_data or self.tmp) / "GOG.com" / "Galaxy"
        self._write_file(galaxy_dir / "config.json", json.dumps({"libraryPath": str(gog_lib)}).encode("utf-8"))
        db_path = galaxy_dir / "storage" / "galaxy-2.0.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("CREATE TABLE InstalledBaseProducts (productId INTEGER, installationPath TEXT)")
            conn.execute("CREATE TABLE LimitedDetails (productId INTEGER, title TEXT)")
            conn.execute("INSERT INTO InstalledBaseProducts VALUES (1207664643, ?)", (str(w3_dir),))
            conn.execute("INSERT INTO LimitedDetails VALUES (1207664643, 'The Witcher 3: Wild Hunt')")
            conn.commit()
        finally:
            conn.close()

        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        with self._env_for_roots(self.roots):
            suggested = suggest_default_game_roots(resolver, roots=self.roots)
            self.assertIn(normalize_path_key(gog_lib), {normalize_path_key(s) for s in suggested})
            entries = SaveDiscovery(self.roots, resolver).discover_all(
                game_library_roots=suggested, enable_heuristics=False
            )
        w3_entries = [e for e in entries if normalize_path_key(e.source_path) == normalize_path_key(w3_save)]
        self.assertEqual(len(w3_entries), 1)
        dest = self.tmp / "Vault_F7_04"
        BackupEngine(dest).run_backup(w3_entries, game_library_roots=suggested)
        shutil.rmtree(w3_save)
        snaps = list_available_snapshots(dest)
        res = restore_snapshot_entries(snaps[0], snaps[0].entries, game_library_roots=suggested, create_safety_backup=False)
        self.assertTrue(res[0].success)
        self.assertEqual((w3_save / "s.sav").read_bytes(), b"geralt-save")

    def test_E2E_T1_F7_05_heroic_config_legendary_gog_discovery_and_roundtrip(self) -> None:
        heroic_lib = self.tmp / "HeroicGames"
        ctrl_dir = heroic_lib / "Control"
        ctrl_save = ctrl_dir / "Saves"
        self._write_file(ctrl_save / "slot.sav", b"jesse-faden")
        heroic_cfg = self.roots.roaming_appdata / "heroic"
        self._write_file(heroic_cfg / "config.json", json.dumps({"defaultInstallPath": str(heroic_lib)}).encode("utf-8"))
        self._write_file(
            heroic_cfg / "legendaryConfig" / "legendary" / "installed.json",
            json.dumps({"ControlApp": {"app_name": "ControlApp", "title": "Control", "install_path": str(ctrl_dir)}}).encode("utf-8"),
        )
        self._write_file(heroic_cfg / "gog_store" / "installed.json", json.dumps({"installed": []}).encode("utf-8"))

        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        with self._env_for_roots(self.roots):
            suggested = suggest_default_game_roots(resolver, roots=self.roots)
            self.assertIn(normalize_path_key(heroic_lib), {normalize_path_key(s) for s in suggested})
            entries = SaveDiscovery(self.roots, resolver).discover_all(
                game_library_roots=suggested, enable_heuristics=False
            )
        found = [e for e in entries if normalize_path_key(e.source_path) == normalize_path_key(ctrl_save)]
        self.assertEqual(len(found), 1)
        self.assertIn("Control", found[0].name)

        dest = self.tmp / "Vault_F7_05"
        BackupEngine(dest).run_backup(found, game_library_roots=suggested)
        shutil.rmtree(ctrl_save)
        snaps = list_available_snapshots(dest)
        res = restore_snapshot_entries(snaps[0], snaps[0].entries, game_library_roots=suggested, create_safety_backup=False)
        self.assertTrue(res[0].success)
        self.assertEqual((ctrl_save / "slot.sav").read_bytes(), b"jesse-faden")

    def test_E2E_T1_F7_06_minecraft_alt_launchers_and_spinoffs_discovery_and_roundtrip(self) -> None:
        w_mmc = self.roots.roaming_appdata / "MultiMC" / "instances" / "Inst1" / ".minecraft" / "saves" / "W1"
        w_atl = self.roots.roaming_appdata / "ATLauncher" / "instances" / "Inst2" / "saves" / "W2"
        w_gdl = self.roots.roaming_appdata / "gdlauncher_carbon" / "instances" / "Inst3" / "saves" / "W3"
        w_lun = self.roots.user_profile / ".lunarclient" / "offline" / "multiver" / "saves" / "W4"
        dng = self.roots.local_appdata / "Dungeons"
        leg = self.roots.local_appdata / "Legends"
        for w in (w_mmc, w_atl, w_gdl, w_lun):
            self._write_file(w / "level.dat", f"world-{w.name}".encode("utf-8"))
        self._write_file(dng / "123" / "Characters" / "c.dat", b"dungeons-char")
        self._write_file(leg / "save.dat", b"legends-save")

        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        entries = SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=False)
        by_path = {normalize_path_key(e.source_path): e for e in entries}
        for w in (w_mmc, w_atl, w_gdl, w_lun, dng, leg):
            self.assertIn(normalize_path_key(w), by_path, f"Missing discovery for {w}")
            self.assertEqual(by_path[normalize_path_key(w)].source_type, SourceType.OFFICIAL)

        dest = self.tmp / "Vault_F7_06"
        rep = BackupEngine(dest).run_backup(entries)
        self.assertTrue(rep.rotated)
        shutil.rmtree(w_mmc)
        snaps = list_available_snapshots(dest)
        res = restore_snapshot_entries(snaps[0], snaps[0].entries, create_safety_backup=False)
        self.assertTrue(all(r.success for r in res))
        self.assertEqual((w_mmc / "level.dat").read_bytes(), b"world-W1")

    # --- Area F8: Console Emulator Discovery, Isolation & Backup/Restore ---

    def test_E2E_T1_F8_01_azahar_and_lime3ds_discovery_encode_backup_restore(self) -> None:
        az = self.roots.roaming_appdata / "Azahar" / "sdmc" / "Nintendo 3DS" / "id0" / "id1" / "title" / "00040000" / "00031600"
        lm = self.roots.roaming_appdata / "Lime3DS" / "sdmc" / "Nintendo 3DS" / "id0" / "id1" / "title" / "00040000" / "00031700"
        self._write_file(az / "data" / "00000001" / "save.bin", b"azahar-3ds")
        self._write_file(lm / "data" / "00000001" / "save.bin", b"lime-3ds")

        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        with self._env_for_roots(self.roots):
            entries = SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=True)
            paths = {normalize_path_key(e.source_path): e for e in entries}
            self.assertIn(normalize_path_key(az), paths)
            self.assertIn(normalize_path_key(lm), paths)
            self.assertEqual(paths[normalize_path_key(az)].source_type, SourceType.EMULATOR)
            self.assertEqual(paths[normalize_path_key(lm)].source_type, SourceType.EMULATOR)

            enc = encode_portable_path(str(az))
            self.assertEqual(normalize_path_key(decode_portable_path(enc)), normalize_path_key(az))

            dest = self.tmp / "Vault_F8_01"
            BackupEngine(dest).run_backup([paths[normalize_path_key(az)], paths[normalize_path_key(lm)]])
            shutil.rmtree(az)
            snaps = list_available_snapshots(dest)
            res = restore_snapshot_entries(snaps[0], snaps[0].entries, create_safety_backup=False)
            self.assertTrue(all(r.success for r in res))
            self.assertEqual((az / "data" / "00000001" / "save.bin").read_bytes(), b"azahar-3ds")

    def test_E2E_T1_F8_02_sudachi_suyu_eden_switch_forks_roundtrip(self) -> None:
        emus = ("sudachi", "suyu", "eden")
        save_paths = []
        for idx, emu in enumerate(emus):
            p = self.roots.roaming_appdata / emu / "nand" / "user" / "save" / "0000000000000000" / "prof1" / f"010015200002200{idx}"
            self._write_file(p / "save.dat", f"switch-{emu}".encode("utf-8"))
            save_paths.append(p)

        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        with self._env_for_roots(self.roots):
            entries = SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=False)
            by_p = {normalize_path_key(e.source_path): e for e in entries}
            for p in save_paths:
                self.assertIn(normalize_path_key(p), by_p)
                self.assertEqual(by_p[normalize_path_key(p)].source_type, SourceType.EMULATOR)

            dest = self.tmp / "Vault_F8_02"
            BackupEngine(dest).run_backup([by_p[normalize_path_key(p)] for p in save_paths])
            shutil.rmtree(save_paths[0])
            snaps = list_available_snapshots(dest)
            res = restore_snapshot_entries(snaps[0], snaps[0].entries, create_safety_backup=False)
            self.assertTrue(all(r.success for r in res))
            self.assertEqual((save_paths[0] / "save.dat").read_bytes(), b"switch-sudachi")

    def test_E2E_T1_F8_03_dolphin_gc_and_wii_docs_and_roaming_roundtrip(self) -> None:
        gc_docs = self.roots.documents / "Dolphin Emulator" / "GC" / "USA"
        wii_docs = self.roots.documents / "Dolphin Emulator" / "Wii" / "title" / "00010000" / "524d4345"
        gc_roam = self.roots.roaming_appdata / "Dolphin Emulator" / "GC" / "EUR"
        self._write_file(gc_docs / "MemoryCardA.USA.raw", b"gc-usa")
        self._write_file(wii_docs / "data.bin", b"wii-data")
        self._write_file(gc_roam / "MemoryCardA.EUR.raw", b"gc-eur")

        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        with self._env_for_roots(self.roots):
            entries = SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=False)
            by_p = {normalize_path_key(e.source_path): e for e in entries}
            for p in (gc_docs, wii_docs, gc_roam):
                self.assertIn(normalize_path_key(p), by_p)
                self.assertEqual(by_p[normalize_path_key(p)].source_type, SourceType.EMULATOR)
            dest = self.tmp / "Vault_F8_03"
            BackupEngine(dest).run_backup(list(by_p.values()))
            shutil.rmtree(wii_docs)
            snaps = list_available_snapshots(dest)
            res = restore_snapshot_entries(snaps[0], snaps[0].entries, create_safety_backup=False)
            self.assertTrue(all(r.success for r in res))
            self.assertEqual((wii_docs / "data.bin").read_bytes(), b"wii-data")

    def test_E2E_T1_F8_04_pcsx2_memcards_and_sstates_roundtrip(self) -> None:
        mc_docs = self.roots.documents / "PCSX2" / "memcards"
        ss_docs = self.roots.documents / "PCSX2" / "sstates"
        mc_roam = self.roots.roaming_appdata / "PCSX2" / "memcards"
        self._write_file(mc_docs / "Mcd001.ps2", b"ps2-mc1")
        self._write_file(ss_docs / "SLUS.00.p2s", b"ps2-ss1")
        self._write_file(mc_roam / "Mcd002.ps2", b"ps2-mc2")

        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        with self._env_for_roots(self.roots):
            entries = SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=False)
            by_p = {normalize_path_key(e.source_path): e for e in entries}
            for p in (mc_docs, ss_docs, mc_roam):
                self.assertIn(normalize_path_key(p), by_p)
                self.assertEqual(by_p[normalize_path_key(p)].source_type, SourceType.EMULATOR)
            dest = self.tmp / "Vault_F8_04"
            BackupEngine(dest).run_backup(list(by_p.values()))
            shutil.rmtree(mc_docs)
            snaps = list_available_snapshots(dest)
            res = restore_snapshot_entries(snaps[0], snaps[0].entries, create_safety_backup=False)
            self.assertTrue(all(r.success for r in res))
            self.assertEqual((mc_docs / "Mcd001.ps2").read_bytes(), b"ps2-mc1")

    def test_E2E_T1_F8_05_rpcs3_and_ppsspp_roundtrip(self) -> None:
        rp = self.roots.roaming_appdata / "rpcs3" / "dev_hdd0" / "home" / "00000001" / "savedata" / "BLUS30443"
        pp_d = self.roots.documents / "PPSSPP" / "PSP" / "SAVEDATA" / "ULUS10565"
        pp_r = self.roots.roaming_appdata / "PPSSPP" / "PSP" / "SAVEDATA" / "NPJH50443"
        self._write_file(rp / "PARAM.SFO", b"ps3-sfo")
        self._write_file(pp_d / "DATA.BIN", b"psp-docs")
        self._write_file(pp_r / "DATA.BIN", b"psp-roam")

        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        with self._env_for_roots(self.roots):
            entries = SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=False)
            by_p = {normalize_path_key(e.source_path): e for e in entries}
            for p in (rp, pp_d, pp_r):
                self.assertIn(normalize_path_key(p), by_p)
                self.assertEqual(by_p[normalize_path_key(p)].source_type, SourceType.EMULATOR)
            dest = self.tmp / "Vault_F8_05"
            BackupEngine(dest).run_backup(list(by_p.values()))
            shutil.rmtree(rp)
            snaps = list_available_snapshots(dest)
            res = restore_snapshot_entries(snaps[0], snaps[0].entries, create_safety_backup=False)
            self.assertTrue(all(r.success for r in res))
            self.assertEqual((rp / "PARAM.SFO").read_bytes(), b"ps3-sfo")

    def test_E2E_T1_F8_06_cemu_and_retroarch_roundtrip(self) -> None:
        cemu_u = self.roots.roaming_appdata / "Cemu" / "mlc01" / "usr" / "save" / "00050000" / "101c9400" / "user" / "80000001"
        ra_sav = self.roots.roaming_appdata / "RetroArch" / "saves"
        ra_sta = self.roots.roaming_appdata / "RetroArch" / "states"
        self._write_file(cemu_u / "game_data.sav", b"botw-wiiu")
        self._write_file(ra_sav / "zelda.srm", b"srm")
        self._write_file(ra_sta / "zelda.state", b"state")

        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        with self._env_for_roots(self.roots):
            entries = SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=False)
            by_p = {normalize_path_key(e.source_path): e for e in entries}
            for p in (cemu_u, ra_sav, ra_sta):
                self.assertIn(normalize_path_key(p), by_p)
                self.assertEqual(by_p[normalize_path_key(p)].source_type, SourceType.EMULATOR)
            dest = self.tmp / "Vault_F8_06"
            BackupEngine(dest).run_backup(list(by_p.values()))
            shutil.rmtree(cemu_u)
            snaps = list_available_snapshots(dest)
            res = restore_snapshot_entries(snaps[0], snaps[0].entries, create_safety_backup=False)
            self.assertTrue(all(r.success for r in res))
            self.assertEqual((cemu_u / "game_data.sav").read_bytes(), b"botw-wiiu")

    # --- Area F9: Multi-Language Support (i18n) ---

    def test_E2E_T1_F9_01_builtin_locales_key_and_placeholder_parity(self) -> None:
        loc_dir = Path(ui_mod.__file__).resolve().parent / "locales"
        it_cat = json.loads((loc_dir / "it.json").read_text(encoding="utf-8-sig"))
        en_cat = json.loads((loc_dir / "en.json").read_text(encoding="utf-8-sig"))
        self.assertEqual(set(it_cat.keys()), set(en_cat.keys()))

        ph_re = re.compile(r"\{([a-zA-Z0-9_]+)(?:[:!][^}]*)?\}")
        for k in it_cat:
            self.assertEqual(set(ph_re.findall(it_cat[k])), set(ph_re.findall(en_cat[k])), f"Placeholder mismatch on {k}")

        set_language("it")
        self.assertEqual(tr("enum.source_type.official"), "Ufficiale")
        set_language("en")
        self.assertEqual(tr("enum.source_type.official"), "Official")

    def test_E2E_T1_F9_02_auto_language_windows_ui_locale_detection(self) -> None:
        if os.name != "nt":
            self.assertIn(set_language("auto"), ("it", "en"))
            return
        with mock.patch.object(ctypes.windll.kernel32, "GetUserDefaultUILanguage", return_value=0x0410):
            self.assertEqual(set_language("auto"), "it")
        with mock.patch.object(ctypes.windll.kernel32, "GetUserDefaultUILanguage", return_value=0x0409):
            self.assertEqual(set_language("auto"), "en")
        with mock.patch.object(ctypes.windll.kernel32, "GetUserDefaultUILanguage", return_value=0x040C):
            self.assertEqual(set_language("auto"), "en")

    def test_E2E_T1_F9_03_external_locale_loading_and_fallback_chain(self) -> None:
        ext_dir = self.data_dir / "locales"
        self._write_file(
            ext_dir / "fr.json",
            json.dumps({"_lang_name": "Français", "nav.backup": "Sauvegardes"}).encode("utf-8"),
        )
        langs = list_available_languages(self.data_dir)
        self.assertIn(("fr", "Français"), langs)
        self.assertEqual(langs[0][0], "it")
        self.assertEqual(langs[1][0], "en")

        active = set_language("fr", self.data_dir)
        self.assertEqual(active, "fr")
        self.assertEqual(tr("nav.backup"), "Sauvegardes")
        # Unprovided key falls back to English
        self.assertEqual(tr("enum.source_type.official"), "Official")

    def test_E2E_T1_F9_04_disk_serialization_invariant_under_english_locale(self) -> None:
        set_language("en")
        self.assertEqual(SourceType.OFFICIAL.display_label(), "Official")
        self.assertEqual(SourceType.OFFICIAL.value, "Ufficiale")

        save_dir = self.tmp / "Saves_F9_04"
        self._write_file(save_dir / "s.sav", b"123")
        entry = self._make_entry(save_dir, "InvariantGame", SourceType.OFFICIAL, "Steam")
        dest = self.tmp / "Vault_F9_04"
        BackupEngine(dest).run_backup([entry])

        store = ConfigStore(self.data_dir / "config.json")
        cfg = BackupConfig(destination_dir=str(dest), language="en")
        store.save(cfg, [entry])

        self.assertTrue((dest / "Corrente" / "manifest.json").is_file())
        man = json.loads((dest / "Corrente" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(man["entries"][0]["source_type"], "Ufficiale")
        self.assertEqual(man["entries"][0]["status"], "Verificato OK")

    def test_E2E_T1_F9_05_filter_tags_internal_ids_and_legacy_labels_language_invariant(self) -> None:
        self.assertIn("official", ALL_FILTER_TAGS, "M4 RM-Sec5 internal filter IDs missing in ALL_FILTER_TAGS")
        e_off = self._make_entry(self.tmp / "O", "Off", SourceType.OFFICIAL, "Steam")
        e_emu = self._make_entry(self.tmp / "E", "Emu", SourceType.EMULATOR, "RetroArch")
        for lang in ("it", "en"):
            set_language(lang)
            self.assertTrue(GameSaveBackupApp._entry_matches_single_filter_tag(e_off, "official"))
            self.assertTrue(GameSaveBackupApp._entry_matches_single_filter_tag(e_off, "Ufficiali"))
            self.assertTrue(GameSaveBackupApp._entry_matches_single_filter_tag(e_emu, "standalone"))
            self.assertTrue(GameSaveBackupApp._entry_matches_single_filter_tag(e_emu, "Standalone / SteamEmu"))

    def test_E2E_T1_F9_06_real_app_ui_smoke_and_adaptive_widths_across_locales(self) -> None:
        self._write_file(
            self.data_dir / "locales" / "fr.json",
            json.dumps({"_lang_name": "Français", "nav.backup": "Sauvegardes", "backup.start_btn": "Démarrer la sauvegarde"}).encode("utf-8"),
        )
        dest = self.tmp / "Vault_F9_06"
        for lang in ("it", "en", "fr"):
            sub_data = self.tmp / f"data_{lang}"
            if lang == "fr":
                shutil.copytree(self.data_dir / "locales", sub_data / "locales", dirs_exist_ok=True)
            app, cleanup = self._launch_real_app(
                sub_data,
                self.tmp / f"app_{lang}",
                dest_dir=dest,
                config_overrides={"language": lang},
            )
            try:
                self.assertEqual(get_language(), lang, f"M4 RM-Sec5 language '{lang}' not activated on GameSaveBackupApp")
                for page_key in ("backup", "add", "restore", "libraries", "settings"):
                    app.show_page(page_key)
                    app.update()
                for nav_btn in app._nav_buttons.values():
                    self.assertGreater(nav_btn.winfo_reqwidth(), 0)
            finally:
                cleanup()


# ==============================================================================
# TIER 2 — BOUNDARY, EDGE & NEGATIVE CASES (54 TESTS: 6 PER FEATURE AREA)
# ==============================================================================


class TestE2ETier2BoundaryAndNegative(_E2EBaseTestCase):
    # --- Area F1 Boundary & Negative ---

    def test_E2E_T2_F1_01_never_mix_sessions_when_new_file_locked_or_sibling_added(self) -> None:
        dest = self.tmp / "Vault_T2_F1_01"
        save_dir = self.tmp / "Saves_T2_F1_01"
        self._write_file(save_dir / "a.sav", b"a-v1")
        entry = self._make_entry(save_dir, "NoHybridNewFile")
        BackupEngine(dest).run_backup([entry])

        f_b = self._write_file(save_dir / "b.sav", b"b-locked")
        f_c = self._write_file(save_dir / "c.sav", b"c-readable")
        with self._exclusive_win_lock(f_b):
            rep = BackupEngine(dest).run_backup([entry])
        self.assertTrue(rep.rotated)
        self.assertEqual(rep.results[0].status, EntryStatus.WARNING)
        man = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        assert man is not None
        item = man["entries"][0]
        with zipfile.ZipFile(dest / CURRENT_DIR_NAME / item["zip_rel_path"], "r") as zf:
            self.assertEqual(set(zf.namelist()), {"a.sav", "c.sav"})
        self.assertEqual(f_c.read_bytes(), b"c-readable")

    def test_E2E_T2_F1_02_incomplete_prev_item_not_preserved_as_complete(self) -> None:
        dest = self.tmp / "Vault_T2_F1_02"
        save_dir = self.tmp / "Saves_T2_F1_02"
        self._write_file(save_dir / "a.sav", b"a-v1")
        f_b = self._write_file(save_dir / "b.sav", b"b-v1")
        entry = self._make_entry(save_dir, "PartialPrev")
        with self._exclusive_win_lock(f_b):
            rep1 = BackupEngine(dest).run_backup([entry])
        self.assertEqual(rep1.results[0].status, EntryStatus.WARNING)

        # Now b.sav becomes readable while a.sav unchanged -> must build clean OK ZIP
        rep2 = BackupEngine(dest).run_backup([entry])
        self.assertTrue(rep2.rotated)
        self.assertEqual(rep2.results[0].status, EntryStatus.OK)
        self.assertFalse(rep2.results[0].reused_from_previous)
        man = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        assert man is not None
        with zipfile.ZipFile(dest / CURRENT_DIR_NAME / man["entries"][0]["zip_rel_path"], "r") as zf:
            self.assertEqual(set(zf.namelist()), {"a.sav", "b.sav"})

    def test_E2E_T2_F1_03_valid_old_current_tmp_survives_corrupt_incorso(self) -> None:
        dest = self.tmp / "Vault_T2_F1_03"
        self._write_file(dest / CURRENT_DIR_NAME / "manifest.json", json.dumps({"version": 2, "entries": []}).encode("utf-8"))
        self._write_file(dest / "_OldCurrent_Tmp" / "manifest.json", json.dumps({"version": 2, "entries": [{"entry_id": "keep"}]}).encode("utf-8"))
        (dest / "_InCorso").mkdir(parents=True, exist_ok=True)
        (dest / "_InCorso" / "partial.tmp").write_bytes(b"junk")

        self.assertTrue(recover_interrupted_rotation_if_needed(dest))
        self.assertFalse((dest / "_OldCurrent_Tmp").exists())
        snaps = list_available_snapshots(dest)
        self.assertTrue(any(any(e.get("entry_id") == "keep" for e in s.entries) for s in snaps))

    def test_E2E_T2_F1_04_early_rotation_oserror_rolls_back_cleanly(self) -> None:
        dest = self.tmp / "Vault_T2_F1_04"
        save_dir = self.tmp / "Saves_T2_F1_04"
        self._write_file(save_dir / "s.sav", b"v1")
        entry = self._make_entry(save_dir, "RollbackEarly")
        engine = BackupEngine(dest)
        engine.run_backup([entry])
        self._write_file(save_dir / "s.sav", b"v2")

        orig_rename = engine._rename_resilient

        def _fail_prev1_to_prev2(src: Path, dst: Path, *args, **kwargs) -> None:
            if src.name == PREV_1_DIR_NAME and dst.name == PREV_2_DIR_NAME:
                raise OSError("early failure")
            return orig_rename(src, dst, *args, **kwargs)

        (dest / PREV_1_DIR_NAME).mkdir(exist_ok=True)
        self._write_file(dest / PREV_1_DIR_NAME / "manifest.json", json.dumps({"version": 2, "entries": []}).encode("utf-8"))
        with mock.patch.object(engine, "_rename_resilient", side_effect=_fail_prev1_to_prev2):
            rep = engine.run_backup([entry])

        self.assertFalse(rep.rotated)
        self.assertTrue((dest / CURRENT_DIR_NAME / "manifest.json").is_file())
        self.assertTrue((dest / PREV_1_DIR_NAME / "manifest.json").is_file())

    def test_E2E_T2_F1_05_preserved_complete_prev_item_keeps_manifest_warnings_empty(self) -> None:
        dest = self.tmp / "Vault_T2_F1_05"
        save_dir = self.tmp / "Saves_T2_F1_05"
        f = self._write_file(save_dir / "locked.sav", b"clean-v1")
        entry = self._make_entry(save_dir, "CleanManifestOnLock")
        BackupEngine(dest).run_backup([entry])

        logs_warn: List[Tuple[str, str]] = []
        with self._exclusive_win_lock(f):
            rep = BackupEngine(dest).run_backup([entry], on_log=lambda lvl, msg: logs_warn.append((lvl, msg)))
        self.assertTrue(rep.rotated)
        self.assertEqual(rep.results[0].status, EntryStatus.WARNING)
        self.assertTrue(any("WARNING" in lvl for lvl, _ in logs_warn))
        man = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        assert man is not None
        self.assertEqual(man["entries"][0].get("warnings", []), [])

    def test_E2E_T2_F1_06_sanitize_filename_dos_reserved_and_boundary_inputs(self) -> None:
        for res in ("CON", "PRN", "AUX", "NUL", "COM1", "LPT9"):
            out = sanitize_filename(res)
            self.assertEqual(out, f"_{res}")
        self.assertEqual(sanitize_filename("..."), "backup")
        self.assertEqual(sanitize_filename(""), "backup")
        edge_long = ("A" * 88) + ". . .extra"
        out_long = sanitize_filename(edge_long)
        self.assertLessEqual(len(out_long), 90)
        self.assertFalse(out_long.endswith("."))
        self.assertFalse(out_long.endswith(" "))

    # --- Area F2 Boundary & Negative ---

    def test_E2E_T2_F2_01_two_phase_aborts_on_sha_mismatch_leaving_target_intact(self) -> None:
        dest = self.tmp / "Vault_T2_F2_01"
        cur_dir = dest / CURRENT_DIR_NAME
        target_dir = self.tmp / "Target_T2_F2_01"
        f1 = self._write_file(target_dir / "file1.sav", b"pre-existing-1")
        orphan = self._write_file(target_dir / "orphan.sav", b"pre-existing-orphan")

        zpath = cur_dir / "Custom" / "BadSha.zip"
        zpath.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("file1.sav", b"new-1")
            zf.writestr("file2.sav", b"new-2")

        tmp_f = self._write_file(self.tmp / "h1.bin", b"new-1")
        sha1 = sha256_file(tmp_f)
        item = {
            "entry_id": "badsha_1",
            "name": "BadSha",
            "source_path": str(target_dir),
            "zip_rel_path": "Custom/BadSha.zip",
            "files": [
                {"rel_path": "file1.sav", "size": 5, "mtime_ns": 1, "sha256": sha1},
                {"rel_path": "file2.sav", "size": 5, "mtime_ns": 1, "sha256": "0" * 64},
            ],
        }
        snap = SnapshotInfo(CURRENT_DIR_NAME, cur_dir, "2026-01-01", "deflate_max", [item], 0, 10)
        res = restore_snapshot_entries(snap, [item], create_safety_backup=False)
        self.assertFalse(res[0].success)
        self.assertEqual(f1.read_bytes(), b"pre-existing-1", "M2 [C2] Phase 2 must NOT touch target_dir on Phase 1 SHA mismatch")
        self.assertTrue(orphan.exists())
        self.assertEqual(list(target_dir.rglob(".__gsv_tmp__*")), [])

    def test_E2E_T2_F2_02_zip_slip_and_midstream_cancel_leave_target_clean(self) -> None:
        dest = self.tmp / "Vault_T2_F2_02"
        cur_dir = dest / CURRENT_DIR_NAME
        target_dir = self.tmp / "Target_T2_F2_02"
        target_dir.mkdir(parents=True, exist_ok=True)
        zpath = cur_dir / "Custom" / "Slip.zip"
        zpath.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("../../escape.sav", b"evil")
            zf.writestr(r"C:\abs.sav", b"evil2")
            zf.writestr("/root.sav", b"evil3")

        item = {
            "entry_id": "slip_1",
            "name": "Slip",
            "source_path": str(target_dir),
            "zip_rel_path": "Custom/Slip.zip",
        }
        snap = SnapshotInfo(CURRENT_DIR_NAME, cur_dir, "2026-01-01", "deflate_max", [item], 0, 10)
        res = restore_snapshot_entries(snap, [item], create_safety_backup=False)
        self.assertFalse(res[0].success)
        self.assertFalse((self.tmp / "escape.sav").exists())

        cancel_ev = threading.Event()
        cancel_ev.set()
        res_cancel = restore_snapshot_entries(snap, [item], create_safety_backup=False, cancel_event=cancel_ev)
        self.assertTrue(res_cancel[0].cancelled)
        self.assertFalse(res_cancel[0].success)
        self.assertEqual(list(target_dir.rglob(".__gsv_tmp__*")), [])

    def test_E2E_T2_F2_03_empty_files_list_fails_restore_without_pruning(self) -> None:
        dest = self.tmp / "Vault_T2_F2_03"
        cur_dir = dest / CURRENT_DIR_NAME
        target_dir = self.tmp / "Target_T2_F2_03"
        keep = self._write_file(target_dir / "local.sav", b"stay")
        zpath = cur_dir / "Custom" / "EmptyList.zip"
        zpath.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("local.sav", b"other")
        item = {
            "entry_id": "empty_files_1",
            "name": "EmptyList",
            "source_path": str(target_dir),
            "zip_rel_path": "Custom/EmptyList.zip",
            "files": [],
        }
        snap = SnapshotInfo(CURRENT_DIR_NAME, cur_dir, "2026-01-01", "deflate_max", [item], 0, 0)
        res = restore_snapshot_entries(snap, [item], create_safety_backup=False)
        self.assertFalse(res[0].success, "M2 [C3] empty files=[] must fail restore immediately")
        self.assertEqual(res[0].restored_files, 0)
        self.assertEqual(keep.read_bytes(), b"stay")

    def test_E2E_T2_F2_04_windows_case_collision_rejected_in_restore_verify_and_import(self) -> None:
        if os.name != "nt":
            self.assertEqual(normalize_manifest_rel_case_key("a/B"), "a/B")
            return
        self.assertEqual(normalize_manifest_rel_case_key("sub/Save.dat"), normalize_manifest_rel_case_key("sub/save.dat"))
        dest = self.tmp / "Vault_T2_F2_04"
        cur_dir = dest / CURRENT_DIR_NAME
        zpath = cur_dir / "Custom" / "CaseColl.zip"
        zpath.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("sub/Save.dat", b"upper")
            zf.writestr("sub/save.dat", b"lower")

        recs = [
            VerifiedFileRecord("sub/Save.dat", 5, 1, sha256_file(self._write_file(self.tmp / "u", b"upper"))),
            VerifiedFileRecord("sub/save.dat", 5, 1, sha256_file(self._write_file(self.tmp / "l", b"lower"))),
        ]
        ok_v, _, errs_v = verify_zip_against_records(zpath, recs)
        self.assertFalse(ok_v, f"M2 [A3] verify_zip_against_records must reject case collision: {errs_v}")

        target_dir = self.tmp / "Target_T2_F2_04"
        item = {
            "entry_id": "cc_1",
            "name": "CaseColl",
            "source_path": str(target_dir),
            "zip_rel_path": "Custom/CaseColl.zip",
            "files": [r.to_dict() for r in recs],
        }
        snap = SnapshotInfo(CURRENT_DIR_NAME, cur_dir, "2026-01-01", "deflate_max", [item], 0, 10)
        res = restore_snapshot_entries(snap, [item], create_safety_backup=False)
        self.assertFalse(res[0].success, "M2 [A3] restore_snapshot_entries must reject Windows case collision")

        leg_zip = self.tmp / "leg_cc.zip"
        with zipfile.ZipFile(leg_zip, "w") as zf:
            zf.writestr("G/sub/Save.dat", b"1")
            zf.writestr("G/sub/save.dat", b"2")
        imp_res = import_legacy_zip_subfolder_to_current(dest, leg_zip, "G", self._make_entry(target_dir, "G"))
        self.assertIsNone(imp_res, "M2 [A3] import_legacy_zip_subfolder_to_current must reject case collision")

    def test_E2E_T2_F2_05_import_legacy_zip_rolls_back_on_manifest_oserror(self) -> None:
        dest = self.tmp / "Vault_T2_F2_05"
        save_dir = self.tmp / "Saves_T2_F2_05"
        self._write_file(save_dir / "orig.sav", b"original-archive")
        entry = self._make_entry(save_dir, "RollbackImport")
        BackupEngine(dest).run_backup([entry])
        orig_zip = dest / CURRENT_DIR_NAME / make_zip_rel_path(entry)
        orig_bytes = orig_zip.read_bytes()

        leg_zip = self.tmp / "leg_new.zip"
        with zipfile.ZipFile(leg_zip, "w") as zf:
            zf.writestr("RollbackImport/new.sav", b"replacement")

        orig_write_text = Path.write_text

        def _fail_manifest_write(p_self: Path, data: str, *args, **kwargs):
            if p_self.name.startswith("manifest."):
                raise OSError("disk full on manifest")
            return orig_write_text(p_self, data, *args, **kwargs)

        with mock.patch.object(Path, "write_text", autospec=True, side_effect=_fail_manifest_write):
            res = import_legacy_zip_subfolder_to_current(dest, leg_zip, "RollbackImport", entry)

        self.assertIsNone(res)
        self.assertEqual(orig_zip.read_bytes(), orig_bytes, "M2 [A7] must roll back .prev.bak.zip -> dest_zip on OSError")

    def test_E2E_T2_F2_06_bedrock_rejects_traversal_zip_and_streams_large_levelname(self) -> None:
        cur_dir = self.tmp / "Vault_T2_F2_06" / CURRENT_DIR_NAME
        cur_dir.mkdir(parents=True, exist_ok=True)
        outside_zip = self.tmp / "evil.zip"
        with zipfile.ZipFile(outside_zip, "w") as zf:
            zf.writestr("12345/games/com.mojang/minecraftWorlds/w1/levelname.txt", b"EvilWorld")

        z_ok = cur_dir / "Ufficiale" / "ok_mc.zip"
        z_ok.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(z_ok, "w") as zf:
            zf.writestr("12345/games/com.mojang/minecraftWorlds/w2/level.dat", b"x")
            zf.writestr("12345/games/com.mojang/minecraftWorlds/w2/levelname.txt", b"BigTitle\n" + (b"Z" * (1024 * 1024)))

        manifest = {
            "entries": [
                {
                    "entry_id": "evil_br",
                    "name": "Minecraft Bedrock",
                    "source_path": str(self.roots.roaming_appdata / "Minecraft Bedrock" / "Users"),
                    "zip_rel_path": "../../evil.zip",
                    "files": [{"rel_path": "12345/games/com.mojang/minecraftWorlds/w1/levelname.txt", "size": 9, "mtime_ns": 1, "sha256": "a"}],
                },
                {
                    "entry_id": "ok_br",
                    "name": "Minecraft Bedrock",
                    "source_path": str(self.roots.roaming_appdata / "Minecraft Bedrock" / "Users"),
                    "zip_rel_path": "Ufficiale/ok_mc.zip",
                    "files": [
                        {"rel_path": "12345/games/com.mojang/minecraftWorlds/w2/level.dat", "size": 1, "mtime_ns": 1, "sha256": "a"},
                        {"rel_path": "12345/games/com.mojang/minecraftWorlds/w2/levelname.txt", "size": 1048585, "mtime_ns": 1, "sha256": "b"},
                    ],
                },
            ]
        }
        expanded, _ = expand_legacy_minecraft_manifest(manifest, snapshot_dir=cur_dir)
        assert expanded is not None
        names = [e.get("name", "") for e in expanded["entries"]]
        self.assertFalse(any("EvilWorld" in n for n in names))
        self.assertTrue(any("BigTitle" in n for n in names))

    # --- Area F3 Boundary & Negative ---

    def test_E2E_T2_F3_01_batch_restore_prevents_two_foreign_accounts_colliding(self) -> None:
        local_u = self.steam_dir / "userdata" / "333333"
        (local_u / "620").mkdir(parents=True, exist_ok=True)
        dest = self.tmp / "Vault_T2_F3_01"
        cur_dir = dest / CURRENT_DIR_NAME
        cur_dir.mkdir(parents=True, exist_ok=True)

        items = []
        for acc in ("111111", "222222"):
            zrel = f"Ufficiale/P2_{acc}.zip"
            zpath = cur_dir / zrel
            zpath.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("slot.sav", f"from-{acc}".encode("utf-8"))
            sha = sha256_file(self._write_file(self.tmp / f"s_{acc}", f"from-{acc}".encode("utf-8")))
            items.append(
                {
                    "entry_id": f"e_{acc}",
                    "name": f"Portal 2 ({acc})",
                    "source_path": rf"%STEAM_USERDATA%\{acc}\620",
                    "zip_rel_path": zrel,
                    "files": [{"rel_path": "slot.sav", "size": 11, "mtime_ns": 1, "sha256": sha}],
                }
            )
        snap = SnapshotInfo(CURRENT_DIR_NAME, cur_dir, "2026-01-01", "deflate_max", items, 0, 22)
        with self._env_for_roots(self.roots), mock.patch.object(
            path_utils, "_find_local_steam_userdata_dirs", return_value=[self.steam_dir / "userdata"]
        ):
            _reset_path_utils_caches()
            res = restore_snapshot_entries(snap, items, create_safety_backup=False)
            self.assertTrue(all(r.success for r in res))
            targets = {normalize_path_key(r.target_path) for r in res}
            self.assertEqual(len(targets), 2)
            self.assertLessEqual(
                sum("333333" in t for t in targets),
                1,
                "M2 [C5] must prevent BOTH foreign accounts from writing to 333333",
            )

            # Identical explicit target in same batch must still block second collision via used_original_targets
            coll_items = [
                {**items[0], "entry_id": "dup_1", "source_path": str(local_u / "620")},
                {**items[1], "entry_id": "dup_2", "source_path": str(local_u / "620")},
            ]
            res_coll = restore_snapshot_entries(snap, coll_items, create_safety_backup=False)
            self.assertTrue(res_coll[0].success)
            self.assertFalse(res_coll[1].success)

    def test_E2E_T2_F3_02_ini_sanitization_and_forbidden_restore_targets_blocked(self) -> None:
        lib_root = self.tmp / "Libs_T2_F3_02"
        game_dir = lib_root / "IniGame"
        game_dir.mkdir(parents=True, exist_ok=True)
        self._write_file(self.roots.documents / "shared.sav", b"x")
        self._write_file(game_dir / "steam_emu.ini", b"[Settings]\nSavePath=..\n")
        self._write_file(game_dir / "codex.ini", b"[Settings]\nSavePath=%DOCUMENTS%\n")
        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        with self._env_for_roots(self.roots):
            entries = SaveDiscovery(self.roots, resolver).discover_all(
                game_library_roots=[str(lib_root)], enable_heuristics=False
            )
        entry_paths = {normalize_path_key(e.source_path) for e in entries}
        self.assertNotIn(normalize_path_key(lib_root), entry_paths)
        self.assertNotIn(normalize_path_key(self.roots.documents), entry_paths)

        for bad_target in (
            os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "System32"),
            os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Foo"),
            str(self.roots.documents / "My Games"),
            str(self.roots.roaming_appdata / ".minecraft" / "saves"),
            str(self.roots.roaming_appdata / "Minecraft Bedrock" / "Users"),
        ):
            with self._env_for_roots(self.roots):
                ok, _ = _is_valid_original_restore_target(bad_target)
                self.assertFalse(ok, f"Target should be blocked by [C7]: {bad_target}")

        # Vault-overlapping custom_target_root blocked
        dest = self.tmp / "Vault_T2_F3_02"
        save_dir = self.tmp / "Saves_T2_F3_02"
        self._write_file(save_dir / "a.sav", b"1")
        BackupEngine(dest).run_backup([self._make_entry(save_dir, "OverlapCust")])
        snaps = list_available_snapshots(dest)
        res = restore_snapshot_entries(snaps[0], snaps[0].entries, custom_target_root=dest / "SubOut", create_safety_backup=False)
        self.assertFalse(res[0].success, "M2 [C7] custom_target_root overlapping vault must be blocked")

    def test_E2E_T2_F3_03_system_drive_c_blocked_everywhere_vs_d_drive_rules(self) -> None:
        app = self._dummy_app(self.data_dir, self.tmp / "V")
        ok_c, _, _, _ = GameSaveBackupApp._validate_custom_entry_input("C:\\", "SysRoot")
        self.assertFalse(ok_c)
        self.assertIsNone(extract_game_dir_relative_tail(r"C:\Game\Saves", ["C:\\"]))
        self.assertFalse(_is_valid_original_restore_target("C:\\")[0])
        self.assertFalse(app._validate_destination_dir("C:\\")[0])

        self.assertEqual(extract_game_dir_relative_tail(r"D:\Game\Saves", ["D:\\"]), r"Game\Saves")
        self.assertTrue(_is_valid_original_restore_target("D:\\")[0])
        self.assertFalse(app._validate_destination_dir("D:\\")[0])

    def test_E2E_T2_F3_04_distinct_local_account_conflict_and_no_ignored_leak(self) -> None:
        d_local = self.tmp / "PC1_Custom"
        d_man = self.tmp / "PC2_Custom"
        d_local.mkdir()
        d_man.mkdir()
        self.assertTrue(has_distinct_local_account_conflict(str(d_local), str(d_man)))

        dest = self.tmp / "Vault_T2_F3_04"
        self._write_file(d_man / "s.sav", b"man")
        e_man = self._make_entry(d_man, "ManGame", entry_id="man_id")
        BackupEngine(dest).run_backup([e_man])
        ok_rm, _ = remove_entry_from_current_backup(dest, "other_missing_id", source_path=str(d_local))
        self.assertTrue(ok_rm)
        man = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        assert man is not None
        self.assertEqual(len(man["entries"]), 1)

        # Steam 111 ignored does not suppress 222
        u_root = self.steam_dir / "userdata"
        self._write_file(u_root / "111" / "620" / "s.sav", b"1")
        self._write_file(u_root / "222" / "620" / "s.sav", b"2")
        e1 = self._make_entry(u_root / "111" / "620", "P2_111", SourceType.OFFICIAL, "Steam", entry_id="s111")
        e2 = self._make_entry(u_root / "222" / "620", "P2_222", SourceType.OFFICIAL, "Steam", entry_id="s222")
        cfg = BackupConfig(destination_dir=str(dest))
        d1 = e1.to_config_dict()
        d1["ignored"] = True
        cfg.entries["s111"] = d1
        merged = merge_entries([e1, e2], cfg, current_manifest=None)
        by_id = {e.entry_id: e for e in merged}
        self.assertFalse(by_id["s222"].ignored)

    def test_E2E_T2_F3_05_steam_zero_account_and_dual_documents_omits_docs_rel(self) -> None:
        u_root = self.steam_dir / "userdata"
        self._write_file(u_root / "0" / "7" / "cfg.vdf", b"0")
        self._write_file(u_root / "555" / "620" / "s.sav", b"555")
        with self._env_for_roots(self.roots), mock.patch.object(
            path_utils, "_find_local_steam_userdata_dirs", return_value=[u_root]
        ):
            _reset_path_utils_caches()
            dec = decode_portable_path(r"%STEAM_USERDATA%\999\620")
            self.assertIn("555", dec)

        od_root = self.roots.user_profile / "OneDrive"
        self._write_file(self.roots.documents / "SameGame" / "a.sav", b"std")
        self._write_file(od_root / "Documents" / "SameGame" / "b.sav", b"od")
        with self._env_for_roots(self.roots, extra={"OneDrive": str(od_root)}):
            keys = _cross_pc_match_keys(str(self.roots.documents / "SameGame"))
            self.assertNotIn("docs_rel::samegame", keys)

    def test_E2E_T2_F3_06_reparse_junction_skipped_extreme_utime_and_safe_is_dir(self) -> None:
        target = self.tmp / "RealTarget"
        self._write_file(target / "620" / "save.dat", b"1")
        junc = self._create_junction(self.roots.roaming_appdata / "Goldberg SteamEmu Saves", target)
        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        entries = SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=False)
        self.assertFalse(any(normalize_path_key(e.source_path).startswith(normalize_path_key(junc)) for e in entries))

        with mock.patch.object(Path, "is_dir", side_effect=PermissionError("denied")):
            self.assertFalse(_safe_is_dir(self.tmp / "NoAccess"))

        dest = self.tmp / "Vault_T2_F3_06"
        cur_dir = dest / CURRENT_DIR_NAME
        out = self.tmp / "Out_T2_F3_06"
        zpath = cur_dir / "Custom" / "BadTime.zip"
        zpath.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("s.sav", b"abc")
        sha = sha256_file(self._write_file(self.tmp / "abc", b"abc"))
        item = {
            "entry_id": "badtime_1",
            "name": "BadTime",
            "source_path": str(out),
            "zip_rel_path": "Custom/BadTime.zip",
            "files": [{"rel_path": "s.sav", "size": 3, "mtime_ns": 9999999999999999999999, "sha256": sha}],
        }
        snap = SnapshotInfo(CURRENT_DIR_NAME, cur_dir, "2026-01-01", "deflate_max", [item], 0, 3)
        res = restore_snapshot_entries(snap, [item], create_safety_backup=False)
        self.assertTrue(res[0].success, res[0].errors)

    # --- Area F4 Boundary & Negative ---

    def test_E2E_T2_F4_01_locked_config_sets_reason_locked_and_refuses_overwrite(self) -> None:
        cfg_path = self.data_dir / "config.json"
        orig = '{"version": 2, "destination_dir": "D:\\\\KeepMe"}'
        cfg_path.write_text(orig, encoding="utf-8")
        store = ConfigStore(cfg_path)
        with mock.patch("game_save_backup.config_store._read_text_with_retry", side_effect=PermissionError("locked")):
            store.load()
        self.assertTrue(store.load_failed)
        self.assertEqual(store.load_failed_reason, "locked")
        self.assertTrue(bool(store.last_load_error))
        store.save(BackupConfig(destination_dir=str(self.tmp / "OverwriteAttempt")), force=False)
        self.assertEqual(cfg_path.read_text(encoding="utf-8"), orig)

    def test_E2E_T2_F4_02_corrupt_config_blocks_force_false_and_allows_force_true(self) -> None:
        cfg_path = self.data_dir / "config.json"
        cfg_path.write_text("{{{not-json", encoding="utf-8")
        store = ConfigStore(cfg_path)
        store.load()
        self.assertEqual(store.load_failed_reason, "corrupt")
        store.save(BackupConfig(destination_dir=str(self.tmp / "Silent")), force=False)
        self.assertEqual(cfg_path.read_text(encoding="utf-8"), "{{{not-json")
        store.save(BackupConfig(destination_dir=str(self.tmp / "Explicit")), force=True)
        self.assertFalse(store.load_failed)
        self.assertIn("Explicit", cfg_path.read_text(encoding="utf-8"))

    def test_E2E_T2_F4_03_validate_destination_dir_rejects_all_invalid_targets(self) -> None:
        reg_file = self._write_file(self.tmp / "not_a_dir.txt", b"file")
        lib_dir = self.tmp / "MyGamesLib"
        lib_dir.mkdir()
        app = self._dummy_app(self.data_dir, self.tmp / "Vault_T2_F4_03")
        app.config.game_library_roots = [str(lib_dir)]

        with self._env_for_roots(self.roots):
            for bad in (
                "",
                "relative/path",
                str(reg_file),
                "C:\\",
                "D:\\",
                str(self.roots.user_profile),
                str(self.roots.documents),
                str(app.app_dir),
                str(app.data_dir),
                str(lib_dir),
            ):
                ok, reason = app._validate_destination_dir(bad)
                self.assertFalse(ok, f"M4 [M8] _validate_destination_dir must reject {bad!r} (got ok=True)")
                self.assertTrue(bool(reason))

    def test_E2E_T2_F4_04_import_from_rejects_invalid_structures_without_corrupting_config(self) -> None:
        cfg_path = self.data_dir / "config.json"
        store = ConfigStore(cfg_path)
        valid_dest = str(self.tmp / "SafeVault")
        store.save(BackupConfig(destination_dir=valid_dest))
        before = cfg_path.read_text(encoding="utf-8")

        for idx, payload in enumerate((
            [],
            {"foo": "bar"},
            {"version": 2, "entries": []},
            {"version": 2, "destination_dir": "C:\\", "entries": {}},
        )):
            bad_p = self.tmp / f"bad_imp_{idx}.json"
            bad_p.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(ValueError):
                store.import_from(bad_p)
        self.assertEqual(cfg_path.read_text(encoding="utf-8"), before)

    def test_E2E_T2_F4_05_add_lib_and_config_load_reject_os_profile_roots_keep_temp_and_d(self) -> None:
        dest = self.tmp / "Vault_T2_F4_05"
        temp_lib = self.tmp / "TempGameLib"
        temp_lib.mkdir()
        cfg_path = self.data_dir / "config.json"
        with self._env_for_roots(self.roots):
            cfg_path.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "destination_dir": str(dest),
                        "game_library_roots": [
                            "C:\\",
                            str(self.roots.user_profile),
                            str(self.roots.documents),
                            str(self.roots.local_appdata),
                            str(self.roots.roaming_appdata),
                            str(dest),
                            "D:\\",
                            str(temp_lib),
                        ],
                    }
                ),
                encoding="utf-8",
            )
            loaded = ConfigStore(cfg_path).load()
        norm_libs = {normalize_path_key(x) for x in loaded.game_library_roots}
        self.assertIn(normalize_path_key("D:\\"), norm_libs)
        self.assertIn(normalize_path_key(temp_lib), norm_libs)
        self.assertNotIn(normalize_path_key("C:\\"), norm_libs)
        self.assertNotIn(normalize_path_key(self.roots.user_profile), norm_libs)
        self.assertNotIn(normalize_path_key(dest), norm_libs)

        # Real app add_lib() rejects C:\ with visible feedback
        app, cleanup = self._launch_real_app(self.data_dir, self.tmp / "App_T2_F4_05", dest_dir=dest)
        try:
            self._drain_initial_scan(app)
            self.assertFalse(app._is_busy)
            app.show_page("libraries")
            app.update()
            btns = self._find_buttons_by_text(app._pages["libraries"], "Aggiungi cartella")
            if not btns:
                btns = self._find_buttons_by_text(app._pages["libraries"], "Add folder")
            self.assertTrue(btns)
            with mock.patch.object(app, "_show_result_banner", wraps=app._show_result_banner) as banner_spy:
                with mock.patch("game_save_backup.ui.filedialog.askdirectory", return_value="C:\\"):
                    btns[0].invoke()
                    app.update()
            self.assertNotIn(normalize_path_key("C:\\"), {normalize_path_key(x) for x in app.config.game_library_roots})
            self.assertTrue(banner_spy.called, "M4 [UI-A3] add_lib() must show visible error banner when rejecting C:\\")
            banner_txt = str(app.result_banner_lbl.cget("text"))
            self.assertTrue(bool(banner_txt.strip()), "M4 [UI-A3] result_banner_lbl text must be non-empty")
            self.assertTrue(
                any(
                    tok in banner_txt.lower()
                    for tok in ("non valida", "invalid", "radice", "root", "sistema", "system", "libreria", "library")
                ),
                f"M4 [UI-A3] Unexpected rejection banner text: {banner_txt!r}",
            )
        finally:
            cleanup()

    def test_E2E_T2_F4_06_on_close_with_empty_entries_preserves_saved_entries(self) -> None:
        dest = self.tmp / "Vault_T2_F4_06"
        saved_entry = self._make_entry(self.tmp / "SavedGame", "SavedGame")
        app, cleanup = self._launch_real_app(
            self.data_dir,
            self.tmp / "App_T2_F4_06",
            dest_dir=dest,
            config_overrides={"entries": {saved_entry.entry_id: saved_entry.to_config_dict()}},
        )
        try:
            app.entries = []
            app._entries_by_id = {}
            app._on_close()
            reloaded = ConfigStore(self.data_dir / "config.json").load()
            self.assertIn(saved_entry.entry_id, reloaded.entries, "M4 [UI-A4] _on_close must pass (self.entries or None)")
        finally:
            cleanup()

    # --- Area F5 Boundary & Negative ---

    def test_E2E_T2_F5_01_switch_to_empty_vault_shows_local_only_and_preserves_vault_a(self) -> None:
        va = self.tmp / "VaultA_T2_F5_01"
        vb = self.tmp / "VaultB_T2_F5_01"
        save_dir = self.tmp / "Saves_T2_F5_01"
        self._write_file(save_dir / "s.sav", b"v1")
        e = self._make_entry(save_dir, "VaultSwitchGame")
        BackupEngine(va).run_backup([e])
        man_a = load_manifest_if_exists(va / CURRENT_DIR_NAME)
        assert man_a is not None
        enc_a = encode_portable_path(str(va))
        cfg = BackupConfig(
            destination_dir=str(va),
            sync_baselines={e.entry_id: build_sync_baseline_entry(man_a["entries"][0], 1, 1, 2)},
            sync_baselines_by_dest={enc_a: {e.entry_id: build_sync_baseline_entry(man_a["entries"][0], 1, 1, 2)}},
        )
        switch_config_destination(cfg, str(vb))
        self.assertEqual(cfg.sync_baselines, {})
        analyze_entries([e], 500, current_manifest=None, sync_baselines=cfg.sync_baselines)
        self.assertEqual(e.sync_state, SyncState.LOCAL_ONLY)
        switch_config_destination(cfg, str(va))
        self.assertIn(e.entry_id, cfg.sync_baselines)

    def test_E2E_T2_F5_02_active_push_override_restores_conflict_on_all_3_failures(self) -> None:
        dest = self.tmp / "Vault_T2_F5_02"
        app = self._dummy_app(self.data_dir, dest)
        self.assertTrue(hasattr(app, "_active_push_override_ids"), "M4 [A9] _active_push_override_ids missing")

        e = self._make_entry(self.tmp / "S", "PushFailGame")
        app.entries = [e]
        app._entries_by_id = {e.entry_id: e}

        for rep_kwargs in (
            {"cancelled": True, "rotated": False},
            {"cancelled": False, "rotated": False},
        ):
            e.sync_state = SyncState.LOCAL_NEWER
            app._active_push_override_ids = {e.entry_id}
            rep = BackupRunReport(timestamp="t", destination_root=str(dest), compression_mode="deflate_max", **rep_kwargs)
            app._handle_backup_done(rep)
            self.assertEqual(e.sync_state, SyncState.CONFLICT)

        # TASK_ERROR via _poll_events
        e.sync_state = SyncState.LOCAL_NEWER
        app._active_push_override_ids = {e.entry_id}
        app._event_queue.put(("TASK_ERROR", "boom"))
        app._poll_events()
        self.assertEqual(e.sync_state, SyncState.CONFLICT)

    def test_E2E_T2_F5_03_in_place_same_size_over_96mb_mtime_change_is_conflict(self) -> None:
        save_dir = self.tmp / "Saves_T2_F5_03"
        sz = 100 * 1024 * 1024
        mt0 = 1_700_000_000_000_000_000
        mt_pc1 = mt0 + 5_000_000_000
        mt_pc2 = mt0 + 9_000_000_000
        self._write_sparse_large_file(save_dir / "big.bin", sz, mtime_ns=mt_pc1)
        e = self._make_entry(save_dir, "InPlaceBig")
        base_item = {"entry_id": e.entry_id, "latest_mtime_ns": mt0, "file_count": 1, "files": [{"rel_path": "big.bin", "size": sz, "mtime_ns": mt0, "sha256": "x"}]}
        baseline = build_sync_baseline_entry(base_item, mt0, 1, sz, local_files=[("big.bin", sz, mt0, save_dir / "big.bin")])
        rem_item = {"entry_id": e.entry_id, "name": e.name, "source_path": encode_portable_path(str(save_dir)), "latest_mtime_ns": mt_pc2, "file_count": 1, "files": [{"rel_path": "big.bin", "size": sz, "mtime_ns": mt_pc2, "sha256": "y"}]}
        analyze_entries([e], 500, current_manifest={"timestamp": "t", "machine_id": "PC2", "entries": [rem_item]}, sync_baselines={e.entry_id: baseline})
        self.assertEqual(e.sync_state, SyncState.CONFLICT)

    def test_E2E_T2_F5_04_non_list_files_never_in_sync_and_inspect_errs_forces_unknown(self) -> None:
        save_dir = self.tmp / "Saves_T2_F5_04"
        self._write_file(save_dir / "a.sav", b"1", mtime_ns=1_700_000_000_000_000_000)
        e = self._make_entry(save_dir, "NonListFiles")
        mitem = {
            "entry_id": e.entry_id,
            "name": e.name,
            "source_path": encode_portable_path(str(save_dir)),
            "file_count": 9,
            "latest_mtime_ns": 1_700_000_000_000_000_000,
            "files": "bad",
        }
        analyze_entries([e], 500, current_manifest={"timestamp": "t", "machine_id": "PC", "entries": [mitem]})
        self.assertNotEqual(e.sync_state, SyncState.IN_SYNC)

        with mock.patch("game_save_backup.backup_engine._inspect_local_dir", return_value=(1, 1, 1, [], ["Access denied"])):
            analyze_entries([e], 500, current_manifest={"timestamp": "t", "machine_id": "PC", "entries": [mitem]})
        self.assertEqual(e.sync_state, SyncState.UNKNOWN)

    def test_E2E_T2_F5_05_cancel_heavy_modal_aborts_before_mc_clone_and_busy_aborts_ignore(self) -> None:
        dest = self.tmp / "Vault_T2_F5_05"
        mc_world = self.roots.roaming_appdata / "Minecraft Bedrock" / "Users" / "12345" / "games" / "com.mojang" / "minecraftWorlds" / "w1"
        self._write_file(mc_world / "level.dat", b"1")
        mc_entry = self._make_entry(mc_world, "W1", SourceType.OFFICIAL, "Bedrock")
        mc_entry.sync_state = SyncState.CONFLICT
        mc_entry.size_bytes = 600 * 1024 * 1024
        BackupEngine(dest).run_backup([mc_entry])

        app = self._dummy_app(self.data_dir, dest)
        app.config.heavy_warning_mb = 500
        app.entries = [mc_entry]
        app._entries_by_id = {mc_entry.entry_id: mc_entry}
        app._show_in_app_modal = mock.Mock(side_effect=["resolve_conflicts", "cancel"])
        app._resolve_conflicts_modal = mock.Mock(return_value=([mc_entry], True, True))
        app._execute_multi_pc_sync = mock.Mock()

        with mock.patch.object(ui_mod, "clone_local_minecraft_world_for_conflict") as clone_spy:
            app._on_sync_pc_click()
            clone_spy.assert_not_called()
        app._execute_multi_pc_sync.assert_not_called()

        # _ignore_entry aborts if _is_busy becomes True during confirmation modal
        e_ig = self._make_entry(self.tmp / "Ig", "IgGame")
        e_ig.in_current_backup = True
        app.entries = [e_ig]
        app._entries_by_id = {e_ig.entry_id: e_ig}

        def _turn_busy(**_kw):
            app._is_busy = True
            return True

        app._ask_in_app_confirm = mock.Mock(side_effect=_turn_busy)
        app._ignore_entry(e_ig.entry_id)
        self.assertIn(e_ig.entry_id, app._entries_by_id)

        # _remove_custom_entry and _delete_archived_entry abort on post-modal _is_busy or active rotation
        with mock.patch.object(ui_mod, "remove_entry_from_current_backup") as rem_zip_spy:
            e_rem = self._make_entry(self.tmp / "RemBusy", "RemBusy")
            e_rem.in_current_backup = True

            app._is_busy = False
            app.entries = [e_rem]
            app._entries_by_id = {e_rem.entry_id: e_rem}

            def _modal_turn_busy(**_kw):
                app._is_busy = True
                return "delete_zip"

            app._show_in_app_modal = mock.Mock(side_effect=_modal_turn_busy)
            app._remove_custom_entry(e_rem.entry_id)
            self.assertEqual(rem_zip_spy.call_count, 0)
            self.assertIn(e_rem.entry_id, app._entries_by_id)

            app._is_busy = False
            rot_active = False

            def _modal_turn_rot(**_kw):
                nonlocal rot_active
                rot_active = True
                return "delete_zip"

            with mock.patch.object(ui_mod, "is_any_rotation_active", side_effect=lambda: rot_active):
                app._show_in_app_modal = mock.Mock(side_effect=_modal_turn_rot)
                app._remove_custom_entry(e_rem.entry_id)
            self.assertEqual(rem_zip_spy.call_count, 0)
            self.assertIn(e_rem.entry_id, app._entries_by_id)

            e_arch = self._make_entry(self.tmp / "ArchBusy", "ArchBusy")
            e_arch.status = EntryStatus.ARCHIVED_ONLY
            e_arch.in_current_backup = True
            app._is_busy = False
            app.entries = [e_arch]
            app._entries_by_id = {e_arch.entry_id: e_arch}
            app._ask_in_app_confirm = mock.Mock(side_effect=_turn_busy)
            app._delete_archived_entry(e_arch.entry_id)
            self.assertEqual(rem_zip_spy.call_count, 0)
            self.assertIn(e_arch.entry_id, app._entries_by_id)

            app._is_busy = False
            rot_active = False

            def _confirm_turn_rot(**_kw):
                nonlocal rot_active
                rot_active = True
                return True

            with mock.patch.object(ui_mod, "is_any_rotation_active", side_effect=lambda: rot_active):
                app._ask_in_app_confirm = mock.Mock(side_effect=_confirm_turn_rot)
                app._delete_archived_entry(e_arch.entry_id)
            self.assertEqual(rem_zip_spy.call_count, 0)
            self.assertIn(e_arch.entry_id, app._entries_by_id)

    def test_E2E_T2_F5_06_close_drain_sync_pull_done_and_declined_post_pull_backup(self) -> None:
        dest = self.tmp / "Vault_T2_F5_06"
        save_dir = self.tmp / "Saves_T2_F5_06"
        self._write_file(save_dir / "s.sav", b"pull-data")
        e = self._make_entry(save_dir, "PullDrainGame")
        BackupEngine(dest).run_backup([e])

        app, cleanup = self._launch_real_app(self.data_dir, self.tmp / "App_T2_F5_06", dest_dir=dest)
        try:
            app.entries = [e]
            app._entries_by_id = {e.entry_id: e}
            rr = RestoreItemResult(entry_id=e.entry_id, name=e.name, target_path=str(save_dir), success=True, restored_files=1, verified_files=1)
            app._event_queue.put(("SYNC_PULL_DONE", ([rr], False)))
            app._on_close()
            reloaded = ConfigStore(self.data_dir / "config.json").load()
            self.assertIn(e.entry_id, reloaded.sync_baselines)
        finally:
            cleanup()

        # Declined and deferred post-pull backup sub-flows (M4 [UI-M2])
        dest_b = self.tmp / "Vault_T2_F5_06_B"
        pull_dir = self.tmp / "Saves_T2_F5_06_Pull"
        heavy_dir = self.tmp / "Saves_T2_F5_06_Heavy"
        self._write_file(pull_dir / "p.sav", b"pull-b")
        self._write_file(heavy_dir / "h.sav", b"heavy-b")
        e_pull = self._make_entry(pull_dir, "DeclinedPullGame")
        e_heavy = self._make_entry(heavy_dir, "HeavyPushGame")
        BackupEngine(dest_b).run_backup([e_pull, e_heavy])

        dummy = self._dummy_app(self.tmp / "Data_T2_F5_06_B", dest_b)
        dummy.config.heavy_warning_mb = 500
        e_pull.exists = True
        e_pull.selected = True
        e_pull.sync_state = SyncState.BACKUP_NEWER
        e_heavy.exists = True
        e_heavy.selected = True
        e_heavy.sync_state = SyncState.LOCAL_NEWER
        e_heavy.size_bytes = 600 * 1024 * 1024
        dummy.entries = [e_pull, e_heavy]
        dummy._entries_by_id = {e_pull.entry_id: e_pull, e_heavy.entry_id: e_heavy}
        dummy._show_in_app_modal = mock.Mock(side_effect=["sync_both", "skip_heavy"])
        dummy._execute_multi_pc_sync = mock.Mock()
        dummy._on_sync_pc_click()
        self.assertEqual(dummy._execute_multi_pc_sync.call_count, 1)
        self.assertFalse(
            dummy._execute_multi_pc_sync.call_args.kwargs.get("run_backup_after", True),
            "M4 [UI-M2] skipping heavy entries in sync_both must set run_backup_after=False",
        )

        # Sub-flow B2: SYNC_PULL_DONE with declined post-pull backup (run_backup_after=False, modal-free)
        dummy._render_rows.reset_mock()
        dummy._update_summary.reset_mock()
        dummy.start_scan.reset_mock()
        e_pull.sync_state = SyncState.BACKUP_NEWER
        e_pull.status_detail = "⬇ Backup più recente • 1 file"
        dummy.entries = [e_pull]
        dummy._entries_by_id = {e_pull.entry_id: e_pull}
        rr_pull = RestoreItemResult(
            entry_id=e_pull.entry_id,
            name=e_pull.name,
            target_path=str(pull_dir),
            success=True,
            restored_files=1,
            verified_files=1,
        )
        dummy._event_queue.put(("SYNC_PULL_DONE", ([rr_pull], False)))
        dummy._poll_events()
        self.assertEqual(e_pull.sync_state, SyncState.IN_SYNC)
        self.assertNotIn("Backup più recente", e_pull.status_detail)
        self.assertGreaterEqual(dummy._render_rows.call_count, 1)
        self.assertTrue(dummy._render_rows.call_args.kwargs.get("preserve_scroll"))
        self.assertGreaterEqual(dummy._update_summary.call_count, 1)
        self.assertEqual(dummy.start_scan.call_count, 1)

        # Sub-flow B3: SYNC_PULL_DONE with run_backup_after=True deferred by active modal overlay
        dummy._render_rows.reset_mock()
        dummy._update_summary.reset_mock()
        dummy.start_scan.reset_mock()
        e_pull.sync_state = SyncState.BACKUP_NEWER
        e_pull.status_detail = "⬇ Backup più recente • 1 file"
        dummy._active_modal_overlay = object()
        dummy._start_backup_worker = mock.Mock()
        dummy._event_queue.put(("SYNC_PULL_DONE", ([rr_pull], True)))
        dummy._poll_events()
        self.assertEqual(dummy._start_backup_worker.call_count, 0)
        self.assertEqual(e_pull.sync_state, SyncState.IN_SYNC)
        self.assertNotIn("Backup più recente", e_pull.status_detail)
        self.assertGreaterEqual(dummy._render_rows.call_count, 1)
        self.assertTrue(dummy._render_rows.call_args.kwargs.get("preserve_scroll"))
        self.assertGreaterEqual(dummy._update_summary.call_count, 1)

    # --- Area F6 Boundary & Negative ---

    def test_E2E_T2_F6_01_on_backup_or_cancel_blocks_all_4_empty_guards(self) -> None:
        dest = self.tmp / "Vault_T2_F6_01"
        app = self._dummy_app(self.data_dir, dest)
        app._start_backup_worker = mock.Mock()

        # (a) 0 selected
        e0 = self._make_entry(self.tmp / "E0", "E0", selected=False)
        app.entries = [e0]
        app._on_backup_or_cancel()
        app._start_backup_worker.assert_not_called()
        self.assertEqual(app._start_backup_worker.call_count, 0)

        # (b) only ARCHIVED_ONLY selected
        ea = self._make_entry(self.tmp / "EA", "EA", selected=True)
        ea.exists = False
        ea.status = EntryStatus.ARCHIVED_ONLY
        ea.in_current_backup = True
        app.entries = [ea]
        app._on_backup_or_cancel()
        app._start_backup_worker.assert_not_called()
        self.assertEqual(app._start_backup_worker.call_count, 0)

        # (c) only MISSING selected
        em = self._make_entry(self.tmp / "EM", "EM", selected=True)
        em.exists = False
        em.status = EntryStatus.MISSING
        app.entries = [em]
        app._on_backup_or_cancel()
        app._start_backup_worker.assert_not_called()
        self.assertEqual(app._start_backup_worker.call_count, 0)

        # (d) post-heavy_selected skip leaves 0 local entries
        eh = self._make_entry(self.tmp / "EH", "EH", selected=True)
        eh.exists = True
        eh.size_bytes = 600 * 1024 * 1024
        app.config.heavy_warning_mb = 500
        app.entries = [eh]
        app._show_in_app_modal = mock.Mock(return_value="skip_heavy")
        app._on_backup_or_cancel()
        app._start_backup_worker.assert_not_called()
        app._show_result_banner.assert_called()
        self.assertEqual(app._start_backup_worker.call_count, 0)
        self.assertFalse(app._is_backup_running)
        self.assertFalse(app._is_busy)
        self.assertGreaterEqual(app._show_result_banner.call_count, 3)
        self.assertFalse(eh.selected)
        self.assertTrue(bool(app._show_result_banner.call_args.args[0]))

    def test_E2E_T2_F6_02_exact_ignored_warning_and_unignore_overlap_guard(self) -> None:
        dest = self.tmp / "Vault_T2_F6_02"
        parent = self.roots.documents / "ParentGame"
        child = parent / "Sub"
        self._write_file(child / "s.sav", b"1")

        app, cleanup = self._launch_real_app(self.data_dir, self.tmp / "App_T2_F6_02", dest_dir=dest)
        try:
            e_active = self._make_entry(child, "ActiveChild", SourceType.SYSTEM, "Docs")
            e_ign_parent = self._make_entry(parent, "IgnoredParent", SourceType.SYSTEM, "Docs", selected=False, entry_id="ign_p")
            e_ign_parent.ignored = True
            app.entries = [e_active]
            app._entries_by_id = {e_active.entry_id: e_active}
            app.config.entries[e_ign_parent.entry_id] = e_ign_parent.to_config_dict()

            # Unignore overlapping parent must be blocked
            app._unignore_single(e_ign_parent.entry_id)
            self.assertTrue(
                app.config.entries[e_ign_parent.entry_id]["ignored"],
                "M4 [UI-M5] _unignore_single must block unignoring entry overlapping active entry",
            )
        finally:
            cleanup()

    def test_E2E_T2_F6_03_cancel_modal_keep_paused_and_superseded_abort(self) -> None:
        dest = self.tmp / "Vault_T2_F6_03"
        app = self._dummy_app(self.data_dir, dest)
        app._is_busy = True
        app._is_backup_running = True
        app._is_paused = True
        app._pause_event.set()
        captured_kwargs: List[dict] = []

        def _cap(**kwargs):
            captured_kwargs.append(dict(kwargs))
            return "_superseded"

        app._show_in_app_modal = mock.Mock(side_effect=_cap)
        app._on_cancel_backup_click()
        self.assertEqual(len(captured_kwargs), 1)
        btn_keys = [b[0] for b in captured_kwargs[0].get("buttons", [])]
        self.assertIn("keep_paused", btn_keys)
        self.assertEqual(
            captured_kwargs[0].get("default_close_key"),
            "keep_paused",
            "M4 [A11] default_close_key must be 'keep_paused' when was_paused=True",
        )
        self.assertFalse(app._cancel_event.is_set())
        self.assertTrue(app._pause_event.is_set(), "M4 [A11] _superseded must preserve paused state without mutating")

    def test_E2E_T2_F6_04_is_ui_alive_on_new_dummy_and_after_close(self) -> None:
        self.assertTrue(hasattr(GameSaveBackupApp, "_is_ui_alive"), "M4 [UI-M1] _is_ui_alive missing")
        dummy = GameSaveBackupApp.__new__(GameSaveBackupApp)
        self.assertTrue(dummy._is_ui_alive())
        dummy._is_closing = True
        self.assertFalse(dummy._is_ui_alive())

        dest = self.tmp / "Vault_T2_F6_04"
        app, cleanup = self._launch_real_app(self.data_dir, self.tmp / "App_T2_F6_04", dest_dir=dest)
        try:
            self.assertTrue(app._is_ui_alive())
            app._on_close()
            self.assertFalse(app._is_ui_alive())
        finally:
            cleanup()

    def test_E2E_T2_F6_05_scan_merged_worker_mutation_isolation(self) -> None:
        dest = self.tmp / "Vault_T2_F6_05"
        save_dir = self.tmp / "Saves_T2_F6_05"
        self._write_file(save_dir / "s.sav", b"1")
        app, cleanup = self._launch_real_app(self.data_dir, self.tmp / "App_T2_F6_05", dest_dir=dest)
        try:
            self._drain_initial_scan(app)
            worker_e = self._make_entry(save_dir, "WorkerOriginal", SourceType.SYSTEM, "Docs")
            from dataclasses import replace as dc_replace

            app._event_queue.put(("SCAN_MERGED", [dc_replace(worker_e)]))
            worker_e.name = "MutatedInWorkerAfterEmit"
            app._poll_events()
            self.assertTrue(app.entries)
            self.assertEqual(app.entries[0].name, "WorkerOriginal")
        finally:
            cleanup()

    def test_E2E_T2_F6_06_dir_has_any_file_ignores_safety_temp_and_disk_junk(self) -> None:
        d = self.tmp / "JunkOnlyDir"
        self._write_file(d / ".pre_restore_123" / "a.sav", b"1")
        self._write_file(d / ".__gsv_tmp__x", b"2")
        self._write_file(d / "$Recycle.Bin" / "y", b"3")
        self._write_file(d / "pagefile.sys", b"4")
        self.assertFalse(GameSaveBackupApp._dir_has_any_file(d), "M4 [UI-B3] _dir_has_any_file must ignore system/temp junk")

    # --- Area F7 Boundary & Negative ---

    def test_E2E_T2_F7_01_cleaned_seed_log_only_dirs_produce_zero_entries(self) -> None:
        self._write_file(self.roots.documents / "Cyberpunk 2077" / "logs" / "x.log", b"log")
        self._write_file(self.roots.local_appdata / "Children of Silentown" / "Player.log", b"log")
        self._write_file(self.roots.local_appdata / "TT Isle Of Man 3" / "cache" / "c.bin", b"cache")
        self._write_file(self.roots.locallow_appdata / "TDR" / "a.log", b"log")
        self._write_file(self.roots.locallow_appdata / "Squad" / "logs" / "b.log", b"log")
        self._write_file(self.roots.locallow_appdata / "Bennett Foddy" / "Getting Over It" / "Player.log", b"log")
        self._write_file(self.roots.locallow_appdata / "The Irregular Corp" / "PC Building Simulator" / "Player.log", b"log")
        self._write_file(self.roots.locallow_appdata / "Epic Games Publishing" / "PC Building Simulator 2" / "Player.log", b"log")
        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        self.assertEqual(SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=False), [])

    def test_E2E_T2_F7_02_corrupt_and_incomplete_epic_items_skipped_cleanly(self) -> None:
        manifests_dir = (self.roots.program_data or self.tmp) / "Epic" / "EpicGamesLauncher" / "Data" / "Manifests"
        valid_dir = self.tmp / "EpicGames" / "ValidGame"
        self._write_file(valid_dir / "Saves" / "s.sav", b"ok")
        self._write_file(manifests_dir / "corrupt.item", b"{bad-json")
        self._write_file(
            manifests_dir / "incomplete.item",
            json.dumps({"DisplayName": "Inc", "InstallLocation": str(valid_dir), "bIsIncompleteInstall": True}).encode("utf-8"),
        )
        self._write_file(
            manifests_dir / "missing_dir.item",
            json.dumps({"DisplayName": "Missing", "InstallLocation": str(self.tmp / "DoesNotExist"), "bIsIncompleteInstall": False}).encode("utf-8"),
        )
        self._write_file(
            manifests_dir / "valid.item",
            json.dumps({"DisplayName": "ValidGame", "InstallLocation": str(valid_dir), "bIsIncompleteInstall": False}).encode("utf-8"),
        )
        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        entries = SaveDiscovery(self.roots, resolver).discover_all(
            game_library_roots=[str(self.tmp / "EpicGames")], enable_heuristics=False
        )
        self.assertEqual(len(entries), 1)
        self.assertIn("ValidGame", entries[0].name)

    def test_E2E_T2_F7_03_rockstar_ignores_launcher_social_club_and_empty_profiles(self) -> None:
        r_root = self.roots.documents / "Rockstar Games"
        self._write_file(r_root / "Launcher" / "log.txt", b"log")
        self._write_file(r_root / "Social Club" / "cache.bin", b"cache")
        (r_root / "GTA V" / "Profiles").mkdir(parents=True, exist_ok=True)
        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        entries = SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=False)
        self.assertEqual(entries, [])

    def test_E2E_T2_F7_04_corrupt_gog_db_and_malformed_heroic_json_do_not_crash(self) -> None:
        galaxy = (self.roots.program_data or self.tmp) / "GOG.com" / "Galaxy"
        self._write_file(galaxy / "storage" / "galaxy-2.0.db", b"")
        self._write_file(self.roots.roaming_appdata / "heroic" / "legendaryConfig" / "legendary" / "installed.json", b'"bad"')
        self._write_file(self.roots.documents / "MOD" / "s.sav", b"mod-still-found")

        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        with self._env_for_roots(self.roots):
            suggested = suggest_default_game_roots(resolver, roots=self.roots)
            entries = SaveDiscovery(self.roots, resolver).discover_all(game_library_roots=suggested, enable_heuristics=False)
        self.assertTrue(any("MOD" in e.name for e in entries))

    def test_E2E_T2_F7_05_empty_mc_alt_launcher_saves_and_pre_restore_skipped(self) -> None:
        for base in (
            self.roots.roaming_appdata / "MultiMC" / "instances" / "I1" / ".minecraft" / "saves",
            self.roots.roaming_appdata / "ATLauncher" / "instances" / "I2" / "saves",
            self.roots.roaming_appdata / "gdlauncher_carbon" / "instances" / "I3" / "saves",
            self.roots.user_profile / ".lunarclient" / "offline" / "multiver" / "saves",
        ):
            (base / ".pre_restore_old").mkdir(parents=True, exist_ok=True)
            self._write_file(base / ".pre_restore_old" / "level.dat", b"skip")
        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        self.assertEqual(SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=False), [])

    def test_E2E_T2_F7_06_2minecraft_bedrock_ignored_on_disk_but_legacy_manifest_expands(self) -> None:
        self._write_file(
            self.roots.roaming_appdata / "2Minecraft Bedrock" / "Users" / "111" / "games" / "com.mojang" / "minecraftWorlds" / "w1" / "level.dat",
            b"disk",
        )
        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        self.assertEqual(SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=False), [])

        cur_dir = self.tmp / "Vault_T2_F7_06" / CURRENT_DIR_NAME
        zpath = cur_dir / "Ufficiale" / "2MC.zip"
        zpath.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("111/games/com.mojang/minecraftWorlds/w1/level.dat", b"1")
            zf.writestr("111/games/com.mojang/minecraftWorlds/w1/levelname.txt", b"Legacy2MC")
        man = {
            "entries": [
                {
                    "entry_id": "leg_2mc",
                    "name": "2Minecraft Bedrock",
                    "source_path": str(self.roots.roaming_appdata / "2Minecraft Bedrock" / "Users"),
                    "zip_rel_path": "Ufficiale/2MC.zip",
                    "files": [
                        {"rel_path": "111/games/com.mojang/minecraftWorlds/w1/level.dat", "size": 1, "mtime_ns": 1, "sha256": "a"},
                        {"rel_path": "111/games/com.mojang/minecraftWorlds/w1/levelname.txt", "size": 9, "mtime_ns": 1, "sha256": "b"},
                    ],
                }
            ]
        }
        expanded, _ = expand_legacy_minecraft_manifest(man, snapshot_dir=cur_dir)
        assert expanded is not None
        self.assertTrue(any("Legacy2MC" in e.get("name", "") for e in expanded["entries"]))
        self._write_file(
            self.roots.roaming_appdata / "Minecraft Bedrock" / "Users" / "999" / "games" / "com.mojang" / "minecraftWorlds" / "w1" / "level.dat",
            b"new-br",
        )
        with self._env_for_roots(self.roots):
            remapped_2mc = decode_portable_path(r"%APPDATA%\2Minecraft Bedrock\Users\888\games\com.mojang\minecraftWorlds\w1")
            remapped_mc = decode_portable_path(r"%APPDATA%\Minecraft Bedrock\Users\111\games\com.mojang\minecraftWorlds\w1")
        self.assertTrue(bool(remapped_2mc) and "111" in remapped_2mc, f"Expected 2MC XUID remap, got {remapped_2mc!r}")
        self.assertTrue(bool(remapped_mc) and "999" in remapped_mc, f"Expected Bedrock XUID remap, got {remapped_mc!r}")

    # --- Area F8 Boundary & Negative ---

    def test_E2E_T2_F8_01_empty_emulator_dirs_produce_zero_entries(self) -> None:
        for d in (
            self.roots.roaming_appdata / "Azahar" / "sdmc" / "Nintendo 3DS",
            self.roots.roaming_appdata / "sudachi" / "nand" / "user" / "save",
            self.roots.documents / "Dolphin Emulator" / "GC",
            self.roots.documents / "PCSX2" / "memcards",
            self.roots.roaming_appdata / "rpcs3" / "dev_hdd0" / "home" / "00000001" / "savedata",
            self.roots.documents / "PPSSPP" / "PSP" / "SAVEDATA",
            self.roots.roaming_appdata / "Cemu" / "mlc01" / "usr" / "save",
            self.roots.roaming_appdata / "RetroArch" / "saves",
        ):
            d.mkdir(parents=True, exist_ok=True)
        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        self.assertEqual(SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=False), [])

    def test_E2E_T2_F8_02_ntfs_junction_emulators_skipped_cleanly(self) -> None:
        target_ra = self.tmp / "TargetRA"
        target_su = self.tmp / "TargetSu"
        self._write_file(target_ra / "z.srm", b"1")
        self._write_file(target_su / "0000000000000000" / "p1" / "0100000000000001" / "s.dat", b"1")
        self._create_junction(self.roots.roaming_appdata / "RetroArch" / "saves", target_ra)
        self._create_junction(self.roots.roaming_appdata / "sudachi" / "nand" / "user" / "save", target_su)
        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        entries = SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=False)
        self.assertEqual(entries, [])

    def test_E2E_T2_F8_03_heuristics_enabled_no_duplicate_candidate_for_8_emulators(self) -> None:
        self._write_file(self.roots.roaming_appdata / "Azahar" / "sdmc" / "Nintendo 3DS" / "id0" / "id1" / "title" / "00040000" / "00031600" / "data" / "00000001" / "save.bin", b"1")
        self._write_file(self.roots.roaming_appdata / "sudachi" / "nand" / "user" / "save" / "0000000000000000" / "p1" / "0100152000022000" / "save.dat", b"1")
        self._write_file(self.roots.documents / "Dolphin Emulator" / "GC" / "USA" / "mc.raw", b"1")
        self._write_file(self.roots.documents / "PCSX2" / "memcards" / "mc.ps2", b"1")
        self._write_file(self.roots.roaming_appdata / "rpcs3" / "dev_hdd0" / "home" / "00000001" / "savedata" / "BLUS30443" / "PARAM.SFO", b"1")
        self._write_file(self.roots.documents / "PPSSPP" / "PSP" / "SAVEDATA" / "ULUS10565" / "DATA.BIN", b"1")
        self._write_file(self.roots.roaming_appdata / "Cemu" / "mlc01" / "usr" / "save" / "00050000" / "101c9400" / "user" / "80000001" / "gd.sav", b"1")
        self._write_file(self.roots.roaming_appdata / "RetroArch" / "saves" / "z.srm", b"1")

        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        with self._env_for_roots(self.roots):
            entries = SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=True)
        cands = [e for e in entries if e.source_type == SourceType.CANDIDATE]
        self.assertEqual(cands, [], f"Unexpected CANDIDATE duplicates: {[c.source_path for c in cands]}")

    def test_E2E_T2_F8_04_portable_emulators_in_library_skip_shader_caches(self) -> None:
        lib_dir = self.tmp / "PortableEmus"
        rp = lib_dir / "RPCS3_Portable" / "dev_hdd0" / "home" / "00000001" / "savedata" / "BLUS12345"
        self._write_file(rp / "PARAM.SFO", b"ps3")
        self._write_file(lib_dir / "RPCS3_Portable" / "shaders" / "cache.bin", b"shader-junk")
        ra = lib_dir / "RetroArch_Portable"
        self._write_file(ra / "retroarch.cfg", b"cfg")
        self._write_file(ra / "saves" / "m.srm", b"srm")

        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        with self._env_for_roots(self.roots):
            entries = SaveDiscovery(self.roots, resolver).discover_all(
                game_library_roots=[str(lib_dir)], enable_heuristics=True
            )
        paths = {normalize_path_key(e.source_path) for e in entries}
        self.assertIn(normalize_path_key(rp), paths)
        self.assertIn(normalize_path_key(ra / "saves"), paths)
        self.assertFalse(any("shaders" in p for p in paths))

    def test_E2E_T2_F8_05_multi_profile_emulator_isolation_on_same_title(self) -> None:
        s1 = self.roots.roaming_appdata / "sudachi" / "nand" / "user" / "save" / "0000000000000000" / "profA" / "0100152000022000"
        s2 = self.roots.roaming_appdata / "sudachi" / "nand" / "user" / "save" / "0000000000000000" / "profB" / "0100152000022000"
        self._write_file(s1 / "save.dat", b"profA-data")
        self._write_file(s2 / "save.dat", b"profB-data")

        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        entries = SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=False)
        self.assertEqual(len({e.entry_id for e in entries}), 2)
        dest = self.tmp / "Vault_T2_F8_05"
        BackupEngine(dest).run_backup(entries)
        self._write_file(s1 / "save.dat", b"x")
        self._write_file(s2 / "save.dat", b"y")
        snaps = list_available_snapshots(dest)
        restore_snapshot_entries(snaps[0], snaps[0].entries, create_safety_backup=False)
        self.assertEqual((s1 / "save.dat").read_bytes(), b"profA-data")
        self.assertEqual((s2 / "save.dat").read_bytes(), b"profB-data")

    def test_E2E_T2_F8_06_dolphin_kfm_cross_pc_decode_resolution(self) -> None:
        roots_a, _, _ = self._create_sandbox_roots(self.tmp / "dol_pc_a")
        roots_b, _, _ = self._create_sandbox_roots(self.tmp / "dol_pc_b")
        od_b = roots_b.user_profile / "OneDrive"
        shutil.rmtree(roots_b.documents, ignore_errors=True)
        dol_b = od_b / "Documents" / "Dolphin Emulator" / "GC"
        self._write_file(dol_b / "MemoryCardA.USA.raw", b"gc")

        with self._env_for_roots(roots_a):
            encoded = encode_portable_path(str(roots_a.documents / "Dolphin Emulator" / "GC"))
        with self._env_for_roots(roots_b, extra={"OneDrive": str(od_b)}):
            decoded = decode_portable_path(encoded)
            self.assertEqual(normalize_path_key(decoded), normalize_path_key(dol_b))

    # --- Area F9 Boundary & Negative ---

    def test_E2E_T2_F9_01_invalid_language_codes_fallback_safely(self) -> None:
        for bad in ("xx_ZZ", "", None):
            res = set_language(bad)  # type: ignore[arg-type]
            self.assertIn(res, ("en", "it"))
            self.assertEqual(get_language(), res)
        cfg_path = self.data_dir / "config.json"
        cfg_path.write_text(
            json.dumps({"version": 2, "destination_dir": str(self.tmp / "V"), "language": "klingon"}),
            encoding="utf-8",
        )
        cfg = ConfigStore(cfg_path).load()
        self.assertIn(cfg.language, ("auto", "en", "it", "klingon"))

    def test_E2E_T2_F9_02_broken_list_and_auto_external_locale_files_ignored(self) -> None:
        loc = self.data_dir / "locales"
        self._write_file(loc / "broken.json", b"{not-json")
        self._write_file(loc / "list.json", b"[]")
        self._write_file(loc / "auto.json", json.dumps({"_lang_name": "FakeAuto"}).encode("utf-8"))
        langs = dict(list_available_languages(self.data_dir))
        self.assertNotIn("broken", langs)
        self.assertNotIn("list", langs)
        self.assertNotIn("auto", langs)

    def test_E2E_T2_F9_03_missing_key_and_mismatched_format_kwargs_never_raise(self) -> None:
        self._write_file(
            self.data_dir / "locales" / "de.json",
            json.dumps({"_lang_name": "Deutsch", "nav.backup": "Speicher"}).encode("utf-8"),
        )
        set_language("de", self.data_dir)
        self.assertEqual(tr("totally.missing.key"), "totally.missing.key")
        out = tr("backup.summary_line", wrong_arg=1)
        self.assertIsInstance(out, str)
        self.assertTrue(len(out) > 0)

    def test_E2E_T2_F9_04_lang_name_key_protected_and_source_type_from_any_aliases(self) -> None:
        self.assertEqual(tr("_lang_name"), "_lang_name")
        self.assertEqual(tr(""), "")
        self.assertEqual(SourceType.from_any("Official"), SourceType.OFFICIAL)
        self.assertEqual(SourceType.from_any("Ufficiale"), SourceType.OFFICIAL)
        self.assertEqual(SourceType.from_any("Standalone / SteamEmu"), SourceType.EMULATOR)

    def test_E2E_T2_F9_05_active_filter_set_invariant_across_language_switches(self) -> None:
        self.assertIn("official", ALL_FILTER_TAGS, "M4 RM-Sec5 internal filter IDs missing in ALL_FILTER_TAGS")
        entries = [
            self._make_entry(self.tmp / "A", "A", SourceType.OFFICIAL, "Steam", entry_id="a"),
            self._make_entry(self.tmp / "B", "B", SourceType.EMULATOR, "RetroArch", entry_id="b"),
        ]
        set_language("it")
        it_ids = [e.entry_id for e in entries if GameSaveBackupApp._entry_matches_single_filter_tag(e, "official")]
        set_language("en")
        en_ids = [e.entry_id for e in entries if GameSaveBackupApp._entry_matches_single_filter_tag(e, "official")]
        self.assertEqual(it_ids, ["a"])
        self.assertEqual(en_ids, ["a"])

    def test_E2E_T2_F9_06_long_external_translation_no_tcl_error_on_real_app(self) -> None:
        long_lbl = "Save Backup And Verification Extremely Long Label For Adaptive Button Width"
        self._write_file(
            self.data_dir / "locales" / "xx.json",
            json.dumps(
                {
                    "_lang_name": "LongTest",
                    "backup.start_btn": long_lbl,
                    "nav.backup": "Long Navigation Backup Label",
                }
            ).encode("utf-8"),
        )
        dest = self.tmp / "Vault_T2_F9_06"
        app, cleanup = self._launch_real_app(
            self.data_dir,
            self.tmp / "App_T2_F9_06",
            dest_dir=dest,
            config_overrides={"language": "xx"},
        )
        try:
            self.assertEqual(get_language(), "xx", "M4 RM-Sec5 external locale 'xx' not activated on real app")
            app.update()
            self.assertGreater(app.winfo_reqwidth(), 0)
        finally:
            cleanup()


# ==============================================================================
# TIER 3 — CROSS-FEATURE PAIRWISE COMBINATIONS (12 TESTS)
# ==============================================================================


class TestE2ETier3Pairwise(_E2EBaseTestCase):
    def test_E2E_T3_01_epic_gog_kfm_backup_restore_en_disk_invariance(self) -> None:
        roots_a, s_a, d_a = self._create_sandbox_roots(self.tmp / "t3_01_a")
        roots_b, s_b, _ = self._create_sandbox_roots(self.tmp / "t3_01_b")
        od_b = roots_b.user_profile / "OneDrive"
        shutil.rmtree(roots_b.documents, ignore_errors=True)

        epic_lib_a = self.tmp / "t3_01_a" / "Program Files" / "Games"
        roots_a.program_files = epic_lib_a.parent
        g_a = epic_lib_a / "Hades"
        self._write_file(g_a / "Saves" / "Profile1.sav", b"epic-hades")
        self._write_file(
            (roots_a.program_data or self.tmp) / "Epic" / "EpicGamesLauncher" / "Data" / "Manifests" / "hades.item",
            json.dumps({"DisplayName": "Hades", "InstallLocation": str(g_a), "bIsIncompleteInstall": False}).encode("utf-8"),
        )
        self._write_file(roots_a.documents / "Dolphin Emulator" / "GC" / "USA" / "mc.raw", b"doc-gc")

        set_language("en")
        res_a = SteamResolver(d_a / "steam.json", steam_roots_override=[s_a])
        with self._env_for_roots(roots_a):
            libs_a = suggest_default_game_roots(res_a, roots=roots_a)
            entries_a = SaveDiscovery(roots_a, res_a).discover_all(game_library_roots=libs_a, enable_heuristics=False)
            dest = self.tmp / "Vault_T3_01"
            BackupEngine(dest).run_backup(entries_a, game_library_roots=libs_a)

        man = json.loads((dest / CURRENT_DIR_NAME / "manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(any(it["source_type"] == "Cartella Gioco" for it in man["entries"]))
        self.assertTrue(any(it["source_type"] == "Emulatore" for it in man["entries"]))
        self.assertEqual(SourceType.GAME_DIR.display_label(), "Game Folder")
        self.assertEqual(SourceType.OFFICIAL.display_label(), "Official")

        # Remove PC-A local path so PC-B sandbox genuinely tests cross-PC game-library remapping
        shutil.rmtree(epic_lib_a, ignore_errors=True)
        roots_b.program_files = self.tmp / "t3_01_b" / "Program Files"
        roots_b.program_files.mkdir(parents=True, exist_ok=True)
        (od_b / "Documents" / "Dolphin Emulator" / "GC" / "USA").mkdir(parents=True, exist_ok=True)
        epic_lib_b = self.tmp / "t3_01_b" / "Games"
        (epic_lib_b / "Hades" / "Saves").mkdir(parents=True, exist_ok=True)
        with self._env_for_roots(roots_b, extra={"OneDrive": str(od_b)}):
            snaps = list_available_snapshots(dest)
            res = restore_snapshot_entries(snaps[0], snaps[0].entries, game_library_roots=[str(epic_lib_b)], create_safety_backup=False)
        self.assertTrue(all(r.success for r in res), [r.errors for r in res])
        self.assertEqual((epic_lib_b / "Hades" / "Saves" / "Profile1.sav").read_bytes(), b"epic-hades")
        self.assertEqual((od_b / "Documents" / "Dolphin Emulator" / "GC" / "USA" / "mc.raw").read_bytes(), b"doc-gc")

    def test_E2E_T3_02_emulators_kfm_junction_skip_3_rotations_and_pruning(self) -> None:
        od = self.roots.user_profile / "OneDrive"
        shutil.rmtree(self.roots.documents, ignore_errors=True)
        roots_kfm = SystemRoots(
            user_profile=self.roots.user_profile,
            documents=od / "Documents",
            local_appdata=self.roots.local_appdata,
            locallow_appdata=self.roots.locallow_appdata,
            roaming_appdata=self.roots.roaming_appdata,
            saved_games=self.roots.saved_games,
            public_documents=self.roots.public_documents,
            program_files_x86=self.roots.program_files_x86,
            program_files=self.roots.program_files,
            program_data=self.roots.program_data,
            use_system_registry=False,
        )
        su = roots_kfm.roaming_appdata / "sudachi" / "nand" / "user" / "save" / "0000000000000000" / "p1" / "0100152000022000"
        dol = od / "Documents" / "Dolphin Emulator" / "GC" / "USA"
        rp = roots_kfm.roaming_appdata / "rpcs3" / "dev_hdd0" / "home" / "00000001" / "savedata" / "BLUS30443"
        ra_s = roots_kfm.roaming_appdata / "RetroArch" / "saves"
        self._write_file(su / "save.dat", b"su-1")
        self._write_file(dol / "mc.raw", b"dol-1")
        self._write_file(rp / "PARAM.SFO", b"rp-1")
        self._write_file(ra_s / "z.srm", b"ra-1")
        j_target = self.tmp / "JTarget"
        self._write_file(j_target / "bad.state", b"skip")
        self._create_junction(roots_kfm.roaming_appdata / "RetroArch" / "states", j_target)

        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        dest = self.tmp / "Vault_T3_02"
        with self._env_for_roots(roots_kfm, extra={"OneDrive": str(od)}):
            entries = SaveDiscovery(roots_kfm, resolver).discover_all(enable_heuristics=False)
            found_p = {normalize_path_key(e.source_path) for e in entries}
            self.assertIn(normalize_path_key(dol), found_p)
            self.assertFalse(any(p.endswith("states") for p in found_p))
            for rev in (b"1", b"2", b"3"):
                (su / "save.dat").write_bytes(b"su-" + rev)
                BackupEngine(dest, keep_previous_count=2).run_backup(entries)

            orphan = self._write_file(su / "stale.sav", b"prune-me")
            (su / "save.dat").write_bytes(b"corrupted")
            snaps = list_available_snapshots(dest)
            self.assertGreaterEqual(len(snaps), 3)
            res = restore_snapshot_entries(snaps[0], snaps[0].entries, create_safety_backup=True)
            self.assertTrue(all(r.success for r in res))
            self.assertEqual((su / "save.dat").read_bytes(), b"su-3")
            self.assertFalse(orphan.exists())

    def test_E2E_T3_03_vault_switch_over_96mb_conflict_and_push_cancel_restores_conflict(self) -> None:
        va = self.tmp / "VaultA_T3_03"
        vb = self.tmp / "VaultB_T3_03"
        va.mkdir()
        vb.mkdir()
        save_dir = self.tmp / "Saves_T3_03"
        sz = 100 * 1024 * 1024
        mt0 = 1_700_000_000_000_000_000
        self._write_sparse_large_file(save_dir / "big.bin", sz, mtime_ns=mt0 + 5_000_000_000)
        e = self._make_entry(save_dir, "BigVaultSwitch")

        enc_a = encode_portable_path(str(va))
        enc_b = encode_portable_path(str(vb))
        base_item = {"entry_id": e.entry_id, "latest_mtime_ns": mt0, "file_count": 1, "files": [{"rel_path": "big.bin", "size": sz, "mtime_ns": mt0, "sha256": "a"}]}
        b_entry = build_sync_baseline_entry(base_item, mt0, 1, sz, local_files=[("big.bin", sz, mt0, save_dir / "big.bin")])

        app = self._dummy_app(self.data_dir, va)
        self.assertTrue(hasattr(app, "_active_push_override_ids"), "M4 [A9] _active_push_override_ids missing")
        app.config.sync_baselines = {e.entry_id: b_entry}
        app.config.sync_baselines_by_dest = {enc_a: {e.entry_id: b_entry}, enc_b: {"other": {"sig": "B"}}}
        app.entries = [e]
        app._entries_by_id = {e.entry_id: e}

        e.sync_state = SyncState.LOCAL_NEWER
        app._active_push_override_ids = {e.entry_id}
        app._handle_backup_done(BackupRunReport(timestamp="t", destination_root=str(va), compression_mode="deflate_max", cancelled=True, rotated=False))
        self.assertEqual(e.sync_state, SyncState.CONFLICT)

        switch_config_destination(app.config, str(vb))
        self.assertEqual(app.config.sync_baselines, {"other": {"sig": "B"}})
        self.assertIn(e.entry_id, app.config.sync_baselines_by_dest[enc_a])

    def test_E2E_T3_04_sync_pc_deferred_mc_clone_heavy_push_and_leveldb_prune(self) -> None:
        dest = self.tmp / "Vault_T3_04"
        mc_world = self.roots.roaming_appdata / "Minecraft Bedrock" / "Users" / "12345" / "games" / "com.mojang" / "minecraftWorlds" / "w1"
        self._write_file(mc_world / "level.dat", b"mc-v1")
        self._write_file(mc_world / "levelname.txt", b"BedrockWorld")
        self._write_file(mc_world / "db" / "000005.ldb", b"ldb-1")
        e = self._make_entry(mc_world, "BedrockWorld", SourceType.OFFICIAL, "Bedrock")
        BackupEngine(dest).run_backup([e])

        orphan_vol = self._write_file(mc_world / "db" / "MANIFEST-0001", b"old-manifest")
        e.sync_state = SyncState.CONFLICT
        e.size_bytes = 600 * 1024 * 1024

        app = self._dummy_app(self.data_dir, dest)
        app.config.heavy_warning_mb = 500
        app.entries = [e]
        app._entries_by_id = {e.entry_id: e}
        app._show_in_app_modal = mock.Mock(side_effect=["resolve_conflicts", "confirm"])
        app._resolve_conflicts_modal = mock.Mock(return_value=([e], True, True))
        app._execute_multi_pc_sync = mock.Mock()
        app._on_sync_pc_click()
        app._execute_multi_pc_sync.assert_called_once()

        res = sync_pull_entries_from_current(dest, [e], create_safety_backup=False)
        self.assertTrue(res[0].success, res[0].errors)
        self.assertFalse(orphan_vol.exists())

    def test_E2E_T3_05_custom_adopt_archived_ignored_subfolder_and_validated_restore(self) -> None:
        dest = self.tmp / "Vault_T3_05"
        custom_dir = self.tmp / "CustomGame"
        self._write_file(custom_dir / "slot.sav", b"custom-data")
        e_orig = self._make_entry(custom_dir, "CustomGame")
        BackupEngine(dest).run_backup([e_orig])

        ign_parent = self.roots.documents / "BigIgnored"
        sub_dir = ign_parent / "SubSaves"
        self._write_file(sub_dir / "s.sav", b"sub")
        ok_sub, _, _, err_sub = GameSaveBackupApp._validate_custom_entry_input(str(sub_dir), "Sub", existing_entries=[])
        self.assertTrue(ok_sub, err_sub)

        clean_ign = self._make_entry(self.roots.documents / "CleanIgnored", "CleanIgnored", SourceType.SYSTEM, "Docs", selected=False)
        clean_ign.ignored = True
        app = self._dummy_app(self.data_dir, dest)
        app.config.entries[clean_ign.entry_id] = clean_ign.to_config_dict()
        app.entries = [clean_ign]
        app._entries_by_id = {clean_ign.entry_id: clean_ign}
        app._unignore_single(clean_ign.entry_id)
        self.assertTrue(clean_ign.selected)
        self.assertFalse(clean_ign.ignored)

        out = self.tmp / "CustomOut_T3_05"
        snaps = list_available_snapshots(dest)
        res = restore_snapshot_entries(snaps[0], snaps[0].entries, custom_target_root=out, create_safety_backup=False)
        self.assertTrue(res[0].success)

    def test_E2E_T3_06_corrupt_config_import_theme_legacy_zip_import_and_close(self) -> None:
        dest = self.tmp / "Vault_T3_06"
        save_dir = self.tmp / "Saves_T3_06"
        self._write_file(save_dir / "a.sav", b"v1")
        e = self._make_entry(save_dir, "LegacyCombo")
        BackupEngine(dest).run_backup([e])

        leg_zip = self.tmp / "leg_t3_06.zip"
        with zipfile.ZipFile(leg_zip, "w") as zf:
            zf.writestr("LegacyCombo/b.sav", b"v2-leg")
        imp_res = import_legacy_zip_subfolder_to_current(dest, leg_zip, "LegacyCombo", e)
        self.assertIsNotNone(imp_res)

        app, cleanup = self._launch_real_app(
            self.data_dir,
            self.tmp / "App_T3_06",
            dest_dir=dest,
            raw_config_text="{corrupt-on-boot",
        )
        try:
            self._drain_initial_scan(app)
            self.assertTrue(app.config_store.load_failed)
            self.assertEqual(app.config_store.load_failed_reason, "corrupt")
            imp_cfg = self.tmp / "valid_t3_06.json"
            imp_cfg.write_text(
                json.dumps({"version": 2, "destination_dir": str(dest), "theme_mode": "light", "language": "en", "entries": {}}),
                encoding="utf-8",
            )
            with mock.patch("game_save_backup.ui.filedialog.askopenfilename", return_value=str(imp_cfg)):
                app._import_config()
            self.assertEqual(app.config.theme_mode, "Light")
            app._on_close()
        finally:
            cleanup()

    def test_E2E_T3_07_multi_account_steam_and_bedrock_merge_lock_preserve_and_restore(self) -> None:
        u_root = self.steam_dir / "userdata"
        a1 = u_root / "111111" / "620"
        a2 = u_root / "222222" / "620"
        self._write_file(u_root / "0" / "7" / "c.vdf", b"0")
        f1 = self._write_file(a1 / "remote" / "s.sav", b"a1")
        self._write_file(a2 / "remote" / "s.sav", b"a2")
        b1 = self.roots.roaming_appdata / "Minecraft Bedrock" / "Users" / "1001" / "games" / "com.mojang" / "minecraftWorlds" / "w1"
        b2 = self.roots.roaming_appdata / "Minecraft Bedrock" / "Users" / "1002" / "games" / "com.mojang" / "minecraftWorlds" / "w1"
        self._write_file(b1 / "level.dat", b"b1")
        self._write_file(b2 / "level.dat", b"b2")

        entries = [
            self._make_entry(a1, "P2 111", SourceType.OFFICIAL, "Steam", entry_id="st_1"),
            self._make_entry(a2, "P2 222", SourceType.OFFICIAL, "Steam", entry_id="st_2"),
            self._make_entry(b1, "BR 1001", SourceType.OFFICIAL, "Bedrock", entry_id="br_1"),
            self._make_entry(b2, "BR 1002", SourceType.OFFICIAL, "Bedrock", entry_id="br_2"),
        ]
        dest = self.tmp / "Vault_T3_07"
        with self._env_for_roots(self.roots), mock.patch.object(
            path_utils, "_find_local_steam_userdata_dirs", return_value=[u_root]
        ):
            _reset_path_utils_caches()
            BackupEngine(dest).run_backup(entries)
            with self._exclusive_win_lock(f1):
                rep2 = BackupEngine(dest).run_backup(entries)
            self.assertTrue(rep2.rotated)
            man = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
            assert man is not None
            m_st1 = next(m for m in man["entries"] if m["entry_id"] == "st_1")
            self.assertEqual(m_st1.get("warnings", []), [])

            snaps = list_available_snapshots(dest)
            res = restore_snapshot_entries(snaps[0], snaps[0].entries, create_safety_backup=False)
            self.assertEqual(len(res), 4)
            self.assertTrue(all(r.success for r in res))

    def test_E2E_T3_08_rockstar_kfm_mc_launchers_and_legacy_bedrock_restore(self) -> None:
        od = self.roots.user_profile / "OneDrive"
        shutil.rmtree(self.roots.documents, ignore_errors=True)
        roots_kfm = SystemRoots(
            user_profile=self.roots.user_profile,
            documents=od / "Documents",
            local_appdata=self.roots.local_appdata,
            locallow_appdata=self.roots.locallow_appdata,
            roaming_appdata=self.roots.roaming_appdata,
            saved_games=self.roots.saved_games,
            public_documents=self.roots.public_documents,
            program_files_x86=self.roots.program_files_x86,
            program_files=self.roots.program_files,
            program_data=self.roots.program_data,
            use_system_registry=False,
        )
        gta_p = od / "Documents" / "Rockstar Games" / "GTA V" / "Profiles" / "ABC12345"
        mmc_w = roots_kfm.roaming_appdata / "MultiMC" / "instances" / "I1" / ".minecraft" / "saves" / "W1"
        atl_w = roots_kfm.roaming_appdata / "ATLauncher" / "instances" / "I2" / "saves" / "W2"
        gdl_w = roots_kfm.roaming_appdata / "gdlauncher_carbon" / "instances" / "I3" / "saves" / "W3"
        for p in (gta_p, mmc_w, atl_w, gdl_w):
            self._write_file(p / "data.sav", f"d-{p.name}".encode("utf-8"))

        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        dest = self.tmp / "Vault_T3_08"
        with self._env_for_roots(roots_kfm, extra={"OneDrive": str(od)}):
            entries = SaveDiscovery(roots_kfm, resolver).discover_all(enable_heuristics=False)
            paths = {normalize_path_key(e.source_path) for e in entries}
            for p in (gta_p, mmc_w, atl_w, gdl_w):
                self.assertIn(normalize_path_key(p), paths)
            BackupEngine(dest).run_backup(entries)
            snaps = list_available_snapshots(dest)
            res = restore_snapshot_entries(snaps[0], snaps[0].entries, create_safety_backup=False)
            self.assertTrue(all(r.success for r in res))

    def test_E2E_T3_09_old_current_tmp_trailing_oserror_close_drain_and_snapshots(self) -> None:
        dest = self.tmp / "Vault_T3_09"
        save_dir = self.tmp / "Saves_T3_09"
        self._write_file(save_dir / "s.sav", b"v1")
        e = self._make_entry(save_dir, "RecoveryDrain")
        eng = BackupEngine(dest)
        eng.run_backup([e])

        # Create orphaned _OldCurrent_Tmp alongside Corrente
        (dest / "_OldCurrent_Tmp").mkdir(exist_ok=True)
        self._write_file(dest / "_OldCurrent_Tmp" / "manifest.json", json.dumps({"version": 2, "entries": [{"entry_id": "rec_e"}]}).encode("utf-8"))
        self.assertTrue(recover_interrupted_rotation_if_needed(dest))
        snaps = list_available_snapshots(dest)
        self.assertTrue(any(s.slot_name.startswith("Precedente_") for s in snaps))

        self._write_file(save_dir / "s.sav", b"v2")
        orig_ren = eng._rename_resilient

        def _fail_trail(src: Path, dst: Path, *args, **kwargs) -> None:
            if src.name == "_OldCurrent_Tmp" and dst.name == PREV_1_DIR_NAME:
                raise OSError("trailing")
            return orig_ren(src, dst, *args, **kwargs)

        with mock.patch.object(eng, "_rename_resilient", side_effect=_fail_trail):
            rep = eng.run_backup([e])
        self.assertTrue(rep.rotated)
        self.assertIsNotNone(rep.committed_manifest)

        app, cleanup = self._launch_real_app(self.data_dir, self.tmp / "App_T3_09", dest_dir=dest)
        try:
            app.entries = [e]
            app._entries_by_id = {e.entry_id: e}
            app._event_queue.put(("BACKUP_DONE", rep))
            app._on_close()
            reloaded = ConfigStore(self.data_dir / "config.json").load()
            self.assertIn(e.entry_id, reloaded.sync_baselines)
        finally:
            cleanup()

    def test_E2E_T3_10_d_lib_c_blocked_junk_skip_en_theme_revert_and_table_width(self) -> None:
        fake_d = self.tmp / "FakeD_T3_10"
        self._write_file(fake_d / "save.dat", b"ok")
        self._write_file(fake_d / "$Recycle.Bin" / "junk.dat", b"no")
        dest = self.tmp / "Vault_T3_10"
        app, cleanup = self._launch_real_app(
            self.data_dir,
            self.tmp / "App_T3_10",
            dest_dir=dest,
            config_overrides={"language": "en", "theme_mode": "Dark"},
        )
        try:
            self._drain_initial_scan(app)
            self.assertFalse(app._is_busy)
            app.show_page("libraries")
            app.update()
            btns = self._find_buttons_by_text(app._pages["libraries"], "Add") or self._find_buttons_by_text(app._pages["libraries"], "Aggiungi")
            self.assertTrue(btns)
            with mock.patch("game_save_backup.ui.filedialog.askdirectory", return_value="C:\\"):
                btns[0].invoke()
                app.update()
            with mock.patch("game_save_backup.ui.filedialog.askdirectory", return_value="D:\\"):
                btns[0].invoke()
                app.update()
            norm_libs = {normalize_path_key(x) for x in app.config.game_library_roots}
            self.assertNotIn(normalize_path_key("C:\\"), norm_libs)
            self.assertIn(normalize_path_key("D:\\"), norm_libs)

            app.show_page("settings")
            app._preview_theme("Light")
            app._set_theme_var.set("Light")
            app.show_page("backup")
            self.assertEqual(app.config.theme_mode, "Dark")
            self.assertEqual(app._set_theme_var.get(), "Dark")
        finally:
            cleanup()

        rep = BackupEngine(dest).run_backup([self._make_entry(fake_d, "RootD")])
        self.assertTrue(rep.rotated)
        man = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        assert man is not None
        self.assertEqual([f["rel_path"] for f in man["entries"][0]["files"]], ["save.dat"])

    def test_E2E_T3_11_paused_cancel_superseded_task_error_and_locked_config_export(self) -> None:
        cfg_path = self.data_dir / "config.json"
        cfg_path.write_text('{"version": 2, "destination_dir": "D:\\\\Orig"}', encoding="utf-8")
        dest = self.tmp / "Vault_T3_11"
        app = self._dummy_app(self.data_dir, dest)
        app.config_store.load_failed = True
        app.config_store.load_failed_reason = "locked"
        app.config.heavy_warning_mb = 777
        app._is_busy = True
        app._is_backup_running = True
        app._is_paused = True
        app._pause_event.set()
        app._show_in_app_modal = mock.Mock(return_value="_superseded")
        app._on_cancel_backup_click()
        self.assertFalse(app._cancel_event.is_set())

        app._latest_progress = (0.5, "halfway")
        app._event_queue.put(("TASK_ERROR", "err"))
        app._poll_events()
        self.assertIsNone(getattr(app, "_latest_progress", None))

        exp = self.tmp / "exp_t3_11.json"
        app.config_store.export_to(exp, app.config)
        self.assertEqual(json.loads(exp.read_text(encoding="utf-8"))["heavy_warning_mb"], 777)
        self.assertIn("Orig", cfg_path.read_text(encoding="utf-8"))

    def test_E2E_T3_12_combined_discovery_i18n_external_filter_and_entry_updated(self) -> None:
        self._write_file(self.roots.documents / "MOD" / "s.sav", b"mod")
        self._write_file(self.roots.documents / "Cyberpunk 2077" / "x.log", b"log")
        self._write_file(self.roots.roaming_appdata / "Azahar" / "sdmc" / "Nintendo 3DS" / "id0" / "id1" / "title" / "00040000" / "00031600" / "data" / "00000001" / "save.bin", b"az")
        self._write_file(self.roots.roaming_appdata / "Cemu" / "mlc01" / "usr" / "save" / "00050000" / "101c9400" / "user" / "80000001" / "gd.sav", b"cemu")
        self._write_file(self.roots.documents / "PPSSPP" / "PSP" / "SAVEDATA" / "ULUS10565" / "DATA.BIN", b"psp")

        self._write_file(self.data_dir / "locales" / "es.json", json.dumps({"_lang_name": "Español", "nav.backup": "Guardados"}).encode("utf-8"))
        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        entries = SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=False)
        self.assertEqual(len(entries), 4)

        self.assertIn("emulator", ALL_FILTER_TAGS, "M4 RM-Sec5 internal filter IDs missing")
        for lang in ("it", "en", "es"):
            set_language(lang, self.data_dir)
            emus = [e for e in entries if GameSaveBackupApp._entry_matches_single_filter_tag(e, "emulator")]
            self.assertEqual(len(emus), 3)


# ==============================================================================
# TIER 4 — REAL-WORLD APPLICATION SCENARIOS (8 FULL END-TO-END WORKFLOWS)
# ==============================================================================


class TestE2ETier4RealWorldScenarios(_E2EBaseTestCase):
    def test_E2E_T4_01_two_pc_full_migration_and_multi_pc_sync_lifecycle(self) -> None:
        roots_a, steam_a, data_a = self._create_sandbox_roots(self.tmp / "pcA")
        roots_b, steam_b, data_b = self._create_sandbox_roots(self.tmp / "pcB")
        od_b = roots_b.user_profile / "OneDrive"
        shutil.rmtree(roots_b.documents, ignore_errors=True)
        roots_b.documents = od_b / "Documents"
        vault = self.tmp / "SharedCloudVault"

        # PC-A setup: Steam + Epic + Rockstar + MOD + Dolphin
        self._write_file(steam_a / "steamapps" / "appmanifest_620.acf", b'"AppState" { "appid" "620" "name" "Portal 2" }')
        self._write_file(steam_a / "userdata" / "111222" / "620" / "remote" / "p2.sav", b"p2-pcA")
        epic_lib_a = self.tmp / "pcA" / "EpicGames"
        self._write_file(epic_lib_a / "AlanWake2" / "Saves" / "aw.sav", b"aw-pcA")
        self._write_file(
            (roots_a.program_data or self.tmp) / "Epic" / "EpicGamesLauncher" / "Data" / "Manifests" / "aw.item",
            json.dumps({"DisplayName": "Alan Wake 2", "InstallLocation": str(epic_lib_a / "AlanWake2"), "bIsIncompleteInstall": False}).encode("utf-8"),
        )
        self._write_file(roots_a.documents / "Rockstar Games" / "GTA V" / "Profiles" / "ABC12345" / "SGTA50000", b"gta-pcA")
        self._write_file(roots_a.documents / "MOD" / "m.sav", b"mod-pcA")
        self._write_file(roots_a.documents / "Dolphin Emulator" / "GC" / "USA" / "mc.raw", b"dol-pcA")

        res_a = SteamResolver(data_a / "steam.json", steam_roots_override=[steam_a])
        with self._env_for_roots(roots_a), mock.patch.object(
            path_utils, "_find_local_steam_userdata_dirs", return_value=[steam_a / "userdata"]
        ):
            _reset_path_utils_caches()
            libs_a = suggest_default_game_roots(res_a, roots=roots_a)
            entries_a = SaveDiscovery(roots_a, res_a).discover_all(game_library_roots=libs_a, enable_heuristics=False)
            self.assertGreaterEqual(len(entries_a), 5)
            for rev in (b"1", b"2", b"3"):
                (roots_a.documents / "MOD" / "m.sav").write_bytes(b"mod-pcA-" + rev)
                BackupEngine(vault, keep_previous_count=2).run_backup(entries_a, game_library_roots=libs_a)

        snaps_a = list_available_snapshots(vault)
        self.assertGreaterEqual(len(snaps_a), 3)

        # PC-B setup (KFM OneDrive + E:\Games equivalent + local edits + pull + push)
        epic_lib_b = self.tmp / "pcB" / "E_Games"
        (epic_lib_b / "AlanWake2" / "Saves").mkdir(parents=True, exist_ok=True)
        self._write_file(steam_b / "userdata" / "333444" / "620" / "remote" / "p2.sav", b"p2-stale")
        self._write_file(od_b / "Documents" / "MOD" / "m.sav", b"mod-pcA-1")
        self._write_file(od_b / "Documents" / "Dolphin Emulator" / "GC" / "USA" / "mc.raw", b"dol-stale")
        self._write_file(od_b / "Documents" / "Rockstar Games" / "GTA V" / "Profiles" / "ABC12345" / "SGTA50000", b"gta-stale")

        res_b = SteamResolver(data_b / "steam.json", steam_roots_override=[steam_b])
        with self._env_for_roots(roots_b, extra={"OneDrive": str(od_b)}), mock.patch.object(
            path_utils, "_find_local_steam_userdata_dirs", return_value=[steam_b / "userdata"]
        ):
            _reset_path_utils_caches()
            libs_b = [str(epic_lib_b)]
            entries_b = SaveDiscovery(roots_b, res_b).discover_all(game_library_roots=libs_b, enable_heuristics=False)
            cur_man = load_manifest_if_exists(vault / CURRENT_DIR_NAME)
            merged_b = merge_entries(entries_b, BackupConfig(destination_dir=str(vault), game_library_roots=libs_b), cur_man, snapshot_dir=vault / CURRENT_DIR_NAME)
            analyze_entries(merged_b, 500, current_manifest=cur_man, game_library_roots=libs_b, snapshot_dir=vault / CURRENT_DIR_NAME)
            pull_res = sync_pull_entries_from_current(vault, [e for e in merged_b if e.in_current_backup], game_library_roots=libs_b, create_safety_backup=True)
            self.assertTrue(all(r.success for r in pull_res), [r.errors for r in pull_res])
            self.assertEqual((od_b / "Documents" / "MOD" / "m.sav").read_bytes(), b"mod-pcA-3")
            self.assertEqual((od_b / "Documents" / "Dolphin Emulator" / "GC" / "USA" / "mc.raw").read_bytes(), b"dol-pcA")

    def test_E2E_T4_02_crash_corruption_and_locked_file_self_healing(self) -> None:
        dest = self.tmp / "Vault_T4_02"
        save_dir = self.tmp / "Saves_T4_02"
        f_sav = self._write_file(save_dir / "slot.sav", b"healthy-v1")
        e = self._make_entry(save_dir, "ResilientGame")
        BackupEngine(dest).run_backup([e])

        # Simulate crash leaving _OldCurrent_Tmp alongside Corrente
        (dest / "_OldCurrent_Tmp").mkdir(exist_ok=True)
        self._write_file(dest / "_OldCurrent_Tmp" / "manifest.json", json.dumps({"version": 2, "entries": [{"entry_id": "old_c"}]}).encode("utf-8"))

        # Corrupt config.json
        cfg_path = self.data_dir / "config.json"
        cfg_path.write_text("{corrupt-crash", encoding="utf-8")
        store = ConfigStore(cfg_path)
        cfg = store.load()
        self.assertTrue(store.load_failed)
        self.assertEqual(store.load_failed_reason, "corrupt")
        self.assertEqual(len(list(self.data_dir.glob("config.corrupt.*.bak"))), 1)

        # User repairs config explicitly with force=True
        cfg.destination_dir = str(dest)
        store.save(cfg, [e], force=True)
        self.assertFalse(store.load_failed)

        # Locked local save preserves prev_item without manifest warning pollution
        with self._exclusive_win_lock(f_sav):
            rep = BackupEngine(dest).run_backup([e])
        self.assertTrue(rep.rotated)
        self.assertTrue(rep.results[0].reused_from_previous)
        man = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        assert man is not None
        self.assertEqual(man["entries"][0].get("warnings", []), [])
        snaps = list_available_snapshots(dest)
        self.assertGreaterEqual(len(snaps), 2)

    def test_E2E_T4_03_real_app_withdraw_gui_i18n_theme_filter_and_close_drain(self) -> None:
        self._write_file(self.data_dir / "locales" / "fr.json", json.dumps({"_lang_name": "Français", "nav.backup": "Sauvegardes"}).encode("utf-8"))
        dest = self.tmp / "Vault_T4_03"
        save_dir = self.tmp / "Saves_T4_03"
        self._write_file(save_dir / "slot.sav", b"real-app-save")
        e = self._make_entry(save_dir, "GuiSmokeGame", SourceType.OFFICIAL, "Steam")

        app, cleanup = self._launch_real_app(
            self.data_dir,
            self.tmp / "App_T4_03",
            dest_dir=dest,
            config_overrides={"language": "en", "theme_mode": "Dark"},
        )
        try:
            self._drain_initial_scan(app)
            self.assertTrue(hasattr(app, "_is_ui_alive"), "M4 [UI-M1] _is_ui_alive missing")
            self.assertEqual(get_language(), "en", "M4 RM-Sec5 language='en' not active")
            self.assertIn("official", ALL_FILTER_TAGS, "M4 RM-Sec5 internal filter IDs missing")

            app.entries = [e]
            app._entries_by_id = {e.entry_id: e}
            for page_key in ("backup", "add", "restore", "libraries", "settings"):
                app.show_page(page_key)
                app.update()

            # Preview Light theme unsaved, leave settings -> reverts
            app._preview_theme("Light")
            app._set_theme_var.set("Light")
            app.show_page("backup")
            app.update()
            self.assertEqual(app.config.theme_mode, "Dark")
            self.assertEqual(app._set_theme_var.get(), "Dark")

            # Backup + drain on _on_close
            rep = BackupEngine(dest).run_backup([e])
            app._event_queue.put(("BACKUP_DONE", rep))
            app._on_close()
            self.assertFalse(app._is_ui_alive())
            reloaded = ConfigStore(self.data_dir / "config.json").load()
            self.assertIn(e.entry_id, reloaded.sync_baselines)
        finally:
            cleanup()

    def test_E2E_T4_04_all_8_emulators_and_6_mc_launchers_full_roundtrip(self) -> None:
        emu_targets = [
            self.roots.roaming_appdata / "Azahar" / "sdmc" / "Nintendo 3DS" / "id0" / "id1" / "title" / "00040000" / "00031600",
            self.roots.roaming_appdata / "Lime3DS" / "sdmc" / "Nintendo 3DS" / "id0" / "id1" / "title" / "00040000" / "00031700",
            self.roots.roaming_appdata / "sudachi" / "nand" / "user" / "save" / "0000000000000000" / "p1" / "0100152000022000",
            self.roots.roaming_appdata / "suyu" / "nand" / "user" / "save" / "0000000000000000" / "p1" / "0100152000022001",
            self.roots.roaming_appdata / "eden" / "nand" / "user" / "save" / "0000000000000000" / "p1" / "0100152000022002",
            self.roots.documents / "Dolphin Emulator" / "GC" / "USA",
            self.roots.documents / "Dolphin Emulator" / "Wii" / "title" / "00010000" / "524d4345",
            self.roots.documents / "PCSX2" / "memcards",
            self.roots.documents / "PCSX2" / "sstates",
            self.roots.roaming_appdata / "rpcs3" / "dev_hdd0" / "home" / "00000001" / "savedata" / "BLUS30443",
            self.roots.documents / "PPSSPP" / "PSP" / "SAVEDATA" / "ULUS10565",
            self.roots.roaming_appdata / "Cemu" / "mlc01" / "usr" / "save" / "00050000" / "101c9400" / "user" / "80000001",
            self.roots.roaming_appdata / "RetroArch" / "saves",
            self.roots.roaming_appdata / "RetroArch" / "states",
        ]
        mc_targets = [
            self.roots.roaming_appdata / "MultiMC" / "instances" / "I1" / ".minecraft" / "saves" / "W1",
            self.roots.roaming_appdata / "ATLauncher" / "instances" / "I2" / "saves" / "W2",
            self.roots.roaming_appdata / "gdlauncher_carbon" / "instances" / "I3" / "saves" / "W3",
            self.roots.user_profile / ".lunarclient" / "offline" / "multiver" / "saves" / "W4",
            self.roots.local_appdata / "Dungeons",
            self.roots.local_appdata / "Legends",
        ]
        for idx, p in enumerate(emu_targets + mc_targets):
            self._write_file(p / f"file_{idx}.sav", f"payload-{idx}".encode("utf-8"))

        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        with self._env_for_roots(self.roots):
            entries = SaveDiscovery(self.roots, resolver).discover_all(enable_heuristics=True)
            self.assertEqual([e for e in entries if e.source_type == SourceType.CANDIDATE], [])
            found = {normalize_path_key(e.source_path) for e in entries}
            for p in emu_targets + mc_targets:
                self.assertIn(normalize_path_key(p), found, f"Missing {p}")

            for comp in ("deflate_max", "lzma"):
                dest = self.tmp / f"Vault_T4_04_{comp}"
                rep = BackupEngine(dest, compression_mode=comp).run_backup(entries)
                self.assertTrue(rep.rotated)
                for idx, p in enumerate(emu_targets + mc_targets):
                    (p / f"file_{idx}.sav").write_bytes(b"corrupted")
                snaps = list_available_snapshots(dest)
                res = restore_snapshot_entries(snaps[0], snaps[0].entries, create_safety_backup=False)
                self.assertTrue(all(r.success for r in res))
                for idx, p in enumerate(emu_targets + mc_targets):
                    self.assertEqual((p / f"file_{idx}.sav").read_bytes(), f"payload-{idx}".encode("utf-8"))

    def test_E2E_T4_05_multi_store_pc_gamer_ecosystem_roundtrip(self) -> None:
        epic_lib = self.tmp / "EpicLib"
        gog_lib = self.tmp / "GogLib"
        heroic_lib = self.tmp / "HeroicLib"
        self._write_file(epic_lib / "Hades" / "Saves" / "h.sav", b"epic-h")
        self._write_file(
            (self.roots.program_data or self.tmp) / "Epic" / "EpicGamesLauncher" / "Data" / "Manifests" / "h.item",
            json.dumps({"DisplayName": "Hades", "InstallLocation": str(epic_lib / "Hades"), "bIsIncompleteInstall": False}).encode("utf-8"),
        )
        self._write_file(gog_lib / "Witcher3" / "Saves" / "w.sav", b"gog-w")
        gal = (self.roots.program_data or self.tmp) / "GOG.com" / "Galaxy"
        self._write_file(gal / "config.json", json.dumps({"libraryPath": str(gog_lib)}).encode("utf-8"))
        (gal / "storage").mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(gal / "storage" / "galaxy-2.0.db"))
        try:
            conn.execute("CREATE TABLE InstalledBaseProducts (productId INTEGER, installationPath TEXT)")
            conn.execute("CREATE TABLE LimitedDetails (productId INTEGER, title TEXT)")
            conn.execute("INSERT INTO InstalledBaseProducts VALUES (1, ?)", (str(gog_lib / "Witcher3"),))
            conn.execute("INSERT INTO LimitedDetails VALUES (1, 'The Witcher 3')")
            conn.commit()
        finally:
            conn.close()

        self._write_file(heroic_lib / "Control" / "Saves" / "c.sav", b"hero-c")
        self._write_file(
            self.roots.roaming_appdata / "heroic" / "legendaryConfig" / "legendary" / "installed.json",
            json.dumps({"Ctrl": {"title": "Control", "install_path": str(heroic_lib / "Control")}}).encode("utf-8"),
        )
        self._write_file(self.roots.documents / "Rockstar Games" / "GTA V" / "Profiles" / "P1" / "SGTA", b"gta")
        self._write_file(self.roots.documents / "Rockstar Games" / "Red Dead Redemption 2" / "Profiles" / "P2" / "SRDR", b"rdr")
        self._write_file(self.steam_dir / "userdata" / "111111" / "620" / "remote" / "s1.sav", b"st1")
        self._write_file(self.steam_dir / "userdata" / "222222" / "620" / "remote" / "s2.sav", b"st2")

        resolver = SteamResolver(self.data_dir / "steam.json", steam_roots_override=[self.steam_dir])
        with self._env_for_roots(self.roots), mock.patch.object(
            path_utils, "_find_local_steam_userdata_dirs", return_value=[self.steam_dir / "userdata"]
        ):
            _reset_path_utils_caches()
            libs = suggest_default_game_roots(resolver, roots=self.roots)
            entries = SaveDiscovery(self.roots, resolver).discover_all(game_library_roots=libs, enable_heuristics=False)
            self.assertGreaterEqual(len(entries), 7)
            dest = self.tmp / "Vault_T4_05"
            BackupEngine(dest).run_backup(entries, game_library_roots=libs)
            (epic_lib / "Hades" / "Saves" / "h.sav").write_bytes(b"corrupt")
            res = sync_pull_entries_from_current(dest, entries, game_library_roots=libs, create_safety_backup=False)
            self.assertTrue(all(r.success for r in res))
            self.assertEqual((epic_lib / "Hades" / "Saves" / "h.sav").read_bytes(), b"epic-h")

    def test_E2E_T4_06_guided_restore_bulk_guards_and_legacy_import_workflow(self) -> None:
        dest = self.tmp / "Vault_T4_06"
        save_dir = self.tmp / "Saves_T4_06"
        self._write_file(save_dir / "s.sav", b"v1")
        e = self._make_entry(save_dir, "LegacyImpGame")
        BackupEngine(dest).run_backup([e])

        leg_zip = self.tmp / "leg_t4_06.zip"
        with zipfile.ZipFile(leg_zip, "w") as zf:
            zf.writestr("LegacyImpGame/s.sav", b"v2-imported")
        self.assertIsNotNone(import_legacy_zip_subfolder_to_current(dest, leg_zip, "LegacyImpGame", e))

        # Safety target guards
        self.assertFalse(_is_valid_original_restore_target("C:\\")[0])
        self.assertFalse(_is_valid_original_restore_target(os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "System32"))[0])

        app, cleanup = self._launch_real_app(self.data_dir, self.tmp / "App_T4_06", dest_dir=dest)
        try:
            app.show_page("restore")
            app.update()
            app._bulk_restore_select(True)
            app.update()
            self.assertIn("(1)", str(app._restore_go_btn.cget("text")))
            app._bulk_restore_select(False)
            app.update()
            self.assertEqual(len(app._restore_selected_keys), 0)
        finally:
            cleanup()

        snaps = list_available_snapshots(dest)
        out = self.tmp / "Out_T4_06"
        res = restore_snapshot_entries(snaps[0], snaps[0].entries, custom_target_root=out, create_safety_backup=False)
        self.assertTrue(res[0].success)
        self.assertEqual((out / "LegacyImpGame" / "s.sav").read_bytes(), b"v2-imported")

    def test_E2E_T4_07_custom_ignore_unignore_and_config_export_import_workflow(self) -> None:
        dest = self.tmp / "Vault_T4_07"
        c_dir = self.tmp / "CustomGame_T4_07"
        self._write_file(c_dir / "a.sav", b"custom")
        arch_id = "arch_t4_07"
        BackupEngine(dest).run_backup([self._make_entry(c_dir, "CustomGame_T4_07", entry_id=arch_id)])

        ign_p = self.roots.documents / "IgnoredFolder"
        sub_c = ign_p / "Sub"
        self._write_file(sub_c / "s.sav", b"sub")
        clean_i = self._make_entry(self.roots.documents / "CleanIgnored", "CleanIgnored", SourceType.SYSTEM, "Docs", selected=False, entry_id="clean_i")
        clean_i.ignored = True

        app, cleanup = self._launch_real_app(self.data_dir, self.tmp / "App_T4_07", dest_dir=dest)
        try:
            self._drain_initial_scan(app)
            self.assertFalse(app._is_busy)
            arch_e = SaveEntry(entry_id=arch_id, name="CustomGame_T4_07", source_path=str(c_dir), source_type=SourceType.CUSTOM, root_label="Custom", status=EntryStatus.ARCHIVED_ONLY, exists=False, in_current_backup=True)
            app.entries = [arch_e]
            app._entries_by_id = {arch_id: arch_e}
            app.show_page("add")
            app._add_path_var.set(str(c_dir))
            app._add_name_var.set("CustomGame_T4_07")
            app.update()
            add_btns = self._find_buttons_by_text(app._pages["add"], "Aggiungi") or self._find_buttons_by_text(app._pages["add"], "Add")
            add_btns[0].invoke()
            app.update()
            self.assertEqual(app._entries_by_id[arch_id].status, EntryStatus.READY)
            self.assertTrue(app._entries_by_id[arch_id].exists)
            self.assertEqual(app._entries_by_id[arch_id].sync_state, SyncState.IN_SYNC)

            ok_sub, _, _, _ = GameSaveBackupApp._validate_custom_entry_input(str(sub_c), "Sub", existing_entries=app.entries)
            self.assertTrue(ok_sub)

            app.config.entries[clean_i.entry_id] = clean_i.to_config_dict()
            app.entries.append(clean_i)
            app._entries_by_id[clean_i.entry_id] = clean_i
            app._unignore_single(clean_i.entry_id)
            self.assertFalse(clean_i.ignored)
            self.assertTrue(clean_i.selected)
            self._drain_initial_scan(app)

            exp_file = self.tmp / "export_t4_07.json"
            app.config_store.export_to(exp_file, app.config, app.entries)
            with mock.patch("game_save_backup.ui.filedialog.askopenfilename", return_value=str(exp_file)):
                app._import_config()
            self.assertEqual(app.entries, [])
        finally:
            cleanup()

    def test_E2E_T4_08_multi_vault_switching_and_partial_rotation_recovery(self) -> None:
        v_local = self.tmp / "Vault_Local"
        v_cloud = self.tmp / "Vault_Cloud"
        v_local.mkdir()
        v_cloud.mkdir()
        save_dir = self.tmp / "Saves_T4_08"
        self._write_file(save_dir / "s.sav", b"v1")
        e = self._make_entry(save_dir, "MultiVaultGame")

        eng = BackupEngine(v_local)
        rep1 = eng.run_backup([e])
        self.assertTrue(rep1.rotated)

        app, cleanup = self._launch_real_app(self.data_dir, self.tmp / "App_T4_08", dest_dir=v_local)
        try:
            self.assertTrue(hasattr(app, "_active_push_override_ids"), "M4 [A9] _active_push_override_ids missing")
            app.entries = [e]
            app._entries_by_id = {e.entry_id: e}
            app.config.sync_baselines = {e.entry_id: {"sig": "local_sig"}}
            app.config.sync_baselines_by_dest = {encode_portable_path(str(v_local)): {e.entry_id: {"sig": "local_sig"}}}

            # Cancelled push override restores CONFLICT
            e.sync_state = SyncState.LOCAL_NEWER
            app._active_push_override_ids = {e.entry_id}
            app._handle_backup_done(BackupRunReport(timestamp="t", destination_root=str(v_local), compression_mode="deflate_max", cancelled=True, rotated=False))
            self.assertEqual(e.sync_state, SyncState.CONFLICT)

            # Drain initial after(140) scan worker before switching destinations
            self._drain_initial_scan(app)

            # Switch destination via _choose_destination to Vault_Cloud
            with mock.patch("game_save_backup.ui.filedialog.askdirectory", return_value=str(v_cloud)):
                app._choose_destination()
            self.assertEqual(normalize_path_key(app.config.destination_dir), normalize_path_key(v_cloud))
            self.assertEqual(app.config.sync_baselines, {}, "M4 [A1] _choose_destination must swap sync_baselines")

            # Drain _choose_destination scan worker, then test _apply_settings switching back to Vault_Local
            wt2 = app.__dict__.get("_worker_thread")
            if wt2 is not None and wt2.is_alive():
                wt2.join(timeout=3.0)
            for _ in range(50):
                app._poll_events()
                if app._event_queue.empty():
                    break
            self.assertEqual(app.entries, [])
            self.assertEqual(app._entries_by_id, {})
            self.assertIsNone(app._open_info_entry_id)

            app.show_page("settings")
            app.entries = [e]
            app._entries_by_id = {e.entry_id: e}
            app._open_info_entry_id = e.entry_id
            app._set_dest_var.set(str(v_local))
            with mock.patch.object(app, "start_scan") as scan_spy:
                app._apply_settings()
            self.assertEqual(normalize_path_key(app.config.destination_dir), normalize_path_key(v_local))
            self.assertEqual(app.config.sync_baselines, {e.entry_id: {"sig": "local_sig"}})
            self.assertEqual(app.entries, [])
            self.assertEqual(app._entries_by_id, {})
            self.assertIsNone(app._open_info_entry_id)
            self.assertEqual(scan_spy.call_count, 1)
        finally:
            cleanup()

        # Simulate trailing _OldCurrent_Tmp OSError in BackupEngine
        self._write_file(save_dir / "s.sav", b"v2")
        orig_ren = eng._rename_resilient

        def _fail_trail(src: Path, dst: Path) -> None:
            if src.name == "_OldCurrent_Tmp" and dst.name == PREV_1_DIR_NAME:
                raise OSError("cloud sync lock")
            return orig_ren(src, dst)

        with mock.patch.object(eng, "_rename_resilient", side_effect=_fail_trail):
            rep2 = eng.run_backup([e])
        self.assertTrue(rep2.rotated)
        self.assertTrue((v_local / CURRENT_DIR_NAME / "manifest.json").is_file())

    def test_E2E_BUG04_chain_busy_recovery_restores_real_buttons_and_i18n(self) -> None:
        dest = self.tmp / "Vault_BUG04"
        app, cleanup = self._launch_real_app(self.data_dir, self.tmp / "App_BUG04", dest_dir=dest)
        try:
            self._drain_initial_scan(app)
            # Simulate mid-sync button layout (backup_btn & mid_btns hidden, pause/cancel gridded)
            app._is_busy = True
            app._is_backup_running = False
            app._is_sync_running = False
            app._restore_running = False
            app.mid_btns.grid_remove()
            app.backup_btn.grid_remove()
            app.pause_btn.grid(row=0, column=3, padx=(0, 6), pady=(10, 6), sticky="e")
            app.cancel_btn.grid(row=0, column=4, padx=(0, 14), pady=(10, 6), sticky="e")

            class _StuckWorker:
                def is_alive(self) -> bool:
                    return True

                def join(self, timeout: Optional[float] = None) -> None:
                    return None

            app._worker_thread = _StuckWorker()
            with mock.patch.object(app, "_render_rows", wraps=app._render_rows) as render_spy, mock.patch.object(
                app, "_update_summary", wraps=app._update_summary
            ) as summary_spy:
                app._start_backup_worker(allow_when_busy_chain=True)
            app.update()

            self.assertFalse(app._is_busy)
            self.assertTrue(render_spy.called, "_render_rows must be called on busy chain abort")
            self.assertTrue(summary_spy.called, "_update_summary must be called on busy chain abort")
            self.assertTrue(bool(app.backup_btn.grid_info()), "backup_btn must be restored after busy chain abort")
            self.assertTrue(bool(app.mid_btns.grid_info()), "mid_btns must be restored after busy chain abort")
            self.assertFalse(bool(app.pause_btn.grid_info()), "pause_btn must be hidden after busy chain abort")
            self.assertFalse(bool(app.cancel_btn.grid_info()), "cancel_btn must be hidden after busy chain abort")
            lbl_txt = str(app.progress_label.cget("text"))
            self.assertNotEqual(lbl_txt, "status.ready")
            self.assertEqual(lbl_txt, tr("backup.ready"))
        finally:
            cleanup()

    def test_E2E_BUG08_secondary_drive_root_coexists_with_dest_on_same_drive(self) -> None:
        # 1) _validate_destination_dir accepts D:\GameSaveBackups when D:\ is in game_library_roots
        #    while still blocking D:\ itself and any overlap with non-root library D:\Games
        dummy = self._dummy_app(self.data_dir, Path(r"D:\GameSaveBackups"))
        dummy.config.game_library_roots = ["D:\\", r"D:\Games"]
        ok_sub, err_sub = dummy._validate_destination_dir(r"D:\GameSaveBackups")
        self.assertTrue(ok_sub, err_sub)
        ok_root, _ = dummy._validate_destination_dir("D:\\")
        self.assertFalse(ok_root, "D:\\ itself must remain blocked as destination_dir")
        ok_games, _ = dummy._validate_destination_dir(r"D:\Games\Backups")
        self.assertFalse(ok_games, "Non-root library overlap must remain blocked")

        # 2) Real app add_lib accepts D:\ even when destination_dir is on D:\GameSaveBackups,
        #    while still rejecting D:\GameSaveBackups itself and C:\
        dest = self.tmp / "Vault_BUG08"
        app, cleanup = self._launch_real_app(self.data_dir, self.tmp / "App_BUG08", dest_dir=dest)
        try:
            self._drain_initial_scan(app)
            app.config.destination_dir = r"D:\GameSaveBackups"
            app.config.game_library_roots = []
            app.show_page("libraries")
            app.update()
            add_btns = self._find_buttons_by_text(app._pages["libraries"], tr("libraries.add_btn"))
            self.assertTrue(add_btns)
            add_cmd = add_btns[0].cget("command")

            # Adding D:\ succeeds even though destination_dir is D:\GameSaveBackups
            with mock.patch("game_save_backup.ui.filedialog.askdirectory", return_value="D:\\"):
                add_cmd()
            self.assertIn("D:\\", app.config.game_library_roots)

            # Adding D:\GameSaveBackups\Sub is still rejected
            with mock.patch("game_save_backup.ui.filedialog.askdirectory", return_value=r"D:\GameSaveBackups\Sub"):
                add_cmd()
            self.assertNotIn(r"D:\GameSaveBackups\Sub", app.config.game_library_roots)

            # Adding C:\ is still rejected
            with mock.patch("game_save_backup.ui.filedialog.askdirectory", return_value="C:\\"):
                add_cmd()
            self.assertNotIn("C:\\", app.config.game_library_roots)
        finally:
            cleanup()

    def test_E2E_BUG10_after_timers_cancelled_on_close_and_thread_safe_sync_snapshot(self) -> None:
        dest = self.tmp / "Vault_BUG10"
        app, cleanup = self._launch_real_app(self.data_dir, self.tmp / "App_BUG10", dest_dir=dest)
        try:
            self._drain_initial_scan(app)
            # SteamResolver exposes thread-safe helpers
            app.steam_resolver._cache["620"] = "Portal 2"
            self.assertEqual(app.steam_resolver.cached_count(), 1)
            self.assertEqual(app.steam_resolver.cached_items_snapshot(), [("620", "Portal 2")])

            # _execute_multi_pc_sync sends cloned SaveEntry snapshots to worker (not live UI objects)
            save_dir = self.tmp / "Bug10_Save"
            self._write_file(save_dir / "s.sav", b"v1")
            e = self._make_entry(save_dir, "SyncSnapGame")
            BackupEngine(dest).run_backup([e])
            captured_entries: List[SaveEntry] = []

            def _fake_pull(_dest, entries_arg, **_kw):
                captured_entries.extend(entries_arg)
                return []

            with mock.patch("game_save_backup.ui.sync_pull_entries_from_current", side_effect=_fake_pull):
                app._execute_multi_pc_sync([e], run_backup_after=False)
                wt = app.__dict__.get("_worker_thread")
                if wt is not None:
                    wt.join(timeout=3.0)
                for _ in range(30):
                    app._poll_events()
                    if app._event_queue.empty():
                        break
            self.assertEqual(len(captured_entries), 1)
            self.assertIsNot(captured_entries[0], e)
            self.assertFalse(app._is_sync_running)

            # _on_close cancels all tracked after() callbacks before destroy
            app._schedule_filter_refresh()
            self.assertTrue(bool(app._tracked_after_ids))
            app._on_close()
            self.assertEqual(app._tracked_after_ids, set())
            self.assertIsNone(app._search_after_id)
            self.assertIsNone(app._col_resize_after_id)
            self.assertIsNone(app._marquee_after_id)
        finally:
            cleanup()

    def test_E2E_IMP03_floating_popups_blocked_under_modal_and_dynamic_status_width(self) -> None:
        dest = self.tmp / "Vault_IMP03"
        app, cleanup = self._launch_real_app(self.data_dir, self.tmp / "App_IMP03", dest_dir=dest)
        try:
            self._drain_initial_scan(app)
            # 1) Programmatic _toggle_filter_menu and _ThemedSelect.open must be no-op while a modal is active
            app._active_modal_overlay = object()  # type: ignore[assignment]
            app._toggle_filter_menu()
            self.assertFalse(app._filter_popup_open)
            self.assertIsNone(app._filter_popup)

            app.show_page("settings")
            app.update()
            app._set_theme_select.open()
            self.assertFalse(app._set_theme_select._is_open)
            self.assertIsNone(app._set_theme_select._popup)
            app._active_modal_overlay = None

            # 2) Narrowing _col_path_w on a 1200px table viewport expands bounds[5] and lets _fit_status_text fit a wider string
            app.show_page("backup")
            app.update()
            long_status = "●  Sincronizzato con successo • 128 file verificati su PC-Principale"
            with mock.patch.object(app._table_canvas, "winfo_width", return_value=1200):
                app._col_path_w = None
                fitted_default = app._fit_status_text(long_status)
                app._col_path_w = 160
                fitted_wide = app._fit_status_text(long_status)
            self.assertGreater(len(fitted_wide), len(fitted_default))
        finally:
            cleanup()


if __name__ == "__main__":
    unittest.main()
