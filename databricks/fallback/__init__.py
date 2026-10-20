"""GitHub fallback pipeline: processes the ATS Scrapers CSVs on the runner and publishes them to Supabase while
Databricks is paused (design: clean.py = 02 rules, enrich.py = 03 rules + local role matching, publish.py)."""
