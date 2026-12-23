FROM postgres:18.6-trixie@sha256:e3d24f6906d0760bf4da0dae872415391ededefad23fd471c47dc53b0ddf3c42
RUN apt-get update \
 && apt-get install -y --no-install-recommends postgresql-18-auto-failover=2.2-4.pgdg13+2 pg-auto-failover-cli=2.2-4.pgdg13+2 \
 && rm -rf /var/lib/apt/lists/*
