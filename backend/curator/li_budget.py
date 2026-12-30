"""How much LinkedIn each signed-in session (mock / main) may still be asked today.

Every LinkedIn caller (curator people search, employer-link lookup) goes through this:
a daily count per session and a cooldown after a 429, checkpoint or login wall, so a throttled
session is left alone and the next caller goes to the other one or waits. Keyed by the session's
cookie jar, so the owner, a member on 'inherit' and an install-level pass share one budget, and a
member with their own sessions has their own.

The day's count lives in the database (table li_usage) and is the only copy. `take()` reserves a
load with one atomic statement per counter (`INSERT ... ON CONFLICT DO UPDATE ... WHERE n < cap`),
so threads and processes cannot both pass a check-then-increment race.
It fails CLOSED: when the count cannot be read or the load cannot be recorded, the load is refused
and the error is logged, because a load that could not be recorded could be granted again after a
restart. The cooldown after a 429, checkpoint or login wall is in the database too (table
linkedin_cooldowns), so a release or a restart does not end it: LinkedIn still refuses the session.
Signing the session in again clears it (`clear`). It holds for every caller, manual runs included.
Callers draw on the daily total only; it is never exceeded.
"""
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from backend.scraper._shared import linkedin_rest
from backend.tz import local_today

logger = logging.getLogger("jobnavigator.curator.linkedin")

MOCK, MAIN = "mock", "main"
DEFAULT_CAP = {MOCK: 60, MAIN: 15}
DEFAULT_COOLDOWN_HOURS = 6

_OFF: set = set()    # (day, kind) of faceted query types LinkedIn ignored, this process
_COOL: dict = {}     # jar -> (until, reason) of a cooldown the database could not record


def _jar(which: str) -> str:
    from backend import refresh_linkedin_session as rls
    return rls.jar(which)


def _setting_int(key: str, default: int) -> int:
    from backend.analyzer.llm_client import _get_setting
    from backend.models.db import SessionLocal
    db = SessionLocal()
    try:
        try:
            return max(0, int(_get_setting(db, key, str(default))))
        except (TypeError, ValueError):
            return default
    finally:
        db.close()


def cap(which: str) -> int:
    return _setting_int(f"linkedin_{which}_daily_cap", DEFAULT_CAP[which])


_RESERVE_SQL = text(
    "INSERT INTO li_usage (jar, day, bucket, n) VALUES (:jar, :day, :bucket, 1) "
    "ON CONFLICT (jar, day, bucket) DO UPDATE SET n = li_usage.n + 1 WHERE li_usage.n < :cap")
_CLAIM_SQL = text(
    "INSERT INTO li_usage (jar, day, bucket, n) VALUES (:jar, :day, :bucket, 1) "
    "ON CONFLICT (jar, day, bucket) DO UPDATE SET n = li_usage.n + 1")


def _db_read(jar: str, day, bucket: str):
    from backend.models.db import LiUsage, SessionLocal
    db = SessionLocal()
    try:
        row = db.get(LiUsage, (jar, day, bucket))
        return row.n if row else 0
    finally:
        db.close()


def _reserve(jar: str, day, limits: list) -> bool:
    """Atomically take one load on every (bucket, cap) of `limits`, in one transaction. False (and
    nothing counted) when any is at its cap. Raises when the database cannot record it."""
    from backend.models.db import SessionLocal
    db = SessionLocal()
    try:
        for bucket, lim in limits:
            if lim <= 0:
                db.rollback()
                return False
            done = db.execute(_RESERVE_SQL, {"jar": jar, "day": day, "bucket": bucket, "cap": lim})
            if (done.rowcount or 0) < 1:
                db.rollback()
                return False
        db.commit()
        return True
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _claim(jar: str, day, bucket: str) -> int:
    """Atomically add one to a counter and return its new value (one transaction)."""
    from backend.models.db import SessionLocal
    db = SessionLocal()
    try:
        db.execute(_CLAIM_SQL, {"jar": jar, "day": day, "bucket": bucket})
        n = db.execute(text("SELECT n FROM li_usage WHERE jar = :jar AND day = :day AND bucket = :bucket"),
                       {"jar": jar, "day": day, "bucket": bucket}).scalar()
        db.commit()
        return int(n)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _count(which: str, bucket: str = "all"):
    """Loads counted today on this session's bucket; None when the database cannot be read (callers
    then treat the budget as spent)."""
    try:
        return _db_read(_jar(which), local_today(), bucket)
    except Exception as e:
        logger.error(f"LinkedIn usage cannot be read from the database ({e}); refusing LinkedIn loads (fail closed)")
        return None


def used(which: str) -> int:
    n = _count(which)
    return cap(which) if n is None else n          # unreadable: shown (and treated) as spent


def remaining(which: str) -> int:
    """Loads still takeable on `which` today: the daily total's leftover; 0 while cooling or when usage is unreadable."""
    if cooling_until(which) is not None:
        return 0
    total = _count(which)
    if total is None:
        return 0
    return max(0, cap(which) - total)


# A kind of faceted query LinkedIn ignored today (curator/linkedin_people.py): recorded in li_usage under the
# bucket "off:<kind>" so a restart does not forget it, and the day's rollover clears it.
def _off_bucket(kind: str) -> str:
    return f"off:{kind}"


def mark_unusable(kind: str) -> None:
    try:
        _claim(_jar(MAIN), local_today(), _off_bucket(kind))
    except Exception as e:
        logger.error(f"could not record that {kind!r} queries are unusable today ({e})")
    _OFF.add((local_today(), kind))


def unusable(kind: str) -> bool:
    if (local_today(), kind) in _OFF:
        return True
    try:
        return _db_read(_jar(MAIN), local_today(), _off_bucket(kind)) > 0
    except Exception:
        return True          # unreadable: do not spend on a query type that may be dropped


def _cool_key(jar: str) -> str:
    return f"session:{jar}"


def cooldown(which: str):
    """(until, reason) while this session is left alone, else None."""
    from backend.models.db import SessionLocal
    jar = _jar(which)
    kept = _COOL.get(jar)
    if kept and kept[0] <= datetime.now(timezone.utc):
        _COOL.pop(jar, None)
        kept = None
    try:
        db = SessionLocal()
        try:
            return linkedin_rest.get(db, _cool_key(jar)) or kept
        finally:
            db.close()
    except Exception as e:          # the usage count is unreadable then too, and refuses the load
        logger.error(f"LinkedIn cooldown cannot be read from the database ({e})")
        return kept


def cooling_until(which: str):
    entry = cooldown(which)
    return entry[0] if entry else None


def available(which: str) -> bool:
    """Whether a load could be taken now (not reserved: use take() for that)."""
    if cooling_until(which) is not None:
        return False
    total = _count(which)
    return total is not None and total < cap(which)


def take(which: str) -> bool:
    """Count one load on this session; False (nothing counted) when it is cooling, spent, or when the database cannot record it."""
    if cooling_until(which) is not None or _count(which) is None:       # unreadable usage: fail closed
        return False
    limits = [("all", cap(which))]
    try:
        return _reserve(_jar(which), local_today(), limits)
    except Exception as e:
        logger.error(f"LinkedIn load not recorded in the database ({e}); refusing it (fail closed)")
        return False


def cool(which: str, why: str = "rate-limited") -> None:
    hours = _setting_int("linkedin_cooldown_hours", DEFAULT_COOLDOWN_HOURS)
    jar = _jar(which)
    try:
        from backend.models.db import SessionLocal
        db = SessionLocal()
        try:
            linkedin_rest.put(db, _cool_key(jar), hours * 3600, why)
        finally:
            db.close()
    except Exception as e:
        logger.error(f"LinkedIn cooldown not recorded in the database ({e}); kept until the next restart")
        _COOL[jar] = (datetime.now(timezone.utc) + timedelta(hours=hours), why)
    logger.warning(f"LinkedIn {which} session {why}: left alone for {hours} h")


def clear(which: str) -> None:
    """The session was signed in again: LinkedIn may be asked."""
    jar = _jar(which)
    _COOL.pop(jar, None)
    try:
        from backend.models.db import SessionLocal
        db = SessionLocal()
        try:
            linkedin_rest.clear(db, _cool_key(jar))
        finally:
            db.close()
    except Exception as e:
        logger.error(f"LinkedIn cooldown of the {which} session not cleared ({e})")


def status() -> dict:
    """{mock|main: {used, cap, cooling_until}} for the current account's sessions."""
    out = {}
    for which in (MOCK, MAIN):
        until = cooling_until(which)
        out[which] = {"used": used(which), "cap": cap(which),
                      "cooling_until": until.isoformat() if until else None}
    return out


def reset_all() -> None:
    """Tests: forget every count and cooldown."""
    _COOL.clear()
    _OFF.clear()
    try:
        from backend.models.db import LinkedinCooldown, LiUsage, SessionLocal
        db = SessionLocal()
        try:
            db.query(LiUsage).delete()
            db.query(LinkedinCooldown).delete()
            db.commit()
        finally:
            db.close()
    except Exception:
        pass


def forget_process_state() -> None:
    """Tests: what an app restart loses (memory only); the day's count and the cooldowns in the database stay."""
    _COOL.clear()
    _OFF.clear()
