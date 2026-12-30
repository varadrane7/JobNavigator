"""All SQLAlchemy models for JobNavigator."""
import re
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from sqlalchemy import (
    Column, String, Integer, BigInteger, Float, Boolean, Text, DateTime, Date,
    ForeignKey, JSON, Index, UniqueConstraint, create_engine, text
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import backref, column_property, declarative_base, declared_attr, deferred, relationship, sessionmaker

from backend.config import DATABASE_URL
from backend.countries import DEFAULT_COUNTRY

# Pool args are Postgres-specific; SQLite (used in CI tests via DATABASE_URL=sqlite:///:memory:)
# rejects pool_size/max_overflow.
#
# The ceiling stays 30 connections: with background work bounded (job_monitor's
# limiters) nothing holds a connection across an LLM call or a page fetch any
# more, so the pool is no longer the binding constraint and raising the ceiling
# would only hide a regression. What did change:
#   pool_size 10 -> 20  the Feed's bulk actions fire one HTTP request per job,
#                       and each takes a short session in the auth middleware
#                       and again in the handler; 20 persistent connections
#                       serve that burst without churning overflow connects.
#   pool_timeout 5      a saturated pool must fail fast. The default is 30 s, so
#                       every request piled up behind the drain and /health went
#                       unanswerable; 5 s turns that into a quick 503.
#   pool_recycle 1800   drop connections Postgres or a proxy may have killed.
#
# S2-01: every app connection starts with `lock_timeout` set. Most DB calls run
# synchronously on the event loop, so a statement waiting on a row lock held by
# a session that is itself parked at an `await` blocks the loop that session
# needs to finish: the whole backend froze with no error. The code no longer
# holds a write across an await (see `has_uncommitted_writes`); this is the
# backstop that turns any future wait into a LockNotAvailable error after
# DB_LOCK_TIMEOUT instead of a hang. Ordinary row locks here last
# milliseconds. Startup DDL is exempt (`lock_timeout_exempt`), so a restart during a
# long pg_dump still waits for it as before. pg_dump itself (db_backup) runs in
# its own process and connection, so the setting never touches backups.
# `idle_in_transaction_session_timeout` is deliberately not set: run_all's batch
# session and other readers keep a read-only transaction open across long
# fetches on purpose, and killing them would fail healthy runs.
DB_LOCK_TIMEOUT = "10s"
_engine_kwargs = {"pool_pre_ping": True}
if not DATABASE_URL.startswith("sqlite"):
    _engine_kwargs.update(pool_size=20, max_overflow=10, pool_timeout=5, pool_recycle=1800)
    if DATABASE_URL.startswith("postgresql"):
        _engine_kwargs["connect_args"] = {"options": f"-c lock_timeout={DB_LOCK_TIMEOUT}"}
engine = create_engine(DATABASE_URL, **_engine_kwargs)

if not DATABASE_URL.startswith("sqlite"):
    from sqlalchemy import event
    from backend.tz import APP_TZ_NAME

    @event.listens_for(engine, "connect")
    def _set_session_timezone(dbapi_conn, _record):
        # cast(timestamptz AS date) and date_trunc bucket by the session zone;
        # make that the app's zone so "a day" in SQL is the same day the UI shows.
        cur = dbapi_conn.cursor()
        cur.execute("SET TIME ZONE %s", (APP_TZ_NAME,))
        cur.close()
        dbapi_conn.commit()
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

_lock_timeout_exempt = False


@contextmanager
def lock_timeout_exempt():
    """Startup DDL only: connections checked out inside wait for locks without a limit.

    `create_tables` and the seed migrations take ACCESS EXCLUSIVE locks; a pg_dump
    running while the backend restarts holds ACCESS SHARE on every table, so a boot
    used to wait for it, and still should. The lifespan runs these steps before the
    app serves anything, so a module flag is enough. A connection leaving the block
    gets the default back on its next checkout."""
    global _lock_timeout_exempt
    _lock_timeout_exempt = True
    try:
        yield
    finally:
        _lock_timeout_exempt = False


if engine.dialect.name == "postgresql":
    from sqlalchemy import event as _sa_event

    @_sa_event.listens_for(engine, "checkout")
    def _sync_lock_timeout(dbapi_conn, record, proxy):
        want = "0" if _lock_timeout_exempt else None   # None: the connect-time default
        if record.info.get("jn_lock_timeout") == want:
            return
        cur = dbapi_conn.cursor()
        try:
            # SET persists for the connection only once committed: a later rollback
            # of the same transaction would undo it.
            cur.execute("SET lock_timeout = 0" if want else "RESET lock_timeout")
        finally:
            cur.close()
        dbapi_conn.commit()
        record.info["jn_lock_timeout"] = want
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def utcnow():
    return datetime.now(timezone.utc)


# ── Accounts (multi-tenancy) ─────────────────────────────────────────────────
# One row per person sharing the install. Every owned table carries a nullable
# account_id (MT-1); backend.accounts.scoping filters and stamps it (MT-2).
ACCOUNT_COLORS = ["#2f6fed", "#d9534f", "#2e9e6b", "#e0912b", "#8a5cd6"]


class Account(Base):
    __tablename__ = "accounts"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String, nullable=False)
    color = Column(String, nullable=False, default=ACCOUNT_COLORS[0])
    role = Column(String, nullable=False, default="member")  # owner | member (max 5 accounts, enforced in the API)
    pin_hash = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    last_active_at = Column(DateTime(timezone=True), nullable=True)
    # OIDC login: the identity provider's issuer + subject this account is linked to, and the
    # email it presented at link time (display only). NULL = a PIN-only account.
    oidc_issuer = Column(String, nullable=True)
    oidc_sub = Column(String, nullable=True)
    oidc_email = Column(String, nullable=True)
    # A linked profile: another search lane of the same person (e.g. an international one).
    # An OIDC login may switch between an account and its linked profiles without a PIN.
    parent_account_id = Column(UUID(as_uuid=True), ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)
    __table_args__ = (Index("uq_accounts_oidc_identity", "oidc_issuer", "oidc_sub", unique=True),)


class AccountScoped:
    """Marker mixin for every account-owned model: backend.accounts.scoping filters their
    queries by the current account and stamps new rows with it (MT-2). The declared
    attribute lets with_loader_criteria's lambda be analysed against the mixin itself."""

    @declared_attr
    def account_id(cls):
        return _account_fk()


def _account_fk():
    """The owning-account column every user-data table carries. Nullable until the
    scoping batches land; seed.run_migrations backfills existing rows with the owner."""
    return Column(UUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"),
                  nullable=True, index=True)


# ── Settings ─────────────────────────────────────────────────────────────────
class Setting(Base):
    """A setting value. account_id NULL = the install value (what the owner edits); a row
    with an account_id is that member's own value (MT-9). Not AccountScoped on purpose:
    reads must reach the install row, so they all go through
    backend.accounts.settings.get_setting, which picks the row explicitly."""
    __tablename__ = "settings"
    __table_args__ = (
        # One install row per key, one row per (account, key). Partial indexes because a
        # plain UNIQUE(key, account_id) lets any number of NULL-account rows through.
        Index("uq_settings_install_key", "key", unique=True,
              postgresql_where=text("account_id IS NULL"), sqlite_where=text("account_id IS NULL")),
        Index("uq_settings_account_key", "account_id", "key", unique=True,
              postgresql_where=text("account_id IS NOT NULL"), sqlite_where=text("account_id IS NOT NULL")),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    key = Column(String, nullable=False)
    value = Column(Text, nullable=False)
    description = Column(String, nullable=True)
    account_id = _account_fk()


class SectionPolicy(Base):
    """Per member, whether a 'policy' settings section inherits the install value or keeps
    the member's own (MT-9). No row = the section's default (SETTING_SECTIONS)."""
    __tablename__ = "section_policies"

    account_id = Column(UUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"),
                        primary_key=True)
    section = Column(String, primary_key=True)
    mode = Column(String, nullable=False)  # inherit | own


# ── Searches ─────────────────────────────────────────────────────────────────
class Search(AccountScoped, Base):
    __tablename__ = "searches"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id = _account_fk()
    name = Column(String, nullable=False)
    active = Column(Boolean, default=True)
    sources = Column(JSON, default=["linkedin", "indeed", "zip_recruiter", "google", "direct"])
    search_mode = Column(String, default="keyword")  # one of backend/scraper/search_modes.py SEARCH_MODES
    search_term = Column(String, nullable=True)
    direct_url = Column(String, nullable=True)
    # A city or a region, never a country: `country` is the single country
    # source and the scraper appends its label. The old default was
    # "United States", which the write path now refuses next to any other
    # country. An empty location composes to the country label alone.
    location = Column(String, default="")
    # Picks the Indeed domain and the `indeed-co` API header. A US domain answers
    # a question about a Canadian city with HTTP 200 and an empty result list, so
    # the country is an explicit field instead of a literal. Values are jobspy
    # Country aliases — see backend/countries.py.
    country = Column(String, default=DEFAULT_COUNTRY)
    is_remote = Column(Boolean, nullable=True)  # null=any
    job_type = Column(String, default="fulltime")
    hours_old = Column(Integer, default=24)
    results_wanted = Column(Integer, default=50)
    title_include_keywords = Column(JSON, default=[])
    title_exclude_keywords = Column(JSON, default=["intern", "junior", "associate"])
    company_filter = Column(JSON, default=[])
    company_exclude = Column(JSON, default=[])
    max_pages = Column(Integer, default=50)
    min_fit_score = Column(Integer, default=0)  # Jobright displayScore threshold (0=disabled)
    require_salary = Column(Boolean, default=False)  # Filter out jobs without salary info
    auto_scoring_depth = Column(String, default="off")  # off | light | full
    run_interval_minutes = Column(Integer, default=0)
    # When true, treat every active Company's name + aliases as additional
    # company_exclude entries so a keyword/URL search doesn't overlap a company scrape.
    exclude_active_companies = Column(Boolean, default=False)
    last_run_at = Column(DateTime(timezone=True), nullable=True)
    # /health/entities treats the entity as healthy while the newest ScrapeLog row
    # is no newer than this stamp. NULL = never acknowledged.
    warning_acknowledged_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)


# ── Companies ────────────────────────────────────────────────────────────────
class Company(AccountScoped, Base):
    __tablename__ = "companies"
    # Unique per account (MT-4): two accounts may each track "Acme".
    __table_args__ = (UniqueConstraint("account_id", "name", name="uq_companies_account_name"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id = _account_fk()
    name = Column(String, nullable=False)
    active = Column(Boolean, default=True)
    scrape_urls = Column(JSON, default=[])              # list of career/search URLs
    tier = Column(Integer, nullable=True)
    selected_resume_ids = Column(JSON, default=[])      # list of base Resume UUIDs (or empty = all)
    playwright_enabled = Column(Boolean, default=True)
    scrape_interval_minutes = Column(Integer, nullable=True)  # NULL = use global default
    title_include_expr = Column(String, nullable=True)  # e.g. (Product OR Project) AND Manager
    title_exclude_keywords = Column(JSON, default=[])   # e.g. ["intern","junior","associate"]
    wait_for_selector = Column(String, nullable=True)   # CSS selector to wait for before extraction
    max_pages = Column(Integer, default=5)              # max pagination pages to scrape
    jobspy_search_term = Column(String, nullable=True)
    aliases = Column(JSON, default=[])               # alternative company names for matching
    auto_scoring_depth = Column(String, default="off")  # off | light | full
    h1b_slug = Column(String, nullable=True)  # per-company MyVisaJobs slug override
    # H-1B metrics moved to the VisaCache table (single source of truth, keyed by
    # company name + country) so search-sourced companies not in this table are covered.
    last_scraped_at = Column(DateTime(timezone=True), nullable=True)
    # 3.2: the last full scrape (missing_postings.py): which links it read and how many
    # postings it saw; a change of links starts the missing count again.
    board_signature = Column(String(64), nullable=True)
    board_count = Column(Integer, nullable=True)
    # See Search.warning_acknowledged_at — same contract, per company.
    warning_acknowledged_at = Column(DateTime(timezone=True), nullable=True)
    notes = Column(Text, nullable=True)


class VisaCache(Base):
    """Cached work-visa/immigration data per company name, independent of the companies table, so jobs from any source can show H-1B info."""
    __tablename__ = "visa_cache"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name_key = Column(String, nullable=False, index=True)   # lowercased company name
    country = Column(String, nullable=False, default="US")
    display_name = Column(String, nullable=True)
    slug = Column(String, nullable=True)
    lca_count = Column(Integer, nullable=True)
    approval_rate = Column(Float, nullable=True)
    median_salary = Column(Integer, nullable=True)
    has_data = Column(Boolean, default=False)
    fetched_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(String, nullable=True)

    __table_args__ = (UniqueConstraint("name_key", "country", name="uq_visa_cache_name_country"),)


class CompanyIntel(Base):
    """Company facts stored by earlier versions of the curator's web research. Only `domain` and `email_pattern` are
    still read (to guess a work email); the other columns are history and nothing writes them any more."""
    __tablename__ = "company_intel"

    name_key = Column(String, primary_key=True)          # lowercased company name
    display_name = Column(String, nullable=True)
    domain = Column(String, nullable=True)               # email domain, e.g. ramp.com
    email_pattern = Column(String, nullable=True)        # first.last | flast | first | firstlast | ...
    funding_stage = Column(String, nullable=True)        # seed | series_a .. series_f | public | bootstrapped | unknown
    last_raise_year = Column(Integer, nullable=True)
    headcount = Column(Integer, nullable=True)
    recent_layoffs = Column(Boolean, nullable=True)
    reply_reputation = Column(Float, nullable=True)      # 0..1, how often candidates hear back
    est_base_min = Column(Integer, nullable=True)        # USD base for a ~3 YOE engineer
    est_base_max = Column(Integer, nullable=True)
    notes = Column(Text, nullable=True)
    sources = Column(JSON, nullable=True)
    fetched_at = Column(DateTime(timezone=True), default=utcnow)


class Contact(AccountScoped, Base):
    """A person to reach out to: about a curated job (purpose 'job': founder, hiring manager, recruiter),
    or a decision maker at a good company whether or not it has a role open (purpose 'network', no job)."""
    __tablename__ = "contacts"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    job_id = Column(UUID(as_uuid=True), ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True, index=True)
    company = Column(String, nullable=True)
    name = Column(String, nullable=False)
    title = Column(String, nullable=True)
    kind = Column(String, nullable=True)                 # founder | hiring_manager | recruiter | engineer
    linkedin_url = Column(String, nullable=True)
    email = Column(String, nullable=True)
    email_confidence = Column(Float, nullable=True)      # 0..1, from the company's known email pattern
    source = Column(String, nullable=True)               # linkedin_mock | linkedin_personal (older rows: searxng)
    location = Column(String, nullable=True)             # as the profile shows it ("New York City Metropolitan Area")
    note = Column(Text, nullable=True)                   # draft LinkedIn note (<300 chars)
    note_manual = Column(Boolean, default=False)         # True: no usable note could be drafted, write one by hand
    note_issue = Column(Text, nullable=True)             # why (curator/note_check.py); cleared when a note is set
    email_draft = Column(Text, nullable=True)            # draft cold email
    # new | requested (connection sent) | connected | messaged | replied | referral | snoozed | skip
    # ("contacted", from before the lead pipeline, reads as requested)
    status = Column(String, default="new")
    purpose = Column(String, default="job")              # job | network
    # Leads (curator/leads.py; logged by Muse or by hand) can be people independent of jobs:
    lead_kind = Column(String, nullable=True)            # job | network | hiring_post | project_fit | alumni | founder
    degree = Column(Integer, nullable=True)              # 1 / 2 / 3 in the user's own network (main session), None unknown
    score = Column(Integer, nullable=True)               # 0..100, how worth the time this person is
    why = Column(Text, nullable=True)                    # one line: why this person
    talking_points = Column(JSON, nullable=True)         # ["...", ...]
    project_ref = Column(String, nullable=True)          # the persona project to show them
    evidence = Column(Text, nullable=True)               # the post / snippet that surfaced them
    from_post = Column(Boolean, nullable=True)           # evidence is a hiring post the person wrote (drafts cite it)
    next_action_at = Column(Date, nullable=True, index=True)   # due date of the next step (follow-up)
    last_action_at = Column(DateTime(timezone=True), nullable=True)
    resurfaced = Column(Integer, default=0)              # times the curator put this person back on Today uncontacted
    found_on = Column(Date, nullable=True, index=True)   # APP_TZ date
    invited_on = Column(Date, nullable=True, index=True)  # APP_TZ date the connection request was first sent (curator/invites.py)
    # Who this person is to the sender, from evidence only (curator/audience.py): alum | ex_colleague |
    # engineer | recruiter | hiring_manager | post. NULL when nothing says. Drives the message shape and the order.
    audience = Column(String, nullable=True)
    # The stage of the text in message_draft: note | after_acceptance | follow_up_1 | follow_up_2; and
    # closed_no_reply once the follow-ups ran out (curator/followups.py)
    message_stage = Column(String, nullable=True)
    message_draft = Column(Text, nullable=True)          # a drafted after-acceptance message or follow-up (<= ~600 chars)
    follow_ups_sent = Column(Integer, default=0)         # follow-ups sent since the last first contact (curator/followups.py)
    contacted_on = Column(Date, nullable=True)           # APP_TZ date of the request or message the follow-ups count from
    follow_up_sent_on = Column(Date, nullable=True)      # APP_TZ date the last follow-up was recorded (closing wait, double clicks)
    last_sent_text = Column(Text, nullable=True)         # the text last actually sent to this lead: what a follow-up refers to
    created_at = Column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (UniqueConstraint("account_id", "company", "linkedin_url", name="uq_contacts_account_company_url"),)


class CompanyEverify(Base):
    """Whether a company says it uses E-Verify: yes | no | unknown. Shown on jobs and leads, never used to
    score, filter or order (curator/everify.py). Install-wide, like the other per-company caches. `source`
    is "job description" for a detected yes, or the owner's own note for one set by hand."""
    __tablename__ = "company_everify"

    name_key = Column(String, primary_key=True)
    status = Column(String, nullable=False, default="unknown")
    source = Column(String, nullable=True)
    checked_on = Column(Date, nullable=True)


class LiUsage(Base):
    """LinkedIn page loads made on one signed-in session on one local day (curator/li_budget.py).
    `jar` is the session's cookie jar path (so accounts sharing a jar share the count), `bucket` is
    "all" for every load (plus "off:<kind>" markers). Persisted so an app restart does not forget what the day has used."""
    __tablename__ = "li_usage"

    jar = Column(String, primary_key=True)
    day = Column(Date, primary_key=True)
    bucket = Column(String, primary_key=True)
    n = Column(Integer, nullable=False, default=0)


class LinkedinCooldown(Base):
    """An asker that LinkedIn refused, and until when it is left alone (scraper/_shared/linkedin_rest.py).
    Install-wide: `key` is "guest:server" or "session:<cookie jar>", so accounts sharing a jar share the rest."""
    __tablename__ = "linkedin_cooldowns"

    key = Column(String, primary_key=True)
    until = Column(DateTime(timezone=True), nullable=False)
    strikes = Column(Integer, nullable=False, default=0)             # refusals in a row
    reason = Column(String(200), nullable=True)


class LiEntityId(Base):
    """LinkedIn's numeric id for a company or a school, install-wide: `kind` is "company" or "school",
    `name_key` is curator/names.company_key of its name. Facet searches (curator/linkedin_people.py) filter by
    these ids. Seeded from verified values, learned from links on pages the curator already loads, never
    overwritten once set (curator/entity_ids.py)."""
    __tablename__ = "li_entity_ids"

    kind = Column(String, primary_key=True)
    name_key = Column(String, primary_key=True)
    li_id = Column(String, nullable=False)
    resolved_on = Column(Date, nullable=True)


class CompanyPeople(AccountScoped, Base):
    """What a company-first people search found about one company, kept 30 days so the company's other
    jobs and the day's second run reuse it instead of searching again (curator/company_people.py).
    `kind` is the person's kind (recruiter, engineer, ...) or "_searched", a marker row (empty li_url) that
    says the company was searched on `found_on`, with or without finds. `signals` holds the card
    (name, headline, location, degree) and why the person came up (alum, ex_colleague, the query)."""
    __tablename__ = "company_people"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    company_key = Column(String, nullable=False, index=True)
    li_url = Column(String, nullable=False, default="")
    kind = Column(String, nullable=True)
    signals = Column(JSON, nullable=True)
    found_on = Column(Date, nullable=False, index=True)

    __table_args__ = (UniqueConstraint("account_id", "company_key", "li_url", name="uq_company_people_account_company_url"),)


class LinkedinLookup(Base):
    """One answer per LinkedIn job, install-wide (the same for every account): the employer's
    apply link LinkedIn shows a logged-in user, or that the job is Easy Apply or gone.
    Written by scraper/_shared/linkedin_lookup.py; a job is never asked about twice."""
    __tablename__ = "linkedin_lookups"

    linkedin_id = Column(String, primary_key=True)
    apply_url = Column(String, nullable=True)
    result = Column(String(12), nullable=False)        # employer | easy_apply | gone
    job_state = Column(String(20), nullable=True)      # LinkedIn's jobState (LISTED, CLOSED, ...)
    checked_at = Column(DateTime(timezone=True), default=utcnow)


# ── Scrape workers ───────────────────────────────────────────────────────────
class ScrapeWorker(Base):
    """A container on another machine of the owner that runs LinkedIn keyword searches
    (scraper/worker_queue.py). Install-wide. Only the hash of its token is stored."""
    __tablename__ = "scrape_workers"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(40), nullable=False)
    token_hash = Column(String(64), nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    last_seen_at = Column(DateTime(timezone=True), nullable=True)
    ready_at = Column(DateTime(timezone=True), nullable=True)        # the gap between two searches
    cooling_until = Column(DateTime(timezone=True), nullable=True)   # after LinkedIn refused it
    strikes = Column(Integer, nullable=False, default=0)             # refusals in a row
    last_result = Column(String(120), nullable=True)
    last_result_at = Column(DateTime(timezone=True), nullable=True)


class ScrapeTask(Base):
    """One LinkedIn search for a worker. Install-wide: a guest search has no account."""
    __tablename__ = "scrape_tasks"
    __table_args__ = (Index("ix_scrape_tasks_status_created", "status", "created_at"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    status = Column(String(12), nullable=False, default="pending")   # pending | leased | done | failed | cancelled
    params = Column(JSON, nullable=False)
    attempts = Column(Integer, nullable=False, default=0)
    worker_id = Column(UUID(as_uuid=True), ForeignKey("scrape_workers.id", ondelete="SET NULL"), nullable=True)
    lease_id = Column(String(64), nullable=True)
    lease_expires_at = Column(DateTime(timezone=True), nullable=True)
    claim_by = Column(DateTime(timezone=True), nullable=False)       # not handed out after this
    expires_at = Column(DateTime(timezone=True), nullable=False)     # nobody waits after this
    result = Column(JSON, nullable=True)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)


# ── Jobs ─────────────────────────────────────────────────────────────────────
class Job(AccountScoped, Base):
    __tablename__ = "jobs"
    # Dedup key unique per account (MT-4): the same posting can sit in two accounts' feeds.
    # QA F9 / T6-01: composites for the per-account status counts and date/score sorts.
    __table_args__ = (
        UniqueConstraint("account_id", "external_id", name="uq_jobs_account_external_id"),
        Index("ix_jobs_acct_status", "account_id", "status"),
        Index("ix_jobs_acct_discovered", "account_id", text("discovered_at DESC")),
        # NULLS LAST needs SQLite 3.30; the SQLite twin (tests) drops it.
        Index("ix_jobs_acct_score", "account_id", text("best_cv_score DESC NULLS LAST")).ddl_if(dialect="postgresql"),
        Index("ix_jobs_acct_score_sqlite", "account_id", text("best_cv_score DESC")).ddl_if(dialect="sqlite"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id = _account_fk()
    short_id = Column(Integer, unique=True, nullable=True, index=True, server_default=text("nextval('jobs_short_id_seq')"))  # Auto-increment numeric ID for URLs
    external_id = Column(String, nullable=False)  # SHA256 dedup key, unique per account
    content_hash = Column(String, nullable=True, index=True)  # SHA256 of company+title for cross-source dedup
    linkedin_job_id = Column(String, nullable=True, index=True)  # LinkedIn numeric ID for cross-scraper dedup
    company = Column(String, nullable=True)
    title = Column(String, nullable=True)
    url = Column(String, nullable=True)
    source = Column(String, nullable=True)  # jobspy_linkedin | jobspy_indeed | etc.
    # SET NULL so deleting a search never orphans a stored job. No Alembic, so the
    # delete handlers null this column themselves on existing databases.
    search_id = Column(UUID(as_uuid=True), ForeignKey("searches.id", ondelete="SET NULL"), nullable=True)
    description = Column(Text, nullable=True)
    location = Column(String, nullable=True)   # as the board wrote it; never rewritten
    # Parsed out of `location` for territorial search. `loc_city` holds the folded
    # ascii form ("quebec"), so a filter matches regardless of accent or case.
    loc_country = Column(String(2), nullable=True, index=True)
    loc_region = Column(String(64), nullable=True, index=True)   # US/CA code, or a region name elsewhere ("Hesse")
    loc_city = Column(String(120), nullable=True, index=True)   # bounded: indexed, and a btree entry caps near 2704 bytes
    # Work arrangement is a set, not one value: a posting may be offered both
    # remote and hybrid, and it must answer either filter. All three NULL means
    # no source resolved it - the fourth state, "unknown".
    arr_remote = Column(Boolean, nullable=True, index=True)
    arr_hybrid = Column(Boolean, nullable=True, index=True)
    arr_onsite = Column(Boolean, nullable=True, index=True)
    # Derived from arr_remote and written with it. Kept because the API exposes
    # `remote` as a filter; never set it on its own.
    remote = Column(Boolean, nullable=True)
    salary_min = Column(Integer, nullable=True)
    salary_max = Column(Integer, nullable=True)
    salary_source = Column(String, nullable=True)  # posting | lca_estimate | unknown
    h1b_company_lca_count = Column(Integer, nullable=True)
    h1b_company_approval_rate = Column(Float, nullable=True)
    h1b_jd_flag = Column(Boolean, default=False)
    h1b_jd_snippet = Column(String, nullable=True)
    h1b_verdict = Column(String, nullable=True)  # likely | unlikely | unknown
    cv_scores = Column(JSON, default={})     # {"<résumé id>" | "Tailored" | "Persona": score, ...}
    best_cv_score = Column(Float, nullable=True, index=True)
    best_cv = Column(String, nullable=True)
    scoring_report = Column(JSON, nullable=True)  # Structured report: summary, keywords, requirement mapping
    # 3.1: cv_scores / scoring_report / best_cv are keyed by résumé id ("Tailored" and "Persona"
    # as before); this keeps {résumé id: name at scoring time} so a deleted résumé keeps a label.
    # Read and written through backend/analyzer/score_keys.py.
    cv_score_names = Column(JSON, nullable=True)
    # 3.1: which posting the job is (scraper/_shared/postings.py, posting_links.py).
    # `apply_url` is the employer's own posting when `url` is a job board listing or a
    # wrapped link; `posting_key` names the posting whatever link spelled it
    # ("greenhouse:8686811002"); a job that repeats a posting the feed already has is
    # stored with status "duplicate" and `duplicate_of` pointing at that job.
    apply_url = Column(String, nullable=True)
    posting_key = Column(String, nullable=True, index=True)
    duplicate_of = Column(UUID(as_uuid=True), ForeignKey("jobs.id", ondelete="SET NULL"),
                          nullable=True, index=True)
    # direct | board | easy_apply (scraper/_shared/link_kinds.py)
    link_kind = Column(String(12), nullable=True)   # indexed with account_id (seed.run_migrations)
    # 3.2: a copy's kind (posting_links.py): link | city | repost; NULL for an original
    copy_kind = Column(String(10), nullable=True)
    # 3.2: is the posting still open (scraper/_shared/still_open.py): open | closed | unknown,
    # why, and when; checked where it matters, kept a day.
    open_state = Column(String(10), nullable=True)
    open_reason = Column(String, nullable=True)
    open_checked_at = Column(DateTime(timezone=True), nullable=True)
    # Where the application goes (link_kinds.apply_target): the applicant system and whether it
    # usually needs an account; kept by link_kinds.classify, so list filters can read them.
    apply_ats = Column(String(32), nullable=True)
    needs_account = Column(Boolean, nullable=True)
    # 3.2: full company scrapes in a row this posting was missing from (missing_postings.py)
    missed_scrapes = Column(Integer, nullable=True)
    # 3.2: the same role, which the user skipped in another place; this copy stays in the feed.
    same_role_as = Column(UUID(as_uuid=True), ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True)
    # 3.2: company + title as the same-role check reads it (same_role.role_hash: "Sr" is "Senior");
    # set by posting_links for every row with a content_hash. content_hash stays the exact title.
    role_hash = Column(String, nullable=True)   # indexed with account_id (seed.run_migrations)
    # deferred: avg 16 KB / 7 KB per row — list queries were hydrating both just to
    # compute one boolean. Use `has_cached_page` (SQL expression) for that instead.
    cached_page_html = deferred(Column(Text, nullable=True))
    cached_page_text = deferred(Column(Text, nullable=True))
    page_cached_at = Column(DateTime(timezone=True), nullable=True)
    cache_error = Column(Text, nullable=True)
    seen = Column(Boolean, default=False)
    saved = Column(Boolean, default=False)
    status = Column(String, default="new")  # new | saved | applied | skip | ignored | duplicate
    discovered_at = Column(DateTime(timezone=True), default=utcnow)
    # When the board says the job went up (falls back to discovered_at when unknown).
    posted_at = Column(DateTime(timezone=True), nullable=True)
    # Daily curator (backend/curator): the APP_TZ date a job made the Top list, its
    # rank that day, and {score, parts, reason, apply_window} or {out: true} when
    # the curator auto-ignored it.
    curated_on = Column(Date, nullable=True, index=True)
    curated_rank = Column(Integer, nullable=True)
    curation = Column(JSON, nullable=True)
    # Keyword (ATS) coverage of the posting against the persona's point bank (analyzer/ats_check.py, no LLM):
    # the percent, and {coverage_pct, matched, gaps, blockers, v: bank stamp}. Read by the apply list.
    ats_coverage = Column(Integer, nullable=True)
    ats_report = Column(JSON, nullable=True)

    # Computed in SQL without loading the deferred blob columns; .columns[0] reaches
    # the raw Column since .isnot on the deferred() property itself yields NotImplemented.
    has_cached_page = column_property(cached_page_html.columns[0].isnot(None))

    search = relationship("Search", backref="jobs")
    applications = relationship("Application", back_populates="job")

    @staticmethod
    def clean_url(url):
        """Strip ATS application/apply suffixes from job URLs."""
        if not url:
            return url
        for suffix in ("/application", "/apply", "/thanks"):
            if url.split("?")[0].endswith(suffix):
                base, *qs = url.split("?", 1)
                url = base[:-len(suffix)] + ("?" + qs[0] if qs else "")
        return url

class JobLocation(Base):
    """Every place one posting names.

    A job stored only under its primary place answers one filter when the board
    listed twenty-two: levels.fyi writes "Vancouver ... + 21 More", and Lever
    and Ashby carry the full list. The primary place also stays on `Job` itself,
    denormalised, so the feed can show and sort it without a join.
    """

    __tablename__ = "job_locations"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    job_id = Column(UUID(as_uuid=True), ForeignKey("jobs.id", ondelete="CASCADE"),
                    nullable=False, index=True)
    country = Column(String(2), nullable=True, index=True)
    region = Column(String(64), nullable=True, index=True)
    city = Column(String(120), nullable=True, index=True)   # folded ascii, as on Job
    is_primary = Column(Boolean, default=False, nullable=False)

    # The ORM deletes these rows itself. `passive_deletes` would hand that to the
    # database, and SQLite does not enforce foreign keys unless asked, so the
    # rows would outlive their job there. The FK still carries ON DELETE CASCADE
    # as a backstop for a bulk delete that never loads the ORM objects.
    job = relationship("Job", backref=backref("locations", cascade="all, delete-orphan"))

    __table_args__ = (
        UniqueConstraint("job_id", "country", "region", "city",
                         name="uq_job_location"),
    )


from sqlalchemy import event

# Postgres rejects any text value containing a NUL (0x00) byte with
# "A string literal cannot contain NUL (0x00) characters" and aborts the
# whole transaction — one poisoned title/description from a scraper (seen
# from Jobright's API, but any source's HTML/JSON can carry one) sinks the
# entire batch. Every source builds rows via `Job(...)`/attribute assignment,
# so sanitising here — once, on the model — covers all of them (scrapers,
# the Chrome-extension save/import endpoints, everything) without each
# source having to remember to do it.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def sanitize_text(value):
    """Strip NUL and other C0 control chars (keeping \\n \\t \\r) from a
    string value; non-strings pass through unchanged."""
    if not isinstance(value, str) or not value:
        return value
    return _CONTROL_CHARS_RE.sub("", value)


@event.listens_for(Job.url, "set", retval=True)
def _clean_job_url(target, value, oldvalue, initiator):
    return Job.clean_url(sanitize_text(value))


def _make_job_field_sanitizer():
    def _sanitize_job_field(target, value, oldvalue, initiator):
        return sanitize_text(value)
    return _sanitize_job_field


# Attach the same sanitiser to every other String/Text column on Job (title,
# company, source, description, location, salary_source, h1b_jd_snippet,
# h1b_verdict, best_cv, cache_error, external_id, content_hash,
# linkedin_job_id, status, ...) so it applies generically, including to
# columns added later — `url` is skipped since it already has its own
# listener above (which also sanitises).
for _col in Job.__table__.columns:
    if _col.name == "url":
        continue
    if isinstance(_col.type, String):
        event.listen(getattr(Job, _col.name), "set", _make_job_field_sanitizer(), retval=True)
del _col


# ── Applications ─────────────────────────────────────────────────────────────
class Application(AccountScoped, Base):
    __tablename__ = "applications"
    __table_args__ = (Index("ix_applications_acct_status_updated", "account_id", "status", text("updated_at DESC")),)   # QA F9 / T6-01

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id = _account_fk()
    job_id = Column(UUID(as_uuid=True), ForeignKey("jobs.id"), nullable=False)
    status = Column(String, default="applied")
    # applied|interview|offer|rejected. Retired screening/phone_screen/final_round
    # values are backfilled by seed.run_migrations; status_transitions is left unchanged.
    applied_at = Column(DateTime(timezone=True), default=utcnow)
    cv_version_used = Column(String, nullable=True)
    notes = Column(Text, nullable=True)
    next_action = Column(String, nullable=True)
    next_action_date = Column(Date, nullable=True)
    last_email_received = Column(DateTime(timezone=True), nullable=True)
    last_email_snippet = Column(Text, nullable=True)
    status_transitions = Column(JSON, default=[])  # [{from, to, at, source}]
    # The posting as it was when the job became Applied (title, company, url, description, posted_at,
    # source, captured_at), so the JD is still there after the posting is taken down or the job row changes.
    jd_snapshot = Column(JSON, nullable=True)
    # What the job looked like to the apply list when it became Applied (curator/actions.apply_signals): fit,
    # keyword coverage, lane, source, posting age in hours, the tailored résumé's coverage. Read by the Sunday review.
    apply_signals = Column(JSON, nullable=True)
    # When an "application received / thank you for applying" email for it arrived (email_monitor).
    acknowledged_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    job = relationship("Job", back_populates="applications")
    interviews = relationship("Interview", back_populates="application",
                              cascade="all, delete-orphan", order_by="Interview.created_at")


class Interview(AccountScoped, Base):
    """One interview round on an application: what it is, when, where/how, and a free-text prep note."""
    __tablename__ = "interviews"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id = _account_fk()
    application_id = Column(UUID(as_uuid=True), ForeignKey("applications.id", ondelete="CASCADE"),
                            nullable=False, index=True)
    what = Column(String, nullable=False)
    when_at = Column(DateTime(timezone=True), nullable=True)   # calendar-picked
    where_text = Column(String, nullable=True)                 # "Zoom", "Onsite — London"
    status = Column(String, default="scheduled")   # scheduled | done
    prep = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)

    application = relationship("Application", back_populates="interviews")


def record_transition(app, new_status: str, source: str):
    """Record a status transition on an Application. Call BEFORE setting app.status."""
    from datetime import datetime, timezone
    if app.status == new_status:
        return
    transitions = list(app.status_transitions or [])
    transitions.append({
        "from": app.status,
        "to": new_status,
        "at": datetime.now(timezone.utc).isoformat(),
        "source": source,
    })
    app.status_transitions = transitions
    app.status = new_status


def revert_transition(app, back_to: str) -> bool:
    """Undo the last status change: when the newest transition took the row from
    `back_to` to its current status, drop it and restore `back_to`, so an undo leaves
    no trace (a misclick to Interview and back must not count as an interview in Stats).
    Returns False, and records a normal transition instead, when the history does not
    end with that move."""
    transitions = list(app.status_transitions or [])
    last = transitions[-1] if transitions else None
    if last and last.get("to") == app.status and last.get("from") == back_to:
        app.status_transitions = transitions[:-1]
        app.status = back_to
        return True
    record_transition(app, back_to, "ui")
    return False


# ── Scrape Log ───────────────────────────────────────────────────────────────
class ActionItem(AccountScoped, Base):
    """One thing to do that the app tracks until someone says it is done (curator/actions.py).

    `owner` "varad": an "Ask Varad" item, a step only the user can take (send a résumé, an email with
    attachments, decide a reply; raised by an agent through the connector), or an application follow-up
    email the app raises itself. `owner` "muse": an outreach task for the LinkedIn agent, queued when an
    application moves to applied (find the hiring manager, the recruiter and 1-2 peers or alumni).
    A snoozed item is open again on `snoozed_until`."""
    __tablename__ = "action_items"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner = Column(String(16), nullable=False, default="varad")      # varad | muse | duet
    kind = Column(String(32), nullable=False)       # send_resume | send_email | reply_decision | apply | other | app_follow_up | outreach | handoff | interview_*
    status = Column(String(16), nullable=False, default="open", index=True)   # open | snoozed | done
    text = Column(Text, nullable=True)
    lead_id = Column(UUID(as_uuid=True), ForeignKey("contacts.id", ondelete="SET NULL"), nullable=True)
    job_id = Column(UUID(as_uuid=True), ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True, index=True)
    application_id = Column(UUID(as_uuid=True), ForeignKey("applications.id", ondelete="SET NULL"), nullable=True)
    resume_name = Column(String, nullable=True)
    attachments = Column(JSON, nullable=True)       # ["résumé.pdf", ...]: names only, never files
    draft = Column(JSON, nullable=True)             # send_email: {to, cc, subject, body, attachments: [résumé ids]} (curator/mailer.py)
    link = Column(String, nullable=True)            # LinkedIn thread or profile
    agent = Column(String(40), nullable=True)       # who raised it (muse), None = the app
    dedupe_key = Column(String, nullable=True, index=True)   # outreach:<job id>, apply:<job id>, app_follow_up:<application id>:<n>
    lead_ids = Column(JSON, nullable=True)          # leads an outreach task produced
    result = Column(Text, nullable=True)            # what was done (a note from whoever closed it)
    snoozed_until = Column(Date, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    done_at = Column(DateTime(timezone=True), nullable=True)
    prompt = Column(Text, nullable=True)            # interview_docs: the prep prompt to paste into Claude desktop
    # the Telegram message the ask was pushed as, edited when the ask is resolved (actions.ask_edit_text)
    tg_chat_id = Column(String(32), nullable=True)
    tg_message_id = Column(BigInteger, nullable=True)
    # an email drafted for a hiring post, the résumé picked for it (NULL: worked out at send), the thread it answers
    hiring_post_id = Column(UUID(as_uuid=True), ForeignKey("hiring_posts.id", ondelete="SET NULL"), nullable=True)
    resume_id = Column(UUID(as_uuid=True), ForeignKey("resumes.id", ondelete="SET NULL"), nullable=True)
    email_thread_id = Column(UUID(as_uuid=True), ForeignKey("email_threads.id", ondelete="SET NULL"), nullable=True)


class ScrapeLog(AccountScoped, Base):
    __tablename__ = "scrape_log"
    __table_args__ = (Index("ix_scrape_log_acct_company", "account_id", "company_id"),)   # QA F9 / T6-01

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id = _account_fk()
    # The audit trail outlives the entity it describes; SET NULL keeps the row
    # readable instead of blocking the delete with a ForeignKeyViolation (500).
    search_id = Column(UUID(as_uuid=True), ForeignKey("searches.id", ondelete="SET NULL"), nullable=True)
    company_id = Column(UUID(as_uuid=True), ForeignKey("companies.id", ondelete="SET NULL"), nullable=True)
    source = Column(String, nullable=True)
    jobs_found = Column(Integer, default=0)
    new_jobs = Column(Integer, default=0)
    error = Column(Text, nullable=True)
    is_warning = Column(Boolean, default=False)
    # Per-source outcome for multi-board runs, e.g. {"indeed": {"seen": 9, "new": 0},
    # "zip_recruiter": {"error": "403"}}. Single-source scrapes leave this NULL.
    source_breakdown = Column(JSON, nullable=True)
    duration_seconds = Column(Float, nullable=True)
    ran_at = Column(DateTime(timezone=True), default=utcnow)
    # MT-8: one fetch of a shared target writes one row per subscribing account; they all
    # carry the same run_id. A manual run gets a run_id of its own.
    run_id = Column(UUID(as_uuid=True), nullable=True, index=True)


# ── Job Runs (execution tracking) ───────────────────────────────────────────
class JobRun(AccountScoped, Base):
    __tablename__ = "job_runs"
    __table_args__ = (
        Index("ix_job_runs_job_type", "job_type"),
        Index("ix_job_runs_started_at", "started_at"),
        Index("ix_job_runs_target_job_id", "target_job_id"),
        Index("ix_job_runs_acct_started", "account_id", text("started_at DESC")),   # QA F9 / T6-01
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id = _account_fk()
    job_type = Column(String, nullable=False)          # scrape_all, email_check, etc.
    trigger = Column(String, nullable=False)            # scheduler | manual
    status = Column(String, nullable=False, default="running")  # running | completed | failed
    started_at = Column(DateTime(timezone=True), default=utcnow)
    finished_at = Column(DateTime(timezone=True), nullable=True)
    duration_seconds = Column(Float, nullable=True)
    result_summary = Column(Text, nullable=True)
    error = Column(Text, nullable=True)
    meta = Column(JSON, nullable=True)
    # Optional: for per-job operations (tailor_resume, analyze_job, backfill_description)
    target_job_id = Column(UUID(as_uuid=True), ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True)


# ── LLM Call Log (observability for prompt caching / cost tracking) ─────────
class LlmCallLog(AccountScoped, Base):
    __tablename__ = "llm_call_log"
    __table_args__ = (
        Index("ix_llm_call_log_created_at", "created_at"),
        Index("ix_llm_call_log_purpose", "purpose"),
        Index("ix_llm_call_log_job_id", "job_id"),
        Index("ix_llm_call_log_acct_created", "account_id", "created_at"),   # QA F9 / T6-01
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id = _account_fk()
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    purpose = Column(String, nullable=False)  # score_light, score_full, tailor, email, pdf
    provider = Column(String, nullable=False, default="")  # claude_api, claude_code, codex_cli, antigravity_cli, openai, ollama
    job_id = Column(UUID(as_uuid=True), ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True)
    model = Column(String, nullable=False, default="")
    input_tokens = Column(Integer, default=0, nullable=False)
    output_tokens = Column(Integer, default=0, nullable=False)
    cache_read_tokens = Column(Integer, default=0, nullable=False)
    cache_write_tokens = Column(Integer, default=0, nullable=False)
    cost_usd = Column(Float, default=0.0, nullable=False)
    duration_ms = Column(Integer, default=0, nullable=False)
    success = Column(Boolean, default=True, nullable=False)
    error = Column(Text, nullable=True)


# ── Activity Log ────────────────────────────────────────────────────────────
class ActivityLog(AccountScoped, Base):
    __tablename__ = "activity_log_v2"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id = _account_fk()
    type = Column(String, nullable=False)       # scrape | h1b | cv_score | email | telegram
    message = Column(Text, nullable=False)
    company = Column(String, nullable=True)
    details = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)


# ── Hiring posts (Emails screen) ─────────────────────────────────────────────
class HiringPost(AccountScoped, Base):
    """A fresh LinkedIn "we're hiring" post that an outside agent found and sent in through
    the API or the connector (backend/hiring_posts.py). JobNavigator neither searches for
    these nor writes the summary: it stores and shows what it is given, one row per post
    URL per account, so sending the same post again updates it."""
    __tablename__ = "hiring_posts"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id = _account_fk()
    post_url = Column(String, nullable=False)
    text = Column(Text, nullable=False)
    summary = Column(Text, nullable=True)
    author_name = Column(String, nullable=True)
    author_title = Column(String, nullable=True)
    author_url = Column(String, nullable=True)
    company = Column(String, nullable=True)
    email = Column(String, nullable=True)
    roles = Column(JSON, nullable=True)            # list of role titles the post hires for
    location = Column(String, nullable=True)
    posted_at = Column(DateTime(timezone=True), nullable=True)
    likes = Column(Integer, nullable=True)
    comments = Column(Integer, nullable=True)
    status = Column(String, nullable=False, default="new")   # new | emailed | skipped
    agent = Column(String, nullable=True)
    resume_id = Column(UUID(as_uuid=True), ForeignKey("resumes.id", ondelete="SET NULL"), nullable=True)   # made for the post (curator/post_resume.py)
    job_id = Column(UUID(as_uuid=True), ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True)         # the job the post is about, when known
    author_degree = Column(Integer, nullable=True)   # 1 / 2 / 3: the poster's distance in the user's network
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    __table_args__ = (UniqueConstraint("account_id", "post_url", name="uq_hiring_posts_account_url"),)


# ── Email threads (Emails screen) ────────────────────────────────────────────
class EmailThread(AccountScoped, Base):
    """One mailbox thread the email agent tracks (curator/email_threads.py): what it is about, whose move it
    is, and the latest message's ids so a reply sent from the app threads. No message body is stored."""
    __tablename__ = "email_threads"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id = _account_fk()
    gmail_thread_id = Column(String, nullable=False)
    gmail_message_id = Column(String, nullable=True)     # the latest message
    message_id = Column(String, nullable=True)           # its RFC Message-ID header
    references_text = Column(Text, nullable=True)        # its References header
    subject = Column(Text, nullable=True)
    from_name = Column(String, nullable=True)
    from_email = Column(String, nullable=True)
    summary = Column(Text, nullable=True)
    category = Column(String(16), nullable=False, default="other")       # interview | recruiter | application | offer | rejection | other
    state = Column(String(16), nullable=False, default="needs_reply", index=True)   # needs_reply | needs_varad | waiting | fyi | done
    next_step = Column(Text, nullable=True)
    due_on = Column(Date, nullable=True)
    application_id = Column(UUID(as_uuid=True), ForeignKey("applications.id", ondelete="SET NULL"), nullable=True)
    lead_id = Column(UUID(as_uuid=True), ForeignKey("contacts.id", ondelete="SET NULL"), nullable=True)
    job_id = Column(UUID(as_uuid=True), ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True)
    agent = Column(String(40), nullable=True)
    last_at = Column(DateTime(timezone=True), nullable=True)             # when the latest message came
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    __table_args__ = (UniqueConstraint("account_id", "gmail_thread_id", name="uq_email_threads_account_thread"),)


# ── Quarantined profiles (People screen) ─────────────────────────────────────
class QuarantinedProfile(AccountScoped, Base):
    """A LinkedIn profile that looks like a consultancy or a résumé-marketing service (curator/quarantine.py).
    "quarantined" blocks it from leads, posts and emails; "suspect" only asks for a check."""
    __tablename__ = "quarantine"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id = _account_fk()
    slug = Column(String, nullable=False)                # lowercase /in/<slug>
    linkedin_url = Column(String, nullable=True)
    name = Column(String, nullable=True)
    company = Column(String, nullable=True)
    headline = Column(String, nullable=True)
    state = Column(String(16), nullable=False, default="suspect", index=True)   # suspect | quarantined | cleared
    reason = Column(Text, nullable=True)
    evidence = Column(Text, nullable=True)
    related_to = Column(String, nullable=True)           # slug of the flagged profile this one was found through
    relation = Column(String(16), nullable=True)         # liked | shared | commented | coworker
    agent = Column(String(40), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    checked_at = Column(DateTime(timezone=True), nullable=True)
    __table_args__ = (UniqueConstraint("account_id", "slug", name="uq_quarantine_account_slug"),)


# ── Resumes ─────────────────────────────────────────────────────────────────

def first_template(kind: str) -> str:
    """First template folder shipped under backend/<kind>/ (alphabetical): the model default, so a fresh install never points at a template it does not have."""
    from pathlib import Path
    base = Path(__file__).resolve().parents[1] / kind
    try:
        names = sorted(p.name for p in base.iterdir() if (p / "template.html.j2").is_file())
    except OSError:
        names = []
    return names[0] if names else "traditional"


# Garamond Modern: the cover-letter default. Named, not first_template(): a local
# `garamond` folder sorts before it and would become the default on that install.
DEFAULT_COVER_LETTER_TEMPLATE = "garamond_alt"


class Resume(AccountScoped, Base):
    __tablename__ = "resumes"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id = _account_fk()
    name = Column(String, nullable=False)
    is_base = Column(Boolean, default=True)
    parent_id = Column(UUID(as_uuid=True), ForeignKey("resumes.id", ondelete="SET NULL"), nullable=True)
    job_id = Column(UUID(as_uuid=True), ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True)
    template = Column(String, default=lambda: first_template("resume_templates"))
    page_format = Column(String, default="letter")
    json_data = Column(JSON, default={})
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    parent = relationship("Resume", remote_side=[id], backref="tailored_versions")
    job = relationship("Job", backref="resumes")


# ── Cover Letter ──────────────────────────────────────────────────────────────
# Job-specific (no is_base). Mirrors Resume's storage so the PDF render + tracer-
# rewrite helpers are reused as-is; json_data holds header/recipient/date/greeting/body_paragraphs/closing/signature.
class CoverLetter(AccountScoped, Base):
    __tablename__ = "cover_letters"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id = _account_fk()
    name = Column(String, nullable=False)
    job_id = Column(UUID(as_uuid=True), ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True)
    resume_id = Column(UUID(as_uuid=True), ForeignKey("resumes.id", ondelete="SET NULL"), nullable=True)
    parent_id = Column(UUID(as_uuid=True), ForeignKey("cover_letters.id", ondelete="SET NULL"), nullable=True)
    # garamond_alt (not garamond) — the garamond template dir is gitignored
    # (licensed fonts), so it may be absent on a fresh clone.
    template = Column(String, default=DEFAULT_COVER_LETTER_TEMPLATE)
    page_format = Column(String, default="letter")
    json_data = Column(JSON, default={})
    # How this draft was written; lets the list/editor show it and Regenerate
    # preselect the same settings.
    voice = Column(String, nullable=True)          # voice preset id
    length = Column(String, nullable=True)         # concise | standard | detailed
    # NULL resume_id + from_persona=True means the evidence came from the
    # Persona's resume_content rather than a Resume row.
    from_persona = Column(Boolean, default=False)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    # passive_deletes lets the DB's ON DELETE SET NULL fire without the ORM eagerly
    # loading + null-ing related cover letters (matches the FK ondelete above).
    parent = relationship("CoverLetter", remote_side=[id],
                          backref=backref("revisions", passive_deletes=True))
    job = relationship("Job", backref=backref("cover_letters", passive_deletes=True))
    resume = relationship("Resume", backref=backref("cover_letters", passive_deletes=True))


# ── Persona ──────────────────────────────────────────────────────────────────
# One row per account (MT-5), read through backend.accounts.owned.get_persona(), which
# creates it on first access; never look a Persona up by id. contact/preferences feed tailoring + cover letter + autofill;
# work_auth/demographics/compensation/qa_bank feed autofill; resume_content feeds tailoring.
class Persona(AccountScoped, Base):
    __tablename__ = "personas"
    __table_args__ = (UniqueConstraint("account_id", name="uq_personas_account"),)

    id = Column(Integer, primary_key=True)  # the owner's row is id 1 on installs older than MT-5
    account_id = _account_fk()
    contact = Column(JSON, default=dict)
    work_auth = Column(JSON, default=dict)
    demographics = Column(JSON, default=dict)
    compensation = Column(JSON, default=dict)
    preferences = Column(JSON, default=dict)
    resume_content = Column(JSON, default=dict)
    qa_bank = Column(JSON, default=list)
    # Who the user is to the people they network with (read when drafting outreach): every project with what it
    # shows, pitch, affinities (schools, past employers), asks, visa note. Projects are kept by hand or over MCP.
    networking = Column(JSON, default=dict)
    # Approved résumé wordings for pick-only tailoring (analyzer/pick_tailor.py): {points: [{id, entry,
    # wordings: [{id, text, lanes, keywords}]}], summaries: [{id, lanes, text}], skills_inventory, do_not_claim}.
    # Tailoring only selects ids from here; no model-written text reaches a résumé.
    resume_bank = Column(JSON, default=dict)
    # The STAR story bank (curator/stories.py): [{id, title, situation, task, action, result, learning,
    # point_ids (resume_bank point ids), themes, updated_at}]. Varad writes them (upsert_story); never a model.
    stories = Column(JSON, default=list)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


# ── Tracer Links ───────────────────────────────────────────────────────────
class TracerLink(AccountScoped, Base):
    __tablename__ = "tracer_links"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id = _account_fk()
    token = Column(String(10), unique=True, nullable=False, index=True)
    # A tracer link belongs to a resume, a cover letter, or — when the two share the
    # same job and token — both at once; each document's /tracer-stats filters on its own FK.
    resume_id = Column(UUID(as_uuid=True), ForeignKey("resumes.id", ondelete="CASCADE"), nullable=True)
    cover_letter_id = Column(UUID(as_uuid=True), ForeignKey("cover_letters.id", ondelete="CASCADE"), nullable=True)
    destination_url = Column(String, nullable=False)
    source_label = Column(String, nullable=False)
    is_active = Column(Boolean, default=True)
    # "redirect": a contact link printed in a PDF (/cv/{token} redirects to destination_url).
    # "public_pdf": a public link to the résumé's PDF itself (/r/{token}, backend/public_links.py);
    # source_label then says who or what it was made for, job_id the job when it was made for one.
    kind = Column(String(16), default="redirect", nullable=True)
    job_id = Column(UUID(as_uuid=True), ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True)
    notified_at = Column(DateTime(timezone=True), nullable=True)   # last "opened" Telegram line (debounce)
    created_at = Column(DateTime(timezone=True), default=utcnow)

    resume = relationship("Resume", backref="tracer_links")
    cover_letter = relationship("CoverLetter", backref="tracer_links")
    click_events = relationship("TracerClickEvent", backref="tracer_link", cascade="all, delete-orphan")


class TracerClickEvent(Base):
    __tablename__ = "tracer_click_events"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tracer_link_id = Column(UUID(as_uuid=True), ForeignKey("tracer_links.id", ondelete="CASCADE"), nullable=False)
    clicked_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    device_type = Column(String, default="unknown")
    ua_family = Column(String, default="unknown")
    os_family = Column(String, default="unknown")
    referrer_host = Column(String, nullable=True)
    ip_hash = Column(String, nullable=True)
    is_likely_bot = Column(Boolean, default=False)      # a bot, a link preview, or an open right after a send
    is_owner = Column(Boolean, default=False)           # Varad himself (signed in, or one of his networks)


# ── Helpers ──────────────────────────────────────────────────────────────────
def is_acknowledged(last_run_at, acknowledged_at) -> bool:
    """True when the entity's newest run is not newer than the acknowledgement stamp; both sides are normalised to UTC since SQLite drops the offset Postgres keeps."""
    if acknowledged_at is None or last_run_at is None:
        return False

    def _utc(dt):
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt

    return _utc(last_run_at) <= _utc(acknowledged_at)


def find_company_by_name(db, name: str):
    """Find a Company by name or alias (case-insensitive)."""
    if not name:
        return None
    from sqlalchemy import func
    nl = name.strip().lower()
    co = db.query(Company).filter(func.lower(Company.name) == nl).first()
    if co:
        return co
    for co in db.query(Company).filter(Company.aliases.isnot(None)).all():
        if any(a.lower() == nl for a in (co.aliases or [])):
            return co
    return None


def get_company_all_names(db) -> dict:
    """Return {lowercase_name: company} for all names + aliases. For bulk matching."""
    result = {}
    for co in db.query(Company).all():
        result[co.name.lower()] = co
        for a in (co.aliases or []):
            result[a.lower()] = co
    return result


def get_global_title_exclude(db) -> list:
    """Load global title exclude keywords from settings."""
    import json as _json
    from backend.accounts.settings import get_setting
    raw = get_setting(db, "title_exclude_global")
    if raw:
        try:
            return _json.loads(raw)
        except _json.JSONDecodeError:
            pass
    return []


def get_owner_id(db):
    """Id of the install's owner account, or None before the migration has created it."""
    row = db.query(Account.id).filter(Account.role == "owner").order_by(Account.created_at).first()
    return row[0] if row else None


def get_existing_external_ids(db) -> set:
    """Load all external_ids from jobs table into a set for fast dedup checking."""
    rows = db.query(Job.external_id).filter(Job.external_id != None).all()
    return {r[0] for r in rows}



def build_company_lookup(db) -> dict:
    """Build a lowercase name/alias -> Company lookup dict for fast matching."""
    lookup = {}
    for company in db.query(Company).all():
        lookup[company.name.lower()] = company
        if company.aliases:
            for alias in company.aliases:
                lookup[alias.lower()] = company
    return lookup


# ── Table creation ───────────────────────────────────────────────────────────
def create_tables():
    # Create sequence before tables (Job.short_id references it in server_default)
    with engine.connect() as conn:
        conn.execute(text("CREATE SEQUENCE IF NOT EXISTS jobs_short_id_seq"))
        conn.commit()
    Base.metadata.create_all(bind=engine)
    # Idempotent column adds for tables that already existed before the column was introduced.
    # Postgres-native; no-op on second run.
    with engine.connect() as conn:
        conn.execute(text(
            "ALTER TABLE searches ADD COLUMN IF NOT EXISTS exclude_active_companies BOOLEAN DEFAULT FALSE"
        ))
        conn.commit()


# ── Applied -> outreach task ────────────────────────────────────────────────
# An application that moves to applied (any path: the dashboard, the extension, the connector,
# a Telegram button) queues an outreach task for the LinkedIn agent (curator/actions.py).
# Registered before the scoping listener, so the new task is stamped with the account too.
from sqlalchemy.orm import Session as _ActionsSession  # noqa: E402


@event.listens_for(_ActionsSession, "before_flush")
def _queue_outreach_on_applied(session, flush_context, instances):
    from backend.curator.actions import close_apply_asks_for_flush, queue_outreach_for_flush, snapshot_jd_for_flush
    snapshot_jd_for_flush(session)
    queue_outreach_for_flush(session)
    close_apply_asks_for_flush(session)


# A resolved ask's Telegram message is edited (✅ Done, buttons dropped) once its resolve is committed
# (curator/actions.py note_resolved / send_ask_edits); a rollback drops the queued edits.
@event.listens_for(_ActionsSession, "after_commit")
def _edit_resolved_asks(session):
    edits = session.info.pop("jn_ask_edits", None)
    if edits:
        from backend.curator.actions import send_ask_edits
        send_ask_edits(edits)


@event.listens_for(_ActionsSession, "after_rollback")
def _drop_ask_edits(session):
    session.info.pop("jn_ask_edits", None)


# ── Account scoping listeners (MT-2) ─────────────────────────────────────────
from backend.accounts.scoping import install_scoping  # noqa: E402

install_scoping(AccountScoped)

# After the scoping listener, so a new job already carries its account when it is linked.
from backend.scraper._shared.posting_links import install_posting_links  # noqa: E402
install_posting_links()

# After the posting links: a job outside the account's allowed countries is stored as ignored.
from backend.scraper._shared.country_filter import install_country_filter  # noqa: E402
install_country_filter()


# ── Uncommitted writes (S2-01) ───────────────────────────────────────────────
# A flushed INSERT/UPDATE/DELETE holds row and unique-index locks until the
# transaction ends. Awaiting anything slow while holding them (an H-1B lookup
# mid-ingest) let a second coroutine's synchronous write wait on those locks on
# the event loop, so the holder could never resume: the whole backend froze.
# These listeners keep a per-session flag so code that is about to make a slow
# await can tell whether the caller's session is holding writes.
from sqlalchemy.orm import Session as _OrmSession  # noqa: E402

_WRITES_KEY = "jn_uncommitted_writes"


@event.listens_for(_OrmSession, "after_flush")
def _note_flushed_writes(session, flush_context):
    session.info[_WRITES_KEY] = True   # after_flush only fires when the flush had work


@event.listens_for(_OrmSession, "do_orm_execute")
def _note_statement_writes(state):
    if state.is_insert or state.is_update or state.is_delete:
        state.session.info[_WRITES_KEY] = True


@event.listens_for(_OrmSession, "after_transaction_end")
def _clear_written_flag(session, transaction):
    if transaction.parent is None:   # the outermost transaction: commit or rollback
        session.info.pop(_WRITES_KEY, None)


def has_uncommitted_writes(session) -> bool:
    """True while `session` has flushed writes its transaction has not committed or rolled
    back (conservative: a rolled-back savepoint keeps it set). Never await a slow call
    while this is true."""
    info = getattr(session, "info", None)
    return isinstance(info, dict) and bool(info.get(_WRITES_KEY))
