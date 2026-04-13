# DAQ Log Sync System

Automated pipeline that rsyncs DAQ log files from operator home directories on
`psdev` and ingests them into a SQLite database for querying by the
`@daq-logs` skill.

## Overview

Every 5 minutes on `sdfcron001`, `run_daq_log_sync.sh` iterates over the
per-hutch YAML configs in `configs/` and, for each configured source, invokes
`ingest_hutch.py`. That script:

1. Reads the set of already-ingested filenames for the hutch from the DB and
   passes them to rsync as an `--exclude-from` list.
2. Rsyncs the remaining `*.log` files from the source into a `tempfile.mkdtemp()`
   staging directory.
3. Ingests each file into `daq_logs.db` — parsing headers, detecting errors,
   and capturing `context_before`/`context_after` lines for each error.
4. Stores a canonical provenance path of the form
   `psdev:~<hutch>opr/<year>/<month>/<filename>` in the DB's `file_path`
   column (not the ephemeral temp path).
5. Deletes the temp directory.

There is **no persistent on-disk mirror** of the raw log files — everything
needed for querying lives in the database. This is deliberate: it keeps disk
usage bounded and sidesteps coherence issues between the mirror and the DB.

## Directory Structure

```
<deployment-root>/
├── scripts/
│   ├── run_daq_log_sync.sh    # Cron entry point (drives all hutches)
│   ├── ingest_hutch.py        # Config-driven multi-source ingestion
│   ├── ingest_daq_logs.py     # Low-level ingestion library + ad-hoc CLI
│   ├── sync-cron.sh           # Install / manage the cron entry
│   ├── env.sh                 # Environment setup (sources env.local)
│   ├── README.md              # This file
│   └── SYNC_IN_CRON.md        # Cron-specific operational reference
├── configs/
│   ├── tmo.yaml               # One YAML per hutch, defines sources
│   ├── mfx.yaml
│   └── ...                    # cxi, rix, xcs, xpp
├── daq_logs.db                # SQLite database (queried by @daq-logs)
├── sync.log                   # Main cron output log
└── sync_logs/                 # Per-hutch/month logs (concurrent mode)
    ├── tmo_2026_04.log
    └── ...
```

## Per-Hutch Config Format

Each `configs/<hutch>.yaml` declares one or more sources to pull from:

```yaml
hutch: mfx
sources:
  - name: psdev
    type: remote
    host: psdev
    path: "~mfxopr/{year}/{month}/"
```

The `{year}` and `{month}` placeholders are filled in at runtime. `type: local`
is also supported (reads `*.log` from a local directory) but is not used by
any current config.

## Prerequisites

### 1. uv-managed Python environment

Python and dependencies are managed by [uv](https://docs.astral.sh/uv/). The
project venv is pre-built by the maintainer and shared read-only by all users.

`env.sh` sets the relevant environment variables:

- `DAQ_LOGS_APP_DIR` / `DAQ_LOGS_PROJECT_DIR` / `DAQ_LOGS_DATA_DIR` — auto-detected
  from the script location, overridable via `env.local`.
- `UV_PYTHON_INSTALL_DIR` — points to the shared Python install so all users see
  the same interpreter.
- `UV_CACHE_DIR` — defaults to a per-user `/tmp/uv-cache-$USER` so users don't
  collide on cache locks.
- `DAQ_LOGS_PYTHON` — path to the project venv's `python3`.

For deployment-specific overrides, create `scripts/env.local` (gitignored):

```bash
export DAQ_LOGS_DATA_DIR=/path/to/data
export KRB5_PASSWORD_FILE=/path/to/kerberos.dat
export KRB5_PRINCIPAL=youruser@SLAC.STANFORD.EDU
export PSDEV_PASSWORD_FILE=/path/to/psdev-ssh.dat
```

### 2. Kerberos + `sshpass` for psdev access

Cron runs without an interactive terminal, so rsync to `psdev` authenticates
via Kerberos (for AFS/Kerberized NFS) and `sshpass` (for the SSH password).

`run_daq_log_sync.sh:ensure_kerberos()` calls `klist -s` at the top of every
run and, if no valid ticket is present, runs `kinit "$KRB5_PRINCIPAL" < "$KRB5_PASSWORD_FILE"`
to renew from the password file. If neither a ticket nor a password file is
available, the sync aborts immediately.

`ingest_hutch.py:collect_remote_files()` prepends `sshpass -f "$PSDEV_PASSWORD_FILE"`
to the rsync command when the password file exists.

Both password files must be mode `600` and readable only by the cron user.

## Running Manually

```bash
# Source the environment
source scripts/env.sh

# Run one cycle, sequential (default)
./scripts/run_daq_log_sync.sh

# Run one cycle with parallel hutches (matches production cron)
./scripts/run_daq_log_sync.sh --concurrency 2
```

In concurrent mode, each hutch/month writes to `sync_logs/{hutch}_{year}_{month}.log`
instead of stdout.

To ingest a single hutch against a scratch DB without touching production:

```bash
"$DAQ_LOGS_PYTHON" scripts/ingest_hutch.py configs/tmo.yaml \
    --db /tmp/test.db --year 2026 --month 4
```

## Cron Setup

See [SYNC_IN_CRON.md](SYNC_IN_CRON.md) for the current cron entry and install
procedure via `scripts/sync-cron.sh enable` / `disable` / `status`.

Quick status check:

```bash
./scripts/sync-cron.sh status
```

## Checking Results

```bash
# Main log (sequential mode + cron wrapper output)
tail -100 "$DAQ_LOGS_DATA_DIR/sync.log"

# Per-hutch logs (concurrent mode)
ls -la "$DAQ_LOGS_DATA_DIR/sync_logs/"
tail -100 "$DAQ_LOGS_DATA_DIR/sync_logs/tmo_2026_04.log"

# DB-side sanity check
sqlite3 "file://$DAQ_LOGS_DATA_DIR/daq_logs.db?immutable=1" \
    "SELECT hutch, COUNT(*) FROM log_files GROUP BY hutch;"
```

## Troubleshooting

### "No valid Kerberos ticket and no password file configured"

Set `KRB5_PASSWORD_FILE` and `KRB5_PRINCIPAL` in `scripts/env.local`, or run
`kinit` manually once to seed a ticket before a manual run.

### "rsync failed ... exit 23" / "some files were not transferred"

Usually means a subset of files on the remote weren't readable (permission
errors). The sync still ingests whatever did arrive. If all files are failing,
check:

```bash
# sshpass + ssh to psdev works?
sshpass -f "$PSDEV_PASSWORD_FILE" ssh psdev 'echo ok'

# Kerberos ticket is valid?
klist -s && echo "ticket OK" || echo "no ticket"
```

### "rsync timed out"

`collect_remote_files()` uses a 300-second rsync timeout. If a single hutch
directory has so many new files that rsync can't finish in 5 minutes, increase
the timeout in `ingest_hutch.py` or run a backfill sync manually with
`--concurrency 1` to finish in one shot.

### Ingestion succeeded but errors look wrong

Check `log_errors.context_before` / `context_after` for the offending row.
Since the raw log files are discarded after ingest, these inline context
fields are the only record of surrounding lines — they cannot be re-derived.

## Log Rotation

### `sync.log`

Grows ~a few MB per week. Rotate roughly quarterly:

```bash
cd "$DAQ_LOGS_DATA_DIR"
mv sync.log sync.log.$(date +%Y%m%d)
gzip sync.log.$(date +%Y%m%d)
find . -maxdepth 1 -name "sync.log.*.gz" -mtime +90 -delete
```

### `sync_logs/*.log`

Per-hutch/month files accumulate forever without rotation. Archive files
older than the current month:

```bash
cd "$DAQ_LOGS_DATA_DIR/sync_logs/"
mkdir -p archive/
for f in *_2025_*.log *_2026_0[1-3].log; do
    [[ -f "$f" ]] && gzip -c "$f" > "archive/${f}.gz" && rm "$f"
done
```

## Hutches

Six LCLS hutches are synced: `tmo`, `mfx`, `cxi`, `rix`, `xcs`, `xpp`. Each
pulls from its corresponding operator home on psdev: `~<hutch>opr/<year>/<month>/`.
