"""Weekly YARA Forge refresh (ADR 0036 §2), in a daemon thread of the API
process: only the API container carries the YARA-X engine that compile-checks a
new rule set, so the native scheduler cannot do it. Checks hourly whether a
refresh is due (7 days since the last check); a failure is stored on the
settings row and shown on the rules page, the previous set stays active."""

from __future__ import annotations

import logging
import threading
import time
from datetime import UTC, datetime

from resurgam_api.config import get_settings
from resurgam_api.db import get_session_factory
from resurgam_api.yara.engine import engine_path
from resurgam_api.yara.rules import RulesError, apply_forge, forge_update_due
from resurgam_api.yara.rules import get_settings as get_yara_settings

logger = logging.getLogger("resurgam_api.yara")

CHECK_INTERVAL_SECONDS = 3600
_started = False


def refresh_if_due(session_factory, engine: str, *, now: datetime | None = None) -> bool:
    """One check; True if a new rule set was stored."""
    now = now or datetime.now(UTC)
    with session_factory() as db:
        settings = get_yara_settings(db, for_update=True)
        if not forge_update_due(settings, now):
            db.rollback()
            return False
        try:
            ruleset = apply_forge(db, engine, settings, user_id=None, user_label=None, now=now)
        except RulesError as exc:
            # apply_forge stored the error on the settings row; keep it.
            logger.warning("yara: weekly YARA Forge refresh failed: %s", exc.message)
            db.commit()
            return False
        db.commit()
        if ruleset is not None:
            logger.info("yara: YARA Forge refreshed (release %s)", settings.forge_release)
        return ruleset is not None


def _loop() -> None:
    settings = get_settings()
    session_factory = get_session_factory()
    while True:
        try:
            refresh_if_due(session_factory, settings.yara_engine_path)
        except Exception:  # the thread must survive a database outage
            logger.exception("yara: YARA Forge refresh check failed")
        time.sleep(CHECK_INTERVAL_SECONDS)


def start() -> None:
    global _started
    settings = get_settings()
    if _started or not settings.yara_forge_auto_update_thread or engine_path(settings.yara_engine_path) is None:
        return
    _started = True
    threading.Thread(target=_loop, name="resurgam-yara-forge-refresh", daemon=True).start()
