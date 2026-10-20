"""Parity of fallback/enrich.py with databricks/notebooks/03_enrich.ipynb (offline).

The notebook's own rule code (cell 6: reference rules; cell 8: enrich_rows; cell 2: constants) is executed without
Spark: every top-level statement that touches spark / F / dbutils is skipped and the reference rows come from the
01_setup cells (fallback.references). Then the port must have the same regex patterns, constants, function bodies and
the same stage 1 output on fixture jobs. A failure means 03 changed: port the change to enrich.py (and bump
ENRICHMENT_VERSION when 03's enrichment_version changes).

    python -m unittest discover -s databricks/tests/fallback -t databricks/tests/fallback
"""
import ast
import inspect
import json
import re
import sys
import textwrap
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATABRICKS = HERE.parents[1]
ROOT = DATABRICKS.parent
if str(DATABRICKS) not in sys.path:
    sys.path.insert(0, str(DATABRICKS))

from fallback import enrich as E  # noqa: E402
from fallback.references import load_refs  # noqa: E402

NOTEBOOK = ROOT / "databricks/notebooks/03_enrich.ipynb"
SPARK_NAMES = {"spark", "F", "dbutils", "ref_roles_df", "Window", "task_run", "table", "display"}
STATIC_PATTERNS = ["EXPERIENCE_WORD", "EXCLUDE_CONTEXT", "BOILERPLATE_BEFORE", "PERSON_BEFORE", "FRESHER_RE",
                   "FRESHER_NEGATIVE", "FRESHER_POSITIVE", "ROLE_SECTION_RE"]
CONSTANTS = ["YEARS", "NUMBER_START", "MAX_MIN_YEARS", "NEGATIVE_CONTEXT", "LINKEDIN_LEVELS", "NON_SCOPE_SKILL_GROUPS",
             "ROLE_SLICE_CHARS", "ROLE_TEXT_SKILLS", "TITLE_ALIAS_BONUS", "CATEGORY_RULE_BONUS", "SCOPE_REASON"]
VERBATIM_FUNCTIONS = ["keyword_regex", "clean_title", "is_fresher", "extract_experience", "years_level",
                      "experience_level", "role_text"]

FIXTURES = [
    ("Senior Data Engineer", "Responsibilities: build pipelines with PySpark, Azure Data Factory and Databricks. "
     "Requirements: 4-7 years of experience, SQL, Python, Airflow, Kafka and Delta Lake.", None),
    ("Senior Accountant", "Own month-end close and general ledger. Minimum 5 years experience in accounting, "
     "SAP FICO and Excel. A firm with over 25 years of experience serving clients.", "Mid-Senior level"),
    ("IN_Senior Associate_Data Engineering_Advisory", "We are a firm with over 30 years of experience serving clients "
     "since 1990. Candidates with over 5 years of experience in Snowflake, dbt and BigQuery.", None),
    ("Fresher Data Analyst", "Freshers can apply. Excel in communication, Power BI, Tableau, SQL; spark joy.", "Entry level"),
    ("Marketing Data Analyst", "No freshers. 2+ yrs exp in Google Analytics, SQL and Looker. Agentic marketing platform.", None),
    ("Sales Engineer - Python", "Pre-sales for our cloud platform. 3 to 6 years experience. AWS, Kubernetes, Terraform.", "Associate"),
    ("Frontend Developer", "Build React, Next.js and TypeScript apps. 1.5 years experience; 200 years of history.", None),
    ("Data Engineering Intern", "", None),
    ("Wir suchen Dateningenieur", "Wir suchen einen erfahrenen Dateningenieur für den Aufbau unserer Datenplattform. "
     "Sie entwickeln Datenpipelines und verfügen über mindestens fünf Jahre Berufserfahrung.", None),
]


def _cells():
    notebook = json.loads(NOTEBOOK.read_text(encoding="utf-8"))
    return ["".join(c["source"]) for c in notebook["cells"] if c["cell_type"] == "code"]


def _cell(marker):
    return next(source for source in _cells() if marker in source)


def _touches_spark(node):
    return any(isinstance(n, ast.Name) and n.id in SPARK_NAMES for n in ast.walk(node))


def _pure_statements(source):
    """Top-level statements without Spark; prints dropped."""
    tree = ast.parse(source)
    keep = []
    for node in tree.body:
        if _touches_spark(node):
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            continue  # print(...)
        keep.append(node)
    return ast.Module(body=keep, type_ignores=[])


def notebook_namespace(refs):
    """The notebook's rule code executed on the 01_setup references (no custom skills: they come from Spark)."""
    cell2, cell6, cell8 = _cell("ENRICHMENT_VERSION = dbutils"), _cell("def extract_skills"), _cell("def enrich_rows")
    ns = {"categories": refs.categories, "skills_ref": refs.skills, "roles": refs.roles, "WANTED_ROLES": set(),
          "JOB_RUN_ID": "test", "ENRICHMENT_VERSION": "v5", "MIN_SKILLS": 3}
    # cell 2 constants (assignments of literals only; the widgets are Spark)
    for node in ast.parse(cell2).body:
        if isinstance(node, ast.Assign) and not _touches_spark(node):
            try:
                exec(compile(ast.Module(body=[node], type_ignores=[]), "03:cell2", "exec"), ns)  # noqa: S102
            except NameError:
                pass  # built from a widget value (RECENT_JOB)
    exec("import re\nimport numpy as np\nfrom langdetect import DetectorFactory, LangDetectException, detect_langs\n"
         "DetectorFactory.seed = 0", ns)  # noqa: S102
    exec(compile(_pure_statements(cell6), "03:cell6", "exec"), ns)  # noqa: S102
    exec(compile(_pure_statements(cell8), "03:cell8", "exec"), ns)  # noqa: S102
    return ns


def _function_dump(source, name):
    for node in ast.walk(ast.parse(textwrap.dedent(source))):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            node.body = [n for n in node.body if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]
            return ast.dump(node, include_attributes=False)
    raise AssertionError(f"{name} not found")


class Parity03Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import langdetect  # noqa: F401
        except ImportError:
            raise unittest.SkipTest("langdetect not installed (databricks/requirements.txt)")
        cls.refs = load_refs(ROOT)
        cls.rules = E.Rules(cls.refs)
        cls.nb = notebook_namespace(cls.refs)

    def test_static_patterns(self):
        for name in STATIC_PATTERNS:
            self.assertEqual((getattr(E, name).pattern, getattr(E, name).flags),
                             (self.nb[name].pattern, self.nb[name].flags), name)
        for (kind, ours), (nb_kind, theirs) in zip(E.EXPERIENCE_PATTERNS, self.nb["EXPERIENCE_PATTERNS"], strict=True):
            self.assertEqual((kind, ours.pattern, ours.flags), (nb_kind, theirs.pattern, theirs.flags))
        for (level, ours), (nb_level, theirs) in zip(E.LEVEL_RULES, self.nb["LEVEL_RULES"], strict=True):
            self.assertEqual((level, ours.pattern, ours.flags), (nb_level, theirs.pattern, theirs.flags))

    def test_constants(self):
        for name in CONSTANTS:
            self.assertEqual(getattr(E, name), self.nb[name], name)
        widget = re.search(r'widgets\.text\("role_min_margin", "([0-9.]+)"', _cell("ENRICHMENT_VERSION = dbutils"))
        self.assertEqual(E.ROLE_MIN_MARGIN, float(widget.group(1)))
        version = re.search(r'widgets\.text\("enrichment_version", "([^"]+)"', _cell("ENRICHMENT_VERSION = dbutils"))
        self.assertTrue(E.ENRICHMENT_VERSION.endswith(version.group(1)), "03 enrichment_version changed: port and bump")

    def test_verbatim_function_bodies(self):
        cell6 = _cell("def extract_skills")
        for name in VERBATIM_FUNCTIONS:
            self.assertEqual(_function_dump(inspect.getsource(getattr(E, name)), name), _function_dump(cell6, name), name)

    def test_detect_language_body(self):
        """Verbatim except the port's guard for a missing langdetect (`if detect_langs is None: return None`)."""
        def without_guard(source):
            tree = ast.parse(textwrap.dedent(source))
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name == "detect_language":
                    node.body = [n for n in node.body if not (
                        isinstance(n, ast.If) and isinstance(n.test, ast.Compare)
                        and isinstance(n.test.left, ast.Name) and n.test.left.id == "detect_langs")]
            return ast.unparse(tree)
        self.assertEqual(_function_dump(without_guard(inspect.getsource(E.detect_language)), "detect_language"),
                         _function_dump(_cell("def extract_skills"), "detect_language"))

    def test_reference_rules(self):
        nb, rules = self.nb, self.rules
        self.assertEqual(rules.skill_re.pattern, nb["SKILL_RE"].pattern)
        self.assertEqual(rules.skill_re.flags, nb["SKILL_RE"].flags)
        self.assertEqual(rules.alias_to_skill, nb["ALIAS_TO_SKILL"])
        self.assertEqual(rules.skill_implies, nb["SKILL_IMPLIES"])
        self.assertEqual([(c, p.pattern) for c, p in rules.title_rules], [(c, p.pattern) for c, p in nb["TITLE_RULES"]])
        self.assertEqual(rules.in_scope_title_re.pattern, nb["IN_SCOPE_TITLE_RE"].pattern)
        self.assertEqual(rules.out_of_scope_title_re.pattern, nb["OUT_OF_SCOPE_TITLE_RE"].pattern)
        self.assertEqual([p.pattern if p else None for p in rules.role_alias_rules],
                         [p.pattern if p else None for p in nb["ROLE_ALIAS_RULES"]])
        self.assertEqual(rules.in_scope_roles, nb["IN_SCOPE_ROLES"])
        self.assertEqual(rules.out_of_scope_categories, nb["OUT_OF_SCOPE_CATEGORIES"])

    def test_stage1_output_matches_enrich_rows(self):
        nb = self.nb
        columns = nb["ENRICHED_COLUMNS"]
        rows = [{"job_key": f"k{i}", "description_hash": "h", "title": title, "description": description,
                 "is_india": True, "seniority_level": seniority}
                for i, (title, description, seniority) in enumerate(FIXTURES)]
        expected = [dict(zip(columns, values)) for values in nb["enrich_rows"](rows)]
        for source, want in zip(rows, expected):
            got = E.stage1(source, self.rules)
            for field in ("language", "experience_min_years", "experience_max_years", "experience_level", "skills",
                          "skill_groups", "category"):
                self.assertEqual(got[field], want[field], f"{source['title']}: {field}")
            self.assertEqual((got["eligible"], got["exclusion_reason"]),
                             (want["gold_eligible"], want["gold_exclusion_reason"]), source["title"])
        self.assertIn(("Senior Accountant", "out_of_scope"),
                      [(r["title"], w["gold_exclusion_reason"]) for r, w in zip(rows, expected)])

    def test_role_text_and_bonuses_match(self):
        nb = self.nb
        for title, description, _ in FIXTURES:
            skills, _ = self.rules.extract_skills(f"{E.clean_title(title)}. {description}")
            self.assertEqual(E.role_text(title, skills, description), nb["role_text"](title, skills, description))
            alias, category = self.rules.bonuses(title)
            lowered = nb["clean_title"](title).lower()
            rule_category = nb["title_category"](title)
            self.assertEqual(list(alias), [1.0 if r is not None and r.search(lowered) else 0.0 for r in nb["ROLE_ALIAS_RULES"]])
            self.assertEqual(list(category), [1.0 if rule_category and r["category"] == rule_category else 0.0
                                              for r in nb["roles"]])


if __name__ == "__main__":
    unittest.main()
