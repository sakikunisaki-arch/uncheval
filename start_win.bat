@echo off
setlocal
cd /d "%~dp0"

rem Resolve AI Studio を起動します。必要な部品がなければ、先に用意します。
set CHECK=import sys, importlib.util as u; sys.exit(not all(map(u.find_spec, ('resolve_ai_studio', 'webview', 'clr', 'fastapi', 'uvicorn', 'httpx', 'mcp', 'jsonschema'))))
".venv\Scripts\python.exe" -c "%CHECK%" >nul 2>nul
if not errorlevel 1 goto start

where uv >nul 2>nul
if errorlevel 1 goto nouv
echo 必要な部品を用意しています。数分かかることがあります。
uv sync --python 3.12 --link-mode=copy
if errorlevel 1 goto failed

:start
".venv\Scripts\python.exe" -m resolve_ai_studio --shortcut >nul 2>nul
start "" ".venv\Scripts\pythonw.exe" -m resolve_ai_studio
exit /b 0

:nouv
echo uv が見つかりません。https://docs.astral.sh/uv/ の手順で入れてから、もう一度実行してください。
pause
exit /b 1

:failed
echo 部品を用意できませんでした。上の表示を確認してください。
pause
exit /b 1
