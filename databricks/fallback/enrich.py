"""03_enrich for the GitHub fallback: stage 1 rules ported verbatim, roles matched with local vectors, then scope.

Stage 1 (copied from databricks/notebooks/03_enrich.ipynb cell 6 / 8, enrichment_version v5; test_parity_03.py checks
every pattern and constant against the notebook): langdetect language, regex experience + level, the ref_skills
taxonomy (+ implied parents, custom skills as group 'Custom'), title keyword rules (category hint, hard exclusion).

Roles (03 stage 2 with local vectors in place of gte-large): the role-matching text (03 role_text, cut to
EMBED_TEXT_CHARS) and every role text "<role_title>. <description>" are embedded; score = cosine + TITLE_ALIAS_BONUS
when a role alias is in the title + CATEGORY_RULE_BONUS when the role's category is the title-rule category. The best
role decides the category and the scope (out-of-scope role -> excluded, reason out_of_scope); with no LLM
tie-break, an in-scope role must also beat the best out-of-scope role by a small margin (SCOPE_MARGINS), and other
close calls keep the best role. Vectors: bge-small (embed.FastEmbedModel) within embed_budget_s, else lexical TF-IDF with
LEXICAL_BONUS per bonus. Not ported: the skills LLM (stage 3), custom-role LLM checks, ops.role_similarity.

    from fallback.enrich import enrich
    results, stats = enrich(clean_rows, refs)   # one result per row, same order
"""
import os
import re
import time

import numpy as np

from fallback import embed as embedding

try:
    from langdetect import DetectorFactory, LangDetectException, detect_langs
    DetectorFactory.seed = 0
except ImportError:  # pragma: no cover - the workflow installs it (databricks/requirements.txt)
    detect_langs = None

    class LangDetectException(Exception):
        pass

ENRICHMENT_VERSION = "fallback-v5"   # mirrors 03 enrichment_version v5
ROLE_METHOD = "fallback"
SCOPE_REASON = "out_of_scope"

# 03 constants
ROLE_SLICE_CHARS = 1500       # description characters in the role-matching text (embedded / sent for role tie-break)
ROLE_TEXT_SKILLS = 15         # rule skills listed in the role-matching text
TITLE_ALIAS_BONUS = 0.03      # role alias found in the job title
CATEGORY_RULE_BONUS = 0.03    # role category equals the title keyword category
ROLE_MIN_MARGIN = 0.02        # 03 role_min_margin (LLM tie-break threshold; not used here, kept for parity)
# Fallback knobs (measured against app.jobs, see validate.py)
EMBED_TEXT_CHARS = 700        # role-matching text cut for the local model: 2.9x faster, same accuracy as 1500+
LEXICAL_BONUS = 0.1           # bonus weight on the lexical (TF-IDF) scale
DEFAULT_EMBED_BUDGET_S = 300
# Scope margin: an in-scope best role must beat the best out-of-scope role by this much, else the job is out of scope.
# Without the LLM tie-break, close in/out calls were the main source of jobs Databricks excludes (measured on the
# landing CSVs of 15-17 Oct: precision 0.846 -> 0.894 for bge-small at a recall cost of 0.966 -> 0.954 on app.jobs)
# Lexical 0.02 with role-only idf (embed.LexicalSpace): mode B precision 0.873, scope recall 0.905 (0.01: 0.864 / 0.915)
SCOPE_MARGINS = {"lexical": 0.02}
EMBED_SCOPE_MARGIN = 0.008    # any embedding model

# Skills that appear in out-of-scope titles too ("SAP FICO Consultant", "Salesforce Marketing Cloud Specialist")
NON_SCOPE_SKILL_GROUPS = {"Business Tools"}

NEGATIVE_CONTEXT = {
    "excel": r"(?!\s+(?:in|at|as)\b)",
    "spark": r"(?!\s+(?:greatness|joy|curiosity|creativity|innovation|conversations?|change|ideas?)\b)",
    "agentic": r"(?!\s+(?:marketing|commerce)\b)",  # WPP boilerplate: "agentic marketing platform"
}

# Experience
YEARS = r"(?:years?|yrs?)"
NUMBER_START = r"(?<![\d.])"  # whole numbers only: "1.5 years" is not 5, "200 years" is not 0
EXPERIENCE_PATTERNS = [
    ("range", re.compile(rf"{NUMBER_START}(\d{{1,2}})\s*\+?\s*(?:-|–|—|~|to)\s*(\d{{1,2}})\s*\+?\s*{YEARS}", re.I)),
    ("min", re.compile(rf"(?:minimum|min\.?|at least|over|more than)\s*(?:of\s*)?(\d{{1,2}})\s*\+?\s*{YEARS}", re.I)),
    ("plus", re.compile(rf"{NUMBER_START}(\d{{1,2}})\s*(?:\+|plus)\s*{YEARS}", re.I)),
    ("plain", re.compile(rf"{NUMBER_START}(\d{{1,2}})\s*{YEARS}", re.I)),
]
EXPERIENCE_WORD = re.compile(r"experience|\bexp\b|\bexp\.", re.I)
EXCLUDE_CONTEXT = re.compile(r"education|degree|years? old|\bage\b|anniversary|founded|history|warranty|since \d{4}", re.I)
# Company boilerplate ("a firm with over 25 years of experience serving clients") is not a requirement, unless the
# sentence is about the candidate ("candidates with over 5 years", "a Data Scientist with over 4-8 years")
BOILERPLATE_BEFORE = re.compile(r"\b(?:with|for)\s+over\b|\bsince\b|\bserving\b|\bestablished\b", re.I)
PERSON_BEFORE = re.compile(
    r"\b(?:candidates?|applicants?|professionals?|individuals?|someone|you|seeking|looking for|hiring"
    r"|engineers?|developers?|analysts?|scientists?|architects?|consultants?|administrators?|testers?)\b",
    re.I,
)
MAX_MIN_YEARS = 20  # higher minimums are boilerplate in practice
FRESHER_RE = re.compile(r"\bfreshers?\b", re.I)
FRESHER_NEGATIVE = re.compile(
    r"\b(?:no|not|non)[\s-]+(?:for\s+)?freshers?\b|\bfreshers?\s+(?:(?:are|is)\s+)?(?:not|need not|cannot|can not|should not|please do not)\b",
    re.I,
)
FRESHER_POSITIVE = re.compile(
    r"\bfreshers?\s+(?:(?:are|is)\s+)?(?:can|may|welcome|eligible|encouraged|apply|preferred|also)\b"
    r"|\b(?:open to|welcomes?|for|hiring|including|suitable for|calling)\s+(?:all\s+|the\s+)?freshers?\b"
    r"|\bfreshers?\s*(?:/|or|and|&)\s*experienced\b|\bexperienced\s*(?:/|or|and|&)\s*freshers?\b"
    r"|\bexperience\s*[:-]\s*freshers?\b|\bno (?:prior )?experience (?:is )?required\b",
    re.I,
)

LEVEL_RULES = [
    ("Intern", re.compile(r"\b(?:intern|internship|trainee|apprentice)\b", re.I)),
    ("Director+", re.compile(r"\b(?:director|vp|vice president|head of|chief|cto|cio|cdo)\b", re.I)),
    ("Principal/Staff", re.compile(r"\b(?:principal|staff|distinguished|architect)\b", re.I)),
    ("Lead/Manager", re.compile(r"\b(?:lead|manager|supervisor)\b", re.I)),
    ("Senior", re.compile(r"\b(?:senior|sr\b\.?|iii|iv)\b", re.I)),
    ("Junior", re.compile(r"\b(?:junior|jr\b\.?|associate|graduate|fresher|entry)\b", re.I)),
]
LINKEDIN_LEVELS = {"internship": "Intern", "entry level": "Entry", "associate": "Junior", "mid-senior level": "Mid-Senior",
                   "director": "Director+", "executive": "Director+"}

# Role-matching text: title, rule skills and the part of the description about the work (company intros and benefits
# usually come before the first heading). Without a heading, or with one in the last 1500 characters: the end of the description.
ROLE_SECTION_RE = re.compile(r"responsibilities|requirements|qualifications|what you(?:'ll| will) do|must[- ]haves?|key skills", re.I)


# ---------------------------------------------------------------------------------------------------- 03 functions
def keyword_regex(keywords):
    alternatives = sorted({keyword.lower().strip() for keyword in keywords if keyword.strip()}, key=len, reverse=True)
    if not alternatives:
        return None
    return re.compile(r"(?<![a-z0-9])(?:" + "|".join(re.escape(a) for a in alternatives) + r")(?![a-z0-9])")


def clean_title(title):
    return re.sub(r"_+", " ", title or "")  # Workday titles like IN_Senior Associate_Data Engineering


def is_fresher(title, text):
    """'fresher' only counts in the title or with positive context ("freshers can apply"), never in "no freshers"."""
    if FRESHER_RE.search(clean_title(title)):
        return True
    return not FRESHER_NEGATIVE.search(text) and bool(FRESHER_POSITIVE.search(text))


def extract_experience(text, title=""):
    text = text or ""
    candidates = []
    for priority, (kind, pattern) in enumerate(EXPERIENCE_PATTERNS):
        for match in pattern.finditer(text):
            window = text[max(0, match.start() - 80): match.end() + 80]
            close = text[max(0, match.start() - 30): match.end() + 30]
            if not EXPERIENCE_WORD.search(window) or EXCLUDE_CONTEXT.search(close):
                continue
            prefix = re.split(r"[.!?;\n]", text[max(0, match.start() - 40): match.start()])[-1]  # same sentence only
            before = prefix + match.group(0)
            if BOILERPLATE_BEFORE.search(before) and not PERSON_BEFORE.search(before):
                continue
            low = int(match.group(1))
            high = int(match.group(2)) if kind == "range" else None
            if high is not None and high < low:
                low, high = high, low
            if low > MAX_MIN_YEARS or (high is not None and high > 30):
                continue
            candidates.append((match.start(), priority, low, high))
    if candidates:
        _, _, low, high = min(candidates)
        return low, high
    if is_fresher(title, text):
        return 0, 1
    return None, None


def years_level(min_years):
    if min_years is None:
        return None
    if min_years < 1:
        return "Entry"
    if min_years < 3:
        return "Junior"
    if min_years < 6:
        return "Mid"
    if min_years < 10:
        return "Senior"
    return "Lead/Manager"


def experience_level(title, seniority_level, min_years):
    for level, pattern in LEVEL_RULES:
        if pattern.search(title or ""):
            return level
    return years_level(min_years) or LINKEDIN_LEVELS.get((seniority_level or "").lower())


def detect_language(text):
    sample = (text or "")[:1500]
    if len(sample) < 100:
        return None  # too short to be reliable -> treated as unknown (not excluded)
    if detect_langs is None:
        return None
    try:
        return detect_langs(sample)[0].lang
    except LangDetectException:
        return None


def role_text(title, skills, description):
    description = description or ""
    tail_start = max(0, len(description) - ROLE_SLICE_CHARS)
    match = ROLE_SECTION_RE.search(description)
    start = min(match.start(), tail_start) if match else tail_start
    parts = [clean_title(title).strip()]
    if skills:
        parts.append("Skills: " + ", ".join(skills[:ROLE_TEXT_SKILLS]))
    parts.append(description[start: start + ROLE_SLICE_CHARS].strip())
    return ". ".join(part for part in parts if part)


class Rules:
    """The data-dependent 03 rules (cell 6) built from Refs: title rules, scope keywords, skills regex, role aliases."""

    def __init__(self, refs):
        categories = refs.categories  # by priority
        self.roles = list(refs.roles)  # by category, role_title
        self.role_titles = [row["role_title"] for row in self.roles]
        self.role_category = {row["role_title"]: row["category"] for row in self.roles}
        self.role_in_scope = {row["role_title"]: bool(row["in_scope"]) for row in self.roles}
        category_names = [row["category"] for row in categories]
        self.in_scope_roles = sorted(row["role_title"] for row in self.roles if row["in_scope"])
        self.in_scope_categories = sorted({self.role_category[role] for role in self.in_scope_roles})
        self.out_of_scope_categories = sorted(set(category_names) - set(self.in_scope_categories))

        self.title_rules = [(row["category"], keyword_regex(row["title_keywords"])) for row in categories if row["title_keywords"]]
        self.in_scope_title_re = keyword_regex(
            [kw for row in categories if row["category"] in self.in_scope_categories for kw in row["title_keywords"] or []])
        self.out_of_scope_title_re = keyword_regex(
            [kw for row in categories if row["category"] in self.out_of_scope_categories for kw in row["title_keywords"] or []])
        self.role_alias_rules = [keyword_regex(row["aliases"]) if row["aliases"] else None for row in self.roles]

        self.alias_to_skill, self.skill_group, self.skill_implies = {}, {}, {}
        for row in refs.skills:
            self.skill_group[row["skill"]] = row["skill_group"]
            if row["implies"]:
                self.skill_implies[row["skill"]] = list(row["implies"])
            for alias in row["aliases"] or []:
                self.alias_to_skill.setdefault(alias.lower(), (row["skill"], row["skill_group"]))
        for skill in refs.custom_skills:  # skills users typed, matched as typed
            self.alias_to_skill.setdefault(skill.lower(), (skill, "Custom"))
            self.skill_group.setdefault(skill, "Custom")
        self.skill_re = re.compile(
            r"(?<![a-z0-9])("
            + "|".join(re.escape(alias) + NEGATIVE_CONTEXT.get(alias, "")
                       for alias in sorted(self.alias_to_skill, key=len, reverse=True))
            + r")(?![a-z0-9])",
            re.IGNORECASE,
        )

    def title_category(self, title):
        lowered = clean_title(title).lower()
        for category, pattern in self.title_rules:
            if pattern.search(lowered):
                return category
        return None

    def title_out_of_scope(self, title, title_skills):
        """Hard exclusion by title: a keyword of a category without in-scope roles and nothing in scope (keyword or
        technical skill). Mixed titles ("Marketing Data Analyst", "Sales Engineer - Python") are left to the roles."""
        lowered = clean_title(title).lower()
        if self.out_of_scope_title_re is None or not self.out_of_scope_title_re.search(lowered):
            return False
        if self.in_scope_title_re is not None and self.in_scope_title_re.search(lowered):
            return False
        return not any(self.skill_group.get(skill) not in NON_SCOPE_SKILL_GROUPS for skill in title_skills)

    def extract_skills(self, text):
        skills, groups = [], []
        for match in self.skill_re.finditer(text or ""):
            skill, group = self.alias_to_skill[match.group(1).lower()]
            if skill not in skills:
                skills.append(skill)
            if group not in groups:
                groups.append(group)
        # Implied parent skills go last, so a job asking for "Azure Data Factory" also matches a profile skill "Azure"
        for skill in list(skills):
            for parent in self.skill_implies.get(skill, []):
                if parent not in skills:
                    skills.append(parent)
                if self.skill_group.get(parent) and self.skill_group[parent] not in groups:
                    groups.append(self.skill_group[parent])
        return skills, groups

    def bonuses(self, title):
        """Per role: (alias in title, role category == title-rule category) as 0/1 arrays."""
        lowered = clean_title(title).lower()
        rule_category = self.title_category(title)
        alias = np.array([1.0 if rule is not None and rule.search(lowered) else 0.0 for rule in self.role_alias_rules])
        category = np.array([1.0 if rule_category and row["category"] == rule_category else 0.0 for row in self.roles])
        return alias, category


def stage1(row, rules):
    """03 enrich_rows for one CleanRow: (result without roles, title skills). not_india cannot happen (clean keeps India)."""
    title = clean_title(row.get("title"))
    description = row.get("description") or ""
    language = detect_language(description)
    min_years, max_years = extract_experience(description, title)
    skills, skill_groups = rules.extract_skills(f"{title}. {description}")
    title_skills, _ = rules.extract_skills(title)
    exclusion = []
    if row.get("is_india") is False:
        exclusion.append("not_india")
    if language not in (None, "en"):
        exclusion.append(f"non_english:{language}")
    if rules.title_out_of_scope(title, title_skills):
        exclusion.append(SCOPE_REASON)  # e.g. "Senior Accountant": no role matching
    return {
        "job_key": row.get("job_key"),
        "eligible": not exclusion,
        "exclusion_reason": ",".join(exclusion) or None,
        "language": language,
        "experience_min_years": min_years,
        "experience_max_years": max_years,
        "experience_level": experience_level(title, row.get("seniority_level"), min_years),
        "skills": skills,
        "skill_groups": skill_groups,
        "category": rules.title_category(title),  # title-rule hint; replaced by the role's category below
        "role_title": None,
        "role_score": None,
        "role_alternative": None,
        "role_method": ROLE_METHOD,
    }


# ---------------------------------------------------------------------------------------------------- roles
def _role_scores(sims, alias, category, bonus_weight_alias, bonus_weight_category):
    return sims.astype(float) + bonus_weight_alias * alias + bonus_weight_category * category


def match_roles(jobs, rules, *, embed="auto", embed_budget_s=DEFAULT_EMBED_BUDGET_S, model=None, text_chars=EMBED_TEXT_CHARS):
    """jobs: [(title, role text)]. Returns ([(scores array over rules.roles, method label)], stats).
    embed: 'auto' (bge-small within the budget, the rest lexical) | 'lexical'. model: a loaded FastEmbedModel (tests)."""
    stats = {"embed": "lexical", "embedded": 0, "lexical_fallback": 0, "model_seconds": 0.0, "embed_seconds": 0.0,
             "embed_error": None}
    if not jobs:
        return [], stats
    started = time.monotonic()
    deadline = started + max(0.0, float(embed_budget_s))
    bonuses = [rules.bonuses(title) for title, _ in jobs]

    vectors = None
    attempted = embed != "lexical" and embed_budget_s > 0
    if attempted:
        if model is None:
            model, stats["model_seconds"], stats["embed_error"] = embedding.FastEmbedModel.load()
            stats["model_seconds"] = round(stats["model_seconds"], 2)
        if model is not None:
            try:
                role_vectors = model.embed([f"{row['role_title']}. {row['description']}" for row in rules.roles])
                job_vectors = model.embed([text[:text_chars] for _, text in jobs], deadline=deadline)
                vectors = (role_vectors, job_vectors)
                stats["embed"] = model.label
            except Exception as exc:  # noqa: BLE001 lexical for everything
                stats["embed_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    stats["embed_seconds"] = round(time.monotonic() - started, 2)

    results = [None] * len(jobs)
    embedded = 0
    if vectors is not None:
        role_matrix, job_matrix = vectors
        embedded = len(job_matrix)
        if embedded:
            sims = job_matrix @ role_matrix.T
            for index in range(embedded):
                alias, category = bonuses[index]
                results[index] = (_role_scores(sims[index], alias, category, TITLE_ALIAS_BONUS, CATEGORY_RULE_BONUS), stats["embed"])
    rest = [index for index in range(len(jobs)) if results[index] is None]
    if rest:
        space = embedding.LexicalSpace([embedding.role_doc(row) for row in rules.roles])
        sims = space.job_matrix([embedding.job_doc(clean_title(jobs[i][0]), jobs[i][1]) for i in rest]) @ space.role_matrix.T
        for position, index in enumerate(rest):
            alias, category = bonuses[index]
            results[index] = (_role_scores(sims[position], alias, category, LEXICAL_BONUS, LEXICAL_BONUS), "lexical")
    stats["embedded"] = embedded
    stats["lexical_fallback"] = len(rest) if attempted else 0  # jobs the model should have embedded
    stats["lexical"] = len(rest)
    return results, stats


def scope_margin_for(method):
    return SCOPE_MARGINS.get(method, EMBED_SCOPE_MARGIN)


def choose_role(scores, rules, scope_margin=0.0):
    """(best role, second role, best score, in scope). scope_margin > 0: an in-scope best role must beat the best
    out-of-scope role by at least that much, else the job counts as out of scope."""
    order = np.argsort(-scores, kind="stable")
    best, second = rules.roles[order[0]], rules.roles[order[1]] if len(order) > 1 else None
    in_scope = bool(best["in_scope"])
    if in_scope and scope_margin > 0:
        out_scores = [scores[i] for i in order if not rules.roles[i]["in_scope"]]
        if out_scores and scores[order[0]] - out_scores[0] < scope_margin:
            in_scope = False
    return best, second, float(scores[order[0]]), in_scope


def enrich(rows, refs, *, embed_budget_s=DEFAULT_EMBED_BUDGET_S, embed=None, scope_margin=None, model=None):
    """CleanRow dicts -> (results, stats); one result per row, in order:
    {job_key, eligible, exclusion_reason, language, experience_min_years, experience_max_years, experience_level, skills,
     skill_groups, category, role_title, role_score, role_alternative, role_method: 'fallback'}
    stats: {embed: 'bge-small'|'lexical', embedded, lexical_fallback, seconds, excluded: {reason: n}, ...}.
    embed: 'auto' | 'lexical' (env FALLBACK_EMBED, default auto). scope_margin: one margin for every job (env
    FALLBACK_SCOPE_MARGIN); default None = per vector type (EMBED_SCOPE_MARGIN, SCOPE_MARGINS)."""
    started = time.monotonic()
    embed = embed or os.getenv("FALLBACK_EMBED") or "auto"
    if scope_margin is None and os.getenv("FALLBACK_SCOPE_MARGIN"):
        scope_margin = float(os.getenv("FALLBACK_SCOPE_MARGIN"))
    rules = getattr(refs, "_rules", None)
    if rules is None:
        rules = Rules(refs)
        try:
            refs._rules = rules  # cached per Refs object
        except AttributeError:
            pass

    results = [stage1(row, rules) for row in rows]
    need = [index for index, result in enumerate(results) if result["eligible"]]
    jobs = [(rows[i].get("title"), role_text(rows[i].get("title"), results[i]["skills"], rows[i].get("description"))) for i in need]
    scored, role_stats = match_roles(jobs, rules, embed=embed, embed_budget_s=embed_budget_s, model=model)
    methods = {}
    for index, (scores, method) in zip(need, scored):
        margin = scope_margin_for(method) if scope_margin is None else float(scope_margin)
        best, second, score, in_scope = choose_role(scores, rules, margin)
        result = results[index]
        # role_score is shown as "role confidence N%" (and breaks fit-sort ties): bge-small cosines are on Databricks'
        # gte-large scale (median about 0.77 on both), lexical TF-IDF scores are not (median about 0.24), so none then
        result.update(role_title=best["role_title"], role_alternative=second["role_title"] if second else None,
                      role_score=None if method == "lexical" else round(score, 4),
                      category=rules.role_category[best["role_title"]])
        methods[method] = methods.get(method, 0) + 1
        if not in_scope:
            result["eligible"] = False
            result["exclusion_reason"] = SCOPE_REASON

    excluded = {}
    for result in results:
        for reason in (result["exclusion_reason"] or "").split(","):
            if reason:
                key = "non_english" if reason.startswith("non_english:") else reason
                excluded[key] = excluded.get(key, 0) + 1
    margins = scope_margin if scope_margin is not None else {m: scope_margin_for(m) for m in methods}
    stats = {**role_stats, "rows": len(rows), "eligible": sum(1 for r in results if r["eligible"]), "excluded": excluded,
             "vectors": methods, "scope_margin": margins, "enrichment_version": ENRICHMENT_VERSION,
             "seconds": round(time.monotonic() - started, 2)}
    return results, stats
