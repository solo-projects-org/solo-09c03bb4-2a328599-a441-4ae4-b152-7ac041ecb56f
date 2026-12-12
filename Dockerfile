FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    RLE_DATA_DIR=/data \
    RLE_PORT=8080

WORKDIR /srv
COPY app/ /srv/app/

RUN mkdir -p /data && useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /data /srv
USER appuser

EXPOSE 8080
CMD ["python", "-m", "rleservice"]
