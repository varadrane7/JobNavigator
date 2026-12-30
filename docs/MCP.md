# MCP server

JobNavigator has one MCP server, at `<dashboard>/api/mcp`. An MCP client, for example Claude Code, can work a job search through it: the job feed, applications and interviews, résumés, the people to reach out to, LinkedIn hiring posts, email drafts and threads, and the queues of the outreach and email agents (see [CONNECTOR.md](CONNECTOR.md)). claude.ai connects with OAuth (no header to paste); Claude Code and other clients use headers or a connector token. Setup and administration stay in the dashboard ([list](#what-stays-in-the-dashboard)).

It has two tools: `read` only looks things up, and `execute` changes data. An MCP client asks before it calls a tool that is not read-only.

## Authentication

There are two ways in. Both give the tools of one account only.

### claude.ai (OAuth)

In claude.ai: Settings › Connectors › **Add custom connector**, URL `https://your-host/api/mcp`. claude.ai finds the sign-in itself (`/.well-known/oauth-protected-resource/api/mcp`, see [CONNECTOR.md](CONNECTOR.md)). Click **Connect**: a JobNavigator page opens in a browser that is signed in to the dashboard (sign in there first, with SSO or the password). It names the account and asks for approval. Tick **Also let it make changes** for the ops that change data; without the tick the connection can only read, and such an op answers "This connection can only read". Disconnect every client at once in Settings › Connector.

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

Then ask Claude Code, for example: "Who should I follow up with today?"

## New profile

For a new person on an install with single sign-on:

1. **Authentik user.** The administrator adds the user in Authentik and gives them access to the JobNavigator application.
2. **Sign in.** The person opens the dashboard and signs in with Authentik. The first sign-in makes their profile. Another person's data is never shown.
3. **AI provider.** In Settings › Models they choose a provider and add their own key or login. The owner's is not used, unless the owner sets their Models section to Inherit.
4. **Connector.** They connect their agent (claude.ai, Claude Code, Antigravity) as above, with changes allowed.
5. **Ask the agent.** For example: "Run setup_status, then fill in my profile and add searches and companies for backend jobs in Boston."

The résumé file is added on the Résumés screen. Today shows a **Finish setup** card until the profile has an AI provider, a résumé and a search.

## Tools

The server lists two tools. An op is one thing to do, with a name and arguments; both tools take a list of them.

| Tool | Arguments | Does |
|---|---|---|
| `read` | `calls` | Runs ops that only look things up |
| `execute` | `calls`, `agent` | Runs any op, those that change data included |

`calls` has 1 to 20 items `{"op": name, "args": {...}}`. They run in order, and the reply is a list in the same order: `{"op", "result"}` or `{"op", "error"}`.

```json
{"agent": "muse", "calls": [
  {"op": "add_lead", "args": {"name": "Jane Doe", "company": "Acme", "linkedin_url": "https://www.linkedin.com/in/jane-doe-example"}},
  {"op": "update_lead", "args": {"lead_id": "$0.id", "status": "requested"}}
]}
```

- **References.** A string argument that is only `$N.path` takes a value from the result of call N of the same batch (counted from 0): `$0.id`, `$1.leads.0.id`. It also works inside a list or an object. Text such as `$1.5M` stays text.
- **Errors.** A failed call does not stop the others. A call that references a failed call is skipped, with an error that says so. Only a bad `calls` list fails the whole request.
- **`agent`** goes into every op that has an `agent` argument, unless the call gives its own.
- **`help`** is an op of both tools: `{"op": "help", "args": {"op": "add_lead"}}` gives the full description and argument schema of an op (a comma list gives several); without `op` it lists all ops with their arguments.
- **Empty fields** are left out of the results of most ops.
- **A read-only connection** can call `execute`, but each op that changes data answers "This connection can only read".
- **No op sends an email.** Drafts wait until the user taps Send in the dashboard or Telegram.

[agents/SKILL.md](agents/SKILL.md) teaches an agent to use the two tools.

### Ops of `read`

| Op | Gives |
|---|---|
| `overview` | Whole search at a glance |
| `insights` | What gets replies |
| `patterns` | Rejection and reply patterns |
| `journal` | Dated notes of the search |
| `list_applications` | Applications, latest first |
| `get_application` | One in full, with interviews |
| `search_jobs` | Jobs, best fit first |
| `apply_queue` | Jobs to apply to, with links |
| `get_job` | One posting (id or number) |
| `today` | Jobs picked to apply today |
| `list_resumes` | Base résumés, or tailored copies |
| `get_resume` | One résumé as text |
| `get_profile` | Who the user is, for drafts |
| `list_leads` | People, best first |
| `get_lead` | One person in full |
| `email_candidates` | Likely work emails of a person |
| `list_asks` | Asks waiting for the user |
| `muse_queue` | LinkedIn work, in order |
| `list_hiring_posts` | LinkedIn hiring posts, newest first |
| `list_stories` | STAR stories |
| `get_story` | One STAR story in full |
| `story_gaps` | Themes with no story yet |
| `duet_queue` | Email and scheduling work, in order |
| `list_emails` | Tracked email threads |
| `history` | Outreach done, per day |
| `list_quarantine` | Flagged profiles |
| `setup_status` | What a new profile lacks, each with the next step |
| `list_searches` | Job searches: source, term, place, active, last run and its error |
| `list_companies` | Watched companies: pages, active, last run and its error |
| `scrape_log` | Recent scrape runs with errors, failed boards included (`source`, `errors_only`), and what keeps failing |
| `run_history` | Background runs with errors (`failed_only`) |
| `get_run` | State of a background run |
| `get_interview_prep` | Role, résumé sent, posting |
| `get_pdf_link` | 5-minute PDF download link |

### Ops that need `execute`

| Op | Does |
|---|---|
| `resume_link` | Public link to a résumé PDF |
| `update_lead` | Record a step or draft |
| `add_lead` | Log a person |
| `set_everify` | Record a company's E-Verify |
| `log_note` | Journal note or check-in |
| `update_application` | Status, note, next step |
| `ask_varad` | Ask what only the user can do |
| `resolve_ask` | Close or snooze an ask |
| `add_hiring_post` | Save a hiring post |
| `update_hiring_post` | Change a hiring post |
| `upsert_story` | Save a story the user told |
| `draft_email` | Email draft for the user to send |
| `update_draft` | Edit a waiting draft |
| `tailor_resume` | Résumé for a job, post or text |
| `log_email` | Track an email thread |
| `quarantine` | Flag or clear a scam profile |
| `handoff` | Pass work to muse or duet |
| `complete_task` | Close a queue task or handoff |
| `add_search` | Add a job search. An Apify search costs money, so it starts paused |
| `update_search` | Pause, resume or change a search |
| `add_company` | Watch a company's career page |
| `update_company` | Pause, resume or change a company |
| `update_profile` | Set profile fields: contact, work authorization, preferences, résumé content, networking. Fields that are not named stay |
| `add_job` | Add a job by hand |
| `mark_job_applied` | Record a sent application |
| `check_job_open` | Still open, and where to apply |
| `add_interview` | Add an interview round |
| `update_interview` | Change an interview round |

The ops are the connector registry (`backend/connector/tools.py`) plus eighteen that call the REST API directly (`backend/connector/ops.py`). Each op is one in-process request with your own credentials, checked by the same middleware as any API call.

### Old tool names

Before the two tools, each op was a tool of its own. An op that still exists can also be called as a tool under its own name, so that old schedules keep working. These names are not listed. Two more names are aliases of an op with a new name; they work as tools and as ops:

| Alias | Runs | Differences |
|---|---|---|
| `complete_outreach` | `complete_task` | None |
| `list_jobs` | `search_jobs` | `title_search` (else a single `company`) becomes `query`, `min_score` becomes `min_fit`, `sort_by=score` sorts by fit and any other value by newest. `limit` and `offset` page through the first 50 rows; a page after them is empty. The rows are those of `search_jobs` |

An argument that the new op does not have never fails a call to an alias: it is dropped, and the reply names it in `ignored_args`. A dropped filter means that the reply can have more rows than the caller asked for.

These old tools are no longer on the MCP server, and stay in the dashboard and the REST API: settings, scrape control, runner and model administration, credentials, Telegram setup, bulk and delete actions, cover letters, résumé editing.

### Activity log

Each `tools/call` request writes one activity-log row of type `mcp` with `agent`, `ops`, `errors`, `chars_out` and `ms`, so the activity log shows what the agents do and how much text they read.

### Files

An MCP reply cannot write a file on your computer. For a PDF, call `get_pdf_link` (`resume_id`, `cover_letter_id` or both for one link each) and run `curl -fsSLOJ -w '%{filename_effective}\n' '<url>'`. The file gets the name that the dashboard gives it, and curl prints that name; it does not overwrite a file of the same name.

The link needs no header, so no secret goes into the command or the shell history. It opens that one PDF only, for 5 minutes, and a PIN change of the account ends it. `url` uses the host of the MCP request; when a proxy changes that host, join `path` to the dashboard address. For a lasting public link, use `resume_link`.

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

The values come from the job's links and are stored on the job. The check adds what only LinkedIn's page tells: Easy Apply marks the job `easy_apply`, "Apply on company website" stores `linkedin_offsite`. A 429 from LinkedIn is asked again up to 3 times; `open_state` stays `unknown` only when all of them fail.

Before you fill an application form, call `check_job_open` again if the last answer is old. After the submit, call `mark_job_applied`. Later steps go on the application: `update_application` for the status and notes, `add_interview` for each round, and `get_interview_prep` before a round. To undo an application that was recorded by mistake, use the dashboard.

## What stays in the dashboard

These need the dashboard on purpose:

| Item | Reason |
|---|---|
| The API token (Settings › Accounts) | A header client needs it before it can call a tool (claude.ai signs in with OAuth instead) |
| Settings, starting a scrape, runners and their logins | An agent working the search does not need them, and each op it can see costs it context |
| Demographics, compensation, saved answers and projects of the profile | `update_profile` does not take them |
| Deleting and bulk changes | There is no undo. An agent can pause a search or a company |
| Accounts, PINs, account export | They change who can sign in, or produce a zip of all account data |
| LinkedIn session, Gmail connection | They need a sign-in in a browser |
| The resume and letter editor, template preview, Word export | A layout is checked by eye. `get_pdf_link` gives the final PDF |
| Charts and LLM cost statistics | They are charts. `overview` and `insights` give the counts |

## Notes

- The transport is streamable HTTP, stateless, with JSON replies. The path is under `/api/`, so a reverse proxy that already passes `/api/*` needs no change for it. The bundled Caddy sends `/.well-known/oauth-*` to the backend, which serves the OAuth metadata of `/api/mcp` ([CONNECTOR.md](CONNECTOR.md)). The old connector endpoint `/mcp` is gone: a client set up with it must use `/api/mcp`.
- The server needs the `mcp` Python package, which is part of the backend image. After an upgrade from source, rebuild the backend image. Until then the backend starts without the MCP server and writes `MCP server is off` to its log.
