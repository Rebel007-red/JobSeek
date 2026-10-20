"""Reference data for the GitHub fallback, loaded from the same source Databricks uses.

app.ref_roles / app.ref_skills lack what the 03 rules need (role aliases and descriptions, skill implies, category title
keywords), so the references come from the literal cells of databricks/notebooks/01_setup.ipynb (the cells starting
`CATEGORIES = [`, `ROLES = {`, `SKILLS = {`, `INDIA_LOCATIONS = [`). They are executed with write_reference stubbed, so
the cells' own asserts and comprehensions run too. 02_ingest_silver's EXTRA_INDIA_ALIASES literal is read from that
notebook. Custom roles / skills come from the pipeline_export_user_data() document (the same as sync_user_data.py):

* custom roles with status 'active' -> in-scope roles matched like reference roles, alias = lower(title) (03 cell 6)
* custom skills, plus profile skills no reference skill, alias, group or custom skill knows yet (03 cell 4 adds those in
  the same run) -> matched as typed, group 'Custom'

    from fallback.references import load_refs
    refs = load_refs(repo_root, user_export=doc)
"""
import ast
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

SETUP_NOTEBOOK = Path("databricks/notebooks/01_setup.ipynb")
SILVER_NOTEBOOK = Path("databricks/notebooks/02_ingest_silver.ipynb")
REFERENCE_CELLS = ("CATEGORIES = [", "ROLES = {", "SKILLS = {", "INDIA_LOCATIONS = [")
REFERENCE_TABLES = ("ref_categories", "ref_roles", "ref_skills", "ref_india_locations")
CUSTOM_SKILL_GROUP = "Custom"


class ReferenceError(RuntimeError):
    """The notebooks no longer have the expected reference cells / literals."""


@dataclass
class Refs:
    categories: list            # [{priority, category, description, title_keywords}], by priority
    roles: list                 # [{role_title, category, description, aliases, in_scope}], reference + active custom
    skills: list                # [{skill, skill_group, aliases, implies}] (reference only)
    custom_skills: list         # [skill as typed], matched after the reference aliases with group 'Custom'
    india_locations: list       # [{alias, city, state}] (ops.ref_india_locations)
    india_aliases: list         # lower aliases of ref_india_locations + 02 EXTRA_INDIA_ALIASES, deduplicated
    labels: list = field(default_factory=list)   # [(title, company_name, role_title[, text])] Databricks-labelled jobs
    custom_roles_active: int = 0
    refs_hash: str = ""

    def __getitem__(self, name):  # dict-style access (the design writes Refs as a mapping)
        return getattr(self, name)

    @property
    def in_scope_roles(self):
        return sorted(role["role_title"] for role in self.roles if role["in_scope"])


def _notebook_cells(path):
    try:
        notebook = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReferenceError(f"cannot read {path}: {exc}") from exc
    return ["".join(cell.get("source", [])) for cell in notebook.get("cells", []) if cell.get("cell_type") == "code"]


def load_setup_tables(path):
    """Executes the 01_setup reference cells; returns {table name: [row dicts]} for REFERENCE_TABLES."""
    captured = {}

    def write_reference(name, rows, schema):
        captured[name] = (rows, schema)

    namespace = {"write_reference": write_reference, "print": lambda *args, **kwargs: None}
    cells = [source for source in _notebook_cells(path) if source.lstrip().startswith(REFERENCE_CELLS)]
    found = {marker for marker in REFERENCE_CELLS for source in cells if source.lstrip().startswith(marker)}
    if found != set(REFERENCE_CELLS):
        raise ReferenceError(f"{path}: reference cells missing: {sorted(set(REFERENCE_CELLS) - found)}")
    for source in cells:
        exec(compile(source, f"{Path(path).name}:{source.lstrip()[:16]}", "exec"), namespace)  # noqa: S102 repo notebook
    if set(captured) != set(REFERENCE_TABLES):
        raise ReferenceError(f"{path}: write_reference calls {sorted(captured)}, expected {list(REFERENCE_TABLES)}")
    tables = {}
    for name, (rows, schema) in captured.items():
        columns = [part.strip().split(" ")[0] for part in schema.split(", ")]
        tables[name] = [dict(zip(columns, row)) for row in rows]
    return tables


def load_extra_india_aliases(path):
    """02_ingest_silver's EXTRA_INDIA_ALIASES list literal (read with ast, the notebook is not executed)."""
    for source in _notebook_cells(path):
        if "EXTRA_INDIA_ALIASES" not in source:
            continue
        try:
            tree = ast.parse("\n".join(line for line in source.splitlines() if not line.startswith(("%", "!"))))
        except SyntaxError:
            continue
        for node in tree.body:
            if (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "EXTRA_INDIA_ALIASES"):
                return [str(alias) for alias in ast.literal_eval(node.value)]
    raise ReferenceError(f"{path}: no EXTRA_INDIA_ALIASES literal")


def _custom_entries(user_export, roles, skills):
    """(active custom roles, custom skills) from a jobseeker.user_data.v1 export, as 03 cells 4 and 6 build them."""
    if not user_export:
        return [], []
    known_roles = {role["role_title"].lower() for role in roles}
    custom_roles = []
    for row in user_export.get("custom_roles") or []:
        title = (row.get("role_title") or "").strip()
        if row.get("status") != "active" or not title or not row.get("category") or title.lower() in known_roles:
            continue
        known_roles.add(title.lower())
        custom_roles.append({"role_title": title, "category": row["category"], "description": row.get("description") or "",
                             "aliases": [title.lower()], "in_scope": True})

    known_skills = set()
    for row in skills:
        known_skills.add(row["skill"].lower())
        known_skills.update(alias.lower() for alias in row["aliases"] or [])
        if row["skill_group"]:
            known_skills.add(row["skill_group"].lower())
    # 03 cell 6 matches every ops.custom_skills row (a reference alias with the same text wins, as setdefault there),
    # so the stored custom skills are kept even when the references learned the text later (e.g. a new group name)
    custom_skills, custom_lower = [], set()
    for row in user_export.get("custom_skills") or []:
        text = (row.get("skill") or "").strip()
        if text and text.lower() not in custom_lower:
            custom_lower.add(text.lower())
            custom_skills.append(text)
    known_skills |= custom_lower
    for profile in user_export.get("profiles") or []:  # 03 cell 4: new profile skills become custom skills this run
        if profile.get("profile_id") == "default":
            continue
        for item in profile.get("skills") or []:
            text = (item or "").strip()
            if text and text.lower() not in known_skills:
                known_skills.add(text.lower())
                custom_skills.append(text)
    return custom_roles, custom_skills


def load_refs(repo_root, user_export=None, labels=()):
    """Refs for enrich.enrich() and clean.clean() (india_aliases). repo_root = the checkout root."""
    root = Path(repo_root)
    tables = load_setup_tables(root / SETUP_NOTEBOOK)
    extra_aliases = load_extra_india_aliases(root / SILVER_NOTEBOOK)

    categories = sorted(tables["ref_categories"], key=lambda row: row["priority"])
    reference_roles = [{"role_title": row["role_title"], "category": row["category"], "description": row["description"],
                        "aliases": list(row["aliases"] or []), "in_scope": bool(row["in_scope"])}
                       for row in tables["ref_roles"]]
    skills = [{"skill": row["skill"], "skill_group": row["skill_group"], "aliases": list(row["aliases"] or []),
               "implies": list(row["implies"] or [])} for row in tables["ref_skills"]]
    custom_roles, custom_skills = _custom_entries(user_export, reference_roles, skills)
    roles = sorted(reference_roles + custom_roles, key=lambda row: (row["category"], row["role_title"]))  # 03 orderBy

    india_aliases = []
    for alias in [row["alias"].lower() for row in tables["ref_india_locations"]] + [a.lower() for a in extra_aliases]:
        if alias not in india_aliases:
            india_aliases.append(alias)

    refs = Refs(categories=categories, roles=roles, skills=skills, custom_skills=custom_skills,
                india_locations=tables["ref_india_locations"], india_aliases=india_aliases,
                labels=[tuple(label) for label in labels], custom_roles_active=len(custom_roles))
    payload = [refs.categories, refs.roles, refs.skills, refs.custom_skills, refs.india_aliases, len(refs.labels)]
    refs.refs_hash = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=list).encode("utf-8")).hexdigest()
    return refs
