"""Naukri auto apply: each user's answers and job filters, a bot that runs in a Chrome window on this computer,
and what it did (applied jobs, every answer it gave, questions it could not answer).

Runs locally only: Chrome opens on the machine running Streamlit, so the user can log in to Naukri there.
Per-user files live in ~/.naukri-autoapply/<user>/ (profile.json for the bot, resume, results, Chrome login).
"""
import json
import os
import re
import signal
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import streamlit as st

import profile_ui

ROOT = Path(__file__).resolve().parent.parent
NAUKRI = ROOT / "naukri"
sys.path.insert(0, str(NAUKRI))
from answer_agent import DEFAULT_MODEL, FACT_KEYS, draft_profile, resume_text  # noqa: E402

EXAMPLE = json.loads((NAUKRI / "profile.example.json").read_text(encoding="utf-8"))
WORK_MODES = ["WFO", "WFH", "Remote", "Hybrid"]
NOT_ANSWERED_EVENTS = {"application_question", "form_question"}

st.set_page_config(page_title="Naukri auto apply", page_icon=":material/work:", layout="wide")
st.title(":material/work: Naukri auto apply")
username = profile_ui.require_login()
st.caption("Applies to matching Naukri jobs for you. A Chrome window opens on this computer: log in to Naukri "
           "there once, then watch it apply. This works when the app runs on your own computer "
           "(`streamlit run app.py`), not on Streamlit Cloud.")


# ---------------------------------------------------------------- per-user files

def user_dir() -> Path:
    slug = re.sub(r"[^a-z0-9]+", "_", username.lower()).strip("_")
    d = Path.home() / ".naukri-autoapply" / slug
    d.mkdir(parents=True, exist_ok=True)
    return d


DATA = user_dir()
LOG = DATA / "application_questions.jsonl"
OUTPUT = DATA / "run_output.log"
JOBS = DATA / "jobs.csv"
BROWSER = DATA / "chrome-profile"


def default_settings() -> dict:
    answers = {k: v for k, v in EXAMPLE["answers"].items() if k not in ("free_text_summary", "skill_years")}
    # Numbers the user must give themselves: never start from the example's values.
    answers |= {k: None for k in ("notice_period_days", "current_ctc_lpa", "expected_ctc_lpa", "total_experience_years")}
    answers |= {k: "" for k in ("notice_period", "current_ctc", "expected_ctc", "total_experience")}
    return {"facts": {k: "" for k in FACT_KEYS} | {"email": username, "country": "India"}, "past_employers": [],
            "answers": answers | {"free_text_summary": "", "skill_years": {}}, "custom_answers": [],
            "search": dict(EXAMPLE["search"])}


def settings() -> dict:
    saved = profile_ui.data().get("naukri") or {}
    base = default_settings()
    for k, v in saved.items():
        base[k] = {**base[k], **v} if isinstance(base.get(k), dict) and isinstance(v, dict) else v
    return base


def save_settings(new: dict) -> None:
    profile_ui.update_profile({"naukri": new})


def resume_file() -> Path | None:
    """The profile's resume written to the user's folder (the bot uploads it to company forms)."""
    r = profile_ui.resume()
    if not r or not (r.get("name", "").lower().endswith(".pdf") or "pdf" in (r.get("type") or "")):
        return None
    name = re.sub(r"[^\w.\- ]+", "_", Path(r["name"]).name) or "resume.pdf"
    path = DATA / (name if name.lower().endswith(".pdf") else name + ".pdf")
    if not path.exists() or path.read_bytes() != r["content"]:
        for old in DATA.glob("*.pdf"):
            old.unlink()
        path.write_bytes(r["content"])
    return path


def groq_key() -> str:
    return (profile_ui.data().get("groq_api_key") or "").strip() or profile_ui.default_key("groq")


def read_events() -> list[dict]:
    if not LOG.exists():
        return []
    out = []
    for line in LOG.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


# ---------------------------------------------------------------- the bot process (one per user)

@st.cache_resource
def processes() -> dict:
    return {}


def current_run():
    run = processes().get(username)
    return run if run and run["proc"].poll() is None else None


def start(mode: str, target: int = 30, use_llm: bool = True) -> None:
    pdf = resume_file()
    profile = {**settings(), "resume_path": str(pdf) if pdf else ""}
    (DATA / "profile.json").write_text(json.dumps(profile, ensure_ascii=False, indent=1), encoding="utf-8")
    cmd = [sys.executable, "-u", str(NAUKRI / "auto_apply.py"), "--profile", str(DATA / "profile.json"),
           "--data-dir", str(DATA), "--browser-profile", str(BROWSER)]
    cmd += ["--login"] if mode == "login" else ["--target", str(target)] + ([] if use_llm else ["--no-llm"])
    env = {**os.environ, "GROQ_API_KEY": groq_key() if use_llm else "", "PYTHONIOENCODING": "utf-8"}
    out = OUTPUT.open("w", encoding="utf-8")
    proc = subprocess.Popen(cmd, cwd=str(NAUKRI), env=env, stdout=out, stderr=subprocess.STDOUT,
                            **({"start_new_session": True} if os.name == "posix" else {}))
    processes()[username] = {"proc": proc, "mode": mode, "target": target,
                             "started": datetime.now(timezone.utc).isoformat()}
    st.session_state.naukri_was_running = True


STOP_GRACE_S = 25


def _force_close(proc, browser_dir: Path) -> None:
    """Fallback when the bot doesn't exit after Stop: kill it, then this user's Chrome (own process group)."""
    try:
        proc.wait(timeout=STOP_GRACE_S)
        return
    except subprocess.TimeoutExpired:
        pass
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        subprocess.run(["pkill", "-f", f"user-data-dir={browser_dir}"], check=False)
    else:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], check=False, capture_output=True)


def stop() -> None:
    run = current_run()
    if run:
        if os.name == "posix":
            run["proc"].send_signal(signal.SIGTERM)  # the bot finishes the current step, logs and closes Chrome
        else:
            run["proc"].terminate()
        threading.Thread(target=_force_close, args=(run["proc"], BROWSER), daemon=True).start()


# ---------------------------------------------------------------- settings

cfg = settings()
pdf = resume_file()

with st.container(border=True):
    st.subheader("1. Your answers")
    st.caption("The bot answers recruiter questions from these, uses the AI only for questions they don't cover, "
               "and skips a job rather than guess.")
    c1, c2 = st.columns([3, 2], vertical_alignment="center")
    with c1:
        if pdf:
            st.markdown(f":material/description: Resume: **{pdf.name}** (uploaded to company application forms)")
        else:
            st.warning("Add your resume as a **PDF** on the Profile page first: it is uploaded to company forms.",
                       icon=":material/upload_file:")
    with c2:
        if st.button("Fill from my resume (AI)", icon=":material/auto_awesome:", disabled=not pdf,
                     help="Reads your resume and fills your details, experience, skills and job keywords. "
                          "Salary and notice period are not on a resume: fill those yourself."):
            if not groq_key():
                st.error("Add a Groq API key on the Profile page first.")
            else:
                with st.spinner("Reading your resume..."):
                    d = draft_profile(resume_text(pdf), groq_key(), DEFAULT_MODEL, log=lambda m: None)
                if not d:
                    st.error("The AI could not read the resume. Try again, or fill the fields yourself.")
                else:
                    new = settings()
                    new["facts"].update({k: v for k, v in (d.get("facts") or {}).items() if k in FACT_KEYS and v})
                    new["past_employers"] = [e.lower() for e in d.get("past_employers") or []] or new["past_employers"]
                    if isinstance(d.get("total_experience_years"), (int, float)):
                        y = d["total_experience_years"]
                        new["answers"].update(total_experience_years=y, total_experience=f"{y} years")
                    if d.get("skill_years"):
                        new["answers"]["skill_years"] = {k.lower(): v for k, v in d["skill_years"].items()
                                                         if isinstance(v, (int, float))}
                    if d.get("summary"):
                        new["answers"]["free_text_summary"] = d["summary"]
                    if d.get("search_keywords"):
                        new["search"]["keywords"] = d["search_keywords"]
                    if d.get("title_include"):
                        new["search"]["title_include"] = [t.lower() for t in d["title_include"]]
                    save_settings(new)
                    st.toast("Filled from your resume. Check everything below, then fill salary and notice period.",
                             icon=":material/check_circle:")
                    st.rerun()

    a = cfg["answers"]
    with st.form("naukri_settings", border=False):
        t_you, t_ans, t_skills, t_search, t_saved = st.tabs(
            ["About you", "Salary & notice", "Skills", "Which jobs", "Saved answers"])
        with t_you:
            facts = {}
            cols = st.columns(2)
            for i, k in enumerate(FACT_KEYS):
                facts[k] = cols[i % 2].text_input(k.capitalize(), value=cfg["facts"].get(k, ""))
            employers = st.text_input("Companies you worked for (comma separated)",
                                      value=", ".join(cfg["past_employers"]),
                                      help="For 'Have you worked with us before?': answered No for any other "
                                           "company, and left to you for these.")
        with t_ans:
            c = st.columns(3)
            num = lambda key: a.get(key) if isinstance(a.get(key), (int, float)) else None  # None: empty box
            fnum = lambda key: float(num(key)) if num(key) is not None else None
            notice = c[0].number_input("Notice period (days)", 0, 365, None if num("notice_period_days") is None else int(num("notice_period_days")), placeholder="required")
            lwd = c[1].text_input("Last working day (if serving notice)", value=a.get("last_working_day", ""))
            total = c[2].number_input("Total experience (years)", 0.0, 50.0, fnum("total_experience_years"), step=0.5)
            cur = c[0].number_input("Current CTC (lakhs per year)", 0.0, 500.0, fnum("current_ctc_lpa"), step=0.1, placeholder="0 if not working")
            exp = c[1].number_input("Expected CTC (lakhs per year)", 0.0, 500.0, fnum("expected_ctc_lpa"), step=0.1, placeholder="required")
            loc = c[2].text_input("Preferred location", value=a.get("preferred_location", ""))
            reloc = c[0].selectbox("Willing to relocate", ["Yes", "No"], index=0 if a.get("relocation", "Yes") == "Yes" else 1)
            genders = ["", "Male", "Female", "Prefer not to say"]
            gender = c[1].selectbox("Gender (blank: picks 'prefer not to say' when offered)", genders,
                                    index=genders.index(a.get("gender", "")) if a.get("gender", "") in genders else 0)
            auth = c[2].text_input("Work authorization", value=a.get("work_authorization", "Yes (India)"))
            modes = st.multiselect("Work modes you accept", WORK_MODES,
                                   default=[m for m in a.get("work_mode", WORK_MODES) if m in WORK_MODES])
            joining = st.text_input("Joining date (free text)", value=a.get("joining_date", ""),
                                    placeholder="e.g. 2 December 2026, or 30 days after an offer")
            summary = st.text_area("Short summary for 'about you / cover letter' fields",
                                   value=a.get("free_text_summary", ""), height=90)
        with t_skills:
            st.caption("Years you have used each skill. Questions like 'How many years of experience in Python?' "
                       "are answered from this. Use 0 for skills you don't have.")
            skills_df = pd.DataFrame([{"Skill": k, "Years": v} for k, v in a.get("skill_years", {}).items()
                                      if not k.startswith("_")], columns=["Skill", "Years"])
            skills_df = st.data_editor(skills_df, num_rows="dynamic", width="stretch", hide_index=True,
                                       column_config={"Years": st.column_config.NumberColumn(min_value=0, step=0.5)})
        with t_search:
            s = cfg["search"]
            keywords = st.text_area("Naukri searches (one per line)", value="\n".join(s.get("keywords", [])), height=150)
            include = st.text_area("Apply only if the job title contains one of (comma separated)",
                                   value=", ".join(s.get("title_include", [])))
            exclude = st.text_area("Never apply if the title contains (comma separated)",
                                   value=", ".join(s.get("title_exclude", [])))
            c = st.columns(2)
            max_min = c[0].number_input("Skip jobs asking for more than this minimum experience (years)", 0, 30,
                                        int(s.get("max_experience_min", 3)))
            pages = c[1].number_input("Result pages per search", 1, 20, int(s.get("pages_per_keyword", 5)))
        with t_saved:
            st.caption("Your own answers to specific questions. A question that contains this text gets this answer. "
                       "Add answers here, or from 'Questions it couldn't answer' below.")
            saved_df = st.data_editor(pd.DataFrame(cfg["custom_answers"], columns=["question", "answer"]),
                                      num_rows="dynamic", width="stretch", hide_index=True,
                                      column_config={"question": "Question", "answer": "Your answer"})
        if st.form_submit_button("Save settings", type="primary", icon=":material/save:"):
            fmt = lambda v, unit: f"{v:g} {unit}" if v is not None else ""
            split = lambda text: [x.strip().lower() for x in text.split(",") if x.strip()]
            new = {
                "facts": {k: v.strip() for k, v in facts.items()},
                "past_employers": split(employers),
                "answers": {**a, "notice_period_days": notice, "notice_period": fmt(notice, "days"),
                            "last_working_day": lwd.strip(), "total_experience_years": total,
                            "total_experience": fmt(total, "years"), "current_ctc_lpa": cur, "current_ctc": fmt(cur, "LPA"),
                            "expected_ctc_lpa": exp, "expected_ctc": fmt(exp, "LPA"), "preferred_location": loc.strip(),
                            "relocation": reloc, "gender": gender, "work_authorization": auth.strip(),
                            "work_mode": modes, "joining_date": joining.strip(), "free_text_summary": summary.strip(),
                            "skill_years": {str(r.Skill).strip().lower(): float(r.Years)
                                            for r in skills_df.itertuples() if str(r.Skill or "").strip()
                                            and pd.notna(r.Years)}},
                "custom_answers": [{"question": str(r.question).strip(), "answer": str(r.answer).strip()}
                                   for r in saved_df.itertuples() if str(r.question or "").strip()
                                   and str(r.answer or "").strip() and str(r.question) != "nan"],
                "search": {"keywords": [k.strip() for k in keywords.splitlines() if k.strip()],
                           "title_include": split(include), "title_exclude": split(exclude),
                           "max_experience_min": max_min, "pages_per_keyword": pages},
            }
            try:
                save_settings(new)
                st.success("Saved.", icon=":material/check_circle:")
                cfg = new
            except Exception as e:
                st.error(f"Could not save: {e}")

    with st.expander("Import / export settings (JSON)", icon=":material/swap_vert:"):
        st.download_button("Download my settings", json.dumps(cfg, ensure_ascii=False, indent=1),
                           file_name="naukri_profile.json", mime="application/json", icon=":material/download:")
        up = st.file_uploader("Import a profile.json (replaces the settings above; the resume stays)", type=["json"])
        if up and st.button("Import", icon=":material/upload:"):
            try:
                data = json.loads(up.getvalue())
                data.pop("resume_path", None)
                merged = default_settings()
                for k, v in data.items():
                    if k in merged:
                        merged[k] = {**merged[k], **v} if isinstance(merged[k], dict) and isinstance(v, dict) else v
                save_settings(merged)
                st.rerun()
            except Exception as e:
                st.error(f"Not a valid profile file: {e}")


# ---------------------------------------------------------------- run

missing = [label for ok, label in [(pdf, "a PDF resume"), (cfg["facts"].get("full name"), "your name"),
                                   (cfg["facts"].get("phone"), "your phone"),
                                   (cfg["answers"].get("expected_ctc_lpa"), "your expected CTC"),
                                   (cfg["answers"].get("notice_period_days") is not None, "your notice period"),
                                   (cfg["search"].get("keywords"), "at least one Naukri search")] if not ok]

with st.container(border=True):
    st.subheader("2. Run")
    run = current_run()
    c = st.columns([1, 1, 2, 2], vertical_alignment="bottom")
    target = c[0].number_input("Applications to send", 1, 200, 30, disabled=bool(run),
                               help="Counts every job it applied to, confirmed or not. Naukri limits applies per day.")
    use_llm = c[1].toggle("Use AI", value=bool(groq_key()), disabled=bool(run) or not groq_key(),
                          help="For questions your answers don't cover. Needs a Groq key (Profile page). "
                               "Off: those jobs are skipped.")
    if run:
        label = "Logging in" if run["mode"] == "login" else f"Applying (target {run['target']})"
        c[2].markdown(f":material/play_circle: **{label}**: Chrome is open on this computer.")
        c[3].button("Stop", icon=":material/stop_circle:", on_click=stop, width="stretch")
    else:
        if c[2].button("Start applying", type="primary", icon=":material/rocket_launch:", width="stretch",
                       disabled=bool(missing), help="Missing: " + ", ".join(missing) if missing else None):
            start("apply", int(target), use_llm)
            st.rerun()
        if c[3].button("Open Chrome to log in", icon=":material/login:", width="stretch",
                       help="Opens Naukri's login page. Log in, then close the Chrome window. Start applying "
                            "also waits for you to log in if needed."):
            start("login")
            st.rerun()
    if missing:
        st.caption(":material/info: Before starting, add " + ", ".join(missing) + ".")

    @st.fragment(run_every=3 if run else None)
    def live():
        active = current_run()
        if not active and st.session_state.pop("naukri_was_running", False):
            st.rerun(scope="app")  # finished: refresh buttons and results
        events = read_events()
        last_progress = next((e for e in reversed(events) if e.get("event") == "progress"), None)
        waiting = active and next((e for e in reversed(events) if e.get("event") in
                                   ("waiting_for_login", "logged_in", "batch_loaded")), {}).get("event") == "waiting_for_login"
        if waiting:
            st.info("**Log in to Naukri in the Chrome window** that just opened. The bot continues by itself "
                    "after you log in.", icon=":material/login:")
        if last_progress and (active or OUTPUT.exists()):
            t = last_progress.get("target") or 1
            st.progress(min(last_progress.get("sent", 0) / t, 1.0),
                        text=f"{last_progress.get('sent', 0)}/{t} sent, {last_progress.get('confirmed', 0)} confirmed, "
                             f"{last_progress.get('skipped', 0) + last_progress.get('unknown', 0)} skipped, "
                             f"{last_progress.get('attempts', 0)} jobs looked at")
        finished = next((e for e in reversed(events) if e.get("event") == "run_finished"), None)
        if not active and finished:
            st.caption(f"Last run finished {finished['time_utc'][:16].replace('T', ' ')} UTC: "
                       f"{finished.get('sent', finished.get('confirmed', 0))} sent. "
                       f"Reason: {finished.get('stop_reason') or 'ended'}")
        if OUTPUT.exists():
            with st.expander("Live log", expanded=bool(active), icon=":material/terminal:"):
                lines = OUTPUT.read_text(encoding="utf-8", errors="replace").splitlines()
                st.code("\n".join(lines[-40:]) or "Starting...", language=None, height=320)

    live()


# ---------------------------------------------------------------- results

st.subheader("3. Results")
events = read_events()
t_jobs, t_unknown, t_given = st.tabs(["Jobs", "Questions it couldn't answer", "Every answer it gave"])

# Column in jobs.csv -> heading in the downloaded CSV, in this order.
EXPORT_COLUMNS = {
    "collected_at_utc": "Date (UTC)", "result": "Status", "application_status": "Status detail", "title": "Job title",
    "company": "Company", "company_rating": "Company rating", "experience": "Experience", "salary": "Salary",
    "location": "Location", "work_mode": "Work mode", "posted": "Posted", "openings": "Openings",
    "applicants": "Applicants", "key_skills": "Key skills", "role": "Role", "role_category": "Role category",
    "department": "Department", "industry": "Industry", "employment_type": "Employment type",
    "education": "Education", "emails": "Emails", "job_url": "Naukri job link",
    "company_naukri_page": "Company Naukri page", "company_website": "Company website",
    "company_address": "Company address", "apply_type": "Applied via", "apply_url": "Company apply link",
    "about_company": "About company", "job_description": "Job description",
}


def short_result(row) -> str:
    """Runs before the `result` column existed only wrote applied jobs; read their status text."""
    if row.get("result"):
        return row["result"]
    s = str(row.get("application_status", "")).lower()
    return ("Not applied" if not s else "Already applied" if s.startswith("already") else
            "Apply manually" if "account" in s else "Applied (unconfirmed)" if "unverified" in s
            else "Applied" if "applied" in s else "Failed")


def load_jobs() -> pd.DataFrame:
    jobs = pd.read_csv(JOBS, encoding="utf-8-sig", dtype=str).fillna("")
    for col in EXPORT_COLUMNS:
        if col not in jobs:
            jobs[col] = ""
    jobs["result"] = jobs.apply(short_result, axis=1)
    jobs["collected_at_utc"] = jobs["collected_at_utc"].str[:19].str.replace("T", " ")
    return jobs.sort_values("collected_at_utc", ascending=False)


with t_jobs:
    if JOBS.exists():
        jobs = load_jobs()
        statuses = list(jobs["result"].value_counts().index)
        st.caption(" · ".join(f"**{s}**: {n}" for s, n in jobs["result"].value_counts().items()))
        chosen = st.multiselect("Show", statuses, default=statuses, key="jobs_status_filter")
        shown = jobs[jobs["result"].isin(chosen)]
        st.dataframe(shown[["collected_at_utc", "result", "title", "company", "experience", "salary", "location",
                            "emails", "job_url", "company_website"]], hide_index=True, width="stretch",
                     column_config={
                         "collected_at_utc": "When (UTC)", "result": "Status", "title": "Job", "company": "Company",
                         "experience": "Experience", "salary": "Salary", "location": "Location", "emails": "Emails",
                         "job_url": st.column_config.LinkColumn("Naukri", display_text="open"),
                         "company_website": st.column_config.LinkColumn("Company site", display_text="open")})
        export = shown[list(EXPORT_COLUMNS)].rename(columns=EXPORT_COLUMNS)
        st.download_button(f"Download CSV ({len(export)} jobs)", export.to_csv(index=False).encode("utf-8-sig"),
                           file_name=f"naukri_jobs_{datetime.now():%Y-%m-%d}.csv", mime="text/csv",
                           icon=":material/download:", type="primary", disabled=export.empty)
        st.caption("The CSV has every column: job description, key skills, role, company details, emails found in "
                   "the description and links. 'Apply manually' jobs need an account on the company site: apply "
                   "there yourself. Jobs from runs before this update only have title, company and link.")
    else:
        st.info("Nothing yet. Jobs show up here as the bot applies.", icon=":material/inbox:")

with t_unknown:
    saved_qs = {c["question"].strip().lower() for c in cfg["custom_answers"]}
    pending = {}
    for e in events:
        q = (e.get("question") or "").strip()
        if e.get("event") in NOT_ANSWERED_EVENTS and q and e.get("selected_answer"):
            pending.pop(q.lower(), None)  # answered in a later run
        elif e.get("event") in NOT_ANSWERED_EVENTS and q:
            pending[q.lower()] = {"Question": q, "Options": ", ".join(e.get("options") or [])[:200],
                                  "Job": e.get("job_title", ""), "Your answer": ""}
        if e.get("event") == "unknown_required_fields":
            for f in e.get("fields", []):
                f = re.sub(r"\s*\((error|resume upload).*\)$", "", f).strip()
                if f:
                    pending[f.lower()] = {"Question": f, "Options": "", "Job": e.get("job_title", ""), "Your answer": ""}
    rows = [r for k, r in pending.items() if k not in saved_qs]
    if not rows:
        st.info("None so far.", icon=":material/check_circle:")
    else:
        st.caption("These jobs were skipped because nothing you saved answered these questions. Type an answer "
                   "(for a choice question, the option text) and save: it is used from the next run on.")
        edited = st.data_editor(pd.DataFrame(rows), hide_index=True, width="stretch",
                                disabled=["Question", "Options", "Job"], key="unknown_editor")
        if st.button("Save these answers", type="primary", icon=":material/save:"):
            add = [{"question": r["Question"], "answer": str(r["Your answer"]).strip()}
                   for r in edited.to_dict("records") if str(r["Your answer"]).strip()]
            if add:
                new = settings()
                new["custom_answers"] = new["custom_answers"] + add
                save_settings(new)
                st.success(f"Saved {len(add)} answer(s).", icon=":material/check_circle:")
                st.rerun()

with t_given:
    given = [{"When (UTC)": e["time_utc"][:16].replace("T", " "), "Job": e.get("job_title", ""),
              "Question": e.get("question", ""), "Answer": str(e.get("selected_answer", "")),
              "From": e.get("source", ""), "Note": e.get("note", "")}
             for e in events if e.get("event") in NOT_ANSWERED_EVENTS and e.get("selected_answer")]
    if given:
        st.caption("What the bot answered on your behalf. 'From': rule = your saved answers, llm = AI, "
                   "skip = pressed Skip. Wrong? Add the right answer under Saved answers.")
        st.dataframe(pd.DataFrame(given[::-1]), hide_index=True, width="stretch")
    else:
        st.info("No answers yet.", icon=":material/inbox:")
