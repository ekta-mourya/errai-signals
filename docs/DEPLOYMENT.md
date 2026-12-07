# Running on an internal cloud

Errai Signals is a Python package with no network calls. The only optional network use is to a language-model
server you choose, normally on the same cluster (`--llm-url`).

## What a deployment needs

| Need | Choice |
|---|---|
| Compute | CPU only. One worker per core ingests one file at a time; memory about 0.5 GB per worker for the logs tested |
| Storage | Raw logs stay where they are, mounted read-only. Parquet is about 8x smaller than text logs |
| Install, no internet | `pip download -r requirements.txt -d wheels/` outside, copy `wheels/`, then `pip install --no-index --find-links wheels -r requirements.txt` |
| Container | `Dockerfile` in this repository: build outside, `docker save`, load inside. Runs as a non-root user |
| Access | The tool reads files it is given. It has no login, no network service and no database; use the cluster's own access control on the log volumes |
| Audit | Every result is a file (`findings.json`, `brief.md`, `timeline.svg`, `*.quality.json`) with the parameters used |

## Pattern for a batch of logs

```bash
docker run --rm -v /logs/run42:/data:ro -v /results/run42:/out errai-signals \
    ingest /data/failing.blf /data/healthy.blf /data/ecu.dlt --out /out/parquet --workers 8
docker run --rm -v /results/run42:/out -v /dbc:/dbc:ro errai-signals \
    rca --failing /out/parquet/failing.parquet --healthy /out/parquet/healthy.parquet \
        --t0 1700000402.0 --dbc /dbc/vehicle.dbc --out /out/rca
```

This maps to a Kubernetes `Job` or a CI step without change.

## Not decided yet, and needs the customer

- Where logs live (shared drive, object store, test-bench export) and how a new log is announced.
- Which identity system gates the results.
- Whether a language model is allowed on the cluster, and which one.
- Data-classification rules for vehicle logs and for the briefs derived from them.
