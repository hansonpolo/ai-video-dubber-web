FROM python:3.10-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DUBBER_HOST=0.0.0.0 \
    DUBBER_PORT=8000 \
    DUBBER_DATA_DIR=/data

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
       ffmpeg fonts-noto-cjk fontconfig \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md LICENSE config.yaml config.example.yaml ./
COPY examples ./examples
COPY dubber ./dubber
RUN pip install --upgrade pip && pip install -e ".[edge]" \
    && useradd --create-home --uid 10001 dubber \
    && mkdir -p /data && chown -R dubber:dubber /data /app

USER dubber
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)" || exit 1

CMD ["python", "-m", "dubber"]
