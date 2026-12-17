FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright PYTHONPATH=/opt/collector
WORKDIR /opt/collector
COPY backend/app/plugin/module_selection/deploy/requirements.txt /tmp/collector-requirements.txt
RUN pip install --no-cache-dir -r /tmp/collector-requirements.txt \
    && python -m playwright install --with-deps chromium \
    && apt-get update && apt-get install -y --no-install-recommends xvfb xauth x11vnc redis-server \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home collector \
    && mkdir -p /data/batches /data/private /backup \
    && chown -R collector:collector /data /backup
COPY backend/app/plugin/module_selection/__init__.py /opt/collector/module_selection/__init__.py
COPY backend/app/plugin/module_selection/collection /opt/collector/module_selection/collection
COPY backend/app/plugin/infra/__init__.py /opt/collector/app/plugin/infra/__init__.py
COPY backend/app/plugin/infra/crawler /opt/collector/app/plugin/infra/crawler
USER collector
CMD ["xvfb-run", "-a", "-s", "-screen 0 1280x720x24 -nolisten tcp", "python", "-m", "module_selection.collection.worker"]
