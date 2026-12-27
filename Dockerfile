FROM python:3.12-slim

WORKDIR /app

# opencv-python-headless bringt seine Bibliotheken selbst mit; libglib wird von manchen Versionen noch gebraucht.
RUN apt-get update && apt-get install -y --no-install-recommends libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/

RUN mkdir -p /data/input /data/output /data/pending

ENV INPUT_DIR=/data/input \
    OUTPUT_DIR=/data/output \
    PENDING_DIR=/data/pending \
    BACKGROUND=auto \
    PADDING=-3 \
    SENSITIVITY=50 \
    MIN_AREA_PCT=0.5 \
    ROTATION=0 \
    DESKEW=1 \
    DRYRUN=1 \
    JPEG_QUALITY=95 \
    MAX_PARALLEL=2 \
    PYTHONUNBUFFERED=1

EXPOSE 8080

HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/pending', timeout=4)" || exit 1

CMD ["python", "src/app.py"]
