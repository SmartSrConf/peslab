@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "VENV=%LOCALAPPDATA%\PesLab\venv"
title PesLab
if not exist "%VENV%\Scripts\python.exe" (
  echo Prima esegui "Installa PesLab.bat".
  pause
  exit /b 1
)
set "PATH=%USERPROFILE%\.local\bin;%PATH%"
set PYTHONUTF8=1
rem yt-dlp va tenuto aggiornato: YouTube cambia spesso
echo PesLab: controllo aggiornamenti di yt-dlp...
uv pip install --python "%VENV%\Scripts\python.exe" -q -U "yt-dlp[default]" >nul 2>nul
"%VENV%\Scripts\python.exe" server.py
pause
