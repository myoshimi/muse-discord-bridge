#!/usr/bin/env bash
# Two unpaired, isolated Compose projects. Run after building both local images.
set -euo pipefail
cd "$(dirname "$0")"
unset COMPOSE_PROJECT_NAME BRIDGE_INSTANCE_NAME PYTHONOPTIMIZE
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
if docker compose -f compose.yaml -f compose.multi.yaml config --no-env-resolution >/dev/null 2>&1; then
    echo "missing instance name unexpectedly accepted" >&2
    exit 1
fi
for side in a b; do
    id="$prefix-$side"
    BRIDGE_INSTANCE_NAME="$id" docker compose -f compose.yaml -f compose.multi.yaml \
        config --no-env-resolution --format json | python3 -c '
import json, sys
c = json.load(sys.stdin)
name = sys.argv[1]
project = "muse-contained-" + name
assert c["name"] == project
bridge = c["services"]["bridge"]
assert bridge["container_name"] == project + "-bridge"
assert [e["path"] for e in bridge["env_file"]] == ["/etc/muse-discord-bridge/" + name + ".env"]
assert bridge["environment"]["BRIDGE_INSTANCE_NAME"] == name
assert c["volumes"]["bridge-data"]["external"]
for key, volume in c["volumes"].items():
    assert volume["name"] == project + "_" + key
' "$id"
    stack "$side" config --format json | python3 -c '
import json, sys
c = json.load(sys.stdin)
assert not c["services"]["bridge"].get("env_file")
for service in c["services"].values():
    assert service["network_mode"] == "none"
    assert "DISCORD_BOT_TOKEN" not in service.get("environment", {})
for key, volume in c["volumes"].items():
    assert not volume.get("external") and volume["name"] == sys.argv[1] + "_" + key
' "muse-contained-$id"
done
trap cleanup EXIT
for side in a b; do
    stack "$side" up --no-build --pull never -d
done
for side in a b; do
    stack "$side" exec -T bridge python /check/check_socket.py
done
before=$(stack a ps -q bridge)
stack a restart --timeout 2 musegadget
test -n "$before"
test "$before" = "$(stack a ps -q bridge)"
stack a exec -T bridge python /check/check_socket.py
stack b exec -T bridge python /check/check_socket.py
