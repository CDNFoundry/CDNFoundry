FROM alpine:3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf

RUN apk add --no-cache openssl

COPY scripts/generate-production-certificates.sh /usr/local/bin/generate-production-certificates
COPY scripts/ensure-development-certificates.sh /usr/local/bin/ensure-development-certificates
RUN chmod 0755 /usr/local/bin/generate-production-certificates /usr/local/bin/ensure-development-certificates

ENTRYPOINT ["/usr/local/bin/ensure-development-certificates"]
