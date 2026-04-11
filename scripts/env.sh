# DAQ Log Sync environment setup
# Source this file before running sync scripts:
#   source <scripts-dir>/env.sh

# Auto-detect scripts directory from this script's location
export DAQ_LOGS_APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Project root (parent of scripts/) where pyproject.toml lives
export DAQ_LOGS_PROJECT_DIR="$(dirname "$DAQ_LOGS_APP_DIR")"

# Default data directory (same as project root — matches dev layout)
export DAQ_LOGS_DATA_DIR="$DAQ_LOGS_PROJECT_DIR"

# Hutch configs directory
export DAQ_LOGS_CONFIGS_DIR="${DAQ_LOGS_PROJECT_DIR}/configs"

# Shared uv
export PATH="/sdf/group/lcls/ds/dm/apps/dev/bin:$PATH"
export UV_PYTHON_INSTALL_DIR="/sdf/group/lcls/ds/dm/apps/dev/python"
export UV_CACHE_DIR="${UV_CACHE_DIR:-/tmp/uv-cache-$USER}"

# Kerberos authentication (override in env.local for deployments)
export KRB5_PASSWORD_FILE="${KRB5_PASSWORD_FILE:-}"
export KRB5_PRINCIPAL="${KRB5_PRINCIPAL:-cwang31@SLAC.STANFORD.EDU}"

# psdev SSH password file for sshpass (override in env.local for deployments)
export PSDEV_PASSWORD_FILE="${PSDEV_PASSWORD_FILE:-}"

# Source local overrides if present (e.g., DAQ_LOGS_DATA_DIR for deployments)
if [[ -f "$DAQ_LOGS_APP_DIR/env.local" ]]; then
    source "$DAQ_LOGS_APP_DIR/env.local"
fi

# Python from the project venv
export DAQ_LOGS_PYTHON="$DAQ_LOGS_PROJECT_DIR/.venv/bin/python3"

# Cron configuration (optional - uncomment to override defaults)
# export CRON_NODE=sdfcron001           # Node where cron runs
# export CRON_SCHEDULE="*/5 * * * *"    # Schedule: every 5 minutes
# export SYNC_CONCURRENCY=2             # Parallel sync jobs
# export CRON_LOG="$DAQ_LOGS_DATA_DIR/sync.log"

# Convenience wrapper
daq_logs_run() {
    uv run --frozen --project "$DAQ_LOGS_PROJECT_DIR" "$@"
}
