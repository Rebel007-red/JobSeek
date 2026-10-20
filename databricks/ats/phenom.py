"""Phenom People career sites (careers.cisco.com, jobs-ta.pwc.com, careers.mastercard.com, ...): the JSON widget API the
site's own search page calls. No browser, no cookie, no CSRF token.

SITE    GET https://{host}/{country}/{lang}/ (or the host root, which redirects to the default locale). Every Phenom page
        carries `var phApp = phApp || {...}`: widgetApiEndpoint (https://{host}/widgets), locale ('en_global'), country
        ('global'), siteType ('external'), baseUrl, refNum (the tenant; the API never needs it). A page without phApp is
        not a Phenom site.
LIST    POST {widgetApiEndpoint} {"ddoKey": "refineSearch", "from": n, "size": 100, "jobs": true,
        "selected_fields": {"country": ["India"]}, "lang": locale, "country": country, ...}
        -> {"refineSearch": {"status": 200, "totalHits": n, "data": {"jobs": [...], "aggregations": [...]}}}.
        The country facet is case-sensitive and matches ANY location of a multi-location job; without "jobs": true the
        jobs list is empty. The server caps size at 500 and has no date sort (relevance only), so every India job is
        read (a few requests per site) and the posted-date window is applied here (run_company).
DETAIL  POST {widgetApiEndpoint} {"ddoKey": "jobDetail", "jobId": id, ...} -> {"jobDetail": {"status": 200, "hits": 1,
        "data": {"job": {description (HTML), ml_Description (plain text), ...}}}}; status 200 with hits 0 = the job is
        closed (dropped); any other status is a failed fetch (the row stays, without a description).
        The job page's HTML has the same data but mangles some characters (U+FFFD) and its JSON-LD datePosted is
        refreshed for SEO, so it is not used.
DATES   postedDate ('2026-10-06T00:00:00.000+0000', midnight UTC, no time part) is the posting's calendar date: its date
        part matched Workday's own startDate on 15 of 15 jobs checked. dateCreated (the requisition) is a fallback only.
robots.txt (one template on every Phenom site) allows /widgets, /{country}/{lang}/job/... and the search pages, and
disallows */apply, */jobcart and the like. applyUrl points to the ATS behind the site (often Workday), so job_url is the
Phenom job page.

Keys: job_id = jobId (unique within one locale; PwC '744727WD', Mastercard 'R-292753'). A Phenom site in front of
Workday has other job ids than workday.py (the Workday URL suffix), so a company added both ways shows its jobs twice;
keep one row per employer.

companies row: ats_type='phenom', slug={host}, api_url=https://{host}/{country}/{lang}/ (the locale of the pasted link;
https://{host}/ when the link names none: the site's default locale is read when it runs). A ?keywords= query is
dropped: the site's keyword search is fuzzy and hardly narrows the list, and the pipeline classifies roles itself.
"""
import json
import re
from datetime import date
from urllib.parse import quote, urlparse

from ats.base import (
    AtsAdapter,
    Posting,
    company_values,
    date_from_iso,
    html_to_text,
    is_india_country,
    normalize_employment,
    normalize_seniority,
)
from scraper_common import ScrapeFailed

PAGE_SIZE = 100
MAX_PAGES = 50                 # 5,000 India jobs per site; the request budget is the other guard
HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
COUNTRY_SEGMENT_RE = re.compile(r"^(?:[a-z]{2}|global)$")
LANG_SEGMENT_RE = re.compile(r"^[a-z]{2}$")
PHAPP_RE = re.compile(r"var\s+phApp\s*=\s*phApp\s*\|\|\s*")
POSTED_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
POSTAL_CODE_RE = re.compile(r"^[\d\s-]+$")
# The detail fields that hold the job text, in the order the job page shows them
DESCRIPTION_PARTS = ("descriptionSummary", "jobDescription", "description", "additionalJobDescription")
# The India value of the country facet; another spelling seen in the facet counts is tried when this one finds nothing
INDIA_FACET = "India"
INDIA_FACET_NAMES = {"india", "inde", "indien", "indía", "índia"}
WORKPLACE = {"hybrid": "hybrid", "remote": "remote", "onsite only": "onsite", "onsite": "onsite", "on-site": "onsite",
             "in office": "onsite", "office": "onsite"}
# Hosts of the other ATS the form offers: a link to one of them is not a Phenom site
OTHER_ATS_HOSTS = ("myworkdayjobs.com", "myworkdaysite.com", "greenhouse.io", "lever.co", "ashbyhq.com",
                   "smartrecruiters.com", "workable.com", "oraclecloud.com", "darwinbox.in", "darwinbox.com",
                   "keka.com", "successfactors.com", "successfactors.eu", "sapsf.com", "linkedin.com")


def _is_other_ats(host):
    return any(host == base or host.endswith(f".{base}") for base in OTHER_ATS_HOSTS)


def parse_site(value):
    """(host, country, lang) of a Phenom career site link; country / lang are None when the path names no locale
    (the host root). None for anything that is not an https link to a plausible career host."""
    text = str(value or "").strip()
    if not text or any(ch.isspace() for ch in text):
        return None
    explicit = "://" in text
    parsed = urlparse(text if explicit else f"https://{text}")
    if parsed.scheme != "https":
        return None
    host = (parsed.hostname or "").lower()
    if not HOST_RE.match(host) or _is_other_ats(host) or host.endswith("phenompeople.com"):
        return None
    segments = [segment.lower() for segment in parsed.path.split("/") if segment]
    if len(segments) >= 2 and COUNTRY_SEGMENT_RE.match(segments[0]) and LANG_SEGMENT_RE.match(segments[1]):
        return host, segments[0], segments[1]
    return host, None, None


def site_url(host, country, lang):
    return f"https://{host}/{country}/{lang}/" if country and lang else f"https://{host}/"


def read_phapp(html):
    """The phApp site config object of a Phenom page, or None."""
    match = PHAPP_RE.search(html or "")
    if not match:
        return None
    try:
        value = json.JSONDecoder().raw_decode(html[match.end():])[0]
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def posted_date(raw):
    """postedDate's calendar date ('2026-10-06T00:00:00.000+0000' -> 2026-10-06); dateCreated only when it is missing."""
    match = POSTED_DATE_RE.match(str(raw.get("postedDate") or "").strip())
    if match:
        try:
            return date.fromisoformat(match.group(1))
        except ValueError:
            pass
    return date_from_iso(raw.get("dateCreated"))


def job_description(job):
    """The job text as HTML: the site's description parts in page order, each once. Most sites (Cisco, Mastercard) put
    the whole text in description; PwC splits it into descriptionSummary (the line of service), jobDescription (the
    level's expectations) and description (the job itself; additionalJobDescription repeats it)."""
    parts = []  # (html, plain text)
    for key in DESCRIPTION_PARTS:
        value = str(job.get(key) or "").strip()
        text = html_to_text(value)
        if not text or any(text in seen for _, seen in parts):
            continue
        # a later part that contains an earlier one replaces it
        parts = [(html, seen) for html, seen in parts if seen not in text] + [(value, text)]
    return "\n".join(html for html, _ in parts)


def clean_location(value):
    """'Bangalore, Karnataka, India, 560068' -> 'Bangalore, Karnataka, India' (postal codes and empty parts dropped)."""
    if isinstance(value, dict):
        value = value.get("location") or value.get("cityStateCountry") or value.get("locationName") or ""
    parts = [part.strip() for part in str(value or "").split(",")]
    return ", ".join(part for part in parts if part and not POSTAL_CODE_RE.match(part))


def _locations(raw):
    values = raw.get("multi_location")
    values = values if isinstance(values, list) and values else [raw.get("location")]
    return [text for text in (clean_location(value) for value in values) if text]


def _countries(raw):
    countries = [str(raw.get("country") or "").strip()]
    for item in raw.get("multi_location_array") or []:
        if isinstance(item, dict):
            last = str(item.get("location") or "").rsplit(",", 1)[-1].strip()
            countries.append(last)
    for item in raw.get("multi_location") or []:
        if isinstance(item, dict):
            countries.append(str(item.get("country") or "").strip())
    return [country for country in dict.fromkeys(countries) if country and not POSTAL_CODE_RE.match(country)]


class PhenomAdapter(AtsAdapter):
    name = "phenom"
    label = "Phenom"
    request_delay = 1.0
    timeout = 40
    extra_headers = {"Accept": "application/json, text/html;q=0.9, */*;q=0.5"}

    def source_columns(self, value):
        site = parse_site(value)
        if not site:
            return None
        host, country, lang = site
        return {"slug": host, "api_url": site_url(host, country, lang)}

    def identify(self, company):
        values = company_values(company)
        if not values:
            raise ScrapeFailed("Missing Phenom career site URL")
        for value in values:
            site = parse_site(value)
            if site:
                host, country, lang = site
                url = site_url(host, country, lang)
                # base (the locale's root, for job and board URLs) is confirmed from the page's phApp in fetch()
                return {"host": host, "site_url": url, "country": country, "lang": lang, "base": url}
        raise ScrapeFailed("Unable to derive Phenom career site")

    # -- the site config ------------------------------------------------------------------------------------------------

    def _load_site(self, http, target):
        """Read phApp from the site page; fills target's widgets endpoint, locale, country and base URL."""
        response = http.get(target["site_url"])
        config = read_phapp(response.text or "")
        if not config:
            raise ScrapeFailed(f"not a Phenom career site ({target['host']})")
        final_host = (urlparse(getattr(response, "url", "") or "").hostname or target["host"]).lower()
        endpoint = str(config.get("widgetApiEndpoint") or "").strip()
        endpoint_host = (urlparse(endpoint).hostname or "").lower()
        if not endpoint.startswith("https://") or endpoint_host not in (target["host"], final_host):
            endpoint = f"https://{final_host}/widgets"  # never post to another host than the site's
        country = str(config.get("country") or target.get("country") or "global").strip()
        locale = str(config.get("locale") or "").strip()
        if not locale:
            locale = f"{target.get('lang') or 'en'}_{country}"
        base = str(config.get("baseUrl") or "").strip()
        if not base.startswith("https://") or (urlparse(base).hostname or "").lower() not in (target["host"], final_host):
            lang = locale.split("_", 1)[0].lower() or "en"
            base = f"https://{final_host}/{country.lower()}/{lang}/"
        target.update({"widgets": endpoint, "locale": locale, "site_country": country, "base": base.rstrip("/") + "/",
                       "site_type": str(config.get("siteType") or "external"), "ref_num": config.get("refNum") or ""})

    def _body(self, target, **fields):
        return {"lang": target["locale"], "deviceType": "desktop", "country": target["site_country"],
                "siteType": target["site_type"], **fields}

    def _search(self, http, target, offset, facet):
        body = self._body(target, pageName="search-results", ddoKey="refineSearch")
        body.update({"from": offset, "size": PAGE_SIZE, "jobs": True, "counts": True, "all_fields": ["country"],
                     "keywords": "", "global": True, "selected_fields": {"country": [facet]}, "locationData": {}})
        data = http.post_json(target["widgets"], body)
        result = data.get("refineSearch") if isinstance(data, dict) else None
        if not isinstance(result, dict):
            raise ScrapeFailed("unexpected Phenom response")
        if result.get("status") not in (200, None):
            raise ScrapeFailed(f"Phenom search status {result.get('status')}")
        content = result.get("data") if isinstance(result.get("data"), dict) else {}
        jobs = [job for job in content.get("jobs") or [] if isinstance(job, dict)]
        try:
            total = int(result.get("totalHits") or 0)
        except (TypeError, ValueError):
            total = 0
        return jobs, total, content.get("aggregations") or []

    @staticmethod
    def _india_facet_values(aggregations):
        """Country facet values that name India in another spelling ('india', 'Inde', 'IN'), largest first."""
        values = {}
        for aggregation in aggregations:
            if isinstance(aggregation, dict) and aggregation.get("field") == "country":
                counts = aggregation.get("value") if isinstance(aggregation.get("value"), dict) else {}
                for name, count in counts.items():
                    text = str(name or "").strip()
                    if text != INDIA_FACET and (text.lower() in INDIA_FACET_NAMES or is_india_country(text)):
                        values[text] = count if isinstance(count, int) else 0
        return sorted(values, key=lambda name: -values[name])

    def fetch(self, http, target, ctx):
        self._load_site(http, target)
        facet = INDIA_FACET
        page, total, aggregations = self._search(http, target, 0, facet)
        if not page and total == 0:
            for other in self._india_facet_values(aggregations)[:1]:
                facet = other
                page, total, aggregations = self._search(http, target, 0, facet)
        target["facet"] = facet
        postings, seen, offset = [], set(), 0
        for _ in range(MAX_PAGES):
            fresh = [job for job in page if str(job.get("jobId") or "").strip() not in seen]
            seen.update(str(job.get("jobId") or "").strip() for job in fresh)
            postings.extend(fresh)
            # the next page starts after the jobs this one returned (a site that serves fewer than PAGE_SIZE per page
            # would otherwise lose the rest of every page); without a totalHits a short page is the last one
            offset += len(page)
            if not page or not fresh or (offset >= total if total else len(page) < PAGE_SIZE):
                break
            page, total, _ = self._search(http, target, offset, facet)
        return postings

    def parse(self, raw, target, ctx):
        if not isinstance(raw, dict):
            return None
        job_id = str(raw.get("jobId") or raw.get("reqId") or "").strip()
        if not job_id:
            return None
        workplace = WORKPLACE.get(re.sub(r"\s+", " ", str(raw.get("RemoteType") or "")).strip().lower())
        return Posting(
            job_id=job_id,
            title=raw.get("title") or "",
            job_url=f"{target['base']}job/{quote(job_id, safe='')}",
            locations=_locations(raw),
            countries=_countries(raw),
            posted_on=posted_date(raw),
            workplace=workplace,
            employment_type=normalize_employment(raw.get("type")),
            seniority_level=normalize_seniority(raw.get("managementLevel") or raw.get("grade")),
            job_function=str(raw.get("category") or "").strip(),
            needs_detail=True,  # the list has a ~300-character AI teaser, not the job description
            extra={"jobSeqNo": str(raw.get("jobSeqNo") or "").strip()},
        )

    def fetch_detail(self, http, target, posting, ctx):
        body = self._body(target, pageName="job", ddoKey="jobDetail", jobId=posting.job_id)
        data = http.post_json(target["widgets"], body)
        result = data.get("jobDetail") if isinstance(data, dict) else None
        if not isinstance(result, dict):
            raise ScrapeFailed("unexpected Phenom job detail")
        if result.get("status") not in (200, None):
            # a server error is not a closed job: the row stays (without a description) and counts as a failed fetch
            raise ScrapeFailed(f"Phenom job detail status {result.get('status')}")
        content = result.get("data") if isinstance(result.get("data"), dict) else {}
        job = content.get("job") if isinstance(content.get("job"), dict) else None
        if not job or result.get("hits") == 0:
            # closed since the list was read: no row (india=False makes run_company leave it out)
            posting.india = False
            posting.extra["closed"] = True
            return posting
        description = job_description(job)
        if description:
            posting.description, posting.description_html = description, True
        else:
            posting.description = str(job.get("ml_Description") or "").strip()
            posting.description_html = False
        if posting.posted_on is None:
            posting.posted_on = posted_date(job)
        if not posting.locations:
            posting.locations = _locations(job)
            posting.countries = posting.countries or _countries(job)
        return posting

    def board_url(self, target):
        return f"{target.get('base') or target['site_url']}search-results"
