@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "VENV=%LOCALAPPDATA%\PesLab\venv"
title Installazione di PesLab
echo == Installazione di PesLab (circa 20-30 minuti, serve Internet) ==
set "PATH=%USERPROFILE%\.local\bin;%PATH%"
where uv >nul 2>nul
if errorlevel 1 (
  echo -^> Installo uv ^(gestore di Python^)
  powershell -ExecutionPolicy ByPass -NoProfile -Command "irm https://astral.sh/uv/install.ps1 | iex"
)
where uv >nul 2>nul || goto err
echo -^> Preparo Python 3.11
uv venv --clear --python 3.11 "%VENV%" || goto err
set "PY=%VENV%\Scripts\python.exe"
where nvidia-smi >nul 2>nul
if errorlevel 1 (
  echo -^> Nessuna scheda NVIDIA: installo PyTorch per processore
  uv pip install --python "%PY%" torch==2.5.1 torchaudio==2.5.1 || goto err
) else (
  echo -^> Scheda NVIDIA trovata: installo PyTorch accelerato
  uv pip install --python "%PY%" torch==2.5.1 torchaudio==2.5.1 --index-url https://download.pytorch.org/whl/cu121 || goto err
)
echo -^> Installo Demucs, yt-dlp e Whisper
uv pip install --python "%PY%" --no-deps demucs==4.0.1 || goto err
uv pip install --python "%PY%" -r requisiti.txt || goto err
echo -^> Scarico i modelli di intelligenza artificiale
set PYTHONUTF8=1
"%PY%" server.py --setup || goto err
echo.
echo Fatto! Da ora in poi apri PesLab con un doppio clic su "Avvia PesLab.bat".
pause
exit /b 0
:err
echo.
echo Qualcosa non e' andato. Fai una foto a questa finestra e mandala a Claude.
pause
exit /b 1
