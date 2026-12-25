#!/bin/bash
# PesLab: sposta il programma fuori da iCloud, sul disco del Mac, e crea l'icona.
# Non tocca l'archivio dei brani e non cancella la vecchia cartella del programma.
main() {
  DEST="$HOME/PesLab programma"
  VENV="$HOME/Library/Application Support/PesLab/venv"
  ICLOUD="$HOME/Library/Mobile Documents/com~apple~CloudDocs"
  TMP="$(mktemp -d)"
  echo "-> Scarico PesLab"
  curl -fsSL --retry 3 -o "$TMP/p.tgz" "${PESLAB_TGZ:-https://codeload.github.com/SmartSrConf/peslab/tar.gz/refs/heads/main}" || { echo "Download non riuscito: controlla Internet e riprova."; return 1; }
  mkdir -p "$TMP/p" && tar -xzf "$TMP/p.tgz" -C "$TMP/p" --strip-components=1 && [ -f "$TMP/p/server.py" ] || { echo "Il file scaricato non è valido, riprova."; return 1; }
  echo "-> Chiudo PesLab se è aperto"
  PIDS="$(lsof -ti tcp:8777 -sTCP:LISTEN 2>/dev/null)"; [ -n "$PIDS" ] && kill -9 $PIDS 2>/dev/null
  CFG=""
  if [ -f "$DEST/config.json" ]; then CFG="$DEST/config.json"
  else
    OLD="$ICLOUD/PES band/PesLab/PesLab/config.json"
    # se è ancora solo su iCloud (dataless) leggerlo bloccherebbe tutto: si salta
    if [ -f "$OLD" ] && ! ls -lO "$OLD" 2>/dev/null | grep -q dataless; then CFG="$OLD"; fi
  fi
  if [ -n "$CFG" ]; then cp "$CFG" "$TMP/p/config.json" && echo "-> Impostazioni recuperate"; else echo "-> Uso le impostazioni standard"; fi
  mkdir -p "$DEST" && cp -R "$TMP/p/." "$DEST/" || { echo "Non riesco a scrivere in $DEST"; return 1; }
  chmod +x "$DEST/"*.command; rm -rf "$TMP"
  rm -f "$VENV/.icona-creata2"
  if [ ! -x "$VENV/bin/python" ]; then echo "-> Mancano i motori: parte l'installazione completa"; open "$DEST/Installa PesLab.command"; return 0; fi
  if [ ! -d "$ICLOUD/PesLab" ]; then
    echo; echo "ATTENZIONE: in iCloud Drive non c'è la cartella PesLab con i brani."
    echo "Accetta prima l'invito alla cartella condivisa, poi apri «Avvia PesLab.command» in: $DEST"
    open "$DEST"; return 0
  fi
  echo "-> Avvio PesLab"; open "$DEST/Avvia PesLab.command"
  echo "Fatto. Il programma ora è in: $DEST"
}
main
