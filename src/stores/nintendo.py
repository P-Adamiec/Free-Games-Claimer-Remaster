"""My Nintendo module: signs in on my.nintendo.com like a person and collects the Platinum Points its missions hand out (#94, only when STORES names it).

Nothing is bought or subscribed to, the only redemption is a new account's one-time tutorial reward, and Nintendo's terms forbid bots (DISCLAIMER.md).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
import logging
import random
import re

from sqlalchemy import select

from src.core.claimer import RECHECK_DAYS, BaseClaimer, account_key, older_than, row_extra
from src.core.config import cfg
from src.core.database import ClaimedGame, async_session, get_or_create
from src.core.url_security import url_has_allowed_host

logger = logging.getLogger("fgc.nintendo")

URL_HOME = "https://my.nintendo.com/"
URL_MISSIONS = "https://my.nintendo.com/missions"
STORE_HOST = "my.nintendo.com"
LOGIN_HOST = "accounts.nintendo.com"

# Signed out, My Nintendo shows its own sign-in buttons, one in the header and one in the page (live 7.12).
SIGN_IN_CLASSES = ".signInButton, .NHeader_login"
# The page's own button first: the header's one can sit in a folded menu above the page (live 7.12).
SIGN_IN_BUTTON = ("() => { const shown = s => [...document.querySelectorAll(s)].find(b => {"
                  " const r = b.getBoundingClientRect(); return r.width > 0 && r.bottom > 0; });"
                  " return shown('.signInButton') || shown('.NHeader_login'); }")
# Signed in, the header carries your nickname in place of them (live 8.12).
SESSION_JS = f"""JSON.stringify({{
    host: location.host,
    account: [...document.querySelectorAll('.NHeader_plugin')].some(b => b.getClientRects().length > 0),
    signInButton: [...document.querySelectorAll({json.dumps(SIGN_IN_CLASSES)})].some(b => b.getClientRects().length > 0),
}})"""
# The page is drawn by script, so a read before its header is there says nothing.
SESSION_READS = 4

# Nintendo Account's sign-in form (live 7.12): one page for both fields, then a code by e-mail for a new browser.
LOGIN_ID = "#login-form-id"
LOGIN_PASSWORD = "#login-form-password"
LOGIN_SUBMIT = "() => [...document.querySelectorAll('button[type=submit].c-btn-primary')].find(b => b.getClientRects().length)"
LOGIN_STATE_JS = r"""JSON.stringify((() => {
    const vis = e => !!e && e.getClientRects().length > 0;
    return {
        host: location.host,
        form: vis(document.querySelector('#login-form-id')) || vis(document.querySelector('#login-form-password')),
        code: [...document.querySelectorAll('input')].some(i => vis(i) && i.type !== 'hidden'
            && (i.autocomplete === 'one-time-code' || /code|otp|pin/i.test(i.name + i.id) || i.maxLength === 6)),
        error: [...document.querySelectorAll('[class*="error" i], [role=alert]')].some(e => vis(e) && (e.innerText || '').trim()),
    };
})())"""
# How long the form gets to hand you back to My Nintendo.
LOGIN_WAIT = 40


# A first visit's welcome is passed by its Start, never the "Redeem points" the same .startBtn carries later (live 8.12 and 9.12).
WELCOME_START = "() => [...document.querySelectorAll('.startBtn')].find(b => b.getClientRects().length && /^start$/i.test((b.innerText || '').trim()))"
MISSIONS_LINK = "() => [...document.querySelectorAll('a.MainNav_button.getPoint')].find(a => a.getClientRects().length)"
# The classes of the tutorial's shown windows and tips: a new account's step 2 dims every page until its Tutorial reward is picked (live 9.12).
TUTORIAL_CLASSES_JS = ("[...document.querySelectorAll('[class*=\"Tutorial\"]')].filter(e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; })"
                       ".map(e => String(e.className).slice(0, 80)).slice(0, 8)")
MISSIONS_JS = r"""JSON.stringify({
    path: location.pathname,
    tutorial: __TUTORIAL__,
    points: (document.querySelector('.CurrentPoints_item-platinum')?.innerText || '').trim(),
    missions: [...document.querySelectorAll('li.MissionItem')].map(li => {
        const button = li.querySelector('button.MissionItem_receiveButton');
        return {
            title: (li.querySelector('.MissionItem_title')?.innerText || '').trim(),
            points: (li.querySelector('.MissionItem_points')?.innerText || '').trim(),
            collect: !!button && !button.disabled && button.getClientRects().length > 0,
        };
    }),
})""".replace("__TUTORIAL__", TUTORIAL_CLASSES_JS)
MISSION_READS = 4
# What sits over a button that cannot be clicked, for the log.
COVER_JS = r"""JSON.stringify((() => {
    const b = (__FINDER__)();
    if (!b) return { button: false };
    const r = b.getBoundingClientRect();
    const chain = [];
    for (let e = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2); e && chain.length < 6; e = e.parentElement)
        chain.push(e.tagName + '.' + String(e.className).slice(0, 50));
    return { button: true, over: chain };
})())"""
# After a collect Nintendo shows a congrats card (live 9.12); the tutorial's own window is left to `_pass_tutorial()`, Escape does not close it.
OVERLAY_JS = r"""JSON.stringify((() => {
    const vis = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
        return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
    const windows = [...document.querySelectorAll('[role=dialog], [aria-modal=true], [class*="Modal"], [class*="modal"], [class*="Dialog"]')];
    // The welcome's window once it offers Redeem points instead of Start (live 9.12).
    const welcome = [...document.querySelectorAll('.startBtn')].filter(b => vis(b) && !/^start$/i.test((b.innerText || '').trim())).map(b => b.parentElement);
    const open = [...windows, ...welcome].filter(e => e && vis(e) && !e.closest('[class*="Tutorial"]'));
    return { open: open.length > 0, cls: open.slice(0, 4).map(e => String(e.className).slice(0, 60)),
             buttons: open.flatMap(e => [...e.querySelectorAll('button, a')].filter(vis).map(b => (b.innerText || '').trim().slice(0, 30))).slice(0, 8) };
})())"""

# The tutorial's step 2 is passed like a person: its window's button, the Redeem points icon, the Tutorial reward category, its one card (live 10.12).
TUTORIAL_WINDOW_BUTTON = "() => [...document.querySelectorAll('[class*=\"TutorialModal\"] .startBtn')].find(b => b.getClientRects().length)"
REWARDS_LINK = "() => [...document.querySelectorAll('a.MainNav_button.usePoint')].find(a => a.getClientRects().length)"
URL_REWARDS = "https://my.nintendo.com/reward_categories"
TUTORIAL_PATH = "/reward_categories/tutorial"
TUTORIAL_CATEGORY = "() => [...document.querySelectorAll('a.RewardFilter-tutorial')].find(a => a.getClientRects().length)"
# The Tutorial reward is a Point Box for 50 Platinum Points (live 10.12); anything dearer is never redeemed.
TUTORIAL_MAX_POINTS = 50
# Its database row: once Redeem was pressed, no later run presses it again.
TUTORIAL_ID = "tutorial-reward"
TUTORIAL_PAGE_JS = r"""JSON.stringify({
    path: location.pathname,
    tutorial: __TUTORIAL__,
    points: (document.querySelector('.CurrentPoints_item-platinum')?.innerText || '').trim(),
    cards: [...document.querySelectorAll('a.RewardItem_container')].filter(a => a.getClientRects().length).map(a => ({
        href: (a.getAttribute('href') || '').split('?')[0],
        title: (a.querySelector('.RewardItem_title')?.innerText || '').trim(),
        cost: (a.querySelector('.RewardItem_pointValue')?.innerText || '').trim() })),
})""".replace("__TUTORIAL__", TUTORIAL_CLASSES_JS)
REDEEM_BUTTON = "() => [...document.querySelectorAll('button.RewardAction_get')].find(b => b.getClientRects().length && !b.disabled)"
# The reward's own windows after Redeem, one list for the read and the click so both mean the same button; the tutorial's tips are not among them.
SHOWN = "(e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e); return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; })"
REWARD_WINDOWS = ("[...document.querySelectorAll('[role=dialog], [aria-modal=true], [class*=\"Modal\"], [class*=\"Dialog\"]')]"
                  f".filter(w => {SHOWN}(w) && !w.closest('[class*=\"Tutorial\"]'))")
PRIMARY = "[...w.querySelectorAll('button.btn-primary, a.btn-primary')]"
REWARD_JS = r"""JSON.stringify((() => {
    const vis = __SHOWN__;
    const text = e => (e?.innerText || '').trim().replace(/\s+/g, ' ');
    return {
        path: location.pathname,
        tutorial: __TUTORIAL__,
        points: text(document.querySelector('.CurrentPoints_item-platinum')),
        cost: text(document.querySelector('.RewardPoint_main .pointValue')),
        redeem: [...document.querySelectorAll('button.RewardAction_get')].some(b => vis(b) && !b.disabled),
        inputs: [...document.querySelectorAll('input, select, textarea')].filter(i => vis(i) && i.type !== 'hidden').length,
        windows: __WINDOWS__.map(w => ({ cls: String(w.className).slice(0, 60), text: text(w).slice(0, 1000),
            primary: __PRIMARY__.some(b => vis(b) && !b.disabled) })),
    };
})())""".replace("__TUTORIAL__", TUTORIAL_CLASSES_JS).replace("__SHOWN__", SHOWN).replace("__WINDOWS__", REWARD_WINDOWS).replace("__PRIMARY__", PRIMARY)
REWARD_WINDOW_BUTTON = f"() => {REWARD_WINDOWS}.flatMap(w => {PRIMARY}).find(b => {SHOWN}(b) && !b.disabled)"
# How many reads after Redeem wait for the page to take the points or show its window.
TUTORIAL_STEPS = 4
MONEY = re.compile(r"[$€£¥]|\b(buy|purchase|payment|pay|address|shipping)\b", re.I)

# The home page's Mii scene draws a gift for the weekly sign-in bonus; its own link over the drawing collects it (live 15.12).
PRESENT_LINK = "() => [...document.querySelectorAll('.MiiStage_btns a.pointPresent')].find(a => { const r = a.getBoundingClientRect(); return r.width > 0 && r.height > 0; })"
PRESENT_JS = f"""JSON.stringify((() => {{ const a = ({PRESENT_LINK})(); return a ? {{ shown: true, cls: String(a.className), href: a.getAttribute('href') || '' }} : {{ shown: false }}; }})())"""
# Nintendo answers with "Points collected!" and one line per gift, each with its points.
GIFTS_JS = r"""JSON.stringify((() => {
    const box = [...document.querySelectorAll('.ModalGifts')].find(e => e.getClientRects().length);
    return box ? { title: (box.querySelector('.ModalGifts_title')?.innerText || '').trim(), text: (box.innerText || '').replace(/\s+/g, ' ').trim() } : {};
})())"""
GIFTS_OK = "() => [...document.querySelectorAll('.ModalGifts .Modal_okButton')].find(b => b.getClientRects().length)"


# A home page without a Mii shows a "Set a Mii" sign leading to Mii Studio (live 15.12).
MII_UNSET = "() => [...document.querySelectorAll('.MiiStage_btns a.miiUnset')].find(a => { const r = a.getBoundingClientRect(); return r.width > 0 && r.height > 0; })"
MII_HOST = "studio.mii.nintendo.com"
# Mii Studio, live 15.12: a new Mii is a style, Finish, then Save; a saved one is a tile, then "Select this Mii". Its "Back" signs you out.
MII_STATE_JS = r"""JSON.stringify({
    host: location.host,
    tile: [...document.querySelectorAll('button.c-mii-btn')].some(b => b.getClientRects().length),
    create: [...document.querySelectorAll('a.c-mii-new__btn')].some(a => a.getClientRects().length),
})"""
MII_TILE = "() => [...document.querySelectorAll('button.c-mii-btn')].find(b => b.getClientRects().length)"
MII_CREATE = "() => [...document.querySelectorAll('a.c-mii-new__btn')].find(a => a.getClientRects().length)"
MII_FINISH = "() => document.querySelector('#complete-edit-button')"
MII_SAVE = "() => document.querySelector('#save-button')"
MII_SELECT = "() => [...document.querySelectorAll('button, a')].find(b => b.getClientRects().length && /^select this mii$/i.test((b.innerText || '').trim()))"
# Its own page then asks "Do you want to use this Mii with Nintendo Account?" with Yes and Cancel (live 15.12).
MII_YES = "() => [...document.querySelectorAll('button')].find(b => b.getClientRects().length && /^yes$/i.test((b.innerText || '').trim()))"

# Promotional e-mails live in Nintendo Account's privacy settings, as one switch that saves itself (live 15.12).
URL_ACCOUNT_PRIVACY = "https://accounts.nintendo.com/privacy"
EMAIL_ID = "promotional-emails"
EMAIL_CHANGE = "() => [...document.querySelectorAll('a')].find(a => (a.getAttribute('href') || '').endsWith('/email/opt_in') && a.getClientRects().length)"
EMAIL_SWITCH = "() => document.querySelector('#email-opt-in-edit-form-pc_dealsOptedIn')"
EMAIL_JS = r"""JSON.stringify((() => {
    const s = document.querySelector('#email-opt-in-edit-form-pc_dealsOptedIn');
    const vis = e => e.getClientRects().length > 0;
    return { path: location.pathname, found: !!s, on: !!s && s.classList.contains('isToggleOn'),
             dialogs: [...document.querySelectorAll('[role=dialog], [class*="odal"], [class*="ialog"]')].filter(vis).map(d => (d.innerText || '').trim().slice(0, 160)).slice(0, 3) };
})())"""


def session_state(state: dict | None) -> str:
    """in, out or unknown: your nickname or Nintendo's sign-in buttons in the header decide."""
    if not isinstance(state, dict) or state.get("host") != STORE_HOST:
        return "unknown"
    if state.get("account"):
        return "in"
    return "out" if state.get("signInButton") else "unknown"


def parse_points(text) -> int | None:
    """Points as the page writes them (+100, 1,250, 1.250, 1 250), None when there is no number."""
    digits = re.sub(r"[\s,.\u00a0+]", "", str(text or ""))
    return int(digits) if digits.isdigit() else None


def read_missions(state: dict | None) -> dict:
    """The Missions page as {loaded, points, missions: [{title, points, collect}]}; never raises."""
    state = state if isinstance(state, dict) else {}
    missions = []
    for item in state.get("missions") or []:
        if isinstance(item, dict) and str(item.get("title") or "").strip():
            missions.append({"title": str(item["title"]).strip(), "points": parse_points(item.get("points")) or 0,
                             "collect": item.get("collect") is True})
    loaded = str(state.get("path") or "").startswith("/missions") and bool(missions)
    return {"loaded": loaded, "points": parse_points(state.get("points")), "missions": missions, "tutorial": tutorial_step(state.get("tutorial"))}


def collect_finder(title: str) -> str:
    """A ready Collect points button of a mission with this title: two games can share one, such as "Clear the Prologue."."""
    return ("() => [...document.querySelectorAll('li.MissionItem')]"
            f".filter(li => (li.querySelector('.MissionItem_title')?.innerText || '').trim() === {json.dumps(title)})"
            ".map(li => li.querySelector('button.MissionItem_receiveButton'))"
            ".find(b => b && !b.disabled && b.getClientRects().length > 0)")


def ready_count(state: dict, title: str) -> int:
    """How many missions with this title offer Collect points."""
    return sum(1 for m in state["missions"] if m["title"] == title and m["collect"])


def login_screen(state: dict | None) -> str:
    """Where the sign-in stands: left, code, rejected, form or unknown; a puzzle is read by `_human_challenge_present()`."""
    if not isinstance(state, dict) or not state.get("host"):
        return "unknown"
    if state["host"] != LOGIN_HOST:
        return "left"
    if state.get("code"):
        return "code"
    if state.get("error") and state.get("form"):
        return "rejected"
    return "form" if state.get("form") else "unknown"


def tutorial_step(classes) -> str:
    """redeem while the tutorial points at Redeem points (its step 2, live 10.12), other for another step, "" without one."""
    shown = " ".join(str(c) for c in classes) if isinstance(classes, list) else ""
    if not shown.strip():
        return ""
    return "redeem" if re.search(r"-step2\b", shown) else "other"


def tutorial_reward(page: dict | None, points: int | None) -> dict | None:
    """The Tutorial reward category's one card as {href, title, cost}, None unless it is affordable and at most 50 points."""
    page = page if isinstance(page, dict) else {}
    cards = page.get("cards") if isinstance(page.get("cards"), list) else []
    if str(page.get("path") or "").rstrip("/") != TUTORIAL_PATH or tutorial_step(page.get("tutorial")) != "redeem" or len(cards) != 1:
        return None
    card = cards[0] if isinstance(cards[0], dict) else {}
    cost = parse_points(card.get("cost"))
    if not str(card.get("href") or "").startswith("/rewards/") or cost is None or cost > TUTORIAL_MAX_POINTS or points is None or cost > points:
        return None
    return {"href": str(card["href"]), "title": str(card.get("title") or "Tutorial reward").strip(), "cost": cost}


def card_finder(href: str) -> str:
    """The reward card leading to this address."""
    return ("() => [...document.querySelectorAll('a.RewardItem_container')]"
            f".find(a => a.getClientRects().length && (a.getAttribute('href') || '').split('?')[0] === {json.dumps(href)})")


def reward_problem(page: dict | None, card: dict, points: int | None) -> str:
    """Why the reward page must not be redeemed, "" when it is the tutorial's card at the price the category showed."""
    page = page if isinstance(page, dict) else {}
    if str(page.get("path") or "").rstrip("/") != card["href"]:
        return f"the page is {page.get('path')!r}, not the tutorial reward"
    cost = parse_points(page.get("cost"))
    if cost is None or cost != card["cost"] or cost > TUTORIAL_MAX_POINTS or points is None or cost > points:
        return f"the reward costs {page.get('cost')!r}, the category showed {card['cost']}, the balance is {points}"
    if tutorial_step(page.get("tutorial")) != "redeem":
        return "the tutorial no longer points at it"
    if page.get("inputs"):
        return "the page asks for details"
    return "" if page.get("redeem") is True else "it has no Redeem button"


def reward_taken(page: dict | None, before: int | None) -> bool:
    """True once the balance moved or the tutorial shows a later step; a tip that is only gone, or a page not read, proves nothing."""
    if not isinstance(page, dict) or not page.get("path"):
        return False
    now = parse_points(page.get("points"))
    return (now is not None and before is not None and now != before) or tutorial_step(page.get("tutorial")) == "other"


def read_gifts(window: dict | None) -> list:
    """The gifts Nintendo's "Points collected!" window lists, as [{title, points}]; [] when it is not open."""
    window = window if isinstance(window, dict) else {}
    text = str(window.get("text") or "")
    title = str(window.get("title") or "")
    if not text or not title:
        return []
    body = text[len(title):] if text.startswith(title) else text
    return [{"title": name.strip(), "points": int(points)} for name, points in re.findall(r"(.+?)\s*\+\s*(\d+)", body)
            if name.strip()]


def window_to_answer(page: dict | None) -> str:
    """The text of the reward's own window whose main button may be pressed, "" when there is none or it asks for details or money."""
    page = page if isinstance(page, dict) else {}
    windows = [w for w in page.get("windows") or [] if isinstance(w, dict)]
    if not str(page.get("path") or "").startswith("/rewards/") or page.get("inputs") \
            or any(MONEY.search(str(w.get("text") or "")) for w in windows):
        return ""
    return next((str(w.get("text") or "") or "(no text)" for w in windows if w.get("primary") is True), "")


class NintendoClaimer(BaseClaimer):
    store_name = "nintendo"
    # The tutorial is tried once per run.
    _tutorial_tried = False

    async def run(self) -> None:
        """Main entry point for the My Nintendo flow."""
        logger.debug("Starting My Nintendo flow")
        try:
            await self.start_browser(force_headful=True)
            await self.page.get(URL_HOME)
            await self.sleep(random.uniform(6, 9))
            if await self._human_challenge_present() and not await self._wait_out_challenge("My Nintendo"):
                logger.warning("A security check is blocking My Nintendo, trying again next run.")
                return

            if not await self._ensure_logged_in():
                logger.error("Aborting My Nintendo due to login failure.")
                return
            await self._collect_present()
            await self._collect()
            await self._set_mii()
            await self._email_choice()
        except Exception as exc:
            logger.exception("Fatal error during the My Nintendo flow")
            if cfg.notify_errors:
                await self.notify(f"{self.store_name} failed: {exc}")
        finally:
            await self.close_browser()

    # ------------------------------------------------------------------
    # Page helpers
    # ------------------------------------------------------------------

    async def _evaluate_json(self, script: str) -> dict:
        """Run a script that returns JSON.stringify(...) and parse it, {} when the page cannot be read."""
        try:
            raw = await self.page.evaluate(script)
            data = json.loads(raw) if isinstance(raw, str) else {}
            return data if isinstance(data, dict) else {}
        except Exception as exc:
            logger.debug("Could not read the Nintendo page: %s", exc)
            return {}

    async def _current_url(self) -> str:
        """The address the page is really on."""
        try:
            return str(await self.page.evaluate("location.href") or "")
        except Exception:
            return ""

    # ------------------------------------------------------------------
    # Missions
    # ------------------------------------------------------------------

    async def _read_missions(self) -> dict:
        """The Missions page, read a few times while it is still drawing."""
        state = read_missions({})
        for read in range(MISSION_READS):
            if read:
                await self.sleep(2)
            state = read_missions(await self._evaluate_json(MISSIONS_JS))
            # The balance can be drawn after the list, and a collect is confirmed by it.
            if state["loaded"] and state["points"] is not None:
                break
        return state

    async def _open_missions(self) -> bool:
        """Go to Missions like a person: past the first-visit welcome, then the points icon in the menu."""
        if await self._click_like_a_hand(WELCOME_START, "Nintendo: welcome Start"):
            await self.sleep(random.uniform(4, 7))
        await self._close_overlay()
        if await self._click_like_a_hand(MISSIONS_LINK, "Nintendo: Missions"):
            await self.sleep(random.uniform(6, 9))
        else:
            logger.debug("No Missions icon on the page, opening Missions by its address.")
            await self.page.get(URL_MISSIONS)
            await self.sleep(random.uniform(6, 9))
        return (await self._read_missions())["loaded"]

    async def _collect(self) -> None:
        """Press Collect points on every finished mission; a mission counts only once the points grew."""
        loaded = await self._open_missions()
        state = await self._read_missions()
        if state["tutorial"] == "redeem":
            state = await self._after_tutorial(state)
            if state is None:
                return
            loaded = state["loaded"]
        if not loaded:
            logger.warning("My Nintendo's missions did not load, trying again next run.")
            logger.debug("Missions page: %s", await self._page_brief())
            await self.take_screenshot("nintendo_missions")
            return
        ready = [m for m in state["missions"] if m["collect"]]
        logger.info("My Nintendo: %s Platinum Points, %d of %d mission(s) ready to collect.",
                    state["points"] if state["points"] is not None else "?", len(ready), len(state["missions"]))
        # The page's own button is the record: a collected mission no longer offers it, so nothing is kept in the database.
        for mission in ready:
            name = f"{mission['title']} (+{mission['points']} Platinum Points)"
            if cfg.dryrun:
                logger.info("[DRYRUN] Would collect '%s'.", name)
                self.notify_games.append({"title": name, "url": URL_MISSIONS, "status": "available (dry run)"})
                continue
            self.notify_games.append({"title": name, "url": URL_MISSIONS, "status": await self._collect_one(mission, state)})
            state = await self._read_missions()
            # A new account's first points bring the tutorial's step 2, which covers the rest (live 9.12).
            if state["tutorial"] == "redeem":
                state = await self._after_tutorial(state)
                if state is None:
                    return

    async def _after_tutorial(self, state: dict) -> dict | None:
        """Pass the tutorial once per run and come back to Missions; None while it still covers them."""
        logger.debug("My Nintendo's tutorial waits for its Tutorial reward (%s Platinum Points).", state["points"])
        if not self._tutorial_tried:
            self._tutorial_tried = True
            if not await self._pass_tutorial(state["points"]):
                return None
            await self._open_missions()
            state = await self._read_missions()
            if state["tutorial"] != "redeem":
                return state
        logger.warning("My Nintendo's tutorial still covers the missions after its reward, trying again next run.")
        await self.take_screenshot("nintendo_tutorial")
        return None

    async def _collect_one(self, mission: dict, state: dict) -> str:
        """One mission's Collect points with the mouse, confirmed by the page; claimed or failed:unconfirmed."""
        before, ready = state["points"], ready_count(state, mission["title"])
        await self._close_overlay()
        if not await self._click_like_a_hand(collect_finder(mission["title"]), f"Nintendo: Collect points ({mission['title']})"):
            logger.warning("Could not press Collect points for '%s', trying again next run.", mission["title"])
            logger.debug("What covers the Missions page: %s, at the button: %s", await self._evaluate_json(OVERLAY_JS),
                         await self._evaluate_json(COVER_JS.replace("__FINDER__", collect_finder(mission["title"]))))
            await self.take_screenshot("nintendo_collect_covered")
            return "failed"
        for read in range(2):
            await self.sleep(random.uniform(4, 7))
            after = await self._read_missions()
            gone = ready_count(after, mission["title"]) < ready
            # The balance is the proof: the window over the page keeps the old button in place until it closes (live 9.12).
            grew = before is not None and after["points"] is not None and after["points"] > before
            logger.debug("After Collect points for '%s' (read %d): one button fewer %s, points %s -> %s; page %s",
                         mission["title"], read + 1, gone, before, after["points"], await self._page_brief())
            if grew:
                logger.info("✓ Collected '%s': +%d Platinum Points.", mission["title"], after["points"] - before)
                await self._close_overlay()
                return "claimed"
        logger.warning("Collecting '%s' was not confirmed by the page, trying again next run.", mission["title"])
        await self.take_screenshot("nintendo_collect_unconfirmed")
        await self._close_overlay()
        return "failed:unconfirmed"

    async def _collect_present(self) -> None:
        """The home page's gift for the weekly sign-in bonus, pressed with the mouse; counted once Nintendo says the points were collected."""
        # A first visit's welcome covers the gift until its Start is pressed.
        if await self._click_like_a_hand(WELCOME_START, "Nintendo: welcome Start"):
            await self.sleep(random.uniform(4, 7))
        present = await self._evaluate_json(PRESENT_JS)
        logger.debug("Sign-in bonus gift on the home page: %s", present)
        if not present.get("shown"):
            return
        if cfg.dryrun:
            logger.info("[DRYRUN] Would collect the sign-in bonus gift on the home page.")
            self.notify_games.append({"title": "My Nintendo sign-in bonus", "url": URL_HOME, "status": "available (dry run)"})
            return
        if not await self._click_like_a_hand(PRESENT_LINK, "Nintendo: sign-in bonus gift"):
            logger.warning("Could not press the sign-in bonus gift on the home page, trying again next run.")
            await self.take_screenshot("nintendo_present")
            self.notify_games.append({"title": "My Nintendo sign-in bonus", "url": URL_HOME, "status": "failed"})
            return
        for read in range(1, 4):
            await self.sleep(random.uniform(2.5, 4))
            window = await self._evaluate_json(GIFTS_JS)
            gifts = read_gifts(window)
            logger.debug("After the sign-in bonus gift (read %d): %s", read, window)
            if gifts:
                for gift in gifts:
                    logger.info("✓ Collected '%s': +%d Platinum Points.", gift["title"], gift["points"])
                    self.notify_games.append({"title": f"{gift['title']} (+{gift['points']} Platinum Points)", "url": URL_HOME, "status": "claimed"})
                if await self._click_like_a_hand(GIFTS_OK, "Nintendo: OK"):
                    await self.sleep(random.uniform(1.5, 3))
                return
        logger.warning("The sign-in bonus gift was pressed, but Nintendo did not say the points were collected; trying again next run.")
        await self.take_screenshot("nintendo_present_unconfirmed")
        self.notify_games.append({"title": "My Nintendo sign-in bonus", "url": URL_HOME, "status": "failed:unconfirmed"})

    async def _pass_tutorial(self, points: int | None) -> bool:
        """A new account's one-time tutorial: its Tutorial reward of at most 50 points, picked with the mouse; True once the page took it."""
        if await self._click_like_a_hand(TUTORIAL_WINDOW_BUTTON, "Nintendo: tutorial window"):
            await self.sleep(random.uniform(3, 5))
        if await self._click_like_a_hand(REWARDS_LINK, "Nintendo: Redeem points"):
            await self.sleep(random.uniform(6, 9))
        else:
            logger.debug("No Redeem points icon on the page, opening the rewards by their address.")
            await self.page.get(URL_REWARDS)
            await self.sleep(random.uniform(6, 9))
        if not await self._click_like_a_hand(TUTORIAL_CATEGORY, "Nintendo: Tutorial reward"):
            return await self._tutorial_failed("no Tutorial reward under Redeem points")
        await self.sleep(random.uniform(6, 9))
        category = await self._evaluate_json(TUTORIAL_PAGE_JS)
        balance = parse_points(category.get("points"))
        balance = points if balance is None else balance
        card = tutorial_reward(category, balance)
        logger.debug("Tutorial reward category: %s, balance %s, chosen %s", category, balance, card)
        if balance is None:
            return await self._tutorial_failed("the balance could not be read")
        if not card:
            return await self._tutorial_failed("its one reward of at most 50 points is not there")
        if not await self._click_like_a_hand(card_finder(card["href"]), f"Nintendo: {card['title']}"):
            return await self._tutorial_failed(f"'{card['title']}' could not be opened")
        await self.sleep(random.uniform(6, 9))
        reward = await self._evaluate_json(REWARD_JS)
        before = parse_points(reward.get("points"))
        before = balance if before is None else before
        logger.debug("Tutorial reward page: %s", reward)
        problem = reward_problem(reward, card, before)
        if problem:
            return await self._tutorial_failed(problem)
        pressed = await self._balance_at_redeem()
        if pressed is not None and before < pressed:
            # Points went since an earlier Redeem, so that one was taken: never a second reward.
            return await self._tutorial_failed(f"its reward was redeemed in an earlier run ({pressed} -> {before} points)")
        name = f"{card['title']} from the tutorial (-{card['cost']} Platinum Points)"
        if cfg.dryrun:
            logger.info("[DRYRUN] Would redeem '%s' to finish My Nintendo's tutorial.", name)
            self.notify_games.append({"title": name, "url": URL_HOME, "status": "available (dry run)"})
            return False
        if not await self._click_like_a_hand(REDEEM_BUTTON, f"Nintendo: Redeem ({card['title']})"):
            return await self._tutorial_failed("its Redeem button could not be pressed")
        await self._remember_redeem(card["title"], before, "unknown")
        taken, answered = False, False
        for step in range(TUTORIAL_STEPS):
            await self.sleep(random.uniform(4, 7))
            after = await self._evaluate_json(REWARD_JS)
            taken = reward_taken(after, before)
            window = "" if taken or answered else window_to_answer(after)
            logger.debug("After Redeem (read %d): taken %s, window %r, page %s", step + 1, taken, window, after)
            await self.take_screenshot(f"nintendo_after_redeem_{step + 1}", failed=False)
            if taken:
                break
            if window:
                # A window is answered once: a second press could be a second reward.
                answered = await self._click_like_a_hand(REWARD_WINDOW_BUTTON, "Nintendo: the reward's window")
        if not taken:
            return await self._tutorial_failed("the page did not take the points after Redeem")
        await self._remember_redeem(card["title"], before, "claimed")
        logger.info("✓ My Nintendo's tutorial finished with '%s'.", name)
        self.notify_games.append({"title": name, "url": URL_HOME, "status": "claimed"})
        await self._close_overlay()
        return True

    async def _tutorial_failed(self, why: str) -> bool:
        """Log why the tutorial stopped, keep a screenshot and report it; the next run tries again."""
        logger.warning("Could not finish My Nintendo's tutorial (%s), so its missions wait; trying again next run.", why)
        logger.debug("Page at the tutorial: %s", await self._page_brief())
        await self.take_screenshot("nintendo_tutorial")
        self.notify_games.append({"title": "My Nintendo tutorial reward", "url": URL_HOME, "status": "failed"})
        return False

    async def _balance_at_redeem(self) -> int | None:
        """The balance saved when an earlier run pressed the tutorial's Redeem, None when none did."""
        async with async_session() as session:
            row = (await session.execute(select(ClaimedGame).where(
                ClaimedGame.store == self.store_name, ClaimedGame.user == self._account(),
                ClaimedGame.game_id == TUTORIAL_ID))).scalars().first()
        return parse_points(row_extra(row).get("balance")) if row else None

    async def _remember_redeem(self, title: str, balance: int, status: str) -> None:
        """Save that Redeem was pressed and the balance before it, so no later run redeems the tutorial twice."""
        async with async_session() as session:
            obj, created = await get_or_create(session, store=self.store_name, user=self._account(), game_id=TUTORIAL_ID,
                                               title=f"{title} (tutorial)", url=URL_HOME, status=status)
            obj.status, obj.extra = status, json.dumps({"balance": balance})
            await session.commit()
        logger.debug("DB %s the tutorial's Redeem (status=%s, balance before %s).", "stored" if created else "updated", status, balance)

    def _account(self) -> str:
        """The account the tutorial row is kept under: the sign-in setting, else the nickname."""
        return account_key(cfg.nintendo_email, self.user)

    async def _set_mii(self) -> None:
        """Give an account without a Mii a ready-made one with the mouse; done once the home page drops its "Set a Mii" sign."""
        if not cfg.nintendo_set_mii:
            return
        await self.page.get(URL_HOME)
        await self.sleep(random.uniform(6, 9))
        if not (await self._evaluate_json(f"JSON.stringify({{unset: !!({MII_UNSET})()}})")).get("unset"):
            logger.debug("My Nintendo already shows your Mii.")
            return
        if cfg.dryrun:
            logger.info("[DRYRUN] Would give your account a ready-made Mii.")
            self.notify_games.append({"title": "My Nintendo Mii", "url": URL_HOME, "status": "available (dry run)"})
            return
        steps = [(MII_UNSET, "Set a Mii")]
        if not await self._mii_steps(steps):
            return
        state = await self._evaluate_json(MII_STATE_JS)
        logger.debug("Mii Studio: %s", state)
        if not url_has_allowed_host(await self._current_url(), MII_HOST):
            await self._mii_failed("Set a Mii did not open Mii Studio")
            return
        if not state.get("tile"):
            style = random.choice(("#style0-button", "#style1-button"))
            if not await self._mii_steps([(MII_CREATE, "Create new Mii"), (f"() => document.querySelector('{style}')", "Mii style"),
                                          (MII_FINISH, "Finish"), (MII_SAVE, "Save")]):
                return
        if not await self._mii_steps([(MII_TILE, "your Mii"), (MII_SELECT, "Select this Mii")]):
            return
        # Yes is pressed only on the page that asks about this Mii.
        if "/export" not in await self._current_url():
            await self._mii_failed("Select this Mii did not ask to use it")
            return
        if not await self._mii_steps([(MII_YES, "Yes, use this Mii")]):
            return
        await self.page.get(URL_HOME)
        await self.sleep(random.uniform(6, 9))
        if (await self._evaluate_json(f"JSON.stringify({{unset: !!({MII_UNSET})()}})")).get("unset"):
            await self._mii_failed("the home page still asks for a Mii")
            return
        logger.info("✓ My Nintendo now shows your Mii.")

    async def _mii_steps(self, steps: list) -> bool:
        """Press each (finder, label) with the mouse, waiting for the page after each; False at the first that fails."""
        for finder, label in steps:
            if not await self._click_like_a_hand(finder, f"Nintendo: {label}"):
                return await self._mii_failed(f"'{label}' could not be pressed")
            await self.sleep(random.uniform(5, 8))
        return True

    async def _mii_failed(self, why: str) -> bool:
        """Log why the Mii was not set, keep a screenshot; the next run tries again."""
        logger.warning("Could not give your My Nintendo account a Mii (%s), trying again next run.", why)
        await self.take_screenshot("nintendo_mii")
        return False

    async def _email_choice(self) -> None:
        """Turn Nintendo's promotional e-mails on or off as NINTENDO_NEWSLETTER says; unset leaves them as you chose."""
        wanted = cfg.nintendo_newsletter
        if wanted is None or not await self._email_due(wanted):
            return
        word = "on" if wanted else "off"
        await self.page.get(URL_ACCOUNT_PRIVACY)
        await self.sleep(random.uniform(6, 9))
        if not url_has_allowed_host(await self._current_url(), "accounts.nintendo.com") \
                or not await self._click_like_a_hand(EMAIL_CHANGE, "Nintendo: E-mails from Nintendo"):
            logger.warning("Could not open Nintendo's e-mail settings, NINTENDO_NEWSLETTER waits for the next run.")
            await self.take_screenshot("nintendo_email")
            return
        await self.sleep(random.uniform(5, 8))
        state = await self._evaluate_json(EMAIL_JS)
        logger.debug("Promotional e-mails switch: %s", state)
        if not state.get("found"):
            logger.warning("Nintendo's e-mail settings show no promotional e-mails switch, NINTENDO_NEWSLETTER waits for the next run.")
            await self.take_screenshot("nintendo_email")
            return
        if state.get("on") is wanted:
            logger.debug("Promotional e-mails from Nintendo are already %s.", word)
            await self._remember_email(wanted)
            return
        if cfg.dryrun:
            logger.info("[DRYRUN] Would turn promotional e-mails from Nintendo %s.", word)
            self.notify_games.append({"title": "Nintendo promotional e-mails", "url": URL_ACCOUNT_PRIVACY, "status": "available (dry run)"})
            return
        if not await self._click_like_a_hand(EMAIL_SWITCH, f"Nintendo: promotional e-mails {word}"):
            logger.warning("Could not press Nintendo's promotional e-mails switch, trying again next run.")
            await self.take_screenshot("nintendo_email")
            return
        for read in range(1, 4):
            await self.sleep(random.uniform(2.5, 4))
            state = await self._evaluate_json(EMAIL_JS)
            logger.debug("After the switch (read %d): %s", read, state)
            if state.get("found") and state.get("on") is wanted:
                logger.info("✓ Promotional e-mails from Nintendo turned %s (NINTENDO_NEWSLETTER).", word)
                await self._remember_email(wanted)
                return
        logger.warning("Nintendo's promotional e-mails switch did not stay %s, trying again next run.", word)
        await self.take_screenshot("nintendo_email")

    async def _email_due(self, wanted: bool) -> bool:
        """True unless the switch was seen as wanted within RECHECK_DAYS: account settings are not opened every run."""
        async with async_session() as session:
            row = (await session.execute(select(ClaimedGame).where(
                ClaimedGame.store == self.store_name, ClaimedGame.user == self._account(),
                ClaimedGame.game_id == EMAIL_ID))).scalars().first()
        extra = row_extra(row) if row else {}
        due = extra.get("wanted") is not wanted or older_than(extra.get("checked"), RECHECK_DAYS)
        logger.debug("Promotional e-mails %s.", "due for a look" if due else f"seen as wanted lately, next look within {RECHECK_DAYS} days")
        return due

    async def _remember_email(self, wanted: bool) -> None:
        """Note that the switch stood as wanted, so the next look waits RECHECK_DAYS."""
        async with async_session() as session:
            obj, _ = await get_or_create(session, store=self.store_name, user=self._account(), game_id=EMAIL_ID,
                                         title="Nintendo promotional e-mails", url=URL_ACCOUNT_PRIVACY, status="existed")
            obj.extra = json.dumps({"wanted": wanted, "checked": datetime.now(timezone.utc).isoformat()})
            await session.commit()

    async def _close_overlay(self) -> None:
        """Close the window Nintendo shows after a collect with Escape, else a click on the dimmed page beside it; never Redeem points."""
        for attempt in ("Escape", "backdrop"):
            state = await self._evaluate_json(OVERLAY_JS)
            if not state.get("open"):
                return
            logger.debug("A window covers the Missions page (%s, buttons %s), closing it with %s.", state.get("cls"), state.get("buttons"), attempt)
            if attempt == "Escape":
                await self._press_key("Escape", "Escape", 27)
            else:
                # Top right of the page, away from the centred window and its Redeem points button.
                width = await self.page.evaluate("innerWidth")
                await self._human_click((width if isinstance(width, (int, float)) else cfg.width) - random.uniform(40, 90), random.uniform(90, 140))
            await self.sleep(random.uniform(1.5, 3))
        if (await self._evaluate_json(OVERLAY_JS)).get("open"):
            logger.debug("The window after a collect stayed open; the next mission is read under it.")

    # ------------------------------------------------------------------
    # Sign-in
    # ------------------------------------------------------------------

    async def _is_logged_in(self) -> bool:
        """True when the header shows your nickname; it only reads, never navigates."""
        state, verdict = {}, "unknown"
        for read in range(SESSION_READS):
            if read:
                await self.sleep(2)
            state = await self._evaluate_json(SESSION_JS)
            verdict = session_state(state)
            if verdict != "unknown":
                break
        logger.debug("My Nintendo session: %s (%s)", verdict, state)
        return verdict == "in"

    async def _do_login(self) -> str:
        """Sign in from Nintendo's own button with the mouse and key by key; ok, code, challenge, rejected or failed."""
        if not await self._click_like_a_hand(SIGN_IN_BUTTON, "Nintendo: Sign in"):
            logger.debug("No sign-in button on the My Nintendo page: %s", await self._page_brief())
            return "failed"
        await self.sleep(random.uniform(6, 9))
        where = await self._current_url()
        # A Nintendo Account still signed in sends the click straight back, signed in; the caller checks the header.
        if url_has_allowed_host(where, STORE_HOST):
            logger.debug("The sign-in button led straight back to My Nintendo.")
            return "ok"
        if not url_has_allowed_host(where, LOGIN_HOST):
            logger.warning("Nintendo's sign-in did not open on its own site, the bot types nothing there.")
            logger.debug("Sign-in button led to %s", where.split("?")[0])
            return "failed"
        for selector, value, label in ((LOGIN_ID, cfg.nintendo_email, "e-mail or sign-in ID"),
                                       (LOGIN_PASSWORD, cfg.nintendo_password, "password")):
            if not await self._fill_field(selector, value, f"Nintendo: {label}"):
                logger.warning("Could not fill the %s field on Nintendo's sign-in page.", label)
                logger.debug("Nintendo sign-in page without the %s field: %s", label, await self._page_brief())
                return "failed"
        if not await self._click_like_a_hand(LOGIN_SUBMIT, "Nintendo: Sign in (form)"):
            await self._press_enter()
        return await self._login_outcome()

    async def _login_outcome(self) -> str:
        """Wait for the form to hand you back to My Nintendo, or read what it asks for instead."""
        for _ in range(LOGIN_WAIT // 2):
            await self.sleep(2)
            if url_has_allowed_host(await self._current_url(), STORE_HOST):
                return "ok"
        state = await self._evaluate_json(LOGIN_STATE_JS)
        screen = login_screen(state)
        logger.debug("Nintendo sign-in after the form: %s %s", screen, state)
        if screen in ("code", "rejected"):
            return screen
        # The shared check sees only a puzzle that shows, not reCAPTCHA's frame parked off the page.
        return "challenge" if await self._human_challenge_present() else "failed"

    async def _ensure_logged_in(self) -> bool:
        """Use the saved session, sign in from the settings, or hand over to you in noVNC."""
        if await self._is_logged_in():
            self.log_signed_in(cfg.nintendo_email or "NintendoUser")
            return True

        outcome = "failed"
        if cfg.nintendo_email and cfg.nintendo_password:
            outcome = await self._do_login()
            if outcome == "ok" and await self._is_logged_in():
                self.log_signed_in(cfg.nintendo_email)
                return True
            if outcome == "rejected":
                # A second try with the same password only adds a failed sign-in to the account.
                logger.error("Nintendo turned the e-mail or password down, check NINTENDO_EMAIL and NINTENDO_PASSWORD.")
                await self.take_screenshot("nintendo_login_rejected")
                return False
            if outcome == "challenge":
                await self._count_check(self.store_name, "reCAPTCHA on Nintendo's sign-in", puzzle=True)
        else:
            logger.warning("NINTENDO_EMAIL / NINTENDO_PASSWORD are not set, manual login needed.")

        if outcome == "code":
            logger.info("Nintendo e-mailed you a code for this new browser, waiting for you in noVNC.")
            custom_msg = self._vnc_notice("Nintendo: code from your e-mail",
                                          "Type the code Nintendo just e-mailed you into the browser. It is asked once for a new browser.")
        else:
            custom_msg = self._vnc_notice("Nintendo: login needs you", "Open the browser and sign in to your Nintendo Account.")

        async def _check() -> bool:
            # Only read while you are on the sign-in pages, so what you type stays.
            if not url_has_allowed_host(await self._current_url(), STORE_HOST):
                return False
            return await self._is_logged_in()

        if await self._wait_for_vnc_login(_check, custom_msg=custom_msg):
            self.log_signed_in(cfg.nintendo_email or "NintendoUser")
            return True
        logger.warning("Nintendo sign-in not finished after the noVNC wait, skipping.")
        return False


async def claim_nintendo() -> dict:
    """Convenience entry point."""
    claimer = NintendoClaimer()
    await claimer.run()
    return {"store": "Nintendo", "user": claimer.user, "games": claimer.notify_games}
