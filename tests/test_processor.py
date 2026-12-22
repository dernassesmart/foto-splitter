"""Tests der Fotoerkennung mit synthetischen Scans (Ground Truth bekannt)."""
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import processor  # noqa: E402
from synth import make_scan, match, corner_error, content_error  # noqa: E402

A4_300 = (2480, 3508)


def _check(img, truths, max_mean_err=2.5, max_max_err=5.0, params=None):
    params = params or processor.Params()
    photos = processor.detect(img, params)
    pairs, missed, extra = match(photos, truths)
    assert not missed, f"{len(missed)} Foto(s) nicht erkannt"
    assert not extra, f"{len(extra)} Fehlerkennung(en)"
    for p, t in pairs:
        mean_e, max_e = corner_error(p.quad, t["quad"])
        assert mean_e <= max_mean_err, f"Ecken im Mittel {mean_e:.2f} px daneben ({t['kind']}, {t['angle']:.1f}°)"
        assert max_e <= max_max_err, f"Ecke bis {max_e:.2f} px daneben ({t['kind']}, {t['angle']:.1f}°)"
    return photos, pairs


@pytest.mark.parametrize("seed,n", [(1, 1), (2, 2), (3, 3), (4, 4), (5, 4), (6, 5), (7, 6), (8, 8)])
def test_weisser_hintergrund(seed, n):
    rng = np.random.default_rng(seed)
    img, truths = make_scan(rng, n, bg="white", size=A4_300, max_angle=12)
    assert len(truths) == n, "Testgenerator konnte nicht alle Fotos platzieren"
    _check(img, truths)


@pytest.mark.parametrize("seed,n", [(11, 2), (12, 3), (13, 4)])
def test_schwarzer_hintergrund(seed, n):
    rng = np.random.default_rng(seed)
    img, truths = make_scan(rng, n, bg="black", size=A4_300, max_angle=12)
    assert len(truths) == n
    _check(img, truths)


@pytest.mark.parametrize("kind", ["bright", "dark", "framed"])
def test_schwierige_motive_weiss(kind):
    rng = np.random.default_rng(21)
    img, truths = make_scan(rng, 3, bg="white", size=A4_300, max_angle=10, kinds=[kind])
    assert len(truths) == 3
    _check(img, truths)


def test_starke_drehung():
    rng = np.random.default_rng(31)
    img, truths = make_scan(rng, 2, bg="white", size=A4_300, max_angle=40, sizes=(500, 1100))
    assert len(truths) == 2
    photos, pairs = _check(img, truths)
    for p, t in pairs:
        # Winkel modulo 90° vergleichen (Hoch-/Querformat ist bei der Drehung egal)
        d = abs(((p.angle - t["angle"]) + 45) % 90 - 45)
        assert d < 0.3, f"Winkel {p.angle:.2f}° statt {t['angle']:.2f}°"


def test_600dpi():
    rng = np.random.default_rng(41)
    img, truths = make_scan(rng, 3, bg="white", size=(4960, 7016), max_angle=8, sizes=(900, 2800))
    assert len(truths) == 3
    _check(img, truths, max_mean_err=3.0, max_max_err=6.0)


@pytest.mark.parametrize("gap", [15, 30])
def test_eng_nebeneinander(gap):
    """Fotos mit nur 15 bzw. 30 px Abstand (1,3 / 2,5 mm bei 300 dpi) werden sauber getrennt.
    Noch engere Abstände (unter ~1 mm) verschmelzen die Schattensäume, das ist eine bekannte Grenze."""
    from synth import make_touching_scan
    rng = np.random.default_rng(51 + gap)
    img, truths = make_touching_scan(rng, gap=gap, size=A4_300)
    assert len(truths) == 3
    _check(img, truths, max_mean_err=2.0, max_max_err=4.0)


def test_foto_fuellt_scan():
    rng = np.random.default_rng(61)
    from synth import make_photo
    img = make_photo(rng, 1800, 1200, "normal")
    photos = processor.detect(img)
    assert len(photos) == 1
    w, h = photos[0].size()
    assert abs(w - 1800) <= 2 and abs(h - 1200) <= 2


def test_leerer_scan():
    rng = np.random.default_rng(71)
    img, truths = make_scan(rng, 0, bg="white", size=(1240, 1754))
    assert processor.detect(img) == []


def test_ausschnitt_entspricht_original():
    rng = np.random.default_rng(81)
    img, truths = make_scan(rng, 3, bg="white", size=A4_300, max_angle=15, kinds=["normal", "framed", "bright"])
    params = processor.Params(padding=0)
    photos = processor.detect(img, params)
    pairs, missed, extra = match(photos, truths)
    assert not missed and not extra
    for p, t in pairs:
        crop = processor.extract(img, p, params)
        pw, ph = t["size"]
        ch, cw = crop.shape[:2]
        assert abs(max(cw, ch) - max(pw, ph)) <= 3 and abs(min(cw, ch) - min(pw, ph)) <= 3, \
            f"Größe {cw}x{ch} statt {pw}x{ph}"
        err = content_error(crop, t["image"])
        assert err < 14, f"Inhalt weicht um {err:.1f} ab ({t['kind']})"


def test_padding_und_rotation():
    rng = np.random.default_rng(91)
    img, truths = make_scan(rng, 1, bg="white", size=(1240, 1754), max_angle=5, sizes=(400, 700))
    photos = processor.detect(img)
    pw, ph = truths[0]["size"]
    c0 = processor.extract(img, photos[0], processor.Params(padding=0))
    c1 = processor.extract(img, photos[0], processor.Params(padding=-10))
    c2 = processor.extract(img, photos[0], processor.Params(padding=10))
    assert c1.shape[0] == c0.shape[0] - 20 and c1.shape[1] == c0.shape[1] - 20
    assert c2.shape[0] == c0.shape[0] + 20 and c2.shape[1] == c0.shape[1] + 20
    r = processor.extract(img, photos[0], processor.Params(padding=0, rotation=90))
    assert r.shape[0] == c0.shape[1] and r.shape[1] == c0.shape[0]


def test_split_image_datei(tmp_path):
    import cv2
    rng = np.random.default_rng(101)
    img, truths = make_scan(rng, 2, bg="white", size=(1240, 1754), max_angle=6, sizes=(400, 700))
    f = tmp_path / "scan.jpg"
    cv2.imwrite(str(f), img)
    cuts = processor.split_image(f, {"padding": -2, "background": "auto"})
    assert [c.suffix for c in cuts] == ["_foto1", "_foto2"]
    assert all(c.image.mode == "RGB" for c in cuts)


def test_leserichtung():
    """Zwei Reihen à zwei Fotos: Nummerierung oben links -> oben rechts -> unten links -> unten rechts."""
    rng = np.random.default_rng(111)
    from synth import make_photo, paste_rotated
    W, H = 2480, 3508
    canvas = np.full((H, W, 3), 250, np.float32)
    centers = [(700, 900), (1750, 950), (650, 2500), (1800, 2450)]
    for cx, cy in centers:
        paste_rotated(canvas, make_photo(rng, 900, 1100, "normal"), cx, cy, float(rng.uniform(-5, 5)))
    img = np.clip(canvas, 0, 255).astype(np.uint8)
    photos = processor.detect(img)
    assert len(photos) == 4
    for p, c in zip(photos, centers):
        assert np.hypot(*(p.quad.mean(axis=0) - np.array(c))) < 20, f"Reihenfolge falsch: {p.index} bei {p.quad.mean(axis=0)}"
