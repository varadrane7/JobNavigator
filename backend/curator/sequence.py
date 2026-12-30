"""The outreach sequence Muse works through, one stage at a time, and the per-company people plan.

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

Hiring-post lane, comment-then-DM (hiring-manager play): comment on the post with a
short pitch, then DM exactly 24 hours later (about 150 words: 2-3 quantified achievements, one specific reason,
résumé and portfolio links, a 15-minute ask). A commented lead keeps status new with message_stage "commented"
and last_action_at the time of the comment; it leaves the invite plan and comes back in muse_queue's follow_ups_due once
24 hours have passed. Setting `hiring_post_comment_dm` (default on) turns the play off.

Who to look for per company: alumni of the owner's schools, people who worked
at the owner's past employers, an engineer on the team, the recruiter, and a hiring manager only when they posted
about the role. The schools and employers come from the stored profile (curator/audience.affiliations).
"""
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from backend.models.db import Contact

COMMENTED = "commented"
REFERRAL_ASKED = "referral_asked"
DM_AFTER = timedelta(hours=24)
REFERRAL_WINDOW_DAYS = 21     # a reply older than this is not offered for a referral ask (it was handled by hand)
NOTE_TARGET_CHARS = 200

STAGES = {
    "hook": ("Stage 1, hook: send the connection request with a note of at most 200 characters (LinkedIn takes 300, "
             "aim for 200). Open on something true about them (the shared school or employer, a line of their "
             "headline, their post or team), say who the user is in a short clause, and make one small ask: a little "
             "advice or a 15-minute chat about their path or team. No referral, no job request, no résumé, no list of "
             "achievements. Then update_lead status requested with the note as linkedin_note. "
             "The author of a hiring post is different: name the role, give the one fact that fits it best and say "
             "the user would like to be considered (300 characters at most)."),
    "proof": ("Stage 2, proof: they accepted. Send one message: thanks in a few words, then 2-3 of the lead's "
              "proof_points (get_lead; exact wording, numbers as written), the ones closest to their team or the "
              "role, then the 15-minute ask again. Still no referral. Then update_lead status messaged with "
              "message_draft set to the text sent."),
    "referral": ("Stage 3, referral: they answered. Name the opening and paste its job link (get_lead job.url), one "
                 "line of fit from proof_points, then ask whether they would be comfortable referring the user or "
                 "pointing them to the hiring manager, and offer to send the résumé (raise ask_varad send_resume when "
                 "they say yes; never send files). Then update_lead referral_asked=true, and status referral once "
                 "they refer."),
    "comment_dm": ("Hiring-post play, step 2: send the DM exactly 24 hours after the comment (dm_due_at). About 150 "
                   "words: refer to the comment and the post, one specific reason for this role, 2-3 quantified "
                   "achievements (proof_points), résumé link (resume_link with the job, or a base résumé) and "
                   "portfolio link, and a 15-minute ask. Use dm_draft (get_lead) and fill its [FILL] parts. If they are not a "
                   "connection, send it as InMail; with no InMail credit, send a connection request whose note "
                   "points to the comment and send the DM on acceptance. Then update_lead status messaged (or "
                   "requested) with message_draft set to the text sent."),
}
WAITING = {"requested": "1 hook sent, not accepted yet", "messaged": "2 proof sent, no reply yet",
           REFERRAL_ASKED: "3 referral asked, no answer yet"}

COMMENT_PLAY_TEXT = (
    "Comment-then-DM on hiring posts (the course's hiring-manager play). For each lead in new_leads with post: open the post "
    "and comment a short pitch (1-2 sentences: who the user is and one quantified achievement from proof_points that "
    "fits the post; no flattery, no visa talk). Then update_lead commented=true with comment_text (the comment as "
    "posted) and, if you like, message_draft (the DM you will send). Do not send a connection request at the same "
    "time. A commented lead comes back in follow_ups_due 24 hours later: send the DM (see sequence.comment_dm).")


def stage_of(c: Contact, now: Optional[datetime] = None) -> Optional[dict]:
    """Where the lead is in the sequence: {"stage": hook|proof|referral|comment_dm, "due": bool, "label"}, or None
    when nothing is left to send (referral given, skipped, snoozed). Pure."""
    s, ms = c.status, c.message_stage
    if s in ("skip", "snoozed", "referral"):
        return None
    if s == "new" and ms == COMMENTED:
        due_at = dm_due_at(c)
        due = due_at is not None and (now or datetime.now(timezone.utc)) >= due_at
        return {"stage": "comment_dm", "due": due,
                "label": "commented; DM due now" if due else
                f"commented; DM due {due_at.isoformat(timespec='minutes') if due_at else 'in 24 hours'}"}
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


def _aware(dt):
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def dm_due_at(c: Contact) -> Optional[datetime]:
    """When the DM after a comment is due: 24 hours after the comment was recorded."""
    t = _aware(c.last_action_at)
    return t + DM_AFTER if t is not None else None


def comment_play_on(db) -> bool:
    from backend.accounts.settings import get_setting
    raw = get_setting(db, "hiring_post_comment_dm")
    return str(raw if raw is not None else "true").strip().lower() not in ("false", "0", "no", "off")


def is_post_lead(c: Contact) -> bool:
    return c.lead_kind == "hiring_post" or bool(c.from_post)


def mark_commented(c: Contact, comment_text: Optional[str] = None, now: Optional[datetime] = None) -> None:
    """Muse commented on the lead's hiring post: the DM comes due 24 hours from now. Only before any other contact."""
    from backend.tz import local_today
    if c.status != "new":
        raise ValueError(f"comment-then-DM is for a lead not contacted yet; this one is {c.status}")
    now = now or datetime.now(timezone.utc)
    c.message_stage = COMMENTED
    c.last_action_at = now
    c.next_action_at = local_today() + timedelta(days=1)
    if comment_text:
        c.last_sent_text = comment_text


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


def dm_draft(c: Contact, persona, job=None, points: Optional[list] = None) -> str:
    """The comment-then-DM message as a skeleton: the parts that need judgement are [FILL: ...]. About 150 words
    once filled. Only stored facts: the bank's wordings, the profile's portfolio link."""
    first = (c.name or "").split()[0] if c.name else "there"
    about = f"your post about the {job.title} role" if getattr(job, "title", None) else "your hiring post"
    pts = points if points is not None else proof_points(persona, job)
    contact = persona.contact if persona is not None and isinstance(persona.contact, dict) else {}
    portfolio = contact.get("portfolio") or contact.get("github") or "[FILL: portfolio link]"
    sender_first = contact.get("first_name") or ""
    lines = [f"Hi {first},", "",
             f"I commented on {about} yesterday and wanted to follow up here. "
             "[FILL: one specific reason this role or team fits, from the post]", ""]
    if pts:
        lines.append("A few things I have done that fit:")
        lines += [f"- {p}" for p in pts]
        lines.append("")
    lines += [f"Résumé: [FILL: resume_link] | Portfolio: {portfolio}", "",
              "Would you have 15 minutes this week to talk about the role?", ""]
    if sender_first:
        lines.append(sender_first)
    return "\n".join(lines).strip()


# ── who to look for at a company ─────────────────────────────────────────────

def _li_id(kind: str, name: str, db) -> Optional[str]:
    from backend.curator import entity_ids as ei
    found = ei.lookup(kind, name, db)
    if found:
        return found
    key = ei._key(name)
    if kind == ei.SCHOOL:
        return ei.VERIFIED[ei.SCHOOL].get(key)
    return ei.VERIFIED[ei.COMPANY].get(key) or ei.VERIFIED_PAST_EMPLOYERS.get(key)


def people_plan(db, company: str, job_title: str = "", team: Optional[str] = None, aff=None) -> list:
    """The searches for one company, in priority order, each with a ready LinkedIn URL: alumni of the owner's
    schools, people from the owner's past employers, an engineer on the team, the recruiter, and the hiring manager
    only when they posted about the role. Facet URLs use LinkedIn's numeric ids when known (li_entity_ids or the
    hand-verified ones); without the company's id the company name goes in as keywords. Loads nothing."""
    from backend.curator import audience as aud
    from backend.curator import entity_ids as ei
    from backend.curator.linkedin_people import people_url, posts_url
    aff = aff if aff is not None else aud.load_affiliations(db)
    cid = _li_id(ei.COMPANY, company, db) if company else None
    kw = "" if cid else (company or "")
    out = []
    schools = [(s, _li_id(ei.SCHOOL, s, db)) for s in aff.schools]
    school_ids = [i for _s, i in schools if i]
    if aff.schools:
        out.append({"audience": "alum", "max": 2, "who": "alumni of " + " or ".join(aff.schools),
                    "url": people_url(kw if school_ids else f"{company} {aff.schools[0]}".strip(),
                                      current_company=cid, schools=school_ids, network=["F", "S"])})
    past = [(e, _li_id(ei.COMPANY, e, db)) for e in aff.employers]
    # employers LinkedIn has an id for (Kotak Securities, hand-verified); by keyword only when none has one
    for emp, pid in [x for x in past if x[1]] or past[:1]:
        out.append({"audience": "ex_colleague", "max": 1, "who": f"people who worked at {emp}",
                    "url": people_url(kw if pid else f"{company} {emp}".strip(), current_company=cid,
                                      past_company=[pid] if pid else None)})
    eng_kw = " ".join(x for x in (kw, team or "") if x)
    out.append({"audience": "engineer", "max": 1,
                "who": "a software engineer on the team" + (f" ({team})" if team else ""),
                "url": people_url(eng_kw, current_company=cid, title="software engineer")})
    out.append({"audience": "recruiter", "max": 1, "who": "the recruiter for the role (skip agency recruiters)",
                "url": people_url(kw, current_company=cid, title="recruiter")})
    out.append({"audience": "hiring_manager", "max": 1, "who": "the hiring manager, only if they posted about the role",
                "url": posts_url(" ".join(x for x in ("hiring", "" if cid else company, job_title) if x),
                                 author_company=cid)})
    return out
