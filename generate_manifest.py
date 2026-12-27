#!/usr/bin/env python3
"""
Generate manifest.json for the enrollment dashboard.

Discovers snapshot files in the specified data directory and writes
<data_dir>/manifest.json listing each snapshot with its date, part-of-term,
source file, and any required content filter. Preserves custom top-level
manifest fields (goals, etc.) across regenerations.

v4 (2026-12-17): Added support for timestamped filenames, needed for the
twice-daily Spring 2027 automation. The scraper now optionally stamps
_HHMM onto the filename (America/New_York) in addition to _MMDDYY, so
multiple scrapes per day produce distinct files:
    27SPR_Course_Enrollment_Report_121826_0617.xlsx  (morning)
    27SPR_Course_Enrollment_Report_121826_1747.xlsx  (evening)
The parser recognizes both the timestamped and date-only patterns. Date-
only files still work exactly as before — Laura's manual uploads and
Fall's historical archive are unaffected. Timestamped snapshots carry a
new 'time' field ('HH:MM') and a time-aware id ('YYYY-MM-DD-HHMM-POT')
so the dashboard can order and address them intraday.

v3 (2026-10-26): Added support for single-session terms (Winterim, Summer-
single). The bare term code in the Term column previously always mapped to
the '15W' POT (the Fall/Spring convention). For a single-session term like
Winterim 2027, there is no 15W — the only POT is 'FULL'. Winterim's season
code is 'WN', which is added to SINGLE_SESSION_TERMS below. Any file whose
Term column equals the bare term code (e.g. '27WN') is now mapped to
'FULL' instead of '15W' for these terms.

v2 (2026-10-26): Added defensive abort when protected top-level fields would
be lost in regeneration. See PROTECTED_FIELDS below. If an existing manifest
has 'goals', 'census', 'pot_dates', 'term_label', 'term_start', or 'term_end'
and the new write would drop them (because they weren't present in the file
the script actually read from disk at run time), the script now aborts with
a loud error and writes nothing. To intentionally remove a protected field,
pass --allow-field-removal.

Usage:
    python3 generate_manifest.py --data-dir data/26FA
    python3 generate_manifest.py --data-dir data/27WN
    python3 generate_manifest.py --data-dir data/27SP
    python3 generate_manifest.py --data-dir data/26FA --allow-field-removal
"""

import argparse
import json
import pathlib
import re
import sys
from datetime import date, datetime, timezone

import pandas as pd


# ==============================================================================
# FEATURE FLAG
# ==============================================================================
ENABLE_COMBINED_FILES = True


# ==============================================================================
# SINGLE-SESSION TERMS (v3)
# ==============================================================================
# Terms whose season code identifies a single-session term — no POTs, one
# session only. For these terms, the bare term code (e.g. '27WN') maps to
# the sentinel POT 'FULL' instead of '15W'. Winterim uses 'WN'. Future
# "Summer single" or other compressed terms can be added here.
#
# Fall and Spring are NOT single-session; they have 15W/11W/7A/7B POTs.
SINGLE_SESSION_TERMS = {'WN'}


# ==============================================================================
# PROTECTED FIELDS (v2 safety net)
# ==============================================================================
# Top-level manifest fields that should never silently disappear across a
# regeneration. If the existing manifest had any of these and the preservation
# logic would strip them, the script aborts. See defensive abort in
# write_manifest(). This specifically guards against races and stale reads
# that previously corrupted manifests silently.
PROTECTED_FIELDS = {
    'goals',
    'census',
    'pot_dates',
    'term_label',
    'term_start',
    'term_end',
}


# ==============================================================================
# CONFIGURATION
# ==============================================================================
POT_SUBFOLDERS = ['15W', '11W', '7A', '7B']
SHEET_NAMES = ['Individual Sects All', 'Query result']


def is_single_session_term(term_code):
    """
    True if the term's season code is in SINGLE_SESSION_TERMS. Season code
    is the last 2 characters of the term code (e.g. '27WN' → 'WN').
    """
    if len(term_code) < 2:
        return False
    return term_code[-2:].upper() in SINGLE_SESSION_TERMS


def build_config(term_code):
    """
    Build the term-specific patterns and mappings from a term code (e.g. '26FA').

    v3: For single-session terms (Winterim, etc.), the bare term code maps to
    'FULL' instead of '15W'. Multi-POT terms (Fall, Spring) keep the '15W'
    default for the bare term code.
    """
    escaped = re.escape(term_code)
    single_session = is_single_session_term(term_code)
    default_pot = 'FULL' if single_session else '15W'

    return {
        'term_code': term_code,
        'is_single_session': single_session,
        # Combined-file prefix — e.g. 26FAR_, 27WNR_, 27SPR_ (Colleague's
        # naming for the report-style query that returns all POTs in one file).
        'combined_pattern': re.compile(rf'^{escaped}R[_ ]', re.IGNORECASE),
        # Filename prefix → POT for loose per-POT files. Order matters:
        # more-specific patterns are checked first so '26FA11_' doesn't
        # match '26FA_' by accident.
        'individual_prefix_map': [
            ('11W', re.compile(rf'^{escaped}11[_ ]', re.IGNORECASE)),
            ('7A',  re.compile(rf'^{escaped}7A[_ ]', re.IGNORECASE)),
            ('7B',  re.compile(rf'^{escaped}7B[_ ]', re.IGNORECASE)),
            (default_pot, re.compile(rf'^{escaped}[_ ]', re.IGNORECASE)),
        ],
        # Term column values → POT identifier. Used to split combined rows.
        # For single-session terms, the bare term code maps to FULL. The
        # suffix mappings (11, 7A, 7B) are still defined for safety but
        # should never be present in a single-session term's data.
        'term_to_pot': {
            term_code:         default_pot,
            f'{term_code}11':  '11W',
            f'{term_code}7A':  '7A',
            f'{term_code}7B':  '7B',
        },
    }


# ==============================================================================
# FILENAME PARSING
# ==============================================================================
def parse_date_from_filename(filename):
    """
    Extract date (and optional time) from a snapshot filename.

    Recognizes two patterns, checked in order:
      1. Timestamped (v4):  ..._MMDDYY_HHMM.xlsx
      2. Date-only:         ..._MMDDYY.xlsx  (also accepts a space before)

    Returns a (date, time_str) tuple:
      - date: a datetime.date, or None if no match
      - time_str: 'HH:MM' if the timestamped pattern matched, else None
    """
    # Timestamped: _MMDDYY_HHMM.xlsx (new in v4 for twice-daily Spring)
    m = re.search(
        r'[_ ](\d{2})(\d{2})(\d{2})_(\d{2})(\d{2})\.xlsx?$',
        filename,
        re.IGNORECASE,
    )
    if m:
        mm, dd, yy, hh, mi = m.groups()
        try:
            d = date(2000 + int(yy), int(mm), int(dd))
            # Validate hours/minutes are in-range before accepting the match.
            # An out-of-range time just means this isn't actually a
            # timestamped file — fall through to the date-only pattern.
            if 0 <= int(hh) <= 23 and 0 <= int(mi) <= 59:
                return d, f"{hh}:{mi}"
        except ValueError:
            pass

    # Date-only: _MMDDYY.xlsx or ' MMDDYY.xlsx' (space-separated)
    m = re.search(
        r'[_ ](\d{2})(\d{2})(\d{2})\.xlsx?$',
        filename,
        re.IGNORECASE,
    )
    if m:
        mm, dd, yy = m.groups()
        try:
            return date(2000 + int(yy), int(mm), int(dd)), None
        except ValueError:
            return None, None

    return None, None


def detect_individual_pot_from_filename(filename, config):
    """Detect POT from a per-POT filename prefix. Returns POT string or None."""
    if config['combined_pattern'].match(filename):
        return None
    for pot, pattern in config['individual_prefix_map']:
        if pattern.match(filename):
            return pot
    return None


def is_combined_file(filename, config):
    return bool(config['combined_pattern'].match(filename))


def _make_snapshot_id(date_iso, time_str, pot):
    """
    Build a unique snapshot id.

    For date-only snapshots the id is the historical 'YYYY-MM-DD-POT' form,
    preserving backward compat with the dashboard. For timestamped snapshots
    (v4), the HHMM is inserted so morning and evening snapshots on the same
    date have distinct ids: 'YYYY-MM-DD-HHMM-POT'.
    """
    if time_str:
        return f"{date_iso}-{time_str.replace(':', '')}-{pot}"
    return f"{date_iso}-{pot}"


# ==============================================================================
# FILE READING
# ==============================================================================
def read_sheet(path):
    """
    Read the appropriate sheet from an xlsx file. Tries known sheet names in
    order. Raises RuntimeError if none present.
    """
    xls = pd.ExcelFile(path)
    for name in SHEET_NAMES:
        if name in xls.sheet_names:
            return pd.read_excel(path, sheet_name=name), name
    raise RuntimeError(
        f"{path.name}: no recognized sheet found. "
        f"Sheets present: {xls.sheet_names}. "
        f"Expected one of: {SHEET_NAMES}."
    )


# ==============================================================================
# DISCOVERY
# ==============================================================================
def discover_individual_snapshots(data_root, config):
    """
    Find per-POT files in subfolders or loose in data_root. Returns a list of
    dicts: {'file': relpath_from_data_root, 'date': date, 'time': str|None,
    'pot': pot_code}. Subfolder-based discovery is preferred over prefix-based
    for loose files.
    """
    results = []
    seen_paths = set()

    for pot in POT_SUBFOLDERS:
        pot_dir = data_root / pot
        if not pot_dir.exists():
            continue
        for xlsx_path in sorted(pot_dir.glob('*.xlsx')):
            date_val, time_val = parse_date_from_filename(xlsx_path.name)
            if not date_val:
                print(f"  WARNING: could not parse date from {pot}/{xlsx_path.name} — skipping",
                      file=sys.stderr)
                continue
            rel = f"{pot}/{xlsx_path.name}"
            results.append({'file': rel, 'date': date_val, 'time': time_val, 'pot': pot})
            seen_paths.add(xlsx_path.resolve())

    for xlsx_path in sorted(data_root.glob('*.xlsx')):
        if xlsx_path.resolve() in seen_paths:
            continue
        if is_combined_file(xlsx_path.name, config):
            continue
        pot = detect_individual_pot_from_filename(xlsx_path.name, config)
        if not pot:
            print(f"  WARNING: could not detect POT from loose file {xlsx_path.name} — skipping",
                  file=sys.stderr)
            continue
        date_val, time_val = parse_date_from_filename(xlsx_path.name)
        if not date_val:
            print(f"  WARNING: could not parse date from {xlsx_path.name} — skipping",
                  file=sys.stderr)
            continue
        results.append({'file': xlsx_path.name, 'date': date_val, 'time': time_val, 'pot': pot})

    return results


def discover_combined_snapshots(data_root, config):
    """
    Find combined files in data_root. Reads each to determine which POTs are
    present via the Term column. Returns a list of dicts:
      {'file': filename, 'date': date, 'time': str|None,
       'pot_map': {pot: term_value, ...}}
    """
    if not ENABLE_COMBINED_FILES:
        return []

    results = []
    for xlsx_path in sorted(data_root.glob('*.xlsx')):
        if not is_combined_file(xlsx_path.name, config):
            continue

        date_val, time_val = parse_date_from_filename(xlsx_path.name)
        if not date_val:
            print(f"  WARNING: could not parse date from combined file {xlsx_path.name} — skipping",
                  file=sys.stderr)
            continue

        try:
            df, _sheet_used = read_sheet(xlsx_path)
        except RuntimeError as e:
            print(f"  WARNING: {e} — skipping", file=sys.stderr)
            continue

        if 'Term' not in df.columns:
            print(f"  WARNING: combined file {xlsx_path.name} has no 'Term' column — skipping",
                  file=sys.stderr)
            continue

        term_values = set(df['Term'].astype(str).dropna().unique())
        pot_map = {}
        unrecognized = []
        for term_val in term_values:
            pot = config['term_to_pot'].get(term_val)
            if pot:
                pot_map.setdefault(pot, term_val)
            else:
                unrecognized.append(term_val)

        if unrecognized:
            print(f"  NOTE: combined file {xlsx_path.name} has unrecognized Term values: "
                  f"{sorted(unrecognized)} — those rows will be dropped",
                  file=sys.stderr)

        if not pot_map:
            print(f"  WARNING: combined file {xlsx_path.name} has no recognized POTs — skipping",
                  file=sys.stderr)
            continue

        results.append({
            'file': xlsx_path.name,
            'date': date_val,
            'time': time_val,
            'pot_map': pot_map,
        })

    return results


# ==============================================================================
# MANIFEST BUILD
# ==============================================================================
def build_snapshot_entries(individual, combined):
    """
    Merge individual and combined snapshot descriptors into a single sorted
    snapshot list. Collision policy: for any (date, pot) also covered by a
    combined file (of any time-of-day), the combined entry wins and the
    individual entry is silently dropped. Multiple combined files for the
    same (date, pot) at different times are all kept — that's the twice-
    daily case.

    v4: snapshot entries now carry a 'time' field (HH:MM) when their source
    filename included one. Sort order is (date, time-asc, pot) with date-only
    entries sorting first within their date.
    """
    snapshots = []

    combined_coverage = set()
    for c in combined:
        for pot in c['pot_map']:
            combined_coverage.add((c['date'].isoformat(), pot))

    for c in combined:
        for pot, term_val in sorted(c['pot_map'].items()):
            entry = {
                'id': _make_snapshot_id(c['date'].isoformat(), c.get('time'), pot),
                'date': c['date'].isoformat(),
                'part_of_term': pot,
                'file': c['file'],
                'pot_term_filter': term_val,
            }
            if c.get('time'):
                entry['time'] = c['time']
            snapshots.append(entry)

    dropped_by_collision = 0
    for i in individual:
        key = (i['date'].isoformat(), i['pot'])
        if key in combined_coverage:
            dropped_by_collision += 1
            continue
        entry = {
            'id': _make_snapshot_id(i['date'].isoformat(), i.get('time'), i['pot']),
            'date': i['date'].isoformat(),
            'part_of_term': i['pot'],
            'file': i['file'],
        }
        if i.get('time'):
            entry['time'] = i['time']
        snapshots.append(entry)

    # Sort (date, time, pot). Empty string sorts before any 'HH:MM', so
    # date-only entries land first within their date. Within a date, this
    # gives chronological order: Laura's upload (if any) → morning scrape →
    # evening scrape.
    snapshots.sort(key=lambda s: (s['date'], s.get('time') or '', s['part_of_term']))
    return snapshots, dropped_by_collision


def load_existing_manifest(manifest_path):
    """Return the previous manifest's contents as a dict, or {} if none."""
    if not manifest_path.exists():
        return {}
    try:
        with open(manifest_path, 'r') as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        print(f"  WARNING: could not read existing manifest ({e}) — regenerating from scratch",
              file=sys.stderr)
        return {}


def write_manifest(data_root, term_code, snapshots, allow_field_removal=False):
    """
    Assemble and write the manifest, preserving custom top-level fields.

    v2 (2026-10-26): defensive abort. If the existing manifest had any of the
    PROTECTED_FIELDS (goals, census, pot_dates, term dates/label) and the
    newly-computed preserved set has lost them, abort with a loud error and
    write nothing. This prevents silent data loss when a race condition or
    stale read makes the existing manifest look stripped at run time.

    Pass allow_field_removal=True to override (needed only if you deliberately
    want to remove a protected field).
    """
    manifest_path = data_root / 'manifest.json'
    existing = load_existing_manifest(manifest_path)

    auto_generated_keys = {'term', 'updated', 'snapshots'}
    preserved = {k: v for k, v in existing.items() if k not in auto_generated_keys}

    # Defensive abort — see docstring and PROTECTED_FIELDS comment above.
    existing_protected = {k for k in existing.keys() if k in PROTECTED_FIELDS}
    preserved_protected = {k for k in preserved.keys() if k in PROTECTED_FIELDS}
    missing = existing_protected - preserved_protected

    if missing and not allow_field_removal:
        print(
            f"\n*** ABORT: refusing to strip protected fields from {manifest_path} ***\n"
            f"The existing manifest had protected fields: {sorted(existing_protected)}\n"
            f"The regeneration would preserve: {sorted(preserved_protected)}\n"
            f"That would silently drop: {sorted(missing)}\n"
            f"\n"
            f"This usually means a race condition or stale read corrupted the existing\n"
            f"manifest, or the manifest was overwritten by an incomplete edit. The\n"
            f"script is refusing to write to prevent data loss. Nothing has changed.\n"
            f"\n"
            f"To proceed:\n"
            f"  1. Inspect {manifest_path} and verify it has all expected fields.\n"
            f"  2. If fields are legitimately missing, restore them and re-run.\n"
            f"  3. If you really do want to remove the fields, re-run with\n"
            f"     --allow-field-removal.\n",
            file=sys.stderr,
        )
        return None

    manifest = {
        'term': term_code,
        'updated': datetime.now(timezone.utc).isoformat(),
        **preserved,
        'snapshots': snapshots,
    }

    with open(manifest_path, 'w') as f:
        json.dump(manifest, f, indent=2)
        f.write('\n')

    return manifest_path


# ==============================================================================
# MAIN
# ==============================================================================
def main():
    parser = argparse.ArgumentParser(
        description="Generate manifest.json for an enrollment dashboard term folder."
    )
    parser.add_argument(
        '--data-dir', type=pathlib.Path, required=True,
        help='Path to the term data folder (e.g. data/26FA)',
    )
    parser.add_argument(
        '--allow-field-removal', action='store_true',
        help='Override the defensive abort when protected fields would be stripped.',
    )
    args = parser.parse_args()

    data_root = args.data_dir
    if not data_root.exists():
        print(f"ERROR: {data_root} does not exist", file=sys.stderr)
        return 1
    if not data_root.is_dir():
        print(f"ERROR: {data_root} is not a directory", file=sys.stderr)
        return 1

    term_code = data_root.name
    config = build_config(term_code)

    print(f"Scanning {data_root} (term: {term_code})...")
    print(f"  Combined-file support: {'ENABLED' if ENABLE_COMBINED_FILES else 'DISABLED'}")
    print(f"  Single-session term: {'YES (bare term → FULL)' if config['is_single_session'] else 'NO (bare term → 15W)'}")
    print(f"  Protected fields: {sorted(PROTECTED_FIELDS)}")
    if args.allow_field_removal:
        print(f"  Field-removal override: ENABLED")

    individual = discover_individual_snapshots(data_root, config)
    combined = discover_combined_snapshots(data_root, config)

    snapshots, dropped_by_collision = build_snapshot_entries(individual, combined)

    manifest_path = write_manifest(
        data_root, term_code, snapshots,
        allow_field_removal=args.allow_field_removal,
    )

    if manifest_path is None:
        return 1

    combined_entries = sum(1 for s in snapshots if 'pot_term_filter' in s)
    individual_entries = len(snapshots) - combined_entries
    timestamped_entries = sum(1 for s in snapshots if 'time' in s)

    print(f"Wrote {manifest_path}")
    print(f"  {len(snapshots)} snapshot entries total")
    print(f"    from combined files:   {combined_entries}")
    print(f"    from individual files: {individual_entries}")
    print(f"    with intraday timestamp (v4): {timestamped_entries}")
    if dropped_by_collision:
        print(f"  {dropped_by_collision} individual entries dropped due to collision with combined files")
    if combined:
        print(f"  {len(combined)} combined source file(s) scanned")

    return 0


if __name__ == '__main__':
    sys.exit(main())
