"""The NOTIFY_* switches do what .env.example says, in every store.

NOTIFY_SKIP_STORES=itchio used to pass the settings check and silence nothing, and a crashed store
still sent its alert with NOTIFY_ERRORS=false.
"""

import asyncio
from pathlib import Path

import main
import pytest

from src.core import claimer as claimer_module
from src.core import run_state
from src.stores import gamerpower as gp

ROOT = Path(__file__).resolve().parent.parent
MAIN_SOURCE = (ROOT / "main.py").read_text(encoding="utf-8")


class TestSkipStoresTakesEveryStoreName:
    @pytest.mark.parametrize("written,store", [
        ("ms", "microsoft"), ("xbox", "microsoft"), ("ubi", "ubisoft"),
        ("itch", "itchio"), ("awa", "alienware"), ("epic-games", "epic"),
    ])
    def test_an_alias_silences_its_store(self, monkeypatch, written, store):
        monkeypatch.setattr(main.cfg, "notify_skip_stores", {written})
        main._resolve_skip_stores()
        assert main.cfg.store_notify_enabled(store) is False

    def test_it_runs_before_the_settings_are_checked(self):
        body = MAIN_SOURCE.split("async def main()", 1)[1]
        assert body.index("_resolve_skip_stores()") < body.index("_warn_about_settings()")


class TestASiteIsSilencedByItsOwnName:
    """GamerPower's sites run inside one claimer called "gamerpower", but you name the site."""

    @pytest.fixture()
    def sent(self, monkeypatch):
        messages = []

        async def _capture(message, **_kwargs):
            messages.append(message)

        async def _no_wait(_seconds):
            return None

        run_state.reset_run_state()
        monkeypatch.setattr("src.core.notifier.notify", _capture)
        monkeypatch.setattr(claimer_module.asyncio, "sleep", _no_wait)
        monkeypatch.setattr(claimer_module.cfg, "notify_login_request", True)
        monkeypatch.setattr(claimer_module.cfg, "notify_skip_stores", {"itchio"})
        yield messages
        run_state.reset_run_state()

    def _prompt(self, site):
        claimer = gp.GamerPowerClaimer.__new__(gp.GamerPowerClaimer)

        async def _done() -> bool:
            return True

        return asyncio.run(claimer._wait_for_vnc_login(_done, timeout=10, store_key=site))

    def test_its_vnc_prompt_stays_quiet(self, sent):
        assert self._prompt("itchio") is True
        assert sent == []

    def test_another_site_still_asks(self, sent):
        self._prompt("indiegala")
        assert len(sent) == 1

    @pytest.mark.parametrize("site,kept", [("itchio", 0), ("indiegala", 1)])
    def test_its_giveaways_leave_the_summary(self, monkeypatch, site, kept):
        monkeypatch.setattr(gp.cfg, "notify_skip_stores", {"itchio"})
        claimer = gp.GamerPowerClaimer.__new__(gp.GamerPowerClaimer)
        claimer.notify_games = []

        async def _handler(game):
            claimer.notify_games.append({"title": game["title"], "url": "", "status": "claimed"})

        monkeypatch.setattr(claimer, "_side_store", lambda _store: ("site", _handler))
        asyncio.run(claimer._process_side_store(site, {"title": "A game"}))
        assert len(claimer.notify_games) == kept


class TestTheRestOfTheSummary:
    def test_a_crashed_store_minds_notify_errors(self):
        line = next(l for l in MAIN_SOURCE.splitlines() if "claimer crashed with an unhandled" in l)
        guard = MAIN_SOURCE.split(line, 1)[0].rsplit("\n", 2)[-2]
        assert "cfg.notify_errors" in guard and "store_notify_enabled" in guard

    def test_no_store_sends_its_own_failure_message(self):
        # A failure is one line in the summary, never a second message on top of it.
        for path in (ROOT / "src" / "stores").glob("*.py"):
            assert "cfg.notify_claim_fails" not in path.read_text(encoding="utf-8"), path.name


class TestTheSameFailureOnlySoOften:
    """#111: a region-locked game sent "Unknown: failed" four times a day; NOTIFY_REPEATED_FAILS_HOURS tells it once in that time."""

    FAILED = {"title": "Unknown", "url": "https://store.epicgames.com/p/contractor", "status": "failed"}
    CLAIMED = {"title": "Zi", "url": "", "status": "claimed"}
    DAY = None

    def _now(self):
        from datetime import datetime, timezone
        return datetime(2026, 12, 9, 12, tzinfo=timezone.utc)

    def test_a_failure_told_within_the_window_is_left_out(self):
        from datetime import timedelta
        now, told, window = self._now(), {}, timedelta(hours=24)
        first = main.drop_told_fails("epic", [self.FAILED, self.CLAIMED], told, now, window)
        again = main.drop_told_fails("epic", [self.FAILED, self.CLAIMED], told, now + timedelta(hours=6), window)
        later = main.drop_told_fails("epic", [self.FAILED], told, now + timedelta(hours=25), window)
        assert first == [self.FAILED, self.CLAIMED] and again == [self.CLAIMED] and later == [self.FAILED]

    def test_a_longer_window_keeps_it_quiet_longer(self):
        from datetime import timedelta
        now, told, week = self._now(), {}, timedelta(hours=168)
        main.drop_told_fails("epic", [self.FAILED], told, now, week)
        assert main.drop_told_fails("epic", [self.FAILED], told, now + timedelta(days=3), week) == []
        assert main.drop_told_fails("epic", [self.FAILED], told, now + timedelta(days=8), week) == [self.FAILED]

    def test_two_items_on_one_address_are_told_apart(self):
        from datetime import timedelta
        now, told, window = self._now(), {}, timedelta(hours=24)
        first = {"title": "Sign in to My Nintendo", "url": "https://my.nintendo.com/missions", "status": "failed"}
        second = dict(first, title="Clear the Prologue.")
        assert main.drop_told_fails("nintendo", [first, second], told, now, window) == [first, second]
        assert main.drop_told_fails("nintendo", [first, second], told, now + timedelta(hours=1), window) == []

    def test_another_reason_store_or_game_is_told_at_once(self):
        from datetime import timedelta
        now, told, window = self._now(), {}, timedelta(hours=24)
        main.drop_told_fails("epic", [self.FAILED], told, now, window)
        other_reason = dict(self.FAILED, status="failed:captcha")
        # Two games can both read "Unknown"; the address tells them apart.
        other_game = dict(self.FAILED, url="https://store.epicgames.com/p/other")
        assert main.drop_told_fails("epic", [other_reason, other_game], told, now, window) == [other_reason, other_game]
        assert main.drop_told_fails("fab", [self.FAILED], told, now, window) == [self.FAILED]

    def test_the_record_survives_a_restart_and_forgets_what_is_past_the_window(self, tmp_path, monkeypatch):
        from datetime import timedelta
        monkeypatch.setattr(main.cfg, "_data_dir", tmp_path)
        now, window = self._now(), timedelta(hours=72)
        main.save_told_fails({"epic|A|failed": now.isoformat(), "epic|B|failed": (now - timedelta(hours=80)).isoformat(), "bad": "x"})
        assert main.load_told_fails(now, window) == {"epic|A|failed": now.isoformat()}
        (tmp_path / main.TOLD_FAILS_FILE).write_text("not json", encoding="utf-8")
        assert main.load_told_fails(now, window) == {}

    @pytest.mark.parametrize("status", ["failed:captcha", "failed:blocked", "failed:challenge", "failed:login", "failed:login-required"])
    def test_a_failure_that_needs_you_is_always_told(self, status):
        from datetime import timedelta
        now, told, window = self._now(), {}, timedelta(hours=168)
        needs_you = dict(self.FAILED, status=status)
        for hours in (0, 1, 12):
            assert main.drop_told_fails("epic", [needs_you], told, now + timedelta(hours=hours), window) == [needs_you]

    def test_zero_by_default_tells_every_failure(self):
        source = Path(main.__file__).read_text(encoding="utf-8")
        assert "told = load_told_fails(now, window) if cfg.notify_repeated_fails_hours > 0 else None" in source
        assert main.cfg.notify_repeated_fails_hours == 0


def test_failures_are_marked_told_only_after_the_summary_went_out():
    # A summary that never left (Discord down) must not quiet the same failure for the next hours.
    source = (Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")
    assert source.index("await notify(final_msg)") < source.index("save_told_fails(told)")
