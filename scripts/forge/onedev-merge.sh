#!/bin/sh
# scripts/forge/onedev-merge.sh — the agent merge of a OneDev pull request.
#
#   sh scripts/forge/onedev-merge.sh <repo> <pr-number>
#       [--squash|--merge|--rebase] [--delete-branch]
#       [--expect-head <sha>] [--expect-base <sha>] [--dry-run]
#
# The OneDev counterpart of merge-pr.sh, with the same arguments and exit
# codes, and 6 of its own. Design: docs/superpowers/specs/2026-12-15-onedev-merge-guard-design.md
# §4.3 and §10 (why it is an entry point of its own and not a branch inside
# merge-pr.sh).
#
# The boundary is the forge: its branch protection requires an approval of
# an account other than the author, the required build, and the human on the
# critical paths. This script adds what the forge cannot check: the label,
# the list of critical paths as the repository holds it, that the approval
# is a verdict of review-pr.sh on the CURRENT head, and a last look at the
# head before the merge call. A direct call of the merge API skips all of
# that: a rule and defense in depth, as merge-pr.sh is on GitHub.
#
# Profile: MERGE_ONEDEV_ENV, else REVIEW_ONEDEV_ENV — the agent's env file
# (ONEDEV_SERVER_URL, ONEDEV_ACCESS_TOKEN, ONEDEV_LOGIN; parsed, never
# sourced). The clone's origin must be a project of exactly that server.
#
# Exit codes: 0 merged (or shown with --dry-run); 2 configuration, arguments,
# profile, state of the pull request, a fact not established yet (retry is
# appropriate); 3 guard: a human merges this one; 4 the forge refused, or the
# head moved after the checks; 5 a pin of the caller does not hold; 6 the
# required build ended and is not green: nobody merges until it is.
#
# This file and scripts/forge/onedev-api.sh decide what an agent may merge:
# harness paths, merged by a human.
#
# shellcheck shell=sh
# shellcheck disable=SC1091  # sourced files are checked on their own
# shellcheck disable=SC2034  # origin_url is read by scripts/forge/onedev-api.sh
# shellcheck disable=SC2154  # slug is set by forge_profile
set -eu

usage() {
    echo "usage: onedev-merge.sh <repo> <pr-number>" \
        "[--squash|--merge|--rebase] [--delete-branch]" \
        "[--expect-head <sha>] [--expect-base <sha>] [--dry-run]" >&2
}

die() {
    _code="$1"; shift
    echo "$*" >&2
    exit "$_code"
}

script_dir=$(cd "$(dirname "$0")/../.." && pwd)
. "$script_dir/df_config.sh"

repo=""
pr=""
strategy=""
delete_branch=0
dry_run=0
expect_head=""
expect_base=""
while [ $# -gt 0 ]; do
    case "$1" in
        --squash|--merge|--rebase)
            [ -z "$strategy" ] || die 2 "merge strategy specified twice: \
$strategy and $1"
            strategy="$1"; shift ;;
        --delete-branch) delete_branch=1; shift ;;
        --expect-head)
            [ $# -ge 2 ] && [ -n "$2" ] || die 2 "--expect-head requires a sha"
            expect_head="$2"; shift 2 ;;
        --expect-base)
            [ $# -ge 2 ] && [ -n "$2" ] || die 2 "--expect-base requires a sha"
            expect_base="$2"; shift 2 ;;
        --dry-run) dry_run=1; shift ;;
        -*) usage; exit 2 ;;
        *)
            if [ -z "$repo" ]; then repo="$1"
            elif [ -z "$pr" ]; then pr="$1"
            else usage; exit 2
            fi
            shift ;;
    esac
done
if [ -z "$repo" ] || [ -z "$pr" ]; then
    usage
    exit 2
fi
case "$pr" in
    *[!0-9]*) die 2 "PR number must be an integer, got: '$pr'" ;;
esac
[ -n "$strategy" ] || strategy="--squash"

if [ -z "${FLEET_ROOT:-}" ]; then FLEET_ROOT=$(df_cfg workspace.root) || exit $?; fi
repo_dir="$FLEET_ROOT/$repo"
[ -d "$repo_dir" ] || die 2 "repo '$repo' not found in $FLEET_ROOT"
# The raw remote.origin.url, as in merge-pr.sh: `remote get-url` would apply
# insteadOf rewrites and a local mirror would replace the project path.
origin_url=$(git -C "$repo_dir" config --get remote.origin.url) \
    || die 2 "remote origin not configured for '$repo'"
REVIEW_ONEDEV_ENV="${MERGE_ONEDEV_ENV:-${REVIEW_ONEDEV_ENV:-}}"
[ -n "$REVIEW_ONEDEV_ENV" ] || die 2 "no agent profile: set MERGE_ONEDEV_ENV \
(or REVIEW_ONEDEV_ENV) to the agent's env file"
. "$script_dir/scripts/forge/onedev-api.sh"

OD_MERGE_LABEL_KEY='label'

# Names of the labels of pull request id $1, one per line.
forge_pr_labels() {
    _odm_specs=$(od_api GET "/pulls/$1/labels" | jq -r '.[].specId') || return 1
    for _odm_spec in $_odm_specs; do
        od_api GET "/label-specs/$_odm_spec" | jq -er .name || return 1
    done
}

# Add the label named $2 to pull request id $1. Fails when the server has no
# such label definition.
forge_add_label() {
    _odm_spec=$(od_api GET /label-specs -G --data-urlencode offset=0 \
        --data-urlencode count=100 \
        | jq -er --arg name "$2" 'first(.[] | select(.name == $name)).id') \
        || return 1
    jq -n --argjson request "$1" --argjson spec "$_odm_spec" \
        '{requestId: $request, specId: $spec}' > "$odm_work/label.json"
    od_api POST /pull-request-labels -H "Content-Type: application/json" \
        --data-binary "@$odm_work/label.json" > /dev/null
}

# Status of the build of job $2 the server holds as current for pull request
# id $1; empty when there is none.
forge_build_status() {
    od_api GET "/pulls/$1/current-builds" \
        | jq -r --arg job "$2" '[.[] | select(.jobName == $job)] | max_by(.id).status // ""'
}

# Ids of the accounts whose approval is a verdict of ours on the
# head $2 of pull request id $1: an APPROVED record on the latest update, by
# an account other than the submitter $3, with a comment of the same account
# that carries the driver's marker (of a verdict or of a scope attestation)
# and our verdict line for that head.
forge_verdict_approvers() {
    _odm_updates=$(od_api GET "/pulls/$1/updates") || return 1
    _odm_reviews=$(od_api GET "/pulls/$1/reviews") || return 1
    _odm_comments=$(od_api GET "/pulls/$1/comments") || return 1
    jq -rn --arg head "$2" --argjson submitter "$3" --arg re "$OD_VERDICT_RE" \
        --argjson updates "$_odm_updates" --argjson reviews "$_odm_reviews" \
        --argjson comments "$_odm_comments" '
        ($updates | max_by(.id)) as $latest
        | ("<!-- codex-terminal-review head=" + $head + " fp=") as $marker
        # A pull request of prose only gets a scope attestation instead of a
        # model verdict (review-pr.sh publishes it as an approval too). It
        # counts here as it does for merge-pr.sh on GitHub: together with the
        # required build.
        | ("<!-- ai-prosto-scope-review version=[0-9]+ kind=[a-z-]+ head="
           + $head + " -->") as $scope
        | $reviews[]
        | select(.status == "APPROVED" and .updateId == $latest.id
                 and $latest.headCommitHash == $head
                 and .userId != $submitter)
        | .userId as $who
        # The verdict of an account is its LATEST comment with a verdict
        # line; a comment with two such lines is not a verdict at all.
        | ([$comments[] | select(.userId == $who)
            | {id, body: (.content // "")}
            | . + {lines: [.body | match($re; "g")]}
            | select((.lines | length) > 0)] | max_by(.id)) as $last
        | select($last != null and ($last.lines | length) == 1
                 and $last.lines[0].captures[0].string == "APPROVED"
                 and $last.lines[0].captures[1].string == $head
                 and (($last.body | contains($marker))
                      or ($last.body | test($scope))))
        | $who'
}

odm_work=""
# shellcheck disable=SC2329  # the EXIT trap calls it
odm_cleanup() {
    [ -z "$odm_work" ] || rm -rf "$odm_work"
}

onedev_merge() {
    [ -z "${MERGE_APP_ID:-}${MERGE_APP_KEY:-}" ] || die 2 "App mode is not \
offered on OneDev: unset MERGE_APP_ID and MERGE_APP_KEY"
    [ -z "${AGENT_LOGIN:-}" ] || REVIEW_LOGIN="$AGENT_LOGIN"
    forge_profile || exit $?
    login=$(forge_login) || die 2 "agent profile not responding: $OD_URL"
    [ "$login" = "$REVIEW_LOGIN" ] || die 2 "profile $REVIEW_ONEDEV_ENV \
belongs to '$login', expected '$REVIEW_LOGIN' — wrong account"

    case "$strategy" in
        --squash) odm_strategy=SQUASH_SOURCE_BRANCH_COMMITS ;;
        --merge) odm_strategy=CREATE_MERGE_COMMIT ;;
        --rebase) odm_strategy=REBASE_SOURCE_BRANCH_COMMITS ;;
        *) die 2 "internal error: unknown strategy '$strategy'" ;;
    esac

    odm_pr=$(od_pr) || die 2 "could not read PR facts ${slug}#${pr}"
    odm_facts=$(printf '%s' "$odm_pr" | jq -er \
        '[.id, .status, .targetBranch, .submitterId, (.mergeStrategy // "")]
         | map(tostring) | join(" ")') \
        || die 2 "PR facts of ${slug}#${pr} not parsed"
    # shellcheck disable=SC2086  # five space-free fields
    set -- $odm_facts
    [ $# -eq 5 ] || die 2 "PR facts of ${slug}#${pr} incomplete: $odm_facts"
    odm_id="$1"; odm_status="$2"; odm_base="$3"; odm_submitter="$4"
    # For the bell: a pull request merged by someone else, and at which head.
    # Only a fact on stdout; the exit code stays 2 and nothing is merged.
    if [ "$odm_status" = "MERGED" ] && odm_merged=$(od_head "$odm_id"); then
        echo "already merged: ${slug}#${pr} head $odm_merged"
    fi
    [ "$odm_status" = "OPEN" ] || die 2 "PR ${slug}#${pr} is not open \
(status=$odm_status)"
    [ "$5" = "$odm_strategy" ] || die 2 "PR ${slug}#${pr}: merge strategy on \
the forge is '$5', the call asks for $strategy — set it on the pull request, \
this script does not change it"
    head_oid=$(od_head "$odm_id") || die 2 "head of ${slug}#${pr} not read"
    case "$head_oid" in
        *[!0-9a-f]*|"") die 2 "head '$head_oid' does not look like a sha" ;;
    esac
    [ "${#head_oid}" -eq 40 ] || die 2 "head '$head_oid' is not a full sha"

    # --- pins of the caller ------------------------------------------------
    if [ -n "$expect_head" ] && [ "$expect_head" != "$head_oid" ]; then
        die 5 "PR ${slug}#${pr}: head is $head_oid, but caller verified \
$expect_head — the verdict is about another state"
    fi
    odm_work=$(mktemp -d "${TMPDIR:-/tmp}/merge-pr-onedev.XXXXXX")
    trap odm_cleanup EXIT
    odm_head_ref="refs/merge/pr-$pr"
    odm_base_ref="refs/merge/base-$pr"
    forge_fetch_head "$odm_head_ref" \
        || die 2 "could not fetch the head of ${slug}#${pr}"
    forge_git -C "$repo_dir" fetch -q origin \
        "+refs/heads/$odm_base:$odm_base_ref" \
        || die 2 "could not fetch $odm_base of $slug"
    [ "$(git -C "$repo_dir" rev-parse "$odm_head_ref")" = "$head_oid" ] \
        || die 2 "PR ${slug}#${pr}: fetched head differs from the forge's \
$head_oid — retry"
    odm_base_tip=$(git -C "$repo_dir" rev-parse "$odm_base_ref")
    if [ -n "$expect_base" ] && [ "$expect_base" != "$odm_base_tip" ]; then
        die 5 "PR ${slug}#${pr}: base moved — verdict was issued from \
$expect_base, $odm_base is now $odm_base_tip"
    fi
    [ -n "$expect_base" ] || echo "note: --expect-base not given, the base \
is NOT pinned" >&2

    # --- the label ---------------------------------------------------------
    CRITICAL_PATHS="${CRITICAL_PATHS:-\
$script_dir/scripts/forge/critical-paths/v1/paths.toml}"
    odm_label=$(sed -n "s/^$OD_MERGE_LABEL_KEY = \"\\(.*\\)\"\$/\\1/p" \
        "$CRITICAL_PATHS" | head -1)
    [ -n "$odm_label" ] || die 2 "no label named in $CRITICAL_PATHS"
    labels=$(forge_pr_labels "$odm_id") \
        || die 2 "labels of ${slug}#${pr} not read"
    odm_labelled=0
    ! printf '%s\n' "$labels" | grep -Fxq -- "$odm_label" || odm_labelled=1

    # --- critical paths ----------------------------------------------------
    odm_mb=$(git -C "$repo_dir" merge-base "$odm_base_ref" "$odm_head_ref") \
        || die 2 "PR ${slug}#${pr}: no merge base with $odm_base"
    # -z: raw names. Without it git prints a name with a non-ASCII byte or a
    # quote in C quotes, and a quoted line would match no critical path.
    git -C "$repo_dir" diff --no-renames --name-only -z "$odm_mb" \
        "$odm_head_ref" > "$odm_work/files" || die 2 "diff of ${slug}#${pr} not computed"
    odm_rc=0
    python3 -I "$script_dir/scripts/forge/critical_paths.py" --contract "$CRITICAL_PATHS" \
        match --null "$repo" < "$odm_work/files" > "$odm_work/critical" || odm_rc=$?
    case "$odm_rc" in
        0) : ;;
        1)
            if [ "$odm_labelled" -eq 0 ] && [ "$dry_run" -eq 0 ]; then
                forge_add_label "$odm_id" "$odm_label" \
                    || echo "note: label '$odm_label' could not be added" >&2
            fi
            die 3 "PR ${slug}#${pr}: touches critical path(s), a human \
merges it: $(tr '\n' ' ' < "$odm_work/critical")" ;;
        *) die 2 "critical paths of '$repo' not established — see above" ;;
    esac
    [ "$odm_labelled" -eq 0 ] || die 3 "PR ${slug}#${pr}: label \
'$odm_label' — a human merges it"

    # --- the verdict -------------------------------------------------------
    odm_reviews=$(od_api GET "/pulls/$odm_id/reviews") \
        || die 2 "reviews of ${slug}#${pr} not read"
    odm_bad=$(printf '%s' "$odm_reviews" | jq -r \
        '[.[] | select(.status == "REQUESTED_FOR_CHANGES")] | length')
    [ "$odm_bad" = "0" ] || die 3 "PR ${slug}#${pr}: a reviewer requested \
changes"
    odm_pending=$(printf '%s' "$odm_reviews" | jq -r \
        '[.[] | select(.status == "PENDING")] | length')
    [ "$odm_pending" = "0" ] || die 2 "PR ${slug}#${pr}: $odm_pending \
reviewer(s) have not answered yet"
    odm_approvers=$(forge_verdict_approvers "$odm_id" "$head_oid" \
        "$odm_submitter") || die 2 "verdicts of ${slug}#${pr} not read"
    [ -n "$odm_approvers" ] || die 3 "PR ${slug}#${pr}: no approving verdict \
of review-pr.sh on head $head_oid by an account other than the author"

    # --- the build ---------------------------------------------------------
    odm_job="${MERGE_ONEDEV_JOB:-test}"
    odm_build=$(forge_build_status "$odm_id" "$odm_job") \
        || die 2 "builds of ${slug}#${pr} not read"
    case "$odm_build" in
        SUCCESSFUL) : ;;
        FAILED|CANCELLED|TIMED_OUT) die 6 "PR ${slug}#${pr}: build '$odm_job' \
is $odm_build" ;;
        *) die 2 "PR ${slug}#${pr}: build '$odm_job' is not finished \
(status='${odm_build}')" ;;
    esac

    if [ "$dry_run" -eq 1 ]; then
        echo "dry-run: POST $OD_URL/~api/pulls/$odm_id/merge as $login" \
            "(head $head_oid, $strategy)"
        exit 0
    fi

    # --- merge -------------------------------------------------------------
    # The merge call takes no expected head or base: look once more at
    # everything a third party can change, as late as possible. A push in the remaining window resets the required approval
    # on the server when the diff changed, and the server then refuses.
    odm_now=$(od_head "$odm_id") || die 2 "head of ${slug}#${pr} not re-read"
    [ "$odm_now" = "$head_oid" ] || die 4 "PR ${slug}#${pr}: head moved to \
$odm_now after the checks (was $head_oid) — nothing merged"
    odm_facts_now=$(od_pr | jq -er \
        '[.id, .status, .targetBranch, .submitterId, (.mergeStrategy // "")]
         | map(tostring) | join(" ")') \
        || die 2 "PR facts of ${slug}#${pr} not re-read"
    [ "$odm_facts_now" = "$odm_facts" ] || die 4 "PR ${slug}#${pr}: status, \
target branch or merge strategy changed after the checks — nothing merged"
    labels=$(forge_pr_labels "$odm_id") \
        || die 2 "labels of ${slug}#${pr} not re-read"
    ! printf '%s\n' "$labels" | grep -Fxq -- "$odm_label" || die 3 "PR \
${slug}#${pr}: label '$odm_label' appeared after the checks — a human merges it"
    odm_base_now=$(forge_git -C "$repo_dir" ls-remote origin \
        "refs/heads/$odm_base" | cut -f1) \
        || die 2 "$odm_base of $slug not re-read"
    [ "$odm_base_now" = "$odm_base_tip" ] || die 4 "PR ${slug}#${pr}: \
$odm_base moved to '$odm_base_now' after the checks (was $odm_base_tip) — \
nothing merged, run again"
    # The server takes the request body as the commit message of the merge
    # and writes an EMPTY message when there is none (measured 2026-12-15 on
    # the first real merge). The message is the title and the number.
    odm_title=$(printf '%s' "$odm_pr" | jq -r '.title // ""' | head -1)
    [ -n "$odm_title" ] || die 2 "PR ${slug}#${pr} has no title — no commit \
message for the merge"
    printf '%s (#%s)\n' "$odm_title" "$pr" > "$odm_work/message"
    od_api POST "/pulls/$odm_id/merge" -H "Content-Type: application/json" \
        --data-binary "@$odm_work/message" > /dev/null \
        || die 4 "merge of ${slug}#${pr} rejected (head under verification: \
$head_oid)"
    odm_after=$(od_pr | jq -r .status) || odm_after=""
    [ "$odm_after" = "MERGED" ] || die 4 "merge of ${slug}#${pr}: the call \
was accepted but the status is '$odm_after'"
    echo "merged: ${slug}#${pr} at $head_oid as $login"
    if [ "$delete_branch" -eq 1 ]; then
        od_api POST "/pulls/$odm_id/delete-source-branch" > /dev/null \
            || echo "note: source branch of ${slug}#${pr} not deleted" >&2
    fi
    exit 0
}

onedev_merge
