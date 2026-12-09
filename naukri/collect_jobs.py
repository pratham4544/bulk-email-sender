"""Collect job metadata from Naukri job URLs already present in the local monitor log.

Read-only: this script never clicks an Apply button or fills/submits a form.
"""

import csv
import json
import random
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from playwright.sync_api import sync_playwright


HERE = Path(__file__).resolve().parent
PROFILE_DIR = Path.home() / ".naukri-profile"
LOG_PATH = HERE / "interactions.jsonl"
CSV_PATH = HERE / "jobs.csv"
JOB_URL_RE = re.compile(r"^https://www\.naukri\.com/job-listings-[^?#]+$")


def clean_url(url: str) -> str:
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, p.path, "", ""))


def prior_job_urls() -> list[str]:
    urls = []
    if LOG_PATH.exists():
        for line in LOG_PATH.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            candidate = row.get("url", "")
            if JOB_URL_RE.match(candidate) and candidate not in urls:
                urls.append(candidate)
    return urls


def main() -> None:
    urls = prior_job_urls()
    if not urls:
        print("No Naukri job URLs found in interactions.jsonl")
        return

    fields = [
        "title", "company", "job_url", "apply_type", "apply_website", "apply_url",
        "location", "experience", "salary", "job_description", "apply_evidence",
        "collected_at_utc",
    ]
    existing = {}
    if CSV_PATH.exists():
        with CSV_PATH.open(newline="", encoding="utf-8") as f:
            existing = {r.get("job_url"): r for r in csv.DictReader(f)}

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR), channel="chrome", headless=False,
            no_viewport=True, args=["--start-maximized"],
        )
        page = context.pages[0] if context.pages else context.new_page()
        rows = dict(existing)
        try:
            for index, url in enumerate(urls, 1):
                if url in rows and rows[url].get("job_description"):
                    continue
                print(f"[{index}/{len(urls)}] Reading {url}", flush=True)
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
                time.sleep(random.uniform(2, 4))
                body = page.locator("body").inner_text(timeout=15000)
                if any(token in body.lower() for token in ("captcha", "verify you are human", "unusual traffic", "access denied")):
                    print("Possible challenge/block page detected. Stopping without interaction.", flush=True)
                    break
                data = page.evaluate("""() => {
                  const text = (s) => document.querySelector(s)?.innerText?.trim() || '';
                  const sels = ['h1.styles_jd-header-title', 'h1.jd-header-title', 'h1'];
                  let title = '';
                  for (const s of sels) { title = text(s); if (title) break; }
                  const company = text('[class*=jd-header-comp-name]') || text('[class*=companyName]') || text('[class*=company-name]');
                  const description = text('[class*=styles_JDC__dang-inner-html]') || text('[class*=dang-inner-html]') || text('[class*=job-desc]');
                  const anchors = [...document.querySelectorAll('a[href]')].map(a => ({
                    label: (a.innerText || a.getAttribute('aria-label') || '').trim(), href: a.href
                  }));
                  const buttons = [...document.querySelectorAll('button,[role=button]')].map(a => ({
                    label: (a.innerText || a.getAttribute('aria-label') || '').trim(), href: a.getAttribute('formaction') || ''
                  }));
                  const summary = [...document.querySelectorAll('[class*=styles_jhc__]')].map(e=>e.innerText.trim()).filter(Boolean).join(' | ');
                  return {title, company, description, anchors, buttons, summary};
                }""")
                title = data["title"]
                company = data["company"]
                desc = data["description"] or body[:12000]
                actions = data["anchors"] + data["buttons"]
                candidates = [a for a in actions if re.search(r"apply|สมัคร", a.get("label", ""), re.I)]
                apply_url = next((a.get("href", "") for a in candidates if a.get("href")), "")
                site = urlsplit(apply_url).netloc if apply_url else ""
                if apply_url and site and "naukri.com" not in site:
                    if "greenhouse" in site:
                        kind = "Company ATS: Greenhouse"
                    elif "workday" in site:
                        kind = "Company ATS: Workday"
                    elif "lever" in site:
                        kind = "Company ATS: Lever"
                    elif "icims" in site:
                        kind = "Company ATS: iCIMS"
                    else:
                        kind = "External company site/ATS"
                elif candidates:
                    kind, site = "Naukri in-site apply (button/link observed)", "www.naukri.com"
                else:
                    kind, site = "Unclassified (no Apply link captured)", ""
                loc = ""
                experience = ""
                salary = ""
                summary = data["summary"]
                if summary:
                    bits = [b.strip() for b in summary.split("|") if b.strip()]
                    loc = " | ".join(b for b in bits if re.search(r"Pune|Remote|Mumbai|Bengaluru|Hyderabad|India", b, re.I))
                    experience = " | ".join(b for b in bits if re.search(r"year|yrs", b, re.I))
                    salary = " | ".join(b for b in bits if re.search(r"lacs?|lakhs?|salary|month", b, re.I))
                rows[url] = {
                    "title": title, "company": company, "job_url": url, "apply_type": kind,
                    "apply_website": site, "apply_url": apply_url, "location": loc,
                    "experience": experience, "salary": salary,
                    "job_description": re.sub(r"\n{3,}", "\n\n", desc).strip()[:20000],
                    "apply_evidence": "; ".join(a.get("label", "") for a in candidates),
                    "collected_at_utc": datetime.now(timezone.utc).isoformat(),
                }
                with CSV_PATH.open("w", newline="", encoding="utf-8-sig") as f:
                    writer = csv.DictWriter(f, fieldnames=fields)
                    writer.writeheader()
                    writer.writerows(rows.values())
        finally:
            context.close()
    print(f"Saved {len(rows)} job records to {CSV_PATH}")
    print("Read-only mode: no Apply buttons clicked and no forms submitted.")


if __name__ == "__main__":
    main()
