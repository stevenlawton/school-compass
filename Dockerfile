FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl gnupg \
    && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && npm install -g @anthropic-ai/claude-code \
    && apt-get purge -y curl gnupg && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 1000 compass \
    && mkdir -p /data /creds && chown compass:compass /data

WORKDIR /app
COPY school_compass ./school_compass

USER compass
ENV DATA_DIR=/data \
    CREDENTIALS_PATH=/creds/.credentials.json \
    PYTHONUNBUFFERED=1

CMD ["python", "-m", "school_compass"]
