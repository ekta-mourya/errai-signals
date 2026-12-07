# Errai Signals for an air-gapped cluster.
# Build where the internet is reachable, then move the image:
#   docker build -t errai-signals .  &&  docker save errai-signals | gzip > errai-signals.tar.gz
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY errai_signals ./errai_signals
COPY benchmarks ./benchmarks
USER 10001
ENTRYPOINT ["python", "-m", "errai_signals"]
# Logs in /data (read-only), results in /out:
#   docker run --rm -v $PWD/logs:/data:ro -v $PWD/out:/out errai-signals ingest /data/drive.blf --out /out/parquet
