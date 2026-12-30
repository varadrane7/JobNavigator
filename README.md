# JobNavigator

A personal job-search data platform. It collects postings from many boards, removes duplicates, scores each one against your résumé with an LLM, checks keyword coverage with plain code, tailors a résumé by picking from wording you already approved or by an AI rewrite you review, tracks referrals and outreach, and sends a daily plan to Telegram. An OAuth-secured MCP server lets AI agents read and update the same data.

Stack: FastAPI, PostgreSQL 16, React, Docker Compose. Python 3.12.

> **Credit.** This is a fork of [vesaias/JobNavigator](https://github.com/vesaias/JobNavigator), an open-source job tracker (MIT). The scraping framework, multi-account base, scoring and dashboard are upstream's. Since November 2026 I added the pieces listed under [What I added](#what-i-added). Measured against upstream: 144 commits, 306 files changed, +34,570 / -4,232 lines (`git diff --shortstat upstream/main origin/main`, 17 Nov to 9 Dec 2026).

## What it does

- **Finds postings.** Company career pages (Greenhouse, Lever, Ashby, SmartRecruiters, Rippling, Oracle HCM and others), job aggregators, startup feeds, Hacker News "Who is hiring", and a LinkedIn search that runs on a daily page budget.
- **Dedups.** URLs are normalized and hashed. A posting seen on several boards is stored once.
- **Scores fit.** An LLM scores each posting against a résumé. Models run through API keys or through subscription CLIs in separate runner containers.
- **Checks keyword coverage.** A deterministic check (no LLM) compares the posting's terms to your skills inventory and lists matched terms, gaps and blockers.
- **Tailors the résumé by picking.** The model returns ids of approved bullet wordings, not text. Code assembles the résumé from the stored wording. See [pick-only guard](#notable-engineering).
- **Tracks people.** Companies, contacts, referral and outreach steps, interviews, hiring posts and application history, with reply rates by fit and coverage band.
- **Plans the day.** A morning plan goes to Telegram: the apply list (closed postings dropped by a nightly open check), follow-ups and outreach steps.
- **Exposes an MCP server** at `/api/mcp` with OAuth 2.1, so an AI agent such as claude.ai or Claude Code can list jobs, read the profile, log leads and raise questions for the owner.

## Architecture

```mermaid
flowchart LR
    Browser[React frontend] -->|/| Caddy
    Caddy -->|/api, /oauth, /.well-known| API[FastAPI backend]
    Agent[AI agent, MCP client] -->|OAuth 2.1, /api/mcp| Caddy
    API --> DB[(PostgreSQL)]
    Sched[APScheduler jobs] --> Scrapers[Scrapers: ATS boards, aggregators, LinkedIn]
    Sched --> Plan[Daily plan, open check, email check]
    Scrapers --> Proxy[Proxy rotation]
    Scrapers --> DB
    Plan --> DB
    API --> LLM[LLM client]
    Plan --> LLM
    LLM --> APIProv[API providers: Anthropic, OpenAI, Ollama, LM Studio]
    LLM --> Runners[CLI runner containers via runner manager]
    Plan --> TG[Telegram bot]
    API --> TG
    API --> MCP[MCP server and OAuth server]
```

Compose services: `db`, `backend` (API, scheduler and MCP in one process), `frontend` (nginx serving the built React app), `caddy` (reverse proxy), `runner-manager` and optional CLI runners for model subscriptions.

## Data model at a glance

28 tables. The main ones:

| Table | Holds |
|---|---|
| `accounts` | Each user of the install; owner of every row below |
| `jobs`, `job_locations`, `job_runs` | Deduped postings, their locations, per-run scrape results |
| `companies`, `searches` | What to scrape and how |
| `resumes`, `personas`, `cover_letters` | Base résumés, the point bank and skills inventory, generated letters |
| `applications`, `interviews`, `action_items` | Pipeline state, interview notes, open questions for the owner |
| `contacts`, `company_people`, `hiring_posts` | Outreach and referral tracking |
| `li_usage`, `linkedin_lookups`, `li_entity_ids` | LinkedIn page budget and lookup caches |
| `llm_call_log`, `scrape_log`, `activity_log_v2` | Cost, scraper health and audit trail |
| `settings` | Per-account configuration |

## Notable engineering

- **Multi-account isolation.** Two SQLAlchemy session listeners add an `account_id` filter to every ORM query and stamp it on every insert (`backend/accounts/scoping.py`). In strict mode (used by tests) a query with no account context raises instead of falling back, and a test forbids bulk-insert paths that would skip the listeners.
- **Budgeted LinkedIn sessions.** Every LinkedIn caller goes through one budget (`backend/curator/li_budget.py`): a daily page count per signed-in session kept in Postgres, reserved with one atomic `INSERT ... ON CONFLICT ... WHERE n < cap`, a cooldown after a 429 or login wall that a restart does not end, and fail-closed behaviour when the count cannot be recorded.
- **Proxy rotation.** The LinkedIn scraper takes a proxy list (HTTP or SOCKS5) and, on a 429 or proxy failure, retries on a reshuffled list.
- **Pick-only guard.** The pick-only tailoring prompt only allows ids from the approved bank. `verify_pick_only` then checks that every bullet and summary sentence in the result exists word for word in the bank or the base résumé, so the model cannot add a claim.
- **Deterministic coverage.** `backend/analyzer/ats_check.py` scores keyword coverage without an LLM, shrinks the score toward a prior on short postings, and is stamped with a hash of the bank so stale results are recomputed.
- **OAuth for agents.** `backend/connector/oauth.py` implements an OAuth 2.1 authorization server with dynamic client registration and protected-resource metadata, so a hosted MCP client can sign in. Each MCP tool call goes through the same auth middleware as a REST call, with the caller's own account scope.
- **Tests.** 321 backend test files (about 4,150 test functions) and 38 frontend test files (about 400 cases), up from 277 and 35 files upstream. Run one file at a time: `docker exec -w /app <backend container> python -m pytest backend/tests/<file> -q`, and `cd frontend && npx vitest run <file>`.

## What I added

On top of upstream (counts from `git log upstream/main..origin/main`):

- Pick-only résumé tailoring from a persona point bank, with a coverage report and AI-tone flags.
- Deterministic keyword coverage per job, blended with fit into the daily apply list.
- The MCP server moved to `/api/mcp` with OAuth for claude.ai: two tools, `read` and `execute`, that run batches of about 50 operations.
- Telegram daily plan, scorecard, sign-in alerts and a queue of questions for the owner.
- Outreach tracking: staged sequences, people plan per company, hiring-post leads, public résumé links with open notices.
- LinkedIn page budget, proxy rotation with retry, and a nightly open check for closed postings.
- A review screen: reply and interview rates by fit and coverage band.
- About 120 test files added or changed across backend and frontend.

## Quick start

**1. Run it**

```bash
git clone https://github.com/varadrane7/JobNavigator.git
cd JobNavigator
cp .env.example .env
docker compose up --build -d
```

Open `http://localhost`. On first run sign in with a blank key, then set one in Settings › System › Advanced.

**2. Connect a model**

Any API key goes straight into Settings › AI, once per provider: every model slot on that provider uses it, and switching a slot to another provider and back keeps it. A subscription needs one login first (OpenCode Go needs none): pick the provider in Settings › Models and press **Get sign-in link**, or use a shell:

| Subscription | Once after the containers start |
|---|---|
| Claude Pro / Max | `docker compose run --rm -it claude-runner claude setup-token`, put the printed token in `.env` as `CLAUDE_CODE_OAUTH_TOKEN`, then `docker compose up -d backend` |
| ChatGPT | `docker compose run --rm -it codex-runner codex login --device-auth` (check with `codex login status`; the login lives in the `codex_auth` volume) |
| Google Antigravity | `docker compose run --rm -it antigravity-runner agy`: the container has no browser, so the CLI prints a URL and asks for the code it shows (the login lives in the `antigravity_auth` volume) |
| OpenCode Go | nothing: paste the Go API key under Settings › AI |

Subscription CLIs run in separate optional images. Save a provider in Settings and the
private runner manager downloads a missing image and starts its container automatically.
Settings › Models shows progress and errors. All accounts, feature overrides and scoring
fallback count: a container is removed only after no account selects it and active calls
finish. Images and logins are retained. Leave `COMPOSE_PROFILES` unset in automatic mode.
Ollama and LM Studio continue to use external servers; API providers need no runner.
For a source checkout, first build the needed runner images (e.g.
`docker compose build codex-runner`) and start the core with `docker compose up --build -d`.
Manual profiles remain available with `JN_RUNNER_MANAGEMENT=0`.
See [CLI runners and migration](docs/CLI-RUNNERS.md) for source builds, existing logins and troubleshooting.

No pay-per-token key needed for any of them. A plan limit fails over to the fallback provider without retrying. With several accounts, `docker compose exec backend python -m backend.scripts.cli_login <codex|agy|claude> "<account>"` prints a member's own login command.

**3. First steps**

1. Settings › AI: provider and model
2. Résumés: create a base résumé or import a PDF
3. Persona: import from that résumé, fill the Q&A bank
4. Companies and Searches: add a few, run them

The full walkthrough, screen by screen, is in [docs/GETTING-STARTED.md](docs/GETTING-STARTED.md).

## Optional integrations

| | Server (`.env`) | Per account (Settings) |
|---|---|---|
| **Telegram** | `TELEGRAM_BOT_TOKEN` | Notifications, Link Telegram |
| **Gmail** | `GMAIL_CLIENT_ID` / `GMAIL_CLIENT_SECRET` | Email classification, Connect Gmail |
| **MCP** | Nothing: `<dashboard>/api/mcp`, see [docs/MCP.md](docs/MCP.md) | Accounts, API token |

## Tech stack

| Layer | Technology |
|---|---|
| Backend | Python 3.12, FastAPI, SQLAlchemy, APScheduler, Playwright |
| Frontend | React 18, Vite, Recharts |
| Database | PostgreSQL 16 |
| Infrastructure | Docker Compose, Caddy, nginx |
| AI | Anthropic SDK, OpenAI SDK, Ollama, LM Studio, Claude Code CLI, Codex CLI, Antigravity CLI |

## Backups

Scheduled `pg_dump`s land in `backups/` (five kept). They contain the settings table, API keys included: treat them like `.env`. The folder is git-ignored.

## Disclaimer

Self-hosted. Your résumés, jobs and credentials stay on your machine; the only outside party is the AI provider you configure. Personal use. Not affiliated with any job platform; you are responsible for the terms of the sites you scrape. See [LEGAL_DISCLAIMER.md](LEGAL_DISCLAIMER.md).

## License

[MIT](LICENSE)
