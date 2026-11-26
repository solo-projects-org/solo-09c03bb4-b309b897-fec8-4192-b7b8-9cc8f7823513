FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATUM_DB=/data/datum.db \
    DATUM_PARALLELISM=1 \
    DATUM_MP_START_METHOD=forkserver

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY docker-entrypoint.sh ./
RUN chmod +x docker-entrypoint.sh && mkdir -p /data

EXPOSE 8000
ENTRYPOINT ["./docker-entrypoint.sh"]
