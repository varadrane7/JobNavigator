"""Work email candidates for one person, from the account's own data only (no paid finder, no SMTP check).

Used by the connector tool `email_candidates` (connector/tools.py) so an outreach agent can still reach someone
when no address is published. Steps:

1. The company's email domain: the one given, else the commonest work domain among emails already stored for that
   company (leads, hiring posts), else the stored company format (company_intel), else the company's own career or
   job links (never an applicant-system or job-board host).
2. The company's address pattern (first.last, flast, ...): learned by matching the stored emails at that domain
   against the stored names of their owners.
3. Candidates: learned patterns first (most examples first), then common defaults.
4. Whether the domain takes mail at all (MX records), with dnspython when installed, else DNS over HTTPS.
"""
import re
import unicodedata
from collections import Counter
from urllib.parse import urlparse

# Local-part builders, keyed by pattern name. f/l = first/last name; fi/li = their initials.
PATTERNS = {
    "first.last": lambda f, l: f"{f}.{l}",
    "flast": lambda f, l: f"{f[0]}{l}",
    "first": lambda f, l: f,
    "firstl": lambda f, l: f"{f}{l[0]}",
    "first_last": lambda f, l: f"{f}_{l}",
    "first-last": lambda f, l: f"{f}-{l}",
    "firstlast": lambda f, l: f"{f}{l}",
    "f.last": lambda f, l: f"{f[0]}.{l}",
    "f_last": lambda f, l: f"{f[0]}_{l}",
    "first.l": lambda f, l: f"{f}.{l[0]}",
    "last.first": lambda f, l: f"{l}.{f}",
    "last_first": lambda f, l: f"{l}_{f}",
    "lastfirst": lambda f, l: f"{l}{f}",
    "lastf": lambda f, l: f"{l}{f[0]}",
    "last": lambda f, l: l,
    "fl": lambda f, l: f"{f[0]}{l[0]}",
}
NEEDS_LAST = {p for p in PATTERNS if p != "first"}
DEFAULTS = ("first.last", "first", "flast", "firstlast", "first_last", "last")

FREE_MAIL = {"gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "outlook.com", "hotmail.com", "live.com",
             "msn.com", "icloud.com", "me.com", "mac.com", "aol.com", "protonmail.com", "proton.me", "gmx.com",
             "gmx.net", "mail.com", "zoho.com", "yandex.com", "fastmail.com", "hey.com", "pm.me", "qq.com",
             "163.com", "rediffmail.com"}
# Hosts that are applicant systems, job boards or social sites: their domain is never the employer's mail domain.
FOREIGN_HOSTS = ("greenhouse.io", "lever.co", "ashbyhq.com", "myworkdayjobs.com", "workday.com", "oraclecloud.com",
                 "smartrecruiters.com", "linkedin.com", "indeed.com", "glassdoor.com", "ziprecruiter.com",
                 "icims.com", "jobvite.com", "bamboohr.com", "workable.com", "recruitee.com", "breezy.hr",
                 "taleo.net", "successfactors.com", "successfactors.eu", "jazzhr.com", "applytojob.com",
                 "rippling.com", "dover.com", "wellfound.com", "ycombinator.com", "workatastartup.com",
                 "builtin.com", "dice.com", "monster.com", "simplyhired.com", "levels.fyi", "jobright.ai",
                 "hiring.cafe", "google.com", "adp.com", "paylocity.com", "ultipro.com", "ukg.com",
                 "eightfold.ai", "phenompeople.com", "avature.net", "teamtailor.com", "personio.de",
                 "personio.com", "pinpointhq.com", "gem.com", "careers-page.com", "trinethire.com", "join.com",
                 "jobs.lever.co", "boards.greenhouse.io", "github.com", "notion.site", "x.com", "twitter.com")
# Credentials, suffixes and titles around a name. Two-letter degrees that are also surnames (Ma, Ba) are left in.
_CREDENTIALS = re.compile(r"\b(phd|ph\.d|md|m\.d|mba|msc|bsc|cpa|cfa|pmp|esq|cissp|shrm[- ]?s?cp|phr|sphr|csm|psm|"
                          r"jr|sr|ii|iii|iv|dr|mr|mrs|ms|prof)\b\.?", re.I)

TIPS = [
    "Company website: team, about, press, contact and blog pages often show real addresses (the pattern too).",
    "GitHub: find the person's login, then https://api.github.com/users/<login>/events/public; PushEvent "
    "payload.commits[].author.email is often their work or personal address.",
    "Personal site, Google Scholar, conference talk or meetup pages, and paper author lists often carry an email.",
    "Google: search \"@<domain>\" <name> (and \"@<domain>\" alone to see the company's pattern).",
    "The Hunter.io free domain-search page shows the company's most common pattern without an account search.",
    "Send to the top candidate when a pattern is learned or confirmed; otherwise raise the send_email ask with the "
    "top candidate labelled pattern guess.",
]


# ── names ──────────────────────────────────────────────────────────────────
def _words(name: str) -> list[str]:
    """The name's words as ascii lowercase, hyphenated parts kept together with their hyphen ("smith-jones")."""
    text = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode()
    text = re.sub(r"\(.*?\)|\[.*?\]|[|,].*$", " ", text)
    text = _CREDENTIALS.sub(" ", text)
    text = re.sub(r"['’.]", "", text.lower())
    return [w.strip("-") for w in re.findall(r"[a-z][a-z-]*", text) if w.strip("-")]


def name_parts(name: str) -> tuple[str, str]:
    """(first, last) as ascii lowercase letters, from a display name: accents folded, emoji, credentials (PhD,
    MBA, ...), parentheses and anything after a comma or a pipe dropped, hyphens and apostrophes joined
    ("Mary-Jane O'Neil-Smith" -> ("maryjane", "oneilsmith")), middle names skipped."""
    words = [w.replace("-", "") for w in _words(name)]
    if not words:
        return "", ""
    return words[0], (words[-1] if len(words) > 1 else "")


def _name_variants(name: str) -> list[tuple[str, str]]:
    """(first, last) spellings an address may use: joined ("maryjane", "smithjones"), with the hyphen kept, and
    each part of a hyphenated last name."""
    words = _words(name)
    if not words:
        return []
    first, last = words[0], (words[-1] if len(words) > 1 else "")
    firsts = list(dict.fromkeys([first.replace("-", ""), first, *first.split("-")]))
    lasts = list(dict.fromkeys([last.replace("-", ""), last, *last.split("-")])) if last else [""]
    return [(f, l) for f in firsts for l in lasts if f]


def local_part(pattern: str, first: str, last: str) -> str | None:
    if not first or pattern not in PATTERNS or (pattern in NEEDS_LAST and not last):
        return None
    return PATTERNS[pattern](first, last)


def match_pattern(name: str, email: str) -> str | None:
    """The pattern name that turns `name` into the local part of `email`, or None."""
    local = (email or "").split("@")[0].split("+")[0].lower()
    if not local:
        return None
    for first, last in _name_variants(name):
        for p in PATTERNS:
            if local_part(p, first, last) == local:
                return p
    return None


def learn_patterns(examples) -> list[tuple[str, int]]:
    """[(pattern, examples)] most examples first, from (name, email) pairs at one domain."""
    seen = Counter()
    for name, email in examples:
        p = match_pattern(name, email)
        if p:
            seen[p] += 1
    order = list(PATTERNS)
    return sorted(seen.items(), key=lambda kv: (-kv[1], order.index(kv[0])))


def rank_candidates(name: str, domain: str, learned=(), stored_pattern: str | None = None) -> list[dict]:
    """[{email, pattern, basis}]: learned patterns (with their example count), then the stored company format,
    then the common defaults; each address once."""
    first, last = name_parts(name)
    out, seen = [], set()

    def add(pattern, basis):
        local = local_part(pattern, first, last)
        if not local:
            return
        email = f"{local}@{domain}"
        if email not in seen:
            seen.add(email)
            out.append({"email": email, "pattern": pattern, "basis": basis})

    for pattern, n in learned:
        add(pattern, f"learned from {n} known address{'' if n == 1 else 'es'} at {domain}")
    if stored_pattern:
        add(stored_pattern, "stored company format")
    for pattern in DEFAULTS:
        add(pattern, "common default (pattern guess)")
    return out


# ── domains ────────────────────────────────────────────────────────────────
def clean_domain(value: str) -> str:
    v = str(value or "").strip().lower()
    if "@" in v:
        v = v.rsplit("@", 1)[1]
    if "//" in v:
        v = urlparse(v).hostname or ""
    v = v.split("/")[0].split(":")[0].strip(".")
    return v[4:] if v.startswith("www.") else v


def registrable(host: str) -> str:
    """careers.acme.co.uk -> acme.co.uk; jobs.acme.com -> acme.com (a short public-suffix rule, no list)."""
    parts = clean_domain(host).split(".")
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in ("co", "com", "org", "net", "ac", "gov", "edu"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def is_foreign_host(host: str) -> bool:
    h = clean_domain(host)
    return any(h == f or h.endswith("." + f) for f in FOREIGN_HOSTS)


def email_domain(email: str) -> str | None:
    d = clean_domain(email) if "@" in str(email or "") else ""
    return d if d and "." in d and d not in FREE_MAIL else None


def mx_hosts(domain: str) -> list[str] | None:
    """MX hosts of `domain` (empty: no MX records), or None when the lookup could not be made."""
    try:
        import dns.resolver  # type: ignore
        try:
            answers = dns.resolver.resolve(domain, "MX", lifetime=4)
            return sorted(str(r.exchange).rstrip(".") for r in answers)
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            return []
        except Exception:
            return None
    except ImportError:
        pass
    try:
        import httpx
        r = httpx.get("https://cloudflare-dns.com/dns-query", params={"name": domain, "type": "MX"},
                      headers={"accept": "application/dns-json"}, timeout=4)
        data = r.json()
        if data.get("Status") not in (0, 3):
            return None
        return sorted(a["data"].split()[-1].rstrip(".") for a in data.get("Answer") or [] if a.get("type") == 15)
    except Exception:
        return None


# ── the account's data ─────────────────────────────────────────────────────
def _known_emails(db, key: str) -> list[tuple[str, str]]:
    """(name, email) of every stored lead and hiring-post author at the company with this company_key."""
    from backend.curator.names import company_key
    from backend.models.db import Contact, HiringPost
    out = []
    for name, email, company in db.query(Contact.name, Contact.email, Contact.company).filter(
            Contact.email.isnot(None), Contact.email != "").all():
        if company_key(company) == key:
            out.append((name or "", email))
    for name, email, company in db.query(HiringPost.author_name, HiringPost.email, HiringPost.company).filter(
            HiringPost.email.isnot(None), HiringPost.email != "").all():
        if company_key(company) == key:
            out.append((name or "", email))
    return out


def _url_domain(db, company: str, key: str) -> str | None:
    """The commonest registrable domain of the company's own career and job links."""
    from backend.curator.names import company_key
    from backend.models.db import Company, Job
    urls = []
    for c in db.query(Company).all():
        if key in {company_key(n) for n in [c.name, *(c.aliases or [])] if n}:
            urls += [u for u in (c.scrape_urls or []) if isinstance(u, str)]
    for url, apply_url, name in db.query(Job.url, Job.apply_url, Job.company).filter(
            Job.company.ilike(f"%{company.strip()[:60]}%")).limit(200).all():
        if company_key(name) == key:
            urls += [u for u in (url, apply_url) if u]
    hosts = Counter(registrable(urlparse(u).hostname or "") for u in urls
                    if urlparse(u).hostname and not is_foreign_host(urlparse(u).hostname))
    hosts.pop("", None)
    return hosts.most_common(1)[0][0] if hosts else None


def find(db, name: str, company: str = "", domain: str = "", linkedin_url: str = "", mx=mx_hosts) -> dict:
    from backend.curator.names import company_key
    from backend.models.db import CompanyIntel, Contact
    stored = None
    if linkedin_url:
        lead = db.query(Contact).filter(Contact.linkedin_url == linkedin_url.strip()).first()
        if lead is not None:
            company = company or lead.company or ""
            stored = lead.email or None
    key = company_key(company)
    known = _known_emails(db, key) if key else []
    intel = None
    if key:
        intel = (db.query(CompanyIntel).filter(CompanyIntel.name_key == company.strip().lower()).first()
                 or db.query(CompanyIntel).filter(CompanyIntel.name_key == key).first())

    source = None
    if domain:
        domain, source = clean_domain(domain), "given"
    if not domain:
        counts = Counter(d for d in (email_domain(e) for _, e in known) if d)
        if counts:
            domain, source = counts.most_common(1)[0][0], f"{counts.most_common(1)[0][1]} stored email(s) at the company"
    if not domain and intel is not None and intel.domain:
        domain, source = clean_domain(intel.domain), "stored company format"
    if not domain and key:
        d = _url_domain(db, company, key)
        if d:
            domain, source = d, "company career/job links"
    tips = [t.replace("<domain>", domain or "<domain>") for t in TIPS]
    if not domain:
        return {"domain": None, "domain_source": None, "mx": None, "patterns_seen": [], "candidates": [],
                "stored_email": stored,
                "tips": ["No company domain found: pass domain (from the company website) and call again."] + tips}

    at_domain = [(n, e) for n, e in known if email_domain(e) == domain or clean_domain(e) == domain]
    learned = learn_patterns(at_domain)
    examples = {}
    for n, e in at_domain:
        p = match_pattern(n, e)
        if p:
            examples.setdefault(p, []).append(e.lower())
    hosts = mx(domain)
    cands = rank_candidates(name, domain, learned, (intel.email_pattern if intel is not None else None))
    if stored:
        cands = [{"email": stored, "pattern": "stored", "basis": "already stored on this lead"}] + [
            c for c in cands if c["email"] != stored.lower()]
    return {"domain": domain, "domain_source": source, "mx": None if hosts is None else bool(hosts),
            "mx_hosts": (hosts or [])[:5],
            "patterns_seen": [{"pattern": p, "examples": n, "sample": examples.get(p, [])[:3]} for p, n in learned],
            "candidates": cands[:10], "tips": tips}
