# DAQ Log Sync Cronjob

> For complete setup instructions, see [README.md](README.md).

## Quick Reference

### Current Configuration

- **Node**: `sdfcron001`
- **Schedule**: Every 5 minutes
- **Concurrency**: 2 parallel jobs

### Environment Variables

Cron runs in a minimal environment. These must be set in the crontab entry:

| Variable | Value | Description |
|----------|-------|-------------|
| `CONDA_EXE` | `/sdf/scratch/users/c/cwang31/miniforge3/bin/conda` | Path to conda executable |
| `SYNC_CONDA_ENV` | `pytorch-2.6` | Conda environment to activate |

### Cron Entry
```
*/5 * * * * CONDA_EXE=/sdf/scratch/users/c/cwang31/miniforge3/bin/conda SYNC_CONDA_ENV=pytorch-2.6 /sdf/data/lcls/ds/prj/prjdat21/results/appdata/scripts/run_daq_log_sync.sh --concurrency 2 >> /sdf/data/lcls/ds/prj/prjdat21/results/appdata/sync.log 2>&1
```

## Sync Logic

### Current Month
The script syncs the **current month** using the system date.

### Month Boundary (First 5 Days)
During the first 5 days of each month, also syncs the **previous month**:
```
Day 1-5 of December  → Sync December + November
Day 6-31 of December → Sync December only
```

### Year Transition
```
Day 1-5 of January 2026 → Sync January 2026 + December 2025
```

## Key Paths

| Resource | Location |
|----------|----------|
| Scripts | `appdata/scripts/` |
| Database | `appdata/daq_logs.db` |
| DAQ logs | `appdata/daq_logs/{hutch}/{month}/` |
| Sync log | `appdata/sync.log` |
| Per-hutch logs | `appdata/sync_logs/` |

## Hutches

tmo, mfx, cxi, rix, xcs, xpp

## Locking

Uses `/tmp/daq_log_sync.lock` to prevent concurrent runs.

---

## Managing the Cron Job

```bash
# View
ssh sdfcron001 "crontab -l"

# Remove (emergency stop)
ssh sdfcron001 "crontab -r"

# Re-add (with env vars)
ssh sdfcron001 'echo "*/5 * * * * CONDA_EXE=/sdf/scratch/users/c/cwang31/miniforge3/bin/conda SYNC_CONDA_ENV=pytorch-2.6 /sdf/data/lcls/ds/prj/prjdat21/results/appdata/scripts/run_daq_log_sync.sh --concurrency 2 >> /sdf/data/lcls/ds/prj/prjdat21/results/appdata/sync.log 2>&1" | crontab -'
```

## SSH Authentication

Cron runs without interactive credentials. Use SSH ControlPersist - see [README.md](README.md#2-set-up-ssh-controlpersist) for setup.

**Quick fix for "Cannot connect to psdev":**
```bash
ssh sdfcron001
ssh psdev    # authenticate
exit
```
