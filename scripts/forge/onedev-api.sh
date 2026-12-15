# scripts/forge/onedev-api.sh — access to a OneDev server for the forge layer.
#
# Sourced, not executed. The part of the OneDev layer that both entry points
# need: review-pr.sh (through onedev.sh) and onedev-merge.sh. It holds the
# profile, the one API call, git with the token, and the facts both read.
# Kept apart from onedev.sh so that the merge script sources only what it
# runs: the trust-chain check of the merge scripts (tests/harness_trust.py)
# reads every sourced file, and the review half runs the kit's command line.
#
# Reads the caller's variables: REVIEW_ONEDEV_ENV (the agent's env file),
# origin_url, pr (number), repo_dir (the target clone).
# Sets, in forge_profile: slug (project path), REVIEW_LOGIN, OD_URL, OD_TOKEN.
#
# shellcheck shell=sh
# shellcheck disable=SC2154  # origin_url, pr, repo_dir: the caller's

# One line of ours in a verdict comment; see onedev.sh.
# shellcheck disable=SC2034  # read by onedev.sh and onedev-merge.sh
OD_VERDICT_RE='<!-- onedev-review-verdict state=(APPROVED|CHANGES_REQUESTED) head=([0-9a-f]{40}) -->'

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

# F3. Fetch the head of the pull request into the local ref $1.
forge_fetch_head() {
    forge_git -C "$repo_dir" fetch -q origin "+refs/pulls/$pr/head:$1"
}
