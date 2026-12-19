# PowerDNS Lightning Stream (MIT licence), built from the upstream source at a pinned release commit.
# The project publishes no container image, so CDNFoundry builds and publishes this one with the other first-party images.
# Debian is used for both stages because LMDB file locking must come from the same libc as the PowerDNS image (Debian) that
# shares the database files.
ARG LIGHTNING_STREAM_VERSION=v1.0.5
ARG LIGHTNING_STREAM_COMMIT=143e640f9953969f2381ab8c2219db0f895457ad
FROM golang:1.26-trixie@sha256:5a35c26212eb84c9a259227f65257b26cd50aa3a6bcf6365de9d74da362019eb AS builder
ARG LIGHTNING_STREAM_VERSION
ARG LIGHTNING_STREAM_COMMIT
WORKDIR /src
RUN git init -q . \
    && git fetch -q --depth 1 https://github.com/PowerDNS/lightningstream.git "${LIGHTNING_STREAM_COMMIT}" \
    && git checkout -q FETCH_HEAD \
    && test "$(git rev-parse HEAD)" = "${LIGHTNING_STREAM_COMMIT}"
# Dependencies of the pinned release with published advisories move to their first fixed versions. Remove a line once
# the upstream release requires that version itself.
# golang.org/x/net v0.64.0 also moves golang.org/x/crypto to v0.60.0, past its advisory.
RUN go get github.com/klauspost/compress@v1.20.2 golang.org/x/net@v0.64.0 \
    && go list -m golang.org/x/crypto | grep -q ' v0.6'
RUN GOBIN=/usr/local/bin go install -trimpath ./cmd/lightningstream \
    && mkdir /licenses && cp LICENSE /licenses/lightningstream.LICENSE

# The runtime holds only what the service runs: the binary, the Debian glibc it links against, bash for the health
# check, and the CA bundle. No package manager or unused system package ships, so nothing in it waits on a Debian fix.
FROM debian:trixie-slim@sha256:353279db7fe205451ab3aaf24621c31ce51c344b72fc8a1e9e8003dc03833747 AS runtime-files
RUN apt-get update -qq \
    && apt-get install -yqq --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=builder /usr/local/bin/lightningstream /usr/local/bin/lightningstream
RUN set -eu; mkdir -p /rootfs/tmp /rootfs/etc/ssl/certs; chmod 1777 /rootfs/tmp; \
    for binary in /usr/local/bin/lightningstream /bin/bash; do \
        cp --parents "$binary" /rootfs; \
        ldd "$binary" | grep -o '/[^ ]*' | while read -r library; do cp -L --parents "$library" /rootfs; done; \
    done; \
    cp /etc/ssl/certs/ca-certificates.crt /rootfs/etc/ssl/certs/; \
    printf 'root:x:0:0::/:/bin/bash\nlightning:x:953:953::/:/bin/bash\n' > /rootfs/etc/passwd; \
    printf 'root:x:0:\nlightning:x:953:\n' > /rootfs/etc/group

FROM scratch
COPY --from=runtime-files /rootfs/ /
COPY --from=builder /licenses /usr/share/licenses/lightning-stream
ARG SOURCE_REVISION=development RELEASE_VERSION=development BUILD_DATE=1970-01-01T00:00:00Z
LABEL org.opencontainers.image.source="https://github.com/CDNFoundry/CDNFoundry" \
      org.opencontainers.image.revision="${SOURCE_REVISION}" org.opencontainers.image.version="${RELEASE_VERSION}" \
      org.opencontainers.image.created="${BUILD_DATE}" org.opencontainers.image.description="PowerDNS Lightning Stream for the CDNFoundry DNS distribution" \
      org.opencontainers.image.licenses="MIT" org.opencontainers.image.documentation="https://cdnfoundry.github.io/CDNFoundry/"
USER 953:953
ENTRYPOINT ["/usr/local/bin/lightningstream"]
