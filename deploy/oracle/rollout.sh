#!/usr/bin/env bash
# Ask Dokploy to deploy one stack, wait until the site runs the expected commit, then check it.
# Usage: rollout.sh <site url> <Dokploy app name> <commit>      env: DOKPLOY_URL, DOKPLOY_API_KEY
set -euo pipefail
site=${1%/} app=$2 commit=$3
compose=$(curl -fsS --retry 3 "${DOKPLOY_URL%/}/api/compose.search?appName=$app" -H "x-api-key: $DOKPLOY_API_KEY" \
  | jq -r --arg app "$app" '[.. | objects | select(.appName? == $app) | .composeId // empty][0] // empty')
[ -n "$compose" ] || { echo "::error::Dokploy has no service $app"; exit 1; }

curl -fsS --retry 3 -X POST "${DOKPLOY_URL%/}/api/compose.deploy" \
  -H "x-api-key: $DOKPLOY_API_KEY" -H 'Content-Type: application/json' \
  -d "{\"composeId\":\"$compose\"}" >/dev/null

running=
for _ in $(seq 90); do
  running=$(curl -fsS -m 100 "$site/health" 2>/dev/null | jq -r '.commit // empty' 2>/dev/null || true)
  [ "$running" = "$commit" ] && break
  sleep 10
done
[ "$running" = "$commit" ] || { echo "::error::$site runs '${running:-nothing}', expected $commit"; exit 1; }

"$(dirname "$0")/smoke.sh" "$site"
