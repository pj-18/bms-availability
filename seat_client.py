"""Opens BookMyShow in an ordinary Playwright browser.

Run directly (`python seat_client.py [chromium|firefox]`) to probe: it walks from the city's
movie list to the movie page and saves a screenshot, the HTML and any JSON
each page loaded to probe/. It uses stock browser settings and stops at a
block page, CAPTCHA or login instead of trying to get past it. It never
selects or holds seats.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

BASE = "https://in.bookmyshow.com"
PROBE_DIR = Path(__file__).parent / "probe"
BLOCK_MARKERS = (
    "you have been blocked",
    "attention required! | cloudflare",
    "just a moment...",
    "verify you are human",
    "access denied",
)


class Blocked(RuntimeError):
    """BookMyShow refused the browser. Callers must stop, not retry."""


def check_blocked(status: int | None, title: str, body: str) -> None:
    text = f"{title}\n{body}".lower()
    marker = next((m for m in BLOCK_MARKERS if m in text), None)
    if marker or status in (401, 403):
        raise Blocked(f"HTTP {status}, title {title!r}, marker {marker!r}")


def _save(page, name: str, responses: list) -> None:
    PROBE_DIR.mkdir(exist_ok=True)
    page.screenshot(path=PROBE_DIR / f"{name}.png")
    (PROBE_DIR / f"{name}.html").write_text(page.content(), encoding="utf-8")
    captured = []
    for r in responses:
        if "json" in r.headers.get("content-type", "") and "bookmyshow" in r.url:
            try:
                captured.append({"url": r.url, "status": r.status, "body": r.json()})
            except Exception as exc:  # body may be gone after a navigation
                captured.append({"url": r.url, "status": r.status, "error": str(exc)})
    (PROBE_DIR / f"{name}.json").write_text(json.dumps(captured, indent=1), encoding="utf-8")


def _open(page, url: str, name: str) -> None:
    responses: list = []
    listener = responses.append
    page.on("response", listener)
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=45_000)
        page.wait_for_timeout(6_000)
        status = response.status if response else None
        print(f"{name}: HTTP {status} {page.url} title={page.title()!r}")
        _save(page, name, responses)
        check_blocked(status, page.title(), page.inner_text("body"))
    finally:
        page.remove_listener("response", listener)


def probe(movie: str, city: str, engine: str = "chromium") -> int:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = getattr(p, engine).launch()
        page = browser.new_page()
        try:
            _open(page, f"{BASE}/explore/movies-{city}", "1-movies")
            links = page.eval_on_selector_all("a[href*='/ET']", "els => els.map(e => [e.href, e.innerText])")
            matches = [
                href for href, text in links
                if re.search(rf"/{re.escape(movie.lower())}/ET\d+", href)
                or text.strip().split("\n")[0].lower() == movie.lower()
            ]
            print(f"{len(links)} movie link(s); {movie}: {matches}")
            if not matches:
                return 1
            _open(page, matches[0], "2-movie")
        except Blocked as exc:
            print(f"BLOCKED: {exc}")
            return 2
        finally:
            browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(probe("King", "hyderabad", *sys.argv[1:2]))
