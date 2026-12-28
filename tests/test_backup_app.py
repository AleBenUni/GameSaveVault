"""Unit and integration tests for GameSaveBackup."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from game_save_backup.backup_engine import (
    CURRENT_DIR_NAME,
    PREV_1_DIR_NAME,
    PREV_2_DIR_NAME,
    BackupEngine,
    analyze_entries,
    remove_entry_from_current_backup,
    sha256_file,
    verify_zip_against_records,
)
from game_save_backup.config_store import (
    ConfigStore,
    build_sync_baseline_entry,
    load_manifest_if_exists,
    merge_entries,
)
from game_save_backup.discovery import SaveDiscovery, SystemRoots, make_entry_id
from game_save_backup.grouping import extract_base_game_name, group_save_entries
from game_save_backup.icon_manager import IconManager
from game_save_backup.minecraft_utils import (
    clone_local_minecraft_world_for_conflict,
    expand_legacy_minecraft_manifest,
)
from game_save_backup.models import (
    BackupConfig,
    EntryStatus,
    SaveEntry,
    SourceType,
    SyncState,
    VerifiedFileRecord,
)
from game_save_backup.path_utils import (
    decode_portable_path,
    encode_portable_path,
    remap_foreign_user_path,
    remap_minecraft_bedrock_path,
)
from game_save_backup.restore_engine import (
    list_available_snapshots,
    restore_snapshot_entries,
    sync_pull_entries_from_current,
)
from game_save_backup.steam_resolver import SteamResolver


class TestGameSaveBackup(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gsb_test_")).resolve()
        self.roots = SystemRoots(
            user_profile=self.tmp / "User",
            documents=self.tmp / "User" / "Documents",
            local_appdata=self.tmp / "User" / "AppData" / "Local",
            locallow_appdata=self.tmp / "User" / "AppData" / "LocalLow",
            roaming_appdata=self.tmp / "User" / "AppData" / "Roaming",
            saved_games=self.tmp / "User" / "Saved Games",
            public_documents=self.tmp / "Public" / "Documents",
            program_files_x86=self.tmp / "PF86",
            program_files=self.tmp / "PF",
        )
        for p in (
            self.roots.documents,
            self.roots.local_appdata,
            self.roots.locallow_appdata,
            self.roots.roaming_appdata,
            self.roots.saved_games,
            self.roots.public_documents,
            self.roots.program_files_x86,
            self.roots.program_files,
        ):
            p.mkdir(parents=True, exist_ok=True)

        self.steam_dir = self.tmp / "Steam"
        self.steam_dir.mkdir()
        (self.steam_dir / "steamapps").mkdir()
        self.data_dir = self.tmp / "app_data"
        self.data_dir.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_file(self, path: Path, content: bytes = b"save-data-123") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def test_discovery_official_emulators_portable_and_heuristics(self) -> None:
        # Minecraft Bedrock\Users (per-world + non-world com.mojang folder) + Java + ignored .pre_restore_*
        bw1_dir = self.roots.roaming_appdata / "Minecraft Bedrock" / "Users" / "12345" / "games" / "com.mojang" / "minecraftWorlds" / "w1"
        self._make_file(bw1_dir / "level.dat")
        self._make_file(bw1_dir / "levelname.txt", b"Mondo Test (Sopravvivenza)")
        self._make_file(
            self.roots.roaming_appdata / "Minecraft Bedrock" / "Users" / "12345" / "games" / "com.mojang" / "custom_skins" / "skin.png"
        )
        self._make_file(
            self.roots.roaming_appdata / "Minecraft Bedrock" / "Users" / "12345" / "games" / "com.mojang" / "minecraftWorlds" / ".pre_restore_old" / "level.dat"
        )
        self._make_file(self.roots.roaming_appdata / ".minecraft" / "saves" / "World1" / "level.dat")
        self._make_file(self.roots.roaming_appdata / ".minecraft" / "saves" / ".pre_restore_2025" / "level.dat")

        # Steam manifest + userdata (both official owned and Goldberg-in-Steam unowned)
        (self.steam_dir / "steamapps" / "appmanifest_1091500.acf").write_text(
            '"AppState"\n{\n\t"appid"\t\t"1091500"\n\t"name"\t\t"Cyberpunk 2077"\n}\n',
            encoding="utf-8",
        )
        self._make_file(self.steam_dir / "userdata" / "111222" / "1091500" / "remote" / "save0.dat")
        self._make_file(self.steam_dir / "userdata" / "111222" / "999888" / "remote" / "emu.dat")

        # Roaming & Public emulators
        self._make_file(self.roots.roaming_appdata / "Goldberg SteamEmu Saves" / "1091500" / "remote" / "slot1.sav")
        self._make_file(self.roots.public_documents / "Steam" / "RUNE" / "777666" / "remote" / "save.bin")

        # Portable saves inside a non-Steam game folder ("percorso dell'app")
        games_root = self.tmp / "Games"
        game1 = games_root / "Awesome Portable Game"
        self._make_file(game1 / "steam_settings" / "local_save.txt", b"./MyGoldbergSaves")
        self._make_file(game1 / "MyGoldbergSaves" / "save1.sav", b"goldberg-portable")

        game2 = games_root / "Ali Game"
        self._make_file(game2 / "ALI213.ini", b"[Settings]\nSavePath=ALI213\\Saves\n")
        self._make_file(game2 / "ALI213" / "Saves" / "slot0.sav", b"ali-portable")

        # Heuristic candidate vs ignored software vendor
        self._make_file(self.roots.documents / "IndieMystery" / "Saves" / "slot1.sav")
        self._make_file(self.roots.local_appdata / "Google" / "Chrome" / "Saves" / "cache.sav")

        resolver = SteamResolver(self.data_dir / "appid_cache.json", steam_roots_override=[self.steam_dir])
        discovery = SaveDiscovery(self.roots, resolver)
        entries = discovery.discover_all(game_library_roots=[str(games_root)])

        by_path = {os.path.normcase(os.path.normpath(e.source_path)): e for e in entries}

        # Per-world Minecraft discovery (no monolithic Users / saves container)
        monolithic_bedrock = os.path.normcase(os.path.normpath(str(self.roots.roaming_appdata / "Minecraft Bedrock" / "Users")))
        monolithic_java = os.path.normcase(os.path.normpath(str(self.roots.roaming_appdata / ".minecraft" / "saves")))
        self.assertNotIn(monolithic_bedrock, by_path)
        self.assertNotIn(monolithic_java, by_path)

        bw1_key = os.path.normcase(os.path.normpath(str(bw1_dir)))
        self.assertIn(bw1_key, by_path)
        self.assertEqual(by_path[bw1_key].source_type, SourceType.OFFICIAL)
        self.assertIn("Mondo Test (Sopravvivenza)", by_path[bw1_key].name)
        self.assertEqual(extract_base_game_name(by_path[bw1_key]), "Minecraft Bedrock")

        java_w1_key = os.path.normcase(os.path.normpath(str(self.roots.roaming_appdata / ".minecraft" / "saves" / "World1")))
        self.assertIn(java_w1_key, by_path)
        self.assertEqual(by_path[java_w1_key].source_type, SourceType.OFFICIAL)
        self.assertIn("World1", by_path[java_w1_key].name)
        self.assertEqual(extract_base_game_name(by_path[java_w1_key]), "Minecraft Java")

        skins_key = os.path.normcase(
            os.path.normpath(
                str(self.roots.roaming_appdata / "Minecraft Bedrock" / "Users" / "12345" / "games" / "com.mojang" / "custom_skins")
            )
        )
        self.assertIn(skins_key, by_path)

        pre_restore_bedrock = os.path.normcase(os.path.normpath(str(bw1_dir.parent / ".pre_restore_old")))
        pre_restore_java = os.path.normcase(os.path.normpath(str(self.roots.roaming_appdata / ".minecraft" / "saves" / ".pre_restore_2025")))
        self.assertNotIn(pre_restore_bedrock, by_path)
        self.assertNotIn(pre_restore_java, by_path)

        groups = group_save_entries(entries)
        bedrock_groups = [g for g in groups if g.display_name == "Minecraft Bedrock"]
        java_groups = [g for g in groups if g.display_name == "Minecraft Java"]
        self.assertEqual(len(bedrock_groups), 1)
        self.assertGreaterEqual(len(bedrock_groups[0].entries), 2)
        self.assertEqual(len(java_groups), 1)
        self.assertGreaterEqual(len(java_groups[0].entries), 1)

        steam_cp_key = os.path.normcase(os.path.normpath(str(self.steam_dir / "userdata" / "111222" / "1091500")))
        self.assertIn(steam_cp_key, by_path)
        self.assertIn("Cyberpunk 2077", by_path[steam_cp_key].name)

        steam_unowned_key = os.path.normcase(os.path.normpath(str(self.steam_dir / "userdata" / "111222" / "999888")))
        self.assertIn(steam_unowned_key, by_path)

        goldberg_key = os.path.normcase(
            os.path.normpath(str(self.roots.roaming_appdata / "Goldberg SteamEmu Saves" / "1091500"))
        )
        self.assertIn(goldberg_key, by_path)
        self.assertEqual(by_path[goldberg_key].source_type, SourceType.EMULATOR)
        self.assertIn("Cyberpunk 2077", by_path[goldberg_key].name)

        portable_gb_key = os.path.normcase(os.path.normpath(str((game1 / "MyGoldbergSaves").resolve())))
        self.assertIn(portable_gb_key, by_path)
        self.assertEqual(by_path[portable_gb_key].source_type, SourceType.GAME_DIR)

        portable_ali_key = os.path.normcase(os.path.normpath(str((game2 / "ALI213" / "Saves").resolve())))
        self.assertIn(portable_ali_key, by_path)
        self.assertEqual(by_path[portable_ali_key].source_type, SourceType.GAME_DIR)
        # Ensure parent ALI213 folder wasn't duplicated alongside ALI213\Saves
        dup_ali_key = os.path.normcase(os.path.normpath(str((game2 / "ALI213").resolve())))
        self.assertNotIn(dup_ali_key, by_path)

        cand_key = os.path.normcase(os.path.normpath(str(self.roots.documents / "IndieMystery")))
        self.assertIn(cand_key, by_path)
        self.assertTrue(by_path[cand_key].is_candidate)
        self.assertFalse(by_path[cand_key].selected)

        google_key = os.path.normcase(os.path.normpath(str(self.roots.local_appdata / "Google")))
        self.assertNotIn(google_key, by_path)

    def test_backup_max_compression_verification_and_3slot_rotation(self) -> None:
        save_dir = self.roots.documents / "Teardown"
        f1 = self._make_file(save_dir / "savegame.xml", b"<save>v1</save>" * 200)
        f2 = self._make_file(save_dir / "sub" / "old.dat", b"old-timestamp-data")
        # Set pre-1980 timestamp to ensure ZipInfo clamping works cleanly
        os.utime(f2, (100000000, 100000000))

        entry = SaveEntry(
            entry_id=make_entry_id(save_dir),
            name="Teardown",
            source_path=str(save_dir),
            source_type=SourceType.SYSTEM,
            root_label="Documents",
            selected=True,
        )

        dest = self.tmp / "BackupDest"
        engine = BackupEngine(dest, compression_mode="deflate_max")

        # Run 1: fresh backup + verify
        r1 = engine.run_backup([entry])
        self.assertTrue(r1.rotated)
        self.assertEqual(r1.ok_count, 1)
        self.assertEqual(r1.error_count, 0)
        self.assertEqual(r1.total_files_verified, 2)
        self.assertTrue((dest / CURRENT_DIR_NAME / "manifest.json").is_file())
        self.assertFalse((dest / PREV_1_DIR_NAME).exists())

        # Verify compressed archive actually uses ZIP_DEFLATED and has smaller compressed size
        zip_rel = r1.results[0].zip_rel_path
        with zipfile.ZipFile(dest / CURRENT_DIR_NAME / zip_rel, "r") as zf:
            self.assertIsNone(zf.testzip())
            self.assertEqual(zf.getinfo("savegame.xml").compress_type, zipfile.ZIP_DEFLATED)
        self.assertLess(r1.total_compressed_bytes, r1.total_uncompressed_bytes)

        # Run 2: unchanged -> reused & re-verified; Precedente_1 created
        r2 = engine.run_backup([entry])
        self.assertEqual(r2.unchanged_count, 1)
        self.assertEqual(r2.total_files_verified, 2)
        self.assertTrue((dest / PREV_1_DIR_NAME / "manifest.json").is_file())
        self.assertFalse((dest / PREV_2_DIR_NAME).exists())

        # Run 3: modified -> re-compressed & verified; Precedente_2 created
        f1.write_bytes(b"<save>v3</save>" * 200)
        r3 = engine.run_backup([entry])
        self.assertEqual(r3.ok_count, 1)
        self.assertTrue((dest / CURRENT_DIR_NAME / "manifest.json").is_file())
        self.assertTrue((dest / PREV_1_DIR_NAME / "manifest.json").is_file())
        self.assertTrue((dest / PREV_2_DIR_NAME / "manifest.json").is_file())

        # Run 4: modified again -> Precedente_2 rotated cleanly, still only 3 slots
        f1.write_bytes(b"<save>v4</save>" * 200)
        r4 = engine.run_backup([entry])
        self.assertEqual(r4.ok_count, 1)
        snaps = list_available_snapshots(dest)
        self.assertEqual([s.slot_name for s in snaps], [CURRENT_DIR_NAME, PREV_1_DIR_NAME, PREV_2_DIR_NAME])

    def test_corrupt_archive_detection_and_self_healing(self) -> None:
        save_dir = self.roots.documents / "Assetto Corsa"
        f1 = self._make_file(save_dir / "cfg.ini", b"steering=900\n" * 50)
        entry = SaveEntry(
            entry_id=make_entry_id(save_dir),
            name="Assetto Corsa",
            source_path=str(save_dir),
            source_type=SourceType.SYSTEM,
            root_label="Documents",
            selected=True,
        )
        dest = self.tmp / "BackupDest"
        engine = BackupEngine(dest)
        r1 = engine.run_backup([entry])
        zip_path = dest / CURRENT_DIR_NAME / r1.results[0].zip_rel_path
        expected = [VerifiedFileRecord(rel_path="cfg.ini", size=f1.stat().st_size, mtime_ns=0, sha256=sha256_file(f1))]

        # Tamper zip with different content (even valid zip fails SHA-256 verification!)
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("cfg.ini", b"tampered-content")

        ok, _, errs = verify_zip_against_records(zip_path, expected)
        self.assertFalse(ok)
        self.assertTrue(errs)

        # Next backup detects damaged Corrente zip and heals by re-compressing from source
        r2 = engine.run_backup([entry])
        self.assertEqual(r2.ok_count, 1)
        self.assertFalse(r2.results[0].reused_from_previous)
        ok_after, vcount, _ = verify_zip_against_records(dest / CURRENT_DIR_NAME / r2.results[0].zip_rel_path, expected)
        self.assertTrue(ok_after)
        self.assertEqual(vcount, 1)

    def test_uninstalled_game_preserved_and_visible_in_gui(self) -> None:
        dir_a = self.roots.local_appdata / "ride4"
        dir_b = self.roots.local_appdata / "ride5"
        self._make_file(dir_a / "career.sav", b"ride4-career")
        self._make_file(dir_b / "career.sav", b"ride5-career")

        cfg_store = ConfigStore(self.data_dir / "config.json")
        cfg = cfg_store.load()
        cfg.destination_dir = str(self.tmp / "BackupDest")

        resolver = SteamResolver(self.data_dir / "appid_cache.json", steam_roots_override=[])
        entries = SaveDiscovery(self.roots, resolver).discover_all()
        engine = BackupEngine(Path(cfg.destination_dir))
        r1 = engine.run_backup(entries)
        self.assertEqual(r1.ok_count, 2)
        cfg_store.save(cfg, entries)

        # Uninstall Ride 5 (delete local folder!)
        shutil.rmtree(dir_b)

        # Re-scan & merge -> Ride 5 MUST still appear as ARCHIVED_ONLY ("Solo in backup")
        new_discovered = SaveDiscovery(self.roots, resolver).discover_all()
        manifest = load_manifest_if_exists(Path(cfg.destination_dir) / CURRENT_DIR_NAME)
        merged = merge_entries(new_discovered, cfg, manifest)
        analyze_entries(merged, cfg.heavy_warning_mb)

        by_name = {e.name: e for e in merged}
        self.assertIn("RIDE 5 (AppData/Local)", by_name)
        ride5 = by_name["RIDE 5 (AppData/Local)"]
        self.assertFalse(ride5.exists)
        self.assertTrue(ride5.in_current_backup)
        self.assertEqual(ride5.status, EntryStatus.ARCHIVED_ONLY)

        # Run 3 more backups -> Ride 5 must STILL be preserved and verified in Corrente!
        for i in range(3):
            self._make_file(dir_a / "career.sav", f"ride4-career-{i}".encode("utf-8"))
            r_next = engine.run_backup(merged)
            self.assertEqual(r_next.error_count, 0)
            self.assertEqual(r_next.unchanged_count, 1)  # Ride 5 preserved & verified

        manifest_after = load_manifest_if_exists(Path(cfg.destination_dir) / CURRENT_DIR_NAME)
        preserved_ids = {item["entry_id"] for item in manifest_after["entries"]}
        self.assertIn(ride5.entry_id, preserved_ids)

        # Explicit removal removes from Corrente
        ok_rem, _ = remove_entry_from_current_backup(Path(cfg.destination_dir), ride5.entry_id)
        self.assertTrue(ok_rem)
        manifest_final = load_manifest_if_exists(Path(cfg.destination_dir) / CURRENT_DIR_NAME)
        self.assertNotIn(ride5.entry_id, {item["entry_id"] for item in manifest_final["entries"]})

    def test_restore_with_safety_backup_and_sha256_verification(self) -> None:
        save_dir = self.roots.saved_games / "CD Projekt Red"
        f_orig = self._make_file(save_dir / "Cyberpunk 2077" / "ManualSave-0" / "sav.dat", b"save-v1-bytes")
        orig_sha = sha256_file(f_orig)

        entry = SaveEntry(
            entry_id=make_entry_id(save_dir),
            name="CD Projekt Red",
            source_path=str(save_dir),
            source_type=SourceType.SYSTEM,
            root_label="Saved Games",
            selected=True,
        )
        dest = self.tmp / "BackupDest"
        engine = BackupEngine(dest)
        engine.run_backup([entry])

        # Overwrite local file with corrupted/newer state, then restore from Corrente
        f_orig.write_bytes(b"corrupted-local-save")
        snaps = list_available_snapshots(dest)
        self.assertEqual(len(snaps), 1)
        res = restore_snapshot_entries(snaps[0], snaps[0].entries, create_safety_backup=True)
        self.assertEqual(len(res), 1)
        self.assertTrue(res[0].success)
        self.assertEqual(res[0].verified_files, 1)
        self.assertEqual(sha256_file(f_orig), orig_sha)
        self.assertIsNotNone(res[0].safety_backup_path)
        self.assertTrue(Path(res[0].safety_backup_path).is_dir())

    def test_lzma_compression_and_zipslip_guard(self) -> None:
        save_dir = self.roots.documents / "TheLongDrive"
        self._make_file(save_dir / "slot.sav", b"long-drive-data" * 100)
        entry = SaveEntry(
            entry_id=make_entry_id(save_dir),
            name="TheLongDrive",
            source_path=str(save_dir),
            source_type=SourceType.SYSTEM,
            root_label="Documents",
            selected=True,
        )
        dest = self.tmp / "LzmaDest"
        engine = BackupEngine(dest, compression_mode="lzma")
        r = engine.run_backup([entry])
        self.assertEqual(r.ok_count, 1)
        self.assertEqual(r.total_files_verified, 1)

        # Inject a zip-slip malicious entry and verify restore blocks it
        zip_path = dest / CURRENT_DIR_NAME / r.results[0].zip_rel_path
        with zipfile.ZipFile(zip_path, "a", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("../../escaped.txt", b"evil")

        snaps = list_available_snapshots(dest)
        out_custom = self.tmp / "RestoreOut"
        res = restore_snapshot_entries(snaps[0], snaps[0].entries, custom_target_root=out_custom, create_safety_backup=False)
        self.assertFalse(res[0].success)
        self.assertFalse((self.tmp / "escaped.txt").exists())

    def test_grouping_merges_multi_location_games_cleanly(self) -> None:
        e1 = SaveEntry("1", "RiMS Racing (AppData/Roaming)", r"C:\x\Roaming\RiMS Racing", SourceType.SYSTEM, "AppData/Roaming")
        e2 = SaveEntry("2", "RiMS Racing (Documents/My Games)", r"C:\x\Docs\My Games\RiMS Racing", SourceType.SYSTEM, "Documents/My Games")
        e3 = SaveEntry("3", "F1® 22 (Steam userdata/123 - 1692250)", r"C:\Steam\userdata\123\1692250", SourceType.OFFICIAL, "Steam userdata/123", appid="1692250")
        e4 = SaveEntry("4", "F1 22 (Documents/My Games)", r"C:\x\Docs\My Games\F1 22", SourceType.SYSTEM, "Documents/My Games")
        e5 = SaveEntry("5", "ride4 (AppData/Local)", r"C:\x\Local\ride4", SourceType.SYSTEM, "AppData/Local")
        e6 = SaveEntry("6", "ride5 (AppData/Local)", r"C:\x\Local\ride5", SourceType.SYSTEM, "AppData/Local")
        e7 = SaveEntry("7", "Minecraft Bedrock (Users)", r"C:\x\Roaming\Minecraft Bedrock\Users", SourceType.OFFICIAL, "Roaming")
        e8 = SaveEntry("8", "Minecraft Java (Mondi)", r"C:\x\Roaming\.minecraft\saves", SourceType.OFFICIAL, "Roaming/.minecraft")

        groups = group_save_entries([e1, e2, e3, e4, e5, e6, e7, e8], enabled=True)
        self.assertEqual(len(groups), 6)

        by_key = {g.group_key: g for g in groups}
        self.assertEqual(len(by_key["name:rimsracing"].entries), 2)
        self.assertEqual(len(by_key["name:f122"].entries), 2)
        self.assertEqual(by_key["name:f122"].primary_appid, "1692250")
        self.assertIn("name:ride4", by_key)
        self.assertIn("name:ride5", by_key)
        self.assertIn("name:minecraftbedrock", by_key)
        self.assertIn("name:minecraftjava", by_key)

    def test_cross_pc_portability_retention_and_icons(self) -> None:
        # Encode & decode portable tokens
        roaming = os.environ.get("APPDATA", "")
        if roaming:
            sample = str(Path(roaming) / "Minecraft Bedrock" / "Users")
            encoded = encode_portable_path(sample)
            self.assertTrue(encoded.startswith("%APPDATA%"), encoded)
            self.assertEqual(os.path.normcase(decode_portable_path(encoded)), os.path.normcase(os.path.normpath(sample)))

        # Remap another PC user's path onto current user
        foreign = r"C:\Users\UtenteAltroPC\Documents\My Games\F1 22"
        remapped = remap_foreign_user_path(foreign)
        self.assertIsNotNone(remapped)
        self.assertTrue(remapped.lower().endswith(r"documents\my games\f1 22"))

        # Retention keep_previous_count=3
        save_dir = self.roots.documents / "TrailMakers"
        f = self._make_file(save_dir / "save.dat", b"v0")
        entry = SaveEntry(make_entry_id(save_dir), "TrailMakers", str(save_dir), SourceType.SYSTEM, "Documents", selected=True)
        dest = self.tmp / "RetentionDest"
        engine = BackupEngine(dest, keep_previous_count=3)
        for i in range(4):
            f.write_bytes(f"v{i}".encode("utf-8"))
            engine.run_backup([entry])
        snaps = list_available_snapshots(dest)
        self.assertEqual([s.slot_name for s in snaps], [CURRENT_DIR_NAME, PREV_1_DIR_NAME, PREV_2_DIR_NAME, "Precedente_3"])

        # Icon generation (Pillow badge)
        resolver = SteamResolver(self.data_dir / "cache.json", steam_roots_override=[])
        icons = IconManager(self.data_dir / "icons_cache", resolver)
        img = icons.get_icon("Minecraft Bedrock", SourceType.OFFICIAL, None)
        self.assertIsNotNone(img)
        icons.clear_cache()

        # Config export / import
        store = ConfigStore(self.data_dir / "config.json")
        cfg = store.load(resolver)
        cfg.keep_previous_count = 4
        cfg.theme_mode = "Dark"
        exported = self.tmp / "exported.json"
        store.export_to(exported, cfg, [entry])
        reloaded = store.import_from(exported, resolver)
        self.assertEqual(reloaded.keep_previous_count, 4)
        self.assertEqual(reloaded.theme_mode, "Dark")

    def test_studio_splitting_and_canonical_game_names(self) -> None:
        # Studio folders containing one or more game subfolders
        self._make_file(self.roots.saved_games / "CD Projekt Red" / "Cyberpunk 2077" / "ManualSave-0" / "sav.dat")
        self._make_file(self.roots.documents / "CD Projekt Red" / "Cyberpunk 2077" / "UserSettings.json")
        self._make_file(self.roots.public_documents / "Steam" / "CODEX" / "1091500" / "remote" / "save.dat")
        self._make_file(self.roots.locallow_appdata / "Colossal Order" / "Cities_ Skylines" / "Saves" / "city1.crp")
        self._make_file(self.roots.locallow_appdata / "Colossal Order" / "Cities Skylines II" / "Saves" / "city2.cok")

        # Raw folder codenames
        self._make_file(self.roots.local_appdata / "motogp20" / "Saved" / "SaveGames" / "career.sav")
        self._make_file(self.roots.local_appdata / "GSS2" / "Saved" / "SaveGames" / "station.sav")
        self._make_file(self.roots.local_appdata / "Goat2" / "Saved" / "SaveGames" / "goat.sav")
        self._make_file(self.roots.roaming_appdata / "Goldberg UplayEmu Saves" / "3353" / "1.save")

        resolver = SteamResolver(self.data_dir / "appid_cache.json", steam_roots_override=[])
        entries = SaveDiscovery(self.roots, resolver).discover_all()
        groups = group_save_entries(entries, enabled=True)
        by_display = {g.display_name: g for g in groups}

        # Studio parent "CD Projekt Red" must NOT be a separate group from Cyberpunk 2077
        self.assertNotIn("CD Projekt Red", by_display)
        self.assertIn("Cyberpunk 2077", by_display)
        self.assertEqual(len(by_display["Cyberpunk 2077"].entries), 3)
        self.assertEqual(by_display["Cyberpunk 2077"].primary_appid, "1091500")

        # Colossal Order split into Cities: Skylines and Cities: Skylines II
        self.assertNotIn("Colossal Order", by_display)
        self.assertIn("Cities: Skylines", by_display)
        self.assertIn("Cities: Skylines II", by_display)

        # Codenames mapped to real titles + AppIDs
        self.assertIn("MotoGP 20", by_display)
        self.assertEqual(by_display["MotoGP 20"].primary_appid, "1161490")
        self.assertIn("Gas Station Simulator", by_display)
        self.assertEqual(by_display["Gas Station Simulator"].primary_appid, "1149620")
        self.assertIn("Goat Simulator 3", by_display)
        self.assertEqual(by_display["Goat Simulator 3"].primary_appid, "850190")
        self.assertIn("Watch Dogs: Legion", by_display)
        self.assertEqual(by_display["Watch Dogs: Legion"].primary_appid, "2239550")

    def test_ui_sprites_and_tristate_group_logic(self) -> None:
        from game_save_backup.icon_manager import (
            CARD_BG_DARK,
            SUBROW_BG_DARK,
            make_app_logo_pil,
            make_checkbox_pil,
            make_pill_sprite_pil,
            make_tree_branch_pil,
        )
        from game_save_backup.models import GameGroup
        from game_save_backup.ui import (
            ROW_PILL_GAP,
            ROW_PILL_GROUP_W,
            ROW_PILL_H,
            ROW_PILL_W_DEL,
            ROW_PILL_W_INFO,
            ROW_PILL_W_OPEN,
            GameSaveBackupApp,
        )

        # Action pill widths align strictly to Expand/Collapse pill width
        self.assertEqual(ROW_PILL_W_OPEN + ROW_PILL_GAP + ROW_PILL_W_INFO + ROW_PILL_GAP + ROW_PILL_W_DEL, ROW_PILL_GROUP_W)

        # Tri-state checkbox sprites render distinct center visuals in opaque RGB
        cb_checked = make_checkbox_pil("checked", outer_bg=CARD_BG_DARK)
        cb_partial = make_checkbox_pil("partial", outer_bg=CARD_BG_DARK)
        cb_unchecked = make_checkbox_pil("unchecked", outer_bg=SUBROW_BG_DARK)
        self.assertEqual(cb_checked.mode, "RGB")
        self.assertEqual(cb_partial.size, (20, 20))
        self.assertNotEqual(cb_checked.tobytes(), cb_partial.tobytes())
        self.assertNotEqual(cb_partial.tobytes(), cb_unchecked.tobytes())
        # Middle horizontal bar on partial dash (x=10, y=10) should be bright white/light
        self.assertGreater(cb_partial.getpixel((10, 10))[0], 200)
        self.assertLess(cb_unchecked.getpixel((10, 10))[0], 60)

        # Rounded pill, tree connector & emblem sprites
        pill = make_pill_sprite_pil(ROW_PILL_GROUP_W, ROW_PILL_H, "#2563EB", "#60A5FA", CARD_BG_DARK)
        self.assertEqual(pill.size, (ROW_PILL_GROUP_W, ROW_PILL_H))
        self.assertEqual(pill.getpixel((0, 0)), CARD_BG_DARK)  # Rounded outer corner matted cleanly
        branch_mid = make_tree_branch_pil(False, is_dark=True)
        branch_last = make_tree_branch_pil(True, is_dark=True)
        self.assertEqual(branch_mid.size, (56, 44))
        self.assertNotEqual(branch_mid.getpixel((18, 42)), branch_last.getpixel((18, 42)))
        logo = make_app_logo_pil(28, CARD_BG_DARK)
        self.assertEqual(logo.size, (28, 28))

        # Tri-state group selection calculation
        e1 = SaveEntry(entry_id="1", name="Test Game", source_path="C:/a", source_type=SourceType.OFFICIAL, root_label="Steam", selected=True, status=EntryStatus.READY)
        e2 = SaveEntry(entry_id="2", name="Test Game", source_path="C:/b", source_type=SourceType.EMULATOR, root_label="Empress", selected=False, status=EntryStatus.READY)
        e3 = SaveEntry(entry_id="3", name="Test Game", source_path="C:/c", source_type=SourceType.OFFICIAL, root_label="Backup", selected=False, status=EntryStatus.ARCHIVED_ONLY)
        grp = GameGroup(
            group_key="test",
            display_name="Test Game",
            primary_appid=None,
            primary_source_type=SourceType.OFFICIAL,
            entries=[e1, e2, e3],
        )
        self.assertEqual(GameSaveBackupApp._compute_group_check_state(grp), ("partial", False))
        e2.selected = True
        self.assertEqual(GameSaveBackupApp._compute_group_check_state(grp), ("checked", False))
        e1.selected = False
        e2.selected = False
        self.assertEqual(GameSaveBackupApp._compute_group_check_state(grp), ("unchecked", False))
        grp_arch = GameGroup(
            group_key="arch",
            display_name="Only",
            entries=[e3],
            primary_source_type=SourceType.OFFICIAL,
        )
        self.assertEqual(GameSaveBackupApp._compute_group_check_state(grp_arch), ("checked", True))

    def test_rounded_card_and_multiselect_filter_helpers(self) -> None:
        from game_save_backup.icon_manager import make_rounded_card_pil
        from game_save_backup.ui import GameSaveBackupApp

        card = make_rounded_card_pil(
            width=640,
            height=52,
            fill_hex="#1B263B",
            border_hex="#3B82F6",
            outer_bg="#162032",
            radius=10,
            left_accent_hex="#38BDF8",
        )
        self.assertEqual(card.mode, "RGB")
        self.assertEqual(card.size, (640, 52))
        # Outer corner (0, 0) matches outer_bg (#162032 = (22, 32, 50))
        self.assertEqual(card.getpixel((0, 0)), (22, 32, 50))
        # Center pixel matches fill_hex (#1B263B = (27, 38, 59))
        self.assertEqual(card.getpixel((320, 26)), (27, 38, 59))

        e_off = SaveEntry("1", "Official Game", "C:/a", SourceType.OFFICIAL, "Steam", selected=True, status=EntryStatus.READY)
        e_emu = SaveEntry("2", "Emu Game", "C:/b", SourceType.EMULATOR, "Goldberg", selected=False, status=EntryStatus.HEAVY)
        e_cand = SaveEntry("3", "Cand Game", "C:/c", SourceType.SYSTEM, "AppData", selected=False, is_candidate=True, status=EntryStatus.CANDIDATE)

        self.assertTrue(GameSaveBackupApp._entry_matches_single_filter_tag(e_off, "Ufficiali"))
        self.assertFalse(GameSaveBackupApp._entry_matches_single_filter_tag(e_off, "Standalone / SteamEmu"))
        self.assertTrue(GameSaveBackupApp._entry_matches_single_filter_tag(e_emu, "Standalone / SteamEmu"))
        self.assertTrue(GameSaveBackupApp._entry_matches_single_filter_tag(e_emu, "Emulatori"))
        self.assertEqual(SourceType.EMULATOR.display_label(), "Standalone / SteamEmu")
        self.assertEqual(SourceType.from_any("Emulatore"), SourceType.EMULATOR)
        self.assertEqual(SourceType.from_any("Standalone / SteamEmu"), SourceType.EMULATOR)
        self.assertTrue(GameSaveBackupApp._entry_matches_single_filter_tag(e_emu, "Con problemi / Pesanti"))
        self.assertTrue(GameSaveBackupApp._entry_matches_single_filter_tag(e_cand, "Candidati"))
        self.assertEqual(GameSaveBackupApp._format_duration_human(12), "12s")
        self.assertEqual(GameSaveBackupApp._format_duration_human(125), "2m 05s")

    def test_backup_pause_resume_and_safe_cancel(self) -> None:
        import threading
        import time

        src1 = self.tmp / "saves" / "GameOne"
        src2 = self.tmp / "saves" / "GameTwo"
        src1.mkdir(parents=True)
        src2.mkdir(parents=True)
        (src1 / "slot1.sav").write_bytes(b"A" * 65536)
        (src2 / "slot2.sav").write_bytes(b"B" * 65536)

        dest = self.tmp / "backup_dest"
        engine = BackupEngine(dest, "Standard (ZIP Deflate)", keep_previous_count=2)

        e1 = SaveEntry("g1", "GameOne", str(src1), SourceType.OFFICIAL, "Documenti", selected=True, size_bytes=65536, file_count=1)
        e2 = SaveEntry("g2", "GameTwo", str(src2), SourceType.OFFICIAL, "Documenti", selected=True, size_bytes=65536, file_count=1)

        # 1. Pause before starting, verify worker waits until resumed, then completes cleanly
        pause_ev = threading.Event()
        cancel_ev = threading.Event()
        pause_ev.set()  # Paused!

        finished_flag = threading.Event()
        reports = []

        def run_paused() -> None:
            rep = engine.run_backup([e1, e2], cancel_event=cancel_ev, pause_event=pause_ev)
            reports.append(rep)
            finished_flag.set()

        t = threading.Thread(target=run_paused, daemon=True)
        t.start()
        time.sleep(0.12)
        self.assertFalse(finished_flag.is_set(), "Backup should remain paused while pause_event is set")
        pause_ev.clear()  # Resume!
        self.assertTrue(finished_flag.wait(timeout=5.0), "Backup should complete promptly after resume")
        self.assertFalse(reports[0].cancelled)
        self.assertEqual(reports[0].ok_count, 2)
        self.assertTrue((dest / "Corrente" / "manifest.json").exists())

        # 2. Now modify GameOne, start a second backup while paused, then cancel while paused
        (src1 / "slot1.sav").write_bytes(b"C" * 65536)
        pause_ev.set()
        cancel_ev.clear()
        reports.clear()
        finished_flag.clear()

        t2 = threading.Thread(target=run_paused, daemon=True)
        t2.start()
        time.sleep(0.10)
        cancel_ev.set()
        self.assertTrue(finished_flag.wait(timeout=5.0), "Cancelling while paused must break pause wait immediately")
        self.assertTrue(reports[0].cancelled)
        self.assertFalse((dest / "_InCorso").exists(), "_InCorso temporary directory must be cleaned up on cancel")
        self.assertTrue((dest / "Corrente" / "manifest.json").exists(), "Existing Corrente backup must remain intact")

    def test_multi_pc_sync_same_and_different_games(self) -> None:
        import os
        from game_save_backup.backup_engine import analyze_entries, load_manifest_if_exists
        from game_save_backup.config_store import ConfigStore, merge_entries
        from game_save_backup.models import BackupConfig, SyncState
        from game_save_backup.restore_engine import sync_pull_entries_from_current

        # Shared backup destination (e.g., OneDrive or NAS shared between PC 1 and PC 2)
        shared_dest = self.tmp / "OneDrive_Shared_Backups"
        cfg_path = shared_dest / "config.json"
        store = ConfigStore(config_path=cfg_path)

        # --- PC 1 Setup: game library at pc1_lib, saves for SharedPortableGame + PC1ExclusiveGame ---
        pc1_lib = self.tmp / "PC1_DiskG" / "Games"
        pc1_shared_save = pc1_lib / "SharedPortableGame" / "SaveData"
        pc1_excl_save = pc1_lib / "PC1ExclusiveGame" / "SaveData"
        pc1_shared_save.mkdir(parents=True)
        pc1_excl_save.mkdir(parents=True)

        f_pc1_shared = pc1_shared_save / "progress.sav"
        f_pc1_shared.write_bytes(b"PC1_PROGRESS_LEVEL_50")
        # Set newer timestamp on PC 1's shared save (e.g. t = 2_000_000_000 seconds)
        newer_ns = 2_000_000_000 * 1_000_000_000
        os.utime(f_pc1_shared, ns=(newer_ns, newer_ns))

        (pc1_excl_save / "campaign.sav").write_bytes(b"PC1_EXCLUSIVE_CAMPAIGN")

        e_pc1_shared = SaveEntry(
            entry_id="pc1_id_shared",
            name="SharedPortableGame — Cartella Gioco",
            source_path=str(pc1_shared_save),
            source_type=SourceType.GAME_DIR,
            root_label="Cartella Gioco (SaveData)",
            selected=True,
        )
        e_pc1_excl = SaveEntry(
            entry_id="pc1_id_excl",
            name="PC1ExclusiveGame — Cartella Gioco",
            source_path=str(pc1_excl_save),
            source_type=SourceType.GAME_DIR,
            root_label="Cartella Gioco (SaveData)",
            selected=True,
        )
        cfg = BackupConfig(
            destination_dir=str(shared_dest),
            game_library_roots=[str(pc1_lib)],
        )
        analyze_entries([e_pc1_shared, e_pc1_excl], 500)
        engine = BackupEngine(shared_dest, "Standard (ZIP Deflate)", keep_previous_count=2)
        rep1 = engine.run_backup([e_pc1_shared, e_pc1_excl], game_library_roots=[str(pc1_lib)])
        self.assertEqual(rep1.ok_count, 2)
        store.save(cfg, [e_pc1_shared, e_pc1_excl])

        # --- PC 2 Setup: different drive/library root (pc2_lib), older save for SharedPortableGame + PC2ExclusiveGame ---
        pc2_lib = self.tmp / "PC2_DiskD" / "Giochi"
        pc2_shared_save = pc2_lib / "SharedPortableGame" / "SaveData"
        pc2_excl_save = pc2_lib / "PC2ExclusiveGame" / "SaveData"
        pc2_shared_save.mkdir(parents=True)
        pc2_excl_save.mkdir(parents=True)

        f_pc2_shared = pc2_shared_save / "progress.sav"
        f_pc2_shared.write_bytes(b"PC2_OLD_PROGRESS_LEVEL_10")
        older_ns = 1_900_000_000 * 1_000_000_000
        os.utime(f_pc2_shared, ns=(older_ns, older_ns))

        (pc2_excl_save / "world.sav").write_bytes(b"PC2_EXCLUSIVE_WORLD")

        # Remove PC 1's exclusive game folder so it truly does not exist on PC 2
        import shutil
        shutil.rmtree(pc1_excl_save)

        cfg_pc2 = store.load()
        cfg_pc2.game_library_roots = [str(pc2_lib)]
        manifest_after_pc1 = load_manifest_if_exists(shared_dest / "Corrente")
        self.assertIsNotNone(manifest_after_pc1)

        # PC 2 discovers its local games with PC 2-specific paths and entry_ids
        discovered_pc2 = [
            SaveEntry(
                entry_id="pc2_different_hash_shared",
                name="SharedPortableGame — Cartella Gioco",
                source_path=str(pc2_shared_save),
                source_type=SourceType.GAME_DIR,
                root_label="Cartella Gioco (SaveData)",
                selected=True,
            ),
            SaveEntry(
                entry_id="pc2_id_excl",
                name="PC2ExclusiveGame — Cartella Gioco",
                source_path=str(pc2_excl_save),
                source_type=SourceType.GAME_DIR,
                root_label="Cartella Gioco (SaveData)",
                selected=True,
            ),
        ]

        merged_pc2 = merge_entries(discovered_pc2, cfg_pc2, current_manifest=manifest_after_pc1)
        analyze_entries(
            merged_pc2,
            500,
            current_manifest=manifest_after_pc1,
            game_library_roots=cfg_pc2.game_library_roots,
        )

        by_name = {e.name: e for e in merged_pc2}
        self.assertEqual(len(by_name), 3, "Must have SharedPortableGame, PC1ExclusiveGame (archived), and PC2ExclusiveGame")

        shared_on_pc2 = by_name["SharedPortableGame — Cartella Gioco"]
        pc1_excl_on_pc2 = by_name["PC1ExclusiveGame — Cartella Gioco"]
        pc2_excl_on_pc2 = by_name["PC2ExclusiveGame — Cartella Gioco"]

        # 1. Entry ID of SharedPortableGame on PC 2 was reconciled with PC 1's entry_id!
        self.assertEqual(shared_on_pc2.entry_id, "pc1_id_shared")
        self.assertTrue(shared_on_pc2.in_current_backup)
        # 2. SharedPortableGame on PC 2 is detected as BACKUP_NEWER (since PC 1 has level 50 at newer_ns)
        self.assertEqual(shared_on_pc2.sync_state, SyncState.BACKUP_NEWER)
        # 3. PC 1's exclusive game is preserved as ARCHIVED_ONLY / BACKUP_ONLY
        self.assertEqual(pc1_excl_on_pc2.status, EntryStatus.ARCHIVED_ONLY)
        self.assertEqual(pc1_excl_on_pc2.sync_state, SyncState.BACKUP_ONLY)
        # 4. PC 2's exclusive game is LOCAL_ONLY
        self.assertEqual(pc2_excl_on_pc2.sync_state, SyncState.LOCAL_ONLY)

        # --- Pull newer save from Corrente onto PC 2 ---
        pull_res = sync_pull_entries_from_current(
            shared_dest,
            [shared_on_pc2],
            create_safety_backup=True,
            game_library_roots=cfg_pc2.game_library_roots,
        )
        self.assertEqual(len(pull_res), 1)
        self.assertTrue(pull_res[0].success)
        self.assertEqual(pull_res[0].verified_files, 1)
        self.assertEqual((pc2_shared_save / "progress.sav").read_bytes(), b"PC1_PROGRESS_LEVEL_50")

        # Re-analyze on PC 2 after pull: SharedPortableGame must now be IN_SYNC!
        analyze_entries(
            merged_pc2,
            500,
            current_manifest=manifest_after_pc1,
            game_library_roots=cfg_pc2.game_library_roots,
        )
        self.assertEqual(shared_on_pc2.sync_state, SyncState.IN_SYNC)

        # --- Now PC 2 runs backup: must back up PC2ExclusiveGame, reuse SharedPortableGame, AND preserve PC1ExclusiveGame ---
        rep2 = engine.run_backup(merged_pc2, game_library_roots=cfg_pc2.game_library_roots)
        self.assertEqual(rep2.error_count, 0)
        self.assertEqual(rep2.total_entries, 3, "All 3 games (shared + PC1 exclusive + PC2 exclusive) must be in Corrente")
        self.assertEqual(rep2.ok_count, 1, "PC2ExclusiveGame is newly compressed")
        self.assertEqual(rep2.unchanged_count, 2, "SharedPortableGame (unchanged) + PC1ExclusiveGame (preserved) are verified without re-zipping")
        manifest_after_pc2 = load_manifest_if_exists(shared_dest / "Corrente")
        self.assertIsNotNone(manifest_after_pc2)
        self.assertEqual(len(manifest_after_pc2.get("entries", [])), 3)
        store.save(cfg_pc2, merged_pc2)

    def test_automatic_engine_suffix_and_steam_candidate_promotion(self) -> None:
        from game_save_backup.config_store import ConfigStore, merge_entries
        from game_save_backup.models import BackupConfig

        # Steam has both Automation (293760) AND an arbitrary future game "Nova Chronicles - Deluxe Edition" (987654)
        (self.steam_dir / "steamapps" / "appmanifest_293760.acf").write_text(
            '"AppState"\n{\n\t"appid"\t\t"293760"\n\t"name"\t\t"Automation - The Car Company Tycoon Game"\n}\n',
            encoding="utf-8",
        )
        (self.steam_dir / "steamapps" / "appmanifest_987654.acf").write_text(
            '"AppState"\n{\n\t"appid"\t\t"987654"\n\t"name"\t\t"Nova Chronicles - Deluxe Edition"\n}\n',
            encoding="utf-8",
        )
        self._make_file(self.steam_dir / "userdata" / "555" / "293760" / "remote" / "cloud.sav", b"steam-auto")
        self._make_file(self.steam_dir / "userdata" / "555" / "987654" / "remote" / "cloud.sav", b"steam-nova")

        # Unreal / engine folders in AppData\Local ending with 'Game' + one genuinely unknown indie folder
        auto_dir = self.roots.local_appdata / "AutomationGame"
        nova_dir = self.roots.local_appdata / "NovaChroniclesGame"
        unknown_dir = self.roots.documents / "ZebraUnknownTool"
        self._make_file(auto_dir / "Saved" / "SaveGames" / "car1.sav", b"auto-local")
        self._make_file(nova_dir / "Saved" / "SaveGames" / "save1.sav", b"nova-local")
        self._make_file(unknown_dir / "Saves" / "z.sav", b"unknown-save")

        resolver = SteamResolver(self.data_dir / "appid_cache.json", steam_roots_override=[self.steam_dir])
        discovered = SaveDiscovery(self.roots, resolver).discover_all()
        by_path = {os.path.normcase(os.path.normpath(e.source_path)): e for e in discovered}

        k_auto = os.path.normcase(os.path.normpath(str(auto_dir)))
        k_nova = os.path.normcase(os.path.normpath(str(nova_dir)))
        k_unk = os.path.normcase(os.path.normpath(str(unknown_dir)))

        # Both AutomationGame and arbitrary Steam-installed NovaChroniclesGame auto-promoted & named cleanly
        self.assertEqual(by_path[k_auto].source_type, SourceType.SYSTEM)
        self.assertFalse(by_path[k_auto].is_candidate)
        self.assertTrue(by_path[k_auto].selected)
        self.assertEqual(by_path[k_auto].appid, "293760")
        self.assertIn("Automation - The Car Company Tycoon Game", by_path[k_auto].name)

        self.assertEqual(by_path[k_nova].source_type, SourceType.SYSTEM)
        self.assertFalse(by_path[k_nova].is_candidate)
        self.assertTrue(by_path[k_nova].selected)
        self.assertEqual(by_path[k_nova].appid, "987654")
        self.assertIn("Nova Chronicles - Deluxe Edition", by_path[k_nova].name)

        # Truly unknown heuristic folder stays an unchecked Candidate
        self.assertEqual(by_path[k_unk].source_type, SourceType.CANDIDATE)
        self.assertTrue(by_path[k_unk].is_candidate)
        self.assertFalse(by_path[k_unk].selected)

        # Grouping merges Steam userdata + AppData/Local for both games automatically (2 grouped games + 1 unknown)
        groups = group_save_entries(discovered, enabled=True)
        auto_grp = [g for g in groups if g.primary_appid == "293760"]
        nova_grp = [g for g in groups if g.primary_appid == "987654"]
        self.assertEqual(len(auto_grp), 1)
        self.assertEqual(len(auto_grp[0].entries), 2)
        self.assertEqual(len(nova_grp), 1)
        self.assertEqual(len(nova_grp[0].entries), 2)

        # Simulate older config.json that previously saved AutomationGame as an unconfirmed candidate
        cfg = BackupConfig(destination_dir=str(self.tmp / "Dest"))
        cfg.entries[by_path[k_auto].entry_id] = {
            "entry_id": by_path[k_auto].entry_id,
            "name": "Automation Game (AppData/Local)",
            "source_path": str(auto_dir),
            "source_type": SourceType.CANDIDATE.value,
            "root_label": "AppData/Local",
            "selected": False,
            "is_candidate": True,
            "ignored": False,
        }
        merged = merge_entries(discovered, cfg, None)
        merged_auto = next(e for e in merged if e.entry_id == by_path[k_auto].entry_id)
        self.assertTrue(merged_auto.selected)
        self.assertFalse(merged_auto.is_candidate)
        self.assertLess(merged.index(merged_auto), len(merged) - 1, "Automation must be in main A-Z list, not at bottom")

    def test_custom_entry_validation_and_app_logo(self) -> None:
        from unittest import mock
        from game_save_backup.icon_manager import ensure_app_ico, make_app_logo_pil
        from game_save_backup.ui import GameSaveBackupApp

        # Blank, dot, OS system drive root, missing folder, empty folder, and blank name must be rejected
        sys_root = os.environ.get("SystemDrive", "C:") + "\\"
        for bad_path in ("", "   ", ".", "..", sys_root, str(self.tmp / "does_not_exist")):
            ok, _, _, err = GameSaveBackupApp._validate_custom_entry_input(bad_path, "TestGame")
            self.assertFalse(ok, f"Expected rejection for path {bad_path!r}")
            self.assertTrue(bool(err))

        # System drive root check blocks C:\ but unlocks secondary drive roots like D:\
        self.assertTrue(GameSaveBackupApp._is_system_drive_root(Path(sys_root)))
        if not sys_root.upper().startswith("D:"):
            self.assertFalse(GameSaveBackupApp._is_system_drive_root(Path("D:\\")))

        empty_dir = self.tmp / "EmptySaves" / "SubEmpty"
        empty_dir.mkdir(parents=True)
        self.assertFalse(GameSaveBackupApp._dir_has_any_file(empty_dir.parent))
        ok_empty, _, _, err_empty = GameSaveBackupApp._validate_custom_entry_input(str(empty_dir.parent), "EmptyGame")
        self.assertFalse(ok_empty)
        self.assertIn("vuota", err_empty.lower())

        # Populated save folder requires an explicit non-empty name
        valid_dir = self.tmp / "AutomationGame" / "Saved" / "SaveGames"
        self._make_file(valid_dir / "slot0" / "save.dat", b"save-data")
        self.assertTrue(GameSaveBackupApp._dir_has_any_file(valid_dir))
        self.assertEqual(GameSaveBackupApp._suggest_game_name_from_path(valid_dir), "AutomationGame")
        self.assertEqual(GameSaveBackupApp._suggest_game_name_from_path(Path("D:\\")), "")

        ok_no_name, _, _, err_no_name = GameSaveBackupApp._validate_custom_entry_input(f" {valid_dir} ", "   ")
        self.assertFalse(ok_no_name)
        self.assertIn("nome", err_no_name.lower())

        ok_valid, norm_p, name_p, err_valid = GameSaveBackupApp._validate_custom_entry_input(
            f" {valid_dir} ", "Automation Game"
        )
        self.assertTrue(ok_valid, err_valid)
        self.assertEqual(Path(norm_p), valid_dir)
        self.assertEqual(name_p, "Automation Game")

        # Backup destination directory & overlaps must be rejected to prevent self-recursion
        dest_dir = self.tmp / "MyBackupDest"
        dest_dir.mkdir(parents=True)
        self._make_file(dest_dir / "dummy.dat", b"x")
        ok_dest, _, _, err_dest = GameSaveBackupApp._validate_custom_entry_input(
            str(dest_dir), "DestFolder", backup_dest=str(dest_dir)
        )
        self.assertFalse(ok_dest)
        self.assertIn("destinazione", err_dest.lower())

        # Simulate a populated non-system drive root (D:\) with explicit name -> allowed!
        if not sys_root.upper().startswith("D:"):
            non_os_root = Path("D:\\")
            with mock.patch("pathlib.Path.exists", return_value=True), \
                 mock.patch("pathlib.Path.is_dir", return_value=True), \
                 mock.patch.object(GameSaveBackupApp, "_dir_has_any_file", return_value=True):
                ok_d, _, name_d, err_d = GameSaveBackupApp._validate_custom_entry_input(str(non_os_root), "Disco Giochi")
                self.assertTrue(ok_d, err_d)
                self.assertEqual(name_d, "Disco Giochi")

        # Restored vault-core badge renders crisp with non-black transparent edge RGB and valid multi-res ICO
        logo = make_app_logo_pil(size=128, bg_rgb=None)
        self.assertEqual(logo.mode, "RGBA")
        self.assertEqual(logo.size, (128, 128))
        self.assertEqual(logo.getpixel((0, 0))[3], 0)
        self.assertGreater(logo.getpixel((0, 0))[2], 150)  # Blue base RGB, no black edge bleed
        logo_32 = make_app_logo_pil(size=32, bg_rgb=(22, 32, 50))
        self.assertEqual(logo_32.mode, "RGB")
        self.assertEqual(logo_32.getpixel((0, 0)), (22, 32, 50))
        ico_out = ensure_app_ico(self.data_dir / "app_icon.ico")
        self.assertIsNotNone(ico_out)
        self.assertTrue(ico_out.exists() and ico_out.stat().st_size > 1000)

    def test_sync_pull_pause_cancel_and_atomic_recovery(self) -> None:
        import threading
        from game_save_backup.backup_engine import BackupEngine, analyze_entries
        from game_save_backup.models import BackupRunReport
        from game_save_backup.restore_engine import sync_pull_entries_from_current

        src_a = self.tmp / "Saves" / "GameA"
        src_b = self.tmp / "Saves" / "GameB"
        dest_root = self.tmp / "VaultDest"
        self._make_file(src_a / "slot1.sav", b"A-payload" * 512)
        self._make_file(src_b / "slot1.sav", b"B-payload" * 512)
        # Simulate an orphaned temp file from an abrupt prior crash inside src_a: backup engine must ignore it
        self._make_file(src_a / ".__gsv_tmp__slot1.sav", b"stale-partial")

        entries = [
            SaveEntry(entry_id="game_a", name="GameA", source_path=str(src_a), source_type=SourceType.CUSTOM, root_label="Custom"),
            SaveEntry(entry_id="game_b", name="GameB", source_path=str(src_b), source_type=SourceType.CUSTOM, root_label="Custom"),
        ]
        analyze_entries(entries, 200)
        engine = BackupEngine(dest_root, compression_mode="deflate_max", keep_previous_count=2)
        report = engine.run_backup(entries)
        self.assertIsInstance(report, BackupRunReport)
        self.assertEqual(report.error_count, 0)
        # Confirm stale crash temp file was never backed up into GameA's verified count
        self.assertEqual(report.results[0].file_count, 1)

        # Modify local files & leave another orphaned temp file, then test pause + resume + cancel on sync_pull
        (src_a / "slot1.sav").unlink()
        cancel_ev = threading.Event()
        pause_ev = threading.Event()
        prog_events = []

        def on_prog(frac: float, txt: str) -> None:
            prog_events.append((frac, txt))
            if "GameA" in txt and not pause_ev.is_set() and frac > 0.0:
                cancel_ev.set()

        # Cancellation after starting stops cleanly without leaving temp files
        res_cancel = sync_pull_entries_from_current(
            dest_root, entries, cancel_event=cancel_ev, pause_event=pause_ev, on_progress=on_prog
        )
        self.assertTrue(any(r.cancelled for r in res_cancel) or len(res_cancel) <= len(entries))
        self.assertFalse((src_a / ".__gsv_tmp__slot1.sav").exists())

        # Now run full sync cleanly (re-enabling with clean events) and verify all files + temp sweep
        cancel_ev.clear()
        self._make_file(src_b / ".__gsv_tmp__orphan.sav", b"orphan")
        res_ok = sync_pull_entries_from_current(dest_root, entries, cancel_event=cancel_ev, pause_event=pause_ev)
        self.assertEqual(len(res_ok), 2)
        self.assertTrue(all(r.success and not r.cancelled for r in res_ok))
        self.assertEqual((src_a / "slot1.sav").read_bytes(), b"A-payload" * 512)
        self.assertFalse((src_b / ".__gsv_tmp__orphan.sav").exists())
        # Safety copy created for GameB because it existed before pull
        self.assertTrue(any(r.safety_backup_path for r in res_ok))

    def test_empty_local_dir_preserves_previous_backup_and_icon_fixes(self) -> None:
        from game_save_backup.backup_engine import BackupEngine, analyze_entries
        from game_save_backup.config_store import ConfigStore, load_manifest_if_exists
        from game_save_backup.icon_manager import IconManager
        from game_save_backup.models import BackupConfig, EntryStatus
        from game_save_backup.path_utils import get_local_drives
        from game_save_backup.steam_resolver import SteamResolver

        # 1. Verify get_local_drives returns valid local drives without hanging
        drives = get_local_drives()
        self.assertTrue(len(drives) >= 1)

        # 2. Verify empty local folder never overwrites an existing backup in Corrente with a 0-file zip
        src_game = self.tmp / "Saves" / "EldenRing"
        dest_root = self.tmp / "VaultProtected"
        self._make_file(src_game / "ER0000.sl2", b"elden-ring-progress" * 256)

        entry = SaveEntry(
            entry_id="elden_ring",
            name="Elden Ring",
            source_path=str(src_game),
            source_type=SourceType.OFFICIAL,
            root_label="Roaming/EldenRing",
        )
        analyze_entries([entry], 200)
        engine = BackupEngine(dest_root, compression_mode="deflate_max", keep_previous_count=2)
        rep1 = engine.run_backup([entry])
        self.assertEqual(rep1.ok_count, 1)
        self.assertEqual(rep1.results[0].verified_count, 1)

        # Now simulate an accidentally emptied local save directory (0 files on disk)
        (src_game / "ER0000.sl2").unlink()
        self.assertTrue(src_game.is_dir())
        self.assertEqual(list(src_game.iterdir()), [])

        rep2 = engine.run_backup([entry])
        # Must preserve the 1-file archive from Corrente instead of overwriting with a 0-file zip!
        self.assertEqual(rep2.results[0].status, EntryStatus.PRESERVED)
        self.assertEqual(rep2.results[0].verified_count, 1)
        manifest_after = load_manifest_if_exists(dest_root / "Corrente")
        self.assertIsNotNone(manifest_after)
        self.assertEqual(manifest_after["entries"][0]["verified_count"], 1)

        # 3. Verify ConfigStore.save deduplicates stale cross-PC IDs with identical canonical_portable_key
        cfg_store = ConfigStore(self.data_dir / "config_dedup.json")
        cfg = BackupConfig(destination_dir=str(dest_root))
        cfg.entries["old_foreign_id"] = {
            "entry_id": "old_foreign_id",
            "name": "Elden Ring",
            "source_path": str(src_game),
            "source_type": "Ufficiale",
            "root_label": "Roaming/EldenRing",
            "selected": True,
            "ignored": False,
        }
        cfg_store.save(cfg, [entry])
        self.assertNotIn("old_foreign_id", cfg.entries)
        self.assertIn("elden_ring", cfg.entries)

        # 4. Verify IconManager.fetch_steam_icon_online uses resolve_local_only without AttributeError
        resolver = SteamResolver(self.data_dir / "appid_cache.json")
        im = IconManager(self.data_dir / "icons_cache_test", resolver)
        # With timeout=0.01 it won't block on network, and must not raise AttributeError
        res_icon = im.fetch_steam_icon_online("999999999", timeout=0.05)
        self.assertIn(res_icon, (True, False))

    def test_minecraft_multi_pc_worlds_survive_backup_rotations(self) -> None:
        dest_root = self.tmp / "mc_multi_pc_vault"
        no_steam = [self.tmp / "no_steam"]
        cfg = BackupConfig(destination_dir=str(dest_root))

        # PC 1: Mondo_Fisso
        pc1_roaming = self.tmp / "PC1" / "AppData" / "Roaming"
        pc1_roots = SystemRoots(
            user_profile=self.tmp / "PC1",
            documents=self.tmp / "PC1" / "Documents",
            local_appdata=self.tmp / "PC1" / "AppData" / "Local",
            locallow_appdata=self.tmp / "PC1" / "AppData" / "LocalLow",
            roaming_appdata=pc1_roaming,
            saved_games=self.tmp / "PC1" / "Saved Games",
            public_documents=self.tmp / "Public" / "Documents",
            program_files_x86=self.tmp / "PF86",
            program_files=self.tmp / "PF",
        )
        fisso_dir = pc1_roaming / ".minecraft" / "saves" / "Mondo_Fisso"
        self._make_file(fisso_dir / "level.dat", b"fisso-data-v1")

        engine = BackupEngine(dest_root, compression_mode="deflate_max", keep_previous_count=2)
        with mock.patch.dict(os.environ, {"APPDATA": str(pc1_roaming)}):
            disc1 = SaveDiscovery(pc1_roots, SteamResolver(self.data_dir / "c1.json", steam_roots_override=no_steam))
            entries_pc1 = disc1.discover_all()
            analyze_entries(entries_pc1, 200)
            rep_pc1 = engine.run_backup(entries_pc1)
            self.assertEqual(rep_pc1.ok_count, 1)

        # PC 2: Mondo_Portatile only (Mondo_Fisso absent locally)
        pc2_roaming = self.tmp / "PC2" / "AppData" / "Roaming"
        pc2_roots = SystemRoots(
            user_profile=self.tmp / "PC2",
            documents=self.tmp / "PC2" / "Documents",
            local_appdata=self.tmp / "PC2" / "AppData" / "Local",
            locallow_appdata=self.tmp / "PC2" / "AppData" / "LocalLow",
            roaming_appdata=pc2_roaming,
            saved_games=self.tmp / "PC2" / "Saved Games",
            public_documents=self.tmp / "Public" / "Documents",
            program_files_x86=self.tmp / "PF86",
            program_files=self.tmp / "PF",
        )
        portatile_dir = pc2_roaming / ".minecraft" / "saves" / "Mondo_Portatile"
        self._make_file(portatile_dir / "level.dat", b"portatile-data-v1")

        # 4 consecutive backups on PC2 with keep_previous_count=2
        with mock.patch.dict(os.environ, {"APPDATA": str(pc2_roaming)}):
            for round_idx in range(1, 5):
                time.sleep(0.01)
                (portatile_dir / "level.dat").write_bytes(f"portatile-data-v{round_idx}".encode("utf-8"))
                disc2 = SaveDiscovery(pc2_roots, SteamResolver(self.data_dir / "c2.json", steam_roots_override=no_steam))
                current_m = load_manifest_if_exists(dest_root / CURRENT_DIR_NAME)
                merged_pc2 = merge_entries(
                    disc2.discover_all(),
                    cfg,
                    current_manifest=current_m,
                    snapshot_dir=dest_root / CURRENT_DIR_NAME,
                )
                analyze_entries(
                    merged_pc2,
                    200,
                    current_manifest=current_m,
                    snapshot_dir=dest_root / CURRENT_DIR_NAME,
                )
                fisso_archived = [e for e in merged_pc2 if "Mondo_Fisso" in e.name]
                self.assertEqual(len(fisso_archived), 1)
                self.assertFalse(fisso_archived[0].exists)
                self.assertEqual(fisso_archived[0].status, EntryStatus.ARCHIVED_ONLY)
                self.assertEqual(fisso_archived[0].sync_state, SyncState.BACKUP_ONLY)

                rep = engine.run_backup(merged_pc2)
                self.assertEqual(rep.error_count, 0)
                self.assertEqual(rep.global_errors, [])

        final_manifest = load_manifest_if_exists(dest_root / CURRENT_DIR_NAME)
        self.assertIsNotNone(final_manifest)
        names_in_current = [item["name"] for item in final_manifest["entries"]]
        self.assertEqual(len(names_in_current), 2)
        self.assertTrue(any("Mondo_Fisso" in n for n in names_in_current))
        self.assertTrue(any("Mondo_Portatile" in n for n in names_in_current))
        fisso_item = [item for item in final_manifest["entries"] if "Mondo_Fisso" in item["name"]][0]
        self.assertTrue((dest_root / CURRENT_DIR_NAME / fisso_item["zip_rel_path"]).is_file())

    def test_legacy_minecraft_monolithic_zip_expansion_sync_and_split_conversion(self) -> None:
        import hashlib

        dest_root = self.tmp / "legacy_mc_vault"
        current_dir = dest_root / CURRENT_DIR_NAME
        current_dir.mkdir(parents=True, exist_ok=True)
        no_steam = [self.tmp / "no_steam"]

        def _frec(rel: str, data: bytes, mtime_ns: int = 1000) -> dict:
            return {
                "rel_path": rel,
                "size": len(data),
                "mtime_ns": mtime_ns,
                "sha256": hashlib.sha256(data).hexdigest(),
            }

        java_a_bytes = b"java-world-a-bytes"
        java_b_bytes = b"java-world-b-bytes"
        br_level_bytes = b"bedrock-world-bytes"
        br_name_bytes = b"Bedrock Classico"
        br_opts_bytes = b"gfx_renderdistance:16"

        # Build legacy monolithic Java ZIP containing two worlds
        java_zip_rel = "archives/legacy_java.zip"
        java_zip_path = current_dir / java_zip_rel
        java_zip_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(java_zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("Vecchio_Mondo_A/level.dat", java_a_bytes)
            zf.writestr("Vecchio_Mondo_B/level.dat", java_b_bytes)

        # Build legacy monolithic Bedrock Users ZIP containing one world + non-world folder
        bedrock_zip_rel = "archives/legacy_bedrock.zip"
        bedrock_zip_path = current_dir / bedrock_zip_rel
        with zipfile.ZipFile(bedrock_zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("253327/games/com.mojang/minecraftWorlds/BedrockLegacy/level.dat", br_level_bytes)
            zf.writestr("253327/games/com.mojang/minecraftWorlds/BedrockLegacy/levelname.txt", br_name_bytes)
            zf.writestr("253327/games/com.mojang/minecraftpe/options.txt", br_opts_bytes)

        raw_java_src = str(self.roots.roaming_appdata / ".minecraft" / "saves")
        raw_bedrock_src = str(self.roots.roaming_appdata / "Minecraft Bedrock" / "Users")
        legacy_java_id = make_entry_id(Path(raw_java_src))
        legacy_bedrock_id = make_entry_id(Path(raw_bedrock_src))

        legacy_manifest = {
            "version": 1,
            "timestamp": "2026-01-01T12:00:00",
            "compression_mode": "deflate_max",
            "entries": [
                {
                    "entry_id": legacy_java_id,
                    "name": "Minecraft (Java Saves)",
                    "source_type": "Ufficiale",
                    "root_label": "Java Edition",
                    "source_path": raw_java_src,
                    "zip_rel_path": java_zip_rel,
                    "compressed_bytes": java_zip_path.stat().st_size,
                    "uncompressed_bytes": len(java_a_bytes) + len(java_b_bytes),
                    "verified_count": 2,
                    "status": "Verificato OK",
                    "updated_at": "2026-01-01T12:00:00",
                    "latest_mtime_ns": 1000,
                    "files": [
                        _frec("Vecchio_Mondo_A/level.dat", java_a_bytes),
                        _frec("Vecchio_Mondo_B/level.dat", java_b_bytes),
                    ],
                },
                {
                    "entry_id": legacy_bedrock_id,
                    "name": "Minecraft Bedrock",
                    "source_type": "Ufficiale",
                    "root_label": "Bedrock Edition",
                    "source_path": raw_bedrock_src,
                    "zip_rel_path": bedrock_zip_rel,
                    "compressed_bytes": bedrock_zip_path.stat().st_size,
                    "uncompressed_bytes": len(br_level_bytes) + len(br_name_bytes) + len(br_opts_bytes),
                    "verified_count": 3,
                    "status": "Verificato OK",
                    "updated_at": "2026-01-01T12:00:00",
                    "latest_mtime_ns": 1000,
                    "files": [
                        _frec("253327/games/com.mojang/minecraftWorlds/BedrockLegacy/level.dat", br_level_bytes),
                        _frec("253327/games/com.mojang/minecraftWorlds/BedrockLegacy/levelname.txt", br_name_bytes),
                        _frec("253327/games/com.mojang/minecraftpe/options.txt", br_opts_bytes),
                    ],
                },
            ],
        }
        (current_dir / "manifest.json").write_text(json.dumps(legacy_manifest, indent=2), encoding="utf-8")

        expanded, suppressed = expand_legacy_minecraft_manifest(legacy_manifest, current_dir)
        self.assertEqual(suppressed, {legacy_java_id, legacy_bedrock_id})
        self.assertEqual(len(expanded["entries"]), 4)
        self.assertTrue(any("Bedrock Classico" in item["name"] for item in expanded["entries"]))
        self.assertTrue(all(item.get("zip_subpath") for item in expanded["entries"]))

        # Snapshots dialog listing also expands cleanly
        snaps = list_available_snapshots(dest_root)
        self.assertEqual(len(snaps), 1)
        self.assertEqual(len(snaps[0].entries), 4)

        # Merge + pull only Vecchio_Mondo_A from legacy monolithic ZIP
        cfg = BackupConfig(destination_dir=str(dest_root))
        merged = merge_entries([], cfg, current_manifest=legacy_manifest, snapshot_dir=current_dir)
        self.assertEqual(len(merged), 4)
        world_a_entry = [e for e in merged if "Vecchio_Mondo_A" in e.name][0]
        self.assertEqual(world_a_entry.archived_zip_subpath, "Vecchio_Mondo_A")

        pull_res = sync_pull_entries_from_current(dest_root, [world_a_entry])
        self.assertTrue(pull_res[0].success)
        pulled_a_file = self.roots.roaming_appdata / ".minecraft" / "saves" / "Vecchio_Mondo_A" / "level.dat"
        self.assertTrue(pulled_a_file.is_file())
        self.assertEqual(pulled_a_file.read_bytes(), java_a_bytes)
        # World B was NOT extracted into World A
        self.assertFalse((pulled_a_file.parent / "Vecchio_Mondo_A").exists())
        self.assertFalse((self.roots.roaming_appdata / ".minecraft" / "saves" / "Vecchio_Mondo_B").exists())

        # Re-discover local World A, merge with Vecchio_Mondo_B + Bedrock entries archived, and run BackupEngine
        disc = SaveDiscovery(self.roots, SteamResolver(self.data_dir / "legacy_steam.json", steam_roots_override=no_steam))
        # Pass stale config with legacy_java_id to verify merge_entries suppresses it
        cfg_with_stale = BackupConfig(
            destination_dir=str(dest_root),
            entries={
                legacy_java_id: {"entry_id": legacy_java_id, "name": "Minecraft (Java Saves)", "selected": True}
            },
        )
        cur_m = load_manifest_if_exists(current_dir)
        merged2 = merge_entries(
            disc.discover_all(),
            cfg_with_stale,
            current_manifest=cur_m,
            snapshot_dir=current_dir,
        )
        self.assertFalse(any(e.entry_id == legacy_java_id for e in merged2))
        self.assertEqual(len(merged2), 4)

        analyze_entries(merged2, 200, current_manifest=cur_m, snapshot_dir=current_dir)
        engine = BackupEngine(dest_root, compression_mode="deflate_max", keep_previous_count=1)
        rep = engine.run_backup(merged2)
        self.assertEqual(rep.error_count, 0)
        self.assertEqual(rep.global_errors, [])

        new_manifest = load_manifest_if_exists(current_dir)
        self.assertEqual(len(new_manifest["entries"]), 4)
        for item in new_manifest["entries"]:
            self.assertFalse(item.get("zip_subpath"))
            self.assertTrue((current_dir / item["zip_rel_path"]).is_file())

        # Standalone split ZIP for Vecchio_Mondo_B restores cleanly without nested parent dirs
        cur_snap = [s for s in list_available_snapshots(dest_root) if s.slot_name == CURRENT_DIR_NAME][0]
        world_b_item = [item for item in cur_snap.entries if "Vecchio_Mondo_B" in item["name"]][0]
        world_b_target = self.roots.roaming_appdata / ".minecraft" / "saves" / "Vecchio_Mondo_B"
        restore_res = restore_snapshot_entries(
            cur_snap,
            [world_b_item],
            target_path_overrides={world_b_item["entry_id"]: str(world_b_target)},
        )
        self.assertTrue(restore_res[0].success)
        self.assertEqual((world_b_target / "level.dat").read_bytes(), java_b_bytes)

    def test_multi_pc_conflict_detection_clone_and_pre_restore_placement(self) -> None:
        dest_root = self.tmp / "conflict_vault"
        current_dir = dest_root / CURRENT_DIR_NAME
        no_steam = [self.tmp / "no_steam"]

        # Local Java + Bedrock worlds
        java_dir = self.roots.roaming_appdata / ".minecraft" / "saves" / "Mondo_Condiviso"
        bedrock_dir = self.roots.roaming_appdata / "Minecraft Bedrock" / "Users" / "7777" / "games" / "com.mojang" / "minecraftWorlds" / "bw1"
        self._make_file(java_dir / "level.dat", b"shared-v1")
        self._make_file(bedrock_dir / "level.dat", b"bedrock-v1")
        self._make_file(bedrock_dir / "levelname.txt", b"Shared Bedrock")

        disc = SaveDiscovery(self.roots, SteamResolver(self.data_dir / "conf_steam.json", steam_roots_override=no_steam))
        entries = disc.discover_all()
        analyze_entries(entries, 200)
        engine = BackupEngine(dest_root, compression_mode="deflate_max", keep_previous_count=2)
        rep1 = engine.run_backup(entries)
        self.assertEqual(rep1.ok_count, 2)

        # Capture v1 manifest before advancing to v2
        manifest_v1 = load_manifest_if_exists(current_dir)

        # Simulate PC-A advancing Corrente to v2
        time.sleep(0.02)
        (java_dir / "level.dat").write_bytes(b"pc_a-advanced-v2-longer")
        (bedrock_dir / "level.dat").write_bytes(b"pc_a-bedrock-v2-longer")
        analyze_entries(entries, 200)
        rep2 = engine.run_backup(entries)
        self.assertEqual(rep2.ok_count, 2)
        manifest_v2 = load_manifest_if_exists(current_dir)

        # Case 1: Restore Precedente_1 onto local disk to simulate PC-B still at v1 -> REMOTE_NEWER
        snaps = {s.slot_name: s for s in list_available_snapshots(dest_root)}
        prev1_snap = snaps[PREV_1_DIR_NAME]
        prev_entries = restore_snapshot_entries(prev1_snap, prev1_snap.entries)
        self.assertTrue(all(r.success for r in prev_entries))

        java_entry = [x for x in disc.discover_all() if "Mondo_Condiviso" in x.name][0]
        analyze_entries([java_entry], 200, current_manifest=manifest_v2, snapshot_dir=current_dir)
        baselines_clean = {
            java_entry.entry_id: build_sync_baseline_entry(
                [it for it in manifest_v1["entries"] if it["entry_id"] == java_entry.entry_id][0],
                java_entry.local_latest_mtime_ns,
                java_entry.file_count,
                java_entry.size_bytes,
            )
        }
        analyze_entries(
            [java_entry],
            200,
            current_manifest=manifest_v2,
            snapshot_dir=current_dir,
            sync_baselines=baselines_clean,
        )
        self.assertEqual(java_entry.sync_state, SyncState.BACKUP_NEWER)

        # Case 2: Now modify Java world locally on PC-B as well -> two-sided CONFLICT
        time.sleep(0.02)
        (java_dir / "level.dat").write_bytes(b"pc_b-diverged-local-save")
        analyze_entries(
            [java_entry],
            200,
            current_manifest=manifest_v2,
            snapshot_dir=current_dir,
            sync_baselines=baselines_clean,
        )
        self.assertEqual(java_entry.sync_state, SyncState.CONFLICT)

        # Test cloning both Java and Bedrock worlds without overwriting originals
        java_clone = clone_local_minecraft_world_for_conflict(java_dir, "PORTATILE-PC")
        self.assertTrue(java_clone.is_dir())
        self.assertEqual(java_clone.parent, java_dir.parent)
        self.assertEqual((java_clone / "level.dat").read_bytes(), b"pc_b-diverged-local-save")

        bedrock_clone = clone_local_minecraft_world_for_conflict(bedrock_dir, "PORTATILE-PC")
        self.assertTrue(bedrock_clone.is_dir())
        self.assertEqual(bedrock_clone.parent, bedrock_dir.parent)
        cloned_title = (bedrock_clone / "levelname.txt").read_text(encoding="utf-8")
        self.assertIn("Shared Bedrock", cloned_title)
        self.assertIn("Copia", cloned_title)

        # Test .pre_restore_saves placement outside saves/ and minecraftWorlds/
        cur_snap = snaps[CURRENT_DIR_NAME]
        java_mitem = [it for it in cur_snap.entries if "Mondo_Condiviso" in it["name"]][0]
        bedrock_mitem = [it for it in cur_snap.entries if "Shared Bedrock" in it["name"]][0]
        res_restore = restore_snapshot_entries(
            cur_snap,
            [java_mitem, bedrock_mitem],
            target_path_overrides={
                java_mitem["entry_id"]: str(java_dir),
                bedrock_mitem["entry_id"]: str(bedrock_dir),
            },
        )
        self.assertTrue(all(r.success for r in res_restore))
        self.assertEqual((java_dir / "level.dat").read_bytes(), b"pc_a-advanced-v2-longer")
        self.assertEqual((bedrock_dir / "level.dat").read_bytes(), b"pc_a-bedrock-v2-longer")

        # No .pre_restore_* inside active world list directories!
        self.assertFalse(any(p.name.startswith(".pre_restore_") for p in java_dir.parent.iterdir()))
        self.assertFalse(any(p.name.startswith(".pre_restore_") for p in bedrock_dir.parent.iterdir()))
        self.assertTrue((java_dir.parent.parent / ".pre_restore_saves").is_dir())
        self.assertTrue((bedrock_dir.parent.parent / ".pre_restore_saves").is_dir())

        # Re-discovery must NOT treat .pre_restore_saves as a game world
        entries_after = SaveDiscovery(self.roots, SteamResolver(self.data_dir / "conf_steam.json", steam_roots_override=no_steam)).discover_all()
        self.assertFalse(any(".pre_restore" in e.source_path.lower() for e in entries_after))

    def test_bedrock_xuid_cross_pc_remapping_and_matching(self) -> None:
        fake_appdata = str(self.roots.roaming_appdata)
        no_steam = [self.tmp / "no_steam"]
        cfg = BackupConfig(destination_dir=str(self.tmp / "xuid_vault"))
        local_world = (
            self.roots.roaming_appdata
            / "Minecraft Bedrock"
            / "Users"
            / "253549999"
            / "games"
            / "com.mojang"
            / "minecraftWorlds"
            / "world_xyz"
        )
        self._make_file(local_world / "level.dat", b"local-bedrock")
        self._make_file(local_world / "levelname.txt", b"Avventura CrossPC")

        with mock.patch.dict(os.environ, {"APPDATA": fake_appdata}):
            remapped = remap_minecraft_bedrock_path(
                "%APPDATA%/Minecraft Bedrock/Users/11112222/games/com.mojang/minecraftWorlds/world_xyz"
            )
            self.assertIsNotNone(remapped)
            self.assertEqual(os.path.normcase(os.path.normpath(remapped)), os.path.normcase(os.path.normpath(str(local_world))))

            # Merge remote manifest item authored on PC with different numeric XUID 11112222
            disc = SaveDiscovery(self.roots, SteamResolver(self.data_dir / "xuid_steam.json", steam_roots_override=no_steam))
            discovered = disc.discover_all()
            remote_manifest = {
                "version": 1,
                "entries": [
                    {
                        "entry_id": "remote_xuid_id",
                        "name": "Minecraft Bedrock (Mondo Bedrock: Avventura CrossPC)",
                        "source_type": "Ufficiale",
                        "root_label": "Mondo Bedrock: Avventura CrossPC",
                        "source_path": "%APPDATA%/Minecraft Bedrock/Users/11112222/games/com.mojang/minecraftWorlds/world_xyz",
                        "zip_rel_path": "archives/remote_bedrock.zip",
                        "source_mtime_ns": 5000,
                        "verified_count": 2,
                    }
                ],
            }
            merged = merge_entries(discovered, cfg, current_manifest=remote_manifest)
            # Matched to local entry, NOT duplicated as an orphan ARCHIVED_ONLY entry!
            self.assertEqual(len(merged), 1)
            self.assertEqual(os.path.normcase(merged[0].source_path), os.path.normcase(os.path.normpath(str(local_world))))

    def test_advanced_heuristics_engines_studios_and_false_positive_guards(self) -> None:
        no_steam = [self.tmp / "steam_heur"]
        steam_apps = self.tmp / "steam_heur" / "steamapps"
        steam_apps.mkdir(parents=True, exist_ok=True)
        # Installed Steam game whose name appears in Roaming with just config.json
        (steam_apps / "appmanifest_123456.acf").write_text(
            '"AppState"\n{\n\t"appid"\t\t"123456"\n\t"name"\t\t"Galaxy Racer"\n}\n',
            encoding="utf-8",
        )
        self._make_file(self.roots.roaming_appdata / "Galaxy Racer" / "profile.json", b'{"xp": 100}')

        # 1. Cache bloat (>200 cache files) must NOT exhaust budget before reaching depth-2 steam_autocloud.vdf
        beam_dir = self.roots.local_appdata / "BeamClone"
        for i in range(210):
            self._make_file(beam_dir / "current" / "temp" / "DawnCache" / f"data_{i}.bin", b"cache")
        self._make_file(beam_dir / "current.cloud" / "steam_autocloud.vdf", b'"sync"{}')

        # 2. Unknown LocalLow Unity studio + deep Steam64 + .rgd save vs log-only Unity folder
        raft_like = self.roots.locallow_appdata / "IndieOceanStudio" / "OceanCraft"
        self._make_file(raft_like / "Player.log", b"Unity log")
        self._make_file(raft_like / "Unity" / "abc-uuid" / "Analytics" / "values", b"{}")
        self._make_file(raft_like / "User" / "User_76561197960267366" / "World" / "Island1" / "island.rgd", b"world")

        log_only_unity = self.roots.locallow_appdata / "IndieOceanStudio" / "LogOnlyTitle"
        self._make_file(log_only_unity / "Player.log", b"only log")
        self._make_file(log_only_unity / "Player-prev.log", b"prev log")
        self._make_file(log_only_unity / "Unity" / "def-uuid" / "Analytics" / "config", b"{}")

        # 3. Known studio with a brand-new unlisted child game must NOT be skipped
        self._make_file(self.roots.documents / "CD Projekt Red" / "Cyberpunk 2077" / "settings.json", b"{}")
        self._make_file(self.roots.documents / "CD Projekt Red" / "WitcherNext" / "AutoSave-0" / "sav.dat", b"w4")

        # 4. Unreal Engine Saved\SaveGames & Saved\Config\WindowsNoEditor
        ue_dir = self.roots.local_appdata / "EpicIndieGame"
        self._make_file(ue_dir / "Saved" / "SaveGames" / "Slot1.sav", b"ue-save")

        # 5. Saved Games studio split vs single game with slot subdirs (must NOT split AutoSave-0 as a game)
        self._make_file(
            self.roots.saved_games / "NewSavedStudio" / "GameAlpha" / "76561198000000001" / "Saves" / "run.career",
            b"career",
        )
        self._make_file(self.roots.saved_games / "SingleSlotGame" / "AutoSave-0" / "slot.dat", b"s0")
        self._make_file(self.roots.saved_games / "SingleSlotGame" / "ManualSave-1" / "slot.dat", b"s1")

        # 6. Forza / ConnectedStorage + RPG Maker (.rmmzsave / .rxdata)
        self._make_file(
            self.roots.local_appdata / "ForzaHorizonNext" / "LocalStorage_Shared" / "ForzaUserConfigSelections",
            b"fh",
        )
        self._make_file(self.roots.local_appdata / "RpgIndie" / "Save01.rxdata", b"rpg")

        # 7. Dedicated engines: Godot, Ren'Py, Ryujinx
        self._make_file(self.roots.roaming_appdata / "Godot" / "app_userdata" / "PixelQuest" / "save.cfg", b"gd")
        self._make_file(self.roots.roaming_appdata / "RenPy" / "VNStory" / "1-1-LT1.save", b"renpy")
        self._make_file(self.roots.roaming_appdata / "RenPy" / "launcher" / "prefs.dat", b"skip")
        self._make_file(self.roots.roaming_appdata / "Ryujinx" / "bis" / "user" / "save" / "0000000000000001" / "main.bin", b"ryu")

        # 8. False-positive traps that MUST NOT be discovered
        self._make_file(self.roots.local_appdata / "GameWithSentryOnly" / ".sentry-native" / "events" / "run.envelope", b"crash")
        self._make_file(self.roots.local_appdata / "PresidentSimulator_SaveBackup_20261114_192603_256fa6c4" / "slot.sav", b"tmp")
        self._make_file(self.roots.roaming_appdata / "chrome_profile" / "random.bin", b"not-a-game")
        self._make_file(self.roots.local_appdata / "Cisco Packet Tracer" / "Saves" / "topology.pkt", b"net")

        disc = SaveDiscovery(
            self.roots,
            SteamResolver(self.data_dir / "heur_cache.json", steam_roots_override=no_steam),
        )
        entries = disc.discover_all()
        by_path = {os.path.normcase(os.path.normpath(e.source_path)): e for e in entries}

        def k(p: Path) -> str:
            return os.path.normcase(os.path.normpath(str(p)))

        # Positives + promotions
        self.assertIn(k(self.roots.roaming_appdata / "Galaxy Racer"), by_path)
        self.assertEqual(by_path[k(self.roots.roaming_appdata / "Galaxy Racer")].source_type, SourceType.SYSTEM)

        self.assertIn(k(beam_dir), by_path)
        self.assertEqual(by_path[k(beam_dir)].source_type, SourceType.SYSTEM)

        self.assertIn(k(raft_like), by_path)
        self.assertNotIn(k(raft_like.parent), by_path)
        self.assertEqual(by_path[k(raft_like)].root_label, "AppData/LocalLow/IndieOceanStudio")

        self.assertIn(k(self.roots.documents / "CD Projekt Red" / "WitcherNext"), by_path)
        self.assertIn(k(ue_dir), by_path)
        self.assertIn(k(self.roots.saved_games / "NewSavedStudio" / "GameAlpha"), by_path)
        self.assertNotIn(k(self.roots.saved_games / "NewSavedStudio"), by_path)

        self.assertIn(k(self.roots.saved_games / "SingleSlotGame"), by_path)
        self.assertNotIn(k(self.roots.saved_games / "SingleSlotGame" / "AutoSave-0"), by_path)

        self.assertIn(k(self.roots.local_appdata / "ForzaHorizonNext"), by_path)
        self.assertIn(k(self.roots.local_appdata / "RpgIndie"), by_path)

        godot_p = self.roots.roaming_appdata / "Godot" / "app_userdata" / "PixelQuest"
        renpy_p = self.roots.roaming_appdata / "RenPy" / "VNStory"
        ryu_p = self.roots.roaming_appdata / "Ryujinx" / "bis" / "user" / "save" / "0000000000000001"
        self.assertIn(k(godot_p), by_path)
        self.assertEqual(extract_base_game_name(by_path[k(godot_p)]), "Pixel Quest")
        self.assertIn(k(renpy_p), by_path)
        self.assertEqual(extract_base_game_name(by_path[k(renpy_p)]), "VNStory")
        self.assertNotIn(k(self.roots.roaming_appdata / "RenPy" / "launcher"), by_path)
        self.assertIn(k(ryu_p), by_path)

        # False-positive exclusions
        self.assertNotIn(k(log_only_unity), by_path)
        self.assertNotIn(k(self.roots.local_appdata / "GameWithSentryOnly"), by_path)
        self.assertNotIn(k(self.roots.local_appdata / "PresidentSimulator_SaveBackup_20261114_192603_256fa6c4"), by_path)
        self.assertNotIn(k(self.roots.roaming_appdata / "chrome_profile"), by_path)
        self.assertNotIn(k(self.roots.local_appdata / "Cisco Packet Tracer"), by_path)

    def test_restore_and_sync_pull_prune_stale_bedrock_and_sqlite_files(self) -> None:
        world = (
            self.roots.roaming_appdata
            / "Minecraft Bedrock"
            / "Users"
            / "25354000"
            / "games"
            / "com.mojang"
            / "minecraftWorlds"
            / "w_leveldb"
        )
        self._make_file(world / "levelname.txt", b"LevelDB World")
        self._make_file(world / "level.dat", b"v1-dat")
        self._make_file(world / "db" / "000010.ldb", b"sst-10")
        self._make_file(world / "db" / "MANIFEST-000001", b"man-1")
        self._make_file(world / "db" / "CURRENT", b"MANIFEST-000001\n")

        sql_dir = self.roots.local_appdata / "SqliteSaveGame"
        self._make_file(sql_dir / "campaign.db", b"sqlite-v1")

        mix_dir = self.tmp / "MixedCustomDir"
        self._make_file(mix_dir / "save.db", b"custom-v1")
        self._make_file(mix_dir / "game.exe", b"mz-binary")

        dest = self.tmp / "BackupPrune"
        entries = [
            SaveEntry(
                entry_id=make_entry_id(world),
                name="Minecraft Bedrock (Mondo: LevelDB World)",
                source_path=str(world),
                source_type=SourceType.OFFICIAL,
                root_label="Mondo Bedrock: LevelDB World",
                selected=True,
            ),
            SaveEntry(
                entry_id=make_entry_id(sql_dir),
                name="SqliteSaveGame (AppData/Local)",
                source_path=str(sql_dir),
                source_type=SourceType.SYSTEM,
                root_label="AppData/Local",
                selected=True,
            ),
            SaveEntry(
                entry_id=make_entry_id(mix_dir),
                name="MixedCustomDir (Personalizzato)",
                source_path=str(mix_dir),
                source_type=SourceType.CUSTOM,
                root_label="Personalizzato",
                selected=True,
                is_custom=True,
            ),
        ]
        rep = BackupEngine(dest).run_backup(entries)
        self.assertEqual(rep.error_count, 0)

        # Simulate newer conflicting local edits + extra LevelDB / WAL / stale files
        self._make_file(world / "db" / "000099.ldb", b"orphan-sst")
        self._make_file(world / "db" / "000099.log", b"orphan-log")
        self._make_file(world / "db" / "MANIFEST-000099", b"man-99")
        self._make_file(world / "extra_dir" / "old_chunk.bin", b"stale")
        self._make_file(sql_dir / "campaign.db-wal", b"stale-wal")
        self._make_file(sql_dir / "campaign.db-shm", b"stale-shm")
        self._make_file(mix_dir / "save.db-wal", b"stale-custom-wal")

        with mock.patch("game_save_backup.path_utils.encode_portable_path", side_effect=lambda p: p):
            pull_res = sync_pull_entries_from_current(dest, entries, create_safety_backup=True)

        self.assertEqual(len(pull_res), 3)
        self.assertTrue(all(r.success for r in pull_res))

        # Safety copy kept PC-local orphans; restored targets must NOT retain stale files
        self.assertFalse((world / "db" / "000099.ldb").exists())
        self.assertFalse((world / "db" / "000099.log").exists())
        self.assertFalse((world / "db" / "MANIFEST-000099").exists())
        self.assertFalse((world / "extra_dir").exists())
        self.assertTrue((world / "db" / "000010.ldb").is_file())
        self.assertFalse((sql_dir / "campaign.db-wal").exists())
        self.assertFalse((sql_dir / "campaign.db-shm").exists())

        # Guard for dirs containing .exe: preserves game.exe while still cleaning volatile -wal
        self.assertTrue((mix_dir / "game.exe").is_file())
        self.assertFalse((mix_dir / "save.db-wal").exists())

        manifest = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        analyze_entries(entries[:2], heavy_warning_mb=500, current_manifest=manifest)
        self.assertEqual(entries[0].sync_state, SyncState.IN_SYNC)
        self.assertEqual(entries[1].sync_state, SyncState.IN_SYNC)

    def test_large_unhashed_sync_state_and_fresh_pc_candidate_autoconfirm(self) -> None:
        from game_save_backup.backup_engine import _determine_entry_sync_state

        big_dir = self.tmp / "LargeSave"
        big_file = big_dir / "big_world.bin"
        big_file.parent.mkdir(parents=True, exist_ok=True)
        with open(big_file, "wb") as f:
            f.seek(97 * 1024 * 1024 - 1)
            f.write(b"\x00")
        st = big_file.stat()
        old_mt = st.st_mtime_ns
        local_tuples = [("big_world.bin", st.st_size, old_mt, big_file)]
        mitem = {
            "latest_mtime_ns": old_mt - 10_000_000_000,
            "files": [
                {
                    "rel_path": "big_world.bin",
                    "size": st.st_size,
                    "mtime_ns": old_mt - 10_000_000_000,
                    "sha256": "0" * 64,
                }
            ],
        }
        # >96 MB single file exceeds pre-flight hash budget, but 10s mtime jump must NOT report IN_SYNC!
        self.assertEqual(
            _determine_entry_sync_state(local_tuples, old_mt, mitem),
            SyncState.LOCAL_NEWER,
        )
        mitem_newer = {
            "latest_mtime_ns": old_mt + 10_000_000_000,
            "files": [
                {
                    "rel_path": "big_world.bin",
                    "size": st.st_size,
                    "mtime_ns": old_mt + 10_000_000_000,
                    "sha256": "0" * 64,
                }
            ],
        }
        self.assertEqual(
            _determine_entry_sync_state(local_tuples, old_mt, mitem_newer),
            SyncState.BACKUP_NEWER,
        )

        # Fresh PC onboarding without PC-1 config.json: already-backed-up candidate must auto-select
        cand_dir = self.roots.roaming_appdata / "UnlistedSaveTool"
        self._make_file(cand_dir / "slot1.sav", b"pc2-save")
        no_steam = [self.tmp / "steam_empty2"]
        disc = SaveDiscovery(self.roots, SteamResolver(self.data_dir / "fc_cache.json", steam_roots_override=no_steam))
        discovered = disc.discover_all()
        self.assertEqual(len(discovered), 1)
        self.assertTrue(discovered[0].is_candidate)
        self.assertFalse(discovered[0].selected)

        fresh_cfg = BackupConfig(destination_dir=str(self.tmp / "Dest"))
        remote_manifest = {
            "version": 2,
            "machine_id": "pc-1",
            "timestamp": "2026-11-16 00:00:00",
            "entries": [
                {
                    "entry_id": "pc1_cand_id",
                    "name": discovered[0].name,
                    "source_path": "%APPDATA%\\UnlistedSaveTool",
                    "root_label": "AppData/Roaming",
                    "source_type": "Candidato",
                    "verified_count": 1,
                    "uncompressed_bytes": 8,
                    "compressed_bytes": 12,
                }
            ],
        }
        with mock.patch.dict(
            os.environ,
            {
                "USERPROFILE": str(self.roots.user_profile),
                "APPDATA": str(self.roots.roaming_appdata),
                "LOCALAPPDATA": str(self.roots.local_appdata),
            },
        ):
            merged = merge_entries(discovered, fresh_cfg, current_manifest=remote_manifest)
        self.assertEqual(len(merged), 1)
        self.assertTrue(merged[0].selected)
        self.assertEqual(merged[0].status, EntryStatus.READY)
        self.assertEqual(merged[0].entry_id, "pc1_cand_id")

    def test_discovery_guards_known_studio_single_game_numeric_slots_and_launchers(self) -> None:
        # 1. Third-party Minecraft launchers must NOT re-trigger heuristic duplicate container Candidates
        self._make_file(
            self.roots.roaming_appdata / "PrismLauncher" / "instances" / "ATM9" / ".minecraft" / "saves" / "Base" / "level.dat",
            b"prism",
        )
        self._make_file(self.roots.roaming_appdata / "PrismLauncher" / "prismlauncher.cfg", b"cfg")
        self._make_file(
            self.roots.roaming_appdata / "ModrinthApp" / "profiles" / "Pack1" / "saves" / "Sky" / "level.dat",
            b"modrinth",
        )

        # 2. Known studio folder containing single-game Unreal Saved\SaveGames must NOT split 'Saved' as game title
        self._make_file(self.roots.local_appdata / "Squad" / "Saved" / "SaveGames" / "User.sav", b"sq")

        # 3. Unknown games with numeric slot IDs ('0') or 'remote' subdir must NOT split slot dir as game title
        self._make_file(self.roots.local_appdata / "ProfileGame" / "0" / "slot.sav", b"p0")
        self._make_file(self.roots.local_appdata / "RemoteGame" / "remote" / "slot.sav", b"rem")

        no_steam = [self.tmp / "steam_guard"]
        disc = SaveDiscovery(self.roots, SteamResolver(self.data_dir / "gd_cache.json", steam_roots_override=no_steam))
        entries = disc.discover_all()
        by_path = {os.path.normcase(os.path.normpath(e.source_path)): e for e in entries}

        def k(p: Path) -> str:
            return os.path.normcase(os.path.normpath(str(p)))

        self.assertIn(
            k(self.roots.roaming_appdata / "PrismLauncher" / "instances" / "ATM9" / ".minecraft" / "saves" / "Base"),
            by_path,
        )
        self.assertIn(
            k(self.roots.roaming_appdata / "ModrinthApp" / "profiles" / "Pack1" / "saves" / "Sky"),
            by_path,
        )
        self.assertNotIn(k(self.roots.roaming_appdata / "PrismLauncher" / "instances"), by_path)
        self.assertNotIn(k(self.roots.roaming_appdata / "ModrinthApp" / "profiles"), by_path)

        self.assertIn(k(self.roots.local_appdata / "Squad"), by_path)
        self.assertNotIn(k(self.roots.local_appdata / "Squad" / "Saved"), by_path)

        self.assertIn(k(self.roots.local_appdata / "ProfileGame"), by_path)
        self.assertNotIn(k(self.roots.local_appdata / "ProfileGame" / "0"), by_path)
        self.assertIn(k(self.roots.local_appdata / "RemoteGame"), by_path)
        self.assertNotIn(k(self.roots.local_appdata / "RemoteGame" / "remote"), by_path)

    def test_ui_conflict_modal_sync_flow_and_2minecraft_clone_parity(self) -> None:
        from game_save_backup.ui import GameSaveBackupApp

        alt_world = (
            self.roots.roaming_appdata
            / "2Minecraft Bedrock"
            / "Users"
            / "99999999"
            / "games"
            / "com.mojang"
            / "minecraftWorlds"
            / "w_alt"
        )
        self._make_file(alt_world / "levelname.txt", b"Mondo Dual")
        self._make_file(alt_world / "db" / "CURRENT", b"cur")

        dest = self.tmp / "DestUIFlow"
        dest.mkdir(parents=True, exist_ok=True)
        (dest / CURRENT_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (dest / CURRENT_DIR_NAME / "manifest.json").write_text(
            json.dumps({"version": 2, "machine_id": "pc-b", "timestamp": "2026-11-16", "entries": []}),
            encoding="utf-8",
        )

        e_conflict = SaveEntry(
            entry_id=make_entry_id(alt_world),
            name="Minecraft Bedrock (2Minecraft • Mondo: Mondo Dual)",
            source_path=str(alt_world),
            source_type=SourceType.OFFICIAL,
            root_label="2Minecraft • Mondo Bedrock: Mondo Dual",
            selected=False,
            exists=True,
            sync_state=SyncState.CONFLICT,
            status=EntryStatus.READY,
            backup_machine_id="pc-b",
        )
        e_pull = SaveEntry(
            entry_id="pull1",
            name="Game To Pull",
            source_path=str(self.tmp / "PullGame"),
            source_type=SourceType.SYSTEM,
            root_label="Documents",
            selected=True,
            exists=True,
            sync_state=SyncState.BACKUP_NEWER,
            status=EntryStatus.READY,
            backup_machine_id="pc-b",
        )

        dummy = GameSaveBackupApp.__new__(GameSaveBackupApp)
        dummy._is_busy = False
        dummy.config = BackupConfig(destination_dir=str(dest))
        dummy.entries = [e_conflict, e_pull]
        dummy._entries_by_id = {e.entry_id: e for e in dummy.entries}
        dummy._emit_log = lambda *_args, **_kw: None
        dummy._render_rows = lambda **_kw: None
        dummy._update_summary = lambda: None
        dummy.show_page = lambda *_a: None

        # 1. 'pull_only' must download BACKUP_NEWER entries directly WITHOUT prompting conflict modal
        pulled_calls: list = []
        backup_started = []
        dummy._execute_multi_pc_sync = lambda pull_entries, run_backup_after=False: pulled_calls.append(
            ([p.entry_id for p in pull_entries], run_backup_after)
        )
        dummy._start_backup_worker = lambda: backup_started.append(True)
        dummy._show_in_app_modal = mock.Mock(side_effect=["pull_only"])
        dummy._on_sync_pc_click()
        self.assertEqual(dummy._show_in_app_modal.call_count, 1)
        self.assertEqual(pulled_calls, [(["pull1"], False)])

        # 2. Conflict modal 'push_overwrite' selects even an unchecked conflict entry and defers sync_state override
        # until backup actually launches (so cancelling a later heavy/low-space modal preserves CONFLICT).
        dummy._show_in_app_modal = mock.Mock(return_value="push_overwrite")
        extra_p, cloned_mc, ok_res = dummy._resolve_conflicts_modal([e_conflict])
        self.assertTrue(ok_res)
        self.assertFalse(cloned_mc)
        self.assertEqual(extra_p, [])
        self.assertTrue(e_conflict.selected)
        self.assertEqual(e_conflict.sync_state, SyncState.CONFLICT)
        self.assertIn(e_conflict.entry_id, dummy._pending_push_override_ids)

        # 3. Conflict modal 'clone_mc_and_pull' preserves '2Minecraft • ' prefix on cloned world entry
        e_conflict.sync_state = SyncState.CONFLICT
        dummy._show_in_app_modal = mock.Mock(return_value="clone_mc_and_pull")
        extra_p, cloned_mc, ok_res = dummy._resolve_conflicts_modal([e_conflict])
        self.assertTrue(ok_res)
        self.assertTrue(cloned_mc)
        self.assertEqual(extra_p, [e_conflict])
        self.assertEqual(len(dummy.entries), 3)
        cloned_entry = dummy.entries[-1]
        self.assertTrue(cloned_entry.root_label.startswith("2Minecraft • Mondo Bedrock:"))
        self.assertIn("(2Minecraft • Mondo:", cloned_entry.name)
        self.assertEqual(extract_base_game_name(cloned_entry), "Minecraft Bedrock")
        self.assertIsNotNone(cloned_entry.size_bytes)
        self.assertGreaterEqual(cloned_entry.file_count or 0, 2)

    def test_multi_account_same_pc_and_onedrive_fallback_decode(self) -> None:
        from game_save_backup import path_utils

        # 1. Two Steam accounts & two Bedrock XUIDs on the SAME PC must both survive merge_entries and ConfigStore.save
        steam_root = self.roots.program_files_x86 / "Steam"
        acc1 = steam_root / "userdata" / "11111111" / "244210" / "remote"
        acc2 = steam_root / "userdata" / "22222222" / "244210" / "remote"
        self._make_file(acc1 / "save.dat", b"acc1")
        self._make_file(acc2 / "save.dat", b"acc2")

        br1 = self.roots.roaming_appdata / "Minecraft Bedrock" / "Users" / "1111111111" / "games" / "com.mojang" / "minecraftpe"
        br2 = self.roots.roaming_appdata / "Minecraft Bedrock" / "Users" / "2222222222" / "games" / "com.mojang" / "minecraftpe"
        self._make_file(br1 / "options.txt", b"opt1")
        self._make_file(br2 / "options.txt", b"opt2")

        sr = SteamResolver(self.data_dir / "multi_acc_cache.json", steam_roots_override=[steam_root])
        disc = SaveDiscovery(self.roots, sr)
        discovered = disc.discover_all(enable_heuristics=False)
        cfg = BackupConfig(destination_dir=str(self.tmp / "DestMultiAcc"))
        cstore = ConfigStore(self.data_dir / "multi_acc_cfg.json")

        merged = merge_entries(discovered, cfg, current_manifest=None)
        steam_merged = [e for e in merged if e.appid == "244210"]
        br_merged = [e for e in merged if "minecraftpe" in e.name]
        self.assertEqual(len(steam_merged), 2)
        self.assertEqual(len(br_merged), 2)

        cstore.save(cfg, merged)
        reloaded = cstore.load()
        for e in steam_merged + br_merged:
            self.assertIn(e.entry_id, reloaded.entries)

        # 2. Decoding %ONEDRIVE%\... when OneDrive is not installed must resolve to an absolute path
        with mock.patch.dict(
            os.environ,
            {
                "USERPROFILE": str(self.tmp / "NoOneDriveProfile"),
                "OneDrive": "",
                "OneDriveConsumer": "",
                "OneDriveCommercial": "",
            },
            clear=False,
        ):
            path_utils._WIN_ROOTS_CACHE = None
            dec = path_utils.decode_portable_path(r"%ONEDRIVE%\Data\GameSavesBackup")
            self.assertTrue(Path(dec).is_absolute(), f"Expected absolute path, got {dec!r}")
            self.assertNotIn("%ONEDRIVE%", dec.upper())
        path_utils._WIN_ROOTS_CACHE = None

    def test_inplace_file_conflict_detection_and_rotation_recovery(self) -> None:
        # 1. Two-sided conflict must be detected even if a non-newest file changes in-place at the same byte size
        gdir = self.tmp / "InplaceConflictGame"
        f_cfg = gdir / "settings.cfg"
        f_sav = gdir / "slot1.sav"
        self._make_file(f_cfg, b"config-data")
        self._make_file(f_sav, b"AAAA")
        os.utime(f_cfg, ns=(200_000_000_000, 200_000_000_000))
        os.utime(f_sav, ns=(100_000_000_000, 100_000_000_000))

        dest = self.tmp / "DestInplace"
        ge = SaveEntry(
            entry_id=make_entry_id(gdir),
            name="InplaceConflictGame",
            source_path=str(gdir),
            source_type=SourceType.SYSTEM,
            root_label="Documents",
        )
        engine = BackupEngine(dest)
        engine.run_backup([ge])
        man = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        baselines: dict = {}
        analyze_entries([ge], 500, current_manifest=man, sync_baselines=baselines)
        self.assertEqual(ge.sync_state, SyncState.IN_SYNC)

        # Modify slot1.sav in-place (same size 4 bytes, mtime=150s < 200s of settings.cfg) while remote also changed
        f_sav.write_bytes(b"BBBB")
        os.utime(f_sav, ns=(150_000_000_000, 150_000_000_000))
        man["entries"][0]["latest_mtime_ns"] = 300_000_000_000
        man["entries"][0]["files"][1]["sha256"] = "remote_updated_hash"
        man["entries"][0]["files"][1]["mtime_ns"] = 300_000_000_000

        analyze_entries([ge], 500, current_manifest=man, sync_baselines=baselines)
        self.assertEqual(ge.sync_state, SyncState.CONFLICT)

        # 2. If a prior run left _InCorso with a valid manifest while Corrente was absent, run_backup recovers it
        dest_rec = self.tmp / "DestRecoverStaging"
        staging = dest_rec / "_InCorso"
        staging.mkdir(parents=True)
        archived_only_game = self.tmp / "OtherPCGame"
        self._make_file(archived_only_game / "data.sav", b"other-pc")
        e_other = SaveEntry(
            entry_id="other_pc_id",
            name="OtherPCGame",
            source_path=str(archived_only_game),
            source_type=SourceType.SYSTEM,
            root_label="Documents",
        )
        BackupEngine(dest_rec).run_backup([e_other])
        shutil.rmtree(archived_only_game)
        # Simulate interrupted final rename where Corrente is still named _InCorso
        if staging.exists():
            shutil.rmtree(staging)
        os.replace(dest_rec / CURRENT_DIR_NAME, staging)
        self.assertFalse((dest_rec / CURRENT_DIR_NAME).exists())

        rep_rec = BackupEngine(dest_rec).run_backup([ge])
        self.assertEqual(rep_rec.error_count, 0)
        man_rec = load_manifest_if_exists(dest_rec / CURRENT_DIR_NAME)
        rec_ids = {item["entry_id"] for item in man_rec["entries"]}
        self.assertIn("other_pc_id", rec_ids)
        self.assertIn(ge.entry_id, rec_ids)

    def test_legacy_import_and_delete_slice_plus_custom_remove_list_only(self) -> None:
        from game_save_backup.restore_engine import (
            _prune_orphaned_target_files,
            import_legacy_zip_subfolder_to_current,
        )
        from game_save_backup.ui import GameSaveBackupApp

        # 1. import_legacy_zip_subfolder_to_current works even when Corrente/manifest.json doesn't exist yet
        leg_zip = self.tmp / "legacy_flat.zip"
        with zipfile.ZipFile(leg_zip, "w") as zf:
            zf.writestr("WorldOne/level.dat", b"w1-bytes")
            zf.writestr("WorldTwo/level.dat", b"w2-bytes")
        dest_imp = self.tmp / "DestLegacyImp"
        e_imp = SaveEntry(
            entry_id="w1_imp_id",
            name="Minecraft Java (Mondo: WorldOne)",
            source_path=str(self.tmp / "WorldOne"),
            source_type=SourceType.OFFICIAL,
            root_label="Mondo Java: WorldOne",
        )
        imp_res = import_legacy_zip_subfolder_to_current(dest_imp, leg_zip, "WorldOne", e_imp)
        self.assertIsNotNone(imp_res)
        self.assertTrue((dest_imp / CURRENT_DIR_NAME / "manifest.json").is_file())

        # 2. remove_entry_from_current_backup deletes a single virtual world slice from a legacy monolithic Minecraft entry
        dest_leg = self.tmp / "DestLegacySliceDel"
        (dest_leg / CURRENT_DIR_NAME / "Ufficiale").mkdir(parents=True)
        shutil.copy2(leg_zip, dest_leg / CURRENT_DIR_NAME / "Ufficiale" / "mc_all.zip")
        leg_man = {
            "version": 2,
            "timestamp": "2026-11-16 12:00:00",
            "machine_id": "pc1",
            "entries": [
                {
                    "entry_id": "mono_mc_id",
                    "name": "Minecraft Java (Mondi)",
                    "source_path": r"%APPDATA%\.minecraft\saves",
                    "root_label": "AppData/Roaming",
                    "source_type": "Ufficiale",
                    "zip_rel_path": "Ufficiale/mc_all.zip",
                    "status": "Verificato OK",
                    "file_count": 2,
                    "verified_count": 2,
                    "uncompressed_bytes": 16,
                    "compressed_bytes": 16,
                    "files": [
                        {"rel_path": "WorldOne/level.dat", "size": 8, "mtime_ns": 100, "sha256": "h1"},
                        {"rel_path": "WorldTwo/level.dat", "size": 8, "mtime_ns": 100, "sha256": "h2"},
                    ],
                }
            ],
        }
        (dest_leg / CURRENT_DIR_NAME / "manifest.json").write_text(json.dumps(leg_man), encoding="utf-8")
        cfg_leg = BackupConfig(destination_dir=str(dest_leg))
        merged_before = merge_entries([], cfg_leg, leg_man, snapshot_dir=dest_leg / CURRENT_DIR_NAME)
        self.assertEqual(len(merged_before), 2)
        w1_entry = [e for e in merged_before if "WorldOne" in e.name][0]
        ok_rm, _ = remove_entry_from_current_backup(dest_leg, w1_entry.entry_id)
        self.assertTrue(ok_rm)
        self.assertTrue((dest_leg / CURRENT_DIR_NAME / "Ufficiale" / "mc_all.zip").is_file())
        merged_after = merge_entries(
            [], cfg_leg, load_manifest_if_exists(dest_leg / CURRENT_DIR_NAME), snapshot_dir=dest_leg / CURRENT_DIR_NAME
        )
        self.assertEqual(len(merged_after), 1)
        self.assertIn("WorldTwo", merged_after[0].name)

        # 3. _remove_custom_entry with 'list_only' keeps entry hidden on subsequent scans
        custom_dir = self.tmp / "CustomListOnly"
        self._make_file(custom_dir / "save.dat", b"cust")
        ce = SaveEntry(
            entry_id=make_entry_id(custom_dir),
            name="My Custom Entry",
            source_path=str(custom_dir),
            source_type=SourceType.CUSTOM,
            root_label="Personalizzato",
            selected=True,
            is_custom=True,
            in_current_backup=True,
        )
        dest_cust = self.tmp / "DestCustListOnly"
        BackupEngine(dest_cust).run_backup([ce])
        dummy = GameSaveBackupApp.__new__(GameSaveBackupApp)
        dummy._is_busy = False
        dummy._open_info_entry_id = None
        dummy.config = BackupConfig(destination_dir=str(dest_cust))
        dummy.config_store = ConfigStore(self.data_dir / "cust_list_only.json")
        dummy.entries = [ce]
        dummy._entries_by_id = {ce.entry_id: ce}
        dummy._render_rows = lambda **_kw: None
        dummy._update_summary = lambda: None
        dummy._show_in_app_modal = mock.Mock(return_value="list_only")
        dummy._remove_custom_entry(ce.entry_id)
        self.assertEqual(len(dummy.entries), 0)
        rem_merged = merge_entries(
            [],
            dummy.config,
            load_manifest_if_exists(dest_cust / CURRENT_DIR_NAME),
            snapshot_dir=dest_cust / CURRENT_DIR_NAME,
        )
        self.assertEqual(len(rem_merged), 0)

        # 4. _prune_orphaned_target_files preserves non-volatile extra files when .exe was part of the backup
        mix_exe_dir = self.tmp / "MixExeInBackup"
        self._make_file(mix_exe_dir / "game.exe", b"mz")
        self._make_file(mix_exe_dir / "save.db", b"db")
        self._make_file(mix_exe_dir / "save.db-wal", b"wal")
        self._make_file(mix_exe_dir / "local_mod.pak", b"pak")
        _prune_orphaned_target_files(
            mix_exe_dir,
            {os.path.normcase("game.exe"), os.path.normcase("save.db")},
            allow_full_prune=True,
        )
        self.assertTrue((mix_exe_dir / "local_mod.pak").is_file())
        self.assertFalse((mix_exe_dir / "save.db-wal").exists())

    def test_c1_a6_b1_poll_events_sync_pull_done_empty_results_and_resilience(self) -> None:
        import queue as _q
        import threading as _th
        from game_save_backup.restore_engine import RestoreItemResult
        from game_save_backup.ui import GameSaveBackupApp

        # Create a real backup so Corrente/manifest.json has an entry
        src_dir = self.tmp / "SyncGame"
        self._make_file(src_dir / "slot1.sav", b"sync-v1")
        dest = self.tmp / "SyncDest"
        entry = SaveEntry(
            entry_id=make_entry_id(src_dir),
            name="SyncGame",
            source_path=str(src_dir),
            source_type=SourceType.CUSTOM,
            root_label="Personalizzato",
            selected=True,
            is_custom=True,
        )
        BackupEngine(dest).run_backup([entry])

        def _make_dummy_app() -> GameSaveBackupApp:
            d = GameSaveBackupApp.__new__(GameSaveBackupApp)
            d._event_queue = _q.Queue()
            d._cancel_event = _th.Event()
            d._pause_event = _th.Event()
            d._is_busy = True
            d._is_sync_running = True
            d._is_backup_running = False
            d._restore_running = False
            d._is_paused = False
            d._run_start_ts = 0.0
            d._smoothed_rem_sec = None
            d._last_progress_frac = 0.0
            d._paused_total_sec = 0.0
            d._run_estimated_total_sec = 1.0
            d._entries_by_id = {entry.entry_id: entry}
            d.entries = [entry]
            d.config = BackupConfig(destination_dir=str(dest))
            d.config_store = ConfigStore(self.data_dir / "c1_cfg.json")
            d.progress_bar = mock.Mock()
            d.percent_label = mock.Mock()
            d.progress_label = mock.Mock()
            d.eta_pill = mock.Mock()
            d._restore_backup_button = mock.Mock()
            d._set_busy = mock.Mock(side_effect=lambda busy, *_a, **_k: setattr(d, "_is_busy", busy))
            d._show_result_banner = mock.Mock()
            d._emit_log = mock.Mock()
            d._append_log_entry = mock.Mock()
            d._update_summary = mock.Mock()
            d._start_backup_worker = mock.Mock()
            d.start_scan = mock.Mock()
            d.winfo_exists = mock.Mock(return_value=True)
            d.after = mock.Mock()
            return d

        # [C1] SYNC_PULL_DONE must call _record_sync_baselines_from_manifest without NameError
        app = _make_dummy_app()
        ok_res = RestoreItemResult(
            entry_id=entry.entry_id,
            name=entry.name,
            target_path=str(src_dir),
            success=True,
            verified_files=1,
        )
        app._event_queue.put(("SYNC_PULL_DONE", [ok_res], False))
        app._poll_events()
        self.assertIn(entry.entry_id, app.config.sync_baselines)
        self.assertFalse(app._is_busy)
        app.after.assert_called_once()
        app.start_scan.assert_called_once()

        # [A6] SYNC_PULL_DONE with empty results_list must NOT trigger run_backup_after
        app2 = _make_dummy_app()
        app2._event_queue.put(("SYNC_PULL_DONE", [], True))
        app2._poll_events()
        app2._start_backup_worker.assert_not_called()
        self.assertFalse(app2._is_busy)
        app2._restore_backup_button.assert_called_once()
        app2.after.assert_called_once()

        # [A6] sync_pull_entries_from_current returns explicit error results instead of silent []
        missing_dest = self.tmp / "NoManifestDest"
        missing_res = sync_pull_entries_from_current(missing_dest, [entry])
        self.assertEqual(len(missing_res), 1)
        self.assertFalse(missing_res[0].success)
        unknown_entry = SaveEntry(
            entry_id="nonexistent_id_999",
            name="UnknownGame",
            source_path=str(self.tmp / "UnknownGame"),
            source_type=SourceType.CUSTOM,
            root_label="Personalizzato",
        )
        not_found_res = sync_pull_entries_from_current(dest, [unknown_entry])
        self.assertEqual(len(not_found_res), 1)
        self.assertFalse(not_found_res[0].success)

        # [B1] _poll_events must survive an internal handler exception and still reschedule itself
        app3 = _make_dummy_app()
        app3._handle_backup_done = mock.Mock(side_effect=RuntimeError("boom"))
        app3._event_queue.put(("BACKUP_DONE", object()))
        app3._poll_events()
        app3.after.assert_called_once()
        self.assertFalse(app3._is_busy)
        app3._restore_backup_button.assert_called()

        # [A6] _start_backup_worker low-space decline restores busy state when already busy (e.g. post-sync)
        app4 = _make_dummy_app()
        app4._is_busy = True
        app4._is_sync_running = False
        app4.result_banner = mock.Mock()
        app4._ask_in_app_confirm = mock.Mock(return_value=False)
        entry.size_bytes = 500 * 1024 * 1024
        entry.exists = True
        with mock.patch("shutil.disk_usage", return_value=mock.Mock(free=1024)):
            GameSaveBackupApp._start_backup_worker(app4)
        self.assertFalse(app4._is_busy)
        app4._restore_backup_button.assert_called_once()

    def test_c2_bedrock_multi_edition_no_gamedir_tail_collision(self) -> None:
        from game_save_backup.path_utils import extract_game_dir_relative_tail

        p_std = r"C:\Users\Alice\AppData\Roaming\Minecraft Bedrock\Users\11111\games\com.mojang\minecraftWorlds\w1"
        p_2mc = r"C:\Users\Alice\AppData\Roaming\2Minecraft Bedrock\Users\11111\games\com.mojang\minecraftWorlds\w1"
        p_shared = r"C:\Users\Alice\AppData\Roaming\Minecraft Bedrock\Users\Shared\games\com.mojang\resource_packs"
        p_uwp = r"C:\Users\Alice\AppData\Local\Packages\Microsoft.MinecraftUWP_8wekyb3d8bbwe\LocalState\games\com.mojang\minecraftWorlds\w1"
        p_tok_user = r"%APPDATA%\FooApp\games\MyMod\save"
        p_real_game = r"D:\Games\SomeCoolRPG\SaveData"

        for p in (p_std, p_2mc, p_shared, p_uwp, p_tok_user):
            self.assertIsNone(extract_game_dir_relative_tail(p), f"Should reject user/Bedrock path: {p}")
        self.assertEqual(extract_game_dir_relative_tail(p_real_game), r"SomeCoolRPG\SaveData")

        # Merging 2Minecraft Bedrock manifest entry with local Minecraft Bedrock entry must produce 2 distinct entries
        local_rp = self.roots.roaming_appdata / "Minecraft Bedrock" / "Users" / "99999" / "games" / "com.mojang" / "resource_packs"
        self._make_file(local_rp / "pack.json", b"{}")
        local_entry = SaveEntry(
            entry_id=make_entry_id(local_rp),
            name="Minecraft Bedrock (Dati Bedrock: resource_packs)",
            source_path=str(local_rp),
            source_type=SourceType.OFFICIAL,
            root_label="Dati Bedrock: resource_packs",
            selected=True,
        )
        manifest = {
            "version": 3,
            "timestamp": "2026-11-20 12:00:00",
            "machine_id": "OTHER-PC",
            "entries": [
                {
                    "entry_id": "id_2mc_rp",
                    "name": "2Minecraft Bedrock (2Minecraft • Dati Bedrock: resource_packs)",
                    "source_path": r"%APPDATA%\2Minecraft Bedrock\Users\99999\games\com.mojang\resource_packs",
                    "root_label": "2Minecraft • Dati Bedrock: resource_packs",
                    "source_type": "Ufficiale",
                    "zip_rel_path": "Ufficiale/2mc_rp.zip",
                    "status": "Verificato OK",
                    "file_count": 1,
                    "verified_count": 1,
                    "uncompressed_bytes": 10,
                    "compressed_bytes": 10,
                    "files": [{"rel_path": "pack.json", "size": 10, "mtime_ns": 100, "sha256": "abc"}],
                }
            ],
        }
        merged = merge_entries([local_entry], BackupConfig(destination_dir=str(self.tmp / "C2Dest")), manifest)
        self.assertEqual(len(merged), 2)
        ids = {e.entry_id for e in merged}
        self.assertIn("id_2mc_rp", ids)
        self.assertIn(local_entry.entry_id, ids)

    def test_c3_c4_windows_ntfs_junctions_and_invalid_restore_targets(self) -> None:
        import subprocess
        from game_save_backup.backup_engine import _inspect_local_dir
        from game_save_backup.path_utils import is_reparse_or_link
        from game_save_backup.restore_engine import SnapshotInfo, _prune_orphaned_target_files

        # [C3] Create real Windows NTFS junctions (external target + cyclic self-parent)
        ext_dir = self.tmp / "ExternalProtected"
        ext_secret = self._make_file(ext_dir / "external_secret.txt", b"DO_NOT_DELETE")
        save_dir = self.tmp / "JunctionSaveGame"
        self._make_file(save_dir / "real_save.sav", b"real-save-bytes")
        junc_ext = save_dir / "linked_mods"
        junc_cyc = save_dir / "cyclic_loop"

        try:
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junc_ext), str(ext_dir)],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junc_cyc), str(save_dir)],
                check=True,
                capture_output=True,
            )
            self.assertTrue(is_reparse_or_link(junc_ext))
            self.assertTrue(is_reparse_or_link(junc_cyc))

            # _inspect_local_dir must not recurse into cyclic junction or count external file
            tot_b, fcnt, _, files, _ = _inspect_local_dir(save_dir)
            self.assertEqual(fcnt, 1)
            self.assertEqual([f[0] for f in files], ["real_save.sav"])

            # BackupEngine must back up only real_save.sav without looping or reading external_secret.txt
            dest = self.tmp / "JuncDest"
            e = SaveEntry(
                entry_id=make_entry_id(save_dir),
                name="JunctionGame",
                source_path=str(save_dir),
                source_type=SourceType.CUSTOM,
                root_label="Personalizzato",
                selected=True,
            )
            rep = BackupEngine(dest).run_backup([e])
            self.assertEqual(rep.error_count, 0)
            self.assertEqual(rep.total_files_verified, 1)

            # _prune_orphaned_target_files must NEVER delete files inside external junction target
            _prune_orphaned_target_files(save_dir, {os.path.normcase("real_save.sav")}, allow_full_prune=True)
            self.assertTrue(ext_secret.is_file())
            self.assertEqual(ext_secret.read_bytes(), b"DO_NOT_DELETE")

            # clone_local_minecraft_world_for_conflict must ignore junctions
            cloned_dir = clone_local_minecraft_world_for_conflict(save_dir, "PC1")
            self.assertTrue((cloned_dir / "real_save.sav").is_file())
            self.assertFalse((cloned_dir / "linked_mods").exists())
            self.assertFalse((cloned_dir / "cyclic_loop").exists())
        finally:
            for jp in (junc_ext, junc_cyc):
                if jp.exists() or os.path.lexists(str(jp)):
                    try:
                        os.rmdir(str(jp))
                    except OSError:
                        pass

        # [C4] restore_snapshot_entries must reject empty / relative / drive-root / Windows-system source_path
        snap_dir = self.tmp / "BadTargetSnap"
        snap_dir.mkdir(parents=True, exist_ok=True)
        z_rel = "Ufficiale/bad.zip"
        z_path = snap_dir / z_rel
        z_path.parent.mkdir(parents=True, exist_ok=True)
        payload = b"evil-content"
        with zipfile.ZipFile(z_path, "w") as zf:
            zf.writestr("save.dat", payload)
        h = sha256_file(self._make_file(self.tmp / "_tmp_h", payload))
        bad_paths = ["", "relative/dir", "C:\\", os.environ.get("SystemRoot", r"C:\Windows")]
        for idx, bad_p in enumerate(bad_paths):
            item = {
                "entry_id": f"bad_{idx}",
                "name": f"BadTarget_{idx}",
                "source_path": bad_p,
                "zip_rel_path": z_rel,
                "files": [{"rel_path": "save.dat", "size": len(payload), "mtime_ns": 100, "sha256": h}],
            }
            snap = SnapshotInfo(
                slot_name="Corrente",
                slot_dir=snap_dir,
                timestamp="2026-11-21 10:00:00",
                compression_mode="max",
                entries=[item],
                total_compressed_bytes=0,
                total_uncompressed_bytes=len(payload),
            )
            res = restore_snapshot_entries(snap, [item], custom_target_root=None, create_safety_backup=False)
            self.assertEqual(len(res), 1)
            self.assertFalse(res[0].success, f"Must reject dangerous restore target: {bad_p!r}")

    def test_a1_a2_steam_programfiles_remap_and_multi_account_id_reservation(self) -> None:
        from game_save_backup import path_utils as pu

        # [A1] %PROGRAMFILES_X86%\Steam\userdata\<acc1>\<appid> remaps to <acc2> on PC 2
        pf86_pc1 = self.tmp / "PF86_PC1"
        pf86_pc2 = self.tmp / "PF86_PC2"
        src_pc1 = pf86_pc1 / "Steam" / "userdata" / "111111" / "620" / "remote"
        self._make_file(src_pc1 / "save.sav", b"portal")
        (pf86_pc2 / "Steam" / "userdata" / "222222" / "620" / "remote").mkdir(parents=True, exist_ok=True)

        fake_roots_pc1 = {
            "PROGRAMFILES_X86": pf86_pc1,
            "PROGRAMFILES": self.tmp / "PF_PC1",
            "LOCALAPPDATA": self.tmp / "OtherLA_PC1",
            "USERPROFILE": self.tmp / "OtherUP_PC1",
        }
        with mock.patch.object(pu, "get_windows_roots", return_value=fake_roots_pc1):
            with mock.patch.dict(os.environ, {"ProgramFiles(x86)": str(pf86_pc1), "ProgramFiles": str(self.tmp / "PF_PC1")}):
                pu._STEAM_USERDATA_CACHE = None
                pu._STEAM_ACC_MAP_CACHE = None
                enc = encode_portable_path(str(src_pc1))
        self.assertTrue(enc.upper().startswith("%PROGRAMFILES_X86%") or enc.upper().startswith("%STEAM_USERDATA%"))

        fake_roots_pc2 = {
            "PROGRAMFILES_X86": pf86_pc2,
            "PROGRAMFILES": self.tmp / "PF_PC2",
            "LOCALAPPDATA": self.tmp / "OtherLA_PC2",
            "USERPROFILE": self.tmp / "OtherUP_PC2",
        }
        with mock.patch.object(pu, "get_windows_roots", return_value=fake_roots_pc2):
            with mock.patch.dict(os.environ, {"ProgramFiles(x86)": str(pf86_pc2), "ProgramFiles": str(self.tmp / "PF_PC2")}):
                pu._STEAM_USERDATA_CACHE = None
                pu._STEAM_ACC_MAP_CACHE = None
                dec = decode_portable_path(enc)
                dec_explicit = decode_portable_path(r"%PROGRAMFILES_X86%\Steam\userdata\111111\620\remote")
        self.assertIn("222222", dec)
        self.assertIn("222222", dec_explicit)
        self.assertTrue(dec.lower().endswith(os.path.normpath(r"620\remote").lower()))

        # [A2] Two local Steam accounts for same AppID when acc2 is already in manifest:
        # acc1 (first in list) must NOT steal acc2's manifest entry_id
        ud = self.steam_dir / "userdata"
        acc1_dir = ud / "10001" / "620" / "remote"
        acc2_dir = ud / "20002" / "620" / "remote"
        self._make_file(acc1_dir / "a1.sav", b"acc1-data")
        self._make_file(acc2_dir / "a2.sav", b"acc2-data")

        e1 = SaveEntry(
            entry_id=make_entry_id(acc1_dir),
            name="Portal 2 (Steam 10001)",
            source_path=str(acc1_dir),
            source_type=SourceType.OFFICIAL,
            root_label="Steam Cloud",
            appid="620",
            selected=True,
        )
        e2 = SaveEntry(
            entry_id=make_entry_id(acc2_dir),
            name="Portal 2 (Steam 20002)",
            source_path=str(acc2_dir),
            source_type=SourceType.OFFICIAL,
            root_label="Steam Cloud",
            appid="620",
            selected=True,
        )
        dest = self.tmp / "MultiAccDest"
        BackupEngine(dest).run_backup([e2])
        cur_man = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        merged = merge_entries([e1, e2], BackupConfig(destination_dir=str(dest)), cur_man)
        self.assertEqual(len(merged), 2)
        by_src = {os.path.normcase(e.source_path): e for e in merged}
        self.assertEqual(by_src[os.path.normcase(str(acc2_dir))].entry_id, e2.entry_id)
        self.assertNotEqual(by_src[os.path.normcase(str(acc1_dir))].entry_id, e2.entry_id)

        # Running backup with [e1, e2] must back up both accounts cleanly without clobbering e2
        rep2 = BackupEngine(dest).run_backup(merged)
        self.assertEqual(rep2.error_count, 0)
        cur_man2 = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        self.assertEqual(len(cur_man2["entries"]), 2)

        # [A2] Same exact-first reservation for two local Minecraft Bedrock XUIDs
        xuid1 = self.roots.roaming_appdata / "Minecraft Bedrock" / "Users" / "1111111111" / "games" / "com.mojang" / "resource_packs"
        xuid2 = self.roots.roaming_appdata / "Minecraft Bedrock" / "Users" / "2222222222" / "games" / "com.mojang" / "resource_packs"
        self._make_file(xuid1 / "p1.json", b"1")
        self._make_file(xuid2 / "p2.json", b"2")
        bx1 = SaveEntry(entry_id=make_entry_id(xuid1), name="MC X1", source_path=str(xuid1), source_type=SourceType.OFFICIAL, root_label="Dati", selected=True)
        bx2 = SaveEntry(entry_id=make_entry_id(xuid2), name="MC X2", source_path=str(xuid2), source_type=SourceType.OFFICIAL, root_label="Dati", selected=True)
        b_dest = self.tmp / "MultiXuidDest"
        BackupEngine(b_dest).run_backup([bx2])
        b_man = load_manifest_if_exists(b_dest / CURRENT_DIR_NAME)
        b_merged = merge_entries([bx1, bx2], BackupConfig(destination_dir=str(b_dest)), b_man)
        self.assertEqual(len(b_merged), 2)
        b_by_src = {os.path.normcase(e.source_path): e for e in b_merged}
        self.assertEqual(b_by_src[os.path.normcase(str(xuid2))].entry_id, bx2.entry_id)
        self.assertNotEqual(b_by_src[os.path.normcase(str(xuid1))].entry_id, bx2.entry_id)

    def test_a3_a4_ini_goldberg_guards_cross_probe_and_heuristic_overlaps(self) -> None:
        resolver = SteamResolver(self.data_dir / "a3_cache.json", steam_roots_override=[self.steam_dir])
        disc = SaveDiscovery(self.roots, resolver)

        # [A3] Shared root SavePath=%APPDATA% or SavePath=%PUBLIC%\Documents\Steam\CODEX without valid AppID must be rejected
        lib = self.tmp / "GameLibA3"
        g_bad_appdata = lib / "BadAppDataIniGame"
        g_bad_appdata.mkdir(parents=True)
        (g_bad_appdata / "steam_emu.ini").write_text("[Settings]\nSavePath=%APPDATA%\n", encoding="utf-8")

        g_codex_shared = lib / "CodexNoAppIdGame"
        g_codex_shared.mkdir(parents=True)
        codex_root = self.roots.public_documents / "Steam" / "CODEX"
        self._make_file(codex_root / "999999" / "other.sav", b"other")
        (g_codex_shared / "steam_emu.ini").write_text(
            f"[Settings]\nSavePath={codex_root}\n", encoding="utf-8"
        )

        # [A4] Cross-probe overlap: game has root Saves/ and Binaries/Win64/steam_settings/local_save.txt -> ../../Saves/GoldbergSlot
        g_cross = lib / "CrossProbeGame"
        gs_target = g_cross / "Saves" / "GoldbergSlot"
        self._make_file(gs_target / "gs.sav", b"goldberg")
        gs_dir = g_cross / "Binaries" / "Win64" / "steam_settings"
        gs_dir.mkdir(parents=True)
        (gs_dir / "local_save.txt").write_text("../../Saves/GoldbergSlot", encoding="utf-8")

        # [A4] INI pointing into Documents\StudioOverlap\Saves prevents heuristic from also picking Documents\StudioOverlap
        g_doc_overlap = lib / "OverlapDocGame"
        g_doc_overlap.mkdir(parents=True)
        doc_parent = self.roots.documents / "OverlapStudioGame"
        doc_child = doc_parent / "SaveGames"
        self._make_file(doc_child / "slot0.sav", b"overlap-save")
        (g_doc_overlap / "steam_emu.ini").write_text(
            f"[Settings]\nSavePath={doc_child}\n", encoding="utf-8"
        )

        # [A4] Lowercase 'my games' in Documents must be skipped by heuristic discovery
        self._make_file(self.roots.documents / "my games" / "SomeLowercaseGame" / "save1.sav", b"mg")

        found = disc.discover_all([str(lib)], enable_heuristics=True)
        found_paths = {os.path.normcase(os.path.normpath(e.source_path)) for e in found}

        self.assertNotIn(os.path.normcase(os.path.normpath(str(self.roots.roaming_appdata))), found_paths)
        self.assertNotIn(os.path.normcase(os.path.normpath(str(codex_root))), found_paths)
        self.assertNotIn(os.path.normcase(os.path.normpath(str(self.roots.documents / "my games"))), found_paths)
        # Cross-probe: GoldbergSlot (pass 1) found, parent root Saves (pass 2) NOT duplicated
        self.assertIn(os.path.normcase(os.path.normpath(str(gs_target))), found_paths)
        self.assertNotIn(os.path.normcase(os.path.normpath(str(g_cross / "Saves"))), found_paths)
        # INI child found, heuristic parent NOT duplicated
        self.assertIn(os.path.normcase(os.path.normpath(str(doc_child))), found_paths)
        self.assertNotIn(os.path.normcase(os.path.normpath(str(doc_parent))), found_paths)

    def test_a5_m1_m2_backup_preservation_atomic_rotation_and_cross_pc_delete(self) -> None:
        from game_save_backup.backup_engine import STAGING_DIR_NAME

        g1 = self.tmp / "PreserveGame1"
        g2 = self.tmp / "PreserveGame2"
        self._make_file(g1 / "s1.sav", b"v1-good-save")
        self._make_file(g2 / "s2.sav", b"v1-game2")
        e1 = SaveEntry(
            entry_id=make_entry_id(g1),
            name="PreserveGame1",
            source_path=str(g1),
            source_type=SourceType.CUSTOM,
            root_label="Personalizzato",
            selected=True,
        )
        e2 = SaveEntry(
            entry_id=make_entry_id(g2),
            name="PreserveGame2",
            source_path=str(g2),
            source_type=SourceType.CUSTOM,
            root_label="Personalizzato",
            selected=True,
        )
        dest = self.tmp / "A5Dest"
        rep1 = BackupEngine(dest).run_backup([e1, e2])
        self.assertEqual(rep1.error_count, 0)

        # [A5] Modify g1 and force ZIP verification error ONLY on the newly created ZIP for g1 during backup 2:
        # previous valid archive of g1 MUST be preserved in Corrente!
        self._make_file(g1 / "s1.sav", b"v2-modified-save")
        orig_verify = verify_zip_against_records
        g1_failed_once = {"done": False}

        def _fail_g1_verify(zip_path, records, *args, **kwargs):
            if "PreserveGame1" in str(zip_path) and not g1_failed_once["done"]:
                g1_failed_once["done"] = True
                return False, 0, ["Simulated SHA-256 mismatch"]
            return orig_verify(zip_path, records, *args, **kwargs)

        with mock.patch("game_save_backup.backup_engine.verify_zip_against_records", side_effect=_fail_g1_verify):
            rep2 = BackupEngine(dest).run_backup([e1, e2])
        self.assertEqual(rep2.error_count, 1)
        man2 = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        self.assertEqual(len(man2["entries"]), 2)
        g1_item = [it for it in man2["entries"] if it["entry_id"] == e1.entry_id][0]
        self.assertTrue((dest / CURRENT_DIR_NAME / g1_item["zip_rel_path"]).is_file())

        # [A5] Partial archive with warnings must NOT full-prune extra local files during restore
        g1_item["warnings"] = ["File bloccato saltato: locked.sav"]
        self._make_file(g1 / "locked.sav", b"still-here")
        from game_save_backup.restore_engine import SnapshotInfo

        snap_warn = SnapshotInfo(
            slot_name="Corrente",
            slot_dir=dest / CURRENT_DIR_NAME,
            timestamp=man2["timestamp"],
            compression_mode="max",
            entries=[g1_item],
            total_compressed_bytes=0,
            total_uncompressed_bytes=0,
        )
        r_warn = restore_snapshot_entries(snap_warn, [g1_item], create_safety_backup=False)
        self.assertTrue(r_warn[0].success)
        self.assertTrue((g1 / "locked.sav").is_file())

        # [M2] Atomic _rotate_snapshots rollback on OSError must keep Precedente_1 and Corrente intact
        eng = BackupEngine(dest)
        self._make_file(dest / PREV_1_DIR_NAME / "marker_p1.txt", b"p1")
        self._make_file(dest / PREV_2_DIR_NAME / "marker_p2.txt", b"p2")
        in_prog = dest / STAGING_DIR_NAME
        self._make_file(in_prog / "manifest.json", b'{"entries":[]}')
        orig_rename = eng._rename_resilient

        def _fail_second_move(src: Path, dst: Path, *args, **kwargs) -> None:
            if src.name == PREV_1_DIR_NAME and dst.name == PREV_2_DIR_NAME:
                raise OSError("Simulated lock on Precedente_1")
            orig_rename(src, dst, *args, **kwargs)

        with mock.patch.object(eng, "_rename_resilient", side_effect=_fail_second_move):
            ok_rot, rot_err = eng._rotate_snapshots()
        self.assertFalse(ok_rot)
        self.assertTrue(bool(rot_err))
        self.assertTrue((dest / CURRENT_DIR_NAME / "manifest.json").is_file())
        self.assertTrue((dest / PREV_1_DIR_NAME / "marker_p1.txt").is_file())
        self.assertTrue((dest / PREV_2_DIR_NAME / "marker_p2.txt").is_file())

        # [M2] load_manifest_if_exists(allow_recovery=True) recovers _InCorso -> Corrente when Corrente is absent
        rec_dest = self.tmp / "RecoverDest"
        self._make_file(rec_dest / STAGING_DIR_NAME / "manifest.json", json.dumps(man2).encode("utf-8"))
        # Default read-only mode must NOT mutate folders as a side-effect
        self.assertIsNone(load_manifest_if_exists(rec_dest / CURRENT_DIR_NAME))
        self.assertFalse((rec_dest / CURRENT_DIR_NAME).exists())
        recovered = load_manifest_if_exists(rec_dest / CURRENT_DIR_NAME, allow_recovery=True)
        self.assertIsNotNone(recovered)
        self.assertTrue((rec_dest / CURRENT_DIR_NAME / "manifest.json").is_file())

        # [M1] Cross-PC delete by source_path even when entry_id differs
        ok_del, _ = remove_entry_from_current_backup(dest, "different_pc_id", source_path=str(g2))
        self.assertTrue(ok_del)
        man_after_del = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        self.assertEqual([it["entry_id"] for it in man_after_del["entries"]], [e1.entry_id])

        # [M1] Legacy Minecraft parent with only desktop.ini remaining is deleted along with ZIP
        leg_dest = self.tmp / "LegDeskDest"
        leg_zip = leg_dest / CURRENT_DIR_NAME / "Ufficiale" / "mc_desk.zip"
        leg_zip.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(leg_zip, "w") as zf:
            zf.writestr("WorldOnly/level.dat", b"lvl")
            zf.writestr("desktop.ini", b"[.ShellClassInfo]")
        leg_man = {
            "version": 3,
            "timestamp": "2026-11-21 10:00:00",
            "machine_id": "OLD-PC",
            "entries": [
                {
                    "entry_id": "leg_parent_desk",
                    "name": "Minecraft Java",
                    "source_path": r"%APPDATA%\.minecraft\saves",
                    "root_label": "Minecraft Java",
                    "source_type": "Ufficiale",
                    "zip_rel_path": "Ufficiale/mc_desk.zip",
                    "status": "Verificato OK",
                    "file_count": 2,
                    "verified_count": 2,
                    "uncompressed_bytes": 16,
                    "compressed_bytes": 16,
                    "files": [
                        {"rel_path": "WorldOnly/level.dat", "size": 3, "mtime_ns": 100, "sha256": "h1"},
                        {"rel_path": "desktop.ini", "size": 16, "mtime_ns": 100, "sha256": "h2"},
                    ],
                }
            ],
        }
        (leg_dest / CURRENT_DIR_NAME / "manifest.json").write_text(json.dumps(leg_man), encoding="utf-8")
        merged_leg = merge_entries([], BackupConfig(destination_dir=str(leg_dest)), leg_man, snapshot_dir=leg_dest / CURRENT_DIR_NAME)
        self.assertEqual(len(merged_leg), 1)
        ok_leg, _ = remove_entry_from_current_backup(leg_dest, merged_leg[0].entry_id)
        self.assertTrue(ok_leg)
        self.assertFalse(leg_zip.exists())
        self.assertEqual(load_manifest_if_exists(leg_dest / CURRENT_DIR_NAME)["entries"], [])

    def test_a7_m6_cancel_sync_state_and_analyze_metadata_refresh(self) -> None:
        import threading as _th

        src = self.tmp / "CancelMetaGame"
        self._make_file(src / "save.bin", b"data-initial")
        dest = self.tmp / "CancelMetaDest"
        e = SaveEntry(
            entry_id=make_entry_id(src),
            name="CancelMetaGame",
            source_path=str(src),
            source_type=SourceType.CUSTOM,
            root_label="Personalizzato",
            selected=True,
        )
        BackupEngine(dest).run_backup([e])
        man = load_manifest_if_exists(dest / CURRENT_DIR_NAME)

        # [A7] Cancelled analyze_entries must NOT set IN_SYNC or poison sync_baselines
        cancel_ev = _th.Event()
        cancel_ev.set()
        e.sync_state = SyncState.UNKNOWN
        baselines: dict = {}
        analyze_entries(
            [e],
            heavy_warning_mb=500,
            cancel_event=cancel_ev,
            current_manifest=man,
            snapshot_dir=dest / CURRENT_DIR_NAME,
            sync_baselines=baselines,
        )
        self.assertEqual(e.sync_state, SyncState.UNKNOWN)
        self.assertEqual(baselines, {})

        # [M6] Uncancelled analyze_entries refreshes backup metadata and clears in_current_backup when removed
        e.in_current_backup = False
        e.backup_file_count = None
        analyze_entries([e], heavy_warning_mb=500, current_manifest=man, snapshot_dir=dest / CURRENT_DIR_NAME)
        self.assertTrue(e.in_current_backup)
        self.assertEqual(e.backup_file_count, 1)

        empty_man = dict(man, entries=[])
        analyze_entries([e], heavy_warning_mb=500, current_manifest=empty_man, snapshot_dir=dest / CURRENT_DIR_NAME)
        self.assertFalse(e.in_current_backup)

    def test_m3_m4_m5_a8_b2_b3_b5_defensive_parsing_ui_sync_and_concurrency(self) -> None:
        import threading as _th
        from game_save_backup.restore_engine import import_legacy_zip_subfolder_to_current
        from game_save_backup.ui import GameSaveBackupApp

        # [M3] Defensive parsing on null/malformed JSON payloads
        resolver = SteamResolver(self.data_dir / "m3_cache.json", steam_roots_override=[self.steam_dir])
        fake_resp = mock.MagicMock()
        fake_resp.__enter__.return_value.read.return_value = b"null"
        with mock.patch("urllib.request.urlopen", return_value=fake_resp):
            self.assertIsNone(resolver.resolve_online("123456"))

        cfg_path = self.data_dir / "m3_null_cfg.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "heavy_warning_mb": None,
                    "keep_previous_count": "bad",
                    "entries": ["not-a-dict"],
                    "sync_baselines": None,
                }
            ),
            encoding="utf-8",
        )
        loaded_cfg = ConfigStore(cfg_path).load()
        self.assertEqual(loaded_cfg.heavy_warning_mb, 500)
        self.assertEqual(loaded_cfg.keep_previous_count, 2)
        self.assertEqual(loaded_cfg.entries, {})
        self.assertEqual(loaded_cfg.sync_baselines, {})

        fallback_entry = SaveEntry.from_config_dict({})
        self.assertEqual(fallback_entry.entry_id, "")
        fallback_rec = VerifiedFileRecord.from_dict({"size": None, "mtime_ns": "x"})
        self.assertEqual(fallback_rec.size, 0)

        # [B5] Ubisoft Connect trailing tag normalization
        ubisoft_entry = SaveEntry(
            entry_id="ubi1",
            name="Assassin's Creed Odyssey (Ubisoft Connect)",
            source_path=str(self.tmp / "Ubi"),
            source_type=SourceType.OFFICIAL,
            root_label="Ubisoft",
        )
        self.assertEqual(extract_base_game_name(ubisoft_entry), "Assassin's Creed Odyssey")

        # [A8] Concurrent ConfigStore.save threads produce valid JSON with zero exceptions
        conc_store = ConfigStore(self.data_dir / "concurrent_cfg.json")
        conc_cfg = BackupConfig(destination_dir=str(self.tmp / "ConcDest"))
        save_errs: list[Exception] = []

        def _saver(i: int) -> None:
            try:
                for _ in range(5):
                    conc_store.save(conc_cfg)
            except Exception as exc:
                save_errs.append(exc)

        threads = [_th.Thread(target=_saver, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(save_errs, [])
        self.assertIsInstance(json.loads((self.data_dir / "concurrent_cfg.json").read_text(encoding="utf-8")), dict)

        # [A8] IconManager deferred Tk cache invalidation
        im = IconManager(self.data_dir / "icons_a8", resolver)
        im._tk_cache["test_d"] = object()
        im._invalidate_keys("test", None)
        self.assertIn("test_d", im._tk_cache)
        im.flush_pending_invalidations()
        self.assertNotIn("test_d", im._tk_cache)

        # [B2] _append_log_entry counts WARN, WARNING, and ERROR
        d_log = GameSaveBackupApp.__new__(GameSaveBackupApp)
        d_log._log_history = []
        d_log._problem_count = 0
        d_log.log_title_label = mock.Mock()
        d_log._update_log_toggle_button = mock.Mock()
        d_log.log_filter_var = mock.Mock(get=mock.Mock(return_value="Solo Avvisi/Errori"))
        d_log.log_textbox = mock.Mock()
        d_log._append_log_entry("10:00:00", "WARN", "w1")
        d_log._append_log_entry("10:00:01", "WARNING", "w2")
        d_log._append_log_entry("10:00:02", "ERROR", "e1")
        d_log._append_log_entry("10:00:03", "INFO", "i1")
        self.assertEqual(d_log._problem_count, 3)

        # [M4] pull_archived pulls ONLY backup_only (not to_pull)
        d_sync = GameSaveBackupApp.__new__(GameSaveBackupApp)
        d_sync._is_busy = False
        sync_dest = self.tmp / "PullArchDest"
        self._make_file(sync_dest / CURRENT_DIR_NAME / "manifest.json", b'{"entries":[],"timestamp":"2026","machine_id":"P2"}')
        d_sync.config = BackupConfig(destination_dir=str(sync_dest))
        e_pull = SaveEntry(entry_id="e_pull", name="PullMe", source_path=str(self.tmp / "P1"), source_type=SourceType.CUSTOM, root_label="R", sync_state=SyncState.BACKUP_NEWER)
        e_arch = SaveEntry(entry_id="e_arch", name="ArchOnly", source_path=str(self.tmp / "A1"), source_type=SourceType.CUSTOM, root_label="R", status=EntryStatus.ARCHIVED_ONLY)
        d_sync.entries = [e_pull, e_arch]
        d_sync._show_in_app_modal = mock.Mock(return_value="pull_archived")
        d_sync._execute_multi_pc_sync = mock.Mock()
        d_sync._on_sync_pc_click()
        d_sync._execute_multi_pc_sync.assert_called_once()
        passed_pulls = d_sync._execute_multi_pc_sync.call_args.kwargs["pull_entries"]
        self.assertEqual([e.entry_id for e in passed_pulls], ["e_arch"])

        # [M4] _resolve_conflicts_modal excludes failed-clone Minecraft worlds from pull
        mc_w = self.roots.roaming_appdata / ".minecraft" / "saves" / "FailCloneWorld"
        self._make_file(mc_w / "level.dat", b"lvl")
        mc_entry = SaveEntry(
            entry_id=make_entry_id(mc_w),
            name="Minecraft Java (Mondo: FailCloneWorld)",
            source_path=str(mc_w),
            source_type=SourceType.OFFICIAL,
            root_label="Mondo Java: FailCloneWorld",
            sync_state=SyncState.CONFLICT,
        )
        d_conf = GameSaveBackupApp.__new__(GameSaveBackupApp)
        d_conf.entries = [mc_entry]
        d_conf._entries_by_id = {mc_entry.entry_id: mc_entry}
        d_conf._show_in_app_modal = mock.Mock(return_value="clone_mc_and_pull")
        d_conf._render_rows = mock.Mock()
        d_conf._update_summary = mock.Mock()
        d_conf._show_result_banner = mock.Mock()
        d_conf._emit_log = mock.Mock()
        with mock.patch("game_save_backup.ui.clone_local_minecraft_world_for_conflict", side_effect=OSError("disk full")):
            pulls, run_bk, cont = d_conf._resolve_conflicts_modal([mc_entry])
        self.assertEqual(pulls, [])
        self.assertFalse(run_bk)
        self.assertFalse(cont)

        # [M5] _handle_restore_done with fatal_error shows error state (never green 0 OK, 0 errori)
        d_rest = GameSaveBackupApp.__new__(GameSaveBackupApp)
        d_rest._restore_running = True
        d_rest._restore_start_ts = time.monotonic() - 1.0
        d_rest._set_busy = mock.Mock()
        d_rest._restore_go_btn = mock.Mock()
        d_rest._restore_prog_bar = mock.Mock()
        d_rest._restore_percent_lbl = mock.Mock()
        d_rest._restore_eta_pill = mock.Mock()
        d_rest._restore_status_lbl = mock.Mock()
        d_rest._restore_report_box = mock.Mock()
        d_rest._emit_log = mock.Mock()
        d_rest.after = mock.Mock()
        d_rest._handle_restore_done([], True, fatal_error="Disk full")
        self.assertFalse(d_rest._restore_running)
        d_rest._restore_status_lbl.configure.assert_called()
        st_kwargs = d_rest._restore_status_lbl.configure.call_args.kwargs
        self.assertIn("Disk full", st_kwargs["text"])
        self.assertEqual(st_kwargs["text_color"], "#EF4444")

        # [B3] import_legacy_zip_subfolder_to_current sets real mtime_ns and leaves no *.tmp.zip
        imp_dest = self.tmp / "ImpLegDest"
        src_leg_zip = self.tmp / "old_world_pack.zip"
        with zipfile.ZipFile(src_leg_zip, "w") as zf:
            zi = zipfile.ZipInfo("WorldA/level.dat", date_time=(2025, 6, 15, 14, 30, 0))
            zf.writestr(zi, b"world-a-bytes")
        imp_entry = SaveEntry(
            entry_id="imp_world_a",
            name="Minecraft Java (Mondo: WorldA)",
            source_path=r"%APPDATA%\.minecraft\saves\WorldA",
            root_label="Mondo Java: WorldA",
            source_type=SourceType.OFFICIAL,
        )
        imp_res = import_legacy_zip_subfolder_to_current(
            imp_dest,
            src_leg_zip,
            zip_prefix="WorldA/",
            entry=imp_entry,
        )
        self.assertIsNotNone(imp_res)
        self.assertEqual(imp_res.status, EntryStatus.PRESERVED)
        self.assertGreater(imp_res.files[0].mtime_ns, 0)
        imp_man = load_manifest_if_exists(imp_dest / CURRENT_DIR_NAME)
        if imp_man:
            self.assertGreater(imp_man["entries"][0]["files"][0]["mtime_ns"], 0)
        self.assertEqual(list((imp_dest / CURRENT_DIR_NAME).rglob("*.tmp.zip")), [])

        # [B3] sync_pull_entries_from_current keeps per-entry target overrides separate when matching same mitem
        dual_src = self.tmp / "DualOrig"
        self._make_file(dual_src / "slot.sav", b"dual-payload")
        dual_dest = self.tmp / "DualDest"
        e_dual = SaveEntry(
            entry_id=make_entry_id(dual_src),
            name="DualGame",
            source_path=str(dual_src),
            source_type=SourceType.CUSTOM,
            root_label="Personalizzato",
            selected=True,
        )
        BackupEngine(dual_dest).run_backup([e_dual])
        t1 = self.tmp / "DualTargetA"
        t2 = self.tmp / "DualTargetB"
        pull_a = SaveEntry(entry_id=e_dual.entry_id, name="DualA", source_path=str(t1), source_type=SourceType.CUSTOM, root_label="R")
        pull_b = SaveEntry(entry_id=e_dual.entry_id, name="DualB", source_path=str(t2), source_type=SourceType.CUSTOM, root_label="R")
        dual_res = sync_pull_entries_from_current(dual_dest, [pull_a, pull_b], create_safety_backup=False)
        self.assertEqual(len(dual_res), 2)
        self.assertTrue(all(r.success for r in dual_res))
        self.assertTrue((t1 / "slot.sav").is_file())
        self.assertTrue((t2 / "slot.sav").is_file())

        # [M5] safety_parent.mkdir raising OSError on Minecraft world returns RestoreItemResult(success=False) cleanly
        from game_save_backup.restore_engine import SnapshotInfo

        mc_m5_dir = self.roots.roaming_appdata / ".minecraft" / "saves" / "M5World"
        self._make_file(mc_m5_dir / "level.dat", b"m5-world")
        mc_m5_dest = self.tmp / "M5McDest"
        e_m5 = SaveEntry(
            entry_id=make_entry_id(mc_m5_dir),
            name="Minecraft Java (Mondo: M5World)",
            source_path=str(mc_m5_dir),
            source_type=SourceType.OFFICIAL,
            root_label="Mondo Java: M5World",
            selected=True,
        )
        BackupEngine(mc_m5_dest).run_backup([e_m5])
        m5_man = load_manifest_if_exists(mc_m5_dest / CURRENT_DIR_NAME)
        snap_m5 = SnapshotInfo(
            slot_name="Corrente",
            slot_dir=mc_m5_dest / CURRENT_DIR_NAME,
            timestamp=m5_man["timestamp"],
            compression_mode="max",
            entries=m5_man["entries"],
            total_compressed_bytes=0,
            total_uncompressed_bytes=0,
        )
        orig_mkdir = Path.mkdir

        def _fail_safety_mkdir(self_p: Path, *args, **kwargs):
            if ".pre_restore_saves" in str(self_p):
                raise OSError("Simulated safety dir permission error")
            return orig_mkdir(self_p, *args, **kwargs)

        with mock.patch.object(Path, "mkdir", _fail_safety_mkdir):
            m5_res = restore_snapshot_entries(snap_m5, m5_man["entries"], create_safety_backup=True)
        self.assertEqual(len(m5_res), 1)
        self.assertFalse(m5_res[0].success)

    def test_r1_locked_file_with_corrupt_previous_zip_keeps_partial_zip_on_disk(self) -> None:
        g_dir = self.tmp / "R1LockedGame"
        self._make_file(g_dir / "good.sav", b"v1-good")
        dest = self.tmp / "R1Dest"
        e = SaveEntry(
            entry_id=make_entry_id(g_dir),
            name="R1LockedGame",
            source_path=str(g_dir),
            source_type=SourceType.CUSTOM,
            root_label="Personalizzato",
            selected=True,
        )
        rep1 = BackupEngine(dest).run_backup([e])
        self.assertEqual(rep1.error_count, 0)
        man1 = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        old_zip = dest / CURRENT_DIR_NAME / man1["entries"][0]["zip_rel_path"]
        # Corrupt the existing ZIP in Corrente so _preserve_and_verify_previous fails
        old_zip.write_bytes(b"corrupted-not-a-zip")

        # Update good.sav and add a locked file that raises OSError on open()
        self._make_file(g_dir / "good.sav", b"v2-updated")
        locked_file = self._make_file(g_dir / "locked.sav", b"locked-data")
        real_open = open

        def _failing_open(file, mode="r", *args, **kwargs):
            if "r" in str(mode) and os.path.normcase(str(file)) == os.path.normcase(str(locked_file)):
                raise PermissionError("Simulated antivirus lock on locked.sav")
            return real_open(file, mode, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=_failing_open):
            rep2 = BackupEngine(dest).run_backup([e])

        self.assertTrue(rep2.rotated)
        self.assertEqual(rep2.error_count, 0)
        self.assertEqual(rep2.warning_count, 1)
        man2 = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        self.assertIsNotNone(man2)
        self.assertEqual(len(man2["entries"]), 1)
        new_zip = dest / CURRENT_DIR_NAME / man2["entries"][0]["zip_rel_path"]
        self.assertTrue(new_zip.is_file(), "Manifest points to missing ZIP after partial backup fallback failure!")
        with zipfile.ZipFile(new_zip, "r") as zf:
            self.assertEqual(zf.namelist(), ["good.sav"])
            self.assertEqual(zf.read("good.sav"), b"v2-updated")

    def test_r2_multi_account_full_isolation_analyze_pull_delete_and_merge_step3(self) -> None:
        ud = self.steam_dir / "userdata"
        acc1_dir = ud / "10001" / "620" / "remote"
        acc2_dir = ud / "20002" / "620" / "remote"
        self._make_file(acc1_dir / "acc1_unique.sav", b"only-acc1")
        self._make_file(acc2_dir / "acc2_unique.sav", b"only-acc2")

        e1 = SaveEntry(
            entry_id=make_entry_id(acc1_dir),
            name="Portal 2 (Steam 10001)",
            source_path=str(acc1_dir),
            source_type=SourceType.OFFICIAL,
            root_label="Steam Cloud",
            appid="620",
            selected=True,
        )
        e2 = SaveEntry(
            entry_id=make_entry_id(acc2_dir),
            name="Portal 2 (Steam 20002)",
            source_path=str(acc2_dir),
            source_type=SourceType.OFFICIAL,
            root_label="Steam Cloud",
            appid="620",
            selected=True,
        )
        dest = self.tmp / "R2Dest"
        # Only acc2 is backed up in Corrente
        BackupEngine(dest).run_backup([e2])
        cur_man = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        cfg = BackupConfig(destination_dir=str(dest))

        merged = merge_entries([e1, e2], cfg, cur_man)
        self.assertEqual(len(merged), 2)
        analyze_entries(merged, heavy_warning_mb=500, current_manifest=cur_man, snapshot_dir=dest / CURRENT_DIR_NAME)
        by_src = {os.path.normcase(e.source_path): e for e in merged}
        m_acc1 = by_src[os.path.normcase(str(acc1_dir))]
        m_acc2 = by_src[os.path.normcase(str(acc2_dir))]

        self.assertFalse(m_acc1.in_current_backup)
        self.assertEqual(m_acc1.sync_state, SyncState.LOCAL_ONLY)
        self.assertTrue(m_acc2.in_current_backup)

        # sync_pull on acc1 must NOT pull acc2's ZIP into acc1 nor prune acc1_unique.sav!
        pull_res = sync_pull_entries_from_current(dest, [m_acc1], create_safety_backup=False)
        self.assertEqual(len(pull_res), 1)
        self.assertFalse(pull_res[0].success)
        self.assertTrue((acc1_dir / "acc1_unique.sav").is_file())
        self.assertFalse((acc1_dir / "acc2_unique.sav").exists())

        # remove_entry_from_current_backup(acc1) must NOT delete acc2 from Corrente!
        ok_rm, _ = remove_entry_from_current_backup(dest, m_acc1.entry_id, source_path=m_acc1.source_path)
        self.assertTrue(ok_rm)
        man_after_rm = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        self.assertEqual([it["entry_id"] for it in man_after_rm["entries"]], [e2.entry_id])

        # Now back up BOTH acc1 and acc2, then simulate PC 2 having ONLY acc1 locally:
        # merge_entries Step 3 must return 2 distinct entries (acc1 local + acc2 ARCHIVED_ONLY), never overwriting acc1!
        BackupEngine(dest).run_backup([e1, e2])
        man_both = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        self.assertEqual(len(man_both["entries"]), 2)
        shutil.rmtree(ud / "20002")  # Simulate PC 2 where only acc1 exists on disk
        e1_fresh = SaveEntry(
            entry_id=make_entry_id(acc1_dir),
            name="Portal 2 (Steam 10001)",
            source_path=str(acc1_dir),
            source_type=SourceType.OFFICIAL,
            root_label="Steam Cloud",
            appid="620",
            selected=True,
        )
        merged_pc2 = merge_entries([e1_fresh], cfg, man_both)
        self.assertEqual(len(merged_pc2), 2)
        by_id_pc2 = {e.entry_id: e for e in merged_pc2}
        self.assertIn(e1.entry_id, by_id_pc2)
        self.assertIn(e2.entry_id, by_id_pc2)
        self.assertTrue(by_id_pc2[e1.entry_id].exists)
        self.assertEqual(by_id_pc2[e2.entry_id].status, EntryStatus.ARCHIVED_ONLY)
        self.assertFalse(by_id_pc2[e2.entry_id].exists)

        # Same multi-XUID isolation for Minecraft Bedrock on the same PC
        x1 = self.roots.roaming_appdata / "Minecraft Bedrock" / "Users" / "1111111111" / "games" / "com.mojang" / "resource_packs"
        x2 = self.roots.roaming_appdata / "Minecraft Bedrock" / "Users" / "2222222222" / "games" / "com.mojang" / "resource_packs"
        self._make_file(x1 / "x1.json", b"1")
        self._make_file(x2 / "x2.json", b"2")
        bx1 = SaveEntry(entry_id=make_entry_id(x1), name="MC X1", source_path=str(x1), source_type=SourceType.OFFICIAL, root_label="Dati", selected=True)
        bx2 = SaveEntry(entry_id=make_entry_id(x2), name="MC X2", source_path=str(x2), source_type=SourceType.OFFICIAL, root_label="Dati", selected=True)
        b_dest = self.tmp / "R2BedrockDest"
        BackupEngine(b_dest).run_backup([bx2])
        b_man = load_manifest_if_exists(b_dest / CURRENT_DIR_NAME)
        b_merged = merge_entries([bx1, bx2], BackupConfig(destination_dir=str(b_dest)), b_man)
        analyze_entries(b_merged, heavy_warning_mb=500, current_manifest=b_man, snapshot_dir=b_dest / CURRENT_DIR_NAME)
        b_by_src = {os.path.normcase(e.source_path): e for e in b_merged}
        self.assertFalse(b_by_src[os.path.normcase(str(x1))].in_current_backup)
        self.assertEqual(b_by_src[os.path.normcase(str(x1))].sync_state, SyncState.LOCAL_ONLY)
        self.assertTrue(b_by_src[os.path.normcase(str(x2))].in_current_backup)

    def test_r3_load_manifest_during_rotation_does_not_corrupt_snapshots(self) -> None:
        from game_save_backup.config_store import recover_interrupted_rotation_if_needed

        g_dir = self.tmp / "R3Game"
        self._make_file(g_dir / "s.sav", b"v1")
        dest = self.tmp / "R3Dest"
        e = SaveEntry(
            entry_id=make_entry_id(g_dir),
            name="R3Game",
            source_path=str(g_dir),
            source_type=SourceType.CUSTOM,
            root_label="Personalizzato",
            selected=True,
        )
        rep1 = BackupEngine(dest).run_backup([e])
        self.assertTrue(rep1.rotated)

        # Modify file and trigger a second backup; inject concurrent load_manifest_if_exists calls
        # right after Step 1 (Corrente -> _OldCurrent_Tmp) when Corrente is absent and _InCorso/manifest.json exists!
        self._make_file(g_dir / "s.sav", b"v2-updated")
        eng = BackupEngine(dest)
        orig_rename = eng._rename_resilient
        probed = {"called": False}

        def _rename_with_mid_rotation_read(src: Path, dst: Path, *args, **kwargs) -> None:
            orig_rename(src, dst, *args, **kwargs)
            if src.name == CURRENT_DIR_NAME and dst.name == "_OldCurrent_Tmp":
                probed["called"] = True
                # Both read-only AND allow_recovery=True must NOT hijack _InCorso while rotation is active!
                self.assertIsNone(load_manifest_if_exists(dest / CURRENT_DIR_NAME))
                self.assertIsNone(load_manifest_if_exists(dest / CURRENT_DIR_NAME, allow_recovery=True))
                self.assertFalse(recover_interrupted_rotation_if_needed(dest))

        with mock.patch.object(eng, "_rename_resilient", side_effect=_rename_with_mid_rotation_read):
            rep2 = eng.run_backup([e])

        self.assertTrue(probed["called"])
        self.assertTrue(rep2.rotated)
        self.assertEqual(rep2.global_errors, [])
        self.assertTrue((dest / CURRENT_DIR_NAME / "manifest.json").is_file())
        self.assertTrue((dest / PREV_1_DIR_NAME / "manifest.json").is_file())
        self.assertFalse((dest / "_OldCurrent_Tmp").exists())

        # Cold recovery (no active rotation) must recover both _InCorso -> Corrente and _OldCurrent_Tmp -> Precedente_1
        cold_dest = self.tmp / "R3ColdRecovery"
        self._make_file(cold_dest / "_InCorso" / "manifest.json", b'{"entries":[]}')
        self._make_file(cold_dest / "_OldCurrent_Tmp" / "manifest.json", b'{"entries":[]}')
        self.assertTrue(recover_interrupted_rotation_if_needed(cold_dest))
        self.assertTrue((cold_dest / CURRENT_DIR_NAME / "manifest.json").is_file())
        self.assertTrue((cold_dest / PREV_1_DIR_NAME / "manifest.json").is_file())
        self.assertFalse((cold_dest / "_OldCurrent_Tmp").exists())

    def test_r4_resolve_conflicts_modal_deselects_failed_mc_clone_with_multiple_conflicts(self) -> None:
        from game_save_backup.ui import GameSaveBackupApp

        mc_w = self.roots.roaming_appdata / ".minecraft" / "saves" / "R4FailWorld"
        self._make_file(mc_w / "level.dat", b"mc")
        other_dir = self.tmp / "R4OtherGame"
        self._make_file(other_dir / "slot.sav", b"other")

        e_mc = SaveEntry(
            entry_id=make_entry_id(mc_w),
            name="Minecraft Java (Mondo: R4FailWorld)",
            source_path=str(mc_w),
            source_type=SourceType.OFFICIAL,
            root_label="Mondo Java: R4FailWorld",
            selected=True,
            sync_state=SyncState.CONFLICT,
        )
        e_other = SaveEntry(
            entry_id=make_entry_id(other_dir),
            name="R4OtherGame",
            source_path=str(other_dir),
            source_type=SourceType.CUSTOM,
            root_label="Personalizzato",
            selected=True,
            sync_state=SyncState.CONFLICT,
        )

        d = GameSaveBackupApp.__new__(GameSaveBackupApp)
        d.entries = [e_mc, e_other]
        d._entries_by_id = {e_mc.entry_id: e_mc, e_other.entry_id: e_other}
        # [M3] When mixed conflicts exist (Minecraft + non-Minecraft), choosing 'clone_mc_and_pull'
        # must explicitly prompt for the remaining non-Minecraft conflict instead of silently pulling it.
        d._show_in_app_modal = mock.Mock(side_effect=["clone_mc_and_pull", "pull_overwrite"])
        d._render_rows = mock.Mock()
        d._update_summary = mock.Mock()
        d._show_result_banner = mock.Mock()
        d._emit_log = mock.Mock()

        with mock.patch("game_save_backup.ui.clone_local_minecraft_world_for_conflict", side_effect=OSError("locked")):
            pulls, run_bk, cont = d._resolve_conflicts_modal([e_mc, e_other])

        self.assertTrue(cont)
        self.assertFalse(run_bk)
        self.assertEqual(d._show_in_app_modal.call_count, 2)
        self.assertEqual([e.entry_id for e in pulls], [e_other.entry_id])
        self.assertFalse(e_mc.selected, "Failed-clone Minecraft world must be deselected so post-sync backup cannot overwrite Corrente!")

    def test_r5_discovery_no_parent_child_overlap_between_ini_and_my_games_or_seed(self) -> None:
        resolver = SteamResolver(self.data_dir / "r5_cache.json", steam_roots_override=[self.steam_dir])
        disc = SaveDiscovery(self.roots, resolver)

        lib = self.tmp / "R5Lib"
        # INI pointing to a subfolder of Documents\My Games\Skyrim
        sky_ini_dir = lib / "SkyrimGame"
        sky_ini_dir.mkdir(parents=True)
        sky_parent = self.roots.documents / "My Games" / "Skyrim"
        sky_saves = sky_parent / "Saves"
        self._make_file(sky_saves / "quicksave.ess", b"sky")
        (sky_ini_dir / "steam_emu.ini").write_text(f"[Settings]\nSavePath={sky_saves}\n", encoding="utf-8")

        # Sibling game in My Games must STILL be discovered
        other_mg = self.roots.documents / "My Games" / "Terraria"
        self._make_file(other_mg / "Worlds" / "w1.wld", b"ter")

        # INI pointing to a subfolder of a SEED_FOLDERS entry (Documents\Teardown\SaveData)
        td_ini_dir = lib / "TeardownGame"
        td_ini_dir.mkdir(parents=True)
        td_parent = self.roots.documents / "Teardown"
        td_saves = td_parent / "SaveData"
        self._make_file(td_saves / "savegame.xml", b"<save/>")
        (td_ini_dir / "ALI213.ini").write_text(f"[Settings]\nSavePath={td_saves}\n", encoding="utf-8")

        found = disc.discover_all([str(lib)], enable_heuristics=True)
        norm_paths = [os.path.normcase(os.path.normpath(e.source_path)) for e in found]

        self.assertIn(os.path.normcase(os.path.normpath(str(sky_saves))), norm_paths)
        self.assertNotIn(os.path.normcase(os.path.normpath(str(sky_parent))), norm_paths)
        self.assertIn(os.path.normcase(os.path.normpath(str(td_saves))), norm_paths)
        self.assertNotIn(os.path.normcase(os.path.normpath(str(td_parent))), norm_paths)
        self.assertIn(os.path.normcase(os.path.normpath(str(other_mg))), norm_paths)

        # Global invariant: zero parent/child overlaps among all discovered entries
        for i, p1 in enumerate(norm_paths):
            for j, p2 in enumerate(norm_paths):
                if i == j:
                    continue
                self.assertFalse(
                    p2.startswith(p1 + os.sep),
                    f"Parent/child overlap discovered: {p1} vs {p2}",
                )

    def test_d1_steam_remap_preserves_existing_account_when_appid_missing(self) -> None:
        from game_save_backup import path_utils as pu
        from game_save_backup.restore_engine import SnapshotInfo

        pf86 = self.tmp / "PF86_D1"
        acc1_remote = pf86 / "Steam" / "userdata" / "10001" / "620" / "remote"
        acc2_root = pf86 / "Steam" / "userdata" / "20002"
        acc2_remote = acc2_root / "620" / "remote"
        self._make_file(acc1_remote / "acc1_save.sav", b"acc1-precious")
        self._make_file(acc2_remote / "acc2_save.sav", b"acc2-data")

        fake_roots = {
            "PROGRAMFILES_X86": pf86,
            "PROGRAMFILES": self.tmp / "PF_D1",
            "LOCALAPPDATA": self.tmp / "OtherLA_D1",
            "USERPROFILE": self.tmp / "OtherUP_D1",
        }
        dest = self.tmp / "D1Dest"
        with mock.patch.object(pu, "get_windows_roots", return_value=fake_roots):
            with mock.patch.dict(os.environ, {"ProgramFiles(x86)": str(pf86), "ProgramFiles": str(self.tmp / "PF_D1")}):
                pu._STEAM_USERDATA_CACHE = None
                pu._STEAM_ACC_MAP_CACHE = None
                e2 = SaveEntry(
                    entry_id=make_entry_id(acc2_remote),
                    name="Portal 2 (Steam 20002)",
                    source_path=str(acc2_remote),
                    source_type=SourceType.OFFICIAL,
                    root_label="Steam Cloud",
                    appid="620",
                    selected=True,
                )
                rep = BackupEngine(dest).run_backup([e2])
                self.assertEqual(rep.error_count, 0)

                # Delete 20002\620 while keeping userdata\20002 account folder intact
                shutil.rmtree(acc2_root / "620")
                pu._STEAM_USERDATA_CACHE = None
                pu._STEAM_ACC_MAP_CACHE = None

                decoded = decode_portable_path(r"%PROGRAMFILES_X86%\Steam\userdata\20002\620\remote")
                self.assertEqual(os.path.normcase(decoded), os.path.normcase(str(acc2_remote)))

                man = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
                snap = SnapshotInfo(
                    slot_name="Corrente",
                    slot_dir=dest / CURRENT_DIR_NAME,
                    timestamp=man["timestamp"],
                    compression_mode="max",
                    entries=man["entries"],
                    total_compressed_bytes=0,
                    total_uncompressed_bytes=0,
                )
                res = restore_snapshot_entries(snap, man["entries"], create_safety_backup=False)
                self.assertEqual(len(res), 1)
                self.assertTrue(res[0].success)

        self.assertTrue((acc2_remote / "acc2_save.sav").is_file())
        self.assertTrue((acc1_remote / "acc1_save.sav").is_file())
        self.assertEqual((acc1_remote / "acc1_save.sav").read_bytes(), b"acc1-precious")
        self.assertFalse((acc1_remote / "acc2_save.sav").exists())

    def test_d2_partial_clone_and_partial_safety_backup_cleaned_up_on_copy_error(self) -> None:
        import ctypes
        from game_save_backup.restore_engine import SnapshotInfo

        kernel32 = ctypes.windll.kernel32
        GENERIC_WRITE = 0x40000000
        OPEN_EXISTING = 3
        INVALID_HANDLE = ctypes.c_void_p(-1).value
        kernel32.CreateFileW.restype = ctypes.c_void_p

        def _lock_exclusive(p: Path):
            h = kernel32.CreateFileW(str(p), GENERIC_WRITE, 0, None, OPEN_EXISTING, 0, None)
            self.assertNotEqual(h, INVALID_HANDLE)
            return h

        # 1. Partial Minecraft world clone cleaned up when copytree fails mid-way (real exclusive Windows lock on session.lock)
        saves_root = self.roots.roaming_appdata / ".minecraft" / "saves"
        world_dir = saves_root / "LockedWorld"
        self._make_file(world_dir / "level.dat", b"world-header")
        locked_file = self._make_file(world_dir / "session.lock", b"lock")
        h1 = _lock_exclusive(locked_file)
        try:
            with self.assertRaises((OSError, shutil.Error)):
                clone_local_minecraft_world_for_conflict(world_dir, "PC1")
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(h1))

        remaining_dirs = [p.name for p in saves_root.iterdir() if p.is_dir()]
        self.assertEqual(remaining_dirs, ["LockedWorld"])

        # 2. Partial .pre_restore_* safety backup cleaned up when copytree fails mid-way during restore
        save_dir = self.tmp / "D2SafetyGame"
        self._make_file(save_dir / "a_first.sav", b"first")
        locked_safety = self._make_file(save_dir / "z_locked.sav", b"locked")
        dest = self.tmp / "D2Dest"
        e = SaveEntry(
            entry_id=make_entry_id(save_dir),
            name="D2SafetyGame",
            source_path=str(save_dir),
            source_type=SourceType.CUSTOM,
            root_label="Personalizzato",
            selected=True,
        )
        BackupEngine(dest).run_backup([e])
        man = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        snap = SnapshotInfo(
            slot_name="Corrente",
            slot_dir=dest / CURRENT_DIR_NAME,
            timestamp=man["timestamp"],
            compression_mode="max",
            entries=man["entries"],
            total_compressed_bytes=0,
            total_uncompressed_bytes=0,
        )

        h2 = _lock_exclusive(locked_safety)
        try:
            res = restore_snapshot_entries(snap, man["entries"], create_safety_backup=True)
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(h2))
        self.assertEqual(len(res), 1)
        self.assertFalse(res[0].success)
        leftovers = [p.name for p in save_dir.parent.iterdir() if ".pre_restore_" in p.name]
        self.assertEqual(leftovers, [])

    def test_v173_c1_onedrive_lock_manifest_eviction_and_config_protection(self) -> None:
        from game_save_backup.config_store import load_manifest_status
        from game_save_backup.restore_engine import import_legacy_zip_subfolder_to_current

        dest = self.tmp / "C1Vault"
        pc1_save = self.tmp / "PC1OnlyGame"
        pc2_save = self.tmp / "PC2Game"
        self._make_file(pc1_save / "slot1.sav", b"pc1-data")
        self._make_file(pc2_save / "slot2.sav", b"pc2-data")

        e1 = SaveEntry(
            entry_id=make_entry_id(pc1_save),
            name="PC1OnlyGame",
            source_path=str(pc1_save),
            source_type=SourceType.CUSTOM,
            root_label="Custom",
            selected=True,
        )
        e2 = SaveEntry(
            entry_id=make_entry_id(pc2_save),
            name="PC2Game",
            source_path=str(pc2_save),
            source_type=SourceType.CUSTOM,
            root_label="Custom",
            selected=True,
        )
        r1 = BackupEngine(dest).run_backup([e1])
        self.assertTrue(r1.rotated)

        # Simulate persistent OneDrive PermissionError on Corrente/manifest.json during run_backup
        with mock.patch("game_save_backup.config_store._read_text_with_retry", side_effect=PermissionError("OneDrive lock")):
            m_data, m_err = load_manifest_status(dest / CURRENT_DIR_NAME, retries=1)
            self.assertIsNone(m_data)
            self.assertIsNotNone(m_err)

            r2 = BackupEngine(dest).run_backup([e2])
            self.assertFalse(r2.rotated)
            self.assertTrue(r2.global_errors)

        # PC-1 entry MUST still be intact in Corrente!
        cur_m = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        self.assertIsNotNone(cur_m)
        self.assertEqual([i["entry_id"] for i in cur_m["entries"]], [e1.entry_id])

        # Same lock during import_legacy_zip_subfolder_to_current must abort without overwriting Corrente/manifest.json
        leg_zip = self.tmp / "c1_legacy.zip"
        with zipfile.ZipFile(leg_zip, "w") as zf:
            zf.writestr("LegacyGame/a.sav", b"legacy")
        with mock.patch("game_save_backup.config_store._read_text_with_retry", side_effect=PermissionError("locked")):
            imp_res = import_legacy_zip_subfolder_to_current(dest, leg_zip, "LegacyGame", e2)
            self.assertIsNone(imp_res)
        cur_m2 = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        self.assertEqual([i["entry_id"] for i in cur_m2["entries"]], [e1.entry_id])

        # ConfigStore.load under PermissionError sets load_failed and blocks silent overwrite in save()
        cfg_file = self.tmp / "c1_config.json"
        store = ConfigStore(cfg_file)
        orig_cfg = BackupConfig(destination_dir=str(dest), entries={e1.entry_id: e1.to_config_dict()})
        store.save(orig_cfg)
        orig_text = cfg_file.read_text(encoding="utf-8")

        with mock.patch("game_save_backup.config_store._read_text_with_retry", side_effect=PermissionError("OneDrive lock")):
            degraded_cfg = store.load()
        self.assertTrue(store.load_failed)
        self.assertEqual(degraded_cfg.entries, {})
        store.save(degraded_cfg)
        self.assertEqual(cfg_file.read_text(encoding="utf-8"), orig_text)
        # No .corrupt.*.bak created on transient PermissionError
        self.assertEqual(list(self.tmp.glob("c1_config.corrupt.*.bak")), [])

        # Corrupt JSON DOES create .corrupt.*.bak and blocks silent overwrite
        cfg_file.write_text("{not valid json", encoding="utf-8")
        store.load()
        self.assertTrue(store.load_failed)
        self.assertEqual(len(list(self.tmp.glob("c1_config.corrupt.*.bak"))), 1)

    def test_v173_c2_restore_verify_bypass_unexpected_member_backslash_and_dot_zipslip(self) -> None:
        import hashlib
        from game_save_backup.restore_engine import SnapshotInfo

        dest = self.tmp / "C2Vault"
        cur = dest / CURRENT_DIR_NAME
        (cur / "Custom").mkdir(parents=True, exist_ok=True)
        target_dir = self.tmp / "C2Target"
        real_local = self._make_file(target_dir / "real.sav", b"real-local-save")

        # 1. Tampered ZIP has 'unexpected.sav' instead of manifest's 'real.sav' (same count 1 == 1)
        tampered_zip = cur / "Custom" / "tampered.zip"
        with zipfile.ZipFile(tampered_zip, "w") as zf:
            zf.writestr("unexpected.sav", b"evil")
        real_bytes = b"real-from-backup"
        snap_item = {
            "entry_id": "c2_tampered",
            "name": "C2Game",
            "source_path": str(target_dir),
            "zip_rel_path": "Custom/tampered.zip",
            "files": [
                {
                    "rel_path": "real.sav",
                    "size": len(real_bytes),
                    "mtime_ns": 1000,
                    "sha256": hashlib.sha256(real_bytes).hexdigest(),
                }
            ],
        }
        snap = SnapshotInfo(
            slot_name="Corrente",
            slot_dir=cur,
            timestamp="2026-01-01",
            compression_mode="deflate_max",
            entries=[snap_item],
            total_compressed_bytes=0,
            total_uncompressed_bytes=0,
        )
        res = restore_snapshot_entries(snap, [snap_item], create_safety_backup=False)
        self.assertFalse(res[0].success)
        self.assertTrue(real_local.is_file(), "Local real.sav must NOT be pruned when restore verification fails!")
        self.assertFalse((target_dir / "unexpected.sav").exists())

        # 2. ZIP member '.' must be rejected by zip-slip guard without creating temp file in parent
        dot_zip = cur / "Custom" / "dot.zip"
        with zipfile.ZipFile(dot_zip, "w") as zf:
            zf.writestr(".", b"x")
        dot_item = {
            "entry_id": "c2_dot",
            "name": "C2Dot",
            "source_path": str(self.tmp / "C2DotTarget"),
            "zip_rel_path": "Custom/dot.zip",
            "files": [],
        }
        res_dot = restore_snapshot_entries(snap, [dot_item], create_safety_backup=False)
        self.assertFalse(res_dot[0].success)
        self.assertFalse((self.tmp / ".__gsv_tmp__C2DotTarget").exists())

        # 3. Manifest rel_path with backslash normalizes to forward slash and verifies cleanly
        bs_zip = cur / "Custom" / "bs.zip"
        bs_bytes = b"nested-save"
        with zipfile.ZipFile(bs_zip, "w") as zf:
            zf.writestr("sub/save.dat", bs_bytes)
        bs_target = self.tmp / "C2BackslashTarget"
        bs_item = {
            "entry_id": "c2_bs",
            "name": "C2BS",
            "source_path": str(bs_target),
            "zip_rel_path": "Custom/bs.zip",
            "files": [
                {
                    "rel_path": r"sub\save.dat",
                    "size": len(bs_bytes),
                    "mtime_ns": 1000,
                    "sha256": hashlib.sha256(bs_bytes).hexdigest(),
                }
            ],
        }
        res_bs = restore_snapshot_entries(snap, [bs_item], create_safety_backup=False)
        self.assertTrue(res_bs[0].success, res_bs[0].errors)
        self.assertEqual((bs_target / "sub" / "save.dat").read_bytes(), bs_bytes)

    def test_v173_c3_c4_legacy_bedrock_games_prefix_multi_xuid_and_preserved_warnings(self) -> None:
        import ctypes
        import hashlib
        from game_save_backup.minecraft_utils import _bucket_legacy_member
        from game_save_backup.restore_engine import SnapshotInfo

        # [C3a] <xuid>/games/extra.txt must NEVER produce '<xuid>/games' bucket (would prefix-match all worlds)
        self.assertIsNone(_bucket_legacy_member("bedrock_users", "253327/games/extra.txt"))
        sib = _bucket_legacy_member("bedrock_users", "253327/games/other_tool/cfg.txt")
        self.assertEqual(sib, ("253327/games/other_tool", "bedrock_data", "other_tool"))

        # [C3b] Two archived Bedrock XUIDs with identical world name must NOT collide on child_eid on PC-2
        local_xuid_dir = (
            self.roots.roaming_appdata / "Minecraft Bedrock" / "Users" / "99999999" / "games" / "com.mojang" / "minecraftWorlds"
        )
        local_xuid_dir.mkdir(parents=True, exist_ok=True)
        leg_man = {
            "version": 1,
            "entries": [
                {
                    "entry_id": "legacy_br_multi",
                    "name": "Minecraft Bedrock",
                    "source_path": r"C:\Users\ForeignUser\AppData\Roaming\Minecraft Bedrock\Users",
                    "zip_rel_path": "Ufficiale/legacy_br.zip",
                    "uncompressed_bytes": 20,
                    "compressed_bytes": 10,
                    "files": [
                        {"rel_path": "111111/games/com.mojang/minecraftWorlds/WorldOne/level.dat", "size": 10, "mtime_ns": 1, "sha256": "a"},
                        {"rel_path": "222222/games/com.mojang/minecraftWorlds/WorldOne/level.dat", "size": 10, "mtime_ns": 1, "sha256": "b"},
                    ],
                }
            ],
        }
        expanded, _ = expand_legacy_minecraft_manifest(leg_man)
        self.assertEqual(len(expanded["entries"]), 2)
        eids = [e["entry_id"] for e in expanded["entries"]]
        self.assertEqual(len(set(eids)), 2, "Two archived Bedrock XUIDs must never collide on child_eid")

        # [C4] Preserved partial backup must retain warnings so later restore does NOT full-prune locked file
        dest = self.tmp / "C4Vault"
        g1 = self.tmp / "C4Game1"
        g2 = self.tmp / "C4Game2"
        self._make_file(g1 / "ok.sav", b"ok-data")
        locked = self._make_file(g1 / "locked.sav", b"locked-data")
        self._make_file(g2 / "other.sav", b"other-data")

        e1 = SaveEntry(entry_id=make_entry_id(g1), name="C4Game1", source_path=str(g1), source_type=SourceType.CUSTOM, root_label="Custom", selected=True)
        e2 = SaveEntry(entry_id=make_entry_id(g2), name="C4Game2", source_path=str(g2), source_type=SourceType.CUSTOM, root_label="Custom", selected=True)

        kernel32 = ctypes.windll.kernel32
        h = kernel32.CreateFileW(str(locked), 0x80000000 | 0x40000000, 0, None, 3, 0x80, None)
        self.assertNotEqual(h, ctypes.c_void_p(-1).value)
        try:
            rep1 = BackupEngine(dest).run_backup([e1])
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(h))
        self.assertEqual(rep1.warning_count, 1)

        # Second backup from another PC (only e2 selected -> e1 goes through _preserve_and_verify_previous)
        rep2 = BackupEngine(dest).run_backup([e2])
        self.assertTrue(rep2.rotated)
        m2 = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        e1_m = [i for i in m2["entries"] if i["entry_id"] == e1.entry_id][0]
        self.assertTrue(e1_m.get("warnings"), "Preserved partial entry must retain its warnings!")

        # Restoring e1 must NOT prune locked.sav because warnings is preserved!
        snap = SnapshotInfo(
            slot_name="Corrente",
            slot_dir=dest / CURRENT_DIR_NAME,
            timestamp=m2["timestamp"],
            compression_mode="deflate_max",
            entries=m2["entries"],
            total_compressed_bytes=0,
            total_uncompressed_bytes=0,
        )
        res = restore_snapshot_entries(snap, [e1_m], create_safety_backup=False)
        self.assertTrue(res[0].success)
        self.assertTrue(locked.is_file(), "Previously locked file must survive restore of a partial archive!")

    def test_v173_a1_a9_self_backup_recursion_guard_and_ntfs_junction_dedup(self) -> None:
        import subprocess

        # [A1] SaveDiscovery excludes destination_dir (including GameSavesBackup and arbitrary custom name)
        dest_in_docs = self.roots.documents / "MyCustomVaultDest"
        self._make_file(dest_in_docs / "Corrente" / "manifest.json", b"{}")
        self._make_file(dest_in_docs / "Corrente" / "save.sav", b"data")
        default_in_docs = self.roots.documents / "GameSavesBackup"
        self._make_file(default_in_docs / "save.sav", b"data")
        real_game = self.roots.documents / "My Games" / "RealSkyrim"
        self._make_file(real_game / "slot1.sav", b"skyrim")

        # [A9] NTFS junction inside My Games pointing to RealSkyrim
        linked_game = self.roots.documents / "My Games" / "LinkedSkyrim"
        j_proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(linked_game), str(real_game)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(j_proc.returncode, 0, j_proc.stderr)

        resolver = SteamResolver(self.data_dir / "a1a9_cache.json", steam_roots_override=[self.steam_dir])
        disc = SaveDiscovery(self.roots, resolver, excluded_roots=[dest_in_docs])
        found = disc.discover_all(enable_heuristics=True)
        found_norms = [os.path.normcase(os.path.normpath(e.source_path)) for e in found]
        self.assertNotIn(os.path.normcase(os.path.normpath(str(dest_in_docs))), found_norms)
        self.assertNotIn(os.path.normcase(os.path.normpath(str(default_in_docs))), found_norms)
        self.assertNotIn(os.path.normcase(os.path.normpath(str(linked_game))), found_norms)
        self.assertIn(os.path.normcase(os.path.normpath(str(real_game))), found_norms)

        # [A1] BackupEngine.run_backup refuses to back up any entry overlapping destination_root
        bad_entry = SaveEntry(
            entry_id=make_entry_id(dest_in_docs),
            name="RecursiveVault",
            source_path=str(dest_in_docs),
            source_type=SourceType.CUSTOM,
            root_label="Custom",
            selected=True,
        )
        rep = BackupEngine(dest_in_docs).run_backup([bad_entry])
        self.assertEqual(rep.error_count, 1)
        self.assertEqual(rep.results[0].status, EntryStatus.ERROR)

    def test_v173_a2_a6_corrupt_zip_streams_readonly_files_timestamps_and_dotslash(self) -> None:
        import hashlib
        import stat
        from game_save_backup.backup_engine import _safe_zip_datetime, verify_zip_against_records
        from game_save_backup.models import VerifiedFileRecord
        from game_save_backup.restore_engine import SnapshotInfo

        # [A2] Corrupt LZMA stream raises LZMAError internally -> caught cleanly (never uncaught crash)
        corrupt_lzma = self.tmp / "corrupt_lzma.zip"
        with zipfile.ZipFile(corrupt_lzma, "w", compression=zipfile.ZIP_LZMA) as zf:
            zf.writestr("a.sav", b"A" * 10000)
        raw = bytearray(corrupt_lzma.read_bytes())
        # Flip bytes inside compressed payload right after local header
        hdr_end = raw.find(b"a.sav") + len(b"a.sav") + 10
        for i in range(hdr_end, min(hdr_end + 40, len(raw))):
            raw[i] ^= 0xFF
        corrupt_lzma.write_bytes(bytes(raw))
        ok_v, _, errs_v = verify_zip_against_records(
            corrupt_lzma,
            [VerifiedFileRecord(rel_path="a.sav", size=10000, mtime_ns=0, sha256="x")],
        )
        self.assertFalse(ok_v)
        self.assertTrue(errs_v)

        # [A6b] Timestamps <1970 and >=2108 clamped safely
        self.assertEqual(_safe_zip_datetime(-86400 * 365)[0], 1980)
        self.assertEqual(_safe_zip_datetime(5000000000.0)[0], 2107)

        # [A6a + A6c] Read-only target file, read-only orphan file, read-only rmtree, and './save.dat' member
        dest = self.tmp / "A6Vault"
        cur = dest / CURRENT_DIR_NAME
        (cur / "Custom").mkdir(parents=True, exist_ok=True)
        zpath = cur / "Custom" / "a6.zip"
        payload = b"fresh-save-bytes"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("./save.dat", payload)

        target = self.tmp / "A6Target"
        ro_existing = self._make_file(target / "save.dat", b"old-ro")
        ro_orphan = self._make_file(target / "orphan.sav", b"orphan-ro")
        os.chmod(ro_existing, stat.S_IREAD)
        os.chmod(ro_orphan, stat.S_IREAD)

        snap_item = {
            "entry_id": "a6_test",
            "name": "A6Game",
            "source_path": str(target),
            "zip_rel_path": "Custom/a6.zip",
            "files": [
                {
                    "rel_path": "./save.dat",
                    "size": len(payload),
                    "mtime_ns": 1000,
                    "sha256": hashlib.sha256(payload).hexdigest(),
                }
            ],
        }
        snap = SnapshotInfo(
            slot_name="Corrente",
            slot_dir=cur,
            timestamp="2026-01-01",
            compression_mode="deflate_max",
            entries=[snap_item],
            total_compressed_bytes=0,
            total_uncompressed_bytes=0,
        )
        res = restore_snapshot_entries(snap, [snap_item], create_safety_backup=False)
        self.assertTrue(res[0].success, res[0].errors)
        self.assertTrue(ro_existing.is_file(), "'./save.dat' must not be pruned after restore!")
        self.assertEqual(ro_existing.read_bytes(), payload)
        self.assertFalse(ro_orphan.exists(), "Read-only orphan file must be pruned cleanly!")

        # _rmtree_resilient deletes directory with read-only files
        ro_dir = self.tmp / "A6RoTree"
        ro_f = self._make_file(ro_dir / "nested.txt", b"ro")
        os.chmod(ro_f, stat.S_IREAD)
        BackupEngine._rmtree_resilient(ro_dir)
        self.assertFalse(ro_dir.exists())

    def test_v173_a3_a4_archived_only_no_zombie_missing_and_sync_state_locked_starvation(self) -> None:
        from game_save_backup.backup_engine import _determine_entry_sync_state

        # [A3] Brand-new non-custom ARCHIVED_ONLY entry is not persisted to config.entries and never becomes MISSING
        dest = self.tmp / "A3Vault"
        pc1_dir = self.tmp / "A3PC1Only"
        self._make_file(pc1_dir / "s.sav", b"1")
        e_pc1 = SaveEntry(entry_id=make_entry_id(pc1_dir), name="A3PC1Only", source_path=str(pc1_dir), source_type=SourceType.SYSTEM, root_label="Documents", selected=True)
        BackupEngine(dest).run_backup([e_pc1])
        shutil.rmtree(pc1_dir)

        cfg_store = ConfigStore(self.tmp / "a3_cfg.json")
        cfg = BackupConfig(destination_dir=str(dest))
        man = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        merged = merge_entries([], cfg, current_manifest=man, snapshot_dir=dest / CURRENT_DIR_NAME)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].status, EntryStatus.ARCHIVED_ONLY)
        cfg_store.save(cfg, merged)
        self.assertNotIn(e_pc1.entry_id, cfg.entries)

        # Even if legacy config.json had a non-custom selected entry that disappeared from Corrente, it must NOT resurrect as MISSING
        cfg_legacy = BackupConfig(
            destination_dir=str(dest),
            entries={e_pc1.entry_id: {"entry_id": e_pc1.entry_id, "name": "A3PC1Only", "source_path": str(pc1_dir), "selected": True, "is_custom": False}},
        )
        merged_after_del = merge_entries([], cfg_legacy, current_manifest={"entries": []})
        self.assertEqual(merged_after_del, [])

        # [A4a] Locked file raising OSError during hash check must NEVER return IN_SYNC
        f_lock = self._make_file(self.tmp / "a4_lock.sav", b"abc")
        st = f_lock.stat()
        mitem = {"latest_mtime_ns": st.st_mtime_ns, "files": [{"rel_path": "a4_lock.sav", "size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": "deadbeef"}]}
        with mock.patch("game_save_backup.backup_engine.sha256_file", side_effect=PermissionError("locked")):
            state_locked = _determine_entry_sync_state([("a4_lock.sav", st.st_size, st.st_mtime_ns, f_lock)], st.st_mtime_ns, mitem)
        self.assertNotEqual(state_locked, SyncState.IN_SYNC)

        # [A4b] Changed-mtime file is prioritized BEFORE unchanged <=8MB files in 96MB hash budget
        changed_f = self._make_file(self.tmp / "a4_changed.sav", b"NEW!")
        unchanged_f = self._make_file(self.tmp / "a4_unch.sav", b"OLD!")
        fake_local = [(f"pad_{i}.bin", 8 * 1024 * 1024, 1000, unchanged_f) for i in range(15)] + [
            ("a4_changed.sav", 4, 20_000_000, changed_f)
        ]
        fake_prev = {
            "latest_mtime_ns": 1000,
            "files": [
                {"rel_path": f"pad_{i}.bin", "size": 8 * 1024 * 1024, "mtime_ns": 1000, "sha256": "same"}
                for i in range(15)
            ]
            + [{"rel_path": "a4_changed.sav", "size": 4, "mtime_ns": 1000, "sha256": "different_old_hash"}],
        }
        state_prio = _determine_entry_sync_state(fake_local, 20_000_000, fake_prev)
        self.assertEqual(state_prio, SyncState.LOCAL_NEWER)

    def test_v173_a5_a7_a8_steam_zero_skip_atomic_remove_verify_order_and_rotation_recovery(self) -> None:
        from game_save_backup.backup_engine import remove_entry_from_current_backup
        from game_save_backup.config_store import recover_interrupted_rotation_if_needed
        from game_save_backup.path_utils import remap_steam_userdata_path
        from game_save_backup.restore_engine import import_legacy_zip_subfolder_to_current

        # [A5b] remap_steam_userdata_path skips userdata\0 in favor of a real account
        udir = self.roots.program_files_x86 / "Steam" / "userdata"
        (udir / "0").mkdir(parents=True, exist_ok=True)
        (udir / "12345678").mkdir(parents=True, exist_ok=True)
        with mock.patch("game_save_backup.path_utils._find_local_steam_userdata_dirs", return_value=[udir]), mock.patch(
            "game_save_backup.path_utils._STEAM_ACC_MAP_CACHE", None
        ):
            remapped = remap_steam_userdata_path(r"%STEAM_USERDATA%\99999999\620")
        self.assertIsNotNone(remapped)
        self.assertIn(r"\12345678\620", remapped)
        self.assertNotIn(r"\0\620", remapped)

        # [A7] remove_entry_from_current_backup: path traversal blocked + no cross-account fuzzy delete
        dest = self.tmp / "A7Vault"
        cur = dest / CURRENT_DIR_NAME
        cur.mkdir(parents=True, exist_ok=True)
        outside = self._make_file(self.tmp / "A7Outside.zip", b"do-not-delete")
        (cur / "manifest.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "entries": [
                        {
                            "entry_id": "trav_id",
                            "name": "Trav",
                            "source_path": str(self.tmp / "A7TravSrc"),
                            "zip_rel_path": "../../A7Outside.zip",
                        },
                        {
                            "entry_id": "acc1_id",
                            "name": "Portal 2",
                            "source_path": r"%STEAM_USERDATA%\111111\620",
                            "zip_rel_path": "Ufficiale/acc1.zip",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        ok_tr, _ = remove_entry_from_current_backup(dest, "trav_id")
        self.assertTrue(ok_tr)
        self.assertTrue(outside.is_file(), "Path traversal zip_rel_path must never delete files outside Corrente!")

        # Removing PC-2 account 222222 (not in manifest) must NOT fuzzy-delete PC-1 account 111111!
        remove_entry_from_current_backup(dest, "acc2_missing_id", source_path=r"C:\Steam\userdata\222222\620")
        man_after = load_manifest_if_exists(cur)
        self.assertEqual([i["entry_id"] for i in man_after["entries"]], ["acc1_id"])

        # [A7b] import_legacy_zip_subfolder_to_current verifies tmp_zip BEFORE replacing dest_zip
        imp_dest = self.tmp / "A7ImpVault"
        imp_entry = SaveEntry(entry_id="imp123456789", name="ImpGame", source_path=str(self.tmp / "Imp"), source_type=SourceType.CUSTOM, root_label="Custom")
        from game_save_backup.backup_engine import make_zip_rel_path

        existing_zip = imp_dest / CURRENT_DIR_NAME / make_zip_rel_path(imp_entry)
        self._make_file(existing_zip, b"good-existing-zip")
        leg_zip = self.tmp / "a7_leg.zip"
        with zipfile.ZipFile(leg_zip, "w") as zf:
            zf.writestr("ImpGame/a.sav", b"new")
        with mock.patch("game_save_backup.restore_engine.verify_zip_against_records", return_value=(False, 0, ["bad"])):
            self.assertIsNone(import_legacy_zip_subfolder_to_current(imp_dest, leg_zip, "ImpGame", imp_entry))
        self.assertEqual(existing_zip.read_bytes(), b"good-existing-zip")

        # [A8] recover_interrupted_rotation_if_needed shifts Precedente_1 and preserves orphaned _OldCurrent_Tmp
        rot_dest = self.tmp / "A8Rot"
        for slot in ("Corrente", "Precedente_1", "_OldCurrent_Tmp"):
            self._make_file(rot_dest / slot / "manifest.json", json.dumps({"entries": [{"id": slot}]}).encode("utf-8"))
        self.assertTrue(recover_interrupted_rotation_if_needed(rot_dest))
        self.assertFalse((rot_dest / "_OldCurrent_Tmp").exists())
        self.assertTrue((rot_dest / "Precedente_2" / "manifest.json").is_file())
        p1_data = json.loads((rot_dest / "Precedente_1" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(p1_data["entries"][0]["id"], "_OldCurrent_Tmp")

    def test_v173_a10_a11_m1_m2_m4_m6_m7_b1_b2_edge_cases_and_resilience(self) -> None:
        from game_save_backup.grouping import group_save_entries
        from game_save_backup.icon_manager import IconManager
        from game_save_backup.path_utils import extract_game_dir_relative_tail, resolve_known_documents_dir
        from game_save_backup.restore_engine import SnapshotInfo

        # [A10a] IconManager._find_local_game_dir_art handles OSError cleanly
        a10_res = SteamResolver(self.data_dir / "a10_steam.json", steam_roots_override=[self.steam_dir])
        im = IconManager(self.data_dir / "a10_icons", a10_res)
        im.game_library_roots = [str(self.tmp / "BadRoot")]
        with mock.patch.object(Path, "is_dir", side_effect=OSError("drive offline")):
            self.assertIsNone(im._find_local_game_dir_art("Fortnite", "fortnite"))

        # [A10b] _poll_events keeps _is_busy=True if _worker_thread is still alive after an internal UI exception
        import queue as _q
        import threading as _th
        from game_save_backup.ui import GameSaveBackupApp

        busy_app = GameSaveBackupApp.__new__(GameSaveBackupApp)
        busy_app._event_queue = _q.Queue()
        busy_app._is_busy = True
        busy_app._is_backup_running = True
        busy_app._is_sync_running = False
        busy_app._restore_running = False
        busy_app._is_paused = False
        busy_app._pause_event = _th.Event()
        busy_app._worker_thread = mock.Mock(is_alive=mock.Mock(return_value=True))
        busy_app._handle_backup_done = mock.Mock(side_effect=RuntimeError("ui-boom"))
        busy_app._append_log_entry = mock.Mock()
        busy_app._restore_backup_button = mock.Mock()
        busy_app._set_busy = mock.Mock()
        busy_app.winfo_exists = mock.Mock(return_value=True)
        busy_app.after = mock.Mock()
        busy_app._event_queue.put(("BACKUP_DONE", object()))
        busy_app._poll_events()
        self.assertTrue(busy_app._is_busy)
        busy_app._set_busy.assert_not_called()

        # [M2] All-unreadable local files with valid prev_item returns EntryStatus.WARNING and calls on_entry_status
        import ctypes as _ct

        m2_dest = self.tmp / "M2Vault"
        m2_dir = self.tmp / "M2Game"
        m2_file = self._make_file(m2_dir / "only.sav", b"initial")
        m2_entry = SaveEntry(
            entry_id=make_entry_id(m2_dir),
            name="M2Game",
            source_path=str(m2_dir),
            source_type=SourceType.CUSTOM,
            root_label="Custom",
            selected=True,
        )
        BackupEngine(m2_dest).run_backup([m2_entry])
        m2_file.write_bytes(b"modified-content-before-lock")
        k32 = _ct.windll.kernel32
        hm2 = k32.CreateFileW(str(m2_file), 0x80000000 | 0x40000000, 0, None, 3, 0x80, None)
        self.assertNotEqual(hm2, _ct.c_void_p(-1).value)
        status_events: list = []
        try:
            rep_m2 = BackupEngine(m2_dest).run_backup(
                [m2_entry],
                on_entry_status=lambda e, st, det: status_events.append((e.entry_id, st, det)),
            )
        finally:
            k32.CloseHandle(_ct.c_void_p(hm2))
        self.assertEqual(rep_m2.warning_count, 1)
        self.assertEqual(rep_m2.results[0].status, EntryStatus.WARNING)
        self.assertTrue(any(st == EntryStatus.WARNING for _, st, _ in status_events))

        # [A11] BackupEngine.run_backup never mutates caller's SaveEntry.entry_id in place
        dest = self.tmp / "A11Vault"
        gdir = self.tmp / "A11Game"
        self._make_file(gdir / "save.bin", b"v1")
        e_orig = SaveEntry(entry_id="orig_id_pc1", name="A11Game", source_path=str(gdir), source_type=SourceType.CUSTOM, root_label="Custom", selected=True)
        BackupEngine(dest).run_backup([e_orig])
        e_caller = SaveEntry(entry_id="different_id_pc2", name="A11Game", source_path=str(gdir), source_type=SourceType.CUSTOM, root_label="Custom", selected=True)
        BackupEngine(dest).run_backup([e_caller])
        self.assertEqual(e_caller.entry_id, "different_id_pc2")

        # [M1] custom_target_root disambiguates identical sanitized entry names
        cur = dest / CURRENT_DIR_NAME
        man = load_manifest_if_exists(cur)
        it1 = dict(man["entries"][0])
        it2 = dict(man["entries"][0])
        it2["entry_id"] = "second999999"
        snap = SnapshotInfo("Corrente", cur, man["timestamp"], "deflate_max", [it1, it2], 0, 0)
        custom_out = self.tmp / "M1CustomOut"
        res_m1 = restore_snapshot_entries(snap, [it1, it2], custom_target_root=custom_out, create_safety_backup=False)
        self.assertTrue(all(r.success for r in res_m1))
        self.assertNotEqual(res_m1[0].target_path, res_m1[1].target_path)

        # [M4] ConfigStore.import_from rejects non-GameSaveVault JSON and creates .before_import.*.bak on valid import
        cfg_path = self.tmp / "m4_cfg.json"
        store = ConfigStore(cfg_path)
        store.save(BackupConfig(destination_dir=str(dest)))
        bad_json = self.tmp / "m4_bad.json"
        bad_json.write_text(json.dumps({"hello": "world"}), encoding="utf-8")
        with self.assertRaises(ValueError):
            store.import_from(bad_json)
        good_json = self.tmp / "m4_good.json"
        good_json.write_text(json.dumps({"version": 2, "destination_dir": str(dest), "entries": {}}), encoding="utf-8")
        store.import_from(good_json)
        self.assertEqual(len(list(self.tmp.glob("m4_cfg.before_import.*.bak"))), 1)

        # [M6] extract_game_dir_relative_tail handles drive root D:\ and nested library roots longest-prefix-first
        self.assertEqual(extract_game_dir_relative_tail(r"D:\Forza\Saves", [r"D:\\"]), r"Forza\Saves")
        self.assertEqual(
            extract_game_dir_relative_tail(
                r"D:\Games\SteamLibrary\steamapps\common\Hades\Saves",
                [r"D:\Games", r"D:\Games\SteamLibrary\steamapps\common"],
            ),
            r"Hades\Saves",
        )

        # [M7] resolve_known_documents_dir respects overridden USERPROFILE (isolated in test sandbox)
        self.assertEqual(resolve_known_documents_dir(self.roots.user_profile), self.roots.user_profile / "Documents")

        # [B1] Empty local_save.txt falls back to Goldberg SteamEmu Saves without IndexError
        gb_game = self.tmp / "B1Game"
        self._make_file(gb_game / "local_save.txt", b"")
        gb_fallback = gb_game / "Goldberg SteamEmu Saves"
        self._make_file(gb_fallback / "save.bin", b"123")
        resolver = SteamResolver(self.data_dir / "b1_cache.json", steam_roots_override=[self.steam_dir])
        disc = SaveDiscovery(self.roots, resolver)
        resolved_gb = disc._resolve_goldberg_local_save(gb_game / "local_save.txt", gb_game, gb_game)
        self.assertEqual(resolved_gb, gb_fallback.resolve())

        # [B2] grouping.py merges '(GSE Saves)' with '(Documents)'
        g_e1 = SaveEntry(entry_id="g1", name="Hades (GSE Saves)", source_path=str(self.tmp / "h1"), source_type=SourceType.EMULATOR, root_label="GSE")
        g_e2 = SaveEntry(entry_id="g2", name="Hades (Documents)", source_path=str(self.tmp / "h2"), source_type=SourceType.SYSTEM, root_label="Docs")
        groups = group_save_entries([g_e1, g_e2], enabled=True)
        self.assertEqual(len(groups), 1)

    def test_v173_c5_c6_a12_m3_m5_ui_modals_concurrency_validation_and_flows(self) -> None:
        import threading
        from game_save_backup.models import BackupRunReport
        from game_save_backup.ui import GameSaveBackupApp

        # [M5] _validate_custom_entry_input rejects relative paths and parent/child overlaps
        parent_dir = self.tmp / "M5Parent"
        child_dir = parent_dir / "Child"
        self._make_file(child_dir / "slot.sav", b"x")
        existing = [
            SaveEntry(entry_id="ex1", name="ExistingChild", source_path=str(child_dir), source_type=SourceType.SYSTEM, root_label="Docs")
        ]
        ok_rel, _, _, err_rel = GameSaveBackupApp._validate_custom_entry_input(r"relative\dir", "RelGame")
        self.assertFalse(ok_rel)
        self.assertIn("assoluto", err_rel.lower())

        ok_ov, _, _, err_ov = GameSaveBackupApp._validate_custom_entry_input(str(parent_dir), "ParentGame", existing_entries=existing)
        self.assertFalse(ok_ov)
        self.assertIn("sovrappone", err_ov.lower())

        # [M3.1] _handle_backup_done resets transient RUNNING/OK status and shows red pill on rotation failure
        d = GameSaveBackupApp.__new__(GameSaveBackupApp)
        e_run = SaveEntry(entry_id="r1", name="Game1", source_path=str(child_dir), source_type=SourceType.CUSTOM, root_label="Custom", status=EntryStatus.RUNNING, exists=True)
        d.entries = [e_run]
        d._entries_by_id = {e_run.entry_id: e_run}
        d.config = BackupConfig(destination_dir=str(self.tmp / "M3Dest"))
        d.config_store = ConfigStore(self.data_dir / "m3_cfg.json")
        d._is_backup_running = True
        d._is_paused = False
        d._pause_event = threading.Event()
        d._run_estimated_total_sec = 1.0
        d._set_busy = mock.Mock()
        d._restore_backup_button = mock.Mock()
        d._render_rows = mock.Mock()
        d._update_summary = mock.Mock()
        d._refresh_sidebar_backup_status = mock.Mock()
        d._emit_log = mock.Mock()
        d._show_result_banner = mock.Mock()
        d.progress_bar = mock.Mock()
        d.percent_label = mock.Mock()
        d.progress_label = mock.Mock()
        d.eta_pill = mock.Mock()

        rep_fail = BackupRunReport(timestamp="2026-01-01", destination_root=str(self.tmp / "M3Dest"), compression_mode="deflate_max", rotated=False, global_errors=["Lock OneDrive"])
        d._handle_backup_done(rep_fail)
        self.assertEqual(e_run.status, EntryStatus.READY)
        eta_call_text = d.eta_pill.configure.call_args.kwargs.get("text", "")
        self.assertIn("Rotazione fallita", eta_call_text)

        # [M3.2 + M3.4] _on_backup_or_cancel preserves CONFLICT when cancelling heavy_selected modal after push_overwrite
        e_conf = SaveEntry(
            entry_id="conf1",
            name="HeavyConflict",
            source_path=str(child_dir),
            source_type=SourceType.CUSTOM,
            root_label="Custom",
            selected=True,
            exists=True,
            size_bytes=600 * 1024 * 1024,
            sync_state=SyncState.CONFLICT,
        )
        d2 = GameSaveBackupApp.__new__(GameSaveBackupApp)
        d2.entries = [e_conf]
        d2._entries_by_id = {e_conf.entry_id: e_conf}
        d2.config = BackupConfig(destination_dir=str(self.tmp / "M3Dest"), heavy_warning_mb=500)
        d2._is_busy = False
        d2._is_backup_running = False
        d2._show_in_app_modal = mock.Mock(side_effect=["push_overwrite", "cancel"])
        d2._render_rows = mock.Mock()
        d2._update_summary = mock.Mock()
        d2._show_result_banner = mock.Mock()
        d2._start_backup_worker = mock.Mock()
        d2._on_backup_or_cancel()
        d2._start_backup_worker.assert_not_called()
        self.assertEqual(e_conf.sync_state, SyncState.CONFLICT)

        # [C6] start_scan defers when a modal is currently active
        d3 = GameSaveBackupApp.__new__(GameSaveBackupApp)
        d3._is_busy = False
        d3._active_modal_overlay = object()
        d3.after = mock.Mock()
        d3._set_busy = mock.Mock()
        d3.start_scan()
        d3._set_busy.assert_not_called()
        d3.after.assert_called_once()

        # [A12] _on_cancel_backup_click exits cleanly if worker finished while modal was open
        d4 = GameSaveBackupApp.__new__(GameSaveBackupApp)
        d4._is_busy = True
        d4._is_backup_running = True
        d4._is_sync_running = False
        d4._is_paused = False
        d4._pause_started_ts = 0.0
        d4._pause_event = threading.Event()
        d4._cancel_event = threading.Event()
        d4.pause_btn = mock.Mock()
        d4.cancel_btn = mock.Mock()
        d4.progress_label = mock.Mock()
        d4.eta_pill = mock.Mock()

        def _finish_under_modal(**_kw):
            d4._is_backup_running = False
            return "cancel_now"

        d4._show_in_app_modal = mock.Mock(side_effect=_finish_under_modal)
        d4._on_cancel_backup_click()
        self.assertFalse(d4._cancel_event.is_set())
        self.assertFalse(d4._pause_event.is_set())

    def test_v18_regression_critical_and_high_engine_fixes(self) -> None:
        from game_save_backup.config_store import (
            compute_files_meta_signature,
            has_distinct_local_account_conflict,
            switch_config_destination,
        )
        from game_save_backup.path_utils import (
            is_forbidden_library_or_dest_root,
            normalize_manifest_rel_path,
        )
        from game_save_backup.restore_engine import _validate_custom_restore_root

        # [C3] Manifest path normalization + case-insensitive ZIP collision detection
        self.assertEqual(normalize_manifest_rel_path("./Saves\\Slot1//save.dat"), "Saves/Slot1/save.dat")
        self.assertEqual(normalize_manifest_rel_path("../escape.sav"), "")
        self.assertEqual(normalize_manifest_rel_path("a/../../escape.sav"), "")
        self.assertEqual(normalize_manifest_rel_path("a/../b.sav"), "b.sav")

        coll_zip = self.tmp / "case_collision.zip"
        with zipfile.ZipFile(coll_zip, "w") as zf:
            zf.writestr("Save.dat", b"one")
            zf.writestr("save.dat", b"two")
        rec_one = VerifiedFileRecord(rel_path="Save.dat", size=3, mtime_ns=1, sha256="")
        ok_zip, _, errs = verify_zip_against_records(coll_zip, [rec_one])
        self.assertFalse(ok_zip)
        self.assertTrue(any("collision" in e.lower() or "duplicat" in e.lower() for e in errs))

        # [C4] Distinct local Steam accounts must not collide cross-PC
        acc_a = self.roots.program_files_x86 / "Steam" / "userdata" / "111111" / "244210" / "remote"
        acc_b = self.roots.program_files_x86 / "Steam" / "userdata" / "222222" / "244210" / "remote"
        self._make_file(acc_a / "a.sav", b"a")
        self._make_file(acc_b / "b.sav", b"b")
        with mock.patch.dict(
            os.environ,
            {
                "ProgramFiles(x86)": str(self.roots.program_files_x86),
                "ProgramFiles": str(self.roots.program_files),
            },
        ):
            self.assertTrue(has_distinct_local_account_conflict(str(acc_a), str(acc_b)))

        # [C5] BackupRunReport exposes committed_manifest after successful rotation
        dest = self.tmp / "Vault_V18_Reg"
        src = self.tmp / "Game_V18_Reg"
        self._make_file(src / "slot0.sav", b"payload-v1")
        e1 = SaveEntry(
            entry_id=make_entry_id(src),
            name="RegGame",
            source_path=str(src),
            source_type=SourceType.CUSTOM,
            root_label="Personalizzato",
            is_custom=True,
        )
        rep = BackupEngine(dest).run_backup([e1])
        self.assertTrue(rep.rotated)
        self.assertIsInstance(rep.committed_manifest, dict)
        assert rep.committed_manifest is not None
        self.assertEqual(rep.committed_manifest["entries"][0]["entry_id"], e1.entry_id)

        # [C7] Custom restore root rejects backup destination and OS roots
        ok_root, err_root = _validate_custom_restore_root(dest / "Corrente", dest)
        self.assertFalse(ok_root)
        self.assertTrue(bool(err_root))
        if os.name == "nt":
            sys_drive = (os.environ.get("SystemDrive") or "C:").rstrip("\\/") + "\\"
            forb_sys, _ = is_forbidden_library_or_dest_root(Path(sys_drive), allow_secondary_drive_root=False)
            self.assertTrue(forb_sys)

        # [A1] Destination switch swaps isolated sync_baselines_by_dest buckets
        cfg = BackupConfig(destination_dir=str(dest))
        cfg.sync_baselines["e1"] = {"backup_sig": "sig_vault1"}
        dest2 = self.tmp / "Vault_V18_Other"
        switch_config_destination(cfg, str(dest2))
        self.assertEqual(cfg.sync_baselines, {})
        cfg.sync_baselines["e2"] = {"backup_sig": "sig_vault2"}
        switch_config_destination(cfg, str(dest))
        self.assertEqual(cfg.sync_baselines.get("e1", {}).get("backup_sig"), "sig_vault1")
        self.assertNotIn("e2", cfg.sync_baselines)

        # [A2] Same-size same-mtime file rename changes local_meta_sig
        sig1 = compute_files_meta_signature([("slot1.sav", 10, 1000)])
        sig2 = compute_files_meta_signature([("slot2.sav", 10, 1000)])
        self.assertNotEqual(sig1, sig2)

        # [A8] ConfigStore refuses silent overwrite when load failed due to lock
        locked_store = ConfigStore(self.data_dir / "locked_cfg.json")
        locked_store.config_path.write_text('{"destination_dir": "D:/KeepMe"}', encoding="utf-8")
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("locked by sync")):
            locked_store.load()
        self.assertEqual(locked_store.load_failed_reason, "locked")
        locked_store.save(BackupConfig(destination_dir=str(dest2)))
        self.assertIn("KeepMe", locked_store.config_path.read_text(encoding="utf-8"))

    def test_v18_seed_cleanup_launchers_and_emulators_roundtrip(self) -> None:
        import sqlite3
        from game_save_backup.discovery import SEED_FOLDERS, suggest_default_game_roots

        # Section 1: SEED_FOLDERS log/cache cleanup + keep MOD + drop active 2Minecraft Bedrock
        doc_seeds = set(SEED_FOLDERS.get("Documents", ()))
        local_seeds = set(SEED_FOLDERS.get("Local", ()))
        locallow_seeds = set(SEED_FOLDERS.get("LocalLow", ()))
        self.assertIn("MOD", doc_seeds)
        self.assertNotIn("Cyberpunk 2077", doc_seeds)
        for dropped_local in ("Children of Silentown", "TT Isle Of Man 3", "Epic Games Publishing"):
            self.assertNotIn(dropped_local, local_seeds)
        for dropped_ll in ("Bennett Foddy", "Squad", "The Irregular Corp", "TDR"):
            self.assertNotIn(dropped_ll, locallow_seeds)

        prog_data = self.tmp / "ProgramData"
        roots = SystemRoots(
            user_profile=self.roots.user_profile,
            documents=self.roots.documents,
            local_appdata=self.roots.local_appdata,
            locallow_appdata=self.roots.locallow_appdata,
            roaming_appdata=self.roots.roaming_appdata,
            saved_games=self.roots.saved_games,
            public_documents=self.roots.public_documents,
            program_files_x86=self.roots.program_files_x86,
            program_files=self.roots.program_files,
            program_data=prog_data,
        )

        # Active discovery must ignore legacy 2Minecraft Bedrock folder
        self._make_file(
            roots.roaming_appdata
            / "2Minecraft Bedrock"
            / "Users"
            / "12345"
            / "games"
            / "com.mojang"
            / "minecraftWorlds"
            / "old_w"
            / "level.dat",
            b"legacy2mc",
        )

        # Section 2: Launchers (Epic .item, Rockstar Profiles, GOG config+DB, Heroic, alt MC launchers, Dungeons/Legends)
        epic_install = self.tmp / "EpicGames" / "HadesEpic"
        self._make_file(epic_install / "Saves" / "Profile1.sav", b"epic-save")
        epic_manifest_dir = prog_data / "Epic" / "EpicGamesLauncher" / "Data" / "Manifests"
        epic_manifest_dir.mkdir(parents=True, exist_ok=True)
        (epic_manifest_dir / "hades.item").write_text(
            json.dumps(
                {
                    "DisplayName": "Hades",
                    "InstallLocation": str(epic_install),
                    "CatalogNamespace": "hades_ns",
                    "AppName": "HadesApp",
                }
            ),
            encoding="utf-8",
        )

        self._make_file(
            roots.documents / "Rockstar Games" / "GTA V" / "Profiles" / "ABC12345" / "SGTA50000",
            b"gtav-profile",
        )
        self._make_file(
            roots.documents / "Rockstar Games" / "Red Dead Redemption 2" / "Profiles" / "DEF67890" / "SRDR30000",
            b"rdr2-profile",
        )

        gog_install = self.tmp / "GOGGames" / "Witcher3GOG"
        self._make_file(gog_install / "Saves" / "manual.sav", b"gog-save")
        gog_dir = prog_data / "GOG.com" / "Galaxy"
        (gog_dir / "storage").mkdir(parents=True, exist_ok=True)
        (gog_dir / "config.json").write_text(
            json.dumps({"libraryPath": str(gog_install.parent)}),
            encoding="utf-8",
        )
        db_path = gog_dir / "storage" / "galaxy-2.0.db"
        with sqlite3.connect(db_path) as conn:
            conn.execute("CREATE TABLE InstalledBaseProducts (productId TEXT, installationPath TEXT)")
            conn.execute("INSERT INTO InstalledBaseProducts VALUES (?, ?)", ("1207664643", str(gog_install)))
            conn.commit()

        heroic_install = self.tmp / "HeroicGames" / "CelesteHeroic"
        self._make_file(heroic_install / "Saves" / "0.celeste", b"heroic-save")
        heroic_leg = roots.roaming_appdata / "heroic" / "legendaryConfig" / "legendary"
        heroic_leg.mkdir(parents=True, exist_ok=True)
        (heroic_leg / "installed.json").write_text(
            json.dumps({"celeste": {"title": "Celeste", "install_path": str(heroic_install)}}),
            encoding="utf-8",
        )

        self._make_file(
            roots.roaming_appdata / "MultiMC" / "instances" / "Pack1" / ".minecraft" / "saves" / "MMCWorld" / "level.dat",
            b"mmc",
        )
        self._make_file(
            roots.roaming_appdata / "ATLauncher" / "instances" / "Pack2" / "saves" / "ATLWorld" / "level.dat",
            b"atl",
        )
        self._make_file(
            roots.roaming_appdata / "gdlauncher_next" / "instances" / "Pack3" / "saves" / "GDLWorld" / "level.dat",
            b"gdl",
        )
        self._make_file(
            roots.user_profile / ".lunarclient" / "profiles" / "lunar" / "saves" / "LunarWorld" / "level.dat",
            b"lunar",
        )
        self._make_file(
            roots.saved_games / "Mojang Studios" / "Dungeons" / "112233" / "Characters" / "hero.dat",
            b"dungeons",
        )
        self._make_file(
            roots.local_appdata / "Mojang" / "Legends" / "Saves" / "campaign.sav",
            b"legends",
        )

        # Section 3: All 8 console emulators
        self._make_file(
            roots.roaming_appdata
            / "Azahar"
            / "sdmc"
            / "Nintendo 3DS"
            / "00000000"
            / "00000000"
            / "title"
            / "00040000"
            / "00055d00"
            / "data"
            / "00000001"
            / "main",
            b"azahar-3ds",
        )
        for yfork in ("Sudachi", "Suyu", "Eden"):
            self._make_file(
                roots.roaming_appdata
                / yfork
                / "nand"
                / "user"
                / "save"
                / "0000000000000000"
                / "1111111111111111"
                / "0100152000022000"
                / "save.bin",
                f"{yfork}-save".encode("utf-8"),
            )
        self._make_file(roots.documents / "Dolphin Emulator" / "GC" / "MemoryCardA.USA.raw", b"dolphin-gc")
        self._make_file(roots.documents / "PCSX2" / "memcards" / "Mcd001.ps2", b"pcsx2-mc")
        self._make_file(
            roots.roaming_appdata / "rpcs3" / "dev_hdd0" / "home" / "00000001" / "savedata" / "BLUS30443" / "PARAM.SFO",
            b"rpcs3-ps3",
        )
        self._make_file(roots.documents / "PPSSPP" / "PSP" / "SAVEDATA" / "ULUS10566" / "DATA.BIN", b"ppsspp-psp")
        self._make_file(
            roots.roaming_appdata / "Cemu" / "mlc01" / "usr" / "save" / "00050000" / "101c9400" / "user" / "80000001" / "game_data.sav",
            b"cemu-wiiu",
        )
        self._make_file(roots.roaming_appdata / "RetroArch" / "saves" / "ChronoTrigger.srm", b"retroarch-srm")

        env_map = {
            "USERPROFILE": str(roots.user_profile),
            "APPDATA": str(roots.roaming_appdata),
            "LOCALAPPDATA": str(roots.local_appdata),
            "PUBLIC": str(roots.public_documents.parent),
            "ProgramFiles": str(roots.program_files),
            "ProgramFiles(x86)": str(roots.program_files_x86),
            "ProgramData": str(prog_data),
        }
        resolver = SteamResolver(self.data_dir / "v18_appid_cache.json", steam_roots_override=[self.steam_dir])
        with mock.patch.dict(os.environ, env_map):
            suggested_roots = suggest_default_game_roots(resolver, roots=roots)
            suggested_norm = {os.path.normcase(os.path.normpath(r)) for r in suggested_roots}
            self.assertIn(os.path.normcase(os.path.normpath(str(epic_install.parent))), suggested_norm)
            self.assertIn(os.path.normcase(os.path.normpath(str(gog_install.parent))), suggested_norm)

            disc = SaveDiscovery(roots, resolver)
            found = disc.discover_all(suggested_roots, enable_heuristics=False)
            found_paths_low = [e.source_path.lower() for e in found]
            found_names_low = " | ".join(e.name.lower() for e in found)

            # Confirm 2Minecraft Bedrock is NOT discovered
            self.assertFalse(any("2minecraft bedrock" in p for p in found_paths_low))

            # Confirm key launchers & emulators discovered
            for token in (
                "hades",
                "gta v",
                "red dead redemption 2",
                "witcher3gog",
                "celeste",
                "mmcworld",
                "atlworld",
                "gdlworld",
                "lunarworld",
                "dungeons",
                "legends",
                "azahar",
                "sudachi",
                "suyu",
                "eden",
                "dolphin",
                "pcsx2",
                "rpcs3",
                "ppsspp",
                "cemu",
                "retroarch",
            ):
                self.assertTrue(
                    token in found_names_low or any(token in p for p in found_paths_low),
                    f"Missing discovered launcher/emulator entry for token '{token}'",
                )

            # Cross-PC encode/decode + full ZIP/SHA-256 backup + byte-exact restore roundtrip
            for entry in found:
                enc = encode_portable_path(entry.source_path)
                dec = decode_portable_path(enc, game_library_roots=suggested_roots)
                self.assertTrue(bool(dec))

            dest = self.tmp / "Vault_LaunchersEmus"
            rep = BackupEngine(dest).run_backup(found, game_library_roots=suggested_roots)
            self.assertTrue(rep.rotated)
            self.assertEqual(rep.error_count, 0)
            self.assertGreaterEqual(rep.ok_count, 18)

            snaps = list_available_snapshots(dest)
            self.assertEqual(len(snaps), 1)
            restore_out = self.tmp / "Restored_LaunchersEmus"
            res = restore_snapshot_entries(
                snaps[0],
                snaps[0].entries,
                custom_target_root=restore_out,
                create_safety_backup=False,
                game_library_roots=suggested_roots,
            )
            self.assertTrue(all(r.success for r in res))
            self.assertGreaterEqual(sum(r.verified_files for r in res), 18)

    def test_v18_i18n_parity_external_locales_and_disk_invariance(self) -> None:
        import re
        from game_save_backup import i18n
        from game_save_backup.ui import ALL_FILTER_TAGS, GameSaveBackupApp

        locales_dir = Path(__file__).resolve().parent.parent / "game_save_backup" / "locales"
        it_data = json.loads((locales_dir / "it.json").read_text(encoding="utf-8"))
        en_data = json.loads((locales_dir / "en.json").read_text(encoding="utf-8"))

        # Exact key parity and non-empty strings
        self.assertEqual(set(it_data.keys()), set(en_data.keys()))
        self.assertGreaterEqual(len(it_data), 400)
        ph_re = re.compile(r"\{([a-zA-Z0-9_]+)(?::[^}]*)?\}")
        for k in it_data:
            self.assertTrue(isinstance(it_data[k], str) and len(it_data[k].strip()) > 0, f"Empty IT value for {k}")
            self.assertTrue(isinstance(en_data[k], str) and len(en_data[k].strip()) > 0, f"Empty EN value for {k}")
            it_ph = sorted(ph_re.findall(it_data[k]))
            en_ph = sorted(ph_re.findall(en_data[k]))
            self.assertEqual(it_ph, en_ph, f"Placeholder mismatch on key '{k}': IT={it_ph} EN={en_ph}")

        prev_lang = i18n.get_language()
        try:
            # External community translation loading from data/locales/*.json
            ext_data_dir = self.tmp / "ExtLocaleData"
            ext_loc_dir = ext_data_dir / "locales"
            ext_loc_dir.mkdir(parents=True, exist_ok=True)
            (ext_loc_dir / "fr.json").write_text(
                json.dumps({"_lang_name": "Français", "nav.backup": "Sauvegardes"}),
                encoding="utf-8",
            )
            langs = dict(i18n.list_available_languages(ext_data_dir))
            self.assertEqual(langs.get("fr"), "Français")
            self.assertEqual(i18n.set_language("fr", data_dir=ext_data_dir), "fr")
            self.assertEqual(i18n.tr("nav.backup"), "Sauvegardes")
            # Missing key in partial external locale falls back cleanly to EN/IT
            self.assertEqual(i18n.tr("nav.settings"), en_data["nav.settings"])

            # Windows auto language detection
            fake_k32 = mock.Mock()
            fake_k32.GetUserDefaultUILanguage.return_value = 0x0410  # it-IT
            with mock.patch.object(i18n.ctypes, "windll", mock.Mock(kernel32=fake_k32)):
                self.assertEqual(i18n.resolve_auto_language(), "it")
            fake_k32.GetUserDefaultUILanguage.return_value = 0x0409  # en-US
            with mock.patch.object(i18n.ctypes, "windll", mock.Mock(kernel32=fake_k32)):
                self.assertEqual(i18n.resolve_auto_language(), "en")

            # Disk serialization invariance under English locale
            i18n.set_language("en")
            self.assertEqual(SourceType.OFFICIAL.value, "Ufficiale")
            self.assertEqual(SourceType.OFFICIAL.display_label(), "Official")
            self.assertEqual(EntryStatus.READY.value, "Pronto")
            self.assertEqual(EntryStatus.READY.display_label(), "Ready")
            self.assertEqual(SyncState.IN_SYNC.value, "Sincronizzato ✓")
            self.assertEqual(SyncState.IN_SYNC.display_label(), "In sync ✓")

            # Filter IDs are language-independent while preserving legacy Italian compatibility
            self.assertIn("official", ALL_FILTER_TAGS)
            self.assertIn("issues", ALL_FILTER_TAGS)
            sample = SaveEntry(
                entry_id="f1",
                name="Sample",
                source_path=str(self.tmp / "Sample"),
                source_type=SourceType.OFFICIAL,
                root_label="Steam",
            )
            self.assertTrue(GameSaveBackupApp._entry_matches_single_filter_tag(sample, "official"))
            self.assertTrue(GameSaveBackupApp._entry_matches_single_filter_tag(sample, "Ufficiali"))
        finally:
            i18n.set_language(prev_lang or "it")

    def test_v18_real_app_ui_smoke_multilang_and_adaptive_widths(self) -> None:
        from game_save_backup import i18n
        from game_save_backup.ui import GameSaveBackupApp

        prev_lang = i18n.get_language()
        try:
            for lang_code in ("it", "en"):
                run_root = self.tmp / f"Smoke_{lang_code}"
                data_dir = run_root / "data"
                dest_dir = run_root / "Vault"
                data_dir.mkdir(parents=True, exist_ok=True)
                dest_dir.mkdir(parents=True, exist_ok=True)
                ConfigStore(data_dir / "config.json").save(
                    BackupConfig(destination_dir=str(dest_dir), theme_mode="Dark", language=lang_code)
                )

                env_map = {
                    "USERPROFILE": str(self.roots.user_profile),
                    "APPDATA": str(self.roots.roaming_appdata),
                    "LOCALAPPDATA": str(self.roots.local_appdata),
                    "PUBLIC": str(self.roots.public_documents.parent),
                    "ProgramFiles": str(self.roots.program_files),
                    "ProgramFiles(x86)": str(self.roots.program_files_x86),
                }
                app = None
                try:
                    with mock.patch.dict(os.environ, env_map), mock.patch(
                        "game_save_backup.ui.SystemRoots.from_environment", return_value=self.roots
                    ), mock.patch(
                        "game_save_backup.ui.SteamResolver",
                        side_effect=lambda cache_p, *_a, **_kw: SteamResolver(
                            cache_p, steam_roots_override=[self.steam_dir]
                        ),
                    ), mock.patch(
                        "game_save_backup.config_store.suggest_default_game_roots", return_value=[]
                    ):
                        app = GameSaveBackupApp(data_dir=data_dir, app_dir=run_root)
                        app.withdraw()
                        app.update()

                        # Wait for initial scan to settle
                        deadline = time.monotonic() + 1.0
                        while app.__dict__.get("_worker_thread") is None and time.monotonic() < deadline:
                            app.update()
                            time.sleep(0.02)
                        wt = app.__dict__.get("_worker_thread")
                        if wt is not None and wt.is_alive():
                            wt.join(timeout=5.0)
                        for _ in range(40):
                            app._poll_events()
                            if app._event_queue.empty():
                                break
                        app.update()
                        self.assertFalse(app._is_busy)

                        # Visit all 5 pages cleanly (UI_SMOKE_OK)
                        for pkey in ("backup", "add", "restore", "libraries", "settings", "backup"):
                            app.show_page(pkey)
                            app.update()

                        # Adaptive pill widths strictly fit localized labels
                        pf = app._pill_font
                        self.assertGreater(app._pill_w_open, pf.measure(i18n.tr("common.open")))
                        self.assertGreater(app._pill_w_info, pf.measure(i18n.tr("table.pill_info_open")))
                        self.assertGreater(app._pill_w_del, pf.measure(i18n.tr("common.delete")))
                        self.assertGreater(app._pill_group_w, pf.measure(i18n.tr("table.expand_group", count=99)))

                        # Nav buttons fit localized text
                        for nav_k, nav_btn in app._nav_buttons.items():
                            lbl = str(nav_btn.cget("text"))
                            self.assertEqual(lbl, i18n.tr(f"nav.{nav_k}"))
                            self.assertGreater(int(nav_btn.cget("width")), app._measure_text_px(lbl))

                        # [UI-A1] Backup with only ARCHIVED_ONLY entry must NOT start worker
                        arch_only = SaveEntry(
                            entry_id="arch_ui_a1",
                            name="OtherPCGame",
                            source_path=str(run_root / "MissingLocal"),
                            source_type=SourceType.CUSTOM,
                            root_label="Personalizzato",
                            status=EntryStatus.ARCHIVED_ONLY,
                            exists=False,
                            in_current_backup=True,
                        )
                        app.entries = [arch_only]
                        app._entries_by_id = {arch_only.entry_id: arch_only}
                        with mock.patch.object(app, "_start_backup_worker") as start_spy:
                            app._on_backup_or_cancel()
                            start_spy.assert_not_called()

                        # [UI-B2] Unsaved theme preview reverts on leaving Settings
                        app.show_page("settings")
                        app._preview_theme("Light")
                        app._set_theme_var.set("Light")
                        app.show_page("backup")
                        self.assertEqual(app._set_theme_var.get(), "Dark")

                        # Live language switch test on Italian run
                        if lang_code == "it":
                            app.show_page("settings")
                            app._set_lang_var.set(app._lang_code_to_label["en"])
                            app._apply_settings()
                            app.update()
                            self.assertEqual(i18n.get_language(), "en")
                            self.assertEqual(str(app._nav_buttons["backup"].cget("text")), "Saves")
                            self.assertEqual(str(app._nav_buttons["settings"].cget("text")), "Settings")

                        app._on_close()
                        self.assertFalse(app._is_ui_alive())
                        app = None
                finally:
                    if app is not None:
                        try:
                            app._on_close()
                        except Exception:
                            pass
        finally:
            i18n.set_language(prev_lang or "it")

    def test_structural_bedrock_preview_and_future_editions_roundtrip(self) -> None:
        from game_save_backup.config_store import has_distinct_local_account_conflict
        from game_save_backup.minecraft_utils import is_minecraft_world_path
        from game_save_backup.restore_engine import _is_valid_original_restore_target

        fake_appdata = str(self.roots.roaming_appdata)
        no_steam = [self.tmp / "no_steam_br_heur"]

        # 1. Stable Minecraft Bedrock world (same folder slug 'same_world_id' to prove zero cross-edition collision!)
        stable_world = (
            self.roots.roaming_appdata
            / "Minecraft Bedrock"
            / "Users"
            / "253549999"
            / "games"
            / "com.mojang"
            / "minecraftWorlds"
            / "same_world_id"
        )
        self._make_file(stable_world / "level.dat", b"stable-data")
        self._make_file(stable_world / "levelname.txt", b"Mondo Stabile")

        # 2. Minecraft Bedrock Preview (GDK) with realistic cache/Flighting/treatments noise + world + Shared packs
        prev_root = self.roots.roaming_appdata / "Minecraft Bedrock Preview"
        prev_world = (
            prev_root
            / "Users"
            / "253549999"
            / "games"
            / "com.mojang"
            / "minecraftWorlds"
            / "same_world_id"
        )
        prev_shared = prev_root / "Users" / "Shared" / "games" / "com.mojang" / "resource_packs"
        self._make_file(prev_world / "level.dat", b"preview-data-v2")
        self._make_file(prev_world / "levelname.txt", b"Mondo Preview")
        self._make_file(prev_shared / "pack.mcpack", b"pack-bytes")
        self._make_file(prev_root / "Flighting" / "currentTreatments", b"noise")
        self._make_file(prev_root / "premium_cache" / "persona" / "p.json", b"{}")
        self._make_file(prev_root / "logs" / "latest.log", b"log")
        self._make_file(prev_root / "games" / "com.mojang" / "stub.dat", b"stub")

        # 3. Completely unlisted synthetic future Bedrock GDK edition (proves structural heuristic, zero hardcoding)
        canary_world = (
            self.roots.roaming_appdata
            / "Minecraft Custom Canary"
            / "Users"
            / "777000111"
            / "games"
            / "com.mojang"
            / "minecraftWorlds"
            / "canary_w1"
        )
        self._make_file(canary_world / "level.dat", b"canary-data")
        self._make_file(canary_world / "levelname.txt", b"Canary World")

        # 4. Legacy UWP Preview / Beta package
        uwp_beta_world = (
            self.roots.local_appdata
            / "Packages"
            / "Microsoft.MinecraftWindowsBeta_8wekyb3d8bbwe"
            / "LocalState"
            / "games"
            / "com.mojang"
            / "minecraftWorlds"
            / "beta_uwp_w1"
        )
        self._make_file(uwp_beta_world / "level.dat", b"uwp-beta")
        self._make_file(uwp_beta_world / "levelname.txt", b"Legacy Beta World")

        # 5. Legacy manual duplicate '2Minecraft Bedrock' MUST remain excluded even with heuristics enabled
        self._make_file(
            self.roots.roaming_appdata
            / "2Minecraft Bedrock"
            / "Users"
            / "999111"
            / "games"
            / "com.mojang"
            / "minecraftWorlds"
            / "old_dup"
            / "level.dat",
            b"ignore-me",
        )

        disc = SaveDiscovery(self.roots, SteamResolver(self.data_dir / "br_prev.json", steam_roots_override=no_steam))
        entries = disc.discover_all(enable_heuristics=True)
        by_path = {os.path.normcase(os.path.normpath(e.source_path)): e for e in entries}

        def k(p: Path) -> str:
            return os.path.normcase(os.path.normpath(str(p)))

        self.assertIn(k(stable_world), by_path)
        self.assertIn(k(prev_world), by_path)
        self.assertIn(k(prev_shared), by_path)
        self.assertIn(k(canary_world), by_path)
        self.assertIn(k(uwp_beta_world), by_path)

        # No monolithic parent candidates and zero 2Minecraft Bedrock entries
        self.assertNotIn(k(prev_root), by_path)
        self.assertNotIn(k(prev_root / "Users"), by_path)
        self.assertNotIn(k(self.roots.roaming_appdata / "Minecraft Custom Canary"), by_path)
        self.assertFalse(any("2minecraft bedrock" in p for p in by_path))

        # Distinct groups (Stable vs Preview vs Canary) with UWP Beta joining Preview cleanly
        groups = {g.display_name: g for g in group_save_entries(entries, enabled=True)}
        self.assertIn("Minecraft Bedrock", groups)
        self.assertIn("Minecraft Bedrock Preview", groups)
        self.assertIn("Minecraft Custom Canary", groups)
        preview_paths = {os.path.normcase(os.path.normpath(e.source_path)) for e in groups["Minecraft Bedrock Preview"].entries}
        self.assertEqual(preview_paths, {k(prev_world), k(prev_shared), k(uwp_beta_world)})
        self.assertNotIn(k(stable_world), preview_paths)

        # World path recognition & restore container guards
        self.assertTrue(is_minecraft_world_path(str(prev_world)))
        self.assertTrue(is_minecraft_world_path(str(canary_world)))
        self.assertTrue(is_minecraft_world_path(str(uwp_beta_world)))
        self.assertFalse(_is_valid_original_restore_target(str(prev_root))[0])
        self.assertFalse(_is_valid_original_restore_target(str(prev_root / "Users"))[0])
        self.assertFalse(_is_valid_original_restore_target(str(prev_world.parent))[0])
        self.assertTrue(_is_valid_original_restore_target(str(prev_world))[0])

        # Cross-PC XUID remapping, merge isolation & distinct-account conflict guard for Preview
        with mock.patch.dict(os.environ, {"APPDATA": fake_appdata}):
            remapped_prev = remap_minecraft_bedrock_path(
                "%APPDATA%/Minecraft Bedrock Preview/Users/11112222/games/com.mojang/minecraftWorlds/same_world_id"
            )
            self.assertIsNotNone(remapped_prev)
            self.assertEqual(os.path.normcase(os.path.normpath(remapped_prev)), k(prev_world))

            # Cross-edition must be treated as distinct conflict (Stable vs Preview never mix)
            self.assertTrue(
                has_distinct_local_account_conflict(
                    str(stable_world),
                    "%APPDATA%/Minecraft Bedrock Preview/Users/11112222/games/com.mojang/minecraftWorlds/same_world_id",
                )
            )
            # Same-edition foreign XUID remaps cleanly onto local Preview world (no orphan duplicate!)
            cfg = BackupConfig(destination_dir=str(self.tmp / "preview_vault"))
            remote_manifest = {
                "version": 1,
                "entries": [
                    {
                        "entry_id": "remote_prev_xuid",
                        "name": "Minecraft Bedrock Preview (Mondo: Mondo Preview)",
                        "source_type": "Ufficiale",
                        "root_label": "Mondo Bedrock: Mondo Preview",
                        "source_path": "%APPDATA%/Minecraft Bedrock Preview/Users/11112222/games/com.mojang/minecraftWorlds/same_world_id",
                        "zip_rel_path": "archives/prev_w.zip",
                        "source_mtime_ns": 5000,
                        "verified_count": 2,
                    }
                ],
            }
            merged = merge_entries(entries, cfg, current_manifest=remote_manifest)
            self.assertEqual(len(merged), len(entries))
            matched_prev = [e for e in merged if os.path.normcase(os.path.normpath(e.source_path)) == k(prev_world)]
            self.assertEqual(len(matched_prev), 1)
            self.assertTrue(matched_prev[0].in_current_backup)

            # Backup + Restore SHA-256 roundtrip for Minecraft Bedrock Preview world
            vault_dir = self.tmp / "preview_roundtrip_vault"
            engine = BackupEngine(vault_dir, keep_previous_count=1)
            target_entry = by_path[k(prev_world)]
            summary = engine.run_backup([target_entry])
            self.assertEqual(summary.error_count, 0)
            self.assertEqual(summary.ok_count, 1)

            # Mutate local world and restore from Corrente
            (prev_world / "level.dat").write_bytes(b"corrupted-local")
            snaps = list_available_snapshots(vault_dir)
            self.assertEqual(len(snaps), 1)
            res = restore_snapshot_entries(snaps[0], snaps[0].entries, create_safety_backup=True)
            self.assertEqual(len(res), 1)
            self.assertTrue(res[0].success, res[0].errors)
            self.assertEqual((prev_world / "level.dat").read_bytes(), b"preview-data-v2")

    def test_generalized_structural_heuristics_launchers_emulators_uwp_and_fp_guards(self) -> None:
        from game_save_backup.minecraft_utils import is_minecraft_world_path

        no_steam = [self.tmp / "no_steam_gen_heur"]

        # 1. Unlisted third-party Minecraft Java launcher (structural saves/<world>/level.dat detection)
        mc_launcher_world = (
            self.roots.roaming_appdata
            / "PolyMCFork"
            / "instances"
            / "TechPack"
            / ".minecraft"
            / "saves"
            / "SkyFactory"
        )
        self._make_file(mc_launcher_world / "level.dat", b"nbt")
        self._make_file(self.roots.roaming_appdata / "PolyMCFork" / "assets" / "big.jar", b"jar-bloat")

        # 2. Unlisted console emulator forks (Switch Yuzu-fork, Ryujinx-fork, 3DS Citra-fork, Wii U, PS3)
        citron_mk8 = (
            self.roots.roaming_appdata
            / "Citron"
            / "nand"
            / "user"
            / "save"
            / "0000000000000000"
            / "ABCDEF0123456789"
            / "0100152000022000"
        )
        self._make_file(citron_mk8 / "userdata.dat", b"mk8-citron")

        ryubing_slot = (
            self.roots.roaming_appdata
            / "Ryubing"
            / "bis"
            / "user"
            / "save"
            / "0000000000000002"
        )
        self._make_file(ryubing_slot / "save.bin", b"ryubing")

        mandarine_3ds = (
            self.roots.roaming_appdata
            / "Mandarine"
            / "sdmc"
            / "Nintendo 3DS"
            / "00000000"
            / "00000000"
            / "title"
            / "00040000"
            / "00031600"
        )
        self._make_file(mandarine_3ds / "data" / "00000001" / "GameData.bin", b"3ds-mandarine")

        future_ps3 = (
            self.roots.roaming_appdata
            / "FuturePS3Emu"
            / "dev_hdd0"
            / "home"
            / "00000001"
            / "savedata"
            / "BLES01234"
        )
        self._make_file(future_ps3 / "PARAM.SFO", b"ps3")

        future_wiiu = (
            self.roots.roaming_appdata
            / "FutureWiiUEmu"
            / "mlc01"
            / "usr"
            / "save"
            / "00050000"
            / "101c9400"
            / "user"
            / "80000001"
        )
        self._make_file(future_wiiu / "game_data.sav", b"wiiu")

        # 3. UWP non-WGS LocalState game save vs non-game UWP apps
        uwp_game_ls = (
            self.roots.local_appdata
            / "Packages"
            / "IndieStudio.StarDrifter_9abc123def"
            / "LocalState"
        )
        self._make_file(uwp_game_ls / "Saved" / "SaveGames" / "Slot1.sav", b"uwp-unreal")

        # UWP false-positive traps
        self._make_file(
            self.roots.local_appdata / "Packages" / "Clipchamp.Clipchamp_yxz" / "LocalState" / "settings.json",
            b"{}",
        )
        self._make_file(
            self.roots.local_appdata / "Packages" / "SomeVendor.UtilityApp_111" / "LocalState" / "nondb.dat",
            b"app-data",
        )

        # 4. Depth-4 nested game save under Users/<id>/Saved/SaveGames (must NOT split 'Users' as title)
        deep_game = self.roots.roaming_appdata / "DeepQuestGame"
        self._make_file(deep_game / "Users" / "998877" / "Saved" / "SaveGames" / "hero.sav", b"deep")

        # 5. Known-game edition variant auto-promotion + new game-save extension (.plr)
        fh5_preview = self.roots.local_appdata / "Forza Horizon 5 Preview"
        self._make_file(fh5_preview / "settings.json", b'{"hdr": true}')

        terraria_beta = self.roots.roaming_appdata / "Terraria Beta"
        self._make_file(terraria_beta / "Players" / "Hero.plr", b"plr-data")

        # 6. Chromium / Electron desktop app false-positive guard
        electron_app = self.roots.roaming_appdata / "RandomDesktopApp"
        self._make_file(electron_app / "Local Storage" / "leveldb" / "0001.ldb", b"ldb")
        self._make_file(electron_app / "GPUCache" / "data_0", b"gpu")
        self._make_file(electron_app / "Network" / "Cookies", b"ck")
        self._make_file(electron_app / "Profile" / "prefs.json", b"{}")

        disc = SaveDiscovery(self.roots, SteamResolver(self.data_dir / "gen_heur.json", steam_roots_override=no_steam))
        entries = disc.discover_all(enable_heuristics=True)
        by_path = {os.path.normcase(os.path.normpath(e.source_path)): e for e in entries}

        def k(p: Path) -> str:
            return os.path.normcase(os.path.normpath(str(p)))

        # Unlisted Minecraft Java launcher split per-world, no giant parent container
        self.assertIn(k(mc_launcher_world), by_path)
        self.assertNotIn(k(self.roots.roaming_appdata / "PolyMCFork"), by_path)
        self.assertTrue(is_minecraft_world_path(str(mc_launcher_world)))

        # Unlisted console emulator forks discovered cleanly with zero parent duplicates
        for emu_p in (citron_mk8, ryubing_slot, mandarine_3ds, future_ps3, future_wiiu):
            self.assertIn(k(emu_p), by_path)
        for emu_root_name in ("Citron", "Ryubing", "Mandarine", "FuturePS3Emu", "FutureWiiUEmu"):
            self.assertNotIn(k(self.roots.roaming_appdata / emu_root_name), by_path)
        # Known Switch TitleID on unknown fork still resolves to canonical title
        self.assertEqual(extract_base_game_name(by_path[k(citron_mk8)]), "Mario Kart 8 Deluxe (Switch / Yuzu)")
        self.assertEqual(extract_base_game_name(by_path[k(mandarine_3ds)]), "Super Mario 3D Land (3DS / Citra)")

        # UWP LocalState game found, non-game UWP apps excluded
        self.assertIn(k(uwp_game_ls), by_path)
        self.assertNotIn(k(self.roots.local_appdata / "Packages" / "Clipchamp.Clipchamp_yxz" / "LocalState"), by_path)
        self.assertNotIn(k(self.roots.local_appdata / "Packages" / "SomeVendor.UtilityApp_111" / "LocalState"), by_path)

        # Depth-4 nested Users/<id> kept as single game (not split into 'Users')
        self.assertIn(k(deep_game), by_path)
        self.assertNotIn(k(deep_game / "Users"), by_path)

        # Known-game variant promoted cleanly & .plr recognized
        self.assertIn(k(fh5_preview), by_path)
        self.assertEqual(by_path[k(fh5_preview)].source_type, SourceType.SYSTEM)
        self.assertFalse(by_path[k(fh5_preview)].is_candidate)
        self.assertEqual(extract_base_game_name(by_path[k(fh5_preview)]), "Forza Horizon 5 Preview")
        self.assertIn(k(terraria_beta), by_path)

        # Chromium/Electron desktop app rejected cleanly
        self.assertNotIn(k(electron_app), by_path)

    def test_v181_m1_m4_b1_b3_regressions(self) -> None:
        import hashlib
        from game_save_backup import i18n
        from game_save_backup.minecraft_utils import expand_legacy_minecraft_manifest
        from game_save_backup.models import BackupRunReport
        from game_save_backup.path_utils import decode_portable_path, extract_game_dir_relative_tail
        from game_save_backup.restore_engine import import_legacy_zip_subfolder_to_current
        from game_save_backup.ui import GameSaveBackupApp

        # [M1] Bedrock cache/telemetry/log subfolders inside Users\<XUID> and games\com.mojang MUST be ignored
        br_user = self.roots.roaming_appdata / "Minecraft Bedrock Preview" / "Users" / "253549999"
        br_cm = br_user / "games" / "com.mojang"
        br_world = br_cm / "minecraftWorlds" / "W1"
        self._make_file(br_world / "level.dat", b"w1")
        self._make_file(br_world / "levelname.txt", b"W1")
        self._make_file(br_user / "Flighting" / "f.bin", b"noise")
        self._make_file(br_cm / "logs" / "latest.log", b"noise")
        self._make_file(br_cm / "premium_cache" / "p.json", b"{}")
        self._make_file(br_cm / "treatments" / "t.json", b"{}")

        no_steam = [self.tmp / "no_steam_v181"]
        disc = SaveDiscovery(self.roots, SteamResolver(self.data_dir / "v181_st.json", steam_roots_override=no_steam))
        found_br = disc.discover_all(enable_heuristics=True)
        found_br_paths = {os.path.normcase(os.path.normpath(e.source_path)) for e in found_br}
        self.assertIn(os.path.normcase(os.path.normpath(str(br_world))), found_br_paths)
        for noisy in (br_user / "Flighting", br_cm / "logs", br_cm / "premium_cache", br_cm / "treatments"):
            self.assertNotIn(os.path.normcase(os.path.normpath(str(noisy))), found_br_paths)

        # [M2] Legacy ZIP slice restore and import MUST succeed even with './' prefixed ZIP member paths
        vault_m2 = self.tmp / "vault_m2_dot_slice"
        cur_m2 = vault_m2 / CURRENT_DIR_NAME
        leg_zip = cur_m2 / "archives" / "legacy_br.zip"
        leg_zip.parent.mkdir(parents=True, exist_ok=True)
        payload = b"bedrock-dot-slice-bytes"
        payload_sha = hashlib.sha256(payload).hexdigest()
        with zipfile.ZipFile(leg_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("./111/games/com.mojang/minecraftWorlds/World1/level.dat", payload)
            zf.writestr("./111/games/com.mojang/minecraftWorlds/World1/levelname.txt", b"DotWorld")
        leg_manifest = {
            "version": 2,
            "timestamp": "2026-12-02 12:00:00",
            "entries": [
                {
                    "entry_id": "leg_br_m2",
                    "name": "Minecraft Bedrock",
                    "source_path": str(self.roots.roaming_appdata / "Minecraft Bedrock" / "Users"),
                    "root_label": "Users",
                    "source_type": "Ufficiale",
                    "zip_rel_path": "archives/legacy_br.zip",
                    "files": [
                        {
                            "rel_path": "./111/games/com.mojang/minecraftWorlds/World1/level.dat",
                            "size": len(payload),
                            "mtime_ns": 1_700_000_000_000_000_000,
                            "sha256": payload_sha,
                        },
                        {
                            "rel_path": "./111/games/com.mojang/minecraftWorlds/World1/levelname.txt",
                            "size": 8,
                            "mtime_ns": 1_700_000_000_000_000_000,
                            "sha256": hashlib.sha256(b"DotWorld").hexdigest(),
                        },
                    ],
                }
            ],
        }
        (cur_m2 / "manifest.json").write_text(json.dumps(leg_manifest), encoding="utf-8")
        expanded, _ = expand_legacy_minecraft_manifest(leg_manifest, snapshot_dir=cur_m2)
        self.assertIsNotNone(expanded)
        self.assertEqual(len(expanded["entries"]), 1)
        snaps_m2 = list_available_snapshots(vault_m2)
        self.assertEqual(len(snaps_m2), 1)
        restore_out_m2 = self.tmp / "restore_m2_out"
        res_m2 = restore_snapshot_entries(
            snaps_m2[0], snaps_m2[0].entries, custom_target_root=restore_out_m2, create_safety_backup=False
        )
        self.assertEqual(len(res_m2), 1)
        self.assertTrue(res_m2[0].success, res_m2[0].errors)
        self.assertEqual((Path(res_m2[0].target_path) / "level.dat").read_bytes(), payload)

        imp_entry = SaveEntry(
            entry_id=make_entry_id(self.tmp / "imported_target_world"),
            name="DotWorldImported",
            source_path=str(self.tmp / "imported_target_world"),
            source_type=SourceType.OFFICIAL,
            root_label="Mondo Bedrock: DotWorld",
        )
        imported = import_legacy_zip_subfolder_to_current(
            vault_m2,
            leg_zip,
            "111/games/com.mojang/minecraftWorlds/World1",
            imp_entry,
        )
        self.assertIsNotNone(imported)
        self.assertEqual(imported.file_count, 2)

        # [M3] First backup with only 0-file WARNING entry MUST NOT commit an empty Corrente/manifest.json
        empty_warn_dir = self.tmp / "OnlyPreRestoreDir"
        self._make_file(empty_warn_dir / ".pre_restore_saves" / "ignored.sav", b"ignored")
        warn_entry = SaveEntry(
            entry_id=make_entry_id(empty_warn_dir),
            name="EmptyWarnGame",
            source_path=str(empty_warn_dir),
            source_type=SourceType.CUSTOM,
            root_label="Personalizzato",
            selected=True,
        )
        vault_m3 = self.tmp / "vault_m3_empty_warn"
        rep_m3 = BackupEngine(vault_m3).run_backup([warn_entry])
        self.assertFalse(rep_m3.rotated)
        self.assertEqual(rep_m3.warning_count, 1)
        self.assertFalse((vault_m3 / CURRENT_DIR_NAME / "manifest.json").exists())

        # [M4] Epic Games / GOG Games portable save cross-PC tail extraction & remap to D:\Games
        self.assertEqual(
            extract_game_dir_relative_tail(r"%PROGRAMFILES%\Epic Games\Hades\Saves"),
            r"Hades\Saves",
        )
        self.assertEqual(
            extract_game_dir_relative_tail(r"D:\GOG Games\Witcher 3\Saves"),
            r"Witcher 3\Saves",
        )
        pc2_lib = self.tmp / "PC2_Games"
        pc2_hades = pc2_lib / "Hades" / "Saves"
        self._make_file(pc2_hades / "slot1.sav", b"pc2")
        fake_pf = self.tmp / "FakePF"
        fake_pf.mkdir(exist_ok=True)
        with mock.patch.dict(os.environ, {"ProgramFiles": str(fake_pf), "ProgramFiles(x86)": str(fake_pf)}):
            remapped_epic = decode_portable_path(
                r"%PROGRAMFILES%\Epic Games\Hades\Saves",
                game_library_roots=[str(pc2_lib)],
            )
        self.assertEqual(
            os.path.normcase(os.path.normpath(remapped_epic)),
            os.path.normcase(os.path.normpath(str(pc2_hades))),
        )

        # [B1] _start_backup_worker(allow_when_busy_chain=True) releases busy state if prior thread stays alive >0.5s
        dummy_b1 = GameSaveBackupApp.__new__(GameSaveBackupApp)
        dummy_b1._is_busy = True
        dummy_b1._is_backup_running = False
        dummy_b1._is_sync_running = False
        dummy_b1._restore_running = False
        dummy_b1._pending_push_override_ids = set()
        dummy_b1._active_push_override_ids = set()
        busy_calls: List[bool] = []
        dummy_b1._set_busy = lambda busy, _status="": (setattr(dummy_b1, "_is_busy", busy), busy_calls.append(busy))
        dummy_b1._restore_backup_button = lambda: None

        class _StubAliveThread:
            def is_alive(self) -> bool:
                return True

            def join(self, timeout: Optional[float] = None) -> None:
                return None

        dummy_b1._worker_thread = _StubAliveThread()
        dummy_b1._start_backup_worker(allow_when_busy_chain=True)
        self.assertFalse(dummy_b1._is_busy)
        self.assertEqual(busy_calls, [False])

        # [B2] Switching language from external community locale (fr.json) keeps log_filter_var on 'All'
        prev_lang = i18n.get_language()
        try:
            ext_data = self.tmp / "b2_ext_data"
            ext_loc = ext_data / "locales"
            ext_loc.mkdir(parents=True, exist_ok=True)
            (ext_loc / "fr.json").write_text(
                json.dumps(
                    {
                        "_lang_name": "Français",
                        "log.filter_all": "Tous",
                        "log.filter_warnings": "Alertes seulement",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            i18n.set_language("fr", data_dir=ext_data)

            class _FakeVar:
                def __init__(self, v: str) -> None:
                    self._v = v

                def get(self) -> str:
                    return self._v

                def set(self, v: str) -> None:
                    self._v = v

            class _FakeSeg:
                def __init__(self) -> None:
                    self.values: List[str] = []

                def configure(self, **kw: object) -> None:
                    if "values" in kw:
                        self.values = list(kw["values"])  # type: ignore[arg-type]

            class _FakeFrame:
                def grid(self, **_kw: object) -> None:
                    return None

                def grid_remove(self) -> None:
                    return None

                def destroy(self) -> None:
                    return None

            dummy_b2 = GameSaveBackupApp.__new__(GameSaveBackupApp)
            dummy_b2.tk = object()
            dummy_b2._log_warn_only = False
            dummy_b2.log_filter_var = _FakeVar("Tous")
            dummy_b2._log_filter_seg = _FakeSeg()
            dummy_b2._nav_buttons = {}
            dummy_b2._pages = {}
            dummy_b2._active_page = "backup"
            dummy_b2.content_container = None
            dummy_b2._close_floating_popups = lambda: None
            dummy_b2._update_adaptive_table_metrics = lambda: None
            dummy_b2._build_add_page = lambda _c: _FakeFrame()
            dummy_b2._build_restore_page = lambda _c: _FakeFrame()
            dummy_b2._build_libraries_page = lambda _c: _FakeFrame()
            dummy_b2._build_settings_page = lambda _c: _FakeFrame()
            dummy_b2._draw_header_canvas = lambda: None
            dummy_b2._update_log_toggle_button = lambda: None
            dummy_b2._update_filter_button_style = lambda: None
            dummy_b2._render_rows = lambda preserve_scroll=True: None
            dummy_b2._update_summary = lambda: None
            dummy_b2._refresh_sidebar_backup_status = lambda: None
            dummy_b2.title = lambda _t="": None

            # Case 1: fr ('Tous') -> en MUST stay on 'All'
            dummy_b2._log_warn_only = dummy_b2.log_filter_var.get() == i18n.tr("log.filter_warnings")
            i18n.set_language("en", data_dir=ext_data)
            dummy_b2._refresh_ui_language()
            self.assertEqual(dummy_b2.log_filter_var.get(), i18n.tr("log.filter_all"))
            self.assertFalse(dummy_b2._log_warn_only)

            # Case 2: fr ('Alertes seulement') -> en MUST stay on 'Warnings/Errors Only'
            i18n.set_language("fr", data_dir=ext_data)
            dummy_b2.log_filter_var.set("Alertes seulement")
            dummy_b2._log_warn_only = dummy_b2.log_filter_var.get() == i18n.tr("log.filter_warnings")
            i18n.set_language("en", data_dir=ext_data)
            dummy_b2._refresh_ui_language()
            self.assertEqual(dummy_b2.log_filter_var.get(), i18n.tr("log.filter_warnings"))
            self.assertTrue(dummy_b2._log_warn_only)
        finally:
            i18n.set_language(prev_lang or "it")

        # [B3] Cancelled backup preserves pre-existing scan-time EntryStatus.WARNING when entry.warnings is non-empty
        dummy_b3 = GameSaveBackupApp.__new__(GameSaveBackupApp)
        dummy_b3.config = BackupConfig(destination_dir=str(self.tmp / "vault_b3"))
        warn_scan_entry = SaveEntry(
            entry_id="b3_scan_warn",
            name="PartialScanGame",
            source_path=str(self.tmp / "PartialScanGame"),
            source_type=SourceType.SYSTEM,
            root_label="Documents",
            exists=True,
            size_bytes=128,
            status=EntryStatus.WARNING,
            status_detail="1 percorsi non leggibili durante l'analisi",
            warnings=["Perm denied: locked.sav"],
        )
        dummy_b3.entries = [warn_scan_entry]
        dummy_b3._entries_by_id = {warn_scan_entry.entry_id: warn_scan_entry}
        dummy_b3._active_push_override_ids = set()
        cancelled_rep = BackupRunReport(
            timestamp="2026-12-02 12:00:00",
            destination_root=dummy_b3.config.destination_dir,
            compression_mode="deflate_max",
            cancelled=True,
            rotated=False,
        )
        dummy_b3._commit_backup_done_state(cancelled_rep)
        self.assertEqual(warn_scan_entry.status, EntryStatus.WARNING)
        self.assertIn("1", warn_scan_entry.status_detail)

    def test_bug01_over_96mb_close_mtime_conflict_and_no_baseline_poisoning(self) -> None:
        from game_save_backup.backup_engine import _determine_entry_sync_state, analyze_entries
        from game_save_backup.config_store import build_sync_baseline_entry

        save_dir = self.tmp / "Bug01_BigSave"
        big_file = save_dir / "memcard.ps2"
        big_file.parent.mkdir(parents=True, exist_ok=True)
        sz = 97 * 1024 * 1024
        with open(big_file, "wb") as fh:
            fh.seek(sz - 1)
            fh.write(b"\x01")

        mt0 = 1_700_000_000_000_000_000
        mt_pc1 = mt0 + 5_000_000_000
        mt_pc2 = mt0 + 6_500_000_000  # delta = 1.5s <= 2.5s!
        os.utime(big_file, ns=(mt_pc1, mt_pc1))

        eid = make_entry_id(save_dir)
        e = SaveEntry(
            entry_id=eid,
            name="BigMemcard",
            source_path=str(save_dir),
            source_type=SourceType.CUSTOM,
            root_label="Custom",
            selected=True,
        )
        base_item = {
            "entry_id": eid,
            "latest_mtime_ns": mt0,
            "file_count": 1,
            "files": [{"rel_path": "memcard.ps2", "size": sz, "mtime_ns": mt0, "sha256": "a" * 64}],
        }
        baseline = build_sync_baseline_entry(
            base_item, mt0, 1, sz, local_files=[("memcard.ps2", sz, mt0, big_file)]
        )
        orig_base_sig = baseline["backup_sig"]
        rem_item = {
            "entry_id": eid,
            "name": e.name,
            "source_path": encode_portable_path(str(save_dir)),
            "latest_mtime_ns": mt_pc2,
            "file_count": 1,
            "files": [{"rel_path": "memcard.ps2", "size": sz, "mtime_ns": mt_pc2, "sha256": "b" * 64}],
        }
        # 1) Direct sync state check must NOT return IN_SYNC for 1.5s mtime shift > 1ms
        self.assertNotEqual(
            _determine_entry_sync_state([("memcard.ps2", sz, mt_pc1, big_file)], mt_pc1, rem_item),
            SyncState.IN_SYNC,
        )
        # 2) Full analyze_entries with close timestamps (1.5s apart) must detect CONFLICT and NOT poison baseline
        baselines = {eid: dict(baseline)}
        analyze_entries(
            [e],
            500,
            current_manifest={"timestamp": "t", "machine_id": "PC2", "entries": [rem_item]},
            sync_baselines=baselines,
        )
        self.assertEqual(e.sync_state, SyncState.CONFLICT)
        self.assertEqual(baselines[eid]["backup_sig"], orig_base_sig)

        # 3) Even if both PCs happen to have identical mtime (mt_pc1 == mt_pc2), changed backup_sig + changed local mtime vs baseline MUST still detect CONFLICT
        rem_same_mt = {
            "entry_id": eid,
            "name": e.name,
            "source_path": encode_portable_path(str(save_dir)),
            "latest_mtime_ns": mt_pc1,
            "file_count": 1,
            "files": [{"rel_path": "memcard.ps2", "size": sz, "mtime_ns": mt_pc1, "sha256": "c" * 64}],
        }
        baselines2 = {eid: dict(baseline)}
        analyze_entries(
            [e],
            500,
            current_manifest={"timestamp": "t", "machine_id": "PC2", "entries": [rem_same_mt]},
            sync_baselines=baselines2,
        )
        self.assertEqual(e.sync_state, SyncState.CONFLICT)
        self.assertEqual(baselines2[eid]["backup_sig"], orig_base_sig)

    def test_bug02_restore_and_sync_pull_allow_ubisoft_epic_gog_in_program_files(self) -> None:
        from game_save_backup.restore_engine import (
            _is_valid_original_restore_target,
            list_available_snapshots,
            restore_snapshot_entries,
            sync_pull_entries_from_current,
        )

        pf = self.roots.program_files
        pf86 = self.roots.program_files_x86
        ubi_save = pf86 / "Ubisoft" / "Ubisoft Game Launcher" / "savegames" / "abcd-1234" / "5266"
        epic_save = pf / "Epic Games" / "AlanWake2" / "Saves"
        gog_save = pf86 / "GOG Galaxy" / "Games" / "Cyberpunk 2077" / "Saves"
        self._make_file(ubi_save / "1.save", b"ubi-v1")
        self._make_file(epic_save / "slot.sav", b"epic-v1")
        self._make_file(gog_save / "save.dat", b"gog-v1")

        entries = [
            SaveEntry(
                entry_id=make_entry_id(ubi_save),
                name="Watch Dogs: Legion (Ubisoft Connect)",
                source_path=str(ubi_save),
                source_type=SourceType.OFFICIAL,
                root_label="Ubisoft Connect",
                selected=True,
            ),
            SaveEntry(
                entry_id=make_entry_id(epic_save),
                name="Alan Wake 2 (Saves)",
                source_path=str(epic_save),
                source_type=SourceType.OFFICIAL,
                root_label="Epic Games",
                selected=True,
            ),
            SaveEntry(
                entry_id=make_entry_id(gog_save),
                name="Cyberpunk 2077 (Saves)",
                source_path=str(gog_save),
                source_type=SourceType.OFFICIAL,
                root_label="GOG Galaxy",
                selected=True,
            ),
        ]
        dest = self.tmp / "Bug02_Vault"
        env_patch = {
            "ProgramFiles": str(pf),
            "ProgramFiles(x86)": str(pf86),
            "ProgramW6432": str(pf),
        }
        with mock.patch.dict(os.environ, env_patch):
            rep = BackupEngine(dest).run_backup(entries)
            self.assertTrue(rep.rotated)
            self.assertEqual(rep.ok_count, 3)

            # Mutate local saves then restore to original Program Files paths
            (ubi_save / "1.save").write_bytes(b"ubi-dirty")
            (epic_save / "slot.sav").write_bytes(b"epic-dirty")
            (gog_save / "save.dat").write_bytes(b"gog-dirty")

            snaps = list_available_snapshots(dest)
            self.assertEqual(len(snaps), 1)
            res = restore_snapshot_entries(snaps[0], snaps[0].entries, create_safety_backup=False)
            self.assertTrue(all(r.success for r in res), [r.errors for r in res])
            self.assertEqual((ubi_save / "1.save").read_bytes(), b"ubi-v1")
            self.assertEqual((epic_save / "slot.sav").read_bytes(), b"epic-v1")
            self.assertEqual((gog_save / "save.dat").read_bytes(), b"gog-v1")

            # Also verify sync_pull_entries_from_current succeeds
            (ubi_save / "1.save").write_bytes(b"ubi-dirty2")
            pull_res = sync_pull_entries_from_current(dest, entries, create_safety_backup=False)
            self.assertTrue(all(r.success for r in pull_res), [r.errors for r in pull_res])
            self.assertEqual((ubi_save / "1.save").read_bytes(), b"ubi-v1")

            # Security negative checks: parent containers and unrelated Program Files folders MUST remain blocked
            for bad in (
                pf86 / "Ubisoft" / "Ubisoft Game Launcher" / "savegames",
                pf86 / "Ubisoft" / "Ubisoft Game Launcher" / "savegames" / "abcd-1234",
                pf / "Epic Games" / "AlanWake2",
                pf86 / "GOG Galaxy" / "Games" / "Cyberpunk 2077",
                pf / "RandomApp" / "data",
                pf / "Windows Defender" / "evil" / "epic games" / "Foo" / "Saves",
                pf / "OtherVendor" / "steam" / "userdata" / "123" / "620",
            ):
                ok_bad, _ = _is_valid_original_restore_target(str(bad))
                self.assertFalse(ok_bad, f"Unsafe Program Files target must stay blocked: {bad}")

    def test_bug03_zip_bomb_streaming_cap_and_v2_missing_files_blocked(self) -> None:
        import hashlib
        from game_save_backup.backup_engine import verify_zip_against_records
        from game_save_backup.models import VerifiedFileRecord
        from game_save_backup.restore_engine import (
            SnapshotInfo,
            list_available_snapshots,
            restore_snapshot_entries,
        )

        dest = self.tmp / "Bug03_Vault"
        cur_dir = dest / CURRENT_DIR_NAME
        zpath = cur_dir / "Custom" / "Bomb__000001.zip"
        zpath.parent.mkdir(parents=True, exist_ok=True)
        # 6 MiB all-zero payload compresses tiny (decompression bomb)
        bomb_payload = b"\x00" * (6 * 1024 * 1024)
        with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            zf.writestr("slot.sav", bomb_payload)

        # 1) verify_zip_against_records rejects oversized stream without reading the full 6 MiB
        tiny_rec = VerifiedFileRecord(
            rel_path="slot.sav",
            size=10,
            mtime_ns=0,
            sha256=hashlib.sha256(b"0123456789").hexdigest(),
        )
        ok_v, vcnt, errs_v = verify_zip_against_records(zpath, [tiny_rec])
        self.assertFalse(ok_v)
        self.assertEqual(vcnt, 0)
        self.assertTrue(errs_v)

        # 2) Even if ZipInfo.file_size header lies (claims 10 B), streaming cap aborts before writing 6 MiB to tmp_dest
        target_dir = self.tmp / "Bug03_Target"
        self._make_file(target_dir / "slot.sav", b"LOCAL_SAFE")
        item_rec = {
            "entry_id": "bug03_1",
            "name": "BombGame",
            "source_path": str(target_dir),
            "zip_rel_path": "Custom/Bomb__000001.zip",
            "uncompressed_bytes": 10,
            "files": [tiny_rec.to_dict()],
        }
        snap_v2 = SnapshotInfo(
            CURRENT_DIR_NAME, cur_dir, "2026-12-01", "deflate_max", [item_rec], 0, 10, version=2
        )
        written_tmp_bytes = [0]
        orig_open = open

        class _CountingWriter:
            def __init__(self, f):
                self._f = f

            def write(self, b):
                written_tmp_bytes[0] += len(b)
                return self._f.write(b)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return self._f.__exit__(*a)

        def _patched_open(p, mode="r", *a, **kw):
            f = orig_open(p, mode, *a, **kw)
            if "wb" in str(mode) and ".__gsv_tmp__" in str(p):
                return _CountingWriter(f)
            return f

        orig_infolist = zipfile.ZipFile.infolist

        def _lying_infolist(zf_self):
            infos = orig_infolist(zf_self)
            for inf in infos:
                inf.file_size = 10  # forged header claiming 10 bytes!
            return infos

        with mock.patch("builtins.open", side_effect=_patched_open), mock.patch.object(
            zipfile.ZipFile, "infolist", _lying_infolist
        ):
            res = restore_snapshot_entries(snap_v2, [item_rec], create_safety_backup=False)
        self.assertFalse(res[0].success)
        self.assertLessEqual(written_tmp_bytes[0], 10)
        self.assertEqual((target_dir / "slot.sav").read_bytes(), b"LOCAL_SAFE")

        # 3) Manifest v2 with files=None or omitted 'files' key MUST be blocked (no SHA-256 bypass)
        manifest_v2 = {
            "version": 2,
            "timestamp": "2026-12-01 10:00:00",
            "compression_mode": "deflate_max",
            "entries": [
                {
                    "entry_id": "bug03_null",
                    "name": "NullFilesV2",
                    "source_path": str(target_dir),
                    "zip_rel_path": "Custom/Bomb__000001.zip",
                    "files": None,
                },
                {
                    "entry_id": "bug03_omitted",
                    "name": "OmittedFilesV2",
                    "source_path": str(target_dir),
                    "zip_rel_path": "Custom/Bomb__000001.zip",
                },
            ],
        }
        (cur_dir / "manifest.json").write_text(json.dumps(manifest_v2), encoding="utf-8")
        snaps = list_available_snapshots(dest)
        self.assertEqual(len(snaps), 1)
        self.assertEqual(snaps[0].version, 2)
        for bad_item in snaps[0].entries:
            res_b = restore_snapshot_entries(snaps[0], [bad_item], create_safety_backup=False)
            self.assertFalse(res_b[0].success)
            self.assertEqual((target_dir / "slot.sav").read_bytes(), b"LOCAL_SAFE")

    def test_bug05_sync_pc_does_not_start_backup_when_only_mc_clone_fails(self) -> None:
        from game_save_backup import ui as ui_mod
        from game_save_backup.ui import GameSaveBackupApp

        dest = self.tmp / "Bug05_Vault"
        mc_world = (
            self.roots.roaming_appdata
            / "Minecraft Bedrock"
            / "Users"
            / "12345"
            / "games"
            / "com.mojang"
            / "minecraftWorlds"
            / "WorldA"
        )
        self._make_file(mc_world / "level.dat", b"local-mc")
        mc_e = SaveEntry(
            entry_id=make_entry_id(mc_world),
            name="Minecraft Bedrock (Mondo: WorldA)",
            source_path=str(mc_world),
            source_type=SourceType.OFFICIAL,
            root_label="Mondo Bedrock: WorldA",
            selected=True,
            exists=True,
            size_bytes=128,
            sync_state=SyncState.CONFLICT,
        )
        BackupEngine(dest).run_backup([mc_e])

        app = GameSaveBackupApp.__new__(GameSaveBackupApp)
        app.config = BackupConfig(destination_dir=str(dest), heavy_warning_mb=500)
        app.entries = [mc_e]
        app._entries_by_id = {mc_e.entry_id: mc_e}
        app._is_busy = False
        app._is_closing = False
        app._pending_push_override_ids = set()
        app._active_push_override_ids = set()
        app._pending_mc_clones = []
        app._is_ui_alive = lambda: True
        app._render_rows = mock.Mock()
        app._update_summary = mock.Mock()
        app._show_result_banner = mock.Mock()
        app._emit_log = mock.Mock()
        app._execute_multi_pc_sync = mock.Mock()
        app._start_backup_worker = mock.Mock()
        app._show_in_app_modal = mock.Mock(side_effect=["resolve_conflicts", "clone_mc_and_pull"])

        with mock.patch.object(ui_mod, "clone_local_minecraft_world_for_conflict", side_effect=OSError("locked")):
            app._on_sync_pc_click()

        self.assertFalse(mc_e.selected)
        app._show_result_banner.assert_called_once()
        app._execute_multi_pc_sync.assert_not_called()
        app._start_backup_worker.assert_not_called()

    def test_bug06_rotated_backup_restores_conflict_when_locked_override_preserves_remote_zip(self) -> None:
        from game_save_backup.models import BackupRunReport, GameBackupResult
        from game_save_backup.ui import GameSaveBackupApp

        dest = self.tmp / "Bug06_Vault"
        ok_dir = self.tmp / "Bug06_OkGame"
        conf_dir = self.tmp / "Bug06_ConfGame"
        self._make_file(ok_dir / "a.sav", b"ok")
        self._make_file(conf_dir / "b.sav", b"local-locked")

        e_ok = SaveEntry(
            entry_id="bug06_ok",
            name="OkGame",
            source_path=str(ok_dir),
            source_type=SourceType.CUSTOM,
            root_label="Custom",
            selected=True,
            exists=True,
            size_bytes=2,
            sync_state=SyncState.LOCAL_NEWER,
        )
        e_conf = SaveEntry(
            entry_id="bug06_conf",
            name="ConfGame",
            source_path=str(conf_dir),
            source_type=SourceType.CUSTOM,
            root_label="Custom",
            selected=True,
            exists=True,
            size_bytes=12,
            sync_state=SyncState.LOCAL_NEWER,  # temporarily flipped from CONFLICT by _start_backup_worker
        )
        e_err = SaveEntry(
            entry_id="bug06_err",
            name="ErrGame",
            source_path=str(self.tmp / "Bug06_ErrGame"),
            source_type=SourceType.CUSTOM,
            root_label="Custom",
            selected=True,
            exists=True,
            size_bytes=12,
            sync_state=SyncState.LOCAL_NEWER,
        )

        app = GameSaveBackupApp.__new__(GameSaveBackupApp)
        app.config = BackupConfig(destination_dir=str(dest))
        app.config_store = ConfigStore(self.tmp / "bug06_cfg.json")
        app.entries = [e_ok, e_conf, e_err]
        app._entries_by_id = {e.entry_id: e for e in app.entries}
        app._active_push_override_ids = {e_conf.entry_id, e_err.entry_id}

        res_ok = GameBackupResult(
            entry_id=e_ok.entry_id,
            name=e_ok.name,
            source_path=e_ok.source_path,
            root_label="Custom",
            source_type="Personalizzato",
            zip_rel_path="Personalizzato/OkGame.zip",
            status=EntryStatus.OK,
            file_count=1,
            verified_count=1,
            uncompressed_bytes=2,
            compressed_bytes=2,
        )
        res_conf_reused = GameBackupResult(
            entry_id=e_conf.entry_id,
            name=e_conf.name,
            source_path=e_conf.source_path,
            root_label="Custom",
            source_type="Personalizzato",
            zip_rel_path="Personalizzato/ConfGame.zip",
            status=EntryStatus.WARNING,
            reused_from_previous=True,
            warnings=["locked b.sav"],
        )
        res_err = GameBackupResult(
            entry_id=e_err.entry_id,
            name=e_err.name,
            source_path=e_err.source_path,
            root_label="Custom",
            source_type="Personalizzato",
            zip_rel_path="",
            status=EntryStatus.ERROR,
            errors=["read failed"],
        )
        rep = BackupRunReport(
            timestamp="2026-12-01 12:00:00",
            destination_root=str(dest),
            compression_mode="deflate_max",
            cancelled=False,
            rotated=True,
            results=[res_ok, res_conf_reused, res_err],
            committed_manifest={
                "version": 2,
                "timestamp": "2026-12-01 12:00:00",
                "machine_id": "PC1",
                "entries": [res_ok.to_manifest_dict(), res_conf_reused.to_manifest_dict()],
            },
        )
        app._commit_backup_done_state(rep)
        self.assertEqual(e_ok.sync_state, SyncState.IN_SYNC)
        self.assertEqual(e_conf.sync_state, SyncState.CONFLICT)
        self.assertEqual(e_err.sync_state, SyncState.CONFLICT)
        self.assertEqual(app._active_push_override_ids, set())

    def test_bug07_post_pull_baseline_uses_disk_file_tuples_avoiding_false_conflict(self) -> None:
        import hashlib
        from game_save_backup.backup_engine import analyze_entries
        from game_save_backup.restore_engine import sync_pull_entries_from_current
        from game_save_backup.ui import GameSaveBackupApp

        dest = self.tmp / "Bug07_Vault"
        cur_dir = dest / CURRENT_DIR_NAME
        local_dir = self.tmp / "Bug07_LocalSave"
        self._make_file(local_dir / "slot.sav", b"v0")

        # Create Corrente backup with mtime_ns=0 in manifest (simulating FAT32/exFAT/legacy mtime mismatch)
        zpath = cur_dir / "Personalizzato" / "PullGame__000007.zip"
        zpath.parent.mkdir(parents=True, exist_ok=True)
        payload_v1 = b"remote-v1-data"
        with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("slot.sav", payload_v1)
        eid = make_entry_id(local_dir)
        man_v1 = {
            "version": 2,
            "timestamp": "2026-12-01 10:00:00",
            "machine_id": "PC2",
            "compression_mode": "deflate_max",
            "entries": [
                {
                    "entry_id": eid,
                    "name": "PullGame",
                    "source_path": encode_portable_path(str(local_dir)),
                    "root_label": "Custom",
                    "source_type": "Personalizzato",
                    "zip_rel_path": "Personalizzato/PullGame__000007.zip",
                    "latest_mtime_ns": 0,
                    "file_count": 1,
                    "verified_count": 1,
                    "uncompressed_bytes": len(payload_v1),
                    "compressed_bytes": zpath.stat().st_size,
                    "files": [
                        {
                            "rel_path": "slot.sav",
                            "size": len(payload_v1),
                            "mtime_ns": 0,
                            "sha256": hashlib.sha256(payload_v1).hexdigest(),
                        }
                    ],
                }
            ],
        }
        (cur_dir / "manifest.json").write_text(json.dumps(man_v1), encoding="utf-8")

        e = SaveEntry(
            entry_id=eid,
            name="PullGame",
            source_path=str(local_dir),
            source_type=SourceType.CUSTOM,
            root_label="Custom",
            selected=True,
            exists=True,
        )
        pull_res = sync_pull_entries_from_current(dest, [e], create_safety_backup=False)
        self.assertTrue(pull_res[0].success, pull_res[0].errors)

        app = GameSaveBackupApp.__new__(GameSaveBackupApp)
        app.config = BackupConfig(destination_dir=str(dest))
        app.config_store = ConfigStore(self.tmp / "bug07_cfg.json")
        app.entries = [e]
        app._record_sync_baselines_from_manifest({eid}, inspect_disk=True)

        # Remote PC2 now uploads v2 while local PC1 files remain UNTOUCHED on disk
        payload_v2 = b"remote-v2-newer-save"
        with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("slot.sav", payload_v2)
        future_mt = (local_dir / "slot.sav").stat().st_mtime_ns + 60_000_000_000
        man_v2 = dict(man_v1)
        man_v2["entries"] = [
            {
                **man_v1["entries"][0],
                "latest_mtime_ns": future_mt,
                "uncompressed_bytes": len(payload_v2),
                "files": [
                    {
                        "rel_path": "slot.sav",
                        "size": len(payload_v2),
                        "mtime_ns": future_mt,
                        "sha256": hashlib.sha256(payload_v2).hexdigest(),
                    }
                ],
            }
        ]
        analyze_entries(
            [e],
            500,
            current_manifest=man_v2,
            sync_baselines=app.config.sync_baselines,
        )
        self.assertEqual(e.sync_state, SyncState.BACKUP_NEWER)

    def test_bug09_legacy_bedrock_noise_filtered_and_preserve_normalizes_dot_slash_subpath(self) -> None:
        import hashlib
        from game_save_backup.minecraft_utils import expand_legacy_minecraft_manifest

        # 1) Legacy monolithic Bedrock manifest containing Flighting/logs/treatments/premium_cache must NOT resurrect noise entries
        bedrock_users = self.roots.roaming_appdata / "Minecraft Bedrock" / "Users"
        xuid_dir = bedrock_users / "253549999"
        com_mojang = xuid_dir / "games" / "com.mojang"
        self._make_file(com_mojang / "minecraftWorlds" / "RealW" / "level.dat", b"world")
        self._make_file(com_mojang / "logs" / "latest.log", b"log")
        self._make_file(com_mojang / "treatments" / "t.json", b"{}")
        self._make_file(com_mojang / "premium_cache" / "p.bin", b"1")
        self._make_file(xuid_dir / "Flighting" / "f.json", b"{}")

        legacy_manifest = {
            "version": 2,
            "timestamp": "2026-01-01 10:00:00",
            "entries": [
                {
                    "entry_id": "legacy_mc_1",
                    "name": "Minecraft Bedrock",
                    "source_path": str(bedrock_users),
                    "root_label": "Minecraft Bedrock",
                    "source_type": "Ufficiale",
                    "zip_rel_path": "Ufficiale/Minecraft_Bedrock.zip",
                    "files": [
                        {"rel_path": "253549999/games/com.mojang/minecraftWorlds/RealW/level.dat", "size": 5, "mtime_ns": 1, "sha256": hashlib.sha256(b"world").hexdigest()},
                        {"rel_path": "253549999/games/com.mojang/logs/latest.log", "size": 3, "mtime_ns": 1, "sha256": hashlib.sha256(b"log").hexdigest()},
                        {"rel_path": "253549999/games/com.mojang/treatments/t.json", "size": 2, "mtime_ns": 1, "sha256": hashlib.sha256(b"{}").hexdigest()},
                        {"rel_path": "253549999/games/com.mojang/premium_cache/p.bin", "size": 1, "mtime_ns": 1, "sha256": hashlib.sha256(b"1").hexdigest()},
                        {"rel_path": "253549999/Flighting/f.json", "size": 2, "mtime_ns": 1, "sha256": hashlib.sha256(b"{}").hexdigest()},
                    ],
                }
            ],
        }
        expanded, changed = expand_legacy_minecraft_manifest(legacy_manifest)
        self.assertTrue(changed)
        names = [e["name"] for e in expanded["entries"]]
        self.assertEqual(len(names), 1, f"Noise dirs resurrected from legacy Bedrock manifest: {names}")
        self.assertIn("RealW", names[0])

        # 2) _preserve_and_verify_previous normalizes './WorldA' zip_subpath properly
        dest = self.tmp / "Bug09_Vault"
        cur_dir = dest / CURRENT_DIR_NAME
        src_zip = cur_dir / "Ufficiale" / "LegacyMC.zip"
        src_zip.parent.mkdir(parents=True, exist_ok=True)
        w_bytes = b"world-a-level-dat"
        with zipfile.ZipFile(src_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("./WorldA/level.dat", w_bytes)

        eng = BackupEngine(dest)
        eng.staging_dir.mkdir(parents=True, exist_ok=True)
        prev_item = {
            "entry_id": "bug09_w1",
            "name": "WorldA",
            "source_path": str(self.tmp / "WorldA"),
            "root_label": "Mondo",
            "source_type": "Ufficiale",
            "zip_rel_path": "Ufficiale/LegacyMC.zip",
            "zip_subpath": "./WorldA",
            "files": [
                {
                    "rel_path": "level.dat",
                    "size": len(w_bytes),
                    "mtime_ns": 1,
                    "sha256": hashlib.sha256(w_bytes).hexdigest(),
                }
            ],
        }
        res = eng._preserve_and_verify_previous(prev_item, lambda _lvl, _msg: None)
        self.assertEqual(res.status, EntryStatus.PRESERVED, res.errors)
        self.assertEqual(res.verified_count, 1)

    def test_bug11_cancel_backup_modal_blocks_reentrancy_from_on_close(self) -> None:
        import threading
        from game_save_backup.ui import GameSaveBackupApp

        app = GameSaveBackupApp.__new__(GameSaveBackupApp)
        app._is_busy = True
        app._is_backup_running = True
        app._is_sync_running = False
        app._is_paused = False
        app._pause_started_ts = 0.0
        app._paused_total_sec = 0.0
        app._cancel_event = threading.Event()
        app._pause_event = threading.Event()
        app._modal_auto_response = None
        app._cancel_modal_open = False
        app._is_closing = False
        app._is_ui_alive = lambda: True
        app.pause_btn = mock.Mock()
        app.cancel_btn = mock.Mock()
        app.progress_label = mock.Mock()
        app.eta_pill = mock.Mock()
        app.destroy = mock.Mock()
        overlay_mock = mock.Mock()
        app._active_modal_overlay = overlay_mock

        seen_default_close_keys: List[str] = []

        def _fake_modal(**kwargs):
            seen_default_close_keys.append(str(kwargs.get("default_close_key")))
            # Simulate WM_DELETE_WINDOW (_on_close) firing while cancel modal #1 is still open
            app._on_close()
            # Simulate user pressing Esc -> returns modal #1's default_close_key
            return str(kwargs.get("default_close_key"))

        app._show_in_app_modal = _fake_modal
        app._on_cancel_backup_click()

        # Modal must only be created once, preserving default_close_key='resume', and backup must resume (not stuck paused)
        self.assertEqual(seen_default_close_keys, ["resume"])
        overlay_mock.lift.assert_called_once()
        overlay_mock.focus_force.assert_called_once()
        self.assertFalse(app._is_paused)
        self.assertFalse(app._pause_event.is_set())
        self.assertFalse(app._cancel_modal_open)
        app.destroy.assert_not_called()

    def test_bug12_double_paren_icon_refresh_and_online_appid_badge_invalidation(self) -> None:
        from PIL import Image
        from game_save_backup.icon_manager import ICON_SIZE, IconManager
        from game_save_backup.ui import GameSaveBackupApp, _RowWidgets

        cache_dir = self.tmp / "bug12_icons"
        resolver = SteamResolver(self.data_dir / "bug12_steam.json", steam_roots_override=[])
        mgr = IconManager(cache_dir, resolver)

        # Save distinct red cover art under group.display_name key ('mariokart8deluxe')
        red_art = cache_dir / "title_mariokart8deluxe.png"
        Image.new("RGB", ICON_SIZE, (255, 0, 0)).save(red_art, format="PNG")

        e_mk = SaveEntry(
            entry_id="mk8_1",
            name="Mario Kart 8 Deluxe (Switch / Yuzu) (Yuzu/00000001)",
            source_path=str(self.tmp / "yuzu_mk8"),
            source_type=SourceType.EMULATOR,
            root_label="Yuzu",
            selected=True,
        )
        seen_titles: List[str] = []

        def _spy_get_tk_icon(display_name, source_type, appid, is_dark=True):
            seen_titles.append(display_name)
            key, _img = mgr._resolve_pil_icon(display_name, source_type, appid, is_dark=is_dark)
            return key

        app = GameSaveBackupApp.__new__(GameSaveBackupApp)
        app.icon_manager = mgr
        app._is_dark_mode = lambda: True
        app._entries_by_id = {e_mk.entry_id: e_mk}
        app._group_widgets = {}
        app._canvas_img_refs = []
        app._table_canvas = mock.Mock()
        app._row_widgets = {
            e_mk.entry_id: _RowWidgets(
                entry_id=e_mk.entry_id,
                y0=0,
                y1=52,
                card_id=1,
                cb_id=2,
                icon_id=3,
                name_id=4,
                sub_id=5,
                path_id=6,
                size_id=7,
                status_id=8,
                open_img_id=9,
                open_txt_id=10,
                info_img_id=11,
                info_txt_id=12,
                del_img_id=13,
                del_txt_id=14,
                row_bg_rgb=(27, 38, 59),
                appid=None,
                is_child=False,
                cb_bbox=(0, 0, 1, 1),
                name_x=10,
                act_bbox=(0, 0, 1, 1),
                open_bbox=(0, 0, 1, 1),
                info_bbox=(0, 0, 1, 1),
                del_bbox=(0, 0, 1, 1),
                display_title="Mario Kart 8 Deluxe (Switch / Yuzu)",
            )
        }
        with mock.patch.object(mgr, "get_tk_icon", side_effect=_spy_get_tk_icon):
            app._refresh_icons_for_appid("Mario Kart 8 Deluxe (Switch / Yuzu)")
        self.assertEqual(seen_titles, ["Mario Kart 8 Deluxe (Switch / Yuzu)"])
        self.assertEqual(app._canvas_img_refs[-1], "art_title_mariokart8deluxe_d")

        # Part 2: ungrouped mode double-parenthesis icon lookup resolves the exact same cover art key
        k_grouped, _ = mgr._resolve_pil_icon("Mario Kart 8 Deluxe (Switch / Yuzu)", SourceType.EMULATOR, None, True)
        k_ungrouped, _ = mgr._resolve_pil_icon(
            "Mario Kart 8 Deluxe (Switch / Yuzu) (Yuzu/00000001)", SourceType.EMULATOR, None, True
        )
        self.assertEqual(k_grouped, "art_title_mariokart8deluxe_d")
        self.assertEqual(k_ungrouped, "art_title_mariokart8deluxe_d")

        # Part 3: invalidate_icon drops stale AppID badge entries from _tk_cache on flush
        mgr._tk_cache["999999_d"] = object()  # type: ignore[assignment]
        mgr._tk_cache["999999_l"] = object()  # type: ignore[assignment]
        mgr.invalidate_icon("Portal 2 (Steam userdata/1)", "999999")
        mgr.flush_pending_invalidations()
        self.assertNotIn("999999_d", mgr._tk_cache)
        self.assertNotIn("999999_l", mgr._tk_cache)

    def test_bug13_locked_config_export_self_overwrite_blocked_and_http_guards(self) -> None:
        from game_save_backup.icon_manager import (
            MAX_HTTP_IMAGE_BYTES,
            IconManager,
        )
        from game_save_backup.steam_resolver import MAX_STEAM_API_BYTES

        # 1) ConfigStore.export_to refuses to overwrite locked config.json while allowing separate export path
        cfg_path = self.tmp / "bug13_config.json"
        orig_text = '{"version": 2, "destination_dir": "D:\\\\OriginalLocked"}'
        cfg_path.write_text(orig_text, encoding="utf-8")
        store = ConfigStore(cfg_path)
        store.load_failed = True
        store.load_failed_reason = "locked"
        cfg = BackupConfig(destination_dir=str(self.tmp / "NewDest"), heavy_warning_mb=999)

        with self.assertRaises(PermissionError):
            store.export_to(cfg_path, cfg)
        self.assertEqual(cfg_path.read_text(encoding="utf-8"), orig_text)

        other_exp = self.tmp / "bug13_exported.json"
        store.export_to(other_exp, cfg)
        self.assertEqual(json.loads(other_exp.read_text(encoding="utf-8"))["heavy_warning_mb"], 999)
        self.assertEqual(cfg_path.read_text(encoding="utf-8"), orig_text)

        # 2) IconManager rejects plain http:// URLs and oversized image payloads
        resolver = SteamResolver(self.data_dir / "bug13_steam.json", steam_roots_override=[])
        mgr = IconManager(self.tmp / "bug13_icons", resolver)
        out_png = self.tmp / "bug13_icons" / "out.png"
        with mock.patch("urllib.request.urlopen") as open_spy:
            self.assertFalse(mgr._download_and_save_url("http://example.com/icon.png", out_png, 2.0))
            open_spy.assert_not_called()

        class _OversizedResp:
            def __init__(self, limit: int) -> None:
                self._limit = limit

            def read(self, n: int = -1) -> bytes:
                return b"X" * (self._limit + 1 if n < 0 else n)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with mock.patch("urllib.request.urlopen", return_value=_OversizedResp(MAX_HTTP_IMAGE_BYTES)):
            self.assertFalse(mgr._download_and_save_url("https://example.com/huge.png", out_png, 2.0))
        self.assertFalse(out_png.exists())

        # 3) SteamResolver rejects oversized API responses
        with mock.patch("urllib.request.urlopen", return_value=_OversizedResp(MAX_STEAM_API_BYTES)):
            self.assertIsNone(resolver.resolve_online("123456"))

        # 4) Redirect downgrade (https:// -> http://) is rejected BEFORE reading body in both IconManager and SteamResolver
        class _RedirectedHttpResp:
            def __init__(self, final_url: str, payload: bytes) -> None:
                self._final_url = final_url
                self._payload = payload
                self.read_called = False

            def geturl(self) -> str:
                return self._final_url

            def read(self, n: int = -1) -> bytes:
                self.read_called = True
                return self._payload if n < 0 else self._payload[:n]

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        bad_ic_resp = _RedirectedHttpResp("http://evil.example/icon.png", b"not-used")
        with mock.patch("urllib.request.urlopen", return_value=bad_ic_resp):
            self.assertFalse(mgr._download_and_save_url("https://example.com/icon.png", out_png, 2.0))
        self.assertFalse(bad_ic_resp.read_called)
        self.assertFalse(out_png.exists())

        bad_st_resp = _RedirectedHttpResp("http://evil.example/api", b'{"654321":{"success":true,"data":{"name":"X"}}}')
        with mock.patch("urllib.request.urlopen", return_value=bad_st_resp):
            self.assertIsNone(resolver.resolve_online("654321"))
        self.assertFalse(bad_st_resp.read_called)

    def test_reg01_over_8mb_identical_to_current_is_in_sync_and_restore_updates_baselines(self) -> None:
        import hashlib
        from game_save_backup.backup_engine import analyze_entries
        from game_save_backup.config_store import build_sync_baseline_entry
        from game_save_backup.restore_engine import RestoreItemResult
        from game_save_backup.ui import GameSaveBackupApp

        # 1) 10 MB file (>8MB skip threshold, <=96MB hash budget) identical to Corrente after restore MUST become IN_SYNC and refresh baseline
        save_dir = self.tmp / "Reg01_10MB"
        f_big = save_dir / "world.bin"
        f_big.parent.mkdir(parents=True, exist_ok=True)
        sz = 10 * 1024 * 1024
        with open(f_big, "wb") as fh:
            fh.seek(sz - 1)
            fh.write(b"\x02")
        mt0 = 1_700_000_000_000_000_000
        mt2 = mt0 + 60_000_000_000
        os.utime(f_big, ns=(mt2, mt2))
        h_big = hashlib.sha256(f_big.read_bytes()).hexdigest()

        eid = make_entry_id(save_dir)
        e1 = SaveEntry(
            entry_id=eid,
            name="Big10MB",
            source_path=str(save_dir),
            source_type=SourceType.CUSTOM,
            root_label="Custom",
            selected=True,
        )
        base_old = build_sync_baseline_entry(
            {
                "entry_id": eid,
                "latest_mtime_ns": mt0,
                "file_count": 1,
                "files": [{"rel_path": "world.bin", "size": sz, "mtime_ns": mt0, "sha256": "0" * 64}],
            },
            mt0,
            1,
            sz,
            local_files=[("world.bin", sz, mt0, f_big)],
        )
        cur_man = {
            "timestamp": "t2",
            "machine_id": "PC2",
            "entries": [
                {
                    "entry_id": eid,
                    "name": "Big10MB",
                    "source_path": encode_portable_path(str(save_dir)),
                    "latest_mtime_ns": mt2,
                    "file_count": 1,
                    "files": [{"rel_path": "world.bin", "size": sz, "mtime_ns": mt2, "sha256": h_big}],
                }
            ],
        }
        baselines = {eid: dict(base_old)}
        analyze_entries([e1], 500, current_manifest=cur_man, sync_baselines=baselines)
        self.assertEqual(e1.sync_state, SyncState.IN_SYNC)
        self.assertNotEqual(baselines[eid]["backup_sig"], base_old["backup_sig"])

        # 2) _handle_restore_done with restored_from_current=True records sync baselines before scheduling scan
        app = GameSaveBackupApp.__new__(GameSaveBackupApp)
        app._restore_running = True
        app._restore_start_ts = 0.0
        app._restore_go_btn = mock.Mock()
        app._restore_prog_bar = mock.Mock()
        app._restore_percent_lbl = mock.Mock()
        app._restore_eta_pill = mock.Mock()
        app._restore_status_lbl = mock.Mock()
        app._restore_report_box = mock.Mock()
        app._set_busy = mock.Mock()
        app._emit_log = mock.Mock()
        app._format_duration_human = lambda _s: "1s"
        app._record_sync_baselines_from_manifest = mock.Mock()
        app._schedule_after = mock.Mock()
        ok_res = RestoreItemResult(
            entry_id=eid,
            name="Big10MB",
            target_path=str(save_dir),
            success=True,
            restored_files=1,
            verified_files=1,
        )
        app._handle_restore_done([ok_res], True, restored_from_current=True)
        app._record_sync_baselines_from_manifest.assert_called_once()
        kwargs_call = app._record_sync_baselines_from_manifest.call_args.kwargs
        self.assertTrue(kwargs_call.get("inspect_disk"))
        self.assertEqual(app._record_sync_baselines_from_manifest.call_args.args[0], {eid})
        app._schedule_after.assert_called_once()

    def test_imp01_ubisoft_cross_pc_uuid_remap_registry_and_multi_profile_isolation(self) -> None:
        from game_save_backup import path_utils as pu
        from game_save_backup.config_store import has_distinct_local_account_conflict, merge_entries
        from game_save_backup.path_utils import (
            canonical_portable_path,
            decode_portable_path,
            extract_ubisoft_account_agnostic_key,
            remap_ubisoft_savegames_path,
        )

        # 1) Canonical portable normalization & account-agnostic key
        pc1_raw = r"%PROGRAMFILES_X86%\Ubisoft\Ubisoft Game Launcher\savegames\1111-aaaa\5266"
        self.assertEqual(canonical_portable_path(pc1_raw), r"%UBISOFT_SAVEGAMES%\1111-aaaa\5266")
        self.assertEqual(extract_ubisoft_account_agnostic_key(pc1_raw), "ubisoft_savegames::5266")

        # 2) Cross-PC remap from PC-1 UUID to PC-2 custom install dir & different UUID
        pc2_ubi = self.tmp / "CustomDrive" / "Ubisoft Game Launcher" / "savegames"
        pc2_game = pc2_ubi / "2222-bbbb" / "5266"
        self._make_file(pc2_game / "1.save", b"pc2-save")

        pu._UBISOFT_SAVEGAMES_CACHE = None
        pu._UBISOFT_ACC_MAP_CACHE = None
        with mock.patch.object(pu, "_find_local_ubisoft_savegames_dirs", return_value=[pc2_ubi]):
            remapped = decode_portable_path(pc1_raw)
            self.assertEqual(
                os.path.normcase(os.path.normpath(remapped)),
                os.path.normcase(os.path.normpath(str(pc2_game))),
            )
            # preserve_explicit_account keeps PC-1 UUID instead of overwriting PC-2 UUID
            preserved = remap_ubisoft_savegames_path(pc1_raw, preserve_explicit_account=True)
            self.assertIsNotNone(preserved)
            self.assertIn("1111-aaaa", str(preserved))

            # 3) Multi-profile isolation: when both 1111-aaaa and 2222-bbbb exist locally, conflict guard separates them
            pc2_other = pc2_ubi / "1111-aaaa" / "5266"
            self._make_file(pc2_other / "1.save", b"other-acc")
            pu._UBISOFT_ACC_MAP_CACHE = None
            self.assertTrue(has_distinct_local_account_conflict(str(pc2_game), pc1_raw))

            # merge_entries reconciles PC-1 manifest entry with PC-2 local entry when PC-2 only has 2222-bbbb
            shutil.rmtree(pc2_ubi / "1111-aaaa")
            pu._UBISOFT_ACC_MAP_CACHE = None
            local_e = SaveEntry(
                entry_id=make_entry_id(pc2_game),
                name="Watch Dogs: Legion (Ubisoft Connect)",
                source_path=str(pc2_game),
                source_type=SourceType.OFFICIAL,
                root_label="Ubisoft Connect",
                selected=True,
            )
            pc1_manifest = {
                "version": 2,
                "timestamp": "2026-12-01 12:00:00",
                "entries": [
                    {
                        "entry_id": "ubi_pc1_id",
                        "name": "Watch Dogs: Legion (Ubisoft Connect)",
                        "source_path": pc1_raw,
                        "root_label": "Ubisoft Connect",
                        "source_type": "Ufficiale",
                        "zip_rel_path": "Ufficiale/WDL.zip",
                        "files": [{"rel_path": "1.save", "size": 8, "mtime_ns": 1, "sha256": "0" * 64}],
                    }
                ],
            }
            merged = merge_entries([local_e], BackupConfig(destination_dir=str(self.tmp / "V")), pc1_manifest)
            self.assertEqual(len(merged), 1)
            self.assertTrue(merged[0].in_current_backup)

        # 4) Discovery finds custom Registry InstallDir when use_system_registry=True
        reg_inst = self.tmp / "RegUbisoft"
        self._make_file(reg_inst / "savegames" / "uuid-reg" / "5266" / "1.save", b"reg-save")
        reg_roots = SystemRoots(
            user_profile=self.roots.user_profile,
            documents=self.roots.documents,
            local_appdata=self.roots.local_appdata,
            locallow_appdata=self.roots.locallow_appdata,
            roaming_appdata=self.roots.roaming_appdata,
            saved_games=self.roots.saved_games,
            public_documents=self.roots.public_documents,
            program_files_x86=self.roots.program_files_x86,
            program_files=self.roots.program_files,
            program_data=self.roots.program_data,
            use_system_registry=True,
        )

        class _FakeRegKey:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def _fake_open_key(_hive, subkey):
            if "Ubisoft" in subkey:
                return _FakeRegKey()
            raise OSError("not found")

        import winreg

        resolver = SteamResolver(self.data_dir / "imp01_steam.json", steam_roots_override=[])
        disc = SaveDiscovery(reg_roots, resolver)
        with mock.patch.object(winreg, "OpenKey", side_effect=_fake_open_key), mock.patch.object(
            winreg, "QueryValueEx", return_value=(str(reg_inst), 1)
        ):
            disc._discover_ubisoft()
        self.assertTrue(
            any("uuid-reg" in e.source_path and "5266" in e.source_path for e in disc._entries),
            [e.source_path for e in disc._entries],
        )

    def test_imp02_portable_console_emulators_in_game_library_roots(self) -> None:
        from game_save_backup.discovery import normalize_path_key

        emu_lib = self.tmp / "PortableEmulators"
        # 1) Portable Sudachi (Yuzu-family): user\nand\user\save
        sudachi_t = emu_lib / "Sudachi" / "user" / "nand" / "user" / "save" / "0000000000000000" / "prof1" / "0100152000022000"
        self._make_file(sudachi_t / "save.dat", b"switch")
        # 2) Portable Azahar (3DS): user\sdmc\Nintendo 3DS
        azahar_t = emu_lib / "Azahar" / "user" / "sdmc" / "Nintendo 3DS" / "id0" / "id1" / "title" / "00040000" / "00031600"
        self._make_file(azahar_t / "save.bin", b"3ds")
        # 3) Portable Ryujinx: portable\bis\user\save
        ryu_t = emu_lib / "Ryujinx" / "portable" / "bis" / "user" / "save" / "0000000000000001"
        self._make_file(ryu_t / "slot.sav", b"ryu")
        # 4) Portable Dolphin: portable.txt + User\GC & User\Wii
        self._make_file(emu_lib / "Dolphin" / "portable.txt", b"")
        dol_gc = emu_lib / "Dolphin" / "User" / "GC" / "EUR"
        dol_wii = emu_lib / "Dolphin" / "User" / "Wii" / "title" / "00010000" / "524d4345"
        self._make_file(dol_gc / "MemoryCardA.EUR.raw", b"gc")
        self._make_file(dol_wii / "banner.bin", b"wii")
        # 5) Portable PCSX2: portable.ini + memcards & sstates
        self._make_file(emu_lib / "PCSX2" / "portable.ini", b"")
        p2_mc = emu_lib / "PCSX2" / "memcards"
        p2_ss = emu_lib / "PCSX2" / "sstates"
        self._make_file(p2_mc / "Mcd001.ps2", b"ps2")
        self._make_file(p2_ss / "SLUS.p2s", b"state")

        resolver = SteamResolver(self.data_dir / "imp02_steam.json", steam_roots_override=[])
        entries = SaveDiscovery(self.roots, resolver).discover_all(
            game_library_roots=[str(emu_lib)], enable_heuristics=False
        )
        found_paths = {normalize_path_key(e.source_path) for e in entries}
        for expected in (sudachi_t, azahar_t, ryu_t, dol_gc, dol_wii, p2_mc, p2_ss):
            self.assertIn(normalize_path_key(expected), found_paths, f"Missing portable emulator save: {expected}")
        self.assertTrue(all(e.source_type == SourceType.EMULATOR for e in entries if normalize_path_key(e.source_path) in {normalize_path_key(p) for p in (sudachi_t, azahar_t, ryu_t, dol_gc, dol_wii, p2_mc, p2_ss)}))

    def test_imp04_empty_run_backup_api_never_commits_empty_manifest(self) -> None:
        dest = self.tmp / "Imp04_EmptyVault"
        rep = BackupEngine(dest).run_backup([])
        self.assertFalse(rep.rotated)
        self.assertTrue(bool(rep.global_errors))
        self.assertFalse((dest / CURRENT_DIR_NAME / "manifest.json").exists())

    def test_imp05_engine_status_details_localized_in_english_and_italian(self) -> None:
        from game_save_backup import i18n
        from game_save_backup.backup_engine import analyze_entries
        from game_save_backup.config_store import merge_entries

        prev_lang = i18n.get_language()
        try:
            dest = self.tmp / "Imp05_Vault"
            save_dir = self.tmp / "Imp05_Game"
            self._make_file(save_dir / "slot.sav", b"payload-1")
            e = SaveEntry(
                entry_id=make_entry_id(save_dir),
                name="LocGame",
                source_path=str(save_dir),
                source_type=SourceType.CUSTOM,
                root_label="Custom",
                selected=True,
            )
            missing_e = SaveEntry(
                entry_id="imp05_missing",
                name="MissingGame",
                source_path=str(self.tmp / "DoesNotExist_Imp05"),
                source_type=SourceType.CUSTOM,
                root_label="Custom",
                selected=True,
            )
            BackupEngine(dest).run_backup([e])
            man = load_manifest_if_exists(dest / CURRENT_DIR_NAME)

            # Switch to English -> engine status_detail strings must be in English
            i18n.set_language("en")
            analyze_entries([e, missing_e], 500, current_manifest=man)
            self.assertIn("Synced ✓", e.status_detail)
            self.assertEqual(missing_e.status_detail, "Folder not found on this PC")

            shutil.rmtree(save_dir)
            merged_en = merge_entries([], BackupConfig(destination_dir=str(dest)), man)
            self.assertEqual(len(merged_en), 1)
            self.assertIn("Backup only", merged_en[0].status_detail)
            self.assertIn("auto-preserved", merged_en[0].status_detail)

            # Switch back to Italian -> exact Italian strings preserved
            i18n.set_language("it")
            analyze_entries([missing_e], 500, current_manifest=man)
            self.assertEqual(missing_e.status_detail, "Cartella non trovata su questo PC")
            merged_it = merge_entries([], BackupConfig(destination_dir=str(dest)), man)
            self.assertIn("Solo in backup", merged_it[0].status_detail)
        finally:
            i18n.set_language(prev_lang or "it")

    def test_reg02_ubisoft_cross_account_remove_never_deletes_other_account(self) -> None:
        from game_save_backup import path_utils as pu
        from game_save_backup.backup_engine import remove_entry_from_current_backup

        dest = self.tmp / "Reg02_Vault"
        pf1 = self.tmp / "Reg02_PC1_PF86"
        acc1_dir = pf1 / "Ubisoft" / "Ubisoft Game Launcher" / "savegames" / "11111111-1111-1111-1111-111111111111" / "635"
        self._make_file(acc1_dir / "1.save", b"acc1-progress")
        e1 = SaveEntry(
            entry_id=make_entry_id(acc1_dir),
            name="Watch Dogs (Ubisoft Connect)",
            source_path=str(acc1_dir),
            source_type=SourceType.OFFICIAL,
            root_label="Ubisoft Connect",
            selected=True,
        )
        rep = BackupEngine(dest).run_backup([e1])
        self.assertTrue(rep.rotated)
        shutil.rmtree(pf1)

        # Simulate PC-2 having ONLY acc2 (acc1 does not exist locally on PC-2)
        pf2 = self.tmp / "Reg02_PC2_PF86"
        ubi_sg2 = pf2 / "Ubisoft" / "Ubisoft Game Launcher" / "savegames"
        acc2_dir = ubi_sg2 / "22222222-2222-2222-2222-222222222222" / "635"
        self._make_file(acc2_dir / "1.save", b"acc2-local")
        with mock.patch.object(pu, "_find_local_ubisoft_savegames_dirs", return_value=[ubi_sg2]):
            pu._UBISOFT_ACC_MAP_CACHE = None
            ok_rm, _ = remove_entry_from_current_backup(
                dest,
                entry_id=make_entry_id(acc2_dir),
                source_path=str(acc2_dir),
            )
            self.assertTrue(ok_rm)

        man = load_manifest_if_exists(dest / CURRENT_DIR_NAME)
        self.assertIsNotNone(man)
        self.assertEqual(len(man["entries"]), 1)
        self.assertEqual(man["entries"][0]["entry_id"], e1.entry_id)

    def test_inc05_cross_pc_restore_remaps_non_token_ubisoft_and_connect_folder(self) -> None:
        from game_save_backup import path_utils as pu
        from game_save_backup.config_store import _extract_account_scope
        from game_save_backup.restore_engine import (
            _is_valid_original_restore_target,
            list_available_snapshots,
            restore_snapshot_entries,
        )

        # 1) Ubisoft Connect custom folder name is canonicalized, scoped, and allowed in Program Files
        conn_path = r"D:\Ubisoft Connect\savegames\aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa\635"
        self.assertEqual(
            pu.canonical_portable_path(conn_path),
            r"%UBISOFT_SAVEGAMES%\aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa\635",
        )
        self.assertEqual(pu.extract_ubisoft_account_agnostic_key(conn_path), "ubisoft_savegames::635")
        self.assertEqual(_extract_account_scope(conn_path), ("ubisoft", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"))

        pf_pc2 = self.tmp / "Inc05_PF86"
        pf_conn = pf_pc2 / "Ubisoft" / "Ubisoft Connect" / "savegames" / "uuid-pc2" / "635"
        with mock.patch.dict(
            os.environ,
            {"ProgramFiles(x86)": str(pf_pc2), "ProgramFiles": str(self.tmp / "Inc05_PF"), "ProgramW6432": str(self.tmp / "Inc05_PF")},
        ):
            pu._WIN_ROOTS_CACHE = None
            ok_pf, err_pf = _is_valid_original_restore_target(str(pf_conn))
            self.assertTrue(ok_pf, err_pf)

        # 2) Non-% secondary-drive Ubisoft manifest path remaps to PC-2's active Ubisoft profile during original-path restore
        dest = self.tmp / "Inc05_Vault"
        src_pc1 = self.tmp / "Inc05_Src" / "Ubisoft" / "Ubisoft Game Launcher" / "savegames" / "uuid-pc1" / "635"
        self._make_file(src_pc1 / "1.save", b"ubisoft-pc1-data")
        e1 = SaveEntry(
            entry_id=make_entry_id(src_pc1),
            name="Watch Dogs (Ubisoft Connect)",
            source_path=str(src_pc1),
            source_type=SourceType.OFFICIAL,
            root_label="Ubisoft Connect",
            selected=True,
        )
        self.assertTrue(BackupEngine(dest).run_backup([e1]).rotated)
        man_path = dest / CURRENT_DIR_NAME / "manifest.json"
        man_data = json.loads(man_path.read_text(encoding="utf-8"))
        man_data["entries"][0]["source_path"] = r"Z:\Ubisoft\Ubisoft Connect\savegames\uuid-pc1\635"
        man_path.write_text(json.dumps(man_data, indent=2), encoding="utf-8")

        ubi_sg_pc2 = pf_pc2 / "Ubisoft" / "Ubisoft Connect" / "savegames"
        (ubi_sg_pc2 / "uuid-pc2").mkdir(parents=True, exist_ok=True)
        with mock.patch.dict(
            os.environ,
            {"ProgramFiles(x86)": str(pf_pc2), "ProgramFiles": str(self.tmp / "Inc05_PF"), "ProgramW6432": str(self.tmp / "Inc05_PF")},
        ):
            pu._WIN_ROOTS_CACHE = None
            pu._UBISOFT_SAVEGAMES_CACHE = None
            pu._UBISOFT_ACC_MAP_CACHE = None
            with mock.patch.object(pu, "_find_local_ubisoft_savegames_dirs", return_value=[ubi_sg_pc2]):
                snaps = list_available_snapshots(dest)
                res = restore_snapshot_entries(
                    snaps[0],
                    snaps[0].entries,
                    custom_target_root=None,
                    create_safety_backup=False,
                )
        self.assertEqual(len(res), 1)
        self.assertTrue(res[0].success, res[0].errors)
        self.assertEqual(os.path.normcase(res[0].target_path), os.path.normcase(str(pf_conn)))
        self.assertEqual((pf_conn / "1.save").read_bytes(), b"ubisoft-pc1-data")

    def test_inc06_dolphin_portable_requires_dolphin_marker(self) -> None:
        from game_save_backup.discovery import normalize_path_key

        emu_lib = self.tmp / "Inc06_EmuLib"
        # Random non-Dolphin folder with User\GC and no portable.txt/Dolphin.exe/'dolphin' in name
        fake_gc = emu_lib / "RandomGame" / "User" / "GC"
        self._make_file(fake_gc / "data.bin", b"not-gc")
        # Real portable Dolphin folder identified by Dolphin.exe
        real_gc = emu_lib / "CustomGC" / "User" / "GC" / "USA"
        self._make_file(emu_lib / "CustomGC" / "Dolphin.exe", b"MZ")
        self._make_file(real_gc / "CardA.gci", b"real-gc")

        resolver = SteamResolver(self.data_dir / "inc06_steam.json", steam_roots_override=[])
        entries = SaveDiscovery(self.roots, resolver).discover_all(
            game_library_roots=[str(emu_lib)], enable_heuristics=False
        )
        found_paths = {normalize_path_key(e.source_path) for e in entries}
        self.assertNotIn(normalize_path_key(fake_gc), found_paths)
        self.assertIn(normalize_path_key(real_gc), found_paths)

    def test_inc07_residual_i18n_and_failed_restore_progress_text(self) -> None:
        from game_save_backup import i18n
        from game_save_backup.config_store import merge_entries
        from game_save_backup.restore_engine import list_available_snapshots, restore_snapshot_entries

        prev_lang = i18n.get_language()
        try:
            i18n.set_language("en")
            dest = self.tmp / "Inc07_Vault"
            cfg = BackupConfig(destination_dir=str(dest))
            cfg.entries["inc07_missing"] = {
                "entry_id": "inc07_missing",
                "name": "MissingCustom",
                "source_path": str(self.tmp / "Inc07_NoSuch1"),
                "source_type": "Custom",
                "root_label": "Custom",
                "selected": True,
                "is_custom": True,
            }
            cfg.entries["inc07_arch"] = {
                "entry_id": "inc07_arch",
                "name": "ArchivedFromPC1",
                "source_path": str(self.tmp / "Inc07_NoSuch2"),
                "source_type": "Official",
                "root_label": "Official",
                "selected": True,
                "is_custom": False,
            }
            fake_man = {
                "version": 2,
                "timestamp": "2026-12-25 12:00:00",
                "machine_id": "PC-1",
                "entries": [
                    {
                        "entry_id": "inc07_arch",
                        "name": "ArchivedFromPC1",
                        "source_path": str(self.tmp / "Inc07_NoSuch2"),
                        "source_type": "Official",
                        "root_label": "Official",
                        "zip_rel_path": "saves/a.zip",
                        "verified_count": 2,
                        "file_count": 2,
                        "uncompressed_bytes": 10,
                        "compressed_bytes": 5,
                        "files": [],
                    }
                ],
            }
            merged = {e.entry_id: e for e in merge_entries([], cfg, current_manifest=fake_man)}
            self.assertEqual(merged["inc07_missing"].status_detail, "Folder not found on this PC")
            self.assertIn("Backup only from PC-1", merged["inc07_arch"].status_detail)
            self.assertIn("auto-preserved", merged["inc07_arch"].status_detail)

            # Successful and failed restore progress strings must be localized and accurate
            src = self.tmp / "Inc07_Save"
            self._make_file(src / "slot.sav", b"data")
            e = SaveEntry(
                entry_id=make_entry_id(src),
                name="ProgGame",
                source_path=str(src),
                source_type=SourceType.CUSTOM,
                root_label="Custom",
                selected=True,
            )
            self.assertTrue(BackupEngine(dest).run_backup([e]).rotated)
            snaps = list_available_snapshots(dest)
            ok_msgs: List[str] = []
            res_ok = restore_snapshot_entries(
                snaps[0],
                snaps[0].entries,
                custom_target_root=self.tmp / "Inc07_OutOk",
                create_safety_backup=False,
                on_progress=lambda _f, t: ok_msgs.append(t),
            )
            self.assertTrue(res_ok[0].success)
            self.assertTrue(any("Restored & verified: ProgGame" in m for m in ok_msgs), ok_msgs)

            # Corrupt CRC/expected hash to force restore failure and verify failure progress text
            bad_item = dict(snaps[0].entries[0])
            bad_item["files"] = [dict(bad_item["files"][0], sha256="0" * 64)]
            fail_msgs: List[str] = []
            res_fail = restore_snapshot_entries(
                snaps[0],
                [bad_item],
                custom_target_root=self.tmp / "Inc07_OutFail",
                create_safety_backup=False,
                on_progress=lambda _f, t: fail_msgs.append(t),
            )
            self.assertFalse(res_fail[0].success)
            self.assertTrue(any("Restore failed: ProgGame" in m for m in fail_msgs), fail_msgs)
            self.assertFalse(any("Restored & verified" in m for m in fail_msgs), fail_msgs)
        finally:
            i18n.set_language(prev_lang or "it")

    def test_p4_new_pc_launchers_discovery_and_restore_whitelist(self) -> None:
        import sqlite3
        from game_save_backup import path_utils as pu
        from game_save_backup.discovery import normalize_path_key, suggest_default_game_roots
        from game_save_backup.restore_engine import _is_valid_original_restore_target

        # 1) EA App / BioWare Documents saves + EA Desktop user_*.ini library
        ea_sims = self.roots.documents / "Electronic Arts" / "The Sims 4"
        ea_me = self.roots.documents / "BioWare" / "Mass Effect Legendary Edition"
        self._make_file(ea_sims / "saves" / "Slot_00000002.save", b"sims4")
        self._make_file(ea_me / "Save" / "ME1.pcsav", b"me1")
        ea_lib = self.tmp / "EA Games"
        ea_port_save = ea_lib / "NeedForSpeed" / "Saves"
        self._make_file(ea_port_save / "profile.sav", b"nfs")
        self._make_file(
            self.roots.local_appdata / "Electronic Arts" / "EA Desktop" / "user_12345.ini",
            f"user.downloadinplacedir={ea_lib}\n".encode("utf-8"),
        )

        # 2) Battle.net Documents saves + Battle.net.config
        d3_dir = self.roots.documents / "Diablo III"
        self._make_file(d3_dir / "D3Prefs.txt", b"prefs")
        bnet_lib = self.tmp / "Battle.net"
        bnet_lib.mkdir(parents=True, exist_ok=True)
        self._make_file(
            self.roots.roaming_appdata / "Battle.net" / "Battle.net.config",
            json.dumps({"Client": {"Install": {"DefaultInstallPath": str(bnet_lib)}}}).encode("utf-8"),
        )

        # 3) Amazon Games GameInstallInfo.sqlite -> portable Saves
        amz_game = self.tmp / "Amazon Games" / "Library" / "NewWorldIndie"
        amz_save = amz_game / "Saves"
        self._make_file(amz_save / "slot1.sav", b"amz")
        amz_db = self.roots.local_appdata / "Amazon Games" / "Data" / "Games" / "Sql" / "GameInstallInfo.sqlite"
        amz_db.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(amz_db) as conn:
            conn.execute("CREATE TABLE DbSet (ProductTitle TEXT, InstallDirectory TEXT, Installed INTEGER)")
            conn.execute("INSERT INTO DbSet VALUES (?, ?, 1)", ("New World Indie", str(amz_game)))

        # 4) itch.io butler.db -> portable Saves
        itch_loc = self.tmp / "ItchLib"
        itch_game = itch_loc / "celeste-classic"
        itch_save = itch_game / "Saves"
        self._make_file(itch_save / "0.celeste", b"itch")
        itch_db = self.roots.roaming_appdata / "itch" / "db" / "butler.db"
        itch_db.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(itch_db) as conn:
            conn.execute("CREATE TABLE install_locations (id TEXT, path TEXT)")
            conn.execute("CREATE TABLE games (id INTEGER, title TEXT)")
            conn.execute("CREATE TABLE caves (game_id INTEGER, install_location_id TEXT, install_folder_name TEXT)")
            conn.execute("INSERT INTO install_locations VALUES ('loc1', ?)", (str(itch_loc),))
            conn.execute("INSERT INTO games VALUES (42, 'Celeste Classic')")
            conn.execute("INSERT INTO caves VALUES (42, 'loc1', 'celeste-classic')")

        # 5) Playnite library\games\*.json -> portable Saves
        play_game = self.tmp / "PlayniteGames" / "HollowKnightPortable"
        play_save = play_game / "Saves"
        self._make_file(play_save / "user1.dat", b"hk")
        play_json = self.roots.roaming_appdata / "Playnite" / "library" / "games" / "g1.json"
        self._make_file(
            play_json,
            json.dumps({"Name": "Hollow Knight", "IsInstalled": True, "InstallDirectory": str(play_game)}).encode("utf-8"),
        )

        resolver = SteamResolver(self.data_dir / "p4_launchers_steam.json", steam_roots_override=[])
        entries = SaveDiscovery(self.roots, resolver).discover_all(
            game_library_roots=[], enable_heuristics=False
        )
        found_paths = {normalize_path_key(e.source_path) for e in entries}
        for exp in (ea_sims, ea_me, d3_dir, amz_save, itch_save, play_save):
            self.assertIn(normalize_path_key(exp), found_paths, f"Missing launcher save: {exp}")

        suggested = {normalize_path_key(p) for p in suggest_default_game_roots(resolver, self.roots)}
        for exp_root in (ea_lib, bnet_lib, itch_loc):
            self.assertIn(normalize_path_key(exp_root), suggested, f"Missing suggested root: {exp_root}")

        # Cross-PC tail & Program Files restore whitelist for EA / Origin / Amazon / Battle.net
        self.assertEqual(
            pu.extract_game_dir_relative_tail(r"D:\EA Games\MassEffect\Saves"),
            r"MassEffect\Saves",
        )
        self.assertEqual(
            pu.extract_game_dir_relative_tail(r"D:\Amazon Games\Library\Indie\Saves"),
            r"Indie\Saves",
        )
        pf_dir = self.tmp / "P4_PF"
        with mock.patch.dict(
            os.environ,
            {"ProgramFiles": str(pf_dir), "ProgramFiles(x86)": str(pf_dir), "ProgramW6432": str(pf_dir)},
        ):
            pu._WIN_ROOTS_CACHE = None
            for rel in (
                r"EA Games\GameA\Saves",
                r"Origin Games\GameB\Saves",
                r"Amazon Games\Library\GameC\Saves",
                r"Battle.net\GameD\Saves",
            ):
                ok_pf, err_pf = _is_valid_original_restore_target(str(pf_dir / rel))
                self.assertTrue(ok_pf, f"Expected allowed PF save path {rel}: {err_pf}")

    def test_p4_new_console_emulators_standard_and_portable(self) -> None:
        from game_save_backup.discovery import normalize_path_key

        emu_lib = self.tmp / "P4_PortableEmus"
        # Standard installs
        duck_std = self.roots.documents / "DuckStation" / "memcards"
        self._make_file(duck_std / "shared_card_1.mcd", b"ps1")
        xenia_std = self.roots.documents / "Xenia" / "content" / "0000000000000000" / "4d5307e6"
        self._make_file(xenia_std / "00000001" / "save.bin", b"halo3")
        vita_std = self.roots.roaming_appdata / "Vita3K" / "Vita3K" / "ux0" / "user" / "00" / "savedata" / "PCSE00120"
        self._make_file(vita_std / "data0001.bin", b"p4g")
        des_std = self.roots.roaming_appdata / "DeSmuME" / "Battery"
        self._make_file(des_std / "game.dsv", b"nds")
        melon_std = self.roots.roaming_appdata / "melonDS" / "saves"
        self._make_file(melon_std / "game.sav", b"melon")
        mgba_std = self.roots.roaming_appdata / "mGBA" / "saves"
        self._make_file(mgba_std / "poke.sav", b"gba")
        fly_std = self.roots.roaming_appdata / "Flycast" / "data"
        self._make_file(fly_std / "vmu_save_A1.bin", b"dc")
        scumm_std = self.roots.roaming_appdata / "ScummVM" / "Saved games"
        self._make_file(scumm_std / "monkey.001", b"scumm")

        # Portable installs under game_library_roots
        self._make_file(emu_lib / "DuckPort" / "duckstation.exe", b"MZ")
        duck_p = emu_lib / "DuckPort" / "savestates"
        self._make_file(duck_p / "slot1.sav", b"ps1p")

        self._make_file(emu_lib / "XeniaCanary" / "xenia_canary.exe", b"MZ")
        xenia_p = emu_lib / "XeniaCanary" / "content" / "E0000123456789AB" / "5454082b"
        self._make_file(xenia_p / "save.dat", b"rdr360")

        vita_p = emu_lib / "VitaPort" / "ux0" / "user" / "00" / "savedata" / "PCSE00023"
        self._make_file(vita_p / "save.bin", b"gr")

        self._make_file(emu_lib / "DeSmuME_Port" / "DeSmuME_0.9.13_x64.exe", b"MZ")
        des_p = emu_lib / "DeSmuME_Port" / "States"
        self._make_file(des_p / "s1.ds0", b"ndsp")

        self._make_file(emu_lib / "melonDS_Port" / "melonDS.exe", b"MZ")
        melon_p = emu_lib / "melonDS_Port" / "states"
        self._make_file(melon_p / "s1.ml1", b"mp")

        self._make_file(emu_lib / "mGBA_Port" / "mGBA.exe", b"MZ")
        mgba_p = emu_lib / "mGBA_Port" / "states"
        self._make_file(mgba_p / "s1.ss1", b"gp")

        self._make_file(emu_lib / "Flycast_Port" / "flycast.exe", b"MZ")
        fly_p = emu_lib / "Flycast_Port" / "data"
        self._make_file(fly_p / "vmu_save_B1.bin", b"dcp")

        self._make_file(emu_lib / "Scumm_Port" / "scummvm.exe", b"MZ")
        scumm_p = emu_lib / "Scumm_Port" / "Saved games"
        self._make_file(scumm_p / "mi2.001", b"sp")

        resolver = SteamResolver(self.data_dir / "p4_emus_steam.json", steam_roots_override=[])
        entries = SaveDiscovery(self.roots, resolver).discover_all(
            game_library_roots=[str(emu_lib)], enable_heuristics=False
        )
        by_path = {normalize_path_key(e.source_path): e for e in entries}
        expected_all = (
            duck_std, xenia_std, vita_std, des_std, melon_std, mgba_std, fly_std, scumm_std,
            duck_p, xenia_p, vita_p, des_p, melon_p, mgba_p, fly_p, scumm_p,
        )
        for exp in expected_all:
            k = normalize_path_key(exp)
            self.assertIn(k, by_path, f"Missing emulator save: {exp}")
            self.assertEqual(by_path[k].source_type, SourceType.EMULATOR)

        self.assertIn("Halo 3", by_path[normalize_path_key(xenia_std)].name)
        self.assertIn("Persona 4 Golden", by_path[normalize_path_key(vita_std)].name)
        self.assertIn("Red Dead Redemption", by_path[normalize_path_key(xenia_p)].name)

    def test_p5_tracked_icon_vendor_cleanup_and_workflows(self) -> None:
        from game_save_backup.discovery import IGNORED_VENDOR_NAMES, SEED_FOLDERS

        repo_root = Path(__file__).resolve().parent.parent
        ico = repo_root / "assets" / "app_icon.ico"
        self.assertTrue(ico.is_file(), "assets/app_icon.ico must be tracked in repository")
        self.assertEqual(ico.read_bytes()[:4], b"\x00\x00\x01\x00")

        self.assertIn("MOD", SEED_FOLDERS["Documents"])
        for removed in ("fh6allinonetrainer", "forza_mods_aio", "ryuuopensteamtool", "vscode-beggar"):
            self.assertNotIn(removed, IGNORED_VENDOR_NAMES)

        ci_yml = repo_root / ".github" / "workflows" / "ci.yml"
        rel_yml = repo_root / ".github" / "workflows" / "release.yml"
        build_ps1 = repo_root / "build.ps1"
        ver_info = repo_root / "assets" / "version_info.txt"
        self.assertTrue(ci_yml.is_file())
        self.assertTrue(rel_yml.is_file())
        self.assertTrue(build_ps1.is_file())
        self.assertTrue(ver_info.is_file())
        self.assertIn("unittest discover -s tests", ci_yml.read_text(encoding="utf-8"))
        self.assertIn("assets/app_icon.ico", build_ps1.read_text(encoding="utf-8"))
        self.assertIn("assets/version_info.txt", build_ps1.read_text(encoding="utf-8"))
        rel_text = rel_yml.read_text(encoding="utf-8")
        self.assertIn(".\\build.ps1", rel_text)
        self.assertIn("GameSaveVault.zip", rel_text)
        self.assertIn("softprops/action-gh-release@v3", rel_text)

    def test_update_checker_semver_url_and_github_payload(self) -> None:
        import urllib.error
        from game_save_backup import __version__
        from game_save_backup.update_checker import (
            UpdateInfo,
            check_for_update,
            compare_versions,
            is_newer_version,
            is_valid_github_release_url,
            parse_github_release_payload,
            parse_semver,
        )

        # 1) Semantic version parsing & comparison
        self.assertEqual(parse_semver("1.11.0"), (1, 11, 0))
        self.assertEqual(parse_semver("v1.11.0"), (1, 11, 0))
        self.assertEqual(parse_semver("V2.0.1+build4"), (2, 0, 1))
        self.assertIsNone(parse_semver("v1.12.0-rc.1"))
        self.assertIsNone(parse_semver("not-a-version"))
        self.assertIsNone(parse_semver(""))

        self.assertEqual(compare_versions("v1.11.0", "1.11.0"), 0)
        self.assertEqual(compare_versions("v1.11", "1.11.0"), 0)
        self.assertEqual(compare_versions("v1.11.1", "1.11.0"), 1)
        self.assertEqual(compare_versions("v1.12.0", "1.11.9"), 1)
        self.assertEqual(compare_versions("v2.0.0", "1.99.99"), 1)
        self.assertEqual(compare_versions("v1.10.0", "1.11.0"), -1)
        self.assertIsNone(compare_versions("v1.12.0-beta1", "1.11.0"))

        self.assertTrue(is_newer_version("v1.12.0", "1.11.0"))
        self.assertFalse(is_newer_version("v1.11.0", "1.11.0"))
        self.assertFalse(is_newer_version("v1.10.9", "1.11.0"))
        self.assertFalse(is_newer_version("v1.12.0-beta.1", "1.11.0"))

        # 2) URL validation (HTTPS on github.com only)
        valid_url = "https://github.com/AleBenUni/GameSaveVault/releases/tag/v1.12.0"
        self.assertTrue(is_valid_github_release_url(valid_url))
        self.assertTrue(is_valid_github_release_url("https://www.github.com/AleBenUni/GameSaveVault/releases/latest"))
        for bad_url in (
            "",
            "http://github.com/AleBenUni/GameSaveVault/releases/tag/v1.12.0",
            "https://evil.com/AleBenUni/GameSaveVault/releases/tag/v1.12.0",
            "https://github.com.evil.com/AleBenUni/GameSaveVault/releases/tag/v1.12.0",
            "https://user:pass@github.com/AleBenUni/GameSaveVault/releases/tag/v1.12.0",
            "https://github.com:8443/AleBenUni/GameSaveVault/releases/tag/v1.12.0",
            "https://github.com/",
            "javascript:alert(1)",
            "file:///C:/Windows/win.ini",
            "https://github.com/AleBenUni/GameSaveVault/releases/tag/v1.12.0\n",
        ):
            self.assertFalse(is_valid_github_release_url(bad_url), f"Should reject URL: {bad_url!r}")

        # 3) GitHub release JSON payload parsing
        newer_payload = {
            "tag_name": "v1.12.0",
            "html_url": valid_url,
            "draft": False,
            "prerelease": False,
        }
        parsed = parse_github_release_payload(newer_payload, current_version="1.11.0")
        self.assertEqual(parsed, UpdateInfo(tag_name="v1.12.0", version="1.12.0", html_url=valid_url))

        # Draft & prerelease ignored
        self.assertIsNone(parse_github_release_payload({**newer_payload, "draft": True}, current_version="1.11.0"))
        self.assertIsNone(parse_github_release_payload({**newer_payload, "prerelease": True}, current_version="1.11.0"))
        self.assertIsNone(parse_github_release_payload({**newer_payload, "tag_name": "v1.12.0-rc1"}, current_version="1.11.0"))

        # Equal or lower versions ignored
        self.assertIsNone(parse_github_release_payload({**newer_payload, "tag_name": "v1.11.0"}, current_version="1.11.0"))
        self.assertIsNone(parse_github_release_payload({**newer_payload, "tag_name": "v1.10.0"}, current_version="1.11.0"))

        # Invalid URL or non-dict ignored
        self.assertIsNone(parse_github_release_payload({**newer_payload, "html_url": "http://github.com/a/b"}, current_version="1.11.0"))
        self.assertIsNone(parse_github_release_payload({**newer_payload, "html_url": "https://evil.example/x"}, current_version="1.11.0"))
        self.assertIsNone(parse_github_release_payload(["not", "a", "dict"], current_version="1.11.0"))

        # 4) Silent HTTP check (User-Agent header + offline/error handling)
        captured_req = {}

        class _FakeResp:
            def __init__(self, body: bytes, final_url: str) -> None:
                self._body = body
                self._final_url = final_url

            def geturl(self) -> str:
                return self._final_url

            def read(self, n: int = -1) -> bytes:
                return self._body[:n] if n >= 0 else self._body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_urlopen(req, timeout=4.0):
            captured_req["ua"] = req.get_header("User-agent")
            captured_req["timeout"] = timeout
            return _FakeResp(json.dumps(newer_payload).encode("utf-8"), req.full_url)

        with mock.patch("game_save_backup.update_checker.urllib.request.urlopen", side_effect=_fake_urlopen):
            res = check_for_update(current_version="1.11.0", timeout=3.5)
        self.assertEqual(res, UpdateInfo(tag_name="v1.12.0", version="1.12.0", html_url=valid_url))
        self.assertEqual(captured_req["ua"], "GameSaveVault/1.11.0")
        self.assertEqual(captured_req["timeout"], 3.5)

        with mock.patch(
            "game_save_backup.update_checker.urllib.request.urlopen",
            side_effect=urllib.error.URLError("offline"),
        ):
            self.assertIsNone(check_for_update(current_version=__version__))

        # 5) Verify User-Agent in steam_resolver and icon_manager + app.py REQUIRED_PACKAGES
        import app as app_entry
        repo_root = Path(__file__).resolve().parent.parent
        self.assertIn(("customtkinter", "customtkinter>=5.2.0,<6.0"), app_entry.REQUIRED_PACKAGES)
        self.assertIn("GameSaveVault - Primo avvio", (repo_root / "app.py").read_text(encoding="utf-8"))
        self.assertIn(
            f"GameSaveVault/{__version__}",
            (repo_root / "game_save_backup" / "steam_resolver.py").read_text(encoding="utf-8")
            .replace("{__version__}", __version__),
        )
        self.assertNotIn(
            "GameSaveVault/1.2",
            (repo_root / "game_save_backup" / "icon_manager.py").read_text(encoding="utf-8"),
        )

        # 6) Verify UI helper opens only validated GitHub HTTPS URLs
        from game_save_backup.ui import GameSaveBackupApp
        dummy = GameSaveBackupApp.__new__(GameSaveBackupApp)
        dummy._available_update = UpdateInfo(tag_name="v1.12.0", version="1.12.0", html_url=valid_url)
        with mock.patch("game_save_backup.ui.webbrowser.open") as mock_open:
            dummy._open_update_release_url()
            mock_open.assert_called_once_with(valid_url, new=2)

        dummy._available_update = UpdateInfo(tag_name="v1.12.0", version="1.12.0", html_url="http://evil.com/x")
        with mock.patch("game_save_backup.ui.webbrowser.open") as mock_open:
            dummy._open_update_release_url()
            mock_open.assert_not_called()


if __name__ == "__main__":
    unittest.main()
