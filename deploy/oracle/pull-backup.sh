#!/usr/bin/env bash
# Off-server copy of the newest nightly database dump. Runs on another machine with SSH to the
# server, for example daily from a timer: pull-backup.sh <folder>. The newest 14 copies stay.
# The dumps hold secrets: keep the folder private.
set -euo pipefail
to=${1:?name the folder for the copies}
NEW=${NEW:-oracle-gigaserver-usa}
from=${FROM:-/home/ubuntu/docker/JobNavigator/production/backups}

umask 077; mkdir -p "$to"
name=$(ssh -T "$NEW" "sudo ls -1 '$from' | grep -E '^jobnavigator_[0-9_]+\.sql\$' | sort | tail -1")
[ -n "$name" ] || { echo "no nightly dump in $from"; exit 1; }
# The server makes one a day; an old newest dump means that it stopped.
[ -n "$(ssh -T "$NEW" "sudo find '$from/$name' -mmin -1560")" ] || { echo "the newest dump is older than 26 hours: $name"; exit 1; }
[ ! -s "$to/$name.gz" ] || { echo "already here: $name.gz"; exit 0; }
ssh -T "$NEW" "sudo gzip -c '$from/$name'" > "$to/$name.gz.part"
gzip -t "$to/$name.gz.part"
# A dump that was cut off lacks its closing line.
gzip -dc "$to/$name.gz.part" | tail -n 5 | grep -q 'PostgreSQL database dump complete' || { echo "$name is incomplete"; exit 1; }
mv "$to/$name.gz.part" "$to/$name.gz"
ls -1 "$to"/jobnavigator_*.sql.gz | sort -r | tail -n +15 | while read -r old; do rm -- "$old"; done
echo "copied $name.gz ($(du -h "$to/$name.gz" | cut -f1))"
