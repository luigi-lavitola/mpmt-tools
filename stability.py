#!/usr/bin/env python3
"""
Stability of charge (ADC), ToT and rate over time, in time chunks.

Input: the .npz written by `mpmt_acq.py ... --npz`.

  python stability.py run.npz --chunk 30 --channel 2 --png run_stability.png

Stale hits left in the FIFO before the run are dropped: the analysis starts
at the first hit followed by a regular interval (if --period is given) or
after the last gap longer than --max-gap seconds.
"""
import argparse

import numpy as np


def select_hits(d, channel, max_gap):
    ch = d["channel"]
    k = np.ones(len(ch), bool) if channel is None else (ch == channel)
    t = d["t_ns"][k].astype(np.float64) / 1e9
    order = np.argsort(t, kind="stable")
    t = t[order]
    adc = d["adc"][k][order].astype(np.float64)
    tot = d["tot_ns"][k][order].astype(np.float64)
    # drop everything before the last large gap (stale hits from before the run)
    gaps = np.nonzero(np.diff(t) > max_gap)[0]
    start = gaps[-1] + 1 if len(gaps) else 0
    return t[start:], adc[start:], tot[start:], start


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("npz")
    ap.add_argument("--chunk", type=float, default=30.0, help="chunk length in seconds (default 30)")
    ap.add_argument("--channel", type=int, default=None, help="firmware channel number (0-based, as in the decoder)")
    ap.add_argument("--max-gap", type=float, default=1.0, help="gap (s) that marks stale hits before the run")
    ap.add_argument("--png", help="write a plot of ADC, ToT and rate vs time")
    a = ap.parse_args()

    d = np.load(a.npz)
    t, adc, tot, dropped = select_hits(d, a.channel, a.max_gap)
    t0 = t[0]
    rel = t - t0
    nchunk = int(np.floor(rel[-1] / a.chunk))
    if nchunk < 2:
        raise SystemExit("run too short for this chunk length")

    rows = []
    for i in range(nchunk):
        k = (rel >= i * a.chunk) & (rel < (i + 1) * a.chunk)
        n = k.sum()
        rows.append((
            (i + 0.5) * a.chunk, n, n / a.chunk,
            adc[k].mean(), adc[k].std(ddof=1), adc[k].std(ddof=1) / np.sqrt(n),
            tot[k].mean(), tot[k].std(ddof=1) / np.sqrt(n),
        ))
    r = np.array(rows)
    tc, n, rate, am, asd, aerr, tm, terr = r.T

    print(f"{a.npz}: {len(t)} hits used ({dropped} stale dropped), {nchunk} chunks of {a.chunk:g} s")
    print(f"{'t[s]':>7} {'hits':>7} {'rate':>8} {'ADC mean':>9} {'+-':>5} {'ADC sd':>7} {'ToT[ns]':>8} {'+-':>5}")
    for row in rows:
        print("%7.0f %7d %8.1f %9.2f %5.2f %7.2f %8.3f %5.3f" % (row[0], row[1], row[2], row[3], row[5], row[4], row[6], row[7]))

    def trend(y, e):
        p, cov = np.polyfit(tc, y, 1, w=1 / e, cov="unscaled")
        chi2 = np.sum(((y - np.polyval(p, tc)) / e) ** 2)
        return p[0], np.sqrt(cov[0, 0]), chi2 / (len(y) - 2)

    s_adc, e_adc, c_adc = trend(am, aerr)
    s_tot, e_tot, c_tot = trend(tm, terr)
    span_min = (tc[-1] - tc[0]) / 60
    print()
    print(f"ADC mean: overall {adc.mean():.2f}, chunk spread (max-min) {am.max() - am.min():.2f} ADC, "
          f"rms of chunk means {am.std(ddof=1):.2f} (expected from statistics {aerr.mean():.2f})")
    print(f"          slope {s_adc * 60:+.3f} +- {e_adc * 60:.3f} ADC/min "
          f"({s_adc * 60 / adc.mean() * 1e2:+.4f} %/min), chi2/ndf of linear fit {c_adc:.2f}")
    print(f"ToT mean: overall {tot.mean():.3f} ns, slope {s_tot * 60 * 1e3:+.2f} +- {e_tot * 60 * 1e3:.2f} ps/min, "
          f"chi2/ndf {c_tot:.2f}")
    print(f"rate:     {rate.mean():.2f} Hz, min {rate.min():.1f}, max {rate.max():.1f}")
    print(f"span of chunk centres: {span_min:.1f} min")

    if a.png:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        fig, axs = plt.subplots(3, 1, figsize=(8, 7.5), dpi=130, sharex=True)
        tmin = tc / 60
        for ax, y, e, lab in ((axs[0], am, aerr, "ADC mean"), (axs[1], tm, terr, "ToT (ns)"), (axs[2], rate, None, "rate (Hz)")):
            ax.errorbar(tmin, y, yerr=e, fmt="o", ms=4, color="#257de0", ecolor="#257de0", elinewidth=1.2, capsize=0)
            ax.set_ylabel(lab)
            ax.grid(axis="y", color="#e5e5e5", lw=0.8)
            ax.set_axisbelow(True)
            for sp in ("top", "right"):
                ax.spines[sp].set_visible(False)
            for sp in ("left", "bottom"):
                ax.spines[sp].set_color("#999")
        axs[0].text(0.99, 0.95, f"slope {s_adc * 60:+.2f} ± {e_adc * 60:.2f} ADC/min", transform=axs[0].transAxes,
                    ha="right", va="top", fontsize=9)
        axs[1].text(0.99, 0.95, f"slope {s_tot * 60 * 1e3:+.1f} ± {e_tot * 60 * 1e3:.1f} ps/min", transform=axs[1].transAxes,
                    ha="right", va="top", fontsize=9)
        axs[2].set_xlabel("time (min)")
        fig.tight_layout()
        fig.savefig(a.png)
        print(f"plot -> {a.png}")


if __name__ == "__main__":
    main()
