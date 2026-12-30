"""Who LinkedIn refused, and until when that one is left alone (table linkedin_cooldowns).

One row per asker: "guest:server" is this server's signed-out keyword search (worker_queue.py),
"session:<cookie jar>" is a signed-in session (curator/li_budget.py). Kept in the database, so a
release or a restart does not send the next request early. A scrape worker keeps its own cooldown
on its row (scrape_workers), by the same `refusal` rule."""
from datetime import datetime, timedelta, timezone

COOLDOWN_FIRST = 30 * 60    # after a refusal (403, 999, a sign-in page): 30 min, doubling to 6 h
COOLDOWN_MAX = 6 * 3600
LIMITED_FIRST = 15 * 60     # after a search that got only 429s: 15 min, doubling to 1 h
LIMITED_MAX = 3600
# How the text of a search starts when LinkedIn was not asked at all (orchestrator.py reads it).
SKIPPED = "skipped: LinkedIn "


def refusal(strikes, limited: bool, got: int) -> tuple:
    """(strikes, seconds to rest) after a search that LinkedIn cut short, with `got` pages or rows
    read before that. A 429 (`limited`) comes at random, on about two requests in three, so it is no
    block: it counts only when every try of the first page got one, and rests for an hour at most."""
    if limited and got:
        return 0, 0
    strikes = 1 if got else (strikes or 0) + 1
    first, most = (LIMITED_FIRST, LIMITED_MAX) if limited else (COOLDOWN_FIRST, COOLDOWN_MAX)
    return strikes, min(most, first * 2 ** min(strikes - 1, 10))


def utc(ts):
    return ts.replace(tzinfo=timezone.utc) if ts is not None and ts.tzinfo is None else ts   # SQLite


def get(db, key: str):
    """(until, reason) while `key` rests, else None."""
    from backend.models.db import LinkedinCooldown
    row = db.get(LinkedinCooldown, key)
    until = utc(row.until) if row else None
    return (until, row.reason or "") if until and until > datetime.now(timezone.utc) else None


def put(db, key: str, seconds: float, reason: str = "", strikes: int = 0) -> datetime:
    from backend.models.db import LinkedinCooldown
    until = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    db.merge(LinkedinCooldown(key=key, until=until, reason=reason[:200], strikes=strikes))
    db.commit()
    return until


def clear(db, key: str) -> None:
    from backend.models.db import LinkedinCooldown
    db.query(LinkedinCooldown).filter(LinkedinCooldown.key == key).delete(synchronize_session=False)
    db.commit()


def clock(ts: datetime) -> str:
    """"14:30" in the app's time zone, with the date when that is not today."""
    from backend.tz import APP_TZ, local_today
    local = ts.astimezone(APP_TZ)
    return f"{local:%H:%M}" if local.date() == local_today() else f"{local:%b %-d, %H:%M}"
