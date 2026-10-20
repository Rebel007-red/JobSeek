"""fallback/publish.py: the merge with app.jobs, the app rows and the RPC sequence (offline, RPC faked).

    python -m unittest discover -s databricks/tests/fallback -t databricks/tests/fallback
"""
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import dotenv

DATABRICKS = Path(__file__).resolve().parents[2]
for _path in (str(DATABRICKS), str(DATABRICKS / "jobs")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

# The modules load databricks/.env and the repo .env on import; these tests must never see real credentials
with mock.patch.object(dotenv, "load_dotenv", lambda *args, **kwargs: False):
    import publish_to_supabase  # noqa: E402
    from fallback import publish  # noqa: E402

TODAY = date(2026, 10, 19)
T0 = datetime(2026, 10, 19, 4, 0, tzinfo=timezone.utc)


def state_doc(*jobs, today=TODAY, **extra):
    return {"format": "jobseeker.fallback_state.v1", "run_id": "111", "snapshot_at": "2026-10-17T16:10:37.870771Z",
            "published_at": "2026-10-17T16:11:59.848752Z", "source": "databricks", "counts": {"jobs": len(jobs)},
            "databricks_published_at": "2026-10-17T16:11:59.848752Z", "today": today.isoformat(),
            "delete_after_days": 7, "jobs": [list(job) for job in jobs], **extra}


def existing(key, age, by_fallback=False, tracked=False, description=None, digest=None, is_active=True):
    return [key, digest or f"hash-{key[:4]}", age.isoformat() if age else None, by_fallback, tracked,
            publish.md5_text(description) if by_fallback else None, is_active]


def clean_row(key, description="Spark and Python pipelines for analytics. " * 3, **fields):
    row = {"job_key": key, "source": "lever", "ats_type": "lever", "company_name": "Acme", "job_id": key[:6],
           "title": "Data Engineer", "location": "Pune, India", "posted_date": date(2026, 10, 18),
           "job_url": f"https://jobs.example.test/{key[:6]}", "description": description, "seniority_level": None,
           "employment_type": "Full-time", "job_function": None, "industries": None, "first_seen_at": T0,
           "last_seen_at": T0 + timedelta(hours=6), "times_seen": 2}
    row.update(fields)
    return row


def result(key, eligible=True, reason=None, **fields):
    out = {"job_key": key, "eligible": eligible, "exclusion_reason": reason, "language": "en",
           "experience_min_years": 3, "experience_max_years": 5, "experience_level": "Mid", "skills": ["Python"],
           "skill_groups": ["Programming"], "category": "Data Engineering",
           "role_title": "Data Engineer" if eligible else None, "role_score": 0.71, "role_alternative": "ETL Developer",
           "role_method": "fallback"}
    out.update(fields)
    return out


K = {name: (name * 64)[:64] for name in ("a", "b", "c", "d", "e", "f", "0", "1", "2")}


class StateTest(unittest.TestCase):
    def test_parse(self):
        state = publish.parse_state(state_doc(existing(K["a"], date(2026, 10, 12)), existing(K["b"], None, True, True, "x")))
        self.assertEqual((state.today, state.delete_after_days, state.source), (TODAY, 7, "databricks"))
        self.assertEqual(state.jobs[K["a"]], publish.Existing("hash-aaaa", date(2026, 10, 12), False, False, None, True))
        self.assertEqual(state.jobs[K["b"]].desc_md5, publish.md5_text("x"))
        self.assertIsNone(state.jobs[K["b"]].age_date)

    def test_bad_documents(self):
        for doc in (None, [], {"format": "x"}, state_doc(delete_after_days=0), {**state_doc(), "today": "soon"},
                    state_doc(["short"])):
            with self.subTest(doc=str(doc)[:60]):
                with self.assertRaises(publish.FallbackError):
                    publish.parse_state(doc)


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.state = publish.parse_state(state_doc(
            existing(K["a"], date(2026, 10, 15)),                              # Databricks, live
            existing(K["b"], date(2026, 10, 11)),                              # Databricks, past 7 days
            existing(K["c"], date(2026, 10, 10), tracked=True),                # Databricks, old but tracked
            existing(K["d"], date(2026, 10, 16), by_fallback=True, description="old text " * 10),
            existing(K["e"], date(2026, 10, 16), by_fallback=True, description="same text " * 10),
            existing(K["f"], date(2026, 10, 12)),                              # exactly today - 7: still live
            existing(K["0"], None),                                            # no job date: live
            existing(K["2"][:63] + "9", date(2026, 10, 1), tracked=True, is_active=False),  # kept inactive already
        ))

    def test_select_candidates(self):
        rows = [clean_row(K["a"]), clean_row(K["d"], description="new text " * 10), clean_row(K["e"], description="same text " * 10),
                clean_row(K["1"]), clean_row(K["2"])]
        candidates, skipped = publish.select_candidates(rows, self.state, decided_keys={K["2"]})
        self.assertEqual([row["job_key"] for row in candidates], [K["d"], K["1"]])
        self.assertEqual(dict(skipped), {"published_by_databricks": 1, "unchanged_fallback": 1, "decided_by_databricks": 1})

    def test_plan(self):
        candidates = [clean_row(K["d"], description="new text " * 10), clean_row(K["1"]), clean_row(K["2"])]
        results = [result(K["d"]), result(K["1"]), result(K["2"], eligible=False, reason="non_english:de")]
        plan = publish.build_plan(candidates, results, self.state)
        self.assertEqual([row["job_key"] for row in plan.rows], [K["1"], K["d"]])  # by job_key
        self.assertEqual(plan.stats, {"new": 1, "updated": 1, "kept": 4, "expired": 1, "expired_tracked": 1,
                                      "inactive_tracked": 1, "dropped_fallback": 0, "snapshot": 6,
                                      "excluded": {"non_english": 1}})
        keys = dict(plan.keys)
        self.assertEqual(set(keys), {K["a"], K["e"], K["f"], K["0"], K["d"], K["1"]})
        self.assertEqual(keys[K["a"]], "hash-aaaa")  # kept rows keep their current hash
        self.assertEqual(keys[K["1"]], plan.rows[0]["h"])
        self.assertNotIn(K["b"], keys)
        self.assertNotIn(K["c"], keys)  # left out: the finish keeps it (tracked) as inactive
        self.assertTrue(publish.has_changes(plan))

    def test_app_row(self):
        row = publish.app_row(clean_row(K["1"]), result(K["1"], skills=None, skill_groups=None))
        self.assertEqual(list(row), [*publish_to_supabase.JOB_COLUMNS, "h"])
        self.assertEqual(row["h"], publish_to_supabase.row_hash(row))
        self.assertEqual((row["role_method"], row["is_active"], row["skills"], row["skill_groups"]), ("fallback", True, [], []))
        self.assertEqual((row["posted_date"], row["first_seen_at"], row["last_seen_at"]),
                         ("2026-10-18", "2026-10-19T04:00:00.000000Z", "2026-10-19T10:00:00.000000Z"))
        self.assertEqual(publish_to_supabase.parse_ts(row["first_seen_at"]), T0)  # the publisher reads it back
        self.assertNotIn("language", row)

    def test_ineligible_fallback_row_leaves_and_errors(self):
        plan = publish.build_plan([clean_row(K["d"], description="other " * 20)], [result(K["d"], eligible=False, reason="out_of_scope")],
                                  self.state)
        self.assertEqual((plan.rows, plan.stats["dropped_fallback"]), ([], 1))
        self.assertNotIn(K["d"], dict(plan.keys))
        with self.assertRaises(publish.FallbackError):
            publish.build_plan([clean_row(K["1"])], [], self.state)  # no result
        with self.assertRaises(publish.FallbackError):
            publish.build_plan([clean_row(K["a"])], [result(K["a"])], self.state)  # a Databricks row
        with self.assertRaises(publish.FallbackError):
            publish.build_plan([clean_row(K["1"])], [result(K["1"], role_title=None)], self.state)

    def test_nothing_to_do(self):
        state = publish.parse_state(state_doc(existing(K["a"], date(2026, 10, 15)),
                                              existing(K["b"], date(2026, 9, 1), tracked=True, is_active=False)))
        plan = publish.build_plan([], [], state)
        self.assertFalse(publish.has_changes(plan))  # a tracked job kept inactive already is no change
        self.assertEqual(plan.keys, [[K["a"], "hash-aaaa"]])

    def test_manifest(self):
        plan = publish.Plan([], [[K["a"], "h"]], {"new": 0})
        doc = publish.manifest("fallback-1-1", plan, {"embed": "lexical"}, snapshot_at="2026-10-19T04:00:00.000000Z")
        self.assertEqual(doc, {"format": "jobseeker.publish.v1", "source": "github_fallback", "run_id": "fallback-1-1",
                               "snapshot_at": "2026-10-19T04:00:00.000000Z", "counts": {"jobs": 1},
                               "fallback": {"new": 0, "embed": "lexical"}})
        self.assertRegex(publish.manifest("fallback-1-1", plan)["snapshot_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z$")


class SendTest(unittest.TestCase):
    def fake(self, finish=None):
        calls = []

        def rpc(name, payload, timeout=60):
            calls.append((name, payload))
            if name == "pipeline_publish":
                batch = payload["batch"]
                return {"accepted": len(batch.get("rows") or batch.get("keys")), "changed": len(batch.get("rows") or []),
                        **({"protected": 0} if batch["kind"] == "jobs" else {})}
            if name == "pipeline_publish_finish":
                if finish:
                    return finish(payload)
                return {"run_id": payload["run_id"], "deleted_jobs": 2, "counts": payload["manifest"]["counts"]}
            if name == "pipeline_fallback_state":
                return {"run_id": "fallback-1-1", "snapshot_at": "2026-10-19T04:00:00.000000Z"}
            raise AssertionError(name)

        return rpc, calls

    def plan(self, rows=3, keys=5):
        rows = [publish.app_row(clean_row(f"{i:064x}"), result(f"{i:064x}")) for i in range(rows)]
        return publish.Plan(rows, [[f"{i:064x}", "h"] for i in range(keys)], {})

    def test_sequence(self):
        rpc, calls = self.fake()
        plan = self.plan()
        doc = publish.manifest("fallback-1-1", plan)
        out = publish.send(rpc, "fallback-1-1", plan, doc, max_rows=2, log=lambda *a: None)
        kinds = [(name, payload.get("batch", {}).get("kind"), payload.get("batch", {}).get("seq")) for name, payload in calls]
        self.assertEqual(kinds, [("pipeline_publish", "jobs", 0), ("pipeline_publish", "jobs", 1),
                                 ("pipeline_publish", "keys", 0), ("pipeline_publish_finish", None, None)])
        self.assertEqual(calls[-1][1], {"run_id": "fallback-1-1", "manifest": doc, "force": False})
        self.assertEqual((out["deleted_jobs"], out["sent_rows"], out["written_rows"], out["protected"]), (2, 3, 3, 0))

    def test_empty_snapshot_still_sends_seq_0_and_refuses_other_run_ids(self):
        rpc, calls = self.fake()
        plan = publish.Plan([], [], {})
        publish.send(rpc, "fallback-1-1", plan, publish.manifest("fallback-1-1", plan), log=lambda *a: None)
        self.assertEqual([c[1]["batch"]["kind"] for c in calls if c[0] == "pipeline_publish"], ["keys"])
        with self.assertRaises(publish.FallbackError):
            publish.send(rpc, "12345", plan, {}, log=lambda *a: None)

    def test_finish_timeout_that_committed(self):
        def boom(payload):
            raise TimeoutError("read timed out")

        rpc, _ = self.fake(boom)
        plan = self.plan(1, 1)
        doc = publish.manifest("fallback-1-1", plan, snapshot_at="2026-10-19T04:00:00.000000Z")
        self.assertEqual(publish.send(rpc, "fallback-1-1", plan, doc, log=lambda *a: None)["run_id"], "fallback-1-1")
        doc = publish.manifest("fallback-1-1", plan, snapshot_at="2026-10-19T05:00:00.000000Z")
        with self.assertRaises(TimeoutError):
            publish.send(rpc, "fallback-1-1", plan, doc, log=lambda *a: None)


if __name__ == "__main__":
    unittest.main()
