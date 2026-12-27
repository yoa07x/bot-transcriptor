# Imagen oficial de Python (Railway la construye con Nixpacks o Dockerfile).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Railway monta el volumen persistente en /data; la base SQLite vive ahí.
ENV DATABASE_PATH=/data/bot.db
RUN mkdir -p /data

CMD ["python", "bot.py"]
