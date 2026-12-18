# mpmt-tools

PC-side test tools for the Hyper-K mPMT and notes on taking data with them.

- `clock_monitor.py` - long-term monitor of the clock, PLL and Tr32/TagT link
  through mpmt-mss (JSON-RPC). Standard library only.
- `start_clock_monitor.sh` - starts `clock_monitor.py` in the background,
  unbuffered, with log and CSV in `~/git/logs`.
- `mpmt_acq.py` - fast data taking from evproducer (ZMQ ROUTER) into a raw
  file, plus numpy decoding (PMT hits, LED, PPS, per-channel pedestal,
  integrity checks: duplicates, time going back, orphan/zero words).
  Needs pyzmq and numpy.
- `example_run.py` - example of a complete run: powers the FEBs, enables
  acquisition and trigger, optionally sets threshold and HV and waits for
  the ramp, takes data with `mpmt_acq.py`, switches the HV off. Start here.
- `stability.py` - charge (ADC), ToT and rate vs time in fixed chunks, with
  linear drift fits and a plot; works on a run that is still being taken
  (`mpmt_acq` writes to disk every 30 s, `--flush`).
- `mcc_pl_reload.sh` - reloads the PL of an MCC V1 without rebooting it
  (see below).
- `configs/` - snapshots of the writable RunControl registers, to restore a
  board configuration after a PL reload.

## Related repositories

| repository | what |
|---|---|
| `mpmt-mss` | JSON-RPC slow control running on the board (port 8000) |
| `mpmt-readout` | evproducer (board) and Python utilities; the `ale-main` branch (Ale-ander fork) has the data parser |
| `mPMT-data-plotter` | Django web app (ADC histograms, ToT vs ADC) |

A Python 3.12 virtual environment with django, pyzmq, numpy, plotly, pandas
and matplotlib covers all of them.

## Data flow

```
board: evproducer (DEALER, id = mPMT id) --tcp--> PC:5555 (ROUTER)
```
Only **one receiver at a time** can listen on the port (plotter, mpmt_acq
or event-receiver-file). evproducer is started and stopped through
mpmt-mss: `fpga.startAcquisition(host, port, mPMTID)` /
`fpga.stopAcquisition()`, where `host` is the address of the PC as seen
from the board. The PC must accept incoming connections on that port.

## Quick start: mPMT behind an MCC

When the mPMT is connected to an MCC, the MCC runs dnsmasq and gives the
mPMT an address on a private network (one subnet per MCC port) that the PC
cannot reach directly. Use the MCC as an ssh jump host:

```bash
# shell on the mPMT
ssh -J root@<mcc> root@<mpmt>

# mpmt-mss RPC (port 8000 on the mPMT) on localhost:8001 of the PC
ssh -f -N -L 8001:<mpmt>:8000 root@<mcc>
```
`<mpmt>` is the address dnsmasq gave to the mPMT: see the leases on the MCC
(`cat /var/lib/misc/dnsmasq.leases`) or ping the first address of the
subnet of that port.

The data go the other way: evproducer on the mPMT opens a TCP connection to
the PC (port 5555). This works if the MCC forwards and NATs the mPMT
subnet towards the PC network (`sysctl net.ipv4.ip_forward` = 1 and a
MASQUERADE rule on the uplink interface, `iptables -t nat -S`) and if the
PC firewall accepts port 5555. `--my-ip` is the address of the PC on the
network the MCC uplink is on.

Before the first run, on the mPMT:
```bash
systemctl stop mpmt-producer   # ToolDAQ producer: it holds the DMA otherwise
mss_cli                        # alias in /root/.bashrc: interactive mpmt-mss client
fpgaver                        # firmware version and commit
```

Then, on the PC:
```bash
# pedestal / noise run, HV untouched
python3 example_run.py --mss http://localhost:8001/rpc --my-ip <pc> \
    --channels 1-19 --duration 60 -o pedestal.raw

# run with HV on all channels; the HV is switched off at the end
python3 example_run.py --mss http://localhost:8001/rpc --my-ip <pc> \
    --channels 1-19 --hv 1200 --threshold <thr> --duration 300 -o run1.raw
```
Channels that mpmt-mss does not list as PMT (e.g. LED slots in the LED
firmware) or whose FEB does not answer are left out and reported. The
decoded hits are written to the `.npz` next to the raw file, and the
per-channel summary is printed at the end.

## 1. Fast data taking (recommended for long or high-rate runs)

```bash
python mpmt_acq.py record -o run1.raw --duration 60 \
    --mss http://<mpmt>:8000/rpc --my-ip <pc-address> --decode --npz run1.npz
python mpmt_acq.py decode run1.raw --csv run1.csv --hex run1.txt
```
Messages are written as they arrive, with no parsing during the run, so the
receiver never slows evproducer down. `decode` gives the per-channel
pedestal and rate and the integrity checks. `--hex` writes the format of
event-receiver-file.py, readable by `data-parser-V2.py`.

TDC fine-code calibration (code density, needs hits whose phase is uncorrelated
with the clock, e.g. dark counts or an external generator):
```bash
python mpmt_acq.py tdccal run1.npz -o tdc_lut.json          # per channel and edge
python mpmt_acq.py decode run2.raw --tdc-lut tdc_lut.json --npz run2.npz
```
Calibrated `t_ns` and `tot_ns` use the measured code widths instead of 250 ps
per code; channels missing from the LUT keep the nominal values.

`--reset-fifo` (with `--mss`) clears the channel FIFOs and the AXI-stream
FIFO before starting, to drop the hits accumulated while nobody was reading.

## 2. mpmt-readout utilities (branch ale-main)

```bash
cd mpmt-readout/utils
python event-receiver-file.py <n_messages> run1      # -> run1.txt (one hex word per line)
python data-parser-V2.py run1.txt run1               # -> run1.csv (hits, subhits, CRC)
```
event-receiver-file.py reopens the file for every word: fine for a few
messages, not for high-rate runs (use mpmt_acq with `--hex`).

## 3. Web plotter

```bash
cd mPMT-data-plotter
python manage.py runserver 0.0.0.0:8000
```
Open port 8000 in a browser, press start (ZMQ receiver on 5555), then start
evproducer. The database is SQLite (`db.sqlite3`) and can be reset from the
page.

Known limits of the plotter: ToT computed with the wrong sign in
`ascolta_zmq.py` (correct: `dur*16 + fall - rise`, in 250 ps units;
data-parser-V2 has the same sign issue), LED/PPS events read as PMT hits,
slow at high rate (one SQL row per hit), stop does not close the socket
(restart the server to reopen 5555).

## Clock monitor

```bash
./start_clock_monitor.sh http://<mss-host>:<port>/rpc
```
Each `getClockStatus` read clears the sticky flags in the firmware, so do not
run other pollers of the clock status at the same time.

## MCC V1 PL reload

On the MCC V1 all ethernet ports, including the management one, are AXI
Ethernet in the PL, and the mPMT port interrupts go through an AXI INTC in
the PL. `mcc_pl_reload.sh` stops the services using the PL, unbinds the
ethernet and GPIO drivers, programs the bitstream through fpga_manager,
restores the INTC registers, rebinds the drivers in the original order and
restarts dnsmasq and mcc-ws. If the management interface cannot reach the
gateway afterwards, it reboots the board (BOOT.BIN is not touched, so the
previous firmware comes back).

```bash
bootgen -image x.bif -arch zynqmp -process_bitstream bin -w on   # .bit -> .bit.bin
scp file.bit.bin root@<mcc>:/lib/firmware/
ssh root@<mcc> 'setsid nohup /root/mcc_pl_reload.sh file.bit.bin > /dev/null 2>&1 < /dev/null &'
```
The reload stops the clock to the mPMTs for a few seconds. The change is
not persistent: a reboot restores the firmware in BOOT.BIN.

## Notes

- evproducer: with a slow receiver (EAGAIN) buffers go through the disk
  cache, which re-sends 32 KB instead of the real length -> old events
  duplicated and out of order. `mpmt_acq decode` flags them
  (`pmt_duplicate_hits`, `pmt_time_going_back`).
- TDC fine time: code x 250 ps, no code-density calibration.
