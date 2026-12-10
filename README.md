# mpmt-tools

Strumenti di test per l'mPMT (lato PC) e istruzioni per la presa dati su
the DAQ PC.

- `clock_monitor.py` - monitor a lungo termine di clock, PLL e link Tr32/TagT via mpmt-mss (JSON-RPC).
  Richiede solo la libreria standard.
- `mpmt_acq.py` - presa dati veloce da evproducer (ZMQ ROUTER) su file raw + decodifica con numpy
  (hit PMT, LED, PPS, pedestal per canale, controlli di integrita': duplicati, tempo all'indietro,
  parole orfane/zero). Richiede pyzmq e numpy.

## Repo in ~/git

| cartella | cosa | note |
|---|---|---|
| `mpmt-mss` | slow control JSON-RPC (gira sulla scheda, porta 8000) | gtortone |
| `mpmt-readout` | evproducer (scheda) + utils Python | branch `ale-main` = fork Ale-ander con parser |
| `mPMT-data-plotter` | webapp Django (istogrammi ADC, ToT vs ADC) | Ale-ander |
| `mpmt-tools` | questo repo | locale |
| `venv-mpmt` | Python 3.12 + django, pyzmq, numpy, plotly, pandas, matplotlib | creato con uv |

Firmware: `the mpmt-firmware repository`.

```bash
source ~/git/venv-mpmt/bin/activate
```

## Flusso dei dati

```
scheda: evproducer (DEALER, id = mPMT id) --tcp--> PC:5555 (ROUTER)
```
Su una porta puo' ascoltare **un solo ricevitore alla volta** (plotter,
mpmt_acq o event-receiver-file). evproducer si avvia/ferma via mpmt-mss:
`fpga.startAcquisition(host, port, mPMTID)` / `fpga.stopAcquisition()`,
dove `host` e' l'IP di questo PC visto dalla scheda.

## 1. Presa dati veloce (consigliata per run lunghi o ad alto rate)

```bash
python ~/git/mpmt-tools/mpmt_acq.py record -o run1.raw --duration 60 \
    --mss http://<mpmt>:8000/rpc --my-ip <daq-pc-ip> --decode --npz run1.npz
python ~/git/mpmt-tools/mpmt_acq.py decode run1.raw --csv run1.csv --hex run1.txt
```
Scrive i messaggi cosi' come arrivano (nessun parsing durante la presa
dati: il ricevitore non rallenta mai evproducer). `decode` da' pedestal e
rate per canale e i controlli di integrita' (duplicati, tempo all'indietro,
parole orfane/zero). `--hex` produce il formato di event-receiver-file.py,
leggibile da `data-parser-V2.py`.

## 2. Tool di Alessandro (mpmt-readout, branch ale-main)

```bash
cd ~/git/mpmt-readout/utils
python event-receiver-file.py <n_messaggi> run1      # -> run1.txt (una parola hex per riga)
python data-parser-V2.py run1.txt run1               # -> run1.csv (hit, subhit, CRC)
```
event-receiver-file.py riapre il file per ogni parola: va bene per pochi
messaggi, non per run ad alto rate (usare mpmt_acq + `--hex`).

## 3. Plotter web

```bash
cd ~/git/mPMT-data-plotter
python manage.py runserver 0.0.0.0:8000
```
Browser: http://<daq-pc-ip>:8000 , pulsante start = ricevitore ZMQ su
5555, poi avviare evproducer. Il database e' SQLite (`db.sqlite3`), reset
dalla pagina.

Limiti noti del plotter: ToT calcolato con i bit sbagliati in
`ascolta_zmq.py` (corretto: `dur*16 + fall - rise`, unita' 250 ps; anche data-parser-V2 usa il segno opposto),
eventi LED/PPS letti come hit PMT, lento ad alto rate (una riga SQL per
hit), lo stop non chiude il socket (riavviare il server per riaprire 5555).

## Note

- evproducer: con ricevitore lento (EAGAIN) i buffer passano dalla cache su
  disco che rimanda 32 KB invece della lunghezza vera -> eventi vecchi
  duplicati e ordine invertito. `mpmt_acq decode` li segnala
  (`pmt_duplicate_hits`, `pmt_time_going_back`).
- Fine time TDC: codice x 250 ps, senza calibrazione code-density.
