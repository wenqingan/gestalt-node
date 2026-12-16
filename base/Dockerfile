# syntax=mirror.gcr.io/docker/dockerfile:1.29.0@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
# Copyright (C) 2026 gestalt contributors
# SPDX-License-Identifier: AGPL-3.0-only

# The node's packages, from the Debian archive as one snapshot holds it. The node image is built
# FROM this image's attested digest, so only a rebuild of this base needs the snapshot service.
# Debian is pinned by digest, and the archive by one moment: moving either is an edit here. Debian,
# like the syntax line's Dockerfile 1.29.0, comes through mirror.gcr.io, Google's mirror of Docker
# Hub, since Docker Hub refuses GitHub's runners at times; the digests keep it from serving
# anything else.
ARG DEBIAN=mirror.gcr.io/library/debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0
FROM ${DEBIAN}
ARG SNAPSHOT=20261209T000000Z
ENV DEBIAN_FRONTEND=noninteractive

# apt-get update reports a failed fetch only as a warning, so --error-on=any makes it stop the
# build rather than leave lists that are empty or partly stale. The snapshot service fails now and
# then, so each fetch is tried ten times, apt doubling its wait up to 30 seconds.
# Debian's image has no CA bundle, so ca-certificates comes first from the image's live sources,
# plain HTTP that the archive's signatures vouch for. Then the snapshot becomes the only source,
# over HTTPS: the image's one sources file is rewritten, and any other stops the build. Its URLs
# are written out, so a snapshot the service cannot serve fails the build rather than fall back to
# the live archive. The updates and security lists say they expire in a week, and a snapshot is
# frozen past that by design, so these sources alone skip the check: TLS keeps anyone on the
# network from swapping in older signed lists. Every package, ca-certificates among them, is then
# realigned onto the snapshot, downgrades included: only a pin above priority 1000 lets apt choose
# a lower version, and the pin goes once it has. openssh-server makes host keys when it is
# installed, and a public image must hold none.
RUN test ! -e /etc/apt/sources.list \
 && test "$(ls -A /etc/apt/sources.list.d)" = debian.sources \
 && printf 'Acquire::Retries "10";\n' > /etc/apt/apt.conf.d/99retries \
 && apt-get update --error-on=any \
 && apt-get install -y --no-install-recommends ca-certificates \
 && printf '%s\n' \
      'Types: deb' \
      "URIs: https://snapshot.debian.org/archive/debian/${SNAPSHOT}/" \
      'Suites: trixie trixie-updates' \
      'Components: main' \
      'Signed-By: /usr/share/keyrings/debian-archive-keyring.pgp' \
      'Check-Valid-Until: no' \
      '' \
      'Types: deb' \
      "URIs: https://snapshot.debian.org/archive/debian-security/${SNAPSHOT}/" \
      'Suites: trixie-security' \
      'Components: main' \
      'Signed-By: /usr/share/keyrings/debian-archive-keyring.pgp' \
      'Check-Valid-Until: no' \
      > /etc/apt/sources.list.d/debian.sources \
 && printf 'Package: *\nPin: origin "snapshot.debian.org"\nPin-Priority: 1001\n' \
      > /etc/apt/preferences.d/99realign \
 && apt-get update --error-on=any \
 && apt-get dist-upgrade -y --allow-downgrades --no-remove \
 && rm /etc/apt/preferences.d/99realign \
 && apt-get install -y --no-install-recommends \
      openssh-server curl git build-essential cmake perl \
      clang libclang-rt-dev clangd procps less \
 && rm -f /etc/ssh/ssh_host_* \
 && rm -rf /var/lib/apt/lists/*
