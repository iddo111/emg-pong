# EMG Pong — play Pong with your own living nervous system (100% non-invasive)

This is the realistic, **safe, do-it-this-week** version of "I want my own neurons
to play Pong." No biopsy, no needles, no implant, no surgery. You put **gel
electrodes on your skin**, flex a muscle, and the electrical activity of *your own
motor neurons* — the cells in your spinal cord and the nerves running to your
muscle — moves the paddle.

That is not a metaphor. Surface electromyography (sEMG) records the summed action
potentials of motor units: a motor neuron fires, its muscle fibers depolarize, and
that voltage shows up on the skin a few millivolts strong. We amplify it, turn it
into an envelope, threshold it, and steer Pong. **Your living nervous system is in
the loop, controlling the game, sensed entirely from the surface of your skin.**

> **Who is actually learning here? (read this — it matters.)**
> The electrode reads your **muscle** fibers, but they only fire because a **motor
> neuron** commanded them, so the signal is a faithful readout of your motor neurons.
> However, the thing that *learns/adapts* as you practice is **your brain** — motor
> cortex, cerebellum and spinal circuits acquiring the new "flex‑this‑much → paddle‑
> moves" mapping. That's **motor learning / biofeedback**. The muscle just contracts;
> it doesn't "learn the game," and your neurons are **not** rewiring in isolation.
> This is fundamentally different from DishBrain, where the **cultured neurons
> themselves** are the learner. Here: **you** are the learner; the rig is a readout +
> a game. It is "your nervous system playing Pong" in the *embodied* sense — real and
> safe — but NOT the isolated‑neuron plasticity that only a dish gives you.

> **Not medical advice.** This is a maker / biofeedback project, not a medical
> device, and not treatment, diagnosis, or therapy for peripheral neuropathy or
> anything else. For the neuropathy itself, see a qualified clinician. The
> foot/calf placement below is offered only as optional biofeedback exploration —
> a way to *see* a signal, not to treat anything.

---

## 1. The principle

```
your intent ─▶ motor neuron fires ─▶ muscle fibers depolarize ─▶ tiny voltage on skin
                                                                        │
                          gel surface electrode  ◀────────────────────-┘
                                    │
                          amplifier + filter (the sensor board)
                                    │
                          ADC on an Arduino  ──serial──▶  PC
                                    │
                rectify ▶ moving-average envelope ▶ threshold
                                    │
                         FLEX = paddle up   /   RELAX = paddle down
                                    │
                                  PONG
```

The whole point: the control signal *originates in your neurons*. The electrode is
just listening at the skin. Relax and the paddle drifts; contract and your
motor-unit recruitment drives it. With a little practice you are playing Pong with
deliberate neural control — closed-loop biofeedback on your own efferent nervous
system.

---

## 2. Bill of materials — ranked by ease

Prices are typical 2024–2026 USD street prices; check current listings. Every
option here is **skin-surface only and reusable**.

### Option A — easiest, plug-and-play: Backyard Brains Muscle SpikerShield / SpikerBox  (~$150)
The education-grade, designed-for-this kit. It's a pre-built, battery-isolated EMG
amplifier that mounts on an Arduino (SpikerShield) or runs standalone (SpikerBox).
Reads cleanly, has worked examples, and is explicitly built to be put on human skin
safely.

| Item | ~Price | Where |
|------|--------|-------|
| Muscle SpikerShield Bundle (board + Arduino Uno + cables + electrodes) | ~$150 | backyardbrains.com |
| Muscle SpikerBox (standalone, audio/serial out) | ~$130 | backyardbrains.com |
| Refill gel snap electrodes (3-packs, hundreds available) | ~$10–20 | backyardbrains.com, Amazon, medical supply |

**Why pick it:** zero analog-design risk, isolation handled for you, great docs.
Output is analog → Arduino `analogRead` → `Serial.println()` → this program's
`--serial` mode.

### Option B — research-grade EEG/EMG: OpenBCI Ganglion  (~$250)
4-channel biopotential board (Bluetooth, battery powered). Does EMG *and* EEG, so
if you later want to drive Pong from a forehead/scalp EEG signal (e.g. alpha
suppression or a jaw-clench artifact) this is the path. More setup than A.

| Item | ~Price | Where |
|------|--------|-------|
| OpenBCI Ganglion (4ch) | ~$250 | shop.openbci.com |
| Gel / snap electrodes + ear clips | ~$20–40 | openbci, Amazon |
| (optional) Ganglion → serial/UDP via OpenBCI GUI or BrainFlow | free | brainflow.org |

**Why pick it:** real biopotential research board, EEG-capable, wireless &
battery-isolated by design. Feed its stream to this program via a tiny BrainFlow
→ serial/print bridge (or adapt the source class).

### Option C — cheapest DIY: MyoWare 2.0  (~$40)  or  AD8232 + Arduino  (~$20)
For makers who want to build it. Both are single-supply, **battery-powered** analog
front-ends — run them off the Arduino's 5V from a **USB battery pack or laptop on
battery**, never a desktop plugged into mains while wired to your body (see Safety).

| Item | ~Price | Where |
|------|--------|-------|
| SparkFun MyoWare 2.0 Muscle Sensor | ~$40 | sparkfun.com, DigiKey, Mouser |
| MyoWare snap electrode pads / shield | ~$5–15 | sparkfun |
| — or — AD8232 single-lead bio-amp board | ~$10–15 | SparkFun, Amazon, AliExpress |
| Arduino Uno / Nano (clone fine) | ~$8–25 | Arduino, Amazon |
| Gel snap surface electrodes (50-pack) | ~$8–12 | Amazon, medical supply |
| Jumper wires | ~$5 | anywhere |

**MyoWare 2.0** is purpose-built for EMG and gives you a clean rectified envelope on
its analog pin — easiest DIY. **AD8232** is technically an ECG front-end but works
for EMG biofeedback; cheapest, a bit noisier. Either → Arduino A0 →
`Serial.println(analogRead(A0))` → this program's `--serial` mode.

### Common to all: electrodes
- **Gel snap surface electrodes** (Ag/AgCl) — the round sticky pads from any
  physio/TENS supplier. Single-use-style but you can reuse a pad for a session;
  toss when the gel dries or adhesion fails. ~$0.10–0.30 each in bulk.
- Reusable snap leads clip onto the pads. **Each person uses their own pads** — do
  not share gel electrodes between people (hygiene).

---

## 3. Wiring

### Option A/C analog sensor → Arduino → PC (the supported path)

```mermaid
flowchart LR
    SKIN["forearm skin\n(3 electrodes)"] --> SENSOR["EMG sensor\nMyoWare 2.0 / SpikerShield / AD8232\n(battery-isolated front-end)"]
    SENSOR -->|"analog out (0-Vcc)"| A0["Arduino A0\n(ADC)"]
    A0 -->|"USB serial\n115200 baud"| PC["PC running\nemg_pong.py --serial COMx"]
    PC --> GAME["Pong paddle"]
```

ASCII, MyoWare 2.0 example:

```
   ┌──────────────── Arduino Uno (USB-powered) ───────────────┐
   │                                                          │
   │   5V ───────────────▶ MyoWare  +                         │
   │  GND ───────────────▶ MyoWare  -                         │
   │   A0 ◀─────────────── MyoWare  SIG  (rectified envelope) │
   │                                                          │
   └───────────── USB ───────────────────────────────────────┘
                    │
                    ▼  COM5 / /dev/ttyUSB0  @ 115200
            python emg_pong.py --serial COM5
```

Three body electrodes go to the MyoWare snaps:
- **MID** (signal +) — over the belly of the muscle
- **END** (signal −) — over the tendon end of the same muscle
- **REF** (reference/ground) — on a bony, electrically-quiet spot (elbow, wrist bone)

### Minimal Arduino sketch (works with MyoWare, SpikerShield, AD8232)

```cpp
void setup() {
  Serial.begin(115200);
}
void loop() {
  Serial.println(analogRead(A0));   // 0..1023, one number per line
  delayMicroseconds(2000);          // ~500 Hz sample rate
}
```

That's all the firmware you need. `emg_pong.py --serial COMx` parses one number
per line (it also tolerates `A0:512`, `512,17`, etc.).

---

## 4. Electrode placement

### Classic & recommended: forearm flexor (controls easily, strong signal)
```
        wrist                                    elbow
          │                                        │
   palm ──┤   [END −]      [MID +]                  │
   side   │     ●─────────────●           [REF] ●   │  ← bony point near elbow
          │   tendon end    muscle belly            │
```
Make a fist / curl your fingers → the *flexor digitorum* / *flexor carpi* group on
the palm-side of your forearm contracts → big clean EMG burst → paddle up. This is
the standard Backyard Brains placement and the easiest to learn with.

Other good muscles: **biceps** (MID on the belly, END near the elbow tendon),
**masseter** (jaw clench — strong and easy, great for a binary on/off).

### The neuropathy / lower-limb biofeedback angle (optional, gentle framing)
You mentioned peripheral neuropathy in the toes. You *can* place electrodes on the
**lower leg** — over the **tibialis anterior** (front of the shin, lift your toes
toward your knee) or the **gastrocnemius/calf** (point your toes down) — and watch
your own lower-limb motor signal drive the paddle.

A few honest notes, kept non-preachy:
- Sensation and signal can differ in an area affected by neuropathy; the envelope
  may be smaller or noisier than a healthy forearm. Lower the `--threshold` and use
  auto-calibration (on by default) if so.
- This is **biofeedback exploration** — a fun way to *see* a signal from a region
  you're curious about — **not a treatment, not a nerve test, not a diagnosis.**
- **For the neuropathy itself, talk to a clinician** (neurologist / physiatrist).
  This project doesn't assess or treat it. One line, said with respect: your nerves
  deserve a professional, not a Pong paddle.

```
                knee
                 │
        shin ──┐ │ ┌── calf
   [MID +] ●   │ │ │   ● [END −]   (tibialis anterior: lift toes → paddle up)
   [END −] ●   │ │ │
               │ │ │
   [REF] ● ◀── ankle bone (electrically quiet)
                 │
               toes
```

---

## 5. Safety — read before you stick anything on

Surface EMG is very safe *when isolated*, and dangerous-to-yourself only if you do
the one forbidden thing: **connect a mains-referenced device to your body.** Follow
these and you're fine.

1. **Battery / USB-isolated power only — NEVER mains-referenced on the body.**
   Run the Arduino + sensor from a **USB battery pack, or a laptop running on its
   battery (unplugged from the wall)**. Do **not** wire yourself to a desktop PC
   that's plugged into mains, or to anything powered by a wall adapter, unless a
   *medical-grade isolation* boundary is in place. The Backyard Brains and OpenBCI
   boards are designed battery-isolated for exactly this reason — prefer them.
2. **Low voltage, low current only.** These sensors read microvolts and source no
   meaningful current into you. Never connect electrodes to anything that *drives*
   current (no TENS units repurposed, no "let's add stimulation," no mains, no
   charging circuits). Sensing only.
3. **Skin prep.** Clean the skin with a little alcohol wipe and let it dry; lightly
   abrade dead skin if signal is poor. Fresh gel = good contact = less amplifier
   strain and a cleaner signal.
4. **Electrode hygiene.** Gel pads are effectively single-person. Reuse a pad within
   one session if it still sticks; discard when the gel dries. **Never share pads
   between people.** Wipe reusable snap leads with alcohol between sessions.
5. **Skin sensitivity.** If the gel irritates your skin, stop and remove the pad.
   Don't place electrodes on broken, irritated, or numb-and-unmonitorable skin.
6. **Keep it on limbs/face for this project.** Don't route a current path across the
   chest/heart. EMG sensing on a forearm, calf, or jaw is the intended use.

If you stick to **battery-isolated + sensing-only + your own clean electrodes**,
this is a benign hobby-grade setup.

---

## 6. Running it

No hardware? It still runs today — a built-in simulator generates realistic EMG
bursts so you can watch the whole pipeline work:

```bash
python emg_pong.py --sim                 # synthetic EMG, no hardware
python emg_pong.py --sim --ascii         # force the terminal renderer
python emg_pong.py --sim --ticks 600     # bounded demo run
python emg_pong.py --serial COM5         # real sensor (Windows COM port)
python emg_pong.py --serial /dev/ttyUSB0 # real sensor (Linux/Mac)
python emg_pong.py --help
```

Flags worth knowing:
- `--threshold 0.12` — lower it if your signal is weak (calf/neuropathy region) or
  your sensor outputs small swings; raise it if rest noise trips the paddle.
- `--mode position` — instead of binary flex-up/relax-down, the envelope maps
  *proportionally* to a target paddle position (harder, more expressive).
- `--mode binary` (default) — flex = up, relax = down. Easiest to learn.
- auto-calibration is on by default: the first ~200 samples set your resting
  baseline, so you don't have to tune the DC offset. `--no-calibrate` to skip.

The signal chain in code: **rectify around baseline → moving-average envelope →
threshold → paddle command** (see `EMGProcessor` in `emg_pong.py`). pygame draws a
graphical court if installed; otherwise it falls back to an ASCII court in your
terminal automatically. pyserial is only imported when you use `--serial`.

### Tuning a real sensor in 60 seconds
1. Plug in the Arduino, note the COM port (Device Manager on Windows / `ls /dev/tty*`).
2. Run `python emg_pong.py --serial COMx`. Sit still for 2 seconds (auto-calibrate).
3. Watch the **EMG bar** at the bottom: it should sit near empty at rest.
4. Flex — the bar should jump and the paddle rise. If it never reaches the line,
   lower `--threshold`. If rest noise crosses the line, raise it.

---

## 6b. Ideomotor mode — "your subconscious plays Pong" (honestly)

There's a second mode that drives the paddle not from a deliberate flex but from
your **sub-threshold, involuntary micro-EMG** — the real **ideomotor effect**, the
same unconscious micro-movements behind the Chevreul pendulum, dowsing rods, and
Ouija boards. It runs the envelope at high gain, auto-learns a "micro" band between
your resting noise and a voluntary flex, prompts you to *think* a direction, and
then **quantifies whether your involuntary motor output actually leaned that way**
(correlation + an above-chance sign test). A built-in `--ideomotor-strength 0` null
control should test at chance — proof the metric isn't just finding shapes in noise.

```bash
python emg_pong.py --ideomotor --sim                    # runs today, no hardware
python emg_pong.py --ideomotor --sim --ideomotor-strength 0   # null control
python emg_pong.py --ideomotor --serial COM5            # real two-channel EMG
```

> **Same honesty as the box above.** This reads **your own nervous system's
> involuntary output**, sensed at the skin — real and a little uncanny. It is **not**
> telepathy, **not** "the subconscious as a separate agent," and **not** isolated-
> neuron learning. It's the quiet leak of your thoughts into your muscles, below
> awareness, pointed at a Pong paddle and measured. Direction needs an **opposing
> muscle pair** (flexor vs extensor) because one rectified envelope is unsigned —
> the imbalance between the two is what swings the pendulum, and the paddle.

Full write-up, wiring, the quantifier, and verified metrics are in
[`IDEOMOTOR.md`](IDEOMOTOR.md).

---

## 7. Files

- `emg_pong.py` — the runnable program (sim + serial, pygame + ASCII; `--ideomotor`).
- `GUIDE.md` — this file.
- `IDEOMOTOR.md` — the ideomotor / "subconscious plays Pong" mode in depth.
- Reuses `../training/pong_env.py` (the same single-paddle Pong the neuron-culture
  work uses) when importable, so the *game* is shared with the wetware project; it
  falls back to an identical built-in clone if that file isn't present.

---

*Built as the safe, surface-only sibling to the neuron-culture Pong work. Your
neurons. Your skin. Your paddle. No needles.*
