FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    HF_HOME=/home/atlas/models HF_HUB_DISABLE_TELEMETRY=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 atlas \
    && install -d -o atlas -g atlas /home/atlas/models

COPY docker/requirements.txt /app/docker/requirements.txt
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch==2.16.0+cpu \
    && pip install --no-cache-dir -r docker/requirements.txt && pip check

COPY alembic.ini ./
COPY backend/ backend/
COPY frontend/ frontend/
COPY docker/smoke.py docker/
USER atlas
EXPOSE 8000
CMD ["sh", "-c", "alembic upgrade head && exec python -m uvicorn backend.api:app --host 0.0.0.0 --port 8000 --workers 1"]
