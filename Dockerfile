# syntax=docker/dockerfile:1
# Copyright (C) 2026 gestalt contributors
# SPDX-License-Identifier: AGPL-3.0-only

# The base is pinned by digest, and the archive by one moment: moving either is an edit here.
ARG BASE=ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391
FROM ${BASE}
ARG SNAPSHOT=20261209T000000Z
ENV DEBIAN_FRONTEND=noninteractive

# The snapshot service is HTTPS only and the base has no CA bundle, so ca-certificates comes from
# the live archive first. Every package is then realigned onto the snapshot, downgrades included:
# only a pin above priority 1000 lets apt choose a lower version, and the pin goes once it has.
# openssh-server makes host keys when it is installed, and a public image must hold none.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates \
 && echo "APT::Snapshot \"${SNAPSHOT}\";" > /etc/apt/apt.conf.d/99snapshot \
 && printf 'Package: *\nPin: origin "snapshot.ubuntu.com"\nPin-Priority: 1001\n' \
      > /etc/apt/preferences.d/99realign \
 && apt-get update \
 && apt-get dist-upgrade -y --allow-downgrades --no-remove \
 && rm /etc/apt/preferences.d/99realign \
 && apt-get install -y --no-install-recommends \
      openssh-server curl git build-essential cmake perl \
      clang libclang-rt-18-dev clangd procps less \
 && rm -f /etc/ssh/ssh_host_* \
 && rm -rf /var/lib/apt/lists/*

# The one user, and no setuid or setgid file left to lead back to root.
RUN useradd --uid 10001 --create-home --shell /bin/bash builder \
 && find / -xdev -perm /6000 -type f -exec chmod a-s {} +

COPY --chmod=0755 start /usr/local/bin/gestalt-node-start
COPY --chmod=0755 quote /usr/local/bin/gestalt-node-quote
COPY --chmod=0644 sshd_config /etc/ssh/gestalt_sshd_config
COPY --chmod=0644 landlock-abi.c /usr/local/src/landlock-abi.c
RUN cc -O2 -Wall -Wextra -Werror -o /usr/local/bin/landlock-abi /usr/local/src/landlock-abi.c

USER 10001:10001
WORKDIR /work
EXPOSE 2222
ENTRYPOINT ["/usr/local/bin/gestalt-node-start"]
