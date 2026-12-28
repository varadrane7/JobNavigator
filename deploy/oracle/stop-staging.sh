#!/usr/bin/env bash
# Stop the staging stack after a release; the next push to main starts it again. Its data stays.
# Usage: stop-staging.sh <site url> <Dokploy app name> <released commit>      env: DOKPLOY_URL, DOKPLOY_API_KEY
set -euo pipefail
site=${1%/} app=$2 commit=$3
running=$(curl -fsS -m 30 "$site/health" | jq -r '.commit // empty')
[ "$running" = "$commit" ] || { echo "staging already runs '$running': left on"; exit 0; }
compose=$(curl -fsS --retry 3 "${DOKPLOY_URL%/}/api/compose.search?appName=$app" -H "x-api-key: $DOKPLOY_API_KEY" \
  | jq -r --arg app "$app" '[.. | objects | select(.appName? == $app) | .composeId // empty][0] // empty')
[ -n "$compose" ] || { echo "Dokploy has no service $app"; exit 1; }
curl -fsS --retry 3 -X POST "${DOKPLOY_URL%/}/api/compose.stop" \
  -H "x-api-key: $DOKPLOY_API_KEY" -H 'Content-Type: application/json' \
  -d "{\"composeId\":\"$compose\"}" >/dev/null
echo "asked Dokploy to stop $app"
