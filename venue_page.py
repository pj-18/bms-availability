"""Reads a cinema's BookMyShow venue page, one date at a time.

The page embeds its data in `window.__INITIAL_STATE__`. The layout used here
comes from two open-source projects that read it (HarshitJK/doomticket-notifier
and Guru-coder-09/bms-ticket-agent). The seat-category fields (PriceDesc,
AvailStatus, SeatsAvail) have NOT been checked against a live page yet. Anything
unexpected raises, so a page that can't be read is never mistaken for "nothing
changed".

Pages are fetched through ScraperAPI if SCRAPERAPI_KEY is set, with curl_cffi
(which connects the way Chrome does) on GitHub Actions, and otherwise with an
ordinary Playwright Firefox.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from bms_client import Show
from config import Watch
from seat_client import Blocked, check_blocked

log = logging.getLogger("bms-checker")

BASE = "https://in.bookmyshow.com"
SCRAPERAPI_URL = "https://api.scraperapi.com/"
CAPTURE_DIR = Path(__file__).parent / "probe"
IST = timezone(timedelta(hours=5, minutes=30))


class PageError(RuntimeError):
    """A page couldn't be fetched or understood."""


class BlockedPage(PageError):
    """BookMyShow refused this one request."""


class FatalFetchError(PageError):
    """Retrying can't help (blocked, bad key, out of credits): stop checking."""


# Pages read / blocked / failed since the process started.
page_counts: Counter = Counter()


def venue_url(watch: Watch, date_code: str) -> str:
    region = watch.region_code.lower()
    return f"{BASE}/buytickets/{watch.venue_slug}/cinema-{region}-{watch.venue_code}-MT/{date_code}"


def _scraperapi_key() -> str:
    # GitHub won't store an empty secret, so a blank one means "not set".
    return os.environ.get("SCRAPERAPI_KEY", "").strip()


def _fetch_scraperapi(url: str) -> str:
    key = _scraperapi_key()
    params = {"api_key": key, "url": url}
    country = os.environ.get("SCRAPERAPI_COUNTRY") or "in"
    if country != "none":
        params["country_code"] = country
    tier = os.environ.get("SCRAPERAPI_TIER")
    if tier in ("premium", "ultra_premium"):
        params[tier] = "true"

    try:
        response = requests.get(SCRAPERAPI_URL, params=params, timeout=70)
    except requests.RequestException as exc:
        # The exception text holds the request URL, and so the key. These logs
        # are public, so keep only its type.
        raise PageError(f"ScraperAPI request failed: {type(exc).__name__}") from None
    if response.status_code != 200:
        detail = response.text[:200].replace(key, "***")
        error = FatalFetchError if response.status_code in (401, 403) else PageError
        raise error(f"ScraperAPI HTTP {response.status_code}: {detail}")
    return response.text


def _try_scraperapi(url: str) -> str | PageError:
    try:
        return _fetch_scraperapi(url)
    except FatalFetchError:
        raise
    except PageError as exc:
        return exc


def _fetch_curl(urls: list[str]) -> dict[str, str | PageError]:
    from curl_cffi import requests as curl
    from curl_cffi.requests.exceptions import RequestException

    pages: dict[str, str | PageError] = {}
    with curl.Session(impersonate="chrome") as session:
        for url in urls:
            try:
                response = session.get(url, timeout=15)
            except RequestException as exc:
                pages[url] = PageError(f"request failed: {type(exc).__name__}")
                continue
            html = response.text
            if response.status_code == 200 and "window.__INITIAL_STATE__" in html:
                pages[url] = html
                continue
            title = re.search(r"<title[^>]*>(.*?)</title>", html, re.DOTALL | re.IGNORECASE)
            try:
                check_blocked(response.status_code, title.group(1).strip() if title else "", html)
                pages[url] = PageError(f"HTTP {response.status_code} without showtime data")
            except Blocked as exc:
                pages[url] = BlockedPage(f"blocked: {exc}")
    return pages


def _fetch_direct(urls: list[str]) -> dict[str, str | PageError]:
    from playwright.sync_api import Error, sync_playwright

    pages: dict[str, str | PageError] = {}
    with sync_playwright() as p:
        browser = p.firefox.launch()
        try:
            page = browser.new_page()
            for url in urls:
                try:
                    response = page.goto(url, wait_until="domcontentloaded", timeout=45_000)
                    check_blocked(response.status, page.title(), page.inner_text("body"))
                    pages[url] = response.text()
                except Blocked as exc:
                    raise FatalFetchError(f"BookMyShow blocked this browser: {exc}") from None
                except Error as exc:
                    pages[url] = PageError(f"browser error: {str(exc).splitlines()[0]}")
        finally:
            browser.close()
    return pages


def fetch_pages(urls: list[str]) -> dict[str, str | PageError]:
    """HTML (or the error) for each URL."""
    if not urls:
        return {}
    if _scraperapi_key():
        # In parallel so several dates still fit in one refresh interval.
        with ThreadPoolExecutor(max_workers=4) as pool:
            return dict(zip(urls, pool.map(_try_scraperapi, urls)))
    if os.environ.get("GITHUB_ACTIONS"):
        return _fetch_curl(urls)
    return _fetch_direct(urls)


def initial_state(html: str) -> dict:
    match = re.search(r"window\.__INITIAL_STATE__\s*=\s*", html)
    if not match:
        raise PageError("page has no window.__INITIAL_STATE__ (changed layout or a bot challenge)")
    try:
        data, _ = json.JSONDecoder().raw_decode(html, match.end())
    except ValueError as exc:
        raise PageError(f"window.__INITIAL_STATE__ is not valid JSON: {exc}") from None
    return data


def _is_movie(watch: Watch, event: dict, child: dict) -> bool:
    if watch.event_code in (child.get("EventCode"), event.get("EventCode")):
        return True
    # "King", "King (2026)" or "King - Telugu", but not "The Lion King".
    wanted = re.compile(rf"{re.escape(watch.movie)}\s*($|[-(\[:])", re.IGNORECASE)
    return any(wanted.match(str(title or "").strip()) for title in (event.get("EventTitle"), child.get("EventName")))


def _show(watch: Watch, date_code: str, showtime: dict) -> Show:
    statuses: dict[str, str] = {}
    counts: dict[str, int] = {}
    for i, category in enumerate(showtime.get("Categories") or []):
        name = str(category.get("PriceDesc") or category.get("PriceCode") or f"category-{i}")
        if name in statuses or name in counts:
            name = f"{name} #{i}"
        if category.get("AvailStatus") not in (None, ""):
            statuses[name] = str(category["AvailStatus"])
        seats = str(category.get("SeatsAvail", "")).strip()
        if seats.isdigit():
            counts[name] = int(seats)

    if not statuses and not counts and showtime.get("AvailStatus") not in (None, ""):
        statuses["show"] = str(showtime["AvailStatus"])
    if not statuses and not counts:
        raise PageError(f"showtime has no availability fields, only: {sorted(showtime)}")

    session = str(showtime.get("SessionId") or showtime.get("ShowTimeCode") or showtime.get("ShowTime"))
    available = any(s != "0" for s in statuses.values()) if statuses else any(counts.values())
    return Show(
        id=f"{date_code}-{session}",
        venue_name=watch.theatres[0] if watch.theatres else watch.venue_code,
        date=date_code,
        show_time=str(showtime.get("ShowTime") or ""),
        available=available,
        categories=counts,
        statuses=statuses,
        screen=str(showtime.get("ScreenName") or ""),
        url=venue_url(watch, date_code),
    )


def parse_venue_page(html: str, watch: Watch, date_code: str) -> list[Show]:
    """The watched movie's shows on `date_code`. An empty list means the page
    was read and has none."""
    data = initial_state(html)
    try:
        prefix = f"getShowtimesByVenue-{watch.venue_code}-".casefold()
        queries = {
            key.casefold(): value
            for key, value in data["venueShowtimesFunctionalApi"]["queries"].items()
            if key.casefold().startswith(prefix)
        }
        if not queries:
            raise PageError(f"page has no showtimes for venue code {watch.venue_code}")
        query = queries.get(prefix + date_code)
        if query is None:
            return []  # date not on sale: BookMyShow served a different one
        if query.get("status") == "fulfilled" and not query.get("data"):
            return []
        events = query["data"]["showDetailsTransformed"]["Event"]

        return [
            _show(watch, date_code, showtime)
            for event in events
            for child in event.get("ChildEvents") or [event]
            if _is_movie(watch, event, child)
            for showtime in child.get("ShowTimes") or []
            if str(showtime.get("ShowDateCode") or date_code) == date_code
        ]
    except (KeyError, TypeError, AttributeError) as exc:
        raise PageError(f"unexpected page layout: {type(exc).__name__} {exc}") from None


def screen_matches(name: str, screen: str) -> bool:
    if screen.isdigit():
        return bool(re.search(rf"(?:screen|audi|auditorium)\s*[-#:]?\s*0*{int(screen)}(?!\d)", name, re.IGNORECASE))
    return screen.casefold() in name.casefold()


def fetch_venue_shows(watch: Watch, capture: bool = False) -> tuple[list[Show], bool]:
    """(shows on the watched dates and screen, whether everything was read).
    Pages that can't be parsed are saved to probe/; `capture` saves them all."""
    today = datetime.now(IST).strftime("%Y%m%d")
    urls = {venue_url(watch, d): d for d in watch.dates if d >= today}
    if not urls:
        log.info("Every watched date for %s has passed", watch.movie)
        return [], True

    shows: list[Show] = []
    ok = True
    for url, page in fetch_pages(list(urls)).items():
        date_code = urls[url]
        failed = False
        try:
            if isinstance(page, PageError):
                raise page
            shows.extend(parse_venue_page(page, watch, date_code))
            page_counts["read"] += 1
        except PageError as exc:
            page_counts["blocked" if isinstance(exc, BlockedPage) else "failed"] += 1
            log.error("%s on %s: %s", watch.movie, date_code, exc)
            ok, failed = False, True
        if isinstance(page, str) and (capture or failed):
            CAPTURE_DIR.mkdir(exist_ok=True)
            (CAPTURE_DIR / f"venue-{date_code}.html").write_text(page, encoding="utf-8")

    if watch.screen and shows:
        seen = sorted({s.screen for s in shows})
        if not any(seen):
            log.warning("The page names no screens; watching every screen")
        else:
            shows = [s for s in shows if screen_matches(s.screen, watch.screen)]
            if not shows:
                # Loud on purpose: otherwise a different naming scheme would
                # look exactly like "no seats".
                log.error("No %s show on screen %r. Screen names on the page: %s", watch.movie, watch.screen, seen)
                ok = False
    return shows, ok
