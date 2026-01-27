# DAQ Log Sync environment setup
# Source this file before running sync scripts:
#   source <scripts-dir>/env.sh

# Auto-detect scripts directory from this script's location
export DAQ_LOGS_APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Default data directory (parent of scripts/ — matches dev layout)
export DAQ_LOGS_DATA_DIR="$(dirname "$DAQ_LOGS_APP_DIR")"

# Source local overrides if present (e.g., DAQ_LOGS_DATA_DIR for deployments)
if [[ -f "$DAQ_LOGS_APP_DIR/env.local" ]]; then
    source "$DAQ_LOGS_APP_DIR/env.local"
fi

# Conda configuration (required for cron)
export CONDA_EXE="${CONDA_EXE:-/sdf/scratch/users/c/cwang31/miniforge3/bin/conda}"
export SYNC_CONDA_ENV="${SYNC_CONDA_ENV:-pytorch-2.6}"

# Cron configuration (optional - uncomment to override defaults)
# export CRON_NODE=sdfcron001           # Node where cron runs
# export CRON_SCHEDULE="*/5 * * * *"    # Schedule: every 5 minutes
# export SYNC_CONCURRENCY=2             # Parallel sync jobs
# export CRON_LOG="$DAQ_LOGS_DATA_DIR/sync.log"
