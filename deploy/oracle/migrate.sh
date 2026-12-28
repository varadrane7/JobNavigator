#!/usr/bin/env bash
# Move JobNavigator from the old machine to the server. Runs on a third machine that has SSH to both;
# everything goes through the two SSH connections, nothing is stored or printed on the way.
#
#   migrate.sh prepare  <staging|production>            folders, secrets, fonts (before the first deploy)
#   migrate.sh copy     <staging|production> <project>  database and logins (after the first deploy)
#   migrate.sh freeze-old | thaw-old                    the old scheduler off or on, so that only one runs.
#                                                       The old site keeps serving: résumé links stay open.
#
# <project> is the name Dokploy shows under the service title.
set -euo pipefail
OLD=${OLD:-couch-gaming}
NEW=${NEW:-oracle-gigaserver-usa}
OLD_DIR=${OLD_DIR:-/home/varadrane7/coding/personal/JobNavigator}
NEW_ROOT=${NEW_ROOT:-/home/ubuntu/docker/JobNavigator}
HERE=$(cd "$(dirname "$0")" && pwd)

old() { ssh -T "$OLD" "$@"; }
new() { ssh -T "$NEW" "$@"; }
step=${1:?see the header}; stack=${2:-}
case $step in prepare|copy)
  case $stack in staging|production) ;; *) echo "say staging or production"; exit 2;; esac ;;
esac
dir=$NEW_ROOT/$stack

prepare() {
  new "set -e; sudo test ! -e '$dir/secrets' || { echo '$dir already has secrets, nothing changed'; exit 1; }
    umask 077; mkdir -p '$dir/secrets' '$dir/backups/predeploy' '$dir/linkedin_api' '$dir/fonts'
    pw=\$(openssl rand -hex 24)
    printf %s \"\$pw\" > '$dir/secrets/postgres_password'
    printf \"DATABASE_URL='postgresql://jobnavigator:%s@db:5432/jobnavigator'\\n\" \"\$pw\" > '$dir/secrets/app.env'"
  # Staging gets the first dashboard key only: no Telegram, mail or sign-in secrets.
  keep='INITIAL_API_KEY'
  [ "$stack" = production ] && keep='INITIAL_API_KEY|TELEGRAM_BOT_TOKEN|GMAIL_[A-Z_]+|OIDC_[A-Z_]+|SMTP_[A-Z_]+|IMAP_[A-Z_]+|SENT_FOLDER|CLAUDE_CODE_OAUTH_TOKEN|ANTHROPIC_API_KEY|JN_TELEMETRY'
  # The values as Compose passes them to the old backend, quoted for a shell.
  old "docker exec -i jobnavigator-backend-1 env KEEP='$keep' python -" <<'PY' | new "cat >> '$dir/secrets/app.env'"
import os, re, shlex
for k, v in sorted(os.environ.items()):
    if re.fullmatch(os.environ["KEEP"], k) and v:
        print(f"{k}={shlex.quote(v)}")
PY
  old "tar -C '$OLD_DIR/backend/resume_templates' -cf - ats/fonts clean/fonts" \
    | new "tar -C '$dir/fonts' -xf - && cd '$dir/fonts' && for t in ats clean; do mv \$t/fonts/* \$t/ && rmdir \$t/fonts; done && chmod -R a+rX ."
  # The Postgres image reads its password as user 70, the backend reads app.env as root.
  new "sudo chown 70:70 '$dir/secrets/postgres_password' && sudo chmod 400 '$dir/secrets/postgres_password'
    sudo chown root:root '$dir/secrets/app.env' && sudo chmod 600 '$dir/secrets/app.env'
    echo \"ready: $dir, \$(sudo grep -c = '$dir/secrets/app.env') values in app.env\""
}

SQL="psql -v ON_ERROR_STOP=1 -qAt -U jobnavigator"
counts() { # row count of every table; stdin is the shell command prefix
  cat <<'Q'
select format('select %L, count(*) from public.%I;', tablename, tablename) from pg_tables where schemaname='public' order by tablename \gexec
Q
}

copy() {
  project=${3:?name the Dokploy project}
  [ "$stack" != staging ] || [ -s "$HERE/staging-scrub.sql" ] || { echo "staging-scrub.sql is missing, nothing changed"; exit 1; }
  c() { new "sudo docker ps -aq --filter label=com.docker.compose.project=$project --filter label=com.docker.compose.service=$1 --filter label=com.docker.compose.oneoff=False"; }
  db=$(c db); be=$(c backend)
  [ -n "$db" ] && [ -n "$be" ] || { echo "no db or backend container in $project: deploy it once first"; exit 1; }
  new "sudo docker inspect -f '{{range .Mounts}}{{println .Source}}{{end}}' $db" | grep -qxF "$dir/pgdata" \
    || { echo "$project does not keep its database in $dir: wrong project for $stack, nothing changed"; exit 1; }
  if [ "$stack" = production ] && ! old "docker exec jobnavigator-backend-1 printenv JN_SCHEDULER_DISABLED" | grep -qx 1; then
    echo "the old scheduler still runs: migrate.sh freeze-old first"; exit 1
  fi
  tmp=$(mktemp -d); 
  trap 'rm -rf "$tmp"; new "sudo docker exec $db $SQL -d postgres -c \"drop database if exists jobnavigator_incoming with (force)\"" 2>/dev/null || true' EXIT

  # Into a database the app does not open. It gets the real name only when it is complete and,
  # for staging, scrubbed; a failure on the way leaves the stack as it was.
  in=jobnavigator_incoming
  counts | old "docker exec -i jobnavigator-db-1 $SQL -d jobnavigator" > "$tmp/old"
  new "sudo docker exec $db $SQL -d postgres -c 'drop database if exists $in with (force)' -c 'create database $in'"
  old "docker exec jobnavigator-db-1 pg_dump -U jobnavigator -d jobnavigator -Fc" \
    | new "sudo docker exec -i $db pg_restore -U jobnavigator -d $in --no-owner --exit-on-error"
  counts | new "sudo docker exec -i $db $SQL -d $in" > "$tmp/new"
  if ! diff "$tmp/old" "$tmp/new" > "$tmp/diff"; then
    cat "$tmp/diff"
    # The old site still answers visitors, so its click and log tables may grow during the copy.
    if [ "$stack" = production ] && grep '^[<>]' "$tmp/diff" | grep -qvE '^[<>] (tracer_click_events|activity_log_v2|job_runs|llm_call_log)\|'; then
      echo "ROW COUNTS DIFFER, nothing put in place"; exit 1
    fi
    echo "(only small differences from the site working during the copy)"
  else
    echo "row counts equal in $(wc -l < "$tmp/old") tables"
  fi

  if [ "$stack" = staging ]; then
    new "sudo docker exec -i $db $SQL -1 -d $in" < "$HERE/staging-scrub.sql"
  else
    # No Nord proxy; the model server on the old machine is reached through WireGuard.
    new "sudo docker exec -i $db $SQL -1 -d $in" <<'Q'
update settings set value = '' where key = 'proxy_url';
update settings set value = replace(value, '//192.168.1.250:', '//10.8.0.8:') where key in ('llm_local_base_url', 'lmstudio_base_url');
Q
  fi
  new "set -e; sudo docker stop $be >/dev/null
    sudo docker exec $db $SQL -d postgres -c 'drop database if exists jobnavigator with (force)' -c 'alter database $in rename to jobnavigator'"
  if [ "$stack" = production ]; then
    old "docker run --rm --volumes-from jobnavigator-backend-1:ro postgres:16-alpine tar -C /root -cf - .linkedin_api .codex .gemini .claude-accounts" \
      | new "sudo docker run --rm -i --volumes-from $be postgres:16-alpine tar -C /root -xf -"
    old "cd '$OLD_DIR/backups' && gzip -c \"\$(ls -1 jobnavigator_*.sql | tail -1)\"" | new "cat > '$dir/backups/last_nightly_from_old_machine.sql.gz'"
  fi
  new "sudo docker start $be >/dev/null
    for i in \$(seq 60); do [ \"\$(sudo docker inspect -f '{{.State.Health.Status}}' $be)\" = healthy ] && { echo 'new backend healthy'; exit 0; }; sleep 5; done
    echo 'new backend is not healthy'; sudo docker logs --tail 40 $be; exit 1"
}

case $step in
  prepare) prepare ;;
  copy) copy "$@" ;;
  freeze-old) old "cd '$OLD_DIR' && { grep -qx JN_SCHEDULER_DISABLED=1 .env || printf '\\nJN_SCHEDULER_DISABLED=1\\n' >> .env; } && docker compose up -d --no-deps backend" ;;
  thaw-old) old "cd '$OLD_DIR' && sed -i '/^JN_SCHEDULER_DISABLED=1$/d' .env && docker compose up -d --no-deps backend" ;;
  *) echo "unknown step $step"; exit 2 ;;
esac
