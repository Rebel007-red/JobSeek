"""Validation harness for the fallback enrichment against Databricks' own output (read-only).

Ground truth: app.jobs rows published by Databricks (published_run_id NOT LIKE 'fallback-%'), read through
SUPABASE_DB_URL (the pooler; psycopg, read-only session). Nothing is written anywhere.

* Mode A (always): every Databricks row is rebuilt as a CleanRow (title, description, seniority_level) and enriched
  in chunks of --chunk rows (a typical fallback run; the lexical idf and the embedding budget are per call). Compared:
  skills precision / recall, experience (min, max) exact, experience_level exact, language (rows marked non-English),
  role exact, category, scope recall (Databricks-eligible rows the fallback also publishes). The same metrics on the
  ATS rows alone (mode_a.ats, report ats_gates; informational): the fallback only serves the ATS Scrapers' jobs, while
  app.jobs is mostly LinkedIn.
* Mode B (--csv-dir + --seen-keys): scraper CSVs Databricks ingested before its last snapshot (landing volume files or
  workflow artifacts) and the config/ats_seen_keys.json that snapshot's run wrote. Truth only for keys Databricks
  processed (in the seen keys) inside the 7-day window of that snapshot: eligible = key in app.jobs, excluded = not.
  The CSVs go through fallback.clean (the production cleaning). Gives scope precision (fallback-published rows
  Databricks also published), recall on fresh rows, and job_key_published_found = the share of cleaned rows whose key
  is in the seen keys (that run ingested every one of them, so anything below 1.0 is a job_key / cleaning mismatch).
  A gate whose mode ran but produced no value (e.g. no mode B rows) fails.

    python databricks/fallback/validate.py [--embed auto|lexical] [--chunk 300] [--limit N]
        [--csv-dir DIR --seen-keys FILE] [--cache FILE] [--out report.json] [--scope-margin X]

Prints a JSON report (metrics, gates, the 20 most frequent role and category confusions) and writes it to --out.
Exit 0 when every gate passes, 2 when one fails. Loads databricks/.env and the repo .env (SUPABASE_DB_URL).
"""
import argparse
import collections
import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATABRICKS = HERE.parent
ROOT = DATABRICKS.parent
if str(DATABRICKS) not in sys.path:
    sys.path.insert(0, str(DATABRICKS))

from fallback import embed as embedding  # noqa: E402
from fallback.enrich import SCOPE_REASON, enrich  # noqa: E402
from fallback.references import load_refs  # noqa: E402


# Gates (design section 5): (metric, minimum or maximum, target with embeddings, target lexical)
GATES = [
    ("a.skills_precision", ">=", 0.98, 0.98),
    ("a.skills_recall", ">=", 0.85, 0.85),
    ("a.experience_exact", ">=", 0.95, 0.95),
    ("a.experience_level_exact", ">=", 0.97, 0.97),
    ("a.non_english_share", "<=", 0.01, 0.01),
    ("a.role_exact", ">=", 0.58, 0.55),
    ("a.category_exact", ">=", 0.80, 0.72),
    ("a.scope_recall", ">=", 0.95, 0.85),
    ("b.scope_precision", ">=", 0.85, 0.85),
    ("b.job_key_published_found", ">=", 1.0, 1.0),
]

JOBS_SQL = """
SELECT job_key, source, company_name, title, location, posted_date::text AS posted_date, seniority_level,
       experience_min_years, experience_max_years, experience_level, skills, skill_groups, category, role_title,
       role_score, role_alternative, role_method, first_seen_at::text AS first_seen_at, is_active, description,
       published_run_id
FROM app.jobs
WHERE coalesce(published_run_id, '') NOT LIKE 'fallback-%'
"""


def load_env():
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(DATABRICKS / ".env")
    load_dotenv(ROOT / ".env")


def fetch_truth(db_url):
    """Databricks rows of app.jobs, the app reference tables, custom entries and profile skills (read-only)."""
    import psycopg
    with psycopg.connect(db_url, connect_timeout=20) as conn:
        conn.read_only = True
        cur = conn.cursor()

        def rows(sql):
            cur.execute(sql)
            columns = [d.name for d in cur.description]
            return [dict(zip(columns, row)) for row in cur.fetchall()]

        truth = {"jobs": rows(JOBS_SQL)}
        truth["ref_roles"] = rows("SELECT role_title, category, in_scope FROM app.ref_roles")
        truth["ref_skills"] = rows("SELECT skill, skill_group, aliases FROM app.ref_skills")
        truth["ref_cities"] = rows("SELECT alias, city, state FROM app.ref_cities")
        truth["custom_roles"] = rows("SELECT role_title, status, category, description FROM app.custom_roles")
        truth["custom_skills"] = rows("SELECT skill FROM app.custom_skills")
        # only what 03 reads from profiles (no ids beyond the 'default' marker, no emails)
        truth["profiles"] = [
            {"profile_id": "default" if row["is_default"] else "user", "skills": row["skills"]}
            for row in rows("SELECT profile_id::text = 'default' AS is_default, "
                            "coalesce(skills, '{}') || coalesce(also_skills, '{}') AS skills FROM app.user_profile")
        ]
        truth["status"] = rows("SELECT run_id, snapshot_at::text AS snapshot_at, published_at::text AS published_at "
                               "FROM app.pipeline_status")
    return truth


def _json_default(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def ratio(numerator, denominator):
    return round(numerator / denominator, 4) if denominator else None


def compare_refs(refs, truth):
    """The notebook references equal app.ref_* on the overlapping columns."""
    def norm_skills(rows):
        return {r["skill"]: (r["skill_group"], sorted(r["aliases"] or [])) for r in rows}
    return {
        "roles": {r["role_title"]: (r["category"], bool(r["in_scope"])) for r in refs.roles if r["role_title"] in
                  {x["role_title"] for x in truth["ref_roles"]}} ==
                 {r["role_title"]: (r["category"], bool(r["in_scope"])) for r in truth["ref_roles"]},
        "skills": norm_skills(refs.skills) == norm_skills(truth["ref_skills"]),
        "cities": {r["alias"]: (r["city"], r["state"]) for r in refs.india_locations} ==
                  {r["alias"]: (r["city"], r["state"]) for r in truth["ref_cities"]},
    }


def enrich_in_chunks(rows, refs, chunk, embed, scope_margin, budget):
    """enrich() per chunk of rows (one model load). Returns (results, merged stats)."""
    model, load_seconds, error = (None, 0.0, None)
    if embed != "lexical":
        model, load_seconds, error = embedding.FastEmbedModel.load()
    results, totals = [], collections.Counter()
    seconds = []
    for start in range(0, len(rows), chunk):
        part = rows[start: start + chunk]
        began = time.monotonic()
        out, stats = enrich(part, refs, embed=embed if model is not None else "lexical", model=model,
                            scope_margin=scope_margin, embed_budget_s=budget)
        seconds.append((len(part), time.monotonic() - began))
        results.extend(out)
        totals.update({k: v for k, v in stats.items() if isinstance(v, (int, float)) and not isinstance(v, bool)})
        for method, n in stats["vectors"].items():
            totals[f"vectors.{method}"] += n
    n_rows = sum(n for n, _ in seconds)
    return results, {"model": getattr(model, "label", None), "model_load_seconds": round(load_seconds, 2),
                     "model_error": error, "chunks": len(seconds),
                     "seconds_total": round(sum(s for _, s in seconds), 1),
                     "seconds_per_row": round(sum(s for _, s in seconds) / max(n_rows, 1), 4),
                     "embedded": totals["embedded"], "lexical": totals["lexical"],
                     "vectors": {k[8:]: v for k, v in totals.items() if k.startswith("vectors.")}}


def _mode_a_metrics(pairs, in_scope):
    """Metrics over (truth job, fallback result) pairs."""
    tp = fp = fn = exp_ok = level_ok = non_english = title_oos = role_oos = role_ok = cat_ok = eligible = 0
    by_method = collections.defaultdict(lambda: [0, 0])
    role_confusions, category_confusions = collections.Counter(), collections.Counter()
    for job, res in pairs:
        truth_skills, skills = set(job["skills"] or []), set(res["skills"])
        tp += len(skills & truth_skills)
        fp += len(skills - truth_skills)
        fn += len(truth_skills - skills)
        exp_ok += (res["experience_min_years"], res["experience_max_years"]) == (job["experience_min_years"], job["experience_max_years"])
        level_ok += res["experience_level"] == job["experience_level"]
        reasons = (res["exclusion_reason"] or "").split(",")
        non_english += any(r.startswith("non_english:") for r in reasons)
        if SCOPE_REASON in reasons:
            if res["role_title"] is None:
                title_oos += 1
            else:
                role_oos += 1
        eligible += res["eligible"]
        if res["role_title"] is not None:
            hit = res["role_title"] == job["role_title"]
            role_ok += hit
            cat_ok += res["category"] == job["category"]
            by_method[job["role_method"] or "none"][0] += hit
            by_method[job["role_method"] or "none"][1] += 1
            if not hit:
                role_confusions[(job["role_title"], res["role_title"])] += 1
            if res["category"] != job["category"]:
                category_confusions[(job["category"], res["category"])] += 1
    n = len(pairs)
    return {
        "rows": n,
        "truth_in_scope_share": ratio(sum(j["role_title"] in in_scope for j, _ in pairs), n),
        "skills_precision": ratio(tp, tp + fp),
        "skills_recall": ratio(tp, tp + fn),
        "experience_exact": ratio(exp_ok, n),
        "experience_level_exact": ratio(level_ok, n),
        "non_english_share": ratio(non_english, n),
        "non_english": non_english,
        "role_exact": ratio(role_ok, n),
        "category_exact": ratio(cat_ok, n),
        "role_exact_by_databricks_method": {m: ratio(ok, total) for m, (ok, total) in sorted(by_method.items())},
        "scope_recall": ratio(eligible, n),
        "excluded_title_rule": title_oos,
        "excluded_role_scope": role_oos,
        "top_role_confusions": [[a, b, c] for (a, b), c in role_confusions.most_common(20)],
        "top_category_confusions": [[a, b, c] for (a, b), c in category_confusions.most_common(20)],
    }


def mode_a(jobs, refs, *, chunk, embed, scope_margin, budget):
    """All Databricks rows, plus the same metrics on the ATS rows alone (mode_a.ats): the fallback only ever processes
    the ATS Scrapers' CSVs, while app.jobs is mostly LinkedIn (no fallback), whose longer descriptions match better."""
    rows = [{"job_key": j["job_key"], "title": j["title"], "description": j["description"],
             "seniority_level": j["seniority_level"], "location": j["location"]} for j in jobs]
    results, run = enrich_in_chunks(rows, refs, chunk, embed, scope_margin, budget)
    in_scope = {r["role_title"] for r in refs.roles if r["in_scope"]}
    pairs = list(zip(jobs, results))
    report = _mode_a_metrics(pairs, in_scope)
    report["run"] = run
    ats = [(job, res) for job, res in pairs if (job.get("source") or "").lower() != "linkedin"]
    report["ats"] = {key: value for key, value in _mode_a_metrics(ats, in_scope).items()
                     if not key.startswith("top_")} if ats else None
    report["by_source"] = dict(collections.Counter(job.get("source") for job in jobs))
    return report


# ---------------------------------------------------------------------------------------------------- mode B
def load_mode_b_rows(csv_dir, cutoff, india_aliases, today, window_days):
    """The fallback's own cleaning (fallback.clean: the 02 rules, India, window, newest sighting with a description) over
    the CSVs written before cutoff (UTC), as the snapshot's Databricks run saw them."""
    from fallback import clean
    sources = sorted({path.name.split("_", 1)[0].lower() for path in Path(csv_dir).rglob("*.csv")})
    raw, _ = clean.load_csv_dir(csv_dir, sources=sources)  # sources given: no registry (scraper) import needed
    raw = [row for row in raw if not cutoff or row["_file_time"] < cutoff]
    rows, stats = clean.clean(raw, india_aliases, today, window_days)
    return rows, stats


def mode_b(csv_dir, seen_keys_file, truth_jobs, refs, snapshot_at, *, chunk, embed, scope_margin, budget, window_days=7):
    seen_doc = json.loads(Path(seen_keys_file).read_text(encoding="utf-8"))
    seen = set(seen_doc.get("job_keys") or [])
    published = {j["job_key"] for j in truth_jobs}
    window_start = snapshot_at.date() - timedelta(days=window_days)
    rows, clean_stats = load_mode_b_rows(csv_dir, snapshot_at, refs.india_aliases, snapshot_at.date(), window_days)
    # Every cleaned row (India, in the window, with a description) of a CSV that run ingested is in its silver with a
    # description, so its key must be in the seen keys: a job_key or cleaning mismatch shows here (not tautological)
    candidates = [r for r in rows if r["job_key"] in seen]
    results, run = enrich_in_chunks(candidates, refs, chunk, embed, scope_margin, budget)
    tp = fp = fn = tn = 0
    reasons = collections.Counter()
    false_positives = []
    for row, res in zip(candidates, results):
        truth = row["job_key"] in published
        if res["eligible"] and truth:
            tp += 1
        elif res["eligible"]:
            fp += 1
            false_positives.append([row["title"], res["role_title"]])
        elif truth:
            fn += 1
            reasons[res["exclusion_reason"]] += 1
        else:
            tn += 1
    return {
        "clean": clean_stats,
        "rows": len(candidates),
        "by_source": dict(collections.Counter(r["source"] for r in candidates)),
        "databricks_published": tp + fn,
        "databricks_excluded": fp + tn,
        "job_key_published_found": ratio(len(candidates), len(rows)),
        "job_keys_not_seen_by_source": dict(collections.Counter(r["source"] for r in rows if r["job_key"] not in seen)),
        "scope_precision": ratio(tp, tp + fp),
        "scope_recall": ratio(tp, tp + fn),
        "excluded_agreement": ratio(tn, tn + fp),
        "missed_published_reasons": dict(reasons),
        "false_positive_examples": false_positives[:20],
        "seen_keys_generated_at": seen_doc.get("generated_at"),
        "window_start": window_start.isoformat(),
        "run": run,
    }


def evaluate_gates(report, embedded):
    gates = []
    for metric, op, target_embed, target_lexical in GATES:
        section, name = metric.split(".")
        ran = f"mode_{section}" in report
        value = (report.get(f"mode_{section}") or {}).get(name)
        target = target_embed if embedded else target_lexical
        if value is None:  # not run: not evaluated; run without data (e.g. no mode B rows): failed
            gates.append({"metric": metric, "value": None, "target": f"{op} {target}", "pass": False if ran else None})
            continue
        passed = value >= target if op == ">=" else value <= target
        gates.append({"metric": metric, "value": value, "target": f"{op} {target}", "pass": passed})
    return gates


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--embed", choices=("auto", "lexical"), default="auto")
    parser.add_argument("--chunk", type=int, default=300, help="rows per enrich() call (a typical fallback run)")
    parser.add_argument("--limit", type=int, default=0, help="mode A on the first N rows only")
    parser.add_argument("--scope-margin", type=float, default=None, help="default: enrich.py per vector type")
    parser.add_argument("--budget", type=float, default=300.0, help="embedding budget per enrich() call, seconds")
    parser.add_argument("--csv-dir", type=Path)
    parser.add_argument("--seen-keys", type=Path)
    parser.add_argument("--cache", type=Path, help="read / write the fetched ground truth here (JSON)")
    parser.add_argument("--skip-a", action="store_true", help="mode B only")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)

    if args.cache and args.cache.exists():
        truth = json.loads(args.cache.read_text(encoding="utf-8"))
    else:
        load_env()
        db_url = (os.getenv("SUPABASE_DB_URL") or "").strip().strip('"')
        if not db_url:
            print("SUPABASE_DB_URL is not set", file=sys.stderr)
            return 1
        truth = fetch_truth(db_url)
        if args.cache:
            args.cache.write_text(json.dumps(truth, default=_json_default), encoding="utf-8")

    user_export = {"custom_roles": truth["custom_roles"], "custom_skills": truth["custom_skills"],
                   "profiles": truth["profiles"]}
    refs = load_refs(ROOT, user_export=user_export)
    jobs = sorted(truth["jobs"], key=lambda j: j["job_key"])
    report = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "embed": args.embed,
              "chunk": args.chunk, "scope_margin": args.scope_margin, "refs_hash": refs.refs_hash,
              "refs_equal_app": compare_refs(refs, truth), "custom_roles_active": refs.custom_roles_active,
              "custom_skills": len(refs.custom_skills)}
    if not args.skip_a:
        report["mode_a"] = mode_a(jobs[: args.limit] if args.limit else jobs, refs, chunk=args.chunk, embed=args.embed,
                                  scope_margin=args.scope_margin, budget=args.budget)
    if args.csv_dir and args.seen_keys:
        status = sorted(truth["status"], key=lambda s: s["snapshot_at"] or "")[-1]
        snapshot_at = datetime.fromisoformat(status["snapshot_at"].replace(" ", "T")).astimezone(timezone.utc)
        report["mode_b"] = mode_b(args.csv_dir, args.seen_keys, truth["jobs"], refs, snapshot_at, chunk=args.chunk,
                                  embed=args.embed, scope_margin=args.scope_margin, budget=args.budget)
    embedded = bool((report.get("mode_a") or report.get("mode_b") or {}).get("run", {}).get("embedded"))
    report["gates"] = evaluate_gates(report, embedded)
    # Informational (not in the exit code): the mode A gates on the ATS rows alone, the population the fallback serves
    if (report.get("mode_a") or {}).get("ats"):
        report["ats_gates"] = [gate for gate in evaluate_gates({"mode_a": report["mode_a"]["ats"]}, embedded)
                               if gate["metric"].startswith("a.")]
    text = json.dumps(report, indent=2, default=_json_default, ensure_ascii=False)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    print(text)
    return 2 if any(g["pass"] is False for g in report["gates"]) else 0


if __name__ == "__main__":
    sys.exit(main())
