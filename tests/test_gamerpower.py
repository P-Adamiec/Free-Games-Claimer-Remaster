"""GamerPower routing and type filtering.

The instructions fallback used to be dead code because `run()` never carried the
field, so every giveaway whose URL hid its destination landed in "unknown".
"""

import asyncio
import inspect
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.core.selection import reset_active_stores, set_active_stores
from src.stores.gamerpower import (COVERED_ELSEWHERE, FAN_GIVEAWAY_JS, FAN_MAIN_FINDER, FAN_PAY_FINDER,
                                   FAN_NEWSLETTER_JS, FAN_ORDER_JS, FAN_ORDERS_JS, FAN_REVEAL_JS, FAN_UNSUBSCRIBE_JS,
                                   GamerPowerClaimer, classify_target, download_only_status, fanatical_game_id,
                                   fanatical_item_is_steam, fanatical_page, fanatical_price, fanatical_receipt_authorised,
                                   fanatical_receipt_order,
                                   counts_as_done, fanatical_next_step, fanatical_should_unsubscribe,
                                   find_fanatical_item, is_product_page,
                                   dlc_store_guess, dlc_wanted, is_wanted, itch_game_id, login_help_message, needs_otp,
                                   route_is_fresh, steam_key_in, takes_dlc, title_key, wanted_types)


class TestRoutingByHost:
    @pytest.mark.parametrize("url,expected", [
        ("https://store.steampowered.com/app/123/Some_Game/", "steam"),
        ("https://store.epicgames.com/en-US/p/some-game", "epic"),
        ("https://www.gog.com/en/game/some_game", "gog"),
        ("https://www.fanatical.com/en/game/some-game", "fanatical"),
        ("https://www.alienwarearena.com/ucf/show/123", "alienware"),
        ("https://some-dev.itch.io/some-game", "itchio"),
        ("https://www.indiegala.com/giveaway/some-game", "indiegala"),
        ("https://www.ubisoft.com/en-us/games/some-game", "ubisoft"),
    ])
    def test_known_stores(self, url, expected):
        assert classify_target(url) == expected

    @pytest.mark.parametrize("url", [
        "https://gog.com.evil.tld/free-game",
        "https://evil-fanatical.com/giveaway",
        "https://itch.io.attacker.tld/game",
        "https://notindiegala.com/giveaway",
        "https://ubisoft.com.evil.tld/free",
        "https://store.steampowered.com.phish.tld/app/1",
    ])
    def test_lookalike_hosts_are_never_a_store(self, url):
        # The old code did `"gog.com" in url`, which every one of these satisfies.
        assert classify_target(url) == "unknown"

    @pytest.mark.parametrize("url", ["", "not a url", "https://example.com/x"])
    def test_unrelated_input(self, url):
        assert classify_target(url) == "unknown"


class TestRoutingByInstructions:
    """The fallback for giveaways whose URL says nothing, which is 33 of 105 live entries."""

    GENERIC = "https://www.gamerpower.com/open/some-giveaway"

    @pytest.mark.parametrize("text,expected", [
        ("1. Log in to your IndieGala account. 2. Click claim.", "indiegala"),
        ("Visit Alienware Arena and redeem your key.", "alienware"),
        ("Register on Fanatical to receive the game.", "fanatical"),
        ("Head to itch.io and download it.", "itchio"),
    ])
    def test_instructions_decide_when_the_url_does_not(self, text, expected):
        assert classify_target(self.GENERIC, text) == expected

    def test_host_wins_over_instructions(self):
        # A Steam link stays Steam even if the text mentions another shop.
        assert classify_target("https://store.steampowered.com/app/1/X/",
                               "Also available on Fanatical") == "steam"

    @pytest.mark.parametrize("text", ["", None, "Just click the button."])
    def test_useless_instructions(self, text):
        assert classify_target(self.GENERIC, text) == "unknown"


class TestTypeFilter:
    def test_dlc_is_skipped_by_default(self):
        assert wanted_types(claim_dlc=False) == {"game", "early access"}
        assert not is_wanted({"type": "DLC"}, claim_dlc=False)

    def test_dlc_can_be_switched_on(self):
        assert "dlc" in wanted_types(claim_dlc=True)
        assert is_wanted({"type": "DLC"}, claim_dlc=True)

    @pytest.mark.parametrize("kind", ["Game", "game", "Early Access", "EARLY ACCESS"])
    def test_full_games_always_pass(self, kind):
        assert is_wanted({"type": kind}, claim_dlc=False)

    @pytest.mark.parametrize("entry", [{}, {"type": None}, {"type": ""}, {"type": "Other"}])
    def test_unknown_types_are_dropped(self, entry):
        assert not is_wanted(entry, claim_dlc=False)
        assert not is_wanted(entry, claim_dlc=True)


class TestCoveredElsewhere:
    """Ubisoft giveaways reach us through the ubisoft store, not through GamerPower."""

    def test_ubisoft_is_marked_as_covered(self):
        assert COVERED_ELSEWHERE.get("ubisoft") == "ubisoft"

    def test_stores_we_delegate_to_are_not_marked_covered(self):
        for store in ("steam", "epic", "gog", "fanatical", "itchio", "indiegala", "alienware"):
            assert store not in COVERED_ELSEWHERE


class TestProductPageFilter:
    """A giveaway that resolves to a storefront banner is not a claimable page."""

    @pytest.mark.parametrize("url", [
        "https://store.steampowered.com/app/1/a/",
        "https://store.steampowered.com/sub/2/",
    ])
    def test_steam_app_and_sub_pages_pass(self, url):
        assert is_product_page("steam", url)

    def test_steam_landing_pages_are_dropped(self):
        assert not is_product_page("steam", "https://store.steampowered.com/")

    @pytest.mark.parametrize("url", [
        "https://store.epicgames.com/en-US/p/game",
        "https://store.epicgames.com/en-US/bundles/pack",
    ])
    def test_epic_product_and_bundle_pages_pass(self, url):
        assert is_product_page("epic", url)

    @pytest.mark.parametrize("url", [
        "https://store.epicgames.com/en-US/browse",
        "https://store.epicgames.com/en-US/mobile",
        "",
    ])
    def test_epic_non_product_pages_are_dropped(self, url):
        assert not is_product_page("epic", url)

    def test_a_site_with_no_rule_is_left_alone(self):
        assert is_product_page("itchio", "https://itch.io/s/anything")


class TestTwoFactorDetection:
    """Issue #32: a code screen used to pass as a successful login and fail in silence."""

    LOGIN_PAGE = {"labelled": 0, "visibleTextFields": 1, "hasPassword": True, "talksAboutIt": False}
    SIGNED_IN = {"labelled": 0, "visibleTextFields": 1, "hasPassword": False, "talksAboutIt": False}

    def test_a_named_code_field_is_enough(self):
        assert needs_otp({"labelled": 1, "visibleTextFields": 2, "hasPassword": False,
                          "talksAboutIt": False})

    def test_an_unnamed_field_needs_the_page_to_say_so(self):
        assert needs_otp({"labelled": 0, "visibleTextFields": 1, "hasPassword": False,
                          "talksAboutIt": True})

    def test_the_real_itch_login_page_is_not_a_code_screen(self):
        # Measured live on itch.io/login: one text field, a password field, no 2FA wording.
        assert not needs_otp(self.LOGIN_PAGE)

    def test_a_signed_in_page_is_not_a_code_screen(self):
        # Measured live after signing in: the search box is the only text field.
        assert not needs_otp(self.SIGNED_IN)

    def test_a_password_screen_is_never_a_code_screen(self):
        # Typing an authenticator code into a password box would lock the account out.
        assert not needs_otp({"labelled": 0, "visibleTextFields": 1, "hasPassword": True,
                              "talksAboutIt": True})

    def test_wording_alone_with_several_fields_is_not_enough(self):
        assert not needs_otp({"labelled": 0, "visibleTextFields": 3, "hasPassword": False,
                              "talksAboutIt": True})

    @pytest.mark.parametrize("state", [None, {}, {"labelled": 0}])
    def test_unusable_input_is_never_a_code_screen(self, state):
        assert not needs_otp(state)


class TestItchGameId:
    """The database key must be itch.io's own identity, not the GamerPower link."""

    @pytest.mark.parametrize("url,expected", [
        ("https://truegamesstudio.itch.io/nightbell", "truegamesstudio.itch.io/nightbell"),
        ("https://truegamesstudio.itch.io/nightbell/", "truegamesstudio.itch.io/nightbell"),
        ("https://truegamesstudio.itch.io/nightbell/purchase", "truegamesstudio.itch.io/nightbell"),
        ("https://TrueGamesStudio.itch.io/NightBell", "truegamesstudio.itch.io/nightbell"),
        ("https://dev.itch.io/game?utm_source=gamerpower", "dev.itch.io/game"),
    ])
    def test_it_reads_creator_and_slug(self, url, expected):
        assert itch_game_id(url) == expected

    def test_two_games_by_one_creator_never_collide(self):
        assert itch_game_id("https://truegamesstudio.itch.io/nightbell") != \
               itch_game_id("https://truegamesstudio.itch.io/dire-echo")

    @pytest.mark.parametrize("url", ["", None, "not a url", "https://itch.io/"])
    def test_unusable_input_yields_nothing(self, url):
        # The caller falls back to the giveaway URL when this is empty.
        assert itch_game_id(url) == ""


class TestSideStoreNavigation:
    """Every giveaway must be judged on its own page.

    Checking only the host let the second game inherit the first one's "you own this"
    banner, which recorded five games as owned that the account never had.
    """

    SOURCE = (Path(__file__).resolve().parent.parent / "src" / "stores" / "gamerpower.py").read_text(encoding="utf-8")

    def test_the_host_only_shortcut_is_gone(self):
        for host in ('"itch.io" not in current_url', '"fanatical.com" not in current_url',
                     '"indiegala.com" not in current_url'):
            assert host not in self.SOURCE, f"the host-only navigation guard is back: {host}"

    def test_every_side_store_compares_the_whole_url(self):
        # Itch.io is not among them any more: it always reloads the game page after signing in.
        assert self.SOURCE.count("current_url.startswith(url)") == 3

    def test_a_dry_run_cannot_record_ownership(self):
        # The existed branch used to write to the database before the dry-run guard.
        body = self.SOURCE.split("async def _claim_itchio_game", 1)[1]
        owned_branch = body.split("_itch_owns_this()", 1)[1].split("_itch_run_claim(", 1)[0]
        assert "if cfg.dryrun:" in owned_branch
        assert owned_branch.index("if cfg.dryrun:") < owned_branch.index("async_session()")


class TestFanaticalGameId:
    """The database key follows Fanatical's own slug, not the GamerPower link."""

    @pytest.mark.parametrize("url,expected", [
        ("https://www.fanatical.com/en/game/some-game", "some-game"),
        ("https://www.fanatical.com/en/giveaway/free-weekend-thing", "free-weekend-thing"),
        ("https://www.fanatical.com/de/game/some-game?ref=gamerpower", "some-game"),
        ("https://www.fanatical.com/en/bundle/indie-pack", "indie-pack"),
    ])
    def test_it_reads_the_slug(self, url, expected):
        assert fanatical_game_id(url) == expected

    @pytest.mark.parametrize("url", ["", None, "https://www.fanatical.com/en/", "not a url"])
    def test_unusable_input_yields_nothing(self, url):
        # The caller falls back to the giveaway URL when this is empty.
        assert fanatical_game_id(url) == ""


class TestFanaticalClaimHonesty:
    """The claim used to be reported as a win whether or not the page agreed."""

    SOURCE = (Path(__file__).resolve().parent.parent / "src" / "stores" / "gamerpower.py").read_text(encoding="utf-8")
    BLOCK = SOURCE.split("async def _claim_fanatical_game", 1)[1].split("async def _claim_alienware_game", 1)[0]

    def test_the_unconditional_success_is_gone(self):
        # Both arms of the old check ended with `claimed = True; break`.
        assert self.BLOCK.count("claimed = True") == 0

    def test_the_claim_is_confirmed_against_the_account(self):
        # A COMPLETE order decides; a game sitting in the cart once counted as claimed (#71).
        assert "_fanatical_complete_order(" in self.BLOCK
        assert "_fanatical_claim_left_page" not in self.SOURCE and "stillOffered" not in self.SOURCE

    def test_sign_in_is_judged_by_the_header_only(self):
        # Every giveaway lists "Create or Sign in to a Fanatical account" as a step, signed in or not (#71).
        assert "Create or Sign in to a Fanatical account" not in self.BLOCK
        # The sign-in lives in _fanatical_session(), which the claim and the key look both use.
        session = self.SOURCE.split("async def _fanatical_session", 1)[1].split("\n    async def ", 1)[0]
        assert "if not await self._fanatical_signed_in():" in session
        assert "if not await self._fanatical_session(url):" in self.BLOCK

    def test_the_claim_goes_through_the_checkout(self):
        claim = self.BLOCK.index('FAN_MAIN_FINDER, "Claim button"')
        assert self.BLOCK.index("_fanatical_finish_steps(") < claim < self.BLOCK.index("_fanatical_checkout(")

    def test_an_unconfirmed_claim_is_reported_as_such(self):
        assert 'failed:unconfirmed' in self.BLOCK

    def test_credentials_are_not_pasted_into_javascript(self):
        # `f'("{password}")'` broke on any quote in the password and injected into the page.
        assert '("{email}")' not in self.BLOCK and '("{password}")' not in self.BLOCK


class TestCaptchaAndNotifications:
    """A captcha must reach you, and NOTIFY_SKIP_STORES must be able to silence it."""

    SOURCE = (Path(__file__).resolve().parent.parent / "src" / "stores" / "gamerpower.py").read_text(encoding="utf-8")

    def test_the_store_names_itself(self):
        # Without this it inherited "base", so NOTIFY_SKIP_STORES=gamerpower silenced nothing.
        assert 'store_name = "gamerpower"' in self.SOURCE

    def test_the_browser_profile_keeps_its_old_folder(self):
        # Renaming it would throw away every side-store session already logged in.
        assert 'profile_name = "base"' in self.SOURCE

    def test_the_login_path_checks_for_a_human_check(self):
        finisher = self.SOURCE.split("async def _confirm_side_login", 1)[1].split("async def _fill_otp", 1)[0]
        assert "_human_challenge_present()" in finisher and "_wait_out_challenge" in finisher

    @pytest.mark.parametrize("store,marker", [
        ("itch", '_clear_challenge("Itch.io")'),
        ("fanatical", '_clear_challenge("Fanatical")'),
    ])
    def test_the_claim_path_checks_too(self, store, marker):
        # A captcha during the claim used to end as a plain "could not click".
        assert marker in self.SOURCE


class TestRecoveryCodeHandling:
    """Spending a recovery code must mirror gog.py, including never reusing one."""

    SOURCE = (Path(__file__).resolve().parent.parent / "src" / "stores" / "gamerpower.py").read_text(encoding="utf-8")
    BLOCK = SOURCE.split("async def _fill_backup_code", 1)[1].split("async def _clear_challenge", 1)[0]

    def test_it_picks_the_first_unused_code(self):
        assert "self._next_unused_code(codes, used_name)" in self.BLOCK

    def test_it_records_the_code_it_spent(self):
        assert "self._mark_code_used(code, used_name, codes)" in self.BLOCK

    def test_it_keeps_no_second_copy_of_the_bookkeeping(self):
        # One implementation lives in BaseClaimer; this file used to hold a second.
        assert "used_file" not in self.BLOCK

    def test_exhausted_codes_do_not_crash_the_run(self):
        assert "Every recovery code has been used already" in self.BLOCK

    def test_itch_passes_its_codes_only_when_switched_on(self):
        call = self.SOURCE.split('"Itch.io", self._itch_logged_in', 1)[1][:300]
        assert "backup_codes=cfg.itchio_otp_codes" in call

    def test_itch_hands_over_its_authenticator_secret_too(self):
        call = self.SOURCE.split('"Itch.io", self._itch_logged_in', 1)[1][:300]
        assert "otp_key=cfg.itchio_otp_key" in call

    def test_fanatical_hands_over_its_authenticator_secret(self):
        call = self.SOURCE.split('"Fanatical", self._fanatical_signed_in', 1)[1][:300]
        assert "otp_key=cfg.fanatical_otp_key" in call and "backup_codes" not in call

    @pytest.mark.parametrize("label,pressed", [
        ("Authenticate", True), ("Verify", True), ("Sign in", True),
        ("Sign in with Apple", False), ("Change account", False),
    ])
    def test_the_code_is_sent_with_the_button_the_site_shows(self, label, pressed):
        # Fanatical's code screen only has "Authenticate"; without it the code was typed and never sent (#75).
        block = self.SOURCE.split("async def _type_otp", 1)[1].split("async def _code_screen_still_up", 1)[0]
        button = re.search(r"const words = /(.+?)/i;", block).group(1)
        assert bool(re.search(button, label, re.I)) is pressed

    def test_the_code_box_s_own_form_is_searched_first(self):
        # Searched page-wide, Fanatical's header "Sign in" came first and closed the code screen (#75).
        block = self.SOURCE.split("async def _type_otp", 1)[1].split("async def _code_screen_still_up", 1)[0]
        assert block.index("own.find(named)") < block.index("buttons(document).find(named)")
        assert ".closest('form')" in block

    def test_the_secret_is_tried_before_a_code_is_spent(self):
        block = self.SOURCE.split("async def _confirm_side_login", 1)[1].split("async def _type_otp", 1)[0]
        assert block.index("_fill_totp(") < block.index("_fill_backup_code(")


class TestLoginHelpMessage:
    """The VNC ping should say what the page is actually asking for."""

    def test_a_code_screen_asks_you_for_the_code(self):
        # No store keeps an authenticator secret, so the message never advertises one.
        msg = login_help_message("Itch.io", True)
        assert msg == "Itch.io is asking for your authenticator code. Open the browser and type it."
        assert "OTPKEY" not in msg

    def test_a_plain_login_failure_never_mentions_codes(self):
        msg = login_help_message("Fanatical", False)
        assert "did not accept the automated sign-in" in msg
        assert "code" not in msg.lower()

    def test_a_spent_recovery_code_is_reported(self):
        msg = login_help_message("Itch.io", True, tried_backup=True)
        assert "recovery code was spent" in msg

    def test_every_message_names_the_store(self):
        for code_screen in (True, False):
            assert login_help_message("Itch.io", code_screen).startswith("Itch.io")


class TestNotificationVocabulary:
    """Statuses drive the summary filter in main.py, so they may not drift into free text.

    Scoped to the slug family (Ubisoft, Fab, GamerPower, Unity). GOG, Prime and AliExpress
    write sentences instead and are a separate, older convention.
    """

    STORES = ("gamerpower", "epic_fab", "ubisoft")
    ALLOWED = re.compile(r"^(claimed|existed|notified|available \(dry run\)|(failed|skipped)(:[a-z-]+)?)")

    @pytest.mark.parametrize("store", STORES)
    def test_every_status_follows_the_shared_vocabulary(self, store):
        source = (Path(__file__).resolve().parent.parent / "src" / "stores" / f"{store}.py").read_text(encoding="utf-8")
        statuses = set(re.findall(r'"status": "([^"]+)"', source))
        statuses |= set(re.findall(r'status = "([^"]+)"', source))
        statuses |= set(re.findall(r'notify_game\["status"\] = "([^"]+)"', source))
        statuses |= set(re.findall(r'status="([^"]+)"', source))
        assert statuses, f"no statuses found in {store}.py, the scan stopped matching"
        unexpected = sorted(s for s in statuses if not self.ALLOWED.match(s))
        assert not unexpected, f"{store}.py uses statuses outside the shared vocabulary: {unexpected}"

    def test_vnc_prompts_use_the_project_titles(self):
        source = (Path(__file__).resolve().parent.parent / "src" / "stores" / "gamerpower.py").read_text(encoding="utf-8")
        assert "2FA code needed" in source, "a code screen should use the same title as Epic, Fab and Ubisoft"
        assert "sign-in needs you" not in source, "the project says 'login needs you'"

    def test_side_stores_report_who_signed_in(self):
        source = (Path(__file__).resolve().parent.parent / "src" / "stores" / "gamerpower.py").read_text(encoding="utf-8")
        # Not BaseClaimer.log_signed_in: that also rewrites self.user, which this claimer
        # keeps as the database key for every side store.
        assert source.count("_log_side_signed_in(") >= 4, "each side store should log the account it uses"
        assert "Signed in as:" in source


class TestDownloadOnlyGiveaways:
    """Itch.io hands some giveaways out as a file: that is not a failed claim."""

    SOURCE = (Path(__file__).resolve().parent.parent / "src" / "stores" / "gamerpower.py").read_text(encoding="utf-8")

    def test_the_first_run_says_it_plainly(self):
        status = download_only_status(True)
        assert "download only" in status
        # Must dodge every word the summary filter hides.
        for hidden in ("skip", "fail", "exist", "already"):
            assert hidden not in status.lower()

    def test_later_runs_stay_quiet(self):
        assert download_only_status(False) == "skipped:download-only"

    def test_the_walk_reports_why_it_stopped(self):
        block = self.SOURCE.split("async def _itch_run_claim", 1)[1].split("async def ", 1)[0]
        assert '"download-only"' in block and '"blocked"' in block and '"clicked"' in block
        assert "return False" not in block

    def test_a_download_only_giveaway_is_not_a_failed_claim(self):
        block = self.SOURCE.split("async def _claim_itchio_game", 1)[1].split("async def ", 1)[0]
        assert 'elif walked == "download-only"' in block
        assert "skipped:download-only" in block


class TestASaleThatIsNoLongerFree:
    """Express No. 6: GamerPower kept listing it for days after itch.io put it back at $0.39."""

    def test_it_never_reaches_a_notification(self, monkeypatch):
        import asyncio

        from src.stores import gamerpower as gp

        async def _yes(*_a, **_kw):
            return True

        async def _no(*_a, **_kw):
            return False

        async def _nothing(*_a, **_kw):
            return None

        async def _not_free(_title):
            return "not-free"

        monkeypatch.setattr(gp.cfg, "dryrun", False)
        claimer = gp.GamerPowerClaimer.__new__(gp.GamerPowerClaimer)
        claimer.notify_games = []
        claimer.page = type("Page", (), {"get": staticmethod(_nothing)})()
        monkeypatch.setattr(claimer, "_itch_known_ended", _no)
        monkeypatch.setattr(claimer, "_itch_recently_download_only", _no)
        monkeypatch.setattr(claimer, "_itch_session_ready", _yes)
        monkeypatch.setattr(claimer, "_itch_owns_this", _no)
        monkeypatch.setattr(claimer, "_itch_run_claim", _not_free)
        monkeypatch.setattr(claimer, "sleep", _nothing)

        asyncio.run(claimer._claim_itchio_game({"title": "Express No. 6", "final_url": "https://askgames.itch.io/express-no6"}))
        assert claimer.notify_games == []

    def test_the_walk_tells_a_price_apart_from_a_blocked_page(self):
        source = (Path(__file__).resolve().parent.parent / "src" / "stores" / "gamerpower.py").read_text(encoding="utf-8")
        block = source.split("async def _itch_run_claim", 1)[1].split("async def ", 1)[0]
        assert 'return "not-free"' in block


class TestIndieGalaSignInCheck:
    """It asked for a manual login even when signed in, because it guessed CSS classes (issue #47)."""

    SOURCE = (Path(__file__).resolve().parent.parent / "src" / "stores" / "gamerpower.py").read_text(encoding="utf-8")

    def test_the_guessed_classes_are_gone(self):
        # Checked live: IndieGala uses none of these, so the old check could never say "signed in".
        for guess in (".user-menu", ".user-avatar", ".profile-link"):
            assert guess not in self.SOURCE

    def test_one_method_decides(self):
        block = self.SOURCE.split("async def _claim_indiegala_game", 1)[1].split("\n    async def ", 1)[0]
        sign_in = self.SOURCE.split("async def _ig_sign_in", 1)[1].split("\n    async def ", 1)[0]
        assert "_ig_sign_in(" in block and "_ig_logged_in()" in sign_in
        assert "needs_login" not in block + sign_in

    def test_the_check_reads_links_not_page_text(self):
        block = self.SOURCE.split("async def _ig_logged_in", 1)[1].split("\n    def ", 1)[0]
        assert "logout" in block
        assert "add to library" not in block


class TestItchSessionAfterCloudflare:
    """#59: right after Cloudflare's page clears itch.io is still loading, so one look read a signed-in session as out."""

    class _Stub:
        def __init__(self, answers):
            self.answers, self.calls, self.slept = list(answers), 0, 0

        async def _itch_session_state(self):
            self.calls += 1
            return self.answers.pop(0) if self.answers else "unknown"

        async def sleep(self, seconds):
            self.slept += seconds

    def test_a_session_that_shows_up_while_the_page_loads_counts(self):
        stub = self._Stub(["unknown", "unknown", "in"])
        assert asyncio.run(GamerPowerClaimer._itch_state_after_load(stub)) == "in"
        assert stub.calls == 3 and stub.slept == 4

    def test_a_page_that_never_shows_either_link_gives_up_after_the_limit(self):
        stub = self._Stub([])
        assert asyncio.run(GamerPowerClaimer._itch_state_after_load(stub, seconds=12)) == "unknown"
        assert stub.calls == 7 and stub.slept == 12

    def test_a_signed_out_page_is_answered_at_once(self):
        stub = self._Stub(["out"])
        assert asyncio.run(GamerPowerClaimer._itch_state_after_load(stub)) == "out"
        assert stub.slept == 0

    def test_the_session_check_waits_for_the_page_before_asking_you(self):
        source = (Path(__file__).resolve().parent.parent / "src" / "stores" / "gamerpower.py").read_text(encoding="utf-8")
        ready = source.split("async def _itch_session_ready", 1)[1].split("\n    async def ", 1)[0]
        assert ready.index("_itch_state_after_load()") < ready.index("_wait_for_vnc_login(")


class TestItchPageThatDidNotLoad:
    """Seen live on 2026-10-09: a page with neither link was read as signed out, so a valid session was sent to /login."""

    class _Page:
        def __init__(self):
            self.visited = []

        async def get(self, url):
            self.visited.append(url)

    class _Stub:
        def __init__(self, states):
            self.states = list(states)
            self.page = TestItchPageThatDidNotLoad._Page()
            self._itch_session_ok = False
            self._itch_unreachable = False
            self.submitted = False

        async def sleep(self, seconds):
            pass

        async def _human_challenge_present(self):
            return False

        async def _itch_state_after_load(self):
            return self.states.pop(0) if self.states else "unknown"

        async def _page_brief(self):
            return "chrome-error://chromewebdata/ (itch.io)"

        async def _submit_itch_credentials(self, email, password):
            self.submitted = True

        async def _itch_logged_in(self):
            return True

        async def _confirm_side_login(self, *args, **kwargs):
            return True

        def _log_side_signed_in(self, label, account):
            pass

    @pytest.fixture(autouse=True)
    def _credentials(self, monkeypatch):
        # The module's own cfg: another test may have reloaded src.core.config, and CI has no .env to fall back on.
        import src.stores.gamerpower as gp
        monkeypatch.setattr(gp.cfg, "itchio_email", "someone@example.com")
        monkeypatch.setattr(gp.cfg, "itchio_password", "not-a-real-password")

    def test_a_page_that_never_loads_is_not_a_sign_out(self):
        stub = self._Stub(["unknown", "unknown", "unknown"])
        assert asyncio.run(GamerPowerClaimer._itch_session_ready(stub)) is False
        assert stub._itch_unreachable and not stub.submitted
        assert stub.page.visited == ["https://itch.io/"] * 3

    def test_a_page_that_loads_on_the_second_try_needs_no_login(self):
        stub = self._Stub(["unknown", "in"])
        assert asyncio.run(GamerPowerClaimer._itch_session_ready(stub)) is True
        assert stub._itch_session_ok and not stub.submitted

    def test_only_a_real_sign_out_starts_the_login(self):
        stub = self._Stub(["out"])
        assert asyncio.run(GamerPowerClaimer._itch_session_ready(stub)) is True
        assert stub.submitted and "https://itch.io/login" in stub.page.visited

    def test_the_next_giveaway_does_not_wait_for_it_again(self):
        stub = self._Stub([])
        stub._itch_unreachable = True
        assert asyncio.run(GamerPowerClaimer._itch_session_ready(stub)) is False
        assert stub.page.visited == []

    def test_the_summary_says_why(self):
        block = Path(__file__).resolve().parent.parent.joinpath("src", "stores", "gamerpower.py") \
            .read_text(encoding="utf-8").split("async def _claim_itchio_game", 1)[1].split("\n    async def ", 1)[0]
        assert "failed:itch-unreachable" in block


class TestItchSessionState:
    """The page itself decides: a logout link is in, a login link is out, anything else is not a verdict."""

    class _Page:
        def __init__(self, answer):
            self.answer = answer

        async def evaluate(self, js):
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

    class _Stub:
        def __init__(self, answer):
            self.page = TestItchSessionState._Page(answer)

    @staticmethod
    def _links(href="https://itch.io/", logout=False, login=False):
        return json.dumps({"href": href, "logout": logout, "login": login})

    @pytest.mark.parametrize("answer,state", [
        (_links.__func__(logout=True), "in"),
        (_links.__func__(login=True), "out"),
        (_links.__func__(logout=True, login=True), "unknown"),
        (_links.__func__(), "unknown"),
        (_links.__func__(href="chrome-error://chromewebdata/"), "unknown"),
        (_links.__func__(href="https://portal.example.net/", login=True), "unknown"),
        (_links.__func__(href="https://galengames.itch.io/academy-carols", logout=True), "in"),
        (None, "unknown"),
        (RuntimeError("target closed"), "unknown"),
    ])
    def test_the_state_comes_from_the_page(self, answer, state):
        assert asyncio.run(GamerPowerClaimer._itch_session_state(self._Stub(answer))) == state


class TestNoFormAfterTheCheckBecauseSignedIn:
    """Seen live on 2026-10-09: after Cloudflare a valid itch.io session showed no form, and the bot asked you to sign in."""

    class _Stub:
        def __init__(self):
            self.resent = 0

        async def _resubmit_login(self, label, email, password):
            self.resent += 1
            return True

        async def sleep(self, seconds):
            pass

    @staticmethod
    async def _yes():
        return True

    @staticmethod
    async def _no():
        return False

    def test_a_session_already_there_sends_nothing(self):
        stub = self._Stub()
        assert asyncio.run(GamerPowerClaimer._resubmit_when_form_returns(stub, "Itch.io", "e", "p", check_fn=self._yes))
        assert stub.resent == 0

    def test_no_session_still_sends_the_form(self):
        stub = self._Stub()
        assert asyncio.run(GamerPowerClaimer._resubmit_when_form_returns(stub, "Itch.io", "e", "p", check_fn=self._no))
        assert stub.resent == 1

    def test_the_login_path_hands_its_check_over(self):
        block = Path(__file__).resolve().parent.parent.joinpath("src", "stores", "gamerpower.py") \
            .read_text(encoding="utf-8").split("async def _confirm_side_login", 1)[1].split("\n    async def ", 1)[0]
        assert "_resubmit_when_form_returns(label, *credentials, check_fn=check_fn)" in block


class TestItchOwnershipIsCheckedSignedIn:
    """A signed-out itch.io page shows no ownership banner, so the session comes first."""

    SOURCE = (Path(__file__).resolve().parent.parent / "src" / "stores" / "gamerpower.py")         .read_text(encoding="utf-8")
    BLOCK = SOURCE.split("async def _claim_itchio_game", 1)[1]         .split("async def _claim_indiegala_game", 1)[0]

    def test_the_session_is_ready_before_anything_is_judged(self):
        # The first giveaway of a run used to be walked through a claim it already owned.
        assert self.BLOCK.index("_itch_session_ready()") < self.BLOCK.index("_itch_owns_this()")

    def test_ownership_is_still_checked_before_claiming(self):
        assert self.BLOCK.index("_itch_owns_this()") < self.BLOCK.index("_itch_run_claim(")

    def test_an_owned_game_is_reported_as_owned(self):
        owned = self.BLOCK.split("_itch_owns_this()", 1)[1][:400]
        assert "already owned" in owned and '"existed"' in owned

    def test_being_signed_in_is_judged_on_itchio_itself(self):
        # A creator's subdomain carries no sign-in link, so the old page-text guess said "no login
        # needed" while signed out, and every check after it read a signed-out page.
        session = self.SOURCE.split("async def _itch_session_ready", 1)[1].split('\n    async def ', 1)[0]
        assert 'page.get("https://itch.io/")' in session
        assert "_itch_state_after_load()" in session

    def test_the_session_is_only_established_once(self):
        session = self.SOURCE.split("async def _itch_session_ready", 1)[1].split('\n    async def ', 1)[0]
        assert "if self._itch_session_ok:" in session
        assert "self._itch_session_ok = True" in session

    def test_the_old_guess_is_gone(self):
        # Fanatical keeps its own check, it reads a prompt that names the site.
        assert "needs_login" not in self.BLOCK


class TestSideStorePrompts:
    """Issue #59: itch.io called you while signed in, and the prompt said "gamerpower"."""

    SOURCE = (Path(__file__).resolve().parent.parent / "src" / "stores" / "gamerpower.py").read_text(encoding="utf-8")

    def test_every_prompt_names_the_site(self):
        calls = re.findall(r"_wait_for_vnc_login\((.*?)\)\s*:", self.SOURCE, re.S)
        assert calls, "no VNC waits found, the scan stopped matching"
        assert all("custom_msg" in c for c in calls), calls

    def test_cloudflare_is_let_through_before_the_session_is_judged(self):
        ready = self.SOURCE.split("async def _itch_session_ready", 1)[1].split("\n    async def ", 1)[0]
        assert ready.index("_human_challenge_present()") < ready.index("state = await self._itch_state_after_load()")
        assert "_wait_out_challenge(" in ready


class TestIndieGalaSignIn:
    """Seen live on 28.09: the e-mail field was never found, LOGIN was never pressed, and a captcha stood in the way."""

    SOURCE = (Path(__file__).resolve().parent.parent / "src" / "stores" / "gamerpower.py").read_text(encoding="utf-8")
    LOGIN = SOURCE.split("async def _indiegala_login", 1)[1].split("\n    async def ", 1)[0]

    def test_fields_without_a_name_are_found_beside_the_password(self):
        from src.stores.gamerpower import IG_MARK_FIELDS_JS
        assert 'input[type="password"]' in IG_MARK_FIELDS_JS and "data-fgc-mail" in IG_MARK_FIELDS_JS

    def test_it_is_typed_like_a_person_would(self):
        # Live 15.12: typed by the shared mouse-and-keys helper, which also checks the field kept it.
        assert "_fill_field(" in self.LOGIN and "send_keys" not in self.LOGIN
        assert "setter.call" not in self.LOGIN

    def test_login_is_pressed_beside_the_password_not_the_first_submit_on_the_page(self):
        from src.stores.gamerpower import IG_LOGIN_BUTTON
        assert "data-fgc-pass" in IG_LOGIN_BUTTON and "log ?in" in IG_LOGIN_BUTTON
        assert "_click_like_a_hand(IG_LOGIN_BUTTON" in self.LOGIN and ".click()" not in IG_LOGIN_BUTTON

    def test_the_captcha_goes_to_you_before_login_is_pressed(self):
        assert self.LOGIN.index("_ig_captcha_unsolved()") < self.LOGIN.index("IG_LOGIN_BUTTON")
        assert "present_fn=self._ig_captcha_unsolved" in self.LOGIN

    @pytest.mark.parametrize("url,expected", [
        ("https://freebies.indiegala.com/best-plumber", "best-plumber"),
        ("https://freebies.indiegala.com/Best-Plumber/", "best-plumber"),
        ("https://www.gamerpower.com/open/best-plumber-pc-giveaway", ""),
        ("https://freebies.indiegala.com.evil.tld/best-plumber", ""),
        ("", ""),
    ])
    def test_the_database_key_is_indiegalas_own_slug(self, url, expected):
        from src.stores.gamerpower import indiegala_game_id
        assert indiegala_game_id(url) == expected

    def test_a_ticked_box_counts_as_solved(self):
        from src.stores.gamerpower import IG_CAPTCHA_UNSOLVED_JS
        assert "g-recaptcha-response" in IG_CAPTCHA_UNSOLVED_JS and "answer.value" in IG_CAPTCHA_UNSOLVED_JS
        assert chr(8) not in IG_CAPTCHA_UNSOLVED_JS

    def test_the_captcha_is_scrolled_to_only_once(self):
        # Live 15.12: scrolling on every look moved the picture puzzle away while it was being solved.
        # The once-flag lives in Python, so the page gets no mark of ours.
        from src.stores.gamerpower import IG_CAPTCHA_UNSOLVED_JS
        assert "fgcSeen" not in IG_CAPTCHA_UNSOLVED_JS and "__SCROLL__" in IG_CAPTCHA_UNSOLVED_JS
        login = self.SOURCE.split("async def _ig_captcha_unsolved", 1)[1].split("\n    async def ", 1)[0]
        assert "_ig_captcha_scrolled" in login and "scrollIntoView" in login

    def test_what_the_page_says_after_login_goes_to_the_log(self):
        assert "IG_LOGIN_SAYS_JS" in self.LOGIN and "indiegala_login_after" in self.LOGIN

    def test_the_notice_names_the_order_indiegala_needs(self):
        from src.stores.gamerpower import login_help_message
        text = login_help_message("IndieGala", False)
        assert text.index("password first") < text.index("I'm not a robot") < text.index("LOGIN")
        assert "password first" not in login_help_message("Fanatical", False)


class TestIndieGalaClaim:
    """Seen live on 28.09: every signed-in page says "Search in your library", so every giveaway passed as owned."""

    SOURCE = (Path(__file__).resolve().parent.parent / "src" / "stores" / "gamerpower.py").read_text(encoding="utf-8")
    CLAIM = SOURCE.split("async def _claim_indiegala_game", 1)[1].split("\nasync def ", 1)[0]

    def test_ownership_is_not_read_from_a_hint_every_page_carries(self):
        from src.stores.gamerpower import IG_OWNED_JS
        assert "just go to your library" in IG_OWNED_JS
        assert '"in your library" in body_text' not in self.CLAIM

    def test_ownership_is_judged_after_signing_in(self):
        assert self.CLAIM.index("_ig_sign_in(") < self.CLAIM.index("_ig_owns_this()")

    def test_a_dry_run_writes_nothing(self):
        owned = self.CLAIM.split("if await self._ig_owns_this():", 1)[1].split("return", 1)[0]
        assert "if not cfg.dryrun:" in owned
        assert self.CLAIM.index("if cfg.dryrun:") < self.CLAIM.index("IG_MARK_CLAIM_JS")

    def test_a_click_alone_is_not_a_claim(self):
        assert "claimed = True" not in self.CLAIM
        after = self.CLAIM.split("await button.click()", 1)[1]
        assert "await self.page.get(url)" in after and "_ig_owns_this()" in after
        assert '"failed:unconfirmed"' in after

    def test_a_captcha_during_the_claim_goes_to_you(self):
        assert '_clear_challenge("IndieGala")' in self.CLAIM


class TestFanaticalAccount:
    """Read live 4.10: the orders API answers with the site's own token, the key comes from /user/orders/redeem."""


    ORDERS = [
        {"_id": "o1", "status": "COMPLETE",
         "items": [{"_id": "i1", "name": "Some Paid Game", "slug": "some-paid-game", "iid": 1}]},
        {"_id": "o2", "status": "COMPLETE",
         "items": [{"_id": "i2", "name": "Free Game: The Giveaway", "slug": "free-game-the-giveaway",
                    "serialId": 7, "iid": 2, "drm": {"steam": True, "epic": False}}]},
    ]

    def test_the_giveaway_item_is_found_by_its_slug(self):
        found = find_fanatical_item(self.ORDERS, "free-game-the-giveaway", "anything")
        assert found["oid"] == "o2" and found["item"]["_id"] == "i2" and found["status"] == "COMPLETE"

    def test_a_top_level_item_reveals_without_a_bundle_id(self):
        assert find_fanatical_item(self.ORDERS, "free-game-the-giveaway", "x")["bid"] is None

    def test_an_unfinished_checkout_is_found_but_not_complete(self):
        # /user/orders also lists INITIALISED orders, the cart that never got checked out (#71).
        orders = [{"_id": "o9", "status": "INITIALISED", "items": [dict(self.ORDERS[1]["items"][0])]}]
        assert find_fanatical_item(orders, "free-game-the-giveaway", "x")["status"] == "INITIALISED"

    def test_a_complete_order_wins_over_an_earlier_unfinished_one(self):
        orders = [{"_id": "o9", "status": "INITIALISED", "items": [dict(self.ORDERS[1]["items"][0])]}] + self.ORDERS
        assert find_fanatical_item(orders, "free-game-the-giveaway", "x")["oid"] == "o2"

    def test_or_by_its_name_when_the_slug_differs(self):
        found = find_fanatical_item(self.ORDERS, "other-slug", "Free Game - The Giveaway!")
        assert found["oid"] == "o2"

    @pytest.mark.parametrize("orders", [[], None, "nope", [{"items": None}], [{"_id": "x", "items": ["bad"]}]])
    def test_nothing_is_found_in_an_empty_or_odd_answer(self, orders):
        assert find_fanatical_item(orders, "free-game-the-giveaway", "Free Game") is None

    def test_another_order_is_never_taken_for_the_giveaway(self):
        assert find_fanatical_item(self.ORDERS, "missing-slug", "Missing Game") is None

    @pytest.mark.parametrize("value,key", [
        ({"key": "abcde-fghij-klmno"}, "ABCDE-FGHIJ-KLMNO"),
        ([{"x": {"key": "AAAAA-BBBBB-CCCCC"}}], "AAAAA-BBBBB-CCCCC"),
        ({"key": "error"}, ""),
        ({"key": "AAAAA-BBBBB-CCCCC-DDDDD"}, ""),
        ({"key": "ABCDEFGHIJKLMNOPQR"}, ""),
        (None, ""),
    ])
    def test_only_a_steam_shaped_key_is_taken(self, value, key):
        assert steam_key_in(value) == key

    @pytest.mark.parametrize("item,steam", [
        ({"drm": ["steam"]}, True),
        ({"name": "A game"}, True),
        ({"drm": ["epicgames"]}, False),
        ({"drm": ["gog"]}, False),
        # Order items name every platform with true or false; "steam": false once counted as Steam (#71).
        ({"drm": {"steam": False, "epic": True}}, False),
        ({"drm": {"steam": True, "gog": False}}, True),
    ])
    def test_a_key_goes_to_steam_only_when_nothing_says_otherwise(self, item, steam):
        assert fanatical_item_is_steam(item) is steam

    def test_every_call_uses_the_sites_own_token_and_headers(self):
        # The site's api client sends these on every request (api/index.js generateHeaders).
        for js in (FAN_ORDERS_JS, FAN_ORDER_JS, FAN_REVEAL_JS, FAN_UNSUBSCRIBE_JS, FAN_NEWSLETTER_JS):
            assert "localStorage.getItem('bsauth')" in js and "authorization: auth.token" in js
            for header in ("h.anonid", "'x-fan-fp'", "'X-Fan-Client-Version'"):
                assert header in js
        assert "/api/user/orders/redeem" in FAN_REVEAL_JS and "atok" in FAN_REVEAL_JS

    def test_a_key_is_revealed_only_after_the_bots_own_claim(self):
        block = TestFanaticalClaimHonesty.BLOCK
        owned = block.split("if owned:", 1)[1].split("if cfg.dryrun:", 1)[0]
        assert "_fanatical_reveal_key" not in owned
        assert block.index("_fanatical_reveal_key") > block.index("_fanatical_complete_order(")

    def test_the_order_list_alone_is_found_by_name(self):
        # Read live 8.10: /user/orders lists items as {name, bundles} only, no slug, ids or platform.
        orders = [{"_id": "o3", "status": "COMPLETE", "items": [{"name": "Spooky Cats", "bundles": []}]}]
        assert find_fanatical_item(orders, "spooky-cats", "Spooky Cats")["oid"] == "o3"

    def test_the_reveal_and_the_platform_come_from_the_order_itself(self):
        # Revealing with the list item sent no ids and got a 400 (#71); /user/orders/<id> has them.
        source = TestFanaticalClaimHonesty.SOURCE
        complete = source.split("async def _fanatical_complete_order", 1)[1].split("\n    async def ", 1)[0]
        assert "_fanatical_order_item(" in complete
        assert "FAN_ORDER_JS" in source.split("async def _fanatical_order_item", 1)[1].split("\n    async def ", 1)[0]

    def test_the_bots_own_order_takes_its_only_item_whatever_the_name(self):
        order = {"_id": "o4", "status": "COMPLETE", "items": [{"_id": "i4", "name": "Spooky Cats: Deluxe"}]}
        assert find_fanatical_item([order], "other-slug", "Spooky Cats") is None
        assert find_fanatical_item([order], "other-slug", "Spooky Cats", sole_item=True)["oid"] == "o4"
        order["items"].append({"_id": "i5", "name": "Something Else"})
        assert find_fanatical_item([order], "other-slug", "Spooky Cats", sole_item=True) is None

    def test_the_reveal_sends_atok_the_way_the_site_does(self):
        # The site's store holds the raw "bsatok" string, so the whole string goes, empty when missing.
        assert "const atok = localStorage.getItem('bsatok') || '';" in FAN_REVEAL_JS

    def test_fanaticals_error_text_is_masked_in_the_log(self):
        # Release review: the reveal's error body may quote the account e-mail; the log mask covers every address now.
        from src.core.redact import redact
        source = TestFanaticalClaimHonesty.SOURCE
        reveal = source.split("async def _fanatical_reveal_key", 1)[1].split("\n    async def ", 1)[0]
        assert "detail[:120]" in reveal
        assert redact("account pawel.a@gmail.com is not confirmed") == "account p***@gmail.com is not confirmed"

    def test_existed_never_overwrites_a_row(self):
        # Release review: a later "existed" wiped Steam's outcome for the key (claimed and activated, failed:key-*).
        source = TestFanaticalClaimHonesty.SOURCE
        remember = source.split("async def _remember_fanatical", 1)[1].split("\n    async def ", 1)[0]
        assert 'if created or status != "existed":' in remember

    @pytest.mark.parametrize("store,status,done", [
        ("epic", "claimed", True),
        ("epic", "existed", True),
        ("fanatical", "claimed and activated", True),
        ("fanatical", "failed:key-region", True),
        ("fanatical", "failed:missing_base", True),
        ("epic", "failed:unconfirmed", False),
        ("itchio", "not-free", False),
        ("steam", "", False),
    ])
    def test_a_game_steam_took_the_key_for_is_not_chased_again(self, store, status, done):
        # Release review: "claimed and activated" was not counted, so the giveaway was routed again every run.
        assert counts_as_done(store, status) is done


class TestFanaticalCheckout:
    """A giveaway is a free order: cart, checkout, receipt. The bot never pays and never takes the upsell."""

    SOURCE = TestFanaticalClaimHonesty.SOURCE
    BLOCK = TestFanaticalClaimHonesty.BLOCK
    CHECKOUT = SOURCE.split("async def _fanatical_checkout", 1)[1].split("\n    async def ", 1)[0]
    STEPS = SOURCE.split("async def _fanatical_finish_steps", 1)[1].split("\n    async def ", 1)[0]

    @pytest.mark.parametrize("text,price", [
        ("€0.00", 0.0), ("$0.00", 0.0), ("0,00 zł", 0.0), ("£4.00", 4.0),
        ("$1,299.99", 1299.99), ("1.299,99 €", 1299.99), ("¥1,299", 1299.0),
        ("", None), (None, None), ("Free", None),
    ])
    def test_prices_are_read_in_every_format(self, text, price):
        assert fanatical_price(text) == price

    @pytest.mark.parametrize("path,page,expected", [
        ("/en/cart", "cart", True),
        ("/en/cart?upsell=true", "cart", True),
        ("/en/game/cartel-tycoon", "cart", False),
        ("/en/receipt?authResult=AUTHORISED", "receipt", True),
        ("/en/game/receipt-of-doom", "receipt", False),
        ("", "cart", False),
        ("https://www.fanatical.com/en/receipt?authResult=AUTHORISED", "receipt", True),
        ("https://www.fanatical.com/en/cart?upsell=true", "cart", True),
        # A receipt on any other host proves nothing.
        ("https://evil.example/en/receipt?authResult=AUTHORISED", "receipt", False),
        ("https://www.fanatical.com.evil.example/en/cart", "cart", False),
    ])
    def test_the_cart_is_told_apart_from_a_game_named_like_it(self, path, page, expected):
        assert fanatical_page(path, page) is expected

    @pytest.mark.parametrize("path,order", [
        ("/en/receipt?utm_nooverride=1&authResult=AUTHORISED&merchantReference=6a0b1c2d3e4f5a6b7c8d9e0f", "6a0b1c2d3e4f5a6b7c8d9e0f"),
        ("/en/receipt?authResult=AUTHORISED&merchantReference=", ""),
        ("/en/receipt?merchantReference=../user", ""),
        ("/en/cart", ""),
    ])
    def test_the_receipt_names_the_order(self, path, order):
        assert fanatical_receipt_order(path) == order

    def test_nothing_is_clicked_before_a_free_total_is_seen(self):
        gate = self.CHECKOUT.index("if not free_seen or paid:")
        assert gate < self.CHECKOUT.index("FAN_PAY_FINDER") and gate < self.CHECKOUT.index("FAN_PROCEED_FINDER")
        assert 'return "not-free", ""' in self.CHECKOUT
        # A total that cannot be read is not free either.
        assert "if total is None:" in self.CHECKOUT

    def test_only_the_checkout_button_is_pressed_on_the_upsell(self):
        # The upsell page offers "4 Mystery Games" with an ADD button; only #api-button goes on.
        assert "button#api-button" in FAN_PAY_FINDER and "ADD" not in FAN_PAY_FINDER

    @pytest.mark.parametrize("finder", ["FAN_MAIN_FINDER", "FAN_PROCEED_FINDER", "FAN_PAY_FINDER"])
    def test_the_checkout_writes_nothing_into_the_page(self, finder):
        # TODO 69: a data-fgc-fan mark on the button was something the page could read.
        from src.stores import gamerpower
        script = getattr(gamerpower, finder)
        assert "setAttribute" not in script and "data-fgc" not in script and ".click()" not in script

    def test_each_control_is_clicked_with_the_mouse(self):
        from src.stores.gamerpower import GamerPowerClaimer
        clicks = []

        class Stub:
            async def _click_like_a_hand(self, finder, label):
                clicks.append((finder, label))
                return True

        assert asyncio.run(GamerPowerClaimer._fanatical_click(Stub(), FAN_PAY_FINDER, "Place Order")) is True
        assert clicks == [(FAN_PAY_FINDER, "Fanatical: Place Order")]
        source = inspect.getsource(GamerPowerClaimer._fanatical_click)
        assert "page.select" not in source and ".click()" not in source

    def test_only_the_giveaways_own_button_is_pressed(self):
        # ProductAddToCartButton also sits on every paid add-to-cart on the page.
        assert ".GiveawaySteps__steps__action button" in FAN_MAIN_FINDER
        assert "ProductAddToCartButton" not in FAN_MAIN_FINDER

    def test_paying_needs_a_zero_total_in_the_same_read(self):
        # A later read without the total once let the pay button go on an earlier "free".
        cart = "https://www.fanatical.com/en/cart"
        reads = [
            {"path": cart, "total": "€0.00", "proceed": True},
            {"path": cart, "total": None, "pay": "Complete order"},
            {"path": cart, "total": "€0.00", "pay": "Complete order"},
            {"path": "https://www.fanatical.com/en/receipt?authResult=AUTHORISED"},
        ]
        clicks = []

        class Stub:
            page = None

            async def sleep(self, seconds):
                pass

            async def _fanatical_click(self, script, label):
                clicks.append((label, 4 - len(reads)))
                return True

        stub = Stub()

        class Page:
            async def evaluate(self, script):
                return json.dumps(reads.pop(0))

        stub.page = Page()
        outcome = asyncio.run(GamerPowerClaimer._fanatical_checkout(stub, "Game"))
        assert outcome[0] == "receipt"
        assert clicks == [("Proceed to checkout", 1), ("Complete order", 3)]

    @staticmethod
    def _checkout(reads):
        clicks = []

        class Stub:
            async def sleep(self, seconds):
                pass

            async def _fanatical_click(self, script, label):
                clicks.append(label)
                return True

        stub = Stub()

        class Page:
            async def evaluate(self, script):
                return json.dumps(reads.pop(0) if reads else {"path": "https://www.fanatical.com/en/cart"})

        stub.page = Page()
        return asyncio.run(GamerPowerClaimer._fanatical_checkout(stub, "Letter Quest")), clicks

    UPSELL = "https://www.fanatical.com/en/cart?upsell=true"

    def test_the_deals_page_without_a_cart_total_goes_on_by_the_header(self):
        # Live 4.11: "Don't miss these incredible PC Steam deals" showed no cart total, the bot waited and then asked you.
        outcome, clicks = self._checkout([
            {"path": "https://www.fanatical.com/en/cart", "total": "€0.00", "proceed": True},
            {"path": self.UPSELL, "total": None, "navTotal": "€0.00", "pay": "Skip and Proceed To Checkout"},
            {"path": "https://www.fanatical.com/en/receipt?authResult=AUTHORISED"},
        ])
        assert outcome[0] == "receipt" and clicks == ["Proceed to checkout", "Skip and Proceed To Checkout"]

    def test_a_header_that_is_not_zero_is_never_ordered(self):
        outcome, clicks = self._checkout([
            {"path": "https://www.fanatical.com/en/cart", "total": "€0.00", "proceed": True},
            {"path": self.UPSELL, "total": None, "navTotal": "€4.99", "pay": "Skip and Proceed To Checkout"},
        ])
        assert outcome[0] == "not-free" and clicks == ["Proceed to checkout"]

    def test_without_any_total_on_the_deals_page_nothing_is_ordered(self):
        outcome, clicks = self._checkout([
            {"path": "https://www.fanatical.com/en/cart", "total": "€0.00", "proceed": True},
            {"path": self.UPSELL, "total": None, "navTotal": None, "pay": "Skip and Proceed To Checkout"},
        ])
        assert outcome[0] == "stuck" and clicks == ["Proceed to checkout"]

    def test_the_header_never_decides_alone(self):
        # Review 4.11: a deals page as the first cart read, with a paid game in the cart and a stale "€0.00" header.
        outcome, clicks = self._checkout([
            {"path": self.UPSELL, "total": None, "navTotal": "€0.00", "pay": "Skip and Proceed To Checkout"},
        ])
        assert outcome[0] == "stuck" and clicks == []

    def test_an_empty_header_is_waited_out_not_taken_for_a_price(self):
        outcome, clicks = self._checkout([
            {"path": "https://www.fanatical.com/en/cart", "total": "€0.00", "proceed": True},
            {"path": self.UPSELL, "total": None, "navTotal": "", "pay": "Skip and Proceed To Checkout"},
            {"path": self.UPSELL, "total": None, "navTotal": "€0.00", "pay": "Skip and Proceed To Checkout"},
            {"path": "https://www.fanatical.com/en/receipt?authResult=AUTHORISED"},
        ])
        assert outcome[0] == "receipt" and clicks == ["Proceed to checkout", "Skip and Proceed To Checkout"]

    def test_the_read_and_the_click_find_the_same_button(self):
        from src.stores.gamerpower import FAN_CHECKOUT_STATE_JS, _FAN_PAY_FIND
        assert _FAN_PAY_FIND in FAN_CHECKOUT_STATE_JS and _FAN_PAY_FIND in FAN_PAY_FINDER
        assert "/^skip and proceed to checkout$/i" in _FAN_PAY_FIND

    def test_the_header_counts_only_on_the_deals_page(self):
        # Any other button with the cart total gone keeps the old rule: a total in the same read.
        outcome, clicks = self._checkout([
            {"path": "https://www.fanatical.com/en/cart", "total": "€0.00", "proceed": True},
            {"path": "https://www.fanatical.com/en/cart", "total": None, "navTotal": "€0.00", "pay": "Complete order"},
        ])
        assert outcome[0] == "stuck" and clicks == ["Proceed to checkout"]

    def test_a_claim_that_never_reaches_the_cart_does_not_ask_you(self):
        # A refused claim used to wait minutes and then tell you the game was in your cart.
        assert 'if not await self._fanatical_click(FAN_MAIN_FINDER, "Claim button"):' in self.BLOCK
        no_cart = self.BLOCK.split('if outcome in ("not-free", "no-cart"):', 1)[1].split("return", 1)[0]
        assert "_wait_for_vnc_login" not in no_cart
        assert self.BLOCK.index('if outcome in ("not-free", "no-cart"):') < self.BLOCK.index('if outcome == "stuck":')

    def test_steps_are_read_from_the_markup(self):
        assert "iconContainer--" in FAN_GIVEAWAY_JS and ".done" in FAN_GIVEAWAY_JS and "sold-out" in FAN_GIVEAWAY_JS

    def test_the_newsletter_is_ticked_once_and_the_rest_is_left_to_you(self):
        # The site's button toggles the consent, a second click would take it back.
        assert 'if action == "newsletter":' in self.STEPS and "if not ticked:" in self.STEPS
        assert "_wait_for_vnc_login(" in self.STEPS

    def test_steam_is_connected_beforehand_not_over_vnc(self):
        # The README asks for Steam to be connected on Fanatical first, so the bot reports it instead of waiting.
        steam = self.STEPS.split('if action == "steam":', 1)[1].split('return "steam"', 1)[0]
        assert "_wait_for_vnc_login" not in steam and "FAN_LINKED_ACCOUNTS_URL" in steam
        assert self.STEPS.index('return "steam"') < self.STEPS.index("_wait_for_vnc_login(")

    @pytest.mark.parametrize("steps,expected", [
        ([], ("wait", -1)),
        ([{"type": "signin", "done": True}, {"type": "newsletter", "done": True}], ("ready", -1)),
        ([{"type": "signin", "done": True}, {"type": "newsletter", "done": False}], ("newsletter", 1)),
        ([{"type": "signin", "done": True}, {"type": "wishlistOnSteam", "done": False}], ("human", 1)),
        # Release review: Steam unlinked behind another step still blocks at once, before anything is ticked or asked.
        ([{"type": "signin", "done": True}, {"type": "wishlistOnSteam", "done": False},
          {"type": "steamConnect", "done": False}], ("steam", 2)),
        ([{"type": "newsletter", "done": False}, {"type": "steamConnect", "done": False}], ("steam", 1)),
        ([{"type": "steamConnect", "done": True}, {"type": "newsletter", "done": False}], ("newsletter", 1)),
    ])
    def test_the_next_step_is_decided_in_one_place(self, steps, expected):
        assert fanatical_next_step(steps) == expected

    def test_over_vnc_the_bot_waits_for_the_step_it_asked_for(self):
        # Waiting for every step would never end while a step the bot cannot do is still open.
        assert "asked_step_done" in self.STEPS and "_wait_for_vnc_login(asked_step_done" in self.STEPS
        assert '"failed:steam-not-linked"' in self.BLOCK.split('if steps == "steam":', 1)[1].split("return", 1)[0]

    def test_a_sold_out_giveaway_is_no_news(self):
        sold = self.BLOCK.split('if steps == "sold-out":', 1)[1].split("return", 1)[0]
        assert "self.notify_games.remove(notify_game)" in sold


class TestFanaticalNewsletter:
    """Unless FANATICAL_NEWSLETTER=true, only a subscription the bot's own claim made is taken back."""

    BLOCK = TestFanaticalClaimHonesty.BLOCK

    def test_the_calls_are_the_sites_own(self):
        assert "/api/crm/frontunsubscribe" in FAN_UNSUBSCRIBE_JS and "method: 'POST'" in FAN_UNSUBSCRIBE_JS
        # The account read is the one the site makes on every page load.
        assert "/api/user/refresh-auth" in FAN_NEWSLETTER_JS and "email_newsletter_pending" in FAN_NEWSLETTER_JS

    @pytest.mark.parametrize("before,after,expected", [
        (False, True, True),
        (True, True, False),     # you had it before the claim
        (False, False, False),   # the claim signed you up for nothing
        (None, True, False),     # unknown before: leave it alone
        (False, None, False),    # unknown after: leave it alone
    ])
    def test_it_unsubscribes_only_what_the_claim_added(self, before, after, expected):
        assert fanatical_should_unsubscribe(before, after) is expected

    def test_the_account_is_read_before_any_step_and_after_the_claim(self):
        # Read live 8.10: an old consent stays in the browser, so a step is no proof; the account before and after is.
        assert self.BLOCK.index("had_newsletter = None if cfg.fanatical_newsletter else") < self.BLOCK.index(
            "_fanatical_finish_steps(")
        # Release review: a claim that reached the checkout signs you up even when it is not confirmed after.
        after = self.BLOCK.split("was not confirmed as claimed", 1)[1]
        assert "fanatical_should_unsubscribe(" in after and "_fanatical_unsubscribe(" in after
        assert self.BLOCK.index("_fanatical_reveal_key(") < self.BLOCK.index("_fanatical_unsubscribe(")

    def test_the_decision_is_in_the_debug_log_and_a_blind_spot_is_a_warning(self):
        assert "Newsletter for '%s': before %s, after %s" in self.BLOCK
        assert "Could not check your newsletter after" in self.BLOCK

    def test_no_call_goes_out_without_the_sites_token(self):
        # The site's own client sends no Authorization header at all without a token.
        for js in (FAN_ORDERS_JS, FAN_ORDER_JS, FAN_REVEAL_JS, FAN_UNSUBSCRIBE_JS, FAN_NEWSLETTER_JS):
            assert js.index("if (!auth.token) return") < js.index("fetch(")

    def test_it_works_like_gog_newsletter(self):
        # Release review: false (the default) unsubscribes, true keeps it, the same way as GOG_NEWSLETTER.
        source = (Path(__file__).resolve().parent.parent / "src" / "core" / "config.py").read_text(encoding="utf-8")
        assert 'fanatical_newsletter: bool = _bool("FANATICAL_NEWSLETTER")' in source
        assert "had_newsletter = None if cfg.fanatical_newsletter else" in self.BLOCK
        assert "if not cfg.fanatical_newsletter:" in self.BLOCK


class TestFanaticalOutcomes:
    """How each end of the flow is reported."""

    BLOCK = TestFanaticalClaimHonesty.BLOCK

    def test_a_receipt_counts_when_the_account_cannot_confirm_it_but_only_an_authorised_one(self):
        assert 'if found or (outcome == "receipt" and orders is None and authorised):' in self.BLOCK

    @pytest.mark.parametrize("path,ok", [
        ("/en/receipt?utm_nooverride=1&authResult=AUTHORISED&merchantReference=6a0b1c2d3e4f5a6b7c8d9e0f", True),
        ("/en/receipt?authResult=authorised", True),
        ("/en/receipt?authResult=REFUSED&merchantReference=6a0b1c2d3e4f5a6b7c8d9e0f", False),
        ("/en/receipt?authResult=CANCELLED", False),
        ("/en/receipt?merchantReference=6a0b1c2d3e4f5a6b7c8d9e0f", False),
        ("", False),
    ])
    def test_only_a_receipt_that_says_authorised_counts_alone(self, path, ok):
        # Fanatical shows a receipt page for refused and cancelled orders too (redux/ducks/checkout.js).
        assert fanatical_receipt_authorised(path) is ok

    def test_a_complete_order_from_the_list_is_kept_when_its_own_page_will_not_load(self):
        source = TestFanaticalClaimHonesty.SOURCE
        complete = source.split("async def _fanatical_complete_order", 1)[1].split("\n    async def ", 1)[0]
        assert "if listed_complete:" in complete and "if misses >= 2:" in complete

    def test_only_an_item_with_its_ids_is_revealed(self):
        assert 'bool(found["item"].get("_id"))' in self.BLOCK

    def test_a_page_without_steps_is_its_own_failure(self):
        assert 'if steps == "no-steps":' in self.BLOCK and '"failed:no-steps"' in self.BLOCK

    def test_a_dry_run_knows_a_sold_out_giveaway(self):
        dry = self.BLOCK.split("if cfg.dryrun:", 1)[1].split("return", 2)
        assert 'giveaway["soldOut"]' in dry[0] and "self.notify_games.remove(notify_game)" in dry[0]

    def test_a_checkout_you_finish_is_checked_against_the_account(self):
        assert 'elif outcome == "stuck" and orders is not None:' in self.BLOCK


class TestDlcPerStore:
    """GP_CLAIM_DLC was one switch for every store; each store now decides on DLC giveaways itself."""

    @pytest.fixture(autouse=True)
    def _all_off(self, monkeypatch):
        import src.stores.gamerpower as gp
        for name in gp.DLC_SWITCHES.values():
            monkeypatch.setattr(gp.cfg, name, False)
        self.gp, self.monkeypatch = gp, monkeypatch

    def test_each_store_follows_its_own_switch(self):
        self.monkeypatch.setattr(self.gp.cfg, "eg_claim_dlc", True)
        assert takes_dlc("epic") and not takes_dlc("steam") and not takes_dlc("microsoft")

    @pytest.mark.parametrize("store", ["alienware", "gog", "unknown", ""])
    def test_a_store_without_a_switch_never_takes_dlc(self, store):
        for name in self.gp.DLC_SWITCHES.values():
            self.monkeypatch.setattr(self.gp.cfg, name, True)
        assert not takes_dlc(store)

    @pytest.mark.parametrize("entry,store", [
        ({"instructions": "Log in to Alienware Arena and get your key", "platforms": "PC, Steam"}, "alienware"),
        ({"platforms": "PC, Steam"}, "steam"),
        ({"platforms": "PC, Epic Games Store"}, "epic"),
        ({"platforms": "Xbox One, Xbox Series X|S"}, "microsoft"),
        ({"platforms": "PC, Itch.io"}, "itchio"),
        ({"platforms": "PC, Nintendo Switch"}, "unknown"),
        ({"platforms": "PC"}, "unknown"),
        ({}, "unknown"),
    ])
    def test_where_a_dlc_most_likely_ends_before_any_lookup(self, entry, store):
        assert dlc_store_guess(entry) == store

    @pytest.mark.parametrize("store", ["itchio", "indiegala", "fanatical"])
    def test_sites_you_switch_on_yourself_take_dlc_without_a_switch(self, store):
        assert takes_dlc(store)

    def test_a_dlc_is_looked_up_only_with_a_price_and_its_store_in_the_run(self, monkeypatch):
        import src.core.selection as selection
        monkeypatch.setattr(selection, "_active", None)
        self.monkeypatch.setattr(self.gp.cfg, "steam_claim_dlc", True)
        priced = {"type": "DLC", "platforms": "PC, Steam", "worth": "$4.99"}
        # 13.10: every DLC free for good and every code for an item inside a game had no price.
        assert dlc_wanted(priced) and not dlc_wanted({**priced, "worth": "N/A"}) and not dlc_wanted({**priced, "worth": None})
        set_active_stores(["epic"])
        try:
            assert not dlc_wanted(priced)
        finally:
            reset_active_stores()


class TestRememberedRoutes:
    """A giveaway's link is looked up once in two weeks: 47 of 82 DLC on 13.10 were Alienware keys."""

    NOW = datetime(2026, 10, 13, tzinfo=timezone.utc)
    FEED = [
        {"title": "Space Game", "open_giveaway_url": "https://www.gamerpower.com/open/space-game", "type": "Game",
         "platforms": "PC, Steam"},
        {"title": "Skin Pack", "open_giveaway_url": "https://www.gamerpower.com/open/skin-pack", "type": "DLC",
         "platforms": "PC, Steam", "worth": "$4.99", "instructions": "Log in to Alienware Arena to get your key"},
        {"title": "Liveries", "open_giveaway_url": "https://www.gamerpower.com/open/liveries", "type": "DLC",
         "platforms": "PC, Steam", "worth": "$1.99"},
        {"title": "Starter Kit", "open_giveaway_url": "https://www.gamerpower.com/open/starter-kit", "type": "DLC",
         "platforms": "PC, Steam", "worth": "N/A"},
        {"title": "Stove Game", "open_giveaway_url": "https://www.gamerpower.com/open/stove-game", "type": "Game",
         "platforms": "PC"},
    ]
    ROUTES = {
        "Space Game": ("steam", "https://store.steampowered.com/app/1/space_game/"),
        "Liveries": ("steam", "https://store.steampowered.com/app/2/liveries/"),
        "Stove Game": ("unknown", "https://store.onstove.com/en/games/1"),
    }

    @pytest.mark.parametrize("route,fresh", [
        ({"store": "alienware", "url": "https://x", "at": "2026-10-01T00:00:00+00:00"}, True),
        ({"store": "alienware", "url": "https://x", "at": "2026-09-28T00:00:00+00:00"}, False),
        ({"store": "alienware", "url": "https://x"}, False),
        ({"store": "", "url": "https://x", "at": "2026-10-12T00:00:00+00:00"}, False),
        ({"store": "steam", "url": "https://x", "at": "not a date"}, False),
        (None, False),
        ("garbage", False),
    ])
    def test_a_route_is_trusted_for_two_weeks(self, route, fresh):
        assert route_is_fresh(route, self.NOW) is fresh

    def _discover(self, monkeypatch, tmp_path, routes_to, on=("steam_claim_dlc",), claimed=frozenset()):
        import src.core.selection as selection
        import src.stores.gamerpower as gp
        monkeypatch.setattr(gp.cfg, "_data_dir", tmp_path)
        monkeypatch.setattr(selection, "_active", None)
        for name in gp.DLC_SWITCHES.values():
            monkeypatch.setattr(gp.cfg, name, name in on)
        looked_up, feed = [], self.FEED

        class Answer:
            def raise_for_status(self):
                pass

            def json(self):
                return feed

        class Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url):
                return Answer()

        async def resolve(game):
            looked_up.append(game["title"])
            return routes_to[game["title"]]

        async def nothing_claimed():
            return set(claimed)

        monkeypatch.setattr(gp.httpx, "AsyncClient", Client)
        monkeypatch.setattr(gp, "_resolve_target", resolve)
        monkeypatch.setattr(gp, "_claimed_titles", nothing_claimed)
        routed = asyncio.run(gp.discover_giveaways())
        return {store: [g["title"] for g in games] for store, games in routed.items()}, looked_up

    def test_a_link_is_looked_up_once_and_an_alienware_dlc_not_at_all(self, monkeypatch, tmp_path):
        routed, looked_up = self._discover(monkeypatch, tmp_path, self.ROUTES)
        assert sorted(looked_up) == ["Liveries", "Space Game", "Stove Game"]
        assert routed["steam"] == ["Space Game", "Liveries"] and routed["unknown"] == ["Stove Game"]
        again, looked_up = self._discover(monkeypatch, tmp_path, self.ROUTES)
        assert looked_up == [] and again == routed

    def test_a_dlc_goes_only_where_its_store_takes_dlc(self, monkeypatch, tmp_path):
        routes = {**self.ROUTES, "Liveries": ("epic", "https://store.epicgames.com/p/liveries")}
        routed, _ = self._discover(monkeypatch, tmp_path, routes)
        assert "Liveries" not in sum(routed.values(), [])
        # Switching Epic's DLC on later takes effect at once, from the remembered route.
        routed, looked_up = self._discover(monkeypatch, tmp_path, routes, on=("steam_claim_dlc", "eg_claim_dlc"))
        assert routed["epic"] == ["Liveries"] and looked_up == []

    def test_a_failed_lookup_is_tried_again_next_run(self, monkeypatch, tmp_path):
        failed = {**self.ROUTES, "Space Game": ("unknown", self.FEED[0]["open_giveaway_url"].lower())}
        self._discover(monkeypatch, tmp_path, failed)
        _, looked_up = self._discover(monkeypatch, tmp_path, self.ROUTES)
        assert looked_up == ["Space Game"]

    def test_a_skip_is_told_once_then_kept_quiet(self, monkeypatch, tmp_path, caplog):
        routes = {**self.ROUTES, "Liveries": ("epic", "https://store.epicgames.com/p/liveries")}
        with caplog.at_level("INFO", logger="fgc.gamerpower"):
            self._discover(monkeypatch, tmp_path, routes)
            first = caplog.text
            caplog.clear()
            self._discover(monkeypatch, tmp_path, routes)
        assert "takes no DLC giveaways" in first and "extra game(s)" in first
        assert "takes no DLC giveaways" not in caplog.text and "extra game(s)" not in caplog.text

    def test_only_a_whole_title_already_done_hides_a_giveaway(self, monkeypatch, tmp_path):
        routed, _ = self._discover(monkeypatch, tmp_path, self.ROUTES, claimed={"space"})
        assert "Space Game" in routed["steam"]
        routed, _ = self._discover(monkeypatch, tmp_path, self.ROUTES, claimed={title_key("Space Game")})
        assert "Space Game" not in routed.get("steam", [])


class TestDuplicateTitles:
    """TODO 39: titles were matched by fragment, so a claimed "DOOM" hid "Doomtrooper CCG Card Pack" on 13.10."""

    @pytest.mark.parametrize("owned,giveaway", [
        ("DOOM", "DOOM 3"),
        ("Pony Island", "Pony Island 2: Panda Circuit"),
        ("Far Cry 3", "Far Cry 3 Blood Dragon (Steam) Giveaway"),
        ("DOOM", "Doomtrooper CCG Card Pack"),
    ])
    def test_another_part_of_a_series_is_its_own_game(self, owned, giveaway):
        assert title_key(owned) != title_key(giveaway)

    @pytest.mark.parametrize("owned,giveaway", [
        ("TerraScape", "TerraScape (Epic Games)"),
        ("Leaper (IndieGala)", "Leaper (IndieGala)"),
        ("Sausage Hunter", "Sausage Hunter (Indiegala)"),
        ("Dual Chroma: Academy Carols", "Dual Chroma: Academy Carols (itch.io)"),
        ("Gear.Club Unlimited 3 - Gear.Club Signature Pack", "Gear.Club Unlimited 3 - Gear.Club Signature Pack Steam Giveaway"),
        ("Rotwood: Drakin Armoury Pack", "Rotwood: Drakin Armoury Pack (Steam) Giveaway"),
    ])
    def test_the_same_game_with_gamerpowers_tags_still_matches(self, owned, giveaway):
        assert title_key(owned) == title_key(giveaway)

    def test_a_title_with_no_latin_letters_never_matches(self):
        # It normalises to nothing, and nothing used to be a fragment of every title.
        assert title_key("東方紅魔郷") == "" and title_key(None) == ""


class TestItchBundles:
    """GamerPower's "Free itch.io Games Bundle" failed every run: itch.io hands a free bundle out as downloads only."""

    def test_a_bundle_page_is_known_by_its_number(self):
        from src.stores.gamerpower import itch_bundle_number
        assert itch_bundle_number("https://itch.io/b/3955/itching-for-games-3") == "3955"
        assert itch_bundle_number("https://dev.itch.io/b/12") == "" and itch_bundle_number("https://itch.io/s/1/sale") == ""
        assert itch_bundle_number("https://evil.example/b/3955") == ""

    def test_every_bundle_gets_an_id_of_its_own(self):
        source = (Path(__file__).resolve().parent.parent / "src" / "stores" / "gamerpower.py").read_text(encoding="utf-8")
        assert 'game_id = f"itch.io/b/{bundle}" if bundle else (itch_game_id(url) or giveaway_url)' in source

    def test_only_the_free_path_is_ever_pressed(self):
        from src.stores.gamerpower import ITCH_CLAIM_CONTROLS, ITCH_NO_THANKS
        # The box also holds "Pay with Card", "Pay with PayPal", "Add $5" and "Add $20"; the finder knows only this one.
        assert ".direct_download_btn" in ITCH_NO_THANKS and "/no thanks/i" in ITCH_NO_THANKS
        assert "checkout_btn" not in ITCH_NO_THANKS and "add_btn" not in ITCH_NO_THANKS
        # The claim controls of the games inside are counted for the log, never clicked.
        assert ".click(" not in ITCH_CLAIM_CONTROLS and ITCH_CLAIM_CONTROLS.strip().endswith(".length")

    class _Page:
        def __init__(self, free_path=True, end_date=""):
            self.free_path, self.visited, self.end_date = free_path, [], end_date

        async def evaluate(self, script):
            if "init_Bundle" in script:
                return self.end_date
            if "direct_download_btn" in script:
                return self.free_path
            if script.strip().endswith(".length"):
                return 0
            return ""

        async def get(self, url):
            self.visited.append(url)

    def _walk(self, free_path=True, button=True, end_date=""):
        from src.stores.gamerpower import GamerPowerClaimer
        clicks, page = [], self._Page(free_path, end_date)

        async def click(finder, label):
            clicks.append(label)
            return button

        async def nothing(*args, **kwargs):
            return "page"

        stub = type("Stub", (), {})()
        stub.page, stub._click_like_a_hand, stub.sleep, stub._page_brief = page, click, nothing, nothing
        walked = asyncio.run(GamerPowerClaimer._itch_claim_bundle(stub, "Free itch.io Games Bundle"))
        return walked, clicks, page.visited

    def test_the_free_path_ends_as_a_download_only(self):
        # Live 2.11: after "No thanks" My purchases still said "You haven't purchased any bundles yet".
        walked, clicks, visited = self._walk()
        assert walked == "download-only" and clicks == ["Get the Bundle", "No thanks, just take me to the downloads"]
        assert visited == []

    def test_without_a_free_path_nothing_more_is_pressed(self):
        walked, clicks, visited = self._walk(free_path=False)
        assert walked == "not-free" and clicks == ["Get the Bundle"] and visited == []

    def test_a_page_without_the_button_is_blocked(self):
        walked, clicks, _ = self._walk(button=False)
        assert walked == "blocked" and clicks == ["Get the Bundle"]

    def test_an_ended_bundle_is_not_a_failure(self):
        # #107: "Itching for Games 3" ended 21.11 and was reported as failed:unconfirmed on every run after.
        walked, clicks, _ = self._walk(button=False, end_date="2026-11-21 23:00:00")
        assert walked == "ended" and clicks == ["Get the Bundle"]

    def test_a_running_bundle_without_the_button_stays_blocked(self):
        walked, _, _ = self._walk(button=False, end_date="2999-01-01 00:00:00")
        assert walked == "blocked"

    def test_the_end_date_is_read_in_utc(self):
        from src.stores.gamerpower import bundle_ended
        end = "2026-11-21 23:00:00"
        assert bundle_ended(end, datetime(2026, 11, 21, 23, 0, tzinfo=timezone.utc)) is True
        assert bundle_ended(end, datetime(2026, 11, 21, 22, 59, tzinfo=timezone.utc)) is False
        assert bundle_ended("", None) is False and bundle_ended("soon", None) is False and bundle_ended(None, None) is False

    def test_the_end_is_read_from_the_bundle_script(self):
        from src.stores.gamerpower import ITCH_BUNDLE_END_JS
        # Live 7.12 on itch.io/b/3955: init_Bundle('#bundle_7368164', {"start_date":...,"end_date":"2026-11-21 23:00:00",...}).
        assert "init_Bundle" in ITCH_BUNDLE_END_JS and '"end_date"' in ITCH_BUNDLE_END_JS

    def test_an_ended_bundle_is_remembered_without_a_notification(self, monkeypatch):
        from src.stores import gamerpower as gp

        async def _yes(*_a, **_kw):
            return True

        async def _no(*_a, **_kw):
            return False

        async def _ended(_title):
            return "ended"

        remembered = []

        async def _remember(game_id, title, url, status):
            remembered.append((game_id, status))
            return True

        async def _nothing(*_a, **_kw):
            return None

        monkeypatch.setattr(gp.cfg, "dryrun", False)
        claimer = gp.GamerPowerClaimer.__new__(gp.GamerPowerClaimer)
        claimer.notify_games = []
        claimer.page = type("Page", (), {"get": staticmethod(_nothing)})()
        for name, stub in (("_itch_known_ended", _no), ("_itch_recently_download_only", _no), ("_itch_session_ready", _yes),
                           ("_itch_owns_this", _no), ("_itch_claim_bundle", _ended),
                           ("_remember_itchio", _remember), ("sleep", _nothing)):
            monkeypatch.setattr(claimer, name, stub)
        asyncio.run(claimer._claim_itchio_game({"title": "Free itch.io Games Bundle",
                                                "final_url": "https://itch.io/b/3955/itching-for-games-3"}))
        assert remembered == [("itch.io/b/3955", gp.ITCH_ENDED)] and claimer.notify_games == []

    def test_a_bundle_is_reported_once_as_a_download_only(self, monkeypatch):
        from src.stores import gamerpower as gp

        async def _yes(*_a, **_kw):
            return True

        async def _no(*_a, **_kw):
            return False

        async def _nothing(*_a, **_kw):
            return None

        async def _download_only(_title):
            return "download-only"

        remembered, loads = [], []

        async def _remember(game_id, title, url, status):
            remembered.append((game_id, status))
            return True

        async def _get(url):
            loads.append(url)

        monkeypatch.setattr(gp.cfg, "dryrun", False)
        claimer = gp.GamerPowerClaimer.__new__(gp.GamerPowerClaimer)
        claimer.notify_games = []
        claimer.page = type("Page", (), {"get": staticmethod(_get)})()
        for name, stub in (("_itch_known_ended", _no), ("_itch_recently_download_only", _no), ("_itch_session_ready", _yes),
                           ("_itch_owns_this", _no), ("_itch_claim_bundle", _download_only),
                           ("_remember_itchio", _remember), ("sleep", _nothing)):
            monkeypatch.setattr(claimer, name, stub)

        url = "https://itch.io/b/3955/itching-for-games-3"
        asyncio.run(claimer._claim_itchio_game({"title": "Free itch.io Games Bundle", "final_url": url}))
        assert remembered == [("itch.io/b/3955", "skipped:download-only")]
        assert claimer.notify_games[0]["status"] == gp.download_only_status(True)
        # No second visit to look for an ownership banner a bundle never gets.
        assert loads == [url]


class TestKnownDownloadOnlyIsNotOpenedAgain:
    """A download-only itch.io giveaway was opened and walked through on every run."""

    @pytest.fixture
    def db(self, monkeypatch, tmp_path):
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from src.core.database import Base
        from src.stores import gamerpower as gp

        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'fgc.db'}")

        async def create():
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        asyncio.run(create())
        monkeypatch.setattr(gp, "async_session", async_sessionmaker(engine, expire_on_commit=False))
        yield gp
        asyncio.run(engine.dispose())

    @staticmethod
    def _claimer(gp):
        claimer = gp.GamerPowerClaimer.__new__(gp.GamerPowerClaimer)
        claimer.user, claimer.notify_games = "GamerPower", []
        return claimer

    @staticmethod
    def _row(gp, status, days_ago, user="GamerPower"):
        from datetime import timedelta

        from src.core.database import ClaimedGame

        async def add():
            async with gp.async_session() as session:
                extra = {} if days_ago is None else {
                    "page_checked": (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()}
                session.add(ClaimedGame(store="itchio", user=user, game_id="itch.io/b/3955", title="Free itch.io Games Bundle",
                                        url="https://itch.io/b/3955/itching-for-games-3", status=status, extra=json.dumps(extra)))
                await session.commit()
        asyncio.run(add())

    @pytest.mark.parametrize("status,days,skipped", [
        ("skipped:download-only", 1, True), ("skipped:download-only", 4, False), ("skipped:download-only", None, False),
        ("failed:unconfirmed", 1, False), ("claimed", 1, False)])
    def test_only_a_download_only_read_lately_is_left_alone(self, db, status, days, skipped):
        self._row(db, status, days)
        assert asyncio.run(self._claimer(db)._itch_recently_download_only("itch.io/b/3955")) is skipped

    def test_another_user_s_row_does_not_count(self, db):
        self._row(db, "skipped:download-only", 1, user="someone else")
        assert asyncio.run(self._claimer(db)._itch_recently_download_only("itch.io/b/3955")) is False

    def test_a_known_download_only_is_not_opened_at_all(self, db):
        self._row(db, "skipped:download-only", 1)
        claimer, loads = self._claimer(db), []

        class Page:
            async def get(self, url):
                loads.append(url)
        claimer.page = Page()
        asyncio.run(claimer._claim_itchio_game({"title": "Free itch.io Games Bundle",
                                                "final_url": "https://itch.io/b/3955/itching-for-games-3"}))
        # Still listed as it was on the runs that opened it, which the summary hides unless asked to show it.
        assert loads == [] and claimer.notify_games == [{"title": "Free itch.io Games Bundle (Itch.io)", "url":
                                                         "https://itch.io/b/3955/itching-for-games-3", "status": "skipped:download-only"}]

    def test_a_known_ended_bundle_is_never_opened_or_reported(self, db):
        self._row(db, db.ITCH_ENDED, 30)
        claimer, loads = self._claimer(db), []

        class Page:
            async def get(self, url):
                loads.append(url)
        claimer.page = Page()
        asyncio.run(claimer._claim_itchio_game({"title": "Free itch.io Games Bundle",
                                                "final_url": "https://itch.io/b/3955/itching-for-games-3"}))
        assert loads == [] and claimer.notify_games == []

    def test_every_outcome_notes_when_the_page_was_read(self, db):
        from sqlalchemy import select

        from src.core.database import ClaimedGame

        claimer = self._claimer(db)
        assert asyncio.run(claimer._remember_itchio("itch.io/b/3955", "Free itch.io Games Bundle",
                                                    "https://itch.io/b/3955/", "skipped:download-only")) is True

        async def read():
            async with db.async_session() as session:
                return (await session.execute(select(ClaimedGame))).scalars().first()
        assert "page_checked" in json.loads(asyncio.run(read()).extra)


class TestASignInThatStaysClosedNamesWhatWaits:
    def test_a_key_is_called_a_key(self, monkeypatch):
        from src.core import run_state
        from src.stores.gamerpower import GamerPowerClaimer
        claimer = GamerPowerClaimer()

        async def nothing(*_a, **_kw):
            return False
        claimer.page = type("Page", (), {"evaluate": staticmethod(nothing)})()
        monkeypatch.setattr(claimer, "_human_challenge_present", nothing)
        monkeypatch.setattr(claimer, "_wait_for_vnc_login", nothing)
        assert asyncio.run(claimer._confirm_side_login("Fanatical", nothing, item="key", count=2)) is False
        # Review 7.11: two keys waiting were reported as one.
        assert [(store, item, n) for (store, _why, item), n in run_state.waiting_for_you().items()] == [("fanatical", "key", 2)]


class TestASignInWithoutCredentialsCountsWhatWaits:
    def test_the_keys_waiting_are_counted_too(self, monkeypatch):
        # Review 8.11: without FANATICAL_EMAIL only a debug line said a key was waiting.
        from src.core import run_state
        from src.stores import gamerpower as gp
        claimer = gp.GamerPowerClaimer()
        monkeypatch.setattr(gp.cfg, "fanatical_email", "")
        monkeypatch.setattr(gp.cfg, "fanatical_password", "")

        async def nothing(*_a, **_kw):
            return None

        async def no(*_a, **_kw):
            return False

        class Page:
            async def evaluate(self, _js):
                return ""

            async def get(self, _url):
                return None
        claimer.page = Page()
        for name, stub in (("sleep", nothing), ("_fanatical_signed_in", no), ("_wait_for_vnc_login", no),
                           ("_no_credentials_notice", lambda *_a: "")):
            monkeypatch.setattr(claimer, name, stub)
        assert asyncio.run(claimer._fanatical_session(gp.FAN_HOME_URL, item="key", count=2)) is False
        assert [(store, item, n) for (store, _why, item), n in run_state.waiting_for_you().items()] == [("fanatical", "key", 2)]


class TestAMissingFanaticalKeyIsFetchedLater:
    """Owner, 4.11: a key Fanatical did not show at the claim is read from Order History & Keys and goes to Steam."""

    @pytest.fixture
    def db(self, monkeypatch, tmp_path):
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from src.core.database import Base
        from src.stores import gamerpower as gp

        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'fgc.db'}")

        async def create():
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        asyncio.run(create())
        monkeypatch.setattr(gp, "async_session", async_sessionmaker(engine, expire_on_commit=False))
        monkeypatch.setattr(gp.cfg, "dryrun", False)
        yield gp
        asyncio.run(engine.dispose())

    @staticmethod
    def _row(gp, code=None, extra="{}", status="claimed", game_id="letter-quest-grimms-journey-remastered"):
        from src.core.database import ClaimedGame

        async def add():
            async with gp.async_session() as session:
                session.add(ClaimedGame(store="fanatical", user="GamerPower", game_id=game_id,
                                        title="Letter Quest: Grimm's Journey Remastered", url="", status=status,
                                        code=code, extra=extra))
                await session.commit()
        asyncio.run(add())

    @staticmethod
    def _read(gp):
        from sqlalchemy import select

        from src.core.database import ClaimedGame

        async def read():
            async with gp.async_session() as session:
                return (await session.execute(select(ClaimedGame))).scalars().first()
        return asyncio.run(read())

    def _claimer(self, gp, item=None, key="ABCDE-FGHIJ-KLMNO", signed_in=True, said="", status="COMPLETE"):
        claimer = gp.GamerPowerClaimer.__new__(gp.GamerPowerClaimer)
        claimer.user, claimer.notify_games, claimer.visits = "GamerPower", [], []
        claimer._fan_reveal_said = ""

        async def session(url, item="giveaway", count=1):
            claimer.visits.append(url)
            claimer.session_item = item
            return signed_in

        async def nothing(*_a, **_kw):
            return None

        async def get(url):
            claimer.visits.append(url)

        claimer.sleep = nothing
        claimer.page = type("Page", (), {"get": staticmethod(get)})()

        async def orders():
            return [{"_id": "o1", "status": "COMPLETE", "items": [{"name": "Letter Quest: Grimm's Journey Remastered"}]}]

        async def order_item(oid, game_id, title, ours=False):
            return {"oid": oid, "bid": None, "status": status, "item": item or {"_id": "p1", "drm": {"steam": True}}}

        async def reveal(found, title):
            claimer.revealed = True
            claimer._fan_reveal_said = said
            return key

        claimer._fanatical_session, claimer._fanatical_orders = session, orders
        claimer._fanatical_order_item, claimer._fanatical_reveal_key = order_item, reveal
        return claimer

    def test_a_claim_without_its_key_is_due_and_a_keyed_one_is_not(self, db):
        self._row(db)
        self._row(db, code="ABCDE-FGHIJ-KLMNO", game_id="spooky-cats")
        due = asyncio.run(self._claimer(db)._fanatical_keys_due())
        assert [row.game_id for row in due] == ["letter-quest-grimms-journey-remastered"]

    def test_the_key_from_the_orders_is_left_for_steam(self, db):
        from src.stores.steam import is_waiting_steam_key
        self._row(db)
        claimer = self._claimer(db)
        asyncio.run(claimer._fanatical_collect_keys(asyncio.run(claimer._fanatical_keys_due())))
        row = self._read(db)
        # The shop first, then Order History & Keys, the way a person gets there.
        assert claimer.visits == [db.FAN_HOME_URL, db.FAN_ORDERS_URL] and row.code == "ABCDE-FGHIJ-KLMNO"
        # A failed sign-in here is reported as a key waiting, not a giveaway.
        assert claimer.session_item == "key"
        assert is_waiting_steam_key(row.status, row.code, row.extra)

    def test_a_key_that_still_does_not_show_is_looked_for_again_later(self, db):
        self._row(db)
        claimer = self._claimer(db, key="")
        asyncio.run(claimer._fanatical_collect_keys(asyncio.run(claimer._fanatical_keys_due())))
        assert not self._read(db).code and asyncio.run(claimer._fanatical_keys_due()) == []

    def test_a_bundle_or_another_store_s_key_is_not_looked_for_again(self, db):
        self._row(db)
        claimer = self._claimer(db, item={"_id": "p1", "type": "bundle"})
        asyncio.run(claimer._fanatical_collect_keys(asyncio.run(claimer._fanatical_keys_due())))
        assert json.loads(self._read(db).extra)["key_skip"] and not self._read(db).code

    def test_an_e_mailed_code_is_left_to_you_at_once(self, db):
        # Only you can type that code; asking again would only send more mail.
        self._row(db)
        claimer = self._claimer(db, key="", said="email")
        asyncio.run(claimer._fanatical_collect_keys(asyncio.run(claimer._fanatical_keys_due())))
        assert "e-mails a code" in json.loads(self._read(db).extra)["key_skip"]

    def test_a_key_that_never_shows_is_given_up_after_five_looks(self, db):
        self._row(db, extra=json.dumps({"key_looks": 4}))
        claimer = self._claimer(db, key="")
        asyncio.run(claimer._fanatical_collect_keys(asyncio.run(claimer._fanatical_keys_due())))
        extra = json.loads(self._read(db).extra)
        assert extra["key_looks"] == 5 and "after 5 looks" in extra["key_skip"]

    def test_an_unfinished_order_is_not_revealed(self, db):
        self._row(db)
        claimer = self._claimer(db, status="INITIALISED")
        asyncio.run(claimer._fanatical_collect_keys(asyncio.run(claimer._fanatical_keys_due())))
        assert not getattr(claimer, "revealed", False) and not self._read(db).code

    def test_owned_rows_and_other_users_are_not_due(self, db):
        self._row(db, status="existed")
        self._row(db, game_id="other", status="claimed and activated")
        assert asyncio.run(self._claimer(db)._fanatical_keys_due()) == []

    def test_the_side_stores_run_even_when_gamerpower_found_nothing_new(self):
        # Review 4.11: "if sides and routed" never reached the key look once every giveaway was done.
        source = (Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")
        side = source.split("# Last: the sites with no module of their own", 1)[1][:400]
        assert "if sides:" in side and "if sides and routed:" not in source

    def test_a_dry_run_reveals_nothing(self, db, monkeypatch):
        monkeypatch.setattr(db.cfg, "dryrun", True)
        self._row(db)
        claimer = self._claimer(db)
        asyncio.run(claimer._fanatical_collect_keys(asyncio.run(claimer._fanatical_keys_due())))
        assert claimer.visits == [] and not self._read(db).code

    def test_fanatical_opens_for_a_missing_key_alone(self, monkeypatch):
        from src.stores import gamerpower as gp
        claimer, started, collected = gp.GamerPowerClaimer.__new__(gp.GamerPowerClaimer), [], []

        async def due():
            return ["row"]

        async def start(*_a, **_kw):
            started.append(True)

        async def collect(rows):
            collected.append(rows)

        async def nothing(*_a, **_kw):
            return None

        claimer.notify_games = []
        monkeypatch.setattr(claimer, "_fanatical_keys_due", due)
        monkeypatch.setattr(claimer, "_side_store_selected", lambda store: store == "fanatical")
        monkeypatch.setattr(claimer, "start_browser", start)
        monkeypatch.setattr(claimer, "_fanatical_collect_keys", collect)
        monkeypatch.setattr(claimer, "close_browser", nothing)
        asyncio.run(claimer.run({}))
        assert started == [True] and collected == [["row"]]

    def test_a_fanatical_prompt_nobody_answered_skips_the_key_look(self, monkeypatch):
        from src.core import run_state
        from src.stores import gamerpower as gp
        claimer, collected = gp.GamerPowerClaimer.__new__(gp.GamerPowerClaimer), []

        async def due():
            return ["row"]

        async def nothing(*_a, **_kw):
            return None

        async def collect(rows):
            collected.append(rows)

        claimer.notify_games = []
        run_state.mark_unanswered("fanatical")
        monkeypatch.setattr(claimer, "_fanatical_keys_due", due)
        monkeypatch.setattr(claimer, "_side_store_selected", lambda store: store == "fanatical")
        monkeypatch.setattr(claimer, "start_browser", nothing)
        monkeypatch.setattr(claimer, "_fanatical_collect_keys", collect)
        monkeypatch.setattr(claimer, "close_browser", nothing)
        asyncio.run(claimer.run({}))
        assert collected == []


class TestARejectedIndieGalaPassword:
    """Live 15.12: IndieGala answered "[e1110] Invalid username or password." after the captcha was ticked."""

    SAID_1512 = {"url": "/login", "form": True, "messages": [" Invalid username or password.\nOK", "OK"], "codes": []}

    @pytest.mark.parametrize("says,expected", [
        (SAID_1512, True), ({"messages": [], "codes": ["[e1110] Invalid username or password."]}, True),
        ({"messages": ["[e030] Please answer the captcha"], "codes": []}, False), ({}, False), ("text", False), (None, False)])
    def test_only_a_wrong_pair_counts(self, says, expected):
        from src.stores.gamerpower import login_rejected
        assert login_rejected(says) is expected

    def test_the_same_pair_is_not_sent_again_in_the_run(self, monkeypatch):
        import asyncio
        from src.stores import gamerpower as gpm
        claimer, logins = gpm.GamerPowerClaimer(), []
        monkeypatch.setattr(gpm.cfg, "indiegala_email", "a@b.c")
        monkeypatch.setattr(gpm.cfg, "indiegala_password", "pw")

        async def signed_out():
            return False

        async def login(email, password):
            logins.append(email)
            claimer._ig_rejected = True

        async def confirm(*args, **kwargs):
            raise AssertionError("no hand-over after a rejected password")
        claimer._ig_logged_in, claimer._indiegala_login, claimer._confirm_side_login = signed_out, login, confirm
        assert asyncio.run(claimer._ig_sign_in("https://www.indiegala.com/")) is False
        assert asyncio.run(claimer._ig_sign_in("https://www.indiegala.com/")) is False
        assert logins == ["a@b.c"]


def test_a_covered_login_is_tried_again():
    # Live 15.12: right after the tick the folding captcha box covered LOGIN, and one try gave up.
    source = Path(__file__).resolve().parent.parent.joinpath("src", "stores", "gamerpower.py").read_text(encoding="utf-8")
    login = source.split("async def _indiegala_login", 1)[1].split("\n    async def ", 1)[0]
    assert "for attempt in range(3):" in login and login.index("range(3)") < login.index("_click_like_a_hand(IG_LOGIN_BUTTON")



def test_a_rejected_password_is_a_login_failure_in_the_summary():
    # "failed:login" is never hidden by NOTIFY_HIDE_PATTERN nor quieted as a repeat.
    source = Path(__file__).resolve().parent.parent.joinpath("src", "stores", "gamerpower.py").read_text(encoding="utf-8")
    claim = source.split("async def _claim_indiegala_game", 1)[1].split("\nasync def ", 1)[0]
    assert 'if self._ig_rejected:\n                    notify_game["status"] = "failed:login"' in claim
