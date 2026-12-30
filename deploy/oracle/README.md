# Oracle server, deployed by Dokploy

Two copies of the same stack (`compose.yml`), each with its own database and data folder:

- **staging** runs the newest `main` on a scrubbed copy of the live data. Its scheduler is off. A push
  to `main` starts it and a successful release stops it, so a stopped staging is normal.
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
The runner manager pulls the CLI runner images after it restarts and replaces each runner once it is idle.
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
| `JN_SCHEDULER_DISABLED` | `0` | `1` |
| `JN_RUNNER_MANAGEMENT` | `1` | `0` |

`JN_DATA_DIR/secrets` holds `postgres_password` and `app.env`, both mode 600. `app.env` is read by a shell:
`NAME='value'` lines, with `DATABASE_URL` and, in production only, the Telegram, Gmail, SMTP, OIDC and
Claude values. For a script in the container, load it first: `sh -c 'set -a; . /run/jn/app.env; python ...'`.

`JN_DATA_DIR` also holds `pgdata`, `backups/predeploy`, `linkedin_api`, `fonts/ats` and `fonts/clean`.
The fonts are not in git; copy them, or the résumé PDFs change their look.

## GitHub

Variables: `DEPLOY_ENABLED` (`true` switches both workflows on), `DEPLOY_ARCH` (`arm64` or `amd64`),
`DOKPLOY_URL`, `STAGING_URL`, `PRODUCTION_URL`, `STAGING_APP`, `PRODUCTION_APP` (the names Dokploy shows under the service titles).
Secret: `DOKPLOY_API_KEY`.

To prove the rollback, set the variable `ROLLBACK_DRILL` to `true`, tag a new commit, and delete the
variable afterwards: the new version goes live, the run fails on purpose, and the old one comes back.

## Backups and going back

- Each deploy first writes `backups/predeploy/predeploy_<time>.dump`; the newest 5 stay. The nightly
  dump of the app goes to `backups/`; the newest 5 stay there too.
- If that backup fails, the new backend does not start, and the old one is already gone: the site is
  down until the cause (usually a full disk) is fixed and the stack is deployed again.
- An older version: `retag.sh sha-<commit> production`, then deploy in Dokploy. This changes the
  code only. A migration stays; restore the dump if the older code cannot read the database.

All dumps are on this server only. There is no copy on another machine: a lost server disk loses them too.

## Refresh staging

Stop the staging backend, restore a dump with `pg_restore --clean --if-exists --no-owner`, run
`staging-scrub.sql`, start it. Never start it on an unscrubbed copy.

## Move from the old machine

`migrate.sh` runs on a machine with SSH to both. The old site answers visitors until the last step.

1. `prepare staging`, deploy staging, `copy staging <app>`, check it.
2. `prepare production`, deploy production with `JN_SCHEDULER_DISABLED=1` and no domain.
3. `freeze-old`, `copy production <app>`.
4. Dokploy: move the domain to the new service, set `JN_SCHEDULER_DISABLED=0`, deploy.
5. Back: move the domain back, `thaw-old`. What was written on the new site since step 4 stays there.
