# syntax=docker/dockerfile:1
# Copyright (C) 2026 gestalt contributors
# SPDX-License-Identifier: AGPL-3.0-only

# The node's packages, from the Ubuntu archive as one snapshot holds it. The node image is built
# FROM this image's attested digest, so only a rebuild of this base needs the snapshot service.
# Ubuntu is pinned by digest, and the archive by one moment: moving either is an edit here.
ARG UBUNTU=ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391
FROM ${UBUNTU}
ARG SNAPSHOT=20261209T000000Z
ENV DEBIAN_FRONTEND=noninteractive

# apt-get update reports a failed fetch only as a warning, so --error-on=any makes it stop the
# build rather than leave lists that are empty or partly stale. The snapshot service fails now and
# then, so each fetch is tried ten times, apt doubling its wait up to 30 seconds.
# The snapshot service is HTTPS only and Ubuntu's image has no CA bundle, so ca-certificates comes
# from the live archive first. Every package is then realigned onto the snapshot, downgrades
# included: only a pin above priority 1000 lets apt choose a lower version, and the pin goes once
# it has. openssh-server makes host keys when it is installed, and a public image must hold none.
RUN printf 'Acquire::Retries "10";\n' > /etc/apt/apt.conf.d/99retries \
 && apt-get update --error-on=any \
 && apt-get install -y --no-install-recommends ca-certificates \
 && echo "APT::Snapshot \"${SNAPSHOT}\";" > /etc/apt/apt.conf.d/99snapshot \
 && printf 'Package: *\nPin: origin "snapshot.ubuntu.com"\nPin-Priority: 1001\n' \
      > /etc/apt/preferences.d/99realign \
 && apt-get update --error-on=any \
 && apt-get dist-upgrade -y --allow-downgrades --no-remove \
 && rm /etc/apt/preferences.d/99realign \
 && apt-get install -y --no-install-recommends \
      openssh-server curl git build-essential cmake perl \
      clang libclang-rt-18-dev clangd procps less \
 && rm -f /etc/ssh/ssh_host_* \
 && rm -rf /var/lib/apt/lists/*
