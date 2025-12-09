# DAQ Log Sync System

Automated system for pulling DAQ log files from operator home directories on `psdev` and ingesting them into a SQLite database.

## Overview

The sync system:
1. Pulls DAQ log files from `psdev` via rsync
2. Ingests them into a SQLite database for querying
3. Runs every 5 minutes via cron on `sdfcron001`

## Directory Structure

```
appdata/
├── scripts/
│   ├── run_daq_log_sync.sh    # Main wrapper script (run this)
│   ├── pull_daq_logs.sh       # Downloads logs via rsync
│   ├── ingest_daq_logs.py     # Ingests logs into SQLite
│   ├── README.md              # This file
│   └── SYNC_IN_CRON.md        # Cron-specific documentation
├── daq_logs/                  # Downloaded log files
│   ├── tmo/
│   ├── mfx/
│   └── ...
├── sync_logs/                 # Per-hutch sync logs (concurrent mode)
├── sync.log                   # Main sync log
└── daq_logs.db               # SQLite database
```

## Prerequisites

### 1. Conda Environment

The sync script requires a conda environment with Python and dependencies.

```bash
# Ensure conda is initialized
conda init bash
source ~/.bashrc

# Verify CONDA_EXE is set
echo $CONDA_EXE
```

The script uses `CONDA_EXE` environment variable (set by `conda init`).

**Override conda environment:**
```bash
export SYNC_CONDA_ENV=my-custom-env
```

Default environment: `pytorch-2.6`

### 2. SSH Access to psdev

You need SSH access to `psdev` to pull logs from operator home directories.

Test connectivity:
```bash
ssh psdev "echo ok"
```

## Running Manually

### Sequential Mode (default)
```bash
./scripts/run_daq_log_sync.sh
```

### Concurrent Mode
```bash
# 2 parallel jobs
./scripts/run_daq_log_sync.sh --concurrency 2

# 6 parallel jobs (one per hutch)
./scripts/run_daq_log_sync.sh --concurrency 6
```

In concurrent mode, each hutch/month logs to `sync_logs/{hutch}_{year}_{month}.log`.

### Check Results
```bash
# Main log
tail -100 sync.log

# Per-hutch logs (concurrent mode)
ls -la sync_logs/
cat sync_logs/tmo_2025_12.log
```

## Cron Setup on sdfcron001

### 1. SSH to the Cron Node
```bash
ssh sdfcron001
```

### 2. Set Up SSH ControlPersist

Since cron runs without interactive credentials, use SSH ControlMaster to maintain a persistent connection.

Create `~/.ssh/sockets/` directory:
```bash
mkdir -p ~/.ssh/sockets && chmod 700 ~/.ssh/sockets
```

Add to `~/.ssh/config`:
```
Host psdev
    ControlMaster auto
    ControlPath ~/.ssh/sockets/%r@%h-%p
    ControlPersist 8760h
```

Establish the master connection (authenticate once):
```bash
ssh psdev    # enter password
exit
```

The connection persists for ~1 year. Re-establish after:
- Server reboots
- Network interruptions
- ControlPersist expiry

Check if connection is alive:
```bash
ssh -O check psdev
```

### 3. Add the Cron Job
```bash
# View current crontab
crontab -l

# Add cron job (every 5 minutes, with concurrency)
crontab -e
```

Add this line:
```
*/5 * * * * /sdf/data/lcls/ds/prj/prjdat21/results/appdata/scripts/run_daq_log_sync.sh --concurrency 6 >> /sdf/data/lcls/ds/prj/prjdat21/results/appdata/sync.log 2>&1
```

### 4. Managing the Cron Job

```bash
# View
crontab -l

# Remove (emergency stop)
crontab -r

# Re-add
echo '*/5 * * * * /sdf/data/lcls/ds/prj/prjdat21/results/appdata/scripts/run_daq_log_sync.sh --concurrency 6 >> /sdf/data/lcls/ds/prj/prjdat21/results/appdata/sync.log 2>&1' | crontab -
```

## Troubleshooting

### "CONDA_EXE not set"
Run `conda init bash` and restart your shell, or source your `.bashrc`.

### "Cannot connect to psdev"
The SSH master connection may have expired. Re-establish it:
```bash
ssh sdfcron001
ssh psdev    # authenticate
exit
```

### Script exits immediately with concurrency > 1
Check that the script completed successfully:
```bash
tail sync.log
```

### Check sync status
```bash
# Recent activity
tail -100 sync.log

# Errors
grep -i "error\|fail\|warning" sync.log | tail -20
```

## Hutches

The system syncs logs from these LCLS hutches:
- tmo, mfx, cxi, rix, xcs, xpp

Logs are pulled from operator home directories on psdev:
- `~tmoopr/2025/12/`
- `~mfxopr/2025/12/`
- etc.

## Log Rotation

The sync.log file grows over time. To rotate:

```bash
cd /sdf/data/lcls/ds/prj/prjdat21/results/appdata
mv sync.log sync.log.$(date +%Y%m%d)
gzip sync.log.$(date +%Y%m%d)

# Remove old archives (keep last 3 months)
find . -name "sync.log.*.gz" -mtime +90 -delete
```
