"""
bench.py – misst die Genauigkeit der Erkennung auf vielen synthetischen Scans und schreibt Übersichten.

    python tests/bench.py [--out ORDNER] [--seeds 20]

Gibt je Szenario an: erkannte / verpasste / überzählige Fotos, mittlerer und maximaler Eckenfehler in Pixeln.
"""
import argparse
import sys
import time
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import processor  # noqa: E402
from synth import make_scan, make_touching_scan, match, corner_error  # noqa: E402

# „hart“: bekannte Grenzfälle (dunkle Fotos auf Schwarz, Spalt unter 1 mm ohne Naht-Beleg); sie werden
# gemessen und ausgegeben, zählen aber nicht für den Rückgabewert (CI bricht nur bei Rückschritten im Normalfall ab).
HART = {"schwarz_dunkel", "eng_8px"}

SCENARIOS = [
    ("weiss_gemischt", dict(bg="white", max_angle=12)),
    ("schwarz_gemischt", dict(bg="black", max_angle=12)),
    ("weiss_hell", dict(bg="white", max_angle=10, kinds=["bright"])),
    ("weiss_rahmen", dict(bg="white", max_angle=10, kinds=["framed"])),
    ("schwarz_dunkel", dict(bg="black", max_angle=10, kinds=["dark"])),
    ("stark_gedreht", dict(bg="white", max_angle=40, sizes=(500, 1100))),
    ("eng_15px", dict(touching=15)),
    ("eng_8px", dict(touching=8)),
    ("ohne_schatten", dict(bg="white", max_angle=10, shadow=0.0)),
    ("jpeg75", dict(bg="white", max_angle=10, jpeg=75)),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    ap.add_argument("--seeds", type=int, default=8)
    ap.add_argument("--only", default="")
    args = ap.parse_args()
    out = Path(args.out) if args.out else None
    if out:
        out.mkdir(parents=True, exist_ok=True)

    print(f"{'Szenario':18s} {'Fotos':>6s} {'fehlt':>6s} {'extra':>6s} {'Ecke Ø':>8s} {'Ecke max':>9s} {'>3px':>5s} {'s/Scan':>7s}")
    total_bad = 0
    for name, kw in SCENARIOS:
        if args.only and args.only not in name:
            continue
        n_ph = n_miss = n_extra = n_bad = 0
        errs, maxes, times = [], [], []
        for seed in range(args.seeds):
            rng = np.random.default_rng(1000 + seed)
            if "touching" in kw:
                img, truths = make_touching_scan(rng, gap=kw["touching"])
            else:
                n = int(rng.integers(1, 6))
                img, truths = make_scan(rng, n, **kw)
            t0 = time.perf_counter()
            photos = processor.detect(img)
            times.append(time.perf_counter() - t0)
            pairs, missed, extra = match(photos, truths)
            n_ph += len(truths)
            n_miss += len(missed)
            n_extra += len(extra)
            worst = 0.0
            for p, t in pairs:
                m, mx = corner_error(p.quad, t["quad"])
                errs.append(m)
                maxes.append(mx)
                worst = max(worst, mx)
                if mx > 3.0:
                    n_bad += 1
            if out and (missed or extra or worst > 3.0):
                ov = processor.draw_overlay(img, photos, 1200)
                for t in truths:
                    q = (t["quad"] * (1200 / max(img.shape[:2]))).astype(np.int32)
                    cv2.polylines(ov, [q.reshape(-1, 1, 2)], True, (255, 0, 255), 1)
                cv2.imwrite(str(out / f"{name}_{seed}.jpg"), ov, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if name not in HART:
            total_bad += n_miss + n_extra
        print(f"{name:18s} {n_ph:6d} {n_miss:6d} {n_extra:6d} {np.mean(errs) if errs else 0:8.2f} "
              f"{max(maxes) if maxes else 0:9.2f} {n_bad:5d} {np.mean(times):7.2f}{'  (hart)' if name in HART else ''}")
    return 1 if total_bad else 0


if __name__ == "__main__":
    sys.exit(main())
