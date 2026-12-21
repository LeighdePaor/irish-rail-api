FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000 \
    IRISH_RAIL_GTFS_DB_PATH=/tmp/gtfs_irish_rail.sqlite \
    IRISH_RAIL_GTFS_AUTO_SEED=true

WORKDIR /app

RUN useradd --create-home --shell /usr/sbin/nologin appuser

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/
COPY asgi.py startup.sh ./
RUN chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

CMD ["gunicorn", "-w", "1", "-k", "uvicorn.workers.UvicornWorker", "--bind=0.0.0.0:8000", "--timeout", "120", "asgi:app"]
