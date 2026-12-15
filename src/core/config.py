"""Application configuration – reads your settings from the .env file.

This file is responsible for loading all the settings you define in your .env file
(like email addresses, passwords, Discord webhooks, etc.) and making them available
to the rest of the application as simple Python variables.

If a variable is not set, sensible defaults are used (e.g. screen size 1280x720).
Store-specific credentials (like EG_EMAIL) take priority over default ones (EMAIL).
"""

import base64
import os
import re
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

# Load .env files (project root first, then data/config.env as fallback)
# Docker passes env vars directly, so override=False means real env vars win.
_root = Path(__file__).resolve().parent.parent.parent
_env_root = _root / ".env"
_env_data = _root / "data" / "config.env"

load_dotenv(_env_root, override=False)
load_dotenv(_env_data, override=False)


def _bool(key: str, default: bool = False, legacy: str = "") -> bool:
    """Read an env var as a boolean (truthy: '1', 'true', 'yes')."""
    val = os.getenv(key, "").strip().lower()
    if not val and legacy:
        val = os.getenv(legacy, "").strip().lower()
    if not val:
        return default
    return val in ("1", "true", "yes")


def _secret(key: str, legacy: str = "") -> str | None:
    """Read a setting, falling back to the name it had before it was renamed."""
    return os.getenv(key) or (os.getenv(legacy) if legacy else None)


def otp_key(value) -> str | None:
    """An authenticator key the way pyotp reads it, without spaces or '=' at the end; None when it is not one."""
    key = "".join(str(value or "").split()).upper().rstrip("=")
    try:
        # A letter too many or too few made pyotp fail the whole sign-in with "Incorrect padding" (#88).
        base64.b32decode(key + "=" * (-len(key) % 8))
    except ValueError:
        return None
    return key or None


def _choice(key: str) -> bool | None:
    """A yes/no setting that may also be left unset: True, False, or None when empty or not a yes/no word."""
    val = os.getenv(key, "").strip().lower()
    if val in ("1", "true", "yes"):
        return True
    return False if val in ("0", "false", "no") else None


def _int(key: str, default: int = 0) -> int:
    """Read an env var as an integer."""
    try:
        return int(os.getenv(key, default))
    except (TypeError, ValueError):
        return default


# Aliases so NOTIFY_SKIP_STORES accepts the same names as the CLI/STORES.
_STORE_ALIASES = {"ae": "aliexpress", "amazon": "prime", "gp": "gamerpower"}


def _skip_stores(key: str) -> set:
    """Read a comma-separated store denylist into a set of canonical store keys."""
    out = set()
    for s in os.getenv(key, "").split(","):
        s = s.strip().lower()
        if s:
            out.add(_STORE_ALIASES.get(s, s))
    return out


# ----- Settings guard: a setting nobody reads, or a value that cannot mean what it says (issue #40) -----

# The same scan tests/test_docs_env.py uses, with the helper captured so the expected type is known too.
_SETTING_RE = re.compile(r'(os\.getenv|_bool|_choice|_int|_skip_stores|_secret)\(\s*"([A-Z_0-9]+)"')
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$", re.M)
_KIND_BY_HELPER = {"_bool": "bool", "_choice": "bool", "_int": "int", "_skip_stores": "str", "os.getenv": "str",
                   "_secret": "str"}
_TRUTHY = ("1", "true", "yes")
# Settings read by _choice(): true, false, or unset.
_CHOICES = ("NINTENDO_NEWSLETTER",)
_FALSY = ("", "0", "false", "no")
# Anything that must never reach a log someone pastes into a bug report.
_SECRET_HINTS = ("PASSWORD", "SECRET", "TOKEN", "OTPKEY", "OTP_KEY", "OTP_CODES", "PIN",
                 "COOKIE", "AUTH", "CREDENTIAL", "WEBHOOK", "EMAIL", "USERNAME")

# Settings that changed name or went away, and only ones that really shipped: the old spelling
# still works, with one line in the log. GOG and Itch.io never had an authenticator secret before.
_DEPRECATED = {
    "EG_OTPKEY": "EG_OTP_KEY",
    "PG_OTPKEY": "PG_OTP_KEY",
    "UBI_OTPKEY": "UBI_OTP_KEY",
    "UNKNOWN_STORES_ENABLE": "GP_UNKNOWN_STORES",
    "GOG_OTP_ENABLE": "",
    "ITCHIO_OTP_ENABLE": "",
}

# Side-store switches replaced by STORES in 1.9 and removed in 1.11.
_RETIRED_SWITCHES = ("FANATICAL_ENABLE", "ITCHIO_ENABLE", "INDIEGALA_ENABLE", "ALIENWARE_ENABLE")


def env_setting_kinds() -> dict:
    """Every setting this file reads, mapped to the kind of value it expects."""
    try:
        source = Path(__file__).read_text(encoding="utf-8")
    except OSError:
        return {}
    return {name: _KIND_BY_HELPER[helper] for helper, name in _SETTING_RE.findall(source)}


def known_env_names() -> set:
    """Settings the bot reads, plus the Docker-only ones, which live in .env.example."""
    names = set(env_setting_kinds()) | set(_DEPRECATED)
    try:
        example = (_root / ".env.example").read_text(encoding="utf-8")
    except OSError:
        return names
    return names | set(re.findall(r"^#?\s*([A-Z_0-9]+)=", example, re.M))


def env_file_settings() -> dict:
    """Names and values actually set in your .env files. Commented-out lines set nothing."""
    found = {}
    for path in (_env_root, _env_data):
        try:
            # utf-8-sig: an editor-added BOM would otherwise glue itself to the first name.
            text = path.read_text(encoding="utf-8-sig")
        except OSError:
            continue
        for name, value in _ENV_LINE_RE.findall(text):
            found[name] = value.strip().strip('"').strip("'")
    return found


def mask_value(name: str, value: str) -> str:
    """A value safe to print in a log someone will paste into a bug report."""
    upper = (name or "").upper()
    if upper == "NOTIFY" or any(hint in upper for hint in _SECRET_HINTS):
        return "***"
    # Catches a credential under a name we did not think of.
    if "@" in value or "://" in value:
        return "***"
    return value[:40]


def _looks_int(value: str) -> bool:
    """True when _int() would accept this value instead of falling back."""
    try:
        int(value)
    except ValueError:
        return False
    return True


def settings_warnings() -> list:
    """Settings that do nothing: unknown names, and values that cannot mean what they say."""
    kinds = env_setting_kinds()
    known = known_env_names()
    out = []
    for name, value in env_file_settings().items():
        if name in _DEPRECATED:
            new_name = _DEPRECATED[name]
            out.append(f"{name} has been renamed to {new_name}, please update your .env. "
                       "The old name still works in this version." if new_name else
                       f"{name} is no longer needed: the codes themselves switch this on.")
        elif name.endswith(FILE_SUFFIX) and name[:-len(FILE_SUFFIX)] in known:
            continue
        elif name not in known:
            out.append(f"{name} is not a setting this bot reads, so it does nothing.")
        elif kinds.get(name) == "bool" and value.lower() not in _TRUTHY + _FALSY:
            # A three-way setting that changes an account leaves your choice alone rather than turn it off.
            outcome = "your choice is left alone" if name in _CHOICES else "it reads as false"
            out.append(f"{name}={mask_value(name, value)} is not a yes/no value, so {outcome}.")
        elif kinds.get(name) == "int" and value and not _looks_int(value):
            out.append(f"{name}={mask_value(name, value)} is not a number, so the default is used.")
    # Compose hands .env over as variables, not as a file, and these went away in 1.11.
    seen = set(env_file_settings())
    for name in _RETIRED_SWITCHES:
        if name not in seen and (os.environ.get(name) or "").strip():
            out.append(f"{name} is not a setting this bot reads, so it does nothing.")
    out.extend(_file_problems[name] for name in sorted(_file_problems))
    for name in sorted(known_env_names()):
        value = (os.environ.get(name) or "").strip()
        if name.endswith(("_OTP_KEY", "_OTPKEY")) and value and not otp_key(value):
            out.append(f"{name} is not the key from your authenticator app (letters A-Z and digits 2-7), "
                       "so the bot waits for you to type the code over VNC instead.")
    pattern = (os.environ.get("NOTIFY_HIDE_PATTERN") or "").strip()
    if pattern and hide_pattern(pattern) is None:
        out.append("NOTIFY_HIDE_PATTERN is not a valid regular expression, so no summary entry is hidden.")
    return out


@lru_cache(maxsize=4)
def hide_pattern(text: str) -> re.Pattern | None:
    """NOTIFY_HIDE_PATTERN compiled, None when it is empty or not a valid regular expression."""
    try:
        return re.compile(text) if text else None
    except (re.error, OverflowError, RecursionError):
        # A repeat count too big for Python raises OverflowError, not re.error, and would stop the start.
        return None


def unquote(value: str) -> str:
    """A value without the one pair of matching quotes around it, e.g. 'my pass' becomes my pass."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def _unquote_environment() -> None:
    """Strip quotes that reached us as part of a value: compose and dotenv remove them, docker run and NAS forms do not."""
    for name in known_env_names():
        value = os.environ.get(name)
        if value:
            os.environ[name] = unquote(value)


_unquote_environment()

FILE_SUFFIX = "_FILE"
# Docker and the start scripts read these before the bot starts, so a file cannot set them; start-vnc.sh reads VNC_PASSWORD_FILE itself.
_SHELL_SETTINGS = ("BROWSER_DIR", "DEPTH", "FGC_TAG", "HEIGHT", "NOVNC_PORT", "PGID", "PUID", "TZ", "VNC_PORT", "WIDTH")
# Settings read from a file and why one could not be, for settings_warnings().
_file_problems: dict = {}


def _read_setting_files() -> None:
    """Fill a setting from the file `<NAME>_FILE` points at (a Docker secret, a file SOPS renders), unless NAME is set (#115)."""
    for name in known_env_names():
        path = unquote((os.environ.get(name + FILE_SUFFIX) or "").strip())
        if not path:
            continue
        if name in _SHELL_SETTINGS:
            _file_problems[name] = f"{name}{FILE_SUFFIX} does nothing: Docker reads {name} before the bot starts, so set {name} itself."
            continue
        try:
            # Only the line break an editor or `echo` leaves at the end goes; spaces may belong to a password.
            value = Path(path).read_text(encoding="utf-8-sig").rstrip("\r\n")
        except (OSError, UnicodeDecodeError) as exc:
            _file_problems[name] = (f"{name}{FILE_SUFFIX} points to a file the bot cannot read ({type(exc).__name__}), "
                                    f"so {name} is not taken from it.")
            continue
        if not value:
            _file_problems[name] = f"{name}{FILE_SUFFIX} points to an empty file, so {name} is not taken from it."
            continue
        if os.environ.get(name) and os.environ[name] != value:
            _file_problems[name] = f"Both {name} and {name}{FILE_SUFFIX} are set, so {name} is used and the file is ignored."
            continue
        os.environ[name] = value


_read_setting_files()


class Config:
    """All application settings in one place.
    
    Every setting here corresponds to an environment variable in your .env file.
    For example, 'eg_email' reads from the EG_EMAIL variable.
    """

    # --- General ---
    debug: bool = _bool("DEBUG", default=True)
    # Internals of third-party libraries (CDP frames, HTTP handshakes, SQL). Separate from DEBUG.
    debug_libs: bool = _bool("DEBUG_LIBS", default=False)
    # A failure screenshot can show an account name, an e-mail or a code, so it is sent only when asked.
    debug_screenshots: bool = _bool("DEBUG_SCREENSHOTS")
    dryrun: bool = _bool("DRYRUN")
    show: bool = _bool("SHOW", default=True)
    width: int = _int("WIDTH", 1280)
    height: int = _int("HEIGHT", 720)
    vnc_login_timeout: int = _int("VNC_LOGIN_TIMEOUT", 180) # seconds
    novnc_port: str = os.getenv("NOVNC_PORT", "7080")
    vnc_ip: str = os.getenv("VNC_IP", "localhost")
    # Only whether VNC_PASSWORD is set, never its value: start-vnc.sh reads the password itself.
    vnc_password_set: bool = bool(os.getenv("VNC_PASSWORD"))
    # A proxy in front of noVNC asks for a login of its own (forward auth), so an empty VNC_PASSWORD is no open door (#112).
    vnc_external_auth: bool = _bool("VNC_EXTERNAL_AUTH")
    # Full public noVNC address for reverse proxies; replaces VNC_IP and NOVNC_PORT in links.
    vnc_url_base: str | None = os.getenv("VNC_URL")

    @property
    def vnc_url(self) -> str:
        """One-click noVNC link for notifications (autoconnect opens the session)."""
        base = (self.vnc_url_base or "").strip().rstrip("/")
        if base:
            # A bare host means a reverse proxy, which is practically always https.
            if "://" not in base:
                base = f"https://{base}"
            return f"{base}/?autoconnect=true"
        return f"http://{self.vnc_ip}:{self.novnc_port}/?autoconnect=true"

    scheduler_hours: int = _int("SCHEDULER_HOURS", 12)
    scheduler_timezone: str = os.getenv("SCHEDULER_TIMEZONE", "UTC").strip() or "UTC"
    # The browser's own time zone: "auto" asks where your IP is, "off" keeps UTC, or an IANA name such as Europe/Warsaw.
    browser_timezone: str = (os.getenv("BROWSER_TIMEZONE") or "auto").strip()
    # How often "auto" asks again: run, week or month. A zone you name, off, or TZ asks nothing at all.
    browser_timezone_refresh: str = (os.getenv("BROWSER_TIMEZONE_REFRESH") or "month").strip().lower()
    # The container's own TZ, read once here: the browser zone code sets TZ for a moment while Chrome starts.
    tz: str | None = os.getenv("TZ") or None
    scheduler_fixed_times: str = os.getenv("SCHEDULER_FIXED_TIMES", "")
    run_on_startup: bool = _bool("RUN_ON_STARTUP", default=True)
    # One pass, then the container stops, for people who schedule it from outside (cron, Ofelia).
    run_once: bool = _bool("RUN_ONCE", default=False)

    # --- DB Reset ---
    reset_db_games: bool = _bool("RESET_DB_GAMES", default=False)

    # --- Directories ---
    # _data_dir must resolve to /fgc/data (the Docker volume mount),
    # NOT /fgc/src/data.  config.py lives at /fgc/src/core/config.py,
    # so project root is .parent.parent.parent → /fgc.
    _data_dir: Path = Path(__file__).resolve().parent.parent.parent / "data"
    browser_dir: Path = Path(os.getenv("BROWSER_DIR") or "") if os.getenv("BROWSER_DIR") else _data_dir / "browser"
    screenshots_dir: Path = Path(os.getenv("SCREENSHOTS_DIR") or "") if os.getenv("SCREENSHOTS_DIR") else _data_dir / "screenshots"

    # --- Database ---
    database_url: str = f"sqlite+aiosqlite:///{_data_dir}/fgc.db"

    # --- Notifications ---
    discord_webhook: str | None = os.getenv("DISCORD_WEBHOOK")
    discord_suppress_embeds: bool = _bool("DISCORD_SUPPRESS_EMBEDS", default=True)
    notify_url: str | None = os.getenv("NOTIFY")  # apprise URL fallback
    notify_summary: bool = _bool("NOTIFY_SUMMARY", default=True)
    notify_errors: bool = _bool("NOTIFY_ERRORS", default=True)
    notify_claim_fails: bool = _bool("NOTIFY_CLAIM_FAILS", default=True)
    notify_already_claimed: bool = _bool("NOTIFY_ALREADY_CLAIMED", default=False)
    notify_updates: bool = _bool("NOTIFY_UPDATES", default=True)
    # A development build to test, once per version; NOTIFY_UPDATES=false silences this too.
    notify_dev_updates: bool = _bool("NOTIFY_DEV_UPDATES", default=True)
    notify_login_request: bool = _bool("NOTIFY_LOGIN_REQUEST", default=True)
    notify_test: bool = _bool("NOTIFY_TEST", default=False)
    # Outcomes that repeat every run because the user cannot do anything about them.
    notify_missing_base: bool = _bool("NOTIFY_MISSING_BASE", default=True)
    notify_download_only: bool = _bool("NOTIFY_DOWNLOAD_ONLY", default=True)
    # Above 0: the same failure reaches the summary at most once in that many hours (#111); the log still has every run.
    notify_repeated_fails_hours: int = max(0, _int("NOTIFY_REPEATED_FAILS_HOURS", 0))
    # Stores whose notifications are silenced (they still run and claim).
    notify_skip_stores: set = _skip_stores("NOTIFY_SKIP_STORES")
    # Summary entries matching this regular expression are left out (#114); one that needs you always shows.
    notify_hide_pattern: str = (os.getenv("NOTIFY_HIDE_PATTERN") or "").strip()

    def store_notify_enabled(self, store_name: str | None) -> bool:
        """False when the store's notifications are silenced via NOTIFY_SKIP_STORES."""
        return (store_name or "").lower() not in self.notify_skip_stores

    # --- Epic Games ---
    eg_email: str | None = os.getenv("EG_EMAIL") or os.getenv("EMAIL")
    eg_password: str | None = os.getenv("EG_PASSWORD") or os.getenv("PASSWORD")
    eg_otp_key: str | None = otp_key(_secret("EG_OTP_KEY", "EG_OTPKEY"))
    eg_parentalpin: str | None = os.getenv("EG_PARENTALPIN")
    # Recovery codes from Epic's authenticator setup, spent one at a time and
    # remembered in data/used_epic_codes.txt. Filling this in is what switches it on.
    eg_otp_codes: list[str] = [c.strip() for c in os.getenv("EG_OTP_CODES", "").split(",") if c.strip()]
    # Epic's weekly mobile giveaways (claimed on the same store pages as the PC games).
    eg_mobile: bool = _bool("EG_MOBILE", default=True)
    eg_mobile_platforms: str = os.getenv("EG_MOBILE_PLATFORMS", "android,ios")
    # DLC giveaways GamerPower finds for Epic.
    eg_claim_dlc: bool = _bool("EG_CLAIM_DLC", default=True)
    # A picture puzzle in Epic's checkout: off, the game waits for the next run and the summary says so; on, you are asked over VNC.
    eg_captcha_ask: bool = _bool("EG_CAPTCHA_ASK", default=False)
    # Experimental: a puzzle nobody solved is closed the way a person gives up, instead of left open behind the bot.
    eg_captcha_close: bool = _bool("EG_CAPTCHA_CLOSE", default=False)

    @property
    def eg_mobile_platform_list(self) -> list[str]:
        """EG_MOBILE_PLATFORMS as a clean list, ignoring anything but android/ios."""
        wanted = [p.strip().lower() for p in self.eg_mobile_platforms.split(",")]
        return [p for p in wanted if p in ("android", "ios")]

    # --- Prime Gaming ---
    pg_email: str | None = os.getenv("PG_EMAIL") or os.getenv("EMAIL")
    pg_password: str | None = os.getenv("PG_PASSWORD") or os.getenv("PASSWORD")
    pg_otp_key: str | None = otp_key(_secret("PG_OTP_KEY", "PG_OTPKEY"))
    pg_force_check_collected: bool = _bool("PG_FORCE_CHECK_COLLECTED")
    # Legacy Games account that Prime's Legacy Games codes are redeemed into.
    lg_email: str | None = os.getenv("LG_EMAIL")
    lg_password: str | None = _secret("LG_PASSWORD")

    # --- GOG ---
    gog_email: str | None = os.getenv("GOG_EMAIL") or os.getenv("EMAIL")
    gog_password: str | None = os.getenv("GOG_PASSWORD") or os.getenv("PASSWORD")
    gog_newsletter: bool = _bool("GOG_NEWSLETTER")
    gog_force_redeem: bool = _bool("GOG_FORCE_REDEEM")
    gog_otp_key: str | None = otp_key(_secret("GOG_OTP_KEY"))
    gog_otp_codes: list[str] = [c.strip() for c in os.getenv("GOG_OTP_CODES", "").split(",") if c.strip()]

    # --- Microsoft Store / Xbox ---
    ms_email: str | None = os.getenv("MS_EMAIL") or os.getenv("EMAIL")
    ms_password: str | None = os.getenv("MS_PASSWORD") or os.getenv("PASSWORD")
    ms_otp_key: str | None = otp_key(_secret("MS_OTP_KEY"))
    ms_force_redeem: bool = _bool("MS_FORCE_REDEEM")
    # DLC giveaways GamerPower finds for Xbox.
    ms_claim_dlc: bool = _bool("MS_CLAIM_DLC", default=True)

    # --- Microsoft Rewards (opt-in) ---
    # Each setting falls back to the Microsoft Store one above, never to it for an account of its own.
    ms_rewards_email: str | None = os.getenv("MS_REWARDS_EMAIL") or ms_email
    ms_rewards_password: str | None = os.getenv("MS_REWARDS_PASSWORD") or (
        os.getenv("PASSWORD") if os.getenv("MS_REWARDS_EMAIL") else ms_password)
    ms_rewards_otp_key: str | None = otp_key(_secret("MS_REWARDS_OTP_KEY")) or (
        None if os.getenv("MS_REWARDS_EMAIL") else ms_otp_key)
    # The Bing phone app's daily check-in and Read to Earn, sent as the app: riskier than the rest, so off by default.
    ms_rewards_app: bool = _bool("MS_REWARDS_APP")

    # --- Steam ---
    steam_username: str | None = os.getenv("STEAM_USERNAME")
    steam_password: str | None = os.getenv("STEAM_PASSWORD") or os.getenv("PASSWORD")
    # DLC from GamerPower and from Steam's own search.
    steam_claim_dlc: bool = _bool("STEAM_CLAIM_DLC", default=True)
    # Off leaves Steam to GamerPower's finds, a safety switch should Steam mind the search.
    steam_search: bool = _bool("STEAM_SEARCH", default=True)

    # --- Unity Asset Store ---
    unity_email: str | None = os.getenv("UNITY_EMAIL") or os.getenv("EMAIL")
    unity_password: str | None = os.getenv("UNITY_PASSWORD") or os.getenv("PASSWORD")
    # Claiming needs Unity's Terms of Service accepted once at checkout.
    unity_accept_tos: bool = _bool("UNITY_ACCEPT_TOS", default=True)

    # --- My Nintendo (only when STORES names it) ---
    nintendo_email: str | None = os.getenv("NINTENDO_EMAIL") or os.getenv("EMAIL")
    nintendo_password: str | None = os.getenv("NINTENDO_PASSWORD") or os.getenv("PASSWORD")
    # Promotional e-mails from Nintendo: true turns them on, false off, unset leaves your choice alone.
    nintendo_newsletter: bool | None = _choice("NINTENDO_NEWSLETTER")
    # An account without a Mii gets the first ready-made one, which the home page's Mii bonuses need.
    nintendo_set_mii: bool = _bool("NINTENDO_SET_MII", default=True)

    # --- Fab (Epic's asset marketplace, signs in with the Epic account) ---
    # Claiming requires accepting Fab's licence and the EU right-of-withdrawal waiver.
    fab_accept_eula: bool = _bool("FAB_ACCEPT_EULA", default=True)

    # --- Ubisoft ---
    ubi_email: str | None = os.getenv("UBI_EMAIL") or os.getenv("EMAIL")
    ubi_password: str | None = os.getenv("UBI_PASSWORD") or os.getenv("PASSWORD")
    ubi_otp_key: str | None = otp_key(_secret("UBI_OTP_KEY", "UBI_OTPKEY"))

    # --- GamerPower & Fanatical ---
    # Some GamerPower giveaways redirect to Fanatical.com,
    # which requires a Fanatical account + Steam account connection.
    # Switched on by naming it in STORES, like every side store.
    fanatical_email: str | None = os.getenv("FANATICAL_EMAIL") or os.getenv("EMAIL")
    fanatical_password: str | None = os.getenv("FANATICAL_PASSWORD") or os.getenv("PASSWORD")
    fanatical_otp_key: str | None = otp_key(_secret("FANATICAL_OTP_KEY"))
    # Keep the newsletter a claim signed you up for (false = unsubscribe, like GOG_NEWSLETTER).
    fanatical_newsletter: bool = _bool("FANATICAL_NEWSLETTER")

    # --- Itch.io ---
    itchio_email: str | None = os.getenv("ITCHIO_EMAIL") or os.getenv("EMAIL")
    itchio_password: str | None = os.getenv("ITCHIO_PASSWORD") or os.getenv("PASSWORD")
    # Spent one at a time and remembered in data/used_itchio_codes.txt. The README's
    # two-factor section explains how this differs from an authenticator secret.
    itchio_otp_key: str | None = otp_key(_secret("ITCHIO_OTP_KEY"))
    itchio_otp_codes: list[str] = [c.strip() for c in os.getenv("ITCHIO_OTP_CODES", "").split(",") if c.strip()]

    # --- IndieGala ---
    indiegala_email: str | None = os.getenv("INDIEGALA_EMAIL") or os.getenv("EMAIL")
    indiegala_password: str | None = os.getenv("INDIEGALA_PASSWORD") or os.getenv("PASSWORD")

    # --- AliExpress ---
    ae_email: str | None = os.getenv("AE_EMAIL") or os.getenv("EMAIL")
    ae_password: str | None = os.getenv("AE_PASSWORD") or os.getenv("PASSWORD")
    # Bot-flag guard: skip collecting under AE_MIN_COINS, then wait AE_FLAG_WAIT (> ~7-min penalty) and retry AE_FLAG_RETRIES times.
    ae_min_coins: int = _int("AE_MIN_COINS", 2)
    ae_flag_retries: int = _int("AE_FLAG_RETRIES", 3)
    ae_flag_wait: int = _int("AE_FLAG_WAIT", 480)  # seconds (> ~7-min penalty)
    # AliExpress serves the coin page empty most of the time (measured: 1 usable page in 8 looks
    # over four minutes), so each extra approach is a real chance. 0 gives up on the first look.
    ae_page_retries: int = _int("AE_PAGE_RETRIES", 4)

    # --- Unknown/Other Indirect Stores ---
    # Opening a site the bot does not know is not supported yet, so this stays off either way.
    gp_unknown_stores: bool = _bool("GP_UNKNOWN_STORES", default=False,
                                    legacy="UNKNOWN_STORES_ENABLE")

    # --- Module selection ---
    # Comma-separated list of stores to run (e.g. "steam,prime").
    # Empty = main.py's DEFAULT_STORES: everything except Fab, Unity and the GamerPower sites.
    stores: str = os.getenv("STORES", "")


cfg = Config()
