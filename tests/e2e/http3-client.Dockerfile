# The HTTP/3 test client: Debian's curl, built with ngtcp2 and nghttp3, plus the tools the qualification needs to stand in
# for a host. Only tests use it.
FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979
RUN apt-get update -qq \
    && apt-get install -y -qq --no-install-recommends curl python3 iptables iproute2 >/dev/null \
    && rm -rf /var/lib/apt/lists/*
