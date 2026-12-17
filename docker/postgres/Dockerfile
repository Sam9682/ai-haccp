# PostgreSQL 16 with WAL-G (task 12.4, Req 25). Used by the postgres and backup services.
# Debian based because the WAL-G release binaries are built against glibc.
# The WAL-G version is pinned. Set WALG_SHA256 to verify the downloaded archive.
FROM postgres:16-bookworm

ARG WALG_VERSION=v3.0.5
ARG WALG_ASSET=wal-g-pg-ubuntu-22.04-amd64
ARG WALG_SHA256=

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl libsodium23; \
    curl -fsSL -o /tmp/walg.tar.gz \
      "https://github.com/wal-g/wal-g/releases/download/${WALG_VERSION}/${WALG_ASSET}.tar.gz"; \
    if [ -n "${WALG_SHA256}" ]; then echo "${WALG_SHA256}  /tmp/walg.tar.gz" | sha256sum -c -; fi; \
    tar -xzf /tmp/walg.tar.gz -C /tmp; \
    install -m 0755 "/tmp/${WALG_ASSET}" /usr/local/bin/wal-g; \
    rm -rf /tmp/walg.tar.gz "/tmp/${WALG_ASSET}" /var/lib/apt/lists/*; \
    wal-g --version
