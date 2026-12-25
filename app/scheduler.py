from __future__ import annotations

import json
import logging
import time

from . import settings
from .resolver import RefreshError, atomic_write, refresh, utc_now, watchdog


logging.basicConfig(
    level=getattr(logging, __import__("os").environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(message)s",
)
LOG = logging.getLogger("lumina.scheduler")


def run_once() -> None:
    previous = {}
    try:
        previous = json.loads(settings.STATUS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pass
    refreshing = {
        **previous,
        "ok": bool(previous.get("ok")),
        "state": "refreshing",
        "refreshing": True,
        "refreshStartedAt": utc_now(),
    }
    atomic_write(settings.STATUS_PATH, json.dumps(refreshing, ensure_ascii=False, indent=2) + "\n")
    try:
        status = refresh()
        status["state"] = "ready"
        status["refreshing"] = False
        # A successful full scan supersedes the last watchdog verdict.
        atomic_write(settings.STATUS_PATH, json.dumps(status, ensure_ascii=False, indent=2) + "\n")
        LOG.info("refresh complete: %s", json.dumps(status, ensure_ascii=False))
    except Exception as exc:  # scheduler must preserve the last good playlist
        LOG.exception("refresh failed")
        status = {
            "ok": False,
            "updatedAt": utc_now(),
            "error": str(exc)[:500],
            "keptPreviousPlaylist": settings.PLAYLIST_PATH.exists(),
            "state": "error",
            "refreshing": False,
            "channels": previous.get("channels", {}),
            "published": previous.get("published", 0),
            "requested": previous.get("requested", 0),
        }
        for key in ("watchdog", "sources", "backupSources"):
            if key in previous:
                status[key] = previous[key]
        if isinstance(exc, RefreshError):
            status["sources"] = exc.sources
        atomic_write(settings.STATUS_PATH, json.dumps(status, ensure_ascii=False, indent=2) + "\n")


def run_watchdog() -> dict:
    """Quick check of the published streams; never raises."""
    try:
        report = watchdog()
    except Exception:  # the next full scan still runs on schedule
        LOG.exception("watchdog failed")
        return {}
    if report.get("switched"):
        LOG.info("watchdog switched to backup sources: %s", ", ".join(report["switched"]))
    if report.get("down"):
        LOG.warning("watchdog: no working source for %s", ", ".join(report["down"]))
    return report


def wait_for_next_refresh(last_full: float, deadline: float) -> None:
    """Sleep until the next full scan, running the watchdog in between.

    Returns early when the Web UI requests a refresh, or when the watchdog
    finds channels with no working source left (rate limited).
    """
    interval = settings.WATCHDOG_INTERVAL
    next_watch = time.monotonic() + interval if interval else float("inf")
    while time.monotonic() < deadline:
        if settings.REFRESH_REQUEST_PATH.exists():
            try:
                settings.REFRESH_REQUEST_PATH.unlink()
            except OSError:
                pass
            return
        if time.monotonic() >= next_watch:
            report = run_watchdog()
            next_watch = time.monotonic() + interval
            if report.get("down") and time.monotonic() - last_full >= settings.WATCHDOG_REFRESH_COOLDOWN:
                LOG.info("starting an early full scan to replace dead channels")
                return
        time.sleep(min(2, max(0.1, min(deadline, next_watch) - time.monotonic())))


def main() -> None:
    time.sleep(settings.STARTUP_DELAY)
    while True:
        started = time.monotonic()
        run_once()
        elapsed = time.monotonic() - started
        deadline = time.monotonic() + max(60, settings.REFRESH_INTERVAL - elapsed)
        wait_for_next_refresh(started, deadline)


if __name__ == "__main__":
    main()
