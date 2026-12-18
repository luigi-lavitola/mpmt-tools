#!/usr/bin/env python3
"""
mpmt_acq.py - fast raw data taking and decoding for the mPMT.

The board runs evproducer (mpmt-readout), which sends every DMA buffer
(one AXI-stream packet, closed by TLAST) as one ZMQ message from a DEALER
socket whose routing id is the mPMT id. This tool binds the ROUTER side.

  record  receive and write the messages to a raw file, nothing else in the
          loop (no parsing, no database): the receiver never slows down
          evproducer. Optionally starts/stops evproducer through mpmt-mss.
  decode  decode a raw file with numpy: PMT hits, subhits, LED and Tr32/PPS
          events, per-channel summary (rate, ADC pedestal mean/RMS, ToT),
          data-integrity checks (orphan words, zero padding, duplicates).

Examples
  # 60 s run, evproducer started/stopped through mpmt-mss
  python3 mpmt_acq.py record -o run1.raw --duration 60 \
      --mss http://<mpmt>:8000/rpc --my-ip <this-pc-ip> --decode

  # evproducer already running on the board (sending to this PC:5555)
  python3 mpmt_acq.py record -o run1.raw --max-mb 200

  python3 mpmt_acq.py decode run1.raw --npz run1.npz --csv run1.csv

Raw file format: 8-byte magic b'MPMTRAW1', then per message:
  uint32 LE  id length | id bytes | uint32 LE data length | data bytes
Data are 32-bit big-endian words (TOP_mPMT swaps the bytes before the DMA).

Word formats (firmware src/single_channel_125M.vhd, Time_block.vhd,
single_led.vhd, Tr32_channel.vhd):
  PMT head    10 000 ch(5) state(3) TagT[29:15](15) len(4)
  PMT payload 00 TagT[14:0](15) rise(4) dur(7) fall(4)
  PMT subhit  01 dT(15) rise(4) dur(7) fall(4)        dT in 4 ns ticks
  PMT tail    11 TagT[43:30](14) ADC(12) CRC(4)
  LED event   10 010 ...  (3 words)   Tr32/PPS event 10 111 ... (4 words)
TagT tick = 4 ns, TDC fine code = 250 ps (no DNL calibration here).
ToT [ns] = dur*4 + (fall - rise)*0.25; hit time [ns] = TagT*4 + rise*0.25.
With --tdc-lut the fine codes are replaced by calibrated times (see tdccal).
Sign checked on the board (2026-12-10): the 8 ns internal pulser gives
8.4 ns and 8.25 ns at two different pulser phases (rise 14/fall 0/dur 3 and
rise 2/fall 3/dur 2); the opposite sign gives 15.5 and 7.75 ns.

Requires: pyzmq, numpy (Python >= 3.8). Only the 'record --mss' option
needs network access to mpmt-mss (plain urllib).
"""

import argparse
import json
import os
import signal
import struct
import sys
import time
import urllib.request

import numpy as np

MAGIC = b"MPMTRAW1"


# --------------------------------------------------------------------------
# mpmt-mss JSON-RPC (start/stop evproducer)
# --------------------------------------------------------------------------
def mss_call(url, method, params):
    body = json.dumps({"jsonrpc": "2.0", "method": method, "params": params, "id": 1}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.loads(r.read())
    if data.get("error"):
        raise RuntimeError(f"{method}: {data['error']}")
    return data.get("result")


# --------------------------------------------------------------------------
# record
# --------------------------------------------------------------------------
def cmd_record(args):
    import zmq

    ctx = zmq.Context()
    sock = ctx.socket(zmq.ROUTER)
    sock.setsockopt(zmq.RCVHWM, 100000)
    sock.setsockopt(zmq.RCVBUF, 8 * 1024 * 1024)
    sock.setsockopt(zmq.LINGER, 0)
    sock.bind(f"tcp://*:{args.port}")
    print(f"listening on tcp://*:{args.port}")

    stop = {"flag": False}
    signal.signal(signal.SIGINT, lambda *_: stop.__setitem__("flag", True))
    signal.signal(signal.SIGTERM, lambda *_: stop.__setitem__("flag", True))

    if args.mss:
        if not args.my_ip:
            sys.exit("--mss needs --my-ip (address of this PC as seen from the board)")
        if args.reset_fifo:
            # Drop the hits accumulated while nobody was reading the DMA:
            # - REG 5 (one bit per channel, bit 19 = Tr32 channel) holds the channels in
            #   reset: their FIFO_single_channel and channel logic are cleared;
            # - REG 4 bit 9 resets the AXI-stream packet FIFO in front of the DMA.
            # REG 5 is restored afterwards, so channels kept in reset on purpose stay so.
            reg5 = mss_call(args.mss, "fpga.readRegister", [5])
            mss_call(args.mss, "fpga.writeRegister", [5, reg5 | 0xFFFFF])
            mss_call(args.mss, "fpga.setFifoReset", [True])
            time.sleep(0.01)
            mss_call(args.mss, "fpga.setFifoReset", [False])
            mss_call(args.mss, "fpga.writeRegister", [5, reg5])
            print(f"channel FIFOs and AXI-stream FIFO cleared (REG5 restored to 0x{reg5:05x})")
        print("mss:", mss_call(args.mss, "fpga.startAcquisition", [args.my_ip, args.port, args.mpmt_id]))

    max_bytes = int(args.max_mb * 1024 * 1024) if args.max_mb else 0
    n_msg = n_bytes = 0
    ids = {}
    t0 = time.monotonic()
    t_last = t0
    t_flush = t0
    b_last = 0
    poller = zmq.Poller()
    poller.register(sock, zmq.POLLIN)

    with open(args.output, "wb", buffering=4 * 1024 * 1024) as f:
        f.write(MAGIC)
        try:
            while not stop["flag"]:
                now = time.monotonic()
                if args.duration and now - t0 >= args.duration:
                    break
                if max_bytes and n_bytes >= max_bytes:
                    break
                if not poller.poll(200):
                    pass
                else:
                    # drain everything that is queued before checking the clock again
                    while True:
                        try:
                            frames = sock.recv_multipart(zmq.NOBLOCK, copy=True)
                        except zmq.Again:
                            break
                        rid, data = frames[0], frames[-1]
                        f.write(struct.pack("<I", len(rid)) + rid + struct.pack("<I", len(data)))
                        f.write(data)
                        n_msg += 1
                        n_bytes += len(data)
                        ids[rid] = ids.get(rid, 0) + 1
                if args.flush and now - t_flush >= args.flush:
                    f.flush()  # keep the file readable while the run is going
                    t_flush = now
                if now - t_last >= 1.0:
                    rate = (n_bytes - b_last) / (now - t_last) / 1e6
                    print(f"\r{now - t0:7.1f} s  {n_msg:9d} msg  {n_bytes / 1e6:9.2f} MB  {rate:6.2f} MB/s", end="", flush=True)
                    t_last, b_last = now, n_bytes
        finally:
            if args.mss:
                try:
                    print("\nmss:", mss_call(args.mss, "fpga.stopAcquisition", []))
                except Exception as exc:  # keep the data even if the stop fails
                    print(f"\nmss stop failed: {exc}")
            sock.close()
            ctx.term()

    dt = time.monotonic() - t0
    print(f"\nrecorded {n_msg} messages, {n_bytes / 1e6:.2f} MB in {dt:.1f} s -> {args.output}")
    for rid, n in ids.items():
        print(f"  mPMT id {rid!r}: {n} messages")
    if args.decode:
        decode_file(args.output, args.npz, args.csv, args.hex, args.tdc_lut)


# --------------------------------------------------------------------------
# decode
# --------------------------------------------------------------------------
def read_raw(path):
    """Return (words as big-endian uint32 array, message start index array, ids list)."""
    chunks, starts, ids = [], [], []
    pos = 0
    with open(path, "rb") as f:
        if f.read(8) != MAGIC:
            raise ValueError("not an mpmt_acq raw file")
        while True:
            hdr = f.read(4)
            if len(hdr) < 4:
                break
            (lid,) = struct.unpack("<I", hdr)
            rid = f.read(lid)
            (ldat,) = struct.unpack("<I", f.read(4))
            data = f.read(ldat)
            if len(data) < ldat:
                break  # truncated last record
            n = ldat // 4
            starts.append(pos)
            ids.append(rid)
            chunks.append(np.frombuffer(data[: n * 4], dtype=">u4"))
            pos += n
    words = np.concatenate(chunks).astype(np.uint32) if chunks else np.zeros(0, np.uint32)
    return words, np.array(starts, dtype=np.int64), ids


def decode_words(w):
    hdr = w >> 30
    typ = (w >> 27) & 0x7
    head_idx = np.flatnonzero(hdr == 2)
    tail_idx = np.flatnonzero(hdr == 3)
    stats = {"words": int(w.size), "zero_words": int(np.count_nonzero(w == 0)),
             "heads": int(head_idx.size), "tails": int(tail_idx.size)}

    # pair every head with the first tail after it, and require no other head in between
    k = np.searchsorted(tail_idx, head_idx, side="right")
    has_tail = k < tail_idx.size
    t_of_h = np.where(has_tail, tail_idx[np.minimum(k, tail_idx.size - 1)], -1)
    next_head = np.append(head_idx[1:], w.size)
    good = has_tail & (t_of_h < next_head)
    stats["heads_without_tail"] = int(np.count_nonzero(~good))
    h, t = head_idx[good], t_of_h[good]
    ht = typ[h]

    covered = np.zeros(w.size, bool)
    lens = t - h + 1
    if h.size:
        # mark words that belong to a complete event
        idx = np.repeat(h, lens) + (np.arange(lens.sum()) - np.repeat(np.cumsum(lens) - lens, lens))
        covered[idx] = True
    stats["orphan_words_nonzero"] = int(np.count_nonzero(~covered & (w != 0)))

    # --- PMT hits -----------------------------------------------------------
    pm = ht == 0
    ph, pt = h[pm], t[pm]
    ok = (pt - ph >= 2) & (hdr[np.minimum(ph + 1, w.size - 1)] == 0)
    stats["pmt_bad_payload"] = int(np.count_nonzero(~ok))
    ph, pt = ph[ok], pt[ok]
    hw, pw, tw = w[ph], w[ph + 1], w[pt]
    tagt = ((tw.astype(np.uint64) >> 16) & 0x3FFF) << 30 | ((hw.astype(np.uint64) >> 4) & 0x7FFF) << 15 \
        | ((pw.astype(np.uint64) >> 15) & 0x7FFF)
    rise = ((pw >> 11) & 0xF).astype(np.int16)
    dur = ((pw >> 4) & 0x7F).astype(np.int16)
    fall = (pw & 0xF).astype(np.int16)
    hits = {
        "channel": ((hw >> 22) & 0x1F).astype(np.int16),
        "state": ((hw >> 19) & 0x7).astype(np.int8),
        "len": (hw & 0xF).astype(np.int8),
        "tagt": tagt,
        "rise": rise, "dur": dur, "fall": fall,
        "tot_ns": dur * 4.0 + (fall - rise) * 0.25,
        "t_ns": tagt.astype(np.float64) * 4.0 + rise * 0.25,
        "adc": ((tw >> 4) & 0xFFF).astype(np.int16),
        "crc": (tw & 0xF).astype(np.int8),
        "nsub": (pt - ph - 2).astype(np.int16),
    }
    # duplicates: identical (channel, TagT, fine codes, ADC)
    if tagt.size:
        key = np.stack([hits["channel"].astype(np.uint64), tagt, pw.astype(np.uint64), tw.astype(np.uint64)], 1)
        _, inv, cnt = np.unique(key, axis=0, return_inverse=True, return_counts=True)
        hits["dup"] = (cnt[inv.ravel()] > 1)
        stats["pmt_duplicate_hits"] = int(np.count_nonzero(cnt > 1) and (cnt[cnt > 1] - 1).sum())
    else:
        hits["dup"] = np.zeros(0, bool)
        stats["pmt_duplicate_hits"] = 0
    # monotonic time per channel (old data re-sent shows up as time going back)
    back = 0
    for ch in np.unique(hits["channel"]):
        tt = tagt[hits["channel"] == ch]
        back += int(np.count_nonzero(np.diff(tt.astype(np.int64)) < 0))
    stats["pmt_time_going_back"] = back

    stats["pmt_hits"] = int(ph.size)
    stats["led_events"] = int(np.count_nonzero(ht == 2))
    stats["pps_events"] = int(np.count_nonzero(ht == 7))
    stats["other_type_events"] = int(np.count_nonzero((ht != 0) & (ht != 2) & (ht != 3) & (ht != 7)))
    return hits, stats


# --------------------------------------------------------------------------
# TDC fine-code calibration (code density)
# --------------------------------------------------------------------------
# The fine TDC splits the 4 ns clock period in 16 codes that are not all 250 ps
# wide. With hits whose phase is uncorrelated with the clock (dark counts, an
# external generator), the occupancy of each code is proportional to its width.
# The LUT gives, per channel and per edge, the time of each code in ns measured
# from the start of the 4 ns period, using the same convention as the nominal
# code*0.25 (bin centre - half a nominal bin): a perfect TDC gives code*0.25.
LUT_MIN_HITS = 20000


def code_density_lut(codes):
    width = np.bincount(codes, minlength=16)[:16] / codes.size * 4.0
    edges = np.concatenate([[0.0], np.cumsum(width)])
    return (edges[:-1] + edges[1:]) / 2 - 0.125, width


def cmd_tdccal(args):
    if args.input.endswith(".npz"):
        hits = dict(np.load(args.input))
    else:
        hits, _ = decode_words(read_raw(args.input)[0])
    out = {"source": os.path.basename(args.input), "units": "ns from the start of the 4 ns period, "
           "same convention as code*0.25", "channels": {}}
    print(f"{'ch':>3} {'hits':>8}  {'rise DNL rms':>12} {'max':>6}  {'fall DNL rms':>12} {'max':>6}  narrowest code")
    for ch in np.unique(hits["channel"]):
        m = hits["channel"] == ch
        if m.sum() < args.min_hits:
            print(f"{ch:3d} {m.sum():8d}  skipped (fewer than {args.min_hits} hits)")
            continue
        lr, wr = code_density_lut(hits["rise"][m].astype(int))
        lf, wf = code_density_lut(hits["fall"][m].astype(int))
        out["channels"][str(int(ch))] = {"hits": int(m.sum()), "rise": np.round(lr, 4).tolist(),
                                         "fall": np.round(lf, 4).tolist(),
                                         "rise_width": np.round(wr, 4).tolist(), "fall_width": np.round(wf, 4).tolist()}
        dr, df = wr / 0.25 - 1, wf / 0.25 - 1
        print(f"{ch:3d} {m.sum():8d}  {dr.std():12.3f} {np.abs(dr).max():6.3f}  {df.std():12.3f} {np.abs(df).max():6.3f}"
              f"  rise {wr.argmin()} ({wr.min() * 1e3:.0f} ps), fall {wf.argmin()} ({wf.min() * 1e3:.0f} ps)")
    with open(args.output, "w") as f:
        json.dump(out, f, indent=1)
    print(f"LUT for {len(out['channels'])} channel(s) -> {args.output}")


def apply_tdc_lut(hits, path):
    with open(path) as f:
        lut = json.load(f)["channels"]
    cal = np.zeros(hits["channel"].size, bool)
    for ch, l in lut.items():
        m = hits["channel"] == int(ch)
        if not m.any():
            continue
        lr, lf = np.asarray(l["rise"]), np.asarray(l["fall"])
        r, fl = hits["rise"][m].astype(int), hits["fall"][m].astype(int)
        hits["t_ns"][m] = hits["tagt"][m].astype(np.float64) * 4.0 + lr[r]
        hits["tot_ns"][m] = hits["dur"][m] * 4.0 + (lf[fl] - lr[r])
        cal |= m
    hits["tdc_cal"] = cal
    print(f"TDC LUT {path}: calibrated {int(cal.sum())} of {cal.size} hits "
          f"(channels {sorted(int(c) for c in lut)})")


def summarize(hits, stats):
    print("\n== data integrity ==")
    for k, v in stats.items():
        print(f"  {k:24s} {v}")
    n = hits["channel"].size
    if not n:
        print("no PMT hits")
        return
    tagt = np.sort(hits["tagt"].astype(np.int64))
    span_s = (tagt[-1] - tagt[0]) * 4e-9 if n > 1 else 0.0
    dts = np.diff(tagt) * 4e-9
    gaps = dts[dts > 1.0]
    live_s = span_s - gaps.sum()          # time with data, gaps > 1 s excluded
    print(f"\n== PMT hits: {n}  (TagT span {span_s:.3f} s, live {live_s:.3f} s, {gaps.size} gaps > 1 s"
          + (f": {', '.join(f'{g:.1f}' for g in gaps[:5])} s" if gaps.size else "") + ") ==")
    if gaps.size:
        print("  note: a gap usually means stale hits left in the FIFO before the run (use --reset-fifo)")
    span_s = live_s
    print("  ch      hits    rate[Hz]  ADC mean   ADC rms  ADC med   ToT mean[ns]  w/subhits")
    for ch in np.unique(hits["channel"]):
        m = hits["channel"] == ch
        a = hits["adc"][m].astype(np.float64)
        rate = m.sum() / span_s if span_s > 0 else float("nan")
        print(f"  {ch:2d} {m.sum():9d} {rate:11.1f} {a.mean():9.1f} {a.std():9.2f} {np.median(a):8.0f}"
              f" {hits['tot_ns'][m].mean():13.2f} {np.count_nonzero(hits['nsub'][m]):10d}")


def decode_leds(w):
    """LED flash packets (single_led.vhd), 3 words:
         10 010 addr(5) fired(7) DAC(12) burst[13:11]
         00 burst[10:0] TagT[43:25]
         11 TagT[24:0] 00000
    addr is the firmware channel of the LED-FEB connector, burst the flash index
    in the burst (0 = first flash), TagT the flash time in global time."""
    h = np.flatnonzero(((w >> 30) == 2) & (((w >> 27) & 0x7) == 2))
    h = h[h + 2 < w.size]
    ok = ((w[h + 1] >> 30) == 0) & ((w[h + 2] >> 30) == 3) & ((w[h + 2] & 0x1F) == 0)
    bad = int(np.count_nonzero(~ok))
    h = h[ok]
    w1, w2, w3 = (w[h + i].astype(np.uint64) for i in range(3))
    return {
        "led_addr": ((w1 >> 22) & 0x1F).astype(np.int16),
        "led_fired": ((w1 >> 15) & 0x7F).astype(np.int16),
        "led_dac": ((w1 >> 3) & 0xFFF).astype(np.int16),
        "led_burst": (((w1 & 0x7) << 11) | ((w2 >> 19) & 0x7FF)).astype(np.int32),
        "led_tagt": ((w2 & 0x7FFFF) << 25) | ((w3 >> 5) & 0x1FFFFFF),
    }, bad


def summarize_leds(leds, bad):
    n = leds["led_addr"].size
    print(f"\n== LED flashes: {n}  (malformed packets: {bad}) ==")
    if not n:
        return
    print("  addr  flashes  idx first..last  missing  dup  fired  DAC     first TagT     dT mean[ns]  dT min..max[ns]")
    for a in np.unique(leds["led_addr"]):
        m = leds["led_addr"] == a
        idx, t = leds["led_burst"][m], leds["led_tagt"][m].astype(np.int64)
        # every burst restarts from index 0: count missing indices within each burst
        starts = np.flatnonzero(np.diff(idx, prepend=idx[0] + 1) <= 0)
        missing = sum(int(idx[s:e].max()) + 1 - np.unique(idx[s:e]).size
                      for s, e in zip(starts, np.append(starts[1:], idx.size)))
        dup = idx.size - np.unique(np.stack([idx.astype(np.int64), t], 1), axis=0).shape[0]
        dt = np.diff(t) * 4.0
        dts = f"{dt.mean():11.1f}  {dt.min():.0f}..{dt.max():.0f}" if dt.size else ""
        print(f"  {a:4d} {m.sum():8d}  {idx[0]:5d}..{idx[-1]:<5d} {missing:8d} {dup:4d}"
              f"  {sorted(set(leds['led_fired'][m].tolist()))!s:6s} {sorted(set(leds['led_dac'][m].tolist()))!s:6s}"
              f" {t[0]:14d}  {dts}  ({starts.size} burst(s))")


def decode_ext_trig(w):
    """External trigger packets (ext_trig_channel.vhd, Manchester frames on EXT_TRG), 3 words:
         10 011 crc_ok 00 data[27:4]
         00 data[3:0] TagT[43:18]
         11 TagT[17:0] 000000000000
    TagT is latched when the frame is decoded (~2.4 us after its start bit)."""
    h = np.flatnonzero(((w >> 30) == 2) & (((w >> 27) & 0x7) == 3))
    h = h[h + 2 < w.size]
    ok = ((w[h + 1] >> 30) == 0) & ((w[h + 2] >> 30) == 3) & ((w[h + 2] & 0xFFF) == 0)
    bad = int(np.count_nonzero(~ok))
    h = h[ok]
    w1, w2, w3 = (w[h + i].astype(np.uint64) for i in range(3))
    return {
        "trg_crc_ok": ((w1 >> 26) & 0x1).astype(bool),
        "trg_data": (((w1 & 0xFFFFFF) << 4) | ((w2 >> 26) & 0xF)).astype(np.uint32),
        "trg_tagt": ((w2 & 0x3FFFFFF) << 18) | ((w3 >> 12) & 0x3FFFF),
    }, bad


def summarize_ext_trig(trg, bad):
    n = trg["trg_data"].size
    print(f"\n== External trigger frames: {n}  (malformed packets: {bad}) ==")
    if not n:
        return
    good = trg["trg_crc_ok"]
    d, t = trg["trg_data"][good].astype(np.int64), trg["trg_tagt"][good].astype(np.int64)
    print(f"  CRC ok: {good.sum()}   CRC bad: {(~good).sum()}")
    if d.size:
        # with the MCC bench source in counter mode, data is a 28-bit frame counter
        step = np.diff(d) % (1 << 28)
        print(f"  data first..last: {d[0]}..{d[-1]}   steps != 1: {np.count_nonzero(step != 1)}"
              f"   missing (counter mode): {int(np.sum(step[step > 1] - 1))}")
        if t.size > 1:
            dt = np.diff(t) * 4.0
            print(f"  first TagT {t[0]}   dT mean {dt.mean():.1f} ns   min..max {dt.min():.0f}..{dt.max():.0f} ns")


def decode_file(path, npz=None, csv=None, hexout=None, tdc_lut=None):
    w, starts, ids = read_raw(path)
    if hexout:
        # one 32-bit word per line, as utils/event-receiver-file.py (Ale-ander/mpmt-readout) writes it,
        # so that utils/data-parser-V2.py can read it
        np.savetxt(hexout, w[:, None], fmt="%08x")
        print(f"{w.size} words written to {hexout}")
    print(f"{path}: {len(starts)} messages, {w.size} words, mPMT ids {sorted(set(ids))}")
    hits, stats = decode_words(w)
    stats["messages"] = len(starts)
    if tdc_lut:
        apply_tdc_lut(hits, tdc_lut)
    summarize(hits, stats)
    leds, led_bad = decode_leds(w)
    if leds["led_addr"].size or led_bad:
        summarize_leds(leds, led_bad)
    trg, trg_bad = decode_ext_trig(w)
    if trg["trg_data"].size or trg_bad:
        summarize_ext_trig(trg, trg_bad)
    if npz:
        np.savez_compressed(npz, **hits, **leds, **trg)
        print(f"\nhits saved to {npz}")
    if csv:
        cols = ["channel", "tagt", "t_ns", "rise", "dur", "fall", "tot_ns", "adc", "nsub", "state", "crc", "dup"]
        arr = np.column_stack([hits[c].astype(np.float64) for c in cols])
        np.savetxt(csv, arr, delimiter=",", header=",".join(cols), comments="",
                   fmt=["%d", "%d", "%.3f", "%d", "%d", "%d", "%.3f", "%d", "%d", "%d", "%d", "%d"])
        print(f"hits saved to {csv}")
    return hits, stats


def cmd_decode(args):
    decode_file(args.input, args.npz, args.csv, args.hex, args.tdc_lut)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("record", help="receive evproducer data into a raw file")
    r.add_argument("-o", "--output", required=True)
    r.add_argument("--port", type=int, default=5555)
    r.add_argument("--duration", type=float, default=0, help="seconds (0 = until Ctrl-C)")
    r.add_argument("--max-mb", type=float, default=0, help="stop after this many MB")
    r.add_argument("--flush", type=float, default=30,
                   help="write the data to disk every N seconds, so the file can be analysed during the run "
                        "(default 30, 0 = only when the 4 MB buffer is full)")
    r.add_argument("--mss", help="mpmt-mss RPC URL: start/stop evproducer automatically")
    r.add_argument("--my-ip", help="IP of this PC as seen from the board (with --mss)")
    r.add_argument("--mpmt-id", type=int, default=1)
    r.add_argument("--reset-fifo", action="store_true",
                   help="with --mss: clear channel FIFOs and the AXI-stream FIFO before starting (drops stale hits)")
    r.add_argument("--decode", action="store_true", help="decode and summarize at the end")
    r.add_argument("--npz")
    r.add_argument("--csv")
    r.add_argument("--hex", help="also write the words as hex text (input of data-parser-V2.py)")
    r.add_argument("--tdc-lut", help="with --decode: TDC fine-code calibration (JSON written by tdccal)")
    r.set_defaults(func=cmd_record)

    d = sub.add_parser("decode", help="decode a raw file")
    d.add_argument("input")
    d.add_argument("--npz")
    d.add_argument("--csv")
    d.add_argument("--hex", help="also write the words as hex text (input of data-parser-V2.py)")
    d.add_argument("--tdc-lut", help="TDC fine-code calibration (JSON written by tdccal)")
    d.set_defaults(func=cmd_decode)

    c = sub.add_parser("tdccal", help="code-density calibration of the TDC fine codes, per channel and edge "
                                      "(needs hits uncorrelated with the clock: dark counts, external generator)")
    c.add_argument("input", help="raw file or .npz from decode")
    c.add_argument("-o", "--output", required=True, help="LUT file (JSON)")
    c.add_argument("--min-hits", type=int, default=LUT_MIN_HITS, help=f"minimum hits per channel (default {LUT_MIN_HITS})")
    c.set_defaults(func=cmd_tdccal)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
