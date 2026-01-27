#!/bin/bash
#
# sync-cron.sh - Manage DAQ log sync cron job
#
# Usage:
#   ./sync-cron.sh status              Show cron status and recent logs
#   ./sync-cron.sh enable              Add cron entry on sdfcron001
#   ./sync-cron.sh disable             Remove cron entry from sdfcron001
#   ./sync-cron.sh test [OPTIONS]      Run locally without cron (testing)
#
# Test options:
#   --concurrency N   Max parallel jobs (default: 1)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Source env.sh for defaults
source "$SCRIPT_DIR/env.sh"

# Configuration (can be overridden in env.sh or environment)
CRON_NODE="${CRON_NODE:-sdfcron001}"
CRON_SCHEDULE="${CRON_SCHEDULE:-*/5 * * * *}"
SYNC_CONCURRENCY="${SYNC_CONCURRENCY:-2}"
CRON_LOG="${CRON_LOG:-$DAQ_LOGS_DATA_DIR/sync.log}"
CRON_MARKER="run_daq_log_sync.sh"

usage() {
    cat <<EOF
Usage: $(basename "$0") COMMAND [OPTIONS]

Commands:
  status              Show cron status and recent log entries
  enable [OPTIONS]    Add cron entry on $CRON_NODE
  disable             Remove cron entry from $CRON_NODE
  test [OPTIONS]      Run locally without cron (for testing)

Enable options:
  --schedule "..."    Cron schedule (default: "$CRON_SCHEDULE")
  --concurrency N     Parallel sync jobs (default: $SYNC_CONCURRENCY)

Test options:
  --concurrency N     Parallel sync jobs (default: 1)

Environment variables (set in env.sh or export before running):
  CONDA_EXE           Path to conda executable
  SYNC_CONDA_ENV      Conda environment to activate
  CRON_NODE           Cron node (default: sdfcron001)
  CRON_SCHEDULE       Cron schedule (default: */5 * * * *)
  SYNC_CONCURRENCY    Parallel sync jobs (default: 2)

Examples:
  # Check if cron is enabled and view recent logs
  $(basename "$0") status

  # Enable cron job (default: every 5 minutes)
  $(basename "$0") enable

  # Enable with custom schedule (every 10 minutes)
  $(basename "$0") enable --schedule "*/10 * * * *"

  # Disable cron job
  $(basename "$0") disable

  # Test locally with 2 parallel jobs
  $(basename "$0") test --concurrency 2
EOF
    exit 1
}

cmd_status() {
    echo "=== Cron Status (on $CRON_NODE) ==="
    if ssh "$CRON_NODE" "crontab -l 2>/dev/null" | grep -q "$CRON_MARKER"; then
        echo "Cron: ENABLED"
        ssh "$CRON_NODE" "crontab -l" | grep "$CRON_MARKER"
    else
        echo "Cron: DISABLED"
    fi

    echo ""
    echo "=== Environment ==="
    echo "CONDA_EXE: $CONDA_EXE"
    echo "SYNC_CONDA_ENV: $SYNC_CONDA_ENV"

    echo ""
    echo "=== Recent Log Entries ==="
    if [[ -f "$CRON_LOG" ]]; then
        tail -10 "$CRON_LOG"
    else
        echo "(no log file yet)"
    fi
}

cmd_enable() {
    local schedule="$CRON_SCHEDULE"
    local concurrency="$SYNC_CONCURRENCY"

    # Parse enable-specific options
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --schedule)
                schedule="$2"
                shift 2
                ;;
            --concurrency)
                concurrency="$2"
                shift 2
                ;;
            *)
                echo "Unknown option for enable: $1" >&2
                exit 1
                ;;
        esac
    done

    # Build cron entry with env vars inline (cron runs in minimal environment)
    local cron_entry="$schedule CONDA_EXE=$CONDA_EXE SYNC_CONDA_ENV=$SYNC_CONDA_ENV $SCRIPT_DIR/run_daq_log_sync.sh --concurrency $concurrency >> $CRON_LOG 2>&1"

    echo "Enabling cron on $CRON_NODE..."
    echo "Schedule: $schedule"
    echo "Concurrency: $concurrency"
    echo "CONDA_EXE: $CONDA_EXE"
    echo "SYNC_CONDA_ENV: $SYNC_CONDA_ENV"
    echo ""
    echo "Entry: $cron_entry"

    # Add entry if not already present
    ssh "$CRON_NODE" bash -c "'
        if crontab -l 2>/dev/null | grep -q \"$CRON_MARKER\"; then
            echo \"Cron entry already exists - removing old entry first\"
            crontab -l | grep -v \"$CRON_MARKER\" | crontab -
        fi
        (crontab -l 2>/dev/null; echo \"$cron_entry\") | crontab -
        echo \"Cron entry added\"
        echo \"\"
        echo \"Current crontab:\"
        crontab -l | grep \"$CRON_MARKER\" || true
    '"
}

cmd_disable() {
    echo "Disabling cron on $CRON_NODE..."

    ssh "$CRON_NODE" bash -c "'
        if crontab -l 2>/dev/null | grep -q \"$CRON_MARKER\"; then
            crontab -l | grep -v \"$CRON_MARKER\" | crontab -
            echo \"Cron entry removed\"
        else
            echo \"No cron entry found\"
        fi
    '"
}

cmd_test() {
    echo "Running local test (no cron)..."
    echo "Using separate lock file to avoid interfering with cron jobs"
    echo ""

    # Initialize conda
    if [[ -n "${CONDA_EXE:-}" ]]; then
        eval "$("${CONDA_EXE}" shell.bash hook)"
        conda activate "${SYNC_CONDA_ENV:-pytorch-2.6}"
    else
        echo "Warning: CONDA_EXE not set, hoping conda is already active" >&2
    fi

    # Run with test lock file
    "$SCRIPT_DIR/run_daq_log_sync.sh" "$@"
}

# --- Main ---
if [[ $# -lt 1 ]]; then
    usage
fi

COMMAND="$1"
shift

case "$COMMAND" in
    status)
        cmd_status
        ;;
    enable)
        cmd_enable "$@"
        ;;
    disable)
        cmd_disable
        ;;
    test)
        cmd_test "$@"
        ;;
    *)
        echo "Unknown command: $COMMAND" >&2
        usage
        ;;
esac
