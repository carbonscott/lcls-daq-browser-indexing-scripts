# DAQ Log Sync Cron Reference

> For full setup and troubleshooting, see [README.md](README.md).

## Current Configuration

- **Node:** `sdfcron001`
- **Schedule:** every 5 minutes
- **Concurrency:** `--concurrency 2` (two hutches in parallel)
- **Auth:** Kerberos ticket (renewed from `KRB5_PASSWORD_FILE`) + `sshpass`
  for psdev SSH, set via `scripts/env.local`.

## Cron Entry

```
*/5 * * * * /sdf/group/lcls/ds/dm/apps/dev/tools/daq-logs/scripts/run_daq_log_sync.sh --concurrency 2 >> /sdf/group/lcls/ds/dm/apps/dev/data/daq-logs/sync.log 2>&1
```

No conda or interpreter selection in the crontab — `run_daq_log_sync.sh`
sources `env.sh` (which sources `env.local` for deployment overrides) and
runs the project's uv-managed `$DAQ_LOGS_PYTHON`.

## Sync Logic

### Current Month

Every cycle syncs the **current month** using the system date.

### Month Boundary (First 5 Days)

During the first 5 days of each month, the previous month is also synced so
trailing uploads aren't missed:

```
Day 1–5 of any month   → sync current + previous month
Day 6+ of any month    → sync current month only
```

### Year Transition

```
Day 1–5 of January <YYYY>  → sync January <YYYY> + December <YYYY-1>
```

## Key Paths (deployed tree)

| Resource | Location |
|----------|----------|
| Scripts | `/sdf/group/lcls/ds/dm/apps/dev/tools/daq-logs/scripts/` |
| Configs | `/sdf/group/lcls/ds/dm/apps/dev/tools/daq-logs/configs/` |
| Database | `/sdf/group/lcls/ds/dm/apps/dev/data/daq-logs/daq_logs.db` |
| Sync log | `/sdf/group/lcls/ds/dm/apps/dev/data/daq-logs/sync.log` |
| Per-hutch logs | `/sdf/group/lcls/ds/dm/apps/dev/data/daq-logs/sync_logs/` |

The raw `*.log` files are not kept on disk — they flow through
`tempfile.mkdtemp()` in `ingest_hutch.py:collect_remote_files()` and are
discarded after ingestion. The DB is the only persistent record.

## Hutches

`tmo`, `mfx`, `cxi`, `rix`, `xcs`, `xpp` — one YAML config per hutch under
`configs/`, each pointing at `psdev:~<hutch>opr/<year>/<month>/`.

## Locking

`run_daq_log_sync.sh` uses `flock -n` on `/tmp/daq_log_sync.lock` to prevent
overlap if a previous cycle is still running when the next cron fires.

## Managing the Cron Job

Prefer the wrapper over editing crontab by hand:

```bash
# Show status + recent sync log lines
./scripts/sync-cron.sh status

# Install / reinstall the cron entry on sdfcron001
./scripts/sync-cron.sh enable

# Remove it (emergency stop)
./scripts/sync-cron.sh disable

# Dry-run one cycle without cron
./scripts/sync-cron.sh test --concurrency 2
```

If you need to edit the crontab directly:

```bash
ssh sdfcron001 "crontab -l"
ssh sdfcron001 "crontab -e"    # or:
ssh sdfcron001 'echo "*/5 * * * * /sdf/group/lcls/ds/dm/apps/dev/tools/daq-logs/scripts/run_daq_log_sync.sh --concurrency 2 >> /sdf/group/lcls/ds/dm/apps/dev/data/daq-logs/sync.log 2>&1" | crontab -'
```

## SSH / Kerberos Authentication

Cron has no terminal, so both auth factors must be automatable.

**Kerberos** — `run_daq_log_sync.sh:ensure_kerberos()` checks `klist -s`
and, if no ticket is present, runs `kinit "$KRB5_PRINCIPAL" < "$KRB5_PASSWORD_FILE"`.
Both vars come from `scripts/env.local`.

**SSH password** — `ingest_hutch.py:collect_remote_files()` prepends
`sshpass -f "$PSDEV_PASSWORD_FILE"` to the rsync command when the password
file exists.

Both password files live outside the git tree, are mode 600, and are
referenced from `env.local`:

```bash
export KRB5_PASSWORD_FILE=/sdf/group/lcls/ds/dm/apps/dev/env/kerberos.dat
export KRB5_PRINCIPAL=<user>@SLAC.STANFORD.EDU
export PSDEV_PASSWORD_FILE=/sdf/group/lcls/ds/dm/apps/dev/env/ps.dat
```

**Quick diagnosis if a sync starts failing with auth errors:**

```bash
# Kerberos ticket valid?
klist -s && echo "ticket OK" || kinit "$KRB5_PRINCIPAL" < "$KRB5_PASSWORD_FILE"

# sshpass + ssh to psdev works?
sshpass -f "$PSDEV_PASSWORD_FILE" ssh psdev 'echo ok'
```

If either password file has been rotated or moved, update `env.local` —
the scripts pick it up automatically on the next cycle.
