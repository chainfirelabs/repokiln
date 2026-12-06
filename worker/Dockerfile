FROM alpine:3.25 AS apk-tools
RUN apk add --no-cache apk-tools-static

FROM archlinux:base AS pacman-keys

FROM debian:13-slim
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends \
       debmirror debian-archive-keyring ca-certificates gnupg gpgv patch ed \
       apt-utils createrepo-c python3 python3-zstandard dnf dnf-plugins-core rpm \
    && rm -rf /var/lib/apt/lists/*
COPY --from=apk-tools /sbin/apk.static /usr/local/bin/apk
COPY --from=apk-tools /etc/apk/keys/ /usr/share/repokiln/alpine-keys/
COPY --from=pacman-keys /usr/share/pacman/keyrings/ /usr/share/repokiln/archlinux-keyring/
COPY sync-repository.py trigger_api.py package_retention.py hosted_repository.py log_spool.py validate_repository.py replication_transfer.py apk_repository.py pacman_repository.py /usr/local/bin/
ENV HOME=/tmp \
    PERL_LWP_ENV_PROXY=1 \
    PYTHONUNBUFFERED=1
COPY apt_by_hash.py log_redaction.py rpm_repository.py /usr/local/bin/
RUN python3 /usr/local/bin/apt_by_hash.py --install-hook /usr/bin/debmirror
# DNF chooses its non-root bootstrap cache before processing cachedir options.
# Keep that cache on the writable /tmp volume with a read-only container root.
RUN rmdir /var/tmp && ln -s /tmp /var/tmp
WORKDIR /tmp
LABEL org.opencontainers.image.source="https://github.com/chainfirelabs/repokiln" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.vendor="ChainFire Labs"
COPY licenses/ /usr/share/repokiln/licenses/
USER 1000:1000
ENTRYPOINT ["/usr/bin/python3", "/usr/local/bin/sync-repository.py"]
