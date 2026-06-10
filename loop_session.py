#!/usr/bin/env python3
"""Alternating-pass biofeedback SESSION CONTROLLER -- READ pass <-> STIM pass.

This is a *timing + logging* tool for the user's own EMG/ECG biofeedback rig.
It cycles a session between two kinds of pass and logs everything to CSV so
signals can be compared across sessions over time:

  * READ pass  -- records the user's EMG/ECG from the Arduino (the flashed
    ad8232_emg.ino sketch streams raw analogRead at 115200 on COM5), computes
    the rectified envelope + simple features, and LOGS them. Reading the body is
    passive and safe.

  * STIM pass  -- the software ONLY shows a clear on-screen CUE
    ("PEMF PASS -- run your certified PEMF device now") with a countdown timer,
    and LOGS that a stim pass happened (start timestamp, planned duration). The
    user operates THEIR OWN certified PEMF device by hand. This program produces
    no signal of any kind toward the body during a stim pass.

=============================================================================
 ABSOLUTE SAFETY BOUNDARY  --  read this, it is also enforced by the design
=============================================================================
 This controller NEVER drives any stimulation / PEMF / current / EMF / voltage
 into the body. It has NO OUTPUT STAGE to any electrode, coil, DAC, relay, or
 actuator. The STIM pass is purely a *cue + countdown + log entry*. The actual
 PEMF energy comes from the user's OWN certified PEMF device, which the user
 operates themselves.

   - Reading a biosignal from the skin (what the READ pass does) is safe.
   - Putting energy INTO the body is clinician / certified-device territory and
     is deliberately OUT OF SCOPE here.

 This is a maker / biofeedback *timing* tool. It is NOT a medical device and is
 NOT treatment or diagnosis for any condition. Energy-into-the-body should only
 ever be done with a certified device and, ideally, with a clinician.
=============================================================================

The serial / EMG signal logic is reused verbatim from emg_pong.py (same
SimEMGSource, SerialEMGSource, EMGProcessor, envelope + auto-calibration), so
behaviour matches the existing muscle-pong rig. This file does NOT touch or
change emg_pong.py / emg_gui.py -- the existing rig is unaffected.

Run it:
    # 3-cycle session on the real sensor: 30 s read, 20 s stim, x3
    python loop_session.py --serial COM5 --cycles 3 --read 30 --stim 20

    # same alternation with synthetic EMG, no hardware:
    python loop_session.py --sim --cycles 3 --read 30 --stim 20

    # quick verifiable demo:
    python loop_session.py --sim --cycles 2 --read 3 --stim 2

    # ~2 short cycles then exit 0 (CI / smoke test):
    python loop_session.py --selftest

    python loop_session.py --help
"""

from __future__ import annotations

import argparse
import csv
import os
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterator, List, Optional

# --------------------------------------------------------------------------- #
# Reuse the proven EMG/serial logic from emg_pong.py so the read pass behaves
# identically to the existing rig (same envelope, threshold, auto-calibration,
# and the same serial parsing for the ad8232_emg.ino sketch on COM5 @ 115200).
# --------------------------------------------------------------------------- #
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from emg_pong import (  # noqa: E402
    ADC_MAX,
    EMGProcessor,
    EMGProcessorConfig,
    SimEMGSource,
    SerialEMGSource,
)

# Leads-off sentinel emitted by ad8232_emg.ino when an electrode lifts off the
# skin (matches emg_gui.py). Treated as "missing sample", never as a signal.
SENTINEL_LEADS_OFF = -1

# CSV schema version, bumped if columns ever change.
CSV_SCHEMA_VERSION = 1

# Phase labels.
PHASE_READ = "READ"
PHASE_STIM = "STIM"


# --------------------------------------------------------------------------- #
# Per-read-pass feature accumulation. We log a compact set of envelope/raw
# features so successive sessions can be compared (does the signal change?).
# --------------------------------------------------------------------------- #
@dataclass
class ReadFeatures:
    signal: str = "EMG"
    n_samples: int = 0
    n_leads_off: int = 0
    flex_ticks: int = 0          # envelope above threshold at a feature tick
    feature_ticks: int = 0       # how many feature snapshots were taken
    raw_min: float = float("inf")
    raw_max: float = float("-inf")
    raw_sum: float = 0.0
    _env_samples: List[float] = field(default_factory=list)
    _raw_samples: List[float] = field(default_factory=list)

    def add_raw(self, raw: float) -> None:
        self.n_samples += 1
        self.raw_min = min(self.raw_min, raw)
        self.raw_max = max(self.raw_max, raw)
        self.raw_sum += raw
        # Keep a bounded reservoir-ish sample for RMS/std without unbounded RAM.
        if len(self._raw_samples) < 20000:
            self._raw_samples.append(raw)

    def add_feature(self, envelope: float, flexing: bool) -> None:
        self.feature_ticks += 1
        if flexing:
            self.flex_ticks += 1
        if len(self._env_samples) < 20000:
            self._env_samples.append(envelope)

    # -- derived summary metrics ------------------------------------------- #
    @property
    def raw_mean(self) -> float:
        return self.raw_sum / self.n_samples if self.n_samples else 0.0

    @property
    def env_mean(self) -> float:
        return statistics.fmean(self._env_samples) if self._env_samples else 0.0

    @property
    def env_max(self) -> float:
        return max(self._env_samples) if self._env_samples else 0.0

    @property
    def env_std(self) -> float:
        if len(self._env_samples) < 2:
            return 0.0
        return statistics.pstdev(self._env_samples)

    @property
    def raw_rms(self) -> float:
        if not self._raw_samples:
            return 0.0
        mean = sum(self._raw_samples) / len(self._raw_samples)
        var = sum((v - mean) ** 2 for v in self._raw_samples) / len(self._raw_samples)
        return var ** 0.5  # RMS *about the mean* = AC content (DC removed)

    @property
    def flex_fraction(self) -> float:
        return self.flex_ticks / self.feature_ticks if self.feature_ticks else 0.0


# --------------------------------------------------------------------------- #
# CSV logger. One file per session, timestamped. Two row kinds share the file
# (phase column distinguishes them); read passes also stream per-tick feature
# rows so the live envelope over time is preserved for later analysis.
# --------------------------------------------------------------------------- #
CSV_HEADER = [
    "schema_version",
    "session_id",
    "row_type",        # "session_start" | "read_tick" | "read_summary" |
                       # "stim_start" | "stim_end" | "session_end"
    "cycle",           # 1-based cycle index (0 for session-level rows)
    "phase",           # READ | STIM | "" for session-level rows
    "wall_time_iso",   # ISO-8601 timestamp
    "elapsed_s",       # seconds since session start
    "signal",          # EMG | ECG
    "duration_s",      # planned/actual duration for start/end/summary rows
    "n_samples",       # read passes: raw samples seen
    "n_leads_off",     # read passes: leads-off sentinels seen
    "raw_mean",
    "raw_rms",
    "raw_min",
    "raw_max",
    "env_mean",        # mean envelope (ADC units)
    "env_max",
    "env_std",
    "env_frac",        # instantaneous envelope / ADC_MAX (read_tick rows)
    "flex_fraction",   # fraction of feature ticks above threshold
    "note",            # human-readable note (cue text, markers, etc.)
]


class SessionLogger:
    def __init__(self, path: str, session_id: str, t0: float):
        self.path = path
        self.session_id = session_id
        self.t0 = t0
        self._fh = open(path, "w", newline="", encoding="utf-8")
        self._w = csv.writer(self._fh)
        self._w.writerow(CSV_HEADER)
        self._fh.flush()

    def _row(self, **kw) -> None:
        row = {k: "" for k in CSV_HEADER}
        row["schema_version"] = CSV_SCHEMA_VERSION
        row["session_id"] = self.session_id
        row["wall_time_iso"] = datetime.now().isoformat(timespec="milliseconds")
        row["elapsed_s"] = f"{time.monotonic() - self.t0:.3f}"
        row.update(kw)
        self._w.writerow([row[k] for k in CSV_HEADER])
        self._fh.flush()

    def session_start(self, signal: str, cycles: int, read_s: float,
                      stim_s: float, source: str) -> None:
        self._row(
            row_type="session_start", cycle=0, phase="", signal=signal,
            note=(f"cycles={cycles} read_s={read_s} stim_s={stim_s} "
                  f"source={source} SAFETY=stim-is-cue+log-only-no-output-to-body"),
        )

    def read_tick(self, cycle: int, signal: str, env_frac: float,
                  flexing: bool) -> None:
        self._row(
            row_type="read_tick", cycle=cycle, phase=PHASE_READ, signal=signal,
            env_frac=f"{env_frac:.4f}",
            note="FLEX" if flexing else "rest",
        )

    def read_summary(self, cycle: int, signal: str, duration_s: float,
                     f: ReadFeatures) -> None:
        self._row(
            row_type="read_summary", cycle=cycle, phase=PHASE_READ, signal=signal,
            duration_s=f"{duration_s:.3f}",
            n_samples=f.n_samples, n_leads_off=f.n_leads_off,
            raw_mean=f"{f.raw_mean:.3f}", raw_rms=f"{f.raw_rms:.3f}",
            raw_min=("" if f.raw_min == float("inf") else f"{f.raw_min:.1f}"),
            raw_max=("" if f.raw_max == float("-inf") else f"{f.raw_max:.1f}"),
            env_mean=f"{f.env_mean:.3f}", env_max=f"{f.env_max:.3f}",
            env_std=f"{f.env_std:.3f}", flex_fraction=f"{f.flex_fraction:.4f}",
            note="read-pass summary",
        )

    def stim_start(self, cycle: int, duration_s: float, cue: str) -> None:
        self._row(
            row_type="stim_start", cycle=cycle, phase=PHASE_STIM,
            duration_s=f"{duration_s:.3f}",
            note=f"CUE-ONLY (no output to body): {cue}",
        )

    def stim_end(self, cycle: int, duration_s: float) -> None:
        self._row(
            row_type="stim_end", cycle=cycle, phase=PHASE_STIM,
            duration_s=f"{duration_s:.3f}",
            note="stim cue window elapsed (user operated their own certified device)",
        )

    def session_end(self, n_cycles_done: int, total_s: float) -> None:
        self._row(
            row_type="session_end", cycle=0, phase="",
            duration_s=f"{total_s:.3f}",
            note=f"cycles_completed={n_cycles_done}",
        )

    def close(self) -> None:
        try:
            self._fh.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# Console display helpers. Reuse the ASCII envelope-bar idea from emg_pong.py's
# AsciiRenderer, kept simple here (single status line, in-place update).
# --------------------------------------------------------------------------- #
def _bar(frac: float, width: int = 32) -> str:
    frac = max(0.0, min(1.0, frac))
    fill = int(frac * width)
    return "#" * fill + "." * (width - fill)


class ConsoleDisplay:
    """In-place single-line status during a pass; full lines for banners."""

    def __init__(self, quiet: bool = False):
        self.quiet = quiet
        self._dirty = False

    def banner(self, text: str) -> None:
        if self.quiet:
            return
        self._newline_if_dirty()
        sys.stdout.write(text + "\n")
        sys.stdout.flush()

    def status(self, text: str) -> None:
        if self.quiet:
            return
        sys.stdout.write("\r\033[K" + text)
        sys.stdout.flush()
        self._dirty = True

    def _newline_if_dirty(self) -> None:
        if self._dirty:
            sys.stdout.write("\n")
            sys.stdout.flush()
            self._dirty = False

    def end_status(self) -> None:
        self._newline_if_dirty()


# --------------------------------------------------------------------------- #
# Source construction -- identical selection logic to emg_pong.build_source,
# minus the ideomotor branch (not relevant to a read/stim session).
# --------------------------------------------------------------------------- #
def build_source(serial_port: Optional[str], sim: bool, seed: int,
                 baud: int = 115200) -> Iterator:
    if serial_port:
        return SerialEMGSource(serial_port, baud=baud)
    return SimEMGSource(seed=seed)


def _coerce_sample(sample) -> float:
    """SerialEMGSource/SimEMGSource yield floats; SerialEMGSource never returns
    the raw -1 sentinel (it clamps to >=0), but a real stream can momentarily
    surface a negative via parsing. Map negatives to the leads-off sentinel."""
    try:
        v = float(sample)
    except (TypeError, ValueError):
        return float(SENTINEL_LEADS_OFF)
    return v if v >= 0 else float(SENTINEL_LEADS_OFF)


# --------------------------------------------------------------------------- #
# READ pass: pull samples for `duration_s`, feed the envelope, log per-tick
# features + a summary row. Returns the accumulated ReadFeatures.
# --------------------------------------------------------------------------- #
def run_read_pass(cycle: int, signal: str, duration_s: float,
                  src_iter: Iterator, proc: EMGProcessor,
                  logger: SessionLogger, display: ConsoleDisplay,
                  feature_hz: float = 10.0,
                  fast: bool = False) -> ReadFeatures:
    feats = ReadFeatures(signal=signal)
    t_start = time.monotonic()
    t_end = t_start + duration_s
    feature_dt = 1.0 / max(0.1, feature_hz)
    next_feature = t_start
    next_draw = t_start

    display.banner(
        f"\n=== Cycle {cycle}  READ pass ({signal}) -- "
        f"{duration_s:g}s, recording + logging (passive, safe) ==="
    )

    while True:
        now = time.monotonic()
        if now >= t_end:
            break
        # Pull a small batch of raw samples through the envelope.
        for _ in range(8):
            try:
                raw = _coerce_sample(next(src_iter))
            except StopIteration:
                now = t_end
                break
            if raw == SENTINEL_LEADS_OFF:
                feats.n_leads_off += 1
                continue
            feats.add_raw(raw)
            proc.feed(raw)

        now = time.monotonic()
        # Feature snapshot at feature_hz.
        if now >= next_feature:
            feats.add_feature(proc.envelope, proc.flexing)
            logger.read_tick(cycle, signal, proc.envelope_frac, proc.flexing)
            next_feature += feature_dt

        # Live display ~20 fps.
        if now >= next_draw:
            remaining = max(0.0, t_end - now)
            flex = "FLEX" if proc.flexing else "rest"
            display.status(
                f"READ c{cycle} {signal}  t-{remaining:4.1f}s  "
                f"[{_bar(proc.envelope_frac)}] env={proc.envelope_frac:4.2f}  "
                f"{flex}  n={feats.n_samples}"
                + (f"  leads_off={feats.n_leads_off}" if feats.n_leads_off else "")
            )
            next_draw += 0.05

        if not fast:
            time.sleep(0.002)  # be gentle on the CPU; sim/serial both fine

    display.end_status()
    actual = time.monotonic() - t_start
    logger.read_summary(cycle, signal, actual, feats)
    display.banner(
        f"  read summary: n={feats.n_samples} env_mean={feats.env_mean:.1f} "
        f"env_max={feats.env_max:.1f} raw_rms={feats.raw_rms:.1f} "
        f"flex_frac={feats.flex_fraction:.2f}"
        + (f"  (leads_off={feats.n_leads_off})" if feats.n_leads_off else "")
    )
    return feats


# --------------------------------------------------------------------------- #
# STIM pass: CUE + COUNTDOWN + LOG ONLY.
#
# *** SAFETY: there is intentionally NO hardware/output call anywhere in this
# *** function. It writes to the screen and to the CSV log, and counts down a
# *** timer. The real PEMF comes from the user's own certified device, operated
# *** by the user. This software never energizes anything into the body.
# --------------------------------------------------------------------------- #
STIM_CUE = "PEMF PASS -- run your certified PEMF device now"


def run_stim_pass(cycle: int, duration_s: float,
                  logger: SessionLogger, display: ConsoleDisplay,
                  fast: bool = False) -> None:
    t_start = time.monotonic()
    t_end = t_start + duration_s
    logger.stim_start(cycle, duration_s, STIM_CUE)

    display.banner(
        f"\n*** Cycle {cycle}  STIM pass -- {duration_s:g}s ***\n"
        f"    >>> {STIM_CUE} <<<\n"
        f"    (CUE ONLY: this program sends NOTHING to your body. Operate YOUR\n"
        f"     OWN certified PEMF device. Reading is safe; energy-in is your\n"
        f"     certified device's / a clinician's job.)"
    )

    next_draw = t_start
    while True:
        now = time.monotonic()
        if now >= t_end:
            break
        if now >= next_draw:
            remaining = max(0.0, t_end - now)
            display.status(
                f"STIM c{cycle}  PEMF cue active  t-{remaining:4.1f}s  "
                f"[{_bar(1.0 - remaining / max(1e-9, duration_s))}]  "
                f"(run your own device)"
            )
            next_draw += 0.1
        if not fast:
            time.sleep(0.01)

    display.end_status()
    actual = time.monotonic() - t_start
    logger.stim_end(cycle, actual)
    display.banner(f"  stim pass done ({actual:.1f}s logged; no output was sent).")


# --------------------------------------------------------------------------- #
# Session driver: alternate READ then STIM for `cycles` cycles.
# --------------------------------------------------------------------------- #
@dataclass
class SessionResult:
    cycles_done: int = 0
    csv_path: str = ""
    read_summaries: List[ReadFeatures] = field(default_factory=list)
    total_s: float = 0.0


def run_session(cycles: int, read_s: float, stim_s: float, signal: str,
                serial_port: Optional[str], sim: bool, seed: int,
                out_dir: str, baud: int = 115200, quiet: bool = False,
                fast: bool = False, threshold: float = 0.18,
                no_calibrate: bool = False) -> SessionResult:
    os.makedirs(out_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    session_id = f"emgloop-{ts}"
    csv_path = os.path.join(out_dir, f"{session_id}.csv")

    source = build_source(serial_port, sim, seed, baud=baud)
    src_iter = iter(source)
    proc = EMGProcessor(EMGProcessorConfig(
        threshold_frac=threshold,
        mode="binary",
        auto_calibrate=not no_calibrate,
    ))
    display = ConsoleDisplay(quiet=quiet)

    src_label = f"serial:{serial_port}@{baud}" if serial_port else "sim"
    t0 = time.monotonic()
    logger = SessionLogger(csv_path, session_id, t0)
    logger.session_start(signal, cycles, read_s, stim_s, src_label)

    result = SessionResult(csv_path=csv_path)

    display.banner(
        "=" * 74 + "\n"
        f"ALTERNATING-PASS SESSION  [{src_label}]  signal={signal}\n"
        f"  {cycles} cycles  x  (READ {read_s:g}s  ->  STIM {stim_s:g}s)\n"
        "  SAFETY: STIM pass = on-screen CUE + countdown + log ONLY. This tool\n"
        "  has NO output stage to the body; it never drives PEMF/current/EMF.\n"
        "  The PEMF comes from YOUR OWN certified device, operated by YOU.\n"
        f"  Logging -> {csv_path}\n"
        + "=" * 74
    )

    try:
        for c in range(1, cycles + 1):
            feats = run_read_pass(
                c, signal, read_s, src_iter, proc, logger, display, fast=fast)
            result.read_summaries.append(feats)
            run_stim_pass(c, stim_s, logger, display, fast=fast)
            result.cycles_done = c
    except KeyboardInterrupt:
        display.end_status()
        display.banner("\n[interrupted] -- finishing log and exiting.")
    finally:
        result.total_s = time.monotonic() - t0
        logger.session_end(result.cycles_done, result.total_s)
        logger.close()
        if isinstance(source, SerialEMGSource):
            source.close()

    _print_summary(display, result, signal, cycles)
    return result


def _print_summary(display: ConsoleDisplay, result: SessionResult,
                   signal: str, cycles_requested: int) -> None:
    display.banner("\n" + "=" * 74)
    display.banner("SESSION SUMMARY")
    display.banner(
        f"  cycles completed : {result.cycles_done}/{cycles_requested}")
    display.banner(f"  total duration   : {result.total_s:.1f}s")
    display.banner(f"  signal           : {signal}")
    display.banner(f"  CSV log          : {result.csv_path}")
    if result.read_summaries:
        display.banner("  per-cycle read passes (env_mean / env_max / raw_rms / flex_frac):")
        for i, f in enumerate(result.read_summaries, 1):
            display.banner(
                f"    cycle {i}: env_mean={f.env_mean:7.2f}  env_max={f.env_max:7.2f}  "
                f"raw_rms={f.raw_rms:7.2f}  flex_frac={f.flex_fraction:4.2f}  "
                f"n={f.n_samples}"
                + (f"  leads_off={f.n_leads_off}" if f.n_leads_off else "")
            )
    display.banner(
        "  SAFETY: every STIM pass above was a CUE + LOG only -- no energy was\n"
        "          ever sent to the body by this program.")
    display.banner("=" * 74)


# --------------------------------------------------------------------------- #
# Self-test: run ~2 short cycles in sim, confirm a CSV with content was written
# and both phases ran, then exit 0. No hardware, never hangs.
# --------------------------------------------------------------------------- #
def run_selftest() -> int:
    import tempfile

    out_dir = os.path.join(tempfile.gettempdir(), "emgloop_selftest")
    print("SELFTEST: 2 cycles, read=1.0s stim=0.5s, sim source, fast mode.")
    result = run_session(
        cycles=2, read_s=1.0, stim_s=0.5, signal="EMG",
        serial_port=None, sim=True, seed=0, out_dir=out_dir,
        quiet=False, fast=True,
    )

    # Validate.
    ok = True
    reasons = []
    if result.cycles_done != 2:
        ok = False
        reasons.append(f"cycles_done={result.cycles_done} (want 2)")
    if not os.path.isfile(result.csv_path):
        ok = False
        reasons.append("CSV file missing")
    else:
        with open(result.csv_path, newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        row_types = {r["row_type"] for r in rows}
        for need in ("session_start", "read_tick", "read_summary",
                     "stim_start", "stim_end", "session_end"):
            if need not in row_types:
                ok = False
                reasons.append(f"missing row_type {need}")
        n_read = sum(1 for r in rows if r["row_type"] == "read_tick")
        if n_read == 0:
            ok = False
            reasons.append("no read_tick rows (no samples logged)")
        # Confirm read passes captured samples.
        if all(f.n_samples == 0 for f in result.read_summaries):
            ok = False
            reasons.append("read passes captured 0 samples")

    if ok:
        print(f"SELFTEST PASS: cycles={result.cycles_done} csv={result.csv_path}")
        return 0
    print("SELFTEST FAIL: " + "; ".join(reasons))
    return 1


# --------------------------------------------------------------------------- #
# CLI.
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="loop_session.py",
        description=(
            "Alternating-pass EMG/ECG biofeedback session controller: cycles "
            "between a READ pass (record + log your biosignal -- safe, passive) "
            "and a STIM pass (on-screen CUE + countdown + log ONLY). "
            "SAFETY: this tool has NO output stage to the body and NEVER drives "
            "PEMF/current/EMF -- the STIM pass is a cue+timer+log; the PEMF "
            "comes from YOUR OWN certified device that YOU operate. Not a "
            "medical device; not treatment for any condition."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        epilog=(
            "Example: python loop_session.py --serial COM5 --cycles 3 "
            "--read 30 --stim 20"
        ),
    )
    src = p.add_mutually_exclusive_group()
    src.add_argument("--sim", action="store_true",
                     help="Use the built-in synthetic EMG source (no hardware).")
    src.add_argument("--serial", metavar="PORT",
                     help="Read the biosignal from a serial port, e.g. COM5 "
                          "(needs pyserial; matches ad8232_emg.ino @ 115200).")
    p.add_argument("--baud", type=int, default=115200, help="Serial baud rate.")
    p.add_argument("--cycles", type=int, default=3,
                   help="Number of READ->STIM cycles to run.")
    p.add_argument("--read", type=float, default=30.0, dest="read_s",
                   metavar="SECONDS",
                   help="READ-pass duration in seconds (record + log signal).")
    p.add_argument("--stim", type=float, default=20.0, dest="stim_s",
                   metavar="SECONDS",
                   help="STIM-pass duration in seconds (CUE + countdown + log "
                        "ONLY; no output to the body).")
    p.add_argument("--signal", choices=("EMG", "ECG"), default="EMG",
                   help="Which biosignal you're recording (label + logging).")
    p.add_argument("--threshold", type=float, default=0.18,
                   help="Envelope fraction (0..1) counted as a 'flex' in features.")
    p.add_argument("--no-calibrate", action="store_true",
                   help="Skip auto baseline calibration (assume centered signal).")
    p.add_argument("--seed", type=int, default=0, help="RNG seed (sim source).")
    p.add_argument("--out-dir", default=None,
                   help="Directory for the session CSV "
                        "(default: ./sessions next to this script).")
    p.add_argument("--quiet", action="store_true",
                   help="Suppress live console display (still logs to CSV).")
    p.add_argument("--selftest", action="store_true",
                   help="Run ~2 short sim cycles, verify the CSV, exit 0.")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    if args.selftest:
        return run_selftest()

    # Default to sim if neither source given, so it always does something safe.
    if not args.sim and not args.serial:
        args.sim = True

    out_dir = args.out_dir or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "sessions")

    if args.cycles < 1:
        print("--cycles must be >= 1", file=sys.stderr)
        return 2
    if args.read_s <= 0 or args.stim_s <= 0:
        print("--read and --stim must be > 0", file=sys.stderr)
        return 2

    run_session(
        cycles=args.cycles, read_s=args.read_s, stim_s=args.stim_s,
        signal=args.signal, serial_port=args.serial, sim=args.sim,
        seed=args.seed, out_dir=out_dir, baud=args.baud, quiet=args.quiet,
        threshold=args.threshold, no_calibrate=args.no_calibrate,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
