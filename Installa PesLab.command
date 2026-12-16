#!/bin/bash
# PesLab — installazione per Mac (una volta sola)
cd "$(dirname "$0")"
export KMP_DUPLICATE_LIB_OK=TRUE
VENV="$HOME/Library/Application Support/PesLab/venv"
fail() { echo; echo "Qualcosa non è andato: $1"; echo "Fai una foto a questa finestra e mandala a Claude."; read -p "Premi Invio per chiudere"; exit 1; }
echo "== Installazione di PesLab (circa 20-30 minuti, serve Internet) =="
export PATH="$HOME/.local/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
  echo "-> Installo uv (gestore di Python)"
  curl -LsSf https://astral.sh/uv/install.sh | sh || fail "installazione di uv"
  export PATH="$HOME/.local/bin:$PATH"
fi
echo "-> Preparo Python 3.11"
mkdir -p "$(dirname "$VENV")"; uv venv --clear --python 3.11 "$VENV" || fail "creazione dell'ambiente Python"
PY="$VENV/bin/python"
if [ "$(uname -m)" = "arm64" ]; then
  echo "-> Mac con chip Apple: installo PyTorch con accelerazione"
  uv pip install --python "$PY" "torch==2.5.1" "torchaudio==2.5.1" || fail "installazione di PyTorch"
else
  echo "-> Mac Intel: installo PyTorch"
  uv pip install --python "$PY" "torch==2.2.2" "torchaudio==2.2.2" "numpy<2" || fail "installazione di PyTorch"
fi
echo "-> Installo Demucs, yt-dlp e Whisper"
uv pip install --python "$PY" --no-deps "demucs==4.0.1" || fail "installazione di Demucs"
uv pip install --python "$PY" -r requisiti.txt || fail "installazione delle librerie"
echo "-> Scarico i modelli di intelligenza artificiale"
"$PY" server.py --setup || fail "download dei modelli"
chmod +x "Avvia PesLab.command"
echo
echo "Fatto! Da ora in poi apri PesLab con un doppio clic su «Avvia PesLab.command»."
read -p "Premi Invio per chiudere"
