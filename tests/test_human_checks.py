"""The human checks each store showed, kept two weeks so a user can see and send how often a store asks (2026-10-30)."""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

from src.core import claimer as claimer_module
from src.core import human_checks

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc)


def test_a_check_is_saved_with_its_store_kind_and_page():
    human_checks.record("epic", True, "https://store.epicgames.com/en-US/p/galaxy-kart (Galaxy Kart)", now=NOW)
    assert human_checks.load() == [{"at": "2026-10-30T12:00:00+00:00", "store": "epic", "kind": "puzzle",
                                    "where": "https://store.epicgames.com/en-US/p/galaxy-kart (Galaxy Kart)"}]


def test_old_checks_go_and_the_file_never_grows_past_its_limit():
    human_checks.record("itchio", False, now=NOW - timedelta(days=20))
    for minute in range(human_checks.MAX_ENTRIES + 5):
        human_checks.record("epic", False, now=NOW + timedelta(minutes=minute))
    entries = human_checks.load()
    assert len(entries) == human_checks.MAX_ENTRIES and {e["store"] for e in entries} == {"epic"}


def test_the_log_line_counts_the_last_seven_days_per_store():
    human_checks.record("epic", True, now=NOW - timedelta(days=8))
    human_checks.record("epic", True, now=NOW - timedelta(days=1))
    human_checks.record("epic", False, now=NOW - timedelta(hours=3))
    human_checks.record("itchio", False, now=NOW - timedelta(hours=1))
    assert human_checks.week_summary(now=NOW) == "epic 2 (1 puzzle), itchio 1"


def test_nothing_to_say_without_checks_or_with_a_broken_file():
    assert human_checks.week_summary(now=NOW) == ""
    human_checks._path().write_text("not json", encoding="utf-8")
    assert human_checks.load() == [] and human_checks.week_summary(now=NOW) == ""


def test_every_check_the_shared_wait_meets_is_recorded_once(monkeypatch):
    recorded = []
    monkeypatch.setattr(claimer_module, "record_check", lambda store, puzzle, where: recorded.append((store, puzzle, where)))
    looks = [True, True, False]

    class Stub:
        store_name, logger, page = "epic", logging.getLogger("test"), None

        async def _human_challenge_present(self):
            return looks.pop(0)

        async def _human_challenge_reason(self):
            return "frame: https://newassets.hcaptcha.com/captcha/v1/static/hcaptcha.html"

        async def take_screenshot(self, name, failed=True):
            pass

    async def no_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    assert asyncio.run(claimer_module.BaseClaimer._wait_out_challenge(Stub(), "Epic", settle=12, ask=False)) is True
    assert recorded == [("epic", True, "")]


def test_the_file_holds_no_account_data():
    human_checks.record("epic", False, "https://www.epicgames.com/id/login (Sign in)", now=NOW)
    assert set(json.loads(human_checks._path().read_text(encoding="utf-8"))[0]) == {"at", "store", "kind", "where"}



class TestHowACheckEnded:
    """Owner, 6.12: to tell whether solving or closing puzzles helps, each check keeps how it ended."""

    def test_the_latest_entry_of_that_store_is_settled(self):
        now = datetime.now(timezone.utc)
        human_checks.record("epic", True, "a", now=now - timedelta(minutes=5))
        human_checks.record("itchio", False, "b", now=now - timedelta(minutes=4))
        human_checks.record("epic", True, "c", now=now - timedelta(minutes=3))
        human_checks.settle("epic", human_checks.CHECK_SOLVED, now=now)
        human_checks.settle("epic", closed=True, now=now)
        epic = [e for e in human_checks.load() if e["store"] == "epic"]
        assert "outcome" not in epic[0] and epic[1]["outcome"] == "solved" and epic[1]["closed"] is True

    def test_an_old_entry_is_left_alone(self):
        now = datetime.now(timezone.utc)
        human_checks.record("epic", True, "a", now=now - timedelta(hours=3))
        human_checks.settle("epic", human_checks.CHECK_SOLVED, now=now)
        assert "outcome" not in human_checks.load()[0]

    def test_the_weekly_line_counts_the_outcomes(self):
        now = datetime.now(timezone.utc)
        for outcome in (human_checks.CHECK_SOLVED, human_checks.CHECK_SOLVED, human_checks.CHECK_LEFT):
            human_checks.record("epic", True, "p", now=now)
            human_checks.settle("epic", outcome, now=now)
        human_checks.settle("epic", closed=True, now=now)
        assert human_checks.week_summary(now) == "epic 3 (3 puzzles; closed by the bot 1, left for the next run 1, solved 2)"


def test_the_shared_wait_notes_how_each_check_ended(monkeypatch):
    import src.core.claimer as claimer_module
    ended = []
    monkeypatch.setattr(claimer_module, "settle_check", lambda store, outcome=None, closed=False: ended.append(outcome))
    monkeypatch.setattr(claimer_module, "record_check", lambda *a, **k: None)
    monkeypatch.setattr(claimer_module.cfg, "debug", False)

    class Claimer(claimer_module.BaseClaimer):
        store_name = "epic"

    def wait(present, ask, vnc=True):
        claimer = Claimer.__new__(Claimer)
        claimer.page = None
        seen = list(present)

        async def look():
            return seen.pop(0) if seen else False

        async def reason():
            return "frame: hcaptcha"

        async def vnc_wait(check, **kwargs):
            return vnc

        async def nap(_s):
            return None
        claimer._wait_for_vnc_login = vnc_wait
        monkeypatch.setattr(claimer_module.asyncio, "sleep", nap)
        return asyncio.run(claimer._wait_out_challenge("Epic", settle=2, present_fn=look, reason_fn=reason, ask=ask))

    assert wait([True, False], ask=False) is True
    assert wait([True, True, True], ask=False) is False
    assert wait([True, True, True], ask=True, vnc=True) is True
    assert wait([True, True, True], ask=True, vnc=False) is False
    assert ended == ["passed by itself", "left for the next run", "solved", "not answered"]
