# bioloop_pong — the human-scale, non-invasive DishBrain

> לזכרה של עלמה ז״ל — [iddoperez.ai](https://iddoperez.ai)

A closed-loop sensorimotor biofeedback trainer: your **EMG drives the paddle**, each **game event feeds a gentle signal back into your body**, and an **AI coach adapts the loop** over a session. It is the first real application of the full-duplex biofeedback trainer spec'd in [`D:\CLAUDE\biocircuit\`](file:///D:/CLAUDE/biocircuit/) — built by extending the existing MusclePong stack rather than reinventing it.

**Module:** [`bioloop_pong.py`](file:///D:/CLAUDE/fungal-brain-beehive/emg-pong/bioloop_pong.py) · **Honest framing:** maker / research-play, **NOT a medical device**, sim-first, hardware-gated, gentle only.

---

## The idea: DishBrain, scaled up and turned non-invasive

**DishBrain** (Cortical Labs, *Neuron* 2022 — Kagan et al., "In vitro neurons learn and exhibit sentience when embodied in a simulated game-world") put ~800k cultured cortical neurons on a multi-electrode array, let their activity move a Pong paddle, and **closed the loop by feeding the game state back as structured electrical stimulation**: a *predictable* stimulus when the paddle hit the ball, *unpredictable* noise when it missed. Under the free-energy / active-inference reading, the culture learned to keep the ball in play because doing so **minimized surprise** in its sensory input. The loop — neurons → paddle → game event → structured feedback → neurons — is the whole result.

`bioloop_pong` is **the same closed loop, scaled to a whole intact human and made non-invasive in BOTH directions**:

```
   YOUR EMG  ->  paddle  ->  game EVENT  ->  gentle FEEDBACK back into you
       ^                                                |
       +------------------- you adapt -------------------+
```

| | DishBrain (2022) | bioloop_pong (here) |
|---|---|---|
| Substrate | ~800k cultured neurons | a whole, intact human |
| Sense (IN) | MEA records spikes | **surface EMG** (skin electrodes, motor-unit envelope) |
| Actuate (OUT) | structured stim on the MEA | **gentle feedback**: PEMF tap / audio / sim — *never* invasive |
| HIT signal | predictable stimulus | brief **reward** cue (calm ~10 Hz tap) |
| MISS signal | unpredictable noise | distinct **gentle** try-again cue (slow ~3 Hz) — kept gentle, never a punishment |
| Anticipation | — | **approach ramp**: a cue that grows as the ball nears the paddle |
| Adaptation | the cells (free-energy minimization) | **the player** (the body learns via the closed loop) + an **AI coach** that adapts difficulty & the feedback map |

It is *not* a claim to reproduce DishBrain's cellular learning. It is the **architecture** — a structured-feedback closed loop around a living controller — re-instantiated at human scale, non-invasively, where the "learning" lives in the player's own sensorimotor adaptation and the AI's session-level adaptation.

---

## How it maps onto the existing stack

Nothing here is reinvented; `bioloop_pong.py` is glue + a feedback channel + a coach on top of code that already works:

- **EMG → paddle (IN):** imported wholesale from [`emg_pong.py`](file:///D:/CLAUDE/fungal-brain-beehive/emg-pong/emg_pong.py) — `SimEMGSource` / `SerialEMGSource`, `EMGProcessor` (rectify → moving-average envelope → hysteresis threshold → paddle command), and `PongEnv` (the `step(action) -> (state, event)` contract). The signal chain that already drives MusclePong is untouched.
- **Audio feedback:** reuses `SoundEngine` from [`emg_gui.py`](file:///D:/CLAUDE/fungal-brain-beehive/emg-pong/emg_gui.py) (pygame.mixer → winsound → silent autodetect) so feedback can be *felt as sound* with no new dependency.
- **AI / active-learning:** the coach is the session-level cousin of [`living_loop.py`](file:///D:/CLAUDE/biocircuit/living_loop/living_loop.py)'s active-learning frequency controller — instead of a UCB bandit picking a stim frequency to maximize reservoir richness, the coach watches the rolling hit-rate and nudges difficulty + the feedback map toward an engaged ~60–70% sweet spot. Same "probe → measure response → adapt" spirit; here the *body in the loop* is the thing being learned.
- **PEMF actuator:** maps cues to the serial protocol of [`pemf_driver.ino`](file:///D:/CLAUDE/fungal-brain-beehive/pemf/pemf_driver.ino) (`F<hz>` / `D<pct>` / `ON` / `OFF`).

This is the **full-duplex biofeedback trainer** of [`SYSTEM-DESIGN.md`](file:///D:/CLAUDE/biocircuit/SYSTEM-DESIGN.md) made concrete: *sense-first* (EMG read continuously), *actuate-gated* (feedback only via the gentlest available channel), with the AI as a **coach, not a safety component**.

---

## The feedback channel (the configurable part)

A `FeedbackMapping` turns a Pong event into a backend-agnostic `FeedbackCue(kind, intensity 0..1, duration_ms, freq_hz)`. The mapping is plain data, so it is trivially reconfigurable and AI-adaptable:

| Game event | Cue | Default | Rationale |
|---|---|---|---|
| **HIT** | `reward` | I=0.6, 120 ms, ~10 Hz | predictable, calm "good" — DishBrain's predictable stimulus |
| **MISS** | `miss` | I=0.35, 200 ms, ~3 Hz | distinct, slow, *gentle* "try again" — the surprise signal, deliberately soft |
| **ball approaching** | `approach` | ramps to I≤0.45, ~6 Hz | anticipatory "get ready" as the ball nears the paddle |

Backends translate a cue into whatever they can emit; each clamps to gentle and degrades to a no-op rather than crashing:

- **`sim`** (default, zero risk) — logs + accumulates every cue; proves the loop with no hardware, no audio device.
- **`audio`** — sonifies via `SoundEngine`.
- **`pemf`** — composes `pemf_driver.ino` serial commands (intensity → *duty cycle*, never higher current; freq/duty clamped to the firmware's accepted ranges). **Dry-run by default** — commands are composed and logged, the port is opened **only** with `--pemf-arm` *and* a real `--pemf-port`.
- **`estim`** — **refused.** Prints the gentle-safe envelope and falls back to `sim`. Real e-stim is never armed in this build.

---

## Safety gating (read before any hardware)

Per [`GENTLE-SAFE-ESTIM-SPEC.md`](file:///D:/CLAUDE/biocircuit/GENTLE-SAFE-ESTIM-SPEC.md) and [`SYSTEM-DESIGN.md`](file:///D:/CLAUDE/biocircuit/SYSTEM-DESIGN.md) §2.6:

- **Runs in SIMULATION by default — zero risk.** No hardware needed to play and to prove the loop closes.
- **PEMF is the recommended first actuator** because it is **magnetic and NON-galvanic — no current crosses the skin at all**, just a felt magnetic tap. It is a separate, lower-risk track from e-stim (note in SYSTEM-DESIGN §"Phase 3"). Still opt-in, still dry-run unless explicitly armed; intensity maps to *duty cycle*, and the firmware itself has a precise-Hz square wave with a mandatory flyback diode in the wiring spec.
- **e-stim feedback is the GATED UPGRADE, not enabled here.** Only ever permissible inside the full envelope: sub-perceptual µA–≤1 mA (hardware ceiling ≤1.5 mA), battery-isolated / never mains, charge-balanced biphasic + blocking cap, ear (taVNS/CES) / peripheral points only, **never a path across the heart**, hardware constant-current cap, physical kill-switch, firmware watchdog, contraindications honored, sense-first / stim-gated, start sub-threshold. This build **documents and simulates** that path; it does not arm it.
- **The AI is a coach, not a safety component.** Every value an LLM proposes is **clamped to a hard-coded gentle envelope** before use; an out-of-range or garbage suggestion is clamped (verified in `--selftest`), per CLAUDE.md hard line 4 (a model's output is untrusted data, not an instruction). The host link / model can only ever request a *gentler or modestly harder* setting inside fixed bounds.

---

## Run it

```bash
python bioloop_pong.py --selftest                 # headless closed loop + asserts; exit 0 on pass
python bioloop_pong.py --sim                       # run the loop, logging feedback (zero risk)
python bioloop_pong.py --sim --ascii               # watchable ASCII court showing the feedback channel
python bioloop_pong.py --sim --audio               # also FEEL the feedback as sound
python bioloop_pong.py --sim --ai                  # AI coach (local Ollama if up, else heuristic)
python bioloop_pong.py --sim --ai --ai-backend heuristic   # deterministic coach, no deps
python bioloop_pong.py --feedback pemf --pemf-port COM5     # PEMF DRY-RUN (composes+logs commands; port NOT opened)
python bioloop_pong.py --feedback pemf --pemf-port COM5 --pemf-arm   # ARM real PEMF coil (opt-in)
python bioloop_pong.py --serial COM5 --sim=false   # real EMG sensor driving the paddle
```

### What's runnable now vs. hardware-gated

| Capability | Status |
|---|---|
| EMG (sim) → paddle → event → feedback closed loop | **runnable now**, zero hardware |
| Feedback as log / visual (ASCII) / audio | **runnable now** |
| AI coach — heuristic | **runnable now** |
| AI coach — local Ollama LLM (clamped) | **runnable now** if Ollama is up (verified live with `llama3.2`); graceful fallback to heuristic otherwise |
| `--selftest` (exit 0) | **passing now** |
| Real EMG sensor (`--serial`) | needs an EMG board (MyoWare / AD8232 / SpikerShield) — the source already exists in `emg_pong.py` |
| **PEMF coil output** | **gated**: dry-run is runnable now; real output needs the coil + MOSFET rig from `pemf_driver.ino` and `--pemf-arm` |
| **e-stim output** | **not in this build** — gated behind the full §2.6 build checklist; documented + simulated only |

`--selftest` asserts: the event→cue mapping is correct and gentle (intensities in [0,1], reward ≠ miss); the closed loop runs the requested ticks and actually emits feedback (loop closes); the AI coach adapts without leaving [0,1]; the PEMF dry-run composes a valid `F…/D…/ON … OFF` sequence inside firmware ranges and never opens a port; e-stim is gated to sim; and an out-of-range LLM suggestion is clamped rather than obeyed.

---

*Sim-first, hardware-gated, gentle only. The DishBrain analogy is research/play, not a claim of cellular learning in a human. This is not a medical device and not treatment or diagnosis — it complements clinicians, never replaces them.*
