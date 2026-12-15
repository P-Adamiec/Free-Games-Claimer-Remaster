"""AliExpress: a collect is confirmed by the check-in itself, and a click that was not confirmed is never called a bot flag (live 13.12)."""

import asyncio
from pathlib import Path

import pytest

import src.stores.aliexpress as aliexpress
from src.stores.aliexpress import collect_confirmed

SOURCE = (Path(__file__).resolve().parent.parent / "src" / "stores" / "aliexpress.py").read_text(encoding="utf-8")
# Live 13.12: day 1 of a new streak offered 10 coins, and a "+30 monet(y) Odbierz" offer stayed on the page after the click.
BEFORE = {"claimed": False, "btnText": "Odbierz", "earnText": None, "todayCoins": 10}


class TestWhatConfirmsACollect:
    def test_the_check_in_button_turning_into_earn_more_coins(self):
        after = {"claimed": False, "btnText": "Odbierz", "earnText": "Zdobądź więcej monet", "todayCoins": 10}
        assert "Zdobądź więcej monet" in collect_confirmed(BEFORE, after, None, 5133, 5133)

    def test_the_balance_growing(self):
        assert "5133 to 5143" in collect_confirmed(BEFORE, dict(BEFORE), None, 5133, 5143)

    def test_the_calendar_or_the_page_marking_today(self):
        assert collect_confirmed(BEFORE, dict(BEFORE), True, None, None)
        assert collect_confirmed(BEFORE, dict(BEFORE, claimed=True), None, None, None)

    def test_the_collect_button_gone(self):
        assert collect_confirmed(BEFORE, dict(BEFORE, btnText=None), None, None, None)

    @pytest.mark.parametrize("after,api,bal", [
        (dict(BEFORE), None, (5133, 5133)),
        (dict(BEFORE), False, (5133, None)),
        (dict(BEFORE), None, (None, 5200)),
        (dict(BEFORE, earnText="Zdobądź więcej monet"), None, (5133, 5133)),
        ({}, None, (5133, 5133)),
        ({"claimed": False, "btnText": None, "earnText": None, "todayCoins": None}, None, (5133, None)),
        ({"claimed": False, "btnText": None, "earnText": None, "todayCoins": 20, "todayOpen": True}, None, (5133, 5133)),
    ])
    def test_another_collect_button_alone_confirms_nothing(self, after, api, bal):
        # The last three: earn-more text that was already there, a page that could not be read, one that drew nothing.
        before = dict(BEFORE, earnText="Zdobądź więcej monet") if after.get("earnText") else BEFORE
        assert collect_confirmed(before, after, api, *bal) == ""


class _Collect(aliexpress.AliExpressClaimer):
    def __init__(self, reads, balances):
        super().__init__()
        self.reads, self.balances, self.reloaded = list(reads), list(balances), 0

    async def _human_pause(self, *args):
        return None

    async def _read_checkin_state(self):
        return self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]

    async def _wait_for_checkin_state(self, timeout=15):
        return await self._read_checkin_state()

    async def _read_coin_api(self):
        self._user_coins = self.balances.pop(0) if len(self.balances) > 1 else self.balances[0]

    class _Page:
        def __init__(self, owner):
            self.owner = owner

        async def reload(self, ignore_cache=True):
            self.owner.reloaded += 1


class TestConfirmingAfterTheClick:
    def _run(self, reads, balances):
        claimer = _Collect(reads, balances)
        claimer.page = _Collect._Page(claimer)
        return asyncio.run(claimer._confirm_collect(BEFORE, 5133)), claimer.reloaded

    def test_a_page_that_turns_late_is_read_again(self):
        late = dict(BEFORE, earnText="Zdobądź więcej monet")
        assert self._run([dict(BEFORE), late], [5133]) == (True, 0)

    def test_the_page_is_reloaded_once_before_giving_up(self):
        fresh = {"claimed": True, "btnText": None, "earnText": "Zdobądź więcej monet", "todayCoins": 10}
        assert self._run([dict(BEFORE), dict(BEFORE), dict(BEFORE), fresh], [5133]) == (True, 1)

    def test_nothing_confirming_after_the_reload_is_not_a_collect(self):
        assert self._run([dict(BEFORE)], [5133]) == (False, 1)


class TestNotABotFlag:
    def test_an_unconfirmed_click_has_its_own_message(self):
        clicked = SOURCE.split("could not be, is never a bot flag (live 13.12).", 1)[1].split("if state.get(\"btnText\"):", 1)[0]
        assert "bot flag" not in clicked.lower() and "not confirmed" in clicked

    def test_the_bot_flag_message_comes_only_after_it(self):
        assert SOURCE.index("is never a bot flag (live 13.12)") < SOURCE.index("Session flagged as low-trust")
        assert "if collect_ready:\n            # A full day's offer" in SOURCE
