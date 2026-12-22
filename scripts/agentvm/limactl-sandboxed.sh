#!/bin/sh
# Installed as /usr/local/libexec/darkfactory/agentvm-limactl (root-owned). The only
# limactl that the sudoers file lets the owner run as _agentvm: the hostagent it starts
# inherits the profile, so no VM of _agentvm runs without it.
exec /usr/bin/sandbox-exec -f /usr/local/etc/darkfactory/agentvm.sb \
  /opt/homebrew/bin/limactl "$@"
