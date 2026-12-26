FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS dependencies

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app

# Keep dependency installation separate from frequently changing application code.
COPY docker/requirements.txt /app/docker/requirements.txt
COPY docker/constraints.txt /app/docker/constraints.txt
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu \
    -c docker/constraints.txt torch==2.16.0+cpu \
    && pip install --no-cache-dir -r docker/requirements.txt -c docker/constraints.txt \
    && pip check

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS runtime

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    HF_HOME=/home/atlas/models HF_HUB_DISABLE_TELEMETRY=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    git=1:2.39.5-0+deb12u3 ca-certificates=20250419~deb12u2 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 atlas \
    && install -d -o atlas -g atlas /home/atlas/models

COPY --from=dependencies /usr/local /usr/local
COPY alembic.ini ./
COPY backend/ backend/
COPY frontend/ frontend/
COPY docker/smoke.py docker/
COPY docker/entrypoint.sh docker/entrypoint.sh

USER atlas
EXPOSE 8000
ENTRYPOINT ["sh", "/app/docker/entrypoint.sh"]
CMD ["sh", "-c", "alembic upgrade head && exec python -m uvicorn backend.api:app --host 0.0.0.0 --port 8000 --workers 1"]
