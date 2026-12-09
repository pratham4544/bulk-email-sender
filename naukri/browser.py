"""Open Naukri in a persistent real Chrome profile for manual login and review."""

from pathlib import Path
import random
import time

from playwright.sync_api import sync_playwright


PROFILE_DIR = Path.home() / ".naukri-profile"
LOGIN_URL = "https://www.naukri.com/nlogin/login"


def human_pause(min_seconds: float = 2, max_seconds: float = 6) -> None:
    """Pause for a human-paced interval between browser actions."""
    time.sleep(random.uniform(min_seconds, max_seconds))


def main() -> None:
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            channel="chrome",
            headless=False,
            no_viewport=True,
            args=["--start-maximized"],
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(LOGIN_URL, wait_until="domcontentloaded")
        print("Log in manually in Chrome. This helper never reads or enters credentials.")
        print("Close the browser window when you are done; the profile will persist.")
        try:
            while context.pages:
                human_pause(2, 6)
        except KeyboardInterrupt:
            pass
        finally:
            context.close()


if __name__ == "__main__":
    main()
