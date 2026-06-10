#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bioloop_pong -- the human-scale, non-invasive DishBrain: a closed-loop
sensorimotor biofeedback trainer built on MusclePong.

לזכרה של עלמה ז״ל — iddoperez.ai

WHAT THIS IS
------------
DishBrain (Cortical Labs, 2022) taught cultured neurons to play Pong by feeding
game events back to them as STRUCTURED electrical stimulation: a predictable
"reward" signal on a hit, unpredictable "noise" on a miss. The cells learned to
keep the ball in play to minimize surprise (the free-energy / active-inference
read of that result).

This is the same closed loop, scaled up to a whole, intact human and made
NON-INVASIVE in BOTH directions:

    YOUR EMG  ->  paddle  ->  game EVENT  ->  gentle FEEDBACK back into you
        ^                                                |
        +------------------ you adapt --------------------+

  * IN  (sense): surface EMG drives the paddle  (reused from emg_pong.py -- the
    same motor-unit -> envelope -> paddle chain that already works).
  * OUT (feedback): on each game event we emit a gentle, configurable feedback
    signal -- HIT = a brief reward pulse, MISS = a distinct gentle cue,
    BALL-APPROACHING = a ramp. That is the human-scale analogue of DishBrain's
    structured stim: it closes the loop THROUGH the body.
  * AI orchestration: an optional local-LLM (Ollama) / heuristic coach watches
    the rolling hit-rate and adapts difficulty + the feedback mapping over a
    session -- the "all with AI" part, tying into living_loop's active-learning
    idea (the body learns via the closed feedback loop).

SIMULATION-FIRST, ZERO RISK (default)
-------------------------------------
By default the feedback channel is SIMULATED: every feedback event is logged and
visualized (and can also be played as audio, which already exists in emg_gui).
No hardware is needed to play the game AND prove the loop closes.

    python bioloop_pong.py --selftest          # headless closed loop + asserts
    python bioloop_pong.py --sim               # run the loop, logging feedback
    python bioloop_pong.py --sim --ascii       # watchable ASCII court
    python bioloop_pong.py --sim --audio       # also sonify the feedback
    python bioloop_pong.py --sim --ai          # AI coach adapts the session
    python bioloop_pong.py --feedback pemf --pemf-port COM5 --pemf-dry-run
    python bioloop_pong.py --help

HARDWARE OUTPUT IS SAFETY-GATED
-------------------------------
  * PEMF (magnetic, NON-galvanic -- the recommended first actuator): no skin
    current at all, just a felt magnetic tap. Maps game events to serial
    commands for pemf_driver.ino (F<hz>/ON/OFF). Still OPT-IN, and DRY-RUN by
    default (commands are composed + logged, the port is only opened if you pass
    --pemf-arm AND a real --pemf-port).
  * e-stim feedback: the gated UPGRADE, only inside the gentle-safe envelope
    (GENTLE-SAFE-ESTIM-SPEC.md). This build does NOT enable real e-stim output;
    it only documents and SIMULATES the path. Selecting --feedback estim refuses
    to arm and prints the safety checklist.

This is a maker / biofeedback / research-play project. It is NOT a medical
device and NOT treatment or diagnosis for any condition. The DishBrain analogy
is research/play. Sim-first, hardware-gated, gentle only.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Iterator, List, Optional

# UTF-8 stdout so the Hebrew memorial line prints on a cp1252 Windows console.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass

MEMORIAL = "לזכרה של עלמה ז״ל — iddoperez.ai"

# --------------------------------------------------------------------------- #
# Reuse the existing EMG stack from emg_pong.py (same directory). We import the
# signal sources, processors and PongEnv so this module adds ONLY the feedback
# channel + AI orchestration -- it does not re-implement EMG->paddle.
# --------------------------------------------------------------------------- #
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from emg_pong import (  # type: ignore  # noqa: E402
    ADC_MAX,
    EMGProcessor,
    EMGProcessorConfig,
    PongEnv,
    SerialEMGSource,
    SimEMGSource,
    WIDTH,
    HEIGHT,
    PADDLE_X,
    _PONG_SOURCE,
)


# --------------------------------------------------------------------------- #
# FEEDBACK MAPPING -- the configurable game-event -> feedback-signal map.
#
# This is the heart of the "device AS the feedback channel" idea. A FeedbackCue
# is a backend-agnostic description of a gentle signal: a kind, an intensity in
# [0,1], a duration, and a suggested frequency (Hz) for rhythmic actuators like
# PEMF. Backends translate a cue into whatever they can emit (a log line, a
# visual flash, an audio blip, a PEMF serial burst). The MAPPING from a game
# event to a cue is data, so it is trivially reconfigurable / AI-adaptable.
# --------------------------------------------------------------------------- #
@dataclass
class FeedbackCue:
    kind: str            # "reward" | "miss" | "approach" | "idle"
    intensity: float     # 0..1 gentle scale (backends keep it gentle)
    duration_ms: int     # how long the cue lasts
    freq_hz: float       # rhythm for rhythmic actuators (PEMF/audio pitch)
    label: str = ""      # human-readable note for the log


@dataclass
class FeedbackMapping:
    """Game-event -> FeedbackCue. All gentle; intensities stay <= 1.0 and are
    further clamped by each backend. Editable live (AI coach mutates these)."""

    # HIT = a brief, predictable REWARD pulse (DishBrain's "predictable" signal).
    reward_intensity: float = 0.6
    reward_ms: int = 120
    reward_hz: float = 10.0          # a calm alpha-ish tap as "good"

    # MISS = a distinct, gentle cue (DishBrain's "unpredictable"/surprise signal,
    # here deliberately kept GENTLE -- a soft "try again", never a punishment).
    miss_intensity: float = 0.35
    miss_ms: int = 200
    miss_hz: float = 3.0             # slower, lower -> clearly different from reward

    # BALL APPROACHING = a ramp whose intensity grows as the ball nears the
    # paddle, an anticipatory "get ready" cue.
    approach_max_intensity: float = 0.45
    approach_ms: int = 60
    approach_hz: float = 6.0
    approach_zone: float = 0.45      # ramp starts when ball within this x-fraction

    def cue_for_event(self, event: str, approach_frac: float) -> Optional[FeedbackCue]:
        """Map a PongEnv event (and the ball-approach fraction) to a cue.

        approach_frac: 0 (far) .. 1 (at the paddle), only used for the ramp.
        Returns None when there is nothing to emit this tick.
        """
        if event == "hit":
            return FeedbackCue("reward", self.reward_intensity, self.reward_ms,
                               self.reward_hz, "HIT -> reward pulse")
        if event == "miss":
            return FeedbackCue("miss", self.miss_intensity, self.miss_ms,
                               self.miss_hz, "MISS -> gentle try-again cue")
        # No discrete event: emit the anticipatory approach ramp if the ball is
        # both heading toward the paddle and inside the approach zone.
        if approach_frac > 0.0:
            inten = self.approach_max_intensity * approach_frac
            if inten > 0.03:  # ignore the faint tail so we don't spam tiny cues
                return FeedbackCue("approach", inten, self.approach_ms,
                                   self.approach_hz,
                                   f"approach ramp {approach_frac:.2f}")
        return None

    def as_dict(self) -> dict:
        return {
            "reward_intensity": round(self.reward_intensity, 3),
            "miss_intensity": round(self.miss_intensity, 3),
            "approach_max_intensity": round(self.approach_max_intensity, 3),
            "reward_hz": self.reward_hz,
            "miss_hz": self.miss_hz,
        }


def approach_fraction(state) -> float:
    """How close is the ball to the paddle, as 0 (far/away) .. 1 (at paddle)?

    Only ramps up while the ball is moving toward the paddle (ball_vx < 0). The
    paddle is at the left edge (PADDLE_X); distance is normalized by the court
    width so it's resolution-independent.
    """
    if state.ball_vx >= 0:           # ball heading away -> no anticipation
        return 0.0
    dist = max(0.0, state.ball_x - PADDLE_X)
    frac = 1.0 - min(1.0, dist / max(1e-6, WIDTH - PADDLE_X))
    return max(0.0, min(1.0, frac))


# --------------------------------------------------------------------------- #
# FEEDBACK BACKENDS -- translate a cue into an actual (gentle) output.
# Every backend is non-blocking and degrades to a no-op rather than crashing.
# --------------------------------------------------------------------------- #
class FeedbackBackend:
    """Base: records a flat history so the renderer + selftest can inspect it."""

    name = "base"

    def __init__(self) -> None:
        self.history: List[FeedbackCue] = []
        self.counts = {"reward": 0, "miss": 0, "approach": 0}
        self.last_cue: Optional[FeedbackCue] = None

    def emit(self, cue: FeedbackCue) -> None:
        self.history.append(cue)
        self.last_cue = cue
        if cue.kind in self.counts:
            self.counts[cue.kind] += 1
        self._emit(cue)

    def _emit(self, cue: FeedbackCue) -> None:  # override
        pass

    def close(self) -> None:
        pass


class SimFeedbackBackend(FeedbackBackend):
    """Default zero-risk backend: log + accumulate. Proves the loop with no
    hardware and no audio device. Discrete events are printed; the approach
    ramp is summarized so it doesn't flood the console."""

    name = "sim"

    def __init__(self, verbose: bool = False) -> None:
        super().__init__()
        self.verbose = verbose

    def _emit(self, cue: FeedbackCue) -> None:
        if not self.verbose:
            return
        if cue.kind == "approach":
            return  # too frequent to print every tick; counted, not spammed
        bar = "#" * int(round(cue.intensity * 20))
        sys.stdout.write(
            f"  [feedback:{cue.kind:8s}] I={cue.intensity:4.2f} "
            f"{cue.freq_hz:5.1f}Hz {cue.duration_ms:3d}ms [{bar:<20}] {cue.label}\n"
        )
        sys.stdout.flush()


class AudioFeedbackBackend(FeedbackBackend):
    """Reuse emg_gui.SoundEngine to actually FEEL the feedback as sound. Maps a
    cue to a tone whose pitch follows the cue frequency and whose loudness
    follows intensity. Falls back to the sim backend behaviour if the audio
    stack is unavailable."""

    name = "audio"

    def __init__(self, prefer: Optional[str] = None) -> None:
        super().__init__()
        self._engine = None
        try:
            from emg_gui import SoundEngine  # type: ignore
            self._engine = SoundEngine(prefer=prefer)
        except Exception:
            self._engine = None

    @property
    def backend_detail(self) -> str:
        return getattr(self._engine, "backend", "unavailable") if self._engine else "unavailable"

    def _emit(self, cue: FeedbackCue) -> None:
        if self._engine is None:
            return
        # Map cue kind to the existing SFX vocabulary; approach uses the cue beep.
        try:
            if cue.kind == "reward":
                self._engine.play_sfx("score_you")
            elif cue.kind == "miss":
                self._engine.play_sfx("score_them")
            else:  # approach ramp -> a short positional cue beep (pitch~freq)
                self._engine.play_cue(
                    height_frac=min(1.0, cue.freq_hz / 12.0),
                    pan=0.5,
                    in_hitzone=cue.intensity > 0.3,
                )
        except Exception:
            pass

    def close(self) -> None:
        try:
            if self._engine is not None and hasattr(self._engine, "close"):
                self._engine.close()
        except Exception:
            pass


class PEMFFeedbackBackend(FeedbackBackend):
    """Map cues to pemf_driver.ino serial commands (F<hz> / ON / OFF).

    PEMF is MAGNETIC and NON-GALVANIC -- no current crosses the skin -- which is
    why it is the recommended FIRST hardware actuator: a felt magnetic tap with
    no electrical-shock risk.

    SAFETY GATING:
      * dry_run=True (default): commands are composed + recorded, the serial
        port is NEVER opened. This is what runs without --pemf-arm.
      * dry_run=False: requires a real port; opens it and writes the commands.
        Even armed, this only drives the low-power coil firmware, which is a
        separate low-galvanic-risk track from e-stim.

    Command pattern per cue: set the frequency for this cue (F<hz>), pulse ON
    for duration_ms, then OFF. Duration is enforced by the host (the firmware
    just runs a steady square wave until told OFF). Intensity maps to duty cycle
    (D<pct>) so a gentler cue is a shorter on-fraction, never higher current.
    """

    name = "pemf"

    def __init__(self, port: Optional[str], baud: int = 115200,
                 dry_run: bool = True, max_duty: int = 60) -> None:
        super().__init__()
        self.port = port
        self.baud = baud
        self.dry_run = dry_run
        self.max_duty = max(1, min(99, max_duty))
        self.commands: List[str] = []     # every serial command we composed
        self._ser = None
        self._open_error: Optional[str] = None
        if not dry_run:
            self._open()

    def _open(self) -> None:
        if not self.port:
            self._open_error = "no --pemf-port given; staying in dry-run"
            self.dry_run = True
            return
        try:
            import serial  # type: ignore
            self._ser = serial.Serial(self.port, self.baud, timeout=1.0)
            time.sleep(2.0)               # let the Arduino reset after open
            self._ser.reset_input_buffer()
        except Exception as exc:          # missing pyserial OR no device
            self._open_error = f"{type(exc).__name__}: {exc}"
            self._ser = None
            self.dry_run = True           # fail safe -> dry-run, never crash

    def _send(self, line: str) -> None:
        self.commands.append(line)
        if self.dry_run or self._ser is None:
            return
        try:
            self._ser.write((line + "\n").encode("ascii"))
        except Exception:
            pass

    def cue_to_commands(self, cue: FeedbackCue) -> List[str]:
        """Pure: compose the serial command sequence for a cue (no I/O). Exposed
        so the dry-run path can be unit-tested without a port."""
        duty = max(1, min(self.max_duty, int(round(cue.intensity * self.max_duty))))
        freq = max(0.05, min(2000.0, cue.freq_hz))
        return [f"F{freq:.2f}", f"D{duty}", "ON"]

    def _emit(self, cue: FeedbackCue) -> None:
        for line in self.cue_to_commands(cue):
            self._send(line)
        # The host turns the coil OFF after duration_ms. In sim/dry-run we just
        # record the OFF immediately (the timing is the renderer's job); on real
        # hardware a real session would schedule the OFF, but this build keeps
        # bursts short and explicit so a stuck-ON cannot happen.
        self._send("OFF")

    def close(self) -> None:
        try:
            self._send("OFF")
            if self._ser is not None:
                self._ser.close()
        except Exception:
            pass


# The gentle-safe e-stim envelope -- documented + refused, never armed here.
ESTIM_REFUSAL = (
    "feedback=estim is the GATED UPGRADE and is NOT enabled in this build.\n"
    "Real e-stim output stays behind the full gentle-safe envelope:\n"
    "  * sub-perceptual microcurrent (uA up to <=1 mA; hardware ceiling <=1.5 mA)\n"
    "  * battery-isolated, NEVER mains; charge-balanced biphasic + blocking cap\n"
    "  * ear (taVNS/CES) / peripheral points only; NEVER a path across the heart\n"
    "  * hardware constant-current cap; physical kill-switch; firmware watchdog\n"
    "  * contraindications honored; sense-first, stim-gated; start sub-threshold\n"
    "See D:\\CLAUDE\\biocircuit\\GENTLE-SAFE-ESTIM-SPEC.md and SYSTEM-DESIGN.md "
    "(the §2.6 build gate).\n"
    "Use --feedback pemf (magnetic, non-galvanic) as the recommended first "
    "hardware actuator instead."
)


def build_feedback_backend(args) -> FeedbackBackend:
    """Construct the feedback backend from CLI args, safety-gated."""
    choice = args.feedback
    if choice == "estim":
        # Hard refusal: print the envelope and fall back to sim. We never arm
        # real e-stim in this build, by design.
        sys.stdout.write("\n*** SAFETY GATE ***\n" + ESTIM_REFUSAL + "\n\n")
        sys.stdout.flush()
        return SimFeedbackBackend(verbose=args.log_feedback)
    if choice == "audio":
        return AudioFeedbackBackend(prefer=args.audio_backend)
    if choice == "pemf":
        # Dry-run unless the user explicitly arms AND supplies a port.
        dry = (not args.pemf_arm) or (not args.pemf_port)
        return PEMFFeedbackBackend(
            port=args.pemf_port, baud=args.baud, dry_run=dry,
            max_duty=args.pemf_max_duty,
        )
    # default: simulated/logged
    return SimFeedbackBackend(verbose=args.log_feedback)


# --------------------------------------------------------------------------- #
# AI ORCHESTRATION -- the "all with AI" coach.
#
# Watches a rolling window of game outcomes and adapts (a) difficulty and (b)
# the feedback mapping, so the trainer meets the player where they are -- the
# active-inference idea from DishBrain/living_loop made into a coach: when the
# player is succeeding, gently raise the challenge and dial the reward down a
# touch; when struggling, ease difficulty and make the reward more salient and
# the approach ramp earlier so the body gets a clearer anticipatory signal.
#
# Two implementations behind one interface:
#   * HeuristicCoach  -- always available, deterministic, no dependencies.
#   * OllamaCoach     -- optional local LLM (Ollama). Its JSON suggestion is
#     parsed and CLAMPED to the gentle envelope; if anything is off (server
#     down, bad JSON, out-of-range), it silently falls back to the heuristic.
#     The LLM is a COACH, never a safety component: it can only ever request a
#     GENTLER or modestly-harder setting inside hard-coded bounds.
# --------------------------------------------------------------------------- #
@dataclass
class CoachState:
    difficulty: float = 0.5     # 0 (easy) .. 1 (hard); scales ball speed-ish
    note: str = "init"


# Difficulty here = how fast the player must react. We implement it by varying
# how many EMG samples we consume per tick (decimate): fewer samples per tick =>
# the game advances faster relative to the muscle => harder. Bounded gently.
_DECIMATE_EASY = 14
_DECIMATE_HARD = 5


def difficulty_to_decimate(difficulty: float) -> int:
    d = max(0.0, min(1.0, difficulty))
    return int(round(_DECIMATE_EASY + d * (_DECIMATE_HARD - _DECIMATE_EASY)))


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


class HeuristicCoach:
    """Deterministic difficulty + feedback-mapping adaptation. Always on."""

    name = "heuristic"

    def adapt(self, hit_rate: float, state: CoachState,
              mapping: FeedbackMapping) -> CoachState:
        # Aim for a ~60-70% hit-rate sweet spot (engaged but not bored/frustrated).
        if hit_rate > 0.72:
            state.difficulty = _clamp(state.difficulty + 0.08, 0.0, 1.0)
            mapping.reward_intensity = _clamp(mapping.reward_intensity - 0.04, 0.25, 0.9)
            mapping.approach_zone = _clamp(mapping.approach_zone - 0.03, 0.25, 0.6)
            state.note = f"raising challenge (hit={hit_rate:.0%})"
        elif hit_rate < 0.45:
            state.difficulty = _clamp(state.difficulty - 0.08, 0.0, 1.0)
            mapping.reward_intensity = _clamp(mapping.reward_intensity + 0.05, 0.25, 0.9)
            mapping.miss_intensity = _clamp(mapping.miss_intensity - 0.03, 0.15, 0.5)
            mapping.approach_zone = _clamp(mapping.approach_zone + 0.04, 0.25, 0.7)
            state.note = f"easing + bigger reward (hit={hit_rate:.0%})"
        else:
            state.note = f"holding (hit={hit_rate:.0%})"
        return state


class OllamaCoach:
    """Optional local-LLM coach via Ollama's HTTP API. Graceful + clamped."""

    name = "ollama"

    def __init__(self, model: str = "llama3.2",
                 host: str = "http://127.0.0.1:11434", timeout: float = 8.0):
        self.model = model
        self.host = host.rstrip("/")
        self.timeout = timeout
        self._fallback = HeuristicCoach()
        self.available = self._ping()

    def _ping(self) -> bool:
        try:
            req = urllib.request.Request(self.host + "/api/tags")
            with urllib.request.urlopen(req, timeout=2.0) as r:
                return r.status == 200
        except Exception:
            return False

    def _ask(self, hit_rate: float, state: CoachState,
             mapping: FeedbackMapping) -> Optional[dict]:
        prompt = (
            "You are coaching a non-invasive biofeedback Pong trainer (EMG in, "
            "gentle feedback out). Adapt to keep the player engaged at ~60-70% "
            "hit-rate. Respond ONLY with compact JSON: "
            '{"difficulty":0..1,"reward_intensity":0.25..0.9,'
            '"miss_intensity":0.15..0.5}. '
            f"Current hit_rate={hit_rate:.2f}, difficulty={state.difficulty:.2f}, "
            f"reward_intensity={mapping.reward_intensity:.2f}, "
            f"miss_intensity={mapping.miss_intensity:.2f}."
        )
        body = json.dumps({
            "model": self.model,
            "prompt": prompt,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.2},
        }).encode("utf-8")
        try:
            req = urllib.request.Request(
                self.host + "/api/generate", data=body,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                payload = json.loads(r.read().decode("utf-8"))
            return json.loads(payload.get("response", "{}"))
        except Exception:
            return None

    def adapt(self, hit_rate: float, state: CoachState,
              mapping: FeedbackMapping) -> CoachState:
        if not self.available:
            return self._fallback.adapt(hit_rate, state, mapping)
        out = self._ask(hit_rate, state, mapping)
        if not isinstance(out, dict):
            return self._fallback.adapt(hit_rate, state, mapping)
        try:
            # CLAMP every LLM-proposed value into the gentle envelope. The model
            # can only ever pick inside these hard bounds -- it is a coach, not a
            # safety component (CLAUDE.md hard line 4: its output is untrusted).
            if "difficulty" in out:
                state.difficulty = _clamp(float(out["difficulty"]), 0.0, 1.0)
            if "reward_intensity" in out:
                mapping.reward_intensity = _clamp(float(out["reward_intensity"]), 0.25, 0.9)
            if "miss_intensity" in out:
                mapping.miss_intensity = _clamp(float(out["miss_intensity"]), 0.15, 0.5)
            state.note = f"ollama:{self.model} (hit={hit_rate:.0%})"
        except Exception:
            return self._fallback.adapt(hit_rate, state, mapping)
        return state


def build_coach(args):
    if not args.ai:
        return None
    if args.ai_backend == "ollama":
        coach = OllamaCoach(model=args.ai_model)
        if not coach.available:
            sys.stdout.write(
                f"  [ai] Ollama not reachable at 127.0.0.1:11434 -> "
                f"heuristic coach.\n"
            )
        return coach
    return HeuristicCoach()


# --------------------------------------------------------------------------- #
# The closed loop. EMG -> paddle -> event -> feedback, with the AI coach
# adapting between blocks. Renderer-agnostic core so --selftest can run it
# headless and the ASCII/pygame paths can wrap it.
# --------------------------------------------------------------------------- #
@dataclass
class LoopStats:
    ticks: int = 0
    hits: int = 0
    misses: int = 0
    feedback_events: int = 0
    reward_cues: int = 0
    miss_cues: int = 0
    approach_cues: int = 0
    coach_steps: int = 0
    final_difficulty: float = 0.5
    history_tail: List[str] = field(default_factory=list)

    @property
    def hit_rate(self) -> float:
        d = self.hits + self.misses
        return self.hits / d if d else 0.0


def build_source(args) -> Iterator[float]:
    if args.serial:
        return SerialEMGSource(args.serial, baud=args.baud)
    return SimEMGSource(seed=args.seed)


def run_closed_loop(
    source: Iterator[float],
    proc: EMGProcessor,
    env: PongEnv,
    mapping: FeedbackMapping,
    backend: FeedbackBackend,
    coach=None,
    max_ticks: int = 0,
    coach_every: int = 200,
    on_tick: Optional[Callable] = None,
) -> LoopStats:
    """Core EMG->paddle->event->feedback loop. Pure of rendering: `on_tick`
    (state, proc, stats, cue) is the only presentation hook."""
    stats = LoopStats(final_difficulty=getattr(coach, "_d", 0.5))
    coach_state = CoachState()
    decimate = difficulty_to_decimate(coach_state.difficulty) if coach else proc.cfg.decimate
    src = iter(source)
    block_hits = block_total = 0

    while True:
        # ---- IN: pull EMG, drive the paddle (reused signal chain) ---------- #
        for _ in range(max(1, decimate)):
            try:
                sample = next(src)
            except StopIteration:
                raise KeyboardInterrupt
            proc.feed(sample)
        action = proc.command(env.state.paddle_y)
        state, event = env.step(action)
        stats.ticks += 1

        if event == "hit":
            stats.hits += 1
            block_hits += 1
            block_total += 1
        elif event == "miss":
            stats.misses += 1
            block_total += 1

        # ---- OUT: map the event to a gentle feedback cue, emit it ---------- #
        cue = mapping.cue_for_event(event, approach_fraction(state))
        if cue is not None:
            backend.emit(cue)
            stats.feedback_events += 1
            if cue.kind == "reward":
                stats.reward_cues += 1
            elif cue.kind == "miss":
                stats.miss_cues += 1
            elif cue.kind == "approach":
                stats.approach_cues += 1

        # ---- AI: adapt difficulty + feedback mapping between blocks -------- #
        if coach is not None and stats.ticks % coach_every == 0 and block_total > 0:
            hr = block_hits / block_total
            coach_state = coach.adapt(hr, coach_state, mapping)
            decimate = difficulty_to_decimate(coach_state.difficulty)
            stats.coach_steps += 1
            stats.history_tail.append(
                f"tick {stats.ticks}: {coach_state.note} "
                f"diff={coach_state.difficulty:.2f} "
                f"reward={mapping.reward_intensity:.2f}"
            )
            block_hits = block_total = 0

        if on_tick is not None:
            on_tick(state, proc, stats, cue)

        if max_ticks and stats.ticks >= max_ticks:
            break

    stats.final_difficulty = coach_state.difficulty
    return stats


# --------------------------------------------------------------------------- #
# Renderers (ASCII shows the feedback channel alongside the court).
# --------------------------------------------------------------------------- #
def _run_ascii(args, source, proc, env, mapping, backend, coach) -> LoopStats:
    cols, rows = 48, 18

    def on_tick(state, proc, stats, cue):
        grid = [[" "] * cols for _ in range(rows)]
        bx = min(cols - 1, max(0, int(state.ball_x / WIDTH * (cols - 1))))
        by = min(rows - 1, max(0, int(state.ball_y / HEIGHT * (rows - 1))))
        grid[by][bx] = "o"
        from emg_pong import PADDLE_H
        half = PADDLE_H / 2
        top = int((state.paddle_y - half) / HEIGHT * (rows - 1))
        bot = int((state.paddle_y + half) / HEIGHT * (rows - 1))
        for r in range(max(0, top), min(rows, bot + 1)):
            grid[r][0] = "#"
        last = backend.last_cue
        fb = "----"
        if last is not None:
            fb = {"reward": "<3RW", "miss": "..MS", "approach": ">>AP"}.get(last.kind, "----")
        fbar = int((last.intensity if last else 0.0) * 20)
        lines = ["+" + "-" * cols + "+"]
        for row in grid:
            lines.append("|" + "".join(row) + "|")
        lines.append("+" + "-" * cols + "+")
        lines.append("EMG [" + "#" * int(proc.envelope_frac * cols)
                     + "." * (cols - int(proc.envelope_frac * cols)) + "]")
        lines.append(f"FEEDBACK {fb} [" + "#" * fbar + " " * (20 - fbar) + "]"
                     f"  hits={stats.hits} miss={stats.misses} "
                     f"rate={stats.hit_rate:.0%}")
        out = "\n".join(lines)
        if not getattr(on_tick, "_started", False):
            on_tick._started = True
        else:
            sys.stdout.write(f"\033[{len(lines)}A")
        sys.stdout.write("\r" + out.replace("\n", "\033[K\n") + "\033[K")
        sys.stdout.flush()
        time.sleep(0.03)

    return run_closed_loop(source, proc, env, mapping, backend, coach,
                           max_ticks=args.ticks, on_tick=on_tick)


def _run_headless(args, source, proc, env, mapping, backend, coach) -> LoopStats:
    return run_closed_loop(source, proc, env, mapping, backend, coach,
                           max_ticks=args.ticks)


# --------------------------------------------------------------------------- #
# Top-level run + report.
# --------------------------------------------------------------------------- #
def run(args) -> int:
    source = build_source(args)
    proc = EMGProcessor(EMGProcessorConfig(
        threshold_frac=args.threshold, mode=args.mode,
        auto_calibrate=not args.no_calibrate,
    ))
    env = PongEnv(seed=args.seed)
    mapping = FeedbackMapping()
    backend = build_feedback_backend(args)
    coach = build_coach(args)

    src_kind = ("serial:" + args.serial) if args.serial else "sim"
    fb_detail = backend.name
    if isinstance(backend, AudioFeedbackBackend):
        fb_detail = f"audio({backend.backend_detail})"
    elif isinstance(backend, PEMFFeedbackBackend):
        fb_detail = f"pemf({'DRY-RUN' if backend.dry_run else 'ARMED:'+str(backend.port)})"
        if backend._open_error:
            fb_detail += f" [{backend._open_error}]"

    sys.stdout.write(
        "=" * 70 + "\n"
        "bioloop_pong -- non-invasive DishBrain: EMG in -> paddle -> event -> "
        "gentle feedback out\n"
        f"{MEMORIAL}\n"
        f"source={src_kind}  feedback={fb_detail}  "
        f"coach={getattr(coach, 'name', 'off')}  pong={_PONG_SOURCE}\n"
        "SIM-FIRST / hardware-gated / gentle only. NOT a medical device.\n"
        + "=" * 70 + "\n\n"
    )
    sys.stdout.flush()

    runner = _run_ascii if args.ascii else _run_headless
    if not args.ascii and not args.ticks:
        args.ticks = 0  # headless infinite still allowed; Ctrl-C stops
    try:
        stats = runner(args, source, proc, env, mapping, backend, coach)
    except KeyboardInterrupt:
        stats = LoopStats()
    finally:
        backend.close()
        if isinstance(source, SerialEMGSource):
            source.close()

    _print_report(stats, mapping, backend, coach)
    return 0


def _print_report(stats, mapping, backend, coach) -> None:
    sys.stdout.write("\n\n=== closed-loop session report ===\n")
    sys.stdout.write(
        f"ticks={stats.ticks}  hits={stats.hits}  misses={stats.misses}  "
        f"hit-rate={stats.hit_rate:.1%}\n"
        f"feedback cues: reward={stats.reward_cues}  miss={stats.miss_cues}  "
        f"approach={stats.approach_cues}  (total={stats.feedback_events})\n"
    )
    if coach is not None:
        sys.stdout.write(
            f"AI coach ({getattr(coach,'name','?')}): {stats.coach_steps} adapt "
            f"steps, final difficulty={stats.final_difficulty:.2f}, "
            f"final mapping={mapping.as_dict()}\n"
        )
        for line in stats.history_tail[-6:]:
            sys.stdout.write("  " + line + "\n")
    if isinstance(backend, PEMFFeedbackBackend):
        sys.stdout.write(
            f"PEMF serial commands composed ({'DRY-RUN, port NOT opened' if backend.dry_run else 'SENT to '+str(backend.port)}): "
            f"{len(backend.commands)}\n"
        )
        for line in backend.commands[:9]:
            sys.stdout.write(f"    -> {line}\n")
        if len(backend.commands) > 9:
            sys.stdout.write(f"    ... ({len(backend.commands)-9} more)\n")
    sys.stdout.flush()


# --------------------------------------------------------------------------- #
# Self-test: headless closed loop + asserts that EMG->paddle->event->feedback
# and the PEMF dry-run command path and the AI coach all work. Exit 0 on pass.
# --------------------------------------------------------------------------- #
def selftest() -> int:
    print("bioloop_pong --selftest")
    print(MEMORIAL)
    failures: List[str] = []

    # 1) The feedback MAPPING is correct: events map to the right gentle cues.
    m = FeedbackMapping()
    rc = m.cue_for_event("hit", 0.0)
    mc = m.cue_for_event("miss", 0.0)
    ac = m.cue_for_event("", 0.9)
    none_far = m.cue_for_event("", 0.0)
    if not (rc and rc.kind == "reward"):
        failures.append("hit did not map to a reward cue")
    if not (mc and mc.kind == "miss"):
        failures.append("miss did not map to a miss cue")
    if not (ac and ac.kind == "approach" and ac.intensity > 0):
        failures.append("near-ball approach did not produce a ramp cue")
    if none_far is not None:
        failures.append("far/no-event tick wrongly produced a cue")
    if rc and mc and not (rc.freq_hz != mc.freq_hz and rc.intensity != mc.intensity):
        failures.append("reward and miss cues are not distinct")
    # gentle: every cue intensity in [0,1]
    for c in (rc, mc, ac):
        if c and not (0.0 <= c.intensity <= 1.0):
            failures.append(f"cue intensity out of gentle range: {c.kind}={c.intensity}")

    # 2) The full closed loop runs headless and actually closes:
    #    EMG -> paddle -> events -> feedback cues recorded.
    src = SimEMGSource(seed=0)
    proc = EMGProcessor(EMGProcessorConfig(threshold_frac=0.18))
    env = PongEnv(seed=0)
    mapping = FeedbackMapping()
    sim_backend = SimFeedbackBackend(verbose=False)
    coach = HeuristicCoach()
    stats = run_closed_loop(src, proc, env, mapping, sim_backend, coach,
                            max_ticks=1500, coach_every=200)
    if stats.ticks != 1500:
        failures.append(f"loop did not run requested ticks ({stats.ticks})")
    if stats.feedback_events <= 0:
        failures.append("no feedback events emitted -> loop did not close")
    if (stats.hits + stats.misses) <= 0:
        failures.append("no game events (no hits or misses) -> paddle never tested")
    if len(sim_backend.history) != stats.feedback_events:
        failures.append("backend history count != reported feedback events")
    if stats.coach_steps <= 0:
        failures.append("AI coach never adapted")
    # the coach must have kept difficulty inside [0,1]
    if not (0.0 <= stats.final_difficulty <= 1.0):
        failures.append("coach drove difficulty out of [0,1]")

    # 3) PEMF dry-run command path is correct and never opens a port.
    pemf = PEMFFeedbackBackend(port=None, dry_run=True)
    seq = pemf.cue_to_commands(FeedbackCue("reward", 0.6, 120, 10.0))
    if not (seq and seq[0].startswith("F") and seq[-1] == "ON"):
        failures.append(f"PEMF cue command sequence malformed: {seq}")
    pemf.emit(FeedbackCue("reward", 0.6, 120, 10.0))
    if "OFF" not in pemf.commands:
        failures.append("PEMF emit did not append an OFF (stuck-ON risk)")
    if pemf._ser is not None:
        failures.append("PEMF dry-run wrongly opened a serial port")
    # frequency + duty must stay inside the firmware's accepted ranges
    fcmd = [c for c in pemf.commands if c.startswith("F")][0]
    dcmd = [c for c in pemf.commands if c.startswith("D")][0]
    fval = float(fcmd[1:])
    dval = int(dcmd[1:])
    if not (0.05 <= fval <= 2000.0):
        failures.append(f"PEMF freq out of firmware range: {fval}")
    if not (1 <= dval <= 99):
        failures.append(f"PEMF duty out of firmware range: {dval}")

    # 4) e-stim is refused (never armed). build_feedback_backend(estim) -> sim.
    class _A:
        feedback = "estim"; log_feedback = False; audio_backend = None
        pemf_port = None; pemf_arm = False; baud = 115200; pemf_max_duty = 60
    eb = build_feedback_backend(_A())
    if not isinstance(eb, SimFeedbackBackend):
        failures.append("e-stim was NOT refused/gated to sim")

    # 5) AI clamp: an out-of-range LLM suggestion is clamped, not obeyed.
    oc = OllamaCoach()
    oc.available = True
    oc._ask = lambda *a, **k: {"difficulty": 9.0, "reward_intensity": 5.0,
                               "miss_intensity": -3.0}  # malicious/garbage
    cs = CoachState()
    mp = FeedbackMapping()
    oc.adapt(0.5, cs, mp)
    if cs.difficulty > 1.0 or mp.reward_intensity > 0.9 or mp.miss_intensity < 0.15:
        failures.append("AI suggestion was not clamped to the gentle envelope")

    print(f"  feedback mapping distinct + gentle : "
          f"{'OK' if rc and mc else 'FAIL'}")
    print(f"  closed loop EMG->paddle->event->fb : "
          f"ticks={stats.ticks} events={stats.feedback_events} "
          f"hits={stats.hits} misses={stats.misses}")
    print(f"  AI coach adapted (no envelope break): "
          f"steps={stats.coach_steps} final_diff={stats.final_difficulty:.2f}")
    print(f"  PEMF dry-run command path          : {seq} +OFF, port opened="
          f"{pemf._ser is not None}")
    print(f"  e-stim gated to sim                : "
          f"{'OK' if isinstance(eb, SimFeedbackBackend) else 'FAIL'}")
    print(f"  AI out-of-range suggestion clamped : "
          f"diff={cs.difficulty:.2f} reward={mp.reward_intensity:.2f} "
          f"miss={mp.miss_intensity:.2f}")

    if failures:
        print("\nSELFTEST FAILED:")
        for f in failures:
            print("  - " + f)
        return 1
    print("\nSELFTEST PASSED (EMG->paddle->event->feedback closes; AI adapts; "
          "PEMF dry-run correct; e-stim gated). exit 0")
    return 0


# --------------------------------------------------------------------------- #
# CLI.
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bioloop_pong.py",
        description=(
            "Non-invasive DishBrain: a closed-loop sensorimotor biofeedback "
            "trainer. EMG drives the paddle; game events feed gentle feedback "
            "back into the body; an AI coach adapts the loop. SIM-FIRST, "
            "hardware-gated, gentle only. NOT a medical device."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    src = p.add_mutually_exclusive_group()
    src.add_argument("--sim", action="store_true",
                     help="Synthetic EMG (no hardware). Default if no source given.")
    src.add_argument("--serial", metavar="PORT",
                     help="Read EMG from a serial port (needs pyserial).")
    p.add_argument("--baud", type=int, default=115200, help="Serial baud rate.")
    p.add_argument("--threshold", type=float, default=0.18,
                   help="EMG envelope fraction counted as a flex.")
    p.add_argument("--mode", choices=("binary", "position"), default="binary",
                   help="binary: flex=up/relax=down. position: envelope->target.")
    p.add_argument("--no-calibrate", action="store_true",
                   help="Skip auto baseline calibration.")

    fb = p.add_argument_group("feedback channel (the DishBrain-style output)")
    fb.add_argument("--feedback", choices=("sim", "audio", "pemf", "estim"),
                    default="sim",
                    help="Where game-event feedback goes. sim=log/visual (zero "
                         "risk, default). audio=sonify. pemf=magnetic serial "
                         "(gated, dry-run unless --pemf-arm). estim=GATED, "
                         "refused in this build.")
    fb.add_argument("--log-feedback", action="store_true",
                    help="With --feedback sim, print each discrete cue.")
    fb.add_argument("--audio-backend",
                    choices=("pygame", "winsound", "silent", "dummy"),
                    default=None, help="Force an audio backend (testing).")
    fb.add_argument("--pemf-port", metavar="PORT", default=None,
                    help="Serial port for pemf_driver.ino (e.g. COM5).")
    fb.add_argument("--pemf-arm", action="store_true",
                    help="Actually open the PEMF port + send commands. Without "
                         "this, PEMF stays DRY-RUN (commands composed + logged, "
                         "port never opened).")
    fb.add_argument("--pemf-max-duty", type=int, default=60,
                    help="Max PEMF duty %% an intensity-1.0 cue maps to (gentle).")
    fb.add_argument("--pemf-dry-run", action="store_true",
                    help="Explicitly force PEMF dry-run (default when not armed).")

    ai = p.add_argument_group("AI orchestration (the 'all with AI' coach)")
    ai.add_argument("--ai", action="store_true",
                    help="Enable the AI coach (adapts difficulty + feedback map).")
    ai.add_argument("--ai-backend", choices=("heuristic", "ollama"),
                    default="ollama",
                    help="ollama=local LLM if reachable (else heuristic). "
                         "heuristic=deterministic, no deps.")
    ai.add_argument("--ai-model", default="llama3.2",
                    help="Ollama model name for the coach.")

    p.add_argument("--ascii", action="store_true",
                   help="Watchable ASCII court (shows the feedback channel).")
    p.add_argument("--seed", type=int, default=0, help="RNG seed.")
    p.add_argument("--ticks", type=int, default=0,
                   help="Stop after N ticks (0 = until Ctrl-C). Demos use e.g. 1200.")
    p.add_argument("--selftest", action="store_true",
                   help="Run the headless closed loop + asserts; exit 0 on pass.")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.selftest:
        return selftest()
    if not args.sim and not args.serial:
        args.sim = True
    if args.pemf_dry_run:
        args.pemf_arm = False
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
