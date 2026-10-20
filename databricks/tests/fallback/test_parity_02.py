"""fallback/clean.py against the notebooks it ports (02_ingest_silver, 04_gold_cleanup) and scraper_common.py: the
literals it copies are equal, and the expressions it reproduces are still the ones in the notebooks. A change there
fails here, so the port is revisited instead of drifting.

    python -m unittest discover -s databricks/tests/fallback -t databricks/tests/fallback
"""
import ast
import hashlib
import json
import sys
import unittest
from pathlib import Path

DATABRICKS = Path(__file__).resolve().parents[2]
for _path in (str(DATABRICKS), str(DATABRICKS / "jobs")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from fallback import clean as cleaner  # noqa: E402

NOTEBOOKS = DATABRICKS / "notebooks"


def code(name):
    cells = json.loads((NOTEBOOKS / name).read_text(encoding="utf-8"))["cells"]
    return "\n".join("".join(cell["source"]) for cell in cells if cell["cell_type"] == "code")


def literal(source, name):
    lines = [line for line in source.splitlines() if not line.lstrip().startswith(("%", "!"))]
    for node in ast.walk(ast.parse("\n".join(lines))):
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            if isinstance(node.value, ast.List) and any(isinstance(item, ast.Starred) for item in node.value.elts):
                values = []
                for item in node.value.elts:
                    values.extend(literal(source, item.value.id) if isinstance(item, ast.Starred) else [ast.literal_eval(item)])
                return values
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found")


class Parity02Test(unittest.TestCase):
    def setUp(self):
        self.silver = code("02_ingest_silver.ipynb")

    def test_literals(self):
        self.assertEqual(cleaner.EXTRA_INDIA_ALIASES, literal(self.silver, "EXTRA_INDIA_ALIASES"))
        self.assertEqual(cleaner.CRITERIA_COLUMNS, literal(self.silver, "CRITERIA_COLUMNS"))
        self.assertEqual(cleaner.BUSINESS_COLUMNS, literal(self.silver, "BUSINESS_COLUMNS"))
        scrapers = (DATABRICKS / "scraper_common.py").read_text(encoding="utf-8")
        self.assertEqual(cleaner.BUSINESS_COLUMNS, literal(scrapers, "OUTPUT_COLUMNS"))

    def test_the_ported_expressions_are_unchanged(self):
        for expression in (
            # trim / empty -> NULL, ASCII whitespace collapsed in descriptions, ats_type lower-cased
            'trimmed = F.trim(F.col(column))\n    return F.when(trimmed == "", None).otherwise(trimmed)',
            'F.regexp_replace(F.col("description"), r"\\s+", " ").alias("description_raw")',
            'F.lower(clean_string("ats_type")).alias("ats_type")',
            # rejects, 'not specified', company, LinkedIn ids / URLs, the key
            'F.when(F.col("job_id").isNull(), F.lit("missing_job_id"))',
            'F.when(F.col("job_url").isNull(), F.lit("missing_job_url"))',
            'F.when(F.lower("location") == "not specified", None)',
            'company = F.regexp_replace(F.col(column), r"^LinkedIn\\s*\\|\\s*", "")',
            '.withColumn("company_name", F.when((company == "") | company.isNull(), F.lit("Unknown")).otherwise(company))',
            'F.regexp_extract("job_id", r"([0-9]+)$", 1)',
            'F.split("job_url", r"\\?").getItem(0)',
            'F.sha2(F.concat_ws("|", F.col("ats_type"), F.lower(F.col("company_name")), F.col("job_id")), 256)',
            # sightings and dedupe
            '.withColumn("_seen_at", F.coalesce(F.col("_file_modification_time"), F.col("_ingested_at")))',
            'F.col("description").isNull(), F.col("_seen_at").desc(), F.col("_ingested_at").desc(), F.col("_row_hash"),',
            'F.countDistinct("_source_file").cast("int").alias("times_seen")',
            # India, dates, descriptions, what silver inserts, the source
            "lower(location) RLIKE concat('(^|[^a-z])', alias, '([^a-z]|$)')",
            "CAST(try_to_timestamp({column}, 'dd/MM/yyyy') AS DATE)",
            '(F.col("description").isNull() | (F.length("description") < 50)).alias("dq_missing_description")',
            "WHEN NOT MATCHED AND s.is_india THEN INSERT",
            'F.coalesce(F.col("ats_type"), F.col("_source_system")).alias("source")',
            'F.lower(F.split(F.col("_metadata.file_name"), "_").getItem(0)).alias("_source_system")',
            'row_hash = F.sha2(F.concat_ws("||", *[F.coalesce(F.col(column), F.lit("")) for column in BUSINESS_COLUMNS]), 256)',
        ):
            self.assertIn(expression, self.silver)

    def test_the_gold_window(self):
        gold = code("04_gold_cleanup.ipynb")
        self.assertIn("AND coalesce(s.posted_date, to_date(s.first_seen_at)) >= date_sub(current_date(), {DELETE_DAYS})", gold)
        self.assertIn('dbutils.widgets.text("job_delete_after_days", "7"', gold)

    def test_job_key_equals_the_scrapers(self):
        source = (DATABRICKS / "scraper_common.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "job_key")
        namespace = {"hashlib": hashlib}
        exec(compile(ast.Module([function], []), "scraper_common.job_key", "exec"), namespace)
        scraper_job_key = namespace["job_key"]
        for ats, company, job_id in (("lever", "Acme", "J1"), ("workday", "PwC India", "744727WD"),
                                     ("phenom", "Cisco", "2013158"), ("lever", "Unknown", "x-1")):
            self.assertEqual(cleaner.job_key(ats, company, job_id), scraper_job_key(ats, company, job_id))
        # scraper_common strips every whitespace, Spark only spaces: the same for the space-padded values scrapers write
        self.assertEqual(cleaner.job_key("lever", cleaner.spark_trim("  Acme  "), cleaner.spark_trim(" J1 ")),
                         scraper_job_key(" Lever ", "  Acme  ", " J1 "))


if __name__ == "__main__":
    unittest.main()
