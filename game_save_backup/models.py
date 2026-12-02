"""Data models for GameSaveBackup / GameSaveVault."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional

from .path_utils import (
    decode_portable_path,
    encode_portable_path,
    get_machine_id,
    normalize_manifest_rel_path,
)


def _tr_label(key: str, default: str) -> str:
    """Lazy i18n lookup with safe fallback when i18n module is unavailable."""
    try:
        from .i18n import tr

        val = tr(key)
        if val and val != key:
            return val
    except Exception:
        pass
    return default


class SourceType(str, Enum):
    OFFICIAL = "Ufficiale"
    EMULATOR = "Emulatore"
    GAME_DIR = "Cartella Gioco"
    SYSTEM = "Sistema"
    CANDIDATE = "Candidato"
    CUSTOM = "Personalizzato"

    def display_label(self) -> str:
        """Human-friendly UI label (decoupled from serialized manifest/config value for backward compatibility)."""
        default = "Standalone / SteamEmu" if self is SourceType.EMULATOR else self.value
        return _tr_label(f"enum.source_type.{self.name.lower()}", default)

    @classmethod
    def from_any(cls, raw: object, default: "SourceType" = None) -> "SourceType":  # type: ignore[assignment]
        fallback = cls.CUSTOM if default is None else default
        if isinstance(raw, cls):
            return raw
        txt = str(raw or "").strip()
        if not txt:
            return fallback
        if "." in txt and txt.startswith("SourceType."):
            txt = txt.split(".", 1)[1]
            try:
                return cls[txt]
            except KeyError:
                pass
        try:
            return cls(txt)
        except ValueError:
            pass
        low = txt.lower()
        for member in cls:
            if (
                member.name.lower() == low
                or member.display_label().lower() == low
                or member.value.lower() == low
            ):
                return member
        aliases = {
            "official": cls.OFFICIAL,
            "ufficiale": cls.OFFICIAL,
            "ufficiali": cls.OFFICIAL,
            "emulator": cls.EMULATOR,
            "emulatore": cls.EMULATOR,
            "emulatori": cls.EMULATOR,
            "standalone / steamemu": cls.EMULATOR,
            "standalone / drm-free": cls.EMULATOR,
            "standalone / drm-free / steamemu": cls.EMULATOR,
            "game_dir": cls.GAME_DIR,
            "game folder": cls.GAME_DIR,
            "cartella gioco": cls.GAME_DIR,
            "system": cls.SYSTEM,
            "sistema": cls.SYSTEM,
            "candidate": cls.CANDIDATE,
            "candidato": cls.CANDIDATE,
            "candidati": cls.CANDIDATE,
            "custom": cls.CUSTOM,
            "personalizzato": cls.CUSTOM,
            "personalizzati": cls.CUSTOM,
        }
        if low in aliases:
            return aliases[low]
        return fallback


class EntryStatus(str, Enum):
    READY = "Pronto"
    CANDIDATE = "Candidato (da confermare)"
    ARCHIVED_ONLY = "Solo in backup"
    HEAVY = "Avviso: cartella pesante"
    MISSING = "Cartella non trovata"
    INACCESSIBLE = "Errore accesso"
    RUNNING = "In corso..."
    VERIFYING = "Verifica SHA-256..."
    OK = "Verificato OK"
    UNCHANGED = "Invariato (Verificato)"
    PRESERVED = "Conservato nel backup"
    WARNING = "Avviso"
    ERROR = "Errore"

    def display_label(self) -> str:
        return _tr_label(f"enum.entry_status.{self.name.lower()}", self.value)


class SyncState(str, Enum):
    UNKNOWN = "Non verificato"
    IN_SYNC = "Sincronizzato ✓"
    BACKUP_NEWER = "Da scaricare (Backup più recente ⬇)"
    LOCAL_NEWER = "Da salvare (PC locale più recente ⬆)"
    LOCAL_ONLY = "Solo su questo PC (Nuovo ⬆)"
    BACKUP_ONLY = "Solo nel backup (Da altro PC)"
    CONFLICT = "Conflitto Multi-PC (Modificato su entrambi ⚠)"

    def display_label(self) -> str:
        return _tr_label(f"enum.sync_state.{self.name.lower()}", self.value)


@dataclass
class SaveEntry:
    """Represents a single game/app save folder tracked by the backup tool."""

    entry_id: str
    name: str
    source_path: str
    source_type: SourceType
    root_label: str
    selected: bool = True
    is_custom: bool = False
    is_candidate: bool = False
    ignored: bool = False
    appid: Optional[str] = None
    notes: str = ""

    # Runtime-computed metadata (not necessarily persisted)
    exists: bool = True
    size_bytes: Optional[int] = None
    file_count: Optional[int] = None
    in_current_backup: bool = False
    backup_compressed_bytes: Optional[int] = None
    backup_uncompressed_bytes: Optional[int] = None
    backup_file_count: Optional[int] = None
    last_backup_timestamp: Optional[str] = None
    archived_zip_rel_path: Optional[str] = None
    archived_zip_subpath: Optional[str] = None
    legacy_parent_entry_id: Optional[str] = None
    backup_machine_id: Optional[str] = None
    backup_latest_mtime_ns: Optional[int] = None
    local_latest_mtime_ns: Optional[int] = None
    sync_state: SyncState = SyncState.UNKNOWN
    status: EntryStatus = EntryStatus.READY
    status_detail: str = ""
    warnings: List[str] = field(default_factory=list)

    def to_config_dict(self) -> dict:
        return {
            "entry_id": self.entry_id,
            "name": self.name,
            "source_path": encode_portable_path(self.source_path),
            "source_type": self.source_type.value,
            "root_label": self.root_label,
            "selected": self.selected,
            "is_custom": self.is_custom,
            "is_candidate": self.is_candidate,
            "ignored": self.ignored,
            "appid": self.appid,
            "notes": self.notes,
        }

    @classmethod
    def from_config_dict(cls, data: dict) -> "SaveEntry":
        source_type = SourceType.from_any(data.get("source_type"), default=SourceType.CUSTOM)
        is_candidate = bool(data.get("is_candidate", False))
        raw_src = str(data.get("source_path") or "")
        decoded_path = decode_portable_path(raw_src) if raw_src else ""
        eid = str(data.get("entry_id") or "")
        name = str(data.get("name") or eid or "Salvataggio")
        return cls(
            entry_id=eid,
            name=name,
            source_path=decoded_path,
            source_type=source_type,
            root_label=str(data.get("root_label") or "Personalizzato"),
            selected=bool(data.get("selected", not is_candidate)),
            is_custom=bool(data.get("is_custom", False)),
            is_candidate=is_candidate,
            ignored=bool(data.get("ignored", False)),
            appid=str(data["appid"]) if data.get("appid") else None,
            notes=str(data.get("notes") or ""),
            status=EntryStatus.CANDIDATE if is_candidate else EntryStatus.READY,
        )


@dataclass
class GameGroup:
    """Visual grouping of one or more SaveEntry paths belonging to the same game."""

    group_key: str
    display_name: str
    entries: List[SaveEntry]
    primary_appid: Optional[str] = None
    primary_source_type: SourceType = SourceType.SYSTEM


@dataclass
class BackupConfig:
    """User configuration persisted across runs with per-PC portable overrides."""

    destination_dir: str
    heavy_warning_mb: int = 500
    compression_mode: str = "deflate_max"  # "deflate_max" or "lzma"
    keep_previous_count: int = 2
    online_appid_lookup: bool = True
    enable_heuristics: bool = True
    group_entries: bool = True
    download_icons: bool = True
    theme_mode: str = "Dark"  # "Dark", "Light", "System"
    game_library_roots: List[str] = field(default_factory=list)
    entries: Dict[str, dict] = field(default_factory=dict)
    machine_overrides: Dict[str, dict] = field(default_factory=dict)
    sync_baselines: Dict[str, dict] = field(default_factory=dict)
    sync_baselines_by_dest: Dict[str, Dict[str, dict]] = field(default_factory=dict)
    language: str = "auto"


@dataclass
class VerifiedFileRecord:
    """Metadata and SHA-256 digest of a backed-up file."""

    rel_path: str
    size: int
    mtime_ns: int
    sha256: str

    def to_dict(self) -> dict:
        return {
            "rel_path": self.rel_path,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "sha256": self.sha256,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "VerifiedFileRecord":
        if not isinstance(data, dict):
            return cls(rel_path="", size=0, mtime_ns=0, sha256="")

        def _as_int(v: object) -> int:
            try:
                return int(v) if v is not None else 0
            except (TypeError, ValueError):
                return 0

        norm_rel = normalize_manifest_rel_path(str(data.get("rel_path") or ""))

        return cls(
            rel_path=norm_rel,
            size=_as_int(data.get("size")),
            mtime_ns=_as_int(data.get("mtime_ns")),
            sha256=str(data.get("sha256") or ""),
        )


@dataclass
class GameBackupResult:
    """Outcome of backing up and verifying a single SaveEntry."""

    entry_id: str
    name: str
    source_path: str
    root_label: str
    source_type: str
    zip_rel_path: str
    status: EntryStatus
    file_count: int = 0
    verified_count: int = 0
    uncompressed_bytes: int = 0
    compressed_bytes: int = 0
    reused_from_previous: bool = False
    appid: Optional[str] = None
    machine_id: Optional[str] = None
    updated_at: Optional[str] = None
    latest_mtime_ns: int = 0
    warnings: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    files: List[VerifiedFileRecord] = field(default_factory=list)

    def to_manifest_dict(self) -> dict:
        max_mtime = self.latest_mtime_ns or max((f.mtime_ns for f in self.files), default=0)
        return {
            "entry_id": self.entry_id,
            "name": self.name,
            "source_path": encode_portable_path(self.source_path),
            "root_label": self.root_label,
            "source_type": self.source_type,
            "zip_rel_path": self.zip_rel_path,
            "status": self.status.value,
            "appid": self.appid,
            "machine_id": self.machine_id or get_machine_id(),
            "updated_at": self.updated_at or "",
            "latest_mtime_ns": max_mtime,
            "file_count": self.file_count,
            "verified_count": self.verified_count,
            "uncompressed_bytes": self.uncompressed_bytes,
            "compressed_bytes": self.compressed_bytes,
            "reused_from_previous": self.reused_from_previous,
            "warnings": self.warnings,
            "errors": self.errors,
            "files": [f.to_dict() for f in self.files],
        }


@dataclass
class BackupRunReport:
    """Aggregate summary of a full backup + verification run."""

    timestamp: str
    destination_root: str
    compression_mode: str
    cancelled: bool = False
    rotated: bool = False
    total_entries: int = 0
    ok_count: int = 0
    unchanged_count: int = 0
    warning_count: int = 0
    error_count: int = 0
    total_files_verified: int = 0
    total_uncompressed_bytes: int = 0
    total_compressed_bytes: int = 0
    duration_seconds: float = 0.0
    results: List[GameBackupResult] = field(default_factory=list)
    global_errors: List[str] = field(default_factory=list)
    committed_manifest: Optional[dict] = None
