"""Several cinemas watched at once: shared requests, separate memory."""

import json

import pytest

import checker
import seat_map
import showtimes_api as api
from config import Watch
from test_seat_map import FULL, ROWS, _free, seats  # noqa: F401
from test_showtimes_api import DATE, KING, REPLY, _reply, env  # noqa: F401

# A second cinema that is a copy of Allu's, down to the session numbers.
OTHER = Watch(**{**vars(ROWS), "theatres": ["Other"], "venue_code": "OTHR", "venue_slug": "other"})


def _two_cinemas(**statuses):
    reply = _reply(**statuses)
    group = next(
        g for w in reply["data"]["showtimeWidgets"] if w.get("type") == "groupList" for g in w["data"]
    )
    allu = next(c for c in group["data"] if c["additionalData"]["venueCode"] == "ALUC")
    group["data"].append(json.loads(json.dumps(allu).replace("ALUC", "OTHR")))
    return reply


def _serve_maps(monkeypatch, layouts):
    """layouts: {venue code: layout or exception}. Returns the maps asked for."""
    asked = []

    def fetch(watch, session_id):
        asked.append((watch.venue_code, session_id))
        answer = layouts[watch.venue_code]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(seat_map, "fetch_layout", fetch)
    return asked


def test_cinemas_share_one_request_per_date(seats, monkeypatch):  # noqa: F811
    _, asked, _, serve, _ = seats
    serve({DATE: _two_cinemas()})
    _serve_maps(monkeypatch, {"ALUC": FULL, "OTHR": FULL})
    assert checker.run_once([ROWS, OTHER]) is True
    assert asked == [DATE]
    assert api.request_counts["read"] == 1


def test_a_blocked_date_is_asked_for_once_per_check(env):  # noqa: F811
    _, asked, serve = env
    serve({DATE: api.BlockedReply("HTTP 403")})
    other = Watch(**{**vars(KING), "venue_code": "OTHR"})
    assert checker.run_once([KING, other]) is False
    assert asked == [DATE] and api.request_counts["blocked"] == 1
    checker.run_once([KING, other])
    assert asked == [DATE, DATE]


def test_same_session_number_at_two_cinemas(seats, monkeypatch):  # noqa: F811
    sent, _, _, serve, _ = seats
    serve({DATE: _two_cinemas()})
    _serve_maps(monkeypatch, {"ALUC": FULL, "OTHR": FULL})
    checker.run_once([ROWS, OTHER])
    checker.run_once([ROWS, OTHER])
    sent.clear()

    opened = _free(FULL, "A01+22", "A02+21")
    _serve_maps(monkeypatch, {"ALUC": opened, "OTHR": opened})
    checker.run_once([ROWS, OTHER])
    checker.run_once([ROWS, OTHER])
    assert len(sent) == 1 and sent[0][1].count("[ROW OPENED]") == 2
    assert "ALLU Cinemas —" in sent[0][1] and "Other —" in sent[0][1]


def test_broken_cinema_next_to_a_working_one(seats, monkeypatch):  # noqa: F811
    sent, _, _, serve, _ = seats
    serve({DATE: _two_cinemas()})
    monkeypatch.setattr(checker, "UNREAD_LIMIT", 0)
    _serve_maps(monkeypatch, {"ALUC": FULL, "OTHR": api.ReplyError("HTTP 500")})
    checker.run_once([ROWS, OTHER])
    checker.run_once([ROWS, OTHER])
    text = "".join(body for _, body in sent)
    assert text.count("[ROWS UNAVAILABLE]") == 1 and "[ROWS UNAVAILABLE] Other" in text

    sent.clear()
    _serve_maps(monkeypatch, {"ALUC": _free(FULL, "A01+22", "A02+21"), "OTHR": api.ReplyError("HTTP 500")})
    checker.run_once([ROWS, OTHER])
    assert "[ROW OPENED] ALLU Cinemas" in sent[0][1]


# Every afternoon and evening show at both: 4 each.
EVERY = [Watch(**{**vars(w), "screen": "", "times": ["12:00", "23:59"]}) for w in (ROWS, OTHER)]


def _all_known(monkeypatch, asked):
    for _ in range(4):
        checker.run_once(EVERY)
    asked.clear()


def test_shows_take_turns(seats, monkeypatch):  # noqa: F811
    sent, listed, _, serve, _ = seats
    serve({DATE: _two_cinemas()})
    asked = _serve_maps(monkeypatch, {"ALUC": FULL, "OTHR": FULL})
    for check in range(1, 5):
        checker.run_once(EVERY)
        assert len(asked) == 2 * check
    assert len(set(asked)) == 8 and len(sent) == 1  # one email with the new shows
    assert "The rows haven't been read yet." in sent[0][1]

    asked.clear(), sent.clear(), listed.clear()
    for _ in range(4):
        checker.run_once(EVERY)
    assert len(asked) == len(set(asked)) == 8
    assert sent == [] and listed == [DATE] * 4


def test_a_risen_status_goes_first(seats, monkeypatch):  # noqa: F811
    sent, _, _, serve, _ = seats
    serve({DATE: _two_cinemas()})
    asked = _serve_maps(monkeypatch, {"ALUC": FULL, "OTHR": FULL})
    _all_known(monkeypatch, asked)
    sent.clear()

    serve({DATE: _two_cinemas(PLATINUM="1")})  # the 11:10 PM show at both
    asked = _serve_maps(monkeypatch, dict.fromkeys(["ALUC", "OTHR"], _free(FULL, "A01+22", "A02+21")))
    checker.run_once(EVERY)
    assert asked == [("ALUC", "8135"), ("OTHR", "8135")]
    assert sent[0][1].count("PLATINUM row A: seats 21-22 (2 together)") == 2


def test_risen_show_without_budget_alerts_by_section_and_is_next(seats, monkeypatch):  # noqa: F811
    sent, _, _, serve, _ = seats
    serve({DATE: _two_cinemas()})
    asked = _serve_maps(monkeypatch, {"ALUC": FULL, "OTHR": FULL})
    _all_known(monkeypatch, asked)
    sent.clear()

    monkeypatch.setattr(checker, "MAPS_PER_MINUTE", 1)
    serve({DATE: _two_cinemas(PLATINUM="1")})
    asked = _serve_maps(monkeypatch, {"ALUC": FULL, "OTHR": FULL})
    checker.run_once(EVERY)
    assert asked == [("ALUC", "8135")]
    assert "[AVAILABLE AGAIN] Other" in sent[0][1] and "PLATINUM: almost full" in sent[0][1]
    checker.run_once(EVERY)
    assert asked[1:] == [("OTHR", "8135")] and len(sent) == 1


@pytest.mark.parametrize("interval, maps", [("60", 2), ("300", 10), ("10", 1)])
def test_map_budget_follows_the_interval(monkeypatch, interval, maps):
    monkeypatch.setenv("LOOP_INTERVAL_SECONDS", interval)
    assert checker._map_budget() == maps


def test_list_that_disagrees_with_the_map_does_not_alert(seats, monkeypatch):  # noqa: F811
    """The list still says GOLD has seats, but the map says it is full."""
    from datetime import datetime, timedelta, timezone

    sent, _, _, serve, _ = seats
    serve({DATE: _reply(GOLD="1")})
    _serve_maps(monkeypatch, {"ALUC": FULL})
    checker.run_once([ROWS])
    checker.run_once([ROWS])
    sent.clear()
    _serve_maps(monkeypatch, {"ALUC": api.RateLimited(datetime.now(timezone.utc) + timedelta(days=3650))})
    checker.run_once([ROWS])
    assert [subject for subject, _ in sent] == ["BMS alerts paused"]


@pytest.mark.parametrize(
    "at, times, wanted",
    [
        ("04:20 PM", [], True),
        ("04:20 PM", ["17:00", "23:30"], False),
        ("05:00 PM", ["17:00", "23:30"], True),
        ("11:45 PM", ["22:00", "01:00"], True),
        ("12:30 AM", ["22:00", "01:00"], True),
        ("09:30 AM", ["22:00", "01:00"], False),
    ],
)
def test_time_filter(at, times, wanted):
    assert api.time_matches(at, times) is wanted


def test_only_shows_in_the_time_window_are_read(env):  # noqa: F811
    _, _, serve = env
    serve({DATE: _reply()})
    shows, ok = api.fetch_api_shows(Watch(**{**vars(KING), "screen": "", "times": ["16:00", "20:00"]}))
    assert ok and [s.show_time for s in shows] == ["04:20 PM", "07:25 PM"]


def test_requests_start_three_seconds_apart(monkeypatch):
    monkeypatch.setattr(api, "SPACING", 3)
    monkeypatch.setattr(api, "_last_request", None)
    now, starts = [100.0], []

    def sleep(seconds):
        now[0] += seconds

    for took in (1, 5, 0):
        api.wait_turn(sleep=sleep, clock=lambda: now[0])
        starts.append(now[0])
        now[0] += took
    assert starts == [100, 103, 108]


def test_list_cinemas(monkeypatch, capsys, env):  # noqa: F811
    monkeypatch.setattr(checker, "fetch_date", lambda watch, date_code: REPLY)
    assert checker.show_cinemas("ET00455480", "HYD", "2026-12-24") == 0
    out = capsys.readouterr().out
    assert "ALLU Cinemas: Kokapet  venue_code=ALUC" in out
    assert "11:10 PM  screen=DOLBY CINEMA  [PLATINUM, DIRECTOR CHOICE, GOLD, GOLD.]" in out
    assert "12:15 PM  screen=(not given)  [GOLD, RECLINER]" in out
