"""GOG store module – claims free giveaways and redeems Prime Gaming codes on GOG.com."""

from __future__ import annotations

import json
import logging

from tenacity import retry, stop_after_attempt, wait_exponential

from src.core.claimer import BaseClaimer, OTP_KEY_ATTEMPTS
from src.core.redact import mask_code
from src.core.config import cfg
from src.core.database import async_session, get_or_create
from src.core.url_security import url_has_allowed_host

logger = logging.getLogger("fgc.gog")

URL_CLAIM = "https://www.gog.com/en"


def is_gog_code(code: str, extra: str | None) -> bool:
    """Tagged as GOG, or untagged and shaped like one (18 uppercase letters and digits); another store's code never is."""
    try:
        tag = str(json.loads(extra or "{}").get("external_store", "") or "").strip().lower()
    except (TypeError, ValueError, AttributeError):
        tag = ""
    if "gog" in tag:
        return True
    code = str(code or "")
    shaped = len(code) == 18 and code.isalnum() and code.isupper()
    return shaped and tag in ("", "unknown")


def gog_redeem_outcome(texts: dict) -> str:
    """What GOG's redeem page says: locked, already, success or unknown, from its heading, message, main part and page."""
    h1, msg, body, page = (str((texts or {}).get(k) or "").lower() for k in ("h1", "msg", "body", "page"))
    # "Currently being redeemed" and "already redeemed" both carry "redeemed", so they are read before success.
    if "currently being redeemed" in page:
        return "locked"
    if any(word in h1 or word in msg for word in ("already", "już")):
        return "already"
    if any(word in h1 or word in msg for word in ("success", "sukces")) or "zrealizowano" in msg or "redeemed" in msg:
        return "success"
    if "already" in body or "już" in body:
        return "already"
    if "success" in body and "order" in body:
        return "success"
    return "unknown"


class GOGClaimer(BaseClaimer):
    store_name = "gog"

    async def run(self, extra_games: list | None = None) -> None:
        """Main entry point for the GOG claiming flow."""
        # GOG's claimer takes no URL, it claims whatever giveaway gog.com is running, so a
        # GamerPower find here only means there is a reason to look.
        if extra_games:
            logger.debug("GamerPower also points at GOG (%d entr(ies)), the normal run covers them.",
                         len(extra_games))
        logger.debug("Starting GOG claiming flow")
        try:
            # Step 1: Open a Chrome browser with stealth patches
            await self.start_browser()

            # Step 2: Navigate to the GOG homepage
            await self.page.get(URL_CLAIM)
            await self.sleep(3)

            # Step 3: Make sure we are logged in (or wait for VNC manual login)
            if not await self._ensure_logged_in():
                logger.error("Aborting GOG claim flow due to login failure.")
                return

            # Step 4: Look for a free game giveaway and claim it
            await self._claim_giveaway()

        except Exception as exc:
            logger.exception("Fatal error")
            # Send a notification about the crash if notifications are enabled
            if cfg.notify_errors:
                await self.notify(f"gog failed: {exc}")
        finally:
            # Always close the browser, even if there was an error
            await self.close_browser()

    # ------------------------------------------------------------------
    # Login
    # ------------------------------------------------------------------

    async def _ensure_logged_in(self) -> bool:
        """Check if we are logged in to GOG. If not, try automatic login or wait for VNC."""
        await self.sleep(3)  # Give GOG time to fully render the page
        
        # GOG shows a cookie consent popup (CookieBot) that blocks the page.
        # We click "Allow All" to dismiss it, then remove the popup element from the page entirely.
        await self.page.evaluate("""
            (() => {
                const accept = document.querySelector('#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll');
                if (accept) { accept.click(); }
                else {
                    // Fallback: search for any button with common accept/reject text
                    const btns = [...document.querySelectorAll('button, a.button, a')];
                    const acceptBtn = btns.find(b => {
                        const t = (b.textContent || '').trim().toLowerCase();
                        return t === 'allow all' || t === 'zaakceptuj' || t === 'accept all' || t === 'akceptuj' || t === 'reject all' || t === 'odrzuć wszystko';
                    });
                    if (acceptBtn) acceptBtn.click();
                }
                // Remove the cookie popup and its dark overlay from the page
                const cookiebot = document.querySelector('#CybotCookiebotDialog');
                if (cookiebot) cookiebot.remove();
                const backdrop = document.querySelector('#CybotCookiebotDialogBodyUnderlay');
                if (backdrop) backdrop.remove();
                // Re-enable scrolling (cookie popup disables it)
                document.body.style.overflow = 'auto';
            })()
        """)
        await self.sleep(1)

        async def _is_logged_in() -> bool:
            """Ask GOG's account menu who is signed in, the page itself cannot tell you."""
            # gog.com ships the same markup signed in or out (issue #38), so the page cannot be trusted.
            raw = await self.page.evaluate(
                """
                (async () => {
                    try {
                        const r = await fetch('https://menu.gog.com/v1/account/basic',
                                              {credentials: 'include', cache: 'no-store'});
                        const j = await r.json();
                        return JSON.stringify({loggedIn: !!j.isLoggedIn, user: j.username || ''});
                    } catch (e) {
                        return JSON.stringify({error: String(e).slice(0, 120)});
                    }
                })()
                """,
                await_promise=True,
            )
            try:
                result = json.loads(raw) if isinstance(raw, str) else {}
            except (json.JSONDecodeError, TypeError):
                result = {}

            if result.get("error"):
                logger.debug("GOG account menu unreachable from this page: %s", result["error"])
                return False
            logger.debug("GOG account menu: loggedIn=%s", result.get("loggedIn"))

            if result.get("loggedIn"):
                self.user = str(result.get("user") or "").strip() or "GOG User"
                return True
            return False

        # First check: are we already logged in from a previous session?
        if await _is_logged_in():
            self.log_signed_in()
            return True

        # Not logged in, try to find the "Sign in" button on the page
        sign_in = await self.page.find("Sign in", timeout=5)
        if not sign_in:
            logger.error("Could not find Sign in button or username.")
            return False

        logger.warning("Not signed in – attempting login…")
        await sign_in.click()
        await self.sleep(3)

        # Check if the user provided GOG credentials in the .env file
        email, password = cfg.gog_email, cfg.gog_password
        if not email or not password:
            # No credentials available, ask the user to log in manually via VNC
            logger.warning("GOG_EMAIL / GOG_PASSWORD not set.")
            logged_in = await self._wait_for_vnc_login(_is_logged_in)
            if not logged_in:
                logger.warning("VNC login timed out – skipping.")
            return logged_in

        # GOG's login form is inside an iframe from a different domain (login.gog.com).
        # The browser security model prevents us from interacting with cross-domain iframes.
        # Workaround: navigate directly to the login page URL so the form loads as the main page.
        # After successful login, GOG automatically redirects us back to gog.com.
        LOGIN_URL = "https://login.gog.com/auth?client_id=46755278331571209&redirect_uri=https%3A%2F%2Fwww.gog.com%2Fon_login_success%3FreturnTo%3D%2Fen%2F&response_type=code&layout=default&locale=en-US"
        logger.debug("Navigating directly to login.gog.com...")
        await self.page.get(LOGIN_URL)
        await self.page.evaluate('if(document.documentElement) document.documentElement.setAttribute("translate", "no");')
        await self.sleep(3)

        try:
            # Wait for the react form to fully render before injecting
            await self.page.find("#login_username", timeout=15)
            await self.page.find("#login_login", timeout=5)
            
            js_email = json.dumps(email)
            js_password = json.dumps(password)

            # Fill the inputs instantly using JS to prevent Google Translate popups from stealing focus
            completed = await self.page.evaluate(f'''
                (() => {{
                    const u = document.querySelector("#login_username");
                    const p = document.querySelector("#login_password");
                    const b = document.querySelector("#login_login");
                    if (u && p && b) {{
                        let setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
                        if(setter) {{
                            setter.call(u, {js_email});
                            u.dispatchEvent(new Event("input", {{bubbles: true}}));
                            setter.call(p, {js_password});
                            p.dispatchEvent(new Event("input", {{bubbles: true}}));
                        }}
                        b.click();
                        return true;
                    }}
                    return false;
                }})()
            ''')
            if completed:
                logger.debug("Injected credentials and clicked login automatically.")
            else:
                logger.error("Could not find GOG login inputs to inject.")
                
            await self.sleep(5)
        except Exception:
            logger.exception("Login form interaction failed")

        # After successful login, GOG redirects to gog.com/on_login_success then to /en/
        # Wait for redirect back to gog.com and check login status
        totp_tried = 0
        for idx in range(15):
            current_url = await self.page.evaluate("window.location.href")
            logger.debug("GOG Wait Loop %s: current_url is %s", idx, current_url)
            
            await self.page.evaluate('if(document.documentElement) document.documentElement.setAttribute("translate", "no");')
            
            if isinstance(current_url, str) and "gog.com/en" in current_url:
                # We're back on the main site, check login
                await self.sleep(2)
                if await _is_logged_in():
                    self.log_signed_in()
                    return True
                    
            # Check for 2FA / Email Verification (URL is the most reliable, DOM text as fallback)
            is_2fa = isinstance(current_url, str) and "two_factor" in current_url
            if not is_2fa:
                is_2fa = await self.page.evaluate("""
                    (() => {
                        const t = (document.body.innerText || '').toLowerCase();
                        return (t.includes('two-step') || t.includes('two step') || 
                                t.includes('2-step') || t.includes('verification code') || 
                                t.includes('kod weryfikacyjny') || t.includes('kod z e-maila') ||
                                t.includes('security code') || t.includes('weryfikacja dwuetapowa') ||
                                t.includes('kod zabezpieczający') || t.includes('authenticator app') ||
                                t.includes('aplikację uwierzytelniającą'));
                    })()
                """)
            
            if is_2fa:
                # Same order in every store: authenticator secret, then a recovery code, then you.
                if totp_tried < OTP_KEY_ATTEMPTS and await self._fill_totp():
                    totp_tried += 1
                    continue
                if await self._fill_backup_code(current_url):
                    continue

                logger.warning("GOG Two-Step Verification detected (Email/App 2FA)! Falling back to VNC...")
                
                async def _vnc_check_gog_2fa() -> bool:
                    url = await self.page.evaluate("window.location.href")
                    if isinstance(url, str) and "login.gog" not in url:
                        # Redirected away from login page, check if logged in
                        return await _is_logged_in()
                    return False
                    
                logged_in = await self._wait_for_vnc_login(
                    _vnc_check_gog_2fa,
                    custom_msg=self._vnc_notice(
                        "GOG: 2FA code needed",
                        "GOG needs a 2FA verification code. Open the browser and enter it.",
                    ),
                )
                if logged_in:
                    self.log_signed_in()
                    return True
                return False

            await self.sleep(2)
            if idx == 13:
                logger.warning("Automated login stuck (captcha?). Falling back to VNC...")
                # Still on login page without 2FA detected. To allow the generic VNC login
                # check to work on the main site, we navigate back to main page.
                await self.page.get(URL_CLAIM)
                await self.sleep(3)
                logged_in = await self._wait_for_vnc_login(_is_logged_in)
                if logged_in:
                    self.log_signed_in()
                    return True
                else:
                    return False

        # Final check - navigate to main page and verify
        await self.page.get(URL_CLAIM)
        await self.sleep(3)
        if await _is_logged_in():
            self.log_signed_in()
            return True

        logger.error("Could not verify login after attempts.")
        return False

    # ------------------------------------------------------------------
    # Claim giveaway
    # ------------------------------------------------------------------

    # Retry up to 2 times if claiming fails (with increasing wait between attempts)
    async def _fill_2fa_code(self, code: str) -> None:
        """Type one character per box into GOG's code fields, then submit."""
        await self.page.evaluate(f'''
            (() => {{
                const code = {json.dumps(code)};
                const inputs = Array.from(document.querySelectorAll('input:not([type="hidden"])'));
                inputs.forEach((inp, i) => {{
                    if (i < code.length) {{
                        let setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
                        if (setter) setter.call(inp, code[i]);
                        inp.dispatchEvent(new Event("input", {{bubbles: true}}));
                    }}
                }});
            }})()
        ''')
        await self.sleep(1)
        await self.page.evaluate("""
            (() => {
                const btn = document.querySelector('button[type="submit"]')
                    || [...document.querySelectorAll('button')].find(b =>
                        (b.textContent || '').toLowerCase().includes('contin')
                        || (b.textContent || '').toLowerCase().includes('konty'));
                if (btn) btn.click();
            })()
        """)
        await self.sleep(5)

    async def _fill_totp(self) -> bool:
        """Auto-enter the authenticator (TOTP) code from GOG_OTP_KEY, then submit."""
        if not cfg.gog_otp_key:
            return False
        logger.debug("Entering GOG two-step code from GOG_OTP_KEY")
        self._last_totp = await self._fresh_totp(cfg.gog_otp_key, self._last_totp)
        await self._fill_2fa_code(self._last_totp)
        return True

    async def _fill_backup_code(self, current_url: str) -> bool:
        """Spend one recovery code from GOG_OTP_CODES, remembered in data/used_gog_codes.txt."""
        if not cfg.gog_otp_codes:
            return False
        code = self._next_unused_code(cfg.gog_otp_codes, "used_gog_codes.txt")
        if not code:
            logger.warning("Every GOG recovery code has been used already.")
            return False
        logger.info("Trying one of your GOG recovery codes.")
        # GOG keeps recovery codes on their own page, the authenticator field will not take them.
        if "backup" not in (current_url or ""):
            await self.page.get("https://login.gog.com/login/two_factor/backup")
            await self.sleep(2)
        await self._fill_2fa_code(code.replace("-", "").replace(" ", "")[:8])
        self._mark_code_used(code, "used_gog_codes.txt", cfg.gog_otp_codes)
        return True

    @retry(stop=stop_after_attempt(2), wait=wait_exponential(min=3, max=15), reraise=True)
    async def _claim_giveaway(self) -> None:
        """Look for a free giveaway on the GOG homepage and claim it."""
        await self.page.get(URL_CLAIM)
        await self.sleep(3)

        # GOG uses Angular which loads content dynamically, so the giveaway banner
        # might take a few seconds to appear. We try up to 10 times (20 seconds total).
        title = None
        for _ in range(10):
            # Run JavaScript on the page to find the giveaway banner link
            title = await self.page.evaluate(
                """(() => {
                    // Look for the giveaway overlay link (the big banner at the top)
                    const link = document.querySelector('#giveaway .giveaway__overlay-link, a.giveaway__overlay-link');
                    if (link && link.href) {
                        // Extract the game name from the URL, e.g. "the_whispering_valley"
                        const parts = link.href.split('/');
                        return parts[parts.length - 1];
                    }
                    // Fallback: search all links on the page for anything in the giveaway section
                    const allLinks = Array.from(document.querySelectorAll('a'));
                    const gwLink = allLinks.find(a => a.getAttribute('selenium-id') === 'giveawayOverlayLink' || (a.href && a.href.includes('/game/') && a.closest('#giveaway')));
                    if (gwLink && gwLink.href) {
                        const parts = gwLink.href.split('/');
                        return parts[parts.length - 1];
                    }
                    return null;
                })()"""
            )
            if title:
                break
            await self.sleep(2)

        if not title:
            logger.info("No free giveaway currently available.")
            return

        # Convert URL slug to readable title: "the_whispering_valley" → "The Whispering Valley"
        title = title.replace("_", " ").title()
        
        logger.info("Current free game: %s", title)

        # In dry run mode, log the game but don't actually claim it
        if cfg.dryrun:
            logger.info("DRYRUN – skipped '%s'.", title)
            self.notify_games.append({"title": title, "url": "https://www.gog.com", "status": "available (dry run)"})
            return

        # GOG has a direct claim endpoint that returns a JSON response.
        # Navigating to this URL triggers the claim without needing to click buttons.
        await self.page.get("https://www.gog.com/giveaway/claim")
        await self.sleep(2)

        # Read the JSON response from the claim endpoint
        body = await self.page.evaluate("document.body.innerText")

        # Save the result to the database
        async with async_session() as session:
            obj, created = await get_or_create(
                session, store="gog", user=self.user or "unknown",
                game_id=title, title=title, url=URL_CLAIM,
            )

            notify_game = {"title": title, "url": URL_CLAIM, "status": "failed"}

            # Empty JSON "{}" means the game was claimed successfully
            if body.strip() == "{}":
                status = "claimed"
                logger.info("✓ Claimed '%s' successfully!", title)
            else:
                # Parse the error/info message from the response
                try:
                    resp = json.loads(body)
                    message = resp.get("message", "")
                except json.JSONDecodeError:
                    message = body

                # "Already claimed" means the game is already in our library
                if message == "Already claimed":
                    status = "existed"
                    logger.info("'%s' already in library.", title)
                else:
                    status = message or "failed"
                    logger.warning("Claim response: %s", message)

            # Update the database record with the claim result
            obj.status = status
            # GOG's own error text carries no "failed", which NOTIFY_CLAIM_FAILS looks for.
            notify_game["status"] = status if status in ("claimed", "existed", "failed") else f"failed: {status}"
            self.notify_games.append(notify_game)
            await session.commit()

        if status == "claimed" and not cfg.gog_newsletter:
            await self._unsubscribe_newsletter()

    async def _unsubscribe_newsletter(self) -> None:
        """Only change the promo list, never the account-wide marketing preference."""
        try:
            verified = await self.page.evaluate(r"""
                (async () => {
                    if (location.origin !== 'https://www.gog.com') return false;
                    const options = {cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(15000)};
                    async function readPromo() {
                        const response = await fetch('/en/account/settings/subscriptions', options);
                        if (!response.ok) return null;
                        const match = (await response.text()).match(/gogData\.subscriptionLists\s*=\s*(\[[^\]]*\])/);
                        if (!match) return null;
                        const promos = JSON.parse(match[1]).filter(item => item.name === 'promo');
                        return promos.length === 1 ? promos[0] : null;
                    }
                    const promo = await readPromo();
                    if (!promo || !/^[0-9a-f-]{36}$/i.test(promo.id)) return false;
                    if (promo.active !== true) return promo.active === false;

                    // A successful POST can still leave the preference enabled.
                    const saved = await fetch('/account/save_newsletter_subscription/' + promo.id + '/0',
                                              {...options, method: 'POST'});
                    if (!saved.ok) return false;
                    const current = await readPromo();
                    return current?.id === promo.id && current.active === false;
                })()
            """, await_promise=True)
        except Exception:
            verified = False
        if verified is not True:
            message = ("GOG giveaway claimed, but newsletter opt-out could not be verified. "
                       "Check Promotions and hot deals at https://www.gog.com/en/account/settings/subscriptions")
            logger.warning(message)
            if cfg.notify_errors:
                await self.notify(message)

    async def redeem_pending_codes(self) -> None:
        """Find GOG codes from Prime Gaming that haven't been redeemed yet, and redeem them."""
        from sqlalchemy import select
        from src.core.database import async_session, ClaimedGame
        from src.core.config import cfg
        
        # Query the database for codes that need to be redeemed
        async with async_session() as session:
            if cfg.gog_force_redeem:
                # Force mode: re-try ALL codes from the last 60 days (except already redeemed ones)
                from datetime import datetime, timedelta, timezone
                three_months_ago = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=60)
                stmt = select(ClaimedGame).where(
                    ClaimedGame.code.isnot(None),
                    ClaimedGame.code != "",
                    ClaimedGame.created_at >= three_months_ago,
                    ClaimedGame.status != "already redeemed"
                )
            else:
                # Normal mode: only try codes that are marked as "claimed" but not yet redeemed
                stmt = select(ClaimedGame).where(
                    ClaimedGame.status == "claimed",
                    ClaimedGame.code.isnot(None),
                    ClaimedGame.code != ""
                )
            result = await session.execute(stmt)
            old_games = result.scalars().all()
            
        if old_games:
            logger.debug("Checking for pending GOG codes: %d total external codes in DB", len(old_games))
        
        # Filter the results to only include GOG codes (not Legacy Games, Epic, etc.)
        gog_games = []
        for g in old_games:
            if is_gog_code(g.code, g.extra):
                gog_games.append(g)
            else:
                logger.debug("Skipped non-GOG code: '%s' code=%s extra=%s", g.title, mask_code(g.code), g.extra)

        if not gog_games:
            # Silent exit if nothing to do
            return
            
        logger.info("Found %d pending GOG code(s) from external sources. Starting browser...", len(gog_games))
        try:
            # Open a browser and log in to GOG
            await self.start_browser()
            await self.page.get(URL_CLAIM)
            await self.sleep(3)
            
            if not await self._ensure_logged_in():
                logger.error("Aborting GOG pending codes redemption due to login failure.")
                return
            
            # Redeem each GOG code one by one
            for g in gog_games:
                await self._redeem_gog_code(g.code, g.title, g.url)
        except Exception:
            logger.exception("Fatal error during pending codes redemption")
        finally:
            await self.close_browser()

    async def _redeem_gog_code(self, code: str, title: str, url: str, retried: bool = False) -> None:
        """Navigate to gog.com/redeem/<code> and complete the redemption process."""
        # GOG has a direct redemption URL: gog.com/redeem/XXXXXXXXXXXXX
        # Force English locale via /en/ path to get predictable button labels
        redeem_url = f"https://www.gog.com/en/redeem/{code}"
        logger.info("Redeeming GOG code %s for '%s'.", mask_code(code), title)

        try:
            await self.page.get(redeem_url)
            await self.sleep(5)

            # Check if redirected to login
            current_url = await self.page.evaluate("window.location.href")
            if isinstance(current_url, str) and url_has_allowed_host(current_url, "login.gog.com"):
                logger.warning("Not logged in to GOG – need manual login via VNC.")
                async def _gog_logged_in() -> bool:
                    cur = await self.page.evaluate("window.location.href")
                    return isinstance(cur, str) and "redeem" in cur
                logged_in = await self._wait_for_vnc_login(_gog_logged_in)
                if not logged_in:
                    logger.warning("GOG login timed out – code not redeemed: %s", mask_code(code))
                    self.notify_games.append({"title": title, "url": url, "status": f"code: {code} (GOG, not redeemed)"})
                    return

            # Explicitly dismiss CookieBot via click to remember the consent, then nuke from DOM
            await self.page.evaluate("""
                (() => {
                    const accept = document.querySelector('#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll');
                    if (accept) { accept.click(); }
                    else {
                        const btns = [...document.querySelectorAll('button, a.button, a')];
                        const acceptBtn = btns.find(b => {
                            const t = (b.textContent || '').trim().toLowerCase();
                            return t === 'allow all' || t === 'zaakceptuj' || t === 'accept all' || t === 'akceptuj' || t === 'reject all' || t === 'odrzuć wszystko';
                        });
                        if (acceptBtn) acceptBtn.click();
                    }
                    
                    const cookiebot = document.querySelector('#CybotCookiebotDialog');
                    if (cookiebot) cookiebot.remove();
                    const backdrop = document.querySelector('#CybotCookiebotDialogBodyUnderlay');
                    if (backdrop) backdrop.remove();
                    document.body.style.overflow = 'auto';
                })()
            """)
            await self.sleep(1)

            if cfg.dryrun:
                logger.info("DRYRUN – skipped redeeming '%s' on GOG.", title)
                self.notify_games.append({"title": title, "url": redeem_url, "status": "available (dry run)"})
                return

            # Click the "Continue" button on the redemption page.
            # We use JavaScript to find and click it because GOG has overlay elements
            # that block normal clicks. Supports multiple languages.
            await self.page.evaluate("""
                (() => {
                    const btns = [...document.querySelectorAll('button, a.button, input[type="submit"]')];
                    const btn = btns.find(b => {
                        const t = (b.textContent || b.value || '').trim().toLowerCase();
                        return t === 'continue' || t === 'kontynuuj' || t === 'continuer' || t === 'weiter' || t === 'continuar';
                    });
                    if (btn && !btn.disabled) btn.click();
                })()
            """)
            await self.sleep(5)

            # Click the final "Activate" / "Redeem" button to add the game to our GOG library.
            # GOG uses different labels depending on the page language:
            #   EN: "Activate" or "Redeem"  |  PL: "Aktywuj" or "Odbierz"  |  DE: "Einlösen"  |  ES: "Canjear"
            await self.page.evaluate("""
                (() => {
                    const targets = ['activate', 'aktywuj', 'redeem', 'odbierz', 'zrealizuj', 'einlösen', 'canjear', 'activer'];
                    const btns = [...document.querySelectorAll('button, a.button, input[type="submit"]')];
                    const btn = btns.find(b => {
                        const t = (b.textContent || b.value || '').trim().toLowerCase();
                        return targets.some(target => t === target || t.includes(target));
                    });
                    if (btn && !btn.disabled) btn.click();
                })()
            """)
            await self.sleep(5)

            # Check the page to see if redemption was successful.
            # We look at the page heading and message boxes for success/already-redeemed indicators.
            # Supports both English and Polish text on the GOG website.
            texts = await self.page.evaluate("""
                JSON.stringify({
                    h1: document.querySelector('h1')?.textContent || '',
                    msg: document.querySelector('.messages-container, .redeem__message, .status-msg')?.textContent || '',
                    body: document.querySelector('.layout-body, main, #main, .content')?.textContent || '',
                    page: document.body ? document.body.innerText : '',
                })
            """)
            try:
                result_state = gog_redeem_outcome(json.loads(texts))
            except (TypeError, ValueError):
                result_state = "unknown"
            logger.debug("GOG redeem page for '%s' reads as %s.", title, result_state)

            from src.core.database import async_session, ClaimedGame
            from sqlalchemy import select
            
            # Update the database based on the redemption result
            if result_state == 'success':
                logger.info("✓ Redeemed '%s' on GOG!", title)
                self.notify_games.append({"title": title, "url": redeem_url, "status": "claimed and redeemed (GOG)"})
                
                # Mark the code as fully redeemed in the database
                async with async_session() as session:
                    stmt = select(ClaimedGame).where(ClaimedGame.code == code)
                    result = await session.execute(stmt)
                    obj = result.scalars().first()
                    if obj:
                        obj.status = "claimed and redeemed"
                        await session.commit()
                        
            elif result_state == 'already':
                logger.info("'%s' already redeemed on GOG.", title)
                self.notify_games.append({"title": title, "url": redeem_url, "status": "already redeemed (GOG)"})
                
                # Mark as already redeemed so we don't try again next time
                async with async_session() as session:
                    stmt = select(ClaimedGame).where(ClaimedGame.code == code)
                    result = await session.execute(stmt)
                    obj = result.scalars().first()
                    if obj:
                        obj.status = "already redeemed"
                        await session.commit()
            elif result_state == 'locked':
                # GOG's answer to a redemption started while signed out (#66); the code stays pending in the database.
                if not retried:
                    logger.info("GOG says the code for '%s' is being redeemed right now, checking the sign-in and "
                                "trying once more.", title)
                    if await self._ensure_logged_in():
                        await self._redeem_gog_code(code, title, url, retried=True)
                        return
                logger.warning("GOG still says the code for '%s' is being redeemed, it stays pending for the next run.",
                               title)
            else:
                # The row stays "claimed", so the next run redeems it again: that is the bot's job, not yours.
                logger.warning("GOG redeem result unclear for '%s', trying again next run. Code: %s", title, mask_code(code))
                self.notify_games.append({"title": title, "url": redeem_url,
                                          "status": f"code: {code} (GOG, failed, trying again next run)"})

        except Exception:
            logger.exception("Failed to redeem GOG code for '%s', trying again next run", title)
            self.notify_games.append({"title": title, "url": url,
                                      "status": f"code: {code} (GOG, failed, trying again next run)"})

async def claim_gog(extra_games: list | None = None) -> dict:
    """Convenience entry point."""
    claimer = GOGClaimer()
    await claimer.run(extra_games)
    return {"store": "GOG", "user": claimer.user, "games": claimer.notify_games}
