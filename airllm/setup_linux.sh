#!/usr/bin/env bash
# One-shot AirLLM setup for a CPU-only Linux/macOS machine.
# Run from inside the airllm/ folder:  bash setup_linux.sh
set -euo pipefail

echo "=== Creating virtual environment ==="
python3 -m venv .venv
# shellcheck disable=SC1091
source .venv/bin/activate

echo "=== Upgrading pip ==="
pip install --upgrade pip

if command -v nvidia-smi >/dev/null 2>&1; then
    echo "=== NVIDIA GPU detected -> installing CUDA build of PyTorch ==="
    pip install torch
else
    echo "=== No GPU -> installing CPU build of PyTorch ==="
    pip install torch --index-url https://download.pytorch.org/whl/cpu
fi

echo "=== Installing AirLLM + deps ==="
pip install -r requirements.txt

cat <<'EOF'

=== Done. Try it: ===
    source .venv/bin/activate
    python run_airllm.py --model Qwen/Qwen2.5-3B-Instruct --max-new-tokens 30
EOF
