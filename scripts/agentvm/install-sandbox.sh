#!/bin/bash
# Install the test sandbox (rootless podman + sandbox-run) in an author VM.
# Run on the Mac as the owner, with the bell stopped:
#   scripts/agentvm/install-sandbox.sh claude-agent
# It unlocks the guest root (guest-root.sh), installs, and locks it again, also
# when a step fails. Re-run it after a change in scripts/agentvm/sandbox/: the
# broker refuses a VM whose installed files differ from the checkout's.
# The VM is left stopped.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
[ $# -eq 1 ] || { sed -n '2,4p' "$0" >&2; exit 2; }
vm=$1
L=(sudo -n -u _agentvm -H "${AGENTVM_LIMACTL:-/usr/local/libexec/darkfactory/agentvm-limactl}")
[ -z "${AGENTVM_NO_SUDO:-}" ] || L=("$AGENTVM_LIMACTL")   # a test VM of the caller

relock() {
    "$here/guest-root.sh" lock "$vm" \
        || echo "$vm: guest root is NOT locked; run guest-root.sh lock $vm" >&2
}
trap relock EXIT
"$here/guest-root.sh" unlock "$vm" || exit 1
"${L[@]}" start --tty=false --timeout 5m "$vm" > /dev/null 2>&1 \
    || { echo "$vm: start failed" >&2; exit 1; }

# As root in the guest: packages, the user manager of `agent` (cgroup limits need
# it), and the files, owned by root so that the agent cannot change them.
# shellcheck disable=SC2016  # expanded in the guest
as_root='set -eu
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends podman uidmap passt crun \
    netavark aardvark-dns catatonit dbus-user-session fuse-overlayfs > /dev/null
loginctl enable-linger agent
d=$(mktemp -d); trap "rm -rf \"$d\"" EXIT
tar -xf - -C "$d"
install -o root -g root -m 755 "$d/sandbox-run" "$d/sandbox-deps" /usr/local/bin/
s=/usr/local/share/df-sandbox
install -d -o root -g root -m 755 "$s" "$s/home" "$s/home/.config"
rm -f "$s/image-id"   # no run until the new image is built
install -o root -g root -m 644 "$d/Containerfile" "$s/"'
# shellcheck disable=SC2016
as_agent='set -eu; cd /
s=/usr/local/share/df-sandbox; r=/run/user/$(id -u)
# As in sandbox-run: no podman setting and no cached layer of the agent.
env -i PATH=/usr/bin:/bin HOME="$s/home" XDG_CONFIG_HOME="$s/home/.config" \
    XDG_DATA_HOME="$HOME/.local/share" XDG_RUNTIME_DIR="$r" \
    DBUS_SESSION_BUS_ADDRESS="unix:path=$r/bus" \
    podman build -q --no-cache --pull=always -t localhost/df-sandbox /usr/local/share/df-sandbox'
# The image by its id, in a file of root: a tag could be moved later.
# shellcheck disable=SC2016
pin='set -eu; id=$(cat); echo "$id" | grep -Eqx "[0-9a-f]{64}"
echo "$id" > /usr/local/share/df-sandbox/image-id'

COPYFILE_DISABLE=1 tar --no-xattrs -cf - -C "$here/sandbox" sandbox-run sandbox-deps Containerfile \
    | "${L[@]}" shell --workdir / "$vm" sudo sh -c "$as_root" \
    || { echo "$vm: install failed" >&2; exit 1; }
image=$("${L[@]}" shell --workdir / "$vm" sudo -u agent -H sh -c "$as_agent" \
    < /dev/null | tail -n 1) \
    && printf '%s\n' "$image" \
    | "${L[@]}" shell --workdir / "$vm" sudo sh -c "$pin" \
    || { echo "$vm: image build failed" >&2; exit 1; }
echo "$vm: sandbox installed"
