# Foto Splitter

Mehrere Fotos auf einmal auf den Scanner legen, einmal scannen, fertig: der Foto Splitter erkennt jedes Foto
auf dem Scan, zieht es gerade (auch wenn es schief lag) und speichert es als eigene Datei. Pixelgenau,
ohne KI-Modell, in wenigen Sekunden je Scan auch auf einem NAS. Die Fotos dürfen sich dabei berühren und
überlappen: die Nahtlinie zwischen zwei Abzügen wird in voller Auflösung gesucht.

## Was er kann

- 1 bis beliebig viele Fotos je Scan, beliebig gedreht (auch 30° und mehr), Hoch- und Querformat gemischt
- Fotos, die dicht an dicht liegen, sich berühren oder überlappen, werden an der Naht getrennt
  (Papierkante, heller Spalt oder Schattenstrich; Außenkanten-Versatz als Bestätigung)
- weißer **oder** schwarzer Scannerhintergrund (automatisch erkannt); auch Scans, die komplett mit Fotos
  bedeckt sind
- Fotos mit weißem Papierrand, sehr helle und sehr dunkle Motive
- Kanten werden in voller Auflösung subpixelgenau gesucht; der Schattensaum am Papierrand wird nicht mitgenommen
- Ausgabe ohne Qualitätsverlust über das Nötige hinaus: volle Scanauflösung, dpi-Angabe des Scans wird
  übernommen, JPEG ohne Farbunterabtastung oder PNG (verlustfrei)
- Begradigen per perspektivischer Entzerrung, Randkorrektur nach innen oder außen in Pixeln
- Nummerierung in Leserichtung (`scan_foto1.jpg`, `scan_foto2.jpg`, …)
- Web-Oberfläche: Vorschau mit erkannten Rahmen, Neu-Schneiden mit anderen Einstellungen, manueller Zuschnitt,
  Drehen je Foto (↺/↻ in 90°-Schritten, verlustfrei, ein Zuschnitt dreht mit),
  Upload per Drag-and-drop, Live-Modus für vollautomatischen Betrieb
- Ordner-Watcher: Scan in den Eingangsordner legen genügt (auch per SMB vom Scanner aus)

Bekannte Grenzen:

- Mit 600 dpi scannen. Die Nahtsuche lebt davon, dass eine Papierkante schärfer ist als jede Bildkante im Abzug;
  bei 300 dpi ist dieser Unterschied kleiner, dann werden aneinanderliegende Fotos öfter nicht getrennt.
- Zwei gleich große Abzüge, die exakt bündig und ohne jeden Spalt oder Schatten aneinanderliegen, können als eine
  Fläche bleiben. Dann wird sie als unsicheres Foto gemeldet; in der Oberfläche mit „Kopie“ und Zuschnitt trennen.
- Ein Foto mit weißem Rand, das ohne jeden Schatten auf weißem Hintergrund liegt, verliert diesen Rand
  (er ist vom Hintergrund nicht zu unterscheiden). Mit geschlossenem Deckel entsteht praktisch immer ein feiner
  Schatten, dann klappt es.
- Füllt ein einzelnes Foto den ganzen Scan, wird der Scan unverändert übernommen.

## Schnellstart lokal (Kommandozeile)

```bash
pip install -r requirements.txt

# einen Scan oder einen ganzen Ordner zerlegen, Ergebnis in ./fotos
python src/split.py scan.jpg
python src/split.py C:/Scans -o C:/Scans/fotos --overlay
```

Optionen: `--padding -3` (Rand in px, negativ = innen beschneiden), `--background auto|white|black`,
`--min-area 0.5` (Mindestfläche in % des Scans), `--sensitivity 50`, `--rotation 90`, `--no-deskew`,
`--overlay` (Kontrollbild mit den erkannten Rahmen), `--quality 95`, `--format jpg|png` (png = verlustfrei),
`-v` zeigt Erkennungsdetails, `-vv` auch jede gefundene Naht.

## Web-App lokal

```bash
INPUT_DIR=./input OUTPUT_DIR=./output PENDING_DIR=./pending python src/app.py
```

Dann http://localhost:8080 öffnen. Scans in `./input` legen oder in der Oberfläche hochladen.

## Deployment auf Synology (Container Manager)

Jeder Push auf `main` lässt GitHub Actions die Tests laufen und baut das Image
`ghcr.io/dernassesmart/foto-splitter:latest` für AMD64 und ARM64. Das Paket ist öffentlich,
die Synology braucht kein Login bei ghcr.io. Auf die Synology muss nur eine Datei: `docker-compose.yml`.

1. Freigegebenen Ordner anlegen bzw. die drei Pfade in der `docker-compose.yml` an die eigene Ablage anpassen:

```yaml
volumes:
  - /volume1/photos/scan-eingang:/data/input     # hier landen die Scans
  - /volume1/photos/scan-ausgang:/data/output    # hier die geschnittenen Fotos
  - /volume1/photos/scan-pending:/data/pending   # Vorschau-Zwischenstand + settings.json
```

2. Container Manager → Projekt → Erstellen → Name `foto-splitter`, Pfad z. B. `/volume1/docker/foto-splitter`,
   Quelle „docker-compose.yml hochladen“ (oder „erstellen“ und den Inhalt einfügen) → Weiter → Fertig.
3. http://NAS:8080 öffnen.

Gibt es das Projekt aus einer älteren Version schon (Variablen `PROMINENCE`/`PADDING`/`ROTATION`): Projekt
stoppen und löschen, dann wie oben neu anlegen. Die Bind-Mounts bleiben erhalten, es gehen keine Scans verloren.

Neue Version einspielen (nach jedem grünen CI-Lauf), per SSH auf der Synology:

```bash
# in den Projektordner wechseln
cd /volume1/docker/foto-splitter
# neues Image holen und den Container damit neu starten
sudo docker compose pull && sudo docker compose up -d
```

Verarbeitete Scans wandern nach `scan-eingang/done`.

## Einstellungen

Als Umgebungsvariable (Startwert) oder live in der Web-Oberfläche (wird in `PENDING_DIR/settings.json` gemerkt):

| Variable       | Standard | Bedeutung |
|----------------|----------|-----------|
| `BACKGROUND`   | `auto`   | `auto`, `white` (Deckel zu) oder `black` (Deckel offen, schwarze Unterlage) |
| `PADDING`      | `-3`     | Randkorrektur in Pixeln: negativ = innen beschneiden, positiv = Hintergrund mitnehmen |
| `SENSITIVITY`  | `50`     | 0..100, höher = auch sehr helle Fotos auf Weiß trennen, niedriger bei Fleckenalarm |
| `MIN_AREA_PCT` | `0.5`    | Mindestfläche eines Fotos in Prozent der Scanfläche (kleinere Flecken = Staub) |
| `ROTATION`     | `0`      | zusätzlich drehen: 0, 90, -90, 180 |
| `DESKEW`       | `1`      | 1 = begradigen, 0 = nur achsparallel ausschneiden |
| `DRYRUN`       | `1`      | 1 = Vorschau in der Oberfläche, dann GO; 0 = sofort speichern (Live) |
| `JPEG_QUALITY` | `95`     | JPEG-Qualität der Ausgabedateien (immer ohne Farbunterabtastung, dpi des Scans bleibt erhalten) |
| `OUTPUT_FORMAT`| `jpg`    | `jpg` oder `png` (verlustfrei, etwa dreimal so große Dateien) |
| `MAX_PARALLEL` | `2`      | so viele Scans werden gleichzeitig erkannt; ein 600-dpi-Scan braucht dabei kurz etwa 1 GB RAM (nur als Umgebungsvariable) |

## Funktionsweise

1. Hintergrundfarbe und Rauschen aus dem Scanrand schätzen.
2. Vordergrundmaske aus Farbabstand zum Hintergrund plus Kanten (Canny); alles, was nicht mit dem Hintergrund
   am Scanrand zusammenhängt, ist Foto. So bleiben weiße Papierränder und helle Himmel beim Foto.
3. Jede Fläche wird zum kleinsten gedrehten Rechteck; Staub fliegt über die Mindestfläche raus.
4. Nahtsuche (`src/seams.py`): Liegen Fotos aneinander, bilden sie eine Fläche. Die wird achsparallel in voller
   Auflösung ausgeschnitten, und für waagerechte wie senkrechte Nähte entsteht eine Belegkarte: starker Beleg sind
   helle Striche (Spalt, weiße Schnittkante), dunkle Striche (Schatten des oberen Abzugs), schmale Streifen in
   Hintergrundfarbe und 1-px-scharfe Sprünge; mittelscharfe Sprünge zählen schwach (die liefert auch scharfer
   Bildinhalt). Ein Winkel-Sweep (±4°) sucht die Gerade mit dem meisten Beleg, die nirgends Foto-Inneres ohne
   Beleg durchquert und bis an beide Enden reicht. Nähte mit nur schwachem Beleg (Kante eines überlappenden,
   leicht erhöhten Abzugs) gelten nur, wenn der Außenrand der Fläche an der Naht einen Versatz oder Knick hat,
   denn zwei Papierstücke fluchten so gut wie nie. Die Maske wird an der Naht geteilt, jeder Teil bekommt sein
   eigenes Rechteck und seinen Winkel, und die Suche wiederholt sich (bis 16 Fotos je Fläche).
5. Kantenverfeinerung in voller Auflösung: je Seite werden bis zu 160 Stützpunkte senkrecht zur Kante abgetastet,
   der schärfste Farbsprung nach dem Hintergrund (die Papierkante, nicht der Schatten) subpixelgenau bestimmt und
   eine Gerade robust (RANSAC) gefittet. Schnittpunkte der vier Geraden = Ecken. Eine Seite, vor der kein
   Hintergrund liegt (Nachbarfoto), läuft parallel zur Gegenseite durch die Naht.
6. Perspektivische Entzerrung auf ein gerades Rechteck, Randkorrektur, optional Drehung.

## Tests

```bash
pip install pytest
python -m pytest -q tests          # Erkennung mit synthetischen Scans (Ground Truth bekannt) + Web-App
python tests/bench.py --seeds 8    # Genauigkeits-Benchmark je Szenario (Eckenfehler in Pixeln)
```

Die synthetischen Scans (`tests/synth.py`) enthalten Rauschen, Vignette, Schattensaum, JPEG-Artefakte, weiße
Papierränder, sehr helle und sehr dunkle Motive. Auf A4 bei 300 dpi liegt der mittlere Eckenfehler bei etwa
0,3 Pixeln.

Echte Scans: Legt man Scans nach `beispiele/` und eine `beispiele/erwartet.json` (`{"scan.jpg": 4, ...}` =
erwartete Fotozahl) daneben, prüft `tests/test_beispiele.py` die Erkennung darauf (der Ordner bleibt lokal,
er ist in `.gitignore`). Stand Dezember 2026: 10 Brother-Scans (A4, 600 dpi) mit je 4 dicht gelegten, teils
überlappenden Abzügen, alle 40 Fotos richtig getrennt, 4–7 s je Scan auf einem Laptop.
