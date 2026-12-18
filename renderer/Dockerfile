FROM python:3.12-slim

ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && pip install --no-cache-dir playwright==1.65.3 \
    && playwright install --with-deps --only-shell chromium \
    && rm -rf /var/lib/apt/lists/* /root/.cache

RUN useradd --uid 10001 --no-create-home --home-dir /tmp --shell /usr/sbin/nologin renderer

WORKDIR /app
COPY __init__.py policy.py worker.py server.py ./renderer/

USER renderer
ENV HOME=/tmp \
    XDG_CACHE_HOME=/tmp/.cache \
    XDG_CONFIG_HOME=/tmp/.config

CMD ["python", "-m", "renderer.server"]
