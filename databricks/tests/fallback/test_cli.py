"""databricks/jobs/fallback_pipeline.py: when the fallback runs, a dry run and a publish end to end with the RPCs and the
enrichment faked, the outputs for the workflow, and the workflow wiring (offline).

    python -m unittest discover -s databricks/tests/fallback -t databricks/tests/fallback
"""
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import dotenv

DATABRICKS = Path(__file__).resolve().parents[2]
ROOT = DATABRICKS.parent
for _path in (str(DATABRICKS), str(DATABRICKS / "jobs")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

with mock.patch.object(dotenv, "load_dotenv", lambda *args, **kwargs: False):
    import fallback_pipeline  # noqa: E402
    import publish_to_supabase  # noqa: E402
    from fallback import clean as cleaner  # noqa: E402

TODAY = datetime.now(timezone.utc).date()
HEADER = ",".join(cleaner.BUSINESS_COLUMNS)
DESCRIPTION = "Design and run Spark and Python data pipelines for analytics teams across India. " * 2
SOURCES = ("workday", "greenhouse", "linkedin", "lever", "keka")
LEGACY = ("4" * 64)


def csv_line(job_id, title="Data Engineer", location="Pune, India", description=DESCRIPTION, posted=None, company="Acme"):
    posted = (posted or TODAY).strftime("%d/%m/%Y")
    values = [company, "lever", "", job_id, title, location, posted, f"https://jobs.example.test/{job_id}",
              description, posted, "0", "", "", "", ""]
    return ",".join('"' + value.replace('"', '""') + '"' for value in values)


def key(job_id, company="acme"):
    return cleaner.job_key("lever", company, job_id)


def fake_refs(root, user_export=None, labels=()):
    return {"india_aliases": ["pune", "india"], "refs_hash": "r" * 8}


def fake_enrich(rows, refs, embed_budget_s=300, embed=None):
    results = []
    for row in rows:
        eligible = "Sales" not in row["title"]
        results.append({"job_key": row["job_key"], "eligible": eligible,
                        "exclusion_reason": None if eligible else "out_of_scope", "language": "en",
                        "experience_min_years": 2, "experience_max_years": None, "experience_level": "Mid",
                        "skills": ["Python"], "skill_groups": ["Programming"], "category": "Data Engineering",
                        "role_title": "Data Engineer", "role_score": 0.7, "role_alternative": None,
                        "role_method": "fallback"})
    return results, {"embed": "lexical" if embed == "lexical" or not embed_budget_s else "bge-small", "rows": len(rows)}


class FakeSupabase:
    """pipeline_fallback_state / export / publish / finish over an in-memory app.jobs."""

    def __init__(self, jobs=(), source="databricks", published_at="2026-10-17T16:11:59.848752Z"):
        self.jobs = {job[0]: job for job in jobs}
        self.calls = []
        self.source = source
        self.published_at = published_at
        self.run_id = "111"
        self.snapshot_at = "2026-10-17T16:10:37.870771Z"

    def __call__(self, name, payload, timeout=60):
        self.calls.append((name, payload))
        if name == "pipeline_fallback_state":
            return {"format": "jobseeker.fallback_state.v1", "run_id": self.run_id, "snapshot_at": self.snapshot_at,
                    "published_at": self.published_at, "source": self.source, "counts": {}, "today": TODAY.isoformat(),
                    "delete_after_days": 7, "jobs": [list(job) for job in self.jobs.values()]}
        if name == "pipeline_export_user_data":
            return {"format": "jobseeker.user_data.v1", "custom_roles": [], "custom_skills": []}
        if name == "pipeline_publish":
            batch = payload["batch"]
            return {"accepted": len(batch.get("rows") or batch.get("keys") or []),
                    "changed": len(batch.get("rows") or []), "protected": 0}
        if name == "pipeline_publish_finish":
            self.run_id, self.snapshot_at = payload["run_id"], payload["manifest"]["snapshot_at"]
            return {"run_id": payload["run_id"], "deleted_jobs": 1, "counts": payload["manifest"]["counts"]}
        raise AssertionError(name)

    def names(self):
        return [name for name, _ in self.calls]


class CliTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.output = self.dir / "github_output"
        self.summary = self.dir / "summary.md"
        self.csv_dir = self.dir / "input"
        (self.csv_dir / "ats").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def write_csv(self, name, *lines):
        (self.csv_dir / "ats" / name).write_bytes(("\n".join([HEADER, *lines]) + "\n").encode("utf-8"))

    def outputs(self):
        if not self.output.exists():
            return {}
        return dict(line.split("=", 1) for line in self.output.read_text(encoding="utf-8").splitlines() if "=" in line)

    def main(self, argv, rpc=None, env=None):
        environ = {"GITHUB_OUTPUT": str(self.output), "GITHUB_STEP_SUMMARY": str(self.summary), "GITHUB_RUN_ID": "987",
                   "GITHUB_RUN_ATTEMPT": "2", "TRIGGER_DECISION": "", "TRIGGER_RESULT": "", "TRIGGER_RUN_ID": "",
                   "FALLBACK_FORCED": "", "FALLBACK_EMBED": "", **(env or {})}
        out = io.StringIO()
        with mock.patch.dict(os.environ, environ), \
                mock.patch.object(fallback_pipeline, "rest_rpc", lambda: rpc), \
                mock.patch.object(fallback_pipeline, "load_enrichment", lambda: (fake_refs, fake_enrich, "fallback-test")), \
                mock.patch.object(cleaner, "known_sources", lambda: SOURCES), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = fallback_pipeline.main(argv)
        return code, out.getvalue()


class NeededTest(CliTestCase):
    def test_rule(self):
        cases = [
            (("paused", "PAUSED"), True), (("", ""), True), (("started", "FAILED"), True),
            (("started_daily", "TIMEDOUT"), True), (("waiting", "INTERNAL_ERROR"), True), (("started", "ERROR"), True),
            (("started", "CANCELED"), True), (("started", "SUCCESS"), False), (("started", "TIMEOUT"), False),
            (("recent", "NONE"), False), (("started", "STARTED"), False), (("no_new", "SKIPPED"), False),
            (("started", ""), False),
        ]
        for (decision, result), expected in cases:
            with self.subTest(decision=decision, result=result):
                self.assertEqual(fallback_pipeline.fallback_needed(decision, result)[0], expected)
        self.assertTrue(fallback_pipeline.fallback_needed("started", "SUCCESS", forced=True)[0])
        self.assertTrue(fallback_pipeline.fallback_needed("no_new", "SKIPPED", forced=True)[0])

    def test_check_needed_writes_outputs(self):
        code, log = self.main(["--check-needed", "--decision", "paused", "--result", "PAUSED"])
        self.assertEqual(code, 0)
        self.assertEqual(self.outputs(), {"fallback": "true", "fallback_reason": "Databricks paused (FEATURE_DISABLED)"})
        self.assertIn("::notice::", log)
        self.output.unlink()
        self.main(["--check-needed", "--decision", "started", "--result", "SUCCESS"])
        self.assertEqual(self.outputs()["fallback"], "false")

    def test_cause_text(self):
        self.assertEqual(fallback_pipeline.cause_text("paused", "PAUSED", ""), "Databricks paused (FEATURE_DISABLED)")
        self.assertEqual(fallback_pipeline.cause_text("started", "FAILED", "77"), "Databricks run 77 ended FAILED")
        self.assertTrue(fallback_pipeline.cause_text("", "", "").startswith("Databricks could not be reached"))
        self.assertEqual(fallback_pipeline.cause_text("started", "SUCCESS", "77", forced=True), "Fallback forced by hand")

    def test_arguments(self):
        for argv in ([], ["--csv-dir", "x", "--from-volume"], ["--csv-dir", "x", "--run-id", "123"],
                     ["--from-volume", "--since-hours", "0"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                fallback_pipeline.parse_args(argv)
        self.assertEqual(fallback_pipeline.parse_args(["--input", "x"]).csv_dir, "x")
        with mock.patch.dict(os.environ, {"GITHUB_RUN_ID": "55", "GITHUB_RUN_ATTEMPT": "3"}):
            self.assertEqual(fallback_pipeline.default_run_id(), "fallback-55-3")
        with mock.patch.dict(os.environ, {"GITHUB_RUN_ID": ""}):
            self.assertRegex(fallback_pipeline.default_run_id(), r"^fallback-local-\d{8}T\d{6}Z$")


class RunTest(CliTestCase):
    def world(self):
        old = (TODAY - timedelta(days=9)).isoformat()
        live = (TODAY - timedelta(days=2)).isoformat()
        return FakeSupabase(jobs=[[key("DB1"), "h-db1", live, False, False, None, True],      # Databricks: never re-sent
                                  [LEGACY, "h-old", old, False, False, None, True]])          # past 7 days: leaves

    def test_dry_run_sends_nothing(self):
        self.write_csv("lever_20261019_093000.csv", csv_line("N1"), csv_line("DB1"), csv_line("S1", title="Sales Lead"),
                       csv_line("UK1", location="London, UK"), csv_line("SEEN", title="Data Engineer II"))
        seen = self.dir / "seen.json"
        seen.write_text(json.dumps({"generated_at": "x", "job_keys": [key("SEEN"), key("DB1")]}), encoding="utf-8")
        report = self.dir / "report.json"
        rpc = self.world()
        code, log = self.main(["--csv-dir", str(self.csv_dir), "--dry-run", "--seen-keys-file", str(seen),
                               "--report", str(report)], rpc)
        self.assertEqual(code, 0, log)
        self.assertNotIn("pipeline_publish", rpc.names())
        self.assertIn("[DRY RUN] would publish run fallback-987-2: 1 rows, 2 keys", log)
        doc = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual([row["job_key"] for row in doc["rows"]], [key("N1")])
        self.assertEqual(doc["stats"]["excluded"], {"out_of_scope": 1})
        self.assertEqual(doc["extra"]["skipped"], {"decided_by_databricks": 1, "published_by_databricks": 1})
        self.assertNotIn("description", doc["rows"][0])

    def test_publish(self):
        self.write_csv("lever_20261019_093000.csv", csv_line("N1"), csv_line("N2", posted=TODAY - timedelta(days=1)),
                       csv_line("DB1"))
        rpc = self.world()
        code, log = self.main(["--csv-dir", str(self.csv_dir), "--no-seen-keys", "--no-embed"], rpc,
                              env={"TRIGGER_DECISION": "paused", "TRIGGER_RESULT": "PAUSED"})
        self.assertEqual(code, 0, log)
        self.assertEqual(rpc.names(), ["pipeline_fallback_state", "pipeline_export_user_data", "pipeline_publish",
                                       "pipeline_publish", "pipeline_publish_finish"])
        jobs = rpc.calls[2][1]["batch"]
        self.assertEqual((jobs["run_id"], jobs["kind"], jobs["seq"]), ("fallback-987-2", "jobs", 0))
        self.assertEqual(sorted(row["job_key"] for row in jobs["rows"]), sorted([key("N1"), key("N2")]))
        self.assertTrue(all(row["h"] == publish_to_supabase.row_hash(row) for row in jobs["rows"]))
        keys = dict(map(tuple, rpc.calls[3][1]["batch"]["keys"]))
        self.assertEqual(set(keys), {key("N1"), key("N2"), key("DB1")})
        self.assertEqual(keys[key("DB1")], "h-db1")
        manifest = rpc.calls[4][1]["manifest"]
        self.assertEqual((manifest["source"], manifest["counts"], manifest["fallback"]["embed"]),
                         ("github_fallback", {"jobs": 3}, "lexical"))
        self.assertEqual(manifest["fallback"]["trigger"], {"decision": "paused", "result": "PAUSED", "run_id": None,
                                                           "forced": False})
        outputs = self.outputs()
        self.assertEqual((outputs["published"], outputs["new"], outputs["expired"], outputs["deleted"], outputs["run_id"]),
                         ("true", "2", "1", "1", "fallback-987-2"))
        self.assertEqual(outputs["message"], "Databricks paused (FEATURE_DISABLED); the GitHub fallback published 2 new "
                                             "jobs, removed 1 past 7 days; 3 jobs live")
        self.assertIn("**GitHub fallback:**", self.summary.read_text(encoding="utf-8"))

    def test_nothing_to_publish(self):
        rpc = FakeSupabase(jobs=[[key("DB1"), "h-db1", TODAY.isoformat(), False, False, None, True]])
        self.write_csv("lever_20261019_093000.csv", csv_line("DB1"))
        code, log = self.main(["--csv-dir", str(self.csv_dir), "--no-seen-keys"], rpc)
        self.assertEqual(code, 0, log)
        self.assertNotIn("pipeline_publish_finish", rpc.names())
        self.assertEqual(self.outputs()["published"], "false")
        self.assertIn("nothing new to publish", self.outputs()["message"])

    def test_skip_when_databricks_published_during_the_run(self):
        rpc = FakeSupabase(published_at="2026-10-19T05:10:00.000000Z")
        code, log = self.main(["--csv-dir", str(self.csv_dir), "--skip-if-published-since", "2026-10-19T05:00:00Z"], rpc)
        self.assertEqual(code, 0, log)
        self.assertEqual(rpc.names(), ["pipeline_fallback_state"])
        self.assertEqual(self.outputs()["published"], "false")
        # an earlier publish, or a fallback one, does not stop it
        rpc = FakeSupabase(published_at="2026-10-19T04:10:00.000000Z")
        self.write_csv("lever_20261019_093000.csv", csv_line("N1"))
        self.main(["--csv-dir", str(self.csv_dir), "--skip-if-published-since", "2026-10-19T05:00:00Z", "--no-seen-keys"], rpc)
        self.assertIn("pipeline_publish_finish", rpc.names())
        # paused: a Databricks publish since the decision is an older snapshot catching up, without this run's jobs
        rpc = FakeSupabase(published_at="2026-10-19T05:10:00.000000Z")
        code, log = self.main(["--csv-dir", str(self.csv_dir), "--skip-if-published-since", "2026-10-19T05:00:00Z",
                               "--no-seen-keys"], rpc, env={"TRIGGER_DECISION": "paused", "TRIGGER_RESULT": "PAUSED"})
        self.assertEqual(code, 0, log)
        self.assertIn("pipeline_publish_finish", rpc.names())

    def test_failure_exits_1(self):
        def broken(name, payload, timeout=60):
            raise RuntimeError("pipeline_fallback_state failed with 404: function not found")

        code, log = self.main(["--csv-dir", str(self.csv_dir)], broken)
        self.assertEqual(code, 1)
        self.assertIn("[ERROR] GitHub fallback failed: RuntimeError", log)
        self.assertEqual(self.outputs()["published"], "false")

    def test_direct_connections_to_supabase_are_dry_run_only(self):
        args = fallback_pipeline.parse_args(["--csv-dir", "x", "--target-db-url-env", "FB_TEST_URL"])
        for url in ("postgresql://postgres.abc:pw@aws-0-ap-south-1.pooler.supabase.com:5432/postgres",
                    "postgresql://postgres:pw@db.abcdefgh.supabase.co:5432/postgres"):
            with self.subTest(url=url), mock.patch.dict(os.environ, {"FB_TEST_URL": url}):
                with self.assertRaises(PermissionError):
                    fallback_pipeline.connect(args)
        self.assertIsNone(fallback_pipeline.SUPABASE_HOST_RE.search("postgresql://postgres@127.0.0.1:55441/fb"))
        # keyword DSNs, multi-host URLs and query-string hosts are recognised too; unparseable ones are refused
        for url in ("host=db.abcdefgh.supabase.co port=5432 user=postgres", "postgresql:///postgres?host=db.x.supabase.co",
                    "postgresql://u@h1.example.com,db.x.supabase.co:5432/postgres", "not a dsn = ="):
            with self.subTest(url=url):
                self.assertTrue(fallback_pipeline.is_supabase_host(url))
        for url in ("postgresql://postgres@127.0.0.1:55441/fb", "host=localhost port=5432 dbname=fb"):
            with self.subTest(url=url):
                self.assertFalse(fallback_pipeline.is_supabase_host(url))


class WorkflowTest(unittest.TestCase):
    def test_wiring(self):
        workflow = (ROOT / ".github" / "workflows" / "databricks-scrapers.yml").read_text(encoding="utf-8")
        fallback_job = workflow[workflow.index("\n  fallback:\n"):]
        for needle in ("needs: [pipeline, publish]",
                       "if: ${{ always() && !cancelled() && needs.pipeline.outputs.fallback == 'true' }}",
                       "group: supabase-publish", "pattern: '*-csv'", "merge-multiple: true",
                       "python databricks/jobs/fallback_pipeline.py \"${args[@]}\"", "--skip-if-published-since",
                       "if: steps.publish.outputs.published == 'true'", "--decision fallback",
                       "MESSAGE: ${{ steps.publish.outputs.message }}", "TRIGGER_DECISION: ${{ needs.pipeline.outputs.decision }}",
                       "DECISION_RUN_ATTEMPT: ${{ needs.pipeline.outputs.attempt }}"):
            self.assertIn(needle, fallback_job)
        for name in ("result", "run_id", "uploaded", "new_files", "new_jobs", "force", "fallback", "checked_at", "attempt"):
            self.assertRegex(workflow, rf"\n      {name}: \$\{{\{{ steps\.\w+\.outputs\.\w+ \}}\}}")
        self.assertIn("--check-needed --decision \"$DECISION\" --result \"$RESULT\"", workflow)
        self.assertIn("ATS_PARALLEL: '9'", workflow)
        # the publish job and the hourly publisher share the concurrency group, so publishes never overlap
        hourly = (ROOT / ".github" / "workflows" / "publish-supabase.yml").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"group: supabase-publish", workflow)), 2)
        self.assertIn("group: supabase-publish", hourly)


if __name__ == "__main__":
    unittest.main()
