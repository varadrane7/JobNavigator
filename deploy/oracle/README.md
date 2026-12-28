# Oracle server, deployed by Dokploy

Two copies of the same stack (`compose.yml`), each with its own database and data folder:

- **staging** runs the newest `main` on a scrubbed copy of the live data. Its scheduler is off.
- **production** is the live site.

```
push to main ─ CI ─ build images ─ staging ─ checks
                                      │
                 tag live-* on that commit
                                      │
                    same images ─ production ─ checks ─ failed: the version before goes back
```

Production is one backend, replaced in place, not two behind a switch: the scheduler and the database
migrations run inside the backend, so two on one database would scrape, email and migrate twice.
Caddy holds requests while the backend is replaced. In the rehearsal the longest wait was 24 s, most of
it the backup, and no request failed.

## Dokploy

One Compose service per stack: this repository, branch `main`, compose path
`deploy/oracle/compose.yml`, **Create .env file** on, **Autodeploy** off (the workflows deploy). Domain: service
`caddy`, port 80. Environment:

| Variable | production | staging |
|---|---|---|
| `JN_NAME` | `jn-prod` | `jn-staging` |
| `JN_IMAGE_TAG` | `production` | `staging` |
| `JN_DATA_DIR` | absolute folder | another absolute folder |
| `POSTGRES_PASSWORD` | new, letters and digits | another one |
| `JN_SCHEDULER_DISABLED` | `0` | `1` |
| `JN_RUNNER_MANAGEMENT` | `1` | `0` |
| Telegram, Gmail, SMTP, OIDC | from the old `.env` | leave out |

`JN_DATA_DIR` holds `pgdata`, `backups/predeploy`, `linkedin_api`, `fonts/ats` and `fonts/clean`.
The fonts are not in git; copy them, or the résumé PDFs change their look.

## GitHub

Variables: `DEPLOY_ENABLED` (`true` switches both workflows on), `DEPLOY_ARCH` (`arm64` or `amd64`),
`DOKPLOY_URL`, `STAGING_URL`, `PRODUCTION_URL`, `STAGING_COMPOSE_ID`, `PRODUCTION_COMPOSE_ID`.
Secret: `DOKPLOY_API_KEY`.

## Backups and going back

- Each deploy first writes `backups/predeploy/predeploy_<time>.dump`; the newest 5 stay. The nightly
  dump of the app goes to `backups/`.
- If that backup fails, the new backend does not start, and the old one is already gone: the site is
  down until the cause (usually a full disk) is fixed and the stack is deployed again.
- An older version: `retag.sh sha-<commit> production`, then deploy in Dokploy. This changes the
  code only. A migration stays; restore the dump if the older code cannot read the database.

## Refresh staging

Stop the staging backend, restore a dump with `pg_restore --clean --if-exists --no-owner`, run
`staging-scrub.sql`, start it. Never start it on an unscrubbed copy.
