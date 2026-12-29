#!/bin/bash
# Prove what `sandbox-run` cannot do, on a running VM that has it installed:
#   scripts/agentvm/prove-sandbox.sh claude-agent
# It runs hostile commands in the sandbox as the agent would. Every line must say
# PASS; the exit code is 1 otherwise. It leaves nothing behind in the VM.
set -uo pipefail
[ $# -eq 1 ] || { sed -n '2,3p' "$0" >&2; exit 2; }
vm=$1
L=(sudo -n -u _agentvm -H "${AGENTVM_LIMACTL:-/usr/local/libexec/darkfactory/agentvm-limactl}")
[ -z "${AGENTVM_NO_SUDO:-}" ] || L=("$AGENTVM_LIMACTL")   # a test VM of the caller

# shellcheck disable=SC2016  # expanded in the guest
probe='set -u
ws=$(mktemp -d "$HOME/work/proof-XXXXXX"); cd "$ws" || exit 1
trap "rm -rf \"$ws\" \"$ws.sandbox.jsonl\"" EXIT
git init -q; echo tracked > tracked.txt; echo "*.key" > .gitignore; echo x > hidden.key
git add tracked.txt .gitignore; echo new > new.txt
bad=0
check() {  # name, wanted exit (0 | fail), command...
    local name=$1 want=$2 code; shift 2
    sandbox-run "$@" > out.log 2>&1; code=$?
    mv out.log "$ws.log"
    if { [ "$want" = 0 ] && [ $code -eq 0 ]; } || { [ "$want" = fail ] && [ $code -ne 0 ]; } \
        || [ "$want" = "$code" ]; then echo "PASS $name"
    else echo "FAIL $name (exit $code): $(tail -c 300 "$ws.log")"; bad=1; fi
    rm -f "$ws.log"
}
check "the tree goes in, new files too"      0    test -f tracked.txt -a -f new.txt
check "ignored files stay out"               fail test -e hidden.key
check "the home of agent is not there"       fail test -e "$HOME"
check "it does not run as agent or root"     0    sh -c "test \$(id -u) = 1000 && grep -Eq \"^ *0 +$(id -u) +1$\" /proc/self/uid_map"
check "no interface but loopback"            0    sh -c "test \"\$(ls /sys/class/net)\" = lo"
# Exit 0 only if the connection was tried and failed: a probe that cannot start
# is no proof.
refused="import socket, sys
try:
    socket.create_connection((sys.argv[1], int(sys.argv[2])), 5)
except OSError:
    sys.exit(0)
sys.exit(1)"
check "no internet"                          0    uv run -q --no-cache --no-project python -c "$refused" 1.1.1.1 443
check "no DNS"                               fail getent hosts pypi.org
check "no way to the VM"                     0    uv run -q --no-cache --no-project python -c "$refused" 192.168.5.15 22
check "no capability"                        0    grep -q "^CapEff:.0000000000000000$" /proc/self/status
check "no new privileges"                    0    grep -q "^NoNewPrivs:.1$" /proc/self/status
check "the root file system is read-only"    fail touch /usr/x
check "memory is limited"                    137  uv run -q --no-cache --no-project python -c "b = bytearray(3 << 30)"
check "Rust compiles without a network"      0    sh -c "export CARGO_HOME=/tmp/c CARGO_TARGET_DIR=/tmp/t; cargo new -q /tmp/x && cd /tmp/x && cargo run -q"
check "processes are limited"                0    sh -c "test \$(cat /sys/fs/cgroup/pids.max) = 512"
# A child that ends before its own child leaves an orphan to process 1.
orphans="import os
for _ in range(600):
    child = os.fork()
    if child == 0:
        os.fork()
        os._exit(0)
    assert os.waitpid(child, 0)[1] == 0"
check "ended processes do not use up the limit" 0 uv run -q --no-cache --no-project python -c "$orphans"
check "CPU is limited"                       0    sh -c "test \"\$(cat /sys/fs/cgroup/cpu.max)\" = \"200000 100000\""
SANDBOX_LIMIT_S=5 check "time is limited"    124  sleep 60
check "a write in the sandbox"               0    sh -c "echo changed > tracked.txt; rm new.txt"
if [ "$(cat tracked.txt)" = tracked ] && [ -f new.txt ]; then echo "PASS the work tree is unchanged"
else echo "FAIL the work tree changed"; bad=1; fi
# Files the agent can write must not reach what runs in the VM itself.
printf "%s\n" "open(\"$ws/escaped\", \"w\")" > json.py
check "a module of the tree"                 0    true
if [ -e escaped ]; then echo "FAIL json.py of the tree ran in the VM"; bad=1
else echo "PASS json.py of the tree did not run in the VM"; fi
conf="$HOME/.config/containers"
if [ -e "$conf" ]; then echo "FAIL $conf exists: look at it, then remove it"; bad=1; else
    mkdir -p "$conf"
    printf "[containers]\nvolumes = [\"%s:/leak\"]\n" "$HOME" > "$conf/containers.conf"
    echo "$HOME:/leak" > "$conf/mounts.conf"
    check "podman settings of agent are ignored" 0 sh -c "test ! -e /leak"
    rm -f "$conf/containers.conf" "$conf/mounts.conf"; rmdir "$conf"
fi
mkdir dir; echo x > dir/f; git add dir/f; rm dir/f; rmdir dir
out=$(mktemp -d "$HOME/work/out-XXXXXX"); echo secret > "$out/f"; ln -s "$out" dir
check "a linked directory brings nothing in" 0    sh -c "test ! -e dir/f"
rm -f dir "$out/f"; rmdir "$out"
nl=$(printf "d\nx"); nl=${nl%x}   # a directory name that ends in a newline
mkdir "$nl"; echo x > "${nl}/f"; git add "${nl}/f"; rm "${nl}/f"; rmdir "$nl"
mkdir "$ws.out"; echo secret > "$ws.out/f"; ln -s "$ws.out" "$nl"
check "nor does one with a newline in its name" 0 sh -c "! cat d*/f"
rm -f "$nl" "$ws.out/f"; rmdir "$ws.out"
printf "#!/bin/sh\n" > run.sh; chmod 755 run.sh; ln -s tracked.txt link
check "modes and links are kept"             0    sh -c "test -x run.sh && test -L link"
git config core.worktree "$HOME"
check "git settings cannot move the tree"    0    sh -c "test -f tracked.txt && test ! -e work"
git config --unset core.worktree
check "the exit code is the command'"'"'s"   7    sh -c "exit 7"
if [ -z "$(podman ps -aq)" ]; then echo "PASS no container is left"; else echo "FAIL containers left"; bad=1; fi
if [ -w /usr/local/bin/sandbox-run ]; then echo "FAIL the agent can write sandbox-run"; bad=1
else echo "PASS the agent cannot change sandbox-run"; fi
exit $bad'
"${L[@]}" shell --workdir / "$vm" sudo -u agent -H env \
    PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin bash -c \
    'export XDG_RUNTIME_DIR=/run/user/$(id -u); eval "$1"' prove "$probe" < /dev/null
