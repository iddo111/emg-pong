@echo off
title Claude - BrainPong
cd /d "%~dp0"
echo ============================================================
echo   BrainPong  -  drive the paddle with head/brain signals
echo ------------------------------------------------------------
echo  Electrode placement (AD8232 on the HEAD, not the arm):
echo    OUTPUT pads: forehead - one above each eyebrow
echo    Reference  : behind an ear (bony spot) or earlobe
echo  It picks up eye-movement / blink / eyebrow / jaw signals.
echo  (No headset yet? Leave Simulation CHECKED to play now.)
echo ------------------------------------------------------------
echo  In the window: pick your COM port, uncheck Simulation,
echo  Connect, Start. For tiny signals use 'Subconscious' mode.
echo ============================================================
echo.
python "%~dp0emg_gui.py"
if errorlevel 1 (
  echo.
  echo [exited with an error - paste the text above to Claude]
  pause
)
