"""Apply to suitable Naukri jobs (recommendations, then keyword searches) until a target is confirmed.

Answers come from naukri/answer_agent.py: deterministic rules first, a Groq LLM only where rules
fail. A job is skipped (and logged) when a required question still has no truthful answer.
Company-site applications are filled step by step (resume PDF upload included); sites that need an
account/login are logged for manual follow-up. CAPTCHA/OTP/daily-limit blocks stop the run.

    python naukri/auto_apply.py --target 30                       # uses naukri/profile.json
    python naukri/auto_apply.py --target 5 --no-llm               # rules only
    python naukri/auto_apply.py --login                           # just open Chrome to log in
    python naukri/auto_apply.py --profile p.json --data-dir DIR --browser-profile DIR2

--target counts applications sent: every job where Apply was pressed and Naukri/the company got it
(confirmed or not), so Naukri's own "applied" count never ends up far above the target.
The Streamlit page pages/naukri.py builds the profile per user and runs this script.
"""

import argparse
import csv
import json
import random
import re
import signal
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

from answer_agent import Answerer, DEFAULT_MODEL, load_profile

HERE = Path(__file__).resolve().parent
RECOMMENDED_URL = "https://www.naukri.com/mnjuser/recommendedjobs"
LOGIN_URL = "https://www.naukri.com/nlogin/login"
LOGIN_WAIT_S = 600

# Set from the command line / profile in configure(); these are the defaults for a plain CLI run.
PROFILE_DIR = Path.home() / ".naukri-profile"  # Chrome user data (keeps the Naukri login)
JOBS_PATH = HERE / "jobs.csv"
LOG_PATH = HERE / "application_questions.jsonl"
RESUME_PATH = None
SEARCH_KEYWORDS: list[str] = []
SEARCH_PAGES = 5
MAX_EXPERIENCE_MIN = 3  # skip jobs whose minimum required experience is above this
TITLE_RE = EXCLUDE_TITLE_RE = None


def words_re(words) -> re.Pattern:
    """Whole-word match of any phrase in the list; 'sr' also matches 'sr.'. Matches nothing when empty."""
    words = [w.strip().lower() for w in words if w and w.strip()]
    if not words:
        return re.compile(r"(?!x)x")
    return re.compile(r"(?<![a-z0-9])(" + "|".join(re.escape(w).replace(r"\ ", r"[\s/-]*") for w in
                                                     sorted(words, key=len, reverse=True)) + r")(?![a-z0-9])", re.I)


def configure(profile: dict, data_dir: Path, browser_dir: Path) -> None:
    global PROFILE_DIR, JOBS_PATH, LOG_PATH, RESUME_PATH, SEARCH_KEYWORDS, SEARCH_PAGES, MAX_EXPERIENCE_MIN
    global TITLE_RE, EXCLUDE_TITLE_RE
    data_dir.mkdir(parents=True, exist_ok=True)
    PROFILE_DIR, JOBS_PATH, LOG_PATH = browser_dir, data_dir / "jobs.csv", data_dir / "application_questions.jsonl"
    RESUME_PATH = Path(profile["resume_path"])
    s = profile.get("search", {})
    SEARCH_KEYWORDS = [k.strip() for k in s.get("keywords", []) if k.strip()]
    SEARCH_PAGES = int(s.get("pages_per_keyword", 5))
    MAX_EXPERIENCE_MIN = int(s.get("max_experience_min", 3))
    TITLE_RE, EXCLUDE_TITLE_RE = words_re(s.get("title_include", [])), words_re(s.get("title_exclude", []))


ACTION_TIMEOUT_MS = 8000  # how long one click/fill may wait before giving up (Playwright default is 30s)
JOB_TIME_LIMIT_S = 180    # abandon a job that takes longer than this in total
UPLOAD_LABEL_RE = re.compile(r"\b(upload|attach)\w*\b.*\b(cv|resume|résumé)\b|\b(cv|resume|résumé)\b.*\b(upload|attach)\w*\b|^\W*(cv|resume|résumé)\W*\*?\W*$", re.I)

EXCLUDE_TEXT_RE = re.compile(r"\b(IFRS\s*9|credit risk model|SAP\s+ABAP|Salesforce\s+admin|Oracle\s+DBA|dental billing)\b", re.I)
SUCCESS_RE = re.compile(r"successfully applied|you have applied|applied to\s+[\"“]|application (?:has been |was )?(?:submitted|received)|thank you for (?:applying|your application)|we have received your application", re.I)
APPLY_BTN_RE = re.compile(r"^\s*(apply|apply now|apply for this (?:job|position|role)|apply online|i'?m interested|easy apply|start application)\s*$", re.I)
NEXT_BTN_RE = re.compile(r"^\s*(next|continue|save (?:and|&) continue|proceed|review)\s*$", re.I)
SUBMIT_BTN_RE = re.compile(r"^\s*(submit|submit application|apply|send application|finish|complete application)\s*$", re.I)


class StopRun(Exception):
    """Stops the whole run (Naukri CAPTCHA/OTP/daily limit, network lost)."""


class SkipJob(Exception):
    """Abandons only the current job (time limit, CAPTCHA/OTP on a company site)."""


STOP_REQUESTED = False  # set by SIGTERM (the page's Stop button); checked at safe points


def check_stop() -> None:
    if STOP_REQUESTED:
        raise StopRun("stopped by user")


def check_deadline(job: dict) -> None:
    check_stop()
    if time.monotonic() > job.get("deadline", float("inf")):
        raise SkipJob(f"job took longer than {JOB_TIME_LIMIT_S}s")


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def log_event(**data) -> None:
    data = {"time_utc": now(), **data}
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(data, ensure_ascii=False) + "\n")
    print(json.dumps(data, ensure_ascii=False)[:600], flush=True)


def clean(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


# ------------------------------------------------------------------ jobs.csv

# Every job the bot opens gets a row: applied, skipped (with why) or failed. `result` is the short status;
# `application_status` the detail. Details come from the Naukri job page (job_details below).
FIELDS = ["collected_at_utc", "result", "application_status", "title", "company", "company_rating", "experience",
          "salary", "location", "work_mode", "posted", "openings", "applicants", "key_skills", "role",
          "role_category", "department", "industry", "employment_type", "education", "emails", "job_url",
          "company_naukri_page", "company_website", "company_address", "apply_type", "apply_website", "apply_url",
          "employer_website", "apply_evidence", "about_company", "job_description"]

# Reads the Naukri job page. Class names carry build hashes (styles_jhc__exp__k_giM), so match by prefix.
JOB_DETAILS_JS = r"""() => {
  const q = s => document.querySelector(s), qa = s => [...document.querySelectorAll(s)];
  const txt = e => (e && (e.innerText || '').trim()) || '';
  const pair = t => { const m = t.match(/^([^:\n]+):\s*([\s\S]*)$/); return m ? [m[1].trim().toLowerCase(), m[2].replace(/\s+/g, ' ').trim()] : null; };
  const out = {};
  out.title = txt(q('[class*="jd-header-title"]')) || txt(q('h1'));
  const comp = q('[class*="jd-header-comp-name"]'), compLink = comp && comp.querySelector('a');
  const compLines = txt(comp).split('\n').map(s => s.trim()).filter(Boolean);
  out.company = txt(compLink).split('\n')[0].trim() || compLines[0] || '';
  out.company_naukri_page = compLink ? compLink.href.split('?')[0] : '';
  out.rating_text = compLines.slice(1).join(' ');
  out.experience = txt(q('[class*="jhc__exp"]:not([class*="exp-salary"])'));
  out.salary = txt(q('[class*="jhc__salary"]'));
  out.location = txt(q('[class*="jhc__location"]')).replace(/\s+/g, ' ');
  out.work_mode = txt(q('[class*="jhc__wfhmode"]'));
  for (const s of qa('[class*="jhc__stat"]')) { const p = pair(txt(s)); if (p) out[p[0]] = p[1]; }
  out.job_description = txt(q('[class*="JDC__dang-inner-html"]')) || txt(q('[class*="job-desc"]'));
  for (const d of qa('[class*="other-details"] [class*="details"]')) { const p = pair(txt(d)); if (p) out[p[0]] = p[1]; }
  const edu = qa('[class*="education"] [class*="details"]').map(txt).filter(Boolean);
  out.education = edu.length ? edu.join('; ') : txt(q('[class*="education"]')).replace(/^Education\s*/i, '').replace(/\n+/g, '; ');
  out.key_skills = qa('[class*="key-skill"] [class*="chip"]').map(txt).filter(Boolean).join(', ');
  out.about_company = txt(q('[class*="about-company"]')).replace(/^About company\s*/i, '');
  for (const d of qa('[class*="about-company"] [class*="detail"], [class*="comp-info-detail"]')) {
    const t = txt(d), a = d.querySelector('a[href^="http"]');
    if (/^Address:/i.test(t)) out.company_address = t.replace(/^Address:\s*/i, '');
    if (/^(Link|Website):/i.test(t)) out.company_website = a ? a.href : t.replace(/^(Link|Website):\s*/i, '');
  }
  out.links = qa('[class*="JDC__dang-inner-html"] a[href], [class*="about-company"] a[href]').map(a => a.href).filter(h => /^(https?|mailto):/i.test(h));
  return out;
}"""

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
URL_RE = re.compile(r"\b(?:https?://|www\.)[^\s<>()\"']+", re.I)


def job_details(page) -> dict:
    """Everything worth keeping from a Naukri job page; empty strings where the page does not say."""
    try:
        d = page.evaluate(JOB_DETAILS_JS)
    except Exception as e:
        log_event(event="job_details_error", job_url=page.url, error=str(e)[:200])
        return {}
    rating = d.get("rating_text", "")
    # Naukri renders "3.1" and "71 Reviews" side by side: "3.171 Reviews".
    m = re.match(r"(\d\.\d)\s*([\d.,]+k?)\s*Reviews?", rating, re.I)
    rating = f"{m.group(1)} ({m.group(2)} reviews)" if m else rating
    text = "\n".join([d.get("job_description", ""), d.get("about_company", "")])
    emails = []
    for e in EMAIL_RE.findall(text) + [h[7:].split("?")[0] for h in d.get("links", []) if h.lower().startswith("mailto:")]:
        e = e.strip(".").lower()
        if e not in emails and not e.endswith(("naukri.com", ".png", ".jpg")):
            emails.append(e)
    website = d.get("company_website", "")
    if not website:
        site = next((u for u in d.get("links", []) + URL_RE.findall(text)
                     if "naukri.com" not in u.lower() and not u.lower().startswith("mailto:")), "")
        website = site.rstrip(".,;)")
    return {
        "title": clean(d.get("title")), "company": clean(d.get("company")), "company_rating": clean(rating),
        "experience": clean(d.get("experience")), "salary": clean(d.get("salary")),
        "location": clean(d.get("location")), "work_mode": clean(d.get("work_mode")),
        "posted": clean(d.get("posted")), "openings": clean(d.get("openings")),
        "applicants": clean(d.get("applicants")), "key_skills": clean(d.get("key_skills")),
        "role": clean(d.get("role")), "role_category": clean(d.get("role category")),
        "department": clean(d.get("department")), "industry": clean(d.get("industry type")),
        "employment_type": clean(d.get("employment type")), "education": clean(d.get("education")),
        "emails": ", ".join(emails), "company_naukri_page": d.get("company_naukri_page", ""),
        "company_website": website, "company_address": clean(d.get("company_address")),
        "about_company": d.get("about_company", "")[:3000], "job_description": d.get("job_description", "")[:10000],
    }


def read_jobs() -> list[dict]:
    if not JOBS_PATH.exists():
        return []
    with JOBS_PATH.open(newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def record_job(rows: list[dict], row: dict) -> None:
    row = {"collected_at_utc": now(), **row}
    old = next((r for r in rows if r.get("job_url") == row["job_url"]), None)
    if old:
        old.update(row)
    else:
        rows.append({k: row.get(k, "") for k in FIELDS})
    with JOBS_PATH.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def note_failure(rows: list[dict], card: dict, status: str) -> None:
    """A job that broke mid-way; keeps details an earlier run saved for the same link."""
    try:
        record_job(rows, {"job_url": card["url"], "title": card.get("title", ""), "result": "Failed",
                          "application_status": status})
    except Exception:
        pass


# ------------------------------------------------------------------ job discovery

def candidate_cards(page) -> list[dict]:
    return page.evaluate("""() => [...document.querySelectorAll('a.jt-title-link, .srp-jobtuple-wrapper a.title, article.jobTuple a.title')].map(a => {
      let e = a;
      for (let i=0; i<8 && e; i++, e=e.parentElement) {
        const t=(e.innerText||'').trim();
        if (t.length > 80 && t.length < 5000) return {title:a.innerText.trim(),url:a.href,text:t};
      }
      return {title:a.innerText.trim(),url:a.href,text:a.innerText.trim()};
    })""")


def min_experience(text: str):
    m = re.search(r"\b(\d+)\s*[-–]\s*(\d+)\s*(?:years?|yrs?)", text, re.I)
    return int(m.group(1)) if m else None


def is_candidate(card: dict) -> bool:
    title = card.get("title", "")
    if not TITLE_RE.search(title) or EXCLUDE_TITLE_RE.search(title):
        return False
    text = card.get("text", "")
    if EXCLUDE_TEXT_RE.search(text):
        return False
    exp = min_experience(text)
    return exp is None or exp <= MAX_EXPERIENCE_MIN


def card_batches(page):
    """Yield lists of candidate cards: recommendations first, then keyword search result pages."""
    page.goto(RECOMMENDED_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(4000)
    cards = candidate_cards(page)
    tabs = page.locator("button.tab-list-item")
    for i in range(tabs.count()):
        try:
            tabs.nth(i).click(timeout=5000)
            page.wait_for_timeout(1200)
            cards.extend(candidate_cards(page))
        except Exception:
            pass
    yield "recommended", cards
    for kw in SEARCH_KEYWORDS:
        slug = re.sub(r"[^a-z0-9]+", "-", kw.lower()).strip("-")
        for n in range(1, SEARCH_PAGES + 1):
            url = f"https://www.naukri.com/{slug}-jobs{'-' + str(n) if n > 1 else ''}?k={quote(kw)}&experience=3&jobAge=15"
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(3000)
                found = candidate_cards(page)
            except Exception as e:
                log_event(event="search_page_error", url=url, error=str(e)[:200])
                found = []
            if not found:
                break
            yield f"search:{kw}:{n}", found


# ------------------------------------------------------------------ blocks

CAPTCHA_NOTICE_RE = re.compile(r"(this (site|form|page) is )?protected by (google )?re-?captcha|re-?captcha\W+(privacy|terms)|google re-?captcha", re.I)


def check_block(body: str, external: bool = False) -> None:
    """On Naukri a block stops the run; on a company site it only skips that job."""
    lower = CAPTCHA_NOTICE_RE.sub(" ", body.lower())  # "protected by reCAPTCHA" footers are not a challenge
    stop = SkipJob if external else StopRun
    where = "company site" if external else "Naukri"
    if re.search(r"captcha|verify you are human|unusual traffic|access denied|i'?m not a robot", lower):
        raise stop(f"CAPTCHA or access block on {where}")
    if "enter otp" in lower or "one-time password" in lower:
        raise stop(f"OTP required on {where}")
    if external:
        return
    m = re.search(r"daily (apply )?(limit|quota)|reached the (maximum|max) (number of )?appl", lower)
    if m:
        raise StopRun("Naukri daily apply limit reached: ..." + clean(body[max(0, m.start() - 120):m.end() + 120]) + "...")


# ------------------------------------------------------------------ Naukri chatbot questions

SKIP_RE = re.compile(r"^\s*(skip|skip this question|skip question)\s*$", re.I)
CHAT_SELS = (".chatbot_DrawerContentWrapper", ".chatbot_Drawer", "._chatBotContainer")


def chat_container(page):
    for sel in CHAT_SELS:
        box = page.locator(sel)
        for i in range(box.count()):
            try:
                if box.nth(i).is_visible():
                    return box.nth(i)
            except Exception:
                pass
    return None


def parse_question_text(text: str):
    """Last question in a chat/apply panel: lines before the final Save/Submit; options in between."""
    lines = [clean(x) for x in text.splitlines() if clean(x)]
    save_idx = max((i for i, x in enumerate(lines) if x.lower() in {"save", "submit", "continue", "next", "skip this question"}), default=None)
    if save_idx is None:
        return None, []
    before = lines[max(0, save_idx - 14):save_idx]
    for j in range(len(before) - 1, -1, -1):
        line = before[j]
        if "?" in line or line.endswith(":") or len(line) > 70 or re.match(r"(please|kindly|enter|mention|select|provide|what|which|how|are|do|have|is|can|will)\b", line, re.I):
            options = [x for x in before[j + 1:] if len(x) <= 100 and x.lower() not in {"read more", "learn more", "skip"}]
            return line, options
    return (before[-1], []) if before else (None, [])


def chat_state(page, scope):
    """Returns dict(question, options, kind, inputs) for the current chatbot step."""
    text = scope.inner_text(timeout=5000)
    question, text_options = parse_question_text(text)
    bot = scope.locator("li.botItem .botMsg, li.botItem")
    if bot.count():
        try:
            last = clean(bot.last.inner_text(timeout=2000))
            if last:
                question = last
        except Exception:
            pass
    radios = scope.locator('input[type="radio"]:not([disabled])')
    checks = scope.locator('input[type="checkbox"]:not([disabled])')
    chips = scope.locator('[class*="chatbot_Chip"], [class*="chipItem"], [class*="chatbot_chip"]')
    def labels(loc):
        out = []
        for i in range(loc.count()):
            el = loc.nth(i)
            try:
                lab = el.evaluate("e => (e.id && document.querySelector(`label[for='${CSS.escape(e.id)}']`)?.innerText) || e.closest('label')?.innerText || e.parentElement?.innerText || e.value || ''")
                out.append(clean(lab))
            except Exception:
                out.append("")
        return out
    if radios.count():
        return {"question": question, "options": labels(radios), "kind": "radio", "inputs": radios}
    if checks.count():
        return {"question": question, "options": labels(checks), "kind": "multi", "inputs": checks}
    if chips.count():
        return {"question": question, "options": [clean(chips.nth(i).inner_text()) for i in range(chips.count())], "kind": "chip", "inputs": chips}
    if text_options:
        return {"question": question, "options": text_options, "kind": "radio", "inputs": None}
    return {"question": question, "options": [], "kind": "text", "inputs": None}


def skip_control(scope):
    """A visible Skip / Skip this question button, chip or link in the question panel, or None."""
    loc = scope.get_by_text(SKIP_RE)
    for i in range(loc.count() - 1, -1, -1):  # the newest question is last
        try:
            if loc.nth(i).is_visible():
                return loc.nth(i)
        except Exception:
            continue
    return None


def click_text(scope, text: str) -> bool:
    for loc in (scope.locator("label").filter(has_text=re.compile(rf"^\s*{re.escape(text)}\s*$")),
                scope.get_by_text(text, exact=True)):
        for i in range(loc.count()):
            try:
                if loc.nth(i).is_visible():
                    loc.nth(i).click(timeout=5000)
                    return True
            except Exception:
                continue
    return False


def chat_send(page, scope) -> bool:
    for loc in (scope.locator(".sendMsg, [class*='sendMsg']"),
                scope.locator("button, div[role=button], [class*='send']").filter(has_text=re.compile(r"^\s*(save|submit|send|next)\s*$", re.I)),
                page.locator(".sendMsg")):
        for i in range(loc.count() - 1, -1, -1):
            try:
                if loc.nth(i).is_visible():
                    loc.nth(i).click(timeout=5000)
                    return True
            except Exception:
                continue
    return False


def answer_chatbot(page, answerer: Answerer, job: dict) -> str:
    """Answer the Naukri recruiter-question drawer. Returns 'done', 'unknown', or 'none' (no chatbot)."""
    seen = {}
    for _ in range(20):
        check_deadline(job)
        scope = chat_container(page)
        in_drawer = scope is not None
        if scope is None:
            body = page.locator("body").inner_text(timeout=8000)
            q, _opts = parse_question_text(body[-3000:])
            if not q or "?" not in q:
                return "done" if seen else "none"
            scope = page.locator("body")
        state = chat_state(page, scope)
        q = state["question"]
        if not q:
            return "done" if seen else "none"
        if re.match(r"(thank you|thanks)\b", q, re.I) and "?" not in q:
            page.wait_for_timeout(3000)  # closing message; Naukri submits the application on its own
            return "done"
        key = (q, tuple(state["options"]))
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 2:
            log_event(event="chatbot_stuck", job_title=job["title"], job_url=job["job_url"], question=q)
            return "unknown"
        skip_opt = next((o for o in state["options"] if SKIP_RE.match(o)), None)
        skip_btn = skip_control(scope) if in_drawer and not skip_opt else None
        if skip_opt or skip_btn:
            # Optional question (Naukri offers Skip): never ask the LLM. Use the answer bank / rules if they
            # know it, otherwise press Skip.
            real = [o for o in state["options"] if not SKIP_RE.match(o)]
            kind = state["kind"] if real else "text"  # only a Skip chip shown -> it is a typed question
            answer, source, note = answerer.answer(q, real, kind, job, use_llm=False)
            if answer in (None, "", []) and skip_btn is not None:
                log_event(event="application_question", job_title=job["title"], company=job["company"],
                          job_url=job["job_url"], question=q, options=state["options"], kind=state["kind"],
                          selected_answer="Skip", source="skip", note="optional question; pressed Skip (no LLM)")
                skip_btn.click(timeout=5000)
                page.wait_for_timeout(2500)
                body = page.locator("body").inner_text(timeout=8000)
                check_block(body)
                if SUCCESS_RE.search(body) or "myapply/saveApply" in page.url:
                    return "done"
                continue
            if answer in (None, "", []):
                answer, source, note = skip_opt, "skip", "optional question; pressed Skip (no LLM)"
            elif not real:
                state = {**state, "kind": "text", "options": [], "inputs": None}
        else:
            answer, source, note = answerer.answer(q, state["options"], state["kind"], job)
        log_event(event="application_question", job_title=job["title"], company=job["company"], job_url=job["job_url"],
                  question=q, options=state["options"], kind=state["kind"], selected_answer=answer or "",
                  source=source, note=note)
        if answer in (None, "", []):
            return "unknown"
        ok = False
        if state["kind"] == "text":
            field = None
            for sel in ('[contenteditable="true"]', "textarea", 'input[type="text"], input[type="number"], input:not([type])'):
                loc = scope.locator(sel)
                for i in range(loc.count() - 1, -1, -1):
                    try:
                        el = loc.nth(i)
                        if el.is_visible() and not el.is_disabled() and "search" not in (el.get_attribute("placeholder") or "").lower():
                            field = el
                            break
                    except Exception:
                        continue
                if field:
                    break
            if field is not None:
                text = str(answer)
                if (field.get_attribute("type") or "") == "number" or re.search(r"\b(years?|ctc|lakhs?|lpa|days|number)\b", q, re.I) and re.fullmatch(r"[\d.]+\s*(years?|lpa|days)?", text, re.I):
                    text = re.search(r"\d+(?:\.\d+)?", text).group(0) if re.search(r"\d", text) else text
                if field.get_attribute("contenteditable") == "true":
                    field.click()
                    page.keyboard.press("Control+A")
                    page.keyboard.type(text, delay=15)
                else:
                    field.fill(text)
                ok = True
        else:
            picks = answer if isinstance(answer, list) else [answer]
            inputs = state["inputs"]
            for pick in picks:
                done = False
                if inputs is not None and pick in state["options"]:
                    idx = state["options"].index(pick)
                    try:
                        inputs.nth(idx).check(force=True, timeout=4000) if state["kind"] in ("radio", "multi") else inputs.nth(idx).click(timeout=4000)
                        done = True
                    except Exception:
                        done = False
                ok = (click_text(scope, pick) if not done else True) or ok
        if not ok:
            log_event(event="chatbot_input_failed", job_title=job["title"], job_url=job["job_url"], question=q, answer=str(answer))
            return "unknown"
        page.wait_for_timeout(600)
        chat_send(page, scope)  # chips usually submit on click; Save is harmless if absent
        page.wait_for_timeout(2500)
        body = page.locator("body").inner_text(timeout=8000)
        check_block(body)
        if SUCCESS_RE.search(body) or "myapply/saveApply" in page.url:
            return "done"
    return "unknown"


# ------------------------------------------------------------------ company-site forms

FIELD_INFO_JS = """e => {
  const clean = s => (s||'').replace(/\\s+/g,' ').trim();
  let t = '';
  if (e.id) { const l = document.querySelector(`label[for="${CSS.escape(e.id)}"]`); if (l) t = l.innerText; }
  if (!t && e.getAttribute('aria-labelledby')) t = e.getAttribute('aria-labelledby').split(/\\s+/).map(id => document.getElementById(id)?.innerText || '').join(' ');
  if (!t) t = e.getAttribute('aria-label') || '';
  if (!t) { const l = e.closest('label'); if (l) t = l.innerText; }
  if (!t) { let p = e.parentElement; for (let i=0; i<4 && p; i++, p=p.parentElement) { const s = clean(p.innerText); if (s && s.length < 250) { t = s; break; } } }
  t = clean(t);
  const required = e.required || e.getAttribute('aria-required') === 'true' || /\\*\\s*$/.test(t) || /\\*/.test(t.slice(-3));
  const opts = e.tagName === 'SELECT' ? [...e.options].map(o => clean(o.text)).filter(x => x && !/^(select|choose|--|please select)/i.test(x)) : [];
  return {label: clean([t, t ? '' : e.placeholder, t ? '' : e.name].filter(Boolean).join(' ')), required, tag: e.tagName.toLowerCase(),
          type: (e.type || '').toLowerCase(), name: e.name || '', value: e.value || '', options: opts,
          accept: e.accept || '', placeholder: e.placeholder || ''};
}"""

GROUP_INFO_JS = """name => {
  const clean = s => (s||'').replace(/\\s+/g,' ').trim();
  const els = [...document.querySelectorAll(`input[name="${CSS.escape(name)}"]`)];
  const labelOf = r => clean((r.id && document.querySelector(`label[for="${CSS.escape(r.id)}"]`)?.innerText) || r.closest('label')?.innerText || r.parentElement?.innerText || r.value);
  const opts = els.map(labelOf);
  let a = els[0].parentElement;
  while (a && !els.every(r => a.contains(r))) a = a.parentElement;
  let q = '';
  for (let i=0; i<5 && a; i++, a=a.parentElement) {
    const lg = a.querySelector('legend, [class*=label], [class*=question]');
    const lines = clean(a.innerText).length ? a.innerText.split('\\n').map(clean).filter(x => x && !opts.includes(x)) : [];
    if (lg && clean(lg.innerText) && !opts.includes(clean(lg.innerText))) { q = clean(lg.innerText); break; }
    if (lines.length) { q = lines.join(' ').slice(0, 300); break; }
  }
  return {question: q, options: opts, required: els.some(r => r.required) || /\\*/.test(q), checked: els.some(r => r.checked)};
}"""


def best_frame(page):
    best, best_n = page.main_frame, -1
    for fr in page.frames:
        try:
            n = fr.locator("input:not([type=hidden]), textarea, select").count()
        except Exception:
            continue
        if n > best_n:
            best, best_n = fr, n
    return best, best_n


def visible_button(scope, pattern):
    loc = scope.locator("button, a, input[type=submit], input[type=button], [role=button]")
    for i in range(loc.count()):
        el = loc.nth(i)
        try:
            if not el.is_visible():
                continue
            text = clean(el.inner_text(timeout=1000) or el.get_attribute("value") or el.get_attribute("aria-label"))
            if pattern.match(text):
                return el
        except Exception:
            continue
    return None


def upload_resume_widget(frame, f, job: dict, label: str) -> bool:
    """A CV/resume field that is not a plain <input type=file> (a styled drop zone or button).
    Tries a file input anywhere on the page, then a click that opens the file chooser. Never types text."""
    page = frame.page
    for fr in [frame] + [x for x in page.frames if x is not frame]:
        try:
            inputs = fr.locator('input[type="file"]')
            for j in range(inputs.count()):
                inputs.nth(j).set_input_files(str(RESUME_PATH))
                log_event(event="resume_uploaded", job_title=job["title"], field=label, via="hidden file input")
                return True
        except Exception:
            continue
    try:
        with page.expect_file_chooser(timeout=ACTION_TIMEOUT_MS) as fc:
            f.click(timeout=ACTION_TIMEOUT_MS)
        fc.value.set_files(str(RESUME_PATH))
        log_event(event="resume_uploaded", job_title=job["title"], field=label, via="file chooser")
        return True
    except Exception as e:
        log_event(event="resume_upload_failed", job_title=job["title"], field=label, error=f"{type(e).__name__}: {e}"[:200])
        return False


def fill_form(frame, answerer: Answerer, job: dict) -> list[str]:
    """Fill every visible field in the frame. Returns labels of required fields left unanswered."""
    unknown, groups_done = [], set()
    resume_done = False
    fields = frame.locator("input:not([type=hidden]):not([type=submit]):not([type=button]), textarea, select")
    for i in range(fields.count()):
        check_deadline(job)
        f = fields.nth(i)
        label = f"field #{i}"
        try:
            info = f.evaluate(FIELD_INFO_JS)
            typ, label = info["type"], info["label"]
            if typ == "file":
                if re.search(r"cover", label, re.I) and not info["required"]:
                    continue
                print(f"    [field {i}] {label[:60]!r} -> uploading resume", flush=True)
                f.set_input_files(str(RESUME_PATH))
                resume_done = True
                log_event(event="resume_uploaded", job_title=job["title"], field=label)
                continue
            if not f.is_visible() or f.is_disabled():
                continue
            print(f"    [field {i}] {label[:60]!r} ({info['tag']}/{typ or 'text'})", flush=True)
            if UPLOAD_LABEL_RE.search(label) and typ not in ("radio", "checkbox"):
                if not resume_done:
                    resume_done = upload_resume_widget(frame, f, job, label)
                if not resume_done and info["required"]:
                    unknown.append(f"{label} (resume upload widget not handled)")
                continue  # never type text (a URL, a filename) into an upload field
            if typ in ("radio", "checkbox"):
                name = info["name"] or f"__{i}"
                if name in groups_done:
                    continue
                groups_done.add(name)
                g = frame.evaluate(GROUP_INFO_JS, name) if info["name"] else {"question": label, "options": [label], "required": info["required"], "checked": False}
                if g["checked"]:
                    continue
                if typ == "checkbox" and len(g["options"]) == 1:
                    if re.search(r"\b(agree|consent|accept|acknowledge|terms|privacy|confirm|certify)\b", g["options"][0] + " " + g["question"], re.I):
                        f.check(force=True)
                        continue
                    if not g["required"]:
                        continue
                kind = "multi" if typ == "checkbox" else "radio"
                ans, source, note = answerer.answer(g["question"], g["options"], kind, job)
                log_event(event="form_question", job_title=job["title"], question=g["question"], options=g["options"],
                          selected_answer=ans or "", source=source, note=note)
                if not ans:
                    if g["required"]:
                        unknown.append(g["question"] or name)
                    continue
                group = frame.locator(f'input[name="{name}"]') if info["name"] else f
                for pick in (ans if isinstance(ans, list) else [ans]):
                    if pick in g["options"]:
                        group.nth(g["options"].index(pick)).check(force=True)
                continue
            if info["value"] and typ not in ("number",):
                continue  # pre-filled (e.g. from a parsed resume); keep it
            kind = "select" if info["tag"] == "select" else ("textarea" if info["tag"] == "textarea" else (typ or "text"))
            if kind == "date":
                if re.search(r"join|start|available", label, re.I):
                    f.fill("2026-12-02")
                elif info["required"]:
                    unknown.append(label)
                continue
            ans, source, note = answerer.answer(label, info["options"], kind, job)
            if source != "rule" or info["required"]:
                log_event(event="form_question", job_title=job["title"], question=label, options=info["options"][:30],
                          selected_answer=ans or "", source=source, note=note)
            if not ans:
                if info["required"]:
                    unknown.append(label)
                continue
            if kind == "select":
                f.select_option(label=ans)
            else:
                text = str(ans)
                if typ in ("number", "tel"):
                    m = re.search(r"\d[\d.]*", text.replace("+91", "").replace(" ", "")) if typ == "tel" else re.search(r"\d+(?:\.\d+)?", text)
                    text = m.group(0) if m else text
                f.fill(text)
        except (SkipJob, StopRun):
            raise
        except Exception as e:
            log_event(event="field_error", job_title=job["title"], field=label, error=f"{type(e).__name__}: {e}"[:200])
            try:
                info = f.evaluate(FIELD_INFO_JS, timeout=2000)
                if info["required"] and f.is_visible():
                    unknown.append(f"{info['label']} (error: {type(e).__name__})")
            except Exception:
                pass
    return unknown


def apply_external(page, answerer: Answerer, job: dict) -> tuple[str, str]:
    """Drive a company application page. Returns (status, evidence)."""
    submitted = False
    for step in range(8):
        check_deadline(job)
        page.wait_for_timeout(2500)
        body = page.locator("body").inner_text(timeout=10000)
        check_block(body, external=True)
        print(f"  [company step {step + 1}] {page.url[:100]}", flush=True)
        if submitted and SUCCESS_RE.search(body):
            return "confirmed", "Company form submitted; confirmation text observed"
        frame, n_fields = best_frame(page)
        if frame.locator('input[type="password"]').count() and any(
                frame.locator('input[type="password"]').nth(i).is_visible() for i in range(frame.locator('input[type="password"]').count())):
            return "needs_account", "Company site requires login/registration"
        real_fields = frame.locator("input:not([type=hidden]):not([type=submit]):not([type=button]):not([type=search]), textarea, select")
        visible_n = sum(1 for i in range(min(real_fields.count(), 60)) if real_fields.nth(i).is_visible())
        if visible_n < 2:
            btn = visible_button(frame, APPLY_BTN_RE) or visible_button(page.main_frame, APPLY_BTN_RE)
            if btn is None:
                return ("unconfirmed" if submitted else "no_form"), "No application form or apply button found"
            before = len(page.context.pages)
            btn.click(timeout=8000)
            page.wait_for_timeout(2500)
            if len(page.context.pages) > before:
                page = page.context.pages[-1]
                page.wait_for_load_state("domcontentloaded", timeout=15000)
            continue
        unknown = fill_form(frame, answerer, job)
        if unknown:
            log_event(event="unknown_required_fields", job_title=job["title"], job_url=job["job_url"],
                      fields=unknown, page_url=page.url)
            return "unknown", "Unanswered required fields: " + "; ".join(unknown)[:300]
        nxt = visible_button(frame, NEXT_BTN_RE)
        sub = visible_button(frame, SUBMIT_BTN_RE) or frame.locator("button[type=submit], input[type=submit]").first
        target = nxt or sub
        try:
            if target is None or not target.is_visible():
                return "unconfirmed", "Form filled but no submit/next button found"
        except Exception:
            return "unconfirmed", "Form filled but no submit/next button found"
        target.click(timeout=8000)
        submitted = submitted or target is sub
        page.wait_for_timeout(3500)
        body = page.locator("body").inner_text(timeout=10000)
        if SUCCESS_RE.search(body):
            return "confirmed", "Company form submitted; confirmation text observed"
        invalid = frame.locator('[aria-invalid="true"], .error:visible, .invalid-feedback:visible')
        if submitted and invalid.count():
            return "unconfirmed", f"Form submitted but {invalid.count()} validation error(s) shown"
    return ("unconfirmed" if submitted else "unknown"), "Form flow did not reach a confirmation"


# ------------------------------------------------------------------ one job

def apply_one(page, context, answerer: Answerer, card: dict, rows: list[dict]) -> str:
    """Returns one of: confirmed, skipped, unknown, unconfirmed, needs_account, failed."""
    job = {"title": card["title"], "company": "", "job_url": card["url"],
           "deadline": time.monotonic() + JOB_TIME_LIMIT_S}
    page.goto(job["job_url"], wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(2000)
    body = page.locator("body").inner_text(timeout=10000)
    check_block(body)
    details = job_details(page)
    job["company"] = details.get("company", "")
    job["title"] = details.get("title") or job["title"]
    base = {**details, "title": job["title"], "company": job["company"], "job_url": job["job_url"]}

    def note(result: str, status: str, **extra) -> None:
        record_job(rows, {**base, "result": result, "application_status": status, **extra})

    exp = min_experience(details.get("experience") or body[:4000])
    if exp is not None and exp > MAX_EXPERIENCE_MIN:
        log_event(event="skipped_experience_mismatch", job_title=job["title"], company=job["company"], job_url=job["job_url"], min_years=exp)
        note("Skipped", f"Skipped: needs {exp}+ years (your limit is {MAX_EXPERIENCE_MIN})")
        return "skipped"
    if page.locator("#already-applied, [class*=already-applied]").count() or re.search(r"(?m)^\s*Applied\s*$", body[:6000]):
        log_event(event="already_applied", job_title=job["title"], company=job["company"], job_url=job["job_url"])
        note("Already applied", "Already applied earlier (Naukri shows Applied)")
        return "skipped"

    btn, external = None, False
    for sel in ("#apply-button", "button.company-site-button", "#company-site-button"):
        loc = page.locator(sel)
        for j in range(loc.count()):
            if loc.nth(j).is_visible():
                btn, external = loc.nth(j), "company" in sel
                break
        if btn:
            break
    if btn is None:
        btn = visible_button(page.main_frame, re.compile(r"^\s*(apply|apply on company site)\s*$", re.I))
        external = btn is not None and "company" in clean(btn.inner_text()).lower()
    if btn is None:
        log_event(event="no_apply_button", job_title=job["title"], company=job["company"], job_url=job["job_url"])
        note("Skipped", "Skipped: no apply button on the job page")
        return "skipped"

    before_pages = set(context.pages)
    btn.click(timeout=8000)
    page.wait_for_timeout(3500)
    new_pages = [x for x in context.pages if x not in before_pages]
    target = new_pages[-1] if new_pages else page
    if new_pages:
        target.wait_for_load_state("domcontentloaded", timeout=20000)

    # ---- company site
    if "naukri.com" not in urlsplit(target.url).netloc or (external and new_pages):
        card["sent"] = True  # Naukri records "Apply on company site" clicks as applications
        status, evidence = apply_external(target, answerer, job)
        site = urlsplit(target.url).netloc
        labels = {"confirmed": "Applied on company site; confirmation observed",
                  "unconfirmed": "Company-site submission attempted; confirmation unverified",
                  "needs_account": "Company site needs account/login; apply manually",
                  "unknown": "Skipped: unanswered required questions", "no_form": "Company site: no form found"}
        log_event(event=f"external_{status}", job_title=job["title"], company=job["company"], job_url=job["job_url"],
                  employer_url=target.url, evidence=evidence)
        results = {"confirmed": "Applied", "unconfirmed": "Applied (unconfirmed)", "needs_account": "Apply manually",
                   "unknown": "Skipped", "no_form": "Failed"}
        note(results.get(status, "Failed"), labels.get(status, f"Company site: {status}"), apply_type="Company site",
             apply_url=target.url, apply_website=site, apply_evidence=evidence, employer_website=target.url)
        return status if status in ("confirmed", "unconfirmed", "needs_account", "unknown") else "failed"

    # ---- Naukri in-site apply (possibly with recruiter questions)
    body_after = target.locator("body").inner_text(timeout=10000)
    check_block(body_after)
    if not (SUCCESS_RE.search(body_after) or "myapply/saveApply" in target.url):
        result = answer_chatbot(target, answerer, job)
        if result == "unknown":
            log_event(event="application_skipped_unknown_answers", job_title=job["title"], company=job["company"], job_url=job["job_url"])
            note("Skipped", "Skipped: unanswered recruiter questions (answer them on the page, then run again)",
                 apply_type="Naukri in-site apply", apply_website="www.naukri.com")
            return "unknown"
        body_after = target.locator("body").inner_text(timeout=10000)
    card["sent"] = True  # Apply pressed and every recruiter question answered
    confirmed = bool(SUCCESS_RE.search(body_after) or "myapply/saveApply" in target.url)
    if not confirmed:
        target.goto(job["job_url"], wait_until="domcontentloaded", timeout=30000)
        target.wait_for_timeout(1500)
        verify = target.locator("body").inner_text(timeout=8000)
        confirmed = bool(target.locator("#already-applied, [class*=already-applied]").count() or re.search(r"(?m)^\s*Applied\s*$", verify[:6000]))
    if confirmed:
        log_event(event="application_confirmed", job_title=job["title"], company=job["company"], job_url=job["job_url"])
        note("Applied", "Applied on Naukri; confirmed", apply_type="Naukri in-site apply",
             apply_website="www.naukri.com", apply_evidence="Naukri confirmation / Applied state observed")
        return "confirmed"
    log_event(event="apply_not_confirmed", job_title=job["title"], company=job["company"], job_url=job["job_url"],
              body_tail=body_after[-500:])
    note("Failed", "Failed: Apply was pressed but Naukri showed no confirmation", apply_type="Naukri in-site apply",
         apply_website="www.naukri.com")
    return "failed"


# ------------------------------------------------------------------ main

def logged_in(page) -> bool:
    url = page.url
    if "nlogin" in url or "/login" in url:
        return False
    pw = page.locator('input[type="password"]')
    return not any(pw.nth(i).is_visible() for i in range(min(pw.count(), 3)))


def wait_for_login(page) -> None:
    """Open the recommended-jobs page; if Naukri asks to log in, wait for the user to do it in this window."""
    page.goto(RECOMMENDED_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(3000)
    if logged_in(page):
        return
    log_event(event="waiting_for_login", message="Log in to Naukri in the Chrome window that opened.")
    print("\n>>> Log in to Naukri in the Chrome window. Waiting up to 10 minutes...\n", flush=True)
    end = time.monotonic() + LOGIN_WAIT_S
    while time.monotonic() < end:
        page.wait_for_timeout(3000)
        check_stop()
        try:
            if "nlogin" not in page.url and "/login" not in page.url:
                page.wait_for_timeout(2000)
                page.goto(RECOMMENDED_URL, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(2500)
                if logged_in(page):
                    log_event(event="logged_in")
                    return
        except Exception:
            pass
    raise StopRun("not logged in to Naukri (waited 10 minutes)")


def _sigterm(*_):
    """Raising here could break Playwright mid-call (then closing Chrome hangs), so only set a flag;
    the run stops at the next check_stop() and closes Chrome normally."""
    global STOP_REQUESTED
    STOP_REQUESTED = True


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", type=int, default=30, help="applications to send (confirmed or not)")
    ap.add_argument("--max-attempts", type=int, default=400)
    ap.add_argument("--no-llm", action="store_true", help="rules only, no Groq fallback")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--profile", default=str(HERE / "profile.json"), help="candidate profile JSON")
    ap.add_argument("--data-dir", default=str(HERE), help="where jobs.csv, the log and the LLM cache go")
    ap.add_argument("--browser-profile", default=str(Path.home() / ".naukri-profile"),
                    help="Chrome user-data folder (keeps the Naukri login)")
    ap.add_argument("--login", action="store_true", help="only open Chrome to log in; close the window when done")
    args = ap.parse_args()
    signal.signal(signal.SIGTERM, _sigterm)

    profile_path = Path(args.profile)
    if not profile_path.exists():
        raise SystemExit(f"No profile at {profile_path}. Copy naukri/profile.example.json there and fill it in.")
    profile = load_profile(profile_path)
    data_dir = Path(args.data_dir)
    configure(profile, data_dir, Path(args.browser_profile))
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    if not args.login and not RESUME_PATH.exists():
        raise SystemExit(f"Resume not found: {RESUME_PATH}")

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(user_data_dir=str(PROFILE_DIR), channel="chrome",
                                                       headless=False, no_viewport=True, args=["--start-maximized"])
        context.set_default_timeout(ACTION_TIMEOUT_MS)  # clicks/fills fail fast instead of waiting 30s each
        if args.login:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
            log_event(event="login_window_open", message="Log in, then close the Chrome window.")
            try:
                while context.pages and not STOP_REQUESTED:
                    context.pages[0].wait_for_timeout(1500)
            except (KeyboardInterrupt, Exception):
                pass
            finally:
                try:
                    context.close()
                except Exception:
                    pass
            log_event(event="login_window_closed")
            return

        answerer = Answerer(profile, data_dir / "llm_answer_cache.json", use_llm=not args.no_llm, model=args.model,
                            log=lambda m: log_event(event="answerer", message=m))
        rows = read_jobs()
        done_urls = {r.get("job_url") for r in rows if re.search(r"applied|submitted|attempted|account", r.get("application_status", ""), re.I)}
        seen = set(done_urls)
        counts = {"sent": 0, "confirmed": 0, "skipped": 0, "unknown": 0, "unconfirmed": 0, "needs_account": 0,
                  "failed": 0, "abandoned": 0, "error": 0}
        attempts = net_errors = 0
        stop_reason = ""
        page = context.pages[0] if context.pages else context.new_page()
        listing = context.new_page()  # browses result pages; `page` opens individual jobs
        log_event(event="run_started", target=args.target, use_llm=not args.no_llm)
        try:
            wait_for_login(listing)
            for source, cards in card_batches(listing):
                fresh = []
                for c in cards:
                    c["url"] = c.get("url", "").split("?", 1)[0]
                    if c["url"] and c["url"] not in seen and is_candidate(c):
                        seen.add(c["url"])
                        fresh.append(c)
                log_event(event="batch_loaded", source=source, links=len(cards), new_candidates=len(fresh))
                check_stop()
                for card in fresh:
                    check_stop()
                    if counts["sent"] >= args.target or attempts >= args.max_attempts:
                        raise StopRun("target or attempt limit reached")
                    attempts += 1
                    print(f"\n[{attempts}] {card['title']}", flush=True)
                    keep_pages = set(context.pages)
                    try:
                        result = apply_one(page, context, answerer, card, rows)
                        counts[result] = counts.get(result, 0) + 1
                        net_errors = 0
                    except StopRun:
                        raise
                    except SkipJob as e:
                        counts["abandoned"] += 1
                        log_event(event="job_abandoned", job_title=card["title"], job_url=card["url"], reason=str(e))
                        note_failure(rows, card, f"Failed: gave up, {e}")
                    except PlaywrightTimeoutError as e:
                        counts["error"] += 1
                        log_event(event="timeout", job_url=card["url"], error=str(e)[:300])
                        note_failure(rows, card, "Failed: page timed out")
                    except Exception as e:
                        counts["error"] += 1
                        log_event(event="error", job_url=card["url"], error=f"{type(e).__name__}: {e}"[:500])
                        note_failure(rows, card, f"Failed: {type(e).__name__}")
                        if "ERR_INTERNET_DISCONNECTED" in str(e) or "ERR_NAME_NOT_RESOLVED" in str(e):
                            net_errors += 1
                            if net_errors >= 3:
                                raise StopRun("network lost")
                    finally:
                        counts["sent"] += bool(card.get("sent"))
                        for extra in list(context.pages):
                            if extra not in keep_pages:
                                try:
                                    extra.close()
                                except Exception:
                                    pass
                    print(f"Progress: {counts['sent']}/{args.target} sent ({counts['confirmed']} confirmed) | {counts}",
                          flush=True)
                    log_event(event="progress", target=args.target, attempts=attempts, **counts)
                    check_stop()
                    page.wait_for_timeout(random.randint(2000, 5000))
            stop_reason = "ran out of job listings"
        except StopRun as e:
            stop_reason = str(e)
            if stop_reason not in ("target or attempt limit reached", "stopped by user"):
                log_event(event="blocked", reason=stop_reason)
        except KeyboardInterrupt:
            stop_reason = "stopped by user"
        finally:
            log_event(event="run_finished", stop_reason=stop_reason, target=args.target, attempts=attempts, **counts)
            try:
                context.close()
            except Exception:
                pass


if __name__ == "__main__":
    main()
