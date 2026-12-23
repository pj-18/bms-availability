"""Reads one cinema's shows from the showtimes API that BookMyShow's own Buy
Tickets page calls, one request per date.

BookMyShow refuses plain Python clients, so requests go through curl_cffi, which
connects the way Safari does. The reply layout was checked against a real one on
2026-12-23 (tests/fixtures/api_reply.json is a trimmed copy). Anything
unexpected raises, so an unreadable reply is never mistaken for "no seats".

HTTP 429 means "too many requests" and can come with a 24-hour wait. That wait
is always kept: RateLimited says until when, and checker.py saves it.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

from curl_cffi import requests as curl
from curl_cffi.requests.exceptions import RequestException

from bms_client import Show
from config import Watch

log = logging.getLogger("bms-checker")

BASE = "https://in.bookmyshow.com"
API_URL = f"{BASE}/api/movies-data/v4/showtimes-by-event/primary-dynamic"
CAPTURE_DIR = Path(__file__).parent / "probe"
IST = timezone(timedelta(hours=5, minutes=30))
IMPERSONATE = "safari"
SPACING = 3  # seconds between the starts of two requests, of any kind
DEFAULT_WAIT = 3600  # after a 429 that doesn't say how long to wait

# region code -> slug, latitude, longitude, geohash
REGIONS = {"HYD": ("hyderabad", "17.385044", "78.486671", "tep")}


class ReplyError(RuntimeError):
    """A date couldn't be fetched or understood."""


class BlockedReply(ReplyError):
    """BookMyShow refused this one request."""


class RateLimited(RuntimeError):
    """HTTP 429: send nothing more until `until`. `shows` were read before it."""

    def __init__(self, until: datetime, shows: list[Show] | None = None):
        super().__init__(f"BookMyShow asked us to wait until {until.astimezone(IST):%d %b %H:%M} IST")
        self.until = until
        self.shows = shows or []


# Requests read / blocked / failed since the process started.
request_counts: Counter = Counter()

# One date's reply holds every cinema in the city, so all watches of a movie
# share it. checker.py clears this at the start of each check.
_replies: dict[tuple[str, str, str], dict | ReplyError] = {}
_last_request: float | None = None


def start_check() -> None:
    _replies.clear()


def wait_turn(sleep=time.sleep, clock=time.monotonic) -> None:
    """Called before every request to BookMyShow, to keep them SPACING apart."""
    global _last_request
    if _last_request is not None and (left := _last_request + SPACING - clock()) > 0:
        sleep(left)
    _last_request = clock()


def counts_summary() -> str:
    text = ", ".join(f"{request_counts[k]} {k}" for k in ("read", "blocked", "failed", "rate-limited"))
    if request_counts["maps read"] or request_counts["maps failed"]:
        text += f"; seat maps: {request_counts['maps read']} read, {request_counts['maps failed']} failed"
    return text


def booking_url(watch: Watch, date_code: str) -> str:
    return f"{BASE}/buytickets/{watch.venue_slug}/cinema-{watch.region_code.lower()}-{watch.venue_code}-MT/{date_code}"


def _wait_until(retry_after: str | None) -> datetime:
    now = datetime.now(timezone.utc)
    text = (retry_after or "").strip()
    if text.isdigit():
        return now + timedelta(seconds=max(int(text), 60))
    try:
        when = parsedate_to_datetime(text)
        return max(when.replace(tzinfo=when.tzinfo or timezone.utc), now + timedelta(seconds=60))
    except (TypeError, ValueError):
        return now + timedelta(seconds=DEFAULT_WAIT)


def fetch_date(watch: Watch, date_code: str) -> dict:
    if watch.region_code not in REGIONS:
        raise ReplyError(f"region {watch.region_code} is not in REGIONS (showtimes_api.py)")
    slug, lat, lon, geohash = REGIONS[watch.region_code]
    params = {
        "eventCode": watch.event_code,
        "dateCode": date_code,
        "isDesktop": "true",
        "regionCode": watch.region_code,
        "xLocationShared": "false",
        "memberId": "",
        "lsId": "",
        "subCode": "",
        "lat": lat,
        "lon": lon,
    }
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": f"{BASE}/movies/{slug}/buytickets/{watch.event_code}/",
        "x-app-code": "WEB",
        "x-region-code": watch.region_code,
        "x-region-slug": slug,
        "x-geohash": geohash,
        "x-latitude": lat,
        "x-longitude": lon,
        "x-location-selection": "manual",
        "x-lsid": "",
    }
    wait_turn()
    try:
        response = curl.get(API_URL, params=params, headers=headers, impersonate=IMPERSONATE, timeout=20)
    except RequestException as exc:
        raise ReplyError(f"request failed: {type(exc).__name__}") from None
    if response.status_code == 429:
        raise RateLimited(_wait_until(response.headers.get("Retry-After")))
    if response.status_code in (401, 403):
        raise BlockedReply(f"blocked: HTTP {response.status_code}")
    if response.status_code != 200:
        raise ReplyError(f"HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError:
        raise ReplyError("the reply is not JSON") from None


def _venue_cards(data: dict) -> list[dict]:
    return [
        card
        for widget in data["showtimeWidgets"]
        if widget.get("type") == "groupList"
        for group in widget["data"]
        if group.get("type") == "venueGroup"
        for card in group["data"]
        if card.get("type") == "venue-card"
    ]


def _bookable(data: dict, date_code: str) -> bool:
    return any(
        item.get("id") == date_code and "disabled" not in str(item.get("styleId"))
        for widget in data["topStickyWidgets"]
        if widget.get("type") == "horizontal-block-list"
        for item in widget["data"]
    )


def _show(watch: Watch, showtime: dict) -> Show:
    extra = showtime["additionalData"]
    statuses: dict[str, str] = {}
    areas: dict[str, str] = {}
    for category in extra["categories"]:
        name = category["priceDesc"]
        if name in statuses:
            name = f"{name} (area {category['areaCatCode']})"
        code = str(category["availStatus"])
        if not code.isdigit():
            raise ReplyError(f"unknown status {code!r} for {name}")
        statuses[name] = code
        areas[category["areaCatCode"]] = name
    if not statuses:
        raise ReplyError("a show has no seat categories")
    date_code = extra["showDateCode"]
    return Show(
        id=f"{date_code}-{extra['sessionId']}",
        venue_name=watch.theatres[0] if watch.theatres else watch.venue_code,
        date=date_code,
        show_time=showtime["title"],
        available=any(code != "0" for code in statuses.values()),
        statuses=statuses,
        screen=showtime.get("screenAttr") or "",
        url=booking_url(watch, date_code),
        areas=areas,
    )


def parse_reply(reply: dict, watch: Watch, date_code: str) -> list[Show]:
    """The cinema's shows on `date_code`. An empty list means the reply was
    understood and has none."""
    try:
        data = reply["data"]
        cards = _venue_cards(data)
        if not cards and _bookable(data, date_code):
            raise ReplyError("no cinemas listed for a date that is on sale")
        # A date that isn't on sale can come back as a different date.
        return [
            _show(watch, showtime)
            for card in cards
            if card["additionalData"]["venueCode"] == watch.venue_code
            for showtime in card["showtimes"]
            if showtime["additionalData"]["showDateCode"] == date_code
        ]
    except (KeyError, TypeError, AttributeError) as exc:
        raise ReplyError(f"unexpected layout: {type(exc).__name__} {exc}") from None


def screen_matches(name: str, screen: str) -> bool:
    if screen.isdigit():
        return bool(re.search(rf"(?:screen|audi|auditorium)\s*[-#:]?\s*0*{int(screen)}(?!\d)", name, re.IGNORECASE))
    return screen.casefold() in name.casefold()


def time_matches(show_time: str, times: list[str]) -> bool:
    """`times` is [from, to] as HH:MM; 22:00 to 01:00 runs past midnight."""
    if not times:
        return True
    start, end = times
    at = datetime.strptime(show_time, "%I:%M %p").strftime("%H:%M")
    return start <= at <= end if start <= end else at >= start or at <= end


def _reply_for(watch: Watch, date_code: str) -> dict:
    """The date's reply, asked for at most once per check, even if it failed."""
    key = (watch.event_code, watch.region_code, date_code)
    if key not in _replies:
        try:
            _replies[key] = fetch_date(watch, date_code)
            request_counts["read"] += 1
        except RateLimited:
            request_counts["rate-limited"] += 1
            raise
        except ReplyError as exc:
            request_counts["blocked" if isinstance(exc, BlockedReply) else "failed"] += 1
            _replies[key] = exc
    answer = _replies[key]
    if isinstance(answer, ReplyError):
        raise answer
    return answer


def list_cinemas(reply: dict) -> list[str]:
    """What a watches.json entry needs to know about each cinema in a reply."""
    lines = []
    for card in _venue_cards(reply["data"]):
        venue = card["additionalData"]
        lines.append(f"{venue['venueName']}  venue_code={venue['venueCode']}")
        for showtime in card["showtimes"]:
            sections = ", ".join(c["priceDesc"] for c in showtime["additionalData"]["categories"])
            lines.append(f"    {showtime['title']}  screen={showtime.get('screenAttr') or '(not given)'}  [{sections}]")
    return lines


def fetch_api_shows(watch: Watch) -> tuple[list[Show], bool]:
    """(shows on the watched dates, screen and times, whether the check went well).

    A blocked date is skipped, and only fails the check if every date was
    blocked. A reply that can't be understood always fails it, and is saved to
    probe/."""
    today = datetime.now(IST).strftime("%Y%m%d")
    dates = [d for d in watch.dates if d >= today]
    if not dates:
        log.info("Every watched date for %s has passed", watch.movie)
        return [], True

    shows: list[Show] = []
    read = failed = 0
    for date_code in dates:
        reply = None
        try:
            reply = _reply_for(watch, date_code)
            shows.extend(parse_reply(reply, watch, date_code))
            read += 1
        except RateLimited as exc:
            raise RateLimited(exc.until, _in_time(watch, _on_screen(watch, shows))) from None
        except BlockedReply as exc:
            log.warning("%s on %s: %s", watch.movie, date_code, exc)
        except ReplyError as exc:
            failed += 1
            log.error("%s on %s: %s", watch.movie, date_code, exc)
            if reply is not None:
                CAPTURE_DIR.mkdir(exist_ok=True)
                (CAPTURE_DIR / f"api-{date_code}.json").write_text(json.dumps(reply), encoding="utf-8")

    on_screen = _on_screen(watch, shows)
    if shows and not on_screen:
        # Loud on purpose: otherwise a renamed screen looks exactly like "no seats".
        log.error("No %s show on screen %r, only on: %s", watch.movie, watch.screen, sorted({s.screen for s in shows}))
        failed += 1
    return _in_time(watch, on_screen), bool(read) and not failed


def _on_screen(watch: Watch, shows: list[Show]) -> list[Show]:
    return [s for s in shows if screen_matches(s.screen, watch.screen)] if watch.screen else shows


def _in_time(watch: Watch, shows: list[Show]) -> list[Show]:
    return [s for s in shows if time_matches(s.show_time, watch.times)]
