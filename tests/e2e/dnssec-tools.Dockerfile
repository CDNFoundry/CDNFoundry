# The DNS clients of dnssec_evaluation.py and dns_benchmark.py --signed: delv validates a chain, dnspython checks one answer, dnsperf loads.
FROM debian:trixie-slim
RUN apt-get update -qq \
    && apt-get install -yqq --no-install-recommends bind9-dnsutils dnsperf python3-cryptography python3-dnspython \
    && rm -rf /var/lib/apt/lists/*
