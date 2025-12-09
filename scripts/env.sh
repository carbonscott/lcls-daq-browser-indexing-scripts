# DAQ Log Sync environment setup
# Source this file before running sync scripts:
#   source /sdf/data/lcls/ds/prj/prjdat21/results/appdata/scripts/env.sh

# App directory
export DAQ_SYNC_APP_DIR=/sdf/data/lcls/ds/prj/prjdat21/results/appdata

# Conda configuration (required for cron)
export CONDA_EXE="${CONDA_EXE:-/sdf/scratch/users/c/cwang31/miniforge3/bin/conda}"
export SYNC_CONDA_ENV="${SYNC_CONDA_ENV:-pytorch-2.6}"

# Cron configuration (optional - uncomment to override defaults)
# export CRON_NODE=sdfcron001           # Node where cron runs
# export CRON_SCHEDULE="*/5 * * * *"    # Schedule: every 5 minutes
# export SYNC_CONCURRENCY=2             # Parallel sync jobs
# export CRON_LOG="$DAQ_SYNC_APP_DIR/sync.log"
