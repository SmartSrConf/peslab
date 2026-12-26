#!/bin/bash
# PesLab — avvio su Mac
cd "$(dirname "$0")"
export KMP_DUPLICATE_LIB_OK=TRUE
VENV="$HOME/Library/Application Support/PesLab/venv"
if [ ! -x "$VENV/bin/python" ]; then echo "Prima esegui «Installa PesLab.command»."; read -p "Premi Invio per chiudere"; exit 1; fi
export PATH="$HOME/.local/bin:$PATH"
# yt-dlp va tenuto aggiornato: YouTube cambia spesso
echo "PesLab: controllo aggiornamenti di yt-dlp (max 40 secondi)…"
( uv pip install --python "$VENV/bin/python" -q -U "yt-dlp[default]" >/dev/null 2>&1 & PID=$!; ( sleep 40; kill $PID 2>/dev/null ) & wait $PID 2>/dev/null )
echo "PesLab: avvio…"
# caffeinate tiene sveglio il Mac finché PesLab è aperto
caffeinate -i "$VENV/bin/python" server.py
read -p "PesLab si è chiuso. Premi Invio per chiudere la finestra"
