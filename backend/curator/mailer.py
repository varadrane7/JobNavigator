"""Send an email ask's draft over SMTP (iCloud by default), only when Varad says so.

An agent raises a send_email ask with a ready `draft` (to, cc, subject, plain-text body, attachments as résumé
ids; curator/actions.clean_draft). Varad sends it from Today (Send, then a confirm with the recipient) or from
Telegram (Send, then "Send to <email>? Yes"). Nothing here runs on its own: `send_ask` is the only way out,
called by POST /api/actions/{id}/send and the Telegram Yes button.

Config (env): SMTP_HOST (smtp.mail.me.com), SMTP_PORT (587, STARTTLS), SMTP_USER, SMTP_PASSWORD (an Apple
app-specific password), SMTP_FROM (default SMTP_USER). Off while SMTP_PASSWORD or SMTP_USER is unset.
A copy of each sent message is appended to the account's Sent folder over IMAP (IMAP_HOST, default
imap.mail.me.com:993 SSL, IMAP_PORT; the same user and password; SENT_FOLDER, default "Sent Messages"). A
failed copy never fails the send: it is logged and named in the result (`sent_copy`).
"""
import asyncio
import imaplib
import logging
import os
import re
import smtplib
import ssl
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from backend.models.db import ActionItem, Application, Contact, Job, Resume

logger = logging.getLogger("jobnavigator.curator.mailer")

OFF_MESSAGE = ("Email sending is off: set SMTP_USER and SMTP_PASSWORD (an Apple app-specific password) in .env "
               "and restart the backend.")


class MailOff(RuntimeError):
    """SMTP is not configured."""


class MailError(RuntimeError):
    """The draft could not be sent; the ask stays open. Text is for the user."""


def settings() -> dict:
    user = (os.environ.get("SMTP_USER") or "").strip()
    return {"host": (os.environ.get("SMTP_HOST") or "smtp.mail.me.com").strip(),
            "port": int((os.environ.get("SMTP_PORT") or "587").strip() or 587),
            "user": user, "password": os.environ.get("SMTP_PASSWORD") or "",
            "from": (os.environ.get("SMTP_FROM") or "").strip() or user}


def configured() -> bool:
    s = settings()
    return bool(s["user"] and s["password"])


def sendable(item: ActionItem) -> None:
    """Raise MailError unless `item` is an open send_email ask with a draft."""
    if item.kind != "send_email" or not item.draft:
        raise MailError("This ask has no email draft to send.")
    if item.status == "done":
        raise MailError("This ask is already done.")
    if not (item.draft.get("to") or []):
        raise MailError("This draft has no recipient yet: add the To address on Today, then send.")
    text = (item.draft.get("subject") or "") + (item.draft.get("body") or "")
    if "[FILL:" in text:
        raise MailError("This draft still has a [FILL: ...] part: edit it on Today, then send.")
    left = sorted({m for m in PLACEHOLDER_RE.findall(text) if m not in FILLABLE})
    if left:
        raise MailError(f"This draft still has a {{{left[0]}}} placeholder: edit it on Today, then send.")


# {name} parts an agent may leave in a draft for the app to fill at send time (fill_placeholders)
PLACEHOLDER_RE = re.compile(r"\{([a-z_]+)\}")
FILLABLE = {"resume_link"}


def fill_placeholders(db, item: ActionItem) -> dict:
    """The ask's draft with {resume_link} replaced by the public link of the résumé its job should get
    (public_links.for_job: the tailored copy, else the lane's base), made once and reused. Saved back on the
    ask so Today and the log show what went out. Raises MailError when a link is asked for but the ask has no
    job. Any other {name} left is refused by `sendable`."""
    draft = dict(item.draft or {})
    if not any("{resume_link}" in (draft.get(k) or "") for k in ("subject", "body")):
        return draft
    job = db.query(Job).filter(Job.id == item.job_id).first() if item.job_id else None
    if job is None:
        raise MailError("This draft asks for {resume_link} but the ask has no job: paste the résumé link on "
                        "Today, then send.")
    from backend import public_links
    try:
        link, _ = public_links.for_job(db, job, purpose=job.company or None)
    except public_links.LinkError as e:
        raise MailError(f"Could not make the résumé link: {e}")
    url = public_links.url_of(db, link)
    for k in ("subject", "body"):
        if draft.get(k):
            draft[k] = draft[k].replace("{resume_link}", url)
    item.draft = draft
    return draft


async def _attachment(db, resume_id: str) -> tuple[str, bytes]:
    """(file name, PDF bytes) through the résumé PDF export, named as a download is
    (VaradRane_Resume_<Company>.pdf for a tailored copy)."""
    from fastapi import HTTPException
    from backend.api import routes_resumes as rr
    resume = db.query(Resume).filter(Resume.id == resume_id).first()
    if resume is None:
        raise MailError(f"The attached résumé {resume_id} is gone.")
    try:
        resp = await rr.export_pdf(str(resume.id), None, None, db)
    except HTTPException as e:
        raise MailError(f"Could not render {resume.name} as PDF: {e.detail}")
    return rr._resume_download_name(db, resume) + ".pdf", bytes(resp.body)


def build_message(cfg: dict, draft: dict, files: list) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = cfg["from"]
    msg["To"] = ", ".join(draft["to"])
    if draft.get("cc"):
        msg["Cc"] = ", ".join(draft["cc"])
    msg["Subject"] = draft["subject"]
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=(cfg["from"].split("@")[-1] or None))
    msg.set_content(draft["body"])
    for name, data in files:
        msg.add_attachment(data, maintype="application", subtype="pdf", filename=name)
    return msg


def _smtp_send(cfg: dict, msg: EmailMessage) -> None:
    with smtplib.SMTP(cfg["host"], cfg["port"], timeout=30) as s:
        s.starttls(context=ssl.create_default_context())
        s.login(cfg["user"], cfg["password"])
        s.send_message(msg)


def imap_settings() -> dict:
    s = settings()
    return {"host": (os.environ.get("IMAP_HOST") or "imap.mail.me.com").strip(),
            "port": int((os.environ.get("IMAP_PORT") or "993").strip() or 993),
            "user": s["user"], "password": s["password"],
            "folder": (os.environ.get("SENT_FOLDER") or "Sent Messages").strip() or "Sent Messages"}


def _imap_folder(name: str) -> str:
    """An IMAP mailbox name as a quoted string (iCloud's "Sent Messages" has a space)."""
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _imap_append(cfg: dict, msg: EmailMessage) -> None:
    """Append the sent message to the Sent folder, marked read. Raises on any IMAP failure."""
    with imaplib.IMAP4_SSL(cfg["host"], cfg["port"], ssl_context=ssl.create_default_context(), timeout=30) as m:
        m.login(cfg["user"], cfg["password"])
        typ, data = m.append(_imap_folder(cfg["folder"]), "(\\Seen)", time.time(),
                             msg.as_bytes())
        if typ != "OK":
            raise imaplib.IMAP4.error(f"APPEND {typ}: {data!r}"[:200])


async def save_sent_copy(msg: EmailMessage) -> dict:
    """{"saved": True, "folder": ...} or {"saved": False, "error": ...}. Never raises."""
    cfg = imap_settings()
    try:
        await asyncio.to_thread(_imap_append, cfg, msg)
        return {"saved": True, "folder": cfg["folder"]}
    except Exception as e:      # the email went out; a missing Sent copy is only a warning
        logger.warning(f"sent copy to IMAP {cfg['folder']!r} failed: {type(e).__name__}: {e}")
        return {"saved": False, "folder": cfg["folder"], "error": f"{type(e).__name__}: {e}"[:200]}


def _log(db, item: ActionItem, draft: dict, files: list) -> str:
    now = datetime.now(timezone.utc)
    to = ", ".join(draft["to"])
    line = f"{now.date().isoformat()} emailed {to}: {draft['subject']}" + (
        f" (attached {', '.join(n for n, _ in files)})" if files else "")
    app = None
    if item.application_id:
        app = db.query(Application).filter(Application.id == item.application_id).first()
    elif item.job_id:
        app = db.query(Application).filter(Application.job_id == item.job_id).first()
    if app is not None:
        app.notes = (app.notes + "\n" if app.notes else "") + line
    if item.lead_id:
        lead = db.query(Contact).filter(Contact.id == item.lead_id).first()
        if lead is not None:
            lead.last_sent_text = draft["body"]
            lead.last_action_at = now
    return line


async def send_ask(db, item: ActionItem, to=None) -> dict:
    """Send the ask's draft, then mark the ask done with what was sent and log it on the application / lead.
    `to` (addresses) fills or replaces the draft's recipients first (a draft raised without one, like an
    interview thank-you whose interviewer's email was not known). Raises MailOff when SMTP is not configured
    and MailError when nothing was sent (the ask stays open). Commits."""
    from backend.curator import actions
    if not configured():
        raise MailOff(OFF_MESSAGE)
    if to and item.kind == "send_email" and item.draft and item.status != "done":
        try:
            addresses = actions._addresses(to, "to", required=True)
        except actions.ActionError as e:
            raise MailError(str(e))
        item.draft = {**item.draft, "to": addresses}
    if item.kind == "send_email" and item.draft and item.status != "done":
        fill_placeholders(db, item)
    sendable(item)
    draft = dict(item.draft)
    files = [await _attachment(db, rid) for rid in draft.get("attachments") or []]
    cfg = settings()
    msg = build_message(cfg, draft, files)
    from backend import public_links
    public_links.note_sent(draft.get("body"))     # a mail scanner opening a résumé link is not the recruiter
    try:
        await asyncio.to_thread(_smtp_send, cfg, msg)
    except (smtplib.SMTPException, OSError) as e:
        logger.warning(f"send of ask {item.id} failed: {type(e).__name__}")
        raise MailError(f"The email was not sent: {type(e).__name__}: {e}"[:300])
    copy = await save_sent_copy(msg)
    line = _log(db, item, draft, files)
    note = "Sent: " + line + ("" if copy["saved"] else f" (no copy in {copy['folder']}: {copy['error']})")
    actions.resolve(db, item, "done", note=note[:actions.MAX_TEXT])
    db.commit()
    return {"sent": True, "to": draft["to"], "cc": draft.get("cc") or [], "subject": draft["subject"],
            "attachments": [n for n, _ in files], "sent_copy": copy}
