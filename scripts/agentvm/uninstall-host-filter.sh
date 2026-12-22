#!/bin/sh
# Undo install-host-filter.sh:  sudo scripts/agentvm/uninstall-host-filter.sh [--restore-vms] [--delete-user]
# Stops the VMs first. --restore-vms moves them back to the owner's ~/.lima. pf itself stays
# enabled (macOS's own anchors are unaffected); only this anchor is flushed.
set -eu
VMS="${AGENTVM_VMS:-claude-agent codex-agent}"
VM_USER=_agentvm VM_HOME=/private/var/agentvm LIMACTL=/opt/homebrew/bin/limactl
ANCHOR=com.apple/250.DarkFactoryAgentVM PLIST=/Library/LaunchDaemons/com.darkfactory.agentvm-pf.plist
# macOS keeps agents of its own (cfprefsd, lsd, secd) for a user long after its VMs stopped,
# so only these processes mean that a VM runs.
vm_processes() { pgrep -u _agentvm -f 'limactl|com.apple.Virtualization' >/dev/null 2>&1; }

# Ends every process of _agentvm, macOS's agents too. Call it only when no VM runs.
stop_user() {
  tries=0
  while :; do
    launchctl bootout "user/$(id -u _agentvm)" 2>/dev/null || true
    pkill -KILL -u _agentvm 2>/dev/null || true; pkill -KILL -U _agentvm 2>/dev/null || true
    sleep 1
    pgrep -u _agentvm >/dev/null 2>&1 || pgrep -U _agentvm >/dev/null 2>&1 || return 0
    tries=$((tries+1))
    [ $tries -lt 10 ] || { echo "_agentvm processes survive" >&2; exit 1; }
  done
}

# chown a tree that _agentvm controlled. Every _agentvm process and launchd job is stopped,
# then the tree is moved into a fresh root-only (0700) staging directory, where no
# _agentvm process can reach it, and checked and chowned there before it is moved back.
# Sockets are removed; any entry that is not a directory or a single-link regular file
# (a planted hard or symbolic link) aborts; ACLs, immutable/append flags, setuid/setgid
# and group/other write are stripped before the owner changes.
safe_chown() {  # owner:group dir
  stop_user
  # The staging parent is root-owned on the same volume, so _agentvm can rename nothing on
  # the path; paths below are relative to the stage itself.
  install -d -o root -g wheel -m 700 "${AGENTVM_STAGE_ROOT:-/private/var/db/darkfactory-agentvm}"
  stage=$(mktemp -d "${AGENTVM_STAGE_ROOT:-/private/var/db/darkfactory-agentvm}/stage.XXXXXX")
  mv "$2" "$stage/t"
  cd "$stage"
  t=./t
  find -P "$t" -xdev -type s -delete
  bad=$(find -P "$t" -xdev ! -type d ! \( -type f -links 1 \) -print)
  if [ -n "$bad" ]; then
    printf 'refusing, not a directory or single-link file (left in %s):
%s
' "$stage" "$bad" >&2
    exit 1
  fi
  # Run state of the old home. Deleted only here: before the check above, a planted link
  # in place of the VM directory would aim this at another directory.
  find -P "$t" -xdev -maxdepth 2 -type f \( -name '*.pid' -o -name ssh.config \) -delete
  find -P "$t" -xdev \( -type d -o -type f \) -exec chflags -h nouchg,noschg,nouappnd,nosappnd {} +
  find -P "$t" -xdev \( -type d -o -type f \) -exec chmod -h -N {} + 2>/dev/null || true
  find -P "$t" -xdev \( -type d -o -type f \) -exec chmod -h u-s,g-s,go-w {} +
  find -P "$t" -xdev \( -type d -o -type f \) -exec chown -h "$1" {} +
  mv "$t" "$2"; cd /; rmdir "$stage"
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
i=0; while vm_processes && [ $i -lt 30 ]; do sleep 1; i=$((i+1)); done
if vm_processes; then echo "VMs of $VM_USER still run, nothing changed" >&2; exit 1; fi
stop_user  # before anything is removed: if it fails, the filter is still whole
rm -f /etc/sudoers.d/darkfactory-agentvm  # no new _agentvm process from here on
launchctl bootout system "$PLIST" 2>/dev/null || true
rm -f "$PLIST"
pfctl -q -a "$ANCHOR" -F all 2>/dev/null || true
rm -f /etc/sudoers.d/darkfactory-agentvm /usr/local/etc/darkfactory/agentvm.pf.conf \
  /usr/local/etc/darkfactory/agentvm.sb /usr/local/libexec/darkfactory/agentvm-limactl \
  /usr/local/libexec/darkfactory/agentvm-pf-apply /usr/local/libexec/darkfactory/agentvm-pf-status
echo "filter removed"

if [ $restore -eq 1 ]; then
  for vm in $VMS; do
    src="$VM_HOME/.lima/$vm" dst="$OWNER_HOME/.lima/$vm"
    [ -d "$src" ] || continue
    [ -e "$dst" ] && { echo "$dst exists, $vm left in $src" >&2; continue; }
    mv "$src" "$dst"; safe_chown "$OWNER:staff" "$dst"
    echo "$vm restored to $dst"
  done
fi
if [ $delete_user -eq 1 ]; then
  # A VM left here (name taken in ~/.lima, or not in VMS) would lose its disk with the home.
  for left in "$VM_HOME"/.lima/*/lima.yaml; do
    [ -e "$left" ] || continue
    echo "user $VM_USER kept: ${left%/lima.yaml} was not restored" >&2; exit 1
  done
  rm -rf "$VM_HOME"; dscl . -delete "/Users/$VM_USER"; dscl . -delete "/Groups/$VM_USER"
  echo "user $VM_USER deleted"
fi
