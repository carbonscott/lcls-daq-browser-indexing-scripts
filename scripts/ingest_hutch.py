#!/usr/bin/env python3
"""
Config-driven DAQ log ingestion.

Reads a per-hutch YAML config that lists log sources (local paths and/or
remote hosts), collects log files from each source, and ingests them into
the SQLite database.

Usage:
    python ingest_hutch.py configs/xpp.yaml --db daq_logs.db --year 2026 --month 4
    python ingest_hutch.py configs/tmo.yaml --db daq_logs.db  # current year/month
"""

import argparse
import glob
import importlib.util
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
from datetime import datetime

# ---------------------------------------------------------------------------
# Import ingestion logic from ingest_daq_logs.py (same directory, not a package)
# ---------------------------------------------------------------------------
_here = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location(
    "ingest_daq_logs", os.path.join(_here, "ingest_daq_logs.py")
)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

init_database = _mod.init_database
ingest_files = _mod.ingest_files
KNOWN_HUTCHES = _mod.KNOWN_HUTCHES


# ---------------------------------------------------------------------------
# Exclude-list helper for incremental rsync
# ---------------------------------------------------------------------------

def _get_ingested_filenames(db_path, hutch):
    """Return the set of filenames already ingested for this hutch.

    Uses the existing idx_log_files_hutch_filename unique index as a
    covering index (verified via EXPLAIN QUERY PLAN), so SQLite never
    touches the table pages. Measured on the 5.2 GB prod DB:
    ~10-42 ms warm cache, up to ~820 ms cold for the largest hutch.
    No net new I/O vs. the existing ingest_files() dedup, which warms
    the same index pages on every run.

    Returns an empty set if the DB doesn't exist yet (first run) or
    if the query fails for any reason -- we'd rather download a few
    extra files than crash the whole sync.
    """
    if not os.path.isfile(db_path):
        return set()
    try:
        conn = sqlite3.connect(db_path, timeout=30.0)
        try:
            cursor = conn.execute(
                "SELECT filename FROM log_files WHERE hutch = ?",
                (hutch,),
            )
            return {row[0] for row in cursor.fetchall()}
        finally:
            conn.close()
    except sqlite3.Error as e:
        print(f"  Warning: could not read DB exclude list: {e}")
        return set()


# ---------------------------------------------------------------------------
# Minimal YAML parser (stdlib only, handles the hutch config subset)
# ---------------------------------------------------------------------------

def parse_hutch_config(config_path):
    """Parse a hutch YAML config file.

    Handles only the subset needed for hutch configs:
    - Top-level key: value scalars
    - A 'sources' key containing a list of flat mappings

    Returns:
        dict with 'hutch' (str) and 'sources' (list of dicts)
    """
    config = {}
    current_list = None
    current_item = None

    with open(config_path) as f:
        for raw_line in f:
            line = raw_line.rstrip("\n")

            # Skip blank lines and comments
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue

            indent = len(line) - len(line.lstrip())

            # List item (starts with "- ")
            if stripped.startswith("- "):
                if current_list is None:
                    raise ValueError(
                        f"List item outside a list key in {config_path}: {line}"
                    )
                # Save previous item
                if current_item is not None:
                    current_list.append(current_item)
                # Parse "- key: value"
                item_text = stripped[2:]
                current_item = {}
                if ":" in item_text:
                    k, v = item_text.split(":", 1)
                    current_item[k.strip()] = _unquote(v.strip())
                continue

            # Continuation key inside a list item (indented, no "- " prefix)
            if indent >= 4 and current_item is not None and ":" in stripped:
                k, v = stripped.split(":", 1)
                current_item[k.strip()] = _unquote(v.strip())
                continue

            # Top-level key: value
            if ":" in stripped and indent == 0:
                k, v = stripped.split(":", 1)
                v = v.strip()
                if v:
                    # Scalar value
                    config[k.strip()] = _unquote(v)
                else:
                    # Start of a list (e.g., "sources:")
                    key = k.strip()
                    # Flush any previous list
                    if current_list is not None and current_item is not None:
                        current_list.append(current_item)
                    current_list = []
                    current_item = None
                    config[key] = current_list
                continue

    # Flush last item
    if current_list is not None and current_item is not None:
        current_list.append(current_item)

    _validate_config(config, config_path)
    return config


def _unquote(s):
    """Strip surrounding quotes from a YAML value."""
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        return s[1:-1]
    return s


def _validate_config(config, config_path):
    """Validate parsed config has required fields."""
    if "hutch" not in config:
        raise ValueError(f"Missing 'hutch' in {config_path}")
    if config["hutch"] not in KNOWN_HUTCHES:
        raise ValueError(
            f"Unknown hutch '{config['hutch']}' in {config_path}. "
            f"Valid: {', '.join(KNOWN_HUTCHES)}"
        )
    if "sources" not in config or not config["sources"]:
        raise ValueError(f"No sources defined in {config_path}")

    for i, src in enumerate(config["sources"]):
        if "name" not in src:
            raise ValueError(f"Source #{i+1} missing 'name' in {config_path}")
        if "type" not in src:
            raise ValueError(f"Source '{src['name']}' missing 'type' in {config_path}")
        if src["type"] == "local":
            if "path" not in src:
                raise ValueError(
                    f"Local source '{src['name']}' missing 'path' in {config_path}"
                )
        elif src["type"] == "remote":
            if "host" not in src:
                raise ValueError(
                    f"Remote source '{src['name']}' missing 'host' in {config_path}"
                )
            if "path" not in src:
                raise ValueError(
                    f"Remote source '{src['name']}' missing 'path' in {config_path}"
                )
        else:
            raise ValueError(
                f"Unknown source type '{src['type']}' for '{src['name']}' "
                f"in {config_path}. Valid: local, remote"
            )


# ---------------------------------------------------------------------------
# Template resolution
# ---------------------------------------------------------------------------

def resolve_template(template, year, month):
    """Replace {year} and {month} placeholders in a path template."""
    return template.replace("{year}", str(year)).replace(
        "{month}", f"{month:02d}"
    )


# ---------------------------------------------------------------------------
# Source handlers
# ---------------------------------------------------------------------------

def _build_display_paths(source, files, year, month):
    """Return a list of canonical provenance strings, one per file.

    The real filesystem paths in `files` may point to an ephemeral rsync
    temp dir (remote sources) or to a local scratch path; neither is
    useful as a long-term reference once stored in the DB. This helper
    maps each file to a stable provenance string:

        remote: ``<host>:<path>/<basename>``   e.g. ``psdev:~mfxopr/2026/04/foo.log``
        local:  ``<path>/<basename>``          e.g. ``/data/tmo/04/foo.log``

    The resulting list is parallel to `files` and is passed to
    ``ingest_files(..., display_paths=...)`` so the DB's ``file_path``
    column records the source, not the staging location.
    """
    resolved_path = resolve_template(source["path"], year, month).rstrip("/")
    if source["type"] == "remote":
        prefix = f"{source['host']}:{resolved_path}"
    else:
        prefix = resolved_path
    return [f"{prefix}/{os.path.basename(f)}" for f in files]


def collect_local_files(source, year, month):
    """Collect *.log files from a local path.

    Returns list of file paths (empty if path doesn't exist).
    """
    path = resolve_template(source["path"], year, month)
    if not os.path.isdir(path):
        print(f"  Local path does not exist (skipping): {path}")
        return []
    files = sorted(glob.glob(os.path.join(path, "*.log")))
    print(f"  Found {len(files)} log files at {path}")
    return files


def collect_remote_files(source, year, month, hutch, db_path, password_file=None):
    """Rsync *.log files from a remote host to a temp directory.

    Uses the DB-driven exclude list so already-ingested files are skipped
    on the source side instead of being re-downloaded each cycle.

    Returns:
        (file_paths, temp_dir) on success -- caller must clean up temp_dir
        ([], None) on failure
    """
    path = resolve_template(source["path"], year, month)
    host = source["host"]
    remote_spec = f"{host}:{path}"

    temp_dir = tempfile.mkdtemp(prefix=f"daq-sync-{source['name']}-")

    # Build the rsync exclude list from already-ingested files in the DB.
    # Lives inside temp_dir so it's auto-cleaned and doesn't pollute /tmp;
    # the *.log glob below won't match this dotfile.
    ingested = _get_ingested_filenames(db_path, hutch)
    exclude_file = os.path.join(temp_dir, ".rsync-exclude")
    with open(exclude_file, "w") as f:
        for fname in ingested:
            f.write(fname + "\n")

    cmd = [
        "rsync", "-avz",
        f"--exclude-from={exclude_file}",
        remote_spec, temp_dir + "/",
    ]
    if password_file and os.path.isfile(password_file):
        cmd = ["sshpass", "-f", password_file] + cmd

    print(f"  Syncing from {remote_spec} (excluding {len(ingested)} known files) ...")
    try:
        subprocess.run(
            cmd, check=True, capture_output=True, text=True, timeout=300
        )
    except subprocess.TimeoutExpired:
        print(f"  Warning: rsync timed out for {remote_spec}")
        shutil.rmtree(temp_dir, ignore_errors=True)
        return [], None
    except subprocess.CalledProcessError as e:
        print(f"  Warning: rsync failed for {remote_spec} (exit {e.returncode})")
        if e.stderr:
            for line in e.stderr.strip().splitlines()[:5]:
                print(f"    {line}")
        shutil.rmtree(temp_dir, ignore_errors=True)
        return [], None

    files = sorted(glob.glob(os.path.join(temp_dir, "*.log")))
    print(f"  Downloaded {len(files)} new log files from {remote_spec}")
    return files, temp_dir


# ---------------------------------------------------------------------------
# Main ingestion logic
# ---------------------------------------------------------------------------

def ingest_hutch(config_path, db_path, year, month,
                 cache_mb=64, commit_interval=100):
    """Ingest logs for a hutch from all configured sources.

    Returns aggregated stats dict.
    """
    config = parse_hutch_config(config_path)
    hutch = config["hutch"]

    print(f"Hutch: {hutch}")
    print(f"Config: {config_path}")
    print(f"Year: {year}, Month: {month:02d}")
    print(f"Sources: {len(config['sources'])}")
    print()

    conn = None
    temp_dirs = []
    stats = {
        "hutch": hutch,
        "sources_attempted": 0,
        "sources_succeeded": 0,
        "sources_failed": 0,
        "total_files_processed": 0,
        "total_files_skipped": 0,
        "total_errors_found": 0,
    }

    try:
        conn = init_database(db_path, cache_mb=cache_mb)
        start_time = time.time()

        for source in config["sources"]:
            stats["sources_attempted"] += 1
            source_name = source["name"]
            source_type = source["type"]
            print(f"[{source_name}] type={source_type}")

            try:
                if source_type == "local":
                    files = collect_local_files(source, year, month)
                    temp_dir = None
                    display_paths = _build_display_paths(source, files, year, month)
                else:
                    password_file = os.environ.get("PSDEV_PASSWORD_FILE")
                    files, temp_dir = collect_remote_files(
                        source, year, month, hutch, db_path, password_file
                    )
                    if temp_dir:
                        temp_dirs.append(temp_dir)
                    display_paths = _build_display_paths(source, files, year, month)

                if not files:
                    print(f"  No files to ingest from {source_name}")
                    print()
                    continue

                result = ingest_files(
                    conn, files, year, month, hutch,
                    commit_interval=commit_interval,
                    display_paths=display_paths,
                )
                stats["total_files_processed"] += result["files_processed"]
                stats["total_files_skipped"] += result["files_skipped"]
                stats["total_errors_found"] += result["errors_found"]
                stats["sources_succeeded"] += 1

                print(f"  Processed: {result['files_processed']}, "
                      f"Skipped: {result['files_skipped']}, "
                      f"Errors: {result['errors_found']}")

            except Exception as e:
                print(f"  Error processing source '{source_name}': {e}")
                stats["sources_failed"] += 1

            print()

        duration = time.time() - start_time

        # Record ingestion run
        conn.execute("""
            INSERT INTO ingestion_runs (
                source_path, files_processed, files_skipped,
                errors_found, duration_seconds, status
            ) VALUES (?, ?, ?, ?, ?, ?)
        """, (
            f"config:{os.path.basename(config_path)} "
            f"sources:{stats['sources_succeeded']}/{stats['sources_attempted']}",
            stats["total_files_processed"],
            stats["total_files_skipped"],
            stats["total_errors_found"],
            duration,
            "success" if stats["sources_failed"] == 0 else "partial",
        ))
        conn.commit()

        print(f"Ingestion complete for {hutch}!")
        print(f"  Sources: {stats['sources_succeeded']}/{stats['sources_attempted']} succeeded")
        print(f"  Files processed: {stats['total_files_processed']}")
        print(f"  Files skipped:   {stats['total_files_skipped']}")
        print(f"  Errors found:    {stats['total_errors_found']}")
        print(f"  Duration:        {duration:.1f}s")

        return stats

    finally:
        # Always clean up temp dirs
        for td in temp_dirs:
            shutil.rmtree(td, ignore_errors=True)

        # Always close DB properly
        if conn:
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                pass
            conn.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Config-driven DAQ log ingestion",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
    python ingest_hutch.py configs/xpp.yaml --db daq_logs.db --year 2026 --month 4
    python ingest_hutch.py configs/tmo.yaml --db daq_logs.db
""",
    )
    parser.add_argument("config", help="Path to hutch YAML config file")
    parser.add_argument("--db", default="daq_logs.db",
                        help="SQLite database path (default: daq_logs.db)")
    parser.add_argument("--year", type=int, default=None,
                        help="Year (default: current year)")
    parser.add_argument("--month", type=int, default=None,
                        help="Month 1-12 (default: current month)")
    parser.add_argument("--commit-interval", type=int, default=100,
                        help="Commit every N files (default: 100)")
    parser.add_argument("--cache-mb", type=int, default=64,
                        help="SQLite cache size in MB (default: 64)")

    args = parser.parse_args()

    now = datetime.now()
    year = args.year if args.year is not None else now.year
    month = args.month if args.month is not None else now.month

    try:
        ingest_hutch(
            args.config, args.db, year, month,
            cache_mb=args.cache_mb,
            commit_interval=args.commit_interval,
        )
        return 0
    except ValueError as e:
        print(f"Configuration error: {e}")
        return 1
    except Exception as e:
        print(f"Fatal error: {e}")
        return 1


if __name__ == "__main__":
    exit(main())
