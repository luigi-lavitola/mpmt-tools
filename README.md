# mpmt-tools

Strumenti di test per l'mPMT (lato PC).

- `clock_monitor.py` - monitor a lungo termine di clock, PLL e link Tr32/TagT via mpmt-mss (JSON-RPC).
  Richiede solo la libreria standard.
- `mpmt_acq.py` - presa dati veloce da evproducer (ZMQ ROUTER) su file raw + decodifica con numpy
  (hit PMT, LED, PPS, pedestal per canale, controlli di integrita': duplicati, tempo all'indietro,
  parole orfane/zero). Richiede pyzmq e numpy.

Repo collegati (in ~/git): mpmt-mss (slow control RPC), mpmt-readout (evproducer),
mPMT-data-plotter (webapp Django). Firmware: the mpmt-firmware repository.
