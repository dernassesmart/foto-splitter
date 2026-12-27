"""
app.py – Foto-Splitter: überwacht den Eingangsordner, zerlegt jeden Scan in einzelne begradigte Fotos
und bietet eine Web-Oberfläche zum Prüfen, Nachschneiden und Speichern.

Ordner (Umgebungsvariablen): INPUT_DIR (Scans rein), OUTPUT_DIR (Fotos raus), PENDING_DIR (Vorschau-Zustand).
Verarbeitete Scans wandern nach INPUT_DIR/done.
"""
import base64
import json
import logging
import os
import queue
import shutil
import threading
import time
from collections import OrderedDict
from io import BytesIO
from pathlib import Path

import cv2
from flask import Flask, Response, jsonify, request, send_file
from PIL import Image
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

import processor

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("foto-splitter")
app = Flask(__name__)

INPUT_DIR = Path(os.environ.get("INPUT_DIR", "/data/input"))
OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", "/data/output"))
PENDING_DIR = Path(os.environ.get("PENDING_DIR", "/data/pending"))
DONE_DIR = INPUT_DIR / "done"
for d in (INPUT_DIR, OUTPUT_DIR, PENDING_DIR, DONE_DIR):
    d.mkdir(parents=True, exist_ok=True)

SUPPORTED = processor.SUPPORTED


def _env_bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "ja", "on")


DEFAULTS = {
    "background": os.environ.get("BACKGROUND", "auto"),
    "min_area_pct": float(os.environ.get("MIN_AREA_PCT", "0.5")),
    "sensitivity": int(os.environ.get("SENSITIVITY", "50")),
    "padding": int(os.environ.get("PADDING", "-3")),
    "rotation": int(os.environ.get("ROTATION", "0")),
    "deskew": _env_bool("DESKEW", True),
    "dryrun": _env_bool("DRYRUN", True),
    "quality": int(os.environ.get("JPEG_QUALITY", "95")),
    "format": os.environ.get("OUTPUT_FORMAT", "jpg").lower(),   # jpg (Qualität 95, 4:4:4) oder png (verlustfrei)
}
PARAM_KEYS = ("background", "min_area_pct", "sensitivity", "padding", "rotation", "deskew")
SETTINGS_FILE = PENDING_DIR / "settings.json"
SETTINGS = dict(DEFAULTS)
if SETTINGS_FILE.exists():
    try:
        stored = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        if "sensitivity" in stored:
            SETTINGS.update({k: v for k, v in stored.items() if k in DEFAULTS})
        else:   # Datei einer älteren Version (prominence statt sensitivity): ignorieren, Startwerte gelten
            logger.warning("settings.json stammt von einer älteren Version und wird verworfen")
            SETTINGS_FILE.write_text(json.dumps(SETTINGS, indent=1), encoding="utf-8")
    except Exception as e:
        logger.warning("settings.json unlesbar: %s", e)


def save_settings() -> None:
    SETTINGS_FILE.write_text(json.dumps(SETTINGS, indent=1), encoding="utf-8")


def params_from(d: dict | None = None) -> processor.Params:
    d = d or {}
    return processor.Params.from_dict({k: d.get(k, SETTINGS[k]) for k in PARAM_KEYS})


# ── SSE ──────────────────────────────────────────────────────────────────────
_clients: list[queue.Queue] = []
_clients_lock = threading.Lock()
_log: list[dict] = []


def broadcast(data: dict) -> None:
    data = {**data, "ts": time.time()}
    _log.append(data)
    if len(_log) > 200:
        _log.pop(0)
    with _clients_lock:
        for q in _clients:
            try:
                q.put_nowait(data)
            except queue.Full:
                pass


# ── Analyse mit Cache ────────────────────────────────────────────────────────
# Jeder Scan wird je Datei-Stand und Parametersatz nur einmal erkannt und geschnitten.
_cache: OrderedDict = OrderedDict()
_cache_lock = threading.Lock()


def analyse(src: Path, params: processor.Params) -> dict:
    key = (str(src), src.stat().st_mtime_ns, tuple(sorted(params.to_dict().items())))
    with _cache_lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    t0 = time.perf_counter()
    img = processor.load_image(src)
    photos = processor.detect(img, params)
    cuts = []
    for p in photos:
        crop = processor.extract(img, p, params)
        cuts.append(processor.Cut(Image.fromarray(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)), p.suffix, p))
    ok, buf = cv2.imencode(".jpg", processor.draw_overlay(img, photos, 1100), [cv2.IMWRITE_JPEG_QUALITY, 80])
    res = {"cuts": cuts, "photos": photos, "overlay": buf.tobytes(), "size": [img.shape[1], img.shape[0]]}
    logger.info("%s: %d Foto(s) in %.1f s", src.name, len(photos), time.perf_counter() - t0)
    with _cache_lock:
        _cache[key] = res
        while len(_cache) > 4:
            _cache.popitem(last=False)
    return res


# ── Vorschau-Zustand auf Platte (ein JSON je Foto) ───────────────────────────
_pending_lock = threading.Lock()


def _ppath(key: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in key)
    return PENDING_DIR / f"{safe}.json"


def _pdisk_load(key: str) -> dict | None:
    p = _ppath(key)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def _pdisk_save(key: str, item: dict) -> None:
    _ppath(key).write_text(json.dumps(item), encoding="utf-8")


def _pdisk_delete(key: str) -> None:
    p = _ppath(key)
    if p.exists():
        p.unlink()


def _pdisk_clear_for_src(src_path: str) -> None:
    for p in list(PENDING_DIR.glob("*.json")):
        if p == SETTINGS_FILE:
            continue
        try:
            if json.loads(p.read_text(encoding="utf-8")).get("src_path") == src_path:
                p.unlink()
        except Exception:
            pass


def _pdisk_list_all() -> list[dict]:
    items = []
    for p in sorted(PENDING_DIR.glob("*.json")):
        if p == SETTINGS_FILE:
            continue
        try:
            item = json.loads(p.read_text(encoding="utf-8"))
            complete = all(k in item for k in ("key", "suffix", "src_path", "params", "photo"))
            if complete and Path(item.get("src_path", "")).exists():
                items.append(item)
            else:   # Quelle weg oder Eintrag einer älteren Version
                p.unlink()
        except Exception:
            pass
    items.sort(key=lambda i: (i.get("src_path", ""), i.get("photo", {}).get("index", 0), i.get("key", "")))
    return items


# ── Bildhelfer ───────────────────────────────────────────────────────────────
def img_to_b64(pil_img: Image.Image, max_w: int = 500) -> str:
    w, h = pil_img.size
    if w > max_w:
        pil_img = pil_img.resize((max_w, max(1, int(h * max_w / w))), Image.LANCZOS)
    buf = BytesIO()
    pil_img.save(buf, "JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def _rotate_img(img: Image.Image, deg: int) -> Image.Image:
    """Dreht im Uhrzeigersinn um 90, 180 oder 270 Grad (verlustfrei, nur Pixel umsortieren)."""
    deg %= 360
    if deg == 90:
        return img.transpose(Image.Transpose.ROTATE_270)     # PIL dreht gegen den Uhrzeigersinn
    if deg == 180:
        return img.transpose(Image.Transpose.ROTATE_180)
    if deg == 270:
        return img.transpose(Image.Transpose.ROTATE_90)
    return img


def _rotate_rect(mc: dict, size: tuple[int, int], deg: int) -> dict:
    """Rechnet einen manuellen Zuschnitt (x, y, w, h im Bild der Größe size) in das um deg Grad
    im Uhrzeigersinn gedrehte Bild um."""
    W, H = size
    x, y, w, h = (int(mc[k]) for k in ("x", "y", "w", "h"))
    deg %= 360
    if deg == 90:
        return {"x": H - (y + h), "y": x, "w": h, "h": w}
    if deg == 180:
        return {"x": W - (x + w), "y": H - (y + h), "w": w, "h": h}
    if deg == 270:
        return {"x": y, "y": W - (x + w), "w": h, "h": w}
    return dict(mc)


def _apply_manual_crop(img: Image.Image, mc: dict | None) -> Image.Image:
    if not mc:
        return img
    iw, ih = img.size
    cx = max(0, min(int(mc["x"]), iw - 1))
    cy = max(0, min(int(mc["y"]), ih - 1))
    cw = max(1, min(int(mc["w"]), iw - cx))
    ch = max(1, min(int(mc["h"]), ih - cy))
    return img.crop((cx, cy, cx + cw, cy + ch))


def _crop_for_item(item: dict, with_manual: bool = True) -> Image.Image | None:
    src = Path(item["src_path"])
    if not src.exists():
        return None
    res = analyse(src, params_from(item.get("params")))
    for c in res["cuts"]:
        if c.suffix == item["suffix"]:
            img = _rotate_img(c.image, int(item.get("rotate") or 0))
            return _apply_manual_crop(img, item.get("manual_crop")) if with_manual else img
    return None


# ── Verarbeitung ─────────────────────────────────────────────────────────────
def store_pending(src: Path, params: processor.Params) -> list[str]:
    res = analyse(src, params)
    with _pending_lock:
        _pdisk_clear_for_src(str(src))
    keys = []
    for c in res["cuts"]:
        key = src.stem + c.suffix
        item = {
            "key": key, "file": src.stem, "suffix": c.suffix, "src_path": str(src),
            "size": list(c.image.size), "scan_size": res["size"],
            "params": params.to_dict(), "photo": c.photo.to_dict(), "manual_crop": None,
            "stamp": int(time.time()), "thumb": img_to_b64(c.image),
        }
        with _pending_lock:
            _pdisk_save(key, item)
        keys.append(key)
    return keys


def _move_done(src: Path) -> None:
    DONE_DIR.mkdir(exist_ok=True)
    dest = DONE_DIR / src.name
    i = 1
    while dest.exists():
        dest = DONE_DIR / f"{src.stem}_{i}{src.suffix}"
        i += 1
    shutil.move(str(src), dest)


def save_directly(src: Path, params: processor.Params) -> list[str]:
    res = analyse(src, params)
    if not res["cuts"]:
        broadcast({"event": "warning", "file": src.name, "msg": "Keine Fotos erkannt, Scan bleibt im Eingang"})
        return []
    saved = []
    dpi = processor.read_dpi(src)
    for c in res["cuts"]:
        out = processor.save_image(c.image, OUTPUT_DIR / f"{src.stem}{c.suffix}", SETTINGS["format"],
                                   SETTINGS["quality"], dpi)
        saved.append(out.name)
    _move_done(src)
    broadcast({"event": "done", "file": src.name, "saved": saved})
    return saved


# Nie mehr als MAX_PARALLEL Scans gleichzeitig erkennen: ein 600-dpi-Scan braucht kurzzeitig ~1 GB RAM.
_work_sem = threading.BoundedSemaphore(max(1, int(os.environ.get("MAX_PARALLEL", "2"))))


def process_scan(path: Path) -> None:
    with _work_sem:
        broadcast({"event": "start", "file": path.name})
        try:
            params = params_from()
            if SETTINGS["dryrun"]:
                keys = store_pending(path, params)
                if keys:
                    broadcast({"event": "preview", "file": path.name, "count": len(keys)})
                else:
                    broadcast({"event": "warning", "file": path.name, "msg": "Keine Fotos erkannt"})
            else:
                save_directly(path, params)
        except Exception as e:
            logger.error("Verarbeitung %s: %s", path.name, e, exc_info=True)
            broadcast({"event": "error", "file": path.name, "msg": str(e)})


def _wait_stable(path: Path, timeout: float = 180.0) -> bool:
    """Wartet, bis die Datei fertig geschrieben ist (Größe bleibt gleich, Datei lässt sich öffnen)."""
    last, stable, t0 = -1, 0, time.time()
    while time.time() - t0 < timeout:
        if not path.exists():
            return False
        try:
            size = path.stat().st_size
            with open(path, "rb"):
                pass
        except OSError:
            size = -1
        if size > 0 and size == last:
            stable += 1
            if stable >= 2:
                return True
        else:
            stable = 0
        last = size
        time.sleep(1.0)
    return path.exists()


class ScanHandler(FileSystemEventHandler):
    def __init__(self):
        self._busy: set[Path] = set()
        self._lock = threading.Lock()

    def on_created(self, event):
        self._maybe(event.src_path, event.is_directory)

    def on_moved(self, event):
        self._maybe(event.dest_path, event.is_directory)

    def _maybe(self, path, is_dir):
        if is_dir:
            return
        p = Path(path)
        if p.suffix.lower() not in SUPPORTED or p.parent != INPUT_DIR:
            return
        with self._lock:
            if p in self._busy:
                return
            self._busy.add(p)
        threading.Thread(target=self._handle, args=(p,), daemon=True).start()

    def _handle(self, p: Path):
        try:
            if _wait_stable(p):
                process_scan(p)
        finally:
            with self._lock:
                self._busy.discard(p)


def _item_payload(item: dict) -> dict | None:
    """Nur Einträge mit gespeichertem Vorschaubild; die anderen rechnet _backfill_thumbs im Hintergrund nach."""
    if not item.get("thumb"):
        return None
    payload = dict(item)
    payload["b64"] = payload.pop("thumb")
    return payload


_backfill_lock = threading.Lock()


def _backfill_thumbs() -> None:
    """Vorschaubilder für Einträge ohne thumb (ältere Version) nachrechnen, je Scan gebündelt,
    höchstens MAX_PARALLEL Erkennungen gleichzeitig; die Oberfläche wird je Scan benachrichtigt."""
    if not _backfill_lock.acquire(blocking=False):
        return
    try:
        with _pending_lock:
            todo = [i for i in _pdisk_list_all() if not i.get("thumb")]
        by_src: dict[str, list[dict]] = {}
        for i in todo:
            by_src.setdefault(i["src_path"], []).append(i)
        for src, group in by_src.items():
            done = 0
            with _work_sem:
                for item in group:
                    try:
                        crop = _crop_for_item(item)
                        if crop is None:
                            continue
                        item["size"] = list(crop.size)
                        item["thumb"] = img_to_b64(crop)
                        with _pending_lock:
                            if _pdisk_load(item["key"]):          # inzwischen gelöscht? dann nicht wiederbeleben
                                _pdisk_save(item["key"], item)
                                done += 1
                    except Exception as e:
                        logger.error("Vorschaubild %s: %s", item.get("key"), e, exc_info=True)
            if done:
                broadcast({"event": "preview", "file": Path(src).name, "count": done})
    finally:
        _backfill_lock.release()


def process_existing() -> None:
    """Beim Start: Scans, die schon im Eingang liegen und noch keine Vorschau haben, verarbeiten."""
    time.sleep(2.0)
    threading.Thread(target=_backfill_thumbs, daemon=True).start()
    with _pending_lock:
        known = {i["src_path"] for i in _pdisk_list_all()}
    for f in sorted(INPUT_DIR.iterdir()):
        if f.is_file() and f.suffix.lower() in SUPPORTED and str(f) not in known:
            if _wait_stable(f, timeout=30):
                process_scan(f)


_observer = Observer()
_observer.schedule(ScanHandler(), str(INPUT_DIR), recursive=False)
_observer.start()
threading.Thread(target=process_existing, daemon=True).start()

# ── HTML ──────────────────────────────────────────────────────────────────────
HTML = r"""<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Foto Splitter</title>
<style>
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#f0f0f0;color:#1a1a1a}
header{background:#fff;border-bottom:1px solid #ddd;padding:.85rem 2rem;display:flex;align-items:center;gap:.75rem;position:sticky;top:0;z-index:100;box-shadow:0 1px 4px rgba(0,0,0,.06)}
header h1{font-size:1rem;font-weight:600;flex:1}
.dot{width:8px;height:8px;border-radius:50%;background:#4caf50;flex-shrink:0;animation:pulse 2s infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.4}}
.pill{font-size:11px;padding:3px 10px;border-radius:99px;font-weight:500}
.pill.live{background:#e8f5e9;color:#2e7d32}
.pill.dry{background:#fff3e0;color:#e65100}
main{max-width:1180px;margin:1.5rem auto;padding:0 1.25rem;display:flex;flex-direction:column;gap:1.25rem}
.card{background:#fff;border-radius:12px;border:1px solid #e0e0e0;overflow:hidden}
.card-head{padding:.85rem 1.25rem;border-bottom:1px solid #eee;display:flex;align-items:center;justify-content:space-between;gap:.5rem;flex-wrap:wrap}
.card-head h2{font-size:13px;font-weight:600;color:#444}
.card-body{padding:1.25rem}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:.4rem 2rem}
.srow{display:flex;align-items:center;gap:.75rem;margin-bottom:.9rem}
.srow label{font-size:12px;color:#666;width:140px;flex-shrink:0}
.srow input[type=range]{flex:1;accent-color:#1a1a1a;cursor:pointer}
.srow input[type=number]{width:70px;padding:5px 8px;border:1px solid #ddd;border-radius:6px;font-size:13px;text-align:center}
.srow select{flex:1;max-width:260px;padding:6px 10px;border:1px solid #ddd;border-radius:6px;font-size:13px;background:#fff}
.hint{font-size:11px;color:#999;margin-top:-.5rem;margin-bottom:.9rem;padding-left:152px}
.tog{display:flex;align-items:center;gap:10px}
.toggle{position:relative;width:44px;height:24px;flex-shrink:0}
.toggle input{opacity:0;width:0;height:0}
.sl{position:absolute;inset:0;background:#ccc;border-radius:24px;cursor:pointer;transition:background .2s}
.sl::before{content:'';position:absolute;width:18px;height:18px;left:3px;top:3px;background:#fff;border-radius:50%;transition:transform .2s}
.toggle input:checked+.sl{background:#2e7d32}
.toggle input:checked+.sl::before{transform:translateX(20px)}
.toggle.warm input:checked+.sl{background:#f57c00}
.btn{padding:7px 16px;border:1px solid #ccc;border-radius:7px;background:#fff;font-size:13px;cursor:pointer;white-space:nowrap;transition:all .15s}
.btn:hover{background:#f5f5f5}
.btn.save{background:#1a1a1a;color:#fff;border-color:#1a1a1a}.btn.save:hover{background:#333}
.btn.recut{background:#1565c0;color:#fff;border-color:#1565c0}.btn.recut:hover{background:#1976d2}
.btn.go{background:#2e7d32;color:#fff;border-color:#2e7d32;font-weight:600}.btn.go:hover{background:#388e3c}
.btn.sm{padding:4px 10px;font-size:12px}
.btn:disabled{opacity:.4;cursor:default}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:.75rem}
.stat{background:#fff;border-radius:10px;border:1px solid #e0e0e0;padding:.85rem 1rem}
.stat .lbl{font-size:11px;color:#999;text-transform:uppercase;letter-spacing:.04em;margin-bottom:3px}
.stat .val{font-size:1.5rem;font-weight:600}
#drop{border:2px dashed #ccc;border-radius:10px;padding:1.2rem;text-align:center;color:#888;font-size:13px;cursor:pointer;transition:all .15s}
#drop.over{border-color:#1565c0;background:#e3f2fd;color:#1565c0}
.scan{border:1px solid #e6e6e6;border-radius:10px;margin-bottom:1rem;overflow:hidden}
.scan-head{display:flex;align-items:center;gap:.75rem;padding:.6rem .9rem;background:#fafafa;border-bottom:1px solid #eee;font-size:12px;color:#666;flex-wrap:wrap}
.scan-head strong{color:#1a1a1a;font-size:13px}
.scan-head .grow{flex:1}
.scan-body{display:grid;grid-template-columns:260px 1fr;gap:.9rem;padding:.9rem}
.scan-ov img{width:100%;border-radius:6px;border:1px solid #ddd;cursor:zoom-in;background:#eee}
.scan-ov .cap{font-size:11px;color:#999;margin-top:4px;text-align:center}
.pgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:10px;align-content:start}
.pc{background:#fff;border-radius:10px;border:2px solid #4caf50;overflow:hidden;transition:all .15s}
.pc.rej{border-color:#e53935;opacity:.4}
.pc.unsure{border-color:#fb8c00}
.pc img{width:100%;display:block;max-height:170px;object-fit:contain;background:#f5f5f5;cursor:zoom-in}
.pc-foot{padding:7px 10px;display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:4px}
.pc-name{font-size:11px;color:#888;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1;line-height:1.4}
.pc-name b{color:#333;font-weight:600}
.badge{display:inline-block;font-size:10px;padding:1px 6px;border-radius:99px;background:#fff3e0;color:#e65100;margin-left:4px}
.ico{border:1px solid #ddd;background:#fff;border-radius:5px;padding:2px 7px;font-size:12px;cursor:pointer;line-height:1.5}
.ico:hover{background:#f5f5f5}
.ico.g{border-color:#4caf50;color:#2e7d32}.ico.g:hover{background:#f1f8e9}
.ico.r{border-color:#e53935;color:#c62828}.ico.r:hover{background:#fef2f2}
.ico.b{border-color:#1565c0;color:#1565c0}.ico.b:hover{background:#e3f2fd}
#log{height:240px;overflow-y:auto;font-family:monospace;font-size:12px}
.lr{padding:3px 1.25rem;display:flex;gap:.75rem;border-left:3px solid transparent}
.lr.done{border-color:#4caf50}.lr.error{border-color:#f44336;background:#fef2f2}
.lr.warning{border-color:#ff9800}.lr.start{border-color:#2196f3}.lr.preview{border-color:#9c27b0}
.lt{color:#bbb;flex-shrink:0}.lf{font-weight:500}.lm{color:#666}
#lb{display:none;position:fixed;inset:0;background:rgba(0,0,0,.92);z-index:998;align-items:center;justify-content:center;cursor:zoom-out}
#lb.on{display:flex}
#lb img{max-width:96vw;max-height:94vh;object-fit:contain}
/* Crop editor */
#ce{display:none;position:fixed;inset:0;background:rgba(0,0,0,.92);z-index:999;flex-direction:column;align-items:center;justify-content:center;gap:12px}
#ce.on{display:flex}
#ce-info{color:#aaa;font-size:12px}
#ce-wrap{position:relative;display:inline-block;user-select:none}
#ce-img{display:block;max-width:88vw;max-height:72vh;object-fit:contain;cursor:crosshair}
#ce-sel{position:absolute;border:2px solid #fff;background:rgba(255,255,255,.1);pointer-events:none;display:none;box-sizing:border-box}
.ce-h{position:absolute;width:12px;height:12px;background:#fff;border:2px solid #333;border-radius:2px}
.ce-h.tl{top:-6px;left:-6px;cursor:nwse-resize}.ce-h.tr{top:-6px;right:-6px;cursor:nesw-resize}
.ce-h.bl{bottom:-6px;left:-6px;cursor:nesw-resize}.ce-h.br{bottom:-6px;right:-6px;cursor:nwse-resize}
#ce-btns{display:flex;gap:8px}
#ce-btns button{padding:8px 20px;border-radius:7px;border:none;font-size:13px;cursor:pointer;font-weight:500}
#ce-apply{background:#2e7d32;color:#fff}
#ce-reset{background:#555;color:#fff}
#ce-cancel{background:#333;color:#fff}
@media(max-width:760px){.stats{grid-template-columns:1fr 1fr}.grid2{grid-template-columns:1fr}.scan-body{grid-template-columns:1fr}.hint{padding-left:0}}
</style>
</head>
<body>
<header>
  <span class="dot"></span>
  <h1>Foto Splitter</h1>
  <span class="pill dry" id="mode-pill">Vorschau</span>
</header>
<main>

<div class="card">
  <div class="card-head">
    <h2>Einstellungen</h2>
    <div style="display:flex;gap:8px;align-items:center">
      <span id="save-msg" style="font-size:12px;color:#2e7d32"></span>
      <button class="btn save" onclick="saveSettings()">Speichern</button>
    </div>
  </div>
  <div class="card-body">
    <div class="grid2">
      <div>
        <div class="srow">
          <label>Hintergrund</label>
          <select id="s-bg">
            <option value="auto">Automatisch erkennen</option>
            <option value="white">Weiß (Deckel zu)</option>
            <option value="black">Schwarz (Deckel offen / schwarze Unterlage)</option>
          </select>
        </div>
        <div class="srow">
          <label>Randkorrektur (px)</label>
          <input type="range" id="r-pad" min="-30" max="30" value="-3" oninput="sync('pad',this.value)">
          <input type="number" id="n-pad" min="-200" max="200" value="-3" oninput="sync('pad',this.value)">
        </div>
        <div class="hint">negativ = innen beschneiden (Schattensaum weg), positiv = etwas Hintergrund mitnehmen</div>
        <div class="srow">
          <label>Empfindlichkeit</label>
          <input type="range" id="r-sens" min="0" max="100" value="50" oninput="sync('sens',this.value)">
          <input type="number" id="n-sens" min="0" max="100" value="50" oninput="sync('sens',this.value)">
        </div>
        <div class="hint">höher = auch sehr helle Fotos auf weißem Hintergrund trennen; niedriger bei Fleckenalarm</div>
      </div>
      <div>
        <div class="srow">
          <label>Mindestgröße (%)</label>
          <input type="number" id="n-minarea" min="0.05" max="50" step="0.05" value="0.5" style="width:84px">
          <span style="font-size:11px;color:#999">der Scanfläche, kleinere Flecken werden ignoriert</span>
        </div>
        <div class="srow">
          <label>Rotation</label>
          <select id="s-rot">
            <option value="0">Keine</option>
            <option value="90">90° im Uhrzeigersinn</option>
            <option value="-90">90° gegen den Uhrzeigersinn</option>
            <option value="180">180°</option>
          </select>
        </div>
        <div class="srow">
          <label>Ausgabeformat</label>
          <select id="s-fmt">
            <option value="jpg">JPEG, Qualität 95 (ohne Farbunterabtastung)</option>
            <option value="png">PNG, verlustfrei (große Dateien)</option>
          </select>
        </div>
        <div class="srow">
          <label>Begradigen</label>
          <div class="tog">
            <label class="toggle"><input type="checkbox" id="s-deskew" checked><span class="sl"></span></label>
            <span style="font-size:13px">schiefe Fotos gerade ziehen</span>
          </div>
        </div>
        <div class="srow">
          <label>Modus</label>
          <div class="tog">
            <label class="toggle warm"><input type="checkbox" id="s-dry" onchange="onDryChange(this.checked)"><span class="sl"></span></label>
            <span id="dry-lbl" style="font-size:13px;font-weight:500">Vorschau</span>
          </div>
        </div>
        <div class="hint" style="padding-left:0">Vorschau: Ergebnis hier prüfen, dann GO. Live: sofort speichern.</div>
      </div>
    </div>
  </div>
</div>

<div class="card">
  <div class="card-body" style="padding:.9rem 1.25rem">
    <div id="drop" onclick="document.getElementById('file').click()">Scans hierher ziehen oder klicken zum Hochladen (JPG, PNG, TIFF)</div>
    <input type="file" id="file" multiple accept="image/*" style="display:none" onchange="upload(this.files)">
  </div>
</div>

<div class="stats">
  <div class="stat"><div class="lbl">Eingang</div><div class="val" id="st-pending">—</div></div>
  <div class="stat"><div class="lbl">Verarbeitet</div><div class="val" id="st-done">0</div></div>
  <div class="stat"><div class="lbl">Fotos gespeichert</div><div class="val" id="st-photos">0</div></div>
  <div class="stat"><div class="lbl">Fehler</div><div class="val" id="st-err" style="color:#e53935">0</div></div>
</div>

<div class="card" id="preview-card" style="display:none">
  <div class="card-head">
    <h2>Vorschau</h2>
    <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
      <span id="sel-count" style="font-size:12px;color:#888"></span>
      <button class="btn" onclick="selAll(true)">Alle ✓</button>
      <button class="btn" onclick="selAll(false)">Alle ✕</button>
      <button class="btn recut" id="btn-recut" onclick="recut()">↺ Alle neu schneiden</button>
      <button class="btn go" id="btn-go" onclick="commitSelected()">GO — Speichern</button>
    </div>
  </div>
  <div class="card-body" id="scans"></div>
</div>

<div class="card">
  <div class="card-head">
    <h2>Log</h2>
    <button class="btn" onclick="document.getElementById('log').innerHTML=''" style="padding:3px 10px;font-size:11px">Leeren</button>
  </div>
  <div id="log"></div>
</div>

</main>

<div id="lb" onclick="this.classList.remove('on')"><img id="lb-img" src=""></div>

<!-- Crop editor -->
<div id="ce">
  <div id="ce-info">Ziehe einen Rahmen — Ecken zum Anpassen</div>
  <div id="ce-wrap">
    <img id="ce-img" src="" draggable="false">
    <div id="ce-sel">
      <div class="ce-h tl"></div><div class="ce-h tr"></div>
      <div class="ce-h bl"></div><div class="ce-h br"></div>
    </div>
  </div>
  <div id="ce-btns">
    <button id="ce-apply" onclick="cropApply()">✓ Übernehmen</button>
    <button id="ce-reset" onclick="cropReset()">↺ Reset</button>
    <button id="ce-cancel" onclick="document.getElementById('ce').classList.remove('on')">✕ Abbrechen</button>
  </div>
</div>

<script>
let items = {};
let cntDone=0, cntPhotos=0, cntErr=0;
const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

function sync(id, val) { $('r-'+id).value = val; $('n-'+id).value = val; }
function onDryChange(on) {
  $('dry-lbl').textContent = on ? 'Vorschau' : 'Live';
  $('mode-pill').textContent = on ? 'Vorschau' : 'Live';
  $('mode-pill').className = 'pill ' + (on ? 'dry' : 'live');
}
function currentParams() {
  return {
    background: $('s-bg').value,
    padding: +$('n-pad').value,
    sensitivity: +$('n-sens').value,
    min_area_pct: +$('n-minarea').value,
    rotation: +$('s-rot').value,
    deskew: $('s-deskew').checked,
    dryrun: $('s-dry').checked,
    format: $('s-fmt').value,
  };
}
function applySettings(d) {
  $('s-bg').value = d.background; sync('pad', d.padding); sync('sens', d.sensitivity);
  $('n-minarea').value = d.min_area_pct; $('s-rot').value = d.rotation;
  $('s-deskew').checked = !!d.deskew; $('s-dry').checked = !!d.dryrun; onDryChange(!!d.dryrun);
  $('s-fmt').value = d.format || 'jpg';
}
fetch('/api/settings').then(r=>r.json()).then(applySettings);

function saveSettings() {
  fetch('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(currentParams())})
    .then(r=>r.json()).then(()=>{ const m=$('save-msg'); m.textContent='✓ Gespeichert'; setTimeout(()=>m.textContent='',2500); });
}
function updatePending() { fetch('/api/pending').then(r=>r.json()).then(d=>{ $('st-pending').textContent=d.count; }); }
updatePending(); setInterval(updatePending, 4000);

// Upload
const drop = $('drop');
['dragenter','dragover'].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.add('over'); }));
['dragleave','drop'].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.remove('over'); }));
drop.addEventListener('drop', e => upload(e.dataTransfer.files));
function upload(files) {
  if (!files || !files.length) return;
  const fd = new FormData();
  [...files].forEach(f => fd.append('files', f));
  drop.textContent = 'Lade hoch…';
  fetch('/api/upload', {method:'POST', body: fd}).then(r=>r.json()).then(d=>{
    drop.textContent = 'Scans hierher ziehen oder klicken zum Hochladen (JPG, PNG, TIFF)';
    log('start','Upload', d.saved.length + ' Datei(en): ' + d.saved.join(', '));
    $('file').value = '';
  }).catch(e=>{ drop.textContent='Upload fehlgeschlagen'; log('error','Upload',String(e)); });
}

function loadPendingItems() {
  fetch('/api/pending-items').then(r=>r.json()).then(data=>{
    const seen = new Set();
    data.forEach(item => {
      seen.add(item.key);
      if (!items[item.key]) items[item.key] = {...item, selected: true};
      else Object.assign(items[item.key], item);
    });
    Object.keys(items).forEach(k => { if (!seen.has(k)) delete items[k]; });
    renderPreview();
  });
}
loadPendingItems();

const es = new EventSource('/events');
es.onmessage = e => {
  const d = JSON.parse(e.data);
  if (d.event==='preview') { log('preview',d.file,d.count+' Foto(s) erkannt'); loadPendingItems(); }
  else if (d.event==='done') {
    cntDone++; cntPhotos+=d.saved.length;
    $('st-done').textContent=cntDone; $('st-photos').textContent=cntPhotos;
    log('done',d.file,'→ '+d.saved.join(', '));
  } else if (d.event==='error') { cntErr++; $('st-err').textContent=cntErr; log('error',d.file,d.msg); }
  else if (d.event==='start') { log('start',d.file,'wird verarbeitet…'); }
  else if (d.event==='warning') { log('warning',d.file,d.msg); }
};

function log(cls,file,msg){
  const el=$('log');
  const t=new Date().toLocaleTimeString('de-DE');
  el.insertAdjacentHTML('beforeend',
    `<div class="lr ${cls}"><span class="lt">${t}</span><span class="lf">${esc(file)}</span><span class="lm">${esc(msg)}</span></div>`);
  el.scrollTop=el.scrollHeight;
}

function renderPreview(){
  const wrap=$('scans');
  const all=Object.values(items);
  if(!all.length){ $('preview-card').style.display='none'; wrap.innerHTML=''; return; }
  const groups={};
  all.forEach(i=>{ (groups[i.src_path] ||= []).push(i); });
  wrap.innerHTML='';
  Object.entries(groups).forEach(([src,list])=>{
    list.sort((a,b)=>(a.photo.index-b.photo.index)||a.key.localeCompare(b.key));
    const f=list[0];
    const sec=document.createElement('div'); sec.className='scan';
    sec.innerHTML=`
      <div class="scan-head"><strong>${esc(f.file)}</strong><span>${list.length} Foto(s) · Scan ${f.scan_size[0]}×${f.scan_size[1]} px</span>
        <div class="grow"></div>
        <button class="btn sm" data-act="recut">↺ Neu schneiden</button>
        <button class="btn sm" data-act="discard">Scan verwerfen</button></div>
      <div class="scan-body">
        <div class="scan-ov"><img src="/api/scan/${encodeURIComponent(f.key)}?t=${f.stamp}" title="Erkannte Rahmen (grün = sicher, orange = unsicher)"><div class="cap">erkannte Rahmen</div></div>
        <div class="pgrid"></div></div>`;
    sec.querySelector('[data-act=recut]').onclick=()=>recut([src]);
    sec.querySelector('[data-act=discard]').onclick=()=>discard(src);
    sec.querySelector('.scan-ov img').onclick=e=>{ $('lb-img').src=e.target.src; $('lb').classList.add('on'); };
    const grid=sec.querySelector('.pgrid');
    list.forEach(item=>{
      const unsure=item.photo.confidence<0.6;
      const div=document.createElement('div');
      div.className='pc'+(item.selected?'':' rej')+(unsure&&item.selected?' unsure':'');
      const notes=(item.photo.notes||[]).join('; ');
      div.innerHTML=`
        <img src="${item.b64}" title="Klicken zum Zuschneiden">
        <div class="pc-foot">
          <span class="pc-name"><b>${esc(item.file+(item.out_suffix||item.suffix))}.jpg</b>${unsure?'<span class="badge" title="'+esc(notes)+'">unsicher</span>':''}<br>
            <span style="color:#aaa">${item.size[0]}×${item.size[1]} px · ${(item.photo.angle>=0?'+':'')+item.photo.angle.toFixed(1)}°${item.manual_crop?' · manuell':''}${item.rotate?' · '+item.rotate+'° gedreht':''}</span>
          </span>
          <div style="display:flex;gap:4px">
            <button class="ico b" title="Zuschneiden">✂</button>
            <button class="ico" title="90° nach links drehen">↺</button>
            <button class="ico" title="90° nach rechts drehen">↻</button>
            <button class="ico" title="Kopie anlegen (z. B. wenn zwei Fotos als eins erkannt wurden)">⧉</button>
            <button class="ico g" title="Auswählen">${item.selected?'✓':'+'}</button>
            <button class="ico r" title="Entfernen">✕</button>
          </div>
        </div>`;
      div.querySelector('img').onclick=()=>openCrop(item.key);
      const b=div.querySelectorAll('button');
      b[0].onclick=()=>openCrop(item.key); b[1].onclick=()=>rotate(item.key,270); b[2].onclick=()=>rotate(item.key,90);
      b[3].onclick=()=>duplicate(item.key); b[4].onclick=()=>toggle(item.key); b[5].onclick=()=>removeItem(item.key);
      grid.appendChild(div);
    });
    wrap.appendChild(sec);
  });
  const sel=all.filter(i=>i.selected).length;
  $('sel-count').textContent=sel+' von '+all.length+' ausgewählt';
  $('preview-card').style.display='';
}

function duplicate(key){
  fetch('/api/duplicate',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({key})})
    .then(r=>r.json()).then(d=>{ if(d.error){log('error','Kopie',d.error);return;} items[d.key]={...d,selected:true}; renderPreview(); openCrop(d.key); });
}
function rotate(key,deg){
  fetch('/api/rotate',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({key,deg})})
    .then(r=>r.json()).then(d=>{ if(d.error){log('error','Drehen',d.error);return;} Object.assign(items[key],d); renderPreview(); });
}
function toggle(key){items[key].selected=!items[key].selected;renderPreview();}
function removeItem(key){delete items[key];renderPreview();}
function selAll(v){Object.values(items).forEach(i=>i.selected=v);renderPreview();}

function recut(srcPaths){
  if(!srcPaths) srcPaths=[...new Set(Object.values(items).map(i=>i.src_path))];
  if(!srcPaths.length)return;
  const btn=$('btn-recut');
  btn.disabled=true;btn.textContent='Läuft…';
  const p=currentParams(); delete p.dryrun;
  fetch('/api/recut',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({src_paths:srcPaths,params:p})
  }).then(r=>r.json()).then(data=>{
    btn.disabled=false;btn.textContent='↺ Alle neu schneiden';
    const prev={};Object.values(items).forEach(i=>prev[i.key]=i.selected);
    Object.keys(items).forEach(k=>{if(srcPaths.includes(items[k].src_path))delete items[k];});
    data.forEach(item=>{items[item.key]={...item,selected:prev[item.key]!==false};});
    renderPreview();
    log('preview','Neu geschnitten',data.length+' Foto(s)');
  }).catch(e=>{btn.disabled=false;btn.textContent='↺ Alle neu schneiden';log('error','Recut',String(e));});
}

function discard(src){
  if(!confirm('Diesen Scan ohne Speichern nach done verschieben?'))return;
  fetch('/api/discard',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({src_paths:[src]})})
    .then(r=>r.json()).then(()=>{ Object.keys(items).forEach(k=>{if(items[k].src_path===src)delete items[k];}); renderPreview(); log('warning','Verworfen',src.split(/[\\/]/).pop()); });
}

function commitSelected(){
  const sel=Object.values(items).filter(i=>i.selected);
  if(!sel.length){alert('Keine Fotos ausgewählt.');return;}
  const btn=$('btn-go');
  btn.disabled=true;btn.textContent='Speichert…';
  fetch('/api/commit',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify(sel.map(i=>({key:i.key,src_path:i.src_path})))
  }).then(r=>r.json()).then(r=>{
    // Zähler „Fotos gespeichert“ pflegen die done-Ereignisse je Scan, hier nicht noch einmal addieren
    log('done','Gespeichert',r.saved.join(', '));
    loadPendingItems();
    btn.disabled=false;btn.textContent='GO — Speichern';
  }).catch(e=>{btn.disabled=false;btn.textContent='GO — Speichern';log('error','Commit',String(e));});
}

// ── Crop editor ───────────────────────────────────────────────────────────────
let _ceKey=null, _ceSel={x:0,y:0,w:0,h:0}, _ceDrag=null;

function openCrop(key){
  _ceKey=key;
  const img=$('ce-img');
  $('ce-info').textContent='Originalbild wird geladen…';
  img.onload=()=>{
    const iw=img.naturalWidth,ih=img.naturalHeight;
    const mc=items[key].manual_crop;
    _ceSel= mc ? {x:mc.x,y:mc.y,w:mc.w,h:mc.h} : {x:0,y:0,w:iw,h:ih};
    $('ce').classList.add('on');
    updateSel();
  };
  img.onerror=()=>{img.src=items[key].b64;};
  img.src='/api/original/'+encodeURIComponent(key)+'?t='+Date.now();
}
function cropReset(){ const img=$('ce-img'); _ceSel={x:0,y:0,w:img.naturalWidth,h:img.naturalHeight}; updateSel(); }
function updateSel(){
  const img=$('ce-img');
  const ir=img.getBoundingClientRect();
  const wr=$('ce-wrap').getBoundingClientRect();
  const sx=ir.width/img.naturalWidth, sy=ir.height/img.naturalHeight;
  const sel=$('ce-sel');
  sel.style.display='block';
  sel.style.left=(_ceSel.x*sx+(ir.left-wr.left))+'px';
  sel.style.top=(_ceSel.y*sy+(ir.top-wr.top))+'px';
  sel.style.width=(_ceSel.w*sx)+'px';
  sel.style.height=(_ceSel.h*sy)+'px';
  $('ce-info').textContent=`${img.naturalWidth}×${img.naturalHeight} px — Auswahl ${Math.round(_ceSel.w)}×${Math.round(_ceSel.h)} px (Ziehen = neuer Rahmen, Ecken = anpassen)`;
}
function clamp(v,lo,hi){return Math.max(lo,Math.min(hi,v));}
function getScales(){ const img=$('ce-img'); const ir=img.getBoundingClientRect(); return {sx:img.naturalWidth/ir.width, sy:img.naturalHeight/ir.height, ir}; }

const ceWrap=$('ce-wrap');
ceWrap.addEventListener('mousedown',e=>{
  e.preventDefault();
  const img=$('ce-img');
  const {sx,sy,ir}=getScales();
  for(const h of document.querySelectorAll('.ce-h')){
    const hr=h.getBoundingClientRect();
    if(Math.abs(e.clientX-(hr.left+hr.width/2))<10 && Math.abs(e.clientY-(hr.top+hr.height/2))<10){
      const type=[...h.classList].find(c=>['tl','tr','bl','br'].includes(c));
      _ceDrag={type,sx,sy,origSel:{..._ceSel},sx0:e.clientX,sy0:e.clientY};
      return;
    }
  }
  const ix=(e.clientX-ir.left)*sx, iy=(e.clientY-ir.top)*sy;
  if(ix<0||iy<0||ix>img.naturalWidth||iy>img.naturalHeight)return;
  _ceSel={x:ix,y:iy,w:0,h:0};
  _ceDrag={type:'new',sx,sy,origSel:{x:ix,y:iy,w:0,h:0},sx0:e.clientX,sy0:e.clientY};
  updateSel();
});
document.addEventListener('mousemove',e=>{
  if(!_ceDrag)return;
  const {type,sx,sy,origSel,sx0,sy0}=_ceDrag;
  const dx=(e.clientX-sx0)*sx, dy=(e.clientY-sy0)*sy;
  const img=$('ce-img');
  const NW=img.naturalWidth,NH=img.naturalHeight;
  const o=origSel;
  if(type==='new'){
    const x1=clamp(o.x+dx,0,NW),y1=clamp(o.y+dy,0,NH);
    _ceSel={x:Math.min(o.x,x1),y:Math.min(o.y,y1),w:Math.abs(x1-o.x),h:Math.abs(y1-o.y)};
  }else if(type==='br'){_ceSel={x:o.x,y:o.y,w:clamp(o.w+dx,10,NW-o.x),h:clamp(o.h+dy,10,NH-o.y)};}
  else if(type==='tl'){const nx=clamp(o.x+dx,0,o.x+o.w-10),ny=clamp(o.y+dy,0,o.y+o.h-10);_ceSel={x:nx,y:ny,w:o.w-(nx-o.x),h:o.h-(ny-o.y)};}
  else if(type==='tr'){const ny=clamp(o.y+dy,0,o.y+o.h-10);_ceSel={x:o.x,y:ny,w:clamp(o.w+dx,10,NW-o.x),h:o.h-(ny-o.y)};}
  else if(type==='bl'){const nx=clamp(o.x+dx,0,o.x+o.w-10);_ceSel={x:nx,y:o.y,w:o.w-(nx-o.x),h:clamp(o.h+dy,10,NH-o.y)};}
  updateSel();
});
document.addEventListener('mouseup',()=>_ceDrag=null);
ceWrap.addEventListener('touchstart',e=>{const t=e.touches[0];ceWrap.dispatchEvent(new MouseEvent('mousedown',{clientX:t.clientX,clientY:t.clientY,bubbles:true}));},{passive:false});
document.addEventListener('touchmove',e=>{if(!_ceDrag)return;const t=e.touches[0];document.dispatchEvent(new MouseEvent('mousemove',{clientX:t.clientX,clientY:t.clientY}));e.preventDefault();},{passive:false});
document.addEventListener('touchend',()=>document.dispatchEvent(new MouseEvent('mouseup')));

function cropApply(){
  if(!_ceKey||_ceSel.w<5||_ceSel.h<5){$('ce').classList.remove('on');return;}
  const img=$('ce-img');
  const full = _ceSel.x<1 && _ceSel.y<1 && _ceSel.w>=img.naturalWidth-1 && _ceSel.h>=img.naturalHeight-1;
  $('ce-apply').disabled=true; $('ce-apply').textContent='…';
  fetch('/api/crop',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify(full ? {key:_ceKey, reset:true} : {key:_ceKey,x:Math.round(_ceSel.x),y:Math.round(_ceSel.y),w:Math.round(_ceSel.w),h:Math.round(_ceSel.h)})
  }).then(r=>r.json()).then(d=>{
    Object.assign(items[_ceKey], d);
    renderPreview();
    $('ce').classList.remove('on');
    $('ce-apply').disabled=false; $('ce-apply').textContent='✓ Übernehmen';
    log('preview',items[_ceKey].file+items[_ceKey].suffix, full ? 'manueller Zuschnitt entfernt' : 'manuell zugeschnitten: '+d.size[0]+'×'+d.size[1]+' px');
  });
}
</script>
</body>
</html>"""


# ── API ───────────────────────────────────────────────────────────────────────
@app.route("/")
def index():
    return HTML


@app.route("/api/settings", methods=["GET"])
def get_settings():
    return jsonify(SETTINGS)


@app.route("/api/settings", methods=["POST"])
def post_settings():
    data = request.get_json(force=True) or {}
    for k in DEFAULTS:
        if k in data:
            SETTINGS[k] = data[k]
    SETTINGS.update(params_from(SETTINGS).to_dict())      # normalisieren (Typen, Wertebereiche)
    SETTINGS["dryrun"] = bool(SETTINGS["dryrun"])
    SETTINGS["format"] = "png" if str(SETTINGS.get("format", "jpg")).lower() == "png" else "jpg"
    SETTINGS["quality"] = int(max(50, min(100, int(SETTINGS.get("quality", 95)))))
    save_settings()
    return jsonify({"msg": "OK", "settings": SETTINGS})


@app.route("/api/pending")
def api_pending():
    files = [f for f in INPUT_DIR.iterdir() if f.is_file() and f.suffix.lower() in SUPPORTED]
    return jsonify({"count": len(files)})


@app.route("/api/pending-items")
def api_pending_items():
    with _pending_lock:
        items = _pdisk_list_all()
    result = [p for p in (_item_payload(i) for i in items) if p]
    if len(result) < len(items):
        threading.Thread(target=_backfill_thumbs, daemon=True).start()
    return jsonify(result)


@app.route("/api/scan/<key>")
def api_scan(key):
    with _pending_lock:
        item = _pdisk_load(key)
    if not item:
        return jsonify({"error": "not found"}), 404
    src = Path(item["src_path"])
    if not src.exists():
        return jsonify({"error": "source not found"}), 404
    res = analyse(src, params_from(item.get("params")))
    return send_file(BytesIO(res["overlay"]), mimetype="image/jpeg", max_age=0)


@app.route("/api/upload", methods=["POST"])
def api_upload():
    saved = []
    for f in request.files.getlist("files"):
        name = Path(f.filename or "scan.jpg").name
        if Path(name).suffix.lower() not in SUPPORTED:
            continue
        dest = INPUT_DIR / name
        i = 1
        while dest.exists():
            dest = INPUT_DIR / f"{Path(name).stem}_{i}{Path(name).suffix}"
            i += 1
        tmp = dest.with_name(dest.name + ".part")
        f.save(tmp)
        tmp.rename(dest)                      # Watcher reagiert auf das Umbenennen
        saved.append(dest.name)
    return jsonify({"saved": saved})


@app.route("/api/recut", methods=["POST"])
def api_recut():
    data = request.get_json(force=True) or {}
    params = params_from(data.get("params") or {})
    results = []
    for sp in data.get("src_paths", []):
        src = Path(sp)
        if not src.exists():
            continue
        try:
            for key in store_pending(src, params):
                with _pending_lock:
                    item = _pdisk_load(key)
                if item:
                    payload = _item_payload(item)
                    if payload:
                        results.append(payload)
        except Exception as e:
            logger.error("Recut %s: %s", sp, e, exc_info=True)
            broadcast({"event": "error", "file": src.name, "msg": str(e)})
    return jsonify(results)


@app.route("/api/discard", methods=["POST"])
def api_discard():
    data = request.get_json(force=True) or {}
    moved = []
    for sp in data.get("src_paths", []):
        src = Path(sp)
        if src.exists() and src.parent == INPUT_DIR:
            with _pending_lock:
                _pdisk_clear_for_src(str(src))
            _move_done(src)
            moved.append(src.name)
    return jsonify({"moved": moved})


@app.route("/api/duplicate", methods=["POST"])
def api_duplicate():
    """Legt eine Kopie eines Vorschau-Eintrags an, z. B. um aus einer verschmolzenen Fläche zwei Fotos zu schneiden."""
    data = request.get_json(force=True) or {}
    key = data.get("key", "")
    with _pending_lock:
        item = _pdisk_load(key)
    if not item:
        return jsonify({"error": "not found"}), 404
    base = item["suffix"]
    for letter in "bcdefgh":
        new_suffix = f"{base}{letter}"
        new_key = item["file"] + new_suffix
        if _pdisk_load(new_key) is None:
            break
    else:
        return jsonify({"error": "zu viele Kopien"}), 400
    copy = {**item, "key": new_key, "out_suffix": new_suffix, "manual_crop": None, "stamp": int(time.time())}
    if item.get("manual_crop"):      # Vorschaubild zeigt den Zuschnitt, die Kopie startet ungeschnitten
        crop = _crop_for_item(copy)
        if crop is None:
            return jsonify({"error": "source not found"}), 404
        copy["size"], copy["thumb"] = list(crop.size), img_to_b64(crop)
    with _pending_lock:
        _pdisk_save(new_key, copy)
    payload = _item_payload(copy)
    return jsonify(payload or {"error": "source not found"}), (200 if payload else 404)


@app.route("/api/original/<key>")
def api_original(key):
    with _pending_lock:
        item = _pdisk_load(key)
    if not item:
        return jsonify({"error": "not found"}), 404
    try:
        img = _crop_for_item(item, with_manual=False)
        if img is None:
            return jsonify({"error": "not found"}), 404
        buf = BytesIO()
        img.save(buf, "JPEG", quality=92)
        buf.seek(0)
        return send_file(buf, mimetype="image/jpeg", download_name=f"{key}.jpg", max_age=0)
    except Exception as e:
        logger.error("Original %s: %s", key, e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.route("/api/rotate", methods=["POST"])
def api_rotate():
    """Dreht ein Foto um 90 (rechts), 180 oder 270 (= 90 links) Grad; ein manueller Zuschnitt dreht mit."""
    data = request.get_json(force=True) or {}
    key = data.get("key", "")
    deg = int(data.get("deg", 90)) % 360
    if deg not in (90, 180, 270):
        return jsonify({"error": "deg muss 90, 180 oder 270 sein"}), 400
    with _pending_lock:
        item = _pdisk_load(key)
    if not item:
        return jsonify({"error": "not found"}), 404
    try:
        base = _crop_for_item(item, with_manual=False)      # Bild vor dieser Drehung
        if base is None:
            return jsonify({"error": "source not found"}), 404
        if item.get("manual_crop"):
            item["manual_crop"] = _rotate_rect(item["manual_crop"], base.size, deg)
        item["rotate"] = (int(item.get("rotate") or 0) + deg) % 360
        crop = _crop_for_item(item)
        item["size"] = list(crop.size)
        item["thumb"] = img_to_b64(crop)
        with _pending_lock:
            _pdisk_save(key, item)
        return jsonify({"b64": item["thumb"], "size": item["size"], "rotate": item["rotate"],
                        "manual_crop": item["manual_crop"]})
    except Exception as e:
        logger.error("Drehen %s: %s", key, e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.route("/api/crop", methods=["POST"])
def api_crop():
    data = request.get_json(force=True) or {}
    key = data.get("key", "")
    with _pending_lock:
        item = _pdisk_load(key)
    if not item:
        return jsonify({"error": "not found"}), 404
    try:
        if data.get("reset"):
            item["manual_crop"] = None
        else:
            item["manual_crop"] = {k: int(data[k]) for k in ("x", "y", "w", "h")}
        crop = _crop_for_item(item)
        if crop is None:
            return jsonify({"error": "source not found"}), 404
        item["size"] = list(crop.size)
        item["thumb"] = img_to_b64(crop)
        with _pending_lock:
            _pdisk_save(key, item)
        return jsonify({"b64": item["thumb"], "size": item["size"], "manual_crop": item["manual_crop"]})
    except Exception as e:
        logger.error("Crop %s: %s", key, e, exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.route("/api/commit", methods=["POST"])
def api_commit():
    data = request.get_json(force=True) or []
    by_src: dict[str, list[str]] = {}
    for entry in data:
        by_src.setdefault(entry["src_path"], []).append(entry["key"])
    saved = []
    for sp, keys in by_src.items():
        src = Path(sp)
        if not src.exists():
            logger.warning("Commit: Quelle fehlt %s", sp)
            continue
        try:
            saved_here = []
            dpi = processor.read_dpi(src)
            for key in keys:
                with _pending_lock:
                    item = _pdisk_load(key)
                if not item:
                    continue
                img = _crop_for_item(item)
                if img is None:
                    continue
                out = processor.save_image(img, OUTPUT_DIR / f"{item['file']}{item.get('out_suffix') or item['suffix']}",
                                           SETTINGS["format"], SETTINGS["quality"], dpi)
                saved_here.append(out.name)
            with _pending_lock:
                _pdisk_clear_for_src(str(src))
            _move_done(src)
            saved.extend(saved_here)
            broadcast({"event": "done", "file": src.name, "saved": saved_here})
        except Exception as e:
            logger.error("Commit %s: %s", sp, e, exc_info=True)
            broadcast({"event": "error", "file": src.name, "msg": str(e)})
    return jsonify({"saved": saved})


@app.route("/events")
def events():
    q: queue.Queue = queue.Queue(maxsize=50)
    with _clients_lock:
        _clients.append(q)

    def stream():
        try:
            for ev in _log[-20:]:
                yield f"data: {json.dumps(ev)}\n\n"
            while True:
                try:
                    ev = q.get(timeout=30)
                    yield f"data: {json.dumps(ev)}\n\n"
                except queue.Empty:
                    yield ": ping\n\n"
        finally:
            with _clients_lock:
                if q in _clients:
                    _clients.remove(q)

    return Response(stream(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), threaded=True)
