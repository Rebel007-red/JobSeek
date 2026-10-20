"""The 02_ingest_silver cleaning rules for the GitHub fallback: scraper CSVs -> one clean row per India job.

    from fallback.clean import clean, load_csv_dir
    raw = load_csv_dir("fallback-input")                       # every *.csv below the folder, any depth
    rows, stats = clean(raw, refs.india_aliases, today, 7)     # today and the 7 days from pipeline_fallback_state()

Ported exactly where it decides what a job is and what its job_key is (02_ingest_silver cells 2, 8, 12 and 14):

* Spark's trim() strips only U+0020 spaces, so values are stripped of spaces only; empty -> None. Descriptions first get
  every run of ASCII whitespace ([ \\t\\n\\x0b\\f\\r]: Java's \\s) collapsed to one space.
* Rows without job_id, title, ats_type or job_url are rejected (counted per reason). 'Not specified' locations -> None.
* company: a leading 'LinkedIn | ' is removed (02 does it on every row), missing -> 'Unknown'. LinkedIn ids and URLs get
  02's normalisation too, although the ATS Scrapers workflow uploads no LinkedIn file.
* job_key = sha256(ats_type | lower(company_name) | job_id) on the cleaned values (= scraper_common.job_key).
* source = ats_type (02: coalesce(ats_type, file prefix); ats_type is required, so it is always ats_type).
* posted_date: dd/MM/yyyy -> date, anything else -> None.
* One row per job_key: the newest sighting that has a description wins (then the newest file, then the bronze row hash);
  first_seen_at / last_seen_at = the oldest / newest file time, times_seen = the number of files.
* India: the winning row's lower(location) matches (^|[^a-z])alias([^a-z]|$) for an alias of ref_india_locations or
  EXTRA_INDIA_ALIASES (aliases are inserted unescaped, as Spark does). Non-India rows and rows without a location are
  dropped: silver never inserts them.

The fallback's own rules on top (the gold source rule and its scope):

* the 7-day window: coalesce(posted_date, first_seen_at's UTC date) >= today - window_days (04_gold_cleanup), with today
  and window_days from the database so they match its current_date and app.c_job_delete_after_days();
* rows without a usable description (dq_missing_description: none or under 50 characters) are left out: Workday defers
  description pages, and jobs the pipeline already has arrive without one (ats_seen_keys.json); the next run with the
  description, or Databricks, publishes them.

File time: Databricks uses the volume file's modification time. Here it is the time in the CSV name
(<source>_YYYYmmdd_HHMMSS.csv, written in Asia/Kolkata by the ATS Scrapers workflow), unless the caller passes the
real modification times (--from-volume does), else the file's own modification time.
The source system is the file name up to the first '_'; files of an unknown source are ignored (and listed).
Not ported: 02's legacy LinkedIn CSV format (criteria inside the description; only files from before 2026-10-13).
"""
import csv
import hashlib
import re
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# keep in sync: databricks/notebooks/02_ingest_silver.ipynb EXTRA_INDIA_ALIASES (test_parity_02.py compares them)
EXTRA_INDIA_ALIASES = [
    "bharat", "ncr", "baroda", "rajkot", "panchkula", "tiruchirappalli", "trichy", "hubli", "hubballi", "belgaum",
    "belagavi", "udaipur", "jodhpur", "amritsar", "jamshedpur", "manesar", "kakinada", "warangal", "tirupati",
    "uttarakhand", "chhattisgarh", "jharkhand", "bihar", "assam",
]
# keep in sync: 02_ingest_silver CRITERIA_COLUMNS / BUSINESS_COLUMNS (= scraper_common.OUTPUT_COLUMNS order)
CRITERIA_COLUMNS = ["seniority_level", "employment_type", "job_function", "industries"]
BUSINESS_COLUMNS = [
    "company_name", "ats_type", "company_url", "job_id", "title", "location",
    "posted_date", "job_url", "description", "collected_on", "posted_days", *CRITERIA_COLUMNS,
]
REQUIRED = (("job_id", "missing_job_id"), ("title", "missing_title"), ("ats_type", "missing_ats_type"),
            ("job_url", "missing_job_url"))
MIN_DESCRIPTION = 50  # 02 dq_missing_description: length < 50
IST = timezone(timedelta(hours=5, minutes=30))  # the workflow's TZ (Asia/Kolkata has no daylight saving)
FILE_NAME_RE = re.compile(r"^[^_]+_(\d{8})_(\d{6})\.csv$", re.I)
JAVA_SPACE_RE = re.compile(r"[ \t\n\x0b\f\r]+")  # Java's \s (ASCII only), as Spark's regexp_replace(\s+)
LINKEDIN_PREFIX_RE = re.compile(r"^LinkedIn[ \t\n\x0b\f\r]*\|[ \t\n\x0b\f\r]*")
DMY_RE = re.compile(r"\d{2}/\d{2}/\d{4}")
# A C long is 32 bits on Windows; descriptions can be longer than the csv module's 128 KB default
CSV_FIELD_LIMIT = min(sys.maxsize, 2 ** 31 - 1)


REGISTRY_FILE = Path(__file__).resolve().parents[1] / "ats" / "registry.py"


def known_sources():
    """databricks/ats/registry.py ALL_SOURCES (SCRIPT_SOURCES + the ADAPTERS names), read from the file's literals so
    the fallback never imports the scrapers (scraper_common needs playwright); importing the registry is the backup."""
    import ast

    try:
        values = {}
        for node in ast.parse(REGISTRY_FILE.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                if node.targets[0].id in ("SCRIPT_SOURCES", "ADAPTERS"):
                    values[node.targets[0].id] = ast.literal_eval(node.value)
        sources = (*values["SCRIPT_SOURCES"], *values["ADAPTERS"])
        if sources:
            return tuple(sources)
    except (OSError, SyntaxError, ValueError, KeyError):
        pass
    from ats.registry import ALL_SOURCES

    return tuple(ALL_SOURCES)


def spark_trim(value):
    """Spark trim() + 02 clean_string: strip U+0020 only; empty -> None."""
    if value is None:
        return None
    text = str(value).strip(" ")
    return text or None


def clean_description(value):
    """02: regexp_replace(description, '\\s+', ' ') (Java \\s), then clean_string."""
    if value is None:
        return None
    return spark_trim(JAVA_SPACE_RE.sub(" ", str(value)))


def parse_dmy(value):
    """try_to_timestamp(value, 'dd/MM/yyyy') as a date; None when it does not parse."""
    if not value or not DMY_RE.fullmatch(value):
        return None
    try:
        return datetime.strptime(value, "%d/%m/%Y").date()
    except ValueError:
        return None


def job_key(ats_type, company_name, job_id):
    """02: sha2(concat_ws('|', ats_type, lower(company_name), job_id), 256) on cleaned values."""
    return hashlib.sha256(f"{ats_type}|{company_name.lower()}|{job_id}".encode("utf-8")).hexdigest()


def bronze_row_hash(raw):
    """02 bronze _row_hash: sha256 of the raw business columns joined with '||' (NULL -> '')."""
    return hashlib.sha256("||".join(raw.get(column) or "" for column in BUSINESS_COLUMNS).encode("utf-8")).hexdigest()


def india_matcher(aliases):
    """lower(location) RLIKE '(^|[^a-z])alias([^a-z]|$)' for any alias: one alternation (re.search tries every
    alternative at every position, so it matches exactly when one alias pattern does)."""
    unique = sorted({str(alias).strip().lower() for alias in aliases if str(alias or "").strip()}, key=len, reverse=True)
    if not unique:
        return lambda location: False
    pattern = re.compile(r"(^|[^a-z])(?:" + "|".join(unique) + r")([^a-z]|$)")
    return lambda location: bool(location) and pattern.search(location.lower()) is not None


def file_time_from_name(name):
    """<prefix>_YYYYmmdd_HHMMSS.csv (Asia/Kolkata wall time) -> aware UTC datetime; None for other names."""
    match = FILE_NAME_RE.match(name)
    if not match:
        return None
    try:
        local = datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S")
    except ValueError:
        return None
    return local.replace(tzinfo=IST).astimezone(timezone.utc)


def source_system(name):
    """02: lower(split(file_name, '_')[0])."""
    return name.split("_", 1)[0].lower()


def load_csv_dir(path, sources=None, file_times=None):
    """Every *.csv below path -> (raw rows, file info). Raw rows are the CSV columns as strings ('' for empty, None for a
    column the file lacks) plus _source_file, _source_system and _file_time (aware UTC). Files whose source system is
    not in sources (default: the registry's ALL_SOURCES) are skipped. file_times: {file name: aware datetime} overrides."""
    root = Path(path)
    allowed = set(known_sources() if sources is None else sources)
    file_times = file_times or {}
    csv.field_size_limit(CSV_FIELD_LIMIT)
    rows, info = [], {"files": [], "ignored_files": [], "rows": 0}
    if not root.exists():
        return rows, info
    for file in sorted(root.rglob("*.csv")):
        name = file.name
        system = source_system(name)
        if system not in allowed:
            info["ignored_files"].append(name)
            continue
        seen = file_times.get(name) or file_time_from_name(name)
        if seen is None:
            seen = datetime.fromtimestamp(file.stat().st_mtime, timezone.utc)
        count = 0
        with open(file, encoding="utf-8-sig", newline="") as handle:
            for record in csv.DictReader(handle):
                raw = {column: record.get(column) for column in BUSINESS_COLUMNS}
                raw.update(_source_file=name, _source_system=system, _file_time=seen.astimezone(timezone.utc))
                rows.append(raw)
                count += 1
        info["files"].append({"name": name, "source": system, "rows": count, "file_time": seen.astimezone(timezone.utc)})
        info["rows"] += count
    return rows, info


def _clean_row(raw):
    """One bronze row -> (clean dict, reject reason or None); 02 cell 14 up to the job_key."""
    row = {column: spark_trim(raw.get(column)) for column in BUSINESS_COLUMNS if column not in ("ats_type", "description")}
    ats_type = spark_trim(raw.get("ats_type"))
    row["ats_type"] = ats_type.lower() if ats_type else None
    row["description"] = clean_description(raw.get("description"))
    reasons = [reason for column, reason in REQUIRED if row[column] is None]
    if reasons:
        return row, ",".join(reasons)
    if row["location"] is not None and row["location"].lower() == "not specified":
        row["location"] = None
    company = row["company_name"]
    company = spark_trim(LINKEDIN_PREFIX_RE.sub("", company)) if company is not None else None
    row["company_name"] = company or "Unknown"
    if row["ats_type"] == "linkedin":
        match = re.search(r"([0-9]+)$", row["job_id"])
        if match:
            row["job_id"] = match.group(1)
        row["job_url"] = row["job_url"].split("?", 1)[0]
    row["job_key"] = job_key(row["ats_type"], row["company_name"], row["job_id"])
    row["_seen_at"] = raw["_file_time"]
    row["_source_file"] = raw["_source_file"]
    row["_source_system"] = raw["_source_system"]
    row["_row_hash"] = bronze_row_hash(raw)
    return row, None


def clean(raw_rows, india_aliases, today, window_days):
    """Raw CSV rows -> (clean rows, stats). Clean rows (one per job_key, sorted by job_key): job_key, source, ats_type,
    company_name, job_id, title, location, posted_date (date | None), job_url, description, seniority_level,
    employment_type, job_function, industries, first_seen_at, last_seen_at (aware UTC), times_seen.
    india_aliases are combined with EXTRA_INDIA_ALIASES (as 02 unions them)."""
    if not isinstance(today, date) or isinstance(today, datetime):
        raise TypeError("today must be a date")
    stats = Counter()
    rejected = Counter()
    by_key = {}
    for raw in raw_rows:
        stats["rows"] += 1
        row, reason = _clean_row(raw)
        if reason:
            rejected[reason] += 1
            continue
        by_key.setdefault(row["job_key"], []).append(row)

    is_india = india_matcher([*india_aliases, *EXTRA_INDIA_ALIASES])
    cutoff = today - timedelta(days=int(window_days))
    out = []
    for key in sorted(by_key):
        sightings = by_key[key]
        # 02: description present first, then the newest sighting, then the bronze row hash
        latest = sorted(sightings, key=lambda r: (r["description"] is None, -r["_seen_at"].timestamp(), r["_row_hash"]))[0]
        stats["duplicates"] += len(sightings) - 1
        first_seen = min(r["_seen_at"] for r in sightings)
        last_seen = max(r["_seen_at"] for r in sightings)
        if latest["location"] is None:
            stats["no_location"] += 1
            continue
        if not is_india(latest["location"]):
            stats["non_india"] += 1
            continue
        posted = parse_dmy(latest["posted_date"])
        age_date = posted or first_seen.astimezone(timezone.utc).date()
        if age_date < cutoff:
            stats["out_of_window"] += 1
            continue
        if latest["description"] is None or len(latest["description"]) < MIN_DESCRIPTION:
            stats["no_description"] += 1
            continue
        out.append({
            "job_key": key,
            "source": latest["ats_type"],
            "ats_type": latest["ats_type"],
            "company_name": latest["company_name"],
            "job_id": latest["job_id"],
            "title": latest["title"],
            "location": latest["location"],
            "posted_date": posted,
            "job_url": latest["job_url"],
            "description": latest["description"],
            **{column: latest[column] for column in CRITERIA_COLUMNS},
            "first_seen_at": first_seen,
            "last_seen_at": last_seen,
            "times_seen": len({r["_source_file"] for r in sightings}),
        })
    stats["jobs"] = len(by_key)
    stats["kept"] = len(out)
    result = {name: stats.get(name, 0) for name in ("rows", "jobs", "duplicates", "no_location", "non_india",
                                                      "out_of_window", "no_description", "kept")}
    result["rejected"] = dict(sorted(rejected.items()))
    return out, result
