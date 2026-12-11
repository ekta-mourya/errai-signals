# Running on an internal cloud

Errai Signals is a Python package with no network calls. The only optional network use is to a language-model
server you choose, normally on the same cluster (`--llm-url`).

## What a deployment needs

| Need | Choice |
|---|---|
| Compute | CPU only. One worker per core ingests one file at a time; memory about 0.5 GB per worker for the logs tested |
| Storage | Raw logs stay where they are, mounted read-only. Parquet is about 8x smaller than text logs |
| Install, no internet | `deploy/make_offline_bundle.sh 3.12` outside, copy the `.tar.gz`, then `deploy/install_offline.sh` inside (below) |
| Container | `Dockerfile` in this repository: build outside, `docker save`, load inside. Runs as a non-root user |
| Access | The tool reads files it is given. It has no login, no network service and no database; use the cluster's own access control on the log volumes |
| Audit | Every result is a file (`findings.json`, `brief.md`, `timeline.svg`, `*.quality.json`) with the parameters used |

## Install with no network

```bash
# where the internet is reachable (Linux x86_64 by default; `aarch64` as a second argument for ARM)
deploy/make_offline_bundle.sh 3.12            # -> errai-signals-<version>-py3.12-linux_x86_64.tar.gz, about 100 MB

# on the air-gapped machine (needs Python 3.12, nothing else)
tar xzf errai-signals-<version>-py3.12-linux_x86_64.tar.gz && cd errai-signals-<version>-py3.12-linux_x86_64
deploy/install_offline.sh                     # checks SHA256SUMS, installs from ./wheels only, runs the tests
```

The bundle holds the source, the tests, one prebuilt wheel per dependency (no compiler on site), the exact
versions it resolved (`requirements.lock`) and a SHA-256 for every file. The install counts as done only if
the whole test suite passes on the target machine.

**Tested on 10 Dec 2026:** bundles for Python 3.11, 3.12 and 3.13 were unpacked into fresh directories and
installed inside a Linux network namespace with only the loopback interface (a direct connection to an IP
address fails with "Network is unreachable"); all 48 tests passed on each. Changing one source file after the
bundle was made stops the install at the checksum step with exit code 1.

## Pattern for a batch of logs

A batch never stops at one bad file: each file that cannot be read is listed with its reason, the others
are read, and the command exits with code 1. Files with the same name in different folders (CANedge writes
`00000001.MF4` in every session folder) get distinct output names; nothing is overwritten.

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
