@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" voice_access.py
) else if exist "venv\Scripts\python.exe" (
  "venv\Scripts\python.exe" voice_access.py
) else (
  python voice_access.py
)
pause
