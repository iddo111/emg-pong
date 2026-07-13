@echo off
REM One-shot AirLLM setup for a CPU-only Windows laptop (e.g. HP Pavilion, 8 GB).
REM Run from inside the airllm\ folder:  setup_windows.cmd
setlocal

echo === Creating virtual environment ===
py -m venv .venv || python -m venv .venv
if errorlevel 1 goto :err

call .venv\Scripts\activate.bat || goto :err

echo === Upgrading pip ===
python -m pip install --upgrade pip || goto :err

echo === Installing CPU build of PyTorch ===
pip install torch --index-url https://download.pytorch.org/whl/cpu || goto :err

echo === Installing AirLLM + deps ===
pip install -r requirements.txt || goto :err

echo.
echo === Done. Try it: ===
echo     call .venv\Scripts\activate.bat
echo     python run_airllm.py --model Qwen/Qwen2.5-3B-Instruct --max-new-tokens 30
goto :eof

:err
echo.
echo Setup failed. See the error above.
exit /b 1
