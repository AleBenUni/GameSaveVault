# GameSaveVault

[![Release](https://img.shields.io/github/v/release/AleBenUni/GameSaveVault?label=Release&color=89b4fa)](https://github.com/AleBenUni/GameSaveVault/releases/latest)
[![Platform](https://img.shields.io/badge/Windows-10%20%2F%2011-cba6f7)](https://github.com/AleBenUni/GameSaveVault/releases/latest)
[![License](https://img.shields.io/github/license/AleBenUni/GameSaveVault?color=a6e3a1)](LICENSE)

App desktop per Windows che trova automaticamente i salvataggi dei giochi, li comprime con verifica SHA-256 e storico versioni, e li sincronizza o ripristina anche su più PC.

![GameSaveVault](assets/screenshot.png)

## Funzionalità principali

- **Rilevamento automatico**: individua salvataggi di Steam, Epic Games, GOG Galaxy, Heroic, EA App / Origin, Battle.net, Amazon Games, itch.io, Playnite, Rockstar Games, Ubisoft Connect, Xbox / Microsoft Store, Minecraft (Java, Bedrock, Bedrock Preview, edizioni future, launcher terzi, Dungeons e Legends), emulatori console (Switch, 3DS, GameCube/Wii, PS1/PS2/PS3/PSP/PS Vita, Xbox 360, DS/GBA, Dreamcast, Wii U, RetroArch, ScummVM — anche portatili nelle cartelle librerie), giochi portatili / standalone e cartelle standard di Windows (`Documents`, `AppData`, `Saved Games`).
- **Euristica per giochi non in lista**: riconosce automaticamente cartelle con segnali di salvataggio (anche nuovi launcher, fork di emulatori e varianti `Preview`/`Beta`/`Demo`) escludendo cache, log e app non di gioco.
- **Backup verificato e storico**: salva in `Corrente/` con compressione ZIP massima (Deflate lv. 9) o LZMA, verifica CRC32 e SHA-256 di ogni file e mantiene da `1` a `10` versioni precedenti (`Precedente_1`…`Precedente_N`), con pausa e annullamento sicuro.
- **Sincronizzazione multi-PC**: adatta automaticamente percorsi utente, account Steam/Ubisoft Connect/Bedrock e librerie su dischi diversi, conserva i giochi presenti solo su altri PC e segnala i conflitti con scelta per voce (inclusa la clonazione di entrambi i mondi Minecraft).
- **Ripristino guidato**: estrae da qualsiasi snapshot nei percorsi originali o in una cartella a scelta, con verifica SHA-256 prima della sostituzione dei file e copia di sicurezza `.pre_restore_*` opzionale.
- **Raggruppamento, filtri e icone**: unisce più percorsi dello stesso gioco in schede espandibili, offre filtri multipli e ricerca rapida, scarica miniature dei giochi (disattivabile) e supporta l'aggiunta/esclusione manuale di cartelle.
- **Multi-lingua e aggiornamenti**: Italiano e Inglese inclusi con rilevamento automatico della lingua di Windows, supporto a traduzioni esterne in `data/locales/<codice>.json` e notifica discreta all'avvio quando è disponibile una nuova release su GitHub.

## Avvio rapido

1. Scarica `GameSaveVault.zip` dalla pagina [**Releases**](https://github.com/AleBenUni/GameSaveVault/releases/latest).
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
powershell -ExecutionPolicy Bypass -File .\build.ps1
```

## Struttura della repository

```text
GameSaveVault/
├── app.py                   # Entry point e avvio senza console
├── Avvia GameSaveVault.pyw  # Launcher rapido Windows
├── build.ps1                # Script di compilazione locale Windows
├── assets/                  # Icona applicazione (app_icon.ico), metadati eseguibile (version_info.txt) e screenshot (screenshot.png)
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

Realizzato da [AleBenUni](https://github.com/AleBenUni).

Distribuito sotto licenza **GNU General Public License v3.0 (GPLv3)** — vedi [LICENSE](LICENSE).

Dipendenze principali:
- [CustomTkinter](https://github.com/TomSchimansky/CustomTkinter) (MIT)
- [Pillow](https://python-pillow.org/) (HPND)
