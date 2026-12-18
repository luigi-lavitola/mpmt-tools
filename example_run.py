#!/usr/bin/env python3
"""
example_run.py - example of a complete mPMT run through mpmt-mss.

Steps (all through the mpmt-mss JSON-RPC, port 8000 on the board):
  1. power the PMT FEB channels (RunControl reg 1) and wait for them online
  2. enable acquisition (reg 0) and trigger (reg 58) on the online channels
  3. optional: set the discriminator threshold
  4. optional: set the HV, switch it on, wait until every channel is UP
  5. take data with mpmt_acq.py (starts/stops evproducer, decodes at the end)
  6. switch the HV off at the end (unless --keep-hv)

Power comes before acquisition on purpose: a FEB that sees its acquisition
bit high at power-up enters the STM32 bootloader instead of the firmware.

The board must not be running another reader of the DMA: stop the ToolDAQ
producer on the board first (systemctl stop mpmt-producer).

Example (mss reached through an ssh tunnel on localhost:8001, see README):
  python3 example_run.py --mss http://localhost:8001/rpc --my-ip <pc-ip> \
      --channels 1-19 --hv 1200 --duration 60 -o run1.raw

Without --hv the HV is not touched (useful for pedestal or pulser runs).
Standard library only for this script; mpmt_acq.py needs pyzmq and numpy.
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request

PMT_STATUS = {0: "UP", 1: "DOWN", 2: "RUP", 3: "RDN", 4: "TUP", 5: "TDN", 6: "TRIP"}


class Mss:
    def __init__(self, url):
        self.url = url

    def __call__(self, method, *params):
        body = json.dumps({"jsonrpc": "2.0", "method": method,
                           "params": list(params), "id": 1}).encode()
        req = urllib.request.Request(self.url, data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read())
        if data.get("error"):
            raise RuntimeError(f"{method}: {data['error']}")
        return data.get("result")


def parse_channels(text):
    """'1-4,7,19' -> [1, 2, 3, 4, 7, 19] (board channels, 1-based)."""
    out = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-")
            out.update(range(int(a), int(b) + 1))
        else:
            out.add(int(part))
    bad = [c for c in out if not 1 <= c <= 19]
    if bad:
        sys.exit(f"channels out of range 1-19: {bad}")
    return sorted(out)


def wait_online(mss, channels, timeout):
    deadline = time.time() + timeout
    while True:
        online = sorted(set(mss("febmgr.getOnlineChannels")) & set(channels))
        if online == channels or time.time() >= deadline:
            return online
        time.sleep(1)


def wait_hv_up(mss, channels, timeout):
    """Poll the HV status until every channel is UP; stop early on a trip."""
    deadline = time.time() + timeout
    while True:
        status, volts = {}, {}
        for ch in channels:
            status[ch] = mss("febmgr.getPMTStatus", ch)["value"]
            volts[ch] = mss("febmgr.getPMTVoltage", ch)
        line = "  ".join(f"{ch}:{PMT_STATUS.get(status[ch], '?')} {volts[ch]:.0f}V"
                         for ch in channels)
        print(f"\r{line}", end="", flush=True)
        tripped = [ch for ch in channels if status[ch] == 6]
        if tripped:
            print()
            return False, tripped
        if all(s == 0 for s in status.values()):
            print()
            return True, []
        if time.time() >= deadline:
            print()
            return False, [ch for ch in channels if status[ch] != 0]
        time.sleep(2)


def hv_off(mss, channels):
    for ch in channels:
        try:
            mss("febmgr.powerPMTOff", ch)
        except Exception as exc:
            print(f"  ch {ch}: HV off failed: {exc}")
    print(f"HV off requested on {channels} (ramp down follows the FEB ramp rate)")


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--mss", required=True, help="mpmt-mss RPC URL, e.g. http://localhost:8001/rpc")
    p.add_argument("--my-ip", required=True,
                   help="address of this PC as seen from the mPMT (evproducer connects here)")
    p.add_argument("--port", type=int, default=5555, help="data port on this PC (default 5555)")
    p.add_argument("--mpmt-id", type=int, default=1)
    p.add_argument("--channels", default="1-19", help="PMT channels, e.g. 1-19 or 1,3,5 (default 1-19)")
    p.add_argument("--threshold", type=float,
                   help="discriminator threshold for all selected channels (mss setPMTThreshold units)")
    p.add_argument("--hv", type=int, help="HV set point in V (0-1450); omit to leave the HV untouched")
    p.add_argument("--hv-timeout", type=float, default=300, help="seconds to wait for HV UP (default 300)")
    p.add_argument("--keep-hv", action="store_true", help="leave the HV on at the end of the run")
    p.add_argument("--online-timeout", type=float, default=20,
                   help="seconds to wait for the FEBs to answer on Modbus (default 20)")
    p.add_argument("-o", "--output", required=True, help="raw output file")
    p.add_argument("--duration", type=float, default=60, help="run length in s (default 60)")
    p.add_argument("--npz", help="decoded hits as .npz (default: output name with .npz)")
    p.add_argument("--no-decode", action="store_true", help="only record, do not decode")
    args = p.parse_args()

    mss = Mss(args.mss)
    channels = parse_channels(args.channels)

    info = mss("fpga.getFirmwareInfo")
    print("firmware:", info)

    defined = set(mss("febmgr.getDefinedChannels", "PMT"))
    not_pmt = [ch for ch in channels if ch not in defined]
    if not_pmt:
        print(f"skipping channels not configured as PMT in mss: {not_pmt}")
        channels = [ch for ch in channels if ch in defined]
    if not channels:
        sys.exit("no PMT channel left")

    # 1. power the FEBs, then wait for Modbus
    print(f"powering FEB channels {channels}")
    mss("febmgr.enableChannel", channels)
    online = wait_online(mss, channels, args.online_timeout)
    offline = [ch for ch in channels if ch not in online]
    print(f"online: {online}")
    if offline:
        print(f"offline (no FEB or not answering), left out: {offline}")
    if not online:
        sys.exit("no channel online")

    # 2. acquisition and trigger enable, only on the channels that answered
    mss("febmgr.enableAcqChannel", online)
    mss("febmgr.enableTriggerChannel", online)
    print(f"acquisition and trigger enabled on {online}")

    # 3. threshold
    if args.threshold is not None:
        for ch in online:
            mss("febmgr.setPMTThreshold", ch, args.threshold)
        print("threshold:", {ch: mss("febmgr.getPMTThreshold", ch) for ch in online})

    # 4. HV
    hv_on = False
    if args.hv is not None:
        if not 0 <= args.hv <= 1450:
            sys.exit("--hv must be within 0-1450 V")
        for ch in online:
            mss("febmgr.setPMTVoltageSet", ch, args.hv)
            mss("febmgr.powerPMTOn", ch)
        hv_on = True
        print(f"HV {args.hv} V requested, ramping up...")
        ok, bad = wait_hv_up(mss, online, args.hv_timeout)
        if not ok:
            print(f"HV not UP on {bad}, aborting")
            hv_off(mss, online)
            sys.exit(1)

    # 5. data taking (mpmt_acq starts and stops evproducer through mss)
    here = os.path.dirname(os.path.abspath(__file__))
    cmd = [sys.executable, os.path.join(here, "mpmt_acq.py"), "record",
           "-o", args.output, "--duration", str(args.duration),
           "--port", str(args.port), "--mss", args.mss, "--my-ip", args.my_ip,
           "--mpmt-id", str(args.mpmt_id), "--reset-fifo"]
    if not args.no_decode:
        npz = args.npz or os.path.splitext(args.output)[0] + ".npz"
        cmd += ["--decode", "--npz", npz]
    print("running:", " ".join(cmd))
    try:
        rc = subprocess.call(cmd)
    finally:
        # 6. HV off unless asked otherwise
        if hv_on and not args.keep_hv:
            hv_off(mss, online)
    sys.exit(rc)


if __name__ == "__main__":
    main()
