"""Entry point for GameSaveVault with windowless startup and automatic dependency installation."""

from __future__ import annotations

import importlib
import os
import site
import subprocess
import sys
import threading
from pathlib import Path
from typing import List, Tuple

sys.dont_write_bytecode = True


def _hide_console_if_standalone() -> None:
    """Hide the Windows console window if app.py was launched directly via python.exe."""
    if sys.platform != "win32" or os.environ.get("GAMESAVE_KEEP_CONSOLE"):
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        hwnd = kernel32.GetConsoleWindow()
        if not hwnd:
            return
        proc_list = (ctypes.c_ulong * 4)()
        count = kernel32.GetConsoleProcessList(proc_list, 4)
        # If only python.exe (or cmd/conhost + python) is attached, hide the console window
        if count <= 2:
            user32.ShowWindow(hwnd, 0)  # SW_HIDE = 0
    except Exception:
        pass


_hide_console_if_standalone()

REQUIRED_PACKAGES: List[Tuple[str, str]] = [
    ("customtkinter", "customtkinter>=5.2.0,<6.0"),
    ("PIL", "Pillow>=10.0.0"),
]


def _install_package(pip_spec: str) -> Tuple[bool, str]:
    """Attempt to install pip_spec via pip without opening a console window."""
    no_win_flag = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0

    def run_pip(args: List[str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "pip", *args],
            capture_output=True,
            text=True,
            creationflags=no_win_flag,
        )

    # Ensure pip exists
    pip_check = run_pip(["--version"])
    if pip_check.returncode != 0:
        subprocess.run(
            [sys.executable, "-m", "ensurepip", "--upgrade"],
            capture_output=True,
            text=True,
            creationflags=no_win_flag,
        )

    res = run_pip(["install", "--upgrade", pip_spec])
    if res.returncode == 0:
        return True, ""

    # Retry with --user in case global site-packages isn't writable
    res_user = run_pip(["install", "--user", "--upgrade", pip_spec])
    if res_user.returncode == 0:
        user_site = site.getusersitepackages()
        if user_site and user_site not in sys.path:
            sys.path.append(user_site)
        return True, ""

    err_detail = (res_user.stderr or res.stderr or res_user.stdout or "Errore sconosciuto").strip()
    return False, err_detail


def ensure_dependencies() -> bool:
    """Verify required libraries exist, auto-installing any missing ones."""
    missing: List[Tuple[str, str]] = []
    for mod_name, pip_spec in REQUIRED_PACKAGES:
        try:
            importlib.import_module(mod_name)
        except ImportError:
            missing.append((mod_name, pip_spec))

    if not missing:
        return True

    print("Librerie mancanti rilevate:", ", ".join(m[0] for m in missing))
    errors: List[str] = []

    # Show a lightweight tkinter splash window while installing (useful if run with pythonw)
    splash_root = None
    worker_thread: threading.Thread | None = None
    try:
        import tkinter as tk
        from tkinter import messagebox, ttk

        splash_root = tk.Tk()
        splash_root.title("GameSaveVault - Primo avvio")
        splash_root.geometry("420x120")
        splash_root.resizable(False, False)
        tk.Label(
            splash_root,
            text="Installazione automatica librerie mancanti in corso...\n("
            + ", ".join(m[0] for m in missing)
            + ")",
            pady=14,
        ).pack()
        pb = ttk.Progressbar(splash_root, mode="indeterminate", length=340)
        pb.pack(pady=6)
        pb.start(12)

        result_holder = {"done": False}

        def install_worker() -> None:
            for mod_name, pip_spec in missing:
                print(f"Installazione di {pip_spec}...")
                ok, err = _install_package(pip_spec)
                if not ok:
                    errors.append(f"{pip_spec}: {err}")
            importlib.invalidate_caches()
            result_holder["done"] = True

        worker_thread = threading.Thread(target=install_worker, daemon=True)
        worker_thread.start()

        while not result_holder["done"]:
            splash_root.update()
            splash_root.after(50)

        splash_root.destroy()

        if errors:
            messagebox.showerror(
                "Errore installazione librerie",
                "Impossibile installare automaticamente alcune librerie necessarie:\n\n"
                + "\n".join(errors)
                + "\n\nVerifica la connessione Internet o esegui: pip install -r requirements.txt",
            )
            return False
    except Exception:
        if splash_root is not None:
            try:
                splash_root.destroy()
            except Exception:
                pass
        if worker_thread is not None:
            worker_thread.join()
            if errors:
                print("\n".join(errors), file=sys.stderr)
                return False
        else:
            for mod_name, pip_spec in missing:
                print(f"Installazione di {pip_spec}...")
                ok, err = _install_package(pip_spec)
                if not ok:
                    print(f"ERRORE installazione {pip_spec}: {err}", file=sys.stderr)
                    return False
            importlib.invalidate_caches()

    # Final verification import
    for mod_name, _ in missing:
        try:
            importlib.import_module(mod_name)
        except ImportError as exc:
            print(f"Impossibile importare {mod_name} dopo l'installazione: {exc}", file=sys.stderr)
            return False
    return True


def main() -> int:
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("GameSaveVault.Desktop.App.1")
        except Exception:
            pass

    if not getattr(sys, "frozen", False):
        if not ensure_dependencies():
            return 1

    from game_save_backup.ui import GameSaveBackupApp

    if getattr(sys, "frozen", False):
        app_dir = Path(sys.executable).resolve().parent
    else:
        app_dir = Path(__file__).resolve().parent
    data_dir = app_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    app = GameSaveBackupApp(data_dir=data_dir, app_dir=app_dir)
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
