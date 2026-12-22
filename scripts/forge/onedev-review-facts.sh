#!/bin/sh
# scripts/forge/onedev-review-facts.sh — what a review in an agent VM needs
# to know about a OneDev pull request, read on the host.
#
# Usage: onedev-review-facts.sh <repo> <pr>
#
# Reads the pull request behind `$FLEET_ROOT/<repo>` as the account of
# REVIEW_ONEDEV_ENV (the reviewing VM's account, chosen by the broker), with
# the same functions review-pr.sh uses (scripts/forge/onedev.sh), and:
#   - refreshes origin/<base> and fetches the head into refs/review/pr-<N>
#     of the fleet clone, so that the broker can bundle both;
#   - prints the facts file of scripts/forge/offline.sh on stdout.
# It refuses, like review-pr.sh, a pull request submitted by that account
# and one that is not open. It publishes nothing.
#
# Exit codes: 0 printed, 2 configuration or refusal, 4 the forge did not
# answer.
#
# shellcheck shell=sh
# shellcheck disable=SC1091  # sourced files are checked on their own
# shellcheck disable=SC2034  # origin_url, work: read by scripts/forge/onedev.sh
# shellcheck disable=SC2154  # slug, REVIEW_LOGIN are set by forge_profile
set -eu

die() {
    _code="$1"; shift
    echo "$*" >&2
    exit "$_code"
}

script_dir=$(cd "$(dirname "$0")/../.." && pwd)
. "$script_dir/df_config.sh"
. "$script_dir/scripts/forge/onedev.sh"

[ $# -eq 2 ] || die 2 "usage: onedev-review-facts.sh <repo> <pr>"
repo="$1"
pr="$2"
case "$repo" in
    *[!A-Za-z0-9._-]* | "" | .*) die 2 "bad repository name '$repo'" ;;
esac
case "$pr" in
    *[!0-9]* | "") die 2 "PR number must be an integer, got: '$pr'" ;;
esac
[ -n "${REVIEW_ONEDEV_ENV:-}" ] || die 2 "REVIEW_ONEDEV_ENV is not set"
if [ -z "${FLEET_ROOT:-}" ]; then FLEET_ROOT=$(df_cfg workspace.root) || exit $?; fi
repo_dir="$FLEET_ROOT/$repo"
[ -d "$repo_dir" ] || die 2 "repo '$repo' not found in $FLEET_ROOT"
origin_url=$(git -C "$repo_dir" config --get remote.origin.url) \
    || die 2 "repo '$repo' has no origin"
forge_profile || exit 2

login=$(forge_login) || die 4 "the forge did not say who the token is"
[ "$login" = "$REVIEW_LOGIN" ] \
    || die 2 "the token is '$login', the profile says '$REVIEW_LOGIN'"
facts=$(forge_pr_facts) || die 2 "could not read ${slug}#${pr}"
read -r base head state <<EOF
$facts
EOF
[ "$state" = "OPEN" ] || die 2 "${slug}#${pr} is not open (state=$state)"
task=$(forge_pr_task) || die 4 "could not read the task of ${slug}#${pr}"
reviews=$(forge_past_reviews) || die 4 "could not read past reviews of ${slug}#${pr}"

forge_git -C "$repo_dir" fetch -q --no-tags origin \
    "+refs/heads/$base:refs/remotes/origin/$base" \
    || die 4 "could not refresh origin/$base"
forge_fetch_head "refs/review/pr-$pr" || die 4 "could not fetch the head of ${slug}#${pr}"
fetched=$(git -C "$repo_dir" rev-parse "refs/review/pr-$pr")
[ "$fetched" = "$head" ] \
    || die 4 "the forge says head $head, the fetch gave $fetched — re-run"

jq -n --arg slug "$slug" --argjson pr "$pr" --arg base "$base" \
    --arg head "$head" --arg state "$state" --arg login "$REVIEW_LOGIN" \
    --argjson reviews "$reviews" --argjson task "$task" \
    '{slug: $slug, pr: $pr, base: $base, head: $head,
      head_ref: ("refs/pulls/" + ($pr | tostring) + "/head"),
      state: $state, login: $login, title: $task.title,
      description: $task.description, reviews: $reviews}'
