#!/usr/bin/env bash
#
# run_daq_log_sync.sh - Wrapper for cron to pull and ingest DAQ logs
#
# This script is designed to be run by cron every 5 minutes. It:
# 1. Determines the current year/month dynamically
# 2. Pulls logs from all hutches for the current month
# 3. Ingests pulled logs into the SQLite database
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
OUTPUT_BASE="${DAQ_LOGS_DATA_DIR}/daq_logs"
DB_PATH="${DAQ_LOGS_DATA_DIR}/daq_logs.db"
LOG_DIR="${DAQ_LOGS_DATA_DIR}/sync_logs"
LOCK_FILE="/tmp/daq_log_sync.lock"
HUTCHES=("tmo" "mfx" "cxi" "rix" "xcs" "xpp")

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

# Function to sync a specific month for all hutches
sync_month() {
    local year=$1
    local month=$2

    log "Syncing year=$year month=$month for all hutches"

    for hutch in "${HUTCHES[@]}"; do
        output_dir="${OUTPUT_BASE}/${hutch}/${month}"

        # Pull logs (creates output_dir if needed)
        log "  Pulling $hutch/$month..."
        if ! "$SCRIPT_DIR/pull_daq_logs.sh" \
            --hutch "$hutch" \
            --month "$month" \
            --year "$year" \
            --output "$output_dir" 2>&1; then
            log "  Warning: pull failed for $hutch/$month"
            continue
        fi

        # Ingest if files exist
        if compgen -G "${output_dir}/*.log" > /dev/null 2>&1; then
            log "  Ingesting $hutch/$month..."
            if ! "$PYTHON" "$SCRIPT_DIR/ingest_daq_logs.py" \
                "${output_dir}"/*.log \
                --db "$DB_PATH" 2>&1; then
                log "  Warning: ingest failed for $hutch/$month"
            fi
        else
            log "  No log files found for $hutch/$month"
        fi
    done
}

# Sync a single hutch/month: pull then ingest (for pipeline mode)
sync_hutch() {
    local hutch=$1
    local year=$2
    local month=$3
    local log_file=$4
    local output_dir="${OUTPUT_BASE}/${hutch}/${month}"

    {
        # Pull
        "$SCRIPT_DIR/pull_daq_logs.sh" \
            --hutch "$hutch" \
            --month "$month" \
            --year "$year" \
            --output "$output_dir" || true

        # Ingest (if files exist)
        if compgen -G "${output_dir}/*.log" > /dev/null 2>&1; then
            "$PYTHON" "$SCRIPT_DIR/ingest_daq_logs.py" \
                "${output_dir}"/*.log \
                --db "$DB_PATH" || true
        fi

        echo "[$(date '+%Y-%m-%d %H:%M:%S')] Completed $hutch/$year/$month"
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
    log "Syncing all hutches (concurrency=$CONCURRENCY)..."
    job_count=0
    for target in "${SYNC_TARGETS[@]}"; do
        year="${target%/*}"
        month="${target#*/}"
        for hutch in "${HUTCHES[@]}"; do
            sync_hutch "$hutch" "$year" "$month" "${LOG_DIR}/${hutch}_${year}_${month}.log" &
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
