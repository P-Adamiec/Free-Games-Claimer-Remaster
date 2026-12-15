"""The summary filter decides what reaches Discord/Apprise.

The filter is read out of main.py itself, so these tests fail if the real
expression changes, they can't drift into testing a copy.
"""

import re
from pathlib import Path

import pytest

MAIN_PY = Path(__file__).resolve().parent.parent / "main.py"

GAMES = [
    {"title": "Claimed", "url": "", "status": "claimed"},
    {"title": "Owned", "url": "", "status": "existed"},
    {"title": "Checked in", "url": "", "status": "already claimed today ✨"},
    {"title": "F2P", "url": "", "status": "skipped:f2p"},
    {"title": "Missing base", "url": "", "status": "failed:missing_base"},
    {"title": "Missing base again", "url": "", "status": "skipped:missing_base"},
    {"title": "Broken", "url": "", "status": "failed"},
    {"title": "Dry", "url": "", "status": "available (dry run)"},
    {"title": "Download once", "url": "", "status": "download only, nothing to claim 📥"},
    {"title": "Download again", "url": "", "status": "skipped:download-only"},
    {"title": "Flagged", "url": "", "status": "failed, only 1 coin(s) offered (bot flag), collect in the app today 🚫"},
    {"title": "GOG refused", "url": "", "status": "failed: Giveaway is over"},
]

FAILURES = {"Missing base", "Broken", "Flagged", "GOG refused"}


class _Cfg:
    """Same defaults as src/core/config.py."""

    def __init__(self, fails=True, owned=False, missing_base=True, download_only=True):
        self.notify_claim_fails = fails
        self.notify_already_claimed = owned
        self.notify_missing_base = missing_base
        self.notify_download_only = download_only


@pytest.fixture(scope="module")
def summary_filter():
    src = MAIN_PY.read_text(encoding="utf-8")
    match = re.search(r"relevant_games = \[(.*?)\n\s*\]", src, re.S)
    assert match, "could not find the summary filter in main.py"
    expr = "[" + match.group(1) + "]"

    def run(cfg):
        # Pass the names as globals: before Python 3.12 a comprehension body cannot
        # see eval()'s locals, which made this test pass on 3.12 and fail on the
        # container's 3.11.
        scope = {
            "cfg": cfg,
            "keep_owned": cfg.notify_already_claimed,
            "result": {"games": GAMES},
        }
        return [g["title"] for g in eval(expr, scope)]  # noqa: S307 - the expression comes from our own source

    return run


def test_defaults_show_changes_and_failures(summary_filter):
    assert set(summary_filter(_Cfg())) == {"Claimed", "Dry", "Download once"} | FAILURES


def test_claim_fails_can_be_switched_off(summary_filter):
    # AliExpress and GOG used to write failures without the word, so they stayed whatever you set.
    assert summary_filter(_Cfg(fails=False)) == ["Claimed", "Dry", "Download once"]


def test_already_claimed_can_be_switched_on(summary_filter):
    titles = summary_filter(_Cfg(fails=False, owned=True))
    assert "Owned" in titles and "Checked in" in titles and "F2P" in titles
    assert "Broken" not in titles


def test_a_download_only_giveaway_is_reported_once(summary_filter):
    # Itch.io hands some giveaways out as a file with no way to claim them onto the
    # account. Worth saying once, not on every run for the rest of time.
    titles = summary_filter(_Cfg())
    assert "Download once" in titles
    assert "Download again" not in titles
    assert "Download again" in summary_filter(_Cfg(owned=True))


def test_both_switches_on_show_everything(summary_filter):
    # Except a DLC already reported as missing its base game (#78): told once, then weeks later.
    assert set(summary_filter(_Cfg(fails=True, owned=True))) == {g["title"] for g in GAMES} - {"Missing base again"}


def test_dry_run_entries_are_never_filtered_out(summary_filter):
    for cfg in (_Cfg(), _Cfg(fails=False), _Cfg(owned=True), _Cfg(False, True)):
        assert "Dry" in summary_filter(cfg)


def test_entries_without_status_are_dropped(summary_filter):
    global GAMES
    original = GAMES
    try:
        GAMES = original + [{"title": "No status", "url": ""}]
        assert "No status" not in summary_filter(_Cfg(True, True))
    finally:
        GAMES = original


class TestTheRepeatingOutcomesCanBeSilenced:
    """Three outcomes come back every run and the user cannot act on any of them."""

    def test_a_missing_base_game_goes_while_other_failures_stay(self, summary_filter):
        # e-magon's case: NOTIFY_CLAIM_FAILS on, but the same DLC every single run.
        assert "Missing base" in summary_filter(_Cfg(fails=True))

        without = summary_filter(_Cfg(fails=True, missing_base=False))
        assert "Missing base" not in without
        assert "Broken" in without

    def test_a_missing_base_game_told_before_stays_out_until_weeks_later(self, summary_filter):
        # #78: the first run tells you, the next ones park it under "skipped" until three weeks have passed.
        assert "Missing base again" not in summary_filter(_Cfg())
        assert "Missing base again" not in summary_filter(_Cfg(owned=True, missing_base=False))
        # Showing skipped items must not bring it back every run, nor the other way round with failures off.
        assert "Missing base again" not in summary_filter(_Cfg(owned=True))
        assert not {"Missing base", "Missing base again"} & set(summary_filter(_Cfg(fails=False, owned=True)))

    def test_a_download_only_giveaway_can_be_silenced_from_the_first_run(self, summary_filter):
        assert "Download once" in summary_filter(_Cfg())
        assert "Download once" not in summary_filter(_Cfg(download_only=False))

    def test_each_switch_minds_its_own_business(self, summary_filter):
        titles = summary_filter(_Cfg(fails=True, owned=True, missing_base=False))
        assert "Missing base" not in titles
        for other in ("Download once", "Download again", "Broken", "Owned"):
            assert other in titles


class TestWhatNeededYou:
    """A store that waited for you and gave up has to say so somewhere you will see it."""

    SOURCE = MAIN_PY.read_text(encoding="utf-8")
    LINE = next(line for line in SOURCE.splitlines() if line.strip().startswith("stuck = "))
    AFTER = SOURCE.split(LINE, 1)[1][:400]

    def test_the_section_is_built_from_the_run_state(self):
        assert "waiting_for_you()" in self.LINE

    def test_a_silenced_store_stays_out_of_it(self):
        assert "cfg.store_notify_enabled(name)" in self.LINE

    def test_it_is_silent_when_nothing_waited(self):
        assert "if stuck:" in self.AFTER

    def test_it_says_the_store_by_its_name_and_what_waits(self):
        # "Epic Games: a captcha was not solved, so 3 games wait for the next run."
        assert "_KEY_TO_DISPLAY.get(name" in self.AFTER and "describe_wait(why, count, item, [markdown_safe(n) for n in names.get((name, why, item), [])])" in self.AFTER

    def test_every_store_has_the_name_notifications_use(self):
        import main
        assert main._KEY_TO_DISPLAY["epic"] == "Epic Games" and main._KEY_TO_DISPLAY["prime"] == "Prime Gaming"
        assert main._KEY_TO_DISPLAY["itchio"] == "Itch.io" and main._KEY_TO_DISPLAY["legacygames"] == "Legacy Games"

    def test_it_is_not_filtered_like_a_game(self):
        # "skipped" in a game status is dropped by default, so this line is its own section.
        assert self.SOURCE.index(self.LINE) > self.SOURCE.index("relevant_games = [")

    def test_every_run_starts_without_yesterdays_note(self):
        assert "reset_run_state()" in self.SOURCE


class TestNeededYouArrivesWithoutGames:
    """Audit: Prime with a sign-in nobody finished returns no games, and the summary used to stay silent."""

    SOURCE = MAIN_PY.read_text(encoding="utf-8")

    def test_the_summary_is_built_when_only_a_store_waited(self):
        assert "if cfg.notify_summary and (aggregated_results or waiting_for_you() or booked()):" in self.SOURCE


class TestTheRunBannerNamesEverySite:
    """Logs, 20.10: the sites GamerPower claims showed as "fanatical, indiegala, itchio" in the run's first line."""

    def test_sites_go_through_their_display_names(self):
        banner = MAIN_PY.read_text(encoding="utf-8").split("Starting claiming run", 1)[1][:200]
        assert "_KEY_TO_DISPLAY.get(k, k) for k in sides" in banner


class TestHidingEntriesByPattern:
    """#114: NOTIFY_HIDE_PATTERN leaves out the summary entries it matches, one by one, and keeps the rest."""

    UNKNOWN = {"title": "Unknown", "url": "https://store.epicgames.com/p/contractor-the-clean-up-part-ii-1b1b57", "status": "failed"}
    CLAIMED = {"title": "Zi", "url": "https://store.epicgames.com/p/zi", "status": "claimed"}
    CAPTCHA = {"title": "Unknown", "url": "https://store.epicgames.com/p/julai", "status": "failed:captcha"}
    LOGIN = {"title": "Unknown", "url": "", "status": "login needed"}

    def _summary(self, monkeypatch, pattern, games):
        import main
        monkeypatch.setattr(main.cfg, "notify_hide_pattern", pattern)
        return main.summary_games({"store": "Epic Games", "games": games})

    def test_the_example_from_the_issue_hides_only_that_entry(self, monkeypatch):
        assert self._summary(monkeypatch, r"^\[Unknown\]", [self.UNKNOWN, self.CLAIMED]) == [self.CLAIMED]

    def test_it_is_matched_against_the_entry_as_the_summary_shows_it(self):
        import main
        assert main.entry_text(self.UNKNOWN) == "[Unknown](https://store.epicgames.com/p/contractor-the-clean-up-part-ii-1b1b57): failed"
        assert main.entry_text({}) == "[Unknown](): ?"
        assert main.entry_text({"title": "", "url": "u", "status": "failed"}) == "[](u): failed"

    @pytest.mark.parametrize("pattern", [r"contractor", r": failed$", r"(?i)^\[unknown\]", r"Zi|Unknown"])
    def test_any_part_of_the_entry_can_be_matched(self, monkeypatch, pattern):
        assert self.UNKNOWN not in self._summary(monkeypatch, pattern, [self.UNKNOWN])

    def test_what_needs_you_always_shows(self, monkeypatch):
        assert self._summary(monkeypatch, r"^\[Unknown\]", [self.UNKNOWN, self.CAPTCHA, self.LOGIN]) == [self.CAPTCHA, self.LOGIN]

    @pytest.mark.parametrize("pattern", ["", "[Unknown", "(?P<x", "a{99999999999}", "(" * 5000 + ")" * 5000])
    def test_an_empty_or_broken_pattern_hides_nothing(self, monkeypatch, pattern):
        assert self._summary(monkeypatch, pattern, [self.UNKNOWN, self.CLAIMED]) == [self.UNKNOWN, self.CLAIMED]

    def test_a_broken_pattern_is_named_at_startup(self, monkeypatch):
        from src.core import config as config_module
        monkeypatch.setenv("NOTIFY_HIDE_PATTERN", "[Unknown")
        assert "NOTIFY_HIDE_PATTERN is not a valid regular expression, so no summary entry is hidden." in config_module.settings_warnings()
        monkeypatch.setenv("NOTIFY_HIDE_PATTERN", "a{99999999999}")
        assert any("NOTIFY_HIDE_PATTERN" in line for line in config_module.settings_warnings())
        monkeypatch.setenv("NOTIFY_HIDE_PATTERN", r"^\[Unknown\]")
        assert not any("NOTIFY_HIDE_PATTERN" in line for line in config_module.settings_warnings())

    def test_the_other_switches_still_apply_first(self, monkeypatch):
        import main
        monkeypatch.setattr(main.cfg, "notify_claim_fails", False)
        assert self._summary(monkeypatch, r"^\[Zi\]", [self.UNKNOWN, self.CLAIMED]) == []
