#!/usr/bin/env bash
# Point a moving tag of all six images at an existing build: retag.sh <from tag> <to tag>
# Nothing is rebuilt, so production gets the same bytes that ran on staging.
set -euo pipefail
owner=${GITHUB_REPOSITORY_OWNER:-varadrane7}
names=(backend frontend runner-manager codex-runner claude-runner antigravity-runner)
for n in "${names[@]}"; do   # all present, before the first tag moves
  docker buildx imagetools inspect "ghcr.io/$owner/jobnavigator-$n:$1" >/dev/null
done
for n in "${names[@]}"; do
  docker buildx imagetools create -t "ghcr.io/$owner/jobnavigator-$n:$2" "ghcr.io/$owner/jobnavigator-$n:$1"
done
