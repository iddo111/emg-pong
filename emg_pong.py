#!/usr/bin/env python3
"""Play Pong with your own living nervous system, non-invasively.

Surface EMG electrodes on your skin pick up the electrical activity of your own
motor neurons as they fire a muscle. Flex -> the signal rises -> the paddle
moves. No needles, no implant: this is genuinely *your living neurons playing
Pong*, sensed from the skin surface.

Run it today, with or without hardware:

    python emg_pong.py --sim                 # synthetic EMG bursts, no hardware
    python emg_pong.py --serial COM5         # real sensor on a serial port
    python emg_pong.py --sim --ascii         # force the terminal renderer
    python emg_pong.py --ideomotor --sim     # "subconscious plays Pong" mode
    python emg_pong.py --help

Signal chain:
    raw EMG sample  ->  rectify  ->  moving-average envelope  ->  threshold
                    ->  paddle command (-1 down / 0 hold / +1 up)

Ideomotor mode (--ideomotor): instead of deliberate flexes, the paddle is driven
by SUB-threshold, involuntary micro-EMG -- the real ideomotor effect (the
unconscious micro-movements behind Ouija boards, dowsing, the Chevreul pendulum).
It runs the envelope at high gain, learns a "micro" band between resting noise and
voluntary flex, prompts you to *think* a direction, and quantifies whether your
involuntary motor output actually leaned that way. See IDEOMOTOR.md. This measures
YOUR OWN unconscious micro-movements, sensed at the skin -- not telepathy, not a
separate "subconscious agent," not isolated-neuron learning.

Dependencies are all optional:
    * pyserial  -> only for --serial (real hardware). Missing -> --sim still runs.
    * pygame    -> nice graphical court. Missing -> automatic ASCII fallback.

This is a maker / biofeedback project. It is NOT a medical device and NOT
treatment or diagnosis for any condition. For peripheral neuropathy (or anything
else going on in your body), see a qualified clinician.
"""

from __future__ import annotations

import argparse
import math
import os
import random
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Iterator, List, Optional

# --------------------------------------------------------------------------- #
# Reuse the existing single-paddle Pong from the neuron-training stack if it is
# importable; otherwise fall back to a tiny self-contained clone with the same
# step(action)->(state,event) contract. Either way the rest of this file is
# identical, so the EMG control logic is the only thing that matters here.
# --------------------------------------------------------------------------- #
_TRAINING_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "training"
)


def _load_pong_env():
    try:
        if _TRAINING_DIR not in sys.path:
            sys.path.insert(0, _TRAINING_DIR)
        from pong_env import PongEnv as _PongEnv  # type: ignore
        from pong_env import (  # type: ignore
            WIDTH as _W,
            HEIGHT as _H,
            PADDLE_H as _PH,
            PADDLE_X as _PX,
        )
        return _PongEnv, _W, _H, _PH, _PX, "training/pong_env.py"
    except Exception:
        return None


_loaded = _load_pong_env()

if _loaded is not None:
    PongEnv, WIDTH, HEIGHT, PADDLE_H, PADDLE_X, _PONG_SOURCE = _loaded
else:
    # ------------------------------------------------------------------- #
    # Minimal self-contained fallback Pong (same contract as pong_env.py).
    # ------------------------------------------------------------------- #
    _PONG_SOURCE = "built-in fallback"
    WIDTH = 1.0
    HEIGHT = 1.0
    PADDLE_H = 0.30
    PADDLE_X = 0.02
    PADDLE_STEP = 0.06
    BALL_SPEED = 0.035

    def _clamp(v: float, lo: float, hi: float) -> float:
        return max(lo, min(hi, v))

    @dataclass
    class PongState:  # type: ignore[no-redef]
        ball_x: float
        ball_y: float
        ball_vx: float
        ball_vy: float
        paddle_y: float
        rally: int
        serves: int
        last_rally_on_miss: int = 0

    class PongEnv:  # type: ignore[no-redef]
        """Single-paddle Pong. step(action) where action in {-1,0,+1}."""

        def __init__(self, seed: int = 0):
            self.rng = random.Random(seed)
            self.state = None  # type: ignore
            self.reset()

        def reset(self):
            self.state = PongState(
                ball_x=0.5,
                ball_y=0.5,
                ball_vx=-BALL_SPEED,
                ball_vy=BALL_SPEED * self.rng.uniform(-1, 1),
                paddle_y=0.5,
                rally=0,
                serves=1,
            )
            return self.state

        def _serve(self) -> None:
            s = self.state
            s.ball_x, s.ball_y = 0.5, 0.5
            s.ball_vx = -BALL_SPEED
            s.ball_vy = BALL_SPEED * self.rng.uniform(-1, 1)
            s.serves += 1

        def step(self, action: int):
            s = self.state
            event = ""
            s.paddle_y = _clamp(
                s.paddle_y + action * PADDLE_STEP, PADDLE_H / 2, 1 - PADDLE_H / 2
            )
            s.ball_x += s.ball_vx
            s.ball_y += s.ball_vy
            if s.ball_y <= 0:
                s.ball_y = -s.ball_y
                s.ball_vy = -s.ball_vy
                event = "wall"
            elif s.ball_y >= HEIGHT:
                s.ball_y = 2 * HEIGHT - s.ball_y
                s.ball_vy = -s.ball_vy
                event = "wall"
            if s.ball_x >= WIDTH:
                s.ball_x = 2 * WIDTH - s.ball_x
                s.ball_vx = -s.ball_vx
            if s.ball_x <= PADDLE_X:
                top = s.paddle_y - PADDLE_H / 2
                bot = s.paddle_y + PADDLE_H / 2
                if top <= s.ball_y <= bot:
                    s.ball_x = 2 * PADDLE_X - s.ball_x
                    s.ball_vx = -s.ball_vx
                    contact = (s.ball_y - s.paddle_y) / (PADDLE_H / 2)
                    s.ball_vy += 0.5 * BALL_SPEED * contact
                    s.rally += 1
                    event = "hit"
                else:
                    event = "miss"
                    s.last_rally_on_miss = s.rally
                    s.rally = 0
                    self._serve()
            return s, event


# --------------------------------------------------------------------------- #
# EMG signal sources. Each yields raw integer/float samples (0..ADC_MAX), the
# same shape an Arduino / MyoWare / SpikerBox prints to serial.
# --------------------------------------------------------------------------- #
ADC_MAX = 1023.0  # 10-bit Arduino analogRead range; sources scale to this


class SimEMGSource:
    """Synthetic surface-EMG: a noisy baseline with periodic 'flex' bursts.

    Models what a real forearm-flexor recording looks like: a low resting
    baseline with electrode/mains noise, punctuated by bursts of high-frequency,
    high-amplitude activity (the motor-unit firing when you contract). Bursts
    rise and fall smoothly so the envelope detector has something realistic to
    track. With no hardware this lets the whole pipeline run today.
    """

    def __init__(
        self,
        rate_hz: float = 500.0,
        burst_period_s: float = 2.4,
        burst_len_s: float = 1.1,
        seed: int = 0,
    ):
        self.rate_hz = rate_hz
        self.dt = 1.0 / rate_hz
        self.burst_period_s = burst_period_s
        self.burst_len_s = burst_len_s
        self.rng = random.Random(seed)
        self.t = 0.0
        self.baseline = ADC_MAX * 0.5  # signals are centered (AC-coupled sensor)
        # Manual override for guided calibration: when not None, the auto-burst
        # schedule is bypassed and the burst amplitude is forced to this
        # fraction of full scale (0.0 = resting, ~0.42 = a strong voluntary
        # flex). Lets a caller stage a believable rest-then-flex on demand.
        self.manual_flex: Optional[float] = None

    def set_manual_flex(self, frac: Optional[float]) -> None:
        """Force the burst amplitude (fraction of full scale), or None to
        resume the automatic burst schedule."""
        self.manual_flex = frac

    def __iter__(self) -> Iterator[float]:
        return self

    def __next__(self) -> float:
        if self.manual_flex is not None:
            # Held flex/rest level for guided calibration (no on/off ramp).
            burst_amp = ADC_MAX * max(0.0, self.manual_flex)
        else:
            phase = self.t % self.burst_period_s
            # Smooth on/off envelope for the burst (raised-cosine ramp).
            if phase < self.burst_len_s:
                ramp = 0.5 * (1 - math.cos(2 * math.pi * phase / self.burst_len_s))
                burst_amp = ADC_MAX * 0.42 * ramp
            else:
                burst_amp = 0.0
        # Resting noise + (when bursting) high-frequency motor-unit activity.
        noise = self.rng.gauss(0, ADC_MAX * 0.015)
        muap = burst_amp * math.sin(2 * math.pi * 90.0 * self.t) * self.rng.uniform(0.6, 1.0)
        sample = self.baseline + noise + muap
        self.t += self.dt
        return max(0.0, min(ADC_MAX, sample))


class SimIdeomotorSource:
    """Synthetic sub-threshold / involuntary surface-EMG for --ideomotor.

    DIFFERENTIAL, two-channel model -- because a single rectified EMG envelope is
    unsigned (it can only say "how much", never "which way"). A real ideomotor rig
    reads an *opposing pair* of muscles (agonist / antagonist -- e.g. wrist flexor
    vs extensor), exactly the mechanism behind the Chevreul pendulum: an imagined
    movement produces a faint, involuntary IMBALANCE in micro-contraction between
    the two, and that signed imbalance is what swings the pendulum -- or, here, the
    paddle.

    Each sample is a tuple (up_channel, down_channel). Both channels carry a low
    resting baseline, electrode/mains noise, a slow wandering micro-drift far below
    a voluntary contraction, and occasional tiny involuntary twitches. When a
    suggestion ("think UP") is active, the simulated ideomotor effect adds a small
    deterministic bias that pushes the UP channel up and the DOWN channel down (or
    vice-versa) -- buried in the noise so it only emerges on average over a trial.
    `ideomotor_strength=0` produces NO imbalance: a null control that should test at
    chance, proving the quantifier isn't just finding patterns in noise.
    """

    def __init__(
        self,
        rate_hz: float = 500.0,
        seed: int = 0,
        ideomotor_strength: float = 1.0,
    ):
        self.rate_hz = rate_hz
        self.dt = 1.0 / rate_hz
        self.rng = random.Random(seed)
        self.t = 0.0
        self.baseline = ADC_MAX * 0.5
        # Strength scales how strongly a suggestion biases the involuntary imbalance.
        # 1.0 ~ a clearly-detectable-but-subtle effect; 0.0 = no ideomotor effect.
        self.ideomotor_strength = ideomotor_strength
        self._suggestion = 0          # current suggested direction (-1/0/+1)
        self._drift_up = 0.0          # slow random-walk tone, UP channel
        self._drift_dn = 0.0          # slow random-walk tone, DOWN channel
        self._noise_std = ADC_MAX * 0.010
        self._micro_scale = ADC_MAX * 0.040
        self._twitch_up = 0.0
        self._twitch_dn = 0.0

    def set_suggestion(self, direction: int) -> None:
        self._suggestion = int(direction)

    def __iter__(self):
        return self

    def _channel(self, drift_attr: str, twitch_attr: str, bias: float, freq: float) -> float:
        # Spontaneous slow wander of resting motor tone (a leaky random walk).
        drift = getattr(self, drift_attr)
        drift += self.rng.gauss(0, ADC_MAX * 0.0008)
        drift = max(0.0, min(self._micro_scale, drift * 0.999))
        setattr(self, drift_attr, drift)
        # Occasional tiny involuntary twitch (postural sway, swallow) -- still sub-flex.
        twitch = getattr(self, twitch_attr)
        if twitch <= 0 and self.rng.random() < 0.0015:
            twitch = self.rng.uniform(0.04, 0.12) * ADC_MAX
        out_twitch = twitch
        twitch = twitch * 0.95
        if twitch < ADC_MAX * 0.002:
            twitch = 0.0
        setattr(self, twitch_attr, twitch)
        # AC amplitude = wander + ideomotor bias; rectified-envelope magnitude is
        # what the processor will recover, so the bias shows up in that envelope.
        amp = max(0.0, drift + bias)
        noise = self.rng.gauss(0, self._noise_std)
        ac = amp * math.sin(2 * math.pi * freq * self.t)
        tw = out_twitch * math.sin(2 * math.pi * (freq + 15.0) * self.t)
        return max(0.0, min(ADC_MAX, self.baseline + noise + ac + tw))

    def __next__(self):
        # Ideomotor imbalance: a small involuntary pull biasing the two channels
        # in opposite directions according to the suggestion. Kept modest -- a few
        # times the resting differential noise -- so it's detectable over a trial
        # but never looks like a deliberate flex.
        b = self._suggestion * self.ideomotor_strength * ADC_MAX * 0.060
        up = self._channel("_drift_up", "_twitch_up", max(0.0, b), 70.0)
        dn = self._channel("_drift_dn", "_twitch_dn", max(0.0, -b), 72.0)
        self.t += self.dt
        return (up, dn)


class SerialEMGSource:
    """Reads newline-delimited numeric samples from a serial port.

    Works with the standard Arduino sketch that does
    `Serial.println(analogRead(A0));` at a fixed loop rate, and with the
    MyoWare 2.0 (analog out -> Arduino A0) and Backyard Brains SpikerShield
    (also analog -> Arduino A0). pyserial is imported lazily so --sim never
    needs it installed.
    """

    def __init__(self, port: str, baud: int = 115200, timeout: float = 1.0):
        try:
            import serial  # type: ignore  # lazy: only needed for real hardware
        except ImportError as exc:  # pragma: no cover - needs hardware to hit
            raise SystemExit(
                "pyserial is required for --serial. Install it with:\n"
                "    pip install pyserial\n"
                "Or run without hardware:  python emg_pong.py --sim"
            ) from exc
        self._serial = serial
        self.port = port
        self.baud = baud
        self.timeout = timeout
        self._ser = serial.Serial(port, baud, timeout=timeout)
        time.sleep(2.0)  # let the Arduino reset / settle after opening the port
        self._ser.reset_input_buffer()

    def __iter__(self) -> Iterator[float]:
        return self

    def __next__(self) -> float:
        line = self._ser.readline().decode("ascii", errors="ignore").strip()
        if not line:
            return self._baseline_guess()
        # Tolerate "A0:512", "512", "512,17", whitespace, etc.
        for token in line.replace(",", " ").replace(":", " ").split():
            try:
                v = float(token)
            except ValueError:
                continue
            # Pass the leads-off sentinel (-1) through UNCLAMPED so the processor
            # can HOLD, instead of clamping it to 0 — which would read as a huge
            # |0 - baseline| spike and lurch the paddle every time a lead lifts.
            return -1.0 if v < 0 else max(0.0, min(ADC_MAX, v))
        return self._baseline_guess()

    @staticmethod
    def _baseline_guess() -> float:
        return ADC_MAX * 0.5

    def close(self) -> None:
        try:
            self._ser.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# EMG -> paddle command. Rectify around baseline, smooth into an envelope,
# threshold into a flex/relax decision, map to paddle motion.
# --------------------------------------------------------------------------- #
@dataclass
class EMGProcessorConfig:
    window: int = 64            # envelope moving-average window (samples)
    decimate: int = 8           # consume N raw samples per game tick
    threshold_frac: float = 0.18  # envelope > frac*ADC_MAX counts as "flexing"
    release_frac: Optional[float] = None  # hysteresis OFF level; None => 0.6*threshold_frac
    track_drift: bool = True      # slowly follow resting DC drift (denoise)
    drift_alpha: float = 0.0008   # per-sample EMA rate for baseline-drift tracking
    auto_calibrate: bool = True   # learn resting baseline from first samples
    calibrate_samples: int = 200
    # Control mode:
    #   "binary"   -> flex = paddle UP, relax = paddle DOWN (one muscle, classic)
    #   "position" -> envelope maps proportionally to a target paddle position
    mode: str = "binary"


@dataclass
class EMGProcessor:
    cfg: EMGProcessorConfig = field(default_factory=EMGProcessorConfig)

    def __post_init__(self) -> None:
        self._abs_window: deque = deque(maxlen=self.cfg.window)
        self._baseline = ADC_MAX * 0.5
        self._cal_buf: List[float] = []
        self._calibrated = not self.cfg.auto_calibrate
        self.envelope = 0.0          # latest envelope value (exposed for display)
        self.flexing = False         # latest flex decision (exposed for display)
        self.leads_off = False       # True when the electrode is off the skin (-1)

    def _update_baseline(self, sample: float) -> None:
        if self._calibrated:
            return
        self._cal_buf.append(sample)
        if len(self._cal_buf) >= self.cfg.calibrate_samples:
            self._baseline = sum(self._cal_buf) / len(self._cal_buf)
            self._calibrated = True

    def feed(self, sample: float) -> None:
        """Push one raw EMG sample through rectify + envelope.

        Noise-robust control:
          * leads-off sentinel (negative, e.g. the Arduino's -1) -> HOLD: keep the
            last envelope/flex instead of lurching the paddle when a lead lifts.
          * hysteresis: flex turns ON above threshold and only OFF below a lower
            release level, so envelope noise around the line can't chatter.
          * slow DC-drift tracking while at rest, so baseline wander doesn't creep
            the envelope into a false flex over time.
        """
        if sample < 0:                       # electrode off the skin -> hold
            self.leads_off = True
            return
        self.leads_off = False
        self._update_baseline(sample)
        rectified = abs(sample - self._baseline)
        self._abs_window.append(rectified)
        self.envelope = sum(self._abs_window) / len(self._abs_window)
        on = self.cfg.threshold_frac * ADC_MAX
        rel = (self.cfg.release_frac if self.cfg.release_frac is not None
               else self.cfg.threshold_frac * 0.6)
        off = rel * ADC_MAX
        if self.envelope >= on:
            self.flexing = True
        elif self.envelope <= off:
            self.flexing = False
        # else: inside the hysteresis band -> keep the previous flex decision.
        if self.cfg.track_drift and self._calibrated and not self.flexing:
            # follow slow resting drift ONLY while relaxed (never absorb a flex)
            self._baseline += self.cfg.drift_alpha * (sample - self._baseline)

    def command(self, paddle_y: float) -> int:
        """Map the current envelope to a paddle action in {-1, 0, +1}."""
        if self.leads_off:
            return 0  # electrode loose -> hold, don't lurch on a stale reading
        if self.cfg.mode == "position":
            # Envelope 0..1 (relative to threshold..max) -> target Y 0..1.
            lo = self.cfg.threshold_frac * ADC_MAX
            span = max(1e-6, ADC_MAX - lo)
            target = min(1.0, max(0.0, (self.envelope - lo) / span))
            if target > paddle_y + 0.02:
                return +1
            if target < paddle_y - 0.02:
                return -1
            return 0
        # binary (default): flex -> up, relax -> down.
        return +1 if self.flexing else -1

    @property
    def envelope_frac(self) -> float:
        return min(1.0, self.envelope / ADC_MAX)


# --------------------------------------------------------------------------- #
# Ideomotor processor: drive the paddle from SUB-threshold, involuntary EMG.
#
# This is the "subconscious plays Pong" path. It is NOT magic and NOT a separate
# agent: it is your own nervous system's involuntary micro-output -- the real,
# measurable ideomotor effect -- sensed at the skin.
#
# Why two channels? A single rectified EMG envelope is UNSIGNED: it tells you how
# hard a muscle is working, never which way you mean to move. Direction needs an
# opposing pair (agonist/antagonist -- wrist flexor vs extensor, or the two sides
# that tilt a hand). The ideomotor "lean" is the *imbalance* between the two
# sub-threshold envelopes: that signed micro-difference is exactly what swings a
# Chevreul pendulum. The processor:
#   1. Auto-calibrates a per-session resting noise floor on BOTH channels and on
#      their difference (mean + std of the differential envelope at rest).
#   2. Defines a "micro" band above that floor and below a voluntary-flex cutoff.
#      A deliberate flex (either channel above the cutoff) is IGNORED -- this mode
#      reads the involuntary band only.
#   3. Tracks a slow EMA of the normalized differential -> the signed lean that
#      nudges the paddle.
# --------------------------------------------------------------------------- #
@dataclass
class IdeomotorConfig:
    window: int = 64                 # envelope moving-average window (samples)
    decimate: int = 8                # raw samples consumed per game tick
    auto_calibrate: bool = True
    calibrate_samples: int = 600     # ~1.2 s at 500 Hz: learn rest noise floor
    noise_k: float = 2.5             # band floor = rest_mean + noise_k*rest_std
    voluntary_frac: float = 0.18     # channel env >= this fraction => deliberate flex
    micro_ceiling_frac: float = 0.10 # top of the involuntary "micro" band
    slow_tau_ticks: float = 10.0     # EMA time-constant for the involuntary lean
    gain: float = 1.0                # how strongly the lean biases the paddle


@dataclass
class IdeomotorProcessor:
    """Differential, two-channel processor. feed() accepts either a 2-tuple
    (up_sample, down_sample) or a single scalar; a scalar is split into a trivial
    pair so real single-channel hardware still runs (with no usable direction
    information -- the honest consequence of one electrode)."""

    cfg: IdeomotorConfig = field(default_factory=IdeomotorConfig)

    def __post_init__(self) -> None:
        self._win_up: deque = deque(maxlen=self.cfg.window)
        self._win_dn: deque = deque(maxlen=self.cfg.window)
        self._base_up = ADC_MAX * 0.5
        self._base_dn = ADC_MAX * 0.5
        self._cal_raw_up: List[float] = []   # raw samples (for DC baseline)
        self._cal_raw_dn: List[float] = []
        self._cal_diff: List[float] = []     # envelope differential (for noise floor)
        self._calibrated = not self.cfg.auto_calibrate
        self._n_cal = 0
        # Resting statistics of the differential (up_env - dn_env).
        self._diff_mean = 0.0
        self._diff_std = 1.0
        self.band_lo = 0.0            # |diff| must exceed this to count as a lean
        self.voluntary_lo = self.cfg.voluntary_frac * ADC_MAX
        self._slow = 0.0
        self._slow_init = False
        # Exposed for display / logging.
        self.env_up = 0.0
        self.env_dn = 0.0
        self.envelope = 0.0           # combined magnitude (for the bar display)
        self.in_micro_band = False
        self.voluntary = False
        self.lean = 0.0               # signed ~[-1,1]: involuntary up(+)/down(-)

    # -- calibration -------------------------------------------------------- #
    def _update_calibration(self, up_raw: float, dn_raw: float) -> None:
        if self._calibrated:
            return
        self._cal_raw_up.append(up_raw)       # raw samples -> DC baseline
        self._cal_raw_dn.append(dn_raw)
        self._cal_diff.append(self.env_up - self.env_dn)  # envelope differential
        self._n_cal += 1
        if self._n_cal >= self.cfg.calibrate_samples:
            # Baseline = mean of the raw signal (AC-coupled sensor sits mid-scale).
            self._base_up = sum(self._cal_raw_up) / len(self._cal_raw_up)
            self._base_dn = sum(self._cal_raw_dn) / len(self._cal_raw_dn)
            # Recompute the resting envelope differential against the FINAL baseline,
            # so the noise floor isn't polluted by the warm-up baseline guess. Drop
            # the front 20% (window warm-up).
            cut = len(self._cal_raw_up) // 5
            up_env = self._recompute_env(self._cal_raw_up, self._base_up)
            dn_env = self._recompute_env(self._cal_raw_dn, self._base_dn)
            diffs = [u - d for u, d in zip(up_env, dn_env)][cut:]
            m = sum(diffs) / len(diffs)
            var = sum((x - m) ** 2 for x in diffs) / max(1, len(diffs) - 1)
            self._diff_mean = m
            self._diff_std = math.sqrt(var) or 1e-6
            # A real lean must clear the resting differential noise by noise_k sigma.
            self.band_lo = self.cfg.noise_k * self._diff_std
            self.voluntary_lo = self.cfg.voluntary_frac * ADC_MAX
            # Reset the live envelope windows so post-calibration values use the
            # corrected baseline from the next sample on.
            self._win_up.clear()
            self._win_dn.clear()
            self._calibrated = True

    def _recompute_env(self, raw: List[float], base: float) -> List[float]:
        w: deque = deque(maxlen=self.cfg.window)
        out: List[float] = []
        for s in raw:
            w.append(abs(s - base))
            out.append(sum(w) / len(w))
        return out

    @property
    def calibrated(self) -> bool:
        return self._calibrated

    @property
    def calibration_progress(self) -> float:
        if self._calibrated:
            return 1.0
        return min(1.0, self._n_cal / max(1, self.cfg.calibrate_samples))

    # -- per-sample feed ---------------------------------------------------- #
    def feed(self, sample) -> None:
        if isinstance(sample, (tuple, list)):
            up_raw, dn_raw = float(sample[0]), float(sample[1])
        else:
            up_raw = dn_raw = float(sample)
        self._win_up.append(abs(up_raw - self._base_up))
        self._win_dn.append(abs(dn_raw - self._base_dn))
        self.env_up = sum(self._win_up) / len(self._win_up)
        self.env_dn = sum(self._win_dn) / len(self._win_dn)
        self.envelope = max(self.env_up, self.env_dn)
        self._update_calibration(up_raw, dn_raw)
        if not self._calibrated:
            return
        self.voluntary = (
            self.env_up >= self.voluntary_lo or self.env_dn >= self.voluntary_lo
        )
        # Differential, de-meaned against the resting imbalance.
        diff = (self.env_up - self.env_dn) - self._diff_mean
        self.in_micro_band = (not self.voluntary) and abs(diff) >= self.band_lo
        if self.voluntary:
            instant = 0.0            # hold the lean; ignore the deliberate flex
        elif abs(diff) < self.band_lo:
            instant = 0.0            # inside resting noise -> no lean
        else:
            # Normalize the supra-noise differential to ~[-1,1] across the micro band.
            span = max(1e-6, self.cfg.micro_ceiling_frac * ADC_MAX - self.band_lo)
            mag = (abs(diff) - self.band_lo) / span
            instant = max(-1.0, min(1.0, math.copysign(mag, diff)))
        alpha = 1.0 / max(1.0, self.cfg.slow_tau_ticks)
        if not self._slow_init:
            self._slow = instant
            self._slow_init = True
        else:
            self._slow += alpha * (instant - self._slow)
        self.lean = max(-1.0, min(1.0, self._slow * self.cfg.gain))

    # -- paddle command ----------------------------------------------------- #
    def command(self, paddle_y: float) -> int:
        """Map the involuntary lean to a paddle action in {-1,0,+1}.

        Positive lean nudges the paddle up, negative down, near-zero holds. The
        deadband keeps resting micro-noise from twitching the paddle.
        """
        if not self._calibrated:
            return 0
        deadband = 0.10
        if self.lean > deadband:
            return +1
        if self.lean < -deadband:
            return -1
        return 0

    @property
    def envelope_frac(self) -> float:
        return min(1.0, self.envelope / ADC_MAX)

    # Compatibility shim so the existing renderers (which read `.flexing`) work
    # unchanged: in this mode "flexing" means "in the involuntary micro band".
    @property
    def flexing(self) -> bool:
        return self.in_micro_band


# --------------------------------------------------------------------------- #
# Ideomotor-effect quantifier. Over a sequence of suggestion trials we ask: did
# the measured involuntary lean actually go the way you were told to *think*?
#   * correlation: Pearson r between suggested direction (+1/-1) and the mean
#     lean recorded during each trial.
#   * above-chance: a sign test -- in how many trials did the lean's sign match
#     the suggestion? Compared against the 50% you'd expect from chance, with a
#     normal-approximation z and an exact-ish two-sided p (no scipy dependency).
# --------------------------------------------------------------------------- #
@dataclass
class IdeomotorTrial:
    suggested: int          # -1 or +1
    mean_lean: float        # average signed lean over the trial window


def _pearson(xs: List[float], ys: List[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    denom = math.sqrt(sxx * syy)
    if denom < 1e-12:
        return 0.0
    return sxy / denom


def _norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def analyze_ideomotor(trials: List[IdeomotorTrial]) -> dict:
    """Quantify the ideomotor effect from completed suggestion trials."""
    n = len(trials)
    if n == 0:
        return {"n": 0}
    sug = [float(t.suggested) for t in trials]
    lean = [t.mean_lean for t in trials]
    r = _pearson(sug, lean)
    # Sign test: did the lean point the suggested way?
    hits = sum(1 for t in trials if (t.mean_lean > 0) == (t.suggested > 0)
               and t.mean_lean != 0.0)
    decided = sum(1 for t in trials if t.mean_lean != 0.0)
    p_hat = (hits / decided) if decided else 0.0
    # Normal approximation to the binomial sign test against p0 = 0.5.
    if decided > 0:
        se = math.sqrt(0.25 / decided)
        z = (p_hat - 0.5) / se if se > 0 else 0.0
        p_two_sided = 2.0 * (1.0 - _norm_cdf(abs(z)))
    else:
        z = 0.0
        p_two_sided = 1.0
    return {
        "n": n,
        "decided": decided,
        "hits": hits,
        "hit_rate": p_hat,
        "correlation": r,
        "z": z,
        "p_two_sided": p_two_sided,
        "above_chance": (p_hat > 0.5 and p_two_sided < 0.05),
    }


# --------------------------------------------------------------------------- #
# Renderers. Pygame if available and not forced off; else ASCII in the terminal.
# Both consume the same (state, processor) and draw one frame.
# --------------------------------------------------------------------------- #
class AsciiRenderer:
    COLS = 48
    ROWS = 20

    def __init__(self) -> None:
        self._first = True

    def render(self, state, proc: "EMGProcessor", info: str) -> None:
        cols, rows = self.COLS, self.ROWS
        grid = [[" "] * cols for _ in range(rows)]
        # Ball.
        bx = min(cols - 1, max(0, int(state.ball_x / WIDTH * (cols - 1))))
        by = min(rows - 1, max(0, int(state.ball_y / HEIGHT * (rows - 1))))
        grid[by][bx] = "o"
        # Paddle (left edge).
        half = PADDLE_H / 2
        top = int((state.paddle_y - half) / HEIGHT * (rows - 1))
        bot = int((state.paddle_y + half) / HEIGHT * (rows - 1))
        for r in range(max(0, top), min(rows, bot + 1)):
            grid[r][0] = "#"
        # EMG envelope bar across the bottom.
        bar_len = int(proc.envelope_frac * cols)
        flex_mark = "FLEX" if proc.flexing else "rest"

        lines = ["+" + "-" * cols + "+"]
        for row in grid:
            lines.append("|" + "".join(row) + "|")
        lines.append("+" + "-" * cols + "+")
        lines.append("EMG [" + "#" * bar_len + "." * (cols - bar_len) + "]")
        lines.append(f"{flex_mark}  env={proc.envelope_frac:5.2f}  {info}")

        out = "\n".join(lines)
        if self._first:
            self._first = False
        else:
            # Move cursor up to overwrite the previous frame in place.
            sys.stdout.write(f"\033[{len(lines)}A")
        sys.stdout.write("\r" + out.replace("\n", "\033[K\n") + "\033[K")
        sys.stdout.flush()


class PygameRenderer:
    def __init__(self, width: int = 640, height: int = 480):
        import pygame  # lazy

        self.pygame = pygame
        pygame.init()
        pygame.display.set_caption("Claude — EMG Pong (your neurons play)")
        self.screen = pygame.display.set_mode((width, height))
        self.w, self.h = width, height
        self.font = pygame.font.SysFont("consolas", 18)
        self.clock = pygame.time.Clock()

    def pump_should_quit(self) -> bool:
        for event in self.pygame.event.get():
            if event.type == self.pygame.QUIT:
                return True
            if event.type == self.pygame.KEYDOWN and event.key in (
                self.pygame.K_ESCAPE,
                self.pygame.K_q,
            ):
                return True
        return False

    def render(self, state, proc: "EMGProcessor", info: str) -> None:
        pg = self.pygame
        self.screen.fill((10, 12, 18))
        court_h = self.h - 70
        # Paddle.
        half = PADDLE_H / 2
        px = int(PADDLE_X / WIDTH * self.w)
        py_top = int((state.paddle_y - half) / HEIGHT * court_h)
        ph = int(PADDLE_H / HEIGHT * court_h)
        color = (90, 230, 140) if proc.flexing else (120, 140, 170)
        pg.draw.rect(self.screen, color, pg.Rect(px, py_top, 12, ph))
        # Ball.
        bx = int(state.ball_x / WIDTH * self.w)
        by = int(state.ball_y / HEIGHT * court_h)
        pg.draw.circle(self.screen, (240, 240, 240), (bx, by), 7)
        # EMG envelope bar.
        bar_w = int(proc.envelope_frac * (self.w - 20))
        pg.draw.rect(self.screen, (40, 44, 54), pg.Rect(10, court_h + 12, self.w - 20, 16))
        pg.draw.rect(self.screen, color, pg.Rect(10, court_h + 12, bar_w, 16))
        label = f"{'FLEX' if proc.flexing else 'rest'}  env={proc.envelope_frac:4.2f}  {info}"
        self.screen.blit(self.font.render(label, True, (210, 210, 220)), (10, court_h + 36))
        pg.display.flip()
        self.clock.tick(60)

    def quit(self) -> None:
        self.pygame.quit()


def _pygame_available() -> bool:
    try:
        import pygame  # noqa: F401
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# Main loop.
# --------------------------------------------------------------------------- #
def build_source(args) -> Iterator[float]:
    if args.serial:
        return SerialEMGSource(args.serial, baud=args.baud)
    if getattr(args, "ideomotor", False):
        return SimIdeomotorSource(
            seed=args.seed, ideomotor_strength=args.ideomotor_strength
        )
    return SimEMGSource(seed=args.seed)


def run(args) -> int:
    source = build_source(args)
    proc = EMGProcessor(
        EMGProcessorConfig(
            threshold_frac=args.threshold,
            mode=args.mode,
            auto_calibrate=not args.no_calibrate,
        )
    )
    env = PongEnv(seed=args.seed)

    use_pygame = (not args.ascii) and _pygame_available()
    renderer = PygameRenderer() if use_pygame else AsciiRenderer()

    hits = misses = 0
    ticks = 0
    decimate = max(1, proc.cfg.decimate)
    src_iter = iter(source)

    backend = "pygame" if use_pygame else "ascii"
    mode = "serial:" + args.serial if args.serial else "sim"
    sys.stdout.write(
        f"EMG Pong  [{backend}]  source={mode}  pong={_PONG_SOURCE}\n"
        f"Flex a muscle (sim: auto-bursts) to drive the paddle. Ctrl-C to stop.\n\n"
    )
    sys.stdout.flush()

    try:
        while True:
            # Pull `decimate` raw EMG samples per game tick; the last envelope wins.
            for _ in range(decimate):
                try:
                    sample = next(src_iter)
                except StopIteration:
                    raise KeyboardInterrupt
                proc.feed(sample)

            action = proc.command(env.state.paddle_y)
            state, event = env.step(action)
            if event == "hit":
                hits += 1
            elif event == "miss":
                misses += 1
            ticks += 1

            info = f"rally={state.rally} hits={hits} misses={misses}"
            if use_pygame:
                if renderer.pump_should_quit():
                    break
                renderer.render(state, proc, info)
            else:
                renderer.render(state, proc, info)
                time.sleep(0.03)  # ~33 fps so the ASCII court is watchable

            if args.ticks and ticks >= args.ticks:
                break
    except KeyboardInterrupt:
        pass
    finally:
        if use_pygame:
            renderer.quit()
        if isinstance(source, SerialEMGSource):
            source.close()

    sys.stdout.write(
        f"\n\nDone. ticks={ticks}  hits={hits}  misses={misses}\n"
    )
    sys.stdout.flush()
    return 0


def run_ideomotor(args) -> int:
    """The 'subconscious plays Pong' loop.

    Drives the paddle from sub-threshold, involuntary micro-EMG and runs a
    suggestion protocol ("think UP... think DOWN...") to quantify the ideomotor
    effect: does your involuntary motor output actually lean the way you imagine?
    """
    source = build_source(args)
    proc = IdeomotorProcessor(
        IdeomotorConfig(
            auto_calibrate=not args.no_calibrate,
            noise_k=args.noise_k,
            voluntary_frac=args.voluntary_frac,
            micro_ceiling_frac=args.micro_ceiling,
            gain=args.gain,
        )
    )
    env = PongEnv(seed=args.seed)

    use_pygame = (not args.ascii) and _pygame_available()
    renderer = PygameRenderer() if use_pygame else AsciiRenderer()

    decimate = max(1, proc.cfg.decimate)
    src_iter = iter(source)
    is_sim_ideo = isinstance(source, SimIdeomotorSource)

    backend = "pygame" if use_pygame else "ascii"
    mode = "serial:" + args.serial if args.serial else "sim"
    sys.stdout.write(
        f"EMG Pong  IDEOMOTOR mode  [{backend}]  source={mode}  pong={_PONG_SOURCE}\n"
        f"This reads your OWN involuntary micro-movements (the real ideomotor\n"
        f"effect) -- NOT telepathy, not a separate 'subconscious', not isolated\n"
        f"neurons. Do NOT deliberately flex. Just rest, and *think* the prompted\n"
        f"direction. Ctrl-C to stop early. See IDEOMOTOR.md.\n\n"
    )
    sys.stdout.flush()

    # --- Suggestion protocol --------------------------------------------- #
    # A trial = `trial_ticks` game ticks during which a single direction is
    # suggested. We record the mean lean over the trial, then test whether the
    # involuntary lean tracked the suggestion above chance.
    rng = random.Random(args.seed + 1)
    directions: List[int] = []
    for _ in range(args.trials):
        directions.append(rng.choice((+1, -1)))

    trial_ticks = max(1, args.trial_ticks)
    trials: List[IdeomotorTrial] = []

    hits = misses = 0
    ticks = 0

    def pull_tick() -> None:
        for _ in range(decimate):
            try:
                sample = next(src_iter)
            except StopIteration:
                raise KeyboardInterrupt
            proc.feed(sample)

    try:
        # Calibration phase: sit still while we learn the resting noise floor.
        while not proc.calibrated:
            if is_sim_ideo:
                source.set_suggestion(0)
            pull_tick()
            state = env.state
            info = (
                f"CALIBRATING rest baseline {proc.calibration_progress*100:4.0f}%  "
                f"-- sit still, don't flex"
            )
            if use_pygame:
                if renderer.pump_should_quit():
                    raise KeyboardInterrupt
                renderer.render(state, proc, info)
            else:
                renderer.render(state, proc, info)
                time.sleep(0.01)

        sys.stdout.write(
            f"\n\nCalibrated. resting differential: mean={proc._diff_mean:+.2f} "
            f"std={proc._diff_std:.2f} ADC  lean threshold (|diff|)>= "
            f"{proc.band_lo:.2f}  voluntary-flex cutoff>= {proc.voluntary_lo:.1f}\n"
            f"Starting {args.trials} suggestion trials "
            f"({trial_ticks} ticks each).\n\n"
        )
        sys.stdout.flush()

        # Trial phase.
        for ti, direction in enumerate(directions):
            if is_sim_ideo:
                source.set_suggestion(direction)
            word = "UP" if direction > 0 else "DOWN"
            lean_sum = 0.0
            lean_n = 0
            for _ in range(trial_ticks):
                pull_tick()
                action = proc.command(env.state.paddle_y)
                state, event = env.step(action)
                if event == "hit":
                    hits += 1
                elif event == "miss":
                    misses += 1
                ticks += 1
                lean_sum += proc.lean
                lean_n += 1
                info = (
                    f"trial {ti+1}/{args.trials}  THINK *{word}*  "
                    f"lean={proc.lean:+.2f}  "
                    f"{'MICRO' if proc.in_micro_band else 'rest '}"
                    f"{' (voluntary!)' if proc.voluntary else ''}"
                )
                if use_pygame:
                    if renderer.pump_should_quit():
                        raise KeyboardInterrupt
                    renderer.render(state, proc, info)
                else:
                    renderer.render(state, proc, info)
                    time.sleep(0.02)
            mean_lean = lean_sum / max(1, lean_n)
            trials.append(IdeomotorTrial(suggested=direction, mean_lean=mean_lean))
            if is_sim_ideo:
                source.set_suggestion(0)
    except KeyboardInterrupt:
        pass
    finally:
        if use_pygame:
            renderer.quit()
        if isinstance(source, SerialEMGSource):
            source.close()

    stats = analyze_ideomotor(trials)
    sys.stdout.write("\n\n=== Ideomotor-effect quantifier ===\n")
    if stats.get("n", 0) == 0:
        sys.stdout.write("No completed trials.\n")
        return 0
    sys.stdout.write(
        f"trials={stats['n']}  decided={stats['decided']}  "
        f"sign-matches={stats['hits']}  hit_rate={stats['hit_rate']*100:5.1f}%\n"
        f"correlation(suggestion, lean) r = {stats['correlation']:+.3f}\n"
        f"sign-test z = {stats['z']:+.2f}   two-sided p = {stats['p_two_sided']:.4f}\n"
    )
    if stats["above_chance"]:
        sys.stdout.write(
            "RESULT: above chance -- your involuntary micro-EMG leaned the way you\n"
            "        were prompted to think. That is the ideomotor effect, measured\n"
            "        at your skin. (Your own nervous system, not a separate mind.)\n"
        )
    else:
        sys.stdout.write(
            "RESULT: not distinguishable from chance in this run. The ideomotor\n"
            "        effect is small and noisy; more/longer trials help. (And an\n"
            "        honest null is exactly what a real measurement can return.)\n"
        )
    # Per-trial detail for the curious.
    sys.stdout.write("\nper-trial (suggested -> mean lean):\n")
    for i, t in enumerate(trials):
        word = "UP  " if t.suggested > 0 else "DOWN"
        match = (t.mean_lean > 0) == (t.suggested > 0) and t.mean_lean != 0.0
        sys.stdout.write(
            f"  #{i+1:2d}  think {word}  ->  lean {t.mean_lean:+.3f}  "
            f"{'match' if match else 'miss '}\n"
        )
    sys.stdout.write(
        f"\nPong side-effect: ticks={ticks}  hits={hits}  misses={misses}\n"
    )
    sys.stdout.flush()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="emg_pong.py",
        description=(
            "Play Pong with your own living nervous system via non-invasive "
            "surface EMG. Flex a muscle -> your motor neurons' signal moves the "
            "paddle. Runs with real hardware (--serial) or a built-in simulator "
            "(--sim). NOT a medical device; not treatment for any condition."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    src = p.add_mutually_exclusive_group()
    src.add_argument(
        "--sim",
        action="store_true",
        help="Use the built-in synthetic EMG generator (no hardware needed).",
    )
    src.add_argument(
        "--serial",
        metavar="PORT",
        help="Read EMG from a serial port, e.g. COM5 or /dev/ttyUSB0 (needs pyserial).",
    )
    p.add_argument("--baud", type=int, default=115200, help="Serial baud rate.")
    p.add_argument(
        "--threshold",
        type=float,
        default=0.18,
        help="Envelope fraction (0..1) above which counts as a flex.",
    )
    p.add_argument(
        "--mode",
        choices=("binary", "position"),
        default="binary",
        help="binary: flex=up/relax=down. position: envelope sets paddle target.",
    )
    ideo = p.add_argument_group(
        "ideomotor mode",
        "Drive the paddle from SUB-threshold, involuntary micro-EMG -- the real "
        "ideomotor effect (your own unconscious micro-movements, sensed at the "
        "skin; not telepathy, not a separate agent). See IDEOMOTOR.md.",
    )
    ideo.add_argument(
        "--ideomotor",
        action="store_true",
        help='"Subconscious plays Pong": involuntary micro-EMG + suggestion trials.',
    )
    ideo.add_argument(
        "--trials",
        type=int,
        default=12,
        help="Number of suggestion trials (think-UP / think-DOWN) to run.",
    )
    ideo.add_argument(
        "--trial-ticks",
        type=int,
        default=60,
        help="Game ticks per suggestion trial (how long each prompt is held).",
    )
    ideo.add_argument(
        "--noise-k",
        type=float,
        default=2.5,
        help="Micro-band floor = rest_mean + noise_k*rest_std (sigma above rest).",
    )
    ideo.add_argument(
        "--micro-ceiling",
        type=float,
        default=0.10,
        help="Top of the involuntary micro band, as a fraction of full scale.",
    )
    ideo.add_argument(
        "--voluntary-frac",
        type=float,
        default=0.18,
        help="Envelope fraction at/above which it's a deliberate flex (ignored).",
    )
    ideo.add_argument(
        "--gain",
        type=float,
        default=1.0,
        help="How strongly the involuntary lean biases the paddle.",
    )
    ideo.add_argument(
        "--ideomotor-strength",
        type=float,
        default=1.0,
        help="(sim only) Strength of the synthetic ideomotor bias. 0 = null control.",
    )
    p.add_argument(
        "--ascii",
        action="store_true",
        help="Force the terminal/ASCII renderer even if pygame is installed.",
    )
    p.add_argument(
        "--no-calibrate",
        action="store_true",
        help="Skip auto baseline calibration (assume centered signal).",
    )
    p.add_argument("--seed", type=int, default=0, help="RNG seed (sim + serve).")
    p.add_argument(
        "--ticks",
        type=int,
        default=0,
        help="Stop after N game ticks (0 = run until Ctrl-C). Useful for demos.",
    )
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.sim and not args.serial:
        # Default to sim so the program always does something runnable.
        args.sim = True
    if args.ideomotor:
        return run_ideomotor(args)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
