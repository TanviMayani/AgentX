"""Open a headed browser, let the user log in, and save the session for AgentX.

Usage:
    cd backend
    uv run python scripts/save_login.py https://example.com
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from playwright.sync_api import sync_playwright

from browser_profile import encrypt_storage_state_file, get_storage_state_path

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Log in once in a browser and save the session for AgentX."
    )
    parser.add_argument(
        "url",
        help="Login page URL of the website you want to save a session for",
    )
    args = parser.parse_args()

    state_path = get_storage_state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()
        page.goto(args.url, wait_until="domcontentloaded", timeout=60000)

        print("")
        print("A browser window is open.")
        print("1. Log in to the website as you normally do (for example, choose Student).")
        print("2. Open the pages you want AgentX to read, so the session is active.")
        print("3. Come back here and press Enter to save the login session.")
        print("The password is NOT stored. Only cookies and local storage are saved.")
        print("")
        try:
            input("Press Enter after login is complete... ")
        except EOFError:
            pass

        context.storage_state(path=str(state_path))
        cookie_count = len(context.cookies())
        browser.close()

    encrypted = encrypt_storage_state_file()
    if encrypted:
        print("Saved login session was encrypted to auth.enc (AGENTX_CREDENTIAL_KEY is set).")
    else:
        print(f"Saved login session to: {state_path}")
    print(f"Saved cookies: {cookie_count}")
    print("You can now run a task in AgentX. Keep the browser login valid; rerun this script if the session expires.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
