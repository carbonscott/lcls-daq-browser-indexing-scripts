#!/usr/bin/env python3
"""
DAQ Log Ingestion Script

Ingests DAQ log files into a SQLite database for easier querying.
Extracts metadata from headers and detects errors with surrounding context.

Usage:
    python ingest_daq_logs.py <log_files> [--db daq_logs.db]

The script accepts file paths (not directories). Use shell glob patterns like *.log
to ingest multiple files. Year, month, and hutch are auto-detected from file paths
when possible, and can be overridden with --year / --month / --hutch.

For automated multi-source ingestion driven by per-hutch YAML configs, use
``ingest_hutch.py`` instead — that is the entry point wired into the sync cron.
This script's direct CLI is retained for ad-hoc re-ingestion of arbitrary files.

Examples:
    # Ingest a directory of logs (shell expands *.log)
    python ingest_daq_logs.py /path/to/logs/*.log

    # Ingest a single file
    python ingest_daq_logs.py /path/to/logs/01_01:13:06_drp-srcf-cmp001:atm_alvium_ip2_0.log

    # Specify custom database
    python ingest_daq_logs.py /path/to/logs/*.log --db custom.db

    # Override hutch/year/month when they can't be inferred from the path
    python ingest_daq_logs.py *.log --year 2024 --month 11 --hutch mfx
"""

import argparse
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from zoneinfo import ZoneInfo


# =============================================================================
# Error Detection Patterns
# =============================================================================

ERROR_PATTERNS = [
    # SLURM errors
    (re.compile(r'slurmstepd: error:', re.IGNORECASE), 'slurm', 'E'),
    (re.compile(r'srun: error:', re.IGNORECASE), 'slurm', 'E'),
    (re.compile(r'srun: Job step aborted', re.IGNORECASE), 'slurm', 'E'),
    (re.compile(r'CANCELLED AT', re.IGNORECASE), 'slurm', 'E'),

    # DAQ-specific log levels
    (re.compile(r'<E>'), 'daq', 'E'),
    (re.compile(r'<C>'), 'daq', 'C'),

    # Python errors
    (re.compile(r'Exception:'), 'python', 'E'),
    (re.compile(r'Traceback \(most recent call last\)'), 'python', 'E'),
    (re.compile(r'raise \w+Error'), 'python', 'E'),

    # System errors
    (re.compile(r'Segmentation fault', re.IGNORECASE), 'system', 'C'),
    (re.compile(r'core dumped', re.IGNORECASE), 'system', 'C'),
    (re.compile(r'Aborted', re.IGNORECASE), 'system', 'C'),
    (re.compile(r'Exited with exit code [1-9]'), 'system', 'E'),
]

# Patterns to skip (false positives)
SKIP_PATTERNS = [
    re.compile(r'error_count'),  # Variable names
    re.compile(r'on_error'),     # Callback names
    re.compile(r'error_handler'),
]

# Timestamp patterns in log bodies
TIMESTAMP_PATTERNS = [
    # ISO format: 2025-10-01 01:13:16,660
    re.compile(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:,\d{3})?)'),
    # Human readable: Wed Oct  1 01:13:44 2025
    re.compile(r'([A-Z][a-z]{2} [A-Z][a-z]{2} {1,2}\d{1,2} \d{2}:\d{2}:\d{2} \d{4})'),
]

# =============================================================================
# Cascade Analysis Patterns
# =============================================================================

CASCADE_PATTERNS = {
    # Epoch timestamp with pulse/fiducial ID: @ 1133428510.322357259 (00b6185b05d7bc)
    'epoch_pulse': re.compile(r'@\s+(\d+)\.(\d+)\s+\(([0-9a-f]+)\)'),

    # TEB/MEB references: TEB ID 0, MEB ID 1
    'builder_id': re.compile(r'(TEB|MEB)\s+ID\s+(\d+)'),

    # DRP ID references: DRP ID 3, from DRP ID 5
    'drp_id': re.compile(r'DRP\s+ID\s+(\d+)'),

    # Missing source in TEB: "is missing src 2 (bld_0)"
    'missing_source': re.compile(r'missing src\s+(\d+)\s+\(([^)]+)\)'),

    # Failed resource: "from MEB ID 0", "from DRP ID 3"
    'failed_resource': re.compile(r'from\s+(MEB|DRP|TEB)\s+ID\s+(\d+)'),

    # Event type: L1Accept, SlowUpdate, Configure, Enable, etc.
    'event_type': re.compile(r'\b(L1Accept|SlowUpdate|Configure|Enable|Disable|BeginRun|EndRun|BeginStep|EndStep)\b'),

    # Human-readable timestamp in error: @ Mon Dec  1 01:16:14 2025
    'human_timestamp': re.compile(r'@\s+([A-Z][a-z]{2}\s+[A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}\s+\d{4})'),
}

# Known hutch names for auto-detection
KNOWN_HUTCHES = ['tmo', 'rix', 'xpp', 'xcs', 'mfx', 'cxi']

# Pacific timezone for converting log timestamps to UTC
PACIFIC_TZ = ZoneInfo('America/Los_Angeles')


def pacific_to_utc(date_str: str, time_str: str) -> str:
    """
    Convert Pacific Time date/time to UTC ISO format string.

    Args:
        date_str: Date in YYYY-MM-DD format
        time_str: Time in HH:MM:SS format

    Returns:
        UTC datetime as ISO format string (YYYY-MM-DD HH:MM:SS)
    """
    naive_dt = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M:%S")
    pacific_dt = naive_dt.replace(tzinfo=PACIFIC_TZ)
    utc_dt = pacific_dt.astimezone(timezone.utc)
    return utc_dt.strftime("%Y-%m-%d %H:%M:%S")


def parse_log_timestamp_to_utc(timestamp_str: str) -> Optional[str]:
    """
    Parse a timestamp string from log content and convert to UTC.

    Handles formats:
    - ISO: 2025-10-01 01:13:16,660
    - Human readable: Wed Oct  1 01:13:44 2025

    Args:
        timestamp_str: Raw timestamp string from log

    Returns:
        UTC datetime as ISO format string, or None if parsing fails
    """
    # Try ISO format: 2025-10-01 01:13:16,660
    try:
        # Remove milliseconds if present
        clean_ts = timestamp_str.split(',')[0]
        naive_dt = datetime.strptime(clean_ts, "%Y-%m-%d %H:%M:%S")
        pacific_dt = naive_dt.replace(tzinfo=PACIFIC_TZ)
        utc_dt = pacific_dt.astimezone(timezone.utc)
        return utc_dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        pass

    # Try human readable: Wed Oct  1 01:13:44 2025
    try:
        naive_dt = datetime.strptime(timestamp_str, "%a %b %d %H:%M:%S %Y")
        pacific_dt = naive_dt.replace(tzinfo=PACIFIC_TZ)
        utc_dt = pacific_dt.astimezone(timezone.utc)
        return utc_dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        pass

    # Try with single-digit day: Wed Oct  1 01:13:44 2025 (extra space)
    try:
        naive_dt = datetime.strptime(timestamp_str, "%a %b  %d %H:%M:%S %Y")
        pacific_dt = naive_dt.replace(tzinfo=PACIFIC_TZ)
        utc_dt = pacific_dt.astimezone(timezone.utc)
        return utc_dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        pass

    return None


def extract_cascade_fields(message: str, context_before: str, context_after: str) -> dict:
    """
    Extract cascade-related fields from error message and context.

    These fields enable correlation of errors across distributed DAQ components
    by pulse ID and precise timing.

    Args:
        message: The error message line
        context_before: Lines before the error
        context_after: Lines after the error

    Returns:
        Dict with cascade fields (values may be None if not found)
    """
    fields = {
        'pulse_id': None,
        'epoch_sec': None,
        'epoch_nsec': None,
        'teb_id': None,
        'meb_id': None,
        'drp_id': None,
        'missing_source': None,
        'missing_source_id': None,
        'failed_resource_type': None,
        'failed_resource_id': None,
        'event_type': None,
    }

    # Combine message with context for searching
    full_text = f"{context_before}\n{message}\n{context_after}"

    # Extract epoch timestamp and pulse ID: @ 1133428510.322357259 (00b6185b05d7bc)
    match = CASCADE_PATTERNS['epoch_pulse'].search(full_text)
    if match:
        fields['epoch_sec'] = int(match.group(1))
        fields['epoch_nsec'] = int(match.group(2))
        fields['pulse_id'] = match.group(3)

    # Extract TEB/MEB IDs
    for match in CASCADE_PATTERNS['builder_id'].finditer(full_text):
        builder_type = match.group(1)
        builder_id = int(match.group(2))
        if builder_type == 'TEB':
            fields['teb_id'] = builder_id
        elif builder_type == 'MEB':
            fields['meb_id'] = builder_id

    # Extract DRP ID
    match = CASCADE_PATTERNS['drp_id'].search(full_text)
    if match:
        fields['drp_id'] = int(match.group(1))

    # Extract missing source: "is missing src 2 (bld_0)"
    match = CASCADE_PATTERNS['missing_source'].search(full_text)
    if match:
        fields['missing_source_id'] = int(match.group(1))
        fields['missing_source'] = match.group(2)

    # Extract failed resource: "from MEB ID 0"
    match = CASCADE_PATTERNS['failed_resource'].search(full_text)
    if match:
        fields['failed_resource_type'] = match.group(1)
        fields['failed_resource_id'] = int(match.group(2))

    # Extract event type: L1Accept, SlowUpdate, etc.
    match = CASCADE_PATTERNS['event_type'].search(full_text)
    if match:
        fields['event_type'] = match.group(1)

    # Try human timestamp if no epoch found: @ Mon Dec  1 01:16:14 2025
    if fields['epoch_sec'] is None:
        match = CASCADE_PATTERNS['human_timestamp'].search(full_text)
        if match:
            ts = parse_log_timestamp_to_utc(match.group(1))
            if ts:
                # Convert to epoch seconds
                try:
                    dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
                    fields['epoch_sec'] = int(dt.replace(tzinfo=timezone.utc).timestamp())
                except ValueError:
                    pass

    return fields


def detect_hutch_from_path(path: str) -> Optional[str]:
    """
    Auto-detect hutch from path patterns like:
    - ~tmoopr/...  -> tmo
    - /cds/home/opr/mfxopr/... -> mfx
    - daq_logs_cxi/... -> cxi
    - daq_logs/tmo/... -> tmo

    Used only by the direct CLI (``ingest_daq_logs.py <files>``) as a
    convenience when ``--hutch`` isn't passed. The cron path
    (``ingest_hutch.py``) always supplies hutch/year/month explicitly
    from the per-hutch YAML config, so these extractors are not on the
    hot ingest path.
    """
    # Expand ~ and resolve to absolute path
    expanded_path = os.path.expanduser(path)
    path_lower = expanded_path.lower()

    for hutch in KNOWN_HUTCHES:
        # Match patterns like tmoopr, mfxopr, etc.
        if f'{hutch}opr' in path_lower:
            return hutch
        # Match patterns like daq_logs_tmo, daq_logs/tmo
        if f'daq_logs_{hutch}' in path_lower or f'daq_logs/{hutch}' in path_lower:
            return hutch

    return None


def extract_year_from_path(file_path: str) -> Optional[int]:
    """
    Extract year from path segments.

    Looks for 4-digit numbers that could be years (2000-2099).
    Examples:
        /path/2025/12/file.log → 2025
        ~tmoopr/2025/11/file.log → 2025
    """
    parts = Path(file_path).resolve().parts
    for part in parts:
        if part.isdigit() and len(part) == 4:
            year = int(part)
            if 2000 <= year <= 2099:
                return year
    return None


def extract_month_from_path(file_path: str) -> Optional[int]:
    """
    Extract month from parent directory name.

    Examples:
        /path/12/file.log → 12
        /path/2025/12/file.log → 12
    """
    path = Path(file_path).resolve()

    # Check parent directory
    parent_name = path.parent.name
    if parent_name.isdigit():
        month = int(parent_name)
        if 1 <= month <= 12:
            return month

    # Check grandparent (in case parent is year)
    grandparent_name = path.parent.parent.name
    if grandparent_name.isdigit():
        month = int(grandparent_name)
        if 1 <= month <= 12:
            return month

    return None


def extract_metadata_from_path(file_path: str, year_override: Optional[int],
                               month_override: Optional[int],
                               hutch_override: Optional[str]) -> dict:
    """
    Extract year, month, hutch from file path or use overrides.

    Priority: override flag > path extraction > error/default

    Args:
        file_path: Path to log file
        year_override: Year from --year flag (None if not specified)
        month_override: Month from --month flag (None if not specified)
        hutch_override: Hutch from --hutch flag (None if not specified)

    Returns:
        dict with 'year', 'month', 'hutch'

    Raises:
        ValueError if required metadata cannot be determined
    """
    metadata = {}

    # Year: override > path > current year
    if year_override:
        metadata['year'] = year_override
    else:
        year = extract_year_from_path(file_path)
        if year:
            metadata['year'] = year
        else:
            # Default to current year
            metadata['year'] = datetime.now().year

    # Month: override > path > error
    if month_override:
        metadata['month'] = month_override
    else:
        month = extract_month_from_path(file_path)
        if month is None:
            raise ValueError(
                f"Could not determine month from path: {file_path}\n"
                f"Please specify --month explicitly"
            )
        metadata['month'] = month

    # Hutch: override > path > error
    if hutch_override:
        metadata['hutch'] = hutch_override
    else:
        hutch = detect_hutch_from_path(file_path)
        if not hutch:
            raise ValueError(
                f"Could not auto-detect hutch from path: {file_path}\n"
                f"Please specify --hutch with one of: {', '.join(KNOWN_HUTCHES)}"
            )
        metadata['hutch'] = hutch

    return metadata


def validate_file_path(file_path: str) -> None:
    """
    Validate that path exists and is a file (not directory).

    Args:
        file_path: Path to validate

    Raises:
        ValueError with helpful message if invalid
    """
    if not os.path.exists(file_path):
        raise ValueError(f"Path does not exist: {file_path}")

    if os.path.isdir(file_path):
        raise ValueError(
            f"Error: '{file_path}' is a directory, not a file.\n"
            f"Please specify log files, not directories.\n"
            f"Example: python ingest_daq_logs.py {file_path}/*.log"
        )


def validate_metadata_consistency(file_paths: list, metadata: dict) -> None:
    """
    Ensure all files can use the same year/month/hutch.

    Extracts metadata from each file and warns if there are inconsistencies.

    Args:
        file_paths: List of file paths to check
        metadata: The metadata dict being used (year, month, hutch)
    """
    year = metadata['year']
    month = metadata['month']
    hutch = metadata['hutch']

    inconsistent_files = []

    for file_path in file_paths:
        # Extract without overrides to see raw values
        try:
            file_metadata = extract_metadata_from_path(file_path, None, None, None)
        except ValueError:
            # Can't extract - will use provided metadata
            continue

        # Check for inconsistencies
        if file_metadata['month'] != month:
            inconsistent_files.append(
                f"{file_path}: month {file_metadata['month']} != {month}"
            )
        if file_metadata.get('hutch') and file_metadata['hutch'] != hutch:
            inconsistent_files.append(
                f"{file_path}: hutch {file_metadata['hutch']} != {hutch}"
            )

    if inconsistent_files:
        print("Warning: Some files have inconsistent metadata:")
        for msg in inconsistent_files[:5]:  # Show first 5
            print(f"  {msg}")
        if len(inconsistent_files) > 5:
            print(f"  ... and {len(inconsistent_files) - 5} more")
        print(f"Using: year={year}, month={month}, hutch={hutch}")
        print()


# =============================================================================
# Database Schema
# =============================================================================

SCHEMA = """
-- Log files metadata table
CREATE TABLE IF NOT EXISTS log_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    -- From filename: DD_HH:MM:SS_host:component.log
    filename TEXT NOT NULL,
    hutch TEXT NOT NULL,
    start_timestamp_utc DATETIME NOT NULL,
    host TEXT NOT NULL,
    component TEXT NOT NULL,

    -- From header metadata
    slurm_job_id INTEGER,
    platform INTEGER,
    cmdline TEXT,
    conda_prefix TEXT,
    testreldir TEXT,
    submoduledir TEXT,
    git_describe TEXT,

    -- Computed metadata
    file_path TEXT NOT NULL,
    file_size_bytes INTEGER,
    line_count INTEGER,
    has_errors BOOLEAN DEFAULT FALSE,
    error_count INTEGER DEFAULT 0,

    -- Timestamps
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- Composite uniqueness: same filename can exist in different hutches
CREATE UNIQUE INDEX IF NOT EXISTS idx_log_files_hutch_filename ON log_files(hutch, filename);

CREATE INDEX IF NOT EXISTS idx_log_files_hutch ON log_files(hutch);
CREATE INDEX IF NOT EXISTS idx_log_files_timestamp ON log_files(start_timestamp_utc);
CREATE INDEX IF NOT EXISTS idx_log_files_host ON log_files(host);
CREATE INDEX IF NOT EXISTS idx_log_files_component ON log_files(component);
CREATE INDEX IF NOT EXISTS idx_log_files_job_id ON log_files(slurm_job_id);
CREATE INDEX IF NOT EXISTS idx_log_files_has_errors ON log_files(has_errors);

-- Error entries table
CREATE TABLE IF NOT EXISTS log_errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    log_file_id INTEGER NOT NULL REFERENCES log_files(id),

    line_number INTEGER NOT NULL,
    timestamp_utc DATETIME,
    log_level TEXT,
    error_type TEXT,
    message TEXT NOT NULL,
    context_before TEXT,
    context_after TEXT,

    -- Cascade analysis fields
    pulse_id TEXT,                  -- Hex fiducial/pulse ID (e.g., '00b6185b05d7bc')
    epoch_sec INTEGER,              -- Unix epoch seconds
    epoch_nsec INTEGER,             -- Nanosecond portion
    teb_id INTEGER,                 -- TEB ID if referenced
    meb_id INTEGER,                 -- MEB ID if referenced
    drp_id INTEGER,                 -- DRP ID if referenced
    missing_source TEXT,            -- Component name that was missing (e.g., 'bld_0')
    missing_source_id INTEGER,      -- Source ID number
    failed_resource_type TEXT,      -- 'MEB', 'DRP', or 'TEB'
    failed_resource_id INTEGER,     -- ID of failed resource
    event_type TEXT,                -- 'L1Accept', 'SlowUpdate', etc.

    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_log_errors_file_id ON log_errors(log_file_id);
CREATE INDEX IF NOT EXISTS idx_log_errors_timestamp ON log_errors(timestamp_utc);
CREATE INDEX IF NOT EXISTS idx_log_errors_level ON log_errors(log_level);
CREATE INDEX IF NOT EXISTS idx_log_errors_type ON log_errors(error_type);
CREATE INDEX IF NOT EXISTS idx_log_errors_pulse_id ON log_errors(pulse_id);
CREATE INDEX IF NOT EXISTS idx_log_errors_epoch ON log_errors(epoch_sec, epoch_nsec);

-- Ingestion run tracking table
CREATE TABLE IF NOT EXISTS ingestion_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
    source_path TEXT NOT NULL,
    files_processed INTEGER,
    files_skipped INTEGER,
    errors_found INTEGER,
    duration_seconds REAL,
    status TEXT
);
"""


# =============================================================================
# Parsing Functions
# =============================================================================

def parse_filename(filename: str, month: int, year: int) -> Optional[dict]:
    """
    Parse filename format: DD_HH:MM:SS_host:component.log

    Returns dict with: start_timestamp_utc, host, component
    """
    # Pattern: DD_HH:MM:SS_host:component.log
    pattern = r'^(\d{2})_(\d{2}:\d{2}:\d{2})_([^:]+):(.+)\.log$'
    match = re.match(pattern, filename)

    if not match:
        return None

    day, time_str, host, component = match.groups()

    try:
        date_str = f"{year}-{month:02d}-{int(day):02d}"
        start_timestamp_utc = pacific_to_utc(date_str, time_str)
        return {
            'start_timestamp_utc': start_timestamp_utc,
            'host': host,
            'component': component,
        }
    except ValueError:
        return None


def parse_header(file_path: str) -> dict:
    """
    Extract metadata from log file header (lines starting with #).

    Returns dict with header fields.
    """
    metadata = {}
    header_map = {
        'SLURM_JOB_ID': 'slurm_job_id',
        'ID': 'id',
        'PLATFORM': 'platform',
        'HOST': 'host',
        'CMDLINE': 'cmdline',
        'CONDA_PREFIX': 'conda_prefix',
        'TESTRELDIR': 'testreldir',
        'SUBMODULEDIR': 'submoduledir',
        'GIT_DESCRIBE': 'git_describe',
    }

    try:
        with open(file_path, 'r', errors='replace') as f:
            for line in f:
                if not line.startswith('#'):
                    break

                # Parse: # KEY:value or # KEY: value
                if ':' in line:
                    key_part = line[1:].split(':', 1)
                    if len(key_part) == 2:
                        key = key_part[0].strip()
                        value = key_part[1].strip()

                        if key in header_map:
                            db_key = header_map[key]
                            # Convert numeric fields
                            if db_key in ('slurm_job_id', 'platform'):
                                try:
                                    value = int(value)
                                except ValueError:
                                    value = None
                            metadata[db_key] = value
    except Exception as e:
        print(f"  Warning: Could not parse header for {file_path}: {e}")

    return metadata


def should_skip_line(line: str) -> bool:
    """Check if a line should be skipped (false positive)."""
    for pattern in SKIP_PATTERNS:
        if pattern.search(line):
            return True
    return False


def detect_errors(file_path: str, context_lines: int = 10) -> tuple:
    """
    Detect error lines in a log file.

    Returns tuple of (errors list, line_count) where errors contains dicts with:
        line_number, timestamp_utc, log_level, error_type,
        message, context_before, context_after
    """
    errors = []

    try:
        with open(file_path, 'r', errors='replace') as f:
            lines = f.readlines()
    except Exception as e:
        print(f"  Warning: Could not read {file_path}: {e}")
        return errors, 0

    line_count = len(lines)

    for i, line in enumerate(lines):
        # Skip header lines
        if line.startswith('#'):
            continue

        # Skip false positives
        if should_skip_line(line):
            continue

        # Check each error pattern
        for pattern, error_type, log_level in ERROR_PATTERNS:
            if pattern.search(line):
                # Extract timestamp if present and convert to UTC
                timestamp_utc = None
                for ts_pattern in TIMESTAMP_PATTERNS:
                    ts_match = ts_pattern.search(line)
                    if ts_match:
                        raw_timestamp = ts_match.group(1)
                        timestamp_utc = parse_log_timestamp_to_utc(raw_timestamp)
                        break

                # Get context
                start = max(0, i - context_lines)
                end = min(len(lines), i + context_lines + 1)
                context_before = ''.join(lines[start:i])
                context_after = ''.join(lines[i+1:end])

                # Extract cascade analysis fields
                cascade_fields = extract_cascade_fields(
                    line.strip(), context_before, context_after
                )

                errors.append({
                    'line_number': i + 1,  # 1-indexed
                    'timestamp_utc': timestamp_utc,
                    'log_level': log_level,
                    'error_type': error_type,
                    'message': line.strip(),
                    'context_before': context_before,
                    'context_after': context_after,
                    # Cascade analysis fields
                    **cascade_fields,
                })
                break  # Only match first pattern per line

    return errors, line_count


# =============================================================================
# Database Functions
# =============================================================================

def init_database(db_path: str, cache_mb: int = 64) -> sqlite3.Connection:
    """Initialize database with schema and performance settings."""
    conn = sqlite3.connect(db_path)

    # Performance optimizations for bulk ingestion
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(f"PRAGMA cache_size=-{cache_mb * 1000}")  # Negative = KB
    conn.execute("PRAGMA temp_store=MEMORY")

    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def file_already_ingested(conn: sqlite3.Connection, filename: str, hutch: str) -> bool:
    """Check if a file has already been ingested for this hutch."""
    cursor = conn.execute(
        "SELECT 1 FROM log_files WHERE hutch = ? AND filename = ?",
        (hutch, filename)
    )
    return cursor.fetchone() is not None


def ingest_file(conn: sqlite3.Connection, file_path: str, month: int, year: int, hutch: str,
                display_path: Optional[str] = None) -> tuple:
    """
    Ingest a single log file into the database.

    Args:
        file_path: Real filesystem path (used to open/read the file).
        display_path: Optional provenance string stored in the `file_path`
            column instead of the real filesystem path. Use this when
            `file_path` points to an ephemeral staging directory (e.g. a
            rsync temp dir) and you want the DB to record a stable source
            reference like ``psdev:~mfxopr/2026/04/foo.log`` instead.

    Returns: (success: bool, error_count: int)
    """
    filename = os.path.basename(file_path)

    # Check if already ingested
    if file_already_ingested(conn, filename, hutch):
        return (False, 0)  # Skipped

    # Parse filename
    file_info = parse_filename(filename, month, year)
    if not file_info:
        print(f"  Warning: Could not parse filename: {filename}")
        return (False, 0)

    # Parse header
    header = parse_header(file_path)

    # Detect errors (also returns line count to avoid reading file twice)
    errors, line_count = detect_errors(file_path)

    # Get file size
    file_size = os.path.getsize(file_path)

    # Insert log file and errors atomically (rollback on any error)
    try:
        # Insert log file record
        cursor = conn.execute("""
            INSERT INTO log_files (
                filename, hutch, start_timestamp_utc, host, component,
                slurm_job_id, platform, cmdline, conda_prefix,
                testreldir, submoduledir, git_describe,
                file_path, file_size_bytes, line_count,
                has_errors, error_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            filename,
            hutch,
            file_info['start_timestamp_utc'],
            file_info['host'],
            file_info['component'],
            header.get('slurm_job_id'),
            header.get('platform'),
            header.get('cmdline'),
            header.get('conda_prefix'),
            header.get('testreldir'),
            header.get('submoduledir'),
            header.get('git_describe'),
            display_path if display_path is not None else file_path,
            file_size,
            line_count,
            len(errors) > 0,
            len(errors),
        ))

        log_file_id = cursor.lastrowid

        # Batch insert all error records at once
        if errors:
            error_tuples = [
                (
                    log_file_id,
                    error['line_number'],
                    error['timestamp_utc'],
                    error['log_level'],
                    error['error_type'],
                    error['message'],
                    error['context_before'],
                    error['context_after'],
                    error.get('pulse_id'),
                    error.get('epoch_sec'),
                    error.get('epoch_nsec'),
                    error.get('teb_id'),
                    error.get('meb_id'),
                    error.get('drp_id'),
                    error.get('missing_source'),
                    error.get('missing_source_id'),
                    error.get('failed_resource_type'),
                    error.get('failed_resource_id'),
                    error.get('event_type'),
                )
                for error in errors
            ]
            conn.executemany("""
                INSERT INTO log_errors (
                    log_file_id, line_number, timestamp_utc, log_level,
                    error_type, message, context_before, context_after,
                    pulse_id, epoch_sec, epoch_nsec, teb_id, meb_id, drp_id,
                    missing_source, missing_source_id, failed_resource_type,
                    failed_resource_id, event_type
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, error_tuples)

        return (True, len(errors))
    except Exception as e:
        conn.rollback()
        print(f"  Error ingesting {filename}: {e}")
        return (False, 0)


def ingest_files(conn: sqlite3.Connection, file_paths: list,
                 year: int, month: int, hutch: str,
                 commit_interval: int = 100,
                 progress_interval: int = 500,
                 display_paths: Optional[list] = None) -> dict:
    """
    Ingest a list of log files into the database.

    Args:
        conn: Database connection
        file_paths: List of real filesystem paths to ingest (used to
            open/read each file)
        year: Year for date calculation
        month: Month for date calculation
        hutch: Hutch name
        commit_interval: Commit every N files
        progress_interval: Print progress every N files (0 to disable)
        display_paths: Optional parallel list of provenance strings stored
            in the DB `file_path` column instead of the real filesystem
            paths. Must be the same length as `file_paths` when provided.

    Returns:
        stats dict with files_processed, files_skipped, errors_found
    """
    if display_paths is not None and len(display_paths) != len(file_paths):
        raise ValueError(
            f"display_paths length ({len(display_paths)}) does not match "
            f"file_paths length ({len(file_paths)})"
        )

    stats = {
        'files_processed': 0,
        'files_skipped': 0,
        'errors_found': 0,
    }
    files_since_commit = 0

    print(f"Processing {len(file_paths)} files...")

    for idx, file_path in enumerate(file_paths):
        display_path = display_paths[idx] if display_paths is not None else None
        success, error_count = ingest_file(
            conn, file_path, month, year, hutch, display_path=display_path
        )

        if success:
            stats['files_processed'] += 1
            stats['errors_found'] += error_count
            files_since_commit += 1

            # Periodic commit
            if files_since_commit >= commit_interval:
                conn.commit()
                files_since_commit = 0

            # Progress reporting
            if progress_interval > 0 and stats['files_processed'] % progress_interval == 0:
                print(f"  Progress: {stats['files_processed']} files, "
                      f"{stats['errors_found']} errors...")
        else:
            stats['files_skipped'] += 1

    # Final commit
    conn.commit()

    return stats


# =============================================================================
# Main
# =============================================================================

def main():
    parser = argparse.ArgumentParser(
        description='Ingest DAQ log files into SQLite database',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
    # Ingest a directory of logs (shell expands *.log)
    python ingest_daq_logs.py /path/to/logs/*.log

    # Ingest a single file
    python ingest_daq_logs.py /path/to/logs/01_01:13:06_drp-srcf-cmp001:atm_alvium_ip2_0.log

    # Specify custom database location
    python ingest_daq_logs.py /path/to/logs/*.log --db custom.db

    # Override hutch/year/month when they can't be inferred from the path
    python ingest_daq_logs.py *.log --year 2024 --month 11 --hutch mfx

    # Re-running is safe - skips already-ingested files
    python ingest_daq_logs.py /path/to/logs/*.log

For the cron-driven multi-source pipeline, use ``ingest_hutch.py`` instead.
"""
    )

    parser.add_argument('log_files', nargs='+',
                       help='Log file paths (shell expands globs like *.log)')
    parser.add_argument('--db', default='daq_logs.db',
                       help='SQLite database path (default: daq_logs.db)')
    parser.add_argument('--year', type=int, default=None,
                       help='Year for dates (auto-detected from path if not specified)')
    parser.add_argument('--month', type=int, default=None,
                       help='Month number 1-12 (auto-detected from path if not specified)')
    parser.add_argument('--hutch', default=None,
                       help=f'Hutch name: {", ".join(KNOWN_HUTCHES)} '
                            f'(auto-detected from path if not specified)')
    parser.add_argument('--commit-interval', type=int, default=100,
                       help='Commit to disk every N files (default: 100)')
    parser.add_argument('--cache-mb', type=int, default=64,
                       help='SQLite cache size in MB (default: 64)')
    parser.add_argument('--progress-interval', type=int, default=500,
                       help='Print progress every N files (default: 500, 0 to disable)')

    args = parser.parse_args()

    # Validate all paths are files (not directories)
    print(f"Validating {len(args.log_files)} file paths...")
    for file_path in args.log_files:
        try:
            validate_file_path(file_path)
        except ValueError as e:
            print(str(e))
            return 1

    # Extract metadata from first file
    try:
        metadata = extract_metadata_from_path(
            args.log_files[0],
            year_override=args.year,
            month_override=args.month,
            hutch_override=args.hutch
        )
    except ValueError as e:
        print(f"Error: {e}")
        return 1

    year = metadata['year']
    month = metadata['month']
    hutch = metadata['hutch']

    # Validate consistency across all files
    validate_metadata_consistency(args.log_files, metadata)

    print(f"Metadata:")
    print(f"  Hutch: {hutch}")
    print(f"  Year:  {year}")
    print(f"  Month: {month}")
    print()

    # Initialize database and run ingestion with proper cleanup
    print(f"Initializing database: {args.db}")
    conn = None
    try:
        conn = init_database(args.db, cache_mb=args.cache_mb)

        # Ingest files
        print(f"Settings: commit_interval={args.commit_interval}, "
              f"cache_mb={args.cache_mb}, progress_interval={args.progress_interval}")
        start_time = time.time()

        stats = ingest_files(
            conn, args.log_files, year, month, hutch,
            commit_interval=args.commit_interval,
            progress_interval=args.progress_interval
        )

        duration = time.time() - start_time

        # Record ingestion run
        conn.execute("""
            INSERT INTO ingestion_runs (
                source_path, files_processed, files_skipped,
                errors_found, duration_seconds, status
            ) VALUES (?, ?, ?, ?, ?, ?)
        """, (
            f"{len(args.log_files)} files from command line",
            stats['files_processed'],
            stats['files_skipped'],
            stats['errors_found'],
            duration,
            'success',
        ))
        conn.commit()

        print(f"\nIngestion complete!")
        print(f"  Files processed: {stats['files_processed']}")
        print(f"  Files skipped:   {stats['files_skipped']}")
        print(f"  Errors found:    {stats['errors_found']}")
        print(f"  Duration:        {duration:.1f} seconds")

        return 0
    except Exception as e:
        print(f"\nError during ingestion: {e}")
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return 1
    finally:
        if conn:
            # Always checkpoint WAL and close connection, even on error
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                pass
            conn.close()


if __name__ == '__main__':
    exit(main())
