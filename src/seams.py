"""
seams.py – trennt Fotos, die ohne Spalt aneinander oder übereinander auf dem Scanner liegen.

Liegen Abzüge dicht an dicht, verschmelzen sie in der Vordergrundmaske zu einer Fläche. Die Naht
zwischen zwei Abzügen ist in voller Auflösung aber gut zu sehen:
  * ein scharfer Sprung (Papierkante, 1–2 Pixel breit),
  * ein heller Strich (Scannerhintergrund im Spalt oder die weiße Schnittkante des oberen Abzugs),
  * ein dunkler Strich (Schattenwurf des oberen Abzugs),
  * ein schmaler Streifen in Hintergrundfarbe.
Inhaltskanten im Foto sind dagegen weich: Abzug plus Scanneroptik verschmieren sie bei 600 dpi über
5–6 Pixel. Darauf beruht die Unterscheidung.

Je Fläche wird das umschließende Rechteck achsparallel ausgeschnitten, eine Belegkarte für waagerechte
und für senkrechte Nähte gerechnet und mit einem schmalen Winkel-Sweep (±4°) die Gerade gesucht, die
möglichst viel Beleg trägt und nirgends Foto-Inneres ohne Beleg durchquert. Daran wird die Maske geteilt,
die Teile werden rekursiv weiter untersucht (jeder Teil bekommt sein eigenes Rechteck und seinen Winkel).
"""
from __future__ import annotations

import logging
import math

import cv2
import numpy as np

logger = logging.getLogger("foto-splitter")

SEAM_MAX_SIDE = 7200          # Nahtsuche in voller Auflösung bis zu dieser Kantenlänge, darüber verkleinert
ANGLES = np.arange(-4.0, 4.01, 0.25)   # Winkel-Sweep relativ zum umschließenden Rechteck
BLOCK = 64                    # Spaltenblöcke für den Sweep (Pixel)
BAND = 4                      # Zeilenbänder für den Sweep (Pixel); die Belegkarte ist quer dazu 7 px dick
GAP = 8                       # so weit beidseitig Foto -> Punkt liegt „innen“
MIN_GOOD = 0.30               # Anteil der Linie mit Beleg im Inneren, mindestens
MAX_BAD = 0.25                # Anteil Foto-Inneres ohne Beleg, höchstens
MIN_STRONG = 0.70             # Dichte starker Belege im Inneren, mindestens ...
MIN_STRONG_ALT = 0.25         # ... oder wenigstens so viel stark und
MIN_ANY_ALT = 0.80            #     so viel Beleg insgesamt (weiche Nähte, z. B. leicht gewölbter Abzug)
MARGIN = 0.08                 # kein Schnitt näher als 8 % der Kantenlänge am Rand
END_FRAC = 0.10               # der Beleg muss bis in die äußeren 10 % der Linie im Foto-Inneren reichen
                              # (Bildinhalt endet im Foto, Nähte reichen bis zum Rand)
PAD = 48                      # Rand um das Rechteck im Ausschnitt (Nahtauflösung), damit der Außenrand prüfbar ist
RELAX_BAD = 0.30              # schwache Nähte (nur mittelscharfer Sprung) gelten mit Lücken bis 30 % ...
RELAX_ANY = 0.60              # ... und 60 % Gesamtbeleg, wenn der Außenrand die Naht bestätigt:
KINK_STEP = 2.5               # Versatz der Außenkante an der Naht (px) oder
KINK_DEG = 1.00               # Knick der Außenkante (Grad); Papierkanten wackeln von sich aus bis ~0,5°
KINK_SKIP, KINK_SPAN = 25, 300   # Außenrand wird 25..300 px neben der Naht abgetastet
STEP_MIN = 25                 # Mindestsprung (L plus halbe Buntheit) für eine Papierkante
RIDGE_MIN = 12                # Mindesthöhe eines hellen/dunklen Strichs
MAX_DEPTH = 4                 # Rekursionstiefe der Nahtsuche (bis 16 Fotos je Fläche)


class SeamContext:
    """Lab-Bild in Nahtauflösung plus Hintergrundmodell, einmal je Scan."""

    def __init__(self, img_bgr: np.ndarray, bg: np.ndarray, thr: float, scale: float):
        H, W = img_bgr.shape[:2]
        self.seam_scale = min(1.0, SEAM_MAX_SIDE / max(H, W))
        if self.seam_scale < 1.0:
            img_bgr = cv2.resize(img_bgr, (round(W * self.seam_scale), round(H * self.seam_scale)),
                                 interpolation=cv2.INTER_AREA)
        self.lab = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2LAB)
        self.bg = np.asarray(bg, dtype=np.float32)
        self.thr = float(thr)
        self.scale = float(scale)                       # Arbeitsauflösung / Vollauflösung
        self.f = self.seam_scale / self.scale           # Arbeits- -> Nahtauflösung
        # Schärfefenster: Inhaltskanten sind bei 600 dpi ~6 px breit, bei 300 dpi ~3 px
        self.win = int(max(2, min(4, round(max(H, W) * self.seam_scale / 2000.0))))
        # Spalt in Hintergrundfarbe zählt als Naht bis etwa 1 mm Breite (A4: 600 dpi -> 24 px, 300 dpi -> 13 px)
        self.band = int(max(13, round(0.0035 * max(H, W) * self.seam_scale))) | 1

    def rectify(self, rect_work, pad: int = 0):
        """Affine Abbildung Nahtauflösung -> achsparalleler Ausschnitt des gedrehten Rechtecks (+ pad Rand)."""
        (cx, cy), (rw, rh), ang = rect_work
        cx, cy, rw, rh = cx * self.f, cy * self.f, rw * self.f, rh * self.f
        ow, oh = max(8, int(round(rw))) + 2 * pad, max(8, int(round(rh))) + 2 * pad
        M = cv2.getRotationMatrix2D((cx, cy), ang, 1.0)
        M[0, 2] += ow / 2.0 - cx
        M[1, 2] += oh / 2.0 - cy
        return M, ow, oh


def _evidence(S: np.ndarray, L: np.ndarray, bgl: np.ndarray, win: int, band: int, ax: int) -> np.ndarray:
    """Belegkarte für Nähte quer zur Achse ax (0 = waagerechte Nähte, 1 = senkrechte).

    2 = starker Beleg (heller/dunkler Strich, Spalt in Hintergrundfarbe, sehr scharfer Sprung),
    1 = schwacher Beleg (mittelscharfer Sprung, wie ihn auch scharfe Bildinhalte liefern)."""
    def sl(a, lo, hi):          # Ausschnitt [lo, len-hi) entlang ax
        n = a.shape[ax]
        return a[lo:n - hi] if ax == 0 else a[:, lo:n - hi]

    ev = np.zeros(S.shape, np.uint8)
    # Sprung: Differenz über 2 px im Verhältnis zur Differenz über 2*win px (Schärfe). Eine blanke
    # Papierkante ist praktisch ein 1-px-Sprung (>= 90 %, stark); scharfer Bildinhalt im Abzug kommt
    # auf 60-75 %, zählt ab 50 % nur schwach, weicher Inhalt gar nicht.
    d2 = cv2.absdiff(sl(S, 2, 0), sl(S, 0, 2))                  # sitzt bei y+1
    dw = cv2.absdiff(sl(S, 2 * win, 0), sl(S, 0, 2 * win))      # sitzt bei y+win
    a = sl(d2, win - 1, win - 1) if win > 1 else d2
    big = a >= STEP_MIN
    sl(ev, win, win)[...] = (big & (a * 2 >= dw)).astype(np.uint8) + (big & (a * 10 >= dw * 9)).astype(np.uint8)
    del d2, dw, a, big
    # heller Strich (weiße Kante, Hintergrund im Spalt) oder dunkler Strich (Schatten), 1-3 px breit
    c = sl(L, 2, 2)
    hi = cv2.max(sl(L, 0, 4), sl(L, 4, 0))
    lo = cv2.min(sl(L, 0, 4), sl(L, 4, 0))
    # heller Strich: deutlich (>= 12) ab L 190, oder zart (>= 6) wenn fast Hintergrundweiß (>= 230, Schlitz
    # zwischen zwei Abzügen mit weißem Rand)
    bright = ((cv2.subtract(c, hi) >= RIDGE_MIN) & (c >= 190)) | ((cv2.subtract(c, hi) >= RIDGE_MIN // 2) & (c >= 230))
    dark = cv2.subtract(lo, c) >= RIDGE_MIN
    sl(ev, 2, 2)[...] = np.maximum(sl(ev, 2, 2), (bright | dark).astype(np.uint8) * 2)
    del hi, lo, bright, dark
    # schmaler Streifen in Hintergrundfarbe: Spalt zwischen den Abzügen
    k = np.ones((band, 1) if ax == 0 else (1, band), np.uint8)
    opened = cv2.morphologyEx(bgl, cv2.MORPH_OPEN, k)
    ev = np.maximum(ev, (bgl & (opened == 0)) * 2)
    # Toleranz quer zur Naht: Zeilenbänder von BAND px und 0,25°-Winkelschritte dürfen nichts verlieren
    return cv2.dilate(ev, np.ones((7, 1) if ax == 0 else (1, 7), np.uint8))


def _stats(ev: np.ndarray, mask: np.ndarray, bgl: np.ndarray, ax: int):
    """Linienstatistik quer zur Achse ax: je Linie (Zeile bzw. Spalte) und Spaltenblock die Summen von
    starkem Beleg, Beleg insgesamt, Länge innen, Länge am Rand. Liefert (voll, gebändert) als float32.

    Hintergrundfarbene Stellen ohne Beleg (Kerben zwischen abgerundeten Ecken, Löcher) zählen neutral:
    weder innen noch Rand."""
    g = GAP
    inner = np.zeros_like(mask)
    edge = np.zeros_like(mask)
    if ax == 0:
        inner[g:-g] = mask[:-2 * g] & mask[2 * g:]      # beidseitig Foto
        edge[g:-g] = mask[:-2 * g] ^ mask[2 * g:]       # einseitig Foto
    else:
        inner[:, g:-g] = mask[:, :-2 * g] & mask[:, 2 * g:]
        edge[:, g:-g] = mask[:, :-2 * g] ^ mask[:, 2 * g:]
    neutral = (bgl > 0) & (ev == 0)
    inner &= ~neutral
    edge &= ~neutral
    maps = [(ev == 2) & inner.astype(bool), (ev > 0) & inner.astype(bool), inner, edge]
    H, W = ev.shape
    n, w = (H, W) if ax == 0 else (W, H)                # n Linien, w Pixel je Linie
    nb = max(1, w // BLOCK)
    nbd = n // BAND
    full, band = [], []
    for mp in maps:
        mp = mp.astype(np.uint8) * 255                  # 0/1 -> 0/255, damit INTER_AREA Mittelwerte auflöst
        if ax == 0:
            mp = mp[:, :nb * BLOCK]
            f1 = cv2.resize(mp, (nb, n), interpolation=cv2.INTER_AREA)
            f2 = cv2.resize(mp[:nbd * BAND], (nb, nbd), interpolation=cv2.INTER_AREA)
        else:
            mp = mp[:nb * BLOCK]
            f1 = cv2.resize(mp, (n, nb), interpolation=cv2.INTER_AREA).T
            f2 = cv2.resize(mp[:, :nbd * BAND], (nbd, nb), interpolation=cv2.INTER_AREA).T
        full.append(f1.astype(np.float32) * (BLOCK / 255.0))
        band.append(f2.astype(np.float32) * (BLOCK * BAND / 255.0))
    return np.stack(full, axis=-1), np.stack(band, axis=-1)


def _gather(A: np.ndarray, shifts: np.ndarray, rows=None) -> np.ndarray:
    """Blockwerte je Zeile entlang einer geneigten Linie: Spaltenblock j wird um shifts[j] Zeilen versetzt."""
    H, nb = A.shape[:2]
    pad = int(np.abs(shifts).max()) + 1
    P = np.zeros((H + 2 * pad, nb, A.shape[2]), np.float32)
    P[pad:pad + H] = A
    r = np.arange(H) if rows is None else np.asarray(rows)
    idx = r[:, None] + pad + shifts[None, :]
    return P[idx, np.arange(nb)[None, :]]                                           # (Zeilen, nb, Kanäle)


def _ends_ok(g: np.ndarray) -> bool:
    """Reicht der Beleg bis an beide Enden der Linie im Foto-Inneren? g: (nb, Kanäle) einer Linie."""
    i, ea = g[:, 2], g[:, 1]
    inner = np.nonzero(i >= 0.5 * i.max())[0]
    if len(inner) < 3:
        return True
    strong = inner[ea[inner] >= 0.5 * i[inner]]            # Blöcke, die überwiegend Beleg tragen
    if len(strong) == 0:
        return False
    k = max(1, int(round(END_FRAC * len(inner))))
    return bool(strong[0] - inner[0] < k and inner[-1] - strong[-1] < k)


def _quality(sums: np.ndarray, full: float):
    """Je Linie: Güte (starker Beleg zählt voll, schwacher halb), Lücken, Dichte stark, Zulässigkeit."""
    es, ea, i, x = (sums[:, k].astype(np.float64) for k in range(4))
    ext = np.maximum(i + x, 1)
    good = (es + 0.5 * (ea - es)) / ext
    bad = (i - ea) / ext
    dens_s = es / np.maximum(i, 1)
    dens_a = ea / np.maximum(i, 1)
    ok = (i + x >= 0.3 * full) & (good >= MIN_GOOD) & (bad <= MAX_BAD) & \
         ((dens_s >= MIN_STRONG) | ((dens_s >= MIN_STRONG_ALT) & (dens_a >= MIN_ANY_ALT)))
    return good, bad, dens_s, ok


def _robust_line(t: np.ndarray, v: np.ndarray):
    """Gerade v = a + b*t mit Ausreißer-Ausschluss; liefert (a, b) oder None."""
    if len(t) < 8:
        return None
    b, a = np.polyfit(t, v, 1)
    r = v - (a + b * t)
    mad = float(np.median(np.abs(r - np.median(r)))) * 1.4826 + 0.3
    keep = np.abs(r) <= max(3.0 * mad, 1.5)
    if keep.sum() < 8:
        return None
    b, a = np.polyfit(t[keep], v[keep], 1)
    return float(a), float(b)


def _boundary_kink(d1: np.ndarray, thr: float, ax: int, c: int, l0: int, l1: int):
    """Hat der Außenrand der Fläche an den Enden der Kandidatenlinie c einen Versatz oder Knick?

    Zwei getrennte Abzüge fluchten so gut wie nie exakt; eine Inhaltskante im Foto lässt den Außenrand
    glatt. Liefert True (Naht bestätigt), False (Rand glatt) oder None (kein Ende prüfbar, z. B. weil
    die Linie an anderen Fotos oder am Scanrand endet)."""
    B = d1 if ax == 0 else d1.T                    # Zeilen = Linien quer zur Naht, Spalten = entlang der Naht
    W = B.shape[1]
    tl = np.arange(max(l0, c - KINK_SPAN), c - KINK_SKIP, 4)
    tr = np.arange(c + KINK_SKIP, min(l1, B.shape[0] - 1, c + KINK_SPAN) + 1, 4)
    if len(tl) < 8 or len(tr) < 8:
        return None
    rows = np.concatenate([tl, tr])
    nl = len(tl)
    found = []
    for side in (0, 1):
        sub = (B[rows] if side == 0 else B[rows, ::-1]).astype(np.float32)
        nb = sub >= thr                              # kein Hintergrund
        has = nb.any(axis=1)
        k = np.argmax(nb, axis=1)                    # erste Nicht-Hintergrund-Spalte vom Rand her
        kk = np.maximum(k, 1)
        v0 = sub[np.arange(len(rows)), kk - 1]
        v1 = sub[np.arange(len(rows)), kk]
        frac = np.clip((thr - v0) / np.maximum(v1 - v0, 1e-3), 0.0, 1.0)   # Subpixel: Schwelle interpolieren
        pos = kk - 1 + frac
        usable = has & (k >= 2) & (k < 0.5 * W)      # k 0/1: Nachbarfoto oder Scanrand -> unbrauchbar
        ul, ur = usable[:nl], usable[nl:]
        if ul.sum() < 8 or ur.sum() < 8:
            continue
        fl = _robust_line(tl[ul].astype(np.float64), pos[:nl][ul])
        fr = _robust_line(tr[ur].astype(np.float64), pos[nl:][ur])
        if fl is None or fr is None:
            continue
        step = abs((fl[0] + fl[1] * c) - (fr[0] + fr[1] * c))
        kink = abs(math.degrees(math.atan(fl[1]) - math.atan(fr[1])))
        found.append(step >= KINK_STEP or kink >= KINK_DEG)
    if not found:
        return None
    return any(found)


def _best_line(ev: np.ndarray, mask: np.ndarray, bgl: np.ndarray, d1: np.ndarray, thr: float, ax: int,
               l0: int, l1: int, lo: int, hi: int):
    """Beste Nahtgerade quer zur Achse ax: (Linie an der Bildmitte, Winkel, Beleg, Lücken, Dichte, Art) oder None.

    l0..l1: Ausdehnung der Fläche quer zur Naht (Linienindizes), lo..hi: zulässige Linienpositionen."""
    A, Ab = _stats(ev, mask, bgl, ax)                      # (H, nb, 4), (Hb, nb, 4); H = Linien, nb = Blöcke
    H, nb = A.shape[:2]
    Hb = Ab.shape[0]
    W = ev.shape[1 - ax]
    xs = (np.arange(nb) + 0.5) * BLOCK - W / 2.0
    full = float((Ab[:, :, 2] + Ab[:, :, 3]).sum(axis=1).max()) if Hb else 0.0
    if full <= 0 or hi <= lo:
        return None
    blo, bhi = int(math.ceil(lo / BAND)), int(math.floor(hi / BAND))
    best = None                                            # (good, band, phi)
    relaxed = []                                           # (good, band, phi) schwacher Kandidaten
    for phi in ANGLES:
        t = math.tan(math.radians(phi))
        sh = np.round(t * xs / BAND).astype(np.int64)
        G = _gather(Ab, sh)
        sums = G.sum(axis=1)
        good, bad, dens, ok = _quality(sums, full)
        es, ea, i, x = (sums[:, k] for k in range(4))
        ext = np.maximum(i + x, 1)
        rel = (i + x >= 0.3 * full) & (good >= MIN_GOOD) & (bad <= RELAX_BAD) & (ea / np.maximum(i, 1) >= RELAX_ANY)
        ok[:blo] = False
        ok[bhi:] = False
        rel[:blo] = False
        rel[bhi:] = False
        for j in np.nonzero(ok)[0]:
            if (best is None or good[j] > best[0]) and _ends_ok(G[j]):
                best = (float(good[j]), int(j), float(phi))
        for j in np.nonzero(rel)[0]:
            relaxed.append((float(good[j]), int(j), float(phi)))
    kind = "stark"
    if best is None:
        # Schwache Kandidaten (nur mittelscharfer Sprung): nur mit Bestätigung durch den Außenrand
        relaxed.sort(reverse=True)
        tried = []
        for good_j, j, phi in relaxed:
            if any(abs(j - q) < max(2, 0.03 * Hb) for q in tried):
                continue
            tried.append(j)
            if len(tried) > 4:
                break
            if _boundary_kink(d1, thr, ax, j * BAND + BAND // 2, l0, l1):
                best = (good_j, j, phi)
                kind = "Außenrand"
                break
    if best is None:
        return None
    # Zeile innerhalb des Bandes genau bestimmen (±1 Band, volle Zeilenauflösung)
    _, j, phi = best
    t = math.tan(math.radians(phi))
    sh = np.round(t * xs).astype(np.int64)
    rows = np.arange(max(0, (j - 1) * BAND), min(H, (j + 2) * BAND))
    G = _gather(A, sh, rows)
    good, bad, dens, ok = _quality(G.sum(axis=1), full / BAND)
    k = int(np.argmax(np.where(ok, good, -1.0))) if ok.any() else int(np.argmax(good))
    return int(rows[k]), phi, float(good[k]), float(bad[k]), float(dens[k]), kind


def find_seam(ctx: SeamContext, rect_work, m: np.ndarray, offset: tuple[int, int], min_side_work: float):
    """Sucht in einer Vordergrundfläche die beste Nahtgerade.

    rect_work/m/offset in Arbeitsauflösung. Liefert ((p0, p1) in Arbeitskoordinaten, Beschreibung) oder None.
    """
    M, ow, oh = ctx.rectify(rect_work, PAD)
    if min(ow, oh) - 2 * PAD < 3 * max(8, min_side_work * ctx.f):
        return None
    crop = cv2.warpAffine(ctx.lab, M, (ow, oh), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    f = ctx.f
    T = np.array([[f, 0.0, offset[0] * f], [0.0, f, offset[1] * f], [0.0, 0.0, 1.0]])
    Mm = (np.vstack([M, [0.0, 0.0, 1.0]]) @ T)[:2]
    mask = cv2.warpAffine(m, Mm, (ow, oh), flags=cv2.INTER_NEAREST, borderMode=cv2.BORDER_CONSTANT,
                          borderValue=0)

    L, a, b = cv2.split(crop)
    del crop
    chroma = cv2.add(cv2.absdiff(a, 128), cv2.absdiff(b, 128))                     # uint8, gesättigt
    S = cv2.add(L, chroma >> 1, dtype=cv2.CV_16S)                                   # L + halbe Buntheit
    bg = [int(round(v)) for v in ctx.bg]
    d1 = cv2.add(cv2.add(cv2.absdiff(L, bg[0]), cv2.absdiff(a, bg[1])), cv2.absdiff(b, bg[2]))
    bgl = (d1 < ctx.thr).astype(np.uint8)
    del a, b, chroma

    rows_any = np.nonzero(mask.any(axis=1))[0]
    cols_any = np.nonzero(mask.any(axis=0))[0]
    if len(rows_any) == 0 or len(cols_any) == 0:
        return None
    best = None
    for ax in (0, 1):
        ev = _evidence(S, L, bgl, ctx.win, ctx.band, ax)
        lines = rows_any if ax == 0 else cols_any
        l0, l1 = int(lines[0]), int(lines[-1])              # Ausdehnung der Fläche quer zur Naht
        margin = max(MARGIN * (l1 - l0), 2.0 * min_side_work * f)
        res = _best_line(ev, mask, bgl, d1, ctx.thr, ax, l0, l1, int(l0 + margin), int(l1 - margin))
        del ev
        if res is None:
            continue
        y0, phi, good, bad, dens, kind = res
        if best is None or good > best[2]:
            best = (ax, y0, good, bad, dens, phi, kind, l1 - l0)
    if best is None:
        return None

    ax, y0, good, bad, dens, phi, kind, extent = best
    Wx = ow if ax == 0 else oh
    t = math.tan(math.radians(phi))
    if ax == 0:
        pts = np.array([[0.0, y0 - t * (Wx / 2.0)], [float(Wx), y0 + t * (Wx / 2.0)]])
    else:   # transponiert gerechnet: Linie = x im Ausschnitt
        pts = np.array([[y0 - t * (Wx / 2.0), 0.0], [y0 + t * (Wx / 2.0), float(Wx)]])
    inv = cv2.invertAffineTransform(M)
    full = np.hstack([pts, np.ones((2, 1))]) @ inv.T          # Nahtauflösung
    work = full / f                                            # Arbeitsauflösung
    desc = f"{'waagerecht' if ax == 0 else 'senkrecht'} bei {y0 - PAD}/{extent}, Winkel {phi:+.2f}°, " \
           f"Beleg {good:.2f}, Lücken {bad:.2f}, Dichte {dens:.2f}, {kind}"
    return (work[0], work[1]), desc


def cut_mask(m: np.ndarray, offset: tuple[int, int], p0: np.ndarray, p1: np.ndarray):
    """Teilt eine Maske an der Geraden p0-p1 (Arbeitskoordinaten) in die Flächen beider Seiten."""
    h, w = m.shape
    xs = np.arange(w, dtype=np.float64)[None, :] + offset[0] - p0[0]
    ys = np.arange(h, dtype=np.float64)[:, None] + offset[1] - p0[1]
    u = p1 - p0
    side = xs * u[1] - ys * u[0]
    fg = m > 0
    return [(fg & (side < 0)).astype(np.uint8), (fg & (side >= 0)).astype(np.uint8)]
