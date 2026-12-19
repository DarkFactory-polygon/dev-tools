#!/bin/sh
# Installed as /usr/local/libexec/darkfactory/agentvm-pf-status (root, read-only; the owner
# may run it without a password). Exit 0 only when pf is enabled and the anchor holds the
# _agentvm block rules; prints the rules. Agent VM tooling refuses to start without it.
set -u
ANCHOR="com.apple/250.DarkFactoryAgentVM"
/sbin/pfctl -s info 2>/dev/null | grep -q '^Status: Enabled' || { echo "pf is disabled" >&2; exit 1; }
rules=$(/sbin/pfctl -a "$ANCHOR" -v -s rules 2>/dev/null)
printf '%s\n' "$rules"
printf '%s\n' "$rules" | grep -q 'agentvm_private4.*user' \
  || { echo "anchor $ANCHOR has no _agentvm rules" >&2; exit 1; }
