# Container image for musegadget (the Linux client of the Muse Gadget SDK),
# so that the commands Muse runs (system.run, file.read, file.write) stay inside
# this container instead of the host.
#
# EXAMPLE, NOT TESTED AGAINST A REAL MUSE. Without a pairing it builds, and
# `musegadget info` / `musegadget doctor` / an unpaired `musegadget run` work
# (docs/research/2026-12-16-musegadget-in-docker.md). Pairing from the
# container and the connection to Muse have not been tried.
#
# Build (compose.yaml next to this file does it):
#   docker build -t musegadget:local deploy/docker/musegadget
#
# No SDK token, pairing or identity goes into the image: they live in the
# state volume (/var/lib/musegadget). README.md in this directory has the steps.

# Pinned by tag; both stages must use the same one, because the virtualenv
# made in the build stage uses this image's /usr/bin/python3 and its
# python3-cryptography (and python3-dbus / python3-gi for pairing).
ARG DEBIAN_IMAGE=debian:trixie-20261123-slim

FROM ${DEBIAN_IMAGE} AS build
# The SDK commit to install. The SDK has no releases; pin a commit you have
# read. Change it to upgrade, and read the SDK's changes first.
ARG MUSEGADGET_COMMIT=5e011153dca517d7f75ac530ab868f083f38880d
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates git python3 python3-venv python3-cryptography \
    && rm -rf /var/lib/apt/lists/*
RUN git init -q /sdk \
    && git -C /sdk fetch -q --depth 1 \
        https://github.com/facebookincubator/muse-gadget-sdk.git "$MUSEGADGET_COMMIT" \
    && git -C /sdk checkout -q FETCH_HEAD \
    && test "$(git -C /sdk rev-parse HEAD)" = "$MUSEGADGET_COMMIT"
# As the SDK's installer does: the distro's Python with --system-site-packages,
# so cryptography, dbus and gi come from Debian; websockets comes from the
# SDK's own hash-pinned lock file. install.sh itself is not used: it needs
# systemd (or OpenRC/dinit), sudo and Bluetooth.
RUN python3 -m venv --system-site-packages /opt/musegadget/venv \
    && /opt/musegadget/venv/bin/pip install --no-cache-dir --require-hashes \
        --only-binary=:all: -r /sdk/linux/src/musegadget/data/requirements.lock \
    && /opt/musegadget/venv/bin/pip install --no-cache-dir --no-deps /sdk/linux \
    && /opt/musegadget/venv/bin/musegadget --help > /dev/null

FROM ${DEBIAN_IMAGE} AS runtime
# python3-dbus and python3-gi are only for `musegadget pair` (BlueZ over
# D-Bus); `musegadget run` doesn't import them. bash: system.run runs
# commands with /bin/bash -c. Add the tools you want Muse to have here
# (curl, git, jq...): Muse's account cannot install packages.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash ca-certificates python3 python3-cryptography python3-dbus python3-gi \
    && rm -rf /var/lib/apt/lists/*
# Debian's store still has two root CAs that Mozilla retired; musegadget
# connects anyway but warns. Deselect them, with the commands from "Root CAs"
# in the SDK's linux/README.md. (The two compromised roots musegadget refuses
# are already gone from Debian 12 and later.)
# Fails the build if Debian renames them, rather than leaving them trusted.
RUN sed -i -e 's|^mozilla/emSign_Root_CA_-_C1\.crt$|!&|' \
        -e 's|^mozilla/emSign_ECC_Root_CA_-_C3\.crt$|!&|' /etc/ca-certificates.conf \
    && grep -qx '!mozilla/emSign_Root_CA_-_C1\.crt' /etc/ca-certificates.conf \
    && grep -qx '!mozilla/emSign_ECC_Root_CA_-_C3\.crt' /etc/ca-certificates.conf \
    && update-ca-certificates --fresh > /dev/null
# The account Muse's commands run as (MUSEGADGET_RUN_AS). No sudo in the
# image, so it stays unprivileged. Its GID is also the group of the socket
# (musegadget makes it root:<this group>, mode 0660): the bridge container adds
# this GID to reach the socket (compose.yaml: group_add). The home is 0755,
# not 0700: musegadget starts each command in it as root before dropping to
# this account, and root here has no CAP_DAC_OVERRIDE / CAP_DAC_READ_SEARCH.
# The same goes for a `cwd` Muse names: a 0700 directory Muse made itself
# can't be a command's working directory (cd inside the command instead).
RUN groupadd --gid 10002 muse \
    && useradd --uid 10002 --gid muse --create-home --home-dir /home/muse \
        --shell /bin/bash muse \
    && chmod 0755 /home/muse \
    && install -d -m 0700 -o root -g root /var/lib/musegadget \
    && install -d -m 0755 -o root -g root /run/musegadget /etc/musegadget/commands.d
COPY --from=build /opt/musegadget/venv /opt/musegadget/venv
ENV PATH=/opt/musegadget/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MUSEGADGET_RUN_AS=muse
# The service runs as root inside the container, as on a host install: it
# owns the credentials (root-only, 0600) and drops to MUSEGADGET_RUN_AS for
# every command. Exec form, so musegadget is PID 1 and its reaper collects
# orphaned children (don't add `init: true`).
ENTRYPOINT ["musegadget"]
CMD ["run"]
