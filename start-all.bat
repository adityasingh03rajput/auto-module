@echo off
title Screen Share AI Agent
cd /d "%~dp0"
echo Starting client (native window)...
start "" py -m sca_client
echo Opening admin controller page...
timeout /t 3 /nobreak >nul
start "" "https://perchance.org/82ilmqb0gk"
echo Done.
pause