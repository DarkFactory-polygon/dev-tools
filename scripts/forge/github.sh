# scripts/forge/github.sh — the GitHub half of the forge layer of review-pr.sh.
#
# Sourced, not executed: `. "$script_dir/scripts/forge/github.sh"`. It holds
# every call review-pr.sh makes to the forge and nothing else: no decisions,
# no messages, no exit codes of its own. Each function prints what the forge
# answered and returns the forge's status; the caller words the refusal.
# Design: docs/superpowers/specs/2026-12-14-onedev-review-adapter-design.md.
#
# Reads the caller's variables: REVIEW_GH_CONFIG_DIR (publishing profile),
# slug (owner/name), pr (number), repo_dir (the target clone).
#
# shellcheck shell=sh
# shellcheck disable=SC2154  # pr, slug, repo_dir are the caller's
#
# This file decides whose name a verdict is published under and which head it
# is bound to, so it is a harness path like review-pr.sh itself.

# gh under the publishing profile, never the caller's own.
gh_r() {
    GH_CONFIG_DIR="$REVIEW_GH_CONFIG_DIR" gh "$@"
}

# F1. Actual login of the publishing profile.
forge_login() {
    gh_r api user --jq .login
}

# F2. Facts of the pull request: "<base ref> <head sha> <state>".
# With the argument `head`: the current head sha alone (the re-check before
# a verdict is published or inherited).
forge_pr_facts() {
    if [ "${1:-}" = "head" ]; then
        gh_r pr view "$pr" --repo "$slug" \
            --json headRefOid --jq .headRefOid
        return
    fi
    gh_r pr view "$pr" --repo "$slug" \
        --json baseRefName,headRefOid,state \
        --jq '.baseRefName + " " + .headRefOid + " " + .state'
}

# git against the forge. GitHub needs nothing added: the clone's own
# transport and credentials are used.
forge_git() {
    git "$@"
}

# Run the review kit ("$@" is its command line). The kit's own git calls use
# the clone's transport, as before the layer existed.
forge_kit() {
    "$@"
}

# F3. Fetch the head of the pull request into the local ref $1. `+` forces:
# a re-run after a new push must move the ref. The work tree is not touched.
forge_fetch_head() {
    forge_git -C "$repo_dir" fetch -q origin "+pull/$pr/head:$1"
}

# F4. Every review of the pull request, raw, as the stream of JSON arrays
# that `--paginate` yields; the caller filters it with jq.
forge_past_reviews() {
    gh_r api --paginate "repos/$slug/pulls/$pr/reviews"
}

# F5. Publish a review: $1 is approve | request-changes | comment, $2 the
# file with the body.
forge_publish() {
    gh_r pr review "$pr" --repo "$slug" "--$1" --body-file "$2"
}
