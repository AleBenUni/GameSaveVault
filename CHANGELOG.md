# Changelog

## [1.11.0]
- Aggiunto controllo silenzioso all'avvio di nuove versioni su GitHub Releases con badge cliccabile nella barra superiore per aprire la pagina di rilascio nel browser.
- Aggiunto lo script locale `build.ps1` e i metadati versione dell'eseguibile Windows (`FileVersion`, descrizione e copyright).
- Aggiornata la pipeline di rilascio GitHub Actions con archivio invariante `GameSaveVault.zip`, note di rilascio estratte automaticamente dal changelog e checksum SHA-256 nelle note.
- Allineati i vincoli di dipendenza all'avvio automatico, il titolo della finestra di primo avvio e l'intestazione `User-Agent` delle richieste online alla versione corrente di GameSaveVault.

## [1.10.0]
- Aggiunto supporto ai launcher PC **EA App / Origin**, **Battle.net**, **Amazon Games**, **itch.io** e **Playnite** (rilevamento salvataggi, librerie di installazione, rimappatura percorsi e ripristino da `Program Files`).
- Aggiunto supporto agli emulatori **DuckStation** (PS1), **Xenia / Xenia Canary** (Xbox 360), **Vita3K** (PS Vita), **DeSmuME** e **melonDS** (Nintendo DS), **mGBA** (GBA), **Flycast** (Dreamcast) e **ScummVM**, sia standard sia portatili nelle cartelle librerie.
- Esteso il catalogo dei nomi riconosciuti per titoli EA/BioWare, Battle.net, Xbox 360 e PS Vita.
- Ripulito l'elenco dei filtri automatici rimuovendo voci strettamente locali e mantenuta l'inclusione di `assets/app_icon.ico` nel pacchetto.
- Aggiunti i workflow GitHub Actions per test automatici su ogni push/PR e build/rilascio automatico Windows su tag `v*`.

## [1.9.0]
- Aggiunto supporto multi-PC completo per Ubisoft Connect: rilevamento da Registro di Windows, rimappatura automatica tra UUID profilo/dischi diversi (inclusa la cartella `Ubisoft Connect`) e isolamento anti-cancellazione tra account differenti.
- Esteso il rilevamento portatile nelle cartelle librerie agli emulatori della famiglia Yuzu (Yuzu, Sudachi, Suyu, Eden), 3DS (Citra, Azahar, Lime3DS), Ryujinx, Dolphin (con controllo esplicito dei file di Dolphin) e PCSX2.
- Completata la traduzione Italiano/Inglese dei messaggi di stato e avanzamento di backup, scansione, sincronizzazione e ripristino, distinguendo chiaramente esiti riusciti, annullati e falliti.
- Consentito il ripristino ai percorsi originali e la sincronizzazione per i salvataggi Ubisoft Connect, Epic Games e GOG situati in `Program Files` e per percorsi su dischi secondari senza segnaposto portatili.
- Migliorato il rilevamento conflitti multi-PC su salvataggi di grandi dimensioni (oltre `96 MB` e oltre `8 MB`) e aggiornate automaticamente le baseline dopo un ripristino da `Corrente`.
- Rafforzata la sicurezza contro archivi ZIP anomali con limiti di lettura in streaming e obbligo della lista file nei manifest `v2`, oltre al blocco della sovrascrittura del file di configurazione bloccato durante l'esportazione.
- Impedita la creazione di manifest `Corrente` vuoti anche senza errori espliciti e bloccati i menu a tendina/filtri mentre una finestra modale è aperta.
- Migliorata l'affidabilità di chiusura, annullamento, timer, icone/titoli con parentesi multiple, filtri cache di Bedrock legacy e gestione delle destinazioni su dischi secondari.
- Adottata la licenza **GNU GPLv3**.

## [1.8.1]
- Escluse cartelle di cache, log e telemetria di Minecraft Bedrock anche se presenti dentro `Users\<XUID>` o `games\com.mojang`.
- Ripristino e importazione da archivi ZIP legacy compatibili anche con membri aventi prefisso `./`.
- Annullata la rotazione al primo backup se tutte le cartelle selezionate non contengono file salvabili, evitando snapshot `Corrente` vuoti.
- Riconosciute `Epic Games`, `GOG Games` e `GOG Galaxy\Games` nella rimappatura automatica dei salvataggi portatili tra PC diversi.
- Corretto il blocco della UI quando un backup avviato subito dopo la sincronizzazione trova il processo precedente ancora in chiusura.
- Mantenuto coerente il filtro del pannello log quando si cambia lingua partendo da una traduzione esterna.
- Conservato lo stato di avviso dei file non leggibili in scansione anche dopo l'annullamento di un backup.

## [1.8.0]
- Aggiunto supporto multi-lingua completo (Italiano e Inglese inclusi, modalità automatica su lingua di Windows e traduzioni esterne in `data/locales/*.json`).
- Introdotto rilevamento strutturale di Minecraft Bedrock Preview ed edizioni Bedrock future (GDK e UWP), con card separate, rimappatura XUID e filtro cache/log.
- Aggiunta euristica strutturale per launcher Minecraft Java non in lista, fork futuri di emulatori console e giochi UWP con salvataggi in `LocalState`/`RoamingState`.
- Estesa la profondità della scansione euristica a 4 livelli con riconoscimento delle varianti di giochi noti (`Preview`, `Beta`, `Demo`, ecc.) e filtro contro app Chromium/Electron.
- Aggiunto supporto a Epic Games Launcher, Rockstar Games Launcher, GOG Galaxy, Heroic Games Launcher, MultiMC, ATLauncher, GDLauncher, Lunar Client, Minecraft Dungeons e Minecraft Legends.
- Aggiunto supporto agli emulatori Azahar, Lime3DS, Sudachi, Suyu, Eden, Dolphin (GameCube/Wii), PCSX2, RPCS3, PPSSPP, Cemu e RetroArch.
- Ripulito l'elenco predefinito rimuovendo cartelle che contenevano solo log, cache o benchmark e disattivando la scansione automatica del duplicato storico `2Minecraft Bedrock`.
- Ripristino atomico con verifica completa SHA-256 prima di sovrascrivere i file locali e blocco delle collisioni di maiuscole/minuscole su Windows.
- Estesa la conservazione delle versioni precedenti da `1` a `10` snapshot e corretta la gestione delle baseline cambiando cartella di destinazione.
- Risolti problemi di blocco delle modali, avvio di backup senza giochi locali, stato conflitti dopo annullamento e isolamento multi-account.

## [1.7.3]
- Maggiore protezione dai lock temporanei di OneDrive e antivirus su configurazione e `manifest.json`, evitando di sovrascrivere dati di altri PC.
- Rafforzata la verifica SHA-256 nel ripristino, il blocco zip-slip e la gestione dei file di sola lettura.
- Esclusa la cartella di destinazione dei backup e le giunzioni NTFS dalla scansione per prevenire backup ricorsivi.
- Rilevamento automatico di `Documents` reindirizzato su OneDrive.
- Migliorata la gestione delle finestre modali, della chiusura app a rotazione in corso e delle etichette categorie (`Standalone / SteamEmu`).

## [1.7.2]
- Preservato l'account Steam esatto durante la rimappatura quando entrambi gli account esistono sullo stesso PC.
- Rimozione automatica delle copie temporanee parziali se una clonazione mondo o una copia `.pre_restore_*` fallisce a metà.

## [1.7.1]
- Conservato il nuovo archivio parziale verificato quando un file è bloccato e il precedente backup risulta mancante o corrotto.
- Rafforzato l'isolamento tra account Steam e XUID Bedrock diversi sullo stesso PC.
- Rimossa ogni interferenza tra lettura snapshot e rotazione dei backup in corso.
- Deselezionati automaticamente i mondi Minecraft la cui clonazione di sicurezza fallisce prima del backup post-sincronizzazione.

## [1.7.0]
- Risolto il blocco del ciclo eventi dopo il download dei salvataggi in `Sincronizza PC`.
- Protezione contro giunzioni NTFS, percorsi di ripristino non validi e sovrascrittura accidentale tra edizioni Bedrock diverse.
- Conservato l'archivio precedente valido in `Corrente` se la creazione o la verifica del nuovo backup fallisce.
- Rotazione snapshot sicura con ripristino automatico in caso di errore e recupero di `_InCorso`.
- Rilevamento di Steam tramite Registro di Windows e rimappatura automatica delle librerie giochi spostate.
- Scritture atomiche della configurazione e gestione più sicura dei file bloccati o malformati.

## [1.6.1]
- Supporto completo a più account Steam e più XUID Bedrock sullo stesso PC senza collisioni.
- Migliorato il rilevamento dei conflitti multi-PC anche su file modificati a parità di dimensione.
- Ripristino automatico in caso di rotazione interrotta e rimozione sicura di singoli mondi dagli archivi Minecraft precedenti.

## [1.6.0]
- Aggiunto rilevamento per Ryujinx, Godot e Ren'Py e miglioramento dello split per cartelle studio.
- Pulizia automatica sicura dei file residui di database LevelDB/SQLite dopo ripristino o sincronizzazione.
- Introdotto il rilevamento bidirezionale dei conflitti multi-PC con opzione per conservare entrambi i mondi Minecraft.
- Conferma automatica su un nuovo PC dei candidati già presenti nel backup `Corrente`.

## [1.5.0]
- Prima distribuzione portatile standalone Windows (`GameSaveVault.exe` con `_internal\`).
- Gestione isolata per singolo mondo Minecraft (Bedrock, Java, PrismLauncher, ModrinthApp, CurseForge e UWP).

## [1.4.0]
- Riscritta la tabella principale con rendering fluido senza artefatti durante lo scorrimento rapido.
- Aggiunti pausa e ripresa del backup, stima del tempo rimanente, filtri a selezione multipla e dialoghi integrati nell'app.
- Introdotta la sincronizzazione multi-PC con rimappatura automatica dei percorsi tra utenti, dischi e account diversi.

## [1.3.0]
- Barra superiore unificata, cassetto comprimibile per log e problemi e pannello dettagli integrato sotto la riga.
- Aggiunti scorrimento orizzontale sincronizzato, testo scorrevole al passaggio del mouse e caselle di gruppo a tre stati.

## [1.2.0]
- Avvio diretto senza finestra terminale tramite `Avvia GameSaveVault.pyw`.
- Colonne ridimensionabili, icone `68×40` senza sfarfallio e divisione automatica delle cartelle studio nei singoli giochi.
- Aggiunti nomi ufficiali dei giochi più comuni, scansione dischi secondari e supporto iniziale per Yuzu e Citra.

## [1.1.0]
- Tema scuro ad alto contrasto con supporto ai temi chiaro e di sistema e navigazione a 5 schermate.
- Raggruppamento dei salvataggi per gioco, icone e copertine giochi, percorsi portatili multi-PC e impostazioni integrate.

## [1.0.0]
Prima release di **GameSaveVault**.
- Scansione automatica dei salvataggi da piattaforme ufficiali, giochi standalone/portatili e cartelle standard di Windows.
- Risoluzione dei nomi Steam tramite manifest locali e cache offline opzionale.
- Backup in `Corrente` con rotazione degli snapshot precedenti, compressione ZIP/LZMA e verifica CRC32 + SHA-256.
- Ripristino guidato verso percorsi originali o personalizzati con copia di sicurezza opzionale e verifica SHA-256.

[1.11.0]: https://github.com/AleBenUni/GameSaveVault/compare/v1.10.0...v1.11.0
[1.10.0]: https://github.com/AleBenUni/GameSaveVault/compare/v1.9.0...v1.10.0
[1.9.0]: https://github.com/AleBenUni/GameSaveVault/compare/v1.8.1...v1.9.0
[1.8.1]: https://github.com/AleBenUni/GameSaveVault/compare/v1.8.0...v1.8.1
[1.8.0]: https://github.com/AleBenUni/GameSaveVault/compare/v1.7.3...v1.8.0
[1.7.3]: https://github.com/AleBenUni/GameSaveVault/compare/v1.7.2...v1.7.3
[1.7.2]: https://github.com/AleBenUni/GameSaveVault/compare/v1.7.1...v1.7.2
[1.7.1]: https://github.com/AleBenUni/GameSaveVault/compare/v1.7.0...v1.7.1
[1.7.0]: https://github.com/AleBenUni/GameSaveVault/compare/v1.6.1...v1.7.0
[1.6.1]: https://github.com/AleBenUni/GameSaveVault/compare/v1.6.0...v1.6.1
[1.6.0]: https://github.com/AleBenUni/GameSaveVault/compare/v1.5.0...v1.6.0
[1.5.0]: https://github.com/AleBenUni/GameSaveVault/releases/tag/v1.5.0
