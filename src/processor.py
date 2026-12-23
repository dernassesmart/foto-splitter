"""
processor.py – erkennt mehrere Fotos auf einem Scan, begradigt sie und schneidet sie einzeln aus.

Klassische Bildverarbeitung, kein ML, läuft auf jedem NAS in Sekundenbruchteilen:

1. Hintergrundfarbe aus dem Scanrand schätzen (weißer oder schwarzer Scannerdeckel, automatisch).
2. Vordergrundmaske: Pixel, die sich farblich vom Hintergrund abheben, plus Kanten (Canny), damit auch
   Fotos mit weißem Rand auf weißem Hintergrund eine geschlossene Kontur bekommen. Alles, was nicht mit
   dem Hintergrund am Scanrand zusammenhängt, zählt als Foto (füllt Löcher).
3. Zusammenhängende Flächen -> kleinstes umschließendes gedrehtes Rechteck. Staub fliegt über die
   Mindestfläche raus. Fotos, die ohne Spalt aneinanderliegen, werden an ihrer Nahtlinie getrennt
   (seams.py: scharfe Papierkante / heller oder dunkler Strich in voller Auflösung), Reste per Erosion.
4. Kantenverfeinerung in voller Auflösung: je Seite werden Stützpunkte senkrecht zur Kante abgetastet,
   der Übergang Hintergrund -> Foto gesucht (subpixelgenau) und eine Gerade robust (RANSAC) gefittet.
   Die Schnittpunkte der vier Geraden sind die Ecken.
5. Perspektivische Entzerrung auf ein achsparalleles Rechteck (begradigt), Rand innen beschneiden
   oder außen stehen lassen.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field, asdict
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageOps

from seams import SeamContext, find_seam, cut_mask, MAX_DEPTH

logger = logging.getLogger("foto-splitter")

SUPPORTED = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp"}

DETECT_MAX_SIDE = 2400      # Arbeitsauflösung der Erkennung (Pixel, längste Seite); höher trennt engere Lücken
FILL_OK = 0.85              # ab diesem Füllgrad gilt eine Fläche als sauberes Rechteck


@dataclass
class Params:
    background: str = "auto"    # auto | white | black
    min_area_pct: float = 0.5   # Mindestfläche eines Fotos in Prozent der Scanfläche
    sensitivity: int = 50       # 0..100, höher = schon kleine Farbabstände zählen als Foto
    padding: int = -3           # Pixel: negativ = innen beschneiden, positiv = Hintergrund mitnehmen
    rotation: int = 0           # zusätzliche Drehung 0 / 90 / -90 / 180
    deskew: bool = True         # begradigen (perspektivisch), sonst achsparalleler Ausschnitt

    @classmethod
    def from_dict(cls, d: dict) -> "Params":
        p = cls()
        for k in ("background", "min_area_pct", "sensitivity", "padding", "rotation", "deskew"):
            if k in d and d[k] is not None:
                setattr(p, k, d[k])
        p.background = str(p.background).lower()
        if p.background not in ("auto", "white", "black"):
            p.background = "auto"
        p.min_area_pct = float(p.min_area_pct)
        p.sensitivity = int(max(0, min(100, int(p.sensitivity))))
        p.padding = int(p.padding)
        p.rotation = int(p.rotation)
        p.deskew = bool(p.deskew)
        return p

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Photo:
    """Ein erkanntes Foto. quad = Ecken (tl, tr, br, bl) in Pixeln des Originalscans, ohne Randkorrektur."""
    index: int
    quad: np.ndarray
    angle: float                 # Schräglage in Grad (positiv = im Uhrzeigersinn gedreht)
    confidence: float            # 0..1
    refined: bool                # Kanten wurden in voller Auflösung verfeinert
    fill: float                  # Füllgrad der Maske im umschließenden Rechteck
    notes: list[str] = field(default_factory=list)

    @property
    def suffix(self) -> str:
        return f"_foto{self.index}"

    def size(self) -> tuple[int, int]:
        w, h = _quad_size(self.quad)
        return int(round(w)), int(round(h))

    def to_dict(self) -> dict:
        w, h = self.size()
        return {
            "index": self.index,
            "suffix": self.suffix,
            "quad": [[round(float(x), 2), round(float(y), 2)] for x, y in self.quad],
            "angle": round(float(self.angle), 2),
            "confidence": round(float(self.confidence), 3),
            "refined": bool(self.refined),
            "fill": round(float(self.fill), 3),
            "size": [w, h],
            "notes": list(self.notes),
        }


@dataclass
class Cut:
    image: Image.Image
    suffix: str
    photo: Photo


# ── Hilfsfunktionen Geometrie ─────────────────────────────────────────────────

def _order_quad(pts: np.ndarray) -> np.ndarray:
    """Sortiert 4 Ecken zu (tl, tr, br, bl) so, dass die nötige Drehung zum Begradigen minimal ist."""
    pts = np.asarray(pts, dtype=np.float64)
    c = pts.mean(axis=0)
    e = np.roll(pts, -1, axis=0) - pts
    ang = np.degrees(np.arctan2(e[:, 1], e[:, 0]))
    theta = float(np.median(((ang + 45.0) % 90.0) - 45.0))
    t = math.radians(-theta)
    rot = np.array([[math.cos(t), -math.sin(t)], [math.sin(t), math.cos(t)]])
    q = (pts - c) @ rot.T
    s = q.sum(axis=1)
    d = q[:, 0] - q[:, 1]
    return np.array([pts[np.argmin(s)], pts[np.argmax(d)], pts[np.argmax(s)], pts[np.argmin(d)]])


def _quad_angle(quad: np.ndarray) -> float:
    tl, tr, br, bl = quad
    a1 = math.degrees(math.atan2(tr[1] - tl[1], tr[0] - tl[0]))
    a2 = math.degrees(math.atan2(br[1] - bl[1], br[0] - bl[0]))
    return (a1 + a2) / 2.0


def _quad_size(quad: np.ndarray) -> tuple[float, float]:
    tl, tr, br, bl = quad
    w = (np.hypot(*(tr - tl)) + np.hypot(*(br - bl))) / 2.0
    h = (np.hypot(*(bl - tl)) + np.hypot(*(br - tr))) / 2.0
    return float(w), float(h)


def _quad_lines(quad: np.ndarray) -> list[tuple[np.ndarray, np.ndarray]]:
    """Vier Geraden (Punkt, Einheitsrichtung) in der Reihenfolge oben, rechts, unten, links."""
    lines = []
    for i in range(4):
        p0, p1 = quad[i], quad[(i + 1) % 4]
        d = p1 - p0
        lines.append((p0.astype(np.float64), d / (np.hypot(*d) + 1e-9)))
    return lines


def _intersect(l1, l2) -> np.ndarray | None:
    (p, u), (q, v) = l1, l2
    den = u[0] * v[1] - u[1] * v[0]
    if abs(den) < 1e-9:
        return None
    w = q - p
    t = (w[0] * v[1] - w[1] * v[0]) / den
    return p + t * u


def _lines_to_quad(lines) -> np.ndarray | None:
    pts = []
    for i in range(4):
        p = _intersect(lines[(i - 1) % 4], lines[i])
        if p is None:
            return None
        pts.append(p)
    return np.array(pts)


def _offset_quad(quad: np.ndarray, px: float) -> np.ndarray:
    """Verschiebt jede Seite um px nach außen (negativ = innen) und schneidet die Geraden neu."""
    if abs(px) < 1e-6:
        return quad.copy()
    lines = []
    for p, u in _quad_lines(quad):
        n = np.array([u[1], -u[0]])          # Normale nach außen (tl,tr,br,bl im Uhrzeigersinn, y nach unten)
        lines.append((p + n * px, u))
    q = _lines_to_quad(lines)
    return q if q is not None else quad.copy()


def _corner_angles(quad: np.ndarray) -> np.ndarray:
    angs = []
    for i in range(4):
        a = quad[(i - 1) % 4] - quad[i]
        b = quad[(i + 1) % 4] - quad[i]
        cosv = np.dot(a, b) / (np.hypot(*a) * np.hypot(*b) + 1e-9)
        angs.append(math.degrees(math.acos(max(-1.0, min(1.0, cosv)))))
    return np.array(angs)


# ── Hintergrund und Maske ────────────────────────────────────────────────────

def _estimate_background(lab: np.ndarray, mode: str) -> tuple[np.ndarray, float, float]:
    """Hintergrundfarbe (Lab), Rauschen (sigma) und Anteil des Scanrands, der Hintergrund ist."""
    h, w = lab.shape[:2]
    b = max(4, int(round(0.02 * min(h, w))))
    band = np.concatenate([
        lab[:b].reshape(-1, 3), lab[-b:].reshape(-1, 3),
        lab[b:-b, :b].reshape(-1, 3), lab[b:-b, -b:].reshape(-1, 3),
    ]).astype(np.float32)
    if mode == "white":
        sel = band[band[:, 0] >= 128]
    elif mode == "black":
        sel = band[band[:, 0] < 128]
    else:
        sel = band
    if len(sel) < 50:
        sel = band
    med = np.median(sel, axis=0)
    d = np.linalg.norm(sel - med, axis=1)
    core = sel[d < max(12.0, float(np.percentile(d, 60)))]
    if len(core) >= 50:
        med = np.median(core, axis=0)
        d = np.linalg.norm(core - med, axis=1)
    sigma = 1.4826 * float(np.median(d)) + 0.5
    frac = float(np.mean(np.linalg.norm(band - med, axis=1) < max(10.0, 4.0 * sigma)))
    return med.astype(np.float32), sigma, frac


def _assumed_background(lab: np.ndarray, mode: str) -> tuple[np.ndarray, float]:
    """Scannerdeckel weiß oder schwarz? Entscheidet nach dem Scanrand, wenn dort kein sauberer Hintergrund ist."""
    h, w = lab.shape[:2]
    b = max(4, int(round(0.02 * min(h, w))))
    band = np.concatenate([lab[:b].reshape(-1, 3), lab[-b:].reshape(-1, 3),
                           lab[b:-b, :b].reshape(-1, 3), lab[b:-b, -b:].reshape(-1, 3)]).astype(np.float32)
    white = np.array([255.0, 128.0, 128.0], dtype=np.float32)
    black = np.array([0.0, 128.0, 128.0], dtype=np.float32)
    if mode == "black":
        return black, 1.5
    if mode == "white":
        return white, 1.5
    nw = float(np.mean(np.linalg.norm(band - white, axis=1) < 12))
    nk = float(np.mean(np.linalg.norm(band - black, axis=1) < 12))
    return (black, 1.5) if nk > nw else (white, 1.5)


def _foreground_mask(small: np.ndarray, lab: np.ndarray, bg: np.ndarray, sigma: float,
                     sensitivity: int) -> tuple[np.ndarray, float]:
    dist = np.linalg.norm(lab.astype(np.float32) - bg, axis=2)
    thr = float(np.interp(sensitivity, [0, 50, 100], [40.0, 12.0, 6.0]))
    thr = max(thr, 3.5 * sigma + 3.0)
    color = (dist > thr).astype(np.uint8)

    gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (3, 3), 0)
    edges = cv2.Canny(gray, 30, 80)
    # Kanten auch im Farbabstand zum Hintergrund suchen: so werden dunkle Fotos auf schwarzem
    # Hintergrund (geringer Helligkeitskontrast) trotzdem geschlossen umrandet.
    dist8 = cv2.GaussianBlur(np.clip(dist * 3.0, 0, 255).astype(np.uint8), (3, 3), 0)
    edges = np.maximum(edges, cv2.Canny(dist8, 25, 70))
    edges = cv2.dilate(edges, np.ones((3, 3), np.uint8))
    fg = np.maximum(color, (edges > 0).astype(np.uint8))

    # Alles, was nicht mit dem Hintergrund am Scanrand zusammenhängt, ist Foto (füllt Löcher und weiße Ränder).
    bgm = (1 - fg).astype(np.uint8)
    _, labels = cv2.connectedComponents(bgm, connectivity=4)
    border = np.unique(np.concatenate([labels[0], labels[-1], labels[:, 0], labels[:, -1]]))
    border = border[border != 0]
    fg = (~np.isin(labels, border)).astype(np.uint8)

    fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    fg = cv2.morphologyEx(fg, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    return fg, thr


# ── Flächen -> Rechtecke ─────────────────────────────────────────────────────

def _rect_of(mask: np.ndarray, offset: tuple[int, int]):
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        return None, 0.0
    cnt = max(cnts, key=cv2.contourArea)
    (cx, cy), (rw, rh), ang = cv2.minAreaRect(cnt)
    area = float(mask.sum())
    fill = area / max(rw * rh, 1.0)
    return ((cx + offset[0], cy + offset[1]), (rw, rh), ang), min(fill, 1.0)


def _grow(rect, r: float):
    (cx, cy), (rw, rh), ang = rect
    return ((cx, cy), (rw + 2 * r, rh + 2 * r), ang)


def _rects_from_blob(m: np.ndarray, offset: tuple[int, int], min_area: float, min_side: float) -> list:
    """Zerlegt eine Vordergrundfläche in ein oder mehrere Rechtecke (zusammengeklebte Fotos trennen)."""
    rect, fill = _rect_of(m, offset)
    if rect is None:
        return []
    if fill >= FILL_OK:
        return [(rect, fill, False)]

    h, w = m.shape
    r = 1
    max_r = max(2, int(0.12 * min(h, w)))
    while r <= max_r:
        k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))
        er = cv2.erode(m, k)
        n, labels, stats, _ = cv2.connectedComponentsWithStats(er, connectivity=8)
        parts, ok = [], True
        for j in range(1, n):
            x, y, pw, ph, a = stats[j]
            if a < min_area * 0.4 or min(pw, ph) + 2 * r < min_side:
                continue
            sub = (labels[y:y + ph, x:x + pw] == j).astype(np.uint8)
            prect, pfill = _rect_of(sub, (offset[0] + x, offset[1] + y))
            if prect is None:
                continue
            if pfill < FILL_OK:
                ok = False
            parts.append((_grow(prect, r), pfill, True))
        if parts and ok and len(parts) > 1:
            return parts
        r += max(1, r // 2)

    # Kein sauberer Schnitt gefunden: lieber die ganze Fläche (mit Hinweis) als Bruchstücke liefern.
    return [(rect, fill, False)]


def _decompose(m: np.ndarray, offset: tuple[int, int], min_area: float, min_side: float,
               ctx: SeamContext | None, depth: int) -> list:
    """Teilt eine Fläche an Nahtlinien (rekursiv) und erst danach, falls nötig, per Erosion."""
    rect, fill = _rect_of(m, offset)
    if rect is None:
        return []
    if ctx is not None and depth < MAX_DEPTH and min(rect[1]) >= 2 * min_side:
        seam = find_seam(ctx, rect, m, offset, min_side)
        if seam is not None:
            (p0, p1), desc = seam
            logger.debug("Naht %s", desc)
            out = []
            for part in cut_mask(m, offset, p0, p1):
                n, labels, stats, _ = cv2.connectedComponentsWithStats(part, connectivity=8)
                for j in range(1, n):
                    x, y, w, h, a = stats[j]
                    if a < 0.5 * min_area or min(w, h) < min_side:
                        continue
                    sub = (labels[y:y + h, x:x + w] == j).astype(np.uint8)
                    out.extend(_decompose(sub, (offset[0] + x, offset[1] + y), min_area, min_side, ctx, depth + 1))
            if len(out) >= 2:
                return [(r, f, True) for r, f, _ in out]
    return _rects_from_blob(m, offset, min_area, min_side)


def _find_rects(fg: np.ndarray, min_area: float, min_side: float, ctx: SeamContext | None = None) -> list:
    n, labels, stats, _ = cv2.connectedComponentsWithStats(fg, connectivity=8)
    out = []
    for i in range(1, n):
        x, y, w, h, a = stats[i]
        if a < min_area or min(w, h) < min_side:
            continue
        m = (labels[y:y + h, x:x + w] == i).astype(np.uint8)
        for rect, fill, split in _decompose(m, (x, y), min_area, min_side, ctx, 0):
            (cx, cy), (rw, rh), ang = rect
            if rw * rh < min_area or min(rw, rh) < min_side:
                continue
            out.append((rect, fill, split))
    return out


# ── Kantenverfeinerung in voller Auflösung ───────────────────────────────────

def _fit_line_ransac(pts: np.ndarray, tol: float, rng: np.random.Generator, iters: int = 80):
    n = len(pts)
    if n < 5:
        return None
    best_inl, best_cnt = None, 0
    for _ in range(iters):
        i, j = rng.choice(n, 2, replace=False)
        d = pts[j] - pts[i]
        L = np.hypot(*d)
        if L < 1e-6:
            continue
        u = d / L
        dist = np.abs((pts - pts[i]) @ np.array([u[1], -u[0]]))
        inl = dist < tol
        cnt = int(inl.sum())
        if cnt > best_cnt:
            best_cnt, best_inl = cnt, inl
    if best_cnt < max(5, int(0.4 * n)):
        return None
    P = pts[best_inl]
    c = P.mean(axis=0)
    _, _, vt = np.linalg.svd(P - c, full_matrices=False)
    return (c, vt[0]), best_cnt / n


def _refine_side(img: np.ndarray, p0: np.ndarray, p1: np.ndarray, bg: np.ndarray, thr_low: float,
                 search: int, rng: np.random.Generator):
    """Sucht entlang einer Seite den tatsächlichen Übergang Hintergrund -> Foto und fittet eine Gerade."""
    d = p1 - p0
    L = float(np.hypot(*d))
    if L < 20:
        return None
    u = d / L
    n = np.array([u[1], -u[0]])                      # nach außen
    n_samples = int(max(16, min(160, L / 12.0)))
    ts = np.linspace(0.05, 0.95, n_samples)
    centers = p0[None, :] + ts[:, None] * d[None, :]
    offs = np.arange(search, -search - 1, -1, dtype=np.float64)   # außen -> innen, Schritt 1 px
    pts = centers[:, None, :] + offs[None, :, None] * n[None, None, :]
    mapx = pts[..., 0].astype(np.float32)
    mapy = pts[..., 1].astype(np.float32)
    patch = cv2.remap(img, mapx, mapy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    lab = cv2.cvtColor(patch, cv2.COLOR_BGR2LAB).astype(np.float32)
    dist = np.linalg.norm(lab - bg, axis=2)                        # (S, P)

    # Punkte außerhalb des Bildes (Foto berührt den Scanrand) sind kein Hintergrund -> ungültig
    inside = (mapx >= 0) & (mapy >= 0) & (mapx <= img.shape[1] - 1) & (mapy <= img.shape[0] - 1)
    P = dist.shape[1]
    outer = slice(0, max(2, P // 5))
    valid = inside[:, outer].all(axis=1) & (np.median(dist[:, outer], axis=1) < thr_low)

    above = dist > thr_low
    has = above.any(axis=1)
    first = np.argmax(above, axis=1)
    valid &= has & (first > 0) & (first < P - 2)

    # Farbsprung zwischen benachbarten Abtastpunkten; grad[j] sitzt bei Position j + 0.5
    grad = np.linalg.norm(lab[:, 1:, :] - lab[:, :-1, :], axis=2)
    # Die Papierkante ist der schärfste Sprung kurz nach dem ersten Abweichen vom Hintergrund.
    # Ein Schattensaum davor ist weich und verliert dagegen, so landet die Kante am Papier, nicht am Schatten.
    win = int(max(4, min(10, 0.0025 * max(img.shape[:2]))))

    edge_pts = []
    for s in np.nonzero(valid)[0]:
        f = int(first[s])
        g = grad[s]
        lo, hi = max(1, f - 1), min(P - 3, f - 1 + win)
        if hi < lo:
            continue
        k = int(np.argmax(g[lo:hi + 1])) + lo
        gm1, g0, gp1 = g[k - 1], g[k], g[k + 1]
        den = gm1 - 2 * g0 + gp1
        sub = 0.5 * (gm1 - gp1) / den if abs(den) > 1e-6 else 0.0
        sub = float(max(-0.5, min(0.5, sub)))
        pos = k + 0.5 + sub
        o = search - pos
        edge_pts.append(centers[s] + o * n)
    if len(edge_pts) < 5:
        return None
    edge_pts = np.array(edge_pts)
    fit = _fit_line_ransac(edge_pts, tol=max(1.2, search * 0.08), rng=rng)
    if fit is None:
        return None
    (c, v), score = fit
    if abs(np.dot(v, u)) < 0.995:                                      # mehr als ~5.7° von der Vorgabe weg
        return None
    return (c, v if np.dot(v, u) > 0 else -v), score


def _refine_quad(img: np.ndarray, quad: np.ndarray, bg: np.ndarray, sigma: float) -> tuple[np.ndarray, bool, float]:
    """Zwei Verfeinerungsrunden; liefert (quad, verfeinert?, Güte 0..1)."""
    rng = np.random.default_rng(0)
    thr_low = max(9.0, 3.0 * sigma + 3.0)
    w, h = _quad_size(quad)
    search = int(max(8, min(80, 0.03 * min(w, h) + 6)))
    cur = quad.copy()
    refined_any = False
    scores = []
    for _ in range(2):
        base_lines = _quad_lines(cur)
        lines, found = [], []
        for i in range(4):
            res = _refine_side(img, cur[i], cur[(i + 1) % 4], bg, thr_low, search, rng)
            if res is None:
                lines.append(None)
            else:
                lines.append(res[0])
                scores.append(res[1])
                found.append(i)
        if not found:
            break
        for i in range(4):
            if lines[i] is not None:
                continue
            opp = lines[(i + 2) % 4]
            mid = (cur[i] + cur[(i + 1) % 4]) / 2.0
            # Seite nicht auffindbar (z. B. Nachbarfoto direkt daneben): parallel zur Gegenseite durch die Mitte
            lines[i] = (mid, -opp[1]) if opp is not None else base_lines[i]
        new = _lines_to_quad(lines)
        if new is None:
            break
        # Plausibilität: Ecken dürfen nicht weiter als das Suchfenster wandern, Winkel nahe 90°
        if np.max(np.hypot(*(new - cur).T)) > 2.5 * search or np.any(np.abs(_corner_angles(new) - 90) > 4.0):
            break
        cur = new
        refined_any = True
        search = max(4, search // 2)
    return cur, refined_any, (float(np.mean(scores)) if scores else 0.0)


# ── Hauptfunktionen ──────────────────────────────────────────────────────────

def load_image(path: Path | str) -> np.ndarray:
    """Lädt ein Bild als BGR-uint8 (EXIF-Drehung berücksichtigt, 16-Bit und Graustufen umgewandelt)."""
    pil = Image.open(path)
    pil = ImageOps.exif_transpose(pil)
    if pil.mode != "RGB":
        pil = pil.convert("RGB")
    return cv2.cvtColor(np.asarray(pil), cv2.COLOR_RGB2BGR)


def read_dpi(path: Path | str) -> tuple[float, float] | None:
    """dpi-Angabe des Scans (aus JPEG-/TIFF-Metadaten), damit die Ausschnitte dieselbe Druckgröße behalten."""
    try:
        with Image.open(path) as pil:
            dpi = pil.info.get("dpi")
    except Exception:
        return None
    if not dpi or len(dpi) < 2 or float(dpi[0]) < 1:
        return None
    return float(dpi[0]), float(dpi[1])


def save_image(img: Image.Image, path: Path | str, fmt: str = "jpg", quality: int = 95,
               dpi: tuple[float, float] | None = None) -> Path:
    """Speichert einen Ausschnitt ohne Qualitätsverlust über das Nötige hinaus.

    jpg: Qualität (Standard 95) ohne Farbunterabtastung (4:4:4), png: verlustfrei. Die dpi des Scans
    werden mitgeschrieben, so stimmt die Druckgröße der Einzelfotos."""
    path = Path(path)
    fmt = (fmt or "jpg").lower().lstrip(".")
    opts: dict = {}
    if dpi:
        opts["dpi"] = (round(dpi[0]), round(dpi[1]))
    if fmt == "png":
        path = path.with_suffix(".png")
        img.save(path, "PNG", compress_level=6, **opts)
    else:
        path = path.with_suffix(".jpg")
        img.save(path, "JPEG", quality=int(quality), subsampling=0, optimize=True, **opts)
    return path


def detect(img: np.ndarray, params: Params | None = None) -> list[Photo]:
    """Findet alle Fotos auf dem Scan und liefert sie in Leserichtung (Zeilen von oben, dann von links)."""
    params = params or Params()
    H, W = img.shape[:2]
    scale = min(1.0, DETECT_MAX_SIDE / max(H, W))
    small = cv2.resize(img, (max(1, round(W * scale)), max(1, round(H * scale))), interpolation=cv2.INTER_AREA) \
        if scale < 1.0 else img
    h, w = small.shape[:2]
    lab = cv2.cvtColor(small, cv2.COLOR_BGR2LAB)
    bg, sigma, frac = _estimate_background(lab, params.background)

    full_quad = np.array([[-0.5, -0.5], [W - 0.5, -0.5], [W - 0.5, H - 0.5], [-0.5, H - 0.5]], dtype=np.float64)
    full_notes: list[str] = []
    # Ein Scannerhintergrund ist sehr gleichmäßig (sigma um 2). Ist der Scanrand bunt oder unruhig, liegen
    # Fotos bis an den Scanrand: dann wird der Scannerdeckel als weiß (oder schwarz) angenommen und weiter
    # gesucht; findet sich nur eine Fläche, füllt ein einzelnes Foto den Scan.
    if frac < 0.35 or sigma > 8.0:
        bg, sigma = _assumed_background(lab, params.background)
        full_notes.append("Foto füllt den Scan, Rand ggf. von Hand zuschneiden")
        logger.info("Scanrand ist kein Scannerhintergrund (%.0f %% einheitlich), nehme L=%.0f an", frac * 100, bg[0])

    fg, thr = _foreground_mask(small, lab, bg, sigma, params.sensitivity)
    cover = float(fg.mean())

    min_area = params.min_area_pct / 100.0 * h * w
    min_side = 0.015 * max(h, w)
    ctx = SeamContext(img, bg, thr, scale) if cover > 0 else None
    rects = _find_rects(fg, min_area, min_side, ctx)
    logger.info("Hintergrund L=%.0f sigma=%.1f Schwelle=%.0f, Vordergrund %.0f %%, %d Rechteck(e)",
                bg[0], sigma, thr, cover * 100, len(rects))
    if len(rects) <= 1 and cover > 0.97:
        return [Photo(1, full_quad, 0.0, 0.4, False, 1.0, full_notes or ["Foto füllt den Scan"])]

    photos: list[Photo] = []
    for rect, fill, split in rects:
        box = cv2.boxPoints(rect).astype(np.float64) / scale
        box[:, 0] = np.clip(box[:, 0], -0.5, W - 0.5)
        box[:, 1] = np.clip(box[:, 1], -0.5, H - 0.5)
        quad = _order_quad(box)
        if min(_quad_size(quad)) < 8:
            continue
        refined_quad, refined, score = _refine_quad(img, quad, bg, sigma)
        notes = []
        conf = 0.5 * min(1.0, fill / FILL_OK) + 0.5 * (score if refined else 0.35)
        if split:
            notes.append("aus zusammenhängender Fläche getrennt")
            conf = min(conf, 0.75)
        if fill < FILL_OK:
            notes.append(f"Fläche nicht sauber rechteckig ({fill:.0%})")
        if not refined:
            notes.append("Kanten nicht verfeinert")
        photos.append(Photo(0, refined_quad, _quad_angle(refined_quad), float(min(1.0, conf)), refined, fill, notes))

    # Doppelte (stark überlappende) Treffer entfernen, größeren behalten
    photos.sort(key=lambda p: -_quad_size(p.quad)[0] * _quad_size(p.quad)[1])
    kept: list[Photo] = []
    for p in photos:
        if any(_quad_iou(p.quad, k.quad) > 0.5 for k in kept):
            continue
        kept.append(p)

    # Leserichtung: Zeilen bilden, darin von links nach rechts
    kept.sort(key=lambda p: p.quad.mean(axis=0)[1])
    rows: list[list[Photo]] = []
    for p in kept:
        cy = p.quad.mean(axis=0)[1]
        ph = _quad_size(p.quad)[1]
        if rows:
            row = rows[-1]
            ry = np.mean([q.quad.mean(axis=0)[1] for q in row])
            rh = np.mean([_quad_size(q.quad)[1] for q in row])
            if abs(cy - ry) < 0.5 * min(ph, rh):
                row.append(p)
                continue
        rows.append([p])
    ordered: list[Photo] = []
    for row in rows:
        row.sort(key=lambda p: p.quad.mean(axis=0)[0])
        ordered.extend(row)
    for i, p in enumerate(ordered, start=1):
        p.index = i
    return ordered


def _quad_iou(a: np.ndarray, b: np.ndarray) -> float:
    inter, _ = cv2.intersectConvexConvex(a.astype(np.float32), b.astype(np.float32))
    ua = cv2.contourArea(a.astype(np.float32))
    ub = cv2.contourArea(b.astype(np.float32))
    return float(inter) / max(ua + ub - inter, 1.0)


def _bg_color_bgr(img: np.ndarray) -> tuple[int, int, int]:
    h, w = img.shape[:2]
    b = max(2, int(0.01 * min(h, w)))
    band = np.concatenate([img[:b].reshape(-1, 3), img[-b:].reshape(-1, 3),
                           img[:, :b].reshape(-1, 3), img[:, -b:].reshape(-1, 3)])
    med = np.median(band, axis=0)
    return int(med[0]), int(med[1]), int(med[2])


def extract(img: np.ndarray, photo: Photo, params: Params | None = None) -> np.ndarray:
    """Schneidet ein erkanntes Foto begradigt aus (BGR)."""
    params = params or Params()
    H, W = img.shape[:2]
    quad = _offset_quad(photo.quad, float(params.padding))
    if params.deskew:
        w, h = _quad_size(quad)
        ow, oh = max(8, int(round(w))), max(8, int(round(h)))
        # Die Ecken liegen auf den Pixelkanten, deshalb -0.5: so sitzt kein halber Hintergrundpixel im Bild.
        dst = np.array([[-0.5, -0.5], [ow - 0.5, -0.5], [ow - 0.5, oh - 0.5], [-0.5, oh - 0.5]], dtype=np.float32)
        M = cv2.getPerspectiveTransform(quad.astype(np.float32), dst)
        out = cv2.warpPerspective(img, M, (ow, oh), flags=cv2.INTER_LANCZOS4,
                                  borderMode=cv2.BORDER_CONSTANT, borderValue=_bg_color_bgr(img))
    else:
        x0 = int(max(0, math.floor(quad[:, 0].min() + 0.5)))
        y0 = int(max(0, math.floor(quad[:, 1].min() + 0.5)))
        x1 = int(min(W, math.ceil(quad[:, 0].max() + 0.5)))
        y1 = int(min(H, math.ceil(quad[:, 1].max() + 0.5)))
        out = img[y0:y1, x0:x1].copy()
    rot = params.rotation % 360
    k = {0: 0, 90: -1, 180: 2, 270: 1}.get(rot, 0)
    if k:
        out = np.ascontiguousarray(np.rot90(out, k))
    return out


def split_array(img: np.ndarray, params: Params | None = None) -> list[Cut]:
    params = params or Params()
    photos = detect(img, params)
    cuts = []
    for p in photos:
        crop = extract(img, p, params)
        cuts.append(Cut(Image.fromarray(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)), p.suffix, p))
    return cuts


def split_image(img_path: Path | str, params: Params | dict | None = None) -> list[Cut]:
    """Lädt einen Scan und liefert alle Fotos als Cut (PIL-Bild, Suffix, Erkennungsdaten)."""
    if isinstance(params, dict):
        params = Params.from_dict(params)
    return split_array(load_image(img_path), params or Params())


def draw_overlay(img: np.ndarray, photos: list[Photo], max_side: int = 900) -> np.ndarray:
    """Zeichnet die erkannten Rahmen auf eine verkleinerte Kopie des Scans (für die Vorschau)."""
    H, W = img.shape[:2]
    s = min(1.0, max_side / max(H, W))
    out = cv2.resize(img, (round(W * s), round(H * s)), interpolation=cv2.INTER_AREA) if s < 1 else img.copy()
    for p in photos:
        q = ((p.quad + 0.5) * s - 0.5).astype(np.int32)
        color = (0, 200, 0) if p.confidence >= 0.6 else (0, 140, 255)
        cv2.polylines(out, [q.reshape(-1, 1, 2)], True, color, 2, cv2.LINE_AA)
        c = q.mean(axis=0).astype(int)
        label = str(p.index)
        cv2.putText(out, label, (int(c[0]) - 8, int(c[1]) + 8), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 0), 4, cv2.LINE_AA)
        cv2.putText(out, label, (int(c[0]) - 8, int(c[1]) + 8), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2, cv2.LINE_AA)
    return out
