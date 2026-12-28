$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Push-Location $RootDir
try {
    $env:PYTHONDONTWRITEBYTECODE = "1"
    python -B -m PyInstaller --noconfirm --clean --onedir --windowed `
        --name GameSaveVault `
        --icon assets/app_icon.ico `
        --version-file assets/version_info.txt `
        --collect-data customtkinter `
        --add-data "game_save_backup/locales;game_save_backup/locales" `
        --add-data "assets/app_icon.ico;assets" `
        --hidden-import sqlite3 `
        --hidden-import PIL._tkinter_finder `
        --hidden-import game_save_backup.i18n `
        --hidden-import game_save_backup.minecraft_utils `
        --hidden-import game_save_backup.update_checker `
        app.py
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
} finally {
    Pop-Location
}
