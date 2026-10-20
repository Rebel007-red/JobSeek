"""Phenom adapter against the recorded fixtures (site page + refineSearch list + jobDetail widget calls)."""
import copy
import unittest
from datetime import date

from harness import FakeResponse, FakeSession, assert_rows_valid, load_json, load_text, run_offline

from ats.base import html_to_text, job_key
from ats.phenom import PhenomAdapter, clean_location, job_description, parse_site, posted_date, read_phapp

TODAY = date(2026, 10, 19)
# The robots.txt template every Phenom site serves (shortened): the API and job pages are allowed
ROBOTS = ("User-agent: *\nDisallow: */apply\nDisallow: */jobcart\nDisallow: */chatbot\nDisallow: */px-widgets\n"
          "Disallow: */iauth\nDisallow: */phenomtrack.min.js\n")
SITES = {
    "cisco": ("careers.cisco.com", "2022677"),
    "pwc": ("jobs-ta.pwc.com", "738102WD"),
    "mastercard": ("careers.mastercard.com", "R-292753"),
    "thermofisher": ("jobs.thermofisher.com", "R-01368226"),
    "siemenshealthineers": ("careers.siemens-healthineers.com", "P-100804"),
}


def listing(site):
    return copy.deepcopy(load_json("phenom", f"{site}_refinesearch_india.json"))


def detail(site):
    return copy.deepcopy(load_json("phenom", f"{site}_jobdetail_{SITES[site][1]}.json"))


def page_html(site, **overrides):
    """The recorded search page of Cisco / PwC, or Cisco's with phApp values replaced (another site / locale)."""
    text = load_text("phenom", f"{site if site in ('cisco', 'pwc') else 'cisco'}_search_page.html")
    host = SITES[site][0]
    if site not in ("cisco", "pwc"):
        text = text.replace("careers.cisco.com", host)
    for key, value in overrides.items():
        config = read_phapp(text)
        text = text.replace(f'"{key}":"{config[key]}"', f'"{key}":"{value}"')
    return text


class Widgets:
    """Answers POST /widgets by ddoKey: refineSearch pages (from -> response) and jobDetail (jobId -> response)."""

    def __init__(self, pages=None, details=None, detail_default=None):
        self.pages = pages or {}
        self.details = details or {}
        self.detail_default = detail_default
        self.bodies = []

    def __call__(self, _method, url, kwargs):
        body = kwargs.get("json") or {}
        self.bodies.append(body)
        if body.get("ddoKey") == "refineSearch":
            key = (body["from"], tuple(body["selected_fields"]["country"]))
            if key in self.pages:
                return FakeResponse(200, self.pages[key], url=url)
            return FakeResponse(200, self.pages.get(body["from"], empty_page()), url=url)
        if body.get("ddoKey") == "jobDetail":
            answer = self.details.get(body["jobId"], self.detail_default)
            if isinstance(answer, FakeResponse):
                return answer
            if answer is None:
                return FakeResponse(200, {"jobDetail": {"status": 200, "hits": 0, "data": {}}}, url=url)
            job = copy.deepcopy(answer)
            job["jobDetail"]["data"]["job"]["jobId"] = body["jobId"]
            return FakeResponse(200, job, url=url)
        raise AssertionError(f"unexpected widgets body {body}")

    def of(self, key):
        return [body for body in self.bodies if body.get("ddoKey") == key]


def empty_page(total=0):
    return {"refineSearch": {"status": 200, "hits": 0, "totalHits": total, "data": {"jobs": [], "aggregations": []}}}


def site_session(site, widgets, page=None, page_url=None, robots=ROBOTS):
    host = SITES[site][0]
    text = page if page is not None else page_html(site)

    def site_page(_method, url, _kwargs):
        return FakeResponse(200, text=text, url=page_url or url)
    return (FakeSession()
            .add("GET", rf"^https://{host}/robots\.txt$", text=robots, headers={"Content-Type": "text/plain"})
            .add("GET", rf"^https://{host}/(?!widgets)", responder=site_page)
            .add("POST", rf"^https://{host}/widgets$", responder=widgets))


def company(site, **columns):
    host = SITES[site][0]
    return {"name": site.title(), "ats_type": "phenom", "slug": host, "api_url": f"https://{host}/global/en/",
            **columns}


class PhenomUnitTest(unittest.TestCase):
    def test_parse_site(self):
        self.assertEqual(parse_site("https://careers.cisco.com/global/en/job/2013158/x"),
                         ("careers.cisco.com", "global", "en"))
        self.assertEqual(parse_site("careers.mastercard.com"), ("careers.mastercard.com", None, None))
        self.assertEqual(parse_site("https://careers.cisco.com/ca/fr/search-results?keywords=x"),
                         ("careers.cisco.com", "ca", "fr"))
        self.assertIsNone(parse_site("http://careers.cisco.com/global/en"))
        self.assertIsNone(parse_site("https://pwc.wd3.myworkdayjobs.com/en-US/Global_Experienced_Careers/"))

    def test_read_phapp(self):
        config = read_phapp(load_text("phenom", "pwc_search_page.html"))
        self.assertEqual((config["widgetApiEndpoint"], config["locale"], config["country"], config["refNum"]),
                         ("https://jobs-ta.pwc.com/widgets", "en_global", "global", "PACPACGLOBAL"))
        self.assertIsNone(read_phapp("<html><script>var other = {};</script></html>"))
        self.assertIsNone(read_phapp("var phApp = phApp || {broken"))

    def test_dates_and_locations(self):
        self.assertEqual(posted_date({"postedDate": "2026-10-06T00:00:00.000+0000"}), date(2026, 10, 6))
        # midnight UTC is not shifted, and dateCreated is used only without postedDate
        self.assertEqual(posted_date({"postedDate": "2026-10-06T00:00:00.000+0000",
                                      "dateCreated": "2026-07-01T20:00:00.000+0000"}), date(2026, 10, 6))
        self.assertEqual(posted_date({"dateCreated": "2026-07-01T20:00:00.000+0000"}), date(2026, 7, 2))
        self.assertIsNone(posted_date({}))
        self.assertEqual(clean_location("Bangalore, Karnataka, India, 560068"), "Bangalore, Karnataka, India")
        self.assertEqual(clean_location({"location": "Pune, , India"}), "Pune, India")


class PhenomRunTest(unittest.TestCase):
    def run_site(self, site, widgets, columns=None, **kwargs):
        session = kwargs.pop("session", None) or site_session(site, widgets, **{k: kwargs.pop(k) for k in
                                                                               ("page", "page_url") if k in kwargs})
        result = run_offline(PhenomAdapter(), company(site, **(columns or {})), session, today=TODAY, **kwargs)
        return result, session

    def test_cisco_rows_with_details(self):
        widgets = Widgets(pages={0: listing("cisco")}, detail_default=detail("cisco"))
        result, session = self.run_site("cisco", widgets)
        self.assertTrue(result.ok, result.error)
        self.assertEqual((result.found, result.parsed, result.india, result.details_fetched, len(result.rows)),
                         (3, 3, 3, 3, 3))
        assert_rows_valid(self, result.rows, "phenom", today=TODAY)
        search = widgets.of("refineSearch")[0]
        self.assertEqual({key: search[key] for key in ("ddoKey", "from", "size", "jobs", "lang", "country", "siteType",
                                                       "selected_fields", "keywords")},
                         {"ddoKey": "refineSearch", "from": 0, "size": 100, "jobs": True, "lang": "en_global",
                          "country": "global", "siteType": "external", "selected_fields": {"country": ["India"]},
                          "keywords": ""})
        self.assertEqual(widgets.of("jobDetail")[0]["lang"], "en_global")
        self.assertEqual(session.urls("GET")[1], "https://careers.cisco.com/global/en/")
        row = result.rows[0]
        self.assertEqual(row["job_id"], "2022677")
        self.assertEqual(row["title"], "Database Administrator")
        self.assertEqual(row["location"], "Bangalore, India (Onsite)")
        self.assertEqual(result.rows[1]["location"], "Bangalore, India (Hybrid)")
        self.assertEqual(row["job_url"], "https://careers.cisco.com/global/en/job/2022677")
        self.assertEqual(row["company_url"], "https://careers.cisco.com/global/en/search-results")
        self.assertEqual((row["posted_date"], row["posted_days"]), ("12/10/2026", 7))
        self.assertEqual((row["employment_type"], row["job_function"]), ("Full-time", "Information Technology"))
        self.assertTrue(row["description"].startswith("Meet the Team The Cisco IT team"), row["description"][:80])
        self.assertIn("Oracle Database Administration:", row["description"])
        self.assertIn("Cisco’s operations", row["description"])  # the widget JSON keeps U+2019
        self.assertGreater(len(row["description"]), 4000)

    def test_owner_row_with_keywords_reads_every_india_job(self):
        # the owner's stored row: a search link with ?keywords=, slug empty
        widgets = Widgets(pages={0: listing("pwc")}, detail_default=detail("pwc"))
        columns = {"slug": None, "api_url": "https://jobs-ta.pwc.com/global/en/search-results?keywords=Data%20Engineer"}
        result, session = self.run_site("pwc", widgets, columns=columns)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(session.urls("GET")[1], "https://jobs-ta.pwc.com/global/en/")
        self.assertEqual(widgets.of("refineSearch")[0]["keywords"], "")
        self.assertEqual(len(result.rows), 3)
        assert_rows_valid(self, result.rows, "phenom", today=TODAY)
        row = result.rows[0]
        self.assertEqual((row["job_id"], row["job_url"]), ("738102WD", "https://jobs-ta.pwc.com/global/en/job/738102WD"))
        self.assertEqual(row["location"], "Bangalore, India")
        self.assertEqual(row["job_function"], "Deals, Mergers and Acquisitions")

    def test_pagination_until_total(self):
        template = listing("cisco")["refineSearch"]["data"]["jobs"][0]

        def page(start, count, total=250):
            jobs = [{**copy.deepcopy(template), "jobId": str(3000000 + start + i)} for i in range(count)]
            return {"refineSearch": {"status": 200, "hits": count, "totalHits": total,
                                     "data": {"jobs": jobs, "aggregations": []}}}
        widgets = Widgets(pages={0: page(0, 100), 100: page(100, 100), 200: page(200, 50)},
                          detail_default=detail("cisco"))
        result, _ = self.run_site("cisco", widgets)
        self.assertTrue(result.ok, result.error)
        self.assertEqual([body["from"] for body in widgets.of("refineSearch")], [0, 100, 200])
        self.assertEqual((result.found, len(result.rows), result.details_fetched), (250, 250, 150))
        self.assertIn("detail fetch cap reached (150)", result.warnings)
        self.assertEqual(result.missing_descriptions, 100)

    def test_a_site_serving_short_pages_loses_no_jobs(self):
        # a tenant that serves 40 jobs per request although 100 were asked for: the next page starts at 40, not 100
        template = listing("cisco")["refineSearch"]["data"]["jobs"][0]

        def page(start, count, total=90):
            jobs = [{**copy.deepcopy(template), "jobId": str(4000000 + start + i)} for i in range(count)]
            return {"refineSearch": {"status": 200, "hits": count, "totalHits": total,
                                     "data": {"jobs": jobs, "aggregations": []}}}
        widgets = Widgets(pages={0: page(0, 40), 40: page(40, 40), 80: page(80, 10)}, detail_default=detail("cisco"))
        result, _ = self.run_site("cisco", widgets)
        self.assertTrue(result.ok, result.error)
        self.assertEqual([body["from"] for body in widgets.of("refineSearch")], [0, 40, 80])
        self.assertEqual((result.found, len(result.rows)), (90, 90))

    def test_without_total_hits_a_short_page_is_the_last(self):
        data = listing("cisco")
        data["refineSearch"].pop("totalHits", None)
        widgets = Widgets(pages={0: data}, detail_default=detail("cisco"))
        result, _ = self.run_site("cisco", widgets)
        self.assertTrue(result.ok, result.error)
        self.assertEqual([body["from"] for body in widgets.of("refineSearch")], [0])
        self.assertEqual(result.found, 3)

    def test_detail_server_error_keeps_the_row(self):
        # status 500 inside the widget answer is a failed fetch, not a closed job: the row stays without a description
        jobs = listing("cisco")["refineSearch"]["data"]["jobs"]
        error = FakeResponse(200, {"jobDetail": {"status": 500, "data": {}}})
        widgets = Widgets(pages={0: listing("cisco")}, details={jobs[0]["jobId"]: error},
                          detail_default=detail("cisco"))
        result, _ = self.run_site("cisco", widgets)
        self.assertTrue(result.ok, result.error)
        self.assertEqual([row["job_id"] for row in result.rows], [job["jobId"] for job in jobs])
        self.assertEqual((result.details_fetched, result.details_failed, result.missing_descriptions), (2, 1, 1))

    def test_an_empty_page_or_a_repeated_page_stops_paging(self):
        first = listing("cisco")
        first["refineSearch"]["totalHits"] = 900
        # the next page starts after the 3 jobs read; it repeats them, so paging stops
        widgets = Widgets(pages={0: first, 3: listing("cisco")}, detail_default=detail("cisco"))
        result, _ = self.run_site("cisco", widgets)
        self.assertTrue(result.ok, result.error)
        self.assertEqual([body["from"] for body in widgets.of("refineSearch")], [0, 3])
        self.assertEqual(result.found, 3)

    def test_window_and_seen_keys_skip_details(self):
        data = listing("cisco")
        jobs = data["refineSearch"]["data"]["jobs"]
        jobs[2]["postedDate"] = "2026-09-30T00:00:00.000+0000"  # older than the 7-day window
        seen = {job_key("phenom", "Cisco", jobs[1]["jobId"])}
        widgets = Widgets(pages={0: data}, detail_default=detail("cisco"))
        result, _ = self.run_site("cisco", widgets, seen_keys=seen)
        self.assertTrue(result.ok, result.error)
        self.assertEqual([body["jobId"] for body in widgets.of("jobDetail")], [jobs[0]["jobId"]])
        self.assertEqual((result.already_seen, result.details_fetched), (1, 1))
        self.assertEqual([row["job_id"] for row in result.rows], [jobs[0]["jobId"], jobs[1]["jobId"]])
        self.assertEqual(result.rows[1]["description"], "")  # the pipeline has it; the row refreshes last_seen_at

    def test_closed_job_is_dropped_and_failed_detail_keeps_the_row(self):
        jobs = listing("cisco")["refineSearch"]["data"]["jobs"]
        widgets = Widgets(pages={0: listing("cisco")},
                          details={jobs[0]["jobId"]: None,  # hits 0: closed since the list was read
                                   jobs[1]["jobId"]: FakeResponse(404, text="Not Found")},
                          detail_default=detail("cisco"))
        result, _ = self.run_site("cisco", widgets)
        self.assertTrue(result.ok, result.error)
        self.assertEqual([row["job_id"] for row in result.rows], [jobs[1]["jobId"], jobs[2]["jobId"]])
        self.assertEqual((result.details_fetched, result.details_failed, result.missing_descriptions), (2, 1, 1))

    def test_split_description_parts_are_joined_once(self):
        # PwC: descriptionSummary + jobDescription + description, and additionalJobDescription repeats description
        answer = detail("pwc")
        job = answer["jobDetail"]["data"]["job"]
        job.update({"descriptionSummary": "<p>At PwC, our people in deals focus on <b>M&amp;A</b>.</p>",
                    "jobDescription": "<p>Focused on relationships, you build client connections.</p>",
                    "additionalJobDescription": job["description"]})
        widgets = Widgets(pages={0: listing("pwc")}, detail_default=answer)
        result, _ = self.run_site("pwc", widgets)
        self.assertTrue(result.ok, result.error)
        text = result.rows[0]["description"]
        self.assertTrue(text.startswith("At PwC, our people in deals focus on M&A . Focused on relationships"), text[:120])
        body = html_to_text(job["description"])[:200]
        self.assertEqual(text.count(body), 1)
        assert_rows_valid(self, result.rows, "phenom", today=TODAY)
        # a part that contains an earlier one replaces it; empty parts are skipped
        self.assertEqual(job_description({"descriptionSummary": "<p>Intro</p>", "jobDescription": " ",
                                          "description": "<p>Intro</p><p>Details</p>"}), "<p>Intro</p><p>Details</p>")
        self.assertEqual(job_description({}), "")

    def test_multi_location_india_first_and_postal_codes(self):
        widgets = Widgets(pages={0: listing("thermofisher")}, detail_default=detail("thermofisher"))
        result, _ = self.run_site("thermofisher", widgets)
        self.assertTrue(result.ok, result.error)
        by_id = {row["job_id"]: row for row in result.rows}
        self.assertEqual(by_id["R-01369456"]["location"], "Bangalore, Karnātaka, India; Taguig City, Philippines")
        self.assertEqual(by_id["R-01363737"]["location"], "Mumbai, Mahārāshtra, India; Tokyo, Tokyo, Japan; "
                                                          "Singapore, Singapore; Seoul, Seoul, Korea, Republic of")
        # a job whose primary country is not India but that lists an Indian city is kept, India first
        data = listing("cisco")
        job = data["refineSearch"]["data"]["jobs"][0]
        job.update({"country": "Mexico", "location": "Guadalajara, Mexico",
                    "multi_location": ["Guadalajara, Mexico", "Bangalore, India", "Pune, India"]})
        result, _ = self.run_site("cisco", Widgets(pages={0: data}, detail_default=detail("cisco")))
        self.assertEqual(result.rows[0]["location"], "Bangalore, India; Pune, India; Guadalajara, Mexico (Onsite)")

    def test_default_locale_from_the_site_root(self):
        # careers.mastercard.com/ redirects to /us/en/: the locale and base come from that page's phApp
        page = page_html("mastercard", locale="en_us", country="us", baseUrl="https://careers.mastercard.com/us/en/")
        widgets = Widgets(pages={0: listing("mastercard")}, detail_default=detail("mastercard"))
        columns = {"slug": "careers.mastercard.com", "api_url": "https://careers.mastercard.com/"}
        result, session = self.run_site("mastercard", widgets, columns=columns, page=page,
                                        page_url="https://careers.mastercard.com/us/en")
        self.assertTrue(result.ok, result.error)
        self.assertEqual(session.urls("GET")[1], "https://careers.mastercard.com/")
        self.assertEqual({(body["lang"], body["country"]) for body in widgets.bodies}, {("en_us", "us")})
        row = result.rows[0]
        self.assertEqual(row["job_url"], "https://careers.mastercard.com/us/en/job/R-292753")
        self.assertEqual(row["company_url"], "https://careers.mastercard.com/us/en/search-results")
        self.assertEqual(row["location"], "Bangalore, Karnataka, India")  # postal code dropped
        assert_rows_valid(self, result.rows, "phenom", today=TODAY)

    def test_permanent_is_full_time(self):
        widgets = Widgets(pages={0: listing("siemenshealthineers")}, detail_default=detail("siemenshealthineers"))
        result, _ = self.run_site("siemenshealthineers", widgets)
        self.assertTrue(result.ok, result.error)
        self.assertEqual({row["employment_type"] for row in result.rows}, {"Full-time"})
        self.assertTrue(all(row["description"] for row in result.rows))

    def test_other_india_facet_spelling(self):
        found = listing("cisco")
        found["refineSearch"]["totalHits"] = 3
        empty = empty_page()
        empty["refineSearch"]["data"]["aggregations"] = [{"field": "country", "value": {"india": 3, "Mexico": 9}}]
        widgets = Widgets(pages={(0, ("India",)): empty, (0, ("india",)): found}, detail_default=detail("cisco"))
        result, _ = self.run_site("cisco", widgets)
        self.assertTrue(result.ok, result.error)
        self.assertEqual([body["selected_fields"]["country"] for body in widgets.of("refineSearch")],
                         [["India"], ["india"]])
        self.assertEqual(len(result.rows), 3)

    def test_widgets_endpoint_on_another_host_is_not_used(self):
        page = page_html("cisco", widgetApiEndpoint="https://evil.example/widgets")
        widgets = Widgets(pages={0: listing("cisco")}, detail_default=detail("cisco"))
        result, session = self.run_site("cisco", widgets, page=page)
        self.assertTrue(result.ok, result.error)
        self.assertTrue(all(url == "https://careers.cisco.com/widgets" for url in session.urls("POST")))

    def test_not_a_phenom_site_and_errors(self):
        widgets = Widgets()
        result, session = self.run_site("cisco", widgets, page="<html><body>Careers</body></html>")
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "not a Phenom career site (careers.cisco.com)")
        self.assertEqual(session.urls("POST"), [])
        bad = (FakeSession()
               .add("GET", r"careers\.cisco\.com/global/en/$", text=page_html("cisco"))
               .add("POST", r"careers\.cisco\.com/widgets$", json={"refineSearch": {"status": 500, "data": {}}}))
        result = run_offline(PhenomAdapter(), company("cisco"), bad, today=TODAY)
        self.assertEqual((result.ok, result.error), (False, "Phenom search status 500"))
        missing = run_offline(PhenomAdapter(), {"name": "X", "slug": "", "api_url": ""}, FakeSession())
        self.assertEqual(missing.error, "Missing Phenom career site URL")
        wrong = run_offline(PhenomAdapter(), {"name": "X", "slug": "Cisco", "api_url": "http://x.example/"},
                            FakeSession())
        self.assertEqual(wrong.error, "Unable to derive Phenom career site")

    def test_robots_disallowing_the_api_fails_the_company(self):
        widgets = Widgets(pages={0: listing("cisco")})
        result, _ = self.run_site("cisco", widgets, session=site_session("cisco", widgets,
                                                                          robots="User-agent: *\nDisallow: /widgets\n"))
        self.assertFalse(result.ok)
        self.assertIn("robots.txt of careers.cisco.com disallows /widgets", result.error)


if __name__ == "__main__":
    unittest.main()
