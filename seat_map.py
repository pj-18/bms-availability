"""Reads one show's seat map: which seats are free, row by row.

BookMyShow's seat page gets the map from doTrans.aspx without a login. The reply
is encrypted with a fixed key that the page itself carries, so it stops working
if BookMyShow changes that key. This only reads: it never selects, holds or
books a seat.

Decrypted layout: <section>|<section>...||<row>|<row>...
  section  NAME:letter:areaCode:...
  row      number:LABEL:seat:seat:...
  seat     <section letter><status><position>+<printed number>

The map can call two sections by the same name (both "GOLD" at Allu Cinemas), so
sections are matched to the showtimes API's names by area code.
tests/fixtures/seat_map.txt is a real decrypted map from 2026-12-23.
"""

from __future__ import annotations

import base64
import logging
import re
import time
from collections import Counter
from dataclasses import dataclass, field

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from curl_cffi import requests as curl
from curl_cffi.requests.exceptions import RequestException

import showtimes_api as api
from bms_client import Show
from config import Watch
from showtimes_api import (
    BASE,
    IMPERSONATE,
    BlockedReply,
    RateLimited,
    ReplyError,
    _wait_until,
)

log = logging.getLogger("bms-checker")

SEAT_URL = "https://services-in.bookmyshow.com/doTrans.aspx"
SEAT_KEY = b"kYp3s6v9y$B&E)H+MbQeThWmZq4t7w!z"
FREE = {"1", "4"}  # available, bestseller
TAKEN = "2"
GAP = "0"
SEAT = re.compile(r"([A-Za-z])(\d)(\d*)(?:\+(\w+))?")


@dataclass
class Row:
    section: str
    label: str
    # One entry per place in the row, left to right: (seat number, free), or
    # None for an aisle.
    places: list[tuple[str, bool] | None] = field(default_factory=list)

    @property
    def name(self) -> str:
        return f"{self.section} row {self.label}"

    @property
    def free(self) -> list[str]:
        return [p[0] for p in self.places if p and p[1]]


def decrypt(data: str) -> str:
    try:
        cipher = Cipher(algorithms.AES(SEAT_KEY), modes.CBC(bytes(16))).decryptor()
        padded = cipher.update(base64.b64decode(data, validate=True)) + cipher.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        text = (unpadder.update(padded) + unpadder.finalize()).decode("utf-8")
    except ValueError:
        raise ReplyError("the seat map can't be decrypted; BookMyShow may have changed the key") from None
    if "||" not in text:
        raise ReplyError("the decrypted seat map has an unexpected layout")
    return text


def parse_layout(text: str, names: dict[str, str]) -> list[Row]:
    """`names` maps area codes to the showtimes API's section names."""
    head, _, body = text.partition("||")
    sections = {}
    for part in filter(None, head.split("|")):
        fields = part.split(":")
        if len(fields) < 3 or fields[2] not in names:
            raise ReplyError(f"unexpected section {part[:40]!r} in the seat map")
        sections[fields[1]] = names[fields[2]]

    rows = []
    unknown: Counter = Counter()
    for part in filter(None, body.split("|")):
        _, _, rest = part.partition(":")
        label, *seats = rest.split(":")
        # A row can hold seats of more than one section.
        by_section: dict[str, Row] = {}
        places: list[tuple[str, tuple[str, bool]] | None] = []
        for seat in filter(None, seats):
            match = SEAT.fullmatch(seat)
            if not match:
                raise ReplyError(f"unexpected seat {seat[:20]!r} in the seat map")
            letter, status, position, number = match.groups()
            if status == GAP:
                places.append(None)
                continue
            if letter not in sections:
                raise ReplyError(f"unknown section {letter!r} in the seat map")
            if status not in FREE and status != TAKEN:
                unknown[status] += 1
            name = (number or position).lstrip("0") or position
            places.append((letter, (name, status in FREE)))
            by_section.setdefault(letter, Row(sections[letter], label.strip()))
        for letter, row in by_section.items():
            row.places = [p[1] if p and p[0] == letter else None for p in places]
            rows.append(row)
    if not rows:
        raise ReplyError("the seat map has no seats")
    if unknown:
        log.warning("Seat codes we don't know, counted as not free: %s", dict(unknown))
    return rows


def fetch_layout(watch: Watch, session_id: str) -> str:
    """The decrypted map of one show, or "" if it is sold out."""
    fields = {f"strParam{i}": "" for i in range(1, 11)}
    fields |= {
        "strAppCode": "WEB",
        "lngTransactionIdentifier": "0",
        "strCommand": "GETSEATLAYOUT",
        "strVenueCode": watch.venue_code,
        "strParam1": session_id,
        "strParam2": "WEB",
        "strParam5": "Y",
        "strParam6": "N",
        "strParam7": "N",
        "strFormat": "json",
    }
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": BASE,
        "Referer": f"{BASE}/",
        "x-app-code": "WEB",
    }
    try:
        response = curl.post(SEAT_URL, data=fields, headers=headers, impersonate=IMPERSONATE, timeout=20)
    except RequestException as exc:
        raise ReplyError(f"request failed: {type(exc).__name__}") from None
    if response.status_code == 429:
        raise RateLimited(_wait_until(response.headers.get("Retry-After")))
    if response.status_code in (401, 403):
        raise BlockedReply(f"blocked: HTTP {response.status_code}")
    if response.status_code != 200:
        raise ReplyError(f"HTTP {response.status_code}")
    try:
        reply = response.json()["BookMyShow"]
        if str(reply["blnSuccess"]).lower() != "true":
            reason = str(reply.get("strException"))
            if "sold out" in reason.lower():
                return ""
            raise ReplyError(f"seat map refused: {reason[:200]}")
        return decrypt(reply["strData"])
    except (ValueError, KeyError, TypeError) as exc:
        raise ReplyError(f"unexpected seat map reply: {type(exc).__name__}") from None


def fetch_seat_map(watch: Watch, show: Show) -> list[Row]:
    """The show's rows. An empty list means it is sold out."""
    text = fetch_layout(watch, show.id.split("-")[1])
    try:
        return parse_layout(text, show.areas) if text else []
    except ReplyError:
        api.CAPTURE_DIR.mkdir(exist_ok=True)
        (api.CAPTURE_DIR / f"seats-{show.date}.txt").write_text(text, encoding="utf-8")
        raise


def read_seat_maps(watch: Watch, shows: list[Show], sleep=time.sleep) -> tuple[dict[str, list[Row]], RateLimited | None]:
    """({show id: rows}, the wait BookMyShow asked for, if any). Shows whose map
    couldn't be read are left out."""
    maps = {}
    for show in shows:
        sleep(api.SPACING)
        try:
            maps[show.id] = fetch_seat_map(watch, show)
            api.request_counts["maps read"] += 1
        except RateLimited as exc:
            api.request_counts["rate-limited"] += 1
            return maps, exc
        except ReplyError as exc:
            api.request_counts["maps failed"] += 1
            log.error("Seat map of %s %s: %s", show.date, show.show_time, exc)
    return maps, None


def opened(rows: list[Row], before: dict[str, list[str]], together: int) -> list[str]:
    """Runs of `together` or more free seats side by side that include a seat
    that wasn't free before."""
    lines = []
    for row in rows:
        old = set(before.get(row.name, []))
        run: list[str] = []
        for place in [*row.places, None]:
            if place and place[1]:
                run.append(place[0])
                continue
            if len(run) >= together and not old.issuperset(run):
                lines.append(f"{row.name}: seats {_span(run)} ({len(run)} together)")
            run = []
    return lines


def _span(seats: list[str]) -> str:
    if all(s.isdigit() for s in seats):
        numbers = sorted(int(s) for s in seats)
        if numbers == list(range(numbers[0], numbers[-1] + 1)):
            return f"{numbers[0]}-{numbers[-1]}"
    return ", ".join(seats)
