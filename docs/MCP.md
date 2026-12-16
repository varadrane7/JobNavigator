# MCP server

JobNavigator has one MCP server, at `<dashboard>/api/mcp`. An MCP client, for example Claude Code, can do the daily work of a job search through it: searches and companies, the job feed, base and tailored resumes, cover letters and their PDFs, the Persona, applications and interviews, and the account's own settings (models and API keys, filters, notifications). It also serves the connector tools for an agent working the search (overview and insights, leads, asks, Muse's outreach queue; see [CONNECTOR.md](CONNECTOR.md)). claude.ai connects with OAuth (no header to paste); Claude Code and other clients use headers or a connector token. The dashboard is needed only for the items in [What stays in the dashboard](#what-stays-in-the-dashboard).

The tools in the first table only read. The write tools change data, and the tools that are marked destructive replace or delete data. An MCP client asks before it calls a tool that is not read-only.

## Authentication

There are two ways in. Both give the tools of one account only.

### claude.ai (OAuth)

In claude.ai: Settings › Connectors › **Add custom connector**, URL `https://your-host/api/mcp`. claude.ai finds the sign-in itself (`/.well-known/oauth-protected-resource/api/mcp`, see [CONNECTOR.md](CONNECTOR.md)). Click **Connect**: a JobNavigator page opens in a browser that is signed in to the dashboard (sign in there first, with SSO or the password). It names the account and asks for approval. Tick **Also let it make changes** for the write tools; without the tick the connection can only call read tools, and a write tool answers "This connection can only read". Disconnect every client at once in Settings › Connector.

The connection's bearer token opens `/api/mcp` and nothing else: the REST API refuses it. A token made in Settings › Connector (**Read token** or **Read + update token**) works the same way for Claude Code and other agents: `--header "Authorization: Bearer <token>"`.

### Headers (Claude Code, Antigravity, scripts)

The MCP server uses the same two headers as the REST API. It has no access of its own.

| Header | Value | Where to get it |
|---|---|---|
| `X-API-Key` | The install password | Settings › Advanced |
| `X-Account-Token` | The API token of your account | Settings › Accounts › **API token** |

A client inside a signed-in dashboard tab can use its session cookies in place of the two headers.

With one account, `X-Account-Token` is optional. With two or more accounts it is required, and each tool returns only the data of that account. The token is valid for a year. A PIN change ends it.

With SSO (OIDC) on, `X-Account-Token` alone is enough: a member who signs in with SSO never learns the install password and leaves `X-API-Key` out.

## Claude Code

Put both values in environment variables first, so that they stay out of the shell history. Then add the server. The variable syntax depends on the shell.

PowerShell:

```powershell
claude mcp add --scope user --transport http jobnavigator https://your-host/api/mcp --header "X-API-Key: $env:JN_API_KEY" --header "X-Account-Token: $env:JN_ACCOUNT_TOKEN"
```

bash or zsh:

```bash
claude mcp add --scope user --transport http jobnavigator https://your-host/api/mcp --header "X-API-Key: ${JN_API_KEY}" --header "X-Account-Token: ${JN_ACCOUNT_TOKEN}"
```

With SSO on, leave out the `X-API-Key` header:

```bash
claude mcp add --scope user --transport http jobnavigator https://your-host/api/mcp --header "X-Account-Token: ${JN_ACCOUNT_TOKEN}"
```

Antigravity and other clients take the same URL and headers in their MCP configuration (for example `"serverUrl": "https://your-host/api/mcp", "headers": {"X-Account-Token": "..."}`).

The shell replaces the two variables. Claude Code then stores the values in its user configuration file on your computer. Do not use `--scope project`: that scope writes the values to `.mcp.json` in the repository.

Check the result with `claude mcp get jobnavigator`: each header must show a value. A variable that is not set, or the bash form in PowerShell, stores an empty header. The server then answers 401, and an older install whose proxy has no rule for `/.well-known/oauth-*` makes the client report `JSON Parse error: Unrecognized token`. Remove the server (`claude mcp remove jobnavigator`) and add it again. Start a new Claude Code session after a change.

Then ask Claude Code, for example: "Which searches failed in their last runs?"

## Tools

| Tool | Returns |
|---|---|
| `get_stats` | Counts of jobs and of applications by status |
| `list_jobs` | Jobs with filters (status, company, score, search, source, location, title, `open_state`, `apply_ats`, `needs_account`), without the long text fields |
| `get_job` | One job by id or dashboard number: the posting text (cut at 6,000 characters; `description=false` leaves it out), fit summary, visa note, its application |
| `get_job_record` | One job by id with every stored field, as the REST API returns it: the whole description and scoring report |
| `list_searches` | Searches with their configuration and last run |
| `list_applications`, `get_application` | Applications as short rows (status, company or title text, last N days, `offset`); one in full with notes, history and interviews |
| `list_scheduled_jobs` | Scheduler jobs with their next run time |
| `list_active_runs` | Background runs in progress |
| `list_run_history` | Background runs, newest first |
| `get_scrape_log` | Scrape history, optionally errors or 0-result runs only |
| `list_failing_sources` | Companies and searches whose last scrapes all failed |
| `get_activity_log` | Activity log entries |
| `list_runners` | State of the CLI runner containers |
| `list_in_flight` | Runs in progress per job (cover letter, scoring) |
| `get_run` | One background run: status, the error text of a failure, and the ids of what it created (`meta.created`) |
| `list_resumes` | Resumes without their content: the base ones, or with `tailored=true` the copies too; `job_id`, `created_after` and `limit` narrow it |
| `list_cover_letters` | Cover letters, optionally for one job |
| `get_resume` | One resume by id or name, as text, or `format=json` for its `json_data` |
| `get_cover_letter` | One cover letter with its text |
| `get_persona` | The Persona of the account: contact data and career facts |
| `get_batch` | A batch of `generate_for_jobs`: status, counts, and the jobs of one state |
| `get_pdf_link` | A 5-minute link that downloads the PDF of a resume or cover letter with no header; with both ids, one link for each |
| `get_interview_prep` | The interview preparation of an application: role, resume sent, posting, closing question |
| `list_companies` | Companies whose career pages the account scrapes, with the last result; `fields` keeps the reply small |
| `get_settings` | The account's settings with section, source and `editable` per key, and the sections with their scope and mode; `section` or `keys` narrow it. Secrets are always masked (`""` or `••••••`) |
| `get_setting_defaults` | Default values (prompts included), for a reset |
| `list_llm_models`, `list_llm_efforts` | Models a provider serves; reasoning-effort values per provider |
| `check_apify` | Checks the stored Apify key without a paid run |
| `gmail_status`, `credentials_status` | Gmail connection; stored CLI runner logins (no secrets) |
| `list_apify_boards`, `list_search_countries` | Choices for a new search |
| `list_search_clone_sources`, `list_company_clone_sources` | Other accounts' searches and companies that can be copied |
| `get_search_test_result` | The result of a background `test_search` |
| `list_hiring_posts` | LinkedIn hiring posts on the Emails screen, with counts by status |
| `overview`, `insights`, `patterns`, `journal` | The search at a glance; what works and what does not; the search journal |
| `search_jobs`, `today` | Jobs as short rows, best fit first; the curator's picks for a day |
| `get_profile` | Who the user is, for writing in their voice |
| `list_leads`, `get_lead` | People to reach out to |
| `list_asks`, `muse_queue` | Asks waiting for the user; an outreach agent's queue |
| `email_candidates` | Likely work emails for one person (`name`; `company`, `domain`, `linkedin_url` optional), from the account's own data: the company's email domain and where it came from, the address patterns learned from stored emails with example counts, MX records, ranked candidates and free ways to confirm one. No paid finder and no SMTP check |

Write tools. D = destructive: the tool replaces or deletes data.

| Area | Tool | D | Does |
|---|---|---|---|
| Jobs | `update_jobs` | | Sets `status`, `saved` or `seen` on many jobs. The reply has the previous values of each job, for an undo |
| | `add_job` | | Adds one job by hand (title, company, link); a known posting is not added again |
| | `check_job_open` | | Checks if the posting is still open and stores the answer on the job (an answer under a day old is reused unless `force`); also tells where the application goes: `apply_ats`, `needs_account`, `needs_linkedin_session`, `apply_link`, `apply_reason` |
| | `score_job` | | Starts a background run that scores the base resumes against one job again |
| Applications | `mark_job_applied` | | Sets one job to `applied` and creates its application, as the dashboard does. The reply is short: the job's id, status and the ids it created |
| | `update_application` | | Changes the status (`applied`, `interview`, `offer`, `rejected`), appends a dated note (`append_note`) or replaces the notes (`notes`), sets the next step (`next`, `next_date`) |
| | `delete_application` | D | Deletes an application, for example one that `mark_job_applied` created by mistake. A job in status `applied` goes back to `saved` |
| | `add_interview`, `update_interview` | | Adds or changes an interview round |
| | `delete_interview` | D | Deletes an interview round |
| Resumes | `create_base_resume` | | Creates a base resume from structured content |
| | `get_upload_link` | D | A 5-minute link that sends one PDF resume with `curl`: a new base resume, or the Persona's contact and resume content |
| | `copy_resume_for_job` | | Copies a base resume for a job without an LLM |
| | `update_resume` | D | Changes single values (`changes`), all the content or the name of a tailored resume. A base resume is refused |
| | `update_base_resume` | D | Changes a base resume. Each later copy and score starts from it. A tailored copy is refused |
| | `delete_resume` | D | Deletes a resume; a base resume takes its tailored copies with it |
| Cover letters | `generate_cover_letter` | | Starts a background run that writes a cover letter from a resume for a job |
| | `update_cover_letter` | D | Changes single values (`changes`), all the content or the name of a cover letter |
| | `delete_cover_letter` | D | Deletes a cover letter |
| Batches | `generate_for_jobs` | D | Starts a batch on the server: a cover letter for each job of a list |
| | `stop_batch` | | Stops a batch: the queued jobs are cancelled, the jobs in progress end |
| Persona | `update_persona` | D | Replaces one or more parts of the Persona (`contact`, `resume_content`, `qa_bank`, ...) |
| | `import_persona_from_resume` | D | Fills the Persona's contact and resume content from a base resume |
| Searches | `create_search` | | Creates a job-board search, for example in the `creative` mode |
| | `update_search` | D | Changes fields of a search; `active=false` pauses it |
| | `run_search` | | Starts one search now in the background |
| | `delete_search` | D | Deletes a search; its jobs stay |
| Companies | `create_company` | | Adds a company and its career page links |
| | `update_company` | D | Changes fields of a company; `active=false` pauses it |
| | `scrape_company` | | Starts a scrape of one company now |
| | `delete_company` | D | Deletes a company; its jobs stay |
| | `bulk_activate_companies` | D | Turns many companies on or off, optionally by tier |
| | `import_yc_companies` | | Adds hiring YC startups with a public board (paused) in the background |
| | `test_company_scrape` | | Scrapes one company now and shows the result without saving |
| | `clone_company` | | Copies a company of another account |
| Searches | `test_search` | | Tries a search without saving (an Apify test is a small paid run) |
| | `clone_search` | | Copies a search of another account |
| Scrapes | `run_all_scrapes` | | Runs every active search and company of the account now |
| | `backfill_descriptions` | | Fetches missing job descriptions |
| Applications | `bulk_update_applications` | | Moves many applications to one status |
| Persona | `add_qa_entry` | | Adds one question and answer to the Q&A bank |
| Settings | `update_settings` | D | Changes settings (`{key: value}`). A member changes only keys whose `editable` is true; others give a 403 and nothing is written |
| | `refresh_llm_models` | | Syncs the CLI model list |
| Telegram | `telegram_link_code` | | A code that links a Telegram chat to the account |
| | `telegram_test` | | Sends a test message |
| Hiring posts | `add_hiring_post`, `update_hiring_post` | | Saves or changes a LinkedIn hiring post (`update_hiring_post` takes the fields flat, next to `post_id`) |
| | `delete_hiring_post` | D | Deletes a hiring post |
| Sources | `acknowledge_source_warning` | | Mutes the current scrape warning of a search or company |
| | `auto_create_companies_from_jobs` | | Adds the employers of the account's jobs as inactive companies |
| Applications | `bulk_delete_applications` | D | Deletes many applications; their jobs go back to `saved` |
| Leads and asks | `add_lead`, `update_lead`, `log_note`, `set_everify`, `resume_link`, `ask_varad`, `resolve_ask`, `complete_outreach` | | The connector tools that change data; see [CONNECTOR.md](CONNECTOR.md) |

Each tool is one request to the REST API with your headers: a `GET` for a read tool, the dashboard's own `POST`, `PATCH` or `DELETE` for a write tool. The connector tools send theirs to `/api/connector/tools/<name>` (a `GET` for a read tool, a `POST` for a write tool). A tool therefore shows and does exactly what the same API call shows and does. One exception: `update_resume` and `update_base_resume` first read the resume and refuse the other kind. A base resume has its own tool because each later copy and score starts from it: an error in it goes into every new copy, while the copies made before keep the old text. Allow `update_base_resume` in your client only with a prompt.

The update tools replace each value that they send as a whole: `json_data` of a resume or letter, a Persona part, a list field of a search or company. Read the value first, change it, and send all of it. For a resume or a letter, `changes` is the short way: `{path: new value}` sets single values in `json_data` and keeps the rest, for example `{"body_paragraphs.1": "..."}` for a letter or `{"experience.0.bullets.2": "..."}` for a resume (keys and list indexes from 0, joined with dots). The tool reads the document, sets the values and sends it back, and its reply has only the changed values. Every step of a path must exist; to add or remove a list item, set the whole list. A new cover-letter run for the job replaces a change of its document.

### Batches

For more than one job, use `generate_for_jobs`. The queue is on the server, so the batch does not depend on the client: a closed session or a reloaded page does not stop it.

- A batch takes 200 jobs at most. One batch runs at a time for an account; a second one gets a 409.
- Each job is one cover-letter run, written from the resume copy that the job has, else from the base resume (this fork has no resume tailoring). The server works on 2 jobs at a time (Settings › `tailoring_max_concurrent`), so a batch has at most 2 LLM calls in progress. Runs that you start outside the batch are not counted.
- A job that has a cover letter gets that letter rewritten.
- `only_missing=true` keeps what a job has: a job that has a letter is `skipped`, with no LLM call.
- `get_batch` gives the counts for each state (`queued`, `cover_letter`, `done`, `failed`, `cancelled`, `skipped`). Give `state` to get the jobs of that state: a `done` or `skipped` job has `resume_id` and `cover_letter_id`, a `failed` job has `step` and `error`. A started job has `started_at`; each job in a final state has `finished_at`. Without `state` the reply has the counts only and `jobs` is empty.
- `average_job_seconds` is the mean time of a `done` job. Estimate of the time left: jobs not final x `average_job_seconds` / 2.
- `stop_batch` cancels the queued jobs at once. A job in progress is not interrupted: its letter is written. Then the batch ends as `completed` with `stopped` true.
- A failed job does not stop the batch. A backend restart ends the batch (`status` `failed`, error `Process restarted`); start a new batch with the same jobs and `only_missing=true`.

The REST form is `POST /api/generate-batches`, `GET /api/generate-batches/{id}` and `POST /api/generate-batches/{id}/stop`.

### Single runs

`generate_cover_letter` uses the LLM of your model settings. Start at most 2 runs at a time, then wait with `get_run`. A completed cover-letter run names the letter (`meta.created.cover_letter_id`). A run that a backend restart ended is `failed` with the error `Process restarted`.

Keep replies small: `list_jobs` takes `fields` (the row keys to keep) for long lists, and `list_resumes` takes `job_id`, `created_after` and `limit`. `list_searches` leaves out the title and company filter lists unless you give `brief=false`. `list_scheduled_jobs` leaves out the rows of searches and companies with their own interval unless you give `overrides=true`.

`list_companies` keeps 9 keys of each row by default: a full row is about 1.5 KB (300 KB for 200 companies). Give `fields` for other keys.

### Files

The server does not save files, and an MCP reply cannot read or write a file on your computer. A file goes through a signed link instead, with a plain `curl`:

- PDF from the server: call `get_pdf_link` (one id, or both the resume and the letter for one link each) and run `curl -fsSLOJ -w '%{filename_effective}
' '<url>'`. The file gets the name that the dashboard gives it, and curl prints that name; it does not overwrite a file of the same name. Use `-o resume.pdf` for your own name.
- PDF resume to the server: call `get_upload_link` with `target` `resume` (a new base resume) or `persona` (replaces the Persona's contact and resume content), then run `curl -fsS -F 'file=@resume.pdf' '<url>'`. The server parses the PDF with one LLM call, so the reply can take a minute. The file name must end in `.pdf`.

A link needs no header, so no secret goes into the command or the shell history. It allows one method on one path only (the GET of that one PDF, or the POST of that one import), for 5 minutes, and a PIN change of the account ends it; get a new link for each file. `url` uses the host of the MCP request; when a proxy changes that host, join `path` to the dashboard address. A proxy access log can record the link: it is valid for those 5 minutes only. The REST form is `POST /api/auth/download-link` with `resume_id` or `cover_letter_id`, and `POST /api/auth/upload-link` with `target`.

### Applying

Before you generate documents for a job, call `check_job_open`. It says if the posting is open and where the application goes:

| `apply_ats` | Meaning | `needs_account` |
|---|---|---|
| `taleo`, `workday`, `successfactors`, `icims` | The employer's applicant system | `true`: it usually asks you to create an account or sign in to it. Ask the user before you make one. |
| `greenhouse`, `lever`, `ashby`, `smartrecruiters`, `workable`, ... | The employer's applicant system | `false`: a form without an account |
| `linkedin_easy_apply` | LinkedIn's own form, the shortest path | `false`; `needs_linkedin_session` is `true` |
| `linkedin_offsite` | LinkedIn says "Apply on company website" and names that link only to a signed-in session | `null`; `needs_linkedin_session` is `true` |
| `board` | Another board's own form (Behance, Hollylist, Levels.fyi, ...) | `null` |
| `company_site` | An employer site with no known system | `null` |
| `null` | Only a board listing is known (Whatjobs, a LinkedIn page not read yet, ...) | `null` |

`needs_account` is about an account on the applicant system. `needs_linkedin_session` is a separate flag: you apply through LinkedIn signed in as the user. When `apply_ats` is null, `linkedin_offsite` or `company_site`, `apply_reason` says why, and you open `apply_link` in a browser to see the form before you generate documents.

A `linkedin_offsite` posting gets its employer link only from the LinkedIn lookup, which reads LinkedIn through a second ("mock") LinkedIn account, never the user's own. With no mock account set (Settings › LinkedIn), the lookup does not run and `apply_reason` says so. LinkedIn's public pages do not name the link.

The values come from the job's links and are stored on the job, so `list_jobs` filters on them without a check: `list_jobs(needs_account=false, open_state="open", fields="id,company,title,apply_ats,link")`. `apply_ats` takes a comma list, and `none` matches jobs with no known system. `open_state=open` keeps every job a check did not find closed (open, unknown, never checked). The check adds what only LinkedIn's page tells: Easy Apply marks the job `easy_apply`, "Apply on company website" stores `linkedin_offsite`. A 429 from LinkedIn is asked again up to 3 times; `open_state` stays `unknown` only when all of them fail.

Before you fill an application form, call `check_job_open` again if the last answer is old. After the submit, call `mark_job_applied`; when the submit did not reach the employer, `delete_application` removes that application, and `update_jobs` sets the job status if `saved` is wrong. Later steps go on the application: `update_application` for the status and notes, `add_interview` for each round, and `get_interview_prep` before a round.

## What stays in the dashboard

These need the dashboard on purpose:

| Item | Reason |
|---|---|
| The API token (Settings › Accounts) | A header client needs it before it can call a tool (claude.ai signs in with OAuth instead) |
| Install-wide (owner-only) settings, section policies, runner logins | A member's `update_settings` is refused for them (403); `get_settings` shows them as not `editable` |
| Accounts, PINs, account export | They change who can sign in, or produce a zip of all account data |
| LinkedIn session, Gmail connection | They need a sign-in in a browser |
| The visual resume and letter editor, template preview, Word export | A layout is checked by eye. `get_pdf_link` gives the final PDF |
| Charts and LLM cost statistics | They are charts. `get_stats` and `list_run_history` give the counts |

## Notes

- The transport is streamable HTTP, stateless, with JSON replies. The path is under `/api/`, so a reverse proxy that already passes `/api/*` needs no change for it. The bundled Caddy sends `/.well-known/oauth-*` to the backend, which serves the OAuth metadata of `/api/mcp` ([CONNECTOR.md](CONNECTOR.md)). The old connector endpoint `/mcp` is gone: a client set up with it must use `/api/mcp`.
- The server needs the `mcp` Python package, which is part of the backend image. After an upgrade from source, rebuild the backend image. Until then the backend starts without the MCP server and writes `MCP server is off` to its log.
