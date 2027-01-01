# Optional control database tools: Patroni (automatic failover), HAProxy (routes to the primary), PgBouncer
# (transaction pooling), and pgBackRest (return to any minute) on the same PostgreSQL image the single database uses, so
# an existing data directory is adopted as it is. All four are free open source software. Fleet runs this image only when
# the operator turns database failover, connection pooling, or database recovery on.
#
# pgBackRest is built from its release source: the distribution package is older than the fixes this needs.
FROM postgres:18.7-alpine3.24@sha256:35e905948140421ac0f2eb620a4c387d3d9de12d20e6654f14917dbd2851e0df AS pgbackrest
ARG PGBACKREST_VERSION=2.60.2
ADD --checksum=sha256:56b9fd9578654aea1b619c947ef6fce7914c258b61e6a06dca16de9e468251fd https://github.com/pgbackrest/pgbackrest/archive/refs/tags/release/${PGBACKREST_VERSION}.tar.gz /tmp/pgbackrest.tar.gz
RUN apk add --no-cache meson ninja-build gcc musl-dev pkgconf openssl-dev libxml2-dev yaml-dev zstd-dev lz4-dev bzip2-dev zlib-dev curl-dev py3-yaml \
    && mkdir /tmp/src && tar -xzf /tmp/pgbackrest.tar.gz -C /tmp/src --strip-components=1 \
    && meson setup /tmp/build /tmp/src --buildtype=release \
    && ninja -C /tmp/build -j 4 \
    && strip /tmp/build/src/pgbackrest

FROM postgres:18.7-alpine3.24@sha256:35e905948140421ac0f2eb620a4c387d3d9de12d20e6654f14917dbd2851e0df
COPY requirements.txt /tmp/requirements.txt
# Security updates the PostgreSQL image does not have yet. gosu only lets its entrypoint leave root; this image never runs as root.
RUN apk add --no-cache --upgrade 'sqlite-libs>=3.54.1-r2' 'busybox>=1.37.0-r35' 'busybox-binsh>=1.37.0-r35' 'ssl_client>=1.37.0-r35' 'libcrypto3>=3.5.10-r0' 'libssl3>=3.5.10-r0' \
      'krb5-libs>=1.22.4-r0' 'libxml2>=2.13.9-r5' 'libxslt>=1.1.43-r4' \
    && rm /usr/local/bin/gosu
RUN apk add --no-cache python3 haproxy=~3.4 pgbouncer=~1.25 libxml2 zstd-libs lz4-libs libbz2 \
    && python3 -m venv /opt/patroni \
    && /opt/patroni/bin/pip install --no-cache-dir --no-deps --require-hashes -r /tmp/requirements.txt \
    && /opt/patroni/bin/pip check \
    && rm /tmp/requirements.txt \
    && install -d -o postgres -g postgres -m 0750 /var/spool/pgbackrest /var/lib/cdnf-recovery /var/log/pgbackrest
COPY --from=pgbackrest /tmp/build/src/pgbackrest /usr/local/bin/pgbackrest
COPY pgbackrest-LICENSE /usr/share/licenses/pgbackrest/LICENSE
COPY database_recovery.py /usr/local/lib/cdnf/database_recovery.py
ARG SOURCE_REVISION=development RELEASE_VERSION=development BUILD_DATE=1970-01-01T00:00:00Z
LABEL org.opencontainers.image.source="https://github.com/CDNFoundry/CDNFoundry" \
      org.opencontainers.image.revision="${SOURCE_REVISION}" org.opencontainers.image.version="${RELEASE_VERSION}" \
      org.opencontainers.image.created="${BUILD_DATE}" org.opencontainers.image.description="Optional PostgreSQL failover, pooling and recovery tools for CDNFoundry" \
      org.opencontainers.image.licenses="PostgreSQL AND MIT AND GPL-2.0-or-later AND ISC" \
      org.opencontainers.image.documentation="https://cdnfoundry.github.io/CDNFoundry/"
ENTRYPOINT []
USER 70:70
