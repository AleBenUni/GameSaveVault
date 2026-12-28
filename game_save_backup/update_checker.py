"""Silent asynchronous GitHub Releases update checker for GameSaveVault."""

from __future__ import annotations

import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Optional, Tuple

from . import __version__

GITHUB_LATEST_RELEASE_API = "https://api.github.com/repos/AleBenUni/GameSaveVault/releases/latest"
MAX_UPDATE_JSON_BYTES = 512 * 1024  # 512 KiB safety cap

_SEMVER_RE = re.compile(r"^\s*[vV]?(\d+(?:\.\d+)*)(?:\+[0-9A-Za-z.-]+)?\s*$")


@dataclass(frozen=True)
class UpdateInfo:
    tag_name: str
    version: str
    html_url: str


def parse_semver(version: str) -> Optional[Tuple[int, ...]]:
    """Parse a stable numeric semantic version string (e.g. 'v1.11.0' or '1.11.0') into an int tuple."""
    if not isinstance(version, str):
        return None
    m = _SEMVER_RE.match(version)
    if not m:
        return None
    return tuple(int(part) for part in m.group(1).split("."))


def compare_versions(latest: str, current: str) -> Optional[int]:
    """Compare two semantic version strings; returns -1, 0, 1, or None if either is invalid."""
    v_latest = parse_semver(latest)
    v_current = parse_semver(current)
    if v_latest is None or v_current is None:
        return None
    max_len = max(len(v_latest), len(v_current))
    a = v_latest + (0,) * (max_len - len(v_latest))
    b = v_current + (0,) * (max_len - len(v_current))
    if a < b:
        return -1
    if a > b:
        return 1
    return 0


def is_newer_version(latest: str, current: str) -> bool:
    """Return True only when latest is strictly higher than current."""
    cmp_val = compare_versions(latest, current)
    return cmp_val is not None and cmp_val > 0


def is_valid_github_release_url(url: str) -> bool:
    """Validate that a release URL is a clean HTTPS link pointing to github.com."""
    if not isinstance(url, str):
        return False
    if not url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    try:
        if parsed.port is not None:
            return False
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if host not in ("github.com", "www.github.com"):
        return False
    if not parsed.path.startswith("/") or len(parsed.path) <= 1:
        return False
    return True


def parse_github_release_payload(payload: object, current_version: str = __version__) -> Optional[UpdateInfo]:
    """Parse a GitHub Releases API JSON object and return UpdateInfo if a newer stable release exists."""
    if not isinstance(payload, dict):
        return None
    if bool(payload.get("draft")) or bool(payload.get("prerelease")):
        return None

    tag_name = str(payload.get("tag_name") or "").strip()
    html_url = str(payload.get("html_url") or "").strip()
    if not tag_name or not is_valid_github_release_url(html_url):
        return None
    if not is_newer_version(tag_name, current_version):
        return None

    clean_version = tag_name.lstrip("vV")
    return UpdateInfo(tag_name=tag_name, version=clean_version, html_url=html_url)


def check_for_update(
    current_version: str = __version__,
    timeout: float = 4.0,
    api_url: str = GITHUB_LATEST_RELEASE_API,
) -> Optional[UpdateInfo]:
    """Query GitHub Releases API silently. Returns UpdateInfo if newer, or None on any failure."""
    req = urllib.request.Request(
        api_url,
        headers={
            "User-Agent": f"GameSaveVault/{current_version}",
            "Accept": "application/vnd.github+json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            geturl = getattr(resp, "geturl", None)
            if callable(geturl):
                final_url = str(geturl() or "")
                if final_url and not final_url.lower().startswith("https://"):
                    return None
            raw = resp.read(MAX_UPDATE_JSON_BYTES + 1)
        if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_UPDATE_JSON_BYTES:
            return None
        payload = json.loads(raw.decode("utf-8", errors="ignore"))
        return parse_github_release_payload(payload, current_version=current_version)
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        TimeoutError,
        json.JSONDecodeError,
        OSError,
        ValueError,
    ):
        return None
