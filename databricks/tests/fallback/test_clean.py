"""fallback/clean.py: the 02_ingest_silver rules on hand-made rows and CSV files (offline).

    python -m unittest discover -s databricks/tests/fallback -t databricks/tests/fallback
"""
import hashlib
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

DATABRICKS = Path(__file__).resolve().parents[2]
for _path in (str(DATABRICKS), str(DATABRICKS / "jobs")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from fallback import clean as cleaner  # noqa: E402

TODAY = date(2026, 10, 19)
T0 = datetime(2026, 10, 19, 4, 0, tzinfo=timezone.utc)
ALIASES = ["bengaluru", "bangalore", "india", "pune", "gurgaon", "new delhi"]
DESCRIPTION = "Build data pipelines with Python and Spark for our analytics platform in India. " * 2
SOURCES = ("workday", "greenhouse", "linkedin", "lever", "keka")
HEADER = ",".join(cleaner.BUSINESS_COLUMNS)


def raw(**fields):
    row = {"company_name": "Acme", "ats_type": "lever", "company_url": "", "job_id": "J1", "title": "Data Engineer",
           "location": "Bengaluru, India", "posted_date": "18/10/2026", "job_url": "https://jobs.example.test/J1",
           "description": DESCRIPTION, "collected_on": "19/10/2026", "posted_days": "1", "seniority_level": "",
           "employment_type": "", "job_function": "", "industries": ""}
    row.update({key: value for key, value in fields.items() if not key.startswith("_")})
    row["_source_file"] = fields.get("_source_file", "lever_20261019_093000.csv")
    row["_source_system"] = cleaner.source_system(row["_source_file"])
    row["_file_time"] = fields.get("_file_time", T0)
    return row


def run(*rows, today=TODAY, days=7):
    return cleaner.clean(list(rows), ALIASES, today, days)


def key(ats, company, job_id):
    return hashlib.sha256(f"{ats}|{company}|{job_id}".encode()).hexdigest()


class TrimAndTextTest(unittest.TestCase):
    def test_spark_trim_strips_spaces_only(self):
        self.assertEqual(cleaner.spark_trim("  a b  "), "a b")
        self.assertEqual(cleaner.spark_trim("\ta\t"), "\ta\t")  # Spark trim() leaves tabs
        self.assertEqual(cleaner.spark_trim("\u00a0x\u00a0"), "\u00a0x\u00a0")
        self.assertIsNone(cleaner.spark_trim("   "))
        self.assertIsNone(cleaner.spark_trim(""))
        self.assertIsNone(cleaner.spark_trim(None))

    def test_description_whitespace_is_javas(self):
        self.assertEqual(cleaner.clean_description("  a\r\n\t b\x0b\x0cc  "), "a b c")
        self.assertEqual(cleaner.clean_description("a\u00a0 b\u2003c"), "a\u00a0 b\u2003c")  # not ASCII whitespace
        self.assertIsNone(cleaner.clean_description(" \n "))

    def test_posted_date(self):
        self.assertEqual(cleaner.parse_dmy("19/10/2026"), date(2026, 10, 19))
        for value in ("Posted 30+ Days Ago", "1/2/2026", "2026-10-19", "31/02/2026", "", None):
            self.assertIsNone(cleaner.parse_dmy(value), value)

    def test_file_time_from_name_is_ist(self):
        self.assertEqual(cleaner.file_time_from_name("workday_20261019_103114.csv"),
                         datetime(2026, 10, 19, 5, 1, 14, tzinfo=timezone.utc))
        self.assertIsNone(cleaner.file_time_from_name("workday.csv"))
        self.assertEqual(cleaner.source_system("SmartRecruiters_20261019_103114.csv"), "smartrecruiters")


class RulesTest(unittest.TestCase):
    def test_key_and_company_rules(self):
        rows, _ = run(raw(company_name="  Acme Corp  ", job_id=" 744727WD ", ats_type=" Lever "),
                      raw(company_name="", job_id="J2"), raw(company_name="LinkedIn | Beta", job_id="J3"))
        by_id = {row["job_id"]: row for row in rows}
        self.assertEqual(by_id["744727WD"]["job_key"], key("lever", "acme corp", "744727WD"))  # id keeps its case
        self.assertEqual(by_id["744727WD"]["company_name"], "Acme Corp")
        self.assertEqual(by_id["744727WD"]["source"], "lever")
        self.assertEqual((by_id["J2"]["company_name"], by_id["J2"]["job_key"]), ("Unknown", key("lever", "unknown", "J2")))
        self.assertEqual(by_id["J3"]["company_name"], "Beta")

    def test_rejects(self):
        rows, stats = run(raw(job_id=" "), raw(job_id="J2", title="", job_url=""), raw(job_id="J3", ats_type=None))
        self.assertEqual(rows, [])
        self.assertEqual(stats["rejected"], {"missing_ats_type": 1, "missing_job_id": 1, "missing_title,missing_job_url": 1})

    def test_india_word_boundaries(self):
        cases = {
            "Bengaluru, Karnataka, India": True, "Remote - India": True, "Manesar, Haryana": True,  # an EXTRA alias
            "Indianapolis, Indiana, United States": False, "3 Locations": False, "Punerupt": False,
            "Not specified": None, "": None,
        }
        for index, (location, expected) in enumerate(cases.items()):
            rows, stats = run(raw(job_id=f"J{index}", location=location))
            with self.subTest(location=location):
                if expected is None:
                    self.assertEqual((rows, stats["no_location"]), ([], 1))
                elif expected:
                    self.assertEqual(len(rows), 1)
                else:
                    self.assertEqual((rows, stats["non_india"]), ([], 1))

    def test_dedupe_newest_with_description_wins(self):
        older = raw(title="Data Engineer (old)", _file_time=T0 - timedelta(hours=6), _source_file="lever_20261019_033000.csv")
        newer = raw(title="Data Engineer (new)", _file_time=T0)
        newest_without = raw(title="Data Engineer (no text)", description="", _file_time=T0 + timedelta(hours=1),
                             _source_file="lever_20261019_103000.csv")
        rows, stats = run(newest_without, older, newer)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["title"], "Data Engineer (new)")
        self.assertEqual((row["first_seen_at"], row["last_seen_at"], row["times_seen"]),
                         (T0 - timedelta(hours=6), T0 + timedelta(hours=1), 3))
        self.assertEqual(stats["duplicates"], 2)
        # the winner decides India: a newer sighting moved abroad drops the job
        moved = raw(location="London, UK", _file_time=T0 + timedelta(hours=2), _source_file="lever_20261019_113000.csv")
        self.assertEqual(run(newer, moved)[0], [])

    def test_window_and_descriptions(self):
        rows, stats = run(raw(job_id="edge", posted_date="12/10/2026"), raw(job_id="old", posted_date="11/10/2026"),
                          raw(job_id="undated", posted_date="", _file_time=datetime(2026, 10, 11, 23, 0, tzinfo=timezone.utc)),
                          raw(job_id="short", description="Too short to be a description."),
                          raw(job_id="none", description=None))
        self.assertEqual([row["job_id"] for row in rows], ["edge"])
        self.assertEqual((stats["out_of_window"], stats["no_description"]), (2, 2))
        self.assertEqual(rows[0]["posted_date"], date(2026, 10, 12))
        rows, _ = run(raw(job_id="undated", posted_date="Posted Today"))
        self.assertIsNone(rows[0]["posted_date"])

    def test_linkedin_ids_and_urls(self):
        rows, _ = run(raw(ats_type="linkedin", job_id="data-engineer-at-acme-4012345678",
                          job_url="https://www.linkedin.com/jobs/view/4012345678?trk=x", _source_file="linkedin_20261019_093000.csv"))
        self.assertEqual((rows[0]["job_id"], rows[0]["job_url"]), ("4012345678", "https://www.linkedin.com/jobs/view/4012345678"))

    def test_clean_row_fields(self):
        rows, stats = run(raw(seniority_level=" Mid-Senior level ", industries=""))
        self.assertEqual(set(rows[0]), {"job_key", "source", "ats_type", "company_name", "job_id", "title", "location",
                                        "posted_date", "job_url", "description", "seniority_level", "employment_type",
                                        "job_function", "industries", "first_seen_at", "last_seen_at", "times_seen"})
        self.assertEqual((rows[0]["seniority_level"], rows[0]["industries"]), ("Mid-Senior level", None))
        self.assertEqual(stats["kept"], 1)
        with self.assertRaises(TypeError):
            cleaner.clean([], ALIASES, T0, 7)


class KnownSourcesTest(unittest.TestCase):
    def test_read_from_the_registry_file_without_importing_the_scrapers(self):
        from ats.registry import ALL_SOURCES

        self.assertEqual(cleaner.known_sources(), tuple(ALL_SOURCES))
        self.assertIn("phenom", cleaner.known_sources())


class LoadCsvTest(unittest.TestCase):
    def test_files_any_depth_sources_bom_and_missing_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ats").mkdir()
            old_header = "company_name,ats_type,company_url,job_id,title,location,posted_date,job_url,description\n"
            lever = "\ufeff" + old_header + 'Acme,lever,,J1,DE,"Pune, India",18/10/2026,https://x.test/1,"line one\nline two"\n'
            (root / "ats" / "lever_20261019_093000.csv").write_bytes(lever.encode("utf-8"))
            workday = ",".join(["Big", "workday", "", "R1", "T", "India", "", "https://x.test/2", "d", "", "", "Senior", "", "", ""])
            (root / "workday_20261019_103114.csv").write_bytes(f"{HEADER}\n{workday}\n".encode("utf-8"))
            (root / "indeed_20261019_103114.csv").write_text(HEADER + "\n", encoding="utf-8")
            (root / "notes.txt").write_text("x", encoding="utf-8")
            rows, info = cleaner.load_csv_dir(root, sources=SOURCES,
                                              file_times={"workday_20261019_103114.csv": T0})
            self.assertEqual(info["ignored_files"], ["indeed_20261019_103114.csv"])
            self.assertEqual(info["rows"], 2)
            lever = next(row for row in rows if row["_source_system"] == "lever")
            self.assertEqual(lever["company_name"], "Acme")  # BOM stripped from the first header
            self.assertEqual(lever["description"], "line one\nline two")
            self.assertIsNone(lever["seniority_level"])  # an older file without the criteria columns
            self.assertEqual(lever["_file_time"], datetime(2026, 10, 19, 4, 0, tzinfo=timezone.utc))
            workday = next(row for row in rows if row["_source_system"] == "workday")
            self.assertEqual((workday["_file_time"], workday["seniority_level"]), (T0, "Senior"))
            self.assertEqual(cleaner.load_csv_dir(root / "missing", sources=SOURCES)[0], [])

    def test_bronze_row_hash_uses_raw_values(self):
        a = raw(title=" Data Engineer ")
        b = raw(title="Data Engineer")
        self.assertNotEqual(cleaner.bronze_row_hash(a), cleaner.bronze_row_hash(b))
        self.assertEqual(cleaner.bronze_row_hash({**a, "industries": None}), cleaner.bronze_row_hash({**a, "industries": ""}))


if __name__ == "__main__":
    unittest.main()
