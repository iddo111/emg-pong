@echo off
title Claude - Muscle Pong
cd /d "%~dp0"
echo Starting Muscle Pong...
echo - Board: Arduino on COM5 (EMG sketch already flashed)
echo - In the window: pick COM5, UNCHECK Simulation, Connect, Start. Flex to move the paddle.
echo - No electrodes yet? Leave Simulation CHECKED to play without hardware.
echo.
python "%~dp0emg_gui.py"
if errorlevel 1 (
  echo.
  echo [it exited with an error - tell Claude what it says above]
  pause
)
