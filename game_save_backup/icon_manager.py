"""Game icon & cover artwork manager (Steam CDN/Search API, local game splash art, Wikipedia boxart, opaque RGB rendering)."""

from __future__ import annotations

import hashlib
import io
import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import customtkinter as ctk
from PIL import Image, ImageDraw, ImageFont, ImageTk

from . import __version__
from .models import SourceType
from .path_utils import _safe_is_dir, _safe_is_file
from .steam_resolver import SteamResolver

ICON_SIZE = (68, 40)  # Larger, crisp 17:10 capsule aspect ratio
CHECKBOX_SIZE = (20, 20)

# Card background colors used to composite opaque RGB icons (eliminates Win32 alpha-mask black lines on scroll)
CARD_BG_DARK = (27, 38, 59)       # #1B263B
CARD_BG_LIGHT = (248, 250, 252)   # #F8FAFC
SUBROW_BG_DARK = (17, 26, 43)     # #111A2B
SUBROW_BG_LIGHT = (241, 245, 249) # #F1F5F9
SURFACE_BG_DARK = (22, 32, 50)    # #162032
SURFACE_BG_LIGHT = (255, 255, 255) # #FFFFFF
CARD_BORDER_DARK = (51, 65, 85)   # #334155
CARD_BORDER_LIGHT = (203, 213, 225)  # #CBD5E1


def hex_to_rgb(hex_color: str) -> Tuple[int, int, int]:
    """Convert '#RRGGBB' hex color string to an (R, G, B) tuple."""
    h = hex_color.lstrip("#")
    if len(h) == 6:
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return CARD_BG_DARK

_TYPE_COLORS: Dict[SourceType, Tuple[str, str]] = {
    SourceType.OFFICIAL: ("#1D4ED8", "#3B82F6"),
    SourceType.EMULATOR: ("#6D28D9", "#8B5CF6"),
    SourceType.GAME_DIR: ("#7E22CE", "#A855F7"),
    SourceType.SYSTEM: ("#334155", "#64748B"),
    SourceType.CANDIDATE: ("#B45309", "#F59E0B"),
    SourceType.CUSTOM: ("#0F766E", "#14B8A6"),
}

_FALLBACK_PALETTES: List[Tuple[str, str]] = [
    ("#1E3A8A", "#3B82F6"),
    ("#065F46", "#10B981"),
    ("#7C2D12", "#F97316"),
    ("#581C87", "#A855F7"),
    ("#831843", "#EC4899"),
    ("#164E63", "#06B6D4"),
    ("#713F12", "#EAB308"),
    ("#312E81", "#6366F1"),
]

# Wikipedia page titles for well-known non-Steam / console / Epic exclusives
_WIKIPEDIA_TITLES: Dict[str, str] = {
    "fortnite": "Fortnite",
    "mariokart8deluxe": "Mario_Kart_8",
    "supermario3dland": "Super_Mario_3D_Land",
    "pcbuildingsimulator2": "PC_Building_Simulator_2",
    "minecraftbedrock": "Minecraft",
    "minecraftbedrockpreview": "Minecraft",
    "minecrafteducation": "Minecraft",
    "minecraftjava": "Minecraft",
}


def _norm_icon_key(name: str) -> str:
    base = re.sub(r"(?:\s*\([^)]*\))+\s*$", "", name.strip())
    return re.sub(r"[^a-z0-9]+", "", base.lower()) or "game"


MAX_HTTP_JSON_BYTES = 512 * 1024       # 512 KiB cap for Steam/Wikipedia API JSON
MAX_HTTP_IMAGE_BYTES = 8 * 1024 * 1024  # 8 MiB cap for downloaded cover art images


def _read_limited_http(resp: object, max_bytes: int) -> Optional[bytes]:
    """Verify final URL after redirects is https:// (when available) and read up to max_bytes."""
    geturl = getattr(resp, "geturl", None)
    if callable(geturl):
        final_url = str(geturl() or "")
        if final_url and not final_url.lower().startswith("https://"):
            return None
    raw = resp.read(max_bytes + 1)  # type: ignore[attr-defined]
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > max_bytes:
        return None
    return bytes(raw)


def _make_opaque_rounded_thumbnail(
    img: Image.Image,
    size: Tuple[int, int] = ICON_SIZE,
    radius: int = 6,
    bg_rgb: Tuple[int, int, int] = CARD_BG_DARK,
    border_rgb: Tuple[int, int, int] = CARD_BORDER_DARK,
) -> Image.Image:
    """Resize/crop image to target size and composite onto opaque RGB background (prevents scroll tearing)."""
    target_w, target_h = size
    # If image has transparency (e.g. logo PNG), composite over dark slate first
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        backdrop = Image.new("RGBA", rgba.size, (20, 30, 48, 255))
        backdrop.alpha_composite(rgba)
        rgb_src = backdrop.convert("RGB")
    else:
        rgb_src = img.convert("RGB")

    src_w, src_h = rgb_src.size
    if src_w <= 0 or src_h <= 0:
        return Image.new("RGB", size, bg_rgb)

    scale = max(target_w / src_w, target_h / src_h)
    new_w = max(1, int(round(src_w * scale)))
    new_h = max(1, int(round(src_h * scale)))
    resized = rgb_src.resize((new_w, new_h), Image.Resampling.LANCZOS)

    left = max(0, (new_w - target_w) // 2)
    top = max(0, (new_h - target_h) // 2)
    cropped = resized.crop((left, top, left + target_w, top + target_h))

    # Supersampled 2x mask for crisp anti-aliased rounded corners on opaque RGB background
    ss = 2
    mask_hi = Image.new("L", (target_w * ss, target_h * ss), 0)
    draw_hi = ImageDraw.Draw(mask_hi)
    draw_hi.rounded_rectangle((0, 0, target_w * ss - 1, target_h * ss - 1), radius=radius * ss, fill=255)
    mask = mask_hi.resize(size, Image.Resampling.LANCZOS)

    out = Image.new("RGB", size, bg_rgb)
    out.paste(cropped, (0, 0), mask)

    # Subtle 1px rounded border
    draw_out = ImageDraw.Draw(out)
    draw_out.rounded_rectangle((0, 0, target_w - 1, target_h - 1), radius=radius, outline=border_rgb, width=1)
    return out


def _extract_initials(name: str) -> str:
    base = re.sub(r"\s*\([^)]*\)\s*$", "", name.strip())
    words = [w for w in base.replace("-", " ").replace("_", " ").split() if w]
    if not words:
        return "GM"
    if len(words) == 1:
        return words[0][:3].upper()
    return (words[0][0] + words[1][0]).upper()


def _generate_badge_pil(
    name: str,
    source_type: SourceType,
    bg_rgb: Tuple[int, int, int] = CARD_BG_DARK,
) -> Image.Image:
    """Generate a crisp opaque RGB game badge/emblem using Pillow."""
    w, h = ICON_SIZE
    lname = name.lower()

    if "minecraft" in lname:
        bg_dark, bg_light = "#14532D", "#22C55E"
        initials = "MC"
    elif "goldberg" in lname or "steam" in lname:
        bg_dark, bg_light = "#1E293B", "#38BDF8"
        initials = "GB" if "goldberg" in lname else "ST"
    elif any(k in lname for k in ("forza", "assetto", "f1", "ride", "motogp", "rims", "trackday")):
        bg_dark, bg_light = "#7F1D1D", "#EF4444"
        initials = _extract_initials(name)
    else:
        digest = int(hashlib.md5(lname.encode("utf-8")).hexdigest()[:6], 16)
        if source_type in (SourceType.EMULATOR, SourceType.GAME_DIR):
            bg_dark, bg_light = _TYPE_COLORS[source_type]
        else:
            bg_dark, bg_light = _FALLBACK_PALETTES[digest % len(_FALLBACK_PALETTES)]
        initials = _extract_initials(name)

    canvas = Image.new("RGB", (w, h), bg_rgb)
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((0, 0, w - 1, h - 1), radius=6, fill=bg_dark, outline=bg_light, width=2)
    draw.rounded_rectangle((3, 3, w - 4, h // 2), radius=4, fill=bg_light)
    draw.rounded_rectangle((4, 4, w - 5, h - 5), radius=4, fill=bg_dark)

    try:
        font = ImageFont.truetype("segoeuib.ttf", 14)
    except OSError:
        try:
            font = ImageFont.truetype("segoeui.ttf", 14)
        except OSError:
            font = ImageFont.load_default()

    bbox = draw.textbbox((0, 0), initials, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    tx = (w - tw) // 2 - bbox[0]
    ty = (h - th) // 2 - bbox[1]
    draw.text((tx, ty), initials, fill="#F8FAFC", font=font)
    return canvas


def make_checkbox_pil(
    checked: bool | str,
    disabled: bool = False,
    is_dark: bool = True,
    outer_bg: Optional[Tuple[int, int, int]] = None,
) -> Image.Image:
    """Render a crisp 20x20 tri-state ('checked'/'partial'/'unchecked') anti-aliased checkbox icon."""
    w, h = CHECKBOX_SIZE
    bg = outer_bg if outer_bg is not None else (CARD_BG_DARK if is_dark else CARD_BG_LIGHT)
    state = checked if isinstance(checked, str) else ("checked" if checked else "unchecked")
    ss = 2
    hi = Image.new("RGB", (w * ss, h * ss), bg)
    draw = ImageDraw.Draw(hi)
    if state == "checked":
        fill = "#0284C7" if disabled else "#2563EB"
        outline = "#38BDF8" if disabled else "#60A5FA"
        draw.rounded_rectangle((2, 2, w * ss - 3, h * ss - 3), radius=5 * ss, fill=fill, outline=outline, width=2)
        draw.line([(9, 20), (16, 28), (30, 12)], fill="#FFFFFF", width=4, joint="curve")
    elif state == "partial":
        fill = "#0369A1" if disabled else "#1E40AF"
        outline = "#38BDF8" if disabled else "#60A5FA"
        draw.rounded_rectangle((2, 2, w * ss - 3, h * ss - 3), radius=5 * ss, fill=fill, outline=outline, width=2)
        draw.line([(10, 20), (30, 20)], fill="#FFFFFF", width=5)
    else:
        fill = "#0F172A" if is_dark else "#FFFFFF"
        outline = "#475569" if is_dark else "#94A3B8"
        draw.rounded_rectangle((2, 2, w * ss - 3, h * ss - 3), radius=5 * ss, fill=fill, outline=outline, width=3)
    return hi.resize((w, h), Image.Resampling.LANCZOS)


def make_tree_branch_pil(is_last: bool, is_dark: bool = True, width: int = 56, height: int = 44) -> Image.Image:
    """Render a clean hierarchical tree branch connector ('├─' or '└─') for expanded group sub-rows."""
    bg = SUBROW_BG_DARK if is_dark else SUBROW_BG_LIGHT
    line_col = "#3B82F6" if is_dark else "#2563EB"
    dot_col = "#60A5FA" if is_dark else "#3B82F6"
    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)
    vx = 18
    cy = height // 2
    end_y = cy if is_last else height
    draw.line([(vx, 0), (vx, end_y)], fill=line_col, width=2)
    draw.line([(vx, cy), (width - 10, cy)], fill=line_col, width=2)
    # Clean node dot at end of elbow
    r = 3
    draw.ellipse((width - 13 - r, cy - r, width - 13 + r, cy + r), fill=dot_col)
    return img


def make_pill_sprite_pil(
    width: int,
    height: int,
    fill_hex: str,
    border_hex: str,
    outer_bg: Tuple[int, int, int],
    radius: int = 7,
) -> Image.Image:
    """Render a 2x-supersampled anti-aliased rounded pill background on opaque outer_bg."""
    ss = 2
    hi = Image.new("RGB", (width * ss, height * ss), outer_bg)
    draw = ImageDraw.Draw(hi)
    draw.rounded_rectangle(
        (1, 1, width * ss - 2, height * ss - 2),
        radius=radius * ss,
        fill=fill_hex,
        outline=border_hex,
        width=2,
    )
    return hi.resize((width, height), Image.Resampling.LANCZOS)


def make_rounded_card_pil(
    width: int,
    height: int,
    fill_hex: str,
    border_hex: str,
    outer_bg: Tuple[int, int, int],
    radius: int = 10,
    left_accent_hex: Optional[str] = None,
) -> Image.Image:
    """Fast 2x-supersampled anti-aliased rounded card background (0.1ms via cap-slicing)."""
    width = max(32, int(width))
    height = max(20, int(height))
    cap_w = min(width, max(64, radius * 4 + 16))
    ss = 2
    hi = Image.new("RGB", (cap_w * ss, height * ss), outer_bg)
    draw = ImageDraw.Draw(hi)
    draw.rounded_rectangle(
        (1, 1, cap_w * ss - 2, height * ss - 2),
        radius=radius * ss,
        fill=fill_hex,
        outline=border_hex,
        width=2,
    )
    if left_accent_hex:
        # Draw left rounded accent bar inside the left cap
        acc_hi = Image.new("RGB", (cap_w * ss, height * ss), outer_bg)
        acc_draw = ImageDraw.Draw(acc_hi)
        acc_draw.rounded_rectangle(
            (1, 1, cap_w * ss - 2, height * ss - 2),
            radius=radius * ss,
            fill=left_accent_hex,
            outline=left_accent_hex,
            width=2,
        )
        hi.paste(acc_hi.crop((0, 0, 5 * ss, height * ss)), (0, 0))

    cap = hi.resize((cap_w, height), Image.Resampling.LANCZOS)
    if width <= cap_w:
        return cap

    pad = radius + 6
    out = Image.new("RGB", (width, height), fill_hex)
    out.paste(cap.crop((0, 0, pad, height)), (0, 0))
    out.paste(cap.crop((cap_w - pad, 0, cap_w, height)), (width - pad, 0))
    mid_slice = cap.crop((cap_w // 2, 0, cap_w // 2 + 1, height)).resize(
        (width - 2 * pad, height), Image.Resampling.NEAREST
    )
    out.paste(mid_slice, (pad, 0))
    return out


def make_app_logo_pil(size: int = 32, bg_rgb: Optional[Tuple[int, int, int]] = None) -> Image.Image:
    """Render the signature GameSaveVault rounded vault-core badge emblem cleanly at any resolution."""
    ss = 8 if size <= 64 else 4
    s = max(64, size * ss)
    u = s / 32.0

    # Paint onto matching badge RGB when bg_rgb is None so transparent corners never bleed black
    canvas = Image.new("RGB", (s, s), bg_rgb if bg_rgb is not None else (29, 78, 216))
    draw = ImageDraw.Draw(canvas)

    pad = max(2, int(round(0.75 * u)))
    r_outer = 8.0 * u
    # Base cobalt fill
    draw.rounded_rectangle(
        (pad, pad, s - pad - 1, s - pad - 1),
        radius=r_outer,
        fill="#1D4ED8",
    )
    # Upper glass highlight band drawn BEFORE the outline so the cyan border stays crisp all around
    draw.rounded_rectangle(
        (pad + 1.2 * u, pad + 1.2 * u, s - pad - 1.2 * u - 1, 16.0 * u),
        radius=6.6 * u,
        fill="#2563EB",
    )
    # Crisp outer rim
    draw.rounded_rectangle(
        (pad, pad, s - pad - 1, s - pad - 1),
        radius=r_outer,
        fill=None,
        outline="#60A5FA",
        width=max(2, int(round(1.5 * u))),
    )
    # Inner shield/vault core outline
    inset = 5.8 * u
    draw.rounded_rectangle(
        (inset, inset, s - inset - 1, s - inset - 1),
        radius=4.0 * u,
        fill="#0F172A",
        outline="#38BDF8",
        width=max(2, int(round(1.35 * u))),
    )
    # Crisp geometric check glyph inside core
    cx, cy = s / 2.0, s / 2.0
    draw.line(
        [(cx - 4.6 * u, cy + 0.6 * u), (cx - 1.0 * u, cy + 4.4 * u), (cx + 5.2 * u, cy - 3.8 * u)],
        fill="#38BDF8",
        width=max(2, int(round(2.3 * u))),
        joint="curve",
    )

    # Use HAMMING (zero negative ringing lobes -> crisp borders with zero dark halo)
    out = canvas.resize((size, size), Image.Resampling.HAMMING)
    if bg_rgb is None:
        mask = Image.new("L", (s, s), 0)
        dm = ImageDraw.Draw(mask)
        dm.rounded_rectangle((pad, pad, s - pad - 1, s - pad - 1), radius=r_outer, fill=255)
        out_rgba = out.convert("RGBA")
        out_rgba.putalpha(mask.resize((size, size), Image.Resampling.HAMMING))
        return out_rgba
    return out


def ensure_app_ico(ico_path: Path) -> Optional[Path]:
    """Generate and persist a multi-resolution Windows .ico file for taskbar and titlebar."""
    try:
        ico_path.parent.mkdir(parents=True, exist_ok=True)
        master = make_app_logo_pil(size=256, bg_rgb=None)
        sub_imgs = [make_app_logo_pil(size=sz, bg_rgb=None) for sz in (16, 24, 32, 48, 64, 128)]
        master.save(
            ico_path,
            format="ICO",
            sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
            append_images=sub_imgs,
        )
        return ico_path
    except Exception:
        return None


class IconManager:
    """Provides cached opaque RGB PhotoImage / CTkImage icons for all games."""

    def __init__(self, cache_dir: Path, steam_resolver: SteamResolver) -> None:
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.steam_resolver = steam_resolver
        self.game_library_roots: List[str] = []
        self._lock = threading.Lock()
        self._ctk_cache: Dict[str, ctk.CTkImage] = {}
        self._tk_cache: Dict[str, ImageTk.PhotoImage] = {}
        self._checkbox_cache: Dict[Tuple[str, bool, bool, Tuple[int, int, int]], ImageTk.PhotoImage] = {}
        self._branch_cache: Dict[Tuple[bool, bool], ImageTk.PhotoImage] = {}
        self._pill_cache: Dict[Tuple[int, int, str, str, Tuple[int, int, int], int], ImageTk.PhotoImage] = {}
        self._card_cache: Dict[Tuple[int, int, str, str, Tuple[int, int, int], int, Optional[str]], ImageTk.PhotoImage] = {}
        self._logo_cache: Dict[Tuple[int, Optional[Tuple[int, int, int]]], ImageTk.PhotoImage] = {}
        self._attempted_downloads: Set[str] = set()
        self._pending_invalidations: Set[Tuple[str, Optional[str]]] = set()

    def flush_pending_invalidations(self) -> None:
        """Drop invalidated PhotoImage/CTkImage cache entries safely on the Tk main thread."""
        with self._lock:
            if not self._pending_invalidations:
                return
            pending = list(self._pending_invalidations)
            self._pending_invalidations.clear()
            for norm_title, appid in pending:
                for suffix in ("_d", "_l"):
                    self._tk_cache.pop(f"{norm_title}{suffix}", None)
                    if appid:
                        self._tk_cache.pop(f"{appid}{suffix}", None)
            self._ctk_cache.clear()

    def clear_cache(self) -> int:
        removed = 0
        with self._lock:
            self._ctk_cache.clear()
            self._tk_cache.clear()
            self._attempted_downloads.clear()
        for f in self.cache_dir.glob("*.png"):
            try:
                f.unlink()
                removed += 1
            except OSError:
                pass
        return removed

    def cache_size_bytes(self) -> int:
        total = 0
        for f in self.cache_dir.glob("*.png"):
            try:
                total += f.stat().st_size
            except OSError:
                pass
        return total

    def get_checkbox_photo(
        self,
        checked: bool | str,
        disabled: bool = False,
        is_dark: bool = True,
        outer_bg: Optional[Tuple[int, int, int]] = None,
    ) -> ImageTk.PhotoImage:
        state = checked if isinstance(checked, str) else ("checked" if checked else "unchecked")
        bg = outer_bg if outer_bg is not None else (CARD_BG_DARK if is_dark else CARD_BG_LIGHT)
        key = (state, bool(disabled), bool(is_dark), bg)
        if key not in self._checkbox_cache:
            pil_img = make_checkbox_pil(state, disabled, is_dark, outer_bg=bg)
            self._checkbox_cache[key] = ImageTk.PhotoImage(pil_img)
        return self._checkbox_cache[key]

    def get_tree_branch_photo(self, is_last: bool, is_dark: bool = True) -> ImageTk.PhotoImage:
        key = (bool(is_last), bool(is_dark))
        if key not in self._branch_cache:
            pil_img = make_tree_branch_pil(is_last, is_dark)
            self._branch_cache[key] = ImageTk.PhotoImage(pil_img)
        return self._branch_cache[key]

    def get_pill_photo(
        self,
        width: int,
        height: int,
        fill_hex: str,
        border_hex: str,
        outer_bg: Tuple[int, int, int],
        radius: int = 7,
    ) -> ImageTk.PhotoImage:
        key = (width, height, fill_hex, border_hex, outer_bg, radius)
        if key not in self._pill_cache:
            pil_img = make_pill_sprite_pil(width, height, fill_hex, border_hex, outer_bg, radius=radius)
            self._pill_cache[key] = ImageTk.PhotoImage(pil_img)
        return self._pill_cache[key]

    def get_card_photo(
        self,
        width: int,
        height: int,
        fill_hex: str,
        border_hex: str,
        outer_bg: Tuple[int, int, int],
        radius: int = 10,
        left_accent_hex: Optional[str] = None,
    ) -> ImageTk.PhotoImage:
        key = (width, height, fill_hex, border_hex, outer_bg, radius, left_accent_hex)
        if key not in self._card_cache:
            if len(self._card_cache) > 96:
                self._card_cache.clear()
            pil_img = make_rounded_card_pil(
                width,
                height,
                fill_hex,
                border_hex,
                outer_bg,
                radius=radius,
                left_accent_hex=left_accent_hex,
            )
            self._card_cache[key] = ImageTk.PhotoImage(pil_img)
        return self._card_cache[key]

    def get_logo_photo(self, size: int = 32, bg_rgb: Optional[Tuple[int, int, int]] = None) -> ImageTk.PhotoImage:
        key = (size, bg_rgb)
        if key not in self._logo_cache:
            pil_img = make_app_logo_pil(size=size, bg_rgb=bg_rgb)
            self._logo_cache[key] = ImageTk.PhotoImage(pil_img)
        return self._logo_cache[key]

    def _resolve_pil_icon(
        self,
        display_name: str,
        source_type: SourceType,
        appid: Optional[str],
        is_dark: bool = True,
    ) -> Tuple[str, Image.Image]:
        bg_rgb = CARD_BG_DARK if is_dark else CARD_BG_LIGHT
        border_rgb = CARD_BORDER_DARK if is_dark else CARD_BORDER_LIGHT
        norm_title = _norm_icon_key(display_name)
        mode_tag = "d" if is_dark else "l"

        # 1. Check cached PNG by AppID or by normalized title
        candidates: List[Path] = []
        if appid:
            candidates.append(self.cache_dir / f"steam_{appid}.png")
        candidates.append(self.cache_dir / f"title_{norm_title}.png")

        for cached_png in candidates:
            if _safe_is_file(cached_png):
                try:
                    with Image.open(cached_png) as raw_img:
                        thumb = _make_opaque_rounded_thumbnail(raw_img, ICON_SIZE, bg_rgb=bg_rgb, border_rgb=border_rgb)
                    return f"art_{cached_png.stem}_{mode_tag}", thumb
                except Exception:
                    pass

        # 2. Try local Steam librarycache
        if appid:
            local_art = self._find_local_steam_art(appid)
            if local_art is not None:
                try:
                    with Image.open(local_art) as raw_img:
                        save_path = self.cache_dir / f"steam_{appid}.png"
                        _make_opaque_rounded_thumbnail(raw_img, ICON_SIZE).save(save_path, format="PNG")
                        thumb = _make_opaque_rounded_thumbnail(raw_img, ICON_SIZE, bg_rgb=bg_rgb, border_rgb=border_rgb)
                    return f"art_steam_{appid}_{mode_tag}", thumb
                except Exception:
                    pass

        # 3. Try local game installation folder artwork
        local_game_art = self._find_local_game_dir_art(display_name, norm_title)
        if local_game_art is not None:
            try:
                with Image.open(local_game_art) as raw_img:
                    target_png = self.cache_dir / (f"steam_{appid}.png" if appid else f"title_{norm_title}.png")
                    _make_opaque_rounded_thumbnail(raw_img, ICON_SIZE).save(target_png, format="PNG")
                    thumb = _make_opaque_rounded_thumbnail(raw_img, ICON_SIZE, bg_rgb=bg_rgb, border_rgb=border_rgb)
                return f"art_{target_png.stem}_{mode_tag}", thumb
            except Exception:
                pass

        # 4. Fallback stylized badge
        pil_badge = _generate_badge_pil(display_name, source_type, bg_rgb=bg_rgb)
        return f"gen_{source_type.value}_{norm_title}_{mode_tag}", pil_badge

    def get_tk_icon(
        self,
        display_name: str,
        source_type: SourceType,
        appid: Optional[str],
        is_dark: bool = True,
    ) -> ImageTk.PhotoImage:
        """Return a fast native ImageTk.PhotoImage (opaque RGB, zero scroll artifacts)."""
        self.flush_pending_invalidations()
        norm_title = _norm_icon_key(display_name)
        mode_tag = "d" if is_dark else "l"
        fast_key = f"{appid or norm_title}_{mode_tag}"
        with self._lock:
            if fast_key in self._tk_cache:
                return self._tk_cache[fast_key]

        _, pil_img = self._resolve_pil_icon(display_name, source_type, appid, is_dark=is_dark)
        photo = ImageTk.PhotoImage(pil_img)
        with self._lock:
            self._tk_cache[fast_key] = photo
        return photo

    def get_icon(self, display_name: str, source_type: SourceType, appid: Optional[str]) -> ctk.CTkImage:
        """Return a CTkImage (kept for compatibility)."""
        self.flush_pending_invalidations()
        cache_key, pil_img = self._resolve_pil_icon(display_name, source_type, appid, is_dark=True)
        with self._lock:
            if cache_key in self._ctk_cache:
                return self._ctk_cache[cache_key]
        ctk_img = ctk.CTkImage(light_image=pil_img, dark_image=pil_img, size=ICON_SIZE)
        with self._lock:
            self._ctk_cache[cache_key] = ctk_img
        return ctk_img

    def fetch_game_icon_online(self, display_name: str, appid: Optional[str] = None, timeout: float = 4.0) -> bool:
        """Download and cache cover art for Steam or non-Steam games. Returns True if newly cached."""
        norm_title = _norm_icon_key(display_name)
        target_png = self.cache_dir / (f"steam_{appid}.png" if (appid and appid.isdigit()) else f"title_{norm_title}.png")

        # Re-fetch if missing OR if cached icon is from the older smaller (42, 32) size
        if _safe_is_file(target_png):
            try:
                with Image.open(target_png) as existing:
                    if existing.size == ICON_SIZE:
                        return False
            except Exception:
                pass

        attempt_key = f"{appid or ''}:{norm_title}"
        with self._lock:
            if attempt_key in self._attempted_downloads:
                return False
            self._attempted_downloads.add(attempt_key)

        # First check if local game installation artwork exists so we can upgrade/create without network
        local_art = (self._find_local_steam_art(appid) if appid else None) or self._find_local_game_dir_art(display_name, norm_title)
        if local_art is not None:
            try:
                with Image.open(local_art) as pil_img:
                    thumb = _make_opaque_rounded_thumbnail(pil_img, ICON_SIZE)
                thumb.save(target_png, format="PNG")
                self._invalidate_keys(norm_title, appid)
                return True
            except Exception:
                pass

        urls: List[str] = []
        if appid and appid.isdigit():
            urls.extend(
                [
                    f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{appid}/capsule_231x87.jpg",
                    f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{appid}/capsule_184x69.jpg",
                    f"https://cdn.akamai.steamstatic.com/steam/apps/{appid}/capsule_184x69.jpg",
                    f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{appid}/header.jpg",
                ]
            )

        # Try direct URLs first
        for url in urls:
            if self._download_and_save_url(url, target_png, timeout):
                self._invalidate_keys(norm_title, appid)
                return True

        # Next: Query Steam storesearch API (handles hashed 2025/2026 asset paths like Forza Horizon 6, RIDE 6, Upload Labs)
        clean_title = re.sub(r"(?:\s*\([^)]*\))+\s*$", "", display_name.strip())
        if clean_title and not any(x in norm_title for x in ("goldberg", "steamcontroller", "mod")):
            search_url = (
                "https://store.steampowered.com/api/storesearch/?term="
                + urllib.parse.quote(clean_title)
                + "&l=english&cc=US"
            )
            try:
                req = urllib.request.Request(search_url, headers={"User-Agent": f"GameSaveVault/{__version__}"})
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw_json = _read_limited_http(resp, MAX_HTTP_JSON_BYTES)
                data = json.loads(raw_json.decode("utf-8", errors="ignore")) if raw_json else {}
                items = data.get("items", []) if isinstance(data, dict) else []
                for item in items:
                    item_id = str(item.get("id", ""))
                    item_norm = _norm_icon_key(str(item.get("name", "")))
                    if (appid and item_id == appid) or item_norm == norm_title or norm_title in item_norm:
                        tiny_img = str(item.get("tiny_image") or "")
                        if tiny_img.lower().startswith("https://") and self._download_and_save_url(tiny_img, target_png, timeout):
                            self._invalidate_keys(norm_title, appid)
                            return True
            except Exception:
                pass

        # Next: Try Wikipedia REST media-list API for non-Steam / console titles (Fortnite, Mario Kart 8, Super Mario 3D Land, PCBS2)
        wiki_page = _WIKIPEDIA_TITLES.get(norm_title)
        if not wiki_page and norm_title.startswith("minecraft") and not appid:
            wiki_page = "Minecraft"
        if not wiki_page and clean_title and not appid:
            wiki_page = clean_title.replace(" ", "_")
        if wiki_page:
            wiki_url = f"https://en.wikipedia.org/api/rest_v1/page/media-list/{urllib.parse.quote(wiki_page)}"
            try:
                req = urllib.request.Request(wiki_url, headers={"User-Agent": f"GameSaveVault/{__version__}"})
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw_wiki = _read_limited_http(resp, MAX_HTTP_JSON_BYTES)
                data = json.loads(raw_wiki.decode("utf-8", errors="ignore")) if raw_wiki else {}
                for item in (data.get("items", []) if isinstance(data, dict) else []):
                    srcset = item.get("srcset")
                    if not srcset:
                        continue
                    raw_src = str(srcset[0].get("src", ""))
                    if raw_src.startswith("//"):
                        raw_src = "https:" + raw_src
                    if raw_src.lower().startswith("https://") and self._download_and_save_url(raw_src, target_png, timeout):
                        self._invalidate_keys(norm_title, appid)
                        return True
            except Exception:
                pass

        return False

    def fetch_steam_icon_online(self, appid: str, timeout: float = 4.0) -> bool:
        """Backward-compatible wrapper around fetch_game_icon_online."""
        name = self.steam_resolver.resolve_local_only(appid) or f"AppID {appid}"
        return self.fetch_game_icon_online(name, appid=appid, timeout=timeout)

    def _download_and_save_url(self, url: str, target_png: Path, timeout: float) -> bool:
        if not str(url or "").lower().startswith("https://"):
            return False
        req = urllib.request.Request(url, headers={"User-Agent": f"GameSaveVault/{__version__}"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = _read_limited_http(resp, MAX_HTTP_IMAGE_BYTES)
            if not raw:
                return False
            with Image.open(io.BytesIO(raw)) as pil_img:
                thumb = _make_opaque_rounded_thumbnail(pil_img, ICON_SIZE)
            thumb.save(target_png, format="PNG")
            return True
        except Exception:
            return False

    def invalidate_icon(self, display_name: str, appid: Optional[str] = None) -> None:
        """Schedule main-thread cache invalidation for a resolved game title and/or AppID."""
        self._invalidate_keys(_norm_icon_key(display_name), appid)

    def _invalidate_keys(self, norm_title: str, appid: Optional[str]) -> None:
        # Defer destroying Tk PhotoImage references to the main thread via flush_pending_invalidations()
        with self._lock:
            self._pending_invalidations.add((norm_title, appid))

    def _find_local_steam_art(self, appid: str) -> Optional[Path]:
        for steam_root in self.steam_resolver.steam_roots:
            libcache = steam_root / "appcache" / "librarycache"
            if not _safe_is_dir(libcache):
                continue
            candidates = (
                libcache / f"{appid}_header.jpg",
                libcache / f"{appid}_library_capsule.jpg",
                libcache / f"{appid}_icon.jpg",
                libcache / appid / "header.jpg",
                libcache / appid / "library_capsule.jpg",
                libcache / appid / "library_600x900.jpg",
            )
            for c in candidates:
                if _safe_is_file(c):
                    return c
        return None

    def _find_local_game_dir_art(self, display_name: str, norm_title: str) -> Optional[Path]:
        """Search configured local game installation libraries for official splash/logo images."""
        roots_to_check: List[str] = []
        seen_roots: set[str] = set()
        for r_item in list(self.game_library_roots) + [r"C:\XboxGames"]:
            if not r_item:
                continue
            rk = r_item.strip().lower()
            if rk not in seen_roots:
                seen_roots.add(rk)
                roots_to_check.append(r_item)

        # Direct known high-res splash paths for common games
        for r_str in roots_to_check:
            r = Path(r_str)
            if not _safe_is_dir(r):
                continue
            if "fortnite" in norm_title:
                for p in (
                    r / "Fortnite" / "FortniteGame" / "Content" / "Splash" / "Splash.bmp",
                    r / "Fortnite" / "FortniteGame" / "Binaries" / "Win64" / "EasyAntiCheat" / "SplashScreen.png",
                ):
                    if _safe_is_file(p):
                        return p
            if "minecraft" in norm_title:
                mc_candidates = (
                    (
                        r / "Minecraft Preview for Windows" / "Content" / "MCSplashScreen.png",
                        r / "Minecraft Preview for Windows" / "Content" / "LargeLogo.png",
                        r / "XboxGames" / "Minecraft Preview for Windows" / "Content" / "MCSplashScreen.png",
                    )
                    if "preview" in norm_title
                    else ()
                ) + (
                    r / "Minecraft for Windows" / "Content" / "MCSplashScreen.png",
                    r / "Minecraft for Windows" / "Content" / "LargeLogo.png",
                    r / "XboxGames" / "Minecraft for Windows" / "Content" / "MCSplashScreen.png",
                )
                for p in mc_candidates:
                    if _safe_is_file(p):
                        return p
            if "forzahorizon6" in norm_title:
                for p in (
                    r / "Forza Horizon 6" / "SplashScreen.png",
                    r / "Forza Horizon 6" / "AppWindowSplash.bmp",
                ):
                    if _safe_is_file(p):
                        return p
            if "ride6" in norm_title:
                for p in (
                    r / "RIDE 6" / "ride6" / "Content" / "Splash" / "Splash.bmp",
                    r / "RIDE 6" / "EasyAntiCheat" / "SplashScreen.png",
                ):
                    if _safe_is_file(p):
                        return p

            # Generic check inside matching subfolder of game library root
            clean = re.sub(r"\s*\([^)]*\)\s*$", "", display_name.strip())
            cand_dir = r / clean
            if _safe_is_dir(cand_dir):
                for rel in (
                    "SplashScreen.png",
                    "AppWindowSplash.bmp",
                    "Content/Splash/Splash.bmp",
                    "Content/MCSplashScreen.png",
                    "Content/LargeLogo.png",
                ):
                    p = cand_dir / rel
                    if _safe_is_file(p):
                        return p
        return None
