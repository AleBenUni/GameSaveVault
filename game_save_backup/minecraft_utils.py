"""Per-world Minecraft discovery, legacy archive slicing, and conflict-cloning helpers."""

from __future__ import annotations

import datetime
import posixpath
import re
import shutil
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from .path_utils import (
    _safe_exists,
    _safe_is_file,
    canonical_portable_path,
    decode_portable_path,
    encode_portable_path,
    make_copytree_ignore,
    normalize_manifest_rel_path,
    stable_entry_id,
)


def _safe_int(val: object, default: int = 0) -> int:
    try:
        if val is None or isinstance(val, bool):
            return default
        return int(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


_TEMP_SAVE_BACKUP_RE = re.compile(r"[_-]savebackup[_-]\d{8}[_-]\d{6}", flags=re.IGNORECASE)

BEDROCK_NOISE_DIRS: frozenset[str] = frozenset(
    {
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
)


def is_ignored_temp_or_safety_dir(name: str) -> bool:
    """Return True if a folder name is an internal temp or .pre_restore safety backup directory."""
    low = (name or "").strip().lower()
    if not low:
        return True
    return (
        low.startswith(".__gsv_tmp__")
        or ".pre_restore_" in low
        or low == ".pre_restore_saves"
        or _TEMP_SAVE_BACKUP_RE.search(low) is not None
    )


def is_minecraft_world_parent(parent_dir: Path) -> bool:
    """Return True if parent_dir is a Minecraft world container scanned in-game by Minecraft."""
    return parent_dir.name.lower() in ("saves", "minecraftworlds")


def is_minecraft_world_path(raw_path: str) -> bool:
    """Return True if raw_path points directly to a single Minecraft Java, Launcher, or Bedrock world folder."""
    if not raw_path:
        return False
    norm = raw_path.strip().replace("/", "\\").rstrip("\\").lower()
    patterns = (
        r"(?:^|\\)\.minecraft\\saves\\[^\\]+$",
        r"(?:^|\\)games\\com\.mojang\\minecraftworlds\\[^\\]+$",
        r"(?:^|\\)prismlauncher\\instances\\[^\\]+\\\.?minecraft\\saves\\[^\\]+$",
        r"(?:^|\\)modrinthapp\\profiles\\[^\\]+\\saves\\[^\\]+$",
        r"(?:^|\\)curseforge\\minecraft\\instances\\[^\\]+\\saves\\[^\\]+$",
        r"(?:^|\\)multimc\\instances\\[^\\]+\\(?:\.?minecraft\\)?saves\\[^\\]+$",
        r"(?:^|\\)atlauncher\\instances\\[^\\]+\\(?:\.?minecraft\\)?saves\\[^\\]+$",
        r"(?:^|\\)gdlauncher(?:_next|_carbon)?(?:\\data)?\\instances\\[^\\]+\\(?:instance\\|\.?minecraft\\)?saves\\[^\\]+$",
        r"(?:^|\\)\.?lunarclient\\(?:offline|profiles)\\[^\\]+\\(?:\.?minecraft\\)?saves\\[^\\]+$",
        r"(?:^|\\)(?:instances|profiles)\\[^\\]+\\(?:(?:instance|\.?minecraft)\\)?saves\\[^\\]+$",
    )
    return any(re.search(pat, norm) for pat in patterns)


def _sanitize_world_title(raw: str, fallback: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\r\n]+", " ", (raw or "")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        return fallback
    return cleaned[:64]


def read_bedrock_world_name(world_dir: Path) -> str:
    """Read human-readable world title from a Minecraft Bedrock world's levelname.txt."""
    lvl = world_dir / "levelname.txt"
    try:
        if _safe_is_file(lvl):
            raw_bytes = lvl.read_bytes()[:2048]
            for enc in ("utf-8-sig", "utf-8", "cp1252"):
                try:
                    txt = raw_bytes.decode(enc)
                    for line in txt.splitlines():
                        line = line.strip()
                        if line:
                            return _sanitize_world_title(line, world_dir.name)
                except UnicodeDecodeError:
                    continue
    except OSError:
        pass
    return world_dir.name


def _peek_zip_bedrock_world_name(zf: zipfile.ZipFile, member_name: str, fallback: str) -> str:
    try:
        with zf.open(member_name, "r") as fp:
            data = fp.read(2048)
        for enc in ("utf-8-sig", "utf-8", "cp1252"):
            try:
                for line in data.decode(enc).splitlines():
                    line = line.strip()
                    if line:
                        return _sanitize_world_title(line, fallback)
            except UnicodeDecodeError:
                continue
    except Exception:
        pass
    return fallback


def _safe_snapshot_zip_path(snapshot_dir: Path, zip_rel: str) -> Optional[Path]:
    """Resolve a manifest zip_rel_path safely inside snapshot_dir, rejecting traversal or absolute paths."""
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


def classify_legacy_minecraft_container(raw_path: str) -> Optional[Tuple[str, str]]:
    """
    If raw_path points to a monolithic Minecraft root folder previously backed up as 1 ZIP,
    return (container_kind, display_game_prefix); otherwise return None.
    """
    if not raw_path:
        return None
    norm = raw_path.strip().replace("/", "\\").rstrip("\\")
    low = norm.lower()

    if re.search(r"(?:^|\\)2minecraft bedrock\\users$", low):
        return ("bedrock_2users", "Minecraft Bedrock")
    if re.search(r"(?:^|\\)minecraft bedrock\\users$", low):
        return ("bedrock_users", "Minecraft Bedrock")
    m_br_variant = re.search(r"(?:^|\\)(minecraft[^\\]+)\\users$", norm, flags=re.IGNORECASE)
    if m_br_variant:
        return ("bedrock_users", m_br_variant.group(1).strip())
    m_uwp = re.search(
        r"(?:^|\\)packages\\([^\\]+)\\localstate\\games\\com\.mojang$",
        norm,
        flags=re.IGNORECASE,
    )
    if m_uwp:
        pkg_low = m_uwp.group(1).lower()
        if pkg_low.startswith("microsoft.minecraftuwp_"):
            return ("bedrock_uwp", "Minecraft Bedrock")
        if pkg_low.startswith("microsoft.minecraftwindowsbeta_") or (
            "minecraft" in pkg_low and ("beta" in pkg_low or "preview" in pkg_low)
        ):
            return ("bedrock_uwp", "Minecraft Bedrock Preview")
        if "minecraft" in pkg_low and "education" in pkg_low:
            return ("bedrock_uwp", "Minecraft Education")
        return ("bedrock_uwp", "Minecraft Bedrock")

    m_prism = re.search(r"(?:^|\\)prismlauncher\\instances\\([^\\]+)\\\.?minecraft\\saves$", norm, flags=re.IGNORECASE)
    if m_prism:
        return ("launcher_saves", f"Minecraft (PrismLauncher: {m_prism.group(1)})")

    m_modrinth = re.search(r"(?:^|\\)modrinthapp\\profiles\\([^\\]+)\\saves$", norm, flags=re.IGNORECASE)
    if m_modrinth:
        return ("launcher_saves", f"Minecraft (ModrinthApp: {m_modrinth.group(1)})")

    m_curse = re.search(r"(?:^|\\)curseforge\\minecraft\\instances\\([^\\]+)\\saves$", norm, flags=re.IGNORECASE)
    if m_curse:
        return ("launcher_saves", f"Minecraft (CurseForge: {m_curse.group(1)})")

    m_multimc = re.search(r"(?:^|\\)multimc\\instances\\([^\\]+)\\(?:\.?minecraft\\)?saves$", norm, flags=re.IGNORECASE)
    if m_multimc:
        return ("launcher_saves", f"Minecraft (MultiMC: {m_multimc.group(1)})")

    m_at = re.search(r"(?:^|\\)atlauncher\\instances\\([^\\]+)\\(?:\.?minecraft\\)?saves$", norm, flags=re.IGNORECASE)
    if m_at:
        return ("launcher_saves", f"Minecraft (ATLauncher: {m_at.group(1)})")

    m_gd = re.search(
        r"(?:^|\\)gdlauncher(?:_next|_carbon)?(?:\\data)?\\instances\\([^\\]+)\\(?:instance\\|\.?minecraft\\)?saves$",
        norm,
        flags=re.IGNORECASE,
    )
    if m_gd:
        return ("launcher_saves", f"Minecraft (GDLauncher: {m_gd.group(1)})")

    m_lunar = re.search(
        r"(?:^|\\)\.?lunarclient\\(?:offline|profiles)\\([^\\]+)\\(?:\.?minecraft\\)?saves$",
        norm,
        flags=re.IGNORECASE,
    )
    if m_lunar:
        return ("launcher_saves", f"Minecraft (Lunar Client: {m_lunar.group(1)})")

    if re.search(r"(?:^|\\)\.minecraft\\saves$", low):
        return ("java_saves", "Minecraft Java")

    return None


def is_legacy_monolithic_minecraft_path(raw_path: str) -> bool:
    """Return True when raw_path points to an obsolete monolithic Minecraft root directory."""
    return classify_legacy_minecraft_container(raw_path) is not None


def _bucket_legacy_member(container_kind: str, rel_path: str) -> Optional[Tuple[str, str, str]]:
    """
    Map a normalized relative file path inside a monolithic Minecraft archive
    into (subpath, bucket_kind, folder_title).
    """
    raw_rel = (rel_path or "").strip().replace("\\", "/")
    if not raw_rel or raw_rel.startswith("/") or ":" in raw_rel:
        return None
    norm_rel = normalize_manifest_rel_path(raw_rel)
    if not norm_rel:
        return None
    parts = [p for p in norm_rel.split("/") if p]
    if len(parts) < 2:
        return None

    if container_kind in ("java_saves", "launcher_saves"):
        world_dir = parts[0]
        if is_ignored_temp_or_safety_dir(world_dir) or world_dir.startswith("."):
            return None
        return (world_dir, "java_world", world_dir)

    if container_kind in ("bedrock_users", "bedrock_2users"):
        user_seg = parts[0]
        if is_ignored_temp_or_safety_dir(user_seg) or user_seg.startswith("."):
            return None
        if parts[1].lower() == "games":
            if len(parts) >= 3 and parts[2].lower() == "com.mojang":
                if len(parts) < 5:
                    return None
                sub_dir = parts[3]
                if is_ignored_temp_or_safety_dir(sub_dir) or sub_dir.startswith(".") or sub_dir.lower() in BEDROCK_NOISE_DIRS:
                    return None
                if sub_dir.lower() == "minecraftworlds":
                    if len(parts) < 6:
                        return None
                    world_dir = parts[4]
                    if is_ignored_temp_or_safety_dir(world_dir):
                        return None
                    return ("/".join(parts[:5]), "bedrock_world", world_dir)
                return ("/".join(parts[:4]), "bedrock_data", sub_dir)
            # Never emit '<xuid>/games' as a bucket: it is a prefix of '<xuid>/games/com.mojang/...'.
            # Only bucket distinct sibling directories under '<xuid>/games/<other_dir>/...'.
            if len(parts) >= 4:
                other_games_dir = parts[2]
                if (
                    other_games_dir.lower() != "com.mojang"
                    and other_games_dir.lower() not in BEDROCK_NOISE_DIRS
                    and not other_games_dir.startswith(".")
                    and not is_ignored_temp_or_safety_dir(other_games_dir)
                ):
                    return ("/".join(parts[:3]), "bedrock_data", other_games_dir)
            return None
        if len(parts) < 3:
            return None
        top_other = parts[1]
        if is_ignored_temp_or_safety_dir(top_other) or top_other.startswith(".") or top_other.lower() in BEDROCK_NOISE_DIRS:
            return None
        return ("/".join(parts[:2]), "bedrock_data", top_other)

    if container_kind == "bedrock_uwp":
        top = parts[0]
        if is_ignored_temp_or_safety_dir(top) or top.startswith(".") or top.lower() in BEDROCK_NOISE_DIRS:
            return None
        if top.lower() == "minecraftworlds":
            if len(parts) < 3:
                return None
            world_dir = parts[1]
            if is_ignored_temp_or_safety_dir(world_dir):
                return None
            return (f"{top}/{world_dir}", "bedrock_world", world_dir)
        return (top, "bedrock_data", top)

    return None


def _format_legacy_child_labels(
    container_kind: str,
    game_prefix: str,
    bucket_kind: str,
    title: str,
    subpath: str,
) -> Tuple[str, str]:
    alt_tag = "2Minecraft • " if container_kind == "bedrock_2users" else ""
    uwp_tag = "Legacy UWP • " if container_kind == "bedrock_uwp" else ""
    prefix_tag = alt_tag or uwp_tag
    shared_tag = "Shared • " if subpath.lower().startswith("shared/") else ""

    if bucket_kind == "java_world":
        if container_kind == "launcher_saves":
            return (f"{game_prefix} (Mondo: {title})", f"Mondo: {title}")
        return (f"{game_prefix} (Mondo: {title})", f"Mondo Java: {title}")
    if bucket_kind == "bedrock_world":
        return (
            f"{game_prefix} ({prefix_tag}{shared_tag}Mondo: {title})",
            f"{prefix_tag}{shared_tag}Mondo Bedrock: {title}",
        )
    return (
        f"{game_prefix} ({prefix_tag}{shared_tag}Dati Bedrock: {title})",
        f"{prefix_tag}{shared_tag}Dati Bedrock: {title}",
    )


def expand_legacy_minecraft_manifest(
    manifest: Optional[dict],
    snapshot_dir: Optional[Path] = None,
) -> Tuple[Optional[dict], Set[str]]:
    """
    Expand monolithic legacy Minecraft entries in a manifest into virtual per-world slices
    (read-only in memory) so scan, cross-PC comparison, pull, and backup upgrade seamlessly.
    Returns (expanded_manifest, legacy_superseded_entry_ids).
    """
    if not isinstance(manifest, dict):
        return manifest, set()
    raw_entries = manifest.get("entries")
    if not isinstance(raw_entries, list) or not raw_entries:
        return manifest, set()

    has_legacy = any(
        isinstance(item, dict) and classify_legacy_minecraft_container(str(item.get("source_path", ""))) is not None
        for item in raw_entries
    )
    if not has_legacy:
        return manifest, set()

    new_entries: List[dict] = []
    superseded_ids: Set[str] = set()

    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        raw_src = str(item.get("source_path", ""))
        classified = classify_legacy_minecraft_container(raw_src)
        files = item.get("files")
        if classified is None or not isinstance(files, list) or not files:
            new_entries.append(item)
            continue

        container_kind, game_prefix = classified
        buckets: Dict[str, Tuple[str, str, List[dict]]] = {}
        for fdict in files:
            if not isinstance(fdict, dict):
                continue
            raw_rel = str(fdict.get("rel_path", "")).strip().replace("\\", "/")
            if not raw_rel or raw_rel.startswith("/") or ":" in raw_rel:
                continue
            rel = normalize_manifest_rel_path(raw_rel)
            if not rel:
                continue
            mapped = _bucket_legacy_member(container_kind, rel)
            if mapped is None:
                continue
            subpath, bucket_kind, folder_title = mapped
            sub_prefix = subpath + "/"
            if not rel.startswith(sub_prefix):
                continue
            child_rel = rel[len(sub_prefix) :]
            if not child_rel:
                continue
            child_f = dict(fdict)
            child_f["rel_path"] = child_rel
            entry_bucket = buckets.get(subpath)
            if entry_bucket is None:
                buckets[subpath] = (bucket_kind, folder_title, [child_f])
            else:
                entry_bucket[2].append(child_f)

        if not buckets:
            new_entries.append(item)
            continue

        orig_eid = str(item.get("entry_id", ""))
        if orig_eid:
            superseded_ids.add(orig_eid)

        zip_rel = str(item.get("zip_rel_path", ""))
        total_orig_uncomp = max(1, _safe_int(item.get("uncompressed_bytes"), 0))
        total_orig_comp = max(0, _safe_int(item.get("compressed_bytes"), 0))

        # Optionally peek Bedrock levelname.txt inside the legacy ZIP so archived worlds keep real titles
        bedrock_titles: Dict[str, str] = {}
        if snapshot_dir is not None and zip_rel and any(bk == "bedrock_world" for bk, _, _ in buckets.values()):
            zpath = _safe_snapshot_zip_path(snapshot_dir, zip_rel)
            if zpath is not None and _safe_is_file(zpath):
                try:
                    with zipfile.ZipFile(zpath, "r") as zf:
                        names_map: Dict[str, str] = {}
                        for member_raw in zf.namelist():
                            cleaned_m = member_raw.replace("\\", "/")
                            if cleaned_m.startswith("/") or ":" in cleaned_m:
                                continue
                            norm_m = normalize_manifest_rel_path(cleaned_m)
                            if norm_m:
                                names_map.setdefault(norm_m, member_raw)
                        for sp, (bk, ftitle, _) in buckets.items():
                            if bk == "bedrock_world":
                                lvl_member = f"{sp}/levelname.txt"
                                orig_member = names_map.get(lvl_member)
                                if orig_member is not None:
                                    bedrock_titles[sp] = _peek_zip_bedrock_world_name(zf, orig_member, ftitle)
                except Exception:
                    pass

        used_child_eids: Set[str] = {str(e.get("entry_id") or "") for e in new_entries if isinstance(e, dict)}
        parent_warnings = [str(w) for w in (item.get("warnings") or []) if w]

        for subpath, (bk, ftitle, sub_files) in sorted(buckets.items(), key=lambda kv: kv[0].lower()):
            display_title = bedrock_titles.get(subpath, ftitle)
            entry_name, root_label = _format_legacy_child_labels(container_kind, game_prefix, bk, display_title, subpath)
            raw_clean = raw_src.rstrip("\\/")
            child_raw_path = f"{raw_clean}\\{subpath.replace('/', '\\')}"
            child_canonical = canonical_portable_path(child_raw_path)
            child_portable = child_canonical or encode_portable_path(child_raw_path)
            # Compute child_eid from canonical portable path (preserving original XUID across PCs
            # without collapsing multiple archived XUIDs onto one local XUID).
            child_eid = stable_entry_id(child_portable)
            if child_eid in used_child_eids:
                child_eid = stable_entry_id(f"{orig_eid}|{subpath}")
            used_child_eids.add(child_eid)

            sub_uncomp = sum(_safe_int(f.get("size"), 0) for f in sub_files)
            sub_comp = int(round(total_orig_comp * (sub_uncomp / total_orig_uncomp))) if total_orig_comp else 0
            sub_mtime = max((_safe_int(f.get("mtime_ns"), 0) for f in sub_files), default=0)

            new_entries.append(
                {
                    "entry_id": child_eid,
                    "name": entry_name,
                    "source_path": child_portable,
                    "root_label": root_label,
                    "source_type": item.get("source_type", "Ufficiale"),
                    "zip_rel_path": zip_rel,
                    "zip_subpath": subpath,
                    "legacy_parent_entry_id": orig_eid,
                    "status": item.get("status", "Verificato OK"),
                    "appid": item.get("appid"),
                    "machine_id": item.get("machine_id", ""),
                    "updated_at": item.get("updated_at", ""),
                    "latest_mtime_ns": sub_mtime,
                    "file_count": len(sub_files),
                    "verified_count": len(sub_files),
                    "uncompressed_bytes": sub_uncomp,
                    "compressed_bytes": sub_comp,
                    "reused_from_previous": True,
                    "warnings": list(parent_warnings),
                    "errors": [],
                    "files": sub_files,
                }
            )

    expanded = dict(manifest)
    expanded["entries"] = new_entries
    return expanded, superseded_ids


def clone_local_minecraft_world_for_conflict(world_dir: Path, machine_id: str) -> Path:
    """
    Create a safe playable duplicate of a local Minecraft world folder before overwriting it
    during conflict resolution so neither PC's blocks/progress can be lost.
    """
    safe_pc = re.sub(r"[^A-Za-z0-9_-]+", "", (machine_id or "PC").strip())[:16] or "PC"
    ts_tag = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    base_name = f"{world_dir.name}__copia_{safe_pc}_{ts_tag}"
    candidate = world_dir.parent / base_name
    counter = 2
    while _safe_exists(candidate):
        candidate = world_dir.parent / f"{base_name}_{counter}"
        counter += 1

    try:
        shutil.copytree(
            world_dir,
            candidate,
            ignore=make_copytree_ignore(".__gsv_tmp__*", "*.pre_restore_*"),
            ignore_dangling_symlinks=True,
        )
    except (OSError, shutil.Error):
        if _safe_exists(candidate):
            shutil.rmtree(candidate, ignore_errors=True)
        raise

    lvl_file = candidate / "levelname.txt"
    if _safe_is_file(lvl_file):
        orig_title = read_bedrock_world_name(candidate)
        time_lbl = datetime.datetime.now().strftime("%d/%m %H:%M")
        new_title = f"{orig_title} (Copia {safe_pc} {time_lbl})"
        try:
            lvl_file.write_text(new_title, encoding="utf-8")
        except OSError:
            pass

    return candidate
