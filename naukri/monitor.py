"""Read-only interaction logger for manually exploring Naukri application flows."""

import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from playwright.sync_api import sync_playwright


PROFILE_DIR = Path.home() / ".naukri-profile"
LOG_PATH = Path(__file__).with_name("interactions.jsonl")


def safe_url(url: str) -> str:
    """Strip query strings and fragments, which can contain session or user data."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def main() -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

    def record(kind: str, **data: object) -> None:
        row = {"time": datetime.now(timezone.utc).isoformat(), "event": kind, **data}
        with LOG_PATH.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(json.dumps(row, ensure_ascii=False), flush=True)

    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            channel="chrome",
            headless=False,
            no_viewport=True,
            args=["--start-maximized"],
        )

        def watch(page) -> None:
            record("tab_open", url=safe_url(page.url))
            page.add_init_script("""
                (() => {
                  document.addEventListener('click', (event) => {
                    const e = event.target && event.target.closest
                      ? event.target.closest('a,button,[role=button],input[type=submit]')
                      : null;
                    if (!e) return;
                    const href = e.href || e.getAttribute('formaction') || '';
                    const label = (e.innerText || e.getAttribute('aria-label') || e.title || '')
                      .replace(/\\s+/g, ' ').trim().slice(0, 120);
                    window.__naukri_log_click__ && window.__naukri_log_click__({
                      tag: e.tagName.toLowerCase(), role: e.getAttribute('role') || '',
                      label, href: href ? (() => { const u = new URL(href, location.href); return u.origin + u.pathname })() : ''
                    });
                  }, true);
                })();
            """)
            page.expose_function("__naukri_log_click__", lambda info: record(
                "click", page_url=safe_url(page.url), **info
            ))
            page.on("framenavigated", lambda frame: record(
                "navigation", url=safe_url(frame.url), main_frame=(frame == page.main_frame)
            ) if frame == page.main_frame else None)
        for existing in context.pages:
            watch(existing)
        context.on("page", watch)
        if not context.pages or context.pages[0].url == "about:blank":
            page = context.pages[0] if context.pages else context.new_page()
            page.goto("https://www.naukri.com/mnjuser/homepage", wait_until="domcontentloaded")
        print(f"Monitoring manual browsing. Log: {LOG_PATH}", flush=True)
        print("Stop with Ctrl+C. Click events omit input values; URLs omit query strings.", flush=True)
        try:
            while True:
                page = context.pages[0] if context.pages else context.new_page()
                page.wait_for_timeout(1000)
        except KeyboardInterrupt:
            pass
        finally:
            context.close()


if __name__ == "__main__":
    main()
