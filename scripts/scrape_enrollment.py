#!/usr/bin/env python3
"""
scrape_enrollment.py — Daily enrollment snapshot generator.

Fetches section enrollment data from Brookdale's Colleague Self-Service
course search and writes a combined xlsx to data/<TERM>/<TERM>R_Course_
Enrollment_Report_<MMDDYY>.xlsx matching the format the dashboard pipeline
already ingests.

How it works:
  1. GET the SearchResult page to establish a session cookie
     (.ColleagueSelfServiceAntiforgery) and extract the antiforgery token
     from the hidden __RequestVerificationToken form field.
  2. For each POT in the term family, POST paged search queries carrying
     the cookie plus the token as the '__RequestVerificationToken' header.
  3. Flatten the returned JSON into the dashboard's column format and
     write one combined xlsx for the whole term family (all POTs in one
     file, split later by the manifest generator via the Term column).

Usage (local test):
  python3 scrape_enrollment.py --term 26FA --data-dir data
  python3 scrape_enrollment.py --term 27SP --date 120826

The GitHub Action calls it with just --term; --date defaults to today in
America/New_York (so the stamp matches the institutional calendar even
though the Actions runner's clock is UTC).
"""

import argparse
import datetime as dt
import re
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import openpyxl
import requests


BASE = "https://brookdalecc-ss.colleague.elluciancloud.com"
TOKEN_PAGE_URL = f"{BASE}/Student/Courses/SearchResult"
POST_URL = f"{BASE}/Student/Courses/PostSearchCriteria"
TOKEN_HEADER = "__RequestVerificationToken"

# POT codes per term family. Keys are the term code the scraper accepts via
# --term; the lists are the Colleague Term values to pull. Values show up
# in the Term column of the output file and the manifest generator splits
# on them.
POT_CODES = {
    "26FA": ["26FA", "26FA11", "26FA7A", "26FA7B"],
    "27WN": ["27WN"],
    "27SP": ["27SP", "27SP11", "27SP7A", "27SP7B"],
}

# Output columns, matching the dashboard-expected simplified format
# (dashboard's v5.33.7 normalizeRawRow handles this layout).
#
# "Course Credit" — per-section credit value (e.g. 3.0 for a 3-credit
# course). Added 2026-12-17 after noticing the dashboard's CR column was
# displaying 0 for all scraped sections. The scraper was computing
# "Total Student Credit Hours" (enrolled × credit) correctly, but the
# dashboard reads per-section credits from a separate "Course Credit"
# column that was missing from scraper output. Laura's manual uploads
# always had both columns.
#
# "Section Start Time" — meeting time for the section, e.g. "9:00 AM-
# 10:15 AM". Renamed 2026-12-18 from "Section Times" after sections
# showed TBA in the dashboard despite having times in the scraped file.
# The dashboard reads r['Section Start Time'] exactly; the earlier
# "Section Times" header didn't match so the dashboard fell through
# to its TBA default. Laura's uploads use "Section Start Time".
COLUMNS = [
    "Term", "Course", "Course Title", "Capacity", "Enrolled Students",
    "Avail Seats", "Wait List", "Course Credit", "Total Student Credit Hours",
    "Instructor", "Meeting Days", "Section Start Time", "Location", "Room", "Mode",

]

# Colleague Days integers to compact day abbreviations.
# 0=Sun ... 6=Sat.
DAY_MAP = {0: "SU", 1: "M", 2: "T", 3: "W", 4: "TH", 5: "F", 6: "S"}

# Location codes that indicate the section is online-only (influences Mode).
ONLINE_LOCS = {"DE", "ONLH", "ORLV"}

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# Retry parameters for a page fetch that transient-errors.
MAX_RETRIES = 3
RETRY_DELAY_SECS = 2

# Small delay between page fetches so we're a polite scraper.
PAGE_DELAY_SECS = 0.25


# ------------------------------------------------------------------------
# Session / CSRF handshake
# ------------------------------------------------------------------------
def establish_session():
    """
    GET the SearchResult page and extract the antiforgery token.
    Returns (requests.Session, token_string).
    """
    s = requests.Session()
    s.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    })
    r = s.get(TOKEN_PAGE_URL, timeout=60)
    r.raise_for_status()

    m = re.search(
        r'name="__RequestVerificationToken"\s+[^>]*value="([^"]+)"', r.text)
    if not m:
        raise RuntimeError(
            f"Could not find __RequestVerificationToken on {TOKEN_PAGE_URL} "
            f"(response was {len(r.content)} bytes). Colleague may have "
            f"changed its login/token pattern.")
    return s, m.group(1)


# ------------------------------------------------------------------------
# Search request body
# ------------------------------------------------------------------------
def build_body(term_code, page):
    """
    The body matches a normal browser search: this specific term, this
    page, no subject filter, 30 sections per page.
    """
    return {
        "keyword": None, "terms": [term_code], "requirement": None,
        "subrequirement": None, "courseIds": None, "sectionIds": None,
        "requirementText": None, "subrequirementText": "", "group": None,
        "startTime": None, "endTime": None, "openSections": None,
        "subjects": [], "academicLevels": [], "courseLevels": [],
        "synonyms": [], "courseTypes": [], "topicCodes": [], "days": [],
        "locations": [], "faculty": [], "onlineCategories": None,
        "keywordComponents": [], "startDate": None, "endDate": None,
        "startsAtTime": None, "endsByTime": None, "pageNumber": page,
        "sortOn": "SectionName", "sortDirection": "Ascending",
        "subjectsBadge": [], "locationsBadge": [], "termFiltersBadge": [],
        "daysBadge": [], "facultyBadge": [], "academicLevelsBadge": [],
        "courseLevelsBadge": [], "courseTypesBadge": [], "topicCodesBadge": [],
        "onlineCategoriesBadge": [], "openSectionsBadge": "",
        "openAndWaitlistedSectionsBadge": "", "subRequirementText": None,
        "quantityPerPage": 30, "openAndWaitlistedSections": None,
        "searchResultsView": "SectionListing",
    }


def post_page(session, token, term_code, page):
    """
    POST one page of a search. Returns the parsed JSON dict.
    Raises on HTTP error or non-JSON response.
    """
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": TOKEN_PAGE_URL,
        "Origin": BASE,
        TOKEN_HEADER: token,
    }
    r = session.post(POST_URL, json=build_body(term_code, page),
                     headers=headers, timeout=60, allow_redirects=False)
    r.raise_for_status()
    return r.json()


def post_page_with_retry(session, token, term_code, page):
    """
    POST a single page with retry on transient failure. If the error is
    a 400 antiforgery rejection (session expired), refresh the token once.
    """
    last_err = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            return post_page(session, token, term_code, page), session, token
        except requests.exceptions.HTTPError as e:
            last_err = e
            status = e.response.status_code if e.response is not None else None
            if status == 400 and attempt == 1:
                # Refresh the session + token once and retry
                print(f"    (400 — refreshing session)")
                session, token = establish_session()
                continue
            if status and 500 <= status < 600:
                print(f"    ({status} — attempt {attempt}/{MAX_RETRIES})")
                time.sleep(RETRY_DELAY_SECS * attempt)
                continue
            raise
        except (requests.exceptions.ConnectionError,
                requests.exceptions.Timeout) as e:
            last_err = e
            print(f"    (transient: {e} — attempt {attempt}/{MAX_RETRIES})")
            time.sleep(RETRY_DELAY_SECS * attempt)
    raise last_err


def fetch_all_pages(session, token, term_code):
    """
    Fetch every page of a POT. Returns (sections_list, total_items, session, token).
    session/token may have been refreshed during fetching and the caller
    should use the returned ones for subsequent POTs.
    """
    print(f"  [{term_code}] page 1...")
    page1, session, token = post_page_with_retry(session, token, term_code, 1)
    total_pages = page1.get("TotalPages") or 1
    total_items = page1.get("TotalItems") or 0
    sections = list(page1.get("Sections") or [])
    print(f"  [{term_code}] page 1/{total_pages} "
          f"({total_items} total items, {len(sections)} on page 1)")

    for page in range(2, total_pages + 1):
        time.sleep(PAGE_DELAY_SECS)
        data, session, token = post_page_with_retry(
            session, token, term_code, page)
        page_secs = data.get("Sections") or []
        sections.extend(page_secs)
        # Compact progress: don't print every page for big fetches
        if page % 10 == 0 or page == total_pages:
            print(f"  [{term_code}] page {page}/{total_pages} "
                  f"({len(sections)} cumulative)")

    print(f"  [{term_code}] done: {len(sections)} sections "
          f"(server reported {total_items})")
    return sections, total_items, session, token


# ------------------------------------------------------------------------
# Section -> row conversion
# ------------------------------------------------------------------------
def _format_time(raw_start):
    if not raw_start:
        return None
    try:
        hhmmss = raw_start.split("T")[1][:8]
        return dt.datetime.strptime(hhmmss, "%H:%M:%S")
    except Exception:
        return None


def _format_end_time(meeting, start_dt):
    """Derive local end time = local start + (EndTime - StartTime)."""
    if not start_dt:
        return None
    st, et = meeting.get("StartTime"), meeting.get("EndTime")
    if not (st and et):
        return None
    try:
        dur = dt.datetime.fromisoformat(et) - dt.datetime.fromisoformat(st)
        return start_dt + dur
    except Exception:
        return None


def _fmt_12h(d):
    return d.strftime("%I:%M %p").lstrip("0") if d else ""


def meetings_strings(section):
    """
    Produce three comma-joined strings for one section:
      section_times: e.g. "9:00 AM-10:15 AM, 1:30 PM-2:45 PM"
      days: e.g. "M W, T TH"
      rooms: e.g. "MAS 108, LAH 212"
    """
    pairs, days_list, rooms_list = [], [], []
    for m in (section.get("Meetings") or []):
        start_dt = _format_time(m.get("RawStartTime"))
        end_dt = _format_end_time(m, start_dt)
        s = _fmt_12h(start_dt)
        e = _fmt_12h(end_dt)
        if s and e:
            pairs.append(f"{s}-{e}")
        elif s:
            pairs.append(s)

        day_codes = m.get("Days") or []
        days_list.append(" ".join(DAY_MAP.get(d, "?") for d in day_codes))

        room = m.get("Room") or ""
        if room and room.strip("*"):
            rooms_list.append(room.replace("*", " ").strip())

    section_times = ", ".join(x for x in pairs if x)
    days = ", ".join(x for x in days_list if x)
    rooms = ", ".join(x for x in rooms_list if x)
    return section_times, days, rooms


def instructor_string(section):
    """Semicolon-joined faculty names, preferring FacultyDisplay."""
    faculty = section.get("FacultyDisplay") or []
    if not faculty:
        faculty = [
            i.get("FacultyName") or i.get("FacultyNameFull")
            for i in (section.get("InstructorDetails") or [])
            if (i.get("FacultyName") or i.get("FacultyNameFull"))
        ]
    if isinstance(faculty, list):
        return "; ".join(f for f in faculty if f)
    return faculty or ""


def mode_from_loc(code):
    """Best-effort modality tag — Online for DE/ONLH/ORLV, else Face-to-Face."""
    if not code:
        return ""
    return "Online" if code in ONLINE_LOCS else "Face-to-Face"


def extract_credits(s):
    """
    Pull the credit-hour value from a Colleague section. Colleague Self-
    Service uses varying field names across installations; try the most
    common candidates in priority order. Returns a float, or 0.0 if no
    credit value is found.

    Candidates checked:
      - MinimumCredits (original — many installations)
      - Credits (common alternate — Brookdale may use this)
      - CreditHours (less common)
      - Ceus (continuing education)
      - Course.MinimumCredits / Course.Credits (nested fallback)
    """
    for key in ("MinimumCredits", "Credits", "CreditHours", "Ceus"):
        v = s.get(key)
        if v not in (None, "", 0, 0.0):
            try:
                return float(v)
            except (ValueError, TypeError):
                pass

    # Nested fallback — some responses put credits inside a Course sub-object.
    course = s.get("Course") or {}
    if isinstance(course, dict):
        for key in ("MinimumCredits", "Credits", "CreditHours"):
            v = course.get(key)
            if v not in (None, "", 0, 0.0):
                try:
                    return float(v)
                except (ValueError, TypeError):
                    pass

    return 0.0


# Diagnostic — set via env var SCRAPE_DEBUG_FIELDS=1 to dump the field
# names on the first section with enrolled students, so we can see what
# Colleague actually returns if credits are missing.
_debug_dumped = False


def _maybe_dump_section_fields(s):
    global _debug_dumped
    import os
    if _debug_dumped or not os.environ.get("SCRAPE_DEBUG_FIELDS"):
        return
    if (s.get("Enrolled") or 0) <= 0:
        return  # wait for a section that definitely has credit-bearing students
    _debug_dumped = True
    import json
    print("\n[DEBUG] Dumping all top-level field names from first enrolled section:",
          file=sys.stderr)
    for k in sorted(s.keys()):
        v = s.get(k)
        preview = repr(v)[:80]
        print(f"  {k}: {preview}", file=sys.stderr)
    print(file=sys.stderr)


def section_to_row(s):
    """Flatten one Colleague section dict into the dashboard's column order."""
    _maybe_dump_section_fields(s)
    cap = s.get("Capacity") or 0
    enrolled = s.get("Enrolled") or 0
    credit = extract_credits(s)
    section_times, days, rooms = meetings_strings(s)
    return [
        s.get("TermId"),
        s.get("SectionNameDisplay"),
        s.get("SectionTitleDisplay") or s.get("Title"),
        cap,
        enrolled,
        s.get("Available"),
        s.get("Waitlisted"),
        credit,              # Course Credit (per-section)
        enrolled * credit,   # Total Student Credit Hours (SCH = enr × credit)
        instructor_string(s),
        days,
        section_times,
        s.get("LocationDisplay") or s.get("LocationCode") or "",
        rooms,
        mode_from_loc(s.get("LocationCode")),
    ]


# ------------------------------------------------------------------------
# Workbook writer
# ------------------------------------------------------------------------
def write_workbook(rows, out_path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Individual Sects All"
    ws.append(COLUMNS)
    for r in rows:
        ws.append(r)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)
    print(f"[write] {out_path}  ({len(rows)} sections)")


def today_stamp_et():
    """MMDDYY in America/New_York, regardless of host clock timezone."""
    return dt.datetime.now(ZoneInfo("America/New_York")).strftime("%m%d%y")


def now_stamp_et_with_time():
    """MMDDYY_HHMM in America/New_York. Use when multiple scrapes per day
    need distinct filenames (e.g., Spring's twice-daily automation)."""
    return dt.datetime.now(ZoneInfo("America/New_York")).strftime("%m%d%y_%H%M")


# ------------------------------------------------------------------------
# Main
# ------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(
        description="Scrape Brookdale enrollment data into the dashboard format.")
    ap.add_argument("--term", default="26FA", choices=list(POT_CODES.keys()),
                    help="Term family (default: 26FA)")
    ap.add_argument("--data-dir", default="data",
                    help="Root data directory (default: data)")
    ap.add_argument("--date", default=None,
                    help="MMDDYY stamp for the output filename "
                         "(default: today in America/New_York). Mutually "
                         "exclusive with --include-time.")
    ap.add_argument("--include-time", action="store_true",
                    help="Append _HHMM (America/New_York) to the filename "
                         "stamp so multiple scrapes on the same day produce "
                         "distinct files. Required when a term is scraped "
                         "more than once per day (e.g., Spring's AM + PM "
                         "automation). Default off preserves the historical "
                         "MMDDYY-only naming used for one-per-day scrapes "
                         "and for Laura's manual uploads.")
    ap.add_argument("--min-sections", type=int, default=100,
                    help="Abort if fewer than this many sections scraped "
                         "across all POTs (guards against partial captures)")
    args = ap.parse_args()

    fam = args.term
    pot_codes = POT_CODES[fam]

    print(f"[session] establishing CSRF handshake...")
    session, token = establish_session()
    print(f"[session] token acquired ({len(token)} chars)")

    all_sections = []
    totals_by_pot = {}
    for pot in pot_codes:
        print(f"\n[{pot}]")
        secs, total_items, session, token = fetch_all_pages(
            session, token, pot)
        totals_by_pot[pot] = (len(secs), total_items)
        all_sections.extend(secs)

    # Partial-scrape guard — don't overwrite a good snapshot with a bad one.
    if len(all_sections) < args.min_sections:
        print(f"\n[abort] only {len(all_sections)} sections across all POTs "
              f"— below --min-sections threshold {args.min_sections}. "
              f"Not writing file.", file=sys.stderr)
        return 1

    # Per-POT summary — chairs will want to see this in the Action log
    print(f"\n[summary] {fam}:")
    for pot, (got, total) in totals_by_pot.items():
        tag = "OK" if got == total else f"MISMATCH (got {got}, server said {total})"
        print(f"  {pot}: {got} sections [{tag}]")
    print(f"[summary] total across POTs: {len(all_sections)}")

    # Build rows and write workbook
    rows = [section_to_row(s) for s in all_sections]
    if args.date:
        stamp = args.date
    elif args.include_time:
        stamp = now_stamp_et_with_time()
    else:
        stamp = today_stamp_et()
    out_path = (Path(args.data_dir) / fam
                / f"{fam}R_Course_Enrollment_Report_{stamp}.xlsx")
    write_workbook(rows, out_path)

    return 0


if __name__ == "__main__":
    sys.exit(main())
