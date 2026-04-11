#!/usr/bin/env bash
#
# run_daq_log_sync.sh - Wrapper for cron to pull and ingest DAQ logs
#
# This script is designed to be run by cron every 5 minutes. It:
# 1. Determines the current year/month dynamically
# 2. Reads per-hutch YAML configs from configs/ directory
# 3. For each config, ingests from all configured sources (local + remote)
# 4. Handles month boundaries (first 5 days: also pull previous month)
#
# Usage:
#   ./run_daq_log_sync.sh [--concurrency N]
#
# Options:
#   --concurrency N   Max parallel jobs (default: 1 = sequential)
#
# Cron entry (every 5 minutes):
#   */5 * * * * /path/to/run_daq_log_sync.sh >> /path/to/sync.log 2>&1

set -euo pipefail
umask 027

# Default options
CONCURRENCY=1

# Parse arguments
while [[ $# -gt 0 ]]; do
    case "$1" in
        --concurrency)
            CONCURRENCY="$2"
            shift 2
            ;;
        *)
            echo "Unknown argument: $1" >&2
            exit 1
            ;;
    esac
done

# Configuration - source env.sh for paths (supports env.local overrides)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/env.sh"
PYTHON="$DAQ_LOGS_PYTHON"
DB_PATH="${DAQ_LOGS_DATA_DIR}/daq_logs.db"
LOG_DIR="${DAQ_LOGS_DATA_DIR}/sync_logs"
LOCK_FILE="/tmp/daq_log_sync.lock"
CONFIGS_DIR="${DAQ_LOGS_CONFIGS_DIR:-${DAQ_LOGS_PROJECT_DIR}/configs}"

# Logging helper
log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"
}

# Kerberos authentication (needed for rsync to psdev)
ensure_kerberos() {
    if klist -s 2>/dev/null; then
        log "Kerberos ticket valid"
        return 0
    fi

    if [[ -n "${KRB5_PASSWORD_FILE:-}" ]] && [[ -f "$KRB5_PASSWORD_FILE" ]]; then
        log "Initializing Kerberos from password file..."
        kinit "$KRB5_PRINCIPAL" < "$KRB5_PASSWORD_FILE"
        log "Kerberos ticket obtained for $KRB5_PRINCIPAL"
        return 0
    fi

    log "ERROR: No valid Kerberos ticket and no password file configured"
    return 1
}

# File locking to prevent concurrent runs
exec 200>"$LOCK_FILE"
if ! flock -n 200; then
    log "Another sync is running, exiting"
    exit 0
fi

ensure_kerberos || exit 1

# Dynamic date calculation (from system clock)
YEAR=$(date +%Y)
MONTH=$(date +%-m)
DAY=$(date +%-d)

log "Date: $YEAR-$(printf '%02d' $MONTH)-$(printf '%02d' $DAY)"

# Ingest a single hutch config for a given month
sync_hutch_config() {
    local config_file=$1
    local year=$2
    local month=$3
    local hutch_name
    hutch_name=$(basename "$config_file" .yaml)

    log "  Processing $hutch_name (year=$year, month=$month)..."
    if ! "$PYTHON" "$SCRIPT_DIR/ingest_hutch.py" \
        "$config_file" \
        --db "$DB_PATH" \
        --year "$year" \
        --month "$month" 2>&1; then
        log "  Warning: ingest failed for $hutch_name"
    fi
}

# Sync a specific month for all hutch configs
sync_month() {
    local year=$1
    local month=$2

    log "Syncing year=$year month=$month for all hutch configs"

    for config_file in "$CONFIGS_DIR"/*.yaml; do
        [[ -f "$config_file" ]] || continue
        sync_hutch_config "$config_file" "$year" "$month"
    done
}

# Sync a single hutch config (for concurrent mode)
sync_hutch_concurrent() {
    local config_file=$1
    local year=$2
    local month=$3
    local log_file=$4
    local hutch_name
    hutch_name=$(basename "$config_file" .yaml)

    {
        "$PYTHON" "$SCRIPT_DIR/ingest_hutch.py" \
            "$config_file" \
            --db "$DB_PATH" \
            --year "$year" \
            --month "$month" || true

        echo "[$(date '+%Y-%m-%d %H:%M:%S')] Completed $hutch_name/$year/$month"
    } >> "$log_file" 2>&1
}

# Main logic
log "========== Starting DAQ log sync =========="

if [[ "$CONCURRENCY" -eq 1 ]]; then
    # Sequential mode (default) - nice inline logging
    sync_month "$YEAR" "$MONTH"

    # Handle month boundary (first 5 days of month)
    if [ "$DAY" -le 5 ]; then
        if [ "$MONTH" -gt 1 ]; then
            PREV_MONTH=$((MONTH - 1))
            log "Month boundary: also syncing previous month ($PREV_MONTH)"
            sync_month "$YEAR" "$PREV_MONTH"
        else
            # January: pull December of previous year
            log "Month boundary: also syncing December of previous year"
            sync_month "$((YEAR - 1))" "12"
        fi
    fi
else
    # Concurrent mode - per-hutch log files
    # Build list of year/month pairs to sync
    SYNC_TARGETS=("$YEAR/$MONTH")
    if [ "$DAY" -le 5 ]; then
        if [ "$MONTH" -gt 1 ]; then
            SYNC_TARGETS+=("$YEAR/$((MONTH - 1))")
        else
            SYNC_TARGETS+=("$((YEAR - 1))/12")
        fi
    fi

    # Create log directory
    mkdir -p "$LOG_DIR"

    # Run with concurrency limit
    log "Syncing all hutch configs (concurrency=$CONCURRENCY)..."
    job_count=0
    for target in "${SYNC_TARGETS[@]}"; do
        year="${target%/*}"
        month="${target#*/}"
        for config_file in "$CONFIGS_DIR"/*.yaml; do
            [[ -f "$config_file" ]] || continue
            hutch_name=$(basename "$config_file" .yaml)
            sync_hutch_concurrent "$config_file" "$year" "$month" "${LOG_DIR}/${hutch_name}_${year}_${month}.log" &
            ((++job_count))

            # If at limit, wait for one job to finish
            if ((job_count >= CONCURRENCY)); then
                wait -n || true
                ((--job_count))
            fi
        done
    done
    wait  # wait for remaining jobs
    log "All syncs complete"
fi

log "========== Sync complete =========="
