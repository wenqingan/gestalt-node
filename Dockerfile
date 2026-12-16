# syntax=mirror.gcr.io/docker/dockerfile:1.29.0@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
# Copyright (C) 2026 gestalt contributors
# SPDX-License-Identifier: AGPL-3.0-only

# The syntax line names Dockerfile 1.29.0 by digest, pulled through mirror.gcr.io, Google's mirror
# of Docker Hub, since Docker Hub refuses GitHub's runners at times.

# The node starts from the base image's digest, which base.yml builds, attests, and prints. Pin it
# here as ghcr.io/<owner>/gestalt-node-base@sha256:<digest> once gh attestation verify has passed
# for it: image.yml builds on nothing else.
ARG BASE=ghcr.io/wenqingan/gestalt-node-base@sha256:945ab1ac89048d2d0b7d05cdbd035e0b9a8b27bd13701b79d40ec36c60ae5043
FROM ${BASE}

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
