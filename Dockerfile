FROM python:3.11-slim

WORKDIR /app

# Installation des dépendances système nécessaires pour curl_cffi et SQLite
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Droits d'écriture pour l'utilisateur 1000 (requis par Hugging Face Spaces)
RUN useradd -m -u 1000 user && chown -R user:user /app
USER user

# Port 7860 par défaut pour Hugging Face Spaces (ou PORT d'environnement)
ENV PYTHONUNBUFFERED=1
ENV PORT=7860
ENV ENABLE_OLLAMA=false
ENV OLLAMA_REQUIRED=false
ENV POLL_INTERVAL_SEC=15
ENV MIN_ODDS=1.35
ENV MAX_PREDICTIONS_PER_MATCH=1
EXPOSE 7860

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT:-7860}/healthz" || exit 1

CMD ["python", "run_all.py"]
