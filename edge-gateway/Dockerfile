# The XDP packet filter, compiled from source with a pinned compiler. The object is loaded by packet-filter, which
# Fleet starts on edge and DNS hosts when an operator enables it.
FROM debian:trixie-slim@sha256:353279db7fe205451ab3aaf24621c31ce51c344b72fc8a1e9e8003dc03833747 AS bpf
RUN apt-get update -qq \
    && apt-get install -yqq --no-install-recommends 'clang-19=1:19.1.7-*' 'llvm-19=1:19.1.7-*' libbpf-dev linux-libc-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY packetfilter/filter.c ./
# -g is needed for the map definitions; the debug sections are then removed, so the object holds no build paths.
RUN clang-19 -O2 -g -target bpf -I"/usr/include/$(uname -m)-linux-gnu" -Wall -Werror -c filter.c -o /packet-filter.o \
    && llvm-strip-19 -g /packet-filter.o

FROM golang:1.26.12-alpine@sha256:e48d0fb2a2d1aa6959b08cc4424ac6ec0f166af3812b6beec13b56dfc401c674 AS build
ENV GOMAXPROCS=2 GOFLAGS=-p=2
WORKDIR /src
COPY go.mod go.sum *.go ./
COPY packetfilter/*.go ./packetfilter/
ARG RELEASE_VERSION=development
RUN CGO_ENABLED=0 go test ./... && \
    VERSION_FLAG=$(printf '%s' "${RELEASE_VERSION#v}" | grep -E '^[0-9]+[.][0-9]+[.][0-9]+$' | sed 's/^/-X main.version=/' || true) && \
    CGO_ENABLED=0 go build -trimpath -ldflags="-s -w ${VERSION_FLAG}" -o /edge-gateway . && \
    CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /packet-filter ./packetfilter

FROM alpine:3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf
ARG SOURCE_REVISION=development RELEASE_VERSION=development BUILD_DATE=1970-01-01T00:00:00Z
LABEL org.opencontainers.image.source="https://github.com/CDNFoundry/CDNFoundry" \
      org.opencontainers.image.revision="${SOURCE_REVISION}" org.opencontainers.image.version="${RELEASE_VERSION}" \
      org.opencontainers.image.created="${BUILD_DATE}" org.opencontainers.image.description="CDNFoundry edge gateway" \
      org.opencontainers.image.licenses="Apache-2.0" org.opencontainers.image.documentation="https://cdnfoundry.github.io/CDNFoundry/"
RUN apk add --no-cache --upgrade 'busybox>=1.37.0-r32' 'libcrypto3>=3.5.8-r0' 'libssl3>=3.5.8-r0' 'musl-utils>=1.2.6-r3' 'zlib>=1.3.2-r1'
RUN addgroup -S -g 10101 gateway && adduser -S -D -H -u 10101 -G gateway gateway
COPY --from=build /edge-gateway /usr/local/bin/edge-gateway
COPY --from=build /packet-filter /usr/local/bin/packet-filter
COPY --from=bpf /packet-filter.o /usr/lib/cdnfoundry/packet-filter.o
# The volumes the packet filter writes to are created from these directories.
RUN mkdir -p /var/lib/cdnfoundry/packet-filter /var/lib/cdnfoundry/packet-filter-metrics
RUN apk add --no-cache libcap \
    && setcap cap_net_bind_service=+ep /usr/local/bin/edge-gateway \
    && apk del libcap
USER gateway
ENTRYPOINT ["edge-gateway"]
