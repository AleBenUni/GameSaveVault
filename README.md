# GameSaveVault — Guida Completa, Impostazioni e Istruzioni

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)
[![Latest Release](https://img.shields.io/github/v/release/AleBenUni/GameSaveVault?label=Download%20Windows)](https://github.com/AleBenUni/GameSaveVault/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11%20(64--bit)-0078D6.svg)](https://github.com/AleBenUni/GameSaveVault/releases/latest)

**GameSaveVault** è un'app desktop per Windows pensata per cercare automaticamente i salvataggi dei giochi (sia da store ufficiali che da installazioni **Standalone / DRM-Free / SteamEmu**, portatili o emulatori console), comprimerli al massimo in una cartella fissa con storico versioni, verificare l'integrità di ogni singolo file tramite **SHA-256**, e ripristinarli facilmente anche su un altro PC.

---

## 1. Avvio rapido senza terminale (versione portatile `.exe` o da sorgenti)

### Opzione A — Versione compilata standalone (consigliata, senza Python)
1. Scarica l'archivio `GameSaveVault-v1.8.1-win64.zip` dalla pagina [**Latest Release**](https://github.com/AleBenUni/GameSaveVault/releases/latest) ed estrailo in una cartella a scelta (es. nella tua cartella sincronizzata su OneDrive o su un disco secondario), mantenendo **`GameSaveVault.exe`** e la cartella **`_internal\`** insieme.
2. Fai doppio clic su **`GameSaveVault.exe`**: l'app si avvia direttamente senza console e salva configurazione e cache nella cartella locale **`data\`** accanto all'eseguibile.
   > **Nota su Windows SmartScreen**: essendo un eseguibile portatile impacchettato con PyInstaller senza certificato di firma digitale a pagamento, al primo avvio Windows può mostrare *"Windows ha protetto il PC"*. Clicca **Ulteriori informazioni → Esegui comunque**, oppure avvia direttamente dai sorgenti Python qui sotto (tutto il codice è open source e verificabile).

### Opzione B — Avvio da codice sorgente Python
1. Apri la cartella `GameSaveVault` e fai doppio clic su **`Avvia GameSaveVault.pyw`**.
   - Essendo un file `.pyw` (associato a `pyw.exe` / `pythonw.exe`), avvia direttamente l'interfaccia grafica di Windows **senza mai aprire né far lampeggiare il terminale**.
2. **Requisito unico**: su Windows deve essere installato **Python 3.10+** (con `Add Python to PATH` spuntato).
3. **Installazione automatica librerie**: se su un PC nuovo mancano `customtkinter` o `Pillow`, il programma le installa da solo tramite `pip` (in modalità silenziosa senza finestre console) al primo avvio prima di aprire l'interfaccia.

---

## 2. Come funziona la ricerca automatica

Ogni volta che premi **Scansiona PC**, l'app cerca i salvataggi in 5 livelli senza copiare file di gioco inutili:

1. **Piattaforme ufficiali**:
   - **Steam (`userdata`)**: scansiona *tutte* le cartelle numeriche `<AppID>` dentro `Steam\userdata\<account_id>`, inclusi eventuali titoli con profilo locale o salvati lì da wrapper SteamEmu.
   - **Epic Games Launcher, GOG Galaxy, Heroic & Rockstar Games**: rileva automaticamente librerie di installazione e giochi da manifest `.item` (Epic), `config.json`/DB/Registro (GOG), `installed.json` (Heroic) e profili in `Documents\Rockstar Games`.
   - **Minecraft (isolamento per singolo mondo + euristica strutturale)**: separa ogni mondo di **`Minecraft Bedrock`**, **`Minecraft Bedrock Preview`** e qualsiasi futura edizione GDK/UWP (`Users\<XUID|Shared>\games\com.mojang` e `Packages\*\LocalState\games\com.mojang`, con mappatura XUID automatica tra PC diversi), **Minecraft Java** (`.minecraft\saves`), **PrismLauncher / ModrinthApp / CurseForge / MultiMC / ATLauncher / GDLauncher / Lunar Client** (e launcher terzi riconosciuti strutturalmente da `saves\<mondo>\level.dat`), oltre a **Minecraft Dungeons** e **Minecraft Legends**.
   - **Ubisoft Connect** (`savegames`), **Xbox / Microsoft Store** (`Packages\...\SystemAppData\wgs` e giochi con salvataggi in `LocalState`/`RoamingState`), **Godot** (`app_userdata`) e **Ren'Py**.
2. **Giochi Standalone / DRM-Free / SteamEmu & Emulatori Console**:
   - **Standalone / SteamEmu** in `AppData\Roaming` e `Public\Documents`: `Goldberg SteamEmu Saves`, `GSE Saves`, `Goldberg EOS Emu Saves`, `Goldberg UplayEmu Saves`, `SmartSteamEmu`, `EMPRESS`, `Steam\CODEX`, `Steam\RUNE`, `OnlineFix`, `FLT`, `SKIDROW`, `CPY_SAVES`, `CreamAPI` e relative cartelle in `Documents`.
   - **Emulatori Console**: **Yuzu / Sudachi / Suyu / Eden / Ryujinx** (Nintendo Switch), **Citra / Azahar / Lime3DS** (Nintendo 3DS), **Dolphin** (GameCube / Wii), **PCSX2** (PS2), **RPCS3** (PS3), **PPSSPP** (PSP), **Cemu** (Wii U), **RetroArch** e rilevamento strutturale automatico di eventuali fork futuri.
3. **Cartelle di installazione dei giochi ("percorso dell'app")**:
   - Configurabili nella schermata **Cartelle Giochi** (es. `D:\Games`, `E:\Giochi`), con rilevamento automatico anche di librerie Steam, Epic, GOG e Heroic.
   - Legge file come `steam_settings\local_save.txt`, `configs.user.ini`, `ALI213.ini`, `3DMGAME.ini`, `SmartSteamEmu.ini`, `steam_emu.ini`, `codex.ini`, `rune.ini`, `flt.ini` e controlla sottocartelle note (`ALI213`, `3DMGAME`, `Profile`, `Saves`, ecc.) prelevando **solo la cartella dei salvataggi** e mai i GB del gioco.
4. **Lista base, cartelle dedicate & split studi**:
   - Tutti i percorsi noti di `Documents`, `AppData\Local`, `LocalLow`, `Roaming`, più i singoli giochi dentro `Documents\My Games` e `Saved Games` (con split intelligente per cartelle di studio che evita di dividere giochi singoli con sottocartelle `Saved`, `SaveGames`, `Users` o slot numerici).
5. **Scansione euristica strutturale (`Candidati` e auto-promozione)**:
   - Esplora in profondità (fino a 4 livelli e 450 elementi per radice) `Documents` e `AppData` filtrando rumore, cache, Sentry/crash dump, log, app Chromium/Electron e launcher già gestiti.
   - Rileva segnali forti (`steam_autocloud.vdf`, ID Steam64, Unreal `Saved/SaveGames`, `ConnectedStorage`, estensioni salvataggio dedicate e varianti `Preview`/`Beta`/`Demo`/`Experimental` di giochi noti) promuovendoli automaticamente o proponendo le cartelle con file di salvataggio come **Candidati** (su un nuovo PC, i candidati già presenti in `Corrente/manifest.json` vengono confermati in automatico).

### Raggruppamento intelligente, divisione cartelle Studio e nomi reali
- **Divisione automatica delle cartelle Studio/Publisher**: quando uno sviluppatore raggruppa i salvataggi sotto il nome dello studio (es. `CD Projekt Red\Cyberpunk 2077`, `Colossal Order\Cities_ Skylines` e `Cities Skylines II`, `Red Dot Games\Car Mechanic Simulator 2018` e `2021`, `Frontier Developments\Jurassic World Evolution 2`), GameSaveVault separa automaticamente i singoli giochi figli. Così **`CD Projekt Red` e `Cyberpunk 2077` non sono più separati**, ma tutti i 5 percorsi di `Cyberpunk 2077` sono uniti sotto un'unica scheda.
- **Traduzione codename e cartelle grezze**: le cartelle che usano nomi interni o abbreviati vengono rinominate automaticamente col titolo ufficiale del gioco e il relativo Steam AppID per scaricarne l'icona (es. `motogp20` → **MotoGP 20**, `ride4` → **RIDE 4**, `GSS2` → **Gas Station Simulator**, `Goat2` → **Goat Simulator 3**, `Goldberg UplayEmu Saves\3353` → **Watch Dogs: Legion**, `VACE\1511630` → **TrackDayR**, `PCBS2`/`PBS2` → **PC Building Simulator 2**).
- **Scheda unica espandibile con albero e spunta a tre stati**: cliccando `Espandi (N) ▸` su un gioco con più percorsi, le sottovoci si aprono istantaneamente in un pannello rientrato con barre ad albero (`├─`/`└─`). La casella dell'intestazione supporta tutti e tre gli stati: selezionata (`✓`), parziale con trattino (`—`) se solo alcune origini sono attive, o vuota.
- **Scorrimento orizzontale e testata ridimensionabile (`⋮`)**: puoi trascinare i separatori `⋮` nell'intestazione per allargare le colonne; se la finestra è stretta o una colonna supera lo spazio visibile, appare in basso la barra di scorrimento orizzontale sincronizzata (`Shift + Rotellina`), mentre passando il mouse su un percorso lungo il testo scorre automaticamente.

### Significato delle Etichette (Categorie e Stati)
Ogni riga mostra sotto al nome del gioco la **categoria** della sorgente e, nella colonna di destra, lo **stato**:

#### Categorie Sorgente
- **`Ufficiale`**: salvataggi gestiti direttamente da store/launcher ufficiali nelle loro cartelle dedicate (es. `Steam\userdata\<id>\<AppID>`, `Minecraft Bedrock`, `Ubisoft Connect`, `Xbox / Microsoft Store`).
- **`Standalone / SteamEmu`**: salvataggi creati da wrapper/installazioni **Standalone / DRM-Free / SteamEmu** (`Public\CODEX`, `Public\RUNE`, `Goldberg SteamEmu Saves`, `Goldberg UplayEmu Saves`, `EMPRESS`, `FLT`, `OnlineFix`, `VACE`) oppure da **emulatori console** (`Yuzu` / `Ryujinx` per Nintendo Switch e `Citra` per Nintendo 3DS).
- **`Cartella Gioco`**: salvataggi "portatili" salvati direttamente dentro la cartella di installazione del gioco su qualsiasi disco/libreria (es. `Profile\VALVE`, `Saves`, `ALI213`, `3DMGAME` o configurati tramite `local_save.txt` / file `.ini`).
- **`Sistema`**: salvataggi che il gioco scrive nelle cartelle standard di Windows (`Documents`, `Documents\My Games`, `AppData\Local`, `AppData\LocalLow`, `AppData\Roaming`, `Saved Games`), condivise da tutte le edizioni PC (store ufficiali e standalone/DRM-free).
- **`Candidato`**: cartelle scoperte automaticamente dalla **scansione euristica** perché contengono file tipici di salvataggio (`.sav`, `.sl2`, sottocartelle `Saves`/`SaveGames`), ma che non appartengono a un gioco già codificato nel catalogo. Per sicurezza partono **deselezionate** (`Candidato (da confermare)`):
  - se riconosci che contengono dati che vuoi salvare, ti basta mettere la spunta `✓` e passano subito a **`Pronto`**;
  - se non ti interessano (es. una cartella generica di mod), clicca **`Ignora`** per nasconderle.
- **`Personalizzato`**: cartelle che hai aggiunto manualmente tramite la schermata `Aggiungi cartella`.

#### Etichette di Stato
- **`Pronto`**: cartella presente sul PC, analizzata e pronta per il backup (con indicazione automatica dello stato di sincronizzazione multi-PC: **`✓ Sincronizzato`**, **`⬇ Backup più recente (da <PC>)`** o **`⬆ Locale più recente`**).
- **`Solo in backup`**: gioco disinstallato su questo PC o installato **solo su un altro tuo PC** (`Solo in backup (da <PC>)`), ma i cui salvataggi sono già al sicuro nel backup `Corrente`. Viene conservato e ri-verificato automaticamente ad ogni nuovo backup finché non decidi tu di premere `Elimina`.
- **`Avviso: cartella pesante`**: cartella che supera la soglia impostata (default `500 MB`), utile per avvisarti se dentro la cartella salvataggi ci sono anche diversi GB di mod o replay.
- **`Verificato OK` / `Invariato • Verificato` / `Conservato & Verificato`**: conferma che l'archivio `.zip` ha superato sia il controllo CRC32 sia la verifica **SHA-256** su ogni singolo file.

---

## 3. Come funzionano Backup, Rotazione e Verifica SHA-256

Nella cartella di destinazione (default `OneDrive\Data\GameSavesBackup`):
- **`Corrente/`**: contiene sempre l'ultimo backup completo e aggiornato, con un file `.zip` per ogni percorso salvato e un `manifest.json`.
- **`Precedente_1/`**, **`Precedente_2/`** (fino a `N` configurabile): contengono gli snapshot completi delle esecuzioni precedenti.
- **`_InCorso/`**: cartella temporanea usata durante il backup.

### Cosa succede se metti in Pausa o Annulli il backup?
- **Pausa (`Pausa ⏸` / `Riprendi ▶`)**: durante il backup puoi metterlo in pausa in qualsiasi momento. Il motore sospende la compressione/verifica tra un blocco e l'altro senza chiudere né perdere il lavoro già fatto; premendo **`Riprendi ▶`** riparte esattamente dal punto in cui si era fermato.
- **Interruzione (`Annulla ✕`)**:
  1. I salvataggi originali dei tuoi giochi sul PC **non vengono mai toccati** (vengono solo letti).
  2. Tutto il lavoro del backup in corso avviene esclusivamente dentro la cartella temporanea isolata **`_InCorso/`**.
  3. Se confermi l'interruzione, l'app chiude il file ZIP che stava scrivendo ed **elimina in modo pulito solo la cartella temporanea `_InCorso/`**.
  4. Il tuo ultimo backup valido in **`Corrente/`** e gli storici **`Precedente_1/`**, **`Precedente_2/`** non vengono sovrascritti né modificati: la rotazione avviene solo a fine backup dopo che tutti i giochi sono stati compressi e verificati con SHA-256.

### Verifica integrità di tutti i file
1. Prima della compressione viene calcolato l'hash **SHA-256** e la dimensione esatta di ogni file sorgente.
2. Se un gioco non è cambiato rispetto a `Corrente`, lo `.zip` esistente viene copiato e **ri-verificato integralmente**.
3. Se è nuovo o modificato, viene compresso con **compressione massima** (`ZIP_DEFLATED` livello `9` compatibile con Esplora Risorse di Windows, oppure `LZMA`).
4. Subito dopo la creazione dell'archivio, l'app esegue **`testzip()` (controllo CRC32)** e decomprime in streaming ogni singolo file verificando che **dimensione e SHA-256** corrispondano al 100% ai file originali. Se qualcosa non torna, l'archivio corrotto viene scartato e segnalato come errore.

---

## 4. Schermate dell'app

- **Salvataggi**: lista principale (raggruppata o piatta) renderizzata su singolo canvas a zero sfarfallio, barre **`Destinazione:`** e **`Cerca:`**, menu **Filtri a selezione multipla** (`Selezionati`, `Da sincronizzare`, `Ufficiali`, `Standalone / SteamEmu`, `Cartella Gioco`, `Sistema`, `Candidati`, `Personalizzati`, `Solo in backup`, `Con problemi / Pesanti`), pulsante principale **Avvia Backup e Verifica** (che durante l'esecuzione lascia spazio a **Pausa ⏸ / Riprendi ▶** e **Annulla ✕**), badge **Tempo stimato** (prima e durante il backup), barra avanzamento e cassetto comprimibile **Log & Problemi**. Cliccando su **Info** (o su nome/percorso/stato) si apre un pannello dettagli arrotondato direttamente sotto la riga con pulsanti **Copia** e **Chiudi ✕** allineati ai pulsanti della riga sopra; cliccare di nuovo **Info** lo richiude.
- **Aggiungi cartella**: permette di aggiungere manualmente qualsiasi cartella salvataggi scegliendo nome, categoria e note.
- **Ripristina**: consente di scegliere uno snapshot (`Corrente`, `Precedente_1`, `Precedente_2`, ...), selezionare i giochi e ripristinarli nei percorsi originali (adattati automaticamente anche su un altro PC) oppure in una cartella personalizzata, con copia di sicurezza `.pre_restore_*` opzionale e verifica **SHA-256** post-estrazione.
- **Cartelle Giochi**: gestisce le cartelle principali dove installi giochi non-Steam / portatili, con pulsante **Rileva su questo PC** per riconoscere automaticamente dischi e librerie locali.
- **Impostazioni**: configurazione completa integrata nell'app (vedi sezione sotto).

---

## 5. Guida alle Impostazioni

### Aspetto & Interfaccia
- **Lingua / Language**: `Automatico (Sistema)`, `Italiano`, `English` o qualsiasi traduzione esterna posizionata in `data/locales/<codice>.json` (con campo `"_lang_name"`).
- **Tema grafico**: `Dark` (predefinito ad alto contrasto), `Light` o `System`.
- **Raggruppa salvataggi dello stesso gioco**: unisce più percorsi dello stesso titolo in una scheda espandibile.
- **Mostra icone e scarica copertine Steam**: mostra badge personalizzati per ogni titolo e scarica nella cache locale (`data/icons_cache/`) le miniature ufficiali dei giochi con Steam AppID.

### Destinazione & Portabilità Multi-PC
- **Cartella backup (per questo PC)**: dove vengono salvati `Corrente` e gli storici `Precedente_*`. Questa impostazione è associata al nome del PC (`machine_overrides`), quindi PC diversi possono puntare a dischi/percorsi differenti pur condividendo lo stesso `config.json`.
- **Preset rapidi**: imposta con un clic `OneDrive\Data`, `Documenti PC` o `Portatile (accanto app)` (`./Backups`).

### Compressione, Storico & Sicurezza
- **Compressione archivi**:
  - *ZIP Massima (Deflate lv.9)*: ottima compressione e apribile direttamente con doppio clic in Windows senza programmi esterni.
  - *LZMA Ultra-compatta*: comprime ancora di più, ma richiede 7-Zip/WinRAR per aprire i `.zip` manualmente (il ripristino integrato dell'app li legge comunque).
- **Backup precedenti da conservare**: da `1` a `10` versioni precedenti oltre a `Corrente` (default `2`).
- **Avviso cartella pesante oltre (MB)**: evidenzia le cartelle che superano questa soglia (default `500 MB`) prima del backup per evitare di copiare per sbaglio GB di mod o replay.

### Scansione, Cache & Configurazione
- **Risolvi nomi AppID Steam online**: traduce automaticamente i codici numerici (es. `1091500` → `Cyberpunk 2077`) salvandoli in `data/appid_cache.json` così restano disponibili offline.
- **Scansione euristica (Candidati)**: attiva/disattiva la ricerca di giochi sconosciuti in `Documents` e `AppData`.
- **Pulisci cache icone**: elimina le miniature salvate in `data/icons_cache/`.
- **Esporta / Importa config**: salva o carica un file `.json` con le tue regole e scelte.
- **Voci ignorate**: mostra tutte le cartelle che avevi nascosto con `Ignora`, permettendoti di ripristinarle una per una o tutte insieme.

---

## 6. Uso e Sincronizzazione su più PC (`Sincronizza PC ⇄`)

Se tieni `GameSaveVault` e/o la cartella di backup dentro **OneDrive**, su un NAS o su un disco condiviso tra più PC:
1. **Rimappatura automatica su PC con utenti, dischi o account diversi**:
   - **Cartelle utente Windows**: i percorsi in `%APPDATA%`, `%LOCALAPPDATA%`, `%DOCUMENTS%`, `%USERPROFILE%`, `%ONEDRIVE%` e `C:\Users\<AltroUtente>\...` vengono adattati automaticamente all'utente del PC attuale;
   - **Steam `userdata`**: anche se Steam è installato su un disco diverso o ha un codice account `userdata\<id>` differente tra un PC e l'altro, il programma riallinea automaticamente ciascun `<AppID>` alla cartella `userdata` del PC in uso;
   - **Cartelle di installazione giochi (`Cartella Gioco`)**: se un gioco portatile è su `G:\Giochi\<Gioco>\SaveData` sul PC 1 e su `D:\Games\<Gioco>\SaveData` sul PC 2, il programma riconosce automaticamente la cartella del gioco nelle librerie locali del PC 2 senza duplicare la voce.
2. **Giochi uguali e giochi diversi tra più PC**:
   - **Giochi installati su entrambi i PC**: condividono automaticamente lo stesso identificativo in `Corrente`, confrontando data di modifica (`mtime_ns`) e impronta `SHA-256` dei file;
   - **Giochi installati solo su un altro PC**: compaiono con stato **`Solo in backup (da <NomePC>)`** e vengono **conservati e ri-verificati automaticamente** in `Corrente` ogni volta che fai backup da questo PC, senza mai andare persi né sovrascrivere il loro percorso in `config.json`.
3. **Sincronizzazione con un clic (`Sincronizza PC ⇄`), Risoluzione Conflitti Multi-PC e pulizia sicura**:
   - Premendo **`Sincronizza PC ⇄`** nella schermata `Salvataggi` (che si illumina mostrando `Sincronizza PC (N ⬇)` o segnala `⚠ Conflitto Multi-PC` quando rileva modifiche divergenti), si apre il riepilogo completo di:
     - **⚠ Conflitti Multi-PC** (modifiche sia locali su questo PC che remote nell'ultimo backup da un altro PC rispetto all'ultima baseline sincronizzata);
     - **⬇ Da scaricare su questo PC**: salvataggi più recenti nel backup `Corrente` rispetto al disco locale (con supporto Timestamp accurato anche per file molto grandi);
     - **⬆ Da salvare nel backup**: salvataggi più recenti o nuovi creati su questo PC;
     - **✓ Già allineati** e **📦 Solo in backup (altri PC)**;
   - In caso di **Conflitto Multi-PC**, un modal dedicato permette di scegliere per ciascuna voce tra:
     - **Scarica da backup** (sovrascrive il salvataggio locale dopo copia `.pre_restore_*` di sicurezza),
     - **Mantieni questo PC** (aggiorna il backup con la versione locale), oppure
     - **Tieni entrambi i mondi** per i mondi **Minecraft Java, Bedrock, Bedrock Preview e launcher terzi**: clona in locale il mondo confliggente in un nuovo slot univoco (preservando nome/prefisso) prima di scaricare la versione remota, evitando ogni perdita di mondi tra PC fisso e portatile;
   - Dopo ogni ripristino o sync pull verificato su cartelle esistenti, l'app rimuove in sicurezza eventuali file obsoleti di database LevelDB/SQLite (`.ldb`, `.log`, `MANIFEST-*`, `CURRENT`, WAL/SHM/journal, lock e file orfani) preservando sempre eventuali `.exe`/`.dll`.
   - Puoi sincronizzare tutto in un clic (**scarica i salvataggi più recenti dall'altro PC + aggiorna il backup con i tuoi progressi locali**) oppure solo scaricare;
   - Se premi `Avvia Backup e Verifica` mentre nel backup `Corrente` ci sono salvataggi più recenti o in conflitto provenienti da un altro PC, l'app ti avvisa prima permettendoti di gestire la sincronizzazione senza sovrascritture accidentali.

---

## 7. Struttura e Test

- `Avvia GameSaveVault.pyw` / `app.py` — launcher diretto senza terminale e installazione automatica dipendenze
- `game_save_backup/` — moduli interni (`discovery.py`, `steam_resolver.py`, `grouping.py`, `icon_manager.py`, `i18n.py`, `minecraft_utils.py`, `path_utils.py`, `config_store.py`, `backup_engine.py`, `restore_engine.py`, `models.py`, `ui.py`, `locales/`)
- `data/` — configurazione persistente (`config.json`), traduzioni esterne opzionali (`locales/`), cache nomi (`appid_cache.json`) e cache icone (`icons_cache/`)
- `tests/` — suite di test automatici (`test_backup_app.py`, `test_e2e_requirements.py` — 188 test)

Per eseguire i test da terminale dentro `GameSaveVault`:
```powershell
python -B -m unittest discover -s tests -v
```

---

## 8. Licenza

Distribuito sotto licenza **GNU General Public License v3.0 (GPLv3)** — vedi [LICENSE](LICENSE) per i dettagli.
