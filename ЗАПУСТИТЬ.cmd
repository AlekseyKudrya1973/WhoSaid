@echo off
cd /d "%~dp0"
if exist "%~dp0WhoSaid.exe" (
  start "" "%~dp0WhoSaid.exe"
) else (
  start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0whosaid_app.py"
)
