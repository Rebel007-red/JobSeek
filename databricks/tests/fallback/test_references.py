"""fallback.references: the 01_setup reference cells, 02's extra India aliases and the custom entries (offline).

    python -m unittest discover -s databricks/tests/fallback -t databricks/tests/fallback
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATABRICKS = HERE.parents[1]
ROOT = DATABRICKS.parent
if str(DATABRICKS) not in sys.path:
    sys.path.insert(0, str(DATABRICKS))

from fallback.references import (  # noqa: E402
    SETUP_NOTEBOOK, SILVER_NOTEBOOK, ReferenceError, load_extra_india_aliases, load_refs, load_setup_tables,
)

EXPORT = {
    "format": "jobseeker.user_data.v1",
    "custom_roles": [
        {"role_title": "Data Reliability Engineer", "status": "active", "category": "Data Engineering",
         "description": "Keeps data pipelines reliable with monitoring and SLAs."},
        {"role_title": "Prompt Whisperer", "status": "pending", "category": None, "description": None},
        {"role_title": "Spark Developer", "status": "mapped", "category": None, "description": None},
        {"role_title": "data engineer", "status": "active", "category": "Data Engineering", "description": "dup"},
    ],
    "custom_skills": [{"skill": "Great Expectations"}, {"skill": "pyspark"}],
    "profiles": [
        {"profile_id": "u1", "skills": ["Python", "Monte Carlo", "Programming", "great expectations", "  "]},
        {"profile_id": "default", "skills": ["Legacy Default Skill"]},
    ],
}


class SetupTablesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.refs = load_refs(ROOT)

    def test_counts_match_the_published_reference_tables(self):
        refs = self.refs
        self.assertEqual(len(refs.categories), 19)
        self.assertEqual(len(refs.roles), 152)
        self.assertEqual(len(refs.in_scope_roles), 67)
        self.assertEqual(len(refs.skills), 209)
        self.assertEqual(len(refs.india_locations), 73)
        self.assertEqual(refs.custom_skills, [])
        self.assertEqual(refs.custom_roles_active, 0)

    def test_shapes_and_order(self):
        refs = self.refs
        self.assertEqual([c["priority"] for c in refs.categories], sorted(c["priority"] for c in refs.categories))
        self.assertEqual(set(refs.categories[0]), {"priority", "category", "description", "title_keywords"})
        self.assertEqual(set(refs.roles[0]), {"role_title", "category", "description", "aliases", "in_scope"})
        self.assertEqual(set(refs.skills[0]), {"skill", "skill_group", "aliases", "implies"})
        # 03 cell 6 orders roles by category, role_title
        self.assertEqual([(r["category"], r["role_title"]) for r in refs.roles],
                         sorted((r["category"], r["role_title"]) for r in refs.roles))
        self.assertEqual(refs["roles"], refs.roles)  # dict-style access
        adf = next(s for s in refs.skills if s["skill"] == "Azure Data Factory")
        self.assertEqual(adf["implies"], ["Azure"])
        data_engineer = next(r for r in refs.roles if r["role_title"] == "Data Engineer")
        self.assertEqual((data_engineer["aliases"], data_engineer["in_scope"]), (["data engineer"], True))

    def test_india_aliases_reference_plus_02_extras(self):
        aliases = self.refs.india_aliases
        self.assertEqual(len(aliases), len(set(aliases)))
        self.assertEqual(aliases[:2], ["india", "bengaluru"])
        for alias in ("bangalore", "gurgaon", "manesar", "warangal", "bihar", "ncr"):
            self.assertIn(alias, aliases)
        self.assertNotIn("indiana", aliases)
        self.assertTrue(all(alias == alias.lower() for alias in aliases))

    def test_extra_india_aliases_are_the_02_literal(self):
        extras = load_extra_india_aliases(ROOT / SILVER_NOTEBOOK)
        self.assertIn("manesar", extras)
        self.assertEqual(self.refs.india_aliases[-len(extras):], [a for a in extras if a not in
                                                                    {r["alias"] for r in self.refs.india_locations}])

    def test_hash_is_stable_and_tracks_inputs(self):
        self.assertEqual(load_refs(ROOT).refs_hash, self.refs.refs_hash)
        self.assertEqual(len(self.refs.refs_hash), 64)
        self.assertNotEqual(load_refs(ROOT, user_export=EXPORT).refs_hash, self.refs.refs_hash)


class CustomEntriesTest(unittest.TestCase):
    def test_active_custom_roles_join_the_roles_in_scope(self):
        refs = load_refs(ROOT, user_export=EXPORT)
        self.assertEqual(refs.custom_roles_active, 1)
        self.assertEqual(len(refs.roles), 153)
        role = next(r for r in refs.roles if r["role_title"] == "Data Reliability Engineer")
        self.assertEqual(role, {"role_title": "Data Reliability Engineer", "category": "Data Engineering",
                                "description": "Keeps data pipelines reliable with monitoring and SLAs.",
                                "aliases": ["data reliability engineer"], "in_scope": True})
        titles = {r["role_title"] for r in refs.roles}
        self.assertNotIn("Prompt Whisperer", titles)   # pending
        self.assertNotIn("Spark Developer", titles)    # mapped
        self.assertEqual(sum(t.lower() == "data engineer" for t in titles), 1)  # duplicate of a reference role

    def test_custom_skills_from_the_table_and_new_profile_skills(self):
        refs = load_refs(ROOT, user_export=EXPORT)
        # Table rows are kept as stored (03 cell 6 reads all of ops.custom_skills; "pyspark" still matches the reference
        # skill there, setdefault). Profile skills: Programming is a skill group, Python a reference skill, 'default' is
        # ignored, "great expectations" repeats a custom skill (case-insensitive)
        self.assertEqual(refs.custom_skills, ["Great Expectations", "pyspark", "Monte Carlo"])
        from fallback.enrich import Rules
        rules = Rules(refs)
        self.assertNotEqual(rules.alias_to_skill["pyspark"][1], "Custom")
        self.assertEqual(rules.alias_to_skill["great expectations"], ("Great Expectations", "Custom"))

    def test_stored_custom_skill_named_like_a_group_is_matched_as_custom(self):
        # 03 cell 6 does not filter ops.custom_skills against the references (only cell 4 does, for new profile skills)
        refs = load_refs(ROOT, user_export={"custom_skills": [{"skill": "Programming"}], "profiles": []})
        self.assertEqual(refs.custom_skills, ["Programming"])

    def test_labels_are_kept(self):
        refs = load_refs(ROOT, labels=[("Data Engineer", "Acme", "Data Engineer")])
        self.assertEqual(refs.labels, [("Data Engineer", "Acme", "Data Engineer")])


class NotebookChangeTest(unittest.TestCase):
    def test_missing_reference_cell_is_an_error(self):
        notebook = json.loads((ROOT / SETUP_NOTEBOOK).read_text(encoding="utf-8"))
        notebook["cells"] = [c for c in notebook["cells"] if not "".join(c["source"]).lstrip().startswith("SKILLS = {")]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "01_setup.ipynb"
            path.write_text(json.dumps(notebook), encoding="utf-8")
            with self.assertRaises(ReferenceError):
                load_setup_tables(path)

    def test_missing_extra_aliases_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / SETUP_NOTEBOOK).parent.mkdir(parents=True)
            shutil.copy(ROOT / SETUP_NOTEBOOK, root / SETUP_NOTEBOOK)
            (root / SILVER_NOTEBOOK).write_text(json.dumps({"cells": []}), encoding="utf-8")
            with self.assertRaises(ReferenceError):
                load_refs(root)


if __name__ == "__main__":
    unittest.main()
