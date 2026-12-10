#!/usr/bin/env python3
"""
clock_monitor.py - long-term check of the mPMT clock and Tr32/TagT link
through the mpmt-mss JSON-RPC service (https://github.com/gtortone/mpmt-mss).

What it reads (every --period seconds):
  fpga.getClockStatus   -> REG_STATUS (3) + REG_CONTROL (4)
  fpga.getTr32Status    -> REG_STATUS (3) + REG_TR32_COUNT (45)
  fpga.getErrorCounters -> REG 105 (Tr32 errors) + REG 106 (TagT errors)

Firmware notes (v3.1.12 tag 1336f41 and later, e.g. test-release 81df572):
  - clockUnstable (status bit 15), cableN.lost and cableN.found are STICKY
    flags. They are cleared by reading REG_STATUS and then any register at
    an address not ending in ...C. getClockStatus does exactly that (reg 3
    then reg 4), so every poll shows only what happened since the previous
    poll. The first poll after start-up is discarded (it carries the flags
    set at power-up / MMCM lock).
  - On commit 8607ec8a (before the tag) the flags are NOT cleared by reads:
    clockUnstable stays True from power-up. Use --fw-check to see the SHA.
  - If another client (DAQ monitoring.snapshot, CLI 'status') polls the
    clock status at the same time, it also clears the flags: events it
    consumes are not seen here. Stop other pollers for a clean test.
  - The 8-bit error counters wrap at 256; increments are computed mod 256.

Usage:
  python3 clock_monitor.py --url http://<mpmt>:8000/rpc
  python3 clock_monitor.py --url http://<mpmt>:8000/rpc --period 1 \
      --duration 3600 --reset-counters --csv clock_log.csv

Only the Python standard library is needed.
"""

import argparse
import csv
import itertools
import json
import signal
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime


class RpcError(Exception):
    pass


class Rpc:
    def __init__(self, url, timeout=5.0):
        self.url = url
        self.timeout = timeout
        self._ids = itertools.count(1)

    def call(self, method, params=None):
        payload = json.dumps({"jsonrpc": "2.0", "method": method,
                              "params": params or [], "id": next(self._ids)}).encode()
        req = urllib.request.Request(self.url, data=payload,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read())
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise RpcError(f"transport: {exc}") from exc
        if data.get("error"):
            raise RpcError(f"{method}: {data['error']}")
        return data.get("result")


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def main():
    ap = argparse.ArgumentParser(description="mPMT clock / Tr32 long-term monitor (mpmt-mss RPC)")
    ap.add_argument("--url", required=True, help="RPC endpoint, e.g. http://mpmt01:8000/rpc")
    ap.add_argument("--period", type=float, default=1.0, help="poll period in seconds (default 1)")
    ap.add_argument("--duration", type=float, default=0, help="stop after N seconds (0 = until Ctrl-C)")
    ap.add_argument("--reset-counters", action="store_true",
                    help="reset the Tr32/TagT error counters at start (fpga.resetTr32counters)")
    ap.add_argument("--csv", help="write one row per poll to this CSV file")
    ap.add_argument("--quiet", action="store_true", help="print only events, not every poll")
    args = ap.parse_args()

    rpc = Rpc(args.url)

    # --- firmware identification -------------------------------------------
    try:
        fw = rpc.call("fpga.getFirmwareInfo")
        print(f"[{now()}] firmware {fw.get('version')}  sha {fw.get('commitSha')}  "
              f"built {fw.get('bitstreamDate')} {fw.get('bitstreamTime')}")
        if str(fw.get("commitSha", "")).lstrip("0").startswith("8607ec8"):
            print("  WARNING: 8607ec8a does not clear the sticky clock flags on read: "
                  "clockUnstable will stay True. Results below are not meaningful.")
    except RpcError as exc:
        print(f"[{now()}] cannot read firmware info: {exc}")
        return 2

    if args.reset_counters:
        rpc.call("fpga.resetTr32counters")
        print(f"[{now()}] Tr32/TagT error counters reset")

    # First read: clears the flags left from power-up / configuration
    first = rpc.call("fpga.getClockStatus")
    print(f"[{now()}] initial (discarded) clock status: {json.dumps(first)}")
    prev_err = rpc.call("fpga.getErrorCounters")
    print(f"[{now()}] initial error counters: {json.dumps(prev_err)}")
    print(f"[{now()}] monitoring every {args.period}s"
          + (f" for {args.duration}s" if args.duration else " (Ctrl-C to stop)"))

    totals = {k: 0 for k in ("polls", "rpc_errors", "pll_unlocked", "clock_unstable",
                             "cable1_lost", "cable1_found", "cable2_lost", "cable2_found",
                             "on_internal", "tr32_notReceived", "tr32_notAligned",
                             "tr32_arrivedEarly", "tagT_notReceived", "tagT_parityError")}

    writer = None
    csvfile = None
    if args.csv:
        csvfile = open(args.csv, "w", newline="")
        writer = csv.writer(csvfile)
        writer.writerow(["time", "pllLocked", "clockUnstable", "activeInternal", "configuredInternal",
                         "activeCable", "configuredCable",
                         "c1_ok", "c1_lost", "c1_found", "c2_ok", "c2_lost", "c2_found",
                         "tr32_received", "tr32_aligned", "tr32_early", "tagT_received", "tagT_parityOk",
                         "tr32_count", "d_tr32_nr", "d_tr32_na", "d_tr32_ae", "d_tagT_nr", "d_tagT_par"])

    stop = {"flag": False}
    signal.signal(signal.SIGINT, lambda *_: stop.__setitem__("flag", True))

    t0 = time.monotonic()
    next_t = t0
    while not stop["flag"]:
        if args.duration and time.monotonic() - t0 >= args.duration:
            break
        next_t += args.period
        try:
            clk = rpc.call("fpga.getClockStatus")
            tr = rpc.call("fpga.getTr32Status")
            err = rpc.call("fpga.getErrorCounters")
        except RpcError as exc:
            totals["rpc_errors"] += 1
            print(f"[{now()}] RPC error: {exc}")
            time.sleep(max(0.0, next_t - time.monotonic()))
            continue

        totals["polls"] += 1
        c1, c2 = clk["cable1"], clk["cable2"]
        d = {}
        for grp in ("tr32", "tagT"):
            for k, v in err[grp].items():
                d[f"{grp}_{k}"] = (v - prev_err[grp][k]) % 256
        prev_err = err

        events = []
        if not clk["pllLocked"]:
            events.append("PLL NOT LOCKED"); totals["pll_unlocked"] += 1
        if clk["clockUnstable"]:
            events.append("clockUnstable"); totals["clock_unstable"] += 1
        for n, c in (("1", c1), ("2", c2)):
            if c["lost"]:
                events.append(f"cable{n} LOST"); totals[f"cable{n}_lost"] += 1
            if c["found"]:
                events.append(f"cable{n} found"); totals[f"cable{n}_found"] += 1
        if clk["activeSource"] and not clk["configuredSource"]:
            events.append("running on INTERNAL clock (external configured)"); totals["on_internal"] += 1
        for k, v in d.items():
            if v:
                events.append(f"{k} +{v}"); totals[k] += v

        line = (f"lock={int(clk['pllLocked'])} unst={int(clk['clockUnstable'])} "
                f"src={'INT' if clk['activeSource'] else 'EXT'} cable={clk['activeCable']} "
                f"c1ok={int(c1['ok'])} c2ok={int(c2['ok'])} tr32cnt={tr['count']}")
        if events:
            print(f"[{now()}] EVENT {', '.join(events)} | {line}")
        elif not args.quiet:
            print(f"[{now()}] ok    | {line}")

        if writer:
            writer.writerow([now(), int(clk["pllLocked"]), int(clk["clockUnstable"]),
                             int(clk["activeSource"]), int(clk["configuredSource"]),
                             clk["activeCable"], clk["configuredCable"],
                             int(c1["ok"]), int(c1["lost"]), int(c1["found"]),
                             int(c2["ok"]), int(c2["lost"]), int(c2["found"]),
                             int(tr["received"]), int(tr["aligned"]), int(tr["arrivedEarly"]),
                             int(tr["tagTReceived"]), int(tr["tagTParityOk"]), tr["count"],
                             d["tr32_notReceived"], d["tr32_notAligned"], d["tr32_arrivedEarly"],
                             d["tagT_notReceived"], d["tagT_parityError"]])
            csvfile.flush()

        time.sleep(max(0.0, next_t - time.monotonic()))

    elapsed = time.monotonic() - t0
    print(f"\n[{now()}] summary after {elapsed:.0f} s, {totals['polls']} polls:")
    for k, v in totals.items():
        if k != "polls":
            print(f"  {k:20s} {v}")
    bad = sum(v for k, v in totals.items() if k not in ("polls",))
    print("  RESULT: " + ("clean, no clock/Tr32 events" if bad == 0 else "events seen, see log above"))
    if csvfile:
        csvfile.close()
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
