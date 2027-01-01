FROM postgres:18.7-trixie@sha256:6ffe8a1f493d046f17c6ba72238347d9b9c63bf90d1dd385ecee394942eaf8bc
RUN apt-get update \
 && apt-get install -y --no-install-recommends postgresql-18-auto-failover=2.2-4.pgdg13+2 pg-auto-failover-cli=2.2-4.pgdg13+2 \
 && rm -rf /var/lib/apt/lists/*
