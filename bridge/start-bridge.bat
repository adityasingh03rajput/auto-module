@echo off
title Desktop Bridge (Screen Share AI Agent)
cd /d "%~dp0"
where py >nul 2>nul && (py -3 bridge.py & goto :done)
where python >nul 2>nul && (python bridge.py & goto :done)
echo Python 3 was not found. Install it from https://www.python.org/downloads/
echo (tick "Add python.exe to PATH" during install), then run this again.
:done
pause
