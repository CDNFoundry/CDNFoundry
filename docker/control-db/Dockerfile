# Optional control database tools: Patroni (automatic failover), HAProxy (routes to the primary), and PgBouncer
# (transaction pooling) on the same PostgreSQL image the single database uses, so an existing data directory is
# adopted as it is. All three are free open source software. Fleet runs this image only when the operator turns
# database failover or connection pooling on.
FROM postgres:18.6-alpine3.24@sha256:9ba53c7d41ea093baf5c1ba635ba5434c4f979880527d49bb7d9237d3193085b
COPY requirements.txt /tmp/requirements.txt
# Security updates the PostgreSQL image does not have yet. gosu only lets its entrypoint leave root; this image never runs as root.
RUN apk add --no-cache --upgrade 'busybox>=1.37.0-r35' 'busybox-binsh>=1.37.0-r35' 'ssl_client>=1.37.0-r35' 'libcrypto3>=3.5.10-r0' 'libssl3>=3.5.10-r0' \
      'krb5-libs>=1.22.4-r0' 'libxml2>=2.13.9-r5' 'libxslt>=1.1.43-r4' \
    && rm /usr/local/bin/gosu
RUN apk add --no-cache python3 haproxy=~3.4 pgbouncer=~1.25 \
    && python3 -m venv /opt/patroni \
    && /opt/patroni/bin/pip install --no-cache-dir --no-deps --require-hashes -r /tmp/requirements.txt \
    && /opt/patroni/bin/pip check \
    && rm /tmp/requirements.txt
ARG SOURCE_REVISION=development RELEASE_VERSION=development BUILD_DATE=1970-01-01T00:00:00Z
LABEL org.opencontainers.image.source="https://github.com/CDNFoundry/CDNFoundry" \
      org.opencontainers.image.revision="${SOURCE_REVISION}" org.opencontainers.image.version="${RELEASE_VERSION}" \
      org.opencontainers.image.created="${BUILD_DATE}" org.opencontainers.image.description="Optional PostgreSQL failover and pooling tools for CDNFoundry" \
      org.opencontainers.image.licenses="PostgreSQL AND MIT AND GPL-2.0-or-later AND ISC" \
      org.opencontainers.image.documentation="https://cdnfoundry.github.io/CDNFoundry/"
ENTRYPOINT []
USER 70:70
