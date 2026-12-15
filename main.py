"""Free Games Claimer Remaster – main entry point.

This is the central "brain" of the application. When the Docker container starts,
this file is the first thing that runs. Here is what it does:

  1. Prints a startup banner with the version number and author.
  2. Initialises the SQLite database (creates tables if they don't exist).
  3. Starts a scheduler that automatically runs the claiming process every X hours.
  4. On each run, it goes through each enabled store (Steam, Epic, Prime, GOG)
     and tries to claim any free games available.
  5. After all stores are done, it checks if there are any GOG codes from
     Prime Gaming that still need to be redeemed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
from pathlib import Path
from logging.handlers import RotatingFileHandler
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from src.core.browser_timezone import refresh as refresh_browser_timezone
from src.core.config import cfg, hide_pattern, settings_warnings
from src.core.claimer import chrome_version, mask_account
from src.core.redact import RedactFilter, hide_settings
from src.core.database import init_db
from src.core.human_checks import week_summary
from src.core.display import vnc_viewers
from src.core.run_state import (booked, describe_wait, reset_run_state, set_next_run_source, unbook, utc_text,
                                waiting_for_you, waiting_names)
from src.core.selection import apply_run_selection
from src.core.updates import notify_if_update_available
from src.stores.aliexpress import claim_aliexpress
from src.stores.epic import claim_epic, claim_epic_booked
from src.stores.epic_fab import claim_fab, claim_fab_booked
from src.stores.gamerpower import SIDE_STORE_KEYS, claim_side_stores, discover_giveaways
from src.stores.gog import claim_gog
from src.stores.microsoft import claim_microsoft
from src.stores.ms_rewards import claim_ms_rewards
from src.stores.nintendo import claim_nintendo
from src.stores.prime import claim_prime
from src.stores.steam import claim_steam
from src.stores.unity import claim_unity
from src.stores.ubisoft import claim_ubisoft
from src.core.notifier import notify
from src.version import __version__, __author__, __repo__, __contributors__

# ---------------------------------------------------------------------------
# Logging – user-friendly by default, verbose only on errors
# ---------------------------------------------------------------------------
from rich.logging import RichHandler
from rich.markup import escape
from rich.console import Console

# This filter automatically adds the store name (e.g. "[Steam]", "[Epic]")
# in front of every log message, so you can easily tell which module is talking.
class StorePrefixFilter(logging.Filter):
    def filter(self, record):
        if record.name.startswith("fgc."):
            store = record.name.split(".")[-1]
            if store in ("epic", "steam", "gog", "prime", "microsoft", "msrewards", "aliexpress", "ubisoft", "fab", "unity", "nintendo", "legacygames"):
                store_map = {"gog": "GOG", "epic": "Epic", "steam": "Steam", "prime": "Prime", "microsoft": "Microsoft", "msrewards": "Microsoft Rewards", "aliexpress": "AliExpress", "ubisoft": "Ubisoft", "fab": "Fab", "unity": "Unity", "nintendo": "Nintendo", "legacygames": "Legacy Games"}
                prefix = escape(f"[{store_map[store]}]")
                # Prepend to the message template
                record.msg = f"{prefix} {record.msg}"
        return True

handler = RichHandler(
    console=Console(width=500),
    rich_tracebacks=True,
    show_path=False,       # hide file:line references
    show_level=True,
    show_time=True,        # Re-enabled per user request
    markup=True,
)
handler.addFilter(StorePrefixFilter())
# Passwords, sign-in names, notification tokens and game codes are masked in every line, whoever writes it.
hide_settings(cfg)
handler.addFilter(RedactFilter())

logging.basicConfig(
    level=logging.DEBUG if cfg.debug else logging.INFO,
    format="%(message)s",
    handlers=[handler],
)
logger = logging.getLogger("fgc")

# The masked log is also kept in data/logs, so a container recreated by an update keeps its history: 20 MB at most.
LOG_FILE_BYTES = 5 * 1024 * 1024
LOG_FILE_KEEP = 3


class PlainFormatter(logging.Formatter):
    """The log line with its rich markup taken out, for the file."""

    def format(self, record):
        text = super().format(record)
        try:
            from rich.text import Text
            return Text.from_markup(text).plain
        except Exception:
            return text


def log_file_handler(folder: Path) -> logging.Handler | None:
    """The same masked log in folder/fgc.log, rotated; None when the folder cannot be written."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
        log_file = RotatingFileHandler(folder / "fgc.log", maxBytes=LOG_FILE_BYTES, backupCount=LOG_FILE_KEEP, encoding="utf-8")
    except OSError:
        return None
    log_file.setFormatter(PlainFormatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S"))
    log_file.addFilter(RedactFilter())
    return log_file

# Libraries that would otherwise bury our own diagnostics: every CDP frame, every
# HTTP handshake, every SQLite call. DEBUG=true is about the bot, DEBUG_LIBS about these.
NOISY_LIBRARIES = (
    "nodriver", "uc", "websockets", "httpx", "httpcore",
    "aiosqlite", "sqlalchemy", "apscheduler", "tzlocal", "asyncio", "apprise",
    # Apprise sends through urllib3, whose request lines carry a Telegram bot token (#86).
    "urllib3",
    # python-markdown, which Apprise uses to write HTML, logs under the upper-case name.
    "MARKDOWN",
)
if not cfg.debug_libs:
    for _name in NOISY_LIBRARIES:
        logging.getLogger(_name).setLevel(logging.WARNING)
else:
    # Result rows can hold a game code the mask has not learned yet, so SQL shows statements only.
    for _name in ("sqlalchemy.engine", "aiosqlite"):
        logging.getLogger(_name).setLevel(logging.INFO)


# asyncio warns about Chrome PIDs we deliberately reaped ourselves in close_browser().
class ReapedChildFilter(logging.Filter):
    def filter(self, record):
        return not str(record.msg).startswith("Unknown child process pid")

logging.getLogger("asyncio").addFilter(ReapedChildFilter())

# ---------------------------------------------------------------------------
# Store registry – canonical name → (display name, coroutine function)
# ---------------------------------------------------------------------------

# Registry of all available store claimers.
# Each entry maps a short name to a (display name, function) pair.
# When the scheduler runs, it loops through these and calls each function.
ALL_CLAIMERS: dict[str, tuple[str, object]] = {
    "steam":      ("Steam",        claim_steam),
    "epic":       ("Epic Games",   claim_epic),
    "fab":        ("Fab",          claim_fab),
    "prime":      ("Prime Gaming", claim_prime),
    "gog":        ("GOG",          claim_gog),
    "microsoft":  ("Microsoft",    claim_microsoft),
    "msrewards":  ("Microsoft Rewards", claim_ms_rewards),
    "ubisoft":    ("Ubisoft",      claim_ubisoft),
    "unity":      ("Unity",        claim_unity),
    "nintendo":   ("Nintendo",     claim_nintendo),
    "aliexpress": ("AliExpress",   claim_aliexpress),
}

# Sites with no module of their own: GamerPower claims them, but they are chosen like any store.
# Each one needs an account there, so none of them runs unless STORES names it.
SIDE_STORES: tuple[str, ...] = ("itchio", "fanatical", "indiegala", "alienware")

# Stores that only redeem codes another store saved, so they run after it; chosen in STORES like any other.
REDEEM_STORES: dict[str, str] = {"legacygames": "Legacy Games"}

# Stores GamerPower hands its finds to. Naming one of these is reason enough to ask GamerPower.
GP_TARGETS: tuple[str, ...] = ("steam", "epic", "gog", "microsoft")

# What runs when neither the CLI nor STORES names anything. GamerPower goes last so the
# stores with their own module claim first and its database dedup can do its job.
DEFAULT_STORES: list[str] = ["steam", "epic", "prime", "gog", "microsoft", "ubisoft", "aliexpress", "legacygames"]

# Display name (e.g. "Prime Gaming") → canonical store key (e.g. "prime").
_DISPLAY_TO_KEY: dict[str, str] = {disp: key for key, (disp, _) in ALL_CLAIMERS.items()} \
    | {disp: key for key, disp in REDEEM_STORES.items()}


# Canonical store key → the name notifications use, the sites GamerPower claims included.
_KEY_TO_DISPLAY: dict[str, str] = {key: disp for disp, key in _DISPLAY_TO_KEY.items()} \
    | {key: label for label, key in SIDE_STORE_KEYS.items()}


def _store_key(name: str) -> str:
    """Map a display name or key to the canonical store key."""
    return _DISPLAY_TO_KEY.get(name, (name or "").lower())


# Accepted aliases → canonical name
_ALIASES: dict[str, str] = {
    "steam":         "steam",
    "steam-games":   "steam",
    "epic":          "epic",
    "epic-games":    "epic",
    "epicgames":     "epic",
    "fab":           "fab",
    "epic-fab":      "fab",
    "prime":         "prime",
    "prime-gaming":  "prime",
    "primegaming":   "prime",
    "amazon":        "prime",
    "gog":           "gog",
    "microsoft":     "microsoft",
    "microsoft-store": "microsoft",
    "ms":            "microsoft",
    "xbox":          "microsoft",
    "msrewards":     "msrewards",
    "ms-rewards":    "msrewards",
    "microsoft-rewards": "msrewards",
    "rewards":       "msrewards",
    "bing-rewards":  "msrewards",
    "ubisoft":       "ubisoft",
    "ubi":           "ubisoft",
    "unity":         "unity",
    "unity-assets":  "unity",
    "nintendo":      "nintendo",
    "my-nintendo":   "nintendo",
    "mynintendo":    "nintendo",
    "aliexpress":    "aliexpress",
    "ae":            "aliexpress",
    "itchio":        "itchio",
    "itch":          "itchio",
    "itch.io":       "itchio",
    "fanatical":     "fanatical",
    "indiegala":     "indiegala",
    "indie-gala":    "indiegala",
    "alienware":     "alienware",
    "alienware-arena": "alienware",
    "awa":           "alienware",
    # GamerPower is no longer a store of its own, see _resolve_stores().
    "legacygames":   "legacygames",
    "legacy-games":  "legacygames",
    "legacy":        "legacygames",
    "lg":            "legacygames",
    "gamerpower":    "gamerpower",
    "gp":            "gamerpower",
}

_FIXED_TIME_RE = re.compile(r"^\d{2}:\d{2}$")
_CLAIM_JOB_OPTIONS = {
    "max_instances": 1,
    "coalesce": True,
    "misfire_grace_time": 1800,
}
_claim_run_lock = asyncio.Lock()


def _parse_fixed_times(raw: str) -> list[tuple[int, int]]:
    """Parse SCHEDULER_FIXED_TIMES as comma-separated HH:MM values."""
    if not raw.strip():
        return []

    fixed_times: list[tuple[int, int]] = []
    invalid: list[str] = []
    seen: set[tuple[int, int]] = set()

    for value in (part.strip() for part in raw.split(",")):
        if not value:
            continue

        if not _FIXED_TIME_RE.fullmatch(value):
            invalid.append(value)
            continue

        hour, minute = (int(part) for part in value.split(":", 1))
        if hour > 23 or minute > 59:
            invalid.append(value)
            continue

        key = (hour, minute)
        if key in seen:
            continue

        seen.add(key)
        fixed_times.append(key)

    if invalid:
        logger.warning(
            "Ignoring invalid SCHEDULER_FIXED_TIMES value(s): %s. "
            "Use comma-separated HH:MM times, for example 07:30,17:05,21:30.",
            ", ".join(invalid),
        )

    return fixed_times


def _scheduler_timezone() -> ZoneInfo:
    """Return the configured scheduler timezone or fail with a clear message."""
    try:
        return ZoneInfo(cfg.scheduler_timezone)
    except ZoneInfoNotFoundError as exc:
        logger.error(
            "Invalid SCHEDULER_TIMEZONE '%s'. Use an IANA timezone name "
            "such as UTC, Europe/Berlin, America/New_York, or Asia/Tokyo.",
            cfg.scheduler_timezone,
        )
        raise SystemExit(2) from exc


def _selectable() -> list[str]:
    """Every name STORES accepts: a store with a module, and a site GamerPower claims."""
    return list(ALL_CLAIMERS) + list(SIDE_STORES) + list(REDEEM_STORES)


def _resolve_stores(raw: list[str]) -> list[str]:
    """Resolve a list of user-provided store names to canonical keys."""
    resolved = []
    for name in raw:
        key = _ALIASES.get(name.lower().strip())
        if key is None:
            logger.warning("Unknown store '%s' – ignoring. Valid: %s",
                           name, ", ".join(_selectable()))
            continue
        if key == "gamerpower":
            # GamerPower is a source now: its finds go to the store they belong to.
            logger.warning("'gamerpower' is not a store any more. Its finds go to the store they "
                           "belong to, so name the stores you want: STORES=steam,epic,itchio")
            continue
        if key not in resolved:
            resolved.append(key)
    return resolved


def _warn_about_settings() -> None:
    """Name the settings that do nothing, instead of ignoring them in silence (issue #40)."""
    for line in settings_warnings():
        name = line.split(" ", 1)[0].split("=", 1)[0]
        hint = ""
        store = _ALIASES.get(name[:-7].lower()) if name.endswith("_ENABLE") else None
        if store in _selectable():
            hint = f" Stores are chosen with STORES=..., so name {store} there to have it run."
        logger.warning("%s%s", line, hint)

    unknown = sorted(cfg.notify_skip_stores - set(_selectable()) - {"gamerpower"})
    if unknown:
        logger.warning("NOTIFY_SKIP_STORES names %s, which is not a store, so nothing is silenced there. "
                       "Valid: %s", ", ".join(unknown), ", ".join(_selectable()))


def _resolve_skip_stores() -> None:
    """NOTIFY_SKIP_STORES takes every name STORES takes, so ms or itch silence their store too."""
    cfg.notify_skip_stores = {_ALIASES.get(name, name) for name in cfg.notify_skip_stores}


def _selected_stores() -> list[str]:
    """Which store keys this run was asked for.

    Priority:
      1. CLI positional args  (e.g.  ``python main.py steam prime``)
      2. ``STORES`` env var   (e.g.  ``STORES=steam,prime``)
      3. ``DEFAULT_STORES``   (default)
    """
    # Collect positional args (skip flags like --once)
    cli_stores = [a for a in sys.argv[1:] if not a.startswith("-")]

    if cli_stores:
        selected = _resolve_stores(cli_stores)
    elif cfg.stores:
        selected = _resolve_stores([s for s in cfg.stores.split(",") if s.strip()])
    else:
        selected = list(DEFAULT_STORES)

    # Published so a side store only runs when this run asked for it.
    apply_run_selection(selected)
    logger.debug("Store selection: cli=%s STORES=%r -> %s", cli_stores, cfg.stores, selected)
    return selected


def _get_active_claimers(selected: list[str]) -> list[tuple[str, str, object]]:
    """Key, display name and entry point for every store with a module of its own."""
    return [(k, ALL_CLAIMERS[k][0], ALL_CLAIMERS[k][1]) for k in selected if k in ALL_CLAIMERS]


def _print_banner() -> None:
    """Print startup banner with version and author info."""
    commit = os.getenv("COMMIT", "")[:8]
    branch = os.getenv("BRANCH", "")
    build_info = f"  ({branch}@{commit})" if commit else ""

    W = 60  # inner width between ║ chars
    lines = [
        f"  Free Games Claimer Remaster  v{__version__}{build_info}",
        f"  by {__author__}",
        f"  {__repo__}",
    ]
    if __contributors__:
        contrib_str = ", ".join(__contributors__)
        lines.extend([
            "",
            f"  Special thanks to project contributors: {contrib_str}",
        ])
    print(f"\n╔{'═' * W}╗")
    for line in lines:
        print(f"║{line.ljust(W)}║")
    print(f"╚{'═' * W}╝\n")


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

# The running scheduler, so a run knows when the next one comes; None for a single run.
_scheduler = None


def _next_scheduled_run():
    """The earliest next start of a repeating job, or None when no later run is scheduled."""
    if _scheduler is None:
        return None
    times = [job.next_run_time for job in _scheduler.get_jobs()
             if job.next_run_time and job.id != "claim_all_startup"]
    return min(times) if times else None


# Stores whose checkout can keep a puzzle nobody solved for a meeting with you in noVNC.
MEETINGS = {"epic": ("Epic Games", claim_epic_booked), "fab": ("Fab", claim_fab_booked)}
# How often the bot looks whether you opened noVNC while it waits for you.
MEETING_LOOK = 10


async def warn_open_novnc() -> None:
    """Tell you once per start when noVNC has no password and its address in VNC_URL or VNC_IP is public."""
    from urllib.parse import urlsplit

    from src.core.redact import public_host
    link = urlsplit(cfg.vnc_url)
    public, guarded = public_host(link.hostname or ""), bool(link.password)
    # A login in VNC_URL means a proxy asks for one before noVNC.
    if cfg.vnc_password_set or guarded or cfg.vnc_external_auth or not public:
        logger.debug("noVNC password check: password set=%s, proxy login=%s, external auth=%s, public address=%s.",
                     cfg.vnc_password_set, guarded, cfg.vnc_external_auth, public)
        return
    logger.debug("noVNC has no password at a public address, sending the warning.")
    await notify("🔓 **noVNC has no password**\n\nYour noVNC address is public and `VNC_PASSWORD` is empty, so anyone who "
                 "finds it can use the browser signed in to your stores. Set `VNC_PASSWORD` in `.env` and restart the "
                 "container, or set `VNC_EXTERNAL_AUTH=true` when a reverse proxy in front asks for a login.\n"
                 f"🌐 {cfg.vnc_url}")


async def tell_bookings() -> None:
    """One notification for the puzzles kept since the last one, so you can come while the run goes on."""
    for store, items in booked().items():
        new = [item for item in items if not item.get("told")]
        for item in new:
            item["told"] = True
        if not new or not (cfg.notify_login_request and cfg.store_notify_enabled(store)):
            continue
        from src.core.notifier import markdown_safe
        lines = "\n".join(f"• {markdown_safe(item['title'])}: until {utc_text(item['until'])}" for item in new)
        await notify(f"🧩 **{MEETINGS[store][0]}: a captcha needs you**\n\n{lines}\n\n"
                     "Open noVNC before then (reload it if it is already open): once you connect, the bot opens the "
                     "checkout again (after the store it is on) and you solve a fresh puzzle, which expires about two "
                     "minutes after it shows.\n"
                     f"🌐 **Open VNC:** {cfg.vnc_url}")


def kept_lines() -> list:
    """The summary's lines for what waits for you in noVNC, for the stores whose notifications are on."""
    from src.core.notifier import markdown_safe
    return [f"**{MEETINGS[store][0]}**: {markdown_safe(item['title'])}, until {utc_text(item['until'])}"
            for store, items in booked().items() if cfg.store_notify_enabled(store) for item in items]


# NOTIFY_REPEATED_FAILS_HOURS: the same failure is told at most once in that many hours (#111); the log still has every run.
TOLD_FAILS_FILE = "told_fails.json"
# A failure that needs you (a captcha, a check that blocks the page, a sign-in) is told every time, whatever the setting.
NEEDS_YOU_FAILS = ("captcha", "blocked", "challenge", "login")


def told_fail_key(store: str, game: dict) -> str:
    """One failure: the store, the game's title and address (two games can share either one) and the reason."""
    return f"{store}|{game.get('title') or ''}|{game.get('url') or ''}|{game['status']}"


def drop_told_fails(store: str, games: list, told: dict, now: datetime, window: timedelta) -> list:
    """The entries to report, without a failure told within `window`; the ones told now are noted in `told`."""
    out = []
    for game in games:
        status = game["status"].lower()
        if "fail" not in status or any(word in status for word in NEEDS_YOU_FAILS):
            out.append(game)
            continue
        key = told_fail_key(store, game)
        try:
            last = datetime.fromisoformat(told[key]) if key in told else None
        except (TypeError, ValueError):
            last = None
        if last is not None and now - last < window:
            continue
        told[key] = now.isoformat()
        out.append(game)
    return out


def load_told_fails(now: datetime, window: timedelta) -> dict:
    """The failures told within `window`, older ones dropped; {} when the file is missing or broken."""
    try:
        told = json.loads((cfg._data_dir / TOLD_FAILS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    keep = {}
    for key, when in (told.items() if isinstance(told, dict) else []):
        try:
            if now - datetime.fromisoformat(when) < window:
                keep[key] = when
        except (TypeError, ValueError):
            continue
    return keep


def save_told_fails(told: dict) -> None:
    """Keep the failures told, so the next runs can leave them out."""
    try:
        (cfg._data_dir / TOLD_FAILS_FILE).write_text(json.dumps(told, indent=1), encoding="utf-8")
    except OSError as exc:
        logger.debug("Could not save %s: %s", TOLD_FAILS_FILE, exc)


def summary_games(result: dict) -> list:
    """A store's entries the summary shows, by the NOTIFY_* switches."""
    # Owned and skipped entries need NOTIFY_ALREADY_CLAIMED (off), failed ones NOTIFY_CLAIM_FAILS (on).
    keep_owned = cfg.notify_already_claimed
    relevant_games = [
        g for g in result["games"]
        if "status" in g
        and (keep_owned or "exist" not in g["status"].lower())
        and (keep_owned or "already" not in g["status"].lower())
        and (keep_owned or "skip" not in g["status"].lower() or "dry run" in g["status"].lower())
        and (cfg.notify_claim_fails or "fail" not in g["status"].lower())
        and (cfg.notify_missing_base or "missing_base" not in g["status"].lower())
        and "skipped:missing_base" not in g["status"].lower()
        and (cfg.notify_download_only or "download" not in g["status"].lower())
    ]
    pattern = hide_pattern(cfg.notify_hide_pattern)
    if pattern:
        shown = [g for g in relevant_games if not hidden_by_pattern(g, pattern)]
        if len(shown) < len(relevant_games):
            logger.debug("Summary: %d entr(ies) for %s hidden by NOTIFY_HIDE_PATTERN.", len(relevant_games) - len(shown), result.get("store"))
        relevant_games = shown
    return relevant_games


def entry_text(game: dict) -> str:
    """An entry as "[title](url): status" from what the store gave, before the summary's formatting; NOTIFY_HIDE_PATTERN reads this."""
    return f"[{game.get('title', 'Unknown')}]({game.get('url', '')}): {game.get('status', '?')}"


def hidden_by_pattern(game: dict, pattern) -> bool:
    """True when the entry matches the pattern; a captcha, check or sign-in that needs you is never hidden."""
    status = str(game.get("status") or "").lower()
    return not any(word in status for word in NEEDS_YOU_FAILS) and bool(pattern.search(entry_text(game)))


def store_time_limit() -> int:
    """Seconds one store may run: an hour, plus four of its waits for you in noVNC."""
    return 3600 + 4 * cfg.vnc_login_timeout


async def within_limit(name: str, call, store: str | None = None):
    """Await one store's run; past the limit it is stopped, its browser closed, and None returned."""
    limit = store_time_limit()
    try:
        return await asyncio.wait_for(call, timeout=limit)
    except asyncio.TimeoutError:
        # Live 7.11: AliExpress hung on a page for 23 minutes, and every later run would have been skipped behind it.
        logger.warning("%s ran longer than %d minutes and was stopped; the next run tries it again.", name, limit // 60)
        if cfg.notify_errors and (store is None or cfg.store_notify_enabled(store)):
            await notify(f"{name} ran longer than {limit // 60} minutes and was stopped; the next run tries it again.")
        return None


async def _meet(store: str, items: list, with_you: bool) -> None:
    """Run one store for its kept items, then tell you how it went."""
    name, meet = MEETINGS[store]
    try:
        res = await within_limit(f"{name} noVNC meeting", meet(items, with_you), store)
    except Exception:
        logger.exception("✗ %s noVNC meeting crashed", name)
        return
    found = (res or {}).get("games") or []
    logger.debug("%s meeting returned: %s", name, [(g.get("title"), g.get("status")) for g in found])
    games = summary_games({"store": name, "games": found})
    if games and cfg.notify_summary and cfg.store_notify_enabled(store):
        from src.core.notifier import format_game_list
        how = "with you in noVNC" if with_you else "on its own last try"
        await notify(f"**{name}** {how}:\n{format_game_list(games)}")


async def keep_appointments(final: bool) -> None:
    """Meet you in noVNC for the kept puzzles once you connected after being asked; with final, wait until each one's time is up."""
    # Said again after each meeting while something still waits, so the log always shows what the bot is doing.
    announce = final
    while booked():
        if announce:
            latest = max(item["until"] for items in booked().values() for item in items)
            logger.info("Waiting for you in noVNC until %s: once you connect, the bot opens the kept checkouts again.",
                        utc_text(latest))
            announce = False
        viewers = vnc_viewers()
        for store, items in booked().items():
            # Only a connection that was not there when you were asked counts, so a tab left open does not start it.
            came = viewers is not None and any(viewers - item["seen"] for item in items)
            # Read for each store: a meeting before it can take minutes.
            now = datetime.now(timezone.utc)
            due = [item for item in items if item["until"] <= now]
            if came:
                logger.info("You opened noVNC, so %s opens the checkout of %s again.", MEETINGS[store][0],
                            ", ".join(f"'{item['title']}'" for item in items))
                unbook(store, items)
                await _meet(store, items, True)
                announce = final
            elif due:
                unbook(store, due)
                own = [item for item in due if item["last_chance"]]
                for item in due:
                    if not item["last_chance"]:
                        logger.info("Nobody came for '%s' in noVNC, it waits for the next run.", item["title"])
                if own:
                    logger.info("Trying once more by itself before the giveaway ends, nobody came in noVNC for %s.",
                                ", ".join(f"'{item['title']}'" for item in own))
                    await _meet(store, own, False)
                    announce = final
        if not final:
            return
        if booked():
            await asyncio.sleep(MEETING_LOOK)


async def run_claimers() -> None:
    """Run selected claimers sequentially (they each open their own browser)."""
    # Each run starts fresh: a store that was waiting for you hours ago gets another chance.
    reset_run_state()
    # The browser can change with every image, and a change there is the first suspect when a store starts to ask more.
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug("Version %s, browser %s.", __version__, await asyncio.to_thread(chrome_version) or "unknown")
    logger.debug("Next scheduled run: %s", _next_scheduled_run() or "none, this is the last one")
    selected = _selected_stores()
    claimers = _get_active_claimers(selected)
    sides = [key for key in selected if key in SIDE_STORES]
    redeemers = [key for key in selected if key in REDEEM_STORES]

    if not claimers and not sides and not redeemers:
        logger.warning("No valid stores selected. Nothing to do.")
        return

    store_names = [name for _, name, _ in claimers]
    logger.info("🎮 Starting claiming run… %s", ", ".join(
        store_names + [_KEY_TO_DISPLAY.get(k, k) for k in sides] + [REDEEM_STORES[k] for k in redeemers]))

    # Long-running containers never restart, so this is the only place they'd hear about a release.
    await notify_if_update_available()

    # Before any browser starts, so every store's Chrome shows the time zone your IP address is in.
    try:
        await refresh_browser_timezone()
    except Exception as e:
        logger.debug("Browser time zone left as it was: %s", e)

    # GamerPower first: it finds giveaways, the stores below claim them. One pass, and only
    # when something in this run can use it.
    routed: dict = {}
    if sides or any(key in GP_TARGETS for key in selected):
        routed = await discover_giveaways()

    aggregated_results = []

    for key, name, func in claimers:
        try:
            logger.debug("▶ Running %s claimer…", name)
            res = await within_limit(name, func(routed.get(key)) if key in GP_TARGETS else func(), _store_key(name))
            if isinstance(res, dict):
                # Titles only: Prime's statuses and links carry whole game codes.
                logger.debug("%s returned %d game entr(ies): %s", name, len(res.get("games") or []),
                             [g.get("title") for g in res.get("games") or []])
            if isinstance(res, dict) and res.get("games"):
                aggregated_results.append(res)
        except Exception:
            logger.exception("✗ %s crashed", name)
            if cfg.notify_errors and cfg.store_notify_enabled(_store_key(name)):
                await notify(f"{name} claimer crashed with an unhandled exception. Check logs.")
        # Between stores, never inside one: you may have opened noVNC for a kept puzzle meanwhile.
        await keep_appointments(final=False)
        await tell_bookings()

    # After standard claimers finish, check for pending GOG codes from Prime Gaming.
    # Only run if there are actually codes with status="claimed" waiting,
    # or if GOG_FORCE_REDEEM is explicitly enabled.
    if "GOG" not in store_names:
        logger.debug("Skipping pending GOG codes redemption as 'gog' is not in STORES.")
    else:
        try:
            from src.core.database import async_session, ClaimedGame
            from sqlalchemy import select
            
            # Quick check: are there any pending GOG codes at all?
            has_pending = False
            async with async_session() as session:
                if cfg.gog_force_redeem:
                    has_pending = True  # Force mode: always check
                else:
                    stmt = select(ClaimedGame).where(
                        ClaimedGame.status == "claimed",
                        ClaimedGame.code.isnot(None),
                        ClaimedGame.code != ""
                    ).limit(1)
                    result = await session.execute(stmt)
                    has_pending = result.scalars().first() is not None
            
            if has_pending:
                from src.stores.gog import GOGClaimer
                gog = GOGClaimer()
                await within_limit("GOG code redemption", gog.redeem_pending_codes(), "gog")
                if gog.notify_games:
                    gog_entry = next((e for e in aggregated_results if e["store"] == "GOG"), None)
                    if gog_entry:
                        gog_entry["games"].extend(gog.notify_games)
                    else:
                        aggregated_results.append({"store": "GOG", "user": gog.user, "games": gog.notify_games})
            else:
                logger.debug("No pending GOG codes to redeem.")
        except Exception:
            logger.exception("Failed to run post-claim GOG code redemption")

    # Microsoft codes from Prime Gaming, redeemed here so Prime has already saved this run's codes.
    if "Microsoft" not in store_names:
        logger.debug("Skipping pending Microsoft codes as 'microsoft' is not in STORES.")
    else:
        try:
            from src.stores.microsoft import MicrosoftClaimer

            ms_claimer = MicrosoftClaimer()
            await within_limit("Microsoft code redemption", ms_claimer.redeem_pending_codes(), "microsoft")
            if ms_claimer.notify_games:
                ms_entry = next((e for e in aggregated_results if e["store"] == "Microsoft"), None)
                if ms_entry:
                    ms_entry["games"].extend(ms_claimer.notify_games)
                else:
                    aggregated_results.append(
                        {"store": "Microsoft", "user": ms_claimer.user, "games": ms_claimer.notify_games}
                    )
        except Exception:
            logger.exception("Failed to run post-claim Microsoft code redemption")

    # Legacy Games codes from Prime Gaming, redeemed into the LG_EMAIL account in the same run: they expire within days.
    if "legacygames" not in redeemers:
        logger.debug("Skipping Legacy Games codes as 'legacy' is not in STORES.")
    else:
        try:
            from src.stores.legacygames import LegacyGamesClaimer

            lg_claimer = LegacyGamesClaimer()
            await within_limit("Legacy Games code redemption", lg_claimer.redeem_pending_codes(), "legacygames")
            if lg_claimer.notify_games:
                aggregated_results.append(
                    {"store": "Legacy Games", "user": lg_claimer.user, "games": lg_claimer.notify_games}
                )
        except Exception:
            logger.exception("Failed to run post-claim Legacy Games code redemption")

    # Last: the sites with no module of their own, all in one browser window.
    # Also without new giveaways: a Fanatical key that did not show at its claim is looked for here.
    if sides:
        try:
            res = await within_limit("GamerPower side stores", claim_side_stores(routed))
            if isinstance(res, dict) and res.get("games"):
                aggregated_results.append(res)
        except Exception:
            logger.exception("✗ GamerPower side stores crashed")

    # Steam keys a side site handed out (Fanatical), activated after the sites that hand them out.
    if "Steam" in store_names:
        try:
            from src.stores.steam import SteamClaimer

            steam_keys = SteamClaimer()
            await within_limit("Steam key activation", steam_keys.redeem_pending_keys(), "steam")
            if steam_keys.notify_games:
                steam_entry = next((e for e in aggregated_results if e["store"] == "Steam"), None)
                if steam_entry:
                    steam_entry["games"].extend(steam_keys.notify_games)
                else:
                    aggregated_results.append({"store": "Steam", "user": steam_keys.user, "games": steam_keys.notify_games})
        except Exception:
            logger.exception("Failed to activate pending Steam keys")

    # Final Summary Notification
    # A store that only waited for you returns no games, and "Needed you" must still arrive.
    await keep_appointments(final=False)
    if cfg.notify_summary and (aggregated_results or waiting_for_you() or booked()):
        from src.core.notifier import format_game_list, markdown_safe
        msg_parts = []
        now = datetime.now(timezone.utc)
        window = timedelta(hours=cfg.notify_repeated_fails_hours)
        told = load_told_fails(now, window) if cfg.notify_repeated_fails_hours > 0 else None
        for result in aggregated_results:
            # Skip stores whose notifications are silenced (NOTIFY_SKIP_STORES).
            if not cfg.store_notify_enabled(_store_key(result.get("store", ""))):
                continue
            relevant_games = summary_games(result)
            if told is not None:
                kept = drop_told_fails(_store_key(result.get("store", "")), relevant_games, told, now, window)
                if len(kept) < len(relevant_games):
                    logger.debug("Summary: %d failure(s) for %s already told in the last %d hours left out (NOTIFY_REPEATED_FAILS_HOURS).",
                                 len(relevant_games) - len(kept), result.get("store"), cfg.notify_repeated_fails_hours)
                relevant_games = kept
            
            if not relevant_games:
                logger.debug("Summary: nothing to report for %s (all %d entr(ies) filtered out)",
                             result.get("store"), len(result["games"]))
                continue
                
            # The mask's "***" would open bold on Discord and Telegram and swallow the line below.
            account = markdown_safe(mask_account(result.get('user'))) if result.get('user') else ""
            header = f"**{result['store']}** ({account}):" if account else f"**{result['store']}**:"
            msg_parts.append(f"{header}\n{format_game_list(relevant_games)}")
            
        # Kept out of the per-store lists: the summary filter drops anything that says "skipped".
        stuck = {(name, why, item): n for (name, why, item), n in waiting_for_you().items() if cfg.store_notify_enabled(name)}
        if stuck:
            names = waiting_names()
            lines = [f"**{_KEY_TO_DISPLAY.get(name, name.title())}**: "
                     f"{describe_wait(why, count, item, [markdown_safe(n) for n in names.get((name, why, item), [])])}"
                     for (name, why, item), count in sorted(stuck.items())]
            msg_parts.append("🙋 Needed you:\n" + "\n".join(lines))

        kept = kept_lines()
        if kept:
            msg_parts.append("🧩 Waiting for you in noVNC (the bot opens the checkout once you connect):\n" + "\n".join(kept))

        if msg_parts:
            final_msg = "\n\n".join(msg_parts)
            if cfg.dryrun:
                final_msg = "🛑 **DRY RUN SUMMARY: games remaining to be claimed**\n\n" + final_msg
            await notify(final_msg)
        # Saved once the summary went out, so a failure is only "told" after it was sent.
        if told is not None:
            save_told_fails(told)

    # How often each store asked, so a store that asks too often shows up in any log you send.
    asked = week_summary()
    if asked:
        logger.info("Human checks in the last 7 days: %s.", asked)
    await keep_appointments(final=True)
    logger.info("✔ Claiming run complete.")


async def reset_recent_games(session_factory=None, days: int = 7) -> int:
    """RESET_DB_GAMES: forget the last days' claims, never a row holding a code or key still to redeem."""
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import delete, or_
    from src.core.database import async_session, ClaimedGame

    since = datetime.now(timezone.utc) - timedelta(days=days)
    async with (session_factory or async_session)() as session:
        res = await session.execute(delete(ClaimedGame).where(
            ClaimedGame.created_at >= since,
            or_(ClaimedGame.code.is_(None), ClaimedGame.code == ""),
        ))
        await session.commit()
        return res.rowcount


async def run_claimers_scheduled() -> None:
    """Run claimers from scheduler jobs without overlapping executions."""
    if _claim_run_lock.locked():
        logger.warning("A claiming run is already in progress; skipping this scheduled trigger.")
        return

    async with _claim_run_lock:
        await run_claimers()


async def main() -> None:
    """Initialise DB and either run once or start the scheduler."""
    # Attached here, not at import, so the tests never write to your data folder.
    log_file = log_file_handler(cfg._data_dir / "logs")
    if log_file:
        logging.getLogger().addHandler(log_file)
    _print_banner()
    await notify_if_update_available(at_startup=True)
    _resolve_skip_stores()
    # Effective settings (no credentials), the first thing worth knowing in a bug report.
    logger.debug(
        "Settings: dryrun=%s debug_libs=%s show=%s %dx%d stores=%r scheduler_hours=%s fixed=%r tz=%s "
        "browser_tz=%s/%s TZ=%s "
        "notify(summary=%s errors=%s fails=%s login=%s skip=%s) eg_mobile=%s(%s) data=%s",
        cfg.dryrun, cfg.debug_libs, cfg.show, cfg.width, cfg.height, cfg.stores or "all",
        cfg.scheduler_hours, cfg.scheduler_fixed_times, cfg.scheduler_timezone,
        cfg.browser_timezone, cfg.browser_timezone_refresh, cfg.tz or "unset",
        cfg.notify_summary, cfg.notify_errors, cfg.notify_claim_fails, cfg.notify_login_request,
        sorted(cfg.notify_skip_stores) or "none", cfg.eg_mobile, ",".join(cfg.eg_mobile_platform_list) or "none",
        cfg._data_dir,
    )
    _warn_about_settings()
    await init_db()
    logger.info("Database ready.")

    if cfg.reset_db_games:
        try:
            removed = await reset_recent_games()
            if removed > 0:
                logger.info("Reset %d entry(s) from the last 7 days from history, codes still to redeem kept. "
                            "This runs at every start until you set RESET_DB_GAMES=false again.", removed)
            else:
                logger.debug("DB reset requested, but no entries found from the last 7 days.")
        except Exception as e:
            logger.error("Failed to reset DB games: %s", e)

    await warn_open_novnc()

    # Send a test notification if NOTIFY_TEST=true (for verifying notification setup)
    if cfg.notify_test:
        logger.info("🔔 NOTIFY_TEST=true, sending test notification...")
        services = ", ".join(filter(None, [
            "Discord" if cfg.discord_webhook else None,
            "Apprise" if cfg.notify_url else None,
        ])) or "⚠️ None configured"
        test_msg = (
            "🔔 **Free Games Claimer: Test Notification**\n\n"
            "✅ If you see this message, your notification setup is working correctly!\n\n"
            f"**Version:** v{__version__}\n"
            f"**Services:** {services}"
        )
        await notify(test_msg)
        logger.info("✅ Test notification dispatched! Check your configured services. "
                     "Set NOTIFY_TEST=0 in your .env to disable this on future restarts.")

    # If --once flag is set, run a single pass and exit
    if "--once" in sys.argv:
        await run_claimers()
        return

    fixed_times = _parse_fixed_times(cfg.scheduler_fixed_times)
    fixed_timezone = _scheduler_timezone() if fixed_times else None
    nothing_scheduled = cfg.scheduler_hours <= 0 and not fixed_times

    # One pass, then stop, so an outside scheduler (cron, Ofelia) can drive the container.
    # Nothing scheduled at all means the same thing, which is what SCHEDULER_HOURS=0 looks like.
    if cfg.run_once or nothing_scheduled:
        if cfg.run_once:
            logger.info("RUN_ONCE is set: one claiming run, then the container stops.")
        else:
            logger.info("Nothing is scheduled (SCHEDULER_HOURS=%s, no fixed times): one claiming run, "
                        "then the container stops. Set SCHEDULER_HOURS or SCHEDULER_FIXED_TIMES to keep "
                        "it running.", cfg.scheduler_hours)
        if not cfg.run_on_startup:
            logger.warning("RUN_ON_STARTUP=false leaves nothing to do at all, stopping without a run.")
            return
        await run_claimers()
        logger.info("Run complete, stopping. Docker restarts the container unless the compose file "
                    'says restart: "no", which is what an outside scheduler needs.')
        return

    # Otherwise start the scheduler

    global _scheduler
    scheduler = AsyncIOScheduler(job_defaults=_CLAIM_JOB_OPTIONS)
    _scheduler = scheduler
    set_next_run_source(_next_scheduled_run)
    if cfg.scheduler_hours > 0:
        scheduler.add_job(
            run_claimers_scheduled,
            # Interval, not cron: a cron step ("*/24") is invalid for 24h and longer.
            trigger=IntervalTrigger(hours=cfg.scheduler_hours),
            id="claim_all",
            name="Claim free games",
            replace_existing=True,
        )
    else:
        logger.info("Interval scheduler disabled because SCHEDULER_HOURS=%s.", cfg.scheduler_hours)

    for hour, minute in fixed_times:
        scheduler.add_job(
            run_claimers_scheduled,
            trigger=CronTrigger(hour=hour, minute=minute, timezone=fixed_timezone),
            id=f"claim_fixed_{hour:02d}_{minute:02d}",
            name=f"Claim free games at {hour:02d}:{minute:02d}",
            replace_existing=True,
        )

    # Delay slightly to ensure TurboVNC/X11 is fully initialized BEFORE starting Chrome
    logger.info("Waiting for virtual display to initialize...")
    await asyncio.sleep(3)

    # Also run immediately on startup
    if cfg.run_on_startup:
        scheduler.add_job(
            run_claimers_scheduled,
            id="claim_all_startup",
            name="Initial claiming run",
            replace_existing=True,
        )
    else:
        logger.info("Initial claiming run disabled by RUN_ON_STARTUP=false.")

    scheduler.start()
    interval_text = (
        f"runs every {cfg.scheduler_hours} hours"
        if cfg.scheduler_hours > 0
        else "interval disabled"
    )
    fixed_text = (
        "fixed daily times: "
        + ", ".join(f"{hour:02d}:{minute:02d}" for hour, minute in fixed_times)
        + f" ({cfg.scheduler_timezone})"
        if fixed_times
        else "no fixed daily times configured"
    )
    logger.info("Scheduler active - %s; %s.", interval_text, fixed_text)

    try:
        # Keep the event loop alive
        while True:
            await asyncio.sleep(3600)
    except (KeyboardInterrupt, SystemExit):
        logger.info("Shutting down…")
        scheduler.shutdown(wait=False)


if __name__ == "__main__":
    asyncio.run(main())
