# Alternative to systemd: run with Docker (see docker-compose.yml).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .
# Run as an unprivileged user; data/ is a mounted volume.
RUN useradd --create-home --uid 1000 engine && mkdir -p data && chown -R engine /app
USER engine

CMD ["python", "src/engine.py"]
