import re
import sys

BASE_URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:5000"
BASE_URL = BASE_URL.rstrip("/")
USERNAME = sys.argv[2] if len(sys.argv) > 2 else "DAREALEST1"
PASSWORD = sys.argv[3] if len(sys.argv) > 3 else "VybeFlow2026!"

try:
    from playwright.sync_api import sync_playwright
except Exception:
    print("Playwright is not installed. Run:")
    print("  python -m pip install playwright")
    print("  python -m playwright install")
    sys.exit(2)


NAV_SELECTORS = [
    "a.icon-btn[title='Home']",
    "a.icon-btn[title='Explore']",
    "a.icon-btn[title='Create']",
    "a.icon-btn[title='Messenger']",
    "a.icon-btn[title='Live']",
    "a.icon-btn[title='Account']",
    "a.icon-btn[title='Settings']",
]


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        # Login with CSRF before feed checks.
        page.goto(BASE_URL + "/login", wait_until="domcontentloaded")
        html = page.content()
        m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
        csrf = m.group(1) if m else ""
        if not csrf:
            print("FAIL missing login CSRF token")
            sys.exit(1)
        page.locator('input[name="username"]').first.fill(USERNAME)
        page.locator('input[name="password"]').first.fill(PASSWORD)
        page.locator('button[type="submit"], input[type="submit"]').first.click()
        page.wait_for_load_state("domcontentloaded")

        page.goto(BASE_URL + "/feed", wait_until="domcontentloaded")
        page.set_default_timeout(15000)

        failures = 0
        for selector in NAV_SELECTORS:
            try:
                page.locator(selector).first.click(force=True)
                page.wait_for_load_state("domcontentloaded")
            except Exception as err:
                failures += 1
                print("FAIL", selector, "->", err)
            finally:
                try:
                    page.goto(BASE_URL + "/feed", wait_until="domcontentloaded")
                except Exception as nav_err:
                    failures += 1
                    print("FAIL", "return_to_feed", "->", nav_err)

        # Validate logout independently (it should navigate away from an authed feed page).
        try:
            page.locator("a.icon-btn[title='Logout']").first.click(force=True)
            page.wait_for_url("**/login", timeout=15000)
        except Exception as err:
            failures += 1
            print("FAIL", "a.icon-btn[title='Logout']", "->", err)

        browser.close()

    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
