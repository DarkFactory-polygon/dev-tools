#!/bin/bash
# Root inside the agent VMs, decided on the host. Run as the owner:
#   scripts/agentvm/guest-root.sh lock   claude-agent codex-agent   # the normal state
#   scripts/agentvm/guest-root.sh unlock claude-agent               # for maintenance
#   scripts/agentvm/guest-root.sh status claude-agent
# cloud-init gives Lima's guest user `lima` passwordless root and re-adds that rule when it
# is edited, so the lock is a later sudoers file (the last match wins) that leaves `lima`
# only the step down to `agent`. A provision script in lima.yaml writes it as root at every
# boot; lima.yaml is on the Mac, where nothing in the guest can change it.
# lock/unlock restart the VM and leave it stopped. status needs a running VM.
set -uo pipefail
L=(sudo -n -u _agentvm -H "${AGENTVM_LIMACTL:-/usr/local/libexec/darkfactory/agentvm-limactl}")
[ -z "${AGENTVM_NO_SUDO:-}" ] || L=("$AGENTVM_LIMACTL")   # a test VM of the caller

LOCKED_RULES='lima ALL=(ALL:ALL) !ALL
lima ALL=(agent) NOPASSWD: ALL'
UNLOCKED_RULES='# unlocked for maintenance: the cloud-init rule for lima applies'

provision() {  # rules -> the guest script, run as root at every boot
  cat <<EOF
#!/bin/sh
set -eu
t=\$(mktemp /etc/sudoers.d/.agentvm.XXXXXX)
cat > "\$t" <<'RULES'
# Written at every boot from lima.yaml on the host (dev-tools scripts/agentvm/guest-root.sh).
$1
RULES
chmod 440 "\$t"
visudo -cf "\$t"
mv "\$t" /etc/sudoers.d/zz-darkfactory-agentvm
EOF
}

guest() { "${L[@]}" shell --workdir / "$@" </dev/null; }

status() {  # vm -> 0 locked, 1 unlocked, 2 unknown
  local out
  out=$(guest "$1" -- sh -c \
    'sudo -n -u agent true && echo agent; sudo -n true && echo root; echo end' 2>/dev/null)
  case $out in
    $'agent\nend') echo "$1: locked";;
    $'agent\nroot\nend') echo "$1: unlocked (lima has root)"; return 1;;
    *) echo "$1: unknown (not running, or lima cannot become agent)"; return 2;;
  esac
}

set_mode() {  # vm rules expected-status
  local vm=$1 expr got
  expr=$(python3 -c 'import json, sys
print(".provision = " + json.dumps([{"mode": "system", "script": sys.argv[1]}]))' \
    "$(provision "$2")") || return 1
  "${L[@]}" stop "$vm" >/dev/null 2>&1
  "${L[@]}" edit --tty=false --set "$expr" "$vm" >/dev/null 2>&1 \
    || { echo "$vm: limactl edit failed" >&2; return 1; }
  "${L[@]}" start --tty=false --timeout 5m "$vm" >/dev/null 2>&1 \
    || { echo "$vm: start failed" >&2; return 1; }
  status "$vm"; got=$?
  "${L[@]}" stop "$vm" >/dev/null 2>&1 || { echo "$vm: stop failed" >&2; return 1; }
  [ "$got" -eq "$3" ]
}

[ $# -ge 2 ] || { sed -n '3,5p' "$0" >&2; exit 2; }
mode=$1; shift
rc=0
for vm in "$@"; do
  case $mode in
    lock) set_mode "$vm" "$LOCKED_RULES" 0 || rc=1;;
    unlock) set_mode "$vm" "$UNLOCKED_RULES" 1 || rc=1;;
    status) status "$vm" || rc=1;;
    *) echo "unknown mode $mode" >&2; exit 2;;
  esac
done
exit $rc
