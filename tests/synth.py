"""
synth.py – erzeugt synthetische Scanner-Scans mit bekannten Foto-Positionen (Ground Truth).

Ein Scan: Hintergrund (weißer oder schwarzer Scannerdeckel) mit Rauschen und leichter Vignette,
darauf 1..n zufällig gedrehte „Fotos“ (Farbverläufe, Formen, Rauschen; wahlweise sehr hell, sehr dunkel
oder mit weißem Papierrand), am Rand ein dünner Schatten wie bei echten Abzügen, danach JPEG-Kompression.
Koordinaten: Pixel (i, j) hat sein Zentrum bei (x=j, y=i); die physische Fotokante liegt bei ±w/2 um den Mittelpunkt.
"""
from __future__ import annotations

import math

import cv2
import numpy as np

KINDS = ("normal", "normal", "bright", "dark", "framed")


def make_photo(rng: np.random.Generator, w: int, h: int, kind: str = "normal") -> np.ndarray:
    c1 = rng.integers(0, 256, 3).astype(np.float32)
    c2 = rng.integers(0, 256, 3).astype(np.float32)
    gx = np.linspace(0, 1, w, dtype=np.float32)[None, :, None]
    gy = np.linspace(0, 1, h, dtype=np.float32)[:, None, None]
    img = (c1 * (1 - gx) + c2 * gx) * (0.6 + 0.4 * gy)
    img = np.clip(img, 0, 255).astype(np.uint8)
    for _ in range(int(rng.integers(8, 25))):
        col = tuple(int(v) for v in rng.integers(0, 256, 3))
        if rng.random() < 0.5:
            cv2.ellipse(img, (int(rng.integers(0, w)), int(rng.integers(0, h))),
                        (int(rng.integers(10, max(11, w // 3))), int(rng.integers(10, max(11, h // 3)))),
                        float(rng.uniform(0, 180)), 0, 360, col, -1, cv2.LINE_AA)
        else:
            x0, y0 = int(rng.integers(0, w)), int(rng.integers(0, h))
            x1, y1 = int(rng.integers(0, w)), int(rng.integers(0, h))
            cv2.rectangle(img, (min(x0, x1), min(y0, y1)), (max(x0, x1), max(y0, y1)), col, -1)
    img = cv2.GaussianBlur(img, (0, 0), 1.2).astype(np.float32)
    if kind == "bright":
        img = img * 0.25 + 255 * 0.75
    elif kind == "dark":
        img = img * 0.25
    img += rng.normal(0, 5, img.shape).astype(np.float32)
    img = np.clip(img, 0, 255).astype(np.uint8)
    if kind == "framed":
        b = max(8, int(0.05 * min(w, h)))
        canvas = np.full((h, w, 3), 247, np.uint8)
        canvas[b:h - b, b:w - b] = cv2.resize(img, (w - 2 * b, h - 2 * b), interpolation=cv2.INTER_AREA)
        img = canvas
    return img


def rect_quad(cx: float, cy: float, w: float, h: float, ang_deg: float) -> np.ndarray:
    """Ecken (tl, tr, br, bl) eines um ang_deg (im Uhrzeigersinn) gedrehten Rechtecks."""
    a = math.radians(ang_deg)
    rot = np.array([[math.cos(a), -math.sin(a)], [math.sin(a), math.cos(a)]])
    base = np.array([[-w / 2, -h / 2], [w / 2, -h / 2], [w / 2, h / 2], [-w / 2, h / 2]])
    return base @ rot.T + np.array([cx, cy])


def _expand(quad: np.ndarray, px: float) -> np.ndarray:
    c = quad.mean(axis=0)
    out = []
    for p in quad:
        d = p - c
        out.append(p + d / (np.hypot(*d) + 1e-9) * px * math.sqrt(2))
    return np.array(out)


def _overlap(a: np.ndarray, b: np.ndarray) -> bool:
    inter, _ = cv2.intersectConvexConvex(a.astype(np.float32), b.astype(np.float32))
    return inter > 0.0


def paste_rotated(canvas: np.ndarray, photo: np.ndarray, cx: float, cy: float, ang_deg: float,
                  shadow: float = 0.35) -> None:
    ph, pw = photo.shape[:2]
    H, W = canvas.shape[:2]
    M = cv2.getRotationMatrix2D((pw / 2 - 0.5, ph / 2 - 0.5), -ang_deg, 1.0)
    M[:, 2] += (cx - (pw / 2 - 0.5), cy - (ph / 2 - 0.5))
    warped = cv2.warpAffine(photo.astype(np.float32), M, (W, H), flags=cv2.INTER_LINEAR,
                            borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0, 0))
    mask = cv2.warpAffine(np.ones((ph, pw), np.float32), M, (W, H), flags=cv2.INTER_LINEAR,
                          borderMode=cv2.BORDER_CONSTANT, borderValue=0.0)
    if shadow > 0:
        ring = np.clip(cv2.dilate(mask, np.ones((5, 5), np.uint8)) - mask, 0, 1)
        ring = cv2.GaussianBlur(ring, (0, 0), 1.5)
        canvas *= (1.0 - shadow * ring)[..., None]
    canvas *= (1.0 - mask)[..., None]
    canvas += warped * mask[..., None]


def _canvas(rng: np.random.Generator, bg: str, size: tuple[int, int]) -> np.ndarray:
    W, H = size
    base, noise = (250.0, 2.0) if bg == "white" else (14.0, 3.0)
    canvas = np.full((H, W, 3), base, np.float32)
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    vign = 1.0 - 0.02 * np.sqrt((xx / W - 0.5) ** 2 + (yy / H - 0.5) ** 2)
    canvas *= vign[..., None]
    canvas += rng.normal(0, noise, canvas.shape).astype(np.float32)
    return canvas


def _finish(canvas: np.ndarray, jpeg: int) -> np.ndarray:
    img = np.clip(canvas, 0, 255).astype(np.uint8)
    if jpeg:
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, int(jpeg)])
        img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    return img


def make_touching_scan(rng: np.random.Generator, gap: float, bg: str = "white", size: tuple[int, int] = (2480, 3508),
                       angle: float = 2.0, kinds=("normal", "normal", "normal"), jpeg: int = 90, shadow: float = 0.35):
    """Drei Fotos, zwei nebeneinander und eins darunter, jeweils mit festem Abstand gap (Pixel) zum Nachbarn."""
    W, H = size
    canvas = _canvas(rng, bg, size)
    truths = []

    def add(cx, cy, w, h, ang, kind):
        quad = rect_quad(cx, cy, w, h, ang)
        photo = make_photo(rng, w, h, kind)
        paste_rotated(canvas, photo, cx, cy, ang, shadow=shadow)
        truths.append({"quad": quad, "angle": ang, "size": (w, h), "kind": kind, "image": photo, "center": (cx, cy)})
        return quad

    w1, h1 = int(rng.integers(700, 1000)), int(rng.integers(700, 1000))
    a1 = float(rng.uniform(-angle, angle))
    q1 = add(150 + w1 / 2 + 60, 150 + h1 / 2 + 60, w1, h1, a1, kinds[0])

    w2, h2 = int(rng.integers(700, 1000)), int(rng.integers(700, 1000))
    a2 = float(rng.uniform(-angle, angle))
    half = (np.abs(rect_quad(0, 0, w2, h2, a2))).max(axis=0)
    q2 = add(q1[:, 0].max() + gap + half[0], q1[:, 1].mean() + float(rng.uniform(-40, 40)), w2, h2, a2, kinds[1])

    w3, h3 = int(rng.integers(700, 1000)), int(rng.integers(700, 1000))
    a3 = float(rng.uniform(-angle, angle))
    half = (np.abs(rect_quad(0, 0, w3, h3, a3))).max(axis=0)
    add(q1[:, 0].mean() + float(rng.uniform(-40, 40)), max(q1[:, 1].max(), q2[:, 1].max()) + gap + half[1], w3, h3, a3, kinds[2])
    return _finish(canvas, jpeg), truths


def make_scan(rng: np.random.Generator, n_photos: int, bg: str = "white", size: tuple[int, int] = (2480, 3508),
              max_angle: float = 12.0, gap: float = 40.0, kinds=None, jpeg: int = 90,
              sizes: tuple[int, int] | None = None, shadow: float = 0.35):
    """Liefert (Scan BGR uint8, Liste der Fotos mit quad/angle/size/kind/image)."""
    W, H = size
    if sizes is None:
        # bei vielen Fotos kleinere wählen, damit alle auf den Scan passen
        sizes = (450, 1500) if n_photos <= 3 else (450, 1100) if n_photos <= 5 else (400, 850)
    canvas = _canvas(rng, bg, size)

    truths, placed, attempts = [], [], 0
    while len(truths) < n_photos and attempts < 600:
        attempts += 1
        pw = int(rng.integers(sizes[0], sizes[1] + 1))
        ph = int(rng.integers(sizes[0], sizes[1] + 1))
        ang = float(rng.uniform(-max_angle, max_angle))
        cx = float(rng.uniform(pw * 0.6, W - pw * 0.6))
        cy = float(rng.uniform(ph * 0.6, H - ph * 0.6))
        quad = rect_quad(cx, cy, pw, ph, ang)
        if quad[:, 0].min() < 6 or quad[:, 1].min() < 6 or quad[:, 0].max() > W - 6 or quad[:, 1].max() > H - 6:
            continue
        if any(_overlap(_expand(quad, gap / 2), _expand(q, gap / 2)) for q in placed):
            continue
        kind = kinds[len(truths) % len(kinds)] if kinds else str(rng.choice(KINDS))
        photo = make_photo(rng, pw, ph, kind)
        paste_rotated(canvas, photo, cx, cy, ang, shadow=shadow)
        placed.append(quad)
        truths.append({"quad": quad, "angle": ang, "size": (pw, ph), "kind": kind, "image": photo,
                       "center": (cx, cy)})

    return _finish(canvas, jpeg), truths


def corner_error(det_quad: np.ndarray, gt_quad: np.ndarray) -> tuple[float, float]:
    """(mittlerer, maximaler) Eckenabstand in Pixeln, beste Zuordnung über Umlauf und Drehsinn."""
    best = (float("inf"), float("inf"))
    for rev in (False, True):
        g = gt_quad[::-1] if rev else gt_quad
        for s in range(4):
            e = np.hypot(*(det_quad - np.roll(g, s, axis=0)).T)
            if e.mean() < best[0]:
                best = (float(e.mean()), float(e.max()))
    return best


def match(photos, truths, max_center_dist: float = 60.0):
    """Ordnet Erkennungen den Wahrheiten zu. Liefert Liste (photo, truth) sowie unerkannte und überzählige."""
    pairs, used = [], set()
    for t in truths:
        tc = np.array(t["center"])
        best, bd = None, max_center_dist
        for i, p in enumerate(photos):
            if i in used:
                continue
            d = float(np.hypot(*(p.quad.mean(axis=0) - tc)))
            if d < bd:
                best, bd = i, d
        if best is not None:
            used.add(best)
            pairs.append((photos[best], t))
    missed = [t for t in truths if not any(t is tt for _, tt in pairs)]
    extra = [p for i, p in enumerate(photos) if i not in used]
    return pairs, missed, extra


def content_error(crop_bgr: np.ndarray, photo_rgb_src: np.ndarray) -> float:
    """Mittlere Farbabweichung zwischen Ausschnitt und Originalfoto (beste von 4 Drehungen), 0 = identisch."""
    best = float("inf")
    for k in range(4):
        ref = np.rot90(photo_rgb_src, k)
        if abs(ref.shape[0] / ref.shape[1] - crop_bgr.shape[0] / crop_bgr.shape[1]) > 0.08:
            continue
        r = cv2.resize(ref, (crop_bgr.shape[1], crop_bgr.shape[0]), interpolation=cv2.INTER_AREA)
        # innen vergleichen, der Rand darf um 1..2 px abweichen
        m = max(4, int(0.03 * min(r.shape[:2])))
        diff = np.abs(r[m:-m, m:-m].astype(np.float32) - crop_bgr[m:-m, m:-m].astype(np.float32)).mean()
        best = min(best, float(diff))
    return best
