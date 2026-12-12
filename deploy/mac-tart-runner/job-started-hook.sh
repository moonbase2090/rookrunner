#!/bin/sh
# SPDX-License-Identifier: MIT
#
# Runs inside the single-use VM as the runner's job-started hook, before any
# step of the job. It fails the job when a pull request comes from a fork, so
# a fork's job cannot run on the Mac even if it was assigned to a VM that was
# started for another job. It reads the event file the runner wrote, which the
# pull request cannot edit, and needs no token.
#
# Exits 0 for jobs that are not pull requests (push, schedule, manual run) and
# for pull requests whose head repository is this repository. Exits 1 for any
# other pull request, including one whose head repository is gone (a deleted
# fork) or whose event file cannot be read.
set -u

event="${GITHUB_EVENT_NAME:-}"
case "$event" in
  pull_request | pull_request_review | pull_request_review_comment | pull_request_target) ;;
  *) exit 0 ;;
esac

file="${GITHUB_EVENT_PATH:-}"
if [ -z "$file" ] || [ ! -r "$file" ]; then
  echo "job-started hook: no readable event file for a $event job; refusing" >&2
  exit 1
fi

# Prints the string at a dotted path in the event file, or nothing. macOS has
# plutil in every image; python3 is the fallback where it is missing.
field() {
  if command -v plutil >/dev/null 2>&1; then
    plutil -extract "$1" raw -o - "$file" 2>/dev/null
  else
    python3 -c '
import json, sys
v = json.load(open(sys.argv[2]))
for k in sys.argv[1].split("."):
    v = v.get(k) if isinstance(v, dict) else None
print(v if isinstance(v, str) else "")' "$1" "$file" 2>/dev/null
  fi
}

head=$(field pull_request.head.repo.full_name) || head=""
base="${GITHUB_REPOSITORY:-}"
[ -n "$base" ] || base=$(field repository.full_name) || base=""

lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }
if [ -n "$head" ] && [ -n "$base" ] && [ "$(lower "$head")" = "$(lower "$base")" ]; then
  exit 0
fi
echo "job-started hook: pull request head repository '${head:-none}' is not '${base:-unknown}'; refusing" >&2
exit 1
