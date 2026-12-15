"""Update check: tells you once per version about a newer release, and about a development build to test.

Reads GitHub's latest release and the repo's tags (no account, nothing sent about you); a failure never stops a run.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone

import httpx

from src.core.config import cfg
from src.version import __repo__, __version__

logger = logging.getLogger("fgc.updates")

STATE_FILE = "update_check.json"

# Wait this long before asking GitHub again (shorter after a failed attempt).
CHECK_INTERVAL = timedelta(hours=24)
RETRY_INTERVAL = timedelta(hours=1)


def _parse_version(text: str) -> tuple[int, ...]:
    """Turn '1.5', 'v1.5' or 'v1.3d' into a comparable number tuple."""
    match = re.match(r"[vV]?(\d+(?:\.\d+)*)", str(text or "").strip())
    if not match:
        return ()
    return tuple(int(part) for part in match.group(1).split("."))


def _owner_repo() -> str:
    return str(__repo__).rstrip("/").split("github.com/")[-1]


def _releases_url() -> str:
    """Latest-release endpoint for this repo (works for forks too)."""
    return f"https://api.github.com/repos/{_owner_repo()}/releases/latest"


def _tags_url() -> str:
    """The repo's tags: a development build is a `v1.20d` tag with no GitHub release of its own."""
    return f"https://api.github.com/repos/{_owner_repo()}/tags?per_page=100"


def is_dev_tag(text: str) -> bool:
    """True for a development build's tag such as v1.20d."""
    return bool(re.fullmatch(r"[vV]?\d+(?:\.\d+)*d", str(text or "").strip()))


def running_dev() -> bool:
    """True on a development image: built from a dev tag or the dev branch, or pulled with FGC_TAG=dev."""
    # BRANCH is the tag or branch the image was built from; a local build leaves it empty, so FGC_TAG from .env decides.
    branch = (os.getenv("BRANCH") or "").strip().lower()
    if branch:
        return branch == "dev" or is_dev_tag(branch)
    tag = (os.getenv("FGC_TAG") or "").strip().lower()
    return tag == "dev" or is_dev_tag(tag)


def _running_label() -> str:
    """What you run, as the notice names it: the dev tag when the image knows it."""
    branch = (os.getenv("BRANCH") or "").strip()
    return branch if is_dev_tag(branch) else f"v{__version__}"


def _state_path():
    return cfg._data_dir / STATE_FILE


def _load_state() -> dict:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(state: dict) -> None:
    try:
        _state_path().write_text(json.dumps(state, indent=2), encoding="utf-8")
    except Exception as e:
        logger.debug("Could not write %s: %s", STATE_FILE, e)


def _due_for_check(state: dict) -> bool:
    """False while the last check is still recent enough."""
    try:
        last = datetime.fromisoformat(state["last_check"])
    except Exception:
        return True
    wait = RETRY_INTERVAL if state.get("last_result") == "error" else CHECK_INTERVAL
    return datetime.now(timezone.utc) - last >= wait


async def fetch_latest_release() -> dict | None:
    """Read the newest published release from GitHub. None on any failure."""
    url = _releases_url()
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url, headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"fgc-remaster/{__version__}",
            })
            resp.raise_for_status()
            data = resp.json()
    except Exception as e:
        logger.debug("Update check failed (%s): %s", url, e)
        return None

    tag = str(data.get("tag_name") or "").strip()
    version = tag.lstrip("vV")
    if not _parse_version(tag):
        logger.debug("Update check: unusable tag_name %r", tag)
        return None
    return {
        "version": version,
        "tag": tag,
        "url": data.get("html_url") or f"{__repo__}/releases/latest",
    }


async def fetch_latest_dev() -> dict | None:
    """The newest development build's tag on GitHub. None on any failure or when there is none."""
    url = _tags_url()
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url, headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"fgc-remaster/{__version__}",
            })
            resp.raise_for_status()
            data = resp.json()
    except Exception as e:
        logger.debug("Development build check failed (%s): %s", url, e)
        return None
    tags = [str(t.get("name") or "") for t in data if isinstance(t, dict)] if isinstance(data, list) else []
    newest = newest_dev_tag(tags)
    if newest is None:
        logger.debug("Development build check: no dev tag among %d tag(s).", len(tags))
    return newest


def newest_dev_tag(tags: list) -> dict | None:
    """The highest dev tag by number, not by name: v1.20d comes after v1.9d."""
    dev = [t.strip() for t in tags if is_dev_tag(t)]
    if not dev:
        return None
    tag = max(dev, key=_parse_version)
    return {"version": tag.lstrip("vV")[:-1], "tag": tag}


def dev_to_announce(dev: dict | None, release: dict | None, on_dev: bool) -> bool:
    """A dev build newer than what you run; on the stable image also newer than the last stable release."""
    if not dev:
        return False
    newer = _parse_version(dev["version"])
    if on_dev:
        return newer > max(_parse_version(_running_label()), _parse_version(__version__))
    # Without the stable release to compare, a dev build that the release already caught up with could be offered.
    return release is not None and newer > _parse_version(__version__) and newer > _parse_version(release["version"])


def build_dev_message(dev: dict, on_dev: bool) -> str:
    """Short notice of a development build, with how to try it and how to go back."""
    notes = f"{__repo__}/blob/dev/CHANGELOG.md"
    if on_dev:
        return (f"🧪 **New development build: {dev['tag']}**\n"
                f"You are running {_running_label()}.\n"
                f"What changed: {notes}\n"
                f"To update: `docker compose pull && docker compose up -d`")
    return (f"🧪 **Development build to test: {dev['tag']}**\n"
            f"You are running v{__version__}, the stable build.\n"
            f"What's in it: {notes}\n"
            f"To try it: set `FGC_TAG=dev` in `.env`, then `docker compose pull && docker compose up -d`\n"
            f"To go back: remove `FGC_TAG` and run the same command.")


def build_message(release: dict) -> str:
    """Short, factual update notice."""
    return (
        f"🔄 **Update available: {release['tag']}**\n"
        f"You are running v{__version__}.\n"
        f"What changed: {release['url']}\n"
        f"To update: `docker compose pull && docker compose up -d`"
    )


async def notify_if_update_available(*, at_startup: bool = False) -> None:
    """Check for a newer release and notify once per version. Never raises."""
    if not cfg.notify_updates:
        return

    state = _load_state()
    if not at_startup and not _due_for_check(state):
        logger.debug("Update check skipped (last check %s)", state.get("last_check"))
        return

    release = await fetch_latest_release()
    state["last_check"] = datetime.now(timezone.utc).isoformat()
    state["last_result"] = "error" if release is None else "ok"
    if release is not None:
        await _announce_release(release, state)
    if cfg.notify_dev_updates:
        await _announce_dev(release, state)
    _save_state(state)


async def _announce_release(release: dict, state: dict) -> None:
    """Notify once about a stable release newer than what you run."""
    if _parse_version(release["version"]) <= _parse_version(__version__):
        logger.debug("Up to date (running %s, latest release %s)", __version__, release["tag"])
        return

    logger.info("⬆️ Update available: %s (you are running v%s). %s",
                release["tag"], __version__, release["url"])

    if state.get("notified_version") == release["version"]:
        logger.debug("Update %s already announced, not notifying again", release["tag"])
        return

    from src.core.notifier import notify

    try:
        await notify(build_message(release), title="Free Games Claimer update")
        state["notified_version"] = release["version"]
    except Exception as e:
        logger.debug("Could not send update notification: %s", e)


async def _announce_dev(release: dict | None, state: dict) -> None:
    """Notify once about a development build to test, or on a dev image about a newer one."""
    on_dev = running_dev()
    dev = await fetch_latest_dev()
    if not dev_to_announce(dev, release, on_dev):
        logger.debug("No development build to announce (newest %s, running %s on the %s image).",
                     dev["tag"] if dev else None, _running_label(), "dev" if on_dev else "stable")
        return
    if state.get("notified_dev_version") == dev["version"]:
        logger.debug("Development build %s already announced, not notifying again", dev["tag"])
        return

    logger.info("🧪 Development build %s is out%s.", dev["tag"], "" if on_dev else ", FGC_TAG=dev to try it")
    from src.core.notifier import notify

    try:
        await notify(build_dev_message(dev, on_dev), title="Free Games Claimer development build")
        state["notified_dev_version"] = dev["version"]
    except Exception as e:
        logger.debug("Could not send the development build notification: %s", e)
