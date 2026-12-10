"""The outreach sequence Muse works through, one stage at a time.

Evidence: hiring managers and founders almost never replied to a first message that led with the sender's work and
asked for a lot; recruiters did better. The shape that works: hook on the recipient, ask for little, proof and the
referral ask in later messages.
So every lead is at one of three stages:

  1 hook      the connection note (or a first email): a hook on the person (shared school or employer, their
              headline, their post), who the sender is in a clause, one small ask (advice, a 15-minute chat).
              No referral, no résumé, no list of achievements. Target 200 characters (Premium's hard limit is 300).
  2 proof     after they accept: thanks in a word, 2-3 quantified achievements from the point bank that fit their
              team or the role, the 15-minute ask again. Still no referral.
  3 referral  once they have answered: the opening with its job link, one line of fit, "would you be comfortable
              referring me or pointing me to the hiring manager?", the résumé offered (Varad sends it).
"""
import re
from datetime import datetime
from typing import Optional

from backend.models.db import Contact

REFERRAL_ASKED = "referral_asked"
REFERRAL_WINDOW_DAYS = 21     # a reply older than this is not offered for a referral ask (it was handled by hand)
NOTE_TARGET_CHARS = 200

STAGES = {
    "hook": ("Stage 1, hook: send the connection request with a note of at most 200 characters (LinkedIn takes 300, "
             "aim for 200). Open on something true about them (the shared school or employer, a line of their "
             "headline, their post or team), say who Varad is in a short clause, and make one small ask: a little "
             "advice or a 15-minute chat about their path or team. No referral, no job request, no résumé, no list of "
             "achievements. Then update_lead status requested with the note as linkedin_note."),
    "proof": ("Stage 2, proof: they accepted. Send one message: thanks in a few words, then 2-3 of the lead's "
              "proof_points (get_lead; exact wording, numbers as written), the ones closest to their team or the "
              "role, then the 15-minute ask again. Still no referral. Then update_lead status messaged with "
              "message_draft set to the text sent."),
    "referral": ("Stage 3, referral: they answered. Name the opening and paste its job link (get_lead job.url), one "
                 "line of fit from proof_points, then ask whether they would be comfortable referring Varad or "
                 "pointing him to the hiring manager, and offer to send the résumé (raise ask_varad send_resume when "
                 "they say yes; never send files). Then update_lead referral_asked=true, and status referral once "
                 "they refer."),
}
WAITING = {"requested": "1 hook sent, not accepted yet", "messaged": "2 proof sent, no reply yet",
           REFERRAL_ASKED: "3 referral asked, no answer yet"}


def stage_of(c: Contact, now: Optional[datetime] = None) -> Optional[dict]:
    """Where the lead is in the sequence: {"stage": hook|proof|referral, "due": bool, "label"}, or None
    when nothing is left to send (referral given, skipped, snoozed). Pure."""
    s, ms = c.status, c.message_stage
    if s in ("skip", "snoozed", "referral"):
        return None
    if s == "new":
        return {"stage": "hook", "due": True, "label": "1 hook: send the connection request"}
    if s == "requested":
        return {"stage": "hook", "due": False, "label": WAITING["requested"]}
    if s == "connected":
        return {"stage": "proof", "due": True, "label": "2 proof: accepted, send the proof message"}
    if s == "messaged":
        return {"stage": "proof", "due": False, "label": WAITING["messaged"]}
    if s == "replied":
        if ms == REFERRAL_ASKED:
            return {"stage": "referral", "due": False, "label": WAITING[REFERRAL_ASKED]}
        return {"stage": "referral", "due": True, "label": "3 referral: they answered, ask for the referral"}
    return None


# ── proof points (the point bank) ────────────────────────────────────────────

_DIGIT = re.compile(r"\d")


def proof_points(persona, job=None, n: int = 3) -> list:
    """Up to `n` quantified achievements from the persona's point bank (approved wordings that carry a number),
    the ones naming most of the job's skills first, then bank order; at most two from one role or project.
    Never edits a wording. [] when there is no bank."""
    from backend.analyzer import pick_tailor as pt
    bank = getattr(persona, "resume_bank", None) if persona is not None else None
    if not isinstance(bank, dict) or not bank.get("points"):
        return []
    jd = (getattr(job, "description", None) or "") if job is not None else ""
    jd_names = set(pt.core_skills(jd, bank, limit=999)) if jd else set()
    ranked = []
    for order, p in enumerate(bank.get("points") or []):
        if not isinstance(p, dict):
            continue
        ws = [w for w in p.get("wordings") or [] if isinstance(w, dict) and _DIGIT.search(w.get("text") or "")]
        if not ws:
            continue
        w = max(ws, key=lambda x: (pt.jd_hits(x["text"], bank, jd_names, x.get("keywords") or ()), -len(x["text"])))
        hits = pt.jd_hits(w["text"], bank, jd_names, w.get("keywords") or ())
        ranked.append((-hits, order, p.get("entry") or "", w["text"]))
    ranked.sort(key=lambda t: t[:2])
    out, per = [], {}
    for _h, _o, entry, text in ranked:
        if per.get(entry, 0) >= 2:
            continue
        per[entry] = per.get(entry, 0) + 1
        out.append(text)
        if len(out) >= n:
            break
    return out
