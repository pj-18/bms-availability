"""Uses a trimmed copy of a real reply (King, Hyderabad, 24 Dec 2026)."""

import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import checker
import showtimes_api as api
import state
from config import Watch, load_watches

REPLY = json.loads((Path(__file__).parent / "fixtures" / "api_reply.json").read_text(encoding="utf-8"))
DATE, NEXT = "20261224", "20261225"
KING = Watch(
    "King", "ET00455480", "HYD", "Hyderabad", ["ALLU Cinemas"],
    venue_code="ALUC", venue_slug="allu-cinemas-kokapet", screen="Dolby Cinema", dates=[DATE],
)
BOTH = Watch(**{**vars(KING), "dates": [DATE, NEXT]})


class FixedNow(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 24, 4, 0, tzinfo=timezone.utc).astimezone(tz)


def _reply(date=DATE, **statuses):
    """The real reply, moved to `date`, with some Dolby statuses changed."""
    reply = json.loads(json.dumps(REPLY).replace(DATE, date))
    for card in api._venue_cards(reply["data"]):
        for show in card["showtimes"]:
            for category in show["additionalData"]["categories"]:
                if show["screenAttr"] == "DOLBY CINEMA" and category["priceDesc"] in statuses:
                    category["availStatus"] = statuses[category["priceDesc"]]
    return reply


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(api, "CAPTURE_DIR", tmp_path / "probe")
    monkeypatch.setattr(api, "SPACING", 0)
    monkeypatch.setattr(api, "datetime", FixedNow)
    monkeypatch.setattr(api, "request_counts", api.Counter())
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    sent, asked = [], []
    monkeypatch.setattr(checker, "send_email", lambda subject, body: sent.append((subject, body)))

    def serve(replies):
        def fetch(watch, date_code):
            asked.append(date_code)
            answer = replies[date_code]
            if isinstance(answer, Exception):
                raise answer
            return copy.deepcopy(answer)

        monkeypatch.setattr(api, "fetch_date", fetch)

    return sent, asked, serve


def test_real_reply():
    shows = api.parse_reply(REPLY, KING, DATE)
    assert [(s.show_time, s.screen) for s in shows] == [
        ("09:30 AM", "LASER 4K ATMOS"),
        ("12:25 PM", "LASER 4K ATMOS"),
        ("04:20 PM", "LASER 4K ATMOS"),
        ("07:25 PM", "LASER 4K ATMOS"),
        ("11:10 PM", "DOLBY CINEMA"),
    ]
    assert shows[-1].statuses == {"PLATINUM": "0", "DIRECTOR CHOICE": "0", "GOLD": "0", "GOLD.": "1"}
    assert [s.available for s in shows] == [True, True, True, False, True]


def test_watches_json_matches_the_real_reply():
    watch = next(w for w in load_watches() if w.venue_code == "ALUC")
    shows = api._on_screen(watch, api.parse_reply(REPLY, watch, DATE))
    assert [s.show_time for s in shows] == ["11:10 PM"]


def test_unblocked_section_alerts_and_booking_does_not(env):
    sent, _, serve = env
    serve({DATE: _reply()})
    assert checker.run_once([KING]) is True
    assert len(sent) == 1 and "[NEW]" in sent[0][1] and "GOLD.: almost full" in sent[0][1]

    serve({DATE: _reply(**{"GOLD.": "0", "PLATINUM": "2"})})
    checker.run_once([KING])
    assert len(sent) == 2
    assert "[SEATS RELEASED]" in sent[1][1] and "PLATINUM: sold out -> filling fast" in sent[1][1]
    assert "GOLD.:" not in sent[1][1]
    assert f"/buytickets/allu-cinemas-kokapet/cinema-hyd-ALUC-MT/{DATE}" in sent[1][1]

    serve({DATE: _reply(**{"GOLD.": "0", "PLATINUM": "1"})})  # filling up
    checker.run_once([KING])
    assert len(sent) == 2


def test_a_different_date_in_the_reply_is_not_used(env):
    sent, _, serve = env
    serve({DATE: _reply(date=NEXT)})
    assert checker.run_once([KING]) is True
    assert sent == []


def test_screen_that_matches_nothing_is_a_failure(env):
    sent, _, serve = env
    serve({DATE: _reply()})
    assert checker.run_once([Watch(**{**vars(KING), "screen": "IMAX"})]) is False
    assert sent == []


def _broken(change):
    reply = _reply()
    change(reply["data"])
    return reply


@pytest.mark.parametrize(
    "reply",
    [
        {},
        {"data": None},
        _broken(lambda d: d.pop("showtimeWidgets")),
        _broken(lambda d: d.update(showtimeWidgets=[])),  # date on sale, yet no cinemas
        _broken(lambda d: [s["additionalData"].pop("categories") for c in api._venue_cards(d) for s in c["showtimes"]]),
        _reply(GOLD="SOLD"),
    ],
)
def test_reply_that_cannot_be_understood_is_a_failure_and_is_saved(env, reply):
    sent, _, serve = env
    serve({DATE: reply})
    assert checker.run_once([KING]) is False
    assert sent == []
    assert (api.CAPTURE_DIR / f"api-{DATE}.json").exists()


def test_no_cinemas_for_a_date_not_on_sale_is_fine():
    data = {"topStickyWidgets": [], "showtimeWidgets": []}
    assert api.parse_reply({"data": data}, KING, DATE) == []


def test_blocked_date_is_skipped_and_keeps_its_state(env):
    sent, asked, serve = env
    serve({DATE: _reply(), NEXT: _reply(date=NEXT)})
    checker.run_once([BOTH])
    sent.clear()

    serve({DATE: api.BlockedReply("HTTP 403"), NEXT: _reply(date=NEXT)})
    assert checker.run_once([BOTH]) is True
    serve({DATE: _reply(), NEXT: _reply(date=NEXT)})
    checker.run_once([BOTH])
    assert sent == []  # unchanged, so not announced as new
    assert api.counts_summary() == "5 read, 1 blocked, 0 failed, 0 rate-limited"

    serve({DATE: api.BlockedReply("HTTP 403"), NEXT: api.BlockedReply("HTTP 403")})
    assert checker.run_once([BOTH]) is False


def _limited(hours):
    return api.RateLimited(datetime.now(timezone.utc) + timedelta(hours=hours))


def test_rate_limit_stops_requests_across_restarts(env):
    sent, asked, serve = env
    serve({DATE: _reply(), NEXT: _limited(24)})
    assert checker.run_once([BOTH]) is False
    assert [s for s, _ in sent] == ["BMS alert: seats available", "BMS alerts paused"]

    asked.clear()
    for _ in range(3):  # each pass reloads state.json, as a new run would
        assert checker.run_once([BOTH]) is True
    assert checker.run_dry(3, 0) == 1
    assert asked == [] and len(sent) == 2

    saved = state.load_state()
    saved["_paused"]["until"] = datetime.now(timezone.utc).isoformat()
    state.save_state(saved)
    serve({DATE: _reply(), NEXT: _reply(date=NEXT)})
    assert checker.run_once([BOTH]) is True
    assert asked == [DATE, NEXT] and "_paused" not in state.load_state()


def test_rate_limit_is_kept_when_email_fails(env, monkeypatch):
    sent, asked, serve = env
    works = checker.send_email

    def broken(subject, body):
        raise RuntimeError("smtp")

    monkeypatch.setattr(checker, "send_email", broken)
    serve({DATE: _reply(), NEXT: _limited(24)})
    checker.run_once([BOTH])
    asked.clear()
    checker.run_once([BOTH])
    assert asked == []

    monkeypatch.setattr(checker, "send_email", works)
    checker.run_once([BOTH])
    checker.run_once([BOTH])
    assert [s for s, _ in sent] == ["BMS alerts paused"]


def test_rate_limit_in_a_dry_run_is_saved_but_not_emailed(env):
    sent, asked, serve = env
    serve({DATE: _limited(24)})
    assert checker.run_dry(3, 0) == 1
    assert asked == [DATE] and sent == []
    assert set(state.load_state()) == {"_paused"}


def test_dry_run_neither_sends_nor_saves(env):
    sent, _, serve = env
    serve({DATE: _reply()})
    assert checker.run_once([KING], dry_run=True) is True
    assert sent == [] and state.load_state() == {}


@pytest.mark.parametrize(
    "header, seconds",
    [("86400", 86400), ("0", 60), (None, api.DEFAULT_WAIT), ("soon", api.DEFAULT_WAIT)],
)
def test_wait_until(header, seconds):
    wait = api._wait_until(header) - datetime.now(timezone.utc)
    assert abs(wait.total_seconds() - seconds) < 5


def test_wait_until_an_http_date():
    assert api._wait_until("Fri, 25 Dec 2099 10:00:00 GMT") == datetime(2099, 12, 25, 10, tzinfo=timezone.utc)


class _Response:
    def __init__(self, status_code, text="", headers=None):
        self.status_code, self.text, self.headers = status_code, text, headers or {}

    def json(self):
        return json.loads(self.text)


def test_request_and_its_answers(monkeypatch):
    seen = {}

    def answer(response):
        monkeypatch.setattr(api.curl, "get", lambda url, **kwargs: seen.update(kwargs) or response)

    answer(_Response(200, '{"data": 1}'))
    assert api.fetch_date(KING, DATE) == {"data": 1}
    assert seen["params"]["eventCode"] == "ET00455480" and seen["params"]["dateCode"] == DATE
    assert seen["impersonate"] == "safari"

    for response, error in [
        (_Response(403), api.BlockedReply),
        (_Response(500), api.ReplyError),
        (_Response(200, "<html>"), api.ReplyError),
        (_Response(429, headers={"Retry-After": "86400"}), api.RateLimited),
    ]:
        answer(response)
        with pytest.raises(error):
            api.fetch_date(KING, DATE)


def test_repeated_dry_run_needs_half_the_checks(env, monkeypatch):
    for results, code in (([True, True, False, False], 0), ([True, False, False, False], 1)):
        left, sleeps = iter(results), []
        monkeypatch.setattr(checker, "run_once", lambda dry_run: next(left))
        assert checker.run_dry(4, 300, sleep=sleeps.append, clock=lambda: 0) == code
        assert sleeps == [300, 300, 300]


def test_loop_counts_check_time_in_the_interval():
    now, sleeps = [0.0], []

    def run():
        now[0] += 12
        return True

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    checker.run_loop(30, 60, run=run, sleep=sleep, clock=lambda: now[0])
    assert sleeps == [18, 18]
