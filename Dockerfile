# kido serve: Kido as an HTTP service for a trusted backend (Bankai).
# Configure with environment variables: KIDO_SERVICE_TOKEN, KIDO_PROVIDER, KIDO_MODEL, KIDO_API_KEY
# (and KIDO_ENDPOINT for providers other than openrouter/openai). The port comes from PORT (Railway sets it).
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY kido ./kido
RUN pip install --no-cache-dir '.[server]'

RUN useradd --create-home --uid 10001 kido && mkdir -p /var/lib/kido/tmp && chown -R kido /var/lib/kido
USER kido
ENV KIDO_STATE_DIR=/var/lib/kido \
    TMPDIR=/var/lib/kido/tmp \
    KIDO_HOST=0.0.0.0 \
    PYTHONUNBUFFERED=1

EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.getenv(\"PORT\",\"8765\")}/v1/health', timeout=4)"
CMD ["kido", "serve"]
