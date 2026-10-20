"""fallback.enrich: the ported 03 stage 1 rules, local role matching, scope and the enrich() contract (offline;
the embedding model is replaced by a deterministic fake).

    python -m unittest discover -s databricks/tests/fallback -t databricks/tests/fallback
"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

HERE = Path(__file__).resolve().parent
DATABRICKS = HERE.parents[1]
ROOT = DATABRICKS.parent
if str(DATABRICKS) not in sys.path:
    sys.path.insert(0, str(DATABRICKS))

from fallback import embed as embedding  # noqa: E402
from fallback import enrich as E  # noqa: E402
from fallback.references import load_refs  # noqa: E402

try:
    import langdetect  # noqa: F401
    HAS_LANGDETECT = True
except ImportError:
    HAS_LANGDETECT = False

DATA_ENGINEER = (
    "About us: we build analytics products for retail clients. Responsibilities: design and build batch and streaming "
    "data pipelines with PySpark, Azure Data Factory and Databricks; model data in Delta Lake; write SQL and Python; "
    "orchestrate with Airflow. Requirements: 4-7 years of experience as a data engineer, strong SQL, Spark and Azure."
)
ACCOUNTANT = (
    "We are hiring a Senior Accountant to own month-end close, general ledger reconciliations, accruals and statutory "
    "audit support. Requirements: CA qualification, minimum 5 years experience in accounting and taxation."
)
GERMAN = (
    "Wir suchen einen erfahrenen Dateningenieur für den Aufbau unserer Datenplattform. Sie entwickeln Datenpipelines, "
    "arbeiten eng mit dem Team zusammen und verfügen über mindestens fünf Jahre Berufserfahrung in der Softwareentwicklung."
)


def row(key, title, description, seniority=None):
    return {"job_key": key, "title": title, "description": description, "seniority_level": seniority,
            "location": "Bengaluru, Karnataka, India"}


class FakeModel:
    """Bag-of-words over a few role words, so the embedding path is deterministic and fast."""
    label = "fake"
    WORDS = ["data", "pipeline", "spark", "sql", "engineer", "accounting", "ledger", "react", "frontend", "kubernetes"]

    def __init__(self, delay_after=None):
        self.calls = 0
        self.delay_after = delay_after

    def embed(self, texts, deadline=None):
        self.calls += 1
        if self.delay_after is not None and deadline is not None:
            texts = texts[: self.delay_after]  # as if the deadline passed after this many texts
        vectors = np.array([[t.lower().count(w) + 0.01 for w in self.WORDS] for t in texts], dtype=np.float32)
        return embedding.normalize(vectors) if len(vectors) else np.zeros((0, 0), dtype=np.float32)


class RulesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.refs = load_refs(ROOT)
        cls.rules = E.Rules(cls.refs)

    def test_experience(self):
        self.assertEqual(E.extract_experience("We need 3-5 years of experience in SQL"), (3, 5))
        self.assertEqual(E.extract_experience("Minimum 4 years experience with Python"), (4, None))
        self.assertEqual(E.extract_experience("You have 6+ years of experience"), (6, None))
        # company boilerplate is skipped, the candidate requirement after it is found
        self.assertEqual(E.extract_experience(
            "A firm with over 25 years of experience serving clients. Candidates need minimum 4 years experience."), (4, None))
        self.assertEqual(E.extract_experience("Candidates with over 5 years of experience"), (5, None))
        self.assertEqual(E.extract_experience("1.5 years experience"), (None, None))
        self.assertEqual(E.extract_experience("Experience: 25 years of experience required"), (None, None))  # > 20
        self.assertEqual(E.extract_experience("8 to 3 years of experience"), (3, 8))  # swapped range
        self.assertEqual(E.extract_experience("Bachelor degree with 4 years of education"), (None, None))

    def test_fresher(self):
        self.assertEqual(E.extract_experience("good experience", "Fresher Data Analyst"), (0, 1))
        self.assertEqual(E.extract_experience("Freshers can apply. experience not needed"), (0, 1))
        self.assertEqual(E.extract_experience("No freshers please. Freshers can apply"), (None, None))
        self.assertEqual(E.extract_experience("No prior experience required"), (0, 1))

    def test_experience_level(self):
        self.assertEqual(E.experience_level("Senior Data Engineer", None, None), "Senior")
        self.assertEqual(E.experience_level("Data Engineering Intern", None, 5), "Intern")
        self.assertEqual(E.experience_level("Data Engineer", None, 7), "Senior")
        self.assertEqual(E.experience_level("Data Engineer", None, 0), "Entry")
        self.assertEqual(E.experience_level("Data Engineer", "Mid-Senior level", None), "Mid-Senior")
        self.assertIsNone(E.experience_level("Data Engineer", None, None))
        self.assertEqual(E.years_level(10), "Lead/Manager")

    def test_skills_implies_and_negative_context(self):
        skills, groups = self.rules.extract_skills("Azure Data Factory, PySpark. Spark joy! Excel in sales.")
        self.assertEqual(skills, ["Azure Data Factory", "PySpark", "Azure", "Apache Spark", "Python"])
        self.assertEqual(groups, ["Big Data & Data Engineering", "Cloud", "Programming"])
        self.assertEqual(self.rules.extract_skills("We value spark creativity and excel at service")[0], [])

    def test_custom_skills_are_matched_as_typed(self):
        refs = load_refs(ROOT, user_export={"custom_skills": [{"skill": "Great Expectations"}]})
        skills, groups = E.Rules(refs).extract_skills("Pipeline tests with great expectations and SQL")
        self.assertEqual(skills, ["Great Expectations", "SQL"])
        self.assertEqual(groups, ["Custom", "Programming"])

    def test_title_rules(self):
        def oos(title):
            return self.rules.title_out_of_scope(title, self.rules.extract_skills(E.clean_title(title))[0])
        self.assertTrue(oos("Senior Accountant"))
        self.assertFalse(oos("Marketing Data Analyst"))  # mixed: left to the roles
        self.assertFalse(oos("Sales Engineer - Python"))  # technical skill in the title
        self.assertFalse(oos("IN_Senior Associate_Data Engineering"))
        self.assertEqual(self.rules.title_category("IN_Senior Associate_Data Engineering"), "Data Engineering")
        self.assertEqual(E.clean_title("IN_Senior Associate__Data"), "IN Senior Associate Data")

    def test_language(self):
        self.assertIsNone(E.detect_language("short text"))
        if not HAS_LANGDETECT:
            self.skipTest("langdetect not installed")
        self.assertEqual(E.detect_language(DATA_ENGINEER), "en")
        self.assertEqual(E.detect_language(GERMAN), "de")

    def test_role_text(self):
        # a heading before the last 1500 characters starts the slice
        description = "Intro. " * 50 + "Responsibilities: build pipelines. " + "Details. " * 300
        text = E.role_text("Data_Engineer", ["SQL", "Python"], description)
        self.assertTrue(text.startswith("Data Engineer. Skills: SQL, Python. Responsibilities: build pipelines."))
        # a short description is used from its start (the heading is inside the last 1500 characters)
        self.assertTrue(E.role_text("T", [], DATA_ENGINEER).startswith("T. About us"))
        # no heading: the last 1500 characters
        self.assertEqual(E.role_text("T", [], "a" * 1000 + "x" * 3000), "T. " + "x" * 1500)
        self.assertEqual(E.role_text("T", [], "Requirements " + "x" * 3000), "T. " + ("Requirements " + "x" * 3000)[:1500])
        self.assertEqual(E.role_text("T", [], None), "T")


class EnrichTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.refs = load_refs(ROOT)

    def test_contract_lexical(self):
        rows = [row("k1", "Senior Data Engineer", DATA_ENGINEER), row("k2", "Senior Accountant", ACCOUNTANT),
                row("k3", "Frontend Developer (React)", "Build React and TypeScript user interfaces for our web "
                    "frontend. Requirements: 3+ years of experience with React, JavaScript and CSS.")]
        results, stats = E.enrich(rows, self.refs, embed="lexical")
        self.assertEqual([r["job_key"] for r in results], ["k1", "k2", "k3"])
        expected_keys = {"job_key", "eligible", "exclusion_reason", "language", "experience_min_years",
                         "experience_max_years", "experience_level", "skills", "skill_groups", "category",
                         "role_title", "role_score", "role_alternative", "role_method"}
        self.assertTrue(all(set(r) == expected_keys for r in results))
        data, accountant, frontend = results
        self.assertTrue(data["eligible"])
        self.assertEqual(data["category"], "Data Engineering")
        self.assertIn(data["role_title"], {"Data Engineer", "Azure Data Engineer", "Databricks Engineer"})
        self.assertEqual((data["experience_min_years"], data["experience_max_years"], data["experience_level"]), (4, 7, "Senior"))
        self.assertEqual(data["role_method"], "fallback")
        self.assertIsNone(data["role_score"])  # lexical scores are not on the confidence scale the app shows
        self.assertNotEqual(data["role_alternative"], data["role_title"])
        # title rule: excluded before role matching
        self.assertEqual((accountant["eligible"], accountant["exclusion_reason"], accountant["role_title"]),
                         (False, "out_of_scope", None))
        self.assertEqual(accountant["category"], "Finance & Accounting")
        self.assertEqual(frontend["category"], "Frontend/Full Stack")
        self.assertEqual(stats["embed"], "lexical")
        self.assertEqual((stats["rows"], stats["eligible"], stats["excluded"]), (3, 2, {"out_of_scope": 1}))
        self.assertEqual(stats["vectors"], {"lexical": 2})
        self.assertEqual(stats["scope_margin"], {"lexical": E.SCOPE_MARGINS["lexical"]})
        self.assertEqual(stats["enrichment_version"], E.ENRICHMENT_VERSION)

    def test_scope_margin_defaults_and_override(self):
        self.assertEqual(E.scope_margin_for("lexical"), 0.02)
        self.assertEqual(E.scope_margin_for("bge-small"), E.EMBED_SCOPE_MARGIN)
        rows = [row("k1", "Data Engineer", DATA_ENGINEER)]
        _, stats = E.enrich(rows, self.refs, model=FakeModel())
        self.assertEqual(stats["scope_margin"], {"fake": E.EMBED_SCOPE_MARGIN})
        with mock.patch.dict(os.environ, {"FALLBACK_SCOPE_MARGIN": "0.05"}):
            _, stats = E.enrich(rows, self.refs, model=FakeModel())
        self.assertEqual(stats["scope_margin"], 0.05)
        _, stats = E.enrich(rows, self.refs, embed="lexical", scope_margin=0)
        self.assertEqual(stats["scope_margin"], 0)

    def test_role_score_only_on_the_embedding_scale(self):
        rows = [row("k1", "Data Engineer", DATA_ENGINEER)]
        (embedded,), _ = E.enrich(rows, self.refs, model=FakeModel())
        (lexical,), _ = E.enrich(rows, self.refs, embed="lexical")
        self.assertIsInstance(embedded["role_score"], float)
        self.assertIsNone(lexical["role_score"])
        self.assertIsNotNone(lexical["role_title"])

    def test_non_english_is_excluded_without_a_role(self):
        if not HAS_LANGDETECT:
            self.skipTest("langdetect not installed")
        (result,), stats = E.enrich([row("de", "Dateningenieur", GERMAN)], self.refs, embed="lexical")
        self.assertEqual((result["eligible"], result["exclusion_reason"], result["role_title"]),
                         (False, "non_english:de", None))
        self.assertEqual(stats["excluded"], {"non_english": 1})

    def test_empty_input(self):
        self.assertEqual(E.enrich([], self.refs, embed="lexical")[0], [])

    def test_missing_description(self):
        (result,), _ = E.enrich([row("k", "Data Engineer", None)], self.refs, embed="lexical")
        self.assertTrue(result["eligible"])
        self.assertEqual(result["category"], "Data Engineering")

    def test_embedding_path_and_budget(self):
        rows = [row("k1", "Data Engineer", DATA_ENGINEER), row("k2", "Data Engineer II", DATA_ENGINEER)]
        model = FakeModel()
        results, stats = E.enrich(rows, self.refs, model=model)
        self.assertEqual((stats["embed"], stats["embedded"], stats["lexical"]), ("fake", 2, 0))
        self.assertEqual(stats["vectors"], {"fake": 2})
        self.assertTrue(all(r["category"] == "Data Engineering" for r in results))
        # deadline after one job: the rest is matched lexically
        results, stats = E.enrich(rows, self.refs, model=FakeModel(delay_after=1))
        self.assertEqual(stats["vectors"], {"fake": 1, "lexical": 1})
        self.assertEqual((stats["embedded"], stats["lexical_fallback"]), (1, 1))
        # no budget: lexical only, the model is never called
        model = FakeModel()
        _, stats = E.enrich(rows, self.refs, model=model, embed_budget_s=0)
        self.assertEqual((stats["embed"], model.calls), ("lexical", 0))

    def test_model_failure_falls_back_to_lexical(self):
        class Broken:
            label = "broken"

            def embed(self, texts, deadline=None):
                raise RuntimeError("onnx exploded")

        (result,), stats = E.enrich([row("k", "Data Engineer", DATA_ENGINEER)], self.refs, model=Broken())
        self.assertEqual(stats["embed"], "lexical")
        self.assertIn("onnx exploded", stats["embed_error"])
        self.assertEqual(result["category"], "Data Engineering")

    def test_out_of_scope_role_excludes_but_keeps_the_role(self):
        rules = E.Rules(self.refs)
        accountant = next(i for i, r in enumerate(rules.roles) if not r["in_scope"])
        scores = np.zeros(len(rules.roles))
        scores[accountant] = 0.9
        best, second, score, in_scope = E.choose_role(scores, rules)
        self.assertEqual((best["role_title"], score, in_scope), (rules.roles[accountant]["role_title"], 0.9, False))

    def test_scope_margin(self):
        rules = E.Rules(self.refs)
        inside = next(i for i, r in enumerate(rules.roles) if r["in_scope"])
        outside = next(i for i, r in enumerate(rules.roles) if not r["in_scope"])
        scores = np.zeros(len(rules.roles))
        scores[inside], scores[outside] = 0.80, 0.79
        self.assertTrue(E.choose_role(scores, rules)[3])
        self.assertFalse(E.choose_role(scores, rules, scope_margin=0.02)[3])
        scores[outside] = 0.70
        self.assertTrue(E.choose_role(scores, rules, scope_margin=0.02)[3])


class LexicalSpaceTest(unittest.TestCase):
    def test_vectors_are_unit_length_on_the_role_vocabulary(self):
        space = embedding.LexicalSpace([["data", "engineer"], ["accountant"]])
        jobs = space.job_matrix([["data", "engineer", "spark"], ["unknown"]])
        sims = jobs @ space.role_matrix.T
        self.assertGreater(sims[0, 0], sims[0, 1])
        self.assertLess(np.linalg.norm(jobs[0]), 1.0)  # "spark" counts in the norm, not in the vocabulary
        self.assertEqual(float(np.abs(jobs[1]).sum()), 0.0)
        # idf from the roles alone: a job's vector does not depend on the other jobs of the run
        again = embedding.LexicalSpace([["data", "engineer"], ["accountant"]]).job_matrix([["data", "engineer", "spark"]])
        np.testing.assert_array_equal(jobs[0], again[0])
        self.assertEqual(embedding.tokens("The Data-Engineer, SQL/Python!"),
                         ["data", "engineer", "sql/python", "data engineer", "engineer sql/python"])


if __name__ == "__main__":
    unittest.main()
