#!/bin/sh
# Compressed dump before each deploy; the newest 5 stay. Restore: pg_restore --clean --if-exists -d jobnavigator <file>
set -eu
PGPASSWORD=$(cat "$POSTGRES_PASSWORD_FILE"); export PGPASSWORD
if [ "$(psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "select to_regclass('public.settings') is null")" = t ]; then
  echo "empty database, nothing to back up"; exit 0
fi
out="/dumps/predeploy_$(date +%Y%m%d_%H%M%S).dump"
pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc -f "$out.part"
mv "$out.part" "$out"
ls -1 /dumps/predeploy_*.dump | sort -r | tail -n +6 | xargs -r rm --
echo "backup ready: $out ($(du -h "$out" | cut -f1))"
