@echo off
setlocal
cd /d "%~dp0"

rem Starts UnCheval. Parts that are missing are set up first.
set CHECK=import sys, importlib.util as u; sys.exit(not all(map(u.find_spec, ('uncheval', 'webview', 'clr', 'fastapi', 'uvicorn', 'httpx', 'mcp', 'jsonschema', 'faster_whisper'))))
".venv\Scripts\python.exe" -c "%CHECK%" >nul 2>nul
if not errorlevel 1 goto start

where uv >nul 2>nul
if errorlevel 1 goto nouv
echo Getting the parts that are needed. This can take some minutes.
uv sync --python 3.12 --link-mode=copy
if errorlevel 1 goto failed

:start
".venv\Scripts\python.exe" -m uncheval --shortcut >nul 2>nul
start "" ".venv\Scripts\pythonw.exe" -m uncheval
exit /b 0

:nouv
echo uv was not found. Install it as described at https://docs.astral.sh/uv/ and run this again.
pause
exit /b 1

:failed
echo The parts could not be set up. See the messages above.
pause
exit /b 1
