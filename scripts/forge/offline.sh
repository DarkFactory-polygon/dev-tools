# scripts/forge/offline.sh — the forge layer of review-pr.sh inside an agent VM.
#
# Sourced, not executed. The model half of a review runs in a VM that holds
# no forge token and cannot reach the forge (spec
# docs/superpowers/specs/2026-12-18-agent-vm-forge-broker-design.md §6, §9 Q2).
# The host broker reads the forge as the VM's account and hands the guest a
# facts file plus a git bundle; this layer answers every forge_* function
# from them. It never publishes: review-pr.sh admits it only with --dry-run,
# and the host publishes with `review-pr.sh --publish-only`, which re-checks
# repository, pull request, head and fingerprint against the forge itself.
#
# Facts file (REVIEW_OFFLINE_FACTS), written by the broker:
#   {"slug": "<project path>", "pr": <number>, "base": "<base branch>",
#    "head": "<head sha>", "head_ref": "<ref of the head in origin>",
#    "state": "OPEN", "login": "<account>",
#    "title": "<pull request title>", "description": "<its text>", "reviews": [ ...past verdicts in
#    the shape forge_past_reviews returns... ]}
# The clone's origin is the bundle; nothing here talks to a network.
#
# Reads the caller's variables: REVIEW_OFFLINE_FACTS, pr, repo_dir.
# Sets, in forge_profile: slug, REVIEW_LOGIN.
#
# shellcheck shell=sh
# shellcheck disable=SC2154  # pr, repo_dir: the caller's
# shellcheck disable=SC2034  # slug: read by review-pr.sh

# One field of the facts file, as raw text.
off_fact() {
    jq -er --arg k "$1" '.[$k] | if type == "string" or type == "number"
        then tostring else error("bad field " + $k) end' "$REVIEW_OFFLINE_FACTS"
}

# Profile: the facts must be for this pull request; slug and login from them.
forge_profile() {
    if [ ! -r "$REVIEW_OFFLINE_FACTS" ]; then
        echo "offline facts not found: $REVIEW_OFFLINE_FACTS" >&2
        return 2
    fi
    _off_pr=$(off_fact pr) || return 2
    if [ "$_off_pr" != "$pr" ]; then
        echo "offline facts are for pull request $_off_pr, not $pr" >&2
        return 2
    fi
    slug=$(off_fact slug) || return 2
    _off_login=$(off_fact login) || return 2
    if [ -n "${REVIEW_LOGIN:-}" ] && [ "$REVIEW_LOGIN" != "$_off_login" ]; then
        echo "REVIEW_LOGIN '$REVIEW_LOGIN' differs from the facts' login" \
            "'$_off_login'" >&2
        return 2
    fi
    REVIEW_LOGIN="$_off_login"
}

# git without any credential and without a way to ask for one.
forge_git() {
    GIT_TERMINAL_PROMPT=0 GIT_ASKPASS="" SSH_ASKPASS="" \
        GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=credential.helper \
        GIT_CONFIG_VALUE_0="" git "$@"
}

# The kit runs the same way: nothing to borrow, nothing to ask.
forge_kit() {
    GIT_TERMINAL_PROMPT=0 GIT_ASKPASS="" SSH_ASKPASS="" \
        GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=credential.helper \
        GIT_CONFIG_VALUE_0="" "$@"
}

# F1. The account the broker read the forge as.
forge_login() {
    off_fact login
}

# F2. "<base ref> <head sha> <state>", or the head alone with `head`.
forge_pr_facts() {
    if [ "${1:-}" = "head" ]; then
        off_fact head
        return
    fi
    printf '%s %s %s\n' "$(off_fact base)" "$(off_fact head)" "$(off_fact state)"
}

# F3. The head from the bundle the clone was made from.
forge_fetch_head() {
    forge_git -C "$repo_dir" fetch -q origin "+$(off_fact head_ref):$1"
}

# F4. Past verdicts, as the broker read them.
forge_past_reviews() {
    jq -e '.reviews | if type == "array" then . else error("no reviews") end' \
        "$REVIEW_OFFLINE_FACTS"
}

# F6. The task, as the broker read it.
forge_pr_task() {
    jq -e 'if (.title | type) == "string" and (.description | type) == "string"
        then {title, description} else error("no task in the facts") end' \
        "$REVIEW_OFFLINE_FACTS"
}

# F5. Never: the host publishes.
forge_publish() {
    echo "the offline forge never publishes; publish on the host with" \
        "review-pr.sh --publish-only" >&2
    return 1
}
