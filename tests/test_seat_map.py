"""Uses a real decrypted seat map (King, Dolby Cinema, 27 Dec 2026)."""

import base64
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import checker
import seat_map
import showtimes_api as api
from config import Watch, load_watches
from test_showtimes_api import DATE, KING, FixedNow, _reply, env  # noqa: F401

LAYOUT = (Path(__file__).parent / "fixtures" / "seat_map.txt").read_text(encoding="utf-8")
NAMES = {"0000000002": "PLATINUM", "0000000003": "GOLD", "0000000004": "DIRECTOR CHOICE", "0000000005": "GOLD."}
ROWS = Watch(**{**vars(KING), "seats_together": 2, "skip_sections": ["GOLD."]})
FULL = LAYOUT.replace("B1", "B2").replace("D1", "D2")


def _free(text, *seats):
    """Frees seats given as they appear in the map, without the status digit."""
    for seat in seats:
        taken = f"{seat[0]}2{seat[1:]}"
        assert taken in text
        text = text.replace(taken, f"{seat[0]}1{seat[1:]}", 1)
    return text


def _encrypt(text, key=seat_map.SEAT_KEY):
    pad = padding.PKCS7(128).padder()
    aes = Cipher(algorithms.AES(key), modes.CBC(bytes(16))).encryptor()
    return base64.b64encode(aes.update(pad.update(text.encode()) + pad.finalize()) + aes.finalize()).decode()


@pytest.fixture
def seats(env, monkeypatch):  # noqa: F811
    """serve_map(layout or exception) sets the answer for every seat map."""
    sent, asked, serve = env
    serve({DATE: _reply()})
    monkeypatch.setattr(checker, "datetime", FixedNow)
    monkeypatch.setattr(checker, "_map_tried", {})
    maps = []

    def serve_map(answer):
        def fetch(watch, session_id):
            maps.append(session_id)
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(seat_map, "fetch_layout", fetch)

    return sent, asked, maps, serve, serve_map


def _known(seats, layout=FULL):
    """One check of a show with GOLD seats listed: its map is remembered."""
    sent, _, _, serve, serve_map = seats
    serve({DATE: _reply(GOLD="1")})
    serve_map(layout)
    checker.run_once([ROWS])
    sent.clear()


def _list(seats, **statuses):
    seats[3]({DATE: _reply(**{"GOLD": "1", **statuses})})


def test_real_map():
    rows = {r.name: r for r in seat_map.parse_layout(LAYOUT, NAMES)}
    assert len(rows) == 19
    assert rows["GOLD row B"].free == ["38", "3"]
    assert rows["GOLD row F"].free == ["35", "34", "33", "3", "2", "1"]
    assert len(rows["GOLD. row S"].free) == 31
    assert rows["PLATINUM row A"].free == rows["DIRECTOR CHOICE row J"].free == []


def test_watches_json_reads_rows_except_the_lower_gold():
    watch = next(w for w in load_watches() if w.venue_code == "ALUC")
    assert watch.seats_together == 2 and watch.skip_sections == ["GOLD."]


def test_pairs_and_aisles():
    row = seat_map.Row("GOLD", "C", [("5", True), ("4", True), None, ("3", True), ("2", False), ("1", True)])
    assert seat_map.opened([row], {}, 2) == ["GOLD row C: seats 4-5 (2 together)"]
    assert seat_map.opened([row], {"GOLD row C": ["5", "4"]}, 2) == []
    assert seat_map.opened([row], {"GOLD row C": ["5"]}, 2) == ["GOLD row C: seats 4-5 (2 together)"]
    split = seat_map.Row("GOLD", "C", [("5", True), None, ("4", True)])
    assert seat_map.opened([split], {}, 2) == []


def test_opened_row_is_emailed_once(seats):
    sent, _, _, _, serve_map = seats
    _known(seats)
    _list(seats, PLATINUM="1")
    serve_map(_free(FULL, "A01+22", "A02+21", "A03+20"))
    checker.run_once([ROWS])
    checker.run_once([ROWS])
    assert len(sent) == 1
    assert "[ROW OPENED] ALLU Cinemas — Thu 24 Dec, 11:10 PM, DOLBY CINEMA\n" in sent[0][1]
    assert "PLATINUM row A: seats 20-22 (3 together)" in sent[0][1]
    assert f"/cinema-hyd-ALUC-MT/{DATE}" in sent[0][1]


def test_seats_that_open_again_are_emailed_again(seats):
    sent, _, maps, _, serve_map = seats
    _known(seats)
    opened = _free(FULL, "A01+22", "A02+21")
    for status, layout in (("1", opened), ("0", FULL), ("1", opened)):
        _list(seats, PLATINUM=status)
        serve_map(layout)
        checker.run_once([ROWS])
    assert len(sent) == 2
    assert len(maps) == 3  # one to start with, one per rise, none for the fall


def test_nothing_changed_reads_no_map(seats):
    sent, _, maps, _, _ = seats
    _known(seats)
    for _ in range(3):
        checker.run_once([ROWS])
    assert len(maps) == 1 and sent == []


def test_sold_out_show_reads_no_map_until_it_opens(seats):
    sent, _, maps, _, serve_map = seats
    serve_map(_free(FULL, "A01+22", "A02+21"))
    checker.run_once([ROWS])
    checker.run_once([ROWS])
    assert maps == [] and sent == []

    _list(seats, PLATINUM="1")
    checker.run_once([ROWS])
    assert len(maps) == 1
    assert "[ROW OPENED]" in sent[0][1] and "PLATINUM row A: seats 21-22" in sent[0][1]


@pytest.mark.parametrize("text, shown", [("20261225", "Fri 25 Dec"), ("2026-12-25", "Fri 25 Dec"), ("Today", "Today")])
def test_date_in_the_email(text, shown):
    assert checker._date(text) == shown


def test_lone_seats_and_skipped_section_are_quiet(seats):
    sent, _, maps, _, serve_map = seats
    _known(seats)
    _list(seats, PLATINUM="1")
    serve_map(_free(FULL, "A01+22", "D01+35", "D02+34"))
    checker.run_once([ROWS])
    assert len(maps) == 2 and sent == []


def test_upper_gold_is_not_skipped(seats):
    sent, _, _, _, serve_map = seats
    _known(seats)
    _list(seats, GOLD="2")
    serve_map(_free(FULL, "B01+35", "B02+34"))
    checker.run_once([ROWS])
    assert "GOLD row C: seats 34-35" in sent[0][1]


def test_rise_with_no_earlier_map_alerts_by_section(seats):
    sent, _, maps, _, serve_map = seats
    checker.run_once([KING])  # what the section-only version saved
    sent.clear()
    _list(seats, PLATINUM="1")
    serve_map(LAYOUT)  # has free pairs
    checker.run_once([ROWS])
    assert len(maps) == 1
    assert "[SEATS RELEASED]" in sent[0][1] and "PLATINUM: sold out -> almost full" in sent[0][1]
    assert "[ROW OPENED]" not in sent[0][1]


def test_unreadable_map_falls_back_to_the_section(seats):
    sent, asked, maps, _, serve_map = seats
    _known(seats, _free(FULL, "B01+35", "B02+34"))
    asked.clear()
    _list(seats, PLATINUM="2")
    serve_map(api.ReplyError("HTTP 500"))
    assert checker.run_once([ROWS]) is True
    assert asked == [DATE]
    assert "PLATINUM: sold out -> filling fast" in sent[0][1] and "couldn't be read" in sent[0][1]
    assert "GOLD:" not in sent[0][1]

    # The seats seen before the failure are still known.
    sent.clear()
    serve_map(_free(FULL, "B01+35", "B02+34"))
    checker.run_once([ROWS])
    assert len(maps) == 3 and sent == []


def test_failed_map_is_retried_only_once(seats):
    _, _, maps, _, serve_map = seats
    _known(seats)
    maps.clear()
    serve_map(api.BlockedReply("blocked: HTTP 403"))
    _list(seats, PLATINUM="1")
    for _ in range(5):
        checker.run_once([ROWS])
    assert len(maps) == 2

    _list(seats, PLATINUM="2")  # a new change gets its own two tries
    for _ in range(5):
        checker.run_once([ROWS])
    assert len(maps) == 4


def test_rate_limit_on_a_map_stops_everything(seats):
    sent, asked, maps, _, serve_map = seats
    _known(seats)
    asked.clear(), maps.clear()
    _list(seats, PLATINUM="1")
    serve_map(api.RateLimited(datetime(2026, 12, 25, 4, tzinfo=timezone.utc) + timedelta(days=3650)))
    checker.run_once([ROWS])
    checker.run_once([ROWS])
    assert (len(asked), len(maps)) == (1, 1)
    # The rise the list showed is still emailed, by section.
    assert [s for s, _ in sent] == ["BMS alert: seats available", "BMS alerts paused"]


def test_started_show_is_not_read(seats, monkeypatch):
    _, _, maps, _, serve_map = seats
    _list(seats)
    serve_map(FULL)

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 24, 17, 45, tzinfo=timezone.utc).astimezone(tz)  # 11:15 PM IST

    monkeypatch.setattr(checker, "datetime", Later)
    assert checker.run_once([ROWS]) is True
    assert maps == []


def test_unknown_seat_code_is_not_free(caplog):
    rows = seat_map.parse_layout(FULL.replace("A201+22", "A701+22"), NAMES)
    assert rows[0].free == [] and "don't know" in caplog.text


@pytest.mark.parametrize("text", ["X:Z:0000000099:1||1:A:Z201+1", "||", LAYOUT.replace("A201+22", "??")])
def test_unexpected_map_is_an_error(text):
    with pytest.raises(api.ReplyError):
        seat_map.parse_layout(text, NAMES)


class FakeResponse:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code, self.body, self.headers = status, body, headers or {}

    def json(self):
        if self.body is None:
            raise ValueError
        return self.body


def _answer(monkeypatch, response):
    calls = []
    monkeypatch.setattr(seat_map.curl, "post", lambda url, **kw: calls.append((url, kw)) or response)
    return calls


def test_request_and_decryption(monkeypatch):
    calls = _answer(monkeypatch, FakeResponse(body={"BookMyShow": {"blnSuccess": "true", "strData": _encrypt(LAYOUT)}}))
    assert seat_map.fetch_layout(ROWS, "8135") == LAYOUT
    url, kw = calls[0]
    assert url == seat_map.SEAT_URL and kw["impersonate"] == "safari"
    assert kw["data"]["strCommand"] == "GETSEATLAYOUT"
    assert (kw["data"]["strVenueCode"], kw["data"]["strParam1"]) == ("ALUC", "8135")


def test_sold_out_show_has_no_seats(monkeypatch):
    _answer(monkeypatch, FakeResponse(body={"BookMyShow": {"blnSuccess": "false", "strException": "Show is Sold Out"}}))
    assert seat_map.fetch_layout(ROWS, "8135") == ""


@pytest.mark.parametrize(
    "response, error",
    [
        (FakeResponse(403), api.BlockedReply),
        (FakeResponse(429, headers={"Retry-After": "86400"}), api.RateLimited),
        (FakeResponse(500), api.ReplyError),
        (FakeResponse(), api.ReplyError),
        (FakeResponse(body={"BookMyShow": {"blnSuccess": "false", "strException": "Invalid session"}}), api.ReplyError),
        (FakeResponse(body={"BookMyShow": {"blnSuccess": "true", "strData": _encrypt(LAYOUT, b"x" * 32)}}), api.ReplyError),
    ],
)
def test_bad_answers_are_errors(monkeypatch, response, error):
    _answer(monkeypatch, response)
    with pytest.raises(error):
        seat_map.fetch_layout(ROWS, "8135")
