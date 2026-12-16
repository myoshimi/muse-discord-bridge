#!/usr/bin/env bash
# Two unpaired, isolated Compose projects. Run after building both local images.
set -euo pipefail
cd "$(dirname "$0")"
unset COMPOSE_PROJECT_NAME BRIDGE_INSTANCE_NAME PYTHONOPTIMIZE COMPOSE_ENV_FILES
export COMPOSE_DISABLE_ENV_FILE=1
prefix="test-$(python3 -c 'import secrets; print(secrets.token_hex(8))')"
stack() {
    local id="$prefix-$1"
    shift
    BRIDGE_INSTANCE_NAME="$id" docker compose -p "muse-contained-$id" \
        -f compose.yaml -f compose.multi.yaml -f compose.test.yaml "$@"
}
cleanup() {
    stack b down -v --timeout 2 || true
    stack a down -v --timeout 2 || true
}
# Compose v2 can read env_file even with --no-env-resolution (#95). Inspect the
# literal path, then interpolate only with the credential-free test overlay.
# shellcheck disable=SC2016  # Compare the literal Compose expression.
docker compose -f compose.yaml -f compose.multi.yaml config \
    --no-interpolate --no-env-resolution --format json | python3 -c '
import json, sys
c = json.load(sys.stdin)
env = c["services"]["bridge"]["env_file"]
assert [e["path"] for e in env] == ["/etc/muse-discord-bridge/${BRIDGE_INSTANCE_NAME}.env"]
assert c["volumes"]["bridge-data"]["external"]
'
if docker compose -f compose.yaml -f compose.multi.yaml -f compose.test.yaml \
        config --quiet >/dev/null 2>&1; then
    echo "missing instance name unexpectedly accepted" >&2
    exit 1
fi
for side in a b; do
    id="$prefix-$side"
    BRIDGE_INSTANCE_NAME="$id" docker compose -f compose.yaml -f compose.multi.yaml \
        -f compose.test.yaml config --format json | python3 -c '
import json, sys
c = json.load(sys.stdin)
name = sys.argv[1]
project = "muse-contained-" + name
assert c["name"] == project
bridge = c["services"]["bridge"]
assert bridge["container_name"] == project + "-bridge"
assert not bridge.get("env_file")
assert bridge["restart"] == "unless-stopped"
assert bridge["healthcheck"]["test"] == ["CMD", "python", "-m", "muse_discord_bridge.health"]
assert bridge["environment"]["BRIDGE_INSTANCE_NAME"] == name
for service in c["services"].values():
    assert service["network_mode"] == "none"
    assert "DISCORD_BOT_TOKEN" not in service.get("environment", {})
for key, volume in c["volumes"].items():
    assert not volume.get("external") and volume["name"] == project + "_" + key
' "$id"
done
if [[ ${1:-} == --config-only ]]; then
    echo "OK: isolated Compose configurations"
    exit 0
fi
wait_health() {
    local id="$1" expected="$2" state
    for _ in {1..45}; do
        state=$(docker inspect -f '{{.State.Health.Status}}' "$id")
        if [[ "$state" == "$expected" ]]; then
            echo "OK: $expected"
            return
        fi
        sleep 1
    done
    echo "Expected $expected, got $state" >&2
    return 1
}
check_reason() {
    docker inspect -f '{{json .State.Health.Log}}' "$a" | python3 -c '
import json, sys
result = json.load(sys.stdin)[-1]
assert result["ExitCode"] == 1 and result["Output"].strip() == sys.argv[1], sys.argv[1]
' "$1"
}
trap cleanup EXIT
for side in a b; do
    stack "$side" up --no-build --pull never -d
done
for side in a b; do
    stack "$side" exec -T bridge python /check/check_socket.py
done
a=$(stack a ps -q bridge)
b=$(stack b ps -q bridge)
wait_health "$a" healthy
wait_health "$b" healthy
started=$(docker inspect -f '{{.State.StartedAt}}' "$a")
stack a stop --timeout 2 musegadget
wait_health "$a" unhealthy
check_reason musegadget-unavailable
wait_health "$b" healthy
stack a start musegadget
wait_health "$a" healthy
stack a exec -T bridge python /check/check_socket.py
stack b exec -T bridge python /check/check_socket.py

# Deliver signals to the offline fixture only, without stopping the container.
trigger() {
    stack a exec -T bridge python -c 'import os, signal, sys; os.kill(1, signal.Signals[sys.argv[1]])' "$1"
}
trigger SIGUSR1
wait_health "$a" unhealthy
check_reason discord-disconnected
trigger SIGUSR2
wait_health "$a" healthy
test "$started" = "$(docker inspect -f '{{.State.StartedAt}}' "$a")"
test "$(docker inspect -f '{{.RestartCount}}' "$a")" = 0
echo "OK: both disconnects recovered without restarting the bridge"

# An actual exit with a failing status should trigger the Engine restart policy.
trigger SIGQUIT
for _ in {1..30}; do
    if [[ $(docker inspect -f '{{.RestartCount}}' "$a") != 0 ]]; then break; fi
    sleep 1
done
wait_health "$a" healthy
test "$(docker inspect -f '{{.RestartCount}}' "$a")" = 1
test "$(docker inspect -f '{{.RestartCount}}' "$b")" = 0
echo "OK: only the failed bridge restarted"
stack a stop --timeout 5 bridge
test "$(docker inspect -f '{{.State.Status}}' "$a")" = exited
test "$(docker inspect -f '{{.State.ExitCode}}' "$a")" = 0
wait_health "$b" healthy
echo "OK: manual stop respected"
