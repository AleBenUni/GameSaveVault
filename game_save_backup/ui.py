"""High-contrast Dark-themed CustomTkinter GUI with in-app navigation, game grouping, and icons."""

from __future__ import annotations

import ctypes
import dataclasses
import os
import queue
import sys
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox
from typing import Callable, Dict, List, Optional, Set, Tuple

import customtkinter as ctk
from PIL import Image, ImageDraw, ImageTk

from . import __version__, i18n
from .i18n import tr
from .update_checker import UpdateInfo, check_for_update, is_valid_github_release_url
from .backup_engine import (
    BackupEngine,
    _inspect_local_dir,
    _paths_overlap,
    analyze_entries,
    estimate_entry_work_seconds,
    format_bytes,
    remove_entry_from_current_backup,
)
from .config_store import (
    ConfigStore,
    _cross_pc_match_keys,
    _exact_match_keys,
    _has_diff_account_scope,
    _safe_int,
    build_sync_baseline_entry,
    default_destination_dir,
    has_distinct_local_account_conflict,
    is_any_rotation_active,
    load_manifest_if_exists,
    merge_entries,
    normalize_theme_mode,
    switch_config_destination,
)
from .discovery import (
    SaveDiscovery,
    SystemRoots,
    _safe_is_dir,
    make_entry_id,
    normalize_path_key,
    suggest_default_game_roots,
)
from .minecraft_utils import (
    clone_local_minecraft_world_for_conflict,
    expand_legacy_minecraft_manifest,
    is_ignored_temp_or_safety_dir,
    is_minecraft_world_path,
    read_bedrock_world_name,
)
from .grouping import extract_base_game_name, group_save_entries, resolve_canonical_game_info
from .icon_manager import (
    CARD_BG_DARK,
    CARD_BG_LIGHT,
    SUBROW_BG_DARK,
    SUBROW_BG_LIGHT,
    SURFACE_BG_DARK,
    SURFACE_BG_LIGHT,
    IconManager,
    ensure_app_ico,
    hex_to_rgb,
    make_app_logo_pil,
)
from .models import (
    BackupConfig,
    BackupRunReport,
    EntryStatus,
    GameGroup,
    SaveEntry,
    SourceType,
    SyncState,
)
from .path_utils import (
    canonical_portable_key,
    decode_portable_path,
    detect_onedrive_root,
    encode_portable_path,
    get_machine_id,
    is_disk_system_junk,
    is_forbidden_library_or_dest_root,
    is_reparse_or_link,
)
from .restore_engine import (
    SnapshotInfo,
    _validate_custom_restore_root,
    list_available_snapshots,
    restore_snapshot_entries,
    sync_pull_entries_from_current,
)
from .steam_resolver import SteamResolver

ctk.set_default_color_theme("blue")

CARD_RADIUS = 12
CTRL_RADIUS = 8

# Dual-mode (Light, Dark) color palette with crisp Dark contrast & harmonious accents
BG_APP = ("#F1F5F9", "#0B1120")
BG_SURFACE = ("#FFFFFF", "#162032")
BG_CARD = ("#F8FAFC", "#1B263B")
BG_SUBROW = ("#F1F5F9", "#111A2B")
BG_HEADER = ("#CBD5E1", "#243247")
BORDER_SUBTLE = ("#CBD5E1", "#2E3D56")
TEXT_PRIMARY = ("#0F172A", "#F8FAFC")
TEXT_SECONDARY = ("#334155", "#CBD5E1")
TEXT_MUTED = ("#64748B", "#94A3B8")

# Cohesive button palette
BTN_PRIMARY_BG = ("#16A34A", "#16A34A")
BTN_PRIMARY_HOVER = ("#15803D", "#15803D")
BTN_ACCENT_BG = ("#2563EB", "#2563EB")
BTN_ACCENT_HOVER = ("#1D4ED8", "#1D4ED8")
BTN_TEAL_BG = ("#0D9488", "#0D9488")
BTN_TEAL_HOVER = ("#0F766E", "#0F766E")
BTN_UTIL_BG = ("#E2E8F0", "#223047")
BTN_UTIL_HOVER = ("#CBD5E1", "#2D3F5C")
BTN_UTIL_BORDER = ("#94A3B8", "#3B4E6E")
BTN_UTIL_TEXT = ("#0F172A", "#F1F5F9")
BTN_DANGER_BG = ("#DC2626", "#991B1B")
BTN_DANGER_HOVER = ("#B91C1C", "#7F1D1D")

# Exact action-column pill geometry (balanced 62 + 4 + 64 + 4 + 68 = 202px; aligns 1:1 with Expand and Info's Copia+Chiudi)
ROW_PILL_W_OPEN = 62
ROW_PILL_W_INFO = 64
ROW_PILL_W_DEL = 68
ROW_PILL_GAP = 4
ROW_PILL_GROUP_W = ROW_PILL_W_OPEN + ROW_PILL_GAP + ROW_PILL_W_INFO + ROW_PILL_GAP + ROW_PILL_W_DEL  # 202px
ROW_PILL_H = 28

ALL_FILTER_TAGS: List[str] = [
    "selected",
    "to_sync",
    "official",
    "emulator",
    "game_dir",
    "system",
    "candidates",
    "custom",
    "archived_only",
    "issues",
]

_FILTER_TAG_TR_KEYS: Dict[str, str] = {
    "selected": "filter.tag.selected",
    "to_sync": "filter.tag.to_sync",
    "official": "filter.tag.official",
    "standalone": "filter.tag.standalone",
    "emulator": "filter.tag.standalone",
    "game_dir": "filter.tag.game_dir",
    "system": "filter.tag.system",
    "candidates": "filter.tag.candidates",
    "custom": "filter.tag.custom",
    "archived_only": "filter.tag.archived_only",
    "issues": "filter.tag.issues",
}

_LEGACY_FILTER_TAG_ALIASES: Dict[str, str] = {
    "Selezionati": "selected",
    "Da sincronizzare": "to_sync",
    "Ufficiali": "official",
    "Standalone / SteamEmu": "emulator",
    "Emulatori": "emulator",
    "Cartella Gioco": "game_dir",
    "Sistema": "system",
    "Candidati": "candidates",
    "Personalizzati": "custom",
    "Solo in backup": "archived_only",
    "Con problemi / Pesanti": "issues",
}

STATUS_COLORS: Dict[EntryStatus, tuple[str, str]] = {
    EntryStatus.READY: ("#475569", "#CBD5E1"),
    EntryStatus.CANDIDATE: ("#B45309", "#FBBF24"),
    EntryStatus.ARCHIVED_ONLY: ("#0369A1", "#38BDF8"),
    EntryStatus.HEAVY: ("#C2410C", "#FB923C"),
    EntryStatus.MISSING: ("#B91C1C", "#F87171"),
    EntryStatus.INACCESSIBLE: ("#B91C1C", "#F87171"),
    EntryStatus.RUNNING: ("#1D4ED8", "#60A5FA"),
    EntryStatus.VERIFYING: ("#4338CA", "#818CF8"),
    EntryStatus.OK: ("#15803D", "#4ADE80"),
    EntryStatus.UNCHANGED: ("#047857", "#34D399"),
    EntryStatus.PRESERVED: ("#0369A1", "#38BDF8"),
    EntryStatus.WARNING: ("#B45309", "#FBBF24"),
    EntryStatus.ERROR: ("#B91C1C", "#F87171"),
}

TAG_COLORS: Dict[SourceType, str] = {
    SourceType.OFFICIAL: "#2563EB",
    SourceType.EMULATOR: "#7C3AED",
    SourceType.GAME_DIR: "#9333EA",
    SourceType.SYSTEM: "#475569",
    SourceType.CANDIDATE: "#D97706",
    SourceType.CUSTOM: "#0D9488",
}


class _RowWidgets:
    """Canvas item IDs and pixel geometry for a rendered single or child row on _table_canvas."""

    def __init__(
        self,
        *,
        entry_id: str,
        y0: int,
        y1: int,
        card_id: int,
        cb_id: int,
        icon_id: Optional[int],
        name_id: int,
        sub_id: int,
        path_id: int,
        size_id: int,
        status_id: int,
        open_img_id: int,
        open_txt_id: int,
        info_img_id: int,
        info_txt_id: int,
        del_img_id: int,
        del_txt_id: int,
        row_bg_rgb: Tuple[int, int, int],
        appid: Optional[str],
        is_child: bool,
        cb_bbox: Tuple[int, int, int, int],
        name_x: int,
        act_bbox: Tuple[int, int, int, int],
        open_bbox: Tuple[int, int, int, int],
        info_bbox: Tuple[int, int, int, int],
        del_bbox: Tuple[int, int, int, int],
        name_max_w: int = 180,
        display_title: Optional[str] = None,
    ) -> None:
        self.entry_id = entry_id
        self.y0 = y0
        self.y1 = y1
        self.card_id = card_id
        self.cb_id = cb_id
        self.icon_id = icon_id
        self.name_id = name_id
        self.sub_id = sub_id
        self.path_id = path_id
        self.size_id = size_id
        self.status_id = status_id
        self.open_img_id = open_img_id
        self.open_txt_id = open_txt_id
        self.info_img_id = info_img_id
        self.info_txt_id = info_txt_id
        self.del_img_id = del_img_id
        self.del_txt_id = del_txt_id
        self.row_bg_rgb = row_bg_rgb
        self.appid = appid
        self.is_child = is_child
        self.cb_bbox = cb_bbox
        self.name_x = name_x
        self.act_bbox = act_bbox
        self.open_bbox = open_bbox
        self.info_bbox = info_bbox
        self.del_bbox = del_bbox
        self.name_max_w = name_max_w
        self.display_title = display_title


class _GroupWidgets:
    """Canvas item IDs and pixel geometry for a rendered group header row on _table_canvas."""

    def __init__(
        self,
        *,
        group: GameGroup,
        y0: int,
        y1: int,
        card_id: int,
        cb_id: int,
        icon_id: int,
        name_id: int,
        sub_id: int,
        path_id: int,
        size_id: int,
        status_id: int,
        expand_img_id: int,
        expand_txt_id: int,
        row_bg_rgb: Tuple[int, int, int],
        cb_bbox: Tuple[int, int, int, int],
        name_x: int,
        act_bbox: Tuple[int, int, int, int],
        expand_bbox: Tuple[int, int, int, int],
        name_max_w: int = 180,
    ) -> None:
        self.group = group
        self.y0 = y0
        self.y1 = y1
        self.card_id = card_id
        self.cb_id = cb_id
        self.icon_id = icon_id
        self.name_id = name_id
        self.sub_id = sub_id
        self.path_id = path_id
        self.size_id = size_id
        self.status_id = status_id
        self.expand_img_id = expand_img_id
        self.expand_txt_id = expand_txt_id
        self.row_bg_rgb = row_bg_rgb
        self.cb_bbox = cb_bbox
        self.name_x = name_x
        self.act_bbox = act_bbox
        self.expand_bbox = expand_bbox
        self.name_max_w = name_max_w


def _apply_dwm_popup_style(
    win: tk.Toplevel,
    *,
    border_hex: str,
    is_dark: bool,
    corner_pref: int = 2,
) -> bool:
    """Apply native Windows 11 DWM rounded corners, drop shadow, and crisp colored border."""
    if os.name != "nt":
        return False
    try:
        import ctypes

        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
        dwm = ctypes.windll.dwmapi
        dark_val = ctypes.c_int(1 if is_dark else 0)
        dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark_val), ctypes.sizeof(dark_val))
        corner_val = ctypes.c_int(corner_pref)
        hr_c = dwm.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(corner_val), ctypes.sizeof(corner_val))
        hx = border_hex.lstrip("#")
        r_b, g_b, b_b = int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16)
        cref = ctypes.c_uint32((b_b << 16) | (g_b << 8) | r_b)
        hr_b = dwm.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(cref), ctypes.sizeof(cref))
        return hr_c == 0 and hr_b == 0
    except Exception:
        return False


class _SharpVaultLogoImage(ctk.CTkImage):
    """HiDPI-native CTkImage that renders make_app_logo_pil directly at the exact target pixel size."""

    def __init__(self, size: Tuple[int, int] = (32, 32)) -> None:
        self._light_bg_rgb = hex_to_rgb(BG_SURFACE[0])
        self._dark_bg_rgb = hex_to_rgb(BG_SURFACE[1])
        super().__init__(
            light_image=make_app_logo_pil(size=max(size), bg_rgb=self._light_bg_rgb),
            dark_image=make_app_logo_pil(size=max(size), bg_rgb=self._dark_bg_rgb),
            size=size,
        )

    def _get_scaled_light_photo_image(self, scaled_size: Tuple[int, int]) -> ImageTk.PhotoImage:
        if scaled_size not in self._scaled_light_photo_images:
            px = max(16, max(scaled_size))
            img = make_app_logo_pil(size=px, bg_rgb=self._light_bg_rgb)
            if img.size != scaled_size:
                img = img.resize(scaled_size, Image.Resampling.HAMMING)
            self._scaled_light_photo_images[scaled_size] = ImageTk.PhotoImage(img)
        return self._scaled_light_photo_images[scaled_size]

    def _get_scaled_dark_photo_image(self, scaled_size: Tuple[int, int]) -> ImageTk.PhotoImage:
        if scaled_size not in self._scaled_dark_photo_images:
            px = max(16, max(scaled_size))
            img = make_app_logo_pil(size=px, bg_rgb=self._dark_bg_rgb)
            if img.size != scaled_size:
                img = img.resize(scaled_size, Image.Resampling.HAMMING)
            self._scaled_dark_photo_images[scaled_size] = ImageTk.PhotoImage(img)
        return self._scaled_dark_photo_images[scaled_size]


class _CleanProgressBar(ctk.CTkProgressBar):
    """CTkProgressBar subclass that truly renders empty at value <= 0 (no phantom left dot)."""

    def __init__(self, master, **kwargs) -> None:
        kwargs.setdefault("height", 10)
        kwargs.setdefault("corner_radius", 5)
        kwargs.setdefault("progress_color", "#2563EB")
        kwargs.setdefault("fg_color", ("#CBD5E1", "#1E293B"))
        super().__init__(master, **kwargs)
        self.set(0.0)

    def _sync_zero_visibility(self) -> None:
        try:
            if self._mode == "determinate" and float(self._determinate_value) <= 0.001:
                self._canvas.itemconfigure("progress_parts", state="hidden")
            else:
                self._canvas.itemconfigure("progress_parts", state="normal")
        except Exception:
            pass

    def _draw(self, no_color_updates: bool = False) -> None:
        super()._draw(no_color_updates=no_color_updates)
        self._sync_zero_visibility()

    def set(self, value: float, from_variable_callback: bool = False) -> None:
        super().set(value, from_variable_callback=from_variable_callback)
        self._sync_zero_visibility()


class _ThemedSelect(ctk.CTkFrame):
    """Styled rounded dropdown select widget matching the floating Filtri popover design."""

    def __init__(
        self,
        master,
        *,
        root_window: "GameSaveBackupApp",
        variable: ctk.StringVar,
        values: Optional[List[str]] = None,
        command: Optional[Callable[[str], None]] = None,
        width: int = 220,
        height: int = 34,
        empty_text: Optional[str] = None,
    ) -> None:
        resolved_empty = empty_text if empty_text is not None else tr("common.select_placeholder")
        super().__init__(
            master,
            width=width,
            height=height,
            corner_radius=CTRL_RADIUS,
            fg_color=BG_SUBROW,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        self._root_window = root_window
        self._variable = variable
        self._values: List[str] = list(values or [])
        self._command = command
        self._desired_width = width
        self._desired_height = height
        self._empty_text = resolved_empty
        self._popup: Optional[tk.Toplevel] = None
        self._is_open = False
        self._hover_active = False

        self.grid_propagate(False)
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self._value_lbl = ctk.CTkLabel(
            self,
            text=self._format_display_text(self._variable.get() or resolved_empty),
            anchor="w",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=TEXT_PRIMARY,
        )
        self._value_lbl.grid(row=0, column=0, padx=(12, 6), pady=2, sticky="ew")

        self._arrow_badge = ctk.CTkLabel(
            self,
            text="▾",
            width=26,
            height=max(20, height - 10),
            corner_radius=6,
            fg_color=("#2563EB", "#1D4ED8"),
            text_color="#FFFFFF",
            font=ctk.CTkFont(size=11, weight="bold"),
        )
        self._arrow_badge.grid(row=0, column=1, padx=(0, 5), pady=4, sticky="e")

        for w in (self, self._value_lbl, self._arrow_badge):
            w.configure(cursor="hand2")
            w.bind("<Button-1>", lambda _ev: self.toggle(), add="+")
            w.bind("<Enter>", lambda _ev: self._on_hover(True), add="+")
            w.bind("<Leave>", lambda _ev: self._on_hover(False), add="+")

        self._variable.trace_add("write", lambda *_: self._refresh_display_label())
        self.bind("<Configure>", lambda _ev: self._refresh_display_label(), add="+")

    def _on_hover(self, entering: bool) -> None:
        self._hover_active = entering
        if entering or self._is_open:
            self.configure(border_color=("#3B82F6", "#3B82F6"))
            self._arrow_badge.configure(fg_color=("#1D4ED8", "#2563EB"))
        else:
            self.configure(border_color=BORDER_SUBTLE)
            self._arrow_badge.configure(fg_color=("#2563EB", "#1D4ED8"))

    def _format_display_text(self, raw: str) -> str:
        txt = raw or self._empty_text
        try:
            avail_px = max(60, self.winfo_width() - 56)
            if avail_px > 60:
                font_obj = self._root_window._hdr_font
                fitted, _ = GameSaveBackupApp._fit_text_to_px(txt, font_obj, avail_px)
                if fitted:
                    return fitted
        except Exception:
            pass
        max_chars = max(14, (self._desired_width - 52) // 7)
        if len(txt) > max_chars:
            return txt[: max_chars - 1] + "…"
        return txt

    def _refresh_display_label(self) -> None:
        try:
            self._value_lbl.configure(text=self._format_display_text(self._variable.get()))
        except Exception:
            pass

    def set_values(self, new_values: List[str]) -> None:
        self._values = list(new_values)
        self._refresh_display_label()
        if self._is_open:
            self.close()

    def configure(self, require_redraw: bool = False, **kwargs) -> None:  # type: ignore[override]
        if "values" in kwargs:
            self.set_values(list(kwargs.pop("values") or []))
        if "command" in kwargs:
            self._command = kwargs.pop("command")
        if kwargs:
            super().configure(require_redraw=require_redraw, **kwargs)

    def cget(self, attribute_name: str):  # type: ignore[override]
        if attribute_name == "values":
            return list(self._values)
        return super().cget(attribute_name)

    def toggle(self) -> None:
        if self._is_open:
            self.close()
        else:
            self.open()

    @staticmethod
    def _make_pill_photo(w: int, h: int, r: int, fill_hex: str, bg_hex: str) -> ImageTk.PhotoImage:
        ss = 2
        sw, sh, sr = max(8, w * ss), max(8, h * ss), max(2, r * ss)
        img = Image.new("RGB", (sw, sh), bg_hex)
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((0, 0, sw - 1, sh - 1), radius=sr, fill=fill_hex)
        return ImageTk.PhotoImage(img.resize((w, h), Image.Resampling.HAMMING))

    def open(self) -> None:
        if not self._values:
            return
        root = self._root_window
        if getattr(root, "_active_modal_overlay", None) is not None:
            return
        root._close_floating_popups(except_select=self)
        self._is_open = True
        self._arrow_badge.configure(text="▴")
        self._on_hover(True)

        root.update_idletasks()
        scaling = max(1.0, float(ctk.ScalingTracker.get_widget_scaling(self)))
        trig_w = max(self.winfo_width(), int(round(self._desired_width * scaling)))
        trig_h = max(self.winfo_height(), int(round(self._desired_height * scaling)))

        is_dark = root._is_dark_mode()
        surf_hex = "#131C2E" if is_dark else "#FFFFFF"
        border_hex = "#2563EB" if is_dark else "#3B82F6"
        sel_bg = "#1E3A8A" if is_dark else "#EFF6FF"
        sel_hover = "#2563EB" if is_dark else "#DBEAFE"
        sel_fg = "#FFFFFF" if is_dark else "#1D4ED8"
        norm_hover = "#1E293B" if is_dark else "#F1F5F9"
        norm_fg = "#E2E8F0" if is_dark else "#0F172A"
        sb_track = "#0F172A" if is_dark else "#F1F5F9"
        sb_thumb = "#475569" if is_dark else "#94A3B8"

        opt_font = tkfont.Font(family="Segoe UI", size=10)
        opt_font_bold = tkfont.Font(family="Segoe UI", size=10, weight="bold")
        max_opt_px = max((opt_font_bold.measure("✓   " + str(v)) for v in self._values), default=120)

        use_scroll = len(self._values) > 7
        sb_w = int(round(10 * scaling)) if use_scroll else 0
        pw = min(
            max(trig_w, max_opt_px + int(round(36 * scaling)) + sb_w, int(round(200 * scaling))),
            max(280, self.winfo_screenwidth() - 40),
        )
        row_h = int(round(34 * scaling))
        pad_x = int(round(6 * scaling))
        pad_y = int(round(6 * scaling))
        vis_rows = min(7, len(self._values))
        ph = vis_rows * row_h + pad_y * 2

        sx = self.winfo_rootx()
        sy = self.winfo_rooty()
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        px = min(max(8, sx), max(8, screen_w - pw - 8))
        if sy + trig_h + 4 + ph <= screen_h - 14:
            py = sy + trig_h + 4
        elif sy - ph - 4 >= 14:
            py = sy - ph - 4
        else:
            py = max(14, min(sy + trig_h + 4, screen_h - ph - 14))

        popup = tk.Toplevel(root)
        popup.withdraw()
        popup.overrideredirect(True)
        popup.transient(root)
        popup.configure(bg=surf_hex)
        popup.grid_columnconfigure(0, weight=1)
        popup.grid_rowconfigure(0, weight=1)
        self._popup = popup
        root._active_select_owner = self

        content_w = pw - sb_w - (int(round(4 * scaling)) if use_scroll else 0)
        canvas = tk.Canvas(
            popup,
            width=content_w,
            height=ph,
            bg=surf_hex,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        canvas.grid(row=0, column=0, sticky="nsew")

        pill_w = max(40, content_w - pad_x * 2)
        pill_h = max(18, row_h - int(round(4 * scaling)))
        pill_r = max(4, int(round(7 * scaling)))
        pill_sel = self._make_pill_photo(pill_w, pill_h, pill_r, sel_bg, surf_hex)
        pill_sel_h = self._make_pill_photo(pill_w, pill_h, pill_r, sel_hover, surf_hex)
        pill_norm_h = self._make_pill_photo(pill_w, pill_h, pill_r, norm_hover, surf_hex)
        popup._pill_refs = (pill_sel, pill_sel_h, pill_norm_h)  # type: ignore[attr-defined]

        current_val = self._variable.get()
        rows_meta: List[Tuple[int, int, str, bool]] = []
        text_avail = max(80, pill_w - int(round(22 * scaling)))

        for idx, val in enumerate(self._values):
            is_sel = val == current_val
            prefix = "✓   " if is_sel else "     "
            disp_opt = prefix + str(val)
            try:
                fitted_opt, _ = GameSaveBackupApp._fit_text_to_px(disp_opt, opt_font_bold if is_sel else opt_font, text_avail)
                if fitted_opt:
                    disp_opt = fitted_opt
            except Exception:
                pass

            ry0 = pad_y + idx * row_h
            rcy = ry0 + row_h / 2.0
            bg_id = canvas.create_image(
                pad_x,
                ry0 + (row_h - pill_h) // 2,
                anchor="nw",
                image=pill_sel if is_sel else pill_norm_h,
                state="normal" if is_sel else "hidden",
            )
            txt_id = canvas.create_text(
                pad_x + int(round(10 * scaling)),
                rcy,
                anchor="w",
                text=disp_opt,
                fill=sel_fg if is_sel else norm_fg,
                font=opt_font_bold if is_sel else opt_font,
            )
            rows_meta.append((bg_id, txt_id, val, is_sel))

        hover_state = {"idx": -1}

        def _set_hover_idx(new_idx: int) -> None:
            old_idx = hover_state["idx"]
            if new_idx == old_idx:
                return
            if 0 <= old_idx < len(rows_meta):
                bg_id, _t_id, _v, is_s = rows_meta[old_idx]
                if is_s:
                    canvas.itemconfigure(bg_id, image=pill_sel, state="normal")
                else:
                    canvas.itemconfigure(bg_id, state="hidden")
            hover_state["idx"] = new_idx
            if 0 <= new_idx < len(rows_meta):
                bg_id, _t_id, _v, is_s = rows_meta[new_idx]
                canvas.itemconfigure(bg_id, image=pill_sel_h if is_s else pill_norm_h, state="normal")

        def _on_motion(ev) -> None:
            cy = canvas.canvasy(ev.y)
            idx = int((cy - pad_y) // row_h)
            if 0 <= idx < len(rows_meta):
                _set_hover_idx(idx)
            else:
                _set_hover_idx(-1)

        def _on_click(ev) -> None:
            cy = canvas.canvasy(ev.y)
            idx = int((cy - pad_y) // row_h)
            if 0 <= idx < len(rows_meta):
                self._pick(rows_meta[idx][2])

        canvas.bind("<Motion>", _on_motion)
        canvas.bind("<Leave>", lambda _ev: _set_hover_idx(-1))
        canvas.bind("<Button-1>", _on_click)

        if use_scroll:
            total_h = len(self._values) * row_h + pad_y * 2
            canvas.configure(scrollregion=(0, 0, content_w, total_h), yscrollincrement=18)
            sb_canvas = tk.Canvas(popup, width=sb_w, height=ph, bg=surf_hex, highlightthickness=0, bd=0)
            sb_canvas.grid(row=0, column=1, sticky="ns", padx=(0, int(round(4 * scaling))), pady=pad_y)
            sb_h = max(24, ph - pad_y * 2)
            sb_canvas.create_rectangle(2, 0, max(4, sb_w - 2), sb_h, fill=sb_track, outline="")
            thumb_id = sb_canvas.create_rectangle(2, 0, max(4, sb_w - 2), max(18, int(sb_h * (ph / total_h))), fill=sb_thumb, outline="")

            def _sync_sb(*_args) -> None:
                try:
                    top_f, bot_f = canvas.yview()
                    y0 = int(round(top_f * sb_h))
                    y1 = max(y0 + 18, int(round(bot_f * sb_h)))
                    if y1 > sb_h:
                        y1 = sb_h
                        y0 = max(0, y1 - 18)
                    sb_canvas.coords(thumb_id, 2, y0, max(4, sb_w - 2), y1)
                except Exception:
                    pass

            canvas.configure(yscrollcommand=lambda _f, _l: _sync_sb())

            def _on_wheel(ev) -> str:
                if total_h > ph:
                    step = -int(ev.delta / 40)
                    if step == 0:
                        step = -2 if ev.delta > 0 else 2
                    canvas.yview_scroll(step, "units")
                    _sync_sb()
                return "break"

            def _on_sb_drag(ev) -> None:
                frac = max(0.0, min(1.0, ev.y / max(1, sb_h)))
                vis_frac = ph / max(1, total_h)
                canvas.yview_moveto(max(0.0, min(1.0 - vis_frac, frac - vis_frac / 2.0)))
                _sync_sb()

            for w in (popup, canvas, sb_canvas):
                w.bind("<MouseWheel>", _on_wheel)
            sb_canvas.bind("<Button-1>", _on_sb_drag)
            sb_canvas.bind("<B1-Motion>", _on_sb_drag)

            # Scroll selected option into view if lower in the list
            sel_idx = next((i for i, v in enumerate(self._values) if v == current_val), -1)
            if sel_idx >= vis_rows:
                target_top = max(0.0, min(1.0 - (ph / total_h), (sel_idx * row_h) / total_h))
                canvas.yview_moveto(target_top)
            _sync_sb()

        popup.bind("<Escape>", lambda _ev: self.close())
        popup.geometry(f"{pw}x{ph}+{px}+{py}")
        dwm_ok = _apply_dwm_popup_style(popup, border_hex=border_hex, is_dark=is_dark, corner_pref=2)
        if not dwm_ok:
            popup.configure(highlightthickness=1, highlightbackground=border_hex)
        popup.deiconify()
        popup.lift()

    def _pick(self, val: str) -> None:
        self._variable.set(val)
        self._refresh_display_label()
        self.close()
        if callable(self._command):
            self._command(val)

    def close(self) -> None:
        was_open = self._is_open
        self._is_open = False
        try:
            self._arrow_badge.configure(text="▾")
            self._on_hover(False)
        except Exception:
            pass
        if self._popup is not None:
            try:
                self._popup.destroy()
            except Exception:
                pass
            self._popup = None
        if was_open and getattr(self._root_window, "_active_select_owner", None) is self:
            self._root_window._active_select_owner = None

    def contains_global_point(self, x_root: int, y_root: int) -> bool:
        try:
            for w in (self, self._popup):
                if w is None or not w.winfo_ismapped():
                    continue
                wx0 = w.winfo_rootx()
                wy0 = w.winfo_rooty()
                wx1 = wx0 + w.winfo_width()
                wy1 = wy0 + w.winfo_height()
                if wx0 <= x_root <= wx1 and wy0 <= y_root <= wy1:
                    return True
        except Exception:
            pass
        return False


class GameSaveBackupApp(ctk.CTk):
    """Main GameSaveVault desktop application with popup-free in-app views."""

    def __init__(self, data_dir: Path, app_dir: Optional[Path] = None) -> None:
        if os.name == "nt":
            try:
                import ctypes
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("GameSaveVault.Desktop.App.1")
            except Exception:
                pass
        super().__init__()
        self._is_closing: bool = False
        self._tracked_after_ids: Set[str] = set()
        self.data_dir = data_dir
        self.app_dir = app_dir or data_dir.parent
        self.config_store = ConfigStore(data_dir / "config.json")
        self.steam_resolver = SteamResolver(data_dir / "appid_cache.json")
        self.icon_manager = IconManager(data_dir / "icons_cache", self.steam_resolver)
        self.roots = SystemRoots.from_environment()
        self.config: BackupConfig = self.config_store.load(self.steam_resolver)
        i18n.set_language(getattr(self.config, "language", "auto"), data_dir=self.data_dir)

        ctk.set_appearance_mode(normalize_theme_mode(self.config.theme_mode))

        self.title(tr("app.title"))
        self.geometry("1260x820")
        self.minsize(780, 560)
        self.configure(fg_color=BG_APP)

        meipass_dir = getattr(sys, "_MEIPASS", None)
        icon_candidates = [
            Path(meipass_dir) / "assets" / "app_icon.ico" if meipass_dir else None,
            self.app_dir / "assets" / "app_icon.ico",
        ]
        bundled_ico = next((p for p in icon_candidates if p is not None and p.is_file()), None)
        if bundled_ico is not None:
            self._app_ico_path = bundled_ico
        else:
            self._app_ico_path = ensure_app_ico(self.data_dir / "app_icon.ico")
        try:
            self._app_icon_photo = self.icon_manager.get_logo_photo(128, bg_rgb=None)
            self._app_icon_photo_sm = self.icon_manager.get_logo_photo(48, bg_rgb=None)
        except Exception:
            self._app_icon_photo = None
            self._app_icon_photo_sm = None
        self._apply_window_icon()
        # CustomTkinter schedules an internal after(200) that resets iconbitmap on Windows;
        # re-apply at 240ms and 500ms so the GameSaveVault icon stays in taskbar & titlebar.
        self._schedule_after(240, self._apply_window_icon)
        self._schedule_after(500, self._apply_window_icon)

        self.entries: List[SaveEntry] = []
        self._entries_by_id: Dict[str, SaveEntry] = {}
        self._current_groups: List[GameGroup] = []
        self._expanded_groups: Set[str] = set()
        self._row_widgets: Dict[str, _RowWidgets] = {}
        self._group_widgets: Dict[str, _GroupWidgets] = {}
        self._open_info_entry_id: Optional[str] = None
        self._open_info_panel_data: Optional[dict] = None
        self._logs_expanded: bool = False
        self._log_history: List[tuple[str, str, str]] = []
        self._problem_count = 0

        # Multi-select filter state (empty set = "Tutti")
        self._active_filters: Set[str] = set()
        self._filter_vars: Dict[str, ctk.BooleanVar] = {
            tag: ctk.BooleanVar(value=False) for tag in ALL_FILTER_TAGS
        }
        self._filter_cb_widgets: Dict[str, ctk.CTkCheckBox] = {}
        self._filter_popup: Optional[ctk.CTkFrame] = None
        self._filter_popup_open: bool = False
        self._active_select_owner: Optional[_ThemedSelect] = None

        # Floating themed popup dialog state
        self._active_modal_overlay: Optional[ctk.CTkToplevel] = None
        self._active_modal_cancel_cb: Optional[Callable[[], None]] = None
        self._active_modal_supersede_cb: Optional[Callable[[], None]] = None
        self._cancel_modal_open: bool = False
        self._modal_auto_response: Optional[str] = None
        self._pending_push_override_ids: Set[str] = set()
        self._active_push_override_ids: Set[str] = set()
        self._pending_mc_clones: List[SaveEntry] = []
        self._last_rotation_warning: str = ""
        self._scan_generation: int = 0
        self._lang_code_to_label: Dict[str, str] = {}
        self._lang_label_to_code: Dict[str, str] = {}

        self._event_queue: queue.Queue = queue.Queue()
        self._worker_thread: Optional[threading.Thread] = None
        self._update_check_thread: Optional[threading.Thread] = None
        self._available_update: Optional[UpdateInfo] = None
        self._cancel_event = threading.Event()
        self._pause_event = threading.Event()
        self._is_busy = False
        self._is_backup_running = False
        self._is_sync_running = False
        self._is_paused = False
        self._search_after_id: Optional[str] = None
        self._run_start_ts: float = 0.0
        self._pause_started_ts: float = 0.0
        self._paused_total_sec: float = 0.0
        self._run_estimated_total_sec: float = 1.0
        self._last_progress_frac: float = 0.0
        self._latest_progress: Optional[Tuple[float, str]] = None
        self._smoothed_rem_sec: Optional[float] = None
        self._last_eta_sample_ts: float = 0.0
        self._last_eta_sample_frac: float = 0.0
        self._active_page = "backup"

        self._nav_buttons: Dict[str, ctk.CTkButton] = {}
        self._pages: Dict[str, ctk.CTkFrame] = {}

        # Pre-cached fonts for zero-overhead text measurement & canvas rendering
        self._path_font = tkfont.Font(family="Segoe UI", size=9)
        self._name_font = tkfont.Font(family="Segoe UI", size=10, weight="bold")
        self._child_name_font = tkfont.Font(family="Segoe UI", size=9, weight="bold")
        self._sub_font = tkfont.Font(family="Segoe UI", size=8, weight="bold")
        self._pill_font = tkfont.Font(family="Segoe UI", size=9, weight="bold")
        self._hdr_font = tkfont.Font(family="Segoe UI", size=9, weight="bold")
        self._ui_btn_font = tkfont.Font(family="Segoe UI", size=12, weight="bold")
        self._ui_btn_sm_font = tkfont.Font(family="Segoe UI", size=11, weight="bold")

        # Canvas hit-testing, hover state & marquee state
        self._canvas_img_refs: List[object] = []
        self._header_img_refs: List[object] = []
        self._canvas_hit_boxes: List[dict] = []
        self._hovered_hit_idx: Optional[int] = None
        self._canvas_marquee_zones: List[dict] = []
        self._active_marquee_zone: Optional[dict] = None
        self._marquee_after_id: Optional[str] = None
        self._marquee_token: int = 0

        # Resizable table column widths (in pixels)
        self._col_sel_w: int = 40
        self._col_icon_w: int = 80
        self._col_game_w: int = 235
        self._col_path_min_w: int = 180
        self._col_path_w: Optional[int] = None
        self._col_size_w: int = 86
        self._col_status_w: int = 196
        self._pill_w_open: int = ROW_PILL_W_OPEN
        self._pill_w_info: int = ROW_PILL_W_INFO
        self._pill_w_del: int = ROW_PILL_W_DEL
        self._pill_group_w: int = ROW_PILL_GROUP_W
        self._col_actions_w: int = 222  # 202px pill group + 20px balanced padding
        self._update_adaptive_table_metrics()
        self._col_resize_after_id: Optional[str] = None
        self._table_last_viewport_w: int = -1
        self._table_last_target_w: int = -1
        self._table_total_height: int = 10

        self._last_root_geom: Optional[Tuple[int, int, int, int]] = None
        self._build_shell()
        if getattr(self.config_store, "last_load_error", None):
            err_txt = tr("app.startup_config_error", error=self.config_store.last_load_error)
            is_locked = getattr(self.config_store, "load_failed_reason", None) == "locked"
            self._show_result_banner(err_txt, border_color="#EF4444" if is_locked else "#F59E0B")
            self._emit_log("ERROR" if is_locked else "WARNING", err_txt)
        self.bind("<Configure>", self._on_root_configure, add="+")
        self.bind("<Unmap>", lambda _ev: self._close_floating_popups() if _ev.widget is self else None, add="+")
        self.bind_all("<Button-1>", self._on_global_left_click, add="+")
        self.bind_all("<Escape>", lambda _ev: self._close_floating_popups(), add="+")
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._schedule_after(60, self._poll_events)
        self._schedule_after(140, self.start_scan)
        self._schedule_after(600, self._start_update_check)

    def _schedule_after(self, delay_ms: int, callback: Callable[[], None]) -> Optional[str]:
        if not self._is_ui_alive():
            return None
        tracked = self.__dict__.setdefault("_tracked_after_ids", set())
        aid_box: List[Optional[str]] = [None]

        def _wrapped() -> None:
            aid = aid_box[0]
            if aid is not None:
                tracked.discard(aid)
            if not self._is_ui_alive():
                return
            callback()

        try:
            aid = self.after(delay_ms, _wrapped)
        except Exception:
            return None
        aid_box[0] = aid
        tracked.add(aid)
        return aid

    def _cancel_after_id(self, aid: Optional[str]) -> None:
        if not aid:
            return
        tracked = self.__dict__.get("_tracked_after_ids")
        if isinstance(tracked, set):
            tracked.discard(aid)
        try:
            self.after_cancel(aid)
        except Exception:
            pass

    def _cancel_all_after_callbacks(self) -> None:
        tracked = self.__dict__.get("_tracked_after_ids")
        if isinstance(tracked, set):
            for aid in list(tracked):
                try:
                    self.after_cancel(aid)
                except Exception:
                    pass
            tracked.clear()
        for attr in ("_search_after_id", "_col_resize_after_id", "_marquee_after_id"):
            aid = self.__dict__.get(attr)
            if aid:
                try:
                    self.after_cancel(aid)
                except Exception:
                    pass
                self.__dict__[attr] = None
        try:
            tk_inst = getattr(self, "tk", None)
            if tk_inst is not None and hasattr(tk_inst, "call"):
                for pending_id in tk_inst.splitlist(tk_inst.call("after", "info")):
                    try:
                        # Cancel at Tcl level without calling deletecommand() on child widgets'
                        # _tclCommands entries (which child.destroy() will delete cleanly).
                        tk_inst.call("after", "cancel", pending_id)
                    except Exception:
                        pass
        except Exception:
            pass

    def _is_ui_alive(self) -> bool:
        if bool(self.__dict__.get("_is_closing", False)):
            return False
        if "tk" not in self.__dict__:
            return True
        try:
            return bool(self.winfo_exists())
        except Exception:
            return False

    def _explicit_save_force(self) -> bool:
        return getattr(getattr(self, "config_store", None), "load_failed_reason", None) == "corrupt"

    def _save_config_user_action(self, entries: Optional[List[SaveEntry]] = None) -> None:
        if self._explicit_save_force():
            self.config_store.save(self.config, entries, force=True)
        else:
            self.config_store.save(self.config, entries)

    def _measure_text_px(self, text: str, font_obj=None) -> int:
        s = str(text or "")
        if not s:
            return 0
        try:
            f = font_obj or self.__dict__.get("_ui_btn_font")
            if f is not None:
                return int(f.measure(s))
        except Exception:
            pass
        return len(s) * 8

    def _btn_w(self, text: str, *, min_w: int = 72, pad: int = 24, small: bool = False) -> int:
        font_obj = self.__dict__.get("_ui_btn_sm_font" if small else "_ui_btn_font")
        return max(min_w, self._measure_text_px(text, font_obj) + pad)

    def _update_adaptive_table_metrics(self) -> None:
        pf = self.__dict__.get("_pill_font")
        self._pill_w_open = max(
            ROW_PILL_W_OPEN,
            self._measure_text_px(tr("common.open"), pf) + 20,
        )
        self._pill_w_info = max(
            ROW_PILL_W_INFO,
            self._measure_text_px(tr("table.pill_info_open"), pf) + 20,
            self._measure_text_px(tr("info.copy"), pf) + 20,
            self._measure_text_px(tr("info.copied"), pf) + 20,
        )
        self._pill_w_del = max(
            ROW_PILL_W_DEL,
            self._measure_text_px(tr("common.delete"), pf) + 20,
            self._measure_text_px(tr("common.remove"), pf) + 20,
            self._measure_text_px(tr("common.ignore"), pf) + 20,
            self._measure_text_px(tr("info.close"), pf) + 20,
        )
        self._pill_group_w = max(
            ROW_PILL_GROUP_W,
            self._pill_w_open + ROW_PILL_GAP + self._pill_w_info + ROW_PILL_GAP + self._pill_w_del,
            self._measure_text_px(tr("table.collapse_group"), pf) + 22,
            self._measure_text_px(tr("table.expand_group", count=99), pf) + 22,
        )
        self._col_actions_w = max(222, self._pill_group_w + 20)

    def _apply_window_icon(self, target_win: Optional[tk.Misc] = None) -> None:
        win = target_win or self
        ico_str = str(self._app_ico_path) if (self._app_ico_path is not None and self._app_ico_path.is_file()) else ""
        try:
            if ico_str:
                win.wm_iconbitmap(default=ico_str)  # type: ignore[attr-defined]
                win.iconbitmap(ico_str)  # type: ignore[attr-defined]
        except Exception:
            pass

        if os.name == "nt" and ico_str:
            # Tk's wm_iconbitmap/wm_iconphoto cap ICON_BIG at 32x32, making Windows taskbar
            # ("barra delle app") icons blurry on scaled displays. Set native high-res HICONs
            # from our multi-resolution .ico via Win32 LoadImageW + WM_SETICON.
            try:
                user32 = ctypes.windll.user32
                user32.GetParent.argtypes = [ctypes.c_void_p]
                user32.GetParent.restype = ctypes.c_void_p
                user32.LoadImageW.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_wchar_p,
                    ctypes.c_uint,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_uint,
                ]
                user32.LoadImageW.restype = ctypes.c_void_p
                user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_void_p]
                user32.SendMessageW.restype = ctypes.c_ssize_t

                inner = int(win.winfo_id())
                hwnd = int(user32.GetParent(ctypes.c_void_p(inner)) or inner)
                handles = getattr(win, "_win32_hicons", None)
                if not handles:
                    sm_px = 16
                    try:
                        dpi = int(user32.GetDpiForWindow(ctypes.c_void_p(hwnd)) or 96)
                        sm_target = max(16, int(round(16 * dpi / 96.0)))
                        sm_px = min((16, 24, 32, 48), key=lambda c: abs(c - sm_target))
                    except Exception:
                        try:
                            sm_px = max(16, int(user32.GetSystemMetrics(49) or 16))
                        except Exception:
                            sm_px = 16

                    h_big = int(user32.LoadImageW(None, ico_str, 1, 256, 256, 0x0010) or 0)
                    if not h_big:
                        h_big = int(user32.LoadImageW(None, ico_str, 1, 128, 128, 0x0010) or 0)
                    h_sm = int(user32.LoadImageW(None, ico_str, 1, sm_px, sm_px, 0x0010) or 0)
                    if not h_sm:
                        h_sm = int(user32.LoadImageW(None, ico_str, 1, 32, 32, 0x0010) or 0)
                    handles = (h_big, h_sm)
                    setattr(win, "_win32_hicons", handles)

                h_big, h_sm = handles
                if h_big:
                    user32.SendMessageW(ctypes.c_void_p(hwnd), 0x0080, 1, ctypes.c_void_p(h_big))
                    try:
                        user32.SetClassLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
                        user32.SetClassLongPtrW.restype = ctypes.c_void_p
                        user32.SetClassLongPtrW(ctypes.c_void_p(hwnd), -14, ctypes.c_void_p(h_big))
                    except Exception:
                        pass
                if h_sm:
                    user32.SendMessageW(ctypes.c_void_p(hwnd), 0x0080, 0, ctypes.c_void_p(h_sm))
                    try:
                        user32.SetClassLongPtrW(ctypes.c_void_p(hwnd), -34, ctypes.c_void_p(h_sm))
                    except Exception:
                        pass
                return
            except Exception:
                pass

        try:
            if self._app_icon_photo is not None and self._app_icon_photo_sm is not None:
                win.wm_iconphoto(True, self._app_icon_photo, self._app_icon_photo_sm)  # type: ignore[attr-defined]
        except Exception:
            pass

    # ------------------------------------------------------------------
    # App Shell & Unified Top Navigation Bar
    # ------------------------------------------------------------------
    def _build_shell(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=0)
        self.grid_rowconfigure(1, weight=1)

        # Unified Top App Bar matching card corners & borders seamlessly
        self.app_bar = ctk.CTkFrame(
            self,
            fg_color=BG_SURFACE,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=CARD_RADIUS,
            height=52,
        )
        self.app_bar.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 0))
        self.app_bar.grid_columnconfigure(3, weight=1)
        self.app_bar.grid_propagate(False)

        # Brand emblem + title integrated cleanly inside the bar
        brand_frame = ctk.CTkFrame(self.app_bar, fg_color="transparent")
        brand_frame.grid(row=0, column=0, padx=(12, 10), pady=7, sticky="w")

        self._brand_logo_ctk = _SharpVaultLogoImage(size=(36, 36))
        ctk.CTkLabel(
            brand_frame,
            text="",
            image=self._brand_logo_ctk,
            fg_color="transparent",
            width=36,
            height=36,
        ).pack(side="left", padx=(0, 9))
        ctk.CTkLabel(
            brand_frame,
            text="GameSaveVault",
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(side="left")

        # Subtle vertical divider
        ctk.CTkFrame(
            self.app_bar,
            width=1,
            height=24,
            fg_color=BORDER_SUBTLE,
            corner_radius=0,
        ).grid(row=0, column=1, padx=(2, 10), pady=12)

        # Integrated segmented navigation buttons
        nav_strip = ctk.CTkFrame(self.app_bar, fg_color="transparent")
        nav_strip.grid(row=0, column=2, pady=8, sticky="w")

        nav_items = [
            ("backup", tr("nav.backup")),
            ("add", tr("nav.add")),
            ("restore", tr("nav.restore")),
            ("libraries", tr("nav.libraries")),
            ("settings", tr("nav.settings")),
        ]
        for key, label in nav_items:
            btn = ctk.CTkButton(
                nav_strip,
                text=label,
                height=32,
                width=0,
                corner_radius=CTRL_RADIUS,
                font=ctk.CTkFont(size=12, weight="bold"),
                fg_color="transparent",
                text_color=TEXT_SECONDARY,
                hover_color=("#E2E8F0", "#1E293B"),
                command=lambda k=key: self.show_page(k),
            )
            btn.configure(width=self._btn_w(label, min_w=76, pad=22))
            btn.pack(side="left", padx=3)
            self._nav_buttons[key] = btn

        # Discrete update notification badge (hidden until a newer GitHub Release is detected)
        self.update_badge_btn = ctk.CTkButton(
            self.app_bar,
            text="",
            height=30,
            width=0,
            corner_radius=CTRL_RADIUS,
            font=ctk.CTkFont(size=11, weight="bold"),
            fg_color=("#DCFCE7", "#14532D"),
            hover_color=("#BBF7D0", "#166534"),
            border_width=1,
            border_color=("#4ADE80", "#22C55E"),
            text_color=("#15803D", "#86EFAC"),
            command=self._open_update_release_url,
        )
        self.update_badge_btn.grid(row=0, column=4, padx=(6, 0), pady=10, sticky="e")
        self.update_badge_btn.grid_remove()

        # Compact right PC & Current Backup status pill
        self._status_pill = ctk.CTkFrame(
            self.app_bar,
            fg_color=BG_SUBROW,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=CTRL_RADIUS,
            height=30,
        )
        self._status_pill.grid(row=0, column=5, padx=(8, 12), pady=10, sticky="e")
        self.header_backup_lbl = ctk.CTkLabel(
            self._status_pill,
            text=tr("app.header_status_init", pc=get_machine_id()),
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color=TEXT_MUTED,
        )
        self.header_backup_lbl.pack(padx=10, pady=3)

        # Main page container
        self.content_container = ctk.CTkFrame(self, fg_color="transparent", corner_radius=0)
        self.content_container.grid(row=1, column=0, sticky="nsew", pady=(8, 0))
        self.content_container.grid_columnconfigure(0, weight=1)
        self.content_container.grid_rowconfigure(0, weight=1)

        self._pages["backup"] = self._build_backup_page(self.content_container)
        self._pages["add"] = self._build_add_page(self.content_container)
        self._pages["restore"] = self._build_restore_page(self.content_container)
        self._pages["libraries"] = self._build_libraries_page(self.content_container)
        self._pages["settings"] = self._build_settings_page(self.content_container)

        self.show_page("backup")
        self._refresh_sidebar_backup_status()

    def _start_update_check(self) -> None:
        """Start a silent daemon thread checking GitHub Releases for a newer version."""
        if not self._is_ui_alive():
            return
        existing = self.__dict__.get("_update_check_thread")
        if existing is not None and existing.is_alive():
            return

        def _worker() -> None:
            try:
                info = check_for_update(current_version=__version__, timeout=4.0)
                if info is not None and self._is_ui_alive():
                    self._event_queue.put(("UPDATE_AVAILABLE", info))
            except Exception:
                pass

        t = threading.Thread(target=_worker, daemon=True)
        self._update_check_thread = t
        t.start()

    def _show_update_badge(self, info: UpdateInfo) -> None:
        if not is_valid_github_release_url(info.html_url):
            return
        self._available_update = info
        btn = self.__dict__.get("update_badge_btn")
        if btn is None:
            return
        lbl = tr("app.update_available_btn", version=info.tag_name)
        btn.configure(text=lbl, width=self._btn_w(lbl, min_w=110, pad=18, small=True))
        btn.grid(row=0, column=4, padx=(6, 0), pady=10, sticky="e")

    def _open_update_release_url(self) -> None:
        info = self.__dict__.get("_available_update")
        if info is None or not is_valid_github_release_url(info.html_url):
            return
        try:
            webbrowser.open(info.html_url, new=2)
        except Exception:
            pass

    def show_page(self, key: str) -> None:
        self._close_floating_popups()
        prev_page = getattr(self, "_active_page", "")
        if prev_page == "settings" and key != "settings":
            saved_theme = normalize_theme_mode(self.config.theme_mode)
            if hasattr(self, "_set_theme_var") and self._set_theme_var.get() != saved_theme:
                self._set_theme_var.set(saved_theme)
            if ctk.get_appearance_mode().lower() != saved_theme.lower():
                self._preview_theme(saved_theme)
        self._active_page = key
        for k, frame in self._pages.items():
            if k == key:
                frame.grid(row=0, column=0, sticky="nsew")
            else:
                frame.grid_remove()

        for k, btn in self._nav_buttons.items():
            if k == key:
                btn.configure(fg_color=BTN_ACCENT_BG, text_color="#FFFFFF", hover_color=BTN_ACCENT_HOVER)
            else:
                btn.configure(fg_color="transparent", text_color=TEXT_SECONDARY, hover_color=("#E2E8F0", "#1E293B"))

        if key == "restore":
            self._refresh_restore_snapshots()
        elif key == "libraries":
            self._refresh_libraries_list()
        elif key == "settings":
            self._sync_settings_widgets()

    # ------------------------------------------------------------------
    # Page 1: Salvataggi (Main Backup View)
    # ------------------------------------------------------------------
    def _build_backup_page(self, parent: ctk.CTkFrame) -> ctk.CTkFrame:
        page = ctk.CTkFrame(parent, fg_color="transparent")
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(1, weight=1)

        # Unified Controls Panel (Summary, Destination & Filters share exact right-rail columns)
        controls = ctk.CTkFrame(
            page,
            fg_color=BG_SURFACE,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=CARD_RADIUS,
        )
        controls.grid(row=0, column=0, sticky="ew", padx=14, pady=(0, 8))
        controls.grid_columnconfigure(0, weight=0)
        controls.grid_columnconfigure(1, weight=1)
        controls.grid_columnconfigure(2, weight=0)
        controls.grid_columnconfigure(3, minsize=104, weight=0)
        controls.grid_columnconfigure(4, minsize=110, weight=0)

        # Row 0: Title + Summary | [+ Aggiungi] [Scansiona] | [Hero: Avvia Backup e Verifica]
        title_box = ctk.CTkFrame(controls, fg_color="transparent")
        title_box.grid(row=0, column=0, columnspan=2, sticky="ew", padx=(14, 8), pady=(10, 4))
        self._backup_title_lbl = ctk.CTkLabel(
            title_box,
            text=tr("backup.title"),
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color=TEXT_PRIMARY,
        )
        self._backup_title_lbl.pack(anchor="w")
        self.summary_label = ctk.CTkLabel(
            title_box,
            text=tr("backup.summary_init"),
            font=ctk.CTkFont(size=11),
            text_color=TEXT_SECONDARY,
            anchor="w",
        )
        self.summary_label.pack(anchor="w")

        self.mid_btns = ctk.CTkFrame(controls, fg_color="transparent")
        self.mid_btns.grid(row=0, column=2, padx=(0, 6), pady=(10, 4), sticky="e")

        self.sync_btn = ctk.CTkButton(
            self.mid_btns,
            text=tr("backup.sync_btn"),
            width=self._btn_w(tr("backup.sync_btn"), min_w=128, pad=22),
            height=34,
            corner_radius=CTRL_RADIUS,
            fg_color=("#E0E7FF", "#1E1B4B"),
            hover_color=("#C7D2FE", "#312E81"),
            border_width=1,
            border_color=("#818CF8", "#4338CA"),
            text_color=("#3730A3", "#C7D2FE"),
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_sync_pc_click,
        )
        self.sync_btn.pack(side="left", padx=(0, 6))

        self.add_quick_btn = ctk.CTkButton(
            self.mid_btns,
            text=tr("backup.add_quick_btn"),
            width=self._btn_w(tr("backup.add_quick_btn"), min_w=92, pad=22),
            height=34,
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_UTIL_BG,
            hover_color=BTN_UTIL_HOVER,
            border_width=1,
            border_color=BTN_UTIL_BORDER,
            text_color=BTN_UTIL_TEXT,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=lambda: self.show_page("add"),
        )
        self.add_quick_btn.pack(side="left", padx=(0, 6))

        self.scan_btn = ctk.CTkButton(
            self.mid_btns,
            text=tr("backup.scan_btn"),
            width=self._btn_w(tr("backup.scan_btn"), min_w=98, pad=22),
            height=34,
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_ACCENT_BG,
            hover_color=BTN_ACCENT_HOVER,
            text_color="#FFFFFF",
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self.start_scan,
        )
        self.scan_btn.pack(side="left")

        self.backup_btn = ctk.CTkButton(
            controls,
            text=tr("backup.start_btn"),
            width=self._btn_w(tr("backup.start_btn"), min_w=202, pad=28),
            height=34,
            corner_radius=CTRL_RADIUS,
            font=ctk.CTkFont(size=13, weight="bold"),
            fg_color=BTN_PRIMARY_BG,
            hover_color=BTN_PRIMARY_HOVER,
            text_color="#FFFFFF",
            command=self._on_backup_or_cancel,
        )
        self.backup_btn.grid(row=0, column=3, columnspan=2, padx=(4, 14), pady=(10, 4), sticky="e")

        # Pause / Resume and Cancel buttons (shown in the exact 202px slot while backup is running)
        self.pause_btn = ctk.CTkButton(
            controls,
            text=tr("backup.pause_btn"),
            width=self._btn_w(tr("backup.pause_btn"), min_w=98, pad=20),
            height=34,
            corner_radius=CTRL_RADIUS,
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color="#D97706",
            hover_color="#B45309",
            text_color="#FFFFFF",
            command=self._on_pause_or_resume_backup,
        )
        self.cancel_btn = ctk.CTkButton(
            controls,
            text=tr("backup.cancel_btn"),
            width=self._btn_w(tr("backup.cancel_btn"), min_w=98, pad=20),
            height=34,
            corner_radius=CTRL_RADIUS,
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color="#DC2626",
            hover_color="#B91C1C",
            text_color="#FFFFFF",
            command=self._on_cancel_backup_click,
        )

        # Row 1: Destination folder | [Cambia...] | [Apri]
        self.dest_title_lbl = ctk.CTkLabel(
            controls,
            text=tr("backup.dest_label"),
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=TEXT_PRIMARY,
        )
        self.dest_title_lbl.grid(row=1, column=0, padx=(14, 10), pady=5, sticky="w")

        self.dest_var = ctk.StringVar(value=self.config.destination_dir)
        ctk.CTkEntry(
            controls,
            textvariable=self.dest_var,
            state="readonly",
            height=30,
            corner_radius=CTRL_RADIUS,
            fg_color=BG_SUBROW,
            border_color=BORDER_SUBTLE,
            text_color=TEXT_SECONDARY,
        ).grid(row=1, column=1, columnspan=2, padx=(0, 6), pady=5, sticky="ew")

        self.change_dest_btn = ctk.CTkButton(
            controls,
            text=tr("backup.change_dest_btn"),
            width=self._btn_w(tr("backup.change_dest_btn"), min_w=98, pad=20),
            height=30,
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_UTIL_BG,
            hover_color=BTN_UTIL_HOVER,
            border_width=1,
            border_color=BTN_UTIL_BORDER,
            text_color=BTN_UTIL_TEXT,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._choose_destination,
        )
        self.change_dest_btn.grid(row=1, column=3, padx=(4, 3), pady=5, sticky="e")

        self.open_dest_btn = ctk.CTkButton(
            controls,
            text=tr("common.open"),
            width=self._btn_w(tr("common.open"), min_w=98, pad=20),
            height=30,
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_UTIL_BG,
            hover_color=BTN_UTIL_HOVER,
            border_width=1,
            border_color=BTN_UTIL_BORDER,
            text_color=BTN_UTIL_TEXT,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._open_destination_folder,
        )
        self.open_dest_btn.grid(row=1, column=4, padx=(3, 14), pady=5, sticky="e")

        # Row 2: Search (with matching label) | Multi-Select Filter Menu + Raggruppa | [Sel. tutti] | [Desel. tutti]
        self.search_title_lbl = ctk.CTkLabel(
            controls,
            text=tr("backup.search_label"),
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=TEXT_PRIMARY,
        )
        self.search_title_lbl.grid(row=2, column=0, padx=(14, 10), pady=(5, 11), sticky="w")

        self.search_var = ctk.StringVar()
        self.search_var.trace_add("write", lambda *_: self._schedule_filter_refresh())
        self._search_entry = ctk.CTkEntry(
            controls,
            textvariable=self.search_var,
            height=30,
            corner_radius=CTRL_RADIUS,
            placeholder_text=tr("backup.search_placeholder"),
            fg_color=BG_SUBROW,
            border_color=BORDER_SUBTLE,
            text_color=TEXT_PRIMARY,
        )
        self._search_entry.grid(row=2, column=1, padx=(0, 6), pady=(5, 11), sticky="ew")

        filter_grp = ctk.CTkFrame(controls, fg_color="transparent")
        filter_grp.grid(row=2, column=2, padx=(0, 6), pady=(5, 11), sticky="e")

        self.filter_btn = ctk.CTkButton(
            filter_grp,
            text=tr("filter.btn_all"),
            width=self._btn_w(tr("filter.btn_all"), min_w=168, pad=26),
            height=30,
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_UTIL_BG,
            hover_color=BTN_UTIL_HOVER,
            border_width=1,
            border_color=BTN_UTIL_BORDER,
            text_color=BTN_UTIL_TEXT,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._toggle_filter_menu,
        )
        self.filter_btn.pack(side="left", padx=(0, 10))

        self.group_toggle_var = ctk.BooleanVar(value=self.config.group_entries)
        self._group_cb = ctk.CTkCheckBox(
            filter_grp,
            text=tr("backup.group_checkbox"),
            variable=self.group_toggle_var,
            checkbox_width=18,
            checkbox_height=18,
            corner_radius=5,
            fg_color=BTN_ACCENT_BG,
            hover_color=BTN_ACCENT_HOVER,
            border_color=BTN_UTIL_BORDER,
            text_color=TEXT_SECONDARY,
            command=self._on_quick_group_toggle,
        )
        self._group_cb.pack(side="left")

        self.sel_all_btn = ctk.CTkButton(
            controls,
            text=tr("backup.select_all_btn"),
            width=self._btn_w(tr("backup.select_all_btn"), min_w=98, pad=20),
            height=30,
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_UTIL_BG,
            hover_color=BTN_UTIL_HOVER,
            border_width=1,
            border_color=BTN_UTIL_BORDER,
            text_color=BTN_UTIL_TEXT,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=lambda: self._bulk_select_visible(True),
        )
        self.sel_all_btn.grid(row=2, column=3, padx=(4, 3), pady=(5, 11), sticky="e")

        self.desel_all_btn = ctk.CTkButton(
            controls,
            text=tr("backup.deselect_all_btn"),
            width=self._btn_w(tr("backup.deselect_all_btn"), min_w=98, pad=20),
            height=30,
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_UTIL_BG,
            hover_color=BTN_UTIL_HOVER,
            border_width=1,
            border_color=BTN_UTIL_BORDER,
            text_color=BTN_UTIL_TEXT,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=lambda: self._bulk_select_visible(False),
        )
        self.desel_all_btn.grid(row=2, column=4, padx=(3, 14), pady=(5, 11), sticky="e")

        # Table Container with Single-Surface Tear-Free Canvas (Zero Child HWNDs!)
        list_card = ctk.CTkFrame(
            page,
            fg_color=BG_SURFACE,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=CARD_RADIUS,
        )
        list_card.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 8))
        list_card.grid_columnconfigure(0, weight=1)
        list_card.grid_rowconfigure(1, weight=1)

        is_dark = self._is_dark_mode()
        table_bg = "#162032" if is_dark else "#FFFFFF"

        # Sticky horizontally-synchronized header canvas (rounded card & draggable ⋮ splitters)
        self._header_canvas = tk.Canvas(
            list_card,
            bg=table_bg,
            height=34,
            bd=0,
            highlightthickness=0,
            xscrollincrement=1,
        )
        self._header_canvas.grid(row=0, column=0, sticky="ew", padx=(8, 0), pady=(8, 4))

        # Single-surface double-buffered table canvas (0 child HWNDs = 0 black lines on fast scroll)
        self._table_canvas = tk.Canvas(
            list_card,
            bg=table_bg,
            bd=0,
            highlightthickness=0,
            yscrollincrement=1,
            xscrollincrement=1,
        )
        self._table_canvas.grid(row=1, column=0, sticky="nsew", padx=(8, 0), pady=(0, 4))

        self._table_scrollbar = ctk.CTkScrollbar(
            list_card,
            orientation="vertical",
            command=self._table_canvas.yview,
        )
        self._table_scrollbar.grid(row=1, column=1, sticky="ns", padx=(4, 8), pady=(0, 4))

        self._table_h_scrollbar = ctk.CTkScrollbar(
            list_card,
            orientation="horizontal",
            command=self._xview_both,
        )
        self._h_scroll_visible = False

        self._table_canvas.configure(
            yscrollcommand=self._table_scrollbar.set,
            xscrollcommand=self._on_table_xscroll,
        )
        self._setup_native_table_scrolling()

        # Inline Completion Banner (hidden until backup finishes)
        self.result_banner = ctk.CTkFrame(
            page,
            fg_color=BG_CARD,
            border_width=2,
            border_color="#16A34A",
            corner_radius=CARD_RADIUS,
        )
        self.result_banner.grid_columnconfigure(0, weight=1)
        self.result_banner_lbl = ctk.CTkLabel(
            self.result_banner, text="", font=ctk.CTkFont(size=12, weight="bold"), text_color=TEXT_PRIMARY, anchor="w", justify="left"
        )
        self.result_banner_lbl.grid(row=0, column=0, padx=12, pady=8, sticky="ew")
        ctk.CTkButton(
            self.result_banner,
            text="✕",
            width=32,
            height=26,
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_UTIL_BG,
            hover_color=BTN_UTIL_HOVER,
            border_width=1,
            border_color=BTN_UTIL_BORDER,
            text_color=BTN_UTIL_TEXT,
            command=lambda: self.result_banner.grid_remove(),
        ).grid(row=0, column=1, padx=10, pady=8)

        # Bottom Status, Pre/Live ETA & Progress Strip + Aligned 202px Collapsible Log Drawer
        bottom = ctk.CTkFrame(
            page,
            fg_color=BG_SURFACE,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=CARD_RADIUS,
        )
        bottom.grid(row=3, column=0, sticky="ew", padx=14, pady=(0, 12))
        bottom.grid_columnconfigure(0, weight=1)

        status_strip = ctk.CTkFrame(bottom, fg_color="transparent")
        status_strip.grid(row=0, column=0, sticky="ew", padx=14, pady=10)
        status_strip.grid_columnconfigure(0, weight=1)
        status_strip.grid_columnconfigure(1, weight=0)

        prog_box = ctk.CTkFrame(status_strip, fg_color="transparent")
        prog_box.grid(row=0, column=0, sticky="ew", padx=(0, 12))
        prog_box.grid_columnconfigure(0, weight=1)

        prog_top = ctk.CTkFrame(prog_box, fg_color="transparent")
        prog_top.grid(row=0, column=0, sticky="ew")
        prog_top.grid_columnconfigure(0, weight=1)

        self.progress_label = ctk.CTkLabel(
            prog_top,
            text=tr("backup.ready"),
            anchor="w",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=TEXT_PRIMARY,
        )
        self.progress_label.grid(row=0, column=0, sticky="ew", padx=(0, 8))

        meta_right = ctk.CTkFrame(prog_top, fg_color="transparent")
        meta_right.grid(row=0, column=1, sticky="e")

        self.eta_pill = ctk.CTkLabel(
            meta_right,
            text=tr("backup.eta_calculating"),
            font=ctk.CTkFont(size=11, weight="bold"),
            fg_color=BG_SUBROW,
            text_color=("#0284C7", "#38BDF8"),
            corner_radius=6,
            padx=10,
            pady=2,
        )
        self.eta_pill.pack(side="left", padx=(0, 8))

        self.percent_label = ctk.CTkLabel(
            meta_right,
            text="0%",
            width=48,
            anchor="e",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=TEXT_PRIMARY,
        )
        self.percent_label.pack(side="left")

        self.progress_bar = _CleanProgressBar(prog_box, height=10, corner_radius=5, progress_color="#2563EB")
        self.progress_bar.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        self.progress_bar.set(0.0)

        log_btn_txt = tr("log.toggle_btn", count=0, arrow="▸")
        self._log_toggle_btn = ctk.CTkButton(
            status_strip,
            text=log_btn_txt,
            width=self._btn_w(log_btn_txt, min_w=202, pad=26),
            height=36,
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_UTIL_BG,
            hover_color=BTN_UTIL_HOVER,
            border_width=1,
            border_color=BTN_UTIL_BORDER,
            text_color=BTN_UTIL_TEXT,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._toggle_logs_drawer,
        )
        self._log_toggle_btn.grid(row=0, column=1, sticky="e")

        # Collapsible Diagnostics Drawer (inset 14px horizontally and 12px at bottom so parent's 12px rounded corners remain intact)
        self._log_drawer = ctk.CTkFrame(bottom, fg_color="transparent", corner_radius=0)
        self._log_drawer.grid_columnconfigure(0, weight=1)

        log_header = ctk.CTkFrame(self._log_drawer, fg_color="transparent", corner_radius=0)
        log_header.grid(row=0, column=0, sticky="ew", padx=0, pady=(2, 6))
        log_header.grid_columnconfigure(0, weight=1)

        self.log_title_label = ctk.CTkLabel(
            log_header,
            text=tr("log.title", count=0),
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        )
        self.log_title_label.grid(row=0, column=0, sticky="w")

        self._log_warn_only = False
        self.log_filter_var = ctk.StringVar(value=tr("log.filter_all"))
        self._log_filter_seg = ctk.CTkSegmentedButton(
            log_header,
            values=[tr("log.filter_all"), tr("log.filter_warnings")],
            variable=self.log_filter_var,
            selected_color="#2563EB",
            selected_hover_color="#1D4ED8",
            unselected_color=BTN_UTIL_BG,
            unselected_hover_color=BTN_UTIL_HOVER,
            text_color=BTN_UTIL_TEXT,
            command=lambda _: self._refresh_log_box(),
        )
        self._log_filter_seg.grid(row=0, column=1, padx=6)

        self._log_clear_btn = ctk.CTkButton(
            log_header,
            text=tr("log.clear_btn"),
            width=self._btn_w(tr("log.clear_btn"), min_w=72, pad=18),
            height=26,
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_UTIL_BG,
            hover_color=BTN_UTIL_HOVER,
            border_width=1,
            border_color=BTN_UTIL_BORDER,
            text_color=BTN_UTIL_TEXT,
            command=self._clear_logs,
        )
        self._log_clear_btn.grid(row=0, column=2)

        self.log_textbox = ctk.CTkTextbox(
            self._log_drawer,
            height=115,
            corner_radius=CTRL_RADIUS,
            font=ctk.CTkFont(family="Consolas", size=11),
            fg_color=BG_SUBROW,
            border_width=1,
            border_color=BORDER_SUBTLE,
            text_color=TEXT_SECONDARY,
        )
        self.log_textbox.grid(row=1, column=0, sticky="ew", padx=0, pady=0)
        self.log_textbox.configure(state="disabled")

        return page

    # ------------------------------------------------------------------
    # Page 2: Aggiungi cartella (In-App Screen)
    # ------------------------------------------------------------------
    def _build_add_page(self, parent: ctk.CTkFrame) -> ctk.CTkFrame:
        page = ctk.CTkFrame(parent, fg_color="transparent")
        page.grid_columnconfigure(0, weight=1)

        header = ctk.CTkFrame(page, fg_color=BG_SURFACE, border_width=1, border_color=BORDER_SUBTLE, corner_radius=CARD_RADIUS)
        header.grid(row=0, column=0, sticky="ew", padx=14, pady=(0, 8))
        ctk.CTkLabel(
            header,
            text=tr("add.title"),
            font=ctk.CTkFont(size=18, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w", padx=16, pady=(12, 2))
        ctk.CTkLabel(
            header,
            text=tr("add.subtitle"),
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
        ).pack(anchor="w", padx=16, pady=(0, 12))

        form = ctk.CTkFrame(page, fg_color=BG_SURFACE, border_width=1, border_color=BORDER_SUBTLE, corner_radius=CARD_RADIUS)
        form.grid(row=1, column=0, sticky="ew", padx=14, pady=0)
        form.grid_columnconfigure(1, weight=1)

        self._add_path_var = ctk.StringVar()
        self._add_name_var = ctk.StringVar()
        self._add_cat_var = ctk.StringVar(value=SourceType.CUSTOM.display_label())
        self._add_notes_var = ctk.StringVar()
        self._add_last_suggested_name: str = ""
        self._add_suppress_trace: bool = False
        self._add_validate_after_id: Optional[str] = None

        ctk.CTkLabel(form, text=tr("add.path_label"), font=ctk.CTkFont(weight="bold"), text_color=TEXT_PRIMARY).grid(
            row=0, column=0, padx=16, pady=(16, 8), sticky="w"
        )
        ctk.CTkEntry(
            form,
            textvariable=self._add_path_var,
            placeholder_text=tr("add.path_placeholder"),
            corner_radius=CTRL_RADIUS,
            fg_color=BG_SUBROW,
            border_color=BORDER_SUBTLE,
        ).grid(
            row=0, column=1, padx=6, pady=(16, 8), sticky="ew"
        )

        def _maybe_prefill_name(raw_p: str) -> None:
            cur_name = self._add_name_var.get().strip()
            if cur_name and cur_name != self._add_last_suggested_name:
                return
            suggested = ""
            cleaned = (raw_p or "").strip()
            if cleaned and cleaned not in {".", ".."}:
                try:
                    suggested = self._suggest_game_name_from_path(Path(os.path.normpath(cleaned)))
                except Exception:
                    suggested = ""
            self._add_last_suggested_name = suggested
            self._add_suppress_trace = True
            try:
                self._add_name_var.set(suggested)
            finally:
                self._add_suppress_trace = False

        def browse_add() -> None:
            chosen = filedialog.askdirectory(title=tr("add.browse_title"))
            if chosen:
                norm_chosen = os.path.normpath(chosen)
                self._add_suppress_trace = True
                try:
                    self._add_path_var.set(norm_chosen)
                finally:
                    self._add_suppress_trace = False
                _maybe_prefill_name(norm_chosen)
                _run_live_validation()

        ctk.CTkButton(
            form,
            text=tr("common.browse"),
            width=self._btn_w(tr("common.browse"), min_w=105, pad=22),
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_UTIL_BG,
            hover_color=BTN_UTIL_HOVER,
            border_width=1,
            border_color=BTN_UTIL_BORDER,
            text_color=BTN_UTIL_TEXT,
            command=browse_add,
        ).grid(row=0, column=2, padx=(6, 16), pady=(16, 8))

        ctk.CTkLabel(form, text=tr("add.name_label"), font=ctk.CTkFont(weight="bold"), text_color=TEXT_PRIMARY).grid(
            row=1, column=0, padx=16, pady=8, sticky="w"
        )
        ctk.CTkEntry(
            form,
            textvariable=self._add_name_var,
            placeholder_text=tr("add.name_placeholder"),
            corner_radius=CTRL_RADIUS,
            fg_color=BG_SUBROW,
            border_color=BORDER_SUBTLE,
        ).grid(
            row=1, column=1, columnspan=2, padx=(6, 16), pady=8, sticky="ew"
        )

        ctk.CTkLabel(form, text=tr("add.category_label"), font=ctk.CTkFont(weight="bold"), text_color=TEXT_PRIMARY).grid(
            row=2, column=0, padx=16, pady=8, sticky="w"
        )
        self._add_cat_select = _ThemedSelect(
            form,
            root_window=self,
            variable=self._add_cat_var,
            values=[
                SourceType.CUSTOM.display_label(),
                SourceType.OFFICIAL.display_label(),
                SourceType.EMULATOR.display_label(),
                SourceType.GAME_DIR.display_label(),
                SourceType.SYSTEM.display_label(),
            ],
            width=240,
            height=34,
        )
        self._add_cat_select.grid(row=2, column=1, padx=6, pady=8, sticky="w")

        ctk.CTkLabel(form, text=tr("add.notes_label"), font=ctk.CTkFont(weight="bold"), text_color=TEXT_PRIMARY).grid(
            row=3, column=0, padx=16, pady=8, sticky="w"
        )
        ctk.CTkEntry(form, textvariable=self._add_notes_var, corner_radius=CTRL_RADIUS, fg_color=BG_SUBROW, border_color=BORDER_SUBTLE).grid(
            row=3, column=1, columnspan=2, padx=(6, 16), pady=8, sticky="ew"
        )

        self._add_feedback_lbl = ctk.CTkLabel(
            form, text="", font=ctk.CTkFont(size=12, weight="bold"), anchor="w", wraplength=760
        )
        self._add_feedback_lbl.grid(row=4, column=0, columnspan=3, padx=16, pady=(4, 8), sticky="ew")

        btns = ctk.CTkFrame(form, fg_color="transparent")
        btns.grid(row=5, column=0, columnspan=3, padx=16, pady=(6, 18), sticky="e")

        def save_custom() -> None:
            if self._is_busy:
                self._add_feedback_lbl.configure(text=tr("add.busy_wait"), text_color="#FB923C")
                return
            ok, raw_path, name, err_msg = self._validate_custom_entry_input(
                self._add_path_var.get(),
                self._add_name_var.get(),
                backup_dest=self.config.destination_dir,
                existing_entries=self.entries,
                ignored_config_entries=self.config.entries,
            )
            if not ok:
                self._add_feedback_lbl.configure(text=err_msg, text_color="#F87171")
                return

            eid = make_entry_id(Path(raw_path))
            cur_dir = Path(self.config.destination_dir) / "Corrente"
            cur_manifest = load_manifest_if_exists(cur_dir)
            matched_mitem: Optional[dict] = None
            raw_exact = set(_exact_match_keys(raw_path, self.config.game_library_roots))
            raw_cross = set(_cross_pc_match_keys(raw_path, self.config.game_library_roots))

            if cur_manifest and isinstance(cur_manifest.get("entries"), list):
                # Pass 1: exact same path/account match
                for mitem in cur_manifest["entries"]:
                    if not isinstance(mitem, dict) or not mitem.get("entry_id"):
                        continue
                    mid = str(mitem["entry_id"])
                    existing_mid = self._entries_by_id.get(mid)
                    if existing_mid is not None and existing_mid.exists:
                        continue
                    msrc = str(mitem.get("source_path") or "")
                    mexact = set(_exact_match_keys(msrc, self.config.game_library_roots))
                    if raw_exact & mexact:
                        eid = mid
                        matched_mitem = mitem
                        break
                # Pass 2: cross-PC portable match guarded against distinct local accounts
                if matched_mitem is None:
                    for mitem in cur_manifest["entries"]:
                        if not isinstance(mitem, dict) or not mitem.get("entry_id"):
                            continue
                        mid = str(mitem["entry_id"])
                        existing_mid = self._entries_by_id.get(mid)
                        if existing_mid is not None and existing_mid.exists:
                            continue
                        msrc = str(mitem.get("source_path") or "")
                        if has_distinct_local_account_conflict(
                            raw_path,
                            msrc,
                            self.config.game_library_roots,
                            manifest_source_type=str(mitem.get("source_type") or ""),
                            manifest_is_custom=bool(mitem.get("is_custom", False)),
                        ):
                            continue
                        mcross = set(_cross_pc_match_keys(msrc, self.config.game_library_roots))
                        if raw_cross & mcross:
                            eid = mid
                            matched_mitem = mitem
                            break

            # Also reconcile against any in-memory ARCHIVED_ONLY placeholder
            replaced_arch: Optional[SaveEntry] = None
            cand_arch = self._entries_by_id.get(eid)
            if cand_arch is not None and (cand_arch.status == EntryStatus.ARCHIVED_ONLY or (not cand_arch.exists and cand_arch.in_current_backup)):
                replaced_arch = cand_arch
            elif matched_mitem is None:
                for existing in self.entries:
                    if not (existing.status == EntryStatus.ARCHIVED_ONLY or (not existing.exists and existing.in_current_backup)):
                        continue
                    if not existing.source_path:
                        continue
                    ex_exact = set(_exact_match_keys(existing.source_path, self.config.game_library_roots))
                    if raw_exact & ex_exact:
                        eid = existing.entry_id
                        replaced_arch = existing
                        break
                    if not has_distinct_local_account_conflict(
                        raw_path,
                        existing.source_path,
                        self.config.game_library_roots,
                        manifest_source_type=existing.source_type.value,
                        manifest_is_custom=existing.is_custom,
                    ):
                        ex_cross = set(_cross_pc_match_keys(existing.source_path, self.config.game_library_roots))
                        if raw_cross & ex_cross:
                            eid = existing.entry_id
                            replaced_arch = existing
                            break

            resolved_appid: Optional[str] = None
            if matched_mitem and matched_mitem.get("appid"):
                resolved_appid = str(matched_mitem["appid"])
            elif replaced_arch is not None and replaced_arch.appid:
                resolved_appid = replaced_arch.appid
            _, canon_appid = resolve_canonical_game_info(name, resolved_appid)
            resolved_appid = resolved_appid or canon_appid

            new_entry = SaveEntry(
                entry_id=eid,
                name=name,
                source_path=raw_path,
                source_type=SourceType.from_any(self._add_cat_var.get(), default=SourceType.CUSTOM),
                root_label="Personalizzato",
                selected=True,
                is_custom=True,
                ignored=False,
                appid=resolved_appid,
                notes=self._add_notes_var.get().strip(),
            )
            analyze_entries(
                [new_entry],
                self.config.heavy_warning_mb,
                current_manifest=cur_manifest,
                game_library_roots=self.config.game_library_roots,
                snapshot_dir=cur_dir,
                sync_baselines=self.config.sync_baselines,
            )
            if replaced_arch is not None:
                self.entries = [e for e in self.entries if e.entry_id != replaced_arch.entry_id]
            else:
                self.entries = [e for e in self.entries if e.entry_id != eid]
            self.entries.insert(0, new_entry)
            self._entries_by_id[eid] = new_entry
            self._render_rows()
            self._save_config_user_action(self.entries)
            self._update_summary()
            self._emit_log("INFO", tr("log.custom_added", name=name, path=raw_path))

            if self.config.download_icons:
                def _fetch_custom_icon(game_title: str = name, appid_val: Optional[str] = new_entry.appid) -> None:
                    try:
                        if self.icon_manager.fetch_game_icon_online(game_title, appid_val):
                            self._event_queue.put(("ICON_UPDATED", appid_val or game_title))
                    except Exception:
                        pass

                threading.Thread(target=_fetch_custom_icon, daemon=True).start()

            self._add_suppress_trace = True
            try:
                self._add_path_var.set("")
                self._add_name_var.set("")
                self._add_notes_var.set("")
                self._add_last_suggested_name = ""
            finally:
                self._add_suppress_trace = False
            self._add_feedback_lbl.configure(text="", text_color=TEXT_PRIMARY)
            _set_add_btn_enabled(False)
            self.show_page("backup")
            self._show_result_banner(
                tr("add.added_banner", name=name),
                border_color="#22C55E",
            )

        add_btn = ctk.CTkButton(
            btns,
            text=tr("add.submit_btn"),
            width=self._btn_w(tr("add.submit_btn"), min_w=156, pad=28),
            height=36,
            corner_radius=CTRL_RADIUS,
            font=ctk.CTkFont(size=13, weight="bold"),
            fg_color=("#E2E8F0", "#1E293B"),
            hover_color=BTN_PRIMARY_HOVER,
            text_color=("#94A3B8", "#64748B"),
            state="disabled",
            command=save_custom,
        )
        add_btn.pack(side="right", padx=(6, 0))

        def _set_add_btn_enabled(enabled: bool) -> None:
            if enabled:
                add_btn.configure(
                    state="normal",
                    fg_color=BTN_PRIMARY_BG,
                    hover_color=BTN_PRIMARY_HOVER,
                    text_color="#FFFFFF",
                )
            else:
                add_btn.configure(
                    state="disabled",
                    fg_color=("#E2E8F0", "#1E293B"),
                    text_color=("#94A3B8", "#64748B"),
                )

        def _run_live_validation() -> None:
            self._add_validate_after_id = None
            raw_p = self._add_path_var.get()
            raw_n = self._add_name_var.get()
            if not raw_p.strip() and not raw_n.strip():
                self._add_feedback_lbl.configure(text="", text_color=TEXT_MUTED)
                _set_add_btn_enabled(False)
                return
            ok, _norm_p, _res_n, msg = self._validate_custom_entry_input(
                raw_p,
                raw_n,
                backup_dest=self.config.destination_dir,
                existing_entries=self.entries,
                ignored_config_entries=self.config.entries,
            )
            if ok:
                self._add_feedback_lbl.configure(
                    text=tr("add.valid_ready", name=_res_n),
                    text_color=("#15803D", "#4ADE80"),
                )
                _set_add_btn_enabled(True)
            else:
                is_need_name = msg == tr("add.err_name_required")
                self._add_feedback_lbl.configure(
                    text=msg,
                    text_color=("#B45309", "#FBBF24") if is_need_name else ("#DC2626", "#F87171"),
                )
                _set_add_btn_enabled(False)

        def _schedule_live_validation() -> None:
            if self._add_validate_after_id is not None:
                try:
                    self.after_cancel(self._add_validate_after_id)
                except Exception:
                    pass
                self._add_validate_after_id = None
            _run_live_validation()

        def _on_path_changed(*_) -> None:
            if self._add_suppress_trace:
                return
            _maybe_prefill_name(self._add_path_var.get())
            _schedule_live_validation()

        def _on_name_changed(*_) -> None:
            if self._add_suppress_trace:
                return
            _schedule_live_validation()

        self._add_path_var.trace_add("write", _on_path_changed)
        self._add_name_var.trace_add("write", _on_name_changed)
        _run_live_validation()

        return page

    @staticmethod
    def _is_system_drive_root(folder: Path) -> bool:
        """Return True only when `folder` is the OS system drive root (e.g. C:\\)."""
        try:
            resolved = folder.resolve()
        except OSError:
            resolved = Path(os.path.abspath(str(folder)))
        if resolved.parent != resolved:
            return False
        if os.name == "nt":
            sys_drive = (os.environ.get("SystemDrive") or "").strip().rstrip("\\/").upper()
            if not sys_drive:
                win_dir = (os.environ.get("WINDIR") or "").strip()
                if win_dir:
                    sys_drive = Path(win_dir).drive.upper()
            if not sys_drive:
                sys_drive = "C:"
            cand_drive = (resolved.drive or "").strip().rstrip("\\/").upper()
            return bool(sys_drive and cand_drive == sys_drive)
        return str(resolved) == "/"

    @staticmethod
    def _suggest_game_name_from_path(folder: Path) -> str:
        """Suggest a clean game/app name walking upward past generic save folders; blank on drive roots."""
        if folder.parent == folder:
            return ""
        generic_names = {
            "saved", "save", "saves", "savegames", "savegame", "savedata", "save_data",
            "savedgames", "saved_games", "profiles", "profile", "userdata", "user", "users",
            "remote", "slots", "slot", "config", "configs", "settings", "local", "roaming",
            "locallow", "appdata", "documents", "my games", "win64", "win32", "shipping",
            "binaries", "steam", "default", "backup", "backups", "data", "files", "pc",
            "common", "public", "program files", "program files (x86)", "programdata",
        }
        cur = folder
        for _ in range(5):
            if cur.parent == cur:
                break
            part = cur.name.strip()
            low = part.lower()
            is_numeric_id = low.isdigit() and len(low) >= 5
            if part and low not in generic_names and not is_numeric_id:
                return part
            cur = cur.parent
        # Only fall back to leaf folder if it wasn't empty or a drive root
        return folder.name.strip() if folder.parent != folder else ""

    @staticmethod
    def _dir_has_any_file(folder: Path) -> bool:
        skip_system_dirs = {"$recycle.bin", "system volume information"}
        stack = [folder]
        visited_dirs = 0
        while stack and visited_dirs < 8000:
            cur = stack.pop()
            visited_dirs += 1
            try:
                with os.scandir(cur) as it:
                    for de in it:
                        if is_reparse_or_link(de):
                            continue
                        if is_disk_system_junk(de.name) or is_ignored_temp_or_safety_dir(de.name):
                            continue
                        if de.is_file(follow_symlinks=False):
                            return True
                        if de.is_dir(follow_symlinks=False):
                            if de.name.lower() in skip_system_dirs:
                                continue
                            stack.append(Path(de.path))
            except OSError:
                continue
        return False

    @staticmethod
    def _validate_custom_entry_input(
        raw_path_text: str,
        name_text: str,
        backup_dest: Optional[str] = None,
        existing_entries: Optional[List[SaveEntry]] = None,
        ignored_config_entries: Optional[Dict[str, dict]] = None,
    ) -> Tuple[bool, str, str, str]:
        raw_stripped = (raw_path_text or "").strip()
        if not raw_stripped:
            return False, "", "", tr("add.err_empty_path")
        if raw_stripped in {".", ".."}:
            return False, "", "", tr("add.err_dot_path")
        norm_path = os.path.normpath(raw_stripped)
        folder = Path(norm_path)
        if not folder.is_absolute():
            return False, "", "", tr("add.err_relative_path")
        if GameSaveBackupApp._is_system_drive_root(folder):
            return False, "", "", tr("add.err_sysroot")
        if not _safe_is_dir(folder):
            return False, "", "", tr("add.err_not_dir")

        if backup_dest and str(backup_dest).strip():
            try:
                res_folder = folder.resolve()
                res_dest = Path(os.path.normpath(backup_dest.strip())).resolve()
                if res_folder == res_dest or res_dest in res_folder.parents or res_folder in res_dest.parents:
                    return False, "", "", tr("add.err_backup_dest")
            except OSError:
                pass

        norm_key = normalize_path_key(norm_path)
        if existing_entries:
            try:
                res_folder_ex: Optional[Path] = folder.resolve()
            except OSError:
                res_folder_ex = None
            for existing in existing_entries:
                if existing.ignored:
                    continue
                if existing.status == EntryStatus.ARCHIVED_ONLY or (not existing.exists and existing.in_current_backup):
                    continue
                if not existing.source_path:
                    continue
                if normalize_path_key(existing.source_path) == norm_key:
                    return False, "", "", tr("add.err_duplicate", name=existing.name)
                if res_folder_ex is not None and not existing.source_path.strip().startswith("%"):
                    try:
                        res_ex = Path(os.path.normpath(existing.source_path)).resolve()
                        if res_folder_ex == res_ex or res_ex in res_folder_ex.parents or res_folder_ex in res_ex.parents:
                            return False, "", "", tr("add.err_overlap", name=existing.name)
                    except OSError:
                        pass

        if ignored_config_entries:
            for cid, d in ignored_config_entries.items():
                if not isinstance(d, dict) or not d.get("ignored"):
                    continue
                raw_ign = str(d.get("source_path") or "").strip()
                if not raw_ign:
                    continue
                dec_ign = decode_portable_path(raw_ign)
                if dec_ign and normalize_path_key(dec_ign) == norm_key:
                    return False, "", "", tr("add.err_ignored_exact", name=str(d.get("name") or cid))

        resolved_name = (name_text or "").strip()
        if not resolved_name:
            return False, "", "", tr("add.err_name_required")

        if not GameSaveBackupApp._dir_has_any_file(folder):
            return False, "", "", tr("add.err_empty_folder")
        return True, norm_path, resolved_name, ""

    # ------------------------------------------------------------------
    # Page 3: Ripristina (In-App Screen)
    # ------------------------------------------------------------------
    def _build_restore_page(self, parent: ctk.CTkFrame) -> ctk.CTkFrame:
        page = ctk.CTkFrame(parent, fg_color="transparent")
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(2, weight=1)

        top = ctk.CTkFrame(page, fg_color=BG_SURFACE, border_width=1, border_color=BORDER_SUBTLE, corner_radius=CARD_RADIUS)
        top.grid(row=0, column=0, sticky="ew", padx=14, pady=(0, 8))
        top.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            top, text=tr("restore.title"), font=ctk.CTkFont(size=18, weight="bold"), text_color=TEXT_PRIMARY
        ).grid(row=0, column=0, columnspan=3, padx=14, pady=(12, 4), sticky="w")

        ctk.CTkLabel(top, text=tr("restore.snapshot_label"), font=ctk.CTkFont(weight="bold"), text_color=TEXT_SECONDARY).grid(
            row=1, column=0, padx=(14, 8), pady=(4, 12), sticky="w"
        )
        self._restore_snap_var = ctk.StringVar(value="")
        self._restore_snap_menu = _ThemedSelect(
            top,
            root_window=self,
            variable=self._restore_snap_var,
            values=[tr("restore.no_snapshot")],
            command=lambda _: self._populate_restore_items(),
            height=34,
        )
        self._restore_snap_menu.grid(row=1, column=1, padx=4, pady=(4, 12), sticky="ew")
        ctk.CTkButton(
            top,
            text=tr("restore.refresh_btn"),
            width=self._btn_w(tr("restore.refresh_btn"), min_w=95, pad=22),
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_ACCENT_BG,
            hover_color=BTN_ACCENT_HOVER,
            command=self._refresh_restore_snapshots,
        ).grid(row=1, column=2, padx=(6, 14), pady=(4, 12))

        # Target options & search
        opts = ctk.CTkFrame(page, fg_color=BG_SURFACE, border_width=1, border_color=BORDER_SUBTLE, corner_radius=CARD_RADIUS)
        opts.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 8))
        opts.grid_columnconfigure(2, weight=1)

        self._restore_target_mode = ctk.StringVar(value="original")
        self._restore_custom_dir = ctk.StringVar()
        self._restore_safety_var = ctk.BooleanVar(value=True)
        self._restore_search_var = ctk.StringVar()
        self._restore_search_var.trace_add("write", lambda *_: self._populate_restore_items())

        ctk.CTkRadioButton(
            opts,
            text=tr("restore.mode_original"),
            variable=self._restore_target_mode,
            value="original",
            fg_color=BTN_ACCENT_BG,
            hover_color=BTN_ACCENT_HOVER,
            text_color=TEXT_PRIMARY,
        ).grid(row=0, column=0, columnspan=4, padx=14, pady=(10, 4), sticky="w")

        ctk.CTkRadioButton(
            opts,
            text=tr("restore.mode_custom"),
            variable=self._restore_target_mode,
            value="custom",
            fg_color=BTN_ACCENT_BG,
            hover_color=BTN_ACCENT_HOVER,
            text_color=TEXT_PRIMARY,
        ).grid(row=1, column=0, padx=(14, 6), pady=4, sticky="w")
        ctk.CTkEntry(opts, textvariable=self._restore_custom_dir, corner_radius=CTRL_RADIUS, fg_color=BG_SUBROW, border_color=BORDER_SUBTLE).grid(
            row=1, column=1, columnspan=2, padx=4, pady=4, sticky="ew"
        )

        def browse_rest() -> None:
            chosen = filedialog.askdirectory(title=tr("restore.browse_title"))
            if chosen:
                self._restore_custom_dir.set(os.path.normpath(chosen))
                self._restore_target_mode.set("custom")

        ctk.CTkButton(
            opts,
            text=tr("common.browse"),
            width=self._btn_w(tr("common.browse"), min_w=90, pad=22),
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_UTIL_BG,
            hover_color=BTN_UTIL_HOVER,
            border_width=1,
            border_color=BTN_UTIL_BORDER,
            text_color=BTN_UTIL_TEXT,
            command=browse_rest,
        ).grid(row=1, column=3, padx=(4, 14), pady=4)

        ctk.CTkCheckBox(
            opts,
            text=tr("restore.safety_cb"),
            variable=self._restore_safety_var,
            fg_color=BTN_ACCENT_BG,
            hover_color=BTN_ACCENT_HOVER,
            text_color=TEXT_SECONDARY,
        ).grid(row=2, column=0, columnspan=4, padx=14, pady=(4, 8), sticky="w")

        search_row = ctk.CTkFrame(opts, fg_color="transparent")
        search_row.grid(row=3, column=0, columnspan=4, sticky="ew", padx=14, pady=(0, 10))
        search_row.grid_columnconfigure(0, weight=1)
        ctk.CTkEntry(
            search_row,
            textvariable=self._restore_search_var,
            corner_radius=CTRL_RADIUS,
            placeholder_text=tr("restore.search_placeholder"),
            fg_color=BG_SUBROW,
            border_color=BORDER_SUBTLE,
        ).grid(row=0, column=0, sticky="ew", padx=(0, 8))
        ctk.CTkButton(
            search_row,
            text=tr("backup.select_all_btn"),
            width=self._btn_w(tr("backup.select_all_btn"), min_w=92, pad=20),
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_UTIL_BG,
            hover_color=BTN_UTIL_HOVER,
            border_width=1,
            border_color=BTN_UTIL_BORDER,
            text_color=BTN_UTIL_TEXT,
            command=lambda: self._bulk_restore_select(True),
        ).grid(row=0, column=1, padx=3)
        ctk.CTkButton(
            search_row,
            text=tr("backup.deselect_all_btn"),
            width=self._btn_w(tr("backup.deselect_all_btn"), min_w=92, pad=20),
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_UTIL_BG,
            hover_color=BTN_UTIL_HOVER,
            border_width=1,
            border_color=BTN_UTIL_BORDER,
            text_color=BTN_UTIL_TEXT,
            command=lambda: self._bulk_restore_select(False),
        ).grid(row=0, column=2, padx=3)

        self._restore_scroll = ctk.CTkScrollableFrame(page, fg_color=BG_SURFACE, border_width=1, border_color=BORDER_SUBTLE, corner_radius=CARD_RADIUS)
        self._restore_scroll.grid(row=2, column=0, sticky="nsew", padx=14, pady=(0, 8))
        self._restore_scroll.grid_columnconfigure(0, weight=1)
        self._optimize_scrollable_frame(self._restore_scroll)

        bottom = ctk.CTkFrame(page, fg_color=BG_SURFACE, border_width=1, border_color=BORDER_SUBTLE, corner_radius=CARD_RADIUS)
        bottom.grid(row=3, column=0, sticky="ew", padx=14, pady=(0, 12))
        bottom.grid_columnconfigure(0, weight=1)

        self._restore_running = False
        self._restore_start_ts = 0.0

        prog_box = ctk.CTkFrame(bottom, fg_color="transparent")
        prog_box.grid(row=0, column=0, sticky="ew", padx=(14, 12), pady=(10, 6))
        prog_box.grid_columnconfigure(0, weight=1)

        prog_top = ctk.CTkFrame(prog_box, fg_color="transparent")
        prog_top.grid(row=0, column=0, sticky="ew")
        prog_top.grid_columnconfigure(0, weight=1)

        self._restore_status_lbl = ctk.CTkLabel(
            prog_top,
            text=tr("restore.status_idle"),
            anchor="w",
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(weight="bold"),
        )
        self._restore_status_lbl.grid(row=0, column=0, sticky="ew", padx=(0, 8))

        meta_right = ctk.CTkFrame(prog_top, fg_color="transparent")
        meta_right.grid(row=0, column=1, sticky="e")

        self._restore_eta_pill = ctk.CTkLabel(
            meta_right,
            text=tr("restore.eta_ready"),
            corner_radius=8,
            fg_color=("#E2E8F0", "#1E293B"),
            text_color=("#475569", "#94A3B8"),
            font=ctk.CTkFont(size=11, weight="bold"),
            padx=10,
            pady=3,
        )
        self._restore_eta_pill.pack(side="left", padx=(0, 8))

        self._restore_percent_lbl = ctk.CTkLabel(
            meta_right,
            text="0%",
            width=48,
            anchor="e",
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=13, weight="bold"),
        )
        self._restore_percent_lbl.pack(side="left")

        self._restore_prog_bar = _CleanProgressBar(
            prog_box, height=10, corner_radius=5, progress_color="#2563EB"
        )
        self._restore_prog_bar.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        self._restore_prog_bar.set(0.0)

        self._restore_go_btn = ctk.CTkButton(
            bottom,
            text=tr("restore.start_btn"),
            height=38,
            width=self._btn_w(tr("restore.start_btn"), min_w=240, pad=28),
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_PRIMARY_BG,
            hover_color=BTN_PRIMARY_HOVER,
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self._run_restore_in_app,
        )
        self._restore_go_btn.grid(row=0, column=1, padx=(0, 14), pady=(10, 6), sticky="e")

        self._restore_report_box = ctk.CTkTextbox(
            bottom, height=90, corner_radius=CTRL_RADIUS, font=ctk.CTkFont(family="Consolas", size=11), fg_color=BG_SUBROW, border_width=1, border_color=BORDER_SUBTLE
        )
        self._restore_report_box.grid(row=1, column=0, columnspan=2, padx=14, pady=(2, 12), sticky="ew")
        self._restore_report_box.configure(state="disabled")

        self._restore_snapshots_map: Dict[str, SnapshotInfo] = {}
        self._restore_check_vars: Dict[str, ctk.BooleanVar] = {}
        self._restore_selected_keys: Set[str] = set()
        self._restore_last_snap_label: str = ""
        return page

    def _update_restore_go_button_label(self) -> None:
        if not hasattr(self, "_restore_go_btn"):
            return
        cnt = len(self._restore_selected_keys)
        lbl = tr("restore.start_btn_count", count=cnt) if cnt > 0 else tr("restore.start_btn")
        self._restore_go_btn.configure(text=lbl, width=self._btn_w(lbl, min_w=240, pad=28))

    def _reset_restore_progress_ui(self) -> None:
        if getattr(self, "_restore_running", False):
            return
        self._restore_prog_bar.set(0.0)
        self._restore_percent_lbl.configure(text="0%")
        self._restore_eta_pill.configure(
            text=tr("restore.eta_ready"),
            fg_color=("#E2E8F0", "#1E293B"),
            text_color=("#475569", "#94A3B8"),
        )
        self._restore_status_lbl.configure(
            text=tr("restore.status_idle"),
            text_color=TEXT_PRIMARY,
        )

    @staticmethod
    def _restore_item_key(item: dict) -> str:
        return str(item.get("entry_id") or item.get("zip_rel_path") or item.get("name") or "")

    def _refresh_restore_snapshots(self) -> None:
        snapshots = list_available_snapshots(Path(self.config.destination_dir))
        self._restore_snapshots_map.clear()
        if not snapshots:
            self._restore_selected_keys.clear()
            self._restore_last_snap_label = ""
            no_snap = tr("restore.no_snapshot")
            self._restore_snap_menu.configure(values=[no_snap])
            self._restore_snap_var.set(no_snap)
            self._populate_restore_items()
            return
        labels = []
        for s in snapshots:
            lbl = tr(
                "restore.snapshot_item",
                slot=s.slot_name,
                ts=s.timestamp,
                count=len(s.entries),
                size=format_bytes(s.total_compressed_bytes),
            )
            self._restore_snapshots_map[lbl] = s
            labels.append(lbl)
        self._restore_snap_menu.configure(values=labels)
        if self._restore_snap_var.get() not in self._restore_snapshots_map:
            self._restore_snap_var.set(labels[0])
        self._populate_restore_items()

    def _populate_restore_items(self) -> None:
        self._reset_restore_progress_ui()
        cur_snap_lbl = self._restore_snap_var.get()
        if cur_snap_lbl != self._restore_last_snap_label:
            self._restore_selected_keys.clear()
            self._restore_last_snap_label = cur_snap_lbl

        for c in self._restore_scroll.winfo_children():
            c.destroy()
        self._restore_check_vars.clear()
        snap = self._restore_snapshots_map.get(cur_snap_lbl)
        if snap is None:
            ctk.CTkLabel(
                self._restore_scroll,
                text=tr("restore.empty_dest", dest=self.config.destination_dir),
                text_color=TEXT_MUTED,
            ).grid(row=0, column=0, pady=30)
            self._update_restore_go_button_label()
            return

        q = self._restore_search_var.get().strip().lower()
        items = sorted(snap.entries, key=lambda x: str(x.get("name", "")).lower())
        shown = 0
        for item in items:
            name = str(item.get("name", ""))
            raw_src = str(item.get("source_path", ""))
            decoded_src = decode_portable_path(raw_src, game_library_roots=self.config.game_library_roots)
            if q and q not in name.lower() and q not in decoded_src.lower():
                continue
            eid = self._restore_item_key(item)
            v = ctk.BooleanVar(value=(eid in self._restore_selected_keys))
            self._restore_check_vars[eid] = v

            def _on_cb_toggle(k: str = eid, var: ctk.BooleanVar = v) -> None:
                if var.get():
                    self._restore_selected_keys.add(k)
                else:
                    self._restore_selected_keys.discard(k)
                self._update_restore_go_button_label()

            rf = ctk.CTkFrame(self._restore_scroll, fg_color=BG_CARD, border_width=1, border_color=BORDER_SUBTLE, corner_radius=CTRL_RADIUS)
            rf.grid(row=shown, column=0, sticky="ew", padx=4, pady=3)
            rf.grid_columnconfigure(2, weight=1)

            ctk.CTkCheckBox(
                rf,
                text="",
                width=26,
                checkbox_width=18,
                checkbox_height=18,
                corner_radius=5,
                fg_color=BTN_ACCENT_BG,
                hover_color=BTN_ACCENT_HOVER,
                variable=v,
                command=_on_cb_toggle,
            ).grid(row=0, column=0, padx=(10, 4), pady=7)
            ctk.CTkLabel(rf, text=name, width=210, anchor="w", font=ctk.CTkFont(weight="bold"), text_color=TEXT_PRIMARY).grid(
                row=0, column=1, padx=4, sticky="w"
            )
            ctk.CTkLabel(
                rf,
                text=decoded_src,
                anchor="w",
                text_color=TEXT_SECONDARY,
                font=ctk.CTkFont(size=11),
            ).grid(row=0, column=2, padx=6, sticky="ew")
            ctk.CTkLabel(
                rf,
                text=tr("restore.item_meta", count=item.get("verified_count", 0), size=format_bytes(item.get("uncompressed_bytes"))),
                width=140,
                anchor="e",
                text_color=TEXT_MUTED,
                font=ctk.CTkFont(size=11),
            ).grid(row=0, column=3, padx=10, sticky="e")
            shown += 1
        self._update_restore_go_button_label()

    def _bulk_restore_select(self, select: bool) -> None:
        if not select:
            self._restore_selected_keys.clear()
        for k, v in self._restore_check_vars.items():
            v.set(select)
            if select:
                self._restore_selected_keys.add(k)
            else:
                self._restore_selected_keys.discard(k)
        self._update_restore_go_button_label()

    def _run_restore_in_app(self) -> None:
        if self._is_busy or getattr(self, "_restore_running", False):
            self._restore_status_lbl.configure(
                text=tr("restore.err_busy"), text_color="#FBBF24"
            )
            return
        snap = self._restore_snapshots_map.get(self._restore_snap_var.get())
        if snap is None:
            return
        for k, v in self._restore_check_vars.items():
            if v.get():
                self._restore_selected_keys.add(k)
            else:
                self._restore_selected_keys.discard(k)
        self._update_restore_go_button_label()
        chosen = [item for item in snap.entries if self._restore_item_key(item) in self._restore_selected_keys]
        if not chosen:
            self._restore_status_lbl.configure(text=tr("restore.err_no_selection"), text_color="#FBBF24")
            return

        custom_root: Optional[Path] = None
        if self._restore_target_mode.get() == "custom":
            raw = self._restore_custom_dir.get().strip()
            if not raw:
                self._restore_status_lbl.configure(text=tr("restore.err_no_custom_dir"), text_color="#F87171")
                return
            custom_root = Path(os.path.normpath(raw))
            ok_root, err_root = _validate_custom_restore_root(custom_root, Path(self.config.destination_dir))
            if not ok_root:
                self._restore_status_lbl.configure(text=err_root, text_color="#F87171")
                return

        if not self._ask_in_app_confirm(
            tr("restore.confirm_title"),
            tr("restore.confirm_msg", count=len(chosen), slot=snap.slot_name, ts=snap.timestamp),
            confirm_text=tr("restore.confirm_btn"),
            cancel_text=tr("common.cancel"),
            accent_color="#3B82F6",
            icon_char="↺",
        ):
            return
        if not self._is_ui_alive() or self._is_busy or getattr(self, "_restore_running", False):
            if self._is_ui_alive():
                self._restore_status_lbl.configure(
                    text=tr("restore.err_busy"), text_color="#FBBF24"
                )
            return

        self._restore_running = True
        self._cancel_event.clear()
        self._set_busy(True, tr("restore.running_status"))
        self._restore_start_ts = time.monotonic()
        self._restore_go_btn.configure(state="disabled")
        self._restore_prog_bar.set(0.0)
        self._restore_percent_lbl.configure(text="0%")
        self._restore_eta_pill.configure(
            text=tr("restore.eta_elapsed", elapsed=tr("common.duration_s", s=0)),
            fg_color=("#DBEAFE", "#1E3A8A"),
            text_color=("#1D4ED8", "#93C5FD"),
        )
        self._restore_status_lbl.configure(text=tr("restore.running_status"), text_color="#60A5FA")

        create_safety = bool(self._restore_safety_var.get())
        lib_roots_snapshot = list(self.config.game_library_roots)
        is_current_slot = snap.slot_name == CURRENT_DIR_NAME

        def worker() -> None:
            try:
                res = restore_snapshot_entries(
                    snap,
                    chosen,
                    custom_target_root=custom_root,
                    create_safety_backup=create_safety,
                    game_library_roots=lib_roots_snapshot,
                    cancel_event=self._cancel_event,
                    on_progress=lambda f, txt: self._event_queue.put(("RESTORE_PROG", f, txt)),
                )
                self._event_queue.put(("RESTORE_DONE", res, custom_root is None, None, is_current_slot))
            except Exception as exc:
                self._emit_log("ERROR", tr("restore.unexpected_error", err=exc))
                self._event_queue.put(("RESTORE_DONE", [], False, str(exc), False))

        self._worker_thread = threading.Thread(target=worker, daemon=True)
        self._worker_thread.start()

    # ------------------------------------------------------------------
    # Page 4: Cartelle Giochi (In-App Screen)
    # ------------------------------------------------------------------
    def _build_libraries_page(self, parent: ctk.CTkFrame) -> ctk.CTkFrame:
        page = ctk.CTkFrame(parent, fg_color="transparent")
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(1, weight=1)

        header = ctk.CTkFrame(page, fg_color=BG_SURFACE, border_width=1, border_color=BORDER_SUBTLE, corner_radius=CARD_RADIUS)
        header.grid(row=0, column=0, sticky="ew", padx=14, pady=(0, 8))
        ctk.CTkLabel(
            header, text=tr("libraries.title"), font=ctk.CTkFont(size=18, weight="bold"), text_color=TEXT_PRIMARY
        ).pack(anchor="w", padx=16, pady=(12, 2))
        ctk.CTkLabel(
            header,
            text=tr("libraries.subtitle"),
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
            justify="left",
        ).pack(anchor="w", padx=16, pady=(0, 12))

        self._libs_scroll = ctk.CTkScrollableFrame(page, fg_color=BG_SURFACE, border_width=1, border_color=BORDER_SUBTLE, corner_radius=CARD_RADIUS)
        self._libs_scroll.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 8))
        self._libs_scroll.grid_columnconfigure(0, weight=1)
        self._optimize_scrollable_frame(self._libs_scroll)

        self._libs_feedback_lbl = ctk.CTkLabel(
            page, text="", font=ctk.CTkFont(size=12, weight="bold"), anchor="w", text_color=TEXT_SECONDARY
        )
        self._libs_feedback_lbl.grid(row=2, column=0, sticky="ew", padx=18, pady=(0, 4))

        footer = ctk.CTkFrame(page, fg_color=BG_SURFACE, border_width=1, border_color=BORDER_SUBTLE, corner_radius=CARD_RADIUS)
        footer.grid(row=3, column=0, sticky="ew", padx=14, pady=(0, 12))

        def add_lib() -> None:
            if self._is_busy:
                return
            chosen = filedialog.askdirectory(title=tr("libraries.browse_title"))
            if not chosen or self._is_busy:
                return
            norm = os.path.normpath(chosen)
            p_norm = Path(norm)
            try:
                resolved_norm = p_norm.resolve()
            except OSError:
                resolved_norm = Path(os.path.abspath(norm))
            is_drive_root = resolved_norm.parent == resolved_norm
            extra_forb = () if is_drive_root else (Path(self.config.destination_dir), self.data_dir)
            forbidden, reason = is_forbidden_library_or_dest_root(
                p_norm,
                extra_forbidden=extra_forb,
                allow_temp=True,
                allow_secondary_drive_root=True,
            )
            if forbidden:
                err_txt = tr("libraries.err_forbidden", reason=reason)
                self._libs_feedback_lbl.configure(text=err_txt, text_color="#EF4444")
                self._show_result_banner(err_txt, border_color="#EF4444")
                return
            self._libs_feedback_lbl.configure(text="")
            keys = {normalize_path_key(x) for x in self.config.game_library_roots}
            if normalize_path_key(norm) not in keys:
                self.config.game_library_roots.append(norm)
                self._save_config_user_action()
                self._refresh_libraries_list()

        def autodetect_libs() -> None:
            if self._is_busy:
                return
            detected = suggest_default_game_roots(self.steam_resolver)
            keys = {normalize_path_key(x) for x in self.config.game_library_roots}
            added = 0
            for d in detected:
                if normalize_path_key(d) not in keys:
                    self.config.game_library_roots.append(d)
                    keys.add(normalize_path_key(d))
                    added += 1
            self._save_config_user_action()
            self._refresh_libraries_list()
            self._emit_log("INFO", tr("log.libs_detected", count=added))

        def save_and_rescan() -> None:
            self.show_page("backup")
            self.start_scan()

        ctk.CTkButton(
            footer,
            text=tr("libraries.add_btn"),
            width=self._btn_w(tr("libraries.add_btn"), min_w=136, pad=24),
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_ACCENT_BG,
            hover_color=BTN_ACCENT_HOVER,
            command=add_lib,
        ).pack(side="left", padx=(14, 6), pady=12)
        ctk.CTkButton(
            footer,
            text=tr("libraries.autodetect_btn"),
            width=self._btn_w(tr("libraries.autodetect_btn"), min_w=146, pad=24),
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_UTIL_BG,
            hover_color=BTN_UTIL_HOVER,
            border_width=1,
            border_color=BTN_UTIL_BORDER,
            text_color=BTN_UTIL_TEXT,
            command=autodetect_libs,
        ).pack(side="left", padx=6, pady=12)
        ctk.CTkButton(
            footer,
            text=tr("libraries.save_rescan_btn"),
            width=self._btn_w(tr("libraries.save_rescan_btn"), min_w=160, pad=24),
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_PRIMARY_BG,
            hover_color=BTN_PRIMARY_HOVER,
            command=save_and_rescan,
        ).pack(side="right", padx=14, pady=12)

        return page

    def _refresh_libraries_list(self) -> None:
        for c in self._libs_scroll.winfo_children():
            c.destroy()
        if not self.config.game_library_roots:
            ctk.CTkLabel(
                self._libs_scroll,
                text=tr("libraries.empty"),
                text_color=TEXT_MUTED,
            ).grid(row=0, column=0, pady=24)
            return
        for idx, lib_path in enumerate(self.config.game_library_roots):
            rf = ctk.CTkFrame(self._libs_scroll, fg_color=BG_CARD, border_width=1, border_color=BORDER_SUBTLE, corner_radius=CTRL_RADIUS)
            rf.grid(row=idx, column=0, sticky="ew", padx=4, pady=3)
            rf.grid_columnconfigure(0, weight=1)
            exists = _safe_is_dir(Path(lib_path))
            status_txt = tr("libraries.status_exists") if exists else tr("libraries.status_missing")
            status_col = "#4ADE80" if exists else "#FBBF24"
            ctk.CTkLabel(rf, text=lib_path, anchor="w", text_color=TEXT_PRIMARY, font=ctk.CTkFont(weight="bold")).grid(
                row=0, column=0, padx=12, pady=8, sticky="ew"
            )
            ctk.CTkLabel(rf, text=status_txt, text_color=status_col, font=ctk.CTkFont(size=11)).grid(
                row=0, column=1, padx=8, pady=8
            )
            ctk.CTkButton(
                rf,
                text=tr("common.remove"),
                width=self._btn_w(tr("common.remove"), min_w=80, pad=20),
                height=26,
                corner_radius=CTRL_RADIUS,
                fg_color=BTN_DANGER_BG,
                hover_color=BTN_DANGER_HOVER,
                command=lambda i=idx: self._remove_library_root(i),
            ).grid(row=0, column=2, padx=10, pady=8)

    def _remove_library_root(self, idx: int) -> None:
        if self._is_busy:
            return
        if 0 <= idx < len(self.config.game_library_roots):
            self.config.game_library_roots.pop(idx)
            self._save_config_user_action()
            self._refresh_libraries_list()

    # ------------------------------------------------------------------
    # Page 5: Impostazioni (Complete In-App Screen)
    # ------------------------------------------------------------------
    def _build_settings_page(self, parent: ctk.CTkFrame) -> ctk.CTkFrame:
        page = ctk.CTkFrame(parent, fg_color="transparent")
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(1, weight=1)

        header = ctk.CTkFrame(page, fg_color=BG_SURFACE, border_width=1, border_color=BORDER_SUBTLE, corner_radius=CARD_RADIUS)
        header.grid(row=0, column=0, sticky="ew", padx=14, pady=(0, 8))
        ctk.CTkLabel(header, text=tr("settings.title"), font=ctk.CTkFont(size=18, weight="bold"), text_color=TEXT_PRIMARY).pack(
            anchor="w", padx=16, pady=(12, 2)
        )
        ctk.CTkLabel(
            header,
            text=tr("settings.subtitle", pc=get_machine_id()),
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
        ).pack(anchor="w", padx=16, pady=(0, 12))

        scroll = ctk.CTkScrollableFrame(page, fg_color="transparent")
        scroll.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 8))
        scroll.grid_columnconfigure(0, weight=1)
        self._optimize_scrollable_frame(scroll)

        # Card 1: Aspetto & UX
        c1 = self._settings_card(scroll, 0, tr("settings.card_appearance"))
        self._set_theme_var = ctk.StringVar(value=normalize_theme_mode(self.config.theme_mode))
        self._lang_code_to_label = {"auto": tr("settings.language_auto")}
        for code, disp_name in i18n.list_available_languages(self.data_dir):
            self._lang_code_to_label[code] = f"{disp_name} ({code})"
        self._lang_label_to_code = {v: k for k, v in self._lang_code_to_label.items()}
        cur_lang_code = str(getattr(self.config, "language", "auto") or "auto").strip().lower()
        if cur_lang_code not in self._lang_code_to_label:
            cur_lang_code = "auto"
        self._set_lang_var = ctk.StringVar(value=self._lang_code_to_label[cur_lang_code])
        self._set_group_var = ctk.BooleanVar(value=self.config.group_entries)
        self._set_icons_var = ctk.BooleanVar(value=self.config.download_icons)

        ctk.CTkLabel(c1, text=tr("settings.theme_label"), text_color=TEXT_PRIMARY).grid(row=1, column=0, padx=14, pady=6, sticky="w")
        self._set_theme_select = _ThemedSelect(
            c1,
            root_window=self,
            variable=self._set_theme_var,
            values=["Dark", "Light", "System"],
            width=200,
            height=34,
            command=self._preview_theme,
        )
        self._set_theme_select.grid(row=1, column=1, padx=14, pady=6, sticky="w")

        ctk.CTkLabel(c1, text=tr("settings.language_label"), text_color=TEXT_PRIMARY).grid(row=2, column=0, padx=14, pady=6, sticky="w")
        self._set_lang_select = _ThemedSelect(
            c1,
            root_window=self,
            variable=self._set_lang_var,
            values=list(self._lang_code_to_label.values()),
            width=260,
            height=34,
        )
        self._set_lang_select.grid(row=2, column=1, padx=14, pady=6, sticky="w")
        ctk.CTkLabel(
            c1,
            text=tr("settings.language_external_hint"),
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11),
        ).grid(row=3, column=0, columnspan=2, padx=14, pady=(0, 4), sticky="w")

        ctk.CTkSwitch(
            c1,
            text=tr("settings.group_switch"),
            variable=self._set_group_var,
            progress_color=BTN_ACCENT_BG,
            text_color=TEXT_SECONDARY,
        ).grid(row=4, column=0, columnspan=2, padx=14, pady=6, sticky="w")
        ctk.CTkSwitch(
            c1,
            text=tr("settings.icons_switch"),
            variable=self._set_icons_var,
            progress_color=BTN_ACCENT_BG,
            text_color=TEXT_SECONDARY,
        ).grid(row=5, column=0, columnspan=2, padx=14, pady=(6, 12), sticky="w")

        # Card 2: Destinazione & Portabilità Multi-PC
        c2 = self._settings_card(scroll, 1, tr("settings.card_dest"))
        self._set_dest_var = ctk.StringVar(value=self.config.destination_dir)
        ctk.CTkLabel(c2, text=tr("settings.dest_label"), text_color=TEXT_PRIMARY).grid(
            row=1, column=0, padx=14, pady=6, sticky="w"
        )
        dest_row = ctk.CTkFrame(c2, fg_color="transparent")
        dest_row.grid(row=2, column=0, columnspan=2, sticky="ew", padx=14, pady=4)
        dest_row.grid_columnconfigure(0, weight=1)
        ctk.CTkEntry(dest_row, textvariable=self._set_dest_var, corner_radius=CTRL_RADIUS, fg_color=BG_SUBROW, border_color=BORDER_SUBTLE).grid(
            row=0, column=0, sticky="ew", padx=(0, 6)
        )

        def browse_set_dest() -> None:
            chosen = filedialog.askdirectory(title=tr("backup.dest_choose_title"), initialdir=self._set_dest_var.get())
            if chosen:
                self._set_dest_var.set(os.path.normpath(chosen))

        ctk.CTkButton(
            dest_row,
            text=tr("common.browse"),
            width=self._btn_w(tr("common.browse"), min_w=95, pad=22),
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_UTIL_BG,
            hover_color=BTN_UTIL_HOVER,
            border_width=1,
            border_color=BTN_UTIL_BORDER,
            text_color=BTN_UTIL_TEXT,
            command=browse_set_dest,
        ).grid(row=0, column=1)

        presets = ctk.CTkFrame(c2, fg_color="transparent")
        presets.grid(row=3, column=0, columnspan=2, sticky="w", padx=14, pady=(4, 12))

        def set_preset_onedrive() -> None:
            od = detect_onedrive_root()
            if od is not None:
                self._set_dest_var.set(str(od / "Data" / "GameSavesBackup"))
            else:
                self._set_dest_var.set(default_destination_dir())

        def set_preset_docs() -> None:
            up = Path(os.environ.get("USERPROFILE", str(Path.home())))
            self._set_dest_var.set(str(up / "Documents" / "GameSavesBackup"))

        def set_preset_portable() -> None:
            self._set_dest_var.set(str(self.app_dir / "Backups"))

        ctk.CTkLabel(presets, text=tr("settings.presets_label"), text_color=TEXT_MUTED, font=ctk.CTkFont(size=11)).pack(side="left", padx=(0, 8))
        for p_txt, p_min_w, p_cmd in (
            (tr("settings.preset_onedrive"), 115, set_preset_onedrive),
            (tr("settings.preset_docs"), 115, set_preset_docs),
            (tr("settings.preset_portable"), 155, set_preset_portable),
        ):
            ctk.CTkButton(
                presets,
                text=p_txt,
                width=self._btn_w(p_txt, min_w=p_min_w, pad=22, small=True),
                height=28,
                corner_radius=CTRL_RADIUS,
                fg_color=BTN_UTIL_BG,
                hover_color=BTN_UTIL_HOVER,
                border_width=1,
                border_color=BTN_UTIL_BORDER,
                text_color=BTN_UTIL_TEXT,
                command=p_cmd,
            ).pack(side="left", padx=3)

        # Card 3: Backup, Compressione & Verifica
        c3 = self._settings_card(scroll, 2, tr("settings.card_backup"))
        self._comp_labels = {
            "deflate_max": tr("settings.comp_deflate"),
            "lzma": tr("settings.comp_lzma"),
        }
        self._inv_comp_labels = {v: k for k, v in self._comp_labels.items()}
        self._set_comp_var = ctk.StringVar(value=self._comp_labels.get(self.config.compression_mode, self._comp_labels["deflate_max"]))
        self._set_keep_var = ctk.StringVar(value=str(self.config.keep_previous_count))
        self._set_heavy_var = ctk.StringVar(value=str(self.config.heavy_warning_mb))

        ctk.CTkLabel(c3, text=tr("settings.comp_label"), text_color=TEXT_PRIMARY).grid(row=1, column=0, padx=14, pady=6, sticky="w")
        self._set_comp_select = _ThemedSelect(
            c3,
            root_window=self,
            variable=self._set_comp_var,
            values=list(self._comp_labels.values()),
            width=400,
            height=34,
        )
        self._set_comp_select.grid(row=1, column=1, padx=14, pady=6, sticky="w")
        ctk.CTkLabel(c3, text=tr("settings.keep_label"), text_color=TEXT_PRIMARY).grid(
            row=2, column=0, padx=14, pady=6, sticky="w"
        )
        self._set_keep_select = _ThemedSelect(
            c3,
            root_window=self,
            variable=self._set_keep_var,
            values=[str(i) for i in range(1, 11)],
            width=140,
            height=34,
        )
        self._set_keep_select.grid(row=2, column=1, padx=14, pady=6, sticky="w")
        ctk.CTkLabel(c3, text=tr("settings.heavy_label"), text_color=TEXT_PRIMARY).grid(
            row=3, column=0, padx=14, pady=6, sticky="w"
        )
        ctk.CTkEntry(c3, textvariable=self._set_heavy_var, width=120, corner_radius=CTRL_RADIUS, fg_color=BG_SUBROW, border_color=BORDER_SUBTLE).grid(
            row=3, column=1, padx=14, pady=6, sticky="w"
        )
        ctk.CTkLabel(
            c3,
            text=tr("settings.integrity_note"),
            text_color="#4ADE80",
            font=ctk.CTkFont(size=11),
        ).grid(row=4, column=0, columnspan=2, padx=14, pady=(4, 12), sticky="w")

        # Card 4: Scansione, Cache, Voci Ignorate & Esporta/Importa
        c4 = self._settings_card(scroll, 3, tr("settings.card_scan"))
        self._set_online_appid_var = ctk.BooleanVar(value=self.config.online_appid_lookup)
        self._set_heuristics_var = ctk.BooleanVar(value=self.config.enable_heuristics)

        ctk.CTkSwitch(
            c4,
            text=tr("settings.online_appid_switch"),
            variable=self._set_online_appid_var,
            progress_color=BTN_ACCENT_BG,
            text_color=TEXT_SECONDARY,
        ).grid(row=1, column=0, columnspan=2, padx=14, pady=6, sticky="w")
        ctk.CTkSwitch(
            c4,
            text=tr("settings.heuristics_switch"),
            variable=self._set_heuristics_var,
            progress_color=BTN_ACCENT_BG,
            text_color=TEXT_SECONDARY,
        ).grid(row=2, column=0, columnspan=2, padx=14, pady=6, sticky="w")

        self._cache_info_lbl = ctk.CTkLabel(c4, text="", text_color=TEXT_MUTED, font=ctk.CTkFont(size=11))
        self._cache_info_lbl.grid(row=3, column=0, columnspan=2, padx=14, pady=(4, 6), sticky="w")

        util_row = ctk.CTkFrame(c4, fg_color="transparent")
        util_row.grid(row=4, column=0, columnspan=2, sticky="w", padx=14, pady=6)

        for u_txt, u_cmd in (
            (tr("settings.clear_cache_btn"), self._clear_icon_cache),
            (tr("settings.export_btn"), self._export_config),
            (tr("settings.import_btn"), self._import_config),
        ):
            ctk.CTkButton(
                util_row,
                text=u_txt,
                width=self._btn_w(u_txt, min_w=120, pad=24),
                corner_radius=CTRL_RADIUS,
                fg_color=BTN_UTIL_BG,
                hover_color=BTN_UTIL_HOVER,
                border_width=1,
                border_color=BTN_UTIL_BORDER,
                text_color=BTN_UTIL_TEXT,
                command=u_cmd,
            ).pack(side="left", padx=(0, 8))

        # Ignored entries manager inside Card 4
        ign_hdr = ctk.CTkFrame(c4, fg_color="transparent")
        ign_hdr.grid(row=5, column=0, columnspan=2, padx=14, pady=(12, 6), sticky="ew")
        ign_hdr.grid_columnconfigure(0, weight=1)

        ign_title_row = ctk.CTkFrame(ign_hdr, fg_color="transparent")
        ign_title_row.grid(row=0, column=0, sticky="w")

        ctk.CTkLabel(
            ign_title_row,
            text=tr("ignored.title"),
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(side="left")

        self._ignored_count_pill = ctk.CTkLabel(
            ign_title_row,
            text=tr("ignored.count_zero"),
            corner_radius=8,
            fg_color=("#E2E8F0", "#1E293B"),
            text_color=("#475569", "#94A3B8"),
            font=ctk.CTkFont(size=11, weight="bold"),
            padx=9,
            pady=2,
        )
        self._ignored_count_pill.pack(side="left", padx=(8, 0))

        ctk.CTkLabel(
            ign_hdr,
            text=tr("ignored.subtitle"),
            font=ctk.CTkFont(size=11),
            text_color=TEXT_MUTED,
            anchor="w",
        ).grid(row=1, column=0, sticky="w", pady=(2, 0))

        self._unignore_all_btn = ctk.CTkButton(
            ign_hdr,
            text=tr("ignored.restore_all_btn"),
            width=self._btn_w(tr("ignored.restore_all_btn"), min_w=128, pad=22),
            height=30,
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_UTIL_BG,
            hover_color=BTN_UTIL_HOVER,
            border_width=1,
            border_color=BTN_UTIL_BORDER,
            text_color=BTN_UTIL_TEXT,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._unignore_all,
        )
        self._unignore_all_btn.grid(row=0, column=1, rowspan=2, sticky="e", padx=(12, 0))

        self._ignored_box = ctk.CTkFrame(
            c4, fg_color=BG_SUBROW, border_width=1, border_color=BORDER_SUBTLE, corner_radius=CARD_RADIUS
        )
        self._ignored_box.grid(row=6, column=0, columnspan=2, sticky="ew", padx=14, pady=(0, 14))
        self._ignored_box.grid_columnconfigure(0, weight=1)

        # Footer Save bar
        footer = ctk.CTkFrame(page, fg_color=BG_SURFACE, border_width=1, border_color=BORDER_SUBTLE, corner_radius=CARD_RADIUS)
        footer.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 12))
        footer.grid_columnconfigure(0, weight=1)

        self._settings_feedback_lbl = ctk.CTkLabel(footer, text="", anchor="w", font=ctk.CTkFont(weight="bold"))
        self._settings_feedback_lbl.grid(row=0, column=0, padx=14, pady=12, sticky="ew")

        ctk.CTkButton(
            footer,
            text=tr("settings.apply_btn"),
            width=self._btn_w(tr("settings.apply_btn"), min_w=220, pad=28),
            height=36,
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_PRIMARY_BG,
            hover_color=BTN_PRIMARY_HOVER,
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self._apply_settings,
        ).grid(row=0, column=1, padx=14, pady=10)

        return page

    @staticmethod
    def _settings_card(parent: ctk.CTkScrollableFrame, row_idx: int, title: str) -> ctk.CTkFrame:
        card = ctk.CTkFrame(parent, fg_color=BG_SURFACE, border_width=1, border_color=BORDER_SUBTLE, corner_radius=CARD_RADIUS)
        card.grid(row=row_idx, column=0, sticky="ew", padx=4, pady=6)
        card.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(
            card, text=title, font=ctk.CTkFont(size=14, weight="bold"), text_color=TEXT_PRIMARY
        ).grid(row=0, column=0, columnspan=2, padx=14, pady=(12, 6), sticky="w")
        return card

    def _sync_settings_widgets(self) -> None:
        self._set_theme_var.set(normalize_theme_mode(self.config.theme_mode))
        if hasattr(self, "_set_lang_select"):
            self._lang_code_to_label = {"auto": tr("settings.language_auto")}
            for code, disp_name in i18n.list_available_languages(self.data_dir):
                self._lang_code_to_label[code] = f"{disp_name} ({code})"
            self._lang_label_to_code = {v: k for k, v in self._lang_code_to_label.items()}
            self._set_lang_select.configure(values=list(self._lang_code_to_label.values()))
            cur_lang_code = str(getattr(self.config, "language", "auto") or "auto").strip().lower()
            if cur_lang_code not in self._lang_code_to_label:
                cur_lang_code = "auto"
            self._set_lang_var.set(self._lang_code_to_label[cur_lang_code])
        self._set_group_var.set(self.config.group_entries)
        self._set_icons_var.set(self.config.download_icons)
        self._set_dest_var.set(self.config.destination_dir)
        self._set_comp_var.set(self._comp_labels.get(self.config.compression_mode, self._comp_labels["deflate_max"]))
        self._set_keep_var.set(str(self.config.keep_previous_count))
        self._set_heavy_var.set(str(self.config.heavy_warning_mb))
        self._set_online_appid_var.set(self.config.online_appid_lookup)
        self._set_heuristics_var.set(self.config.enable_heuristics)
        self._settings_feedback_lbl.configure(text="")
        self._refresh_cache_and_ignored_box()

    def _refresh_ui_language(self) -> None:
        """Apply newly active i18n language live across the shell, table, and all secondary pages."""
        self._close_floating_popups()
        self.title(tr("app.title"))
        self._update_adaptive_table_metrics()

        for key in ("backup", "add", "restore", "libraries", "settings"):
            btn = self._nav_buttons.get(key)
            if btn is not None:
                lbl = tr(f"nav.{key}")
                btn.configure(text=lbl, width=self._btn_w(lbl, min_w=76, pad=22))

        if getattr(self, "_available_update", None) is not None:
            self._show_update_badge(self._available_update)

        if hasattr(self, "_backup_title_lbl"):
            self._backup_title_lbl.configure(text=tr("backup.title"))
        if hasattr(self, "add_quick_btn"):
            lbl = tr("backup.add_quick_btn")
            self.add_quick_btn.configure(text=lbl, width=self._btn_w(lbl, min_w=92, pad=22))
        if hasattr(self, "scan_btn"):
            lbl = tr("backup.scan_btn")
            self.scan_btn.configure(text=lbl, width=self._btn_w(lbl, min_w=98, pad=22))
        if hasattr(self, "backup_btn"):
            lbl = tr("backup.start_btn")
            self.backup_btn.configure(text=lbl, width=self._btn_w(lbl, min_w=202, pad=28))
        if hasattr(self, "pause_btn"):
            lbl = tr("backup.resume_btn") if self._is_paused else tr("backup.pause_btn")
            self.pause_btn.configure(text=lbl, width=self._btn_w(lbl, min_w=98, pad=20))
        if hasattr(self, "cancel_btn"):
            lbl = tr("backup.cancel_btn")
            self.cancel_btn.configure(text=lbl, width=self._btn_w(lbl, min_w=98, pad=20))
        if hasattr(self, "dest_title_lbl"):
            self.dest_title_lbl.configure(text=tr("backup.dest_label"))
        if hasattr(self, "change_dest_btn"):
            lbl = tr("backup.change_dest_btn")
            self.change_dest_btn.configure(text=lbl, width=self._btn_w(lbl, min_w=98, pad=20))
        if hasattr(self, "open_dest_btn"):
            lbl = tr("common.open")
            self.open_dest_btn.configure(text=lbl, width=self._btn_w(lbl, min_w=98, pad=20))
        if hasattr(self, "search_title_lbl"):
            self.search_title_lbl.configure(text=tr("backup.search_label"))
        if hasattr(self, "_search_entry"):
            try:
                self._search_entry.configure(placeholder_text=tr("backup.search_placeholder"))
            except Exception:
                pass
        if hasattr(self, "_group_cb"):
            self._group_cb.configure(text=tr("backup.group_checkbox"))
        if hasattr(self, "sel_all_btn"):
            lbl = tr("backup.select_all_btn")
            self.sel_all_btn.configure(text=lbl, width=self._btn_w(lbl, min_w=98, pad=20))
        if hasattr(self, "desel_all_btn"):
            lbl = tr("backup.deselect_all_btn")
            self.desel_all_btn.configure(text=lbl, width=self._btn_w(lbl, min_w=98, pad=20))
        if hasattr(self, "_log_filter_seg"):
            was_warn_only = bool(self.__dict__.get("_log_warn_only", False)) or (
                self.log_filter_var.get() == tr("log.filter_warnings")
            )
            self._log_filter_seg.configure(values=[tr("log.filter_all"), tr("log.filter_warnings")])
            self.log_filter_var.set(tr("log.filter_warnings") if was_warn_only else tr("log.filter_all"))
            self._log_warn_only = was_warn_only
        if hasattr(self, "_log_clear_btn"):
            lbl = tr("log.clear_btn")
            self._log_clear_btn.configure(text=lbl, width=self._btn_w(lbl, min_w=72, pad=18))
        if hasattr(self, "log_title_label"):
            self.log_title_label.configure(text=tr("log.title", count=self._problem_count))
        self._update_log_toggle_button()
        self._update_filter_button_style()

        # Rebuild static secondary pages cleanly in the newly selected language
        cur_page = getattr(self, "_active_page", "backup")
        for key, builder in (
            ("add", self._build_add_page),
            ("restore", self._build_restore_page),
            ("libraries", self._build_libraries_page),
            ("settings", self._build_settings_page),
        ):
            old_frame = self._pages.get(key)
            if old_frame is not None:
                try:
                    old_frame.destroy()
                except Exception:
                    pass
            self._pages[key] = builder(self.content_container)

        for k, frame in self._pages.items():
            if k == cur_page:
                frame.grid(row=0, column=0, sticky="nsew")
            else:
                frame.grid_remove()

        if cur_page == "restore":
            self._refresh_restore_snapshots()
        elif cur_page == "libraries":
            self._refresh_libraries_list()
        elif cur_page == "settings":
            self._sync_settings_widgets()

        self._draw_header_canvas()
        self._render_rows(preserve_scroll=True)
        self._update_summary()
        self._refresh_sidebar_backup_status()

    def _refresh_cache_and_ignored_box(self) -> None:
        ic_bytes = self.icon_manager.cache_size_bytes()
        app_count = self.steam_resolver.cached_count()
        self._cache_info_lbl.configure(
            text=tr("settings.cache_info", size=format_bytes(ic_bytes), count=app_count)
        )
        for c in self._ignored_box.winfo_children():
            c.destroy()
        ignored = sorted(
            [(eid, d) for eid, d in self.config.entries.items() if d.get("ignored")],
            key=lambda kv: str(kv[1].get("name", kv[0])).lower(),
        )
        cnt = len(ignored)
        if hasattr(self, "_ignored_count_pill"):
            pill_txt = (
                tr("ignored.count_zero")
                if cnt == 0
                else (tr("ignored.count_one", count=cnt) if cnt == 1 else tr("ignored.count_many", count=cnt))
            )
            self._ignored_count_pill.configure(
                text=pill_txt,
                fg_color=("#E2E8F0", "#1E293B") if cnt == 0 else ("#FEF3C7", "#422006"),
                text_color=("#475569", "#94A3B8") if cnt == 0 else ("#B45309", "#FCD34D"),
            )
        if hasattr(self, "_unignore_all_btn"):
            if cnt > 0:
                self._unignore_all_btn.configure(
                    state="normal",
                    fg_color=BTN_UTIL_BG,
                    text_color=BTN_UTIL_TEXT,
                )
            else:
                self._unignore_all_btn.configure(
                    state="disabled",
                    fg_color=("#E2E8F0", "#1E293B"),
                    text_color=("#94A3B8", "#64748B"),
                )

        if not ignored:
            ctk.CTkLabel(
                self._ignored_box,
                text=tr("ignored.empty"),
                text_color=TEXT_MUTED,
                font=ctk.CTkFont(size=12),
                anchor="w",
            ).grid(row=0, column=0, padx=14, pady=14, sticky="ew")
            return

        list_h = min(230, max(76, cnt * 64 + 8))
        ign_scroll = ctk.CTkScrollableFrame(
            self._ignored_box,
            height=list_h,
            fg_color="transparent",
            corner_radius=8,
        )
        ign_scroll.grid(row=0, column=0, sticky="nsew", padx=6, pady=6)
        ign_scroll.grid_columnconfigure(0, weight=1)
        self._optimize_scrollable_frame(ign_scroll)

        for idx, (eid, d) in enumerate(ignored):
            decoded_path = decode_portable_path(
                str(d.get("source_path", "")),
                game_library_roots=self.config.game_library_roots,
            )
            try:
                exists_here = bool(decoded_path) and Path(decoded_path).exists()
            except OSError:
                exists_here = False
            raw_cat = str(d.get("source_type") or "Custom")
            cat_label = SourceType.from_any(raw_cat, default=SourceType.CUSTOM).display_label()

            row_card = ctk.CTkFrame(
                ign_scroll,
                fg_color=BG_CARD,
                border_width=1,
                border_color=BORDER_SUBTLE,
                corner_radius=CTRL_RADIUS,
            )
            row_card.grid(row=idx, column=0, sticky="ew", padx=4, pady=3)
            row_card.grid_columnconfigure(0, weight=1)

            info_col = ctk.CTkFrame(row_card, fg_color="transparent")
            info_col.grid(row=0, column=0, sticky="ew", padx=(12, 8), pady=7)
            info_col.grid_columnconfigure(0, weight=1)

            top_line = ctk.CTkFrame(info_col, fg_color="transparent")
            top_line.grid(row=0, column=0, sticky="w")
            ctk.CTkLabel(
                top_line,
                text=str(d.get("name", eid)),
                font=ctk.CTkFont(size=12, weight="bold"),
                text_color=TEXT_PRIMARY,
                anchor="w",
            ).pack(side="left")
            ctk.CTkLabel(
                top_line,
                text=cat_label,
                corner_radius=6,
                fg_color=("#E2E8F0", "#1E293B"),
                text_color=("#475569", "#94A3B8"),
                font=ctk.CTkFont(size=10, weight="bold"),
                padx=7,
                pady=1,
            ).pack(side="left", padx=(8, 4))
            ctk.CTkLabel(
                top_line,
                text=tr("ignored.on_pc") if exists_here else tr("ignored.missing_pc"),
                corner_radius=6,
                fg_color=("#DCFCE7", "#064E3B") if exists_here else ("#F1F5F9", "#1E293B"),
                text_color=("#15803D", "#6EE7B7") if exists_here else ("#64748B", "#94A3B8"),
                font=ctk.CTkFont(size=10, weight="bold"),
                padx=7,
                pady=1,
            ).pack(side="left")

            ctk.CTkLabel(
                info_col,
                text=decoded_path or tr("ignored.path_unavailable"),
                anchor="w",
                text_color=TEXT_SECONDARY,
                font=ctk.CTkFont(size=11),
            ).grid(row=1, column=0, sticky="ew", pady=(2, 0))

            act_col = ctk.CTkFrame(row_card, fg_color="transparent")
            act_col.grid(row=0, column=1, sticky="e", padx=(4, 10), pady=7)
            if exists_here:
                ctk.CTkButton(
                    act_col,
                    text=tr("common.open"),
                    width=self._btn_w(tr("common.open"), min_w=58, pad=18, small=True),
                    height=28,
                    corner_radius=CTRL_RADIUS,
                    fg_color=BTN_UTIL_BG,
                    hover_color=BTN_UTIL_HOVER,
                    border_width=1,
                    border_color=BTN_UTIL_BORDER,
                    text_color=BTN_UTIL_TEXT,
                    font=ctk.CTkFont(size=11, weight="bold"),
                    command=lambda p=decoded_path: self._open_path_in_explorer(p),
                ).pack(side="left", padx=(0, 6))
            ctk.CTkButton(
                act_col,
                text=tr("ignored.restore_one_btn"),
                width=self._btn_w(tr("ignored.restore_one_btn"), min_w=90, pad=18, small=True),
                height=28,
                corner_radius=CTRL_RADIUS,
                fg_color=BTN_ACCENT_BG,
                hover_color=BTN_ACCENT_HOVER,
                text_color="#FFFFFF",
                font=ctk.CTkFont(size=11, weight="bold"),
                command=lambda target_eid=eid: self._unignore_single(target_eid),
            ).pack(side="left")

    def _preview_theme(self, mode: str) -> None:
        norm_mode = normalize_theme_mode(mode)
        if norm_mode in ("Dark", "Light", "System"):
            ctk.set_appearance_mode(norm_mode)
            is_dark = self._is_dark_mode()
            table_bg = "#162032" if is_dark else "#FFFFFF"
            self._header_canvas.configure(bg=table_bg)
            self._table_canvas.configure(bg=table_bg)
            self._draw_header_canvas()
            self._render_rows(preserve_scroll=True)

    def _apply_settings(self) -> None:
        if self._is_busy:
            self._settings_feedback_lbl.configure(
                text=tr("settings.err_busy_save"),
                text_color="#FB923C",
            )
            return
        try:
            heavy_mb = max(10, int(self._set_heavy_var.get().strip()))
        except ValueError:
            self._settings_feedback_lbl.configure(
                text=tr("settings.err_heavy_invalid"), text_color="#F87171"
            )
            return

        new_dest = os.path.normpath(self._set_dest_var.get().strip() or default_destination_dir())
        ok_dest, dest_err = self._validate_destination_dir(new_dest)
        if not ok_dest:
            self._settings_feedback_lbl.configure(text=dest_err, text_color="#F87171")
            return
        old_heur = self.config.enable_heuristics
        old_dest = self.config.destination_dir
        dest_changed = normalize_path_key(old_dest) != normalize_path_key(new_dest)

        old_active_lang = i18n.get_language()
        if "log_filter_var" in self.__dict__:
            self._log_warn_only = self.log_filter_var.get() == tr("log.filter_warnings")
        sel_lang_lbl = self._set_lang_var.get() if hasattr(self, "_set_lang_var") else ""
        new_lang_code = self._lang_label_to_code.get(
            sel_lang_lbl, str(getattr(self.config, "language", "auto") or "auto")
        )
        self.config.language = new_lang_code
        new_active_lang = i18n.set_language(new_lang_code, data_dir=self.data_dir)

        self.config.theme_mode = normalize_theme_mode(self._set_theme_var.get())
        ctk.set_appearance_mode(self.config.theme_mode)
        self.config.group_entries = self._set_group_var.get()
        self.group_toggle_var.set(self.config.group_entries)
        self.config.download_icons = self._set_icons_var.get()
        self.config.compression_mode = self._inv_comp_labels.get(self._set_comp_var.get(), "deflate_max")
        self.config.keep_previous_count = max(1, min(10, int(self._set_keep_var.get())))
        self.config.heavy_warning_mb = heavy_mb
        self.config.online_appid_lookup = self._set_online_appid_var.get()
        self.config.enable_heuristics = self._set_heuristics_var.get()

        if dest_changed:
            switch_config_destination(self.config, new_dest)
            self.dest_var.set(self.config.destination_dir)
            self.entries = []
            self._entries_by_id.clear()
            self._open_info_entry_id = None
            self._save_config_user_action(None)
        else:
            self.dest_var.set(self.config.destination_dir)
            cur_dir = Path(self.config.destination_dir) / "Corrente"
            cur_manifest = load_manifest_if_exists(cur_dir)
            analyze_entries(
                self.entries,
                self.config.heavy_warning_mb,
                current_manifest=cur_manifest,
                game_library_roots=self.config.game_library_roots,
                snapshot_dir=cur_dir,
                sync_baselines=self.config.sync_baselines,
            )
            self._save_config_user_action(self.entries)

        if new_active_lang != old_active_lang:
            self._refresh_ui_language()
        else:
            self.dest_title_lbl.configure(text=tr("backup.dest_label"))
            self._preview_theme(self.config.theme_mode)
            self._render_rows(preserve_scroll=True)
            self._update_summary()
            self._refresh_sidebar_backup_status()

        self._settings_feedback_lbl.configure(text=tr("settings.saved_ok"), text_color="#4ADE80")

        if old_heur != self.config.enable_heuristics or dest_changed:
            self.start_scan()

    def _clear_icon_cache(self) -> None:
        removed = self.icon_manager.clear_cache()
        self._refresh_cache_and_ignored_box()
        self._render_rows()
        self._settings_feedback_lbl.configure(text=tr("settings.cache_cleared", count=removed), text_color="#38BDF8")

    def _export_config(self) -> None:
        if self._is_busy:
            self._settings_feedback_lbl.configure(
                text=tr("settings.err_busy_export"),
                text_color="#FB923C",
            )
            return
        dest = filedialog.asksaveasfilename(
            title=tr("settings.export_title"),
            defaultextension=".json",
            initialfile="GameSaveVault_config.json",
            filetypes=[("JSON", "*.json")],
        )
        if not dest or self._is_busy:
            return
        try:
            self.config_store.export_to(Path(dest), self.config, self.entries)
        except (OSError, ValueError) as exc:
            self._settings_feedback_lbl.configure(text=str(exc), text_color="#F87171")
            return
        self._settings_feedback_lbl.configure(text=tr("settings.exported_ok", path=dest), text_color="#4ADE80")

    def _import_config(self) -> None:
        if self._is_busy:
            self._settings_feedback_lbl.configure(
                text=tr("settings.err_busy_import"),
                text_color="#FB923C",
            )
            return
        src = filedialog.askopenfilename(title=tr("settings.import_title"), filetypes=[("JSON", "*.json")])
        if not src or self._is_busy:
            return
        try:
            self.config = self.config_store.import_from(Path(src), self.__dict__.get("steam_resolver"))
            old_active_lang = i18n.get_language()
            new_active_lang = i18n.set_language(getattr(self.config, "language", "auto"), data_dir=self.data_dir)
            self.entries = []
            self._entries_by_id.clear()
            self._open_info_entry_id = None
            self.dest_var.set(self.config.destination_dir)
            self.group_toggle_var.set(self.config.group_entries)
            if new_active_lang != old_active_lang and "_nav_buttons" in self.__dict__:
                self._refresh_ui_language()
            self._preview_theme(normalize_theme_mode(self.config.theme_mode))
            self._sync_settings_widgets()
            self._refresh_sidebar_backup_status()
            self._update_summary()
            self._settings_feedback_lbl.configure(text=tr("settings.imported_ok"), text_color="#4ADE80")
            self.start_scan()
        except Exception as exc:
            self._settings_feedback_lbl.configure(text=tr("settings.import_error", err=exc), text_color="#F87171")

    def _ignored_entry_overlaps_active(
        self,
        eid: str,
        d: dict,
        extra_active_paths: Optional[List[Path]] = None,
    ) -> bool:
        raw_src = str(d.get("source_path") or "").strip()
        if not raw_src:
            return False
        dec_src = decode_portable_path(raw_src, game_library_roots=self.config.game_library_roots)
        if not dec_src:
            return False
        cand_p = Path(os.path.normpath(dec_src))
        for existing in self.entries:
            if existing.entry_id == eid or existing.ignored:
                continue
            if existing.status == EntryStatus.ARCHIVED_ONLY or (not existing.exists and existing.in_current_backup):
                continue
            if not existing.source_path:
                continue
            if _paths_overlap(cand_p, Path(os.path.normpath(existing.source_path))):
                return True
        if extra_active_paths:
            for ap in extra_active_paths:
                if _paths_overlap(cand_p, ap):
                    return True
        return False

    def _unignore_single(self, eid: str) -> None:
        if self._is_busy:
            return
        d = self.config.entries.get(eid)
        if isinstance(d, dict):
            if self._ignored_entry_overlaps_active(eid, d):
                self._settings_feedback_lbl.configure(
                    text=tr("ignored.overlap_blocked", name=str(d.get("name") or eid)),
                    text_color="#F87171",
                )
                return
            d["ignored"] = False
            if not d.get("is_candidate", False):
                d["selected"] = True
            in_mem = self._entries_by_id.get(eid)
            if in_mem is not None:
                in_mem.ignored = False
                if not in_mem.is_candidate:
                    in_mem.selected = True
            self._save_config_user_action(self.entries or None)
            self._refresh_cache_and_ignored_box()
            self._settings_feedback_lbl.configure(
                text=tr("ignored.restored_one"), text_color="#4ADE80"
            )
            if not self._is_busy:
                self.start_scan()

    def _unignore_all(self) -> None:
        if self._is_busy:
            return
        restored_cnt = 0
        skipped_cnt = 0
        last_skipped_name = ""
        accepted_paths: List[Path] = []
        for eid, d in sorted(
            [(k, v) for k, v in self.config.entries.items() if isinstance(v, dict) and v.get("ignored")],
            key=lambda kv: str(kv[1].get("name", kv[0])).lower(),
        ):
            if self._ignored_entry_overlaps_active(eid, d, extra_active_paths=accepted_paths):
                skipped_cnt += 1
                last_skipped_name = str(d.get("name") or eid)
                continue
            d["ignored"] = False
            if not d.get("is_candidate", False):
                d["selected"] = True
            restored_cnt += 1
            raw_src = str(d.get("source_path") or "").strip()
            if raw_src:
                dec_src = decode_portable_path(raw_src, game_library_roots=self.config.game_library_roots)
                if dec_src:
                    accepted_paths.append(Path(os.path.normpath(dec_src)))
            in_mem = self._entries_by_id.get(eid)
            if in_mem is not None:
                in_mem.ignored = False
                if not in_mem.is_candidate:
                    in_mem.selected = True
        self._save_config_user_action(self.entries or None)
        self._refresh_cache_and_ignored_box()
        if restored_cnt > 0 and skipped_cnt > 0:
            self._settings_feedback_lbl.configure(
                text=tr("ignored.overlap_partial", restored=restored_cnt, skipped=skipped_cnt),
                text_color="#FBBF24",
            )
            if not self._is_busy:
                self.start_scan()
        elif restored_cnt > 0:
            self._settings_feedback_lbl.configure(
                text=tr("ignored.restored_many", count=restored_cnt),
                text_color="#4ADE80",
            )
            if not self._is_busy:
                self.start_scan()
        elif skipped_cnt > 0:
            self._settings_feedback_lbl.configure(
                text=tr("ignored.overlap_blocked", name=last_skipped_name),
                text_color="#F87171",
            )
        else:
            self._settings_feedback_lbl.configure(text=tr("ignored.none_to_restore"), text_color=TEXT_MUTED)

    # ------------------------------------------------------------------
    # Discovery, Size Analysis, Async Steam Names & Icons
    # ------------------------------------------------------------------
    def start_scan(self) -> None:
        if not self._is_ui_alive():
            return
        if self._is_busy or bool(self.__dict__.get("_restore_running", False)):
            return
        if self.__dict__.get("_active_modal_overlay") is not None:
            # Never start a background worker underneath an open modal (prevents concurrent workers)
            self._schedule_after(300, self.start_scan)
            return
        cur_worker = self.__dict__.get("_worker_thread")
        if cur_worker is not None and cur_worker.is_alive():
            return
        self._set_busy(True, tr("backup.scan_starting"))
        self.progress_bar.set(0.0)
        self.percent_label.configure(text="...")
        self._cancel_event.clear()

        scan_dest_dir = self.config.destination_dir
        scan_libs = list(self.config.game_library_roots)
        scan_heur = bool(self.config.enable_heuristics)
        scan_heavy_mb = int(self.config.heavy_warning_mb)
        scan_online_appid = bool(self.config.online_appid_lookup)
        scan_dl_icons = bool(self.config.download_icons)
        scan_baselines_copy = {k: dict(v) for k, v in (self.config.sync_baselines or {}).items() if isinstance(v, dict)}
        scan_cfg_snapshot = BackupConfig(
            destination_dir=scan_dest_dir,
            heavy_warning_mb=scan_heavy_mb,
            compression_mode=self.config.compression_mode,
            keep_previous_count=self.config.keep_previous_count,
            online_appid_lookup=scan_online_appid,
            enable_heuristics=scan_heur,
            group_entries=self.config.group_entries,
            download_icons=scan_dl_icons,
            theme_mode=self.config.theme_mode,
            game_library_roots=scan_libs,
            entries={k: dict(v) for k, v in (self.config.entries or {}).items() if isinstance(v, dict)},
            machine_overrides=dict(self.config.machine_overrides or {}),
            sync_baselines=scan_baselines_copy,
            sync_baselines_by_dest={
                dk: {ek: dict(ev) for ek, ev in dv.items() if isinstance(ev, dict)}
                for dk, dv in (getattr(self.config, "sync_baselines_by_dest", None) or {}).items()
                if isinstance(dv, dict)
            },
            language=str(getattr(self.config, "language", "auto") or "auto"),
        )

        def worker() -> None:
            try:
                self._emit_log("INFO", tr("log.scan_start"))
                resolver = SteamResolver(self.data_dir / "appid_cache.json")
                self.steam_resolver = resolver
                self.icon_manager.steam_resolver = resolver
                self.icon_manager.game_library_roots = list(scan_libs)
                discovery = SaveDiscovery(self.roots, resolver, excluded_roots=[scan_dest_dir])
                discovered = discovery.discover_all(
                    scan_libs,
                    enable_heuristics=scan_heur,
                    excluded_roots=[scan_dest_dir],
                )
                cur_dir = Path(scan_dest_dir) / "Corrente"
                current_manifest = load_manifest_if_exists(cur_dir, allow_recovery=True)
                merged = merge_entries(discovered, scan_cfg_snapshot, current_manifest, snapshot_dir=cur_dir)

                self._event_queue.put(
                    ("SCAN_MERGED", [dataclasses.replace(e, warnings=list(e.warnings)) for e in merged])
                )

                def on_size_prog(idx: int, total: int, entry: SaveEntry) -> None:
                    self._event_queue.put(
                        ("ENTRY_UPDATED", dataclasses.replace(entry, warnings=list(entry.warnings)))
                    )
                    self._event_queue.put(
                        ("PROGRESS", idx / max(1, total), tr("backup.scan_progress", idx=idx, total=total, name=entry.name))
                    )

                analyze_entries(
                    merged,
                    scan_heavy_mb,
                    progress_cb=on_size_prog,
                    cancel_event=self._cancel_event,
                    current_manifest=current_manifest,
                    game_library_roots=scan_libs,
                    snapshot_dir=cur_dir,
                    sync_baselines=scan_baselines_copy,
                )

                # Resolve unknown Steam AppIDs online
                if scan_online_appid and not self._cancel_event.is_set():
                    unresolved = [
                        e for e in merged
                        if e.appid and e.name.startswith(f"AppID {e.appid}") and not self._cancel_event.is_set()
                    ]
                    for entry in unresolved:
                        if self._cancel_event.is_set():
                            break
                        resolved = resolver.resolve_online(entry.appid or "")
                        if resolved:
                            if "(" in entry.name:
                                suffix = entry.name[entry.name.find("("):]
                                entry.name = f"{resolved} {suffix}"
                            else:
                                entry.name = resolved
                            self.icon_manager.invalidate_icon(entry.name, entry.appid)
                            self._event_queue.put(
                                ("ENTRY_UPDATED", dataclasses.replace(entry, warnings=list(entry.warnings)))
                            )

                # Fetch missing game icons (both Steam and non-Steam/local/Wikipedia) into local cache
                if scan_dl_icons and not self._cancel_event.is_set():
                    scan_groups = group_save_entries(merged, enabled=True)
                    for g in scan_groups:
                        if self._cancel_event.is_set():
                            break
                        if self.icon_manager.fetch_game_icon_online(g.display_name, g.primary_appid):
                            self._event_queue.put(("ICON_UPDATED", g.primary_appid or g.display_name))

                self._event_queue.put(
                    (
                        "SCAN_DONE",
                        [dataclasses.replace(e, warnings=list(e.warnings)) for e in merged],
                        scan_baselines_copy,
                    )
                )
            except Exception as exc:
                self._emit_log("ERROR", tr("log.scan_error", err=exc))
                self._event_queue.put(("TASK_ERROR", str(exc)))

        self._worker_thread = threading.Thread(target=worker, daemon=True)
        self._worker_thread.start()

    # ------------------------------------------------------------------
    # Floating Popup Modal Dialogs (non-fullscreen, leaves main window visible)
    # ------------------------------------------------------------------
    def _show_in_app_modal(
        self,
        title: str,
        message: str,
        buttons: List[Tuple[str, str, str, str]],
        accent_color: str = "#3B82F6",
        icon_char: str = "⚠",
        detail_lines: Optional[List[str]] = None,
        default_close_key: Optional[str] = None,
    ) -> str:
        """
        Displays a compact, floating themed popup window centered over the main window.
        buttons: list of (return_key, label_text, fg_color, hover_color)
        """
        self._close_floating_popups()

        if self._modal_auto_response is not None:
            resp = self._modal_auto_response
            self._modal_auto_response = None
            return resp

        if self._active_modal_overlay is not None:
            prev_sup = getattr(self, "_active_modal_supersede_cb", None)
            prev_cancel = getattr(self, "_active_modal_cancel_cb", None)
            self._active_modal_supersede_cb = None
            self._active_modal_cancel_cb = None
            cb_to_call = prev_sup if callable(prev_sup) else prev_cancel
            if callable(cb_to_call):
                try:
                    cb_to_call()
                except Exception:
                    pass
            if self._active_modal_overlay is not None:
                try:
                    self._active_modal_overlay.grab_release()
                    self._active_modal_overlay.destroy()
                except Exception:
                    pass
                self._active_modal_overlay = None

        if default_close_key is not None:
            resolved_close_key = default_close_key
        else:
            resolved_close_key = next(
                (k for k, *_ in buttons if k in ("cancel", "close", "resume")),
                buttons[0][0] if buttons else "cancel",
            )
        result_var = tk.StringVar(value=resolved_close_key)

        popup = ctk.CTkToplevel(self)
        popup.withdraw()
        popup.title(title)
        popup.resizable(False, False)
        popup.configure(fg_color=("#E2E8F0", "#0B111E"))
        popup.transient(self)
        self._active_modal_overlay = popup

        def _btn_natural_w(ret_key: str, text_str: str) -> int:
            min_w = 108 if ret_key in ("close", "cancel") else 136
            try:
                btn_font_measure = tkfont.Font(family="Segoe UI", size=12, weight="bold")
                return max(min_w, int(btn_font_measure.measure(str(text_str))) + 34)
            except Exception:
                return max(min_w, len(str(text_str)) * 8 + 34)

        measured_widths = [_btn_natural_w(k, b_text) for (k, b_text, _, _) in buttons]

        n_btns = len(buttons)
        screen_cap = max(540, min(700, self.winfo_screenwidth() - 60))
        card_w = 590
        if detail_lines:
            card_w = max(card_w, min(screen_cap, 650))
        if n_btns == 2 and measured_widths:
            needed2 = sum(measured_widths) + 72
            if needed2 <= screen_cap:
                card_w = max(card_w, needed2)
        elif n_btns == 3 and measured_widths:
            needed3 = sum(measured_widths) + 84
            if needed3 <= screen_cap:
                card_w = max(card_w, needed3)
        card_w = min(card_w, screen_cap)

        card = ctk.CTkFrame(
            popup,
            width=card_w,
            fg_color=("#FFFFFF", "#131C2E"),
            border_width=2,
            border_color=accent_color,
            corner_radius=12,
        )
        card.pack(padx=10, pady=10, fill="both", expand=True)
        card.grid_columnconfigure(0, weight=1)

        hdr = ctk.CTkFrame(
            card,
            fg_color=("#F1F5F9", "#1A263D"),
            corner_radius=10,
        )
        hdr.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 8))
        hdr.grid_columnconfigure(1, weight=1)

        badge = ctk.CTkLabel(
            hdr,
            text=icon_char,
            width=34,
            height=34,
            corner_radius=8,
            fg_color=accent_color,
            text_color="#FFFFFF",
            font=ctk.CTkFont(size=16, weight="bold"),
        )
        badge.grid(row=0, column=0, padx=(10, 10), pady=8)

        ctk.CTkLabel(
            hdr,
            text=title,
            font=ctk.CTkFont(size=15, weight="bold"),
            text_color=("#0F172A", "#F8FAFC"),
            anchor="w",
        ).grid(row=0, column=1, sticky="w", padx=(0, 12), pady=8)

        msg_lbl = ctk.CTkLabel(
            card,
            text=message,
            font=ctk.CTkFont(size=12),
            text_color=("#334155", "#CBD5E1"),
            justify="left",
            anchor="w",
            wraplength=card_w - 44,
        )
        msg_lbl.grid(row=1, column=0, sticky="ew", padx=18, pady=(4, 8))

        next_row = 2
        if detail_lines:
            use_scroll = len(detail_lines) > 6
            list_wrap = ctk.CTkFrame(
                card,
                fg_color=("#F8FAFC", "#0B111E"),
                border_width=1,
                border_color=("#CBD5E1", "#26354D"),
                corner_radius=10,
            )
            list_wrap.grid(row=2, column=0, sticky="ew", padx=18, pady=(2, 10))
            list_wrap.grid_columnconfigure(0, weight=1)

            if not use_scroll:
                for idx, line in enumerate(detail_lines):
                    is_hdr = str(line).lstrip().startswith("—")
                    ctk.CTkLabel(
                        list_wrap,
                        text=line,
                        font=ctk.CTkFont(family="Consolas" if not is_hdr else "Segoe UI", size=11, weight="bold" if is_hdr else "normal"),
                        text_color=("#1D4ED8", "#93C5FD") if is_hdr else ("#1E293B", "#E2E8F0"),
                        anchor="w",
                        justify="left",
                        wraplength=card_w - 66,
                    ).grid(
                        row=idx,
                        column=0,
                        sticky="ew",
                        padx=12,
                        pady=(8 if idx == 0 else 2, 8 if idx == len(detail_lines) - 1 else 2),
                    )
            else:
                item_count = sum(1 for ln in detail_lines if ln.strip() and not str(ln).lstrip().startswith("—"))
                hdr_bar = ctk.CTkFrame(list_wrap, fg_color=("#EEF2FF", "#162033"), corner_radius=6)
                hdr_bar.grid(row=0, column=0, sticky="ew", padx=6, pady=(6, 4))
                ctk.CTkLabel(
                    hdr_bar,
                    text=tr("modal.list_header", count=item_count),
                    font=ctk.CTkFont(size=11, weight="bold"),
                    text_color=("#1E40AF", "#93C5FD"),
                    anchor="w",
                ).pack(side="left", padx=10, pady=4)

                if len(detail_lines) <= 90:
                    scroll_h = min(240, max(136, len(detail_lines) * 26))
                    list_scroll = ctk.CTkScrollableFrame(
                        list_wrap,
                        height=scroll_h,
                        fg_color="transparent",
                        corner_radius=6,
                    )
                    list_scroll.grid(row=1, column=0, sticky="nsew", padx=4, pady=(0, 6))
                    list_scroll.grid_columnconfigure(0, weight=1)
                    self._optimize_scrollable_frame(list_scroll)
                    for idx, line in enumerate(detail_lines):
                        is_hdr = str(line).lstrip().startswith("—")
                        ctk.CTkLabel(
                            list_scroll,
                            text=line,
                            font=ctk.CTkFont(family="Consolas" if not is_hdr else "Segoe UI", size=11, weight="bold" if is_hdr else "normal"),
                            text_color=("#1D4ED8", "#93C5FD") if is_hdr else ("#1E293B", "#E2E8F0"),
                            anchor="w",
                            justify="left",
                            wraplength=card_w - 92,
                        ).grid(
                            row=idx,
                            column=0,
                            sticky="ew",
                            padx=8,
                            pady=((8 if idx > 0 else 2), 2) if is_hdr else (2, 2),
                        )
                else:
                    tb = ctk.CTkTextbox(
                        list_wrap,
                        height=240,
                        fg_color="transparent",
                        font=ctk.CTkFont(family="Consolas", size=11),
                        text_color=("#1E293B", "#E2E8F0"),
                        wrap="word",
                    )
                    tb.grid(row=1, column=0, sticky="nsew", padx=6, pady=(0, 6))
                    tb.insert("1.0", "\n".join(detail_lines))
                    tb.configure(state="disabled")
            next_row = 3

        btn_bar = ctk.CTkFrame(card, fg_color="transparent", corner_radius=0)
        btn_bar.grid(row=next_row, column=0, sticky="ew", padx=18, pady=(8, 16))

        modal_resolved = False

        def _choose(key: str) -> None:
            nonlocal modal_resolved
            if modal_resolved:
                return
            modal_resolved = True
            if self._active_modal_overlay is popup:
                self._active_modal_overlay = None
                self._active_modal_cancel_cb = None
                self._active_modal_supersede_cb = None
            try:
                result_var.set(key)
            except Exception:
                pass
            try:
                popup.grab_release()
            except Exception:
                pass
            try:
                if popup.winfo_exists():
                    popup.destroy()
            except Exception:
                pass

        self._active_modal_cancel_cb = lambda: _choose(resolved_close_key)
        self._active_modal_supersede_cb = lambda: _choose("_superseded")

        def _on_popup_destroy(event: tk.Event) -> None:
            if event.widget is popup and not modal_resolved:
                _choose(resolved_close_key)

        popup.bind("<Destroy>", _on_popup_destroy)

        if n_btns == 1:
            btn_bar.grid_columnconfigure(0, weight=1)
            ret_key, b_text, b_fg, b_hover = buttons[0]
            ctk.CTkButton(
                btn_bar,
                text=b_text,
                width=measured_widths[0],
                height=36,
                corner_radius=8,
                fg_color=b_fg,
                hover_color=b_hover,
                text_color="#FFFFFF",
                font=ctk.CTkFont(size=12, weight="bold"),
                command=lambda k=ret_key: _choose(k),
            ).grid(row=0, column=1, sticky="e")
        elif n_btns == 2:
            dismiss_idx = next((i for i, b in enumerate(buttons) if b[0] in ("cancel", "close")), None)
            if dismiss_idx is not None:
                action_idx = 1 - dismiss_idx
                btn_bar.grid_columnconfigure(1, weight=1)
                d_key, d_txt, d_fg, d_hov = buttons[dismiss_idx]
                a_key, a_txt, a_fg, a_hov = buttons[action_idx]
                ctk.CTkButton(
                    btn_bar,
                    text=d_txt,
                    width=measured_widths[dismiss_idx],
                    height=36,
                    corner_radius=8,
                    fg_color=d_fg,
                    hover_color=d_hov,
                    text_color="#FFFFFF",
                    font=ctk.CTkFont(size=12, weight="bold"),
                    command=lambda k=d_key: _choose(k),
                ).grid(row=0, column=0, padx=0, pady=0, sticky="w")
                ctk.CTkButton(
                    btn_bar,
                    text=a_txt,
                    width=measured_widths[action_idx],
                    height=36,
                    corner_radius=8,
                    fg_color=a_fg,
                    hover_color=a_hov,
                    text_color="#FFFFFF",
                    font=ctk.CTkFont(size=12, weight="bold"),
                    command=lambda k=a_key: _choose(k),
                ).grid(row=0, column=2, padx=(12, 0), pady=0, sticky="e")
            else:
                btn_bar.grid_columnconfigure(0, weight=1)
                for idx, (ret_key, b_text, b_fg, b_hover) in enumerate(buttons):
                    ctk.CTkButton(
                        btn_bar,
                        text=b_text,
                        width=measured_widths[idx],
                        height=36,
                        corner_radius=8,
                        fg_color=b_fg,
                        hover_color=b_hover,
                        text_color="#FFFFFF",
                        font=ctk.CTkFont(size=12, weight="bold"),
                        command=lambda k=ret_key: _choose(k),
                    ).grid(row=0, column=idx + 1, padx=(0 if idx == 0 else 8, 0), pady=0, sticky="e")
        elif n_btns == 3 and (sum(measured_widths) + 28) <= (card_w - 36):
            dismiss_idx = next((i for i, b in enumerate(buttons) if b[0] in ("cancel", "close")), None)
            if dismiss_idx is not None:
                action_items = [(i, buttons[i]) for i in range(3) if i != dismiss_idx]
                btn_bar.grid_columnconfigure(1, weight=1)
                d_key, d_txt, d_fg, d_hov = buttons[dismiss_idx]
                ctk.CTkButton(
                    btn_bar,
                    text=d_txt,
                    width=measured_widths[dismiss_idx],
                    height=36,
                    corner_radius=8,
                    fg_color=d_fg,
                    hover_color=d_hov,
                    text_color="#FFFFFF",
                    font=ctk.CTkFont(size=12, weight="bold"),
                    command=lambda k=d_key: _choose(k),
                ).grid(row=0, column=0, padx=0, pady=0, sticky="w")
                for col_offset, (orig_i, (ret_key, b_text, b_fg, b_hover)) in enumerate(action_items):
                    ctk.CTkButton(
                        btn_bar,
                        text=b_text,
                        width=measured_widths[orig_i],
                        height=36,
                        corner_radius=8,
                        fg_color=b_fg,
                        hover_color=b_hover,
                        text_color="#FFFFFF",
                        font=ctk.CTkFont(size=12, weight="bold"),
                        command=lambda k=ret_key: _choose(k),
                    ).grid(
                        row=0,
                        column=2 + col_offset,
                        padx=(10 if col_offset == 0 else 8, 0),
                        pady=0,
                        sticky="e",
                    )
            else:
                btn_bar.grid_columnconfigure((0, 1, 2), weight=1, uniform="modal3")
                for idx, (ret_key, b_text, b_fg, b_hover) in enumerate(buttons):
                    ctk.CTkButton(
                        btn_bar,
                        text=b_text,
                        height=38,
                        corner_radius=8,
                        fg_color=b_fg,
                        hover_color=b_hover,
                        text_color="#FFFFFF",
                        font=ctk.CTkFont(size=12, weight="bold"),
                        command=lambda k=ret_key: _choose(k),
                    ).grid(
                        row=0,
                        column=idx,
                        padx=(0 if idx == 0 else 4, 0 if idx == 2 else 4),
                        pady=0,
                        sticky="ew",
                    )
        else:
            dismiss_btns = [b for b in buttons if b[0] in ("cancel", "close")]
            action_btns = [b for b in buttons if b[0] not in ("cancel", "close")]
            if not action_btns:
                action_btns = list(buttons)
                dismiss_btns = []
            btn_bar.grid_columnconfigure(0, weight=1)
            cur_r = 0
            for idx, (ret_key, b_text, b_fg, b_hover) in enumerate(action_btns):
                ctk.CTkButton(
                    btn_bar,
                    text=b_text,
                    height=38,
                    corner_radius=8,
                    fg_color=b_fg,
                    hover_color=b_hover,
                    text_color="#FFFFFF",
                    font=ctk.CTkFont(size=12, weight="bold"),
                    command=lambda k=ret_key: _choose(k),
                ).grid(
                    row=cur_r,
                    column=0,
                    padx=0,
                    pady=(0, 6 if idx < len(action_btns) - 1 else 0),
                    sticky="ew",
                )
                cur_r += 1
            if dismiss_btns:
                ctk.CTkFrame(
                    btn_bar, height=1, fg_color=("#CBD5E1", "#26354D"), corner_radius=0
                ).grid(row=cur_r, column=0, sticky="ew", pady=(10, 10))
                cur_r += 1
                foot_row = ctk.CTkFrame(btn_bar, fg_color="transparent")
                foot_row.grid(row=cur_r, column=0, sticky="e")
                for idx, (ret_key, b_text, b_fg, b_hover) in enumerate(dismiss_btns):
                    w_d = _btn_natural_w(ret_key, b_text)
                    ctk.CTkButton(
                        foot_row,
                        text=b_text,
                        width=w_d,
                        height=36,
                        corner_radius=8,
                        fg_color=b_fg,
                        hover_color=b_hover,
                        text_color="#FFFFFF",
                        font=ctk.CTkFont(size=12, weight="bold"),
                        command=lambda k=ret_key: _choose(k),
                    ).pack(side="left", padx=(8 if idx > 0 else 0, 0))

        popup.protocol("WM_DELETE_WINDOW", lambda: _choose(resolved_close_key))
        popup.bind("<Escape>", lambda _ev: _choose(resolved_close_key))

        # Position cleanly centered over the parent GameSaveVault window
        popup.update_idletasks()
        pw = max(360, popup.winfo_reqwidth())
        ph = max(160, popup.winfo_reqheight())
        parent_w = self.winfo_width()
        parent_h = self.winfo_height()
        if parent_w > 100 and parent_h > 100:
            px = self.winfo_rootx() + (parent_w - pw) // 2
            py = self.winfo_rooty() + (parent_h - ph) // 2
        else:
            px = (popup.winfo_screenwidth() - pw) // 2
            py = (popup.winfo_screenheight() - ph) // 2
        px = max(16, px)
        py = max(16, py)
        popup.geometry(f"+{px}+{py}")

        self._apply_window_icon(popup)
        popup_icon_aid: Optional[str] = None
        try:
            popup_icon_aid = popup.after(220, lambda p=popup: self._apply_window_icon(p))
        except Exception:
            popup_icon_aid = None

        popup.deiconify()
        popup.lift()
        try:
            popup.grab_set()
            popup.focus_force()
        except Exception:
            pass

        try:
            self.wait_variable(result_var)
            return result_var.get()
        except tk.TclError:
            return resolved_close_key
        finally:
            if popup_icon_aid:
                try:
                    popup.after_cancel(popup_icon_aid)
                except Exception:
                    pass
            if self._active_modal_overlay is popup:
                self._active_modal_overlay = None
                self._active_modal_cancel_cb = None
                self._active_modal_supersede_cb = None

    def _ask_in_app_confirm(
        self,
        title: str,
        message: str,
        confirm_text: Optional[str] = None,
        cancel_text: Optional[str] = None,
        accent_color: str = "#3B82F6",
        icon_char: str = "?",
        danger: bool = False,
        detail_lines: Optional[List[str]] = None,
    ) -> bool:
        c_txt = confirm_text if confirm_text is not None else tr("common.confirm")
        x_txt = cancel_text if cancel_text is not None else tr("common.cancel")
        c_fg = "#DC2626" if danger else "#2563EB"
        c_hv = "#B91C1C" if danger else "#1D4ED8"
        choice = self._show_in_app_modal(
            title=title,
            message=message,
            buttons=[
                ("cancel", x_txt, "#334155", "#475569"),
                ("confirm", c_txt, c_fg, c_hv),
            ],
            accent_color="#EF4444" if danger else accent_color,
            icon_char=icon_char,
            detail_lines=detail_lines,
        )
        return choice == "confirm"

    # ------------------------------------------------------------------
    # Multi-Select Filter Dropdown Menu
    # ------------------------------------------------------------------
    @staticmethod
    def _filter_tag_display_label(tag: str) -> str:
        norm = _LEGACY_FILTER_TAG_ALIASES.get(tag, tag)
        key = _FILTER_TAG_TR_KEYS.get(norm)
        return tr(key) if key else str(tag)

    def _format_filter_button_label(self) -> str:
        n = len(self._active_filters)
        if n == 0:
            return tr("filter.btn_all")
        if n == 1:
            only = self._filter_tag_display_label(next(iter(self._active_filters)))
            short = only if len(only) <= 13 else only[:12] + "…"
            return tr("filter.btn_one", tag=short)
        return tr("filter.btn_many", count=n)

    def _update_filter_button_style(self) -> None:
        has_active = len(self._active_filters) > 0
        lbl = self._format_filter_button_label()
        self.filter_btn.configure(
            text=lbl,
            width=self._btn_w(lbl, min_w=168, pad=26),
            fg_color=("#2563EB", "#1E3A8A") if has_active else ("#E2E8F0", "#1E293B"),
            hover_color=("#1D4ED8", "#1D4ED8") if has_active else ("#CBD5E1", "#334155"),
            border_color=("#1D4ED8", "#3B82F6") if has_active else ("#CBD5E1", "#334155"),
            text_color=("#FFFFFF", "#F8FAFC") if has_active else ("#0F172A", "#E2E8F0"),
        )

    @staticmethod
    def _entry_matches_single_filter_tag(e: SaveEntry, tag: str) -> bool:
        norm = _LEGACY_FILTER_TAG_ALIASES.get(tag, tag)
        if norm == "selected":
            return bool(e.selected)
        if norm == "to_sync":
            return e.sync_state in (
                SyncState.CONFLICT,
                SyncState.BACKUP_NEWER,
                SyncState.LOCAL_NEWER,
                SyncState.LOCAL_ONLY,
            )
        if norm == "official":
            return e.source_type == SourceType.OFFICIAL
        if norm in ("emulator", "standalone"):
            return e.source_type == SourceType.EMULATOR
        if norm == "game_dir":
            return e.source_type == SourceType.GAME_DIR
        if norm == "system":
            return e.source_type == SourceType.SYSTEM
        if norm == "candidates":
            return bool(e.is_candidate)
        if norm == "custom":
            return bool(e.is_custom)
        if norm == "archived_only":
            return e.status == EntryStatus.ARCHIVED_ONLY
        if norm == "issues":
            return e.status in (
                EntryStatus.HEAVY,
                EntryStatus.MISSING,
                EntryStatus.INACCESSIBLE,
                EntryStatus.ERROR,
                EntryStatus.WARNING,
            )
        return False

    def _count_entries_matching_single_tag(self, tag: str) -> int:
        return sum(1 for e in self.entries if self._entry_matches_single_filter_tag(e, tag))

    def _toggle_filter_menu(self) -> None:
        if self._filter_popup_open and self._filter_popup is not None:
            self._close_filter_menu()
            return
        if self.__dict__.get("_active_modal_overlay") is not None:
            return

        self._close_floating_popups(keep_filter=True)
        self._filter_popup_open = True
        is_dark = self._is_dark_mode()
        surf_hex = "#131C2E" if is_dark else "#FFFFFF"
        border_hex = "#2563EB" if is_dark else "#3B82F6"

        popup = tk.Toplevel(self)
        popup.withdraw()
        popup.overrideredirect(True)
        popup.transient(self)
        popup.configure(bg=surf_hex)
        self._filter_popup = popup

        card = ctk.CTkFrame(
            popup,
            width=295,
            fg_color=("#FFFFFF", "#131C2E"),
            border_width=0,
            corner_radius=0,
        )
        card.pack(fill="both", expand=True)
        card.grid_columnconfigure(0, weight=1)

        hdr = ctk.CTkFrame(card, fg_color=("#F1F5F9", "#1A263D"), corner_radius=8)
        hdr.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 6))
        hdr.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            hdr,
            text=tr("filter.menu_title"),
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color=("#0F172A", "#F8FAFC"),
            anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=10, pady=6)

        clr_lbl = tr("filter.clear_all")
        ctk.CTkButton(
            hdr,
            text=clr_lbl,
            width=self._btn_w(clr_lbl, min_w=86, pad=16, small=True),
            height=24,
            corner_radius=6,
            fg_color=("#CBD5E1", "#26354D"),
            hover_color=("#94A3B8", "#334155"),
            text_color=("#0F172A", "#E2E8F0"),
            font=ctk.CTkFont(size=10, weight="bold"),
            command=self._clear_all_filters,
        ).grid(row=0, column=1, padx=(4, 6), pady=5)

        self._filter_cb_widgets.clear()
        for idx, tag in enumerate(ALL_FILTER_TAGS):
            var = self._filter_vars[tag]
            var.set(tag in self._active_filters)
            cnt = self._count_entries_matching_single_tag(tag)
            row_f = ctk.CTkFrame(card, fg_color="transparent")
            row_f.grid(row=idx + 1, column=0, sticky="ew", padx=10, pady=2)
            row_f.grid_columnconfigure(0, weight=1)

            cb = ctk.CTkCheckBox(
                row_f,
                text=self._filter_tag_display_label(tag),
                variable=var,
                height=24,
                checkbox_width=18,
                checkbox_height=18,
                corner_radius=5,
                fg_color="#2563EB",
                hover_color="#1D4ED8",
                border_color=("#94A3B8", "#475569"),
                text_color=("#0F172A", "#E2E8F0"),
                font=ctk.CTkFont(size=12),
                command=lambda t=tag: self._on_filter_tag_toggled(t),
            )
            cb.grid(row=0, column=0, sticky="w")
            self._filter_cb_widgets[tag] = cb

            ctk.CTkLabel(
                row_f,
                text=str(cnt),
                width=32,
                height=20,
                corner_radius=6,
                fg_color=("#F1F5F9", "#1E293B"),
                text_color=("#475569", "#94A3B8"),
                font=ctk.CTkFont(size=10, weight="bold"),
            ).grid(row=0, column=1, sticky="e")

        footer = ctk.CTkFrame(card, fg_color="transparent")
        footer.grid(row=len(ALL_FILTER_TAGS) + 1, column=0, sticky="ew", padx=10, pady=(6, 10))
        footer.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            footer,
            text=tr("filter.menu_hint"),
            font=ctk.CTkFont(size=10),
            text_color=("#64748B", "#94A3B8"),
            anchor="w",
        ).grid(row=0, column=0, sticky="w")

        close_lbl = tr("common.close")
        ctk.CTkButton(
            footer,
            text=close_lbl,
            width=self._btn_w(close_lbl, min_w=68, pad=18, small=True),
            height=26,
            corner_radius=6,
            fg_color="#2563EB",
            hover_color="#1D4ED8",
            text_color="#FFFFFF",
            font=ctk.CTkFont(size=11, weight="bold"),
            command=self._close_filter_menu,
        ).grid(row=0, column=1, sticky="e")

        popup.update_idletasks()
        pw = max(295, popup.winfo_reqwidth())
        ph = max(180, popup.winfo_reqheight())
        try:
            bx = self.filter_btn.winfo_rootx()
            by = self.filter_btn.winfo_rooty() + self.filter_btn.winfo_height() + 4
            sw = self.winfo_screenwidth()
            sh = self.winfo_screenheight()
            px = min(max(12, bx - 40), max(12, sw - pw - 12))
            py = min(max(40, by), max(40, sh - ph - 14))
        except Exception:
            px = max(40, self.winfo_rootx() + 180)
            py = max(80, self.winfo_rooty() + 140)

        popup.bind("<Escape>", lambda _ev: self._close_filter_menu())
        popup.geometry(f"{pw}x{ph}+{px}+{py}")
        dwm_ok = _apply_dwm_popup_style(popup, border_hex=border_hex, is_dark=is_dark, corner_pref=2)
        if not dwm_ok:
            popup.configure(highlightthickness=1, highlightbackground=border_hex)
        popup.deiconify()
        popup.lift()

    def _close_filter_menu(self) -> None:
        self._filter_popup_open = False
        if self._filter_popup is not None:
            try:
                self._filter_popup.destroy()
            except Exception:
                pass
            self._filter_popup = None

    def _close_floating_popups(
        self,
        except_select: Optional[_ThemedSelect] = None,
        keep_filter: bool = False,
    ) -> None:
        if not keep_filter:
            self._close_filter_menu()
        owner = getattr(self, "_active_select_owner", None)
        if owner is not None and owner is not except_select:
            try:
                owner.close()
            except Exception:
                self._active_select_owner = None

    def _on_root_configure(self, event) -> None:
        if event.widget is not self:
            return
        cur = (self.winfo_x(), self.winfo_y(), self.winfo_width(), self.winfo_height())
        if cur != self._last_root_geom:
            self._last_root_geom = cur
            self._close_floating_popups()

    def _is_any_popup_open(self) -> bool:
        return bool(
            self._active_modal_overlay is not None
            or getattr(self, "_active_select_owner", None) is not None
            or self._filter_popup_open
        )

    @staticmethod
    def _widget_contains_global_point(widget, x_root: int, y_root: int) -> bool:
        try:
            if widget is None or not widget.winfo_ismapped():
                return False
            wx0 = widget.winfo_rootx()
            wy0 = widget.winfo_rooty()
            return wx0 <= x_root <= wx0 + widget.winfo_width() and wy0 <= y_root <= wy0 + widget.winfo_height()
        except Exception:
            return False

    def _on_global_left_click(self, ev) -> None:
        try:
            x_root = int(getattr(ev, "x_root", -1))
            y_root = int(getattr(ev, "y_root", -1))
        except Exception:
            return
        if x_root < 0 and y_root < 0:
            return
        owner = getattr(self, "_active_select_owner", None)
        if owner is not None and not owner.contains_global_point(x_root, y_root):
            owner.close()
        if self._filter_popup_open and self._filter_popup is not None:
            inside_popup = self._widget_contains_global_point(self._filter_popup, x_root, y_root)
            inside_btn = self._widget_contains_global_point(getattr(self, "filter_btn", None), x_root, y_root)
            if not inside_popup and not inside_btn:
                self._close_filter_menu()

    def _clear_all_filters(self) -> None:
        self._active_filters.clear()
        for var in self._filter_vars.values():
            var.set(False)
        self._update_filter_button_style()
        self._render_rows()

    def _on_filter_tag_toggled(self, tag: str) -> None:
        var = self._filter_vars.get(tag)
        if var is not None and var.get():
            self._active_filters.add(tag)
        else:
            self._active_filters.discard(tag)
        self._update_filter_button_style()
        self._render_rows()

    # ------------------------------------------------------------------
    # Backup Execution, Pause / Resume & Cancellation
    # ------------------------------------------------------------------
    def _confirm_heavy_entries_before_backup(
        self,
        selected_local: List[SaveEntry],
        extra_pulls: List[SaveEntry],
        *,
        show_empty_banner: bool = True,
    ) -> Tuple[bool, List[SaveEntry], List[SaveEntry]]:
        heavy_selected = [
            e for e in selected_local
            if e.size_bytes is not None and e.size_bytes > self.config.heavy_warning_mb * 1024 * 1024
        ]
        if not heavy_selected:
            return True, selected_local, extra_pulls

        detail_lines = [
            tr("modal.heavy_item", name=e.name, size=format_bytes(e.size_bytes), files=e.file_count or 0)
            for e in sorted(heavy_selected, key=lambda x: -(x.size_bytes or 0))
        ]
        total_heavy_b = sum(e.size_bytes or 0 for e in heavy_selected)
        choice = self._show_in_app_modal(
            title=tr("modal.heavy_title", mb=self.config.heavy_warning_mb),
            message=tr("modal.heavy_msg", count=len(heavy_selected), total_size=format_bytes(total_heavy_b)),
            buttons=[
                ("cancel", tr("common.cancel"), "#334155", "#475569"),
                ("skip_heavy", tr("modal.heavy_btn_skip"), "#0284C7", "#0369A1"),
                ("include_all", tr("modal.heavy_btn_include"), "#10B981", "#059669"),
            ],
            accent_color="#F59E0B",
            icon_char="⚠",
            detail_lines=detail_lines,
        )
        if not self._is_ui_alive() or choice in (None, "cancel", "_superseded") or self._is_busy:
            self.__dict__.setdefault("_pending_push_override_ids", set()).clear()
            self.__dict__.setdefault("_pending_mc_clones", []).clear()
            if self._is_ui_alive():
                self._show_result_banner(tr("backup.banner_heavy_cancelled"), border_color="#64748B")
            return False, selected_local, extra_pulls
        if choice == "skip_heavy":
            heavy_ids = {he.entry_id for he in heavy_selected}
            for he in heavy_selected:
                he.selected = False
            extra_pulls = [e for e in extra_pulls if e.entry_id not in heavy_ids]
            pending_clones = self.__dict__.setdefault("_pending_mc_clones", [])
            if pending_clones:
                pending_clones[:] = [e for e in pending_clones if e.entry_id not in heavy_ids]
            self._render_rows(preserve_scroll=True)
            self._update_summary()
            selected_local = [e for e in self.entries if e.selected and e.exists]
            if show_empty_banner and not extra_pulls and not selected_local:
                self.__dict__.setdefault("_pending_push_override_ids", set()).clear()
                self.__dict__.setdefault("_pending_mc_clones", []).clear()
                self._show_result_banner(tr("backup.banner_heavy_none_left"), border_color="#FBBF24")
                return False, selected_local, extra_pulls
        return True, selected_local, extra_pulls

    def _materialize_pending_mc_clones(
        self, pull_entries: List[SaveEntry], cloned_mc: bool
    ) -> Tuple[List[SaveEntry], bool]:
        pending = list(self.__dict__.setdefault("_pending_mc_clones", []))
        self.__dict__.setdefault("_pending_mc_clones", []).clear()
        if not pending and cloned_mc:
            pending = [e for e in pull_entries if e.source_path and is_minecraft_world_path(e.source_path)]
        if not pending:
            return pull_entries, False
        cloned_cnt, failed_ids = self._clone_conflicted_minecraft_worlds(pending)
        if failed_ids:
            for c in pending:
                if c.entry_id in failed_ids:
                    c.selected = False
            pull_entries = [e for e in pull_entries if e.entry_id not in failed_ids]
            self._show_result_banner(
                tr("sync.mc_clone_failed_banner", count=len(failed_ids)),
                border_color="#EF4444",
            )
        self._render_rows(preserve_scroll=True)
        self._update_summary()
        return pull_entries, cloned_cnt > 0

    def _on_backup_or_cancel(self) -> None:
        if self._is_busy:
            if self._is_backup_running:
                self._on_cancel_backup_click()
            return

        self.__dict__.setdefault("_pending_push_override_ids", set()).clear()
        self.__dict__.setdefault("_pending_mc_clones", []).clear()
        selected_local = [e for e in self.entries if e.selected and e.exists]
        archived_only = [e for e in self.entries if e.status == EntryStatus.ARCHIVED_ONLY]
        missing_selected = [e for e in self.entries if e.selected and not e.exists and not e.in_current_backup]

        if not selected_local:
            banner_key = (
                "backup.banner_only_archived_or_missing"
                if (archived_only or missing_selected)
                else "backup.banner_none_selected"
            )
            self._show_result_banner(tr(banner_key), border_color="#FBBF24")
            return

        extra_pulls: List[SaveEntry] = []
        cloned_mc = False

        # Conflitti reali (entrambi i PC modificati dopo l'ultimo allineamento) -> risolvi prima di sovrascrivere
        conflicts_selected = [e for e in selected_local if e.sync_state == SyncState.CONFLICT]
        if conflicts_selected:
            c_pulls, cloned_mc, ok_res = self._resolve_conflicts_modal(conflicts_selected, defer_mc_clone=True)
            if not self._is_ui_alive() or not ok_res or self._is_busy:
                self.__dict__.setdefault("_pending_push_override_ids", set()).clear()
                self.__dict__.setdefault("_pending_mc_clones", []).clear()
                return
            extra_pulls.extend(c_pulls)
            selected_local = [e for e in self.entries if e.selected and e.exists]
            if not extra_pulls and not selected_local:
                self.__dict__.setdefault("_pending_push_override_ids", set()).clear()
                self.__dict__.setdefault("_pending_mc_clones", []).clear()
                banner_key = (
                    "backup.banner_only_archived_or_missing"
                    if (archived_only or missing_selected)
                    else "backup.banner_none_selected"
                )
                self._show_result_banner(tr(banner_key), border_color="#FBBF24")
                return

        # Protezione anti-sovrascrittura multi-PC: se alcuni giochi selezionati hanno un
        # salvataggio PIÙ RECENTE nel backup Corrente (es. fatto da un altro PC), avvisa
        # prima di sovrascriverlo (o scaricarlo) senza chiedere conferma.
        newer_in_backup = [
            e for e in selected_local
            if e.sync_state == SyncState.BACKUP_NEWER and e not in extra_pulls
        ]
        if newer_in_backup:
            detail_lines = [
                tr(
                    "modal.newer_item",
                    name=e.name,
                    pc=e.backup_machine_id or tr("common.other_pc"),
                    ts=e.last_backup_timestamp or tr("modal.newer_ts_fallback"),
                )
                for e in sorted(newer_in_backup, key=lambda x: x.name.lower())
            ]
            choice = self._show_in_app_modal(
                title=tr("modal.newer_title"),
                message=tr("modal.newer_msg", count=len(newer_in_backup)),
                buttons=[
                    ("sync_first", tr("modal.newer_btn_sync"), "#4F46E5", "#4338CA"),
                    ("skip_newer", tr("modal.newer_btn_skip"), "#0284C7", "#0369A1"),
                    ("overwrite", tr("modal.newer_btn_overwrite"), "#DC2626", "#B91C1C"),
                    ("cancel", tr("common.cancel"), "#334155", "#475569"),
                ],
                accent_color="#818CF8",
                icon_char="⇄",
                detail_lines=detail_lines,
            )
            if not self._is_ui_alive() or choice in (None, "cancel", "_superseded") or self._is_busy:
                self.__dict__.setdefault("_pending_push_override_ids", set()).clear()
                self.__dict__.setdefault("_pending_mc_clones", []).clear()
                return
            if choice == "sync_first":
                for e in newer_in_backup:
                    if e not in extra_pulls:
                        extra_pulls.append(e)
            elif choice == "skip_newer":
                for e in newer_in_backup:
                    e.selected = False
                self._render_rows(preserve_scroll=True)
                self._update_summary()
                selected_local = [e for e in self.entries if e.selected and e.exists]
                if not extra_pulls and not selected_local:
                    self.__dict__.setdefault("_pending_push_override_ids", set()).clear()
                    self.__dict__.setdefault("_pending_mc_clones", []).clear()
                    banner_key = (
                        "backup.banner_only_archived_or_missing"
                        if (archived_only or missing_selected)
                        else "backup.banner_none_selected"
                    )
                    self._show_result_banner(tr(banner_key), border_color="#FBBF24")
                    return

        ok_heavy, selected_local, extra_pulls = self._confirm_heavy_entries_before_backup(
            selected_local, extra_pulls, show_empty_banner=True
        )
        if not ok_heavy:
            return
        if not extra_pulls and not selected_local:
            self.__dict__.setdefault("_pending_push_override_ids", set()).clear()
            self.__dict__.setdefault("_pending_mc_clones", []).clear()
            banner_key = (
                "backup.banner_only_archived_or_missing"
                if (archived_only or missing_selected)
                else "backup.banner_none_selected"
            )
            self._show_result_banner(tr(banner_key), border_color="#FBBF24")
            return

        extra_pulls, _did_clone = self._materialize_pending_mc_clones(extra_pulls, cloned_mc)
        selected_local = [e for e in self.entries if e.selected and e.exists]
        if not extra_pulls and not selected_local:
            self.__dict__.setdefault("_pending_push_override_ids", set()).clear()
            return

        if extra_pulls:
            self._execute_multi_pc_sync(
                pull_entries=extra_pulls,
                run_backup_after=True,
            )
            return

        self._start_backup_worker()

    def _start_backup_worker(self, *, allow_when_busy_chain: bool = False) -> None:
        pending_overrides = self.__dict__.setdefault("_pending_push_override_ids", set())
        if not self._is_ui_alive():
            pending_overrides.clear()
            return
        if (
            bool(self.__dict__.get("_is_backup_running", False))
            or bool(self.__dict__.get("_is_sync_running", False))
            or bool(self.__dict__.get("_restore_running", False))
        ):
            pending_overrides.clear()
            return
        cur_worker = self.__dict__.get("_worker_thread")
        if cur_worker is not None and cur_worker.is_alive():
            if allow_when_busy_chain:
                try:
                    cur_worker.join(timeout=0.5)
                except Exception:
                    pass
            if cur_worker.is_alive():
                pending_overrides.clear()
                if allow_when_busy_chain:
                    if "backup_btn" in self.__dict__:
                        self._restore_backup_button()
                    self._set_busy(False, tr("backup.ready"))
                    if "_render_rows" in self.__dict__ or "_table_canvas" in self.__dict__:
                        self._render_rows(preserve_scroll=True)
                    if "_update_summary" in self.__dict__ or "summary_label" in self.__dict__:
                        self._update_summary()
                return

        selected_local = [e for e in self.entries if e.selected and e.exists]
        est_bytes = sum(e.size_bytes or 0 for e in selected_local)
        engine = BackupEngine(
            Path(self.config.destination_dir),
            self.config.compression_mode,
            keep_previous_count=self.config.keep_previous_count,
        )
        enough, free_b = engine.check_free_space(est_bytes)
        if not enough:
            ok = self._ask_in_app_confirm(
                title=tr("modal.low_space_title"),
                message=tr("modal.low_space_msg", free=format_bytes(free_b), needed=format_bytes(est_bytes)),
                confirm_text=tr("modal.low_space_btn_yes"),
                cancel_text=tr("modal.low_space_btn_no"),
                accent_color="#F59E0B",
                icon_char="⚠",
            )
            if not self._is_ui_alive():
                pending_overrides.clear()
                return
            if not ok:
                pending_overrides.clear()
                if self._is_busy:
                    self._restore_backup_button()
                    self._set_busy(False, tr("backup.status_low_space_aborted"))
                if "_render_rows" in self.__dict__ or "_table_canvas" in self.__dict__:
                    self._render_rows(preserve_scroll=True)
                self._update_summary()
                if allow_when_busy_chain:
                    self.start_scan()
                return
            if (
                bool(self.__dict__.get("_is_backup_running", False))
                or bool(self.__dict__.get("_is_sync_running", False))
                or bool(self.__dict__.get("_restore_running", False))
            ):
                pending_overrides.clear()
                return
            cur_worker = self.__dict__.get("_worker_thread")
            if cur_worker is not None and cur_worker.is_alive():
                pending_overrides.clear()
                return

        # Apply deferred conflict push overrides only once the backup actually launches
        active_overrides = self.__dict__.setdefault("_active_push_override_ids", set())
        active_overrides.clear()
        if pending_overrides:
            for e in self.entries:
                if e.entry_id in pending_overrides and e.sync_state == SyncState.CONFLICT:
                    e.sync_state = SyncState.LOCAL_NEWER
                    active_overrides.add(e.entry_id)
            pending_overrides.clear()

        self.result_banner.grid_remove()
        self._save_config_user_action(self.entries)
        self._cancel_event.clear()
        self._pause_event.clear()
        self._is_sync_running = False
        self._is_backup_running = True
        self._is_paused = False
        self._pause_started_ts = 0.0
        self._paused_total_sec = 0.0
        self._last_progress_frac = 0.0
        self._latest_progress = None
        self._smoothed_rem_sec = None
        self._last_eta_sample_ts = 0.0
        self._last_eta_sample_frac = 0.0
        self._run_estimated_total_sec = self._estimate_pre_backup_seconds()
        self._run_start_ts = time.monotonic()

        self._set_busy(True, tr("backup.starting_verify"))
        if hasattr(self, "mid_btns"):
            self.mid_btns.grid_remove()
        self.backup_btn.grid_remove()
        self.pause_btn.configure(
            text=tr("backup.pause_btn"),
            fg_color="#F59E0B",
            hover_color="#D97706",
            state="normal",
        )
        self.cancel_btn.configure(
            text=tr("backup.cancel_btn"),
            fg_color="#DC2626",
            hover_color="#B91C1C",
            state="normal",
        )
        self.pause_btn.grid(row=0, column=3, padx=(0, 6), pady=(10, 6), sticky="e")
        self.cancel_btn.grid(row=0, column=4, padx=(0, 14), pady=(10, 6), sticky="e")

        self.progress_bar.set(0.0)
        self.percent_label.configure(text="0%")
        est_str = self._format_duration_human(self._run_estimated_total_sec)
        self.eta_pill.configure(
            text=tr("backup.eta_live", elapsed=tr("common.duration_s", s=0), remaining=f"~{est_str}"),
            fg_color=("#DBEAFE", "#1E3A8A"),
            text_color=("#1D4ED8", "#93C5FD"),
        )

        entries_snapshot = [dataclasses.replace(e, warnings=list(e.warnings)) for e in self.entries]
        backup_comp_mode = self.config.compression_mode
        backup_dest_dir = self.config.destination_dir
        backup_lib_roots = list(self.config.game_library_roots)

        def worker() -> None:
            try:
                self._emit_log("INFO", tr("log.backup_start", mode=backup_comp_mode, dest=backup_dest_dir))
                report = engine.run_backup(
                    entries_snapshot,
                    game_library_roots=backup_lib_roots,
                    cancel_event=self._cancel_event,
                    pause_event=self._pause_event,
                    on_log=self._emit_log,
                    on_entry_status=lambda e, st, det: self._event_queue.put(
                        ("ENTRY_STATUS", e.entry_id, e.source_path, st, det)
                    ),
                    on_progress=lambda frac, txt: self._event_queue.put(("PROGRESS", frac, txt)),
                )
                self._event_queue.put(("BACKUP_DONE", report))
            except Exception as exc:
                self._emit_log("ERROR", tr("log.backup_error", err=exc))
                self._event_queue.put(("TASK_ERROR", str(exc)))

        self._worker_thread = threading.Thread(target=worker, daemon=True)
        self._worker_thread.start()

    def _on_pause_or_resume_backup(self) -> None:
        if not self._is_busy or not (self._is_backup_running or self._is_sync_running):
            return
        op_name = tr("backup.op_sync") if self._is_sync_running else tr("backup.op_backup")
        if not self._is_paused:
            self._is_paused = True
            self._pause_started_ts = time.monotonic()
            self._pause_event.set()
            self.pause_btn.configure(
                text=tr("backup.resume_btn"),
                fg_color="#10B981",
                hover_color="#059669",
            )
            self.progress_label.configure(
                text=tr("backup.paused_status", op=op_name)
            )
            self.eta_pill.configure(
                text=tr("backup.eta_paused"),
                fg_color=("#FEF3C7", "#451A03"),
                text_color=("#B45309", "#FCD34D"),
            )
            self._emit_log("INFO", tr("log.op_paused", op=op_name))
        else:
            if self._pause_started_ts > 0:
                self._paused_total_sec += max(0.0, time.monotonic() - self._pause_started_ts)
                self._pause_started_ts = 0.0
            self._is_paused = False
            self._pause_event.clear()
            self.pause_btn.configure(
                text=tr("backup.pause_btn"),
                fg_color="#F59E0B",
                hover_color="#D97706",
            )
            self.progress_label.configure(text=tr("backup.resuming_status", op=op_name.lower()))
            self._emit_log("INFO", tr("log.op_resumed", op=op_name))

    def _on_cancel_backup_click(self) -> None:
        if not self._is_busy or not (self._is_backup_running or self._is_sync_running):
            return
        if bool(self.__dict__.get("_cancel_modal_open", False)):
            overlay = self.__dict__.get("_active_modal_overlay")
            if overlay is not None:
                try:
                    overlay.lift()
                    overlay.focus_force()
                except Exception:
                    pass
            return
        is_sync = self._is_sync_running
        was_paused = self._is_paused
        if not was_paused:
            self._is_paused = True
            self._pause_started_ts = time.monotonic()
            self._pause_event.set()
            self.pause_btn.configure(
                text=tr("backup.resume_btn"),
                fg_color="#10B981",
                hover_color="#059669",
            )

        if is_sync:
            modal_title = tr("modal.cancel_sync_title")
            modal_msg = tr("modal.cancel_sync_msg")
            btn_specs = [
                ("resume", tr("modal.cancel_sync_btn_resume"), "#10B981", "#059669"),
                ("keep_paused", tr("modal.cancel_btn_keep_paused"), "#D97706", "#B45309"),
                ("cancel_now", tr("modal.cancel_sync_btn_stop"), "#DC2626", "#B91C1C"),
            ]
        else:
            modal_title = tr("modal.cancel_backup_title")
            modal_msg = tr("modal.cancel_backup_msg")
            btn_specs = [
                ("resume", tr("modal.cancel_backup_btn_resume"), "#10B981", "#059669"),
                ("keep_paused", tr("modal.cancel_btn_keep_paused"), "#D97706", "#B45309"),
                ("cancel_now", tr("modal.cancel_backup_btn_stop"), "#DC2626", "#B91C1C"),
            ]

        self._cancel_modal_open = True
        try:
            choice = self._show_in_app_modal(
                title=modal_title,
                message=modal_msg,
                buttons=btn_specs,
                accent_color="#EF4444",
                icon_char="⏹",
                default_close_key="keep_paused" if was_paused else "resume",
            )
        finally:
            self._cancel_modal_open = False
        if choice == "_superseded" or not self._is_ui_alive() or self._cancel_event.is_set():
            return
        # Re-verify worker state: the background task may have completed or transitioned while the modal was open
        if not (self._is_backup_running or self._is_sync_running):
            self._is_paused = False
            self._pause_event.clear()
            return
        cur_is_sync = self._is_sync_running
        cur_abort_lbl = tr("sync.aborting_status") if cur_is_sync else tr("backup.aborting_status")
        if choice == "cancel_now":
            self._cancel_event.set()
            self._pause_event.clear()
            self._is_paused = False
            self.pause_btn.configure(state="disabled")
            self.cancel_btn.configure(text=tr("backup.cancelling_btn"), state="disabled")
            self.progress_label.configure(text=cur_abort_lbl)
            self.eta_pill.configure(
                text=tr("backup.eta_stopping"),
                fg_color=("#FEE2E2", "#450A0A"),
                text_color=("#B91C1C", "#FCA5A5"),
            )
        elif choice == "resume":
            if self._pause_started_ts > 0:
                self._paused_total_sec += max(0.0, time.monotonic() - self._pause_started_ts)
                self._pause_started_ts = 0.0
            self._is_paused = False
            self._pause_event.clear()
            self.pause_btn.configure(
                text=tr("backup.pause_btn"),
                fg_color="#F59E0B",
                hover_color="#D97706",
            )
            self.progress_label.configure(
                text=tr("sync.running_plain") if cur_is_sync else tr("backup.running_status")
            )
        else:
            op_name = tr("backup.op_sync") if cur_is_sync else tr("backup.op_backup")
            self.progress_label.configure(
                text=tr("backup.paused_status", op=op_name)
            )
            self.eta_pill.configure(
                text=tr("backup.eta_paused"),
                fg_color=("#FEF3C7", "#451A03"),
                text_color=("#B45309", "#FCD34D"),
            )

    # ------------------------------------------------------------------
    # Pre-Backup & Live ETA Estimation
    # ------------------------------------------------------------------
    @staticmethod
    def _format_duration_human(seconds: float) -> str:
        s = max(1, int(round(seconds)))
        if s < 60:
            return tr("common.duration_s", s=s)
        mins, rem_s = divmod(s, 60)
        if mins < 60:
            return tr("common.duration_m", m=mins, s=rem_s)
        hrs, rem_m = divmod(mins, 60)
        return tr("common.duration_h", h=hrs, m=rem_m)

    def _estimate_pre_backup_seconds(self) -> float:
        selected_local = [e for e in self.entries if e.selected and e.exists]
        preserved_items = [
            e for e in self.entries
            if (e.status == EntryStatus.ARCHIVED_ONLY or (e.in_current_backup and not (e.selected and e.exists)))
        ]
        if not selected_local and not preserved_items:
            return 0.0

        total_sec = 0.25  # Manifest & atomic slot rotation overhead
        comp_mode = self.config.compression_mode

        for e in selected_local:
            sz = max(0, int(e.size_bytes or 0))
            fc = max(1, int(e.file_count or 1))
            is_unchanged = bool(
                e.in_current_backup
                and (
                    e.sync_state == SyncState.IN_SYNC
                    or (
                        e.sync_state == SyncState.UNKNOWN
                        and e.backup_uncompressed_bytes is not None
                        and e.backup_uncompressed_bytes == sz
                        and e.backup_file_count == fc
                    )
                )
            )
            total_sec += estimate_entry_work_seconds(
                size_bytes=sz,
                file_count=fc,
                is_unchanged=is_unchanged,
                compression_mode=comp_mode,
                is_preserved_only=False,
            )

        for pe in preserved_items:
            p_sz = max(0, int(pe.backup_uncompressed_bytes or pe.backup_compressed_bytes or 0))
            p_fc = max(1, int(pe.backup_file_count or 1))
            total_sec += estimate_entry_work_seconds(
                size_bytes=p_sz,
                file_count=p_fc,
                is_unchanged=True,
                compression_mode=comp_mode,
                is_preserved_only=True,
            )

        speed_factor = float(getattr(self, "_calibrated_speed_factor", 1.0))
        return max(1.0, total_sec * speed_factor)

    # ------------------------------------------------------------------
    # Single-Surface Canvas Table Geometry, Header & Scrolling (0 Child HWNDs)
    # ------------------------------------------------------------------
    def _is_dark_mode(self) -> bool:
        return ctk.get_appearance_mode().lower() != "light"

    def _compute_min_table_width(self) -> int:
        path_min = max(160, int(self._col_path_w)) if self._col_path_w is not None else self._col_path_min_w
        return (
            self._col_sel_w
            + self._col_icon_w
            + self._col_game_w
            + path_min
            + self._col_size_w
            + self._col_status_w
            + self._col_actions_w
        )

    def _compute_target_table_width(self) -> int:
        try:
            vw = self._table_canvas.winfo_width()
        except Exception:
            vw = 960
        if vw <= 50:
            vw = 960
        return max(vw, self._compute_min_table_width())

    def _compute_column_bounds(self, target_w: int) -> List[Tuple[int, int]]:
        """Returns [(x0, x1), ...] for the 7 columns: Sel, Icona, Gioco, Percorsi, Dim, Stato, Azioni."""
        fixed_without_path = (
            self._col_sel_w
            + self._col_icon_w
            + self._col_game_w
            + self._col_size_w
            + self._col_status_w
            + self._col_actions_w
        )
        status_w = self._col_status_w
        if self._col_path_w is not None:
            path_w = max(160, int(self._col_path_w))
            extra = max(0, target_w - (fixed_without_path + path_w))
            status_w = self._col_status_w + extra
        else:
            path_w = max(self._col_path_min_w, target_w - fixed_without_path)
        widths = [
            self._col_sel_w,
            self._col_icon_w,
            self._col_game_w,
            path_w,
            self._col_size_w,
            status_w,
            self._col_actions_w,
        ]
        bounds: List[Tuple[int, int]] = []
        cur_x = 0
        for w in widths:
            bounds.append((cur_x, cur_x + w))
            cur_x += w
        return bounds

    def _draw_header_canvas(self) -> None:
        hc = self._header_canvas
        hc.delete("all")
        self._header_img_refs.clear()

        is_dark = self._is_dark_mode()
        outer_bg = "#162032" if is_dark else "#FFFFFF"
        hdr_bg = "#243247" if is_dark else "#CBD5E1"
        hdr_border = "#334155" if is_dark else "#94A3B8"
        hdr_fg = "#F8FAFC" if is_dark else "#0F172A"
        grip_fg = "#64748B" if is_dark else "#475569"

        hc.configure(bg=outer_bg)
        target_w = self._compute_target_table_width()
        card_w = max(200, target_w - 4)
        card_img = self.icon_manager.get_card_photo(
            card_w,
            34,
            hdr_bg,
            hdr_border,
            outer_bg,
            radius=8,
        )
        self._header_img_refs.append(card_img)
        hc.create_image(2, 0, image=card_img, anchor="nw")

        bounds = self._compute_column_bounds(target_w)
        col_specs = [
            (0, tr("table.col_sel"), "center", 0, None),
            (1, tr("table.col_icon"), "center", 0, None),
            (2, tr("table.col_game"), "w", 8, "game"),
            (3, tr("table.col_paths"), "w", 8, "size"),
            (4, tr("table.col_size"), "e", -12, "status"),
            (5, tr("table.col_status"), "w", 8, None),
            (6, tr("table.col_actions"), "center", 0, None),
        ]
        for col_idx, title, anchor, pad_x, resize_target in col_specs:
            x0, x1 = bounds[col_idx]
            if anchor == "center":
                tx = (x0 + x1) // 2
            elif anchor == "w":
                tx = x0 + pad_x
            else:
                tx = x1 + pad_x
            hc.create_text(
                tx,
                17,
                text=title,
                fill=hdr_fg,
                font=("Segoe UI", 9, "bold"),
                anchor=anchor,
            )
            if resize_target is not None:
                gx = x1 - 5
                gid = hc.create_text(
                    gx,
                    17,
                    text="⋮",
                    fill=grip_fg,
                    font=("Segoe UI", 11, "bold"),
                    anchor="center",
                    tags=("hdr_grip", f"grip_{resize_target}"),
                )
                hc.tag_bind(gid, "<Enter>", lambda _e, i=gid: (hc.configure(cursor="sb_h_double_arrow"), hc.itemconfigure(i, fill="#38BDF8")))
                hc.tag_bind(gid, "<Leave>", lambda _e, i=gid, c=grip_fg: (hc.configure(cursor=""), hc.itemconfigure(i, fill=c)))

        hc.configure(scrollregion=(0, 0, target_w, 34))
        try:
            hc.xview_moveto(self._table_canvas.xview()[0])
        except Exception:
            pass

    def _sync_table_width(self, force: bool = False) -> None:
        try:
            viewport_w = self._table_canvas.winfo_width()
        except Exception:
            return
        if viewport_w <= 1:
            return
        min_w = self._compute_min_table_width()
        target_w = max(viewport_w, min_w)
        if force or viewport_w != self._table_last_viewport_w or target_w != self._table_last_target_w:
            self._table_last_viewport_w = viewport_w
            self._table_last_target_w = target_w
            self._draw_header_canvas()
            self._render_rows(preserve_scroll=True)
            if target_w <= viewport_w:
                self._table_canvas.xview_moveto(0.0)
                self._header_canvas.xview_moveto(0.0)
                if self._h_scroll_visible:
                    self._table_h_scrollbar.grid_remove()
                    self._h_scroll_visible = False

    def _xview_both(self, *args) -> None:
        self._table_canvas.xview(*args)
        first = self._table_canvas.xview()[0]
        self._header_canvas.xview_moveto(first)

    def _on_table_xscroll(self, first: str, last: str) -> None:
        self._table_h_scrollbar.set(first, last)
        try:
            f_val = float(first)
            l_val = float(last)
            self._header_canvas.xview_moveto(f_val)
            needs_h = f_val > 0.0005 or l_val < 0.9995
            if needs_h and not self._h_scroll_visible:
                self._table_h_scrollbar.grid(row=2, column=0, sticky="ew", padx=(8, 0), pady=(0, 6))
                self._h_scroll_visible = True
            elif not needs_h and self._h_scroll_visible:
                self._table_h_scrollbar.grid_remove()
                self._h_scroll_visible = False
        except Exception:
            pass

    def _apply_column_widths_to_rows(self) -> None:
        self._col_resize_after_id = None
        self._sync_table_width(force=True)

    def _setup_native_table_scrolling(self) -> None:
        canvas = self._table_canvas
        hc = self._header_canvas
        drag_state: Dict[str, object] = {"target": None, "start_x": 0, "start_w": 0}

        def _on_header_press(event) -> None:
            cx = hc.canvasx(event.x)
            bounds = self._compute_column_bounds(self._compute_target_table_width())
            target = None
            for col_idx, name in ((2, "game"), (3, "size"), (4, "status")):
                _, x1 = bounds[col_idx]
                if abs(cx - (x1 - 5)) <= 12:
                    target = name
                    break
            if target is None:
                return
            drag_state["target"] = target
            drag_state["start_x"] = event.x_root
            if target == "game":
                drag_state["start_w"] = self._col_game_w
            elif target == "size":
                b3 = bounds[3]
                drag_state["start_w"] = max(160, b3[1] - b3[0])
            elif target == "status":
                drag_state["start_w"] = self._col_size_w

        def _on_header_motion(event) -> None:
            target = drag_state.get("target")
            if not target:
                return
            dx = event.x_root - int(drag_state["start_x"])  # type: ignore[arg-type]
            start_w = int(drag_state["start_w"])  # type: ignore[arg-type]
            if target == "game":
                self._col_game_w = max(165, min(620, start_w + dx))
            elif target == "size":
                self._col_path_w = max(160, min(950, start_w + dx))
            elif target == "status":
                self._col_size_w = max(72, min(240, start_w + dx))
            self._draw_header_canvas()
            if self._col_resize_after_id is None:
                self._col_resize_after_id = self._schedule_after(18, self._apply_column_widths_to_rows)

        def _on_header_release(_event) -> None:
            if not drag_state.get("target"):
                return
            drag_state["target"] = None
            if self._col_resize_after_id is not None:
                self._cancel_after_id(self._col_resize_after_id)
                self._col_resize_after_id = None
            self._apply_column_widths_to_rows()

        hc.bind("<ButtonPress-1>", _on_header_press)
        hc.bind("<B1-Motion>", _on_header_motion)
        hc.bind("<ButtonRelease-1>", _on_header_release)

        def _on_canvas_configure(_event) -> None:
            self._sync_table_width()

        def _on_mousewheel(event) -> None:
            if self._is_any_popup_open():
                return
            if self._active_page != "backup" or not canvas.winfo_ismapped():
                return
            try:
                x, y = canvas.winfo_pointerxy()
                cx = canvas.winfo_rootx()
                cy = canvas.winfo_rooty()
                if cx <= x <= cx + canvas.winfo_width() and cy <= y <= cy + canvas.winfo_height():
                    if canvas.yview() != (0.0, 1.0):
                        step = -int(event.delta / 3)
                        if step == 0:
                            step = -24 if event.delta > 0 else 24
                        canvas.yview_scroll(step, "units")
            except Exception:
                pass

        def _on_shift_mousewheel(event) -> None:
            if self._is_any_popup_open():
                return
            if self._active_page != "backup" or not canvas.winfo_ismapped():
                return
            try:
                x, y = canvas.winfo_pointerxy()
                cx = canvas.winfo_rootx()
                cy = canvas.winfo_rooty()
                if cx <= x <= cx + canvas.winfo_width() and cy <= y <= cy + canvas.winfo_height():
                    if canvas.xview() != (0.0, 1.0):
                        step = -int(event.delta / 3)
                        if step == 0:
                            step = -24 if event.delta > 0 else 24
                        canvas.xview_scroll(step, "units")
                        self._header_canvas.xview_moveto(canvas.xview()[0])
            except Exception:
                pass

        canvas.bind("<Configure>", _on_canvas_configure)
        canvas.bind("<Motion>", self._on_table_canvas_motion)
        canvas.bind("<Leave>", self._on_table_canvas_leave)
        canvas.bind("<Button-1>", self._on_table_canvas_click)
        self.bind_all("<MouseWheel>", _on_mousewheel, add="+")
        self.bind_all("<Shift-MouseWheel>", _on_shift_mousewheel, add="+")
        self._draw_header_canvas()

    def _optimize_scrollable_frame(self, sf: ctk.CTkScrollableFrame) -> None:
        """Eliminate CustomTkinter lag on secondary pages (Ripristina, Cartelle Giochi, Impostazioni)."""
        canvas = sf._parent_canvas
        canvas.configure(yscrollincrement=18)

        state = {"fit_after": None, "bbox_after": None, "last_w": -1}

        def _apply_fit() -> None:
            state["fit_after"] = None
            try:
                w = canvas.winfo_width()
                if w > 1 and w != state["last_w"]:
                    state["last_w"] = w
                    canvas.itemconfigure(sf._create_window_id, width=w)
            except Exception:
                pass

        def _on_canvas_configure(event) -> None:
            if not sf.winfo_ismapped():
                return
            w = getattr(event, "width", canvas.winfo_width())
            if abs(w - state["last_w"]) <= 1:
                return
            if state["fit_after"] is None:
                if state["last_w"] < 0:
                    _apply_fit()
                else:
                    state["fit_after"] = self._schedule_after(45, _apply_fit)

        def _apply_bbox() -> None:
            state["bbox_after"] = None
            try:
                bbox = canvas.bbox("all")
                if bbox is not None:
                    canvas.configure(scrollregion=bbox)
            except Exception:
                pass

        def _on_inner_configure(_event) -> None:
            if not sf.winfo_ismapped():
                return
            if state["bbox_after"] is None:
                state["bbox_after"] = self._schedule_after(25, _apply_bbox)

        orig_check = getattr(sf, "check_if_master_is_canvas", None) or getattr(
            sf, "_check_if_master_is_canvas", None
        )

        def _fallback_check(widget, _sf=sf, _canvas=canvas) -> bool:
            cur = widget
            while cur is not None:
                if cur is _sf or cur is _canvas:
                    return True
                cur = getattr(cur, "master", None)
            return False

        base_check = orig_check if callable(orig_check) else _fallback_check

        def _guarded_check(widget, _orig=base_check, _sf=sf) -> bool:
            try:
                top = _sf.winfo_toplevel()
            except Exception:
                top = None
            if self._active_modal_overlay is not None:
                if top is not self._active_modal_overlay:
                    return False
            elif getattr(self, "_active_select_owner", None) is not None or self._filter_popup_open:
                return False
            return bool(_orig(widget))

        sf.check_if_master_is_canvas = _guarded_check  # type: ignore[method-assign]
        if hasattr(sf, "_check_if_master_is_canvas"):
            sf._check_if_master_is_canvas = _guarded_check  # type: ignore[method-assign]

        def _fast_mouse_wheel(event) -> None:
            if not sf.winfo_ismapped():
                return
            if sf.check_if_master_is_canvas(event.widget):
                if canvas.yview() != (0.0, 1.0):
                    step = -int(event.delta / 40)
                    if step == 0:
                        step = -1 if event.delta > 0 else 1
                    canvas.yview_scroll(step, "units")

        canvas.bind("<Configure>", _on_canvas_configure)
        sf.bind("<Configure>", _on_inner_configure)
        sf._mouse_wheel_all = _fast_mouse_wheel  # type: ignore[method-assign]

    # ------------------------------------------------------------------
    # Event Queue Polling
    # ------------------------------------------------------------------
    @staticmethod
    def _unpack_sync_pull_done_event(ev: tuple) -> Tuple[list, bool]:
        if len(ev) == 2 and isinstance(ev[1], (tuple, list)) and len(ev[1]) == 2:
            res_list, run_after = ev[1]
            return list(res_list or []), bool(run_after)
        if len(ev) >= 3:
            return list(ev[1] or []), bool(ev[2])
        return [], False

    def _restore_entry_idle_status(self, entry: SaveEntry) -> None:
        if not entry.exists and entry.in_current_backup:
            entry.status = EntryStatus.ARCHIVED_ONLY
            entry.status_detail = tr("backup.archived_detail", count=entry.backup_file_count or 0)
        elif not entry.exists:
            entry.status = EntryStatus.MISSING
            entry.status_detail = ""
        elif entry.size_bytes is not None and entry.size_bytes > self.config.heavy_warning_mb * 1024 * 1024:
            entry.status = EntryStatus.HEAVY
            entry.status_detail = f"{format_bytes(entry.size_bytes)} (> {self.config.heavy_warning_mb} MB)"
        elif entry.is_candidate and not entry.selected:
            entry.status = EntryStatus.CANDIDATE
            entry.status_detail = ""
        elif entry.warnings:
            entry.status = EntryStatus.WARNING
            entry.status_detail = tr("engine.unreadable_paths", count=len(entry.warnings))
        else:
            entry.status = EntryStatus.READY
            if entry.sync_state == SyncState.CONFLICT:
                entry.status_detail = SyncState.CONFLICT.display_label()
            elif entry.sync_state == SyncState.BACKUP_NEWER:
                entry.status_detail = SyncState.BACKUP_NEWER.display_label()
            else:
                entry.status_detail = ""

    def _commit_backup_done_state(self, report: BackupRunReport) -> None:
        """Widget-free state commit for BACKUP_DONE (safe in both live UI and _on_close headless drain)."""
        active_overrides = self.__dict__.setdefault("_active_push_override_ids", set())
        results_by_id = {r.entry_id: r for r in report.results}
        results_by_src = {
            normalize_path_key(r.source_path): r
            for r in report.results
            if r.source_path
        }
        if report.rotated and not report.cancelled:
            for entry in self.entries:
                if entry.entry_id not in results_by_id and entry.source_path:
                    matched_res = results_by_src.get(normalize_path_key(entry.source_path))
                    if matched_res is not None and matched_res.entry_id:
                        if entry.entry_id in active_overrides:
                            active_overrides.discard(entry.entry_id)
                            active_overrides.add(matched_res.entry_id)
                        entry.entry_id = matched_res.entry_id

        def _override_push_failed(res_item: Optional[GameBackupResult]) -> bool:
            if res_item is None:
                return True
            if res_item.status in (EntryStatus.ERROR, EntryStatus.MISSING, EntryStatus.PRESERVED):
                return True
            if not res_item.zip_rel_path:
                return True
            if res_item.status == EntryStatus.WARNING and bool(getattr(res_item, "reused_from_previous", False)):
                return True
            return False

        current_manifest = getattr(report, "committed_manifest", None)
        if current_manifest is None and report.rotated and not report.cancelled:
            current_manifest = load_manifest_if_exists(Path(self.config.destination_dir) / "Corrente")
        self._entries_by_id = {e.entry_id: e for e in self.entries}

        if report.rotated and not report.cancelled:
            if current_manifest:
                raw_m_entries = current_manifest.get("entries")
                by_id = {
                    str(i.get("entry_id", "")): i
                    for i in (raw_m_entries if isinstance(raw_m_entries, list) else [])
                    if isinstance(i, dict)
                }
                ts = str(current_manifest.get("timestamp", ""))
                cur_pc = str(current_manifest.get("machine_id", "") or get_machine_id())
                for entry in self.entries:
                    m = by_id.get(entry.entry_id)
                    res_item = results_by_id.get(entry.entry_id)
                    if m:
                        entry.in_current_backup = True
                        entry.archived_zip_subpath = None
                        entry.legacy_parent_entry_id = None
                        entry.backup_file_count = _safe_int(m.get("verified_count"), 0, min_v=0)
                        entry.backup_uncompressed_bytes = _safe_int(m.get("uncompressed_bytes"), 0, min_v=0)
                        entry.backup_compressed_bytes = _safe_int(m.get("compressed_bytes"), 0, min_v=0)
                        entry.last_backup_timestamp = str(m.get("updated_at") or ts)
                        entry.backup_machine_id = str(m.get("machine_id") or cur_pc)
                        if (
                            entry.selected
                            and entry.exists
                            and res_item is not None
                            and res_item.status in (EntryStatus.OK, EntryStatus.UNCHANGED)
                        ):
                            entry.sync_state = SyncState.IN_SYNC
                            mt_ns = _safe_int(m.get("latest_mtime_ns"), 0, min_v=0) or (entry.local_latest_mtime_ns or 0)
                            fcnt = _safe_int(m.get("file_count"), 0, min_v=0) or (entry.file_count or 0)
                            ubytes = _safe_int(m.get("uncompressed_bytes"), 0, min_v=0) or (entry.size_bytes or 0)
                            entry.local_latest_mtime_ns = mt_ns if mt_ns > 0 else entry.local_latest_mtime_ns
                            entry.size_bytes = ubytes
                            entry.file_count = fcnt
                            self.config.sync_baselines[entry.entry_id] = build_sync_baseline_entry(
                                m, mt_ns, fcnt, ubytes
                            )
                            continue
                    if entry.entry_id in active_overrides and _override_push_failed(res_item):
                        entry.sync_state = SyncState.CONFLICT
                    if res_item is None or res_item.status not in (
                        EntryStatus.OK,
                        EntryStatus.UNCHANGED,
                        EntryStatus.WARNING,
                        EntryStatus.ERROR,
                    ):
                        self._restore_entry_idle_status(entry)
                active_overrides.clear()
                self.config_store.save(self.config, self.entries)
            else:
                for entry in self.entries:
                    res_item = results_by_id.get(entry.entry_id)
                    if entry.entry_id in active_overrides and _override_push_failed(res_item):
                        entry.sync_state = SyncState.CONFLICT
                    if res_item is None or res_item.status not in (
                        EntryStatus.OK,
                        EntryStatus.UNCHANGED,
                        EntryStatus.WARNING,
                        EntryStatus.ERROR,
                    ):
                        self._restore_entry_idle_status(entry)
                active_overrides.clear()
        elif report.cancelled or not report.rotated:
            if active_overrides:
                for entry in self.entries:
                    if entry.entry_id in active_overrides:
                        entry.sync_state = SyncState.CONFLICT
                active_overrides.clear()
            transient_states = (
                EntryStatus.RUNNING,
                EntryStatus.VERIFYING,
                EntryStatus.OK,
                EntryStatus.UNCHANGED,
                EntryStatus.PRESERVED,
                EntryStatus.WARNING,
                EntryStatus.ERROR,
            )
            for entry in self.entries:
                if entry.status in transient_states:
                    self._restore_entry_idle_status(entry)

    def _poll_events(self) -> None:
        if not self._is_ui_alive():
            return
        needs_summary_update = False
        latest_progress: Optional[tuple[float, str]] = None
        processed = 0
        try:
            try:
                while processed < 30:
                    ev = self._event_queue.get_nowait()
                    processed += 1
                    kind = ev[0]
                    if kind == "LOG":
                        _, ts, level, msg = ev
                        self._append_log_entry(ts, level, msg)
                    elif kind == "PROGRESS":
                        _, frac, text = ev
                        latest_progress = (frac, text)
                        self._latest_progress = latest_progress
                    elif kind == "SCAN_MERGED":
                        _, merged = ev
                        self.entries = merged
                        self._entries_by_id = {e.entry_id: e for e in self.entries}
                        self._render_rows()
                        needs_summary_update = True
                    elif kind == "ENTRY_UPDATED":
                        _, entry = ev
                        existing = self._entries_by_id.get(entry.entry_id)
                        if existing is not None and existing is not entry:
                            existing.name = entry.name
                            existing.appid = entry.appid
                            existing.exists = entry.exists
                            existing.size_bytes = entry.size_bytes
                            existing.file_count = entry.file_count
                            existing.in_current_backup = entry.in_current_backup
                            existing.backup_compressed_bytes = entry.backup_compressed_bytes
                            existing.backup_uncompressed_bytes = entry.backup_uncompressed_bytes
                            existing.backup_file_count = entry.backup_file_count
                            existing.last_backup_timestamp = entry.last_backup_timestamp
                            existing.backup_machine_id = entry.backup_machine_id
                            existing.backup_latest_mtime_ns = entry.backup_latest_mtime_ns
                            existing.local_latest_mtime_ns = entry.local_latest_mtime_ns
                            existing.sync_state = entry.sync_state
                            existing.status = entry.status
                            existing.status_detail = entry.status_detail
                            existing.warnings = list(entry.warnings)
                            target_entry = existing
                        else:
                            target_entry = entry
                        self._update_entry_and_group_in_place(target_entry)
                        needs_summary_update = True
                    elif kind == "ICON_UPDATED":
                        _, appid = ev
                        self._refresh_icons_for_appid(appid)
                    elif kind == "UPDATE_AVAILABLE":
                        _, info = ev
                        self._show_update_badge(info)
                    elif kind == "ENTRY_STATUS":
                        if len(ev) >= 5:
                            _, eid, src_path, status, detail = ev[:5]
                        else:
                            _, eid, status, detail = ev
                            src_path = ""
                        entry = self._entries_by_id.get(eid)
                        if entry is None and src_path:
                            norm_src = normalize_path_key(src_path)
                            for cand in self.entries:
                                if cand.source_path and normalize_path_key(cand.source_path) == norm_src:
                                    entry = cand
                                    self._entries_by_id[cand.entry_id] = cand
                                    self._entries_by_id[eid] = cand
                                    break
                        if entry is not None:
                            entry.status = status
                            entry.status_detail = detail
                            self._update_entry_and_group_in_place(entry)
                    elif kind == "SCAN_DONE":
                        if len(ev) >= 3:
                            _, merged, scan_baselines = ev[:3]
                            if isinstance(scan_baselines, dict):
                                self.config.sync_baselines.update(scan_baselines)
                        else:
                            _, merged = ev
                        self.entries = merged
                        self._entries_by_id = {e.entry_id: e for e in self.entries}
                        try:
                            self.config_store.save(self.config, self.entries)
                        except Exception:
                            pass
                        self._render_rows()
                        needs_summary_update = True
                        self._refresh_sidebar_backup_status()
                        conflicts = [e for e in self.entries if e.sync_state == SyncState.CONFLICT]
                        to_pull = [e for e in self.entries if e.sync_state == SyncState.BACKUP_NEWER]
                        if conflicts:
                            self._set_busy(
                                False,
                                tr("backup.scan_done_conflicts", conflicts=len(conflicts), pulls=len(to_pull)),
                            )
                            self._show_result_banner(
                                tr("backup.banner_conflicts", conflicts=len(conflicts), pulls=len(to_pull)),
                                border_color="#F59E0B",
                            )
                        elif to_pull:
                            self._set_busy(
                                False,
                                tr("backup.scan_done_pulls", pulls=len(to_pull)),
                            )
                            self._show_result_banner(
                                tr("backup.banner_pulls", pulls=len(to_pull)),
                                border_color="#818CF8",
                            )
                        else:
                            self._set_busy(False, tr("backup.scan_done_ok"))
                        latest_progress = None
                        self._latest_progress = None
                        self.progress_bar.set(1.0)
                        self.percent_label.configure(text="100%")
                        self._emit_log("INFO", tr("log.scan_done", count=len(self.entries)))

                    elif kind == "SYNC_PULL_DONE":
                        results_list, run_backup_after = self._unpack_sync_pull_done_event(ev)
                        latest_progress = None
                        self._latest_progress = None
                        was_cancelled = any(getattr(r, "cancelled", False) for r in results_list) or self._cancel_event.is_set()
                        self._is_sync_running = False
                        self._is_paused = False
                        self._pause_event.clear()
                        self._run_start_ts = 0.0
                        self._smoothed_rem_sec = None

                        ok_items = [r for r in results_list if r.success]
                        fail_items = [r for r in results_list if not r.success and not getattr(r, "cancelled", False)]
                        total_files = sum(r.verified_files for r in ok_items)

                        if was_cancelled:
                            self._restore_backup_button()
                            self._set_busy(
                                False,
                                tr("sync.cancelled_status", count=len(ok_items)),
                            )
                            self.eta_pill.configure(
                                text=tr("sync.cancelled_eta"),
                                fg_color=("#FEF3C7", "#451A03"),
                                text_color=("#B45309", "#FCD34D"),
                            )
                            self._emit_log("WARNING", tr("sync.cancelled_log", count=len(ok_items)))
                            self._show_result_banner(
                                tr("sync.cancelled_banner", count=len(ok_items)),
                                border_color="#F59E0B",
                            )
                            self.start_scan()
                        elif ok_items and not fail_items:
                            self._emit_log(
                                "INFO",
                                tr("sync.pull_done_log", games=len(ok_items), files=total_files),
                            )
                            pulled_ids = {r.entry_id for r in ok_items}
                            pulled_targets = {
                                os.path.normcase(os.path.normpath(r.target_path))
                                for r in ok_items
                                if r.target_path
                            }
                            self._record_sync_baselines_from_manifest(
                                pulled_ids,
                                inspect_disk=True,
                                pulled_targets=pulled_targets,
                            )
                            for e in self.entries:
                                e_norm = (
                                    os.path.normcase(os.path.normpath(e.source_path))
                                    if e.source_path
                                    else ""
                                )
                                if e.entry_id in pulled_ids or (e_norm and e_norm in pulled_targets):
                                    e.sync_state = SyncState.IN_SYNC
                                    if e.size_bytes is not None and e.size_bytes > self.config.heavy_warning_mb * 1024 * 1024:
                                        e.status = EntryStatus.HEAVY
                                    else:
                                        e.status = EntryStatus.READY
                                    e.status_detail = SyncState.IN_SYNC.display_label()
                            if run_backup_after:
                                if self.__dict__.get("_active_modal_overlay") is not None or self._cancel_event.is_set():
                                    self._restore_backup_button()
                                    self._set_busy(False, tr("sync.pull_deferred"))
                                    if "_render_rows" in self.__dict__ or "_table_canvas" in self.__dict__:
                                        self._render_rows(preserve_scroll=True)
                                    needs_summary_update = True
                                    if self.__dict__.get("_active_modal_overlay") is None:
                                        self.start_scan()
                                else:
                                    self._start_backup_worker(allow_when_busy_chain=True)
                            else:
                                self._restore_backup_button()
                                self._set_busy(False, tr("sync.pull_done_status"))
                                self.progress_bar.set(1.0)
                                self.percent_label.configure(text="100%")
                                if "_render_rows" in self.__dict__ or "_table_canvas" in self.__dict__:
                                    self._render_rows(preserve_scroll=True)
                                needs_summary_update = True
                                self._show_result_banner(
                                    tr("sync.pull_done_banner", games=len(ok_items), files=total_files),
                                    border_color="#22C55E",
                                )
                                self.start_scan()
                        elif not results_list:
                            self._restore_backup_button()
                            self._set_busy(False, tr("sync.pull_empty_status"))
                            self._emit_log("ERROR", tr("sync.pull_empty_log"))
                            self._show_result_banner(
                                tr("sync.pull_empty_banner"),
                                border_color="#EF4444",
                            )
                            self.start_scan()
                        else:
                            self._restore_backup_button()
                            self._set_busy(False, tr("sync.pull_partial_status"))
                            err_preview = "; ".join(fail_items[0].errors[:2]) if fail_items[0].errors else tr("common.error").lower()
                            self._emit_log(
                                "ERROR",
                                tr("sync.pull_partial_log", ok=len(ok_items), err=len(fail_items), preview=err_preview),
                            )
                            self._show_result_banner(
                                tr("sync.pull_partial_banner", ok=len(ok_items), err=len(fail_items), preview=err_preview),
                                border_color="#EF4444",
                            )
                            self.start_scan()
                    elif kind == "BACKUP_DONE":
                        _, report = ev
                        latest_progress = None
                        self._latest_progress = None
                        self._handle_backup_done(report)
                    elif kind == "RESTORE_PROG":
                        _, frac, txt = ev
                        frac_clamped = max(0.0, min(1.0, float(frac)))
                        self._restore_prog_bar.set(frac_clamped)
                        self._restore_status_lbl.configure(text=txt)
                        self._restore_percent_lbl.configure(text=f"{int(round(frac_clamped * 100))}%")
                        if self._restore_start_ts > 0:
                            el_str = self._format_duration_human(max(0.1, time.monotonic() - self._restore_start_ts))
                            self._restore_eta_pill.configure(
                                text=tr("restore.eta_elapsed", elapsed=el_str),
                                fg_color=("#DBEAFE", "#1E3A8A"),
                                text_color=("#1D4ED8", "#93C5FD"),
                            )
                    elif kind == "RESTORE_DONE":
                        if len(ev) >= 5:
                            _, res, orig_mode, fatal_err, from_current = ev[:5]
                        elif len(ev) >= 4:
                            _, res, orig_mode, fatal_err = ev[:4]
                            from_current = False
                        else:
                            _, res, orig_mode = ev
                            fatal_err = None
                            from_current = False
                        self._handle_restore_done(
                            res,
                            orig_mode,
                            fatal_error=fatal_err,
                            restored_from_current=bool(from_current),
                        )
                    elif kind == "TASK_ERROR":
                        _, err = ev
                        latest_progress = None
                        self._latest_progress = None
                        self._is_backup_running = False
                        self._is_sync_running = False
                        self._is_paused = False
                        self._pause_event.clear()
                        self._run_start_ts = 0.0
                        self._smoothed_rem_sec = None
                        active_overrides = self.__dict__.setdefault("_active_push_override_ids", set())
                        if active_overrides:
                            for entry in self.entries:
                                if entry.entry_id in active_overrides:
                                    entry.sync_state = SyncState.CONFLICT
                            active_overrides.clear()
                            if "_render_rows" in self.__dict__ or "_table_canvas" in self.__dict__:
                                self._render_rows(preserve_scroll=True)
                            needs_summary_update = True
                        self._set_busy(False, tr("backup.task_error", err=err))
                        self._restore_backup_button()
                        self._show_result_banner(tr("backup.task_error", err=err), border_color="#EF4444")
            except queue.Empty:
                pass

            if latest_progress is not None:
                frac, text = latest_progress
                frac_clamped = max(0.0, min(1.0, float(frac)))
                self._last_progress_frac = frac_clamped
                self.progress_bar.set(frac_clamped)
                if not self._is_paused:
                    self.progress_label.configure(text=text)
                pct_int = int(round(frac_clamped * 100))
                self.percent_label.configure(text=f"{pct_int}%")

                if (self._is_backup_running or self._is_sync_running) and self._run_start_ts > 0 and not self._is_paused:
                    active_elapsed = max(0.05, (time.monotonic() - self._run_start_ts) - self._paused_total_sec)
                    elapsed_str = self._format_duration_human(active_elapsed)
                    if frac_clamped >= 0.992:
                        rem_str = tr("common.few_moments")
                    else:
                        prior_rem = max(0.5, self._run_estimated_total_sec * (1.0 - frac_clamped))
                        if frac_clamped >= 0.04 and active_elapsed >= 0.5:
                            dyn_rem = active_elapsed * ((1.0 - frac_clamped) / max(0.03, frac_clamped))
                            # Blend prior model and observed work-weighted rate smoothly as frac grows
                            w_dyn = min(0.92, (frac_clamped ** 0.75) * 1.15)
                            raw_rem = (w_dyn * dyn_rem) + ((1.0 - w_dyn) * prior_rem)
                        else:
                            raw_rem = prior_rem

                        if self._smoothed_rem_sec is None:
                            self._smoothed_rem_sec = raw_rem
                        else:
                            # Exponential moving average prevents sudden upward/downward spikes
                            self._smoothed_rem_sec = (0.28 * raw_rem) + (0.72 * self._smoothed_rem_sec)
                        rem_str = f"~{self._format_duration_human(max(1.0, self._smoothed_rem_sec))}"
                    self.eta_pill.configure(
                        text=tr("backup.eta_live", elapsed=elapsed_str, remaining=rem_str),
                        fg_color=("#DBEAFE", "#1E3A8A"),
                        text_color=("#1D4ED8", "#93C5FD"),
                    )

            if needs_summary_update:
                self._update_summary()
        except Exception as exc:
            try:
                self._append_log_entry(
                    time.strftime("%H:%M:%S"),
                    "ERROR",
                    tr("log.ui_event_error", err=exc),
                )
            except Exception:
                pass
            cur_worker = self.__dict__.get("_worker_thread")
            if self._is_busy and (cur_worker is None or not cur_worker.is_alive()):
                try:
                    self._is_backup_running = False
                    self._is_sync_running = False
                    self._restore_running = False
                    self._is_paused = False
                    self._pause_event.clear()
                    self._restore_backup_button()
                    self._set_busy(False, tr("backup.internal_ui_error", err=exc))
                except Exception:
                    pass
        finally:
            try:
                if self._is_ui_alive():
                    self._schedule_after(55, self._poll_events)
            except Exception:
                pass

    def _handle_backup_done(self, report: BackupRunReport) -> None:
        self._is_backup_running = False
        self._is_paused = False
        self._pause_event.clear()
        self._set_busy(False, tr("backup.done_generic"))
        self._restore_backup_button()
        if not report.cancelled and report.rotated and report.duration_seconds > 0.3 and self._run_estimated_total_sec > 0.3:
            ratio = report.duration_seconds / self._run_estimated_total_sec
            prev_factor = float(getattr(self, "_calibrated_speed_factor", 1.0))
            self._calibrated_speed_factor = max(0.45, min(2.2, (0.6 * ratio) + (0.4 * prev_factor)))
        self._run_start_ts = 0.0
        self._smoothed_rem_sec = None

        self._commit_backup_done_state(report)

        self._render_rows(preserve_scroll=True)
        self._update_summary()
        self._refresh_sidebar_backup_status()

        if report.cancelled:
            self.progress_label.configure(text=tr("backup.done_cancelled_status"))
            self.progress_bar.set(0.0)
            self.percent_label.configure(text=tr("backup.done_cancelled_pct"))
            self.eta_pill.configure(
                text=tr("backup.eta_cancelled"),
                fg_color=("#FEF3C7", "#451A03"),
                text_color=("#B45309", "#FCD34D"),
            )
            self._show_result_banner(tr("backup.done_cancelled_banner"), border_color="#FBBF24")
            return

        dur_str = self._format_duration_human(report.duration_seconds)
        if not report.rotated or report.global_errors:
            self.progress_bar.set(0.0)
            self.percent_label.configure(text=tr("common.error"))
            self.eta_pill.configure(
                text=tr("backup.eta_rotation_failed", duration=dur_str),
                fg_color=("#FEE2E2", "#450A0A"),
                text_color=("#DC2626", "#FCA5A5"),
            )
            err_preview = report.global_errors[0] if report.global_errors else tr("backup.done_rot_failed_default")
            banner_txt = tr("backup.done_rot_failed_banner", err=err_preview)
            self.progress_label.configure(text=banner_txt)
            self._emit_log("ERROR", banner_txt)
            self._show_result_banner(banner_txt, border_color="#EF4444")
            return

        self.progress_bar.set(1.0)
        self.percent_label.configure(text="100%")
        if report.error_count > 0:
            self.eta_pill.configure(
                text=tr("backup.eta_done_errors", count=report.error_count, duration=dur_str),
                fg_color=("#FEE2E2", "#450A0A"),
                text_color=("#DC2626", "#FCA5A5"),
            )
        elif report.warning_count > 0:
            self.eta_pill.configure(
                text=tr("backup.eta_done_warnings", count=report.warning_count, duration=dur_str),
                fg_color=("#FEF3C7", "#422006"),
                text_color=("#D97706", "#FDE047"),
            )
        else:
            self.eta_pill.configure(
                text=tr("backup.eta_done_ok", duration=dur_str, sec=report.duration_seconds),
                fg_color=("#DCFCE7", "#064E3B"),
                text_color=("#15803D", "#6EE7B7"),
            )
        banner_txt = tr(
            "backup.done_summary",
            sec=report.duration_seconds,
            ok=report.ok_count,
            unchanged=report.unchanged_count,
            warn=report.warning_count,
            err=report.error_count,
            verified=report.total_files_verified,
            size=format_bytes(report.total_compressed_bytes),
        )
        self.progress_label.configure(text=banner_txt)
        self._emit_log("INFO", banner_txt)

        if report.error_count > 0 or report.global_errors:
            self._show_result_banner(tr("backup.done_banner_errors", summary=banner_txt), border_color="#EF4444")
        elif report.warning_count > 0:
            self._show_result_banner(tr("backup.done_banner_warnings", summary=banner_txt), border_color="#F59E0B")
        else:
            self._show_result_banner(banner_txt, border_color="#16A34A")

    def _handle_restore_done(
        self,
        res,
        orig_mode: bool,
        fatal_error: Optional[str] = None,
        *,
        restored_from_current: bool = False,
    ) -> None:
        self._restore_running = False
        self._restore_go_btn.configure(state="normal")
        dur_sec = max(0.1, time.monotonic() - self._restore_start_ts) if self._restore_start_ts > 0 else 0.1
        self._restore_start_ts = 0.0
        ok_n = sum(1 for r in res if r.success)
        err_n = len(res) - ok_n

        if fatal_error or (not res):
            err_msg = fatal_error or tr("restore.err_no_items")
            self._set_busy(False, tr("restore.busy_error", err=err_msg))
            self._restore_prog_bar.set(0.0)
            self._restore_percent_lbl.configure(text=tr("common.error"))
            self._restore_eta_pill.configure(
                text=tr("restore.eta_err", elapsed=self._format_duration_human(dur_sec)),
                fg_color=("#FEE2E2", "#450A0A"),
                text_color=("#DC2626", "#FCA5A5"),
            )
            self._restore_status_lbl.configure(
                text=tr("restore.failed_status", err=err_msg),
                text_color="#EF4444",
            )
            self._restore_report_box.configure(state="normal")
            self._restore_report_box.delete("1.0", "end")
            self._restore_report_box.insert("end", tr("restore.report_err_line", err=err_msg) + "\n")
            self._restore_report_box.configure(state="disabled")
            self._emit_log("ERROR", tr("restore.log_prefix", msg=err_msg))
            return

        self._set_busy(False, tr("restore.done_busy"))
        self._restore_prog_bar.set(1.0)
        self._restore_percent_lbl.configure(text="100%")
        self._restore_eta_pill.configure(
            text=tr("restore.eta_done", icon="✓" if err_n == 0 else "⚠", elapsed=self._format_duration_human(dur_sec)),
            fg_color=("#DCFCE7", "#064E3B") if err_n == 0 else ("#FEF3C7", "#422006"),
            text_color=("#15803D", "#6EE7B7") if err_n == 0 else ("#D97706", "#FDE047"),
        )
        self._restore_status_lbl.configure(
            text=tr("restore.done_status", ok=ok_n, err=err_n),
            text_color="#4ADE80" if err_n == 0 else "#FB923C",
        )
        self._restore_report_box.configure(state="normal")
        self._restore_report_box.delete("1.0", "end")
        for r in res:
            if r.success:
                line = tr("restore.report_ok_item", name=r.name, files=r.verified_files, path=r.target_path) + "\n"
                self._emit_log("INFO", tr("restore.log_ok_item", name=r.name, files=r.verified_files))
            else:
                err_txt = "; ".join(r.errors)
                line = tr("restore.report_err_item", name=r.name, err=err_txt) + "\n"
                self._emit_log("ERROR", tr("restore.log_err_item", name=r.name, err=err_txt))
            self._restore_report_box.insert("end", line)
        self._restore_report_box.configure(state="disabled")

        if orig_mode and ok_n > 0:
            if restored_from_current:
                ok_items = [r for r in res if getattr(r, "success", False)]
                restored_ids = {r.entry_id for r in ok_items if getattr(r, "entry_id", None)}
                restored_targets = {
                    os.path.normcase(os.path.normpath(r.target_path))
                    for r in ok_items
                    if getattr(r, "target_path", None)
                }
                self._record_sync_baselines_from_manifest(
                    restored_ids,
                    inspect_disk=True,
                    pulled_targets=restored_targets,
                )
            self._schedule_after(250, self.start_scan)

    # ------------------------------------------------------------------
    # Single-Surface Canvas Table Rendering, Hover Marquee & Row Actions
    # ------------------------------------------------------------------
    def _filtered_entries(self) -> List[SaveEntry]:
        q = self.search_var.get().strip().lower()
        active_tags = self._active_filters
        result: List[SaveEntry] = []
        for e in self.entries:
            if q and q not in e.name.lower() and q not in e.source_path.lower() and (not e.appid or q not in e.appid):
                continue
            if active_tags:
                if not any(self._entry_matches_single_filter_tag(e, tag) for tag in active_tags):
                    continue
            result.append(e)
        return result

    @staticmethod
    def _fit_text_to_px(text: str, font_obj: tkfont.Font, max_w: int) -> Tuple[str, bool]:
        if not text or max_w <= 16:
            return ("", False)
        full_w = font_obj.measure(text)
        if full_w <= max_w:
            return (text, False)
        ell = "…"
        ell_w = font_obj.measure(ell)
        avail = max(8, max_w - ell_w)
        lo = 0
        hi = len(text)
        best = 1
        while lo <= hi:
            mid = (lo + hi) // 2
            if font_obj.measure(text[:mid]) <= avail:
                best = max(1, mid)
                lo = mid + 1
            else:
                hi = mid - 1
        return (text[:best] + ell, True)

    def _stop_marquee(self) -> None:
        self._marquee_token += 1
        if self._marquee_after_id is not None:
            self._cancel_after_id(self._marquee_after_id)
            self._marquee_after_id = None
        if self._active_marquee_zone is not None:
            z = self._active_marquee_zone
            self._active_marquee_zone = None
            try:
                self._table_canvas.itemconfigure(z["text_id"], text=z["clipped_text"])
            except Exception:
                pass

    def _start_canvas_marquee(self, zone: Dict[str, object]) -> None:
        if self._active_marquee_zone is zone:
            return
        self._stop_marquee()
        self._active_marquee_zone = zone
        token = self._marquee_token
        full_text = str(zone["full_text"])
        font_obj: tkfont.Font = zone["font_obj"]  # type: ignore[assignment]
        max_w = int(zone["max_w"])  # type: ignore[arg-type]
        text_id = int(zone["text_id"])  # type: ignore[arg-type]
        state = {"idx": 0}

        def tick() -> None:
            if token != self._marquee_token or self._active_marquee_zone is not zone:
                return
            idx = state["idx"] + 1
            state["idx"] = idx
            sub = full_text[idx:]
            if font_obj.measure(sub) <= max_w:
                try:
                    self._table_canvas.itemconfigure(text_id, text=sub)
                except Exception:
                    return

                def reset_start() -> None:
                    if token != self._marquee_token or self._active_marquee_zone is not zone:
                        return
                    state["idx"] = 0
                    try:
                        self._table_canvas.itemconfigure(text_id, text=zone["clipped_text"])
                    except Exception:
                        return
                    self._marquee_after_id = self._schedule_after(650, tick)

                self._marquee_after_id = self._schedule_after(750, reset_start)
                return

            fitted, _ = self._fit_text_to_px(sub, font_obj, max_w)
            try:
                self._table_canvas.itemconfigure(text_id, text=fitted)
            except Exception:
                return
            self._marquee_after_id = self._schedule_after(55, tick)

        self._marquee_after_id = self._schedule_after(220, tick)

    def _register_canvas_pill(
        self,
        canvas: tk.Canvas,
        *,
        x0: int,
        y0: int,
        width: int,
        height: int,
        text: str,
        bg: str,
        hover_bg: str,
        outer_bg: Tuple[int, int, int],
        border: Optional[str] = None,
        hover_border: Optional[str] = None,
        fg: str = "#FFFFFF",
        disabled: bool = False,
        is_dark: bool = True,
        command: Optional[Callable[[], None]] = None,
        tag_role: str = "pill",
    ) -> Tuple[int, int, Tuple[int, int, int, int]]:
        actual_bg = ("#1E293B" if is_dark else "#E2E8F0") if disabled else bg
        actual_border = ("#334155" if is_dark else "#CBD5E1") if disabled else (border or bg)
        actual_hover_bg = actual_bg if disabled else hover_bg
        actual_hover_border = actual_border if disabled else (hover_border or hover_bg)
        actual_fg = ("#64748B" if is_dark else "#94A3B8") if disabled else fg

        normal_img = self.icon_manager.get_pill_photo(
            width, height, actual_bg, actual_border, outer_bg=outer_bg, radius=7
        )
        hover_img = (
            normal_img
            if disabled
            else self.icon_manager.get_pill_photo(
                width, height, actual_hover_bg, actual_hover_border, outer_bg=outer_bg, radius=7
            )
        )
        self._canvas_img_refs.append(normal_img)
        if hover_img is not normal_img:
            self._canvas_img_refs.append(hover_img)

        cx = x0 + width // 2
        cy = y0 + height // 2
        img_id = canvas.create_image(cx, cy, image=normal_img, anchor="center")
        txt_id = canvas.create_text(
            cx,
            cy,
            text=text,
            fill=actual_fg,
            font=self._pill_font,
            anchor="center",
        )
        bbox = (x0, y0, x0 + width, y0 + height)
        if not disabled and command is not None:
            self._canvas_hit_boxes.append(
                {
                    "bbox": bbox,
                    "cursor": "hand2",
                    "img_id": img_id,
                    "txt_id": txt_id,
                    "normal_img": normal_img,
                    "hover_img": hover_img,
                    "command": command,
                    "role": tag_role,
                }
            )
        return (img_id, txt_id, bbox)

    def _on_table_canvas_motion(self, event) -> None:
        if self._is_any_popup_open():
            return
        canvas = self._table_canvas
        cx = canvas.canvasx(event.x)
        cy = canvas.canvasy(event.y)

        # 1. Check interactive hit boxes (last registered wins if overlapping)
        hit_idx: Optional[int] = None
        for idx in range(len(self._canvas_hit_boxes) - 1, -1, -1):
            bx0, by0, bx1, by1 = self._canvas_hit_boxes[idx]["bbox"]  # type: ignore[misc]
            if bx0 <= cx <= bx1 and by0 <= cy <= by1:
                hit_idx = idx
                break

        if hit_idx != self._hovered_hit_idx:
            if self._hovered_hit_idx is not None and 0 <= self._hovered_hit_idx < len(self._canvas_hit_boxes):
                prev = self._canvas_hit_boxes[self._hovered_hit_idx]
                if prev.get("img_id") and prev.get("normal_img"):
                    try:
                        canvas.itemconfigure(prev["img_id"], image=prev["normal_img"])  # type: ignore[arg-type]
                    except Exception:
                        pass
            self._hovered_hit_idx = hit_idx
            if hit_idx is not None:
                cur = self._canvas_hit_boxes[hit_idx]
                canvas.configure(cursor=str(cur.get("cursor", "hand2")))
                if cur.get("img_id") and cur.get("hover_img"):
                    try:
                        canvas.itemconfigure(cur["img_id"], image=cur["hover_img"])  # type: ignore[arg-type]
                    except Exception:
                        pass
            else:
                canvas.configure(cursor="")

        # 2. Check clipped text marquee zones
        matched_zone: Optional[Dict[str, object]] = None
        for z in self._canvas_marquee_zones:
            zx0, zy0, zx1, zy1 = z["bbox"]  # type: ignore[misc]
            if zx0 <= cx <= zx1 and zy0 <= cy <= zy1:
                matched_zone = z
                break

        if matched_zone is not None:
            self._start_canvas_marquee(matched_zone)
        elif self._active_marquee_zone is not None:
            self._stop_marquee()

    def _on_table_canvas_leave(self, _event) -> None:
        canvas = self._table_canvas
        if self._hovered_hit_idx is not None and 0 <= self._hovered_hit_idx < len(self._canvas_hit_boxes):
            prev = self._canvas_hit_boxes[self._hovered_hit_idx]
            if prev.get("img_id") and prev.get("normal_img"):
                try:
                    canvas.itemconfigure(prev["img_id"], image=prev["normal_img"])  # type: ignore[arg-type]
                except Exception:
                    pass
        self._hovered_hit_idx = None
        canvas.configure(cursor="")
        self._stop_marquee()

    def _on_table_canvas_click(self, event) -> None:
        if self._is_any_popup_open():
            return
        canvas = self._table_canvas
        cx = canvas.canvasx(event.x)
        cy = canvas.canvasy(event.y)
        for idx in range(len(self._canvas_hit_boxes) - 1, -1, -1):
            bx0, by0, bx1, by1 = self._canvas_hit_boxes[idx]["bbox"]  # type: ignore[misc]
            if bx0 <= cx <= bx1 and by0 <= cy <= by1:
                cmd = self._canvas_hit_boxes[idx].get("command")
                if callable(cmd):
                    cmd()
                return

    @staticmethod
    def _compute_group_check_state(group: GameGroup) -> tuple[str, bool]:
        non_arch = [e for e in group.entries if e.status != EntryStatus.ARCHIVED_ONLY]
        if not non_arch:
            return ("checked", True)
        sel_cnt = sum(1 for e in non_arch if e.selected)
        if sel_cnt == 0:
            return ("unchecked", False)
        if sel_cnt == len(non_arch):
            return ("checked", False)
        return ("partial", False)

    def _render_rows(self, preserve_scroll: bool = False) -> None:
        self._stop_marquee()
        canvas = self._table_canvas
        prev_y = canvas.yview()[0] if preserve_scroll else 0.0
        prev_x = canvas.xview()[0] if preserve_scroll else 0.0

        canvas.delete("all")
        self._canvas_img_refs.clear()
        self._canvas_hit_boxes.clear()
        self._canvas_marquee_zones.clear()
        self._hovered_hit_idx = None
        self._row_widgets.clear()
        self._group_widgets.clear()
        self._info_panel_bboxes: Optional[Dict[str, Tuple[int, int, int, int]]] = None

        is_dark = self._is_dark_mode()
        table_bg = "#162032" if is_dark else "#FFFFFF"
        canvas.configure(bg=table_bg)

        target_w = self._compute_target_table_width()
        bounds = self._compute_column_bounds(target_w)

        visible = self._filtered_entries()
        if not visible:
            self._current_groups = []
            canvas.create_text(
                target_w // 2,
                54,
                text=tr("table.empty_filtered"),
                fill="#94A3B8" if is_dark else "#64748B",
                font=("Segoe UI", 10),
                anchor="center",
            )
            canvas.configure(scrollregion=(0, 0, target_w, 120))
            return

        groups = group_save_entries(visible, enabled=self.config.group_entries)
        self._current_groups = groups

        cur_y = 2
        for group in groups:
            if len(group.entries) == 1:
                entry = group.entries[0]
                cur_y = self._draw_single_entry_canvas_row(
                    canvas,
                    cur_y,
                    target_w,
                    bounds,
                    entry,
                    display_title=group.display_name,
                    is_child=False,
                    is_last_child=True,
                )
                if self._open_info_entry_id == entry.entry_id:
                    cur_y = self._draw_inline_info_canvas_card(
                        canvas, cur_y, target_w, bounds, entry, is_child=False
                    )
            else:
                cur_y = self._draw_group_header_canvas_row(
                    canvas, cur_y, target_w, bounds, group
                )
                if group.group_key in self._expanded_groups:
                    total_c = len(group.entries)
                    for idx, sub_entry in enumerate(group.entries):
                        is_last = idx == total_c - 1
                        cur_y = self._draw_single_entry_canvas_row(
                            canvas,
                            cur_y,
                            target_w,
                            bounds,
                            sub_entry,
                            display_title=None,
                            is_child=True,
                            is_last_child=is_last,
                        )
                        if self._open_info_entry_id == sub_entry.entry_id:
                            cur_y = self._draw_inline_info_canvas_card(
                                canvas, cur_y, target_w, bounds, sub_entry, is_child=True
                            )
                    cur_y += 5

        total_h = max(60, cur_y + 8)
        canvas.configure(scrollregion=(0, 0, target_w, total_h))
        if preserve_scroll:
            try:
                canvas.yview_moveto(prev_y)
                canvas.xview_moveto(prev_x)
                self._header_canvas.xview_moveto(prev_x)
            except Exception:
                pass

    def _draw_group_header_canvas_row(
        self,
        canvas: tk.Canvas,
        y0: int,
        target_w: int,
        bounds: List[Tuple[int, int]],
        group: GameGroup,
    ) -> int:
        is_dark = self._is_dark_mode()
        is_exp = group.group_key in self._expanded_groups
        outer_bg = "#162032" if is_dark else "#FFFFFF"
        row_bg = "#1B263B" if is_dark else "#F8FAFC"
        row_bg_rgb = CARD_BG_DARK if is_dark else CARD_BG_LIGHT
        border_col = ("#3B82F6" if is_dark else "#2563EB") if is_exp else ("#28354D" if is_dark else "#CBD5E1")
        text_pri = "#F8FAFC" if is_dark else "#0F172A"
        text_sec = "#CBD5E1" if is_dark else "#334155"

        row_h = 52
        card_x = 2
        card_w = max(200, target_w - 4)
        card_img = self.icon_manager.get_card_photo(
            card_w,
            row_h,
            row_bg,
            border_col,
            outer_bg,
            radius=8,
            left_accent_hex=("#3B82F6" if is_dark else "#2563EB") if is_exp else None,
        )
        self._canvas_img_refs.append(card_img)
        card_id = canvas.create_image(card_x, y0, image=card_img, anchor="nw")
        cy = y0 + row_h // 2

        # Col 0: Tri-state Checkbox
        c0_x0, c0_x1 = bounds[0]
        cb_cx = (c0_x0 + c0_x1) // 2
        cb_state, cb_disabled = self._compute_group_check_state(group)
        cb_photo = self.icon_manager.get_checkbox_photo(
            cb_state, disabled=cb_disabled, is_dark=is_dark, outer_bg=row_bg_rgb
        )
        self._canvas_img_refs.append(cb_photo)
        cb_id = canvas.create_image(cb_cx, cy, image=cb_photo, anchor="center")
        cb_bbox = (cb_cx - 12, cy - 12, cb_cx + 12, cy + 12)
        if not cb_disabled:
            self._canvas_hit_boxes.append(
                {
                    "bbox": cb_bbox,
                    "cursor": "hand2",
                    "command": lambda g=group: self._on_toggle_group_click(g),
                    "role": "group_cb",
                }
            )

        # Col 1: Game Icon
        c1_x0, c1_x1 = bounds[1]
        ic_cx = (c1_x0 + c1_x1) // 2
        icon_photo = self.icon_manager.get_tk_icon(
            group.display_name, group.primary_source_type, group.primary_appid, is_dark=is_dark
        )
        self._canvas_img_refs.append(icon_photo)
        icon_id = canvas.create_image(ic_cx, cy, image=icon_photo, anchor="center")

        # Col 2: Display Name + Subtitle
        c2_x0, c2_x1 = bounds[2]
        name_x = c2_x0 + 8
        name_max_w = max(40, (c2_x1 - c2_x0) - 14)
        fitted_name, name_clipped = self._fit_text_to_px(group.display_name, self._name_font, name_max_w)
        name_id = canvas.create_text(
            name_x,
            y0 + 18,
            text=fitted_name,
            fill=text_pri,
            font=self._name_font,
            anchor="w",
        )
        if name_clipped:
            self._canvas_marquee_zones.append(
                {
                    "bbox": (c2_x0, y0 + 4, c2_x1, y0 + 30),
                    "text_id": name_id,
                    "full_text": group.display_name,
                    "clipped_text": fitted_name,
                    "font_obj": self._name_font,
                    "max_w": name_max_w,
                }
            )

        subtitle = tr("table.grouped_paths", source_type=group.primary_source_type.display_label(), count=len(group.entries))
        fitted_sub, _ = self._fit_text_to_px(subtitle, self._path_font, name_max_w)
        sub_id = canvas.create_text(
            name_x,
            y0 + 36,
            text=fitted_sub,
            fill="#38BDF8" if is_dark else "#0284C7",
            font=("Segoe UI", 8, "bold"),
            anchor="w",
        )

        # Col 3: Paths preview with hover marquee
        c3_x0, c3_x1 = bounds[3]
        path_x = c3_x0 + 8
        path_max_w = max(50, (c3_x1 - c3_x0) - 16)
        origins_preview = "   •   ".join(dict.fromkeys(f"{e.root_label}: {e.source_path}" for e in group.entries))
        fitted_path, path_clipped = self._fit_text_to_px(origins_preview, self._path_font, path_max_w)
        path_id = canvas.create_text(
            path_x,
            cy,
            text=fitted_path,
            fill=text_sec,
            font=self._path_font,
            anchor="w",
        )
        if path_clipped:
            self._canvas_marquee_zones.append(
                {
                    "bbox": (c3_x0, y0 + 6, c3_x1, y0 + row_h - 6),
                    "text_id": path_id,
                    "full_text": origins_preview,
                    "clipped_text": fitted_path,
                    "font_obj": self._path_font,
                    "max_w": path_max_w,
                }
            )

        # Clicking anywhere on Col 1..3 toggles expand
        self._canvas_hit_boxes.append(
            {
                "bbox": (c1_x0, y0 + 2, c3_x1, y0 + row_h - 2),
                "cursor": "hand2",
                "command": lambda gk=group.group_key: self._toggle_expand_group(gk),
                "role": "group_row_toggle",
            }
        )

        # Col 4: Group Size
        _, c4_x1 = bounds[4]
        size_id = canvas.create_text(
            c4_x1 - 8,
            cy,
            text=self._format_group_size(group),
            fill=text_pri,
            font=("Segoe UI", 9, "bold"),
            anchor="e",
        )

        # Col 5: Group Status (measured with bold _hdr_font and clamped before Col 6 action button)
        c5_x0, c5_x1 = bounds[5]
        st_text, st_color_pair = self._format_group_status(group)
        st_fg = st_color_pair[1] if is_dark else st_color_pair[0]
        pill_grp_w = self._pill_group_w
        exp_x0_limit = (target_w - 14 - pill_grp_w) - 10
        st_max_px = max(40, min(c5_x1 - 8, exp_x0_limit) - (c5_x0 + 8))
        fitted_st, _ = self._fit_text_to_px(f"●  {st_text}", self._hdr_font, st_max_px)
        status_id = canvas.create_text(
            c5_x0 + 8,
            cy,
            text=fitted_st,
            fill=st_fg,
            font=self._hdr_font,
            anchor="w",
        )

        # Col 6: Adaptive Expand/Collapse Pill (aligned 1:1 with Apri + Info + Ignora)
        exp_x1 = target_w - 14
        exp_x0 = exp_x1 - pill_grp_w
        exp_y0 = cy - ROW_PILL_H // 2
        exp_bg = "#2563EB" if is_exp else ("#283852" if is_dark else "#334155")
        exp_hov = "#1D4ED8" if is_exp else ("#354A6D" if is_dark else "#1E293B")
        exp_bdr = "#60A5FA" if is_exp else ("#4B648E" if is_dark else "#475569")
        exp_img_id, exp_txt_id, exp_bbox = self._register_canvas_pill(
            canvas,
            x0=exp_x0,
            y0=exp_y0,
            width=pill_grp_w,
            height=ROW_PILL_H,
            text=tr("table.collapse_group") if is_exp else tr("table.expand_group", count=len(group.entries)),
            bg=exp_bg,
            hover_bg=exp_hov,
            border=exp_bdr,
            hover_border="#93C5FD" if is_exp else "#64748B",
            fg="#FFFFFF" if is_exp else ("#E2E8F0" if is_dark else "#FFFFFF"),
            outer_bg=row_bg_rgb,
            is_dark=is_dark,
            command=lambda gk=group.group_key: self._toggle_expand_group(gk),
            tag_role="expand_pill",
        )

        self._group_widgets[group.group_key] = _GroupWidgets(
            group=group,
            y0=y0,
            y1=y0 + row_h,
            card_id=card_id,
            cb_id=cb_id,
            icon_id=icon_id,
            name_id=name_id,
            sub_id=sub_id,
            path_id=path_id,
            size_id=size_id,
            status_id=status_id,
            expand_img_id=exp_img_id,
            expand_txt_id=exp_txt_id,
            row_bg_rgb=row_bg_rgb,
            cb_bbox=cb_bbox,
            name_x=name_x,
            act_bbox=exp_bbox,
            expand_bbox=exp_bbox,
            name_max_w=name_max_w,
        )
        return y0 + row_h + (2 if is_exp else 4)

    def _draw_single_entry_canvas_row(
        self,
        canvas: tk.Canvas,
        y0: int,
        target_w: int,
        bounds: List[Tuple[int, int]],
        entry: SaveEntry,
        *,
        display_title: Optional[str],
        is_child: bool,
        is_last_child: bool = True,
    ) -> int:
        is_dark = self._is_dark_mode()
        outer_bg = "#162032" if is_dark else "#FFFFFF"
        if is_child:
            row_bg = "#111A2B" if is_dark else "#EFF6FF"
            row_bg_rgb = SUBROW_BG_DARK if is_dark else SUBROW_BG_LIGHT
            border_col = "#2563EB" if is_dark else "#93C5FD"
            accent_col = "#3B82F6" if is_dark else "#2563EB"
            row_h = 46
            card_x = 16
            card_w = max(200, target_w - 18)
            radius = 7
        else:
            row_bg = "#1B263B" if is_dark else "#F8FAFC"
            row_bg_rgb = CARD_BG_DARK if is_dark else CARD_BG_LIGHT
            border_col = "#28354D" if is_dark else "#CBD5E1"
            accent_col = None
            row_h = 52
            card_x = 2
            card_w = max(200, target_w - 4)
            radius = 8

        text_pri = "#F8FAFC" if is_dark else "#0F172A"
        text_sec = "#CBD5E1" if is_dark else "#334155"

        card_img = self.icon_manager.get_card_photo(
            card_w,
            row_h,
            row_bg,
            border_col,
            outer_bg,
            radius=radius,
            left_accent_hex=accent_col,
        )
        self._canvas_img_refs.append(card_img)
        card_id = canvas.create_image(card_x, y0, image=card_img, anchor="nw")
        cy = y0 + row_h // 2

        # Col 0: Checkbox
        c0_x0, c0_x1 = bounds[0]
        cb_cx = ((c0_x0 + c0_x1) // 2) + (10 if is_child else 0)
        cb_disabled = entry.status == EntryStatus.ARCHIVED_ONLY
        cb_checked = True if cb_disabled else entry.selected
        cb_photo = self.icon_manager.get_checkbox_photo(
            cb_checked, disabled=cb_disabled, is_dark=is_dark, outer_bg=row_bg_rgb
        )
        self._canvas_img_refs.append(cb_photo)
        cb_id = canvas.create_image(cb_cx, cy, image=cb_photo, anchor="center")
        cb_bbox = (cb_cx - 12, cy - 12, cb_cx + 12, cy + 12)
        if not cb_disabled:
            self._canvas_hit_boxes.append(
                {
                    "bbox": cb_bbox,
                    "cursor": "hand2",
                    "command": lambda eid=entry.entry_id: self._on_toggle_entry_click(eid),
                    "role": "entry_cb",
                }
            )

        # Col 1: Game Icon or Tree Branch Connector
        c1_x0, c1_x1 = bounds[1]
        ic_cx = (c1_x0 + c1_x1) // 2
        if not is_child:
            title_for_icon = display_title or entry.name
            icon_photo = self.icon_manager.get_tk_icon(
                title_for_icon, entry.source_type, entry.appid, is_dark=is_dark
            )
            self._canvas_img_refs.append(icon_photo)
            icon_id: Optional[int] = canvas.create_image(ic_cx, cy, image=icon_photo, anchor="center")
        else:
            branch_img = self.icon_manager.get_tree_branch_photo(is_last=is_last_child, is_dark=is_dark)
            self._canvas_img_refs.append(branch_img)
            canvas.create_image(ic_cx + 4, cy, image=branch_img, anchor="center")
            icon_id = None

        # Col 2: Name / Child Origin + Subtitle
        c2_x0, c2_x1 = bounds[2]
        name_x = c2_x0 + 8
        name_max_w = max(40, (c2_x1 - c2_x0) - 14)
        if is_child:
            lbl = entry.root_label or entry.name
            if lbl.startswith(("Mondo", "Dati Bedrock", "2Minecraft", "Legacy UWP", "Shared •")):
                shown_name = lbl
            else:
                shown_name = tr("table.child_origin", label=lbl)
        else:
            shown_name = display_title or entry.name
        use_name_font = self._child_name_font if is_child else self._name_font
        name_fg = ("#93C5FD" if is_dark else "#1D4ED8") if is_child else text_pri
        fitted_name, name_clipped = self._fit_text_to_px(shown_name, use_name_font, name_max_w)
        name_id = canvas.create_text(
            name_x,
            y0 + (16 if is_child else 18),
            text=fitted_name,
            fill=name_fg,
            font=use_name_font,
            anchor="w",
        )
        if name_clipped:
            self._canvas_marquee_zones.append(
                {
                    "bbox": (c2_x0, y0 + 3, c2_x1, y0 + 27),
                    "text_id": name_id,
                    "full_text": shown_name,
                    "clipped_text": fitted_name,
                    "font_obj": use_name_font,
                    "max_w": name_max_w,
                }
            )

        tag_text = tr("table.archived_sub") if entry.status == EntryStatus.ARCHIVED_ONLY else (
            f"{entry.source_type.display_label()}  •  {entry.root_label}"
            if not is_child
            else tr("table.expanded_item", source_type=entry.source_type.display_label())
        )
        sub_fg = "#38BDF8" if entry.status == EntryStatus.ARCHIVED_ONLY else (
            "#FBBF24" if entry.is_candidate else "#94A3B8"
        )
        fitted_sub, _ = self._fit_text_to_px(tag_text, self._path_font, name_max_w)
        sub_id = canvas.create_text(
            name_x,
            y0 + (32 if is_child else 36),
            text=fitted_sub,
            fill=sub_fg,
            font=("Segoe UI", 8, "bold"),
            anchor="w",
        )

        # Col 3: Full Source Path with hover marquee
        c3_x0, c3_x1 = bounds[3]
        path_x = c3_x0 + 8
        path_max_w = max(50, (c3_x1 - c3_x0) - 16)
        fitted_path, path_clipped = self._fit_text_to_px(entry.source_path, self._path_font, path_max_w)
        path_id = canvas.create_text(
            path_x,
            cy,
            text=fitted_path,
            fill=text_sec,
            font=self._path_font,
            anchor="w",
        )
        if path_clipped:
            self._canvas_marquee_zones.append(
                {
                    "bbox": (c3_x0, y0 + 5, c3_x1, y0 + row_h - 5),
                    "text_id": path_id,
                    "full_text": entry.source_path,
                    "clipped_text": fitted_path,
                    "font_obj": self._path_font,
                    "max_w": path_max_w,
                }
            )

        # Clicking Col 1..3 toggles the inline Info panel for this entry
        self._canvas_hit_boxes.append(
            {
                "bbox": (c1_x0, y0 + 2, c3_x1, y0 + row_h - 2),
                "cursor": "hand2",
                "command": lambda eid=entry.entry_id: self._show_entry_details(eid),
                "role": "entry_row_info",
            }
        )

        # Col 4: Size
        _, c4_x1 = bounds[4]
        size_id = canvas.create_text(
            c4_x1 - 8,
            cy,
            text=self._format_entry_size(entry),
            fill="#FB923C" if entry.status == EntryStatus.HEAVY else text_pri,
            font=("Segoe UI", 9, "bold"),
            anchor="e",
        )

        # Col 5: Status (measured with bold _hdr_font and clamped before Col 6 action buttons)
        c5_x0, c5_x1 = bounds[5]
        st_pair = STATUS_COLORS.get(entry.status, TEXT_MUTED)
        st_fg = st_pair[1] if is_dark else st_pair[0]
        act_x0_limit = (target_w - 14 - self._pill_group_w) - 10
        st_max_px = max(40, min(c5_x1 - 8, act_x0_limit) - (c5_x0 + 8))
        fitted_st, _ = self._fit_text_to_px(
            f"●  {self._format_status_text(entry)}", self._hdr_font, st_max_px
        )
        status_id = canvas.create_text(
            c5_x0 + 8,
            cy,
            text=fitted_st,
            fill=st_fg,
            font=self._hdr_font,
            anchor="w",
        )

        # Col 6: Adaptive 3 Action Pills
        pill_y0 = cy - ROW_PILL_H // 2
        del_x1 = target_w - 14
        del_x0 = del_x1 - self._pill_w_del
        info_x1 = del_x0 - ROW_PILL_GAP
        info_x0 = info_x1 - self._pill_w_info
        open_x1 = info_x0 - ROW_PILL_GAP
        open_x0 = open_x1 - self._pill_w_open

        open_img_id, open_txt_id, open_bbox = self._register_canvas_pill(
            canvas,
            x0=open_x0,
            y0=pill_y0,
            width=self._pill_w_open,
            height=ROW_PILL_H,
            text=tr("common.open"),
            bg="#2B3B55" if is_dark else "#475569",
            hover_bg="#3B4F70" if is_dark else "#334155",
            border="#475E82" if is_dark else "#64748B",
            outer_bg=row_bg_rgb,
            disabled=not entry.exists,
            is_dark=is_dark,
            command=lambda p=entry.source_path: self._open_path_in_explorer(p),
            tag_role="open_pill",
        )

        info_is_open = self._open_info_entry_id == entry.entry_id
        info_img_id, info_txt_id, info_bbox = self._register_canvas_pill(
            canvas,
            x0=info_x0,
            y0=pill_y0,
            width=self._pill_w_info,
            height=ROW_PILL_H,
            text=tr("table.pill_info_open") if info_is_open else tr("table.pill_info"),
            bg="#0284C7" if info_is_open else ("#1E40AF" if is_dark else "#2563EB"),
            hover_bg="#0369A1" if info_is_open else ("#2563EB" if is_dark else "#1D4ED8"),
            border="#38BDF8" if info_is_open else "#3B82F6",
            hover_border="#7DD3FC" if info_is_open else "#60A5FA",
            outer_bg=row_bg_rgb,
            is_dark=is_dark,
            command=lambda eid=entry.entry_id: self._show_entry_details(eid),
            tag_role="info_pill",
        )

        if entry.status == EntryStatus.ARCHIVED_ONLY:
            del_text = tr("common.delete")
            del_bg = "#B91C1C" if is_dark else "#DC2626"
            del_hov = "#DC2626" if is_dark else "#B91C1C"
            del_bdr = "#EF4444"
            del_fg = "#FFFFFF"
            del_cmd = lambda eid=entry.entry_id: self._delete_archived_entry(eid)
        elif entry.is_custom:
            del_text = tr("common.remove")
            del_bg = "#B91C1C" if is_dark else "#DC2626"
            del_hov = "#DC2626" if is_dark else "#B91C1C"
            del_bdr = "#EF4444"
            del_fg = "#FFFFFF"
            del_cmd = lambda eid=entry.entry_id: self._remove_custom_entry(eid)
        else:
            del_text = tr("common.ignore")
            del_bg = "#3F4F66" if is_dark else "#64748B"
            del_hov = "#526580" if is_dark else "#475569"
            del_bdr = "#64748B" if is_dark else "#94A3B8"
            del_fg = "#E2E8F0" if is_dark else "#FFFFFF"
            del_cmd = lambda eid=entry.entry_id: self._ignore_entry(eid)

        del_img_id, del_txt_id, del_bbox = self._register_canvas_pill(
            canvas,
            x0=del_x0,
            y0=pill_y0,
            width=self._pill_w_del,
            height=ROW_PILL_H,
            text=del_text,
            bg=del_bg,
            hover_bg=del_hov,
            border=del_bdr,
            fg=del_fg,
            outer_bg=row_bg_rgb,
            is_dark=is_dark,
            command=del_cmd,
            tag_role="del_pill",
        )

        act_bbox = (open_x0, pill_y0, del_x1, pill_y0 + ROW_PILL_H)
        self._row_widgets[entry.entry_id] = _RowWidgets(
            entry_id=entry.entry_id,
            y0=y0,
            y1=y0 + row_h,
            card_id=card_id,
            cb_id=cb_id,
            icon_id=icon_id,
            name_id=name_id,
            sub_id=sub_id,
            path_id=path_id,
            size_id=size_id,
            status_id=status_id,
            open_img_id=open_img_id,
            open_txt_id=open_txt_id,
            info_img_id=info_img_id,
            info_txt_id=info_txt_id,
            del_img_id=del_img_id,
            del_txt_id=del_txt_id,
            row_bg_rgb=row_bg_rgb,
            appid=entry.appid,
            is_child=is_child,
            cb_bbox=cb_bbox,
            name_x=name_x,
            act_bbox=act_bbox,
            open_bbox=open_bbox,
            info_bbox=info_bbox,
            del_bbox=del_bbox,
            name_max_w=name_max_w,
            display_title=(display_title or entry.name) if not is_child else None,
        )
        has_open_info = self._open_info_entry_id == entry.entry_id
        gap_after = 2 if has_open_info else (2 if is_child and not is_last_child else 4)
        return y0 + row_h + gap_after

    def _draw_inline_info_canvas_card(
        self,
        canvas: tk.Canvas,
        y0: int,
        target_w: int,
        bounds: List[Tuple[int, int]],
        entry: SaveEntry,
        *,
        is_child: bool,
    ) -> int:
        """
        Draws a coherent rounded Info container (radius=10) directly below the row,
        with Copy and Close aligned 1:1 to the Info and Delete/Ignore pills of the row above.
        """
        is_dark = self._is_dark_mode()
        outer_bg = "#162032" if is_dark else "#FFFFFF"
        panel_bg = "#0E1729" if is_dark else "#EFF6FF"
        panel_bg_rgb = hex_to_rgb(panel_bg)
        panel_border = "#38BDF8" if is_dark else "#0284C7"
        title_fg = "#38BDF8" if is_dark else "#0369A1"
        body_fg = "#CBD5E1" if is_dark else "#1E293B"

        lines = [
            tr("info.full_path", path=entry.source_path),
            tr(
                "info.summary_line",
                exists=tr("common.yes") if entry.exists else tr("common.no"),
                size=format_bytes(entry.size_bytes),
                files=entry.file_count or 0,
                status=entry.status.display_label(),
            ),
        ]
        if entry.status_detail:
            lines.append(tr("info.status_detail", detail=entry.status_detail))
        if entry.in_current_backup:
            src_pc = tr("info.in_current_from", pc=entry.backup_machine_id) if entry.backup_machine_id else ""
            lines.append(
                tr(
                    "info.in_current_line",
                    from_pc=src_pc,
                    files=entry.backup_file_count or 0,
                    size=format_bytes(entry.backup_compressed_bytes),
                    ts=entry.last_backup_timestamp or "—",
                )
            )
        if entry.notes:
            lines.append(tr("info.notes", notes=entry.notes))
        if entry.warnings:
            lines.append(tr("info.warnings", warnings=" | ".join(entry.warnings[:4])))

        card_x = 16 if is_child else 2
        card_w = max(240, target_w - card_x - 2)
        card_h = 44 + len(lines) * 18 + 8

        card_img = self.icon_manager.get_card_photo(
            card_w,
            card_h,
            panel_bg,
            panel_border,
            outer_bg,
            radius=10,
            left_accent_hex=panel_border,
        )
        self._canvas_img_refs.append(card_img)
        canvas.create_image(card_x, y0, image=card_img, anchor="nw")

        del_x1 = target_w - 14
        del_x0 = del_x1 - self._pill_w_del
        info_x1 = del_x0 - ROW_PILL_GAP
        info_x0 = info_x1 - self._pill_w_info
        hdr_btn_y0 = y0 + 8

        title_x = card_x + 14
        title_max_w = max(120, info_x0 - title_x - 12)
        raw_title = tr(
            "info.title",
            name=entry.name,
            source_type=entry.source_type.display_label(),
            root_label=entry.root_label,
        )
        fitted_title, _ = self._fit_text_to_px(raw_title, self._name_font, title_max_w)
        canvas.create_text(
            title_x,
            y0 + 21,
            text=fitted_title,
            fill=title_fg,
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        )

        copy_state: Dict[str, int] = {"txt_id": 0}

        def copy_path() -> None:
            try:
                self.clipboard_clear()
                self.clipboard_append(entry.source_path)
                if copy_state["txt_id"]:
                    canvas.itemconfigure(copy_state["txt_id"], text=tr("info.copied"), fill="#4ADE80")
            except Exception:
                pass

        _, copy_txt_id, copy_bbox = self._register_canvas_pill(
            canvas,
            x0=info_x0,
            y0=hdr_btn_y0,
            width=self._pill_w_info,
            height=ROW_PILL_H,
            text=tr("info.copy"),
            bg="#223047" if is_dark else "#DBEAFE",
            hover_bg="#2D3F5C" if is_dark else "#BFDBFE",
            border="#3B4E6E" if is_dark else "#60A5FA",
            fg="#E2E8F0" if is_dark else "#1E3A8A",
            outer_bg=panel_bg_rgb,
            is_dark=is_dark,
            command=copy_path,
            tag_role="info_copy_pill",
        )
        copy_state["txt_id"] = copy_txt_id

        _, _, close_bbox = self._register_canvas_pill(
            canvas,
            x0=del_x0,
            y0=hdr_btn_y0,
            width=self._pill_w_del,
            height=ROW_PILL_H,
            text=tr("info.close"),
            bg="#334155" if is_dark else "#CBD5E1",
            hover_bg="#475569" if is_dark else "#94A3B8",
            border="#475569" if is_dark else "#94A3B8",
            fg="#F8FAFC" if is_dark else "#0F172A",
            outer_bg=panel_bg_rgb,
            is_dark=is_dark,
            command=self._close_open_info_panel,
            tag_role="info_close_pill",
        )

        body_max_w = max(180, card_w - 28)
        line_y = y0 + 44
        for ln in lines:
            fitted_ln, _ = self._fit_text_to_px(ln, self._path_font, body_max_w)
            canvas.create_text(
                title_x,
                line_y,
                text=fitted_ln,
                fill=body_fg,
                font=("Segoe UI", 9),
                anchor="w",
            )
            line_y += 18

        self._info_panel_bboxes = {
            "card_bbox": (card_x, y0, card_x + card_w, y0 + card_h),
            "copy_bbox": copy_bbox,
            "close_bbox": close_bbox,
        }
        return y0 + card_h + 5

    def _toggle_expand_group(self, group_key: str) -> None:
        gw = self._group_widgets.get(group_key)
        if gw is None:
            return
        if group_key in self._expanded_groups:
            if self._open_info_entry_id and any(
                e.entry_id == self._open_info_entry_id for e in gw.group.entries
            ):
                self._open_info_entry_id = None
            self._expanded_groups.remove(group_key)
        else:
            self._expanded_groups.add(group_key)
        self._render_rows(preserve_scroll=True)

    def _on_toggle_group_click(self, group: GameGroup) -> None:
        if self._is_busy:
            return
        non_arch = [e for e in group.entries if e.status != EntryStatus.ARCHIVED_ONLY]
        if not non_arch:
            return
        new_sel = not all(e.selected for e in non_arch)
        self._on_toggle_group(group, new_sel)

    def _fit_status_text(self, raw_text: str) -> str:
        """Fit status text to actual Column 5 width using bold _hdr_font without overlapping Column 6 actions."""
        st_max_px = max(40, self._col_status_w - 20)
        try:
            target_w = self._compute_target_table_width()
            bounds = self._compute_column_bounds(target_w)
            c5_x0, c5_x1 = bounds[5]
            act_x0_limit = (target_w - 14 - self._pill_group_w) - 10
            st_max_px = max(40, min(c5_x1 - 8, act_x0_limit) - (c5_x0 + 8))
        except Exception:
            pass
        fitted, _ = self._fit_text_to_px(raw_text, self._hdr_font, st_max_px)
        return fitted

    def _on_toggle_group(self, group: GameGroup, selected: bool) -> None:
        is_dark = self._is_dark_mode()
        for e in group.entries:
            if e.status == EntryStatus.ARCHIVED_ONLY:
                continue
            e.selected = selected
            if e.is_candidate and selected and e.status == EntryStatus.CANDIDATE:
                e.status = EntryStatus.READY
                e.status_detail = tr("backup.entry_confirmed_detail")
            rw = self._row_widgets.get(e.entry_id)
            if rw is not None:
                cb_photo = self.icon_manager.get_checkbox_photo(
                    selected, disabled=False, is_dark=is_dark, outer_bg=rw.row_bg_rgb
                )
                self._canvas_img_refs.append(cb_photo)
                self._table_canvas.itemconfigure(rw.cb_id, image=cb_photo)
                st_pair = STATUS_COLORS.get(e.status, TEXT_MUTED)
                self._table_canvas.itemconfigure(
                    rw.status_id,
                    text=self._fit_status_text(f"●  {self._format_status_text(e)}"),
                    fill=st_pair[1] if is_dark else st_pair[0],
                )
        gw = self._group_widgets.get(group.group_key)
        if gw is not None:
            cb_state, cb_disabled = self._compute_group_check_state(group)
            cb_photo = self.icon_manager.get_checkbox_photo(
                cb_state, disabled=cb_disabled, is_dark=is_dark, outer_bg=gw.row_bg_rgb
            )
            self._canvas_img_refs.append(cb_photo)
            self._table_canvas.itemconfigure(gw.cb_id, image=cb_photo)
            st_txt, st_col = self._format_group_status(group)
            self._table_canvas.itemconfigure(
                gw.status_id,
                text=self._fit_status_text(f"●  {st_txt}"),
                fill=st_col[1] if is_dark else st_col[0],
            )
        self._save_config_user_action(self.entries)
        self._update_summary()

    def _on_quick_group_toggle(self) -> None:
        self.config.group_entries = self.group_toggle_var.get()
        self._save_config_user_action()
        self._render_rows()

    def _update_entry_and_group_in_place(self, entry: SaveEntry) -> None:
        is_dark = self._is_dark_mode()
        rw = self._row_widgets.get(entry.entry_id)
        if rw is not None:
            if not rw.is_child:
                if rw.display_title and rw.display_title.startswith("AppID ") and not entry.name.startswith("AppID "):
                    rw.display_title = extract_base_game_name(entry) or entry.name
                row_label = (
                    rw.display_title
                    if (rw.display_title and not rw.display_title.startswith("AppID "))
                    else entry.name
                )
                fitted_name, _ = self._fit_text_to_px(row_label, self._name_font, rw.name_max_w)
                self._table_canvas.itemconfigure(rw.name_id, text=fitted_name)
            rw.appid = entry.appid
            self._table_canvas.itemconfigure(
                rw.size_id,
                text=self._format_entry_size(entry),
                fill="#FB923C" if entry.status == EntryStatus.HEAVY else ("#F8FAFC" if is_dark else "#0F172A"),
            )
            st_pair = STATUS_COLORS.get(entry.status, TEXT_MUTED)
            self._table_canvas.itemconfigure(
                rw.status_id,
                text=self._fit_status_text(f"●  {self._format_status_text(entry)}"),
                fill=st_pair[1] if is_dark else st_pair[0],
            )
            if rw.icon_id is not None:
                icon_title = rw.display_title or extract_base_game_name(entry) or entry.name
                ic_photo = self.icon_manager.get_tk_icon(icon_title, entry.source_type, entry.appid, is_dark=is_dark)
                self._canvas_img_refs.append(ic_photo)
                self._table_canvas.itemconfigure(rw.icon_id, image=ic_photo)

        for gw in self._group_widgets.values():
            if any(e.entry_id == entry.entry_id for e in gw.group.entries):
                if gw.group.display_name.startswith("AppID ") and not entry.name.startswith("AppID "):
                    new_disp = extract_base_game_name(entry) or entry.name
                    gw.group.display_name = new_disp
                    fitted_gname, _ = self._fit_text_to_px(new_disp, self._name_font, gw.name_max_w)
                    self._table_canvas.itemconfigure(gw.name_id, text=fitted_gname)
                    ic_photo = self.icon_manager.get_tk_icon(
                        gw.group.display_name, gw.group.primary_source_type, gw.group.primary_appid, is_dark=is_dark
                    )
                    self._canvas_img_refs.append(ic_photo)
                    self._table_canvas.itemconfigure(gw.icon_id, image=ic_photo)
                self._table_canvas.itemconfigure(gw.size_id, text=self._format_group_size(gw.group))
                st_txt, st_col = self._format_group_status(gw.group)
                self._table_canvas.itemconfigure(
                    gw.status_id,
                    text=self._fit_status_text(f"●  {st_txt}"),
                    fill=st_col[1] if is_dark else st_col[0],
                )
                cb_state, cb_disabled = self._compute_group_check_state(gw.group)
                cb_photo = self.icon_manager.get_checkbox_photo(
                    cb_state, disabled=cb_disabled, is_dark=is_dark, outer_bg=gw.row_bg_rgb
                )
                self._canvas_img_refs.append(cb_photo)
                self._table_canvas.itemconfigure(gw.cb_id, image=cb_photo)

    def _refresh_icons_for_appid(self, key_or_appid: str) -> None:
        self.icon_manager.flush_pending_invalidations()
        is_dark = self._is_dark_mode()
        for eid, rw in self._row_widgets.items():
            e = self._entries_by_id.get(eid)
            if e is not None and rw.icon_id is not None:
                icon_title = rw.display_title or extract_base_game_name(e) or e.name
                if (
                    rw.appid == key_or_appid
                    or icon_title == key_or_appid
                    or e.name == key_or_appid
                    or key_or_appid in e.name
                ):
                    ic_photo = self.icon_manager.get_tk_icon(icon_title, e.source_type, e.appid, is_dark=is_dark)
                    self._canvas_img_refs.append(ic_photo)
                    self._table_canvas.itemconfigure(rw.icon_id, image=ic_photo)
        for gw in self._group_widgets.values():
            if gw.group.primary_appid == key_or_appid or gw.group.display_name == key_or_appid:
                ic_photo = self.icon_manager.get_tk_icon(
                    gw.group.display_name, gw.group.primary_source_type, gw.group.primary_appid, is_dark=is_dark
                )
                self._canvas_img_refs.append(ic_photo)
                self._table_canvas.itemconfigure(gw.icon_id, image=ic_photo)

    def _on_toggle_entry_click(self, entry_id: str) -> None:
        if self._is_busy:
            return
        entry = self._entries_by_id.get(entry_id)
        if entry is None or entry.status == EntryStatus.ARCHIVED_ONLY:
            return
        self._on_toggle_entry(entry_id, not entry.selected)

    def _on_toggle_entry(self, entry_id: str, selected: bool) -> None:
        if self._is_busy:
            return
        is_dark = self._is_dark_mode()
        entry = self._entries_by_id.get(entry_id)
        if entry is None:
            return
        entry.selected = selected
        if entry.is_candidate and selected and entry.status == EntryStatus.CANDIDATE:
            entry.status = EntryStatus.READY
            entry.status_detail = tr("backup.entry_confirmed_detail")
        rw = self._row_widgets.get(entry_id)
        if rw is not None:
            cb_photo = self.icon_manager.get_checkbox_photo(
                selected, disabled=False, is_dark=is_dark, outer_bg=rw.row_bg_rgb
            )
            self._canvas_img_refs.append(cb_photo)
            self._table_canvas.itemconfigure(rw.cb_id, image=cb_photo)
        self._update_entry_and_group_in_place(entry)
        self._save_config_user_action(self.entries)
        self._update_summary()

    def _bulk_select_visible(self, select: bool) -> None:
        if self._is_busy:
            return
        for entry in self._filtered_entries():
            if entry.status == EntryStatus.ARCHIVED_ONLY:
                continue
            entry.selected = select
            if entry.is_candidate and select and entry.status == EntryStatus.CANDIDATE:
                entry.status = EntryStatus.READY
        self._render_rows(preserve_scroll=True)
        self._save_config_user_action(self.entries)
        self._update_summary()

    def _ignore_entry(self, entry_id: str) -> None:
        if self._is_busy:
            return
        entry = self._entries_by_id.get(entry_id)
        if entry is None:
            return
        if entry.in_current_backup:
            if not self._ask_in_app_confirm(
                title=tr("modal.ignore_title"),
                message=tr("modal.ignore_msg", name=entry.name),
                confirm_text=tr("modal.ignore_btn"),
                cancel_text=tr("common.cancel"),
                accent_color="#F59E0B",
                icon_char="👁",
            ):
                return
            if not self._is_ui_alive() or self._is_busy or is_any_rotation_active():
                return
            entry = self._entries_by_id.get(entry_id)
            if entry is None:
                return
        if self._open_info_entry_id == entry_id:
            self._open_info_entry_id = None
        entry.ignored = True
        entry.selected = False
        self.config.entries[entry.entry_id] = entry.to_config_dict()
        self.entries = [e for e in self.entries if e.entry_id != entry_id]
        self._entries_by_id.pop(entry_id, None)
        self._save_config_user_action(self.entries)
        self._render_rows(preserve_scroll=True)
        self._update_summary()

    def _purge_config_entry_by_id_or_path(self, entry_id: str, source_path: str) -> None:
        ids_to_purge: Set[str] = {entry_id}
        self.config.entries.pop(entry_id, None)
        canon_k = canonical_portable_key(source_path) if source_path else ""
        if canon_k:
            stale = [
                cid
                for cid, cd in self.config.entries.items()
                if isinstance(cd, dict) and canonical_portable_key(str(cd.get("source_path", ""))) == canon_k
            ]
            for cid in stale:
                ids_to_purge.add(cid)
                self.config.entries.pop(cid, None)
        for pid in ids_to_purge:
            if isinstance(self.config.sync_baselines, dict):
                self.config.sync_baselines.pop(pid, None)
            by_dest = getattr(self.config, "sync_baselines_by_dest", None)
            if isinstance(by_dest, dict):
                for dest_map in by_dest.values():
                    if isinstance(dest_map, dict):
                        dest_map.pop(pid, None)

    def _remove_custom_entry(self, entry_id: str) -> None:
        if self._is_busy or is_any_rotation_active():
            return
        entry = self._entries_by_id.get(entry_id)
        if entry is None:
            return
        keep_zip_hidden = False
        deleted_zip = False
        if entry.in_current_backup:
            choice = self._show_in_app_modal(
                title=tr("modal.remove_custom_title"),
                message=tr("modal.remove_custom_msg", name=entry.name),
                buttons=[
                    ("cancel", tr("common.cancel"), "#334155", "#475569"),
                    ("list_only", tr("modal.remove_custom_btn_list"), "#0284C7", "#0369A1"),
                    ("delete_zip", tr("modal.remove_custom_btn_del"), "#DC2626", "#B91C1C"),
                ],
                accent_color="#EF4444",
                icon_char="🗑",
            )
            if not self._is_ui_alive() or choice in (None, "cancel", "_superseded") or self._is_busy or is_any_rotation_active():
                return
            entry = self._entries_by_id.get(entry_id)
            if entry is None:
                return
            if choice == "delete_zip":
                ok, msg = remove_entry_from_current_backup(
                    Path(self.config.destination_dir),
                    entry_id,
                    source_path=entry.source_path,
                    game_library_roots=self.config.game_library_roots,
                )
                if not ok:
                    self._show_result_banner(msg, border_color="#EF4444")
                    return
                deleted_zip = True
            elif choice == "list_only":
                keep_zip_hidden = True
        if self._open_info_entry_id == entry_id:
            self._open_info_entry_id = None
        if keep_zip_hidden:
            entry.ignored = True
            entry.selected = False
            self.config.entries[entry.entry_id] = entry.to_config_dict()
        else:
            self._purge_config_entry_by_id_or_path(entry_id, entry.source_path)
        self.entries = [e for e in self.entries if e.entry_id != entry_id]
        self._entries_by_id.pop(entry_id, None)
        self._save_config_user_action(self.entries)
        self._render_rows(preserve_scroll=True)
        self._update_summary()
        self._refresh_sidebar_backup_status()

    def _delete_archived_entry(self, entry_id: str) -> None:
        if self._is_busy or is_any_rotation_active():
            return
        entry = self._entries_by_id.get(entry_id)
        if entry is None:
            return
        if not self._ask_in_app_confirm(
            title=tr("modal.delete_archived_title"),
            message=tr("modal.delete_archived_msg", name=entry.name),
            confirm_text=tr("modal.delete_archived_btn"),
            cancel_text=tr("common.cancel"),
            danger=True,
            icon_char="🗑",
        ):
            return
        if not self._is_ui_alive() or self._is_busy or is_any_rotation_active():
            return
        entry = self._entries_by_id.get(entry_id)
        if entry is None:
            return
        ok, msg = remove_entry_from_current_backup(
            Path(self.config.destination_dir),
            entry_id,
            source_path=entry.source_path,
            game_library_roots=self.config.game_library_roots,
        )
        if not ok:
            self._show_result_banner(msg, border_color="#EF4444")
            return
        if self._open_info_entry_id == entry_id:
            self._open_info_entry_id = None
        self._purge_config_entry_by_id_or_path(entry_id, entry.source_path)
        self.entries = [e for e in self.entries if e.entry_id != entry_id]
        self._entries_by_id.pop(entry_id, None)
        self._save_config_user_action(self.entries)
        self._render_rows(preserve_scroll=True)
        self._update_summary()
        self._refresh_sidebar_backup_status()
        self._emit_log("INFO", tr("log.archived_deleted", name=entry.name))

    # ------------------------------------------------------------------
    # Inline Per-Row Toggle Info Accordion, Logs & Helpers
    # ------------------------------------------------------------------
    def _close_open_info_panel(self) -> None:
        if self._open_info_entry_id is not None:
            self._open_info_entry_id = None
            self._render_rows(preserve_scroll=True)

    def _ensure_y_range_visible(self, y_top: int, y_bot: int) -> None:
        try:
            canvas = self._table_canvas
            canvas.update_idletasks()
            bbox = canvas.bbox("all")
            if not bbox or bbox[3] <= 0:
                return
            total_h = float(bbox[3])
            view_h = float(canvas.winfo_height())
            if total_h <= view_h:
                return
            top_frac, bot_frac = canvas.yview()
            vis_top = top_frac * total_h
            vis_bot = bot_frac * total_h
            if y_bot + 10 > vis_bot:
                new_top = min(total_h - view_h, vis_top + ((y_bot + 10) - vis_bot))
                canvas.yview_moveto(max(0.0, new_top / total_h))
        except Exception:
            pass

    def _show_entry_details(self, entry_id: str) -> None:
        if self._open_info_entry_id == entry_id:
            self._close_open_info_panel()
            return
        if entry_id not in self._entries_by_id:
            return
        self._open_info_entry_id = entry_id
        self._render_rows(preserve_scroll=True)
        if self._info_panel_bboxes is not None:
            _, cy0, _, cy1 = self._info_panel_bboxes["card_bbox"]
            self._schedule_after(15, lambda t=cy0, b=cy1: self._ensure_y_range_visible(t, b))

    def _show_result_banner(self, text: str, border_color: str = "#16A34A") -> None:
        self.result_banner.configure(border_color=border_color)
        self.result_banner_lbl.configure(text=text)
        self.result_banner.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 6))

    def _validate_destination_dir(self, raw_dest: str) -> Tuple[bool, str]:
        cleaned = (raw_dest or "").strip()
        if not cleaned:
            return False, tr("backup.dest_err_empty")
        p = Path(os.path.normpath(cleaned))
        if not p.is_absolute():
            return False, tr("backup.dest_err_relative")
        if self._is_system_drive_root(p):
            return False, tr("backup.dest_err_sysroot")
        extra_forb: List[Path] = [self.data_dir]
        for lib_r in self.config.game_library_roots:
            if not lib_r:
                continue
            p_lib = Path(lib_r)
            try:
                resolved_lib = p_lib.resolve()
            except OSError:
                resolved_lib = Path(os.path.abspath(lib_r))
            if resolved_lib.parent == resolved_lib:
                continue
            extra_forb.append(p_lib)
        forbidden, reason = is_forbidden_library_or_dest_root(
            p,
            extra_forbidden=tuple(extra_forb),
            allow_temp=True,
            allow_secondary_drive_root=False,
        )
        if forbidden:
            return False, tr("backup.dest_err_forbidden", reason=reason)
        if getattr(self, "app_dir", None) and normalize_path_key(str(p)) == normalize_path_key(str(self.app_dir)):
            return False, tr("backup.dest_err_forbidden", reason=str(self.app_dir))
        for e in self.entries:
            if e.exists and e.source_path and _paths_overlap(p, Path(e.source_path)):
                return False, tr("backup.dest_err_overlap", name=e.name)
        return True, ""

    def _choose_destination(self) -> None:
        if self._is_busy:
            return
        chosen = filedialog.askdirectory(title=tr("backup.dest_choose_title"), initialdir=self.config.destination_dir)
        if not chosen or self._is_busy:
            return
        norm_dest = os.path.normpath(chosen)
        ok_dest, dest_err = self._validate_destination_dir(norm_dest)
        if not ok_dest:
            self._show_result_banner(f"⚠ {dest_err}", border_color="#EF4444")
            return
        if normalize_path_key(self.config.destination_dir) != normalize_path_key(norm_dest):
            switch_config_destination(self.config, norm_dest)
            self.dest_var.set(self.config.destination_dir)
            self.entries = []
            self._entries_by_id.clear()
            self._open_info_entry_id = None
            self._save_config_user_action(None)
            self._render_rows()
            self._update_summary()
            self._refresh_sidebar_backup_status()
            self.start_scan()

    def _open_destination_folder(self) -> None:
        p = Path(self.config.destination_dir)
        try:
            p.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._show_result_banner(tr("backup.dest_open_error", err=exc), border_color="#EF4444")
            return
        self._open_path_in_explorer(str(p))

    @staticmethod
    def _open_path_in_explorer(path_str: str) -> None:
        if not path_str:
            return
        try:
            if Path(path_str).exists():
                os.startfile(path_str)  # type: ignore[attr-defined]
        except OSError:
            pass

    def _set_busy(self, busy: bool, status_text: str) -> None:
        self._is_busy = busy
        state = "disabled" if busy else "normal"
        self.scan_btn.configure(state=state)
        if hasattr(self, "sync_btn"):
            self.sync_btn.configure(state=state)
        self.change_dest_btn.configure(state=state)
        self.open_dest_btn.configure(state=state)
        self.sel_all_btn.configure(state=state)
        self.desel_all_btn.configure(state=state)
        self.progress_label.configure(text=status_text)

    def _record_sync_baselines_from_manifest(
        self,
        entry_ids: Set[str],
        *,
        inspect_disk: bool = False,
        pulled_targets: Optional[Set[str]] = None,
    ) -> None:
        if not entry_ids and not pulled_targets:
            return
        cur_dir = Path(self.config.destination_dir) / "Corrente"
        raw_manifest = load_manifest_if_exists(cur_dir)
        expanded, _ = expand_legacy_minecraft_manifest(raw_manifest, snapshot_dir=cur_dir)
        if not expanded or not isinstance(expanded.get("entries"), list):
            return
        by_id = {str(i.get("entry_id", "")): i for i in expanded["entries"] if isinstance(i, dict)}
        by_key: Dict[str, dict] = {}
        for mitem in expanded["entries"]:
            if isinstance(mitem, dict):
                for mk in _cross_pc_match_keys(str(mitem.get("source_path", "")), self.config.game_library_roots):
                    by_key.setdefault(mk, mitem)

        changed = False
        target_set = pulled_targets or set()
        for entry in self.entries:
            e_norm = os.path.normcase(os.path.normpath(entry.source_path)) if entry.source_path else ""
            matched_id = entry.entry_id in entry_ids
            matched_path = bool(e_norm and e_norm in target_set)
            if not (matched_id or matched_path):
                continue
            m = by_id.get(entry.entry_id)
            if m is None and entry.source_path:
                for ek in _cross_pc_match_keys(entry.source_path, self.config.game_library_roots):
                    if ek in by_key:
                        m = by_key[ek]
                        break
            if not m or not entry.source_path:
                continue
            src_p = Path(entry.source_path)
            if not _safe_is_dir(src_p):
                continue
            file_tuples = None
            if inspect_disk:
                tot_b, fcnt, latest_mt, file_tuples, errs = _inspect_local_dir(src_p)
                entry.size_bytes = tot_b
                entry.file_count = fcnt
                entry.local_latest_mtime_ns = latest_mt if latest_mt > 0 else None
                if errs:
                    continue
            else:
                tot_b = entry.size_bytes or 0
                fcnt = entry.file_count or 0
                latest_mt = entry.local_latest_mtime_ns or 0
            self.config.sync_baselines[entry.entry_id] = build_sync_baseline_entry(
                m, latest_mt, fcnt, tot_b, local_files=file_tuples
            )
            mid = str(m.get("entry_id", ""))
            if mid and mid != entry.entry_id:
                self.config.sync_baselines[mid] = dict(self.config.sync_baselines[entry.entry_id])
            changed = True
        if changed:
            self.config_store.save(self.config, self.entries or None)

    def _clone_conflicted_minecraft_worlds(
        self, entries_to_clone: List[SaveEntry]
    ) -> Tuple[int, Set[str]]:
        pc_id = get_machine_id()
        cloned_count = 0
        failed_ids: Set[str] = set()
        for e in entries_to_clone:
            if not e.source_path or not is_minecraft_world_path(e.source_path):
                continue
            src_dir = Path(e.source_path)
            if not _safe_is_dir(src_dir):
                continue
            try:
                clone_dir = clone_local_minecraft_world_for_conflict(src_dir, pc_id)
            except OSError as exc:
                failed_ids.add(e.entry_id)
                self._emit_log("WARNING", tr("log.mc_clone_failed", name=e.name, err=exc))
                continue

            is_bedrock = "minecraftworlds" in str(src_dir.parent).lower()
            wtitle = read_bedrock_world_name(clone_dir) if is_bedrock else clone_dir.name
            base_prefix = extract_base_game_name(e) or "Minecraft"
            orig_lbl_low = (e.root_label or "").lower()
            if is_bedrock:
                edition_pfx = (
                    "2Minecraft • "
                    if "2minecraft •" in orig_lbl_low
                    else ("Legacy UWP • " if "legacy uwp •" in orig_lbl_low else "")
                )
                shared_pfx = "Shared • " if "shared •" in orig_lbl_low else ""
                full_pfx = f"{edition_pfx}{shared_pfx}"
                root_label_val = f"{full_pfx}Mondo Bedrock: {wtitle}"
                name_val = f"{base_prefix} ({full_pfx}Mondo: {wtitle})"
            else:
                root_prefix = "Mondo Java" if orig_lbl_low.startswith("mondo java") else "Mondo"
                root_label_val = f"{root_prefix}: {wtitle}"
                name_val = f"{base_prefix} (Mondo: {wtitle})"
            clone_id = make_entry_id(clone_dir)
            if clone_id not in self._entries_by_id:
                c_bytes, c_files, c_mt, _, _ = _inspect_local_dir(clone_dir)
                clone_entry = SaveEntry(
                    entry_id=clone_id,
                    name=name_val,
                    source_path=os.path.normpath(str(clone_dir)),
                    source_type=e.source_type,
                    root_label=root_label_val,
                    selected=True,
                    exists=True,
                    size_bytes=c_bytes,
                    file_count=c_files,
                    local_latest_mtime_ns=c_mt if c_mt > 0 else None,
                    sync_state=SyncState.LOCAL_ONLY,
                    status=EntryStatus.READY,
                    status_detail=f"{tr('common.files_count', count=c_files)} ({format_bytes(c_bytes)})",
                )
                self.entries.append(clone_entry)
                self._entries_by_id[clone_id] = clone_entry
            cloned_count += 1
            self._emit_log("INFO", tr("log.mc_clone_ok", name=e.name, clone=clone_dir.name))
        return cloned_count, failed_ids

    def _resolve_conflicts_modal(
        self,
        conflicts: List[SaveEntry],
        *,
        defer_mc_clone: bool = False,
    ) -> Tuple[List[SaveEntry], bool, bool]:
        """Ask user how to resolve two-sided Multi-PC conflicts without silent overwrites.

        Returns (entries_to_pull, run_backup_after_clone, should_continue).
        When defer_mc_clone=True (used by _on_backup_or_cancel / _on_sync_pc_click),
        Minecraft world cloning is queued in self._pending_mc_clones so cancelling
        any subsequent modal leaves the filesystem untouched.
        """
        has_mc = any(is_minecraft_world_path(e.source_path) for e in conflicts if e.source_path)
        detail_lines: List[str] = []
        for e in sorted(conflicts, key=lambda x: x.name.lower()):
            mc_tag = tr("sync.conflicts_mc_tag") if is_minecraft_world_path(e.source_path) else ""
            detail_lines.append(
                tr(
                    "sync.conflicts_item",
                    name=e.name,
                    mc_tag=mc_tag,
                    pc=e.backup_machine_id or tr("common.other_pc"),
                    ts=e.last_backup_timestamp or tr("sync.conflicts_ts_fallback"),
                )
            )

        buttons: List[Tuple[str, str, str, str]] = []
        if has_mc:
            buttons.append(
                ("clone_mc_and_pull", tr("sync.conflicts_btn_clone_mc"), "#059669", "#047857")
            )
        buttons.extend(
            [
                ("pull_overwrite", tr("sync.conflicts_btn_pull"), "#2563EB", "#1D4ED8"),
                ("push_overwrite", tr("sync.conflicts_btn_push"), "#DC2626", "#B91C1C"),
                ("skip_conflicts", tr("sync.conflicts_btn_skip"), "#0284C7", "#0369A1"),
                ("cancel", tr("common.cancel"), "#334155", "#475569"),
            ]
        )

        extra_note = tr("sync.conflicts_mc_note") if has_mc else ""
        choice = self._show_in_app_modal(
            title=tr("sync.conflicts_title"),
            message=tr("sync.conflicts_msg", count=len(conflicts), mc_note=extra_note),
            buttons=buttons,
            accent_color="#F59E0B",
            icon_char="⚠",
            detail_lines=detail_lines,
        )
        if not self._is_ui_alive() or choice in (None, "cancel", "_superseded"):
            return [], False, False
        if choice == "clone_mc_and_pull" and has_mc:
            mc_conflicts = [c for c in conflicts if c.source_path and is_minecraft_world_path(c.source_path)]
            non_mc_conflicts = [c for c in conflicts if c not in mc_conflicts]

            non_mc_pulls: List[SaveEntry] = []
            if non_mc_conflicts:
                # Never silently overwrite non-Minecraft conflicts when the user chose to duplicate Minecraft worlds:
                # explicitly ask how to resolve the remaining non-Minecraft conflicts BEFORE cloning on disk.
                non_mc_pulls, _, non_mc_ok = self._resolve_conflicts_modal(
                    non_mc_conflicts, defer_mc_clone=defer_mc_clone
                )
                if not non_mc_ok:
                    self.__dict__.setdefault("_pending_mc_clones", []).clear()
                    return [], False, False

            if defer_mc_clone:
                pending = self.__dict__.setdefault("_pending_mc_clones", [])
                for mc in mc_conflicts:
                    if mc not in pending:
                        pending.append(mc)
                combined_pulls = list(mc_conflicts) + non_mc_pulls
                if not combined_pulls and not non_mc_conflicts:
                    return [], False, False
                return combined_pulls, bool(mc_conflicts), True

            cloned, failed_clone_ids = self._clone_conflicted_minecraft_worlds(mc_conflicts)
            safe_mc_pulls = [c for c in mc_conflicts if c.entry_id not in failed_clone_ids]
            if failed_clone_ids:
                for c in mc_conflicts:
                    if c.entry_id in failed_clone_ids:
                        c.selected = False
                self._show_result_banner(
                    tr("sync.mc_clone_failed_banner", count=len(failed_clone_ids)),
                    border_color="#EF4444",
                )
            self._render_rows(preserve_scroll=True)
            self._update_summary()

            combined_pulls = safe_mc_pulls + non_mc_pulls
            if not combined_pulls and not non_mc_conflicts:
                return [], False, False
            return combined_pulls, cloned > 0, True
        if choice == "pull_overwrite":
            return list(conflicts), False, True
        if choice == "push_overwrite":
            changed_sel = False
            pending_ids = self.__dict__.setdefault("_pending_push_override_ids", set())
            for c in conflicts:
                pending_ids.add(c.entry_id)
                if not c.selected:
                    c.selected = True
                    changed_sel = True
            if changed_sel:
                self._render_rows(preserve_scroll=True)
                self._update_summary()
            return [], False, True
        if choice == "skip_conflicts":
            for c in conflicts:
                c.selected = False
            self._render_rows(preserve_scroll=True)
            self._update_summary()
            return [], False, True
        return [], False, False

    def _on_sync_pc_click(self) -> None:
        if self._is_busy:
            return
        cur = Path(self.config.destination_dir) / "Corrente"
        manifest = load_manifest_if_exists(cur)
        if not manifest:
            self._show_result_banner(tr("sync.no_current_banner"), border_color="#FBBF24")
            return

        conflicts = [e for e in self.entries if e.selected and e.exists and e.sync_state == SyncState.CONFLICT]
        to_pull = [e for e in self.entries if e.selected and e.exists and e.sync_state == SyncState.BACKUP_NEWER]
        to_push = [
            e for e in self.entries
            if e.selected and e.exists and e.sync_state in (SyncState.LOCAL_NEWER, SyncState.LOCAL_ONLY)
        ]
        in_sync = [e for e in self.entries if e.sync_state == SyncState.IN_SYNC]
        backup_only = [e for e in self.entries if e.status == EntryStatus.ARCHIVED_ONLY]

        manifest_pc = str(manifest.get("machine_id", "")).strip() or tr("common.other_pc_cap")
        current_pc = get_machine_id()

        lines: List[str] = [
            tr("sync.modal_header", current_pc=current_pc, manifest_pc=manifest_pc, ts=manifest.get("timestamp", "—")),
            "",
        ]
        if conflicts:
            lines.append(tr("sync.line_conflicts", count=len(conflicts)))
        lines.extend(
            [
                tr("sync.line_pull", count=len(to_pull)),
                tr("sync.line_push", count=len(to_push)),
                tr("sync.line_in_sync", count=len(in_sync)),
                tr("sync.line_backup_only", count=len(backup_only)),
                tr("sync.line_backup_only_note"),
            ]
        )

        detail_lines: List[str] = []
        if conflicts:
            detail_lines.append(tr("sync.sec_conflicts", count=len(conflicts)))
            for e in sorted(conflicts, key=lambda x: x.name.lower()):
                pc_lbl = e.backup_machine_id or manifest_pc
                detail_lines.append(tr("sync.item_conflict", name=e.name, pc=pc_lbl))
        if to_pull:
            detail_lines.append(tr("sync.sec_pull", count=len(to_pull)))
            for e in sorted(to_pull, key=lambda x: x.name.lower()):
                pc_lbl = e.backup_machine_id or manifest_pc
                detail_lines.append(tr("sync.item_pull", name=e.name, pc=pc_lbl))
        if to_push:
            detail_lines.append(tr("sync.sec_push", count=len(to_push)))
            for e in sorted(to_push, key=lambda x: x.name.lower()):
                detail_lines.append(tr("sync.item_push", name=e.name, size=format_bytes(e.size_bytes)))
        if backup_only:
            detail_lines.append(tr("sync.sec_backup_only", count=len(backup_only)))
            for e in sorted(backup_only, key=lambda x: x.name.lower()):
                pc_lbl = e.backup_machine_id or manifest_pc
                detail_lines.append(tr("sync.item_backup_only", name=e.name, pc=pc_lbl))
        if in_sync:
            detail_lines.append(tr("sync.sec_in_sync", count=len(in_sync)))
            for e in sorted(in_sync, key=lambda x: x.name.lower()):
                detail_lines.append(f"✓ {e.name}")

        if not conflicts and not to_pull and not to_push:
            lines.append(tr("sync.all_synced_msg"))

        buttons: List[Tuple[str, str, str, str]] = [("close", tr("common.close"), "#334155", "#475569")]
        if conflicts:
            buttons.append((
                "resolve_conflicts",
                tr("sync.btn_resolve_conflicts", count=len(conflicts)),
                "#D97706",
                "#B45309",
            ))
        if to_pull and to_push:
            buttons.append((
                "sync_both",
                tr("sync.btn_both", pulls=len(to_pull), pushes=len(to_push)),
                "#4F46E5",
                "#4338CA",
            ))
        if to_pull:
            buttons.append((
                "pull_only",
                tr("sync.btn_pull_only", count=len(to_pull)),
                "#2563EB",
                "#1D4ED8",
            ))
        if to_push and not to_pull and not conflicts:
            buttons.append((
                "push_only",
                tr("sync.btn_push_only", count=len(to_push)),
                "#16A34A",
                "#15803D",
            ))
        if backup_only:
            buttons.append((
                "pull_archived",
                tr("sync.btn_pull_archived", count=len(backup_only)),
                "#0284C7",
                "#0369A1",
            ))

        choice = self._show_in_app_modal(
            title=tr("sync.modal_title"),
            message="\n".join(lines),
            buttons=buttons,
            accent_color="#F59E0B" if conflicts else "#4F46E5",
            icon_char="⚠" if conflicts else "⇄",
            detail_lines=detail_lines or None,
        )
        if not self._is_ui_alive() or choice in (None, "close", "_superseded") or self._is_busy:
            return

        self.__dict__.setdefault("_pending_push_override_ids", set()).clear()
        self.__dict__.setdefault("_pending_mc_clones", []).clear()
        extra_pulls: List[SaveEntry] = []
        cloned_mc = False
        if conflicts and choice in ("resolve_conflicts", "sync_both"):
            extra_pulls, cloned_mc, ok_res = self._resolve_conflicts_modal(conflicts, defer_mc_clone=True)
            if not self._is_ui_alive() or not ok_res or self._is_busy:
                self.__dict__.setdefault("_pending_push_override_ids", set()).clear()
                self.__dict__.setdefault("_pending_mc_clones", []).clear()
                return

        if choice == "pull_archived":
            self._execute_multi_pc_sync(pull_entries=list(backup_only), run_backup_after=False)
            return

        if choice == "resolve_conflicts":
            combined_pull = list(to_pull) + [e for e in extra_pulls if e not in to_pull]
            should_push = cloned_mc or bool(to_push) or any(c.selected and c not in extra_pulls for c in conflicts)
        elif choice == "sync_both":
            combined_pull = list(to_pull) + [e for e in extra_pulls if e not in to_pull]
            should_push = True
        elif choice == "pull_only":
            combined_pull = list(to_pull) + [e for e in extra_pulls if e not in to_pull]
            should_push = cloned_mc
        elif choice == "push_only":
            combined_pull = []
            should_push = True
        else:
            return

        if should_push:
            selected_local = [e for e in self.entries if e.selected and e.exists]
            ok_heavy, selected_local, combined_pull = self._confirm_heavy_entries_before_backup(
                selected_local,
                combined_pull,
                show_empty_banner=(choice == "push_only"),
            )
            if not ok_heavy:
                return
            remaining_pushes = [
                e for e in self.entries
                if e.selected and e.exists and e.sync_state in (SyncState.LOCAL_NEWER, SyncState.LOCAL_ONLY)
            ]
            pending_ov = self.__dict__.get("_pending_push_override_ids", set())
            remaining_override_pushes = [
                c for c in conflicts
                if c.selected and c.exists and c.entry_id in pending_ov
            ]
            has_pending_mc = bool(self.__dict__.get("_pending_mc_clones")) or (
                cloned_mc and any(e.source_path and is_minecraft_world_path(e.source_path) for e in combined_pull)
            )
            should_push = bool(remaining_pushes or remaining_override_pushes or has_pending_mc)
            if choice == "push_only" and not should_push:
                self._show_result_banner(tr("backup.banner_heavy_none_left"), border_color="#FBBF24")
                return

        combined_pull, did_clone = self._materialize_pending_mc_clones(combined_pull, cloned_mc)
        if choice == "pull_only":
            should_push = did_clone
        elif should_push or did_clone:
            remaining_pushes = [
                e for e in self.entries
                if e.selected and e.exists and e.sync_state in (SyncState.LOCAL_NEWER, SyncState.LOCAL_ONLY)
            ]
            pending_ov = self.__dict__.get("_pending_push_override_ids", set())
            remaining_override_pushes = [
                c for c in conflicts
                if c.selected and c.exists and c.entry_id in pending_ov
            ]
            should_push = bool(remaining_pushes or remaining_override_pushes or did_clone)

        if combined_pull:
            self._execute_multi_pc_sync(pull_entries=combined_pull, run_backup_after=should_push)
        elif should_push:
            self._start_backup_worker()
        else:
            self.__dict__.setdefault("_pending_push_override_ids", set()).clear()

    def _execute_multi_pc_sync(
        self,
        pull_entries: List[SaveEntry],
        run_backup_after: bool = False,
    ) -> None:
        if not self._is_ui_alive():
            return
        if self._is_busy or bool(self.__dict__.get("_restore_running", False)):
            return
        cur_worker = self.__dict__.get("_worker_thread")
        if cur_worker is not None and cur_worker.is_alive():
            return
        if not pull_entries:
            if run_backup_after:
                self._start_backup_worker()
            return

        self.show_page("backup")
        self.result_banner.grid_remove()
        self._cancel_event.clear()
        self._pause_event.clear()
        self._is_backup_running = False
        self._is_sync_running = True
        self._is_paused = False
        self._pause_started_ts = 0.0
        self._paused_total_sec = 0.0
        self._last_progress_frac = 0.0
        self._latest_progress = None
        self._smoothed_rem_sec = None
        self._last_eta_sample_ts = 0.0
        self._last_eta_sample_frac = 0.0

        total_sync_bytes = sum(
            max(0, int(e.backup_uncompressed_bytes or e.size_bytes or 0))
            for e in pull_entries
        )
        total_sync_files = sum(max(1, int(e.backup_file_count or e.file_count or 1)) for e in pull_entries)
        self._run_estimated_total_sec = max(
            1.2,
            0.3 + (total_sync_bytes / (26 * 1024 * 1024)) + (total_sync_files * 0.004) + (len(pull_entries) * 0.12),
        )
        self._run_start_ts = time.monotonic()

        self._set_busy(True, tr("sync.running_status", count=len(pull_entries)))
        if hasattr(self, "mid_btns"):
            self.mid_btns.grid_remove()
        self.backup_btn.grid_remove()
        self.pause_btn.configure(
            text=tr("backup.pause_btn"),
            fg_color="#F59E0B",
            hover_color="#D97706",
            state="normal",
        )
        self.cancel_btn.configure(
            text=tr("backup.cancel_btn"),
            fg_color="#DC2626",
            hover_color="#B91C1C",
            state="normal",
        )
        self.pause_btn.grid(row=0, column=3, padx=(0, 6), pady=(10, 6), sticky="e")
        self.cancel_btn.grid(row=0, column=4, padx=(0, 14), pady=(10, 6), sticky="e")

        self.progress_bar.set(0.0)
        self.percent_label.configure(text="0%")
        est_str = self._format_duration_human(self._run_estimated_total_sec)
        self.eta_pill.configure(
            text=tr("backup.eta_live", elapsed=tr("common.duration_s", s=0), remaining=f"~{est_str}"),
            fg_color=("#DBEAFE", "#1E3A8A"),
            text_color=("#1D4ED8", "#93C5FD"),
        )
        self._emit_log("INFO", tr("sync.log_start", count=len(pull_entries)))

        dest_root = Path(self.config.destination_dir)
        lib_roots = list(self.config.game_library_roots)
        pull_snapshot = [dataclasses.replace(e, warnings=list(e.warnings)) for e in pull_entries]

        def worker() -> None:
            try:
                res = sync_pull_entries_from_current(
                    dest_root,
                    pull_snapshot,
                    create_safety_backup=True,
                    game_library_roots=lib_roots,
                    cancel_event=self._cancel_event,
                    pause_event=self._pause_event,
                    on_progress=lambda f, txt: self._event_queue.put(("PROGRESS", f, txt)),
                )
                self._event_queue.put(("SYNC_PULL_DONE", res, run_backup_after))
            except Exception as exc:
                self._emit_log("ERROR", tr("sync.unexpected_error", err=exc))
                self._event_queue.put(("TASK_ERROR", str(exc)))

        self._worker_thread = threading.Thread(target=worker, daemon=True)
        self._worker_thread.start()

    def _restore_backup_button(self) -> None:
        self.pause_btn.grid_remove()
        self.cancel_btn.grid_remove()
        if hasattr(self, "mid_btns"):
            self.mid_btns.grid(row=0, column=2, padx=(0, 6), pady=(10, 4), sticky="e")
        lbl = tr("backup.start_btn")
        self.backup_btn.configure(
            text=lbl,
            width=self._btn_w(lbl, min_w=202, pad=28),
            fg_color=BTN_PRIMARY_BG,
            hover_color=BTN_PRIMARY_HOVER,
            state="normal",
        )
        self.backup_btn.grid(row=0, column=3, columnspan=2, padx=(0, 14), pady=(10, 6), sticky="e")

    def _refresh_sidebar_backup_status(self) -> None:
        if "header_backup_lbl" not in self.__dict__:
            return
        cur = Path(self.config.destination_dir) / "Corrente"
        manifest = load_manifest_if_exists(cur)
        pc = get_machine_id()
        if not manifest:
            self.header_backup_lbl.configure(
                text=tr("app.header_status_empty", pc=pc),
                text_color=TEXT_MUTED,
            )
        else:
            raw_m_entries = manifest.get("entries")
            cnt = len(raw_m_entries) if isinstance(raw_m_entries, list) else 0
            ts = str(manifest.get("timestamp", ""))
            ts_short = ts.split(" ")[0] if " " in ts else ts
            m_pc = str(manifest.get("machine_id", "")).strip()
            pc_info = (
                tr("app.header_status_from_other", src_pc=m_pc, pc=pc)
                if (m_pc and m_pc.lower() != pc.lower())
                else tr("app.header_status_this_pc", pc=pc)
            )
            self.header_backup_lbl.configure(
                text=tr("app.header_status_ok", count=cnt, ts=ts_short, pc_info=pc_info),
                text_color=("#15803D", "#4ADE80"),
            )

    def _update_summary(self) -> None:
        selected = [e for e in self.entries if e.selected and e.exists]
        archived = [e for e in self.entries if e.status == EntryStatus.ARCHIVED_ONLY]
        conflicts = [e for e in self.entries if e.sync_state == SyncState.CONFLICT]
        to_pull = [e for e in self.entries if e.sync_state == SyncState.BACKUP_NEWER]
        to_push = [
            e for e in self.entries
            if e.selected and e.exists and e.sync_state in (SyncState.LOCAL_NEWER, SyncState.LOCAL_ONLY)
        ]
        problems = [
            e for e in self.entries
            if e.status in (EntryStatus.HEAVY, EntryStatus.MISSING, EntryStatus.INACCESSIBLE, EntryStatus.ERROR)
        ]
        total_sel_bytes = sum(e.size_bytes or 0 for e in selected)
        group_count = len(group_save_entries(self.entries, enabled=self.config.group_entries))
        sync_part = ""
        if conflicts and to_pull:
            sync_part = tr("backup.summary_sync_both", conflicts=len(conflicts), pulls=len(to_pull))
        elif conflicts:
            sync_part = tr("backup.summary_sync_conflicts", conflicts=len(conflicts))
        elif to_pull:
            sync_part = tr("backup.summary_sync_pulls", pulls=len(to_pull))
        elif to_push:
            sync_part = tr("backup.summary_sync_pushes", pushes=len(to_push))
        self.summary_label.configure(
            text=tr(
                "backup.summary_line",
                groups=group_count,
                paths=len(self.entries),
                selected=len(selected),
                size=format_bytes(total_sel_bytes),
                archived=len(archived),
                sync_part=sync_part,
                problems=len(problems),
            )
        )
        if hasattr(self, "sync_btn"):
            if conflicts:
                lbl = (
                    tr("backup.sync_btn_conflicts", conflicts=len(conflicts))
                    if not to_pull
                    else tr("backup.sync_btn_both", pulls=len(to_pull), conflicts=len(conflicts))
                )
                self.sync_btn.configure(
                    text=lbl,
                    width=self._btn_w(lbl, min_w=128, pad=22),
                    fg_color=("#D97706", "#B45309"),
                    hover_color=("#B45309", "#92400E"),
                    text_color="#FFFFFF",
                )
            elif to_pull:
                lbl = tr("backup.sync_btn_pulls", pulls=len(to_pull))
                self.sync_btn.configure(
                    text=lbl,
                    width=self._btn_w(lbl, min_w=128, pad=22),
                    fg_color=("#4F46E5", "#4338CA"),
                    hover_color=("#4338CA", "#3730A3"),
                    text_color="#FFFFFF",
                )
            else:
                lbl = tr("backup.sync_btn")
                self.sync_btn.configure(
                    text=lbl,
                    width=self._btn_w(lbl, min_w=128, pad=22),
                    fg_color=("#E0E7FF", "#1E1B4B"),
                    hover_color=("#C7D2FE", "#312E81"),
                    text_color=("#3730A3", "#C7D2FE"),
                )
        if not self._is_backup_running and not self._is_sync_running:
            est_sec = self._estimate_pre_backup_seconds()
            if est_sec <= 0.0:
                self.eta_pill.configure(
                    text=tr("backup.eta_none"),
                    fg_color=("#E2E8F0", "#1E293B"),
                    text_color=("#475569", "#94A3B8"),
                )
            else:
                mode_low = str(self.config.compression_mode).strip().lower()
                mode_short = "LZMA" if (mode_low in ("lzma", "max") or mode_low.startswith("max")) else "ZIP"
                self.eta_pill.configure(
                    text=tr("backup.eta_pre", mode=mode_short, duration=self._format_duration_human(est_sec)),
                    fg_color=("#DBEAFE", "#1E293B"),
                    text_color=("#1D4ED8", "#38BDF8"),
                )
        if self._filter_popup_open:
            self._update_filter_button_style()

    def _toggle_logs_drawer(self) -> None:
        self._logs_expanded = not self._logs_expanded
        if self._logs_expanded:
            self._log_drawer.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 12))
        else:
            self._log_drawer.grid_remove()
        self._update_log_toggle_button()

    def _update_log_toggle_button(self) -> None:
        arrow = "▾" if self._logs_expanded else "▸"
        cnt = self._problem_count
        lbl = tr("log.toggle_btn", count=cnt, arrow=arrow)
        btn_w = self._btn_w(lbl, min_w=202, pad=26)
        if cnt > 0:
            self._log_toggle_btn.configure(
                text=lbl,
                width=btn_w,
                fg_color=("#FEF3C7", "#422006"),
                hover_color=("#FDE68A", "#713F12"),
                border_color=("#D97706", "#F59E0B"),
                text_color=("#92400E", "#FDE047"),
            )
        else:
            self._log_toggle_btn.configure(
                text=lbl,
                width=btn_w,
                fg_color=BTN_UTIL_BG,
                hover_color=BTN_UTIL_HOVER,
                border_color=BTN_UTIL_BORDER,
                text_color=BTN_UTIL_TEXT,
            )

    def _emit_log(self, level: str, message: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self._event_queue.put(("LOG", ts, level, message))

    def _append_log_entry(self, ts: str, level: str, message: str) -> None:
        self._log_history.append((ts, level, message))
        if level in ("WARN", "WARNING", "ERROR"):
            self._problem_count += 1
        self.log_title_label.configure(text=tr("log.title", count=self._problem_count))
        self._update_log_toggle_button()
        if self.log_filter_var.get() == tr("log.filter_warnings") and level not in ("WARN", "WARNING", "ERROR"):
            return
        self.log_textbox.configure(state="normal")
        self.log_textbox.insert("end", f"[{ts}] [{level}] {message}\n")
        self.log_textbox.see("end")
        self.log_textbox.configure(state="disabled")

    def _refresh_log_box(self) -> None:
        only_probs = self.log_filter_var.get() == tr("log.filter_warnings")
        self._log_warn_only = only_probs
        self.log_textbox.configure(state="normal")
        self.log_textbox.delete("1.0", "end")
        for ts, level, msg in self._log_history:
            if only_probs and level not in ("WARN", "WARNING", "ERROR"):
                continue
            self.log_textbox.insert("end", f"[{ts}] [{level}] {msg}\n")
        self.log_textbox.see("end")
        self.log_textbox.configure(state="disabled")

    def _clear_logs(self) -> None:
        self._log_history.clear()
        self._problem_count = 0
        self.log_title_label.configure(text=tr("log.title", count=0))
        self._update_log_toggle_button()
        self._refresh_log_box()

    def _schedule_filter_refresh(self) -> None:
        if self._search_after_id is not None:
            self._cancel_after_id(self._search_after_id)
        self._search_after_id = self._schedule_after(180, self._render_rows)

    @staticmethod
    def _format_entry_size(entry: SaveEntry) -> str:
        if entry.status == EntryStatus.ARCHIVED_ONLY:
            return tr("table.size_zip", size=format_bytes(entry.backup_compressed_bytes))
        if entry.size_bytes is None:
            return "..."
        prefix = "! " if entry.status == EntryStatus.HEAVY else ""
        return f"{prefix}{format_bytes(entry.size_bytes)}"

    @staticmethod
    def _format_group_size(group: GameGroup) -> str:
        local_sizes = [e.size_bytes for e in group.entries if e.size_bytes is not None]
        if local_sizes:
            total = sum(local_sizes)
            prefix = "! " if any(e.status == EntryStatus.HEAVY for e in group.entries) else ""
            return f"{prefix}{format_bytes(total)}"
        arch_sizes = [e.backup_compressed_bytes for e in group.entries if e.backup_compressed_bytes is not None]
        if arch_sizes:
            return tr("table.size_zip", size=format_bytes(sum(arch_sizes)))
        return "..."

    @staticmethod
    def _format_group_status(group: GameGroup) -> tuple[str, tuple[str, str]]:
        statuses = [e.status for e in group.entries]
        if any(s in (EntryStatus.ERROR, EntryStatus.INACCESSIBLE, EntryStatus.MISSING) for s in statuses):
            return tr("table.group_status_issues"), STATUS_COLORS[EntryStatus.ERROR]
        if any(s == EntryStatus.RUNNING for s in statuses):
            return tr("table.group_status_running"), STATUS_COLORS[EntryStatus.RUNNING]
        if any(s == EntryStatus.VERIFYING for s in statuses):
            return tr("table.group_status_verifying"), STATUS_COLORS[EntryStatus.VERIFYING]
        conflict_cnt = sum(1 for e in group.entries if e.sync_state == SyncState.CONFLICT)
        if conflict_cnt:
            return tr("table.group_status_conflicts", count=conflict_cnt), STATUS_COLORS[EntryStatus.WARNING]
        if any(s == EntryStatus.HEAVY for s in statuses):
            return tr("table.group_status_heavy"), STATUS_COLORS[EntryStatus.HEAVY]
        if any(s == EntryStatus.WARNING for s in statuses):
            return tr("table.group_status_warnings"), STATUS_COLORS[EntryStatus.WARNING]
        if all(s in (EntryStatus.OK, EntryStatus.UNCHANGED, EntryStatus.PRESERVED) for s in statuses):
            return tr("table.group_status_ok", count=len(group.entries), total=len(group.entries)), STATUS_COLORS[EntryStatus.OK]
        if all(s == EntryStatus.ARCHIVED_ONLY for s in statuses):
            return tr("table.group_status_archived", count=len(group.entries)), STATUS_COLORS[EntryStatus.ARCHIVED_ONLY]
        pull_cnt = sum(1 for e in group.entries if e.sync_state == SyncState.BACKUP_NEWER)
        if pull_cnt:
            return tr("table.group_status_pull", count=pull_cnt), STATUS_COLORS[EntryStatus.READY]
        sel_cnt = sum(1 for e in group.entries if e.selected)
        return tr("table.group_status_selected", selected=sel_cnt, total=len(group.entries)), STATUS_COLORS[EntryStatus.READY]

    @staticmethod
    def _format_status_text(entry: SaveEntry) -> str:
        if entry.status_detail:
            return entry.status_detail
        return entry.status.display_label()

    def _drain_pending_events_headless(self) -> None:
        """Process queued BACKUP_DONE and SYNC_PULL_DONE events without touching Tk widgets."""
        while True:
            try:
                ev = self._event_queue.get_nowait()
            except queue.Empty:
                break
            if not ev:
                continue
            kind = ev[0]
            try:
                if kind == "BACKUP_DONE" and len(ev) >= 2:
                    self._commit_backup_done_state(ev[1])
                elif kind == "SYNC_PULL_DONE":
                    results_list, _ = self._unpack_sync_pull_done_event(ev)
                    ok_items = [r for r in results_list if getattr(r, "success", False)]
                    if ok_items:
                        pulled_ids = {r.entry_id for r in ok_items if getattr(r, "entry_id", None)}
                        pulled_targets = {
                            os.path.normcase(os.path.normpath(r.target_path))
                            for r in ok_items
                            if getattr(r, "target_path", None)
                        }
                        self._record_sync_baselines_from_manifest(
                            pulled_ids,
                            inspect_disk=True,
                            pulled_targets=pulled_targets,
                        )
            except Exception:
                pass

    def _on_close(self) -> None:
        if (
            (self._is_backup_running or self._is_sync_running)
            and not self._cancel_event.is_set()
            and self._modal_auto_response is None
        ):
            self._on_cancel_backup_click()
            if not self._cancel_event.is_set():
                return
        elif (
            getattr(self, "_restore_running", False)
            and not self._cancel_event.is_set()
            and self._modal_auto_response is None
        ):
            if not self._ask_in_app_confirm(
                tr("modal.close_restore_title"),
                tr("modal.close_restore_msg"),
                confirm_text=tr("modal.close_restore_btn_yes"),
                cancel_text=tr("modal.close_restore_btn_no"),
                danger=True,
                icon_char="⚠",
            ):
                return

        self._is_closing = True
        self._close_floating_popups()

        # Resolve any active in-app modal so no nested wait_variable blocks process exit
        cancel_modal_cb = getattr(self, "_active_modal_cancel_cb", None)
        if callable(cancel_modal_cb):
            try:
                cancel_modal_cb()
            except Exception:
                pass

        self._cancel_event.set()
        self._pause_event.clear()
        if self._worker_thread is not None and self._worker_thread.is_alive():
            try:
                # Wait cleanly for an active snapshot rotation (up to 10s hard cap) so Corrente is never torn mid-rename
                now_ts = time.monotonic()
                soft_deadline = now_ts + (6.0 if is_any_rotation_active() else 2.0)
                hard_cap = now_ts + 10.0
                while self._worker_thread.is_alive():
                    cur_ts = time.monotonic()
                    if cur_ts >= hard_cap:
                        break
                    if cur_ts >= soft_deadline:
                        if is_any_rotation_active():
                            soft_deadline = min(hard_cap, cur_ts + 1.0)
                        else:
                            break
                    self._worker_thread.join(timeout=min(0.25, max(0.05, soft_deadline - cur_ts)))
            except Exception:
                pass

        self._drain_pending_events_headless()

        try:
            self.config_store.save(self.config, self.entries or None)
        except Exception:
            pass
        self._cancel_all_after_callbacks()
        self.destroy()
