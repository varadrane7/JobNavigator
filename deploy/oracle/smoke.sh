#!/usr/bin/env bash
# Checks on a running site that need no sign-in. Usage: smoke.sh <site url>
set -euo pipefail
site=${1%/}
fail() { echo "::error::$site: $1"; exit 1; }

curl -fsS -m 30 "$site/health" | jq -e '.status == "ok" and .image_outdated == false' >/dev/null || fail "/health is not ok"
page=$(curl -fsS -m 30 "$site/") || fail "the page does not load"
script=$(grep -oE '/assets/[^"]+\.js' <<<"$page" | head -1)
[ -n "$script" ] || fail "the page names no script"
curl -fsS -m 30 -o /dev/null "$site$script" || fail "$script does not load"
# A protected route must refuse a stranger: 200 means open data, 5xx means a broken backend or database.
code=$(curl -s -m 30 -o /dev/null -w '%{http_code}' "$site/api/jobs")
[ "$code" = 401 ] || fail "/api/jobs without a key answered $code, expected 401"
echo "ok: $site"
