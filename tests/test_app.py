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
