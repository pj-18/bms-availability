"""One small test: does BookMyShow's showtimes API answer from this machine?

Asks for King on one date in four ways, three rounds, 4 seconds apart (12
requests), and stops at the first HTTP 429. Saves one API reply to probe/ so
the parser can be written against a real one. Sends no email.
"""

from __future__ import annotations

import json
import os
import sys
import time

import requests
from curl_cffi import requests as curl

from venue_page import BASE, CAPTURE_DIR, venue_url
from config import load_watches

API_URL = f"{BASE}/api/movies-data/v4/showtimes-by-event/primary-dynamic"
ROUNDS = 3
SPACING = 4
HYDERABAD = {"slug": "hyderabad", "lat": "17.385044", "lon": "78.486671", "geohash": "tep"}


def api_request(event_code: str, region_code: str, date_code: str) -> tuple[dict, dict]:
    params = {
        "eventCode": event_code, "dateCode": date_code, "isDesktop": "true",
        "regionCode": region_code, "xLocationShared": "false",
        "memberId": "", "lsId": "", "subCode": "",
        "lat": HYDERABAD["lat"], "lon": HYDERABAD["lon"],
    }
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": f"{BASE}/movies/{HYDERABAD['slug']}/buytickets/{event_code}/",
        "x-app-code": "WEB", "x-region-code": region_code,
        "x-region-slug": HYDERABAD["slug"], "x-geohash": HYDERABAD["geohash"],
        "x-latitude": HYDERABAD["lat"], "x-longitude": HYDERABAD["lon"],
        "x-location-selection": "manual", "x-lsid": "",
    }
    return params, headers


def venue_cards(node, code: str):
    if isinstance(node, dict):
        extra = node.get("additionalData")
        if isinstance(extra, dict) and extra.get("venueCode") == code and "showtimes" in node:
            yield node
            return
        node = list(node.values())
    if isinstance(node, list):
        for item in node:
            yield from venue_cards(item, code)


def describe(data: dict, code: str) -> None:
    cards = list(venue_cards(data, code))
    print(f"    {len(cards)} card(s) for {code}")
    for card in cards:
        for show in card["showtimes"]:
            extra = show.get("additionalData") or {}
            sections = {c.get("priceDesc"): c.get("availStatus") for c in extra.get("categories") or []}
            print(f"    {extra.get('showDateCode')} {show.get('title')} {show.get('screenAttr')!r} {sections}")


def main() -> int:
    watch = load_watches()[0]
    date_code = watch.dates[0]
    params, headers = api_request(watch.event_code, watch.region_code, date_code)
    page = venue_url(watch, date_code)
    ways = {
        "API, plain requests": lambda: requests.get(API_URL, params=params, headers=headers, timeout=15),
        "API, as Chrome": lambda: curl.get(API_URL, params=params, headers=headers, impersonate="chrome", timeout=15),
        "API, as Safari": lambda: curl.get(API_URL, params=params, headers=headers, impersonate="safari", timeout=15),
        "Venue page, as Safari": lambda: curl.get(page, impersonate="safari", timeout=15),
    }
    results: dict[str, list[str]] = {name: [] for name in ways}
    saved = limited = False

    for attempt in range(ROUNDS * len(ways)):
        if attempt:
            time.sleep(SPACING)
        name = list(ways)[attempt % len(ways)]
        try:
            response = ways[name]()
        except Exception as exc:
            results[name].append(type(exc).__name__)
            print(f"{name}: {type(exc).__name__}", flush=True)
            continue
        outcome = str(response.status_code)
        if response.status_code == 200:
            if name.startswith("API"):
                try:
                    data = response.json()
                    found = isinstance(data, dict) and "showtimeWidgets" in (data.get("data") or {})
                except ValueError:
                    found = False
                if found and not saved:
                    CAPTURE_DIR.mkdir(exist_ok=True)
                    (CAPTURE_DIR / f"api-{date_code}.json").write_text(json.dumps(data, indent=1), encoding="utf-8")
                    describe(data, watch.venue_code)
                    saved = True
            else:
                found = "window.__INITIAL_STATE__" in response.text
            if not found:
                outcome += " without showtimes"
        results[name].append(outcome)
        print(f"{name}: HTTP {outcome}, {len(response.content)} bytes", flush=True)
        if response.status_code == 429:
            print(f"Rate limited, stopping. Retry-After: {response.headers.get('Retry-After')}")
            limited = True
            break

    table = "\n".join(["| Request | Results |", "|---|---|"] + [f"| {n} | {', '.join(r)} |" for n, r in results.items()])
    print(table)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"### BookMyShow API probe\n\n{table}\n")
    works = any(r == ["200"] * ROUNDS for n, r in results.items() if n.startswith("API"))
    return 0 if works and not limited else 1


if __name__ == "__main__":
    sys.exit(main())
