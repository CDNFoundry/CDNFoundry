# The HTTP/3 test client: Debian's curl, built with ngtcp2 and nghttp3, plus the tools the qualification needs to stand in
# for a host. Only tests use it. It comes from Debian unstable because the curl 8.14.1 of the stable release leaves later
# requests of one HTTP/3 connection unanswered now and then, also against plain NGINX.
FROM debian:sid-slim@sha256:519babd7eb8bea95d110bfcd2c322c1a4ddb453dcba0aec454073917eec5d28a
RUN apt-get update -qq \
    && apt-get install -y -qq --no-install-recommends curl python3 iptables iproute2 conntrack >/dev/null \
    && rm -rf /var/lib/apt/lists/*
