"""The GitHub fallback: publish scraped jobs to Supabase without Databricks, while Databricks is paused or failed.

Usage:
    python databricks/jobs/fallback_pipeline.py --csv-dir fallback-input        # this run's CSV artifacts (workflow)
    python databricks/jobs/fallback_pipeline.py --from-volume --since-hours 12   # landing CSVs of the last 12 hours
    python databricks/jobs/fallback_pipeline.py --csv-dir DIR --dry-run          # read, clean, enrich, plan; send nothing
    python databricks/jobs/fallback_pipeline.py --csv-dir DIR --target-db-url-env TEST_DATABASE_URL   # a scratch DB
    python databricks/jobs/fallback_pipeline.py --check-needed --decision paused --result PAUSED      # workflow helper

Databricks stays the primary pipeline. The ATS Scrapers workflow runs this in its fallback job when trigger_job.py
reports paused, when the Databricks run did not succeed, or when trigger_job.py ended without a decision
(--check-needed decides; fallback_needed() below has the rule). Steps:

1. pipeline_fallback_state(): every app.jobs key with its hash, job date, who published it and whether it is tracked,
   plus today's date and the job lifetime (7 days) of the database.
2. The CSVs (--csv-dir: every *.csv below it; --from-volume: the landing volume's files modified in the last N hours)
   go through the 02_ingest_silver rules (fallback/clean.py). config/ats_seen_keys.json (Files API, best effort; works
   while Databricks is paused) names the jobs Databricks already processed: one of those that app.jobs lacks was
   excluded by Databricks and is skipped here.
3. New jobs (and earlier fallback rows whose description changed) get the 03_enrich rules plus local role matching
   (fallback/enrich.py; references from 01_setup and pipeline_export_user_data()); eligible ones become app.jobs rows
   with role_method 'fallback'.
4. They are published with pipeline_publish + pipeline_publish_finish (manifest.source 'github_fallback'): new rows are
   inserted, Databricks rows are never touched, rows past the 7-day lifetime leave the snapshot (deleted unless
   someone tracks them). See fallback/publish.py for the merge policy. The next Databricks publish replaces all of it.

Run id: fallback-<GITHUB_RUN_ID>-<GITHUB_RUN_ATTEMPT> (fallback-local-<UTC time> outside Actions); --run-id overrides.
With $GITHUB_OUTPUT set it writes published=true|false, new=, updated=, kept=, expired=, deleted=, run_id= and
message= (the cause and the counts, for record_trigger.py --decision fallback); with $GITHUB_STEP_SUMMARY one line.
Exit 0: published, or nothing to publish / skipped; exit 1: failure (nothing is half applied: the finish is one
transaction, and running again repairs an interrupted publish).
Uses SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY, and DATABRICKS_HOST + DATABRICKS_TOKEN for the seen keys and
--from-volume (env or .env). --target-db-url-env NAME calls the same functions over a direct PostgreSQL connection
instead (scratch databases; writes to a Supabase-hosted database are refused, a --dry-run there is read-only).
Prints counts only.
"""
import argparse
import json
import math
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for _path in (str(HERE), str(HERE.parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

LANDING = "/Volumes/jobseeker/default/scrapes"
# keep in sync: scraper_common.ATS_SEEN_KEYS_FILE
ATS_SEEN_KEYS_FILE = os.getenv("ATS_SEEN_KEYS_FILE", "/Volumes/jobseeker/ops/pipeline/config/ats_seen_keys.json")
RUN_ID_RE = re.compile(r"fallback-[A-Za-z0-9_.-]{1,90}")
# trigger_job.py results after which Databricks needs no fallback: SUCCESS (it published), TIMEOUT (still running: the
# hourly publish-supabase run publishes it), NONE (nothing to wait for), STARTED (no --wait), SKIPPED (no_new)
NO_FALLBACK_RESULTS = {"SUCCESS", "TIMEOUT", "NONE", "STARTED", "SKIPPED"}
SUPABASE_HOST_RE = re.compile(r"(?:^|[@./])(?:[a-z0-9-]+\.)*(?:supabase\.co|supabase\.com)(?::\d+)?(?:/|$)", re.I)
SUPABASE_DOMAINS = ("supabase.co", "supabase.com")


# --- workflow helper ----------------------------------------------------------------------------------------------


def fallback_needed(decision, result, forced=False):
    """(needed, reason) for the ATS Scrapers workflow's fallback job, from trigger_job.py's decision and result."""
    decision = str(decision or "").strip().lower()
    result = str(result or "").strip().upper()
    if forced:
        return True, "forced by hand"
    if decision == "no_new":
        return False, "no new jobs: nothing for the fallback to publish"
    if decision == "paused":
        return True, "Databricks paused (FEATURE_DISABLED)"
    if not decision:
        return True, "Databricks could not be reached (trigger_job.py ended without a decision)"
    if not result or result in NO_FALLBACK_RESULTS:
        return False, f"Databricks {decision}, result {result or 'unknown'}"
    return True, f"the Databricks run ended {result}"


def cause_text(decision, result, run_id, forced=False):
    """Why the fallback ran, for the decision message: 'Databricks paused (FEATURE_DISABLED)' and the like."""
    _, reason = fallback_needed(decision, result, forced)
    if forced:
        return "Fallback forced by hand"
    if run_id and str(decision or "").strip().lower() not in ("paused", ""):
        return f"Databricks run {run_id} ended {str(result or '').strip().upper()}"
    return reason[0].upper() + reason[1:]


def write_outputs(**values):
    path = os.getenv("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in values.items():
            text = "" if value is None else str(value).replace("\r", " ").replace("\n", " ")
            handle.write(f"{key}={text}\n")


def write_summary(line):
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError as exc:
        print(f"[WARN] Could not write the step summary: {exc}")


# --- database access ----------------------------------------------------------------------------------------------


class DirectDb:
    """The service RPCs over a direct PostgreSQL connection (psycopg 3), as service_role with service JWT claims, the way
    PostgREST calls them. read_only: every call runs in a READ ONLY transaction (and a project without
    pipeline_fallback_state yet gets the same read as plain SQL)."""

    def __init__(self, url, read_only=False):
        import psycopg

        self.psycopg = psycopg
        self.read_only = read_only
        self.conn = psycopg.connect(url, autocommit=True, prepare_threshold=None, connect_timeout=20)

    def close(self):
        self.conn.close()

    def __call__(self, name, payload=None, timeout=60):
        from psycopg.types.json import Jsonb

        if not re.fullmatch(r"pipeline_[a-z_]+", name):
            raise ValueError(f"not a pipeline RPC: {name!r}")
        args, values = [], []
        for key, value in (payload or {}).items():
            if not re.fullmatch(r"[a-z_]+", key):
                raise ValueError(f"bad argument name {key!r}")
            args.append(f"{key} => %s")
            values.append(Jsonb(value) if isinstance(value, (dict, list)) else value)
        try:
            return self._call(name, args, values, timeout)
        except self.psycopg.errors.UndefinedFunction:
            if not (self.read_only and name == "pipeline_fallback_state"):
                raise
        from fallback.publish import STATE_SQL

        print("[INFO] pipeline_fallback_state() is not in this database yet: read with the same query (read-only)")
        with self.conn.transaction():
            self.conn.execute("SET TRANSACTION READ ONLY")
            return self.conn.execute(STATE_SQL).fetchone()[0]

    def _call(self, name, args, values, timeout):
        try:
            with self.conn.transaction():
                if self.read_only:
                    self.conn.execute("SET TRANSACTION READ ONLY")
                self.conn.execute(f"SET LOCAL statement_timeout = '{max(1, int(timeout))}s'")
                self.conn.execute("SET LOCAL ROLE service_role")
                self.conn.execute("SELECT set_config('request.jwt.claims', %s, true)", ['{"role": "service_role"}'])
                return self.conn.execute(f"SELECT public.{name}({', '.join(args)})", values).fetchone()[0]
        except self.psycopg.errors.UndefinedFunction:
            raise
        except self.psycopg.Error as exc:
            message = getattr(getattr(exc, "diag", None), "message_primary", None) or str(exc)
            raise RuntimeError(f"{name} failed: {message}") from None


def rest_rpc():
    from supabase_api import rpc

    return rpc


# --- inputs ------------------------------------------------------------------------------------------------------


def default_run_id():
    run, attempt = (os.getenv("GITHUB_RUN_ID") or "").strip(), (os.getenv("GITHUB_RUN_ATTEMPT") or "1").strip()
    if run.isdigit():
        return f"fallback-{run}-{attempt if attempt.isdigit() else '1'}"
    return f"fallback-local-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"


def download_volume(landing, since_hours, dest):
    """Landing CSVs modified in the last since_hours -> dest/<name>; returns {name: modification time (aware UTC)}.
    The landing folders are named by their IST upload date (ddMMyyyy, upload_to_volume.py)."""
    from databricks_api import files_get, files_list

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=since_hours)
    ist = timezone(timedelta(hours=5, minutes=30))
    days = {(now.astimezone(ist) - timedelta(days=offset)).strftime("%d%m%Y")
            for offset in range(int(math.ceil(since_hours / 24)) + 2)}
    times = {}
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    folders = [entry for entry in files_list(landing) if entry.get("is_directory")]
    for folder in folders:
        name = folder.get("name") or folder["path"].rstrip("/").rsplit("/", 1)[-1]
        if name not in days:
            continue
        for entry in files_list(f"{landing}/{name}"):
            file_name = entry.get("name") or entry["path"].rsplit("/", 1)[-1]
            modified = entry.get("last_modified")
            if entry.get("is_directory") or not file_name.lower().endswith(".csv") or not modified:
                continue
            seen = datetime.fromtimestamp(int(modified) / 1000, timezone.utc)
            if seen < cutoff:
                continue
            data = files_get(f"{landing}/{name}/{file_name}")
            if data is None:
                continue
            (dest / file_name).write_bytes(data)
            times[file_name] = seen
    print(f"[VOLUME] {len(times)} CSV files modified in the last {since_hours:g} h from {landing}")
    return times


def load_seen_keys(args):
    """Job keys Databricks already processed (ats_seen_keys.json), or None when unavailable / switched off."""
    if args.no_seen_keys:
        return None
    try:
        if args.seen_keys_file:
            raw = Path(args.seen_keys_file).read_bytes()
        else:
            from databricks_api import env, files_get

            if not env("DATABRICKS_HOST") or not env("DATABRICKS_TOKEN"):
                print("[INFO] no Databricks credentials: the seen job keys are not used")
                return None
            raw = files_get(ATS_SEEN_KEYS_FILE)
            if raw is None:
                print(f"[INFO] {ATS_SEEN_KEYS_FILE} not found: the seen job keys are not used")
                return None
        doc = json.loads(raw.decode("utf-8"))
        keys = {str(key).strip() for key in doc.get("job_keys") or []} - {""}
        print(f"[SEEN] {len(keys)} job keys Databricks processed (file generated {doc.get('generated_at')})")
        return keys
    except Exception as exc:  # best effort: without it, only rows Databricks excluded may be published early
        print(f"[WARN] seen job keys unavailable: {type(exc).__name__}: {str(exc)[:200]}")
        return None


def load_enrichment():
    """(load_refs, enrich, ENRICHMENT_VERSION) of fallback/references.py and fallback/enrich.py."""
    from fallback.enrich import ENRICHMENT_VERSION, enrich
    from fallback.references import load_refs

    return load_refs, enrich, ENRICHMENT_VERSION


def ref_value(refs, name, default=None):
    if isinstance(refs, dict):
        return refs.get(name, default)
    return getattr(refs, name, default)


# --- the run -----------------------------------------------------------------------------------------------------


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--csv-dir", "--input", dest="csv_dir", help="Folder with the scraper CSVs (any depth)")
    source.add_argument("--from-volume", action="store_true", help="Download the landing volume's recent CSVs")
    parser.add_argument("--since-hours", type=float, default=12, help="With --from-volume: files modified this recently")
    parser.add_argument("--landing", default=LANDING, help=f"With --from-volume: the landing volume (default {LANDING})")
    parser.add_argument("--download-dir", help="With --from-volume: where to keep the files (default: a temp folder)")
    parser.add_argument("--run-id", help="Publish run id (fallback-...; default from GITHUB_RUN_ID / GITHUB_RUN_ATTEMPT)")
    parser.add_argument("--dry-run", action="store_true", help="Read, clean, enrich and plan; send nothing")
    parser.add_argument("--no-embed", action="store_true", help="Lexical role matching only (no embedding model)")
    parser.add_argument("--embed-budget-s", type=float, default=float(os.getenv("FALLBACK_EMBED_BUDGET_S") or 300),
                        help="Seconds of embedding before the rest falls back to lexical matching (default 300)")
    parser.add_argument("--no-seen-keys", action="store_true", help="Do not read ats_seen_keys.json")
    parser.add_argument("--seen-keys-file", help="A local ats_seen_keys.json instead of the volume's")
    parser.add_argument("--target-db-url-env", help="Name of an env variable with a PostgreSQL URL to call directly")
    parser.add_argument("--skip-if-published-since",
                        help="ISO time: skip when Databricks published at or after it (the workflow's publish job did)")
    parser.add_argument("--report", help="Write the plan (counts and the new rows without descriptions) to this JSON file")
    parser.add_argument("--trigger-decision", default=os.getenv("TRIGGER_DECISION", ""))
    parser.add_argument("--trigger-result", default=os.getenv("TRIGGER_RESULT", ""))
    parser.add_argument("--trigger-run-id", default=os.getenv("TRIGGER_RUN_ID", ""))
    parser.add_argument("--forced", action="store_true", default=os.getenv("FALLBACK_FORCED", "") == "true",
                        help="The fallback was forced by hand (workflow_dispatch fallback: true)")
    parser.add_argument("--check-needed", action="store_true",
                        help="Only decide whether the fallback job should run (from --decision / --result)")
    parser.add_argument("--decision", help="With --check-needed: trigger_job.py's decision")
    parser.add_argument("--result", help="With --check-needed: trigger_job.py's result")
    args = parser.parse_args(argv)
    if not args.check_needed and not args.csv_dir and not args.from_volume:
        parser.error("one of --csv-dir / --from-volume is required")
    if args.run_id is not None and not RUN_ID_RE.fullmatch(args.run_id):
        parser.error("--run-id must look like fallback-<letters, digits, _ . ->")
    if not 0 < args.since_hours <= 24 * 7:
        parser.error("--since-hours must be in (0, 168]")
    return args


def check_needed(args):
    needed, reason = fallback_needed(args.decision, args.result, args.forced)
    print(f"[FALLBACK] {'needed' if needed else 'not needed'}: {reason}")
    write_outputs(fallback="true" if needed else "false", fallback_reason=reason)
    if needed:
        print(f"::notice::The GitHub fallback publishes this run's jobs: {reason}")
    return 0


def is_supabase_host(url):
    """True when a PostgreSQL URL or keyword DSN ('host=... port=...') points at a Supabase-hosted database (any host
    of a multi-host list), or when it cannot be parsed (refusing is the safe answer)."""
    if SUPABASE_HOST_RE.search(url):
        return True
    try:
        from psycopg.conninfo import conninfo_to_dict

        params = conninfo_to_dict(url)
    except Exception:  # noqa: BLE001 unparseable: treat as Supabase (only a --dry-run may use it)
        return True
    hosts = [host.strip().lower().rstrip(".") for key in ("host", "hostaddr")
             for host in str(params.get(key) or "").split(",") if host.strip()]
    hosts += [str(os.getenv("PGHOST") or "").strip().lower()] if not hosts else []
    return any(host == domain or host.endswith("." + domain) for host in hosts for domain in SUPABASE_DOMAINS)


def connect(args):
    """(rpc, close) for the target: PostgREST (supabase_api.rpc) or a direct connection."""
    if not args.target_db_url_env:
        return rest_rpc(), lambda: None
    url = (os.getenv(args.target_db_url_env) or "").strip().strip('"')
    if not url:
        raise EnvironmentError(f"{args.target_db_url_env} is not set")
    if not args.dry_run and is_supabase_host(url):
        raise PermissionError("a direct connection to a Supabase-hosted database is for --dry-run only "
                              "(publishes go through PostgREST)")
    db = DirectDb(url, read_only=args.dry_run)
    return db, db.close


def run(args):
    from fallback import clean as cleaner
    from fallback import publish as publisher
    from publish_to_supabase import parse_ts

    started = time.monotonic()
    run_id = args.run_id or default_run_id()
    by_hand = not os.getenv("GITHUB_ACTIONS") and not (args.trigger_decision or args.trigger_result or args.forced)
    cause = "Run by hand" if by_hand else cause_text(args.trigger_decision, args.trigger_result, args.trigger_run_id,
                                                     args.forced)
    rpc, close = connect(args)
    try:
        state = publisher.parse_state(rpc("pipeline_fallback_state", {}))
        print(f"[STATE] app.jobs {len(state.jobs)} rows, live publish {state.run_id} ({state.source}, published "
              f"{state.published_at}), today {state.today}, lifetime {state.delete_after_days} days")
        # Paused: no Databricks run of this cycle exists, so a Databricks publish since the decision can only be an older
        # snapshot catching up (it lacks this run's jobs): the fallback still runs
        paused = str(args.trigger_decision or "").strip().lower() == "paused"
        if args.skip_if_published_since and not paused and state.source == "databricks" and state.published_at:
            since = parse_ts(args.skip_if_published_since)
            if since and parse_ts(state.published_at) >= since:
                message = f"{cause}; Databricks published run {state.run_id} at {state.published_at}, so the fallback did nothing"
                print(f"[SKIP] {message}")
                write_outputs(published="false", run_id=run_id, message=message)
                return 0

        # Inputs
        file_times = None
        csv_dir = args.csv_dir
        if args.from_volume:
            csv_dir = args.download_dir or tempfile.mkdtemp(prefix="fallback-volume-")
            file_times = download_volume(args.landing, args.since_hours, csv_dir)
        raw, info = cleaner.load_csv_dir(csv_dir, file_times=file_times)
        print(f"[CSV] {len(info['files'])} files, {info['rows']} rows"
              + (f" ({len(info['ignored_files'])} files of unknown sources ignored)" if info["ignored_files"] else ""))
        seen_keys = load_seen_keys(args)

        load_refs, enrich, version = load_enrichment()
        try:
            user_export = rpc("pipeline_export_user_data", {})
        except Exception as exc:  # custom roles / skills are a nicety; Databricks adds them later anyway
            print(f"[WARN] user data export failed, custom roles and skills are left out: {type(exc).__name__}: "
                  f"{str(exc)[:200]}")
            user_export = None
        refs = load_refs(ROOT, user_export=user_export)

        india_aliases = ref_value(refs, "india_aliases") or []
        if not india_aliases:
            raise publisher.FallbackError("the references have no India locations (01_setup INDIA_LOCATIONS)")
        rows, clean_stats = cleaner.clean(raw, india_aliases, state.today, state.delete_after_days)
        decided = (seen_keys or set()) - set(state.jobs)
        candidates, skipped = publisher.select_candidates(rows, state, decided)
        print(f"[CLEAN] {json.dumps(clean_stats, sort_keys=True)}; {len(candidates)} to enrich, "
              f"skipped {json.dumps(dict(skipped), sort_keys=True)}")

        enrich_started = time.monotonic()
        if args.no_embed:
            os.environ["FALLBACK_EMBED"] = "lexical"
        results, enrich_stats = enrich(candidates, refs, embed_budget_s=0 if args.no_embed else args.embed_budget_s,
                                       **({"embed": "lexical"} if args.no_embed else {}))
        enrich_seconds = round(time.monotonic() - enrich_started, 1)
        print(f"[ENRICH] {len(candidates)} jobs in {enrich_seconds} s: "
              f"{json.dumps({k: v for k, v in (enrich_stats or {}).items() if k != 'seconds'}, sort_keys=True, default=str)}")

        plan = publisher.build_plan(candidates, results, state)
        print(f"[PLAN] {json.dumps(plan.stats, sort_keys=True)}")
        extra = {
            "csv_files": len(info["files"]), "csv_rows": info["rows"], "clean": clean_stats, "skipped": dict(skipped),
            "seen_keys": "loaded" if seen_keys is not None else "unavailable",
            "embed": (enrich_stats or {}).get("embed"), "enrichment_version": version,
            "refs_hash": ref_value(refs, "refs_hash"), "enrich_seconds": enrich_seconds,
            "trigger": {"decision": args.trigger_decision or None, "result": args.trigger_result or None,
                        "run_id": args.trigger_run_id or None, "forced": bool(args.forced)},
            "github_run": {"id": os.getenv("GITHUB_RUN_ID") or None, "attempt": os.getenv("GITHUB_RUN_ATTEMPT") or None},
        }
        if args.report:
            write_report(args.report, run_id, plan, extra, state)

        if not publisher.has_changes(plan):
            message = f"{cause}; the GitHub fallback found nothing new to publish ({plan.stats['kept']} jobs kept)"
            print(f"[SKIP] {message}")
            write_outputs(published="false", new=0, updated=0, kept=plan.stats["kept"], expired=0, deleted=0,
                          run_id=run_id, message=message)
            write_summary(f"**GitHub fallback:** nothing new to publish ({cause})")
            return 0
        if args.dry_run:
            print(f"[DRY RUN] would publish run {run_id}: {len(plan.rows)} rows, {len(plan.keys)} keys "
                  f"in {time.monotonic() - started:.1f} s")
            return 0

        doc = publisher.manifest(run_id, plan, extra)
        result = publisher.send(rpc, run_id, plan, doc)
        if result.get("already_published"):
            print(f"[SKIP] run {run_id} was already published")
        deleted = result.get("deleted_jobs")
        stats = plan.stats
        message = (f"{cause}; the GitHub fallback published {stats['new']} new jobs"
                   + (f" ({stats['updated']} updated)" if stats["updated"] else "")
                   + (f", removed {deleted} past 7 days" if deleted else "")
                   + f"; {len(plan.keys)} jobs live")
        summary = {key: value for key, value in result.items() if key not in ("run_id", "counts")}
        print(f"[PUBLISHED] run_id={run_id} {json.dumps(summary, sort_keys=True, default=str)} "
              f"in {time.monotonic() - started:.1f} s")
        write_outputs(published="true", new=stats["new"], updated=stats["updated"], kept=stats["kept"],
                      expired=stats["expired"] + stats["expired_tracked"], deleted=deleted or 0, run_id=run_id,
                      message=message)
        write_summary(f"**GitHub fallback:** {message} (run {run_id})")
        return 0
    finally:
        close()


def write_report(path, run_id, plan, extra, state):
    rows = [{key: value for key, value in row.items() if key not in ("description",)} for row in plan.rows]
    doc = {"run_id": run_id, "stats": plan.stats, "extra": extra, "state": {"run_id": state.run_id, "source": state.source,
           "today": state.today.isoformat(), "jobs": len(state.jobs)}, "rows": rows}
    Path(path).write_text(json.dumps(doc, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"[REPORT] {path}")


def main(argv=None):
    args = parse_args(argv)
    if args.check_needed:
        return check_needed(args)
    try:
        return run(args)
    except Exception as exc:
        message = f"GitHub fallback failed: {type(exc).__name__}: {str(exc)[:500]}"
        print(f"[ERROR] {message}", file=sys.stderr)
        write_outputs(published="false", message=message)
        return 1


if __name__ == "__main__":
    sys.exit(main())
