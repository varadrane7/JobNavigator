# Hiring posts

JobNavigator keeps fresh LinkedIn "we're hiring" posts so you can email the poster
directly, before the post fills up. The tactic: a post under a day old with under 100 likes,
answered with a short email (under five lines) to the poster, not a DM and not the form.

JobNavigator does **not** search LinkedIn for these posts and does **not** write the summary.
An outside agent does both and sends each post in, through either:

- the REST API: `POST /api/hiring-posts` (or `/api/hiring-posts/batch` for up to 50), or
- the connector (MCP): the op `add_hiring_post`, which needs a **Read + update** token.

Both paths take the same fields, apply the same checks and give the same errors
(`backend/hiring_posts.py`). The screen shows the post's text, the agent's summary, the poster,
the email if one was found, and whether the post is inside the 1-day / 100-like target.

## Fields

Only `post_url` and `text` are required. Send everything else you have.

| Field | Type | Required | What to send |
| --- | --- | --- | --- |
| `post_url` | string (URL) | **yes** | The post's own link, e.g. `https://www.linkedin.com/posts/jane-doe_hiring-activity-7263…` or `https://www.linkedin.com/feed/update/urn:li:activity:7263…`. The query string and a trailing slash are dropped. It identifies the post: sending the same URL again **updates** that post (likes, email, summary) instead of adding a copy. |
| `text` | string, ≤ 20 000 chars | **yes** | The post's full text, as written. Not a summary. |
| `summary` | string, ≤ 2 000 chars | no | Your own short summary, 2–4 sentences: who is hiring, for what, where, and anything that matters for an email (stack, seniority, visa, remote). |
| `author_name` | string | expected | The poster's name as shown on the post. |
| `author_title` | string | no | The poster's headline, e.g. `Founder & CEO at Acme`. |
| `author_url` | string (URL) | no | The poster's LinkedIn profile link. |
| `author_degree` | 1, 2 or 3 | no | How far the poster is in your LinkedIn network. |
| `company` | string | expected | The company that is hiring. Leave it out when the post names none. |
| `job_id` | string | no | The stored job the post is about (its id or number), when there is one. |
| `email` | string | no | The poster's email, if you found one (in the post, on the company site, or a pattern you verified). Leave it out rather than guess. |
| `roles` | list of strings | no | Role titles the post hires for. A comma-separated string is accepted too. |
| `location` | string | no | Where the roles are, e.g. `Remote (US)`, `Bangalore`. |
| `posted_at` | ISO 8601 date-time | one of these two | When the post went up, e.g. `2026-11-18T09:30:00Z`. No time zone means UTC. Not in the future. |
| `posted_hours_ago` | number ≥ 0 | one of these two | Alternative to `posted_at`: the age LinkedIn shows (`5h` → `5`, `1d` → `24`). Turned into `posted_at` at the time of the call. Without either, the post's age shows as unknown. |
| `likes` | integer ≥ 0 | no | Reaction count when you saw it. Under 100 is the target. |
| `comments` | integer ≥ 0 | no | Comment count when you saw it. |
| `status` | `new` \| `emailed` \| `skipped` | no | Defaults to `new`. Agents adding posts should leave it out; the user sets it on the screen. On a re-send, the stored status is kept unless you send one. |
| `agent` | string | no | Your name, shown on the card, e.g. `post-finder`. |

Unknown fields are refused (422) so a typo does not vanish silently.

**The 1-day and 100-like limits are a target, not a filter.** A post outside them is stored and
shown with a warning tag. Every answer carries `checks`:

```json
"checks": {"age_hours": 5.0, "under_a_day": true, "under_100_likes": true}
```

`null` in `checks` means not known (no date, or no like count sent).

A post whose author is quarantined (see [CONNECTOR.md](CONNECTOR.md)) is refused, on both paths.

Every answer also has `resume_id` and `resume_state` (`ready`, `making`, `failed`, `none`): the
résumé made for the post, below.

## A résumé for the post

A post often has no job behind it and names no company. `draft_email` with its `post_id` starts a
tailored résumé from the post's own text: the base is the one of the lane the text reads as, and the
copy is named after the company, or the poster when there is none (`Backend → Jane Doe`, downloaded as
`<Name>_Resume_JaneDoe.pdf`). `{resume_link}` in the email becomes its public link when the user sends.
`tailor_resume` with `post_id`, or `POST /api/resumes/pick-tailor` with `{"post_id": "..."}` (or
`{"text", "label"}`), makes it without an email. It is made once per post. A post with a `job_id` uses
that job's résumé instead.

Sending the email marks the post `emailed`.

## REST API

Auth is the dashboard's, two headers:

- `X-API-Key`: the install key (Settings).
- `X-Account-Token`: which account the posts belong to. Make it in **Settings › Accounts**
  while signed in to that account (API token button; `POST /api/accounts/{id}/api-token`).
  It lasts a year. With more than one account, a call without it answers `401 account_required`. Field descriptions are also in the OpenAPI
schema at `/docs` (model `HiringPostIn`).

```sh
curl -X POST https://jobs.example.com/api/hiring-posts \
  -H "X-API-Key: $JN_KEY" -H "X-Account-Token: $JN_ACCOUNT_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "post_url": "https://www.linkedin.com/posts/jane-doe_hiring-backend-activity-7263000000000000000-abcd",
    "text": "We are hiring! Acme (YC W26) is looking for a founding backend engineer...",
    "summary": "Acme, a YC W26 fintech, wants a founding backend engineer (Python, Postgres), remote US.",
    "author_name": "Jane Doe", "author_title": "Co-founder & CTO at Acme",
    "author_url": "https://www.linkedin.com/in/jane-doe", "company": "Acme",
    "email": "jane@acme.dev", "roles": ["Founding Backend Engineer"], "location": "Remote (US)",
    "posted_hours_ago": 5, "likes": 42, "comments": 7, "agent": "post-finder"
  }'
```

| Call | Does |
| --- | --- |
| `POST /api/hiring-posts` | Add one post, or update it if `post_url` is already stored. Answers the post with `created: true/false`. |
| `POST /api/hiring-posts/batch` | Body `{"posts": [ … up to 50 … ]}`. Each post is saved on its own; answers `{saved, created, errors: [{index, post_url, error}], posts}`. |
| `GET /api/hiring-posts` | Newest first. Query: `status` (comma-separated), `q` (company, poster or text), `fresh=true` (under a day old), `since_hours`, `limit` (≤ 200), `offset`. Answers `{total, counts, limits, posts}`. |
| `GET /api/hiring-posts/{id}` | One post. |
| `PATCH /api/hiring-posts/{id}` | Change any field; here a blank clears it (except `post_url` and `text`). |
| `DELETE /api/hiring-posts/{id}` | Remove a post. |

Errors are `422` with `{"detail": "<what was wrong>"}`, e.g. `posted_at must be an ISO 8601
date-time like 2026-11-18T09:30:00Z, got 'yesterday'`.

## Connector (MCP)

| Op | Access | Does |
| --- | --- | --- |
| `add_hiring_post` | update | Same fields and rules as `POST /api/hiring-posts`. Answers the post; `already_stored: true` when the URL was there already. |
| `list_hiring_posts` | read | Short rows newest first. `fresh`, `status`, `query`, `since_hours`, `limit`. |
| `update_hiring_post` | update | `post_id` plus any field, e.g. `status: "emailed"` after the user really wrote. |

## Notes for the agent that finds posts

- One post per call (or a batch). Re-sending is safe: it refreshes likes and fills fields
  that were missing; a blank never wipes a stored value.
- Send the real text. The user reads it on the screen before writing.
- Do not set `status`; do not mark anything `emailed` unless the user really sent the email.
