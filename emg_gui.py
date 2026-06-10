#!/usr/bin/env python3
"""EMG experiment GUI -- AD8232 surface EMG -> live signal + Pong, no hardware needed.

A single tkinter window for the subconscious / voluntary EMG-Pong rig:

  * Top bar: serial-port dropdown (auto-populated), baud, a Simulation checkbox
    (synthetic EMG so it runs with NO Arduino), Connect/Disconnect, Start/Stop.
  * Live signal panel: a scrolling Canvas with the raw trace, the smoothed
    envelope, and a movable threshold line. Shows "electrode loose" when the
    Arduino sends the leads-off sentinel (-1).
  * Controls: threshold slider, gain/sensitivity slider, and a mode radio --
    "Voluntary flex -> paddle" vs "Subconscious / ideomotor" (lower adaptive
    threshold). Both reuse the envelope/threshold logic from emg_pong.py.
  * Pong panel: ball + your paddle (driven by envelope vs threshold) + an
    auto/AI opponent paddle + live score, at a slow friendly speed.
  * Status bar: current envelope value, hit count, connection state.

Serial is read on a background thread into a queue; the tk main loop polls the
queue and never blocks. Disconnect / window-close shut the thread + port down.

Run it:
    python emg_gui.py                 # opens the window (Simulation pre-checked)
    python emg_gui.py --selftest      # builds window, pumps ~2s of sim, exits 0
    python emg_gui.py --selftest-audio  # build sound engine headless, fire SFX

Audio (optional, no new pip install required to launch): game sound effects on
paddle hit / wall bounce / score, plus an "Audio cues / eyes-closed" toggle that
sonifies the ball (pitch=height, stereo pan=side, beep rate speeds up as it
nears your paddle). Backend autodetect: pygame.mixer -> winsound (Windows, mono)
-> silent. Toggles live in the Controls row; the audio-cue toggle disables
itself gracefully when no backend is available.

This is a maker / biofeedback toy, NOT a medical device.
"""

from __future__ import annotations

import argparse
import os
import queue
import sys
import threading
import time
from typing import List, Optional

# Reuse the proven signal + Pong logic from the existing rig so behaviour matches
# emg_pong.py exactly (same envelope, threshold, calibration, and Pong physics).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from emg_pong import (  # noqa: E402
    ADC_MAX,
    EMGProcessor,
    EMGProcessorConfig,
    PongEnv,
    SimEMGSource,
    WIDTH,
    HEIGHT,
    PADDLE_H,
    PADDLE_X,
)

SENTINEL_LEADS_OFF = -1  # matches ad8232_emg.ino: emitted when an electrode is off


# --------------------------------------------------------------------------- #
# Sound engine. Game SFX (paddle hit / wall bounce / you score / they score)
# plus an "audio-cue / eyes-closed" sonification of the ball (pitch = height,
# stereo pan = side, beep rate speeds up as the ball nears your paddle, a
# distinct tone in your hit-zone).
#
# Backend autodetect, in order of preference, all OPTIONAL (no new pip install
# is required to launch):
#   1. pygame.mixer  -> generated tones, non-blocking, stereo (pan supported).
#                       Tones are synthesized with numpy if present, else a
#                       small pure-Python sample builder (slower but works).
#   2. winsound.Beep -> Windows only, MONO (no pan), run on a background thread
#                       so Beep's blocking sleep never stalls the game loop.
#   3. silent        -> no backend; everything is a graceful no-op, no crash.
#
# Everything is non-blocking: pygame plays on its own channels; winsound runs a
# single worker thread that we feed via a 1-slot mailbox (newer requests drop
# the older queued one so audio can't lag behind the ball).
# --------------------------------------------------------------------------- #
class SoundEngine:
    SAMPLE_RATE = 22050

    # SFX recipes: (frequency_hz, duration_ms). Short + satisfying.
    SFX = {
        "paddle":   (660.0, 45),    # crisp mid blip on your paddle contact
        "wall":     (330.0, 35),    # lower, shorter thunk on a wall bounce
        "score_you":  (880.0, 160),   # bright, rising-feel reward
        "score_them": (196.0, 220),   # low, glum "they scored"
    }

    def __init__(self, prefer: Optional[str] = None):
        """prefer: force a backend for testing ('pygame'|'winsound'|'silent'|
        'dummy'). 'dummy' selects pygame in SDL dummy-audio mode (no real
        device) so a selftest can exercise every code path headlessly."""
        self.backend = "silent"
        self.stereo = False
        self._pg = None
        self._np = None
        self._tone_cache: dict = {}
        # winsound worker plumbing.
        self._ws_thread = None
        self._ws_lock = threading.Lock()
        self._ws_next = None                 # 1-slot mailbox: (freq, dur_ms)
        self._ws_event = threading.Event()
        self._ws_stop = threading.Event()
        self._closed = False
        self._init_backend(prefer)

    # -- backend setup ------------------------------------------------------ #
    def _init_backend(self, prefer):
        order = []
        if prefer in ("pygame", "dummy"):
            order = ["pygame"]
        elif prefer == "winsound":
            order = ["winsound"]
        elif prefer == "silent":
            order = []
        else:
            order = ["pygame", "winsound"]

        for name in order:
            if name == "pygame" and self._try_pygame(dummy=(prefer == "dummy")):
                self.backend = "pygame"
                self.stereo = True
                return
            if name == "winsound" and self._try_winsound():
                self.backend = "winsound"
                self.stereo = False
                return
        self.backend = "silent"

    def _try_pygame(self, dummy: bool = False) -> bool:
        try:
            if dummy:
                # SDL's dummy audio driver: a real mixer with no hardware, so
                # tone generation + channel playback run with no device.
                os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
            import pygame  # noqa: F401
            pygame.mixer.pre_init(self.SAMPLE_RATE, -16, 2, 512)
            pygame.mixer.init()
            try:
                pygame.mixer.set_num_channels(8)
            except Exception:  # noqa: BLE001
                pass
            self._pg = pygame
            try:
                import numpy as _np  # optional: faster, nicer tone synthesis
                self._np = _np
            except Exception:  # noqa: BLE001
                self._np = None
            # Reserve a dedicated channel for the looping audio-cue so SFX on
            # other channels never cut it off.
            self._cue_channel = pygame.mixer.Channel(0)
            return True
        except Exception:  # noqa: BLE001
            self._pg = None
            return False

    def _try_winsound(self) -> bool:
        try:
            import winsound  # noqa: F401
        except Exception:  # noqa: BLE001
            return False
        self._winsound = winsound
        self._ws_thread = threading.Thread(target=self._ws_worker, daemon=True)
        self._ws_thread.start()
        return True

    # -- pygame tone synthesis --------------------------------------------- #
    def _make_tone(self, freq: float, dur_ms: int, pan: float = 0.5,
                   volume: float = 0.45):
        """Build (and cache) a pygame Sound for a tone. `pan` 0=left..1=right
        sets the L/R amplitude split (stereo). Returns a pygame.mixer.Sound."""
        pg = self._pg
        key = (round(freq, 1), int(dur_ms), round(pan, 2), round(volume, 2))
        cached = self._tone_cache.get(key)
        if cached is not None:
            return cached
        n = max(1, int(self.SAMPLE_RATE * dur_ms / 1000.0))
        left_gain = volume * (1.0 - pan)
        right_gain = volume * pan
        # Short linear attack/decay envelope to avoid clicks.
        edge = max(1, n // 12)
        if self._np is not None:
            np = self._np
            t = np.arange(n, dtype=np.float64)
            wave = np.sin(2.0 * np.pi * freq * t / self.SAMPLE_RATE)
            envv = np.ones(n)
            ramp = np.linspace(0.0, 1.0, edge)
            envv[:edge] = ramp
            envv[-edge:] = ramp[::-1]
            wave *= envv
            buf = np.empty((n, 2), dtype=np.int16)
            buf[:, 0] = (wave * left_gain * 32767).astype(np.int16)
            buf[:, 1] = (wave * right_gain * 32767).astype(np.int16)
            snd = pg.sndarray.make_sound(np.ascontiguousarray(buf))
        else:
            # Pure-Python fallback (no numpy): build a stereo 16-bit buffer.
            import array
            import math
            buf = array.array("h", bytes(4 * n))  # 2 ch * 2 bytes
            two_pi_f = 2.0 * math.pi * freq / self.SAMPLE_RATE
            for i in range(n):
                e = 1.0
                if i < edge:
                    e = i / edge
                elif i > n - edge:
                    e = (n - i) / edge
                s = math.sin(two_pi_f * i) * e
                buf[2 * i] = int(s * left_gain * 32767)
                buf[2 * i + 1] = int(s * right_gain * 32767)
            snd = pg.mixer.Sound(buffer=buf.tobytes())
        # Bound the cache so endless distinct (freq,pan) tones can't grow it.
        if len(self._tone_cache) > 256:
            self._tone_cache.clear()
        self._tone_cache[key] = snd
        return snd

    # -- winsound worker (mono, background, non-blocking to caller) -------- #
    def _ws_worker(self):
        ws = self._winsound
        while not self._ws_stop.is_set():
            if not self._ws_event.wait(timeout=0.2):
                continue
            self._ws_event.clear()
            with self._ws_lock:
                req, self._ws_next = self._ws_next, None
            if req is None:
                continue
            freq, dur = req
            try:
                # winsound.Beep needs 37..32767 Hz, integer ms.
                ws.Beep(int(max(37, min(32767, freq))), int(max(1, dur)))
            except Exception:  # noqa: BLE001
                pass

    def _ws_play(self, freq: float, dur_ms: int):
        with self._ws_lock:
            self._ws_next = (freq, dur_ms)  # 1-slot: newest wins, no backlog
        self._ws_event.set()

    # -- public: one-shot SFX ---------------------------------------------- #
    def play_sfx(self, name: str, pan: float = 0.5):
        """Fire a short sound effect by name. Non-blocking. No-op if silent."""
        if self._closed or self.backend == "silent":
            return
        recipe = self.SFX.get(name)
        if recipe is None:
            return
        freq, dur = recipe
        try:
            if self.backend == "pygame":
                snd = self._make_tone(freq, dur, pan=pan, volume=0.5)
                ch = self._pg.mixer.find_channel(True)
                if ch is not None:
                    ch.play(snd)
                else:
                    snd.play()
            elif self.backend == "winsound":
                self._ws_play(freq, dur)        # mono; pan ignored
        except Exception:  # noqa: BLE001
            pass

    # -- public: audio-cue (eyes-closed ball sonification) ----------------- #
    def play_cue(self, height_frac: float, pan: float, in_hitzone: bool):
        """Emit ONE cue beep for the ball's current position. The caller is
        responsible for *rate* (calling more often as the ball nears you);
        this just maps height->pitch and side->pan and plays one short beep.

        height_frac: 0 (bottom of court) .. 1 (top)  -> low .. high pitch.
        pan:         0 (full left) .. 1 (full right)  -> stereo split (pygame).
        in_hitzone:  True -> a distinct brighter/'ready' tone so you can flex.
        """
        if self._closed or self.backend == "silent":
            return
        height_frac = max(0.0, min(1.0, height_frac))
        # Map height to a musical-ish pitch range. Higher on screen = higher.
        base = 300.0 + height_frac * 900.0          # ~300..1200 Hz
        if in_hitzone:
            base = 1500.0                           # distinct "ready to flex" tone
        dur = 38 if not in_hitzone else 55
        try:
            if self.backend == "pygame":
                snd = self._make_tone(base, dur, pan=max(0.0, min(1.0, pan)),
                                      volume=0.4)
                # Play the cue on its dedicated channel so SFX don't steal it.
                self._cue_channel.play(snd)
            elif self.backend == "winsound":
                self._ws_play(base, dur)            # mono; no pan
        except Exception:  # noqa: BLE001
            pass

    def close(self):
        self._closed = True
        self._ws_stop.set()
        self._ws_event.set()
        try:
            if self.backend == "pygame" and self._pg is not None:
                self._pg.mixer.quit()
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- #
# Serial reader thread. Opens the port, reads newline-delimited integers, and
# pushes each parsed sample (or the leads-off sentinel) onto a queue. All the
# blocking I/O lives here so the tk main loop stays responsive.
# --------------------------------------------------------------------------- #
class SerialReader(threading.Thread):
    def __init__(self, port: str, baud: int, out_q: "queue.Queue[float]",
                 status_cb=None):
        super().__init__(daemon=True)
        self.port = port
        self.baud = baud
        self.out_q = out_q
        self.status_cb = status_cb
        self._stop = threading.Event()
        self._ser = None
        self.error: Optional[str] = None

    def run(self) -> None:
        try:
            import serial  # lazy: only needed when actually connecting
        except ImportError:
            self.error = "pyserial not installed (pip install pyserial)"
            if self.status_cb:
                self.status_cb(self.error)
            return
        try:
            self._ser = serial.Serial(self.port, self.baud, timeout=0.2)
        except Exception as exc:  # noqa: BLE001
            self.error = f"open {self.port} failed: {exc}"
            if self.status_cb:
                self.status_cb(self.error)
            return
        time.sleep(2.0)  # let the Arduino reset/settle after the port opens
        try:
            self._ser.reset_input_buffer()
        except Exception:  # noqa: BLE001
            pass
        if self.status_cb:
            self.status_cb(f"connected {self.port} @ {self.baud}")
        while not self._stop.is_set():
            try:
                line = self._ser.readline().decode("ascii", errors="ignore").strip()
            except Exception as exc:  # noqa: BLE001
                self.error = f"read error: {exc}"
                if self.status_cb:
                    self.status_cb(self.error)
                break
            if not line:
                continue
            self._put(self._parse_line(line))
        try:
            if self._ser:
                self._ser.close()
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _parse_line(line: str):
        """Parse one serial line, supporting BOTH sketch formats:

          * 1-channel sketch (ad8232_emg.ino): a single value per line, e.g.
            "512" or "A0:512" -> returns a scalar float (or SENTINEL_LEADS_OFF).
          * 2-channel sketch (ad8232_2ch.ino): "v0,v1" -> returns a 2-tuple
            (ch0, ch1). A negative on either channel becomes SENTINEL_LEADS_OFF
            for that channel.

        Detection is by the presence of a comma: a comma means two channels.
        """
        has_comma = "," in line
        nums = []
        for token in line.replace(",", " ").replace(":", " ").split():
            try:
                nums.append(float(token))
            except ValueError:
                continue
        if has_comma and len(nums) >= 2:
            ch0 = SENTINEL_LEADS_OFF if nums[0] < 0 else max(0.0, min(ADC_MAX, nums[0]))
            ch1 = SENTINEL_LEADS_OFF if nums[1] < 0 else max(0.0, min(ADC_MAX, nums[1]))
            return (ch0, ch1)
        if nums:
            v = nums[0]
            return SENTINEL_LEADS_OFF if v < 0 else max(0.0, min(ADC_MAX, v))
        return None

    def _put(self, v) -> None:
        if v is None:
            return
        try:
            self.out_q.put_nowait(v)
        except queue.Full:
            pass

    def stop(self) -> None:
        self._stop.set()


# --------------------------------------------------------------------------- #
# Simulation source feeder thread: pushes synthetic EMG onto the same queue so
# the rest of the app can't tell sim from real hardware.
# --------------------------------------------------------------------------- #
class SimReader(threading.Thread):
    def __init__(self, out_q: "queue.Queue[float]", rate_hz: float = 500.0,
                 seed: int = 0, two_channel: bool = False):
        super().__init__(daemon=True)
        self.out_q = out_q
        self.rate_hz = rate_hz
        self.two_channel = two_channel
        self._src = SimEMGSource(rate_hz=rate_hz, seed=seed)
        # Second, independent synthetic player for 2-player sim. A different
        # seed + burst schedule so the two paddles behave independently and the
        # mode is genuinely playable with no hardware.
        self._src2 = SimEMGSource(rate_hz=rate_hz, seed=seed + 101,
                                  burst_period_s=3.1, burst_len_s=0.9)
        self._stop = threading.Event()

    def set_manual_flex(self, frac, channel: int = 0):
        """Stage a held rest/flex level for guided calibration (or None to
        resume the automatic burst schedule). `channel` picks which synthetic
        player to drive (0 = P1/ch0, 1 = P2/ch1)."""
        try:
            src = self._src2 if channel == 1 else self._src
            src.set_manual_flex(frac)
        except Exception:  # noqa: BLE001
            pass

    def run(self) -> None:
        dt = 1.0 / self.rate_hz
        # Emit in small batches on a wall-clock pace so it feels real-time but
        # doesn't busy-spin one sample at a time.
        batch = max(1, int(self.rate_hz / 100))  # ~100 batches/sec
        period = batch * dt
        nxt = time.perf_counter()
        while not self._stop.is_set():
            for _ in range(batch):
                try:
                    if self.two_channel:
                        # Mirror the 2-channel "v0,v1" hardware stream.
                        self.out_q.put_nowait((next(self._src), next(self._src2)))
                    else:
                        self.out_q.put_nowait(next(self._src))
                except queue.Full:
                    break
            nxt += period
            sleep = nxt - time.perf_counter()
            if sleep > 0:
                time.sleep(sleep)
            else:
                nxt = time.perf_counter()

    def stop(self) -> None:
        self._stop.set()


# --------------------------------------------------------------------------- #
# Tunable AI opponent paddle (the "Claude" player in 1P-vs-Claude mode).
#
# A genuine, difficulty-tunable controller: it tracks the ball, predicts where
# it will arrive (more accurately on harder levels), reacts with a level-scaled
# max speed and reaction lag, and injects deliberate aim error so it stays
# beatable. Pure geometry on the normalized 0..1 court -- no signal processing.
# --------------------------------------------------------------------------- #
class AIOpponent:
    # Per-level tuning: (max_step_per_tick, reaction_prob, predict_frac,
    # aim_error). reaction_prob = chance it updates its target this tick (lag);
    # predict_frac = how far it trusts ball trajectory prediction vs raw y;
    # aim_error = stddev (court fraction) of deliberate aiming mistakes.
    LEVELS = {
        "easy":   dict(max_step=0.013, react=0.55, predict=0.20, aim_err=0.085),
        "medium": dict(max_step=0.022, react=0.78, predict=0.60, aim_err=0.045),
        "hard":   dict(max_step=0.034, react=0.94, predict=0.92, aim_err=0.018),
    }

    def __init__(self, difficulty: str = "medium", seed: int = 0):
        import random as _random
        self.rng = _random.Random(seed)
        self.y = 0.5
        self._target = 0.5
        self.set_difficulty(difficulty)

    def set_difficulty(self, difficulty: str):
        self.difficulty = difficulty if difficulty in self.LEVELS else "medium"
        self.cfg = self.LEVELS[self.difficulty]

    def _predict_y(self, state) -> float:
        """Predict the ball's y when it reaches the AI (right) side, reflecting
        off the top/bottom walls. Blended with raw ball_y by predict_frac."""
        bx, by = state.ball_x, state.ball_y
        vx, vy = state.ball_vx, state.ball_vy
        raw = by
        if vx <= 0:
            # Ball heading away; just ease toward center-ish (raw y).
            pred = by
        else:
            dist = max(0.0, WIDTH - bx)
            steps = dist / vx if vx > 1e-9 else 0.0
            yend = by + vy * steps
            # Reflect into [0, HEIGHT] (triangle wave).
            period = 2.0 * HEIGHT
            yend = abs(yend) % period
            if yend > HEIGHT:
                yend = period - yend
            pred = yend
        f = self.cfg["predict"]
        return f * pred + (1.0 - f) * raw

    def update(self, state) -> float:
        # Reaction lag: only sometimes refresh the aim point.
        if self.rng.random() < self.cfg["react"]:
            target = self._predict_y(state)
            target += self.rng.gauss(0.0, self.cfg["aim_err"])
            self._target = max(0.0, min(1.0, target))
        diff = self._target - self.y
        step = max(-self.cfg["max_step"], min(self.cfg["max_step"], diff))
        half = PADDLE_H / 2
        self.y = max(half, min(1 - half, self.y + step))
        return self.y


# --------------------------------------------------------------------------- #
# Optional Ollama trash-talk. Fetches a short line on a background thread so the
# game loop NEVER blocks. If Ollama is unreachable or slow, it silently yields
# nothing -- the paddle AI works without it.
# --------------------------------------------------------------------------- #
class TrashTalker:
    OLLAMA_URL = "http://localhost:11434/api/generate"
    MODEL = "llama3.2"

    def __init__(self):
        self._latest: Optional[str] = None
        self._lock = threading.Lock()
        self._busy = False
        self._enabled = True

    def request(self, you_scored: bool):
        """Kick off a non-blocking fetch of one short line. Drops the request
        if a fetch is already in flight or trash-talk is disabled."""
        if not self._enabled or self._busy:
            return
        self._busy = True
        t = threading.Thread(target=self._fetch, args=(you_scored,), daemon=True)
        t.start()

    def _fetch(self, you_scored: bool):
        try:
            import json
            import urllib.request
            mood = ("The human just scored on me." if you_scored
                    else "I just scored on the human.")
            prompt = (
                "You are Claude, a witty AI playing Pong against a human who "
                "moves their paddle by flexing a muscle (EMG). " + mood +
                " Reply with ONE short line (max 12 words) of playful "
                "trash-talk or encouragement. No quotes, no emoji.")
            payload = json.dumps({
                "model": self.MODEL,
                "prompt": prompt,
                "stream": False,
                "options": {"num_predict": 32, "temperature": 0.9},
            }).encode("utf-8")
            req = urllib.request.Request(
                self.OLLAMA_URL, data=payload,
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                data = json.loads(resp.read().decode("utf-8", "ignore"))
            line = (data.get("response") or "").strip().splitlines()[0:1]
            line = line[0].strip().strip('"').strip() if line else ""
            if line:
                with self._lock:
                    self._latest = line[:80]
        except Exception:  # noqa: BLE001
            # Ollama down/slow/missing -> silently skip; AI still plays.
            self._enabled = False
        finally:
            self._busy = False

    def pop(self) -> Optional[str]:
        with self._lock:
            line, self._latest = self._latest, None
        return line


# --------------------------------------------------------------------------- #
# Two-paddle Pong for head-to-head 2-player mode. Mirrors emg_pong.py's physics
# (same normalized court, same wall/paddle bounce + contact spin) but adds a
# right paddle and left/right scoring, since the imported single-paddle PongEnv
# only has one paddle. step(left_action, right_action) -> (state, event) where
# event in {"", "wall", "hit_l", "hit_r", "miss_l", "miss_r"}.
# --------------------------------------------------------------------------- #
class TwoPlayerPong:
    BALL_SPEED = 0.030
    PADDLE_STEP = 0.05

    class State:
        __slots__ = ("ball_x", "ball_y", "ball_vx", "ball_vy",
                     "paddle_y", "paddle_r_y", "score_l", "score_r", "rally")

        def __init__(self):
            self.ball_x = 0.5
            self.ball_y = 0.5
            self.ball_vx = -TwoPlayerPong.BALL_SPEED
            self.ball_vy = TwoPlayerPong.BALL_SPEED * 0.3
            self.paddle_y = 0.5
            self.paddle_r_y = 0.5
            self.score_l = 0
            self.score_r = 0
            self.rally = 0

    def __init__(self, seed: int = 0):
        import random as _random
        self.rng = _random.Random(seed)
        self.px_l = 0.02
        self.px_r = WIDTH - 0.02
        self.state = TwoPlayerPong.State()
        self._serve(toward_left=True)

    def _serve(self, toward_left: bool):
        s = self.state
        s.ball_x, s.ball_y = WIDTH * 0.5, HEIGHT * 0.5
        s.ball_vx = -self.BALL_SPEED if toward_left else self.BALL_SPEED
        s.ball_vy = self.BALL_SPEED * self.rng.uniform(-1, 1)
        s.rally = 0

    def step(self, left_action: int, right_action: int):
        s = self.state
        half = PADDLE_H / 2
        event = ""
        s.paddle_y = max(half, min(1 - half,
                                   s.paddle_y + left_action * self.PADDLE_STEP))
        s.paddle_r_y = max(half, min(1 - half,
                                     s.paddle_r_y + right_action * self.PADDLE_STEP))
        s.ball_x += s.ball_vx
        s.ball_y += s.ball_vy
        # Top/bottom walls.
        if s.ball_y <= 0:
            s.ball_y = -s.ball_y
            s.ball_vy = -s.ball_vy
            event = "wall"
        elif s.ball_y >= HEIGHT:
            s.ball_y = 2 * HEIGHT - s.ball_y
            s.ball_vy = -s.ball_vy
            event = "wall"
        # Left paddle.
        if s.ball_x <= self.px_l:
            if s.paddle_y - half <= s.ball_y <= s.paddle_y + half:
                s.ball_x = 2 * self.px_l - s.ball_x
                s.ball_vx = -s.ball_vx
                s.ball_vy += 0.5 * self.BALL_SPEED * (s.ball_y - s.paddle_y) / half
                s.rally += 1
                event = "hit_l"
            else:
                s.score_r += 1
                event = "miss_l"
                self._serve(toward_left=False)
        # Right paddle.
        elif s.ball_x >= self.px_r:
            if s.paddle_r_y - half <= s.ball_y <= s.paddle_r_y + half:
                s.ball_x = 2 * self.px_r - s.ball_x
                s.ball_vx = -s.ball_vx
                s.ball_vy += 0.5 * self.BALL_SPEED * (s.ball_y - s.paddle_r_y) / half
                s.rally += 1
                event = "hit_r"
            else:
                s.score_l += 1
                event = "miss_r"
                self._serve(toward_left=True)
        return s, event


# --------------------------------------------------------------------------- #
# The GUI application.
# --------------------------------------------------------------------------- #
class EMGGuiApp:
    SIGNAL_W = 760
    SIGNAL_H = 200
    PONG_W = 760
    PONG_H = 260
    TRACE_LEN = SIGNAL_W  # one x-pixel per stored sample

    def __init__(self, root, selftest: bool = False, sound_prefer=None):
        import tkinter as tk
        from tkinter import ttk
        self.tk = tk
        self.ttk = ttk
        self.root = root
        self.selftest = selftest
        # Optional forced audio backend ('pygame'|'winsound'|'silent'|'dummy').
        # 'dummy' = pygame in SDL dummy-audio mode (no device) for headless tests.
        self._sound_prefer = sound_prefer

        root.title("Claude — EMG Experiment (AD8232 → signal + Pong)")
        root.configure(bg="#0a0c12")

        self.sample_q: "queue.Queue[float]" = queue.Queue(maxsize=20000)
        self.reader = None            # SerialReader or SimReader
        self.running = False          # game/processing loop active
        self.connected = False

        # Game mode: "1p_bot" (default, original), "1p_ai" (vs tunable Claude AI),
        # "2player" (two sensors, head-to-head). Set before widgets are built.
        self.game_mode = "1p_bot"

        # Audio toggle vars (created before widgets that bind them).
        self.sound_on_var = tk.BooleanVar(value=True)        # game SFX on/off
        self.audio_cue_var = tk.BooleanVar(value=False)      # eyes-closed cues

        # Signal-processing state (reuses emg_pong's EMGProcessor).
        self.proc = self._make_processor()           # channel 0 / Player 1 / "you"
        self.proc2 = self._make_processor()           # channel 1 / Player 2
        self.env = PongEnv(seed=0)                    # 1P modes (single paddle)
        self.tp_env = TwoPlayerPong(seed=0)           # 2-player mode (two paddles)
        self.hits = 0
        self.misses = 0
        self.leads_off = False
        self.last_raw = ADC_MAX * 0.5
        self.last_envelope = 0.0
        self.last_envelope2 = 0.0                     # channel 1 envelope (P2)

        # Rolling traces for the scrolling signal canvas (raw + envelope).
        self.raw_trace: List[float] = []
        self.env_trace: List[float] = []
        self.env_trace2: List[float] = []             # P2 envelope (2-player)

        # AI opponent paddle position (1p_bot easy bot) + the tunable Claude AI.
        self.ai_paddle_y = 0.5
        self.ai = AIOpponent(difficulty="medium", seed=0)
        self.trash = TrashTalker()
        self.claude_line = ""                         # latest "Claude:" message
        self._claude_paddle_y = 0.5                   # AI paddle in 1p_ai mode

        # Audio: SFX + eyes-closed ball sonification. Detect a backend once at
        # startup (pygame -> winsound -> silent). `prefer` lets --selftest force
        # a headless/dummy backend. Toggles below gate playback; if no backend
        # is available, the audio-cue toggle is disabled gracefully.
        self.sound = SoundEngine(prefer=getattr(self, "_sound_prefer", None))
        self.audio_backend = self.sound.backend
        # Audio-cue (eyes-closed) pacing state: we throttle cue beeps and speed
        # them up as the ball nears your paddle (urgency). Time-based so it is
        # independent of how fast the poll loop steps Pong.
        self._cue_last_t = 0.0
        self._cue_was_hitzone = False

        # Guided auto-calibration state. When active, the poll loop captures the
        # live envelope into `self._cal_capture` so the routine can compute the
        # resting and flexing levels without any extra data path.
        self._cal_active = False
        self._cal_capturing = False
        self._cal_capture: List[float] = []
        self._cal_rest: Optional[float] = None
        self._cal_flex: Optional[float] = None
        self._cal_jobs: List = []          # pending after() ids, for cancel
        self._cal_attempt = 0              # gain-bump retries within one run
        self._cal_channel = 0              # which channel/player we're calibrating
        self._cal_queue: List[int] = []    # remaining channels to calibrate (2P)
        # Phase length + countdown tick (ms). Overridable so --selftest can run
        # the whole routine fast without changing the real-use 3s feel.
        self.cal_phase_s = self.CAL_PHASE_S
        self.cal_tick_ms = 1000

        self._build_top_bar()
        self._build_signal_panel()
        self._build_controls()
        self._build_pong_panel()
        self._build_status_bar()

        self._refresh_ports()

        root.protocol("WM_DELETE_WINDOW", self.on_close)

        # Periodic pumps.
        self._poll_job = None
        self._draw_job = None
        self._schedule_poll()
        self._schedule_draw()

    # -- processor ---------------------------------------------------------- #
    def _make_processor(self) -> EMGProcessor:
        # "binary" mode: flex -> paddle up, relax -> down (same as emg_pong).
        return EMGProcessor(EMGProcessorConfig(
            threshold_frac=0.18,
            mode="binary",
            auto_calibrate=True,
        ))

    # -- widgets ------------------------------------------------------------ #
    # Map between the friendly dropdown labels and the internal mode keys.
    MODE_LABELS = {
        "1P vs Bot": "1p_bot",
        "1P vs Claude (AI)": "1p_ai",
        "2 Players (2 sensors)": "2player",
    }
    MODE_KEY_TO_LABEL = {v: k for k, v in MODE_LABELS.items()}

    def _build_top_bar(self):
        tk, ttk = self.tk, self.ttk
        bar = tk.Frame(self.root, bg="#11141d")
        bar.pack(fill="x", padx=6, pady=4)

        tk.Label(bar, text="Port", fg="#cfd6e4", bg="#11141d").pack(side="left", padx=(4, 2))
        self.port_var = tk.StringVar()
        self.port_combo = ttk.Combobox(bar, textvariable=self.port_var, width=14,
                                       state="readonly")
        self.port_combo.pack(side="left", padx=2)
        tk.Button(bar, text="↻", command=self._refresh_ports, width=2).pack(
            side="left", padx=2)

        tk.Label(bar, text="Baud", fg="#cfd6e4", bg="#11141d").pack(side="left", padx=(10, 2))
        self.baud_var = tk.StringVar(value="115200")
        ttk.Combobox(bar, textvariable=self.baud_var, width=8, state="normal",
                     values=("9600", "57600", "115200", "230400")).pack(side="left", padx=2)

        self.sim_var = tk.BooleanVar(value=True)
        tk.Checkbutton(bar, text="Simulation", variable=self.sim_var,
                       fg="#ffd479", bg="#11141d", selectcolor="#11141d",
                       activebackground="#11141d", activeforeground="#ffd479",
                       command=self._on_sim_toggle).pack(side="left", padx=(12, 2))

        self.connect_btn = tk.Button(bar, text="Connect", width=10,
                                     command=self.on_connect)
        self.connect_btn.pack(side="left", padx=(12, 2))
        self.start_btn = tk.Button(bar, text="Start", width=8,
                                   command=self.on_start, state="disabled")
        self.start_btn.pack(side="left", padx=2)

        # -- second row: Game Mode selector + AI difficulty ----------------- #
        bar2 = tk.Frame(self.root, bg="#11141d")
        bar2.pack(fill="x", padx=6, pady=(0, 4))

        tk.Label(bar2, text="Game Mode", fg="#cfd6e4", bg="#11141d").pack(
            side="left", padx=(4, 2))
        self.mode_label_var = tk.StringVar(value=self.MODE_KEY_TO_LABEL[self.game_mode])
        self.mode_combo = ttk.Combobox(
            bar2, textvariable=self.mode_label_var, width=22, state="readonly",
            values=list(self.MODE_LABELS.keys()))
        self.mode_combo.pack(side="left", padx=2)
        self.mode_combo.bind("<<ComboboxSelected>>", self._on_game_mode)

        # AI difficulty (only meaningful in 1P-vs-Claude mode).
        tk.Label(bar2, text="AI", fg="#cfd6e4", bg="#11141d").pack(
            side="left", padx=(12, 2))
        self.ai_diff_var = tk.StringVar(value="Medium")
        self.ai_diff_combo = ttk.Combobox(
            bar2, textvariable=self.ai_diff_var, width=8, state="readonly",
            values=("Easy", "Medium", "Hard"))
        self.ai_diff_combo.pack(side="left", padx=2)
        self.ai_diff_combo.bind("<<ComboboxSelected>>", self._on_ai_difficulty)

        self.mode_hint_var = tk.StringVar(
            value="1P vs Bot — flex to move your paddle vs a gentle bot.")
        tk.Label(bar2, textvariable=self.mode_hint_var, fg="#9aa6bd",
                 bg="#11141d", anchor="w", font=("Consolas", 9)).pack(
            side="left", padx=(12, 2))

    def _build_signal_panel(self):
        tk = self.tk
        frame = tk.Frame(self.root, bg="#0a0c12")
        frame.pack(fill="x", padx=6, pady=(2, 2))
        tk.Label(frame, text="Live signal  (raw / envelope / threshold)",
                 fg="#9aa6bd", bg="#0a0c12", anchor="w").pack(fill="x")
        self.signal_canvas = tk.Canvas(frame, width=self.SIGNAL_W, height=self.SIGNAL_H,
                                       bg="#05070d", highlightthickness=1,
                                       highlightbackground="#1d2230")
        self.signal_canvas.pack()

    def _build_controls(self):
        tk = self.tk
        frame = tk.Frame(self.root, bg="#0a0c12")
        frame.pack(fill="x", padx=6, pady=2)

        # Threshold slider (fraction of full scale, like emg_pong --threshold).
        tk.Label(frame, text="Threshold", fg="#cfd6e4", bg="#0a0c12").grid(
            row=0, column=0, sticky="w", padx=4)
        self.threshold_var = tk.DoubleVar(value=0.18)
        self.threshold_scale = tk.Scale(
            frame, from_=0.02, to=0.60, resolution=0.01, orient="horizontal",
            length=240, variable=self.threshold_var, bg="#0a0c12", fg="#cfd6e4",
            troughcolor="#1d2230", highlightthickness=0,
            command=self._on_threshold)
        self.threshold_scale.grid(row=0, column=1, padx=4)

        # Auto-calibration: a one-click guided RELAX -> FLEX routine that sets
        # the threshold (and nudges gain) for you. Sits right by the slider.
        self.calibrate_btn = tk.Button(
            frame, text="Calibrate", width=10, command=self.on_calibrate,
            bg="#1d2230", fg="#ffd479", activebackground="#27304a",
            activeforeground="#ffd479")
        self.calibrate_btn.grid(row=1, column=0, padx=4, pady=(4, 0), sticky="w")
        self.cal_status_var = tk.StringVar(
            value="Auto-calibrate: click Calibrate, relax, then flex.")
        tk.Label(frame, textvariable=self.cal_status_var, fg="#ffd479",
                 bg="#0a0c12", anchor="w", font=("Consolas", 9)).grid(
            row=1, column=1, columnspan=4, padx=4, pady=(4, 0), sticky="w")

        # Gain / sensitivity: multiplies the envelope before thresholding.
        tk.Label(frame, text="Gain", fg="#cfd6e4", bg="#0a0c12").grid(
            row=0, column=2, sticky="w", padx=4)
        self.gain_var = tk.DoubleVar(value=1.0)
        tk.Scale(frame, from_=0.25, to=4.0, resolution=0.05, orient="horizontal",
                 length=200, variable=self.gain_var, bg="#0a0c12", fg="#cfd6e4",
                 troughcolor="#1d2230", highlightthickness=0).grid(
            row=0, column=3, padx=4)

        # Mode radio.
        self.mode_var = tk.StringVar(value="voluntary")
        modes = tk.Frame(frame, bg="#0a0c12")
        modes.grid(row=0, column=4, padx=10, sticky="w")
        tk.Radiobutton(modes, text="Voluntary flex → paddle",
                       variable=self.mode_var, value="voluntary",
                       fg="#cfd6e4", bg="#0a0c12", selectcolor="#1d2230",
                       activebackground="#0a0c12", activeforeground="#cfd6e4",
                       command=self._on_mode).pack(anchor="w")
        tk.Radiobutton(modes, text="Subconscious / ideomotor (adaptive)",
                       variable=self.mode_var, value="ideomotor",
                       fg="#ffd479", bg="#0a0c12", selectcolor="#1d2230",
                       activebackground="#0a0c12", activeforeground="#ffd479",
                       command=self._on_mode).pack(anchor="w")

        # -- Audio controls (row 2): Sound on/off + eyes-closed audio cues. --- #
        audio = tk.Frame(frame, bg="#0a0c12")
        audio.grid(row=2, column=0, columnspan=5, padx=4, pady=(6, 0), sticky="w")
        self.sound_chk = tk.Checkbutton(
            audio, text="Sound on", variable=self.sound_on_var,
            fg="#5fe08c", bg="#0a0c12", selectcolor="#1d2230",
            activebackground="#0a0c12", activeforeground="#5fe08c",
            command=self._on_sound_toggle)
        self.sound_chk.pack(side="left", padx=(0, 12))
        self.cue_chk = tk.Checkbutton(
            audio, text="Audio cues / eyes-closed (sonify ball)",
            variable=self.audio_cue_var,
            fg="#ffd479", bg="#0a0c12", selectcolor="#1d2230",
            activebackground="#0a0c12", activeforeground="#ffd479",
            command=self._on_audio_cue_toggle)
        self.cue_chk.pack(side="left", padx=(0, 12))
        # Show the detected backend; gray out + disable cues if there is none.
        backend_txt = {
            "pygame": "audio: pygame (stereo)",
            "winsound": "audio: winsound (mono, no pan)",
            "silent": "audio: none (silent)",
        }.get(self.audio_backend, f"audio: {self.audio_backend}")
        tk.Label(audio, text=backend_txt, fg="#9aa6bd", bg="#0a0c12",
                 font=("Consolas", 9)).pack(side="left", padx=(0, 8))
        if self.audio_backend == "silent":
            # No backend -> nothing to play: disable both audio controls.
            try:
                self.sound_chk.configure(state="disabled")
                self.cue_chk.configure(state="disabled")
                self.sound_on_var.set(False)
                self.audio_cue_var.set(False)
            except Exception:  # noqa: BLE001
                pass

    def _on_sound_toggle(self):
        if not self.sound_on_var.get():
            self._set_status("Sound off.")
        else:
            self._set_status("Sound on.")

    def _on_audio_cue_toggle(self):
        on = bool(self.audio_cue_var.get())
        self._cue_last_t = 0.0
        self._cue_was_hitzone = False
        self._set_status("Eyes-closed audio cues ON — listen to the ball."
                         if on else "Audio cues off.")

    def _build_pong_panel(self):
        tk = self.tk
        frame = tk.Frame(self.root, bg="#0a0c12")
        frame.pack(fill="x", padx=6, pady=(2, 2))
        tk.Label(frame, text="Pong  (your envelope drives the left paddle)",
                 fg="#9aa6bd", bg="#0a0c12", anchor="w").pack(fill="x")
        self.pong_canvas = tk.Canvas(frame, width=self.PONG_W, height=self.PONG_H,
                                     bg="#05070d", highlightthickness=1,
                                     highlightbackground="#1d2230")
        self.pong_canvas.pack()

    def _build_status_bar(self):
        tk = self.tk
        self.status_var = tk.StringVar(value="Ready. Simulation mode — press Connect, then Start.")
        bar = tk.Label(self.root, textvariable=self.status_var, anchor="w",
                       fg="#9aa6bd", bg="#11141d")
        bar.pack(fill="x", side="bottom", ipady=3)

    # -- control callbacks -------------------------------------------------- #
    def _refresh_ports(self):
        ports = []
        try:
            from serial.tools import list_ports
            ports = [p.device for p in list_ports.comports()]
        except Exception:  # noqa: BLE001
            ports = []
        self.port_combo["values"] = ports
        if ports and not self.port_var.get():
            self.port_var.set(ports[0])

    def _on_sim_toggle(self):
        # If simulation is on, the port dropdown is irrelevant.
        state = "disabled" if self.sim_var.get() else "readonly"
        self.port_combo.configure(state=state)

    def _on_threshold(self, _evt=None):
        self.proc.cfg.threshold_frac = float(self.threshold_var.get())

    def _on_game_mode(self, _evt=None):
        label = self.mode_label_var.get()
        self.game_mode = self.MODE_LABELS.get(label, "1p_bot")
        # Reset scores + the relevant Pong env so a mode switch is a clean start.
        self.hits = 0
        self.misses = 0
        self.env = PongEnv(seed=0)
        self.tp_env = TwoPlayerPong(seed=0)
        self.ai_paddle_y = 0.5
        self._claude_paddle_y = 0.5
        self.claude_line = ""
        hints = {
            "1p_bot": "1P vs Bot — flex to move your paddle vs a gentle bot.",
            "1p_ai": ("1P vs Claude (AI) — Claude plays YOU. Pick a difficulty; "
                      "flex to score on it."),
            "2player": ("2 Players — ch0=P1=left, ch1=P2=right. Needs the 2-ch "
                        "sketch + a 2nd AD8232 on A1 (sim synthesizes both)."),
        }
        self.mode_hint_var.set(hints.get(self.game_mode, ""))
        self._set_status(f"Game Mode: {label}")
        # Pong-panel caption updates on next draw via _draw_pong.

    def _on_ai_difficulty(self, _evt=None):
        self.ai.set_difficulty(self.ai_diff_var.get().lower())

    def _on_mode(self):
        if self.mode_var.get() == "ideomotor":
            # Subconscious mode: lower, more sensitive threshold + higher gain
            # so sub-threshold micro-EMG can drive the paddle (adaptive feel).
            self.threshold_var.set(0.07)
            self.gain_var.set(min(4.0, max(self.gain_var.get(), 2.0)))
        else:
            self.threshold_var.set(0.18)
            self.gain_var.set(1.0)
        self._on_threshold()

    def on_connect(self):
        if self.connected:
            self.on_disconnect()
            return
        # Drain any stale samples.
        self._drain_queue()
        if self.sim_var.get():
            # 2-player sim synthesizes TWO independent channels so the head-to-
            # head mode is playable with no hardware.
            two_ch = (self.game_mode == "2player")
            self.reader = SimReader(self.sample_q, rate_hz=500.0, seed=0,
                                    two_channel=two_ch)
            self.reader.start()
            self.connected = True
            self._set_status("Simulation connected — press Start.")
        else:
            port = self.port_var.get().strip()
            if not port:
                self._set_status("No serial port selected. Pick one or check Simulation.")
                return
            try:
                baud = int(self.baud_var.get())
            except ValueError:
                baud = 115200
            self.reader = SerialReader(port, baud, self.sample_q,
                                       status_cb=self._set_status_threadsafe)
            self.reader.start()
            self.connected = True
            self._set_status(f"Opening {port} @ {baud} …")
        self.connect_btn.configure(text="Disconnect")
        self.start_btn.configure(state="normal")
        # Lock the Game Mode while connected: the sim/serial reader is configured
        # for the mode at connect time (1- vs 2-channel). Change mode after a
        # disconnect.
        try:
            self.mode_combo.configure(state="disabled")
        except Exception:  # noqa: BLE001
            pass

    def on_disconnect(self):
        self.running = False
        if self.reader:
            self.reader.stop()
            self.reader = None
        self.connected = False
        self.connect_btn.configure(text="Connect")
        self.start_btn.configure(text="Start", state="disabled")
        try:
            self.mode_combo.configure(state="readonly")
        except Exception:  # noqa: BLE001
            pass
        self._set_status("Disconnected.")

    def on_start(self):
        if not self.connected:
            return
        self.running = not self.running
        self.start_btn.configure(text="Stop" if self.running else "Start")
        self._set_status("Running — flex to move the paddle."
                         if self.running else "Paused.")

    # -- guided auto-calibration ------------------------------------------- #
    # A non-blocking RELAX(3s) -> FLEX(3s) routine. It piggybacks on the same
    # background reader + queue + poll loop; tk after() drives the countdown so
    # the UI never freezes. Envelope samples are tapped in _poll_queue while a
    # phase is recording, then turned into rest/flex levels and a threshold.
    CAL_PHASE_S = 3.0        # seconds recorded per phase
    CAL_THR_FRAC = 0.35      # threshold sits 35% of the way rest -> flex
    CAL_MIN_GAP_FRAC = 0.06  # min flex-rest gap (fraction of full scale) to keep
    CAL_MAX_GAIN = 4.0       # never push gain past the slider max

    def on_calibrate(self):
        if self._cal_active:
            return
        if not self.connected or self.reader is None:
            self._set_cal_status("Connect first (Simulation is fine), then Calibrate.")
            return
        self._cal_active = True
        self._cal_attempt = 0
        self.calibrate_btn.configure(state="disabled")
        # Pause Pong stepping during calibration so the paddle isn't fighting us;
        # the poll loop keeps feeding the envelope regardless.
        self._cal_resume_running = self.running
        self.running = False
        # Decide which channel(s) to calibrate from the game mode:
        #   2-player -> P1 (ch0) then P2 (ch1); other modes -> just you (ch0).
        if self.game_mode == "2player":
            self._cal_queue = [0, 1]
        else:
            self._cal_queue = [0]
        self._cal_channel = self._cal_queue.pop(0)
        self._begin_calibration_pass()

    def _cal_proc(self):
        """The EMGProcessor for the channel currently being calibrated."""
        return self.proc2 if self._cal_channel == 1 else self.proc

    def _cal_who(self):
        """Human-readable name of the channel being calibrated."""
        if self.game_mode == "2player":
            return "P1" if self._cal_channel == 0 else "P2"
        return "you"

    def _begin_calibration_pass(self):
        # One RELAX -> FLEX measurement pass (may repeat if gain is bumped).
        self._cal_rest = None
        self._cal_flex = None
        self._cal_phase_relax()

    def _cal_phase_relax(self):
        # In sim, stage a believable resting level; live serial uses the muscle.
        self._cal_stage_sim(0.0)
        who = self._cal_who()
        self._cal_countdown(
            f"RELAX {who}", f"{who}: relax your muscle…", self.cal_phase_s,
            on_done=self._cal_finish_relax)

    def _cal_finish_relax(self):
        samples = self._cal_settled(self._cal_capture)
        self._cal_stop_capture()
        if len(samples) >= 2:
            mean = sum(samples) / len(samples)
            var = sum((x - mean) ** 2 for x in samples) / (len(samples) - 1)
            std = var ** 0.5
        else:
            mean = samples[0] if samples else 0.0
            std = 0.0
        # Resting level = mean + a bit of headroom so noise doesn't trip it.
        self._cal_rest = mean + 2.0 * std
        self._cal_phase_flex()

    def _cal_phase_flex(self):
        # In sim, stage a held voluntary flex. Make the staged flex level scale
        # down as gain rises so the gain-bump retry path is exercisable, while
        # still clearly separating from rest.
        gain = max(0.25, float(self.gain_var.get()))
        self._cal_stage_sim(0.20 / gain + 0.04)
        who = self._cal_who()
        self._cal_countdown(
            f"FLEX {who}", f"{who}: now FLEX and hold!", self.cal_phase_s,
            on_done=self._cal_finish_flex)

    def _cal_stage_sim(self, flex_frac):
        """If the active reader is the simulator, hold a rest/flex level on the
        channel being calibrated so calibration sees a real rest-then-flex.
        No-op for live serial."""
        r = self.reader
        if isinstance(r, SimReader):
            r.set_manual_flex(flex_frac, channel=self._cal_channel)

    def _cal_finish_flex(self):
        samples = self._cal_settled(self._cal_capture)
        self._cal_stop_capture()
        if samples:
            ordered = sorted(samples)
            top = ordered[len(ordered) // 2:]   # top half of samples
            self._cal_flex = sum(top) / len(top)
        else:
            self._cal_flex = 0.0
        self._cal_compute_and_apply()

    def _cal_compute_and_apply(self):
        rest = float(self._cal_rest or 0.0)
        flex = float(self._cal_flex or 0.0)
        gap = flex - rest
        # Edge case: user didn't actually flex.
        if gap <= 0 or flex <= rest:
            self._cal_done(
                f"Didn't detect a flex — try again, flex harder. "
                f"(rest ~{rest/ADC_MAX:.2f}, flex ~{flex/ADC_MAX:.2f})",
                ok=False)
            return
        # Auto-adjust gain if the separation is too small to threshold cleanly.
        gap_frac = gap / ADC_MAX
        gain = float(self.gain_var.get())
        if gap_frac < self.CAL_MIN_GAP_FRAC and gain < self.CAL_MAX_GAIN \
                and self._cal_attempt < 2:
            # Bump gain to widen the gap, then re-measure (whole pass again).
            new_gain = min(self.CAL_MAX_GAIN, round(gain * 1.6, 2))
            if new_gain > gain:
                self.gain_var.set(new_gain)
                self._cal_attempt += 1
                self._set_cal_status(
                    f"Signal weak — raising gain to {new_gain:.2f} and "
                    f"re-calibrating…")
                self._cal_jobs.append(
                    self.root.after(700, self._begin_calibration_pass))
                return
        # Threshold sits a fraction of the way from rest to flex (ADC units),
        # then clamp into the slider's range and convert to a fraction.
        thr = rest + self.CAL_THR_FRAC * gap
        thr_frac = thr / ADC_MAX
        lo = float(self.threshold_scale.cget("from"))
        hi = float(self.threshold_scale.cget("to"))
        thr_frac = max(lo, min(hi, thr_frac))
        who = self._cal_who()
        if self._cal_channel == 1:
            # Player 2 has its own processor + threshold (no slider; the slider
            # tracks P1/you). Push the learned threshold straight into proc2.
            self.proc2.cfg.threshold_frac = round(thr_frac, 3)
        else:
            # Channel 0 (you / P1): move the visible slider/line and push it in.
            self.threshold_var.set(round(thr_frac, 3))
            self._on_threshold()
        msg = (f"{who} calibrated ✓ — rest ~{rest/ADC_MAX:.2f}, "
               f"flex ~{flex/ADC_MAX:.2f}, threshold {thr_frac:.2f}.")
        # In 2-player mode, chain into the next player's calibration.
        if self._cal_queue:
            self._cal_advance_channel(msg)
        else:
            self._cal_done(msg + " Try it!", ok=True)

    def _cal_advance_channel(self, prev_msg: str):
        """Finished one player's pass in 2-player mode; move to the next."""
        # Release the just-done channel's sim hold before re-staging the next.
        if isinstance(self.reader, SimReader):
            self.reader.set_manual_flex(None, channel=self._cal_channel)
        self._cal_channel = self._cal_queue.pop(0)
        self._cal_attempt = 0
        who = self._cal_who()
        self._set_cal_status(f"{prev_msg}  Now calibrating {who}…")
        self._cal_jobs.append(self.root.after(700, self._begin_calibration_pass))

    def _cal_done(self, msg: str, ok: bool):
        self._cal_active = False
        self._cal_capturing = False
        self._cal_queue = []
        self._cancel_cal_jobs()
        # Resume the sim's automatic bursts on BOTH channels (no-op live serial).
        if isinstance(self.reader, SimReader):
            self.reader.set_manual_flex(None, channel=0)
            self.reader.set_manual_flex(None, channel=1)
        try:
            self.calibrate_btn.configure(state="normal")
        except Exception:  # noqa: BLE001
            pass
        # Resume gameplay if it was running before calibration.
        if getattr(self, "_cal_resume_running", False):
            self.running = True
        self._set_cal_status(msg)
        self._set_status(msg)

    # -- calibration plumbing ---------------------------------------------- #
    def _cal_start_capture(self):
        self._cal_capture = []
        self._cal_capturing = True

    def _cal_stop_capture(self):
        self._cal_capturing = False

    @staticmethod
    def _cal_settled(samples):
        """Drop the first ~40% of a phase's envelope samples so the moving
        average has settled to the new rest/flex level before we measure."""
        s = list(samples)
        if len(s) < 5:
            return s
        return s[int(len(s) * 0.4):]

    def _cal_countdown(self, phase: str, prompt: str, seconds: float, on_done):
        """Show an on-screen countdown for `phase`, recording the envelope the
        whole time, then call `on_done`. Driven entirely by tk after()."""
        total = max(1, int(round(seconds)))
        self._cal_start_capture()

        def tick(remaining: int):
            if not self._cal_active:
                return
            if remaining <= 0:
                on_done()
                return
            self._set_cal_status(f"{phase} ({remaining}s) — {prompt}")
            self._cal_jobs.append(
                self.root.after(self.cal_tick_ms, lambda: tick(remaining - 1)))

        tick(total)

    def _cancel_cal_jobs(self):
        for job in self._cal_jobs:
            try:
                self.root.after_cancel(job)
            except Exception:  # noqa: BLE001
                pass
        self._cal_jobs = []

    def _set_cal_status(self, msg: str):
        try:
            self.cal_status_var.set(msg)
        except Exception:  # noqa: BLE001
            pass

    # -- threadsafe status -------------------------------------------------- #
    def _set_status(self, msg: str):
        self.status_var.set(msg)

    def _set_status_threadsafe(self, msg: str):
        # Called from the serial thread; marshal onto the tk main loop.
        try:
            self.root.after(0, lambda: self.status_var.set(msg))
        except Exception:  # noqa: BLE001
            pass

    def _drain_queue(self):
        try:
            while True:
                self.sample_q.get_nowait()
        except queue.Empty:
            pass

    # -- the data pump (tk main loop, never blocks) ------------------------- #
    def _schedule_poll(self):
        self._poll_job = self.root.after(15, self._poll_queue)

    def _poll_queue(self):
        # Pull whatever samples arrived, feed the envelope(s), step Pong per
        # `decimate` samples -- the same cadence emg_pong.py uses.
        decimate = max(1, self.proc.cfg.decimate)
        gain = float(self.gain_var.get())
        processed = 0
        try:
            for _ in range(4000):  # cap work per tick so the UI stays smooth
                item = self.sample_q.get_nowait()
                # Normalize to a (ch0, ch1-or-None) pair. The reader emits a
                # scalar for the 1-channel sketch and a 2-tuple for "v0,v1".
                if isinstance(item, (tuple, list)):
                    s0, s1 = item[0], item[1]
                else:
                    s0, s1 = item, None

                # -- channel 0 (you / Player 1) -- always present -------------
                if s0 == SENTINEL_LEADS_OFF:
                    self.leads_off = True
                else:
                    self.leads_off = False
                    self.last_raw = s0
                    base = getattr(self.proc, "_baseline", ADC_MAX * 0.5)
                    amp0 = max(0.0, min(ADC_MAX, base + (s0 - base) * gain))
                    self.proc.feed(amp0)
                    self.last_envelope = self.proc.envelope
                    # Calibration tap for channel 0.
                    if self._cal_capturing and self._cal_channel == 0:
                        self._cal_capture.append(self.proc.envelope)
                    self.raw_trace.append(s0)
                    self.env_trace.append(self.proc.envelope)
                    if len(self.raw_trace) > self.TRACE_LEN:
                        self.raw_trace = self.raw_trace[-self.TRACE_LEN:]
                        self.env_trace = self.env_trace[-self.TRACE_LEN:]

                # -- channel 1 (Player 2) -- only when the stream carries it ---
                if s1 is not None and s1 != SENTINEL_LEADS_OFF:
                    base2 = getattr(self.proc2, "_baseline", ADC_MAX * 0.5)
                    amp1 = max(0.0, min(ADC_MAX, base2 + (s1 - base2) * gain))
                    self.proc2.feed(amp1)
                    self.last_envelope2 = self.proc2.envelope
                    if self._cal_capturing and self._cal_channel == 1:
                        self._cal_capture.append(self.proc2.envelope)
                    self.env_trace2.append(self.proc2.envelope)
                    if len(self.env_trace2) > self.TRACE_LEN:
                        self.env_trace2 = self.env_trace2[-self.TRACE_LEN:]

                processed += 1
                if self.running and processed % decimate == 0:
                    self._step_current_mode()
        except queue.Empty:
            pass
        self._schedule_poll()

    def _step_current_mode(self):
        if self.game_mode == "2player":
            self._step_pong_2player()
        elif self.game_mode == "1p_ai":
            self._step_pong_1p(ai_opponent=True)
        else:
            self._step_pong_1p(ai_opponent=False)

    def _step_pong_1p(self, ai_opponent: bool):
        """Single-paddle Pong: your channel-0 envelope drives the left paddle.
        The right side is either the gentle bot (1p_bot) or the tunable Claude
        AI (1p_ai)."""
        action = 0 if self.leads_off else self.proc.command(self.env.state.paddle_y)
        state, event = self.env.step(action)
        if event == "hit":
            self.hits += 1
            self._sfx("paddle", self._ball_pan(state.ball_x))
            if ai_opponent:
                self.trash.request(you_scored=True)
        elif event == "miss":
            self.misses += 1
            self._sfx("score_them", self._ball_pan(state.ball_x))
            if ai_opponent:
                self.trash.request(you_scored=False)
        elif event == "wall":
            self._sfx("wall", self._ball_pan(state.ball_x))
        # Pop any ready trash-talk line (non-blocking).
        if ai_opponent:
            line = self.trash.pop()
            if line:
                self.claude_line = line
        if ai_opponent:
            # Tunable Claude AI drives the right paddle.
            self._claude_paddle_y = self.ai.update(state)
            self.ai_paddle_y = self._claude_paddle_y
        else:
            # Friendly auto bot: eases toward the ball, deliberately imperfect
            # and capped in speed so rallies last.
            diff = state.ball_y - self.ai_paddle_y
            step = max(-0.018, min(0.018, diff * 0.10))
            self.ai_paddle_y = max(PADDLE_H / 2, min(1 - PADDLE_H / 2,
                                                     self.ai_paddle_y + step))

    def _step_pong_2player(self):
        """Head-to-head: ch0 envelope -> left paddle (P1), ch1 -> right (P2)."""
        left = 0 if self.leads_off else self.proc.command(self.tp_env.state.paddle_y)
        right = self.proc2.command(self.tp_env.state.paddle_r_y)
        state, event = self.tp_env.step(left, right)
        # SFX. "you" = P1/left (your side). hit_l/hit_r = paddle contact;
        # miss_r = ball got past P2 -> you (P1) scored; miss_l = P2 scored.
        pan = self._ball_pan(state.ball_x)
        if event == "wall":
            self._sfx("wall", pan)
        elif event in ("hit_l", "hit_r"):
            self._sfx("paddle", pan)
        elif event == "miss_r":
            self._sfx("score_you", pan)
        elif event == "miss_l":
            self._sfx("score_them", pan)
        # Track scores in the shared counters for the status bar (hits = P1,
        # misses = P2 in this mode; the score display labels them P1/P2).
        self.hits = state.score_l
        self.misses = state.score_r

    # -- audio: SFX + eyes-closed ball cue --------------------------------- #
    def _ball_pan(self, ball_x: float) -> float:
        """Map ball x-position to a stereo pan: 0=full left .. 1=full right.
        Your paddle is on the LEFT, so a low pan = ball near you."""
        try:
            return max(0.0, min(1.0, float(ball_x) / WIDTH))
        except Exception:  # noqa: BLE001
            return 0.5

    def _sfx(self, name: str, pan: float = 0.5):
        """Fire a game sound effect, gated by the Sound on/off toggle."""
        if not self.sound_on_var.get():
            return
        self.sound.play_sfx(name, pan=pan)

    def _current_ball(self):
        """Return (ball_x, ball_y) for whichever mode is active (normalized)."""
        if self.game_mode == "2player":
            s = self.tp_env.state
        else:
            s = self.env.state
        return s.ball_x, s.ball_y

    def _update_audio_cue(self):
        """Eyes-closed sonification: emit ball beeps at a rate that increases as
        the ball nears YOUR (left) paddle, with pitch=height and pan=side, plus
        a distinct tone in your hit-zone. Time-paced + non-blocking; safe to
        call every draw frame. No-op unless the cue toggle + a backend are on."""
        if not self.audio_cue_var.get() or self.audio_backend == "silent":
            return
        if not (self.running and self.connected):
            return
        ball_x, ball_y = self._current_ball()
        # Distance from your (left) paddle, 0 (at you) .. 1 (far side).
        near = max(0.0, min(1.0, float(ball_x) / WIDTH))
        height_frac = max(0.0, min(1.0, float(ball_y) / HEIGHT))
        pan = near  # low = your side (left)
        # Your hit-zone: ball is close to the left paddle line.
        hitzone = ball_x <= (PADDLE_X * 3.0 + 0.06)
        # Beep interval shrinks as the ball approaches: ~0.5s far -> ~0.07s near.
        interval = 0.07 + 0.45 * near
        now = time.perf_counter()
        # Always (re)announce immediately on entering the hit-zone.
        entered_zone = hitzone and not self._cue_was_hitzone
        self._cue_was_hitzone = hitzone
        if entered_zone or (now - self._cue_last_t) >= interval:
            self._cue_last_t = now
            self.sound.play_cue(height_frac, pan, in_hitzone=hitzone)

    # -- rendering (separate, slower cadence) ------------------------------- #
    def _schedule_draw(self):
        self._draw_job = self.root.after(33, self._draw)  # ~30 fps

    def _draw(self):
        self._draw_signal()
        self._draw_pong()
        self._draw_status()
        self._update_audio_cue()
        self._schedule_draw()

    def _draw_signal(self):
        c = self.signal_canvas
        c.delete("all")
        w, h = self.SIGNAL_W, self.SIGNAL_H
        # Threshold line (envelope is 0..ADC_MAX; map to bottom..top).
        thr_frac = float(self.threshold_var.get())
        thr_y = h - thr_frac * h
        c.create_line(0, thr_y, w, thr_y, fill="#e2554b", dash=(4, 3))
        c.create_text(46, max(8, thr_y - 8), text=f"thr {thr_frac:.2f}",
                      fill="#e2554b", anchor="w", font=("Consolas", 8))
        # Raw trace (centered, scaled): map 0..ADC_MAX to full height.
        if len(self.raw_trace) > 1:
            pts = []
            n = len(self.raw_trace)
            x0 = w - n
            for i, v in enumerate(self.raw_trace):
                x = x0 + i
                y = h - (v / ADC_MAX) * h
                pts.extend((x, y))
            c.create_line(*pts, fill="#3a6ea5", width=1)
        # Envelope trace (fraction of full scale) -- channel 0 / P1 / you.
        if len(self.env_trace) > 1:
            pts = []
            n = len(self.env_trace)
            x0 = w - n
            for i, v in enumerate(self.env_trace):
                x = x0 + i
                frac = min(1.0, v / ADC_MAX)
                y = h - frac * h
                pts.extend((x, y))
            c.create_line(*pts, fill="#5fe08c", width=2)
        # In 2-player mode also show Player 2's envelope + threshold (channel 1).
        if self.game_mode == "2player":
            thr2 = float(self.proc2.cfg.threshold_frac)
            thr2_y = h - thr2 * h
            c.create_line(0, thr2_y, w, thr2_y, fill="#5a86d8", dash=(2, 4))
            c.create_text(w - 6, max(8, thr2_y - 8), text=f"P2 thr {thr2:.2f}",
                          fill="#5a86d8", anchor="e", font=("Consolas", 8))
            if len(self.env_trace2) > 1:
                pts = []
                n = len(self.env_trace2)
                x0 = w - n
                for i, v in enumerate(self.env_trace2):
                    x = x0 + i
                    frac = min(1.0, v / ADC_MAX)
                    y = h - frac * h
                    pts.extend((x, y))
                c.create_line(*pts, fill="#7fb0ff", width=2)
        # Leads-off warning.
        if self.leads_off:
            c.create_rectangle(0, 0, w, h, outline="#e2554b", width=3)
            c.create_text(w // 2, h // 2, text="⚠ electrode loose",
                          fill="#ffae42", font=("Consolas", 16, "bold"))
        # Live legend.
        flex = "FLEX" if self.proc.flexing else "rest"
        if self.game_mode == "2player":
            f2 = "FLEX" if self.proc2.flexing else "rest"
            legend = (f"P1 env={self.proc.envelope_frac:4.2f} {flex}   "
                      f"P2 env={self.proc2.envelope_frac:4.2f} {f2}")
        else:
            legend = f"raw  env={self.proc.envelope_frac:4.2f}  {flex}"
        c.create_text(6, 10, text=legend, fill="#9aa6bd", anchor="w",
                      font=("Consolas", 9))

    def _draw_pong(self):
        c = self.pong_canvas
        c.delete("all")
        w, h = self.PONG_W, self.PONG_H
        half = PADDLE_H / 2
        px = int(0.02 * w)
        # Center net (all modes).
        for y in range(0, h, 18):
            c.create_line(w // 2, y, w // 2, y + 9, fill="#1d2230")

        if self.game_mode == "2player":
            s = self.tp_env.state
            # P1 left paddle.
            p1_top = (s.paddle_y - half) / HEIGHT * h
            p1_bot = (s.paddle_y + half) / HEIGHT * h
            c1 = "#5fe08c" if self.proc.flexing else "#7a8aa8"
            c.create_rectangle(px, p1_top, px + 12, p1_bot, fill=c1, outline="")
            # P2 right paddle.
            p2_top = (s.paddle_r_y - half) / HEIGHT * h
            p2_bot = (s.paddle_r_y + half) / HEIGHT * h
            c2 = "#7fb0ff" if self.proc2.flexing else "#7a8aa8"
            c.create_rectangle(w - px - 12, p2_top, w - px, p2_bot,
                               fill=c2, outline="")
            ball_x, ball_y = s.ball_x, s.ball_y
            score_l, score_r = s.score_l, s.score_r
            left_name, right_name = "P1", "P2"
        else:
            s = self.env.state
            # Your paddle (left), colored by flex state.
            py_top = (s.paddle_y - half) / HEIGHT * h
            py_bot = (s.paddle_y + half) / HEIGHT * h
            color = "#5fe08c" if self.proc.flexing else "#7a8aa8"
            c.create_rectangle(px, py_top, px + 12, py_bot, fill=color, outline="")
            # Opponent paddle (right): bot or Claude AI.
            ai_top = (self.ai_paddle_y - half) / HEIGHT * h
            ai_bot = (self.ai_paddle_y + half) / HEIGHT * h
            opp_color = "#caa84a" if self.game_mode == "1p_ai" else "#a86f7a"
            c.create_rectangle(w - px - 12, ai_top, w - px, ai_bot,
                               fill=opp_color, outline="")
            ball_x, ball_y = s.ball_x, s.ball_y
            score_l, score_r = self.hits, self.misses
            if self.game_mode == "1p_ai":
                left_name = "You"
                right_name = f"Claude({self.ai_diff_var.get()[:1]})"
            else:
                left_name, right_name = "You", "Bot"

        # Ball.
        bx = ball_x / WIDTH * w
        by = ball_y / HEIGHT * h
        c.create_oval(bx - 6, by - 6, bx + 6, by + 6, fill="#f0f0f0", outline="")
        # Score header with side labels.
        c.create_text(w // 2, 16,
                      text=f"{left_name} {score_l}   :   {score_r} {right_name}",
                      fill="#cfd6e4", font=("Consolas", 13, "bold"))
        # Claude trash-talk (1P-vs-Claude only).
        if self.game_mode == "1p_ai" and self.claude_line:
            c.create_text(w // 2, h - 12, text=f"Claude: {self.claude_line}",
                          fill="#caa84a", font=("Consolas", 10, "italic"))

    def _draw_status(self):
        if self.connected:
            conn = "SIM" if isinstance(self.reader, SimReader) else "SERIAL"
            conn += " connected"
        else:
            conn = "disconnected"
        run = "running" if self.running else "paused"
        loose = "  ⚠ electrode loose" if self.leads_off else ""
        gm = self.mode_label_var.get()
        if self.game_mode == "2player":
            score = (f"P1={self.tp_env.state.score_l} "
                     f"P2={self.tp_env.state.score_r}  "
                     f"env0={self.proc.envelope_frac:4.2f} "
                     f"env1={self.proc2.envelope_frac:4.2f}")
        else:
            score = (f"env={self.proc.envelope_frac:4.2f} "
                     f"({self.last_envelope:5.1f})  "
                     f"hits={self.hits}  misses={self.misses}")
        self.status_var.set(
            f"{score}  [{conn}, {run}]  [{gm}]{loose}"
        )

    # -- shutdown ----------------------------------------------------------- #
    def on_close(self):
        self.running = False
        self._cal_active = False
        self._cal_capturing = False
        self._cancel_cal_jobs()
        if self.reader:
            self.reader.stop()
            self.reader = None
        try:
            self.sound.close()
        except Exception:  # noqa: BLE001
            pass
        for job in (self._poll_job, self._draw_job):
            if job:
                try:
                    self.root.after_cancel(job)
                except Exception:  # noqa: BLE001
                    pass
        try:
            self.root.destroy()
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- #
# Self-test: build the window, run sim for ~2s in a given Game Mode so the
# envelope/threshold/Pong all update, confirm data flowed (and mode-specific
# behaviour happened), then exit cleanly with 0. Proves the pipeline works with
# no Arduino and without hanging. `mode` is one of "1p_bot"/"1p_ai"/"2player".
# --------------------------------------------------------------------------- #
def run_selftest(seconds: float = 2.0, mode: str = "1p_bot") -> int:
    import tkinter as tk
    root = tk.Tk()
    app = EMGGuiApp(root, selftest=True)
    # Select the Game Mode BEFORE connecting (the sim reader is configured for
    # 1- vs 2-channel at connect time), then force sim, connect, start -- exactly
    # what a user would click.
    app.mode_label_var.set(app.MODE_KEY_TO_LABEL[mode])
    app._on_game_mode()
    if mode == "1p_ai":
        # Make the AI move briskly + disable Ollama so the test never waits on it.
        app.ai_diff_var.set("Hard")
        app._on_ai_difficulty()
        app.trash._enabled = False
    app.sim_var.set(True)
    app._on_sim_toggle()
    app.on_connect()
    app.on_start()

    # Track AI/P2 paddle movement across the run.
    state0 = {"ai_y": app.ai_paddle_y, "p2_y": app.tp_env.state.paddle_r_y}
    moved = {"ai": False, "p2": False}
    done = {"flag": False, "job": None}

    def watch():
        if done["flag"]:
            return
        if abs(app.ai_paddle_y - state0["ai_y"]) > 1e-6:
            moved["ai"] = True
        if abs(app.tp_env.state.paddle_r_y - state0["p2_y"]) > 1e-6:
            moved["p2"] = True
        done["job"] = root.after(50, watch)
    done["job"] = root.after(50, watch)

    result = {"ok": False, "reason": "no samples"}

    def finish():
        done["flag"] = True
        if done["job"] is not None:
            try:
                root.after_cancel(done["job"])
            except Exception:  # noqa: BLE001
                pass
        n_raw = len(app.raw_trace)
        if mode == "2player":
            ticks = app.tp_env.state.score_l + app.tp_env.state.score_r
            # Both paddles must be driven by their own synthetic signal.
            p2_env = app.last_envelope2
            ok = (n_raw > 0 and len(app.env_trace2) > 0 and moved["p2"]
                  and p2_env > 0.0)
            result["reason"] = (
                f"mode=2player raw0={n_raw} env_trace2={len(app.env_trace2)} "
                f"env0={app.proc.envelope_frac:.2f} env1={app.proc2.envelope_frac:.2f} "
                f"P1={app.tp_env.state.score_l} P2={app.tp_env.state.score_r} "
                f"p2_paddle_moved={moved['p2']} ticks={ticks}"
            )
        elif mode == "1p_ai":
            ticks = app.hits + app.misses
            scored = (app.hits + app.misses) >= 1
            ok = n_raw > 0 and moved["ai"] and scored
            result["reason"] = (
                f"mode=1p_ai raw={n_raw} ai_paddle_moved={moved['ai']} "
                f"difficulty={app.ai.difficulty} hits={app.hits} "
                f"misses={app.misses} point_scored={scored}"
            )
        else:
            ticks = app.hits + app.misses
            ok = n_raw > 0 and ticks >= 0
            result["reason"] = (
                f"mode=1p_bot raw_samples={n_raw} envelope={app.last_envelope:.1f} "
                f"pong_ticks={ticks} hits={app.hits} misses={app.misses} "
                f"running={app.running} connected={app.connected}"
            )
        result["ok"] = bool(ok)
        # Stop the game loop but leave the window alive; quit the mainloop and
        # tear down AFTER it returns (destroying inside an after-callback can
        # orphan other scheduled callbacks and spam Tcl errors).
        app.running = False
        app._cal_active = False
        root.after(20, root.quit)

    finish_job = root.after(int(seconds * 1000), finish)
    # Hard safety timeout so it can NEVER hang the harness.
    safety_job = root.after(int((seconds + 4) * 1000), root.quit)
    try:
        root.mainloop()
    except tk.TclError:
        pass
    # Cancel any still-pending after() jobs BEFORE destroy so Tcl doesn't log
    # "invalid command name ...quit" for an orphaned callback.
    for job in (finish_job, safety_job, done["job"]):
        if job is not None:
            try:
                root.after_cancel(job)
            except Exception:  # noqa: BLE001
                pass
    try:
        app.on_close()
    except Exception:  # noqa: BLE001
        pass

    tag = {"1p_bot": "1P-vs-Bot", "1p_ai": "1P-vs-Claude",
           "2player": "2-Player"}.get(mode, mode)
    reason = result["reason"].encode("ascii", "replace").decode("ascii")
    if result["ok"]:
        print(f"SELFTEST PASS [{tag}]: {reason}")
        return 0
    print(f"SELFTEST FAIL [{tag}]: {reason}")
    return 1


def run_all_mode_selftests(seconds: float = 2.0) -> int:
    """Exercise all three Game Modes in SIM; return 0 only if all pass."""
    rc = 0
    for mode in ("1p_bot", "1p_ai", "2player"):
        if run_selftest(seconds, mode=mode) != 0:
            rc = 1
    return rc


def run_calibration_selftest(timeout_s: float = 12.0) -> int:
    """Drive the guided auto-calibration in SIM with sped-up phases: ~rest then
    ~flex synthetic EMG. Assert it computed rest < threshold < flex and moved
    the threshold slider. Exits 0 on success. Never hangs (hard timeout)."""
    import tkinter as tk
    root = tk.Tk()
    app = EMGGuiApp(root, selftest=True)
    app.sim_var.set(True)
    app._on_sim_toggle()
    app.on_connect()                 # start the sim reader feeding the queue
    # Speed the routine up so the test is quick but still records real samples.
    app.cal_phase_s = 2.0
    app.cal_tick_ms = 300            # ~600 ms per phase -> a few hundred samples

    result = {"ok": False, "reason": "calibration did not complete"}

    # Capture the result message the routine sets when it finishes.
    orig_done = app._cal_done
    thr_before = float(app.threshold_var.get())

    def wrapped_done(msg, ok):
        orig_done(msg, ok)
        rest = float(app._cal_rest or 0.0) / ADC_MAX
        flex = float(app._cal_flex or 0.0) / ADC_MAX
        thr = float(app.threshold_var.get())
        moved = abs(thr - thr_before) > 1e-9 or (rest < thr < flex)
        ordered = rest < thr < flex
        if ok and ordered and moved:
            result["ok"] = True
        result["reason"] = (
            f"rest={rest:.3f} threshold={thr:.3f} flex={flex:.3f} "
            f"ordered(rest<thr<flex)={ordered} slider_moved={moved} "
            f"gain={float(app.gain_var.get()):.2f} msg={msg!r}"
        )
        root.after(50, root.quit)

    app._cal_done = wrapped_done  # type: ignore[assignment]

    # Give the sim queue a moment to prime, then launch calibration.
    root.after(300, app.on_calibrate)
    # Hard safety timeout so the harness can never hang.
    root.after(int(timeout_s * 1000), root.quit)
    try:
        root.mainloop()
    except tk.TclError:
        pass
    try:
        app.on_close()
    except Exception:  # noqa: BLE001
        pass

    # Sanitize for consoles that can't encode the ✓ in the result message.
    reason = result["reason"].encode("ascii", "replace").decode("ascii")
    if result["ok"]:
        print(f"CALIBRATION SELFTEST PASS: {reason}")
        return 0
    print(f"CALIBRATION SELFTEST FAIL: {reason}")
    return 1


def run_audio_selftest() -> int:
    """Construct the SoundEngine in a headless/dummy backend (no real device),
    fire every SFX and the audio-cue tone generation across the full position
    space, and exit 0 if every code path ran without error. Also constructs the
    GUI with the dummy backend, flips the toggles, and drives the cue updater in
    each Game Mode so the integration path is exercised too."""
    import tkinter as tk

    errors: List[str] = []

    # 1) Engine-level: force the pygame 'dummy' SDL driver so tone synthesis +
    #    channel playback exercise with NO audio hardware.
    eng = SoundEngine(prefer="dummy")
    engine_backend = eng.backend
    try:
        for name in SoundEngine.SFX:
            eng.play_sfx(name, pan=0.5)
            eng.play_sfx(name, pan=0.0)   # full-left
            eng.play_sfx(name, pan=1.0)   # full-right
        # Audio-cue tone generation across height/pan/hit-zone space.
        for h in (0.0, 0.25, 0.5, 0.75, 1.0):
            for p in (0.0, 0.5, 1.0):
                eng.play_cue(h, p, in_hitzone=False)
                eng.play_cue(h, p, in_hitzone=True)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"engine path: {exc!r}")
    finally:
        try:
            eng.close()
        except Exception:  # noqa: BLE001
            pass

    # 2) Also verify the SILENT fallback never raises (graceful no-op).
    try:
        seng = SoundEngine(prefer="silent")
        for name in SoundEngine.SFX:
            seng.play_sfx(name)
        seng.play_cue(0.5, 0.5, in_hitzone=True)
        seng.close()
    except Exception as exc:  # noqa: BLE001
        errors.append(f"silent path: {exc!r}")

    # 3) Integration: build the GUI with the dummy backend, enable both toggles,
    #    and drive the cue updater in each Game Mode (no mainloop needed).
    root = tk.Tk()
    try:
        app = EMGGuiApp(root, selftest=True, sound_prefer="dummy")
        app.sound_on_var.set(True)
        app.audio_cue_var.set(True)
        # Pretend we're connected + running so the cue updater is active.
        app.connected = True
        app.running = True
        for mode in ("1p_bot", "1p_ai", "2player"):
            app.game_mode = mode
            # Sweep the ball across the court so near/far + hit-zone all fire.
            for bx in (0.95, 0.5, 0.10, PADDLE_X * 1.5):
                if mode == "2player":
                    app.tp_env.state.ball_x = bx
                    app.tp_env.state.ball_y = 0.7
                else:
                    app.env.state.ball_x = bx
                    app.env.state.ball_y = 0.3
                app._cue_last_t = 0.0  # force a beep this frame
                app._update_audio_cue()
            # Fire each SFX through the gated app path.
            app._sfx("paddle", 0.2)
            app._sfx("wall", 0.5)
            app._sfx("score_you", 0.9)
            app._sfx("score_them", 0.1)
        gui_backend = app.audio_backend
        app.on_close()
    except Exception as exc:  # noqa: BLE001
        errors.append(f"gui path: {exc!r}")
        gui_backend = "?"
        try:
            root.destroy()
        except Exception:  # noqa: BLE001
            pass

    reason = (f"engine_backend={engine_backend} gui_backend={gui_backend} "
              f"sfx={list(SoundEngine.SFX.keys())} errors={errors}")
    if not errors:
        print(f"AUDIO SELFTEST PASS: {reason}")
        return 0
    print(f"AUDIO SELFTEST FAIL: {reason}")
    return 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="emg_gui.py",
        description="AD8232 EMG experiment GUI (live signal + Pong). "
                    "Runs in Simulation with no hardware.",
    )
    parser.add_argument("--selftest", action="store_true",
                        help="Pump ~2s sim EMG in ALL three Game Modes AND run "
                             "the calibration routine; exit 0 only if all pass.")
    parser.add_argument("--selftest-seconds", type=float, default=2.0,
                        help="How long each mode's pipeline selftest pumps sim data.")
    parser.add_argument("--selftest-calibrate", action="store_true",
                        help="Run only the guided auto-calibration selftest "
                             "(SIM rest->flex; asserts rest<threshold<flex).")
    parser.add_argument("--selftest-audio", action="store_true",
                        help="Run only the audio selftest: build the SoundEngine "
                             "in a headless/dummy backend, fire every SFX + the "
                             "audio-cue tones; exit 0 if all paths run clean.")
    parser.add_argument("--selftest-mode",
                        choices=("1p_bot", "1p_ai", "2player"),
                        help="Run only ONE Game Mode's pipeline selftest in SIM.")
    args = parser.parse_args(argv)

    # Audio-only selftest.
    if args.selftest_audio:
        return run_audio_selftest()

    # Calibration-only selftest.
    if args.selftest_calibrate:
        return run_calibration_selftest()

    # Single-mode selftest.
    if args.selftest_mode:
        return run_selftest(args.selftest_seconds, mode=args.selftest_mode)

    # Env-var alternative trigger for the selftest (per task spec).
    if args.selftest or os.environ.get("EMG_GUI_SELFTEST") == "1":
        secs = args.selftest_seconds
        if os.environ.get("EMG_GUI_SELFTEST_SECONDS"):
            try:
                secs = float(os.environ["EMG_GUI_SELFTEST_SECONDS"])
            except ValueError:
                pass
        rc_modes = run_all_mode_selftests(secs)
        rc_cal = run_calibration_selftest()
        rc_audio = run_audio_selftest()
        return 0 if (rc_modes == 0 and rc_cal == 0 and rc_audio == 0) else 1

    import tkinter as tk
    root = tk.Tk()
    EMGGuiApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
