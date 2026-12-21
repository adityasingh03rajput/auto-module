@echo off
title Desktop Bridge + Cloud Host Agent (Screen Share AI Agent)
cd /d "%~dp0"
echo Cloud mode needs the init key: put it in cloud-key.txt beside bridge.py,
echo or set SCREENAGENT_CLOUD_KEY, then keep the generator page open and
echo Connect the Cloud Host Agent panel with the same key.
where py >nul 2>nul && (py -3 bridge.py --cloud --mqtt & goto :done)
where python >nul 2>nul && (python bridge.py --cloud --mqtt & goto :done)
echo Python 3 was not found. Install it from https://www.python.org/downloads/
echo (tick "Add python.exe to PATH" during install), then run this again.
:done
pause
