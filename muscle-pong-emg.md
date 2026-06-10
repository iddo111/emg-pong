# Muscle Pong / EMG Project

One-line summary: Play Pong by flexing your muscles — AD8232 biosignal sensor on Arduino drives a Pong paddle via forearm EMG or brainwaves (ECG).

**Status: PRESENT (active — working on PC, laptop, and A70)**

---

## Key Paths / Files / URLs

- EMG GUI: `D:\CLAUDE\fungal-brain-beehive\emg-pong\emg_gui.py`
- Session logger: `D:\CLAUDE\fungal-brain-beehive\emg-pong\loop_session.py`
- VR Pong (Godot 4.6): `D:\CLAUDE\fungal-brain-beehive\vr-pong-godot\`
- Godot binary: `D:\Tools\Godot`
- Desktop icons: "Muscle Pong" and "BrainPong"
- Web EMG bridge: `D:\CLAUDE\fungal-brain-beehive\emg-pong\web\emg_ws_bridge.py` (serves on :8788)

---

## Hardware

- **Sensor:** AD8232 ECG/EMG front-end (~$20). 3.3V only — NOT 5V tolerant. OUTPUT → Arduino A0.
- **Arduino Uno on COM5** — verified working (idle ~500, swings hard with real electrodes).
- **Electrode placement (EMG):** two pads on forearm muscle belly, one reference on bony spot.
- **Electrode placement (ECG/BrainPong):** RA/LA/RL standard chest, or forehead/brow/jaw for brain signal.

---

## Software Features

- Game modes: 1P vs Bot, 1P vs Claude (Easy/Med/Hard, Ollama trash-talk), 2-Player (2 sensors)
- Auto-calibrate, 3D spatial sound
- Muscle Pong mode + BrainPong mode
- Session logging (EMG → CSV via loop_session.py)

**VR Pong (Godot 4.6):**
- OpenXR/SteamVR stereo VR
- EMG drives paddle via UDP bridge from COM5
- Haptic rumble on hits, 3D spatial audio
- Flat keyboard/mouse fallback for testing

**Web version:** Serves from PC, phone opens in browser — "Add to Home Screen" = installed app.

**Deployed to:** Windows PC, Linux Laptop (`/dev/ttyACM0`), A70 (web, touch/tilt, network-EMG from PC).

---

## Goals & Current State

Working and deployed as of 2026-05-24. Ongoing: tune the experience, extend to live EMG in VR scene (`bio-music` VR uses the same emg_ws_bridge.py on :8788).

---

## Important Decisions

- AD8232 runs on 3.3V only — powering from 5V will damage it.
- This is the physical testbed for the `fungal-brain-beehive` biocomputing rig — same electrode/biosignal paradigm, different substrate.
- BiosignalTools installed for viewing: BrainBay (`AppData\Local\BrainBay`) + SerialPlot (`Program Files\serialplot`).
