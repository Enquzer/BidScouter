@echo off
REM Keep BidScouter (Render) warm by probing it every 10 minutes.
REM Usage: scripts\keep_alive.bat
cd /d "%~dp0\.."
python scripts\keep_alive.py --url https://bidscouter.onrender.com/ --interval 600
