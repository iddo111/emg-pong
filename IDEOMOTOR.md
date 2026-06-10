# Ideomotor mode — "your subconscious plays Pong" (honestly)

```bash
python emg_pong.py --ideomotor --sim            # runs today, no hardware
python emg_pong.py --ideomotor --serial COM5    # real two-channel EMG
python emg_pong.py --ideomotor --sim --ascii    # force terminal renderer
python emg_pong.py --ideomotor --sim --ideomotor-strength 0   # null control
```

This mode drives the Pong paddle from **sub-threshold, involuntary micro-EMG** —
the tiny motor-unit activity your nervous system produces *below the level of a
deliberate flex*, often below the level you can feel. It then runs a suggestion
protocol ("think UP… think DOWN…") and **measures whether your involuntary motor
output actually leaned the way you were told to think.**

---

## What this is — and what it is NOT

This is a real, well-documented phenomenon called the **ideomotor effect**:
imagining or expecting a movement produces faint, *involuntary* muscle activity in
the direction of that movement, without any conscious decision to move. It is the
mechanism behind:

- the **Chevreul pendulum** — hold a pendulum still and *think* "swing left–right",
  and it starts to swing; think "circle" and it circles. You are not consciously
  moving your hand; tiny involuntary micro-contractions are, driven by the thought.
  (Michel-Eugène Chevreul, 1833, showed the swing stopped the moment the subject
  could no longer see the pendulum — i.e. it was an unconscious *feedback* loop, not
  an outside force.)
- **Ouija boards** and **dowsing rods** — the planchette and the rod move because
  the participants' own ideomotor micro-movements add up, while each person honestly
  feels they aren't pushing.
- **Facilitated communication** and table-turning — same root cause, and the same
  reason those were debunked: blind/controlled tests make the effect vanish, because
  it was the *facilitator's* unconscious movement all along.

> **Be clear-eyed about what the paddle is reading.**
>
> - It is **YOUR OWN nervous system's involuntary output**, sensed at the skin. Real,
>   physical, yours.
> - It is **NOT telepathy, ESP, "psychic energy," or anything leaving your body.**
>   Nothing is being read from the air.
> - It is **NOT a separate "subconscious agent" living in your arm.** "Subconscious"
>   here is shorthand for *motor activity you didn't consciously command* — the same
>   you that's reading this, just the part of your motor system you don't narrate.
> - It is **NOT isolated-neuron learning** (the DishBrain thing). No cells are
>   learning the game; this is a *readout* of involuntary signals your intact body
>   already produces. (See the "Who is actually learning here?" box in `GUIDE.md` —
>   the same honesty applies: **you** are the system, the rig is a sensor + a game.)
>
> It *is* a genuine, slightly uncanny window onto the fact that **your thoughts
> already leak into your muscles**, below your awareness — and here we can point a
> Pong paddle at that leak and quantify it.

---

## Why two channels (the part most "mind-control" demos quietly skip)

A single rectified EMG envelope is **unsigned**: it can tell you *how hard* a muscle
is working, but never *which way you mean to move*. You cannot get a direction out of
one muscle's amplitude alone — anyone claiming otherwise is reading their own
expectation into noise.

Direction needs an **opposing pair**: an agonist and an antagonist (wrist *flexor*
vs *extensor*; or the two sides of a hand that tilt a pendulum). The ideomotor
"lean" is the **imbalance** between the two muscles' sub-threshold envelopes — and
that signed micro-difference is *exactly* what swings a Chevreul pendulum left vs
right. So this mode reads two channels and works on their difference.

(With a single-channel sensor the mode still runs, but it splits the one signal into
a trivial "pair" and so can't recover a real direction — the honest consequence of
having one electrode.)

---

## The signal chain

```
think "up"
   │  (ideomotor effect: involuntary, sub-conscious)
   ▼
faint imbalance:  flexor micro-activity  >  extensor micro-activity
   │
   ▼  two surface electrodes (agonist + antagonist)
rectify ▶ moving-average envelope  (per channel)
   │
   ▼
differential:  env_up − env_dn   (de-meaned against your resting imbalance)
   │
   ├─ inside ±(noise_k · resting σ)  →  no lean (that's just resting noise)
   ├─ above a voluntary-flex cutoff  →  IGNORED (this mode reads only the micro band)
   └─ in the "micro" band            →  normalized, slow-EMA'd → signed LEAN
   │
   ▼
LEAN > deadband → paddle UP   /   LEAN < −deadband → paddle DOWN
```

### Calibration (automatic, per session)
The first ~1.2 s (600 samples at 500 Hz) you **sit still**. The processor learns:
- each channel's DC baseline, and
- the mean and standard deviation of the **resting differential** (the natural
  left/right imbalance and jitter when you're doing nothing).

The "lean threshold" is then set to `noise_k · σ` above that resting differential —
so pure resting noise can't move the paddle. Only a sustained micro-imbalance does.

---

## The ideomotor-effect quantifier

A **trial** is a block of game ticks during which a single direction is suggested
(`think UP` or `think DOWN`, chosen randomly). For each trial we record the **mean
lean** over that block. After all trials, `analyze_ideomotor()` reports:

- **hit rate** — in how many trials did the lean point the *suggested* way? Chance
  is 50%.
- **correlation** — Pearson *r* between the suggested direction (±1) and the
  measured mean lean. Near 0 = no relationship; near +1 = your involuntary lean
  tracked the suggestion tightly.
- **sign-test z and two-sided p** — a binomial sign test of the hit rate against
  50%. `above_chance = (hit_rate > 0.5 and p < 0.05)`.

This is the part that makes it a *measurement* and not a vibe: an honest null result
("not distinguishable from chance") is a perfectly valid outcome, and you should
expect it on noisy days or with too few trials.

### Built-in null control
`--ideomotor-strength 0` makes the simulator produce **no** suggestion-linked
imbalance — pure involuntary noise. The quantifier should land at ~50% hit rate with
a non-significant p. If your "real signal" run and your null run *both* look
significant, your threshold is too low and you're reading noise. Verified output:

```
real (strength 1.0):  hit_rate=100.0%   r=+0.979   p=0.0005   above chance  ✔
null (strength 0.0):  hit_rate= 50.0%   r=-0.163   p=1.0000   chance         ✔
```

(The simulator's `strength=1.0` is a clean, clearly-detectable effect for the demo.
A real human's ideomotor signal is smaller and noisier — expect modest *r* and the
occasional honest null.)

---

## Running it on real hardware

Use **two** EMG channels on an opposing muscle pair — the easiest is the forearm:

- **Channel UP** — over the *wrist/finger flexors* (palm side; the muscles that curl
  your fingers / flex your wrist).
- **Channel DOWN** — over the *wrist/finger extensors* (back-of-forearm side; the
  muscles that lift the back of your hand).
- Shared **REF** on a bony point (elbow / wrist bone).

Then **don't flex.** Rest your hand, look at the prompt, and just *imagine* moving in
the prompted direction (or imagine a pendulum tilting that way). The whole point is
that you should feel like you're doing nothing — the micro-imbalance happens without
you. Lower `--noise-k` if your involuntary signal never crosses the threshold; raise
it if resting noise trips the paddle. Raise `--trials` / `--trial-ticks` for a
statistically stronger read.

The same safety rules as the rest of this project apply (battery/USB-isolated,
sensing-only, your own clean electrodes — see `GUIDE.md` §5). This is biofeedback,
**not** a medical device and not a reading of anything outside your own body.

---

## Flags specific to this mode

| flag | default | meaning |
|------|---------|---------|
| `--ideomotor` | off | enable this mode |
| `--trials N` | 12 | number of think-UP / think-DOWN suggestion trials |
| `--trial-ticks N` | 60 | game ticks each suggestion is held |
| `--noise-k K` | 2.5 | lean threshold = K·(resting differential σ) |
| `--micro-ceiling F` | 0.10 | top of the involuntary band (fraction of full scale) |
| `--voluntary-frac F` | 0.18 | at/above this a channel is a deliberate flex → ignored |
| `--gain G` | 1.0 | how strongly the lean biases the paddle |
| `--ideomotor-strength S` | 1.0 | *(sim only)* synthetic effect size; `0` = null control |

---

*The uncanny, true part: you don't have to "try." A thought you're barely aware of
is already nudging your muscles, and a paddle can show it to you. That's not a ghost
in the machine — it's the quiet, constant conversation between your mind and your
motor neurons, made visible at the surface of your skin.*
