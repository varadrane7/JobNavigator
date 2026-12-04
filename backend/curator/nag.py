"""The evening scorecard on Telegram (it replaced the nag's daytime jabs; the plumbing is the same:
`nag_cron` schedules it, Settings' "Nag me now" and POST /nag/send send it now).

The numbers and the wording are in curator/plan.py (`scorecard`): applied today against
`nag_apply_target`, connection requests against `nag_request_target` (every request recorded today,
the ones Muse logged through the connector included), messages, replies, open asks and overdue follow-ups.
"""
import logging

from backend.models.db import SessionLocal

logger = logging.getLogger("jobnavigator.nag")


async def send_nag(hour: int | None = None) -> str | None:
    """Send the scorecard for the current account; returns the text, or None when Telegram is off.
    `hour` is accepted for older callers and ignored."""
    from backend.curator import plan
    from backend.notifier import telegram as tg
    if not tg.feature_on("telegram_nag"):
        return None
    chat_id, token = tg.resolve_target()
    if not chat_id:
        return None
    db = SessionLocal()
    try:
        text = plan.scorecard(db)
    finally:
        db.close()
    await tg._send_message(chat_id, text, **tg._bot(token))
    return text
