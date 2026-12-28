# GameSaveVault

App desktop per Windows che trova automaticamente i salvataggi dei giochi, li comprime con verifica SHA-256 e storico versioni, e li sincronizza o ripristina anche su più PC.

## Funzionalità principali

- **Rilevamento automatico**: individua salvataggi di Steam, Epic Games, GOG Galaxy, Heroic, EA App / Origin, Battle.net, Amazon Games, itch.io, Playnite, Rockstar Games, Ubisoft Connect, Xbox / Microsoft Store, Minecraft (Java, Bedrock, Bedrock Preview, edizioni future, launcher terzi, Dungeons e Legends), emulatori console (Switch, 3DS, GameCube/Wii, PS1/PS2/PS3/PSP/PS Vita, Xbox 360, DS/GBA, Dreamcast, Wii U, RetroArch, ScummVM — anche portatili nelle cartelle librerie), giochi portatili / standalone e cartelle standard di Windows (`Documents`, `AppData`, `Saved Games`).
- **Euristica per giochi non in lista**: riconosce automaticamente cartelle con segnali di salvataggio (anche nuovi launcher, fork di emulatori e varianti `Preview`/`Beta`/`Demo`) escludendo cache, log e app non di gioco.
- **Backup verificato e storico**: salva in `Corrente/` con compressione ZIP massima (Deflate lv. 9) o LZMA, verifica CRC32 e SHA-256 di ogni file e mantiene da `1` a `10` versioni precedenti (`Precedente_1`…`Precedente_N`), con pausa e annullamento sicuro.
- **Sincronizzazione multi-PC**: adatta automaticamente percorsi utente, account Steam/Ubisoft Connect/Bedrock e librerie su dischi diversi, conserva i giochi presenti solo su altri PC e segnala i conflitti con scelta per voce (inclusa la clonazione di entrambi i mondi Minecraft).
- **Ripristino guidato**: estrae da qualsiasi snapshot nei percorsi originali o in una cartella a scelta, con verifica SHA-256 prima della sostituzione dei file e copia di sicurezza `.pre_restore_*` opzionale.
- **Raggruppamento, filtri e icone**: unisce più percorsi dello stesso gioco in schede espandibili, offre filtri multipli e ricerca rapida, scarica miniature dei giochi (disattivabile) e supporta l'aggiunta/esclusione manuale di cartelle.
- **Multi-lingua**: Italiano e Inglese inclusi, rilevamento automatico della lingua di Windows e supporto a file di traduzione esterni in `data/locales/<codice>.json`.

## Avvio rapido (Release pronta all'uso)

1. Scarica `GameSaveVault-v1.10.0-win64.zip` dalla pagina [**Releases**](https://github.com/AleBenUni/GameSaveVault/releases/latest).
2. Estrai tutto l'archivio in una cartella a scelta (es. su OneDrive o su un disco secondario), lasciando `GameSaveVault.exe` e la cartella `_internal\` insieme.
3. Avvia **`GameSaveVault.exe`**.

Python, le librerie grafiche e i file lingua sono già inclusi nel pacchetto portatile. Configurazione e cache vengono salvate nella cartella locale `data\`.

## Avvio da sorgente

Richiede **Windows 10/11** e **Python 3.10+**.

- Doppio clic su **`Avvia GameSaveVault.pyw`** (avvia senza finestra terminale; se mancano `customtkinter` o `Pillow`, li installa automaticamente).

Oppure da PowerShell nella cartella del progetto:

```powershell
python -m pip install -r requirements.txt
python app.py
```

Per eseguire la suite di test:

```powershell
python -B -m unittest discover -s tests -v
```

## Compilazione locale

Per generare la build portatile Windows (`dist\GameSaveVault\`):

```powershell
python -m pip install -r requirements.txt pyinstaller
python -B -m PyInstaller --noconfirm --clean --onedir --windowed --name GameSaveVault --icon assets/app_icon.ico --collect-data customtkinter --add-data "game_save_backup/locales;game_save_backup/locales" --add-data "assets/app_icon.ico;assets" --hidden-import sqlite3 --hidden-import PIL._tkinter_finder --hidden-import game_save_backup.i18n --hidden-import game_save_backup.minecraft_utils app.py
```

## Struttura della repository

```text
GameSaveVault/
├── app.py                   # Entry point e avvio senza console
├── Avvia GameSaveVault.pyw  # Launcher rapido Windows
├── assets/                  # Icona applicazione (app_icon.ico)
├── game_save_backup/        # Logica di scansione, backup, ripristino, sync e interfaccia
│   └── locales/             # Traduzioni incluse (it.json, en.json)
├── .github/workflows/       # CI test automatici e build Release Windows su tag
├── tests/                   # Suite di test automatici
├── requirements.txt         # Dipendenze Python
├── CHANGELOG.md             # Cronologia versioni
├── README.md                # Documentazione
└── LICENSE                  # Licenza GNU GPLv3
```

## Licenza e crediti

Distribuito sotto licenza **GNU General Public License v3.0 (GPLv3)** — vedi [LICENSE](LICENSE).

Dipendenze principali:
- [CustomTkinter](https://github.com/TomSchimansky/CustomTkinter) (MIT)
- [Pillow](https://python-pillow.org/) (HPND)
