# AirLLM on a low-RAM laptop

Run large language models on a machine with little RAM (e.g. an **8 GB HP
Pavilion**) using [AirLLM](https://github.com/lyogavin/airllm). AirLLM loads the
model **one transformer layer at a time** from disk, so peak RAM stays roughly
the size of a single layer instead of the whole model.

> **This folder is a self-contained runner. It does not touch the EMG/pong
> code in the rest of the repo.**

---

## The honest trade-offs (read this first)

AirLLM's headline "run a 70B model on 4 GB" assumes a small **GPU** doing the
math one layer at a time. The two things that bite you:

| What | Reality |
|------|---------|
| **RAM** | *Not* the limiting factor — layer streaming keeps it low. 8 GB is fine. |
| **Disk** | **This is the real limit.** The whole model lives on disk, and AirLLM re-saves it as per-layer files on first run, ~**doubling** disk use that first time. |
| **Speed (with GPU)** | Usable. Layer-by-layer on VRAM. |
| **Speed (CPU only)** | **Very slow** — every token re-reads every layer from disk. Tens of seconds per token. Normal for AirLLM on CPU. |
| **4-bit / 8-bit compression** | Needs `bitsandbytes` + a **CUDA GPU**. Not available on a CPU-only laptop. |

### Disk budget by model (fp16, approximate)

| Model | On-disk | First-run peak (download + split) | Fits an 8 GB laptop? |
|-------|--------:|----------------------------------:|----------------------|
| Qwen2.5-3B-Instruct  | ~6 GB   | ~12 GB | ✅ easily |
| Qwen2.5-7B-Instruct  | ~15 GB  | ~30 GB | ✅ if you have the disk (RAM is fine) |
| Qwen2.5-32B-Instruct | ~65 GB  | ~130 GB | ⚠️ needs a big drive; slow |
| Qwen2.5-72B-Instruct | ~145 GB | ~290 GB | ⚠️ needs a *very* big drive; very slow |

**RAM is never the blocker with AirLLM — disk is.** Pick the largest model your
free disk can hold at the "first-run peak" column.

### If you actually just want a fast local model on an 8 GB CPU laptop
AirLLM is the right tool when you *must* run a model bigger than your RAM/VRAM.
If you instead want something **fast and usable**, a 4-bit quantized 7B model in
**[Ollama](https://ollama.com)** or **llama.cpp** runs comfortably in ~5–6 GB of
RAM at several tokens/sec. Consider that unless you specifically need AirLLM.

---

## Setup

### Windows (HP Pavilion)
```bat
cd airllm
py -m venv .venv
.venv\Scripts\activate
pip install --upgrade pip
:: CPU-only laptop: install the CPU build of torch first
pip install torch --index-url https://download.pytorch.org/whl/cpu
pip install -r requirements.txt
```

### Linux / macOS
```bash
cd airllm
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
# CPU-only machine:
pip install torch --index-url https://download.pytorch.org/whl/cpu
pip install -r requirements.txt
```

> On a machine **with an NVIDIA GPU**, skip the `--index-url ...cpu` line and
> just `pip install torch` to get the CUDA build.

---

## Run

```bash
# Default: Qwen2.5-7B-Instruct, short prompt (downloads on first run)
python run_airllm.py

# Smaller / faster on a tight laptop
python run_airllm.py --model Qwen/Qwen2.5-3B-Instruct --max-new-tokens 30

# Your own prompt
python run_airllm.py --prompt "Explain how an EMG sensor detects a muscle flex." --max-new-tokens 60

# Go as big as your disk allows (slow!)
python run_airllm.py --model Qwen/Qwen2.5-72B-Instruct --max-new-tokens 10
```

First run downloads the model from HuggingFace and writes a per-layer split
under your HuggingFace cache (`~/.cache/huggingface` / `%USERPROFILE%\.cache\huggingface`).
Later runs reuse the split and start faster.

### Gated models (Llama, etc.)
Some repos (e.g. `meta-llama/*`) require accepting a license on HuggingFace and a
token:
```bash
pip install -U huggingface_hub
huggingface-cli login   # paste a token from https://huggingface.co/settings/tokens
```
The Qwen2.5 models above are **open** and need no token — that's why they're the
defaults here.

---

## Why this wasn't run inside the cloud session that created it
The Claude Code container that generated these files is **headless (no GPU) and
its network blocks `huggingface.co`**, so it can't download model weights. This
package is meant to run **on your laptop**, where both of those are fine.
