"""Integrationstest der Web-App: Upload -> Watcher -> Vorschau -> manueller Zuschnitt -> Speichern."""
import io
import os
import sys
import time
from pathlib import Path

import cv2
import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    base = tmp_path_factory.mktemp("app")
    os.environ["INPUT_DIR"] = str(base / "input")
    os.environ["OUTPUT_DIR"] = str(base / "output")
    os.environ["PENDING_DIR"] = str(base / "pending")
    os.environ["DRYRUN"] = "1"
    import app as webapp  # startet den Watcher
    webapp.app.config["TESTING"] = True
    return webapp, webapp.app.test_client()


def _scan_bytes(seed: int, n: int) -> bytes:
    from synth import make_scan
    rng = np.random.default_rng(seed)
    img, truths = make_scan(rng, n, bg="white", size=(1240, 1754), max_angle=8, sizes=(350, 650))
    assert len(truths) == n
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 92])
    return buf.tobytes()


def _wait_items(c, n, timeout=40):
    t0 = time.time()
    while time.time() - t0 < timeout:
        items = c.get("/api/pending-items").get_json()
        if len(items) >= n:
            return items
        time.sleep(0.5)
    raise AssertionError(f"Nur {len(items)} Vorschau-Einträge nach {timeout} s")


def test_ablauf(client):
    webapp, c = client
    assert c.get("/").status_code == 200
    s = c.get("/api/settings").get_json()
    assert s["dryrun"] is True and s["padding"] == -3

    r = c.post("/api/upload", data={"files": (io.BytesIO(_scan_bytes(7, 2)), "urlaub 1984.jpg")},
               content_type="multipart/form-data")
    assert r.get_json()["saved"] == ["urlaub 1984.jpg"]

    items = _wait_items(c, 2)
    assert sorted(i["suffix"] for i in items) == ["_foto1", "_foto2"]
    assert all(i["b64"].startswith("data:image/jpeg") for i in items)
    assert items[0]["photo"]["confidence"] > 0.6
    key = items[0]["key"]

    r = c.get(f"/api/scan/{key}")
    assert r.status_code == 200 and r.mimetype == "image/jpeg"
    r = c.get(f"/api/original/{key}")
    assert r.status_code == 200 and len(r.data) > 1000

    # manueller Zuschnitt und wieder zurück
    w, h = items[0]["size"]
    r = c.post("/api/crop", json={"key": key, "x": 10, "y": 20, "w": w - 50, "h": h - 60}).get_json()
    assert r["size"] == [w - 50, h - 60]
    r = c.post("/api/crop", json={"key": key, "reset": True}).get_json()
    assert r["size"] == [w, h] and r["manual_crop"] is None

    # neu schneiden mit anderem Rand: Bild wird 20 px kleiner
    r = c.post("/api/recut", json={"src_paths": [items[0]["src_path"]], "params": {"padding": -13}}).get_json()
    sizes = {i["suffix"]: i["size"] for i in r}
    assert sizes["_foto1"] == [w - 20, h - 20]
    w, h = sizes["_foto1"]

    # Kopie anlegen (zwei Fotos aus einer Fläche schneiden) und zuschneiden
    r = c.post("/api/duplicate", json={"key": key}).get_json()
    assert r["key"] == key + "b" and r["out_suffix"] == "_foto1b"
    c.post("/api/crop", json={"key": r["key"], "x": 0, "y": 0, "w": w // 2, "h": h})
    assert len(c.get("/api/pending-items").get_json()) == 3

    # Einstellungen ändern und speichern
    r = c.post("/api/settings", json={"padding": -5, "background": "white", "dryrun": True}).get_json()
    assert r["settings"]["padding"] == -5 and r["settings"]["background"] == "white"
    assert (webapp.PENDING_DIR / "settings.json").exists()

    # speichern
    items = c.get("/api/pending-items").get_json()
    r = c.post("/api/commit", json=[{"key": i["key"], "src_path": i["src_path"]} for i in items]).get_json()
    assert sorted(r["saved"]) == ["urlaub 1984_foto1.jpg", "urlaub 1984_foto1b.jpg", "urlaub 1984_foto2.jpg"]
    assert sorted(p.name for p in webapp.OUTPUT_DIR.iterdir()) == \
        ["urlaub 1984_foto1.jpg", "urlaub 1984_foto1b.jpg", "urlaub 1984_foto2.jpg"]
    half = cv2.imread(str(webapp.OUTPUT_DIR / "urlaub 1984_foto1b.jpg"))
    assert half.shape[1] == w // 2 and half.shape[0] == h
    assert (webapp.DONE_DIR / "urlaub 1984.jpg").exists()
    assert c.get("/api/pending-items").get_json() == []
    assert c.get("/api/pending").get_json()["count"] == 0


def test_drehen(client):
    """Drehung je Foto: Größe tauscht, manueller Zuschnitt dreht mit, gespeichert wird gedreht."""
    webapp, c = client
    c.post("/api/upload", data={"files": (io.BytesIO(_scan_bytes(11, 1)), "dreh.jpg")}, content_type="multipart/form-data")
    item = _wait_items(c, 1)[0]
    key, (w, h) = item["key"], item["size"]
    assert w != h
    r = c.post("/api/rotate", json={"key": key, "deg": 90}).get_json()
    assert r["rotate"] == 90 and r["size"] == [h, w]
    # Zuschnitt oben links im gedrehten Bild, dann 90° weiter: er muss oben rechts landen
    r = c.post("/api/crop", json={"key": key, "x": 0, "y": 0, "w": 100, "h": 50}).get_json()
    assert r["size"] == [100, 50]
    r = c.post("/api/rotate", json={"key": key, "deg": 90}).get_json()
    assert r["rotate"] == 180 and r["size"] == [50, 100]
    assert r["manual_crop"] == {"x": w - 50, "y": 0, "w": 50, "h": 100}
    r = c.post("/api/rotate", json={"key": key, "deg": 270}).get_json()      # = 90° links
    assert r["rotate"] == 90 and r["size"] == [100, 50] and r["manual_crop"] == {"x": 0, "y": 0, "w": 100, "h": 50}
    assert c.post("/api/rotate", json={"key": key, "deg": 45}).status_code == 400
    c.post("/api/crop", json={"key": key, "reset": True})
    r = c.post("/api/commit", json=[{"key": key, "src_path": item["src_path"]}]).get_json()
    assert r["saved"] == ["dreh_foto1.jpg"]
    out = cv2.imread(str(webapp.OUTPUT_DIR / "dreh_foto1.jpg"))
    assert (out.shape[1], out.shape[0]) == (h, w)


def test_vorschaubilder_nachrechnen(client):
    """Einträge ohne gespeichertes Vorschaubild (ältere Version) blockieren die Liste nicht,
    sondern werden im Hintergrund nachgerechnet und dann angezeigt."""
    webapp, c = client
    c.post("/api/upload", data={"files": (io.BytesIO(_scan_bytes(12, 2)), "alt.jpg")}, content_type="multipart/form-data")
    items = _wait_items(c, 2)
    for i in items:
        d = webapp._pdisk_load(i["key"])
        d.pop("thumb")
        webapp._pdisk_save(i["key"], d)
    t0 = time.time()
    first = c.get("/api/pending-items").get_json()
    assert time.time() - t0 < 2 and len(first) < 2
    items = _wait_items(c, 2)
    assert all(i["b64"].startswith("data:image/jpeg") for i in items)
    assert webapp._log[-1]["event"] == "preview" and webapp._log[-1]["file"] == "alt.jpg"
    c.post("/api/discard", json={"src_paths": [items[0]["src_path"]]})


def test_verwerfen(client):
    webapp, c = client
    c.post("/api/upload", data={"files": (io.BytesIO(_scan_bytes(8, 1)), "muell.jpg")}, content_type="multipart/form-data")
    items = _wait_items(c, 1)
    r = c.post("/api/discard", json={"src_paths": [items[0]["src_path"]]}).get_json()
    assert r["moved"] == ["muell.jpg"]
    assert (webapp.DONE_DIR / "muell.jpg").exists()
    assert c.get("/api/pending-items").get_json() == []


def test_live_modus(client):
    webapp, c = client
    c.post("/api/settings", json={"dryrun": False})
    c.post("/api/upload", data={"files": (io.BytesIO(_scan_bytes(9, 3)), "live.jpg")}, content_type="multipart/form-data")
    t0 = time.time()
    while time.time() - t0 < 40 and not (webapp.DONE_DIR / "live.jpg").exists():
        time.sleep(0.5)
    assert (webapp.DONE_DIR / "live.jpg").exists()
    assert sorted(p.name for p in webapp.OUTPUT_DIR.iterdir() if p.name.startswith("live")) == \
        ["live_foto1.jpg", "live_foto2.jpg", "live_foto3.jpg"]
    c.post("/api/settings", json={"dryrun": True})


def test_alte_dateien_der_vorversion_werden_verworfen(tmp_path):
    """settings.json und Vorschau-Einträge der alten Version (prominence statt sensitivity) dürfen
    die neue Version nicht steuern: Startwerte aus der Umgebung gelten, alte Einträge verschwinden."""
    import json
    import subprocess
    pending = tmp_path / "pending"
    pending.mkdir()
    (pending / "settings.json").write_text(json.dumps({"dryrun": False, "padding": -3, "prominence": 20, "rotation": 0}))
    scan = tmp_path / "input" / "alt.jpg"
    scan.parent.mkdir()
    scan.write_bytes(_scan_bytes(7, 1))
    (pending / "alt_1.json").write_text(json.dumps({"key": "alt_1", "src_path": str(scan), "crop": [0, 0, 10, 10]}))
    env = dict(os.environ, INPUT_DIR=str(scan.parent), OUTPUT_DIR=str(tmp_path / "out"),
               PENDING_DIR=str(pending), DRYRUN="1", PYTHONPATH=str(ROOT / "src"))
    code = ("import json, os, app; print(json.dumps({'dryrun': app.SETTINGS['dryrun'], "
            "'sensitivity': app.SETTINGS['sensitivity'], 'items': len(app._pdisk_list_all())}), flush=True); os._exit(0)")
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    state = json.loads(out.stdout.strip().splitlines()[-1])
    assert state == {"dryrun": True, "sensitivity": 50, "items": 0}
    assert "älteren Version" in out.stderr
    assert not (pending / "alt_1.json").exists()
    assert json.loads((pending / "settings.json").read_text())["sensitivity"] == 50
