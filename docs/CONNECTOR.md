# Connector (MCP)

JobNavigator is a remote MCP server at `<your address>/api/mcp`. Any MCP client can ask it about
your search: Claude (web, desktop, mobile), Claude Code, or another agent. The connector tools
below are served there next to the tools of [MCP.md](MCP.md); there is no other MCP endpoint.

The address and the buttons are in **Settings › Advanced › Connector (MCP)**.

## Connect Claude (web, desktop, mobile)

1. In Claude: **Settings › Connectors › Add custom connector**, paste the address
   (`https://jobs.example.com/api/mcp`).
2. Claude opens a JobNavigator page. Use the browser where you are signed in to the
   dashboard, pick whether Claude may also update leads and applications, and press **Allow**.

Claude's servers make the calls, not your device, so the address must be reachable from the
internet over HTTPS. JobNavigator builds its own URLs from `JN_PUBLIC_URL`, else
`OIDC_PUBLIC_URL`, else `GMAIL_PUBLIC_URL`, else the host the proxy forwards. Set
`JN_PUBLIC_URL=https://jobs.example.com` when HTTPS ends at a tunnel in front of Caddy and none
of the others is set.

## Connect Claude Code or another agent

Press **Read token** or **Read + update token**, then **Copy Claude Code command**:

```sh
claude mcp add --transport http jobnavigator https://jobs.example.com/api/mcp \
  --header "Authorization: Bearer <token>"
```

Any other client: the address, and the header `Authorization: Bearer <token>`. On the same
machine `http://localhost/api/mcp` works too. Instead of a token, a header client may send the
install password and account token of [MCP.md](MCP.md#authentication). A token is shown once and lasts a year.

## What a connected app gets

| Tool | Gives |
| --- | --- |
| `overview` | Feed size, applications by status, reply and interview rates, upcoming interviews, leads due |
| `insights` | What works: outcomes by source, role lane, résumé, posting age, sponsor record, apply link and week; outreach by kind of person; the last curator and scout runs with their errors |
| `journal` | Dated notes on what was changed, decided or found |
| `list_applications`, `get_application` | Applications as short rows; one in full with notes, history, interviews |
| `search_jobs`, `get_job`, `today` | Jobs by text, fit, status or age; one posting in full (by id or number); the curator's list for a day |
| `list_resumes`, `get_resume` | Résumé names (base, tailored, one job's copies); one résumé as text or JSON |
| `get_profile` | Contact, work authorization, preferences, networking profile; projects and saved answers on request |
| `list_leads`, `get_lead` | People to reach out to; one in full with talking points and drafts |
| `list_hiring_posts` | Fresh LinkedIn hiring posts on the Emails screen (see [HIRING_POSTS.md](HIRING_POSTS.md)) |
| `add_hiring_post`, `update_hiring_post` | Only with **update** access: add a hiring post an agent found, or mark one emailed or skipped |
| `update_lead`, `add_lead`, `update_application`, `log_note` | Only with **update** access: a journal note, lead status, notes and drafts, new or already-contacted people, application status and notes |
| `email_candidates` | Likely work emails for one person: the company's email domain (given, else learned from emails stored on leads and hiring posts, else the stored company format, else the company's own career links, never an ATS or job-board host), its address patterns learned from those stored emails (`first.last`, `flast`, ...) with example counts, whether the domain has MX records, ranked candidates (learned patterns first, then common defaults) and free ways to confirm one. A candidate whose basis is a common default is a guess: raise the `send_email` ask with it labelled so |
| `list_asks`, `muse_queue` | Asks waiting for the user; an outreach agent's queue: outreach tasks from applied jobs, lead follow-ups due, the invite budget |
| `ask_varad`, `resolve_ask`, `complete_outreach` | Only with **update** access: raise an ask (pushed to Telegram with Done / Snooze), close or snooze one, close an outreach task with the leads it produced |

Lists are short rows with ids; a `get_` tool returns one item in full, so an answer costs few
tokens. A connection sees one account's data. The same server also has the tools of
[MCP.md](MCP.md) (searches, companies, cover letters, settings, scrapes, ...). A read-only
connection calls the read tools only: a write tool answers "This connection can only read".

## Logging people other agents contact

The curator and the lead scout are not the only source of leads. An agent that finds or
messages someone itself (an outreach agent, a script, you) records the person so the People
screen stays the one list, and so nobody is contacted twice.

`add_lead` is an upsert. The same person sent again (same LinkedIn URL, else email, else name
and company) is the lead they already are: empty fields are filled, the text sent replaces an
old draft, and the status moves forward only. So an agent can report after every step without
checking first, and two agents reporting the same message make one row.

| Field | Meaning |
| --- | --- |
| `name` | Required |
| `company`, `title`, `linkedin_url`, `email`, `location` | Who they are |
| `role` | `founder`, `hiring_manager`, `recruiter`, `engineer` |
| `kind` | `job`, `network`, `hiring_post`, `project_fit`, `alumni`, `founder` |
| `status` | `new` (default), `requested` (connection sent), `connected`, `messaged`, `replied`, `referral`, `snoozed`, `skip` |
| `contacted_on`, `next_action_at` | Dates (`YYYY-MM-DD`): when the step was taken, when to follow up |
| `linkedin_note`, `email_draft` | The text that was sent (a note is at most 300 characters) |
| `why`, `evidence`, `talking_points`, `show_project`, `score` | Why this person, and what to say |
| `job_id` | A job's id or dashboard number, when it is about one job |
| `agent` | Who is reporting; shown as the lead's source (`agent:muse`) |

Over MCP, with a **Read + update** token:

```sh
curl -s https://jobs.example.com/api/mcp -H "Authorization: Bearer <connector token>" \
  -H "Accept: application/json, text/event-stream" \
  -H "Content-Type: application/json" -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":
  {"name":"add_lead","arguments":{"name":"Asha Rao","company":"Acme","status":"requested",
   "linkedin_url":"https://www.linkedin.com/in/asha-rao","contacted_on":"2026-11-13",
   "linkedin_note":"Hi Asha, ...","kind":"alumni","agent":"muse"}}}'
```

Over the REST API, `POST /api/contacts` takes the same fields, one contact or a list of up to
100, and answers each with `created: true | false`. It uses the dashboard's own credentials,
not a connector token: `X-API-Key` (the install password) and `X-Account-Token` (the profile's
API token, from `POST /api/auth/verify-pin`). `GET /api/contacts` and
`PATCH /api/contacts/{id}` read and update them.

```sh
curl -s https://jobs.example.com/api/contacts -H "X-API-Key: <install key>" \
  -H "X-Account-Token: <account token>" -H "Content-Type: application/json" \
  -d '[{"name":"Asha Rao","company":"Acme","status":"messaged","email_draft":"...","agent":"muse"}]'
```

A token belongs to one profile. To log people on a second profile, make the token while that
profile is the one open in the dashboard.

## Asks and the outreach queue

An outreach agent (for example one working LinkedIn) never handles files or sends email. When a
step needs the user, it raises an **ask**; the user gets it on Telegram at once with **Done** and
**Snooze 1 day** buttons, and sees it on Today and in the 9:00 morning plan.

| Tool | Arguments |
| --- | --- |
| `ask_varad` | `kind` (`send_resume`, `send_email`, `reply_decision`, `other`) and `text` (required); `lead_id`, `job_id` (id or number), `resume` (name), `attachments` (list of file names), `link` (LinkedIn thread or profile), `agent`; for `send_email` an optional `draft` (below) |
| `list_asks` | `status` (`open` by default, `snoozed`, `done`, `all`), `limit` |
| `resolve_ask` | `ask_id`, `action` (`done` or `snooze`), `days` (1-30, default 1), `note` |
| `muse_queue` | `limit` |
| `complete_outreach` | `task_id`; `lead_ids` (the leads logged for it), `note`, `skip` (nobody suitable found) |

**A ready email.** A `send_email` ask may carry a `draft` the user can send from the app instead of
writing it himself: `{"to": ["asha@acme.com"], "cc": [], "subject": "...", "body": "plain text",
"attachments": ["<résumé id>"]}`. `to`, `subject` and `body` are required; `attachments` are résumé
ids from `list_resumes` (the tailored copy or a base), rendered as PDF and named like a download
(`VaradRane_Resume_Acme.pdf` for a copy tailored to an Acme job). The draft shows on Today and on
Telegram with a **Send** button; nothing leaves until the user confirms the recipient (Today: Send,
then confirm; Telegram: Send, then "Send to <email>? Yes"). Sending marks the ask done and notes it on
the application and the lead. The agent never sends; `POST /api/actions/{id}/send` is the user's
button. It answers `503` while SMTP is not configured (`SMTP_USER`, `SMTP_PASSWORD` in `.env`).

The same asks over the REST API (the dashboard's credentials: `X-API-Key` and `X-Account-Token`,
as for `/api/contacts` below), for an agent that is not connected over MCP:

| Route | Body / query | Answer |
| --- | --- | --- |
| `POST /api/actions` | JSON with the `ask_varad` fields: `kind`, `text` (required), `lead_id`, `job_id` (id or number), `resume`, `attachments`, `link`, `agent`, `draft` (`send_email` only) | `201` with the ask (`id`, `kind`, `status`, `text`, job and lead details, `sent_to_telegram`); `422` for a bad kind or a missing text, `404` for an unknown job or lead |
| `GET /api/actions` | `status` (`open` by default, `snoozed`, `done`, `all`), `limit` (1-200) | `{"total", "asks": [...]}` |
| `POST /api/actions/{id}/resolve` | `{"action": "done" or "snooze", "days": 1, "note": "..."}` | the ask |
| `POST /api/actions/{id}/send` | none (the user's Send button only) | the ask, done, with `sent`, `to`, `subject`, `attachments` (file names); `503` SMTP off, `422` no draft or already done, `502` the mail server refused it (the ask stays open) |

```sh
curl -s https://jobs.example.com/api/actions -H "X-API-Key: <install key>" \
  -H "X-Account-Token: <account token>" -H "Content-Type: application/json" \
  -d '{"kind":"send_resume","text":"Asha asked for your résumé","resume":"Backend",
       "link":"https://www.linkedin.com/messaging/thread/...","agent":"muse"}'
```

The app raises two things itself. When an application moves to **applied** (from the dashboard,
the extension, a Telegram button or `update_application`), an **outreach task** for its job goes on
`muse_queue`, with the company, title, link, and the team and keywords from the posting: find the
hiring manager, the recruiter on the role and 1-2 peers or alumni (2-4 people), log each with
`add_lead` and `job_id`, then `complete_outreach`. When an application has had no reply for 5-7
business days, and again at 14, an `app_follow_up` ask reminds the user to email a follow-up.

Follow-ups on leads run on the install's schedule (`followup_days`, `followup_max`,
`followup_close_after_days`; this install: 7, 14 and 21 days, then closed a week later). A message
to an accepted connection gets at most 2. Recording a request or message with `add_lead` or
`update_lead` sets the lead's `next_action_at` to its first follow-up; `update_lead` with
`follow_up_sent=true` moves it to the next. Leads due today are in `muse_queue`.

## Muse over REST

An agent that cannot use MCP does the same work over the REST API. Every call carries the
dashboard's credentials: `X-API-Key: <install key>` and `X-Account-Token: <account token>` (the
profile's API token, from `POST /api/auth/verify-pin`), as `/api/contacts` does. Below,
`H` stands for those two headers plus `Content-Type: application/json`:

```sh
H=(-H "X-API-Key: <install key>" -H "X-Account-Token: <account token>" -H "Content-Type: application/json")
```

| Step | Call | MCP twin |
| --- | --- | --- |
| Read the queue | `GET /api/muse/queue?limit=20` | `muse_queue` |
| Log a person, or a step taken | `POST /api/contacts` (one object or a list of up to 100; upsert) | `add_lead` |
| Move a lead, record a follow-up | `PATCH /api/contacts/{id}` | `update_lead` |
| Close an outreach task | `POST /api/muse/outreach/{task_id}/complete` | `complete_outreach` |
| Ask Varad | `POST /api/actions` | `ask_varad` |
| List asks | `GET /api/actions?status=open` | `list_asks` |
| Close or snooze an ask | `POST /api/actions/{id}/resolve` | `resolve_ask` |

```sh
# 1. the queue: outreach tasks (job, company, title, job_url, team, keywords), follow-ups due, invite budget
curl -s "https://jobs.example.com/api/muse/queue" "${H[@]}"

# 2. a person found for a task, with the request sent (job_id ties the lead to the job)
curl -s https://jobs.example.com/api/contacts "${H[@]}" -d '{"name":"Asha Rao","company":"Acme",
  "title":"Engineering Manager","role":"hiring_manager","linkedin_url":"https://www.linkedin.com/in/asha-rao",
  "status":"requested","contacted_on":"2026-12-04","linkedin_note":"Hi Asha, ...","job_id":"<job id>",
  "agent":"muse"}'
# answer: {"id": "<lead id>", ..., "created": true}

# 3. later steps on that lead: accepted, messaged, a follow-up sent, a reply
curl -s -X PATCH https://jobs.example.com/api/contacts/<lead id> "${H[@]}" -d '{"status":"connected"}'
curl -s -X PATCH https://jobs.example.com/api/contacts/<lead id> "${H[@]}" -d '{"follow_up_sent":true}'

# 4. the task is done: link the leads it produced (or "skip": true when nobody fits)
curl -s -X POST https://jobs.example.com/api/muse/outreach/<task id>/complete "${H[@]}" \
  -d '{"lead_ids":["<lead id>","<lead id>"],"note":"HM, recruiter and one NJIT alum"}'

# 5. a step only Varad can take (files, emails, decisions): pushed to his Telegram
curl -s -X POST https://jobs.example.com/api/actions "${H[@]}" -d '{"kind":"send_resume",
  "text":"Asha asked for your résumé","lead_id":"<lead id>","resume":"Backend",
  "link":"https://www.linkedin.com/messaging/thread/...","agent":"muse"}'

# 6. what is still waiting on him
curl -s "https://jobs.example.com/api/actions?status=open" "${H[@]}"
```

`POST /api/contacts` and `PATCH /api/contacts/{id}` take the fields of `add_lead` and
`update_lead` (above); a status change records the step and sets the next follow-up date.
`POST /api/muse/outreach/{task_id}/complete` takes `lead_ids`, `note`, `skip`. Errors: `401`
bad credentials, `404` unknown id, `422` a bad value, with the reason in `detail`.

## Disconnect

**Disconnect all** ends every connection and token of your account at once. Changing your PIN
does the same. In Claude you can also remove the connector.

## For developers

`backend/connector/`: `tools.py` (add a tool: one function and one `Tool(...)` entry; a name must
not clash with a tool of `backend/mcp_server.py`, which refuses to start then), `routes.py`
(`/api/connector/tools/<name>`, the route `/api/mcp` sends each connector tool call to, and the
Settings API), `oauth.py` (OAuth 2.1 with PKCE and dynamic client registration; metadata under
`/.well-known/`, for `/api/mcp`), `tokens.py`. `backend/mcp_server.py` registers the connector
tools with their JSON schemas. Nothing is stored: clients, codes and tokens are values signed with
the install secret. Tests: `backend/tests/test_connector.py`, `backend/tests/test_mcp_server.py`.
