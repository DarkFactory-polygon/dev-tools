#!/bin/sh
# Host-side egress filter for the DarkFactory agent VMs. Run once, as root:
#   sudo scripts/agentvm/install-host-filter.sh
# Idempotent. Undo with uninstall-host-filter.sh. Runbook: docs/runbooks/agent-vm-host-filter.md
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
VMS="${AGENTVM_VMS:-claude-agent codex-agent}"
VM_USER=_agentvm
VM_ID=470
VM_HOME=/private/var/agentvm
LIMACTL=/opt/homebrew/bin/limactl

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
  find -P "$t" -xdev \( -type d -o -type f \) -exec chflags -h nouchg,noschg,nouappnd,nosappnd {} +
  find -P "$t" -xdev \( -type d -o -type f \) -exec chmod -h -N {} + 2>/dev/null || true
  find -P "$t" -xdev \( -type d -o -type f \) -exec chmod -h u-s,g-s,go-w {} +
  find -P "$t" -xdev \( -type d -o -type f \) -exec chown -h "$1" {} +
  mv "$t" "$2"; cd /; rmdir "$stage"
}
[ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }
OWNER=${SUDO_USER:?run with sudo from the owner account}
OWNER_HOME=$(dscl . -read "/Users/$OWNER" NFSHomeDirectory | awk '{print $2}')

running=$(sudo -u "$OWNER" "$LIMACTL" list --format '{{.Name}} {{.Status}}' 2>/dev/null | awk '$2=="Running"{print $1}')
for vm in $VMS; do
  case " $running " in *" $vm "*) echo "stop $vm first: limactl stop $vm" >&2; exit 1;; esac
done

if vm_processes; then
  echo "VMs of $VM_USER run; stop them: sudo -u $VM_USER -H $LIMACTL stop <vm>" >&2; exit 1
fi

# Root works in the home of _agentvm below: no process of it may be there to swap a path,
# none may start, and a link it planted earlier is refused.
rm -f /etc/sudoers.d/darkfactory-agentvm
if id -u "$VM_USER" >/dev/null 2>&1; then stop_user; fi
for p in "$VM_HOME" "$VM_HOME/.lima" "$VM_HOME/.lima/_config" "$VM_HOME/.lima/_config/user" \
  "$VM_HOME/.lima/_config/user.pub"; do
  [ ! -L "$p" ] || { echo "refusing, $p is a link" >&2; exit 1; }
done

echo "1/5 user $VM_USER (uid $VM_ID): the VM processes run as it, and pf matches it"
if ! dscl . -read "/Groups/$VM_USER" >/dev/null 2>&1; then
  dscl . -create "/Groups/$VM_USER" PrimaryGroupID "$VM_ID"
  dscl . -create "/Groups/$VM_USER" RealName "DarkFactory agent VMs"
fi
if ! dscl . -read "/Users/$VM_USER" >/dev/null 2>&1; then
  dscl . -create "/Users/$VM_USER" UniqueID "$VM_ID"
  dscl . -create "/Users/$VM_USER" PrimaryGroupID "$VM_ID"
  dscl . -create "/Users/$VM_USER" UserShell /usr/bin/false
  dscl . -create "/Users/$VM_USER" NFSHomeDirectory "$VM_HOME"
  dscl . -create "/Users/$VM_USER" RealName "DarkFactory agent VMs"
  dscl . -create "/Users/$VM_USER" Password '*'
  dscl . -create "/Users/$VM_USER" IsHidden 1
fi
install -d -o "$VM_USER" -g "$VM_USER" -m 700 "$VM_HOME" "$VM_HOME/.lima"

echo "2/5 pf anchor com.apple/250.DarkFactoryAgentVM, Seatbelt profile (no ICMP), helpers"
install -d -o root -g wheel -m 755 /usr/local/etc/darkfactory /usr/local/libexec/darkfactory
install -o root -g wheel -m 644 "$HERE/agentvm.pf.conf" /usr/local/etc/darkfactory/agentvm.pf.conf
install -o root -g wheel -m 644 "$HERE/agentvm.sb" /usr/local/etc/darkfactory/agentvm.sb
install -o root -g wheel -m 755 "$HERE/limactl-sandboxed.sh" /usr/local/libexec/darkfactory/agentvm-limactl
install -o root -g wheel -m 755 "$HERE/pf-apply.sh" /usr/local/libexec/darkfactory/agentvm-pf-apply
install -o root -g wheel -m 755 "$HERE/pf-status.sh" /usr/local/libexec/darkfactory/agentvm-pf-status

echo "3/5 LaunchDaemon com.darkfactory.agentvm-pf: loads the anchor at boot and every 60 s"
PLIST=/Library/LaunchDaemons/com.darkfactory.agentvm-pf.plist
launchctl bootout system "$PLIST" 2>/dev/null || true
install -o root -g wheel -m 644 "$HERE/com.darkfactory.agentvm-pf.plist" "$PLIST"
launchctl bootstrap system "$PLIST"
sleep 2

echo "4/5 move the VMs to $VM_HOME/.lima (disks keep the guest logins)"
install -d -o "$VM_USER" -g "$VM_USER" -m 700 "$VM_HOME/.lima/_config"
for f in user user.pub; do
  [ -e "$VM_HOME/.lima/_config/$f" ] || cp -p "$OWNER_HOME/.lima/_config/$f" "$VM_HOME/.lima/_config/$f"
done
for vm in $VMS; do
  src="$OWNER_HOME/.lima/$vm" dst="$VM_HOME/.lima/$vm"
  if [ -d "$dst" ]; then echo "  $vm already moved"; continue; fi
  [ -d "$src" ] || { echo "  $vm not found in $OWNER_HOME/.lima, skipped"; continue; }
  mv "$src" "$dst"
  rm -f "$dst"/*.sock "$dst"/*.pid "$dst"/ssh.config
  # Lima derives the guest user from the host user; keep the existing guest user `lima`.
  grep -q '^user:' "$dst/lima.yaml" || cat >> "$dst/lima.yaml" <<'YAML'
# Pinned by install-host-filter.sh: the VM now runs as _agentvm on the host.
user:
  name: lima
  comment: lima
  home: /home/lima.guest
  uid: 501
YAML
  echo "  $vm moved"
done
safe_chown "$VM_USER:$VM_USER" "$VM_HOME/.lima"

echo "5/5 sudoers: $OWNER may run the sandboxed limactl as $VM_USER and read the filter state"
tmp=$(mktemp)
sed "s/@OWNER@/$OWNER/" "$HERE/sudoers.in" > "$tmp"
visudo -cf "$tmp" >/dev/null
install -o root -g wheel -m 440 "$tmp" /etc/sudoers.d/darkfactory-agentvm
rm -f "$tmp"


echo
/usr/local/libexec/darkfactory/agentvm-pf-status >/dev/null && echo "filter active" || { echo "filter NOT active" >&2; exit 1; }
echo "Start a VM with: sudo -u $VM_USER -H /usr/local/libexec/darkfactory/agentvm-limactl start claude-agent"
echo "Then, as $OWNER, take root away from the guests: scripts/agentvm/guest-root.sh lock $VMS"
