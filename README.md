# Foto Splitter

Mehrere Fotos auf einmal auf den Scanner legen, einmal scannen, fertig: der Foto Splitter erkennt jedes Foto
auf dem Scan, zieht es gerade (auch wenn es schief lag) und speichert es als eigene Datei. Pixelgenau,
ohne KI-Modell, läuft in Sekundenbruchteilen auf einem NAS.

## Was er kann

- 1 bis beliebig viele Fotos je Scan, beliebig gedreht (auch 30° und mehr), Hoch- und Querformat gemischt
- weißer **oder** schwarzer Scannerhintergrund (automatisch erkannt)
- Fotos mit weißem Papierrand, sehr helle und sehr dunkle Motive
- Kanten werden in voller Auflösung subpixelgenau gesucht; der Schattensaum am Papierrand wird nicht mitgenommen
- Begradigen per perspektivischer Entzerrung, Randkorrektur nach innen oder außen in Pixeln
- Nummerierung in Leserichtung (`scan_foto1.jpg`, `scan_foto2.jpg`, …)
- Web-Oberfläche: Vorschau mit erkannten Rahmen, Neu-Schneiden mit anderen Einstellungen, manueller Zuschnitt,
  Upload per Drag-and-drop, Live-Modus für vollautomatischen Betrieb
- Ordner-Watcher: Scan in den Eingangsordner legen genügt (auch per SMB vom Scanner aus)

Bekannte Grenzen:

- Fotos, die sich berühren oder weniger als etwa 1 mm Abstand haben, verschmelzen zu einer Fläche. Dann wird die
  Fläche als ein unsicheres Foto gemeldet; manuell zuschneiden oder mit mehr Abstand neu scannen.
- Ein Foto mit weißem Rand, das ohne jeden Schatten auf weißem Hintergrund liegt, verliert diesen Rand
  (er ist vom Hintergrund nicht zu unterscheiden). Mit geschlossenem Deckel entsteht praktisch immer ein feiner
  Schatten, dann klappt es.
- Füllt ein Foto den ganzen Scan, wird der Scan unverändert übernommen.

## Schnellstart lokal (Kommandozeile)

```bash
pip install -r requirements.txt

# einen Scan oder einen ganzen Ordner zerlegen, Ergebnis in ./fotos
python src/split.py scan.jpg
python src/split.py C:/Scans -o C:/Scans/fotos --overlay
```

Optionen: `--padding -3` (Rand in px, negativ = innen beschneiden), `--background auto|white|black`,
`--min-area 0.5` (Mindestfläche in % des Scans), `--sensitivity 50`, `--rotation 90`, `--no-deskew`,
`--overlay` (Kontrollbild mit den erkannten Rahmen), `--quality 95`.

## Web-App lokal

```bash
INPUT_DIR=./input OUTPUT_DIR=./output PENDING_DIR=./pending python src/app.py
```

Dann http://localhost:8080 öffnen. Scans in `./input` legen oder in der Oberfläche hochladen.

## Deployment auf Synology (Container Manager)

Jeder Push auf `main` lässt GitHub Actions die Tests laufen und baut das Image
`ghcr.io/dernassesmart/foto-splitter:latest` für AMD64 und ARM64.

1. Container Manager → Projekt → Erstellen, `docker-compose.yml` einfügen
2. Pfade anpassen:

```yaml
volumes:
  - /volume1/photos/scan-eingang:/data/input
  - /volume1/photos/scan-ausgang:/data/output
  - /volume1/photos/scan-pending:/data/pending
```

3. Starten, dann http://NAS:8080 öffnen.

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
| `JPEG_QUALITY` | `95`     | Qualität der Ausgabedateien |

## Funktionsweise

1. Hintergrundfarbe und Rauschen aus dem Scanrand schätzen.
2. Vordergrundmaske aus Farbabstand zum Hintergrund plus Kanten (Canny); alles, was nicht mit dem Hintergrund
   am Scanrand zusammenhängt, ist Foto. So bleiben weiße Papierränder und helle Himmel beim Foto.
3. Jede Fläche wird zum kleinsten gedrehten Rechteck; Staub fliegt über die Mindestfläche raus, zusammenhängende
   Flächen werden per Erosion getrennt.
4. Kantenverfeinerung in voller Auflösung: je Seite werden bis zu 160 Stützpunkte senkrecht zur Kante abgetastet,
   der schärfste Farbsprung nach dem Hintergrund (die Papierkante, nicht der Schatten) subpixelgenau bestimmt und
   eine Gerade robust (RANSAC) gefittet. Schnittpunkte der vier Geraden = Ecken.
5. Perspektivische Entzerrung auf ein gerades Rechteck, Randkorrektur, optional Drehung.

## Tests

```bash
pip install pytest
python -m pytest -q tests          # Erkennung mit synthetischen Scans (Ground Truth bekannt) + Web-App
python tests/bench.py --seeds 8    # Genauigkeits-Benchmark je Szenario (Eckenfehler in Pixeln)
```

Die synthetischen Scans (`tests/synth.py`) enthalten Rauschen, Vignette, Schattensaum, JPEG-Artefakte, weiße
Papierränder, sehr helle und sehr dunkle Motive. Auf A4 bei 300 dpi liegt der mittlere Eckenfehler bei etwa
0,3 Pixeln.
