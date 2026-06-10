@echo off
title Claude - Web Muscle Pong
cd /d "%~dp0"
echo ============================================================
echo  Muscle Pong - WEB (PWA) bridge
echo ============================================================
echo  Reading Arduino on COM5, serving the game + live EMG (SSE).
echo  No board / no electrodes? Run with --sim instead of --serial.
echo.
echo  OPEN THIS ON YOUR PHONE (A70, on Tailscale):
echo      http://100.73.8.105:8788/
echo  Then use the browser menu: "Add to Home Screen".
echo.
echo  Standalone play works on the phone with Touch or Tilt.
echo  "Live EMG" mode needs THIS bridge running (the phone cannot
echo  read the USB serial itself - Android Chrome has no Web Serial).
echo ============================================================
echo.
python "%~dp0emg_ws_bridge.py" --serial COM5 --port 8788
if errorlevel 1 (
  echo.
  echo [bridge exited with an error - see messages above]
  echo [if COM5 is busy/absent, try:  python emg_ws_bridge.py --sim --port 8788]
  pause
)
