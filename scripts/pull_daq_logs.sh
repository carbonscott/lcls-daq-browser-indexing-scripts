#!/usr/bin/env bash
#
# pull_daq_logs.sh - Download DAQ log files from remote nodes
#
# Usage:
#   ./pull_daq_logs.sh --hutch tmo --month 11 --output ./daq_logs/tmo/11
#
# This script downloads DAQ log files from operator home directories on remote
# nodes (e.g., psdev) using rsync. It skips files that already exist locally.

set -euo pipefail

# Valid hutches at LCLS
VALID_HUTCHES=("tmo" "mfx" "cxi" "rix" "xcs" "xpp")

# Defaults
HOST="psdev"
YEAR="$(date +%Y)"
HUTCH=""
MONTH=""
OUTPUT=""
CHECK_SIZE=false
CHECK_SSH=false

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

usage() {
    cat << EOF
Usage: $(basename "$0") --hutch HUTCH --month MONTH --output DIR [OPTIONS]

Download DAQ log files from remote nodes.

Required arguments:
  --hutch HUTCH     Hutch name (tmo, mfx, cxi, rix, xcs, xpp)
  --month MONTH     Month number (1-12)
  --output DIR      Local output directory

Optional arguments:
  --host HOST       Remote hostname (default: psdev)
  --year YEAR       Year for log path (default: 2025)
  --check-size      Show remote directory size before download (slow)
  --check-ssh       Test SSH connectivity before download
  -h, --help        Show this help message

Examples:
  $(basename "$0") --hutch tmo --month 11 --output ./daq_logs/tmo/11
  $(basename "$0") --hutch mfx --month 10 --host psdev --output ./daq_logs/mfx/10
  $(basename "$0") --hutch cxi --month 9 --year 2024 --output ./daq_logs/cxi/2024_09

EOF
    exit 0
}

error() {
    echo -e "${RED}Error: $1${NC}" >&2
    exit 1
}

info() {
    echo -e "${GREEN}$1${NC}"
}

warn() {
    echo -e "${YELLOW}$1${NC}"
}

# Check if hutch is valid
validate_hutch() {
    local hutch="$1"
    for valid in "${VALID_HUTCHES[@]}"; do
        if [[ "$hutch" == "$valid" ]]; then
            return 0
        fi
    done
    return 1
}

# Parse command line arguments
parse_args() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --hutch)
                HUTCH="$2"
                shift 2
                ;;
            --month)
                MONTH="$2"
                shift 2
                ;;
            --output)
                OUTPUT="$2"
                shift 2
                ;;
            --host)
                HOST="$2"
                shift 2
                ;;
            --year)
                YEAR="$2"
                shift 2
                ;;
            --check-size)
                CHECK_SIZE=true
                shift
                ;;
            --check-ssh)
                CHECK_SSH=true
                shift
                ;;
            -h|--help)
                usage
                ;;
            *)
                error "Unknown argument: $1"
                ;;
        esac
    done
}

# Validate all required arguments
validate_args() {
    if [[ -z "$HUTCH" ]]; then
        error "Missing required argument: --hutch"
    fi

    if [[ -z "$MONTH" ]]; then
        error "Missing required argument: --month"
    fi

    if [[ -z "$OUTPUT" ]]; then
        error "Missing required argument: --output"
    fi

    if ! validate_hutch "$HUTCH"; then
        error "Invalid hutch: $HUTCH. Valid options: ${VALID_HUTCHES[*]}"
    fi

    # Validate month is a number between 1-12
    if ! [[ "$MONTH" =~ ^[0-9]+$ ]] || [[ "$MONTH" -lt 1 ]] || [[ "$MONTH" -gt 12 ]]; then
        error "Invalid month: $MONTH. Must be a number between 1 and 12."
    fi

    # Validate year is a 4-digit number
    if ! [[ "$YEAR" =~ ^[0-9]{4}$ ]]; then
        error "Invalid year: $YEAR. Must be a 4-digit year."
    fi
}

# Main function
main() {
    parse_args "$@"
    validate_args

    # Format month with leading zero
    MONTH_PADDED=$(printf "%02d" "$MONTH")

    # Build remote path
    REMOTE_USER="${HUTCH}opr"
    REMOTE_PATH="~${REMOTE_USER}/${YEAR}/${MONTH_PADDED}/"

    info "DAQ Log Puller"
    echo "=============="
    echo "Hutch:       $HUTCH"
    echo "Month:       $MONTH_PADDED"
    echo "Year:        $YEAR"
    echo "Remote host: $HOST"
    echo "Remote path: $REMOTE_PATH"
    echo "Output dir:  $OUTPUT"
    echo ""

    # Optionally check SSH connectivity
    if [[ "$CHECK_SSH" == "true" ]]; then
        info "Checking SSH connectivity to $HOST..."
        if ! ssh -o ConnectTimeout=10 -o BatchMode=yes "$HOST" "echo ok" > /dev/null 2>&1; then
            error "Cannot connect to $HOST. Check your SSH configuration and try again."
        fi
        echo "SSH connection OK"
        echo ""
    fi

    # Optionally check remote directory size (slow for large dirs)
    if [[ "$CHECK_SIZE" == "true" ]]; then
        info "Checking remote directory..."
        REMOTE_SIZE=$(ssh "$HOST" "du -sh ${REMOTE_PATH} 2>/dev/null" || echo "")
        if [[ -z "$REMOTE_SIZE" ]]; then
            warn "Remote path may not exist or is empty: $REMOTE_PATH"
            warn "Proceeding anyway - rsync will report if no files are found."
        else
            echo "Remote directory size: $REMOTE_SIZE"
        fi
        echo ""
    fi

    # Create output directory
    info "Creating output directory: $OUTPUT"
    mkdir -p "$OUTPUT"
    echo ""

    # Download with rsync
    info "Starting download with rsync (skipping existing files)..."
    echo "Command: rsync -avz --ignore-existing ${HOST}:${REMOTE_PATH} ${OUTPUT}/"
    echo ""

    # Run rsync and capture exit code
    set +e
    if [[ -n "${PSDEV_PASSWORD_FILE:-}" ]] && [[ -f "$PSDEV_PASSWORD_FILE" ]]; then
        sshpass -f "$PSDEV_PASSWORD_FILE" rsync -avz --ignore-existing "${HOST}:${REMOTE_PATH}" "${OUTPUT}/"
    else
        rsync -avz --ignore-existing "${HOST}:${REMOTE_PATH}" "${OUTPUT}/"
    fi
    RSYNC_EXIT=$?
    set -e

    if [[ $RSYNC_EXIT -ne 0 ]]; then
        warn "rsync exited with code $RSYNC_EXIT"
        if [[ $RSYNC_EXIT -eq 23 ]]; then
            warn "Some files may have been skipped due to permission errors."
        fi
    fi
    echo ""

    # Report results
    info "Download complete!"
    echo ""
    echo "Local directory: $OUTPUT"
    if [[ -d "$OUTPUT" ]]; then
        FILE_COUNT=$(find "$OUTPUT" -maxdepth 1 -type f -name "*.log" 2>/dev/null | wc -l)
        echo "Log files: $FILE_COUNT"
        du -sh "$OUTPUT"
    fi
}

main "$@"
