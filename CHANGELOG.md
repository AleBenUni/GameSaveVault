# Changelog — GameSaveVault

Tutte le modifiche principali del progetto sono documentate in questo file.

---

## [1.8.1] - 2026-12-02

### Rifiniture Post-Audit `v1.8.0` (7 fix mirati: `M1–M4`, `B1–B3`)
- **Filtro cache/log Bedrock interno (`discovery.py`, `M1`)**: esteso lo skip di `NON_GAME_SUBTREE_DIRS` (`Flighting`, `premium_cache`, `treatments`, `logs`, ecc.) anche alle sottocartelle dirette dentro `Users\<XUID>` e `games\com.mojang`.
- **Normalizzazione membri `./` su slice legacy (`restore_engine.py`, `M2`)**: `restore_snapshot_entries` e `import_legacy_zip_subfolder_to_current` normalizzano ora i percorsi membro prima del filtro `zip_subpath`, allineandosi a `expand_legacy_minecraft_manifest` e `BackupEngine` anche su ZIP esterni con prefisso `./`.
- **Protezione rotazione `Corrente` a 0 file (`backup_engine.py`, `M3`)**: `run_backup` annulla ora la rotazione anche quando tutte le voci selezionate producono `EntryStatus.WARNING` a 0 file salvabili (es. cartelle vuote o con soli `.pre_restore_*`), evitando snapshot `Corrente` vuoti.
- **Rimappatura cross-PC Epic Games & GOG Games (`path_utils.py`, `M4`)**: aggiunti `Epic Games`, `GOG Games` e `GOG Galaxy\Games` a `_CONTAINER_DIR_NAMES`, `extract_game_dir_relative_tail` e `_get_standard_drive_library_roots` per la rimappatura portatile cross-PC verso altre librerie giochi.
- **UI & i18n (`ui.py`, `B1–B3`)**:
  - `_start_backup_worker(allow_when_busy_chain=True)` ripristina ora pulsante e stato `_is_busy=False` se il thread precedente supera il timeout di chiusura di `0.5s`.
  - `_refresh_ui_language` preserva correttamente il filtro log (`Tutti` / `Solo Avvisi/Errori`) tramite stato booleano `_log_warn_only` anche cambiando lingua da traduzioni community esterne (`data/locales/*.json`).
  - `_restore_entry_idle_status` preserva `EntryStatus.WARNING` da scansione parziale (`entry.warnings` non vuoto) dopo un backup annullato.
- Suite di test estesa a **188/188 test automatici**.

---

## [1.8.0] - 2026-12-02

### Multi-Lingua (`i18n`), Nuovi Launcher & Emulatori, Euristiche Strutturali & 45 Bug Fix Post-Audit

- **Supporto Multi-Lingua completo (`i18n.py`, `locales/it.json`, `locales/en.json`, `ui.py`, `models.py`)**:
  - Introdotto il sistema di traduzione JSON esterno con **Italiano** e **Inglese** integrati (`429` chiavi allineate) e caricamento automatico di eventuali traduzioni community in `data/locales/*.json` (campo `"_lang_name"`), utilizzabili anche con l'`.exe` standalone senza ricompilare.
  - Nuova impostazione **`Lingua / Language`** (`auto` / `Italiano` / `English` / lingue esterne): in modalità `auto` rileva la lingua UI di Windows (aprendosi in Inglese sui PC non italiani).
  - I dati persistenti su disco (`manifest.json`, `config.json`, cartelle `Corrente`/`Precedente_*`, valori interni di `SourceType`, `EntryStatus`, `SyncState`) restano **100% invariati e compatibili** tra PC con lingue diverse; i filtri UI usano ID interni fissi e pillole/pulsanti calcolano larghezze adattive sul testo tradotto.

- **Euristiche Strutturali Generalizzate & Minecraft Bedrock Preview (`discovery.py`, `path_utils.py`, `config_store.py`, `backup_engine.py`, `restore_engine.py`, `minecraft_utils.py`, `grouping.py`, `icon_manager.py`)**:
  - **Minecraft Bedrock Preview & edizioni future (GDK + UWP)**: rilevamento strutturale di qualsiasi contenitore `%APPDATA%` / `%LOCALAPPDATA%` con layout `Users\<XUID|Shared>\games\com.mojang` e di qualsiasi pacchetto `Packages\*\LocalState\games\com.mojang` (incluso `Microsoft.MinecraftWindowsBeta_*` e `Minecraft Education`), con separazione per singolo mondo/dati, card distinte senza collisioni, rimappatura XUID cross-PC generalizzata e filtro di cache/telemetria (`Flighting`, `premium_cache`, `treatments`, `logs`).
  - **Launcher Minecraft Java non elencati**: riconoscimento strutturale automatico tramite firma `instances|profiles\<istanza>\...\saves\<mondo>\level.dat` (estrae solo i singoli mondi evitando di includere `assets`/`libraries`/`versions`).
  - **Fork di emulatori console futuri**: rilevamento strutturale automatico di fork non in lista tramite firme univoche (`nand\user\save`, `bis\user\save`, `sdmc\Nintendo 3DS`, `mlc01\usr\save`, `dev_hdd0\home`).
  - **UWP `LocalState` / `RoamingState` & euristica profonda a 4 livelli**: scansione stretta per giochi Microsoft Store che non usano `wgs`, profondità euristica estesa a 4 livelli (`<Gioco>\Users\<ID>\Saved\SaveGames`), guardia anti-split su cartelle `Users`, nuove estensioni salvataggio ad alta specificità (`.plr`, `.wld`, `.ck3`, `.eu4`, `.hoi4`, `.v3`, `.sii`, `.fch`, `.fwl`, `.celeste`, `.dsv`, `.gci`, `.ps2`, `.mcd`), riconoscimento automatico varianti di giochi noti (`Preview`, `Beta`, `Demo`, `Experimental`, `Playtest`, `PTR`, `PTS`) e guardia anti-falsi positivi per app **Chromium/Electron**.

- **Supporto Ufficiale Nuovi Launcher, Store PC & Emulatori Console (`discovery.py`, `grouping.py`)**:
  - **Launcher & Store PC**: **Epic Games Launcher** (lettura manifest `%ProgramData%\Epic\EpicGamesLauncher\Data\Manifests\*.item` + rilevamento librerie e risoluzione nomi), **Rockstar Games Launcher** (`Documents\Rockstar Games` con split per titolo e sottocartelle `Profiles`), **GOG Galaxy** (`config.json`, `galaxy-2.0.db` read-only, Registro Windows e `goggame-*.info`), **Heroic Games Launcher** (`legendary`/`gog_store`/`nile`), **MultiMC**, **ATLauncher**, **GDLauncher**, **Lunar Client**, **Minecraft Dungeons** e **Minecraft Legends**.
  - **Emulatori Console**: **Azahar**, **Lime3DS** (3DS), **Sudachi**, **Suyu**, **Eden** (fork Switch), **Dolphin Emulator** (GameCube / Wii), **PCSX2** (PS2 `memcards`/`sstates`), **RPCS3** (PS3 `dev_hdd0\home\...\savedata` + portatili), **PPSSPP** (PSP `SAVEDATA` + portatili), **Cemu** (Wii U `mlc01\usr\save` + portatili) e **RetroArch** (`saves`/`states` + portatili).
  - **Pulizia `SEED_FOLDERS`**: rimosse le cartelle contenenti solo log/cache/benchmark/telemetria; rimossa la discovery attiva del duplicato storico `2Minecraft Bedrock` (mantenendo la piena espansione read-only dei vecchi backup legacy).
  - > **Nota sui nuovi launcher/emulatori**: i nuovi scanner aggiunti in `v1.8.0` (Epic verificato su manifest reali; Rockstar, GOG, Heroic, MultiMC/ATLauncher/GDLauncher/Lunar, Dungeons/Legends e gli 8 emulatori console) sono stati validati tramite specifiche documentate e test automatici isolati. Se riscontri percorsi diversi sulla tua installazione reale, segnalalo tramite **GitHub Issues**.

- **Hardening Completo Motore & UI (45 bug risolti da audit integrale: `C1–C7`, `A1–A12`, `M1–M8`, `B1–B5`, `UI-A1..A5`, `UI-M1..M5`, `UI-B1..B3`)**:
  - **Ripristino atomico a due fasi & sicurezza (`restore_engine.py`)**: estrazione in staging + verifica completa SHA-256/dimensione prima di sostituire i file reali sul disco, controllo anti-collisione case-insensitive Windows, blocco ripristino su contenitori di sistema/condivisi (inclusi contenitori Bedrock monolitici) e preserva esplicita dell'account/XUID nelle estrazioni batch multi-account.
  - **Backup, rotazione, retention & sync Multi-PC (`backup_engine.py`, `config_store.py`, `path_utils.py`, `minecraft_utils.py`)**: retention storica estesa a `1–10` versioni (`Precedente_1..N`) con pulizia automatica slot eccedenti, streaming `levelname.txt` contro file enormi/corrotti, lock atomico su scrittura config, baseline `sync_baselines` aggiornate in modo coerente per destinazione (incluso cambio destinazione), gestione safe di `AppData`/OneDrive KFM e rimozione/ripristino cross-PC impeccabile.
  - **Interfaccia & concorrenza (`ui.py`)**: bloccato l'avvio di rotazioni a 0 voci locali in presenza di sole voci `Solo in backup`/assenti, annullamento modali sicuro prima di clonare mondi Minecraft, ripristino di `SyncState.CONFLICT` in caso di fallimento/annullamento push, stato `_is_busy` coerente in tutte le modali, anteprima tema ripristinata uscendo da *Impostazioni* senza salvare e chiusura finestra con drenaggio pulito dei worker.
  - Suite di test automatici estesa da 53 a **187/187 test** (`59` unit/integration in `tests/test_backup_app.py` + `128` test E2E a 4 tier in `tests/test_e2e_requirements.py`).

---

## [1.7.3] - 2026-11-22

### Hardening Completo Post-Audit (27 bug risolti: `C1–C6`, `A1–A12`, `M1–M7`, `B1–B2`) & Etichette UI
- **Protezione Lock OneDrive / Antivirus & Configurazione (`config_store.py`, `backup_engine.py`, `restore_engine.py`)**:
  - Introdotte letture con retry/backoff (`_read_text_with_retry`) e `load_manifest_status` che distingue nettamente *"file assente"* da *"file presente ma illeggibile/corrotto"*: `run_backup` e `import_legacy_zip_subfolder_to_current` abortiscono subito senza mai espellere i salvataggi degli altri PC da `Corrente`.
  - `ConfigStore.load` imposta lo stato degradato `load_failed` impedendo a `save()` di sovrascrivere un `config.json` temporaneamente bloccato (creando `.corrupt.<ts>.bak` solo su `JSONDecodeError`); `import_from` valida lo schema GameSaveVault e salva `.before_import.<ts>.bak`.
  - `ConfigStore.save` non auto-persiste più nuove voci `ARCHIVED_ONLY` non personalizzate/non ignorate e `merge_entries` Passo 2 non resuscita più voci non-custom rimosse da `Corrente` come errori `MISSING` permanenti.
- **Verifica SHA-256 Ripristino, Zip-Slip & Sicurezza Archivi (`restore_engine.py`, `backup_engine.py`, `models.py`)**:
  - Normalizzazione `rel_path` (`\` -> `/` + `posixpath.normpath`), guardia zip-slip stretta (`dest_file == resolved_target or ...` blocca anche il membro `"."`), blocco membri duplicati o inattesi e verifica di uguaglianza esatta su insieme `verified_names == set(expected_map)` prima di dichiarare `success=True` o eseguire il pruning.
  - Cattura completa di tutti gli errori di stream ZIP corrotti (`ZIP_READ_ERRORS`: `zlib.error`, `lzma.LZMAError`, `EOFError`), validazione anti-traversal `safe_snapshot_zip_path`, scrittura atomica di `manifest.json` **prima** di `unlink()` in `remove_entry_from_current_backup` (con blocco cross-account sul fallback fuzzy) e verifica `tmp_zip` **prima** di `os.replace` in `import_legacy_zip_subfolder_to_current`.
  - Gestione file `FILE_ATTRIBUTE_READONLY` (in sostituzione, pruning e `_rmtree_resilient`), clamp sicuro dei timestamp NTFS (`1980..2107` valido in tutti i fusi orari), disambiguazione collisioni in `custom_target_root` (`_{eid[:6]}`) e propagazione dei `warnings` sugli archivi parziali preservati.
- **Minecraft Bedrock Legacy, Multi-Account & Rotazione Snapshot (`minecraft_utils.py`, `path_utils.py`, `config_store.py`, `backup_engine.py`)**:
  - `_bucket_legacy_member` non emette più `<xuid>/games` (evitando overlap di prefisso su `com.mojang`); `child_eid` calcolato su `canonical_portable_path` (stabile tra PC diversi e privo di collisioni multi-XUID).
  - `remap_steam_userdata_path` esclude `userdata\0` in favore di account Steam reali su tutti i `userdata_dirs`; `merge_entries` aggiorna `seen_local_paths` in Passo 2/3 con mappe chiavi multi-valore; `sync_pull_entries_from_current` decodifica i path `%TOKEN%` e traccia `claimed_fuzzy_ids`.
  - `recover_interrupted_rotation_if_needed` usa retry, gestisce `_OldCurrent_Tmp` orfano shiftando `Precedente_k` (o parcheggiandolo in `Precedente_Recovered_*`) e `run_backup` rifiuta di eliminare un `_InCorso` valido se `Corrente` è assente.
  - `_determine_entry_sync_state` dà priorità ai file con `mtime` modificato nel budget hash 96 MB e non restituisce mai `IN_SYNC` su `OSError`; `EntryStatus.WARNING` + `on_entry_status` quando tutti i file locali sono illeggibili (sia in hashing che in compressione) e pulizia `repack_zip` in `finally`.
- **Discovery, OneDrive Known Folder Move, Giunzioni NTFS & Anti-Ricorsione (`discovery.py`, `path_utils.py`, `grouping.py`, `icon_manager.py`)**:
  - Esclusione completa di `destination_dir` (`"gamesavesbackup"` + `excluded_roots` in `SaveDiscovery`, guardia `_paths_overlap` in `BackupEngine.run_backup` e validazione in UI) eliminando ogni rischio di auto-backup ricorsivo.
  - Filtro `is_reparse_or_link` esteso a tutti i loop di enumerazione directory + deduplicazione `realpath` contro giunzioni NTFS.
  - Rilevamento automatico di `Documents` reindirizzato su OneDrive KFM via `SHGetKnownFolderPath` (isolato quando `USERPROFILE` è personalizzato) con doppia scansione deduplicata; supporto radici disco `D:\` e librerie annidate longest-prefix-first in `extract_game_dir_relative_tail`; fix fallback `local_save.txt` vuoto, raggruppamento `(GSE Saves)` e `try/except OSError` in `IconManager` e Citra.
- **Interfaccia, Modali, Concorrenza & Flussi Multi-PC (`ui.py`, `models.py`)**:
  - Risolto il deadlock `wait_variable` tramite `_active_modal_cancel_cb`, binding `<Destroy>`, chiusura pulita in `_on_close` e guardia `_poll_events`.
  - Re-check `_is_busy`/`_worker_thread` dopo modali e `filedialog`, `start_scan` deferito con modale aperto, `dataclasses.replace` nello snapshot verso il backup worker con riconciliazione `entry_id` sul main thread, `_poll_events` non sblocca `_is_busy` se il worker è vivo, `_on_close` attende rotazioni attive (`is_any_rotation_active()`).
  - Reset righe/pillola rossa su errore rotazione o annullamento, verifica `heavy_selected` e conferma `BACKUP_NEWER` prima di `sync_first`, gestione esplicita separata per conflitti misti non-Minecraft in `clone_mc_and_pull`, override `push_overwrite` differito all'avvio effettivo del backup, validazione percorsi assoluti e overlap padre/figlio in *Aggiungi cartella*.
  - Rinomina etichette UI da `"Emulatore"` / `"Emulatori"` a **`"Standalone / SteamEmu"`** (mantenendo piena retrocompatibilità con manifest e config esistenti).
  - Suite di test estesa a **53/53 test** automatici.

---

## [1.7.2] - 2026-11-22

### Fix Edge-Case Multi-Account & Cleanup Atomico (`D1–D2`)
- **Rimappatura Steam Multi-Account (`path_utils.py`)**:
  - In `remap_steam_userdata_path`, se l'`account_id` esatto esiste già sul PC locale (anche senza ancora la sottocartella `<appid>`), il ripristino e la decodifica puntano sempre a quell'account prima del fallback cross-account, evitando di dirottare il ripristino dell'account B sopra l'account A.
- **Cleanup Automatico Copie Parziali (`minecraft_utils.py`, `restore_engine.py`)**:
  - `clone_local_minecraft_world_for_conflict` e la copia di sicurezza `.pre_restore_*` in `restore_snapshot_entries` rimuovono automaticamente la cartella parziale se `shutil.copytree` fallisce a metà (es. `session.lock` bloccato o spazio disco esaurito), evitando mondi corrotti o residui incompleti su disco.
  - Suite di test estesa a **44/44 test** automatici; aggiunta licenza **MIT** e aggiornata la documentazione pubblica.

---

## [1.7.1] - 2026-11-22

### Fix Residui & Regressioni post-audit (`R1–R5`)
- **Integrità Backup Parziali su File Bloccati (`backup_engine.py`)**:
  - In presenza di `read_warnings` (file bloccato) con archivio precedente in `Corrente`, il nuovo ZIP parziale verificato viene parcheggiato temporaneamente in `.partial.zip` anziché eliminato prima di verificare `prev_item`; se il vecchio archivio risulta mancante o corrotto, il nuovo ZIP parziale viene ripristinato su `dest_zip` eliminando ogni rischio di voci dangling in `Corrente/manifest.json`.
- **Isolamento Completo Multi-Account Steam & Multi-XUID Bedrock (`config_store.py`, `backup_engine.py`, `restore_engine.py`)**:
  - Introdotti `_exact_match_keys` (che non collassa mai account rimappati su chiavi esatte) e `has_distinct_local_account_conflict` (blocca il fallback fuzzy account-agnostic quando entrambi gli account/XUID esistono sullo stesso PC).
  - Estesa la pre-riserva degli ID esatti e l'esclusività del matching anche ad `analyze_entries`, `run_backup`, `sync_pull_entries_from_current`, `remove_entry_from_current_backup` e `merge_entries` Step 2/3, impedendo sovrascritture tra account locali e preservando gli account secondari come `Solo in backup (ARCHIVED_ONLY)` sui PC con un solo account.
- **Rotazione Snapshot Immune a Letture Concorrenti (`config_store.py`, `backup_engine.py`, `ui.py`)**:
  - `load_manifest_if_exists` è ora in sola lettura per default (`allow_recovery=False`), evitando side-effect durante l'apertura della scheda *Ripristina* a backup attivo.
  - Introdotti `mark_rotation_active`/`unmark_rotation_active` e `recover_interrupted_rotation_if_needed` (invocato solo a freddo in `start_scan` e all'avvio di `run_backup`), con recupero completo anche di eventuali `_OldCurrent_Tmp` rimasti orfani.
- **Risoluzione Conflitti Minecraft & Discovery Senza Sovrapposizioni (`ui.py`, `discovery.py`)**:
  - In `_resolve_conflicts_modal` (`clone_mc_and_pull`), i mondi Minecraft la cui duplicazione fallisce vengono ora anche deselezionati (`selected = False`) così il backup post-sync non sovrascrive mai `Corrente` in presenza di più conflitti.
  - Controllo globale `_overlaps_seen_path` direttamente in `SaveDiscovery._add_entry`, garantendo zero sovrapposizioni padre/figlio tra percorsi INI (Fase 3) e `Documents\My Games` / `SEED_FOLDERS` (Fase 4).
  - Rafforzato il test di rollback `_rotate_snapshots` e aggiunti 5 nuovi test di regressione dedicati (**42/42 test** automatici).

---

## [1.7.0] - 2026-11-21

### Fix Critici, Sicurezza FS Windows & Hardening Completo (23 bug risolti)
- **Sync Pull UI & Ciclo Eventi (`ui.py`)**:
  - Importato `_cross_pc_match_keys` in `ui.py` risolvendo il `NameError` su `SYNC_PULL_DONE` che bloccava `_poll_events` e lasciava `_is_busy = True`.
  - Avvolto `_poll_events` in `try ... except ... finally` così il timer `after(55, _poll_events)` non si arresta mai in caso di eccezioni impreviste.
  - Corretto `SYNC_PULL_DONE` su risultati vuoti (`not results_list`): non avvia mai `run_backup_after` e riporta un errore esplicito; ripristinato lo stato `busy` se l'utente declina il backup su spazio disco ridotto.
  - In `Sincronizza PC ⇄`, *"Estrai 'Solo in backup'"* (`pull_archived`) estrae ora esclusivamente le voci `backup_only`; nella risoluzione conflitti Minecraft (`clone_mc_and_pull`), i mondi la cui duplicazione fallisce vengono esclusi dallo scaricamento per impedire sovrascritture.
  - Allineati i livelli di log (`WARN`/`WARNING`/`ERROR`) per il conteggio e il filtro *"Solo Avvisi/Errori"*, gestiti gli errori fatali di ripristino in `_handle_restore_done` (stato rosso) e aggiunta la conferma di chiusura finestra anche durante un ripristino attivo.
- **Portabilità Multi-PC, Multi-Account & Minecraft Bedrock (`path_utils.py`, `config_store.py`, `backup_engine.py`, `grouping.py`)**:
  - `extract_game_dir_relative_tail` scarta ora `\games\com.mojang`, i percorsi tokenizzati utente (`%APPDATA%`, `%LOCALAPPDATA%`, `%DOCUMENTS%`, ecc.) e `C:\Users\...` prima del match generico `\games\`, eliminando le collisioni tra `Minecraft Bedrock`, `2Minecraft Bedrock`, `Shared` e `Legacy UWP`.
  - Supporto completo del registro di Windows per rilevare Steam e rimappatura automatica su `decode_portable_path` anche per `%PROGRAMFILES_X86%\Steam\userdata\<acc>\<appid>` e librerie giochi spostate.
  - Pre-riserva degli `entry_id` esatti in `merge_entries` e `run_backup` prima del matching fuzzy cross-PC, evitando che account Steam secondari o XUID Bedrock multipli sullo stesso PC possano rubarsi l'ID o sovrascriversi a vicenda.
  - Normalizzato il suffisso `(Ubisoft Connect)` in `grouping.py`.
- **Protezione Giunzioni NTFS Windows & Target Ripristino (`path_utils.py`, `restore_engine.py`, `backup_engine.py`, `discovery.py`, `minecraft_utils.py`)**:
  - Introdotti `is_reparse_or_link` (riconosce symlink e giunzioni NTFS `mklink /J` senza falsi positivi sui segnaposto cloud OneDrive Files On-Demand) e `make_copytree_ignore` in tutti i walker di scansione, backup, pruning e clonazione, prevenendo cancellazioni fuori scope e loop ricorsivi.
  - Validazione rigorosa `_is_valid_original_restore_target` in `restore_snapshot_entries`: rigetta `source_path` vuoti, relativi, radici disco (`C:\`) e cartelle di sistema Windows prima di estrarre o eseguire il pruning.
  - Gestito `OSError` su `safety_parent.mkdir`, disabilitato il full pruning su archivi parziali con `warnings`, isolati gli override di destinazione per singola voce in `sync_pull_entries_from_current`, e derivato `mtime_ns` reale da `ZipInfo.date_time` con pulizia `*.tmp.zip` garantita in `import_legacy_zip_subfolder_to_current`.
- **Integrità Backup, Rotazione Atomica & Rimozione Cross-PC (`backup_engine.py`, `config_store.py`)**:
  - Se la creazione ZIP, la rinomina o la verifica SHA-256 di un gioco fallisce durante il backup, l'eventuale archivio precedente valido in `Corrente` viene preservato e ri-verificato anziché scomparire.
  - Rotazione `_rotate_snapshots` non distruttiva con parcheggio temporaneo di `Precedente_N` e rollback in ordine inverso su `OSError`; recupero automatico `_InCorso -> Corrente` anche in `load_manifest_if_exists`.
  - `remove_entry_from_current_backup` supporta il matching fallback cross-PC tramite `source_path` e rimuove il contenitore legacy Minecraft quando restano solo file non-mondo (es. `desktop.ini`); `save_custom` adotta l'`entry_id` cross-PC da `Corrente/manifest.json`.
  - `analyze_entries` interrompe subito su `cancel_event` senza produrre falsi `SyncState.IN_SYNC` né inquinare `sync_baselines`, e aggiorna/ripulisce sempre i metadati `in_current_backup`.
- **Discovery INI/Goldberg & Euristica (`discovery.py`)**:
  - `_sanitize_ini_save_target` rigetta radici disco, antenati della cartella di gioco, cartelle di sistema e radici condivise multi-gioco (es. `%APPDATA%`, `Public\Documents\Steam\CODEX` senza AppID).
  - Scansione a due passaggi sulle cartelle gioco (configurazioni esplicite INI/Goldberg prima delle sottocartelle portatili generiche), controllo sovrapposizione antenato/discendente `_overlaps_seen_path` e skip case-insensitive di `my games` / launcher noti nell'euristica.
- **Concorrenza, Thread-Safety & Parsing Difensivo (`config_store.py`, `icon_manager.py`, `models.py`, `steam_resolver.py`, `app.py`)**:
  - Scritture atomiche thread-safe (`_CONFIG_IO_LOCK` + file temporaneo univoco + retry `os.replace`) in `ConfigStore`; snapshot immutabili nei worker di scansione/backup/ripristino con salvataggio su main thread; guardie `_is_busy` sui controlli UI e invalidazione differita della cache `PhotoImage`/`CTkImage` su main thread in `IconManager`.
  - Parsing difensivo contro valori `null`/malformati in `models.py`, `config_store.py`, `steam_resolver.py`, `backup_engine.py`, `restore_engine.py`; join del thread di installazione dipendenze in `app.py` se lo splash viene chiuso durante l'avvio.
  - Suite di test estesa a **37/37 test** automatici (inclusi test reali su giunzioni NTFS `mklink /J`, `_poll_events`, multi-edizione Bedrock, multi-account, rotazione con rollback e concorrenza).

---

## [1.6.1] - 2026-11-21

### Bugfix & Hardening Logico
- **Multi-Account Steam & Multi-XUID Minecraft Bedrock sullo stesso PC**:
  - `canonical_portable_path` preserva ora l'`<account_id>` di Steam (`%STEAM_USERDATA%\<acc_id>\<appid>`) aggiungendo la chiave agnostica `steam_userdata::<appid>` come fallback cross-PC in `_cross_pc_match_keys`.
  - `merge_entries` deduplica le cartelle locali scoperte sul PC corrente solo tramite percorso locale normalizzato (`normalize_path_key`), evitando che account Steam secondari o XUID Bedrock multipli sullo stesso PC vengano scartati.
- **Rilevamento Conflitti Multi-PC & Resilienza Rotazione**:
  - `analyze_entries` verifica anche l'impronta SHA-256 locale (`_compute_local_files_signature`) rispetto alla baseline quando un file non più recente viene modificato in-place a parità di dimensione, garantendo il rilevamento di `SyncState.CONFLICT`.
  - `_rotate_snapshots` esegue il rollback automatico `Precedente_1 -> Corrente` se la rinomina finale `_InCorso -> Corrente` fallisce, e `run_backup` recupera automaticamente `_InCorso` se `Corrente` risulta assente con un manifest valido in `_InCorso`.
  - `_handle_backup_done` aggiorna `SyncState.IN_SYNC` e `sync_baselines` solo se la rotazione (`report.rotated`) è andata a buon fine.
- **Ripristino, Rimozione Voci e Portabilità Percorsi**:
  - Corretto l'import di `get_machine_id` in `restore_engine.py` per `import_legacy_zip_subfolder_to_current`.
  - In `_prune_orphaned_target_files`, il rilevamento di `.exe`/`.dll` (`has_executables`) avviene ora prima del filtro `restored_rel_norm`, preservando i file extra anche quando l'eseguibile faceva parte del backup stesso.
  - `remove_entry_from_current_backup` supporta ora l'eliminazione di singoli mondi virtuali espansi da archivi legacy monolitici Minecraft.
  - `_remove_custom_entry` con opzione `"Solo dalla lista (Mantieni ZIP)"` imposta `ignored=True` in configurazione evitando che la voce riappaia alla scansione successiva.
  - `get_windows_roots` fornisce sempre un fallback assoluto per `%ONEDRIVE%` anche sui PC privi di OneDrive, e `_run_restore_in_app` sincronizza lo stato `_is_busy` evitando operazioni concorrenti tra ripristino e backup/scansione.
  - Corretto il badge `Tempo stimato (LZMA)` in `_update_summary`, il popolamento dimensioni sui mondi Minecraft clonati e la suite di test (**29/29 test**).

---

## [1.6.0] - 2026-11-16

### Aggiunto e Migliorato
- **Scansione euristica potenziata e discovery ampliata**:
  - Supporto completo per **`2Minecraft Bedrock`** (`Users\...\games\com.mojang\minecraftWorlds`), inclusi cloni di sicurezza e riconoscimento cross-PC tra mondi standard e secondari.
  - Rilevamento dedicato per **Ryujinx**, **Godot** (`app_userdata`) e **Ren'Py**, più split intelligente per cartelle di studio (`LocalLow`, `Saved Games`) che evita di spezzare giochi singoli con sottocartelle `Saved`, `SaveGames` o slot numerici (`0`, `remote`).
  - Esplorazione euristica profonda (profondità fino a 3 livelli, fino a 450 elementi per radice) con filtro anti-rumore per cache, Sentry/crash dump, log e launcher già gestiti (`citra-emu`, `azahar`, `prismlauncher`, `modrinthapp`).
  - Auto-promozione da segnali forti (`steam_autocloud.vdf`, Steam64 ID, Unreal `Saved/SaveGames`, `ConnectedStorage`) e conferma automatica dei candidati già presenti in `Corrente/manifest.json` su un nuovo PC.
- **Integrità Backup & Sync Multi-PC**:
  - Pulizia automatica sicura (`_prune_orphaned_target_files`) dopo ripristino o sync pull verificato per rimuovere residui obsoleti LevelDB (`*.ldb`, `*.log`, `MANIFEST-*`, `CURRENT`), SQLite WAL/SHM/journal, lock e file orfani (preservando sempre eventuali `.exe`/`.dll`).
  - Rilevamento bidirezionale dei conflitti Multi-PC (`⚠ Conflitto Multi-PC`), filtro **`Da sincronizzare`**, modal di risoluzione conflitti con scelta per voce (mantieni remoto, mantieni locale o clonazione automatica **`Tieni entrambi i mondi`** per mondi Minecraft Java/Bedrock/2Minecraft Bedrock).
  - Rilevamento accurato `LOCAL_NEWER` / `BACKUP_NEWER` basato su timestamp anche per file di grandi dimensioni sopra il budget pre-flight di hashing.
- **Bugfix & Test**:
  - Corretti l'aggiornamento della mappa `_entries_by_id` dopo il backup, la registrazione baseline dopo `SYNC_PULL_DONE` per percorsi cross-PC, l'etichetta unificata per `launcher_saves`, l'invalidazione cache variabili ambiente `ProgramFiles` e i controlli nel modal conflitti.
  - Suite di **26 unit/integration test** in `tests/test_backup_app.py` (compresi test dedicati a pruning Bedrock/SQLite, grandi file, euristica e parità clone/sync UI).

---

## [1.5.0] - 2026-11-16

### Aggiunto
- **Pacchetto standalone Windows (`--onedir`)**: distribuzione portatile con `GameSaveVault.exe` e `_internal\`, percorsi dati (`config.json`, cache AppID e icone) risolti dinamicamente rispetto alla directory dell'eseguibile o dei sorgenti.
- **Gestione per singolo mondo Minecraft**: isolamento dei mondi **Minecraft Bedrock** (con mappatura XUID cross-PC e `Shared`), **Minecraft Java**, istanze launcher (`PrismLauncher`, `ModrinthApp`, `CurseForge`) e **Legacy UWP**, oltre alla migrazione automatica degli archivi legacy multi-mondo in backup per singolo mondo.

---

## [1.4.0] - 2026-11-15

### Rendering Single-Surface (Zero Righe Nere allo Scrollbar Drag), Filtri Multi-Selezione, Pausa/Riprendi, ETA & Dialoghi In-App
- **Rendering Tabella Single-Surface su `tk.Canvas` (Zero `HWND` figli, zero righe nere allo scorrimento rapido)** (`game_save_backup/ui.py`, `game_save_backup/icon_manager.py`):
  - Eliminati tutti i frame/label figli Win32 (`HWND`) dentro `_table_canvas` e `_header_canvas` e sostituiti con il disegno diretto in display-list sul `tk.Canvas` tramite card arrotondate `PhotoImage` 2x-supersampled in cache (`make_rounded_card_pil` / `get_card_photo`).
  - Trascinando rapidamente la barra di scorrimento verticale o la rotellina non viene più invocata `MoveWindow`/`ScrollWindowEx` su centinaia di finestre figlie di Windows, rendendo fisicamente impossibili le righe nere di tearing.
- **Pannello `Info` arrotondato e allineato al pixel con `Info` e `Ignora`** (`game_save_backup/ui.py`):
  - Il contenitore inline `Info` usa ora una card arrotondata (`radius=10`) con bordo e barra laterale coerenti con il resto dell'app.
  - I pulsanti **`Copia`** (`58 px`) e **`Chiudi ✕`** (`80 px`) del pannello `Info` sono ancorati esattamente alle stesse coordinate orizzontali `X` dei pulsanti **`Info`** (`58 px`) e **`Ignora`/`Rimuovi`/`Elimina`** (`80 px`) della riga soprastante (`0 px` di scarto).
- **Etichette `Destinazione:` e `Cerca:` concise e allineate**:
  - Sostituita la dicitura verbosa `"Destinazione (+2 prec.):"` con **`"Destinazione:"`** (`colonna 0`, riga 1) e aggiunta l'etichetta **`"Cerca:"`** (`colonna 0`, riga 2) davanti alla barra di ricerca, così entrambe le barre di input sono chiaramente identificate e partono dalla stessa coordinata `X`.
- **Menu Filtri a selezione multipla con grafica coerente (`Filtri: Tutti ▾`)**:
  - Sostituito il menu a scelta singola con un menu dropdown arrotondato integrato nell'app (`_toggle_filter_menu`, `corner_radius=12`) che permette di selezionare **più etichette contemporaneamente** (`Selezionati`, `Ufficiali`, `Emulatori`, `Cartella Gioco`, `Sistema`, `Candidati`, `Personalizzati`, `Solo in backup`, `Con problemi / Pesanti`) mostrando il conteggio in tempo reale per ciascuna etichetta e il pulsante rapido `Tutti (Azzera)`.
- **Pausa / Riprendi (`Pausa ⏸` / `Riprendi ▶`), Interruzione Sicura e Dialoghi In-App coerenti**:
  - Sostituiti i popup di sistema Windows (`messagebox`) con modali in-app coerenti col tema (`_show_in_app_modal`).
  - Riscritto l'avviso sulle **cartelle pesanti (`> N MB`)** con spiegazione chiara e 3 scelte esplicite: **`Includi tutto e avvia`**, **`Salta pesanti e avvia`** (deseleziona automaticamente solo le cartelle oltre soglia e avvia subito il backup degli altri giochi) e **`Non avviare (Controlla lista)`**.
  - Aggiunta la possibilità di **mettere in pausa e riprendere il backup** (`pause_event` in `BackupEngine`) senza perdere alcun progresso e spiegato chiaramente cosa accade se si interrompe il backup (rimozione della sola cartella temporanea `_InCorso` lasciando intatti i salvataggi originali dei giochi, `Corrente` e `Precedente_*`).
- **Stima del tempo di backup prima e durante l'esecuzione (`⏱ Tempo stimato` / `Trascorso • Rimanente`)**:
  - Riorganizzata la barra inferiore di stato e avanzamento: mostra già **prima** di avviare il backup il tempo stimato (`⏱ Tempo stimato (ZIP/LZMA): ~...`) calcolato in base a dimensioni, numero file e archivi invariati, e **durante** il backup aggiorna in tempo reale tempo trascorso, tempo rimanente stimato e percentuale sopra la barra di avanzamento a larghezza piena.
- **Sincronizzazione Salvataggi Multi-PC (`Sincronizza PC ⇄`) e Compatibilità Totale tra PC diversi** (`game_save_backup/path_utils.py`, `game_save_backup/config_store.py`, `game_save_backup/backup_engine.py`, `game_save_backup/restore_engine.py`, `game_save_backup/ui.py`):
  - **Rimappatura automatica dei percorsi tra PC diversi**: rimappa automaticamente i percorsi con nomi utente Windows differenti (`C:\Users\<AltroUtente>\...`), account/dischi Steam `userdata\<account>\<AppID>` differenti e librerie/dischi di installazione giochi differenti (es. `G:\Giochi\<Gioco>\SaveData` su PC 1 ↔ `D:\Games\<Gioco>\SaveData` su PC 2).
  - **Riconciliazione `entry_id` e tutela dei giochi esclusivi di altri PC**: i giochi presenti su più PC vengono riconosciuti come la stessa voce senza mai creare duplicati in `Corrente`, mentre i giochi installati solo su un altro PC compaiono come `Solo in backup (da <PC>)`, vengono preservati e ri-verificati automaticamente in `Corrente` ad ogni backup e mantengono intatto il loro percorso in `config.json`.
  - **Rilevamento stato sincronizzazione (`SyncState`) e pulsante `Sincronizza PC ⇄`**: confronta file, timestamp (`mtime_ns`) e hash `SHA-256` tra il PC attuale e `Corrente/manifest.json`, evidenziando i salvataggi più recenti provenienti da un altro PC (`⬇ Backup più recente`), quelli più recenti sul PC locale (`⬆ Locale più recente`) e quelli già allineati (`✓ Sincronizzato`), con filtro dedicato `"Da sincronizzare"` e protezione anti-sovrascrittura prima del backup.

---

## [1.3.0] - 2026-11-15

### Refactoring Interfaccia, Gerarchia Controlli & Dettagli Inline
- **Barra superiore unificata (`corner_radius=12`)** (`game_save_backup/ui.py`, `game_save_backup/icon_manager.py`):
  - Rimosso il riquadro laterale rettangolare in alto a sinistra e integrati emblema vettoriale (`28x28` + icona finestra taskbar `64x64`), nome **GameSaveVault**, schede di navigazione (`Salvataggi`, `Aggiungi`, `Ripristina`, `Librerie`, `Impostazioni`) e badge stato backup `Corrente` / PC in un'unica barra coerente con gli angoli arrotondati delle card.
- **Nuova gerarchia pulsanti e allineamenti** (`game_save_backup/ui.py`):
  - Spostato il pulsante principale **Avvia Backup e Verifica** in alto nella barra operativa della schermata `Salvataggi`, allineato esattamente sopra i controlli **`Cambia...` / `Apri`** e **`Sel. tutti` / `Desel. tutti`**.
  - Separato il pannello **Log & Problemi** in un cassetto comprimibile in basso (`Log & Problemi (N) ▸`, che si illumina in ambra in caso di avvisi o errori), lasciando massimo spazio verticale alla lista giochi.
  - Migliorata e uniformata la palette semantica dei pulsanti (`#16A34A` azione backup, `#2563EB` navigazione/scansione/espansione, slate neutro per azioni di utilità).
- **Pulsanti di riga arrotondati e allineati al pixel (`196 px`)**:
  - Sostituiti i vecchi blocchi rettangolari con pillole arrotondate anti-aliased opache (`Apri` `54px`, `Info` `52px`, `Ignora`/`Rimuovi`/`Elimina` `80px`, più `Espandi (N) ▸` / `Riduci ▾` largo esattamente `196 px`) allineate al singolo pixel tra header gruppo, righe singole e sottorighe.
- **Scorrimento Orizzontale (asse X) & Marquee automatico al passaggio del mouse**:
  - Ridimensionando la finestra fino a `780×560` (o allargando le colonne con `⋮`), compare automaticamente la scrollbar orizzontale sincronizzata (anche con `Shift + Rotellina`) che sposta insieme intestazioni e righe.
  - Rimossa la dicitura testuale `(trascina ⋮ per ridimensionare)` dall'intestazione `Percorsi salvataggi` e aggiunto lo scorrimento fluido automatico (*hover marquee*) sui percorsi e nomi che superano la larghezza della cella.
- **Menu espansi gerarchici & Spunta a tre stati (tri-state)**:
  - Le voci espanse di un gruppo mostrano ora chiaramente la propria natura di elementi annidati tramite cornice blu collegata al padre, barra verticale sinistra, rientro delle spunte e connettori ad albero **`├─` / `└─`**.
  - Aggiunta la spunta intermedia con trattino (`—`) sull'intestazione del gruppo quando solo una parte delle sottovoci è selezionata.
- **Dettagli `Info` inline apribili/richiudibili sulla riga**:
  - Premere `Info` (o cliccare su nome/percorso/stato) apre un pannello dettagli direttamente sotto la riga selezionata con pulsanti **Copia percorso** e **Chiudi ✕**; ripremere `Info` sulla stessa riga lo richiude immediatamente.

---

## [1.2.0] - 2026-11-15

### Unico Launcher senza terminale, Zero Lag su Ingrandisci/Ripristina & Icone 68x40
- **Unico launcher diretto senza terminale (`Avvia GameSaveVault.pyw`)**:
  - Rimossi i launcher ridondanti e mantenuto il solo **`Avvia GameSaveVault.pyw`**, associato nativamente a `pyw.exe` / `pythonw.exe` (sottosistema GUI di Windows: non apre né fa lampeggiare mai il prompt dei comandi e imposta `sys.dont_write_bytecode = True`).
- **Tabella nativa Zero-Lag (Ingrandisci / Ripristina in basso istantanei e scroll a 120 FPS)** (`game_save_backup/ui.py`):
  - Sostituiti i ~480 widget `CTkCanvas` della lista principale con un `tk.Canvas` nativo e righe `tk.Frame` / `tk.Label` senza callback Python `<Configure>` per singola cella: cliccare **Ingrandisci** o **Ripristina in basso** ridimensiona la finestra istantaneamente (`< 3 ms`) senza alcun lag.
  - **Nomi e percorsi mai troncati + Colonne ridimensionabili (`⋮`)**: rimosso ogni troncamento `…` sui titoli dei giochi e sui percorsi di salvataggio; aggiunte maniglie trascinabili **`⋮`** nell'intestazione (`Gioco / App`, `Percorsi salvataggi`, `Dim.`, `Stato`) per allargare o stringere liberamente le colonne con il mouse.
  - **Allineamento e pulsanti uniformi**: larghezze colonna bloccate al pixel tra intestazione, gruppi, righe singole e sottorighe; pulsanti `Apri`, `Info`, `Ignora`/`Rimuovi`/`Elimina` uniformati e pulsante `Espandi (N) ▸` / `Riduci ▾` calibrato sulla stessa identica larghezza complessiva.
- **Icone più grandi (`68x40` px), senza righe nere allo scroll e copertura completa** (`game_save_backup/icon_manager.py`):
  - **Eliminazione riga nera durante lo scroll veloce**: le icone vengono ora composte su sfondo `RGB` opaco (`#1B263B` / `#F8FAFC`) anziché `RGBA` con maschera di trasparenza a 1-bit di Windows, eliminando qualsiasi artefatto grafico durante lo scorrimento rapido.
  - **Copertura icone per tutti i giochi (54/54 titoli di gioco)**: oltre alla cache Steam e al CDN diretto, `IconManager` ora interroga la **Steam Store Search API** (risolvendo gli asset con hash di **Forza Horizon 6**, **RIDE 6**, **Upload Labs**, **Little Friends: Puppy Island**), legge gli splash/loghi locali dai dischi di installazione (`G:\Fortnite`, `G:\Forza Horizon 6`, `G:\XboxGames\Minecraft for Windows`, `G:\RIDE 6`) e scarica le copertine da **Wikipedia REST API** per i titoli non-Steam/console (**Mario Kart 8 Deluxe**, **Super Mario 3D Land**, **PC Building Simulator 2**).

### Separazione Cartelle Studio, Nomi Reali Giochi & Recupero Vecchi Backup
- **Divisione automatica delle cartelle Studio/Publisher nei singoli giochi** (`game_save_backup/discovery.py`):
  - Cartelle contenitore come `CD Projekt Red`, `Colossal Order`, `Red Dot Games`, `Frontier Developments`, `Daedalic Entertainment GmbH`, `Epic Games Publishing`, `Flashbulb`, `Genesz`, `Animal Shelter Team`, `Dry Cactus`, `Ndemic Creations`, `Playsport Games`, `Redbeet Interactive`, `Squad`, `TDR`, `The Irregular Corp`, `mkarpenko`, `Studio14b` (oltre alla struttura standard Unity `LocalLow\<Studio>\<Gioco>`) vengono ora espanse nei singoli giochi figli.
  - In questo modo **`CD Projekt Red` non appare più separato da `Cyberpunk 2077`**, ma tutti i 5 percorsi di `Cyberpunk 2077` (`Public/CODEX`, `Public/RUNE`, `Documents`, `AppData/Local`, `Saved Games`) confluiscono in un'unica scheda **`Cyberpunk 2077`**, mentre `Colossal Order` viene diviso correttamente in **`Cities: Skylines`** e **`Cities: Skylines II`**, e `Red Dot Games` in **`Car Mechanic Simulator 2018`** e **`Car Mechanic Simulator 2021`**.
  - Escluse cartelle di telemetria/crash o launcher privi di salvataggi (`REDEngine`, `GOG.com`, `KSPLauncher`) e profili `VALVE` vuoti con solo `SteamUserID.cfg`.
- **Catalogo nomi canonici + AppID Steam per codename e cartelle grezze** (`game_save_backup/grouping.py`):
  - Mappati oltre 70 codename e cartelle tecniche ai veri titoli dei giochi (con copertina Steam automatica): `motogp20`..`motogp24` → **MotoGP 20..24**, `ride4`..`ride6` → **RIDE 4..6**, `GSS2` → **Gas Station Simulator** (`1149620`), `Goat2` → **Goat Simulator 3** (`850190`), `3353` (`Goldberg UplayEmu`) → **Watch Dogs: Legion** (`2239550`), `VACE\1511630` → **TrackDayR** (`1511630`), `CarDealerSimulator` → **Car Dealer Simulator** (`2404880`), `PCBS2`/`PBS2` → **PC Building Simulator 2**, `AcTools Content Manager` → **Assetto Corsa** (`244210`), `PresidentSim` → **I Am Your President** (`844980`), ecc.
- **Scansione dischi secondari (`G:\`, `I:\`) ed emulatori console (Yuzu / Citra)**:
  - Rilevamento automatico dei dischi secondari con giochi installati (`G:\`, `I:\`).
  - Aggiunto supporto automatico per **Nintendo Switch (Yuzu)** (`AppData\Roaming\yuzu\nand\user\save`, con riconoscimento TitleID per **Mario Kart 8 Deluxe** e **Little Friends: Puppy Island**) e **Nintendo 3DS (Citra)** (`AppData\Roaming\Citra\sdmc\Nintendo 3DS`, incluso **Super Mario 3D Land**).
- **Recupero salvataggi di giochi disinstallati dai vecchi archivi `.zip` (`OneDrive\Data`)** (`game_save_backup/restore_engine.py`):
  - Analizzati gli archivi storici in `%ONEDRIVE%\Data` e recuperati automaticamente in `Corrente` (con verifica CRC32 + SHA-256) i salvataggi dei giochi disinstallati presenti solo nei vecchi backup: **PC Building Simulator 2** (`PBS2/`, 6 file `.binary`, unito sotto la scheda `PC Building Simulator 2` come `Solo in backup`) e **F1 22 (Public/CODEX - 1692250)** (8 file, unito sotto la scheda `F1 22` come `Solo in backup`).

---

## [1.1.0] - 2026-11-15

### Interfaccia, UX & Tema
- **Tema Scuro ad alto contrasto (default)**: palette dedicata (`Dark`, con possibilità di scegliere `Light` o `System` dalle Impostazioni), contrasto migliorato sulla barra intestazione colonne (`Sel | Icona | Gioco / App | Percorsi salvataggi | Dim. | Stato | Azioni`) e sulle righe.
- **Navigazione a schermate interne (senza popup)**: introdotta barra laterale con 5 viste integrate nella finestra principale (`Salvataggi`, `Aggiungi cartella`, `Ripristina`, `Cartelle Giochi`, `Impostazioni`), cassetto inline per i dettagli di una voce e banner inline per i risultati del backup (le finestre di dialogo restano solo per le conferme critiche/distruttive).
- **Raggruppamento per gioco** (`game_save_backup/grouping.py`): i giochi con più cartelle di salvataggio (es. `AppData/Roaming` + `Documents/My Games`, oppure `Steam userdata` + `CODEX`/`RUNE`/`Goldberg`) vengono uniti in un'unica scheda espandibile con spunta di gruppo e dettagli espandibili per singolo percorso.
- **Icone e copertine giochi** (`game_save_backup/icon_manager.py`): aggiunta generazione di badge/emblemi grafici con Pillow e download/cache automatica delle copertine Steam ufficiali (`data/icons_cache/`) partendo prima dalla cache locale di Steam.

### Portabilità Multi-PC & Impostazioni
- **Portabilità percorsi Windows** (`game_save_backup/path_utils.py`): `config.json` e `manifest.json` salvano i percorsi noti con segnaposto portatili (`%APPDATA%`, `%LOCALAPPDATA%`, `%LOCALLOW%`, `%DOCUMENTS%`, `%SAVED_GAMES%`, `%PUBLIC_DOCS%`, `%ONEDRIVE%`, `%USERPROFILE%`).
- **Profili per singolo PC (`machine_overrides`)**: impostazioni specifiche come la cartella di destinazione e le `Cartelle Giochi` vengono associate al nome del PC corrente, così la stessa cartella su OneDrive può essere aperta da più PC senza conflitti.
- **Rimappatura automatica in ripristino**: ripristinando su un nuovo PC un backup creato su un altro utente Windows, i percorsi vengono adattati automaticamente al profilo utente del PC attuale.
- **Bootstrap migliorato**: `app.py` installa automaticamente all'avvio sia `customtkinter` che `Pillow` se mancanti; `avvia.bat` usa `python -B` (evitando cartelle `__pycache__` in OneDrive) e supporta il launcher `py -3`.
- **Nuove Impostazioni**: tema grafico, toggle raggruppamento, toggle download icone, preset rapidi destinazione (`OneDrive\Data`, `Documenti PC`, `Portatile`), numero backup precedenti conservati (`1`–`5`, default `2`), toggle scansione euristica, gestione individuale/globale delle voci ignorate, pulizia cache icone, esporta/importa configurazione JSON.

---

## [1.0.0] - 2026-11-15

### Rilascio iniziale
- **Motore di ricerca automatica** (`game_save_backup/discovery.py`):
  - Ufficiali: Steam `userdata` (tutti gli AppID presenti), Ubisoft Connect, Xbox/Store (`Packages\...\SystemAppData\wgs`), `Minecraft Bedrock\Users`, `.minecraft\saves`, PrismLauncher, ModrinthApp, CurseForge.
  - Standalone / DRM-Free / SteamEmu: `Goldberg SteamEmu Saves`, `GSE Saves`, `Goldberg EOS Emu Saves`, `Goldberg UplayEmu Saves`, `SmartSteamEmu`, `EMPRESS`, `Public\Documents\Steam` (`CODEX`, `RUNE`, ecc.), `OnlineFix`, `FLT`, `SKIDROW`, `CPY_SAVES`.
  - Salvataggi portatili nelle cartelle di installazione giochi (`steam_settings/local_save.txt`, `configs.user.ini`, `ALI213.ini`, `3DMGAME.ini`, `SmartSteamEmu.ini`, `steam_emu.ini`, `codex.ini`, `rune.ini`, `flt.ini`, sottocartelle `ALI213`, `3DMGAME`, `Profile`, `Saves`, ecc.).
  - Lista base iniziale + scansione euristica (`Candidato`) con esclusione automatica delle cartelle di sistema/browser.
- **Risoluzione nomi Steam AppID** (`game_save_backup/steam_resolver.py`): lettura dei file `appmanifest_*.acf` locali e lookup opzionale online con cache offline (`data/appid_cache.json`).
- **Motore di backup, rotazione e verifica** (`game_save_backup/backup_engine.py`):
  - Cartella fissa `Corrente` + rotazione sicura degli storici precedenti (`Precedente_1`, `Precedente_2`).
  - Compressione massima (`ZIP_DEFLATED` livello `9` o `LZMA` opzionale).
  - Verifica integrità completa post-compressione su ogni singolo file (`testzip()` CRC32 + verifica dimensione + verifica **SHA-256**), con auto-riparazione se un archivio precedente è danneggiato.
  - Conservazione automatica e visibilità in lista dei giochi non più presenti su PC (`Solo in backup`).
- **Ripristino guidato** (`game_save_backup/restore_engine.py`): ripristino da qualsiasi snapshot verso percorsi originali o personalizzati, copia di sicurezza `.pre_restore_*` opzionale, protezione zip-slip e verifica SHA-256 post-estrazione.
