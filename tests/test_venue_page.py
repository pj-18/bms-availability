"""Runs against a made-up page in the layout venue_page.py expects. It can't show
that BookMyShow really sends that layout."""

import json

import pytest
import requests

import checker
import state
import venue_page
from config import Watch

DATE = "20991224"
WATCH = Watch(
    "King", "ET00455480", "HYD", "Hyderabad", ["ALLU Cinemas"],
    venue_code="ALUC", venue_slug="allu-cinemas-kokapet", screen="1", dates=[DATE],
)


def _showtime(statuses, screen="SCREEN 1", session="1"):
    return {
        "ShowDateCode": DATE,
        "ShowTime": "10:00 AM",
        "SessionId": session,
        "ScreenName": screen,
        "Categories": [{"PriceDesc": n, "AvailStatus": s} for n, s in statuses.items()],
    }


def _page(showtimes, title="King", key=f"getShowtimesByVenue-ALUC-{DATE}"):
    data = {
        "venueShowtimesFunctionalApi": {
            "queries": {
                key: {
                    "status": "fulfilled",
                    "data": {
                        "showDetailsTransformed": {
                            "Event": [{"EventTitle": title, "ChildEvents": [{"EventName": title, "ShowTimes": showtimes}]}]
                        }
                    },
                }
            }
        }
    }
    return f"<script>window.__INITIAL_STATE__ = {json.dumps(data)};</script>"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(venue_page, "CAPTURE_DIR", tmp_path / "probe")
    sent = []
    monkeypatch.setattr(checker, "send_email", lambda subject, body: sent.append(body))

    def serve(page):
        monkeypatch.setattr(venue_page, "fetch_pages", lambda urls: {u: page for u in urls})

    return sent, serve


def test_unblocked_category_alerts_and_booking_does_not(env):
    sent, serve = env
    serve(_page([_showtime({"RECLINER": "0", "PRIME": "3"})]))
    assert checker.run_once([WATCH]) is True
    assert len(sent) == 1 and "[NEW]" in sent[0]

    serve(_page([_showtime({"RECLINER": "0", "PRIME": "1"})]))  # filling up
    checker.run_once([WATCH])
    assert len(sent) == 1

    serve(_page([_showtime({"RECLINER": "3", "PRIME": "1"})]))
    checker.run_once([WATCH])
    assert len(sent) == 2
    assert "RECLINER: sold out -> open (status 3)" in sent[1]
    assert f"/buytickets/allu-cinemas-kokapet/cinema-hyd-ALUC-MT/{DATE}" in sent[1]


def test_only_the_watched_screen_and_movie(env):
    sent, serve = env
    serve(_page([_showtime({"A": "3"}, "SCREEN 1", "1"), _showtime({"A": "3"}, "SCREEN 10", "2")]))
    checker.run_once([WATCH])
    assert sent[0].count("[NEW]") == 1 and "SCREEN 10" not in sent[0]

    serve(_page([_showtime({"A": "3"}, session="3")], title="The Lion King"))
    assert checker.run_once([WATCH]) is True
    assert len(sent) == 1


def test_screen_that_matches_nothing_is_a_failure(env):
    sent, serve = env
    serve(_page([_showtime({"A": "3"}, "DOLBY CINEMA")]))
    assert checker.run_once([WATCH]) is False
    assert sent == []


@pytest.mark.parametrize(
    "page",
    [
        "<title>Attention Required! | Cloudflare</title>",
        "<script>window.__INITIAL_STATE__ = {};</script>",
        _page([], key="getShowtimesByVenue-OTHER-20991224"),
        _page([{"ShowDateCode": DATE, "ScreenName": "SCREEN 1"}]),
    ],
)
def test_unreadable_page_is_a_failure_and_is_saved(env, page):
    sent, serve = env
    serve(page)
    assert checker.run_once([WATCH]) is False
    assert sent == []
    assert (venue_page.CAPTURE_DIR / f"venue-{DATE}.html").exists()


def test_date_not_on_sale_is_not_a_failure(env):
    _, serve = env
    serve(_page([], key="getShowtimesByVenue-ALUC-20991201"))
    assert checker.run_once([WATCH]) is True


def test_dry_run_neither_sends_nor_saves(env):
    sent, serve = env
    serve(_page([_showtime({"A": "3"})]))
    assert checker.run_once([WATCH], dry_run=True) is True
    assert sent == [] and state.load_state() == {}


def test_blocked_date_keeps_the_others(env, monkeypatch):
    sent, _ = env
    other = "20991225"
    watch = Watch(**{**vars(WATCH), "dates": [DATE, other]})
    monkeypatch.setattr(venue_page, "page_counts", venue_page.Counter())

    def fetch(urls):
        return {urls[0]: _page([_showtime({"A": "3"})]), urls[1]: venue_page.BlockedPage("HTTP 403")}

    monkeypatch.setattr(venue_page, "fetch_pages", fetch)
    assert checker.run_once([watch]) is False
    assert len(sent) == 1 and DATE in sent[0] and other not in sent[0]
    assert venue_page.page_counts == {"read": 1, "blocked": 1}


@pytest.mark.parametrize(
    "key, github, expected",
    [("k", "true", "scraperapi"), ("", "true", "curl"), (" ", "true", "curl"), ("", "", "firefox")],
)
def test_which_fetcher_is_used(monkeypatch, key, github, expected):
    monkeypatch.setenv("SCRAPERAPI_KEY", key)
    monkeypatch.setenv("GITHUB_ACTIONS", github)
    monkeypatch.setattr(venue_page, "_try_scraperapi", lambda url: "scraperapi")
    monkeypatch.setattr(venue_page, "_fetch_curl", lambda urls: {u: "curl" for u in urls})
    monkeypatch.setattr(venue_page, "_fetch_direct", lambda urls: {u: "firefox" for u in urls})
    assert venue_page.fetch_pages(["u"]) == {"u": expected}


def test_repeated_dry_run_needs_half_the_checks(monkeypatch):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    for results, code in (([True, True, False, False], 0), ([True, False, False, False], 1)):
        left, sleeps = iter(results), []
        monkeypatch.setattr(checker, "run_once", lambda dry_run: next(left))
        assert checker.run_dry(4, 30, sleep=sleeps.append, clock=lambda: 0) == code
        assert sleeps == [30, 30, 30]


class _Response:
    def __init__(self, status_code, text):
        self.status_code, self.text = status_code, text


def test_scraperapi_request(monkeypatch):
    monkeypatch.setenv("SCRAPERAPI_KEY", "secret-key")
    monkeypatch.delenv("SCRAPERAPI_COUNTRY", raising=False)
    monkeypatch.delenv("SCRAPERAPI_TIER", raising=False)
    seen = {}

    def get(url, params, timeout):
        seen.update(params)
        return _Response(200, "<html>")

    monkeypatch.setattr(venue_page.requests, "get", get)
    assert venue_page.fetch_pages(["u"]) == {"u": "<html>"}
    assert seen == {"api_key": "secret-key", "url": "u", "country_code": "in"}


def test_scraperapi_errors_never_show_the_key(monkeypatch):
    monkeypatch.setenv("SCRAPERAPI_KEY", "secret-key")

    def refuse(url, params, timeout):
        return _Response(403, "no credits for secret-key")

    monkeypatch.setattr(venue_page.requests, "get", refuse)
    with pytest.raises(venue_page.FatalFetchError) as refused:
        venue_page.fetch_pages(["u"])
    assert "secret-key" not in str(refused.value)

    def fail(url, params, timeout):
        raise requests.ConnectionError("https://api.scraperapi.com/?api_key=secret-key")

    monkeypatch.setattr(venue_page.requests, "get", fail)
    error = venue_page.fetch_pages(["u"])["u"]
    assert isinstance(error, venue_page.PageError) and "secret-key" not in str(error)


def test_loop_stops_at_once_on_a_fatal_error():
    calls = []

    def run():
        calls.append(1)
        raise venue_page.FatalFetchError("out of credits")

    assert checker.run_loop(30, 10**9, run=run, sleep=lambda s: None) == 1
    assert len(calls) == 1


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
