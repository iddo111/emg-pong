# loop_session.py — alternating-pass biofeedback session controller

A small **timing + logging** tool that cycles a session between two passes —
the user's "alternate passes: ECG then PEMF and repeat" idea, done safely:

- **READ pass** — records EMG/ECG from the Arduino (the flashed `ad8232_emg.ino`
  sketch streams raw `analogRead` at **115200** on **COM5**), computes the
  rectified envelope + features, and **logs** them to CSV. Reading the body is
  passive and safe.
- **STIM pass** — the software shows a clear on-screen **cue**
  (`PEMF PASS — run your certified PEMF device now`) with a **countdown timer**
  and **logs** that a stim pass happened (timestamp + duration). The user runs
  **their own certified PEMF device** by hand.

It reuses the exact EMG/serial logic from `emg_pong.py` (`SimEMGSource`,
`SerialEMGSource`, `EMGProcessor`, envelope + auto-calibration), so the read
pass behaves identically to the existing muscle-pong rig. It does **not** modify
or interfere with `emg_pong.py` / `emg_gui.py`.

---

## ⚠️ ABSOLUTE SAFETY BOUNDARY

**This controller NEVER drives any stimulation / PEMF / current / EMF / voltage
into the body.** It has **no output stage** to any electrode, coil, DAC, relay,
or actuator. The serial port is opened **read-only** (it parses incoming
samples; it never writes to the device). The STIM pass is purely a
**cue + countdown + log entry**.

- Reading a biosignal from the skin (the READ pass) is safe and passive.
- Putting energy **into** the body is **clinician / certified-device territory**
  and is deliberately out of scope here.
- The actual PEMF comes from **the user's own certified PEMF device, operated by
  the user** — ideally with a clinician.

This is a maker / biofeedback **timing** tool. It is **NOT a medical device**
and **NOT treatment or diagnosis** for any condition.

---

## Run it

```bash
# 3-cycle session on the real sensor: 30 s read, 20 s stim, x3  (COM5 @ 115200)
python loop_session.py --serial COM5 --cycles 3 --read 30 --stim 20

# same alternation with synthetic EMG — no hardware needed
python loop_session.py --sim --cycles 3 --read 30 --stim 20

# record ECG instead of EMG (same pipeline, just a label for the log)
python loop_session.py --serial COM5 --signal ECG --cycles 3 --read 30 --stim 20

# quick verifiable demo (both phases, writes a CSV, prints a summary)
python loop_session.py --sim --cycles 2 --read 3 --stim 2

# ~2 short cycles then exit 0 (smoke test / CI)
python loop_session.py --selftest

python loop_session.py --help
```

### Options
| flag | default | meaning |
|---|---|---|
| `--sim` / `--serial PORT` | `--sim` if neither given | synthetic EMG vs. real serial (e.g. `COM5`) |
| `--baud` | `115200` | serial baud (matches the sketch) |
| `--cycles` | `3` | number of READ→STIM cycles |
| `--read SECONDS` | `30` | READ-pass duration (record + log) |
| `--stim SECONDS` | `20` | STIM-pass duration (**cue + countdown + log only**) |
| `--signal {EMG,ECG}` | `EMG` | which biosignal (label + logging) |
| `--threshold` | `0.18` | envelope fraction counted as a "flex" in features |
| `--no-calibrate` | off | skip auto baseline calibration |
| `--seed` | `0` | RNG seed for `--sim` |
| `--out-dir DIR` | `./sessions` | where the CSV is written |
| `--quiet` | off | suppress the live display (still logs) |
| `--selftest` | — | run ~2 short sim cycles, verify the CSV, exit 0 |

`Ctrl-C` stops cleanly: the log is flushed and a summary is still printed.

---

## CSV log

One timestamped file per session: `sessions/emgloop-YYYYMMDD-HHMMSS.csv`.
Every row shares one header; the `row_type` column distinguishes row kinds, so
you can filter (`row_type == "read_summary"`) to compare passes across sessions.

**`row_type` values:** `session_start`, `read_tick` (per-sample-window envelope
snapshot, ~10 Hz), `read_summary` (per read pass), `stim_start`, `stim_end`,
`session_end`.

**Columns:**

| column | meaning |
|---|---|
| `schema_version` | CSV schema version (currently `1`) |
| `session_id` | `emgloop-<timestamp>` |
| `row_type` | row kind (see above) |
| `cycle` | 1-based cycle index (`0` for session-level rows) |
| `phase` | `READ` / `STIM` / empty for session-level rows |
| `wall_time_iso` | ISO-8601 wall-clock timestamp (ms) |
| `elapsed_s` | seconds since session start |
| `signal` | `EMG` / `ECG` |
| `duration_s` | planned/actual duration (start/end/summary rows) |
| `n_samples` | raw samples seen in the read pass |
| `n_leads_off` | leads-off sentinels (`-1`) seen in the read pass |
| `raw_mean` | mean raw ADC value |
| `raw_rms` | RMS about the mean (AC content; DC removed) |
| `raw_min` / `raw_max` | raw ADC extremes |
| `env_mean` / `env_max` / `env_std` | envelope stats over the read pass (ADC units) |
| `env_frac` | instantaneous envelope / 1023 (on `read_tick` rows) |
| `flex_fraction` | fraction of feature ticks above the threshold |
| `note` | human note (cue text, markers, safety tag) |

The `session_start` note embeds the safety tag
`SAFETY=stim-is-cue+log-only-no-output-to-body`; every `stim_start` note begins
`CUE-ONLY (no output to body): …` — so the log itself records that the stim
passes were cues, not energy delivery.

---

## Verified

- `ast.parse` — clean.
- `--help` — works.
- `python loop_session.py --sim --cycles 2 --read 3 --stim 2` — runs the full
  alternation, shows both phases + live envelope, writes the CSV (with
  `read_tick`, `read_summary`, `stim_start`, `stim_end`, `session_end` rows),
  prints a session summary, exits **0**.
- `python loop_session.py --selftest` — exits **0** (validates the CSV content).
- Code audit: **no** code path energizes any output to the body — the serial
  port is read-only, and there is no `analogWrite` / `digitalWrite` / DAC / PWM
  / relay / coil / serial-write anywhere. The STIM pass writes only to the
  screen and the CSV.
