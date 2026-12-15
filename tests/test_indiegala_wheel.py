"""IndieGala's daily wheel of fortune (#117): read from the page, spun with the mouse, the prize only reported."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

import src.stores.gamerpower as gp
from src.stores.gamerpower import GamerPowerClaimer, wheel_due, wheel_prize, wheel_state

# Shapes from IndieGala's scripts.js (15.12): the account menu while a spin is left, the open wheel, the prize card.
READY = {"menu": True, "ready": True, "open": False, "spin": False, "result": False, "prize": "", "text": ""}
OPEN = dict(READY, open=True, spin=True)
RESULT = dict(READY, ready=False, open=True, spin=False, result=True, prize="10 GalaSilver",
              text="Your GalaSilver has been added to your wallet.")
SPENT = dict(READY, ready=False)


class TestReadingTheWheel:
    @pytest.mark.parametrize("state,expected", [
        (READY, "ready"), (OPEN, "spin"), (RESULT, "result"), (SPENT, "spent"),
        ({}, "unknown"), (None, "unknown"), (dict(RESULT, prize=""), "spent"),
        (dict(OPEN, spin="yes"), "ready"), (dict(OPEN, ready=False), "spent"),
    ])
    def test_each_state_is_told_apart(self, state, expected):
        assert wheel_state(state) == expected

    def test_the_prize_is_named_as_the_card_heading_says(self):
        assert wheel_prize(RESULT) == "10 GalaSilver"

    @pytest.mark.parametrize("hours,expected", [(1, False), (19, False), (20, True), (30, True)])
    def test_one_visit_a_day(self, hours, expected):
        now = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)
        assert wheel_due((now - timedelta(hours=hours)).isoformat(), now) is expected

    @pytest.mark.parametrize("checked", [None, "", "yesterday"])
    def test_no_or_broken_date_means_due(self, checked):
        assert wheel_due(checked, datetime.now(timezone.utc)) is True


class _Wheel(GamerPowerClaimer):
    def __init__(self, reads, clicks_fail=()):
        super().__init__()
        self.reads, self.fail = list(reads), set(clicks_fail)
        self.clicked, self.shots, self.remembered, self.moved = [], [], [], []

    async def sleep(self, seconds):
        return None

    signed_in_ok = True
    signed_in = False

    async def _ig_sign_in(self, url, item="giveaway"):
        return self.signed_in_ok

    async def _ig_logged_in(self):
        return self.signed_in

    async def _wheel_read(self):
        return self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]

    async def _read_box(self, run_js, finder):
        return {"x": 1100, "y": 25}

    async def _move_mouse(self, x, y):
        self.moved.append((x, y))

    async def _click_like_a_hand(self, finder, label):
        self.clicked.append(label)
        return label not in self.fail

    async def take_screenshot(self, name, failed=True):
        self.shots.append(name)

    async def _remember_wheel(self, status, prize):
        self.remembered.append((status, prize))

    class _Page:
        async def get(self, url):
            return None

        async def evaluate(self, script):
            return None


def _run(monkeypatch, reads, dryrun=False, fail=(), silenced=False, signed_in=False, signed_in_ok=True):
    monkeypatch.setattr(gp.cfg, "dryrun", dryrun)
    monkeypatch.setattr(gp.cfg, "store_notify_enabled", lambda store: not silenced)
    claimer = _Wheel(reads, fail)
    claimer.signed_in, claimer.signed_in_ok = signed_in, signed_in_ok
    claimer.page = _Wheel._Page()
    asyncio.run(claimer._indiegala_wheel())
    return claimer


class TestSpinning:
    def test_a_spin_left_is_opened_from_the_account_menu_spun_and_reported(self, monkeypatch):
        claimer = _run(monkeypatch, [READY, OPEN, RESULT, SPENT])
        assert claimer.moved and claimer.clicked == ["IndieGala: Wheel of Fortune ready!", "IndieGala: Spin", "IndieGala: Close"]
        assert claimer.remembered == [("claimed", "10 GalaSilver")]
        assert claimer.notify_games == [{"title": "Wheel of fortune: 10 GalaSilver (IndieGala)", "url": gp.IG_HOME, "status": "claimed"}]

    def test_a_card_indiegala_did_not_record_is_unconfirmed(self, monkeypatch):
        # The card is drawn from data already on the page even when the redeem request failed.
        claimer = _run(monkeypatch, [OPEN, RESULT, READY])
        assert claimer.remembered == [] and claimer.notify_games[0]["status"] == "failed:unconfirmed"

    def test_a_wheel_that_opens_by_itself_is_spun_straight_away(self, monkeypatch):
        claimer = _run(monkeypatch, [OPEN, RESULT, SPENT])
        assert claimer.clicked[0] == "IndieGala: Spin" and claimer.notify_games[0]["status"].startswith("claimed")

    def test_no_spin_left_is_noted_quietly(self, monkeypatch):
        claimer = _run(monkeypatch, [SPENT])
        assert claimer.clicked == [] and claimer.remembered == [("existed", "")] and claimer.notify_games == []

    def test_a_dry_run_never_spins(self, monkeypatch):
        claimer = _run(monkeypatch, [OPEN], dryrun=True)
        assert "IndieGala: Spin" not in claimer.clicked and claimer.remembered == []
        assert claimer.notify_games[0]["status"] == "available (dry run)"

    def test_signed_in_without_a_wheel_in_the_menu_looks_again_tomorrow(self, monkeypatch):
        claimer = _run(monkeypatch, [{}], signed_in=True)
        assert claimer.remembered == [("skipped", "")] and claimer.notify_games == [] and claimer.shots == []

    def test_a_sign_in_nobody_finished_waits_a_day(self, monkeypatch):
        claimer = _run(monkeypatch, [OPEN], signed_in_ok=False)
        assert claimer.remembered == [("skipped", "")] and claimer.clicked == []

    def test_a_key_on_the_card_is_cut_in_the_log_and_whole_in_the_summary(self, monkeypatch):
        from src.core.redact import RedactFilter
        import logging
        claimer = GamerPowerClaimer()

        class Page:
            async def evaluate(self, script):
                return '{"result": true, "prize": "Steam key", "text": "Your key: ABCDE-FGHIJ-KLMNO"}'
        claimer.page = Page()
        state = asyncio.run(claimer._wheel_read())
        record = logging.LogRecord("fgc", logging.DEBUG, "", 0, "state %s", (state,), None)
        RedactFilter().filter(record)
        assert "FGHIJ" not in record.getMessage() and "ABCDE" in record.getMessage()
        assert "ABCDE-FGHIJ-KLMNO" in state["text"]

    def test_a_wheel_that_would_not_open_fails_with_a_screenshot(self, monkeypatch):
        claimer = _run(monkeypatch, [READY], fail=("IndieGala: Wheel of Fortune ready!",))
        assert claimer.notify_games[0]["status"] == "failed" and claimer.shots == ["indiegala_wheel"] and claimer.remembered == []

    def test_a_spin_without_a_prize_card_is_unconfirmed_and_not_remembered(self, monkeypatch):
        claimer = _run(monkeypatch, [OPEN])
        assert claimer.notify_games[0]["status"] == "failed:unconfirmed" and claimer.remembered == []

    def test_silenced_notifications_leave_the_summary_alone(self, monkeypatch):
        claimer = _run(monkeypatch, [OPEN, RESULT, SPENT], silenced=True)
        assert claimer.notify_games == [] and claimer.remembered[0][0] == "claimed"


class TestTheRunStartsForTheWheel:
    def _run(self, monkeypatch, selected, due):
        claimer, started, spun = GamerPowerClaimer(), [], []

        async def start(**kwargs):
            started.append(True)

        async def close():
            return None

        async def wheel_due_now():
            return due

        async def spin():
            spun.append(True)

        monkeypatch.setattr(gp.GamerPowerClaimer, "_side_store_selected", staticmethod(lambda store: store in selected))
        claimer.start_browser, claimer.close_browser, claimer._wheel_due, claimer._indiegala_wheel = start, close, wheel_due_now, spin
        asyncio.run(claimer.run({}))
        return started, spun

    def test_without_giveaways_a_due_wheel_still_opens_the_browser(self, monkeypatch):
        assert self._run(monkeypatch, {"indiegala"}, True) == ([True], [True])

    def test_a_wheel_looked_at_lately_starts_nothing(self, monkeypatch):
        assert self._run(monkeypatch, {"indiegala"}, False) == ([], [])

    def test_indiegala_not_in_stores_starts_nothing(self, monkeypatch):
        assert self._run(monkeypatch, set(), True) == ([], [])


class TestTheVisitIsRemembered:
    def test_a_spin_keeps_the_wheel_quiet_for_a_day(self, tmp_path, monkeypatch):
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from src.core.database import Base

        async def run():
            engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'fgc.db'}")
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            monkeypatch.setattr(gp, "async_session", async_sessionmaker(engine, expire_on_commit=False))
            monkeypatch.setattr(gp.cfg, "indiegala_email", "player@example.com")
            claimer = GamerPowerClaimer()
            before = await claimer._wheel_due()
            await claimer._remember_wheel("claimed", "10 GalaSilver")
            after = await claimer._wheel_due()
            row = await claimer._wheel_row()
            await engine.dispose()
            return before, after, row.status, gp.row_extra(row).get("prize")

        assert asyncio.run(run()) == (True, False, "claimed", "10 GalaSilver")


def test_a_rejected_password_reaches_the_summary_on_a_wheel_only_run(monkeypatch):
    claimer = _run_rejected(monkeypatch)
    assert claimer.notify_games == [{"title": "Wheel of fortune (IndieGala)", "url": gp.IG_HOME, "status": "failed:login"}]
    assert claimer.remembered == [("skipped", "")]


def _run_rejected(monkeypatch):
    monkeypatch.setattr(gp.cfg, "dryrun", False)
    monkeypatch.setattr(gp.cfg, "store_notify_enabled", lambda store: True)
    claimer = _Wheel([OPEN])
    claimer.signed_in_ok, claimer._ig_rejected = False, True
    claimer.page = _Wheel._Page()
    asyncio.run(claimer._indiegala_wheel())
    return claimer
