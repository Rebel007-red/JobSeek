"""The GitHub fallback's publish: app.jobs rows, the merge with what Supabase has, and the RPC calls.

    state = parse_state(rpc("pipeline_fallback_state", {}))
    candidates, skipped = select_candidates(clean_rows, state, decided_keys)     # what is worth enriching
    plan = build_plan(candidates, results, state)                                 # rows to send + the snapshot keys
    result = send(rpc, run_id, plan, manifest(run_id, plan, extra))

Merge policy (Databricks stays the source of truth; the fallback only fills the gap while it is paused):

| app.jobs has the key | action |
|---|---|
| no, and Databricks already decided against it (in ats_seen_keys.json) | skipped: Databricks excluded it (out of scope, not English, ...) |
| no, eligible | **new** row |
| yes, published by Databricks | never touched (the server refuses it too: pipeline_publish protects Databricks rows) |
| yes, published by an earlier fallback run | re-sent only when the description changed (md5); left out when it is no longer eligible |
| any row not re-sent | kept in the snapshot with its current hash while its job date is within the lifetime (no job date: kept); past it, left out, so the finish deletes it unless someone tracks it (then it stays, inactive; one that is inactive already changes nothing) |

Rows carry role_method 'fallback' (part of the row hash), so the next Databricks publish rewrites every one of them.
The manifest has source 'github_fallback': pipeline_publish_finish then keeps the reference tables and rebuilds
app.skill_stats itself (a lite finish). Its snapshot_at is now (newer than the live one), and the finish keeps the
Databricks publish it followed in the manifest: Databricks snapshots are compared with that one (app.databricks_publish()),
so the hourly publish-supabase run never republishes the pre-pause snapshot, and any newer Databricks run replaces this.
"""
import hashlib
import time
from collections import Counter, namedtuple
from datetime import date, datetime, timedelta, timezone

from publish_to_supabase import FORMAT, JOB_COLUMNS, batches, row_hash

SOURCE = "github_fallback"
ROLE_METHOD = "fallback"
STATE_FORMAT = "jobseeker.fallback_state.v1"
RUN_ID_PREFIX = "fallback-"

Existing = namedtuple("Existing", "row_hash age_date by_fallback tracked desc_md5 is_active")
State = namedtuple("State", "run_id snapshot_at published_at source today delete_after_days jobs databricks_published_at")
Plan = namedtuple("Plan", "rows keys stats")

# The same read as public.pipeline_fallback_state() for a direct, read-only database connection to a project that
# does not have the function yet (fallback_pipeline.py --dry-run --target-db-url-env): keep in sync with app_api.sql
STATE_SQL = """
SELECT jsonb_build_object(
    'format', 'jobseeker.fallback_state.v1',
    'run_id', ps.run_id,
    'snapshot_at', to_char(ps.snapshot_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
    'published_at', to_char(ps.published_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
    'source', CASE WHEN ps.run_id IS NOT NULL THEN coalesce(ps.manifest ->> 'source', 'databricks') END,
    'counts', ps.counts,
    'databricks_published_at', NULL,
    'today', (now() AT TIME ZONE 'UTC')::date,
    'delete_after_days', app.c_job_delete_after_days(),
    'jobs', (SELECT coalesce(jsonb_agg(jsonb_build_array(
                j.job_key, j.row_hash, coalesce(j.posted_date, (j.first_seen_at AT TIME ZONE 'UTC')::date),
                coalesce(j.published_run_id LIKE 'fallback-%', false),
                EXISTS (SELECT 1 FROM app.user_job_state s
                        WHERE s.job_key = j.job_key AND (s.is_applied OR s.application_status <> 'not_applied')),
                CASE WHEN j.published_run_id LIKE 'fallback-%' THEN md5(coalesce(j.description, '')) END,
                coalesce(j.is_active, true)
              ) ORDER BY j.job_key), '[]'::jsonb)
             FROM app.jobs j))
FROM (SELECT 1) one LEFT JOIN app.pipeline_status ps ON ps.id = 1
"""


class FallbackError(RuntimeError):
    pass


def iso_utc(value):
    """Aware datetime -> 'YYYY-MM-DDTHH:MM:SS.ffffffZ' (04_gold_cleanup iso_utc); None stays None."""
    if value is None:
        return None
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def utc_now_iso():
    return iso_utc(datetime.now(timezone.utc))


def md5_text(text):
    """Postgres md5(coalesce(description, '')) for a UTF-8 database."""
    return hashlib.md5((text or "").encode("utf-8")).hexdigest()


def parse_state(doc):
    """pipeline_fallback_state() -> State; raises FallbackError for anything unexpected."""
    if not isinstance(doc, dict) or doc.get("format") != STATE_FORMAT:
        raise FallbackError("pipeline_fallback_state returned an unknown format (is the SQL applied?)")
    try:
        today = date.fromisoformat(str(doc["today"])[:10])
        days = int(doc["delete_after_days"])
        jobs = {}
        for item in doc.get("jobs") or []:
            key, digest, age, by_fallback, tracked, desc_md5, is_active = item
            jobs[key] = Existing(digest, date.fromisoformat(age[:10]) if age else None, bool(by_fallback), bool(tracked),
                                 desc_md5, is_active is not False)
    except (KeyError, TypeError, ValueError) as exc:
        raise FallbackError(f"pipeline_fallback_state: unexpected content ({type(exc).__name__}: {exc})") from None
    if days < 1:
        raise FallbackError("pipeline_fallback_state: delete_after_days must be >= 1")
    return State(doc.get("run_id"), doc.get("snapshot_at"), doc.get("published_at"), doc.get("source"), today, days, jobs,
                 doc.get("databricks_published_at"))


def select_candidates(clean_rows, state, decided_keys=frozenset()):
    """The clean rows worth enriching: new keys Databricks has not decided against, and earlier fallback rows whose
    description changed. Returns (candidates, Counter of the others)."""
    candidates, skipped = [], Counter()
    for row in clean_rows:
        existing = state.jobs.get(row["job_key"])
        if existing is None:
            if row["job_key"] in decided_keys:
                skipped["decided_by_databricks"] += 1
                continue
            candidates.append(row)
        elif not existing.by_fallback:
            skipped["published_by_databricks"] += 1
        elif existing.desc_md5 == md5_text(row["description"]):
            skipped["unchanged_fallback"] += 1
        else:
            candidates.append(row)
    return candidates, skipped


def app_row(row, result):
    """A clean row + its enrich() result -> the 26 app.jobs columns (publish_to_supabase.JOB_COLUMNS) + "h"."""
    record = {
        "job_key": row["job_key"],
        "source": row["source"],
        "company_name": row["company_name"],
        "title": row["title"],
        "location": row["location"],
        "posted_date": row["posted_date"].isoformat() if row["posted_date"] else None,
        "job_url": row["job_url"],
        "seniority_level": row.get("seniority_level"),
        "employment_type": row.get("employment_type"),
        "experience_min_years": result.get("experience_min_years"),
        "experience_max_years": result.get("experience_max_years"),
        "experience_level": result.get("experience_level"),
        "skills": list(result.get("skills") or []),
        "skill_groups": list(result.get("skill_groups") or []),
        "category": result.get("category"),
        "role_title": result.get("role_title"),
        "role_score": result.get("role_score"),
        "role_alternative": result.get("role_alternative"),
        "role_method": ROLE_METHOD,
        "first_seen_at": iso_utc(row["first_seen_at"]),
        "last_seen_at": iso_utc(row["last_seen_at"]),
        "times_seen": int(row["times_seen"]),
        "is_active": True,
        "description": row["description"],
        "job_function": row.get("job_function"),
        "industries": row.get("industries"),
    }
    if list(record) != JOB_COLUMNS:
        raise FallbackError("app row columns differ from publish_to_supabase.JOB_COLUMNS")
    record["h"] = row_hash(record)
    return record


def build_plan(candidates, results, state):
    """(rows to send, snapshot keys [[job_key, h]], stats). results: enrich() output for the candidates (by job_key)."""
    by_key = {result["job_key"]: result for result in results}
    cutoff = state.today - timedelta(days=state.delete_after_days)
    send, dropped, stats, excluded = {}, set(), Counter(), Counter()
    for row in candidates:
        result = by_key.get(row["job_key"])
        if result is None:
            raise FallbackError(f"enrich() returned no result for {row['job_key']}")
        existing = state.jobs.get(row["job_key"])
        if existing is not None and not existing.by_fallback:
            raise FallbackError("a Databricks row reached the plan")  # select_candidates never lets one through
        if not result.get("eligible"):
            for reason in str(result.get("exclusion_reason") or "excluded").split(","):
                excluded["non_english" if reason.startswith("non_english") else reason] += 1
            if existing is not None:
                dropped.add(row["job_key"])
                stats["dropped_fallback"] += 1
            continue
        if not result.get("role_title"):
            raise FallbackError(f"eligible job {row['job_key']} has no role_title")
        send[row["job_key"]] = app_row(row, result)
        stats["updated" if existing is not None else "new"] += 1

    keys = []
    for key, existing in sorted(state.jobs.items()):
        if key in send or key in dropped:
            continue
        if existing.age_date is None or existing.age_date >= cutoff:
            keys.append([key, existing.row_hash])
            stats["kept"] += 1
        elif not existing.tracked:
            stats["expired"] += 1  # the finish deletes it
        elif existing.is_active:
            stats["expired_tracked"] += 1  # the finish keeps it, inactive
        else:
            stats["inactive_tracked"] += 1  # kept inactive already: nothing changes
    keys.extend([key, row["h"]] for key, row in sorted(send.items()))
    stats["snapshot"] = len(keys)
    out = {name: stats.get(name, 0) for name in ("new", "updated", "kept", "expired", "expired_tracked",
                                                   "inactive_tracked", "dropped_fallback", "snapshot")}
    out["excluded"] = dict(sorted(excluded.items()))
    return Plan([send[key] for key in sorted(send)], keys, out)


def has_changes(plan):
    """False when publishing would change nothing (no row to send, nothing leaves the snapshot)."""
    stats = plan.stats
    return bool(stats["new"] or stats["updated"] or stats["expired"] or stats["expired_tracked"] or stats["dropped_fallback"])


def manifest(run_id, plan, extra=None, snapshot_at=None):
    """The pipeline_publish_finish manifest of a fallback publish (no files: the rows went with the batches)."""
    return {
        "format": FORMAT,
        "source": SOURCE,
        "run_id": run_id,
        "snapshot_at": snapshot_at or utc_now_iso(),
        "counts": {"jobs": len(plan.keys)},
        "fallback": {**plan.stats, **(extra or {})},
    }


def send(rpc, run_id, plan, doc, max_rows=500, max_bytes=900_000, log=print):
    """pipeline_publish (jobs, then every key from seq 0) and pipeline_publish_finish. Returns the finish result plus
    {"sent_rows", "written_rows", "protected"}. Idempotent: the same run again only rewrites changed rows, and a finish
    that already happened returns already_published."""
    if not run_id.startswith(RUN_ID_PREFIX):
        raise FallbackError(f"a fallback run_id starts with {RUN_ID_PREFIX!r}")
    envelope = 200
    written = protected = sent_batches = 0
    for seq, batch in enumerate(batches(plan.rows, max_rows, max_bytes - envelope)):
        result = rpc("pipeline_publish", {"batch": {"run_id": run_id, "kind": "jobs", "seq": seq, "rows": batch}}) or {}
        written += int(result.get("changed") or 0)
        protected += int(result.get("protected") or 0)
        sent_batches += 1
    log(f"[SENT] jobs: {len(plan.rows)} rows in {sent_batches} batches ({written} written, {protected} protected "
        f"Databricks rows left as they are)")
    key_batches = list(batches(plan.keys, max_rows * 10, max_bytes - envelope)) or [[]]
    for seq, batch in enumerate(key_batches):
        rpc("pipeline_publish", {"batch": {"run_id": run_id, "kind": "keys", "seq": seq, "keys": batch}})
    log(f"[SENT] keys: {len(plan.keys)} in {len(key_batches)} batches")
    started = time.monotonic()
    try:
        result = rpc("pipeline_publish_finish", {"run_id": run_id, "manifest": doc, "force": False}, timeout=180) or {}
    except Exception:
        # A finish that timed out on the client may still have committed: the live publish tells
        after = rpc("pipeline_fallback_state", {}) or {}
        if after.get("run_id") != run_id or after.get("snapshot_at") != doc["snapshot_at"]:
            raise
        log("[WARN] the finish call failed on the client, but the run is published")
        result = {"run_id": run_id}
    result = dict(result)
    result.update(sent_rows=len(plan.rows), written_rows=written, protected=protected,
                  finish_seconds=round(time.monotonic() - started, 1))
    return result
