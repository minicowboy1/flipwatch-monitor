# KartonBarato en un servidor: panel + monitores 24/7, sin tu PC prendida.
FROM python:3.12-slim

# FLIPWATCH_DATA debe ser un disco persistente (volumen); ahí viven
# config.yaml, .env y el historial. FLIPWATCH_PASSWORD se pone en el servidor.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    FLIPWATCH_DATA=/data \
    FLIPWATCH_HOST=0.0.0.0 \
    PORT=8080

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY flipwatch ./flipwatch
# decklists: 'decklist_file: mazos/mi-mazo.txt' se busca aquí
COPY mazos ./mazos

EXPOSE 8080
CMD ["python", "-m", "flipwatch", "web"]
