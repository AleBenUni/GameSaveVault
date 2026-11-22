"""High-contrast Dark-themed CustomTkinter GUI with in-app navigation, game grouping, and icons."""

from __future__ import annotations

import ctypes
import dataclasses
import os
import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox
from typing import Callable, Dict, List, Optional, Set, Tuple

import customtkinter as ctk
from PIL import Image, ImageDraw, ImageTk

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
    _safe_int,
    build_sync_baseline_entry,
    default_destination_dir,
    is_any_rotation_active,
    load_manifest_if_exists,
    merge_entries,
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
    is_minecraft_world_path,
    read_bedrock_world_name,
)
from .grouping import extract_base_game_name, group_save_entries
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
    get_machine_id,
    is_reparse_or_link,
)
from .restore_engine import (
    SnapshotInfo,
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
    "Selezionati",
    "Da sincronizzare",
    "Ufficiali",
    "Standalone / SteamEmu",
    "Cartella Gioco",
    "Sistema",
    "Candidati",
    "Personalizzati",
    "Solo in backup",
    "Con problemi / Pesanti",
]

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
        empty_text: str = "Seleziona...",
    ) -> None:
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
        self._empty_text = empty_text
        self._popup: Optional[tk.Toplevel] = None
        self._is_open = False
        self._hover_active = False

        self.grid_propagate(False)
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self._value_lbl = ctk.CTkLabel(
            self,
            text=self._format_display_text(self._variable.get() or empty_text),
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
        self.data_dir = data_dir
        self.app_dir = app_dir or data_dir.parent
        self.config_store = ConfigStore(data_dir / "config.json")
        self.steam_resolver = SteamResolver(data_dir / "appid_cache.json")
        self.icon_manager = IconManager(data_dir / "icons_cache", self.steam_resolver)
        self.roots = SystemRoots.from_environment()
        self.config: BackupConfig = self.config_store.load(self.steam_resolver)

        ctk.set_appearance_mode(self.config.theme_mode if self.config.theme_mode in ("Dark", "Light", "System") else "Dark")

        self.title("GameSaveVault — Backup & Verifica Salvataggi")
        self.geometry("1260x820")
        self.minsize(780, 560)
        self.configure(fg_color=BG_APP)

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
        self.after(240, self._apply_window_icon)
        self.after(500, self._apply_window_icon)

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
        self._modal_auto_response: Optional[str] = None
        self._pending_push_override_ids: Set[str] = set()

        self._event_queue: queue.Queue = queue.Queue()
        self._worker_thread: Optional[threading.Thread] = None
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
        self._col_size_w: int = 86
        self._col_status_w: int = 196
        self._col_actions_w: int = 222  # 202px pill group + 20px balanced padding
        self._col_resize_after_id: Optional[str] = None
        self._table_last_viewport_w: int = -1
        self._table_last_target_w: int = -1
        self._table_total_height: int = 10

        self._last_root_geom: Optional[Tuple[int, int, int, int]] = None
        self._build_shell()
        self.bind("<Configure>", self._on_root_configure, add="+")
        self.bind("<Unmap>", lambda _ev: self._close_floating_popups() if _ev.widget is self else None, add="+")
        self.bind_all("<Button-1>", self._on_global_left_click, add="+")
        self.bind_all("<Escape>", lambda _ev: self._close_floating_popups(), add="+")
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(60, self._poll_events)
        self.after(140, self.start_scan)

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
            ("backup", "Salvataggi"),
            ("add", "Aggiungi"),
            ("restore", "Ripristina"),
            ("libraries", "Librerie"),
            ("settings", "Impostazioni"),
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
            btn.configure(width=max(76, len(label) * 8 + 20))
            btn.pack(side="left", padx=3)
            self._nav_buttons[key] = btn

        # Compact right PC & Current Backup status pill
        self._status_pill = ctk.CTkFrame(
            self.app_bar,
            fg_color=BG_SUBROW,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=CTRL_RADIUS,
            height=30,
        )
        self._status_pill.grid(row=0, column=4, padx=(8, 12), pady=10, sticky="e")
        self.header_backup_lbl = ctk.CTkLabel(
            self._status_pill,
            text=f"●  Corrente: ...  •  {get_machine_id()}",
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

    def show_page(self, key: str) -> None:
        self._close_floating_popups()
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
        ctk.CTkLabel(
            title_box,
            text="Salvataggi Giochi",
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w")
        self.summary_label = ctk.CTkLabel(
            title_box,
            text="Avvio scansione salvataggi...",
            font=ctk.CTkFont(size=11),
            text_color=TEXT_SECONDARY,
            anchor="w",
        )
        self.summary_label.pack(anchor="w")

        self.mid_btns = ctk.CTkFrame(controls, fg_color="transparent")
        self.mid_btns.grid(row=0, column=2, padx=(0, 6), pady=(10, 4), sticky="e")

        self.sync_btn = ctk.CTkButton(
            self.mid_btns,
            text="Sincronizza PC ⇄",
            width=128,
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
            text="+ Aggiungi",
            width=92,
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
            text="Scansiona",
            width=98,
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
            text="Avvia Backup e Verifica",
            width=202,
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
            text="Pausa ⏸",
            width=98,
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
            text="Annulla ✕",
            width=98,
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
            text="Destinazione:",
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
            text="Cambia...",
            width=98,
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
            text="Apri",
            width=98,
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
            text="Cerca:",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=TEXT_PRIMARY,
        )
        self.search_title_lbl.grid(row=2, column=0, padx=(14, 10), pady=(5, 11), sticky="w")

        self.search_var = ctk.StringVar()
        self.search_var.trace_add("write", lambda *_: self._schedule_filter_refresh())
        ctk.CTkEntry(
            controls,
            textvariable=self.search_var,
            height=30,
            corner_radius=CTRL_RADIUS,
            placeholder_text="Nome gioco, AppID Steam o percorso...",
            fg_color=BG_SUBROW,
            border_color=BORDER_SUBTLE,
            text_color=TEXT_PRIMARY,
        ).grid(row=2, column=1, padx=(0, 6), pady=(5, 11), sticky="ew")

        filter_grp = ctk.CTkFrame(controls, fg_color="transparent")
        filter_grp.grid(row=2, column=2, padx=(0, 6), pady=(5, 11), sticky="e")

        self.filter_btn = ctk.CTkButton(
            filter_grp,
            text="Filtri: Tutti ▾",
            width=168,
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
        ctk.CTkCheckBox(
            filter_grp,
            text="Raggruppa",
            variable=self.group_toggle_var,
            checkbox_width=18,
            checkbox_height=18,
            corner_radius=5,
            fg_color=BTN_ACCENT_BG,
            hover_color=BTN_ACCENT_HOVER,
            border_color=BTN_UTIL_BORDER,
            text_color=TEXT_SECONDARY,
            command=self._on_quick_group_toggle,
        ).pack(side="left")

        self.sel_all_btn = ctk.CTkButton(
            controls,
            text="Sel. tutti",
            width=98,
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
            text="Desel. tutti",
            width=98,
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
            text="Pronto.",
            anchor="w",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=TEXT_PRIMARY,
        )
        self.progress_label.grid(row=0, column=0, sticky="ew", padx=(0, 8))

        meta_right = ctk.CTkFrame(prog_top, fg_color="transparent")
        meta_right.grid(row=0, column=1, sticky="e")

        self.eta_pill = ctk.CTkLabel(
            meta_right,
            text="⏱ Tempo stimato: calcolo...",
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

        self._log_toggle_btn = ctk.CTkButton(
            status_strip,
            text="Log & Problemi (0) ▸",
            width=202,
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
            text="Log & Problemi (0 avvisi/errori)",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        )
        self.log_title_label.grid(row=0, column=0, sticky="w")

        self.log_filter_var = ctk.StringVar(value="Tutti")
        ctk.CTkSegmentedButton(
            log_header,
            values=["Tutti", "Solo Avvisi/Errori"],
            variable=self.log_filter_var,
            selected_color="#2563EB",
            selected_hover_color="#1D4ED8",
            unselected_color=BTN_UTIL_BG,
            unselected_hover_color=BTN_UTIL_HOVER,
            text_color=BTN_UTIL_TEXT,
            command=lambda _: self._refresh_log_box(),
        ).grid(row=0, column=1, padx=6)

        ctk.CTkButton(
            log_header,
            text="Pulisci",
            width=72,
            height=26,
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_UTIL_BG,
            hover_color=BTN_UTIL_HOVER,
            border_width=1,
            border_color=BTN_UTIL_BORDER,
            text_color=BTN_UTIL_TEXT,
            command=self._clear_logs,
        ).grid(row=0, column=2)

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
            text="Aggiungi Cartella Salvataggi Personalizzata",
            font=ctk.CTkFont(size=18, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w", padx=16, pady=(12, 2))
        ctk.CTkLabel(
            header,
            text="Usa questa schermata per includere manualmente giochi standalone, emulatori console o cartelle specifiche.",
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

        ctk.CTkLabel(form, text="Cartella salvataggi:", font=ctk.CTkFont(weight="bold"), text_color=TEXT_PRIMARY).grid(
            row=0, column=0, padx=16, pady=(16, 8), sticky="w"
        )
        ctk.CTkEntry(
            form,
            textvariable=self._add_path_var,
            placeholder_text="es. C:\\Users\\NomeUtente\\AppData\\Local\\Gioco\\Saved  oppure  D:\\",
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
            chosen = filedialog.askdirectory(title="Seleziona cartella salvataggi")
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
            text="Sfoglia...",
            width=105,
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_UTIL_BG,
            hover_color=BTN_UTIL_HOVER,
            border_width=1,
            border_color=BTN_UTIL_BORDER,
            text_color=BTN_UTIL_TEXT,
            command=browse_add,
        ).grid(row=0, column=2, padx=(6, 16), pady=(16, 8))

        ctk.CTkLabel(form, text="Nome gioco / app:", font=ctk.CTkFont(weight="bold"), text_color=TEXT_PRIMARY).grid(
            row=1, column=0, padx=16, pady=8, sticky="w"
        )
        ctk.CTkEntry(
            form,
            textvariable=self._add_name_var,
            placeholder_text="Obbligatorio (es. Elden Ring o Salvataggi Disco D)",
            corner_radius=CTRL_RADIUS,
            fg_color=BG_SUBROW,
            border_color=BORDER_SUBTLE,
        ).grid(
            row=1, column=1, columnspan=2, padx=(6, 16), pady=8, sticky="ew"
        )

        ctk.CTkLabel(form, text="Categoria:", font=ctk.CTkFont(weight="bold"), text_color=TEXT_PRIMARY).grid(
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

        ctk.CTkLabel(form, text="Note (opzionale):", font=ctk.CTkFont(weight="bold"), text_color=TEXT_PRIMARY).grid(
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
                self._add_feedback_lbl.configure(text="Attendi la fine dell'operazione in corso.", text_color="#FB923C")
                return
            ok, raw_path, name, err_msg = self._validate_custom_entry_input(
                self._add_path_var.get(),
                self._add_name_var.get(),
                backup_dest=self.config.destination_dir,
                existing_entries=self.entries,
            )
            if not ok:
                self._add_feedback_lbl.configure(text=err_msg, text_color="#F87171")
                return

            eid = make_entry_id(Path(raw_path))
            cur_dir = Path(self.config.destination_dir) / "Corrente"
            cur_manifest = load_manifest_if_exists(cur_dir)
            if cur_manifest and isinstance(cur_manifest.get("entries"), list):
                raw_keys = set(_cross_pc_match_keys(raw_path, self.config.game_library_roots))
                for mitem in cur_manifest["entries"]:
                    if not isinstance(mitem, dict) or not mitem.get("entry_id"):
                        continue
                    mid = str(mitem["entry_id"])
                    if mid in self._entries_by_id:
                        continue
                    mkeys = set(_cross_pc_match_keys(str(mitem.get("source_path") or ""), self.config.game_library_roots))
                    if raw_keys & mkeys:
                        eid = mid
                        break

            new_entry = SaveEntry(
                entry_id=eid,
                name=name,
                source_path=raw_path,
                source_type=SourceType.from_any(self._add_cat_var.get(), default=SourceType.CUSTOM),
                root_label="Personalizzato",
                selected=True,
                is_custom=True,
                ignored=False,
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
            self.entries.insert(0, new_entry)
            self._entries_by_id[eid] = new_entry
            self.config_store.save(self.config, self.entries)
            self._render_rows()
            self._update_summary()
            self._emit_log("INFO", f"Aggiunta voce personalizzata: {name} ({raw_path})")

            if self.config.download_icons:
                def _fetch_custom_icon(game_title: str = name) -> None:
                    try:
                        if self.icon_manager.fetch_game_icon_online(game_title):
                            self._event_queue.put(("ICON_UPDATED", game_title))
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
                f"✓ Aggiunto '{name}' ai salvataggi e selezionato per il backup.",
                border_color="#22C55E",
            )

        add_btn = ctk.CTkButton(
            btns,
            text="Aggiungi",
            width=156,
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
            )
            if ok:
                self._add_feedback_lbl.configure(
                    text=f"✓ Percorso valido — pronto ad aggiungere '{_res_n}'.",
                    text_color=("#15803D", "#4ADE80"),
                )
                _set_add_btn_enabled(True)
            else:
                # Use softer amber when only Name is missing vs red for invalid/blocked path
                is_need_name = "Inserisci il nome" in msg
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
            self._add_validate_after_id = self.after(140, _run_live_validation)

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
    ) -> Tuple[bool, str, str, str]:
        raw_stripped = (raw_path_text or "").strip()
        if not raw_stripped:
            return False, "", "", "Seleziona o inserisci il percorso della cartella salvataggi."
        if raw_stripped in {".", ".."}:
            return False, "", "", "Percorso non valido: seleziona una cartella specifica dei salvataggi."
        norm_path = os.path.normpath(raw_stripped)
        folder = Path(norm_path)
        if not folder.is_absolute():
            return (
                False,
                "",
                "",
                "Percorso non valido: inserisci un percorso assoluto completo (es. C:\\... o D:\\...).",
            )
        if GameSaveBackupApp._is_system_drive_root(folder):
            return (
                False,
                "",
                "",
                "Non puoi selezionare la radice dell'unità di sistema Windows: scegli la cartella dei salvataggi.",
            )
        if not _safe_is_dir(folder):
            return False, "", "", "Percorso non valido: seleziona una cartella esistente."

        if backup_dest and str(backup_dest).strip():
            try:
                res_folder = folder.resolve()
                res_dest = Path(os.path.normpath(backup_dest.strip())).resolve()
                if res_folder == res_dest or res_dest in res_folder.parents or res_folder in res_dest.parents:
                    return (
                        False,
                        "",
                        "",
                        "Non puoi aggiungere la cartella di destinazione dei backup (o una cartella che la contiene/è contenuta).",
                    )
            except OSError:
                pass

        if existing_entries:
            norm_key = normalize_path_key(norm_path)
            try:
                res_folder_ex: Optional[Path] = folder.resolve()
            except OSError:
                res_folder_ex = None
            for existing in existing_entries:
                if not existing.source_path:
                    continue
                if normalize_path_key(existing.source_path) == norm_key:
                    return False, "", "", f"Cartella già presente in lista come '{existing.name}'."
                if res_folder_ex is not None and not existing.source_path.strip().startswith("%"):
                    try:
                        res_ex = Path(os.path.normpath(existing.source_path)).resolve()
                        if res_folder_ex == res_ex or res_ex in res_folder_ex.parents or res_folder_ex in res_ex.parents:
                            return (
                                False,
                                "",
                                "",
                                f"La cartella si sovrappone (padre/figlio) a una voce già in lista: '{existing.name}'.",
                            )
                    except OSError:
                        pass

        resolved_name = (name_text or "").strip()
        if not resolved_name:
            return False, "", "", "Inserisci il nome del gioco o dell'app (campo obbligatorio)."

        if not GameSaveBackupApp._dir_has_any_file(folder):
            return (
                False,
                "",
                "",
                "La cartella selezionata è vuota (0 file): scegli una cartella che contenga almeno un salvataggio.",
            )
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
            top, text="Ripristino Guidato & Verifica SHA-256", font=ctk.CTkFont(size=18, weight="bold"), text_color=TEXT_PRIMARY
        ).grid(row=0, column=0, columnspan=3, padx=14, pady=(12, 4), sticky="w")

        ctk.CTkLabel(top, text="Snapshot:", font=ctk.CTkFont(weight="bold"), text_color=TEXT_SECONDARY).grid(
            row=1, column=0, padx=(14, 8), pady=(4, 12), sticky="w"
        )
        self._restore_snap_var = ctk.StringVar(value="")
        self._restore_snap_menu = _ThemedSelect(
            top,
            root_window=self,
            variable=self._restore_snap_var,
            values=["Nessuno snapshot disponibile"],
            command=lambda _: self._populate_restore_items(),
            height=34,
        )
        self._restore_snap_menu.grid(row=1, column=1, padx=4, pady=(4, 12), sticky="ew")
        ctk.CTkButton(
            top,
            text="Aggiorna",
            width=95,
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
            text="Percorsi originali Windows (adattati automaticamente a questo PC)",
            variable=self._restore_target_mode,
            value="original",
            fg_color=BTN_ACCENT_BG,
            hover_color=BTN_ACCENT_HOVER,
            text_color=TEXT_PRIMARY,
        ).grid(row=0, column=0, columnspan=4, padx=14, pady=(10, 4), sticky="w")

        ctk.CTkRadioButton(
            opts,
            text="Cartella personalizzata:",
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
            chosen = filedialog.askdirectory(title="Cartella di destinazione ripristino")
            if chosen:
                self._restore_custom_dir.set(os.path.normpath(chosen))
                self._restore_target_mode.set("custom")

        ctk.CTkButton(
            opts,
            text="Sfoglia...",
            width=90,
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
            text="Crea copia di sicurezza (.pre_restore_*) prima di sovrascrivere file esistenti",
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
            placeholder_text="Filtra giochi nello snapshot...",
            fg_color=BG_SUBROW,
            border_color=BORDER_SUBTLE,
        ).grid(row=0, column=0, sticky="ew", padx=(0, 8))
        ctk.CTkButton(
            search_row,
            text="Sel. tutti",
            width=92,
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
            text="Desel. tutti",
            width=92,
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
            text="Seleziona uno snapshot e i giochi da ripristinare.",
            anchor="w",
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(weight="bold"),
        )
        self._restore_status_lbl.grid(row=0, column=0, sticky="ew", padx=(0, 8))

        meta_right = ctk.CTkFrame(prog_top, fg_color="transparent")
        meta_right.grid(row=0, column=1, sticky="e")

        self._restore_eta_pill = ctk.CTkLabel(
            meta_right,
            text="⏱ Pronto al ripristino",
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
            text="Ripristina e Verifica Selezionati",
            height=38,
            width=240,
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

    def _reset_restore_progress_ui(self) -> None:
        if getattr(self, "_restore_running", False):
            return
        self._restore_prog_bar.set(0.0)
        self._restore_percent_lbl.configure(text="0%")
        self._restore_eta_pill.configure(
            text="⏱ Pronto al ripristino",
            fg_color=("#E2E8F0", "#1E293B"),
            text_color=("#475569", "#94A3B8"),
        )
        self._restore_status_lbl.configure(
            text="Seleziona uno snapshot e i giochi da ripristinare.",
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
            self._restore_snap_menu.configure(values=["Nessuno snapshot disponibile"])
            self._restore_snap_var.set("Nessuno snapshot disponibile")
            self._populate_restore_items()
            return
        labels = []
        for s in snapshots:
            lbl = f"{s.slot_name}  ({s.timestamp} • {len(s.entries)} giochi • {format_bytes(s.total_compressed_bytes)})"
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
                text=f"Nessun backup trovato in:\n{self.config.destination_dir}",
                text_color=TEXT_MUTED,
            ).grid(row=0, column=0, pady=30)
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
                text=f"{item.get('verified_count', 0)} file • {format_bytes(item.get('uncompressed_bytes'))}",
                width=140,
                anchor="e",
                text_color=TEXT_MUTED,
                font=ctk.CTkFont(size=11),
            ).grid(row=0, column=3, padx=10, sticky="e")
            shown += 1

    def _bulk_restore_select(self, select: bool) -> None:
        for k, v in self._restore_check_vars.items():
            v.set(select)
            if select:
                self._restore_selected_keys.add(k)
            else:
                self._restore_selected_keys.discard(k)

    def _run_restore_in_app(self) -> None:
        if self._is_busy or getattr(self, "_restore_running", False):
            self._restore_status_lbl.configure(
                text="Attendi la conclusione dell'operazione già in corso.", text_color="#FBBF24"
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
        chosen = [item for item in snap.entries if self._restore_item_key(item) in self._restore_selected_keys]
        if not chosen:
            self._restore_status_lbl.configure(text="Seleziona almeno un gioco da ripristinare.", text_color="#FBBF24")
            return

        custom_root: Optional[Path] = None
        if self._restore_target_mode.get() == "custom":
            raw = self._restore_custom_dir.get().strip()
            if not raw:
                self._restore_status_lbl.configure(text="Seleziona una cartella personalizzata di destinazione.", text_color="#F87171")
                return
            custom_root = Path(raw)

        if not self._ask_in_app_confirm(
            "Conferma ripristino salvataggi",
            f"Stai per ripristinare {len(chosen)} salvataggi dallo snapshot '{snap.slot_name}' ({snap.timestamp}).\n\n"
            "• I file verranno estratti nelle cartelle di origine indicate.\n"
            "• Ogni singolo file estratto verrà verificato tramite checksum SHA-256.",
            confirm_text="Avvia ripristino",
            cancel_text="Annulla",
            accent_color="#3B82F6",
            icon_char="↺",
        ):
            return
        if self._is_busy or getattr(self, "_restore_running", False):
            self._restore_status_lbl.configure(
                text="Attendi la conclusione dell'operazione già in corso.", text_color="#FBBF24"
            )
            return

        self._restore_running = True
        self._cancel_event.clear()
        self._set_busy(True, "Ripristino e verifica SHA-256 in corso...")
        self._restore_start_ts = time.monotonic()
        self._restore_go_btn.configure(state="disabled")
        self._restore_prog_bar.set(0.0)
        self._restore_percent_lbl.configure(text="0%")
        self._restore_eta_pill.configure(
            text="⏱ Trascorso: 0s",
            fg_color=("#DBEAFE", "#1E3A8A"),
            text_color=("#1D4ED8", "#93C5FD"),
        )
        self._restore_status_lbl.configure(text="Ripristino e verifica SHA-256 in corso...", text_color="#60A5FA")

        create_safety = bool(self._restore_safety_var.get())
        lib_roots_snapshot = list(self.config.game_library_roots)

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
                self._event_queue.put(("RESTORE_DONE", res, custom_root is None, None))
            except Exception as exc:
                self._emit_log("ERROR", f"Errore imprevisto durante il ripristino: {exc}")
                self._event_queue.put(("RESTORE_DONE", [], False, str(exc)))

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
            header, text="Cartelle Libreria Giochi", font=ctk.CTkFont(size=18, weight="bold"), text_color=TEXT_PRIMARY
        ).pack(anchor="w", padx=16, pady=(12, 2))
        ctk.CTkLabel(
            header,
            text="Aggiungi le cartelle principali dove tieni i giochi installati (es. D:\\Games, G:\\Giochi).\n"
                 "Lo scanner legge solo i salvataggi portatili di Goldberg, ALI213, 3DMGAME, Profile, Saves senza copiare i file del gioco.",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
            justify="left",
        ).pack(anchor="w", padx=16, pady=(0, 12))

        self._libs_scroll = ctk.CTkScrollableFrame(page, fg_color=BG_SURFACE, border_width=1, border_color=BORDER_SUBTLE, corner_radius=CARD_RADIUS)
        self._libs_scroll.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 8))
        self._libs_scroll.grid_columnconfigure(0, weight=1)
        self._optimize_scrollable_frame(self._libs_scroll)

        footer = ctk.CTkFrame(page, fg_color=BG_SURFACE, border_width=1, border_color=BORDER_SUBTLE, corner_radius=CARD_RADIUS)
        footer.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 12))

        def add_lib() -> None:
            if self._is_busy:
                return
            chosen = filedialog.askdirectory(title="Seleziona cartella libreria giochi")
            if not chosen or self._is_busy:
                return
            norm = os.path.normpath(chosen)
            keys = {normalize_path_key(x) for x in self.config.game_library_roots}
            if normalize_path_key(norm) not in keys:
                self.config.game_library_roots.append(norm)
                self.config_store.save(self.config)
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
            self.config_store.save(self.config)
            self._refresh_libraries_list()
            self._emit_log("INFO", f"Rilevate {added} nuove cartelle libreria su questo PC.")

        def save_and_rescan() -> None:
            self.show_page("backup")
            self.start_scan()

        ctk.CTkButton(
            footer,
            text="+ Aggiungi cartella",
            corner_radius=CTRL_RADIUS,
            fg_color=BTN_ACCENT_BG,
            hover_color=BTN_ACCENT_HOVER,
            command=add_lib,
        ).pack(side="left", padx=(14, 6), pady=12)
        ctk.CTkButton(
            footer,
            text="Rileva su questo PC",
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
            text="Salva e Riscansiona",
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
                text="Nessuna cartella libreria configurata per questo PC.",
                text_color=TEXT_MUTED,
            ).grid(row=0, column=0, pady=24)
            return
        for idx, lib_path in enumerate(self.config.game_library_roots):
            rf = ctk.CTkFrame(self._libs_scroll, fg_color=BG_CARD, border_width=1, border_color=BORDER_SUBTLE, corner_radius=CTRL_RADIUS)
            rf.grid(row=idx, column=0, sticky="ew", padx=4, pady=3)
            rf.grid_columnconfigure(0, weight=1)
            exists = _safe_is_dir(Path(lib_path))
            status_txt = "Esiste" if exists else "Non trovata su questo PC"
            status_col = "#4ADE80" if exists else "#FBBF24"
            ctk.CTkLabel(rf, text=lib_path, anchor="w", text_color=TEXT_PRIMARY, font=ctk.CTkFont(weight="bold")).grid(
                row=0, column=0, padx=12, pady=8, sticky="ew"
            )
            ctk.CTkLabel(rf, text=status_txt, text_color=status_col, font=ctk.CTkFont(size=11)).grid(
                row=0, column=1, padx=8, pady=8
            )
            ctk.CTkButton(
                rf,
                text="Rimuovi",
                width=80,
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
            self.config_store.save(self.config)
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
        ctk.CTkLabel(header, text="Impostazioni", font=ctk.CTkFont(size=18, weight="bold"), text_color=TEXT_PRIMARY).pack(
            anchor="w", padx=16, pady=(12, 2)
        )
        ctk.CTkLabel(
            header,
            text=f"Configurazione globale + profilo dedicato per questo PC ({get_machine_id()})",
            font=ctk.CTkFont(size=12),
            text_color=TEXT_SECONDARY,
        ).pack(anchor="w", padx=16, pady=(0, 12))

        scroll = ctk.CTkScrollableFrame(page, fg_color="transparent")
        scroll.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 8))
        scroll.grid_columnconfigure(0, weight=1)
        self._optimize_scrollable_frame(scroll)

        # Card 1: Aspetto & UX
        c1 = self._settings_card(scroll, 0, "Aspetto & Interfaccia")
        self._set_theme_var = ctk.StringVar(value=self.config.theme_mode)
        self._set_group_var = ctk.BooleanVar(value=self.config.group_entries)
        self._set_icons_var = ctk.BooleanVar(value=self.config.download_icons)

        ctk.CTkLabel(c1, text="Tema grafico:", text_color=TEXT_PRIMARY).grid(row=1, column=0, padx=14, pady=6, sticky="w")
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
        ctk.CTkSwitch(
            c1,
            text="Raggruppa salvataggi dello stesso gioco in una sola scheda espandibile",
            variable=self._set_group_var,
            progress_color=BTN_ACCENT_BG,
            text_color=TEXT_SECONDARY,
        ).grid(row=2, column=0, columnspan=2, padx=14, pady=6, sticky="w")
        ctk.CTkSwitch(
            c1,
            text="Mostra icone e scarica copertine ufficiali Steam (salvate in cache locale)",
            variable=self._set_icons_var,
            progress_color=BTN_ACCENT_BG,
            text_color=TEXT_SECONDARY,
        ).grid(row=3, column=0, columnspan=2, padx=14, pady=(6, 12), sticky="w")

        # Card 2: Destinazione & Portabilità Multi-PC
        c2 = self._settings_card(scroll, 1, "Destinazione & Portabilità Multi-PC")
        self._set_dest_var = ctk.StringVar(value=self.config.destination_dir)
        ctk.CTkLabel(c2, text="Cartella backup (per questo PC):", text_color=TEXT_PRIMARY).grid(
            row=1, column=0, padx=14, pady=6, sticky="w"
        )
        dest_row = ctk.CTkFrame(c2, fg_color="transparent")
        dest_row.grid(row=2, column=0, columnspan=2, sticky="ew", padx=14, pady=4)
        dest_row.grid_columnconfigure(0, weight=1)
        ctk.CTkEntry(dest_row, textvariable=self._set_dest_var, corner_radius=CTRL_RADIUS, fg_color=BG_SUBROW, border_color=BORDER_SUBTLE).grid(
            row=0, column=0, sticky="ew", padx=(0, 6)
        )

        def browse_set_dest() -> None:
            chosen = filedialog.askdirectory(title="Seleziona cartella backup", initialdir=self._set_dest_var.get())
            if chosen:
                self._set_dest_var.set(os.path.normpath(chosen))

        ctk.CTkButton(
            dest_row,
            text="Sfoglia...",
            width=95,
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

        ctk.CTkLabel(presets, text="Preset rapidi:", text_color=TEXT_MUTED, font=ctk.CTkFont(size=11)).pack(side="left", padx=(0, 8))
        for p_txt, p_w, p_cmd in (
            ("OneDrive\\Data", 115, set_preset_onedrive),
            ("Documenti PC", 115, set_preset_docs),
            ("Portatile (accanto app)", 155, set_preset_portable),
        ):
            ctk.CTkButton(
                presets,
                text=p_txt,
                width=p_w,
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
        c3 = self._settings_card(scroll, 2, "Compressione, Storico & Sicurezza")
        self._comp_labels = {
            "deflate_max": "ZIP Massima (Deflate lv.9 - compatibile Windows)",
            "lzma": "LZMA Ultra-compatta (richiede 7-Zip per aprire a mano)",
        }
        self._inv_comp_labels = {v: k for k, v in self._comp_labels.items()}
        self._set_comp_var = ctk.StringVar(value=self._comp_labels.get(self.config.compression_mode, self._comp_labels["deflate_max"]))
        self._set_keep_var = ctk.StringVar(value=str(self.config.keep_previous_count))
        self._set_heavy_var = ctk.StringVar(value=str(self.config.heavy_warning_mb))

        ctk.CTkLabel(c3, text="Compressione archivi:", text_color=TEXT_PRIMARY).grid(row=1, column=0, padx=14, pady=6, sticky="w")
        self._set_comp_select = _ThemedSelect(
            c3,
            root_window=self,
            variable=self._set_comp_var,
            values=list(self._comp_labels.values()),
            width=380,
            height=34,
        )
        self._set_comp_select.grid(row=1, column=1, padx=14, pady=6, sticky="w")
        ctk.CTkLabel(c3, text="Backup precedenti da conservare:", text_color=TEXT_PRIMARY).grid(
            row=2, column=0, padx=14, pady=6, sticky="w"
        )
        self._set_keep_select = _ThemedSelect(
            c3,
            root_window=self,
            variable=self._set_keep_var,
            values=["1", "2", "3", "4", "5"],
            width=140,
            height=34,
        )
        self._set_keep_select.grid(row=2, column=1, padx=14, pady=6, sticky="w")
        ctk.CTkLabel(c3, text="Avviso cartella pesante oltre (MB):", text_color=TEXT_PRIMARY).grid(
            row=3, column=0, padx=14, pady=6, sticky="w"
        )
        ctk.CTkEntry(c3, textvariable=self._set_heavy_var, width=120, corner_radius=CTRL_RADIUS, fg_color=BG_SUBROW, border_color=BORDER_SUBTLE).grid(
            row=3, column=1, padx=14, pady=6, sticky="w"
        )
        ctk.CTkLabel(
            c3,
            text="Verifica integrità: CRC32 + SHA-256 attiva automaticamente su ogni file dopo backup e ripristino.",
            text_color="#4ADE80",
            font=ctk.CTkFont(size=11),
        ).grid(row=4, column=0, columnspan=2, padx=14, pady=(4, 12), sticky="w")

        # Card 4: Scansione, Cache, Voci Ignorate & Esporta/Importa
        c4 = self._settings_card(scroll, 3, "Scansione, Cache & Configurazione")
        self._set_online_appid_var = ctk.BooleanVar(value=self.config.online_appid_lookup)
        self._set_heuristics_var = ctk.BooleanVar(value=self.config.enable_heuristics)

        ctk.CTkSwitch(
            c4,
            text="Risolvi nomi AppID Steam online (salvati in cache locale per uso offline)",
            variable=self._set_online_appid_var,
            progress_color=BTN_ACCENT_BG,
            text_color=TEXT_SECONDARY,
        ).grid(row=1, column=0, columnspan=2, padx=14, pady=6, sticky="w")
        ctk.CTkSwitch(
            c4,
            text="Scansione euristica per scoprire automaticamente nuovi giochi (Candidati)",
            variable=self._set_heuristics_var,
            progress_color=BTN_ACCENT_BG,
            text_color=TEXT_SECONDARY,
        ).grid(row=2, column=0, columnspan=2, padx=14, pady=6, sticky="w")

        self._cache_info_lbl = ctk.CTkLabel(c4, text="", text_color=TEXT_MUTED, font=ctk.CTkFont(size=11))
        self._cache_info_lbl.grid(row=3, column=0, columnspan=2, padx=14, pady=(4, 6), sticky="w")

        util_row = ctk.CTkFrame(c4, fg_color="transparent")
        util_row.grid(row=4, column=0, columnspan=2, sticky="w", padx=14, pady=6)

        for u_txt, u_cmd in (
            ("Pulisci cache icone", self._clear_icon_cache),
            ("Esporta config...", self._export_config),
            ("Importa config...", self._import_config),
        ):
            ctk.CTkButton(
                util_row,
                text=u_txt,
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
            text="Voci ignorate",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(side="left")

        self._ignored_count_pill = ctk.CTkLabel(
            ign_title_row,
            text="0 voci",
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
            text="I giochi ignorati restano nascosti finché non li ripristini qui (il ripristino aggiorna subito la lista).",
            font=ctk.CTkFont(size=11),
            text_color=TEXT_MUTED,
            anchor="w",
        ).grid(row=1, column=0, sticky="w", pady=(2, 0))

        self._unignore_all_btn = ctk.CTkButton(
            ign_hdr,
            text="Ripristina tutte",
            width=128,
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
            text="Applica e Salva Impostazioni",
            width=220,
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
        self._set_theme_var.set(self.config.theme_mode)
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

    def _refresh_cache_and_ignored_box(self) -> None:
        ic_bytes = self.icon_manager.cache_size_bytes()
        app_count = len(self.steam_resolver._cache)
        self._cache_info_lbl.configure(
            text=f"Cache locale: {format_bytes(ic_bytes)} icone • {app_count} nomi AppID salvati"
        )
        for c in self._ignored_box.winfo_children():
            c.destroy()
        ignored = sorted(
            [(eid, d) for eid, d in self.config.entries.items() if d.get("ignored")],
            key=lambda kv: str(kv[1].get("name", kv[0])).lower(),
        )
        cnt = len(ignored)
        if hasattr(self, "_ignored_count_pill"):
            self._ignored_count_pill.configure(
                text="0 voci" if cnt == 0 else (f"{cnt} voce" if cnt == 1 else f"{cnt} voci"),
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
                text="✓ Nessuna voce ignorata — tutti i salvataggi rilevati sono visibili nella lista.",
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
                text="Sul PC" if exists_here else "Assente su questo PC",
                corner_radius=6,
                fg_color=("#DCFCE7", "#064E3B") if exists_here else ("#F1F5F9", "#1E293B"),
                text_color=("#15803D", "#6EE7B7") if exists_here else ("#64748B", "#94A3B8"),
                font=ctk.CTkFont(size=10, weight="bold"),
                padx=7,
                pady=1,
            ).pack(side="left")

            ctk.CTkLabel(
                info_col,
                text=decoded_path or "(percorso non disponibile)",
                anchor="w",
                text_color=TEXT_SECONDARY,
                font=ctk.CTkFont(size=11),
            ).grid(row=1, column=0, sticky="ew", pady=(2, 0))

            act_col = ctk.CTkFrame(row_card, fg_color="transparent")
            act_col.grid(row=0, column=1, sticky="e", padx=(4, 10), pady=7)
            if exists_here:
                ctk.CTkButton(
                    act_col,
                    text="Apri",
                    width=58,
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
                text="Ripristina",
                width=90,
                height=28,
                corner_radius=CTRL_RADIUS,
                fg_color=BTN_ACCENT_BG,
                hover_color=BTN_ACCENT_HOVER,
                text_color="#FFFFFF",
                font=ctk.CTkFont(size=11, weight="bold"),
                command=lambda target_eid=eid: self._unignore_single(target_eid),
            ).pack(side="left")

    def _preview_theme(self, mode: str) -> None:
        if mode in ("Dark", "Light", "System"):
            ctk.set_appearance_mode(mode)
            is_dark = self._is_dark_mode()
            table_bg = "#162032" if is_dark else "#FFFFFF"
            self._header_canvas.configure(bg=table_bg)
            self._table_canvas.configure(bg=table_bg)
            self._draw_header_canvas()
            self._render_rows(preserve_scroll=True)

    def _apply_settings(self) -> None:
        if self._is_busy:
            self._settings_feedback_lbl.configure(
                text="Attendi la conclusione dell'operazione in corso prima di salvare le impostazioni.",
                text_color="#FB923C",
            )
            return
        try:
            heavy_mb = max(10, int(self._set_heavy_var.get().strip()))
        except ValueError:
            self._settings_feedback_lbl.configure(
                text="Valore non valido per soglia MB (inserisci un numero >= 10).", text_color="#F87171"
            )
            return

        new_dest = os.path.normpath(self._set_dest_var.get().strip() or default_destination_dir())
        ok_dest, dest_err = self._validate_destination_dir(new_dest)
        if not ok_dest:
            self._settings_feedback_lbl.configure(text=dest_err, text_color="#F87171")
            return
        old_heur = self.config.enable_heuristics
        old_dest = self.config.destination_dir

        self.config.theme_mode = self._set_theme_var.get()
        ctk.set_appearance_mode(self.config.theme_mode)
        self.config.group_entries = self._set_group_var.get()
        self.group_toggle_var.set(self.config.group_entries)
        self.config.download_icons = self._set_icons_var.get()
        self.config.destination_dir = new_dest
        self.dest_var.set(new_dest)
        self.config.compression_mode = self._inv_comp_labels.get(self._set_comp_var.get(), "deflate_max")
        self.config.keep_previous_count = max(1, min(10, int(self._set_keep_var.get())))
        self.config.heavy_warning_mb = heavy_mb
        self.config.online_appid_lookup = self._set_online_appid_var.get()
        self.config.enable_heuristics = self._set_heuristics_var.get()

        self.dest_title_lbl.configure(text="Destinazione:")
        self._preview_theme(self.config.theme_mode)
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
        self.config_store.save(self.config, self.entries)
        self._render_rows(preserve_scroll=True)
        self._update_summary()
        self._refresh_sidebar_backup_status()
        self._settings_feedback_lbl.configure(text="Impostazioni salvate e applicate!", text_color="#4ADE80")

        if old_heur != self.config.enable_heuristics or normalize_path_key(old_dest) != normalize_path_key(new_dest):
            self.start_scan()

    def _clear_icon_cache(self) -> None:
        removed = self.icon_manager.clear_cache()
        self._refresh_cache_and_ignored_box()
        self._render_rows()
        self._settings_feedback_lbl.configure(text=f"Cache icone svuotata ({removed} file rimossi).", text_color="#38BDF8")

    def _export_config(self) -> None:
        if self._is_busy:
            self._settings_feedback_lbl.configure(
                text="Attendi la fine dell'operazione in corso prima di esportare la configurazione.",
                text_color="#FB923C",
            )
            return
        dest = filedialog.asksaveasfilename(
            title="Esporta configurazione",
            defaultextension=".json",
            initialfile="GameSaveVault_config.json",
            filetypes=[("JSON", "*.json")],
        )
        if not dest or self._is_busy:
            return
        self.config_store.export_to(Path(dest), self.config, self.entries)
        self._settings_feedback_lbl.configure(text=f"Configurazione esportata in {dest}", text_color="#4ADE80")

    def _import_config(self) -> None:
        if self._is_busy:
            self._settings_feedback_lbl.configure(
                text="Attendi la fine dell'operazione in corso prima di importare la configurazione.",
                text_color="#FB923C",
            )
            return
        src = filedialog.askopenfilename(title="Importa configurazione", filetypes=[("JSON", "*.json")])
        if not src or self._is_busy:
            return
        try:
            self.config = self.config_store.import_from(Path(src), self.steam_resolver)
            self._sync_settings_widgets()
            self.dest_var.set(self.config.destination_dir)
            self.group_toggle_var.set(self.config.group_entries)
            ctk.set_appearance_mode(self.config.theme_mode)
            self._settings_feedback_lbl.configure(text="Configurazione importata! Avvio scansione...", text_color="#4ADE80")
            self.start_scan()
        except Exception as exc:
            self._settings_feedback_lbl.configure(text=f"Errore importazione: {exc}", text_color="#F87171")

    def _unignore_single(self, eid: str) -> None:
        if self._is_busy:
            return
        if eid in self.config.entries:
            self.config.entries[eid]["ignored"] = False
            in_mem = self._entries_by_id.get(eid)
            if in_mem is not None:
                in_mem.ignored = False
            self.config_store.save(self.config, self.entries or None)
            self._refresh_cache_and_ignored_box()
            self._settings_feedback_lbl.configure(
                text="Voce ripristinata — aggiornamento lista salvataggi in corso...", text_color="#4ADE80"
            )
            if not self._is_busy:
                self.start_scan()

    def _unignore_all(self) -> None:
        if self._is_busy:
            return
        restored_cnt = 0
        for eid, d in self.config.entries.items():
            if d.get("ignored"):
                d["ignored"] = False
                restored_cnt += 1
                in_mem = self._entries_by_id.get(eid)
                if in_mem is not None:
                    in_mem.ignored = False
        self.config_store.save(self.config, self.entries or None)
        self._refresh_cache_and_ignored_box()
        if restored_cnt > 0:
            self._settings_feedback_lbl.configure(
                text=f"{restored_cnt} voci ripristinate — aggiornamento lista salvataggi in corso...",
                text_color="#4ADE80",
            )
            if not self._is_busy:
                self.start_scan()
        else:
            self._settings_feedback_lbl.configure(text="Nessuna voce ignorata da ripristinare.", text_color=TEXT_MUTED)

    # ------------------------------------------------------------------
    # Discovery, Size Analysis, Async Steam Names & Icons
    # ------------------------------------------------------------------
    def start_scan(self) -> None:
        if self._is_busy or bool(self.__dict__.get("_restore_running", False)):
            return
        if self.__dict__.get("_active_modal_overlay") is not None:
            # Never start a background worker underneath an open modal (prevents concurrent workers)
            try:
                self.after(300, self.start_scan)
            except Exception:
                pass
            return
        cur_worker = self.__dict__.get("_worker_thread")
        if cur_worker is not None and cur_worker.is_alive():
            return
        self._set_busy(True, "Scansione salvataggi in corso...")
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
        )

        def worker() -> None:
            try:
                self._emit_log("INFO", "Avvio ricerca automatica salvataggi...")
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

                self._event_queue.put(("SCAN_MERGED", merged))

                def on_size_prog(idx: int, total: int, entry: SaveEntry) -> None:
                    self._event_queue.put(("ENTRY_UPDATED", entry))
                    self._event_queue.put(("PROGRESS", idx / max(1, total), f"Analisi ({idx}/{total}): {entry.name}"))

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
                            self._event_queue.put(("ENTRY_UPDATED", entry))

                # Fetch missing game icons (both Steam and non-Steam/local/Wikipedia) into local cache
                if scan_dl_icons and not self._cancel_event.is_set():
                    scan_groups = group_save_entries(merged, enabled=True)
                    for g in scan_groups:
                        if self._cancel_event.is_set():
                            break
                        if self.icon_manager.fetch_game_icon_online(g.display_name, g.primary_appid):
                            self._event_queue.put(("ICON_UPDATED", g.primary_appid or g.display_name))

                self._event_queue.put(("SCAN_DONE", merged, scan_baselines_copy))
            except Exception as exc:
                self._emit_log("ERROR", f"Errore durante la scansione: {exc}")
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
    ) -> str:
        """
        Displays a compact, floating themed popup window centered over the main window.
        buttons: list of (return_key, label_text, fg_color, hover_color)
        """
        if self._modal_auto_response is not None:
            resp = self._modal_auto_response
            self._modal_auto_response = None
            return resp

        if self._active_modal_overlay is not None:
            prev_cancel = getattr(self, "_active_modal_cancel_cb", None)
            self._active_modal_cancel_cb = None
            if callable(prev_cancel):
                try:
                    prev_cancel()
                except Exception:
                    pass
            if self._active_modal_overlay is not None:
                try:
                    self._active_modal_overlay.grab_release()
                    self._active_modal_overlay.destroy()
                except Exception:
                    pass
                self._active_modal_overlay = None

        default_close_key = next(
            (k for k, *_ in buttons if k in ("cancel", "close", "resume")),
            buttons[0][0] if buttons else "cancel",
        )
        result_var = tk.StringVar(value=default_close_key)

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
                    text=f"Elenco completo ({item_count} elementi) — scorri la lista per vedere tutto",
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

        self._active_modal_cancel_cb = lambda: _choose(default_close_key)

        def _on_popup_destroy(event: tk.Event) -> None:
            if event.widget is popup and not modal_resolved:
                _choose(default_close_key)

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

        popup.protocol("WM_DELETE_WINDOW", lambda: _choose(default_close_key))
        popup.bind("<Escape>", lambda _ev: _choose(default_close_key))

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
        popup.after(220, lambda p=popup: self._apply_window_icon(p))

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
            return default_close_key
        finally:
            if self._active_modal_overlay is popup:
                self._active_modal_overlay = None
                self._active_modal_cancel_cb = None

    def _ask_in_app_confirm(
        self,
        title: str,
        message: str,
        confirm_text: str = "Conferma",
        cancel_text: str = "Annulla",
        accent_color: str = "#3B82F6",
        icon_char: str = "?",
        danger: bool = False,
        detail_lines: Optional[List[str]] = None,
    ) -> bool:
        c_fg = "#DC2626" if danger else "#2563EB"
        c_hv = "#B91C1C" if danger else "#1D4ED8"
        choice = self._show_in_app_modal(
            title=title,
            message=message,
            buttons=[
                ("cancel", cancel_text, "#334155", "#475569"),
                ("confirm", confirm_text, c_fg, c_hv),
            ],
            accent_color="#EF4444" if danger else accent_color,
            icon_char=icon_char,
            detail_lines=detail_lines,
        )
        return choice == "confirm"

    # ------------------------------------------------------------------
    # Multi-Select Filter Dropdown Menu
    # ------------------------------------------------------------------
    def _format_filter_button_label(self) -> str:
        n = len(self._active_filters)
        if n == 0:
            return "Filtri: Tutti ▾"
        if n == 1:
            only = next(iter(self._active_filters))
            short = only if len(only) <= 13 else only[:12] + "…"
            return f"Filtro: {short} ▾"
        return f"Filtri: {n} attivi ▾"

    def _update_filter_button_style(self) -> None:
        has_active = len(self._active_filters) > 0
        self.filter_btn.configure(
            text=self._format_filter_button_label(),
            fg_color=("#2563EB", "#1E3A8A") if has_active else ("#E2E8F0", "#1E293B"),
            hover_color=("#1D4ED8", "#1D4ED8") if has_active else ("#CBD5E1", "#334155"),
            border_color=("#1D4ED8", "#3B82F6") if has_active else ("#CBD5E1", "#334155"),
            text_color=("#FFFFFF", "#F8FAFC") if has_active else ("#0F172A", "#E2E8F0"),
        )

    @staticmethod
    def _entry_matches_single_filter_tag(e: SaveEntry, tag: str) -> bool:
        if tag == "Selezionati":
            return bool(e.selected)
        if tag == "Da sincronizzare":
            return e.sync_state in (
                SyncState.CONFLICT,
                SyncState.BACKUP_NEWER,
                SyncState.LOCAL_NEWER,
                SyncState.LOCAL_ONLY,
            )
        if tag == "Ufficiali":
            return e.source_type == SourceType.OFFICIAL
        if tag in ("Standalone / SteamEmu", "Emulatori"):
            return e.source_type == SourceType.EMULATOR
        if tag == "Cartella Gioco":
            return e.source_type == SourceType.GAME_DIR
        if tag == "Sistema":
            return e.source_type == SourceType.SYSTEM
        if tag == "Candidati":
            return bool(e.is_candidate)
        if tag == "Personalizzati":
            return bool(e.is_custom)
        if tag == "Solo in backup":
            return e.status == EntryStatus.ARCHIVED_ONLY
        if tag == "Con problemi / Pesanti":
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
            text="Filtra per etichette (selezione multipla)",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color=("#0F172A", "#F8FAFC"),
            anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=10, pady=6)

        ctk.CTkButton(
            hdr,
            text="Tutti (Azzera)",
            width=86,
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
                text=tag,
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
            text="Più etichette = mostra voci di ciascuna",
            font=ctk.CTkFont(size=10),
            text_color=("#64748B", "#94A3B8"),
            anchor="w",
        ).grid(row=0, column=0, sticky="w")

        ctk.CTkButton(
            footer,
            text="Chiudi",
            width=68,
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
    def _on_backup_or_cancel(self) -> None:
        if self._is_busy:
            if self._is_backup_running:
                self._on_cancel_backup_click()
            return

        self.__dict__.setdefault("_pending_push_override_ids", set()).clear()
        selected_local = [e for e in self.entries if e.selected and e.exists]
        archived_only = [e for e in self.entries if e.status == EntryStatus.ARCHIVED_ONLY]
        missing_selected = [e for e in self.entries if e.selected and not e.exists and not e.in_current_backup]

        if not selected_local and not archived_only and not missing_selected:
            self._show_result_banner(
                "Seleziona almeno un gioco da salvare prima di avviare il backup.",
                border_color="#FBBF24",
            )
            return

        extra_pulls: List[SaveEntry] = []

        # Conflitti reali (entrambi i PC modificati dopo l'ultimo allineamento) -> risolvi prima di sovrascrivere
        conflicts_selected = [e for e in selected_local if e.sync_state == SyncState.CONFLICT]
        if conflicts_selected:
            c_pulls, _cloned_mc, ok_res = self._resolve_conflicts_modal(conflicts_selected)
            if not ok_res or self._is_busy:
                self.__dict__.setdefault("_pending_push_override_ids", set()).clear()
                return
            extra_pulls.extend(c_pulls)
            selected_local = [e for e in self.entries if e.selected and e.exists]
            if not extra_pulls and not selected_local and not archived_only and not missing_selected:
                self.__dict__.setdefault("_pending_push_override_ids", set()).clear()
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
                f"• {e.name}  (in Corrente da {e.backup_machine_id or 'altro PC'}: {e.last_backup_timestamp or 'più recente'})"
                for e in sorted(newer_in_backup, key=lambda x: x.name.lower())
            ]
            choice = self._show_in_app_modal(
                title="Salvataggi più recenti rilevati nel Backup (Multi-PC)",
                message=(
                    f"Attenzione: {len(newer_in_backup)} salvataggi selezionati su questo PC risultano PIÙ VECCHI "
                    "rispetto a quelli presenti nel backup 'Corrente' (es. salvati da un altro PC).\n\n"
                    "Cosa vuoi fare per non perdere i progressi più recenti dell'altro PC?"
                ),
                buttons=[
                    ("sync_first", "Sincronizza prima (⬇ Scarica + ⬆ Backup)", "#4F46E5", "#4338CA"),
                    ("skip_newer", "Salta più recenti nel backup", "#0284C7", "#0369A1"),
                    ("overwrite", "Sovrascrivi comunque con locali", "#DC2626", "#B91C1C"),
                    ("cancel", "Annulla", "#334155", "#475569"),
                ],
                accent_color="#818CF8",
                icon_char="⇄",
                detail_lines=detail_lines,
            )
            if choice in (None, "cancel") or self._is_busy:
                self.__dict__.setdefault("_pending_push_override_ids", set()).clear()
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
                if not extra_pulls and not selected_local and not archived_only and not missing_selected:
                    self.__dict__.setdefault("_pending_push_override_ids", set()).clear()
                    return

        heavy_selected = [
            e for e in selected_local
            if e.size_bytes is not None and e.size_bytes > self.config.heavy_warning_mb * 1024 * 1024
        ]
        if heavy_selected:
            detail_lines = [
                f"• {e.name}  ({format_bytes(e.size_bytes)} — {e.file_count} file)"
                for e in sorted(heavy_selected, key=lambda x: -(x.size_bytes or 0))
            ]
            total_heavy_b = sum(e.size_bytes or 0 for e in heavy_selected)
            choice = self._show_in_app_modal(
                title=f"Cartelle molto grandi rilevate (> {self.config.heavy_warning_mb} MB)",
                message=(
                    f"{len(heavy_selected)} cartelle selezionate occupano complessivamente "
                    f"{format_bytes(total_heavy_b)}.\n"
                    "Spesso dimensioni così elevate dipendono da mod, cache shader o replay video "
                    "che allungano il tempo di compressione.\n\n"
                    "Come vuoi procedere con questo backup?"
                ),
                buttons=[
                    ("cancel", "Annulla", "#334155", "#475569"),
                    ("skip_heavy", "Salta pesanti e avvia", "#0284C7", "#0369A1"),
                    ("include_all", "Includi tutto e avvia", "#10B981", "#059669"),
                ],
                accent_color="#F59E0B",
                icon_char="⚠",
                detail_lines=detail_lines,
            )
            if choice in (None, "cancel") or self._is_busy:
                self.__dict__.setdefault("_pending_push_override_ids", set()).clear()
                self._show_result_banner(
                    "Avvio backup annullato: puoi deselezionare manualmente le cartelle pesanti [>Soglia] o riavviare.",
                    border_color="#64748B",
                )
                return
            if choice == "skip_heavy":
                for he in heavy_selected:
                    he.selected = False
                extra_pulls = [e for e in extra_pulls if e not in heavy_selected]
                self._render_rows(preserve_scroll=True)
                self._update_summary()
                selected_local = [e for e in self.entries if e.selected and e.exists]
                if not extra_pulls and not selected_local and not archived_only and not missing_selected:
                    self.__dict__.setdefault("_pending_push_override_ids", set()).clear()
                    self._show_result_banner(
                        "Nessun salvataggio rimasto selezionato dopo aver escluso le cartelle pesanti.",
                        border_color="#FBBF24",
                    )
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
                title="Spazio su disco ridotto nella destinazione",
                message=(
                    f"Lo spazio libero sul disco di destinazione ({format_bytes(free_b)}) è inferiore "
                    f"alla dimensione non compressa dei salvataggi selezionati ({format_bytes(est_bytes)}).\n\n"
                    "Grazie alla compressione ZIP e al riutilizzo degli archivi invariati il backup "
                    "potrebbe comunque rientrare nello spazio disponibile. Vuoi avviare comunque?"
                ),
                confirm_text="Avvia comunque",
                cancel_text="Non avviare",
                accent_color="#F59E0B",
                icon_char="⚠",
            )
            if not ok:
                pending_overrides.clear()
                if self._is_busy:
                    self._restore_backup_button()
                    self._set_busy(False, "Backup non avviato (spazio disco ridotto).")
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
        if pending_overrides:
            for e in self.entries:
                if e.entry_id in pending_overrides and e.sync_state == SyncState.CONFLICT:
                    e.sync_state = SyncState.LOCAL_NEWER
            pending_overrides.clear()

        self.result_banner.grid_remove()
        self.config_store.save(self.config, self.entries)
        self._cancel_event.clear()
        self._pause_event.clear()
        self._is_sync_running = False
        self._is_backup_running = True
        self._is_paused = False
        self._pause_started_ts = 0.0
        self._paused_total_sec = 0.0
        self._last_progress_frac = 0.0
        self._smoothed_rem_sec = None
        self._last_eta_sample_ts = 0.0
        self._last_eta_sample_frac = 0.0
        self._run_estimated_total_sec = self._estimate_pre_backup_seconds()
        self._run_start_ts = time.monotonic()

        self._set_busy(True, "Avvio backup e verifica integrità...")
        if hasattr(self, "mid_btns"):
            self.mid_btns.grid_remove()
        self.backup_btn.grid_remove()
        self.pause_btn.configure(
            text="Pausa ⏸",
            fg_color="#F59E0B",
            hover_color="#D97706",
            state="normal",
        )
        self.cancel_btn.configure(
            text="Annulla ✕",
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
            text=f"⏱ Trascorso: 0s • Rimanente: ~{est_str}",
            fg_color=("#DBEAFE", "#1E3A8A"),
            text_color=("#1D4ED8", "#93C5FD"),
        )

        entries_snapshot = [dataclasses.replace(e, warnings=list(e.warnings)) for e in self.entries]
        backup_comp_mode = self.config.compression_mode
        backup_dest_dir = self.config.destination_dir
        backup_lib_roots = list(self.config.game_library_roots)

        def worker() -> None:
            try:
                self._emit_log("INFO", f"Avvio backup compresso ({backup_comp_mode}) in: {backup_dest_dir}")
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
                self._emit_log("ERROR", f"Errore imprevisto durante il backup: {exc}")
                self._event_queue.put(("TASK_ERROR", str(exc)))

        self._worker_thread = threading.Thread(target=worker, daemon=True)
        self._worker_thread.start()

    def _on_pause_or_resume_backup(self) -> None:
        if not self._is_busy or not (self._is_backup_running or self._is_sync_running):
            return
        op_name = "Sincronizzazione" if self._is_sync_running else "Backup"
        if not self._is_paused:
            self._is_paused = True
            self._pause_started_ts = time.monotonic()
            self._pause_event.set()
            self.pause_btn.configure(
                text="Riprendi ▶",
                fg_color="#10B981",
                hover_color="#059669",
            )
            self.progress_label.configure(
                text=f"⏸ {op_name} in pausa — premi 'Riprendi ▶' per continuare dal punto esatto"
            )
            self.eta_pill.configure(
                text="⏸ IN PAUSA (nessun file perso)",
                fg_color=("#FEF3C7", "#451A03"),
                text_color=("#B45309", "#FCD34D"),
            )
            self._emit_log("INFO", f"{op_name} messo in pausa dall'utente.")
        else:
            if self._pause_started_ts > 0:
                self._paused_total_sec += max(0.0, time.monotonic() - self._pause_started_ts)
                self._pause_started_ts = 0.0
            self._is_paused = False
            self._pause_event.clear()
            self.pause_btn.configure(
                text="Pausa ⏸",
                fg_color="#F59E0B",
                hover_color="#D97706",
            )
            self.progress_label.configure(text=f"Ripresa {op_name.lower()} in corso...")
            self._emit_log("INFO", f"{op_name} ripreso dall'utente.")

    def _on_cancel_backup_click(self) -> None:
        if not self._is_busy or not (self._is_backup_running or self._is_sync_running):
            return
        is_sync = self._is_sync_running
        op_title = "sincronizzazione" if is_sync else "backup"
        was_paused = self._is_paused
        if not was_paused:
            self._is_paused = True
            self._pause_started_ts = time.monotonic()
            self._pause_event.set()
            self.pause_btn.configure(
                text="Riprendi ▶",
                fg_color="#10B981",
                hover_color="#059669",
            )

        if is_sync:
            modal_msg = (
                "La sincronizzazione è stata temporaneamente messa in pausa mentre decidi.\n\n"
                "Cosa succede se interrompi adesso:\n"
                "• Il backup in 'Corrente' NON viene modificato e resta integro.\n"
                "• I giochi già estratti restano completi e verificati con SHA-256.\n"
                "• Eventuali salvataggi locali preesistenti hanno già una copia '.pre_restore_' di sicurezza.\n"
                "• Il file eventualmente in corso viene annullato in modo pulito."
            )
            btn_specs = [
                ("resume", "Continua sincronizzazione", "#10B981", "#059669"),
                ("keep_paused", "Lascia in pausa", "#D97706", "#B45309"),
                ("cancel_now", "Interrompi sincronizzazione", "#DC2626", "#B91C1C"),
            ]
            abort_lbl = "Interruzione sincronizzazione in corso..."
        else:
            modal_msg = (
                "Il backup è stato temporaneamente messo in pausa mentre decidi.\n\n"
                "Cosa succede se interrompi adesso:\n"
                "• I tuoi salvataggi originali dei giochi NON vengono toccati.\n"
                "• I backup già esistenti (Corrente e Precedente) restano intatti e sicuri.\n"
                "• Solo la cartella temporanea di lavoro (_InCorso) creata per questa sessione verrà rimossa."
            )
            btn_specs = [
                ("resume", "Continua il backup", "#10B981", "#059669"),
                ("keep_paused", "Lascia in pausa", "#D97706", "#B45309"),
                ("cancel_now", "Interrompi backup", "#DC2626", "#B91C1C"),
            ]
            abort_lbl = "Interruzione in corso: pulizia cartella temporanea (_InCorso)..."

        choice = self._show_in_app_modal(
            title=f"Interrompere {'la' if is_sync else 'il'} {op_title} in corso?",
            message=modal_msg,
            buttons=btn_specs,
            accent_color="#EF4444",
            icon_char="⏹",
        )
        # Re-verify worker state: the background task may have completed or transitioned while the modal was open
        if not (self._is_backup_running or self._is_sync_running):
            self._is_paused = False
            self._pause_event.clear()
            return
        cur_is_sync = self._is_sync_running
        cur_abort_lbl = (
            "Interruzione sincronizzazione in corso..."
            if cur_is_sync
            else "Interruzione in corso: pulizia cartella temporanea (_InCorso)..."
        )
        if choice == "cancel_now":
            self._cancel_event.set()
            self._pause_event.clear()
            self._is_paused = False
            self.pause_btn.configure(state="disabled")
            self.cancel_btn.configure(text="Interruzione...", state="disabled")
            self.progress_label.configure(text=cur_abort_lbl)
            self.eta_pill.configure(
                text="⏹ Interruzione sicura...",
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
                text="Pausa ⏸",
                fg_color="#F59E0B",
                hover_color="#D97706",
            )
            self.progress_label.configure(
                text="Sincronizzazione in corso..." if cur_is_sync else "Backup in corso..."
            )
        else:
            self.progress_label.configure(
                text=f"⏸ {'Sincronizzazione' if cur_is_sync else 'Backup'} in pausa — premi 'Riprendi ▶' per continuare dal punto esatto"
            )
            self.eta_pill.configure(
                text="⏸ IN PAUSA (nessun file perso)",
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
            return f"{s}s"
        mins, rem_s = divmod(s, 60)
        if mins < 60:
            return f"{mins}m {rem_s:02d}s"
        hrs, rem_m = divmod(mins, 60)
        return f"{hrs}h {rem_m:02d}m"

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
        return (
            self._col_sel_w
            + self._col_icon_w
            + self._col_game_w
            + self._col_path_min_w
            + self._col_size_w
            + self._col_status_w
            + self._col_actions_w
            + 16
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
        path_w = max(self._col_path_min_w, target_w - fixed_without_path)
        widths = [
            self._col_sel_w,
            self._col_icon_w,
            self._col_game_w,
            path_w,
            self._col_size_w,
            self._col_status_w,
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
            (0, "Sel", "center", 0, None),
            (1, "Icona", "center", 0, None),
            (2, "Gioco / App", "w", 8, "game"),
            (3, "Percorsi salvataggi", "w", 8, "size"),
            (4, "Dim.", "e", -12, "status"),
            (5, "Stato", "w", 8, None),
            (6, "Azioni", "center", 0, None),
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
                drag_state["start_w"] = max(self._col_path_min_w, b3[1] - b3[0])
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
                self._col_path_min_w = max(160, min(950, start_w + dx))
            elif target == "status":
                self._col_size_w = max(72, min(240, start_w + dx))
            self._draw_header_canvas()
            if self._col_resize_after_id is None:
                self._col_resize_after_id = self.after(18, self._apply_column_widths_to_rows)

        def _on_header_release(_event) -> None:
            if not drag_state.get("target"):
                return
            drag_state["target"] = None
            if self._col_resize_after_id is not None:
                self.after_cancel(self._col_resize_after_id)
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
                    state["fit_after"] = self.after(45, _apply_fit)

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
                state["bbox_after"] = self.after(25, _apply_bbox)

        orig_check = sf.check_if_master_is_canvas

        def _guarded_check(widget, _orig=orig_check, _sf=sf) -> bool:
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
    def _poll_events(self) -> None:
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
                    elif kind == "SCAN_MERGED":
                        _, merged = ev
                        self.entries = merged
                        self._entries_by_id = {e.entry_id: e for e in self.entries}
                        self._render_rows()
                        needs_summary_update = True
                    elif kind == "ENTRY_UPDATED":
                        _, entry = ev
                        self._update_entry_and_group_in_place(entry)
                        needs_summary_update = True
                    elif kind == "ICON_UPDATED":
                        _, appid = ev
                        self._refresh_icons_for_appid(appid)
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
                                f"Scansione completata — {len(conflicts)} conflitti Multi-PC e {len(to_pull)} da scaricare.",
                            )
                            self._show_result_banner(
                                f"⚠ Rilevati {len(conflicts)} salvataggi modificati su entrambi i PC (+ {len(to_pull)} più recenti nel backup). Premi 'Sincronizza PC' per scegliere senza perdere dati.",
                                border_color="#F59E0B",
                            )
                        elif to_pull:
                            self._set_busy(
                                False,
                                f"Scansione completata — {len(to_pull)} salvataggi più recenti disponibili da altro PC (premi 'Sincronizza PC ⇄').",
                            )
                            self._show_result_banner(
                                f"⇄ Rilevati {len(to_pull)} salvataggi più recenti nel backup (da altro PC). Premi 'Sincronizza PC ⇄' per scaricarli su questo PC.",
                                border_color="#818CF8",
                            )
                        else:
                            self._set_busy(False, "Scansione completata — pronto per il backup.")
                        latest_progress = None
                        self.progress_bar.set(1.0)
                        self.percent_label.configure(text="100%")
                        self._emit_log("INFO", f"Scansione completata: {len(self.entries)} percorsi rilevati.")

                    elif kind == "SYNC_PULL_DONE":
                        _, results_list, run_backup_after = ev
                        latest_progress = None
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
                                f"Sincronizzazione interrotta — {len(ok_items)} giochi estratti e verificati.",
                            )
                            self.eta_pill.configure(
                                text="⏹ Sincronizzazione interrotta",
                                fg_color=("#FEF3C7", "#451A03"),
                                text_color=("#B45309", "#FCD34D"),
                            )
                            self._emit_log(
                                "WARNING",
                                f"Sincronizzazione PC interrotta dall'utente ({len(ok_items)} giochi già completati e verificati).",
                            )
                            self._show_result_banner(
                                f"⏹ Sincronizzazione interrotta dall'utente ({len(ok_items)} salvataggi già estratti e verificati).",
                                border_color="#F59E0B",
                            )
                            self.start_scan()
                        elif ok_items and not fail_items:
                            self._emit_log(
                                "INFO",
                                f"Sincronizzazione PC completata: {len(ok_items)} giochi scaricati su questo PC ({total_files} file).",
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
                            if run_backup_after:
                                # Aggiorna stato locale dei giochi appena scaricati prima di eseguire il backup
                                for e in self.entries:
                                    e_norm = (
                                        os.path.normcase(os.path.normpath(e.source_path))
                                        if e.source_path
                                        else ""
                                    )
                                    if e.entry_id in pulled_ids or (e_norm and e_norm in pulled_targets):
                                        e.sync_state = SyncState.IN_SYNC
                                if self.__dict__.get("_active_modal_overlay") is not None or self._cancel_event.is_set():
                                    self._restore_backup_button()
                                    self._set_busy(False, "Sincronizzazione completata — avvio backup rimandato.")
                                else:
                                    self._start_backup_worker(allow_when_busy_chain=True)
                            else:
                                self._restore_backup_button()
                                self._set_busy(False, "Sincronizzazione da backup completata.")
                                self.progress_bar.set(1.0)
                                self.percent_label.configure(text="100%")
                                self._show_result_banner(
                                    f"✓ Sincronizzazione completata: {len(ok_items)} salvataggi aggiornati su questo PC ({total_files} file verificati).",
                                    border_color="#22C55E",
                                )
                                self.start_scan()
                        elif not results_list:
                            self._restore_backup_button()
                            self._set_busy(False, "Sincronizzazione fallita: nessuna voce trovata nel backup Corrente.")
                            self._emit_log(
                                "ERROR",
                                "Sincronizzazione PC fallita: nessuna voce corrisponde nel manifest di Corrente.",
                            )
                            self._show_result_banner(
                                "Sincronizzazione fallita: nessuna voce trovata nel backup Corrente (backup successivo annullato per sicurezza).",
                                border_color="#EF4444",
                            )
                            self.start_scan()
                        else:
                            self._restore_backup_button()
                            self._set_busy(False, "Sincronizzazione completata con alcuni errori.")
                            err_preview = "; ".join(fail_items[0].errors[:2]) if fail_items[0].errors else "errore"
                            self._emit_log(
                                "ERROR",
                                f"Sincronizzazione PC parziale: {len(ok_items)} OK, {len(fail_items)} errori ({err_preview}).",
                            )
                            self._show_result_banner(
                                f"Sincronizzazione parziale: {len(ok_items)} OK, {len(fail_items)} errori ({err_preview})",
                                border_color="#EF4444",
                            )
                            self.start_scan()
                    elif kind == "BACKUP_DONE":
                        _, report = ev
                        latest_progress = None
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
                                text=f"⏱ Trascorso: {el_str}",
                                fg_color=("#DBEAFE", "#1E3A8A"),
                                text_color=("#1D4ED8", "#93C5FD"),
                            )
                    elif kind == "RESTORE_DONE":
                        if len(ev) >= 4:
                            _, res, orig_mode, fatal_err = ev[:4]
                        else:
                            _, res, orig_mode = ev
                            fatal_err = None
                        self._handle_restore_done(res, orig_mode, fatal_error=fatal_err)
                    elif kind == "TASK_ERROR":
                        _, err = ev
                        self._is_backup_running = False
                        self._is_sync_running = False
                        self._is_paused = False
                        self._pause_event.clear()
                        self._run_start_ts = 0.0
                        self._smoothed_rem_sec = None
                        self._set_busy(False, f"Errore: {err}")
                        self._restore_backup_button()
                        self._show_result_banner(f"Errore: {err}", border_color="#EF4444")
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
                        rem_str = "pochi istanti"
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
                        text=f"⏱ Trascorso: {elapsed_str} • Rimanente: {rem_str}",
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
                    f"Errore interno UI durante elaborazione eventi: {exc}",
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
                    self._set_busy(False, f"Errore interno UI: {exc}")
                except Exception:
                    pass
        finally:
            try:
                if self.winfo_exists():
                    self.after(55, self._poll_events)
            except Exception:
                pass

    def _handle_backup_done(self, report: BackupRunReport) -> None:
        self._is_backup_running = False
        self._is_paused = False
        self._pause_event.clear()
        self._set_busy(False, "Operazione completata.")
        self._restore_backup_button()
        if not report.cancelled and report.rotated and report.duration_seconds > 0.3 and self._run_estimated_total_sec > 0.3:
            ratio = report.duration_seconds / self._run_estimated_total_sec
            prev_factor = float(getattr(self, "_calibrated_speed_factor", 1.0))
            self._calibrated_speed_factor = max(0.45, min(2.2, (0.6 * ratio) + (0.4 * prev_factor)))
        self._run_start_ts = 0.0
        self._smoothed_rem_sec = None

        # Reconcile any cross-PC adopted entry_ids cleanly on the main thread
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
                        entry.entry_id = matched_res.entry_id

        current_manifest = load_manifest_if_exists(Path(self.config.destination_dir) / "Corrente")
        self._entries_by_id = {e.entry_id: e for e in self.entries}
        if current_manifest and report.rotated and not report.cancelled:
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
                if m:
                    entry.in_current_backup = True
                    entry.archived_zip_subpath = None
                    entry.legacy_parent_entry_id = None
                    entry.backup_file_count = _safe_int(m.get("verified_count"), 0, min_v=0)
                    entry.backup_uncompressed_bytes = _safe_int(m.get("uncompressed_bytes"), 0, min_v=0)
                    entry.backup_compressed_bytes = _safe_int(m.get("compressed_bytes"), 0, min_v=0)
                    entry.last_backup_timestamp = str(m.get("updated_at") or ts)
                    entry.backup_machine_id = str(m.get("machine_id") or cur_pc)
                    res_item = results_by_id.get(entry.entry_id)
                    if (
                        not report.cancelled
                        and entry.selected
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
            self.config_store.save(self.config, self.entries)
        elif report.cancelled or not report.rotated:
            # Reset transient per-row states so rows never stay stuck on RUNNING / OK when Corrente was not updated
            transient_states = (
                EntryStatus.RUNNING,
                EntryStatus.VERIFYING,
                EntryStatus.OK,
                EntryStatus.UNCHANGED,
                EntryStatus.PRESERVED,
            )
            for entry in self.entries:
                if entry.status in transient_states:
                    if not entry.exists and entry.in_current_backup:
                        entry.status = EntryStatus.ARCHIVED_ONLY
                        entry.status_detail = f"Solo in backup ({entry.backup_file_count or 0} file)"
                    elif entry.is_candidate and not entry.selected:
                        entry.status = EntryStatus.CANDIDATE
                        entry.status_detail = ""
                    else:
                        entry.status = EntryStatus.READY
                        entry.status_detail = ""

        self._render_rows(preserve_scroll=True)
        self._update_summary()
        self._refresh_sidebar_backup_status()

        if report.cancelled:
            self.progress_label.configure(
                text="Backup interrotto dall'utente — file temporanei rimossi, backup salvati intatti."
            )
            self.progress_bar.set(0.0)
            self.percent_label.configure(text="Interrotto")
            self.eta_pill.configure(
                text="⏹ Backup interrotto",
                fg_color=("#FEF3C7", "#451A03"),
                text_color=("#B45309", "#FCD34D"),
            )
            self._show_result_banner(
                "Backup interrotto in sicurezza: la cartella temporanea (_InCorso) è stata rimossa e i backup salvati (Corrente e Precedente) sono rimasti intatti.",
                border_color="#FBBF24",
            )
            return

        dur_str = self._format_duration_human(report.duration_seconds)
        if not report.rotated or report.global_errors:
            self.progress_bar.set(0.0)
            self.percent_label.configure(text="Errore")
            self.eta_pill.configure(
                text=f"⚠ Rotazione fallita ({dur_str})",
                fg_color=("#FEE2E2", "#450A0A"),
                text_color=("#DC2626", "#FCA5A5"),
            )
            err_preview = report.global_errors[0] if report.global_errors else "Rotazione Corrente non completata."
            banner_txt = f"⚠ Backup non applicato in Corrente: {err_preview}"
            self.progress_label.configure(text=banner_txt)
            self._emit_log("ERROR", banner_txt)
            self._show_result_banner(banner_txt, border_color="#EF4444")
            return

        self.progress_bar.set(1.0)
        self.percent_label.configure(text="100%")
        if report.error_count > 0:
            self.eta_pill.configure(
                text=f"⚠ Completato con {report.error_count} errori ({dur_str})",
                fg_color=("#FEE2E2", "#450A0A"),
                text_color=("#DC2626", "#FCA5A5"),
            )
        elif report.warning_count > 0:
            self.eta_pill.configure(
                text=f"⚠ Completato con {report.warning_count} avvisi ({dur_str})",
                fg_color=("#FEF3C7", "#422006"),
                text_color=("#D97706", "#FDE047"),
            )
        else:
            self.eta_pill.configure(
                text=f"✓ Completato in {dur_str} ({report.duration_seconds:.1f}s)",
                fg_color=("#DCFCE7", "#064E3B"),
                text_color=("#15803D", "#6EE7B7"),
            )
        banner_txt = (
            f"Backup & verifica completati in {report.duration_seconds:.1f}s — "
            f"{report.ok_count} nuovi/aggiornati • {report.unchanged_count} invariati/conservati • "
            f"{report.warning_count} avvisi • {report.error_count} errori • "
            f"{report.total_files_verified} file verificati SHA-256 ({format_bytes(report.total_compressed_bytes)})"
        )
        self.progress_label.configure(text=banner_txt)
        self._emit_log("INFO", banner_txt)

        if report.error_count > 0 or report.global_errors:
            self._show_result_banner(banner_txt + " — Controlla 'Log & Problemi' sotto.", border_color="#EF4444")
        elif report.warning_count > 0:
            self._show_result_banner(banner_txt + " — Alcuni file bloccati saltati (vedi Log).", border_color="#F59E0B")
        else:
            self._show_result_banner(banner_txt, border_color="#16A34A")

    def _handle_restore_done(self, res, orig_mode: bool, fatal_error: Optional[str] = None) -> None:
        self._restore_running = False
        self._restore_go_btn.configure(state="normal")
        dur_sec = max(0.1, time.monotonic() - self._restore_start_ts) if self._restore_start_ts > 0 else 0.1
        self._restore_start_ts = 0.0
        ok_n = sum(1 for r in res if r.success)
        err_n = len(res) - ok_n

        if fatal_error or (not res):
            err_msg = fatal_error or "Nessuna voce elaborata durante il ripristino."
            self._set_busy(False, f"Errore durante il ripristino: {err_msg}")
            self._restore_prog_bar.set(0.0)
            self._restore_percent_lbl.configure(text="Errore")
            self._restore_eta_pill.configure(
                text=f"⚠ Errore dopo {self._format_duration_human(dur_sec)}",
                fg_color=("#FEE2E2", "#450A0A"),
                text_color=("#DC2626", "#FCA5A5"),
            )
            self._restore_status_lbl.configure(
                text=f"Ripristino fallito: {err_msg}",
                text_color="#EF4444",
            )
            self._restore_report_box.configure(state="normal")
            self._restore_report_box.delete("1.0", "end")
            self._restore_report_box.insert("end", f"[ERRORE] {err_msg}\n")
            self._restore_report_box.configure(state="disabled")
            self._emit_log("ERROR", f"[Ripristino] {err_msg}")
            return

        self._set_busy(False, "Ripristino completato.")
        self._restore_prog_bar.set(1.0)
        self._restore_percent_lbl.configure(text="100%")
        self._restore_eta_pill.configure(
            text=f"{'✓' if err_n == 0 else '⚠'} Completato in {self._format_duration_human(dur_sec)}",
            fg_color=("#DCFCE7", "#064E3B") if err_n == 0 else ("#FEF3C7", "#422006"),
            text_color=("#15803D", "#6EE7B7") if err_n == 0 else ("#D97706", "#FDE047"),
        )
        self._restore_status_lbl.configure(
            text=f"Ripristino completato: {ok_n} OK, {err_n} errori.",
            text_color="#4ADE80" if err_n == 0 else "#FB923C",
        )
        self._restore_report_box.configure(state="normal")
        self._restore_report_box.delete("1.0", "end")
        for r in res:
            if r.success:
                line = f"[OK] {r.name}: {r.verified_files} file ripristinati e verificati -> {r.target_path}\n"
                self._emit_log("INFO", f"[Ripristino] {r.name}: OK ({r.verified_files} file verificati)")
            else:
                err_txt = "; ".join(r.errors)
                line = f"[ERRORE] {r.name}: {err_txt}\n"
                self._emit_log("ERROR", f"[Ripristino] {r.name}: {err_txt}")
            self._restore_report_box.insert("end", line)
        self._restore_report_box.configure(state="disabled")

        if orig_mode and ok_n > 0:
            self.after(250, self.start_scan)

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
            try:
                self.after_cancel(self._marquee_after_id)
            except Exception:
                pass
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
                    self._marquee_after_id = self.after(650, tick)

                self._marquee_after_id = self.after(750, reset_start)
                return

            fitted, _ = self._fit_text_to_px(sub, font_obj, max_w)
            try:
                self._table_canvas.itemconfigure(text_id, text=fitted)
            except Exception:
                return
            self._marquee_after_id = self.after(55, tick)

        self._marquee_after_id = self.after(220, tick)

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
                text="Nessun gioco corrisponde ai filtri o alla ricerca selezionata.",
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

        subtitle = f"{group.primary_source_type.display_label()}  •  {len(group.entries)} percorsi raggruppati"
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
        exp_x0_limit = (target_w - 14 - ROW_PILL_GROUP_W) - 10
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

        # Col 6: 202px Expand/Collapse Pill (aligned 1:1 with Apri + Info + Ignora)
        exp_x1 = target_w - 14
        exp_x0 = exp_x1 - ROW_PILL_GROUP_W
        exp_y0 = cy - ROW_PILL_H // 2
        exp_bg = "#2563EB" if is_exp else ("#283852" if is_dark else "#334155")
        exp_hov = "#1D4ED8" if is_exp else ("#354A6D" if is_dark else "#1E293B")
        exp_bdr = "#60A5FA" if is_exp else ("#4B648E" if is_dark else "#475569")
        exp_img_id, exp_txt_id, exp_bbox = self._register_canvas_pill(
            canvas,
            x0=exp_x0,
            y0=exp_y0,
            width=ROW_PILL_GROUP_W,
            height=ROW_PILL_H,
            text="Riduci ▾" if is_exp else f"Espandi ({len(group.entries)}) ▸",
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
                shown_name = f"Origine: {lbl}"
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

        tag_text = "Solo in Backup" if entry.status == EntryStatus.ARCHIVED_ONLY else (
            f"{entry.source_type.display_label()}  •  {entry.root_label}"
            if not is_child
            else f"{entry.source_type.display_label()}  •  voce espansa"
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
        act_x0_limit = (target_w - 14 - ROW_PILL_GROUP_W) - 10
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

        # Col 6: Exact 3 Action Pills (54 + 5 + 58 + 5 + 80 = 202px)
        pill_y0 = cy - ROW_PILL_H // 2
        del_x1 = target_w - 14
        del_x0 = del_x1 - ROW_PILL_W_DEL
        info_x1 = del_x0 - ROW_PILL_GAP
        info_x0 = info_x1 - ROW_PILL_W_INFO
        open_x1 = info_x0 - ROW_PILL_GAP
        open_x0 = open_x1 - ROW_PILL_W_OPEN

        open_img_id, open_txt_id, open_bbox = self._register_canvas_pill(
            canvas,
            x0=open_x0,
            y0=pill_y0,
            width=ROW_PILL_W_OPEN,
            height=ROW_PILL_H,
            text="Apri",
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
            width=ROW_PILL_W_INFO,
            height=ROW_PILL_H,
            text="Info ▴" if info_is_open else "Info",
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
            del_text = "Elimina"
            del_bg = "#B91C1C" if is_dark else "#DC2626"
            del_hov = "#DC2626" if is_dark else "#B91C1C"
            del_bdr = "#EF4444"
            del_fg = "#FFFFFF"
            del_cmd = lambda eid=entry.entry_id: self._delete_archived_entry(eid)
        elif entry.is_custom:
            del_text = "Rimuovi"
            del_bg = "#B91C1C" if is_dark else "#DC2626"
            del_hov = "#DC2626" if is_dark else "#B91C1C"
            del_bdr = "#EF4444"
            del_fg = "#FFFFFF"
            del_cmd = lambda eid=entry.entry_id: self._remove_custom_entry(eid)
        else:
            del_text = "Ignora"
            del_bg = "#3F4F66" if is_dark else "#64748B"
            del_hov = "#526580" if is_dark else "#475569"
            del_bdr = "#64748B" if is_dark else "#94A3B8"
            del_fg = "#E2E8F0" if is_dark else "#FFFFFF"
            del_cmd = lambda eid=entry.entry_id: self._ignore_entry(eid)

        del_img_id, del_txt_id, del_bbox = self._register_canvas_pill(
            canvas,
            x0=del_x0,
            y0=pill_y0,
            width=ROW_PILL_W_DEL,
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
        with 'Copia' (58px) and 'Chiudi ✕' (80px) aligned 1:1 to the exact horizontal X
        coordinates of 'Info' (58px) and 'Ignora' (80px) of the row directly above!
        """
        is_dark = self._is_dark_mode()
        outer_bg = "#162032" if is_dark else "#FFFFFF"
        panel_bg = "#0E1729" if is_dark else "#EFF6FF"
        panel_bg_rgb = hex_to_rgb(panel_bg)
        panel_border = "#38BDF8" if is_dark else "#0284C7"
        title_fg = "#38BDF8" if is_dark else "#0369A1"
        body_fg = "#CBD5E1" if is_dark else "#1E293B"

        lines = [
            f"Percorso completo:  {entry.source_path}",
            (
                f"Presente su PC: {'Sì' if entry.exists else 'No'}   •   "
                f"Dimensione locale: {format_bytes(entry.size_bytes)} ({entry.file_count or 0} file)   •   "
                f"Stato: {entry.status.value}"
            ),
        ]
        if entry.status_detail:
            lines.append(f"Dettaglio stato:  {entry.status_detail}")
        if entry.in_current_backup:
            src_pc = f" (da {entry.backup_machine_id})" if entry.backup_machine_id else ""
            lines.append(
                f"Backup in Corrente{src_pc}:  {entry.backup_file_count or 0} file • "
                f"zip {format_bytes(entry.backup_compressed_bytes)} • aggiornato {entry.last_backup_timestamp or '—'}"
            )
        if entry.notes:
            lines.append(f"Note:  {entry.notes}")
        if entry.warnings:
            lines.append("Avvisi:  " + " | ".join(entry.warnings[:4]))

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

        # Exact same X coordinates as Info (58px) and Ignora/Rimuovi/Elimina (80px) in the row above:
        del_x1 = target_w - 14
        del_x0 = del_x1 - ROW_PILL_W_DEL
        info_x1 = del_x0 - ROW_PILL_GAP
        info_x0 = info_x1 - ROW_PILL_W_INFO
        hdr_btn_y0 = y0 + 8

        title_x = card_x + 14
        title_max_w = max(120, info_x0 - title_x - 12)
        raw_title = f"Dettagli — {entry.name} ({entry.source_type.display_label()} • {entry.root_label})"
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
                    canvas.itemconfigure(copy_state["txt_id"], text="Copiato", fill="#4ADE80")
            except Exception:
                pass

        _, copy_txt_id, copy_bbox = self._register_canvas_pill(
            canvas,
            x0=info_x0,
            y0=hdr_btn_y0,
            width=ROW_PILL_W_INFO,
            height=ROW_PILL_H,
            text="Copia",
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
            width=ROW_PILL_W_DEL,
            height=ROW_PILL_H,
            text="Chiudi ✕",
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
        """Fit status text to Column 5 using bold _hdr_font so it never overlaps Column 6 action buttons."""
        st_max_px = max(40, self._col_status_w - 20)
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
                e.status_detail = "Confermato dall'utente"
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
        self.config_store.save(self.config, self.entries)
        self._update_summary()

    def _on_quick_group_toggle(self) -> None:
        self.config.group_entries = self.group_toggle_var.get()
        self.config_store.save(self.config)
        self._render_rows()

    def _update_entry_and_group_in_place(self, entry: SaveEntry) -> None:
        is_dark = self._is_dark_mode()
        rw = self._row_widgets.get(entry.entry_id)
        if rw is not None:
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
                ic_photo = self.icon_manager.get_tk_icon(entry.name, entry.source_type, entry.appid, is_dark=is_dark)
                self._canvas_img_refs.append(ic_photo)
                self._table_canvas.itemconfigure(rw.icon_id, image=ic_photo)

        for gw in self._group_widgets.values():
            if any(e.entry_id == entry.entry_id for e in gw.group.entries):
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
                if rw.appid == key_or_appid or e.name == key_or_appid or key_or_appid in e.name:
                    ic_photo = self.icon_manager.get_tk_icon(e.name, e.source_type, e.appid, is_dark=is_dark)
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
            entry.status_detail = "Confermato dall'utente"
        rw = self._row_widgets.get(entry_id)
        if rw is not None:
            cb_photo = self.icon_manager.get_checkbox_photo(
                selected, disabled=False, is_dark=is_dark, outer_bg=rw.row_bg_rgb
            )
            self._canvas_img_refs.append(cb_photo)
            self._table_canvas.itemconfigure(rw.cb_id, image=cb_photo)
        self._update_entry_and_group_in_place(entry)
        self.config_store.save(self.config, self.entries)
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
        self.config_store.save(self.config, self.entries)
        self._update_summary()

    def _ignore_entry(self, entry_id: str) -> None:
        if self._is_busy:
            return
        entry = self._entries_by_id.get(entry_id)
        if entry is None:
            return
        if entry.in_current_backup:
            if not self._ask_in_app_confirm(
                title="Nascondi voce già presente nel backup",
                message=(
                    f"'{entry.name}' ha già un archivio salvato in Corrente.\n\n"
                    "Vuoi nasconderla dalle scansioni future? L'archivio esistente nel backup non verrà cancellato."
                ),
                confirm_text="Nascondi dalla lista",
                cancel_text="Annulla",
                accent_color="#F59E0B",
                icon_char="👁",
            ):
                return
        if self._open_info_entry_id == entry_id:
            self._open_info_entry_id = None
        entry.ignored = True
        entry.selected = False
        self.config.entries[entry.entry_id] = entry.to_config_dict()
        self.entries = [e for e in self.entries if e.entry_id != entry_id]
        self._entries_by_id.pop(entry_id, None)
        self.config_store.save(self.config, self.entries)
        self._render_rows(preserve_scroll=True)
        self._update_summary()

    def _purge_config_entry_by_id_or_path(self, entry_id: str, source_path: str) -> None:
        self.config.entries.pop(entry_id, None)
        canon_k = canonical_portable_key(source_path) if source_path else ""
        if canon_k:
            stale = [
                cid
                for cid, cd in self.config.entries.items()
                if isinstance(cd, dict) and canonical_portable_key(str(cd.get("source_path", ""))) == canon_k
            ]
            for cid in stale:
                self.config.entries.pop(cid, None)

    def _remove_custom_entry(self, entry_id: str) -> None:
        if self._is_busy:
            return
        entry = self._entries_by_id.get(entry_id)
        if entry is None:
            return
        keep_zip_hidden = False
        if entry.in_current_backup:
            choice = self._show_in_app_modal(
                title="Rimuovi percorso personalizzato",
                message=(
                    f"'{entry.name}' ha già un archivio salvato in Corrente.\n\n"
                    "Vuoi rimuoverlo solo dalla lista oppure eliminare anche il file ZIP da Corrente?"
                ),
                buttons=[
                    ("cancel", "Annulla", "#334155", "#475569"),
                    ("list_only", "Solo dalla lista (Mantieni ZIP)", "#0284C7", "#0369A1"),
                    ("delete_zip", "Rimuovi ed elimina ZIP", "#DC2626", "#B91C1C"),
                ],
                accent_color="#EF4444",
                icon_char="🗑",
            )
            if choice in (None, "cancel"):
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
        self.config_store.save(self.config, self.entries)
        self._render_rows(preserve_scroll=True)
        self._update_summary()

    def _delete_archived_entry(self, entry_id: str) -> None:
        if self._is_busy:
            return
        entry = self._entries_by_id.get(entry_id)
        if entry is None:
            return
        if not self._ask_in_app_confirm(
            title="Elimina salvataggio dal backup Corrente",
            message=(
                f"Vuoi eliminare definitivamente l'archivio di '{entry.name}' dal backup Corrente?\n\n"
                "Nota: eventuali copie presenti in Precedente_1 / Precedente_2 resteranno disponibili fino alle prossime rotazioni."
            ),
            confirm_text="Elimina da Corrente",
            cancel_text="Annulla",
            danger=True,
            icon_char="🗑",
        ):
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
        self.config_store.save(self.config, self.entries)
        self._render_rows(preserve_scroll=True)
        self._update_summary()
        self._refresh_sidebar_backup_status()
        self._emit_log("INFO", f"Eliminato da Corrente: {entry.name}")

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
            self.after(15, lambda t=cy0, b=cy1: self._ensure_y_range_visible(t, b))

    def _show_result_banner(self, text: str, border_color: str = "#16A34A") -> None:
        self.result_banner.configure(border_color=border_color)
        self.result_banner_lbl.configure(text=text)
        self.result_banner.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 6))

    def _validate_destination_dir(self, raw_dest: str) -> Tuple[bool, str]:
        cleaned = (raw_dest or "").strip()
        if not cleaned:
            return False, "Seleziona una cartella di destinazione valida."
        p = Path(os.path.normpath(cleaned))
        if not p.is_absolute():
            return False, "La cartella di destinazione deve essere un percorso assoluto completo."
        if self._is_system_drive_root(p):
            return False, "Non puoi usare la radice dell'unità di sistema come cartella backup."
        for e in self.entries:
            if e.exists and e.source_path and _paths_overlap(p, Path(e.source_path)):
                return (
                    False,
                    f"La cartella backup si sovrappone ai salvataggi di '{e.name}' (rischio backup ricorsivo).",
                )
        return True, ""

    def _choose_destination(self) -> None:
        if self._is_busy:
            return
        chosen = filedialog.askdirectory(title="Seleziona cartella backup", initialdir=self.config.destination_dir)
        if not chosen or self._is_busy:
            return
        norm_dest = os.path.normpath(chosen)
        ok_dest, dest_err = self._validate_destination_dir(norm_dest)
        if not ok_dest:
            self._show_result_banner(f"⚠ {dest_err}", border_color="#EF4444")
            return
        self.config.destination_dir = norm_dest
        self.dest_var.set(self.config.destination_dir)
        self.config_store.save(self.config, self.entries)
        self._refresh_sidebar_backup_status()
        self.start_scan()

    def _open_destination_folder(self) -> None:
        p = Path(self.config.destination_dir)
        try:
            p.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._show_result_banner(f"Impossibile aprire o creare la cartella di destinazione: {exc}", border_color="#EF4444")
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
            if inspect_disk:
                tot_b, fcnt, latest_mt, _, _ = _inspect_local_dir(src_p)
                entry.size_bytes = tot_b
                entry.file_count = fcnt
                entry.local_latest_mtime_ns = latest_mt if latest_mt > 0 else None
            else:
                tot_b = entry.size_bytes or 0
                fcnt = entry.file_count or 0
                latest_mt = entry.local_latest_mtime_ns or 0
            self.config.sync_baselines[entry.entry_id] = build_sync_baseline_entry(
                m, latest_mt, fcnt, tot_b
            )
            mid = str(m.get("entry_id", ""))
            if mid and mid != entry.entry_id:
                self.config.sync_baselines[mid] = dict(self.config.sync_baselines[entry.entry_id])
            changed = True
        if changed:
            self.config_store.save(self.config, self.entries)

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
                self._emit_log("WARNING", f"[{e.name}] Impossibile duplicare mondo locale: {exc}")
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
                    status_detail=f"{c_files} file ({format_bytes(c_bytes)})",
                )
                self.entries.append(clone_entry)
                self._entries_by_id[clone_id] = clone_entry
            cloned_count += 1
            self._emit_log(
                "INFO",
                f"[{e.name}] Mondo locale duplicato in '{clone_dir.name}' prima dello scaricamento.",
            )
        return cloned_count, failed_ids

    def _resolve_conflicts_modal(
        self, conflicts: List[SaveEntry]
    ) -> Tuple[List[SaveEntry], bool, bool]:
        """Ask user how to resolve two-sided Multi-PC conflicts without silent overwrites.

        Returns (entries_to_pull, run_backup_after_clone, should_continue).
        """
        has_mc = any(is_minecraft_world_path(e.source_path) for e in conflicts if e.source_path)
        detail_lines: List[str] = []
        for e in sorted(conflicts, key=lambda x: x.name.lower()):
            mc_tag = " [Mondo Minecraft]" if is_minecraft_world_path(e.source_path) else ""
            detail_lines.append(
                f"⚠ {e.name}{mc_tag}  (Locale vs {e.backup_machine_id or 'altro PC'}: {e.last_backup_timestamp or 'backup'})"
            )

        buttons: List[Tuple[str, str, str, str]] = []
        if has_mc:
            buttons.append(
                (
                    "clone_mc_and_pull",
                    "Tieni entrambi i mondi (Duplica locale + ⬇ Scarica)",
                    "#059669",
                    "#047857",
                )
            )
        buttons.extend(
            [
                ("pull_overwrite", "Scarica da backup (⬇, salva copia .pre_restore)", "#2563EB", "#1D4ED8"),
                ("push_overwrite", "Tieni locale e sovrascrivi backup (⬆)", "#DC2626", "#B91C1C"),
                ("skip_conflicts", "Salta voci in conflitto", "#0284C7", "#0369A1"),
                ("cancel", "Annulla", "#334155", "#475569"),
            ]
        )

        extra_note = (
            "\n\nPer i mondi Minecraft puoi scegliere 'Tieni entrambi i mondi' per duplicare "
            "automaticamente il mondo locale con un nuovo nome prima di scaricare quello del backup."
            if has_mc
            else ""
        )
        choice = self._show_in_app_modal(
            title="Conflitti Multi-PC rilevati ⚠",
            message=(
                f"Attenzione: {len(conflicts)} salvataggi sono stati modificati SIA su questo PC "
                "che nel backup 'Corrente' dell'altro PC dopo l'ultimo allineamento."
                f"{extra_note}\n\nCome vuoi risolvere questi conflitti?"
            ),
            buttons=buttons,
            accent_color="#F59E0B",
            icon_char="⚠",
            detail_lines=detail_lines,
        )
        if choice in (None, "cancel"):
            return [], False, False
        if choice == "clone_mc_and_pull" and has_mc:
            mc_conflicts = [c for c in conflicts if c.source_path and is_minecraft_world_path(c.source_path)]
            non_mc_conflicts = [c for c in conflicts if c not in mc_conflicts]
            cloned, failed_clone_ids = self._clone_conflicted_minecraft_worlds(mc_conflicts)
            safe_mc_pulls = [c for c in mc_conflicts if c.entry_id not in failed_clone_ids]
            if failed_clone_ids:
                for c in mc_conflicts:
                    if c.entry_id in failed_clone_ids:
                        c.selected = False
                self._show_result_banner(
                    f"⚠ Duplicazione fallita per {len(failed_clone_ids)} mondi Minecraft: esclusi sia dallo scaricamento che dal backup per evitare sovrascritture.",
                    border_color="#EF4444",
                )
            self._render_rows(preserve_scroll=True)
            self._update_summary()

            non_mc_pulls: List[SaveEntry] = []
            non_mc_ok = True
            if non_mc_conflicts:
                # Never silently overwrite non-Minecraft conflicts when the user chose to duplicate Minecraft worlds:
                # explicitly ask how to resolve the remaining non-Minecraft conflicts.
                non_mc_pulls, _, non_mc_ok = self._resolve_conflicts_modal(non_mc_conflicts)
                if not non_mc_ok:
                    return [], False, False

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
            self._show_result_banner(
                "Nessun backup trovato in 'Corrente'. Esegui prima un backup da questo o da un altro PC.",
                border_color="#FBBF24",
            )
            return

        conflicts = [e for e in self.entries if e.sync_state == SyncState.CONFLICT]
        to_pull = [e for e in self.entries if e.sync_state == SyncState.BACKUP_NEWER]
        to_push = [
            e for e in self.entries
            if e.selected and e.exists and e.sync_state in (SyncState.LOCAL_NEWER, SyncState.LOCAL_ONLY)
        ]
        in_sync = [e for e in self.entries if e.sync_state == SyncState.IN_SYNC]
        backup_only = [e for e in self.entries if e.status == EntryStatus.ARCHIVED_ONLY]

        manifest_pc = str(manifest.get("machine_id", "")).strip() or "Altro PC"
        current_pc = get_machine_id()

        lines: List[str] = [
            f"PC attuale: {current_pc}   •   Ultimo backup in Corrente: {manifest_pc} ({manifest.get('timestamp', '—')})",
            "",
        ]
        if conflicts:
            lines.append(
                f"• ⚠ Conflitti (modificati su entrambi i PC):  {len(conflicts)} percorsi"
            )
        lines.extend(
            [
                f"• ⬇ Da scaricare su questo PC (più recenti nel backup):  {len(to_pull)} percorsi",
                f"• ⬆ Da salvare nel backup (più recenti o nuovi su questo PC):  {len(to_push)} percorsi",
                f"• ✓ Già allineati e identici tra PC e backup:  {len(in_sync)} percorsi",
                f"• 📦 Solo in backup (giochi/mondi di altri PC):  {len(backup_only)} percorsi",
                "   (I giochi e i mondi di altri PC vengono sempre preservati automaticamente in Corrente)",
            ]
        )

        detail_lines: List[str] = []
        if conflicts:
            detail_lines.append(f"— Conflitti da risolvere ({len(conflicts)}) —")
            for e in sorted(conflicts, key=lambda x: x.name.lower()):
                pc_lbl = e.backup_machine_id or manifest_pc
                detail_lines.append(f"⚠ {e.name}  (locale vs {pc_lbl})")
        if to_pull:
            detail_lines.append(f"— Da scaricare su questo PC ({len(to_pull)}) —")
            for e in sorted(to_pull, key=lambda x: x.name.lower()):
                pc_lbl = e.backup_machine_id or manifest_pc
                detail_lines.append(f"⬇ {e.name}  (da {pc_lbl})")
        if to_push:
            detail_lines.append(f"— Da caricare nel backup ({len(to_push)}) —")
            for e in sorted(to_push, key=lambda x: x.name.lower()):
                detail_lines.append(f"⬆ {e.name}  ({format_bytes(e.size_bytes)})")
        if backup_only:
            detail_lines.append(f"— Solo in backup / altri PC ({len(backup_only)}) —")
            for e in sorted(backup_only, key=lambda x: x.name.lower()):
                pc_lbl = e.backup_machine_id or manifest_pc
                detail_lines.append(f"📦 {e.name}  (da {pc_lbl})")
        if in_sync:
            detail_lines.append(f"— Già sincronizzati ({len(in_sync)}) —")
            for e in sorted(in_sync, key=lambda x: x.name.lower()):
                detail_lines.append(f"✓ {e.name}")

        if not conflicts and not to_pull and not to_push:
            lines.append(
                "\nTutti i salvataggi dei giochi installati su questo PC sono già sincronizzati con il backup Corrente."
            )

        buttons: List[Tuple[str, str, str, str]] = [("close", "Chiudi", "#334155", "#475569")]
        if conflicts:
            buttons.append((
                "resolve_conflicts",
                f"Risolvi conflitti e sincronizza ({len(conflicts)} ⚠)",
                "#D97706",
                "#B45309",
            ))
        if to_pull and to_push:
            buttons.append((
                "sync_both",
                f"Sincronizza tutto ({len(to_pull)} ⬇ + {len(to_push)} ⬆)",
                "#4F46E5",
                "#4338CA",
            ))
        if to_pull:
            buttons.append((
                "pull_only",
                f"Solo scarica ({len(to_pull)} ⬇)",
                "#2563EB",
                "#1D4ED8",
            ))
        if to_push and not to_pull and not conflicts:
            buttons.append((
                "push_only",
                f"Aggiorna backup ({len(to_push)} ⬆)",
                "#16A34A",
                "#15803D",
            ))
        if backup_only:
            buttons.append((
                "pull_archived",
                f"Estrai 'Solo in backup' ({len(backup_only)})",
                "#0284C7",
                "#0369A1",
            ))

        choice = self._show_in_app_modal(
            title="Sincronizzazione Salvataggi Multi-PC ⇄",
            message="\n".join(lines),
            buttons=buttons,
            accent_color="#F59E0B" if conflicts else "#4F46E5",
            icon_char="⚠" if conflicts else "⇄",
            detail_lines=detail_lines or None,
        )
        if choice in (None, "close") or self._is_busy:
            return

        self.__dict__.setdefault("_pending_push_override_ids", set()).clear()
        extra_pulls: List[SaveEntry] = []
        force_backup_after = False
        if conflicts and choice in ("resolve_conflicts", "sync_both"):
            extra_pulls, cloned_mc, ok_res = self._resolve_conflicts_modal(conflicts)
            if not ok_res or self._is_busy:
                self.__dict__.setdefault("_pending_push_override_ids", set()).clear()
                return
            force_backup_after = cloned_mc

        if choice == "resolve_conflicts":
            combined_pull = list(to_pull) + [e for e in extra_pulls if e not in to_pull]
            should_push = force_backup_after or bool(to_push) or any(c.selected and c not in extra_pulls for c in conflicts)
            if combined_pull:
                self._execute_multi_pc_sync(pull_entries=combined_pull, run_backup_after=should_push)
            elif should_push:
                self._start_backup_worker()
        elif choice == "sync_both":
            combined_pull = list(to_pull) + [e for e in extra_pulls if e not in to_pull]
            self._execute_multi_pc_sync(pull_entries=combined_pull, run_backup_after=True)
        elif choice == "pull_only":
            combined_pull = list(to_pull) + [e for e in extra_pulls if e not in to_pull]
            self._execute_multi_pc_sync(pull_entries=combined_pull, run_backup_after=force_backup_after)
        elif choice == "push_only":
            self._start_backup_worker()
        elif choice == "pull_archived":
            self._execute_multi_pc_sync(pull_entries=list(backup_only), run_backup_after=False)

    def _execute_multi_pc_sync(
        self,
        pull_entries: List[SaveEntry],
        run_backup_after: bool = False,
    ) -> None:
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

        self._set_busy(True, f"Sincronizzazione: estrazione e verifica di {len(pull_entries)} salvataggi dal backup...")
        if hasattr(self, "mid_btns"):
            self.mid_btns.grid_remove()
        self.backup_btn.grid_remove()
        self.pause_btn.configure(
            text="Pausa ⏸",
            fg_color="#F59E0B",
            hover_color="#D97706",
            state="normal",
        )
        self.cancel_btn.configure(
            text="Annulla ✕",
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
            text=f"⏱ Trascorso: 0s • Rimanente: ~{est_str}",
            fg_color=("#DBEAFE", "#1E3A8A"),
            text_color=("#1D4ED8", "#93C5FD"),
        )
        self._emit_log(
            "INFO",
            f"Avvio sincronizzazione PC (estrazione + verifica SHA-256) per {len(pull_entries)} voci.",
        )

        dest_root = Path(self.config.destination_dir)
        lib_roots = list(self.config.game_library_roots)

        def worker() -> None:
            try:
                res = sync_pull_entries_from_current(
                    dest_root,
                    pull_entries,
                    create_safety_backup=True,
                    game_library_roots=lib_roots,
                    cancel_event=self._cancel_event,
                    pause_event=self._pause_event,
                    on_progress=lambda f, txt: self._event_queue.put(("PROGRESS", f, txt)),
                )
                self._event_queue.put(("SYNC_PULL_DONE", res, run_backup_after))
            except Exception as exc:
                self._emit_log("ERROR", f"Errore imprevisto durante la sincronizzazione: {exc}")
                self._event_queue.put(("TASK_ERROR", str(exc)))

        self._worker_thread = threading.Thread(target=worker, daemon=True)
        self._worker_thread.start()

    def _restore_backup_button(self) -> None:
        self.pause_btn.grid_remove()
        self.cancel_btn.grid_remove()
        if hasattr(self, "mid_btns"):
            self.mid_btns.grid(row=0, column=2, padx=(0, 6), pady=(10, 4), sticky="e")
        self.backup_btn.configure(
            text="Avvia Backup e Verifica",
            fg_color=BTN_PRIMARY_BG,
            hover_color=BTN_PRIMARY_HOVER,
            state="normal",
        )
        self.backup_btn.grid(row=0, column=3, columnspan=2, padx=(0, 14), pady=(10, 6), sticky="e")

    def _refresh_sidebar_backup_status(self) -> None:
        cur = Path(self.config.destination_dir) / "Corrente"
        manifest = load_manifest_if_exists(cur)
        pc = get_machine_id()
        if not manifest:
            self.header_backup_lbl.configure(
                text=f"●  Corrente: nessun backup  •  PC: {pc}",
                text_color=TEXT_MUTED,
            )
        else:
            raw_m_entries = manifest.get("entries")
            cnt = len(raw_m_entries) if isinstance(raw_m_entries, list) else 0
            ts = str(manifest.get("timestamp", ""))
            ts_short = ts.split(" ")[0] if " " in ts else ts
            m_pc = str(manifest.get("machine_id", "")).strip()
            pc_info = f"da {m_pc} • PC: {pc}" if (m_pc and m_pc.lower() != pc.lower()) else f"PC: {pc}"
            self.header_backup_lbl.configure(
                text=f"●  Corrente: {cnt} giochi ({ts_short})  •  {pc_info}",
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
            sync_part = f" • ⚠ {len(conflicts)} conflitti • ⬇ {len(to_pull)} da scaricare"
        elif conflicts:
            sync_part = f" • ⚠ {len(conflicts)} conflitti"
        elif to_pull:
            sync_part = f" • ⬇ {len(to_pull)} da scaricare"
        elif to_push:
            sync_part = f" • ⬆ {len(to_push)} da aggiornare"
        self.summary_label.configure(
            text=(
                f"{group_count} giochi ({len(self.entries)} percorsi) • "
                f"{len(selected)} selezionati ({format_bytes(total_sel_bytes)}) • "
                f"{len(archived)} solo in backup{sync_part} • {len(problems)} avvisi"
            )
        )
        if hasattr(self, "sync_btn"):
            if conflicts:
                lbl = f"Sincronizza PC ({len(conflicts)} ⚠)" if not to_pull else f"Sync ({len(to_pull)}⬇ {len(conflicts)}⚠)"
                self.sync_btn.configure(
                    text=lbl,
                    fg_color=("#D97706", "#B45309"),
                    hover_color=("#B45309", "#92400E"),
                    text_color="#FFFFFF",
                )
            elif to_pull:
                self.sync_btn.configure(
                    text=f"Sincronizza PC ({len(to_pull)} ⬇)",
                    fg_color=("#4F46E5", "#4338CA"),
                    hover_color=("#4338CA", "#3730A3"),
                    text_color="#FFFFFF",
                )
            else:
                self.sync_btn.configure(
                    text="Sincronizza PC ⇄",
                    fg_color=("#E0E7FF", "#1E1B4B"),
                    hover_color=("#C7D2FE", "#312E81"),
                    text_color=("#3730A3", "#C7D2FE"),
                )
        if not self._is_backup_running and not self._is_sync_running:
            est_sec = self._estimate_pre_backup_seconds()
            if est_sec <= 0.0:
                self.eta_pill.configure(
                    text="⏱ Tempo stimato: 0s (nessun gioco selezionato)",
                    fg_color=("#E2E8F0", "#1E293B"),
                    text_color=("#475569", "#94A3B8"),
                )
            else:
                mode_low = str(self.config.compression_mode).strip().lower()
                mode_short = "LZMA" if (mode_low in ("lzma", "max") or mode_low.startswith("max")) else "ZIP"
                self.eta_pill.configure(
                    text=f"⏱ Tempo stimato ({mode_short}): ~{self._format_duration_human(est_sec)}",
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
        if cnt > 0:
            self._log_toggle_btn.configure(
                text=f"Log & Problemi ({cnt}) {arrow}",
                fg_color=("#FEF3C7", "#422006"),
                hover_color=("#FDE68A", "#713F12"),
                border_color=("#D97706", "#F59E0B"),
                text_color=("#92400E", "#FDE047"),
            )
        else:
            self._log_toggle_btn.configure(
                text=f"Log & Problemi (0) {arrow}",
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
        self.log_title_label.configure(text=f"Log & Problemi ({self._problem_count} avvisi/errori)")
        self._update_log_toggle_button()
        if self.log_filter_var.get() == "Solo Avvisi/Errori" and level not in ("WARN", "WARNING", "ERROR"):
            return
        self.log_textbox.configure(state="normal")
        self.log_textbox.insert("end", f"[{ts}] [{level}] {message}\n")
        self.log_textbox.see("end")
        self.log_textbox.configure(state="disabled")

    def _refresh_log_box(self) -> None:
        only_probs = self.log_filter_var.get() == "Solo Avvisi/Errori"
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
        self.log_title_label.configure(text="Log & Problemi (0 avvisi/errori)")
        self._update_log_toggle_button()
        self._refresh_log_box()

    def _schedule_filter_refresh(self) -> None:
        if self._search_after_id is not None:
            self.after_cancel(self._search_after_id)
        self._search_after_id = self.after(180, self._render_rows)

    @staticmethod
    def _format_entry_size(entry: SaveEntry) -> str:
        if entry.status == EntryStatus.ARCHIVED_ONLY:
            return f"Zip: {format_bytes(entry.backup_compressed_bytes)}"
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
            return f"Zip: {format_bytes(sum(arch_sizes))}"
        return "..."

    @staticmethod
    def _format_group_status(group: GameGroup) -> tuple[str, tuple[str, str]]:
        statuses = [e.status for e in group.entries]
        if any(s in (EntryStatus.ERROR, EntryStatus.INACCESSIBLE, EntryStatus.MISSING) for s in statuses):
            return "Problemi in alcuni percorsi", STATUS_COLORS[EntryStatus.ERROR]
        if any(s == EntryStatus.RUNNING for s in statuses):
            return "Backup in corso...", STATUS_COLORS[EntryStatus.RUNNING]
        if any(s == EntryStatus.VERIFYING for s in statuses):
            return "Verifica SHA-256...", STATUS_COLORS[EntryStatus.VERIFYING]
        conflict_cnt = sum(1 for e in group.entries if e.sync_state == SyncState.CONFLICT)
        if conflict_cnt:
            return f"⚠ Conflitto Multi-PC ({conflict_cnt})", STATUS_COLORS[EntryStatus.WARNING]
        if any(s == EntryStatus.HEAVY for s in statuses):
            return "Avviso: cartella pesante", STATUS_COLORS[EntryStatus.HEAVY]
        if any(s == EntryStatus.WARNING for s in statuses):
            return "Completato con avvisi", STATUS_COLORS[EntryStatus.WARNING]
        if all(s in (EntryStatus.OK, EntryStatus.UNCHANGED, EntryStatus.PRESERVED) for s in statuses):
            return f"Verificato OK ({len(group.entries)}/{len(group.entries)})", STATUS_COLORS[EntryStatus.OK]
        if all(s == EntryStatus.ARCHIVED_ONLY for s in statuses):
            return f"Solo in backup ({len(group.entries)})", STATUS_COLORS[EntryStatus.ARCHIVED_ONLY]
        pull_cnt = sum(1 for e in group.entries if e.sync_state == SyncState.BACKUP_NEWER)
        if pull_cnt:
            return f"⬇ {pull_cnt} da scaricare", STATUS_COLORS[EntryStatus.READY]
        sel_cnt = sum(1 for e in group.entries if e.selected)
        return f"{sel_cnt}/{len(group.entries)} selezionati", STATUS_COLORS[EntryStatus.READY]

    @staticmethod
    def _format_status_text(entry: SaveEntry) -> str:
        if entry.status_detail:
            return entry.status_detail
        return entry.status.value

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
                "Ripristino in corso",
                "È in corso un ripristino salvataggi.\n\n"
                "Chiudere ora interromperà l'estrazione (i file già verificati resteranno al loro posto).\n"
                "Vuoi davvero chiudere l'applicazione?",
                confirm_text="Interrompi e chiudi",
                cancel_text="Continua ripristino",
                danger=True,
                icon_char="⚠",
            ):
                return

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
        try:
            self.config_store.save(self.config, self.entries)
        except Exception:
            pass
        self.destroy()
