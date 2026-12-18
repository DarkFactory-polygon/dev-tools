#!/bin/sh
# Undo install-host-filter.sh:  sudo scripts/agentvm/uninstall-host-filter.sh [--restore-vms] [--delete-user]
# Stops the VMs first. --restore-vms moves them back to the owner's ~/.lima. pf itself stays
# enabled (macOS's own anchors are unaffected); only this anchor is flushed.
set -eu
VMS="${AGENTVM_VMS:-claude-agent codex-agent}"
VM_USER=_agentvm VM_HOME=/private/var/agentvm LIMACTL=/opt/homebrew/bin/limactl
ANCHOR=com.apple/250.DarkFactoryAgentVM PLIST=/Library/LaunchDaemons/com.darkfactory.agentvm-pf.plist
# chown a tree without following links: only directories and regular files with a single
# link, so a hard link planted in a tree a less privileged user controls cannot hand them
# (or the owner) a file outside it. Anything else is reported and left alone.
safe_chown() {  # owner:group dir
  find -P "$2" -xdev \( -type d -o \( -type f -links 1 \) \) -exec chown -h "$1" {} +
  find -P "$2" -xdev ! -type d ! \( -type f -links 1 \) ! -name '*.sock' -print | sed 's/^/  not chowned: /' >&2
}
[ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }
OWNER=${SUDO_USER:?run with sudo from the owner account}
OWNER_HOME=$(dscl . -read "/Users/$OWNER" NFSHomeDirectory | awk '{print $2}')
restore=0 delete_user=0
for a in "$@"; do case $a in --restore-vms) restore=1;; --delete-user) delete_user=1;; *) echo "unknown $a" >&2; exit 2;; esac; done
[ $delete_user -eq 0 ] || [ $restore -eq 1 ] || { echo "--delete-user needs --restore-vms" >&2; exit 2; }

for vm in $VMS; do
  [ -d "$VM_HOME/.lima/$vm" ] && sudo -u "$VM_USER" -H "$LIMACTL" stop "$vm" 2>/dev/null || true
done
launchctl bootout system "$PLIST" 2>/dev/null || true
rm -f "$PLIST"
pfctl -q -a "$ANCHOR" -F all 2>/dev/null || true
rm -f /etc/sudoers.d/darkfactory-agentvm /usr/local/etc/darkfactory/agentvm.pf.conf \
  /usr/local/libexec/darkfactory/agentvm-pf-apply /usr/local/libexec/darkfactory/agentvm-pf-status
echo "filter removed"

if [ $restore -eq 1 ]; then
  for vm in $VMS; do
    src="$VM_HOME/.lima/$vm" dst="$OWNER_HOME/.lima/$vm"
    [ -d "$src" ] || continue
    [ -e "$dst" ] && { echo "$dst exists, $vm left in $src" >&2; continue; }
    mv "$src" "$dst"; rm -f "$dst"/*.sock "$dst"/*.pid; safe_chown "$OWNER:staff" "$dst"
    echo "$vm restored to $dst"
  done
fi
if [ $delete_user -eq 1 ]; then
  rm -rf "$VM_HOME"; dscl . -delete "/Users/$VM_USER"; dscl . -delete "/Groups/$VM_USER"
  echo "user $VM_USER deleted"
fi
