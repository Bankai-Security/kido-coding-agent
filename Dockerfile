# kido serve: Kido as an HTTP service for a trusted backend.
# Run with KIDO_SERVICE_TOKEN, KIDO_PROVIDER, KIDO_ENDPOINT, KIDO_MODEL and KIDO_API_KEY set.
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY kido ./kido
RUN pip install --no-cache-dir '.[server]'

RUN useradd --create-home --uid 10001 kido && mkdir -p /var/lib/kido && chown kido /var/lib/kido
USER kido
ENV KIDO_STATE_DIR=/var/lib/kido \
    TMPDIR=/var/lib/kido/tmp \
    PYTHONUNBUFFERED=1
RUN mkdir -p /var/lib/kido/tmp

EXPOSE 8765
CMD ["kido", "serve", "--host", "0.0.0.0", "--port", "8765"]
