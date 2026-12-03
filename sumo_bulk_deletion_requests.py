#!/usr/bin/env python3
"""
Sumo Logic Bulk Deletion Request Creator

Runs a batching search through the Sumo Logic Search Job API (or loads a CSV
of batches exported earlier), then creates one deletion request per batch
through the Data Deletion Rules API, paced at one call every 5 seconds.

Any rows that fail to create are written to a new CSV in the same format
as the input so you can rerun just those.

Usage:
    python3 sumo_bulk_deletion_requests.py              # normal run
    python3 sumo_bulk_deletion_requests.py --dry-run    # run the search, build payloads, create nothing
    python3 sumo_bulk_deletion_requests.py --csv FILE   # skip the search, use a batches CSV
    python3 sumo_bulk_deletion_requests.py --check      # verify endpoint + auth, show an existing request

Credentials:
    Set SUMO_ACCESS_ID and SUMO_ACCESS_KEY as environment variables,
    or the script will prompt for them (the key is hidden while typing).

No third-party packages required (Python 3.8+).
"""

import argparse
import base64
import csv
import getpass
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo  # Python 3.9+
except ImportError:  # pragma: no cover
    ZoneInfo = None


# ---------------------------------------------------------------------------
# API CONFIG
# From the Sumo Logic OpenAPI spec, tag "dataDeletionRules" (Beta):
#   POST /api/v1/dataDeletionRules   createDataDeletionRule
#   GET  /api/v1/dataDeletionRules   listDeletionRules
# CreateDeletionRuleRequest fields: ruleName (1-127 chars), ruleReason (1-255),
# query (max 15000), startMillis, endMillis, byReceiptTime, timezone, parsingMode.
# ---------------------------------------------------------------------------
DELETION_RULES_PATH = "/api/v1/dataDeletionRules"
MAX_NAME_LEN = 127
MAX_REASON_LEN = 255
MAX_QUERY_LEN = 15000


def build_payload(name, reason, query, start_ms, end_ms, parsing_mode, by_receipt_time):
    """Create-request body (CreateDeletionRuleRequest)."""
    return {
        "ruleName": name,
        "ruleReason": reason,
        "query": query,
        "startMillis": start_ms,
        "endMillis": end_ms,
        "byReceiptTime": by_receipt_time,  # False = Message Time, True = Receipt Time
        "timezone": "UTC",                 # start/end are absolute epoch ms
        "parsingMode": parsing_mode,       # "AutoParse" or "Manual"
    }
# ---------------------------------------------------------------------------

DEPLOYMENTS = {
    "us1": "https://api.sumologic.com",
    "us2": "https://api.us2.sumologic.com",
    "eu":  "https://api.eu.sumologic.com",
    "de":  "https://api.de.sumologic.com",
    "ca":  "https://api.ca.sumologic.com",
    "au":  "https://api.au.sumologic.com",
    "ch":  "https://api.ch.sumologic.com",
    "jp":  "https://api.jp.sumologic.com",
    "kr":  "https://api.kr.sumologic.com",
    "fed": "https://api.fed.sumologic.com",
    "esc": "https://api.esc.sumologic.com",
}

REQUIRED_COLUMNS = ["batch_start", "batch_end", "batch_size", "max_hour"]
# Accepted alternate header names, mapped to the canonical column.
COLUMN_ALIASES = {"batch_msgs": "batch_size", "max_slice": "max_hour"}
SECONDS_BETWEEN_CREATES = 5
MAX_429_RETRIES = 3
# Documented per-request message limit. This only triggers a warning, it never
# blocks a row, because some orgs have a higher limit.
DOC_MESSAGE_LIMIT = 1_000_000

# ---------------------------------------------------------------------------
# Terminal helpers
# ---------------------------------------------------------------------------
USE_COLOR = sys.stdout.isatty() and (os.name != "nt" or bool(os.environ.get("WT_SESSION")))
RED, GREEN, YELLOW, BOLD, RESET = "\033[31m", "\033[32m", "\033[33m", "\033[1m", "\033[0m"


def c(text, color):
    return f"{color}{text}{RESET}" if USE_COLOR else text


def ask(prompt, default=None):
    while True:
        suffix = f" [{default}]" if default is not None else ""
        value = input(f"{prompt}{suffix}: ").strip()
        if value:
            return value
        if default is not None:
            return default
        print(c("  A value is required.", YELLOW))


def ask_choice(title, options, default_key):
    """options: dict key -> label. Returns the chosen key."""
    keys = list(options)
    if title:
        print(title)
    for i, k in enumerate(keys, 1):
        label = options[k] + (" (default)" if k == default_key else "")
        print(f"  {i}. {label}")
    while True:
        raw = input("Choose a number: ").strip()
        if not raw:
            return default_key
        if raw.isdigit() and 1 <= int(raw) <= len(keys):
            return keys[int(raw) - 1]
        print(c(f"  Enter a number from 1 to {len(keys)}.", YELLOW))


def ask_yes_no(prompt, default=False):
    d = "y/N" if not default else "Y/n"
    raw = input(f"{prompt} [{d}]: ").strip().lower()
    if not raw:
        return default
    return raw in ("y", "yes")


def heading(text):
    print()
    print(c(text, BOLD))


# ---------------------------------------------------------------------------
# Time parsing
# ---------------------------------------------------------------------------
def get_zone(name):
    if name.upper() in ("UTC", "Z", "GMT"):
        return timezone.utc
    if ZoneInfo is None:
        raise ValueError("Named time zones need Python 3.9+. Use UTC.")
    try:
        return ZoneInfo(name)
    except Exception:
        raise ValueError(
            f"Unknown time zone '{name}'. Use a name like UTC or America/New_York. "
            "If names like that also fail, run: pip install tzdata"
        )


def is_epoch(value):
    v = value.strip().replace(",", "")
    return v.lstrip("-").isdigit()


def to_epoch_ms(value, tz):
    """Accepts epoch seconds, epoch ms, or ISO 8601 (with or without offset)."""
    v = value.strip()
    if not v:
        raise ValueError("empty timestamp")
    if is_epoch(v):
        n = int(v.replace(",", ""))
        return n if n > 10_000_000_000 else n * 1000  # seconds -> ms
    iso = v.replace(" ", "T", 1)
    if iso.endswith("Z"):
        iso = iso[:-1] + "+00:00"
    dt = None
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%m/%d/%Y %H:%M:%S",
                    "%m/%d/%Y %I:%M:%S %p", "%Y-%m-%dT%H:%M"):
            try:
                dt = datetime.strptime(v, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        raise ValueError(f"unrecognized timestamp '{v}'")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return int(dt.timestamp() * 1000)


def fmt_ms(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def parse_int(value):
    try:
        return int(float(str(value).replace(",", "").strip()))
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------
def load_csv(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise SystemExit(c("The CSV has no header row.", RED))
        original_fields = list(reader.fieldnames)
        rows = []
        for raw in reader:
            row = {}
            for k, v in raw.items():
                if k is None:
                    continue
                key = k.strip().lower()
                key = COLUMN_ALIASES.get(key, key)
                row[key] = (v or "").strip()
            if any(row.values()):
                rows.append((raw, row))
    present = {COLUMN_ALIASES.get(f.strip().lower(), f.strip().lower()) for f in original_fields}
    missing = [col for col in REQUIRED_COLUMNS if col not in present]
    if missing:
        raise SystemExit(c(
            f"The CSV is missing column(s): {', '.join(missing)}.\n"
            f"Columns found: {', '.join(original_fields)}\n"
            f"Required: {', '.join(REQUIRED_COLUMNS)} "
            f"(batch_msgs is accepted for batch_size).", RED))
    if not rows:
        raise SystemExit(c("The CSV has no data rows.", RED))
    return original_fields, rows


def write_failed_csv(src_path, fieldnames, raw_rows):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = Path(src_path).with_name(f"{Path(src_path).stem}_FAILED_{stamp}.csv")
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        for r in raw_rows:
            w.writerow(r)
    return out


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
# The Search Job API requires the session cookies from the create call on later calls.
OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def api_call(base_url, method, path, access_id, access_key, body=None):
    token = base64.b64encode(f"{access_id}:{access_key}".encode()).decode()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base_url + path, data=data, method=method)
    req.add_header("Authorization", f"Basic {token}")
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with OPENER.open(req, timeout=120) as resp:
            text = resp.read().decode("utf-8", "replace")
            return resp.status, text, resp.headers
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace") if e.fp else ""
        return e.code, text, e.headers
    except urllib.error.URLError as e:
        return None, f"Connection error: {e.reason}", {}
    except (OSError, ValueError) as e:  # dropped connections, timeouts
        return None, f"Connection error: {e}", {}


def error_summary(text):
    try:
        body = json.loads(text)
    except (ValueError, TypeError):
        return (text or "").strip()[:500]
    if isinstance(body, dict) and isinstance(body.get("errors"), list):
        parts = []
        for e in body["errors"]:
            parts.append(" ".join(str(x) for x in (e.get("code"), e.get("message"), e.get("detail")) if x))
        return "; ".join(parts)[:500]
    return json.dumps(body)[:500]


def create_with_retry(base_url, access_id, access_key, payload):
    attempt = 0
    while True:
        status, text, headers = api_call(base_url, "POST", DELETION_RULES_PATH, access_id, access_key, payload)
        if status == 429 and attempt < MAX_429_RETRIES:
            attempt += 1
            retry_after = parse_int((headers or {}).get("Retry-After")) or (10 * attempt)
            print(c(f"    Rate limited (429). Waiting {retry_after}s, retry {attempt}/{MAX_429_RETRIES}.", YELLOW))
            time.sleep(retry_after)
            continue
        return status, text


# ---------------------------------------------------------------------------
# Setup prompts
# ---------------------------------------------------------------------------
def choose_deployment():
    keys = list(DEPLOYMENTS)
    heading("Deployment")
    print("Pick the deployment your org is on. Your login URL tells you:")
    print("  service.sumologic.com = us1, service.us2.sumologic.com = us2, and so on.")
    for i, k in enumerate(keys, 1):
        print(f"  {i:>2}. {k:<4} {DEPLOYMENTS[k]}")
    while True:
        raw = input("Choose a number or name: ").strip().lower()
        if raw in DEPLOYMENTS:
            return DEPLOYMENTS[raw]
        if raw.isdigit() and 1 <= int(raw) <= len(keys):
            return DEPLOYMENTS[keys[int(raw) - 1]]
        print(c("  Not a valid choice.", YELLOW))


def get_credentials():
    access_id = os.environ.get("SUMO_ACCESS_ID", "").strip()
    access_key = os.environ.get("SUMO_ACCESS_KEY", "").strip()
    if access_id and access_key:
        print("Using SUMO_ACCESS_ID and SUMO_ACCESS_KEY from the environment.")
        return access_id, access_key
    heading("API credentials")
    if not access_id:
        access_id = ask("Access ID")
    if not access_key:
        while not access_key:
            access_key = getpass.getpass("Access Key (hidden): ").strip()
    return access_id, access_key


# ---------------------------------------------------------------------------
# --check
# ---------------------------------------------------------------------------
def run_check():
    base_url = choose_deployment()
    access_id, access_key = get_credentials()
    print(f"\nCalling GET {base_url}{DELETION_RULES_PATH} ...")
    status, text, _ = api_call(base_url, "GET", DELETION_RULES_PATH + "?limit=1", access_id, access_key)
    if status == 200:
        print(c("Endpoint and credentials work.", GREEN))
        try:
            body = json.loads(text)
        except ValueError:
            body = None
        items = body.get("deletionRulesList") if isinstance(body, dict) else None
        if items:
            print("\nAn existing deletion request in this org:")
            print(json.dumps(items[0], indent=2))
        else:
            print("No existing deletion requests were returned.")
        return 0
    print(c(f"HTTP {status}: {error_summary(text)}", RED))
    if status in (401, 403):
        print("Check the access ID and key, and that the key's role has Manage Deletion Requests.")
    if status == 404:
        if "api_not_enabled" in (text or ""):
            print("Data deletion isn't enabled for this org yet.")
        else:
            print("Endpoint not found. Check that the right deployment was selected.")
    return 1


# ---------------------------------------------------------------------------
# Batching search (Search Job API)
# ---------------------------------------------------------------------------
SEARCH_JOBS_PATH = "/api/v1/search/jobs"
SLICES = {"1s": 1000, "1m": 60000, "1h": 3600000}
DEFAULT_BATCH_SIZE = 900_000  # 10% under the documented 1,000,000 limit
SEARCH_POLL_SECONDS = 5

BATCH_QUERY_TEMPLATE = """{filter}
| timeslice {slice}
| count by _timeslice
| sort by _timeslice asc
| accum _count as running_total
| floor((running_total - _count) / {batch_size}) as batch
| min(_timeslice) as batch_start_ms, max(_timeslice) as last_slice_ms, sum(_count) as batch_size, max(_count) as max_hour by batch
| last_slice_ms + {slice_ms} as batch_end_ms
| formatDate(toLong(batch_start_ms), "yyyy-MM-dd'T'HH:mm:ss'Z'", "UTC") as batch_start
| formatDate(toLong(batch_end_ms), "yyyy-MM-dd'T'HH:mm:ss'Z'", "UTC") as batch_end
| fields batch, batch_start, batch_end, batch_size, max_hour
| sort by batch asc"""

BATCH_FIELDS = ["batch", "batch_start", "batch_end", "batch_size", "max_hour"]
RELATIVE_UNITS = {"m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 604_800_000}


NAIVE_FORMATS = (
    "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y",
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d",
)


def parse_time_input(value, now_ms):
    """Returns epoch ms (int) for 'now', relative values (-30m, -24h, -7d, -2w), epoch values and
    timestamps with an offset or Z. Returns a naive datetime for times with no zone, such as
    11/29/2026 7:13:01 AM, so the caller can apply the time zone the user picks."""
    v = " ".join(value.strip().split())
    low = v.lower()
    if low == "now":
        return now_ms
    m = re.fullmatch(r"-(\d+)\s*([mhdw])", low)
    if m:
        return now_ms - int(m.group(1)) * RELATIVE_UNITS[m.group(2)]
    if is_epoch(v):
        return to_epoch_ms(v, timezone.utc)
    for fmt in NAIVE_FORMATS:
        try:
            return datetime.strptime(v.upper() if "%p" in fmt else v, fmt)
        except ValueError:
            continue
    try:
        iso = v[:-1] + "+00:00" if v.upper().endswith("Z") else v
        dt = datetime.fromisoformat(iso.replace(" ", "T", 1))
    except ValueError:
        raise ValueError(f"Couldn't read '{value.strip()}'. Try 11/29/2026 7:13:01 AM, "
                         "2026-11-29T12:13:01Z, or -24h.")
    if dt.tzinfo is None:
        return dt
    return int(dt.timestamp() * 1000)


def naive_to_ms(dt, zone):
    """zone is None for this computer's local time zone, otherwise a tzinfo."""
    if zone is None:
        return int(dt.timestamp() * 1000)  # naive datetimes are treated as local time
    return int(dt.replace(tzinfo=zone).timestamp() * 1000)


def local_zone_label():
    now = datetime.now().astimezone()
    return f"{now.tzname()} (UTC{now.strftime('%z')[:3]}:{now.strftime('%z')[3:]})"


def read_filter_expression():
    print("Paste it on one line, or enter several lines and finish with an empty line.")
    lines = []
    while True:
        line = input("> ")
        # Drop prompt markers pasted in from examples or terminal output ("> ...").
        # A filter line never starts with ">", so this can't change a real query.
        line = re.sub(r"^\s*(>\s*)+", "", line)
        if not line.strip():
            if lines:
                break
            print(c("  A filter expression is required.", YELLOW))
            continue
        lines.append(line.rstrip())
    query = "\n".join(lines)
    batching = [l for l in lines if re.search(
        r"\|\s*(timeslice|count\b|accum\b|sort by _timeslice|fields batch)", l, re.IGNORECASE)]
    if batching:
        print(c("  The filter includes batching lines, which the script adds itself:", YELLOW))
        for l in batching:
            print(c(f"    {l.strip()}", YELLOW))
        print(c("  Enter only the lines that select the data to delete.", YELLOW))
        return read_filter_expression()
    if len(query) > MAX_QUERY_LEN:
        raise SystemExit(c(f"Filter expression is {len(query)} characters; the API limit is {MAX_QUERY_LEN}.", RED))
    return query


def run_batch_search(base_url, access_id, access_key, query, from_ms, to_ms, by_receipt_time, parsing_mode):
    """Runs the search job, waits for it, returns the aggregate records as a list of dicts."""
    body = {"query": query, "from": from_ms, "to": to_ms, "timeZone": "UTC",
            "byReceiptTime": by_receipt_time, "autoParsingMode": parsing_mode}
    status, text, _ = api_call(base_url, "POST", SEARCH_JOBS_PATH, access_id, access_key, body)
    if status not in (200, 201, 202):
        hint = ""
        if status in (401, 403):
            hint = "\nThe key's role needs search access, and the Search Job API must be included in the org's plan."
        raise SystemExit(c(f"Could not start the search (HTTP {status}): {error_summary(text)}{hint}", RED))
    job_id = json.loads(text).get("id")
    print(f"  Search job started (id {job_id}).")
    job_path = f"{SEARCH_JOBS_PATH}/{job_id}"
    try:
        started = time.time()
        while True:
            time.sleep(SEARCH_POLL_SECONDS)
            status, text, _ = api_call(base_url, "GET", job_path, access_id, access_key)
            if status != 200:
                raise SystemExit(c(f"Lost the search job (HTTP {status}): {error_summary(text)}", RED))
            info = json.loads(text)
            state = info.get("state", "")
            elapsed = int(time.time() - started)
            print(f"  {state.title():<24} messages scanned: {info.get('messageCount', 0):>14,}   "
                  f"{elapsed}s", end="\r", flush=True)
            if state == "DONE GATHERING RESULTS":
                print()
                break
            if state in ("CANCELLED", "FORCE PAUSED"):
                print()
                raise SystemExit(c(f"The search ended in state '{state}'.", RED))
        for w in info.get("pendingWarnings") or []:
            print(c(f"  Search warning: {w}", YELLOW))
        if info.get("pendingErrors"):
            msg = f"The search returned errors: {info['pendingErrors']}"
            if not info.get("messageCount"):
                msg += ("\nNo messages were scanned, so the metadata at the start of the filter "
                        "(_sourceCategory, _collector, _source) matched nothing in this time range. "
                        "Check it in the Sumo Logic UI.")
            raise SystemExit(c(msg, RED))

        records, offset, total = [], 0, info.get("recordCount", 0)
        while offset < total or offset == 0:
            status, text, _ = api_call(base_url, "GET", f"{job_path}/records?offset={offset}&limit=10000",
                                       access_id, access_key)
            if status != 200:
                raise SystemExit(c(f"Could not read search results (HTTP {status}): {error_summary(text)}", RED))
            page = json.loads(text).get("records", [])
            records.extend(r.get("map", {}) for r in page)
            if not page:
                break
            offset += len(page)
        return records
    finally:
        api_call(base_url, "DELETE", job_path, access_id, access_key)


def write_batches_csv(rows):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = Path.cwd() / f"deletion_batches_{stamp}.csv"
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=BATCH_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return out


def batches_from_search(base_url, access_id, access_key):
    """Prompts for the filter, time range and batch settings, runs the search, returns
    (csv_path, fieldnames, rows, query, by_receipt_time)."""
    heading("Step 1: Data to delete")
    print("Enter the filter expression that identifies the data to delete. It is used")
    print("for the batching search and for every deletion request.")
    print("Allowed operators include where, parse, matches, lookup, contains, in, if.")
    print("Don't add timeslice or count; the batching lines are added for you.")
    print()
    print("Examples:")
    print("  _collector=bulk_ingest_collector")
    print("  _sourceCategory=prod/app/api AND _source=\"API Gateway Logs\"")
    print("  _sourceCategory=prod/app/api | where severity = \"INFO\"")
    print("  _sourceCategory=prod/app/api \"healthcheck\"")
    print("  _sourceCategory=prod/app/api | parse \"user_id=*,\" as user_id | where user_id = \"test-user-01\"")
    print()
    print("Test the filter in the Sumo Logic UI over the same time range first.")
    query = read_filter_expression()

    time_type = ask_choice("Time type (the API supports Message Time and Receipt Time):",
                           {"MessageTime": "Message Time", "ReceiptTime": "Receipt Time"}, "MessageTime")
    by_receipt_time = time_type == "ReceiptTime"
    parsing_mode = ask_choice("Parsing (Auto Parse extracts JSON fields such as severity automatically, "
                              "like the UI):", {"AutoParse": "Auto Parse", "Manual": "Manual"}, "AutoParse")

    heading("Step 2: Time range")
    print("Enter From and To separately, or the whole range at the From prompt:")
    print("  11/29/2026 7:13:01 AM to 12/02/2026 7:13:01 AM")
    print("Accepted formats:")
    print("  11/29/2026 7:13:01 AM     same format as the Sumo Logic time picker")
    print("  2026-11-29 07:13:01       24-hour clock")
    print("  2026-11-29T12:13:01Z      with Z or an offset like -05:00 (no time zone prompt)")
    print("  now, -30m, -24h, -7d, -2w relative to now")
    while True:
        now_ms = int(time.time() * 1000)
        try:
            raw_from = ask("From")
            parts = re.split(r"\s+to\s+", raw_from.strip(), maxsplit=1, flags=re.IGNORECASE)
            if len(parts) == 2:
                raw_from, raw_to = parts
                print(f"To: {raw_to}")
            else:
                raw_to = ask("To", default="now")
            from_val = parse_time_input(raw_from, now_ms)
            to_val = parse_time_input(raw_to, now_ms)
        except ValueError as e:
            print(c(f"  {e}", YELLOW))
            continue
        if isinstance(from_val, datetime) or isinstance(to_val, datetime):
            print("These times have no time zone. Enter 'local' for this computer's zone,")
            print("UTC, or a name like America/New_York. Match the zone your Sumo Logic")
            print("time picker uses.")
            while True:
                answer = ask(f"Time zone (local is {local_zone_label()})", default="local")
                if answer.lower() == "local":
                    zone = None
                    break
                try:
                    zone = get_zone(answer)
                    break
                except ValueError as e:
                    print(c(f"  {e}", YELLOW))
            from_ms = naive_to_ms(from_val, zone) if isinstance(from_val, datetime) else from_val
            to_ms = naive_to_ms(to_val, zone) if isinstance(to_val, datetime) else to_val
        else:
            from_ms, to_ms = from_val, to_val
        if to_ms <= from_ms:
            print(c("  'To' must be after 'From'.", YELLOW))
            continue
        if to_ms - from_ms > 366 * 86_400_000:
            print(c("  Deletion requests can't span more than one year. Narrow the range.", YELLOW))
            continue
        break
    print(f"  Range: {fmt_ms(from_ms)}  to  {fmt_ms(to_ms)}")

    heading("Step 3: Batch settings")
    while True:
        batch_size = parse_int(ask("Max messages per request (900000 is base limit)", default=str(DEFAULT_BATCH_SIZE)))
        if batch_size and batch_size > 0:
            break
        print(c("  Enter a positive whole number.", YELLOW))
    if batch_size > DOC_MESSAGE_LIMIT:
        print(c(f"  Over the documented {DOC_MESSAGE_LIMIT:,} limit. Confirm your org's limit first.", YELLOW))
    slice_key = ask_choice("Timeslice (smaller slices split batches more precisely; "
                           "larger slices run faster over long ranges):",
                           {"1s": "1 second", "1m": "1 minute", "1h": "1 hour"}, "1s")

    while True:
        search_query = BATCH_QUERY_TEMPLATE.format(filter=query, slice=slice_key,
                                                   batch_size=batch_size, slice_ms=SLICES[slice_key])
        heading("Running batching search")
        print(search_query)
        print()
        records = run_batch_search(base_url, access_id, access_key, search_query, from_ms, to_ms,
                                   by_receipt_time, parsing_mode)
        if not records:
            raise SystemExit(c("The search found no matching messages in that range. Nothing to delete.", YELLOW))

        # The Search Job API returns numbers as strings like "328477.0"; store them as whole numbers.
        rows = []
        for rec in records:
            row = {k: str(rec.get(k, "")).strip() for k in BATCH_FIELDS}
            for k in ("batch", "batch_size", "max_hour"):
                n = parse_int(row[k])
                if n is not None:
                    row[k] = str(n)
            rows.append(row)
        rows.sort(key=lambda r: parse_int(r["batch"]) or 0)

        too_dense = [r for r in rows if (parse_int(r["max_hour"]) or 0) > batch_size]
        if not too_dense:
            break

        densest = max(parse_int(r["max_hour"]) or 0 for r in rows)
        print(c(f"\n{len(too_dense)} batch(es) contain a single {slice_key} slice with more than "
                f"{batch_size:,} messages.", YELLOW))
        print(c("A slice can't be split, so each one has to fit inside a single request.", YELLOW))
        for r in sorted(too_dense, key=lambda r: -(parse_int(r["max_hour"]) or 0))[:5]:
            print(f"  {r['batch_start']}  {int(r['max_hour']):,} messages in one {slice_key} slice")
        print(f"  Densest slice: {densest:,} messages.")

        options = {}
        smaller = {"1h": "1m", "1m": "1s"}.get(slice_key)
        if smaller:
            options["slice"] = f"Rerun with {smaller} slices (splits the busy periods more finely)"
        if densest <= DOC_MESSAGE_LIMIT:
            options["size"] = f"Rerun with a batch size of at least {densest:,}"
        options["quit"] = "Stop and narrow the filter expression"
        choice = ask_choice("What next?", options, next(iter(options)))
        if choice == "slice":
            slice_key = smaller
        elif choice == "size":
            while True:
                default = min(max(DEFAULT_BATCH_SIZE, densest), DOC_MESSAGE_LIMIT)
                n = parse_int(ask("Max messages per request", default=str(default)))
                if n and n >= densest:
                    batch_size = n
                    break
                print(c(f"  Must be at least {densest:,}.", YELLOW))
            if batch_size > DOC_MESSAGE_LIMIT:
                print(c(f"  Over the documented {DOC_MESSAGE_LIMIT:,} limit. Confirm your org's limit first.",
                        YELLOW))
        else:
            raise SystemExit("Stopped. No deletion requests were created.")

    total = sum(parse_int(r["batch_size"]) or 0 for r in rows)
    out = write_batches_csv(rows)
    print(c(f"  Found {total:,} messages in {len(rows)} batch(es).", GREEN))
    print(f"  Batches saved to {out}")
    print("  (kept as a record and for reruns; you don't need to open it)")
    return str(out), BATCH_FIELDS, [(r, dict(r)) for r in rows], query, by_receipt_time, parsing_mode


# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="Create Sumo Logic deletion requests in bulk.")
    parser.add_argument("--dry-run", action="store_true", help="build and print payloads, send nothing")
    parser.add_argument("--check", action="store_true", help="verify endpoint and credentials, then exit")
    parser.add_argument("--csv", metavar="PATH", help="skip the search and load batches from a CSV")
    args = parser.parse_args()

    print("=" * 64)
    print(" Sumo Logic Bulk Deletion Request Creator")
    print("=" * 64)

    if args.check:
        sys.exit(run_check())

    base_url = access_id = access_key = None
    tz = timezone.utc

    if args.csv:
        mode = "csv"
    else:
        heading("Where do the batches come from?")
        mode = ask_choice("", {"search": "Run the batching search in Sumo Logic now",
                               "csv": "Load a CSV exported earlier"}, "search")

    if mode == "search":
        base_url = choose_deployment()
        access_id, access_key = get_credentials()
        csv_path, fieldnames, rows, query, by_receipt_time, parsing_mode = batches_from_search(
            base_url, access_id, access_key)
    else:
        heading("Step 1: CSV file")
        print("Enter the full path to the exported CSV. You can drag the file into this window.")
        while True:
            csv_path = (args.csv or ask("CSV path")).strip().strip("'\"").replace("\\ ", " ")
            csv_path = os.path.expanduser(csv_path)
            if os.path.isfile(csv_path):
                break
            print(c(f"  File not found: {csv_path}", YELLOW))
            args.csv = None
        fieldnames, rows = load_csv(csv_path)
        print(f"  Loaded {len(rows)} row(s) from {os.path.basename(csv_path)}")

        heading("Step 2: Filter expression")
        print("Enter the filter expression that identifies the data to delete. The same")
        print("expression is used for every request; only the time range changes per row.")
        print("Use the same filter as the search that produced the CSV.")
        print("Allowed operators include where, parse, matches, lookup, contains, in, if.")
        query = read_filter_expression()
        time_type = ask_choice("Timestamp the CSV time ranges refer to "
                               "(the API supports Message Time and Receipt Time):",
                               {"MessageTime": "Message Time", "ReceiptTime": "Receipt Time"}, "MessageTime")
        by_receipt_time = time_type == "ReceiptTime"

        needs_tz = any(
            not is_epoch(r[col]) and not r[col].upper().endswith("Z") and "+" not in r[col][10:]
            and "-" not in r[col][10:]
            for _, r in rows for col in ("batch_start", "batch_end") if r.get(col)
        )
        if needs_tz:
            print("Some CSV timestamps have no time zone offset.")
            while True:
                tz_name = ask("Time zone for those timestamps, as a name like UTC or America/New_York",
                              default="UTC")
                try:
                    tz = get_zone(tz_name)
                    break
                except ValueError as e:
                    print(c(f"  {e}", YELLOW))

    # Naming
    heading("Request naming")
    print("Enter the base name every request will share. The script adds")
    print("-PART1, -PART2, -PART3 and so on to the end of it, in batch order.")
    print("Example: base name 'origin-1234-2026004-MAY' produces")
    print("  origin-1234-2026004-MAY-PART1")
    print("  origin-1234-2026004-MAY-PART2")
    while True:
        base_name = ask("Base name").strip().rstrip("-").strip()
        while True:
            start_num = parse_int(ask("Starting part number", default="1"))
            if start_num is not None and start_num >= 1:
                break
            print(c("  Enter a whole number of 1 or more.", YELLOW))
        longest = f"{base_name}-PART{start_num + len(rows) - 1}"
        if len(longest) <= MAX_NAME_LEN:
            break
        print(c(f"  Names can be at most {MAX_NAME_LEN} characters; '{longest}' is {len(longest)}.", YELLOW))

    # Reason
    heading("Reason")
    print("Enter the reason for these deletions. It is added as the description")
    print("(the Reason field) on every request, and approvers will see it.")
    while True:
        reason = ask("Reason")
        if len(reason) <= MAX_REASON_LEN:
            break
        print(c(f"  The reason can be at most {MAX_REASON_LEN} characters (yours is {len(reason)}).", YELLOW))

    # Parsing
    if mode == "csv":
        heading("Options")
        parsing_mode = ask_choice("Parsing:", {"AutoParse": "Auto Parse", "Manual": "Manual"}, "AutoParse")

    # Build payloads
    payloads, problems = [], []
    for i, (raw, r) in enumerate(rows):
        name = f"{base_name}-PART{start_num + i}"
        try:
            s = to_epoch_ms(r["batch_start"], tz)
            e = to_epoch_ms(r["batch_end"], tz)
        except ValueError as err:
            problems.append(f"Row {i + 1}: {err}")
            continue
        if e <= s:
            problems.append(f"Row {i + 1}: batch_end is not after batch_start")
            continue
        size = parse_int(r.get("batch_size"))
        if size is not None and size > DOC_MESSAGE_LIMIT:
            print(c(f"  Warning: {name} has batch_size {size:,}, over the documented "
                    f"{DOC_MESSAGE_LIMIT:,} limit. Confirm your org's limit.", YELLOW))
        payloads.append((raw, name, size, build_payload(name, reason, query, s, e, parsing_mode, by_receipt_time)))

    if problems:
        print(c("\nThese rows can't be used:", RED))
        for p in problems:
            print(f"  {p}")
        raise SystemExit(c("Fix the input and run again. Nothing was sent.", RED))

    # Summary
    heading("Summary")
    span_start = min(p[3]["startMillis"] for p in payloads)
    span_end = max(p[3]["endMillis"] for p in payloads)
    print(f"  Requests:     {len(payloads)}  ({payloads[0][1]} to {payloads[-1][1]})")
    print(f"  Time span:    {fmt_ms(span_start)}  to  {fmt_ms(span_end)}")
    total = sum(p[2] for p in payloads if p[2] is not None)
    if total:
        print(f"  Messages:     {total:,}")
    print(f"  Parsing:      {parsing_mode}    Time type: {'Receipt Time' if by_receipt_time else 'Message Time'}")
    print(f"  Filter:       {query if len(query) < 200 else query[:200] + '...'}")

    if args.dry_run:
        heading("DRY RUN: payloads that would be sent")
        for _, _, _, p in payloads:
            print(json.dumps(p, indent=2))
        print(c(f"\nDry run complete. {len(payloads)} payload(s) built, no deletion requests sent.", GREEN))
        return

    if base_url is None:
        base_url = choose_deployment()
        access_id, access_key = get_credentials()

    est = (len(payloads) - 1) * SECONDS_BETWEEN_CREATES
    print(f"\nThis will create {len(payloads)} deletion request(s) at {base_url}.")
    print(f"Estimated time: about {est // 60} min {est % 60} s. Nothing is deleted until the requests are approved.")
    print("Once approved, deleted data cannot be recovered.")
    if not ask_yes_no("Create them now?"):
        print("Cancelled. No deletion requests were sent.")
        return

    # Create
    heading("Creating requests")
    created, failed = 0, []
    for i, (raw, name, _, payload) in enumerate(payloads):
        if i > 0:
            time.sleep(SECONDS_BETWEEN_CREATES)
        status, text = create_with_retry(base_url, access_id, access_key, payload)
        if status in (200, 201):
            rid = ""
            try:
                rid = json.loads(text).get("id", "")
            except (ValueError, AttributeError):
                pass
            created += 1
            print(c(f"  [{i + 1}/{len(payloads)}] {name}  created", GREEN) + (f"  id={rid}" if rid else ""))
        else:
            failed.append(raw)
            print(c(f"  [{i + 1}/{len(payloads)}] {name}  FAILED  HTTP {status}: {error_summary(text)}", RED))
            if status in (401, 403) and created == 0 and i == 0:
                print(c("Stopping: the first request was rejected for auth. Check the key and role.", RED))
                failed.extend(r for r, *_ in payloads[1:])
                break

    heading("Done")
    print(f"  Created: {created}")
    print(f"  Failed:  {len(failed)}")
    if failed:
        out = write_failed_csv(csv_path, fieldnames, failed)
        print(c(f"  Failed rows written to: {out}", YELLOW))
        print("  Fix the cause, then rerun with --csv and that file. Set the starting part")
        print("  number to match the first failed part so names stay in sequence.")
    if created:
        print("  Approve the requests on the Deletion Requests page in Sumo Logic.")



if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted.")
        sys.exit(130)
