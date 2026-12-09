"""Answer application questions: deterministic rules first, Groq LLM only where rules fail.

Everything about the candidate comes from a profile (see profile.example.json): personal facts, the answer
bank (notice period, CTC, skill years...), saved answers to specific questions, and the resume PDF.

answer(question, options, kind, job) -> (answer | None, source, note)
  answer  : str, or list[str] for multi-select, or None when nothing truthful is known
  source  : "rule", "saved", "llm", "skip" or "none"
"""

import json
import os
import re
import subprocess
import time
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_MODEL = "openai/gpt-oss-120b"
FACT_KEYS = ["first name", "last name", "full name", "email", "phone", "city", "state", "country", "current title",
             "current employer", "linkedin", "portfolio", "github", "degree", "college", "graduation year"]


def load_profile(path) -> dict:
    """Read a profile JSON. resume_path is resolved relative to the profile file."""
    path = Path(path).resolve()
    profile = json.loads(path.read_text(encoding="utf-8"))
    resume = Path(profile.get("resume_path") or "resume.pdf").expanduser()
    profile["resume_path"] = str(resume if resume.is_absolute() else (path.parent / resume).resolve())
    profile.setdefault("facts", {})
    profile.setdefault("answers", {})
    profile["answers"].setdefault("skill_years", {})
    profile.setdefault("custom_answers", [])
    profile.setdefault("past_employers", [])
    profile.setdefault("search", {})
    return profile


def _clean(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def _num(s):
    m = re.search(r"\d+(?:\.\d+)?", str(s))
    return float(m.group(0)) if m else None


def resume_text(path) -> str:
    try:
        text = subprocess.run(["pdftotext", "-layout", str(path), "-"], capture_output=True,
                              text=True, timeout=30).stdout
        if text.strip():
            return text
    except Exception:
        pass
    try:  # no poppler (e.g. Windows): pure-Python fallback
        from pypdf import PdfReader
        return "\n".join(p.extract_text() or "" for p in PdfReader(str(path)).pages)
    except Exception:
        return ""


def groq_key() -> str:
    key = os.environ.get("GROQ_API_KEY", "")
    if not key:
        try:
            from dotenv import dotenv_values
            key = dotenv_values(ROOT / ".env").get("GROQ_API_KEY") or ""
        except Exception:
            pass
    return key


def groq_json(prompt: str, key: str, model: str = DEFAULT_MODEL, log=print, effort: str = "medium"):
    """One JSON-mode chat call to Groq with retries. Returns the parsed dict, or None."""
    body = {"model": model, "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"}, "temperature": 0.1, "reasoning_effort": effort}
    headers = {"Authorization": f"Bearer {key}"}
    for attempt in range(4):
        try:
            resp = requests.post(GROQ_URL, json=body, headers=headers, timeout=90)
        except requests.RequestException as e:
            log(f"Groq request error: {e}")
            time.sleep(2 ** attempt)
            continue
        if resp.status_code == 429:
            time.sleep(min(float(resp.headers.get("retry-after", 2 ** attempt)), 30))
            continue
        if resp.status_code == 400 and "reasoning" in resp.text.lower() and "reasoning_effort" in body:
            body.pop("reasoning_effort")
            continue
        if not resp.ok:
            log(f"Groq failed ({resp.status_code}): {resp.text[:200]}")
            return None
        try:
            data = json.loads(resp.json()["choices"][0]["message"]["content"])
        except Exception as e:
            log(f"Groq returned invalid JSON: {e}")
            return None
        return data if isinstance(data, dict) else None
    return None


def draft_profile(resume: str, key: str, model: str = DEFAULT_MODEL, log=print) -> dict:
    """First draft of a profile from resume text: facts, total experience, skill years, search keywords.
    Salary, notice period and similar are not on a resume, so they are left for the user."""
    prompt = f"""Extract a job-application profile from this resume. Only use what the resume says.

RESUME:
{resume[:12000]}

Return JSON only, with these keys (use "" or null when the resume does not say):
{{"facts": {{{", ".join(f'"{k}": ""' for k in FACT_KEYS)}}},
 "past_employers": ["every employer named in the resume"],
 "total_experience_years": <number, from the work history dates>,
 "skill_years": {{"<skill, lower case>": <years used, estimated from the role dates; 0 if only listed>}},
 "summary": "<2 sentences, first person, for a 'summary / about you' field>",
 "search_keywords": ["6-10 Naukri job-search phrases that fit this person, e.g. 'machine learning engineer'"],
 "title_include": ["8-15 short words/phrases that a suitable job title contains, lower case"]}}
Give 25-60 skills in skill_years, including common synonyms (e.g. both "llm" and "large language models")."""
    return groq_json(prompt, key, model, log, effort="medium") or {}


# ------------------------------------------------------------------ option matching

def _range_of(option: str):
    """Parse '3-4 years', '<3 years', '>6 years', '5+ years', 'No experience', 'Less than 1 year'."""
    o = option.lower()
    if re.search(r"\b(no|none|zero|fresher|nil)\b", o) and not re.search(r"\d", o):
        return (0, 0)
    nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", o)]
    if not nums:
        return None
    if "month" in o and "year" not in o:
        nums = [n / 12 for n in nums]
    if len(nums) >= 2:
        return (nums[0], nums[1])
    n = nums[0]
    if re.search(r"<|less than|below|under|upto|up to", o):
        return (0, n - 1e-9)
    if re.search(r">|\+|more than|above|over|or more", o):
        return (n + (1e-9 if ">" in o or "more than" in o or "above" in o else 0), 99)
    return (n, n)


def match_option(answer, options: list[str]):
    """Map an answer onto one of the given options. Returns (option, exact: bool) or (None, False)."""
    if answer is None or not options:
        return None, False
    a = _clean(answer).lower()
    for o in options:
        if _clean(o).lower() == a:
            return o, True
    yes_no = {"yes": ("yes", "true", "i agree", "agree"), "no": ("no", "false", "na", "not applicable")}
    for key, words in yes_no.items():
        if a == key or a.startswith(key + " ") or a.startswith(key + ","):
            for o in options:
                if _clean(o).lower() in words or _clean(o).lower().startswith(key + " ") or _clean(o).lower().startswith(key + ","):
                    return o, True
    value = _num(a)
    if value is not None and ("month" in a and "year" not in a):
        value /= 12
    if value is not None:
        ranged = [(o, _range_of(o)) for o in options]
        ranged = [(o, r) for o, r in ranged if r]
        hits = [o for o, r in ranged if r[0] <= value <= r[1]]
        if hits:
            return min(hits, key=lambda o: (_range_of(o)[1] - _range_of(o)[0])), True
        if ranged:  # forced choice with no truthful option: nearest range within 1 unit, flagged as inexact
            dist = lambda x: min(abs(value - x[1][0]), abs(value - x[1][1]))
            nearest = min(ranged, key=dist)
            if dist(nearest) <= 1:
                return nearest[0], False
            return None, False
    for o in options:
        ol = _clean(o).lower()
        if ol and (ol in a or a in ol) and len(min(ol, a, key=len)) >= 3:
            return o, True
    return None, False


# ------------------------------------------------------------------ the answerer

class Answerer:
    def __init__(self, profile: dict, cache_path, use_llm: bool = True, model: str = DEFAULT_MODEL, log=print):
        self.facts = profile.get("facts", {})
        self.bank = profile.get("answers", {})
        self.skill_years = {k.lower(): v for k, v in self.bank.get("skill_years", {}).items()
                            if not k.startswith("_") and isinstance(v, (int, float))}
        self.custom = [(_clean(c.get("question")).lower(), c.get("answer")) for c in profile.get("custom_answers", [])
                       if _clean(c.get("question")) and _clean(c.get("answer"))]
        self.past_employers = [e.lower() for e in profile.get("past_employers", []) if e]
        self.resume = resume_text(profile["resume_path"])
        self.key = groq_key() if use_llm else ""
        self.model = model
        self.log = log
        self.cache_path = Path(cache_path)
        self.cache = json.loads(self.cache_path.read_text(encoding="utf-8")) if self.cache_path.exists() else {}
        if use_llm and not self.key:
            log("GROQ_API_KEY not found in env or .env; running rules-only.")

    # ---------------- rules
    def skill_years_for(self, q: str):
        hits = []
        for skill, years in self.skill_years.items():
            if re.search(rf"(?<![a-z0-9]){re.escape(skill)}(?:s|es)?(?![a-z0-9])", q):
                hits.append(years)
        return min(hits) if hits else None  # several skills in one question: the conservative figure

    def rule_answer(self, question: str, options: list[str], kind: str):
        q = _clean(question).lower()
        b, r = self.bank, self.facts
        if not q:
            return None
        for saved_q, saved_a in self.custom:  # the user's own answers to questions seen before
            if q == saved_q or (len(saved_q) >= 8 and saved_q in q):
                return saved_a
        if re.search(r"\bex[- ]?\w+ employee|former \w+ employee|previously (worked|employed)|worked (with|for) us before|ever worked (with|for|at)", q):
            if any(e in q for e in self.past_employers):
                return None
            return "NA" if re.search(r"mention na|\bna\b", q) and not options else "No"
        if re.search(r"\b(years?|yrs|months?|how much)\b.*\bexperience\b|\bexperience\b.*\b(years?|yrs)\b", q):
            if re.search(r"\b(total|overall|relevant|professional|work|it)\s+experience\b", q) and self.skill_years_for(q) is None:
                return str(b["total_experience_years"]) if b.get("total_experience_years") is not None else None
            years = self.skill_years_for(q)
            if years is not None:
                return str(years)
            return None  # unknown skill: let the LLM judge from the resume
        m = re.search(r"\b(?:do you have|have you (?:worked|used)|are you (?:familiar|proficient)|experience)\s+(?:hands-on\s+)?(?:experience\s+)?(?:with|in|on)\s+(.+?)\??$", q)
        if m and re.match(r"(do|have|are)\b", q) and options and any(o.lower() in ("yes", "no") for o in options):
            items = [x.strip(" .") for x in re.split(r",|/|\band\b|\bor\b|&", m.group(1)) if x.strip(" .")]
            items = [re.sub(r"^(the|a|an)\s+", "", x) for x in items if len(x) <= 40]
            resume = self.resume.lower()
            def known(item):
                yrs = self.skill_years_for(item)
                return yrs > 0 if yrs is not None else (item in resume)
            if items:
                share = sum(known(x) for x in items) / len(items)
                if share >= 0.6:
                    return "Yes"
                if share == 0:
                    return "No"
        if "notice period" in q or "how soon can you join" in q or "how early can you join" in q:
            days = b.get("notice_period_days")
            if days is None:
                return None
            if not options:
                return str(days) if kind == "number" else f"{days} days"
            def as_days(o):
                o = o.lower().replace("one", "1").replace("two", "2").replace("three", "3")
                nums = [float(x) * (30 if "month" in o else 7 if "week" in o else 1) for x in re.findall(r"\d+(?:\.\d+)?", o)]
                if re.search(r"immediate|serving", o) and not nums:
                    return None
                if not nums:
                    return None
                if len(nums) >= 2:
                    return (nums[0], nums[1])
                if re.search(r"less|within|upto|up to|<|or below", o):
                    return (0, nums[0])
                if re.search(r"more|above|\+|>|beyond", o):
                    return (nums[0] + 0.01, 999)
                return (nums[0], nums[0])
            ranged = [(o, as_days(o)) for o in options if as_days(o)]
            hits = [o for o, rg in ranged if rg[0] <= days <= rg[1]]
            return min(hits, key=lambda o: as_days(o)[1] - as_days(o)[0]) if hits else None
        if re.search(r"\b(current|present|last drawn)\b.*\b(ctc|salary|compensation|package)\b", q):
            if b.get("current_ctc_lpa") is None:
                return None
            return str(b["current_ctc_lpa"]) if kind == "number" else f"{b['current_ctc_lpa']} LPA"
        if re.search(r"\b(expected|desired)\b.*\b(ctc|salary|compensation|package)\b", q):
            if b.get("expected_ctc_lpa") is None:
                return None
            return str(b["expected_ctc_lpa"]) if kind == "number" else f"{b['expected_ctc_lpa']} LPA"
        if "last working day" in q or re.search(r"\blwd\b", q):
            return b.get("last_working_day") or None
        if re.search(r"\b(serving|currently serving) (your )?notice\b", q):
            return "Yes"
        if re.search(r"\b(currently (working|employed))\b", q):
            return "Yes"
        if re.search(r"relocat|willing to (move|shift)", q) and kind != "multi":
            return "Yes"
        exact = [
            (r"\bfirst name|given name", r.get("first name", "")), (r"\blast name|surname|family name", r.get("last name", "")),
            (r"^(full )?name\b|\byour name\b|candidate name", r.get("full name", "")),
            (r"e-?mail", r.get("email", "")), (r"\b(phone|mobile|contact number|whatsapp)\b", r.get("phone", "")),
            (r"linkedin", r.get("linkedin", "")), (r"github", r.get("github", "")), (r"portfolio|personal website|website", r.get("portfolio", "")),
            (r"current (employer|company|organi[sz]ation)", r.get("current employer", "")),
            (r"current (title|designation|role|job title)", r.get("current title", "")),
            (r"\b(current )?city\b|current location|where are you (currently )?(based|located)", r.get("city", "")),
            (r"\bstate\b|province", r.get("state", "")), (r"\bcountry\b", r.get("country", "")),
            (r"highest (education|qualification)|\bdegree\b", r.get("degree", "")),
            (r"college|university|institute", r.get("college", "")), (r"graduation year|year of (passing|graduation)", r.get("graduation year", "")),
            (r"preferred location", b.get("preferred_location") or None),
        ]
        # Contact/profile facts only for short field labels ("Email *", "LinkedIn URL"), never for
        # questions such as "Do you have experience with Git?" or "Record a video at ... (email us)".
        is_label = len(q) <= 60 and "?" not in q and not re.match(r"(do|did|have|has|are|is|can|will|would|record|please|kindly)\b", q)
        for pattern, value in exact if is_label else []:
            if re.search(pattern, q):
                return value or None
        if re.fullmatch(r"\W*gender\W*\*?\W*", q) or q.startswith("gender"):
            if b.get("gender"):
                return b["gender"]
            return next((o for o in options if re.search(r"prefer not|decline|not to (say|disclose)", o, re.I)), None)
        if re.search(r"authori[sz]ed to work|work authori[sz]ation|legally (eligible|allowed) to work", q):
            if re.search(r"\b(us|u\.s\.|united states|usa|canada|uk|united kingdom|europe|eu|australia)\b", q):
                return None
            return "Yes"
        if re.search(r"(require|need).*(visa|sponsorship)", q):
            return "No" if not re.search(r"\b(us|usa|uk|canada|europe|australia)\b", q) else None
        if "work mode" in q or "work arrangement" in q or re.search(r"\b(wfo|work from office|onsite|on-site|hybrid)\b.*\?", q):
            return "Yes" if re.search(r"\b(are you|willing|okay|ok|comfortable)\b", q) else (", ".join(b.get("work_mode") or []) or None)
        if re.search(r"cover letter|professional summary|about yourself|summary", q) and kind in ("text", "textarea"):
            return b.get("free_text_summary") or None
        return None

    # ---------------- LLM
    def llm_answer(self, question: str, options: list[str], kind: str, job: dict):
        if not self.key:
            return None
        cache_key = f"{_clean(question).lower()}||{'|'.join(options)}||{kind}"
        if cache_key in self.cache:
            return self.cache[cache_key]
        facts = {"personal": self.facts, **{k: v for k, v in self.bank.items() if not k.startswith("_")}}
        prompt = f"""You fill job application forms for one candidate, truthfully.

CANDIDATE RESUME:
{self.resume[:9000]}

CONFIRMED FACTS (authoritative; use them over the resume when they differ):
{json.dumps(facts, ensure_ascii=False, indent=1)}

JOB: {job.get('title', '')} at {job.get('company', '')}

QUESTION: {question}
FIELD TYPE: {kind}
OPTIONS: {json.dumps(options, ensure_ascii=False) if options else "none (free answer)"}

Rules:
- If OPTIONS are given, "answer" must be copied exactly from OPTIONS (a list of options when FIELD TYPE is multi).
- Years of experience in a skill: use skill_years. For a skill not listed but clearly part of listed work (e.g. a
  scikit-learn algorithm), give a modest figure no higher than the closest listed skill. For a skill with no
  evidence at all, answer 0 / "No experience". Never exceed total_experience_years.
- Yes/No about willingness (shift, office, relocation, travel, interest in the role, joining in the notice
  period, a bond/assessment): answer Yes unless the confirmed facts contradict it.
- Yes/No about having a skill or a list of skills: Yes if the resume shows most of them (say which), else No.
- "Drive" in hiring context means a recruitment/interview drive, not driving a vehicle.
- If it asks for something that cannot be typed into a form (record a video, take an external test), answer null.
- Numeric fields: digits only (CTC in lakhs, e.g. 7.5; notice in days; experience in years).
- Free-text (why this role, describe a project, etc.): 2-4 plain first-person sentences grounded in the resume.
- If it asks for a personal fact you do not have (date of birth, gender, ID numbers, PAN/Aadhaar, employee ID,
  references, exact address, salary slips, a specific certification not on the resume), answer null.
Return JSON only: {{"answer": <string | list | null>, "confidence": "high" | "medium" | "low", "reason": "<short>"}}"""
        data = groq_json(prompt, self.key, self.model, self.log)
        if not isinstance(data, dict):
            return None
        self.cache[cache_key] = data
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(self.cache, ensure_ascii=False, indent=1), encoding="utf-8")
        return data

    # ---------------- combined
    def answer(self, question: str, options: list[str] | None = None, kind: str = "text", job: dict | None = None,
               use_llm: bool = True):
        """Returns (answer, source, note). For option questions, the answer is already one of the options.
        use_llm=False: rules / answer bank only; (None, "none", ...) when no rule fits."""
        options = [o for o in (options or []) if _clean(o)]
        job = job or {}
        note = ""
        try:
            value = self.rule_answer(question, options, kind)
        except Exception as e:  # a rule bug must not stop the run: fall through to the LLM
            self.log(f"rule error for {question!r}: {e}")
            value = None
        if value is not None:
            if not options:
                return value, "rule", note
            if kind == "multi":
                hit, _ = match_option(value, options)
                if hit:
                    return [hit], "rule", note
            else:
                hit, exact = match_option(value, options)
                if hit:
                    return hit, "rule", "" if exact else f"nearest option to {value}"
        if not use_llm:
            return None, "none", "no rule"
        try:
            data = self.llm_answer(question, options, kind, job)
        except Exception as e:
            self.log(f"llm error for {question!r}: {e}")
            data = None
        if not data or data.get("answer") in (None, "", []):
            return None, "none", (data or {}).get("reason", "")
        ans, note = data["answer"], f"llm {data.get('confidence', '?')}: {data.get('reason', '')}"
        if not options:
            return (", ".join(ans) if isinstance(ans, list) else str(ans)), "llm", note
        if kind == "multi":
            picks = [match_option(a, options)[0] for a in (ans if isinstance(ans, list) else [ans])]
            picks = [p for p in picks if p]
            return (picks or None), ("llm" if picks else "none"), note
        hit, exact = match_option(ans[0] if isinstance(ans, list) else ans, options)
        return hit, ("llm" if hit else "none"), note if exact else note + " (nearest option)"
