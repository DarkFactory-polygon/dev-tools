#!/bin/sh
# scripts/forge/onedev-pending.sh — pull requests on OneDev that wait for a
# review from the profile's account.
#
# Usage: onedev-pending.sh <repo>
#
# Prints one line `<number> <head sha>` for every open pull request of the
# OneDev project behind `$FLEET_ROOT/<repo>` whose review record for the
# account of REVIEW_ONEDEV_ENV is PENDING. Reads only; it reviews, publishes
# and merges nothing. Made for doorbell.py, which then calls review-pr.sh.
#
# Exit codes: 0 listed (possibly nothing), 2 configuration, 4 the forge did
# not answer.
#
# shellcheck shell=sh
# shellcheck disable=SC1091  # sourced files are checked on their own
# shellcheck disable=SC2034  # origin_url, pr: read by scripts/forge/onedev-api.sh
# shellcheck disable=SC2154  # slug is set by forge_profile
set -eu

die() {
    _code="$1"; shift
    echo "$*" >&2
    exit "$_code"
}

script_dir=$(cd "$(dirname "$0")/../.." && pwd)
. "$script_dir/df_config.sh"
. "$script_dir/scripts/forge/onedev-api.sh"

[ $# -eq 1 ] || die 2 "usage: onedev-pending.sh <repo>"
repo="$1"
case "$repo" in
    *[!A-Za-z0-9._-]* | "" | .*) die 2 "bad repository name '$repo'" ;;
esac
[ -n "${REVIEW_ONEDEV_ENV:-}" ] || die 2 "REVIEW_ONEDEV_ENV is not set"
if [ -z "${FLEET_ROOT:-}" ]; then FLEET_ROOT=$(df_cfg workspace.root) || exit $?; fi
repo_dir="$FLEET_ROOT/$repo"
[ -d "$repo_dir" ] || die 2 "repo '$repo' not found in $FLEET_ROOT"
origin_url=$(git -C "$repo_dir" config --get remote.origin.url) \
    || die 2 "repo '$repo' has no origin"
pr=""
forge_profile || exit 2

PAGE=100
me=$(od_me | jq -er .id) || die 4 "the forge did not say who the token is"
pulls=$(od_api GET /pulls -G \
    --data-urlencode "query=\"Target Project\" is \"$slug\" and open" \
    --data-urlencode offset=0 --data-urlencode "count=$PAGE") \
    || die 4 "the forge did not list the open pull requests of $slug"
count=$(printf '%s' "$pulls" | jq -er length) \
    || die 4 "unreadable list of pull requests of $slug"
[ "$count" -lt "$PAGE" ] || echo "note: $slug has $PAGE or more open pull" \
    "requests, only the first $PAGE were read" >&2

printf '%s' "$pulls" | jq -r '.[] | "\(.id) \(.number)"' \
    | while read -r id number; do
        case "$id$number" in *[!0-9]* | "") die 4 "unreadable pull request" ;; esac
        # No `jq -e` here: it would turn the answer "false" into a failure.
        waiting=$(od_api GET "/pulls/$id/reviews" | jq -r --argjson me "$me" \
            'any(.[]; .userId == $me and .status == "PENDING")') \
            || die 4 "the forge did not list the reviews of ${slug}#${number}"
        case "$waiting" in
            true) ;;
            false) continue ;;
            *) die 4 "unreadable reviews of ${slug}#${number}" ;;
        esac
        head_sha=$(od_head "$id") \
            || die 4 "the forge did not give the head of ${slug}#${number}"
        case "$head_sha" in
            *[!0-9a-f]* | "") die 4 "unreadable head of ${slug}#${number}" ;;
        esac
        printf '%s %s\n' "$number" "$head_sha"
    done
