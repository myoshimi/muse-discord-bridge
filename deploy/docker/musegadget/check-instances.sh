#!/usr/bin/env bash
# Offline preflight for the contained Compose projects (#54). Keep resolved
# configs (including tokens) in a pipe, never a command line, log or temp file.
set -euo pipefail
cd "$(dirname "$0")"
unset COMPOSE_PROJECT_NAME COMPOSE_ENV_FILES BRIDGE_INSTANCE_NAME
export COMPOSE_DISABLE_ENV_FILE=1 LC_ALL=C
directory=/etc/muse-discord-bridge
image=${BRIDGE_CHECK_IMAGE:-muse-discord-bridge:local}
if (( $# < 2 )); then
    echo 'Usage: check-instances.sh [--include-default] NAME [NAME ...] (at least two projects)' >&2
    exit 2
fi

configs() {
    local i=0 name file project
    local -a files
    printf '['
    for name in "$@"; do
        i=$((i + 1))
        files=(-f compose.yaml)
        if [[ $i == 1 && $name == --include-default ]]; then
            name=''
            file="$directory/env"
            project=muse-discord-bridge-contained
        elif [[ $name =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]]; then
            file="$directory/$name.env"
            project="muse-contained-$name"
            files+=(-f compose.multi.yaml)
        else
            echo "ERROR project $i: invalid instance name" >&2
            return 2
        fi
        if [[ -z $(find "$file" -prune -type f -user "$(id -u)" -links 1 \
                     \( -perm 0600 -o -perm 0400 \) -print 2>/dev/null) ]]; then
            echo "ERROR project $i: check env file, owner, links and permissions" >&2
            return 2
        fi

        # Older Compose versions may resolve env_file even with --no-env-resolution.
        # Request the unexpanded template to check the source as well as the result.
        if (( i > 1 )); then printf ','; fi
        printf '["%s",' "$name"
        BRIDGE_INSTANCE_NAME="$name" docker compose -p "$project" "${files[@]}" \
            config --no-interpolate --no-env-resolution --format json 2>/dev/null
        printf ','
        BRIDGE_INSTANCE_NAME="$name" docker compose -p "$project" "${files[@]}" \
            config --format json 2>/dev/null
        printf ']'
    done
    printf ']'
}

configs "$@" | docker run --rm -i --pull never --network none --read-only --cap-drop ALL \
    --security-opt no-new-privileges --entrypoint python "$image" -I \
    -m muse_discord_bridge.multi_setup "$directory"
