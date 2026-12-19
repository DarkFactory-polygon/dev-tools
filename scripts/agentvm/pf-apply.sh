#!/bin/sh
# Installed as /usr/local/libexec/darkfactory/agentvm-pf-apply, run by launchd as root at
# boot and every 60 s: enables pf if it is off and (re)loads the agent VM anchor, so a
# reload of /etc/pf.conf by macOS or a `pfctl -d` is undone within a minute.
set -eu
ANCHOR="com.apple/250.DarkFactoryAgentVM"
RULES="/usr/local/etc/darkfactory/agentvm.pf.conf"
/sbin/pfctl -s info 2>/dev/null | grep -q '^Status: Enabled' || /sbin/pfctl -E >/dev/null 2>&1
/sbin/pfctl -q -a "$ANCHOR" -f "$RULES"
