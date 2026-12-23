"""
split.py – Kommandozeile: Scans in einzelne, begradigte Fotos zerlegen.

    python src/split.py SCAN_ODER_ORDNER [-o AUSGABEORDNER] [Optionen]

Optionen:
    --padding N         Randkorrektur in Pixeln, negativ = innen beschneiden (Standard -3)
    --background MODE   auto | white | black (Standard auto)
    --min-area PROZENT  Mindestfläche eines Fotos in Prozent der Scanfläche (Standard 0.5)
    --sensitivity 0-100 Empfindlichkeit der Farbtrennung (Standard 50)
    --rotation GRAD     0, 90, -90, 180 zusätzlich drehen
    --no-deskew         nicht begradigen, nur achsparallel ausschneiden
    --overlay           zusätzlich ein Kontrollbild mit den erkannten Rahmen schreiben
    --quality N         JPEG-Qualität der Ausgabe (Standard 95, ohne Farbunterabtastung)
    --format jpg|png    Ausgabeformat (png = verlustfrei)
"""
import argparse
import logging
import sys
import time
from pathlib import Path

import cv2

sys.path.insert(0, str(Path(__file__).resolve().parent))
import processor  # noqa: E402
from PIL import Image  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="Scans in einzelne Fotos zerlegen")
    ap.add_argument("quelle", help="Scan-Datei oder Ordner mit Scans")
    ap.add_argument("-o", "--out", default="", help="Ausgabeordner (Standard: neben der Quelle, Ordner 'fotos')")
    ap.add_argument("--padding", type=int, default=-3)
    ap.add_argument("--background", default="auto", choices=["auto", "white", "black"])
    ap.add_argument("--min-area", type=float, default=0.5)
    ap.add_argument("--sensitivity", type=int, default=50)
    ap.add_argument("--rotation", type=int, default=0)
    ap.add_argument("--no-deskew", action="store_true")
    ap.add_argument("--overlay", action="store_true")
    ap.add_argument("--quality", type=int, default=95)
    ap.add_argument("--format", choices=["jpg", "png"], default="jpg")
    ap.add_argument("-v", "--verbose", action="count", default=0, help="-v Infos, -vv auch Nahtsuche")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose > 1 else (logging.INFO if args.verbose else logging.WARNING), format="%(levelname)s %(message)s")

    src = Path(args.quelle)
    files = sorted(f for f in src.iterdir() if f.suffix.lower() in processor.SUPPORTED) if src.is_dir() else [src]
    if not files:
        print("Keine Bilddateien gefunden.")
        return 1
    out = Path(args.out) if args.out else (src if src.is_dir() else src.parent) / "fotos"
    out.mkdir(parents=True, exist_ok=True)

    params = processor.Params(background=args.background, min_area_pct=args.min_area, sensitivity=args.sensitivity,
                              padding=args.padding, rotation=args.rotation, deskew=not args.no_deskew)
    total = 0
    for f in files:
        t0 = time.perf_counter()
        img = processor.load_image(f)
        dpi = processor.read_dpi(f)
        photos = processor.detect(img, params)
        for p in photos:
            crop = processor.extract(img, p, params)
            pil = Image.fromarray(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB))
            name = processor.save_image(pil, out / f"{f.stem}{p.suffix}", args.format, args.quality, dpi)
            w, h = crop.shape[1], crop.shape[0]
            flag = "" if p.confidence >= 0.6 else "  (unsicher: " + "; ".join(p.notes) + ")"
            print(f"  {name.name}: {w}x{h} px, Winkel {p.angle:+.2f}°{flag}")
        if args.overlay:
            cv2.imwrite(str(out / f"{f.stem}_erkennung.jpg"), processor.draw_overlay(img, photos, 1600),
                        [cv2.IMWRITE_JPEG_QUALITY, 85])
        total += len(photos)
        print(f"{f.name}: {len(photos)} Foto(s) in {time.perf_counter() - t0:.1f} s")
    print(f"Fertig: {total} Foto(s) aus {len(files)} Scan(s) nach {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
