#!/usr/bin/env python3
"""PesLab — server locale del Trio Pes Band.

Serve l'app nel browser e fa il lavoro pesante sul computer:
scaricamento da YouTube (yt-dlp), separazione in 6 tracce con IA (Demucs),
trascrizione dei testi (faster-whisper). L'archivio dei brani sta in una
cartella (di default "PesLab" dentro iCloud Drive) condivisa tra Mac e PC.
"""
import argparse, json, os, queue, re, shutil, socket, subprocess, sys, tempfile, threading, time, traceback, uuid, webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, unquote

# Avviato con l'icona (pythonw, senza finestra nera): i messaggi vanno in un file
# e i programmi esterni (ffmpeg…) non devono aprire finestre
os.environ.setdefault("PYTHONUTF8", "1")
WINDOWLESS = sys.stdout is None or os.path.basename(sys.executable).lower().startswith("pythonw")
if WINDOWLESS:
    _lp = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(sys.executable))), "peslab.log")
    try:
        if os.path.exists(_lp) and os.path.getsize(_lp) > 5_000_000:
            os.replace(_lp, _lp + ".1")
        sys.stdout = sys.stderr = open(_lp, "a", encoding="utf-8", buffering=1)
    except OSError:
        sys.stdout = sys.stderr = open(os.devnull, "w")
    if os.name == "nt":
        _Popen = subprocess.Popen
        class _QuietPopen(_Popen):
            def __init__(self, *a, **k):
                k["creationflags"] = k.get("creationflags", 0) | 0x08000000   # CREATE_NO_WINDOW
                super().__init__(*a, **k)
        subprocess.Popen = _QuietPopen

VERSION = "2027.01.02.3"
# torch e faster-whisper portano due copie di OpenMP: su Mac Intel senza questo il programma si chiude
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
os.environ.setdefault("OMP_NUM_THREADS", str(max(1, (os.cpu_count() or 2) // 2)))
HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(HERE, "config.json")
DEFAULT_CFG = {
    "porta": 8777,
    "archivio": "",                      # vuoto = cartella "PesLab" in iCloud Drive
    "modello_separazione": "htdemucs_6s",  # voce, batteria, basso, chitarra, piano, altri
    "modello_testi": "small",            # tiny / base / small / medium
    "trascrivi_testi_automaticamente": True,
    "aggiornamenti_repo": "SmartSrConf/peslab",   # repository GitHub con le nuove versioni
    "separazione_cloud": "",                       # codice Replicate (r8_...): separa su Internet
    "aggiornamenti_token": "",                     # solo se il repository è privato
}
STEM_ORDER = ["vocals", "drums", "bass", "guitar", "piano", "other"]
AUDIO_EXT = {".mp3", ".m4a", ".wav", ".flac", ".ogg", ".aac", ".aif", ".aiff", ".mp4", ".opus", ".webm"}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def load_cfg():
    cfg = dict(DEFAULT_CFG)
    try:
        with open(CFG_PATH, encoding="utf-8-sig") as f:   # -sig: il Blocco note di Windows aggiunge il BOM
            cfg.update(json.load(f))
    except FileNotFoundError:
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
    except Exception as e:
        log("config.json non valido, uso i valori standard:", e)
    return cfg


def icloud_root():
    home = os.path.expanduser("~")
    for c in (os.path.join(home, "Library", "Mobile Documents", "com~apple~CloudDocs"),
              os.path.join(home, "iCloudDrive"), os.path.join(home, "iCloud Drive")):
        if os.path.isdir(c):
            return c
    return None


def library_dir(cfg):
    if cfg.get("archivio"):
        p = os.path.expanduser(cfg["archivio"])
    else:
        root = icloud_root()
        p = os.path.join(root, "PesLab") if root else os.path.join(HERE, "Archivio")
    os.makedirs(p, exist_ok=True)
    return p


CFG = load_cfg()
LIB = None
JOBS = {}            # id -> {"fase", "progress", "msg"} (solo in memoria, non sincronizzato)
Q = queue.PriorityQueue()   # 0 = richiesto da voi, 1 = lavori di fondo (riparazioni, riprese)
YQ = queue.Queue()          # download da YouTube: corsia separata, non aspettano le separazioni
_qn = [0]
LOCK = threading.Lock()
_device = None


def ffmpeg():
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def device():
    global _device
    if _device is None:
        _device = "cpu"
        try:
            import torch
            if torch.cuda.is_available():
                _device = "cuda"
            elif getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
                _device = "mps"
        except Exception:
            pass
    return _device


# ---------- archivio ----------
def song_dir(sid):
    # accetta anche nomi con lettere accentate (es. "più"), ma niente percorsi
    if not sid or sid.startswith(".") or "/" in sid or "\\" in sid or ".." in sid:
        raise ValueError("id non valido")
    return os.path.join(LIB, sid)


SF_DATALESS = 0x40000000   # macOS: file presente solo in iCloud, non ancora scaricato
_asked = set()


def dataless(path):
    try:
        return bool(getattr(os.stat(path), "st_flags", 0) & SF_DATALESS)
    except OSError:
        return False


def ask_download(path):
    """Chiede a iCloud (Mac) di scaricare il file/cartella, senza aspettare."""
    if sys.platform != "darwin" or path in _asked:
        return
    _asked.add(path)
    try:
        subprocess.Popen(["brctl", "download", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def offline_state(ids):
    """Quanti brani sono davvero sul disco di questo computer e quanto manca da scaricare."""
    import plistlib
    out, miss, left = [], [], 0
    for i in ids:
        d = os.path.join(LIB, os.path.basename(str(i)))
        if not i or not os.path.isdir(d): continue
        need = 0
        for root, _, files in os.walk(d):
            for n in files:
                p = os.path.join(root, n)
                try:
                    if n.startswith(".") and n.endswith(".icloud"):       # segnaposto dei macOS fino a Ventura
                        try:
                            with open(p, "rb") as f: need += int(plistlib.load(f).get("NSURLFileSizeKey") or 1)
                        except Exception: need += 1
                    elif dataless(p): need += max(1, os.path.getsize(p))
                except OSError: pass
        (miss if need else out).append(os.path.basename(d)); left += need
    return {"tot": len(out) + len(miss), "pronti": len(out), "mancano": miss, "byte": left, "libero": shutil.disk_usage(LIB).free}


def offline_get(ids):
    for i in ids:
        d = os.path.join(LIB, os.path.basename(str(i)))
        if os.path.isdir(d):
            try: subprocess.run(["brctl", "download", d], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
            except Exception as e: log("Download da iCloud:", i, e)


def read_json(path, default=None):
    if dataless(path):     # leggerlo bloccherebbe PesLab finché iCloud non lo scarica
        ask_download(path)     # solo questo file: mai la cartella, che contiene anche l'audio
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def write_json(path, data):
    # scrittura diretta: iCloud per Windows tratta i "rinomina" come conflitti e crea copie "info 2.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


def setlists_waiting():
    """True se le scalette esistono ma iCloud non le ha ancora portate qui: non vanno né mostrate vuote né riscritte."""
    sp = os.path.join(LIB, "scalette.json")
    if dataless(sp) or os.path.exists(os.path.join(LIB, ".scalette.json.icloud")):
        return True
    if os.path.exists(sp):
        try:
            with open(sp, encoding="utf-8") as f:
                return not isinstance(json.load(f), dict)
        except Exception:
            return True      # file arrivato a metà
    try:
        names = [n for n in os.listdir(LIB) if not n.startswith(".") and n != PHONE_DIR]
    except OSError:
        return True
    for n in names:          # manca del tutto: normale in un archivio nuovo, non se i brani stanno ancora arrivando
        d = os.path.join(LIB, n)
        if dataless(d) or dataless(os.path.join(d, "info.json")) or os.path.exists(os.path.join(d, ".info.json.icloud")):
            return True
    return False


def repair_conflicts(d):
    """iCloud può lasciare 'nome 2.json', 'nome 3.json' al posto di 'nome.json': tiene la copia più recente."""
    try:
        names = os.listdir(d)
    except OSError:
        return
    for base in ("info", "analysis", "lyrics", "markers", "scalette"):
        cands = [n for n in names if re.fullmatch(re.escape(base) + r"( \d+)?\.json", n)]
        if not cands or cands == [base + ".json"]:
            continue
        if any(dataless(os.path.join(d, n)) for n in cands):
            continue
        good = []
        for n in cands:
            if read_json(os.path.join(d, n)) is not None:
                good.append(n)
        if not good:
            continue
        best = max(good, key=lambda n: os.path.getmtime(os.path.join(d, n)))
        if base == "info":   # unisce i campi: la copia più recente vince, le altre completano
            merged = {}
            for n in sorted(good, key=lambda n: os.path.getmtime(os.path.join(d, n))):
                merged.update({k: v for k, v in read_json(os.path.join(d, n)).items() if v not in (None, [], "")})
            data = merged
        else:
            data = read_json(os.path.join(d, best))
        write_json(os.path.join(d, base + ".json"), data)
        for n in cands:
            if n != base + ".json":
                try: os.remove(os.path.join(d, n))
                except OSError: pass


def info_path(sid):
    return os.path.join(song_dir(sid), "info.json")


def get_info(sid):
    return read_json(info_path(sid), None)


def set_info(sid, **kw):
    ip = info_path(sid)
    if dataless(ip):
        ask_download(ip)
        raise RuntimeError("scheda non ancora scaricata da iCloud")
    with LOCK:
        inf = get_info(sid)
        if inf is None and os.path.exists(ip) and os.path.getsize(ip) > 0:
            raise RuntimeError("scheda non leggibile")      # non sovrascrivere una scheda che non si riesce a leggere
        inf = inf or {"id": sid}
        inf.update(kw)
        write_json(info_path(sid), inf)
        return inf


def slug(s):
    import unicodedata
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()   # "più" -> "piu"
    s = re.sub(r"[^\w\s-]", "", s).strip().lower()
    s = re.sub(r"[\s_-]+", "-", s)[:50].strip("-")
    return s or "brano"


JUNK = re.compile(r"\s*[\[(](?:\s*ezmp3\.cc\s*|official\s*(?:music\s*)?(?:video|audio)|video\s*ufficiale|videoclip\s*ufficiale|lyric\s*video|official\s*lyric\s*video|audio|lyrics?(?:\s*video)?|testo|hd|hq|4k|visualizer|videoclip)[\])]\s*", re.I)


def clean_title(t):
    return re.sub(r"\s{2,}", " ", JUNK.sub(" ", t or "")).strip(" -_") or (t or "").strip()


def split_artist(title, artist=""):
    """'Vasco Rossi - Ormai è tardi' -> ('Ormai è tardi', 'Vasco Rossi')"""
    title = clean_title(title)
    if not artist:
        m = re.match(r"^\s*(?:\(tab\)\s*)?(?:N[°'’ ]*\s*\d+\s*|0\d\s*[-._)]*\s*)?(.+?)\s+[-–—]\s+(.+)$", title)
        if m:
            return m.group(2).strip(), m.group(1).strip()
    return title, (artist or "").strip()


def probe_tags(path):
    if dataless(path):
        ask_download(path); return "", ""
    try:
        r = subprocess.run([ffmpeg(), "-hide_banner", "-i", path], capture_output=True, text=True, errors="ignore", timeout=60)
        tags = {}
        for k, v in re.findall(r"^\s{2,}(title|artist|album_artist)\s*:\s*(.+)$", r.stderr, re.M | re.I):
            tags.setdefault(k.lower(), v.strip())
        return tags.get("title", ""), tags.get("artist") or tags.get("album_artist", "")
    except Exception:
        return "", ""


def fill_artist(sid, fallback_title):
    """Titolo e autore dai tag del file, altrimenti da 'Autore - Titolo' nel nome."""
    inf = get_info(sid) or {}
    t, a = ("", "")
    if inf.get("original"):
        t, a = probe_tags(os.path.join(song_dir(sid), inf["original"]))
    title, artist = split_artist(t or fallback_title, a)
    set_info(sid, title=title, artist=artist)


def backfill_artists():
    for s in list_songs():
        if "artist" in s or s.get("pending"):
            continue
        try:
            if s.get("source") == "youtube" or not s.get("original"):
                title, artist = split_artist(s.get("title", ""))
                set_info(s["id"], title=title, artist=artist)
            else:
                fill_artist(s["id"], s.get("title", ""))
        except Exception as e:
            log("Autore non ricavato per", s.get("title"), e)


def new_song(title, source):
    sid = slug(title) + "-" + uuid.uuid4().hex[:6]
    os.makedirs(os.path.join(LIB, sid), exist_ok=True)
    set_info(sid, id=sid, title=title, source=source, created=time.time(), status="in coda", stems=[], original=None, host=socket.gethostname())
    return sid


REPAIR_LOCK = threading.Lock()


def repair_info(name, d, inf):
    """Ricostruisce una scheda rimasta incompleta partendo dai file presenti nella cartella."""
    with REPAIR_LOCK:
        cur = read_json(os.path.join(d, "info.json")) or {}
        if cur.get("original"):
            return cur                  # già riparata da un'altra richiesta
        return _repair_info(name, d, inf)


def _repair_info(name, d, inf):
    try:
        files = os.listdir(d)
    except OSError:
        return None
    orig = next((f for f in files if f.startswith("original.") and os.path.splitext(f)[1].lower() in AUDIO_EXT), None)
    if not orig:
        return None
    op = os.path.join(d, orig)
    if dataless(op):
        ask_download(op); return None
    sd = os.path.join(d, "stems")
    stems = sorted([f for f in os.listdir(sd) if f.endswith(".mp3")], key=lambda x: STEM_ORDER.index(x[:-4]) if x[:-4] in STEM_ORDER else 99) if os.path.isdir(sd) else []
    t, a = probe_tags(op)
    base = inf.get("title") or name
    if not t:   # titolo ricavato dal nome della cartella: toglie numero di traccia e codice YouTube
        base = re.sub(r"\s+(?=[a-z0-9]*\d)[a-z0-9]{11}$", "", base.replace("-", " ")).strip()
        base = re.sub(r"\s*ezmp3\s*cc\b", "", base, flags=re.I).strip()
        rest = re.sub(r"^\d{1,2}\s+", "", base)
        if rest != base and len(rest.split()) >= 2:
            base = rest
        base = base[:1].upper() + base[1:]
    title, artist = split_artist(t or base, a or inf.get("artist") or "")
    new = dict(inf, id=name, title=title, artist=artist, original=orig, source=inf.get("source") or "file",
               created=inf.get("created") or os.path.getmtime(op), stems=stems,
               status="pronto" if len(stems) >= 4 else "in coda", host=socket.gethostname(), riparato=True)
    write_json(os.path.join(d, "info.json"), new)
    log("Scheda riparata:", title, "-", artist or "(senza autore)")
    if len(stems) < 4:
        enqueue("separa", name, prio=1)
    return new


def list_songs():
    out = []
    for name in os.listdir(LIB):
        d = os.path.join(LIB, name)
        if not os.path.isdir(d) or name.startswith(".") or name == PHONE_DIR:
            continue
        try:
            if not os.listdir(d):
                # cartella vuota (resto di un'importazione fallita): la toglie se ha più di 10 minuti
                if time.time() - os.path.getmtime(d) > 600:
                    try: os.rmdir(d)
                    except OSError: pass
                continue
        except OSError:
            continue
        repair_conflicts(d)
        ip = os.path.join(d, "info.json")
        inf = read_json(ip)
        if not inf:
            if dataless(ip) or not os.path.exists(ip):
                # cartella sincronizzata ma scheda non ancora scaricata da iCloud: mostra un segnaposto
                nice = re.sub(r"-[0-9a-f]{6}$", "", name).replace("-", " ").strip().capitalize()
                out.append({"id": name, "title": nice, "status": "in arrivo da iCloud", "pending": True, "created": 0, "stems": []})
            continue
        if not inf.get("original") and name not in JOBS:
            inf = repair_info(name, d, inf) or inf
        sd = os.path.join(d, "stems")
        if os.path.isdir(sd) and name not in JOBS and (len(inf.get("stems") or []) < 6 or inf.get("status") != "pronto"):
            st_ = sorted([f for f in os.listdir(sd) if f.endswith(".mp3")], key=lambda x: STEM_ORDER.index(x[:-4]) if x[:-4] in STEM_ORDER else 99)
            if len(st_) >= 4 and (inf.get("status") != "pronto" or len(st_) > len(inf.get("stems") or [])):
                try: inf = set_info(name, stems=st_, status="pronto", error=None)      # anche se prima iCloud ne aveva portate solo alcune
                except RuntimeError: pass
        j = JOBS.get(name)
        if j:
            inf = dict(inf, job=j)
        inf["lyrics"] = os.path.exists(os.path.join(d, "lyrics.json"))
        an = read_json(os.path.join(d, "analysis.json")) or {}
        inf["bpm"] = an.get("bpm"); inf["key"] = an.get("key"); inf["dur"] = an.get("dur") or inf.get("duration")
        out.append(inf)
    out.sort(key=lambda x: -(x.get("created") or 0))
    return out


PHONE_DIR = "Per iPhone"
PHONE_ONE = "Brani singoli"
PHONE = {"tot": 0, "fatti": 0, "ora": "", "errori": []}
PHQ = queue.Queue()


_phone_slow = 0


def phone_fetch(paths, dest):
    """Copia le tracce in locale; se sono ancora nella nuvola non aspetta all'infinito: il download continua in sottofondo."""
    global _phone_slow
    err = []
    def go():
        try:
            for p in paths:
                if os.path.exists(p): shutil.copyfile(p, os.path.join(dest, os.path.basename(p)))
        except Exception as e: err.append(e)
    t = threading.Thread(target=go, daemon=True); t.start()
    t.join(60 if _phone_slow < 2 else 10)
    if t.is_alive():
        _phone_slow += 1
        raise RuntimeError("tracce in arrivo da iCloud")
    if err: raise RuntimeError("tracce in arrivo da iCloud (%s)" % type(err[0]).__name__)
    _phone_slow = 0


def phone_sig(sid, inf, semi, tempo):
    d = song_dir(sid)
    mt = lambda *p: int(os.path.getmtime(os.path.join(d, *p))) if os.path.exists(os.path.join(d, *p)) else 0
    return "2|%s|%s|%s|%s|%d|%d|%d" % (inf.get("title"), inf.get("artist"), semi or 0, tempo or 1, mt("stems", "vocals.mp3"), mt("lyrics.json"), mt("analysis.json"))


_phone_tried = {}


def phone_refresh():
    """Le scalette già preparate per l'iPhone si rifanno da sole quando cambiano brani, testi, accordi o tonalità."""
    import struct
    root = os.path.join(LIB, PHONE_DIR)
    if os.name != "nt" or not os.path.isdir(root) or PHONE["fatti"] < PHONE["tot"] or setlists_waiting(): return
    pls = {(x.get("nome") or "").strip(): x for x in (read_json(os.path.join(LIB, "scalette.json")) or {}).get("scalette", [])}
    for n in os.listdir(root):
        if not (n.startswith("Scaletta ") and n.endswith(".peslab")): continue
        with open(os.path.join(root, n), "rb") as f:
            if f.read(8) != b"PESLABS\n": continue
            h = json.loads(f.read(struct.unpack("<I", f.read(4))[0]))
        pl = pls.get((h.get("nome") or "").strip())
        if not pl or any(b.get("id") in JOBS for b in pl.get("brani", [])): continue
        want, brani = [], []
        for b in pl.get("brani", []):
            inf = get_info(b.get("id") or "") if b.get("id") else None
            if not inf or inf.get("status") != "pronto" or len(inf.get("stems") or []) < 4: continue
            brani.append({"id": b["id"], "semi": b.get("semi") or 0, "tempo": b.get("tempo") or 1})
            want.append(phone_sig(b["id"], inf, b.get("semi"), b.get("tempo")))
        if not want or want == [b.get("sig") for b in h.get("brani", [])] or _phone_tried.get(n) == want: continue
        _phone_tried[n] = want
        log("La scaletta «%s» è cambiata: aggiorno il file per l'iPhone." % h["nome"])
        PHONE.update(tot=len(brani) + 1, fatti=0, errori=[])
        for b in brani: PHQ.put(b)
        PHQ.put({"lista": h["nome"], "ids": [b["id"] for b in brani]})
        return


def phone_file(sid, semi=0, tempo=1):
    """Un solo file leggero (voce mono 64k + base 128k + testo e accordi) per il lettore dell'iPhone."""
    import struct
    d = song_dir(sid); inf = get_info(sid) or {}
    sd = os.path.join(d, "stems")
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", " - ".join(x for x in (inf.get("title"), inf.get("artist")) if x))
    name = (re.sub(r"\s+", " ", name).strip(" .")[:90] or "brano") + " " + sid[-6:]
    out = os.path.join(LIB, PHONE_DIR, PHONE_ONE); os.makedirs(out, exist_ok=True)
    dst = os.path.join(out, name + ".peslab")
    names = [f for f in (inf.get("stems") or []) if f.endswith(".mp3")]
    if "vocals.mp3" not in names or len(names) < 2:
        raise RuntimeError("tracce non ancora separate")
    src = [os.path.join(sd, n) for n in names]
    # già pronto e niente di cambiato: si riusa
    sig = phone_sig(sid, inf, semi, tempo)
    old_parts = None
    if os.path.exists(dst) and not dataless(dst):
        try:
            with open(dst, "rb") as f:
                f.seek(8); n = struct.unpack("<I", f.read(4))[0]
                h = json.loads(f.read(n))
                if h.get("sig") == sig: return dst
                if h["sig"].rsplit("|", 3)[1] == sig.rsplit("|", 3)[1]: old_parts = [f.read(k) for k in h["parti"]]
        except Exception: pass
    need = src + [os.path.join(d, n) for n in ("lyrics.json", "analysis.json")]
    for i in range(60):                       # su Mac: aspetta che iCloud porti i file (max 5 minuti)
        miss = [p for p in need if dataless(p)]
        if not miss: break
        for p in miss: ask_download(p)
        time.sleep(5)
    else:
        raise RuntimeError("tracce ancora su iCloud")
    tmp = tempfile.mkdtemp(prefix="peslab-iphone-")
    try:
        phone_fetch(need[len(src):] if old_parts else need, tmp)
        src = [os.path.join(tmp, n) for n in names]
        an = read_json(os.path.join(tmp, "analysis.json")) or {}
        v, b = os.path.join(tmp, "v.mp3"), os.path.join(tmp, "b.mp3")
        run = lambda *a: subprocess.run([ffmpeg(), "-y", "-loglevel", "error", *a], check=True, timeout=300, stdin=subprocess.DEVNULL)
        if not old_parts:
            run("-i", os.path.join(tmp, "vocals.mp3"), "-af", "volume=0.9", "-ac", "1", "-ar", "44100", "-b:a", "56k", v)
            rest = [p for p in src if not p.endswith("vocals.mp3")]
            ins = [x for p in rest for x in ("-i", p)]
            run(*ins, "-filter_complex", "".join("[%d:a]" % i for i in range(len(rest))) + "amix=inputs=%d:duration=longest:normalize=0,volume=0.9[m]" % len(rest),
                "-map", "[m]", "-ac", "2", "-ar", "44100", "-b:a", "96k", b)
        parts = old_parts or [open(p, "rb").read() for p in (v, b)]
        head = json.dumps({"id": sid, "sig": sig, "title": inf.get("title"), "artist": inf.get("artist"), "semi": semi, "tempo": tempo,
                           "analisi": {k: an.get(k) for k in ("bpm", "beats", "chords", "key", "dur")}, "testo": read_json(os.path.join(tmp, "lyrics.json")),
                           "parti": [len(x) for x in parts]}, ensure_ascii=False).encode("utf-8")
        t = os.path.join(tmp, "x")
        with open(t, "wb") as f:
            f.write(b"PESLAB1\n" + struct.pack("<I", len(head)) + head)
            for x in parts: f.write(x)
        shutil.copyfile(t, dst)
        log("Pronto per iPhone:", name, "%.1f MB" % (os.path.getsize(t) / 1e6))
        return dst
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def phone_list(nome, files):
    """Tutta la scaletta in un file solo: sull'iPhone basta sceglierne uno."""
    import struct
    songs = []
    for p in files:
        with open(p, "rb") as f:
            f.seek(8); n = struct.unpack("<I", f.read(4))[0]; h = json.loads(f.read(n))
        songs.append({"id": h["id"], "sig": h["sig"], "title": h["title"], "artist": h["artist"], "len": os.path.getsize(p)})
    head = json.dumps({"nome": nome, "fatto": int(time.time()), "brani": songs}, ensure_ascii=False).encode("utf-8")
    root = os.path.join(LIB, PHONE_DIR)
    fd, t = tempfile.mkstemp(prefix="peslab-"); os.close(fd)
    try:
        with open(t, "wb") as f:
            f.write(b"PESLABS\n" + struct.pack("<I", len(head)) + head)
            for p in files:
                with open(p, "rb") as g: shutil.copyfileobj(g, f, 1 << 20)
        for n in os.listdir(root):              # brani singoli lasciati qui dalla prima versione
            q = os.path.join(root, n)
            if n.endswith(".peslab") and os.path.isfile(q) and not dataless(q):
                with open(q, "rb") as g: old = g.read(8) == b"PESLAB1\n"
                if old: os.remove(q)
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", nome).strip(" .") or "Scaletta"
        shutil.copyfile(t, os.path.join(root, "Scaletta " + name + ".peslab"))
        log("Scaletta pronta per iPhone:", nome, len(files), "brani, %.0f MB" % (os.path.getsize(t) / 1e6))
    finally:
        os.remove(t)


def phone_worker():
    done = {}
    while True:
        b = PHQ.get()
        if b.get("lista"):
            PHONE["ora"] = "scaletta " + b["lista"]
            try:
                files = [done[i] for i in b["ids"] if i in done]
                if files: phone_list(b["lista"], files)
            except Exception as e:
                log("Per iPhone, scaletta:", e); PHONE["errori"].append("scaletta: " + str(e)[:80])
            done = {}; PHONE["fatti"] += 1; PHONE["ora"] = ""
            continue
        PHONE["ora"] = (get_info(b["id"]) or {}).get("title") or b["id"]
        try: done[b["id"]] = phone_file(b["id"], b.get("semi") or 0, b.get("tempo") or 1)
        except Exception as e:
            log("Per iPhone:", PHONE["ora"], e)
            PHONE["errori"].append(PHONE["ora"] + ": " + str(e)[:80])
        PHONE["fatti"] += 1
        if PHQ.empty(): PHONE["ora"] = ""


_import_failed = set()


def import_loose_files():
    """MP3 messi direttamente nella cartella dell'archivio diventano brani."""
    for name in os.listdir(LIB):
        p = os.path.join(LIB, name)
        ext = os.path.splitext(name)[1].lower()
        if name.startswith(".") or not os.path.isfile(p) or ext not in AUDIO_EXT:
            continue
        if time.time() - os.path.getmtime(p) < 30:   # ancora in copia/sincronizzazione
            continue
        if name in _import_failed or dataless(p):
            if dataless(p): ask_download(p)
            continue
        claimed = p + ".peslab-" + socket.gethostname()
        try:
            os.rename(p, claimed)                    # l'altro computer potrebbe prenderlo per primo
        except OSError:
            continue
        sid = None
        try:
            sid = new_song(os.path.splitext(name)[0], "file")
            shutil.move(claimed, os.path.join(song_dir(sid), "original" + ext))
            set_info(sid, original="original" + ext)
            fill_artist(sid, os.path.splitext(name)[0])
            enqueue("separa", sid)
            log("Importato", name)
        except Exception as e:
            log("Importazione non riuscita per", name, "-", e)
            _import_failed.add(name)
            try:
                if os.path.exists(claimed): os.rename(claimed, p)
                if sid and not os.listdir(song_dir(sid)): os.rmdir(song_dir(sid))
            except Exception:
                pass


# ---------- lavori ----------
def enqueue(kind, sid, prio=0, **kw):
    if sid in JOBS and kind != "testi":
        return                          # già in coda: niente lavori doppi
    JOBS[sid] = {"fase": "in coda", "progress": 0, "tipo": kind}
    if kind == "youtube":
        YQ.put((sid, kw))
    else:
        _qn[0] += 1
        Q.put((prio, _qn[0], kind, sid, kw))


def yt_worker():
    while True:
        sid, kw = YQ.get()
        try:
            do_youtube(sid, kw["url"])
            JOBS.pop(sid, None)
            enqueue("separa", sid, prio=0)
        except Exception as e:
            traceback.print_exc()
            msg = str(e)
            if "Sign in" in msg or "confirm" in msg.lower(): msg = "YouTube ha bloccato il download di questo video (richiede accesso)."
            elif "Requested format is not available" in msg: msg = "YouTube non ha dato l'audio di questo video: riprova tra qualche minuto."
            elif "Unsupported URL" in msg or "is not a valid URL" in msg: msg = "Link non valido."
            try: set_info(sid, status="errore", error=msg[:400])
            except Exception: pass
            JOBS.pop(sid, None)
        YQ.task_done()


def job_update(sid, fase=None, progress=None, msg=None):
    j = JOBS.setdefault(sid, {})
    if fase is not None: j["fase"] = fase
    if progress is not None: j["progress"] = round(progress, 3)
    if msg is not None: j["msg"] = msg


def chord_types(ch, C, B, bounds):
    """Aggiunge settime, sus, diminuiti e basso agli accordi maggiori/minori già trovati (r, q restano la versione «facile»)."""
    import numpy as np
    seg, med = [], {}
    for c in ch:
        if not c["c"]: seg.append(None); continue
        i = [k for k in range(len(C)) if bounds[k] >= c["t0"] - .01 and bounds[k + 1] <= c["t1"] + .01]
        if not i: seg.append(None); continue
        r, q = c["c"]["r"], c["c"]["q"]
        v = np.roll(C[i].mean(0), -r); third = 3 if q else 4
        v = v / (np.mean([v[0], v[third], v[7]]) + 1e-9)
        seg.append((i, v)); med.setdefault((r, q), []).append(v)
    med = {k: np.median(v, axis=0) for k, v in med.items() if len(v) > 2}
    for c, s in zip(ch, seg):
        if not s: continue
        (i, v), r, q = s, c["c"]["r"], c["c"]["q"]
        m = med.get((r, q)); w = v if m is None else .65 * v + .35 * m      # lo stesso accordo tende a tornare uguale nel brano
        third = 3 if q else 4; e = None
        if q and v[6] > .75 and v[6] > 1.5 * v[7]: e = "m7b5" if w[10] > .3 else "dim"
        elif v[5] > .7 and v[third] < .35 * v[5] and v[7] > .4: e = "sus4"
        elif v[2] > .8 and v[third] < .3 * v[2] and v[7] > .4: e = "sus2"
        elif w[10] > .3 and v[10] > .22: e = "7"
        elif not q and w[11] > .5 and v[11] > .42: e = "maj7"
        if e: c["c"]["e"] = e
        if len(i) >= 2:                         # basso diverso dalla fondamentale, stabile per quasi tutto l'accordo
            top = B[i].argmax(1); ok = B[i].max(1) > .5
            if ok.sum() >= 2:
                n = np.bincount(top[ok], minlength=12); b = int(n.argmax())
                if (b - r) % 12 in (third, 7, 10, 2) and n[b] >= .75 * len(i) and B[i][:, r].mean() < .35: c["c"]["b"] = b
    return ch


def chords_child(folder, old, out):
    """Battiti, accordi e tonalità dalle tracce separate (senza voce; la batteria serve solo per i battiti)."""
    import numpy as np
    SR = 22050
    def pcm(p):
        r = subprocess.run([ffmpeg(), "-v", "error", "-i", p, "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"], stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, check=True, timeout=300)
        return np.frombuffer(r.stdout, np.float32)
    def spec(x,N,hop,T):
        w=np.hanning(N).astype(np.float32); y=np.pad(x,(N//2,N)); out=np.zeros((T,N//2+1),np.float32)
        for a in range(0,T,512):
            idx=np.arange(a,min(T,a+512))
            fr=np.stack([y[i*hop:i*hop+N] if i*hop+N<=len(y) else np.zeros(N,np.float32) for i in idx])
            out[idx]=np.abs(np.fft.rfft(fr*w,axis=1))
        return out
    def tuning(S,N):
        f=np.arange(S.shape[1])*SR/N; m=S.mean(0); k=np.where((f>150)&(f<1500))[0]
        fr=S[::4]; best=[]
        a,b,c=fr[:,k-1],fr[:,k],fr[:,k+1]; pk=(b>a)&(b>c)&(b>np.percentile(b,95))
        d=0.5*(a-c)/(a-2*b+c+1e-9); ff=(k+np.clip(d,-.5,.5))*SR/N; ff=ff[pk]; w=b[pk]
        mid=69+12*np.log2(ff/440); return float(np.angle(np.sum(w*np.exp(2j*np.pi*mid)))/(2*np.pi))
    LO,HI=28,100
    def pitchmat(N,tune):
        """bin -> 3 fasce per semitono"""
        f=np.arange(1,N//2+1)*SR/N; m=69+12*np.log2(f/440)-tune
        P=np.arange(LO,HI); W=np.zeros((N//2+1,len(P)),np.float32); W[1:]=np.exp(-.5*((m[:,None]-P)/.28)**2); W[W<.02]=0
        return W/np.maximum(W.sum(0),1e-9)
    def nnls_act(V,it=60):
        """V: seg x semitoni -> attivazione note, togliendo le armoniche"""
        K=V.shape[1]; D=np.zeros((K,K),np.float32)
        for h in range(1,9):
            s=12*np.log2(h); i=int(np.floor(s)); fr=s-i
            for p in range(K):
                if p+i<K: D[p,p+i]+=(1-fr)*.7**(h-1)
                if p+i+1<K and fr>.02: D[p,p+i+1]+=fr*.7**(h-1)
        A=np.maximum(V@D.T,1e-6); DD=D@D.T; VD=V@D.T
        for _ in range(it): A*=VD/(A@DD+1e-6+.02)
        return A
    def chords(paths,beats,dur,verbose=0,pc=2.0,bw=.35):
        x={k:pcm(p) for k,p in paths.items()}; n=max(map(len,x.values())); x={k:np.pad(v,(0,n-len(v))) for k,v in x.items()}
        N,hop=8192,1024; T=n//hop+1
        har=x['guitar']+x['piano']+x['other']; S=spec(har,N,hop,T); Sb=spec(x['bass'],N,hop,T)
        tu=tuning(S,N); W=pitchmat(N,tu); 
        Q=np.log1p(S@W*2); QB=(Sb@W)
        b=np.asarray(beats); bounds=np.concatenate([[0],b[b>.05],[dur]]) if len(b) else np.arange(0,dur,.6)
        fr=np.clip((bounds*SR/hop).round().astype(int),0,T-1); seg=[(fr[i],max(fr[i]+1,fr[i+1])) for i in range(len(fr)-1)]
        V=np.stack([Q[a:c].mean(0) for a,c in seg]); VB=np.stack([QB[a:c].mean(0) for a,c in seg])
        # sbiancamento
        k=np.ones(19)/19; mu=np.stack([np.convolve(np.pad(v,9,'edge'),k,'valid') for v in V]); V=np.maximum(V-mu*.9,0)
        A=nnls_act(V); P=np.arange(LO,HI); wt=np.exp(-.5*((P-60)/11.)**2)
        C=np.zeros((len(seg),12)); B=np.zeros((len(seg),12)); AB=nnls_act(VB/(VB.max()+1e-9)*10); wb=np.where(P<55,1,.1)*1.
        for i,p in enumerate(P): C[:,p%12]+=A[:,i]*wt[i]; B[:,p%12]+=AB[:,i]*wb[i]
        e=np.array([np.sqrt((har[a*hop:c*hop]**2).mean()) if c>a else 0 for a,c in seg]); eb=np.array([np.sqrt((x['bass'][a*hop:c*hop]**2).mean()) for a,c in seg])
        C/=np.linalg.norm(C,axis=1,keepdims=True)+1e-6; B/=B.max(1,keepdims=True)+1e-6
        B*=np.minimum(1,eb/(np.median(eb)+1e-9)/.3)[:,None]
        return dict(C=C,B=B,e=e,eb=eb,bounds=bounds,tu=tu)
    def decode(d,phase,pc=2.0,bw=.35,key=1.0):
        C,B,e,eb,bounds=d['C'],d['B'],d['e'],d['eb'],d['bounds']; n=len(C)
        lab=[];M=[]
        for q,iv in ((0,(0,4,7)),(1,(0,3,7))):
            for r in range(12):
                v=np.zeros(12); v[[(r+i)%12 for i in iv]]=1; v/=np.linalg.norm(v); lab.append((r,q)); M.append(v)
        M=np.array(M); em=10*(C@M.T); 
        for s,(r,q) in enumerate(lab): em[:,s]+=10*bw*(B[:,r]+.35*B[:,(r+7)%12]+.35*B[:,(r+(3 if q else 4))%12]-.0)
        quiet=(e<np.median(e)*.04)&(eb<np.median(eb)*.05); 
        def vit(em):
            K=em.shape[1]; prev=em[0].copy(); bk=[]
            for i in range(1,n):
                j=int(prev.argmax()); ph=(i-1-phase)%4; c=pc*{0:.75,2:1.0}.get(ph,1.5); sw=prev[j]-c; stay=prev>=sw; bk.append(np.where(stay,np.arange(K),j)); prev=np.where(stay,prev,sw)+em[i]
            p=[int(prev.argmax())]
            for b in bk[::-1]: p.append(int(b[p[-1]]))
            return p[::-1]
        p=vit(em)
        # tonalità dagli accordi trovati, poi seconda passata che favorisce gli accordi della tonalità
        dur=np.diff(bounds); h=np.zeros(24); 
        for i,s in enumerate(p): h[s]+=dur[i]
        ends=[i for i in range(n) if not quiet[i]]; ends=[ends[min(2,len(ends)-1)],ends[-min(3,len(ends))]] if ends else []
        best=max(((sum(h[(r+o)%12+12*q]*w for o,q,w in ((0,0,1.2),(2,1,1),(4,1,1),(5,0,1),(7,0,1.1),(9,1,1.1),(4,0,.5),(2,0,.4),(10,0,.4),(5,1,.3)))+.12*h.sum()*sum(p[i]==r or p[i]==(r+9)%12+12 for i in ends)/2,r) for r in range(12)))
        R=best[1]; bon=np.full(24,-1.); 
        for o,q,w in ((0,0,0),(2,1,0),(4,1,0),(5,0,0),(7,0,0),(9,1,0),(4,0,-.3),(2,0,-.4),(10,0,-.4),(5,1,-.5),(9,0,-.6),(11,1,-.6),(7,1,-.6)): bon[(R+o)%12+12*q]=w
        p=vit(em+key*bon)
        out=[]
        for i,s in enumerate(p):
            c=None if quiet[i] else {'r':lab[s][0],'q':lab[s][1]}
            if out and out[-1]['c']==c: out[-1]['t1']=float(bounds[i+1])
            else: out.append({'t0':float(bounds[i]),'t1':float(bounds[i+1]),'c':c})
        mj,mn=h[R],h[(R+9)%12+12]; k={'r':R,'q':0} if mj>=mn else {'r':(R+9)%12,'q':1}
        return out,k
    def beats_of(paths):
        """battiti dall'attacco di batteria + strumenti (stesso metodo del browser)"""
        dr=pcm(paths['drums']); ot=[pcm(paths[k]) for k in('bass','guitar','piano','other')]; n=max(len(dr),*map(len,ot)); x=np.zeros(n,np.float32); x[:len(dr)]+=dr*1.5
        for o in ot: x[:len(o)]+=o*.7
        hop=256; N=1024; T=n//hop+1; S=spec(x,N,hop,T); L=np.log1p(100*S/(N/4)); fl=np.maximum(np.diff(L,axis=0,prepend=L[:1]),0); f=np.arange(S.shape[1])*SR/N
        raw=(fl*np.where(f<160,6,1)).sum(1); raw=np.convolve(raw,np.array([1,2,3,2,1])/9,'same'); fps=SR/hop; w=int(.37*fps)
        o=np.maximum(raw-np.convolve(raw,np.ones(2*w+1)/(2*w+1),'same'),0); o/=np.sqrt((o**2).mean())+1e-9
        m=int(2.6*fps); F=np.fft.rfft(o,2*len(o)); ac=np.fft.irfft(np.abs(F)**2)[:2*m+2]
        lags=np.arange(int(60*fps/200),int(60*fps/50)+1); sc=np.array([np.exp(-.5*(np.log2(60*fps/l/95)/.6)**2)*(ac[l]+.5*ac[2*l]+.25*ac[round(l/2)]) for l in lags]); i=int(sc.argmax()); tau=float(lags[i])
        if 0<i<len(lags)-1:
            a,b,c=sc[i-1:i+2]; tau+=.5*(a-c)/(a-2*b+c)
        lo,hi=int(round(tau/2)),int(round(2*tau)); gaps=np.arange(hi,lo-1,-1); pen=100*np.log(gaps/tau)**2; score=o.astype(np.float64).copy(); back=np.full(T,-1)
        for t in range(lo,T):
            g=gaps if t>=hi else gaps[gaps<=t]; v=score[t-g]-(pen if t>=hi else pen[gaps<=t]); j=int(v.argmax())
            if v[j]>0: score[t]+=v[j]; back[t]=t-g[j]
        z=max(0,T-int(tau)-2); t=z+int(score[z:].argmax()); b=[]
        while t>=0: b.append(t); t=back[t]
        b=np.array(b[::-1]); en=np.array([np.sqrt((x[max(0,(i-8)*hop):(i+8)*hop]**2).mean()) for i in b]); ok=np.where(en>np.median(en)*.1)[0]; b=b[ok[0]:ok[-1]+1]
        bt=b*hop/SR; return bt, float(60/np.median(np.diff(bt))), n/SR
    def phase_of(ch,beats):
        c=[0]*4
        for k in ch[1:]:
            i=int(np.abs(beats-k['t0']).argmin())
            if abs(beats[i]-k['t0'])<.05: c[i%4]+=1
        return int(np.argmax(c))

    p = {k: os.path.join(folder, k + ".mp3") for k in ("drums", "bass", "guitar", "piano", "other")}
    prev = read_json(old) or {}
    if prev.get("beats") and prev.get("bpm") and prev.get("dur"):
        bt, bpm, dur, ph = np.array(prev["beats"]), prev["bpm"], prev["dur"], int(prev.get("phase") or 0)   # i battiti già in uso non cambiano
    else:
        bt, bpm, dur = beats_of(p); ph = 0
    f = chords({k: v for k, v in p.items() if k != "drums"}, bt, dur)
    for _ in range(3):
        ch, key = decode(f, ph); n = phase_of(ch, bt)
        if n == ph: break
        ph = n
    ch = chord_types(ch, f["C"], f["B"], f["bounds"])
    write_json(out, {"bpm": float(bpm), "beats": [round(float(x), 4) for x in bt], "phase": ph, "chords": ch, "key": key, "dur": float(dur), "v": 3})


def do_chords(sid, wait=60, force=False):
    d = song_dir(sid); tmp = tempfile.mkdtemp(prefix="peslab-accordi-")
    try:
        need = [os.path.join(d, "stems", k + ".mp3") for k in ("drums", "bass", "guitar", "piano", "other")]
        if not all(os.path.exists(p) for p in need): raise RuntimeError("tracce non complete")
        err = []
        def go():
            try:
                for p in need + ([] if force else [os.path.join(d, "analysis.json")]):
                    if os.path.exists(p): shutil.copyfile(p, os.path.join(tmp, os.path.basename(p)))
            except Exception as e: err.append(e)
        t = threading.Thread(target=go, daemon=True); t.start(); t.join(wait)
        if t.is_alive() or err: raise RuntimeError("tracce in arrivo da iCloud")
        out = os.path.join(tmp, "nuovo.json")
        kw = {} if os.name == "nt" else {"preexec_fn": lambda: os.nice(5)}
        r = subprocess.run([sys.executable, os.path.abspath(__file__), "--accordi", tmp, os.path.join(tmp, "analysis.json"), out],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, timeout=600, **kw)
        if r.returncode or not os.path.exists(out): raise RuntimeError(r.stdout.decode("utf-8", "replace")[-200:])
        res = read_json(out); cur = read_json(os.path.join(d, "analysis.json")) or {}
        if (force or cur.get("v", 1) < 3) and os.path.isdir(d): write_json(os.path.join(d, "analysis.json"), res)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


CHORDS = {"restano": 0, "ora": ""}
CHQ = []            # richiesti a mano: passano davanti
CHERR = {}


def chords_asked():
    while CHQ:
        sid = CHQ[0]
        CHORDS["ora"] = (get_info(sid) or {}).get("title") or ""
        try: do_chords(sid, 120, True); CHERR.pop(sid, None); log("Accordi rifatti:", CHORDS["ora"])
        except Exception as e: CHERR[sid] = str(e)[:120]; log("Accordi non rifatti:", CHORDS["ora"], e)
        CHQ.pop(0)


def chords_worker():
    """Calcola gli accordi appena le tracce sono pronte; il PC Windows rifà col metodo nuovo anche quelli vecchi."""
    me, done, retry = socket.gethostname(), set(), {}
    time.sleep(20)
    while True:
        try:
            todo = []
            for s in list_songs():
                sid = s["id"]
                if s.get("pending") or sid in done or s.get("status") != "pronto" or len(s.get("stems") or []) < 6 or retry.get(sid, 0) > time.time(): continue
                mine, recent = s.get("host") == me, time.time() - (s.get("separated") or 0) < 600
                if os.name != "nt" and not mine: continue
                if not mine and recent: continue
                if any(dataless(os.path.join(song_dir(sid), "stems", k + ".mp3")) for k in ("bass", "other")): continue
                ap = os.path.join(song_dir(sid), "analysis.json")
                if dataless(ap): ask_download(ap); continue
                if (read_json(ap) or {}).get("v", 1) >= 3: done.add(sid); continue
                todo.append(s)
            pl = next((x for x in (read_json(os.path.join(LIB, "scalette.json")) or {}).get("scalette", []) if (x.get("nome") or "").strip().lower() == "pes band"), {})
            first = {b.get("id") for b in pl.get("brani", [])}
            todo.sort(key=lambda s: (s["id"] not in first, s.get("host") != me))
            CHORDS["restano"] = len(todo)
            for s in todo[:15]:
                chords_asked()
                CHORDS["ora"] = s.get("title") or ""
                try:
                    do_chords(s["id"]); done.add(s["id"]); log("Accordi:", s.get("title"))
                except Exception as e:
                    retry[s["id"]] = time.time() + 1800; log("Accordi non calcolati:", s.get("title"), e)
                CHORDS["restano"] -= 1
            chords_asked(); CHORDS["ora"] = ""
            if not any(s["id"] in first for s in todo):      # la scaletta della band è a posto: aggiorna il file per l'iPhone
                try: phone_refresh()
                except Exception as e: log("Scaletta iPhone:", e)
            for _ in range(0 if todo else 45):
                if CHQ: break
                time.sleep(1)
        except Exception as e:
            log("Accordi:", e); time.sleep(60)


def worker():
    while True:
        prio, _, kind, sid, kw = Q.get()
        try:
            cur = get_info(sid) or {}
            if kind == "separa" and cur.get("host") not in (None, socket.gethostname()):
                log("Salto", cur.get("title"), ": lo sta lavorando", cur.get("host"))
                JOBS.pop(sid, None); Q.task_done(); continue
            if kind == "separa" and not kw.get("force") and cur.get("status") == "pronto" and len(cur.get("stems") or []) >= 4:
                log("Già separato da un altro computer:", cur.get("title"))   # le tracce arrivano da iCloud
                JOBS.pop(sid, None); Q.task_done(); continue
            if kind == "separa":
                set_info(sid, host=socket.gethostname())
                do_separate(sid)
                if CFG.get("trascrivi_testi_automaticamente"): safe_lyrics(sid, True)
            elif kind == "testi":
                safe_lyrics(sid, False)
            JOBS.pop(sid, None)
        except Exception as e:
            traceback.print_exc()
            set_info(sid, status="errore", error=str(e)[:400])
            JOBS.pop(sid, None)
        Q.task_done()


def yt_titles(info, raw=None):
    raw = raw or info.get("title") or "Brano da YouTube"
    if info.get("artist") or info.get("creator"):
        return clean_title(info.get("track") or raw), (info.get("artist") or info.get("creator")).split(",")[0].strip()
    title, artist = split_artist(raw)
    if not artist:
        artist = re.sub(r"\s*-\s*Topic$", "", info.get("channel") or info.get("uploader") or "").strip()
    return title, artist


def fetch_yt_title(sid, url, force=False):
    """Legge subito titolo e autore del video, prima del download, così in elenco non resta 'Da YouTube…'."""
    try:
        import yt_dlp
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noplaylist": True, "skip_download": True}) as y:
            info = y.extract_info(url, download=False)
        title, artist = yt_titles(info)
        inf = get_info(sid) or {}
        if force or not inf.get("original"):
            set_info(sid, title=title, artist=artist, duration=inf.get("duration") or info.get("duration"))
        return title, artist
    except Exception as e:
        log("Titolo YouTube non letto:", e)


def add_youtube(url):
    vid = yt_vid(url)
    if vid:
        for o in list_songs():
            if o.get("url") and yt_vid(o["url"]) == vid:
                return o["id"], True
    sid = new_song("Da YouTube…", "youtube")
    set_info(sid, url=url)
    threading.Thread(target=fetch_yt_title, args=(sid, url), daemon=True).start()
    enqueue("youtube", sid, url=url)
    return sid, False


INBOX = "Da scaricare.txt"
_inbox_lock = threading.Lock()


def links_path(host=None):
    return os.path.join(LIB, ".computer", "link-ricevuti-%s.json" % slug(host or socket.gethostname()))


def note_link(url, esito, titolo="", sid=None):
    """Registro dei link arrivati dall'iPhone (uno per computer, ultimi 60): nessun link sparisce senza traccia."""
    try:
        rows = read_json(links_path(), []) or []
        rows.append({"t": time.time(), "url": url, "esito": esito, "titolo": titolo, "id": sid, "host": socket.gethostname()})
        write_json(links_path(), rows[-60:])
    except Exception as e:
        log("Registro link:", e)


def links_list():
    out = []
    try: names = os.listdir(os.path.join(LIB, ".computer"))
    except OSError: return out
    for n in names:
        if n.startswith("link-ricevuti-") and n.endswith(".json"):
            r = read_json(os.path.join(LIB, ".computer", n), [])
            if isinstance(r, list): out += [x for x in r if isinstance(x, dict)]
    return sorted(out, key=lambda x: -(x.get("t") or 0))[:60]


APP_NOISE = re.compile(r"\s*(?:[|\u2022\u00b7]|\s[-\u2013\u2014])\s*(?:spotify|apple\s*music|deezer|tidal|soundcloud|shazam|amazon\s*music|emusic|esound[\w ]*|musi|youtube(?:\s*music)?)\s*$"
                       r"|\s+(?:su|on|in)\s+(?:apple\s*music|spotify|deezer|tidal|amazon\s*music|soundcloud|emusic|esound)\s*$", re.I)
GENERIC = {"", "music", "musica", "song", "brano", "home", "spotify", "apple music", "emusic", "esound", "deezer", "tidal", "app store", "login", "accedi", "error", "errore", "not found"}


def esound_song(url):
    """Link di eSound (listen.esound.app/track/<codice>): il codice e' "numero,tipo" in base64. -> (id YouTube, "titolo autore") o None"""
    import base64
    m = re.search(r"/track/([A-Za-z0-9_=-]+)", urlparse(url).path)
    if not m: return None
    code = m.group(1).rstrip("=")
    try: num, _, kind = base64.urlsafe_b64decode(code + "=" * (-len(code) % 4)).decode("ascii").rpartition(",")
    except ValueError: return None
    if kind == "1":      # brano preso direttamente da YouTube: il codice e' gia' quello del video
        return (num, "") if re.fullmatch(r"[A-Za-z0-9_-]{11}", num) else None
    if not num.isdigit(): return None
    req = urllib.request.Request("https://listen.esound.app/proxy/api/v1/songs/" + num, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130 Safari/537.36", "Accept": "application/json", "Referer": url})
    with net_open(req, timeout=20) as r:
        d = json.loads(r.read(200000))
    vid = d.get("trackId") or ""
    t = ("%s %s" % (d.get("title") or "", (d.get("author") or {}).get("name") or "")).strip()
    return (vid if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid) else None), t


def page_song(url):
    """Da un link di un'altra app musicale ricava (id YouTube, "titolo autore"): uno dei due puo' mancare."""
    import html as H, ipaddress
    host = urlparse(url).hostname or ""
    if host == "esound.app" or host.endswith(".esound.app"):
        got = esound_song(url)
        if got: return got
    for i in socket.getaddrinfo(host, None):
        if not ipaddress.ip_address(i[4][0].split("%")[0]).is_global:
            raise RuntimeError("indirizzo non valido")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; PesLab)", "Accept-Language": "it,en;q=0.8"})
    with net_open(req, timeout=20) as r:
        final = r.geturl()
        txt = r.read(1500000).decode("utf-8", "replace")
    if "youtu" in (urlparse(final).hostname or "") and yt_vid(final):
        return yt_vid(final), ""
    ids = set(re.findall(r"(?:youtube(?:-nocookie)?\.com/(?:watch\?v=|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])", txt))
    meta = {}
    for tag in re.findall(r"<meta\b[^>]*>", txt, re.I):
        at = {k.lower(): (v1 or v2) for k, v1, v2 in re.findall(r"([\w:-]+)\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", tag)}
        k = (at.get("property") or at.get("name") or "").lower()
        if k and at.get("content"): meta.setdefault(k, H.unescape(at["content"]).strip())
    m = re.search(r"<title[^>]*>(.*?)</title>", txt, re.I | re.S)
    t = meta.get("og:title") or meta.get("twitter:title") or (H.unescape(m.group(1)).strip() if m else "")
    t = re.sub(r"\s+", " ", t)
    for _ in range(2): t = APP_NOISE.sub("", t).strip()
    who = meta.get("music:musician_description") or meta.get("twitter:audio:artist_name") or ""
    if not who and "spotify" in host: who = re.split(r"\s*\u00b7\s*", meta.get("og:description", ""))[0]
    if who and len(who) < 60 and who.lower() not in t.lower(): t += " " + who
    if t.lower() in GENERIC or len(re.findall(r"\w+", t)) < 2: t = ""
    return (ids.pop() if len(ids) == 1 else None), t[:120]


def find_on_youtube(q):
    """Risultato di YouTube per il titolo, solo se gli assomiglia davvero. -> (url, titolo) o None"""
    import yt_dlp
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True}) as y:
        res = (y.extract_info("ytsearch8:" + q, download=False) or {}).get("entries") or []
    # i canali "Autore - Topic" hanno l'audio ufficiale del disco: meglio di video e dal vivo
    res.sort(key=lambda e: not re.search(r" - Topic$", e.get("channel") or e.get("uploader") or ""))
    small = {"il", "lo", "la", "le", "gli", "di", "da", "del", "che", "un", "una", "by", "the", "song", "and", "lyrics", "brano", "feat"}
    words = lambda x: {w for w in slug_words(x) if len(w) > 1 and w not in small}
    want = words(q)
    for e in res:
        got = words("%s %s" % (e.get("title") or "", e.get("channel") or e.get("uploader") or ""))
        if e.get("id") and (e.get("duration") or 0) < 900 and want and len(want & got) / len(want) >= 0.6:
            return "https://www.youtube.com/watch?v=" + e["id"], e.get("title") or ""
    return None


def slug_words(x):
    import unicodedata
    return re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKD", x or "").encode("ascii", "ignore").decode().lower())


def resolve_link(u):
    """Link di un'altra app musicale -> ((url YouTube, titolo) o None, testo trovato)"""
    vid, q = page_song(u)
    return (("https://www.youtube.com/watch?v=" + vid, q) if vid else (find_on_youtube(q) if q else None)), q


def take_link(u):
    try:
        if "youtu" in (urlparse(u).hostname or ""):
            sid, esiste = add_youtube(u)
            return note_link(u, "gia" if esiste else "coda", (get_info(sid) or {}).get("title") or "", sid)
        found, q = resolve_link(u)
        if not found:
            return note_link(u, "no", q)
        sid, esiste = add_youtube(found[0])
        note_link(u, "gia" if esiste else "coda", found[1] or q, sid)
    except Exception as e:
        log("Link non riuscito:", u, e)
        note_link(u, "no", "")


def read_inbox(mine):
    with _inbox_lock:
        try:
            with open(mine, encoding="utf-8-sig", errors="replace") as f:
                txt = f.read()
            urls = list(dict.fromkeys(u.rstrip(".,;)") for u in re.findall(r"https?://[^\s<>\"']+", txt)))
            log("Da scaricare.txt:", len(urls), "link")
            if not urls and txt.strip():
                note_link(txt.strip()[:200], "no", "")
            for u in urls: take_link(u)
            os.remove(mine)
        except Exception as e:
            log("Da scaricare.txt:", e)


def check_inbox():
    """Link lasciati (anche dall'iPhone) nel file «Da scaricare.txt» dell'archivio."""
    try:   # accetta anche nomi con spazi, maiuscole diverse o copie (" Da scaricare.txt", "Da scaricare 2.txt")
        name = next(n for n in os.listdir(LIB) if re.fullmatch(r"da scaricare(?: ?\(?\d+\)?)?(?:\.txt)?", n.strip().lower()))
    except StopIteration:
        return
    p = os.path.join(LIB, name)
    if dataless(p):
        ask_download(p)
        return
    mine = os.path.join(LIB, ".computer", "inbox-%s-%d.txt" % (socket.gethostname(), int(time.time())))
    try:
        os.makedirs(os.path.dirname(mine), exist_ok=True)
        os.rename(p, mine)          # lo prende un solo computer
    except OSError:
        return
    threading.Thread(target=read_inbox, args=(mine,), daemon=True).start()


_yt_lock = threading.Lock()
_yt_tried = 0


def ensure_yt_tools():
    """YouTube nasconde i formati audio dietro calcoli in JavaScript: a yt-dlp servono Deno e yt-dlp-ejs. Se mancano li installa."""
    global _yt_tried
    import importlib.util, sysconfig
    deno = os.path.join(sysconfig.get_path("scripts"), "deno" + (".exe" if os.name == "nt" else ""))
    ok = lambda: (os.path.exists(deno) or bool(shutil.which("deno"))) and importlib.util.find_spec("yt_dlp_ejs") is not None
    if ok(): return True
    with _yt_lock:
        importlib.invalidate_caches()
        if ok(): return True
        if time.time() - _yt_tried < 600: return False     # appena provato: non insistere a ogni brano
        _yt_tried = time.time()
        exe = "uv.exe" if os.name == "nt" else "uv"
        uv = shutil.which("uv") or os.path.join(os.path.expanduser("~"), ".local", "bin", exe)
        py = os.path.join(os.path.dirname(sys.executable), "python.exe") if os.name == "nt" else sys.executable
        log("Installo il componente per YouTube (Deno, circa 45 MB, una volta sola)…")
        try:
            r = subprocess.run([uv, "pip", "install", "--python", py, "-q", "-U", "yt-dlp[default]", "deno"],
                               timeout=600, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if r.returncode: log("Componente YouTube non installato:", r.stdout.decode("utf-8", "replace")[-300:])
        except Exception as e:
            log("Componente YouTube non installato:", e)
        importlib.invalidate_caches()
        for m in [m for m in sys.modules if m.split(".")[0] in ("yt_dlp", "yt_dlp_ejs")]:
            sys.modules.pop(m, None)       # la versione nuova vale subito, senza riavviare
        if ok(): log("Componente YouTube pronto.")
        return ok()


def do_youtube(sid, url):
    try: ensure_yt_tools()
    except Exception as e: log("Componente YouTube:", e)
    import yt_dlp
    d = song_dir(sid)
    inf0 = get_info(sid) or {}
    if inf0.get("original") and os.path.exists(os.path.join(d, inf0["original"])):
        log("Già scaricato:", inf0.get("title"))   # l'audio c'è già (scaricato da un altro computer)
        set_info(sid, status="in coda", error=None)
        return
    set_info(sid, status="scarico")
    job_update(sid, "scarico da YouTube", 0)

    def hook(h):
        if h.get("status") == "downloading":
            tot = h.get("total_bytes") or h.get("total_bytes_estimate") or 0
            if tot: job_update(sid, progress=h.get("downloaded_bytes", 0) / tot)
    dl = tempfile.mkdtemp(prefix="peslab-yt-")   # fuori da iCloud: su Windows iCloud blocca i file mentre li sincronizza
    vid = yt_vid(url)
    clean = "https://www.youtube.com/watch?v=" + vid if vid else url
    info, last = None, None
    # YouTube a volte risponde 403: si riprova presentandosi come app diverse
    for i, client in enumerate((None, ["tv", "web_safari"], ["ios"], ["android"], ["mweb"], None, ["tv", "web_safari"])):
        if i == 5: time.sleep(15)      # seconda passata: spesso YouTube cambia idea dopo pochi secondi
        shutil.rmtree(dl, ignore_errors=True); os.makedirs(dl, exist_ok=True)
        opts = {"format": "bestaudio/best", "outtmpl": os.path.join(dl, "download.%(ext)s"), "noplaylist": True,
                "quiet": True, "no_warnings": True, "progress_hooks": [hook], "retries": 5, "fragment_retries": 5}
        if client:
            opts["extractor_args"] = {"youtube": {"player_client": client}}
        try:
            with yt_dlp.YoutubeDL(opts) as y:
                info = y.extract_info(clean, download=True)
            break
        except Exception as e:
            last = last or e
            log("YouTube, tentativo non riuscito", client or "standard", str(e)[-120:])
    if info is None:
        raise RuntimeError(re.sub(r"\x1b\[[0-9;]*m", "", str(last))[-200:] if last else "Download non riuscito")
    src = next((os.path.join(dl, f) for f in os.listdir(dl) if f.startswith("download.")), None)
    if not src:
        raise RuntimeError("Download non riuscito")
    job_update(sid, "converto in MP3", 1)
    dst = os.path.join(d, "original.mp3")
    subprocess.run([ffmpeg(), "-y", "-loglevel", "error", "-i", src, "-vn", "-ac", "2", "-ar", "44100", "-b:a", "256k", dst], check=True)
    shutil.rmtree(dl, ignore_errors=True)
    title, artist = yt_titles(info)
    set_info(sid, title=title, artist=artist, original="original.mp3", source="youtube", url=url, duration=info.get("duration"), error=None)
    log("Scaricato:", title)


def do_separate(sid):
    d = song_dir(sid)
    inf = get_info(sid)
    orig = os.path.join(d, inf["original"])
    model = CFG.get("modello_separazione", "htdemucs_6s")
    set_info(sid, status="separo")
    job_update(sid, "preparo l'audio", 0)
    tmp = tempfile.mkdtemp(prefix="peslab-")
    try:
        wav = os.path.join(tmp, "brano.wav")
        subprocess.run([ffmpeg(), "-y", "-loglevel", "error", "-i", orig, "-vn", "-ac", "2", "-ar", "44100", wav], check=True)
        tok = (CFG.get("separazione_cloud") or "").strip()
        if tok:
            try:
                stems = cloud_separate(sid, orig, tmp, tok, model)
                set_info(sid, status="pronto", stems=stems, model=model + " (internet)", separated=time.time(), error=None)
                log("Separato su Internet:", inf.get("title"), stems)
                return
            except Exception as e:
                global CLOUD_ERR
                CLOUD_ERR = time.strftime("%H:%M ") + type(e).__name__ + ": " + str(e)[:400]
                log("Separazione su Internet non riuscita, passo al computer:", CLOUD_ERR)
                traceback.print_exc()
        dev = device()
        ok = run_demucs(sid, wav, tmp, model, dev)
        if not ok and dev != "cpu":
            log("Riprovo la separazione su CPU")
            ok = run_demucs(sid, wav, tmp, model, "cpu")
        if not ok:
            raise RuntimeError("Separazione non riuscita (vedi la finestra del server)")
        res = os.path.join(tmp, model, "brano")
        sd = os.path.join(d, "stems")
        os.makedirs(sd, exist_ok=True)
        stems = []
        for f in sorted(os.listdir(res), key=lambda x: STEM_ORDER.index(x[:-4]) if x[:-4] in STEM_ORDER else 99):
            shutil.move(os.path.join(res, f), os.path.join(sd, f))
            stems.append(f)
        set_info(sid, status="pronto", stems=stems, model=model, separated=time.time(), error=None)
        log("Separato:", inf.get("title"), stems)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def yt_vid(url):
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/|live/)([A-Za-z0-9_-]{11})", url or "") or re.search(r"list=RD([A-Za-z0-9_-]{11})\b", url or "")
    return m.group(1) if m else None


CLOUD_ERR = None
LIVE = {}   # cosa sta suonando adesso (per lo schermo sul telefono)
REPLICATE = "https://api.replicate.com/v1"
REPLICATE_MODEL = "ryan5453/demucs"
REPLICATE_6S = "b26a4313b4d75983d60657f80dfa93b9beb354f6e4fa29ecd27ffe14d60117f6"


def _rep(tok, method, url, data=None, ctype="application/json", timeout=120):
    import urllib.request
    if isinstance(data, (dict, list)):
        data = json.dumps(data).encode()
    req = urllib.request.Request(url if url.startswith("http") else REPLICATE + url, data=data, method=method,
                                 headers={"Authorization": "Bearer " + tok, "Content-Type": ctype, "User-Agent": "PesLab"})
    for giro in range(6):
        try:
            with net_open(req, timeout=timeout) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            if e.code == 429 and giro < 5:      # troppe richieste ravvicinate: aspetta e riprova, non passare subito al computer
                try: wait = float(e.headers.get("Retry-After") or 0)
                except ValueError: wait = 0
                time.sleep(min(60, max(wait, 12))); continue
            raise RuntimeError("Replicate %s: %s" % (e.code, e.read()[:300].decode("utf-8", "replace")))


def cloud_separate(sid, orig, tmp, tok, model):
    import urllib.request
    job_update(sid, "invio il brano a Internet", 0)
    mp3 = os.path.join(tmp, "invio.mp3")
    subprocess.run([ffmpeg(), "-y", "-loglevel", "error", "-i", orig, "-vn", "-ac", "2", "-ar", "44100", "-b:a", "256k", mp3], check=True)
    b = "----peslab" + uuid.uuid4().hex
    body = (("--%s\r\nContent-Disposition: form-data; name=\"content\"; filename=\"brano.mp3\"\r\n"
             "Content-Type: audio/mpeg\r\n\r\n") % b).encode() + open(mp3, "rb").read() + ("\r\n--%s--\r\n" % b).encode()
    f = _rep(tok, "POST", "/files", body, "multipart/form-data; boundary=" + b, timeout=600)
    audio = f["urls"]["get"]
    pr = None
    # 1) versione del modello che ha ancora htdemucs_6s (6 tracce)
    try:
        pr = _rep(tok, "POST", "/predictions", {"version": REPLICATE_6S, "input": {"audio": audio, "model": model, "output_format": "mp3", "mp3_bitrate": 256}})
        log("Replicate: uso la versione a 6 tracce")
    except RuntimeError as e:
        log("Versione a 6 tracce non disponibile:", str(e)[:200])
    # 2) altrimenti l'ultima versione, con i parametri che accetta
    if pr is None:
        lv = _rep(tok, "GET", "/models/" + REPLICATE_MODEL)["latest_version"]
        try:
            props = lv["openapi_schema"]["components"]["schemas"]["Input"]["properties"]
        except Exception:
            props = {}
        inp = {"audio": audio}
        for k, v in (("model", model), ("output_format", "mp3"), ("format", "mp3"), ("mp3_bitrate", 256)):
            if k in props:
                inp[k] = v
        try:
            pr = _rep(tok, "POST", "/predictions", {"version": lv["id"], "input": inp})
        except RuntimeError as e:
            if "422" not in str(e):
                raise
            inp.pop("model", None)   # il modello accetta solo htdemucs: 4 tracce
            pr = _rep(tok, "POST", "/predictions", {"version": lv["id"], "input": inp})
    t0 = time.time()
    while pr.get("status") not in ("succeeded", "failed", "canceled"):
        if time.time() - t0 > 1200:
            raise RuntimeError("tempo scaduto")
        job_update(sid, "separo su Internet (" + str(pr.get("status")) + ")", min(0.9, (time.time() - t0) / 150))
        time.sleep(4)
        pr = _rep(tok, "GET", pr["urls"]["get"])
    if pr["status"] != "succeeded":
        raise RuntimeError(str(pr.get("error") or pr["status"])[:300])
    raw_out = pr.get("output")
    pairs = []
    def walk(o, key=""):
        if isinstance(o, str) and o.startswith("http"):
            pairs.append((key, o))
        elif isinstance(o, dict) and isinstance(o.get("name"), str) and isinstance(o.get("audio"), str):
            pairs.append((o["name"], o["audio"]))
        elif isinstance(o, dict):
            for k, v in o.items():
                walk(v, str(k))
        elif isinstance(o, list):
            for v in o:
                walk(v, key)
    walk(raw_out)
    out = {}
    for key, u in pairs:
        base = os.path.splitext(os.path.basename(u.split("?")[0]))[0].lower()
        for cand in (key.lower(), base):
            if cand.startswith("no_"):
                continue
            hit = next((n for n in STEM_ORDER if n == cand or cand.endswith(n) or cand.startswith(n)), None)
            if hit and hit not in out:
                out[hit] = u
                break
    if not out:
        raise RuntimeError("nessuna traccia ricevuta: " + json.dumps(raw_out)[:300])
    sd = os.path.join(song_dir(sid), "stems")
    os.makedirs(sd, exist_ok=True)
    got = {}
    job_update(sid, "scarico le tracce", 0.95)
    for name, u in out.items():
        if not u or not isinstance(u, str) or name not in STEM_ORDER:
            continue
        ext = os.path.splitext(u.split("?")[0])[1] or ".bin"
        raw = os.path.join(tmp, "r_" + name + ext)
        req = urllib.request.Request(u, headers={"Authorization": "Bearer " + tok, "User-Agent": "PesLab"})
        with net_open(req, timeout=300) as r, open(raw, "wb") as w:
            shutil.copyfileobj(r, w)
        p = os.path.join(tmp, name + ".mp3")
        if ext.lower() == ".mp3":
            shutil.move(raw, p)
        else:
            subprocess.run([ffmpeg(), "-y", "-loglevel", "error", "-i", raw, "-b:a", "256k", p], check=True)
        got[name] = p
    if not got:
        raise RuntimeError("nessuna traccia ricevuta")
    stems = []
    for name in sorted(got, key=STEM_ORDER.index):
        shutil.move(got[name], os.path.join(sd, name + ".mp3"))
        stems.append(name + ".mp3")
    return stems


def run_demucs(sid, wav, out, model, dev):
    job_update(sid, "separo le tracce (IA, " + dev + ")", 0)
    env = dict(os.environ, PYTORCH_ENABLE_MPS_FALLBACK="1")
    cmd = [sys.executable, "-m", "demucs", "-n", model, "--mp3", "--mp3-bitrate", "256", "-d", dev, "-o", out, wav]
    if dev == "cpu":   # su processore usa più core in parallelo
        cmd[3:3] = ["-j", str(max(1, min(4, (os.cpu_count() or 2) // 2)))]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
    buf = b""
    tail = []
    while True:
        ch = p.stdout.read(256)
        if not ch:
            break
        buf = (buf + ch)[-4000:]
        m = re.findall(rb"(\d{1,3})%\|", buf)
        if m:
            job_update(sid, progress=min(1, int(m[-1]) / 100))
        tail = buf.decode("utf-8", "ignore").splitlines()[-6:]
    p.wait()
    if p.returncode != 0:
        log("Demucs errore:", *tail)
    return p.returncode == 0


_whisper = None


def safe_lyrics(sid, auto):
    try:
        do_lyrics(sid, auto)
        set_info(sid, testo_errore=None)
    except Exception as e:
        log("TRASCRIZIONE NON RIUSCITA:", repr(e))
        traceback.print_exc()
        set_info(sid, testo_errore=str(e)[:200] or e.__class__.__name__)


def do_lyrics(sid, auto):
    global _whisper
    d = song_dir(sid)
    lp = os.path.join(d, "lyrics.json")
    if auto and os.path.exists(lp):
        return
    inf = get_info(sid)
    src = os.path.join(d, "stems", "vocals.mp3")
    if not os.path.exists(src):
        src = os.path.join(d, inf["original"])
    job_update(sid, "trascrivo il testo (IA)", 0)
    # la trascrizione gira in un processo separato: se si blocca o va in crash
    # (succede su alcuni Mac Intel) PesLab resta acceso
    out = os.path.join(tempfile.gettempdir(), "peslab-testo-%s.json" % uuid.uuid4().hex[:8])
    cmd = [sys.executable, os.path.abspath(__file__), "--trascrivi", src, out, CFG.get("modello_testi", "small"), device()]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    tail = []
    for ln in p.stdout:
        ln = ln.strip()
        if ln.startswith("PROGRESSO "):
            try: job_update(sid, progress=float(ln.split()[1]))
            except ValueError: pass
        elif ln:
            tail = (tail + [ln])[-5:]
    p.wait()
    if p.returncode != 0 or not os.path.exists(out):
        raise RuntimeError("trascrizione non riuscita (codice %s) %s" % (p.returncode, " | ".join(tail))[:300])
    with open(out, encoding="utf-8") as f:
        res = json.load(f)
    os.remove(out)
    lines, lang = res["lines"], res.get("lingua")
    write_json(lp, {"lines": lines, "auto": True, "lingua": lang})
    log("Testo trascritto:", inf.get("title"), len(lines), "righe")


# ---------- aggiornamento automatico (tasto Service) ----------
import urllib.request, zipfile, io


def net_open(req, timeout):
    """urlopen; se l'elenco certificati del computer contiene voci scadute, ricontrolla con quello aggiornato di certifi (la verifica resta attiva)."""
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.URLError as e:
        import ssl
        if not isinstance(getattr(e, "reason", None), ssl.SSLCertVerificationError):
            raise
        try: import certifi
        except ImportError: raise e
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)      # solo certifi, senza l'archivio di Windows
        ctx.load_verify_locations(certifi.where())
        return urllib.request.urlopen(req, timeout=timeout, context=ctx)


def gh_get(url, raw=False):
    req = urllib.request.Request(url, headers={"User-Agent": "PesLab", "Accept": "application/vnd.github.raw" if raw else "application/vnd.github+json"})
    tok = (CFG.get("aggiornamenti_token") or "").strip()
    if tok:
        req.add_header("Authorization", "Bearer " + tok)
    with net_open(req, timeout=30) as r:
        return r.read()


def remote_version():
    repo = CFG.get("aggiornamenti_repo") or DEFAULT_CFG["aggiornamenti_repo"]
    txt = gh_get(f"https://api.github.com/repos/{repo}/contents/version.txt", raw=True).decode().strip()
    notes = ""
    try:
        notes = gh_get(f"https://api.github.com/repos/{repo}/contents/novita.txt", raw=True).decode()[:2000]
    except Exception:
        pass
    return txt, notes


def do_update():
    repo = CFG.get("aggiornamenti_repo") or DEFAULT_CFG["aggiornamenti_repo"]
    data = gh_get(f"https://api.github.com/repos/{repo}/zipball/main")
    z = zipfile.ZipFile(io.BytesIO(data))
    root = z.namelist()[0].split("/")[0] + "/"
    allowed = ("server.py", "web/", "requisiti.txt", "LEGGIMI.txt", "Avvia PesLab.bat", "Installa PesLab.bat",
               "Avvia PesLab.command", "Installa PesLab.command", "version.txt")
    bk = os.path.join(HERE, "backup-" + VERSION)
    os.makedirs(bk, exist_ok=True)
    n = 0
    for name in z.namelist():
        rel = name[len(root):]
        if not rel or rel.endswith("/") or not rel.startswith(allowed) or ".." in rel:
            continue
        dst = os.path.join(HERE, *rel.split("/"))
        if os.path.exists(dst):
            os.makedirs(os.path.dirname(os.path.join(bk, rel)), exist_ok=True)
            shutil.copy2(dst, os.path.join(bk, *rel.split("/")))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as f:
            f.write(z.read(name))
        n += 1
    log("Aggiornamento installato:", n, "file. Copia della versione precedente in", bk)
    return n


def restart_later():
    def go():
        time.sleep(1.5)
        log("Riavvio di PesLab…")
        args = [sys.executable, os.path.join(HERE, "server.py"), "--no-browser"]
        if os.name == "nt":
            subprocess.Popen(args, cwd=HERE)
            os._exit(0)
        else:
            os.execv(sys.executable, args)
    threading.Thread(target=go, daemon=True).start()


# ---------- HTTP ----------
def lan_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ips.add(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    return sorted(ips)


MIME = {".html": "text/html; charset=utf-8", ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav", ".flac": "audio/flac",
        ".ogg": "audio/ogg", ".json": "application/json", ".aac": "audio/aac", ".mp4": "audio/mp4", ".webm": "audio/webm", ".opus": "audio/ogg"}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send(self, code, body=b"", ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def parts(self):
        return [unquote(p) for p in urlparse(self.path).path.strip("/").split("/") if p]

    def do_GET(self):
        p = self.parts()
        try:
            if not p or p == ["index.html"]:
                ix = os.path.join(HERE, "web", "index.html")
                if dataless(ix):      # programma tenuto in iCloud e non ancora scaricato: non restare appesi
                    ask_download(ix)
                    return self.send(200, ('<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="5"><title>PesLab</title>'
                        '<p style="font:18px sans-serif;margin:3em">Il programma sta arrivando da iCloud, la pagina si apre da sola…</p>').encode("utf-8"), MIME[".html"])
                with open(ix, "rb") as f:
                    return self.send(200, f.read(), MIME[".html"])
            if p in (["schermo"], ["schermo.html"]):
                with open(os.path.join(HERE, "web", "schermo.html"), "rb") as f:
                    return self.send(200, f.read(), MIME[".html"])
            if p == ["icona.png"]:
                with open(os.path.join(HERE, "web", "icona.png"), "rb") as f:
                    return self.send(200, f.read(), "image/png")
            if p in (["apple-touch-icon.png"], ["apple-touch-icon-precomposed.png"], ["schermo", "icona.png"]):
                with open(os.path.join(HERE, "web", "icona-iphone.png"), "rb") as f:
                    return self.send(200, f.read(), "image/png")
            if p == ["api", "live"]:
                return self.send(200, dict(LIVE, ora=time.time()))
            if p == ["api", "accordi"]:
                return self.send(200, dict(CHORDS, chiesti=CHQ, errori=CHERR))
            if p == ["api", "iphone"]:
                return self.send(200, PHONE)
            if p == ["api", "link"]:
                return self.send(200, links_list())
            if p == ["api", "stato"]:
                return self.send(200, {"peslab": True, "versione": VERSION, "archivio": LIB, "porta": CFG["porta"], "indirizzi": [f"http://{i}:{CFG['porta']}" for i in lan_ips()],
                                       "dispositivo": device(), "in_coda": Q.qsize(), "mac": sys.platform == "darwin", "internet": bool((CFG.get("separazione_cloud") or "").strip()), "errore_internet": CLOUD_ERR})
            if p == ["api", "scalette"]:
                repair_conflicts(LIB)
                sp = os.path.join(LIB, "scalette.json")
                if setlists_waiting():
                    if dataless(sp): ask_download(sp)
                    return self.send(200, {"scalette": [], "in_attesa": True})
                return self.send(200, read_json(sp, {"scalette": []}))
            if p == ["api", "brani"]:
                return self.send(200, list_songs())
            if len(p) == 3 and p[:2] == ["api", "brano"]:
                sid = p[2]; d = song_dir(sid)
                inf = get_info(sid)
                if not inf: return self.send(404, {"errore": "brano non trovato"})
                sd = os.path.join(d, "stems")      # le tracce ci sono (anche se info.json non è ancora aggiornato)?
                if (inf.get("status") != "pronto" or not inf.get("stems")) and os.path.isdir(sd):
                    st_ = sorted([f for f in os.listdir(sd) if f.endswith(".mp3")], key=lambda x: STEM_ORDER.index(x[:-4]) if x[:-4] in STEM_ORDER else 99)
                    if len(st_) >= 4:
                        inf = dict(inf, status="pronto", stems=st_)
                inf = dict(inf, job=JOBS.get(sid), analisi=read_json(os.path.join(d, "analysis.json")),
                           testo=read_json(os.path.join(d, "lyrics.json")), sezioni=read_json(os.path.join(d, "markers.json"), []))
                return self.send(200, inf)
            if len(p) >= 3 and p[0] == "file":
                d = os.path.realpath(song_dir(p[1]))
                f = os.path.realpath(os.path.join(d, *p[2:]))
                if not f.startswith(d + os.sep) or not os.path.isfile(f):
                    return self.send(404, {"errore": "file non trovato"})
                if dataless(f):          # Mac: il file è ancora solo su iCloud, lo scarico e aspetto
                    _asked.discard(f); ask_download(f)
                    t0 = time.time()
                    while dataless(f) and time.time() - t0 < 120:
                        time.sleep(0.5)
                    if dataless(f):
                        return self.send(503, {"errore": "file ancora su iCloud"})
                size = os.path.getsize(f)
                self.send_response(200)
                self.send_header("Content-Type", MIME.get(os.path.splitext(f)[1].lower(), "application/octet-stream"))
                self.send_header("Content-Length", str(size))
                self.end_headers()
                with open(f, "rb") as fh:
                    shutil.copyfileobj(fh, self.wfile, 1 << 20)
                return
            self.send(404, {"errore": "non trovato"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            traceback.print_exc()
            self.send(500, {"errore": str(e)})

    def do_POST(self):
        p = self.parts()
        try:
            if p == ["api", "carica"]:
                name = unquote(self.headers.get("X-Filename") or "brano.mp3")
                ext = os.path.splitext(name)[1].lower()
                if ext not in AUDIO_EXT:
                    return self.send(400, {"errore": "formato non supportato"})
                sid = new_song(os.path.splitext(os.path.basename(name))[0], "file")
                n = int(self.headers.get("Content-Length") or 0)
                with open(os.path.join(song_dir(sid), "original" + ext), "wb") as f:
                    while n > 0:
                        ch = self.rfile.read(min(n, 1 << 20))
                        if not ch: break
                        f.write(ch); n -= len(ch)
                set_info(sid, original="original" + ext)
                fill_artist(sid, os.path.splitext(os.path.basename(name))[0])
                enqueue("separa", sid)
                return self.send(200, {"id": sid})
            if p == ["api", "service", "controlla"]:
                try:
                    v, notes = remote_version()
                    vt = lambda x: tuple(int(n) for n in re.findall(r"\d+", x))
                    return self.send(200, {"attuale": VERSION, "disponibile": v, "nuova": vt(v) > vt(VERSION), "novita": notes})
                except Exception as e:
                    return self.send(200, {"attuale": VERSION, "errore": "Non riesco a controllare gli aggiornamenti: " + str(e)[:200]})
            if p == ["api", "live"]:
                try:
                    LIVE.clear(); LIVE.update(json.loads(self.body() or b"{}")); LIVE["ts"] = time.time()
                except ValueError:
                    pass
                return self.send(200, {"ok": True})
            if p == ["api", "offline"]:
                rq = json.loads(self.body() or b"{}"); ids = rq.get("ids") or []
                st = offline_state(ids)
                if rq.get("scarica") and st["mancano"] and sys.platform == "darwin":
                    if st["byte"] + 3e9 > st["libero"]:
                        return self.send(200, dict(st, spazio=True))      # lascia almeno 3 GB liberi sul Mac
                    threading.Thread(target=offline_get, args=(st["mancano"],), daemon=True).start()
                return self.send(200, st)
            if p == ["api", "chiudi"]:
                self.send(200, {"ok": True}); log("PesLab chiuso dalla pagina.")
                threading.Timer(0.8, lambda: os._exit(0)).start(); return
            if p == ["api", "service", "aggiorna"]:
                # i brani in lavorazione ripartono da soli dopo il riavvio (resume_pending)
                try:
                    n = do_update()
                except Exception as e:
                    return self.send(500, {"errore": "Aggiornamento non riuscito: " + str(e)[:200]})
                self.send(200, {"ok": True, "file": n})
                restart_later()
                return
            if p == ["api", "iphone"]:
                rq = json.loads(self.body() or b"{}")
                ls = [b for b in (rq.get("brani") or []) if b.get("id") and get_info(b["id"])]
                if PHONE["fatti"] >= PHONE["tot"]: PHONE.update(tot=0, fatti=0, errori=[])
                PHONE["tot"] += len(ls)
                for b in ls: PHQ.put(b)
                if rq.get("lista") and ls:
                    PHONE["tot"] += 1; PHQ.put({"lista": rq["lista"], "ids": [b["id"] for b in ls]})
                return self.send(200, {"ok": True, "brani": len(ls)})
            if p == ["api", "youtube"]:
                url = (json.loads(self.body() or b"{}").get("url") or "").strip()
                if not re.match(r"^https?://", url):
                    return self.send(400, {"errore": "link non valido"})
                if "youtu" not in (urlparse(url).hostname or ""):      # eSound e altre app musicali
                    try: found, _ = resolve_link(url)
                    except Exception as e:
                        log("Link non riuscito:", url, e); found = None
                    if not found: return self.send(400, {"errore": "link non riconosciuto: cerca il titolo in alto, in «Cerca un brano su YouTube»"})
                    url = found[0]
                sid, esiste = add_youtube(url)
                return self.send(200, {"id": sid, "esistente": True} if esiste else {"id": sid})
            if len(p) == 4 and p[:2] == ["api", "brano"] and p[3] == "accordi":
                if not get_info(p[2]): return self.send(404, {"errore": "brano non trovato"})
                if p[2] not in CHQ: CHQ.append(p[2])
                return self.send(200, {"ok": True})
            if len(p) == 4 and p[:2] == ["api", "brano"] and p[3] == "riprova":
                inf = get_info(p[2]) or {}
                if inf.get("original") and os.path.exists(os.path.join(song_dir(p[2]), inf["original"])):
                    set_info(p[2], status="in coda", error=None, host=socket.gethostname())
                    enqueue("separa", p[2])
                elif inf.get("url"):
                    set_info(p[2], status="in coda", error=None, host=socket.gethostname())
                    enqueue("youtube", p[2], url=inf["url"])
                else:
                    return self.send(400, {"errore": "niente da riprovare"})
                return self.send(200, {"ok": True})
            if len(p) == 4 and p[:2] == ["api", "brano"] and p[3] == "titolo-yt":
                inf = get_info(p[2]) or {}
                if not inf.get("url"): return self.send(400, {"errore": "brano non scaricato da YouTube"})
                r = fetch_yt_title(p[2], inf["url"], force=True)
                if not r: return self.send(502, {"errore": "YouTube non risponde"})
                return self.send(200, {"title": r[0], "artist": r[1]})
            if len(p) == 4 and p[:2] == ["api", "brano"] and p[3] in ("separa", "testi"):
                sid = p[2]
                if not get_info(sid): return self.send(404, {"errore": "brano non trovato"})
                if sid in JOBS: return self.send(409, {"errore": "lavoro già in corso"})
                enqueue(p[3], sid, force=True)
                return self.send(200, {"ok": True})
            self.send(404, {"errore": "non trovato"})
        except Exception as e:
            traceback.print_exc()
            self.send(500, {"errore": str(e)})

    def do_PUT(self):
        p = self.parts()
        files = {"analisi": "analysis.json", "testo": "lyrics.json", "sezioni": "markers.json"}
        try:
            if p == ["api", "scalette"]:
                data = json.loads(self.body())
                if not isinstance(data.get("scalette"), list): return self.send(400, {"errore": "formato non valido"})
                if setlists_waiting():
                    return self.send(409, {"errore": "Le scalette stanno ancora arrivando da iCloud: riprova tra poco."})
                write_json(os.path.join(LIB, "scalette.json"), data)
                return self.send(200, {"ok": True})
            if len(p) == 4 and p[:2] == ["api", "brano"] and p[3] in files:
                d = song_dir(p[2])
                if not os.path.isdir(d): return self.send(404, {"errore": "brano non trovato"})
                new, ap = json.loads(self.body()), os.path.join(d, files[p[3]])
                if p[3] == "analisi" and new.get("v", 1) < 2 and (read_json(ap) or {}).get("v", 1) >= 2:
                    return self.send(200, {"ok": True})      # non sostituire gli accordi buoni con quelli del browser
                write_json(ap, new)
                return self.send(200, {"ok": True})
            if len(p) == 3 and p[:2] == ["api", "brano"]:
                data = json.loads(self.body())
                t = (data.get("title") or "").strip()
                if t: set_info(p[2], title=t[:200])
                if "artist" in data: set_info(p[2], artist=(data.get("artist") or "").strip()[:200])
                return self.send(200, {"ok": True})
            self.send(404, {"errore": "non trovato"})
        except Exception as e:
            self.send(500, {"errore": str(e)})

    def do_DELETE(self):
        p = self.parts()
        try:
            if len(p) == 3 and p[:2] == ["api", "brano"]:
                sid = p[2]
                if sid in JOBS: return self.send(409, {"errore": "lavoro in corso"})
                trash = os.path.join(LIB, ".cestino")
                os.makedirs(trash, exist_ok=True)
                shutil.move(song_dir(sid), os.path.join(trash, sid))
                return self.send(200, {"ok": True})
            self.send(404, {"errore": "non trovato"})
        except Exception as e:
            self.send(500, {"errore": str(e)})


# ---------- passaggio di consegne tra computer ----------
STALE = 10 * 60   # un computer è considerato spento se non dà segni di vita da 10 minuti


def hosts_dir():
    d = os.path.join(LIB, ".computer")
    os.makedirs(d, exist_ok=True)
    return d


def self_check(port, wait=8, limit=10):
    """Mac: se la pagina non risponde, scrive dove si è bloccato PesLab (qui e nell'archivio, .computer/diagnosi-….txt)."""
    import faulthandler
    out = os.path.join(HERE, "diagnosi.txt")
    dst = os.path.join(LIB, ".computer", "diagnosi-%s.txt" % slug(socket.gethostname()))
    time.sleep(wait)
    f = open(out, "w", encoding="utf-8")
    f.write("PesLab %s  %s\n" % (VERSION, time.strftime("%d/%m %H:%M:%S"))); f.flush()
    # processo esterno: funziona anche se PesLab è completamente fermo
    sh = ('sleep %d; F="$1"; D="$2"; [ -e "$F.ok" ] && { rm -f "$F.ok"; exit 0; }; '
          '{ echo; echo "== porta"; lsof -nP -iTCP:$3; echo "== curl"; curl -m 5 -s -o /dev/null -w "%%{http_code} %%{time_total}\\n" http://127.0.0.1:$3/; '
          'echo "== processi"; ps axo pid,user,state,etime,command | grep -iE "peslab|server.py|brctl|bird" | grep -v grep | cut -c1-150 | head -40; '
          'echo "== brctl attivi: $(pgrep brctl | wc -l)"; sw_vers 2>/dev/null; } >> "$F" 2>&1; '
          'cp "$F" "$D"; echo "PesLab non risponde: diagnosi salvata, puoi scrivere a Claude \\"fatto\\"."') % (limit + 5)
    try: os.remove(out + ".ok")
    except OSError: pass
    subprocess.Popen(["/bin/sh", "-c", sh, "sh", out, dst, str(port)])
    faulthandler.dump_traceback_later(limit, file=f)
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/" % port, timeout=limit + 2) as q:
            q.read()
        faulthandler.cancel_dump_traceback_later()
        open(out + ".ok", "w").close()
        log("Controllo: la pagina risponde.")
    except Exception as e:
        log("Controllo: la pagina non risponde:", e)


def heartbeat():
    me = socket.gethostname()
    try:
        for n in os.listdir(hosts_dir()):     # copie di conflitto del proprio segnale: inutili
            if re.fullmatch(re.escape(slug(me)) + r" \d+\.json", n):
                try: os.remove(os.path.join(hosts_dir(), n))
                except OSError: pass
        write_json(os.path.join(hosts_dir(), slug(me) + ".json"), {"host": me, "t": time.time(), "versione": VERSION, "in_coda": len(JOBS), "internet": bool((CFG.get("separazione_cloud") or "").strip()), "errore_internet": CLOUD_ERR})
    except Exception as e:
        log("Heartbeat:", e)


def host_alive(host):
    """True = acceso, False = spento da più di STALE, None = non si sa (file non ancora arrivato da iCloud)."""
    p = os.path.join(hosts_dir(), slug(host or "") + ".json")
    if dataless(p):
        ask_download(p); return None
    hb = read_json(p)
    if not hb:
        return False if os.path.isdir(hosts_dir()) else None
    return time.time() - hb.get("t", 0) < STALE


def help_others():
    """Computer libero: prende un brano in coda di un altro computer, così lavorano in due."""
    me = socket.gethostname()
    if JOBS or not Q.empty():
        return
    cand = []
    for s in list_songs():
        if s.get("pending") or s.get("status") != "in coda" or s.get("host") in (None, me) or not s.get("original"):
            continue
        try:
            age = time.time() - os.path.getmtime(info_path(s["id"]))
        except OSError:
            continue
        if age > 120:
            cand.append(s)
    if not cand:
        return
    s = sorted(cand, key=lambda x: x.get("created") or 0)[0]
    log("Aiuto", s.get("host"), ": prendo", s.get("title"))
    set_info(s["id"], host=me)
    enqueue("separa", s["id"], prio=0)


def take_over():
    """Prende in carico i brani lasciati a metà da un computer spento."""
    me = socket.gethostname()
    for s in list_songs():
        if s.get("pending") or s["id"] in JOBS or s.get("host") in (None, me):
            continue
        st = s.get("status")
        if st not in ("in coda", "separo", "scarico"):
            continue
        try:
            age = time.time() - os.path.getmtime(info_path(s["id"]))
        except OSError:
            continue
        if age < STALE or host_alive(s.get("host")) is not False:
            continue
        log("Prendo in carico", s.get("title"), "lasciato a metà da", s.get("host"))
        set_info(s["id"], host=me, status="in coda")
        if s.get("original"):
            enqueue("separa", s["id"], prio=1)
        elif s.get("url"):
            enqueue("youtube", s["id"], url=s["url"])


def resume_pending():
    """Brani rimasti a metà (computer spento durante il lavoro) tornano in coda, solo se creati qui."""
    host = socket.gethostname()
    for s in list_songs():
        if s.get("host") != host:
            continue
        if s.get("status") in ("in coda", "separo") and s.get("original"):
            enqueue("separa", s["id"], prio=1)
        elif s.get("status") == "errore" and s.get("original") and os.path.exists(os.path.join(song_dir(s["id"]), s["original"])) and not s.get("stems"):
            set_info(s["id"], status="in coda", error=None)
            enqueue("separa", s["id"], prio=1)
        elif s.get("status") == "errore" and s.get("url") and not s.get("original") and not s.get("yt_riprovato"):
            set_info(s["id"], status="in coda", error=None, yt_riprovato=True)
            enqueue("youtube", s["id"], url=s["url"])
        elif s.get("status") == "pronto" and s.get("stems") and not s.get("lyrics") and not s.get("testo_errore") and time.time() - (s.get("separated") or 0) < 14 * 86400:
            if CFG.get("trascrivi_testi_automaticamente"): enqueue("testi", s["id"])      # trascrizione interrotta da un riavvio
        elif s.get("status") in ("in coda", "scarico") and s.get("url"):
            if (s.get("title") or "").startswith("Da YouTube"):
                threading.Thread(target=fetch_yt_title, args=(s["id"], s["url"]), daemon=True).start()
            enqueue("youtube", s["id"], url=s["url"])


def setup_models():
    log("Scarico i modelli di IA (una volta sola, qualche minuto)…")
    from demucs.pretrained import get_model
    get_model(CFG.get("modello_separazione", "htdemucs_6s"))
    log("Modello di separazione pronto.")
    from faster_whisper import WhisperModel
    WhisperModel(CFG.get("modello_testi", "small"), device="cpu", compute_type="int8")
    log("Modello dei testi pronto.")
    import imageio_ffmpeg
    log("ffmpeg:", imageio_ffmpeg.get_ffmpeg_exe())
    log("Dispositivo per l'IA:", device())


def transcribe_child(src, out, model, dev):
    from faster_whisper import WhisperModel
    cuda = dev == "cuda"
    w = WhisperModel(model, device="cuda" if cuda else "cpu", compute_type="float16" if cuda else "int8",
                     cpu_threads=max(1, min(4, (os.cpu_count() or 2) // 2)))
    segs, info = w.transcribe(src, vad_filter=True, beam_size=5, word_timestamps=True)
    lines = []
    for s in segs:
        t = s.text.strip()
        if t:
            ws = [[round(x.start, 2), round(x.end, 2), x.word.strip()] for x in (getattr(s, "words", None) or []) if x.word.strip()]
            line = {"t": round(ws[0][0] if ws else s.start, 2), "e": round(ws[-1][1] if ws else s.end, 2), "s": t}
            if ws: line["w"] = ws
            lines.append(line)
        if info.duration:
            print("PROGRESSO %.3f" % min(1, s.end / info.duration), flush=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"lines": lines, "lingua": info.language}, f, ensure_ascii=False)


def keep_offline(say=False):
    """Mac: tiene sul disco i brani della scaletta «Pes Band» (config: scaletta_offline)."""
    if sys.platform != "darwin" or CFG.get("scarica_archivio", "scaletta") == "tutto":
        return
    want = [x.strip().lower() for x in str(CFG.get("scaletta_offline", "Pes Band")).split(",") if x.strip()]
    sc = read_json(os.path.join(LIB, "scalette.json")) or {}
    n = 0
    for pl in sc.get("scalette", []):
        if pl.get("nome", "").strip().lower() in want:
            for b in pl.get("brani", []):
                d = os.path.join(LIB, os.path.basename(b.get("id", "")))
                if b.get("id") and os.path.isdir(d):
                    ask_download(d); n += 1
    if say:
        log("Tengo sul Mac i %d brani della scaletta «%s»; gli altri si scaricano quando li apri." % (n, CFG.get("scaletta_offline", "Pes Band")))


def make_shortcut():
    """Crea una volta sola l'icona «PesLab» con il logo sulla Scrivania."""
    here = os.path.dirname(os.path.abspath(__file__))
    flag = os.path.join(os.path.dirname(sys.executable), "..", ".icona-creata2")
    if os.path.exists(flag):
        return
    try:
        if os.name == "nt":
            bat = os.path.join(here, "Avvia PesLab.bat"); ico = os.path.join(here, "web", "peslab.ico")
            if not os.path.exists(bat):
                return
            pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
            q = lambda x: x.replace("'", "''")
            ps = ("$d=[Environment]::GetFolderPath('Desktop');$s=(New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $d 'PesLab.lnk'));"
                  "$s.TargetPath='%s';$s.Arguments='\"%s\"';$s.WorkingDirectory='%s';$s.IconLocation='%s,0';$s.Description='PesLab - Trio Pes Band';$s.Save()"
                  % (q(pyw), q(os.path.join(here, "server.py")), q(here), q(ico)))
            subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps], check=True, timeout=60,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        elif sys.platform == "darwin":
            cmd = os.path.join(here, "Avvia PesLab.command")
            if not os.path.exists(cmd):
                return
            done = 0
            for base in ("/Applications", os.path.expanduser("~/Desktop")):   # la Scrivania può sparire cambiando account iCloud
                try:
                    app = os.path.join(base, "PesLab.app")
                    os.makedirs(os.path.join(app, "Contents", "MacOS"), exist_ok=True)
                    os.makedirs(os.path.join(app, "Contents", "Resources"), exist_ok=True)
                    shutil.copy(os.path.join(here, "web", "peslab.icns"), os.path.join(app, "Contents", "Resources", "peslab.icns"))
                    ex = os.path.join(app, "Contents", "MacOS", "PesLab")
                    with open(ex, "w") as f:
                        f.write('#!/bin/sh\nchmod +x "%s" 2>/dev/null\nopen -a Terminal "%s"\n' % (cmd, cmd))
                    os.chmod(ex, 0o755)
                    with open(os.path.join(app, "Contents", "Info.plist"), "w") as f:
                        f.write('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                                '<plist version="1.0"><dict><key>CFBundleName</key><string>PesLab</string><key>CFBundleExecutable</key><string>PesLab</string>'
                                '<key>CFBundleIconFile</key><string>peslab</string><key>CFBundleIdentifier</key><string>band.triopes.peslab</string>'
                                '<key>CFBundlePackageType</key><string>APPL</string></dict></plist>\n')
                    subprocess.run(["touch", app])
                    done += 1
                except OSError as e:
                    log("Icona non creata in", base, e)
            if not done:
                return
        else:
            return
        open(flag, "w").close()
        log("Icona PesLab creata.")
    except Exception as e:
        log("Icona sulla Scrivania non creata:", e)


def main():
    global LIB
    if len(sys.argv) == 6 and sys.argv[1] == "--trascrivi":
        transcribe_child(*sys.argv[2:6]); return
    if len(sys.argv) == 5 and sys.argv[1] == "--accordi":
        chords_child(*sys.argv[2:5]); return
    ap = argparse.ArgumentParser()
    ap.add_argument("--setup", action="store_true", help="scarica i modelli e termina")
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    if a.setup:
        setup_models(); return
    try:   # PesLab è già acceso? allora apri solo il browser
        with urllib.request.urlopen("http://127.0.0.1:%d/api/stato" % int(CFG.get("porta", 8777)), timeout=2) as r:
            if json.loads(r.read()).get("peslab"):
                if not a.no_browser:
                    webbrowser.open("http://localhost:%d" % int(CFG.get("porta", 8777)))
                return
    except Exception:
        pass
    LIB = library_dir(CFG)
    threading.Thread(target=ensure_yt_tools, daemon=True).start()
    if WINDOWLESS:
        def upd_ytdlp():
            uv = shutil.which("uv") or os.path.join(os.path.expanduser("~"), ".local", "bin", "uv.exe" if os.name == "nt" else "uv")
            py = os.path.join(os.path.dirname(sys.executable), "python.exe" if os.name == "nt" else "python")
            try: subprocess.run([uv, "pip", "install", "--python", py, "-q", "-U", "yt-dlp[default]"], timeout=120)
            except Exception as e: log("Aggiornamento yt-dlp non riuscito:", e)
        threading.Thread(target=upd_ytdlp, daemon=True).start()
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=yt_worker, daemon=True).start()
    threading.Thread(target=phone_worker, daemon=True).start()
    threading.Thread(target=chords_worker, daemon=True).start()

    def watcher():
        n = 0
        while True:
            try: import_loose_files()
            except Exception as e: log("Import:", e)
            try: check_inbox()
            except Exception as e: log("Da scaricare:", e)
            if n % 30 == 29:
                _asked.clear()
                try: keep_offline()
                except Exception as e: log("Offline:", e)
            if n % 3 == 0: heartbeat()
            if n % 6 == 5:
                try: take_over()
                except Exception as e: log("Passaggio di consegne:", e)
            if n % 3 == 1:
                try: help_others()
                except Exception as e: log("Aiuto:", e)
            n += 1
            time.sleep(10)
    threading.Thread(target=watcher, daemon=True).start()
    def startup_jobs():
        if sys.platform == "darwin":
            mode = CFG.get("scarica_archivio", "scaletta")   # "tutto" oppure "scaletta"
            if mode == "tutto":
                ask_download(LIB)        # scarica l'intero archivio da iCloud in sottofondo
                log("Scarico tutto l'archivio da iCloud.")
            else:
                for n in os.listdir(LIB):    # l'elenco (titoli, accordi, testi) sempre
                    d = os.path.join(LIB, n)
                    if os.path.isdir(d) and not n.startswith("."):
                        for f in ("info.json", "analysis.json", "lyrics.json", "markers.json"):
                            if os.path.exists(os.path.join(d, f)): ask_download(os.path.join(d, f))
                keep_offline(True)
        try: resume_pending()
        except Exception as e: log("Ripresa lavori:", e)
        try: backfill_artists()
        except Exception as e: log("Autori:", e)
    threading.Thread(target=startup_jobs, daemon=True).start()
    threading.Thread(target=make_shortcut, daemon=True).start()
    port = int(CFG.get("porta", 8777))
    srv = None
    for _ in range(20):   # dopo un riavvio la porta può restare occupata qualche istante
        try:
            srv = ThreadingHTTPServer(("0.0.0.0", port), H); break
        except OSError:
            time.sleep(0.5)
    if srv is None:
        log("La porta", port, "è occupata: PesLab è forse già aperto in un'altra finestra?"); return
    log("PesLab è attivo. Versione", VERSION)
    log("Archivio:", LIB)
    log("Su questo computer:  http://localhost:%d" % port)
    for i in lan_ips():
        log("Da telefoni/tablet sulla stessa Wi-Fi:  http://%s:%d" % (i, port))
    log("Per chiudere PesLab chiudi questa finestra.")
    if sys.platform == "darwin":
        threading.Thread(target=self_check, args=(port,), daemon=True).start()
    if not a.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open("http://localhost:%d" % port)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
