"""Reads one show's seat map: which seats are free, row by row.

BookMyShow's seat page gets the map from doTrans.aspx without a login. The reply
is encrypted with a fixed key that the page itself carries, so it stops working
if BookMyShow changes that key. This only reads: it never selects, holds or
books a seat.

Decrypted layout: <section>|<section>...||<row>|<row>...
  section  NAME:letter:areaCode:...
  row      number:LABEL:seat:seat:...
  seat     <section letter><status><position>+<printed number>

`python seat_map.py` is a one-off test: it reads the watched shows' maps once
and prints the free seats per row, with no email.
"""

from __future__ import annotations

import base64
import logging
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass, field

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from curl_cffi import requests as curl
from curl_cffi.requests.exceptions import RequestException

from config import Watch, load_watches
from showtimes_api import (
    BASE,
    CAPTURE_DIR,
    IMPERSONATE,
    SPACING,
    BlockedReply,
    RateLimited,
    ReplyError,
    _wait_until,
    counts_summary,
    fetch_api_shows,
    request_counts,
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
    def free(self) -> list[str]:
        return [p[0] for p in self.places if p and p[1]]

    @property
    def total(self) -> int:
        return sum(p is not None for p in self.places)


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


def parse_layout(text: str) -> list[Row]:
    head, _, body = text.partition("||")
    sections = {}
    for part in filter(None, head.split("|")):
        fields = part.split(":")
        if len(fields) < 3:
            raise ReplyError("unexpected section in the seat map")
        sections[fields[1]] = fields[0].strip()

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
    """The decrypted map of one show."""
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
            raise ReplyError(f"seat map refused: {str(reply.get('strException'))[:200]}")
        return decrypt(reply["strData"])
    except (ValueError, KeyError, TypeError) as exc:
        raise ReplyError(f"unexpected seat map reply: {type(exc).__name__}") from None


def probe() -> int:
    """Returns 0 if every map could be read."""
    ok = True
    for watch in (w for w in load_watches() if w.venue_code):
        try:
            shows, listed = fetch_api_shows(watch)
            ok = ok and listed and bool(shows)
            for show in shows:
                time.sleep(SPACING)
                try:
                    text = fetch_layout(watch, show.id.split("-")[1])
                    CAPTURE_DIR.mkdir(exist_ok=True)
                    (CAPTURE_DIR / f"seats-{show.date}.txt").write_text(text, encoding="utf-8")
                    rows = parse_layout(text)
                except ReplyError as exc:
                    ok = False
                    log.error("%s %s: %s", show.date, show.show_time, exc)
                    continue
                request_counts["maps read"] += 1
                log.info("%s %s %s, sections: %s", show.date, show.show_time, show.screen, show.statuses)
                for row in rows:
                    log.info("  %-16s row %-3s %2d of %2d free: %s", row.section, row.label, len(row.free), row.total, ",".join(row.free))
        except RateLimited as exc:
            log.error("%s", exc)
            ok = False
            break
    log.info("Show lists: %s. Seat maps read: %d", counts_summary(), request_counts["maps read"])
    return 0 if ok else 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(probe())
