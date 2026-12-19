# TC Sequencer (TCSeq)

Editor ed esecutore di sequenze di test per **TestCore**, di cui è un accessorio: sta nello stesso
repository, nella cartella `sequencer/`, e usa TestCore dalla cartella superiore. È ancora un
prototipo: serve a valutare la **UX dell'editor**. Il motore comanda gli strumenti solo
attraverso TestCore. Il banco della demo è il banco RF dello spec di
TestCore (vsg, sa, osc1, pm1..pm4, psu1, temp1) con un PA finto che comprime e satura. È
simulato da un driver di TestCore, `drivers/rfsim.py`: TCSeq non sa che è finto.
L'interfaccia è in inglese.

## Avvio

Doppio clic su `run.bat`, oppure:

```
.venv\Scripts\python run.py
```

Il `.venv` è della cartella `sequencer/` e non va in git (come log, stato, database e output dei
test: vedi `.gitignore`). Per crearlo da un clone:

```
python -m venv .venv
.venv\Scripts\python -m pip install PySide6-Essentials
```

TestCore non va installato: TCSeq lo prende dalla cartella superiore del repository e, se nessuno
risponde sulla porta, lo avvia da lì.

## File e cartelle

Due cartelle, due proprietari:

| Cartella | Contiene | Di chi è |
|---|---|---|
| `bench/` | `bench.json` (strumenti e driver, BenchVars, correzioni, interprete Python, script di report) e **un** `.tcseq`, il flow (prendere il banco, seriale, record nel DB, chiamata di `Entry`) | del **banco**: si prepara una volta, vale per tutti i prodotti che ci girano |
| `sequences/` | i file di sequenze di test `.tcseq`, uno per prodotto (con le sue sequenze, le FileVars, i passi Python) | del **prodotto** |

- `TCSEQ_BENCH` e `TCSEQ_SEQUENCES` spostano le due cartelle (per esempio su un disco di rete).
- Nella cartella `bench/` ci devono essere `bench.json` ed **esattamente un** `.tcseq`, il flow: altrimenti TCSeq non parte e dice cosa manca o cosa è di troppo.
- Flow e sequenze di test sono **file dello stesso tipo**, con lo stesso editor: il flow si
  riconosce dalla cartella e dal campo `kind` nel file (`flow`). Una sequenza di test non si può
  salvare in `bench/` né con il nome del flow.
- **Save** (Ctrl+S) salva **solo il file della sequenza che stai guardando**: il prodotto, o il flow
  se hai davanti una sequenza del flow. **Save all** (Ctrl+Alt+S) salva tutti i file modificati, e
  solo quelli. Il banco (`bench.json`) non è una sequenza: una BenchVar cambiata si salva con Save all.
- Un **asterisco** accanto al nome segna i file con modifiche non salvate: nell'albero delle sequenze,
  nel titolo, nelle intestazioni di Variables e nella barra di stato.
- **New** (Ctrl+N), **Open** (Ctrl+O) e **Save as** (Ctrl+Shift+S) valgono per la sequenza di test: il
  banco e il flow restano quelli caricati all'avvio, con le loro modifiche. Con una sequenza del flow
  a schermo Save as è disattivato. Un file nuovo al primo Save chiede il nome, in `sequences/`.
- Con modifiche non salvate, New e Open chiedono della sequenza di test; la chiusura elenca tutti
  i file modificati. Si può salvare, scartare o annullare.
- Se un file è cambiato sul disco dopo che TCSeq l'ha aperto (un editor, un altro TCSeq), prima di
  sovrascriverlo TCSeq chiede conferma.
- All'avvio si apre l'ultimo file usato (salvato con le scelte della GUI), oppure quello passato
  a `run.py` (`run.py sequences\rf_char.tcseq`); se non c'è, un file nuovo con `Entry` vuota.
- I file della demo (`bench/bench.json`, `bench/flow.tcseq`, `sequences/rf_char.tcseq`)
  sono generati da `tcseq/demo.py`; `python -m tcseq.files` li riscrive se mancano
  (`--overwrite` anche se ci sono). Il self-test usa una sua copia in `test_output/`, mai questi.

## TestCore

TCSeq raggiunge gli strumenti solo attraverso TestCore, con due connessioni:

- la **connessione di controllo**, di nome `tcseq`: motore e console mandano i comandi su questa,
  uno alla volta. Il run prende il banco (`BTAKE`). Se TCSeq muore, la connessione si chiude e
  TestCore mette in sicurezza tutti gli strumenti;
- la **connessione di osservazione**, su un thread: riceve subito gli eventi dei canali `bench` e
  `instrument`, anche durante un comando lungo.

**Due loop paralleli: GUI e motore.** Il motore (che esegue la sequenza e parla con TestCore)
gira nel suo thread (`tcseq/worker.py`), la finestra nel suo. Durante un comando lento (un `IINIT`,
una misura che dura secondi) la finestra resta usabile: il passo in esecuzione resta evidenziato,
e le viste si aggiornano quando finisce.
- Il motore fa una cosa alla volta: avanzare il run, Stop, una riga della console, un comando del
  pannello Instruments, `BINFO`, la connessione all'avvio. Quello che arriva mentre lavora
  aspetta il suo turno, così la connessione di controllo resta una sola sequenza di comandi.
- **Stop durante un comando lento** parte appena il comando finisce (il log lo dice: *Stop: after
  the step in progress*). Un comando che non risponde finisce comunque con il timeout di
  TestCore. La funzione di un passo Python invece viene terminata subito.
- Dopo F5 la barra di stato mostra *Starting* finché TestCore non risponde: in quel momento non
  si modifica e non si avvia un secondo run.

All'avvio TCSeq cerca TestCore sulla porta `TCSEQ_TC_PORT` (6399 se non è impostata):

- se nessuno risponde, lo **avvia** con un file di banco scritto dagli strumenti di `bench.json`
  (`logs/testcore_bench.cfg`) e il journal su file (`logs/testcore_journal.log`). Alla chiusura
  lo ferma con `SHUTDOWN`;
- se TestCore è già in esecuzione (avviato a mano, o rimasto da un TCSeq caduto), lo **usa così
  com'è** e lo lascia acceso.

Le risorse di ogni strumento sono quelle dichiarate da TestCore (`IRESOURCES`). Le differenze tra
`bench.json` e TestCore (uno strumento che manca o in più) vanno nel log. Uno strumento del
banco ha `driver` (un nome di driver di TestCore, oppure un file `.py`, relativo alla cartella
di TCSeq), `address` (facoltativo) e `options`, passate a `IADD` come `chiave=valore`. Il driver
riceve le options; per esempio `rfsim.py` legge `role`.

Che cosa fa TCSeq con gli eventi:

- **trip di una guardia** (`GUARD_FAULT`): vedi *Guardie* qui sotto. TCSeq non ferma niente:
  alza `TC.tripped` e decide la sequenza;
- **banco perso** mentre il run lo teneva, oppure **connessione con TestCore persa**: il run
  termina;
- `GUARD_SIGNAL` (guardia `DO NONE`) va nel tab Log; `FAULT` di uno strumento va nell'Output e nel
  tab Instruments.

### Guardie: TestCore fa la sicurezza, la sequenza decide il resto

Una guardia si arma con uno step **Command**, che manda a TestCore una riga così com'è (con
`{espressioni}`), per esempio:

```
IWATCH psu1 CURRENT 100 MAX={FileVars.i_max} DO "ISAFE vsg"
```

TestCore legge `psu1 CURRENT` ogni 100 ms. Oltre la soglia, oppure se la lettura non riesce:

1. esegue l'azione (`ISAFE vsg`: RF spenta);
2. blocca i comandi sugli strumenti finché qualcuno non conferma (`BCLEAR`);
3. manda l'evento.

TCSeq non ferma il run e non decide niente:

- nelle espressioni c'è **`TC.tripped`** (vero dal trip alla conferma) e **`TC.trip`** (la
  causa, per esempio `psu1 CURRENT: 0.87 > MAX 0.6 at 12:21:54`). Sono in sola lettura;
- uno step che manda un comando a uno strumento mentre il trip non è confermato finisce
  **Tripped**: TestCore non l'ha eseguito. Non è un errore, non apre dialoghi e non cambia
  l'esito dell'UUT: il banner lo conta a parte (`4 tripped`);
- la sequenza legge `TC.tripped` dove le serve (If, While, precondizioni) e fa ciò che vuole:
  passare alla frequenza successiva, uscire dal loop, terminare. Poi conferma con uno step
  Command `BCLEAR`: `TC.tripped` torna falso e le guardie si riarmano;
- la guardia resta attiva fino a `IUNWATCH` o al rilascio del banco.

La demo fa così: in Setup arma la guardia sulla corrente (`FileVars.i_max`, 3 A). Nel loop
delle frequenze:
- la rampa si ferma se `TC.tripped`;
- le misure si saltano;
- un Test *No overcurrent* (`not TC.tripped`) registra PASS o FAIL per ogni frequenza;
- un If *Overcurrent?* scrive la causa nel log, manda `BCLEAR` e passa alla frequenza
  successiva.

Con `i_max` a 0.6 la corrente supera la soglia.

Quanto è veloce: TestCore legge al massimo ogni 100 ms. Una protezione più rapida va fatta in
hardware.

Variabili d'ambiente: `TCSEQ_TC_PORT` (porta), `TCSEQ_TC_SRC` (cartella dei sorgenti di TestCore,
predefinita la radice del repository, cioè la cartella che contiene `sequencer/`).

## Self-test automatico della GUI

```
.venv\Scripts\python tests\ui_selftest.py            # offscreen, ~40 s
.venv\Scripts\python tests\ui_selftest.py --show     # finestra visibile
.venv\Scripts\python tests\ui_selftest.py --show --keep   # lascia la finestra aperta alla fine
.venv\Scripts\python tests\ui_selftest.py --only s_python_process   # solo questi scenari
```

Pilota la finestra vera con QtTest (tasti, clic, digitazione nei campi). Gli scenari sono:

- crea da zero una sequenza: variabili dichiarate e passi For, Write, 2×Test e Log, inseriti
  dal catalogo con Ctrl+I;
- la esegue con Ctrl+F5 e verifica PASS/FAIL, i colori e le righe nel DB;
- sul demo: breakpoint col clic sul margine, F5, pausa, step over (F10) su una Sub Sequence (la
  griglia segue il run dentro la chiamata e torna sul chiamante), banner azzurro che durante il run non si chiude col clic (a run finito sì) e intestazione
  nascosta durante il run;
- le scelte di visualizzazione: salvate, cambiate, riapplicate dal file; file illeggibile e
  valori sbagliati ignorati (il self-test usa un suo `gui.json`, mai quello dell'utente);
- i tre passi su una sequenza di prova con due For, un passo con loop e una chiamata: F10 su un
  passo semplice, su un For (entra, non salta il ciclo), nessuna fermata su End, F10 e F11 su un
  passo con loop, F11 dentro una chiamata (la griglia la mostra), Shift+F11 fuori dalla chiamata;
- il debug in pausa: breakpoint con condizione (dove si ferma, cosa dice), break sulle variabili
  con condizione e su cambiamento (dopo quale passo, non su End, il valore scritto in pausa non è
  un cambiamento, valori cambiati in rosso, condizioni sbagliate rifiutate, salvati e
  riapplicati), Call stack | Sequences durante il run, Ctrl+R in pausa
  su una riga dentro un For e su un Test che va in FAIL (registrato `Interactive`, non contato
  nell'esito, il run torna dov'era), *Next step here* rifiutato dentro un altro blocco e accettato
  allo stesso livello, Stop mentre le righe selezionate aspettano in un Wait (il run esegue il
  Cleanup);
- i passi Python nel loro processo: risultati, stampe, eccezione, crash, timeout del banco e
  del passo, pacchetto mancante, moduli ricaricati a ogni run, Stop durante una funzione infinita
  (nel run, con F10, con Ctrl+R in pausa, nel Cleanup), dichiarazione mancante o sbagliata;
- sul demo, una guardia vera di TestCore sulla corrente che scatta (la sequenza
  legge `TC.tripped`, registra il FAIL, conferma con `BCLEAR` e passa alla frequenza
  successiva), Stop, errore di validazione e undo, vista compressa, tema chiaro;
- TestCore: avviato dalla GUI su una porta libera (fermato alla fine con `SHUTDOWN`), stato OK
  nel tab Instruments, Reconnect dal menu, un Wait che aspetta davvero, un comando lento del
  simulatore (`SIM:DELAY? 1.5`) durante il quale la finestra lavora e Stop aspetta la fine del
  comando, uno step rifiutato
  durante un trip (*Tripped*, non un errore), il banco tenuto da un altro programma (il run
  viene rifiutato con il suo nome).

Alcuni controlli guardano i pixel: la riga corrente va colorata per intero, il pallino del
breakpoint va disegnato, l'header deve avere un colore diverso dai gruppi e le linee delle
parentesi vanno tracciate. Gli screenshot finiscono in `test_output\`. Exit code 0 se tutto passa.

## Organizzazione dello schermo

- **In primo piano**: la sequenza (albero comprimibile) e le proprietà del passo selezionato.
- **Variabili, sempre visibili**: in basso a sinistra, con i loro break.
- **Secondario, in tab**: Output, Results, Instruments (in basso a destra);
  Sequences e catalogo Steps (a sinistra). Durante il run a sinistra ci sono **Call stack |
  Sequences** (il catalogo non serve: non si modifica); a fine run torna il tab che era aperto.
- **Barra del titolo integrata** (stile VS Code): logo, menu, titolo `file › sequenza` al centro,
  pulsanti riduci/ingrandisci/chiudi. Si trascina dalla barra, doppio clic ingrandisce, i bordi
  ridimensionano la finestra. `TCSEQ_NATIVE_FRAME=1` ripristina la cornice di Windows.
- Barra in alto: solo esecuzione e debug. Il resto è nei menu (un livello) o nelle scorciatoie.
- Tema scuro predefinito; chiaro da *View*.
- **Le scelte di visualizzazione restano**: tema, velocità di animazione, Diagnostics, posizione e
  dimensione della finestra, misure dei pannelli, tab aperti, larghezza delle colonne dei passi,
  sezioni chiuse di Variables, sezione Execution aperta, i break sulle variabili. Sono salvate alla chiusura in
  `state/gui.json` (o nel percorso in `TCSEQ_GUI`), un file solo della GUI, separato dallo stato
  del banco e dalle sequenze, e riapplicate all'avvio. Se il file manca o non si legge,
  valgono i default; un valore che non va bene (per esempio un tab che non esiste) viene ignorato.

## Aspetto da prodotto

- **Nomi dei passi**: quelli dei comandi TestCore senza prefisso: *Write*, *Read*, *Raw*,
  *Test* (gruppo *Instruments*), *Take*, *Init*, *Command*, *Release* (gruppo *Bench session*).
- **Properties essenziale**: solo i controlli. Le spiegazioni sono nei tooltip: sul titolo del
  passo (cosa fa), sulle etichette dei campi, sui parametri di Sub Sequence e funzioni Python.
  Test ha l'unità accanto al nome, i due limiti su una riga, e mostra solo i campi della sorgente
  e del check scelti. La sezione **Options** (precondizione, errori, loop,
  run mode/breakpoint, note) è chiusa se tutto è al default; il titolo riassume cosa è
  impostato (`Options · on error continue, loop`).
- **Menu del tasto destro** sui passi: *Open …* (sequenza chiamata o modulo Python), *Insert step*
  con un sottomenu per categoria, poi Cut/Copy/Paste/Duplicate/Delete/Rename, e i sottomenu *Run
  mode*, *Run* (run selected, breakpoint) e *View* (espandi/comprimi). Le voci non
  applicabili sono disattivate.
- **Menu del tasto destro sul pannello Sequences** (non ci sono pulsanti): *New sequence* (nel
  file cliccato), e su una sequenza *Rename* (F2) e *Delete*.
- **View › Diagnostics** (Ctrl+Shift+D, scelta salvata in `state/gui.json`): mostra TC trace e console comandi. Di
  default sono nascosti.
- **Velocità di animazione**: è un parametro, in *Run › Animation speed* (Slow, Normal, Fast,
  Full speed). Di default *Full speed*; le velocità più basse servono per seguire il run a
  occhio.

## Run mode

Ogni passo ha un **run mode**.

| Run mode | Simbolo | Effetto |
|---|---|---|
| Normal | (vuoto) | il passo viene eseguito |
| Skip | **S** gialla | non viene eseguito, stato Skipped; un For/While/If saltato salta tutto il blocco |
| Force Pass | **P** verde | non viene eseguito, stato PASS |
| Force Fail | **F** rosso | non viene eseguito, stato FAIL |

- Si cambia dal **tasto destro › Run mode** (vale per tutti i passi selezionati), da
  **Properties › Execution › Run mode**, oppure con **Ctrl+E** (Skip ↔ Normal sulla selezione).
  Il simbolo non è cliccabile.
- I passi non Normal hanno la riga **grigia e in corsivo**: si vede subito cosa non verrà eseguito.
- I passi di flusso (For, ForEach, While, If, Exit Loop) ammettono solo Normal e Skip; Else ed End
  seguono il loro blocco.
- Force Pass e Force Fail **contano nell'esito dell'UUT** (un Force Fail lo fa fallire). Il
  banner finale riporta quanti passi sono stati forzati (`2 forced`) e la trace annota ogni passo
  forzato. Nel DB il run mode ha una **colonna dedicata** (`run_mode`): un Test forzato o saltato
  scrive comunque la sua riga in `result`, senza valore, con stato e run mode; gli altri passi
  non eseguiti lasciano una riga in `message`. Nella stessa colonna, `Interactive` marca quello
  che l'operatore ha eseguito in pausa con Ctrl+R (registrato, non contato nell'esito).
- I file salvati con `enabled: false` si aprono con run mode Skip.

## Commenti

Il passo **Comment** (catalogo *Misc*) non fa nulla: serve a scrivere una nota nella sequenza.
- Il **nome del passo è il commento**: nelle Properties la riga si chiama *Comment*. Il campo
  facoltativo *Details* compare nella colonna Summary.
- Nell'albero la riga è **verde e in corsivo**. In esecuzione viene saltata: niente valore, stato
  o tempo, e non conta nell'esito.
- Non ha la sezione Execution e il suo run mode è sempre Normal.
- Nel demo c'è un commento in cima al Main di `Entry`.

## Albero dei passi

- Header delle colonne scuro e separato; le righe dei gruppi **SETUP / MAIN / CLEANUP** hanno
  il nome colorato e il numero di passi nella colonna Summary (`7 steps`).
- **Colonne**: breakpoint, run mode e numero hanno larghezza fissa; tutte le altre si
  ridimensionano trascinando il bordo. Summary occupa lo spazio libero: allargando un'altra
  colonna si restringe Summary, e il bordo tra Summary e Value funziona da splitter (trascinarlo
  a sinistra allarga Value).
- Ogni blocco ha una **parentesi** verticale dallo start (For/ForEach/While/If) fino al suo End,
  con una diramazione sull'Else.
- Colonne **Value** (misura o valore) e **Status**: PASS verde, FAIL rosso, Error rosso,
  Running giallo, Stopped arancione, Done/Skipped attenuati.
- Colonna **Time**: tempo di esecuzione del passo; per Sub Sequence e loop è il totale (con un
  loop sul passo, la somma delle iterazioni). Tempo **reale**: comprende le risposte di
  TestCore, i secondi di `Wait`, l'operatore di `Message` e anche il tempo passato in pausa.
- Il passo corrente è colorato su tutta la riga, compresa l'area di indentazione.

## Parametri delle Sub Sequence

- **La sub sequence dichiara la propria interfaccia.** Seleziona la sequenza (clic sul nome nel
  tab Sequences, nessun passo selezionato): nelle Properties c'è *Interface (parameters)* con
  **Inputs** e **Outputs**. Ogni parametro ha nome, tipo, default, *required* (solo per gli input) e
  una descrizione per chi chiama. Sopra l'albero compare la firma, per esempio
  `Ramp(target: Number = 30) → p_reached: Number`.
- **Il chiamante li ritrova da solo.** Nel passo Sub Sequence, scelta la sequenza, compaiono i suoi
  Inputs (espressione; vuoto = default) e Outputs (variabile di destinazione; vuoto = non
  restituito), con tipo e descrizione. *Bind by name* collega i parametri alle variabili del
  chiamante con lo stesso nome; *Open Ramp ›* porta alla sequenza chiamata.
- **Semantica**: un input passa un valore; un output parte dal suo default e viene copiato nella
  variabile del chiamante solo al ritorno; la colonna Value mostra il valore restituito (`30.01`).
- **Validazione**: input required non collegato, parametro non più dichiarato (con il pulsante
  *Remove*), tipo dell'output diverso dalla variabile di destinazione. Rinominare un parametro
  aggiorna i chiamanti.

## Flow ed esecuzione

- **Il banco si prende intero**, come in TestCore: *Take* (`BTAKE`) rende TCSeq il controllore
  di tutti gli strumenti; gli altri programmi collegati osservano. *Release* (`BRELEASE`) mette
  tutti gli strumenti in sicurezza e libera il banco. Un comando a banco libero dà `-IDLE`, con
  il banco tenuto da un altro programma `-LOCKED … in use by <nome>`. *Init* (`IINIT`) riporta
  uno strumento a un punto di partenza noto; non è uno stato. Gli strumenti hanno due stati:
  `OK`, o `FAULT` con il motivo (si esce solo con *Reconnect*). Lo stato si vede nel tab
  Instruments.
- **Hook del banco** nel flow: `Run` chiama **BenchSetup** nel Setup (default: *Take* e
  *Init* su tutto il banco, `*`) e **BenchCleanup** nel Cleanup (default: *Release*). Il file
  Test sequence può ridefinirli, per esempio per riscaldamento o self-check. I tre passi sono nel
  catalogo, gruppo *Bench session*. Con **Ctrl+F5** (senza flow) il motore prende il banco da solo
  (`BTAKE`, senza `IINIT`). In ogni caso, se a fine run il banco è ancora preso, TCSeq lo
  rilascia.
- **Wait** aspetta davvero: il run resta sul passo (stato Running) e la GUI continua a
  rispondere.
- **Seriale proposto**: tutta la logica sta nei passi di **BeforeUUT**, quindi si può cambiare:
  1. un passo Python chiama `serials.next_serial(FileVars.last_serial)` e mette il risultato
     in `Locals.proposed`;
  2. un passo Message usa `Locals.proposed` come *Proposed input* e scrive in `Params.serial`;
  3. un Assign salva il seriale inserito in `FileVars.last_serial`.

  `next_serial` sta in `modules/serials.py` e incrementa l'ultimo numero mantenendo prefisso
  e zeri (`SN-0041` → `SN-0042`; vuoto → `SN-0001`). Se scrivi a mano un altro seriale, il run
  successivo riparte da quello.
- **Valori tenuti**: le variabili FileVars e BenchVars con **Keep** spuntato (ultima
  colonna di Variables) ripartono al run successivo dal valore di fine run. Vedi la sezione
  *Variabili globali e valori tenuti*.
- **Esito UUT**: Terminated > Error > Failed > Passed, calcolato su tutti i passi (anche nelle
  Sub Sequence). Nelle espressioni è `uut_outcome()`: lo usano *DB Close* (esito del record) e
  *AfterUUT* (log). A fine run un **banner** mostra `UUT SN-0002 · PASSED` con conteggi
  pass/fail/error/recorded e durata. A run finito si chiude con un clic; durante il run il banner
  (UUT in corso) non si chiude.
- **F5 riparte pulito**: un run con il flow è un nuovo UUT, quindi Output, Results,
  Log e TC trace si svuotano alla partenza e mostrano solo quell'UUT. Quello dei precedenti
  è nel database dei risultati e nei diari dei run (`logs/`). Ctrl+F5 e Ctrl+R (debug di una
  sequenza o di alcuni passi) non svuotano nulla, così si confrontano i tentativi.
- **Errori a run-time, senza dialoghi**: un run non si ferma mai ad aspettare una risposta.
  Un FAIL (misura fuori limite) **non** è un errore: il run prosegue. Un errore è uno strumento
  che non risponde o rifiuta un comando, un'espressione che non si valuta, una funzione Python
  che solleva un'eccezione. Nelle Properties, sezione *Options*, **On error** vale:
  - *Stop* (predefinito): il Cleanup della sequenza viene eseguito e l'errore passa al
    chiamante, fino alla fine del run, che termina come Error dopo tutti i Cleanup e il
    rilascio del banco;
  - *Continue*: il passo resta Error, l'UUT diventa Error, il run prosegue.

  Nei Cleanup gli errori proseguono sempre.
- **Loop sul passo** (Write, Read, Raw, Test, Assign, Python, Wait, Log): *Fixed count* (FAIL
  se fallisce almeno un'iterazione), *Until pass*, *Until fail* (il numero è il massimo). La
  colonna Value di un Test mostra i valori di tutte le iterazioni (`-41.89, -41.36, …`), gli altri
  passi l'ultimo; ogni iterazione va nel DB con `iter=k/n`.

## TC trace (vista Diagnostics)

Il tab **TC trace** (visibile con *View › Diagnostics*) mostra la sessione con TestCore, cioè i
comandi come vanno sulla connessione di controllo: `BTAKE`/`IINIT` da BenchSetup, poi
`IWRITE`/`IREAD`/`IRAW` con le risposte (`+OK`, valore o `-errore`), gli eventi della connessione
di osservazione (`event instrument GUARD_FAULT pm1`, `event bench lost`) e `BRELEASE` da
BenchCleanup. Ogni riga ha il tempo dall'inizio del run. Le **etichette** (inizio sequenza e gruppo, iterazioni dei loop, If, chiamate e
ritorni delle Sub Sequence con i parametri, misure con esito, DB) separano i blocchi di comandi e
sono indentate per livello di chiamata. *RESP wire format* mostra i byte esatti
(`*3\r\n$5\r\nIREAD\r\n…`); il filtro cerca nel testo (`pm1`, `IRAW`, `Ramp`).

## Moduli Python dell'utente

- La logica di banco e di prodotto (seriali, lookup MES, calcoli) va in file `.py` nella
  cartella **`modules/`** (oppure nella cartella indicata da `TCSEQ_MODULES`), non dentro TCSeq. La
  demo ha `rf_utils.py` (rampa, conversioni dBm/W) e `serials.py` (`next_serial`).
- Passo **Python**: *Module* è una tendina con i file della cartella, *Function* una tendina con
  le funzioni pubbliche del modulo. **Open ↗** apre il file nell'editor associato ai `.py`; con un
  nome nuovo il pulsante diventa **Create ↗** e crea il modulo da un modello.
- **L'interfaccia si legge dal file `.py`**, senza dichiararla in TCSeq:
  - la scheda della funzione mostra nome, file e riga, e la descrizione presa dalla docstring;
  - gli **Inputs** sono i parametri della funzione, con tipo (dai type hint, oppure dal valore
    predefinito), descrizione, e *required* se il parametro non ha default;
  - gli **Outputs** sono le chiavi dei dict restituiti dai `return {...}` (o `return` per un valore
    singolo), con descrizione;
  - le descrizioni vengono dalla docstring in stile Google:

    ```python
    def ramp_step(target: float, measured: float, current: float) -> dict:
        """Next VSG power for the closed-loop ramp.

        Args:
            target: target output power at pm1 [dBm]
            measured: power just measured at pm1 [dBm]

        Returns:
            next: VSG power to set for the next step [dBm]
            delta: step applied [dB]
        """
    ```

    Senza docstring restano nomi, tipi dai default e chiavi del dict.
- **Precompilazione**: scegliendo una funzione, ingressi e uscite vengono collegati alle variabili
  con lo stesso nome (*Bind by name* lo rifà). Se cambi funzione e poi torni indietro, i
  collegamenti di prima tornano. Un input required non collegato, un parametro che non esiste
  più (pulsante *Remove*) o un output di tipo diverso dalla variabile sono segnalati dalla
  validazione.
- **Valori restituiti**: un dict collega ogni chiave a una variabile; qualsiasi altro valore è
  l'output `return`.
  Passano numeri, testi, booleani e liste (gli array numpy diventano liste); un oggetto Python no.
- Modulo o funzione mancanti ed errori di sintassi (`serials.py line 12: …`) sono segnalati
  dalla validazione e bloccano il run. L'editor **legge** i file, non li esegue mai.

**Le funzioni girano in un processo separato**, con l'interprete del banco, dichiarato
in `bench.json`; senza questa voce un passo Python è un errore di validazione:

```json
"python": {"interpreter": ".venv/Scripts/python.exe", "timeout_s": 10}
```

- `interpreter`: percorso assoluto, oppure relativo alla cartella di TCSeq. Può essere un altro
  Python, con i pacchetti che servono ai moduli (numpy, una DLL a 32 bit, …): TCSeq non li richiede
  per sé.
- `timeout_s`: durata massima di una funzione. Un passo può avere la sua (*Timeout [s]*,
  un'espressione). L'avvio dell'interprete e l'import del modulo non contano: hanno 60 s.
- Il processo parte al primo passo Python del run e finisce con il run. **Ogni run carica i moduli
  dal disco**: si modifica, si salva, e il run successivo usa il nuovo codice. Una variabile globale
  del modulo resta per tutto il run, non da un run all'altro.
- **Un'eccezione** è un errore del passo (On error: Stop o Continue), con file e riga; il traceback
  è nell'Output. Un pacchetto che manca si scopre qui, quando il modulo viene importato.
- **Timeout o crash** (anche di una DLL): errore del passo, la finestra e il run vanno avanti. Il
  passo Python successivo fa partire un processo nuovo, quindi con le globali dei moduli da capo.
- **Stop** termina subito la funzione in corso, poi il run esegue il Cleanup. La funzione viene
  interrotta dov'è: quello che deve succedere comunque va messo nel Cleanup della sequenza.
- Quello che i moduli stampano è nell'Output, con `[python]` davanti (al massimo 1000 righe per
  processo). `input()` non funziona: per chiedere qualcosa all'operatore c'è il passo Message.
- Le funzioni integrate nelle espressioni restano solo quelle generiche: `round`, `len`, `min`,
  `sqrt`, `uut_outcome()`, `read_list()` e simili.

## Campi di codice

- I campi che contengono un'espressione hanno l'aspetto di codice: font monospazio, sfondo scuro,
  barra gialla a sinistra.
- **Condition** di While/If ed **Expression** di Assign sono editor su più righe (crescono fino a
  10 righe); Invio va a capo, Tab passa al campo successivo. Il completamento propone le variabili
  dichiarate.
- **✓ Check** controlla sintassi e nomi, poi valuta l'espressione con i valori iniziali delle
  variabili (in pausa, con quelli correnti) e mostra i valori usati e il risultato, per esempio
  `Locals.p = 0, Params.target = 30 … → True (bool)`. Un errore di sintassi indica la riga.

## Variabili globali e valori tenuti

Le variabili hanno quattro livelli:

| Scope | Visibile da | Salvato in |
|---|---|---|
| `Locals` | la sequenza | il file di sequenze |
| `Params` | la sequenza (in/out con il chiamante) | il file di sequenze |
| `FileVars` | tutte le sequenze dello stesso file | il file di sequenze |
| `BenchVars` | ogni file e il flow | `bench.json` |

- I file di sequenze sono di due tipi: **Test sequence file** (il test vero e proprio, per esempio
  `rf_char.tcseq`) e **Flow** (`flow.tcseq`: seriale, DB, lock del banco). Ognuno
  ha le sue FileVars: i dati passano dai parametri degli hook.
- Il pannello **Variables** è diviso in tre sezioni: *Sequence* (Params e Locals),
  *FileVars · file* e *BenchVars · banco*. Un clic sull'intestazione chiude o apre la sezione.
- **Keep between runs**: a fine run il valore delle variabili FileVars e BenchVars con *Keep*
  spuntato viene salvato **automaticamente** in
  `state/kept_values.json` (o il percorso in `TCSEQ_STATE`). È separato dai file di sequenze e da
  `bench.json`, che restano configurazione e contengono il valore dichiarato.
  - Al run successivo, e anche dopo un riavvio, la variabile parte dal valore tenuto. Nella
    colonna Value è in *corsivo*; il tooltip mostra il valore dichiarato.
  - Modificando il valore, la variabile riparte da quello nuovo. *Forget kept value* (tasto
    destro) torna al valore dichiarato. Togliendo *Keep*, il valore tenuto si dimentica.

## Variabili

- La tabella **Variables** non ha pulsanti: si usa il **tasto destro**. Su un'area vuota:
  *New variable ›* Params (input/output), Locals, FileVars, BenchVars. Su una variabile: *Rename*
  (F2), *Type ›*, *Direction ›* (Params), *Keep between runs* e *Forget kept value*
  (FileVars/BenchVars), *Copy reference*
  (`Scope.nome`, da incollare in un'espressione), *Delete* (Canc). Con il focus nella tabella,
  Canc e F2 agiscono sulla variabile e non sui passi selezionati nell'albero.

- La colonna **Last run** della tabella Variables mostra i valori al termine dell'ultima
  esecuzione della sequenza. Le variabili Locals esistono solo finché la sequenza gira, quindi dopo
  il run la colonna Value torna ai valori iniziali. Per esempio, *Store in* di un Test si
  vede in Last run.
- Il binding di un input di una Sub Sequence è una tendina con le variabili del chiamante (prima
  quelle dello stesso tipo), ma accetta anche qualsiasi espressione.
- **Liste da file**: `read_list("freqs.txt")` in qualsiasi espressione restituisce i valori di un
  file di testo, uno per riga: un numero diventa un numero, il resto testo. Le righe vuote e
  quanto segue `#` vengono ignorati. Un percorso relativo è nella cartella `data/` (oppure
  `TCSEQ_DATA`). La demo lo usa come lista del ForEach delle frequenze:
  `read_list("freqs.txt")` legge `data/freqs.txt`.

## Lo step Test

Un solo passo, **Test**, nel gruppo *Instruments* del catalogo. Legge un valore e lo scrive nel
DB (tabella Results); con un **Check** lo giudica anche PASS o FAIL, che conta nel risultato
dell'UUT. Senza check è un dato di caratterizzazione: stato **Recorded**.

- **Source**: *Resource* (IREAD), *Raw* (IRAW) o *Expression*, cioè un valore calcolato, per
  esempio l'uscita di un passo Python.
- **Check**: una tendina divisa per tipo di valore. Il pannello mostra solo i campi del check
  scelto.

  | Gruppo | Check | Campi |
  |---|---|---|
  | — | none: record only | unità |
  | Numeric | GELE (low ≤ x ≤ high, default), GTLT, GELT, GTLE | Limits, unità |
  | Numeric | GE, GT / LE, LT | un solo limite, obbligatorio |
  | Numeric | EQ, NE | Nominal ± Tolerance (assoluta; vuota = esatto) |
  | Text | equals, contains, starts with, ends with, matches regex | Expected, ignore case |
  | Boolean | is true, is false | — |

  Nei range un limite vuoto è aperto; senza nessun
  limite il valore è Recorded. Regex cerca il pattern nel testo (`^…$` = testo intero). Un valore
  incompatibile con il check (un testo con un check Numeric) è un errore del passo.
- **Liste: una riga nel DB per valore.** Se il valore è una lista, ogni elemento viene giudicato
  e registrato a parte, con `item=k/n` nella colonna Context. Il passo è FAIL se almeno un valore
  fallisce; la colonna Value mostra i valori (`-47.58, -41.61, -40.89, -47.2`). Una risposta SCPI
  numerica con le virgole (`-41.2,-40.8,-42.0`) viene divisa nei suoi valori; un testo no (la
  risposta a `*IDN?` ha virgole ma resta un testo).
- **Colonna Value**: solo il valore, senza unità né altro testo (l'unità è nel Summary). Una lista
  o un loop mostrano i valori separati da virgole.
- **Dettaglio nel DB**: tasto destro su un Test → **Show in Results (n)** apre il tab Results con
  selezionate le righe registrate dal passo nella sua ultima esecuzione (una per valore e per
  iterazione, con contesto, limiti e stato).
- **Riepilogo**: la colonna Summary mostra il check applicato, con il nome della misura al posto
  di x: `acpr ≤ -40 dBc  ⇐  sa «:CALC:ACPR:RES?»`, `vdd = 28 ± 0.5 V`, `sa_idn starts with
  "FAKE"`, `ramp_overshoot_ok is true`. Senza check: `obw [Hz]`. La colonna **Limits** di Results
  ha lo stesso testo (`x ≤ -40`).
- **Demo**: `Supply voltage` (EQ), `SA identity` (testo), `ACPR channels` (lista di 4 canali da
  `:CALC:ACPR:ALL?`), `OBW` (none), `No overshoot` nella Ramp (boolean).

## Correzioni delle misure

Le perdite del banco (cavi, accoppiatori, attenuatori, la caduta sul cavo di alimentazione…) si
dichiarano **una volta nel banco**, con un nome e una formula. La misura sceglie quale applicare.

```json
"corrections": {
  "pm2_out":   "value - s21(x, 's2p/coupler_fwd.s2p', 's2p/cable_A.s2p')",
  "vdd_cable": "value - 0.05 * x"
}
```

- Nella formula `value` è il valore letto e `x` è quello che lo step scrive in **at**: la
  frequenza per le perdite RF, la corrente per la caduta su un cavo, qualsiasi altra grandezza.
  La formula può usare solo `value`, `x`, numeri, testi e le funzioni delle espressioni.
- **Funzioni per i file** (usabili anche in qualsiasi espressione):
  - `s21(f, file, …)` è la somma degli S21 dei file alla frequenza `f` [Hz], in dB. Una perdita è
    negativa, quindi il valore all'ingresso del percorso è `value - s21(…)`; un preamplificatore
    si sottrae da solo. Il formato è Touchstone v1 a due porte (DB, MA, RI; Hz, kHz, MHz, GHz).
  - `table(file, x)` legge un file di testo a due colonne `x y`.

  Si interpola linearmente; fuori dal range del file è un errore, non un'estrapolazione. I file
  si leggono una volta e si rileggono se cambiano. Un percorso relativo è in `data/` (oppure
  `TCSEQ_DATA`).
- **Nello step**: Read e Test hanno la riga **Correction**, con la tendina (*none*, poi le
  correzioni del banco) e accanto il campo **at**. Il default è *none*: chi non deve correggere
  non tocca niente. Se la formula usa `x`, *at* è obbligatorio e la validazione blocca il run
  finché è vuoto; se non lo usa, il campo dice "not used". *at* è un'espressione: `Locals.f`, ma
  per la seconda armonica `2*Locals.f`.
- **Liste**: si corregge ogni elemento. *at* può essere un valore solo, oppure una lista della
  stessa lunghezza, per esempio `[2*Locals.f, 3*Locals.f]`.
- **Quello che si vede**: il Summary mostra `· pm2_out @ Locals.f`, l'Output
  `p_out = 30.74 dBm (pm2_out @ 900e6)`.
- **Quello che si registra**: il Test giudica i limiti sul valore corretto, e il DB salva solo
  quello, con la colonna `corr` che dice quale correzione e quale x (`pm2_out @ 900e6`). In
  `run.meta` ci sono le formule e lo sha1 dei file letti: si risale sempre ai dati di
  calibrazione usati.
- **Demo**: *Output power* (pm2 attraverso accoppiatore e cavo, alla frequenza del loop) e *Drain
  voltage at the UUT* (tensione dell'alimentatore meno la caduta su 50 mΩ, alla corrente appena
  misurata). I due s2p in `data/s2p/` sono sintetici.

## Database dei risultati

Un file SQLite per banco, `data/tcseq.db` (oppure il percorso in `TCSEQ_DB`), con **quattro
tabelle uguali per ogni tipo di test**. Il tipo di controllo è solo una colonna (`check_`): non c'è una
tabella per tipo di test.

| Tabella | Una riga per | Contenuto |
|---|---|---|
| `run` | esecuzione | `kind` (uut, sequence, steps), seriale, banco, operatore, inizio e fine, esito, conteggi pass/fail/error/recorded/forced, `meta` |
| `result` | valore registrato da un Test | nome, `value` (numeri e booleani) o `text`, unità, `check_`, `low`/`high`/`nominal`/`tol`/`expected`, stato, `run_mode`, `ctx`, `corr` (la correzione applicata al valore) |
| `message` | step Log, errore, decisione dell'operatore, step non eseguito | livello (info, warn, error), testo, `run_mode`, `ctx` |
| `tag` | step **Tag** | `key`, `value`: informazioni sulla prova (operatore, note scritte a mano, temperatura ambiente, versioni firmware…). La stessa chiave due volte dà due righe: vale l'ultima |

- Ogni esecuzione è un run, anche quelle di debug (Ctrl+F5, Ctrl+R): `kind` li distingue e il
  seriale c'è solo nei run UUT.
- `ctx` è il contesto del loop in JSON (`{"f": 9e8, "iter": 2, "item": 1}`), perché le variabili
  cambiano da sequenza a sequenza. Si interroga direttamente:
  `SELECT name, value, json_extract(ctx,'$.f') FROM result WHERE status='FAIL'`.
- `run.meta` (JSON) contiene la versione dei file (nome e hash di Test sequence, flow e
  banco), la fotografia della configurazione a inizio run (valori di BenchVars e FileVars), gli
  strumenti del banco con il driver, le formule delle correzioni e lo sha1 dei file che leggono.
- Le righe sono scritte durante il run: un crash non perde quanto già registrato.
- Gli step Write, Read, Assign andati a buon fine non lasciano righe: il loro effetto si vede
  nelle misure che seguono.
- Nella GUI: tab **Results** (righe di `result`, con la colonna *Run mode*) e tab **Log**
  (righe di `message`). *Clear* svuota la tabella, non il DB.
- **Diario del run**: alla fine di ogni run il contenuto dell'Output va in
  `logs/<data>_run<id>_<seriale>.log` (oppure nella cartella `TCSEQ_LOGS`).
- **Script di report del banco**: se il banco (`bench.json`) ha `"report":
  "scripts/report_csv.py"`, alla fine di ogni run TCSeq lancia
  `python <script> --db <tcseq.db> --run <id> --out <logs>` in un processo separato. La GUI non lo
  aspetta; quando lo script finisce, il suo output va nel log. È uno script Python libero che
  legge il DB.
- **Esempio, `scripts/report_csv.py`**: scrive `logs/<data>_run<id>_<seriale>.csv`, separatore
  `;`. In testa le condizioni della prova, una `chiave;valore` per riga:
  - il run: seriale, banco, operatore, inizio e fine, esito, conteggi;
  - le versioni dei file;
  - tutti i Tag;
  - gli strumenti;
  - le correzioni (formula) e i loro file (sha1).

  Dopo una riga vuota, una riga per misura, con il contesto del loop (`f`, `iter`, `item`) in
  colonne e la colonna `correction`. Nella demo il BenchSetup registra con i Tag l'identità dell'SA (`*IDN?`) e la
  temperatura ambiente.

## Cosa provare

- **F5** esegue con il flow (`flow.tcseq › Run`): BenchSetup prende e
  inizializza il banco, chiede il seriale, apre il run nel DB, chiama `Entry` del file
  Test sequence con un passo Hook, poi AfterUUT; il Cleanup chiude il run con `uut_outcome()` e rilascia il
  banco.
  **Ctrl+F5** esegue solo la sequenza visualizzata, **Ctrl+R** solo i passi selezionati.
- **Breakpoint**: clic sul margine a sinistra o **F9**. Un blocco chiuso che contiene breakpoint
  mostra un anello rosso. **F6** pausa/riprendi, **Shift+F5** stop (esegue i Cleanup; una
  seconda volta: abort). I tre passi, in pausa:

  | Tasto | Dove si ferma |
  |---|---|
  | **F11** Step into | sulla prossima riga eseguita, ovunque sia: dentro una chiamata, dentro un For, all'iterazione successiva di un passo con loop |
  | **F10** Step over | sulla prossima riga di **questa** sequenza: una chiamata viene eseguita tutta, un passo con loop fa tutte le iterazioni; su un For/While/If si va alla prima riga che esegue (non salta il ciclo) |
  | **Shift+F11** Step out | finisce la sequenza in cui sei e si ferma sulla riga dopo la chiamata |

  Come nei debugger del codice. Non si ferma mai su End ed Else (in un ciclo
  si torna sulla riga del For/While, con l'iterazione nel banner). Un breakpoint incontrato per
  strada ferma comunque. La griglia mostra sempre la sequenza in cui si trova il run, anche
  durante un F10 su una chiamata.
- **Breakpoint con condizione** (pannello delle proprietà, sezione *Options*, riga *Break if*,
  in modalità edit): ferma su quella riga solo quando l'espressione è vera, per esempio
  `Locals.f > 2e9`. Sul margine il pallino ha una barretta bianca; il tooltip dice la condizione;
  l'Output dice perché si è fermato. Una condizione che non si può valutare ferma il run e lo
  dice. Le condizioni sono validate come le altre espressioni.
- **Break sulle variabili** (colonne *Break* e *When* delle Variables, anche durante il run):
  la casella *Break* ferma il run quando la variabile cambia; in *When* si può scrivere una
  condizione e allora si ferma quando **diventa** vera (non a ogni passo finché resta vera):

  | When | Ferma il run |
  |---|---|
  | (vuoto) | dopo il passo che ha cambiato il valore |
  | `> 30`, `<= -5`, `== 0` (`= 0` vale `== 0`), `!= Locals.last` | quando il confronto diventa vero; a destra un'espressione qualsiasi |

  Il controllo è dopo ogni passo, ovunque (anche dentro le chiamate e tra le iterazioni);
  l'Output dice quale variabile e dopo quale passo (`Break on variable: Locals.n: 3 → 4 (after
  Count)`). Su un End o un Else la fermata va alla riga successiva. Params e Locals sono quelli
  della sequenza in cui li hai marcati (il break vale solo mentre quella sequenza è in
  esecuzione), FileVars del loro file, BenchVars ovunque. Un valore scritto in pausa (nelle
  Variables, dalla console, con Ctrl+R) è il nuovo punto di partenza, non un cambiamento; le
  righe eseguite con Ctrl+R non fermano. A ogni pausa i valori cambiati dall'ultima ripresa sono
  **in rosso**. Anche dal tasto destro su una variabile › *Break*. I break si salvano in
  `state/gui.json` con le altre scelte della GUI.
- **In pausa**:

  | Tasto | Cosa fa |
  |---|---|
  | **Ctrl+R** Run selected steps | esegue le righe selezionate della sequenza ferma, con le sue variabili e i valori dei cicli in corso, poi il run torna in pausa **dove era**. Selezionando la riga evidenziata la si esegue e si resta lì: ripremendo, la si ripete. Solo blocchi interi (un For con il suo End); i breakpoint dentro non fermano |
  | **Ctrl+Shift+F10** Next step here | il run riprende dalla riga selezionata; le righe in mezzo non vengono eseguite. Solo nella stessa sequenza, nello stesso gruppo e nello stesso blocco (non dentro o fuori da un For, While o If) |

  Quello che fa l'operatore resta nel record: i risultati e i messaggi delle righe eseguite in
  pausa hanno run mode `Interactive` (nel DB e nelle tabelle), lo spostamento della riga è un
  messaggio, il banner dice `N interactive`. **Non contano nell'esito dell'UUT**: un FAIL
  ottenuto ripetendo un passo in pausa resta nel DB ma non fa fallire l'UUT. Stop mentre le
  righe selezionate girano: si fermano, eseguono i Cleanup delle loro chiamate, poi il run fa il
  suo Cleanup come sempre.
- **Colore del run**: azzurro, ovunque (la riga in esecuzione, la freccia, lo stato *Running*,
  il banner mentre l'UUT è in corso). Durante il run l'intestazione della sequenza sopra la
  griglia e i suoi pulsanti sono nascosti: quello che serve lo dice il banner; tornano a fine run.
- **Banner in alto durante il run**: lo spazio dove alla fine compare il risultato mostra, mentre
  il run va, *UUT SN-0001 · RUNNING* (oppure *PAUSED*, *STOPPING*; senza seriale il nome della
  sequenza), i conteggi pass/fail/error e il tempo; sotto il percorso di chiamata
  (`Run › Entry ▸ Entry › Ramp to target ▸ Ramp › Compute step`) e i loop in corso
  con l'iterazione su quella massima (`For each frequency 2/5 · While below target 7`; un While
  non ha un massimo). Nel percorso è sottolineata la sequenza visualizzata nella griglia. Il
  banner non si chiude col clic finché il run è in corso. Finita una Sub Sequence, la sua riga nel chiamante ha nella
  colonna Value i parametri out restituiti (`30.01`).
- **Albero**: blocchi e gruppi si espandono e comprimono; **Ctrl+[** comprime tutti i blocchi,
  **Ctrl+]** espande. In pausa i blocchi si aprono da soli fino al passo corrente.
- **Operazioni sui blocchi**: selezionare un For/If (o il suo End) e cancellare, copiare,
  duplicare o spostare (Alt+↑/↓) agisce sull'intero blocco.
- **Inserire un passo**: **Ctrl+I** apre il tab Steps con la ricerca: scrivi `whi` + Invio.
  For/While/If aggiungono l'End. Su un blocco vuoto, il passo successivo va dentro il blocco.
- In pausa: clic sul call stack per vedere variabili e posizione dei chiamanti; doppio clic su un
  valore nelle Variables per modificarlo al volo.
- Console (tab Output, vista Diagnostics): ogni riga va a TestCore così com'è, sulla connessione
  del run: `BTAKE`, `IINIT vsg`, `IREAD pm1 POWER`, `IWRITE vsg OUTPUT OFF`, `IRAW sa *IDN?`,
  `BINFO`, `JOURNAL 20`, `BRELEASE`. `? Locals.p + 1` valuta un'espressione nel frame in pausa.
- **Guardia**: metti un breakpoint dopo *Ramp to target*, F5, in pausa scrivi nella console
  `IWATCH psu1 CURRENT 100 MAX=0.5 DO "ISAFE vsg"` (sostituisce quella della demo) e riprendi
  (F6). A ogni frequenza la guardia spegne la VSG, la sequenza registra *No overcurrent* FAIL,
  conferma e passa alla frequenza successiva; l'UUT finisce Failed. Oppure metti
  `FileVars.i_max` a 0.6.
- **Correzioni**: seleziona *Output power* e cambia la tendina Correction, oppure svuota *at*
  (la validazione blocca il run). Le formule del banco sono in `bench/bench.json`.
- Tab Instruments, tasto destro su uno strumento: **Reconnect**, l'uscita da `FAULT` (a run fermo
  o in pausa). Riapre la connessione di quello strumento e basta: non lo resetta e non tocca gli
  altri, quindi lo strumento resta com'era. Il reset è un'altra cosa: lo fa il flow a inizio run
  (`BenchSetup`). A run fermo TCSeq prende il banco e lo tiene fino alla fine del run successivo
  (o alla chiusura), perché rilasciarlo resetterebbe tutti gli strumenti: fino ad allora un altro
  programma non può usarlo.
- **Variabili dichiarate**: scrivi `Locals.freq` in un campo, rinomina una variabile (i
  riferimenti si aggiornano) o cancellala (la validazione la segnala). Con errori l'esecuzione è
  bloccata.
- **Save e Save all**: cambia un passo di `Entry` e una BenchVar. L'asterisco compare su
  `rf_char.tcseq` e sul banco; Ctrl+S salva solo il primo, *File › Save all* anche il banco.

## Limiti noti (voluti, è un prototipo)

- Nessun controllo statico dei **tipi** nelle espressioni: solo dei nomi dichiarati.
- TCSeq non controlla lo stato del banco durante il run (il journal di TestCore registra ogni
  comando del controllore): il tab Instruments si aggiorna dagli eventi, e con `BINFO` a run
  fermo.
- Il banco si sceglie all'avvio (`TCSEQ_BENCH`): per cambiarlo si riavvia TCSeq. Se
  TestCore era già acceso con un altro banco, TCSeq segnala le differenze ma non lo riavvia.
- Nessun loop sugli UUT (un UUT per esecuzione di F5).
- **Nessuna compatibilità con le versioni precedenti**: i file di sequenze, il `bench.json` e il
  DB salvati da una versione precedente del prototipo possono non aprirsi. Conta solo l'ultima
  versione; in caso di errore si cancella `data/tcseq.db` e si riscrivono i file della demo con
  `python -m tcseq.files --overwrite`.
- L'editor legge i moduli Python con la grammatica del Python di TCSeq (3.9): una sintassi più
  recente (`match`, per esempio) è segnalata come errore anche se l'interprete del banco la
  accetta.
- `python` e le correzioni si scrivono a mano in `bench.json`, e TCSeq li legge solo
  all'avvio: dopo una modifica va riavviato.
- Le correzioni si scrivono nel `bench.json`: la GUI non ha ancora un editor del banco. Si
  corregge solo il valore letto, non quello impostato su una sorgente.
- Finestra senza cornice: alcune funzioni di Windows (Aero snap trascinando sul bordo dello
  schermo) possono non funzionare; in quel caso usare `TCSEQ_NATIVE_FRAME=1`.
- Nessun drag & drop dei passi (si usano Alt+↑/↓ e il catalogo Steps).
