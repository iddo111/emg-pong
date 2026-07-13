#!/usr/bin/env python3
"""
Run a large language model on a low-RAM machine with AirLLM.

AirLLM keeps memory usage low by loading the model ONE transformer layer at a
time from disk, running it, then freeing it before loading the next. That means
your peak RAM is roughly the size of a single layer -- not the whole model --
so an 8 GB laptop can run models far larger than would normally fit.

The trade-offs you are buying with that trick:
  * DISK, not RAM, is the real limit. The full model still has to live on disk,
    and AirLLM re-saves it as per-layer files (a "split") on first run, which
    roughly DOUBLES the disk needed the first time. See the table in README.md.
  * SPEED. Without a GPU, every token re-reads every layer from disk. On a
    CPU-only laptop expect tens of seconds per token. This is normal for AirLLM
    on CPU -- it is the cost of not having enough RAM/VRAM for the whole model.

Usage:
    python run_airllm.py                         # default model + prompt
    python run_airllm.py --model Qwen/Qwen2.5-7B-Instruct
    python run_airllm.py --prompt "Explain EMG signals simply." --max-new-tokens 40
"""
import argparse
import sys
import time


def main() -> int:
    p = argparse.ArgumentParser(description="Run an LLM on low RAM via AirLLM.")
    p.add_argument(
        "--model",
        default="Qwen/Qwen2.5-7B-Instruct",
        help="HuggingFace repo id. Good picks for an 8 GB laptop: "
        "Qwen/Qwen2.5-7B-Instruct (default), Qwen/Qwen2.5-3B-Instruct (smaller/faster), "
        "or, if you have ~150 GB free disk and a lot of patience, "
        "Qwen/Qwen2.5-72B-Instruct.",
    )
    p.add_argument("--prompt", default="Say hello and tell me one fact about muscles.")
    p.add_argument("--max-new-tokens", type=int, default=20)
    p.add_argument(
        "--compression",
        default="",
        choices=["", "4bit", "8bit"],
        help="Layer compression to save disk. NOTE: needs bitsandbytes + a CUDA "
        "GPU. Leave empty on a CPU-only laptop.",
    )
    args = p.parse_args()

    try:
        import torch
        from airllm import AutoModel
    except ImportError as e:
        print(f"Missing dependency: {e}\nRun:  pip install -r requirements.txt", file=sys.stderr)
        return 1

    has_cuda = torch.cuda.is_available()
    print(f"[env] torch {torch.__version__} | CUDA available: {has_cuda}")
    if args.compression and not has_cuda:
        print(
            "[warn] --compression needs a CUDA GPU (bitsandbytes). Ignoring it and "
            "running full precision on CPU.",
            file=sys.stderr,
        )
        args.compression = ""
    if not has_cuda:
        print(
            "[info] No GPU detected -> CPU mode. Generation will be SLOW "
            "(tens of seconds per token). This is expected for AirLLM on CPU.\n"
            "[info] For a usable CPU experience on an 8 GB laptop, a 4-bit GGUF "
            "model in llama.cpp / Ollama is far faster -- see README.md.",
        )

    print(f"[load] {args.model}  (first run also downloads + splits the model; be patient)")
    kwargs = {}
    if args.compression:
        kwargs["compression"] = args.compression
    model = AutoModel.from_pretrained(args.model, **kwargs)

    # Build a chat-formatted prompt when the tokenizer supports it.
    try:
        text = model.tokenizer.apply_chat_template(
            [{"role": "user", "content": args.prompt}],
            tokenize=False,
            add_generation_prompt=True,
        )
    except Exception:
        text = args.prompt

    inputs = model.tokenizer(
        [text], return_tensors="pt", return_attention_mask=True, truncation=True
    )

    print(f"[gen] prompt: {args.prompt!r}  (max_new_tokens={args.max_new_tokens})")
    t0 = time.time()
    output = model.generate(
        inputs["input_ids"],
        attention_mask=inputs["attention_mask"],
        max_new_tokens=args.max_new_tokens,
        use_cache=True,
        return_dict_in_generate=True,
    )
    seq = output.sequences if hasattr(output, "sequences") else output
    decoded = model.tokenizer.decode(seq[0], skip_special_tokens=True)
    dt = time.time() - t0

    print("\n===== OUTPUT =====")
    print(decoded)
    print("==================")
    print(f"[done] {args.max_new_tokens} tokens in {dt:.1f}s "
          f"({args.max_new_tokens / dt:.3f} tok/s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
