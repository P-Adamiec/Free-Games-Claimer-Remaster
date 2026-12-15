"""My Nintendo (#94): reading the session and the sign-in screens, and the sign-in flow on stubs."""

import asyncio
from pathlib import Path

import pytest

import src.stores.nintendo as nintendo
from src.stores.nintendo import (LOGIN_HOST, STORE_HOST, NintendoClaimer, collect_finder, login_screen, parse_points,
                                 read_missions, ready_count, session_state)

SOURCE = (Path(__file__).resolve().parent.parent / "src" / "stores" / "nintendo.py").read_text(encoding="utf-8")


class TestTheSession:
    @pytest.mark.parametrize("state,expected", [
        # Live 7.12, signed out: the header and the page both carry a sign-in button.
        ({"host": STORE_HOST, "account": False, "signInButton": True}, "out"),
        # Live 8.12, signed in: the header carries your nickname.
        ({"host": STORE_HOST, "account": True, "signInButton": False}, "in"),
        # A page that shows neither says nothing (#116 went wrong on just that).
        ({"host": STORE_HOST, "account": False, "signInButton": False}, "unknown"),
        ({"host": LOGIN_HOST, "account": False, "signInButton": False}, "unknown"),
        ({}, "unknown"),
        (None, "unknown"),
    ])
    def test_only_your_nickname_or_a_sign_in_button_decides(self, state, expected):
        assert session_state(state) == expected


class TestTheSignInScreens:
    @pytest.mark.parametrize("state,expected", [
        ({"host": STORE_HOST}, "left"),
        ({"host": LOGIN_HOST, "form": True}, "form"),
        # Live 7.12: after the password a new browser gets "Email Address Verification".
        ({"host": LOGIN_HOST, "form": False, "code": True}, "code"),
        ({"host": LOGIN_HOST, "form": True, "error": True}, "rejected"),
        # A puzzle is read by the shared check: reCAPTCHA parks a frame off the page before any puzzle shows.
        ({"host": LOGIN_HOST, "form": True, "challenge": True}, "form"),
        ({"host": LOGIN_HOST}, "unknown"),
        ({}, "unknown"),
        (None, "unknown"),
    ])
    def test_each_screen_is_told_apart(self, state, expected):
        assert login_screen(state) == expected


class _Stub(NintendoClaimer):
    def __init__(self, sessions=(), outcome="ok", url="https://my.nintendo.com/"):
        super().__init__()
        self.sessions, self.outcome, self.url = list(sessions), outcome, url
        self.logins, self.waits, self.shots, self.checks = 0, [], [], []

    async def sleep(self, seconds):
        return None

    async def _is_logged_in(self):
        return self.sessions.pop(0) if self.sessions else False

    async def _do_login(self):
        self.logins += 1
        return self.outcome

    async def _current_url(self):
        return self.url

    async def take_screenshot(self, name, failed=True):
        self.shots.append(name)

    async def _count_check(self, store, reason=None, puzzle=None):
        self.checks.append(reason)

    async def _wait_for_vnc_login(self, check_fn, **kwargs):
        self.waits.append((kwargs.get("custom_msg") or "", await check_fn()))
        return False


@pytest.fixture
def creds(monkeypatch):
    monkeypatch.setattr(nintendo.cfg, "nintendo_email", "player@example.com")
    monkeypatch.setattr(nintendo.cfg, "nintendo_password", "secret")


class TestSigningIn:
    def test_a_valid_session_never_opens_the_sign_in(self, creds):
        stub = _Stub(sessions=[True])
        assert asyncio.run(stub._ensure_logged_in()) is True and stub.logins == 0

    def test_a_sign_in_that_lands_back_home_counts(self, creds):
        stub = _Stub(sessions=[False, True])
        assert asyncio.run(stub._ensure_logged_in()) is True and stub.logins == 1 and stub.waits == []

    def test_a_password_turned_down_is_not_tried_again(self, creds):
        stub = _Stub(outcome="rejected")
        assert asyncio.run(stub._ensure_logged_in()) is False
        assert stub.logins == 1 and stub.waits == [] and stub.shots == ["nintendo_login_rejected"]

    def test_the_e_mail_code_waits_for_you_with_its_own_title(self, creds):
        stub = _Stub(outcome="code", url="https://accounts.nintendo.com/login")
        assert asyncio.run(stub._ensure_logged_in()) is False
        message, _ = stub.waits[0]
        assert "Nintendo: code from your e-mail" in message

    def test_the_wait_does_not_read_the_session_on_the_sign_in_pages(self, creds):
        stub = _Stub(sessions=[False, True], outcome="code", url="https://accounts.nintendo.com/login")
        asyncio.run(stub._ensure_logged_in())
        # The second session read is still there: the check left the sign-in page alone.
        assert stub.waits[0][1] is False and stub.sessions == [True]

    def test_a_challenge_is_counted_and_handed_to_you(self, creds):
        stub = _Stub(outcome="challenge")
        asyncio.run(stub._ensure_logged_in())
        assert stub.checks == ["reCAPTCHA on Nintendo's sign-in"] and "login needs you" in stub.waits[0][0]

    def test_without_settings_it_waits_for_you(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "nintendo_email", None)
        monkeypatch.setattr(nintendo.cfg, "nintendo_password", None)
        stub = _Stub()
        asyncio.run(stub._ensure_logged_in())
        assert stub.logins == 0 and "login needs you" in stub.waits[0][0]


class TestTheFormIsTypedOnlyOnNintendosSite:
    def test_a_sign_in_that_opens_elsewhere_types_nothing(self, creds):
        claimer = NintendoClaimer.__new__(NintendoClaimer)
        typed = []

        async def click(finder, label):
            return True

        async def sleep(seconds):
            return None

        async def url():
            return "https://accounts.nintendo.com.evil.example/login"

        async def fill(selector, value, label):
            typed.append(label)
            return True

        claimer._click_like_a_hand, claimer.sleep, claimer._current_url, claimer._fill_field = click, sleep, url, fill
        assert asyncio.run(claimer._do_login()) == "failed" and typed == []

    def test_the_sign_in_page_is_reached_by_click_and_typed_key_by_key(self):
        assert "page.get(" not in SOURCE.split("async def _do_login", 1)[1]
        assert "send_keys" not in SOURCE and ".click()" not in SOURCE and "_fill_field" in SOURCE

    def test_the_entry_point_names_the_store(self, monkeypatch):
        async def run(self):
            return None
        monkeypatch.setattr(NintendoClaimer, "run", run)
        assert asyncio.run(nintendo.claim_nintendo())["store"] == "Nintendo"


# The Missions page as MISSIONS_JS read it on 8.12 (Collect points on the sign-in mission, the rest not finished).
MISSIONS_812 = {"path": "/missions", "points": "0", "missions": [
    {"title": "Sign in to My Nintendo", "points": "+100", "collect": True},
    {"title": "Set promotional e-mails to \"Receive from Nintendo\"", "points": "+50", "collect": False},
    {"title": "Clear the Prologue.", "points": "+10", "collect": False},
]}


class TestTheMissionsPage:
    @pytest.mark.parametrize("text,expected", [("+100", 100), ("1,250", 1250), ("1.250", 1250), ("1 250", 1250), ("0", 0),
                                               ("", None), (None, None), ("Your points", None)])
    def test_points_are_read_as_written(self, text, expected):
        assert parse_points(text) == expected

    def test_the_page_of_8_12_is_read(self):
        state = read_missions(MISSIONS_812)
        assert state["loaded"] is True and state["points"] == 0
        assert [(m["title"], m["points"], m["collect"]) for m in state["missions"] if m["collect"]] == [("Sign in to My Nintendo", 100, True)]

    @pytest.mark.parametrize("state", [None, {}, {"path": "/missions", "missions": []}, {"path": "/", "missions": MISSIONS_812["missions"]},
                                       {"path": "/missions", "missions": [None, "x", {"title": ""}]}])
    def test_a_page_not_drawn_yet_is_not_loaded(self, state):
        assert read_missions(state)["loaded"] is False

    def test_only_a_real_true_offers_a_collect(self):
        state = read_missions({"path": "/missions", "missions": [{"title": "A", "points": "+5", "collect": "yes"}]})
        assert state["missions"][0]["collect"] is False

    def test_the_button_is_found_by_its_missions_title(self):
        finder = collect_finder('Set promotional e-mails to "Receive from Nintendo"')
        assert "MissionItem_receiveButton" in finder and '\\"Receive from Nintendo\\"' in finder


class _Missions(NintendoClaimer):
    """The Missions page on a stub: each read hands back the next state."""

    def __init__(self, reads, click=True):
        super().__init__()
        self.reads, self.click, self.clicked, self.shots = list(reads), click, [], []

    async def sleep(self, seconds):
        return None

    async def _open_missions(self):
        return True

    async def _read_missions(self):
        return read_missions(self.reads.pop(0) if len(self.reads) > 1 else self.reads[0])

    async def _click_like_a_hand(self, finder, label):
        self.clicked.append(label)
        return self.click

    async def _page_brief(self):
        return ""

    async def take_screenshot(self, name, failed=True):
        self.shots.append(name)


COLLECTED = {"path": "/missions", "points": "100", "missions": [dict(MISSIONS_812["missions"][0], collect=False)] + MISSIONS_812["missions"][1:]}


class TestCollecting:
    def test_a_collect_counts_once_the_button_is_gone_and_the_points_grew(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        stub = _Missions([MISSIONS_812, MISSIONS_812, COLLECTED])
        asyncio.run(stub._collect())
        assert stub.notify_games == [{"title": "Sign in to My Nintendo (+100 Platinum Points)", "url": nintendo.URL_MISSIONS, "status": "claimed"}]
        assert stub.clicked == ["Nintendo: Collect points (Sign in to My Nintendo)"]

    def test_points_that_did_not_grow_are_not_a_collect(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        gone_but_same = dict(COLLECTED, points="0")
        stub = _Missions([MISSIONS_812, MISSIONS_812, gone_but_same])
        asyncio.run(stub._collect())
        assert stub.notify_games[0]["status"] == "failed:unconfirmed" and stub.shots == ["nintendo_collect_unconfirmed"]

    def test_a_button_the_mouse_could_not_press_fails(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        stub = _Missions([MISSIONS_812], click=False)
        asyncio.run(stub._collect())
        assert stub.notify_games[0]["status"] == "failed"

    def test_a_dry_run_presses_nothing(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", True)
        stub = _Missions([MISSIONS_812])
        asyncio.run(stub._collect())
        assert stub.clicked == [] and stub.notify_games[0]["status"] == "available (dry run)"

    def test_unfinished_missions_are_never_touched(self, monkeypatch):
        # The newsletter missions stay yours: only a Collect points button the page offers is pressed.
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        stub = _Missions([dict(MISSIONS_812, missions=MISSIONS_812["missions"][1:])])
        asyncio.run(stub._collect())
        assert stub.clicked == [] and stub.notify_games == []

    def test_missions_that_do_not_load_are_a_warning_not_a_crash(self, monkeypatch):
        stub = _Missions([{}])

        async def closed():
            return False
        stub._open_missions = closed
        asyncio.run(stub._collect())
        assert stub.shots == ["nintendo_missions"] and stub.notify_games == []

    def test_missions_are_reached_with_the_mouse_first(self):
        opening = SOURCE.split("async def _open_missions", 1)[1].split("async def _collect", 1)[0]
        assert opening.index("WELCOME_START") < opening.index("MISSIONS_LINK") < opening.index("page.get(URL_MISSIONS)")


class TestTheReviewOf9_12:
    """Cases from the review of 9.12: shared mission titles, a sign-in that comes straight back, a puzzle after the form."""

    TWO = {"path": "/missions", "points": "20", "missions": [
        {"title": "Clear the Prologue.", "points": "+10", "collect": True},
        {"title": "Clear the Prologue.", "points": "+10", "collect": True}]}

    def test_the_finder_skips_a_mission_already_collected(self):
        finder = collect_finder("Clear the Prologue.")
        assert ".filter(" in finder and "!b.disabled" in finder and "getClientRects" in finder

    def test_one_of_two_shared_titles_collected_counts(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        one_left = {"path": "/missions", "points": "30", "missions": [dict(self.TWO["missions"][0], collect=False), self.TWO["missions"][1]]}
        none_left = {"path": "/missions", "points": "40", "missions": [dict(m, collect=False) for m in self.TWO["missions"]]}
        stub = _Missions([self.TWO, self.TWO, one_left, one_left, none_left])
        asyncio.run(stub._collect())
        assert [g["status"] for g in stub.notify_games] == ["claimed", "claimed"]
        assert ready_count(read_missions(self.TWO), "Clear the Prologue.") == 2

    def test_a_sign_in_that_comes_straight_back_types_nothing(self, creds):
        claimer = NintendoClaimer.__new__(NintendoClaimer)
        typed = []

        async def click(finder, label):
            return True

        async def sleep(seconds):
            return None

        async def url():
            return "https://my.nintendo.com/"

        async def fill(selector, value, label):
            typed.append(label)
            return True

        claimer._click_like_a_hand, claimer.sleep, claimer._current_url, claimer._fill_field = click, sleep, url, fill
        assert asyncio.run(claimer._do_login()) == "ok" and typed == []

    @pytest.mark.parametrize("shown,expected", [(True, "challenge"), (False, "failed")])
    def test_a_puzzle_after_the_form_is_read_by_the_shared_check(self, shown, expected):
        claimer = NintendoClaimer.__new__(NintendoClaimer)

        async def sleep(seconds):
            return None

        async def url():
            return "https://accounts.nintendo.com/login"

        async def state(script):
            return {"host": LOGIN_HOST, "form": True, "code": False, "error": False}

        async def present():
            return shown

        claimer.sleep, claimer._current_url, claimer._evaluate_json, claimer._human_challenge_present = sleep, url, state, present
        assert asyncio.run(claimer._login_outcome()) == expected

    def test_the_read_waits_for_the_balance_too(self):
        claimer = NintendoClaimer.__new__(NintendoClaimer)
        reads = [dict(MISSIONS_812, points=""), MISSIONS_812]

        async def sleep(seconds):
            return None

        async def evaluate(script):
            return reads.pop(0) if len(reads) > 1 else reads[0]

        claimer.sleep, claimer._evaluate_json = sleep, evaluate
        assert asyncio.run(claimer._read_missions())["points"] == 0


class TestTheWindowAfterACollect:
    """Live 9.12: Collect points brought 0 -> 100, and a "You earned some points!" window with Redeem points covered the page."""

    def test_the_balance_confirms_a_collect_the_window_hides(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        covered = dict(MISSIONS_812, points="100")
        stub = _Missions([MISSIONS_812, covered])
        asyncio.run(stub._collect())
        assert stub.notify_games[0]["status"] == "claimed"

    def _closing(self, opens):
        claimer = NintendoClaimer.__new__(NintendoClaimer)
        done, reads = [], list(opens)

        async def sleep(seconds):
            return None

        async def overlay(script):
            return {"open": reads.pop(0) if reads else False, "cls": ["Modal"], "buttons": ["Redeem points"]}

        async def key(*args, **kwargs):
            done.append("Escape")

        async def click(x, y, *args):
            done.append("backdrop")

        async def hand(finder, label):
            done.append(f"hand: {label}")
            return True

        class Page:
            async def evaluate(self, script):
                return 1280

        claimer.sleep, claimer._evaluate_json, claimer._press_key, claimer._human_click = sleep, overlay, key, click
        claimer._click_like_a_hand, claimer.page = hand, Page()
        asyncio.run(claimer._close_overlay())
        return done

    def test_escape_closes_it_first(self):
        assert self._closing([True, False]) == ["Escape"]

    def test_the_dimmed_page_is_clicked_when_escape_does_not(self):
        assert self._closing([True, True, False]) == ["Escape", "backdrop"]

    def test_nothing_happens_without_a_window(self):
        assert self._closing([False]) == []

    def test_redeem_points_is_never_pressed(self):
        closing = SOURCE.split("async def _close_overlay", 1)[1].split("\n    # ----", 1)[0]
        assert "_click_like_a_hand" not in closing and "text_finder" not in closing


class TestRedeemPointsIsNeverPressed:
    """Live 9.12: after the first points the welcome's .startBtn read "Redeem points", and the bot pressed it as Start."""

    def test_only_a_button_that_reads_start_is_the_welcome(self):
        assert "/^start$/i.test(" in nintendo.WELCOME_START

    def test_the_window_with_another_button_counts_as_covering_the_page(self):
        assert ".startBtn" in nintendo.OVERLAY_JS and "!/^start$/i.test(" in nintendo.OVERLAY_JS

    def test_the_window_is_closed_before_each_collect(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        steps = []
        stub = _Missions([MISSIONS_812, dict(MISSIONS_812, points="100")])

        async def close():
            steps.append("close")

        async def click(finder, label):
            steps.append("click")
            return True
        stub._close_overlay, stub._click_like_a_hand = close, click
        asyncio.run(stub._collect())
        assert steps[:2] == ["close", "click"]

    def test_no_mission_or_sign_in_finder_aims_at_a_redeem_button(self):
        finders = [nintendo.WELCOME_START, nintendo.MISSIONS_LINK, nintendo.SIGN_IN_BUTTON, nintendo.LOGIN_SUBMIT, collect_finder("Any")]
        assert not any("redeem" in finder.lower() or "reward" in finder.lower() for finder in finders)

    def test_only_the_tutorial_presses_redeem(self):
        tutorial = SOURCE.split("async def _pass_tutorial", 1)[1].split("async def _tutorial_failed", 1)[0]
        assert SOURCE.count("REDEEM_BUTTON") == 2 and "REDEEM_BUTTON" in tutorial
        assert SOURCE.count("REWARD_WINDOW_BUTTON") == 2 and "REWARD_WINDOW_BUTTON" in tutorial


STEP2 = ["TutorialToast TutorialToast-step2 TutorialToast-reward_category_detail", "TutorialToast_steps"]
# Live 10.12: Redeem points > Tutorial reward holds one card, a Point Box for 50 Platinum Points, with a balance of 100.
CATEGORY_1012 = {"path": "/reward_categories/tutorial", "tutorial": STEP2, "points": "100",
                 "cards": [{"href": "/rewards/3aa901369af31f6e", "title": "Point Box", "cost": "50"}]}
REWARD_1012 = {"path": "/rewards/3aa901369af31f6e", "tutorial": STEP2, "points": "100", "cost": "50", "redeem": True, "inputs": 0, "windows": []}
POINT_BOX = {"href": "/rewards/3aa901369af31f6e", "title": "Point Box", "cost": 50}


class TestReadingTheTutorial:
    @pytest.mark.parametrize("classes,expected", [
        (["TutorialModal TutorialModal-step2"], "redeem"), (STEP2, "redeem"), (["TutorialModal TutorialModal-step1"], "other"),
        (["TutorialToast TutorialToast-step3"], "other"), ([], ""), ([""], ""), (True, ""), ("TutorialModal-step2", ""), (None, "")])
    def test_its_step_comes_from_the_class_not_the_language(self, classes, expected):
        assert nintendo.tutorial_step(classes) == expected

    def test_the_missions_page_reads_the_step(self):
        assert read_missions(dict(MISSIONS_812, tutorial=STEP2))["tutorial"] == "redeem"
        assert read_missions(dict(MISSIONS_812, tutorial=True))["tutorial"] == ""

    def test_the_point_box_of_10_12_is_chosen(self):
        assert nintendo.tutorial_reward(CATEGORY_1012, 100) == POINT_BOX

    @pytest.mark.parametrize("change,points", [
        ({"cards": [dict(CATEGORY_1012["cards"][0], cost="60")]}, 100),
        ({"cards": CATEGORY_1012["cards"] * 2}, 100),
        ({"cards": []}, 100),
        ({"path": "/reward_categories/nintendo_switch"}, 100),
        ({"tutorial": []}, 100),
        ({"cards": [dict(CATEGORY_1012["cards"][0], href="https://shop.example/rewards/1")]}, 100),
        ({"cards": [dict(CATEGORY_1012["cards"][0], cost="")]}, 100),
        ({}, 40),
        ({}, None),
    ])
    def test_anything_else_is_never_chosen(self, change, points):
        assert nintendo.tutorial_reward(dict(CATEGORY_1012, **change), points) is None

    def test_the_card_is_found_by_its_address(self):
        finder = nintendo.card_finder("/rewards/3aa901369af31f6e")
        assert "a.RewardItem_container" in finder and '"/rewards/3aa901369af31f6e"' in finder and "split('?')" in finder

    def test_the_reward_page_of_10_12_may_be_redeemed(self):
        assert nintendo.reward_problem(REWARD_1012, POINT_BOX, 100) == ""

    @pytest.mark.parametrize("change,points", [
        ({"path": "/rewards/another"}, 100), ({"cost": "45"}, 100), ({"cost": "80"}, 100), ({"cost": ""}, 100),
        ({"tutorial": []}, 100), ({"inputs": 2}, 100), ({"redeem": False}, 100), ({}, 30), ({}, None)])
    def test_a_page_that_differs_is_never_redeemed(self, change, points):
        assert nintendo.reward_problem(dict(REWARD_1012, **change), POINT_BOX, points)

    @pytest.mark.parametrize("change,expected", [
        ({"points": "50"}, True), ({"points": "130"}, True), ({"tutorial": []}, False),
        ({"tutorial": ["TutorialModal TutorialModal-step3"]}, True), ({}, False), ({"points": ""}, False)])
    def test_a_redeem_counts_once_the_balance_or_the_step_moved(self, change, expected):
        assert nintendo.reward_taken(dict(REWARD_1012, **change), 100) is expected

    def test_a_page_that_could_not_be_read_proves_nothing(self):
        assert nintendo.reward_taken({}, 100) is False and nintendo.reward_taken(None, 100) is False

    def test_the_rewards_own_window_is_answered(self):
        page = dict(REWARD_1012, windows=[{"cls": "Modal", "text": "Redeem 50 points for this reward?", "primary": True}])
        assert nintendo.window_to_answer(page) == "Redeem 50 points for this reward?"

    @pytest.mark.parametrize("change", [
        {"windows": [{"cls": "Modal", "text": "Pay €4.99", "primary": True}]},
        {"windows": [{"cls": "Modal", "text": "Enter your shipping address", "primary": True}]},
        {"windows": [{"cls": "Modal", "text": "OK", "primary": True}, {"cls": "Modal", "text": "Buy now", "primary": False}]},
        {"windows": [{"cls": "Modal", "text": "OK", "primary": True}], "inputs": 1},
        {"windows": [{"cls": "Modal", "text": "OK", "primary": True}], "path": "/reward_categories"},
        {"windows": [{"cls": "Modal", "text": "Close", "primary": False}]},
        {"windows": []},
    ])
    def test_a_window_about_money_details_or_elsewhere_is_not(self, change):
        assert nintendo.window_to_answer(dict(REWARD_1012, **change)) == ""


class _Tutorial(NintendoClaimer):
    """The tutorial's pages on a stub: the category page, then each reward page read in turn."""

    def __init__(self, rewards, category=CATEGORY_1012, fails=("Nintendo: tutorial window",), pressed_at=None):
        super().__init__()
        self.rewards, self.category, self.fails, self.pressed_at = list(rewards), category, set(fails), pressed_at
        self.clicked, self.shots, self.visited, self.saved = [], [], [], []

    async def sleep(self, seconds):
        return None

    async def _click_like_a_hand(self, finder, label):
        self.clicked.append(label)
        return label not in self.fails

    async def _evaluate_json(self, script):
        if script == nintendo.TUTORIAL_PAGE_JS:
            return self.category
        return self.rewards.pop(0) if len(self.rewards) > 1 else self.rewards[0]

    async def _page_brief(self):
        return ""

    async def _close_overlay(self):
        return None

    async def take_screenshot(self, name, failed=True):
        self.shots.append(name)

    async def _balance_at_redeem(self):
        return self.pressed_at

    async def _remember_redeem(self, title, balance, status):
        self.saved.append((title, balance, status))


ASKING = dict(REWARD_1012, windows=[{"cls": "RewardModal", "text": "Redeem 50 points?", "primary": True}])
SPENT = dict(REWARD_1012, points="50")


class TestPassingTheTutorial:
    """Owner, 10.12: the bot passes the one-time tutorial itself, redeeming only its Point Box of at most 50 points."""

    def test_the_point_box_is_redeemed_with_the_mouse_and_confirmed_by_the_balance(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        stub = _Tutorial([REWARD_1012, dict(SPENT, tutorial=[])])
        assert asyncio.run(stub._pass_tutorial(100)) is True
        assert stub.clicked == ["Nintendo: tutorial window", "Nintendo: Redeem points", "Nintendo: Tutorial reward",
                                "Nintendo: Point Box", "Nintendo: Redeem (Point Box)"]
        assert stub.notify_games == [{"title": "Point Box from the tutorial (-50 Platinum Points)", "url": nintendo.URL_HOME, "status": "claimed"}]
        assert stub.saved == [("Point Box", 100, "unknown"), ("Point Box", 100, "claimed")]
        assert stub.shots == ["nintendo_after_redeem_1"]

    def test_the_tutorial_windows_own_button_is_pressed_first(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        stub = _Tutorial([REWARD_1012, SPENT], fails=())
        assert asyncio.run(stub._pass_tutorial(100)) is True
        assert stub.clicked[:2] == ["Nintendo: tutorial window", "Nintendo: Redeem points"]
        assert "button" not in nintendo.TUTORIAL_WINDOW_BUTTON.split("querySelectorAll", 1)[1].split(")", 1)[0]

    def test_a_confirmation_window_is_answered_once(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        stub = _Tutorial([REWARD_1012, ASKING, ASKING, SPENT])
        assert asyncio.run(stub._pass_tutorial(100)) is True
        assert stub.clicked.count("Nintendo: the reward's window") == 1

    def test_a_window_the_mouse_missed_is_tried_on_the_next_read(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        stub = _Tutorial([REWARD_1012, ASKING, ASKING, SPENT], fails=("Nintendo: tutorial window", "Nintendo: the reward's window"))
        assert asyncio.run(stub._pass_tutorial(100)) is True
        assert stub.clicked.count("Nintendo: the reward's window") == 2

    def test_no_window_is_pressed_once_the_points_went(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        another = dict(SPENT, windows=[{"cls": "RewardModal", "text": "Redeem another reward", "primary": True}])
        stub = _Tutorial([REWARD_1012, another])
        assert asyncio.run(stub._pass_tutorial(100)) is True
        assert "Nintendo: the reward's window" not in stub.clicked

    def test_a_tip_that_only_vanished_is_not_a_redeem(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        stub = _Tutorial([REWARD_1012, dict(REWARD_1012, tutorial=[])])
        assert asyncio.run(stub._pass_tutorial(100)) is False
        assert stub.notify_games[0]["status"] == "failed" and stub.saved == [("Point Box", 100, "unknown")]

    def test_a_dry_run_stops_before_redeem(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", True)
        stub = _Tutorial([REWARD_1012])
        assert asyncio.run(stub._pass_tutorial(100)) is False
        assert "Nintendo: Redeem (Point Box)" not in stub.clicked and stub.notify_games[0]["status"] == "available (dry run)"
        assert stub.saved == []

    def test_a_dearer_reward_is_never_opened(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        stub = _Tutorial([REWARD_1012], category=dict(CATEGORY_1012, points="500", cards=[dict(CATEGORY_1012["cards"][0], cost="200")]))
        assert asyncio.run(stub._pass_tutorial(500)) is False
        assert stub.clicked[-1] == "Nintendo: Tutorial reward" and stub.shots == ["nintendo_tutorial"]
        assert stub.notify_games == [{"title": "My Nintendo tutorial reward", "url": nintendo.URL_HOME, "status": "failed"}]

    def test_the_balance_on_the_category_page_counts(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        stub = _Tutorial([REWARD_1012], category=dict(CATEGORY_1012, points="40"))
        assert asyncio.run(stub._pass_tutorial(100)) is False
        assert "Nintendo: Point Box" not in stub.clicked

    def test_a_reward_page_that_changed_its_price_is_not_redeemed(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        stub = _Tutorial([dict(REWARD_1012, cost="100")])
        assert asyncio.run(stub._pass_tutorial(100)) is False
        assert stub.clicked[-1] == "Nintendo: Point Box" and stub.notify_games[0]["status"] == "failed"

    def test_a_redeem_the_page_never_took_fails(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        stub = _Tutorial([REWARD_1012])
        assert asyncio.run(stub._pass_tutorial(100)) is False
        assert stub.clicked.count("Nintendo: Redeem (Point Box)") == 1 and stub.notify_games[0]["status"] == "failed"
        assert stub.shots[:4] == [f"nintendo_after_redeem_{n}" for n in range(1, 5)]

    def test_points_gone_since_an_earlier_redeem_stop_a_second_one(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        stub = _Tutorial([SPENT], category=dict(CATEGORY_1012, points="50"), pressed_at=100)
        assert asyncio.run(stub._pass_tutorial(50)) is False
        assert "Nintendo: Redeem (Point Box)" not in stub.clicked and stub.notify_games[0]["status"] == "failed"

    def test_an_earlier_redeem_that_spent_nothing_is_tried_again(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        stub = _Tutorial([REWARD_1012, SPENT], pressed_at=100)
        assert asyncio.run(stub._pass_tutorial(100)) is True

    def test_without_the_category_nothing_is_read(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        stub = _Tutorial([REWARD_1012], fails=("Nintendo: tutorial window", "Nintendo: Redeem points", "Nintendo: Tutorial reward"))

        class Page:
            async def get(self, url):
                stub.visited.append(url)
        stub.page = Page()
        assert asyncio.run(stub._pass_tutorial(100)) is False
        assert stub.visited == [nintendo.URL_REWARDS] and stub.notify_games[0]["status"] == "failed"


class TestTheRedeemIsRemembered:
    def _run(self, tmp_path, monkeypatch, steps):
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from src.core.database import Base

        async def run():
            engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'fgc.db'}")
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            monkeypatch.setattr(nintendo, "async_session", async_sessionmaker(engine, expire_on_commit=False))
            monkeypatch.setattr(nintendo.cfg, "nintendo_email", "player@example.com")
            claimer = NintendoClaimer()
            seen = [await step(claimer) for step in steps]
            await engine.dispose()
            return seen

        return asyncio.run(run())

    def test_nothing_is_saved_before_the_first_redeem(self, tmp_path, monkeypatch):
        assert self._run(tmp_path, monkeypatch, [lambda c: c._balance_at_redeem()]) == [None]

    def test_the_balance_before_redeem_is_kept_for_later_runs(self, tmp_path, monkeypatch):
        seen = self._run(tmp_path, monkeypatch, [
            lambda c: c._remember_redeem("Point Box", 100, "unknown"),
            lambda c: c._remember_redeem("Point Box", 100, "claimed"),
            lambda c: c._balance_at_redeem()])
        assert seen[-1] == 100


class TestTheTutorialOfANewAccount:
    """Live 9.12: the tutorial dims Missions and points at Redeem points until its Tutorial reward is picked."""

    def _stub(self, passed, reads):
        stub = _Missions(reads)
        calls = []

        async def tutorial(points):
            calls.append(points)
            return passed
        stub._pass_tutorial, stub.calls = tutorial, calls
        return stub

    def test_the_bot_passes_it_then_collects(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        waiting = dict(MISSIONS_812, points="100", tutorial=STEP2)
        after = dict(MISSIONS_812, points="50")
        stub = self._stub(True, [waiting, after, after, dict(after, points="150")])
        asyncio.run(stub._collect())
        assert stub.calls == [100] and stub.clicked == ["Nintendo: Collect points (Sign in to My Nintendo)"]
        assert stub.notify_games[0]["status"] == "claimed"

    def test_missions_stay_untouched_when_it_could_not_be_passed(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        stub = self._stub(False, [dict(MISSIONS_812, points="100", tutorial=STEP2)])
        asyncio.run(stub._collect())
        assert stub.calls == [100] and stub.clicked == []

    def test_another_step_of_the_tutorial_leaves_the_missions_to_collect(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        stub = self._stub(True, [dict(MISSIONS_812, tutorial=["TutorialToast TutorialToast-step1"]), dict(MISSIONS_812, points="100")])
        asyncio.run(stub._collect())
        assert stub.calls == [] and stub.notify_games[0]["status"] == "claimed"

    def test_nothing_waits_for_you(self, monkeypatch):
        from src.core import run_state
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        run_state.reset_run_state()
        asyncio.run(self._stub(False, [dict(MISSIONS_812, points="100", tutorial=STEP2)])._collect())
        assert run_state.waiting_for_you() == {}
        assert not hasattr(run_state, "TUTORIAL")

    def test_a_page_covered_by_the_tutorial_is_passed_before_the_missions_are_judged(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        stub = self._stub(True, [{"path": "/missions", "points": "100", "tutorial": STEP2, "missions": []}, dict(MISSIONS_812, points="50"),
                                 dict(MISSIONS_812, points="150")])
        opened = []

        async def missions():
            opened.append(True)
            return len(opened) > 1
        stub._open_missions = missions
        asyncio.run(stub._collect())
        assert stub.calls == [100] and stub.notify_games[0]["status"] == "claimed" and stub.shots == []

    def test_the_first_points_bring_the_tutorial_and_the_rest_follow_it(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        both = [{"title": "Sign in to My Nintendo", "points": "+100", "collect": True}, {"title": "Clear the Prologue.", "points": "+10", "collect": True}]
        first_done = [dict(both[0], collect=False), both[1]]
        stub = self._stub(True, [
            {"path": "/missions", "points": "0", "missions": both},
            {"path": "/missions", "points": "100", "missions": first_done},
            {"path": "/missions", "points": "100", "missions": first_done, "tutorial": STEP2},
            {"path": "/missions", "points": "50", "missions": first_done},
            {"path": "/missions", "points": "60", "missions": [dict(m, collect=False) for m in both]},
        ])
        asyncio.run(stub._collect())
        assert stub.calls == [100] and [g["status"] for g in stub.notify_games] == ["claimed", "claimed"]

    def test_the_tutorial_is_tried_once_per_run(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        waiting = dict(MISSIONS_812, points="100", tutorial=STEP2)
        stub = self._stub(True, [waiting])
        asyncio.run(stub._collect())
        assert stub.calls == [100] and stub.clicked == [] and stub.shots == ["nintendo_tutorial"]


GIFT_1512 = {"title": "Points collected!", "text": "Points collected! Collect the My Nintendo sign-in bonus (weekly) + 30 OK"}


class TestTheWeeklySignInBonus:
    """Live 15.12: the gift on the home page's Mii scene collected +30 with one click and showed "Points collected!"."""

    def test_the_window_of_15_12_is_read(self):
        assert nintendo.read_gifts(GIFT_1512) == [{"title": "Collect the My Nintendo sign-in bonus (weekly)", "points": 30}]

    def test_two_gifts_are_two_entries(self):
        two = {"title": "Points collected!", "text": "Points collected! First + 30 Second + 10 OK"}
        assert nintendo.read_gifts(two) == [{"title": "First", "points": 30}, {"title": "Second", "points": 10}]

    @pytest.mark.parametrize("window", [{}, None, {"title": "", "text": "x + 3"}, {"title": "Points collected!", "text": "Points collected! OK"}])
    def test_no_window_is_no_gift(self, window):
        assert nintendo.read_gifts(window) == []

    def _stub(self, monkeypatch, shown=True, windows=(GIFT_1512,), click=True, dryrun=False):
        monkeypatch.setattr(nintendo.cfg, "dryrun", dryrun)
        claimer, clicked, shots, reads = NintendoClaimer(), [], [], list(windows)

        async def evaluate(script):
            if script == nintendo.PRESENT_JS:
                return {"shown": shown}
            return reads.pop(0) if len(reads) > 1 else (reads[0] if reads else {})

        async def hand(finder, label):
            if label == "Nintendo: welcome Start":
                return False
            clicked.append(label)
            return click

        async def sleep(seconds):
            return None

        async def shot(name, failed=True):
            shots.append(name)
        claimer._evaluate_json, claimer._click_like_a_hand, claimer.sleep, claimer.take_screenshot = evaluate, hand, sleep, shot
        asyncio.run(claimer._collect_present())
        return claimer.notify_games, clicked, shots

    def test_the_gift_is_pressed_and_counted_from_nintendos_window(self, monkeypatch):
        games, clicked, _ = self._stub(monkeypatch)
        assert clicked == ["Nintendo: sign-in bonus gift", "Nintendo: OK"]
        assert games == [{"title": "Collect the My Nintendo sign-in bonus (weekly) (+30 Platinum Points)", "url": nintendo.URL_HOME, "status": "claimed"}]

    def test_no_gift_means_nothing_to_do(self, monkeypatch):
        assert self._stub(monkeypatch, shown=False) == ([], [], [])

    def test_a_dry_run_presses_nothing(self, monkeypatch):
        games, clicked, _ = self._stub(monkeypatch, dryrun=True)
        assert clicked == [] and games[0]["status"] == "available (dry run)"

    def test_a_gift_the_mouse_could_not_press_fails(self, monkeypatch):
        games, _, shots = self._stub(monkeypatch, click=False)
        assert games[0]["status"] == "failed" and shots == ["nintendo_present"]

    def test_a_press_nintendo_did_not_answer_is_unconfirmed(self, monkeypatch):
        games, clicked, shots = self._stub(monkeypatch, windows=({},))
        assert games[0]["status"] == "failed:unconfirmed" and shots == ["nintendo_present_unconfirmed"] and "Nintendo: OK" not in clicked

    def test_the_gift_comes_before_the_missions(self):
        body = SOURCE.split("async def run(self)", 1)[1].split("async def _evaluate_json", 1)[0]
        assert body.index("_collect_present()") < body.index("self._collect()")

    def test_the_first_visit_welcome_is_passed_before_the_gift(self):
        present = SOURCE.split("async def _collect_present", 1)[1].split("async def ", 1)[0]
        assert present.index("WELCOME_START") < present.index("PRESENT_JS")


class _AccountSteps(NintendoClaimer):
    """Home, Mii Studio and the e-mail settings on a stub: evaluate answers by script, clicks are recorded."""

    def __init__(self, unset=(True, False), mii_state=None, urls=(), email=(), fail=()):
        super().__init__()
        self.unset, self.mii_state, self.urls = list(unset), mii_state or {"host": nintendo.MII_HOST, "tile": True}, list(urls)
        self.email, self.fail, self.clicked, self.shots, self.visited = list(email), set(fail), [], [], []
        outer = self

        class Page:
            async def get(self, url):
                outer.visited.append(url)
        self.page = Page()

    async def sleep(self, seconds):
        return None

    async def _evaluate_json(self, script):
        if script == nintendo.MII_STATE_JS:
            return self.mii_state
        if script == nintendo.EMAIL_JS:
            return self.email.pop(0) if len(self.email) > 1 else self.email[0]
        return {"unset": self.unset.pop(0) if len(self.unset) > 1 else self.unset[0]}

    async def _current_url(self):
        return self.urls.pop(0) if len(self.urls) > 1 else (self.urls[0] if self.urls else "")

    async def _click_like_a_hand(self, finder, label):
        self.clicked.append(label)
        return label not in self.fail

    async def take_screenshot(self, name, failed=True):
        self.shots.append(name)

    due = True
    remembered = None

    async def _email_due(self, wanted):
        return self.due

    async def _remember_email(self, wanted):
        self.remembered = wanted


MII_URLS = ["https://studio.mii.nintendo.com/?client_id=x", "https://studio.mii.nintendo.com/miis/1/export?client_id=x"]


class TestTheAccountsMii:
    """Live 15.12: Set a Mii, Mii Studio, a saved Mii's tile, Select this Mii, then Yes on its own page."""

    def test_a_saved_mii_is_selected_and_confirmed(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        monkeypatch.setattr(nintendo.cfg, "nintendo_set_mii", True)
        stub = _AccountSteps(urls=MII_URLS)
        asyncio.run(stub._set_mii())
        assert stub.clicked == ["Nintendo: Set a Mii", "Nintendo: your Mii", "Nintendo: Select this Mii", "Nintendo: Yes, use this Mii"]
        assert stub.shots == []

    def test_an_account_without_a_mii_gets_a_new_one_first(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        monkeypatch.setattr(nintendo.cfg, "nintendo_set_mii", True)
        stub = _AccountSteps(mii_state={"host": nintendo.MII_HOST, "tile": False, "create": True}, urls=MII_URLS)
        asyncio.run(stub._set_mii())
        assert stub.clicked[1:5] == ["Nintendo: Create new Mii", "Nintendo: Mii style", "Nintendo: Finish", "Nintendo: Save"]
        assert stub.clicked[-1] == "Nintendo: Yes, use this Mii"

    def test_yes_is_pressed_only_on_the_page_that_asks(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        monkeypatch.setattr(nintendo.cfg, "nintendo_set_mii", True)
        stub = _AccountSteps(urls=["https://studio.mii.nintendo.com/?client_id=x"])
        asyncio.run(stub._set_mii())
        assert "Nintendo: Yes, use this Mii" not in stub.clicked and stub.shots == ["nintendo_mii"]

    @pytest.mark.parametrize("change", [{"set_mii": False}, {"dryrun": True}, {"has_mii": True}])
    def test_nothing_is_pressed_when_not_needed(self, monkeypatch, change):
        monkeypatch.setattr(nintendo.cfg, "dryrun", change.get("dryrun", False))
        monkeypatch.setattr(nintendo.cfg, "nintendo_set_mii", change.get("set_mii", True))
        stub = _AccountSteps(unset=[not change.get("has_mii", False)], urls=MII_URLS)
        asyncio.run(stub._set_mii())
        assert stub.clicked == []

    def test_a_home_that_still_asks_is_a_warning(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "dryrun", False)
        monkeypatch.setattr(nintendo.cfg, "nintendo_set_mii", True)
        stub = _AccountSteps(unset=[True, True], urls=MII_URLS)
        asyncio.run(stub._set_mii())
        assert stub.shots == ["nintendo_mii"]

    def test_back_is_never_pressed_since_it_signs_you_out(self):
        finders = [nintendo.MII_UNSET, nintendo.MII_TILE, nintendo.MII_CREATE, nintendo.MII_FINISH, nintendo.MII_SAVE, nintendo.MII_SELECT, nintendo.MII_YES]
        assert not any("back" in f.lower() or "logout" in f.lower() or "erase" in f.lower() for f in finders)


class TestPromotionalEmails:
    """Live 15.12: Nintendo Account > Privacy and Other Settings > E-mails from Nintendo, one switch that saves itself."""

    ON = {"path": "/email/opt_in", "found": True, "on": True, "dialogs": []}
    OFF = dict(ON, on=False)

    def _run(self, monkeypatch, wanted, email, fail=(), dryrun=False):
        monkeypatch.setattr(nintendo.cfg, "nintendo_newsletter", wanted)
        monkeypatch.setattr(nintendo.cfg, "dryrun", dryrun)
        stub = _AccountSteps(urls=["https://accounts.nintendo.com/privacy"], email=email, fail=fail)
        asyncio.run(stub._email_choice())
        return stub

    def test_unset_leaves_them_alone(self, monkeypatch):
        stub = self._run(monkeypatch, None, [self.ON])
        assert stub.clicked == [] and stub.visited == []

    @pytest.mark.parametrize("wanted,before,after,word", [(False, "ON", "OFF", "off"), (True, "OFF", "ON", "on")])
    def test_the_switch_is_turned_and_read_back(self, monkeypatch, wanted, before, after, word):
        stub = self._run(monkeypatch, wanted, [getattr(self, before), getattr(self, after)])
        assert stub.clicked == ["Nintendo: E-mails from Nintendo", f"Nintendo: promotional e-mails {word}"] and stub.shots == []

    def test_already_as_set_is_left_alone_and_noted(self, monkeypatch):
        stub = self._run(monkeypatch, True, [self.ON])
        assert stub.clicked == ["Nintendo: E-mails from Nintendo"] and stub.remembered is True

    def test_account_settings_are_not_opened_every_run(self, monkeypatch):
        monkeypatch.setattr(nintendo.cfg, "nintendo_newsletter", False)
        stub = _AccountSteps(urls=["https://accounts.nintendo.com/privacy"], email=[self.ON])
        stub.due = False
        asyncio.run(stub._email_choice())
        assert stub.visited == [] and stub.clicked == []

    def test_a_dry_run_reads_but_never_turns_it(self, monkeypatch):
        stub = self._run(monkeypatch, False, [self.ON], dryrun=True)
        assert stub.clicked == ["Nintendo: E-mails from Nintendo"] and stub.notify_games[0]["status"] == "available (dry run)"

    def test_a_switch_that_did_not_stay_is_a_warning(self, monkeypatch):
        stub = self._run(monkeypatch, False, [self.ON])
        assert stub.shots == ["nintendo_email"]

    def test_the_survey_switch_is_never_touched(self):
        assert "dealsOptedIn" in nintendo.EMAIL_SWITCH and "survey" not in nintendo.EMAIL_SWITCH

    def test_the_setting_reads_three_ways(self, monkeypatch):
        from src.core import config
        for raw, expected in (("true", True), ("false", False), ("", None), ("yes", True), ("0", False), ("on", None), ("maybe", None)):
            monkeypatch.setenv("NINTENDO_NEWSLETTER", raw)
            assert config._choice("NINTENDO_NEWSLETTER") is expected



class TestTheEmailVisitIsRemembered:
    def test_a_look_waits_recheck_days_unless_the_setting_changed(self, tmp_path, monkeypatch):
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from src.core.database import Base

        async def run():
            engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'fgc.db'}")
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            monkeypatch.setattr(nintendo, "async_session", async_sessionmaker(engine, expire_on_commit=False))
            monkeypatch.setattr(nintendo.cfg, "nintendo_email", "player@example.com")
            claimer = NintendoClaimer()
            first = await claimer._email_due(True)
            await claimer._remember_email(True)
            again, changed = await claimer._email_due(True), await claimer._email_due(False)
            await engine.dispose()
            return first, again, changed

        assert asyncio.run(run()) == (True, False, True)
