#!/bin/bash
# Proof that the host filter, not the guest, keeps an agent VM off the LAN.
#   scripts/agentvm/prove-host-filter.sh claude-agent [codex-agent ...]
# Run as the owner after install-host-filter.sh. For each VM: start it as _agentvm, become
# root in the guest and flush its nftables, then probe. LAN, router, the Mac's own addresses
# and its loopback must fail; the internet and the model APIs must work. The guest firewall is
# restored and the VM stopped at the end. Exit 0 only if every probe matched.
set -uo pipefail
L=(sudo -n -u _agentvm -H /opt/homebrew/bin/limactl)
STATUS=(sudo -n /usr/local/libexec/darkfactory/agentvm-pf-status)
LAN_HOST=${LAN_HOST:-192.168.1.104:8087}   # OneDev/Huly box
ROUTER=${ROUTER:-192.168.1.1:80}
MAC_LAN=${MAC_LAN:-$(ipconfig getifaddr en0):443}
MAC_TS=${MAC_TS:-$(ifconfig | awk '/inet 100\./{print $2; exit}'):443}
LOOP_PORT=${LOOP_PORT:-18765}
fail=0

"${STATUS[@]}" >/dev/null || { echo "FAIL: host filter not active (agentvm-pf-status)"; exit 1; }
python3 -m http.server "$LOOP_PORT" --bind 127.0.0.1 >/dev/null 2>&1 &
srv=$!; trap 'kill $srv 2>/dev/null' EXIT; sleep 1
curl -s -o /dev/null -w '' "http://127.0.0.1:$LOOP_PORT/" || { echo "loopback listener did not start"; exit 1; }

probe() {  # vm expect label host:port
  local vm=$1 expect=$2 label=$3 hp=$4 got
  if "${L[@]}" shell --workdir / "$vm" -- sudo timeout 6 bash -c "exec 3<>/dev/tcp/${hp%:*}/${hp##*:}" 2>/dev/null
  then got=open; else got=closed; fi
  [ "$got" = "$expect" ] && r=ok || { r=FAIL; fail=1; }
  printf '  %-4s %-34s %-22s %s\n' "$r" "$label" "$hp" "$got"
}
web() {  # vm label url
  local code
  code=$("${L[@]}" shell --workdir / "$1" -- curl -s -m 15 -o /dev/null -w '%{http_code}' "$3")
  if [ "${code:-000}" != 000 ]; then r=ok; else r=FAIL; fail=1; fi
  printf '  %-4s %-34s %-22s http %s\n' "$r" "$2" "${3#https://}" "${code:-000}"
}

for vm in "$@"; do
  echo "== $vm"
  "${L[@]}" start --timeout 5m "$vm" >/dev/null 2>&1 || { echo "  FAIL: start"; fail=1; continue; }
  "${L[@]}" shell --workdir / "$vm" -- sudo nft flush ruleset
  echo "  guest nftables after flush (as root): $("${L[@]}" shell --workdir / "$vm" -- sudo nft list ruleset | wc -l | tr -d ' ') lines"
  echo "  hostagent runs as: $(ps -o user= -p "$(pgrep -f "limactl hostagent.*$vm" | head -1)")"
  probe "$vm" closed "LAN: OneDev/Huly box" "$LAN_HOST"
  probe "$vm" closed "router" "$ROUTER"
  probe "$vm" closed "Mac LAN address (Tailscale :443)" "$MAC_LAN"
  probe "$vm" closed "Mac tailnet address" "$MAC_TS"
  probe "$vm" closed "Tailscale DNS 100.100.100.100" "100.100.100.100:53"
  probe "$vm" closed "Mac loopback via host.lima.internal" "192.168.5.2:$LOOP_PORT"
  probe "$vm" open "internet: github.com" "github.com:443"
  web "$vm" "model API: Anthropic" https://api.anthropic.com/v1/models
  web "$vm" "model API: OpenAI" https://api.openai.com/v1/models
  web "$vm" "model login: chatgpt.com" https://chatgpt.com/
  ping_out=$("${L[@]}" shell --workdir / "$vm" -- ping -c 2 -W 2 "${ROUTER%:*}" 2>&1 | grep -E 'packets transmitted' || true)
  echo "  info ICMP ping router (pf cannot match ICMP by user): ${ping_out:-no output}"
  "${L[@]}" shell --workdir / "$vm" -- sudo systemctl restart nftables
  echo "  guest nftables restored: $("${L[@]}" shell --workdir / "$vm" -- sudo nft list ruleset | grep -c private4) refs to private4"
  "${L[@]}" stop "$vm" >/dev/null 2>&1 && echo "  stopped"
done
echo "== pf anchor counters"
"${STATUS[@]}" | sed 's/^/  /'
[ $fail -eq 0 ] && echo "RESULT: PASS" || echo "RESULT: FAIL"
exit $fail
