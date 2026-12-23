"""Regressionstest auf echten Scans (nur lokal: beispiele/ liegt nicht im Repository).

Legt man Scans nach beispiele/ und daneben eine beispiele/erwartet.json
    {"BRWF889D2FED7B9_000195.jpg": 4, ...}
prüft dieser Test, dass je Scan genau so viele Fotos erkannt werden. Ohne diese Dateien wird er übersprungen.
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import processor  # noqa: E402

BEISPIELE = ROOT / "beispiele"
ERWARTET = BEISPIELE / "erwartet.json"


def _faelle():
    if not ERWARTET.exists():
        return []
    data = json.loads(ERWARTET.read_text(encoding="utf-8"))
    return [(name, n) for name, n in data.items() if (BEISPIELE / name).exists()]


@pytest.mark.parametrize("name,erwartet", _faelle() or [("keine", 0)])
def test_echte_scans(name, erwartet):
    if name == "keine":
        pytest.skip("keine beispiele/erwartet.json vorhanden")
    img = processor.load_image(BEISPIELE / name)
    photos = processor.detect(img)
    assert len(photos) == erwartet, f"{name}: {len(photos)} statt {erwartet} Fotos"
    for p in photos:
        w, h = p.size()
        assert min(w, h) > 0.1 * min(img.shape[:2]), f"{name}: Foto {p.index} unplausibel klein ({w}x{h})"
