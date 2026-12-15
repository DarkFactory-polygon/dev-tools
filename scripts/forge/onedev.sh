# scripts/forge/onedev.sh — the OneDev half of the forge layer of review-pr.sh.
#
# Sourced, not executed: `. "$script_dir/scripts/forge/onedev.sh"`. Same
# functions as github.sh, answered from the OneDev REST API (measured on
# 17.2.11). Design: docs/superpowers/specs/2026-12-14-onedev-review-adapter-design.md.
#
# Reads the caller's variables: REVIEW_ONEDEV_ENV (the agent's env file),
# origin_url, pr (number), repo_dir (the target clone), and at publish time
# head_sha and work (the driver's scratch directory).
# Sets, in forge_profile: slug (project path), REVIEW_LOGIN, OD_URL, OD_TOKEN.
#
# shellcheck shell=sh
# shellcheck disable=SC2154  # origin_url, pr, repo_dir, head_sha, work: the caller's
#
# A OneDev review record has no body and there is one record per reviewer, so
# a verdict here is a pair: a pull request comment by the agent that carries
# the driver's body plus one line of ours,
#     <!-- onedev-review-verdict state=<STATE> head=<sha> -->
# and the review record of the same account on the update with that head.
# The state is read from the record while the record still stands on that
# head. A push turns the record back to PENDING and the forge keeps no
# history; only then is the state read from our line, so that the stop rule
# still sees that a verdict was published. A comment on the CURRENT head
# without its record is a failed publish and is not a verdict.
#
# This file decides whose name a verdict is published under and which head it
# is bound to, so it is a harness path like review-pr.sh itself.

OD_VERDICT_RE='<!-- onedev-review-verdict state=(APPROVED|CHANGES_REQUESTED)'
OD_VERDICT_RE="$OD_VERDICT_RE"' head=([0-9a-f]{40}) -->'

# One value of the agent's env file: last `KEY=value` line wins, `export` and
# leading blanks tolerated, surrounding quotes dropped. The file is parsed,
# never sourced: it must not be able to run code in the harness.
od_env_value() {
    sed -n \
        "s/^[[:space:]]*\(export[[:space:]]\{1,\}\)\{0,1\}$1=//p" \
        "$REVIEW_ONEDEV_ENV" | tail -1 | sed -e 's/[[:space:]]*$//' \
        -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/"
}

# Publishing profile. Refuses (status 2, reason on stderr) unless the env
# file names a server, a token and a login, and the clone's origin is a
# project of exactly that server. Sets slug and REVIEW_LOGIN.
forge_profile() {
    if [ ! -r "$REVIEW_ONEDEV_ENV" ]; then
        echo "reviewer profile not found: $REVIEW_ONEDEV_ENV" >&2
        return 2
    fi
    OD_URL=$(od_env_value ONEDEV_SERVER_URL)
    OD_URL="${OD_URL%/}"
    OD_TOKEN=$(od_env_value ONEDEV_ACCESS_TOKEN)
    _od_login=$(od_env_value ONEDEV_LOGIN)
    for _od_pair in "ONEDEV_SERVER_URL:$OD_URL" "ONEDEV_ACCESS_TOKEN:$OD_TOKEN" \
        "ONEDEV_LOGIN:$_od_login"; do
        if [ -z "${_od_pair#*:}" ]; then
            echo "reviewer profile $REVIEW_ONEDEV_ENV has no ${_od_pair%%:*}" >&2
            return 2
        fi
    done
    case "$origin_url" in
        "$OD_URL"/?*) slug="${origin_url#"$OD_URL"/}" ;;
        *)
            echo "origin '$origin_url' is neither GitHub nor a project of" \
                "the reviewer profile's server $OD_URL" >&2
            return 2 ;;
    esac
    slug="${slug%.git}"
    slug="${slug%/}"
    case "$slug" in
        *[!A-Za-z0-9._/-]* | "" | /* | */)
            echo "could not parse a project path from origin '$origin_url'" >&2
            return 2 ;;
    esac
    if [ -n "${REVIEW_LOGIN:-}" ] && [ "$REVIEW_LOGIN" != "$_od_login" ]; then
        echo "REVIEW_LOGIN '$REVIEW_LOGIN' differs from ONEDEV_LOGIN" \
            "'$_od_login' of the reviewer profile — wrong account" >&2
        return 2
    fi
    REVIEW_LOGIN="$_od_login"
}

# One API call: $1 method, $2 path under /~api, the rest goes to curl. The
# token travels in a config read from stdin, not in the argument list.
od_api() {
    _od_method="$1"
    _od_path="$2"
    shift 2
    printf 'header = "Authorization: Bearer %s"\n' "$OD_TOKEN" \
        | curl -sS -f -m 30 -K - -X "$_od_method" \
            -H "Accept: application/json" "$@" "$OD_URL/~api$_od_path"
}

# git against the forge with the token in the environment of this one call.
forge_git() {
    GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader \
        GIT_CONFIG_VALUE_0="Authorization: Bearer $OD_TOKEN" git "$@"
}

# Run the review kit ("$@" is its command line) without any credential for
# the forge. The kit and the reviewer process it starts must not hold the
# token, so the kit's own freshness probe (`git ls-remote`) cannot
# authenticate on a private server. It must then fail at once instead of
# asking the operator for a password on the terminal or borrowing one from a
# credential helper: the kit treats an unreachable remote as "not checked",
# and the driver has already refreshed the base itself with forge_git.
forge_kit() {
    GIT_TERMINAL_PROMPT=0 GIT_ASKPASS="" SSH_ASKPASS="" \
        GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=credential.helper \
        GIT_CONFIG_VALUE_0="" "$@"
}

# The token's account as JSON ({id, name, ...}).
od_me() {
    od_api GET /users/me
}

# The pull request as JSON; fails unless exactly one matches project + number.
od_pr() {
    _od_found=$(od_api GET /pulls -G \
        --data-urlencode "query=\"Target Project\" is \"$slug\" and \"Number\" is \"$pr\"" \
        --data-urlencode offset=0 --data-urlencode count=2) || return 1
    printf '%s' "$_od_found" | jq -e \
        'if length == 1 then .[0] else error("pull request not found") end'
}

# Head sha of the latest update of pull request id $1.
od_head() {
    od_api GET "/pulls/$1/updates" | jq -er 'max_by(.id).headCommitHash'
}

# F1. Actual login of the publishing profile.
forge_login() {
    od_me | jq -er .name
}

# F2. Facts of the pull request: "<base ref> <head sha> <state>"; with the
# argument `head`, the current head sha alone. Refuses a pull request
# submitted by the reviewing account itself.
forge_pr_facts() {
    _od_pr=$(od_pr) || return 1
    _od_id=$(printf '%s' "$_od_pr" | jq -er .id) || return 1
    _od_cur=$(od_head "$_od_id") || return 1
    if [ "${1:-}" = "head" ]; then
        echo "$_od_cur"
        return
    fi
    _od_me=$(od_me | jq -er .id) || return 1
    if [ "$(printf '%s' "$_od_pr" | jq -r .submitterId)" = "$_od_me" ]; then
        echo "the reviewer account submitted this pull request —" \
            "a review of one's own work is not independent" >&2
        return 1
    fi
    printf '%s' "$_od_pr" | jq -er --arg head "$_od_cur" \
        '.targetBranch + " " + $head + " " + .status'
}

# F3. Fetch the head of the pull request into the local ref $1.
forge_fetch_head() {
    forge_git -C "$repo_dir" fetch -q origin "+refs/pulls/$pr/head:$1"
}

# F4. Past verdicts of the reviewing account in the shape the driver reads
# from GitHub: one JSON array of {user: {login}, state, body, commit_id}.
forge_past_reviews() {
    _od_me=$(od_me | jq -er .id) || return 1
    _od_id=$(od_pr | jq -er .id) || return 1
    _od_updates=$(od_api GET "/pulls/$_od_id/updates") || return 1
    _od_reviews=$(od_api GET "/pulls/$_od_id/reviews") || return 1
    _od_comments=$(od_api GET "/pulls/$_od_id/comments") || return 1
    jq -n --argjson me "$_od_me" --arg login "$REVIEW_LOGIN" \
        --arg re "$OD_VERDICT_RE" --argjson updates "$_od_updates" \
        --argjson reviews "$_od_reviews" --argjson comments "$_od_comments" '
        ($updates | map({key: (.id | tostring), value: .headCommitHash})
            | from_entries) as $head_of
        | ($updates | max_by(.id).headCommitHash) as $current
        | ([$reviews[] | select(.userId == $me)] | first) as $record
        | (if $record == null or $record.updateId == null then null
           else $head_of[$record.updateId | tostring] end) as $record_head
        | (if $record == null then null
           elif $record.status == "APPROVED" then "APPROVED"
           elif $record.status == "REQUESTED_FOR_CHANGES" then "CHANGES_REQUESTED"
           else null end) as $record_state
        | [ $comments | sort_by(.id)[]
            | select(.userId == $me)
            | (.content // "") as $body
            | [$body | match($re; "g")] as $lines
            | select(($lines | length) == 1)
            | $lines[0].captures[0].string as $said
            | $lines[0].captures[1].string as $head
            | { user: {login: $login},
                body: $body,
                commit_id: $head,
                state: (if $record_state != null and $record_head == $head
                        then $record_state
                        elif $head != $current then $said
                        else "COMMENTED" end) } ] as $paired
        | $paired
          + (if $record_state != null
                and ([$paired[] | select(.commit_id == $record_head)] | length) == 0
             then [{user: {login: $login}, body: "", commit_id: $record_head,
                    state: $record_state}]
             else [] end)'
}

# F5. Publish a review: $1 is approve | request-changes | comment, $2 the
# file with the body. Comment first, review second; a comment whose review
# did not land is taken back.
forge_publish() {
    case "$1" in
        approve) _od_state=APPROVED; _od_call=approve ;;
        request-changes) _od_state=CHANGES_REQUESTED; _od_call=request-for-changes ;;
        comment) _od_state=""; _od_call="" ;;
        *) echo "unknown review action '$1'" >&2; return 1 ;;
    esac
    _od_me=$(od_me | jq -er .id) || return 1
    _od_id=$(od_pr | jq -er .id) || return 1
    _od_update=$(od_api GET "/pulls/$_od_id/updates" \
        | jq -er --arg head "$head_sha" \
            'max_by(.id) | select(.headCommitHash == $head) | .id') || {
        echo "the reviewed head $head_sha is not the latest update of the" \
            "pull request" >&2
        return 1
    }
    _od_line=""
    [ -z "$_od_state" ] \
        || _od_line="<!-- onedev-review-verdict state=$_od_state head=$head_sha -->"
    # The request body goes through a file: stdin already carries the token.
    jq -n --rawfile body "$2" --arg line "$_od_line" \
        --argjson me "$_od_me" --argjson request "$_od_id" \
        '{requestId: $request, userId: $me,
          content: ($body + (if $line == "" then "" else "\n\n" + $line end))}' \
        > "$work/onedev-comment.json" || return 1
    _od_comment=$(od_api POST /pull-request-comments \
        -H "Content-Type: application/json" \
        --data-binary "@$work/onedev-comment.json") || return 1
    [ -n "$_od_call" ] || return 0
    # No body: the server takes the body as a raw note and posts a non-blank
    # one as a second comment (live acceptance 2026-12-15: a JSON `""` became
    # a comment of two quote characters).
    if ! od_api POST "/pulls/$_od_update/$_od_call" > /dev/null; then
        od_api DELETE "/pull-request-comments/$_od_comment" > /dev/null \
            || echo "the verdict comment $_od_comment could not be taken back;" \
                "without its review record it is not a verdict" >&2
        return 1
    fi
    # Read back: the record must be ours, on the reviewed update, in the
    # state we asked for. Anything else means the verdict did not land as
    # published, whatever the calls above returned.
    od_api GET "/pulls/$_od_id/reviews" | jq -e --argjson me "$_od_me" \
        --argjson update "$_od_update" --arg state "$_od_state" '
        any(.[]; .userId == $me and .updateId == $update
            and (.status == "APPROVED" and $state == "APPROVED"
                 or .status == "REQUESTED_FOR_CHANGES"
                    and $state == "CHANGES_REQUESTED"))' > /dev/null || {
        echo "the review record was not found on update $_od_update after" \
            "publishing" >&2
        return 1
    }
}
